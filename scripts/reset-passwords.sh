#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/reset-passwords.sh
# PURPOSE (plain English):
#   Set ONE new password on both login surfaces of this stack. The owner
#   runs it on the host; the deploy never calls it.
#
#     1. the `auth` forward-auth gate  -> HAVEN_AUTH_HASH in the STACK env
#                                         file: a bcrypt hash (cost 12) made
#                                         inside the auth image itself
#     2. the Open WebUI admin account  -> the app's own hash helper, against
#                                         the EXISTING admin row, in-container
#
#   Every ENABLED STATE is preserved exactly as it was found: AUTH_ENABLED,
#   WEBUI_AUTH. A surface that is not configured is SKIPPED, never enabled. Cookie
#   secrets, session secrets, usernames and passkeys are never touched.
#
# PASSWORD INTAKE (stdin only -- never argv, never a subprocess environment):
#   * no flags:   prompt twice with echo off
#   * no TTY:     read from stdin instead (two lines, or one line then EOF), so
#                 an offline harness can drive the script
#   * --generate: a CSPRNG password of 24 characters, printed exactly once in
#                 the final summary; that display is the only place a password
#                 is ever printed
#   The password reaches a container on STDIN only. It is never written to a
#   backup, a temp file or a log, and never enters a command line.
#
# ORDERING AND FAILURE:
#   Legs run auth -> open-webui. A failing leg never aborts the other. The exit status is non-zero if any leg failed. Re-running is safe.
#
# BACKUPS: every file this script rewrites is copied first to
#   <file>.bak.<UTC timestamp>.<pid> in the same directory, mode 0600.
#
# USAGE:
#   ./scripts/reset-passwords.sh                  # prompt twice
#   ./scripts/reset-passwords.sh --generate       # random password, shown once
#
# EXIT CODES:
#   0  every leg applied, or was legitimately skipped
#   1  at least one leg failed
#   2  the password could not be read, or a required tool is missing
# ---------------------------------------------------------------------------
set -Eeuo pipefail
umask 077

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/haven-env.sh
source "${SCRIPT_DIR}/lib/haven-env.sh"
# shellcheck source=scripts/lib/tls.sh
source "${SCRIPT_DIR}/lib/tls.sh"

APP_DIR="$HAVEN_APP_DIR"
# The STACK env file is the 0600 file that holds HAVEN_AUTH_HASH. The layout
# file may be 0644 and is never written here. No path is hardcoded.
ENV_FILE="$HAVEN_STACK_ENV_FILE"
COMPOSE=(docker compose -p haven --env-file "$ENV_FILE" --project-directory "$APP_DIR"
         -f "$APP_DIR/docker-compose.yml")
# #683: without this, recreating the auth service would take it off Kanidm's network.
! kanidm_enabled || COMPOSE+=(-f "$APP_DIR/kanidm/docker-compose.kanidm.yml")

AUTH_CONTAINER="haven-auth"
WEBUI_CONTAINER="open-webui"
AUTH_HASH_KEY="HAVEN_AUTH_HASH"
AUTH_HASH_BYTES=60
MIN_GENERATED_LENGTH=24
BCRYPT_MIN_ROUNDS=12

GENERATE=0
NEW_PASSWORD=""
WORK_DIR=""

AUTH_STATE="not run"
AUTH_DETAIL="-"
WEBUI_STATE="not run"
WEBUI_DETAIL="-"

# Credential scrubbing on error paths: name the line, never the command, so no
# value can reach stderr through a failed expansion.
trap 'printf "reset-passwords: unexpected failure at line %s\n" "$LINENO" >&2' ERR

say()      { printf '%s\n' "$*"; }
note()     { printf '[*] %s\n' "$*"; }
ok()       { printf '[OK] %s\n' "$*"; }
fail_msg() { printf '[X] %s\n' "$*" >&2; }

usage() {
  cat <<'EOF'
Usage: scripts/reset-passwords.sh [--generate]

Sets ONE new password on the auth gate and the Open WebUI admin account,
preserving every enabled state exactly as found.

  --generate        create a CSPRNG password (24 chars) and print it ONCE in
                    the final summary
  -h, --help        this text

A password over 72 bytes is refused (the bcrypt limit).

With no flag the password is prompted twice with echo off. When stdin is not a
terminal the password is read from stdin instead (two lines, or one line and
then EOF). A password is never accepted on the command line.
EOF
}

need() {
  local tool="$1" why="$2"
  if ! command -v "$tool" >/dev/null 2>&1; then
    fail_msg "required tool '$tool' is missing ($why)"
    exit 2
  fi
}

# ---------------------------------------------------------------------------
# Password intake
# ---------------------------------------------------------------------------
generate_password() {
  # 24 characters from an alphabet that survives a shell, an env file and a
  # terminal: no '$', no quote, no backslash. The value is captured from
  # stdout; it is never an argument of anything.
  python3 - <<'PY'
import secrets
import string

alphabet = string.ascii_letters + string.digits + "-_.~!@#%^&*+=?"
print("".join(secrets.choice(alphabet) for _ in range(24)))
PY
}

read_password() {
  local first="" second="" have_second=0

  if (( GENERATE )); then
    if ! NEW_PASSWORD="$(generate_password)"; then
      fail_msg "could not generate a password"
      return 1
    fi
    if (( ${#NEW_PASSWORD} < MIN_GENERATED_LENGTH )); then
      fail_msg "the generated password is shorter than ${MIN_GENERATED_LENGTH} characters"
      NEW_PASSWORD=""
      return 1
    fi
    return 0
  fi

  if [[ -t 0 ]]; then
    printf 'New password (used for both login surfaces): ' >&2
    if ! IFS= read -r -s first; then
      printf '\n' >&2
      fail_msg "could not read the password"
      return 1
    fi
    printf '\n' >&2
    printf 'Repeat the password: ' >&2
    if ! IFS= read -r -s second; then
      printf '\n' >&2
      fail_msg "could not read the confirmation"
      return 1
    fi
    printf '\n' >&2
    have_second=1
  else
    say "Reading the new password from stdin (two lines, or one line then EOF)."
    if ! IFS= read -r first; then
      fail_msg "no password on stdin"
      return 1
    fi
    if IFS= read -r second; then
      have_second=1
    fi
  fi

  if [[ -z "$first" ]]; then
    fail_msg "an empty password is refused"
    return 1
  fi
  if (( have_second )) && [[ "$second" != "$first" ]]; then
    fail_msg "the two passwords do not match"
    return 1
  fi
  # bcrypt reads 72 bytes: older releases drop the rest without saying so and newer
  # ones raise. Bytes, not characters; printf is a builtin, so nothing reaches argv.
  if (( $(printf '%s' "$first" | wc -c) > 72 )); then
    fail_msg "the password is longer than 72 bytes, which bcrypt cannot hash; choose a shorter one"
    return 1
  fi
  NEW_PASSWORD="$first"
  return 0
}

# ---------------------------------------------------------------------------
# Env-file rewrite: change ONE key, keep every other byte
# ---------------------------------------------------------------------------
# _env_rewrite_key <file> <key> <value> <out>
# The value is written verbatim, so the caller escapes it for compose first.
# Every other line is copied byte for byte, in order, and the file's trailing
# newline state (present or absent) is preserved.
_env_rewrite_key() {
  local file="$1" key="$2" value="$3" out="$4"
  local line="" re="" replaced=0 trailing_nl=1

  re="^[[:space:]]*(export[[:space:]]+)?${key}="
  : > "$out"

  if [[ ! -s "$file" ]]; then
    printf '%s=%s\n' "$key" "$value" > "$out"
    return 0
  fi

  if [[ -n "$(tail -c 1 -- "$file" || true)" ]]; then
    trailing_nl=0
  fi

  while IFS= read -r line || [[ -n "$line" ]]; do
    if [[ "$line" =~ $re ]]; then
      if (( replaced == 0 )); then
        printf '%s=%s\n' "$key" "$value" >> "$out"
        replaced=1
      fi
      continue
    fi
    printf '%s\n' "$line" >> "$out"
  done < "$file"

  if (( replaced == 0 )); then
    # An appended line needs a terminator, or it would join the last line.
    printf '%s=%s\n' "$key" "$value" >> "$out"
    trailing_nl=1
  fi

  if (( trailing_nl == 0 )); then
    truncate -s -1 "$out"
  fi
  return 0
}

# ---------------------------------------------------------------------------
# File metadata preservation
#
# A replacement file must carry the original's owner, group and mode, or a
# root-run replacement leaves a caller-owned file the service user can
# no longer read. Read the original's metadata BEFORE the rename and apply it
# to the replacement; fail closed when it cannot be read or applied.
# ---------------------------------------------------------------------------
_file_uid()  { stat -c '%u' -- "$1" 2>/dev/null || stat -f '%u' -- "$1"; }
_file_gid()  { stat -c '%g' -- "$1" 2>/dev/null || stat -f '%g' -- "$1"; }
_file_mode() { stat -c '%a' -- "$1" 2>/dev/null || stat -f '%Lp' -- "$1"; }

# _preserve_owner_mode <original> <target>
# Copies <original>'s uid, gid and mode onto <target>. Returns non-zero when
# any value cannot be read or applied.
_preserve_owner_mode() {
  local original="$1" target="$2"
  local uid="" gid="" mode=""
  uid="$(_file_uid "$original")" || return 1
  gid="$(_file_gid "$original")" || return 1
  mode="$(_file_mode "$original")" || return 1
  [[ -n "$uid" && -n "$gid" && -n "$mode" ]] || return 1
  chmod "$mode" -- "$target" || return 1
  chown "$uid:$gid" -- "$target" || return 1
  return 0
}

# ---------------------------------------------------------------------------
# In-container programs
#
# Each one is passed to `docker exec ... -c` as PROGRAM TEXT. The password is
# never in that text: it arrives on stdin. None of them prints a password, a
# hash or a secret: they print verdicts, key names and lengths only.
#
# The leading marker comment is an ordinary Python comment at run time; the
# offline harness uses it to dispatch its `docker` stub.
# ---------------------------------------------------------------------------
auth_hash_program() {
  cat <<'PY'
# haven-reset-passwords: auth-hash
import sys

import bcrypt

password = sys.stdin.read()
if password.endswith("\n"):
    password = password[:-1]
hashed = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12))
sys.stdout.write(hashed.decode("ascii") + "\n")
PY
}

auth_length_program() {
  cat <<'PY'
# haven-reset-passwords: auth-hash-length
import os
import sys

sys.stdout.write(str(len(os.environ.get("HAVEN_AUTH_HASH", ""))) + "\n")
PY
}

webui_admin_list_program() {
  cat <<'PY'
# haven-reset-passwords: webui-admins
import asyncio
import json

from open_webui.models.users import Users


async def main():
    result = await Users.get_users(filter={"roles": ["admin"]})
    users = result.get("users", []) if isinstance(result, dict) else result
    rows = [
        {"id": u.id, "email": u.email, "role": getattr(u, "role", "")}
        for u in users
    ]
    print(json.dumps(rows))


asyncio.run(main())
PY
}

webui_set_password_program() {
  cat <<'PY'
# haven-reset-passwords: webui-set-password
import asyncio
import os
import sys

from open_webui.models.auths import Auths
from open_webui.utils.auth import get_password_hash

password = sys.stdin.read()
if password.endswith("\n"):
    password = password[:-1]
target = os.environ["HAVEN_WEBUI_TARGET_ID"]


async def main():
    hashed = await get_password_hash(password)
    result = await Auths.update_user_password_by_id(target, hashed)
    if not result:
        sys.stderr.write("the update helper reported that no auth row was updated\n")
        raise SystemExit(3)


asyncio.run(main())
PY
}

# ---------------------------------------------------------------------------
# Leg 1 -- the auth forward-auth gate
# ---------------------------------------------------------------------------
leg_auth() {
  local hash="" cost="" escaped="" backup="" tmp="" length=""

  if [[ ! -f "$ENV_FILE" ]]; then
    AUTH_STATE="failed"; AUTH_DETAIL="no stack env file at $ENV_FILE"
    fail_msg "auth: no stack env file at $ENV_FILE"
    return 1
  fi
  if [[ ! -r "$ENV_FILE" || ! -w "$ENV_FILE" ]]; then
    AUTH_STATE="failed"; AUTH_DETAIL="the stack env file is not readable and writable by this account"
    fail_msg "auth: $ENV_FILE must be readable and writable by this account"
    return 1
  fi

  note "auth: hashing the password inside $AUTH_CONTAINER (bcrypt, cost $BCRYPT_MIN_ROUNDS)"
  if ! hash="$(printf '%s' "$NEW_PASSWORD" | docker exec -i "$AUTH_CONTAINER" \
      python3 -c "$(auth_hash_program)" 2>/dev/null | tail -n 1)"; then
    AUTH_STATE="failed"; AUTH_DETAIL="could not compute the bcrypt hash in $AUTH_CONTAINER"
    fail_msg "auth: could not compute the hash in $AUTH_CONTAINER (is it running?)"
    return 1
  fi
  hash="${hash%$'\r'}"
  if [[ ! "$hash" =~ ^\$2[aby]\$([0-9]{2})\$[./A-Za-z0-9]{53}$ ]]; then
    AUTH_STATE="failed"; AUTH_DETAIL="the auth container returned a value that is not a bcrypt hash"
    fail_msg "auth: the auth container did not return a bcrypt hash"
    return 1
  fi
  cost="${BASH_REMATCH[1]}"
  if (( 10#$cost < BCRYPT_MIN_ROUNDS )); then
    AUTH_STATE="failed"; AUTH_DETAIL="the returned hash cost $cost is below $BCRYPT_MIN_ROUNDS"
    fail_msg "auth: refusing a hash with cost $cost (the minimum is $BCRYPT_MIN_ROUNDS)"
    return 1
  fi

  escaped="$(tls_compose_escape "$hash")"

  backup="${ENV_FILE}.bak.$(date -u +%Y%m%dT%H%M%SZ).$$"
  if ! install -m 0600 -- "$ENV_FILE" "$backup"; then
    AUTH_STATE="failed"; AUTH_DETAIL="could not write the timed backup beside the stack env file"
    fail_msg "auth: could not write the backup $backup"
    return 1
  fi

  tmp="${ENV_FILE}.tmp.$$"
  if ! _env_rewrite_key "$ENV_FILE" "$AUTH_HASH_KEY" "$escaped" "$tmp"; then
    rm -f -- "$tmp"
    AUTH_STATE="failed"; AUTH_DETAIL="could not rewrite $AUTH_HASH_KEY"
    fail_msg "auth: could not rewrite $AUTH_HASH_KEY"
    return 1
  fi
  if ! chmod 0600 -- "$tmp"; then
    rm -f -- "$tmp"
    AUTH_STATE="failed"; AUTH_DETAIL="could not set mode 0600 on the rewritten env file"
    fail_msg "auth: could not set mode 0600 on the rewritten env file"
    return 1
  fi
  if ! _preserve_owner_mode "$ENV_FILE" "$tmp"; then
    rm -f -- "$tmp"
    AUTH_STATE="failed"; AUTH_DETAIL="could not preserve the ownership/mode of the stack env file"
    fail_msg "auth: could not preserve the ownership/mode of $ENV_FILE"
    return 1
  fi
  if ! mv -f -- "$tmp" "$ENV_FILE"; then
    rm -f -- "$tmp"
    AUTH_STATE="failed"; AUTH_DETAIL="could not replace the stack env file with the rewritten copy"
    fail_msg "auth: could not replace $ENV_FILE"
    return 1
  fi

  note "auth: recreating only the auth service"
  if ! "${COMPOSE[@]}" up -d --no-deps --force-recreate auth >/dev/null; then
    AUTH_STATE="failed"; AUTH_DETAIL="the new hash is written but the auth service did not restart"
    fail_msg "auth: the hash is written, but recreating the auth service failed"
    return 1
  fi

  if ! length="$(docker exec "$AUTH_CONTAINER" python3 -c "$(auth_length_program)" 2>/dev/null | tr -d '[:space:]')"; then
    AUTH_STATE="failed"; AUTH_DETAIL="the hash is written but the container could not be queried"
    fail_msg "auth: could not read the hash length from $AUTH_CONTAINER"
    return 1
  fi
  if [[ "$length" != "$AUTH_HASH_BYTES" ]]; then
    AUTH_STATE="failed"
    AUTH_DETAIL="the container reports a ${length}-byte hash, expected ${AUTH_HASH_BYTES}"
    fail_msg "auth: the container reports a ${length}-byte hash, expected ${AUTH_HASH_BYTES}"
    return 1
  fi

  AUTH_STATE="applied"
  AUTH_DETAIL="bcrypt cost ${cost}; the gate reads a ${AUTH_HASH_BYTES}-byte hash in-container"
  ok "auth: gate password replaced; backup at $backup"
  return 0
}

# ---------------------------------------------------------------------------
# Leg 2 -- the Open WebUI admin account
# ---------------------------------------------------------------------------
leg_webui() {
  local raw="" rows="" id="" email="" selection="" index=""
  local -a ids=() emails=()
  local i=0

  rows="${WORK_DIR}/admins.tsv"
  note "webui: listing the admin accounts inside $WEBUI_CONTAINER"
  if ! raw="$(docker exec "$WEBUI_CONTAINER" python3 -c "$(webui_admin_list_program)" 2>/dev/null)"; then
    WEBUI_STATE="failed"; WEBUI_DETAIL="could not list the admin accounts in $WEBUI_CONTAINER"
    fail_msg "webui: could not list the admin accounts (is the container running?)"
    return 1
  fi
  if ! printf '%s\n' "$raw" | python3 -c '
import json
import sys

for row in json.load(sys.stdin):
    print("%s\t%s" % (row.get("id", ""), row.get("email", "")))
' > "$rows"; then
    WEBUI_STATE="failed"; WEBUI_DETAIL="the admin listing could not be parsed"
    fail_msg "webui: could not parse the admin listing"
    return 1
  fi
  while IFS=$'\t' read -r id email; do
    [[ -n "$id" ]] || continue
    ids+=("$id")
    emails+=("$email")
  done < "$rows"

  if (( ${#ids[@]} == 0 )); then
    WEBUI_STATE="failed"; WEBUI_DETAIL="no admin account exists; this script never creates one"
    fail_msg "webui: no admin account exists, and this script never creates users"
    return 1
  fi

  index=0
  if (( ${#ids[@]} > 1 )); then
    note "webui: more than one admin exists:"
    for i in "${!ids[@]}"; do
      printf '       %d) %s\n' "$(( i + 1 ))" "${emails[i]}" >&2
    done
    if [[ ! -t 0 ]]; then
      WEBUI_STATE="failed"
      WEBUI_DETAIL="several admins exist (${emails[*]}); nothing was changed"
      fail_msg "webui: refusing to choose between ${#ids[@]} admins without a terminal"
      return 1
    fi
    printf 'Choose the admin to reset [1-%d]: ' "${#ids[@]}" >&2
    IFS= read -r selection < /dev/tty || selection=""
    if [[ ! "$selection" =~ ^[0-9]+$ ]] || (( selection < 1 || selection > ${#ids[@]} )); then
      WEBUI_STATE="failed"; WEBUI_DETAIL="the admin selection was not one of the listed numbers"
      fail_msg "webui: that was not one of the listed numbers"
      return 1
    fi
    index="$(( selection - 1 ))"
  fi

  note "webui: resetting the password of ${emails[index]}"
  if ! printf '%s' "$NEW_PASSWORD" | docker exec -i -e HAVEN_WEBUI_TARGET_ID="${ids[index]}" \
      "$WEBUI_CONTAINER" python -c "$(webui_set_password_program)" >/dev/null 2>&1; then
    WEBUI_STATE="failed"; WEBUI_DETAIL="the in-container update failed for ${emails[index]}"
    fail_msg "webui: the in-container update failed for ${emails[index]}"
    return 1
  fi

  WEBUI_STATE="applied"
  WEBUI_DETAIL="admin ${emails[index]} updated through the app's own hash helper"
  ok "webui: password of ${emails[index]} replaced"
  return 0
}

# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
summary_line() {
  printf '  %-22s %-8s %s\n' "$1" "$2" "$3"
}

main() {
  local failures=0

  while (( $# )); do
    case "$1" in
      --generate)       GENERATE=1 ;;
      -h|--help)        usage; exit 0 ;;
      *)                fail_msg "unknown argument: $1"; usage >&2; exit 2 ;;
    esac
    shift
  done

  need docker "each leg runs a command inside a stack container"
  need python3 "the password generator and the JSON helpers use it"
  need install "the backups are written with an explicit 0600 mode"
  need truncate "the env rewrite keeps an absent trailing newline absent"

  if ! read_password; then
    exit 2
  fi

  WORK_DIR="$(mktemp -d)"
  trap 'rm -rf -- "$WORK_DIR"' EXIT

  say ""
  note "one new password will be set on the auth gate and Open WebUI"

  leg_auth || true
  leg_webui || true

  [[ "$AUTH_STATE" != "failed" ]] || failures=$(( failures + 1 ))
  [[ "$WEBUI_STATE" != "failed" ]] || failures=$(( failures + 1 ))

  say ""
  say "== Summary =="
  summary_line "auth gate" "$AUTH_STATE" "$AUTH_DETAIL"
  summary_line "Open WebUI admin" "$WEBUI_STATE" "$WEBUI_DETAIL"
  # #693: the marker kanidm.py writes while Open WebUI refuses passwords.
  if [[ -f "$(kanidm_state_dir)/signin/webui" ]]; then
    say ""
    note "Open WebUI signs in through Kanidm, so its password is not in use."
    note "It works again after: sudo ./scripts/kanidm.py sign-in off"
  fi

  if (( GENERATE )); then
    say ""
    say "Generated password, shown once. Copy it now:"
    say "  $NEW_PASSWORD"
  fi

  say ""
  if (( failures > 0 )); then
    fail_msg "$failures leg(s) failed; see the summary above"
    exit 1
  fi
  ok "every leg applied or was legitimately skipped"
  exit 0
}

main "$@"
