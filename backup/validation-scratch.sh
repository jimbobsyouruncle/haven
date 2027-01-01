#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: backup/validation-scratch.sh
# PURPOSE (plain English):
#   What every backup check and test restore shares (#667, ADR-0011 amendment):
#   the one encrypted scratch directory, how a routine confirms it may write
#   there, and how leftovers are removed. Source it after haven-env.sh; do not
#   run it. The directory is created and crypto-erased by the root helper
#   backup-staging.sh under a new key for every run.
#
#   A unit sets HAVEN_VALIDATION_RUN (restore-test or check): root prepared
#   the directory before the routine started. A run by hand needs root and
#   calls the helper itself. Anything else gets no scratch directory: there is
#   no plaintext or persistent-cache fallback.
# ---------------------------------------------------------------------------

VALIDATION_DIR=/var/lib/haven-backup/.validation
VALIDATION_CONTROL_DIR=/run/haven-backup-control
_VS_HERE="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
_VS_KEYS_TOOL="${_VS_HERE}/../scripts/persona-keys.py"
_VS_HELPER="${_VS_HERE}/backup-staging.sh"
# Only the test flag may relocate host paths or swap the key tool for a stub.
if [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 ]]; then
  [[ -z "${HAVEN_VALIDATION_DIR:-}" ]] || VALIDATION_DIR="$HAVEN_VALIDATION_DIR"
  [[ -z "${HAVEN_BACKUP_CONTROL_DIR:-}" ]] || VALIDATION_CONTROL_DIR="$HAVEN_BACKUP_CONTROL_DIR"
  [[ -z "${HAVEN_PERSONA_KEYS_TOOL:-}" ]] || _VS_KEYS_TOOL="$HAVEN_PERSONA_KEYS_TOOL"
fi
VALIDATION_RECORD="${VALIDATION_CONTROL_DIR}/validation"
VALIDATION_ENCRYPTED=no
VALIDATION_ERASED=no
_VS_MANUAL=0

# What a caller records about this run's scratch directory: yes or no.
_vs_encrypted() { printf '%s' "$VALIDATION_ENCRYPTED"; }
_vs_erased() { printf '%s' "$VALIDATION_ERASED"; }

_vs_may_prepare() { (( EUID == 0 )) || [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 ]]; }

_vs_read() { # <file>: its one line, or nothing
  local line=""
  if [[ -f "$1" && ! -L "$1" ]]; then IFS= read -r line < "$1" || true; fi
  printf '%s' "$line"
}

# Point this run's restic cache and every temporary file into the scratch
# directory. Returns 0 when it is encrypted and this run's, 75 when another
# validation run is using it, 1 otherwise (the caller then writes nothing).
# A by-hand run must call _vs_close on every exit path.
_vs_open() {
  local run="${HAVEN_VALIDATION_RUN:-}" rc=0 state=""
  if [[ -n "$run" ]]; then
    [[ "$(_vs_read "${VALIDATION_RECORD}.refused")" != "${INVOCATION_ID:-none}" ]] || return 75
    [[ "$(_vs_read "${VALIDATION_RECORD}.owner")" == "${run} ${INVOCATION_ID:-none}" ]] || return 1
  else
    _vs_may_prepare || return 1
    _VS_MANUAL=1
    # A direct child, so the helper records THIS shell as the owner.
    "$_VS_HELPER" prepare-scratch manual >&2 || rc=$?
    (( rc == 0 )) || return "$(( rc == 75 ? 75 : 1 ))"
  fi
  state="$(python3 -IB "$_VS_KEYS_TOOL" staging-status "$VALIDATION_DIR" "$VALIDATION_RECORD" 2>/dev/null)" || return 1
  [[ "$state" == encrypted ]] || return 1
  mkdir -m 0700 -- "$VALIDATION_DIR/cache" "$VALIDATION_DIR/tmp" || return 1
  export RESTIC_CACHE_DIR="$VALIDATION_DIR/cache"
  export TMPDIR="$VALIDATION_DIR/tmp" SQLITE_TMPDIR="$VALIDATION_DIR/tmp"
  VALIDATION_ENCRYPTED=yes
}

# By hand only: crypto-erase the scratch directory. A unit's own ExecStopPost
# does this as root. VALIDATION_ERASED is yes only when the helper confirmed the
# key absent. Returns non-zero when the clean-up failed.
_vs_close() {
  (( _VS_MANUAL )) || return 0
  _VS_MANUAL=0
  local rc=0 kind="" erased=""
  unset TMPDIR SQLITE_TMPDIR
  "$_VS_HELPER" destroy-scratch manual >&2 || rc=$?
  # 75: another run owns it, so there was nothing of ours to erase.
  (( rc != 75 )) || return 0
  if (( rc == 0 )); then
    read -r kind _ _ erased <<< "$(_vs_read "${VALIDATION_RECORD}.last")" || true
    [[ "$kind" != manual || "$erased" != yes ]] || VALIDATION_ERASED=yes
  fi
  return "$rc"
}

# True when nothing is mounted at or below <dir>.
_vs_no_mount_under() {
  local dir="$1" point rest
  while read -r _ _ _ _ point rest; do
    printf -v point '%b' "$point"
    [[ "$point" != "$dir" && "$point" != "$dir"/* ]] || return 1
  done < /proc/self/mountinfo
}

# Remove a real directory that is a direct child of a real parent. Never follows
# a symlink, never removes anything on or under a mount. 0 when nothing is left.
_vs_remove_tree() {
  local d="$1" parent
  [[ -n "$d" ]] || return 0
  parent="$(dirname -- "$d")"
  if [[ ! -L "$d" && -d "$d" && "$(realpath -e -- "$parent" 2>/dev/null)" == "$parent" &&
        "$(stat -c %d -- "$d")" == "$(stat -c %d -- "$parent")" ]] && _vs_no_mount_under "$d"; then
    chmod -R u+rwX -- "$d" 2>/dev/null || true
    rm -rf --one-file-system -- "$d" 2>/dev/null || true
  fi
  [[ ! -e "$d" && ! -L "$d" ]]
}
