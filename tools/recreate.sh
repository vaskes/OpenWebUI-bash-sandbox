#!/usr/bin/env bash
# Recreate the stack (or one of its services) without losing the
# workspace's ceiling.
#
# WHY THIS SCRIPT EXISTS
#
# The workspace is a filesystem with a ceiling: an ext4 filesystem in a
# file, mounted on the host, handed to the container as a volume. When
# Docker removes the container, the container's mount namespace goes with
# it -- and so does the host bind that was inside it: the workspace stops
# being a filesystem with a ceiling and becomes a plain directory on the
# host's own partition. Measured on the production stand on 2026-11-03:
# the deploy was ordered "mount the filesystem, then start the stack",
# the agent container was recreated, the filesystem went away with it,
# and the new container came up on the host's disk and refused to start.
#
# `docker compose up --force-recreate` removes the old container and
# starts the new one in ONE command, and the mount cannot be re-made in
# between: the new container starts on a plain directory, and an agent
# that was promised a ceiling refuses to serve rather than write into a
# workspace with none.
#
# The order that works: remove the container, make the mount, start the
# container. This script is that order, in one place, so the Makefile and
# the CI cannot drift apart from it -- or from the rule
# docs/SECURITY.md section 4 already states.
#
#   usage: tools/recreate.sh <compose-file> [service ...]
#
# The workspace's path and size come from the environment
# (AGENT_WORKSPACE_PATH, AGENT_WORKSPACE_SIZE) and are REQUIRED: the
# ceiling belongs to the deployment, and a script that guessed it would
# be one more place where the guess can be wrong.
set -euo pipefail
cd "$(dirname "$0")/.."

COMPOSE_FILE="${1:?usage: recreate.sh <compose-file> [service ...]}"
shift

WORKSPACE_PATH="${AGENT_WORKSPACE_PATH:?AGENT_WORKSPACE_PATH must be set — the ceiling belongs to the deployment, not to this script}"
WORKSPACE_SIZE="${AGENT_WORKSPACE_SIZE:?AGENT_WORKSPACE_SIZE must be set — a workspace without a ceiling is not a workspace}"

# 1. Remove the container(s). The mount goes with them.
if [ "$#" -eq 0 ]; then
    docker compose -f "$COMPOSE_FILE" rm -sf
else
    docker compose -f "$COMPOSE_FILE" rm -sf "$@"
fi

# 2. Make the ceiling. The script is idempotent: a mount that survived
#    is checked and re-asserted, a mount that went away is made again.
sudo bash tools/setup-workspace.sh "$WORKSPACE_PATH" "$WORKSPACE_SIZE"

# 3. Give the ceiling a boot owner.
#
# The unit that mounts the workspace's filesystem BEFORE the daemon
# starts the containers is what makes the ceiling survive a reboot.
# Measured on the production host, 2026-12-05: a host that rebooted
# without one brought the stack up against a plain directory, the agent
# refused to serve, and the container crash-looped 263 times before
# anybody looked.
#
# The installer names the unit after the workspace's path, so two
# deployments on one host have two units and neither takes the other's
# away -- the failure of 2026-12-05 was one name for two deployments.
#
# AGENT_ENV_FILE is the deployment's own environment file: the unit
# reads the workspace's path and size from it, and the installer writes
# the unit's name back into it, because the agent names the unit in its
# refusal.
#
# AGENT_SKIP_WORKSPACE_UNIT=1 is for a runner with no systemd -- the
# CI's containers, which never boot a host and never reboot one.
if [ -n "${AGENT_ENV_FILE:-}" ]; then
    sudo bash tools/install-workspace-unit.sh "$PWD" "$AGENT_ENV_FILE" "$WORKSPACE_PATH"
elif [ "${AGENT_SKIP_WORKSPACE_UNIT:-0}" = "1" ]; then
    echo "recreate.sh: AGENT_SKIP_WORKSPACE_UNIT=1 -- the ceiling gets no boot owner here."
else
    echo "recreate.sh: AGENT_ENV_FILE is not set -- the ceiling gets no boot owner." >&2
    echo "recreate.sh: the next reboot of this host brings the stack up against a" >&2
    echo "recreate.sh: plain directory, and the agent refuses to serve until it is fixed." >&2
    exit 5
fi

# 4. Start on the filesystem that has the ceiling.
if [ "$#" -eq 0 ]; then
    docker compose -f "$COMPOSE_FILE" up -d --build
else
    docker compose -f "$COMPOSE_FILE" up -d --build "$@"
fi
