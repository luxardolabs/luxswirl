#!/usr/bin/env bash
# What a run of install_test.sh makes on this machine's Docker, and how all of it goes again.
#
#   leftovers.sh note RUN PID DIR   write down a run: its process, and the directory it works in
#   leftovers.sh image RUN NAME     and an image, before the run makes it
#   leftovers.sh projects RUN       the compose projects it may have
#   leftovers.sh left RUN           what there is of it now
#   leftovers.sh remove RUN         remove all of it; fails, and names what stays, when something does
#   leftovers.sh keep RUN           forget it, and leave what it made
#   leftovers.sh killed             remove what killed runs of this checkout left
#
# A part's containers, volumes, networks and images carry the name of its run (it<pid><part>), and are
# removed by exact name or label alone: no prune, and nothing found by what it looks like. Each run
# writes down in .install-test/made/<run> who it is, its directory and the images it names, and that
# file goes once all of it has. So a file whose run has ended is of one that was killed, and the next
# run in this checkout removes what it names.
# Not -e: what is not there to be removed is no reason to leave the rest.
set -uo pipefail

made_in="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/.install-test/made"

# When a process began, which tells it from a later one of the same number. (Its name can hold a blank.)
began_at() { { sed 's/.*) //' "/proc/$1/stat" 2>/dev/null || :; } | cut -d' ' -f20; }
noted() { sed -n "s/^$2 //p" "$made_in/$1" 2>/dev/null || :; }
goes_on() {
  local pid start
  read -r pid start <<< "$(noted "$1" by)"
  [ -n "$start" ] && [ "$(began_at "$pid")" = "$start" ]
}

# The compose projects of a run: its own, its second LuxSwirl's, its keeper of a volume, and those of
# states_test.sh.
projects_of() { printf '%s\n' "luxswirl-install-$1" "luxswirl-${1}b" "luxswirl-install-$1-keeper" "luxswirl-install-$1-copies" "luxswirl-install-$1-moved"; }
# Everything on this machine that has a run's name, a line for each.
left_of() {
  {
    docker ps -a --format 'container {{.Names}} {{.Label "com.docker.compose.project"}}'
    docker volume ls --format 'volume {{.Name}}'
    docker network ls --format 'network {{.Name}} {{.Label "luxswirl.project"}}'
    docker image ls --format 'image {{.Repository}}:{{.Tag}}'
  } | grep -E "(^|[^a-z0-9])$1b?([^a-z0-9]|\$)" || :
  local image
  for image in $(noted "$1" image); do ! docker image inspect "$image" >/dev/null 2>&1 || echo "image $image"; done
}
# Programs of a run that outlive it: what puts things right after a Ctrl-C does so in a process group
# of its own, and would start again what is being removed. They have the run's name in their environment.
end_programs() {
  local file pid by
  by=$(noted "$1" by); by=${by%% *}
  # Not the run itself, which waits for this, nor this.
  for file in $(grep -lsaz "^LUXSWIRL_INSTALL_TEST=$1\$" /proc/[0-9]*/environ || :); do
    pid=${file#/proc/}; pid=${pid%/environ}
    [ "$pid" = "$$" ] || [ "$pid" = "$by" ] || kill -KILL "$pid" 2>/dev/null || :
  done
}
# Removes all that a run made. It fails, and names what is left, when something stays.
remove_run() {
  local run=$1 work project ids name image try left
  work=$(noted "$run" work)
  for try in 1 2 3 4 5; do
    end_programs "$run"
    ids=
    for project in $(projects_of "$run"); do
      ids+=" $(docker ps -aq --filter "label=com.docker.compose.project=$project" | tr '\n' ' ')"
      # database.sh's own, and states_test.sh's.
      for name in look look-as-defined from to; do ids+=" luxswirl-move-$project-$name"; done
      ids+=" $project-other"
    done
    ids+=" $(docker ps -aq --filter "network=luxswirl-install-$run" | tr '\n' ' ')"
    # Those that a script made with a name of its own, which have a directory of this run mounted.
    # shellcheck disable=SC2046  # a list of ids
    [ -z "$work" ] || ids+=" $(docker inspect --format '{{.Id}}{{range .Mounts}} {{.Source}}/{{end}}' $(docker ps -aq) 2>/dev/null | grep -F " $work/" | cut -d' ' -f1 | tr '\n' ' ')"
    # With the volumes that have no name.
    # shellcheck disable=SC2086  # a list of ids and names
    docker rm -fv $ids >/dev/null 2>&1 || :
    for project in $(projects_of "$run"); do
      for name in $(docker network ls -q --filter "label=com.docker.compose.project=$project"; docker network ls -q --filter "label=luxswirl.project=$project"); do docker network rm "$name" >/dev/null 2>&1 || :; done
      docker volume rm "luxswirl_${project}_db_data" "luxswirl_${project}_agent_reports" "luxswirl_${project}_kept" >/dev/null 2>&1 || :
    done
    docker network rm "luxswirl-install-$run" >/dev/null 2>&1 || :
    docker volume rm "luxswirl_${run}_db_data" "luxswirl_${run}_agent_reports" "luxswirl_${run}b_db_data" "luxswirl_${run}b_agent_reports" >/dev/null 2>&1 || :
    for image in $(noted "$run" image); do docker image rm "$image" >/dev/null 2>&1 || :; done
    left=$(left_of "$run")
    [ -n "$left" ] || break
    # Docker goes on for a moment with what a client that was stopped had asked of it.
    sleep "$try"
  done
  if [ -n "$work" ] && [ -d "$work" ]; then
    # The agent's data belongs to the container's user, so a container removes it.
    docker run --rm --network none --mount "type=bind,source=$work,target=/work" --entrypoint find nginx:1.31-alpine /work -mindepth 1 -delete >/dev/null 2>&1 || :
    rm -rf "$work" || :
  fi
  [ -z "$left" ] || { printf 'left on this machine by %s:\n%s\n' "$run" "$left"; return 1; }
  rm -f "$made_in/$run"
}
# What killed runs of this checkout left.
remove_killed() {
  local file run
  for file in "$made_in"/*; do
    run=${file##*/}
    # A file with no first line is of one that begins just now.
    if [ ! -f "$file" ] || [ -z "$(noted "$run" by)" ] || goes_on "$run"; then continue; fi
    echo "Removing what a run that was killed left: $run"
    remove_run "$run" || :
  done
}

run=${2:-}
case "${1:-}" in
  killed) remove_killed; exit 0;;
  note|image|projects|left|remove|keep) case "$run" in it[0-9]*) ;; *) echo "leftovers: that is no run: '$run'" >&2; exit 1;; esac;;
  *) sed -n '3,/^#$/p' "${BASH_SOURCE[0]}" | sed 's/^#//' >&2; exit 1;;
esac
case "$1" in
  note) mkdir -p "$made_in"; printf 'by %s %s\nwork %s\n' "$3" "$(began_at "$3")" "$4" > "$made_in/$run";;
  image) printf 'image %s\n' "$3" >> "$made_in/$run";;
  projects) projects_of "$run";;
  left) left_of "$run";;
  remove) remove_run "$run";;
  keep) rm -f "$made_in/$run";;
esac
