#!/usr/bin/env bash
# Installs LuxSwirl with Docker Compose, and upgrades it: run it again after `git pull`.
#
#   ./setup.sh luxswirl.example.com       install, to be opened at https://luxswirl.example.com:9000
#   ./setup.sh                            install for this machine alone (localhost), or upgrade
#   ./setup.sh agent <registration key>   start the agent that comes with the server
#
# Options, at the first run:
#   --port 9443            the host port (default 9000); 127.0.0.1:9443 listens on that address alone
#   --ssl-dir DIR          a directory holding your fullchain.pem and privkey.pem
#                          (default: a self-signed certificate, made in nginx/ssl)
#   --proxy-network NAME   run behind your own proxy, with no host port: the Docker network it is on,
#   --proxy-from IP        its address there (the only peer LuxSwirl then answers), and
#   --proxy-address IP     the address LuxSwirl takes there (default: Docker picks one)
#
# Everything is kept in .env, with the secrets it generates. Nothing already in .env is changed
# but TAG, the version, on an upgrade. Keep .env: without SECURITY__FIELD_ENCRYPTION_KEY the
# database's stored credentials cannot be read.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
umask 077

say() { printf '%s\n' "$*"; }
die() { printf 'setup: %s\n' "$*" >&2; exit 1; }
usage() { sed -n '2,/^set -/p' "${BASH_SOURCE[0]}" | sed '$d; s/^# \{0,1\}//'; }

# A value of .env, "" when it is not there.
value() { [ -f .env ] || return 0; sed -n "s/^$1=//p" .env | tail -n 1; }
# Adds NAME=VALUE to .env unless .env already gives NAME a value.
keep() {
  [ -z "$(value "$1")" ] || return 0
  put "$1" "$2"
}
# Sets NAME=VALUE, in place where the line is there. The value goes through the environment, so
# no character in it is read as syntax.
put() {
  local tmp
  tmp=$(mktemp .env.XXXXXX)
  [ ! -f .env ] || NAME="$1" VALUE="$2" awk '
    index($0, ENVIRON["NAME"] "=") == 1 { if (!done) print ENVIRON["NAME"] "=" ENVIRON["VALUE"]; done = 1; next }
    { print }
    END { if (!done) print ENVIRON["NAME"] "=" ENVIRON["VALUE"] }' .env > "$tmp"
  [ -f .env ] || printf '%s=%s\n' "$1" "$2" > "$tmp"
  mv "$tmp" .env
}
# The image a service runs: NAME (SERVER_IMAGE, AGENT_IMAGE) or the published one, at TAG, as
# compose.yml resolves it.
image() {
  local name=${!1:-}
  [ -n "$name" ] || name=$(value "$1")
  printf '%s:%s\n' "${name:-ghcr.io/luxardolabs/$2}" "$(tag)"
}
tag() { [ -n "${TAG:-}" ] && printf '%s' "$TAG" || value TAG; }
random_hex() { od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'; }

command -v docker >/dev/null || die "Docker is not installed: https://docs.docker.com/engine/install/"
docker compose version >/dev/null 2>&1 || die "Docker Compose v2 is not installed: https://docs.docker.com/compose/install/"
docker info >/dev/null 2>&1 || die "Docker is not running, or this user may not use it (try sudo)"

# ── ./setup.sh agent <key> ───────────────────────────────────────────────────
if [ "${1:-}" = agent ]; then
  [ -n "$(value TAG)" ] || die "install the server first: ./setup.sh <domain>"
  key=${2:-}
  [ -n "$key" ] || die "give the registration key: Settings > Registration Keys > Create Key, then ./setup.sh agent <key>"
  case "$key" in *[!A-Za-z0-9_-]*) die "that is not a registration key: it holds letters, digits, - and _ alone";; esac
  put LUXSWIRL_AUTH_KEY "$key"
  docker compose up -d --no-deps luxswirl_agent
  say "" "The agent is starting. Approve it on the Agents page, then create your first check."
  exit 0
fi

# ── the options ──────────────────────────────────────────────────────────────
domain= port= ssl_dir= proxy_network= proxy_from= proxy_address=
while [ $# -gt 0 ]; do
  case "$1" in
    -h|--help) usage; exit 0;;
    --port|--ssl-dir|--proxy-network|--proxy-from|--proxy-address)
      [ -n "${2:-}" ] || die "$1 needs a value"
      name=${1#--}; printf -v "${name//-/_}" %s "$2"; shift 2;;
    -*) die "unknown option $1 (./setup.sh --help)";;
    *) [ -z "$domain" ] || die "one domain, not two: $domain and $1"; domain=$1; shift;;
  esac
done
case "$domain" in *[!A-Za-z0-9.-]*) die "give the name alone, with no https://, port or path: luxswirl.example.com";; esac
case "$port" in *[!0-9.:]*) die "--port is a port, or address:port";; esac
if [ -n "$proxy_network$proxy_from$proxy_address" ]; then
  [ -n "$proxy_network" ] && [ -n "$proxy_from" ] || die "behind a proxy, give both --proxy-network and --proxy-from"
  docker network inspect "$proxy_network" >/dev/null 2>&1 || die "there is no Docker network $proxy_network: start your proxy first"
fi

installed=$(value LUXSWIRL_DOMAIN)
if [ -n "$installed" ] && [ -n "$domain$port$ssl_dir$proxy_network" ] && [ "$domain$port$ssl_dir$proxy_network" != "$installed" ]; then
  die "already installed for $installed. To change it, edit .env, then run ./setup.sh with no options"
fi
if [ ! -f .env ] && [ -f .env.prod ]; then
  die "this checkout is set up by hand, in .env.prod. Upgrade it as docs/deployment/server.md says (\"Update Server\")"
fi
# A database keeps the password and the key it was made with. New ones would lock it.
if [ -z "$(value POSTGRES_PASSWORD)" ] || [ -z "$(value SECURITY__FIELD_ENCRYPTION_KEY)" ]; then
  volume="luxswirl_${VOLUME_PREFIX:-}db_data"
  ! docker volume inspect "$volume" >/dev/null 2>&1 || die "there is already a LuxSwirl database here (volume $volume), and .env has not got its POSTGRES_PASSWORD and SECURITY__FIELD_ENCRYPTION_KEY. Put its .env back. If you do not want that database, remove it yourself: docker volume rm $volume"
fi

# ── .env ─────────────────────────────────────────────────────────────────────
domain=${installed:-${domain:-localhost}}
version=${TAG:-$(cat VERSION)}
was=$(value TAG)
[ -f .env ] || printf '%s\n' "# LuxSwirl's settings, written by setup.sh. Keep this file, and keep it private." \
  "# .env.example says what each setting is, and lists the rest." > .env
keep LUXSWIRL_DOMAIN "$domain"
if [ -n "$proxy_network" ]; then
  keep COMPOSE_PROFILES proxy
  keep PROXY_NETWORK "$proxy_network"
  keep PROXY_FROM "$proxy_from"
  [ -z "$proxy_address" ] || keep PROXY_ADDRESS "$proxy_address"
elif [ "$(value COMPOSE_PROFILES)" != proxy ]; then
  keep COMPOSE_PROFILES nginx
  keep HTTP_PORT "${port:-${HTTP_PORT:-9000}}"
fi
keep NGINX_SSL_DIR "${ssl_dir:-./nginx/ssl}"
profile=$(value COMPOSE_PROFILES)
http_port=$(value HTTP_PORT)
url="https://$domain"
[ "$profile" = proxy ] || [ "${http_port##*:}" = 443 ] || url="$url:${http_port##*:}"
password=$(random_hex 24)
keep POSTGRES_PASSWORD "$password"
keep DATABASE__URL "postgresql+asyncpg://luxswirl:$(value POSTGRES_PASSWORD)@timescaledb:5432/luxswirl"
# A Fernet key: 32 random bytes in URL-safe base64.
keep SECURITY__FIELD_ENCRYPTION_KEY "$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '\n')"
# The names the server answers: the one people open, and the one its own agent uses.
keep ALLOWED_HOSTS "$domain,luxswirl_server"
keep SERVER__CORS_ORIGINS "[\"$url\"]"
keep SERVER__ENVIRONMENT production
# compose names the test suite's image too, and warns on every command when nothing does.
keep TEST_IMAGE unused

if [ -n "$was" ] && [ "$was" != "$version" ]; then
  say "Upgrading from $was to $version. First, a backup:"
  ./backup.sh
fi
put TAG "$version"

# ── the front's certificate and site ─────────────────────────────────────────
docker compose pull --quiet --ignore-pull-failures 2>/dev/null || :
server=$(image SERVER_IMAGE luxswirl-backend)
agent=$(image AGENT_IMAGE luxswirl-agent)
docker image inspect "$server" >/dev/null 2>&1 || die "could not pull $server"
docker image inspect "$agent" >/dev/null 2>&1 || die "could not pull $agent"

ssl=$(value NGINX_SSL_DIR)
if [ ! -f "$ssl/fullchain.pem" ] || [ ! -f "$ssl/privkey.pem" ]; then
  [ "$ssl" = ./nginx/ssl ] || die "$ssl must hold fullchain.pem and privkey.pem"
  mkdir -p "$ssl"
  # Made by the server's image, so the host needs no openssl.
  docker run --rm -i --network none --entrypoint python "$server" -I - "$domain" > "$ssl/both.pem" <<'PY'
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
fi
mkdir -p nginx/conf.d
[ -f nginx/conf.d/luxswirl.conf ] || sed "s/luxswirl\.example\.com/$domain/" nginx/luxswirl.conf.example > nginx/conf.d/luxswirl.conf
# The front's workers read these as another user. The key stays private: nginx reads it as root.
chmod 755 nginx nginx/conf.d; chmod 644 nginx/conf.d/luxswirl.conf nginx/nginx.conf nginx/proxy.conf.template

# The agent runs as uid 1000 and keeps its credentials here. Docker would make the directory
# root's, and the agent could not write to it.
data="data/$(value DATA_DIR)"; data="${data%/}/agent"
if [ ! -d "$data" ]; then
  mkdir -p "$data"
  docker run --rm --network none --user 0 --cap-drop ALL --cap-add CHOWN --entrypoint chown \
    -v "$PWD/$data:/data" "$agent" 1000:1000 /data
fi

# Behind a proxy, nginx reaches the server at a fixed address (nginx/proxy.conf.template), so
# their network needs a range of its own: one Docker finds free. Another stack can be given it
# before this one is made, so the network is made at once, and another range tried if it was.
if [ "$profile" = proxy ] && [ -z "$(value FRONT_SERVER_ADDRESS)" ]; then
  for try in 1 2 3 4 5; do
    probe="luxswirl-front-range-$(random_hex 4)"
    docker network create "$probe" >/dev/null
    range=$(docker network inspect "$probe" --format '{{(index .IPAM.Config 0).Subnet}}')
    docker network rm "$probe" >/dev/null
    base=${range%.*}
    # Docker gives other containers the upper half, so none takes the server's address.
    export FRONT_SUBNET=$range FRONT_IP_RANGE=$base.128/25 FRONT_SERVER_ADDRESS=$base.20
    if message=$(docker compose up --no-start --no-deps luxswirl_server 2>&1); then break; fi
    [ "$try" != 5 ] || die "could not make the network nginx reaches the server on: $message"
  done
  put FRONT_SUBNET "$FRONT_SUBNET"
  put FRONT_IP_RANGE "$FRONT_IP_RANGE"
  put FRONT_SERVER_ADDRESS "$FRONT_SERVER_ADDRESS"
fi

# ── migrate, then start ──────────────────────────────────────────────────────
say "Preparing the database"
# With no fixed address: the running server has it, on an upgrade.
FRONT_SERVER_ADDRESS='' docker compose run --rm luxswirl_server alembic -c /app/alembic.ini upgrade head >/dev/null
front=nginx; [ "$profile" = nginx ] || front=nginx_proxy
say "Starting LuxSwirl $version"
docker compose up -d --wait --wait-timeout 180 luxswirl_server
# Made again each time: nginx reads its configuration, and the server's address, once.
docker compose up -d --force-recreate --no-deps "$front"
# "Started" is not listening yet, and the address printed below should answer.
listen=9000; [ "$front" = nginx ] || listen=443
for try in $(seq 1 30); do
  if docker compose exec -T "$front" nc -z 127.0.0.1 "$listen" >/dev/null 2>&1 </dev/null; then break; fi
  [ "$try" != 30 ] || { docker compose logs --tail 20 "$front" >&2; die "nginx did not start: its log is above"; }
  sleep 1
done
[ -z "$(value LUXSWIRL_AUTH_KEY)" ] || docker compose up -d --no-deps luxswirl_agent

say "" "LuxSwirl $version is running: $url"
[ "$ssl" != ./nginx/ssl ] || say "Its certificate is self-signed, so your browser warns once. To use your own, see docs/guides/nginx-ssl.md."
token=$(docker compose logs --no-log-prefix luxswirl_server 2>/dev/null | sed -n 's/.*enter the token \([A-Za-z0-9_-]*\).*/\1/p' | tail -n 1)
if [ -n "$token" ] && [ -z "$was" ]; then
  say "Open it and create your admin account with this one-time setup token: $token"
fi
