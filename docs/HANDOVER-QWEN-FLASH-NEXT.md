# Handover: OpenWebUI-bash-sandbox → Qwen-Flash-Next

> **Active development is discontinued.** Project maintenance is passed to
> **Qwen-Flash-Next**. This document is the state of the project at the
> handover — measured, not remembered: what was done, what was **not**
> done, what is left, and the runbook for working on it without breaking
> what works.

**The handover, in one paragraph.** The last release is **v2.33.0**
(2026-12-06, `b9588df`), and it is deployed and verified on both stands.
The repository is a hardened, mutation-verified sandbox: a persistent
`bash` tool for Open WebUI and for every other MCP client, with a real
ceiling on the workspace, a documented privilege posture, and tripwires
that make the claims in the documentation checkable against the code. The
two defects that shaped the last three weeks were both **operational**
rather than algorithmic — the ceiling's boot order, and then the ceiling's
**ownership** — and both are now closed by code that the deploy path runs
itself. What is left is a short, explicit list in [§5](#5-what-is-not-done)
and [§6](#6-the-todo-in-order), and it is mostly decisions that are not
the maintainer's to make.

---

## 1. What this project is

Two services in one repository:

| service | what it is | port |
|---|---|---|
| `openapi-proxy` | an OpenAPI 3.0 door for Open WebUI's External Tool Servers, **and** the MCP door (`POST /mcp`) | 8090 |
| `sandbox-agent` | the agent: a persistent tmux-backed shell, the file doors, the browser door, the memory, the todo list | 8082 (internal only) |

```
HTTP: User ─▶ Open WebUI ─▶ openapi-proxy ─▶ sandbox-agent (uid 1000) ─▶ tmux ─▶ bash
MCP:  User ─▶ any MCP client ─▶ openapi-proxy ─▶ sandbox-agent ─▶ tmux ─▶ bash
```

One bearer token, two doors, zero patches to Open WebUI. The long version
is in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md); the knobs are in
[docs/CONFIGURATION.md](docs/CONFIGURATION.md); the threat model and the
privilege posture are in [docs/SECURITY.md](docs/SECURITY.md).

Two properties of this project are **design decisions, not gaps**:

* **It is not multi-tenant.** One operator, one bearer token, one tmux
  server, one workspace. The isolation has to happen at the container
  boundary, not at the token boundary, so per-user isolation means *a
  separate agent per user*.
* **The sandbox's egress is unrestricted.** Measured from inside the
  container: the jail reaches the open web. The browser's host list is
  empty by default, and an empty list is a **closed door** — but the
  model's own shell is not jailed by that list.

## 2. The state of the stands

Measured 2026-12-05/06, after the v2.33.0 deploy. Both stands live on
**the lab's production host** (`llmhost1`). The address, the port and the
credentials are **not** in this repository — they belong to the operator's
private ops channel, and the next maintainer gets them there.

| | production | polygon (the test stand) |
|---|---|---|
| the checkout | `/opt/telegrambot/sandbox` | `/opt/OpenWebUI-bash-sandbox/repo` |
| the env file | `/opt/telegrambot/.env.sandbox` | `/opt/OpenWebUI-bash-sandbox/.env` |
| the compose file | `docker-compose.production.yml` | `docker-compose.test.yml` (a local fork — do not rewrite it) |
| the agent container | `tb-sandbox-agent` | `OpenWebUI-bash-sandbox-agent` |
| the proxy container | `tb-openapi-proxy` | `OpenWebUI-bash-sandbox-proxy` |
| the proxy's door | `127.0.0.1:8090` | `127.0.0.1:8099` |
| the workspace | `/opt/telegrambot/sandbox-workspace` | `/opt/OpenWebUI-bash-sandbox/sandbox-workspace` |
| the filesystem behind it | `/dev/loop23`, ext4, 4 g | `/dev/loop22`, ext4, 4 g |
| the ceiling the agent reports | `4152066048 bytes` | `4189814784 bytes` |
| the unit that owns it | `owbs-workspace-telegrambot.service` | `owbs-workspace-openwebui-bash-sandbox.service` |
| the agent and the proxy | **2.33.0** | **2.33.0** |
| the agent's restarts | 0 | 0 |

The bot that drives the production sandbox lives in a **different
repository** (`vaskes/llama.cpp_telegram`). It is out of scope here: this
repository is the sandbox, and diagnosis of the bot is read-only.

Both units are `Before=docker.service`, `PartOf=docker.service`,
`RemainAfterExit=yes`, and **enabled**. The two hand-made units that
caused the 2026-12-05 incident were removed on 2026-12-05.

## 3. What was done

### The release history, and what each release was for

| release | date | what it fixed |
|---|---|---|
| v2.33.0 | 2026-12-06 | the ceiling has a **boot owner**, and the deploy installs it |
| v2.32.0 | 2026-12-03 | the ceiling is **mounted before** the daemon starts the containers; the setup script recognises a mounted workspace and never empties it |
| v2.31.0 | 2025-11-05 | the sandbox grew into a tool server (vision, browser, memory), and the boundary held |
| v2.30.0 | 2025-11-04 | the caller's limits stopped being the server's limits |
| v2.29.0 – v2.25.0 | 2025-11-02…04 | the template's knobs turned on, the token separated from the model, the privilege posture named and checked |
| v2.24.0 – v2.20.0 | 2025-10-30…11-01 | the file doors, the session registry, the stdout budget, the review waves' findings closed |

The full list with the reasoning is in [CHANGELOG.md](CHANGELOG.md); every
review finding and the check that closes it is in
[docs/REVIEW-CHECKLIST.md](docs/REVIEW-CHECKLIST.md).

### The two incidents that shaped the last three weeks

Both are worth reading in full: they are the template for how a defect is
handled in this repository, and the second one is the reason v2.33.0
exists.

**Incident #1 — 2026-12-03, 443 restarts.** The host rebooted; the
configuration reference said the workspace's mount "belongs to the stack,
not to the host's boot". On a host whose daemon starts at boot, that
sentence was the defect: the daemon started the containers at 03:58:21 and
the filesystem was mounted at 03:58:22 — one second too late. The agent
measured `1933268516864 bytes` where it had been promised `4294967296`
(1.76 TiB — the host's own partition) and refused to serve, correctly,
443 times over. v2.32.0 fixed the **order**.

**Incident #2 — 2026-12-05, 263 restarts.** The host rebooted at 20:11
MSK; the daemon started the containers at 20:12; the bot's agent
crash-looped 263 times with the same message. The unit that owns the
ceiling had been installed **by hand**, under **one name**, for **two
deployments that share the host** — the second installation overwrote the
first, and the bot's workspace was left with **no unit at all**. v2.32.0
had fixed the order and left the **ownership** outside the repository.
v2.33.0 fixed the ownership:

* `tools/install-workspace-unit.sh` — the installer, in the repository. The
  unit's **name comes from the workspace's path**, so two deployments on
  one host have two units and neither takes the other's away. It refuses
  to overwrite a unit that owns another workspace (exit 3), refuses an
  environment file that names another one (exit 3), enables and starts the
  unit, checks that the workspace really is a mount point (exit 4), and
  writes the unit's name into the deployment's environment file.
* `tools/recreate.sh` — the deploy installs the unit between making the
  ceiling and starting the stack, and **refuses to go on without one**
  (exit 5). A runner with no systemd has to say so out loud
  (`AGENT_SKIP_WORKSPACE_UNIT=1`) instead of skipping it silently.
* the agent's **refusal names the unit** that makes the ceiling, because
  the operator reads that line while the container crash-loops.

### The verification that closed it

A restart of the **docker daemon only** — the same `Before=docker.service`
ordering as a reboot, without the risk of one. Measured on llmhost1,
2026-12-05, 23:56 UTC:

| what | value |
|---|---|
| the daemon restart | 11 s |
| the containers | all 10 back, both agents healthy in ~10 s |
| the agents' restarts | **0** — no crash loop |
| the prod agent's log | `workspace ceiling: the workspace is a filesystem of 4152066048 bytes` |
| the polygon agent's log | `4189814784 bytes`, 0 restarts |
| the mounts | `/dev/loop23` and `/dev/loop22` survived |

## 4. What is verified, and by what

| what | value | where it is checked |
|---|---|---|
| the suite | **1357 tests** | `python3 -m unittest discover -s tests` |
| ruff | `check` and `format --check` clean | the CI job "Lint (ruff)" |
| the mutation sweep | **36 scripts / 464 mutations / 0 escaped** | `bash tools/run-sweep.sh tools/mutation-check-*.sh` |
| the required checks | **13/13** on the pull request and on `main` | [docs/required-status-checks.txt](docs/required-status-checks.txt) |
| the branch protection | 13 strict contexts, `enforce_admins`, linear history, conversation resolution, no force-push, no deletions, no required reviews | the repository's settings |
| the live stands | both on 2.33.0, both healthy, 0 restarts | [§2](#2-the-state-of-the-stands) |

## 5. What is **not** done

The honest list. Nothing here is a surprise: each item was measured, and
each one has an owner or a decision.

1. **The deployment host cannot build the image.** `cdn.playwright.dev`
   times out from llmhost1 (measured 2026-12-03 and again 2026-12-05,
   while `archive.ubuntu.com` answers at 200 and `pypi.org` answers
   intermittently). The base image `ubuntu:26.04` also moved, so the
   runtime stage's layers are invalidated and the layer that carries the
   browser is rebuilt on **every** deploy — and that layer needs the CDN.
   The v2.33.0 image was therefore built by the CI from the same
   `Dockerfile.sandbox` and shipped as an artifact. **This is the biggest
   open operational item**: see [§6](#6-the-todo-in-order), item 1.
2. **The polygon's compose file does not pass `AGENT_WORKSPACE_UNIT`.**
   `docker-compose.test.yml` is a local fork of the repository's compose
   file. The polygon's ceiling **has** a unit and works; what is missing
   is that the polygon's agent cannot *name* that unit in its refusal (it
   names the installer instead). The production stand names it correctly.
3. **`7zip` is not in the image.** It was installed by hand into a
   container's writable layer on 2026-12-03 and disappears on the next
   recreate. If the operator wants it for the model, it belongs in
   `Dockerfile.sandbox`.
4. **The sandbox's egress is unbounded and the uplink is flaky.** The
   jail reaches the open web (by design, measured), and the host's own
   route to `pypi.org` stalls intermittently — a TLS handshake that hangs
   exactly to the client timeout. Hints: a cached PMTU of 1420 on a path
   that carries 1500, and `tcp_mtu_probing=0`. No host-level change has
   been made.
5. **The bot's own prompt still carries a false claim.** The bot
   repository says the sudo policy is "not a wall … nor for anything that
   needs to write outside /workspace". The measured reality: the sandbox
   is privileged by configuration (`AGENT_ALLOW_SUDO=1`), and the real
   blocker for a system-wide install is **PEP 668**, not the policy. That
   is the bot's file, not this repository's — read-only from here.
6. **No search engine, no sub-agents, no multi-tenancy.** These are
   deliberate exclusions, recorded with the operator's words in
   [docs/ROADMAP.md](docs/ROADMAP.md). They are not unfinished work.
7. **The privilege posture on both stands is ON** (sudo, a writable root
   filesystem). That is the operator's decision for private, secured
   deployments. If the threat model changes, `tools/check-posture.sh` is
   the thing that refuses a half-root.

## 6. The TODO, in order

| # | what | why | who |
|---|---|---|---|
| 1 | **Decide how the deployment host gets its image**: merge `ops-image-artifact` into `main` and let the deploy pull the artifact from the CI, or fix the host's route (PMTU/`tcp_mtu_probing`), or keep the manual path | every deploy on llmhost1 depends on it, and the deploy already failed on it once (2026-12-05) | the operator |
| 2 | Patch the polygon's fork (`docker-compose.test.yml`) with `AGENT_WORKSPACE_UNIT`, or decide it does not matter | the polygon's refusal cannot name its unit | the operator |
| 3 | Put `7zip` (and anything else the model is expected to have) into `Dockerfile.sandbox` | the writable layer dies with the container | the operator |
| 4 | Harden the sandbox's package installs against a flaky uplink (retries, a mirror, a wheelhouse refresh) | the model's own installs fail in the same way the deploy's did | the maintainer |
| 5 | Write the next release's notes from the measured facts, not from the intention | the two incidents in this file were both found by a measurement the notes did not have | the maintainer |
| 6 | Re-measure the egress table on the host after the network changes | the numbers in [§5](#5-what-is-not-done) are from 2026-12-03/05 | the maintainer |

## 7. The runbook

### The deploy order — the rule everything else follows

```
stack down  →  filesystem mounted  →  stack up
```

and, since v2.33.0, the unit that owns the mount is installed **between
the mount and the start**:

```
stack down → filesystem mounted → unit installed → stack up
```

The reason is mechanical: **a bind captures whatever is at the path when
the container starts.** A container that comes up without the mount binds
the plain directory underneath it — the host's own partition — and the
agent then measures 1.76 TiB where it was promised 4 GiB and refuses to
serve. That refusal is the guard working; the stack was brought up wrong.
`docker compose up --force-recreate` is **forbidden** for the same
reason: it removes and starts in one command, and the mount cannot be
made in between.

### The production deploy

```bash
cd /opt/telegrambot/sandbox
bash /opt/telegrambot/prod-deploy.sh main
```

That script fetches `main`, refuses a checkout the remote does not have,
checks the privilege posture, takes the stack down, makes the ceiling,
**installs the boot owner**, builds, starts, and then verifies that the
running modules are byte-for-byte the checked-out ones. It was patched on
2026-12-05 to install the unit; the previous copy is
`prod-deploy.sh.bak-v2330`.

**But the image cannot be built on that host** ([§5](#5-what-is-not-done),
item 1), so the image comes from the CI:

```bash
# on the CI (the workflow lives on the branch ops/image-artifact)
gh workflow run ops-image-artifact.yml --ref main
# download the artifact owbs-agent-image.tar.gz, copy it to the host, and:
gunzip -c owbs-agent-image.tar.gz | docker load
docker compose --env-file /opt/telegrambot/.env.sandbox -f docker-compose.production.yml build openapi-proxy
cd /opt/telegrambot/sandbox && set -a && . /opt/telegrambot/.env.sandbox && set +a
docker compose -f docker-compose.production.yml rm -sf
bash tools/setup-workspace.sh "$AGENT_WORKSPACE_PATH" "$AGENT_WORKSPACE_SIZE"
bash tools/install-workspace-unit.sh /opt/telegrambot/sandbox /opt/telegrambot/.env.sandbox "$AGENT_WORKSPACE_PATH"
docker compose -f docker-compose.production.yml up -d
```

The polygon deploy is the same shape, with `repo/` and
`docker-compose.test.yml`; its script is `/opt/OpenWebUI-bash-sandbox/redeploy.sh`
(patched the same day, previous copy `.bak-v2330`).

### The verification checklist

Run it after **every** deploy. It is short, and every line of it has
caught something.

```bash
# 1. the version and the code are the checked-out code
docker exec tb-sandbox-agent python3 -c "import agent_core; print(agent_core.__version__)"
docker exec tb-sandbox-agent sha256sum /home/agent/agent_api.py
sha256sum agent_api.py

# 2. the ceiling is a filesystem, and it is the declared size
docker logs tb-sandbox-agent 2>&1 | grep -i ceiling | tail -1
findmnt -n -o SOURCE,FSTYPE /opt/telegrambot/sandbox-workspace

# 3. the boot owner exists, is enabled and is ordered before the daemon
systemctl is-enabled owbs-workspace-telegrambot.service
systemctl show owbs-workspace-telegrambot.service -p Before -p PartOf

# 4. the agent knows its unit
docker exec tb-sandbox-agent printenv AGENT_WORKSPACE_UNIT

# 5. the door answers, from inside the ceiling
curl -sS -X POST http://127.0.0.1:8090/bash -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"command":"id -u && df -h /workspace | tail -1"}'

# 6. no crash loop
docker inspect -f '{{.Name}} restarts={{.RestartCount}}' tb-sandbox-agent
```

### The proof that the boot fix works

```bash
systemctl restart docker      # 11 s; every container has restart: unless-stopped
```

Then repeat the checklist. The expectation: the containers come back, the
restarts stay at 0, and the agent reports the ceiling's size. All ten
containers on that host have `restart: unless-stopped` or `always`.

## 8. How a change lands here

```
branch  →  PR  →  CI (13 required checks)  →  rebase-merge into main
        →  annotated tag  →  GitHub Release  →  deploy  →  verify
```

* `main` is protected: 13 strict required contexts, `enforce_admins: true`,
  linear history, conversation resolution, no force-push, no deletions,
  and **no required reviews** (the owner of this repository reviews by
  reading the CI). The canonical list of the required contexts lives in
  the tree: [docs/required-status-checks.txt](docs/required-status-checks.txt).
* Every commit is green before it is pushed. A skipped test is **not** a
  green test.
* The mutation sweep runs in CI and locally:
  `PY=/path/to/python bash tools/run-sweep.sh tools/mutation-check-*.sh`.
* Documentation, release notes and PR bodies are in **English**; the
  operational chat with the operator is in Russian.
* The README's test counter rides in the same commit as new tests (the
  badge's alt text, the badge's URL and the descriptive bullet).
* **No 64-character hex literal anywhere in a PR's diff** — gitleaks
  scans the whole diff.
* A tag and a release are published only when the maintainer says so.

## 9. The traps

Each of these cost real time. They are written here so that they do not
cost it twice.

* **Read the agent's log before the symptom.** The ceiling check prints
  the size it saw. `1933268516864 bytes` means the container bound the
  host's partition; `4152066048 bytes` means it bound the ceiling.
* **The ceiling is a filesystem, not a quota.** Docker has no quota for a
  volume, so the ceiling is an ext4 filesystem in a sparse file, mounted
  on the host, and the volume binds that mount point.
* **One host can carry two deployments.** The unit's name comes from the
  workspace's path. Two deployments, two units. One name for two
  deployments is what cost the ceiling on 2026-12-05.
* **The sweep runner refuses a dirty tree** (exit 3) and never restores
  the tree. A leftover mutation is a finding, not litter to clean up.
* **The mutation lib reads the pytest summary**: a run that *skipped* is
  INVALID, not a catch. A missing `tmux` makes 87 tests skip — install
  it before a local sweep.
* **A mutation's pattern drifts with the code.**
  `tests/test_mutation_scripts_v2141.py` goes red when a pattern is gone.
  And a pattern that contains a **number** finds the *oldest* occurrence:
  the v2.33.0 wave had to re-point the changelog's mutation away from
  the number, because it was breaking an old release's claim instead of
  the newest one — a mutation that stays green and guards nothing.
* **The CI runs the workflow twice per push** (a `push` and a
  `pull_request` event). Branch protection reads the **latest** run of
  every check name; a waiter that reads the first run of every name will
  call a broken pull request green.
* **A new test can be flaky by accident.** The v2.33.0 wave's CI caught a
  test that looked for a bare `"__"` in the rendered unit and tripped on
  the *temporary directory's own name* (eight characters out of
  `a-z0-9_`). Ask for the template's placeholders **by name**.
* **The image build needs the network** — the browser is 400 MB from
  `cdn.playwright.dev`. On llmhost1 that route is dead.
* **The unit's `ExecStart` reads the deployment's env file.** If that file
  is missing or names another workspace at boot, the unit mounts the
  wrong path.
* **The sandbox is privileged by configuration.** `sudo -n id` answers
  `uid=0` inside the container, and the root filesystem is writable. The
  real blocker for a system-wide `pip install` is **PEP 668**, not the
  policy — use a virtual environment or `--break-system-packages`.
* **EACCES is not EROFS.** A permission error on `/var/lib/dpkg/lock-frontend`
  means the filesystem is writable and the process is not root.

## 10. The map

| what | where |
|---|---|
| the configuration reference | [docs/CONFIGURATION.md](docs/CONFIGURATION.md) |
| the security model and the privilege posture | [docs/SECURITY.md](docs/SECURITY.md) |
| the architecture | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| the road map and the operator's decisions | [docs/ROADMAP.md](docs/ROADMAP.md) |
| every review finding and the check that closes it | [docs/REVIEW-CHECKLIST.md](docs/REVIEW-CHECKLIST.md) |
| the MCP contract with a bot | [docs/HANDOFF-mcp.md](docs/HANDOFF-mcp.md) |
| the binary door's contract | [docs/HANDOFF-binary-transport.md](docs/HANDOFF-binary-transport.md) |
| the stdin and timeout contract | [docs/HANDOFF-stdin-and-timeouts.md](docs/HANDOFF-stdin-and-timeouts.md) |
| the deploy path | `tools/recreate.sh` |
| the boot owner installer | `tools/install-workspace-unit.sh` |
| the unit template | `tools/owbs-workspace.service` |
| the workspace's filesystem | `tools/setup-workspace.sh` |
| the posture check | `tools/check-posture.sh` |
| the volume check | `tools/check-workspace-volume.sh` |
| the mutation runner | `tools/run-sweep.sh`, `tools/mutation-lib.sh` |
| the release history | [CHANGELOG.md](CHANGELOG.md) |
| the last release's notes | <https://github.com/vaskes/OpenWebUI-bash-sandbox/releases/tag/v2.33.0> |

## 11. The first three things to do

1. **Read the live state before changing anything.** The agent's log, the
   unit's state, the mount, the container's restart count — the
   checklist in [§7](#the-verification-checklist) is the shortest path.
2. **Run the suite and the sweep locally before you touch the code.**
   `python3 -m unittest discover -s tests` and
   `bash tools/run-sweep.sh tools/mutation-check-*.sh` (install `tmux`
   first, or 87 tests skip and the sweep calls itself INVALID).
3. **Take [§6](#6-the-todo-in-order) item 1 to the operator.** The
   deployment path on llmhost1 is one dead route away from failing again,
   and the choice is not the maintainer's to make alone.
