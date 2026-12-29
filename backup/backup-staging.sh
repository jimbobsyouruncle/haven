#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: backup/backup-staging.sh
# PURPOSE (plain English):
#   The root half of the encrypted backup staging directory (#561, ADR-0011
#   "Amendment 2026-12-22"). The capture unit stages a plaintext copy of every
#   unlocked persona under /var/lib/haven-backup/.backup-staging. That directory
#   is an fscrypt v2 directory under a NEW random key for each run. The key
#   lives only in kernel memory, so removing it (or rebooting) makes whatever is
#   staged unreadable. All key and directory work is done by scripts/persona-keys.py;
#   this script only decides WHEN, under a lock.
#
#     prepare   run by the capture unit's ExecStartPre with the leading "+":
#               refuse while an upload is active, clear any leftover, then
#               create the encrypted directory and hand it to haven-backup.
#               If encryption cannot be set up it leaves NO staging directory,
#               prints a fixed reason and succeeds: backup.sh then captures
#               everything except encrypted personas and marks the run incomplete.
#     destroy   run by haven-backup-cleanup.service after the upload succeeds
#               or finally fails, and after a failed capture: remove the
#               recorded key, delete the tree, confirm the key is gone. It does
#               nothing while a capture or an upload is active, so it keeps the
#               data between the upload unit's own retries and never touches a
#               newer run.
#     prepare-scratch KIND, destroy-scratch KIND (#667)
#               the same for the validation scratch directory that every backup
#               check and test restore writes to, with its own record and lock.
#               KIND is restore-test or check (that unit's ExecStartPre and
#               ExecStopPost, leading "+") or manual (a run by hand). prepare
#               refuses while another run is using the directory. For a unit it
#               then succeeds without a directory, and the routine writes
#               nothing; by hand it fails. destroy never touches another live
#               run. Neither touches the staging directory, key or record.
#
# WHAT IT WILL NOT DO:
#   * It takes no path, key, unit or name from its arguments: fixed words only.
#   * It never reads, prints or stores a key. The record it relies on holds only
#     the key's public identifier and lives in the root-owned
#     /run/haven-backup-control; it destroys only the key recorded there, never
#     one read from the (account-writable) staging directory.
#   * It refuses to run as a non-root account.
#
# USAGE:
#   backup/backup-staging.sh prepare
#   backup/backup-staging.sh destroy
#   backup/backup-staging.sh prepare-scratch restore-test|check|manual
#   backup/backup-staging.sh destroy-scratch restore-test|check|manual
#
# EXIT CODES:
#   0  done, nothing to do, or (destroy only) deferred because a backup is active
#   1  refused or failed: an upload is active, a leftover could not be cleared,
#      or the key could not be removed. The next run retries.
#   2  usage error
#   75 manual only: another validation run is using the scratch directory
# ---------------------------------------------------------------------------
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/haven-env.sh
source "${SCRIPT_DIR}/../scripts/lib/haven-env.sh"
# shellcheck source=backup/validation-scratch.sh
source "${SCRIPT_DIR}/validation-scratch.sh"

STAGING_DIR="$HAVEN_BACKUP_STAGING_DIR"
CONTROL_RUN_DIR=/run/haven-backup-control
CONTROL_GROUP=haven-backup
PERSONA_MARKER=/etc/haven/persona-encryption
KEYS_TOOL="${SCRIPT_DIR}/../scripts/persona-keys.py"
CAPTURE_UNIT=haven-backup-capture.service
UPLOAD_UNIT=haven-backup-upload.service
# Only the test flag may relocate host paths or swap the key tool for a stub.
if [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 ]]; then
  [[ -z "${HAVEN_BACKUP_CONTROL_DIR:-}" ]] || CONTROL_RUN_DIR="$HAVEN_BACKUP_CONTROL_DIR"
  [[ -z "${HAVEN_PERSONA_ENCRYPTION:-}" ]] || PERSONA_MARKER="$HAVEN_PERSONA_ENCRYPTION"
  [[ -z "${HAVEN_PERSONA_KEYS_TOOL:-}" ]] || KEYS_TOOL="$HAVEN_PERSONA_KEYS_TOOL"
fi
RECORD="${CONTROL_RUN_DIR}/staging"
umask 027

log() { printf '[ * ] %s\n' "$*"; }
die() { printf '[ X ] %s\n' "$*" >&2; exit 1; }

keys() { python3 -IB "$KEYS_TOOL" "$@"; }

# Same trust rule as backup-containers.sh: a root-owned directory, never a symlink.
# Validation only: it changes nothing, so the cleanup unit can run it.
check_run_dir() {
  [[ ! -L "$CONTROL_RUN_DIR" && -d "$CONTROL_RUN_DIR" ]] || die "reason=unsafe_control_dir"
  case "$(stat -c '%u:%a' -- "$CONTROL_RUN_DIR")" in
    "$(id -u):700"|"$(id -u):2750") ;;
    *) die "reason=unsafe_control_dir" ;;
  esac
}

# Only prepare (the capture unit's "+" ExecStartPre, which runs without the
# unit sandbox) creates the directory and sets its group and mode. The cleanup
# unit must NOT: its RestrictSUIDSGID=yes seccomp filter refuses any chmod that
# sets the setgid bit with EPERM, even to root and even when the mode is already
# 2750 (#575). Re-applying the mode is also skipped when it already matches.
ensure_run_dir() {
  if [[ ! -e "$CONTROL_RUN_DIR" && ! -L "$CONTROL_RUN_DIR" ]]; then
    mkdir -m 0700 -- "$CONTROL_RUN_DIR"
  fi
  check_run_dir
  chgrp --no-dereference -- "$CONTROL_GROUP" "$CONTROL_RUN_DIR" 2>/dev/null || true
  [[ "$(stat -c '%a' -- "$CONTROL_RUN_DIR")" == 2750 ]] || chmod 2750 -- "$CONTROL_RUN_DIR"
}

# One decision at a time, so a prepare and a destroy never interleave.
take_lock() {
  exec 8>"${CONTROL_RUN_DIR}/${1:-staging}.lock"
  flock -x -w 120 8 || die "reason=lock_timeout"
}

# A unit that is running, starting, stopping or waiting for an automatic restart
# is busy. An unreadable state counts as busy: fail closed.
unit_busy() {
  local state
  state="$(systemctl show -p ActiveState --value "$1" 2>/dev/null)" || return 0
  case "$state" in
    inactive|failed) return 1 ;;
    *) return 0 ;;
  esac
}

cmd_prepare() {
  ensure_run_dir
  take_lock
  if unit_busy "$UPLOAD_UNIT"; then
    die "staging_prepare_refused reason=upload_active"
  fi
  keys staging-destroy "$STAGING_DIR" "$RECORD" >/dev/null ||
    die "staging_prepare_refused reason=leftover_not_cleared"
  # Hosts without persona encryption keep exactly the plain staging they had.
  [[ -f "$PERSONA_MARKER" && ! -L "$PERSONA_MARKER" ]] || return 0
  if ! keys staging-create "$STAGING_DIR" "$RECORD" >/dev/null 2>&1; then
    # staging-create undid everything it did. Make sure nothing is left behind.
    keys staging-destroy "$STAGING_DIR" "$RECORD" >/dev/null 2>&1 || true
    log "staging_encrypt_unavailable: encrypted personas will not be captured this run."
  fi
  return 0
}

cmd_destroy() {
  # The cleanup unit cannot create /run/haven-backup-control (ProtectSystem=strict)
  # and must not change it. With no directory there is no record and no lock to
  # take; still make sure nothing is staged, unless a backup is active.
  local locked=0
  if [[ -e "$CONTROL_RUN_DIR" || -L "$CONTROL_RUN_DIR" ]]; then
    check_run_dir
    take_lock
    locked=1
  fi
  if unit_busy "$UPLOAD_UNIT" || unit_busy "$CAPTURE_UNIT"; then
    log "staging_cleanup_deferred reason=backup_active"
    return 0
  fi
  # Safe to repeat: a second run after a failed one removes the leftover record
  # and confirms the recorded key is absent.
  (( locked )) || log "staging_cleanup_no_control_dir"
  keys staging-destroy "$STAGING_DIR" "$RECORD" >/dev/null ||
    die "staging_cleanup_failed reason=destroy_failed"
  log "staging_cleanup_done"
}

# --- Validation scratch (#667) ----------------------------------------------
# validation.owner:   "restore-test|check <invocation>" or "manual <pid> <start>"
# validation.refused: the invocation a unit's prepare turned away
# validation.last:    "<kind> <invocation> <encrypted> <erased>" of the last destroy
_start_time() { # <pid>
  local stat="" fields
  IFS= read -r stat 2>/dev/null < "/proc/$1/stat" || return 1
  read -r -a fields <<< "${stat##*) }"
  printf '%s' "${fields[19]}"
}
_write() { # <suffix> <line>
  printf '%s\n' "$2" > "${VALIDATION_RECORD}.$1.new"
  mv -f -- "${VALIDATION_RECORD}.$1.new" "${VALIDATION_RECORD}.$1"
}
# True when a run other than the caller still owns the scratch directory. A unit
# never runs twice at once, so its own earlier record is a leftover.
_owned_elsewhere() { # <kind>
  local kind="" a="" b=""
  read -r kind a b <<< "$(_vs_read "${VALIDATION_RECORD}.owner")" || return 1
  case "$kind" in
    "") return 1 ;;
    restore-test|check) [[ "$kind" != "$1" ]] && unit_busy "haven-backup-${kind}.service" ;;
    manual) [[ "$1" != manual || "$a" != "$PPID" ]] && [[ "$(_start_time "$a")" == "$b" ]] ;;
    *) return 0 ;;
  esac
}

# A unit's prepare never fails the unit: the integrity check must still run.
_no_scratch() { # <kind> <reason>
  log "scratch_unavailable reason=$2"
  [[ "$1" != manual ]] || exit "${3:-1}"
  exit 0
}

cmd_prepare_scratch() {
  local kind="$1" owner
  ensure_run_dir
  take_lock validation
  if _owned_elsewhere "$kind"; then
    [[ "$kind" == manual ]] || _write refused "${INVOCATION_ID:-none}"
    _no_scratch "$kind" in_use 75
  fi
  rm -f -- "${VALIDATION_RECORD}.refused" "${VALIDATION_RECORD}.last"
  owner="${kind} ${INVOCATION_ID:-none}"
  [[ "$kind" != manual ]] || owner="manual ${PPID} $(_start_time "$PPID")"
  _write owner "$owner"
  keys staging-destroy "$VALIDATION_DIR" "$VALIDATION_RECORD" >/dev/null ||
    _no_scratch "$kind" leftover_not_cleared
  if ! keys staging-create "$VALIDATION_DIR" "$VALIDATION_RECORD" >/dev/null 2>&1; then
    keys staging-destroy "$VALIDATION_DIR" "$VALIDATION_RECORD" >/dev/null 2>&1 || true
    [[ "$kind" != manual ]] || rm -f -- "${VALIDATION_RECORD}.owner"
    _no_scratch "$kind" encrypt_unavailable
  fi
  # By hand the routine runs as root, so the backup account gets no access.
  if [[ "$kind" == manual ]] && (( EUID == 0 )); then
    chown --no-dereference 0:0 -- "$VALIDATION_DIR" || _no_scratch "$kind" encrypt_unavailable
  fi
  log "scratch_prepared"
}

cmd_destroy_scratch() {
  local kind="$1" locked=0 had=no erased=no rc=0
  if [[ -e "$CONTROL_RUN_DIR" || -L "$CONTROL_RUN_DIR" ]]; then
    check_run_dir
    take_lock validation
    locked=1
  fi
  if _owned_elsewhere "$kind"; then
    log "scratch_cleanup_deferred reason=in_use"
    [[ "$kind" != manual ]] || exit 75
    return 0
  fi
  [[ ! -e "$VALIDATION_RECORD" && ! -L "$VALIDATION_RECORD" ]] || had=yes
  # "erased" needs a recorded key that the key tool confirmed absent. With no
  # directory and no record there is nothing to destroy (a host without the
  # backup account or its state directory).
  if [[ "$had" == no && ! -e "$VALIDATION_DIR" && ! -L "$VALIDATION_DIR" ]]; then
    :
  elif keys staging-destroy "$VALIDATION_DIR" "$VALIDATION_RECORD" >/dev/null; then
    erased="$had"
  else
    rc=1
  fi
  if (( locked )); then
    (( rc )) || rm -f -- "${VALIDATION_RECORD}.owner"
    _write last "${kind} ${INVOCATION_ID:-none} ${had} ${erased}"
  fi
  log "validation_scratch scratch_encrypted=${had} scratch_erased=${erased}"
  (( rc == 0 )) || die "scratch_cleanup_failed reason=destroy_failed"
}

usage() {
  printf 'usage: %s prepare|destroy|prepare-scratch KIND|destroy-scratch KIND\n' "${0##*/}" >&2
  exit 2
}
case "$#:${1:-}" in
  1:prepare|1:destroy) ;;
  2:prepare-scratch|2:destroy-scratch)
    case "$2" in restore-test|check|manual) ;; *) usage ;; esac ;;
  *) usage ;;
esac

[[ "$(id -u)" == "0" || "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 ]] ||
  die "This helper manages encrypted staging and must run as root."

case "$1" in
  prepare) cmd_prepare ;;
  destroy) cmd_destroy ;;
  prepare-scratch) cmd_prepare_scratch "$2" ;;
  destroy-scratch) cmd_destroy_scratch "$2" ;;
esac
