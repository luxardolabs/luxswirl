#!/usr/bin/env bash
# Installs LuxSwirl the way a new user does, and fails when the README is wrong.
#
# It clones this commit into an empty directory and runs the README's own "Quick start"
# commands, read from the README itself, so a step that is missing, out of order or renamed
# fails here. drive.py then does what the README tells the user to do in the browser: create
# the admin, make a registration key, approve the agent, create a check. The test passes when
# that check has a successful result.
#
# The stack is the test's own: its containers, volumes, network and port are named for this
# run, and all of them are removed at the end.
#
#   SERVER_IMAGE / AGENT_IMAGE / TAG   the images to install (default: the published release)
#   KEEP=1                             leave the stack and the clone in place, to look at
set -euo pipefail

repo=$(git rev-parse --show-toplevel)
run="it$$"
work=$(mktemp -d "${TMPDIR:-/tmp}/luxswirl-install.XXXXXX")
domain=

# Everything the stack names, made this run's own. A user sets none of these.
export COMPOSE_PROJECT_NAME="luxswirl-install-$run" STACK_SUFFIX="_$run" VOLUME_PREFIX="${run}_"
port=$(python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
export HTTP_PORT="127.0.0.1:$port"
# A shell that sets ENV (some do, for sh's startup file) would name another env file.
unset ENV

cleanup() {
  status=$?
  trap - EXIT
  if [ "$status" != 0 ] && [ -d "$work/luxswirl" ]; then
    echo "--- the stack at the failure"
    docker ps -a --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" --format '{{.Names}}  {{.Status}}' || :
    for c in luxswirl_server luxswirl_agent luxswirl_nginx; do
      echo "--- $c"
      docker logs --tail 25 "$c$STACK_SUFFIX" 2>&1 | cut -c1-400 || :
    done
  fi
  if [ -n "${KEEP:-}" ]; then
    echo "kept: $work (project $COMPOSE_PROJECT_NAME)"
    exit "$status"
  fi
  # By this run's own names, so a failed or half-made stack goes too.
  ids=$(docker ps -aq --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME")
  # shellcheck disable=SC2086  # a list of ids
  [ -z "$ids" ] || docker rm -f $ids >/dev/null
  for v in "luxswirl_${VOLUME_PREFIX}db_data" "luxswirl_${VOLUME_PREFIX}agent_reports"; do
    docker volume rm "$v" >/dev/null 2>&1 || :
  done
  for n in $(docker network ls -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"); do
    docker network rm "$n" >/dev/null || :
  done
  # The agent's data belongs to the container's user, so a container removes it.
  docker run --rm --user 0 --entrypoint rm -v "$work:/work" "$server_image" -rf /work/luxswirl >/dev/null 2>&1 || :
  rm -rf "$work" || :
  exit "$status"
}
server_image="${SERVER_IMAGE:-ghcr.io/luxardolabs/luxswirl-backend}:${TAG:-$(cat "$repo/VERSION")}"
trap cleanup EXIT

# The README's clone URL answers with this commit.
export GIT_CONFIG_COUNT=2
export GIT_CONFIG_KEY_0="url.$work/origin.git.insteadOf" GIT_CONFIG_VALUE_0="https://github.com/luxardolabs/luxswirl.git"
export GIT_CONFIG_KEY_1="safe.directory" GIT_CONFIG_VALUE_1="*"
git clone -q --bare "$repo" "$work/origin.git"
git -C "$work/origin.git" update-ref refs/heads/install-test "$(git -C "$repo" rev-parse HEAD)"
git -C "$work/origin.git" symbolic-ref HEAD refs/heads/install-test

# The nth ```bash block of the README's Quick start.
block() {
  awk -v want="$1" '
    /^## / { on = ($0 == "## Quick start") }
    on && /^```bash$/ { n++; take = (n == want); next }
    on && /^```$/ { take = 0 }
    take { print }' "$repo/README.md"
}

drive() {
  docker run --rm -i --network host --entrypoint python \
    -e BASE="https://$domain:$port" "$server_image" -I - "$@" < "$repo/tests/install/drive.py"
}

run_block() {
  printf '%s\n' "$1" | sed 's/^/  README> /'
  # One shell, stopping at the first command that fails, as a user would.
  ( cd "$2" && bash -euo pipefail -c "$1" </dev/null )
}

first=$(block 1)
second=$(block 2)
[ -n "$first" ] && [ -n "$second" ] || { echo "FAIL  the README's Quick start has no two bash blocks"; exit 1; }

echo "== 1. start the server"
run_block "$first" "$work" 2>&1 | tee "$work/first.log"
domain=$(sed -nE 's#.*https://([A-Za-z0-9.-]+)(:[0-9]+)?.*#\1#p' "$work/first.log" | tail -1)
token=$(sed -nE 's/.*[Tt]oken[: ]+([A-Za-z0-9_-]{16,}).*/\1/p' "$work/first.log" | tail -1)
[ -n "$domain" ] && [ -n "$token" ] || { echo "FAIL  the quick start printed no address and setup token"; exit 1; }

echo "== 2. create the admin and a registration key, as the README says"
key=$(drive admin "$token")

echo "== 3. start the agent"
[ "$second" != "${second//<paste-your-key-here>/}" ] || { echo "FAIL  the README's agent step takes no key"; exit 1; }
run_block "${second//<paste-your-key-here>/$key}" "$work/luxswirl" | sed "s/$key/<key>/g"

echo "== 4. approve it, create a check and wait for its result"
drive check

if [ -x "$work/luxswirl/backup.sh" ]; then
  echo "== 5. back up, restore, and find the check still there"
  ( cd "$work/luxswirl" && ./backup.sh "$work/backups" && ./backup.sh restore "$work"/backups/luxswirl-* )
  drive survives
fi

echo "== 6. run setup again, as an upgrade does"
before=$(cksum < "$work/luxswirl/.env")
( cd "$work/luxswirl" && ./setup.sh >/dev/null )
[ "$before" = "$(cksum < "$work/luxswirl/.env")" ] || { echo "FAIL  a second run changed .env"; exit 1; }
drive survives

echo "PASS  the README installs LuxSwirl, and its first check reports"
