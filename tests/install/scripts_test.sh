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
  *"pg_restore -l"*) [ -z "${LISTED:-}" ] || { cat "$LISTED"; exit; }; echo "1; TABLE DATA public checks luxswirl";;
  *luxswirl-restore.list\') cat > /dev/null;;
  *"sh -c cat > /tmp/luxswirl-restore.list"*) cat > "$0.list";;
  *pg_restore*--section=post-data*luxswirl*) echo "the dump is no good" >&2; exit 1;;
  *pg_restore*-L*) sed "s/^/${*#*-U }: /; s/ -d [^:]*:/:/" "$0.list" >> "$0.restored";;
  *pg_restore*) echo "all of it" >> "$0.restored"; echo "the dump is no good" >&2; exit 1;;
  *"SELECT CASE WHEN rolsuper"*) printf '%s\n' "superuser luxswirl" ${ROLES:+"$ROLES"};;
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

echo "== setup.sh, backup.sh and volume.sh read .env the same way, and as compose does"
reads() { sed -n '/^value() {$/,/^}$/p' "$clone/$1"; }
[ -n "$(reads setup.sh)" ] || fail "setup.sh has no value()"
for script in backup.sh volume.sh; do [ "$(reads setup.sh)" = "$(reads "$script")" ] || fail "$script reads .env in another way than setup.sh"; done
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
echo "PASS  backup.sh and volume.sh say what they left, and read .env as compose does"
