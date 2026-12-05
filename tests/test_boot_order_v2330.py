"""The ceiling has to have a boot owner, and the deploy has to install it.

Measured on the production host, 2026-12-05: the host rebooted at
20:11 MSK, the daemon started the containers at 20:12, and the bot's
sandbox agent crash-looped 263 times. The workspace's filesystem was
not mounted, so the named volume bound a plain directory on the host's
1.8 TB partition and the agent refused to serve -- the v2.21.0 guard
doing its job, against a stack that had been brought up wrong.

The cause was in this repository's own procedure. The unit that mounts
the workspace's filesystem before the daemon starts the containers was
installed BY HAND, under ONE name, for TWO deployments that share one
host. The second installation overwrote the first, and the bot's
workspace was left with no unit at all -- the unit that existed on the
host belonged to the other deployment.

So the properties pinned here are:

* the unit's name comes from the workspace's path, so two deployments
  on one host have two units and neither takes the other's away;
* the unit is installed from the repository, and the installer refuses
  to take a unit that belongs to another workspace;
* the deploy installs it -- a deployment cannot exist without a boot
  owner for its ceiling;
* the agent's refusal names the unit that makes the ceiling, because
  the operator reads that line while the container crash-loops.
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
INSTALLER = ROOT / "tools" / "install-workspace-unit.sh"
TEMPLATE = ROOT / "tools" / "owbs-workspace.service"
RECREATE = ROOT / "tools" / "recreate.sh"
API = ROOT / "agent_api.py"
COMPOSE = ROOT / "docker-compose.yml"
PRODUCTION = ROOT / "docker-compose.production.yml"
CONFIGURATION = ROOT / "docs" / "CONFIGURATION.md"
SECURITY = ROOT / "docs" / "SECURITY.md"

#: Two deployments that live on one host.
BOT_PATH = "/opt/telegrambot/sandbox-workspace"
OPENWEBUI_PATH = "/opt/OpenWebUI-bash-sandbox/sandbox-workspace"


def _flat(path: pathlib.Path) -> str:
    """Prose is compared with its whitespace folded: the claim matters,
    the line break does not."""
    return re.sub(r"\s+", " ", path.read_text(encoding="utf-8")).strip()


def _stubs(tmp: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """A bin directory with the two binaries the installer calls.

    The installer talks to systemd and to the mount table; a test must
    not touch either. The stubs record what they were asked to do, so
    the test can read the calls instead of trusting the exit code.
    """
    bindir = tmp / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp / "calls.log"
    systemctl = bindir / "systemctl"
    systemctl.write_text(
        '#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "' + str(log) + '"\nexit 0\n',
        encoding="utf-8",
    )
    systemctl.chmod(0o755)
    findmnt = bindir / "findmnt"
    findmnt.write_text(
        "#!/usr/bin/env bash\n"
        'if [ -n "$MOUNT_SOURCE_FAKE" ]; then printf "%s\\n" "$MOUNT_SOURCE_FAKE"; fi\n'
        "exit 0\n",
        encoding="utf-8",
    )
    findmnt.chmod(0o755)
    return bindir, log


def _installer_env(tmp: pathlib.Path, mount_source: str = "/dev/loop999") -> dict[str, str]:
    bindir, _ = _stubs(tmp)
    return {
        "PATH": f"{bindir}:{os.environ.get('PATH', '')}",
        "MOUNT_SOURCE_FAKE": mount_source,
        "AGENT_UNIT_DIR": str(tmp / "units"),
    }


class TestTheInstallerNamesTheUnitAfterTheWorkspace(unittest.TestCase):
    """One host can carry more than one deployment.

    The bot's sandbox and the OpenWebUI stack live side by side on the
    production host. Each of them has its own workspace, and each of
    them needs its own unit. One name for both is how the bot's
    deployment ended up without a boot owner on 2026-12-05.
    """

    def test_the_installer_is_in_the_repository(self) -> None:
        self.assertTrue(
            INSTALLER.exists(),
            "tools/install-workspace-unit.sh is missing -- the unit that "
            "owns the ceiling at boot has to be installed by something "
            "that is in the repository, not by a shell on one host",
        )
        self.assertTrue(
            os.access(INSTALLER, os.X_OK),
            "the installer is not executable -- the deploy calls it",
        )

    def test_the_installer_is_valid_bash(self) -> None:
        result = subprocess.run(
            ["bash", "-n", str(INSTALLER)], capture_output=True, text=True, check=False
        )
        self.assertEqual(
            result.returncode,
            0,
            f"the installer does not parse: {result.stderr}",
        )

    def test_the_unit_name_comes_from_the_workspace_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            env_file = root / "env"
            env_file.write_text("AGENT_WORKSPACE_PATH=" + BOT_PATH + "\n", encoding="utf-8")
            result = subprocess.run(
                [
                    "bash",
                    str(INSTALLER),
                    "--dry-run",
                    str(ROOT),
                    str(env_file),
                    BOT_PATH,
                ],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, **_installer_env(root)},
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "unit: owbs-workspace-telegrambot.service",
            result.stdout,
            "the unit's name does not come from the workspace's path -- "
            "two deployments on one host would fight over one unit",
        )

    def test_two_deployments_on_one_host_get_two_units(self) -> None:
        names = []
        for path in (BOT_PATH, OPENWEBUI_PATH):
            with tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                env_file = root / "env"
                env_file.write_text("AGENT_WORKSPACE_PATH=" + path + "\n", encoding="utf-8")
                result = subprocess.run(
                    [
                        "bash",
                        str(INSTALLER),
                        "--dry-run",
                        str(ROOT),
                        str(env_file),
                        path,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    env={**os.environ, **_installer_env(root)},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                names.append(result.stdout.splitlines()[0])
        self.assertNotEqual(
            names[0],
            names[1],
            "two deployments on one host got the same unit -- the second "
            "installation overwrites the first one's unit, and that is how "
            "the bot's deployment lost its boot owner on 2026-12-05",
        )

    def test_the_unit_name_is_a_name_and_not_a_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            env_file = root / "env"
            env_file.write_text("AGENT_WORKSPACE_PATH=" + BOT_PATH + "\n", encoding="utf-8")
            result = subprocess.run(
                ["bash", str(INSTALLER), "--dry-run", str(ROOT), str(env_file), BOT_PATH],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, **_installer_env(root)},
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        name = result.stdout.splitlines()[0].split("unit: ", 1)[-1]
        self.assertNotIn("/", name, "a unit's name cannot carry a path separator")


class TestTheInstallerRefusesToTakeAnotherWorkspacesUnit(unittest.TestCase):
    """A unit that belongs to another workspace is not ours to replace."""

    def test_it_refuses_to_overwrite_a_unit_that_owns_another_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            units = root / "units"
            units.mkdir()
            (units / "owbs-workspace-telegrambot.service").write_text(
                "[Unit]\nRequiresMountsFor=/opt/somebody-else/workspace\n",
                encoding="utf-8",
            )
            env_file = root / "env"
            env_file.write_text("AGENT_WORKSPACE_PATH=" + BOT_PATH + "\n", encoding="utf-8")
            result = subprocess.run(
                ["bash", str(INSTALLER), str(ROOT), str(env_file), BOT_PATH],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, **_installer_env(root)},
            )
        self.assertEqual(
            result.returncode,
            3,
            f"the installer took a unit that belongs to another workspace: "
            f"{result.stdout}{result.stderr}",
        )
        self.assertIn(
            "already owns",
            result.stderr,
            "the refusal does not say whose unit it is -- the operator "
            "needs to know which deployment it would have broken",
        )

    def test_it_refuses_an_environment_file_that_names_another_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            env_file = root / "env"
            env_file.write_text(
                "AGENT_WORKSPACE_PATH=/opt/somebody-else/workspace\n", encoding="utf-8"
            )
            result = subprocess.run(
                ["bash", str(INSTALLER), str(ROOT), str(env_file), BOT_PATH],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, **_installer_env(root)},
            )
        self.assertEqual(
            result.returncode,
            3,
            f"the installer accepted an environment file that names another "
            f"workspace: {result.stdout}{result.stderr}",
        )
        self.assertIn(
            "AGENT_WORKSPACE_PATH",
            result.stderr,
            "the refusal does not name the setting that disagrees",
        )


class TestTheInstallerMakesTheCeilingABootOwner(unittest.TestCase):
    """What the installer does has to be more than writing a file."""

    def _install(self, root: pathlib.Path, mount_source: str = "/dev/loop999"):
        env_file = root / "env"
        env_file.write_text("AGENT_WORKSPACE_PATH=" + BOT_PATH + "\n", encoding="utf-8")
        env = _installer_env(root, mount_source)
        result = subprocess.run(
            ["bash", str(INSTALLER), str(ROOT), str(env_file), BOT_PATH],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, **env},
        )
        return result, env_file

    def test_it_installs_enables_and_starts_the_unit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _bindir, log = _stubs(root)
            env_file = root / "env"
            env_file.write_text("AGENT_WORKSPACE_PATH=" + BOT_PATH + "\n", encoding="utf-8")
            result = subprocess.run(
                ["bash", str(INSTALLER), str(ROOT), str(env_file), BOT_PATH],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, **_installer_env(root)},
            )
            calls = log.read_text(encoding="utf-8") if log.exists() else ""
        self.assertEqual(result.returncode, 0, f"{result.stdout}{result.stderr}")
        self.assertIn("daemon-reload", calls, "systemd was never told about the new unit")
        self.assertIn(
            "enable owbs-workspace-telegrambot.service",
            calls,
            "the unit was not enabled -- an unit that is not enabled does "
            "not run at boot, and the ceiling is gone at the next reboot",
        )
        self.assertIn(
            "restart owbs-workspace-telegrambot.service",
            calls,
            "the unit was not started -- the ceiling has to be a fact now, not at the next reboot",
        )

    def test_it_verifies_that_the_workspace_is_a_mount_point(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            result, _ = self._install(root, mount_source="")
        self.assertEqual(
            result.returncode,
            4,
            f"the installer accepted a workspace that is not a mount point: "
            f"{result.stdout}{result.stderr}",
        )
        self.assertIn(
            "not a mount point",
            result.stderr,
            "the refusal does not say what is wrong -- a plain directory "
            "is a promise of a ceiling, not a ceiling",
        )

    def test_it_writes_the_unit_name_into_the_environment_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            result, env_file = self._install(root)
            written = env_file.read_text(encoding="utf-8")
        self.assertEqual(result.returncode, 0, f"{result.stdout}{result.stderr}")
        self.assertIn(
            "AGENT_WORKSPACE_UNIT=owbs-workspace-telegrambot.service",
            written,
            "the unit's name is not in the environment file -- the agent "
            "names the unit in its refusal, and it cannot name a unit it "
            "was never told about",
        )

    def test_it_replaces_a_stale_unit_name_in_the_environment_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            env_file = root / "env"
            env_file.write_text(
                "AGENT_WORKSPACE_PATH=" + BOT_PATH + "\n"
                "AGENT_WORKSPACE_UNIT=owbs-workspace-somethingelse.service\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                ["bash", str(INSTALLER), str(ROOT), str(env_file), BOT_PATH],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, **_installer_env(root)},
            )
            written = env_file.read_text(encoding="utf-8")
        self.assertEqual(result.returncode, 0, f"{result.stdout}{result.stderr}")
        self.assertIn(
            "AGENT_WORKSPACE_UNIT=owbs-workspace-telegrambot.service",
            written,
            "the environment file still carries the unit's old name -- the "
            "agent would name a unit that is not installed",
        )
        self.assertNotIn(
            "owbs-workspace-somethingelse.service",
            written,
            "the environment file still carries the unit's old name -- the "
            "agent would name a unit that is not installed",
        )

    def test_the_installed_unit_has_no_placeholder_left(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            env_file = root / "env"
            env_file.write_text("AGENT_WORKSPACE_PATH=" + BOT_PATH + "\n", encoding="utf-8")
            result = subprocess.run(
                ["bash", str(INSTALLER), "--dry-run", str(ROOT), str(env_file), BOT_PATH],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, **_installer_env(root)},
            )
        # The placeholders are the template's own three, and they are
        # checked one by one on purpose. A bare "__" is the wrong net: the
        # unit carries the paths it was given, and a temporary directory
        # of the test's own can carry a double underscore in its name
        # (tempfile's random part is eight characters out of a-z0-9_).
        # The check then trips on the test's own path, and it trips at
        # random -- measured on the CI runner, 2026-12-05: one of the two
        # runs of this job failed on exactly that, and the other passed.
        for placeholder in ("__ENV_FILE__", "__REPO__", "__WORKSPACE_PATH__"):
            with self.subTest(placeholder=placeholder):
                self.assertNotIn(
                    placeholder,
                    result.stdout,
                    f"the installed unit still carries {placeholder} -- the copy "
                    "that systemd reads has to be a unit, not a template",
                )

    def test_the_installed_unit_says_which_workspace_it_owns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            env_file = root / "env"
            env_file.write_text("AGENT_WORKSPACE_PATH=" + BOT_PATH + "\n", encoding="utf-8")
            result = subprocess.run(
                ["bash", str(INSTALLER), "--dry-run", str(ROOT), str(env_file), BOT_PATH],
                capture_output=True,
                text=True,
                check=False,
                env={**os.environ, **_installer_env(root)},
            )
        self.assertIn(
            f"for {BOT_PATH}",
            result.stdout,
            "the unit does not say which workspace it owns -- two units on "
            "one host have to be told apart by the operator",
        )


class TestTheDeployInstallsTheBootOwner(unittest.TestCase):
    """A deployment without a boot owner is a deployment waiting for the
    next reboot. The deploy path has to install it."""

    def test_the_deploy_installs_the_unit(self) -> None:
        text = RECREATE.read_text(encoding="utf-8")
        self.assertIn(
            "tools/install-workspace-unit.sh",
            text,
            "the deploy does not install the unit that owns the ceiling at "
            "boot -- the deploy mounts the ceiling and then the host "
            "reboots, and the ceiling is gone",
        )

    def test_the_deploy_installs_it_before_it_starts_the_containers(self) -> None:
        text = RECREATE.read_text(encoding="utf-8")
        mounted = text.find("setup-workspace.sh")
        installed = text.find("install-workspace-unit.sh")
        started = text.find("up -d")
        self.assertNotEqual(installed, -1, "the deploy installs no unit at all")
        self.assertLess(
            mounted,
            installed,
            "the deploy installs the unit before it makes the ceiling -- "
            "the unit mounts the ceiling, and a unit that runs first "
            "mounts nothing",
        )
        self.assertLess(
            installed,
            started,
            "the deploy starts the containers before the unit is "
            "installed -- the agent's refusal names the unit, and the "
            "agent has to know its name when the container comes up",
        )

    def test_the_deploy_refuses_to_deploy_without_a_boot_owner(self) -> None:
        text = RECREATE.read_text(encoding="utf-8")
        self.assertIn(
            "AGENT_ENV_FILE",
            text,
            "the deploy does not know the deployment's environment file -- "
            "the unit is installed from it",
        )
        self.assertIn(
            "exit 5",
            text,
            "the deploy does not refuse to go on without a boot owner -- a "
            "deployment that skips it is a deployment that loses its "
            "ceiling at the next reboot",
        )
        self.assertIn(
            'elif [ "${AGENT_SKIP_WORKSPACE_UNIT:-0}" = "1" ]; then',
            text,
            "the deploy has no explicit opt-out -- a runner without systemd has to say so out loud",
        )


class TestTheRefusalNamesTheDeploymentOwnUnit(unittest.TestCase):
    """The operator reads the refusal while the container crash-loops."""

    def test_the_refusal_names_the_unit_the_deployment_declares(self) -> None:
        text = API.read_text(encoding="utf-8")
        self.assertIn(
            "AGENT_WORKSPACE_UNIT",
            text,
            "the agent does not read the unit's name -- the refusal has to "
            "name the unit that makes the ceiling, and the name depends on "
            "the deployment",
        )
        self.assertIn(
            'f"mounted by {workspace_unit_name()}',
            text,
            "the refusal does not use the unit's name -- a refusal that "
            "names a unit that is not installed is a refusal that sends "
            "the operator to the wrong file",
        )

    def test_the_refusal_names_the_installer_when_the_unit_is_unknown(self) -> None:
        text = API.read_text(encoding="utf-8")
        self.assertIn(
            "(tools/install-workspace-unit.sh installs it)",
            text,
            "the refusal names no unit and no way to install one -- a "
            "refusal that says only what is wrong leaves the operator "
            "without the next step",
        )

    def test_the_compose_hands_the_name_to_the_agent(self) -> None:
        for path in (COMPOSE, PRODUCTION):
            text = path.read_text(encoding="utf-8")
            self.assertIn(
                "AGENT_WORKSPACE_UNIT=${AGENT_WORKSPACE_UNIT:-}",
                text,
                f"{path.name} does not hand the unit's name to the agent -- "
                "the refusal cannot name a unit the agent never heard of",
            )


class TestTheDocumentsNameTheCase(unittest.TestCase):
    """The measured case, in the documents, where the operator reads it."""

    def test_the_configuration_reference_names_the_installer(self) -> None:
        self.assertIn(
            "tools/install-workspace-unit.sh",
            _flat(CONFIGURATION),
            "the configuration reference does not name the installer -- the "
            "unit has to be installable by one command, and that command "
            "has to be written down",
        )

    def test_the_security_model_names_the_measured_case(self) -> None:
        flat = _flat(SECURITY)
        self.assertIn(
            "2026-12-05",
            flat,
            "the security model does not name the day the ceiling was lost "
            "again -- the second occurrence is the one that shows the "
            "repair was not a repair",
        )
        self.assertIn(
            "263",
            flat,
            "the security model does not name the cost -- 263 container "
            "restarts is what a missing boot owner costs",
        )
