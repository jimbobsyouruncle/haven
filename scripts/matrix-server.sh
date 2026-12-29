#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/matrix-server.sh
# PURPOSE (plain English):
#   The owner's switch for the private Matrix server (ADR-0015, #629). Run as
#   root on the host. Matrix stays off until `enable` is run.
#
#     sudo ./scripts/matrix-server.sh enable         turn it on (asks for the name)
#     sudo ./scripts/matrix-server.sh status
#     sudo ./scripts/matrix-server.sh disable        turn it off, keep the data
#
#   Accounts are managed with scripts/matrix-admin.py (#645), and those of persona
#   profiles with scripts/persona-matrix.py (#631).
#
#   Used by Haven itself:
#     start     the boot unit: unlock the directory and start the container
#     prepare   install.sh: refresh the config and print its hash
#     facts, register-admin   matrix-admin.py
#
#   Every step can be run again after an interruption. Nothing here deletes
#   data or a key, or changes the server name or the signing key.
#
#   Layout inside the encrypted directory <HAVEN_DATA_DIR>/matrix-server:
#     config/   root-owned, mounted read-only at /config
#     synapse/  the only writable mount, at /data (database and media)
#
# Secrets are never printed, never in arguments or the environment, and the
# account password is never written to a file. Do not add `set -x`.
# ---------------------------------------------------------------------------
set -euo pipefail
export LC_ALL=C
umask 077

APP_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
die()  { printf 'matrix-server: %s\n' "$*" >&2; exit 1; }
note() { printf 'matrix-server: %s\n' "$*" >&2; }

# Test seams, honoured only with HAVEN_MATRIX_TEST=1: no root needed (files
# then stay the caller's), and the key tool, installer and terminal are stubs.
TEST=0
[[ "${HAVEN_MATRIX_TEST:-}" == 1 ]] && TEST=1
(( TEST || EUID == 0 )) || die "run as root."

# shellcheck source=scripts/lib/haven-env.sh
source "$APP_DIR/scripts/lib/haven-env.sh"
# shellcheck source=scripts/lib/userns-base.sh
source "$APP_DIR/scripts/lib/userns-base.sh"
# shellcheck source=scripts/lib/matrix.sh
source "$APP_DIR/scripts/lib/matrix.sh"

KEYS=(python3 -IB "$APP_DIR/scripts/persona-keys.py")
INSTALL=("$APP_DIR/install.sh" --non-interactive)
TTY=/dev/tty
LOCKS=(/run/lock/hybrid-ai-deploy.lock /run/lock/haven-deploy.lock)
MARKER=/etc/haven/persona-encryption
CONTAINER=haven-synapse
MIN_FREE_KB=$((5 * 1024 * 1024))
if (( TEST )); then
  KEYS=("${HAVEN_MATRIX_KEYS:?}")
  INSTALL=("${HAVEN_MATRIX_INSTALL:?}")
  TTY="${HAVEN_MATRIX_TTY:-/dev/null}"
  MARKER="${HAVEN_MATRIX_MARKER:?}"
  LOCKS=("$HAVEN_MATRIX_STATE.lock")
fi

STATE="$(matrix_state_dir)"
DIR="$(matrix_data_dir "$HAVEN_DATA_DIR")"
CONFIG="$DIR/config"

# Who Synapse (user 991 in the container) is on the host.
synapse_id() {
  local base
  if (( TEST && EUID != 0 )); then id -u; return; fi
  base="$(haven_userns_base --file)" || die "the mapped-ID offset file is unsafe or invalid."
  printf '%s\n' "$((base + 991))"
}

own() {  # OWNER GROUP MODE PATH
  (( TEST && EUID != 0 )) || chown -- "$1:$2" "$4"
  chmod -- "$3" "$4"
}

# Replace FILE with stdin, atomically, readable by Synapse and writable by root.
put() {  # FILE
  local file="$1" new gid
  gid="$(synapse_id)"
  new="$(mktemp "$(dirname -- "$file")/.new.XXXXXXXX")"
  cat > "$new"
  own root "$gid" 0640 "$new"
  mv -f -- "$new" "$file"
}

directory_state() { "${KEYS[@]}" service-status matrix "$DIR" || true; }

require_open_directory() {
  local state
  state="$(directory_state)"
  [[ "$state" == encrypted ]] ||
    die "the Matrix directory is ${state:-unreadable}, not unlocked. Nothing was started."
}

# True while registration.yaml holds anything but {}.
secret_left() { [[ -f "$CONFIG/registration.yaml" && "$(cat -- "$CONFIG/registration.yaml")" != '{}' ]]; }

clear_secret() { printf '{}\n' | put "$CONFIG/registration.yaml"; }

# Write the config from this release. Secrets and the signing key are made
# once and then left alone.
render() {
  local name gid
  name="$(matrix_server_name)"
  [[ -n "$name" ]] || die "no server name is recorded."
  gid="$(synapse_id)"
  mkdir -p -- "$CONFIG/modules" "$DIR/synapse/media" "$DIR/synapse/tmp"
  own root root 0700 "$DIR"
  own root "$gid" 0750 "$CONFIG"
  own root "$gid" 0750 "$CONFIG/modules"
  own "$gid" "$gid" 0700 "$DIR/synapse"
  own "$gid" "$gid" 0700 "$DIR/synapse/media"
  own "$gid" "$gid" 0700 "$DIR/synapse/tmp"

  local config
  config="$(python3 -IB "$APP_DIR/matrix/render_config.py" "$name")" || die "could not render the config."
  printf '%s\n' "$config" | put "$CONFIG/homeserver.yaml"
  put "$CONFIG/log.yaml" < "$APP_DIR/matrix/log.yaml"
  put "$CONFIG/modules/haven_guard.py" < "$APP_DIR/matrix/synapse/haven_guard.py"
  if [[ ! -s "$CONFIG/secrets.yaml" ]]; then
    python3 -IB -c 'import json, secrets
print(json.dumps({k: secrets.token_urlsafe(48) for k in ("macaroon_secret_key", "form_secret")}))' |
      put "$CONFIG/secrets.yaml"
  fi
  if [[ ! -s "$CONFIG/signing.key" ]]; then
    [[ ! -e "$DIR/synapse/homeserver.db" ]] ||
      die "the signing key is missing but the server has data. A new key is never made."
    python3 -IB -c 'import base64, os, secrets
print("ed25519 a_%s %s" % (secrets.token_hex(2), base64.b64encode(os.urandom(32)).decode().rstrip("=")))' |
      put "$CONFIG/signing.key"
  fi
  clear_secret
}

config_hash() {
  cat -- "$CONFIG/homeserver.yaml" "$CONFIG/log.yaml" "$CONFIG/modules/haven_guard.py" |
    sha256sum | cut -d' ' -f1
}

deploy_lock() {
  local file fd
  for file in "${LOCKS[@]}"; do
    exec {fd}>>"$file"
    flock -n "$fd" || die "a deploy is running. Wait for it to finish, then run this again."
  done
}

wait_healthy() {
  local i
  for (( i = 0; i < 90; i++ )); do
    if docker exec "$CONTAINER" curl -fsS -m 3 http://127.0.0.1:8008/health >/dev/null 2>&1; then
      return 0
    fi
    sleep "${HAVEN_MATRIX_WAIT:-2}"
  done
  return 1
}

check_requirements() {
  local enabled validation
  enabled="$(_haven_file_get "$HAVEN_STACK_ENV_FILE" TLS_ENABLED)"
  validation="$(_haven_file_get "$HAVEN_STACK_ENV_FILE" TLS_VALIDATION)"
  DOMAIN="$(_haven_file_get "$HAVEN_STACK_ENV_FILE" TLS_DOMAIN)"
  [[ "${enabled,,}" =~ ^(1|yes|true)$ && "${validation:-dns}" == dns && -n "$DOMAIN" ]] ||
    die "Matrix needs HTTPS with DNS validation (TLS_ENABLED=yes, TLS_VALIDATION=dns, TLS_DOMAIN)."
  python3 -IB "$APP_DIR/matrix/render_config.py" "$DOMAIN" >/dev/null ||
    die "TLS_DOMAIN cannot be a Matrix server name."
  matrix_domain_conflict "$DOMAIN" &&
    die "the server name is $(matrix_server_name) for good, but TLS_DOMAIN is ${DOMAIN}. Set it back."
  if [[ ! -f "$MARKER" || -L "$MARKER" ]] || ! "${KEYS[@]}" device >/dev/null 2>&1; then
    die "persona encryption is not set up on this host (${MARKER} and the device key)."
  fi
  local free
  free="$(df -Pk -- "$HAVEN_DATA_DIR" | awk 'NR == 2 {print $4}')"
  (( free >= MIN_FREE_KB )) || die "less than 5 GiB free on the data filesystem."
}

cmd_enable() {
  local answer state
  deploy_lock
  check_requirements
  printf '%s\n' "Matrix server name: ${DOMAIN}" \
    "Accounts will look like @you:${DOMAIN}. This name can NEVER be changed." >&2
  printf 'Type the name to confirm: ' >&2
  IFS= read -r answer < "$TTY" || die "a terminal is needed."
  [[ "$answer" == "$DOMAIN" ]] || die "the name did not match. Nothing was changed."

  mkdir -p -- "$STATE"
  chmod 0755 -- "$STATE"
  if [[ -z "$(matrix_server_name)" ]]; then
    printf '%s\n' "$DOMAIN" > "$STATE/server-name.new"
    chmod 0644 -- "$STATE/server-name.new"
    mv -- "$STATE/server-name.new" "$STATE/server-name"
  fi
  [[ -e "$DIR" || -L "$DIR" ]] || mkdir -m 0700 -- "$DIR"
  state="$(directory_state)"
  case "$state" in
    absent|incomplete) "${KEYS[@]}" service-create matrix "$DIR" >&2 ;;
    locked)            "${KEYS[@]}" service-unlock matrix "$DIR" >&2 ;;
    encrypted)         ;;
    *) die "the Matrix directory is ${state:-unreadable}. Nothing in it was changed." ;;
  esac
  require_open_directory
  render
  : > "$STATE/enabled"
  chmod 0644 -- "$STATE/enabled"
  note "enabled. Deploying so the server and its web address come up..."
  "${INSTALL[@]}" || die "the deploy failed. Matrix stays enabled; fix the cause and run enable again."
  wait_healthy || die "the server did not become healthy. Check: sudo docker logs ${CONTAINER}"
  note "running at https://matrix.${DOMAIN}. Next: sudo ./scripts/matrix-admin.py account-add NAME"
}

cmd_disable() {
  deploy_lock
  rm -f -- "$STATE/enabled"
  docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  if [[ "$(directory_state)" == encrypted ]] && secret_left; then clear_secret; fi
  note "off. The data, its key and the server name are kept."
  "${INSTALL[@]}" || die "the deploy failed. The server is stopped; run ./install.sh to remove its web address."
}

cmd_status() {
  local name
  name="$(matrix_server_name)"
  printf 'enabled: %s\n' "$(matrix_enabled && echo yes || echo no)"
  printf 'server name: %s\n' "${name:-not set}"
  printf 'directory: %s\n' "$(directory_state)"
  printf 'container: %s\n' "$(docker inspect -f '{{.State.Status}}' "$CONTAINER" 2>/dev/null || echo none)"
}

cmd_start() {
  matrix_enabled || return 0
  [[ "$(directory_state)" != locked ]] || "${KEYS[@]}" service-unlock matrix "$DIR"
  require_open_directory
  ! secret_left || clear_secret
  docker inspect "$CONTAINER" >/dev/null 2>&1 ||
    die "the container was left out of the last deploy. Run: sudo ${APP_DIR}/install.sh"
  # restart, not start: a running server may still hold the old config.
  docker restart "$CONTAINER" >/dev/null
}

cmd_prepare() {
  matrix_enabled || die "not enabled."
  require_open_directory
  # A crash during register-admin can leave the secret: render clears it, and a
  # server that read it must be restarted.
  local stale=0
  ! secret_left || stale=1
  render
  (( ! stale )) || docker restart "$CONTAINER" >/dev/null 2>&1 || true
  config_hash
}

# Runs inside the container: the secret stays there and the password arrives on
# stdin. Only fixed words or Matrix error codes are printed.
REGISTER='
import hashlib, hmac, json, sys, urllib.error, urllib.request
try:
    user, password = sys.stdin.read().split("\n")[:2]
    secret = json.load(open("/config/registration.yaml"))["registration_shared_secret"]
    url = "http://127.0.0.1:8008/_synapse/admin/v1/register"
    nonce = json.load(urllib.request.urlopen(url, timeout=30))["nonce"]
    message = b"\0".join(part.encode() for part in (nonce, user, password, "admin"))
    body = {"nonce": nonce, "username": user, "password": password, "admin": True,
            "mac": hmac.new(secret.encode(), message, hashlib.sha1).hexdigest(), "inhibit_login": True}
    request = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    urllib.request.urlopen(request, timeout=60)
except urllib.error.HTTPError as error:
    try:
        sys.exit("refused: " + str(json.load(error)["errcode"]))
    except (ValueError, KeyError):
        sys.exit("refused: HTTP %d" % error.code)
except Exception as error:
    sys.exit("failed: " + type(error).__name__)
'

REMOVE_SECRET=0
drop_secret() {
  trap '' INT TERM HUP
  (( REMOVE_SECRET )) || return 0
  REMOVE_SECRET=0
  if clear_secret && docker restart "$CONTAINER" >/dev/null 2>&1; then
    note "registration is closed again."
  else
    note "COULD NOT close registration. Run now: sudo ${APP_DIR}/scripts/matrix-server.sh start"
  fi
}

# The service account of matrix-admin.py, which keeps the password given on
# stdin. Opens registration for it and closes it again, whatever happens.
cmd_register_admin() {
  local password
  deploy_lock
  matrix_enabled || die "not enabled."
  require_open_directory
  IFS= read -r password || die "no password."
  (( ${#password} >= 32 )) || die "the password is too short."
  wait_healthy || die "the server is not running. Check: sudo docker logs ${CONTAINER}"

  trap drop_secret EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
  REMOVE_SECRET=1
  python3 -IB -c 'import json, secrets
print(json.dumps({"registration_shared_secret": secrets.token_urlsafe(48)}))' |
    put "$CONFIG/registration.yaml"
  docker restart "$CONTAINER" >/dev/null || die "could not restart the server."
  wait_healthy || die "the server did not come back."
  # printf is a shell builtin: the password appears in no process argument.
  printf '%s\n%s\n' haven-admin "$password" |
    docker exec -i "$CONTAINER" python -c "$REGISTER" || die "the account was not created."
  password=
  drop_secret
}

# For matrix-admin.py: fixed words, the server name and the data directory.
cmd_facts() {
  printf 'enabled=%s\n' "$(matrix_enabled && echo yes || echo no)"
  printf 'name=%s\n' "$(matrix_server_name)"
  printf 'directory=%s\n' "$(directory_state)"
  printf 'data=%s\n' "$DIR"
  printf 'health=%s\n' "$(docker inspect -f '{{.State.Health.Status}}' "$CONTAINER" 2>/dev/null || echo none)"
  printf 'registration=%s\n' "$(secret_left && echo open || echo closed)"
}

case "${1:-}" in
  enable)       cmd_enable ;;
  disable)      cmd_disable ;;
  status)       cmd_status ;;
  create-owner) die "replaced: sudo ./scripts/matrix-admin.py account-add NAME, then owner NAME." ;;
  start)        cmd_start ;;
  prepare)      cmd_prepare ;;
  facts)        cmd_facts ;;
  register-admin) cmd_register_admin ;;
  *) die "usage: matrix-server.sh enable|disable|status" ;;
esac
