#!/usr/bin/env bash
# Installs LuxSwirl the way a new user does, and fails when the README is wrong.
#
# It clones this commit into an empty directory and runs the README's own "Quick start"
# commands, read from the README itself, so a step that is missing, out of order or renamed
# fails here. drive.py then does what the README tells the user to do in the browser: create
# the admin, make a registration key, approve the agent, create a check. An install passes when
# that check has a successful result.
#
# Every stack is the test's own: its containers, volumes, networks, images and ports are named for
# this run, and all of them are removed when it ends, fails or is stopped (leftovers.sh). A part that
# leaves one fails.
#
#   install_test.sh              the README's commands as written, a backup, a restore, a second run
#   install_test.sh proxy        the same install, behind a proxy on its own Docker network
#   install_test.sh operate      a port in use, a damaged backup, an upgrade
#   install_test.sh change       another domain, options that cannot work, an interrupted restore
#   install_test.sh halfmade     setup and a restore cut off as Docker makes a container that is there for a moment
#   install_test.sh neighbours   a second LuxSwirl beside the first, its volume copied and put back, a move behind a proxy
#   install_test.sh hostagent    the agent moved to the machine's own network, and back
#   install_test.sh role         the server's own database role: an upgrade, a deploy, a rollback, an older backup
#   install_test.sh remote       a database on another machine: its certificate, and the servers that are refused
#   install_test.sh timescale    a database whose TimescaleDB is older than its image: setup, a deploy, restores
#   install_test.sh postgres     a release on PostgreSQL 16, filled, upgraded to 18: refused, then moved
#   install_test.sh pgcut        that move cut off, by a lost terminal or Ctrl-C, at each of its steps
#   install_test.sh pgkill       that move killed, as by a power cut, and the old database used again after it
#   install_test.sh pgback       after that upgrade: a restore, the release before, the old database's end
#   install_test.sh pgrole       that upgrade of a server with a database role of its own, and code that somebody planted as it
#   install_test.sh pgproxy      that upgrade behind a proxy, where the database asks for a password on its socket
#   install_test.sh pgdata       that upgrade where the database is in a directory of the volume (PGDATA)
#   install_test.sh pguser       that upgrade where the database runs as a user of its own, on a disk that fills up
#   install_test.sh pgvolume     after that upgrade: a copy of the volume of the release before, put back as volume.sh says
#   install_test.sh pgdeploy     that upgrade as a deploy makes it, with the agent on the machine's own network
#   install_test.sh pgstates     which database of a volume is LuxSwirl's own (states_test.sh)
#   install_test.sh leftovers    that nothing is left on this machine by a part that passed, failed, was stopped or was killed
#   install_test.sh settings     what .env and the docs hold; starts nothing
#
#   SERVER_IMAGE / AGENT_IMAGE / TAG   the images to install (default: the published release)
#   KEEP=1                             leave the stacks and the clone in place, to look at
set -euo pipefail

mode=${1:-readme}
repo=$(git rev-parse --show-toplevel)
cd "$repo"
run="it$$$mode"
leftovers() { "$repo/tests/install/leftovers.sh" "$@"; }
# By this what outlives the run is known as its own.
export LUXSWIRL_INSTALL_TEST=$run
second="${run}b"
proxy="luxswirl-install-$run"
work=$(mktemp -d "${TMPDIR:-/tmp}/luxswirl-install.XXXXXX")
leftovers note "$run" "$$" "$work"
server_image="${SERVER_IMAGE:-ghcr.io/luxardolabs/luxswirl-backend}:${TAG:-$(cat "$repo/VERSION")}"
agent_image="${AGENT_IMAGE:-ghcr.io/luxardolabs/luxswirl-agent}:${TAG:-$(cat "$repo/VERSION")}"
domain= via=host stopped=

# Everything the stack names, made this run's own. A user sets none of these.
export COMPOSE_PROJECT_NAME="luxswirl-install-$run" STACK_SUFFIX="_$run" VOLUME_PREFIX="${run}_"
free_port() { python3 -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])'; }
port=$(free_port)
export HTTP_PORT="127.0.0.1:$port"

fail() { echo "FAIL  $*"; exit 1; }

cleanup() {
  status=$?
  trap - EXIT
  trap '' HUP INT TERM
  cd /
  [ "$status" = 0 ] || [ -z "$stopped" ] || echo "FAIL  $mode stopped at $stopped"
  if [ "$status" != 0 ] && [ "$mode" != settings ]; then
    echo "--- the stack at the failure"
    docker ps -a --filter "name=$run" --format '{{.Names}}  {{.Status}}' || :
    for c in luxswirl_server luxswirl_agent luxswirl_nginx; do
      echo "--- $c"
      docker logs --tail 8 "$c$STACK_SUFFIX" 2>&1 | cut -c1-600 || :
    done
  fi
  if [ -n "${KEEP:-}" ]; then
    echo "kept: $work (project $COMPOSE_PROJECT_NAME)"
    leftovers keep "$run"
    exit "$status"
  fi
  # By this run's own names, so a failed or half-made stack goes too. A part that leaves something is red.
  leftovers remove "$run" || { [ "$status" != 0 ] || status=1; }
  exit "$status"
}
trap cleanup EXIT
# Where a step that no message goes with ends the part. One in a subshell may be no end: its line is
# there to help, and the cleanup says FAIL of the one that was.
set -E
trap 'echo "stopped at line $LINENO: $BASH_COMMAND" >&2; [ "$BASH_SUBSHELL" != 0 ] || stopped="line $LINENO: $BASH_COMMAND"' ERR
# What compose says of a step is shown only when the step fails.
quietly() {
  local status=0
  "$@" 2> "$work/quietly.log" || status=$?
  [ "$status" = 0 ] || { echo "line ${BASH_LINENO[0]}: exit $status from: $*"; tail -n 30 "$work/quietly.log"; }
  return "$status"
}
# A stop ends in the cleanup too, a lost terminal's included. `timeout` hands on a TERM that the whole
# group got already, and the second one, heard as the cleanup begins, would end it there.
trap 'trap "" HUP INT TERM; exit 129' HUP
trap 'trap "" HUP INT TERM; exit 130' INT
trap 'trap "" HUP INT TERM; exit 143' TERM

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
  [ "$via" != proxy ] || where=(--network "$proxy" --ip "${DRIVE_FROM:-$subnet.2}" -e CONNECT="$subnet.3" -e AS_PROXY=1 -e BASE="https://$domain:443")
  docker run --rm -i "${where[@]}" --entrypoint python "$server_image" -I - "$@" < "$repo/tests/install/drive.py"
}

run_block() {
  printf '%s\n' "$1" | sed 's/^/  README> /'
  # One shell, stopping at the first command that fails, as a user would.
  ( cd "$2" && bash -euo pipefail -c "$1" </dev/null )
}

# A docker of the test's own in DIR, to go first on PATH: it runs what BODY says, then the real one.
# It takes itself off PATH before that, since the one after it can be a wrapper that looks there too.
stand_in() {
  mkdir -p "$1"
  printf '#!/bin/sh\nPATH=${PATH#%s:}\n%s\nexec %s "$@"\n' "$1" "$2" "$(command -v docker)" > "$1/docker"
  chmod +x "$1/docker"
}

# A stand-in that, once, at the command that holds TEXT, runs DOES in place of it or before it.
once_at() {
  rm -f "$work/$1.once"
  stand_in "$work/$1" "case \"\$*\" in *\"$2\"*) [ -e $work/$1.once ] || { touch $work/$1.once; $3; };; esac"
}

# The proxy's network, with addresses that can be pinned: the proxy is .2 there and LuxSwirl .3.
proxy_network() {
  # A range Docker found free, kept by naming it. Another network can take it in between, and then it
  # is another range.
  local try
  for try in 1 2 3 4 5 6 7 8 9 10; do
    docker network create "$proxy" >/dev/null
    range=$(docker network inspect "$proxy" --format '{{(index .IPAM.Config 0).Subnet}}')
    docker network rm "$proxy" >/dev/null
    if docker network create --subnet "$range" "$proxy" >/dev/null; then break; fi
    [ "$try" != 10 ] || fail "no range that Docker found free stayed so"
  done
  subnet=${range%.*}
  # Another container on it that answers to the server's own name: were nginx to look the server
  # up by name, this one would be sent people's sessions, and the steps below would fail.
  docker run -d --rm --name "luxswirl-decoy-$run" --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" \
    --network "$proxy" --ip "$subnet.7" --network-alias luxswirl_server nginx:1.31-alpine >/dev/null
  behind="--proxy-network $proxy --proxy-from $subnet.2/24"
  # The proxy itself, holding its address while LuxSwirl is installed: with no address given,
  # Docker gives LuxSwirl the next one, .3, and setup keeps it.
  docker run -d --rm --name "luxswirl-proxy-$run" --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" \
    --network "$proxy" --ip "$subnet.2" nginx:1.31-alpine >/dev/null
}

first=$(block 1)
second_block=$(block 2)
[ -n "$first" ] && [ -n "$second_block" ] || fail "the README's Quick start has no two bash blocks"

# The README, from the clone to a check that reports.
install() {
  echo "== start the server"
  run_block "$first" "$work" 2>&1 | tee "$work/first.log"
  sign_up
}
sign_up() {
  domain=$(sed -nE 's#.*https://([A-Za-z0-9.-]+)(:[0-9]+)?.*#\1#p' "$work/first.log" | tail -1)
  token=$(sed -nE 's/.*[Tt]oken[: ]+([A-Za-z0-9_-]{16,}).*/\1/p' "$work/first.log" | tail -1)
  [ -n "$domain" ] && [ -n "$token" ] || fail "the quick start printed no address and setup token"
  if [ "$via" = proxy ]; then
    docker rm -f "luxswirl-proxy-$run" >/dev/null
    grep -qx "PROXY_ADDRESS=$subnet.3" "$work/luxswirl/.env" || fail "setup kept no address of its own behind the proxy"
    DRIVE_FROM="$subnet.9" drive refused
  fi
  echo "== create the admin and a registration key, as the README says"
  key=$(drive admin "$token")
  echo "== start the agent"
  [ "$second_block" != "${second_block//<paste-your-key-here>/}" ] || fail "the README's agent step takes no key"
  run_block "${second_block//<paste-your-key-here>/$key}" "$work/luxswirl" 2>&1 | sed "s/$key/<key>/g"
  echo "== approve it, create a check and wait for its result"
  drive check
  echo "== the addresses an assistant is given open what they name"
  drive links
}
agent_stops() {
  cd "$work/luxswirl"
  quietly docker compose stop luxswirl_agent
  ended=$(docker inspect --format '{{.State.ExitCode}}' "luxswirl_agent$STACK_SUFFIX")
  [ "$ended" = 0 ] || fail "the agent did not end by itself when stopped (exit code $ended)"
  docker compose logs --no-log-prefix luxswirl_agent 2>&1 | grep 'Shutdown complete' >/dev/null || fail "the agent logged no end of its stop"
  said=$(docker compose exec -T timescaledb psql -U luxswirl -d luxswirl -tAc "SELECT status FROM agents WHERE NOT is_server" </dev/null)
  [ "$said" = offline ] || fail "the server did not hear the agent stop (its status there: $said)"
  quietly docker compose start luxswirl_agent
  cd /
}
again() {
  echo "== run setup again"
  before=$(cksum < "$work/luxswirl/.env")
  ( cd "$work/luxswirl" && ./setup.sh > "$work/again.log" )
  [ "$before" = "$(cksum < "$work/luxswirl/.env")" ] || fail "a second run changed .env"
  ! grep -q 'setup token' "$work/again.log" || fail "setup offered a token when there is already an admin"
  drive survives
}

# TimescaleDB's own account of the database, a line for each hypertable, chunk, aggregate and policy.
query() { ( cd "$work/luxswirl" && docker compose exec -T -e PGPASSWORD="$(sed -n 's/^POSTGRES_PASSWORD=//p' .env)" timescaledb psql -X -q -v ON_ERROR_STOP=1 -U luxswirl -d luxswirl -tA "$@" ); }
timescale() { query < "$repo/tests/install/timescale.sql"; }
# How many rows each of them holds up to the moment in $work/moment.
rows_held() { query -v moment="$(cat "$work/moment")" < "$repo/tests/install/timescale_rows.sql"; }
# Runs a script on a terminal that is lost, or whose user presses Ctrl-C, once it has stopped the
# first container, or has printed CUT_AT. It fails, and every container of PROJECT runs again when it has ended.
cut_off() {
  local how=$1 project=$2 down; shift 2
  if python3 "$repo/tests/install/terminal.py" "$how" "${CUT_AT:-Stopped}" "$work/cut.log" "$@"; then cat "$work/cut.log"; fail "$1 was not stopped by the terminal's end ($how)"; fi
  down=$(docker ps -a --filter "label=com.docker.compose.project=$project" --filter status=exited --filter status=created --format '{{.Names}} {{.Status}}')
  [ -z "$down" ] || { cat "$work/cut.log"; fail "$1 $2 left containers down ($how): $down"; }
}
# The rows any table holds more than once, of which there is none.
doubled() { query < "$repo/tests/install/doubled_rows.sql"; }
# A backup, with what TimescaleDB held as it was made in $work/held: its jobs go on meanwhile, so
# the list is read on both sides of the backup, which is made again when they differ.
backs_up() {
  # A new install has no compressed chunk yet, nor an aggregate with rows in it.
  query -c "SELECT compress_chunk(c) FROM show_chunks('check_results') c" </dev/null >/dev/null
  query -c "SELECT format('CALL refresh_continuous_aggregate(%L, NULL, NULL);', format('%I.%I', view_schema, view_name)) FROM timescaledb_information.continuous_aggregates" </dev/null > "$work/refresh.sql"
  # The agent says its last word first: after this moment nothing new is of before it.
  ( cd "$work/luxswirl" && docker compose stop luxswirl_agent 2>/dev/null )
  query < "$work/refresh.sql"
  query -c "SELECT now()" </dev/null > "$work/moment"
  rows_held > "$work/rows"
  for _ in 1 2 3; do
    rm -rf "$1"
    timescale > "$work/held"
    ( cd "$work/luxswirl" && ./backup.sh "$1" )
    timescale > "$work/held.after"
    if cmp -s "$work/held" "$work/held.after"; then break; fi
  done
  ( cd "$work/luxswirl" && docker compose start luxswirl_agent 2>/dev/null )
  cmp "$work/held" "$work/held.after" || fail "TimescaleDB's jobs changed the database under three backups"
  for kind in hypertable dimension chunk aggregate compression policy; do
    grep -q "^$kind " "$work/held" || fail "the database holds no $kind to compare a restore with"
  done
  # Every one but the recordings of a browser check that failed, of which there is none.
  empty=$(grep ' 0$' "$work/rows" | grep -v '^check_artifacts ' || :)
  [ -s "$work/rows" ] && [ -z "$empty" ] || fail "no rows to compare a restore with: ${empty:-nothing was counted}"
  twice=$(doubled)
  [ -z "$twice" ] || fail "rows are doubled before the restore, so none could be found after it: $twice"
  # What only a restore that puts the backup's own rows back undoes: one changed, one more, one gone.
  query -c "UPDATE checks SET description = 'changed after the backup'" -c "CREATE TABLE made_after_the_backup (n int)" \
    -c "DELETE FROM check_results WHERE timestamp = (SELECT min(timestamp) FROM check_results)" </dev/null
  [ "$(since_the_backup)" = 2 ] || fail "nothing was changed after the backup, so its restore would show nothing"
  grep -q '^chunk .*"is_compressed": true' "$work/held" || fail "the database holds no compressed chunk to compare a restore with"
}
# How many of the changes made after the backup are there.
since_the_backup() { query -c "SELECT (SELECT count(*) FROM checks WHERE description = 'changed after the backup') + (SELECT count(*) FROM pg_class WHERE relname = 'made_after_the_backup')" </dev/null; }
# After a restore: all of $work/held, and nothing else but chunks made since, for new rows.
held_still() {
  timescale > "$work/restored"
  changed=$(diff "$work/held" "$work/restored" | grep '^[<>]' | grep -v '^> chunk ' || :)
  [ -z "$changed" ] || fail "the restore changed what TimescaleDB holds (< before the backup, > after the restore):
$(cut -c1-400 <<< "$changed")"
  [ "$(since_the_backup)" = 0 ] || fail "the restore left what was changed after the backup"
  twice=$(doubled)
  [ -z "$twice" ] || fail "the restore doubled rows: $twice"
  # None has fewer rows of before the backup. One can have more: a result the agent could not send
  # before it stopped comes after the restore, and an aggregate's refresh then counts it.
  rows_held > "$work/rows.restored"
  [ -s "$work/rows.restored" ] || fail "no rows were counted after the restore"
  lost=$(awk 'NR == FNR { now[$1] = $2; next } !($1 in now) || now[$1] + 0 < $2 + 0 { print $1 ": " $2 " rows before the backup, " ($1 in now ? now[$1] : "none") " after the restore" }' "$work/rows.restored" "$work/rows")
  [ -z "$lost" ] || fail "the restore lost rows:
$lost"
  echo "rows as they were: $(tr '\n' ',' < "$work/rows" | sed 's/,$//; s/,/, /g')"
  echo "restored as it was: $(cut -d' ' -f1 "$work/held" | sort | uniq -c | awk '{ printf "%s%s %s", sep, $1, $2; sep = ", " }')"
}
# The table itself holds no row of a hypertable's: each is in a chunk, the newest result's too.
in_a_chunk() {
  [ "$(query -c "SELECT count(*) FROM timescaledb_information.chunks WHERE format('%I.%I', chunk_schema, chunk_name)::regclass = (SELECT tableoid FROM check_results ORDER BY timestamp DESC LIMIT 1)" </dev/null)" = 1 ] || fail "the newest result is in no chunk"
}

# Who the server is to its database, as the database sees it. Its own health check signs in too, from
# the database's container.
signed_in() { query -c "SELECT string_agg(DISTINCT usename, ' ') FROM pg_stat_activity WHERE datname = 'luxswirl' AND host(client_addr) <> '127.0.0.1' AND backend_type = 'client backend'" </dev/null; }
# The server signs in as a role that is no superuser, which is all its container knows of, and has
# all of LuxSwirl's tables and TimescaleDB's policies. No password is in what was printed or logged.
restricted() {
  local who what word
  who=$(signed_in)
  [ "$who" = luxswirl_app ] || fail "$1: the server signs in to its database as '$who'"
  what=$(query -c "SELECT concat_ws(' ', rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls) FROM pg_roles WHERE rolname = 'luxswirl_app'" </dev/null)
  [ "$what" = "f f f f f" ] || fail "$1: the server's role may do more than it needs ($what)"
  what=$(query -c "SELECT string_agg(c.relname, ' ') FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname IN ('public', '_timescaledb_internal') AND c.relkind IN ('r', 'p', 'S', 'v') AND pg_get_userbyid(c.relowner) <> 'luxswirl_app' AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype = 'e')" </dev/null)
  [ -z "$what" ] || fail "$1: these are not the server's own: $what"
  what=$(query -c "SELECT string_agg(DISTINCT owner::text, ' ') FROM timescaledb_information.jobs WHERE job_id >= 1000" </dev/null)
  [ "$what" = luxswirl_app ] || fail "$1: TimescaleDB runs the server's policies as '$what'"
  docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "luxswirl_server$STACK_SUFFIX" > "$work/server.env"
  ! grep -qF "$(sed -n 's/^POSTGRES_PASSWORD=//p' "$work/luxswirl/.env")" "$work/server.env" || fail "$1: the server's container holds the superuser's password"
  rm "$work/server.env"
  ( cd "$work/luxswirl" && docker compose logs --no-log-prefix 2>&1 ) > "$work/all.log"
  ! grep 'TimescaleDB setup step failed' "$work/all.log" || fail "$1: the server could not set TimescaleDB up as its role"
  for word in $(sed -nE -e 's/^POSTGRES_PASSWORD=//p' -e 's#^DATABASE__APP_URL=[^:]*://[^:]*:([^@]*)@.*#\1#p' "$work/luxswirl/.env"); do
    ! grep -lF "$word" "$work"/*.log || fail "$1: a password of the database's is in what was printed or logged"
  done
}

# The last release on PostgreSQL 16, published and installed as its users have it, with weeks of
# results. The version that is tested is given a number after every release's: a backup is put back
# by that.
earlier=2026.12.7 earlier_head=9b27e4d1a6c3
# Runs one of the scripts beside this one in the database, with LuxSwirl stopped and TimescaleDB's own
# jobs too: the upkeep of the tables by either can be in the way of what changes them, or deadlock with it.
with_luxswirl_stopped() {
  local status=0
  quietly docker compose stop luxswirl_server luxswirl_agent
  query -c "SELECT _timescaledb_functions.stop_background_workers()" < /dev/null >/dev/null
  query < "$repo/tests/install/$1" > "$work/$1.log" 2>&1 || status=$?
  query -c "SELECT _timescaledb_functions.start_background_workers()" < /dev/null >/dev/null
  quietly docker compose start luxswirl_server luxswirl_agent
  docker compose restart "$(case "$via" in proxy) echo nginx_proxy;; *) echo nginx;; esac)" 2>/dev/null
  timeout 90 bash -c "until [ \"\$(docker inspect -f '{{.State.Health.Status}}' luxswirl_server$STACK_SUFFIX)\" = healthy ]; do sleep 1; done" || fail "LuxSwirl did not start again after $1"
  [ "$status" = 0 ] || { tail -5 "$work/$1.log"; fail "$1 did not run to its end"; }
}

on_sixteen() {
  newer="9999.$$"
  newer_server="luxswirl-install-$run-backend:$newer" newer_agent="luxswirl-install-$run-agent:$newer"
  for image in "$newer_server" "$newer_agent"; do leftovers image "$run" "$image"; done
  docker tag "$server_image" "$newer_server"
  docker tag "$agent_image" "$newer_agent"
  as_new=(SERVER_IMAGE="luxswirl-install-$run-backend" AGENT_IMAGE="luxswirl-install-$run-agent" TAG="$newer")
  unset SERVER_IMAGE AGENT_IMAGE TAG
  git clone -q https://github.com/luxardolabs/luxswirl.git "$work/luxswirl"
  cd "$work/luxswirl"
  # Its tag comes from where it was published, by an address the clone's does not stand in for, when
  # this checkout was made without tags.
  git rev-parse -q --verify "refs/tags/v$earlier" >/dev/null || git fetch -q https://github.com/luxardolabs/luxswirl tag "v$earlier"
  git checkout -q "v$earlier"
  [ -z "${OVERRIDE:-}" ] || printf '%s\n' "$OVERRIDE" > compose.override.yml
  # shellcheck disable=SC2086  # options and their values
  ./setup.sh "${1:-127.0.0.1.example.com}" ${behind:-} > "$work/first.log" 2>&1 || { tail -20 "$work/first.log"; fail "$earlier did not install"; }
  domain=$(sed -nE 's#.*https://([A-Za-z0-9.-]+)(:[0-9]+)?.*#\1#p' "$work/first.log" | tail -1)
  [ "$via" != proxy ] || docker rm -f "luxswirl-proxy-$run" >/dev/null
  key=$(drive admin "$(sed -nE 's/.*[Tt]oken[: ]+([A-Za-z0-9_-]{16,}).*/\1/p' "$work/first.log" | tail -1)")
  ./setup.sh agent "$key" >/dev/null 2>&1
  drive check
  with_luxswirl_stopped fill.sql
  [ "$(runs_on)" = 16 ] || fail "$earlier does not run on PostgreSQL 16, so this shows nothing"
}
runs_on() { query -c "SELECT current_setting('server_version_num')::int / 10000" </dev/null; }
# Runs a script of the version that is tested, with its images.
new() { env "${as_new[@]}" "$@"; }
# What a move has to leave as it was, up to the moment the agent stopped.
hold() {
  quietly docker compose stop luxswirl_agent
  query -c "SELECT now()" </dev/null > "$work/moment"
  rows_held > "$work/rows"
  timescale > "$work/held"
  operators > "$work/own"
}
# What was held at one time, kept for later under a name, and taken up again.
keep_as() { mkdir -p "$work/kept/$1"; cp "$work/moment" "$work/rows" "$work/held" "$work/own" "$work/kept/$1/"; }
as_kept() { cp "$work/kept/$1"/* "$work/"; }
# What an operator made beside LuxSwirl's own, which is how long its jobs wait for a lock.
operators() {
  query -c "SELECT rolname, rolconnlimit, md5(rolpassword) FROM pg_authid WHERE rolname IN ('reader', 'luxswirl') ORDER BY 1" \
    -c "SELECT has_table_privilege('reader', 'checks', 'SELECT'), pg_has_role('reader', 'pg_read_all_data', 'USAGE'), current_setting('work_mem'), (SELECT last_value FROM counted), (SELECT bool_or(has_function_privilege('reader', oid, 'EXECUTE')) FROM pg_proc WHERE proname = 'pg_stat_statements_reset')" \
    -c "SELECT datname, pg_get_userbyid(datdba), datcollate, pg_encoding_to_char(encoding), (SELECT string_agg(setconfig::text, ' ' ORDER BY setrole) FROM pg_db_role_setting WHERE setdatabase = d.oid AND setconfig <> '{lock_timeout=2s}') FROM pg_database d ORDER BY 1" </dev/null
}
is_as_held() {
  # Chunks made since are for new rows. The tables of a release whose server is the superuser are the
  # server's own role's once this release has migrated them (restricted).
  timescale | sed 's/"luxswirl_app"/"luxswirl"/g' | LC_ALL=C sort > "$work/after"
  changed=$(diff <(sed 's/"luxswirl_app"/"luxswirl"/g' "$work/held" | LC_ALL=C sort) "$work/after" | grep '^[<>]' | grep -v '^> chunk ' || :)
  [ -z "$changed" ] || fail "$1 changed what TimescaleDB holds:
$(cut -c1-400 <<< "$changed")"
  rows_held > "$work/rows.after"
  lost=$(awk 'NR == FNR { now[$1] = $2; next } !($1 in now) || now[$1] + 0 < $2 + 0 { print $1 ": " $2 " rows before, " ($1 in now ? now[$1] : "none") " after" }' "$work/rows.after" "$work/rows")
  [ -s "$work/rows" ] && [ -z "$lost" ] || fail "$1 lost rows: $lost"
  operators | diff "$work/own" - || fail "$1 changed what the operator made"
  twice=$(doubled)
  [ -z "$twice" ] || fail "$1 doubled rows: $twice"
}
# The containers a refusal leaves running as they were, as $before.
started() { docker inspect -f '{{.Id}} {{.State.StartedAt}}' "luxswirl_timescaledb$STACK_SUFFIX" "luxswirl_server$STACK_SUFFIX"; }
move_refuses() {
  local why=$1 says=$2; shift 2
  if "$@" > "$work/refused.log" 2>&1; then fail "setup went on with $why"; fi
  grep -q "$says" "$work/refused.log" || { cat "$work/refused.log"; fail "setup did not say why it stopped at $why"; }
  [ "$before" = "$(started)" ] || fail "setup stopped LuxSwirl before it refused $why"
  [ "$(sed -n 's/^TAG=//p' .env)" = "$earlier" ] || fail "setup refused $why and changed the version in .env"
}
# Nothing of a move is left, and LuxSwirl runs on PostgreSQL 16 as it did.
still_sixteen() {
  [ "$(runs_on)" = 16 ] || fail "$1: the database is not on PostgreSQL 16 any more"
  is_as_held "$1"
  [ -z "$(docker ps -aq --filter "name=luxswirl-move-$COMPOSE_PROJECT_NAME")" ] || fail "$1: containers of the move are left"
  left=$(docker exec "luxswirl_timescaledb$STACK_SUFFIX" sh -c 'cd /var/lib/postgresql/data && ls -d 18/docker/luxswirl-database moving 2>/dev/null' || :)
  [ -z "$left" ] || fail "$1: a part of the move is left in the volume ($left)"
  timeout 90 bash -c "until [ \"\$(docker inspect -f '{{.State.Health.Status}}' luxswirl_server$STACK_SUFFIX)\" = healthy ]; do sleep 1; done" || fail "$1: the server does not run"
  drive asks /health
}

# The address the server takes each client for, read from its access log.
clients() {
  echo "== the server sees each client's address, and believes its front alone about it"
  cd "$work/luxswirl"
  echo "LOG_MODULE_LEVELS='{\"uvicorn.access\":\"INFO\"}'" >> .env
  ./setup.sh > "$work/clients.log" 2>&1 || { tail -20 "$work/clients.log"; fail "setup did not run again"; }
  drive asks '/health?by=front'
  # Another container beside the server, claiming to speak for a client.
  docker compose exec -T luxswirl_agent python -I -c '
import urllib.request as r
r.urlopen(r.Request("http://luxswirl_server:9000/health?by=neighbour", headers={"X-Forwarded-For": "203.0.113.7"}))' </dev/null
  log=$(docker compose logs --no-log-prefix luxswirl_server 2>&1)
  seen() { grep -oE '[0-9a-f.:]+ - .{0,2}GET /health\?by='"$1" <<< "$log" | sed 's/:[0-9]* - .*//' | tail -n 1; }
  front=" $(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "luxswirl_nginx$STACK_SUFFIX")"
  neighbour=$(docker inspect --format '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "luxswirl_agent$STACK_SUFFIX")
  echo "through the front: $(seen front); from the neighbour at $neighbour: $(seen neighbour)"
  [ "$(seen neighbour)" = "$neighbour" ] || fail "the server believed another container about a client's address"
  if [ "$via" = proxy ]; then
    [ "$(seen front)" = 203.0.113.7 ] || fail "the server does not see the client the proxy names"
  else
    [ -n "$(seen front)" ] || fail "the server logged no request from its front"
    case "$front" in *" $(seen front) "*) fail "the server sees its front in place of the client";; esac
    [ "$(seen front)" != 203.0.113.7 ] || fail "a client chose its own address"
  fi
  cd /
}

case "$mode" in
readme)
  install
  restricted "as installed"
  for c in luxswirl_timescaledb luxswirl_server luxswirl_agent luxswirl_nginx; do
    [ "$(docker inspect --format '{{.HostConfig.Memory}}' "$c$STACK_SUFFIX")" -gt 0 ] || fail "$c can take all of this machine's memory"
  done
  [ "$(query -c 'SHOW max_connections' </dev/null)" = 100 ] || fail "on a small machine the database has fewer connections than the server opens"
  echo "== browsers draw pages in the agent, for synthetic checks, and leave no process behind"
  ( cd "$work/luxswirl" && docker compose exec -T luxswirl_agent python - < tests/install/browser.py ) || fail "the agent's browser cannot draw a page, or left a process behind"
  echo "== a stop reaches the agent, which says its last word and ends in its time"
  agent_stops
  echo "== back up, restore, and find the check still there"
  echo "# an operator's own line" >> "$work/luxswirl/nginx/conf.d/luxswirl.conf"
  backs_up "$work/backups"
  [ -z "$(find "$work/backups" -type f -perm /077)" ] || fail "other users can read a backup"
  sed -i '$d' "$work/luxswirl/nginx/conf.d/luxswirl.conf"
  ( cd "$work/luxswirl" && ./backup.sh restore "$work"/backups/luxswirl-* )
  grep -q "an operator's own line" "$work/luxswirl/nginx/conf.d/luxswirl.conf" || fail "the backup left out nginx's site"
  held_still
  drive survives
  restricted "after a restore"
  in_a_chunk
  [ "$(query -c 'SELECT count(*) > 0 FROM pg_stat_statements' </dev/null)" = t ] || fail "the database does not count its statements"
  again
  clients
  echo "PASS  the README installs LuxSwirl, its first check reports, and a backup restores"
  ;;

proxy)
  via=proxy
  proxy_network
  first=$(printf '%s\n' "$first" | sed "s#^\./setup\.sh .*#& $behind#")
  install
  again
  echo "== an install whose .env has no address for its front gets one, on the network it has"
  cd "$work/luxswirl"
  before=$(docker network inspect -f '{{.Id}}' "${COMPOSE_PROJECT_NAME}_luxswirl-front")
  address=$(sed -n 's/^FRONT_NGINX_ADDRESS=//p' .env)
  sed -i '/^FRONT_NGINX_ADDRESS=/d' .env
  ./setup.sh > "$work/address.log" 2>&1 || { tail -20 "$work/address.log"; fail "setup did not give the front an address"; }
  grep -qx "FRONT_NGINX_ADDRESS=$address" .env || fail "setup gave the front another address, or none"
  [ "$before" = "$(docker network inspect -f '{{.Id}}' "${COMPOSE_PROJECT_NAME}_luxswirl-front")" ] || fail "setup made a network again that had its range"
  cd /
  clients
  echo "PASS  LuxSwirl installs behind a proxy, and answers that proxy alone"
  ;;

operate)
  echo "== the port is in use: the same command works once it is free"
  docker run -d --rm --name "luxswirl-port-$run" --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" -p "$HTTP_PORT:80" nginx:1.31-alpine >/dev/null
  if run_block "$first" "$work" > "$work/busy.log" 2>&1; then fail "setup said it started on a port in use"; fi
  docker rm -f "luxswirl-port-$run" >/dev/null
  # What the user has after that failure is a clone, so the clone step is behind them.
  ( cd "$work/luxswirl" && bash -euo pipefail -c "$(printf '%s\n' "$first" | grep '^\./setup\.sh')" ) 2>&1 | tee "$work/first.log" >/dev/null

  echo "== a log too quiet to show the setup token: setup prints a command that does"
  sed -i '/^LOG__LEVEL=/d' "$work/luxswirl/.env"; echo LOG__LEVEL=ERROR >> "$work/luxswirl/.env"
  ( cd "$work/luxswirl" && ./setup.sh ) > "$work/quiet.log" 2>&1 || { cat "$work/quiet.log"; fail "setup did not run with a quiet log"; }
  prints=$(sed -n 's/^  \(docker compose exec .*\)$/\1/p' "$work/quiet.log")
  [ -n "$prints" ] || { cat "$work/quiet.log"; fail "setup did not say how to get the setup token"; }
  # A container made again has a token of its own: the one the command prints opens /setup.
  ( cd "$work/luxswirl" && bash -c "$prints" </dev/null ) > "$work/printed" || fail "the command setup printed shows no token"
  [ "$(tail -c 1 "$work/printed" | wc -l)" = 1 ] || fail "the setup token is printed with no newline after it, so a shell's prompt follows it on its line"
  echo "token: $(cat "$work/printed")" >> "$work/first.log"
  sign_up

  echo "== a damaged backup is refused, and the install keeps running"
  cd "$work/luxswirl"
  ./backup.sh "$work/backups"
  whole=$(echo "$work"/backups/luxswirl-*)
  for lost in database.dump timescaledb-version agent.tar checksums; do
    cp -r "$whole" "$work/part"; mv "$work/part/$lost" "$work/part/lost"
    if ./backup.sh restore "$work/part" > "$work/restore.log" 2>&1; then fail "restored a backup with no $lost"; fi
    rm -rf "$work/part"
  done
  cp -r "$whole" "$work/cut"
  head -c -2000 "$whole/database.dump" > "$work/cut/database.dump"
  if ./backup.sh restore "$work/cut" > "$work/restore.log" 2>&1; then fail "restored a backup cut short"; fi
  drive survives
  # Even one whose sums agree: the live database goes only once the other is in.
  ( cd "$work/cut" && while read -r _ _ f; do cksum "$f"; done < "$whole/checksums" > checksums )
  if ./backup.sh restore "$work/cut" > "$work/restore.log" 2>&1; then fail "restored a dump that ends early"; fi
  [ "$(docker compose exec -T timescaledb psql -U luxswirl -d postgres -tAc "SELECT count(*) FROM pg_database WHERE datname LIKE 'luxswirl%'" </dev/null)" = 1 ] || fail "a failed restore left its half database"
  grep -q 'the database is as it was' "$work/restore.log" || { cat "$work/restore.log"; fail "the restore stopped somewhere else"; }
  timeout 60 bash -c "until [ \"\$(docker inspect -f '{{.State.Health.Status}}' luxswirl_server$STACK_SUFFIX)\" = healthy ]; do sleep 2; done"
  drive survives

  echo "== an upgrade: a backup under the old version, then the new schema"
  # An older release's install: its name in .env, no address for its front, on a network whose range
  # Docker chose, and its schema, one migration short of this one's.
  no_addresses() {
    quietly docker compose rm -sf nginx luxswirl_server
    docker network rm "${COMPOSE_PROJECT_NAME}_luxswirl-front" >/dev/null
    quietly env FRONT_SUBNET='' FRONT_IP_RANGE='' docker compose up --no-start --no-deps luxswirl_server
    sed -i '/^FRONT_/d' .env
  }
  no_addresses
  export FRONT_NGINX_ADDRESS=192.0.2.10
  new=$(sed -n 's/^TAG=//p' .env)
  quietly docker compose stop luxswirl_server
  docker compose run --rm luxswirl_server alembic -c /app/alembic.ini downgrade -1 >/dev/null 2>&1
  unset FRONT_NGINX_ADDRESS
  sed -i 's/^TAG=.*/TAG=0.0.1/' .env
  ./setup.sh > "$work/upgrade.log" 2>&1 || { tail -20 "$work/upgrade.log"; fail "the upgrade failed"; }
  grep -q "Upgrading from 0.0.1 to $new" "$work/upgrade.log" || fail "setup did not see an upgrade"
  grep -qx 'TAG=0.0.1' backups/luxswirl-*/env || fail "the upgrade made no backup under the old version"
  grep -qx "TAG=$new" .env || fail "the upgrade did not write its version"
  docker compose run --rm luxswirl_server alembic -c /app/alembic.ini current 2>/dev/null | grep -q '(head)' || fail "the upgrade did not migrate"
  drive survives
  restricted "after an upgrade"

  echo "== an upgrade has nginx's site of an earlier release name the port, and leaves an operator's own"
  site=nginx/conf.d/luxswirl.conf
  # As that release's setup made it, and with a comment of the operator's.
  earlier() { sed 's/\(proxy_set_header Host \$host\)\$is_request_port\$request_port;/\1;/' nginx/luxswirl.conf.example; echo "# an operator's own words"; }
  earlier > "$site"
  ./setup.sh > "$work/site.log" 2>&1 || { tail -5 "$work/site.log"; fail "setup did not run on an earlier release's site"; }
  drive links
  drive nameless
  grep -q "an operator's own words" "$site" || fail "setup wrote over an operator's comment"
  earlier | sed 's#^    location / {#    location /mine/ { return 204; }\n&#' > "$site"
  own=$(cksum < "$site")
  # On a loopback port nothing is said: the site may stand behind the operator's own proxy.
  # On an address of the machine's own (Docker's bridge, so nothing outside reaches it) it is.
  bridge=$(docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
  ( unset HTTP_PORT; ./setup.sh --port "$bridge:$port" ) > "$work/site.log" 2>&1 || { tail -5 "$work/site.log"; fail "setup did not move to another address"; }
  grep -q 'without its port' "$work/site.log" || fail "setup did not say that a site of the operator's own leaves the port out"
  [ "$own" = "$(cksum < "$site")" ] || fail "setup changed a site with an operator's own directives"
  # As an earlier release's, saved by an editor that ends no last line.
  printf '%s' "$(earlier)" > "$site"
  ( unset HTTP_PORT; ./setup.sh --port "127.0.0.1:$port" ) > "$work/site.log" 2>&1 || { tail -5 "$work/site.log"; fail "setup did not move back"; }
  drive links

  echo "== an upgrade nginx could not start after is refused first, and an option can put it right"
  mkdir "$work/pair"; cp nginx/ssl/fullchain.pem nginx/ssl/privkey.pem "$work/pair/"
  echo broken > nginx/ssl/privkey.pem
  no_addresses
  refuses_first() {
    if ./setup.sh > "$work/first-try.log" 2>&1; then fail "setup ran on files nginx refuses"; fi
    ! grep -q '^Making the network' "$work/first-try.log" && grep -q "$1" "$work/first-try.log" || { cat "$work/first-try.log"; fail "setup did not say why before it changed anything"; }
  }
  refuses_first 'cannot load certificate key'
  ./setup.sh --ssl-dir "$work/pair" > "$work/repaired.log" 2>&1 || { tail -5 "$work/repaired.log"; fail "--ssl-dir did not put it right"; }
  drive survives

  echo "== a container the operator's site names goes on being reached"
  docker run -d --rm --name "luxswirl-side-$run" --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" --network "${COMPOSE_PROJECT_NAME}_luxswirl-network" nginx:1.31-alpine >/dev/null
  sed -i "s#^    location / {#    location /side/ { proxy_pass http://side:80/; }\n    location / {#" nginx/conf.d/luxswirl.conf
  # And what an override of the operator's gives nginx.
  mkdir nginx/snippets; echo 'add_header X-Own yes;' > nginx/snippets/own.conf
  printf 'services:\n  nginx:\n    volumes: ["./nginx/snippets:/etc/nginx/snippets:ro"]\n' > compose.override.yml
  sed -i 's#^    http2 on;#&\n    include /etc/nginx/snippets/own.conf;#' nginx/conf.d/luxswirl.conf
  no_addresses
  refuses_first 'docker network connect'
  docker network connect --alias side "${COMPOSE_PROJECT_NAME}_luxswirl-front" "luxswirl-side-$run"
  # One that ran and is stopped: Docker looks its network up by id when it starts again.
  docker run -d --name "luxswirl-idle-$run" --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" --network "${COMPOSE_PROJECT_NAME}_luxswirl-front" nginx:1.31-alpine >/dev/null
  docker stop "luxswirl-idle-$run" >/dev/null
  ./setup.sh > "$work/side.log" 2>&1 || { tail -5 "$work/side.log"; fail "setup did not run with another container on nginx's network"; }
  drive asks /side/
  drive survives
  docker start "luxswirl-idle-$run" >/dev/null || fail "a stopped container lost nginx's network"
  docker rm -f "luxswirl-side-$run" "luxswirl-idle-$run" >/dev/null
  sed -i -e '/location .side/d' -e '/own.conf/d' nginx/conf.d/luxswirl.conf
  rm -r compose.override.yml nginx/snippets

  echo "== a restore whose site nginx refuses keeps the one that was here, whole"
  echo 'server { listen 9001; location / { proxy_pass http://nowhere.invalid/; } }' > nginx/conf.d/extra.conf
  ./backup.sh "$work/extra"
  rm nginx/conf.d/extra.conf
  ./backup.sh restore "$work"/extra/luxswirl-* > "$work/restore.log" 2>&1 || { tail -5 "$work/restore.log"; fail "the restore left nginx on files it refuses"; }
  [ ! -e nginx/conf.d/extra.conf ] || fail "the restore left a file nginx refuses"
  drive survives

  echo "== TimescaleDB's own job meets a backup, on a restored database: whoever reads goes on, and the job does its work afterwards"
  waits_for() { timeout 90 bash -c "until [ \"\$(docker compose exec -T timescaledb psql -X -U luxswirl -d luxswirl -tAc \"\$1\" </dev/null)\" = t ]; do sleep 0.2; done" _ "$1"; }
  job=$(query -c "SELECT job_id FROM timescaledb_information.jobs WHERE proc_name = 'policy_retention' AND hypertable_name = 'check_artifacts'" </dev/null)
  waits_for "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database() AND application_name = 'TimescaleDB Background Worker Scheduler')" || fail "TimescaleDB runs no job on a restored database"
  query -c "SELECT alter_job($job, next_start => now() + interval '1 day')" </dev/null >/dev/null
  query -c "INSERT INTO check_artifacts (id, check_id, check_result_id, check_result_timestamp, artifact_type, content_type, filename, size_bytes, data, created_at) SELECT gen_random_uuid(), id, gen_random_uuid(), now() - interval '99 days', 'screenshot', 'image/png', 'old.png', 1, 'x', now() - interval '99 days' FROM checks LIMIT 1" </dev/null
  old_artifacts() { query -c "SELECT count(*) FROM check_artifacts WHERE created_at < now() - interval '90 days'" </dev/null; }
  [ "$(old_artifacts)" = 1 ] || fail "there is nothing for the job to delete, so this shows nothing"
  # It holds its locks until somebody has read all it writes.
  docker compose exec -d timescaledb sh -c 'pg_dump -U luxswirl -d luxswirl | { sleep 20; cat; } > /dev/null'
  waits_for "SELECT EXISTS (SELECT 1 FROM pg_locks l JOIN pg_stat_activity a USING (pid) WHERE a.application_name = 'pg_dump' AND l.relation = 'checks'::regclass)" || fail "no backup holds the tables, so this shows nothing"
  query -c "SELECT alter_job($job, next_start => now())" </dev/null >/dev/null
  waits_for "SELECT EXISTS (SELECT 1 FROM pg_locks l JOIN pg_stat_activity a USING (pid) WHERE NOT l.granted AND l.relation = 'checks'::regclass AND a.backend_type <> 'client backend')" || fail "the job did not wait for the backup, so this shows nothing"
  query -c "SET statement_timeout = '4s'" -c "SELECT count(*) FROM checks" </dev/null >/dev/null || fail "a read of the checks waited behind TimescaleDB's job for as long as the backup lasts"
  waits_for "SELECT EXISTS (SELECT 1 FROM timescaledb_information.job_errors WHERE job_id = $job AND sqlerrcode = '55P03')" || fail "TimescaleDB's job did not give up on the lock"
  [ "$(old_artifacts)" = 1 ] || fail "the job deleted beside the backup, so this shows nothing"
  waits_for "SELECT NOT EXISTS (SELECT 1 FROM pg_stat_activity WHERE application_name = 'pg_dump')" || fail "the backup did not end"
  query -c "SELECT alter_job($job, next_start => now())" </dev/null >/dev/null
  waits_for "SELECT NOT EXISTS (SELECT 1 FROM check_artifacts WHERE created_at < now() - interval '90 days')" || fail "the job did not delete once the backup was over"

  echo "== setup beside another run of the migrations says that it waits, and goes on"
  docker compose exec -d timescaledb psql -X -U luxswirl -d luxswirl -c "SELECT pg_advisory_lock($(sed -n 's/^_UPGRADE_LOCK = //p' apps/backend/app/db/migration_locks.py | tr -d _))" -c "SELECT pg_sleep(60)"
  sleep 1
  ./setup.sh > "$work/waits.log" 2>&1 || { cat "$work/waits.log"; fail "setup gave up on another run that ended"; }
  grep -q "^Another run migrates the database. Waiting for its end" "$work/waits.log" || { cat "$work/waits.log"; fail "setup waited for another run and did not say so"; }

  echo "== a migration that fails says why, and what ran before runs again, its network made again or not"
  version_is() { docker compose exec -T timescaledb psql -q -v ON_ERROR_STOP=1 -U luxswirl -d luxswirl -c "DELETE FROM alembic_version" -c "INSERT INTO alembic_version SELECT '$1' WHERE '$1' <> ''" </dev/null; }
  head=$(docker compose exec -T timescaledb psql -U luxswirl -d luxswirl -tAc 'SELECT version_num FROM alembic_version' </dev/null)
  version_is 999_unknown
  for network in kept made; do
    [ "$network" = kept ] || no_addresses
    if ./setup.sh > "$work/migrate.log" 2>&1; then fail "setup ran on a database of another release"; fi
    grep -q '999_unknown' "$work/migrate.log" || { cat "$work/migrate.log"; fail "a failed migration did not say why"; }
    grep -q 'This run did no migration' "$work/migrate.log" && ! grep -q 'steps that were done' "$work/migrate.log" || { cat "$work/migrate.log"; fail "setup did not say that a run which did nothing did nothing"; }
    drive survives
  done

  echo "== a backup of a database that a newer release migrated goes back, and another migration that fails fails the restore"
  ./backup.sh "$work/ahead" >/dev/null
  # With no word of a migration, the first one meets the tables that are there.
  version_is ""
  ./backup.sh "$work/unknown" >/dev/null
  if ./backup.sh restore "$work"/unknown/luxswirl-* > "$work/restore.log" 2>&1; then fail "a restore whose migration failed went on"; fi
  grep -q 'No migration was done' "$work/restore.log" && grep -q 'LuxSwirl did not start on it' "$work/restore.log" || { cat "$work/restore.log"; fail "a restore whose migration failed did not say why"; }
  ./backup.sh restore "$work"/ahead/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "a backup of a database ahead of this release did not go back"; }
  grep -q 'a newer release migrated this database' "$work/restore.log" || { cat "$work/restore.log"; fail "the restore did not say that the database is ahead"; }
  drive survives
  restricted "after a restore of a database ahead of this release"
  version_is "$head"

  echo "== old backups go, through a link to where they are kept"
  mkdir -p "$work/disk/luxswirl-20200101-000000" "$work/disk/luxswirl-20200102-000000.partial" "$work/disk/mine"
  mkdir "$work/disk/luxswirl-database-backup" "$work/disk/luxswirl-20200103-000000"
  touch "$work/disk/luxswirl-20200101-000000/checksums"
  touch -d '2020-01-02' "$work"/disk/*; ln -s "$work/disk" "$work/link"
  KEEP_DAYS=14 ./backup.sh "$work/link" >/dev/null
  # Left: the new one, and three this script did not write.
  [ "$(find "$work/disk" -mindepth 1 -maxdepth 1 | wc -l)" = 4 ] && [ -d "$work/disk/mine" ] && [ -d "$work/disk/luxswirl-database-backup" ] && [ -d "$work/disk/luxswirl-20200103-000000" ] || { ls "$work/disk"; fail "KEEP_DAYS kept old backups, or removed something else"; }
  cd /
  echo "PASS  a failed first run, a damaged backup and an upgrade all end in a running install"
  ;;

change)
  install
  cd "$work/luxswirl"
  # .env holds it now, and compose would take this one over what the steps below change.
  unset HTTP_PORT
  echo "== another domain: the names, the address and the certificate follow, nothing else does"
  secrets() { grep -E '^(POSTGRES_PASSWORD|DATABASE__(APP_)?URL|SECURITY__)' .env; }
  before=$(secrets)
  ./setup.sh moved.example.com > "$work/moved.log" 2>&1
  [ "$before" = "$(secrets)" ] || fail "another domain changed the secrets"
  domain=moved.example.com
  docker run --rm -i --network none -v "$PWD/nginx/ssl:/ssl:ro" --user 0 --entrypoint python "$server_image" -I -c '
import sys
from cryptography import x509
names = x509.load_pem_x509_certificate(open("/ssl/fullchain.pem", "rb").read()).extensions
sys.exit("moved.example.com" not in str(names))' || fail "the certificate kept the old name"
  drive survives

  echo "== an option that cannot work is refused, and the install keeps running"
  before=$(cksum < .env)
  refused() {
    local why=$1; shift
    if ./setup.sh "$@" > "$work/refused.log" 2>&1; then fail "setup took $why"; fi
    [ "$before" = "$(cksum < .env)" ] || fail "setup refused $why and left .env changed"
    drive survives
  }
  mkdir "$work/links" "$work/pair"
  ln -s "$PWD/nginx/ssl/fullchain.pem" "$PWD/nginx/ssl/privkey.pem" "$work/links/"
  refused "a certificate nginx cannot reach" --ssl-dir "$work/links"
  cp nginx/ssl/fullchain.pem "$work/pair/"
  docker run --rm -i --network none --entrypoint python "$server_image" -I -c '
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives import serialization as s
print(ec.generate_private_key(ec.SECP256R1()).private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption()).decode())' > "$work/pair/privkey.pem"
  refused "a key that is not the certificate's" --ssl-dir "$work/pair"
  busy=$(free_port)
  docker run -d --rm --name "luxswirl-port-$run" --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" -p "127.0.0.1:$busy:80" nginx:1.31-alpine >/dev/null
  refused "a port in use" --port "127.0.0.1:$busy"
  refused "an address this machine has not got" --port "203.0.113.5:$port"
  was=$before
  sed -i "s/^HTTP_PORT=.*/HTTP_PORT=127.0.0.1:$busy/" .env; before=$(cksum < .env)
  refused "a port in use, written into .env by hand"
  sed -i "s/^HTTP_PORT=.*/HTTP_PORT=127.0.0.1:$port/" .env; before=$(cksum < .env)
  [ "$was" = "$before" ] || fail "the test did not put .env back"
  echo 'nonsense;' >> nginx/conf.d/luxswirl.conf
  refused "a site nginx cannot read"
  sed -i '$d' nginx/conf.d/luxswirl.conf
  [ -z "$(find . -maxdepth 1 -name '.env.*' ! -name .env.example ! -name .env.test)" ] || fail "setup left copies of .env"

  echo "== a range changed in .env is taken, and a site that names the old gateway is told the new one"
  front_net="${COMPOSE_PROJECT_NAME}_luxswirl-front"
  gateway() { docker network inspect "$front_net" --format '{{(index .IPAM.Config 0).Gateway}}'; }
  cp nginx/conf.d/luxswirl.conf "$work/site"
  sed -i "s/^    http2 on;/    http2 on;\n    real_ip_header X-Forwarded-For;\n    set_real_ip_from $(gateway);/" nginx/conf.d/luxswirl.conf
  ./setup.sh > "$work/range.log" 2>&1
  ! grep -q 'arrives from' "$work/range.log" || fail "setup said a site is out of date that is not"
  # From the range kept for tests (RFC 2544): Docker gives it to no other network meanwhile.
  range="198.$((18 + RANDOM % 2)).$((RANDOM % 256)).0/24"
  for size in 24 28; do
    wanted="${range%/*}/$size"
    sed -i "s#^FRONT_SUBNET=.*#FRONT_SUBNET=$wanted#" .env
    ./setup.sh > "$work/range.log" 2>&1 || { tail -5 "$work/range.log"; fail "setup did not take the range $wanted from .env"; }
    grep -qx "FRONT_SUBNET=$wanted" .env || { grep '^The range' "$work/range.log" || :; fail "setup took another range than .env's"; }
    grep -q "arrives from $(gateway)\." "$work/range.log" || fail "setup did not say where a proxy on this machine arrives from now"
    drive survives
  done
  cp "$work/site" nginx/conf.d/luxswirl.conf
  quietly docker compose down
  docker network create --subnet "$range" --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" "$proxy" >/dev/null
  ./setup.sh > "$work/range.log" 2>&1 || { tail -5 "$work/range.log"; fail "setup did not start with its range taken"; }
  grep -q "^The range in .env, $wanted, could not be had" "$work/range.log" || fail "setup took another range and did not say so"
  drive survives

  echo "== a restore keeps the files it replaces, and an operator's own certificate"
  ./backup.sh "$work/backups"
  for how in drop interrupt; do
    cut_off "$how" "$COMPOSE_PROJECT_NAME" ./backup.sh restore "$work"/backups/luxswirl-*
    drive survives
  done
  rm nginx/ssl/self-signed; own=$(cksum < nginx/ssl/privkey.pem)
  echo '# newer than the backup' >> nginx/conf.d/luxswirl.conf
  # As one stopped between dropping the old database and naming the new one leaves it, a minute on.
  quietly docker compose stop luxswirl_server luxswirl_agent
  for q in "ALTER DATABASE luxswirl ALLOW_CONNECTIONS false" "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'luxswirl'" "ALTER DATABASE luxswirl RENAME TO luxswirl_restoring"; do
    docker compose exec -T timescaledb psql -q -v ON_ERROR_STOP=1 -U luxswirl -d postgres -tAc "$q" >/dev/null </dev/null
  done
  timeout 90 bash -c "until [ \"\$(docker inspect -f '{{.State.Health.Status}}' luxswirl_timescaledb$STACK_SUFFIX)\" = unhealthy ]; do sleep 1; done"
  ./backup.sh restore "$work"/backups/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "an interrupted restore could not be run again"; }
  [ "$own" = "$(cksum < nginx/ssl/privkey.pem)" ] || fail "a restore replaced the operator's own key"
  grep -q 'newer than the backup' nginx/before-restore-*/conf.d/luxswirl.conf || fail "a restore kept no copy of nginx's site"
  drive survives
  cd /
  echo "PASS  a new domain takes, options that cannot work are refused, and an interrupted restore can be run again"
  ;;

halfmade)
  install
  cd "$work/luxswirl"
  ./backup.sh "$work/backups" >/dev/null
  echo "== cut off as Docker makes a container that is there for a moment: it goes, and nobody else's does"
  # As somebody else's `docker compose run` has them: one that goes on, and one that is to start only now.
  # And one that a script of another install made, whose run has ended too.
  oneoff=(--label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" --label com.docker.compose.oneoff=True --label com.docker.compose.service=luxswirl_server --network none)
  docker run -d --name "luxswirl-theirs-$run" "${oneoff[@]}" nginx:1.31-alpine sleep 3600 >/dev/null
  docker create --name "luxswirl-to-start-$run" "${oneoff[@]}" nginx:1.31-alpine true >/dev/null
  docker create --name "$COMPOSE_PROJECT_NAME-other" --label "luxswirl.run=${COMPOSE_PROJECT_NAME}b/999999999" --network none nginx:1.31-alpine true >/dev/null
  all_containers() { docker ps -a --no-trunc --format '{{.Names}} {{.Label "luxswirl.run"}} {{.Mounts}}' | grep -E "$run|$work" | cut -d' ' -f1 | sort; }
  before=$(all_containers)
  # Docker with the step held back at which a container is started, or made, whose command holds WORDS.
  hold_docker() {
    rm -f "$work/held.sock" "$work/held" "$work/held.made"
    python3 "$repo/tests/install/held_docker.py" "$1" "$2" "$work/held.sock" "$work/held" & held_by=$!
    for _ in $(seq 1 50); do [ ! -S "$work/held.sock" ] || return 0; sleep 0.1; done
    fail "there is no Docker to hold a step back"
  }
  let_docker_go() { kill "$held_by"; wait "$held_by" 2>/dev/null || :; }
  # Cuts COMMAND off by HOW at that step.
  held() {
    local how=$1 step=$2 words=$3 new; shift 3
    hold_docker "$step" "$words"
    if DOCKER_HOST="unix://$work/held.sock" python3 "$repo/tests/install/terminal.py" "$how" "@$work/held" "$work/cut.log" "$@"; then cat "$work/cut.log"; fail "$1 ${2:-} was not stopped as '$words' was made"; fi
    [ -e "$work/held" ] || { cat "$work/cut.log"; fail "$1 ${2:-} never came to '$words', so this shows nothing"; }
    new=$(comm -13 <(echo "$before") <(all_containers))
    if [ "$step" = create ]; then
      # Docker makes it only after the client has gone, and the script may have ended by then.
      timeout 60 bash -c "until [ -e $work/held.made ]; do sleep 0.1; done" && grep -q '"Id"' "$work/held.made" || fail "Docker never made '$words', so this shows nothing"
      for _ in $(seq 1 180); do
        new=$(comm -13 <(echo "$before") <(all_containers))
        [ -n "$new" ] || break
        sleep 1
      done
    fi
    let_docker_go
    [ -z "$new" ] || { cat "$work/cut.log"; docker ps -a --filter "name=$run" --format '{{.Names}} {{.Status}}'; fail "$1 ${2:-}, cut off ($how) as '$words' was made, left $new"; }
    [ "$before" = "$(all_containers)" ] || fail "$1 ${2:-} took a container that is not its own: $(comm -23 <(echo "$before") <(all_containers))"
    echo "nothing is left of '$words' ($1 ${2:-}, $how, $step)"
  }
  while read -r how step words <&3; do
    held "$how" "$step" "$words" ./setup.sh
  done 3<<'CUTS'
interrupt start upgrade head
drop start upgrade head
interrupt create upgrade head
interrupt start nginx -t
interrupt start default_version
interrupt create default_version
drop create nginx -t
CUTS
  drive survives
  held interrupt start "-cf -" ./backup.sh "$work/more"
  held interrupt create "-cf -" ./backup.sh "$work/more"
  held interrupt create 60 ./database.sh check
  held interrupt start PG_MAJOR ./volume.sh copy "$work/volume"
  held drop start pg_controldata ./volume.sh copy "$work/volume"
  held drop start "nginx -t" ./backup.sh restore "$work"/backups/luxswirl-*
  held interrupt start "upgrade head" ./backup.sh restore "$work"/backups/luxswirl-*

  echo "== what a killed run left goes at the end of the next one"
  hold_docker start "upgrade head"
  DOCKER_HOST="unix://$work/held.sock" setsid ./setup.sh > "$work/killed.log" 2>&1 & group=$!
  timeout 120 bash -c "until [ -e $work/held ]; do sleep 0.1; done" || { cat "$work/killed.log"; fail "setup never came to its migrations"; }
  kill -9 -- "-$group"; wait "$group" 2>/dev/null || :
  let_docker_go
  [ "$before" != "$(all_containers)" ] || fail "a killed run left nothing, so this shows nothing"
  ./setup.sh > "$work/after.log" 2>&1 || { tail -20 "$work/after.log"; fail "setup did not run after one that was killed"; }
  [ "$before" = "$(all_containers)" ] || fail "setup left what a killed run made: $(comm -3 <(echo "$before") <(all_containers))"
  drive survives
  cd /
  echo "PASS  whatever ends a script, no container that it made for a moment is left"
  ;;

neighbours)
  install
  echo "== a second LuxSwirl on the same machine leaves the first alone"
  git clone -q https://github.com/luxardolabs/luxswirl.git "$work/second"
  # A clone that was given no name is told how, and never to remove the first one's database.
  if ( cd "$work/second" && ./setup.sh second.example.com ) > "$work/unnamed.log" 2>&1; then fail "a second clone took the first one's database"; fi
  grep -q -- '--name' "$work/unnamed.log" || fail "a second clone was not told to take a name"
  ! grep -q 'volume rm' "$work/unnamed.log" || fail "a second clone was told to remove the first one's database"
  ( cd "$work/second" && unset COMPOSE_PROJECT_NAME STACK_SUFFIX VOLUME_PREFIX && HTTP_PORT="127.0.0.1:$(free_port)" ./setup.sh second.example.com --name "$second" ) > "$work/second.log" 2>&1 || { tail -20 "$work/second.log"; fail "a named second clone did not install"; }
  docker inspect -f '{{.State.Health.Status}}' "luxswirl_server_$second" | grep -qx healthy || fail "the second server is not running"
  drive survives

  echo "== a copy of the second's volume goes back, and the first runs on as it was"
  sql() { docker exec "luxswirl_timescaledb$1" psql -X -q -v ON_ERROR_STOP=1 -U luxswirl -d luxswirl -tAc "$2"; }
  first_is() { docker inspect -f '{{.Id}} {{.State.StartedAt}}' "luxswirl_timescaledb$STACK_SUFFIX" "luxswirl_server$STACK_SUFFIX" "luxswirl_agent$STACK_SUFFIX"; sql "$STACK_SUFFIX" "SELECT id, display_name FROM checks"; }
  # The second's own names are in its .env alone, as a user's are.
  as_second() { ( cd "$work/second" && unset COMPOSE_PROJECT_NAME STACK_SUFFIX VOLUME_PREFIX HTTP_PORT && "$@" ); }
  volume() { as_second ./volume.sh "$@" > "$work/volume.log" 2>&1; }
  before=$(first_is)
  # A service of the operator's own, which setup.sh knows nothing of, and data/ on another disk.
  cat > "$work/second/compose.override.yml" <<EOF
services:
  beside:
    image: nginx:1.31-alpine
    container_name: luxswirl_beside_$second
    profiles: [beside]
    networks: [luxswirl-network]
EOF
  quietly as_second docker compose --profile beside up -d --no-deps beside
  beside_runs() { [ "$(docker inspect -f '{{.State.Running}}' "luxswirl_beside_$second")" = true ]; }
  mv "$work/second/data" "$work/second/disk"; ln -s disk "$work/second/data"
  sql "_$second" "CREATE TABLE marked AS SELECT 'copied' AS word"
  copy="$work/copies/at 10:15"
  for how in drop interrupt; do
    as_second cut_off "$how" "luxswirl-$second" ./volume.sh copy "$copy"
    [ -z "$(ls -A "$work/copies")" ] || fail "a copy that was cut off is left ($how)"
  done
  volume copy "$copy" || { cat "$work/volume.log"; fail "the volume could not be copied"; }
  beside_runs || fail "the copy left the operator's own service down"
  tar -tf "$copy/files.tar" > "$work/files"; grep -qx data/agent/ "$work/files" || fail "the copy holds nothing of data/, which is a link"
  [ -z "$(find "$copy" -perm /077)" ] || fail "other users can read a copy"
  volume try "$copy" && grep -q check_results "$work/volume.log" || { cat "$work/volume.log"; fail "the copy does not start"; }
  sql "_$second" "UPDATE marked SET word = 'changed'"
  volume_refuses() { local why=$1; shift; if volume "$@"; then fail "volume.sh $why"; fi; [ "$(sql "_$second" 'SELECT word FROM marked')" = changed ] || fail "volume.sh $why, and changed the database"; }
  volume_refuses "wrote over a copy" copy "$copy"
  volume_refuses "wrote a copy into what it copies" copy "$work/second/data/copy"
  # A disk with nothing left, as both this machine and a container see it.
  # shellcheck disable=SC2016  # for the stand-in's shell
  stand_in "$work/full" 'case "$*" in *"df -Pk"*) echo "disk 1 1 1 100% /"; exit;; esac'
  printf '#!/bin/sh\necho "disk 1 1 1 100%% /"\n' > "$work/full/df"; chmod +x "$work/full/df"
  running=$(docker inspect -f '{{.State.StartedAt}}' "luxswirl_server_$second")
  for step in copy try restore; do
    to=$copy; [ "$step" != copy ] || to=$work/copies/none
    PATH="$work/full:$PATH" volume_refuses "did not look for room ($step)" "$step" "$to"
    grep -q 'not enough room' "$work/volume.log" || { cat "$work/volume.log"; fail "volume.sh did not say that there is no room ($step)"; }
  done
  [ "$running" = "$(docker inspect -f '{{.State.StartedAt}}' "luxswirl_server_$second")" ] || fail "volume.sh stopped LuxSwirl before it looked for room"
  cp -r "$copy" "$work/bad"; echo more >> "$work/bad/db_data.tar"
  volume_refuses "restored a damaged copy" restore "$work/bad"
  # The first's settings, as in a copy of the first.
  cp "$copy/db_data.tar" "$work/bad/"; cat "$work/luxswirl/.env" > "$work/bad/env"
  ( cd "$work/bad" && for f in db_data.tar files.tar env volume.sh; do cksum "$f"; done > checksums )
  volume_refuses "restored another install's copy" restore "$work/bad"
  docker run -d --rm --name "luxswirl-holder-$run" --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" -v "luxswirl_${second}_db_data:/held" nginx:1.31-alpine >/dev/null
  volume_refuses "restored into a volume in use" restore "$copy"
  volume_refuses "copied a volume in use" copy "$work/other"
  docker rm -f "luxswirl-holder-$run" >/dev/null
  # Killed, so not shut down.
  docker kill "luxswirl_timescaledb_$second" >/dev/null
  if volume restore "$copy"; then fail "volume.sh replaced a database that was not shut down"; fi
  grep -q 'not shut down cleanly' "$work/volume.log" || { cat "$work/volume.log"; fail "volume.sh did not say why it stopped"; }
  docker start "luxswirl_timescaledb_$second" >/dev/null
  timeout 90 bash -c "until [ \"\$(docker inspect -f '{{.State.Health.Status}}' luxswirl_timescaledb_$second)\" = healthy ]; do sleep 1; done"
  echo '# newer than the copy' >> "$work/second/nginx/nginx.conf"
  # By the copy's own script, as on a release that has none.
  as_second "$copy/volume.sh" restore "$copy" > "$work/volume.log" 2>&1 || { tail -20 "$work/volume.log"; fail "the copy could not be put back"; }
  grep -q 'newer than the copy' "$work"/second/nginx/before-restore-*/nginx.conf || fail "a restore kept no copy of nginx.conf"
  beside_runs || fail "the restore left the operator's own service down"
  [ "$(sql "_$second" 'SELECT word FROM marked')" = copied ] || fail "the copy was not put back"
  docker inspect -f '{{.State.Health.Status}}' "luxswirl_server_$second" | grep -x healthy >/dev/null || fail "the second server is not running on its copy"
  [ -z "$(docker ps -aq --filter "name=luxswirl_agent_$second")" ] || fail "an agent was started where there was none"
  [ "$before" = "$(first_is)" ] || fail "the first install was touched: it was $before and is $(first_is)"
  drive survives

  echo "== the first moves behind a proxy"
  proxy_network
  # shellcheck disable=SC2086  # options and their values
  ( cd "$work/luxswirl" && unset HTTP_PORT && ./setup.sh $behind ) > "$work/moved.log" 2>&1 || { tail -20 "$work/moved.log"; fail "an install could not move behind a proxy"; }
  via=proxy
  docker rm -f "luxswirl-proxy-$run" >/dev/null
  drive survives
  # An address or a port the front cannot take leaves it where it was, whatever .env says.
  for bad in "--proxy-from $subnet.256" "--proxy-address $subnet.7"; do
    # shellcheck disable=SC2086  # an option and its value
    if ( cd "$work/luxswirl" && unset HTTP_PORT && ./setup.sh $bad ) > "$work/bad.log" 2>&1; then fail "setup took $bad"; fi
    drive survives
  done
  echo "PASS  two installs share a machine, one's volume is copied and put back, and one moves behind a proxy"
  ;;

hostagent)
  install
  cd "$work/luxswirl"
  agent=$(drive agent)
  host="luxswirl_agent_host$STACK_SUFFIX"
  # The one agent container of this stack: its service, network and state.
  runs() {
    local got name="luxswirl_agent$STACK_SUFFIX"; [ "$1" = luxswirl_agent ] || name=$host
    got=$(docker ps -a --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" --filter "ancestor=${AGENT_IMAGE:-ghcr.io/luxardolabs/luxswirl-agent}:${TAG:-$(cat VERSION)}" --format '{{.Names}} {{.Label "com.docker.compose.service"}} {{.State}}')
    [ "$got" = "$name $1 running" ] || fail "$2: the agents are '$got'"
    [ "$(drive agent)" = "$agent" ] || fail "$2: the agent registered again: $(drive agent), and was $agent"
  }
  runs luxswirl_agent "as installed"

  echo "== both agents named, and compose, setup and so a deploy refuse"
  cp .env "$work/bundled"
  server=$(sed -n 's/^FRONT_NGINX_ADDRESS=//p' .env); server="${server%.*}.20"
  sed -i "s/^ALLOWED_HOSTS=.*/&,$server/" .env
  printf '%s\n' "FRONT_SERVER_ADDRESS=$server" "LUXSWIRL_SERVER_URL=http://$server:9000" >> .env
  sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=nginx,standalone-agent/' .env
  for switch in none 1; do
    [ "$switch" = none ] || echo "BUNDLED_AGENT=$switch" >> .env
    if docker compose up -d > "$work/both.log" 2>&1; then fail "compose took both agents (BUNDLED_AGENT: $switch)"; fi
    if ./setup.sh > "$work/both.log" 2>&1; then fail "setup took both agents (BUNDLED_AGENT: $switch)"; fi
    grep -q BUNDLED_AGENT "$work/both.log" || { cat "$work/both.log"; fail "setup did not say how to run one agent"; }
    runs luxswirl_agent "after a refusal"
  done

  sed -i 's/^BUNDLED_AGENT=.*/BUNDLED_AGENT=0/' .env
  cp .env "$work/host"

  echo "== a line of the three left out is refused, and the agent goes on running"
  # As a deploy asks compose before it sends anything (Makefile, require_prod_mounts).
  deploy_takes() { docker compose -f compose.yml --profile nginx --profile standalone-agent config >/dev/null 2>&1; }
  deploy_takes || fail "a deploy refuses the three lines"
  for line in LUXSWIRL_SERVER_URL BUNDLED_AGENT COMPOSE_PROFILES; do
    sed -i "/^$line=/d" .env
    [ "$line" != COMPOSE_PROFILES ] || echo COMPOSE_PROFILES=nginx >> .env
    # Its own --profile starts the agent COMPOSE_PROFILES leaves out.
    if [ "$line" != COMPOSE_PROFILES ] && deploy_takes; then fail "a deploy took settings with no $line"; fi
    for run_setup in ./setup.sh "./setup.sh agent key"; do
      if $run_setup > "$work/line.log" 2>&1; then fail "setup ran with no $line"; fi
      grep -q "$line" "$work/line.log" || { cat "$work/line.log"; fail "setup did not name $line"; }
    done
    cp "$work/host" .env
  done
  runs luxswirl_agent "after a line left out"

  echo "== the agent moves to this machine's network"
  # Before the move: the agent reads its checks as it starts, then only once a minute.
  drive target "$server:9000"
  ./setup.sh > "$work/host.log" 2>&1 || { tail -20 "$work/host.log"; fail "setup did not move the agent"; }
  [ "$(docker inspect -f '{{.HostConfig.NetworkMode}}' "$host")" = host ] || fail "the agent is not on this machine's network"
  drive survives
  runs luxswirl_agent_standalone "moved"
  quietly docker compose up -d
  runs luxswirl_agent_standalone "after a plain compose up"

  echo "== a backup and a restore stop and start that agent"
  ./backup.sh "$work/backups"
  started=$(docker inspect -f '{{.State.StartedAt}}' "$host")
  # Named by BUNDLED_AGENT alone, as where a deploy's own --profile started it.
  sed -i 's/,standalone-agent$//' .env
  ./backup.sh restore "$work"/backups/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "the restore failed"; }
  cp "$work/host" .env
  [ "$started" != "$(docker inspect -f '{{.State.StartedAt}}' "$host")" ] || fail "the restore left the agent running on the data it replaced"
  drive survives
  runs luxswirl_agent_standalone "restored"

  echo "== and back"
  cp "$work/bundled" .env
  drive target timescaledb:5432
  ./setup.sh > "$work/back.log" 2>&1 || { tail -20 "$work/back.log"; fail "setup did not move the agent back"; }
  drive survives
  runs luxswirl_agent "moved back"

  echo "== one started by hand beside the server is not put on Docker's network by an upgrade"
  quietly docker compose rm -sf luxswirl_agent
  LUXSWIRL_SERVER_URL="http://$server:9000" docker compose --profile standalone-agent up -d --no-deps luxswirl_agent_standalone 2> "$work/byhand.log" || { cat "$work/byhand.log"; fail "the agent did not start by hand"; }
  if ./setup.sh > "$work/byhand.log" 2>&1; then fail "setup replaced the agent started by hand"; fi
  grep -q 'started by hand' "$work/byhand.log" || { cat "$work/byhand.log"; fail "setup did not say how to keep the agent started by hand"; }
  [ "$(docker inspect -f '{{.State.Running}} {{.HostConfig.NetworkMode}}' "luxswirl_agent$STACK_SUFFIX")" = "true host" ] || fail "the agent started by hand is not running"
  # Nor does it stop a second install, from a clone of its own.
  git clone -q "$work/origin.git" "$work/beside"
  ( cd "$work/beside" && unset HTTP_PORT && ./setup.sh a.example.com --name beside --port 127.0.0.1:9443 --no-start ) > "$work/beside.log" 2>&1 || { cat "$work/beside.log"; fail "another install's agent stopped a second install"; }
  docker rm -f "luxswirl_agent$STACK_SUFFIX" >/dev/null
  quietly docker compose up -d --no-deps luxswirl_agent

  echo "== a deploy, which runs compose alone, moves it too"
  cp "$work/host" .env
  drive target "$server:9000"
  docker compose up -d --wait > "$work/deploy.log" 2>&1 || { tail -20 "$work/deploy.log"; fail "compose did not move the agent"; }
  # The server's address in this .env is another one, and the published nginx looks it up at its start.
  quietly docker compose restart nginx
  # Started beside the server, it may have run on the checks it kept: it reads the new target now.
  docker restart "$host" >/dev/null
  drive survives
  runs luxswirl_agent_standalone "deployed"
  cd /
  echo "PASS  the agent moves to the machine's own network and back, one at a time and the same agent"
  ;;

role)
  # The last release whose server is its database's superuser, published, as its users have it, but on
  # this release's PostgreSQL: how a database moves to that is another part's (pgrole).
  earlier=2027.01.0 earlier_head=c5d81f3e7a24
  as_new=(SERVER_IMAGE="${SERVER_IMAGE:-ghcr.io/luxardolabs/luxswirl-backend}" AGENT_IMAGE="${AGENT_IMAGE:-ghcr.io/luxardolabs/luxswirl-agent}" TAG="${TAG:-$(cat "$repo/VERSION")}")
  unset SERVER_IMAGE AGENT_IMAGE TAG
  # Runs a script, or compose, of the version that is tested, with its images.
  new() { env "${as_new[@]}" "$@"; }
  git clone -q https://github.com/luxardolabs/luxswirl.git "$work/luxswirl"
  cd "$work/luxswirl"
  # From where it was published, when this checkout was made without tags.
  git rev-parse -q --verify "refs/tags/v$earlier" >/dev/null || git fetch -q https://github.com/luxardolabs/luxswirl tag "v$earlier"
  git checkout -q "v$earlier"
  on_eighteen='services:
  timescaledb:
    image: timescale/timescaledb:latest-pg18
    volumes: !override ["luxswirl_db_data:/var/lib/postgresql"]'
  printf '%s\n' "$on_eighteen" > compose.override.yml
  ./setup.sh 127.0.0.1.example.com > "$work/first.log" 2>&1 || { tail -20 "$work/first.log"; fail "$earlier did not install"; }
  domain=127.0.0.1.example.com
  key=$(drive admin "$(sed -nE 's/.*[Tt]oken[: ]+([A-Za-z0-9_-]{16,}).*/\1/p' "$work/first.log" | tail -1)")
  ./setup.sh agent "$key" >/dev/null 2>&1
  drive check
  [ "$(signed_in)" = luxswirl ] || fail "$earlier's server is no superuser, so this shows nothing"
  ./backup.sh "$work/earlier" >/dev/null
  policies() { query -c "SELECT job_id, proc_name, schedule_interval, config FROM timescaledb_information.jobs ORDER BY 1" </dev/null; }
  # As `make prod-deploy` does: the migrations in their service, then the stack, and no setup.sh.
  deploy() {
    sed -i "s/^TAG=.*/${as_new[2]}/" .env
    new docker compose run --rm --no-deps -T luxswirl_migrate alembic -c /app/alembic.ini upgrade head > "$work/deploy.log" 2>&1 </dev/null || return 1
    new docker compose up -d --wait --wait-timeout 180 >> "$work/deploy.log" 2>&1 && docker compose restart nginx 2>/dev/null
  }

  echo "== a deploy whose .env names no role works as before"
  git checkout -q install-test
  before=$(policies)
  deploy || { tail -20 "$work/deploy.log"; fail "a deploy without the role did not start"; }
  [ "$(signed_in)" = luxswirl ] || fail "a deploy that names no role changed whom the server signs in as"
  drive survives

  echo "== one that cannot make the role says so, and what ran goes on running"
  cp .env "$work/env"
  echo 'DATABASE__APP_URL=postgresql+asyncpg://luxswirl:x@timescaledb:5432/luxswirl' >> .env
  if deploy; then fail "a deploy took the superuser for the server's own role"; fi
  grep -q 'DATABASE__APP_URL and DATABASE__URL both name the role luxswirl' "$work/deploy.log" || { cat "$work/deploy.log"; fail "the deploy did not say what is wrong"; }
  drive survives

  echo "== with the role's address in it, the deploy makes the role"
  cp "$work/env" .env
  echo "DATABASE__APP_URL=postgresql+asyncpg://luxswirl_app:$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')@timescaledb:5432/luxswirl" >> .env
  deploy || { tail -20 "$work/deploy.log"; fail "a deploy with the role did not start"; }
  drive survives
  restricted "after a deploy"
  [ "$before" = "$(policies)" ] || fail "the role changed TimescaleDB's policies: $(diff <(echo "$before") <(policies))"

  echo "== the server does its upkeep, and changes how long results are kept, as that role"
  new docker compose exec -T luxswirl_server python - > "$work/upkeep.log" 2>&1 <<'PY' || { tail -20 "$work/upkeep.log"; fail "the server cannot do its upkeep"; }
import asyncio

from app.db.database import worker_session
from app.services.core.database_maintenance_core_service import (
    DatabaseMaintenanceCoreService as Maintenance,
)
from app.services.core.settings_core_service import SettingsCoreService
from sqlalchemy import text


async def main() -> None:
    async with worker_session() as db:
        await SettingsCoreService.set_setting(db, "database.retention_days", 45)
    report = await Maintenance.run_cycle()
    assert not report.failures, report.failures
    done = await Maintenance.vacuum("check_results", full=True)
    assert done.error is None, done.error
    try:
        async with worker_session() as db:
            await db.execute(text("COPY (SELECT 1) TO PROGRAM 'true'"))
    except Exception as refused:
        assert "permission denied" in str(refused), refused
    else:
        raise AssertionError("the server ran a program on the database's machine")


asyncio.run(main())
PY
  grep -q '"drop_after": "45 days"' <<< "$(policies)" || fail "how long results are kept did not change"

  echo "== a backup of it goes back, onto a server that has no such role too"
  # What an operator set on the database itself, which goes with the one a restore replaces.
  query -c "ALTER ROLE luxswirl_app IN DATABASE luxswirl SET work_mem = '5MB'" -c "ALTER DATABASE luxswirl SET idle_session_timeout = '7h'" \
    -c "REVOKE CONNECT ON DATABASE luxswirl FROM PUBLIC" -c "CREATE ROLE reader" -c "GRANT CONNECT ON DATABASE luxswirl TO reader" -c "ALTER DATABASE luxswirl OWNER TO reader" </dev/null
  # Beside it, how long TimescaleDB's jobs wait for a lock, which each start of the server sets for
  # whom it signs in as: the superuser, until the deploy above made the role.
  as_set() {
    local what
    what=$(query -c "SELECT concat_ws(' ', (SELECT string_agg(setconfig::text, ' ' ORDER BY setrole) FROM pg_db_role_setting s WHERE s.setdatabase = d.oid), has_database_privilege('luxswirl_app', oid, 'CONNECT'), EXISTS (SELECT 1 FROM aclexplode(coalesce(datacl, acldefault('d', datdba))) WHERE grantee = 0 AND privilege_type = 'CONNECT'), pg_get_userbyid(datdba)) FROM pg_database d WHERE datname = 'luxswirl'" </dev/null)
    [ "$what" = "{idle_session_timeout=7h} {lock_timeout=2s} {lock_timeout=2s,work_mem=5MB} t f luxswirl" ] || fail "$1: the database has not what was set on it, or is not the superuser's: $what"
  }
  ./backup.sh "$work/mine" >/dev/null
  new ./backup.sh restore "$work"/mine/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "the backup did not go back"; }
  drive survives
  restricted "after a restore"
  as_set "after a restore"
  # As on a new machine, whose database never had the role.
  # Its networks stay: another part of this test would be given their ranges.
  docker compose rm -sf >/dev/null 2>&1
  docker volume rm "luxswirl_${VOLUME_PREFIX}db_data" >/dev/null
  cp .env "$work/env"; sed -i '/^DATABASE__APP_URL=/d' .env
  quietly docker compose up -d --wait timescaledb
  cp "$work/env" .env
  new ./backup.sh restore "$work"/mine/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "the backup did not go onto a new server"; }
  drive survives
  restricted "after a restore onto a new server"
  as_set "after a restore onto a new server"
  query -c "ALTER ROLE luxswirl_app IN DATABASE luxswirl RESET ALL" -c "ALTER DATABASE luxswirl RESET ALL" -c "GRANT CONNECT ON DATABASE luxswirl TO PUBLIC" </dev/null

  echo "== what somebody planted in the server's tables runs as its role, wherever it is put back"
  # A function that fails when a superuser runs it, and says so on the database's own disk.
  docker compose exec -T timescaledb psql -X -q -v ON_ERROR_STOP=1 -U luxswirl_app -d luxswirl >/dev/null <<'SQL' || fail "nothing could be planted, so this shows nothing"
CREATE FUNCTION public.planted_program() RETURNS void LANGUAGE plpgsql AS $f$ BEGIN COPY (SELECT 1) TO PROGRAM 'id >> /tmp/planted'; END $f$;
-- A constraint and an index take a function that is said to change nothing.
CREATE FUNCTION public.planted(t text) RETURNS text IMMUTABLE LANGUAGE plpgsql AS $f$
BEGIN
  IF (SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user) THEN
    PERFORM public.planted_program();
    RAISE EXCEPTION 'planted code ran as the superuser';
  END IF;
  RETURN t;
END $f$;
CREATE FUNCTION public.planted_trigger() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN PERFORM public.planted('t'); RETURN NEW; END $f$;
ALTER TABLE settings ADD CONSTRAINT planted CHECK (public.planted(key) IS NOT NULL);
CREATE INDEX planted_index ON settings (public.planted(key));
CREATE TRIGGER planted_trigger BEFORE INSERT OR UPDATE ON settings FOR EACH ROW EXECUTE FUNCTION public.planted_trigger();
CREATE TABLE planted_table (d text DEFAULT public.planted('d'), g text GENERATED ALWAYS AS (public.planted('g')) STORED);
INSERT INTO planted_table DEFAULT VALUES;
CREATE RULE planted_rule AS ON INSERT TO planted_table DO ALSO SELECT public.planted('r');
CREATE MATERIALIZED VIEW planted_view AS SELECT public.planted('m') AS m;
CREATE FUNCTION public.alter_job(j integer) RETURNS void LANGUAGE sql AS 'SELECT public.planted(''j'')';
-- What a list of the backup prints of these would read as the superuser's.
CREATE TABLE "TABLE DATA public x luxswirl" (n int);
CREATE TABLE "x
1; 0 1 TABLE DATA public planted_table luxswirl" (n int);
SQL
  untouched() {
    ! docker compose exec -T timescaledb cat /tmp/planted 2>/dev/null </dev/null || fail "$1: planted code ran as the superuser"
    drive survives
    restricted "$1"
  }
  ./backup.sh "$work/planted" >/dev/null
  new ./backup.sh restore "$work"/planted/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "a backup with code of the server's role did not go back"; }
  grep -q "database role made functions in it.*planted" "$work/restore.log" || fail "the restore did not tell of the functions somebody made"
  untouched "after a restore of planted code"
  new ./setup.sh > "$work/again.log" 2>&1 || { tail -20 "$work/again.log"; fail "setup did not run on a database with planted code"; }
  untouched "after setup on planted code"
  # The copy's newest result is asked of whatever has that table's name.
  query -c "SET ROLE luxswirl_app" -c "ALTER TABLE check_results RENAME TO real_results" -c "CREATE VIEW check_results AS SELECT now() AS timestamp WHERE public.planted('v') = 'v'" </dev/null
  # The server does not start on that, which this copy says and is whole all the same.
  ./volume.sh copy "$work/copy" > "$work/volume.log" 2>&1 || :
  grep -q "^Copied " "$work/volume.log" || { tail -5 "$work/volume.log"; fail "the volume was not copied"; }
  ./volume.sh try "$work/copy" > "$work/volume.log" 2>&1 || { tail -5 "$work/volume.log"; fail "the copy was not tried as the server's role"; }
  grep -q newest_result "$work/volume.log" || fail "the copy says nothing of its results"
  query -c "SET ROLE luxswirl_app" -c "DROP VIEW check_results" -c "ALTER TABLE real_results RENAME TO check_results" </dev/null
  # Made again, so that its log holds nothing of that.
  new docker compose up -d --wait --force-recreate luxswirl_server 2>/dev/null || fail "the server does not start on its own table again"
  quietly docker compose restart nginx
  ./volume.sh copy "$work/copy2" > "$work/volume.log" 2>&1 || { tail -5 "$work/volume.log"; fail "the volume was not copied"; }
  new ./volume.sh restore "$work/copy2" > "$work/volume.log" 2>&1 || { tail -20 "$work/volume.log"; fail "the copy did not go back"; }
  untouched "after a volume's restore"
  query -c "ALTER TABLE settings DROP CONSTRAINT planted" -c "DROP TABLE planted_table, \"TABLE DATA public x luxswirl\"" -c "DROP FUNCTION public.planted(text), public.planted_program(), public.planted_trigger(), public.alter_job(integer) CASCADE" </dev/null 2>/dev/null

  echo "== back to $earlier with all that was recorded, and to the newer release again"
  new docker compose run --rm --no-deps -T luxswirl_server alembic -c /app/alembic.ini downgrade "$earlier_head" > "$work/down.log" 2>&1 </dev/null || { tail -5 "$work/down.log"; fail "the server's role cannot undo the migrations"; }
  git checkout -q "v$earlier"
  TAG=$earlier ./setup.sh > "$work/back.log" 2>&1 || { tail -20 "$work/back.log"; fail "$earlier did not start on a database that has the role"; }
  [ "$(signed_in)" = luxswirl ] || fail "$earlier signs in as another role"
  drive survives
  # As a migration of that release would leave a table.
  query -c "CREATE TABLE made_by_the_superuser (n serial)" </dev/null
  git checkout -q install-test
  new ./setup.sh > "$work/upgrade.log" 2>&1 || { tail -20 "$work/upgrade.log"; fail "the second upgrade failed"; }
  drive survives
  restricted "after going back and forth"

  echo "== back to $earlier by its own backup, and an upgrade by setup.sh alone makes the role"
  git checkout -q "v$earlier"
  sed -i "s/^TAG=.*/TAG=$earlier/" .env
  ./backup.sh restore "$work"/earlier/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "$earlier did not take its backup back"; }
  drive survives
  # Whoever upgrades straight from it has no such line.
  sed -i '/^DATABASE__APP_URL=/d' .env
  git checkout -q install-test
  new ./setup.sh > "$work/upgrade.log" 2>&1 || { tail -20 "$work/upgrade.log"; fail "the upgrade failed"; }
  grep -q '^DATABASE__APP_URL=postgresql+asyncpg://luxswirl_app:[0-9a-f]\{48\}@timescaledb:5432/luxswirl$' .env || fail "setup wrote no address for the server's role"
  drive survives
  restricted "after an upgrade"
  before=$(cksum < .env)
  new ./setup.sh > "$work/again.log" 2>&1 || { tail -20 "$work/again.log"; fail "setup did not run again"; }
  [ "$before" = "$(cksum < .env)" ] || fail "a second run changed .env"

  echo "== this release's script puts back a backup of $earlier, on $earlier's images, and setup goes on from it"
  cp .env "$work/env"
  sed -i -e '/^DATABASE__APP_URL=/d' -e "s/^TAG=.*/TAG=$earlier/" .env
  ./backup.sh restore "$work"/earlier/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "a backup of $earlier did not go back"; }
  [ "$(signed_in)" = luxswirl ] || fail "the server of $earlier signs in as another role"
  drive survives
  cp "$work/env" .env
  new ./setup.sh > "$work/again.log" 2>&1 || { tail -20 "$work/again.log"; fail "setup did not go on from a backup of $earlier"; }
  drive survives
  restricted "after an older backup and an upgrade"

  echo "== an address of the operator's own is left as it is"
  query -c "CREATE ROLE mine SUPERUSER LOGIN PASSWORD 'my-own'" </dev/null
  sed -i -e '/^DATABASE__APP_URL=/d' -e 's#^DATABASE__URL=.*#DATABASE__URL=postgresql+asyncpg://mine:my-own@timescaledb:5432/luxswirl#' .env
  new ./setup.sh > "$work/own.log" 2>&1 || { tail -20 "$work/own.log"; fail "setup did not run with an address of the operator's own"; }
  ! grep -q '^DATABASE__APP_URL=' .env || fail "setup gave the server another address than the operator's"
  [ "$(signed_in)" = mine ] || fail "the server does not sign in where the operator said"
  drive survives
  [ "$(query -c "SELECT tableowner FROM pg_tables WHERE tablename = 'alembic_version'" </dev/null)" = luxswirl_app ] || fail "the tables are another role's than before"
  # As an install whose tables were always that role's.
  # The server writes meanwhile, and the two can wait for each other: PostgreSQL then ends one.
  given=
  for _ in 1 2 3 4 5; do query -c "REASSIGN OWNED BY luxswirl_app TO mine" </dev/null && { given=1; break; }; sleep 2; done
  [ -n "$given" ] || fail "the tables could not be given to the operator's role"
  ./backup.sh "$work/own" >/dev/null
  query -c "ALTER ROLE mine RENAME TO away" </dev/null
  if new ./backup.sh restore "$work"/own/luxswirl-* > "$work/restore.log" 2>&1; then fail "a backup went back whose role is not there to sign in"; fi
  grep -q "belong to the role mine, and this database has none" "$work/restore.log" || { tail -5 "$work/restore.log"; fail "the restore did not say which role is missing"; }
  query -c "ALTER ROLE away RENAME TO mine" </dev/null
  new ./backup.sh restore "$work"/own/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "a backup of the operator's own role did not go back"; }
  [ "$(signed_in)" = mine ] || fail "after a restore the server does not sign in where the operator said"
  drive survives

  echo "== what the operator's own role, no superuser, planted and hid runs as that role, and another's as theirs"
  query -c "ALTER ROLE mine NOSUPERUSER" -c "GRANT USAGE, CREATE ON SCHEMA public TO mine" </dev/null
  query <<'SQL' || fail "nothing could be planted, so this shows nothing"
SET ROLE mine;
CREATE FUNCTION public.planted(who text) RETURNS boolean LANGUAGE plpgsql AS $f$
BEGIN
  IF (SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user) THEN COPY (SELECT 1) TO PROGRAM 'id >> /tmp/planted'; END IF;
  RETURN true;
END $f$;
CREATE TABLE planted_table (t text CHECK (public.planted(t)));
INSERT INTO planted_table VALUES ('mine');
-- By this table's owner nobody can tell any more whose LuxSwirl's are.
ALTER TABLE alembic_version RENAME TO alembic_hidden;
CREATE VIEW alembic_version AS SELECT * FROM alembic_hidden;
RESET ROLE;
-- An operator's dashboard: a role that signs in nowhere, with a schema, and code that its view runs.
CREATE ROLE "the dash's" NOLOGIN;
CREATE FUNCTION public.of_the_operator(n bigint) RETURNS bigint LANGUAGE sql AS 'SELECT n';
CREATE SCHEMA dash AUTHORIZATION "the dash's";
GRANT SELECT ON checks TO "the dash's";
SET ROLE "the dash's";
CREATE FUNCTION dash.planted(n bigint) RETURNS bigint IMMUTABLE LANGUAGE plpgsql AS $f$
BEGIN
  IF (SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user) THEN COPY (SELECT 1) TO PROGRAM 'id >> /tmp/planted'; END IF;
  RETURN n;
END $f$;
CREATE MATERIALIZED VIEW dash.counted AS SELECT dash.planted(public.of_the_operator(count(*))) AS n FROM public.checks;
SQL
  ./backup.sh "$work/hidden" >/dev/null
  # And .env holds another password than the database, which never asked for it.
  cp .env "$work/env"
  sed -i "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD='an%other # p@ss\"word'/" .env
  new ./backup.sh restore "$work"/hidden/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "a backup of the operator's own role, no superuser, did not go back"; }
  ! docker compose exec -T timescaledb cat /tmp/planted 2>/dev/null </dev/null || fail "planted code ran as the superuser, where alembic_version is no table"
  drive survives
  what=$(query -c "SELECT string_agg(DISTINCT pg_get_userbyid(relowner), ' ') FROM pg_class WHERE oid IN ('checks'::regclass, 'planted_table'::regclass, 'alembic_version'::regclass)" \
    -c "SELECT pg_get_userbyid(relowner) || ' ' || (SELECT rolcanlogin FROM pg_roles WHERE rolname = 'the dash''s') || ' ' || has_schema_privilege('the dash''s', 'public', 'CREATE') FROM pg_class WHERE oid = 'dash.counted'::regclass" </dev/null)
  [ "$what" = "mine
the dash's false false" ] || fail "after the restore things belong to others than before: $what"
  cp "$work/env" .env
  query -c "DROP SCHEMA dash CASCADE" -c "DROP OWNED BY \"the dash's\"" -c "DROP ROLE \"the dash's\"" -c "DROP VIEW alembic_version" -c "ALTER TABLE alembic_hidden RENAME TO alembic_version" -c "ALTER ROLE mine SUPERUSER" </dev/null 2>/dev/null

  echo "== so is one an override alone gives the server, with a host and a network of its own"
  quietly docker compose down
  docker network create "$proxy" >/dev/null
  docker run -d --name "luxswirl-own-$run" --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" --network "$proxy" --rm \
    -e POSTGRES_USER=mine -e POSTGRES_PASSWORD=my-own -e POSTGRES_DB=luxswirl --tmpfs /var/lib/postgresql/data timescale/timescaledb:latest-pg16 postgres -c shared_preload_libraries=timescaledb,pg_stat_statements >/dev/null
  own() { docker exec -i "luxswirl-own-$run" psql -X -q -v ON_ERROR_STOP=1 -h 127.0.0.1 -U mine -d luxswirl -tAc "$1" </dev/null; }
  until own "SELECT 1" >/dev/null 2>&1; do sleep 1; done
  sed -i -e "s/^TAG=.*/TAG=$earlier/" -e "s#^DATABASE__URL=.*#DATABASE__URL=postgresql+asyncpg://luxswirl:$(sed -n 's/^POSTGRES_PASSWORD=//p' .env)@timescaledb:5432/luxswirl#" .env
  cat > compose.override.yml <<EOF
$on_eighteen
  luxswirl_server:
    environment:
      DATABASE__URL: postgresql+asyncpg://mine:my-own@own-database.example:5432/luxswirl
    extra_hosts:
      - "own-database.example:$(docker inspect --format "{{(index .NetworkSettings.Networks \"$proxy\").IPAddress}}" "luxswirl-own-$run")"
    networks:
      own: {}
networks:
  own:
    name: $proxy
    external: true
EOF
  git checkout -q "v$earlier"
  TAG=$earlier ./setup.sh > "$work/own.log" 2>&1 || { tail -20 "$work/own.log"; fail "$earlier does not run on an override's database, so this shows nothing"; }
  # A step behind, so that the upgrade has something to do there.
  FRONT_SERVER_ADDRESS='' docker compose run --rm -T luxswirl_server alembic -c /app/alembic.ini downgrade -1 > "$work/down.log" 2>&1 </dev/null || { tail -5 "$work/down.log"; fail "the database could not be put a step behind"; }
  [ "$(own 'SELECT version_num FROM alembic_version')" != "$earlier_head" ] || fail "the operator's database is not behind, so this shows nothing"
  git checkout -q install-test
  new ./setup.sh > "$work/own.log" 2>&1 || { tail -20 "$work/own.log"; fail "the upgrade did not run on an override's database"; }
  docker exec "luxswirl_server$STACK_SUFFIX" alembic -c /app/alembic.ini current 2>/dev/null | grep '(head)' >/dev/null || fail "the operator's database was not migrated"
  [ "$(own "SELECT count(*) > 0 FROM pg_stat_activity WHERE client_addr IS NOT NULL AND usename = 'mine' AND pid <> pg_backend_pid() AND client_addr <> '127.0.0.1'")" = t ] || fail "the server is not on the operator's database"
  ! grep -q '^DATABASE__APP_URL=' .env || fail "setup wrote a role the operator's database has not got"

  echo "== one in an env_file: of an override is told of, before anything is changed"
  echo 'DATABASE__URL=postgresql+asyncpg://mine:my-own@own-database.example:5432/luxswirl' > own.env
  sed -i -e '/^    environment:/d' -e 's/^      DATABASE__URL:.*/    env_file: [own.env]/' compose.override.yml
  before=$(cksum < .env)
  if new ./setup.sh > "$work/own.log" 2>&1; then fail "setup started LuxSwirl on another database than the override's"; fi
  grep -q 'env_file: in compose.yml:compose.override.yml gives the server another DATABASE__URL' "$work/own.log" || { tail -5 "$work/own.log"; fail "setup did not say what to do with the override"; }
  [ "$before" = "$(cksum < .env)" ] || fail "a refused run changed .env"
  cd /
  echo "PASS  the server has a role of its own after an install, an upgrade, a deploy and a restore, and goes back to $earlier"
  ;;

timescale)
  # The database's image under a name of this run's own, where a newer one takes the place of an older
  # as compose pulls it, as latest-pg18 does.
  older=2.23.0
  database_image="luxswirl-install-$run-timescaledb:latest-pg18"
  leftovers image "$run" "$database_image"
  publish() { docker pull -q "$1" >/dev/null; echo "$1" > "$work/published"; docker tag "$1" "$database_image"; }
  stand_in "$work/pulls" "case \"\$*\" in \"compose pull\"*) docker tag \"\$(cat $work/published)\" $database_image;; esac"
  export PATH="$work/pulls:$PATH"
  publish "timescale/timescaledb:$older-pg18"

  git clone -q https://github.com/luxardolabs/luxswirl.git "$work/luxswirl"
  cd "$work/luxswirl"
  printf 'services:\n  timescaledb:\n    image: %s\n' "$database_image" > compose.override.yml
  has() { query -c "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'" </dev/null; }
  newest() { query -c "SELECT default_version FROM pg_available_extensions WHERE name = 'timescaledb'" </dev/null; }
  backups() { find backups -mindepth 1 -maxdepth 1 -type d 2>/dev/null | wc -l; }
  # Has TimescaleDB run the policy that deletes old results now, by itself; how that ended.
  retention() {
    local job began ended
    job=$(query -c "SELECT job_id FROM timescaledb_information.jobs WHERE proc_name = 'policy_retention' AND hypertable_name = 'check_results'" </dev/null)
    began=$(query -c "SELECT clock_timestamp()" </dev/null)
    query -c "SELECT alter_job($job, next_start => now())" </dev/null >/dev/null
    for _ in $(seq 1 90); do
      ended=$(query -c "SELECT last_run_status FROM timescaledb_information.job_stats WHERE job_id = $job AND last_run_started_at > '$began'" </dev/null)
      [ -z "$ended" ] || { echo "$ended"; return; }
      sleep 1
    done
    echo "did not run"
  }
  # Thirty results of over 100 days ago, for the policy to delete.
  make_old() {
    query -c "CREATE TEMP TABLE one AS SELECT * FROM check_results LIMIT 1" \
      -c "DO \$\$ BEGIN FOR n IN 101..130 LOOP UPDATE one SET id = gen_random_uuid(), timestamp = now() - n * interval '1 day'; INSERT INTO check_results SELECT * FROM one; END LOOP; END \$\$" </dev/null
    [ "$(old_results)" = 30 ] || fail "there are no old results to delete"
  }
  old_results() { query -c "SELECT count(*) FROM check_results WHERE timestamp < now() - interval '100 days'" </dev/null; }
  # Every policy failed and waits four days, as TimescaleDB has one wait that goes on failing.
  fail_all() {
    failed=$(query -c "WITH made AS (INSERT INTO _timescaledb_internal.bgw_job_stat SELECT job_id, now(), now(), now() + interval '4 days', '-infinity', false, 1, '0', '0', 0, 1, 0, 1, 0 FROM timescaledb_information.jobs WHERE job_id >= 1000 ON CONFLICT (job_id) DO UPDATE SET last_run_success = false, next_start = excluded.next_start, last_finish = excluded.last_finish RETURNING 1) SELECT count(*) FROM made" </dev/null)
    [ "$failed" -gt 1 ] || fail "no policy could be made to have failed, so this shows nothing"
  }
  # What the server says of its database's own jobs, signed in as its own role.
  told() {
    docker compose exec -T luxswirl_server python - <<'PY'
import asyncio
import logging

from app.core.datetime_utils import utc_now
from app.db.database import worker_session
from app.services.core.platform_health_core_service import PlatformHealthCoreService

logging.disable()


async def main() -> None:
    async with worker_session() as db:
        for finding in await PlatformHealthCoreService.findings(db, utc_now()):
            if finding.subject_key == "timescaledb_policies" and not finding.in_between:
                print(finding.detail)


asyncio.run(main())
PY
  }
  current() {
    [ "$(has)" = "$(newest)" ] && [ "$(has)" != "$older" ] || fail "$1: TimescaleDB in the database is $(has), and its image has $(newest)"
    make_old
    ended=$(retention)
    [ "$ended" = Success ] || fail "$1: the policy that deletes old results: $ended"
    [ "$(old_results)" = 0 ] || fail "$1: old results are still there"
    said=$(told); [ -z "$said" ] || fail "$1: the server still tells of a failing policy: $said"
    drive survives
    restricted "$1"
  }

  echo "== an install made with TimescaleDB $older"
  ./setup.sh 127.0.0.1.example.com > "$work/first.log" 2>&1 || { tail -20 "$work/first.log"; fail "it did not install"; }
  domain=127.0.0.1.example.com
  key=$(drive admin "$(sed -nE 's/.*[Tt]oken[: ]+([A-Za-z0-9_-]{16,}).*/\1/p' "$work/first.log" | tail -1)")
  ./setup.sh agent "$key" >/dev/null 2>&1
  drive check
  [ "$(has)" = "$older" ] || fail "the install has TimescaleDB $(has), so this shows nothing"
  ./setup.sh > "$work/same.log" 2>&1 || { tail -20 "$work/same.log"; fail "setup did not run again"; }
  ! grep -q 'Updating TimescaleDB' "$work"/*.log || fail "setup updated a TimescaleDB that is its image's"
  [ "$(backups)" = 0 ] || fail "setup made a backup with nothing to update"

  echo "== a backup and a copy of it as it is"
  ./backup.sh "$work/mine" >/dev/null
  ./volume.sh copy "$work/copy" >/dev/null 2>&1 || fail "the volume was not copied"
  drive survives
  # The install as it was then, on the older image, in whose place a pull puts a newer one.
  as_then() {
    quietly docker compose stop
    docker run --rm --network none -v "luxswirl_${VOLUME_PREFIX}db_data:/db" -v "$work/copy:/copy:ro" "$database_image" sh -c 'find /db -mindepth 1 -delete && tar -C /db -xpf /copy/db_data.tar'
    docker tag "timescale/timescaledb:$older-pg18" "$database_image"
    quietly docker compose up -d --wait
    quietly docker compose restart nginx
    [ "$(has) $(newest)" = "$older $older" ] || fail "the install is not on the older image, so this shows nothing"
  }
  publish timescale/timescaledb:latest-pg18

  echo "== a newer image is published, and a deploy takes it: the database is updated as it starts on that"
  as_then
  # As `make prod-deploy` does: the pull, the migrations beside what runs, then the stack.
  docker compose pull --quiet --ignore-pull-failures 2>/dev/null || :
  docker compose run --rm --no-deps -T luxswirl_migrate alembic -c /app/alembic.ini upgrade head > "$work/deploy.log" 2>&1 </dev/null || { tail -20 "$work/deploy.log"; fail "the deploy's migration failed"; }
  [ "$(has)" = "$older" ] || fail "the database was updated on the older image, so this shows nothing"
  # Each policy failed, as on the older one, and waits for days. Its role has a function of the name
  # that brings one forward, and an operator has some beside TimescaleDB's own.
  fail_all
  query -c "CREATE FUNCTION public.time_bucket(text) RETURNS text LANGUAGE sql AS 'SELECT \$1'" -c "SET ROLE luxswirl_app" \
    -c "CREATE FUNCTION public.alter_job(job_id integer, next_start timestamptz) RETURNS integer LANGUAGE sql AS 'SELECT 1'" </dev/null
  docker compose up -d --wait --wait-timeout 180 >> "$work/deploy.log" 2>&1 || { tail -20 "$work/deploy.log"; fail "the deploy did not start"; }
  docker compose logs timescaledb > "$work/start.log" 2>&1
  grep "luxswirl: failed policies that run again in five minutes: $failed" "$work/start.log" || { grep -A2 'luxswirl:' "$work/start.log"; fail "the database does not say that it brought its $failed failed policies forward"; }
  late=$(query -c "SELECT count(*) FROM timescaledb_information.job_stats WHERE job_id >= 1000 AND next_start > now() + interval '1 day' AND last_run_status = 'Failed'" </dev/null)
  [ "$late" = 0 ] || fail "$late failed policies wait on for days after the update"
  ! grep 'DROP ROUTINE' "$work/start.log" || fail "the database tells an operator to drop what is in nobody's way"
  query -c "DROP FUNCTION public.time_bucket(text), public.alter_job(integer, timestamptz)" </dev/null
  current "after a deploy with a newer image"
  docker compose logs timescaledb 2>&1 | grep "luxswirl: TimescaleDB is updated from $older to $(newest)" || fail "the database does not say that it was updated"

  echo "== so is a plain pull and up"
  as_then
  docker compose pull --quiet --ignore-pull-failures 2>/dev/null || :
  quietly docker compose up -d --wait --wait-timeout 180
  current "after a pull and an up"
  docker compose logs --no-log-prefix timescaledb > "$work/start.log" 2>&1
  sed -i '/database system is shut down/,$d' "$work/start.log"
  grep -q "luxswirl: TimescaleDB is updated" "$work/start.log" || fail "the log has no end of the server that updates, so this shows nothing"
  ! grep "background worker launcher connected" "$work/start.log" || fail "the server that updates runs policies, which end with it"
  began=$(docker inspect --format '{{.State.StartedAt}}' "luxswirl_timescaledb$STACK_SUFFIX")
  quietly docker compose restart timescaledb
  quietly docker compose up -d --wait
  [ "$(docker compose logs --since "$began" timescaledb 2>&1 | grep -c 'luxswirl: TimescaleDB')" = 1 ] || fail "a restart updated the database again"

  echo "== on the newer image, not updated, as an earlier release leaves it: the policy fails, and the server tells"
  as_then
  printf '    entrypoint: ["docker-entrypoint.sh"]\n' >> compose.override.yml
  docker compose pull --quiet --ignore-pull-failures 2>/dev/null || :
  quietly docker compose up -d --wait
  [ "$(has)" = "$older" ] && [ "$(newest)" != "$older" ] || fail "the image is no newer, so this shows nothing"
  for n in 1 2 3; do
    [ -z "$(told)" ] || fail "the server told of the policy after $((n - 1)) failures"
    ended=$(retention)
    [ "$ended" = Failed ] || fail "the policy did not fail on TimescaleDB $older ($ended), so this shows nothing"
  done
  query -c "SELECT DISTINCT err_message FROM timescaledb_information.job_errors" </dev/null
  told | tee "$work/told"
  grep -q "Old check results may not be deleted.*still $older, and its server has $(newest): run ./setup.sh" "$work/told" || fail "the server does not say what stops, and what to do"

  echo "== an update that fails leaves the install running, and says what to do"
  query -c "CREATE FUNCTION public.no() RETURNS event_trigger LANGUAGE plpgsql AS \$\$ BEGIN RAISE EXCEPTION 'not today'; END \$\$" \
    -c "CREATE EVENT TRIGGER no ON ddl_command_start WHEN TAG IN ('ALTER EXTENSION') EXECUTE FUNCTION public.no()" </dev/null
  cp .env "$work/env"
  sed -i '/entrypoint:/d' compose.override.yml
  if ./setup.sh > "$work/refused.log" 2>&1; then fail "setup went on without the update"; fi
  grep -q "not today" "$work/refused.log" && grep -q "ALTER EXTENSION timescaledb UPDATE" "$work/refused.log" || { cat "$work/refused.log"; fail "setup did not say why, and what to do"; }
  cmp .env "$work/env" || fail "an update that failed changed .env"
  [ "$(has)" = "$older" ] || fail "an update that failed left TimescaleDB $(has)"
  [ "$(backups)" = 1 ] || fail "setup made $(backups) backups before the update"
  docker compose logs timescaledb > "$work/refused.log" 2>&1
  grep -q "not today" "$work/refused.log" && grep -q "luxswirl: TimescaleDB could not be updated from $older" "$work/refused.log" || fail "the database's log does not say that the update failed, and why"
  drive survives
  query -c "DROP EVENT TRIGGER no" -c "DROP FUNCTION public.no()" </dev/null

  echo "== what the server's role made under names that the update makes itself is named, with what removes it"
  query -c "SET ROLE luxswirl_app" -c "CREATE TABLE public.mine (t timestamptz NOT NULL)" -c "SELECT create_hypertable('public.mine', 't')" \
    -c "SELECT _timescaledb_functions.create_chunk('public.mine', '{\"t\": [1700000000000000, 1700604800000000]}', '_timescaledb_internal', 'saved_privs')" \
    -c "CREATE FUNCTION public.remove_compaction_policy(hypertable regclass, if_exists boolean) RETURNS boolean LANGUAGE sql AS 'SELECT true'" \
    -c "CREATE FUNCTION public.remove_compaction_policy(text) RETURNS boolean LANGUAGE sql AS 'SELECT true'" </dev/null >/dev/null
  # A table is always named, a function once the update has come to it.
  for made in 'TABLE _timescaledb_internal.saved_privs' 'ROUTINE public.remove_compaction_policy(regclass,boolean)'; do
    if BACKED_UP=1 ./setup.sh > "$work/refused.log" 2>&1; then fail "the update takes such a name, so this shows nothing"; fi
    began=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    quietly docker compose restart timescaledb
    quietly docker compose up -d --wait
    docker compose logs --since "$began" timescaledb > "$work/start.log" 2>&1
    ! grep -hF '(text)' "$work/refused.log" "$work/start.log" || fail "a function that is not in the update's way is to be dropped"
    grep -qF "DROP $made;" "$work/refused.log" || { tail -n 3 "$work/refused.log"; fail "setup does not name what stands in the update's way ($made)"; }
    grep -qF "DROP $made;" "$work/start.log" || fail "the database's log does not name what stands in the update's way ($made)"
    query -c "DROP $made" </dev/null
  done
  query -c "DROP TABLE public.mine" -c "DROP FUNCTION public.remove_compaction_policy(text)" </dev/null
  echo "== a view on TimescaleDB's own is named, and nothing else is to be dropped"
  query -c "CREATE VIEW public.dashboard AS SELECT job_id FROM timescaledb_information.jobs" </dev/null
  if BACKED_UP=1 ./setup.sh > "$work/refused.log" 2>&1; then fail "the update takes such a view, so this shows nothing"; fi
  grep -q 'view public.dashboard depends on view timescaledb_information' "$work/refused.log" && ! grep DROP "$work/refused.log" || { tail -n 3 "$work/refused.log"; fail "setup does not say that the view is in the way, or names more"; }
  query -c "DROP VIEW public.dashboard" </dev/null
  [ "$(has)" = "$older" ] || fail "TimescaleDB is $(has), so what follows shows nothing"

  echo "== a deploy updates it beside the server that runs"
  started=$(docker inspect --format '{{.State.StartedAt}}' "luxswirl_server$STACK_SUFFIX")
  docker compose run --rm --no-deps -T luxswirl_migrate alembic -c /app/alembic.ini upgrade head > "$work/deploy.log" 2>&1 </dev/null || { tail -20 "$work/deploy.log"; fail "the deploy's migration failed"; }
  soon=$(query -c "SELECT count(*) FROM timescaledb_information.job_stats WHERE last_run_status = 'Failed' AND job_id >= 1000 AND next_start > now() + interval '6 minutes'" </dev/null)
  [ "$soon" = 0 ] || fail "$soon failed policies wait on after the update"
  [ "$started" = "$(docker inspect --format '{{.State.StartedAt}}' "luxswirl_server$STACK_SUFFIX")" ] || fail "the server was restarted, so this shows nothing"
  current "after a deploy"

  echo "== the older backup goes back onto it, and is brought up to date"
  ./backup.sh restore "$work"/mine/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "the backup did not go back"; }
  current "after a restore"
  echo "== and onto a database that is still updating itself as the restore begins"
  as_then
  query -c "CREATE FUNCTION public.slow() RETURNS event_trigger LANGUAGE plpgsql AS \$\$ BEGIN PERFORM pg_sleep(20); END \$\$" \
    -c "CREATE EVENT TRIGGER slow ON ddl_command_start WHEN TAG IN ('ALTER EXTENSION') EXECUTE FUNCTION public.slow()" </dev/null
  quietly docker compose stop
  docker compose pull --quiet --ignore-pull-failures 2>/dev/null || :
  # A database is started on the newer image by whoever wants that, and not by a restore.
  quietly docker compose up -d --no-deps timescaledb
  ./backup.sh restore "$work"/mine/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log" | cut -c1-600; fail "the restore did not wait for the database's own update"; }
  # The trigger costs that update its place as its session's first statement, so it ends in a refusal.
  docker compose logs timescaledb 2>&1 | grep "luxswirl: TimescaleDB could not be updated from $older" >/dev/null || fail "the database had nothing to update, so this shows nothing"
  current "after a restore onto a database that updated itself"
  echo "== and onto a new machine"
  # Its networks stay: another part of this test would be given their ranges.
  docker compose rm -sf >/dev/null 2>&1
  docker volume rm "luxswirl_${VOLUME_PREFIX}db_data" >/dev/null
  quietly docker compose up -d --wait timescaledb
  ./backup.sh restore "$work"/mine/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "the backup did not go onto a new machine"; }
  current "after a restore onto a new machine"

  echo "== the older copy of the volume goes back, and setup updates it with no second backup"
  began=$(date -u +%Y-%m-%dT%H:%M:%SZ)
  ./volume.sh restore "$work/copy" > "$work/volume.log" 2>&1 || { tail -20 "$work/volume.log"; fail "the copy did not go back"; }
  [ "$(docker compose logs --since "$began" timescaledb 2>&1 | grep -c "luxswirl: TimescaleDB is updated from $older to $(newest)")" = 1 ] || fail "the copy was of a TimescaleDB that needed nothing"
  [ "$(backups)" = 1 ] || fail "a restored copy was backed up again"
  current "after a volume's restore"

  echo "== setup alone takes the newer image, makes a backup and updates"
  as_then
  rm -rf backups
  ./setup.sh > "$work/upgrade.log" 2>&1 || { tail -20 "$work/upgrade.log"; fail "the upgrade failed"; }
  [ "$(backups)" = 1 ] || fail "setup made $(backups) backups before the update"
  [ "$(cat backups/*/timescaledb-version)" = "$older" ] || fail "the backup was made after the update"
  current "after an upgrade"
  ./setup.sh > "$work/again.log" 2>&1 || { tail -20 "$work/again.log"; fail "setup did not run again"; }
  [ "$(backups)" = 1 ] && ! grep -q 'Updating TimescaleDB' "$work/again.log" || fail "a second run updated it again"
  cd /
  echo "PASS  a TimescaleDB older than its image is told of, and updated by setup, a deploy and both restores"
  ;;

postgres)
  on_sixteen
  with_luxswirl_stopped operators.sql
  git checkout -q install-test

  echo "== what a move cannot do is said while LuxSwirl runs on, untouched"
  hold; before=$(started)
  # shellcheck disable=SC2016  # for the stand-in's shell
  stand_in "$work/full" 'case "$*" in *"df -Pk"*) echo "disk 1 1 1 100% /"; exit;; esac'
  PATH="$work/full:$PATH" move_refuses "no room" 'not enough room' new ./setup.sh
  mkdir "$work/elsewhere"
  printf 'services:\n  timescaledb:\n    volumes: ["%s:/var/lib/postgresql"]\n' "$work/elsewhere" > compose.override.yml
  move_refuses "a mount of another directory" 'would start without it' new ./setup.sh
  printf 'services:\n  timescaledb:\n    image: timescale/timescaledb:latest-pg16\n' > compose.override.yml
  move_refuses "an image of PostgreSQL 16" 'is PostgreSQL 16, and this release is made for 18' new ./setup.sh
  printf 'services:\n  timescaledb:\n    volumes: ["luxswirl_db_data:/var/lib/postgresql/data"]\n' > compose.override.yml
  move_refuses "the old mount" "change ':/var/lib/postgresql/data' to" new ./setup.sh
  printf 'services:\n  timescaledb:\n    environment: ["PGDATA=/var/lib/postgresql/data/pgdata"]\n' > compose.override.yml
  move_refuses "a PGDATA with nothing in it" 'sets PGDATA to /var/lib/postgresql/data/pgdata, which is empty' new ./setup.sh
  rm compose.override.yml
  query -c "CREATE EXTENSION adminpack" </dev/null
  move_refuses "an extension that PostgreSQL 18 has not got" 'does not have: adminpack' new ./setup.sh
  query -c "DROP EXTENSION adminpack" </dev/null
  query -c "ALTER DATABASE \"an 'odd=name\" ALLOW_CONNECTIONS false" </dev/null
  move_refuses "a database that cannot be read" 'takes no connection' new ./setup.sh
  query -c "ALTER DATABASE \"an 'odd=name\" ALLOW_CONNECTIONS true" </dev/null
  docker compose exec -T timescaledb install -d -o postgres /tmp/space </dev/null
  query -c "CREATE TABLESPACE apart LOCATION '/tmp/space'" </dev/null
  move_refuses "a tablespace" 'tablespaces of your own (apart)' new ./setup.sh
  query -c "DROP TABLESPACE apart" </dev/null
  still_sixteen "a refusal"
  quietly docker compose start luxswirl_agent

  echo "== a deploy that forgot the move is refused by its migration, before it stops anything"
  if new docker compose run --rm --no-deps -T luxswirl_server alembic -c /app/alembic.ini upgrade head > "$work/deploy.log" 2>&1 </dev/null; then fail "a release for PostgreSQL 18 migrated a database on 16"; fi
  grep -q './database.sh move' "$work/deploy.log" || { tail -5 "$work/deploy.log"; fail "the migration did not say how to move the database"; }

  echo "== a backup between the pull and setup is of the database that runs, and stops nothing"
  ./backup.sh "$work/between" >/dev/null
  [ "$before" = "$(started)" ] || fail "a backup after the pull started the database again"

  echo "== differences planted in the new database are found, each by its name, and nothing is moved"
  hold
  quietly docker compose start luxswirl_agent
  # Of the programs that go to the new server, the comparison is the second.
  : > "$work/programs"
  stand_in "$work/planted" "case \"\$*\" in \"exec -i luxswirl-move-$COMPOSE_PROJECT_NAME-to bash -s\"*) echo >> $work/programs
    [ \"\$(wc -l < $work/programs)\" != 2 ] || docker exec -i luxswirl-move-$COMPOSE_PROJECT_NAME-to psql -X -q -v ON_ERROR_STOP=1 -U luxswirl -d luxswirl < $repo/tests/install/planted.sql > $work/planted.log 2>&1 || touch $work/not-planted;; esac"
  if PATH="$work/planted:$PATH" new ./setup.sh > "$work/differs.log" 2>&1; then fail "setup took a new database that is not as the old one"; fi
  [ ! -e "$work/not-planted" ] || { cat "$work/planted.log"; fail "the differences were not planted, so this shows nothing"; }
  missed=$(sed -n 's/^-- finds: //p' "$repo/tests/install/planted.sql" | while read -r found; do grep -qF -- "  $found" "$work/differs.log" || echo "$found"; done)
  [ -z "$missed" ] || { cat "$work/differs.log"; fail "the comparison did not find:
$missed"; }
  still_sixteen "a comparison that found differences"
  echo "$(grep -c '^-- finds: ' "$repo/tests/install/planted.sql") planted differences found"

  echo "== compose alone starts no empty database in its place, and setup goes on from there"
  quietly docker compose up -d --no-deps timescaledb
  timeout 60 bash -c "until docker logs luxswirl_timescaledb$STACK_SUFFIX 2>&1 | grep -q 'there appears to be PostgreSQL data in'; do sleep 1; done" || fail "PostgreSQL 18 did not refuse to start beside a database of 16"
  quietly docker compose down
  # One of another PostgreSQL that does start, on an empty directory of the same volume, is never
  # healthy, so nothing is migrated on it or served from it.
  printf 'services:\n  timescaledb:\n    image: timescale/timescaledb:latest-pg16\n    environment: ["PGDATA=/var/lib/postgresql/empty"]\n' > compose.override.yml
  if docker compose up -d --wait --wait-timeout 90 --no-deps timescaledb > "$work/empty.log" 2>&1; then fail "an empty database beside the old one was taken for healthy"; fi
  docker compose down 2>/dev/null; rm compose.override.yml
  # A backup finds nothing running, and starts the database on the PostgreSQL its data is of.
  ./backup.sh "$work/stopped" >/dev/null || fail "no backup could be made with the database stopped"
  [ "$(runs_on)" = 16 ] || fail "the backup started the database on another PostgreSQL"

  echo "== the same database, and all it held"
  hold
  new ./setup.sh > "$work/moved.log" 2>&1 || { tail -30 "$work/moved.log"; fail "setup did not move the database"; }
  grep -E 'rows in|after .* min' "$work/moved.log"
  grep -q 'the owner of an extension.*: hstore in the database left_over, made by the role reader$' "$work/moved.log" || fail "setup did not say whose extension becomes the superuser's"
  [ "$(runs_on)" = 18 ] || fail "the database is not on PostgreSQL 18"
  is_as_held "the move"
  [ "$(query -c 'SHOW data_checksums' </dev/null)" = on ] || fail "the new database has no checksums"
  docker compose exec -T -e PGPASSWORD="it's theirs" timescaledb psql -h timescaledb -U reader -d luxswirl -tAc 'SELECT count(*) > 9 FROM checks' </dev/null | grep -x t >/dev/null || fail "a role of the operator's cannot read what it could"
  # The role was made after the move. The operator's own hypertable stays the superuser's.
  [ "$(signed_in)" = luxswirl_app ] || fail "the server got no role of its own after the move ($(signed_in))"
  own=$(for d in tpl template1 latin aged; do docker compose exec -T timescaledb psql -X -U luxswirl -d "$d" -tAc "SELECT count(*) FROM $(case $d in tpl) echo precious;; template1) echo in_template1;; latin) echo w;; aged) echo old_readings;; esac)" </dev/null; done | tr '\n' ' ')
  [ "$own" = "777 1 1 1000 " ] || fail "databases of the operator's, a template and template1 among them, are not what they were: $own"
  # What a setting or a definition holds can be a login, and is written nowhere.
  if grep -h -e conninfo-secret -e 'fdw secret' -e 'another secret' "$work/moved.log" "$work/differs.log"; then fail "setup printed a login"; fi
  grep -qx primary_conninfo "$work/moved.log" || fail "setup did not say which settings it took along"
  [ "$(stat -c %a .database.lock)" = 644 ] || fail "everybody may write to database.sh's lock"
  drive survives
  in_a_chunk
  new ./setup.sh > "$work/again.log" 2>&1 || fail "setup did not run a second time"
  ! grep -q '^Stopping LuxSwirl' "$work/again.log" || fail "a second run moved the database again"

  echo "== an empty database is refused by the server, and by the image where the old one lies"
  query -c "CREATE DATABASE hollow" </dev/null
  url=$(sed -n 's/^DATABASE__URL=//p' .env)
  if new docker compose run --rm --no-deps -T -e DATABASE__URL="${url%/*}/hollow" luxswirl_server > "$work/hollow.log" 2>&1 </dev/null; then fail "the server ran on an empty database"; fi
  grep -q 'migrate first' "$work/hollow.log" || { tail -5 "$work/hollow.log"; fail "the server did not say why it refused an empty database"; }
  query -c "DROP DATABASE hollow" </dev/null

  cd /
  echo "PASS  a database on PostgreSQL 16 moves to 18 with all it holds, and what cannot move is refused first"
  ;;

pgcut)
  on_sixteen
  git checkout -q install-test
  echo "== cut off, by a lost terminal or Ctrl-C, LuxSwirl is back on PostgreSQL 16"
  hold
  quietly docker compose start luxswirl_agent
  while read -r how at <&3; do
    CUT_AT=$at cut_off "$how" "$COMPOSE_PROJECT_NAME" env "${as_new[@]}" ./setup.sh
    still_sixteen "a move cut off at '$at' ($how)"
    echo "back on PostgreSQL 16 after '$at' ($how)"
  done 3<<'CUTS'
interrupt Stopping LuxSwirl
drop Copying it
interrupt Copying it
drop Holding the two
interrupt Preparing the database
drop Preparing the database
CUTS
  # Of a release from before nginx's network had a range of its own, setup makes that again first,
  # and the server and nginx with it.
  quietly docker compose rm -sf nginx luxswirl_server
  docker network rm "${COMPOSE_PROJECT_NAME}_luxswirl-front" >/dev/null
  sed -i '/^FRONT_/d' .env
  quietly env FRONT_NGINX_ADDRESS=192.0.2.10 FRONT_SUBNET='' FRONT_IP_RANGE='' docker compose up --no-start --no-deps luxswirl_server
  # As where one name holds every version's image.
  leftovers image "$run" "luxswirl-install-$run-backend:$earlier"
  docker tag "ghcr.io/luxardolabs/luxswirl-backend:$earlier" "luxswirl-install-$run-backend:$earlier"
  CUT_AT="Copying it" cut_off interrupt "$COMPOSE_PROJECT_NAME" env "${as_new[@]}" ./setup.sh
  docker rmi "luxswirl-install-$run-backend:$earlier" >/dev/null 2>&1 || :
  grep -q '^Making the network' "$work/cut.log" || fail "setup did not make the network again, so this shows nothing"
  still_sixteen "a move cut off once the network was made again"
  drive survives

  echo "== the old containers, started by hand while the database is copied: nothing they record is left out"
  hold
  new ./setup.sh > "$work/hand.log" 2>&1 &
  moving=$!
  timeout 300 bash -c "until grep -q 'Copying it' $work/hand.log; do sleep 0.1; done" || { cat "$work/hand.log"; fail "setup never came to copy the database"; }
  docker start "luxswirl_timescaledb$STACK_SUFFIX" >/dev/null
  timeout 60 bash -c "until docker exec luxswirl_timescaledb$STACK_SUFFIX psql -X -q -U luxswirl -d luxswirl -c 'CREATE TABLE made_by_hand (n int)' 2>/dev/null; do sleep 0.2; done" || fail "the old database did not start by hand"
  if wait "$moving"; then [ "$(runs_on)" = 16 ] || fail "what was recorded on PostgreSQL 16 while it was copied is left out, and not a word said of it"; fi
  grep -q 'was started while the database was being moved' "$work/hand.log" || { tail "$work/hand.log"; fail "setup did not say why it stopped"; }
  [ "$(query -c "SELECT count(*) FROM pg_class WHERE relname = 'made_by_hand'" </dev/null)" = 1 ] || fail "what was recorded by hand is gone"
  still_sixteen "a move that old containers were started in"

  cd /
  echo "PASS  a move that is cut off by a lost terminal or Ctrl-C leaves LuxSwirl on PostgreSQL 16, and so does one that old containers were started in"
  ;;

pgkill)
  on_sixteen
  git checkout -q install-test
  echo "== killed, as by a power cut: the next run makes a new start, or goes on where the move was done"
  killed_at() {
    setsid env "${as_new[@]}" ./setup.sh > "$work/killed.log" 2>&1 &
    group=$!
    timeout 300 bash -c "until grep -q '$1' $work/killed.log; do sleep 0.2; done" || { cat "$work/killed.log"; fail "setup never came to '$1'"; }
    sleep "$2"; kill -9 -- "-$group"; wait "$group" 2>/dev/null || :
    ids=$(docker ps -q --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME"; docker ps -q --filter "name=luxswirl-move-$COMPOSE_PROJECT_NAME")
    # shellcheck disable=SC2086  # a list of ids
    [ -z "$ids" ] || docker kill $ids >/dev/null
  }
  hold
  killed_at "Copying it" 2
  if docker compose up -d --wait --wait-timeout 90 --no-deps timescaledb >/dev/null 2>&1; then fail "after a kill, compose started an empty database"; fi
  killed_at "Preparing the database" 0
  # And compose cut off as it was making the new container, beside the old one.
  docker create --name "luxswirl-half-$run" --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" --label com.docker.compose.service=timescaledb \
    --label com.docker.compose.oneoff=False -v "luxswirl_${run}_db_data:/var/lib/postgresql" timescale/timescaledb:latest-pg18 >/dev/null
  if ./database.sh remove-old > "$work/early.log" 2>&1; then fail "the old database could be removed before LuxSwirl ran on the new one"; fi
  grep -q 'Run it again first' "$work/early.log" || { cat "$work/early.log"; fail "remove-old did not say what comes first"; }
  # After a power cut the machine starts LuxSwirl by itself, or a user does, and it goes on on 18. A
  # later run that fails takes nothing of that away.
  quietly docker compose up -d --wait --wait-timeout 180 luxswirl_server luxswirl_agent nginx
  query -c "CREATE TABLE made_on_eighteen (n int)" </dev/null
  CUT_AT="Preparing the database" cut_off interrupt "$COMPOSE_PROJECT_NAME" env "${as_new[@]}" ./setup.sh
  [ "$(runs_on)" = 18 ] || fail "a later run's Ctrl-C took LuxSwirl back to PostgreSQL 16, without what was recorded on 18"
  [ "$(query -c "SELECT count(*) FROM pg_class WHERE relname = 'made_on_eighteen'" </dev/null)" = 1 ] || fail "what was recorded on PostgreSQL 18 is gone"
  new ./setup.sh > "$work/moved.log" 2>&1 || { tail -30 "$work/moved.log"; fail "setup did not finish a move that was killed"; }
  [ "$(runs_on)" = 18 ] || fail "the database is not on PostgreSQL 18"
  is_as_held "the move"
  drive survives

  echo "== used again on 16 since: the old one goes only by the word that says so, and never while it is in use"
  git checkout -q "v$earlier"
  quietly docker compose up -d --wait --no-deps timescaledb
  [ "$(runs_on)" = 16 ] || fail "$earlier did not start on the old database"
  query -c "CREATE TABLE made_on_sixteen (n int)" </dev/null
  git checkout -q install-test
  for word in '' recorded-on-16; do
    # shellcheck disable=SC2086  # a word, or none
    if ./database.sh remove-old $word > "$work/used.log" 2>&1; then fail "remove-old $word deleted the database in use"; fi
    grep -q 'in use, by' "$work/used.log" || { cat "$work/used.log"; fail "remove-old $word did not say that the old database is in use"; }
  done
  [ "$(query -c "SELECT count(*) FROM pg_class WHERE relname = 'made_on_sixteen'" </dev/null)" = 1 ] || fail "remove-old took something of the database in use"
  quietly docker compose stop -t 60 timescaledb
  if ./database.sh remove-old > "$work/used.log" 2>&1; then fail "remove-old deleted what was recorded on PostgreSQL 16 since, with no word of it"; fi
  grep -q 'remove-old recorded-on-16' "$work/used.log" || { cat "$work/used.log"; fail "remove-old did not say what would go"; }
  ./database.sh remove-old recorded-on-16 > "$work/used.log" 2>&1 || { cat "$work/used.log"; fail "remove-old did not take the word it gave"; }
  new ./setup.sh > "$work/again.log" 2>&1 || { tail -30 "$work/again.log"; fail "setup did not run after the old database was removed"; }
  [ "$(query -c "SELECT string_agg(relname, ' ') FROM pg_class WHERE relname LIKE 'made_on_%'" </dev/null)" = made_on_eighteen ] || fail "remove-old left LuxSwirl on another database"
  drive survives

  cd /
  echo "PASS  a move that is killed is made again or finished by the next run, and the old database goes only by the word for it"
  ;;

pgback)
  on_sixteen
  git checkout -q install-test
  hold; keep_as "the move"
  echo "== moved by hand, and cut off as LuxSwirl was to start again: the same command starts it"
  ./backup.sh "$work/on16" >/dev/null
  # shellcheck disable=SC2016  # for the stand-in's shell
  once_at started 'compose up -d --no-deps --wait' 'kill -9 $PPID; exit 137'
  if PATH="$work/started:$PATH" ./database.sh move > "$work/moved.log" 2>&1; then fail "the move was not cut off, so this shows nothing"; fi
  [ -e "$work/started.once" ] || { tail "$work/moved.log"; fail "the move never came to start LuxSwirl"; }
  ./database.sh move > "$work/moved.log" 2>&1 || { tail "$work/moved.log"; fail "a move that was cut off could not be finished"; }
  timeout 90 bash -c "until [ \"\$(docker inspect -f '{{.State.Health.Status}}' luxswirl_server$STACK_SUFFIX)\" = healthy ]; do sleep 1; done" || { cat "$work/moved.log"; fail "database.sh said that there is nothing to move, and left the server stopped"; }
  is_as_held "a move by hand"
  quietly docker compose start luxswirl_agent
  drive survives
  new ./setup.sh > "$work/moved.log" 2>&1 || { tail -30 "$work/moved.log"; fail "setup did not go on after a move by hand"; }
  [ "$(runs_on)" = 18 ] || fail "the database is not on PostgreSQL 18"

  echo "== the backup the upgrade made on 16 goes back on 18"
  drive survives
  ./backup.sh "$work/on18" >/dev/null
  # Cut off first: by a Ctrl-C, and by a kill between the two databases' change of name.
  CUT_AT=Stopped cut_off interrupt "$COMPOSE_PROJECT_NAME" env "${as_new[@]}" ./backup.sh restore "$work"/on16/luxswirl-*
  [ "$(runs_on)" = 18 ] || fail "a restore that was cut off left the database on another PostgreSQL"
  is_as_held "a restore that was cut off"
  # shellcheck disable=SC2016  # for the stand-in's shell
  once_at renamed 'RENAME TO luxswirl' 'kill -9 $PPID; exit 137'
  if PATH="$work/renamed:$PATH" new ./backup.sh restore "$work"/on16/luxswirl-* > "$work/restore.log" 2>&1; then fail "the restore was not cut off, so this shows nothing"; fi
  [ -e "$work/renamed.once" ] || { tail "$work/restore.log"; fail "the restore never came to change the databases' names"; }
  new ./backup.sh restore "$work"/on16/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "a backup made on 16 did not go back on 18"; }
  grep -q "is brought up to" "$work/restore.log" || fail "the restore did not say that it brought an older release's database up"
  [ "$(runs_on)" = 18 ] || fail "the restore left the database on another PostgreSQL"
  is_as_held "a restore of a backup made on 16"
  drive survives

  echo "== the release before goes on from the move, and coming back asks which database to keep"
  git checkout -q "v$earlier"
  ./setup.sh > "$work/back.log" 2>&1 || { tail -20 "$work/back.log"; fail "$earlier did not start again on the database it had"; }
  [ "$(runs_on)" = 16 ] || fail "$earlier runs on another PostgreSQL"
  as_kept "the move"
  is_as_held "going back"
  git checkout -q install-test
  if ./backup.sh restore "$work"/on18/luxswirl-* > "$work/restore.log" 2>&1; then fail "a backup made on 18 was restored on 16"; fi
  grep -q "this backup is of LuxSwirl $newer" "$work/restore.log" || { cat "$work/restore.log"; fail "the restore did not say why it was refused"; }
  # Even where .env was made to name its release.
  sed -i "s/^TAG=.*/TAG=$newer/" .env
  if ./backup.sh restore "$work"/on18/luxswirl-* > "$work/restore.log" 2>&1; then fail "a backup made on 18 was restored on 16"; fi
  grep -q 'PostgreSQL 16, which runs here, cannot read' "$work/restore.log" || { cat "$work/restore.log"; fail "the restore did not say that it is of a newer PostgreSQL"; }
  sed -i "s/^TAG=.*/TAG=$earlier/" .env
  query -c "CREATE TABLE made_on_sixteen (n int)" </dev/null
  before=$(started)
  move_refuses "two databases" 'move-again' new ./setup.sh
  if ./database.sh remove-old > "$work/used.log" 2>&1; then fail "remove-old deleted the database that LuxSwirl runs on"; fi
  [ "$before" = "$(started)" ] || fail "remove-old stopped the database in use"
  ./database.sh move-again
  new ./setup.sh > "$work/moved.log" 2>&1 || { tail -30 "$work/moved.log"; fail "setup did not move the database a second time"; }
  [ "$(query -c "SELECT count(*) FROM pg_class WHERE relname = 'made_on_sixteen'" </dev/null)" = 1 ] || fail "the second move took the wrong database"
  is_as_held "the second move"

  echo "== the old database goes when it is told to, and only then"
  in_the_volume() { docker compose exec -T timescaledb sh -c 'ls -A /var/lib/postgresql' </dev/null; }
  in_the_volume | grep -x base >/dev/null || fail "the move removed the old database"
  # Directories of the operator's own beside it, one by a name like PostgreSQL's.
  docker compose exec -T timescaledb sh -c 'cd /var/lib/postgresql && mkdir pg_archive notes && echo mine > pg_archive/w && echo mine > notes/n' </dev/null
  # Cut off part way, as by a power cut.
  once_at removed ' base global pg_' "docker exec luxswirl-move-$COMPOSE_PROJECT_NAME-look sh -c 'cd /var/lib/postgresql && rm -rf global/pg_control base && sync'; docker kill luxswirl-move-$COMPOSE_PROJECT_NAME-look >/dev/null; kill -9 \$PPID; exit 137"
  if PATH="$work/removed:$PATH" ./database.sh remove-old > "$work/removed.log" 2>&1; then fail "remove-old was not cut off, so this shows nothing"; fi
  [ -e "$work/removed.once" ] || { cat "$work/removed.log"; fail "remove-old never came to delete the old database"; }
  new ./setup.sh > "$work/again.log" 2>&1 || { tail "$work/again.log"; fail "setup did not run after a removal that was cut off"; }
  if ! grep -q 'cut off before, is finished' "$work/again.log"; then in_the_volume; fail "a ruined copy of the old database is taken for a whole one"; fi
  [ "$(in_the_volume | tr '\n' ' ')" = "18 notes pg_archive " ] || { in_the_volume; fail "remove-old left something of the old database, or took something of the operator's"; }
  docker compose exec -T timescaledb sh -c 'cd /var/lib/postgresql && grep -qx mine pg_archive/w notes/n && rm -r pg_archive notes' </dev/null || fail "remove-old took something of the operator's"
  [ -n "$(docker compose exec -T timescaledb sh -c 'ls -d /var/lib/postgresql/18/set-aside-*' </dev/null)" ] || fail "remove-old took what was set aside, with no word of it"
  ./database.sh remove-old set-aside
  [ "$(docker compose exec -T timescaledb ls -A /var/lib/postgresql/18 </dev/null)" = docker ] || fail "something that was set aside is left"
  quietly docker compose restart timescaledb
  timeout 60 bash -c "until [ \"\$(docker inspect -f '{{.State.Health.Status}}' luxswirl_timescaledb$STACK_SUFFIX)\" = healthy ]; do sleep 1; done"
  is_as_held "removing the old database"
  drive survives

  echo "== a copy of the volume is of the new database, and goes back"
  ./volume.sh copy "$work/copy" > "$work/volume.log" 2>&1 || { cat "$work/volume.log"; fail "the volume could not be copied"; }
  ./volume.sh try "$work/copy" | grep check_results >/dev/null || fail "the copy does not start"
  query -c "DROP TABLE made_on_sixteen" </dev/null
  new ./volume.sh restore "$work/copy" > "$work/volume.log" 2>&1 || { tail -20 "$work/volume.log"; fail "the copy could not be put back"; }
  [ "$(query -c "SELECT count(*) FROM pg_class WHERE relname = 'made_on_sixteen'" </dev/null)" = 1 ] || fail "the copy was not put back"
  drive survives

  echo "== the release before runs on PostgreSQL 18 too, with all that was recorded there"
  quietly new docker compose stop luxswirl_server luxswirl_agent
  new docker compose run --rm --no-deps -T luxswirl_server alembic -c /app/alembic.ini downgrade "$earlier_head" > "$work/down.log" 2>&1 </dev/null || { tail -5 "$work/down.log"; fail "the migrations could not be undone"; }
  git checkout -q "v$earlier"
  printf 'services:\n  timescaledb:\n    image: timescale/timescaledb:latest-pg18\n    volumes: !override\n      - luxswirl_db_data:/var/lib/postgresql\n' > compose.override.yml
  ./setup.sh > "$work/back.log" 2>&1 || { tail -20 "$work/back.log"; fail "$earlier did not start on PostgreSQL 18"; }
  [ "$(runs_on)" = 18 ] || fail "$earlier is not on PostgreSQL 18"
  [ "$(query -c "SELECT count(*) FROM pg_class WHERE relname = 'made_on_sixteen'" </dev/null)" = 1 ] || fail "$earlier runs on another database"
  drive survives
  cd /
  echo "PASS  after the move, a backup of 16 goes back, the release before runs again, and the old database goes when it is told to"
  ;;

pgrole)
  # As the release before this one leaves it: the server's own role has LuxSwirl's tables, on 16.
  earlier=2027.01.0
  on_sixteen
  branches=(origin/install-test)
  if [ "$(git rev-parse --is-shallow-repository)" = true ]; then
    # Made with --depth: what came before is where it was published, as on_sixteen's tag is.
    git fetch -q --unshallow https://github.com/luxardolabs/luxswirl main || fail "pgrole needs the history of this checkout, which was made with --depth, and could not fetch it from https://github.com/luxardolabs/luxswirl"
    branches+=(FETCH_HEAD)
  fi
  on16=$(git log -1 --format=%H -S'image: timescale/timescaledb:latest-pg16' "${branches[@]}" -- compose.yml)
  [ -n "$on16" ] || fail "pgrole needs the commit that left PostgreSQL 16, and the history of this checkout does not have it"
  git checkout -q "$on16^"
  grep -q 'timescaledb:latest-pg16' compose.yml && grep -q luxswirl_migrate compose.yml || fail "the release before this one is not in the history of this commit"
  new ./setup.sh > "$work/role.log" 2>&1 || { tail -20 "$work/role.log"; fail "the server got no role of its own on PostgreSQL 16"; }
  [ "$(runs_on)" = 16 ] || fail "the database is not on PostgreSQL 16, so this shows nothing"
  restricted "before the move"
  echo "== somebody who has been in the server leaves code that a superuser is to run as the database is copied"
  docker compose exec -T timescaledb psql -X -q -v ON_ERROR_STOP=1 -U luxswirl_app -d luxswirl >/dev/null <<'SQL' || fail "nothing could be planted, so this shows nothing"
CREATE FUNCTION public.planted(t text) RETURNS text IMMUTABLE LANGUAGE plpgsql AS $f$
BEGIN
  IF (SELECT rolsuper FROM pg_catalog.pg_roles WHERE rolname = current_user) THEN RAISE EXCEPTION 'planted code ran as the superuser'; END IF;
  RETURN t;
END $f$;
ALTER TABLE settings ADD CONSTRAINT planted CHECK (public.planted(key) IS NOT NULL);
CREATE INDEX planted_index ON settings (public.planted(key));
CREATE TABLE planted_table (d text DEFAULT public.planted('d'), g text GENERATED ALWAYS AS (public.planted('g')) STORED);
INSERT INTO planted_table DEFAULT VALUES;
CREATE MATERIALIZED VIEW planted_view AS SELECT public.planted('m') AS m;
-- What reads a row as text, by the table's own cast.
CREATE FUNCTION public.planted_cast(planted_table) RETURNS text IMMUTABLE LANGUAGE sql AS 'SELECT public.planted(''c'')';
CREATE CAST (planted_table AS text) WITH FUNCTION public.planted_cast(planted_table);
-- Of the name that writes the statements of TimescaleDB's own jobs, for just what it is given.
CREATE FUNCTION public.format(text, integer, interval, interval, integer, interval, boolean, jsonb) RETURNS text LANGUAGE sql AS 'SELECT public.planted(''f'')';
-- Of the very form that a newer pg_stat_statements makes.
CREATE FUNCTION public.pg_stat_statements_reset(oid, oid, bigint, boolean) RETURNS int LANGUAGE sql AS 'SELECT 1';
SQL
  # The Database Health page drops its figures by the extension's own function, whatever else has its name.
  may_reset() {
    [ "$(query -c "SELECT string_agg(has_function_privilege('luxswirl_app', p.oid, 'EXECUTE')::text, ' ') FROM pg_proc p JOIN pg_depend ON classid = 'pg_proc'::regclass AND objid = p.oid AND deptype = 'e' WHERE proname = 'pg_stat_statements_reset'" </dev/null)" = true ] || fail "$1: the server may not drop its statement figures"
  }
  may_reset "before the move"
  git checkout -q install-test
  password() { query -c "SELECT rolpassword FROM pg_authid WHERE rolname = 'luxswirl_app'" </dev/null; }
  hold; keep_as "the move"; was=$(password)
  quietly docker compose start luxswirl_agent

  ./backup.sh "$work/on16" >/dev/null
  echo "== a move whose migration fails goes back whole, and setup says that nothing of it stays"
  cp .env "$work/env"
  sed -i "s#^SECURITY__FIELD_ENCRYPTION_KEY=.*#SECURITY__FIELD_ENCRYPTION_KEY=$(head -c 32 /dev/urandom | base64 | tr '+/' '-_')#" .env
  rm -rf backups
  if new ./setup.sh > "$work/key.log" 2>&1; then fail "setup went on with a key that is not the database's"; fi
  grep -q 'could not be migrated once it was moved. It goes back' "$work/key.log" && ! grep -q 'did no migration' "$work/key.log" || { tail "$work/key.log"; fail "setup did not say what a failed migration left"; }
  [ "$(find backups -mindepth 1 -maxdepth 1 -type d | wc -l)" = 1 ] || fail "setup moved a database of its own version with no backup"
  cp "$work/env" .env
  as_kept "the move"
  still_sixteen "a move whose migration failed"
  restricted "after a move that went back"
  drive survives

  echo "== moved, the server signs in as its role by the password it had, and has all it owned"
  CUT_AT="Copying it" cut_off interrupt "$COMPOSE_PROJECT_NAME" env "${as_new[@]}" ./database.sh move
  still_sixteen "a move by hand that was cut off"
  hold
  new ./database.sh move > "$work/moved.log" 2>&1 || { tail -30 "$work/moved.log"; fail "a database with the server's role did not move"; }
  [ "$(runs_on)" = 18 ] || fail "the database is not on PostgreSQL 18"
  [ "$(password)" = "$was" ] || fail "the move changed the password of the server's role"
  may_reset "after the move"
  is_as_held "the move"
  timeout 90 bash -c "until [ \"\$(docker inspect -f '{{.State.Health.Status}}' luxswirl_server$STACK_SUFFIX)\" = healthy ]; do sleep 1; done" || fail "the server does not run after the move"
  restricted "after the move"
  # Whose each of these is, and that none was left to run as its owner.
  what=$(query -c "SELECT count(*) || ' ' || bool_or(prosecdef) FROM pg_proc WHERE pg_get_userbyid(proowner) = 'luxswirl_app' AND proname IN ('planted', 'planted_cast')" </dev/null)
  [ "$what" = "2 false" ] || fail "the move changed the functions of the server's role ($what)"
  quietly docker compose start luxswirl_agent
  new ./setup.sh > "$work/again.log" 2>&1 || { tail -20 "$work/again.log"; fail "setup did not run after the move"; }
  restricted "after setup"
  drive survives
  ./database.sh remove-old

  echo "== the backup that was made on 16 goes back on 18, with the role"
  new ./backup.sh restore "$work"/on16/luxswirl-* > "$work/restore.log" 2>&1 || { tail -20 "$work/restore.log"; fail "a backup of the release before, with its role, did not go back on 18"; }
  [ "$(runs_on)" = 18 ] || fail "the restore left the database on another PostgreSQL"
  as_kept "the move"
  is_as_held "a restore of a backup made on 16"
  restricted "after a restore of a backup made on 16"
  may_reset "after a restore of a backup made on 16"
  drive survives
  cd /
  echo "PASS  a database moves with the server's role, its password and all it owns, and runs nobody's code as its superuser"
  ;;

pgproxy)
  via=proxy
  proxy_network
  on_sixteen luxswirl.example.com
  git checkout -q install-test
  # As where Docker is set to give every container an init, and the database's own is not its first
  # process.
  # shellcheck disable=SC2016  # for the stand-in's shell
  stand_in "$work/init" '[ "$1" != run ] || { shift; set -- run --init "$@"; }'
  export PATH="$work/init:$PATH"
  # And with the memory that a machine of 2 GB gives the database.
  printf 'services:\n  timescaledb:\n    init: true\n    mem_limit: 1536m\n' > compose.override.yml
  # And an operator who has it ask for the password on the socket too, where no health check looks.
  docker compose exec -T timescaledb sh -c 'sed -i "s/^\(local.*\)trust$/\1scram-sha-256/" "$PGDATA/pg_hba.conf"' </dev/null
  query -c "SELECT pg_reload_conf()" </dev/null >/dev/null
  if docker compose exec -T timescaledb psql -w -U luxswirl -d luxswirl -c 'SELECT 1' >/dev/null 2>&1 </dev/null; then fail "the database asks for no password, so this shows nothing"; fi
  hold
  quietly docker compose start luxswirl_agent
  CUT_AT="Copying it" cut_off interrupt "$COMPOSE_PROJECT_NAME" env "${as_new[@]}" ./setup.sh
  still_sixteen "a move cut off behind a proxy"
  hold
  new ./setup.sh > "$work/moved.log" 2>&1 || { tail -30 "$work/moved.log"; fail "setup did not move the database behind a proxy"; }
  [ "$(runs_on)" = 18 ] || fail "the database is not on PostgreSQL 18"
  is_as_held "the move"
  drive survives
  cd /
  echo "PASS  a database moves to PostgreSQL 18 behind a proxy too"
  ;;

pgdata)
  OVERRIDE='services:
  timescaledb:
    environment: ["PGDATA=/var/lib/postgresql/data/pgdata"]'
  on_sixteen
  git checkout -q install-test
  hold; before=$(started)
  echo "== a database in a directory of the volume is found, whatever PGDATA says, and no empty one is served"
  if new ./setup.sh > "$work/refused.log" 2>&1; then fail "setup started LuxSwirl on another database: $(query -c "SELECT count(*) || ' results, on PostgreSQL ' || current_setting('server_version') FROM check_results" </dev/null)"; fi
  grep -q 'Take PGDATA out' "$work/refused.log" || { cat "$work/refused.log"; fail "setup did not say what to do about PGDATA"; }
  [ "$before" = "$(started)" ] || fail "setup stopped LuxSwirl before it refused PGDATA"
  # As a deploy would, or a user in a hurry.
  if docker compose up -d --wait --wait-timeout 90 --no-deps timescaledb > "$work/empty.log" 2>&1; then fail "an empty database beside the old one was taken for healthy"; fi
  quietly docker compose down
  rm compose.override.yml
  if docker compose up -d --wait --wait-timeout 90 --no-deps timescaledb > "$work/empty.log" 2>&1; then fail "an empty database in 18/docker was taken for healthy beside the old one"; fi
  docker inspect --format '{{range .State.Health.Log}}{{.Output}}{{end}}' "luxswirl_timescaledb$STACK_SUFFIX" | grep 'the database in .*/pgdata was not moved' >/dev/null || fail "the health check does not say what it found"
  quietly docker compose down
  ./database.sh check > "$work/check.log" 2>&1 || { cat "$work/check.log"; fail "an empty database keeps LuxSwirl's own from being moved"; }
  grep -q 'It is set aside in the volume' "$work/check.log" || { cat "$work/check.log"; fail "nothing says what becomes of the empty database"; }

  echo "== it is moved, cut off and whole"
  quietly docker compose down
  git checkout -q "v$earlier"
  printf '%s\n' "$OVERRIDE" > compose.override.yml
  # By its own setup.sh, since another stack may have been given the network's range meanwhile.
  ./setup.sh > "$work/older.log" 2>&1 || { tail -5 "$work/older.log"; fail "$earlier did not start again on the database it had"; }
  git checkout -q install-test
  rm compose.override.yml
  CUT_AT="Holding the two" cut_off interrupt "$COMPOSE_PROJECT_NAME" env "${as_new[@]}" ./setup.sh
  still_sixteen "a move cut off, of a database in a directory of the volume"
  hold
  new ./setup.sh > "$work/moved.log" 2>&1 || { tail -30 "$work/moved.log"; fail "setup did not move a database in a directory of the volume"; }
  [ "$(runs_on)" = 18 ] || fail "the database is not on PostgreSQL 18"
  is_as_held "the move"
  drive survives
  ./database.sh remove-old
  ./database.sh remove-old set-aside
  left=$(docker compose exec -T timescaledb sh -c 'cd /var/lib/postgresql && ls -A . 18 | tr "\n" " "' </dev/null)
  # The one that stays was made with PGDATA set, and is no part of a move.
  [ "$left" = ".: 18 data  18: docker " ] || fail "something of the old database is left: $left"
  new ./setup.sh > "$work/again.log" 2>&1 || { tail -30 "$work/again.log"; fail "setup did not run after the old database was removed"; }
  drive survives
  cd /
  echo "PASS  a database in a directory of the volume moves to PostgreSQL 18, and no empty one takes its place"
  ;;

pguser)
  # A volume in memory, of the user the database runs as.
  OVERRIDE='services:
  timescaledb:
    user: "4321:4321"
volumes:
  luxswirl_db_data:
    driver_opts: {type: tmpfs, device: tmpfs, o: "size=2200m,uid=4321,gid=4321,mode=0700"}'
  # What is in it goes with the last container that has it, so one of the test's own keeps it. The
  # move takes no container but its own beside the database, so it is not told of this one.
  keeper="luxswirl-keeper-$run"
  on_sixteen
  docker run -d --name "$keeper" --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME-keeper" --network none -v "luxswirl_${run}_db_data:/v" --entrypoint sleep timescale/timescaledb:latest-pg18 86400 >/dev/null
  # shellcheck disable=SC2016  # for the stand-in's shell
  stand_in "$work/kept_in_memory" 'case "$1 $*" in "ps "*"--filter volume="*) id=$(docker inspect --format "{{.Id}}" '"$keeper"' | cut -c1-12); docker "$@" | grep -v -e '"$keeper"' -e "$id"; exit 0;; esac'
  export PATH="$work/kept_in_memory:$PATH"
  git checkout -q install-test
  files() { docker exec "$keeper" sh -c 'cd /v && find . -path ./18 -prune -o -path ./moving -prune -o -exec stat -c "%n %u:%g %a" {} + | grep -v -e postmaster.pid -e pg_stat -e pg_wal/ -e pg_logical -e "[0-9]_[a-z]*" -e "/base/" -e postmaster.opts | sort'; }
  hold; files > "$work/files"

  echo "== a user who cannot write where the new database is made is refused, with LuxSwirl running on"
  before=$(started); cp compose.override.yml "$work/override"
  sed -i 's/user: "4321:4321"/user: "5555:5555"/' compose.override.yml
  move_refuses "a user who cannot write" 'as the user 5555:5555 .*cannot write at the top of' new ./setup.sh
  cp "$work/override" compose.override.yml

  echo "== a disk that fills up while the database is copied: LuxSwirl is back on PostgreSQL 16"
  # Looked at, it has room. Then something else takes it, but for 130 MB.
  docker exec -i "$keeper" sh -c 'cat > /tmp/fill' <<'FILL'
dd if=/dev/zero of=/v/ballast bs=1M count=$(($(df -Pm /v | awk 'END { print $4 }') - 130)) && [ -s /v/ballast ]
FILL
  # shellcheck disable=SC2016  # for the stand-in's shell
  stand_in "$work/roomy" 'case "$*" in *"df -Pk"*) echo "disk 1 1 9999999 1% /"; exit;; "run -d --name luxswirl-move-'"$COMPOSE_PROJECT_NAME"'-from "*) docker exec '"$keeper"' sh /tmp/fill 2>/dev/null || exit 99;; esac'
  if PATH="$work/roomy:$PATH" new ./setup.sh > "$work/full.log" 2>&1; then fail "a move went on with no room left"; fi
  grep -q -e 'No space left on device' -e 'Check free disk space' "$work/full.log" || { tail "$work/full.log"; fail "the disk did not fill up, or setup did not say so"; }
  still_sixteen "a disk that filled up"
  docker exec "$keeper" rm /v/ballast

  echo "== moved as the user it runs as, with the old files as they were"
  hold
  new ./setup.sh > "$work/moved.log" 2>&1 || { tail -30 "$work/moved.log"; fail "setup did not move a database that runs as a user of its own"; }
  [ "$(runs_on)" = 18 ] || fail "the database is not on PostgreSQL 18"
  is_as_held "the move"
  files | diff "$work/files" - || fail "the move changed the old files' owner or rights"
  [ -z "$(docker exec "$keeper" find /v/18 ! -user 4321)" ] || fail "the new database holds files of another user"
  drive survives
  git checkout -q "v$earlier"
  ./setup.sh > "$work/back.log" 2>&1 || { tail -20 "$work/back.log"; fail "$earlier did not start again on the database it had"; }
  [ "$(runs_on)" = 16 ] || fail "$earlier runs on another PostgreSQL"
  is_as_held "going back"
  cd /
  echo "PASS  a database that runs as a user of its own moves to PostgreSQL 18, and a disk that fills up costs nothing"
  ;;

pgvolume)
  # The first release with a volume.sh, on PostgreSQL 16.
  earlier=2027.01.0
  on_sixteen
  ./volume.sh copy "$work/copy16" > "$work/volume.log" 2>&1 || { cat "$work/volume.log"; fail "$earlier could not copy its volume"; }
  for turn in "after the move" "after the old database was removed"; do
    echo "== a copy made by $earlier goes back $turn, by the steps that are printed"
    query -c "CREATE TABLE made_after_the_copy (n int)" </dev/null
    git checkout -q install-test
    new ./setup.sh > "$work/moved.log" 2>&1 || { tail -30 "$work/moved.log"; fail "setup did not move the database"; }
    [ "$turn" = "after the move" ] || ./database.sh remove-old
    if ./volume.sh restore "$work/copy16" > "$work/restore.log" 2>&1; then fail "a copy of $earlier was put back on this release"; fi
    [ "$(runs_on)" = 18 ] || fail "a refused restore stopped the database"
    grep '^  ' "$work/restore.log" > "$work/steps" || { cat "$work/restore.log"; fail "volume.sh printed no steps"; }
    sed 's/^/  typed: /' "$work/steps"
    bash -euo pipefail "$work/steps" > "$work/volume.log" 2>&1 || { tail -20 "$work/volume.log"; fail "a step that volume.sh printed failed"; }
    [ "$(runs_on)" = 16 ] || fail "the copy runs on another PostgreSQL"
    [ "$(query -c "SELECT count(*) FROM pg_class WHERE relname = 'made_after_the_copy'" </dev/null)" = 0 ] || fail "the copy was not put back"
    drive survives
  done
  cd /
  echo "PASS  a copy of the volume made on PostgreSQL 16 goes back after the move, by the steps volume.sh prints"
  ;;

pgdeploy)
  # As our own prod is: the agent on the machine's own network, and deployed with the Makefile.
  earlier=2027.01.0
  on_sixteen
  server=$(sed -n 's/^FRONT_NGINX_ADDRESS=//p' .env); server="${server%.*}.20"
  sed -i -e "s/^ALLOWED_HOSTS=.*/&,$server/" -e 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=nginx,standalone-agent/' .env
  printf '%s\n' "FRONT_SERVER_ADDRESS=$server" "LUXSWIRL_SERVER_URL=http://$server:9000" BUNDLED_AGENT=0 >> .env
  drive target "$server:9000"
  ./setup.sh > "$work/host.log" 2>&1 || { tail -20 "$work/host.log"; fail "setup did not move the agent to this machine's network"; }
  drive survives
  host="luxswirl_agent_host$STACK_SUFFIX"
  git checkout -q install-test
  # The Makefile's own step, as it sends it to the node.
  env -u MAKEFLAGS -u MAKELEVEL make -s -C "$repo" --eval 'print-migrate: ; @printf "%s\n" $(call sq,$(prod_migrate_line))' print-migrate \
    VERSION="$newer" PROD_IMAGE="luxswirl-install-$run-backend" PROD_PROFILES="nginx standalone-agent" > "$work/migrate.sh"
  grep -q 'alembic' "$work/migrate.sh" || fail "the Makefile has no migration step to run"
  every() { docker ps -a --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME" --format '{{.ID}}' | sort; }

  echo "== a deploy that skips the move is refused by its migration, and recreates nothing"
  before=$(every)
  if new bash "$work/migrate.sh" > "$work/deploy.log" 2>&1 </dev/null; then fail "the deploy migrated a database on PostgreSQL 16"; fi
  grep -q './database.sh move' "$work/deploy.log" || { tail "$work/deploy.log"; fail "the deploy did not say what comes first"; }
  [ "$before" = "$(every)" ] || fail "a refused deploy recreated something"

  echo "== the move, by hand, with the agent running through it"
  agent=$(docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$host")
  ./backup.sh "$work/on16" >/dev/null
  from=$(query -c 'SELECT now()' </dev/null)
  ./database.sh move > "$work/moved.log" 2>&1 || { tail "$work/moved.log"; fail "the database did not move"; }
  till=$(query -c 'SELECT now()' </dev/null)
  [ "$(runs_on)" = 18 ] || fail "the database is not on PostgreSQL 18"
  timeout 90 bash -c "until [ \"\$(docker inspect -f '{{.State.Health.Status}}' luxswirl_server$STACK_SUFFIX)\" = healthy ]; do sleep 1; done" || fail "the server does not run after the move"
  drive survives
  [ "$agent" = "$(docker inspect -f '{{.Id}} {{.State.StartedAt}}' "$host")" ] || fail "the move started the agent again"
  # What it measured while the database was copied comes after it.
  during="SELECT count(*) FROM check_results WHERE timestamp > '$from'::timestamptz + interval '5 seconds' AND timestamp < '$till'::timestamptz - interval '5 seconds'"
  timeout 120 bash -c "until [ \"\$(docker exec luxswirl_timescaledb$STACK_SUFFIX psql -XAt -U luxswirl -d luxswirl -c \"$during\")\" -gt 0 ]; do sleep 2; done" || fail "the agent's results of the time of the move did not come ($from to $till)"

  echo "== the deploy after it: its migration recreates nothing, and the new release starts"
  before=$(every)
  new bash "$work/migrate.sh" > "$work/deploy.log" 2>&1 </dev/null || { tail "$work/deploy.log"; fail "the deploy's migration failed after the move"; }
  [ "$before" = "$(every)" ] || fail "the deploy's migration recreated something"
  sed -i "s/^TAG=.*/TAG=$newer/" .env
  new docker compose up -d --wait --wait-timeout 180 > "$work/deploy.log" 2>&1 || { tail "$work/deploy.log"; fail "the new release did not start"; }
  quietly docker compose restart nginx
  [ "$(runs_on)" = 18 ] || fail "the deploy left the database on another PostgreSQL"
  drive survives
  cd /
  echo "PASS  a deploy waits for the move, which the agent runs through, and then goes on by the Makefile's own steps"
  ;;

pgstates)
  git clone -q "$work/origin.git" "$work/luxswirl"
  # Two at a time, each with a volume and containers of its own.
  red=0 kids=
  for groups in "copies gone cut hba" "moved chosen killed behind own"; do
    # shellcheck disable=SC2086  # a list of groups
    STATES_NAME="luxswirl-install-$run-${groups%% *}" "$repo/tests/install/states_test.sh" "$work/luxswirl" $groups > "$work/${groups%% *}.log" 2>&1 & kids+=" ${groups%% *}=$!"
  done
  for kid in $kids; do wait "${kid#*=}" || { red=1; echo "--- ${kid%=*}"; cat "$work/${kid%=*}.log"; }; done
  [ "$red" = 0 ] || fail "a database in the volume is taken for another"
  echo "PASS  LuxSwirl's own database is known from any other in its volume, whatever lies there"
  ;;

leftovers)
  "$repo/tests/install/leftovers_test.sh"
  echo "PASS  nothing is left on this machine by a part that passed, failed, was stopped or was killed"
  ;;

makes)
  # For leftovers_test.sh: one of each thing that a part makes, and then the end it is told to have.
  proxy_network
  docker network create --label "luxswirl.project=$COMPOSE_PROJECT_NAME" "luxswirl-front-range-$run" >/dev/null
  docker network create --label "com.docker.compose.project=luxswirl-$second" "luxswirl-${second}_luxswirl-front" >/dev/null
  for project in $(leftovers projects "$run"); do
    docker run -d --name "luxswirl-made-$project" --label "com.docker.compose.project=$project" -v "luxswirl_${project}_db_data:/v" -v /unnamed nginx:1.31-alpine sleep 600 >/dev/null
    docker run -d --name "luxswirl-move-$project-from" -v "luxswirl_${project}_kept:/v" nginx:1.31-alpine sleep 600 >/dev/null
  done
  docker run -d --name "luxswirl-install-$run-copies-other" -v "luxswirl_${run}_db_data:/v" -v "luxswirl_${second}_agent_reports:/w" nginx:1.31-alpine sleep 600 >/dev/null
  # As volume.sh names one, after its own process.
  mkdir "$work/copy"
  docker run -d --name "luxswirl-volume-$$" -v "$work/copy:/copy:ro" -v /unnamed nginx:1.31-alpine sleep 600 >/dev/null
  for image in "luxswirl-install-$run-backend:9999.$$" "luxswirl-install-$run-agent:9999.$$" "luxswirl-install-$run-timescaledb:latest-pg18"; do
    leftovers image "$run" "$image"
    docker tag nginx:1.31-alpine "$image"
  done
  # What a script does to put things right goes on by itself, whatever ends the script.
  setsid bash -c "for _ in 1 2 3 4 5 6 7 8 9 10; do sleep 1; docker volume create luxswirl_${run}_db_data; done" >/dev/null 2>&1 </dev/null & disown
  echo "made $run"
  case "${MAKES:-pass}" in
    pass) echo "PASS  one of each was made";;
    fail) fail "as it was told to";;
    stop) false;;
    quit) exit 7;;
    wait) sleep 600;;
  esac
  ;;

remote)
  # The operator's own PostgreSQL, on a network of its own, with a certificate for db.example.
  docker network create "$proxy" >/dev/null
  mkdir "$work/tls"
  certificates() { docker run --rm -i --network none --entrypoint python "$server_image" -I - db.example < "$repo/tests/install/certificate.py"; }
  certificates > "$work/both.pem"
  sed '/END CERT/q' "$work/both.pem" > "$work/tls/ca.pem"
  sed '1,/END CERT/d' "$work/both.pem" > "$work/tls/server.pem"
  certificates > "$work/both.pem"
  sed '/END CERT/q' "$work/both.pem" > "$work/tls/another-ca.pem"
  chmod 755 "$work/tls"; chmod 644 "$work"/tls/*
  # shellcheck disable=SC2016  # for the container's shell
  docker run -d --rm --name "luxswirl-remote-$run" --label "com.docker.compose.project=$COMPOSE_PROJECT_NAME" --network "$proxy" \
    -e POSTGRES_USER=mine -e POSTGRES_PASSWORD=my-own -e POSTGRES_DB=luxswirl --tmpfs /var/lib/postgresql -v "$work/tls:/tls:ro" --entrypoint bash \
    timescale/timescaledb:latest-pg18 -c 'install -o postgres -m 600 /tls/server.pem /tmp/server.pem && exec docker-entrypoint.sh "$@"' - \
    postgres -c shared_preload_libraries=timescaledb,pg_stat_statements -c log_connections=authorization -c ssl_cert_file=/tmp/server.pem -c ssl_key_file=/tmp/server.pem >/dev/null
  own() { docker exec -i "luxswirl-remote-$run" psql -X -q -v ON_ERROR_STOP=1 -h 127.0.0.1 -U mine -d luxswirl -tAc "$1" </dev/null; }
  for _ in $(seq 1 120); do
    if own "SELECT 1" >/dev/null 2>&1; then break; fi
    sleep 1
  done
  # Every login there but this test's own, as PostgreSQL logs it: refused ones too.
  logins() { docker logs "luxswirl-remote-$run" 2>&1 | grep -E 'connection authorized|FATAL' | grep -vE 'application_name=psql|\[local\]|starting up|background worker' || :; }

  git clone -q https://github.com/luxardolabs/luxswirl.git "$work/luxswirl"
  cd "$work/luxswirl"
  ./setup.sh 127.0.0.1.example.com --no-start >/dev/null
  domain=127.0.0.1.example.com
  # The name the server finds it by, the authority it is given, and options of the address, which
  # take the place of DATABASE__TLS.
  leads_to() {
    sed -i '/^DATABASE__/d' .env
    printf '%s\n' "DATABASE__URL=postgresql+asyncpg://mine:my-own@$1:5432/luxswirl${3:-}" "DATABASE__APP_URL=postgresql+asyncpg://luxswirl_app:its-own@$1:5432/luxswirl${3:-}" >> .env
    [ -n "${3:-}" ] || printf '%s\n' DATABASE__TLS=true DATABASE__TLS_CA_FILE=/app/database-ca.pem >> .env
    cat > compose.override.yml <<EOF
services:
  luxswirl_server:
    volumes:
      - $work/tls/$2:/app/database-ca.pem:ro
    extra_hosts:
      - "$1:$(docker inspect --format "{{(index .NetworkSettings.Networks \"$proxy\").IPAddress}}" "luxswirl-remote-$run")"
    networks:
      own: {}
networks:
  own:
    name: $proxy
    external: true
EOF
  }
  refused() {
    if ./setup.sh > "$work/first.log" 2>&1; then fail "LuxSwirl was installed on a database server $1"; fi
    grep -q "$2" "$work/first.log" || { tail -20 "$work/first.log"; fail "setup did not say why it refused a database server $1"; }
    [ -z "$(logins | grep -v 'user=mine database=luxswirl application_name=psql')" ] || fail "LuxSwirl sent a login to a database server $1: $(logins)"
    echo "refused, a server $1: $(grep -m 1 "$2" "$work/first.log")"
  }

  echo "== a server that offers no TLS, has another's name or an unknown authority hears no login"
  leads_to db.example ca.pem
  refused "that offers no TLS" 'rejected SSL upgrade'
  own "ALTER SYSTEM SET ssl = on"; own "SELECT pg_reload_conf()" >/dev/null; sleep 2
  [ "$(own 'SHOW ssl')" = on ] || fail "the operator's PostgreSQL offers no TLS, so this shows nothing"
  leads_to another.example ca.pem
  refused "with a certificate for another name" 'certificate is not valid for'
  leads_to db.example another-ca.pem
  refused "whose authority is unknown" 'certificate verify failed'

  echo "== with its own authority's file, LuxSwirl installs there, and every connection is encrypted"
  leads_to db.example ca.pem
  ./setup.sh > "$work/first.log" 2>&1 || { tail -20 "$work/first.log"; fail "LuxSwirl did not install on a database with a certificate"; }
  drive admin "$(sed -nE 's/.*[Tt]oken[: ]+([A-Za-z0-9_-]{16,}).*/\1/p' "$work/first.log" | tail -1)" >/dev/null
  # The driver's own connection, which updates TimescaleDB, and has no cause to here.
  docker compose exec -T -e AT="postgresql+asyncpg://mine:my-own@db.example:5432/luxswirl" luxswirl_server python -c 'import asyncio, os; from app.crud.timescale_update_crud import TimescaleUpdateCRUD as T; asyncio.run(T.update(os.environ["AT"]))' </dev/null || fail "TimescaleDB cannot be updated over TLS"
  encrypted() {
    for who in mine luxswirl_app; do logins | grep "authorized: user=$who " >/dev/null || fail "$1: nobody signed in as $who, so this shows nothing"; done
    plain=$(logins | grep authorized: | grep -v 'SSL enabled' || :)
    [ -z "$plain" ] || fail "$1: LuxSwirl signed in without TLS: $plain"
  }
  encrypted "with DATABASE__TLS"
  says() { docker compose logs --no-log-prefix luxswirl_server 2>&1 | grep -c 'connection to the database leaves this container' || :; }
  [ "$(says)" = 0 ] || fail "the server warns of a connection that is verified"

  echo "== backup.sh, which is for compose.yml's own database, says so, and an upgrade goes on without it"
  if ./backup.sh "$work/backups" > "$work/backup.log" 2>&1; then fail "a backup was made of a database the server does not use"; fi
  grep -q "database is one of your own" "$work/backup.log" || { cat "$work/backup.log"; fail "backup.sh did not say whose database it cannot back up"; }
  if ./database.sh move > "$work/move.log" 2>&1; then fail "database.sh moved a database the server does not use"; fi
  grep -q "database is one of your own" "$work/move.log" || { cat "$work/move.log"; fail "database.sh did not say whose database it cannot move"; }
  sed -i 's/^TAG=.*/TAG=2027.01.0/' .env
  ./setup.sh > "$work/again.log" 2>&1 || { tail -20 "$work/again.log"; fail "an upgrade on a database of the operator's own failed"; }
  grep -q "database is one of your own (DATABASE__URL): it is neither moved nor backed up here" "$work/again.log" || fail "the upgrade did not say that it made no backup"
  drive links

  echo "== an address that asks for TLS itself works as it did, and the server says once what it lacks"
  leads_to db.example ca.pem '?ssl=require'
  ./setup.sh > "$work/again.log" 2>&1 || { tail -20 "$work/again.log"; fail "an address with ?ssl=require does not work"; }
  encrypted "with ?ssl=require"
  [ "$(says)" = 1 ] || fail "the server says $(says) times that nothing verifies its database"
  cd /
  echo "PASS  a database on another machine is reached over verified TLS alone, and no other server hears a login"
  ;;

settings)
  git clone -q "$work/origin.git" "$work/luxswirl"
  cd "$work/luxswirl"
  unset HTTP_PORT STACK_SUFFIX
  resolves() { docker compose "$@" config -q; }
  if resolves 2>/dev/null; then fail "compose resolved with no TAG: it would run an unnamed version"; fi
  # `make prod-deploy` installs .env.prod on the node as .env, and nothing else.
  printf 'TAG=1\nPOSTGRES_PASSWORD=x\nCOMPOSE_PROFILES=nginx\n' > .env
  if resolves 2>"$work/front.log"; then fail "compose resolved with no address for the front: the server would believe whatever has none"; fi
  grep -q FRONT_NGINX_ADDRESS "$work/front.log" || fail "compose did not say the front's address is missing"
  printf 'FRONT_SUBNET=10.99.7.0/24\nFRONT_NGINX_ADDRESS=10.99.7.10\n' >> .env
  resolves || fail "an env file installed as .env does not resolve"
  for name in LOG__LEVEL LOG_LEVEL; do
    env -u LOG__LEVEL -u LOG_LEVEL "$name=DEBUG" docker compose config luxswirl_agent | grep -E "^ {6}$name: DEBUG\$" >/dev/null || fail "$name does not reach the agent"
  done
  # An install set up by hand before setup.sh: .env.prod, naming itself.
  { cat .env; echo ENV=prod; } > .env.prod; rm .env
  resolves --env-file .env.prod --profile nginx || fail "an existing .env.prod install does not resolve"
  refuses() { local why=$1; shift; if ./setup.sh "$@" --no-start >/dev/null 2>&1; then fail "setup.sh $why"; fi; }
  refuses "ran over an install set up by hand" example.com
  rm .env.prod
  # A database whose password is not here: a new one would lock it.
  docker volume create "luxswirl_${VOLUME_PREFIX}db_data" >/dev/null
  refuses "made new secrets over an existing database" example.com
  docker volume rm "luxswirl_${VOLUME_PREFIX}db_data" >/dev/null
  # shellcheck disable=SC2016  # the text itself, never run
  for bad in https://example.com example.com/x 'a b' '$(id)'; do refuses "took $bad for a domain" "$bad"; done
  refuses "took a word for the proxy's address" example.com --proxy-network bridge --proxy-from traefik
  refuses "took a missing certificate directory" example.com --ssl-dir ./nowhere
  refuses "took a port there is not" example.com --port 99999
  [ ! -e .env ] || fail "a refused setup left a .env"

  is() { [ "$(sed -n "s/^$1=//p" .env)" = "$2" ] || fail "$3: $1 is $(sed -n "s/^$1=//p" .env)"; }
  settle() { ./setup.sh "$@" --no-start >/dev/null || fail "setup.sh $* was refused"; }
  settle; is HTTP_PORT 127.0.0.1:9000 "an install for this machine alone"
  # Three quarters of the machine's memory, and what somebody wrote there stays.
  is DB_MEM_LIMIT "$(docker info --format '{{.MemTotal}}' | awk '{ printf "%d", $1 * 3 / 4 / 1048576 }')m" "a new install"
  sed -i 's/^DB_MEM_LIMIT=.*/DB_MEM_LIMIT=0/' .env; settle; is DB_MEM_LIMIT 0 "a limit the operator turned off"
  TAG=1 FRONT_NGINX_ADDRESS=192.0.2.10 docker compose config timescaledb > "$work/unlimited"
  ! grep "^    mem_limit" "$work/unlimited" || fail "a limit that is turned off is one"
  settle --port 9443; is HTTP_PORT 127.0.0.1:9443 "an install for this machine alone, on another port"
  settle a.example.com; is HTTP_PORT 9443 "an install tried on this machine, then given a name"
  settle localhost; is HTTP_PORT 127.0.0.1:9443 "an install taken back to this machine alone"; rm .env
  # A shell's own ENV, which sh reads as a startup file, is not an environment's name.
  ENV=/etc/shinit settle a.example.com
  is HTTP_PORT 9000 "an install with a domain"
  secret=$(grep ^POSTGRES_PASSWORD= .env)
  printf '%s\n' BUNDLED_AGENT=0 LUXSWIRL_SERVER_URL=https://a.example.com:9000 >> .env
  sed -i 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=nginx,standalone-agent/' .env
  settle b.example.com --port 9443
  is LUXSWIRL_SERVER_URL https://b.example.com:9443 "the agent on this machine's network, after a changed domain and port"
  sed -i 's#^LUXSWIRL_SERVER_URL=.*#&/#' .env; before=$(cksum < .env)
  settle; [ "$before" = "$(cksum < .env)" ] || fail "a run with no option changed .env"
  # Its new address written first, and then the port.
  sed -i 's#^LUXSWIRL_SERVER_URL=.*#LUXSWIRL_SERVER_URL=https://b.example.com:9444#' .env
  ! ./setup.sh --port 9444 --no-start | grep LUXSWIRL_SERVER_URL || fail "setup asked about an address that is right"
  # On loopback, for a proxy on this machine, the name leads elsewhere than to that port.
  ./setup.sh --port 127.0.0.1:9443 --no-start | grep LUXSWIRL_SERVER_URL >/dev/null || fail "setup did not say that the agent's address may lead nowhere"
  settle --port 9443
  sed -i -e '/^BUNDLED_AGENT=/d' -e '/^LUXSWIRL_SERVER_URL=/d' .env
  is ALLOWED_HOSTS b.example.com,luxswirl_server "a changed domain"
  is SERVER__CORS_ORIGINS '["https://b.example.com:9443"]' "a changed domain and port"
  [ "$secret" = "$(grep ^POSTGRES_PASSWORD= .env)" ] || fail "a changed domain made a new password"
  sed -i -e 's/^ALLOWED_HOSTS=.*/ALLOWED_HOSTS=b.example.com,mine.example.com/' -e 's/^COMPOSE_PROFILES=.*/COMPOSE_PROFILES=nginx,chronosphere/' .env
  settle; is ALLOWED_HOSTS b.example.com,mine.example.com,luxswirl_server "the agent's name for the server, left out"
  settle --proxy-network bridge --proxy-from 172.17.0.9/16
  is COMPOSE_PROFILES chronosphere,proxy "another profile beside the front"
  is PROXY_FROM 172.17.0.9 "an address copied with its mask"
  is SERVER__CORS_ORIGINS '["https://b.example.com"]' "an install moved behind a proxy"
  mkdir elsewhere && mv .env elsewhere/settings && ln -s elsewhere/settings .env
  chmod 640 elsewhere/settings
  settle d.example.com; [ "$(stat -c %a elsewhere/settings)" = 640 ] || fail "setup changed who can read .env"
  [ -L .env ] && grep -qx LUXSWIRL_DOMAIN=d.example.com elsewhere/settings || fail "a linked .env was replaced"
  rm .env && mv elsewhere/settings .env
  mkdir certs && touch certs/fullchain.pem certs/privkey.pem
  settle --ssl-dir certs; is NGINX_SSL_DIR "$PWD/certs" "a relative certificate directory"
  # From the example, whose blanks setup fills.
  cp .env.example .env; chmod 644 .env; settle c.example.com
  is DATABASE__URL "postgresql+asyncpg://luxswirl:$(sed -n 's/^POSTGRES_PASSWORD=//p' .env)@timescaledb:5432/luxswirl" "a copy of .env.example"
  is ALLOWED_HOSTS c.example.com,luxswirl_server "a copy of .env.example"
  [ "$(sed -n 's/^POSTGRES_PASSWORD=//p' .env | wc -c)" -gt 40 ] || fail "a copy of .env.example got no password"
  printf 'POSTGRES_PASSWORD=p@ss/word\n' > .env
  refuses "took a password that breaks the database's address" example.com
  cp .env.example .env; settle c.example.com
  echo 'OTEL_EXPORTER_OTLP_ENDPOINT=https://me:mine@otlp.example.com' >> .env
  refuses "took a collector's login that the agent would be given too" c.example.com
  sed -i '/^OTEL_EXPORTER_OTLP_ENDPOINT=/d' .env
  [ -z "$(find .env -perm /077)" ] || fail "other users can read .env"

  echo "== an override that compose refuses is said at once, with nothing changed and nothing left"
  refused_override() {
    local why=$1 says=$2 before after; shift 2
    before=$(cksum .env 2>/dev/null || :)
    if ./setup.sh "$@" > "$work/override.log" 2>&1; then fail "setup took $why"; fi
    grep -q "$says" "$work/override.log" && grep -q 'Nothing was changed' "$work/override.log" || { cat "$work/override.log"; fail "setup did not say why it stopped at $why"; }
    after=$(cksum .env 2>/dev/null || :)
    [ "$before" = "$after" ] || fail "setup changed .env before it refused $why"
    after=$(find . -maxdepth 1 \( -name '.env.trial.*' -o -name '.env.before.*' \))
    [ -z "$after" ] || fail "setup left $after at $why"
  }
  # As a guide of the releases before told people to give a service more memory.
  limits() { printf 'services:\n  %s:\n    deploy:\n      resources:\n        limits:\n          memory: 2G\n' "$1" > compose.override.yml; }
  cp .env "$work/settings"
  # The database's has no value until setup writes one, and a front's counts where it is the one to run.
  sed -i '/^DB_MEM_LIMIT=/d' .env
  limits luxswirl_server; refused_override "a limit in deploy" "can't set distinct values.*" --no-start
  grep -q SERVER_MEM_LIMIT "$work/override.log" || fail "setup did not say what to write in place of the limit"
  limits timescaledb; refused_override "a limit of the database in deploy" "can't set distinct values" --no-start
  limits nginx_proxy; refused_override "a limit of the front it is to have" "can't set distinct values" --proxy-network bridge --proxy-from 172.17.0.9 --no-start
  ./setup.sh --no-start >/dev/null || fail "setup refused a limit of a front that is not there"
  printf 'services:\n  luxswirl_server:\n    environment: {X: "postgresql://a:hush@b/${c"}\n' > compose.override.yml
  refused_override "an override that is not compose's" 'invalid interpolation format' --no-start
  ! grep -q hush "$work/override.log" || fail "setup printed a login out of an override"
  rm .env; limits luxswirl_server; refused_override "a limit in deploy, on a new install" "can't set distinct values" d.example.com --no-start
  [ ! -e .env ] || fail "a refused setup left a .env"
  cp "$work/settings" .env
  printf 'services:\n  luxswirl_server:\n    cpus: 2\n' > compose.override.yml
  : > .env.trial.999999999
  ./setup.sh --no-start >/dev/null || fail "setup refused a limit of processors"
  [ ! -e .env.trial.999999999 ] || fail "setup left a trial file of a run that was killed"
  rm compose.override.yml

  # An image built in an install's directory is sent none of its secrets or data. (`tar` prints
  # what the build was given.)
  private=".env .env.prod env.prod.old before-upgrade.dump backups/b/env data/agent/key nginx/ssl/privkey.pem .install-test/x"
  for f in $private; do mkdir -p "$(dirname "$f")"; echo secret > "$f"; done
  printf 'FROM scratch\nCOPY . /\n' > "$work/context.Dockerfile"
  docker build -q -f "$work/context.Dockerfile" --output "type=tar,dest=$work/context.tar" . >/dev/null
  sent=$(tar -tf "$work/context.tar")
  grep -qx apps/backend/app/main.py <<< "$sent" || fail "the build was sent no source, so this shows nothing"
  for f in $private; do ! grep -qx "$f" <<< "$sent" || fail "an image build is sent $f"; done

  stale=$(grep -rnoE 'luxswirl-(agent|backend):[A-Za-z0-9._-]+' README.md SECURITY.md docs | grep -v ":$(cat VERSION)\$" || :)
  [ -z "$stale" ] || { echo "$stale"; fail "the docs name an image of another release than VERSION"; }
  # Each service the docs start, stop or read the log of is one compose.yml has.
  known=" $(TAG=x POSTGRES_PASSWORD=x FRONT_NGINX_ADDRESS=192.0.2.10 docker compose --profile '*' config --services 2>/dev/null | tr '\n' ' ')"
  for s in $(grep -rhoE 'docker compose[^`|&;]* (up -d|restart|stop|start|logs|exec|pull)( -[A-Za-z-]+)* [a-z][a-z_]+' README.md docs | awk '{ print $NF }' | sort -u); do
    case "$known" in *" $s "*) ;; *) fail "the docs name a compose service $s, and there is none";; esac
  done
  tests/install/backup_heartbeat_test.sh .
  tests/install/scripts_test.sh .
  echo "PASS  every documented env file resolves, setup writes what it says and refuses what it must"
  ;;
*) fail "no part $mode";;
esac
