#!/usr/bin/env bash
# That install_test.sh and run.sh leave nothing on this machine: no container, volume, network or image,
# after a part that passed, failed, was stopped or was killed, and the images that were built for it.
# The part `makes` of install_test.sh makes one of each. Run as the part `leftovers`.
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
# A checkout of its own, whose killed runs are no business of the one that runs this.
work=$(mktemp -d "${TMPDIR:-/tmp}/luxswirl-leftovers.XXXXXX")
built="luxswirl-leftovers-$$:built"
runs=
# A run that goes on is a process group of its own, so whoever stops this part does not reach it. It is
# waited for, since it needs its files to remove what it made.
ended() {
  trap '' HUP INT TERM
  [ -z "$runs" ] || ! kill -TERM "$runs" 2>/dev/null || wait "$runs" || :
  docker image rm "$built" >/dev/null 2>&1 || :
  rm -rf "$work"
}
trap ended EXIT
# A second stop must not end that as it begins.
trap 'trap "" HUP INT TERM; exit 129' HUP
trap 'trap "" HUP INT TERM; exit 130' INT
trap 'trap "" HUP INT TERM; exit 143' TERM
fail() { echo "FAIL  $*"; tail -n 20 "$work"/*.log 2>/dev/null; exit 1; }
git clone -q "$repo" "$work/clone"
cp "$repo"/tests/install/* "$work/clone/tests/install/"
cd "$work/clone"
made_in=$PWD/.install-test/made
left_of() { tests/install/leftovers.sh left "$1"; }
docker image inspect nginx:1.31-alpine >/dev/null 2>&1 || docker pull -q nginx:1.31-alpine >/dev/null
name_in() { sed -n 's/^made //p' "$1"; }
# Nothing of the part has its run's name, and no volume of its containers without a name is there.
clean() {
  local run left; run=$(name_in "$work/$1.part.log")
  # What was going on by itself has had time to go on.
  sleep 3
  left=$(left_of "$run"; while read -r v; do ! docker volume inspect "$v" >/dev/null 2>&1 || echo "volume $v"; done < "$work/$1.volumes")
  [ -z "$left" ] || fail "$1: left on this machine:
$left"
  [ ! -e "$made_in/$run" ] || fail "$1: its record is left"
}
no_image() { [ -z "$(docker image ls -q "$built")" ] || fail "$1: the image that was built for it is left"; }
# Starts run.sh with the part, in a process group of its own, and waits until all is made. It hears each
# stop, as one that a user started does: `make check` starts its legs in the background of a shell without
# job control, so all of this is deaf to INT there, and a shell that starts so cannot trap it.
begin() {
  local run
  rm -f .install-test/makes.log
  set -m
  MAKES=$2 MADE=$built BUILD="docker tag nginx:1.31-alpine $built" env --default-signal=HUP,INT,TERM tests/install/run.sh makes > "$work/$1.log" 2>&1 < /dev/null &
  runs=$!
  set +m
  : > "$work/$1.volumes"
  # Two minutes were too short once, on a machine whose Docker was busy.
  for _ in $(seq 1 6000); do
    if grep -qs '^made ' .install-test/makes.log || ! kill -0 "$runs" 2>/dev/null; then break; fi
    sleep 0.1
  done
  cp .install-test/makes.log "$work/$1.part.log" || fail "$1: the part was not started"
  run=$(name_in "$work/$1.part.log")
  # With what it said of that, once it has ended.
  [ -n "$run" ] || { kill -TERM "$runs" 2>/dev/null || :; wait "$runs" || :; runs=; fail "$1: nothing was made"; }
  docker ps -aq --filter "label=com.docker.compose.project=luxswirl-install-$run" --filter volume=/unnamed | \
    xargs -r docker inspect --format '{{range .Mounts}}{{if eq .Type "volume"}}{{println .Name}}{{end}}{{end}}' 2>/dev/null | grep -Ex '[0-9a-f]{64}' > "$work/$1.volumes" || :
}
made_all() { [ "$(left_of "$(name_in "$work/$1.part.log")" | wc -l)" -gt 20 ] && [ -s "$work/$1.volumes" ]; }

for how in pass fail; do
  echo "== a part that is told to $how"
  begin "$how" "$how"
  if wait "$runs"; then [ "$how" = pass ] || fail "a part that failed was taken for one that passed"
  else [ "$how" = fail ] || fail "a part that passed was taken for one that failed"; fi
  clean "$how"; no_image "$how"
done
echo "== red by a step that no message goes with: the run has a line that says FAIL, and of which part"
red() {
  if MAKES=$1 MADE='' BUILD='' tests/install/run.sh makes > "$work/$1.log" 2>&1 < /dev/null; then fail "a part that ended red was taken for one that passed"; fi
  grep -q "^FAIL  makes $2" "$work/$1.log" || fail "a part that was told to $1 ended without a line that says FAIL"
}
red stop 'stopped at line [0-9]*: false'
red quit 'ended with exit status 7'
echo "== longer than its limit: the run says so"
# Without the images this part was given by name: they are the other parts', which are still at work.
if MAKES=wait MADE='' BUILD='' PART_LIMIT=1 tests/install/run.sh makes > "$work/limit.log" 2>&1 < /dev/null; then fail "a part that outlasted its limit was taken for one that passed"; fi
grep -q 'makes was stopped: it took longer than its limit of 1 s' "$work/limit.log" || { tail -n 5 "$work/limit.log"; fail "a part that outlasted its limit ended without a word of it"; }
for signal in TERM INT HUP; do
  echo "== stopped by $signal"
  begin "$signal" wait
  made_all "$signal" || fail "there is nothing to be left, so this shows nothing"
  kill "-$signal" "$runs"
  if wait "$runs"; then fail "a run that was stopped ended as one that passed"; fi
  clean "$signal"; no_image "$signal"
done
echo "== killed: the next run removes what it left, and nothing of a run that goes on"
begin killed wait
first=$(name_in "$work/killed.part.log")
# shellcheck disable=SC2046  # a list of ids
kill -KILL "$runs" $(pgrep -P "$runs") $(sed -n 's/^by \([0-9]*\) .*/\1/p' "$made_in/$first")
wait "$runs" 2>/dev/null || :
made_all killed || fail "a killed run left nothing, so this shows nothing"
begin next wait
clean killed
tests/install/leftovers.sh killed
made_all next || fail "what a run that goes on has made was removed"
kill -TERM "$runs"; wait "$runs" || :
clean next; no_image next
