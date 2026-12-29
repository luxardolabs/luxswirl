#!/usr/bin/env bash
# What backup.sh and volume.sh say and refuse, where a whole install is not needed to show it.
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
cp "$clone/backup.sh" "$clone/volume.sh" "$clone/compose.yml" "$work/install/"
cat > "$work/bin/docker" <<'STUB'
#!/usr/bin/env bash
case "$*" in
  *"pg_restore -l"*) echo "1; TABLE DATA public checks luxswirl";;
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
echo "PASS  backup.sh and volume.sh say what they left, and read .env as compose does"
