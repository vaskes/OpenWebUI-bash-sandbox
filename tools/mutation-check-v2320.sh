#!/usr/bin/env bash
# Mutation check for the v2.32.0 tripwires -- the boot order.
#
# A check that cannot be made red is a decoration. Each mutation below
# breaks one property of the deployment on purpose; the named test must
# go red. If it stays green, the test is decoration and the property is
# unpinned.
#
# This wave reverses one decision of v2.31.0, on the operator's ruling:
#
#   * the workspace's filesystem is mounted BEFORE the docker daemon
#     starts the containers, and the unit that says so is in the
#     repository instead of being made by hand on each host.
#
# The decision it reverses was written down in the configuration
# reference: "The mount belongs to the stack, not to the host's boot."
# On a host where the daemon starts at boot, that sentence is the
# crash loop of 2026-12-03 -- 443 restarts, exit 2, and an agent that
# saw 1.76 TiB where 4 GiB were promised.
#
# The second half of the wave is the script that makes the filesystem.
# It has to recognise a workspace that is already mounted -- including a
# mount point that carries more than one mount line -- and it has to
# leave it alone. The version that did not emptied the mounted
# workspace on the same day, for the same reason.
set -u
cd "$(dirname "$0")/.."

. "$(dirname "$0")/mutation-lib.sh"
mutation_require_python

RULE="tests/test_boot_order_v2320.py"

echo "== the unit waits for the daemon instead of going before it =="
mutate tools/owbs-workspace.service \
  '
Before=docker.service' \
  '
After=docker.service' \
  "$RULE::TestTheUnitOrdersTheWorkspaceBeforeTheDaemon::test_the_unit_orders_the_workspace_before_the_daemon" \
  "the unit goes before the daemon"

echo "== the unit is not part of the daemon's life =="
mutate tools/owbs-workspace.service \
  '
PartOf=docker.service' \
  '
PartOf=multi-user.target' \
  "$RULE::TestTheUnitOrdersTheWorkspaceBeforeTheDaemon::test_the_unit_belongs_to_the_daemon_s_life" \
  "the unit is part of the daemon's life"

echo "== the unit does not wait for the mount point =="
mutate tools/owbs-workspace.service \
  '
RequiresMountsFor=__WORKSPACE_PATH__' \
  '
RequiresMountsFor=workspace' \
  "$RULE::TestTheUnitOrdersTheWorkspaceBeforeTheDaemon::test_the_unit_waits_for_the_mount_point" \
  "the unit waits for the mount point"

echo "== the unit runs forever instead of once =="
mutate tools/owbs-workspace.service \
  '
Type=oneshot' \
  '
Type=simple' \
  "$RULE::TestTheUnitOrdersTheWorkspaceBeforeTheDaemon::test_the_unit_makes_the_filesystem_once_and_stays" \
  "the unit makes the filesystem once"

echo "== the unit does not stay after exit =="
mutate tools/owbs-workspace.service \
  '
RemainAfterExit=yes' \
  '
RemainAfterExit=no' \
  "$RULE::TestTheUnitOrdersTheWorkspaceBeforeTheDaemon::test_the_unit_makes_the_filesystem_once_and_stays" \
  "the unit stays after exit"

echo "== the unit makes nothing =="
mutate tools/owbs-workspace.service \
  'exec bash __REPO__/tools/setup-workspace.sh' \
  'exec /bin/true' \
  "$RULE::TestTheUnitOrdersTheWorkspaceBeforeTheDaemon::test_the_unit_makes_the_workspace" \
  "the unit makes the workspace"

echo "== the mount table is compared as a whole =="
# The old defect, byte for byte: the capture of the mount table holds
# one line per mount, and the workspace's path can carry more than one
# of them. Two lines are not equal to the path, so the workspace was
# "not mounted" -- and a script that thinks the workspace is not
# mounted empties the directory before it mounts.
mutate tools/setup-workspace.sh \
  '    while IFS= read -r target; do
        if [ "$target" = "$MOUNTPOINT_CANON" ]; then
            last=$index
        fi
        index=$((index + 1))
    done < <(findmnt -no TARGET --target "$MOUNTPOINT" 2>/dev/null || true)' \
  '    target="$(findmnt -no TARGET --target "$MOUNTPOINT" 2>/dev/null || true)"
    if [ "$target" = "$MOUNTPOINT_CANON" ]; then
        last=0
    fi' \
  "$RULE::TestTheScriptRecognisesAMountedWorkspace::test_a_mounted_workspace_is_not_emptied" \
  "the mount table is compared as a whole"

echo "== only the first mount is read =="
mutate tools/setup-workspace.sh \
  '    done < <(findmnt -no TARGET --target "$MOUNTPOINT" 2>/dev/null || true)' \
  '    done < <(findmnt -no TARGET --target "$MOUNTPOINT" 2>/dev/null | head -1)' \
  "$RULE::TestTheScriptRecognisesAMountedWorkspace::test_the_topmost_mount_is_the_one_that_counts" \
  "the topmost mount is the one that counts"

echo "== the configuration reference forgets the order =="
mutate_all docs/CONFIGURATION.md \
  'Before=docker.service' \
  'Before=the daemon' \
  "$RULE::TestTheDocumentsNameTheOrder::test_the_configuration_reference_names_the_order" \
  "the configuration reference names the order"

echo "== the configuration reference keeps the old claim =="
mutate docs/CONFIGURATION.md \
  '**The mount has to exist before Docker starts the containers.**' \
  '**The mount belongs to the stack, not to the host'"'"'s boot.**' \
  "$RULE::TestTheDocumentsNameTheOrder::test_the_old_claim_is_gone" \
  "the old claim is gone"

echo "== the security model forgets the order =="
mutate_all docs/SECURITY.md \
  'Before=docker.service' \
  'Before=the daemon' \
  "$RULE::TestTheDocumentsNameTheOrder::test_the_security_model_names_the_order" \
  "the security model names the order"

echo "== the security model forgets the measured case =="
mutate docs/SECURITY.md \
  '1933268516864 bytes' \
  'a lot of bytes' \
  "$RULE::TestTheDocumentsNameTheOrder::test_the_security_model_names_the_measured_case" \
  "the security model names the measured case"

echo "== the refusal does not name the unit =="
mutate_all agent_api.py \
  'owbs-workspace.service' \
  'the workspace unit' \
  "$RULE::TestTheRefusalNamesTheFix::test_the_refusal_names_the_unit" \
  "the refusal names the unit"

echo "== the refusal states the old rule again =="
mutate agent_api.py \
  "mounted by owbs-workspace.service, and that unit has to run BEFORE " \
  "the mount belongs to the stack and is made when the stack starts, and " \
  "$RULE::TestTheRefusalNamesTheFix::test_the_refusal_does_not_state_the_old_rule" \
  "the refusal does not state the old rule"

echo "== the deploy starts the stack before the ceiling =="
mutate tools/recreate.sh \
  '# 2. Make the ceiling. The script is idempotent: a mount that survived
#    is checked and re-asserted, a mount that went away is made again.
sudo bash tools/setup-workspace.sh "$WORKSPACE_PATH" "$WORKSPACE_SIZE"' \
  '# 2. The ceiling is made by the unit, after the stack is up.' \
  "$RULE::TestTheDeployOrderIsWrittenDown::test_the_deploy_removes_the_containers_before_it_mounts" \
  "the deploy mounts before it starts"

echo
echo "mutations caught: $PASS, escaped: $FAIL"
[ "$FAIL" -eq 0 ]