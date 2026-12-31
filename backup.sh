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
# none, without a comment after it and the blanks at its end. The same in setup.sh, backup.sh,
# volume.sh and database.sh.
value() {
  [ -f "${2:-.env}" ] || return 0
  sed -n "s/^$1=//p" "${2:-.env}" | tail -n 1 | sed -e 's/\r$//' \
    -e 's/^"\(.*\)"[[:blank:]]*\(#.*\)\{0,1\}$/\1/;t' -e "s/^'\(.*\)'[[:blank:]]*\(#.*\)\{0,1\}\$/\1/;t" \
    -e 's/ #.*$//' -e 's/[[:blank:]]*$//'
}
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
project=${COMPOSE_PROJECT_NAME:-$(value COMPOSE_PROJECT_NAME 2>/dev/null || :)}; project=${project:-luxswirl}
once=(--rm --label "luxswirl.run=$project/$$")
# As the database's superuser, which finds PostgreSQL's own functions alone: the server's role may
# make others in the same database, and one of those would run with every right. With the password,
# which pg_hba.conf may ask for on the socket too.
# shellcheck disable=SC2016  # for the container's shell
db() { docker compose exec -T -e PGOPTIONS="-c search_path=pg_catalog,pg_temp" timescaledb sh -c 'PGPASSWORD=$POSTGRES_PASSWORD exec "$@"' sh "$@"; }
sql() { db psql -X -q -v ON_ERROR_STOP=1 -U luxswirl -d "$1" -tAc "$2" < /dev/null; }
# The agent's directory belongs to the agent's user, so a container reads and writes it: the
# database's image, which is here whenever the database runs, whatever release is being installed.
agent_data() {
  local data; data="data/$(value DATA_DIR)"; data="${data%/}/agent"
  mkdir -p "$data"
  docker run "${once[@]}" -i --network none --user 0 --entrypoint tar -v "$PWD/$data:/data" \
    "$(docker inspect --format '{{.Image}}' "$(docker compose ps -q timescaledb)")" "$@"
}
files="database.dump timescaledb-version env agent.tar nginx.tar"
sums() { ( cd "$1" && for f in $files; do cksum "$f"; done ); }

# Whether the server is on compose.yml's own database, the one this reads and writes: .env or a
# compose.override.yml can give it another, and a backup of this one would then be of nothing.
own_database() {
  case "$(TAG=${TAG:-$(value TAG)} docker compose config luxswirl_server 2>/dev/null | sed -n 's/^ *DATABASE__URL: *//p')" in
    ''|*@timescaledb[:/]*) ;;
    *) die "the server's database is one of your own (DATABASE__URL), and this backs up and restores compose.yml's alone. Use that server's own backups (docs/deployment/server.md, \"A database on another machine\"). Nothing was changed";;
  esac
}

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
  own_database
  front_at=$(value FRONT_NGINX_ADDRESS)
  [ -n "$front_at" ] || ! grep -q 'FRONT_NGINX_ADDRESS:?' compose.yml || die "run ./setup.sh first: .env has no FRONT_NGINX_ADDRESS. Then run this again"
  version=$(value TAG "$from/env")
  tag=${TAG:-$(value TAG)}
  # An older release's is brought up to this one below, by its migrations, as an upgrade is. No
  # release can read a newer one's.
  [ "$tag" = "$version" ] || { grep -Eqx '[0-9.]+ [0-9.]+' <<< "$version $tag" && [ "$(printf '%s\n' "$version" "$tag" | sort -V | tail -n 1)" = "$tag" ]; } || \
    die "this backup is of LuxSwirl $version and this is $tag. Go to that release first: git checkout v$version, and set TAG=$version in .env"

  ./database.sh start || die "the database did not start. Nothing was changed"
  runs=$(sql postgres "SHOW server_version_num"); runs=${runs%????}
  # Its own word on what it was made from. A dump of a newer PostgreSQL cannot even be listed.
  listed=$(db pg_restore -l < "$from/database.dump" 2>&1) || die "PostgreSQL $runs, which runs here, cannot read this backup's database (${listed##*error: }). If it was made on a newer PostgreSQL, install the release it is of, $version. If not, it is damaged. Nothing was changed"
  made=$(sed -n 's/^; *Dumped from database version: \([0-9]*\).*/\1/p' <<< "$listed")
  [ "${made:-0}" -le "${runs:-0}" ] || die "this backup was made on PostgreSQL $made, and $runs runs here, which cannot take it. Install the release it is of, $version. Nothing was changed"
  # TimescaleDB restores into the version the dump was made with, which the image has to hold.
  timescale=$(cat "$from/timescaledb-version")
  [ -n "$(sql postgres "SELECT 1 FROM pg_available_extension_versions WHERE name = 'timescaledb' AND version = '$timescale'")" ] || die "this backup was made with TimescaleDB $timescale, which PostgreSQL $runs here does not have. Restore it on the release it is of, $version, and bring TimescaleDB to a newer version there (docker compose exec timescaledb psql -X -U luxswirl -d luxswirl -c 'ALTER EXTENSION timescaledb UPDATE'). Then upgrade. Nothing was changed"
  case ",$(value COMPOSE_PROFILES)," in *,proxy,*) front=nginx_proxy;; *) front=nginx;; esac
  # The agent this install runs: the bundled one, or the one on this machine's network.
  agent=luxswirl_agent; [ "$(value BUNDLED_AGENT)" != 0 ] || agent=luxswirl_agent_standalone
  # Beside the live database, which is dropped only once the backup is in whole. Until then a
  # failure starts the server and its agent again on the data they had.
  lent=()
  give_back() { local owner; for owner in ${lent[@]+"${lent[@]}"}; do sql postgres "ALTER ROLE $(named "$owner") NOLOGIN"; done; lent=(); }
  undo() {
    give_back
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
  # the superuser, it would run a program on this machine. Whose a thing is decides that alone: a
  # role can rename its own things, and put others in their place.
  role_in() { value "$1" "$2" | sed -nE 's#^[^:]*://([A-Za-z0-9_-]+):.*#\1#p' | grep -vx luxswirl || :; }
  # The one that DATABASE__APP_URL names, and whom the server signs in as: the operator's own, where
  # there is no such line.
  was=$(role_in DATABASE__APP_URL "$from/env")
  role=$(role_in DATABASE__APP_URL .env); role=${role:-$was}
  server=${role:-$(role_in DATABASE__URL .env)}
  # With --create, which lists what was set on the database itself too: that is put back below.
  list=$(db pg_restore -l --create < "$from/database.dump" | grep -v '^;') || die "the backup's database cannot be read. Nothing was changed"
  # A new machine may not have the role yet. Its password and rights come with the migrations below;
  # until then it signs in from inside the database's container alone.
  [ -z "$role" ] || {
    [ -n "$(sql postgres "SELECT 1 FROM pg_roles WHERE rolname = '$role'")" ] || sql postgres "CREATE ROLE \"$role\" LOGIN"
    [ "$(sql postgres "SELECT rolsuper FROM pg_roles WHERE rolname = '$role'")" = f ] || die "DATABASE__APP_URL names $role, which is a superuser. Name a role of LuxSwirl's own (luxswirl_app), then run this again"
  }
  # The list again, each line with who restores it before it, and a tab: `as` and a role's name,
  # luxswirl's for every superuser's; `first`, luxswirl before anybody else, for schemas and
  # extensions, in which no role has code; `missing` and the name of one that is not here. A line
  # ends with whose it is. A name can hold a space: of two that fit, the one that is no superuser's,
  # and then the longer.
  list=$(printf '%s\n' "$list" | server=$server role=$role servers="luxswirl_app $was" \
    roles=$(sql postgres "SELECT CASE WHEN rolsuper THEN 'superuser' WHEN rolname ~ '^pg_' THEN 'postgres' ELSE 'as' END || ' ' || rolname FROM pg_roles") awk '
    BEGIN {
      n = split(ENVIRON["roles"], line, "\n")
      for (i = 1; i <= n; i++) { at = index(line[i], " "); is[substr(line[i], at + 1)] = substr(line[i], 1, at - 1) }
      # Whatever the role of the server was called where the backup was made, here it is this one.
      n = split(ENVIRON["servers"], line, " ")
      if (ENVIRON["role"] != "") for (i = 1; i <= n; i++) is[line[i]] = "server"
    }
    {
      what = $0; sub(/^[0-9]+; [0-9]+ [0-9]+ /, "", what)
      owner = ""; kind = ""
      for (name in is) {
        at = length($0) - length(name)
        if (at < 1 || substr($0, at) != " " name) continue
        if (kind == "" || (kind == "superuser" && is[name] != kind) || ((kind == "superuser") == (is[name] == "superuser") && length(name) > length(owner))) { owner = name; kind = is[name] }
      }
      # Of the database itself, which is made here, for luxswirl, whoever had the old one.
      if (what ~ /^(DATABASE|DATABASE PROPERTIES|(ACL|COMMENT|SECURITY LABEL) - DATABASE) /) who = "database"
      else if (what ~ /^EXTENSION / || what ~ /^(SCHEMA - public|(ACL|COMMENT) - SCHEMA public) pg_database_owner$/) who = "first"
      # Nobody is said to own a comment on an extension, nor a cast, which a role can make.
      else if (what ~ / $/) who = what ~ /^COMMENT / ? "as luxswirl" : "server"
      else if (kind == "") { who = $0; sub(/.* /, "missing ", who) }
      else if (what ~ /^(SCHEMA - |ACL - SCHEMA )/) who = "first"
      else if (kind == "superuser") who = "as luxswirl"
      else who = kind == "as" ? "as " owner : "server"
      whose[NR] = who; entry[NR] = $0
      if (any == "" && kind == "as" && who == "as " owner) any = who
    }
    END {
      main = ENVIRON["role"] != "" ? "as " ENVIRON["role"] : is[ENVIRON["server"]] == "as" ? "as " ENVIRON["server"] : any != "" ? any : "as luxswirl"
      for (i = 1; i <= NR; i++) print (whose[i] == "server" ? main : whose[i]) "\t" entry[i]
    }')
  missing=$(printf '%s\n' "$list" | awk -F '\t' 'sub(/^missing /, "", $1) && !told++ { print $1 }')
  [ -z "$missing" ] || die "some of the backup's tables belong to the role $missing, and this database has none of that name. Make it first (docker compose exec timescaledb psql -U luxswirl -c 'CREATE ROLE ...'), then run this again"
  entries() { printf '%s\n' "$list" | awk -F '\t' -v want="$1" '$1 == want { sub(/^[^\t]*\t/, ""); print }'; }
  # Those who are no superuser, and the order that all have their turn in: others have views of the
  # server's tables, and use what a superuser made.
  owners=()
  while IFS= read -r owner; do [ -z "$owner" ] || owners+=("$owner"); done < <(printf '%s\n' "$list" | awk -F '\t' '$1 ~ /^as / && $1 != "as luxswirl" && !seen[$1]++ { print substr($1, 4) }')
  turns=(luxswirl)
  for owner in ${owners[@]+"${owners[@]}"}; do
    if [ "$owner" = "$server" ]; then turns=("$owner" "${turns[@]}"); else turns+=("$owner"); fi
  done
  # A role's name in a statement.
  named() { printf '"%s"' "${1//\"/\"\"}"; }
  # Restores the entries it reads, signed in as that role, whose they then are. Only the superuser
  # can give things away.
  restore() {
    [ "$1" = luxswirl ] || set -- "$@" --no-owner
    db sh -c 'cat > /tmp/luxswirl-restore.list'
    docker compose exec -T timescaledb pg_restore -U "$1" -d "$new" --exit-on-error -L /tmp/luxswirl-restore.list "${@:2}" < "$from/database.dump"
  }
  sql postgres "DROP DATABASE IF EXISTS $new WITH (FORCE)"
  sql postgres "CREATE DATABASE $new OWNER luxswirl"
  sql "$new" "DROP EXTENSION IF EXISTS timescaledb"
  # TimescaleDB restores into the version the dump was made with.
  sql "$new" "CREATE EXTENSION timescaledb SCHEMA public VERSION '$timescale'"
  # A right on a function of pg_stat_statements names it as its version has it, and PostgreSQL 17
  # changed one: where the backup is from before that, it is made in the version PostgreSQL 16 has.
  counted=; [ "${made:-99}" -ge 17 ] || [ "$runs" -lt 17 ] || ! grep -F ' EXTENSION - pg_stat_statements ' <<< "$list" > /dev/null || counted=1
  [ -z "$counted" ] || sql "$new" "CREATE EXTENSION pg_stat_statements SCHEMA public VERSION '1.10'"
  sql "$new" "SELECT public.timescaledb_pre_restore()" > /dev/null
  if [ "${#owners[@]}" = 0 ]; then
    # Of a release whose server was the superuser, or with an operator's own who is one: all of it is.
    db pg_restore -U luxswirl -d "$new" --exit-on-error < "$from/database.dump"
  else
    entries first | restore luxswirl
    for owner in "${owners[@]}"; do
      # TimescaleDB makes the parts of the role's tables there itself, and a restore makes them again.
      sql "$new" "GRANT USAGE, CREATE ON SCHEMA public, _timescaledb_internal TO $(named "$owner")"
      # One that owns things and signs in nowhere does so here, until this is done.
      if [ "$(sql "$new" "SELECT rolcanlogin FROM pg_roles WHERE rolname = '${owner//\'/\'\'}'")" = f ]; then
        lent+=("$owner")
        sql "$new" "ALTER ROLE $(named "$owner") LOGIN"
      fi
    done
    for section in pre-data data post-data; do
      for owner in "${turns[@]}"; do entries "as $owner" | restore "$owner" "--section=$section"; done
    done
    give_back
    for owner in "${owners[@]}"; do
      sql "$new" "REVOKE CREATE ON SCHEMA _timescaledb_internal FROM $(named "$owner")"
      [ "$owner" = "$server" ] || sql "$new" "REVOKE CREATE ON SCHEMA public FROM $(named "$owner")"
    done
    # What each had there, once more.
    entries first | { grep ' ACL - SCHEMA ' || :; } | restore luxswirl
    found=$(sql "$new" "SELECT string_agg(name, ', ') FROM (SELECT oid::regprocedure::text AS name, pronamespace AS place, proowner AS owner FROM pg_proc UNION ALL SELECT oid::regoperator::text, oprnamespace, oprowner FROM pg_operator) AS made WHERE place = '_timescaledb_internal'::regnamespace AND NOT (SELECT rolsuper FROM pg_roles WHERE oid = owner)")
    [ -z "$found" ] || die "code in the backup made functions among TimescaleDB's own as it was restored ($found): somebody has been in the server. Restore an older backup"
  fi
  sql "$new" "SELECT public.timescaledb_post_restore()" > /dev/null || die "TimescaleDB could not end the restore, for the reason above. Where that is a function of its own name that is not its own, somebody has been in the server: restore an older backup"
  if [ -n "$counted" ]; then
    rights=$(sql "$new" "SELECT string_agg(CASE grantee WHEN 0 THEN 'PUBLIC' ELSE grantee::regrole::text END, ', ') FROM pg_proc, aclexplode(proacl) WHERE oid = 'public.pg_stat_statements_reset(oid, oid, bigint)'::regprocedure AND grantee <> proowner")
    # Something made of it, or of the name of what the newer version makes, keeps it as it is, and
    # that runs here as well.
    message=$(sql "$new" "ALTER EXTENSION pg_stat_statements UPDATE" 2>&1) || case "$message" in
      *"other objects depend on it"*|*"already exists"*) echo "backup: pg_stat_statements stays at version 1.10, since something of your own is made of it, or has the name of what the newer one makes: $(sed -n 's/.*ERROR: *//p' <<< "$message" | head -n 1)" >&2;;
      *) printf '%s\n' "$message" >&2; exit 1;;
    esac
    # By the form it has here: the server's role may have made others of its name.
    [ -z "$rights" ] || sql "$new" "GRANT EXECUTE ON FUNCTION $(sql "$new" "SELECT p.oid::regprocedure FROM pg_proc p JOIN pg_depend ON classid = 'pg_proc'::regclass AND objid = p.oid AND deptype = 'e' JOIN pg_extension e ON refclassid = 'pg_extension'::regclass AND e.oid = refobjid WHERE extname = 'pg_stat_statements' AND proname = 'pg_stat_statements_reset'") TO $rights"
  fi
  # A database in use cannot be renamed, and TimescaleDB's own workers use it.
  sql postgres "ALTER DATABASE $new ALLOW_CONNECTIONS false"
  sql postgres "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = '$new'" > /dev/null
  trap 'tidy; echo "backup: stopped while changing databases. Run the same restore again" >&2' EXIT
  sql postgres "DROP DATABASE IF EXISTS luxswirl WITH (FORCE)"
  sql postgres "ALTER DATABASE $new RENAME TO luxswirl"
  sql postgres "ALTER DATABASE luxswirl ALLOW_CONNECTIONS true"
  # What was set on the database itself, and who may use it, which goes with the one that is dropped.
  # One for a role that is not here is said, and is no reason to stop now. pg_restore writes the
  # line that makes the database whatever the list says, and it is there.
  if own=$(entries database | grep -E '^[0-9]+; [0-9]+ [0-9]+ (DATABASE PROPERTIES|ACL - DATABASE) '); then
    db sh -c 'cat > /tmp/luxswirl-own.list' <<< "$own"
    db pg_restore --create --no-owner -L /tmp/luxswirl-own.list -f - < "$from/database.dump" | sed '/^CREATE DATABASE /d' | db psql -X -q -U luxswirl -d postgres > /dev/null
  fi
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
  trap 'tidy; echo "backup: the database is restored, and LuxSwirl did not start on it. Run ./setup.sh once the cause above is put right" >&2' EXIT
  # In the server's own container, as setup.sh does (migrate).
  status=0
  message=$(FRONT_SERVER_ADDRESS='' DATABASE__SUPERUSER_URL=$(value DATABASE__URL) DATABASE__APP_URL=$(value DATABASE__APP_URL) docker compose run "${once[@]}" --no-deps \
    -e DATABASE__SUPERUSER_URL -e DATABASE__APP_URL luxswirl_server alembic -c /app/alembic.ini upgrade head 2>&1) || status=$?
  # Of a database that a newer release migrated (alembic/env.py), as one is that was backed up after
  # going back to this release: there is no migration to run, and the server starts on it.
  if [ "$status" = 6 ]; then
    echo "backup: a newer release migrated this database, so no migration was run. LuxSwirl $tag starts on it as it is" >&2
    trap 'tidy; echo "backup: the database is restored, and LuxSwirl $tag did not start on it, which a newer release migrated. Upgrade to that release: git checkout main && git pull && ./setup.sh" >&2' EXIT
  elif [ "$status" != 0 ]; then
    printf '%s\n' "$message" | tail -n 20 >&2; exit 1
  fi
  # TimescaleDB's own scheduler was ended with the rest above, to rename the database, and starts
  # by itself only with PostgreSQL: until then nothing old is deleted, and no figures are brought
  # up to date.
  sql luxswirl "SELECT _timescaledb_functions.start_background_workers()" > /dev/null
  docker compose up -d --wait luxswirl_server
  [ -z "$(value LUXSWIRL_AUTH_KEY)" ] || docker compose up -d --no-deps "$agent"
  # nginx looks the server's address up once, when it starts.
  # Tried beside the front that runs, so at the next address (setup.sh, spare).
  spare=$((${front_at##*.} + 1)); [ "${front_at%.*}.$spare" != "$(value FRONT_SERVER_ADDRESS)" ] || spare=$((spare + 1))
  spare="${front_at%.*}.$spare"
  # The backup's site may be one nginx refuses. The one that was here is then put back.
  if ! message=$(PROXY_ADDRESS='' FRONT_NGINX_ADDRESS="$spare" docker compose run "${once[@]}" -T --no-deps "$front" nginx -t 2>&1 < /dev/null); then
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
  made=$(entries "as $server" | sed -nE 's/^[0-9]+; [0-9]+ [0-9]+ (FUNCTION|PROCEDURE|AGGREGATE) (.*) [^ ]+$/\2/p' | tr '\n' ';')
  [ -z "$made" ] || echo "The server's database role made functions in it, and LuxSwirl makes none: ${made%;}. If you did not, somebody has been in the server"
  [ "$tag" = "$version" ] || echo "It is of LuxSwirl $version, and its database is brought up to $tag. Run ./setup.sh, which does the same for nginx's site"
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
  case "$status" in 129|130|143) why="it was stopped";; esac
  tidy "$status"
  [ -z "$part" ] || rm -rf "$part"
  [ "$status" = 0 ] || tell /fail "The backup failed: $why"
  exit "$status"
}
trap ended EXIT

dir=${1:-./backups}
case "$dir" in -*) die "unknown option $dir (./backup.sh [DIR], or ./backup.sh restore DIR)";; esac
[ -f .env ] || die "there is no .env here: this backs up an install made with ./setup.sh"
case "${KEEP_DAYS:-0}" in *[!0-9]*) die "KEEP_DAYS is a number of days";; esac
own_database
mkdir -p "$dir"
to="$dir/luxswirl-$(date +%Y%m%d-%H%M%S)"
# Under another name until it is whole, so a backup that failed is never taken for one.
part="$to.partial"
mkdir "$part"

./database.sh start || die "the database did not start"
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
# It is made, whatever ends the run now.
trap tidy EXIT
tell "" ""
