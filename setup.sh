#!/usr/bin/env bash
# Installs LuxSwirl with Docker Compose, and upgrades it: run it again after `git pull`.
#
#   ./setup.sh luxswirl.example.com       install, to be opened at https://luxswirl.example.com:9000
#   ./setup.sh                            install for this machine alone (localhost), or upgrade
#   ./setup.sh agent <registration key>   start the agent that comes with the server
#
# Options. Give one again later, or another domain, to change the install:
#   --port 9443            the host port (default 9000); 127.0.0.1:9443 listens on that address alone
#   --ssl-dir DIR          a directory holding your fullchain.pem and privkey.pem
#                          (default: a self-signed certificate, made in nginx/ssl)
#   --proxy-network NAME   run behind your own proxy, with no host port: the Docker network it is on,
#   --proxy-from IP        its address there (the only peer LuxSwirl then answers), and
#   --proxy-address IP     the address LuxSwirl takes there (default: Docker picks one)
#   --name NAME            a second LuxSwirl on this machine, from a clone of its own
#   --no-start             write the settings and stop, to edit .env before the first start
#
# Everything is kept in .env, with the secrets it generates. A run changes nothing in it but what
# its options name and TAG, the version. Keep .env: without SECURITY__FIELD_ENCRYPTION_KEY the
# database's stored credentials cannot be read.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
umask 077
# Some shells set ENV for a startup file of their own; compose.yml would read it as a file's name.
unset ENV

say() { printf '%s\n' "$*"; }
die() { printf 'setup: %s\n' "$*" >&2; exit 1; }
usage() { sed -n '2,/^set -/p' "${BASH_SOURCE[0]}" | sed '$d; s/^# \{0,1\}//'; }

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
# What a tool or a server says as it fails can quote a login.
masked() {
  local word='(password|passwd|passphrase|secret|token)[a-z_]*'
  sed -E -e 's#(://[^:/@[:space:]]*:)[^@[:space:]]*@#\1***@#g' -e "s/(${word}['\"]?[[:space:]]*[=:][[:space:]]*)('[^']*'|\"[^\"]*\"|[^[:space:],;)]+)/\1***/Ig" -e "s/(${word}[[:space:]]+)'[^']*'/\1***/Ig"
}
# The compose files, as compose finds them.
compose_files() {
  local files=${COMPOSE_FILE:-$(value COMPOSE_FILE)} file
  if [ -z "$files" ]; then
    files=compose.yml
    for file in compose.override.yml compose.override.yaml; do [ ! -f "$file" ] || files+=":$file"; done
  fi
  printf '%s' "$files"
}
# A compose file of this run's own for a moment, laid over the others. Every end of the run removes it, one
# made in a subshell too.
trial=.env.trial.$$
# What every end of a run removes.
ended() { tidy; rm -f "$trial" ${before:+"$before"}; }
# The profiles of .env, with another front, NAME, in place of the one they name.
profiles_with() { value COMPOSE_PROFILES | tr ',' '\n' | { grep -vx -e nginx -e proxy || :; } | tr '\n' ','; printf '%s' "$1"; }
# Three quarters of this machine's memory, in MB, for the database, and for the server where that is less
# than it may take by itself.
share_of_memory() { docker info --format '{{.MemTotal}}' 2>/dev/null | awk '$1 > 0 { printf "%d", $1 * 3 / 4 / 1048576 }'; }
# Stops, with compose's own words, where it refuses the configuration: with the settings of .env and, for
# those that a run writes, the ones it is to write. PROFILES are those it is to have.
require_configuration() {
  local said limit tag password files how=''
  files=$(compose_files)
  tag=${TAG:-$(value TAG)} password=${POSTGRES_PASSWORD:-$(value POSTGRES_PASSWORD)}
  limit=${DB_MEM_LIMIT:-$(value DB_MEM_LIMIT)}; limit=${limit:-$(share_of_memory)m}; [ "$limit" != m ] || limit=0
  # A new install has no .env to hand on yet.
  [ -f .env ] || { files+=":$trial"; printf 'services:\n  luxswirl_server:\n    env_file: !reset null\n  luxswirl_migrate:\n    env_file: !reset null\n' > "$trial"; }
  said=$(COMPOSE_FILE="$files" COMPOSE_PATH_SEPARATOR=: COMPOSE_PROFILES=$1 TAG=${tag:-none} POSTGRES_PASSWORD=${password:-none} DB_MEM_LIMIT=$limit docker compose config -q 2>&1) || {
    case "$said" in *deploy.resources.limits*) how="
Take deploy.resources.limits out of there: compose.yml has a limit for each container, and compose does not take both. What yours said goes into .env, a line for each: DB_MEM_LIMIT (the database), SERVER_MEM_LIMIT, NGINX_MEM_LIMIT, AGENT_MEM_LIMIT, as SERVER_MEM_LIMIT=2g, and AGENT_PIDS_LIMIT. A limit of processors goes in the service itself, as cpus: 2. Then run this again.";; esac
    die "docker compose does not take the configuration of this install ($(compose_files | tr ':' ' ')):
$(masked <<< "$said")$how
Nothing was changed"
  }
  rm -f "$trial"
}
# Adds NAME=VALUE to .env unless .env already gives NAME a value.
keep() {
  [ -z "$(value "$1")" ] || return 0
  put "$1" "$2"
}
# Sets NAME=VALUE, in place where the line is there. The value goes through the environment, so
# no character in it is read as syntax.
put() {
  local tmp file=.env
  [ "$(value "$1")" != "$2" ] || return 0
  # Where .env is a link, to a file kept elsewhere, that file is the one to change.
  [ ! -L .env ] || file=$(readlink -f .env)
  tmp=$(mktemp "$file.XXXXXX")
  # Its owner and mode, which a run with sudo would otherwise make root's alone.
  cp -p "$file" "$tmp"
  # One everybody could read was never meant to hold secrets: a copy of .env.example.
  [ -z "$(find "$tmp" -prune -perm -004)" ] || chmod 600 "$tmp"
  NAME="$1" VALUE="$2" awk '
    index($0, ENVIRON["NAME"] "=") == 1 { if (!done) print ENVIRON["NAME"] "=" ENVIRON["VALUE"]; done = 1; next }
    { print }
    END { if (!done) print ENVIRON["NAME"] "=" ENVIRON["VALUE"] }' "$file" > "$tmp"
  mv "$tmp" "$file"
}
# The image a service runs: NAME (SERVER_IMAGE, AGENT_IMAGE) or the published one, at TAG, as
# compose.yml resolves it.
image() {
  local name=${!1:-}
  [ -n "$name" ] || name=$(value "$1")
  printf '%s:%s\n' "${name:-ghcr.io/luxardolabs/$2}" "$TAG"
}
random_hex() { od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'; }
# Whether .env's COMPOSE_PROFILES, a list, names a profile.
has_profile() { case ",$(value COMPOSE_PROFILES)," in *",$1,"*) return 0;; esac; return 1; }
# The agent service .env names: the one on this machine's network (profile standalone-agent), or
# the bundled one.
agent_service() { if has_profile standalone-agent; then printf luxswirl_agent_standalone; else printf luxswirl_agent; fi; }
# Starts it, in place of the other: the two share the agent's data.
start_agent() {
  local other=luxswirl_agent_standalone project old
  [ "$(agent_service)" = luxswirl_agent ] || other=luxswirl_agent
  project=${COMPOSE_PROJECT_NAME:-$(value COMPOSE_PROJECT_NAME)}
  old=$(docker ps -aq --filter "label=com.docker.compose.project=${project:-luxswirl}" --filter "label=com.docker.compose.service=$other" --filter label=com.docker.compose.oneoff=False)
  # Stopped first, so it stores the results it holds.
  # shellcheck disable=SC2086  # a list of ids
  [ -z "$old" ] || { docker stop $old >/dev/null; docker rm $old >/dev/null; }
  docker compose up -d --no-deps "$(agent_service)"
}
# An IPv4 address, without the mask `docker network inspect` prints after it.
address() {
  local ip=${2%%/*}
  printf '%s' "$ip" | grep -Eqx '((25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])\.){3}(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])' || die "$1 is an IPv4 address: 172.20.0.2"
  printf '%s' "$ip"
}
# Whether an IPv4 address is in a range (or is it, where that names one address).
within() {
  local bits=32; [ "${2%/*}" = "$2" ] || bits=${2#*/}
  number() { local IFS=.; set -- $1; printf '%s' "$((($1 << 24) + ($2 << 16) + ($3 << 8) + $4))"; }
  [ "$(($(number "${1%/*}") >> (32 - bits)))" = "$(($(number "${2%/*}") >> (32 - bits)))" ]
}
# The address after the front's, or after that the server's: free for a moment's trial of nginx
# beside the one that runs.
spare() {
  local last=$((${FRONT_NGINX_ADDRESS##*.} + 1))
  [ "${FRONT_NGINX_ADDRESS%.*}.$last" != "$(value FRONT_SERVER_ADDRESS)" ] || last=$((last + 1))
  printf '%s.%s' "${FRONT_NGINX_ADDRESS%.*}" "$last"
}
site() {
  local port; port=$(value HTTP_PORT); port=${port##*:}
  if has_profile proxy || [ "$port" = 443 ]; then printf 'https://%s' "$(value LUXSWIRL_DOMAIN)"
  else printf 'https://%s:%s' "$(value LUXSWIRL_DOMAIN)" "$port"; fi
}

command -v docker >/dev/null || die "Docker is not installed: https://docs.docker.com/engine/install/"
compose=$(docker compose version --short 2>/dev/null) || die "Docker Compose v2 is not installed: https://docs.docker.com/compose/install/"
compose=${compose#v}; minor=${compose#*.}; minor=${minor%%.*}
if [ "${compose%%.*}" -lt 2 ] || { [ "${compose%%.*}" = 2 ] && [ "$minor" -lt 24 ]; }; then
  die "Docker Compose is $compose, and LuxSwirl needs 2.24 or later: https://docs.docker.com/compose/install/"
fi
docker info >/dev/null 2>&1 || die "Docker is not running, or this user may not use it (try sudo)"
[ -z "$(value ENV)" ] || die ".env sets ENV=$(value ENV), which makes the server read .env.$(value ENV) instead. Remove that line"

case "$(value BUNDLED_AGENT)" in ''|0) ;; *) die "BUNDLED_AGENT in .env is 0, or is left out";; esac
if has_profile standalone-agent; then
  [ "$(value BUNDLED_AGENT)" = 0 ] || die "COMPOSE_PROFILES in .env names standalone-agent, the agent on this machine's network. One machine runs one agent, so set BUNDLED_AGENT=0 beside it"
  [ -n "$(value LUXSWIRL_SERVER_URL)" ] || die "the agent on this machine's network needs the address people open, in .env: LUXSWIRL_SERVER_URL=https://luxswirl.example.com:9000"
else
  [ -z "$(value BUNDLED_AGENT)" ] || die "BUNDLED_AGENT=0 in .env turns the agent off, and COMPOSE_PROFILES there does not name the one that takes its place: add ,standalone-agent to it, or remove BUNDLED_AGENT"
fi
# The agent runs scripts, and is given this address: a login in it belongs in a header, which
# the agent is not given. One with an address of its own (or an empty one) is not given this.
grep -q "^AGENT_OTEL_EXPORTER_OTLP_ENDPOINT=" .env 2>/dev/null || case "$(value OTEL_EXPORTER_OTLP_ENDPOINT)" in *@*) die "OTEL_EXPORTER_OTLP_ENDPOINT in .env holds a login, and the agent is given that address too. Leave it out there, and send it as a header: OTEL_EXPORTER_OTLP_HEADERS=authorization=Basic%20<base64 of user:password>";; esac
# One started by hand beside this install's server, before .env could name it: its container has the
# bundled one's name. Starting the bundled agent would put that in its place, off this machine's network.
spare_agent_by_hand() {
  local project byhand
  ! has_profile standalone-agent || return 0
  project=${COMPOSE_PROJECT_NAME:-$(value COMPOSE_PROJECT_NAME)}
  byhand=$(docker ps -a --filter "label=com.docker.compose.project=${project:-luxswirl}" --filter label=com.docker.compose.service=luxswirl_agent_standalone --format '{{.Names}}' | grep -vx "luxswirl_agent_host${STACK_SUFFIX:-$(value STACK_SUFFIX)}" || :)
  [ -z "$byhand" ] || die "the agent on this machine's network ($byhand) was started by hand, and .env does not name it. To keep it, add ,standalone-agent to COMPOSE_PROFILES in .env, and the lines BUNDLED_AGENT=0 and LUXSWIRL_SERVER_URL=<the address people open>. For the bundled agent in its place: docker rm -f $byhand. Then run setup again"
}

# ── ./setup.sh agent <key> ───────────────────────────────────────────────────
if [ "${1:-}" = agent ]; then
  [ -n "$(value TAG)" ] || die "install the server first: ./setup.sh <domain>"
  key=${2:-}
  [ -n "$key" ] || die "give the registration key: Settings > Registration Keys > Create Key, then ./setup.sh agent <key>"
  case "$key" in *[!A-Za-z0-9_-]*) die "that is not a registration key: it holds letters, digits, - and _ alone";; esac
  spare_agent_by_hand
  trap 'rm -f "$trial"' EXIT
  require_configuration "$(value COMPOSE_PROFILES)"
  put LUXSWIRL_AUTH_KEY "$key"
  start_agent
  say "" "The agent is starting. Approve it on the Agents page, then create your first check."
  exit 0
fi

# ── the options, each judged before anything is written ──────────────────────
domain= port= ssl_dir= proxy_network= proxy_from= proxy_address= name= start=1
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0;;
    --no-start) start=; shift;;
    --port|--ssl-dir|--proxy-network|--proxy-from|--proxy-address|--name)
      [ -n "${2:-}" ] || die "$1 needs a value"
      option=${1#--}; printf -v "${option//-/_}" %s "$2"; shift 2;;
    -*) die "unknown option $1 (./setup.sh --help)";;
    *) [ -z "$domain" ] || die "one domain, not two: $domain and $1"; domain=$1; shift;;
  esac
done
case "$domain" in *[!A-Za-z0-9.-]*) die "give the name alone, with no https://, port or path: luxswirl.example.com";; esac
domain=$(printf '%s' "$domain" | tr '[:upper:]' '[:lower:]')
if [ -n "$port" ]; then
  printf '%s' "$port" | grep -Eqx '([0-9.]+:)?[0-9]{1,5}' && [ "${port##*:}" -ge 1 ] && [ "${port##*:}" -le 65535 ] || die "--port is a port, 1 to 65535, or address:port"
fi
case "$name" in *[!a-z0-9-]*) die "--name holds lower-case letters, digits and - alone";; esac
if [ -n "$ssl_dir" ]; then
  # Kept whole: compose reads a bare name as a volume's, and a relative one from here.
  ssl_dir=$(cd "$ssl_dir" 2>/dev/null && pwd) || die "--ssl-dir: this user cannot open that directory, or it is not there"
  for file in fullchain.pem privkey.pem; do [ -f "$ssl_dir/$file" ] || die "$ssl_dir has no $file"; done
fi
if [ -n "$proxy_network$proxy_from$proxy_address" ]; then
  [ -z "$port" ] || die "behind a proxy there is no host port: leave out --port"
  proxy_network=${proxy_network:-$(value PROXY_NETWORK)}
  proxy_from=${proxy_from:-$(value PROXY_FROM)}
  [ -n "$proxy_network" ] && [ -n "$proxy_from" ] || die "behind a proxy, give both --proxy-network and --proxy-from"
  proxy_from=$(address --proxy-from "$proxy_from")
  [ -z "$proxy_address" ] || proxy_address=$(address --proxy-address "$proxy_address")
  [ "$proxy_address" != "$proxy_from" ] || die "--proxy-address is LuxSwirl's own, and cannot be the proxy's"
  docker network inspect "$proxy_network" >/dev/null 2>&1 || die "there is no Docker network $proxy_network: start your proxy first"
fi
if [ ! -f .env ] && [ -f .env.prod ]; then
  die "this checkout is set up by hand, in .env.prod. Upgrade it as docs/deployment/server.md says (\"Update Server\")"
fi
prefix=${VOLUME_PREFIX:-$(value VOLUME_PREFIX)}
[ -z "$name" ] || prefix="${name}_"
if [ -n "$name" ] && [ -n "$(value TAG)" ] && [ "$prefix" != "$(value VOLUME_PREFIX)" ]; then
  die "this install already runs, and a name now would start it on an empty database. Use another clone"
fi
# A database keeps the password and the key it was made with. New ones would lock it.
if [ -z "$(value POSTGRES_PASSWORD)" ] || [ -z "$(value SECURITY__FIELD_ENCRYPTION_KEY)" ]; then
  volume="luxswirl_${prefix}db_data"
  ! docker volume inspect "$volume" >/dev/null 2>&1 || die "this machine already has a LuxSwirl database (volume $volume), and the .env here has not got its password and key.
  For a second LuxSwirl beside it, give this one a name:  ./setup.sh <domain> --name staging --port 9443
  If this is that LuxSwirl, put its own .env back (backup.sh keeps a copy, as env)"
fi

given=$(value POSTGRES_PASSWORD)
case "$given" in *[!A-Za-z0-9._~-]*)
  [ -n "$(value DATABASE__URL)" ] || die "POSTGRES_PASSWORD in .env goes into an address, so it holds letters, digits and . _ ~ - alone. Change it, or leave it empty for a generated one";;
esac

# With no key, or before the first start, this run starts no agent.
[ -z "$(value TAG)" ] || [ -z "$(value LUXSWIRL_AUTH_KEY)" ] || spare_agent_by_hand

# compose.yml resolves only with the front's address, which an .env from before it has not got:
# any will do until this run chooses it ("the network nginx reaches the server on", below).
FRONT_NGINX_ADDRESS=$(value FRONT_NGINX_ADDRESS)
export FRONT_NGINX_ADDRESS=${FRONT_NGINX_ADDRESS:-192.0.2.10}

before=
project=${COMPOSE_PROJECT_NAME:-${name:+luxswirl-$name}}; project=${project:-$(value COMPOSE_PROJECT_NAME)}; project=${project:-luxswirl}
once=(--rm --label "luxswirl.run=$project/$$")
trap ended EXIT
# What a run that was killed left.
for file in .env.trial.*; do
  case "${file##*.}" in *[!0-9]*) ;; *) kill -0 "${file##*.}" 2>/dev/null || ps -p "${file##*.}" >/dev/null 2>&1 || rm -f "$file";; esac
done
profiles=$(value COMPOSE_PROFILES); profiles=${profiles:-nginx}
if [ -n "$proxy_network" ]; then profiles=$(profiles_with proxy); elif [ -n "$port" ]; then profiles=$(profiles_with nginx); fi
require_configuration "$profiles"

# What a run changes is put back when nginx cannot start on it (below).
running=$(docker compose --profile nginx --profile proxy ps -q nginx nginx_proxy 2>/dev/null || :)
if [ -f .env ] && [ -n "$running" ]; then before=$(mktemp .env.before.XXXXXX); cat .env > "$before"; fi

# ── .env ─────────────────────────────────────────────────────────────────────
was=$(value TAG)
[ -f .env ] || printf '%s\n' "# LuxSwirl's settings, written by setup.sh. Keep this file, and keep it private." \
  "# .env.example says what each setting is, and lists the rest." > .env
if [ -n "$name" ]; then
  put COMPOSE_PROJECT_NAME "luxswirl-$name"
  put STACK_SUFFIX "_$name"
  put VOLUME_PREFIX "$prefix"
fi
old_domain=$(value LUXSWIRL_DOMAIN)
keep COMPOSE_PROFILES nginx
# With no domain this is for this machine alone, so nothing else is let in.
if [ "${domain:-${old_domain:-localhost}}" = localhost ]; then keep HTTP_PORT "${HTTP_PORT:-127.0.0.1:9000}"
else keep HTTP_PORT "${HTTP_PORT:-9000}"; fi
old_site=; [ -z "$old_domain" ] || old_site=$(site)
put LUXSWIRL_DOMAIN "${domain:-${old_domain:-localhost}}"
domain=$(value LUXSWIRL_DOMAIN)
local_only() { [ "$domain" = localhost ]; }
if [ -n "$port" ]; then
  # For this machine alone means that, whatever the port.
  case "$port" in *:*) ;; *) ! local_only || port="127.0.0.1:$port";; esac
  put HTTP_PORT "$port"
elif [ "$old_domain" = localhost ] && ! local_only; then
  # Tried on this machine first, and now given the name others open.
  put HTTP_PORT "$(value HTTP_PORT | sed 's/^127\.0\.0\.1://')"
  has_profile proxy || say "Port $(value HTTP_PORT) is now open to other machines. To keep it to this one: --port 127.0.0.1:$(value HTTP_PORT)"
elif [ -n "$old_domain" ] && [ "$old_domain" != localhost ] && local_only; then
  case "$(value HTTP_PORT)" in *:*) ;; *) put HTTP_PORT "127.0.0.1:$(value HTTP_PORT)";; esac
fi
# The front, among whatever other profiles the list names.
if [ -n "$proxy_network" ]; then
  put COMPOSE_PROFILES "$(profiles_with proxy)"
  # An address belongs to its network.
  [ -n "$proxy_address" ] || [ "$proxy_network" = "$(value PROXY_NETWORK)" ] || [ -z "$(value PROXY_ADDRESS)" ] || put PROXY_ADDRESS ""
  put PROXY_NETWORK "$proxy_network"
  put PROXY_FROM "$proxy_from"
  [ -z "$proxy_address" ] || put PROXY_ADDRESS "$proxy_address"
elif [ -n "$port" ]; then
  put COMPOSE_PROFILES "$(profiles_with nginx)"
fi
if has_profile proxy; then front=nginx_proxy other=nginx; else front=nginx other=nginx_proxy; fi
[ -z "$ssl_dir" ] || put NGINX_SSL_DIR "$ssl_dir"
keep NGINX_SSL_DIR ./nginx/ssl
ssl=$(value NGINX_SSL_DIR)
case "$ssl" in /*|./*|../*) ;; *) ssl="./$ssl"; put NGINX_SSL_DIR "$ssl";; esac
password=$(random_hex 24)
keep POSTGRES_PASSWORD "$password"
keep DATABASE__URL "postgresql+asyncpg://luxswirl:$(value POSTGRES_PASSWORD)@timescaledb:5432/luxswirl"
# A Fernet key: 32 random bytes in URL-safe base64.
keep SECURITY__FIELD_ENCRYPTION_KEY "$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '\n')"
# The names the server answers: the one people open, and the one its own agent uses. A changed
# domain or port takes the old one's place, and anything else in these two stays.
url=$(site)
keep ALLOWED_HOSTS "$domain,luxswirl_server"
keep SERVER__CORS_ORIGINS "[\"$url\"]"
swap_origin() { put SERVER__CORS_ORIGINS "$(value SERVER__CORS_ORIGINS | OLD="\"$1\"" NEW="\"$2\"" awk '{ i = index($0, ENVIRON["OLD"]); if (i) $0 = substr($0, 1, i - 1) ENVIRON["NEW"] substr($0, i + length(ENVIRON["OLD"])); print }')"; }
if [ -n "$old_site" ] && [ "$old_site" != "$url" ]; then
  swap_origin "$old_site" "$url"
  # The address without a port, set by hand for a proxy on this host (docs/guides/nginx-ssl.md).
  [ "$old_domain" = "$domain" ] || swap_origin "https://$old_domain" "https://$domain"
  put ALLOWED_HOSTS "$(value ALLOWED_HOSTS | tr ',' '\n' | sed "s/^$(printf '%s' "$old_domain" | sed 's/\./\\./g')\$/$domain/" | tr '\n' ',' | sed 's/,$//')"
fi
# The agent on this machine's network reaches the server as people do.
if has_profile standalone-agent && [ -n "$old_site" ] && [ "$old_site" != "$url" ]; then
  reports_to=$(value LUXSWIRL_SERVER_URL)
  case "${reports_to%/}" in
    "$old_site") put LUXSWIRL_SERVER_URL "$url";;
    "https://$old_domain") put LUXSWIRL_SERVER_URL "https://$domain";;
    "$url") ;;
    *) say "The agent on this machine's network reports to $reports_to. If that changed too, set LUXSWIRL_SERVER_URL in .env, then run ./setup.sh";;
  esac
fi
# A port on this machine alone is for a proxy here, which people reach at another address.
if has_profile standalone-agent && [ -n "$port" ] && ! local_only && [ "$(value LUXSWIRL_SERVER_URL)" = "$url" ]; then
  case "$(value HTTP_PORT)" in 127.*) say "The agent on this machine's network reports to $url, and that port now answers on $(value HTTP_PORT) alone. Set LUXSWIRL_SERVER_URL in .env to the address people open, then run ./setup.sh";; esac
fi
for host in "$domain" luxswirl_server; do
  case ",$(value ALLOWED_HOSTS)," in *",$host,"*) ;; *) put ALLOWED_HOSTS "$(value ALLOWED_HOSTS),$host";; esac
done
keep SERVER__ENVIRONMENT production
# So that neither the database nor the server can take all of this machine's memory from the rest
# (docs/deployment/server.md, "Memory limits").
share=$(share_of_memory)
if [ -n "$share" ]; then
  keep DB_MEM_LIMIT "${share}m"
  [ "$share" -ge 4096 ] || keep SERVER_MEM_LIMIT "${share}m"
fi
if [ -z "$start" ]; then
  say "The settings are in .env. Edit them, then run ./setup.sh"
  exit 0
fi

# ── a database address of an override's ──────────────────────────────────────
version=${TAG:-$(cat VERSION)}
# DATABASE__URL as the server's container gets it.
server_url() { TAG=$version docker compose config luxswirl_server 2>/dev/null | sed -n 's/^ *DATABASE__URL: *//p'; }
# Whether an override gives the server its own, which then comes before .env's (compose.yml). That
# database is the one to migrate, and .env's is not.
own_database=
case "$(DATABASE__APP_URL=postgresql://of-the-env-file server_url)" in ''|*//of-the-env-file*) ;; *) own_database=1;; esac
# One in an env_file: was the server's until compose.yml gave it one. It would start on .env's now.
if [ -z "$own_database" ] && [ "$(compose_files)" != compose.yml ]; then
  printf 'services:\n  luxswirl_server:\n    environment:\n      DATABASE__URL: !reset null\n' > "$trial"
  by_env=$(COMPOSE_FILE="compose.yml:$trial" COMPOSE_PATH_SEPARATOR=: server_url)
  by_override=$(COMPOSE_FILE="$(compose_files):$trial" COMPOSE_PATH_SEPARATOR=: server_url)
  rm -f "$trial"
  [ "$by_env" = "$by_override" ] || die "an env_file: in $(compose_files) gives the server another DATABASE__URL than .env, and compose.yml's now comes before it, so LuxSwirl would start on another database. Move that line to environment: of luxswirl_server there, or to .env. Nothing was changed"
fi

# ── the new version's images, and a backup before an upgrade ─────────────────
# The TimescaleDB in the database, asked before a newer image is here. compose.yml's own updates
# it as it starts on one.
timescale_has=
if [ -n "$was" ] && [ -z "$own_database" ]; then
  case "$(value DATABASE__URL)" in *@timescaledb[:/]*)
    ./database.sh start >/dev/null 2>&1 || :
    # shellcheck disable=SC2016  # for the container's shell
    timescale_has=$(docker compose exec -T -e PGOPTIONS="-c search_path=pg_catalog,pg_temp" timescaledb sh -c 'PGPASSWORD=$POSTGRES_PASSWORD exec psql -X -U luxswirl -d luxswirl -tAc "$1"' sh "SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'" 2>/dev/null </dev/null) || timescale_has=;;
  esac
fi
# Until the database is migrated, .env goes on naming the version that runs.
export TAG=$version
docker compose pull --quiet --ignore-pull-failures 2>/dev/null || :
server=$(image SERVER_IMAGE luxswirl-backend)
agent=$(image AGENT_IMAGE luxswirl-agent)
docker image inspect "$server" >/dev/null 2>&1 || die "could not pull $server"
docker image inspect "$agent" >/dev/null 2>&1 || die "could not pull $agent"
# Whether the database has to move to a newer PostgreSQL, and can. It refuses here, with nothing changed.
to_move=$(./database.sh check)
moves() { case "$to_move" in *"It is moved with all it holds"*) return 0;; esac; return 1; }
[ -z "$to_move" ] || say "$to_move"
# A backup of compose.yml's own database, the one backup.sh is for (its own_database), after what is said.
# The server's address is as compose has it: .env's, or an override's.
back_up() {
  case "$(server_url)" in
    ''|*@timescaledb[:/]*) say "$1 First, a backup:"; ./backup.sh;;
    *) say "$1 The server's database is one of your own (DATABASE__URL): it is neither moved nor backed up here. Be sure to have a backup of it (docs/deployment/server.md, \"A database on another machine\")";;
  esac
  BACKED_UP=1
}
if [ -n "$was" ] && [ "$was" != "$version" ]; then back_up "Upgrading from $was to $version."; fi
# Before a move, and before the database starts on an image with a newer TimescaleDB, a backup is
# made, unless this run made one, or volume.sh has a copy (BACKED_UP).
timescale_new=
if [ -n "$was" ]; then
  # shellcheck disable=SC2016  # for the container's shell
  timescale_new=$(docker run "${once[@]}" --network none --entrypoint sh "$(docker compose config --images timescaledb)" -c 'sed -n "s/^default_version = .\(.*\).$/\1/p" "$(pg_config --sharedir)/extension/timescaledb.control"' 2>/dev/null) || timescale_new=
  if [ -z "${BACKED_UP:-}" ]; then
    if moves; then back_up "The database is to be moved."
    elif [ -n "$timescale_has" ] && [ -n "$timescale_new" ] && [ "$timescale_has" != "$timescale_new" ]; then
      back_up "TimescaleDB in the database is to be updated."
    fi
  fi
fi

# ── the front's certificate and site ─────────────────────────────────────────
# Which certificate setup made, and for what name: one put in its place is not setup's to remake.
made() { cksum < "$ssl/fullchain.pem"; printf '%s\n' "$1"; }
if [ "$ssl" = ./nginx/ssl ] && { [ ! -f "$ssl/fullchain.pem" ] || \
  { [ -f "$ssl/self-signed" ] && [ "$(cat "$ssl/self-signed")" != "$(made "$domain")" ] && [ "$(head -n 1 "$ssl/self-signed")" = "$(cksum < "$ssl/fullchain.pem")" ]; }; }; then
  mkdir -p "$ssl"
  # Made by the server's image, so the host needs no openssl.
  docker run "${once[@]}" -i --network none --entrypoint python "$server" -I - "$domain" > "$ssl/both.pem" <<'PY'
import datetime
import ipaddress
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

domain = sys.argv[1]
key = ec.generate_private_key(ec.SECP256R1())
name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domain[:64])])
try:
    alternative = x509.IPAddress(ipaddress.ip_address(domain))
except ValueError:
    alternative = x509.DNSName(domain)
now = datetime.datetime.now(datetime.UTC)
certificate = (
    x509.CertificateBuilder()
    .subject_name(name)
    .issuer_name(name)
    .public_key(key.public_key())
    .serial_number(x509.random_serial_number())
    .not_valid_before(now - datetime.timedelta(days=1))
    .not_valid_after(now + datetime.timedelta(days=3650))
    .add_extension(x509.SubjectAlternativeName([alternative]), critical=False)
    .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
    .sign(key, hashes.SHA256())
)
private = key.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
)
sys.stdout.write(certificate.public_bytes(serialization.Encoding.PEM).decode())
sys.stdout.write(private.decode())
PY
  sed -n '/BEGIN CERTIFICATE/,/END CERTIFICATE/p' "$ssl/both.pem" > "$ssl/fullchain.pem"
  sed -n '/BEGIN PRIVATE KEY/,/END PRIVATE KEY/p' "$ssl/both.pem" > "$ssl/privkey.pem"
  rm -f "$ssl/both.pem"
  made "$domain" > "$ssl/self-signed"
fi
[ -r "$ssl/fullchain.pem" ] && [ -r "$ssl/privkey.pem" ] || die "$ssl must hold fullchain.pem and privkey.pem, and this user must be able to read them (try sudo)"
mkdir -p nginx/conf.d
[ -f nginx/conf.d/luxswirl.conf ] || cp nginx/luxswirl.conf.example nginx/conf.d/luxswirl.conf
# A site that sends the server `Host $host` leaves out the port a client asked for, and so do the
# links an assistant is given. One that differs from the template in that line alone gets it, its
# comments kept; one with directives of the operator's own is left, and told of at the end.
directives() { sed 's/#.*//' "$1" | tr -s '[:space:]' ' ' | sed 's/^ *//; s/ *$//'; }
portless= with_port='$host$is_request_port$request_port'
site=$(directives nginx/conf.d/luxswirl.conf)
if [ "$site" = "$(directives nginx/luxswirl.conf.example | sed "s/ Host $with_port;/ Host \$host;/")" ]; then
  site=$(sed "/^[[:space:]]*#/!s/\(proxy_set_header[[:space:]]*Host[[:space:]]*\)\$host;/\1$with_port;/" nginx/conf.d/luxswirl.conf)
  printf '%s\n' "$site" > nginx/conf.d/luxswirl.conf
else
  # The server's own line stands before its locations, each of which may send a host of its own.
  case "${site%% location *}" in
    *" proxy_set_header Host \$host;"*) portless=1;;
    *" Host $with_port;"*|*" Host \$http_host;"*) ;;
    *) case "$site" in *" Host \$host;"*) portless=1;; esac;;
  esac
fi
# The front's workers read these as another user. The key stays private: nginx reads it as root.
chmod 755 nginx nginx/conf.d; chmod 644 nginx/conf.d/luxswirl.conf nginx/nginx.conf nginx/proxy.conf.template

# The agent runs as uid 1000 and keeps its credentials here. Docker would make the directory
# root's, and the agent could not write to it.
data="data/$(value DATA_DIR)"; data="${data%/}/agent"
mkdir -p "$data"
if [ -z "$(find "$data" -prune -user 1000)" ]; then
  docker run "${once[@]}" --network none --user 0 --cap-drop ALL --cap-add CHOWN --entrypoint chown \
    -v "$PWD/$data:/data" "$agent" 1000:1000 /data
fi

# ── the network nginx reaches the server on ──────────────────────────────────
# The server believes the front alone about a client's address, so the front sits at a fixed one
# (compose.yml, FORWARDED_ALLOW_IPS), and behind a proxy the server does too
# (nginx/proxy.conf.template). That takes a range of the network's own: one Docker finds free.
network="${project}_luxswirl-front"
subnet_of() { docker network inspect "$1" --format '{{(index .IPAM.Config 0).Subnet}}' 2>/dev/null; }
# Gives the front and the server their addresses in a range, for compose.
addresses() {
  local base=${1%/*} front_at=10 server_at=20
  [ "${1#*/}" -le 28 ] || die "the network nginx reaches the server on needs a range of /28 or larger, not $1: FRONT_SUBNET in .env, or Docker's default-address-pools"
  export FRONT_SUBNET=$1 FRONT_IP_RANGE=
  if [ "${1#*/}" -le 24 ]; then
    # Docker gives other containers the upper half, so none takes either address.
    FRONT_IP_RANGE=${base%.*}.128/25
  else
    # A small range: Docker gives addresses from its start, and only these two ask for one.
    server_at=$((${base##*.} + 10)) front_at=$((${base##*.} + 11))
  fi
  export FRONT_NGINX_ADDRESS=${base%.*}.$front_at FRONT_SERVER_ADDRESS=
  # With the published front the server's own is left to Docker, so a one-off `docker compose run`
  # of it never asks for the address the running one holds.
  if [ "$front" = nginx_proxy ] || [ -n "$(value FRONT_SERVER_ADDRESS)" ]; then FRONT_SERVER_ADDRESS=${base%.*}.$server_at; fi
}
# The first range Docker has free, or, given a number, the one that many further on. Docker gives a
# range that is let go to the next that asks, so installs that start together are all given the first.
take_free_range() {
  local more=${1:-0} probe probes= free said
  while :; do
    probe="luxswirl-front-range-$(random_hex 4)"
    if ! said=$(docker network create --label "luxswirl.project=$project" "$probe" 2>&1); then
      [ -n "$probes" ] || die "Docker has no range left for a network: $said"
      break
    fi
    probes+=" $probe"; free=$(subnet_of "$probe")
    [ "$more" -gt 0 ] || break
    more=$((more - 1))
  done
  # shellcheck disable=SC2086  # a list of names
  docker network rm $probes >/dev/null
  addresses "$free"
}
keep_addresses() {
  put FRONT_SUBNET "$FRONT_SUBNET"
  put FRONT_IP_RANGE "$FRONT_IP_RANGE"
  put FRONT_NGINX_ADDRESS "$FRONT_NGINX_ADDRESS"
  put FRONT_SERVER_ADDRESS "$FRONT_SERVER_ADDRESS"
}
# Another stack can be given the range before this network is made, or while this stack is down, so
# the network is made at once, and another range taken if it was.
make_network() {
  local try
  for try in 1 2 3 4 5 6; do
    [ "$try" = 1 ] || take_free_range "$((RANDOM % 8))"
    if message=$(docker compose up --no-start --no-deps luxswirl_server 2>&1); then
      [ "$try" = 1 ] || [ -z "$range" ] || say "The range in .env, $range, could not be had on this machine, so the network has $FRONT_SUBNET"
      keep_addresses
      return
    fi
  done
  die "could not make the network nginx reaches the server on: $message"
}
# Whether nginx could start on the settings in .env, beside whatever runs: the front as compose.yml
# and an override of the operator's define it, on the network as it is, at any address. The
# server's name is given one, since the server may be down. Only nginx's own refusal counts.
try_front() {
  local out
  cat > "$trial" <<EOF
services:
  $front:
    extra_hosts: ["luxswirl_server:192.0.2.20"]
    networks:
      luxswirl-front:
        ipv4_address: !reset null
networks:
  luxswirl-front: !override
    name: $network
    external: true
EOF
  out=$(COMPOSE_FILE="$(compose_files):$trial" COMPOSE_PATH_SEPARATOR=: PROXY_ADDRESS='' docker compose run "${once[@]}" -T --no-deps "$front" nginx -t 2>&1 </dev/null) || :
  rm -f "$trial"
  case "$out" in *'[emerg]'*) ;; *) return 0;; esac
  printf '%s\n' "$out" | grep emerg
  case "$out" in *"host not found"*) say "A container that nginx's site names has to be on nginx's own network: docker network connect $network <name>";; esac
  return 1
}
has=$(subnet_of "$network" || :)
range=$(value FRONT_SUBNET)
replaced=
if [ -n "$range" ]; then
  chosen=$(value FRONT_NGINX_ADDRESS); server_chosen=$(value FRONT_SERVER_ADDRESS); given_range=$(value FRONT_IP_RANGE)
  addresses "$range"
  # What .env says already stays, where it is in the range .env has now.
  if [ "$has" = "$range" ] || { [ -n "$given_range" ] && within "$given_range" "$range"; }; then FRONT_IP_RANGE=$given_range; fi
  if [ -n "$server_chosen" ] && within "$server_chosen" "$range"; then FRONT_SERVER_ADDRESS=$server_chosen; fi
  [ "$FRONT_NGINX_ADDRESS" != "$FRONT_SERVER_ADDRESS" ] || FRONT_NGINX_ADDRESS=${FRONT_NGINX_ADDRESS%.*}.$((${FRONT_NGINX_ADDRESS##*.} + 1))
  if [ -n "$chosen" ] && within "$chosen" "$range"; then FRONT_NGINX_ADDRESS=$chosen; fi
elif [ -n "$has" ]; then
  # One Docker chose the range of: it is this network's own, so it is asked for again.
  addresses "$has"
else
  take_free_range
fi
if [ -z "$has" ]; then make_network
elif [ "$has" = "$range" ]; then keep_addresses
else
  # A network's range is fixed when it is made, so this one is made again, and LuxSwirl is down
  # until the end of this run. nginx's files are tried first, while it still runs. Containers of
  # the operator's own that are on the network (nginx's site may name one) are put back on it.
  suffix=${STACK_SUFFIX:-$(value STACK_SUFFIX)}
  guests=$(docker ps -a --filter "network=$network" --format '{{.Names}}' | grep -vx -e "luxswirl_server$suffix" -e "luxswirl_nginx$suffix" -e '' || :)
  if ! message=$(try_front); then
    [ -z "$before" ] || cat "$before" > .env
    die "nginx could not start again on its files and settings as they are now, so LuxSwirl was left as it was. Correct this, then run setup again:
$message"
  fi
  say "Making the network $network again, with fixed addresses"
  docker compose --profile nginx --profile proxy rm -sf luxswirl_server nginx nginx_proxy >/dev/null 2>&1 || :
  joined=
  for other in $guests; do
    joined+="$(docker inspect --format "{{range (index .NetworkSettings.Networks \"$network\").Aliases}}--alias {{.}} {{end}}" "$other") $network $other"$'\n'
    docker network disconnect "$network" "$other"
  done
  message=$(docker network rm "$network" 2>&1) || die "could not remove the network $network. Correct this, then run setup again: $message"
  replaced=1
  make_network
  while read -r other; do
    # shellcheck disable=SC2086  # options and their values
    [ -z "$other" ] || docker network connect $other || say "Could not put a container back on the network: docker network connect $other"
  done <<< "$joined"
fi

# Starts the front .env names, in place of whichever runs, and waits until it listens: "started"
# is not listening yet, and the address printed below should answer. Fails with nginx's reason.
start_front() {
  local front=nginx other=nginx_proxy listen=9000 old message want
  ! has_profile proxy || { front=nginx_proxy; other=nginx; listen=443; }
  # nginx judges its whole configuration, certificate and site included, before the front that
  # runs is touched.
  message=$(PROXY_ADDRESS='' FRONT_NGINX_ADDRESS=$(spare) docker compose run "${once[@]}" -T --no-deps "$front" nginx -t 2>&1 </dev/null) || { printf '%s\n' "$message" | grep -E 'emerg|rror' || printf '%s\n' "$message"; return 1; }
  # A port the running front has not got is tried first, while that front still runs.
  want=$(value HTTP_PORT)
  if [ "$front" = nginx ] && ! docker compose --profile nginx port nginx 9000 2>/dev/null | grep -q ":${want##*:}\$"; then
    message=$(docker run "${once[@]}" -p "$want:9000" --entrypoint true nginx:1.31-alpine 2>&1) || { printf 'cannot listen on %s: %s\n' "$want" "$(printf '%s\n' "$message" | tail -n 1)"; return 1; }
  fi
  # The two fronts share a container name.
  old=$(docker compose --profile nginx --profile proxy ps -aq "$other" 2>/dev/null || :)
  [ -z "$old" ] || docker rm -f "$old" >/dev/null
  # Made again each time: nginx reads its configuration, and the server's address, once.
  message=$(docker compose up -d --force-recreate --no-deps "$front" 2>&1) || { printf '%s\n' "$message" | tail -n 2; return 1; }
  for _ in $(seq 1 30); do
    if docker compose exec -T "$front" nc -z 127.0.0.1 "$listen" >/dev/null 2>&1 </dev/null; then return 0; fi
    sleep 1
  done
  docker compose logs --tail 20 "$front" 2>&1
  return 1
}

# ── the role the server signs in to the database as ──────────────────────────
# DATABASE__URL is the database's superuser, who makes the server a role that is none and hands it
# LuxSwirl's tables (alembic/env.py). An address of the operator's own is left as it is.
app_url=$(value DATABASE__APP_URL)
if [ -z "$app_url" ] && [ -z "$own_database" ]; then
  superuser=$(value DATABASE__URL)
  case "${superuser%%\?*}" in
    postgresql+asyncpg://luxswirl:*@timescaledb:5432/luxswirl|postgresql+asyncpg://luxswirl:*@timescaledb/luxswirl)
      app_url="postgresql+asyncpg://luxswirl_app:$(random_hex 24)@${superuser##*@}";;
  esac
fi
# In .env only once the role is there: compose would start the server as one the database has not got.
[ -z "$app_url" ] || export DATABASE__APP_URL=$app_url
keep_role() { [ -z "$app_url" ] || put DATABASE__APP_URL "$app_url"; }

# ── migrate, then start ──────────────────────────────────────────────────────
# In the server's own container, so with all an override gives it: an address, a host, a network, a
# certificate, a key. The superuser's address is this one run's. With no fixed address of its own:
# the running server has it, on an upgrade.
migrate() {
  FRONT_SERVER_ADDRESS='' DATABASE__SUPERUSER_URL=$(value DATABASE__URL) DATABASE__APP_URL=$app_url docker compose run "${once[@]}" \
    -e DATABASE__SUPERUSER_URL -e DATABASE__APP_URL luxswirl_server alembic -c /app/alembic.ini upgrade head 2>&1
}
# Hands on what it reads, and shows of it, as file 3, what takes minutes with nothing else to see:
# that the run waits, and each table of results that it converts. The lines are of alembic/env.py,
# app/db/migration_locks.py and app/services/core/hypertable_core_service.py.
tell_of_a_wait() {
  local line
  while IFS= read -r line || [ -n "$line" ]; do
    printf '%s\n' "$line"
    case "$line" in
      *"Another run migrates this database"*|*"another migration of this database is running"*)
        say "Another run migrates the database. Waiting for its end, 5 minutes at most" >&3;;
      *"Converting "*" for TimescaleDB"*)
        line=${line#*Converting }
        say "Converting the table ${line%% for TimescaleDB*} for TimescaleDB, a minute for a million results or longer. No result is stored meanwhile: the agents keep theirs, and send them afterwards" >&3;;
    esac
  done
}
# Whether the server has to start again though it is the same one: it makes the figures that the pages
# read as it starts, and the tables they are of were converted beside it (alembic/env.py).
needs_a_start() {
  case "$1" in *"The server makes the figures of the converted tables"*) return 0;; esac
  return 1
}
# What a run that failed left. Where the database was moved first, that goes with the new one, which
# go_back takes away. Else by its exit status: 3 is of one that did no migration, 4 of one that did
# some, 6 of one that found a newer release's database (alembic/env.py). Any other is of a run that
# cannot know, since the database went away as a migration was committed, that ended before it could
# say, or that never began.
left_by() {
  if moves; then
    say "the database could not be migrated once it was moved. It goes back to the PostgreSQL it was on, as it was before this run, and the version that ran before is still the one in .env. Correct this, then run setup again, which moves it again:"
    return
  fi
  case "$1" in
    3) say "the database was not migrated. This run did no migration, and the version that ran before is still the one in .env. Correct this, then run setup again:";;
    6) say "a newer release migrated this database, and this one cannot run setup on it. This run did no migration, and the version that ran before is still the one in .env. Upgrade to the newer release again, or go back as docs/deployment/installation.md, Rollback, says:";;
    4) say "the database could not be migrated, and the version that ran before is still the one in .env. The steps that were done stay, and that version may not start again on them: correct this, then run setup again to go on from there:";;
    *) say "the database was not migrated, and it cannot be told from here whether a step of it was done: the run ended before it could say so. The version that ran before is still the one in .env. See whether it still runs (docker compose ps) and what ended the run, below. Correct that, then run setup again, which does what is left:";;
  esac
}
# Until the new version starts, whatever ends this run puts back what ran before: the database, where
# it was moved, and the server, which is still there unless its network was made again.
put_back() {
  # The version that ran knows no role that is not in .env.
  [ -n "$(value DATABASE__APP_URL)" ] || unset DATABASE__APP_URL
  ./database.sh back --hold="$this_run"
  if [ -n "$replaced" ] && [ -n "$was" ]; then
    TAG=$was docker compose up -d --no-deps --wait --wait-timeout 180 luxswirl_server >/dev/null 2>&1 && TAG=$was start_front >/dev/null
  fi
}
go_back() {
  local status=$?
  trap - EXIT
  trap '' HUP INT TERM PIPE
  set +e
  # In a process group of its own, so that neither a second Ctrl-C nor the end of this terminal
  # stops it: docker heeds both, whatever is ignored here.
  set -m
  put_back </dev/null &
  set +m
  wait "$!"
  tidy "$status"
  rm -f "$trial" ${before:+"$before"}
  exit "$status"
}
# By this, `back` knows a move of this run's from one that LuxSwirl may have run on since.
this_run="$$-$(random_hex 8)"
trap go_back EXIT
./database.sh move --hold="$this_run"
# TimescaleDB is brought to its image's version as the database starts on it. The older LuxSwirl goes
# on running on that, where the database was not moved.
if [ -n "$was" ]; then
  if [ -n "$timescale_has" ] && [ -n "$timescale_new" ] && [ "$timescale_has" != "$timescale_new" ]; then say "Updating TimescaleDB from $timescale_has to $timescale_new"; fi
  message=$(docker compose up -d --wait --wait-timeout 180 timescaledb 2>&1) || die "the database did not start (docker compose logs timescaledb), and nothing was upgraded:
$(printf '%s\n' "$message" | tail -n 5)"
fi
say "Preparing the database"
status=0
{ message=$(migrate | tell_of_a_wait) || status=$?; } 3>&1
[ "$status" = 0 ] || die "$(left_by "$status")
$(printf '%s\n' "$message" | tail -n 20)"
# From here on the new version writes to it, so there is no way back (database.sh, back).
# shellcheck disable=SC2016  # for the container's shell
docker compose exec -T timescaledb sh -c 'rm -f "$PGDATA/held" && sync' </dev/null
trap ended EXIT
keep_role
put TAG "$version"
say "Starting LuxSwirl $version"
again=
! needs_a_start "$message" || again=1
docker compose up -d --wait --wait-timeout 180 ${again:+--force-recreate} luxswirl_server
if ! message=$(start_front); then
  if [ -z "$before" ]; then
    die "nginx could not start. Correct this, then run setup again with the right options:
$message"
  fi
  if cmp -s .env "$before"; then
    # Nothing here was changed: its own files were. The front that ran is still there unless
    # it was the port or address that failed.
    die "nginx could not start on its files or settings as they are now. Correct this, then run setup again:
$message"
  fi
  cat "$before" > .env
  put TAG "$version"
  keep_role
  keep_addresses
  docker compose up -d --wait --wait-timeout 180 luxswirl_server >/dev/null 2>&1 || :
  again=$(start_front) || die "nginx could not start on the new settings, nor on the ones before them, which are back in .env:
$message
$again"
  die "nginx could not start on the new settings, so the ones before them are back, and LuxSwirl runs on those:
$message"
fi
if has_profile proxy && [ -z "$(value PROXY_ADDRESS)" ]; then
  # Docker picks an address again at each start, and could pick the proxy's while that is down.
  # So the one it picked is kept.
  picked=$(docker inspect --format "{{(index .NetworkSettings.Networks \"$(value PROXY_NETWORK)\").IPAddress}}" "$(docker compose ps -q nginx_proxy)")
  if [ "$picked" = "$(value PROXY_FROM)" ]; then
    docker compose rm -sf nginx_proxy >/dev/null 2>&1
    die "nothing holds the proxy's address, $picked, so Docker gave it to LuxSwirl. Start your proxy, or give LuxSwirl another: --proxy-address"
  fi
  put PROXY_ADDRESS "$picked"
  # Some Docker versions pin no address on a network made without a range of its own.
  start_front >/dev/null || { put PROXY_ADDRESS ""; message=$(start_front) || die "nginx could not start: $message"; }
fi
[ -z "$(value LUXSWIRL_AUTH_KEY)" ] || start_agent
# A site that takes the client's address from a proxy on this host names the gateway that proxy
# arrives from (docs/guides/nginx-ssl.md): the front network's, which is another after its range is.
# On a loopback port every client arrives from there, so a site that names only others is out of date.
gateway_of() { docker network inspect "$1" --format '{{(index .IPAM.Config 0).Gateway}}' 2>/dev/null; }
if [ "$front" = nginx ] && gateway=$(gateway_of "$network"); then
  trusted=$(sed 's/#.*//' nginx/conf.d/luxswirl.conf | tr ';{}' '\n\n\n' | sed -nE "s/^[[:space:]]*set_real_ip_from[[:space:]]+[\"']?([0-9]+\.[0-9]+\.[0-9]+\.[0-9]+(\/[0-9]+)?)[\"']?[[:space:]]*\$/\1/p")
  stale=
  case "$(value HTTP_PORT)" in 127.*) stale=$trusted;; esac
  other_gateway=$(gateway_of "${project}_luxswirl-network" || :)
  for address in $trusted; do
    if [ -n "$other_gateway" ] && within "$other_gateway" "$address"; then stale=$trusted; fi
  done
  for address in $trusted; do
    if within "$gateway" "$address"; then stale=; fi
  done
  [ -z "$stale" ] || say "" "nginx/conf.d/luxswirl.conf takes a client's address from $(printf '%s' "$stale" | tr '\n' ' '), and a proxy on this machine arrives from $gateway. Until a set_real_ip_from line names that, LuxSwirl sees everybody as one client. Change it, then: docker exec $(docker compose ps --format '{{.Name}}' nginx) nginx -s reload"
fi

# On a loopback port, or 443, the address people open names no port of this front's.
if [ "$front" = nginx ] && [ -n "$portless" ]; then
  case "$(value HTTP_PORT)" in
    127.*|'[::1]:'*|443|*:443) ;;
    *) say "" "nginx/conf.d/luxswirl.conf has directives of your own, so setup left it as it is. It gives the server the address people open without its port, and so the links an assistant is given over MCP open nothing. Write proxy_set_header Host $with_port; in place of proxy_set_header Host \$host; then: docker exec $(docker compose ps --format '{{.Name}}' nginx) nginx -s reload";;
  esac
fi

say "" "LuxSwirl $version is running: $url"
[ ! -f "$ssl/self-signed" ] || [ "$(cat "$ssl/self-signed")" != "$(made "$domain")" ] || say "Its certificate is self-signed, so your browser warns once. To use your own, see docs/guides/nginx-ssl.md."
# /setup answers only while there is no user, whatever run of this script started the server.
if docker compose exec -T luxswirl_server python -I -c 'import sys, urllib.request as r; r.urlopen(r.Request("http://127.0.0.1:9000/setup", headers={"Host": sys.argv[1]}))' "$domain" >/dev/null 2>&1 </dev/null; then
  token=$(docker compose logs --no-log-prefix luxswirl_server 2>/dev/null | sed -n 's/.*enter the token \([A-Za-z0-9_-]*\).*/\1/p' | tail -n 1)
  if [ -n "$token" ]; then say "Open it and create your admin account with this one-time setup token: $token"
  else
    say "Open it and create your admin account with the one-time setup token. The server's log does not show it: that line is a warning, and the log levels set in .env leave it out. This prints it:"
    say "  docker compose exec luxswirl_server sh -c 'cat /tmp/admin-setup-token; echo'"
  fi
fi
