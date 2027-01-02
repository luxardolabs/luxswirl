#!/usr/bin/env bash
# Runs parts of install_test.sh side by side: as many at once as the machine has cores, so that none
# waits for the others within its limit, and at most 8, since each takes up to four of the thirty
# networks that Docker has addresses for. Each one's log stays in .install-test/.
#
#   run.sh PART...
#
#   BUILD   the command that builds the images the parts install (default: the published ones)
#   PULL    without BUILD, the published images, by name: each is pulled before any part begins
#   MADE    those images, by name: they are removed when this ends, fails or is stopped
#   PART_LIMIT  the seconds after which a part is taken to hang (default: an hour; the longest take
#           some 20 minutes, and more on a machine that other work shares)
#
# What each part makes, the part itself removes (leftovers.sh). What a killed run of this checkout
# left goes first.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.." || exit 1

logs=.install-test
at_once=$(nproc 2>/dev/null || echo 4); [ "$at_once" -le 8 ] || at_once=8
mkdir -p "$logs"
# shellcheck disable=SC2329  # called by the trap
ended() {
  local status=$? kid image
  trap - EXIT
  trap '' HUP INT TERM
  # Each kid is a process group. A part that is told to stop removes what it made.
  for kid in $(jobs -p); do kill -TERM -- "-$kid" 2>/dev/null; done
  wait
  for image in ${MADE:-}; do docker image rm "$image" >/dev/null 2>&1; done
  exit "$status"
}
trap ended EXIT
# A second stop must not end that as it begins.
trap 'trap "" HUP INT TERM; exit 129' HUP
trap 'trap "" HUP INT TERM; exit 130' INT
trap 'trap "" HUP INT TERM; exit 143' TERM

tests/install/leftovers.sh killed
# An image of that name would lose it to the new one, and stay with none.
for image in ${MADE:-}; do docker image rm "$image" >/dev/null 2>&1; done

# A group for each kid, which also leaves Ctrl-C to the terminals that some parts open.
set -m
if [ -n "${BUILD:-}" ]; then
  bash -c "$BUILD" < /dev/null &
  wait "$!" || exit 1
elif [ -n "${PULL:-}" ]; then
  # Before any part: its time is for the install, and one of them names an image without pulling it.
  for image in $PULL; do
    docker pull -q "$image" < /dev/null &
    wait "$!" || exit 1
  done
fi
declare -A part_of=()
one_ends() {
  local kid status=0
  wait -n -p kid || status=$?
  echo "$status" > "$logs/${part_of[$kid]}.exit"
  unset "part_of[$kid]"
}
for part in "$@"; do
  rm -f "$logs/$part.exit"
  [ "${#part_of[@]}" -lt "$at_once" ] || one_ends
  timeout -k 300 "${PART_LIMIT:-3600}" tests/install/install_test.sh "$part" > "$logs/$part.log" 2>&1 < /dev/null &
  part_of[$!]=$part
done
while [ "${#part_of[@]}" -gt 0 ]; do one_ends; done
red=0
for part in "$@"; do
  if [ "$(cat "$logs/$part.exit" 2>/dev/null)" = 0 ]; then tail -n 1 "$logs/$part.log"
  else
    red=1; echo "--- install test: $part"; cat "$logs/$part.log"
    # `timeout` answers 124, or 137 for a part that had to be killed.
    case "$(cat "$logs/$part.exit" 2>/dev/null)" in
      124|137) echo "FAIL  $part was stopped: it took longer than its limit of ${PART_LIMIT:-3600} s" ;;
      *) grep -q '^FAIL' "$logs/$part.log" || echo "FAIL  $part ended with exit status $(cat "$logs/$part.exit" 2>/dev/null), and says nothing of why" ;;
    esac
  fi
done
exit "$red"
