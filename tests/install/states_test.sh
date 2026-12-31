#!/usr/bin/env bash
# Which database of a volume is LuxSwirl's own: every state database.sh and the health check of
# compose.yml can find one in, by the table at the top of database.sh.
#
#   states_test.sh <a clone> [GROUP...]      a group stands alone; with none, all
#
# The database alone is started, as compose.yml has it, with a few tables like LuxSwirl's, so a move
# takes seconds. Each row says who recorded it, so what a database holds says which one it is.
# install_test.sh runs this as its `pgstates` part. STATES_NAME names the containers and volumes.
set -euo pipefail

clone=$(cd "${1:?give a clone of the repository}" && pwd); shift
groups=${*:-copies moved chosen gone cut killed hba behind own}
name=${STATES_NAME:-luxswirl-states-$$}
work=$(mktemp -d "${TMPDIR:-/tmp}/luxswirl-states.XXXXXX")
export COMPOSE_PROJECT_NAME=$name STACK_SUFFIX="_$name" VOLUME_PREFIX="${name}_"
vol="luxswirl_${name}_db_data" db="luxswirl_timescaledb$STACK_SUFFIX"
new_image=timescale/timescaledb:latest-pg18
fail() { echo "FAIL  $*"; [ ! -s "$work/log" ] || { echo "--- the last command said"; tail -n 25 "$work/log"; }; exit 1; }
gone() {
  docker ps -aq --filter "label=com.docker.compose.project=$name" | xargs -r docker rm -fv > /dev/null
  docker rm -fv "luxswirl-move-$name-look" "luxswirl-move-$name-look-as-defined" "luxswirl-move-$name-from" "luxswirl-move-$name-to" "$name-other" > /dev/null 2>&1 || :
}
cleanup() {
  local status=$?
  trap - EXIT
  gone
  docker network ls -q --filter "label=com.docker.compose.project=$name" | xargs -r docker network rm > /dev/null
  docker volume rm "$vol" "luxswirl_${name}_kept" > /dev/null 2>&1 || :
  rm -rf "$work"
  exit "$status"
}
trap cleanup EXIT

mkdir "$work/install"; cd "$work/install"
cp "$clone"/{compose.yml,database.sh,backup.sh,volume.sh} .
printf 'TAG=1\nPOSTGRES_PASSWORD=the-password\nFRONT_NGINX_ADDRESS=192.0.2.10\n' > .env
# The health check itself is compose.yml's, asked more often.
printf 'services:\n  timescaledb:\n    healthcheck: {interval: 1s, retries: 30}\n    mem_limit: 2g\n' > compose.override.yml
cp compose.override.yml "$work/override"
# A release on PostgreSQL 16, as far as its database goes. OLD_IMAGE and OLD_PGDATA vary it.
older() {
  printf 'services:\n  timescaledb:\n    image: %s\n    environment: {PGDATA: %s}\n    volumes: !override ["luxswirl_db_data:/var/lib/postgresql/data"]\n    healthcheck: {test: ["CMD-SHELL", "PGPASSWORD=$$POSTGRES_PASSWORD psql -h 127.0.0.1 -U luxswirl -d luxswirl -c \\"SELECT 1\\""]}\n' \
    "${OLD_IMAGE:-timescale/timescaledb:latest-pg16}" "${OLD_PGDATA:-/var/lib/postgresql/data}" > "$work/older.yml"
  docker compose -f compose.yml -f compose.override.yml -f "$work/older.yml" up -d --wait --no-deps timescaledb > "$work/log" 2>&1 || fail "the older release did not start"
}
q() { docker exec -e PGPASSWORD=the-password "$db" psql -X -q -v ON_ERROR_STOP=1 -U luxswirl -d "${2:-luxswirl}" -tAc "$1" < /dev/null; }
in_vol() { docker run --rm --user 0 --network none -v "$vol:/v" --entrypoint sh "$new_image" -c "cd /v && $1"; }
stop() { docker stop -t 60 "$db" > /dev/null; }
down() { docker compose down > /dev/null 2>&1; }
record() { q "INSERT INTO agents VALUES ('$1')"; }
tables() {
  q "CREATE TABLE alembic_version (version_num text)"; q "INSERT INTO alembic_version VALUES ('one')"
  q "CREATE TABLE agents (name text)"
  q "CREATE TABLE readings (at timestamptz NOT NULL, n int)"; q "SELECT create_hypertable('readings', 'at')" > /dev/null
  q "INSERT INTO readings SELECT now() - n * interval '1 day', n FROM generate_series(1, 5) n"
  record "$1"
}
fresh_volume() { gone; docker volume rm "$vol" > /dev/null 2>&1 || :; docker volume create "$vol" > /dev/null; cp "$work/override" compose.override.yml; }
# The whole volume, kept under a name, and put back with no container of its own left.
kept() { docker run --rm --user 0 --network none -v "$vol:/v" -v "luxswirl_${name}_kept:/k" --entrypoint sh "$new_image" -c "$1"; }
keep() { kept "rm -rf /k/$1 && cp -a /v /k/$1"; }
again_from() { gone; cp "$work/override" compose.override.yml; kept "find /v -mindepth 1 -delete && cp -a /k/$1/. /v/"; }

# Moved to 18, with a record made there, beside the one it was moved from and two copies.
make_moved() {
  again_from old_and_copy; kept 'cp -a /k/fresh_and_18/copy18 /v/copy18'
  runs ./database.sh move || fail "a 16 beside two copies did not move"
  serves "moved beside two copies" "before on16"
  record on18; stop; keep moved_and_both
}

runs() { "$@" > "$work/log" 2>&1; }
# The database compose.yml starts, as LuxSwirl does, is ready, and holds what these recorded.
serves() {
  runs docker compose up -d --wait --wait-timeout 90 --no-deps timescaledb || fail "$1: the database is not ready: $(docker inspect --format '{{range .State.Health.Log}}{{.Output}}{{end}}' "$db" | tail -n 2)"
  holds "$1" 18 "$2"
}
holds() {
  local has; has="$(q 'SHOW server_version_num' | cut -c1-2) $(q "SELECT string_agg(name, ' ' ORDER BY name) FROM agents")"
  [ "$has" = "$2 $3" ] || fail "$1: LuxSwirl is on another database: PostgreSQL and records are '$has', not '$2 $3'"
}
goes_on() { runs ./database.sh check || fail "$1: LuxSwirl's own database is refused"; }
refused() {
  local why=$1 says=$2; shift 2
  if runs "$@"; then fail "$why: it was not refused"; fi
  grep -qE -- "$says" "$work/log" || fail "$why: it did not say so"
}
never_ready() { if runs docker compose up -d --wait --wait-timeout 70 --no-deps timescaledb; then fail "$1 was taken for ready"; fi; }
is_marked() { timeout 40 sh -c "until docker exec $db sh -c 'grep -qx \$PGDATA \$PGDATA/luxswirl-database'; do sleep 1; done" 2> /dev/null || fail "$1: the database has no mark"; }
# A docker that, once, at the command that holds TEXT, does DOES and is killed with the script.
killed_at() {
  mkdir -p "$work/bin"; rm -f "$work/once"
  printf '#!/bin/sh\nPATH=${PATH#%s:}\ncase "$*" in *"%s"*) [ -e %s ] || { touch %s; %s; kill -9 $PPID; exit 137; };; esac\nexec docker "$@"\n' "$work/bin" "$1" "$work/once" "$work/once" "${2:-:}" > "$work/bin/docker"
  chmod +x "$work/bin/docker"
  if PATH="$work/bin:$PATH" runs ./database.sh "${@:3}"; then fail "${*:3} was not cut off at '$1', so this shows nothing"; fi
  [ -e "$work/once" ] || fail "${*:3} never came to '$1'"
}

# ── volumes to begin from ────────────────────────────────────────────────────
echo "== making the volumes to begin from"
fresh_volume
older; tables before; stop
# A cold copy as an operator makes one, and what LuxSwirl recorded after it.
in_vol 'mkdir copy16 && chmod 700 copy16 && chown 70:70 copy16 && cp -a $(ls -A | grep -vx copy16) copy16/'
docker start "$db" > /dev/null; sleep 4; record on16; stop
keep old_and_copy; in_vol 'rm -rf copy16'; keep old
fresh_volume
serves_new() { runs docker compose up -d --wait --wait-timeout 90 --no-deps timescaledb || fail "a new database did not start"; }
serves_new; tables fresh; is_marked "a new install"; stop
in_vol 'mkdir copy18 && cp -a 18/docker copy18/ && chown 70:70 copy18'
docker start "$db" > /dev/null; sleep 4; record live; stop
keep fresh_and_18

for group in $groups; do case "$group" in
copies)
  echo "== nothing in the volume"
  fresh_volume
  goes_on "an empty volume"; [ ! -s "$work/log" ] || fail "an empty volume was remarked on"
  runs ./database.sh start || fail "a new database did not start"
  tables new; is_marked "a new install"

  echo "== a new install, beside a copy of itself, one of a 16, and both"
  for beside in 18 16 both; do
    again_from fresh_and_18
    [ "$beside" = 18 ] || kept 'cp -a /k/old_and_copy/copy16 /v/copy16'
    [ "$beside" != 16 ] || in_vol 'rm -rf copy18'
    before=$(in_vol 'find copy* -type f | xargs cat | cksum')
    goes_on "beside $beside"; serves "beside $beside" "fresh live"
    runs ./database.sh start || fail "beside $beside: it does not start"
    runs ./database.sh move || fail "beside $beside: there is something to move"
    refused "beside $beside" 'nothing to choose' ./database.sh move-again
    runs ./database.sh remove-old || fail "beside $beside: remove-old failed"
    stop; goes_on "beside $beside, stopped"
    [ "$before" = "$(in_vol 'find copy* -type f | xargs cat | cksum')" ] || fail "a copy was touched"
  done
  echo "== the same, which was never marked"
  in_vol 'rm -f 18/docker/luxswirl-database copy18/docker/luxswirl-database'
  goes_on "with no mark, stopped"; serves "with no mark" "fresh live"; is_marked "with no mark"

  echo "== PGDATA names a copy: it is not served, and without PGDATA LuxSwirl's own is"
  again_from fresh_and_18
  printf '    environment: {PGDATA: /var/lib/postgresql/copy18/docker}\n' >> compose.override.yml
  refused "a copy by PGDATA" 'Take PGDATA out' ./database.sh check
  never_ready "a copy that PGDATA names"
  docker inspect --format '{{range .State.Health.Log}}{{.Output}}{{end}}' "$db" | grep 'a copy of the database in /var/lib/postgresql/18/docker' > /dev/null || fail "the health check does not say that it is a copy"
  cp "$work/override" compose.override.yml
  goes_on "PGDATA taken out"; serves "PGDATA taken out" "fresh live"

  echo "== LuxSwirl's own in a directory of the operator's: it stays there, and is missed without PGDATA"
  again_from fresh_and_18
  in_vol 'mkdir mine && mv 18/docker mine/docker && rmdir 18 && chown 70:70 mine'
  printf '    environment: {PGDATA: /var/lib/postgresql/mine/docker}\n' >> compose.override.yml
  serves "in a directory of its own" "fresh live"; is_marked "in a directory of its own"; goes_on "in a directory of its own"
  stop; cp "$work/override" compose.override.yml
  refused "PGDATA lost" 'PGDATA=/var/lib/postgresql/mine/docker' ./database.sh check
  never_ready "a new database beside LuxSwirl's own"
  refused "PGDATA lost, and an empty one made" 'PGDATA=/var/lib/postgresql/mine/docker' ./database.sh start
  printf '    environment: {PGDATA: /var/lib/postgresql/mine/docker}\n' >> compose.override.yml
  goes_on "PGDATA put back"; serves "PGDATA put back" "fresh live"
  ;;

moved)
  echo "== a 16, beside a copy of itself, an 18, both, and none"
  for beside in 16 18 both none; do
    case "$beside" in 18|none) again_from old;; *) again_from old_and_copy;; esac
    case "$beside" in 18|both) kept 'cp -a /k/fresh_and_18/copy18 /v/copy18';; esac
    goes_on "a 16 beside $beside"; grep -q 'It is moved' "$work/log" || fail "a 16 beside $beside is not to be moved"
    [ "$beside" = none ] || grep -q 'It stays there as it is' "$work/log" || fail "the copy beside is not named"
    # A nightly backup asks for the database before it is moved.
    runs ./database.sh start || fail "a 16 beside $beside does not start"
    holds "a 16 beside $beside" 16 "before on16"
  done
  echo "== the same, moved"
  make_moved
  for beside in 16 18 both none; do
    again_from moved_and_both
    case "$beside" in 16|none) in_vol 'mv copy18 /tmp/';; esac
    case "$beside" in 18|none) in_vol 'mv copy16 /tmp/';; esac
    goes_on "moved beside $beside"
    grep -q 'remove-old' "$work/log" || fail "moved beside $beside: nothing is said of the old one"
    runs ./database.sh remove-old || fail "moved beside $beside: the old one could not be removed"
    for turn in running stopped; do
      goes_on "the old one removed, beside $beside, $turn"
      ! grep -q remove-old "$work/log" || fail "a copy is taken for the old one"
      runs ./database.sh remove-old || fail "remove-old a second time"
      grep -q 'nothing left' "$work/log" || fail "remove-old took a copy for the old one"
      refused "the old one removed" 'nothing to choose' ./database.sh move-again
      serves "the old one removed, beside $beside" "before on16 on18"
      stop
    done
    [ "$beside" = none ] || in_vol "for c in \$(ls -d copy*); do [ -s \$c/global/pg_control ] || [ -s \$c/docker/global/pg_control ] || exit 1; done" || fail "remove-old took a copy"
  done

  ;;

chosen)
  echo "== used again on 16 since, beside both copies: each choice printed keeps what it says"
  make_moved
  for choice in 'move-again' 'remove-old recorded-on-16'; do
    again_from moved_and_both
    older; record back_on16; holds "gone back" 16 "back_on16 before on16"
    refused "both went on" 'two databases that both went on' ./database.sh check
    grep -qF "./database.sh $choice" "$work/log" || fail "it does not offer $choice"
    # A nightly backup meanwhile is of the one that is used.
    stop; runs ./database.sh start || fail "neither of two databases starts"
    holds "both, started" 16 "back_on16 before on16"
    if [ "$choice" != move-again ]; then
      # shellcheck disable=SC2086  # words
      refused "in use" 'in use, by' ./database.sh $choice; stop
    fi
    # shellcheck disable=SC2086  # words
    runs ./database.sh $choice || fail "$choice failed"
    runs ./database.sh move || fail "after $choice, a move is refused"
    case "$choice" in move-again) serves "$choice" "back_on16 before on16";; *) serves "$choice" "before on16 on18";; esac
    goes_on "after $choice"
  done

  echo "== an empty database in 18/docker, beside a 16 in a directory: set aside, by itself"
  again_from old
  in_vol 'mkdir mine && mv $(ls -A | grep -vx mine) mine/ && chown 70:70 mine && chmod 700 mine'
  OLD_PGDATA=/var/lib/postgresql/data/mine older; holds "in a directory" 16 "before on16"
  never_ready "an empty database beside a 16"
  runs ./database.sh start || fail "the 16 does not start again"
  holds "a backup's start beside an empty one" 16 "before on16"
  never_ready "an empty database beside a 16"
  goes_on "an empty one in 18/docker"; grep -q 'set aside' "$work/log" || fail "it does not say what becomes of the empty one"
  runs ./database.sh move || fail "a 16 beside an empty 18 did not move"
  serves "beside an empty one" "before on16"
  runs ./database.sh remove-old || fail "the old one could not be removed"
  runs ./database.sh remove-old set-aside || fail "the empty one could not be removed"
  serves "the empty one removed" "before on16"
  ;;

gone)
  echo "== only a copy is left: nothing starts empty beside it, and the steps printed bring it back"
  again_from fresh_and_18; in_vol 'rm -rf 18'
  refused "only a copy left" 'holds only a copy, in copy18/docker' ./database.sh check
  never_ready "an empty database beside a copy"
  refused "only a copy left, and an empty one made" 'holds only a copy' ./database.sh start
  down; in_vol 'mv 18/docker /tmp/ && mv copy18/docker 18/docker'
  goes_on "the copy in its place"; serves "the copy in its place" "fresh"

  echo "== an empty one of 16 beside LuxSwirl's own, written later, and no container of either"
  again_from old
  OLD_PGDATA=/var/lib/postgresql/data/empty older; down
  runs ./database.sh start || fail "beside an empty one of 16, LuxSwirl's own does not start"
  holds "beside an empty one of 16" 16 "before on16"

  echo "== two of 16, and nothing says which: the container that ran says it"
  again_from old_and_copy; down
  goes_on "a copy older than the one at the top"; down
  in_vol 'mkdir mine && mv $(ls -A | grep -vx -e mine -e copy16) mine/ && chown 70:70 mine && chmod 700 mine && mv copy16/* . && rmdir copy16'
  refused "a stale one at the top" 'nothing says which is' ./database.sh check
  OLD_PGDATA=/var/lib/postgresql/data/mine older; stop
  runs ./database.sh move || fail "the one that ran last did not move"
  serves "the one that ran last" "before on16"

  echo "== in use by a container that compose did not make"
  docker run -d --name "$name-other" --network none -v "$vol:/var/lib/postgresql/data" --entrypoint sleep timescale/timescaledb:latest-pg16 600 > /dev/null
  refused "a container of the operator's" "in use, by $name-other" ./database.sh remove-old
  grep -q "docker stop $name-other\\." "$work/log" || fail "it does not say which one to stop"
  docker rm -f "$name-other" > /dev/null
  docker run -d --name "$name-other" --network none -v "$vol:/data:ro" --entrypoint sleep nginx:1.31-alpine 600 > /dev/null
  refused "another container of the operator's" "in use, by $name-other" ./database.sh remove-old
  docker rm -f "$name-other" > /dev/null
  in_vol '[ -s mine/global/pg_control ]' || fail "remove-old took a database in use"
  ;;

cut)
  echo "== killed at each step that writes a mark, beside both copies"
  while IFS='|' read -r at does left; do
    again_from old_and_copy; kept 'cp -a /k/fresh_and_18/copy18 /v/copy18'
    older
    killed_at "$at" "$does" move
    # After a power cut nothing of it runs.
    docker rm -fv "luxswirl-move-$name-look" "luxswirl-move-$name-from" "luxswirl-move-$name-to" > /dev/null 2>&1 || :
    goes_on "killed at '$at'"
    [ "$(in_vol "[ -e 18/docker/luxswirl-database ] && echo new || echo old")" = "$left" ] || fail "killed at '$at', it is not left on the $left one"
    runs ./database.sh move || fail "killed at '$at', the next move failed"
    serves "killed at '$at'" "before on16"
  done <<'CUTS'
moved-from && echo|docker "$@"|old
mv moving 18/docker||old
mv moving 18/docker|docker "$@"|new
held && sync|docker "$@"|new
CUTS
  ;;

killed)
  make_moved
  echo "== killed in move-again, and in remove-old, and a restore cut off after that"
  for at in '|both' 'docker "$@"|old'; do
    again_from moved_and_both; older; record back_on16; stop
    killed_at "mv 18/docker 18/set-aside" "${at%|*}" move-again
    if [ "${at#*|}" = both ]; then refused "killed before move-again" 'both went on' ./database.sh check; runs ./database.sh move-again || fail "move-again failed"; fi
    runs ./database.sh move || fail "killed in move-again, the move failed"
    serves "killed in move-again" "back_on16 before on16"
  done
  for does in '' 'docker "$@"'; do
    again_from moved_and_both
    serves "before remove-old" "before on16 on18"
    killed_at "mv 18/marking 18/removing" "$does" remove-old
    goes_on "killed in remove-old"; serves "killed in remove-old" "before on16 on18"
  done
  again_from moved_and_both; serves "before remove-old" "before on16 on18"
  killed_at "rm -f global/pg_control" "docker exec luxswirl-move-$name-look sh -c 'cd /var/lib/postgresql && rm -rf global/pg_control base'" remove-old
  stop; in_vol 'mv 18/docker 18.whole && touch 18/restoring'
  refused "a restore cut off" 'a restore of this volume was cut off' ./database.sh check
  in_vol 'mv 18.whole 18/docker && rm 18/restoring'
  goes_on "restored"; ! grep -q 'move-again' "$work/log" || fail "a ruined copy is offered"
  in_vol '[ ! -e PG_VERSION ] && [ -s copy16/PG_VERSION ]' || fail "the removal was not finished, or took a copy"
  serves "restored" "before on16 on18"
  ;;

hba)
  echo "== pg_hba.conf asks for a password on the socket"
  again_from old; older
  docker exec "$db" sh -c 'sed -i "s/trust$/scram-sha-256/" "$PGDATA/pg_hba.conf" && ! grep -v "^#" "$PGDATA/pg_hba.conf" | grep trust'
  docker restart "$db" > /dev/null
  runs timeout 60 ./database.sh start || fail "the database is waited for, for ever"
  runs timeout 60 ./database.sh check || fail "a database that asks for a password cannot be judged"
  stop
  runs timeout 60 ./database.sh start || fail "a stopped database that asks for a password does not start"
  runs timeout 300 ./database.sh move || fail "a database that asks for a password does not move"
  serves "with a password on the socket" "before on16"
  docker exec "$db" sh -c 'grep -q "^local.*scram-sha-256" "$PGDATA/pg_hba.conf"' || fail "the move changed who may connect"
  echo "== and .env has another one: its own words, and no wait"
  q "ALTER ROLE luxswirl PASSWORD 'another'"
  refused "another password" 'password authentication failed for user' timeout 60 ./database.sh start
  echo "== a server that never has started: there is an end to the wait, with its own words"
  mkdir "$work/slow"
  printf '#!/bin/sh\n' > "$work/slow/sleep"
  printf '#!/bin/sh\nPATH=${PATH#%s:}\ncase "$*" in "exec "*" sh -c"*"SELECT 1"*) echo "FATAL:  the database system is starting up" >&2; exit 2;; esac\nexec docker "$@"\n' "$work/slow" > "$work/slow/docker"
  chmod +x "$work/slow/sleep" "$work/slow/docker"
  refused "a server that never has started" 'does not answer after .*starting up' env PATH="$work/slow:$PATH" timeout 300 ./database.sh start
  ;;

own)
  echo "== the server is on a database of the operator's own: this one is not moved by hand, and setup.sh moves it, empty as it is"
  fresh_volume
  older
  printf 'DATABASE__URL=postgresql+asyncpg://mine:x@db.example.com:5432/luxswirl\n' >> .env
  refused "by hand" "database is one of your own .*moves compose.yml's alone" ./database.sh move
  runs ./database.sh check || fail "an empty database of 16 cannot be moved"
  runs ./database.sh move --hold=mine || fail "setup.sh cannot move the database that its containers wait for"
  runs docker compose up -d --wait --wait-timeout 90 --no-deps timescaledb || fail "the moved database is not ready"
  [ "$(q 'SHOW server_version_num' | cut -c1-2)" = 18 ] || fail "it is not on PostgreSQL 18"
  sed -i '/^DATABASE__URL=/d' .env

  echo "== its settings are for the memory it may take, and an operator's own stay"
  fresh_volume
  # The release before sets no limit, and the image wrote its settings for all of this machine.
  sed -i '/mem_limit/d' compose.override.yml
  older; tables before
  printf '    mem_limit: 1536m\n    environment: {TS_TUNE_MAX_CONNS: 77}\n' >> compose.override.yml
  q "ALTER SYSTEM SET random_page_cost = 1.7"; q "SELECT pg_reload_conf()" > /dev/null
  runs ./database.sh move || fail "a database with a small limit did not move"
  grep -qx random_page_cost "$work/log" && ! grep -qx shared_buffers "$work/log" || fail "it takes the image's settings for the operator's"
  serves "within a limit" before
  has="$(q 'SHOW shared_buffers') $(q 'SHOW max_connections') $(q 'SHOW random_page_cost')"
  [ "$has" = "384MB 77 1.7" ] || fail "the settings of the new database are for another memory: $has"
  ;;

behind)
  echo "== TimescaleDB is as old as the image it runs in: the steps printed bring it up"
  fresh_volume
  export OLD_IMAGE=timescale/timescaledb:2.22.1-pg16
  older; tables before
  q "CREATE DATABASE \"an 'odd=name\""; q "CREATE EXTENSION IF NOT EXISTS timescaledb" "dbname='an \\'odd=name'"
  # A run that is refused prints commands, which are typed as they are until it no longer does.
  for turn in 1 2; do
    if runs ./database.sh check; then break; fi
    [ "$turn" = 1 ] || fail "the steps were typed, and it is refused as before"
    grep '^  ' "$work/log" > "$work/steps" || fail "it prints no steps"
    grep -qF "an 'odd=name (" "$work/log" || fail "it does not name every database at once"
    ! grep -q PGDATABASE=postgres "$work/steps" || fail "it has a database brought up by hand that it can bring up itself"
    sed 's/^/  typed: /' "$work/steps"
    runs bash -euo pipefail "$work/steps" || fail "a step it printed failed"
  done
  runs ./database.sh move || fail "the database did not move after its steps"
  serves "brought up" "before"
  unset OLD_IMAGE

  echo "== the databases that every image makes, of an install of years: the move brings those up itself, where nobody has a table there"
  aged() {
    q "DROP EXTENSION IF EXISTS timescaledb" "$1"
    q "CREATE EXTENSION timescaledb VERSION '2.17.2'" "$1"
  }
  version() { q "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'" "$1"; }
  fresh_volume
  older; tables before; aged postgres; aged template1
  # Without that, template1 is as every image makes it, and is not moved.
  q "CREATE FUNCTION of_mine() RETURNS int LANGUAGE sql AS 'SELECT 1'" template1
  runs ./database.sh check || fail "a database that nobody uses stops the move"
  grep -q 'TimescaleDB 2.17.2 in the database postgres' "$work/log" && grep -q 'TimescaleDB 2.17.2 in the database template1' "$work/log" || fail "it does not say what it is to do there"
  [ "$(version postgres) $(version template1)" = "2.17.2 2.17.2" ] || fail "a check changed a database"
  runs ./database.sh move || fail "a database that nobody uses stopped the move"
  [ "$(grep -c '^TimescaleDB in the database .* was brought from 2.17.2 to' "$work/log")" = 2 ] || fail "it does not say what it did there"
  serves "with old databases of the image's" "before"
  [ "$(version postgres)" != 2.17.2 ] || fail "the database postgres has the older TimescaleDB still"
  [ "$(q 'SELECT of_mine()' template1)" = 1 ] || fail "template1 is not what it was"

  echo "== one that somebody has a table in, and one of the operator's own, are brought up by hand"
  fresh_volume
  older; tables before; aged postgres; q "CREATE TABLE mine (n int)" postgres
  refused "a table in postgres" 'does not have the TimescaleDB of the database postgres [(]2.17.2[)]' ./database.sh move
  q "DROP TABLE mine" postgres; q "CREATE DATABASE other"; aged other
  refused "another database" 'does not have the TimescaleDB of the database other [(]2.17.2[)]' ./database.sh move
  [ "$(version postgres)" = 2.17.2 ] || fail "a move that was refused changed a database"
  ;;
*) fail "no group $group";;
esac; done
echo "PASS  LuxSwirl's own database is known from any other in its volume, whatever lies there"
