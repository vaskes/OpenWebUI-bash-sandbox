#!/usr/bin/env bash
# Mutation check for the v2.21.0 tripwires — the mount of the
# workspace belongs to the stack, and no commit may credit a model.
#
# A check that cannot be made red is a decoration. Each mutation below
# breaks one property on purpose; the named test must go red. If it
# stays green, the test is decoration and the property is unpinned.
#
# The properties this wave pins:
#
#   * nothing in the repository puts the workspace into the host's boot
#     table, and the tool that used to do it is gone;
#   * the ceiling travels into the container, and the agent compares the
#     size of the filesystem it is looking at with the ceiling that was
#     promised -- and refuses to serve when they disagree;
#   * no commit message credits a model with a co-author trailer.
set -u
cd "$(dirname "$0")/.."

. "$(dirname "$0")/mutation-lib.sh"
mutation_require_python


# The tree has to be green before anything is broken: a mutation sweep
# against a red tree reports catches for a tree nobody broke.
mutation_require_green "tests/test_workspace_ceiling_v2210.py"
mutation_require_green "tests/test_ci_history_depth.py"

echo "== the tool that wrote into the host's boot table is back =="
mutate 'tests/test_workspace_ceiling_v2210.py' \
  '        self.assertFalse(' \
  '        self.skipTest("the boot tool is back: " ' \
  "tests/test_workspace_ceiling_v2210.py::TheMountIsNotInTheBootsTable::test_there_is_no_tool_that_writes_into_the_boots_table" \
  "the tool that writes into the host's boot table is back"

echo "== the Makefile installs a boot entry again =="
mutate Makefile \
  '	sudo bash tools/setup-workspace.sh "$(WORKSPACE_PATH)" "$(WORKSPACE_SIZE)"' \
  '	sudo bash tools/setup-workspace.sh "$(WORKSPACE_PATH)" "$(WORKSPACE_SIZE)"
	sudo bash tools/install-workspace-mount.sh "$(WORKSPACE_PATH)"' \
  "tests/test_workspace_ceiling_v2210.py::TheMountIsNotInTheBootsTable::test_the_makefile_does_not_install_a_boot_entry" \
  "the workspace target installs a boot entry again"

echo "== the ceiling does not travel into the container =="
mutate docker-compose.production.yml \
  '      - AGENT_WORKSPACE_SIZE=${AGENT_WORKSPACE_SIZE:-}' \
  '      - AGENT_WORKSPACE_SIZE_UNUSED=${AGENT_WORKSPACE_SIZE:-}' \
  "tests/test_workspace_ceiling_v2210.py::TheMountIsNotInTheBootsTable::test_the_ceiling_travels_into_the_container" \
  "the container is not told what the ceiling is"

echo "== the agent stops reading the size of the filesystem =="
mutate agent_api.py \
  '        st = os.statvfs(WORKSPACE)' \
  '        st = os.statvfs("/nonexistent-workspace-size-probe")' \
  "tests/test_workspace_ceiling_v2210.py::TheAgentRefusesAWorkspaceWithoutACeiling::test_a_workspace_that_is_not_the_declared_size_is_refused" \
  "the agent does not read the size of the filesystem it is looking at"

echo "== the agent stops noticing a workspace without a ceiling =="
mutate agent_api.py \
  '    if abs(have - want) > want * CEILING_TOLERANCE:' \
  '    if False:' \
  "tests/test_workspace_ceiling_v2210.py::TheAgentRefusesAWorkspaceWithoutACeiling::test_a_workspace_that_is_not_the_declared_size_is_refused" \
  "a plain directory passes as the workspace"

echo "== the refusal does not stop the agent =="
mutate agent_api.py \
  '        raise SystemExit(2)' \
  '        return' \
  "tests/test_workspace_ceiling_v2210.py::TheAgentRefusesAWorkspaceWithoutACeiling::test_the_refusal_stops_the_agent" \
  "the agent keeps serving against a workspace without a ceiling"

# The two mutations below break the DETECTOR, and the control catches
# them. The property test itself ("no commit in this history credits a
# model") is a statement about the history, and a history that is clean
# stays clean however the detector is broken -- so the control is the
# only thing that can see a broken detector. That is what it is for.
echo "== the detector cannot see a trailer any more =="
mutate 'tests/test_no_model_coauthor_trailers.py' \
  '    "noreply@anthropic.com": ("claude", 81847),' \
  '    "noreply@example.invalid": ("nobody", 0),' \
  "tests/test_no_model_coauthor_trailers.py::TheDetectorCanSeeWhatItWasWrittenFor::test_the_detector_can_see_a_trailer" \
  "the detector cannot see the thing it was written for"

echo "== a trailer in the last paragraph is not a trailer any more =="
mutate 'tests/test_no_model_coauthor_trailers.py' \
  '    return blocks[-1].split("\n")' \
  '    return blocks[0].split("\n")' \
  "tests/test_no_model_coauthor_trailers.py::TheDetectorCanSeeWhatItWasWrittenFor::test_the_detector_can_see_a_trailer" \
  "the detector reads the first paragraph instead of the last"

# The gate that reads the history has to be able to see it. A depth-1
# pull-request checkout is the MERGE ref: one synthetic commit, and none
# of the branch's own messages -- so the gate was green on a branch that
# credited a model. Measured, not assumed: the same commit is red with
# the full history and green without it.
echo "== the suite runs on a shallow checkout =="
mutate .github/workflows/ci.yml \
  '          # This job runs the suite itself, on four Python versions.
          fetch-depth: 0' \
  '          # This job runs the suite itself, on four Python versions.' \
  "tests/test_ci_history_depth.py::TheGateCanSeeTheHistory::test_the_jobs_that_run_the_suite_fetch_the_whole_history" \
  "the suite runs on a shallow checkout, so the history-reading tripwires are blind"

echo "== the trailer key is matched with its case again =="
mutate 'tests/test_no_model_coauthor_trailers.py' \
  '    return line.lower().startswith(TRAILER_KEY.lower())' \
  '    return line.startswith(TRAILER_KEY)' \
  "tests/test_no_model_coauthor_trailers.py::TheDetectorCanSeeWhatItWasWrittenFor::test_the_detector_sees_a_trailer_in_any_case" \
  "the detector matches the trailer key with its case, so the spelling the documentation and the house style use is invisible"

echo "== the author slot is not read any more =="
mutate 'tests/test_no_model_coauthor_trailers.py' \
  '    return author_email.strip().lower() in FORBIDDEN' \
  '    return False' \
  "tests/test_no_model_coauthor_trailers.py::TheDetectorCanSeeWhatItWasWrittenFor::test_the_detector_sees_a_model_in_the_author_slot" \
  "a commit authored by a model is invisible"

echo "== a dead address gets into the forbidden list =="
mutate 'tests/test_no_model_coauthor_trailers.py' \
  'FORBIDDEN = tuple(RESOLVES_TO_ACCOUNT)' \
  'FORBIDDEN = tuple(RESOLVES_TO_ACCOUNT) + ("mavis@kuduza.ai",)' \
  "tests/test_no_model_coauthor_trailers.py::TheForbiddenListIsMeasured::test_the_forbidden_list_is_exactly_the_measured_one" \
  "the forbidden list holds an address that resolves to no account, so it can only rot"

echo "== the detector reads no history at all =="
mutate 'tests/test_no_model_coauthor_trailers.py' \
  '        self.messages = proc.stdout' \
  '        self.messages = ""' \
  "tests/test_no_model_coauthor_trailers.py::NoCommitCreditsAModel::test_the_history_is_read_at_all" \
  "the detector reads no history and still reports a clean bill of health"
