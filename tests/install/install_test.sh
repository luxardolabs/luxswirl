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
#   install_test.sh            the README's commands, as written
#   install_test.sh proxy      the same, behind a proxy on its own Docker network
#   install_test.sh settings   what the env files resolve to; starts nothing
#
#   SERVER_IMAGE / AGENT_IMAGE / TAG   the images to install (default: the published release)
#   KEEP=1                             leave the stack and the clone in place, to look at
set -euo pipefail

mode=${1:-readme}
repo=$(git rev-parse --show-toplevel)
run="it$$$mode"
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
  cd /
  if [ "$status" != 0 ] && [ -d "$work/luxswirl" ]; then
    echo "--- the stack at the failure"
    docker ps -a --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" --format '{{.Names}}  {{.Status}}' || :
    for c in luxswirl_server luxswirl_agent luxswirl_nginx; do
      echo "--- $c"
      docker logs --tail 8 "$c$STACK_SUFFIX" 2>&1 | cut -c1-600 || :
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
  [ "$mode" != proxy ] || docker network rm "$proxy" >/dev/null 2>&1 || :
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

# drive.py, as the browser (or, behind a proxy, as that proxy at its address).
drive() {
  local where=(--network host -e CONNECT=127.0.0.1 -e BASE="https://$domain:$port")
  [ "$mode" != proxy ] || where=(--network "$proxy" --ip "${DRIVE_FROM:-$subnet.2}" -e CONNECT="$subnet.3" -e AS_PROXY=1 -e BASE="https://$domain:443")
  docker run --rm -i "${where[@]}" --entrypoint python "$server_image" -I - "$@" < "$repo/tests/install/drive.py"
}

run_block() {
  printf '%s\n' "$1" | sed 's/^/  README> /'
  # One shell, stopping at the first command that fails, as a user would.
  ( cd "$2" && bash -euo pipefail -c "$1" </dev/null )
}

if [ "$mode" = settings ]; then
  git clone -q "$work/origin.git" "$work/luxswirl"
  cd "$work/luxswirl"
  resolves() { docker compose "$@" config -q; }
  if resolves 2>/dev/null; then echo "FAIL  compose resolved with no TAG: it would run an unnamed version"; exit 1; fi
  # `make prod-deploy` installs .env.prod on the node as .env, and nothing else.
  printf 'TAG=1\nPOSTGRES_PASSWORD=x\nCOMPOSE_PROFILES=nginx\n' > .env
  resolves || { echo "FAIL  an env file installed as .env does not resolve"; exit 1; }
  # An install set up by hand before setup.sh: .env.prod, naming itself.
  { cat .env; echo ENV=prod; } > .env.prod; rm .env
  resolves --env-file .env.prod --profile nginx || { echo "FAIL  an existing .env.prod install does not resolve"; exit 1; }
  refuses() { if ./setup.sh "$1" >/dev/null 2>&1; then echo "FAIL  setup.sh $2"; exit 1; fi; }
  refuses example.com "ran over an install set up by hand"
  rm .env.prod
  # A database whose password is not here: a new one would lock it.
  docker volume create "luxswirl_${VOLUME_PREFIX}db_data" >/dev/null
  refuses example.com "made new secrets over an existing database"
  [ ! -e .env ] || { echo "FAIL  a refused setup left a .env"; exit 1; }
  docker volume rm "luxswirl_${VOLUME_PREFIX}db_data" >/dev/null
  # shellcheck disable=SC2016  # the text itself, never run
  for bad in https://example.com example.com/x 'a b' '$(id)'; do refuses "$bad" "took $bad for a domain"; done
  stale=$(grep -rnoE 'luxswirl-(agent|backend):[A-Za-z0-9._-]+' README.md docs | grep -v ":$(cat VERSION)\$" || :)
  [ -z "$stale" ] || { echo "FAIL  the docs name an image of another release than VERSION:"; echo "$stale"; exit 1; }
  # Each service the docs start, stop or read the log of is one compose.yml has.
  known=" $(TAG=x POSTGRES_PASSWORD=x TEST_IMAGE=x docker compose --profile '*' config --services 2>/dev/null | tr '\n' ' ')"
  for s in $(grep -rhoE 'docker compose[^`|&;]* (up -d|restart|stop|start|logs|exec|pull)( -[A-Za-z-]+)* [a-z][a-z_]+' README.md docs | awk '{ print $NF }' | sort -u); do
    case "$known" in *" $s "*) ;; *) echo "FAIL  the docs name a compose service $s, and there is none"; exit 1;; esac
  done
  echo "PASS  every documented env file resolves, and setup refuses what it must"
  exit 0
fi

if [ "$mode" = proxy ]; then
  proxy="luxswirl-install-$run"
  # A range Docker found free, kept by naming it, so the addresses can be pinned: the proxy
  # is .2 there and LuxSwirl .3.
  docker network create "$proxy" >/dev/null
  range=$(docker network inspect "$proxy" --format '{{(index .IPAM.Config 0).Subnet}}')
  docker network rm "$proxy" >/dev/null
  docker network create --subnet "$range" "$proxy" >/dev/null
  # Another container on it that answers to the server's own name: were nginx to look the server
  # up by name, this one would be sent people's sessions, and the steps below would fail.
  docker run -d --rm --name "luxswirl-decoy-$run" --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" \
    --network "$proxy" --ip "${range%.*}.7" --network-alias luxswirl_server nginx:1.31-alpine >/dev/null
  subnet=${range%.*}
fi

first=$(block 1)
second=$(block 2)
[ -n "$first" ] && [ -n "$second" ] || { echo "FAIL  the README's Quick start has no two bash blocks"; exit 1; }

[ "$mode" != proxy ] || first=$(printf '%s\n' "$first" | sed "s/^\.\/setup\.sh .*/& --proxy-network $proxy --proxy-from $subnet.2 --proxy-address $subnet.3/")

echo "== 1. start the server"
run_block "$first" "$work" 2>&1 | tee "$work/first.log"
domain=$(sed -nE 's#.*https://([A-Za-z0-9.-]+)(:[0-9]+)?.*#\1#p' "$work/first.log" | tail -1)
token=$(sed -nE 's/.*[Tt]oken[: ]+([A-Za-z0-9_-]{16,}).*/\1/p' "$work/first.log" | tail -1)
[ -n "$domain" ] && [ -n "$token" ] || { echo "FAIL  the quick start printed no address and setup token"; exit 1; }

[ "$mode" != proxy ] || DRIVE_FROM="$subnet.9" drive refused

echo "== 2. create the admin and a registration key, as the README says"
key=$(drive admin "$token")

echo "== 3. start the agent"
[ "$second" != "${second//<paste-your-key-here>/}" ] || { echo "FAIL  the README's agent step takes no key"; exit 1; }
run_block "${second//<paste-your-key-here>/$key}" "$work/luxswirl" | sed "s/$key/<key>/g"

echo "== 4. approve it, create a check and wait for its result"
drive check

# The front has no part in a backup, so one of the two installs does this.
if [ "$mode" = readme ]; then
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
