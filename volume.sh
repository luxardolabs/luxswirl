#!/usr/bin/env bash
# Copies the whole database volume of a LuxSwirl install made with setup.sh, and puts it back: for a
# database so large that backup.sh takes too long. LuxSwirl is stopped while it copies.
#
#   ./volume.sh copy DIR       write DIR, which must not be there yet
#   ./volume.sh try DIR        start that copy on its own, and say what it holds
#   ./volume.sh restore DIR    replace this install's database, data/ and nginx/ with it
#
# The volume is the one this install's own database container has, whatever the install is called.
# It is read or written only while no container uses it and its database is shut down. A copy holds
# .env, whose key the database's stored credentials need, so keep it private.
#
# A copy also holds this script. Run from a copy, it works on the install it is started in.
set -euo pipefail
from=$PWD here=$(dirname "${BASH_SOURCE[0]}")
script="$(cd "$here" && pwd)/$(basename "${BASH_SOURCE[0]}")"
[ ! -f "$here/compose.yml" ] || cd "$here"
umask 077
# See setup.sh: a shell's own ENV would name another env file.
unset ENV

die() { printf 'volume: %s\n' "$*" >&2; exit 1; }
# NAME's value in an env file (.env), as compose reads it: without the quotes around it, or, with
# none, without a comment after it and the blanks at its end. The same in setup.sh, backup.sh,
# volume.sh and database.sh.
value() {
  [ -f "${2:-.env}" ] || return 0
  sed -n "s/^$1=//p" "${2:-.env}" | tail -n 1 | sed -e 's/\r$//' \
    -e 's/^"\(.*\)"[[:blank:]]*\(#.*\)\{0,1\}$/\1/;t' -e "s/^'\(.*\)'[[:blank:]]*\(#.*\)\{0,1\}\$/\1/;t" \
    -e 's/ #.*$//' -e 's/[[:blank:]]*$//'
}
files="db_data.tar files.tar env volume.sh"
sums() { ( cd "$1" && for f in $files; do cksum "$f"; done ); }
# A --mount of a directory of this machine, whatever its name holds.
bind() { printf 'type=bind,"src=%s",target=%s%s' "${1//\"/\"\"}" "$2" "${3:+,$3}"; }
# Refuses when BYTES, and 1 GB for what is written meanwhile, do not fit in the KILOBYTES free.
fits() {
  local needs=$(($1 / 1048576 + 1024)) has=$(($2 / 1024))
  [ "$needs" -le "$has" ] || die "there is not enough room $3: this needs $needs MB there, and $has MB are free. Nothing was changed"
}
# Runs a command that the end of this terminal does not end, nor a second Ctrl-C: in a process
# group of its own, and with no output, since there may be nothing left to write it to.
unstoppable() {
  trap '' HUP INT TERM PIPE
  set -m
  "$@" < /dev/null > /dev/null 2>&1 &
  set +m
  wait "$!"
}
# A signal ends a run as a failure, once the command that runs has ended. With no trap for it, bash does what
# is for a run's end from inside the signal, and can wait there for good. A second one must not end that as
# it begins.
trap 'trap "" HUP INT TERM; exit 129' HUP
hear_stops() {
  trap 'trap "" HUP INT TERM; exit 130' INT
  trap 'trap "" HUP INT TERM; exit 143' TERM
}
hear_stops
# What every EXIT trap does: says why, and runs what puts things right.
ended() {
  set +e
  trap '' HUP INT TERM PIPE
  [ -z "$1" ] || echo "volume: $1" >&2
  unstoppable "${@:2}"
}
# The one container of this run's own, by name, so that it can be ended with the run.
helper="luxswirl-volume-$$"
# And twice more later: Docker goes on making one whose client was stopped before it was there.
remove_helper() { docker rm -fv "$helper"; { sleep 30; docker rm -fv "$helper"; sleep 120; docker rm -fv "$helper"; } & }
# What each `docker run` below has.
once=(--rm --name "$helper" --network none --log-driver none)
# A tar as a container's first process would not hear a Ctrl-C.
# shellcheck disable=SC2016  # for the container's shell
tar_out='trap "exit 130" HUP INT TERM; tar -cf - "$@" & wait "$!"'

what=${1:-} dir=${2:-}
[ "$dir" = / ] || dir=${dir%/}
case "$what" in copy|try|restore) ;; *) die "./volume.sh copy DIR, ./volume.sh try DIR or ./volume.sh restore DIR";; esac
case "$dir" in ''|-*) die "give a directory: ./volume.sh $what /var/backups/luxswirl-volume";; /*) ;; *) dir="$from/$dir";; esac
[ -f compose.yml ] || die "run this in the directory LuxSwirl is installed in"
[ ! -e .env ] || [ -r .env ] || die "this user cannot read .env (try sudo)"
[ -f .env ] && [ -n "$(value TAG .env)" ] || die "LuxSwirl is not installed here. On a new machine, install it with the copy's own settings first: cp $dir/env .env && ./setup.sh"
if [ "$what" = copy ]; then
  [ ! -e "$dir" ] || die "$dir is there already: give the copy a directory of its own"
  # The agent's directory, data/ or data/<DATA_DIR>/, is followed where data/ itself is a link.
  agent_data="data/$(value DATA_DIR .env)"; agent_data=${agent_data%/}
  for d in "$agent_data" "$agent_data/agent" nginx/conf.d nginx/ssl; do
    [ "$d" = data ] || [ ! -L "$d" ] || die "$d is a link, and a copy would hold the link alone. Move the directory itself there, then run this again. Nothing was changed"
  done
  mkdir -p data
  near=$dir
  until [ -d "$near" ]; do near=$(dirname "$near"); done
  for d in data nginx; do
    case "$(cd "$near" && pwd -P)/" in "$(cd "$d" && pwd -P)"/*) die "$dir is inside $d/, which is copied too: give the copy a directory outside it. Nothing was changed";; esac
  done
else
  [ -d "$dir" ] || die "there is no directory $dir"
  dir=$(cd "$dir" && pwd)
  for f in $files checksums; do [ -f "$dir/$f" ] || die "$dir is not a whole copy: it has no $f. Nothing was changed"; done
  [ "$(sums "$dir")" = "$(cat "$dir/checksums")" ] || die "$dir is damaged: a file is not as it was written. Nothing was changed"
fi

# This install's database container, made when there is none, and through it the image and volume,
# where the volume is mounted, and the database's own place in it: 18/docker, or, before
# PostgreSQL 18, the volume itself (database.sh). A copy holds that and nothing beside it.
find_volume() {
  local major found
  db=$(docker compose ps -aq timescaledb)
  if [ -z "$db" ]; then
    docker compose up --no-start --no-deps timescaledb
    db=$(docker compose ps -aq timescaledb)
  fi
  image=$(docker inspect --format '{{.Image}}' "$db")
  read -r volume mounted <<< "$(docker inspect --format '{{range .Mounts}}{{if or (eq .Destination "/var/lib/postgresql/data") (eq .Destination "/var/lib/postgresql")}}{{.Name}} {{.Destination}}{{end}}{{end}}' "$db")"
  [ -n "$volume" ] && [ -n "$mounted" ] || die "this install's database is not in a Docker volume"
  at=.
  [ "$mounted" != /var/lib/postgresql ] || {
    # shellcheck disable=SC2016  # for the container's shell
    major=$(docker run "${once[@]}" "$image" sh -c 'echo "$PG_MAJOR"')
    at="$major/docker"
    found=$(docker run "${once[@]}" -v "$volume:/db:ro" "$image" sh -c "[ -e /db/$major/restoring ] || cat /db/$at/PG_VERSION 2> /dev/null || find /db -maxdepth 5 \\( -name base -o -name pg_wal -o -path /db/$major \\) -prune -o -name PG_VERSION -print | sort | head -n 1 | xargs -r cat")
    [ -z "$found" ] || [ "$found" = "$major" ] || die "this install's database is of PostgreSQL $found, and this release runs on $major. Run ./setup.sh first, which moves it. Nothing was changed"
  }
}

trap 'ended "" remove_helper' EXIT
if [ "$what" = try ]; then
  find_volume
  # In a volume with no name, which goes with the container, and on no network.
  # A copy from before PostgreSQL 18 is of the whole volume, and starts on the PostgreSQL it says.
  # shellcheck disable=SC2016  # for the container's shell
  copied=$(docker run "${once[@]}" --mount "$(bind "$dir" /copy readonly)" "$image" sh -c 'mkdir /tmp/c && tar -C /tmp/c -xf /copy/db_data.tar ./PG_VERSION 2> /dev/null && cat /tmp/c/PG_VERSION || :')
  if [ -n "$copied" ] && [ "$at" != . ]; then
    mounted=/var/lib/postgresql/data
    starts=(timescale/timescaledb:latest-pg"$copied")
  else starts=("$image"); fi
  fits "$(wc -c < "$dir/db_data.tar")" "$(docker run "${once[@]}" "$image" df -Pk /var/lib/postgresql | awk 'END { print $4 }')" "where Docker keeps its volumes, to unpack the copy beside the database"
  # With the copy's own password, which its pg_hba.conf may ask for on the socket too.
  PGPASSWORD=$(value POSTGRES_PASSWORD "$dir/env") docker run -d --name "$helper" -e PGPASSWORD --network none --mount "$(bind "$dir" /copy readonly)" "${starts[@]}" \
    sh -c "tar -C $mounted -xpf /copy/db_data.tar && exec docker-entrypoint.sh postgres" > /dev/null
  ask() { docker exec -e PGOPTIONS="-c search_path=pg_catalog,pg_temp" "$helper" psql -X -U luxswirl -d luxswirl "$@"; }
  tries=0
  until says=$(ask -c 'SELECT 1' 2>&1); do
    [ "$(docker inspect --format '{{.State.Running}}' "$helper")" = true ] || { docker logs --tail 20 "$helper" >&2; die "the database in $dir does not start"; }
    case "$says" in
      *"starting up"*|*"shutting down"*|*"in recovery"*|*"not yet accepting"*) ;;
      *FATAL*|*fe_sendauth*) die "the database in $dir does not let this script in, by its pg_hba.conf and the POSTGRES_PASSWORD of $dir/env: $says";;
    esac
    tries=$((tries + 1))
    [ "$tries" -lt 900 ] || die "the database in $dir does not answer: $says"
    sleep 1
  done
  # As whoever has what is read: it can be a view, and run what that role made.
  owner=$(ask -tAc "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = to_regclass('public.check_results')")
  [ "${owner:-luxswirl}" = luxswirl ] || PGPASSWORD=$(value DATABASE__APP_URL "$dir/env" | sed -E 's#^[^:]*://[^:]*:([^@]*)@.*#\1#')
  PGPASSWORD=${PGPASSWORD:-$(value POSTGRES_PASSWORD "$dir/env")} docker exec -e PGPASSWORD "$helper" psql -X -U "${owner:-luxswirl}" -d luxswirl -c "SELECT max(timestamp) AS newest_result FROM check_results" \
    -c "SELECT hypertable_name, num_chunks FROM timescaledb_information.hypertables ORDER BY 1"
  docker rm -fv "$helper" > /dev/null
  trap - EXIT
  exit 0
fi

if [ "$what" = restore ]; then
  # The database keeps the password and the key it was made with.
  for name in SECURITY__FIELD_ENCRYPTION_KEY POSTGRES_PASSWORD; do
    [ "$(value "$name" .env)" = "$(value "$name" "$dir/env")" ] || die "$name in .env is not the one this copy was made under, so this is a copy of another install, or an older one. Set it to the one in $dir/env, then run this again. Nothing was changed"
  done
  tag=$(value TAG .env) version=$(value TAG "$dir/env")
  [ "$tag" = "$version" ] || die "this copy is of LuxSwirl $version and this is $tag. Nothing was changed. To go back to it, with that release, type these here. The last one deletes the database that is here now, with what was recorded since the copy:
  git checkout v$version
  sed -i 's/^TAG=.*/TAG=$version/' .env
  docker compose rm -sf timescaledb
  $(printf '%q' "$dir/volume.sh") restore $(printf '%q' "$dir")"
fi

find_volume
project=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$db")
containers() { docker ps --filter "label=com.docker.compose.project=$project" --filter label=com.docker.compose.oneoff=False "$@"; }
# What runs now, whichever compose file or profile it is of, and is started again at the end.
ran=$(containers --format '{{.Label "com.docker.compose.service"}}' | sort -u | tr '\n' ' ')
# Stopped whole first: compose starts none that is still stopping, as a Ctrl-C can leave one.
# shellcheck disable=SC2086  # a list of services
start_again() { [ -z "$ran" ] || { docker compose stop -t 600 $ran; docker compose start $ran; }; }
part=
undo() { remove_helper; [ -z "$part" ] || rm -rf "$part"; start_again; }

# Room is looked for while LuxSwirl still runs.
if [ "$what" = copy ]; then
  mkdir -p "$(dirname "$dir")"
  bytes=$(docker run "${once[@]}" -v "$volume:/db:ro" --mount "$(bind "$PWD/data" /from/data readonly)" --mount "$(bind "$PWD/nginx" /from/nginx readonly)" "$image" \
    sh -c 'find "/db/$1" /from -type f -exec stat -c %s {} + 2> /dev/null || :' sh "$at" | awk '{ all += $1 + 1024 } END { printf "%.0f", all }')
  fits "$bytes" "$(df -Pk "$(dirname "$dir")" | awk 'END { print $4 }')" "in $(dirname "$dir")"
  # Under another name until it is whole, so a copy that failed is never taken for one.
  mkdir "$dir.partial" || die "another copy to $dir is being made, or was killed: remove $dir.partial if none is. Nothing was changed"
  part="$dir.partial"
else
  # What is there now goes first, so its room counts as free.
  fits "$(wc -c < "$dir/db_data.tar")" "$(docker run "${once[@]}" -v "$volume:/db:ro" "$image" sh -c "df -Pk /db | tail -n 1; du -sk /db/$at" | awk 'NR == 1 { free = $4 } NR == 2 { free += $1 } END { printf "%.0f", free }')" "where Docker keeps its volumes, once the database there is gone"
fi
trap 'ended "stopped, with the database as it was.${ran:+ Starting LuxSwirl again}" undo || echo "volume: LuxSwirl did not start again. Run ./setup.sh" >&2' EXIT
# A large database takes longer to shut down than the ten seconds Docker gives it by itself.
# shellcheck disable=SC2086  # a list of services
[ -z "$ran" ] || docker compose stop -t 600 $ran
users=$(docker ps --filter "volume=$volume" --format '{{.Names}}')
[ -z "$users" ] || die "the volume $volume is in use by $users. Stop that first"
# Empty where the volume holds no database, as a restore cut off halfway can leave it.
state=$(docker run "${once[@]}" --user postgres -v "$volume:/db:ro" "$image" \
  sh -c "[ ! -e /db/$at/global/pg_control ] || pg_controldata /db/$at" | sed -n 's/^Database cluster state: *//p') || state="its state cannot be read"

if [ "$what" = copy ]; then
  [ "$state" = "shut down" ] || die "the database in $volume was not shut down cleanly (${state:-there is none}). Run this again once LuxSwirl is up"
  docker run "${once[@]}" -v "$volume:/db:ro" "$image" sh -c "$tar_out" sh -C /db "$at" > "$part/db_data.tar"
  docker run "${once[@]}" --mount "$(bind "$PWD/data" /install/data readonly)" --mount "$(bind "$PWD/nginx" /install/nginx readonly)" "$image" \
    sh -c "$tar_out" sh -C /install data nginx > "$part/files.tar"
  cat .env > "$part/env"
  cat "$script" > "$part/volume.sh"; chmod 700 "$part/volume.sh"
  # The copy is good whether LuxSwirl starts or not, and is finished with no terminal too.
  started=0
  [ -z "$ran" ] || echo "The database is copied. Starting LuxSwirl again" || :
  unstoppable start_again || started=1
  hear_stops
  [ "$started" = 0 ] || echo "volume: LuxSwirl did not start again. Run ./setup.sh" >&2 || :
  ran=
  sums "$part" > "$part/checksums"
  mv "$part" "$dir"
  trap - EXIT
  echo "Copied $volume to $dir ($(du -sh "$dir" | cut -f1))"
  exit "$started"
fi

[ "${state:-shut down}" = "shut down" ] || die "the database in $volume was not shut down cleanly ($state). Run this again once LuxSwirl is up. If that database cannot start any more, remove it (docker compose down, then docker volume rm $volume) and run this again"
trap 'ended "stopped while replacing the database, which is not whole now. Run the same restore again.${ran:+ These ran before it: $ran}" remove_helper' EXIT
if [ "$at" = . ]; then docker run "${once[@]}" -i -v "$volume:/db" "$image" sh -c 'find /db -mindepth 1 -delete && tar -C /db -xpf -' < "$dir/db_data.tar"
else
  # The database as it was on an older PostgreSQL, where that is still there, is none of this. Until
  # the copy is in whole, a mark keeps database.sh from taking that one for the install's own.
  docker run "${once[@]}" -i -v "$volume:/db" "$image" sh -c "mkdir -p /db/${at%/*} && touch /db/${at%/*}/restoring && sync && rm -rf /db/$at && tar -C /db -xpf - && sync && rm /db/${at%/*}/restoring" < "$dir/db_data.tar"
fi
# nginx's files that it replaces are kept. A certificate of the operator's own stays in place: only
# one that setup.sh made goes.
kept="nginx/before-restore-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$kept" nginx/conf.d nginx/ssl data
for f in nginx/*; do
  case "$f" in nginx/before-restore-*) ;; *) cp -pR "$f" "$kept/";; esac
done
leave=--exclude=nginx/ssl
[ "$(head -n 1 nginx/ssl/self-signed 2>/dev/null)" != "$(cksum < nginx/ssl/fullchain.pem 2>/dev/null)" ] || leave=
docker run "${once[@]}" -i --mount "$(bind "$PWD/data" /install/data)" --mount "$(bind "$PWD/nginx" /install/nginx)" "$image" tar -C /install -xpf - $leave < "$dir/files.tar"
trap 'ended "the copy is back, and LuxSwirl did not start on it. Run ./setup.sh once the cause above is put right.${ran:+ These ran before it: $ran}" :' EXIT
# Not `docker compose up`: setup.sh starts the agent only where there is one, and takes another
# network range when .env's is in use on this machine.
# This copy is the backup it would make before it updates an older TimescaleDB.
BACKED_UP=1 TAG=$tag ./setup.sh
trap - EXIT
# setup.sh starts LuxSwirl's own services, and not one of another profile or of an override's.
for s in $ran; do
  for id in $(containers -aq --filter "label=com.docker.compose.service=$s"); do docker start "$id" > /dev/null || :; done
done
echo "Restored $dir. nginx's files from before it are in $kept"
idle=$(containers -a --filter status=created --filter status=exited --format '{{.Names}}' | tr '\n' ' ')
[ -z "$idle" ] || echo "Not running: $idle(what was not running as this restore began is not started, and an interrupted one before it stopped everything). To start one: docker start <name>"
