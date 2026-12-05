#!/usr/bin/env bash
# Mutation check for the v2.33.0 tripwires -- the ceiling's boot owner.
#
# A check that cannot be made red is a decoration. Each mutation below
# breaks one property of the deployment on purpose; the named test must
# go red. If it stays green, the test is decoration and the property is
# unpinned.
#
# This wave is the second occurrence of the same defect.
#
# Measured on the production host, 2026-12-05: the host rebooted at
# 20:11 MSK, the daemon started the containers at 20:12, and the bot's
# sandbox agent crash-looped 263 times. The ceiling was not mounted,
# because the unit that mounts it had been installed by hand under ONE
# name for TWO deployments that share the host: the second installation
# overwrote the first, and the bot's workspace was left with no unit at
# all.
#
# The repair of v2.32.0 fixed the ORDER of the mount and not the
# OWNERSHIP of it. A repair that lives outside the deploy path is a
# repair the next deployment undoes, and the next deployment is always
# a reboot sooner or later.
#
# So the properties pinned here are:
#
#   * the unit's name comes from the workspace's path, so two
#     deployments on one host have two units;
#   * the installer refuses to take a unit that belongs to another
#     workspace, and refuses an environment file that names another
#     one;
#   * the installer enables and starts the unit and checks that the
#     workspace really is a mount point;
#   * the deploy installs the unit and refuses to go on without one;
#   * the agent's refusal names the unit that makes the ceiling.
set -u
cd "$(dirname "$0")/.."

. "$(dirname "$0")/mutation-lib.sh"
mutation_require_python

RULE="tests/test_boot_order_v2330.py"

# The tripwire has to be green before anything is broken: a mutation
# script that runs against a red tree measures nothing.
mutation_require_green "$RULE"

echo "== the unit's name does not come from the workspace's path =="
mutate tools/install-workspace-unit.sh \
  '    slug="$(printf '"'"'%s'"'"' "$base" | tr '"'"'[:upper:]'"'"' '"'"'[:lower:]'"'"' | tr -c '"'"'a-z0-9'"'"' '"'"'-'"'"' | tr -s '"'"'-'"'"' | sed '"'"'s/^-//; s/-$//'"'"')"' \
  '    slug="workspace"' \
  "$RULE::TestTheInstallerNamesTheUnitAfterTheWorkspace::test_the_unit_name_comes_from_the_workspace_path" \
  "the unit is named after the workspace"

echo "== every deployment gets the same unit =="
mutate tools/install-workspace-unit.sh \
  'owbs-workspace-%s.service' \
  'owbs-workspace.service' \
  "$RULE::TestTheInstallerNamesTheUnitAfterTheWorkspace::test_two_deployments_on_one_host_get_two_units" \
  "two deployments have two units"

echo "== the installer takes a unit that belongs to another workspace =="
mutate tools/install-workspace-unit.sh \
  '    if [ -n "$existing_path" ] && [ "$existing_path" != "$WORKSPACE_PATH" ]; then' \
  '    if false; then' \
  "$RULE::TestTheInstallerRefusesToTakeAnotherWorkspacesUnit::test_it_refuses_to_overwrite_a_unit_that_owns_another_workspace" \
  "the installer refuses to take another workspace's unit"

echo "== the installer accepts an environment file that names another workspace =="
mutate tools/install-workspace-unit.sh \
  '    if [ -n "$env_path" ] && [ "$env_path" != "$WORKSPACE_PATH" ]; then' \
  '    if false; then' \
  "$RULE::TestTheInstallerRefusesToTakeAnotherWorkspacesUnit::test_it_refuses_an_environment_file_that_names_another_workspace" \
  "the installer refuses another workspace's environment file"

echo "== the unit is not enabled =="
mutate tools/install-workspace-unit.sh \
  'systemctl enable "$UNIT_NAME"' \
  ': "the unit is not enabled"' \
  "$RULE::TestTheInstallerMakesTheCeilingABootOwner::test_it_installs_enables_and_starts_the_unit" \
  "the unit is enabled"

echo "== systemd is not told about the new unit =="
mutate tools/install-workspace-unit.sh \
  'systemctl daemon-reload' \
  ': "systemd was not told"' \
  "$RULE::TestTheInstallerMakesTheCeilingABootOwner::test_it_installs_enables_and_starts_the_unit" \
  "systemd is told about the unit"

echo "== the unit is not started =="
mutate tools/install-workspace-unit.sh \
  'systemctl restart "$UNIT_NAME"' \
  ': "the unit was not started"' \
  "$RULE::TestTheInstallerMakesTheCeilingABootOwner::test_it_installs_enables_and_starts_the_unit" \
  "the unit is started"

echo "== the workspace is not checked for being a mount point =="
mutate tools/install-workspace-unit.sh \
  'if [ -z "$mount_source" ]; then' \
  'if false; then' \
  "$RULE::TestTheInstallerMakesTheCeilingABootOwner::test_it_verifies_that_the_workspace_is_a_mount_point" \
  "the installer checks the mount"

echo "== the unit's name is not written into the environment file =="
mutate tools/install-workspace-unit.sh \
  '        sed "s|^AGENT_WORKSPACE_UNIT=.*|AGENT_WORKSPACE_UNIT=${UNIT_NAME}|" "$ENV_FILE" > "$tmp"' \
  '        sed "s|^AGENT_WORKSPACE_UNIT=.*|AGENT_WORKSPACE_UNIT=|" "$ENV_FILE" > "$tmp"' \
  "$RULE::TestTheInstallerMakesTheCeilingABootOwner::test_it_replaces_a_stale_unit_name_in_the_environment_file" \
  "the agent is told the unit's name"

echo "== the unit does not say which workspace it owns =="
mutate tools/owbs-workspace.service \
  'Description=The sandbox workspace'"'"'s filesystem (the ceiling the agent is promised) for __WORKSPACE_PATH__' \
  'Description=The sandbox workspace'"'"'s filesystem (the ceiling the agent is promised)' \
  "$RULE::TestTheInstallerMakesTheCeilingABootOwner::test_the_installed_unit_says_which_workspace_it_owns" \
  "the unit names its workspace"

echo "== the deploy installs no unit =="
mutate tools/recreate.sh \
  '    sudo bash tools/install-workspace-unit.sh "$PWD" "$AGENT_ENV_FILE" "$WORKSPACE_PATH"' \
  '    : "the ceiling gets no boot owner"' \
  "$RULE::TestTheDeployInstallsTheBootOwner::test_the_deploy_installs_the_unit" \
  "the deploy installs the unit"

echo "== the deploy goes on without a boot owner =="
mutate tools/recreate.sh \
  '    exit 5' \
  '    exit 0' \
  "$RULE::TestTheDeployInstallsTheBootOwner::test_the_deploy_refuses_to_deploy_without_a_boot_owner" \
  "the deploy refuses to go on without a boot owner"

echo "== the opt-out is not explicit =="
mutate tools/recreate.sh \
  'elif [ "${AGENT_SKIP_WORKSPACE_UNIT:-0}" = "1" ]; then' \
  'elif true; then' \
  "$RULE::TestTheDeployInstallsTheBootOwner::test_the_deploy_refuses_to_deploy_without_a_boot_owner" \
  "the opt-out is explicit"

echo "== the refusal does not use the unit's name =="
mutate agent_api.py \
  '            f"mounted by {workspace_unit_name()}, and that unit has to run BEFORE "' \
  '            "mounted by a unit nobody named, and that unit has to run BEFORE "' \
  "$RULE::TestTheRefusalNamesTheDeploymentOwnUnit::test_the_refusal_names_the_unit_the_deployment_declares" \
  "the refusal names the unit"

echo "== the refusal names no way to install one =="
mutate agent_api.py \
  '        "(tools/install-workspace-unit.sh installs it)"' \
  '        "(ask the operator)"' \
  "$RULE::TestTheRefusalNamesTheDeploymentOwnUnit::test_the_refusal_names_the_installer_when_the_unit_is_unknown" \
  "the refusal names the installer"

echo "== the compose does not hand the name over =="
mutate docker-compose.yml \
  '      - AGENT_WORKSPACE_UNIT=${AGENT_WORKSPACE_UNIT:-}' \
  '      - AGENT_WORKSPACE_UNIT_OFF=${AGENT_WORKSPACE_UNIT:-}' \
  "$RULE::TestTheRefusalNamesTheDeploymentOwnUnit::test_the_compose_hands_the_name_to_the_agent" \
  "the compose hands the name over"

echo "== the configuration reference does not name the installer =="
mutate_all docs/CONFIGURATION.md \
  'tools/install-workspace-unit.sh' \
  'the unit, by hand' \
  "$RULE::TestTheDocumentsNameTheCase::test_the_configuration_reference_names_the_installer" \
  "the configuration reference names the installer"

echo "== the security model does not name the measured case =="
mutate docs/SECURITY.md \
  '2026-12-05' \
  '2026-12-06' \
  "$RULE::TestTheDocumentsNameTheCase::test_the_security_model_names_the_measured_case" \
  "the security model names the measured case"

echo "== the security model does not name the cost =="
mutate docs/SECURITY.md \
  '263' \
  'many' \
  "$RULE::TestTheDocumentsNameTheCase::test_the_security_model_names_the_measured_case" \
  "the security model names the cost"

echo
echo "mutations caught: $PASS, escaped: $FAIL"
[ "$FAIL" -eq 0 ]
