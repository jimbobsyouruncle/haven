#!/usr/bin/env bash
# Root half of test-userns-base.sh: real owners in a temporary directory.
# Touches nothing outside it and needs no Docker or network.
set -euo pipefail
(( EUID == 0 )) || { echo 'run as root' >&2; exit 2; }
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT
fail=0
check() { # LABEL WANT GOT
  if [[ "$2" == "$3" ]]; then echo "ok   $1"; else echo "FAIL $1 (expected '$2', got '$3')"; fail=1; fi
}

# --- the proxy's copy of the DNS token (tls_prepare_token_mount) -------------
export APP_DIR="$tmp/app" ENV_FILE="$tmp/env"
mkdir "$APP_DIR"
# shellcheck source=scripts/lib/tls.sh
source "$here/lib/tls.sh"
TLS_TOKEN_DIR="$tmp/acme"
install -d -m 0700 "$TLS_TOKEN_DIR"
HAVEN_TLS_TOKEN_FILE="$TLS_TOKEN_DIR/token"
( umask 077; printf 'first\n' > "$HAVEN_TLS_TOKEN_FILE" )
export TLS_ENABLED=yes TLS_VALIDATION=dns
copy="$tmp/acme-mapped/token"

HAVEN_TLS_TOKEN_MOUNT=stale
tls_prepare_token_mount 0
check "rootful: no copy is configured" "" "$HAVEN_TLS_TOKEN_MOUNT"
check "rootful: no copy is made" no "$([[ -e "$tmp/acme-mapped" ]] && echo yes || echo no)"
tls_prepare_token_mount 196608
check "mapped: the copy is configured" "$copy" "$HAVEN_TLS_TOKEN_MOUNT"
check "mapped: only the mapped root can read the copy" 196608:196608:400 "$(stat -c '%u:%g:%a' "$copy")"
check "mapped: the directory is root only" 0:0:700 "$(stat -c '%u:%g:%a' "$tmp/acme-mapped")"
check "mapped: the original is unchanged" 0:0:600 "$(stat -c '%u:%g:%a' "$HAVEN_TLS_TOKEN_FILE")"
inode="$(stat -c %i "$copy")"
tls_prepare_token_mount 196608
check "mapped: an unchanged token keeps its inode" "$inode" "$(stat -c %i "$copy")"
printf 'second\n' > "$HAVEN_TLS_TOKEN_FILE"
tls_prepare_token_mount 196608
check "mapped: a rotated token is copied" second "$(cat "$copy")"
tls_prepare_token_mount 0
check "rollback: the copy is removed" no "$([[ -e "$tmp/acme-mapped" ]] && echo yes || echo no)"
mkdir "$tmp/victim"; touch "$tmp/victim/keep"; ln -s "$tmp/victim" "$tmp/acme-mapped"
check "mapped: a symlinked directory is refused" refused \
  "$( (tls_prepare_token_mount 196608) >/dev/null 2>&1 && echo accepted || echo refused)"
tls_prepare_token_mount 0
check "rollback: a symlink is not followed" yes "$([[ -e "$tmp/victim/keep" ]] && echo yes || echo no)"

# --- the Canvas tree (canvas_check_identity) ---------------------------------
# shellcheck source=scripts/lib/canvas.sh
source "$here/lib/canvas.sh"
id() { echo 23456; }
getent() { echo haven-canvas:x:23456:23456; }
state="$tmp/canvas_data"
install -d -m 0700 "$state" "$state/persona" "$state/projects"
canvas() { # BASE...
  if canvas_check_identity "$state" 23456 23456 "$@"; then echo accepted; else echo refused; fi
}
chown 23456:23456 "$state/persona" "$state/projects"
check "Canvas rootful owner, no offset" accepted "$(canvas)"
check "Canvas rootful owner, offset 0" accepted "$(canvas 0)"
check "Canvas rootful owner under an offset" refused "$(canvas 196608)"
chown 220064:220064 "$state/persona" "$state/projects"
check "Canvas mapped owner under its offset" accepted "$(canvas 196608)"
check "Canvas mapped owner, no offset" refused "$(canvas)"
check "Canvas malformed offset" refused "$(canvas 1x)"
exit "$fail"
