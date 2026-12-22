#!/usr/bin/env bash
# Backs up a LuxSwirl install made with setup.sh, and restores it.
#
#   ./backup.sh [DIR]                 write DIR/luxswirl-<time>/ (default ./backups)
#   ./backup.sh restore <that directory>
#
# A backup holds the database, .env (whose key the database's stored credentials need) and the
# agent's credentials, so keep it private. KEEP_DAYS=14 also removes this script's own backups in
# DIR older than that, once the new one is written. Every night, from cron:
#
#   0 2 * * * cd /opt/luxswirl && KEEP_DAYS=14 ./backup.sh /var/backups/luxswirl
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
umask 077

die() { printf 'backup: %s\n' "$*" >&2; exit 1; }
value() { sed -n "s/^$1=//p" .env | tail -n 1; }
# The image a service runs: NAME (SERVER_IMAGE, AGENT_IMAGE) or the published one, at TAG, as
# compose.yml resolves it.
image() {
  local name=${!1:-}
  [ -n "$name" ] || name=$(value "$1")
  printf '%s:%s\n' "${name:-ghcr.io/luxardolabs/$2}" "$(tag)"
}
tag() { [ -n "${TAG:-}" ] && printf '%s' "$TAG" || value TAG; }
db() { docker compose exec -T timescaledb "$@"; }
sql() { db psql -X -q -v ON_ERROR_STOP=1 -U luxswirl -d "$1" -tAc "$2" < /dev/null; }
# The agent's directory belongs to the agent's user, so a container reads and writes it.
agent_data() {
  local data; data="data/$(value DATA_DIR)"; data="${data%/}/agent"
  mkdir -p "$data"
  docker run --rm -i --network none --user 0 --entrypoint tar -v "$PWD/$data:/data" \
    "$(image AGENT_IMAGE luxswirl-agent)" "$@"
}

if [ "${1:-}" = restore ]; then
  from=${2:-}
  [ -f "$from/database.dump" ] && [ -f "$from/env" ] || die "give a directory backup.sh wrote: ./backup.sh restore backups/luxswirl-<time>"
  from=$(cd "$from" && pwd)
  [ -f .env ] || die "install first, with the backup's own settings: cp $from/env .env && ./setup.sh. Then run this again"
  # The key the backup's stored credentials were written under. A wrong one would lock them.
  [ "$(value SECURITY__FIELD_ENCRYPTION_KEY)" = "$(sed -n 's/^SECURITY__FIELD_ENCRYPTION_KEY=//p' "$from/env" | tail -n 1)" ] || \
    die "SECURITY__FIELD_ENCRYPTION_KEY in .env is not the one this backup was made under. Set it to the one in $from/env, then run this again"
  # The release the backup's database belongs to: an older server refuses a newer one, and the
  # other way round it needs its migrations first.
  version=$(sed -n 's/^TAG=//p' "$from/env" | tail -n 1)
  [ "$(tag)" = "$version" ] || die "this backup is of LuxSwirl $version and this is $(tag). Go to that release first: git checkout v$version && sed -i 's/^TAG=.*/TAG=$version/' .env"
  docker compose stop luxswirl_server luxswirl_agent
  docker compose up -d --wait timescaledb
  # TimescaleDB restores into the version the dump was made with.
  sql postgres "DROP DATABASE IF EXISTS luxswirl WITH (FORCE)"
  sql postgres "CREATE DATABASE luxswirl OWNER luxswirl"
  sql luxswirl "DROP EXTENSION IF EXISTS timescaledb"
  sql luxswirl "CREATE EXTENSION timescaledb VERSION '$(cat "$from/timescaledb-version")'"
  sql luxswirl "SELECT timescaledb_pre_restore()" > /dev/null
  db pg_restore -U luxswirl -d luxswirl --exit-on-error < "$from/database.dump"
  sql luxswirl "SELECT timescaledb_post_restore()" > /dev/null
  agent_data -C /data -xpf - < "$from/agent.tar"
  # Starts what was running, on the restored data.
  docker compose up -d --wait luxswirl_server
  [ -z "$(value LUXSWIRL_AUTH_KEY)" ] || docker compose up -d --no-deps luxswirl_agent
  # nginx looks the server's address up once, when it starts.
  case "$(value COMPOSE_PROFILES)" in proxy) front=nginx_proxy;; *) front=nginx;; esac
  docker compose up -d --force-recreate --no-deps "$front"
  echo "Restored $from"
  exit 0
fi

dir=${1:-./backups}
case "$dir" in -*) die "unknown option $dir (./backup.sh [DIR], or ./backup.sh restore DIR)";; esac
[ -f .env ] || die "there is no .env here: this backs up an install made with ./setup.sh"
case "${KEEP_DAYS:-0}" in *[!0-9]*) die "KEEP_DAYS is a number of days";; esac
mkdir -p "$dir"
to="$dir/luxswirl-$(date +%Y%m%d-%H%M%S)"
# Under another name until it is whole, so a backup that failed is never taken for one.
part="$to.partial"
mkdir "$part"
trap 'rm -rf "$part"' EXIT

docker compose up -d --wait timescaledb 2> /dev/null
sql luxswirl "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'" > "$part/timescaledb-version"
# pg_dump warns of circular foreign keys among TimescaleDB's own tables; its documentation says
# to ignore that..
db pg_dump -U luxswirl -d luxswirl -Fc < /dev/null > "$part/database.dump" 2> "$part/messages" || { cat "$part/messages" >&2; die "pg_dump failed"; }
rm "$part/messages"
# Counted, not `grep -q`: that closes the pipe at its first match, and pg_restore then fails.
[ "$(db pg_restore -l < "$part/database.dump" | grep -c 'TABLE DATA public checks ')" -gt 0 ] || die "the dump does not hold LuxSwirl's checks"
cp .env "$part/env"
agent_data -C /data -cf - . < /dev/null > "$part/agent.tar"
mv "$part" "$to"
trap - EXIT
[ "${KEEP_DAYS:-0}" = 0 ] || find "$dir" -maxdepth 1 -type d -name 'luxswirl-????????-??????' -mtime "+$KEEP_DAYS" -exec rm -rf {} +
echo "Backed up to $to ($(du -sh "$to" | cut -f1))"
