#!/usr/bin/env bash
# Moves LuxSwirl's database to the PostgreSQL that compose.yml names, with all it holds.
#
#   ./database.sh move         move it. ./setup.sh does this by itself, after a backup
#   ./database.sh remove-old   delete the copy the move left on the older PostgreSQL
#   ./database.sh move-again   after going back to an older release: take what was recorded there
#   ./database.sh start        start the database on the PostgreSQL its data is of
#
# A newer PostgreSQL does not start on an older one's data. The move reads the old database and
# writes a new one beside it, in the same volume, holds the two against each other, and only then
# puts the new one in place, by a rename. Until that moment nothing has changed: whatever ends the
# move starts LuxSwirl again on the old one, or, after a power cut, the next run begins again. The
# old one is never changed or deleted by a move.
#
# Settings come from .env. For another env file: COMPOSE_ENV_FILES=.env.prod ./database.sh move
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
umask 077
# See setup.sh: a shell's own ENV would name another env file.
unset ENV

say() { printf '%s\n' "$@"; }
die() { printf 'database: %s\n' "$*" >&2; exit 1; }
# NAME from the environment or the env file, as compose has it.
setting() {
  local file=${COMPOSE_ENV_FILES:-.env}
  if [ -n "${!1:-}" ]; then printf '%s' "${!1}"; return; fi
  [ ! -f "${file%%,*}" ] || sed -n "s/^$1=//p" "${file%%,*}" | tail -n 1 | sed -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"
}

what=${1:-}
case "$what" in
  check|move|back|start|remove-old|move-again) ;;
  *) sed -n '2,/^set -/p' "${BASH_SOURCE[0]}" | sed '$d; s/^# \{0,1\}//'; exit 1;;
esac
# Given by setup.sh, which starts LuxSwirl itself once its migrations are done.
hold=; [ "${2:-}" != --hold ] || hold=1

project=$(setting COMPOSE_PROJECT_NAME); project=${project:-luxswirl}
# This script's own containers, by names a later run finds again.
look="luxswirl-move-$project-look" from="luxswirl-move-$project-from" to="luxswirl-move-$project-to"
home=/var/lib/postgresql
# Where the new database is made, in the volume, until it is whole.
part=moving

# compose.yml resolves only with the front's address, which an .env from before it has not got. The
# front is left alone here, so any will do.
[ -n "$(setting FRONT_NGINX_ADDRESS)" ] || export FRONT_NGINX_ADDRESS=192.0.2.10

# One at a time: two servers on one data directory destroy it, and in containers of their own
# neither sees the other. What a killed run left goes once its lock is free.
( umask 0; : >> .database.lock )
exec 9< .database.lock
# setup.sh, ended together with a move, comes back here while that still puts things right.
wait_for_lock=-n; [ "$what" != back ] || wait_for_lock="-w 900"
# shellcheck disable=SC2086  # an option, and its value
if command -v flock > /dev/null; then flock $wait_for_lock 9 || die "the database is being moved or started by another run of this script. Wait for that one"; fi
remove_helpers() { docker rm -fv "$look" "$look-as-defined" "$from" "$to" > /dev/null 2>&1 || :; }
# The containers of a service, not one of a `docker compose run` of it: those that run, or, with -a, all.
service() { docker ps -q "${@:2}" --filter "label=com.docker.compose.project=$project" --filter "label=com.docker.compose.service=$1" --filter label=com.docker.compose.oneoff=False; }

# The database service exactly as compose.yml, .env and an override define it, but running nothing:
# what its image is and what its volume holds.
look_inside() {
  local said
  docker rm -fv "$look" "$look-as-defined" > /dev/null 2>&1 || :
  said=$(docker compose run -d --no-deps --name "$look-as-defined" --entrypoint sleep timescaledb 60 2>&1 < /dev/null) || die "$said"
  image=$(docker inspect --format '{{.Config.Image}}' "$look-as-defined")
  # Compose lists its own container among the service's, so one with the same mounts takes its place.
  docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$look-as-defined" | grep -E '^(PGDATA|POSTGRES_USER)=' | \
    docker run -d --name "$look" --network none --volumes-from "$look-as-defined" --env-file /dev/stdin --entrypoint sleep "$image" 86400 > /dev/null
  docker rm -f "$look-as-defined" > /dev/null
  # The type, name or path, and place on this machine of what is mounted at $home.
  read -r kind volume source <<< "$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql"}}{{.Type}} {{if .Name}}{{.Name}}{{else}}{{.Source}}{{end}} {{.Source}}{{end}}{{end}}' "$look")"
  # shellcheck disable=SC2016  # for the container's shell
  read -r major pgdata old_major nested_major new_major data_major user <<< "$(docker exec "$look" sh -c '
    v() { cat "$1/PG_VERSION" 2> /dev/null || echo -; }
    major=$(postgres --version | sed "s/[^0-9]*\([0-9]*\).*/\1/")
    echo "$major" "$PGDATA" "$(v /var/lib/postgresql)" "$(v /var/lib/postgresql/data)" "$(v "/var/lib/postgresql/$major/docker")" "$(v "$PGDATA")" "${POSTGRES_USER:-postgres}"')"
  place="$major/docker"
}
in_volume() { docker exec "$look" sh -c "cd $home && $1"; }
# The PostgreSQL a container of its image runs.
major_of() { docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$1" | sed -n 's/^PG_MAJOR=//p'; }
is_running() { [ "$(docker inspect --format '{{.State.Running}}' "$1" 2> /dev/null)" = true ]; }

# What there is to do: "none" (an empty volume), "current", "old" (to be moved), or "both" (moved,
# and used on the older PostgreSQL again since). Refuses what it cannot move.
judge() {
  local db was
  # A compose that was cut off leaves the container it was making beside the one it was to replace.
  # It never ran, and holds nothing.
  # shellcheck disable=SC2046  # a list of ids
  [ "$(service timescaledb -a | wc -l)" -le 1 ] || docker rm $(service timescaledb -a --filter status=created) > /dev/null
  look_inside
  [ "$major" -ge 18 ] || die "the database's image, $image, is PostgreSQL $major, and this release is made for 18. Take the image out of compose.override.yml, or name one of PostgreSQL 18 there. Nothing was changed"
  if [ "$pgdata" != "$home/$place" ]; then
    # An arrangement of the operator's own, already on this PostgreSQL or still empty.
    [ "$data_major" != - ] && [ "$data_major" != "$major" ] || { state=current; return; }
    die "compose.override.yml or .env sets PGDATA to $pgdata, which holds a database of PostgreSQL $data_major. PostgreSQL $major keeps its own in $home/$place. Take PGDATA out, mount what holds the database at $home, then run this again. Nothing was changed"
  fi
  [ "$nested_major" = - ] || die "compose.override.yml mounts the database at $home/data, and it is of PostgreSQL $nested_major. From PostgreSQL 18 on the mount is at $home: change ':$home/data' to ':$home' there, then run this again. Nothing was changed"
  # The database that runs, or last ran, has to be the one this finds.
  db=$(service timescaledb -a)
  if [ -n "$db" ]; then
    was=$(docker inspect --format '{{range .Mounts}}{{if or (eq .Destination "/var/lib/postgresql/data") (eq .Destination "/var/lib/postgresql")}}{{.Source}}{{end}}{{end}}' "$db")
    [ -z "$was" ] || [ "$was" = "$source" ] || die "the database is in $was, and compose.yml with .env and compose.override.yml now names $source, so LuxSwirl would start without it. Correct that, then run this again. Nothing was changed"
  fi
  if in_volume "[ -e $major/restoring ]"; then die "a restore of this volume was cut off, and its database is not whole. Run the same ./volume.sh restore again"; fi
  if [ "$new_major" != - ]; then
    state=current
    # The move wrote down how it left the old one. A server that ran on it since changed that.
    [ "$old_major" = - ] || in_volume "[ \"\$(cat $place/moved-from 2> /dev/null)\" = \"\$(cksum < global/pg_control)\" ]" || state=both
  elif [ "$old_major" != - ]; then state=old
  else state=none
  fi
}
say_both() {
  die "this volume holds two databases that both went on: PostgreSQL $major's, from the move, and PostgreSQL $old_major's, which was used again since (on an older release). LuxSwirl runs on one of them:
  what was recorded on PostgreSQL $old_major:  ./database.sh move-again
  what was recorded on PostgreSQL $major:  ./database.sh remove-old
Then run this again. Nothing was changed"
}

# The image of the old database: the one it ran in, or this one's for that PostgreSQL.
find_old_image() {
  local db
  db=$(service timescaledb -a)
  old_image=timescale/timescaledb:latest-pg$old_major
  case "$image" in *pg"$major"*) old_image=${image//pg$major/pg$old_major};; esac
  if [ -n "$db" ] && [ "$(major_of "$db")" = "$old_major" ]; then
    old_image=$(docker inspect --format '{{.Config.Image}}' "$db")
  fi
  docker image inspect "$old_image" > /dev/null 2>&1 || docker pull -q "$old_image" > /dev/null || die "could not get $old_image, which the database runs in now. Nothing was changed"
}
# compose, with the database on the PostgreSQL its data is of, and all else as it is.
compose_old() {
  local files trial status=0
  files=$(setting COMPOSE_FILE)
  if [ -z "$files" ]; then
    files=compose.yml
    for trial in compose.override.yml compose.override.yaml; do [ ! -f "$trial" ] || files+=":$trial"; done
  fi
  trial=$(mktemp .env.database.XXXXXX)
  {
    printf 'services:\n  timescaledb:\n    image: "%s"\n    volumes: !override\n' "$old_image"
    # Its other mounts stay, a configuration of the operator's own for one.
    docker inspect --format '{{range .Mounts}}{{.Type}}|{{if .Name}}{{.Name}}{{else}}{{.Source}}{{end}}|{{.Destination}}|{{.RW}}{{println}}{{end}}' "$look" | while IFS='|' read -r type name at writable; do
      case "$type" in bind|volume) ;; *) continue;; esac
      [ "$at" != "$home" ] || at=$home/data
      [ "$type" = bind ] || [ "$at" = "$home/data" ] || continue
      [ "$type" = bind ] || name=luxswirl_database_as_it_is
      printf '      - {type: %s, source: "%s", target: "%s", read_only: %s}\n' "$type" "$name" "$at" "$([ "$writable" = true ] && echo false || echo true)"
    done
    [ "$kind" = bind ] || printf 'volumes:\n  luxswirl_database_as_it_is: {name: "%s", external: true}\n' "$volume"
  } > "$trial"
  COMPOSE_FILE="$files:$trial" COMPOSE_PATH_SEPARATOR=: docker compose "$@" 9>&- || status=$?
  rm -f "$trial"
  return "$status"
}
# Whether the database's own container answers. Its health is not asked: that needs the database
# named luxswirl, which a restore stopped halfway may have left without. A server of the image's
# first steps answers too, and stops again: until those are over their script still runs. (The first
# process may be an init, which has the script's name on its command line for good.)
# shellcheck disable=SC2016  # for the container's shell
answers() { [ -n "$1" ] && docker exec "$1" sh -c '
  for p in /proc/[0-9]*; do
    case "$p $(cat "$p/comm" 2> /dev/null)" in "/proc/1 bash"|"/proc/1 sh"|"/proc/1 docker-entry"*) ;; "/proc/1 "*) continue;; esac
    ! tr "\0" " " < "$p/cmdline" 2> /dev/null | grep -q "docker-entrypoint[.]sh" || exit 1
  done
  psql -XAtq -U "${POSTGRES_USER:-postgres}" -d template1 -c "SELECT 1"' > /dev/null 2>&1 < /dev/null; }
# Starts the database on the PostgreSQL its data is of. One that runs is left as it is.
start_database() {
  local db
  if answers "$(service timescaledb)"; then return 0; fi
  if [ "$state" = old ] || [ "$state" = both ]; then
    [ -n "${old_image:-}" ] || find_old_image
    # The container it had, where that is still there, else one like it.
    db=$(service timescaledb -a)
    if [ -n "$db" ] && [ "$(major_of "$db")" = "$old_major" ]; then
      docker start "$db" > /dev/null
    else compose_old up -d --no-deps timescaledb 2> /dev/null; fi
  else docker compose up -d --no-deps timescaledb 2> /dev/null 9>&-
  fi
  db=$(service timescaledb -a)
  until answers "$db"; do
    [ "$(docker inspect --format '{{.State.Status}} {{.RestartCount}}' "$db")" = "running 0" ] || { docker logs --tail 20 "$db" >&2; die "the database does not start"; }
    sleep 1
  done
}
# The server's container, where there is one, whether it runs or not.
start_server() {
  local id front ran=
  for id in $(service luxswirl_server -a); do
    # One that never ran is setup.sh's, of the version it had not started yet.
    [ "$(docker inspect --format '{{.State.StartedAt}}' "$id")" != 0001-01-01T00:00:00Z ] || continue
    docker stop "$id"; docker start "$id" || return 1
    ran=1
  done
  [ -n "$ran" ] || return 0
  # nginx looks the server's address up once, when it starts.
  for front in $(docker ps -q --filter "label=com.docker.compose.project=$project" --filter label=com.docker.compose.oneoff=False --filter "name=luxswirl_nginx"); do docker restart "$front"; done
}

# ── what a move needs, asked while LuxSwirl runs ─────────────────────────────
# The name goes through the environment, where libpq takes it whatever it holds.
ask() { docker exec -e "PGDATABASE=$1" "$(service timescaledb)" psql -X -q -v ON_ERROR_STOP=1 -U "$user" -tAc "$2" < /dev/null; }
mb() { echo "$((($1 + 1023) / 1024))"; }
look_for_room() {
  local free
  # What the old one takes, and 1 GB for what is written on the way. A part of an earlier try goes.
  # shellcheck disable=SC2016  # for the container's shell
  size=$(in_volume 'du -sk $(ls -A | grep -vx -e '"$major"' -e '"$part"')' | awk '{ all += $1 } END { print all }')
  free=$(in_volume "df -Pk . | tail -n 1; du -sk $part 2> /dev/null || :" | awk 'NR == 1 { free = $4 } NR == 2 { free += $1 } END { print free }')
  [ "$((size + 1048576))" -le "$free" ] || die "there is not enough room to move the database to PostgreSQL $major: the new one is written beside the old, which stays. It needs $(mb $((size + 1048576))) MB where Docker keeps the volume ($source), and $(mb "$free") MB are free. Nothing was changed"
}
judge_move() {
  local d version shut elsewhere
  find_old_image
  look_for_room
  start_database
  shut=$(ask template1 "SELECT string_agg(datname, ', ') FROM pg_database WHERE NOT datallowconn AND datname <> 'template0'")
  [ -z "$shut" ] || die "the database $shut takes no connection, as a restore that was cut off leaves it. Run that restore again first (./backup.sh restore), or, for one of your own: ALTER DATABASE ... ALLOW_CONNECTIONS true. Nothing was changed"
  elsewhere=$(ask template1 "SELECT string_agg(spcname, ', ') FROM pg_tablespace WHERE spcname NOT IN ('pg_default', 'pg_global')")
  [ -z "$elsewhere" ] || die "the database has tablespaces of your own ($elsewhere), whose directories this cannot make again. Move what they hold back (ALTER TABLE ... SET TABLESPACE pg_default), drop them, then run this again. Nothing was changed"
  # TimescaleDB is dumped and restored in one version, so both images have to hold it.
  for d in $(ask template1 "SELECT encode(datname::text::bytea, 'hex') FROM pg_database WHERE NOT datistemplate"); do
    d=$(ask template1 "SELECT convert_from(decode('$d', 'hex'), 'UTF8')")
    version=$(ask "$d" "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
    # shellcheck disable=SC2016  # for the container's shell
    [ -z "$version" ] || docker exec "$look" sh -c '[ -f "$(pg_config --sharedir)/extension/timescaledb--$1.sql" ]' sh "$version" || die "the database $d has TimescaleDB $version, and the image of PostgreSQL $major, $image, has no such version. Bring it to a newer one first, while it runs on PostgreSQL $old_major, then run this again:
  docker compose stop luxswirl_server
  docker compose exec timescaledb psql -X -U $user -d $d -c 'ALTER EXTENSION timescaledb UPDATE'
  docker compose start luxswirl_server
Nothing was changed"
  done
}
# On a fast disk: 5 GB, 17 million results, took from 77 to 141 seconds.
minutes() { echo "$((size / 1024 / 2000 + 1))"; }

# ── the move ─────────────────────────────────────────────────────────────────
# Runs in the new server's container, which shares the old one's network: the old answers on
# 127.0.0.1, the new on its socket. Everything the old server holds, in the new server's own tools.
load() { cat <<'LOAD'
set -Eeuo pipefail
trap 'echo "this failed: $BASH_COMMAND" >&2' ERR
# Over what a database or a role has set for itself, which would cut this off.
export PGUSER=$1 PGOPTIONS='-c client_min_messages=warning -c statement_timeout=0 -c lock_timeout=0 -c idle_in_transaction_session_timeout=0 -c search_path=public -c default_transaction_read_only=off'
old() { PGHOST=127.0.0.1 "$@"; }
one() { psql -X -q -v ON_ERROR_STOP=1 "$@"; }
work=/tmp/move
mkdir -p "$work"
# Tools warn on stderr of what does not matter here (circular keys among TimescaleDB's own tables):
# it is shown when they fail.
quietly() { "$@" 2>> "$work/messages" || { tail -n 20 "$work/messages" >&2; return 1; }; }

# Roles, their passwords and rights.
quietly old pg_dumpall --globals-only > "$work/globals.sql"
psql -X -q -d template1 -f "$work/globals.sql" > /dev/null 2> "$work/globals.log" || :
if grep -E 'ERROR|FATAL' "$work/globals.log" | grep -vE 'role ".*" already exists' >&2; then exit 1; fi

old psql -XAtd template1 -c "SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY datname" > "$work/databases"
while IFS= read -r d <&3; do
  # A name as libpq takes it, whatever it holds.
  named="dbname='$(printf '%s' "$d" | sed "s/[\\\\']/\\\\&/g")'"
  # The database itself: its owner, encoding, order, settings and rights.
  quietly old pg_dump --schema-only -Fc -f "$work/schema" -d "$named"
  pg_restore --create -l "$work/schema" | grep -E '^[0-9]+; [0-9]+ [0-9]+ (DATABASE|DATABASE PROPERTIES|(ACL|COMMENT|SECURITY LABEL) - DATABASE) ' > "$work/list"
  pg_restore --create -L "$work/list" -f "$work/database.sql" "$work/schema"
  one -d template1 -v d="$d" <<< 'DROP DATABASE IF EXISTS :"d" WITH (FORCE)'
  one -d template1 -f "$work/database.sql" > /dev/null
  version=$(old psql -XAtd "$named" -c "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
  if [ -n "$version" ]; then
    one -d "$named" -c "CREATE EXTENSION timescaledb VERSION '$version'"
    one -d "$named" -c "SELECT timescaledb_pre_restore()" > /dev/null
  fi
  # A right on a function of pg_stat_statements names it as its version has it, and PostgreSQL 17
  # changed one. So it is made in the old version, and brought to the new one, with that right, after.
  counted=$(old psql -XAtd "$named" -c "SELECT extversion FROM pg_extension JOIN pg_namespace n ON n.oid = extnamespace WHERE extname = 'pg_stat_statements' AND nspname = 'public'")
  [ -z "$counted" ] || one -d "$named" -c "CREATE EXTENSION pg_stat_statements VERSION '$counted'"
  # No -j: TimescaleDB's catalogue does not survive it.
  quietly old pg_dump -Fc -Z0 -d "$named" | quietly pg_restore -d "$named" --exit-on-error
  if [ -n "$counted" ]; then
    one -d "$named" -c "ALTER EXTENSION pg_stat_statements UPDATE"
    old psql -XAtd "$named" -c "SELECT format('GRANT EXECUTE ON FUNCTION public.pg_stat_statements_reset TO %s;', CASE grantee WHEN 0 THEN 'PUBLIC' ELSE grantee::regrole::text END)
      FROM pg_proc, aclexplode(proacl) WHERE proname = 'pg_stat_statements_reset' AND grantee <> proowner" > "$work/rights.sql"
    one -d "$named" -f "$work/rights.sql"
  fi
  if [ -n "$version" ]; then
    one -d "$named" -c "SELECT timescaledb_post_restore()" > /dev/null
    # TimescaleDB's own jobs (telemetry, for one) are in no dump, and an operator may have changed them.
    old psql -XAtd "$named" -c "SELECT format('SELECT alter_job(%s, schedule_interval => %L, max_runtime => %L, max_retries => %s, retry_period => %L, scheduled => %L, config => %L);',
      job_id, schedule_interval, max_runtime, max_retries, retry_period, scheduled, config) FROM timescaledb_information.jobs WHERE job_id < 1000" > "$work/jobs.sql"
    one -d "$named" -f "$work/jobs.sql" > /dev/null
  fi
  one -d "$named" -c ANALYZE
done 3< "$work/databases"
echo copied
LOAD
}
# What each side holds, a line for each thing, for the two to be held against each other. A role's
# password is there as a digest alone.
inventory() { cat <<'INVENTORY'
set -euo pipefail
export PGUSER=$1 PGOPTIONS='-c statement_timeout=0 -c lock_timeout=0 -c TimeZone=UTC'
work=/tmp/move
cat > "$work/server.sql" <<'SQL'
SELECT 'role ' || (to_jsonb(a) - 'oid' - 'rolpassword')::text || ' ' || coalesce(md5(rolpassword), '-') FROM pg_authid a WHERE rolname !~ '^pg_' ORDER BY 1;
SELECT 'member ' || format('%s in %s, %s', member::regrole, roleid::regrole, admin_option) FROM pg_auth_members WHERE member::regrole::text !~ '^pg_' ORDER BY 1;
SELECT 'database ' || format('%s %s %s %s %s %s', datname, pg_get_userbyid(datdba), pg_encoding_to_char(encoding), datcollate, datctype, datacl) FROM pg_database WHERE NOT datistemplate ORDER BY 1;
SELECT 'setting ' || format('%s %s %s', coalesce(datname, '-'), CASE setrole WHEN 0 THEN '-' ELSE setrole::regrole::text END, s) FROM pg_db_role_setting LEFT JOIN pg_database d ON d.oid = setdatabase, unnest(setconfig) s ORDER BY 1;
SQL
cat > "$work/database.sql" <<'SQL'
\set ON_ERROR_STOP 1
SET search_path TO pg_catalog;
SELECT 'extension ' || extname || CASE extname WHEN 'timescaledb' THEN ' ' || extversion ELSE '' END FROM pg_extension ORDER BY 1;
-- Every table, index, view and sequence that is not an extension's own, its owner and its rights.
-- PostgreSQL 17 added a right (m, MAINTAIN) to those that ALL gives.
SELECT 'relation ' || format('%I.%I %s %s %s', nspname, relname, relkind, relowner::regrole, replace(relacl::text, 'xtm', 'xt'))
  FROM pg_class c JOIN pg_namespace n ON n.oid = relnamespace
  WHERE nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
    AND NOT EXISTS (SELECT 1 FROM pg_depend WHERE classid = 'pg_class'::regclass AND objid = c.oid AND deptype = 'e') ORDER BY 1;
SELECT 'column ' || format('%s.%I %s %s %s %s', attrelid::regclass, attname, format_type(atttypid, atttypmod), attnotnull, attidentity, pg_get_expr(adbin, adrelid))
  FROM pg_attribute a JOIN pg_class c ON c.oid = attrelid JOIN pg_namespace n ON n.oid = relnamespace LEFT JOIN pg_attrdef ON adrelid = attrelid AND adnum = attnum
  WHERE nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast') AND relkind IN ('r', 'p', 'v', 'm') AND attnum > 0 AND NOT attisdropped
    AND NOT EXISTS (SELECT 1 FROM pg_depend WHERE classid = 'pg_class'::regclass AND objid = c.oid AND deptype = 'e') ORDER BY 1;
-- PostgreSQL 18 lists NOT NULL here too (n), which is a column's above.
SELECT 'constraint ' || format('%s %I %s', conrelid::regclass, conname, convalidated) FROM pg_constraint WHERE contype <> 'n' ORDER BY 1;
SELECT 'function ' || p.oid::regprocedure FROM pg_proc p JOIN pg_namespace n ON n.oid = pronamespace
  WHERE nspname NOT IN ('pg_catalog', 'information_schema') AND NOT EXISTS (SELECT 1 FROM pg_depend WHERE classid = 'pg_proc'::regclass AND objid = p.oid AND deptype = 'e') ORDER BY 1;
SELECT 'may reset ' || CASE grantee WHEN 0 THEN 'PUBLIC' ELSE grantee::regrole::text END FROM pg_proc, aclexplode(proacl) WHERE proname = 'pg_stat_statements_reset' ORDER BY 1;
SELECT 'trigger ' || format('%s %I %s', tgrelid::regclass, tgname, tgenabled) FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1;
SELECT 'sequence ' || format('%I.%I %s', schemaname, sequencename, last_value) FROM pg_sequences
  -- The record of what TimescaleDB's jobs did begins again.
  WHERE sequencename <> 'bgw_job_stat_history_id_seq' ORDER BY 1;
-- Every table's rows: a hypertable's, all its chunks' together, and what TimescaleDB keeps in tables
-- of its own (each chunk, a compressed one's too, and each aggregate) one by one.
SELECT format('SELECT %L || count(*) FROM %s', CASE nspname WHEN '_timescaledb_internal' THEN 'stored ' ELSE 'rows ' END || c.oid::regclass || ' ', c.oid::regclass)
  FROM pg_class c JOIN pg_namespace n ON n.oid = relnamespace
  WHERE relkind = 'r' AND nspname NOT IN ('pg_catalog', 'information_schema')
    AND NOT EXISTS (SELECT 1 FROM pg_depend WHERE classid = 'pg_class'::regclass AND objid = c.oid AND deptype = 'e') ORDER BY c.oid::regclass::text \gexec
SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'timescaledb') AS timescale \gset
\if :timescale
SELECT 'hypertable ' || to_jsonb(h)::text FROM timescaledb_information.hypertables h ORDER BY 1;
SELECT 'dimension ' || to_jsonb(d)::text FROM timescaledb_information.dimensions d ORDER BY 1;
SELECT 'chunk ' || to_jsonb(c)::text FROM timescaledb_information.chunks c ORDER BY 1;
SELECT 'aggregate ' || to_jsonb(a)::text FROM timescaledb_information.continuous_aggregates a ORDER BY 1;
SELECT 'compression ' || to_jsonb(s)::text FROM timescaledb_information.hypertable_compression_settings s ORDER BY 1;
-- Its own jobs, below 1000, belong to whoever made the extension.
SELECT 'job ' || (to_jsonb(j) - 'next_start' - CASE WHEN job_id < 1000 THEN 'owner' ELSE '' END)::text FROM timescaledb_information.jobs j ORDER BY 1;
\endif
SQL
holds() {
  psql -XqAt -v ON_ERROR_STOP=1 -d template1 -f "$work/server.sql"
  while IFS= read -r d <&3; do
    echo "in $d"
    psql -XqAt -d "dbname='$(printf '%s' "$d" | sed "s/[\\\\']/\\\\&/g")'" -f "$work/database.sql"
  done 3< "$work/databases"
}
PGHOST=127.0.0.1 holds > "$work/old" & other=$!
holds > "$work/new"
wait "$other"
[ "$(grep -c '^rows ' "$work/old")" -gt 0 ] || { echo "no table was found to compare" >&2; exit 1; }
diff "$work/old" "$work/new" > "$work/changed" || {
  echo "the new database is not as the old one (< on the old PostgreSQL, > on the new):" >&2
  cut -c1-300 "$work/changed" | head -n 40 >&2
  exit 1
}
awk '/^rows / { rows += $NF; tables++ } END { printf "%.0f rows in %d tables, and all else, are as they were\n", rows, tables }' "$work/new"
INVENTORY
}
# The settings an operator changed, in postgresql.conf or by ALTER SYSTEM, are those that differ
# from the ones the new image chose for this same machine. Who may connect goes as it is, and so
# does a file of the operator's own beside them (a certificate).
carry() { cat <<'CARRY'
set -euo pipefail
export PGUSER=$1
new=$2 at=/var/lib/postgresql
read_files() { psql -XAt -v ON_ERROR_STOP=1 -d template1 -c "
  SELECT DISTINCT ON (name) encode(convert_to(name, 'UTF8'), 'hex') || ' ' || encode(convert_to(coalesce(setting, ''), 'UTF8'), 'hex')
  FROM pg_file_settings WHERE name !~ '^(data_directory|hba_file|ident_file|config_file|external_pid_file|shared_preload_libraries|timescaledb\.last_tuned.*)\$'
  ORDER BY name, seqno DESC"; }
PGHOST=127.0.0.1 read_files | sort > /tmp/move/theirs
read_files | sort > /tmp/move/ours
{
  echo "# What was set on the PostgreSQL before this one, and is not what this one chose."
  comm -23 /tmp/move/theirs /tmp/move/ours | while read -r name setting; do
    psql -XAt -v ON_ERROR_STOP=1 -d template1 -c "
      SELECT CASE WHEN s.name IS NULL AND n.name !~ '[.]' THEN '# ' || n.name || ' is gone in this PostgreSQL. It was: ' || replace(n.setting, E'\n', ' ')
        ELSE n.name || ' = ''' || replace(replace(n.setting, '\\', '\\\\'), '''', '''''') || '''' END
      FROM (SELECT convert_from(decode('$name', 'hex'), 'UTF8') AS name, convert_from(decode('${setting:-}', 'hex'), 'UTF8') AS setting) n
      LEFT JOIN pg_settings s ON lower(s.name) = lower(n.name)" < /dev/null
  done
} > /tmp/move/conf
sed -n '2,$p' /tmp/move/conf
[ "$(wc -l < /tmp/move/conf)" = 1 ] || cat /tmp/move/conf >> "$at/$new/postgresql.conf"
for f in "$at"/*; do
  case "${f##*/}" in PG_VERSION|postmaster.*|postgresql.conf|postgresql.auto.conf|current_logfiles) continue;; esac
  [ ! -f "$f" ] || cp -p "$f" "$at/$new/"
done
CARRY
}
wait_for() {
  until answers "$1"; do
    is_running "$1" || { docker logs --tail 20 "$1" >&2; die "$2 did not start"; }
    sleep 1
  done
}
end() { docker stop -t 600 "$1" > /dev/null; docker rm -fv "$1" > /dev/null; }
# What ends a move early. In a process group of its own and with no output, so that neither a
# second Ctrl-C nor the end of this terminal stops it.
unstoppable() {
  trap '' HUP INT TERM PIPE
  set -m
  "$@" < /dev/null > /dev/null 2>&1 &
  set +m
  wait "$!"
}
put_back() {
  local db
  set +e
  # The old one ends as it should, and the new one before its files are moved.
  docker stop -t 60 "$from"
  db=$(service timescaledb)
  [ -z "$db" ] || [ "$(major_of "$db")" = "$old_major" ] || docker stop -t 600 "$db"
  # Docker goes on making a container whose client was stopped: the look goes on until none is left.
  docker rm -fv "$from" "$to"
  is_running "$look" || look_inside
  # Never the only one there is.
  in_volume "[ -s PG_VERSION ]" || return 1
  # Out of its place first, so that it is there whole or not at all.
  in_volume "[ ! -e $place ] || { rm -rf $part; mv $place $part && sync; }; rmdir $major; rm -rf $part"
  docker rm -fv "$from" "$to"
  state=old
  start_database && start_server
}
failed() {
  set +e
  trap '' HUP INT TERM PIPE
  echo "database: the move did not finish, and the database is as it was, on PostgreSQL $old_major. Starting it again" >&2
  unstoppable put_back || echo "database: LuxSwirl did not start again. Run ./setup.sh" >&2
  remove_helpers
}
move() {
  local users began=$SECONDS said mount
  trap failed EXIT
  # `docker exec` cut off by a Ctrl-C can end as one that did its work.
  trap 'exit 130' HUP INT TERM
  mount="type=$kind,source=$volume,target="
  say "Stopping LuxSwirl, to move its database"
  docker compose stop luxswirl_server 2> /dev/null
  docker compose stop -t 600 timescaledb 2> /dev/null
  docker rm -fv "$look" > /dev/null
  users=$(docker ps --filter "volume=$volume" --format '{{.Names}}' | tr '\n' ' ')
  [ -z "$users" ] || die "the database's volume is in use by $users. Stop that first"
  look_inside
  in_volume "rm -rf $part"
  # The old one, reached by nobody else, changing nothing and running none of its jobs.
  # shellcheck disable=SC2016  # for the container's shell
  docker run -d --name "$from" -e "POSTGRES_USER=$user" --network none --shm-size 1g --mount "$mount$home/data" --entrypoint sh "$old_image" -c '
    printf "local all all trust\nhost all all 127.0.0.1/32 trust\n" > /tmp/hba && chmod 644 /tmp/hba
    exec docker-entrypoint.sh postgres -c hba_file=/tmp/hba -c listen_addresses=127.0.0.1 -c port=5432 -c ssl=off -c archive_mode=off \
      -c shared_preload_libraries=timescaledb,pg_stat_statements -c timescaledb.max_background_workers=0 -c shared_buffers=128MB \
      -c autovacuum=off -c default_transaction_read_only=on' > /dev/null
  wait_for "$from" "the database on PostgreSQL $old_major"
  # The new one writes no byte twice and waits for no disk: were it cut off, it would be made again.
  docker run -d --name "$to" --network "container:$from" --shm-size 1g --mount "$mount$home" -e "PGDATA=$home/$part" \
    -e "POSTGRES_USER=$user" -e POSTGRES_HOST_AUTH_METHOD=trust "$image" postgres -c listen_addresses= \
    -c shared_preload_libraries=timescaledb,pg_stat_statements -c timescaledb.max_background_workers=0 -c autovacuum=off \
    -c fsync=off -c full_page_writes=off -c synchronous_commit=off -c wal_level=minimal -c max_wal_senders=0 > /dev/null
  wait_for "$to" "a new database on PostgreSQL $major"
  say "Copying it to PostgreSQL $major"
  [ "$(load | docker exec -i "$to" bash -s "$user" | tail -n 1)" = copied ] || die "the copy was not finished"
  say "Holding the two against each other"
  said=$(inventory | docker exec -i "$to" bash -s "$user")
  case "$said" in *' are as they were') say "$said";; *) die "the comparison was not finished";; esac
  said=$(carry | docker exec -i "$to" bash -s "$user" "$part")
  [ -z "$said" ] || say "Settings of your own, taken along:" "$said"
  end "$to"
  end "$from"
  # Every byte on the disk, and started once as LuxSwirl will start it.
  docker run --rm --name "$to" --network none --user postgres --mount "$mount$home" --entrypoint initdb "$image" --sync-only -D "$home/$part" > /dev/null
  docker run -d --name "$to" -e "POSTGRES_USER=$user" --network none --shm-size 1g --mount "$mount$home" -e "PGDATA=$home/$part" "$image" \
    postgres -c shared_preload_libraries=timescaledb,pg_stat_statements -c timescaledb.max_background_workers=0 > /dev/null
  wait_for "$to" "the new database, with the settings of the old one,"
  end "$to"
  # From here on the new one is the database: a rename, which happens whole or not at all. An image
  # that refused to start beside the old one (`docker compose up`) left its own place there, empty.
  in_volume "cksum < global/pg_control > $part/moved-from && chown \$(stat -c %u:%g .) $part/moved-from ${hold:+&& touch $part/held }&& mkdir -p $major && chown \$(stat -c %u:%g .) $major && { [ ! -e $place ] || rmdir $place; } && sync && mv $part $place && sync"
  if [ -z "$hold" ]; then
    docker compose up -d --no-deps --wait --wait-timeout 180 timescaledb 2> /dev/null 9>&-
    trap 'remove_helpers' EXIT
    start_server > /dev/null || say "database: the server did not start again. Run ./setup.sh"
  fi
  trap 'remove_helpers' EXIT
  trap - HUP INT TERM
  began=$((SECONDS - began))
  say "The database is on PostgreSQL $major, after $((began / 60)) min $((began % 60)) s." \
    "What it was on PostgreSQL $old_major stays in the volume, $(mb "$size") MB. Once you are sure of the new one: ./database.sh remove-old"
}

# One that runs needs nothing looked at, whatever an override says of the next one.
if [ "$what" = start ] && answers "$(service timescaledb)"; then exit 0; fi
remove_helpers
trap remove_helpers EXIT
judge
case "$what" in
  start)
    start_database;;
  check)
    case "$state" in
      both) say_both;;
      old)
        judge_move
        say "This release runs on PostgreSQL $major, and the database here is of PostgreSQL $old_major: $(mb "$size") MB. It is moved with all it holds." \
          "After the backup, LuxSwirl is down while it is copied: about $(minutes) min on a fast disk, and perhaps four times that on a slow one. Agents keep their results and send them after it." \
          "The old one stays as it is, and LuxSwirl goes back to it if anything fails.";;
      current) [ "$old_major" = - ] || say "The database as it was on PostgreSQL $old_major is still in the volume. Once you are sure of the new one: ./database.sh remove-old";;
    esac;;
  move)
    case "$state" in
      both) say_both;;
      old) judge_move; move;;
      *) [ -n "$hold" ] || say "The database is on PostgreSQL $major: there is nothing to move";;
    esac;;
  back)
    # For setup.sh, which did not get as far as starting LuxSwirl on the new one: nothing is in it
    # that is not in the old. setup.sh removes "held" as it starts it, and from then on this does nothing.
    [ "$old_major" != - ] && in_volume "[ -e $place/held ]" || exit 0
    # There may be no terminal left to write this to.
    echo "database: going back to PostgreSQL $old_major, with everything as it was before the move" >&2 || :
    find_old_image
    unstoppable put_back || die "the database did not start again on PostgreSQL $old_major";;
  move-again)
    [ "$state" = both ] || die "there is nothing to choose here: this volume does not hold two databases that both went on"
    aside="$major/set-aside-$(date +%Y%m%d-%H%M%S)"
    [ -z "$(service timescaledb)" ] || [ "$(major_of "$(service timescaledb)")" != "$major" ] || docker compose stop -t 600 timescaledb 2> /dev/null
    in_volume "mv $place $aside && sync"
    say "What was recorded on PostgreSQL $major is set aside in the volume, in $aside. Now run ./setup.sh, which moves the other";;
  remove-old)
    [ "$new_major" != - ] || die "the database has not been moved, so there is nothing to remove"
    [ "$old_major" != - ] || in_volume "ls -d $major/set-aside-*" > /dev/null 2>&1 || { say "There is nothing left of an older database"; exit 0; }
    ! in_volume "[ -e $place/held ]" || die "LuxSwirl has not run on the new database yet: ./setup.sh was cut off. Run it again first. Nothing was changed"
    # LuxSwirl's own, on the new one, has to be there and answer.
    docker compose up -d --no-deps --wait --wait-timeout 180 timescaledb 2> /dev/null 9>&- || die "the database does not start on PostgreSQL $major, so the old one stays"
    [ "$(ask template1 'SHOW data_directory')" = "$home/$place" ] && [ -n "$(ask luxswirl 'SELECT version_num FROM alembic_version')" ] || die "the database that runs is not LuxSwirl's on PostgreSQL $major, so the old one stays"
    # By PostgreSQL's own names, so nothing else that is there goes. PG_VERSION, which says there
    # is a database, goes last.
    in_volume "du -sk \$(ls -A | grep -vx $major) $major/set-aside-* 2> /dev/null | awk '{ all += \$1 } END { printf \"%d MB are free again\n\", all / 1024 }'
      rm -rf $major/set-aside-* base global pg_* postgresql.conf postgresql.auto.conf postmaster.opts postmaster.pid current_logfiles log && sync && rm -f PG_VERSION"
    say "The older database is gone. A release that needs it can now start only from a backup, in a volume of its own";;
esac
