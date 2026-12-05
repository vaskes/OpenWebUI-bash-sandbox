#!/usr/bin/env python3
"""Sandbox Agent — persistent tmux sessions per chat, exposed via HTTP API.

Each HTTP session is backed by a tmux session with a stable name
``agent_<sanitized_session_id>``. The shell state (cwd, env vars, history,
running processes) persists across calls within the same session_id, so an
LLM can incrementally build up work in a sandboxed environment.

Security model
--------------
* ``cwd`` is constrained to a whitelist of real (symlink-resolved) paths
  rooted at :data:`WORKSPACE`. Any path outside the whitelist is rejected
  with 400 — prevents a caller from breaking out into ``/etc`` via
  symlinks in :data:`WORKSPACE`.
* Session state is persisted to :data:`SESSIONS_FILE` so a container
  restart does not silently lose the per-chat shell.
* Every command execution is logged with structured fields (session_id,
  command, exit_code, duration_ms) to stdout in JSON-friendly format.
* Resource caps (``mem_limit``, ``cpus``, ``pids_limit``) are applied at
  the Docker level — see ``docker-compose.yml``.

Public API
----------
GET  /healthz
    Liveness probe.
GET  /sessions
    List active sessions, with stale sessions reaped.
POST /sessions
    Create or attach to a session (cwd must be inside WORKSPACE).
DELETE /sessions/{session_id}
    Kill a session and remove it from the registry.
POST /sessions/{session_id}/exec
    Run a shell command in the session, return stdout and exit code.
GET  /sessions/{session_id}/capture?lines=N
    Tail the tmux pane directly (no shell wrapper — cheap polling target).
GET  /sessions/{session_id}/output?lines=N
    Alias of ``/capture`` kept for backwards compatibility.
GET  /files/meta?path=P
    Size, mtime, name and mime of a workspace file.
GET  /files?path=P
    The file's **raw bytes** — no base64, no terminal pane. Honours a
    single ``Range`` header. A file the agent's own process cannot read
    (created by root, say) is a 403, decided before the response starts —
    never a 200 with a truncated body.
DELETE /files?path=P
    Remove a file from the workspace. The sandbox is a scratchpad, not
    storage: once a file has been delivered, the client can remove it.
POST /files?path=P
    The other half of the door: the file's **raw bytes** go IN. The
    body is written into the workspace, streamed, and never overwrites
    a file that is already there.
GET  /metrics
    Prometheus exposition (requests, refusals, active sessions).
POST /mcp
    The Model Context Protocol endpoint: the same sandbox, in the
    protocol an MCP caller speaks. One tool per capability — ``bash``,
    ``read_file``, ``file_info``, ``delete_file`` — and the same bearer
    token as every other route. See ``mcp_server.py``.
GET  /mcp
    The MCP event stream (part of the Streamable HTTP transport).
DELETE /mcp
    Terminate an MCP session (part of the Streamable HTTP transport).
"""

from __future__ import annotations

import asyncio
import base64
import errno
import fnmatch
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from starlette.routing import Route as StarletteRoute

from agent_config import (
    BINARY_LIMIT_BYTES as _BINARY_LIMIT_BYTES,
)
from agent_config import (
    CAPTURE_DEPTH_LINES,
    HISTORY_LIMIT_LINES,
    MCP_SEARCH_CEILING_RESULTS,
    MCP_SEARCH_MAX_RESULTS,
    MCP_SEARCH_TIME_BUDGET_SECONDS,
    MEMORY_MAX_NOTE_BYTES,
    MEMORY_MAX_NOTES,
    PANE_HEIGHT,
    PANE_WIDTH,
    PREINSTALLED_PYTHON_PATH,
    SESSION_HISTORY_MAX_COMMAND_BYTES,
    SESSION_HISTORY_MAX_COMMANDS,
    SESSION_SEARCH_MAX_RESULTS,
    STDOUT_LIMIT_BYTES,
    TODO_MAX_ITEM_BYTES,
    TODO_MAX_ITEMS,
    UPLOAD_MAX_BYTES,
    VISION_API_KEY,
    VISION_MAX_ANSWER_BYTES,
    VISION_MAX_BYTES,
    VISION_MAX_PROMPT_BYTES,
    VISION_MODEL,
    VISION_TIMEOUT_SECONDS,
    VISION_URL,
    model_read_limit,
    model_write_limit,
)
from agent_core import (
    CONTINUATION_PROMPT,
    SESSION_ID_MAX_LEN,
    PatchError,
    __version__,
    apply_unified_diff,
    build_exec_block,
    command_would_stick,
    is_a_continuation_prompt,
    is_a_default_continuation_prompt,
    is_a_shell_name,
    looks_like_a_bare_prompt,
    new_marker_token,
    parse_capability_status,
    redact_secrets,
    rootfs_is_read_only,
    safe_id,
    sudo_posture,
    tmux_name,
)
from body_limit import BodySizeLimit
from json_logging import configure_logging
from metrics import Metrics
from token_rules import is_placeholder

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
#: The default timeout of the HTTP door, in seconds.
#:
#: It is shorter than the proxy's default (``proxy_core``) on purpose:
#: the agent's number applies to a caller that talks to the agent
#: directly and says nothing about how long it intends to wait, and the
#: shorter default is the one that gives a model its answer back. The
#: proxy asks for its own number explicitly, so the two defaults never
#: meet: what the proxy requests is what the agent runs.
DEFAULT_TIMEOUT = 30  # seconds
#: The hard cap on one command, in seconds.
#:
#: It was 600 (10 min) until 2026-10-27. The operator's ruling raised
#: it to an hour, because the limit he measured was the proxy's, and
#: the proxy could not ask for more than this. The two numbers are now
#: equal on purpose: a caller may ask for anything the machine accepts,
#: and the machine accepts an hour.
MAX_TIMEOUT = 3600  # 60 min hard cap
MAX_COMMAND_LEN = 1_000_000  # 1 MB hard cap on a single command
#: How much text one command may return. Configurable via
#: ``AGENT_STDOUT_LIMIT`` (32k..1024k, default 512k) — see agent_config.
#: The name is kept because callers and tests patch it.
MAX_OUTPUT_BYTES = STDOUT_LIMIT_BYTES
#: How far back a capture may reach. Derived from the stdout budget: a
#: capture that cannot cover the whole scrollback truncates what the pane
#: still holds, which is the same silent loss one layer up.
CAPTURE_PANE_LINES = CAPTURE_DEPTH_LINES
WORKSPACE = os.environ.get("AGENT_WORKSPACE", "/workspace")
#: The ceiling the workspace is supposed to have, when the deployment
#: declares one. The workspace is a filesystem in a file on the host, and
#: the mount is made by the unit that runs BEFORE the docker daemon
#: starts the containers (tools/owbs-workspace.service). It is
#: deliberately NOT in the host's /etc/fstab. So a container can still
#: come up against a plain directory -- when the unit is not installed,
#: or when the daemon got there first -- and a plain directory has no
#: ceiling: the agent's files would land on the host's disk instead of
#: inside the filesystem that has the ceiling.
#:
#: The agent refuses to serve in that state. The size of the filesystem
#: it is looking at has to be the size that was asked for, and a host's
#: partition is a different size.
WORKSPACE_SIZE = os.environ.get("AGENT_WORKSPACE_SIZE", "")
#: The unit that mounts this deployment's workspace on the host. Its name
#: depends on the deployment -- one host can carry more than one, and
#: each of them has its own workspace -- so the deployment says which
#: one it is: tools/install-workspace-unit.sh writes the name into the
#: environment file, and the compose hands it over. Without the name the
#: refusal names the rule and the tool that installs the unit.
WORKSPACE_UNIT = os.environ.get("AGENT_WORKSPACE_UNIT", "").strip()

#: How far the filesystem may differ from the ceiling that was asked
#: for. ext4 keeps a few percent for itself, so this is a band and not
#: an equality.
CEILING_TOLERANCE = 0.05


def _parse_size(text: str) -> int | None:
    """``"4g"`` -> ``4294967296``. None when the text is not a size."""
    raw = text.strip().lower()
    if not raw:
        return None
    units = {"k": 1024, "m": 1024**2, "g": 1024**3, "t": 1024**4}
    multiplier = 1
    if raw[-1] in units:
        multiplier = units[raw[-1]]
        raw = raw[:-1]
    if not raw.isdigit():
        return None
    return int(raw) * multiplier


def workspace_unit_name() -> str:
    """The unit that mounts this deployment's ceiling, for the refusal.

    The operator reads this line while the container crash-loops, so it
    has to say what to do and not only what is wrong.
    """
    if WORKSPACE_UNIT:
        return WORKSPACE_UNIT
    return (
        "the deployment's own owbs-workspace-<name>.service unit "
        "(tools/install-workspace-unit.sh installs it)"
    )


def workspace_ceiling_state() -> tuple[bool, str]:
    """Is the workspace the filesystem with the ceiling?

    Returns ``(intact, explanation)``. When no ceiling is declared the
    question does not apply, and the workspace is left alone -- a
    deployment that mounts a tmpfs has no ceiling to keep.
    """
    want = _parse_size(WORKSPACE_SIZE)
    if want is None:
        return True, "no ceiling was declared"
    try:
        st = os.statvfs(WORKSPACE)
    except OSError as exc:
        return False, f"the workspace {WORKSPACE} cannot be read: {exc}"
    have = st.f_blocks * st.f_frsize
    if have <= 0:
        return False, f"the workspace {WORKSPACE} reports a filesystem of zero bytes"
    if abs(have - want) > want * CEILING_TOLERANCE:
        return (
            False,
            f"the workspace {WORKSPACE} is a filesystem of {have} bytes, not the "
            f"{want} bytes that were asked for ({WORKSPACE_SIZE}); it is probably a "
            "plain directory on the host's disk -- the workspace's filesystem is "
            f"mounted by {workspace_unit_name()}, and that unit has to run BEFORE "
            "the docker daemon starts the containers",
        )
    return True, f"the workspace is a filesystem of {have} bytes"


SESSIONS_FILE = os.environ.get("AGENT_SESSIONS_FILE", "/workspace/.agent-sessions.json")
#: Largest file the binary endpoint will serve. 0 means no limit. See
#: agent_config.
BINARY_LIMIT_BYTES = _BINARY_LIMIT_BYTES
# Bearer token for the agent's HTTP API. The agent refuses all traffic
# if this is unset — fail-closed by design. The proxy and agent must
# share the same value (mirror via the same secret in your orchestrator).
AGENT_TOKEN: str = os.environ.get("AGENT_TOKEN", "")

logger = logging.getLogger("sandbox-agent")
# One JSON line per record, with the message escaped properly. The old
# format string interpolated the message into a JSON string, so a
# command containing a quote produced a line no parser could read.
configure_logging(os.environ.get("AGENT_LOG_LEVEL", "INFO"))


def enforce_workspace_ceiling() -> None:
    """Refuse to serve against a workspace that has lost its ceiling.

    The workspace's filesystem is mounted by a unit that runs before the
    docker daemon starts the containers, and it is not in the host's
    /etc/fstab. A container that comes up without it finds a plain
    directory -- and a plain directory has no ceiling, so the agent's
    files would land on the host's disk. That is a quiet failure with a
    loud consequence, so it is refused loudly here instead.
    """
    intact, why = workspace_ceiling_state()
    if not intact:
        logger.error("workspace ceiling: %s", why)
        raise SystemExit(2)
    logger.info("workspace ceiling: %s", why)


enforce_workspace_ceiling()

#: What the agent exposes on ``/metrics``. The gauge is read at scrape
#: time, so it reflects the sessions that exist right now.
METRICS = Metrics("sandbox_agent")
METRICS.counter("exec_total", "Commands the agent executed.")
METRICS.counter("exec_timeouts_total", "Commands that ran out of time.")
METRICS.counter(
    "exec_refused_total",
    "Commands refused before they were typed because they would stick the shell.",
)
METRICS.counter(
    "exec_stuck_resets_total",
    "Shells freed after they waited for the rest of an unfinished command.",
)
METRICS.gauge(
    "active_sessions",
    "Sessions the agent currently holds.",
    lambda: float(len(SESSIONS)),
)
METRICS.counter("file_writes_total", "Files written through the file tools.")
METRICS.counter("file_patches_total", "Patches applied through the file tools.")
METRICS.counter("file_searches_total", "Searches run through the file tools.")
METRICS.counter(
    "file_ops_refused_total",
    "File operations refused before they touched the filesystem.",
)
METRICS.counter(
    "vision_requests_total",
    "Pictures handed to the operator's vision endpoint.",
)
METRICS.counter(
    "vision_refused_total",
    "Vision requests refused before the picture left the workspace.",
)
METRICS.counter("todo_ops_total", "Task list changes through the session tools.")
METRICS.counter("memory_ops_total", "Memory changes through the session tools.")
METRICS.counter("session_searches_total", "Recalls run through the session tools.")
METRICS.counter("clarify_total", "Questions put to the operator through the session tools.")
METRICS.counter(
    "session_ops_refused_total",
    "Session operations refused before they changed anything.",
)
METRICS.counter(
    "browser_requests_total",
    "Pages opened through the browser door.",
)
METRICS.counter(
    "browser_screenshots_total",
    "Screenshots taken through the browser door.",
)
METRICS.counter(
    "browser_refused_total",
    "Browser operations refused before anything was fetched.",
)


# ---------------------------------------------------------------------------
# Persistent session registry
# ---------------------------------------------------------------------------
def _load_sessions() -> dict[str, dict[str, Any]]:
    """Load the session registry from disk; return empty dict on missing/corrupt.

    A corrupt or unreadable file is logged at ``error`` level (not
    ``warning``) because a missed load means the LLM will lose track of
    sessions that previously existed — silent data loss.
    """
    try:
        with open(SESSIONS_FILE, encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
        logger.error("sessions file root is not an object; starting fresh")
    except FileNotFoundError:  # noqa: B110 - first run, file doesn't exist
        pass
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("sessions file unreadable (%s) — possible data loss", exc)
    return {}


async def _save_sessions() -> None:
    """Atomically persist the session registry to disk off the event loop.

    Synchronous disk I/O would block every concurrent request — wrap in
    ``asyncio.to_thread`` so a slow host filesystem doesn't stall the API.
    Best-effort: a failed write is logged, not raised.

    The dict is copied **under the registry lock** and the copy is what
    gets dumped. Dumping the live dict would iterate it in a worker
    thread while the event loop adds or removes a key — and that is the
    "dictionary changed size during iteration" crash, in a thread where
    nobody would catch it.
    """
    async with SESSIONS_LOCK:
        snapshot = dict(SESSIONS)

    def _do() -> None:
        tmp = f"{SESSIONS_FILE}.tmp.{uuid.uuid4().hex[:8]}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snapshot, f)
        os.replace(tmp, SESSIONS_FILE)

    try:
        await asyncio.to_thread(_do)
    except OSError as exc:
        logger.error("failed to persist sessions: %s", exc)


#: The session registry.
#:
#: One process, one registry — and that is a promise, not an
#: accident. The agent runs a single uvicorn worker (see the
#: Dockerfile); with more than one, every worker would hold its own
#: copy of this dict and its own view of which sessions exist. The
#: registry is written to disk on every change, so the file is the
#: shared truth — but two workers would still disagree about what is
#: alive. Adding a worker means adding a lock *and* a decision about
#: who owns the tmux server; it is not a flag to flip.
SESSIONS: dict[str, dict[str, Any]] = _load_sessions()

#: Guards the session registry.
#:
#: The registry is a plain dict that several requests touch at once: one
#: creates a session and adds a key, one lists the sessions and iterates
#: the dict, one deletes a key, and the persist path dumps the whole dict
#: to disk **in a worker thread**. A dict that is mutated while it is
#: iterated raises ``RuntimeError: dictionary changed size during
#: iteration`` — so this lock is not a formality: it is the thing that
#: keeps the listing and the persistence from crashing when two requests
#: arrive together.
#:
#: One lock for the whole registry, on purpose: the registry holds a
#: handful of chat sessions and every critical section is short.
SESSIONS_LOCK = asyncio.Lock()

#: One lock per session id, so that two requests for the same id do not
#: create two tmux sessions. The tmux server refuses a duplicate name,
#: but the loser of that race used to walk on as if it had created the
#: session: it replaced the winner's window and wrote its own directory
#: into the registry, while the pane was really running somewhere else.
#: The per-id lock makes the second request wait, see the session that is
#: already alive, and adopt it.
_SESSION_CREATE_LOCKS: dict[str, asyncio.Lock] = {}
_SESSION_CREATE_LOCKS_GUARD = asyncio.Lock()


async def _session_create_lock(sid: str) -> asyncio.Lock:
    """The lock that owns the creation of one session id."""
    async with _SESSION_CREATE_LOCKS_GUARD:
        lock = _SESSION_CREATE_LOCKS.get(sid)
        if lock is None:
            lock = asyncio.Lock()
            _SESSION_CREATE_LOCKS[sid] = lock
        return lock


def _forget_session_create_lock(sid: str) -> None:
    """Drop the creation lock of a session that is gone.

    The locks live as long as the sessions do; without this the dict would
    grow with every session id the service was ever asked for.

    A lock that is **held** right now is left alone: a request that is
    creating this very session is using it, and handing a second request
    a fresh lock for the same id would break the exclusion this lock
    exists for.
    """
    lock = _SESSION_CREATE_LOCKS.get(sid)
    if lock is not None and not lock.locked():
        _SESSION_CREATE_LOCKS.pop(sid, None)


# ---------------------------------------------------------------------------
# Path-traversal protection
# ---------------------------------------------------------------------------
def _resolve_workspace_root() -> str:
    """Return the real (symlink-resolved) workspace root, falling back to the
    configured value if it does not exist yet (e.g. first boot)."""
    p = Path(WORKSPACE).resolve()
    return str(p) if p.exists() else WORKSPACE


WORKSPACE_REAL = _resolve_workspace_root()

#: The prefix every path the agent serves has to start with. The trailing
#: separator is part of the prefix on purpose: without it a sibling
#: directory whose name merely *starts with* the workspace's name
#: ("/workspace-evil") would pass the check, and the comparison would be
#: weaker than the ``commonpath`` check it replaces. With the separator,
#: and after the path has been resolved (no "..", no symlinks), the two
#: checks agree — and the prefix can be read by a human and by a static
#: analyser, which is worth more than a helper call.
WORKSPACE_PREFIX = WORKSPACE_REAL if WORKSPACE_REAL.endswith(os.sep) else WORKSPACE_REAL + os.sep


def _persisted_cwd(sid: str) -> str | None:
    """The directory a known session had, if it is still usable.

    A session that is known but not alive — the container restarted, or
    the pane died — comes back in the directory it had.  The lifespan
    handler promises exactly that ("the auto-create path recreates a
    tmux backend ... using the persisted cwd"), and the promise was not
    kept: the session came back in the workspace root, and the registry
    recorded the root as if that were where the session had always
    been.  A caller that had ``cd``-ed somewhere and came back to a
    dead session found its working directory silently changed.

    A directory that is gone (or is not inside the workspace any more)
    is not a directory to come back to: the session starts in the
    workspace root instead.
    """
    remembered = SESSIONS.get(sid, {}).get("cwd")
    if not remembered:
        return None
    try:
        return _safe_cwd(remembered)
    except HTTPException:
        return None


def _inside_workspace(candidate: str, *, refusal: str = "path outside the workspace") -> str:
    """Resolve a path and confirm it is inside the workspace.

    The perimeter is the real workspace root: a path that resolves
    outside it is refused, symlinks included. What the path *is* -- a
    directory, a regular file -- is not this function's question; the
    caller knows what it is asking for, and says so in its own words.

    This blocks:

    * absolute paths outside the workspace (e.g. ``/etc``),
    * ``..`` traversal (e.g. ``/workspace/../etc``),
    * symlinks pointing outside the workspace.

    The wording of the refusal belongs to the caller, and that is not a
    detail: the refusals are a documented contract (``docs/HANDOFF-mcp.md``
    lists the ones a client may see), and a refactor that unifies two
    messages quietly changes what the client reads. The shell door says
    "cwd outside workspace", the file door says "path outside the
    workspace", and both keep saying it.
    """
    real = os.path.realpath(candidate)
    if real == WORKSPACE_REAL:
        # The root itself: a constant comes back, so nothing the caller
        # supplied travels with it.
        return WORKSPACE_REAL
    if real.startswith(WORKSPACE_PREFIX):
        return real
    raise HTTPException(status_code=400, detail=f"{refusal}: {candidate}")


def _safe_cwd(candidate: str) -> str:
    """Resolve symlinks and confirm the path is rooted at the workspace.

    Raises :class:`HTTPException` (400) for any path that is not a directory
    inside :data:`WORKSPACE_REAL`. This blocks:

    * absolute paths outside the workspace (e.g. ``/etc``),
    * ``..`` traversal (e.g. ``/workspace/../etc``),
    * symlinks pointing outside the workspace.
    """
    real = _inside_workspace(candidate, refusal="cwd outside workspace")
    # The check on the filesystem comes *after* the containment check,
    # and inside it: the path is already known to be inside the
    # workspace, so the question that is left is only whether it is a
    # directory. (It also keeps the flow of the data obvious: resolve,
    # confirm the containment, then touch the file.)
    if not os.path.isdir(real):
        raise HTTPException(status_code=400, detail=f"cwd is not a directory: {candidate}")
    return real


def _safe_parent(candidate: str) -> str:
    """The directory an upload lands in, checked against the perimeter.

    The rule is the shell door's own: resolve the path, confirm it is
    inside the workspace, and only then ask what it is. Two things
    differ from the shell door, and both are about what the caller
    reads: the words say *directory* rather than *cwd*, and a
    directory that is not there is a 404 and not a 400 -- the client
    asked to put a file somewhere that does not exist, and that is a
    fact about the sandbox, not a malformed request.
    """
    real = _inside_workspace(candidate)
    if not os.path.isdir(real):
        raise HTTPException(status_code=404, detail=f"no such directory: {candidate}")
    return real


# ---------------------------------------------------------------------------
# tmux plumbing
# ---------------------------------------------------------------------------
# The environment variables the model's shell must never see.
#
# The agent needs its own token to authenticate the calls that arrive at
# its doors, and the model's shell inherits the agent's environment
# through the tmux server: tmux starts its server from the first client,
# and the server's environment is what every session's shell gets.
# Measured on 2026-10-29, a session's `env` printed the agent's token in
# plaintext — and the sandbox has unrestricted outbound network access, so
# a token in the model's hands is a token that can leave the host.
#
# The token stays in the agent's own environment (it has to be there); it
# is removed from the environment tmux hands to the model.
# See docs/SECURITY.md, "The sandbox is not a boundary".
_SECRET_ENV_MARKERS = ("TOKEN", "SECRET", "PASSWORD")


def _secret_env_names() -> list[str]:
    """The names of the environment variables that look like credentials."""
    return [name for name in os.environ if any(m in name.upper() for m in _SECRET_ENV_MARKERS)]


def _tmux_environment() -> dict[str, str]:
    """The environment the tmux client — and therefore its server — gets."""
    env = {name: value for name, value in os.environ.items() if name not in _secret_env_names()}
    # The model's shell gets the preinstalled python tree (numpy,
    # matplotlib, ...) that the image ships. The service's own
    # PYTHONPATH deliberately does not carry it: the tree has its own
    # pydantic and httpx, and shadowing the service's pinned
    # dependencies with them would break the service for a reason that
    # has nothing to do with the model.
    #
    # PYTHONPATH is one variable, so it is rewritten, not appended to
    # blindly -- the container's value ("/home/agent") stays, and the
    # tree goes in front of it.
    pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{PREINSTALLED_PYTHON_PATH}:{pythonpath}" if pythonpath else PREINSTALLED_PYTHON_PATH
    )
    return env


async def _tmux(*args: str) -> tuple[int, str, str]:
    """Run a tmux command asynchronously. Returns ``(returncode, stdout, stderr)``."""
    proc = await asyncio.create_subprocess_exec(
        "tmux",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_tmux_environment(),
    )
    stdout, stderr = await proc.communicate()
    return (
        proc.returncode or 0,
        stdout.decode("utf-8", "replace"),
        stderr.decode("utf-8", "replace"),
    )


async def _unscrub_tmux_server() -> None:
    """Take the credentials out of the tmux server's own environment.

    The server keeps the environment of the client that started it. When
    that client was this agent, the environment is already clean. But a
    server that was started earlier — by an older build, or by anything
    else in the container — still carries the secrets, and every session
    created after that inherits them. Unsetting them globally closes it.

    Runs before the first session is created, because the shell's
    environment is fixed when its pane is created.
    """
    for name in _secret_env_names():
        # `set-environment -u` unsets; a name the server does not know is
        # an error we do not care about.
        await _tmux("set-environment", "-g", "-u", name)


async def tmux_session_exists(name: str) -> bool:
    """Return True if a tmux session with the given name currently exists."""
    rc, _, _ = await _tmux("has-session", "-t", name)
    return rc == 0


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------
def _warn_about_the_privilege_mode(
    status: str | None = None,
    mountinfo: str | None = None,
) -> None:
    """Say something when sudo is installed — whether or not it works.

    The privilege mode (docs/SECURITY.md) has two halves: the image
    ships sudo, and the container's posture lets the setuid bit do its
    job. Turn on only one of them and the model gets an error it cannot
    interpret — *"sudo: the 'no new privileges' flag is set"* reads like
    a broken sandbox, not like a misconfiguration.

    A warning at startup is the difference between "the deployment is
    misconfigured" and "the sandbox is flaky".

    This is a plain function and it is called as one. It used to carry
    ``@asynccontextmanager``, which was wrong twice over: the decorator
    makes the *call* hand back a context manager, and the body only
    ran because the decorator's constructor called the function on the
    way there. ``async with`` on it raised ``TypeError: 'NoneType'
    object is not an async iterator`` — a plain function is not an
    async generator. The warning did print; it printed by accident, and
    a reader of the old code could not tell that from "it never runs".

    ``status`` and ``mountinfo`` are injectable for the tests; ``None``
    means "read it from /proc".
    """
    if shutil.which("sudo") is None:
        return
    if status is None:
        try:
            status = Path("/proc/self/status").read_text(encoding="utf-8", errors="replace")
        except OSError:
            logger.warning(
                "sudo is installed but /proc/self/status could not be read, "
                "so the privilege mode cannot be verified"
            )
            return
    no_new_privs, cap_bnd = parse_capability_status(status)
    verdict = sudo_posture(no_new_privs, cap_bnd)
    if verdict != "ok":
        logger.warning(
            "sudo is installed but the escalation would NOT work: %s — "
            "set AGENT_NO_NEW_PRIVILEGES=false and AGENT_CAP_DROP=SYS_ADMIN "
            "in the sandbox's environment and recreate the agent",
            verdict,
        )
    else:
        logger.warning(
            "the privilege mode is ON: a command in this sandbox can run "
            "`sudo su` and become root inside the container. "
            "PRIVATE, SECURED DEPLOYMENTS ONLY."
        )
    _warn_about_the_read_only_rootfs(mountinfo)


def _warn_about_the_read_only_rootfs(mountinfo: str | None = None) -> None:
    """Say something when the root shell would own a filesystem it cannot write.

    Escalation and usefulness are two different things. The privilege
    mode hands the model a root shell; in a read-only container that
    shell cannot install a package, edit ``/etc`` or write to ``/usr`` —
    ``apt-get`` needs all three. A model that tries ``apt-get install``
    gets *"Read-only file system"* and concludes the sandbox is broken,
    while the deployment is merely a half-root.

    A warning at startup is the difference between "the deployment is
    misconfigured" and "the sandbox is flaky".

    ``mountinfo`` is injectable for the tests; ``None`` means "read it
    from ``/proc/self/mountinfo``".
    """
    if mountinfo is None:
        try:
            mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace")
        except OSError:
            logger.warning(
                "/proc/self/mountinfo could not be read, so the root filesystem's "
                "writability cannot be verified"
            )
            return
    if rootfs_is_read_only(mountinfo):
        logger.warning(
            "the root filesystem is READ-ONLY: a root shell in this container "
            "cannot install packages (apt-get), edit /etc or write to /usr. "
            "Set AGENT_READ_ONLY=false in the sandbox's environment and "
            "recreate the agent if the model needs a usable root."
        )


async def lifespan(app: FastAPI):  # noqa: ARG001
    """Lifespan handler — startup/shutdown hooks.

    On **startup** we run a *reaper* pass: any session_id in
    :data:`SESSIONS` whose underlying tmux session has died is removed
    from the in-memory registry and the on-disk file is rewritten. This
    keeps stale entries from accumulating when the container is killed
    abruptly and the tmux server takes the sessions with it.

    On startup we do **not** kill tmux sessions either — the persisted
    registry is the source of truth and existing sessions will be
    re-attached on the first call to ``/sessions/{id}/exec`` (the
    auto-create path recreates a tmux backend if the session_id is known
    but the tmux process has died, using the persisted cwd).

    On shutdown we also **do not** kill tmux sessions. They are owned by
    the ``tmux`` server process, not by us — if the container is killed
    abruptly the kernel reaps them; if it shut down cleanly the next
    process can ``attach`` again. Killing on shutdown was the v2.1
    behaviour and it broke persistence across restarts.
    """
    reaped = await _reap_dead_sessions()
    _log_reaped_sessions(reaped)
    _warn_about_the_privilege_mode()
    # The MCP transport runs in a task group of its own, and it refuses
    # requests until that group exists. A mounted application does not
    # get a lifespan of its own, so the agent opens it.
    async with _mcp_lifespan():
        try:
            yield
        finally:
            # Best-effort flush so an in-flight session add doesn't get lost
            # on a clean restart. Skip if the loop is already shutting down.
            if SESSIONS:
                try:
                    await _save_sessions()
                except Exception as exc:  # noqa: BLE001
                    logger.error("final sessions flush failed: %s", exc)
            # The browser is a child process of this one, and it is warm
            # between calls. It goes with the agent.
            try:
                from agent_browser import shutdown as _browser_shutdown  # noqa: PLC0415

                await _browser_shutdown()
            except Exception:  # noqa: BLE001 - a shutdown must not raise
                logger.exception("the browser did not close cleanly")


def _log_reaped_sessions(reaped: list[str]) -> None:
    """Log the sessions the startup reaper dropped.

    The count and the ids are two different things: the count is a
    number, the ids are a list. Formatting the list with ``%d`` raised a
    TypeError inside the logging machinery, which swallowed the message
    and printed a formatting error instead of the line that says which
    sessions were dropped.

    The list is truncated: a machine that lost a thousand sessions
    would otherwise print a line a thousand ids long, and the log line
    that nobody can read is the same as no line at all. The count in
    the same line stays the true count.
    """
    if reaped:
        shown = ", ".join(reaped[:10])
        if len(reaped) > 10:
            shown += f", ... (+{len(reaped) - 10} more)"
        logger.info(
            "startup reaper dropped %d stale session(s): %s",
            len(reaped),
            shown,
        )


async def _reap_dead_sessions() -> list[str]:
    """Drop registry entries whose tmux backend no longer exists.

    Returns the list of session_ids that were removed. Single
    ``tmux list-sessions -F '#{session_name}'`` is O(1) round-trips
    regardless of registry size — the LLM can build up hundreds of
    chat sessions and we don't want startup to take seconds.
    """
    rc, out, _ = await _tmux("list-sessions", "-F", "#{session_name}")
    alive: set[str] = set()
    if rc == 0:
        alive = {line.strip() for line in out.splitlines() if line.strip()}
    dead: list[str] = []
    for sid, info in list(SESSIONS.items()):
        if info.get("tmux_name") not in alive:
            SESSIONS.pop(sid, None)
            # The session's own state goes with it: a task list and a
            # pending question belong to a session, and a session that
            # is gone must not leave them behind for the next one.
            TODO_LISTS.pop(sid, None)
            PENDING_QUESTIONS.pop(sid, None)
            SESSION_HISTORY.pop(sid, None)
            dead.append(sid)
    if dead:
        await _save_sessions()
    return dead


app = FastAPI(
    title="Sandbox Agent",
    version=__version__,
    description=__doc__,
    lifespan=lifespan,
)


# ---------------------------------------------------------------------------
# Request body size limit — defense in depth
# ---------------------------------------------------------------------------
# Reject any request whose body exceeds :data:`MAX_BODY_BYTES` with
# HTTP 413. The Pydantic ``max_length`` on the command field caps the
# *command* at 1 MB, but a hostile client could send a body that
# *parses* to a small command and yet weighs megabytes of padding.
# Without this guard the body lands in memory before Pydantic sees
# it. 2 MB is a generous ceiling (command is capped at 1 MB; the rest
# is JSON overhead).
#
# The guard counts the bytes as they arrive, not just the ones the
# client declared: a chunked body has no length to read, and reading
# only the header leaves exactly the case the limit exists for open.
# See :mod:`body_limit` for why it is an ASGI middleware.
#
# The upload door (``POST /files``) is the one exception, and it is an
# exception on purpose: it carries a *file*, not a command, and the file
# it exists to deliver is tens of megabytes. Its own ceiling is
# ``AGENT_UPLOAD_MAX_BYTES``; every other door keeps the 2 MB guard.
MAX_BODY_BYTES = 2 * 1024 * 1024

app.add_middleware(
    BodySizeLimit,
    limit=MAX_BODY_BYTES,
    overrides={"/files": UPLOAD_MAX_BYTES},
)


# ---------------------------------------------------------------------------
# Security headers — defense in depth
# ---------------------------------------------------------------------------
# The agent is bearer-token-authed and serves a tiny JSON surface, so most
# of the OWASP header set is irrelevant. We add the two that matter:
#   * X-Content-Type-Options: nosniff — stops the browser from MIME-sniffing
#     a JSON response into something executable if an attacker tricks a
#     user into opening the URL directly.
#   * Cache-Control: no-store — bearer-token responses must not be cached
#     by an intermediate proxy.
# X-Frame-Options / CSP / HSTS are intentionally omitted: this service
# has no UI and is not loaded in a browser.
@app.middleware("http")
async def _security_headers(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Cache-Control", "no-store")
    return response


# ---------------------------------------------------------------------------
# Authentication
# ---------------------------------------------------------------------------
_bearer = HTTPBearer(auto_error=False)


def _require_token(
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),  # noqa: B008
) -> str:
    """Bearer-token gate for every endpoint except ``/healthz``.

    The agent refuses to start serving if :data:`AGENT_TOKEN` is empty —
    fail-closed prevents an accidental unauthenticated deployment.
    Constant-time compare defeats timing attacks.
    """
    if not AGENT_TOKEN:
        logger.error("auth disabled but AGENT_TOKEN is empty — refusing all requests")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="agent not configured"
        )
    if is_placeholder(AGENT_TOKEN):
        logger.error(
            "auth disabled but AGENT_TOKEN is still the template placeholder — "
            "refusing all requests"
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="agent not configured"
        )
    if creds is None or creds.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if not _token_ok(creds.credentials):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return creds.credentials


def _token_ok(credentials: str | None) -> bool:
    """True when ``credentials`` are the agent's token.

    One comparison, two doors. The HTTP gate and the MCP gate both come
    here, so the two cannot drift apart — a token that opens the HTTP
    door opens the MCP door, and nothing else does.

    Constant-time compare defeats timing attacks. An empty token means
    "not configured", and then nothing matches: the agent is fail-closed
    and the MCP door is closed with it. A token that is still the
    template's placeholder is refused the same way — it is a published
    string, so a deployment carrying it has no secret, only the
    appearance of one.
    """
    if not AGENT_TOKEN or not credentials:
        return False
    if is_placeholder(AGENT_TOKEN):
        return False
    import hmac as _hmac

    return _hmac.compare_digest(credentials, AGENT_TOKEN)


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    """Liveness probe (no auth — required for k8s/docker healthchecks).

    Returns the minimum information needed for a probe to determine
    liveness. The workspace path and active-session count are *not*
    exposed here because the endpoint is unauthenticated — leaking
    the workspace path to an unauthenticated prober is a minor info
    leak that costs us nothing to remove. Operators who need the
    full diagnostic should hit :func:`list_sessions` with a bearer
    token instead.
    """
    return {"status": "ok"}


@app.get("/metrics", dependencies=[Depends(_require_token)])
async def metrics() -> Response:
    """Prometheus exposition.

    Authenticated like every other endpoint: the numbers are harmless,
    but an unauthenticated endpoint on a reachable port is a habit
    worth not having. Prometheus reads the token from a file
    (``bearer_token_file``) — see ``docker-compose.monitoring.yml``.
    """
    return Response(
        content=METRICS.render(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@app.get("/sessions", dependencies=[Depends(_require_token)])
async def list_sessions() -> dict[str, Any]:
    """List active sessions, reaping any whose tmux backend has died.

    Implementation note: a single ``tmux list-sessions -F '#{session_name}'``
    is O(1) round-trips regardless of how many sessions we know about.
    A naive O(n) loop of ``tmux has-session`` calls would be slow once
    the LLM has built up hundreds of chat sessions.
    """
    rc, out, _ = await _tmux("list-sessions", "-F", "#{session_name}")
    alive: set[str] = set()
    if rc == 0:
        alive = {line.strip() for line in out.splitlines() if line.strip()}
    dead: list[str] = []
    async with SESSIONS_LOCK:
        known = list(SESSIONS.items())
        for sid, info in known:
            if info["tmux_name"] not in alive:
                dead.append(sid)
        for sid in dead:
            SESSIONS.pop(sid, None)
            _forget_session_create_lock(sid)
    if dead:
        await _save_sessions()
    return {
        "sessions": [
            {
                "session_id": sid,
                "tmux_name": info["tmux_name"],
                "cwd": info.get("cwd"),
                "created": info["created"],
                "todo": todo_list_state(sid),
                "question": PENDING_QUESTIONS.get(sid),
            }
            for sid, info in known
        ]
    }


class CreateSession(BaseModel):
    """Request body for ``POST /sessions``."""

    session_id: str = Field(default="default", max_length=SESSION_ID_MAX_LEN)
    cwd: str | None = Field(
        default=None, description="Initial working directory. Must be inside the workspace."
    )


async def _create_or_adapt_session(sid: str, name: str, requested: str | None) -> dict[str, Any]:
    """Create the tmux session for ``sid`` or adopt the one that is alive.

    The caller must hold the creation lock of ``sid``. Two requests for
    the same id must not interleave here: the second one has to see the
    session the first one created and adopt it, not replace its window
    and claim a directory the pane is not running in.
    """
    # The tmux server may have just been started by an earlier call (tmux
    # starts it from its first client). Take the credentials out of its
    # environment before any pane is created, because a pane's
    # environment is fixed when the pane is created.
    await _unscrub_tmux_server()
    if await tmux_session_exists(name):
        # The pane is alive. Two cases, and they used to be one:
        #
        # * the registry knows the session — nothing to do;
        # * the registry does not know it (the sessions file is rebuilt
        #   after a restart and it can be stale) — the session is
        #   **adopted**, not replaced. The old code created a new window
        #   in the requested directory and killed the old one, so the
        #   shell state the user had built up (a ``cd``, an ``export``, a
        #   running build) was silently destroyed, and the registry then
        #   recorded the requested directory instead of the pane's real
        #   one.
        live = await _pane_cwd(name)
        if requested and live and requested != live:
            # The directory of a running session is not a parameter the
            # caller can set from the outside. Saying so is the only
            # honest answer: the alternative is running the command
            # somewhere the caller did not ask for, without a word.
            raise HTTPException(
                status_code=409,
                detail=(
                    f"the session {sid} is running in {live}; its directory is not a parameter "
                    f"that can be changed from the outside. Use a new session_id to run "
                    f"in {requested}."
                ),
            )
        adopted: str | None = None
        async with SESSIONS_LOCK:
            if sid not in SESSIONS:
                adopted = live or requested or WORKSPACE_REAL
                SESSIONS[sid] = {"tmux_name": name, "created": time.time(), "cwd": adopted}
        if adopted is not None:
            await _save_sessions()
            logger.info("session.adopt sid=%s cwd=%s", sid, adopted)
        async with SESSIONS_LOCK:
            known_cwd = SESSIONS.get(sid, {}).get("cwd")
        return {
            "session_id": sid,
            "tmux_name": name,
            "existed": True,
            "cwd": known_cwd,
        }
    cwd = requested or _persisted_cwd(sid) or WORKSPACE_REAL
    rc, _, err = 0, "", ""
    for _attempt in range(3):
        rc, _, err = await _tmux(
            "new-session",
            "-d",
            "-s",
            name,
            "-c",
            cwd,
            "-x",
            str(PANE_WIDTH),
            "-y",
            str(PANE_HEIGHT),
        )
        if rc == 0:
            break
        # A concurrent request may have created the same session in the
        # meantime; that is a success, not a failure.
        if await tmux_session_exists(name):
            rc = 0
            break
        await asyncio.sleep(0.3)
    if rc != 0:
        raise HTTPException(status_code=500, detail=f"tmux new-session failed: {err}")

    # The scrollback depth is what makes the stdout budget deliverable,
    # and in tmux it is a session option that applies **only to panes
    # created after it is set**. The pane above was created before the
    # option could be set — the option lives on the server, and a server
    # that has just started refuses commands for a moment (and refuses
    # them for good if it has no sessions, because it exits when empty).
    #
    # So the option is set on the session, a new pane is created to
    # inherit it, and the first pane is dropped. The new pane is the
    # session's current window, so every later command goes to it.
    await _tmux("set-option", "-t", name, "history-limit", str(HISTORY_LIMIT_LINES))
    rc_window, _, _ = await _tmux("new-window", "-t", name, "-c", cwd)
    if rc_window == 0:
        # The original pane was window 0; the new one is the current
        # window and the session's only window once 0 is gone.
        await _tmux("kill-window", "-t", f"{name}:0")
    else:
        logger.warning("session.window_replace_failed sid=%s", sid)
    # Cheap insurance: the scrollback depth is what makes the stdout
    # budget deliverable, so a pane that did not inherit it is worth
    # shouting about. It is not fatal — output that does not fit is
    # reported as truncated rather than silently shortened.
    actual = await _pane_history_limit(name)
    if actual and actual != HISTORY_LIMIT_LINES:
        logger.warning(
            "session.scrollback_mismatch sid=%s pane=%s expected=%s",
            sid,
            actual,
            HISTORY_LIMIT_LINES,
        )
    async with SESSIONS_LOCK:
        SESSIONS[sid] = {"tmux_name": name, "created": time.time(), "cwd": cwd}
    await _save_sessions()
    logger.info("session.create sid=%s cwd=%s", sid, cwd)
    return {"session_id": sid, "tmux_name": name, "existed": False, "cwd": cwd}


@app.post("/sessions", dependencies=[Depends(_require_token)])
async def create_session(body: CreateSession) -> dict[str, Any]:
    """Create a new tmux-backed session or attach to an existing one.

    The ``cwd`` field, if provided, is symlink-resolved and must lie inside
    :data:`WORKSPACE_REAL`. This is the only path-traversal protection in
    the service — never loosen it without an explicit threat-model update.

    Two requests for the same id are serialized by the creation lock of
    that id: the second one adopts the session the first one made instead
    of racing it into a second pane.
    """
    sid = safe_id(body.session_id)
    name = tmux_name(sid)
    requested = _safe_cwd(body.cwd) if body.cwd else None
    lock = await _session_create_lock(sid)
    async with lock:
        return await _create_or_adapt_session(sid, name, requested)


@app.delete("/sessions/{session_id}", dependencies=[Depends(_require_token)])
async def delete_session(session_id: str) -> dict[str, str]:
    """Kill a tmux session and remove it from the registry. Idempotent."""
    sid = safe_id(session_id)
    name = tmux_name(sid)
    await _tmux("kill-session", "-t", name)
    async with SESSIONS_LOCK:
        SESSIONS.pop(sid, None)
    _forget_session_create_lock(sid)
    await _save_sessions()
    logger.info("session.delete sid=%s", sid)
    return {"deleted": sid}


class ExecRequest(BaseModel):
    """Request body for ``POST /sessions/{id}/exec``."""

    command: str = Field(
        ..., min_length=1, max_length=MAX_COMMAND_LEN, description="Shell command to execute."
    )
    timeout: int = Field(
        default=DEFAULT_TIMEOUT,
        ge=1,
        le=MAX_TIMEOUT,
        description="Max seconds to wait for completion.",
    )


@app.post("/sessions/{session_id}/exec", dependencies=[Depends(_require_token)])
async def exec_cmd(session_id: str, body: ExecRequest) -> dict[str, Any]:
    """Run a shell command in the session, return captured stdout and exit code.

    A unique marker is appended to the command so we know when the shell has
    finished producing output and can read the exit code from ``$?``. The
    marker line is stripped from the returned stdout.

    On timeout, the partial output is returned with ``exit_code=None`` and
    ``timed_out=True`` so the caller can decide whether to retry.
    """
    METRICS.inc("exec_total")
    sid = safe_id(session_id)
    name = tmux_name(sid)

    # C1 (sandbox-recommendations): log a preview of the command itself
    # in addition to its length, so post-incident audit can reconstruct
    # what the LLM actually ran. ``cmd_preview`` is truncated to 200 chars
    # so a runaway 1 MB command does not flood the log; the
    # ``cmd_len=N`` field preserves the original length for inspection.
    #
    # The preview is redacted before it is logged. A command that carries
    # a token — ``export API_KEY=…``, ``curl -H "Authorization: Bearer …"``
    # — would otherwise write that token into the log file, where it
    # stays readable by everything that can read the logs. The names
    # survive the redaction, so the log still says what the command did.
    cmd_preview = redact_secrets(
        body.command
        if len(body.command) <= 200
        else body.command[:200] + f"... (+{len(body.command) - 200} bytes)"
    )

    # A command whose text is not a complete shell command leaves the
    # session's shell waiting for the rest of the line, and the protocol
    # that follows is swallowed as part of it. The session is then stuck:
    # every later command is queued behind the unfinished one, and the
    # only thing that frees the session is a restart of the container.
    # Refuse before the command is typed — a stuck shell cannot be
    # unf-stuck by the caller.
    stuck_reason = await asyncio.to_thread(command_would_stick, body.command)
    if stuck_reason:
        METRICS.inc("exec_refused_total")
        logger.warning(
            "exec.refused sid=%s reason=%s cmd=%r",
            sid,
            stuck_reason,
            cmd_preview,
        )
        return {
            "stdout": "",
            "stderr": f"the command was not run: it {stuck_reason}",
            "exit_code": None,
            "timed_out": False,
            "duration_ms": 0,
            "refused": True,
            "command_started": False,
        }

    if not await tmux_session_exists(name):
        # Auto-create — this is what makes the API forgiving for clients that
        # don't explicitly create a session first.  No directory is named
        # here: a session that is known comes back in the directory it
        # had, and a session that is not known starts in the workspace
        # root.
        await create_session(CreateSession(session_id=sid))

    marker = f"__AGENT_DONE_{new_marker_token()}__"
    # A second marker, printed BEFORE the command runs. It is the proof
    # that the capture still contains the beginning of the output. When the
    # pane overflows, tmux drops the OLDEST lines — the beginning — and
    # hands back a fragment that looks like a whole result. Without this
    # marker there is no way to tell that apart from a short command, so
    # the caller would read the tail of a file and believe it read the
    # file. With it, the loss is detected and reported.
    begin_marker = f"__AGENT_BEGIN_{new_marker_token()}__"
    # The variable that carries the exit code from the command to the
    # completion marker. It is named after a random token so that the
    # shell's echo of the bookkeeping line can be recognised and cut away
    # from the output — otherwise the caller receives the internals of
    # the protocol along with the command's own output.
    ec_var = f"__AGENT_EC_{new_marker_token()}__"
    # The command runs inside a brace group whose stdin is /dev/null, so
    # it cannot read the protocol lines that follow it in the terminal's
    # input buffer. Without that, a command that reads stdin — `read x`,
    # `apt-get` — swallows the completion marker and the caller gets a
    # timeout instead of an answer.
    full_cmd, grouped = build_exec_block(body.command, begin_marker, ec_var, marker)
    # ``send-keys -l`` writes the command as a literal string. Without
    # ``-l`` tmux interprets special tokens (``C-c``, ``Enter``, ``Tab``,
    # arrow keys, etc.) which can silently corrupt or terminate the
    # command — e.g. ``git commit -m "Press Enter to continue"`` would
    # fire the Enter mid-message. Two-step write avoids the issue
    # regardless of the command content.
    # Snapshot the scrollback depth *before* the command runs. The delta
    # after it finishes is exactly how many lines this command pushed
    # into the history, and that is what bounds the capture. Without it
    # the "stdout" of a command is the whole session transcript: the
    # scrollback is shared by every command of the session, so a plain
    # "capture the tail" hands back the previous commands' output as
    # well — which is how a 200-byte command could come back carrying
    # half a megabyte of somebody else's history.
    history_before = await _history_size(name)

    await _tmux("send-keys", "-t", name, "-l", full_cmd)
    await _tmux("send-keys", "-t", name, "Enter")
    # The command that ran is remembered, so the recall can find it
    # later. It is remembered after it was typed: a command that was
    # refused never ran and is not in the history.
    remember_command(sid, body.command)

    start = time.time()
    output = ""
    # The completion marker has to be matched in its PRINTED form, as a
    # whole line: ``__AGENT_DONE_xxxxxxxx__=0``. A plain substring search
    # matches the marker inside the ECHO of the command that prints it —
    # the shell reflects the typed line into the pane, and that echo is
    # visible long before the command has produced anything. Matching the
    # echo meant the poll could stop on a pane that held a fraction of the
    # output: the capture was taken while tmux was still filling the
    # scrollback, and the caller got a truncated stdout with no marker and
    # no error. Because tmux processes the pty stream in order, seeing the
    # PRINTED marker means everything before it was already absorbed.
    printed_marker = re.compile(rf"(?m)^{re.escape(marker)}=(-?\d+)\r?$")
    # The poll only needs to see the tail, where the completion marker is.
    # Capturing the whole scrollback every 300 ms would copy megabytes per
    # poll for no reason, so the full capture happens once, at the end.
    while time.time() - start < body.timeout:
        rc, out, _ = await _tmux("capture-pane", "-t", name, "-p", "-S", f"-{_POLL_LINES}")
        if rc == 0 and printed_marker.search(out):
            break
        await asyncio.sleep(0.3)
    else:
        # Timed out — return whatever we have so the model can decide.
        capture = await _capture_command_output(name, history_before)
        output, _, head_survived = _extract_command_output(
            capture, begin_marker, marker, ec_var, grouped
        )
        if not head_survived:
            # The begin marker is not in the capture. Two very different
            # situations produce that, and they must not be confused:
            #
            #   * the command never started — the shell was busy running
            #     something else, so the input is still queued. The pane
            #     holds the PREVIOUS command's output, and handing it
            #     back as this command's stdout is a lie: the caller
            #     reads another command's output as its own.
            #   * the command's own output was so long that it pushed
            #     the marker out of the scrollback.
            #
            # The full scrollback tells them apart: the marker is still
            # in there — together with this command's complete output —
            # unless the output overflowed the history.
            full = await _capture_full_pane(name)
            full_output, _, full_head_survived = _extract_command_output(
                full, begin_marker, marker, ec_var, grouped
            )
            if full_head_survived:
                # The command did run — the bounded capture was simply
                # too small to hold its beginning.
                output = full_output
                head_survived = True
            elif not await _scrollback_is_full(name):
                # The marker was never printed and the history did not
                # overflow: the shell never got to the command. The pane
                # belongs to whoever ran before — do not hand it over.
                #
                # Two states look exactly the same from here, and they
                # need different answers:
                #
                #   * the shell is running another command — the session
                #     is busy, and this command waits in the terminal's
                #     input buffer;
                #   * the shell is waiting for the rest of an unfinished
                #     command — the session is stuck, and it stays stuck
                #     until somebody interrupts the shell.
                #
                # A pane whose last line is nothing but a prompt is the
                # second case: the shell is at a prompt, so nothing is
                # running, and interrupting it cannot kill anybody's
                # work. The first case shows the command's echo or its
                # output as the last line, and is left alone.
                #
                # The shell's own ">" is only a prompt in a shell where
                # the protocol has never run. Once it has, that ">" is a
                # program's output — and interrupting on it would kill
                # a working command and call it a reset.
                protocol_ran = bool(SESSIONS.get(sid, {}).get("protocol"))
                if await _reset_a_stuck_shell(name, protocol_ran=protocol_ran):
                    duration_ms = int((time.time() - start) * 1000)
                    METRICS.inc("exec_timeouts_total")
                    METRICS.inc("exec_stuck_resets_total")
                    logger.warning(
                        "exec.stuck_reset sid=%s duration_ms=%d cmd_len=%d cmd=%r",
                        sid,
                        duration_ms,
                        len(body.command),
                        cmd_preview,
                    )
                    return {
                        "stdout": "",
                        "stderr": _STUCK_NOTICE,
                        "exit_code": None,
                        "timed_out": True,
                        "duration_ms": duration_ms,
                        "command_started": False,
                    }
                duration_ms = int((time.time() - start) * 1000)
                METRICS.inc("exec_timeouts_total")
                logger.warning(
                    "exec.not_started sid=%s duration_ms=%d cmd_len=%d cmd=%r",
                    sid,
                    duration_ms,
                    len(body.command),
                    cmd_preview,
                )
                return {
                    "stdout": "",
                    "stderr": _BUSY_NOTICE,
                    "exit_code": None,
                    "timed_out": True,
                    "duration_ms": duration_ms,
                    "command_started": False,
                }
        if head_survived:
            # The protocol's first line ran, so from now on the shell's
            # own ">" is a program's output and not a continuation
            # prompt in this session.
            await _note_the_protocol_ran(sid)
        if not head_survived and output.strip():
            # The pane overflowed and the beginning of the output is
            # gone. Say so, loudly and first, instead of handing back a
            # fragment that reads like a complete result.
            output = _HEAD_LOST_NOTICE + output
        output = _truncate_output(output)
        duration_ms = int((time.time() - start) * 1000)
        METRICS.inc("exec_timeouts_total")
        logger.warning(
            "exec.timeout sid=%s duration_ms=%d cmd_len=%d cmd=%r",
            sid,
            duration_ms,
            len(body.command),
            cmd_preview,
        )
        return {
            "stdout": output,
            "stderr": "",
            "exit_code": None,
            "timed_out": True,
            "duration_ms": duration_ms,
            "command_started": True,
        }

    # The poll saw the completion marker in the tail. Now take the full
    # capture — this is where the beginning of the output lives, and the
    # only way to tell whether it survived the scrollback.
    capture = await _capture_command_output(name, history_before)
    output, exit_code, head_survived = _extract_command_output(
        capture, begin_marker, marker, ec_var, grouped
    )
    if not head_survived and output.strip():
        # The bounded capture is sized by the *growth* of the scrollback
        # during the command, and that growth is a bad measure when the
        # scrollback was already nearly full: the command's output took
        # the place of the old lines instead of adding to them, so the
        # growth is a fraction of what the command printed — and the
        # capture stops short of the beginning.
        #
        # The whole output is in the scrollback. So the full scrollback
        # is read — the same fallback the timeout path takes — and the
        # answer is the whole output rather than a fragment with a
        # notice in front of it.
        full = await _capture_full_pane(name)
        full_output, full_exit_code, full_head_survived = _extract_command_output(
            full, begin_marker, marker, ec_var, grouped
        )
        if full_head_survived:
            output, exit_code, head_survived = full_output, full_exit_code, True
    if not head_survived and output.strip():
        # The pane overflowed and the beginning of the output is gone.
        # Say so, loudly and first, instead of handing back a fragment
        # that reads like a complete result.
        output = _HEAD_LOST_NOTICE + output
    # The completion marker is printed by the protocol's last line, so
    # the protocol ran: the shell's own ">" is no longer a continuation
    # prompt in this session.
    await _note_the_protocol_ran(sid)
    output = _truncate_output(output)
    duration_ms = int((time.time() - start) * 1000)
    logger.info(
        "exec sid=%s exit=%s duration_ms=%d cmd_len=%d cmd=%r",
        sid,
        exit_code,
        duration_ms,
        len(body.command),
        cmd_preview,
    )
    return {
        "stdout": output,
        "stderr": "",
        "exit_code": exit_code,
        "timed_out": False,
        "duration_ms": duration_ms,
        "command_started": True,
    }


#: How many lines the completion poll looks at. The completion marker is
#: printed last, so it is always within the tail — the poll does not need
#: the whole scrollback, and copying megabytes every 300 ms would be
#: pointless work.
_POLL_LINES = 64

#: Prepended to the output when the beginning of it did not survive the
#: scrollback. Loud, and first, so a caller that only reads the first
#: line of the result still learns that the result is a fragment.
_HEAD_LOST_NOTICE = (
    "[the beginning of this output no longer fits in the session "
    "scrollback — what follows is only its tail]\n"
)

#: Returned in ``stderr`` when the command never ran because the session
#: was busy with another one. The stdout stays empty on purpose: the pane
#: still holds the *previous* command's output, and handing that back as
#: this command's stdout is a lie the caller cannot detect. A model that
#: reads it quotes the other command's output as if it were its own.
#:
#: The notice names the way out. "The session is busy" on its own leaves
#: the caller (a model, most of the time) with nothing to do but guess,
#: and the guess it usually makes — retry the same session — lands on the
#: same refusal.
_BUSY_NOTICE = (
    "the command did not start: the session is busy running another command, "
    "so this one is queued and will run once the session is free. To run it "
    "now, use a different session_id."
)

#: Returned in ``stderr`` when the shell was waiting for the rest of an
#: unfinished command and has been interrupted. The command did not run
#: and cannot run: the shell had swallowed it.
_STUCK_NOTICE = (
    "the command did not start: the shell was waiting for the rest of an "
    "unfinished command (an unterminated quote, an unclosed brace or an "
    "unclosed here-document) and has been reset. The command was not run "
    "— send it again."
)


async def _history_size(name: str) -> int:
    """How many lines the session's scrollback holds right now.

    The value is the yardstick for "how much did *this* command print".
    tmux's ``capture-pane -S -N`` takes N lines of history plus the
    visible pane, so the difference between the depth before and after a
    command is exactly the number of lines that command pushed out of
    the visible area — and therefore the number of lines its output
    occupies, once the visible pane's own share is added back.
    """
    rc, out, _ = await _tmux("display-message", "-p", "-t", name, "#{history_size}")
    if rc != 0:
        return 0
    try:
        return int(out.strip())
    except ValueError:
        return 0


async def _pane_history_limit(name: str) -> int:
    """The scrollback depth the pane was created with. 0 when unknown."""
    rc, out, _ = await _tmux("display-message", "-p", "-t", name, "#{history_limit}")
    if rc != 0:
        return 0
    try:
        return int(out.strip())
    except ValueError:
        return 0


async def _pane_cwd(name: str) -> str | None:
    """The directory the pane is in right now. None when it cannot be read.

    The registry remembers the directory a session was *created* in; the
    shell moves (``cd``) and the registry does not follow. The live path
    is the only honest answer to "where will this command run" — and the
    only one that lets a caller be told the truth instead of being
    quietly given a different directory.
    """
    rc, out, _ = await _tmux("display-message", "-p", "-t", name, "#{pane_current_path}")
    if rc != 0:
        return None
    path = out.strip()
    if path.endswith(" (deleted)"):
        # tmux marks a pane whose directory is gone. The mark is about
        # the directory, not about the path: the path is still the path
        # the shell is in, and comparing it with a requested directory
        # has to work.
        path = path[: -len(" (deleted)")]
    if not path.startswith("/"):
        # tmux answers with a path or with nothing. Anything else is
        # not a directory, and treating it as one would make the
        # comparison below meaningless.
        return None
    return path or None


async def _capture_command_output(name: str, history_before: int) -> str:
    """Capture the pane, bounded to the lines this command produced.

    ``capture-pane -S -N`` returns N lines of scrollback *plus* the
    visible pane. N is the growth of the scrollback since the command
    started, so the capture covers the command's own output and nothing
    older — with the exception of the previous command's tail, which is
    still sitting in the visible pane; that part is cut away by the
    begin marker in :func:`_extract_command_output`.
    """
    history_after = await _history_size(name)
    depth = max(1, min(history_after - history_before, CAPTURE_DEPTH_LINES))
    _, out, _ = await _tmux("capture-pane", "-t", name, "-p", "-S", f"-{depth}")
    return out


async def _capture_full_pane(name: str) -> str:
    """Capture the whole scrollback plus the visible pane.

    ``-S -`` means "start at the beginning of the history". The capture
    is bounded by the pane's history limit, so it cannot grow without
    end — but it is bigger than the bounded capture, and it is read only
    on the slow path (a command that did not finish), never on the hot
    path.
    """
    _, out, _ = await _tmux("capture-pane", "-t", name, "-p", "-S", "-")
    return out


async def _pane_tail(name: str, lines: int = 20) -> list[str]:
    """The last non-empty lines of a pane.

    Bounded on purpose: the question this answers — "is the shell at a
    prompt?" — is about the end of the pane, and the whole scrollback is
    a needless copy.
    """
    rc, out, _ = await _tmux("capture-pane", "-t", name, "-p", "-S", f"-{lines}")
    if rc != 0:
        return []
    return [line for line in out.splitlines() if line.strip()]


async def _note_the_protocol_ran(sid: str) -> None:
    """Record that the agent's protocol ran in this session's shell.

    The protocol's first line installs the agent's own continuation
    prompt (``PS2``).  From that moment on, the shell's default ``>`` is
    a program's output and not the shell waiting for the rest of a line
    — so the stuck-shell heal must not fire on it.

    The flag lives in the session registry, because the question is
    about *this shell*: a session that is created anew gets a new
    shell, and its registry entry starts without the flag.
    """
    session = SESSIONS.get(sid)
    if not session or session.get("protocol"):
        return
    session["protocol"] = True
    await _save_sessions()


async def _pane_is_waiting_for_input(name: str, protocol_ran: bool = False) -> bool:
    """Is the shell sitting there, waiting for the rest of a line?

    Two things have to hold.  tmux must report the *shell* as the
    foreground process — anything else means a command is running.  And
    the pane must end with the shell's **continuation prompt**.

    Which continuation prompt depends on the shell.  The agent's
    protocol installs its own marker (``PS2``), and that marker is
    printed by nothing else: "the shell is waiting for the rest of the
    line" is something one can *look at*.  The shell's own default is
    ``>``, and a program is free to print it — so the default only means
    "waiting" in a shell where the protocol has never run.  Once it has
    run, a bare ``>`` at the end of the pane is a program's output, and
    a working command must not be interrupted because of it.

    The old rule was "the last line looks like a prompt", and it was
    wrong: ``while true; do echo 'tick$'; done`` runs in the shell
    itself (a builtin loop forks nothing, so tmux reports the shell),
    and its output ends with ``$`` — so a *working* command was
    interrupted and the caller was told the shell had been waiting.
    The marker cannot be printed by accident, and that is the whole
    point of it.
    """
    rc, current, _ = await _tmux("display-message", "-p", "-t", name, "#{pane_current_command}")
    if rc != 0 or not is_a_shell_name(current or ""):
        return False
    tail = await _pane_tail(name)
    if not tail:
        return False
    if is_a_continuation_prompt(tail[-1]):
        return True
    if protocol_ran:
        # The protocol installed its own marker in this shell, so the
        # shell's default prompt is no longer what a waiting shell
        # shows.  A bare ">" here is a program's output.
        return False
    return is_a_default_continuation_prompt(tail[-1])


async def _pane_is_idle(name: str) -> bool:
    """Is the shell back at a prompt, with nothing running?

    The loose question, and the right one *after* an interrupt: has the
    shell come back to a prompt?  Here any prompt will do — the point
    is not whether the shell is waiting for input, but whether the
    interrupt freed it.
    """
    rc, current, _ = await _tmux("display-message", "-p", "-t", name, "#{pane_current_command}")
    if rc != 0 or not is_a_shell_name(current or ""):
        return False
    tail = await _pane_tail(name)
    if not tail:
        return False
    return looks_like_a_bare_prompt(tail[-1])


async def _reset_a_stuck_shell(name: str, protocol_ran: bool = False) -> bool:
    """Free a shell that waits for the rest of an unfinished command.

    The shell is interrupted, which makes it forget the line it is
    reading. That is only safe when nothing is running, and the caller
    checks that first — the pane must end with the shell's continuation
    prompt, and the shell must be the foreground process.

    ``protocol_ran`` says whether the agent's protocol has already run
    in this shell: from that moment on the shell's own ``>`` is a
    program's output, and interrupting on it would kill a working
    command.

    Returns True when the shell is back at a prompt afterwards: the
    session is usable again. Returns False when the shell was busy
    after all, and nothing was touched.
    """
    if not await _pane_is_waiting_for_input(name, protocol_ran=protocol_ran):
        return False
    await _tmux("send-keys", "-t", name, "C-c")
    await asyncio.sleep(0.2)
    return await _pane_is_idle(name)


async def _scrollback_is_full(name: str) -> bool:
    """Is the scrollback at its limit, so that old lines are being dropped?

    This is the tiebreaker between two failures that look the same from
    the outside: a command that never started (the shell was busy) and a
    command whose output was so long that it pushed the begin marker out
    of the history. Only the second one can overflow the history, so
    "the history is full" tells the two apart.
    """
    limit = await _pane_history_limit(name)
    if limit <= 0:
        return False
    return await _history_size(name) >= limit


def _extract_command_output(
    capture: str, begin_marker: str, done_marker: str, ec_var: str, grouped: bool = False
) -> tuple[str, int | None, bool]:
    """Cut this command's output out of a pane capture.

    Three markers play a role here and none of them may be matched
    loosely.

    ``done_marker`` is printed as ``__AGENT_DONE_xxxxxxxx__=0`` on a line
    of its own. The *echo* of the command that prints it contains the
    same string inside a longer line, so the marker is matched in its
    printed form only — a loose match fires on the echo, which is
    visible in the pane long before the command has produced anything.

    ``ec_var`` names the variable that carries the exit code. The shell
    echoes that bookkeeping line, and everything after it is protocol
    bookkeeping rather than command output, so the region is cut there.

    ``begin_marker`` is printed before the command runs. Everything
    before it in the capture belongs to earlier commands or to the echo
    of the command line, so the capture is cut at the marker. If the
    marker is gone, the pane overflowed and only the tail of the output
    is left — which has to be reported, not passed off as a whole
    result.

    ``grouped`` says the command ran inside a brace group. Two things
    change then. The shell parses the whole group before it runs any of
    it, so the command's output arrives *after* the line that closes
    the group — and that line carries the bookkeeping. The bookkeeping
    line is therefore dropped on its own, with the output kept, and the
    shell's redraw of the line that opens the group is cut away too.
    What is left is exactly what the caller got before the group
    existed.

    Returns ``(output, exit_code, head_survived)``.
    """
    exit_code: int | None = None
    region = capture
    # The last printed marker wins: a command that prints a marker of
    # its own first must not be able to confuse the parser.
    done_hits = list(re.finditer(rf"(?m)^{re.escape(done_marker)}=(-?\d+)\r?$", capture))
    if done_hits:
        last = done_hits[-1]
        exit_code = int(last.group(1))
        region = capture[: last.start()]

    # Cut the protocol bookkeeping: the shell echoes the line that
    # captures the exit code, and the echo of the line that prints the
    # completion marker follows it — both are noise for the caller.
    #
    # The FIRST occurrence is the right cut point, and the ORDER of the
    # two cuts matters. The terminal echoes the raw typed text at the
    # top of the pane, without the prompt — that block sits above the
    # printed begin marker and is removed by the cut below. What is
    # left is the shell's own redraw of each line, and the first of
    # those is the bookkeeping line. Cutting the bookkeeping first
    # would cut the raw echo instead and leave both the bookkeeping
    # and the beginning of the output in the result.
    head_survived = True
    begin_hit = re.search(rf"(?m)^{re.escape(begin_marker)}\r?$", region)
    if begin_hit:
        region = region[begin_hit.end() :]
    else:
        head_survived = False

    ec_hits = list(re.finditer(rf"(?m)^.*?{re.escape(ec_var)}.*$", region))
    if ec_hits:
        if grouped:
            # The bookkeeping sits on the line that closes the group, and
            # the shell parses the whole group before running any of it —
            # so the command's output arrives *after* that line. Drop the
            # line itself and keep what follows it. Cutting the other way
            # (dropping everything from the line on) would take the
            # output with it.
            hit = ec_hits[0]
            end = region.find("\n", hit.end())
            region = region[: hit.start()] + (region[end + 1 :] if end != -1 else "")
        else:
            region = region[: ec_hits[0].start()]

    if grouped:
        region = _strip_group_open(region)

    region = _strip_continuation_prompts(region)

    return region.strip("\n"), exit_code, head_survived


def _strip_continuation_prompts(region: str) -> str:
    """Remove the lines where the shell printed its continuation prompt.

    The protocol installs its own ``PS2`` (a marker), and the shell
    prints it when it reads a line that is not a complete command.  The
    marker is there to make the waiting state *visible*; it is still
    the shell's output, and the caller never saw it before, so it is
    cut away like the rest of the protocol's bookkeeping.

    Two shapes reach the caller:

    * the **bare** marker — the shell is waiting for the rest of a line
      and has printed nothing else.  This is the case the marker was
      installed for, and the line is cut;
    * the marker **in front of the redrawn line** — every line of a
      multi-line command is a continuation, so every one of them comes
      back with the marker in front of it.  The line carries the text
      of the command the caller has just sent, and the caller knows it
      already; keeping the marker would put a protocol token in front
      of the caller's own command in the model's context.

    So the marker is cut and the **redraw stays**: the stdout contract
    includes the shell's echo of the command line, and the echo is the
    caller's own text.  What the caller does not get is the protocol's
    token in front of it.
    """
    if CONTINUATION_PROMPT not in region:
        return region
    lines = region.split("\n")
    kept: list[str] = []
    for line in lines:
        if line.startswith(CONTINUATION_PROMPT):
            rest = line[len(CONTINUATION_PROMPT) :]
            if not rest.strip():
                # The bare marker: the shell is waiting, and the line
                # is nothing but protocol.
                continue
            line = rest
        kept.append(line)
    return "\n".join(kept)


def _strip_group_open(region: str) -> str:
    """Remove the shell's redraw of the line that opens the brace group.

    The group is opened by a line of its own, so the first line of the
    region is that line — the prompt followed by a ``{``. It is
    protocol, not output: without this cut the caller's stdout would
    grow a line it never had before.

    Only a line that ends in ``{`` is removed. If the pane scrolled and
    the line is gone, the first line is the redraw of the command
    itself, and it stays.
    """
    lines = region.split("\n")
    index = 0
    while index < len(lines) and not lines[index].strip():
        index += 1
    if index < len(lines) and lines[index].rstrip().endswith("{"):
        del lines[index]
    return "\n".join(lines)


def _truncate_output(s: str) -> str:
    """Bound the size of returned stdout to avoid OOM in callers.

    Truncates at the *byte* level, not character level, so we never return
    more than :data:`MAX_OUTPUT_BYTES` of UTF-8 data — the proxy and
    Open WebUI would otherwise blow up on ``find /`` or similar.
    """
    encoded = s.encode("utf-8", "replace")
    if len(encoded) <= MAX_OUTPUT_BYTES:
        return s
    truncated = encoded[:MAX_OUTPUT_BYTES].decode("utf-8", "replace")
    return truncated + f"\n\n[output truncated at {MAX_OUTPUT_BYTES} bytes]"


@app.get("/sessions/{session_id}/capture", dependencies=[Depends(_require_token)])
async def capture_pane(
    session_id: str, lines: int = Query(default=100, ge=1, le=10000)
) -> dict[str, str]:
    """Return the last ``lines`` lines of the session's tmux scrollback.

    Dedicated endpoint — does not spawn a shell, so it's safe to call from
    a high-frequency WebSocket poll loop. The old ``/output`` alias below
    is kept for backwards compatibility.
    """
    sid = safe_id(session_id)
    name = tmux_name(sid)
    if not await tmux_session_exists(name):
        raise HTTPException(status_code=404, detail=f"session not found: {sid}")
    # Cap at CAPTURE_PANE_LINES regardless of what the caller asks for
    # so a single WebSocket poll can't OOM the container.
    # The second bound is the stdout budget expressed in lines: a line of
    # a 200-column pane is 200 bytes, so this many lines cannot exceed
    # the budget. Without it, /capture would be a door around the limit
    # that /exec honours — a client could pull three times the budget
    # through here and nothing would say so.
    effective = min(lines, CAPTURE_PANE_LINES, max(1, MAX_OUTPUT_BYTES // PANE_WIDTH))
    _, out, _ = await _tmux("capture-pane", "-t", name, "-p", "-S", f"-{effective}")
    return {"output": out}


@app.get("/sessions/{session_id}/output", dependencies=[Depends(_require_token)])
async def tail_output(
    session_id: str, lines: int = Query(default=100, ge=1, le=10000)
) -> dict[str, str]:
    """Alias of :func:`capture_pane` kept for backwards compatibility."""
    return await capture_pane(session_id, lines=lines)


# ---------------------------------------------------------------------------
# Binary transfers
# ---------------------------------------------------------------------------
# Text and bytes take different roads on purpose.
#
# stdout travels through a terminal pane: it is text, it is wrapped, it is
# bounded by the scrollback, and it is only as large as the budget allows.
# A binary cannot go that way — base64 through a pane costs 4/3 in size and
# loses the beginning of the payload when the pane overflows, silently.
#
# So bytes get their own door. The file is read from disk and streamed out
# as-is: no encoding, no pane, no scrollback, no size ceiling from the
# transport. The only limit is policy (AGENT_BINARY_LIMIT), and the client
# can pull a file of any size in ranges.
#
# The path is resolved inside the workspace, with symlinks resolved first,
# so a file that points outside is refused rather than served.

_BINARY_CHUNK = 64 * 1024


def _anchor(candidate: str, *, allow_root: bool = False) -> str:
    """A client-supplied path, anchored on the real workspace root.

    The model knows the *logical* workspace path (``/workspace/out.bin``),
    while the real root may be somewhere else — the workspace is a bind
    mount, and the container's view of it is symlinked. So a logical
    absolute path is re-anchored on the real root, and a path that is
    already absolute is checked against the perimeter as it stands.

    An absolute path outside the logical workspace is joined as it is:
    ``os.path.join`` keeps an absolute second argument as it is, so
    "/etc/passwd" stays "/etc/passwd" and is refused by the containment
    check that follows instead of being quietly re-anchored inside the
    workspace.

    ``allow_root`` is for the upload half of the door: the root is a
    fine *directory* to write into and a wrong answer for a *file*, so
    the refusal of the root belongs to the caller that knows which of
    the two it is asking for.
    """
    raw = str(candidate or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="path is required")

    logical = os.path.abspath(WORKSPACE)
    if os.path.isabs(raw):
        if raw == logical:
            if not allow_root:
                raise HTTPException(status_code=400, detail="path is a directory, not a file")
            return WORKSPACE_REAL
        if raw.startswith(logical + os.sep):
            # A logical path inside the workspace: re-anchor it on the
            # real root, which may live somewhere else entirely.
            raw = raw[len(logical) + 1 :]
    return os.path.join(WORKSPACE_REAL, raw)


def _safe_file(candidate: str) -> str:
    """Resolve a client-supplied path to a regular file inside the workspace.

    The model knows the *logical* workspace path (``/workspace/out.bin``),
    while the real root may be somewhere else — the workspace is a bind
    mount, and the container's view of it is symlinked. So a logical
    absolute path is re-anchored on the real root, and a path that is
    already absolute is checked against the perimeter as it stands.

    Symlinks are resolved before the check, so a link pointing out of the
    workspace is refused rather than followed. Only regular files are
    served: a directory, a fifo or a device is not a file to hand out.

    The answer is the resolved path **as a string**, and the callers open
    exactly that string. Two things depend on it: the containment check
    below is what makes the path safe, so a caller that re-derived a path
    from it would lose the guarantee; and a string is what the check
    itself is written against, which is the form a reviewer (and a static
    analyser) can read.
    """
    # The anchoring rule lives in one place (``_anchor``): the upload
    # half of the door needs the same one, and two copies of a
    # containment rule are two chances to get it wrong.
    raw = _anchor(candidate)

    try:
        resolved = os.path.realpath(raw, strict=True)
    except OSError as exc:
        # A symlink loop is an OSError (ELOOP) like any other, and
        # ``strict=True`` raises it here — there is no separate
        # RuntimeError to catch.
        raise HTTPException(status_code=404, detail=f"file not found: {candidate}") from exc

    if resolved == WORKSPACE_REAL:
        raise HTTPException(status_code=400, detail="path is a directory, not a file")
    if resolved.startswith(WORKSPACE_PREFIX):
        if not os.path.isfile(resolved):
            raise HTTPException(status_code=400, detail=f"not a regular file: {candidate}")
        return resolved
    raise HTTPException(status_code=400, detail=f"path outside the workspace: {candidate}")


def _content_disposition(name: str) -> str:
    """Build a Content-Disposition that survives a non-ASCII file name."""
    ascii_name = "".join(ch if 32 <= ord(ch) < 127 and ch not in '"\\' else "_" for ch in name)
    quoted = urllib.parse.quote(name, safe="")
    return f"attachment; filename=\"{ascii_name or 'file'}\"; filename*=UTF-8''{quoted}"


def _parse_byte_range(header: str, size: int) -> tuple[int, int]:
    """Parse a single ``bytes=start-end`` range. Returns ``(start, length)``."""
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", header.strip())
    if not match or (not match.group(1) and not match.group(2)):
        raise HTTPException(status_code=416, detail=f"unsupported range: {header}")
    raw_start, raw_end = match.group(1), match.group(2)
    if raw_start:
        start = int(raw_start)
        end = int(raw_end) if raw_end else size - 1
    else:
        # A suffix range: the last N bytes.
        length = int(raw_end)
        if length == 0:
            raise HTTPException(status_code=416, detail=f"unsatisfiable range: {header}")
        start = max(0, size - length)
        end = size - 1
    if start >= size or start > end:
        raise HTTPException(status_code=416, detail=f"unsatisfiable range: {header}")
    return start, min(end, size - 1) - start + 1


def _open_inside_workspace(resolved: str) -> int:
    """Open a vetted path without following a symlink in any of its parts.

    :func:`_safe_file` vets a path by resolving it: the answer is a
    string inside the workspace, and the check happens at one moment in
    time. Between that moment and the open, a process inside the
    sandbox can replace a **directory** of the path with a symlink that
    points out. ``O_NOFOLLOW`` does not help there — it guards the last
    component only, and the kernel follows the substituted directory on
    the way to it. The file that comes out is then a file outside the
    workspace, served under a promise that it is inside.

    So the file is opened **relative to a directory descriptor** of the
    workspace, one component at a time, and every component is opened
    with ``O_NOFOLLOW``: a component that is a symlink fails the open
    instead of being followed. The file that comes out is the file the
    check vetted — by construction, not by timing.

    The workspace is writable by the agent, so the race is real: a model
    can start a background process that swaps a directory while a read
    is in flight.

    The constants are named directly, not looked up with a default: a
    guard that silently disappears when a lookup comes up empty is not a
    guard. Every platform this container runs on has them.
    """
    if not resolved.startswith(WORKSPACE_PREFIX):
        raise HTTPException(status_code=400, detail=f"path outside the workspace: {resolved}")
    relative = resolved[len(WORKSPACE_PREFIX) :]
    parts = [part for part in relative.split(os.sep) if part]
    if not parts:
        raise HTTPException(status_code=400, detail=f"path is a directory, not a file: {resolved}")

    # The root is opened first and pinned: from here on the walk cannot
    # be moved out from under the file, whatever happens to the names
    # along the way.
    dir_fd = os.open(WORKSPACE_REAL, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        return os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


def _path_size(name: str) -> int | None:
    """The size the *path* reports, or ``None`` when it cannot be read.

    Used for the policy check only.  The size the answer promises
    always comes from the descriptor the bytes are read from — that is
    what makes the answer and the body agree.
    """
    try:
        return os.stat(name).st_size
    except OSError:
        return None


def _open_for_download(name: str):
    """Open the file for reading, turning a refusal into a status code.

    The download endpoint must know whether it can read the file *before*
    it starts the response. Once the 200 and the ``Content-Length`` are on
    the wire, a failure to open can only truncate the body: the client
    asked for N bytes, got 0, and sees a broken connection rather than a
    permission problem. That is not a cosmetic difference — a client that
    reads "the side-car is unreachable" blames the wrong component, and
    an operator spends the afternoon looking at the network instead of at
    the file's mode.

    So the open happens here, before any header is sent, and a refusal
    becomes a status code with a message that says what to do about it.

    The name is the string that :func:`_safe_file` resolved and checked;
    it is opened through :func:`_open_inside_workspace`, so that the file
    that is served is the file that was vetted — even if a directory of
    the path was swapped for a symlink in between.
    """
    try:
        fd = _open_inside_workspace(name)
        return os.fdopen(fd, "rb")
    except PermissionError as exc:
        raise HTTPException(
            status_code=403,
            detail=(
                f"permission denied: the sandbox agent cannot read {os.path.basename(name)}. "
                "The file's owner or mode does not allow it (a root-owned 0600 "
                "file, for example); make it readable, e.g. chmod 644."
            ),
        ) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=f"file not found: {name}") from exc
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            # ELOOP: a component is a symlink and O_NOFOLLOW refused it.
            # ENOTDIR: a component that was a directory at the check is
            # not one any more (a symlink to a directory looks exactly
            # like that to the kernel when O_DIRECTORY is asked for).
            # Both mean the same thing to the caller: the path was
            # replaced between the check and the open.
            raise HTTPException(
                status_code=409,
                detail=(
                    f"the file was replaced while it was being opened: {name}. "
                    "It — or one of its directories — is a symlink now; the "
                    "sandbox refuses to follow one."
                ),
            ) from exc
        raise HTTPException(status_code=400, detail=f"cannot read {name}: {exc}") from exc


def _iter_file(handle, start: int, length: int):
    """Yield the file's bytes in chunks. The file is never fully in memory."""
    try:
        handle.seek(start)
        remaining = length
        while remaining > 0:
            chunk = handle.read(min(_BINARY_CHUNK, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
    finally:
        # The handle was opened before the response started, so it has to be
        # closed here — including when the client disconnects mid-stream.
        handle.close()


@app.get("/files/meta", dependencies=[Depends(_require_token)])
async def file_meta(path: str = Query(..., description="Path of the file in the sandbox")) -> dict:
    """Metadata for a file in the workspace — size, name, mtime.

    A client that wants to move a file needs its size *before* it starts
    moving it: to check the policy limit without downloading a gigabyte
    first. This is the cheap door; :func:`download_file` is the expensive
    one.
    """
    target = _safe_file(path)
    stat = os.stat(target)
    guessed, _ = mimetypes.guess_type(target)
    return {
        "name": os.path.basename(target),
        "path": target,
        "size": stat.st_size,
        "mtime": int(stat.st_mtime),
        "mime": guessed or "application/octet-stream",
        "limit": BINARY_LIMIT_BYTES,
    }


@app.get("/files", dependencies=[Depends(_require_token)])
async def download_file(
    request: Request,
    path: str = Query(..., description="Path of the file in the sandbox"),
) -> Response:
    """Stream a file out of the sandbox, byte for byte.

    No base64, no pane, no scrollback: the bytes are read from disk and
    written to the socket as they are read, so the agent's memory use does
    not depend on the file's size. A ``Range`` header is honoured, so a
    large file can be pulled in pieces and resumed.

    The size limit is policy, not transport: a file over
    ``AGENT_BINARY_LIMIT`` is refused with its real size in the message,
    and the limit is raised by configuration rather than by the client.

    A file the agent's own process cannot read is refused with a 403
    *before* the response starts, so the client gets a status it can act
    on instead of a promise of N bytes followed by silence.
    """
    target = _safe_file(path)

    # The size has to come from the *descriptor* the bytes come from.
    #
    # Taking it from the path means the answer can describe a file that
    # is not the one being served: the path is measured once and opened
    # once, and anything that changes the file in between — a writer, a
    # rename, a swap — leaves the answer promising N bytes and the body
    # carrying M.  The MCP door takes the size from the descriptor
    # already; this is the same rule on the HTTP door.
    #
    # The open happens first, then the measurement, and both are before
    # any header goes out: a file the agent cannot read is still a 403
    # the client can act on.
    # The limit is a *policy*, and a policy is checked before the file
    # is opened: a file over the limit is refused with 413 whether or
    # not the agent could read it.  The size here is the one the path
    # reports — a policy does not have to be exact to the byte, and
    # checking it first is what keeps "no permission" and "too big"
    # from being confused for one another.
    policy_size = _path_size(target)
    if BINARY_LIMIT_BYTES and policy_size is not None and policy_size > BINARY_LIMIT_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                f"file is {policy_size} bytes, over the binary limit of {BINARY_LIMIT_BYTES} bytes"
            ),
        )

    handle = _open_for_download(target)
    try:
        size = os.fstat(handle.fileno()).st_size
    except OSError:
        handle.close()
        raise

    if BINARY_LIMIT_BYTES and size > BINARY_LIMIT_BYTES:
        # The file grew past the limit between the policy check and the
        # open. The limit still applies, and the answer names the size
        # the bytes would have had.
        handle.close()
        raise HTTPException(
            status_code=413,
            detail=(f"file is {size} bytes, over the binary limit of {BINARY_LIMIT_BYTES} bytes"),
        )

    try:
        start = 0
        length = size
        status_code = 200
        range_header = request.headers.get("range")
        if range_header:
            start, length = _parse_byte_range(range_header, size)
            status_code = 206
    except Exception:
        # An unsatisfiable range is a 416, and the descriptor opened
        # above is not handed to the response — so it has to be closed
        # here.  CPython would close it when the frame unwound, but
        # "the file is closed on every path" is a property, not a
        # detail of the garbage collector.
        handle.close()
        raise

    file_name = os.path.basename(target)
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Content-Type": "application/octet-stream",
        "Content-Disposition": _content_disposition(file_name),
        # HTTP header values are latin-1, and a file name may be anything.
        # Content-Disposition already carries the name in both a sanitised
        # ASCII form and RFC 5987 form; this one is percent-encoded so a
        # client can read it back without parsing the disposition.
        "X-File-Name": urllib.parse.quote(file_name, safe=""),
        "X-File-Size": str(size),
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{start + length - 1}/{size}"

    return StreamingResponse(
        _iter_file(handle, start, length),
        status_code=status_code,
        headers=headers,
        media_type="application/octet-stream",
    )


@app.delete("/files", dependencies=[Depends(_require_token)])
async def delete_file(
    path: str = Query(..., description="Path of the file in the sandbox"),
) -> Response:
    """Remove a file from the sandbox workspace.

    The sandbox is a **scratchpad**, not storage. Once a client has pulled
    a file out and delivered it, the artifact exists twice — in the
    workspace and wherever it was delivered — until somebody removes one
    of the copies. This endpoint is how the sandbox copy is removed, so
    the delivery can be the last one standing.

    The path goes through the same resolution as the download endpoint:
    a path outside the workspace, a symlink pointing out of it, or
    anything that is not a regular file is refused. A file that is not
    there is a 404 — "nothing to delete" is not the same as "deleted".

    Deleting through a symlink removes the file the link points at (the
    link itself stays, dangling). The target is always inside the
    workspace, because that is what the resolution checks.
    """
    target = _safe_file(path)
    try:
        os.remove(target)
    except FileNotFoundError as exc:
        # The file vanished between the resolution and the unlink. The
        # caller's intent — "make sure this file is gone" — is satisfied.
        raise HTTPException(status_code=404, detail=f"file not found: {path}") from exc
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"could not delete {path}: {exc}") from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _refuse_if_taken(target: str, name: str) -> None:
    """Refuse to overwrite a file that is already there.

    Delivery does not remove: if a file with that name already lies in
    the sandbox, the upload is refused and the file that is there stays
    exactly as it was. The caller has to pick another name.

    The check happens twice -- once before the bytes are read and once
    after they land -- because the workspace is writable by the agent:
    a file can appear while the upload is in flight. Both calls come
    here, so there is one rule and not two.

    The containment check stands here, next to the call that reads the
    filesystem. The analyser follows a check that stands next to the
    use, and a reader can check it in one line; the caller has already
    resolved and vetted the path. The same shape as the download half
    uses, for the same reason.
    """
    if not target.startswith(WORKSPACE_PREFIX):
        raise HTTPException(status_code=400, detail=f"path outside the workspace: {name}")
    if os.path.exists(target):
        raise HTTPException(status_code=409, detail=f"file already exists: {name}")


def _workspace_is_full_detail() -> str:
    """The answer for a workspace that has no room left.

    The workspace is a tmpfs with a ceiling (``AGENT_WORKSPACE_SIZE``),
    so "no space left on device" is a normal event and not a crash. The
    detail says what refused the file and what to do about it — a
    refusal that does not name the cause is a refusal the caller has to
    guess about.
    """
    return (
        "the sandbox workspace is full — the file did not land. The "
        "workspace has a size ceiling (AGENT_WORKSPACE_SIZE); free space "
        "in it, or send a smaller file"
    )


@app.post("/files", dependencies=[Depends(_require_token)])
async def upload_file(
    request: Request,
    path: str = Query(..., description="Path of the file to write in the sandbox"),
) -> dict[str, Any]:
    """Put a file INTO the sandbox.

    The door used to open outwards only: ``GET /files`` handed bytes
    out, ``DELETE /files`` threw them away, and nothing ever came in.
    This is the other half of it, and it exists because the other half
    of the world exists: a file that arrives in a chat has to be able
    to reach the sandbox, or the chat is a one-way street that ends at
    a refusal.

    The bytes arrive the way they leave -- a raw body, never base64,
    never multipart -- so the client and the sandbox keep speaking one
    binary transport instead of two.

    The body is streamed to disk and the size limit is enforced while
    the bytes arrive: the moment the upload goes past
    ``BINARY_LIMIT_BYTES`` the reading stops and the upload is refused,
    so an oversized body never becomes fifty megabytes of garbage on
    the disk.

    The write is atomic. The bytes land in a temporary file in the
    very same directory as the target, and only a complete file is
    moved onto the target name with ``os.replace``, so a client can
    never catch a half-written file under the target name.

    This endpoint never deletes anything and never overwrites anything.
    Delivery does not remove: if a file with that name already lies in
    the sandbox, the upload is refused with 409 and the file that is
    already there stays exactly as it was. The caller has to pick
    another name.

    Status codes:

    * 200 -- the file is in the sandbox. The body is
      ``{"name": ..., "path": ..., "size": ...}``.
    * 400 -- the path is not a file path, or the body was empty.
    * 401 -- no bearer token, or the wrong one.
    * 404 -- the parent directory of ``path`` does not exist.
    * 409 -- a file with that name already exists. Nothing was
      overwritten.
    * 413 -- the body is larger than ``BINARY_LIMIT_BYTES``.
    * 507 -- the workspace has no room left. The workspace is a tmpfs
      with a ceiling (``AGENT_WORKSPACE_SIZE``), so this is a normal
      event: the file did not land and nothing was left behind.
    """
    raw = str(path or "").strip()
    name = os.path.basename(raw)
    if not name or name in (".", ".."):
        raise HTTPException(status_code=400, detail=f"invalid file name: {path!r}")

    parent = _safe_parent(_anchor(os.path.dirname(raw) or ".", allow_root=True))

    # The target is resolved and checked **here**, where it is used.
    #
    # The parent was already resolved and vetted by _safe_parent, but
    # the string that is written to is the one that has to be inside
    # the workspace: the name itself can be a symlink that points out
    # of it, and a file written through that link would land outside.
    # The check is written in the shape the analyser follows -- a
    # startswith against the prefix constant, with the refusal next to
    # it -- and in the shape a reader can check in one line. It is the
    # same rule, and the same spelling, as the download half uses.
    target = os.path.realpath(os.path.join(parent, name))
    if not target.startswith(WORKSPACE_PREFIX):
        raise HTTPException(status_code=400, detail=f"path outside the workspace: {path}")
    _refuse_if_taken(target, name)

    # A body that says it is too big is refused before a byte of it is
    # read. The limit is checked again while the bytes arrive, because
    # a header is a claim and the stream is the truth.
    declared = request.headers.get("content-length")
    if (
        declared
        and declared.isdigit()
        and BINARY_LIMIT_BYTES
        and int(declared) > BINARY_LIMIT_BYTES
    ):
        raise HTTPException(
            status_code=413,
            detail=(
                f"file is {declared} bytes, over the binary limit of {BINARY_LIMIT_BYTES} bytes"
            ),
        )

    # The temporary file is in the same directory as the target, so the
    # rename onto it is atomic: same filesystem, same directory.
    #
    # The directory is taken from the target -- the path that was
    # resolved and checked -- and the name of the temporary file is a
    # constant: nothing the client sent goes into a path, not even
    # into the name of the file that is about to be replaced.
    #
    # The workspace has a ceiling (AGENT_WORKSPACE_SIZE), and the answer
    # to hitting it has to name the cause: a full workspace is a 507, not
    # a 500 with a traceback in it. The client is told that the file did
    # not land and that the workspace is what refused it.
    tmp_path: str | None = None
    try:
        try:
            tmp_fd, tmp_path = tempfile.mkstemp(
                dir=os.path.dirname(target), prefix=".upload.", suffix=".tmp"
            )
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise HTTPException(
                    status_code=507,
                    detail=_workspace_is_full_detail(),
                ) from exc
            raise
        written = 0
        with os.fdopen(tmp_fd, "wb") as tmp:
            async for chunk in request.stream():
                if not chunk:
                    continue
                written += len(chunk)
                if BINARY_LIMIT_BYTES and written > BINARY_LIMIT_BYTES:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"file is {written} bytes, over the binary limit of "
                            f"{BINARY_LIMIT_BYTES} bytes"
                        ),
                    )
                tmp.write(chunk)
        if written == 0:
            raise HTTPException(status_code=400, detail="the body is empty")
        # Somebody may have put a file here while the bytes were arriving.
        _refuse_if_taken(target, name)
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise HTTPException(
                status_code=507,
                detail=_workspace_is_full_detail(),
            ) from exc
        raise
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass

    return {"name": name, "path": target, "size": written}


# ---------------------------------------------------------------------------
# The file door, the other way round: write, patch, search
# ---------------------------------------------------------------------------
# The door above puts a file IN, and hands files OUT. What it could not
# do was let the **model** put a file in: the MCP surface had no write,
# no patch and no search, so the model wrote through ``bash``
# (``cat > …``), which is the path that leaves no trace in the file
# door's own accounting.
#
# These three operations close that gap. They are the same fence as the
# rest of the door — inside the workspace, symlinks resolved, a size
# limit — and they are narrower than the shell they replace: a path
# outside the workspace is refused here and is a perfectly ordinary
# ``cat`` there. That is the point. The shell stays the shell; these
# are the paths that are checked.
#
# They are not HTTP routes. The MCP door is where the model holds the
# tools, and a published route for each of them would be a second
# surface to keep in step with the first.


def _safe_write_target(candidate: str) -> str:
    """Resolve a client-supplied path to a file that may be written.

    The rule is the upload door's rule, in the same order and in the
    same words: the name has to be a name, and the target has to be
    inside the workspace — resolved first, so a symlink that points out
    of the workspace is refused rather than followed.

    The check is made **once**, on the resolved target, and that is the
    check that decides. The target is where the bytes land, so a target
    inside the workspace is a write inside the workspace — whatever the
    path looked like on the way there. (A write through a symlink that
    stays inside the workspace lands on the file the link points at,
    which is the same rule the delivery door applies.)

    The difference from the delivery door is the last check: an
    existing file is not a refusal here. This is the model's own
    scratchpad, and a write that cannot replace a file is a write that
    can only ever be used once.
    """
    raw = str(candidate or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="path is required")
    name = os.path.basename(raw)
    if not name or name in (".", ".."):
        raise HTTPException(status_code=400, detail=f"invalid file name: {candidate!r}")

    parent = _anchor(os.path.dirname(raw) or ".", allow_root=True)
    # The shared rule: resolve the path, and confirm the result is
    # inside the workspace. The refusal names the path the caller
    # asked for — a refusal that names something else is a refusal the
    # model cannot act on.
    target = _inside_workspace(os.path.join(parent, name))
    if target == WORKSPACE_REAL or os.path.isdir(target):
        raise HTTPException(status_code=400, detail=f"path is a directory, not a file: {candidate}")
    return target


def _make_parent_dir(resolved: str) -> None:
    """Create the directories of a write target, inside the workspace.

    A write to ``notes/report.md`` has to have a ``notes`` to land in.
    The directories are made **here**, component by component, relative
    to a descriptor of the workspace and with ``O_NOFOLLOW`` on every
    component — so a component that is a symlink is not followed and is
    not created either. A directory that points out of the workspace is
    refused by the containment check before this is called.

    Making the directory is the point: a write tool that needs a shell
    command before every first write is a write tool the model will
    work around, and the workaround is the unfenced path this wave
    exists to close.
    """
    if resolved == WORKSPACE_REAL:
        # The root exists; there is nothing to make.
        return
    if not resolved.startswith(WORKSPACE_PREFIX):
        raise HTTPException(status_code=400, detail=f"path outside the workspace: {resolved}")
    relative = resolved[len(WORKSPACE_PREFIX) :]
    parts = [part for part in relative.split(os.sep) if part]

    dir_fd = os.open(WORKSPACE_REAL, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts:
            try:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            except FileNotFoundError:
                try:
                    os.mkdir(part, 0o755, dir_fd=dir_fd)
                except FileExistsError:
                    # Somebody else made it between the two calls.
                    pass
                try:
                    next_fd = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd
                    )
                except OSError as exc:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"the directory was replaced while it was being made: {resolved}. "
                            "It — or one of its parents — is a symlink now; the sandbox "
                            "refuses to follow one."
                        ),
                    ) from exc
            os.close(dir_fd)
            dir_fd = next_fd
    except OSError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"cannot make the directory {resolved}: {exc}",
        ) from exc
    finally:
        os.close(dir_fd)


def _open_dir_inside_workspace(resolved: str) -> int:
    """Open a directory inside the workspace without following a symlink.

    The read door opens a file one component at a time, relative to a
    descriptor of the workspace, every component with ``O_NOFOLLOW``
    (see :func:`_open_inside_workspace`). The write door needs the
    same thing for the **directory** the file goes into: a process
    inside the sandbox can replace a directory of the path with a
    symlink that points out between the check and the write, and a
    write that follows it lands outside the workspace.
    """
    if resolved == WORKSPACE_REAL:
        # The root itself: there is nothing to walk, and the root is
        # where every write that does not name a directory lands.
        return os.open(WORKSPACE_REAL, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    if not resolved.startswith(WORKSPACE_PREFIX):
        raise HTTPException(status_code=400, detail=f"path outside the workspace: {resolved}")
    relative = resolved[len(WORKSPACE_PREFIX) :]
    parts = [part for part in relative.split(os.sep) if part]

    dir_fd = os.open(WORKSPACE_REAL, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in parts:
            next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
    except OSError as exc:
        os.close(dir_fd)
        raise HTTPException(
            status_code=409,
            detail=(
                f"the directory was replaced while it was being opened: {resolved}. "
                "It — or one of its parents — is a symlink now; the sandbox "
                "refuses to follow one."
            ),
        ) from exc
    return dir_fd


def _write_bytes_atomic(target: str, payload: bytes) -> None:
    """Put *payload* on disk at *target*, atomically and without following links.

    The bytes land in a temporary file **in the target's own directory**
    and are moved onto the target with ``os.replace``: same filesystem,
    same directory, so the move is atomic and a reader never sees a
    half-written file under the target's name.

    Both the temporary file and the move are made **relative to a
    descriptor of that directory**, and every component of the
    directory is opened with ``O_NOFOLLOW`` (see
    :func:`_open_dir_inside_workspace`). The check that says "this
    path is inside the workspace" holds at one moment in time; the
    workspace is writable by the model, so a background process can
    swap a directory in between. A check that holds only while nobody
    is looking is not a check.

    The temporary name is ours: nothing the caller sent goes into a
    path, not even into the name of the file that is about to be
    replaced.
    """
    parent = os.path.dirname(target)
    name = os.path.basename(target)
    tmp_name = f".agent-write.{os.getpid()}.{secrets.token_hex(6)}.tmp"

    dir_fd = _open_dir_inside_workspace(parent)
    try:
        try:
            fd = os.open(
                tmp_name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
                dir_fd=dir_fd,
            )
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise HTTPException(
                    status_code=507,
                    detail=_workspace_is_full_detail(),
                ) from exc
            raise
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
        except BaseException:
            os.unlink(tmp_name, dir_fd=dir_fd)
            raise
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno == errno.ENOSPC:
            raise HTTPException(status_code=507, detail=_workspace_is_full_detail()) from exc
        raise HTTPException(status_code=400, detail=f"cannot write {name}: {exc}") from exc
    finally:
        os.close(dir_fd)


def write_workspace_file(path: str, content: str) -> dict[str, Any]:
    """Write *content* to *path* inside the workspace.

    The write is atomic (see :func:`_write_bytes_atomic`) and bounded
    (see :func:`agent_config.model_write_limit`). An existing file is
    replaced — this is the model's scratchpad, and the model could
    delete the file with the shell anyway; the *delivery* door keeps
    its no-overwrite rule, because there the caller is handing a file
    in and delivery does not remove.
    """
    target = _safe_write_target(path)
    payload = content.encode("utf-8")
    limit = model_write_limit()
    if len(payload) > limit:
        raise HTTPException(
            status_code=413,
            detail=(
                f"the content is {len(payload)} bytes, over the write limit of "
                f"{limit} bytes — write it in pieces"
            ),
        )
    # The directories are made last: a write that is refused for its
    # size must not leave a directory behind.
    _make_parent_dir(os.path.dirname(target))
    _write_bytes_atomic(target, payload)
    METRICS.inc("file_writes_total")
    logger.info("file written: %s (%d bytes)", target, len(payload))
    return {"name": os.path.basename(target), "path": target, "size": len(payload)}


def write_workspace_bytes(path: str, payload: bytes) -> dict[str, Any]:
    """Write *payload* to *path* inside the workspace.

    The same fence as :func:`write_workspace_file` — the target is
    resolved and confirmed inside the workspace, the directories are made
    component by component with ``O_NOFOLLOW``, and the bytes land
    atomically through :func:`_write_bytes_atomic`. The difference is the
    payload: this one is bytes, because the browser hands over a PNG.

    The size limit is the same one a text write gets
    (:func:`agent_config.model_write_limit`): the file that lands is a
    file the model may read back, and a file it cannot read back is a
    file it should not have written.
    """
    target = _safe_write_target(path)
    limit = model_write_limit()
    if len(payload) > limit:
        raise HTTPException(
            status_code=413,
            detail=(
                f"the content is {len(payload)} bytes, over the write limit of "
                f"{limit} bytes — write it in pieces"
            ),
        )
    _make_parent_dir(os.path.dirname(target))
    _write_bytes_atomic(target, payload)
    METRICS.inc("file_writes_total")
    logger.info("file written: %s (%d bytes)", target, len(payload))
    return {"name": os.path.basename(target), "path": target, "size": len(payload)}


def patch_workspace_file(path: str, diff: str) -> dict[str, Any]:
    """Apply a unified diff to a file inside the workspace.

    The diff is applied **here**: the new text is built in memory and
    written once, at the end, and only if every hunk matched. A patch
    that does not apply cleanly changes nothing at all — that is the
    property the tool is worth, and it is the reason the diff is not
    handed to a shell.

    The file is rewritten in one piece, so the file and the result both
    have to fit in one write (see :func:`agent_config.model_write_limit`).
    """
    target = _safe_file(path)
    limit = model_write_limit()

    try:
        with _open_for_download(target) as handle:
            data = handle.read(limit + 1)
    except HTTPException:
        raise
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"cannot read the file: {exc}") from exc
    if len(data) > limit:
        raise HTTPException(
            status_code=413,
            detail=(
                f"the file is over the limit of {limit} bytes — a patch rewrites the "
                "file in one piece, so the file has to fit in one write"
            ),
        )

    try:
        original = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HTTPException(
            status_code=400,
            detail="the file is not text — a patch applies to text",
        ) from exc

    try:
        patched = apply_unified_diff(original, diff)
    except PatchError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"the patch does not apply: {exc.reason}",
        ) from exc

    payload = patched.encode("utf-8")
    if len(payload) > limit:
        raise HTTPException(
            status_code=413,
            detail=(
                f"the patched file would be {len(payload)} bytes, over the write "
                f"limit of {limit} bytes"
            ),
        )
    _write_bytes_atomic(target, payload)
    METRICS.inc("file_patches_total")
    logger.info("file patched: %s (%d bytes)", target, len(payload))
    return {
        "name": os.path.basename(target),
        "path": target,
        "size": len(payload),
        "applied": True,
    }


def _search_line_limit() -> int:
    """How many characters of a matching line the answer carries.

    A line can be long — a minified file, a line of base64 — and the
    answer is a prompt, not a file. The line is cut, and the cut is
    visible in the answer (the ellipsis), because a line that looks
    complete and is not is a lie the model will quote.
    """
    return 200


def search_workspace(
    pattern: str,
    path: str = ".",
    kind: str = "content",
    max_results: int | None = None,
) -> dict[str, Any]:
    """Find files by name, or lines by content, inside the workspace.

    The search never leaves the workspace: the root it walks is resolved
    and checked against the perimeter first, and a file that resolves
    outside it is skipped rather than read. Symlinks are not followed
    at all — a link is not a file, and a link that points out of the
    workspace is exactly the case the fence is about.

    Two bounds: the number of matches the answer carries, and the time
    the walk may take. Both are reported when they bite — an answer
    that stops early says so, because "here are the matches" and
    "here are the matches I found before the clock ran out" are
    different claims.
    """
    if kind not in ("content", "name"):
        raise HTTPException(
            status_code=400,
            detail=f"unknown kind: {kind!r} — use 'content' or 'name'",
        )
    if not pattern:
        raise HTTPException(status_code=400, detail="the pattern is empty")

    root = _safe_parent(_anchor(path or ".", allow_root=True))
    budget = MCP_SEARCH_MAX_RESULTS
    cap = budget if max_results is None else max(1, min(int(max_results), budget))
    cap = min(cap, MCP_SEARCH_CEILING_RESULTS)
    per_file = model_read_limit()
    deadline = time.monotonic() + MCP_SEARCH_TIME_BUDGET_SECONDS

    matches: list[dict[str, Any]] = []
    scanned = 0
    skipped = 0
    truncated = False
    reason = ""

    seen: set[str] = set()
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        # ``followlinks=False`` is os.walk's own rule: a symlinked
        # directory is listed but not descended into, so a link that
        # points at an ancestor cannot make the walk loop.
        for name in sorted(filenames):
            if len(matches) >= cap:
                truncated = True
                reason = f"the search stopped at {cap} matches"
                break
            if time.monotonic() > deadline:
                truncated = True
                reason = f"the search stopped after {MCP_SEARCH_TIME_BUDGET_SECONDS} seconds"
                break
            full = os.path.join(dirpath, name)
            # The file is resolved and checked against the perimeter —
            # one check, and it is the decisive one. A file that points
            # out of the workspace (a symlink, or a file that became one
            # between the walk and the read) is skipped and counted,
            # never read.
            real = os.path.realpath(full)
            if not real.startswith(WORKSPACE_PREFIX):
                skipped += 1
                continue
            if real in seen:
                # The same file, reached twice: once by its own name and
                # once through a link. It is searched once.
                continue
            seen.add(real)
            relative = os.path.relpath(real, WORKSPACE_REAL)
            scanned += 1

            if kind == "name":
                if fnmatch.fnmatch(relative, pattern):
                    matches.append({"path": relative, "line": 0, "text": ""})
                continue

            try:
                size = os.path.getsize(full)
            except OSError:
                continue
            if size > per_file:
                # A file the read door would refuse is a file the search
                # does not read: the budget that guards a prompt guards
                # this read too.
                skipped += 1
                continue
            try:
                with open(full, "rb") as handle:
                    data = handle.read(per_file + 1)
            except OSError:
                continue
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError:
                skipped += 1
                continue
            for number, line in enumerate(text.splitlines(), start=1):
                if pattern not in line:
                    continue
                cut = line[: _search_line_limit()]
                matches.append(
                    {
                        "path": relative,
                        "line": number,
                        "text": cut + ("…" if len(line) > len(cut) else ""),
                    }
                )
                if len(matches) >= cap:
                    break
        if truncated:
            break

    METRICS.inc("file_searches_total")
    logger.info(
        "search over %s: %d match(es), %d file(s) scanned, %d skipped",
        root,
        len(matches),
        scanned,
        skipped,
    )
    return {
        "matches": matches,
        "files_scanned": scanned,
        "files_skipped": skipped,
        "truncated": truncated,
        "reason": reason,
        "limit": cap,
    }


# ---------------------------------------------------------------------------
# The session tools: a task list, a memory, a recall, a question
# ---------------------------------------------------------------------------
#: The commands each session ran, most recent last.
#:
#: In memory only, and that is deliberate: the registry on disk is a
#: session's *identity* (its name, its directory, when it was made),
#: and a transcript is not identity. A session that dies takes its
#: history with it, and a restart of the agent starts the recall empty
#: rather than resurrecting commands nobody asked it to run again.
SESSION_HISTORY: dict[str, list[str]] = {}

#: The task list of each session: the model's own plan.
#:
#: Keyed by the session id, like the history, and it dies with the
#: session (the reaper drops both). The list is the model's plan and
#: nothing else: it is not an instruction channel, and nothing in it
#: authorizes anything.
TODO_LISTS: dict[str, list[str]] = {}

#: The question each session is waiting on. The door has no channel of
#: its own — see :func:`ask_the_operator` — so the question is put to
#: the caller, and the answer comes back in the next turn.
PENDING_QUESTIONS: dict[str, str] = {}

#: Where the memory lives: a file beside the session registry, so the
#: operator can read it, edit it or delete it with the tools they
#: already have. The memory is a file, not a hidden profile.
MEMORY_FILE = os.path.join(os.path.dirname(SESSIONS_FILE) or ".", ".agent-memory.json")

#: The marker that says an item of the task list is done.
TODO_DONE_MARKER = "[x] "


def _memory_read() -> list[str]:
    """The notes, as they are on disk.

    A file that cannot be read is an empty memory, not a crash: the
    model may ask for one, and a broken file must not take the door
    down with it.
    """
    try:
        with open(MEMORY_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return []
    except (json.JSONDecodeError, OSError) as exc:
        logger.error("memory file unreadable (%s) — possible data loss", exc)
        return []
    if not isinstance(data, list):
        return []
    return [str(note) for note in data]


def _memory_write(notes: list[str]) -> None:
    """Put the notes on disk, atomically."""
    tmp = f"{MEMORY_FILE}.tmp.{uuid.uuid4().hex[:8]}"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(notes, handle, ensure_ascii=False, indent=1)
    os.replace(tmp, MEMORY_FILE)


def remember_command(session_id: str, command: str) -> None:
    """Remember that this session ran this command.

    The recall searches these. The command is truncated to its budget,
    because a command is a line and a line that is a megabyte long is
    a script somebody pasted, not something to remember.
    """
    text = str(command or "").strip()
    if not text:
        return
    limit = SESSION_HISTORY_MAX_COMMAND_BYTES
    if len(text.encode("utf-8")) > limit:
        text = text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
    history = SESSION_HISTORY.setdefault(session_id, [])
    history.append(text)
    if len(history) > SESSION_HISTORY_MAX_COMMANDS:
        del history[: len(history) - SESSION_HISTORY_MAX_COMMANDS]


def todo_list_state(session_id: str) -> list[str]:
    """The task list of a session, as it is."""
    return list(TODO_LISTS.get(session_id, []))


def set_todo_list(session_id: str, items: list[str]) -> list[str]:
    """Replace the task list of a session.

    The list is replaced, not merged: the model holds the whole plan,
    and a plan it cannot rewrite is a plan it cannot finish. The
    bounds are checked before anything is stored.
    """
    cleaned: list[str] = []
    for item in items:
        text = str(item or "").strip()
        if not text:
            continue
        limit = TODO_MAX_ITEM_BYTES
        if len(text.encode("utf-8")) > limit:
            raise HTTPException(
                status_code=413,
                detail=(
                    f"the item is {len(text.encode('utf-8'))} bytes, over the limit of "
                    f"{limit} bytes — write it shorter"
                ),
            )
        cleaned.append(text)
    if len(cleaned) > TODO_MAX_ITEMS:
        raise HTTPException(
            status_code=413,
            detail=(
                f"the list has {len(cleaned)} items, over the limit of {TODO_MAX_ITEMS} — "
                "keep the plan short"
            ),
        )
    TODO_LISTS[session_id] = cleaned
    METRICS.inc("todo_ops_total")
    # What is returned is what is stored, not what was asked for: an
    # answer that disagrees with the state is a lie the model will act
    # on.
    return list(TODO_LISTS[session_id])


def todo_list_done(items: list[str]) -> int:
    """How many items of a list are marked done."""
    return sum(1 for item in items if item.startswith(TODO_DONE_MARKER))


def memory_add(text: str) -> list[str]:
    """Add a note to the memory."""
    note = str(text or "").strip()
    if not note:
        raise HTTPException(status_code=400, detail="the note is empty")
    limit = MEMORY_MAX_NOTE_BYTES
    if len(note.encode("utf-8")) > limit:
        raise HTTPException(
            status_code=413,
            detail=(
                f"the note is {len(note.encode('utf-8'))} bytes, over the limit of "
                f"{limit} bytes — write it shorter"
            ),
        )
    notes = _memory_read()
    if len(notes) >= MEMORY_MAX_NOTES:
        raise HTTPException(
            status_code=413,
            detail=(
                f"the memory already holds {len(notes)} notes, which is the limit of "
                f"{MEMORY_MAX_NOTES} — delete one first"
            ),
        )
    notes.append(note)
    _memory_write(notes)
    METRICS.inc("memory_ops_total")
    return notes


def memory_delete(index: int) -> list[str]:
    """Delete one note of the memory, by its number."""
    notes = _memory_read()
    if not notes:
        raise HTTPException(status_code=404, detail="the memory is empty")
    if index < 0 or index >= len(notes):
        raise HTTPException(
            status_code=404,
            detail=f"there is no note {index} — the memory holds {len(notes)}",
        )
    notes.pop(index)
    _memory_write(notes)
    METRICS.inc("memory_ops_total")
    return notes


def memory_clear() -> list[str]:
    """Empty the memory."""
    _memory_write([])
    METRICS.inc("memory_ops_total")
    return []


def memory_notes() -> list[str]:
    """The memory, as it is."""
    return _memory_read()


def search_sessions(
    query: str,
    session_id: str | None = None,
    max_results: int | None = None,
) -> dict[str, Any]:
    """Search the commands the sessions ran.

    The pattern is literal text, like the file search: the workspace
    is attacker-controlled and a regular expression can cost time
    proportional to the square of its input.

    The answer is bounded, and it says so when it stops early.
    """
    needle = str(query or "").strip()
    if not needle:
        raise HTTPException(status_code=400, detail="the pattern is empty")
    cap = max_results or SESSION_SEARCH_MAX_RESULTS
    if cap > SESSION_SEARCH_MAX_RESULTS:
        raise HTTPException(
            status_code=413,
            detail=(
                f"{cap} matches is over the limit of {SESSION_SEARCH_MAX_RESULTS} — ask for fewer"
            ),
        )
    matches: list[dict[str, Any]] = []
    truncated = False
    reason = ""
    for sid, history in SESSION_HISTORY.items():
        if session_id and sid != session_id:
            continue
        for number, command in enumerate(history, start=1):
            if needle not in command:
                continue
            if len(matches) >= cap:
                truncated = True
                reason = "the answer was cut at the limit"
                break
            matches.append({"session_id": sid, "number": number, "command": command})
        if truncated:
            break
    METRICS.inc("session_searches_total")
    return {
        "matches": matches,
        "sessions": len(SESSION_HISTORY),
        "truncated": truncated,
        "reason": reason,
        "limit": cap,
    }


def ask_the_operator(session_id: str, question: str) -> dict[str, Any]:
    """Put a question to the operator, through the caller.

    The door has no channel of its own. The MCP elicitation — the
    protocol's own way for a server to ask the client something — needs
    a back-channel for a request the *server* starts, and the
    stateless Streamable HTTP transport has none: it was measured, and
    the SDK says so ("this transport context has no back-channel for
    server-initiated requests").

    So the channel is the caller: the question goes back in the tool's
    answer, and the operator's answer comes in the next turn. The
    question is also remembered with the session, so the session
    record says what is being waited for.
    """
    text = str(question or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="the question is empty")
    limit = TODO_MAX_ITEM_BYTES * 8
    if len(text.encode("utf-8")) > limit:
        raise HTTPException(
            status_code=413,
            detail=(
                f"the question is {len(text.encode('utf-8'))} bytes, over the limit of "
                f"{limit} bytes — ask less"
            ),
        )
    PENDING_QUESTIONS[session_id] = text
    METRICS.inc("clarify_total")
    return {"session_id": session_id, "question": text, "asked": True}


# ---------------------------------------------------------------------------
# The vision door
# ---------------------------------------------------------------------------
#: The picture types the door will hand to the endpoint.
#:
#: The type comes from the name. The door is not a media library, and a
#: file that lies about its type is the endpoint's problem — not a way
#: out of the fence.
VISION_MIME_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/gif",
        "image/bmp",
    }
)


class VisionRefusedError(Exception):
    """The vision door refused to look at something.

    The reason travels to the model, so it is a sentence and not a
    status code — the same rule the MCP door's refusals follow.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.detail = reason


def _vision_answer_text(data: Any) -> str:
    """Pull the answer out of an OpenAI-shaped answer.

    The shape is the one every OpenAI-compatible server answers with:
    ``choices[0].message.content``. Some of them answer with the
    content as a list of parts instead of one string, so both are read —
    and an answer that is neither is an empty answer, not an exception:
    the endpoint answered, it just said nothing.
    """
    if not isinstance(data, dict):
        return ""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    message = first.get("message")
    content = message.get("content") if isinstance(message, dict) else first.get("text")
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                parts.append(str(part.get("text", "")))
            else:
                parts.append(str(part))
        content = "".join(parts)
    return str(content or "").strip()


async def analyze_image(
    path: str,
    prompt: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Look at a picture in the workspace, through the operator's endpoint.

    Two things are fixed, and neither of them is the model's to choose:

    * the **picture** is a file inside the workspace, and it is read
      through the same fence every other file operation uses — a path
      that points out is refused, and a symlink that points out is not
      followed;
    * the **endpoint** is the operator's, named by ``AGENT_VISION_URL``.

    There is no URL argument here on purpose. A door that fetches a URL
    the model names is a retrieval door wearing a different hat, and
    retrieval is not this project's (v2.13.0): the research capability
    belongs to another MCP, on another host. What this door does is
    look at a picture that is already here.

    The answer travels back into the model's context, so it is bounded
    the way a read is bounded — and a truncated answer says that it is
    truncated.
    """
    if not VISION_URL:
        raise VisionRefusedError(
            "the vision door is closed: AGENT_VISION_URL is not set, so there is "
            "no endpoint to look at pictures with"
        )

    target = _safe_file(path)

    question = str(prompt or "").strip()
    if not question:
        question = "Describe this image."
    if len(question.encode("utf-8")) > VISION_MAX_PROMPT_BYTES:
        raise VisionRefusedError(
            f"the question is over the limit of {VISION_MAX_PROMPT_BYTES} bytes — ask less"
        )

    mime = mimetypes.guess_type(target)[0] or ""
    if mime not in VISION_MIME_TYPES:
        raise VisionRefusedError(
            f"{os.path.basename(target)} is not a picture (its type is "
            f"{mime or 'unknown'}) — the vision door looks at png, jpeg, webp, "
            "gif and bmp files"
        )

    try:
        size = os.path.getsize(target)
    except OSError as exc:
        raise VisionRefusedError(f"cannot stat the file: {exc}") from exc
    if size > VISION_MAX_BYTES:
        raise VisionRefusedError(
            f"the picture is {size} bytes, over the limit of {VISION_MAX_BYTES} "
            "bytes — shrink it first"
        )

    try:
        with _open_for_download(target) as handle:
            payload = handle.read(VISION_MAX_BYTES + 1)
    except Exception as exc:
        raise VisionRefusedError(f"cannot read the file: {exc}") from exc
    if len(payload) > VISION_MAX_BYTES:
        raise VisionRefusedError(
            f"the picture grew past the limit of {VISION_MAX_BYTES} bytes while it was being read"
        )

    data_uri = f"data:{mime};base64,{base64.b64encode(payload).decode('ascii')}"
    body = {
        "model": VISION_MODEL,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": question},
                    {"type": "image_url", "image_url": {"url": data_uri}},
                ],
            }
        ],
    }
    headers = {"Authorization": f"Bearer {VISION_API_KEY}"} if VISION_API_KEY else {}

    try:
        async with httpx.AsyncClient(timeout=VISION_TIMEOUT_SECONDS, transport=transport) as client:
            response = await client.post(VISION_URL, json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise VisionRefusedError(f"the vision endpoint did not answer: {exc}") from exc

    if response.status_code >= 400:
        raise VisionRefusedError(
            f"the vision endpoint answered {response.status_code}: {response.text[:400]}"
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise VisionRefusedError(
            "the vision endpoint answered with something that is not JSON"
        ) from exc

    answer = _vision_answer_text(data)
    if not answer:
        raise VisionRefusedError("the vision endpoint answered with no text")

    encoded = answer.encode("utf-8")
    truncated = False
    if len(encoded) > VISION_MAX_ANSWER_BYTES:
        answer = encoded[:VISION_MAX_ANSWER_BYTES].decode("utf-8", errors="ignore")
        truncated = True

    METRICS.inc("vision_requests_total")
    logger.info("vision: %s (%d bytes) -> %d bytes of answer", target, size, len(answer.encode()))
    return {
        "name": os.path.basename(target),
        "path": target,
        "size": size,
        "text": answer,
        "truncated": truncated,
        "model": VISION_MODEL,
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "agent_api:app",
        host="0.0.0.0",  # noqa: S104 - dev server binds all interfaces (same as FastAPI docs)
        port=int(os.environ.get("AGENT_PORT", "8082")),
        log_level=os.environ.get("AGENT_LOG_LEVEL", "info").lower(),
        # Graceful shutdown — give in-flight requests 25s to finish.
        timeout_graceful_shutdown=25,
    )


# ---------------------------------------------------------------------------
# The MCP door
# ---------------------------------------------------------------------------
# The same sandbox, in the protocol the caller speaks. The tools are the
# same tools the HTTP API exposes — this is a face, not a second
# implementation — and the gate is the same token.
#
# The module is imported here, and not at the top of the file, because
# it reaches back into this module for the tools' behaviour. The import
# inside the tools is local, so the two modules never import each other
# at the same time.
from mcp_server import build_app as _build_mcp_app  # noqa: E402
from mcp_server import lifespan as _mcp_lifespan  # noqa: E402
from mcp_server import set_version as _set_mcp_version  # noqa: E402

_set_mcp_version(__version__)

#: The MCP endpoint. It is a route and not a mount on purpose: a mount
#: at "/mcp" answers "/mcp" with a redirect to "/mcp/", and a redirect
#: on every call is a round trip the caller pays for nothing — some
#: clients do not follow it for POST at all.
_mcp_asgi = _build_mcp_app(_token_ok)
app.router.routes.append(
    StarletteRoute("/mcp", endpoint=_mcp_asgi, methods=["GET", "POST", "DELETE"])
)
