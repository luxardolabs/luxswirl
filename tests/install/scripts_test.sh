#!/usr/bin/env bash
# What setup.sh, backup.sh and volume.sh say and refuse, where a whole install is not needed to
# show it.
#
#   scripts_test.sh <a clone>
#
# Docker is a stand-in that answers as a running install does, so nothing is started. install_test.sh
# runs it with its `settings` part.
set -euo pipefail

clone=$(cd "${1:?give a clone of the repository}" && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/luxswirl-scripts.XXXXXX")
trap 'rm -rf "$work"' EXIT
fail() { echo "FAIL  $*"; cat "$work/log" 2>/dev/null || :; exit 1; }

mkdir -p "$work/bin" "$work/install/data" "$work/install/nginx/conf.d" "$work/install/nginx/ssl"
cp "$clone/setup.sh" "$clone/backup.sh" "$clone/volume.sh" "$clone/database.sh" "$clone/compose.yml" "$clone/VERSION" "$work/install/"
cat > "$work/bin/docker" <<'STUB'
#!/usr/bin/env bash
if [ -n "${HANGS_AT:-}" ]; then
  case "$* ${COMPOSE_FILE:-}" in
    *"ps -a --filter label=luxswirl.run "*) echo looked >> "$LOOKS";;
    *"$HANGS_AT"*) touch "$LOOKS.hangs"; exec /bin/sleep "${HANGS_FOR:-30}";;
  esac
fi
case "$*" in
  "compose version --short") echo 2.40.0;;
  *"FROM pg_roles") echo "superuser luxswirl";;
  *"pg_restore -l"*)
    [ -z "${UNREADABLE:-}" ] || { echo "pg_restore: error: unsupported version (1.17) in file header" >&2; exit 1; }
    printf '; %s\n1; TABLE DATA public checks luxswirl\n' "   Dumped from database version: ${MADE_ON:-18}.7";;
  # A database in a container that is up, and does not answer.
  *State.Running*) echo true;;
  *"df -Pk"*) [ -z "${SERVER_SAYS:-}" ] || echo "disk 1 1 999999999 1% /";;
  "exec "*luxswirl-volume-*) echo "$SERVER_SAYS" >&2; exit 2;;
  *server_version_num*) echo 180007;;
  *'range .Mounts'*) echo "volume /var/lib/postgresql";;
  *pg_available_extension_versions*) [ -n "${NO_TIMESCALE:-}" ] || echo 1;;
  *pg_restore*) echo "the dump is no good" >&2; exit 1;;
  "compose start luxswirl_server") [ -z "${START_FAILS:-}" ] || exit 1;;
  *pg_dump*) echo dump;;
  *extversion*) echo 2.17.2;;
  run*) cat /dev/null;;
  *) echo id;;
esac
STUB
chmod +x "$work/bin/docker"
cd "$work/install"
# The release comes from .env alone here, as on an install.
unset TAG
runs() { PATH="$work/bin:$PATH" "$@" > "$work/log" 2>&1; }

echo "== a restore that failed says whether LuxSwirl runs again"
printf 'TAG=1\nFRONT_NGINX_ADDRESS=192.0.2.10\n' > .env
runs ./backup.sh "$work/out" || fail "a backup failed"
if runs ./backup.sh restore "$work"/out/luxswirl-*; then fail "a dump that cannot be read was restored"; fi
grep -q 'the database is as it was' "$work/log" || fail "a restore that failed did not say what it left"
! grep -q 'did not start again' "$work/log" || fail "a server that started is said to be down"
if START_FAILS=1 runs ./backup.sh restore "$work"/out/luxswirl-*; then fail "a dump that cannot be read was restored"; fi
grep -q 'did not start again' "$work/log" || fail "a restore left the server down and did not say so"

echo "== a restore says what it cannot take, and stops nothing for it"
took=$(echo "$work"/out/luxswirl-*)
cannot() {
  local says=$1; shift
  if runs env "$@" ./backup.sh restore "$took"; then fail "a restore went on ($*)"; fi
  grep -q "$says" "$work/log" || fail "a restore did not say why it stopped ($*)"
  grep -q 'Nothing was changed' "$work/log" || fail "a restore was stopped only once it had begun ($*)"
}
cannot 'made on PostgreSQL 19, and 18 runs here' MADE_ON=19
cannot 'PostgreSQL 18, which runs here, cannot read' UNREADABLE=1
cannot 'TimescaleDB 2.17.2, which PostgreSQL 18 here does not have' NO_TIMESCALE=1
# An older release's goes on, as far as the stand-in's bad dump, and a newer one's does not.
of() { sed -i "s/^TAG=.*/TAG=$1/" .env; if runs ./backup.sh restore "$took"; then fail "a dump that cannot be read was restored"; fi; }
sed -i 's/^TAG=.*/TAG=2027.01.1/' "$took/env"
( cd "$took" && for f in database.dump timescaledb-version env agent.tar nginx.tar; do cksum "$f"; done > checksums )
of 2027.01.10; grep -q 'the database is as it was' "$work/log" || fail "an older release's backup was refused"
of 2026.12.7; grep -q 'this backup is of LuxSwirl 2027.01.1 and this is 2026.12.7' "$work/log" || fail "a newer release's backup was taken"
of sha-1; grep -q 'this backup is of LuxSwirl' "$work/log" || fail "a backup of another build was taken"

echo "== database.sh takes its lock on a network drive, and says when it cannot"
# As NFS answers: no lock on a file that is open for reading alone.
cat > "$work/bin/flock" <<'STUB'
#!/usr/bin/env bash
[ -z "${NO_LOCKS:-}" ] || { echo "flock: 9: No locks available" >&2; exit 71; }
case "$(sed -n 's/^flags:[[:blank:]]*//p' "/proc/$$/fdinfo/9")" in *[12]) exit "${HELD:-0}";; esac
echo "flock: 9: Bad file descriptor" >&2; exit 65
STUB
chmod +x "$work/bin/flock"
printf 'TAG=1\nFRONT_NGINX_ADDRESS=192.0.2.10\n' > .env
runs ./database.sh check || :
! grep -Eq 'another run of this script|cannot be taken' "$work/log" || fail "database.sh takes no lock on a network drive"
if HELD=1 runs ./database.sh check; then fail "database.sh went on without its lock"; fi
grep -q 'another run of this script' "$work/log" || fail "database.sh did not say that another run has the lock"
if NO_LOCKS=1 runs ./database.sh check; then fail "database.sh went on where no lock can be had"; fi
grep -q 'cannot be taken here.*No locks available' "$work/log" || fail "database.sh did not say why it has no lock"
rm "$work/bin/flock"

echo "== volume.sh reads .env as compose does, comments and all"
copy="$work/copy"
mkdir "$copy"
printf 'TAG=1\n' > "$copy/env"
touch "$copy/db_data.tar" "$copy/files.tar" "$copy/volume.sh"
( cd "$copy" && for f in db_data.tar files.tar env volume.sh; do cksum "$f"; done > checksums )
mkdir disk; ln -s ../disk data/mine
while IFS= read -r after; do
  printf 'TAG=1%s\nDATA_DIR=mine%s\nFRONT_NGINX_ADDRESS=192.0.2.10\n' "$after" "$after" > .env
  if runs ./volume.sh restore "$copy"; then fail "a stand-in for Docker had room"; fi
  grep -q 'not enough room' "$work/log" || fail "a copy of this very release was refused (TAG=1$after)"
  if runs ./volume.sh copy "$work/new"; then fail "a copy was made without the agent's directory, a link (DATA_DIR=mine$after)"; fi
  grep -q 'data/mine is a link' "$work/log" || fail "the agent's directory, a link, was not found (DATA_DIR=mine$after)"
done <<'LINES'

 # ours
LINES
echo "== volume.sh try has an end where the copy's database does not answer, with the server's own words"
printf '#!/bin/sh\n' > "$work/bin/sleep"; chmod +x "$work/bin/sleep"
for says in 'fe_sendauth: no password supplied' 'FATAL:  the database system is starting up'; do
  if SERVER_SAYS=$says runs timeout 120 ./volume.sh try "$copy"; then fail "a database that does not answer was read"; fi
  grep -qF "$says" "$work/log" || fail "volume.sh try did not say what the server said ($says)"
done

echo "== volume.sh says how to go back to the release a copy is of, as it can be typed"
printf 'TAG=2\nFRONT_NGINX_ADDRESS=192.0.2.10\n' > .env
if runs ./volume.sh restore "$copy"; then fail "a copy of another release was put back"; fi
for step in 'git checkout v1' "sed -i 's/^TAG=.*/TAG=1/' .env" 'docker compose rm -sf timescaledb' "$copy/volume.sh restore $copy"; do
  grep -qxF "  $step" "$work/log" || fail "volume.sh left out the step: $step"
done
rm "$work/bin/sleep"

echo "== a run of database.sh that failed keeps no other out while it looks once more for what Docker made late"
command -v flock >/dev/null || fail "this machine has no flock, so this shows nothing"
for again in 1 2; do
  if runs ./database.sh remove-old; then fail "a stand-in for Docker had an old database"; fi
  ! grep -q 'by another run of this script' "$work/log" || fail "database.sh keeps its lock after it has failed ($again)"
done

echo "== whatever signal ends a script, it ends as one that failed, and looks twice more for what Docker made late"
printf '#!/bin/sh\ncase "$1" in 30|120) exit 0;; esac\nexec /bin/sleep "$@"\n' > "$work/bin/sleep"; chmod +x "$work/bin/sleep"
# With an override, over which setup.sh lays a file of its own for a moment.
printf 'services: {}\n' > compose.override.yml
while read -r signal exits hangs script args; do
  printf 'TAG=1\nPOSTGRES_PASSWORD=x\nSECURITY__FIELD_ENCRYPTION_KEY=x\nFRONT_NGINX_ADDRESS=192.0.2.10\n' > .env
  rm -f "$work/looks" "$work/looks.hangs"; status=0
  # What the script alone hears ends it once the step that runs has ended.
  # shellcheck disable=SC2086  # its arguments
  HANGS_AT=${hangs//+/ } HANGS_FOR=$(case "$signal" in *-ALONE) echo 3;; *) echo 30;; esac) LOOKS="$work/looks" runs python3 "$clone/tests/install/signalled.py" "$signal" "$work/looks.hangs" "./$script" $args || status=$?
  [ "$status" = "$exits" ] || fail "$script $args, ended by SIG$signal, exits $status, not $exits"
  for _ in $(seq 1 50); do [ "$(wc -l < "$work/looks")" -lt 3 ] || break; /bin/sleep 0.1; done
  [ "$(wc -l < "$work/looks")" = 3 ] || fail "$script $args, ended by SIG$signal, looked $(wc -l < "$work/looks") times for what Docker made, not three times"
  [ -z "$(find . -maxdepth 1 -name '.env.*')" ] || fail "$script $args, ended by SIG$signal, left $(find . -maxdepth 1 -name '.env.*')"
done <<'STOPS'
HUP 129 compose+pull setup.sh
INT 130 compose+pull setup.sh
TERM 143 compose+pull setup.sh
INT 130 .env.trial setup.sh
HUP 129 pg_dump backup.sh out
INT 130 pg_dump backup.sh out
TERM 143 pg_dump backup.sh out
TERM-ALONE 143 pg_dump backup.sh out
HUP-ALONE 129 compose+pull setup.sh
HUP 129 compose+run+-d database.sh check
INT 130 compose+run+-d database.sh check
TERM 143 compose+run+-d database.sh check
STOPS
rm "$work/bin/sleep" compose.override.yml

echo "== the scripts read .env the same way, as compose does, and tidy up the same way"
reads() { sed -n '/^value() {$/,/^}$/p' "$clone/$1"; }
[ -n "$(reads setup.sh)" ] || fail "setup.sh has no value()"
for script in backup.sh volume.sh database.sh; do [ "$(reads setup.sh)" = "$(reads "$script")" ] || fail "$script reads .env in another way than setup.sh"; done
tidies() { sed -n '/^# A container that a script starts for a moment/,/^tidy() {$/p;/^tidy() {$/,/^}$/p' "$clone/$1"; }
masks() { sed -n '/^masked() {$/,/^}$/p' "$clone/$1"; }
[ -n "$(masks setup.sh)" ] && [ "$(masks setup.sh)" = "$(masks database.sh)" ] || fail "setup.sh and database.sh hide a login in another way"
[ "$(tidies setup.sh | grep -c '^}$')" = 2 ] || fail "setup.sh has no remove_once() and tidy()"
for script in backup.sh database.sh; do [ "$(tidies setup.sh)" = "$(tidies "$script")" ] || fail "$script removes what it started for a moment in another way than setup.sh"; done
printf 'services:\n  a:\n    image: a\n    environment:\n' > "$work/one.yml"
: > "$work/lines"
while IFS= read -r line; do
  n=$((${n:-0} + 1))
  printf 'V%s=%s\n' "$n" "$line" >> "$work/lines"
  printf '      V%s: "|${V%s}|"\n' "$n" "$n" >> "$work/one.yml"
done <<'LINES'
plain
plain # a comment
plain	# a comment after a tab
with#a-sign
"quoted # not a comment" # a comment
'single # not a comment'
trailing  
# only a comment
LINES
as_compose=$(docker compose -p luxswirl-scripts-test --env-file "$work/lines" -f "$work/one.yml" config --format json) || fail "compose cannot read the lines"
for i in $(seq 1 "$n"); do
  ours=$(bash -c "$(reads setup.sh)"'; value "$1" "$2"' - "V$i" "$work/lines")
  ours=${ours//$'\t'/\\t}
  [[ "$as_compose" == *"\"V$i\": \"|$ours|\""* ]] || fail "line $i of .env is read as '$ours', and compose reads another value"
done

echo "== the database and the server look for what stands in TimescaleDB's way in the same words"
# From the names in the update's script on: before that, the server is told the versions.
python3 - "$clone" <<'PY' || fail "compose.yml and TimescaleUpdateCRUD.in_the_way differ"
import re
import sys
from pathlib import Path

clone = Path(sys.argv[1])
asked = []
for path in ("compose.yml", "apps/backend/app/crud/timescale_update_crud.py"):
    text = (clone / path).read_text()
    query = text[text.index("makes AS (") : text.index("AND objid = p.oid)")]
    query = re.sub(r"--.*", "", query).replace("$$", "$")
    asked.append(re.sub(r"\s+|'\s+'", "", query))
if asked[0] != asked[1]:
    sys.exit("\n".join(asked))
PY

echo "== setup.sh says what a failed migration left, and that it waits for another run"
# Its own functions, and the exit status and the lines of the runs they read.
part() { sed -n "/^$1() {\$/,/^}\$/p" "$clone/setup.sh"; }
functions="moves() { [ -n \"\${MOVED:-}\" ]; }; say() { printf '%s\n' \"\$*\"; }; $(part tell_of_a_wait); $(part left_by); $(part needs_a_start)"
env_py="$clone/apps/backend/alembic/env.py"
did_none=$(sed -n 's/^_EXIT_NO_MIGRATION_DONE = //p' "$env_py")
[ -n "$did_none" ] || fail "alembic/env.py names no exit status for a run that did no migration"
left=$(bash -c "$functions; left_by $did_none")
[[ "$left" == *"This run did no migration"* && "$left" != *"steps that were done"* ]] || fail "setup.sh says of a run that did nothing: $left"
ahead=$(sed -n 's/^_EXIT_AHEAD = //p' "$env_py")
[ -n "$ahead" ] || fail "alembic/env.py names no exit status for a database that a newer release migrated"
grep -qx "  if \[ \"\$status\" = $ahead \]; then" "$clone/backup.sh" || fail "backup.sh knows a database that a newer release migrated by another status than $ahead"
left=$(bash -c "$functions; left_by $ahead")
[[ "$left" == *"This run did no migration"* && "$left" == *"newer release"* ]] || fail "setup.sh says of a database that a newer release migrated: $left"
did_some=$(sed -n 's/^_EXIT_CUT_OFF = //p' "$env_py")
[ -n "$did_some" ] || fail "alembic/env.py names no exit status for a run that ended part of the way"
left=$(bash -c "$functions; left_by $did_some")
[[ "$left" == *"steps that were done stay"* && "$left" != *"did no migration"* ]] || fail "setup.sh says of a run that ended part of the way: $left"
not_known=$(sed -n 's/^_EXIT_NOT_KNOWN = //p' "$env_py")
[ -n "$not_known" ] || fail "alembic/env.py names no exit status for a run that cannot know what it left"
# Of a setting refused before env.py is read, of a run whose database went away at a commit, of a
# container that did not start, of one that was killed.
for status in 1 "$not_known" 125 137; do
  left=$(bash -c "$functions; left_by $status")
  [[ "$left" == *"it cannot be told from here"* && "$left" == *"docker compose ps"* && "$left" != *"steps that were done stay"* && "$left" != *"did no migration"* ]] || fail "setup.sh says of a run that never said what it did ($status): $left"
done
# What was moved goes back, so nothing of the run stays, however far it came.
for status in "$did_none" "$did_some" "$not_known" 137; do
  left=$(MOVED=1 bash -c "$functions; left_by $status")
  [[ "$left" == *"goes back to the PostgreSQL it was on"* && "$left" != *"steps that were done"* && "$left" != *"cannot be told"* ]] || fail "setup.sh says of a database that it moved, and that goes back ($status): $left"
done
converts=$(sed -n 's/^ *f"\(Converting {of.name} for TimescaleDB, .*\) "$/\1/p' "$clone/apps/backend/app/services/core/hypertable_core_service.py")
[ -n "$converts" ] || fail "a run of the migrations no longer says which table it converts, or in another form"
printf '  %s\n' "${converts/\{of.name\}/check_results}" | bash -c "$functions; tell_of_a_wait" 3> "$work/shown" > /dev/null
grep -q "^Converting the table check_results for TimescaleDB, .*the agents keep theirs" "$work/shown" || fail "setup.sh does not show that a table is converted: $(cat "$work/shown")"
starts=$(sed -n '/^_START = (/,/^)/s/^ *"\(.*\)"$/\1/p' "$env_py" | tr -d '\n')
[ -n "$starts" ] || fail "alembic/env.py no longer says that the server is to be restarted, or in another form"
bash -c "$functions; needs_a_start '$starts'" || fail "setup.sh does not start the server again after a conversion"
if bash -c "$functions; needs_a_start 'Running upgrade a -> b'"; then fail "setup.sh starts the server again after every migration"; fi
waits=$(sed -n 's/^_WAITS = "\(.*\)"$/\1/p' "$env_py")
waits_later=$(sed -n 's/.*logger\.warning("\(another migration of this database.*\)")$/\1/p' "$clone/apps/backend/app/db/migration_locks.py")
for line in "$waits" "$waits_later"; do
  [ -n "$line" ] || fail "a run of the migrations no longer says that it waits, or in another form"
  # Shown while the run is still at it, and the rest is handed on whole, its last line too.
  mkfifo "$work/run"; : > "$work/shown"
  bash -c "$functions; tell_of_a_wait" < "$work/run" > "$work/kept" 3> "$work/shown" &
  exec 4> "$work/run"
  printf 'before\n{"message": "%s"}\n' "$line" >&4
  for _ in $(seq 1 50); do [ ! -s "$work/shown" ] || break; sleep 0.1; done
  grep -q "^Another run migrates the database. Waiting for its end" "$work/shown" || fail "setup.sh does not show that it waits: $line"
  printf 'the end' >&4; exec 4>&-; wait
  [ "$(cat "$work/kept")" = "before"$'\n'"{\"message\": \"$line\"}"$'\n'"the end" ] || fail "setup.sh lost a line of the run"
  rm "$work/run"
done
echo "PASS  setup.sh, backup.sh and volume.sh say what they left, and read .env as compose does"
