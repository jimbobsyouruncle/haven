#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: backup/restore.sh
# PURPOSE (plain English):
#   Brings your data back after a disaster -- a failed disk, a new Pi, or an
#   accidental deletion. It walks you through picking a snapshot, downloads it,
#   and puts everything back where it belongs.
#
#   It is deliberately cautious. Restoring overwrites live data, so the script
#   stops the application first, moves anything currently there to a
#   timestamped safety copy, and asks you to type "RESTORE" before proceeding.
#
# SNAPSHOT LAYOUT (written by backup.sh):
#   databases/webui_data/...   SQLite snapshots, paths relative to the repo
#   databases/hermes_data/...  Hermes SQLite snapshots, paths relative to hermes_data
#   files/webui_data/...       uploads and non-DB vector data
#   files/hermes_data/...      durable Hermes state from the repo directory
#   hermes/                    ~/.hermes durable state
#   openhands/                 ~/.openhands state
#   host/  env/  MANIFEST.txt
#   Very old snapshots stored databases/ relative to webui_data instead; both
#   layouts are detected automatically.
#
# PRE-RESTORE SAFETY COPY (hermes_data.pre-restore-<stamp>):
#   Files overwritten under hermes_data, plus the sidecars of every database we
#   restore, are preserved here using ONE layout: every path is relative to
#   hermes_data (e.g. config.yaml, profiles/<p>/state.db, and each moved
#   <db>-wal / <db>-shm / <db>-journal beside the path of the database it
#   belongs to).
#
# USAGE:
#   ./restore.sh                     interactive: pick from a list of snapshots
#   ./restore.sh --snapshot <id>     restore a specific snapshot
#   ./restore.sh --latest            restore the newest snapshot, still prompts
#   ./restore.sh --list              just list snapshots and exit
#   sudo ./restore.sh --test         restore to the encrypted scratch directory
#                                    and verify, touching nothing live. Its key
#                                    is destroyed afterwards (also on failure or
#                                    interruption). Runs weekly by itself.
#   sudo ./restore.sh --test --keep  same, but keep the encrypted copy until
#                                    --clean-scratch, the next run or a reboot.
#   ./restore.sh --scheduled         what haven-backup-restore-test.service runs:
#                                    --test plus the busy, disk-space and
#                                    repository checks, and the result file
#                                    ${HAVEN_WORK_DIR}/restore-test-result.
#   sudo ./restore.sh --clean-scratch  crypto-erase the scratch directory and
#                                    remove leftovers of earlier versions
#
# EVERYTHING A TEST RESTORE WRITES goes into one fscrypt directory under a new
# key (#667, ADR-0011): the restored files, the restic cache and temporary
# files. Without it the test writes nothing (reason=scratch_not_encrypted).
#
# PERSONA DATA IS NEVER RESTORED BY --test (ADR-0011, #398): files/personas is
# excluded from the restore.
# The scheduled run verifies those paths without writing them: it lists their
# metadata and reads a rotating share of the repository's data.
#
# RESTORING ONTO A BRAND-NEW PI:
#   1. Work through the Prerequisites in the main README.
#   2. git clone the repository.
#   3. Recreate the credential directory with your R2 credentials and the
#      repository password you stored in your password manager. In user mode
#      that is ~/.config/haven-backup/; in system mode the units read them
#      from the root-owned credstore, /etc/credstore/haven-backup/ (see
#      backup/README.md). Both resolve to HAVEN_BACKUP_CRED_DIR.
#   4. Run this script. It retains historical .env for review; revalidate canonical paths before using
#      your RunPod details.
#   5. Run ./install.sh
#   6. Re-pull your Ollama models -- weights are not backed up by design.
# ---------------------------------------------------------------------------
set -Eeuo pipefail

# Every host path comes from the ONE shared helper. With no settings, the
# resolved paths are exactly today's.
HAVEN_LIB_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../scripts/lib" && pwd)"
# shellcheck source=scripts/lib/haven-env.sh
source "${HAVEN_LIB_DIR}/haven-env.sh"
# shellcheck source=scripts/lib/userns-base.sh
source "${HAVEN_LIB_DIR}/userns-base.sh"
# shellcheck source=backup/validation-scratch.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/validation-scratch.sh"
cd "$HAVEN_APP_DIR" || exit 1

# Credentials come from HAVEN_BACKUP_CRED_DIR: the ONE setting that resolves
# to the root-owned credstore in system mode and to BACKUP_CONF_DIR in user mode,
# so a manual system-mode restore finds them where the units keep them.
R2_ENV_FILE="${HAVEN_BACKUP_CRED_DIR}/r2.env"
RESTIC_PW_FILE="${HAVEN_BACKUP_CRED_DIR}/repo-password"
# A systemd unit (haven-backup-restore-test.service) hands the same two files
# over with LoadCredential=; that private tmpfs takes precedence, as in backup.sh.
if [[ -n "${CREDENTIALS_DIRECTORY:-}" ]]; then
  R2_ENV_FILE="${CREDENTIALS_DIRECTORY}/r2.env"
  RESTIC_PW_FILE="${CREDENTIALS_DIRECTORY}/repo-password"
fi
RESTORE_WORK="$HAVEN_RESTORE_WORK_DIR"

# --- THE CONTROL: credentials must not sit inside the app/data/work trees ---
# Same boundary as backup.sh: the credential directory must not be swept up by
# a git operation or by the very data this script restores. Restore ALWAYS reads
# a credential file, so unlike a capture there is no phase to exempt.
path_within() { [[ "$1" == "$2" || "$1" == "$2"/* ]]; }
for _tree in "$HAVEN_APP_DIR" "$HAVEN_DATA_DIR" "$HAVEN_WORK_DIR"; do
  if [[ -z "${CREDENTIALS_DIRECTORY:-}" ]] && path_within "${HAVEN_BACKUP_CRED_DIR%/}" "${_tree%/}"; then
    printf '[ X ] HAVEN_BACKUP_CRED_DIR is inside %s.\n' "$_tree" >&2
    printf '     Backup credentials must live OUTSIDE the app, data and work directories.\n' >&2
    exit 1
  fi
done
unset _tree

# Every container that can touch webui_data or hermes_data, stopped by NAME so
# overlay services (OpenHands, Hermes) are included and a stale .env cannot
# block the stop. Order: front-ends first, Ollama last.
STACK_CONTAINERS=(haven-proxy haven-status haven-openhands hermes-agent open-webui ollama)

SNAPSHOT_ID=""
MODE="interactive"
TEST_RESTORE=0
KEEP_SCRATCH=0
SCHEDULED=0
CLEAN_SCRATCH=0
RECORD_SCRATCH=0
STAMP="$(date +%Y%m%d-%H%M%S)"
SAFETY=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --snapshot)
      [[ $# -ge 2 && -n "$2" && "$2" != -* ]] || { echo "--snapshot needs an id" >&2; exit 2; }
      SNAPSHOT_ID="$2"; MODE="direct"; shift 2 ;;
    --latest)   SNAPSHOT_ID="latest"; MODE="direct"; shift ;;
    --list)     MODE="list"; shift ;;
    --test)     TEST_RESTORE=1; shift ;;
    --keep)     KEEP_SCRATCH=1; shift ;;
    --scheduled) TEST_RESTORE=1; SCHEDULED=1; shift ;;
    --clean-scratch) CLEAN_SCRATCH=1; shift ;;
    # The restore-test unit's last step, after root destroyed the scratch key.
    --record-scratch) RECORD_SCRATCH=1; shift ;;
    -h|--help)  sed -n '2,56p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown argument: $1" >&2; exit 2 ;;
  esac
done
if (( TEST_RESTORE )); then MODE="test"; fi
# --keep is for a person inspecting by hand, never for the unattended run.
(( ! KEEP_SCRATCH )) || (( TEST_RESTORE && ! SCHEDULED )) || { echo "--keep needs --test (and is not allowed with --scheduled)" >&2; exit 2; }
(( ! CLEAN_SCRATCH )) || (( ! TEST_RESTORE && ! KEEP_SCRATCH )) || { echo "--clean-scratch takes no other option" >&2; exit 2; }
[[ "$MODE" != "direct" || -n "$SNAPSHOT_ID" ]] || { echo "--snapshot needs an id" >&2; exit 2; }

readonly MODE TEST_RESTORE KEEP_SCRATCH SCHEDULED CLEAN_SCRATCH
# Interactive selection assigns SNAPSHOT_ID after listing available snapshots.
if [[ "$MODE" != "interactive" ]]; then readonly SNAPSHOT_ID; fi

if [[ -t 1 ]]; then
  C_RST=$'\033[0m'; C_INF=$'\033[36m'; C_OK=$'\033[32m'
  C_WRN=$'\033[33m'; C_ERR=$'\033[31m'; C_DIM=$'\033[2m'
else
  C_RST=""; C_INF=""; C_OK=""; C_WRN=""; C_ERR=""; C_DIM=""
fi
log()  { printf '%s[ * ]%s %s\n'  "$C_INF" "$C_RST" "$*"; }
ok()   { printf '%s[ OK ]%s %s\n' "$C_OK"  "$C_RST" "$*"; }
warn() { printf '%s[ ! ]%s %s\n'  "$C_WRN" "$C_RST" "$*" >&2; }
hr()   { printf '%s%s%s\n' "$C_DIM" "------------------------------------------------------------" "$C_RST"; }

event() {
  local name="$1"; shift
  printf 'EVENT ts=%s event=%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$*" \
    | tee -a "$BACKUP_LOG" 2>/dev/null || true
}

die() {
  event "restore_failed" "detail=$(printf '%s' "$*" | tr -d '\n' | cut -c1-160)"
  printf '%s[ X ]%s %s\n' "$C_ERR" "$C_RST" "$*" >&2
  exit 1
}
trap 'die "Failed at line ${LINENO}: ${BASH_COMMAND}"' ERR

# --- Test-restore scratch handling (#523, #667) -------------------------------
# remove_scratch <dir>: remove ONLY a directory this script family creates: a
# .restore-test-* copy of an earlier version, directly under the given parents.
# Returns 0 when nothing is left at the path.
remove_scratch() {
  local d="$1"
  [[ -n "$d" ]] || return 0
  case "$(basename -- "$d")" in
    .restore-test-*|restore-*|restic-check-cache-*) _vs_remove_tree "$d" ;;
    *) return 1 ;;
  esac
}

# --clean-scratch: the encrypted directory, then plaintext copies and restic
# check caches that earlier versions or an interrupted check left behind.
if (( CLEAN_SCRATCH )); then
  trap - ERR
  if [[ "$HAVEN_BACKUP_MODE" == system ]]; then
    units=(haven-backup-capture haven-backup-upload haven-backup-cleanup haven-backup-check
           haven-backup-forget haven-backup-restore-test)
  else
    units=(haven-backup haven-check)
  fi
  for _u in "${units[@]}"; do
    case "$(systemctl "$HAVEN_BACKUP_SYSTEMCTL_SCOPE" show -p ActiveState --value -- "${_u}.service" 2>/dev/null || true)" in
      inactive|failed) ;;
      *) event "restore_test_scratch_refused" "reason=backup_unit_active"
         printf '[ X ] A backup unit is active (or its state is unknown). Nothing was removed.\n' >&2
         exit 1 ;;
    esac
  done
  left=0
  if [[ -e "$VALIDATION_DIR" || -L "$VALIDATION_DIR" || -e "$VALIDATION_RECORD" ]]; then
    if _vs_may_prepare; then
      "$_VS_HELPER" destroy-scratch manual || left=$(( left + 1 ))
    else
      warn "The encrypted scratch directory can only be destroyed as root."
      left=$(( left + 1 ))
    fi
  fi
  caches=("$RESTIC_CACHE_DIR" "${RESTIC_CACHE_DIR}-root")
  [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 ]] ||
    caches+=(/var/cache/haven-backup /var/cache/haven-backup-root)
  shopt -s nullglob
  for _d in "${HAVEN_WORK_DIR%/}"/.restore-test-* "$(dirname -- "$VALIDATION_DIR")"/.restore-test-*; do
    remove_scratch "$_d" || left=$(( left + 1 ))
  done
  for _c in "${caches[@]}"; do
    for _d in "${_c%/}"/restic-check-cache-*; do
      # Only real directories; a symlink or a file of that name is not restic's.
      [[ ! -d "$_d" || -L "$_d" ]] || remove_scratch "$_d" || left=$(( left + 1 ))
    done
  done
  event "restore_test_scratch_cleaned" "left=${left}"
  exit $(( left > 0 ? 1 : 0 ))
fi

# Result of the last scheduled run: fixed words and numbers only, no secrets.
RT_RESULT="${HAVEN_WORK_DIR}/restore-test-result"
RT_LOCK="${HAVEN_WORK_DIR}/restore-test.lock"

# Publish a new result file: fixed words and numbers only.
write_result() { # <text>
  local tmp
  tmp="$(mktemp "${RT_RESULT}.XXXXXX" 2>/dev/null)" || return 0
  printf '%s\n' "$1" > "$tmp"
  if ! chmod 0644 "$tmp" || ! mv -f -- "$tmp" "$RT_RESULT"; then rm -f -- "$tmp"; fi
}

# The unit's last step. The result says erased only when root's destroy of THIS
# invocation confirmed the key absent; anything else stays scratch_erased=no.
if (( RECORD_SCRATCH )); then
  trap - ERR
  read -r _kind _run _enc _erased <<< "$(_vs_read "${VALIDATION_RECORD}.last")" || true
  if [[ "${_kind:-}" == restore-test && "${_run:-}" == "${INVOCATION_ID:-none}" &&
        "${_erased:-}" == yes && -f "$RT_RESULT" && ! -L "$RT_RESULT" &&
        "$(sed -n 3p "$RT_RESULT")" == "run=${_run}" ]]; then
    write_result "$(sed '2s/ scratch_erased=no$/ scratch_erased=yes/' "$RT_RESULT")"
    event "restore_test_scratch" "scratch_encrypted=${_enc}" "scratch_erased=yes"
  fi
  exit 0
fi

RT_WRITE=0
RT_REASON="credentials"
RT_SNAP="unknown"
RT_PERSONA_PATHS=0
TEST_DIR=""

# EXIT trap for every test restore: the scratch copy never outlives the run
# (success, failure, TERM or INT), and a scheduled run records its result.
# shellcheck disable=SC2329  # invoked by the EXIT trap
test_exit() {
  local rc=$? removed=yes status=failed cleaned=yes
  trap - ERR EXIT
  if (( ! KEEP_SCRATCH )); then
    remove_scratch "$TEST_DIR" || removed=no
    _vs_close || { cleaned=no; removed=no; }
  elif [[ -n "$TEST_DIR" ]]; then
    removed=no
  else
    _vs_close || cleaned=no
  fi
  if (( RT_WRITE )); then
    (( rc != 0 )) || { status=success; RT_REASON=ok; }
    write_result "$(
      printf 'time=%s exit=%s status=%s reason=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$rc" "$status" "$RT_REASON"
      printf 'snapshot=%s databases_checked=%s databases_passed=%s persona_paths=%s scratch_removed=%s scratch_encrypted=%s scratch_erased=%s\n' \
        "$RT_SNAP" "${TOTAL:-0}" "${GOOD:-0}" "$RT_PERSONA_PATHS" "$removed" "$VALIDATION_ENCRYPTED" "$VALIDATION_ERASED"
      printf 'run=%s\n' "${INVOCATION_ID:-none}"
    )"
    event "restore_test_result" "status=${status}" "reason=${RT_REASON}" "scratch_removed=${removed}" \
          "scratch_encrypted=${VALIDATION_ENCRYPTED}"
  fi
  if [[ "$cleaned" == no ]] || { [[ "$removed" == no ]] && (( ! KEEP_SCRATCH )); }; then rc=1; fi
  exit "$rc"
}
if [[ "$MODE" == "test" ]]; then
  trap test_exit EXIT
  trap 'exit 143' TERM
  trap 'exit 130' INT
fi

# A scheduled run never overlaps another restore test or the nightly backup
# units. An unreadable unit state counts as busy (fail closed). Busy exits 75
# and leaves the previous result untouched.
if (( SCHEDULED )); then
  mkdir -p -- "$HAVEN_WORK_DIR"
  exec 9> "$RT_LOCK" || die "Cannot open the restore-test lock."
  _busy=""
  flock -n 9 || _busy="another_restore_test"
  if [[ -z "$_busy" ]]; then
    if [[ "$HAVEN_BACKUP_MODE" == "system" ]]; then
      _units=(haven-backup-capture.service haven-backup-upload.service haven-backup-check.service haven-backup-forget.service)
    else
      _units=(haven-backup.service haven-check.service)
    fi
    for _u in "${_units[@]}"; do
      case "$(systemctl "$HAVEN_BACKUP_SYSTEMCTL_SCOPE" show -p ActiveState --value -- "$_u" 2>/dev/null || true)" in
        inactive|failed) ;;
        *) _busy="backup_unit_active"; break ;;
      esac
    done
  fi
  if [[ -n "$_busy" ]]; then
    event "restore_test_busy" "reason=${_busy}"
    printf '[ ! ] Restore test skipped: busy (%s). Nothing changed.\n' "$_busy" >&2
    exit 75
  fi
  unset _busy _units _u
fi

# The encrypted scratch directory, before anything restic or this script could
# write. Another run using it is "busy"; no encryption means no test.
if [[ "$MODE" == "test" ]]; then
  _scratch=0
  _vs_open || _scratch=$?
  if (( _scratch == 75 )); then
    _VS_MANUAL=0
    event "restore_test_busy" "reason=another_validation_run"
    printf '[ ! ] Restore test skipped: busy (another validation run). Nothing changed.\n' >&2
    exit 75
  fi
  (( ! SCHEDULED )) || RT_WRITE=1
  if (( _scratch != 0 )); then
    RT_REASON="scratch_not_encrypted"
    die "No encrypted scratch directory (reason=scratch_not_encrypted); nothing was restored. Run as root, on ext4 with encryption."
  fi
  unset _scratch
fi

# Ask a y/N question on the terminal. Returns 0 for yes.
confirm_yes() {
  local ans=""
  read -r -p "$1 [y/N]: " ans < /dev/tty || true
  [[ "${ans,,}" == "y" ]]
}

# --- Credentials -----------------------------------------------------------
[[ -f "$R2_ENV_FILE" ]] || die "No credentials at ${R2_ENV_FILE}.
If this is a rebuilt Pi, recreate that file with your R2 keys and repository
password before running this script. See backup/README.md."
[[ -f "$RESTIC_PW_FILE" ]] || die "No repository password at ${RESTIC_PW_FILE}."

# SECURITY: parsed line by line rather than sourced. 'source' executes the
# file as shell code, so a value containing $(...) would run as a command.
while IFS= read -r _line || [[ -n "$_line" ]]; do
  [[ "$_line" =~ ^[[:space:]]*# ]] && continue
  [[ "$_line" =~ ^[[:space:]]*$ ]] && continue
  if [[ "$_line" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
    _k="${BASH_REMATCH[1]}"; _v="${BASH_REMATCH[2]}"
    _v="${_v%\"}"; _v="${_v#\"}"; _v="${_v%\'}"; _v="${_v#\'}"
    # Credential files configure the R2 client, never shell/restore controls.
    case "$_k" in
      RESTIC_REPOSITORY|AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|AWS_DEFAULT_REGION|AWS_REGION|AWS_SESSION_TOKEN) ;;
      *) continue ;;
    esac
    printf -v "$_k" '%s' "$_v"; export "${_k?}"
  fi
done < "$R2_ENV_FILE"
unset _line _k _v
export RESTIC_PASSWORD_FILE="$RESTIC_PW_FILE"

command -v restic >/dev/null 2>&1 || die "restic is not installed."
restic snapshots >/dev/null 2>&1 || die "Cannot reach the repository. Check credentials and network."

# Count DB files and how many pass SQLite's own integrity check.
# Sets TOTAL, GOOD, UNVERIFIED. Prints per-file results when $2 == verbose.
verify_databases() {
  local dir="$1" verbose="${2:-}" db
  TOTAL=0; GOOD=0; UNVERIFIED=0
  while IFS= read -r -d '' db; do
    TOTAL=$(( TOTAL + 1 ))
    if ! command -v sqlite3 >/dev/null 2>&1; then
      GOOD=$(( GOOD + 1 )); UNVERIFIED=1; continue
    fi
    if [[ "$(sqlite3 "$db" 'PRAGMA integrity_check;' 2>/dev/null | head -n1)" == "ok" ]]; then
      GOOD=$(( GOOD + 1 ))
      [[ "$verbose" == "verbose" ]] && printf '    %sOK%s  %s\n' "$C_OK" "$C_RST" "${db#"${dir}/"}"
    else
      [[ "$verbose" == "verbose" ]] && printf '    %sBAD%s %s\n' "$C_ERR" "$C_RST" "${db#"${dir}/"}"
    fi
  done < <(find "$dir" -type f \( -name '*.db' -o -name '*.sqlite' -o -name '*.sqlite3' \) -print0)
  return 0
}

check_persona_reservations() {
  local root="$1" record="$1/env/persona-identities"
  if [[ -e "$record" || -L "$record" ]]; then
    # shellcheck source=scripts/lib/persona-reservations.sh
    source "${HAVEN_LIB_DIR}/persona-reservations.sh"
    [[ -f "$record" && "$(realpath -e -- "$record")" == "$record" &&
       "$(stat -c '%a:%h' -- "$record")" == 600:1 ]] || die "Unsafe staged persona identity reservations."
    persona_validate_reservations "$record" || die "Invalid staged persona identity reservations."
    ok "Persona identity reservations are present in the staged snapshot."
  elif [[ -f "$root/MANIFEST.txt" && ! -L "$root/MANIFEST.txt" ]] &&
       grep -Eq '^persona_identities[[:space:]]*:[[:space:]]*complete$' "$root/MANIFEST.txt"; then
    die "Snapshot's recorded persona identity reservations are missing."
  elif [[ -f "$root/MANIFEST.txt" && ! -L "$root/MANIFEST.txt" ]] &&
       grep -Eq '^persona_identities[[:space:]]*:[[:space:]]*incomplete$' "$root/MANIFEST.txt"; then
    warn "Snapshot has incomplete persona identity reservations. Use a verified record for identity recovery."
  fi
  if [[ -f "$root/MANIFEST.txt" && ! -L "$root/MANIFEST.txt" ]] &&
     grep -Eq '^persona_skipped[[:space:]]*:[[:space:]]*[a-z][a-z0-9-]*:(locked|unverified|unstaged)' "$root/MANIFEST.txt"; then
    warn "Snapshot skipped locked, unverified or unstaged encrypted personas; their data is not in it (see persona_skipped in MANIFEST.txt)."
  fi
}

check_canvas_copy() {
  local root="$1" data="$1/files/canvas_data" key="$1/env/canvas-state-key" path
  CANVAS_SNAPSHOT=0
  if [[ ! -e "$data" && ! -L "$data" && ! -e "$key" && ! -L "$key" ]]; then
    if [[ -f "$root/MANIFEST.txt" && ! -L "$root/MANIFEST.txt" ]] &&
       grep -Eq '^canvas_capture[[:space:]]*:[[:space:]]*complete$' "$root/MANIFEST.txt"; then
      die "Snapshot's recorded Canvas capture is missing."
    fi
    return 0
  fi
  for path in "$data/persona" "$data/projects"; do
    [[ -d "$path" && "$(realpath -e -- "$path")" == "$path" ]] ||
      die "Snapshot lacks a complete, confined Canvas tree."
  done
  local key_value
  [[ -f "$key" && "$(realpath -e -- "$key")" == "$key" &&
     "$(stat -c '%a' -- "$key")" == 600 ]] || die "Snapshot lacks its protected Canvas settings key."
  key_value="$(< "$key")"
  [[ "$key_value" =~ ^[A-Za-z0-9+/]{43}=$ ]] || die "Snapshot Canvas settings key has an invalid format."
  unset key_value
  CANVAS_SNAPSHOT=1
  ok "Canvas persona, worktrees and settings key are present in the staged snapshot."
  if [[ ! -f "$root/MANIFEST.txt" || -L "$root/MANIFEST.txt" ]] ||
     ! grep -Eq '^canvas_capture[[:space:]]*:[[:space:]]*complete$' "$root/MANIFEST.txt"; then
    die "Snapshot has no complete Canvas capture record."
  fi
}

# The standalone Canvas is retired (#566): restoring only puts its files back.
# Nothing runs them. The ids come from the stack settings, else the snapshot.
canvas_restore_ids() {
  local root="$1" ids
  ids="$(_haven_file_get "$HAVEN_STACK_ENV_FILE" CANVAS_UID):$(_haven_file_get "$HAVEN_STACK_ENV_FILE" CANVAS_GID)"
  if [[ "$ids" == : ]]; then
    ids="$(sed -n 's/^canvas_owner[[:space:]]*:[[:space:]]*//p' "$root/MANIFEST.txt")"
  fi
  [[ "$ids" =~ ^[1-9][0-9]*:[1-9][0-9]*$ ]] || return 1
  printf '%s\n' "$ids"
}

restore_canvas() (
  local live="$HAVEN_DATA_DIR/canvas_data" prepared="" safety="" part writers
  trap '
    if [[ -n "$safety" && -d "$safety/previous" && ! -e "$live" && ! -L "$live" ]]; then
      mv -T -- "$safety/previous" "$live" || warn "Canvas safety copy needs manual recovery."
    fi
    if [[ -n "$prepared" ]]; then rm -rf -- "$prepared"; fi
  ' EXIT
  trap 'exit 129' HUP
  trap 'exit 130' INT
  trap 'exit 143' TERM
  prepared="$(mktemp -d "$HAVEN_DATA_DIR/.canvas-restore.XXXXXXXX")"
  for part in persona projects; do
    mkdir -m 0700 -- "$prepared/$part"
    rsync -ax --safe-links --no-devices --no-specials --chown="$(( ${CANVAS_IDS%:*} + ${USERNS_BASE:-0} )):$(( ${CANVAS_IDS#*:} + ${USERNS_BASE:-0} ))" \
      --chmod=Du=rwx,Dgo=,Fu+rw,Fgo= -- "$STAGED_ROOT/files/canvas_data/$part/" \
      "$prepared/$part/" >/dev/null 2>&1 || die "Canvas restore preparation failed."
  done
  install -m 0600 -- "$STAGED_ROOT/env/canvas-state-key" "$prepared/settings-key.recovered"
  writers="$(docker ps --filter 'name=^/haven-canvas$' --format '{{.Names}}')" ||
    die "Could not confirm no Canvas container is running."
  [[ -z "$writers" ]] || die "Stop the haven-canvas container before restoring its data."
  if [[ -e "$live" || -L "$live" ]]; then
    [[ -d "$live" && ! -L "$live" ]] || die "Canvas destination is not a private directory."
    safety="$(mktemp -d "$HAVEN_DATA_DIR/canvas_data.pre-restore.XXXXXXXX")"
    mv -T -- "$live" "$safety/previous"
  fi
  mv -T -- "$prepared" "$live"
  prepared=""
  event "canvas_restore" "status=complete"
  ok "Canvas data restored${safety:+; previous state kept under $(basename "$safety")}."
  log "No service uses it. Its settings key is in canvas_data/settings-key.recovered."
  if [[ -z "$(_haven_file_get "$HAVEN_STACK_ENV_FILE" CANVAS_UID)" ]]; then
    warn "Add CANVAS_UID=${CANVAS_IDS%:*} and CANVAS_GID=${CANVAS_IDS#*:} to the stack settings so backups keep capturing this data."
  fi
)

# ---------------------------------------------------------------------------
# --list
# ---------------------------------------------------------------------------
if [[ "$MODE" == "list" ]]; then
  hr; printf '  Available snapshots\n'; hr
  restic snapshots --tag haven --tag hybrid-ai
  exit 0
fi

# ---------------------------------------------------------------------------
# --test : rehearsal
#
# The only backup you can trust is one you have restored. This performs a
# complete restore into a scratch directory and runs SQLite's integrity check
# against the recovered databases. It touches nothing live.
# ---------------------------------------------------------------------------
if [[ "$MODE" == "test" ]]; then
  mkdir -p "$HAVEN_WORK_DIR"

  # Resolve the snapshot once and test exactly that one, so the result always
  # names what was restored. 'restic ls' picks "latest" as 'restic restore' does
  # and prints the snapshot first. 'restic snapshots --latest 1' does not: it
  # returns one snapshot per host and path, the oldest group first.
  RT_REASON="snapshot_lookup"
  _header="$(restic ls --json "${SNAPSHOT_ID:-latest}" --tag haven --tag hybrid-ai 2>/dev/null | awk 'NR == 1')" \
    || die "Could not read the snapshot to test."
  [[ "$_header" =~ \"short_id\":\ *\"([0-9a-f]{8})\" ]] || die "Could not identify the snapshot to test."
  RT_SNAP="${BASH_REMATCH[1]}"
  unset _header
  # An id given by the caller is used as given.
  TEST_SNAPSHOT="${SNAPSHOT_ID:-latest}"
  [[ "$TEST_SNAPSHOT" != latest ]] || TEST_SNAPSHOT="$RT_SNAP"

  # DISK-SPACE GUARD: never fill the data filesystem. The size is the whole
  # snapshot (personas included), so the estimate is an upper bound. An unknown
  # size or too little room refuses the test.
  RT_REASON="disk_space"
  _size="$(restic stats --mode restore-size --json "$TEST_SNAPSHOT" --tag haven --tag hybrid-ai 2>/dev/null \
    | grep -o '"total_size": *[0-9]*' | grep -o '[0-9]*$' | head -n1 || true)"
  [[ "$_size" =~ ^[0-9]+$ ]] || die "Could not determine the restore size; refusing the test restore."
  _avail="$(df -B1 --output=avail -- "$VALIDATION_DIR" 2>/dev/null | tail -n1 | tr -d '[:space:]' || true)"
  [[ "$_avail" =~ ^[0-9]+$ ]] || die "Could not read the free space; refusing the test restore."
  _margin=$(( _size / 10 > 1073741824 ? _size / 10 : 1073741824 ))
  (( _avail >= _size + _margin )) || die "Not enough free space for a test restore (needs the snapshot size plus a margin); refusing."
  unset _size _avail _margin

  RT_REASON="restore_failed"
  TEST_DIR="$(mktemp -d "${VALIDATION_DIR}/restore-XXXXXXXXXX")"
  log "Test restore into ${TEST_DIR} (nothing live is touched)..."
  # files/personas is never restored (ADR-0011, #398). The scheduled run
  # verifies those paths below instead.
  restic restore "$TEST_SNAPSHOT" --tag haven --tag hybrid-ai --target "$TEST_DIR" \
    --exclude '/**/files/personas' || die "Test restore failed."

  # Fail closed if any persona tree landed anyway: the scratch copy is removed
  # by the exit trap and the run is a failure.
  RT_REASON="persona_plaintext"
  if [[ -n "$(find "$TEST_DIR" -path '*/files/personas' -print -quit 2>/dev/null)" ]]; then
    die "Persona data was restored into the test scratch; removing it and failing."
  fi

  RT_REASON="no_databases"
  STAGED="$(find "$TEST_DIR" -type d -name databases | head -n1)"
  [[ -n "$STAGED" ]] || die "Restored data contains no databases/ directory."
  RT_REASON="identity_or_canvas_check"
  check_persona_reservations "$(dirname "$STAGED")"
  check_canvas_copy "$(dirname "$STAGED")"

  if ! command -v sqlite3 >/dev/null 2>&1; then
    warn "sqlite3 is not installed, so database integrity cannot be verified."
    warn "The download itself succeeded. Install it for a real test:"
    printf '      sudo apt-get install -y sqlite3\n\n'
    event "restore_test_unverified" "reason=sqlite3_missing"
    RT_REASON="sqlite3_missing"
    exit 1
  fi

  RT_REASON="integrity_failed"
  log "Verifying recovered databases..."
  verify_databases "$STAGED" verbose

  hr
  MANIFEST="$(find "$TEST_DIR" -name MANIFEST.txt | head -n1)"
  if [[ -f "$MANIFEST" ]]; then cat "$MANIFEST"; fi
  hr

  if (( TOTAL > 0 && GOOD == TOTAL )); then
    event "restore_test_success" "databases=${TOTAL}"
    ok "All ${TOTAL} database(s) passed integrity checks. Your backups are restorable."
  else
    event "restore_test_failed" "databases=${TOTAL}" "passed=${GOOD}" "severity=critical"
    die "Only ${GOOD}/${TOTAL} databases verified. Investigate before relying on these backups."
  fi

  if (( SCHEDULED )); then
    # Persona trees were not restored. List their metadata (no file contents),
    # then read a rotating 1/20th of the repository's data, so every blob,
    # persona data included, is read within 20 weekly runs. restic's output is
    # discarded: nothing from it reaches the log.
    RT_REASON="persona_verify"
    RT_PERSONA_PATHS="$(restic ls --json "$TEST_SNAPSHOT" --tag haven --tag hybrid-ai 2>/dev/null \
      | awk '/\/files\/personas\//{c++} END{print c+0}')" || die "Could not list the snapshot's persona paths."
    RT_REASON="repo_check_failed"
    restic check --read-data-subset="$(( (10#$(date +%V) % 20) + 1 ))/20" >/dev/null 2>&1 \
      || die "The repository data check failed. Do not trust these backups until resolved."
  fi

  if (( KEEP_SCRATCH )); then
    printf '  Encrypted scratch copy kept at %s (persona data excluded)\n' "$TEST_DIR"
    printf '  Destroy it when finished: sudo ./backup/restore.sh --clean-scratch\n\n'
  else
    log "Scratch copy will be removed."
  fi
  exit 0
fi

# ---------------------------------------------------------------------------
# Interactive snapshot selection
# ---------------------------------------------------------------------------
if [[ "$MODE" == "interactive" ]]; then
  hr; printf '  Available snapshots\n'; hr
  restic snapshots --tag haven --tag hybrid-ai --compact
  hr
  read -r -p "  Snapshot ID to restore (or 'latest'): " SNAPSHOT_ID < /dev/tty
  [[ -n "$SNAPSHOT_ID" ]] || die "No snapshot selected."
fi

# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------
log "Downloading snapshot ${SNAPSHOT_ID}..."
rm -rf "$RESTORE_WORK"; mkdir -p "$RESTORE_WORK"; chmod 700 "$RESTORE_WORK"
# files/personas is never downloaded: this scratch directory is unencrypted storage
# and a full restore never uses persona trees (a persona is restored from its
# snapshot with the steps in README.md, into its own encrypted directory). #561.
# files/kanidm (the login database, #682) is not downloaded either: it has its
# own restore, and must never be copied into an application's data directory.
restic restore "$SNAPSHOT_ID" --tag haven --tag hybrid-ai --target "$RESTORE_WORK" \
  --exclude '/**/files/personas' --exclude '/**/files/kanidm' || die "Download failed."
if [[ -n "$(find "$RESTORE_WORK" -path '*/files/kanidm' -print -quit 2>/dev/null)" ]]; then
  rm -rf -- "$RESTORE_WORK"
  die "The login database was downloaded into the restore scratch; it was removed and the restore stopped."
fi
if [[ -n "$(find "$RESTORE_WORK" -path '*/files/personas' -print -quit 2>/dev/null)" ]]; then
  rm -rf -- "$RESTORE_WORK"
  die "Persona data was downloaded into unencrypted scratch storage; it was removed and the restore stopped."
fi

# Restored files must belong to the ids this host's containers run as: base + id
# under userns-remap (ADR-0013), plain ids otherwise.
USERNS_BASE="$(haven_userns_base)" || die "The mapped-ID offset is unsafe or invalid; nothing was changed."
(( USERNS_BASE == 0 || EUID == 0 )) || die "Restoring under userns-remap requires root."
# Who a container's root is on this host: the invoking user, or the mapped root.
CONTAINER_ROOT_OWNER="$(id -u):$(id -g)"
if (( USERNS_BASE != 0 )); then CONTAINER_ROOT_OWNER="$USERNS_BASE:$USERNS_BASE"; fi
STAGED="$(find "$RESTORE_WORK" -type d -name databases | head -n1)"
[[ -n "$STAGED" ]] || die "Snapshot has no databases/ directory. Wrong snapshot?"
STAGED_ROOT="$(dirname "$STAGED")"
check_persona_reservations "$STAGED_ROOT"
check_canvas_copy "$STAGED_ROOT"
if (( CANVAS_SNAPSHOT )); then
  (( EUID == 0 )) || die "Restoring Canvas data requires root."
  CANVAS_IDS="$(canvas_restore_ids "$STAGED_ROOT")" ||
    die "Neither the stack settings nor the snapshot records the Canvas ids."
fi

# Repo-relative layout (databases/webui_data/... or databases/hermes_data/...)
# vs legacy (databases/webui.db, i.e. relative to webui_data).
if [[ -d "${STAGED}/webui_data" || -d "${STAGED}/hermes_data" ]]; then
  DB_DEST_ROOT="$HAVEN_DATA_DIR"
  LAYOUT="repo-relative"
else
  DB_DEST_ROOT="${HAVEN_DATA_DIR}/webui_data"
  LAYOUT="legacy"
fi

hr
if [[ -f "${STAGED_ROOT}/MANIFEST.txt" ]]; then cat "${STAGED_ROOT}/MANIFEST.txt"; fi
printf '  detected layout    : %s\n' "$LAYOUT"
hr

# --- Verify BEFORE overwriting anything ------------------------------------
log "Verifying recovered databases before touching live data..."
verify_databases "$STAGED"

if (( TOTAL == 0 )); then
  die "No databases found in the snapshot."
elif (( GOOD < TOTAL )); then
  warn "Only ${GOOD}/${TOTAL} databases passed integrity checks."
  read -r -p "  Continue anyway? Type YES to proceed: " c < /dev/tty
  [[ "$c" == "YES" ]] || die "Aborted by user."
elif (( UNVERIFIED )); then
  warn "sqlite3 is not installed, so integrity could NOT be verified."
  warn "Install it (sudo apt-get install -y sqlite3) for a safer restore."
else
  ok "${TOTAL}/${TOTAL} databases verified."
fi

# --- Confirm ---------------------------------------------------------------
hr
printf '  %sThis will replace the live contents of webui_data and hermes_data.%s\n' "$C_WRN" "$C_RST"
printf '  Current data will be preserved aside, not deleted.\n'
if (( CANVAS_SNAPSHOT )); then printf '  Canvas persona state and projects will also be replaced.\n'; fi
printf '  All containers will be stopped for the duration.\n'
hr
read -r -p "  Type RESTORE to proceed: " confirm < /dev/tty
[[ "$confirm" == "RESTORE" ]] || die "Aborted by user."
if (( CANVAS_SNAPSHOT )); then restore_canvas; fi

# ---------------------------------------------------------------------------
# Stop the application
#
# More than one container touches the data being replaced: open-webui writes
# webui.db and Chroma, the proxy writes Caddy state into $HAVEN_CADDY_DATA_DIR
# ($HAVEN_DATA_DIR/caddy), the status page holds a read handle on webui.db, and
# Hermes writes hermes_data.
# Stopping everything is robust to future containers being added.
# ---------------------------------------------------------------------------
if command -v docker >/dev/null 2>&1; then
  log "Stopping all containers for a clean restore..."
  for c in "${STACK_CONTAINERS[@]}"; do
    docker inspect "$c" >/dev/null 2>&1 || continue
    docker stop "$c" >/dev/null 2>&1 || warn "Could not stop ${c}; make sure it is not writing data."
  done
  sleep 3
  ok "Stack stopped."
fi

# --- Move existing data aside ----------------------------------------------
# webui_data is replaced wholesale, so it is simply moved aside.
if [[ -d "${HAVEN_DATA_DIR}/webui_data" ]]; then
  SAFETY="${HAVEN_DATA_DIR}/webui_data.pre-restore-${STAMP}"
  log "Preserving current data at $(basename "$SAFETY")"
  mv "${HAVEN_DATA_DIR}/webui_data" "$SAFETY"
  event "pre_restore_snapshot_kept" "path=$(basename "$SAFETY")"
fi
mkdir -p "${HAVEN_DATA_DIR}/webui_data"

# hermes_data is ONLY ever merged, never moved wholesale: it holds large,
# rebuildable excluded directories (tools/, hermes-agent/, ...) that must never
# be disturbed, and live files absent from the backup must survive. Overwritten
# files are preserved under hermes_data.pre-restore-<stamp>, and the rsync has
# no --delete flag. Everything preserved there uses ONE layout: every path is
# relative to hermes_data, so a preserved database lands at
# <dir>/profiles/<p>/state.db, never <dir>/hermes_data/profiles/<p>/state.db.
HERMES_BACKUP_DIR=""
RESTORED_HERMES_FILES=0

# Map a repo-relative live Hermes path to its place in the pre-restore dir, by
# stripping the hermes_data/ prefix (the one layout used for everything there).
hermes_backup_path() { printf '%s/%s' "$HERMES_BACKUP_DIR" "${1#hermes_data/}"; }

# --- Files first, then databases -------------------------------------------
if [[ -d "${STAGED_ROOT}/files" ]]; then
  log "Restoring documents and durable state..."
  if [[ -d "${STAGED_ROOT}/files/webui_data" || -d "${STAGED_ROOT}/files/hermes_data" ]]; then
    # Repo-relative: files/webui_data -> webui_data, files/hermes_data -> hermes_data
    if [[ -d "${STAGED_ROOT}/files/webui_data" ]]; then
      rsync -a "${STAGED_ROOT}/files/webui_data/" "${HAVEN_DATA_DIR}/webui_data/" || die "Document restore failed."
    fi
    if [[ -d "${STAGED_ROOT}/files/hermes_data" ]]; then
      mkdir -p "${HAVEN_DATA_DIR}/hermes_data"
      HERMES_BACKUP_DIR="${HAVEN_DATA_DIR}/hermes_data.pre-restore-${STAMP}"
      log "Preserving overwritten hermes_data files under $(basename "$HERMES_BACKUP_DIR")"
      rsync -a --backup --backup-dir="$HERMES_BACKUP_DIR" \
        "${STAGED_ROOT}/files/hermes_data/" "${HAVEN_DATA_DIR}/hermes_data/" || die "Hermes state restore failed."
    fi
  else
    # Legacy: files/ was relative to webui_data.
    rsync -a "${STAGED_ROOT}/files/" "${HAVEN_DATA_DIR}/webui_data/" || die "Document restore failed."
  fi
fi

# Databases go last so they overwrite any same-named file from files/.
#
# For each database ACTUALLY RESTORED under hermes_data we:
#   - preserve the overwritten live database TOGETHER WITH ITS OWN SIDECARS
#     (<db>-wal, <db>-shm, <db>-journal), so the preserved copy opens with the
#     same rows the live database had; and
#   - move those same sidecars into the pre-restore dir, so no restored
#     database is left with a stale sidecar that could be read as newer and
#     corrupt it.
# Only the three exact sidecars of a database we restore are ever touched.
# Nothing is matched by a name glob such as '*.db-*', so unrelated files (a
# live DB not in the backup, its sidecars, workspace/schema.db-notes.md) and
# everything under excluded rebuildable directories are left alone.
#
# If preserving the live database (its main file) or moving one of its sidecars
# aside FAILS -- e.g. a full disk -- that database is SKIPPED, never
# overwritten: overwriting it would destroy it with no safety copy, which this
# card forbids. Skipped databases are counted and reported.
log "Restoring databases (${LAYOUT} layout)..."
RESTORE_SKIPPED=0
RESTORE_SKIPPED_LIST=()
while IFS= read -r -d '' db; do
  rel="${db#"${STAGED}/"}"
  dest="${DB_DEST_ROOT}/${rel}"
  mkdir -p "$(dirname "$dest")"

  if [[ "$DB_DEST_ROOT" == "$HAVEN_DATA_DIR" && "$rel" == hermes_data/* ]]; then
    [[ -n "$HERMES_BACKUP_DIR" ]] || HERMES_BACKUP_DIR="${HAVEN_DATA_DIR}/hermes_data.pre-restore-${STAMP}"

    # Preserve the live database's main file (if it is there). If the copy
    # FAILS (e.g. a full disk) we must NOT overwrite the live database: that
    # would destroy it with no safety copy. Skip this database and report it,
    # matching the rsync --backup path.
    if [[ -f "$dest" ]]; then
      mkdir -p "$(dirname "$(hermes_backup_path "$rel")")"
      if ! cp -a "$dest" "$(hermes_backup_path "$rel")" 2>/dev/null; then
        warn "Could not preserve live ${rel}; SKIPPING its restore to avoid destroying it."
        event "hermes_db_preserve_failed" "path=${rel}" "action=skipped"
        RESTORE_SKIPPED=$(( RESTORE_SKIPPED + 1 ))
        RESTORE_SKIPPED_LIST+=("$rel")
        continue
      fi
    fi

    # Move THIS database's own sidecars aside (preserved AND removed from beside
    # the restored database in one step, so no stale sidecar can be read as
    # newer). A move failure leaves the database with a stale sidecar, so we
    # likewise skip it rather than overwrite.
    skip=0
    for sfx in -wal -shm -journal; do
      if [[ -f "${dest}${sfx}" ]]; then
        mkdir -p "$(dirname "$(hermes_backup_path "${rel}${sfx}")")"
        if ! mv "${dest}${sfx}" "$(hermes_backup_path "${rel}${sfx}")" 2>/dev/null; then
          warn "Could not move aside stale sidecar ${rel}${sfx}; SKIPPING its restore."
          event "hermes_db_preserve_failed" "path=${rel}${sfx}" "action=skipped"
          RESTORE_SKIPPED=$(( RESTORE_SKIPPED + 1 ))
          RESTORE_SKIPPED_LIST+=("$rel")
          skip=1
          break
        fi
      fi
    done
    (( skip )) && continue
  fi

  if ! cp -a "$db" "$dest"; then
    warn "Could not write restored database ${rel}; it was not restored."
    event "hermes_db_restore_failed" "path=${rel}"
    RESTORE_SKIPPED=$(( RESTORE_SKIPPED + 1 ))
    RESTORE_SKIPPED_LIST+=("$rel")
    continue
  fi
done < <(find "$STAGED" -type f -print0)

if (( RESTORE_SKIPPED > 0 )); then
  event "restore_skipped_databases" "count=${RESTORE_SKIPPED}" \
        "paths=$(printf '%s,' "${RESTORE_SKIPPED_LIST[@]}" | cut -c1-160)"
  warn "${RESTORE_SKIPPED} database(s) were NOT restored (see above). Those live databases were left untouched."
fi

# Report the pre-restore safety copy (its location and how much it holds).
if [[ -n "$HERMES_BACKUP_DIR" && -d "$HERMES_BACKUP_DIR" ]]; then
  RESTORED_HERMES_FILES="$(find "$HERMES_BACKUP_DIR" -type f 2>/dev/null | wc -l | tr -d ' ')"
fi
if [[ -n "$HERMES_BACKUP_DIR" && -d "$HERMES_BACKUP_DIR" && "$RESTORED_HERMES_FILES" != "0" ]]; then
  ok "Pre-restore copy of overwritten hermes_data files: $(basename "$HERMES_BACKUP_DIR") (${RESTORED_HERMES_FILES} file(s))"
  event "hermes_pre_restore_backup_kept" "path=$(basename "$HERMES_BACKUP_DIR")" "files=${RESTORED_HERMES_FILES}"
else
  if [[ -n "$HERMES_BACKUP_DIR" ]]; then
    rmdir "$HERMES_BACKUP_DIR" 2>/dev/null || true
  fi
  HERMES_BACKUP_DIR=""
  printf '  No existing hermes_data files needed preserving.\n'
fi

# Caddy needs this directory before the proxy starts again.
mkdir -p "${HAVEN_CADDY_DATA_DIR}"
chmod 700 "${HAVEN_CADDY_DATA_DIR}"
chown "${CONTAINER_ROOT_OWNER:-$(id -u):$(id -g)}" "${HAVEN_CADDY_DATA_DIR}" 2>/dev/null || true

# --- Home-directory state (~/.hermes, ~/.openhands) -------------------------
# Offered, not forced: on an existing Pi the live copy is usually newer.
restore_home_dir() {
  local src="$1" dest="$2" label="$3"
  [[ -d "$src" ]] || return 0
  [[ -n "$(ls -A "$src" 2>/dev/null)" ]] || return 0
  if [[ -d "$dest" && -n "$(ls -A "$dest" 2>/dev/null)" ]]; then
    if ! confirm_yes "  ${dest} already exists. Replace it with the ${label} from the backup?"; then
      printf '    Kept the existing %s. Backup copy: %s\n' "$dest" "$src"
      return 0
    fi
    mv "$dest" "${dest}.pre-restore-${STAMP}"
    ok "Existing ${label} moved to ${dest}.pre-restore-${STAMP}"
  fi
  mkdir -p "$dest"
  rsync -a "${src}/" "${dest}/" || { warn "Could not restore ${label}."; return 0; }
  ok "Restored ${label} to ${dest}"
}
restore_home_dir "${STAGED_ROOT}/hermes"    "${HAVEN_HERMES_HOME_DIR}"    "Hermes state"
restore_home_dir "${STAGED_ROOT}/openhands" "${OPENHANDS_STATE_DIR}" "OpenHands state"
if [[ -d "${OPENHANDS_STATE_DIR}" ]]; then chmod 700 "${OPENHANDS_STATE_DIR}" 2>/dev/null || true; fi

# --- .env ------------------------------------------------------------------
if [[ -f "${STAGED_ROOT}/env/.env" ]]; then
  if [[ -f "${HAVEN_ENV_FILE}" ]]; then
    cp -a "${STAGED_ROOT}/env/.env" "${HAVEN_ENV_FILE}.restored-${STAMP}"
    chmod 600 "${HAVEN_ENV_FILE}.restored-${STAMP}"
    ok "Kept the existing .env. Backup copy saved as .env.restored-${STAMP} (0600)."
  else
    cp -a "${STAGED_ROOT}/env/.env" "${HAVEN_ENV_FILE}.restored-${STAMP}"
    chmod 600 "${HAVEN_ENV_FILE}.restored-${STAMP}"
    warn "Saved historical configuration for review; it must not activate legacy paths or units."
  fi
fi

# --- stack.env (API keys and sign-in settings) -------------------------------
# Never written over the live file, and never activated: it is saved beside it
# as .restored-<stamp> (0600) for the owner to compare and install by hand. A
# staged symlink or non-regular file is refused. Its content is not printed.
if [[ -e "${STAGED_ROOT}/env/stack.env" || -L "${STAGED_ROOT}/env/stack.env" ]]; then
  STACK_RESTORED="${HAVEN_STACK_ENV_FILE}.restored-${STAMP}"
  # When bootstrap has not run, the stack file is the layout file, whose own
  # saved copy already uses the plain suffix; keep the two apart.
  [[ "$STACK_RESTORED" != "${HAVEN_ENV_FILE}.restored-${STAMP}" ]] ||
    STACK_RESTORED="${HAVEN_STACK_ENV_FILE}.stack-restored-${STAMP}"
  if [[ -f "${STAGED_ROOT}/env/stack.env" && ! -L "${STAGED_ROOT}/env/stack.env" &&
        ! -e "$STACK_RESTORED" && ! -L "$STACK_RESTORED" ]] &&
     (umask 077; install -m 0600 -- "${STAGED_ROOT}/env/stack.env" "$STACK_RESTORED") 2>/dev/null; then
    ok "Stack settings saved as $(basename -- "$STACK_RESTORED") (0600). The live file was not changed."
  else
    warn "The stack settings copy in the snapshot could not be saved; the live file was not changed."
  fi
fi

# ---------------------------------------------------------------------------
# Restore host and platform state
# ---------------------------------------------------------------------------
HOST_SRC="${STAGED_ROOT}/host"
if [[ -d "$HOST_SRC" ]]; then
  hr
  log "Restoring host state..."

  if [[ -f "${HOST_SRC}/docker-compose.override.yml" ]]; then
    if [[ ! -f "${HAVEN_APP_DIR}/docker-compose.override.yml" ]]; then
      cp -a "${HOST_SRC}/docker-compose.override.yml" "${HAVEN_APP_DIR}/docker-compose.override.yml.restored-${STAMP}"
      warn "Saved historical Compose override for review; it is not active."
    else
      warn "Existing docker-compose.override.yml kept; backup copy is in ${HOST_SRC}"
    fi
  fi

  # Only offered when the backed-up copy differs from what is in git.
  for f in status/Caddyfile status/app.py; do
    [[ -f "${HOST_SRC}/${f}" ]] || continue
    if [[ ! -f "${HAVEN_APP_DIR}/${f}" ]]; then
      mkdir -p "$(dirname "${HAVEN_APP_DIR}/${f}")"
      cp -a "${HOST_SRC}/${f}" "${HAVEN_APP_DIR}/${f}"
      ok "Restored ${f}"
    elif ! cmp -s "${HOST_SRC}/${f}" "${HAVEN_APP_DIR}/${f}"; then
      warn "${f} differs from the version in git."
      if confirm_yes "    Restore the backed-up copy over it?"; then
        cp -a "${HOST_SRC}/${f}" "${HAVEN_APP_DIR}/${f}"
        ok "Restored ${f}"
      else
        printf '    Kept the git version. Backup copy: %s\n' "${HOST_SRC}/${f}"
      fi
    fi
  done

  if [[ -f "${HOST_SRC}/uncommitted.patch" ]]; then
    warn "This deployment had uncommitted local changes."
    printf '    Review and apply with:\n      git apply %s\n' "${HOST_SRC}/uncommitted.patch"
  fi

  if [[ -f "${HOST_SRC}/git-state.txt" ]]; then
    printf '\n  Source deployment was running:\n'
    sed 's/^/    /' "${HOST_SRC}/git-state.txt"
    printf '\n'
  fi

  # --- Re-pull Ollama models -----------------------------------------------
  if [[ -s "${HOST_SRC}/ollama-models.txt" ]]; then
    MODEL_TOTAL="$(wc -l < "${HOST_SRC}/ollama-models.txt" | tr -d ' ')"
    hr
    printf '  The source system had %s Ollama model(s):\n\n' "$MODEL_TOTAL"
    sed 's/^/    - /' "${HOST_SRC}/ollama-models.txt"
    printf '\n  Weights are not backed up (they are large and re-downloadable).\n'
    hr
    read -r -p "  Re-pull them now? This needs bandwidth and time. [Y/n]: " _pull < /dev/tty
    if [[ "${_pull,,}" != "n" ]]; then
      if ! docker ps --format '{{.Names}}' 2>/dev/null | grep -x 'ollama' >/dev/null; then
        log "Starting Ollama..."
        # Existing container first; compose fallback covers a brand-new Pi.
        # Ollama is defined in the main file, so that file alone is enough.
        docker start ollama >/dev/null 2>&1 || \
          docker compose -p haven --env-file "${HAVEN_STACK_ENV_FILE}" \
            --project-directory "${HAVEN_APP_DIR}" \
            -f "${HAVEN_APP_DIR}/docker-compose.yml" up -d ollama >/dev/null 2>&1 || true
        sleep 10
      fi
      PULLED=0; FAILED=0
      while IFS= read -r m; do
        [[ -z "$m" ]] && continue
        log "Pulling ${m}..."
        if docker exec ollama ollama pull "$m" 2>&1 | tail -1; then
          PULLED=$(( PULLED + 1 ))
        else
          FAILED=$(( FAILED + 1 ))
          warn "Failed to pull ${m} -- pull it manually later."
        fi
      done < "${HOST_SRC}/ollama-models.txt"
      event "models_repulled" "pulled=${PULLED}" "failed=${FAILED}"
      ok "Re-pulled ${PULLED}/${MODEL_TOTAL} model(s)."
    else
      printf '\n  Re-pull later with:\n'
      sed 's|^|    docker exec -it ollama ollama pull |' "${HOST_SRC}/ollama-models.txt"
      printf '\n'
    fi
  fi

  if [[ -d "${HOST_SRC}/modelfiles" ]] && compgen -G "${HOST_SRC}/modelfiles/*.Modelfile" >/dev/null 2>&1; then
    warn "Custom Modelfiles were captured. If any model failed to pull, it was"
    warn "probably built locally. Recreate it with:"
    printf '    docker cp %s/modelfiles ollama:/tmp/\n' "$HOST_SRC"
    printf '    docker exec -it ollama ollama create <name> -f /tmp/modelfiles/<file>\n\n'
  fi
fi

# --- Ownership -------------------------------------------------------------
# Restored files must be owned by the runtime that writes them, or containers
# fail with permission errors that look like data corruption.
#
# hermes_data: when a non-root HAVEN_UID is configured, Hermes runs as that
# uid, so the tree goes to HAVEN_UID[:HAVEN_GID] whoever ran the restore. The
# guard itself ships in the Hermes image (#365) and is not in any backup. A
# backup from an earlier revision can still hold its legacy per-profile copy in
# profiles/<p>/agent-hooks/; that is put back to root:root 0755, the state
# install.sh expects; it is inert under the image layer and keeps a rollback to
# that revision working. Without
# a configured uid (the legacy root runtime) the invoking user is kept, as
# before. Symlinks are never followed, and a guard path that is a symlink or of
# the wrong type is left alone (doctor.sh then reports it).
restore_hermes_ownership() {
  local dir="${HAVEN_DATA_DIR}/hermes_data" uid="${HAVEN_UID:-}" gid="${HAVEN_GID:-}"
  local owner guard_dir rc=0
  [[ -d "$dir" ]] || return 0
  if [[ -z "$uid" || "$uid" == 0 ]]; then
    chown -R -P "${CONTAINER_ROOT_OWNER:-$(id -u):$(id -g)}" "$dir" 2>/dev/null || true
    return 0
  fi
  if [[ ! "$uid" =~ ^[0-9]+$ || ( -n "$gid" && ! "$gid" =~ ^[0-9]+$ ) ]]; then
    warn "HAVEN_UID/HAVEN_GID are not numeric; hermes_data ownership left unchanged."
    event "restore_hermes_ownership_failed" "reason=invalid_identity"
    return 0
  fi
  owner="$(( uid + ${USERNS_BASE:-0} ))"
  [[ -z "$gid" ]] || owner+=":$(( gid + ${USERNS_BASE:-0} ))"
  chown -R -P "$owner" "$dir" 2>/dev/null || rc=1
  for guard_dir in "$dir"/profiles/*/agent-hooks; do
    [[ -d "$guard_dir" && ! -L "$guard_dir" ]] || continue
    chown -h 0:0 "$guard_dir" 2>/dev/null && chmod 0755 "$guard_dir" 2>/dev/null || rc=1
    if [[ -f "${guard_dir}/secret-guard.py" && ! -L "${guard_dir}/secret-guard.py" ]]; then
      chown -h 0:0 "${guard_dir}/secret-guard.py" 2>/dev/null &&
        chmod 0755 "${guard_dir}/secret-guard.py" 2>/dev/null || rc=1
    fi
  done
  if (( rc )); then
    warn "Could not set hermes_data to HAVEN_UID=${uid} with a root-owned secret guard (run the restore as root)."
    warn "Run ./doctor.sh, then correct ownership with the reviewed identity procedure."
    event "restore_hermes_ownership_failed" "reason=chown_failed"
  else
    ok "hermes_data owned by HAVEN_UID=${uid}; secret guard kept root-owned."
  fi
}

if [[ -d "${HAVEN_DATA_DIR}/webui_data" ]]; then
  chown -R "${CONTAINER_ROOT_OWNER:-$(id -u):$(id -g)}" "${HAVEN_DATA_DIR}/webui_data" 2>/dev/null || true
fi
restore_hermes_ownership

event "restore_success" "snapshot=${SNAPSHOT_ID}" "databases=${TOTAL}" "layout=${LAYOUT}"
rm -rf "$RESTORE_WORK"

# --- Restart ---------------------------------------------------------------
hr
ok "Restore complete."
hr
cat <<NEXT

  The whole stack was stopped for the restore. Bring it back with:

    1. Start everything:
         ./install.sh

    2. Open the UI and confirm the following came back:
         - chat history and folders
         - uploaded documents and knowledge bases
         - model connections (Workspace -> Connections)
         - functions / pipes AND their valve settings
         - users, groups and permissions
         - the status page at http://<this-pi>/status

    3. Re-authenticate this machine to your tailnet if it is a new Pi:
         sudo tailscale up

    4. Confirm everything is healthy:
         ./doctor.sh

    5. Once satisfied, remove the safety copies:
         rm -rf ${SAFETY:-webui_data.pre-restore-*}
         rm -rf hermes_data.pre-restore-*

NEXT
