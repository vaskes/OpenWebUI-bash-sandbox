#!/usr/bin/env bash
# Install the unit that owns the workspace's ceiling at boot.
#
# WHY THIS SCRIPT EXISTS
#
# Measured on the production host, 2026-12-05: the host rebooted at
# 20:11 MSK, the daemon started the containers at 20:12, and the bot's
# sandbox agent crash-looped 263 times. The workspace's filesystem was
# not mounted, so the named volume bound a plain directory on the host's
# 1.8 TB partition and the agent refused to serve -- the v2.21.0 guard
# doing its job, against a stack that had been brought up wrong.
#
# The cause was in this repository's own procedure. The unit was
# installed BY HAND, under ONE name, for TWO deployments that share one
# host: the second installation overwrote the first, and the bot's
# workspace was left with no unit at all. The unit that existed on the
# host at that moment belonged to the other deployment.
#
# So this script makes three things facts:
#
#   * the unit's NAME comes from the workspace's path -- two deployments
#     on one host get two units, and the second one cannot take the
#     first one's unit away;
#   * the unit is installed FROM THE REPOSITORY -- the copy that was
#     reviewed, not one that was typed on the host;
#   * the deploy installs it (tools/recreate.sh calls this script), so a
#     deployment cannot exist without a boot owner for its ceiling.
#
#   usage: tools/install-workspace-unit.sh [--dry-run] <repo> <env-file> <workspace-path>
#
# --dry-run prints the unit's name and the unit that would be installed
# and touches nothing. The unit directory is AGENT_UNIT_DIR (default
# /etc/systemd/system) so that a test can install into a temporary one.
set -euo pipefail
cd "$(dirname "$0")/.."

DRY_RUN=0
if [ "${1:-}" = "--dry-run" ]; then
    DRY_RUN=1
    shift
fi

REPO="${1:?usage: install-workspace-unit.sh [--dry-run] <repo> <env-file> <workspace-path>}"
ENV_FILE="${2:?usage: install-workspace-unit.sh [--dry-run] <repo> <env-file> <workspace-path>}"
WORKSPACE_PATH="${3:?usage: install-workspace-unit.sh [--dry-run] <repo> <env-file> <workspace-path>}"

TEMPLATE="tools/owbs-workspace.service"
UNIT_DIR="${AGENT_UNIT_DIR:-/etc/systemd/system}"

# The unit's name comes from the workspace's path.
#
# One host can carry more than one deployment -- the bot's sandbox and
# the OpenWebUI stack live side by side on the production host -- and
# each of them needs its own unit, because each of them has its own
# workspace. A single name for both is how one deployment ended up
# without a boot owner on 2026-12-05.
unit_name_for() {
    local path="${1%/}" base slug
    base="${path%/sandbox-workspace}"
    base="${base##*/}"
    slug="$(printf '%s' "$base" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9' '-' | tr -s '-' | sed 's/^-//; s/-$//')"
    [ -n "$slug" ] || slug="workspace"
    printf 'owbs-workspace-%s.service\n' "$slug"
}

UNIT_NAME="$(unit_name_for "$WORKSPACE_PATH")"
UNIT_FILE="${UNIT_DIR}/${UNIT_NAME}"

# The environment file has to point at the same workspace.
#
# The unit reads the path from the environment file, so an environment
# file that names a different path would mount a different workspace
# than the one this unit claims to own. That is the same class of
# quiet failure: the unit is installed, it runs, and it mounts the
# wrong thing.
if [ -f "$ENV_FILE" ]; then
    env_path="$(sed -n 's/^AGENT_WORKSPACE_PATH=//p' "$ENV_FILE" | head -1 | sed 's/^["'"'"']//; s/["'"'"']$//')"
    if [ -n "$env_path" ] && [ "$env_path" != "$WORKSPACE_PATH" ]; then
        echo "install-workspace-unit: ${ENV_FILE} names AGENT_WORKSPACE_PATH=${env_path}," >&2
        echo "  but this deployment's workspace is ${WORKSPACE_PATH}. The unit would" >&2
        echo "  mount one workspace and claim another. Fix the environment file." >&2
        exit 3
    fi
fi

# A unit that belongs to another workspace is not ours to overwrite.
#
# The unit's name is derived from the path, so this can only happen
# when the path changed: the old unit still owns the old workspace, and
# it still has to keep working for whoever uses it.
if [ -f "$UNIT_FILE" ]; then
    existing_path="$(sed -n 's/^RequiresMountsFor=//p' "$UNIT_FILE" | head -1 | awk '{print $1}')"
    if [ -n "$existing_path" ] && [ "$existing_path" != "$WORKSPACE_PATH" ]; then
        echo "install-workspace-unit: ${UNIT_NAME} already owns ${existing_path}," >&2
        echo "  and this deployment wants ${WORKSPACE_PATH}. Two deployments on one" >&2
        echo "  host need two units, and the first one's unit is not ours to" >&2
        echo "  replace. Refusing." >&2
        exit 3
    fi
fi

render_unit() {
    sed -e "s|__ENV_FILE__|${ENV_FILE}|g" \
        -e "s|__REPO__|${REPO}|g" \
        -e "s|__WORKSPACE_PATH__|${WORKSPACE_PATH}|g" \
        "$TEMPLATE"
}

if [ "$DRY_RUN" -eq 1 ]; then
    echo "unit: ${UNIT_NAME}"
    echo "path: ${UNIT_DIR}/${UNIT_NAME}"
    render_unit
    exit 0
fi

mkdir -p "$UNIT_DIR"
tmp="$(mktemp)"
render_unit > "$tmp"
install -m 0644 "$tmp" "$UNIT_FILE"
rm -f "$tmp"

systemctl daemon-reload
systemctl enable "$UNIT_NAME"
systemctl restart "$UNIT_NAME"

# The ceiling has to be a fact now, not a promise.
#
# The agent checks this too, but it checks it from inside the container
# and refuses to serve -- which costs a crash loop. Here the check
# happens before the stack is brought up, so a deployment that cannot
# have a ceiling says so while somebody is still reading.
mount_source="$(findmnt -n -o SOURCE --mountpoint "$WORKSPACE_PATH" 2>/dev/null | head -1)"
if [ -z "$mount_source" ]; then
    echo "install-workspace-unit: ${WORKSPACE_PATH} is not a mount point -- the" >&2
    echo "  ceiling is a promise, not a fact. The unit ran, and the workspace's" >&2
    echo "  filesystem is not on it." >&2
    exit 4
fi

# The agent's refusal has to name the unit that makes the ceiling, and
# the unit's name depends on the deployment. The installer is the only
# thing that knows it, so it writes it where the deployment reads it.
if [ -f "$ENV_FILE" ]; then
    tmp="$(mktemp)"
    if grep -q '^AGENT_WORKSPACE_UNIT=' "$ENV_FILE"; then
        sed "s|^AGENT_WORKSPACE_UNIT=.*|AGENT_WORKSPACE_UNIT=${UNIT_NAME}|" "$ENV_FILE" > "$tmp"
    else
        cat "$ENV_FILE" > "$tmp"
        printf '\n# The unit that mounts this deployment workspace at boot.\n# Written by tools/install-workspace-unit.sh.\nAGENT_WORKSPACE_UNIT=%s\n' "$UNIT_NAME" >> "$tmp"
    fi
    cat "$tmp" > "$ENV_FILE"
    rm -f "$tmp"
fi

echo "install-workspace-unit: ${UNIT_NAME} installed and enabled."
echo "install-workspace-unit: ${WORKSPACE_PATH} is on ${mount_source}."
echo "install-workspace-unit: the unit runs BEFORE docker.service -- that order is the ceiling."
