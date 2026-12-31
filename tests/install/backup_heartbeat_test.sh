#!/usr/bin/env bash
# What backup.sh tells the address it is given: that it was done, or that it failed, and why.
#
#   backup_heartbeat_test.sh <a clone>
#
# Docker is a stand-in that answers as a running install does, and the address is a server of
# this test's own, so nothing is started. install_test.sh runs it with its `settings` part.
set -euo pipefail

clone=$(cd "${1:?give a clone of the repository}" && pwd)
work=$(mktemp -d "${TMPDIR:-/tmp}/luxswirl-backup.XXXXXX")
listener=
trap '[ -z "$listener" ] || kill "$listener" 2>/dev/null || :; rm -rf "$work"' EXIT
fail() { echo "FAIL  $*"; cat "$work/log" 2>/dev/null || :; exit 1; }

mkdir "$work/bin" "$work/install"
cp "$clone/backup.sh" "$clone/database.sh" "$work/install/"
cat > "$work/bin/docker" <<'STUB'
#!/usr/bin/env bash
case "$*" in
  *pg_dump*) [ -z "${HANGS:-}" ] || { touch "$HANGS"; exec sleep 30; }; [ -z "${DUMP_FAILS:-}" ] || { echo "no space left" >&2; exit 1; }; echo dump;;
  *pg_restore*) echo "1; TABLE DATA public checks luxswirl";;
  *extversion*) echo 2.17.2;;
  run*) cat /dev/null;;
  *) echo id;;
esac
STUB
chmod +x "$work/bin/docker"

python3 - "$work" <<'LISTEN' &
import http.server, sys
from pathlib import Path

work = Path(sys.argv[1])


class Calls(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        with (work / "calls").open("a") as calls:
            calls.write(f"{self.path} {body}\n")
        self.send_response(404 if "/gone" in self.path else 200)
        self.end_headers()

    def log_message(self, *_):
        pass


server = http.server.HTTPServer(("127.0.0.1", 0), Calls)
(work / "port").write_text(str(server.server_port))
server.serve_forever()
LISTEN
listener=$!
for _ in $(seq 1 50); do [ -s "$work/port" ] && break; sleep 0.1; done
at="http://127.0.0.1:$(cat "$work/port")/ping/s3cret-token"

cd "$work/install"
# A backup is named by its second, so each waits for one of its own.
backup() { sleep 1; : > "$work/calls"; PATH="$work/bin:$PATH" ./backup.sh "$@" > "$work/log" 2>&1; }
said() { [ "$(cat "$work/calls")" = "$1" ] || fail "$2: it said $(cat "$work/calls")"; }

printf 'TAG=1\n' > .env
backup "$work/out" || fail "a backup with no address failed"
said "" "a backup with no address called one"

echo "BACKUP_HEARTBEAT_URL=$at" >> .env
backup "$work/out" || fail "a backup failed"
said "/ping/s3cret-token " "a backup that was done"
! grep -q s3cret "$work/log" || fail "the backup's own output shows the address"

if DUMP_FAILS=1 backup "$work/out"; then fail "a dump that fails is a backup"; fi
said "/ping/s3cret-token/fail The backup failed: pg_dump failed" "a dump that fails"
[ -z "$(find "$work/out" -name '*.partial')" ] || fail "a failed backup left its parts"

# Stopped, as by the end of the machine, a lost terminal or Ctrl-C.
while read -r signal exits; do
  sleep 1; : > "$work/calls"; rm -f "$work/hangs"; status=0
  HANGS="$work/hangs" PATH="$work/bin:$PATH" python3 "$clone/tests/install/signalled.py" "$signal" "$work/hangs" ./backup.sh "$work/out" > "$work/log" 2>&1 || status=$?
  [ "$status" = "$exits" ] || fail "a backup ended by SIG$signal exits $status, not $exits"
  said "/ping/s3cret-token/fail The backup failed: it was stopped" "a backup ended by SIG$signal"
  [ -z "$(find "$work/out" -name '*.partial')" ] || fail "a backup ended by SIG$signal left its parts"
done <<'SIGNALS'
HUP 129
INT 130
TERM 143
SIGNALS

: > "$work/a-file"
if backup "$work/a-file/below"; then fail "a directory that cannot be made is a backup"; fi
said "/ping/s3cret-token/fail The backup failed: a command failed" "a directory that cannot be made"

if KEEP_DAYS=x backup "$work/out"; then fail "KEEP_DAYS=x was taken"; fi
said "/ping/s3cret-token/fail The backup failed: KEEP_DAYS is a number of days" "an option it refuses"

# The address as an .env can hold it: each is told of a backup that was done, and that failed.
n=0
while IFS= read -r line; do
  n=$((n + 1)); query=; [[ "$line" != *\?create=1* ]] || query='?create=1'
  printf 'TAG=1\nBACKUP_HEARTBEAT_URL=%b\n' "${line//AT/$at}" > .env
  backup "$work/out" || fail "a backup failed with the address $line"
  said "/ping/s3cret-token$query " "a backup done, with the address $line"
  if DUMP_FAILS=1 backup "$work/out"; then fail "a dump that fails is a backup"; fi
  said "/ping/s3cret-token/fail$query The backup failed: pg_dump failed" "a dump that fails, with the address $line"
done <<'LINES'
"AT"
'AT'
AT?create=1
AT#nightly
AT # nightly
"AT" # nightly
AT\040\040
AT\r
LINES
[ "$n" = 8 ] || fail "$n addresses were tried, not 8"
printf 'TAG=1\nBACKUP_HEARTBEAT_URL=%s\n' "$at" > .env

# An address that does not answer costs a line, not the backup.
BACKUP_HEARTBEAT_URL="${at/s3cret-token/gone}" backup "$work/out" || fail "a backup failed for its address"
said "/ping/gone " "an address given in the environment"
grep -q "BACKUP_HEARTBEAT_URL was not told" "$work/log" || fail "nothing said that the address was not told"
echo "PASS  backup.sh tells its address that it was done, or why it failed"
