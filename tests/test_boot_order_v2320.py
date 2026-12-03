"""The ceiling has to exist before Docker starts the containers.

The sandbox's workspace is a filesystem with a hard ceiling, and the
container gets it through a named volume that binds a host path. A bind
captures whatever is at that path at the moment the volume is mounted
into the container -- so the ceiling has to be mounted *before* the
daemon starts the containers, and not one second after.

Measured on the production host, 2026-12-03: the host rebooted at
03:58, the daemon started the containers at 03:58:21, the workspace's
filesystem was mounted at 03:58:22, and both agents crash-looped with
443 restarts. The agent's log named the size it was looking at --
``1933268516864 bytes, not the 4294967296 bytes that were asked for
(4g)`` -- 1.76 TiB, which is the host's own partition. The guard was
right. The order was wrong.

Two things are pinned here:

* the repository ships the unit that orders the mount before the
  daemon, and the order lives in that unit, where it can be read and
  tested;
* the setup script recognises a workspace that is *already mounted* --
  including a mount point that carries more than one mount line -- and
  never empties it. The script emptied the mounted workspace on the
  same day, for the same reason: the capture of the mount table held
  two lines, the two lines were not equal to the path, and a script
  that thinks the workspace is not mounted empties the directory before
  it mounts.
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = pathlib.Path(__file__).resolve().parents[1]
UNIT = ROOT / "tools" / "owbs-workspace.service"
SCRIPT = ROOT / "tools" / "setup-workspace.sh"
RECREATE = ROOT / "tools" / "recreate.sh"
CONFIGURATION = ROOT / "docs" / "CONFIGURATION.md"
SECURITY = ROOT / "docs" / "SECURITY.md"

#: The three places a copy of the unit has to be changed.
PLACEHOLDERS = ("__ENV_FILE__", "__REPO__", "__WORKSPACE_PATH__")


def _flat(path: pathlib.Path) -> str:
    """Prose is compared with its whitespace folded: the claim matters,
    the line break does not."""
    return re.sub(r"\s+", " ", path.read_text(encoding="utf-8")).strip()


def _unit_text() -> str:
    """The unit as a copy of it would be: the placeholders filled in."""
    text = UNIT.read_text(encoding="utf-8")
    for token, value in (
        ("__ENV_FILE__", "/opt/owbs/owbs.env"),
        ("__REPO__", "/opt/owbs/repo"),
        ("__WORKSPACE_PATH__", "/opt/owbs-workspace"),
    ):
        text = text.replace(token, value)
    return text


def _sections(text: str) -> dict[str, list[str]]:
    """The systemd unit, as its sections: the lines of each, without
    the comments."""
    out: dict[str, list[str]] = {}
    name = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            name = line[1:-1]
            out.setdefault(name, [])
            continue
        if name:
            out[name].append(line)
    return out


def _values(sections: dict[str, list[str]], section: str, key: str) -> list[str]:
    """Every value a key has in one section."""
    found: list[str] = []
    for line in sections.get(section, []):
        name, _, value = line.partition("=")
        if name.strip() == key:
            found.append(value.strip())
    return found


class TestTheUnitOrdersTheWorkspaceBeforeTheDaemon(unittest.TestCase):
    """The unit is the rule, and the rule is in the repository.

    The units that were installed on 2026-12-03 said
    ``After=docker.service`` and ``Requires=docker.service``: the
    workspace was mounted *after* the daemon had started the
    containers, and the containers had already bound the plain
    directory underneath the mount. A hand-made unit per deployment is
    how that happened; the unit that carries the order is in the
    repository, and this is what keeps it there.
    """

    def setUp(self) -> None:
        self.text = _unit_text()
        self.sections = _sections(self.text)

    def test_the_unit_is_in_the_repository(self) -> None:
        self.assertTrue(
            UNIT.exists(),
            "tools/owbs-workspace.service is missing -- the order that lost "
            "the ceiling has to be in the repository, not in a unit that "
            "each deployment makes by hand",
        )

    def test_the_unit_orders_the_workspace_before_the_daemon(self) -> None:
        self.assertIn(
            "docker.service",
            _values(self.sections, "Unit", "Before"),
            "the unit does not order itself before docker.service -- the "
            "containers are started against whatever is at the workspace's "
            "path, and that has to be the filesystem with the ceiling",
        )
        self.assertIn(
            "Before=docker.service",
            self.sections.get("Unit", []),
            "the unit does not say Before=docker.service -- Before is the "
            "direction that works: the ceiling is mounted, then the daemon "
            "brings the containers up",
        )

    def test_the_unit_does_not_wait_for_the_daemon(self) -> None:
        for key in ("After", "Requires"):
            self.assertNotIn(
                "docker.service",
                _values(self.sections, "Unit", key),
                f"the unit says {key}=docker.service -- that is the defect "
                "of 2026-12-03: the workspace is mounted after the "
                "containers have already bound the plain directory",
            )

    def test_the_unit_belongs_to_the_daemon_s_life(self) -> None:
        self.assertIn(
            "docker.service",
            _values(self.sections, "Unit", "PartOf"),
            "the unit does not say PartOf=docker.service -- a restarted "
            "daemon has to find the ceiling already mounted, and has to "
            "make it again before it starts anything",
        )

    def test_the_unit_waits_for_the_mount_point(self) -> None:
        paths = _values(self.sections, "Unit", "RequiresMountsFor")
        self.assertTrue(
            paths,
            "the unit does not say RequiresMountsFor -- the mount point's "
            "own filesystem has to be there before the unit runs, or the "
            "mount is made on a directory that is not there yet",
        )
        for path in paths:
            self.assertTrue(
                path.startswith("/"),
                f"RequiresMountsFor={path} is not an absolute path -- "
                "systemd needs one to find the mount",
            )

    def test_the_unit_makes_the_workspace(self) -> None:
        starts = _values(self.sections, "Service", "ExecStart")
        self.assertTrue(starts, "the unit has no ExecStart -- it starts nothing")
        for start in starts:
            self.assertIn(
                "tools/setup-workspace.sh",
                start,
                "the unit does not run tools/setup-workspace.sh -- the "
                "filesystem with the ceiling is made by that script, and "
                "nothing else makes it",
            )

    def test_the_unit_makes_the_filesystem_once_and_stays(self) -> None:
        self.assertIn(
            "oneshot",
            _values(self.sections, "Service", "Type"),
            "the unit is not a oneshot -- it makes a filesystem, and a "
            "unit that is restarted keeps running",
        )
        self.assertIn(
            "yes",
            _values(self.sections, "Service", "RemainAfterExit"),
            "the unit does not stay after exit -- systemd would run the "
            "mount again on every restart of the unit",
        )

    def test_the_unit_names_the_places_a_copy_has_to_change(self) -> None:
        template = UNIT.read_text(encoding="utf-8")
        for token in PLACEHOLDERS:
            self.assertIn(
                token,
                template,
                f"the template does not name {token} -- a copy of the unit "
                "has to say where this deployment's environment file, "
                "checkout and workspace are, and a placeholder nobody can "
                "see is a placeholder nobody changes",
            )
        self.assertNotIn(
            "__",
            self.text,
            "the unit still carries a placeholder after the three were "
            "filled in -- the copy that is installed has to be a unit, "
            "not a template",
        )


class TestTheScriptRecognisesAMountedWorkspace(unittest.TestCase):
    """The script has to see the workspace that is there.

    The workspace's mount point can carry more than one mount: a bind
    that was made while the filesystem was mounted carries a copy of
    that mount, and a mount of the same device stacked on the same path
    prints twice. The capture of the mount table then holds two lines,
    and two lines are not equal to the path -- so a script that
    compared the whole capture with the path always answered "not
    mounted".

    That answer emptied the mounted workspace: a script that thinks the
    workspace is not mounted clears the directory before it mounts, and
    the directory under a mount is the agent's work -- the session
    registry, everything the model wrote. It happened on the production
    host on 2026-12-03.
    """

    def _workspace(self, tmp: pathlib.Path) -> dict[str, object]:
        """A workspace with a file in it, and a mount table of our own.

        The table carries two mounts on the same path: the host's own
        partition underneath (what a container binds when the ceiling
        is not mounted yet) and the loop device that carries our image
        on top of it. The topmost one is what the container sees.
        """
        mountpoint = tmp / "workspace"
        mountpoint.mkdir()
        mountpoint.chmod(0o1777)
        image = tmp / "workspace.img"
        image.write_bytes(b"x" * 1024)
        kept = mountpoint / "agent-sessions.json"
        kept.write_text('{"session": 1}', encoding="utf-8")

        bindir = tmp / "bin"
        bindir.mkdir()
        fakes = {
            "findmnt": (
                "#!/usr/bin/env bash\n"
                'case "$*" in\n'
                '    *"-no TARGET"*) printf "%s\\n%s\\n" "$MOUNTPOINT_FAKE" "$MOUNTPOINT_FAKE" ;;\n'
                '    *"-no SOURCE"*) printf "%s\\n%s\\n" "$SOURCE_UNDER" "$SOURCE_TOP" ;;\n'
                '    *"-no OPTIONS"*) printf "%s\\n%s\\n" "$OPTIONS_UNDER" "$OPTIONS_TOP" ;;\n'
                '    *) echo "" ;;\n'
                "esac\n"
            ),
            "losetup": f'#!/usr/bin/env bash\necho "/dev/loop999 {image}"\n',
            # The script mounts, so it wants to be root. It is not.
            "id": "#!/usr/bin/env bash\necho 0\n",
            "mount": "#!/usr/bin/env bash\nexit 0\n",
            "truncate": "#!/usr/bin/env bash\nexit 0\n",
            "mkfs.ext4": "#!/usr/bin/env bash\nexit 0\n",
            "resize2fs": "#!/usr/bin/env bash\nexit 0\n",
            "e2fsck": "#!/usr/bin/env bash\nexit 0\n",
            "dumpe2fs": "#!/usr/bin/env bash\nexit 0\n",
            "df": "#!/usr/bin/env bash\necho 'fake 1.0K 1.0K 1.0K /fake'\n",
        }
        for name, body in fakes.items():
            path = bindir / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)

        return {
            "mountpoint": mountpoint,
            "image": image,
            "kept": kept,
            "bindir": bindir,
            "env": {
                "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
                "MOUNTPOINT_FAKE": str(mountpoint),
                "SOURCE_UNDER": f"/dev/nvme0n1p4[{mountpoint}]",
                "SOURCE_TOP": "/dev/loop999",
                "OPTIONS_UNDER": "rw,relatime",
                "OPTIONS_TOP": "rw,nosuid,nodev,relatime",
            },
        }

    def _run(self, workspace: dict[str, object], *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(SCRIPT), *args],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, **workspace["env"]},  # type: ignore[dict-item]
        )

    def test_a_mount_point_with_two_mounts_is_a_mounted_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = self._workspace(pathlib.Path(tmp))
            result = self._run(workspace, "--check", str(workspace["mountpoint"]), "1k")
        self.assertEqual(
            result.returncode,
            0,
            f"the workspace was not recognised: {result.stdout}{result.stderr}",
        )
        self.assertNotIn(
            "not mounted",
            result.stderr,
            "the mount point carries two mounts and the script called it "
            "unmounted -- the capture of the mount table is compared with "
            "the path, and two lines are not equal to the path",
        )
        self.assertIn(
            "is the workspace filesystem",
            result.stdout,
            "the script did not say what it found -- a check that answers "
            "nothing is a check that cannot be read",
        )

    def test_the_topmost_mount_is_the_one_that_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = self._workspace(pathlib.Path(tmp))
            result = self._run(workspace, "--check", str(workspace["mountpoint"]), "1k")
        self.assertNotIn(
            "is not our image",
            result.stderr,
            "the topmost mount is the loop device that carries our image, "
            "and the script did not recognise it as ours -- the row under "
            "it is the host's own partition, and that is not what the "
            "container sees",
        )

    def test_a_mounted_workspace_is_not_emptied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workspace = self._workspace(pathlib.Path(tmp))
            result = self._run(workspace, str(workspace["mountpoint"]), "1k")
            kept = workspace["kept"]
            alive = kept.exists()
        self.assertTrue(
            alive,
            "the mounted workspace was emptied -- the script cleared the "
            "directory before mounting, and the directory under a mount "
            "is the agent's work, not leftovers",
        )
        self.assertNotIn(
            "the leftovers of an earlier workspace are removed",
            result.stdout,
            "the script emptied a mounted workspace",
        )

    def test_a_plain_directory_is_not_a_mounted_workspace(self) -> None:
        """The rewrite must not make any directory look mounted.

        findmnt answers with the nearest mount that CONTAINS the path,
        so a plain directory inside a mounted filesystem gets that
        filesystem too. The workspace is mounted only when the path IS
        the target of a mount.
        """
        with tempfile.TemporaryDirectory() as tmp:
            plain = pathlib.Path(tmp) / "not-mounted"
            plain.mkdir()
            result = subprocess.run(
                ["bash", str(SCRIPT), "--check", str(plain), "1k"],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertNotEqual(
            result.returncode,
            0,
            "the check accepted a directory that is not mounted",
        )
        self.assertIn(
            "not mounted",
            result.stderr,
            "a plain directory was taken for a mounted workspace",
        )


class TestTheDeployOrderIsWrittenDown(unittest.TestCase):
    """The order is the rule, and the deploy path has it too.

    A deploy removes the containers, and a removed container takes the
    mount with it -- so the deploy has to make the ceiling again before
    it starts anything.
    """

    def test_the_deploy_removes_the_containers_before_it_mounts(self) -> None:
        text = RECREATE.read_text(encoding="utf-8")
        removed = text.find("rm -sf")
        mounted = text.find("setup-workspace.sh")
        started = text.find("up -d")
        self.assertNotEqual(
            mounted,
            -1,
            "the deploy does not make the ceiling -- the workspace's "
            "filesystem has to be mounted before the stack is started",
        )
        self.assertLess(
            removed,
            mounted,
            "the deploy starts the containers before it removes the old "
            "ones -- the old container holds the mount, and the new one "
            "binds a plain directory",
        )
        self.assertLess(
            mounted,
            started,
            "the deploy starts the containers before the ceiling is "
            "mounted -- the container binds whatever is at the path",
        )


class TestTheDocumentsNameTheOrder(unittest.TestCase):
    """The claim and the implementation have to agree.

    The configuration reference used to say that the mount belongs to
    the stack and not to the host's boot. That was the defect of
    2026-12-03 in one sentence: on a host where the daemon starts at
    boot, "not part of the host's boot" means the containers are
    started against the plain directory.
    """

    def setUp(self) -> None:
        self.configuration = _flat(CONFIGURATION)
        self.security = _flat(SECURITY)

    def test_the_configuration_reference_names_the_unit(self) -> None:
        self.assertIn(
            "tools/owbs-workspace.service",
            self.configuration,
            "the configuration reference does not name the unit -- the "
            "order has to be installable, and the unit in the repository "
            "is the one to install",
        )

    def test_the_configuration_reference_names_the_order(self) -> None:
        self.assertIn(
            "Before=docker.service",
            self.configuration,
            "the configuration reference does not name the order that "
            "matters -- the ceiling is mounted before the daemon starts "
            "the containers",
        )

    def test_the_old_claim_is_gone(self) -> None:
        self.assertNotIn(
            "The mount belongs to the stack, not to the host's boot",
            self.configuration,
            "the configuration reference still says the mount does not "
            "belong to the host's boot -- on a host where the daemon "
            "starts at boot, that is the crash loop of 2026-12-03",
        )

    def test_the_security_model_names_the_order(self) -> None:
        self.assertIn(
            "Before=docker.service",
            self.security,
            "the security model does not name the order -- the ceiling is "
            "a promise about the filesystem the container sees, and the "
            "order is what makes the promise true",
        )

    def test_the_security_model_names_the_measured_case(self) -> None:
        self.assertIn(
            "1933268516864 bytes",
            self.security,
            "the security model does not record the measured size the "
            "agent saw -- 1.76 TiB where 4 GiB were promised is the "
            "number that says what happened",
        )


class TestTheRefusalNamesTheFix(unittest.TestCase):
    """The refusal is the operator's window into the failure.

    On 2026-12-03 the agents crash-looped with 443 restarts, and the
    one line that said what was wrong said it wrong: it told the
    operator that the mount "belongs to the stack and is made when the
    stack starts" -- the rule that had just cost the ceiling. A refusal
    that names the unit that makes the ceiling is a refusal the
    operator can act on without a second incident.
    """

    def test_the_refusal_names_the_unit(self) -> None:
        text = (ROOT / "agent_api.py").read_text(encoding="utf-8")
        self.assertIn(
            "owbs-workspace.service",
            text,
            "the agent's refusal does not name the unit that makes the "
            "ceiling -- the operator reads this line while the container "
            "crash-loops, and it has to say what to do",
        )

    def test_the_refusal_does_not_state_the_old_rule(self) -> None:
        text = (ROOT / "agent_api.py").read_text(encoding="utf-8")
        self.assertNotIn(
            "the mount belongs to the stack",
            text,
            "the agent's refusal still says the mount belongs to the "
            "stack and is made when the stack starts -- that is the rule "
            "that lost the ceiling on 2026-12-03",
        )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
