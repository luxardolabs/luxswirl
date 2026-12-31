#!/usr/bin/env bash
# Moves LuxSwirl's database to the PostgreSQL that compose.yml names, with all it holds.
#
#   ./database.sh move         move it. ./setup.sh does this by itself, after a backup
#   ./database.sh remove-old   delete the copy the move left on the older PostgreSQL. What was recorded
#                              since on a copy goes only by its name, which this prints
#   ./database.sh move-again   after going back to an older release: take what was recorded there
#   ./database.sh start        start the database on the PostgreSQL its data is of
#
# A newer PostgreSQL does not start on an older one's data. The move reads the old database and
# writes a new one beside it, in the same volume, holds the two against each other, and only then
# puts the new one in place, by a rename. Until that moment nothing has changed: whatever ends the
# move starts LuxSwirl again on the old one, or, after a power cut, the next run begins again. The
# old one is never deleted by a move, nor changed, but for the TimescaleDB of "postgres" and "template1"
# where nobody has a table there and the new image lacks the version they have.
#
# Which database in the volume is LuxSwirl's own is said by a mark in it, the file luxswirl-database,
# which holds the path of the directory it lies in. A move writes it before the new database takes its
# place, and compose.yml's health check in one that LuxSwirl made its tables in. A copy names the
# place it was copied from, so it is never taken for LuxSwirl's own, wherever it lies. PostgreSQL 16
# has no mark: of several there, LuxSwirl's own is the one its container last ran on, or, where that
# container is gone, the one at the volume's top. What the volume holds, and what follows:
#
#   the volume holds                            it is     what is done
#   nothing                                     none      LuxSwirl starts on a new database
#   18/docker, LuxSwirl's                       current   it runs. No other database here is touched, whatever it is
#     and the one it was moved from, as it was  current   the same, and "remove-old" deletes that one, never a copy
#     and that one, used again since            both      the operator chooses: "move-again", or "remove-old" with the
#                                                         word it prints. Until then the one that ran last runs
#     and LuxSwirl not started on it yet        current   "move" starts it. The run of setup.sh that moved it can still
#                                                         go back; until then "remove-old" deletes nothing
#   16, and nothing in 18/docker                old       it is moved. A copy beside it is named, and stays
#     and an empty database in 18/docker        old       the same: the empty one is set aside in the volume
#   16 more than once, LuxSwirl's own unknown   refused   it says how to show which it is
#   18 in another directory, marked as its own  refused   PGDATA is missing: LuxSwirl's own is not at its default place
#   18 in another directory alone, a copy       refused   it says how to put the copy in LuxSwirl's place
#   PGDATA names 18, LuxSwirl's                 current   it runs there
#   PGDATA names a copy, 16 or an empty one     refused   PGDATA has to go: LuxSwirl's own is found without it
#
# "An empty database" is one without LuxSwirl's tables, which is asked, never guessed.
#
# Settings come from .env. For another env file: COMPOSE_ENV_FILES=.env.prod ./database.sh move
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
umask 077
# See setup.sh: a shell's own ENV would name another env file.
unset ENV

say() { printf '%s\n' "$@"; }
die() { printf 'database: %s\n' "$*" >&2; exit 1; }
# NAME's value in an env file (.env), as compose reads it: without the quotes around it, or, with
# none, without a comment after it and the blanks at its end. The same in setup.sh, backup.sh,
# volume.sh and database.sh.
value() {
  [ -f "${2:-.env}" ] || return 0
  sed -n "s/^$1=//p" "${2:-.env}" | tail -n 1 | sed -e 's/\r$//' \
    -e 's/^"\(.*\)"[[:blank:]]*\(#.*\)\{0,1\}$/\1/;t' -e "s/^'\(.*\)'[[:blank:]]*\(#.*\)\{0,1\}\$/\1/;t" \
    -e 's/ #.*$//' -e 's/[[:blank:]]*$//'
}
# NAME from the environment or the env file, as compose has it.
setting() {
  local file=${COMPOSE_ENV_FILES:-.env}
  if [ -n "${!1:-}" ]; then printf '%s' "${!1}"; else value "$1" "${file%%,*}"; fi
}

what=${1:-}
case "$what" in
  check|move|back|start|remove-old|move-again) ;;
  *) sed -n '2,/^# Which database/p' "${BASH_SOURCE[0]}" | sed '$d; s/^# \{0,1\}//'; exit 1;;
esac
# Given by setup.sh, which starts LuxSwirl itself once its migrations are done: a word of its own run,
# by which `back` knows the move it may undo.
hold=; case "${2:-}" in --hold=?*) hold=${2#--hold=};; esac

project=$(setting COMPOSE_PROJECT_NAME); project=${project:-luxswirl}
# This script's own containers, by names a later run finds again.
look="luxswirl-move-$project-look" from="luxswirl-move-$project-from" to="luxswirl-move-$project-to"
own=(--label "luxswirl.run=$project/$$")
home=/var/lib/postgresql
# Where the new database is made, in the volume, until it is whole.
part=moving
# The mark of LuxSwirl's own database (see above).
mark=luxswirl-database
# In place of setup.sh's word, for a move by hand.
by_hand=by-hand

# compose.yml resolves only with the front's address, which an .env from before it has not got. The
# front is left alone here, so any will do.
[ -n "$(setting FRONT_NGINX_ADDRESS)" ] || export FRONT_NGINX_ADDRESS=192.0.2.10

# One at a time: two servers on one data directory destroy it, and in containers of their own
# neither sees the other. What a killed run left goes once its lock is free.
[ -e .database.lock ] || ( umask 022; : >> .database.lock )
# Open for writing where this user may: a network drive (NFS) gives a lock on no other file.
if [ -w .database.lock ]; then exec 9<> .database.lock; else exec 9< .database.lock; fi
# setup.sh, ended together with a move, comes back here while that still puts things right.
wait_for_lock=-n; [ "$what" != back ] || wait_for_lock="-w 900"
if command -v flock > /dev/null; then
  locked=0
  # shellcheck disable=SC2086  # an option, and its value
  why=$(flock $wait_for_lock 9 2>&1) || locked=$?
  case "$locked" in
    0) ;;
    1) die "the database is being moved or started by another run of this script. Wait for that one";;
    *) die "the lock that keeps two runs of this script apart cannot be taken here, on $PWD/.database.lock ($why). Run this as root, or as the owner of that file. Nothing was changed";;
  esac
fi
# The compose file that this makes for a moment goes with them.
trial=.env.database.$$
remove_helpers() { rm -f .env.database.[0-9]*; docker rm -fv "$look" "$look-as-defined" "$from" "$to" > /dev/null 2>&1 || :; }
# A container that a script starts for a moment has a label: its install, and the process that made it.
# Cut off as it was made it never starts, and no --rm removes it. The same in setup.sh, backup.sh and
# database.sh, down to `tidy`.
# Removes those of this install that do not run, once that process has ended, or is this one.
remove_once() {
  local id of pid
  docker ps -a --filter label=luxswirl.run --filter status=created --filter status=exited --filter status=dead --format '{{.ID}} {{.Label "luxswirl.run"}}' | while read -r id of; do
    pid=${of##*/}
    [ "$of" = "$project/$pid" ] || continue
    if [ "$pid" != "$$" ] && { kill -0 "$pid" || ps -p "$pid"; }; then continue; fi
    docker rm -v "$id"
  done
}
# A signal ends a run as a failure, once the command that runs has ended. With no trap for it, bash does what
# is for a run's end from inside the signal, with a status of 0, and can wait there for good. A second one
# must not end that as it begins.
trap 'trap "" HUP INT TERM; exit 129' HUP
trap 'trap "" HUP INT TERM; exit 130' INT
trap 'trap "" HUP INT TERM; exit 143' TERM
# What every end of a run does with them, in a process group of its own and with no output, so that
# neither a second Ctrl-C nor the end of this terminal stops it. After a failure twice more later: Docker
# goes on making one whose client was stopped before it was there, and a busy one takes its time. What
# looks later holds no lock (9, database.sh's).
# Given the run's exit status, where that is not the last command's.
tidy() {
  local failed=${1:-$?}
  trap '' HUP INT TERM PIPE
  set +e
  set -m
  remove_once < /dev/null > /dev/null 2>&1 &
  wait "$!"
  if [ "$failed" != 0 ]; then { sleep 30; remove_once; sleep 120; remove_once; } < /dev/null > /dev/null 2>&1 9>&- & fi
  set +m
  return "$failed"
}
# The containers of a service, not one of a `docker compose run` of it: those that run, or, with -a, all.
service() { docker ps -q "${@:2}" --filter "label=com.docker.compose.project=$project" --filter "label=com.docker.compose.service=$1" --filter label=com.docker.compose.oneoff=False; }

# What a tool or a server says as it fails can quote a login.
masked() {
  local word='(password|passwd|passphrase|secret|token)[a-z_]*'
  sed -E -e 's#(://[^:/@[:space:]]*:)[^@[:space:]]*@#\1***@#g' -e "s/(${word}['\"]?[[:space:]]*[=:][[:space:]]*)('[^']*'|\"[^\"]*\"|[^[:space:],;)]+)/\1***/Ig" -e "s/(${word}[[:space:]]+)'[^']*'/\1***/Ig"
}

# The database service exactly as compose.yml, .env and an override define it, but running nothing:
# what its image is, who it runs as, and what its volume holds.
look_inside() {
  local said
  docker rm -fv "$look" "$look-as-defined" > /dev/null 2>&1 || :
  said=$(docker compose run -d --no-deps --name "$look-as-defined" "${own[@]}" --entrypoint sleep timescaledb 60 2>&1 < /dev/null) || die "$said"
  image=$(docker inspect --format '{{.Config.Image}}' "$look-as-defined")
  run_as=$(docker inspect --format '{{.Config.User}}' "$look-as-defined")
  # What it may take of this machine's memory, in MB (0: all of it), and what the image is told to
  # write a new database's settings for.
  limit=$(($(docker inspect --format '{{.HostConfig.Memory}}' "$look-as-defined") / 1048576))
  tuned_for=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$look-as-defined" | grep '^TS_TUNE_' || :)
  # Compose lists its own container among the service's, so one with the same mounts takes its place.
  docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$look-as-defined" | grep -E '^(PGDATA|POSTGRES_USER|POSTGRES_PASSWORD)=' | \
    docker run -d --name "$look" "${own[@]}" --user 0 --network none --volumes-from "$look-as-defined" --env-file /dev/stdin --entrypoint sleep "$image" 86400 > /dev/null
  docker rm -f "$look-as-defined" > /dev/null
  # The type, name or path, and place on this machine of what is mounted at $home.
  read -r kind volume source <<< "$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql"}}{{.Type}} {{if .Name}}{{.Name}}{{else}}{{.Source}}{{end}} {{.Source}}{{end}}{{end}}' "$look")"
  nested=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Source}}{{end}}{{end}}' "$look")
  # shellcheck disable=SC2016  # for the container's shell
  read -r major pgdata new_major data_major user <<< "$(docker exec "$look" sh -c '
    v() { cat "$1/PG_VERSION" 2> /dev/null || echo -; }
    major=$(postgres --version | sed "s/[^0-9]*\([0-9]*\).*/\1/")
    echo "$major" "$PGDATA" "$(v "/var/lib/postgresql/$major/docker")" "$(v "$PGDATA")" "${POSTGRES_USER:-postgres}"')"
  place="$major/docker"
}
in_volume() { docker exec "$look" sh -c "cd $home && $1"; }
# The PostgreSQL a container of its image runs.
major_of() { docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$1" | sed -n 's/^PG_MAJOR=//p'; }
is_running() { [ "$(docker inspect --format '{{.State.Running}}' "$1" 2> /dev/null)" = true ]; }
started_at() { docker inspect --format '{{.State.StartedAt}}' "$1"; }
# Where on this machine a container's database is: what is mounted nearest to its PGDATA, and the
# rest of that path.
data_of() {
  local at to_there from_there near='' where=''
  at=$(docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$1" | sed -n 's/^PGDATA=//p')
  while IFS='|' read -r to_there from_there; do
    case "$at/" in "$to_there"/*) [ "${#to_there}" -le "${#near}" ] || { near=$to_there where=$from_there${at#"$to_there"}; };; esac
  done <<< "$(docker inspect --format '{{range .Mounts}}{{.Destination}}|{{.Source}}{{println}}{{end}}' "$1")"
  printf '%s' "$where"
}
# The directories of the volume that hold a database, but the new one's own and what is beside it.
other_databases() { in_volume "find . -maxdepth 5 \\( -name base -o -name pg_wal -o -path ./$major -o -path ./$part \\) -prune -o -name PG_VERSION -print" | sed -e 's#/PG_VERSION$##' -e 's#^\./##' | sort; }

# Where on this machine a directory of the volume is.
on_host() { if [ "$1" = . ]; then printf '%s' "$source"; else printf '%s' "$source/$1"; fi; }
# Whether the database at $pgdata is LuxSwirl's own, where there are others in the volume.
is_own() {
  local names id db='' tables
  names=$(in_volume "cat '$pgdata/$mark' 2> /dev/null || :")
  [ "$names" != "$pgdata" ] || return 0
  # A copy of one that is still there.
  [ -z "$names" ] || ! in_volume "[ -e '$names/PG_VERSION' ]" || return 1
  # No mark: made just now, or empty. The database says it, by the server that runs on it or by one of
  # this script's own.
  for id in $(docker ps -q --filter "volume=$volume"); do
    [ "$id" = "$(docker inspect --format '{{.Id}}' "$look" | cut -c1-12)" ] || [ "$(data_of "$id")" != "$(data_of "$look")" ] || db=$id
  done
  if [ -z "$db" ]; then
    docker run -d --name "$to" "${own[@]}" ${run_as:+--user "$run_as"} --network none --shm-size 1g --volumes-from "$look" --env-file <(docker exec "$look" env | grep -E '^(PGDATA|POSTGRES_USER|POSTGRES_PASSWORD)=') "$image" \
      postgres -c shared_preload_libraries=timescaledb,pg_stat_statements -c timescaledb.max_background_workers=0 -c autovacuum=off > /dev/null
    db=$to
  fi
  wait_for "$db" "the database in $pgdata"
  tables=$(ask_in "$db" template1 "SELECT count(*) FROM pg_database WHERE datname = 'luxswirl'") || die "the database in $pgdata could not be read. Nothing was changed"
  [ "$tables" = 0 ] || tables=$(ask_in "$db" luxswirl "SELECT count(*) FROM pg_class WHERE oid = to_regclass('public.alembic_version')") || die "the database in $pgdata could not be read. Nothing was changed"
  [ "$db" != "$to" ] || end "$to"
  [ "$tables" != 0 ]
}
# Whether an older database, in a directory of the volume, holds LuxSwirl's tables. One that does not
# start is not the one LuxSwirl ran on.
older_is_luxswirls() {
  local at=$1 tables
  old_major=$(in_volume "cat '$at/PG_VERSION'"); find_old_image
  docker run -d --name "$from" "${own[@]}" --user "$(in_volume "stat -c %u:%g '$at/PG_VERSION'")" --network none --shm-size 1g --mount "type=$kind,source=$volume,target=$home/data" \
    --env-file <(docker exec "$look" env | grep -E '^POSTGRES_(USER|PASSWORD)=') -e "PGDATA=$home/data/$at" "$old_image" \
    postgres -c shared_preload_libraries=timescaledb,pg_stat_statements -c timescaledb.max_background_workers=0 -c autovacuum=off > /dev/null
  old_major=- old_image=
  tables=$(wait_for "$from" "the database in $at" 2> /dev/null && ask_in "$from" luxswirl "SELECT to_regclass('public.alembic_version')" 2> /dev/null) || tables=
  end "$from"
  [ -n "$tables" ]
}
# What there is to do, by the table at the top of this file: $state. The older database is
# $old_major's, in $old_at of the volume, and $besides are others that are no business of LuxSwirl's.
judge() {
  local db ran='' was='' was_left others older='' moved_from at beside rivals=''
  old_major=- old_at=. besides='' ran_at=
  # A compose that was cut off leaves the container it was making beside the one it was to replace.
  # It never ran, and holds nothing.
  # shellcheck disable=SC2046  # a list of ids
  [ "$(service timescaledb -a | wc -l)" -le 1 ] || docker rm $(service timescaledb -a --filter status=created) > /dev/null
  look_inside
  [ "$major" -ge 18 ] || die "the database's image, $image, is PostgreSQL $major, and this release is made for 18. Take the image out of compose.override.yml, or name one of PostgreSQL 18 there. Nothing was changed"
  # The database that runs, or last ran.
  db=$(service timescaledb -a)
  if [ -n "$db" ] && [ "$(started_at "$db")" != 0001-01-01T00:00:00Z ]; then ran=$(major_of "$db") was=$(data_of "$db") ran_at=$was; fi
  if in_volume "[ -e $major/restoring ]"; then die "a restore of this volume was cut off, and its database is not whole. Run the same ./volume.sh restore again"; fi
  # A removal that was cut off is finished, unless that database is whole and was used since.
  if in_volume "[ -e $major/removing ]"; then
    read -r old_at was_left <<< "$(in_volume "cat $major/removing")"
    if [ "$new_major" != - ] && [ -n "$was_left" ] && in_volume "[ ! -e $old_at/global/pg_control ] || [ \"\$(cksum < $old_at/global/pg_control)\" = '$was_left' ]"; then
      remove_old_files
      say "The removal of the older database, cut off before, is finished"
    else in_volume "rm -f $major/removing"; fi
    old_at=.
  fi
  others=$(other_databases)
  if [ "$pgdata" != "$home/$place" ]; then
    # An arrangement of the operator's own, already on this PostgreSQL, or empty as all else is.
    beside=$( { grep -Fvx -e "${pgdata#"$home/"}" <<< "$others" || :; [ "$new_major" = - ] || echo "$place"; } | sed '/^$/d')
    if [ "$data_major" = "$major" ] && { [ -z "$beside" ] || is_own; }; then state=current; return; fi
    if [ "$data_major$beside" = - ] && [ "${ran:-$major}" = "$major" ]; then state=none; return; fi
    case "$data_major" in -) holds="is empty";; "$major") holds="holds a database that is not LuxSwirl's own";; *) holds="holds a database of PostgreSQL $data_major";; esac
    [ -z "$beside" ] || holds+=", while the volume holds another in ${beside//$'\n'/, }"
    [ -z "$was" ] || holds+=" (the database that ran last is PostgreSQL $ran's, in $was)"
    die "compose.override.yml or .env sets PGDATA to $pgdata, which $holds. PostgreSQL $major keeps its own in $home/$place. Take PGDATA out, mount what holds the database at $home, then run this again: it finds LuxSwirl's own there, and moves it if it has to. Nothing was changed"
  fi
  [ -z "$nested" ] || die "compose.override.yml mounts the database at $home/data. From PostgreSQL 18 on the mount is at $home: change ':$home/data' to ':$home' there, then run this again. Nothing was changed"
  if [ -n "$was" ]; then
    case "$was/" in "$source"/*) was=${was#"$source"}; was=${was#/}; was=${was:-.};;
      *) die "the database is in $was, and compose.yml with .env and compose.override.yml now names $source, so LuxSwirl would start without it. Correct that, then run this again. Nothing was changed";; esac
  fi
  older=$(while read -r at; do [ -z "$at" ] || [ "$(in_volume "cat '$at/PG_VERSION'")" -ge "$major" ] || echo "$at"; done <<< "$others")
  if [ "$new_major" != - ] && { [ -z "$others" ] || is_own; }; then
    state=current
    # The one it was moved from, or an older one that LuxSwirl was started on since. Any other is
    # nobody's business here.
    moved_from=$(in_volume "sed -n 2p $place/moved-from 2> /dev/null || :")
    for at in "$was" "$moved_from"; do
      if [ -z "$at" ] || ! grep -Fqx -e "$at" <<< "$older"; then continue; fi
      take_old "$at"
      # The move wrote down how it left that one. A server that ran on it since changed it.
      in_volume "[ \"\$(head -n 1 $place/moved-from 2> /dev/null)\" = \"\$(cksum < $old_at/global/pg_control)\" ]" || state=both
      break
    done
    return
  fi
  # LuxSwirl has not run on what is in its place, if anything is.
  while read -r at; do
    [ -z "$at" ] || [ "$(in_volume "cat '$at/$mark' 2> /dev/null || :")" != "$home/$at" ] || \
      die "LuxSwirl's own database is in $at of the volume ($source), and nothing says so: PostgreSQL $major would start another in $place. Give the service PGDATA=$home/$at in compose.override.yml again, then run this again. Nothing was changed"
  done <<< "$others"
  if [ -z "$older" ]; then
    [ -z "$others" ] || die "LuxSwirl's own database is not in its place, $source/$place, and the volume holds only a copy, in ${others//$'\n'/, }, last written at $(last_used "$(head -n 1 <<< "$others")") UTC. LuxSwirl does not start on an empty one beside it. If the copy is to be LuxSwirl's own: with LuxSwirl stopped, move $source/$place out of the volume, if it is there, and the copy to its place. Then run this again. Nothing was changed"
    [ "${ran:-$major}" = "$major" ] || die "the database that ran last is PostgreSQL $ran's, and there is none in $source now. LuxSwirl would start on an empty one. Put it back, then run this again. Nothing was changed"
    state=none
    return
  fi
  # Of several of an older PostgreSQL: the one that ran last, or the only one, or the one where every
  # release on 16 has it, but not beside one of LuxSwirl's that was written later.
  if [ -n "$was" ] && grep -Fqx -e "$was" <<< "$older"; then at=$was
  elif [ "$(wc -l <<< "$older")" = 1 ]; then at=$older
  else
    at=.
    while read -r beside; do
      if ! grep -Fqx . <<< "$older" || ! in_volume "[ '$beside/global/pg_control' -nt global/pg_control ] && ! cmp -s '$beside/global/pg_control' global/pg_control"; then continue; fi
      if older_is_luxswirls "$beside"; then rivals+="$beside "; fi
    done <<< "$older"
  fi
  if [ -n "$rivals" ] || ! grep -Fqx -e "$at" <<< "$older"; then
    die "the volume ($source) holds more than one database of an older PostgreSQL, and nothing says which is LuxSwirl's own:
$(while read -r beside; do printf '  %s, last written at %s UTC\n' "$beside" "$(last_used "$beside")"; done <<< "$older")
Start the release before this one once, on LuxSwirl's own, which shows it: its container is then asked. Or move the others out of the volume. Then run this again. Nothing was changed"
  fi
  take_old "$at"
  besides=$(grep -Fvx -e "$old_at" <<< "$others" || :)
  state=old
}
take_old() {
  case "$1" in *[!A-Za-z0-9._/-]*) die "the database is in a directory of the volume ($source) whose name this cannot take: $1. Give it one of letters, digits, '.', '_' and '-', then run this again. Nothing was changed";; esac
  old_at=$1
  old_major=$(in_volume "cat $old_at/PG_VERSION")
}
last_used() { in_volume "stat -c %y $1/global/pg_control" | cut -c1-16; }
say_both() {
  die "this volume holds two databases that both went on: PostgreSQL $major's, from the move, last written at $(last_used "$place") UTC, and PostgreSQL $old_major's, which was used again since, on an older release, last written at $(last_used "$old_at") UTC. LuxSwirl runs on one of them, without what only the other holds:
  to keep what was recorded on PostgreSQL $old_major:  ./database.sh move-again
      (PostgreSQL $major's is set aside in the volume)
  to keep what was recorded on PostgreSQL $major:  ./database.sh remove-old $recorded_since
      (PostgreSQL $old_major's is deleted for good, with all that was recorded on it since the move)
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
  local files file status=0
  files=$(setting COMPOSE_FILE)
  if [ -z "$files" ]; then
    files=compose.yml
    for file in compose.override.yml compose.override.yaml; do [ ! -f "$file" ] || files+=":$file"; done
  fi
  {
    # As its image starts it. compose.yml's entrypoint would bring TimescaleDB to that image's version,
    # and a move leaves the old database as it was.
    printf 'services:\n  timescaledb:\n    image: "%s"\n    entrypoint: ["docker-entrypoint.sh"]\n' "$old_image"
    # shellcheck disable=SC2016  # for the container's shell; compose reads $$ as $
    printf '    healthcheck: {test: ["CMD-SHELL", "PGOPTIONS=\x27-c search_path=pg_catalog,pg_temp\x27 PGPASSWORD=$$POSTGRES_PASSWORD psql -h 127.0.0.1 -U $$POSTGRES_USER -d $$POSTGRES_DB -tAc \\"SELECT 1\\" > /dev/null"]}\n'
    [ "$old_at" = . ] || printf '    environment: {PGDATA: "%s"}\n' "$home/data/$old_at"
    printf '    volumes: !override\n'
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
# Whether the database in a container answers, with what it says in $server_says. Its health is not
# asked: that needs the database named luxswirl, which a restore stopped halfway may have left
# without. A server of the image's first steps answers on the socket too, and stops again, and so does
# the one that updates TimescaleDB (compose.yml): until those are over their script still runs. (The first process may be an init, which has the script's name on its
# command line for good.)
# shellcheck disable=SC2016  # for the container's shell
answers() { server_says=; [ -n "$1" ] && server_says=$(docker exec "$1" sh -c '
  for p in /proc/[0-9]*; do
    case "$p $(cat "$p/comm" 2> /dev/null)" in "/proc/1 bash"|"/proc/1 sh"|"/proc/1 docker-entry"*) ;; "/proc/1 "*) continue;; esac
    ! tr "\0" " " < "$p/cmdline" 2> /dev/null | grep -q "docker-entrypoint[.]sh" || { echo "PostgreSQL is being set up"; exit 1; }
  done
  PGPASSWORD=$POSTGRES_PASSWORD psql -XAtq -U "${POSTGRES_USER:-postgres}" -d template1 -c "SELECT 1"' 2>&1 < /dev/null); }
# Waits until it does. A server that turns this script away does so for good, and one that is still
# starting after a quarter of an hour is not waited for in silence.
wait_for() {
  local tries=0
  until answers "$1"; do
    [ "$(docker inspect --format '{{.State.Status}} {{.RestartCount}}' "$1")" = "running 0" ] || { docker logs --tail 20 "$1" 2>&1 | masked >&2; die "$2 does not start"; }
    case "$server_says" in
      *"starting up"*|*"shutting down"*|*"in recovery"*|*"not yet accepting"*) ;;
      *FATAL*|*fe_sendauth*) die "$2 does not let this script in, by its pg_hba.conf and the POSTGRES_PASSWORD of .env: $(masked <<< "$server_says")";;
    esac
    tries=$((tries + 1))
    [ "$tries" != 30 ] || echo "Waiting for $2: $(masked <<< "$server_says")" >&2
    [ "$tries" -lt 900 ] || die "$2 does not answer after $tries tries: $(masked <<< "$server_says"). It goes on starting: once it is up, run this again"
    sleep 1
  done
}
# Starts the database that is LuxSwirl's, on the PostgreSQL its data is of. One that runs is left as it is.
start_database() {
  local db serves
  serves=$(data_of "$look")
  case "$state" in
    old) serves=$(on_host "$old_at");;
    # The one that was used last, by the container it ran in, where that is still there.
    both) if [ "$ran_at" = "$(on_host "$old_at")" ] || { [ "$ran_at" != "$serves" ] && ! in_volume "[ $place/global/pg_control -nt $old_at/global/pg_control ]"; }; then serves=$(on_host "$old_at"); fi;;
  esac
  db=$(service timescaledb)
  if [ -n "$db" ] && [ "$(data_of "$db")" = "$serves" ] && answers "$db"; then return 0; fi
  db=$(service timescaledb -a)
  if [ -n "$db" ] && [ "$(data_of "$db")" = "$serves" ] && [ "$state" = current ]; then
    # As it is: a newer image, which updates the TimescaleDB in the database, is for setup.sh to start,
    # after a backup.
    docker compose up -d --no-deps --no-recreate timescaledb 2> /dev/null 9>&-
  elif [ -n "$db" ] && [ "$(started_at "$db")" != 0001-01-01T00:00:00Z ] && [ "$(data_of "$db")" = "$serves" ] && { [ "$state" = old ] || [ "$state" = both ]; }; then
    docker start "$db" > /dev/null
  elif [ "$serves" = "$(on_host "$old_at")" ] && [ "$old_major" != - ]; then
    [ -n "${old_image:-}" ] || find_old_image
    compose_old up -d --no-deps timescaledb 2> /dev/null
  else docker compose up -d --no-deps timescaledb 2> /dev/null 9>&-
  fi
  wait_for "$(service timescaledb -a)" "the database"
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

start_both() { start_database && start_server; }

# ── what a move needs, asked while LuxSwirl runs ─────────────────────────────
# The name goes through the environment, where libpq takes it whatever it holds, and so does the
# password, which pg_hba.conf may ask for on the socket too. This is the database's superuser, who
# finds PostgreSQL's own functions alone here and in all that follows: the server's role may make
# others in LuxSwirl's database, and one of those would run with every right.
# shellcheck disable=SC2016  # for the container's shell
ask_in() { docker exec -e "PGDATABASE=$2" -e PGOPTIONS="-c search_path=pg_catalog,pg_temp" "$1" sh -c 'PGPASSWORD=$POSTGRES_PASSWORD exec psql -X -q -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" -tAc "$1"' sh "$3" < /dev/null; }
ask() { ask_in "$(service timescaledb)" "$1" "$2"; }
mb() { echo "$((($1 + 1023) / 1024))"; }
pg_directories="base global pg_commit_ts pg_dynshmem pg_logical pg_multixact pg_notify pg_replslot pg_serial pg_snapshots pg_stat pg_stat_tmp pg_subtrans pg_tblspc pg_twophase pg_wal pg_xact"
look_for_room() {
  local free
  # What the old one takes, and nothing else that lies there, and 1 GB for what is written on the way.
  # A part of an earlier try goes.
  size=$(in_volume "cd $old_at && du -sk $pg_directories 2> /dev/null || :" | awk '{ all += $1 } END { printf "%d", all }')
  free=$(in_volume "df -Pk . | tail -n 1; du -sk $part 2> /dev/null || :" | awk 'NR == 1 { free = $4 } NR == 2 { free += $1 } END { print free }')
  [ "$((size + 1048576))" -le "$free" ] || die "there is not enough room to move the database to PostgreSQL $major: the new one is written beside the old, which stays. It needs $(mb $((size + 1048576))) MB where Docker keeps the volume ($source), and $(mb "$free") MB are free. Nothing was changed"
}
# The databases to be moved, by names as a query gives them: hexadecimal, since a name can hold
# anything. template0 is nobody's, and every image makes its own template1: one that holds more than
# the image's is moved as any other.
each_database() {
  ask template1 "SELECT encode(convert_to(datname, 'UTF8'), 'hex') FROM pg_database WHERE datname NOT IN ('template0', 'template1') ORDER BY 1"
  [ -z "$template1" ] || printf template1 | od -An -tx1 | tr -d ' \n'
}
# "template1" where that database is not as every image makes it, but for TimescaleDB, which the
# image puts there.
find_template1() {
  local db held
  db=$(service timescaledb) template1=
  # What it holds is in a dump's list, and what was set on the database itself on the server.
  # shellcheck disable=SC2016  # for the container's shell
  held=$(docker exec -e PGDATABASE=template1 "$db" sh -c 'PGPASSWORD=$POSTGRES_PASSWORD pg_dump -U "$1" -Fc | pg_restore -l' sh "$user" 2> /dev/null < /dev/null) || die "the database template1 could not be read. Nothing was changed"
  held=$(grep -vE '^;|^[0-9]+; [0-9]+ [0-9]+ (EXTENSION - timescaledb|COMMENT - EXTENSION timescaledb|TABLE DATA _timescaledb_[a-z]+ [a-z_]+|SEQUENCE SET _timescaledb_[a-z]+ [a-z_]+) ' <<< "$held" || :)
  held+=$(ask template1 "SELECT 'its own' FROM pg_database d, quote_ident(pg_get_userbyid(datdba)) AS owner WHERE datname = 'template1' AND (datconnlimit <> -1 OR NOT datistemplate
    OR EXISTS (SELECT 1 FROM pg_db_role_setting WHERE setdatabase = d.oid)
    OR (SELECT array_agg(a::text ORDER BY a::text) FROM unnest(datacl) a) IS DISTINCT FROM (SELECT array_agg(a ORDER BY a) FROM unnest(ARRAY['=c/' || owner, owner || '=CTc/' || owner]) a))")
  [ -z "$held" ] || template1=template1
}
# shellcheck disable=SC2016  # for the container's shell
new_image_has() { docker exec "$look" sh -c '[ -f "$(pg_config --sharedir)/extension/timescaledb--$1.sql" ]' sh "$1"; }
# Says how to bring TimescaleDB, in the databases given with the version each has, to one that the
# new image has too. By the containers' names, so that the steps are the same whatever .env is called.
die_behind() {
  local db server newest pulled first='' each='' said='' n=0
  db=$(docker inspect --format '{{slice .Name 1}}' "$(service timescaledb)")
  server=$(service luxswirl_server); [ -z "$server" ] || server=$(docker inspect --format '{{slice .Name 1}}' "$server")
  newest=$(ask template1 "SELECT default_version FROM pg_available_extensions WHERE name = 'timescaledb'")
  if [ "$(printf '%s\n' "$2" "$(docker exec "$look" sh -c 'ls "$(pg_config --sharedir)/extension"' | sed -n 's/^timescaledb--\([0-9.]*\)\.sql$/\1/p')" | sort -V | tail -n 1)" = "$2" ]; then
    die "the database $1 has TimescaleDB $2, which is newer than any that the image of PostgreSQL $major here, $image, has. Get the image as it is now, then run this again:
  docker pull $image
Nothing was changed"
  fi
  # The image it runs in may be as old as the database's TimescaleDB, and then has none to give it.
  if ! new_image_has "$newest"; then
    pulled=timescale/timescaledb:latest-pg$old_major
    case "$image" in *pg"$major"*) pulled=${image//pg$major/pg$old_major};; esac
    first="  docker pull $pulled
  docker stop -t 600 $db && docker rm $db
  ./database.sh start
"
  fi
  while [ "$#" -gt 0 ]; do
    said+="${said:+, }$1 ($2)" n=$((n + 1))
    each+="  docker exec -e PGDATABASE=$(printf '%q' "$1") $db sh -c 'PGPASSWORD=\$POSTGRES_PASSWORD psql -X -U \$POSTGRES_USER -c \"ALTER EXTENSION timescaledb UPDATE\"'
"
    shift 2
  done
  die "the image of PostgreSQL $major, $image, does not have the TimescaleDB of $([ "$n" = 1 ] && echo "the database" || echo "the databases") $said. Bring it to a newer one first, while it runs on PostgreSQL $old_major${first:+, in a newer image of that}, then run this again:
${server:+  docker stop $server
}${first}${each}${server:+  docker start $server
}Nothing was changed"
}
# Whether a database is one of those that every image makes, and nobody has a table or a view in it.
is_unused() {
  case "$1" in postgres|template1) ;; *) return 1;; esac
  [ "$(ask "$1" "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = relnamespace WHERE relkind IN ('r', 'p', 'v', 'm', 'f') AND nspname NOT IN ('pg_catalog', 'information_schema') AND NOT EXISTS (SELECT 1 FROM pg_depend WHERE classid = 'pg_class'::regclass AND objid = c.oid AND deptype = 'e')")" = 0 ]
}
# The newest TimescaleDB that a database can be brought to here and that the new image has too.
# shellcheck disable=SC2016  # for the container's shell
brought_to() {
  ask "$1" "SELECT target FROM pg_extension_update_paths('timescaledb') WHERE source = '$2' AND path IS NOT NULL" | \
    docker exec -i "$look" sh -c 'cd "$(pg_config --sharedir)/extension" && while read -r v; do [ ! -f "timescaledb--$v.sql" ] || echo "$v"; done' | sort -V | tail -n 1
}
# Brings the unused ones up, on the old server. Only a move does this: setup.sh has its backup by then.
bring_up_unused() {
  local i said
  for ((i = 0; i < ${#unused[@]}; i += 3)); do
    said=$(ask "${unused[i]}" "ALTER EXTENSION timescaledb UPDATE TO '${unused[i + 2]}'" 2>&1) || { masked <<< "$said" >&2; die_behind "${unused[@]:i:2}"; }
    say "TimescaleDB in the database ${unused[i]}, where nobody has a table, was brought from ${unused[i + 1]} to ${unused[i + 2]}"
  done
}
judge_move() {
  local d version shut elsewhere missing pending slots kept all made='' behind=() newer
  unused=()
  find_old_image
  # A server that is not started as root cannot give itself a directory.
  # shellcheck disable=SC2016  # for the container's shell
  [ -z "$run_as" ] || docker exec --user "$run_as" "$look" sh -c '[ -w "$1" ]' sh "$home" || die "the database is set to run as the user $run_as (compose.override.yml), who cannot write at the top of $source, where PostgreSQL $major's own directory is made. Name the user its files are of, or take 'user:' out. Nothing was changed"
  ! in_volume "[ -L $old_at/pg_wal ]" || die "the database's log, pg_wal, is a link to a directory of its own, which this does not take along. With LuxSwirl stopped, move that directory to $source/$old_at/pg_wal in the link's place, then run this again. Nothing was changed"
  look_for_room
  start_database
  shut=$(ask template1 "SELECT string_agg(datname, ', ') FROM pg_database WHERE NOT datallowconn AND datname <> 'template0'")
  [ -z "$shut" ] || die "the database $shut takes no connection, as a restore that was cut off leaves it. Run that restore again first (./backup.sh restore), or, for one of your own: ALTER DATABASE ... ALLOW_CONNECTIONS true. Nothing was changed"
  elsewhere=$(ask template1 "SELECT string_agg(spcname, ', ') FROM pg_tablespace WHERE spcname NOT IN ('pg_default', 'pg_global')")
  [ -z "$elsewhere" ] || die "the database has tablespaces of your own ($elsewhere), whose directories this cannot make again. Move what they hold back (ALTER TABLE ... SET TABLESPACE pg_default), drop them, then run this again. Nothing was changed"
  pending=$(ask template1 "SELECT string_agg(quote_literal(gid) || ' in ' || database, ', ') FROM pg_prepared_xacts")
  [ -z "$pending" ] || die "there are transactions prepared and never ended ($pending), whose changes no copy holds. COMMIT PREPARED or ROLLBACK PREPARED each, then run this again. Nothing was changed"
  find_template1
  # TimescaleDB is dumped and restored in one version, so both images have to hold it.
  all=$(each_database)
  for d in $all; do
    d=$(ask template1 "SELECT convert_from(decode('$d', 'hex'), 'UTF8')")
    version=$(ask "$d" "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
    if [ -n "$version" ] && ! new_image_has "$version"; then
      if is_unused "$d"; then unused+=("$d" "$version" "$(brought_to "$d" "$version")"); else behind+=("$d" "$version"); fi
    fi
    # shellcheck disable=SC2016  # for the container's shell
    missing=$(ask "$d" "SELECT extname FROM pg_extension" | docker exec -i "$look" sh -c 'cd "$(pg_config --sharedir)/extension" && while read -r e; do [ -f "$e.control" ] || echo "$e"; done' | tr '\n' ' ')
    [ -z "$missing" ] || die "the database $d uses extensions that the image of PostgreSQL $major, $image, does not have: $missing. Drop them there (DROP EXTENSION), or name an image that has them in compose.override.yml, then run this again. Nothing was changed"
    kept=$(ask "$d" "SELECT nspname FROM pg_extension JOIN pg_namespace n ON n.oid = extnamespace WHERE extname = 'pg_stat_statements' AND nspname <> 'public'
      AND EXISTS (SELECT 1 FROM pg_proc p, aclexplode(proacl) WHERE proname = 'pg_stat_statements_reset' AND grantee <> proowner AND EXISTS (SELECT 1 FROM pg_depend WHERE classid = 'pg_proc'::regclass AND objid = p.oid AND deptype = 'e'))")
    [ -z "$kept" ] || die "in the database $d, rights were given on $kept.pg_stat_statements_reset, which is another function in PostgreSQL $major. Take them back (REVOKE ALL ON FUNCTION $kept.pg_stat_statements_reset FROM ...), run this again, and give them again after it. Nothing was changed"
    made+=$(ask "$d" "SELECT string_agg(format('; %s in the database %s, made by the role %s', extname, current_database(), rolname), '' ORDER BY extname) FROM pg_extension JOIN pg_roles r ON r.oid = extowner WHERE NOT rolsuper")
  done
  [ "${#behind[@]}" = 0 ] || die_behind "${behind[@]}"
  for ((newer = 2; newer < ${#unused[@]}; newer += 3)); do [ -n "${unused[newer]}" ] || die_behind "${unused[@]:newer - 2:2}"; done
  # What a copy cannot hold, said while there is still a choice.
  leaves=("what PostgreSQL and TimescaleDB count of themselves, which begins again: the slowest statements on the Database Health page, and the record of past TimescaleDB jobs")
  # PostgreSQL gives an extension to whoever makes it, and to nobody after that.
  [ -z "$made" ] || leaves+=("the owner of an extension that a role made which is no superuser. It belongs to $user, the superuser, afterwards, and works as before: ${made#; }")
  slots=$(ask template1 "SELECT string_agg(slot_name, ', ') FROM pg_replication_slots")
  [ -z "$slots" ] || leaves+=("replication slots ($slots): make them again on PostgreSQL $major, and start each standby or reader of them anew")
  slots=$(ask template1 "SELECT string_agg(subname, ', ') FROM pg_subscription")
  [ -z "$slots" ] || leaves+=("subscriptions ($slots) are there, but off: ALTER SUBSCRIPTION ... SET (slot_name = ...), then ENABLE")
}
# What setup.sh, or a move by hand, says before anything stops.
say_leaves() {
  [ -z "$besides" ] || say "The volume holds another database too, in ${besides//$'\n'/, } ($source), beside LuxSwirl's in $old_at. It stays there as it is."
  [ "$new_major" = - ] || say "The database in $source/$place has none of LuxSwirl's tables: it was made where the move had yet to be. It is set aside in the volume, in $major/set-aside-<time>."
  local i
  for ((i = 0; i < ${#unused[@]}; i += 3)); do
    say "TimescaleDB ${unused[i + 1]} in the database ${unused[i]} is not in the image of PostgreSQL $major. Nobody has a table there, so the move first brings it to ${unused[i + 2]}, on PostgreSQL $old_major."
  done
  say "Not taken along:"
  printf '  %s\n' "${leaves[@]}"
}
# On a fast disk: 5.5 GB, 17 million results, took 140 seconds, and 370 while others wrote to it.
minutes() { echo "$((size / 1024 / 2000 + 1))"; }

# ── the move ─────────────────────────────────────────────────────────────────
# Runs in the new server's container, which shares the old one's network: the old answers on
# 127.0.0.1, the new on its socket. Everything the old server holds, in the new server's own tools.
# The second argument is "template1" where that database is to be moved too.
load() { cat <<'LOAD'
set -Eeuo pipefail
trap 'echo "this failed: $BASH_COMMAND" >&2' ERR
# Over what a database or a role has set for itself, which would cut this off.
export PGUSER=$1 PGOPTIONS='-c client_min_messages=warning -c statement_timeout=0 -c lock_timeout=0 -c idle_in_transaction_session_timeout=0 -c search_path=pg_catalog,pg_temp -c default_transaction_read_only=off'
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

old psql -XAtd template1 -c "SELECT datname FROM pg_database WHERE datname NOT IN ('template0', 'template1') ORDER BY datname" > "$work/databases"
[ -z "${2:-}" ] || echo template1 >> "$work/databases"
while IFS= read -r d <&3; do
  # One is made and dropped from another. The new server's own "postgres" is there to the end.
  by=template1; [ "$d" != template1 ] || { by=postgres; one -d postgres -c 'ALTER DATABASE template1 IS_TEMPLATE false'; }
  # A name as libpq takes it, whatever it holds.
  named="dbname='$(printf '%s' "$d" | sed "s/[\\\\']/\\\\&/g")'"
  # The database itself: its owner, encoding, order, settings and rights.
  quietly old pg_dump --schema-only -Fc -f "$work/schema" -d "$named"
  pg_restore --create -l "$work/schema" | grep -E '^[0-9]+; [0-9]+ [0-9]+ (DATABASE|DATABASE PROPERTIES|(ACL|COMMENT|SECURITY LABEL) - DATABASE) ' > "$work/list"
  pg_restore --create -L "$work/list" -f "$work/database.sql" "$work/schema"
  one -d "$by" -v d="$d" <<< 'DROP DATABASE IF EXISTS :"d" WITH (FORCE)'
  one -d "$by" -f "$work/database.sql" > /dev/null
  version=$(old psql -XAtd "$named" -c "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
  if [ -n "$version" ]; then
    one -d "$named" -c "CREATE EXTENSION timescaledb SCHEMA public VERSION '$version'"
    one -d "$named" -c "SELECT public.timescaledb_pre_restore()" > /dev/null
  fi
  # A right on a function of pg_stat_statements names it as its version has it, and PostgreSQL 17
  # changed one. So it is made in the old version, and brought to the new one, with that right, after.
  # A view of the operator's on it keeps it in the old version, which the new server runs as well.
  counted=$(old psql -XAtd "$named" -c "SELECT extversion FROM pg_extension JOIN pg_namespace n ON n.oid = extnamespace WHERE extname = 'pg_stat_statements' AND nspname = 'public'")
  [ -z "$counted" ] || one -d "$named" -c "CREATE EXTENSION pg_stat_statements SCHEMA public VERSION '$counted'"
  # A constraint, an index or a generated column calls a function as it is made and as the rows come,
  # and here all of that is the superuser's doing. So each function that is given to anybody but a
  # superuser runs as its owner from that moment on, until all is in.
  one -d "$named" <<'OWNERS'
CREATE SCHEMA luxswirl_move;
CREATE TABLE luxswirl_move.invokers (f oid);
CREATE FUNCTION luxswirl_move.as_its_owner() RETURNS event_trigger LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE f regprocedure;
BEGIN
  FOR f IN SELECT p.oid FROM pg_event_trigger_ddl_commands() c JOIN pg_proc p ON c.classid = 'pg_proc'::regclass AND p.oid = c.objid JOIN pg_roles r ON r.oid = p.proowner
    WHERE p.prokind IN ('f', 'w') AND NOT p.prosecdef AND NOT r.rolsuper LOOP
    INSERT INTO luxswirl_move.invokers VALUES (f);
    EXECUTE format('ALTER FUNCTION %s SECURITY DEFINER', f);
  END LOOP;
END $$;
CREATE EVENT TRIGGER luxswirl_move ON ddl_command_end WHEN TAG IN ('ALTER FUNCTION') EXECUTE FUNCTION luxswirl_move.as_its_owner();
OWNERS
  # The dump takes back what an extension's maker had, and names one that was dropped since by its number.
  makers=$(old psql -XAtd "$named" -c "SELECT DISTINCT grantee FROM pg_init_privs, aclexplode(initprivs) WHERE grantee <> 0 AND NOT EXISTS (SELECT 1 FROM pg_roles WHERE oid = grantee)")
  for maker in $makers; do one -d "$named" -c "CREATE ROLE \"$maker\""; done
  # No -j: TimescaleDB's catalogue does not survive it.
  quietly old pg_dump -Fc -Z0 -d "$named" | quietly pg_restore -d "$named" --exit-on-error
  for maker in $makers; do one -d "$named" -c "DROP OWNED BY \"$maker\"" -c "DROP ROLE \"$maker\""; done
  if [ -n "$counted" ]; then
    one -d "$named" -c "ALTER EXTENSION pg_stat_statements UPDATE" 2> "$work/update" || {
      if grep -q 'other objects depend on it' "$work/update"; then why="is made of it" again=", and make it again"
      elif grep -q 'already exists' "$work/update"; then why="has the name of what the newer one makes ($(sed -n 's/.*ERROR: *//p' "$work/update" | head -n 1))" again=
      else cat "$work/update" >&2; exit 1; fi
      echo "pg_stat_statements stays at version $counted in the database $d, since something of your own $why. To bring it up: drop that, ALTER EXTENSION pg_stat_statements UPDATE$again"
    }
    # By the form it has here: the server's role may have made others of its name.
    reset=$(one -tA -d "$named" -c "SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_depend ON classid = 'pg_proc'::regclass AND objid = p.oid AND deptype = 'e' JOIN pg_extension e ON refclassid = 'pg_extension'::regclass AND e.oid = refobjid WHERE extname = 'pg_stat_statements' AND proname = 'pg_stat_statements_reset'")
    old psql -XAtd "$named" -c "SELECT format('GRANT EXECUTE ON FUNCTION $reset TO %s;', CASE grantee WHEN 0 THEN 'PUBLIC' ELSE grantee::regrole::text END)
      FROM pg_proc, aclexplode(proacl) WHERE proname = 'pg_stat_statements_reset' AND grantee <> proowner AND EXISTS (SELECT 1 FROM pg_depend WHERE classid = 'pg_proc'::regclass AND objid = pg_proc.oid AND deptype = 'e')" > "$work/rights.sql"
    one -d "$named" -f "$work/rights.sql"
  fi
  if [ -n "$version" ]; then
    one -d "$named" -c "SELECT public.timescaledb_post_restore()" > /dev/null
    # TimescaleDB's own jobs (telemetry, for one) are in no dump, and an operator may have changed or
    # deleted them.
    old psql -XAtd "$named" -c "SELECT format('SELECT public.alter_job(%s, schedule_interval => %L, max_runtime => %L, max_retries => %s, retry_period => %L, scheduled => %L, config => %L);',
      job_id, schedule_interval, max_runtime, max_retries, retry_period, scheduled, config) FROM timescaledb_information.jobs WHERE job_id < 1000" > "$work/jobs.sql"
    old psql -XAtd "$named" -c "SELECT format('SELECT public.delete_job(job_id) FROM timescaledb_information.jobs WHERE job_id < 1000 AND job_id <> ALL (%L::int[]);', array_agg(job_id))
      FROM timescaledb_information.jobs WHERE job_id < 1000" >> "$work/jobs.sql"
    one -d "$named" -f "$work/jobs.sql" > /dev/null
  fi
  one -d "$named" <<'OWNERS'
-- One of the operator's own, which is here by now, has no say in this.
SET event_triggers = off;
DROP EVENT TRIGGER luxswirl_move;
SELECT format('ALTER FUNCTION %s SECURITY INVOKER', f::regprocedure) FROM luxswirl_move.invokers \gexec
DROP TABLE luxswirl_move.invokers;
DROP FUNCTION luxswirl_move.as_its_owner();
DROP SCHEMA luxswirl_move;
OWNERS
  one -d "$named" -c ANALYZE
done 3< "$work/databases"
# Those the new image made, and the old server has not: a "postgres" that was dropped, for one.
psql -XAtd template1 -c "SELECT datname FROM pg_database WHERE datname NOT IN ('template0', 'template1') ORDER BY 1" | { grep -vxF -f "$work/databases" || :; } | while IFS= read -r d; do
  one -d template1 -v d="$d" <<< 'DROP DATABASE :"d" WITH (FORCE)'
done
echo copied
LOAD
}
# What each side holds, a line for each thing: what it is, a tab, and how it is. The two sides' lines
# are held against each other, and of those that differ only what they are is shown, never how: a
# definition can hold a login. The definitions of all that is in a database are what this release's
# pg_dump writes of either side, so that the servers' versions make no difference.
inventory() { cat <<'INVENTORY'
set -euo pipefail
export PGUSER=$1 PGOPTIONS='-c statement_timeout=0 -c lock_timeout=0 -c TimeZone=UTC -c DateStyle=ISO -c IntervalStyle=postgres -c bytea_output=hex -c extra_float_digits=1 -c lc_monetary=C -c default_transaction_read_only=off -c search_path=pg_catalog,pg_temp'
work=/tmp/move
cat > "$work/server.sql" <<'SQL'
SELECT format(E'role %s\t%s %s', rolname, to_jsonb(a) - 'oid' - 'rolname' - 'rolpassword', md5(rolpassword)) FROM pg_authid a WHERE rolname !~ '^pg_';
SELECT format(E'member %s of %s\t%s', member::regrole, roleid::regrole, to_jsonb(m) - 'oid' - 'roleid' - 'member' - 'grantor' || jsonb_build_object('by', grantor::regrole)) FROM pg_auth_members m WHERE member::regrole::text !~ '^pg_';
SELECT format(E'database %s\t%s %s %s %s %s %s %s %s %s', datname, pg_get_userbyid(datdba), pg_encoding_to_char(encoding), datcollate, datctype, datlocprovider,
    coalesce(to_jsonb(d)->>'datlocale', to_jsonb(d)->>'daticulocale'), datconnlimit, datistemplate, rights)
  FROM pg_database d, LATERAL (SELECT array_agg(a::text ORDER BY a::text) AS rights FROM unnest(coalesce(datacl, acldefault('d', datdba))) a) r WHERE datname <> 'template0';
SELECT format(E'setting %s of %s in %s\t%s', split_part(s, '=', 1), CASE setrole WHEN 0 THEN 'all' ELSE setrole::regrole::text END, coalesce(datname, 'all'), s) FROM pg_db_role_setting LEFT JOIN pg_database d ON d.oid = setdatabase, unnest(setconfig) s;
SELECT format(E'right on the setting %s\t%s', parname, array_agg(a::text ORDER BY a::text)) FROM pg_parameter_acl, unnest(paracl) a GROUP BY parname;
SELECT format(E'comment on the role %s\t%s', objoid::regrole, md5(description)) FROM pg_shdescription WHERE classoid = 'pg_authid'::regclass;
SQL
cat > "$work/database.sql" <<'SQL'
\set ON_ERROR_STOP 1
SELECT format(E'extension %s\t%s', extname, CASE extname WHEN 'timescaledb' THEN extversion END) FROM pg_extension;
SELECT format(E'right to pg_stat_statements_reset\t%s', array_agg(CASE grantee WHEN 0 THEN 'PUBLIC' ELSE grantee::regrole::text END ORDER BY grantee::regrole::text)) FROM pg_proc, aclexplode(proacl)
  WHERE proname = 'pg_stat_statements_reset' AND EXISTS (SELECT 1 FROM pg_depend WHERE classid = 'pg_proc'::regclass AND objid = pg_proc.oid AND deptype = 'e') HAVING count(*) > 0;
-- The record of what TimescaleDB's jobs did begins again.
SELECT format(E'sequence %I.%I\t%s', schemaname, sequencename, last_value) FROM pg_sequences WHERE sequencename <> 'bgw_job_stat_history_id_seq';
SELECT format(E'materialized view %s\t%s', oid::regclass, relispopulated) FROM pg_class WHERE relkind = 'm';
-- PostgreSQL writes one in pages, and may leave out those that hold only zeros.
SELECT format(E'large object %s\t%s %s %s', m.oid, lomowner::regrole, (SELECT array_agg(a::text ORDER BY a::text) FROM unnest(coalesce(lomacl, acldefault('L', lomowner))) a),
    (SELECT sum(hashtextextended(pageno || encode(rtrim(data, '\x00'), 'hex'), 0)) FROM pg_largeobject WHERE loid = m.oid AND rtrim(data, '\x00') <> '')) FROM pg_largeobject_metadata m;
SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'timescaledb') AS timescale \gset
\if :timescale
SELECT format(E'hypertable %I.%I\t%s', hypertable_schema, hypertable_name, to_jsonb(h)) FROM timescaledb_information.hypertables h;
SELECT format(E'dimension %s of %I.%I\t%s', dimension_number, hypertable_schema, hypertable_name, to_jsonb(d)) FROM timescaledb_information.dimensions d;
SELECT format(E'chunk %I.%I\t%s', chunk_schema, chunk_name, to_jsonb(c)) FROM timescaledb_information.chunks c;
SELECT format(E'aggregate %I.%I\t%s', view_schema, view_name, to_jsonb(a)) FROM timescaledb_information.continuous_aggregates a;
SELECT format(E'compression of %s\t%s', hypertable, to_jsonb(s)) FROM timescaledb_information.hypertable_compression_settings s;
-- Its own jobs, below 1000, belong to whoever made the extension.
SELECT format(E'job %s\t%s', job_id, to_jsonb(j) - 'next_start' - CASE WHEN job_id < 1000 THEN 'owner' ELSE '' END) FROM timescaledb_information.jobs j;
-- A hypertable's rows, all its chunks' together, whatever form they are in.
SELECT format('SELECT %L || count(*) FROM %s', format(E'rows in the chunks of %I.%I\t', hypertable_schema, hypertable_name), format('%I.%I', hypertable_schema, hypertable_name)) FROM timescaledb_information.hypertables \gexec
\endif
SQL
# Who may do what with an extension's own tables, schemas and functions, a line for each right, under the
# name that a dump gives it: what each has ("has"), and what the extension itself gave as it was made
# ("given"). The owner and a superuser may do all. MAINTAIN is new in PostgreSQL 17, and a function that
# has another form there has a line of its own above.
cat > "$work/members.sql" <<'SQL'
\set ON_ERROR_STOP 1
WITH members AS (
  SELECT 'pg_class'::regclass AS kind, c.oid, relowner AS owner, relacl AS acl, CASE relkind WHEN 'S' THEN 's' ELSE 'r' END::"char" AS type, format('%s.%s %s', nspname, CASE relkind WHEN 'S' THEN 'SEQUENCE' ELSE 'TABLE' END, relname) AS named
    FROM pg_class c JOIN pg_namespace n ON n.oid = relnamespace WHERE relkind IN ('r', 'p', 'v', 'm', 'f', 'S')
  UNION ALL SELECT 'pg_namespace'::regclass, oid, nspowner, nspacl, 'n', 'SCHEMA ' || nspname FROM pg_namespace
  UNION ALL SELECT 'pg_proc'::regclass, p.oid, proowner, proacl, 'f', format('%s.%s %s(%s)', nspname, CASE prokind WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END, proname,
      CASE WHEN prokind = 'a' AND pronargs = 0 THEN '*' ELSE pg_get_function_identity_arguments(p.oid) END) FROM pg_proc p JOIN pg_namespace n ON n.oid = pronamespace
), own AS (SELECT * FROM members m WHERE EXISTS (SELECT 1 FROM pg_depend WHERE classid = kind AND objid = m.oid AND deptype = 'e'))
SELECT format(E'defined: ACL %s\towner\t%s', named, pg_get_userbyid(owner)) FROM own
UNION ALL SELECT DISTINCT format(E'defined: ACL %s\t%s\t%s: %s %s', named, which, CASE grantee WHEN 0 THEN 'PUBLIC' ELSE rolname END, privilege_type, is_grantable)
  FROM own LEFT JOIN pg_init_privs i ON i.classoid = kind AND i.objoid = own.oid AND i.objsubid = 0, LATERAL (VALUES ('has', acl), ('given', initprivs)) r (which, rights),
    aclexplode(coalesce(rights, acldefault(type, owner))) LEFT JOIN pg_roles r2 ON r2.oid = grantee
  WHERE grantee <> owner AND (grantee = 0 OR NOT rolsuper) AND privilege_type <> 'MAINTAIN' AND named !~ '[.]FUNCTION pg_stat_statements_reset[(]';
SQL
# Run four times at once, each for its own part of the tables, which are the same in each run.
cat > "$work/tables.sql" <<'SQL'
\set ON_ERROR_STOP 1
SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'timescaledb') AS timescale \gset
\if :timescale
-- A compressed chunk is read as it is stored: its own rows, and those of what holds the rest.
SET timescaledb.enable_transparent_decompression = off;
\endif
-- Every table's rows, and a sum over what each holds, in whatever order they lie. What TimescaleDB
-- keeps in tables of its own (each chunk, a compressed one's too, and each aggregate) one by one.
-- Not t::text: a table's owner may have made a cast of that, which would run as the superuser. And
-- t.* is the row, where t alone is a column of that name.
SELECT format('SELECT %L || count(*) || '' '' || coalesce(sum(hashtextextended(record_out(t.*)::text, 0)), 0) FROM ONLY %s t',
    CASE WHEN nspname = '_timescaledb_internal' THEN 'stored in ' ELSE 'rows of ' END || format(E'%I.%I\t', nspname, relname), c.oid::regclass)
  FROM (SELECT oid, relname, relnamespace, row_number() OVER (ORDER BY relname LIKE '%compressed', oid) % 4 AS part FROM pg_class WHERE relkind = 'r') c JOIN pg_namespace n ON n.oid = relnamespace
  WHERE part = :part AND nspname NOT IN ('pg_catalog', 'information_schema')
    AND NOT EXISTS (SELECT 1 FROM pg_depend WHERE classid = 'pg_class'::regclass AND objid = c.oid AND deptype = 'e') \gexec
SQL
# A definition, on a line: "defined: TABLE public.checks", a tab, and its text. A right is a line for each.
# Left out: blanks, the order of settings between them, and the parentheses and casts to text that
# PostgreSQL writes otherwise once it has read its own text back (ANY ((ARRAY[...])::text[])).
defined() {
  pg_dump --schema-only --no-password "$@" 2>> "$work/messages" | awk '
    function plain(t) { gsub(/::(character varying|text|bpchar)(\[\])?/, "", t); gsub(/[()]/, "", t); return t }
    function flush() { if (label != "" && !rights) print label "\t" plain(text); text = "" }
    /^-- Name: / { flush(); label = $0; sub(/^-- Name: /, "", label); rights = label ~ /; Type: (DEFAULT )?ACL;/
      type = label; sub(/.*; Type: /, "", type); sub(/;.*/, "", type)
      owner = label; sub(/.*; Owner: /, "", owner); sub(/; Tablespace: .*/, "", owner)
      schema = label; sub(/.*; Schema: /, "", schema); sub(/; Owner: .*/, "", schema)
      sub(/; Type: .*/, "", label); label = "defined: " type " " (schema == "-" ? "" : schema ".") label; text = "owner " owner; next }
    /^SET default_|^--( .*)?$|^$|^.(un)?restrict / { next }
    rights { print label "\t" plain($0); next }
    { sub(/^[ \t]+/, ""); text = text " " $0 }
    END { flush() }' || { tail -n 5 "$work/messages" >&2; return 1; }
}
tables() {
  local part said pids=()
  said=$(mktemp -d "$work/tables.XXXXXX")
  for part in 0 1 2 3; do psql -XqAt -v "part=$part" -d "$1" -f "$work/tables.sql" > "$said/$part" & pids+=("$!"); done
  for part in "${pids[@]}"; do wait "$part"; done
  cat "$said"/*
}
# All that one side, "old" or "new", holds.
holds() {
  : > "$work/members.$1"
  psql -XqAt -v ON_ERROR_STOP=1 -d template1 -f "$work/server.sql"
  while IFS= read -r d <&3; do
    named="dbname='$(printf '%s' "$d" | sed "s/[\\\\']/\\\\&/g")'"
    psql -XqAt -d "$named" -f "$work/members.sql" > "$work/members.$1.one"
    D=$d awk '{ print ENVIRON["D"] ": " $0 }' "$work/members.$1.one" >> "$work/members.$1"
    # A dump tells of the rights on what is an extension's only by how they differ from those it was made
    # with, which are another's where it has changed hands. So its word on them is passed over.
    { psql -XqAt -d "$named" -f "$work/database.sql"; defined -d "$named"; tables "$named"; } |
      D=$d awk -F '\t' 'FILENAME != "-" { own[$1]; next } !($1 in own) { print ENVIRON["D"] ": " $0 }' "$work/members.$1.one" -
  done 3< "$work/databases"
}
# The rights on what is an extension's that one side has and the other has not, but those that the
# extension itself gave there alone: another version of it, or another owner of the database, to whom
# TimescaleDB gives some. Nor is it a loss where one had them as the owner.
rights_of() {
  awk -F '\t' -v side="$1" '
    { file = FILENAME ~ /old$/ ? 1 : 2 }
    $2 == "owner" { owner[file, $1] = $3; next }
    { is[file, $1, $2, $3]; if (file == side && $2 == "has") { at[++n] = $1; right[n] = $3 } }
    END { for (i = 1; i <= n; i++) {
      other = 3 - side; what = at[i]; who = right[i]; sub(/: [A-Z]+ [a-z]+$/, "", who)
      if ((other, what, "has", right[i]) in is || owner[other, what] == who) continue
      if (((side, what, "given", right[i]) in is) && !((other, what, "given", right[i]) in is)) continue
      print what "\t" right[i] } }' "$work/members.old" "$work/members.new"
}
[ -n "${2:-}" ] || sed -i "s/WHERE datname <> 'template0'/WHERE datname NOT IN ('template0', 'template1')/" "$work/server.sql"
{ PGHOST=127.0.0.1 holds old > "$work/old.all"; } & other=$!
holds new > "$work/new.all"
wait "$other"
rights_of 1 | LC_ALL=C sort - "$work/old.all" > "$work/old"
rights_of 2 | LC_ALL=C sort - "$work/new.all" > "$work/new"
# LuxSwirl's tables are there to be found, but where its server is on a database of the operator's own.
if [ -n "$(PGHOST=127.0.0.1 psql -XqAt -d luxswirl -c "SELECT to_regclass('public.alembic_version')")" ]; then
  for kind in 'rows of' 'defined: TABLE'; do grep -q ": $kind " "$work/old" || { echo "no table was found to compare" >&2; exit 1; }; done
fi
cmp -s "$work/old" "$work/new" || {
  echo "the new database is not as the old one:" >&2
  LC_ALL=C comm -3 "$work/old" "$work/new" | awk -F '\t' '{ new = $1 == ""; what = new ? $2 : $1; seen[what] += new ? 2 : 1; if (!(what in at)) { at[what] = ++n; name[n] = what } }
    END { for (i = 1; i <= n && i <= 100; i++) { s = seen[name[i]]; print "  " name[i] ": " (s == 1 ? "not in the new one" : s == 2 ? "only in the new one" : "differs") }; if (n > 100) print "  and " n - 100 " more" }' >&2
  exit 3
}
awk -F '\t' '{ sub(/^.*: /, "", $1) } $1 ~ /^rows / { split($2, n, " "); rows += n[1] } $1 ~ /^rows of / { tables++ } END { printf "%.0f rows in %d tables are as they were, by a sum over what each holds, and so are the definitions and rights of all there is\n", rows, tables }' "$work/new"
INVENTORY
}
# The settings an operator changed, in postgresql.conf or by ALTER SYSTEM, are those that differ
# from the ones the new image chose for this same machine. Who may connect goes as it is, and so
# does a file of the operator's own beside them (a certificate).
carry() { cat <<'CARRY'
set -euo pipefail
export PGUSER=$1 PGOPTIONS='-c search_path=pg_catalog,pg_temp'
new=$2 at=/var/lib/postgresql
read_files() { psql -XAt -v ON_ERROR_STOP=1 -d template1 -c "
  SELECT DISTINCT ON (name) encode(convert_to(name, 'UTF8'), 'hex') || ' ' || encode(convert_to(coalesce(setting, ''), 'UTF8'), 'hex')
  FROM pg_file_settings WHERE name !~ '^(data_directory|hba_file|ident_file|config_file|external_pid_file|shared_preload_libraries|timescaledb\.last_tuned.*)\$'
  ORDER BY name, seqno DESC"; }
PGHOST=127.0.0.1 read_files | sort > /tmp/move/theirs
read_files | sort > /tmp/move/ours
# The new database is to run within the service's limit, and with what compose.yml tells the image. The
# image's own step writes that, as for a database made there.
if [ "$3" != 0 ] || [ -n "$4" ]; then
  while IFS= read -r told; do [ -z "$told" ] || export "${told?}"; done <<< "$4"
  [ "$3" = 0 ] || export TS_TUNE_MEMORY="${TS_TUNE_MEMORY:-$3MB}"
  TMPDIR=/tmp/move PGDATA="$at/$new" bash /docker-entrypoint-initdb.d/*tune*.sh > /tmp/move/tuned 2>&1 || { cat /tmp/move/tuned >&2; exit 1; }
fi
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
# Their names alone: one can hold a password (primary_conninfo).
sed -n -e '2,$s/^\([^ #]*\) = .*/\1/p' -e '2,$s/^# \([^ ]*\) is gone in this PostgreSQL.*/\1 (gone in this PostgreSQL, so left out)/p' /tmp/move/conf
[ "$(wc -l < /tmp/move/conf)" = 1 ] || cat /tmp/move/conf >> "$at/$new/postgresql.conf"
for f in "$at"/*; do
  case "${f##*/}" in PG_VERSION|postmaster.*|postgresql.conf|postgresql.auto.conf|current_logfiles) continue;; esac
  [ ! -f "$f" ] || cp -p "$f" "$at/$new/"
done
CARRY
}
# The containers, beside this script's own, that had the database's volume since the servers stopped:
# one that was started meanwhile may have written to the old database after it was copied.
others() {
  local id
  for id in $(docker ps -aq --filter "volume=$volume"); do
    case " $(docker inspect --format '{{.Name}}' "$id") " in *" /$look "*|*" /$from "*|*" /$to "*) continue;; esac
    if is_running "$id" || [[ "$(started_at "$id")" > "$stopped_at" ]]; then docker inspect --format '{{slice .Name 1}}' "$id"; fi
  done | tr '\n' ' '
}
require_alone() {
  local users; users=$(others)
  [ -z "$users" ] || die "${users}was started while the database was being moved, and what it recorded is not in the copy. Start nothing until the move is done, then run this again"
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
  # The old one ends as it should, unless another server was started on it meanwhile, to which this
  # one's last words would do harm. The new one ends before its files are moved.
  if [ -n "${stopped_at:-}" ] && [ -n "$(others)" ]; then docker kill "$from"; else docker stop -t 60 "$from"; fi
  db=$(service timescaledb)
  [ -z "$db" ] || [ "$(major_of "$db")" = "$old_major" ] || docker stop -t 600 "$db"
  # Docker goes on making a container whose client was stopped: the look goes on until none is left.
  docker rm -fv "$from" "$to"
  is_running "$look" || look_inside
  # Never the only one there is.
  in_volume "[ -s $old_at/PG_VERSION ]" || return 1
  # Out of its place first, so that it is there whole or not at all.
  in_volume "[ ! -e $place/held ] || { rm -rf $part; mv $place $part && sync; }; rmdir $major; rm -rf $part"
  docker rm -fv "$from" "$to"
  state=old
  start_database && start_server
}
failed() {
  set +e
  trap '' HUP INT TERM PIPE
  echo "database: the move did not finish, and the database is as it was, on PostgreSQL $old_major. Starting it again" >&2
  unstoppable put_back || echo "database: LuxSwirl did not start again. Run ./setup.sh" >&2
  tidy 1
  remove_helpers
}
# LuxSwirl's own containers, on the new database. From here on there is no way back for `back`.
start_moved() {
  start_server > /dev/null || say "database: the server did not start again. Run ./setup.sh"
  in_volume "rm -f $place/held && sync"
}
# PostgreSQL's own names, so that nothing else that is there goes. pg_control goes first: from then on
# no server starts on what is left. PG_VERSION, which says that there is a database, goes last, and the
# mark that says it is being removed after that.
remove_old_files() {
  in_volume "cd $old_at && rm -f global/pg_control && sync && rm -rf $pg_directories \
    pg_hba.conf pg_ident.conf postgresql.conf postgresql.auto.conf postmaster.opts postmaster.pid current_logfiles && sync && rm -f PG_VERSION && sync && cd $home && { [ $old_at = . ] || rmdir $old_at 2> /dev/null || :; } && rm -f $major/removing && sync"
}
move() {
  local users began=$SECONDS said mount owner as_server=() memory from_limit=() to_limit=() as_limit=()
  bring_up_unused
  trap failed EXIT
  mount="type=$kind,source=$volume,target="
  say "Stopping LuxSwirl, to move its database"
  docker compose stop luxswirl_server 2> /dev/null
  docker compose stop -t 600 timescaledb 2> /dev/null
  docker rm -fv "$look" > /dev/null
  users=$(docker ps --filter "volume=$volume" --format '{{.Names}}' | tr '\n' ' ')
  [ -z "$users" ] || die "the database's volume is in use by $users. Stop that first"
  look_inside
  stopped_at=$(started_at "$look")
  in_volume "rm -rf $part"
  # The old server runs as the user its files are of, so that none is given to another. The new one
  # runs as the service's own.
  owner=$(in_volume "stat -c %u:%g $old_at/PG_VERSION")
  # Two servers run here where one does, so each has settings for its share of the memory, and
  # together they stay within the one's limit: a third for the old, which only reads.
  memory=$limit
  [ "$memory" -gt 0 ] || memory=$(($(docker info --format '{{.MemTotal}}') / 1048576))
  if [ "$limit" -gt 0 ]; then
    from_limit=(--memory "$((limit / 3))m" --memory-swap "$((limit / 3))m")
    to_limit=(--memory "$((limit * 2 / 3))m" --memory-swap "$((limit * 2 / 3))m")
    as_limit=(--memory "${limit}m")
  fi
  [ -z "$run_as" ] || as_server=(--user "$run_as")
  # The old one, reached by nobody else, changing nothing and running none of its jobs.
  # shellcheck disable=SC2016  # for the container's shell
  docker run -d --name "$from" "${own[@]}" ${from_limit[@]+"${from_limit[@]}"} --user "$owner" -e "POSTGRES_USER=$user" -e "PGDATA=$home/data/$old_at" --network none --shm-size 1g --mount "$mount$home/data" --entrypoint sh "$old_image" -c '
    printf "local all all trust\nhost all all 127.0.0.1/32 trust\n" > /tmp/hba && chmod 644 /tmp/hba
    exec docker-entrypoint.sh postgres -c hba_file=/tmp/hba -c listen_addresses=127.0.0.1 -c port=5432 -c ssl=off -c archive_mode=off \
      -c shared_preload_libraries=timescaledb,pg_stat_statements -c timescaledb.max_background_workers=0 -c shared_buffers=128MB -c work_mem=16MB -c max_parallel_workers_per_gather=2 \
      -c autovacuum=off -c default_transaction_read_only=on' > /dev/null
  wait_for "$from" "the database on PostgreSQL $old_major"
  # The new one writes no byte twice and waits for no disk: were it cut off, it would be made again.
  docker run -d --name "$to" "${own[@]}" ${as_server[@]+"${as_server[@]}"} --network "container:$from" --shm-size 1g --mount "$mount$home" -e "PGDATA=$home/$part" \
    -e "POSTGRES_USER=$user" -e POSTGRES_HOST_AUTH_METHOD=trust "$image" postgres -c listen_addresses= \
    -c shared_preload_libraries=timescaledb,pg_stat_statements -c timescaledb.max_background_workers=0 -c autovacuum=off \
    -c shared_buffers="$((memory / 8 < 4096 ? memory / 8 : 4096))MB" -c maintenance_work_mem="$((memory / 16 < 2048 ? memory / 16 : 2048))MB" -c work_mem=16MB -c max_parallel_workers_per_gather=2 \
    -c fsync=off -c full_page_writes=off -c synchronous_commit=off -c wal_level=minimal -c max_wal_senders=0 > /dev/null
  wait_for "$to" "a new database on PostgreSQL $major"
  # Only now: the image wrote the settings of the new one for the memory it saw as it was made, all of
  # this machine's, as the old one's image did. By that `carry` knows which are the operator's.
  [ "$limit" = 0 ] || docker update "${to_limit[@]}" "$to" > /dev/null
  say "Copying it to PostgreSQL $major"
  # Neither program's errors are shown before what they quote is masked.
  { said=$({ load | docker exec -i "$to" bash -s "$user" "$template1"; } 2>&3); } 3> >(masked >&2) || {
    # A server that a full disk ended says so in its own log alone.
    docker logs "$to" 2>&1 | grep -F -m 1 'No space left on device' | masked >&2 || :
    die "the copy was not finished"
  }
  [ "$(tail -n 1 <<< "$said")" = copied ] || die "the copy was not finished"
  sed '$d' <<< "$said"
  say "Holding the two against each other"
  { said=$({ inventory | docker exec -i "$to" bash -s "$user" "$template1"; } 2>&3); } 3> >(masked >&2) || {
    [ "$?" = 3 ] || exit 1
    die "so the new database is not taken. What is named above is not something a move may change: if it is your own, and can go, drop it, then run this again. If not, tell us: https://github.com/luxardolabs/luxswirl/issues"
  }
  case "$said" in *' are as they were'*) say "$said";; *) die "the comparison was not finished";; esac
  said=$(carry | docker exec -i "$to" bash -s "$user" "$part" "$limit" "$tuned_for")
  [ -z "$said" ] || say "Settings of your own, taken along:" "$said"
  require_alone
  end "$to"
  end "$from"
  # Every byte on the disk, and started once as LuxSwirl will start it.
  docker run --rm --name "$to" "${own[@]}" --network none --user "${run_as:-postgres}" --mount "$mount$home" --entrypoint initdb "$image" --sync-only -D "$home/$part" > /dev/null
  docker run -d --name "$to" "${own[@]}" ${as_limit[@]+"${as_limit[@]}"} ${as_server[@]+"${as_server[@]}"} --env-file <(docker exec "$look" env | grep -E '^POSTGRES_(USER|PASSWORD)=') --network none --shm-size 1g --mount "$mount$home" -e "PGDATA=$home/$part" "$image" \
    postgres -c shared_preload_libraries=timescaledb,pg_stat_statements -c timescaledb.max_background_workers=0 > /dev/null
  wait_for "$to" "the new database, with the settings of the old one,"
  end "$to"
  # From here on the new one is the database: a rename, which happens whole or not at all. An image
  # that refused to start beside the old one (`docker compose up`) left its own place there, empty,
  # or a database that LuxSwirl never ran on, which is set aside.
  # "moved-from" says how the old one was left, and where. "held" is there until LuxSwirl is started.
  in_volume "{ cksum < $old_at/global/pg_control; echo $old_at; } > $part/moved-from && echo ${hold:-$by_hand} > $part/held && echo $home/$place > $part/$mark && chown \$(stat -c %u:%g $part) $part/moved-from $part/held $part/$mark && mkdir -p $major && chown \$(stat -c %u:%g .) $major \
    && { [ ! -e $place ] || rmdir $place 2> /dev/null || mv $place $major/set-aside-$(date +%Y%m%d-%H%M%S); } && sync"
  require_alone
  in_volume "mv $part $place && sync"
  if [ -z "$hold" ]; then
    docker compose up -d --no-deps --wait --wait-timeout 180 timescaledb 2> /dev/null 9>&-
    trap 'tidy; remove_helpers' EXIT
    start_moved
  fi
  trap 'tidy; remove_helpers' EXIT
  began=$((SECONDS - began))
  say "The database is on PostgreSQL $major, after $((began / 60)) min $((began % 60)) s." \
    "What it was on PostgreSQL $old_major stays in the volume, $(mb "$size") MB. Once you are sure of the new one: ./database.sh remove-old"
}

# Whether the server is on compose.yml's own database, the one this moves: .env or a compose.override.yml
# can give it another. setup.sh moves compose.yml's all the same, which has to start.
own_database() {
  case "$(TAG=$(setting TAG) docker compose config luxswirl_server 2> /dev/null 9>&- | sed -n 's/^ *DATABASE__URL: *//p')" in
    ''|*@timescaledb[:/]*) ;;
    *) die "the server's database is one of your own (DATABASE__URL), and this moves compose.yml's alone. Move that one by PostgreSQL's own ways (docs/deployment/installation.md, \"Manual Installation Upgrades\"). Nothing was changed";;
  esac
}
[ "$what" != move ] && [ "$what" != move-again ] || [ -n "$hold" ] || own_database

# One that runs and is LuxSwirl's own needs nothing looked at, whatever an override says of the next one.
# shellcheck disable=SC2016  # for the container's shell
if [ "$what" = start ] && answers "$(service timescaledb)" && docker exec "$(service timescaledb)" sh -c '[ "${PG_MAJOR:-0}" -lt 18 ] || [ -e "$PGDATA/$1" ]' sh "$mark"; then exit 0; fi
remove_helpers
trap 'tidy; remove_helpers' EXIT
judge
# Of two databases that both went on, the older one goes only by this word.
recorded_since=recorded-on-$old_major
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
          "The old one stays as it is, and LuxSwirl goes back to it if anything fails."
        say_leaves;;
      current) [ "$old_major" = - ] || say "The database as it was on PostgreSQL $old_major is still in the volume. Once you are sure of the new one: ./database.sh remove-old";;
    esac;;
  move)
    case "$state" in
      both) say_both;;
      old) judge_move; [ -n "$hold" ] || say_leaves; move;;
      *)
        if [ -z "$hold" ] && [ "$new_major" != - ] && in_volume "[ -e $place/held ]"; then
          start_database
          start_moved
          say "The database is on PostgreSQL $major. The move had been cut off as LuxSwirl was to start on it, and it is started now"
        elif [ -z "$hold" ]; then say "The database is on PostgreSQL $major: there is nothing to move"; fi;;
    esac;;
  back)
    # For setup.sh, which did not get as far as starting LuxSwirl on the new one. Where this very
    # run of it moved the database, nothing is in it that is not in the old. setup.sh removes "held"
    # as it starts it, and from then on this does nothing.
    [ "$old_major" != - ] && in_volume "[ -e $place/held ]" || exit 0
    if [ -z "$hold" ] || [ "$(in_volume "cat $place/held")" != "$hold" ]; then
      # Moved by an earlier run, which was killed. LuxSwirl may have run on it since.
      echo "database: LuxSwirl stays on PostgreSQL $major, to which an earlier run moved the database, with what was recorded there since" >&2 || :
      unstoppable start_both || die "LuxSwirl did not start again. Run ./setup.sh"
      exit 0
    fi
    # There may be no terminal left to write this to.
    echo "database: going back to PostgreSQL $old_major, with everything as it was before the move" >&2 || :
    find_old_image
    unstoppable put_back || die "the database did not start again on PostgreSQL $old_major";;
  move-again)
    [ "$state" = both ] || die "there is nothing to choose here: this volume does not hold two databases that both went on"
    aside="$major/set-aside-$(date +%Y%m%d-%H%M%S)"
    [ -z "$(service timescaledb)" ] || [ "$(major_of "$(service timescaledb)")" != "$major" ] || docker compose stop -t 600 timescaledb 2> /dev/null
    in_volume "mv $place $aside && sync"
    say "The database of PostgreSQL $major is set aside in the volume, in $aside. Now run ./setup.sh, which moves the other." \
      "Once you are sure that you need nothing of it: ./database.sh remove-old set-aside";;
  remove-old)
    word=${2:-}
    case "$word" in ''|set-aside|"$recorded_since") ;; *) die "./database.sh remove-old, alone or with the word that this script gave you. Nothing was changed";; esac
    [ "$state" = current ] || [ "$state" = both ] || die "the database has not been moved, so there is nothing to remove"
    sets_aside=$(in_volume "ls -d $major/set-aside-* 2> /dev/null || :" | tr '\n' ' ')
    if [ "$word" = set-aside ]; then
      [ -n "$sets_aside" ] || { say "There is nothing set aside"; exit 0; }
      [ "$state" = current ] || say_both
    elif [ "$old_major" = - ]; then
      say "There is nothing left of an older database"
      [ -z "$sets_aside" ] || say "Set aside in the volume, with what was recorded there: $sets_aside. To delete that for good: ./database.sh remove-old set-aside"
      exit 0
    else
      # Never the one in use, whatever word is given.
      for id in $(docker ps -q --filter "volume=$volume"); do
        [ "$id" != "$(docker inspect --format '{{.Id}}' "$look" | cut -c1-12)" ] && [ "$(major_of "$id")" != "$major" ] || continue
        user_of=$(docker inspect --format '{{slice .Name 1}}' "$id") stops=
        # LuxSwirl's own container, which its server would start without.
        [ "$id" != "$(service timescaledb)" ] || stops=$(docker ps --filter "label=com.docker.compose.project=$project" --filter "name=luxswirl_server" --format '{{.Names}}' | tr '\n' ' ')
        die "the older database is in use, by $user_of: it is what LuxSwirl runs on now, or something else reads it. ./setup.sh says what there is to choose between. To keep what was recorded on PostgreSQL $major instead, stop it first: docker stop $stops$user_of. Nothing was changed"
      done
      if [ "$state" = both ]; then
        [ "$word" = "$recorded_since" ] || say_both
      else
        ! in_volume "[ -e $place/held ]" || die "LuxSwirl has not run on the new database yet: ./setup.sh was cut off. Run it again first. Nothing was changed"
      fi
    fi
    # LuxSwirl's own, on the new one, has to be there and answer.
    docker compose up -d --no-deps --wait --wait-timeout 180 timescaledb 2> /dev/null 9>&- || die "the database does not start on PostgreSQL $major, so the old one stays"
    [ "$(ask template1 'SHOW data_directory')" = "$pgdata" ] && [ -n "$(ask luxswirl "SELECT to_regclass('public.alembic_version')")" ] || die "the database that runs is not LuxSwirl's on PostgreSQL $major, so the old one stays"
    if [ "$word" = set-aside ]; then
      in_volume "du -sk $sets_aside" | awk '{ all += $1 } END { printf "%d MB are free again\n", all / 1024 }'
      in_volume "rm -rf $sets_aside && sync"
      say "What was set aside is gone"
      exit 0
    fi
    before=$(in_volume "du -sk $old_at" | cut -f1)
    in_volume "echo $old_at \$(cksum < $old_at/global/pg_control) > $major/marking && sync && mv $major/marking $major/removing && sync"
    remove_old_files
    after=$(in_volume "du -sk $old_at 2> /dev/null || echo 0" | cut -f1)
    say "$(((before - after) / 1024)) MB are free again" "The older database is gone. A release that needs it can now start only from a backup, in a volume of its own"
    left=$(in_volume "ls -A $old_at 2> /dev/null | grep -vx $major || :" | tr '\n' ' ')
    [ -z "$left" ] || say "Left there, in $source, since it is not PostgreSQL's own: $left"
    [ -z "$sets_aside" ] || say "Set aside in the volume, with what was recorded there: $sets_aside. To delete that for good: ./database.sh remove-old set-aside";;
esac
