#!/usr/bin/env bash
# Backs up a LuxSwirl install made with setup.sh, and restores it.
#
#   ./backup.sh [DIR]                 write DIR/luxswirl-<time>/ (default ./backups)
#   ./backup.sh restore <that directory>
#
# A restore puts back all of a backup but .env, and keeps nginx's files it replaces beside them.
# A backup holds the database, .env (whose key the database's stored credentials need), the
# agent's credentials, and nginx's site and self-signed certificate, so keep it private. KEEP_DAYS=14
# also removes this script's own backups in DIR older than that, once the new one is written. Every
# night, from cron:
#
#   0 2 * * * cd /opt/luxswirl && KEEP_DAYS=14 ./backup.sh /var/backups/luxswirl
#
# BACKUP_HEARTBEAT_URL, in .env or the environment, is told of each backup: a POST to it when one
# is done, and to it with /fail, saying why, when one fails. It is the address of a LuxSwirl
# heartbeat, or of a Healthchecks.io check, which tells you when no backup was made at all.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
umask 077
# See setup.sh: a shell's own ENV would name another env file.
unset ENV

why="a command failed"
die() { why=$*; printf 'backup: %s\n' "$*" >&2; exit 1; }
# NAME's value in an env file (.env), as compose reads it: without the quotes around it, or, with
# none, without a comment after it and the blanks at its end. The same in setup.sh, backup.sh and
# volume.sh.
value() {
  [ -f "${2:-.env}" ] || return 0
  sed -n "s/^$1=//p" "${2:-.env}" | tail -n 1 | sed -e 's/\r$//' \
    -e 's/^"\(.*\)"[[:blank:]]*\(#.*\)\{0,1\}$/\1/;t' -e "s/^'\(.*\)'[[:blank:]]*\(#.*\)\{0,1\}\$/\1/;t" \
    -e 's/ #.*$//' -e 's/[[:blank:]]*$//'
}
# As the database's superuser, which finds PostgreSQL's own functions alone: the server's role may
# make others in the same database, and one of those would run with every right.
db() { docker compose exec -T -e PGOPTIONS="-c search_path=pg_catalog,pg_temp" timescaledb "$@"; }
sql() { db psql -X -q -v ON_ERROR_STOP=1 -U luxswirl -d "$1" -tAc "$2" < /dev/null; }
# The agent's directory belongs to the agent's user, so a container reads and writes it: the
# database's image, which is here whenever the database runs, whatever release is being installed.
agent_data() {
  local data; data="data/$(value DATA_DIR)"; data="${data%/}/agent"
  mkdir -p "$data"
  docker run --rm -i --network none --user 0 --entrypoint tar -v "$PWD/$data:/data" \
    "$(docker inspect --format '{{.Image}}' "$(docker compose ps -q timescaledb)")" "$@"
}
files="database.dump timescaledb-version env agent.tar nginx.tar"
sums() { ( cd "$1" && for f in $files; do cksum "$f"; done ); }

# compose.yml resolves only with the front's address. An .env from before it has none until
# setup.sh chooses it, and a backup, which leaves the front alone, does not wait for that.
[ -n "$(value FRONT_NGINX_ADDRESS 2>/dev/null)" ] || [ "${1:-}" = restore ] || export FRONT_NGINX_ADDRESS="${FRONT_NGINX_ADDRESS:-192.0.2.10}"

if [ "${1:-}" = restore ]; then
  from=${2:-}
  [ -d "$from" ] || die "give a directory backup.sh wrote: ./backup.sh restore backups/luxswirl-<time>"
  from=$(cd "$from" && pwd)
  # All of it, as it was written: part of a copy is found here, while the install still runs.
  for f in $files checksums; do [ -f "$from/$f" ] || die "$from is not a whole backup: it has no $f. Nothing was changed"; done
  [ "$(sums "$from")" = "$(cat "$from/checksums")" ] || die "$from is damaged: a file is not as it was written. Nothing was changed"
  [ -f .env ] || die "install first, with the backup's own settings: cp $from/env .env && ./setup.sh. Then run this again"
  # The key the backup's stored credentials were written under. A wrong one would lock them.
  [ "$(value SECURITY__FIELD_ENCRYPTION_KEY)" = "$(value SECURITY__FIELD_ENCRYPTION_KEY "$from/env")" ] || \
    die "SECURITY__FIELD_ENCRYPTION_KEY in .env is not the one this backup was made under. Set it to the one in $from/env, then run this again"
  front_at=$(value FRONT_NGINX_ADDRESS)
  [ -n "$front_at" ] || ! grep -q 'FRONT_NGINX_ADDRESS:?' compose.yml || die "run ./setup.sh first: .env has no FRONT_NGINX_ADDRESS. Then run this again"
  version=$(value TAG "$from/env")
  tag=${TAG:-$(value TAG)}
  [ "$tag" = "$version" ] || die "this backup is of LuxSwirl $version and this is $tag. Go to that release first: git checkout v$version, and set TAG=$version in .env"

  # Asked itself, not by its health: that needs the database named luxswirl, which a restore
  # stopped halfway may have left without. Over the network, as that does: on its socket alone a
  # server answers that updates TimescaleDB and then ends (compose.yml), and would end this too.
  docker compose up -d timescaledb
  waits=$((SECONDS + 300))
  # shellcheck disable=SC2016  # for the container's shell
  until docker compose exec -T timescaledb sh -c 'PGPASSWORD=$POSTGRES_PASSWORD psql -X -h 127.0.0.1 -U luxswirl -d postgres -c "SELECT 1"' > /dev/null 2>&1 < /dev/null; do
    [ "$SECONDS" -lt "$waits" ] || die "the database did not start in five minutes: docker compose logs timescaledb. Nothing was changed"
    sleep 1
  done
  case ",$(value COMPOSE_PROFILES)," in *,proxy,*) front=nginx_proxy;; *) front=nginx;; esac
  # The agent this install runs: the bundled one, or the one on this machine's network.
  agent=luxswirl_agent; [ "$(value BUNDLED_AGENT)" != 0 ] || agent=luxswirl_agent_standalone
  # Beside the live database, which is dropped only once the backup is in whole. Until then a
  # failure starts the server and its agent again on the data they had.
  undo() {
    sql postgres "DROP DATABASE IF EXISTS luxswirl_restoring WITH (FORCE)"
    # Stopped whole first: compose starts none that is still stopping, as a Ctrl-C can leave one.
    local down=0
    for s in luxswirl_server "$agent"; do
      docker compose stop "$s"
      # An install that was never given a key has no agent to start.
      docker compose start "$s" || { [ "$s" = "$agent" ] && [ -z "$(value LUXSWIRL_AUTH_KEY)" ]; } || down=1
    done
    docker compose restart "$front" || down=1
    return "$down"
  }
  # In a process group of its own and with no output, so that neither a second Ctrl-C nor the end
  # of this terminal stops it.
  failed() {
    set +e
    trap '' HUP INT TERM PIPE
    echo "backup: the restore failed, and the database is as it was. Starting LuxSwirl again" >&2
    set -m
    undo < /dev/null > /dev/null 2>&1 &
    wait "$!" || echo "backup: LuxSwirl did not start again. Run ./setup.sh" >&2
  }
  trap failed EXIT
  docker compose stop luxswirl_server "$agent"
  new=luxswirl_restoring
  # Restored is what each role had, as that role. The server's could have been told to make a
  # function, and to have it run by a constraint, an index or a trigger of its tables: restored by
  # the superuser, it would run a program on this machine.
  role_in() { value DATABASE__APP_URL "$1" | sed -nE 's#^[^:]*://([A-Za-z0-9_-]+):.*#\1#p' | grep -vx luxswirl || :; }
  list=$(db pg_restore -l < "$from/database.dump" | grep -v '^;') || die "the backup's database cannot be read. Nothing was changed"
  # The last word of a line is whose it is. Whoever had LuxSwirl's own table is the server's role.
  had=$(printf '%s\n' "$list" | sed -nE 's/^[0-9]+; [0-9]+ [0-9]+ TABLE public alembic_version ([A-Za-z0-9_-]+)$/\1/p' | grep -vx luxswirl || :)
  role=$(role_in .env); role=${role:-$(role_in "$from/env")}
  # The operator's own, where no DATABASE__APP_URL names one. A superuser's is restored as luxswirl's
  # is, and one that is not here could not sign in to what is restored.
  if [ -z "$role" ] && [ -n "$had" ]; then
    case "$(sql postgres "SELECT rolsuper FROM pg_roles WHERE rolname = '$had'")" in
      f) role=$had;;
      '') die "the backup's tables belong to the role $had, and this database has none of that name. Make it first (docker compose exec timescaledb psql -U luxswirl -c 'CREATE ROLE ...'), then run this again";;
    esac
  fi
  servers=$(printf '%s\n' luxswirl_app "$role" "$(role_in "$from/env")" "$had" | sort -u | tr '\n' ' ')
  # What belongs to nobody is an extension, the superuser's, or a cast, which the role can make.
  whose() {
    printf '%s\n' "$list" | awk -v servers=" $servers" -v want="$1" '
      { owner = $0; sub(/.* /, "", owner); its = owner != "" ? index(servers, " " owner " ") > 0 : $0 !~ /^[0-9]+; [0-9]+ [0-9]+ (EXTENSION|COMMENT) - / }
      its == (want == "role")'
  }
  restore() {
    local as=luxswirl own=
    [ "$1" != role ] || { as=$role own=--no-owner; }
    whose "$1" | db sh -c 'cat > /tmp/luxswirl-restore.list'
    # shellcheck disable=SC2086  # an option, or none
    docker compose exec -T timescaledb pg_restore -U "$as" -d "$new" $own --exit-on-error -L /tmp/luxswirl-restore.list "${@:2}" < "$from/database.dump"
  }
  # A new machine may not have the role yet. Its password and rights come with the migrations below;
  # until then it signs in from inside the database's container alone.
  [ -z "$role" ] || {
    [ -n "$(sql postgres "SELECT 1 FROM pg_roles WHERE rolname = '$role'")" ] || sql postgres "CREATE ROLE \"$role\" LOGIN"
    [ "$(sql postgres "SELECT rolsuper FROM pg_roles WHERE rolname = '$role'")" = f ] || die "DATABASE__APP_URL names $role, which is a superuser. Name a role of LuxSwirl's own (luxswirl_app), then run this again"
  }
  sql postgres "DROP DATABASE IF EXISTS $new WITH (FORCE)"
  sql postgres "CREATE DATABASE $new OWNER luxswirl"
  sql "$new" "DROP EXTENSION IF EXISTS timescaledb"
  # TimescaleDB restores into the version the dump was made with.
  sql "$new" "CREATE EXTENSION timescaledb SCHEMA public VERSION '$(cat "$from/timescaledb-version")'"
  sql "$new" "SELECT public.timescaledb_pre_restore()" > /dev/null
  if [ -z "$role" ] || [ -z "$(whose role | grep -v ' $')" ]; then
    # Of a release whose server was the superuser: all of it is luxswirl's.
    db pg_restore -U luxswirl -d "$new" --exit-on-error < "$from/database.dump"
  else
    # TimescaleDB makes the parts of the role's tables there itself, and a restore makes them again.
    sql "$new" "GRANT USAGE, CREATE ON SCHEMA public, _timescaledb_internal TO \"$role\""
    for section in pre-data data post-data; do
      for who in role luxswirl; do restore "$who" "--section=$section"; done
    done
    sql "$new" "REVOKE CREATE ON SCHEMA _timescaledb_internal FROM \"$role\""
    found=$(sql "$new" "SELECT string_agg(name, ', ') FROM (SELECT oid::regprocedure::text AS name, pronamespace AS place, proowner AS owner FROM pg_proc UNION ALL SELECT oid::regoperator::text, oprnamespace, oprowner FROM pg_operator) AS made WHERE place = '_timescaledb_internal'::regnamespace AND owner = '\"$role\"'::regrole")
    [ -z "$found" ] || die "code in the backup made functions among TimescaleDB's own as it was restored ($found): somebody has been in the server. Restore an older backup"
  fi
  sql "$new" "SELECT public.timescaledb_post_restore()" > /dev/null || die "TimescaleDB could not end the restore, for the reason above. Where that is a function of its own name that is not its own, somebody has been in the server: restore an older backup"
  # A database in use cannot be renamed, and TimescaleDB's own workers use it.
  sql postgres "ALTER DATABASE $new ALLOW_CONNECTIONS false"
  sql postgres "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$new'" > /dev/null
  trap 'echo "backup: stopped while changing databases. Run the same restore again" >&2' EXIT
  sql postgres "DROP DATABASE IF EXISTS luxswirl WITH (FORCE)"
  sql postgres "ALTER DATABASE $new RENAME TO luxswirl"
  sql postgres "ALTER DATABASE luxswirl ALLOW_CONNECTIONS true"
  agent_data -C /data -xpf - < "$from/agent.tar"
  # The files it replaces are kept: they may be newer than the backup, a private key among them.
  kept="nginx/before-restore-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$kept" nginx/conf.d nginx/ssl
  cp -pR nginx/conf.d nginx/ssl "$kept/"
  tar -xpf "$from/nginx.tar" nginx/conf.d
  # The certificate only over one setup made, and for the same name: any other is the operator's,
  # or is for the name .env has now.
  if [ "$(head -n 1 nginx/ssl/self-signed 2>/dev/null)" = "$(cksum < nginx/ssl/fullchain.pem 2>/dev/null)" ] && \
    [ "$(value LUXSWIRL_DOMAIN)" = "$(value LUXSWIRL_DOMAIN "$from/env")" ]; then tar -xpf "$from/nginx.tar" nginx/ssl; fi
  # The database's own health check runs every ten seconds, and the server waits for it.
  id=$(docker compose ps -q timescaledb)
  for _ in $(seq 1 60); do
    [ "$(docker inspect --format '{{.State.Health.Status}}' "$id")" != healthy ] || break
    sleep 1
  done
  # Nothing to do where the backup is of this release's own schema.
  trap 'echo "backup: the database is restored, and LuxSwirl did not start on it. Run ./setup.sh once the cause above is put right" >&2' EXIT
  # In the server's own container, as setup.sh does (migrate).
  message=$(FRONT_SERVER_ADDRESS='' DATABASE__SUPERUSER_URL=$(value DATABASE__URL) DATABASE__APP_URL=$(value DATABASE__APP_URL) docker compose run --rm --no-deps \
    -e DATABASE__SUPERUSER_URL -e DATABASE__APP_URL luxswirl_server alembic -c /app/alembic.ini upgrade head 2>&1) || { printf '%s\n' "$message" | tail -n 20 >&2; exit 1; }
  docker compose up -d --wait luxswirl_server
  [ -z "$(value LUXSWIRL_AUTH_KEY)" ] || docker compose up -d --no-deps "$agent"
  # nginx looks the server's address up once, when it starts.
  # Tried beside the front that runs, so at the next address (setup.sh, spare).
  spare=$((${front_at##*.} + 1)); [ "${front_at%.*}.$spare" != "$(value FRONT_SERVER_ADDRESS)" ] || spare=$((spare + 1))
  spare="${front_at%.*}.$spare"
  # The backup's site may be one nginx refuses. The one that was here is then put back.
  if ! message=$(PROXY_ADDRESS='' FRONT_NGINX_ADDRESS="$spare" docker compose run --rm -T --no-deps "$front" nginx -t 2>&1 < /dev/null); then
    printf "backup: nginx refuses the backup's own files, so the ones from before the restore stay:\n%s\n" "$(printf '%s\n' "$message" | grep emerg || :)" >&2
    # A file the backup alone has goes too: nginx reads every one there.
    find nginx/conf.d -mindepth 1 -delete
    cp -pR "$kept/conf.d" "$kept/ssl" nginx/
  fi
  docker compose up -d --force-recreate --no-deps "$front"
  # "Started" is not listening yet.
  listen=9000; [ "$front" = nginx ] || listen=443
  for try in $(seq 1 30); do
    if docker compose exec -T "$front" nc -z 127.0.0.1 "$listen" > /dev/null 2>&1 < /dev/null; then break; fi
    [ "$try" != 30 ] || { docker compose logs --tail 20 "$front" >&2; exit 1; }
    sleep 1
  done
  trap - EXIT
  echo "Restored $from. nginx's files from before it are in $kept"
  made=$(whose role | sed -nE 's/^[0-9]+; [0-9]+ [0-9]+ (FUNCTION|PROCEDURE|AGGREGATE) (.*) [^ ]+$/\2/p' | tr '\n' ';')
  [ -z "$made" ] || echo "The server's database role made functions in it, and LuxSwirl makes none: ${made%;}. If you did not, somebody has been in the server"
  ! sed 's/#.*//' nginx/conf.d/luxswirl.conf | tr ';{}' '\n\n\n' | grep -E '^[[:space:]]*set_real_ip_from' >/dev/null || echo "Its nginx site trusts a proxy by address (set_real_ip_from). Run ./setup.sh: it says when a proxy on this machine arrives from another one here"
  exit 0
fi

heartbeat=${BACKUP_HEARTBEAT_URL:-$(value BACKUP_HEARTBEAT_URL 2>/dev/null || :)}
# Tells the heartbeat, `/fail` and why for a backup that failed. Whoever has the address can say
# that a backup was made, so curl reads it from its input, not from a command line all can see.
# An address that cannot be told never fails a backup.
tell() {
  [ -n "$heartbeat" ] || return 0
  # /fail goes after the path, before a query. A fragment is never sent.
  local at=${heartbeat%%#*} query=
  case "$at" in *\?*) query="?${at#*\?}"; at=${at%%\?*};; esac
  printf 'url = "%s%s%s"\n' "${at%/}" "$1" "$query" | \
    curl --config - -fsS -o /dev/null -m 20 --retry 2 -X POST --data-raw "$2" || \
    echo "backup: BACKUP_HEARTBEAT_URL was not told" >&2
}
part=
ended() {
  status=$?
  trap - EXIT
  [ -z "$part" ] || rm -rf "$part"
  [ "$status" = 0 ] || tell /fail "The backup failed: $why"
  exit "$status"
}
trap ended EXIT

dir=${1:-./backups}
case "$dir" in -*) die "unknown option $dir (./backup.sh [DIR], or ./backup.sh restore DIR)";; esac
[ -f .env ] || die "there is no .env here: this backs up an install made with ./setup.sh"
case "${KEEP_DAYS:-0}" in *[!0-9]*) die "KEEP_DAYS is a number of days";; esac
mkdir -p "$dir"
to="$dir/luxswirl-$(date +%Y%m%d-%H%M%S)"
# Under another name until it is whole, so a backup that failed is never taken for one.
part="$to.partial"
mkdir "$part"

# As it is: a newer image, which updates the TimescaleDB in it, is not for a backup to start.
docker compose up -d --wait --no-recreate timescaledb 2> /dev/null
sql luxswirl "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'" > "$part/timescaledb-version"
# pg_dump warns of circular foreign keys among TimescaleDB's own tables; its documentation says
# to ignore that. The messages are shown when it fails.
db pg_dump -U luxswirl -d luxswirl -Fc < /dev/null > "$part/database.dump" 2> "$part/messages" || { cat "$part/messages" >&2; die "pg_dump failed"; }
rm "$part/messages"
# Counted, not `grep -q`: that closes the pipe at its first match, and pg_restore then fails.
[ "$(db pg_restore -l < "$part/database.dump" | grep -c 'TABLE DATA public checks ')" -gt 0 ] || die "the dump does not hold LuxSwirl's checks"
cp .env "$part/env"
agent_data -C /data -cf - . < /dev/null > "$part/agent.tar"
mkdir -p nginx/conf.d nginx/ssl
tar -cf "$part/nginx.tar" nginx/conf.d nginx/ssl
sums "$part" > "$part/checksums"
mv "$part" "$to"
part=
if [ "${KEEP_DAYS:-0}" != 0 ]; then
  # With the slash, so a DIR that is a link is followed. Only what this script wrote goes: its
  # name is a time, and it holds the checksums, or is a part left by a run that was killed.
  n='[0-9][0-9][0-9][0-9]'; stamp="luxswirl-$n$n-$n[0-9][0-9]"
  find "$dir/" -maxdepth 1 -type d \( -name "$stamp" -o -name "$stamp.partial" \) -mtime "+$KEEP_DAYS" | while read -r old; do
    case "$old" in *.partial) ;; *) [ -f "$old/checksums" ] || continue;; esac
    rm -rf "$old"
  done
fi
echo "Backed up to $to ($(du -sh "$to" | cut -f1))"
tell "" ""
