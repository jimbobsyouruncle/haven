#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: backup/backup-forget-persona.sh
# PURPOSE (plain English):
#   Removes named personas from the encrypted restic repository: it rewrites
#   every snapshot without the persona's captured tree, then prunes so the data
#   is actually deleted. It is the root-run half of "also delete from backups"
#   (ADR-0009, "Removing a persona from backups"; issue #507).
#
#   IT NEVER READS A CREDENTIAL ITSELF. It is started by
#   `backup.sh --forget-personas` (the haven-backup-forget.service unit), which
#   loads the restic password and R2 keys the same way the nightly upload does
#   and then runs this script with them in its environment. The admin agent and
#   the console never see them. This script prints nothing from them: restic's
#   output goes to a private temp file that is classified and deleted, never
#   shown.
#
# USAGE:
#   backup-forget-persona.sh                 names come from the request file
#   backup-forget-persona.sh PERSONA...      names given directly (owner CLI)
#
#   Request file: ${HAVEN_WORK_DIR}/forget-request. A regular file owned by
#   root, not writable by group or other, one persona name per line (1-20).
#   It is read once and deleted. Names are never passed through a shell string.
#
# RESULT: ${HAVEN_WORK_DIR}/forget-result (0644, no secrets, no restic output):
#     time=<UTC>   exit=<code>
#     persona=<name> status=<removed|blocked_object_lock|busy|failed> reason=<code>
#   Doctor and the admin agent read it.
#
# EXIT CODES:
#   0   every named persona was removed (rewritten out of all snapshots, pruned)
#   1   failed (reason in the result file); something may be left, safe to retry
#   2   the request was refused (bad names, untrusted request file, live persona)
#   4   BLOCKED BY OBJECT LOCK or a token that cannot delete: the data stays in
#       R2 until its lock expires; use the persona guide's steps from the
#       trusted retention machine
#   75  busy: the nightly backup/check is running or holds the repository, or
#       another removal is running. Nothing changed. Retry later.
#   Never undoes the delete on the Pi. Fails closed: anything unexpected is
#   exit 1 or 2, never 0.
# ---------------------------------------------------------------------------
set -Eeuo pipefail
umask 022

SELF_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
HAVEN_LIB_DIR="$(cd -- "${SELF_DIR}/../scripts/lib" && pwd)"
# shellcheck source=scripts/lib/haven-env.sh
source "${HAVEN_LIB_DIR}/haven-env.sh"
# shellcheck source=scripts/lib/persona-reservations.sh
source "${HAVEN_LIB_DIR}/persona-reservations.sh"

EXIT_BLOCKED=4
EXIT_BUSY=75
MAX_PERSONAS=20

REQUEST_FILE="${HAVEN_WORK_DIR}/forget-request"
RESULT_FILE="${HAVEN_WORK_DIR}/forget-result"
LOCK_FILE="${HAVEN_WORK_DIR}/forget.lock"
# Only the root-owned check is relaxed for fixtures, and only with this flag.
REQUEST_OWNER_UID=0
[[ "${HAVEN_FORGET_TEST:-}" == 1 ]] && REQUEST_OWNER_UID="$(id -u)"

PERSONAS=()
WORKDIR=""

# shellcheck disable=SC2329  # invoked by the EXIT trap
cleanup() {
  local rc=$?
  [[ -n "$WORKDIR" && -d "$WORKDIR" ]] && rm -rf -- "$WORKDIR"
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

say() { printf 'backup-forget: %s\n' "$*"; }
event() {
  local name="$1"; shift
  printf 'EVENT ts=%s event=%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$*" \
    >> "${BACKUP_LOG:-/dev/null}" 2>/dev/null || true
}

# Write the result file atomically. $1 = exit code, $2 = status, $3 = reason.
# The status and reason apply to every named persona (one restic pass covers all).
write_result() {
  local rc="$1" status="$2" reason="$3" tmp p
  tmp="$(mktemp "${RESULT_FILE}.XXXXXX")" || return 1
  {
    printf 'time=%s exit=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$rc"
    if (( ${#PERSONAS[@]} == 0 )); then
      printf 'request=refused status=%s reason=%s\n' "$status" "$reason"
    fi
    for p in "${PERSONAS[@]}"; do
      printf 'persona=%s status=%s reason=%s\n' "$p" "$status" "$reason"
    done
  } > "$tmp" || { rm -f -- "$tmp"; return 1; }
  if ! chmod 0644 "$tmp" || ! mv -f -- "$tmp" "$RESULT_FILE"; then rm -f -- "$tmp"; return 1; fi
}

# finish <exit code> <status> <reason>: record the outcome and stop.
finish() {
  local rc="$1" status="$2" reason="$3"
  event "forget_result" "status=${status}" "reason=${reason}" "exit=${rc}" "personas=${#PERSONAS[@]}"
  if ! write_result "$rc" "$status" "$reason"; then
    say "could not write the result file"
    (( rc == 0 )) && rc=1
  fi
  say "${status} (${reason})"
  exit "$rc"
}

# --- Names ------------------------------------------------------------------
valid_persona() {
  persona_valid_name "$1" && [[ "$1" != canvas ]]
}

add_persona() {
  local p="$1" q
  valid_persona "$p" || finish 2 failed bad_request
  for q in "${PERSONAS[@]}"; do [[ "$q" != "$p" ]] || finish 2 failed bad_request; done
  PERSONAS+=("$p")
  (( ${#PERSONAS[@]} <= MAX_PERSONAS )) || { PERSONAS=(); finish 2 failed bad_request; }
}

read_request_file() {
  local f="$REQUEST_FILE" line size mode owner
  [[ -e "$f" || -L "$f" ]] || finish 2 failed no_request
  [[ ! -L "$f" ]] || { rm -f -- "$f"; finish 2 failed request_untrusted; }
  exec 8< "$f" || finish 2 failed request_untrusted
  # Inspect the file we actually opened, not the path.
  if [[ ! -f /proc/self/fd/8 ]]; then exec 8<&-; rm -f -- "$f"; finish 2 failed request_untrusted; fi
  owner="$(stat -L -c '%u' /proc/self/fd/8)"
  mode="$(stat -L -c '%a' /proc/self/fd/8)"
  size="$(stat -L -c '%s' /proc/self/fd/8)"
  if [[ "$owner" != "$REQUEST_OWNER_UID" ]] || (( (8#$mode & 8#022) != 0 )) || (( size > 1024 )); then
    exec 8<&-; rm -f -- "$f"; finish 2 failed request_untrusted
  fi
  local -a names=()
  while IFS= read -r line <&8 || [[ -n "$line" ]]; do names+=("$line"); done
  exec 8<&-
  rm -f -- "$f"   # read once, never replayed
  (( ${#names[@]} >= 1 )) || finish 2 failed bad_request
  for line in "${names[@]}"; do add_persona "$line"; done
}

if (( $# > 0 )); then
  for _a in "$@"; do add_persona "$_a"; done
  unset _a
else
  read_request_file
fi
(( ${#PERSONAS[@]} >= 1 )) || finish 2 failed bad_request

# --- Preconditions (all before anything is touched) --------------------------
[[ -n "${RESTIC_REPOSITORY:-}" && -n "${AWS_ACCESS_KEY_ID:-}" && -n "${AWS_SECRET_ACCESS_KEY:-}" &&
   -n "${RESTIC_PASSWORD_FILE:-}" && -r "${RESTIC_PASSWORD_FILE:-/nonexistent}" ]] ||
  finish 1 failed credentials_missing
command -v restic >/dev/null 2>&1 || finish 1 failed restic_missing

# A persona that still has a data directory is live: never remove its history.
# Best effort (an unreadable parent looks absent); the agent checks first too.
for _p in "${PERSONAS[@]}"; do
  if [[ -e "${HAVEN_DATA_DIR}/${_p}_data" || -L "${HAVEN_DATA_DIR}/${_p}_data" ]]; then
    finish 2 failed persona_still_present
  fi
done
unset _p

# One removal at a time (private lock; a second start is refused, not queued).
mkdir -p -- "$HAVEN_WORK_DIR" 2>/dev/null || true
exec 9> "$LOCK_FILE" || finish 1 failed state_unwritable
if ! flock -n 9; then
  say "busy (another_removal_running)"
  exit "$EXIT_BUSY"
fi
rm -f -- "$RESULT_FILE"   # never leave a stale result from an earlier run

# Never alongside the nightly backup or the integrity check. An unreadable state
# is treated as busy (fail closed).
if [[ "$HAVEN_BACKUP_MODE" == "system" ]]; then
  _units=(haven-backup-capture.service haven-backup-upload.service haven-backup-check.service)
else
  _units=(haven-backup.service haven-check.service)
fi
for _u in "${_units[@]}"; do
  _state="$(systemctl "$HAVEN_BACKUP_SYSTEMCTL_SCOPE" show -p ActiveState --value -- "$_u" 2>/dev/null || true)"
  case "$_state" in
    inactive|failed) ;;
    *) finish "$EXIT_BUSY" busy nightly_backup_active ;;
  esac
done
unset _units _u _state

# --- restic ------------------------------------------------------------------
WORKDIR="$(mktemp -d)"
RESTIC_OUT="${WORKDIR}/restic.out"
BACKUP_HOST="${BACKUP_HOST:-${RESTIC_HOST:-$(hostname -s)}}"
if [[ -n "${RESTIC_CACHE_DIR:-}" ]]; then export RESTIC_CACHE_DIR; fi

# Run restic with all output captured privately, then classify the failure by
# fixed patterns. Sets STAGE_STATUS/STAGE_REASON. Nothing from restic is printed.
run_restic() {  # run_restic <stage> <restic args...>
  local stage="$1" rc=0; shift
  restic "$@" > "$RESTIC_OUT" 2>&1 || rc=$?
  (( rc == 0 )) && return 0
  if (( rc == 11 )) || grep -qiE 'repository is already locked|unable to create lock' "$RESTIC_OUT"; then
    finish "$EXIT_BUSY" busy "repository_locked_${stage}"
  fi
  if grep -qiE 'AccessDenied|Access Denied|Forbidden|status code:? ?403|ObjectLock|Object Lock|object is locked|retention' "$RESTIC_OUT"; then
    finish "$EXIT_BLOCKED" blocked_object_lock "delete_denied_${stage}"
  fi
  finish 1 failed "${stage}_failed"
}

excludes=()
for _p in "${PERSONAS[@]}"; do
  excludes+=(--exclude "/**/files/personas/${_p}")
  # The persona's declaration (env/personas/<name>.env) goes with its data.
  excludes+=(--exclude "/**/env/personas/${_p}.env")
done
unset _p

say "rewriting snapshots for ${#PERSONAS[@]} persona(s)"
run_restic rewrite rewrite --forget --host "$BACKUP_HOST" --tag haven --tag hybrid-ai "${excludes[@]}"
say "pruning"
run_restic prune prune
finish 0 removed rewrite_and_prune_ok
