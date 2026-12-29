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
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
umask 077
# See setup.sh: a shell's own ENV would name another env file.
unset ENV

die() { printf 'volume: %s\n' "$*" >&2; exit 1; }
# NAME's value in an env file, without the quotes compose allows around it.
value() { sed -n "s/^$1=//p" "$2" | tail -n 1 | sed -e 's/\r$//' -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/"; }
files="db_data.tar files.tar env"
sums() { ( cd "$1" && for f in $files; do cksum "$f"; done ); }

what=${1:-} dir=${2:-}
[ "$dir" = / ] || dir=${dir%/}
case "$what" in copy|try|restore) ;; *) die "./volume.sh copy DIR, ./volume.sh try DIR or ./volume.sh restore DIR";; esac
case "$dir" in ''|-*) die "give a directory: ./volume.sh $what /var/backups/luxswirl-volume";; esac
[ -f .env ] && [ -n "$(value TAG .env)" ] || die "LuxSwirl is not installed here. On a new machine, install it with the copy's own settings first: cp $dir/env .env && ./setup.sh"
if [ "$what" = copy ]; then
  [ ! -e "$dir" ] || die "$dir is there already: give the copy a directory of its own"
else
  [ -d "$dir" ] || die "there is no directory $dir"
  dir=$(cd "$dir" && pwd)
  for f in $files checksums; do [ -f "$dir/$f" ] || die "$dir is not a whole copy: it has no $f. Nothing was changed"; done
  [ "$(sums "$dir")" = "$(cat "$dir/checksums")" ] || die "$dir is damaged: a file is not as it was written. Nothing was changed"
fi

# This install's database container, made when there is none, and through it the image and volume.
find_volume() {
  db=$(docker compose ps -aq timescaledb)
  if [ -z "$db" ]; then
    docker compose up --no-start --no-deps timescaledb
    db=$(docker compose ps -aq timescaledb)
  fi
  image=$(docker inspect --format '{{.Image}}' "$db")
  volume=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}' "$db")
  [ -n "$volume" ] || die "this install's database is not in a Docker volume"
}

if [ "$what" = try ]; then
  find_volume
  # In a volume with no name, which goes with the container, and on no network.
  trial=$(docker run -d --network none -v "$dir:/copy:ro" "$image" \
    sh -c 'tar -C "$PGDATA" -xpf /copy/db_data.tar && exec docker-entrypoint.sh postgres')
  trap 'docker rm -fv "$trial" > /dev/null' EXIT
  ask() { docker exec "$trial" psql -X -U luxswirl -d luxswirl "$@"; }
  until ask -c 'SELECT 1' > /dev/null 2>&1; do
    [ "$(docker inspect --format '{{.State.Running}}' "$trial")" = true ] || { docker logs --tail 20 "$trial" >&2; die "the database in $dir does not start"; }
    sleep 1
  done
  ask -c "SELECT max(timestamp) AS newest_result FROM check_results" \
    -c "SELECT hypertable_name, num_chunks FROM timescaledb_information.hypertables ORDER BY 1"
  exit 0
fi

if [ "$what" = restore ]; then
  # The database keeps the password and the key it was made with.
  for name in SECURITY__FIELD_ENCRYPTION_KEY POSTGRES_PASSWORD; do
    [ "$(value "$name" .env)" = "$(value "$name" "$dir/env")" ] || die "$name in .env is not the one this copy was made under, so this is a copy of another install, or an older one. Set it to the one in $dir/env, then run this again. Nothing was changed"
  done
  tag=$(value TAG .env) version=$(value TAG "$dir/env")
  [ "$tag" = "$version" ] || die "this copy is of LuxSwirl $version and this is $tag. Go to that release first: git checkout v$version, and set TAG=$version in .env. Nothing was changed"
fi

find_volume
project=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$db")
# What runs now, and is started again when this ends early or has copied.
ran=$(docker ps --filter "label=com.docker.compose.project=$project" --filter label=com.docker.compose.oneoff=False --format '{{.Label "com.docker.compose.service"}}')
# Stopped whole first: compose starts none that is still stopping, as a Ctrl-C can leave one.
# shellcheck disable=SC2086  # a list of services
start_again() { [ -z "$ran" ] || { docker compose stop -t 600 $ran 2> /dev/null; docker compose start $ran; }; }
# Under another name until it is whole, so a copy that failed is never taken for one.
part=
[ "$what" != copy ] || { mkdir "$dir.partial"; part="$dir.partial"; }
trap 'echo "volume: stopped, with the database as it was. Starting LuxSwirl again" >&2; [ -z "$part" ] || rm -rf "$part"; start_again || :' EXIT
# A large database takes longer to shut down than the ten seconds Docker gives it by itself.
# shellcheck disable=SC2086  # a list of services
[ -z "$ran" ] || docker compose stop -t 600 $ran
users=$(docker ps --filter "volume=$volume" --format '{{.Names}}')
[ -z "$users" ] || die "the volume $volume is in use by $users. Stop that first"
# Empty where the volume holds no database, as a restore cut off halfway can leave it.
state=$(docker run --rm --network none --user postgres -v "$volume:/db:ro" "$image" \
  sh -c '[ ! -e /db/global/pg_control ] || pg_controldata /db' | sed -n 's/^Database cluster state: *//p') || state="its state cannot be read"

if [ "$what" = copy ]; then
  [ "$state" = "shut down" ] || die "the database in $volume was not shut down cleanly (${state:-there is none}). Run this again once LuxSwirl is up"
  # Docker would keep what a container prints in its log.
  docker run --rm --network none --log-driver none -v "$volume:/db:ro" "$image" tar -C /db -cf - . > "$part/db_data.tar"
  docker run --rm --network none --log-driver none -v "$PWD:/install:ro" "$image" tar -C /install -cf - data nginx > "$part/files.tar"
  cat .env > "$part/env"
  # The copy is good whether LuxSwirl starts or not.
  started=0; start_again || started=1
  ran=
  sums "$part" > "$part/checksums"
  mv "$part" "$dir"
  trap - EXIT
  echo "Copied $volume to $dir ($(du -sh "$dir" | cut -f1))"
  exit "$started"
fi

[ "${state:-shut down}" = "shut down" ] || die "the database in $volume was not shut down cleanly ($state). Run this again once LuxSwirl is up. If that database cannot start any more, remove it (docker compose down, then docker volume rm $volume) and run this again"
trap 'echo "volume: stopped while replacing the database, which is not whole now. Run the same restore again" >&2' EXIT
docker run --rm -i --network none -v "$volume:/db" "$image" \
  sh -c 'find /db -mindepth 1 -delete && tar -C /db -xpf -' < "$dir/db_data.tar"
# nginx's files that it replaces are kept. A certificate of the operator's own stays in place: only
# one that setup.sh made goes.
kept="nginx/before-restore-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$kept" nginx/conf.d nginx/ssl
cp -pR nginx/conf.d nginx/ssl "$kept/"
leave=--exclude=nginx/ssl
[ "$(head -n 1 nginx/ssl/self-signed 2>/dev/null)" != "$(cksum < nginx/ssl/fullchain.pem 2>/dev/null)" ] || leave=
docker run --rm -i --network none -v "$PWD:/install" "$image" tar -C /install -xpf - $leave < "$dir/files.tar"
trap 'echo "volume: the copy is back, and LuxSwirl did not start on it. Run ./setup.sh once the cause above is put right" >&2' EXIT
# Not `docker compose up`: setup.sh starts the agent only where there is one, and takes another
# network range when .env's is in use on this machine.
TAG=$tag ./setup.sh
trap - EXIT
echo "Restored $dir. nginx's files from before it are in $kept"
