#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/check-hermes-nonroot.sh
# PURPOSE (plain English):
#   Preflight gate for running the Hermes image as a dedicated non-root uid.
#   It is deliberately a NO-OP unless HAVEN_UID is set and non-zero, so an
#   existing host that still runs Hermes as uid 0 behaves exactly as before.
#
#   When HAVEN_UID is set and non-zero it refuses (exit non-zero, with a
#   clear message) if either:
#     * the uid does not resolve to an account whose shell is nologin/false AND
#       whose uid is below UID_MIN (read from /etc/login.defs); or
#     * the hermes_data directory contains entries not owned by that uid,
#       other than the legacy root-owned 0755 secret-guard entries doctor.sh
#       also sets aside (scripts/lib/hermes-data-ownership.sh). It reports a
#       COUNT only -- never a name.
#
#   hermes_data is the directory install.sh itself uses: HAVEN_HERMES_DATA_DIR
#   (${HAVEN_DATA_DIR}/hermes_data), taken from the environment install.sh
#   exports, or else resolved through scripts/lib/haven-env.sh. It is never a
#   cwd-relative default: on a split layout (data dir != app dir) a relative
#   'hermes_data' does not exist, and the ownership check used to check
#   nothing (#360). A relative path is refused.
#
#   It is read-only: it changes nothing, starts nothing, and needs no sudo.
#
# USAGE:
#   scripts/check-hermes-nonroot.sh
#
# ENVIRONMENT:
#   HAVEN_UID         the target non-root uid. Unset/empty/0 -> no-op.
#   HAVEN_GID         not required here (informational only).
#   HERMES_DATA_DIR   explicit hermes_data path (scripts/bootstrap.sh and the
#                     offline tests). Must be absolute.
#   HAVEN_HERMES_DATA_DIR  hermes_data as install.sh resolved it; used when
#                     HERMES_DATA_DIR is unset. When both are unset the path is
#                     resolved through scripts/lib/haven-env.sh.
#   LOGIN_DEFS            path to login.defs (default: /etc/login.defs).
#
# EXIT CODES:
#   0  no-op (unset/0), or the configured uid passes every check
#   1  the configured uid fails a check (refuse)
# ---------------------------------------------------------------------------
set -uo pipefail

# Transitional installed-process alias; unequal values refuse before action.
if [[ -v HAVEN_UID && -v HYBRID_AI_UID &&
      "$HAVEN_UID" != "$HYBRID_AI_UID" ]]; then
  printf 'haven-env: conflicting aliases for HAVEN_UID\n' >&2
  exit 2
fi
HAVEN_UID="${HAVEN_UID-${HYBRID_AI_UID-}}"
HAVEN_UID="${HAVEN_UID:-}"
LOGIN_DEFS="${LOGIN_DEFS:-/etc/login.defs}"

err() { printf '[ X ] %s\n' "$*" >&2; }

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

# No-op unless a real, non-zero uid is configured.
if [[ -z "$HAVEN_UID" || "$HAVEN_UID" == "0" ]]; then
  exit 0
fi

if [[ ! "$HAVEN_UID" =~ ^[0-9]+$ ]]; then
  err "HAVEN_UID='${HAVEN_UID}' is not a numeric uid."
  exit 1
fi

# --- 1. The uid must be a system service account -----------------------------
PASSWD_ENTRY="$(getent passwd "$HAVEN_UID" 2>/dev/null || true)"
if [[ -z "$PASSWD_ENTRY" ]]; then
  err "HAVEN_UID=${HAVEN_UID} does not resolve to an account (getent passwd)."
  err "Create the 'hermes' service account before starting the stack."
  exit 1
fi

# passwd field 7 is the login shell.
ACCOUNT_SHELL="$(printf '%s' "$PASSWD_ENTRY" | cut -d: -f7)"
case "$ACCOUNT_SHELL" in
  */nologin|*/false) ;;
  *)
    err "HAVEN_UID=${HAVEN_UID} resolves to an account with login shell '${ACCOUNT_SHELL}'."
    err "The Hermes service account must be a no-login account (shell nologin or false)."
    exit 1
    ;;
esac

UID_MIN="$(awk '/^[[:space:]]*UID_MIN/ {print $2; exit}' "$LOGIN_DEFS" 2>/dev/null || true)"
if [[ -z "$UID_MIN" || ! "$UID_MIN" =~ ^[0-9]+$ ]]; then
  err "Could not read UID_MIN from '${LOGIN_DEFS}'."
  exit 1
fi
if (( HAVEN_UID >= UID_MIN )); then
  err "HAVEN_UID=${HAVEN_UID} is not below UID_MIN=${UID_MIN} (not a system account)."
  exit 1
fi

# --- 2. hermes_data must be owned by that uid (count only, never names) ------
# Resolve the directory install.sh uses. haven-env.sh runs in a subshell so it
# can change nothing here but this one path; its own refusal is a refusal.
if [[ -z "${HERMES_DATA_DIR:-}" ]]; then
  HERMES_DATA_DIR="${HAVEN_HERMES_DATA_DIR:-}"
fi
if [[ -z "$HERMES_DATA_DIR" ]]; then
  if ! HERMES_DATA_DIR="$(
         # shellcheck source=scripts/lib/haven-env.sh
         { source "${SCRIPT_DIR}/lib/haven-env.sh"; } >&2 &&
         printf '%s' "${HAVEN_HERMES_DATA_DIR:-}"
       )"; then
    err "Could not resolve HAVEN_HERMES_DATA_DIR through scripts/lib/haven-env.sh."
    exit 1
  fi
fi
if [[ "$HERMES_DATA_DIR" != /* ]]; then
  err "The hermes_data path is empty or relative; refusing to check a cwd-relative path."
  err "Set HAVEN_DATA_DIR (or HERMES_DATA_DIR) to an absolute path."
  exit 1
fi

if [[ ! -d "$HERMES_DATA_DIR" ]]; then
  printf '[ OK ] HAVEN_UID=%s is a system account; %s is not present yet.\n' \
    "$HAVEN_UID" "$HERMES_DATA_DIR"
  exit 0
fi

# shellcheck source=scripts/lib/hermes-data-ownership.sh
source "${SCRIPT_DIR}/lib/hermes-data-ownership.sh"
# shellcheck source=scripts/lib/userns-base.sh
source "${SCRIPT_DIR}/lib/userns-base.sh"
if ! USERNS_BASE="$(haven_userns_base)"; then
  err "The mapped-ID offset is unsafe or invalid."
  exit 1
fi
# Under userns-remap the container's uid is base + uid on the host (ADR-0013).
DATA_UID=$(( HAVEN_UID + USERNS_BASE ))
read -r FOREIGN GUARD_ENTRIES <<<"$(hermes_data_ownership_counts "$HERMES_DATA_DIR" "$DATA_UID")"
if [[ ! "${FOREIGN:-}" =~ ^[0-9]+$ || ! "${GUARD_ENTRIES:-}" =~ ^[0-9]+$ ]]; then
  err "Could not count the ownership of ${HERMES_DATA_DIR}."
  exit 1
fi
if (( FOREIGN > 0 )); then
  err "${HERMES_DATA_DIR} has ${FOREIGN} entr(ies) not owned by uid ${DATA_UID}."
  err "Legacy root-owned 0755 secret-guard entries are not counted. Privately verify"
  err "the intended owner of each affected entry and correct it with the reviewed"
  err "identity procedure before starting; run ./doctor.sh to recheck."
  exit 1
fi

printf '[ OK ] HAVEN_UID=%s is a system account and %s is owned by it (%s legacy root-owned secret-guard entries not counted).\n' \
  "$HAVEN_UID" "$HERMES_DATA_DIR" "$GUARD_ENTRIES"
exit 0
