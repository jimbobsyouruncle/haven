#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: backup/backup.sh
# PURPOSE (plain English):
#   Backs up everything you would be upset to lose -- your chat history, your
#   uploaded documents, the vector database that makes document search
#   work and Hermes Agent memories -- to Cloudflare R2, encrypted before it
#   ever leaves the Pi.
#
#   It runs automatically every night via a systemd timer. You can also run it
#   by hand at any time.
#
# WHY RESTIC:
#   - Encrypts on the Pi. Cloudflare stores ciphertext and cannot read it.
#   - Deduplicates at block level, so the second backup of a 2 GB database
#     uploads only the few MB that actually changed.
#   - Keeps snapshots, so you can go back to "last Tuesday", not just "latest".
#
# WHY CLOUDFLARE R2:
#   - No egress fees. Restoring 50 GB costs nothing in bandwidth, which is
#     exactly when you least want a surprise bill.
#   - Roughly $0.015/GB/month stored. A typical setup costs pennies.
#
# THE HARD PART -- WHY WE DO NOT JUST COPY THE FILES:
#   Open WebUI keeps its data in SQLite and ChromaDB keeps vectors in SQLite.
#   Copying a SQLite file while the application is writing to it produces a
#   CORRUPT copy. It will look fine. It will back up without error. It will
#   fail to open when you finally need it.
#
#   So this script does NOT copy the live database files directly. When the
#   stack can be paused (see CONTAINER CONTROL), it copies each database plus
#   its sidecars into staging WITHOUT opening the live files, then checkpoint
#   and quick_check the STAGED copy. When pausing is impossible it uses
#   SQLite's online backup ('.backup'). Either way the live files are excluded
#   from the upload. VACUUM INTO is never used: its only destination mechanism
#   splices the path into SQL text, and the paths come from container data.
#
# UNTRUSTED PATHS:
#   Every path discovered under hermes_data is written by the Hermes container
#   and is therefore attacker-controlled. Before such a path reaches any copy
#   or sqlite3 call it must pass the allow-list in valid_rel_path. A rejected
#   path is never touched; it is counted and it makes the run INCOMPLETE.
#
# INCOMPLETE RUNS:
#   If durable state could not be captured (a rejected path, an unreadable
#   entry, a partial rsync, an unverifiable database) the run still uploads
#   what it has -- but it is tagged complete:false, logs backup_incomplete, and
#   exits EXIT_INCOMPLETE (3). A run that aborts outright still logs
#   backup_failed and exits 1. Do not confuse the two.
#
# EXIT CODES:
#   0  everything durable was captured and uploaded.
#   1  the run ABORTED: missing/unreadable credentials, a restic failure, an
#      uninitialised repository, a --check integrity failure, or a failure to
#      cd into the repo. This is the only status the backup service retries.
#   2  a usage error (an unknown argument).
#   3  the run finished but MISSED durable state (INCOMPLETE): a rejected path,
#      an unreadable data tree, a partial rsync, an uncapturable database. It
#      is never retried. A spurious or partial capture must never exit 0, so
#      every such case funnels through the EXIT_INCOMPLETE path below.
#
# DATA PERMISSIONS:
#   HAVEN_UID (when set) makes the stack write hermes_data as that uid. If
#   this backup runs as a different account it may not be able to read that
#   tree at all. The preflight in stage_backup detects that BEFORE any container
#   is touched: it logs backup_data_unreadable with both uids, marks the run
#   INCOMPLETE, and stops nothing. Run the backup as the account that owns the
#   data, or grant this account read access to it.
#
# CONTAINER CONTROL:
#   Containers are paused/stopped by CONTAINER NAME with plain docker
#   commands, never via 'docker compose'.
#   Anything this script pauses or stops is resumed by the EXIT trap, even if
#   the script fails part-way.
#
#   The cold-copy fallback stops ONLY the containers a failed database needs.
#   A retained hermes_data tree (the retired shared Hermes, #565) has no writer,
#   so its databases are copied cold without stopping anything.
#
#   BACKUP_CONTAINER_CONTROL=external means a root helper owns container
#   control, so this script must call NO docker command at all -- no pause,
#   inspect, exec, compose, version or stop. It reads which containers the
#   helper paused from /run/haven-backup-control/paused and the host facts the
#   helper collected under /run/haven-backup-control/host-info/, and the cold copy
#   is declined. That is the "system" half of the privilege split: the capture
#   unit has read privilege (a capability) but no docker socket, and the upload
#   unit has the credentials but no read privilege.
#
#   See "STAGE / UPLOAD SPLIT" below for --stage-only and --upload-only.
#
# STAGE / UPLOAD SPLIT:
#   Two systemd units can run one backup: a capture unit and an upload unit.
#   Each invokes this script with ONE flag, so the unit -- not this script --
#   decides the privilege split:
#     --stage-only   load NO credentials; run only stage_backup(); KEEP the
#                    staging directory; write STAGING_DIR/STATUS. Exit 0 when
#                    the capture was complete, 3 when it was incomplete.
#     --upload-only  never read a data tree; read the COUNT cases from STATUS,
#                    upload the existing staging directory, then remove it on
#                    success. Refuses (exit 1) when STAGING_DIR or STATUS is
#                    missing. Exit 3 when STATUS says the capture was
#                    incomplete.
#   With neither flag the run is today's single-process backup, unchanged.
#
# WHAT GETS BACKED UP (staging paths are relative to the repo directory):
#   - databases/   Consistent SQLite snapshots, discovered at run time. Covers
#                  every Open WebUI / Chroma database under webui_data and every
#                  Hermes SQLite database under hermes_data (state.db, kanban.db,
#                  cron/*.db, per-profile state across profiles/*).
#   - files/       Uploads, the rest of webui_data (minus model caches and the
#                  legacy caddy tree), and the WHOLE durable hermes_data tree
#                  minus rebuildable/volatile content (see the HERMES_EXCLUDES
#                  array). Captured by exclusion, not by an allow-list, so new
#                  durable state is never silently missed. Inside a Hermes
#                  workspace only rebuildable content and live SQLite files are
#                  left out. Non-SQLite files named *.db are copied as plain files.
#   - hermes/      Durable ~/.hermes state (caches/runtimes excluded)
#   - host/        Compose files, scripts, Caddyfile, model list, metadata
#   - files/kanidm/ Kanidm's own backups of the login database, while Kanidm has
#                  been turned on (restored with scripts/kanidm-upkeep.py).
#   - env/         Your .env configuration; stack.env (API keys, 0600) when it is
#                  a separate file; personas/<name>.env declarations and the
#                  persona owner record. Nothing else under /etc/haven is read
#                  -- never persona-keys/ (ADR-0011).
#
# WHAT DOES NOT:
#   - ollama_data/ -- model weights, tens of GB, freely re-downloadable.
#   - OPENHANDS_STATE_DIR -- the retired legacy OpenHands runtime's state
#     (ADR-0012). It stays in place on the host; snapshots taken before the
#     retirement keep their openhands/ copy until they age out, and
#     restore.sh still restores it from those.
#
# USAGE:
#   ./backup.sh                    run a backup now
#   sudo ./backup.sh --check       verify repository integrity (slow); the
#                                  restic cache goes to the encrypted scratch
#   ./backup.sh --init             create the repository (first-time setup)
#   ./backup.sh --dry-run          show what would be backed up, upload nothing
#   ./backup.sh --non-interactive  compatibility flag used by the systemd timer
#   ./backup.sh --stage-only       capture only (capture unit); load no credentials
#   ./backup.sh --upload-only      upload only (upload unit); read no data tree
#   ./backup.sh --forget-personas  remove the personas named in the root-owned
#                                  request file from every snapshot, then prune
#                                  (haven-backup-forget.service; backup-forget-persona.sh)
# ---------------------------------------------------------------------------
set -Eeuo pipefail

# Every host path comes from the ONE shared helper. With no settings, the
# resolved paths are exactly today's.
HAVEN_LIB_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../scripts/lib" && pwd)"
# shellcheck source=scripts/lib/haven-env.sh
source "${HAVEN_LIB_DIR}/haven-env.sh"
# Root key tool (ADR-0011). Only the test flag may swap it for a stub.
PERSONA_KEYS_TOOL="${HAVEN_LIB_DIR}/../persona-keys.py"
if [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 && -n "${HAVEN_PERSONA_KEYS_TOOL:-}" ]]; then
  PERSONA_KEYS_TOOL="$HAVEN_PERSONA_KEYS_TOOL"
fi
cd "$HAVEN_APP_DIR" || exit 1

# Credentials live OUTSIDE the git repository so that no git operation and no
# careless 'tar czf' of the project folder can ever sweep them up. When the
# capture/upload split runs the upload unit, systemd hands the same two files
# over via $CREDENTIALS_DIRECTORY (LoadCredential=); that takes precedence.
# Otherwise they come from HAVEN_BACKUP_CRED_DIR, the ONE setting that
# resolves to the credstore in system mode and to BACKUP_CONF_DIR in user mode.
if [[ -n "${CREDENTIALS_DIRECTORY:-}" ]]; then
  R2_ENV_FILE="${CREDENTIALS_DIRECTORY}/r2.env"
  RESTIC_PW_FILE="${CREDENTIALS_DIRECTORY}/repo-password"
else
  R2_ENV_FILE="${HAVEN_BACKUP_CRED_DIR}/r2.env"
  RESTIC_PW_FILE="${HAVEN_BACKUP_CRED_DIR}/repo-password"
fi
export RESTIC_CACHE_DIR

# Where consistent snapshots are staged before upload. Wiped afterwards.
STAGING_DIR="$HAVEN_BACKUP_STAGING_DIR"

KEEP_DAILY="${KEEP_DAILY:-7}"
KEEP_WEEKLY="${KEEP_WEEKLY:-4}"
KEEP_MONTHLY="${KEEP_MONTHLY:-6}"

# When container control is external, this process must not call docker at all.
# It learns what the root helper paused from /run/haven-backup-control/paused and
# copies the host facts the helper collected from /run/haven-backup-control/host-info.
EXTERNAL_CONTROL=0
[[ "${BACKUP_CONTAINER_CONTROL:-self}" == "external" ]] && EXTERNAL_CONTROL=1
CONTROL_RUN_DIR="${BACKUP_CONTROL_RUN_DIR:-/run/haven-backup-control}"

# Every compose file, so 'config --images' reports the full stack. The
# resolved env file and the app directory are passed explicitly, so the stack
# is the same one doctor.sh and install.sh operate on.
COMPOSE=(docker compose -p haven --env-file "$HAVEN_STACK_ENV_FILE"
         --project-directory "$HAVEN_APP_DIR"
         -f "$HAVEN_APP_DIR/docker-compose.yml")

# Persona declarations (root-owned, one <name>.env per persona). Only this
# directory is read from /etc/haven. The key store beside it
# (/etc/haven/persona-keys, ADR-0011) is never read, listed or staged.
PERSONA_DECLARATIONS="${HAVEN_PERSONA_DECLARATIONS:-/etc/haven/personas}"

# Container names (not compose service names) that write durable state.
APP_CONTAINERS=(open-webui)
PAUSED_CONTAINERS=()
STOPPED_CONTAINERS=()

MODE="backup"          # backup | check | init | dryrun
RUN_PHASE="both"       # both | stage | upload
for arg in "$@"; do
  case "$arg" in
    --check)           MODE="check" ;;
    --init)            MODE="init" ;;
    --dry-run)         MODE="dryrun" ;;
    --stage-only)      RUN_PHASE="stage" ;;
    --upload-only)     RUN_PHASE="upload" ;;
    --forget-personas) MODE="forget"; RUN_PHASE="forget" ;;
    --non-interactive) ;;
    -h|--help) sed -n '2,138p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done

# Only the integrity check uses the encrypted validation scratch (#667).
if [[ "$MODE" == "check" ]]; then
  # shellcheck source=backup/validation-scratch.sh
  source "${HAVEN_LIB_DIR}/../../backup/validation-scratch.sh"
fi

# --- THE CONTROL: credentials must not sit inside the app/data/work trees ---
# Backup credentials are the keys to EVERY backup. Kept inside the deploy tree,
# a data tree, or the staging work tree, they would be swept into a git
# operation, a diagnostics bundle, or a backup of the tree itself. A --dry-run
# writes nothing, but the read of a misplaced credential is what we refuse.
#
# It runs only on the condition under which STEP 1 reads a credential file:
# CREDENTIALS_DIRECTORY unset (a systemd-provided private tmpfs is exempt) AND
# the phase is not --stage-only (a capture holds no credential and reads none).
# It follows argument parsing so it can see the phase.
if [[ -z "${CREDENTIALS_DIRECTORY:-}" && "$RUN_PHASE" != "stage" ]]; then
  path_within() { [[ "$1" == "$2" || "$1" == "$2"/* ]]; }
  for _tree in "$HAVEN_APP_DIR" "$HAVEN_DATA_DIR" "$HAVEN_WORK_DIR"; do
    if path_within "${HAVEN_BACKUP_CRED_DIR%/}" "${_tree%/}"; then
      printf '[ X ] HAVEN_BACKUP_CRED_DIR is inside %s.\n' "$_tree" >&2
      printf '     Backup credentials must live OUTSIDE the app, data and work directories.\n' >&2
      exit 1
    fi
  done
  unset _tree
fi

# --- Output helpers --------------------------------------------------------
if [[ -t 1 ]]; then
  C_RST=$'\033[0m'; C_INF=$'\033[36m'; C_OK=$'\033[32m'
  C_WRN=$'\033[33m'; C_ERR=$'\033[31m'
else
  C_RST=""; C_INF=""; C_OK=""; C_WRN=""; C_ERR=""
fi
log()  { printf '%s[ * ]%s %s\n'  "$C_INF" "$C_RST" "$*"; }
ok()   { printf '%s[ OK ]%s %s\n' "$C_OK"  "$C_RST" "$*"; }
warn() { printf '%s[ ! ]%s %s\n'  "$C_WRN" "$C_RST" "$*" >&2; }

# Structured, greppable record of every run. METADATA ONLY -- never write a
# credential, a user document filename, or any chat content here.
event() {
  local name="$1"; shift
  printf 'EVENT ts=%s event=%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$*" \
    | tee -a "$BACKUP_LOG" 2>/dev/null || true
}

die() {
  event "backup_failed" "detail=$(printf '%s' "$*" | tr -d '\n' | cut -c1-160)"
  printf '%s[ X ]%s %s\n' "$C_ERR" "$C_RST" "$*" >&2
  exit 1
}

# Exit code for a run that finished but MISSED durable state. Distinct from 1
# (an aborted run): both backup units list it in RestartPreventExitStatus so
# systemd does not retry it every 15 minutes -- a retry would fail identically.
EXIT_INCOMPLETE=3

# --- Incomplete-run tracking ------------------------------------------------
# A run that could not capture everything it should have is INCOMPLETE, not
# successful. It is still uploaded (that partial data is worth keeping), but it
# is tagged complete:false, emits backup_incomplete instead of backup_success,
# and exits with EXIT_INCOMPLETE so the failure is visible rather than implied.
INCOMPLETE_COUNT=0
INCOMPLETE_REASONS=()

mark_incomplete() {
  INCOMPLETE_COUNT=$(( INCOMPLETE_COUNT + 1 ))
  INCOMPLETE_REASONS+=("$1")
}

# --- Untrusted-path validation ---------------------------------------------
# hermes_data is written by the Hermes container, so every path discovered
# beneath it is attacker-controlled. Before such a path is used for ANY copy or
# sqlite3 call it must pass this allow-list:
#   * the absolute path starts with "$HAVEN_DATA_DIR/" (so the "$db" -> rel
#     derivation below is exact and can never escape via "..")
#   * the whole data-relative path matches ^([A-Za-z0-9._@+-]+/)*[A-Za-z0-9._@+-]+$
#   * no component is "." or ".."
#   * no component starts with "-" (so it can never be read as an option)
# The absolute prefix ("$HAVEN_DATA_DIR") is not inspected: it is ours, not
# the container's. A rejected path is counted only -- its raw name is NEVER
# logged.
valid_rel_path() {
  local abs="$1" rel
  [[ "$abs" == "${HAVEN_DATA_DIR}/"* ]] || return 1
  rel="${abs#"${HAVEN_DATA_DIR}/"}"
  [[ -n "$rel" ]] || return 1
  # Match the ENTIRE path against one anchored regex. The char class cannot
  # match a quote, a newline, a '*', a '?' or a space, so a component cannot
  # hide behind a glob expansion or a line split. The pattern also forbids
  # empty components, a leading/trailing slash, and repeated slashes.
  [[ "$rel" =~ ^[A-Za-z0-9._@+-]+(/[A-Za-z0-9._@+-]+)*$ ]] || return 1
  # Reject any "." or ".." component and any component starting with "-".
  [[ "$rel" =~ (^|/)\.\.?(/|$) ]] && return 1
  [[ "$rel" =~ (^|/)- ]] && return 1
  return 0
}

# --- Container control -----------------------------------------------------
# In external-control mode a root helper (backup/backup-containers.sh, run by
# the capture unit's ExecStartPre/ExecStopPost) owns every docker call. This
# process then runs with no docker socket and must issue NO docker command, so
# every function below short-circuits. It reads what the helper paused from a
# fixed root-owned file instead (read_paused_containers).
is_running() { [[ "$(docker inspect -f '{{.State.Status}}' "$1" 2>/dev/null)" == "running" ]]; }

# Read the fixed allow-list of container names the helper paused into
# PAUSED_CONTAINERS. The file is root-written; each name is still matched
# against the FIXED APP_CONTAINERS list, so a tampered line can never become a
# docker argument (and no docker call is made in external mode anyway).
read_paused_containers() {
  local line c known name
  PAUSED_CONTAINERS=()
  [[ -f "${CONTROL_RUN_DIR}/paused" ]] || return 0
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ -n "$line" ]] || continue
    known=0
    for c in "${APP_CONTAINERS[@]}"; do
      [[ "$line" == "$c" ]] && known=1
    done
    if (( known )); then
      [[ " ${PAUSED_CONTAINERS[*]} " == *" $line "* ]] || PAUSED_CONTAINERS+=("$line")
    else
      name="$(printf '%s' "$line" | tr -cd 'A-Za-z0-9_.-')"
      [[ -n "$name" ]] && warn "Ignoring unrecognised entry in ${CONTROL_RUN_DIR}/paused."
    fi
  done < "${CONTROL_RUN_DIR}/paused"
}

unpause_webui() {
  local c state
  local -a remaining=()
  if (( EXTERNAL_CONTROL )); then
    # The root helper's ExecStopPost does the unpause. This process holds no
    # docker socket, so it has nothing to resume.
    PAUSED_CONTAINERS=()
    return 0
  fi
  for c in "${PAUSED_CONTAINERS[@]}"; do
    if ! docker unpause "$c" >/dev/null 2>&1; then
      state="$(docker inspect -f '{{.State.Paused}}' "$c" 2>/dev/null)" || state=""
      if [[ "$state" != "false" ]]; then
        warn "Could not confirm ${c} resumed. Run: docker unpause ${c}"
        remaining+=("$c")
      fi
    fi
  done
  PAUSED_CONTAINERS=("${remaining[@]}")
  (( ${#PAUSED_CONTAINERS[@]} == 0 ))
}

restart_stopped() {
  (( EXTERNAL_CONTROL )) && { STOPPED_CONTAINERS=(); return 0; }
  if (( ${#STOPPED_CONTAINERS[@]} > 0 )); then
    docker start "${STOPPED_CONTAINERS[@]}" >/dev/null 2>&1 \
      || warn "Could not restart ${STOPPED_CONTAINERS[*]}. Run: docker start ${STOPPED_CONTAINERS[*]}"
    STOPPED_CONTAINERS=()
  fi
}

# Pause every app container that is running. Returns 0 only when the capture can
# be considered POINT-IN-TIME: every durable-state container was running AND is
# now paused. If any container was not running, the stack could not be fully
# frozen, so this reports failure and the caller falls back to the online backup.
# In external mode the helper paused the containers already; read its list.
pause_webui() {
  if (( EXTERNAL_CONTROL )); then
    read_paused_containers
    if (( ${#PAUSED_CONTAINERS[@]} == ${#APP_CONTAINERS[@]} )); then return 0; fi
    return 1
  fi
  if [[ "${BACKUP_NO_PAUSE:-0}" == "1" ]]; then
    ok "Container pause disabled by BACKUP_NO_PAUSE=1."
    return 1
  fi
  if ! command -v docker >/dev/null 2>&1; then
    warn "Docker command unavailable; cannot pause app containers."
    return 1
  fi
  local c
  for c in "${APP_CONTAINERS[@]}"; do
    if ! is_running "$c"; then
      warn "Cannot confirm ${c} is running (missing, stopped, or Docker inspection failed)."
      return 1
    fi
  done
  for c in "${APP_CONTAINERS[@]}"; do
    if ! is_running "$c"; then
      warn "Cannot confirm ${c} is still running."
      return 1
    fi
    # Register before asking Docker so the EXIT trap can undo an interrupted pause.
    PAUSED_CONTAINERS+=("$c")
    if ! docker pause "$c" >/dev/null 2>&1; then
      warn "Docker pause failed for ${c}."
      return 1
    fi
  done
  return 0
}

# SQLite helpers -------------------------------------------------------------
# EVERY path that reaches sqlite3 is validated first (valid_rel_path). The
# helpers below NEVER build SQL text or a sqlite3 URI from a discovered name:
# the path is only ever an argv element. In particular VACUUM INTO is gone --
# its destination could only be supplied by splicing the path into SQL.

# The exact bytes every SQLite database file starts with.
SQLITE_MAGIC='53514c69746520666f726d6174203300'

# Classify a file by its 16-byte header (not its name). Fills DB_IS_SQLITE.
# Encode the bytes before storing them in Bash, including the terminal NUL.
DB_IS_SQLITE=0
classify_db_file() {
  DB_IS_SQLITE=0
  [[ -f "$1" && ! -L "$1" ]] || return 1
  readable_path "$1" || return 1
  local head16
  head16="$(od -An -v -tx1 -N16 -- "$1" 2>/dev/null)" || return 1
  head16="${head16//[[:space:]]/}"
  [[ "$head16" == "$SQLITE_MAGIC" ]] && DB_IS_SQLITE=1
  return 0
}

# Copy the staged database without opening the LIVE files with sqlite3; the
# staged copy is then checkpointed and must pass PRAGMA quick_check. Every
# sidecar present (-wal, -shm, -journal) is copied too, or a WAL database's
# uncheckpointed rows would be silently lost.
sqlite_snapshot_paused() {
  local db="$1" target="$2" sfx
  [[ -f "$db" && ! -L "$db" ]] || return 1
  mkdir -p "$(dirname "$target")" || return 1
  cp -a --no-dereference -- "$db" "$target" || return 1
  for sfx in -wal -shm -journal; do
    # A symlinked sidecar is refused, not followed: copying it as a symlink and
    # then checkpointing the staged copy would let the link point the write at
    # an attacker-chosen file, and following it into staging would pull an
    # arbitrary file's bytes into the snapshot.
    [[ -L "${db}${sfx}" ]] && return 1
    if [[ -f "${db}${sfx}" ]]; then
      cp -a --no-dereference -- "${db}${sfx}" "${target}${sfx}" || return 1
    fi
  done
  if command -v sqlite3 >/dev/null 2>&1; then
    # Fold the staged WAL into the staged main file, then prove it is coherent.
    sqlite3 "$target" 'PRAGMA wal_checkpoint(TRUNCATE);' >/dev/null 2>&1 || return 1
    [[ "$(sqlite3 "$target" 'PRAGMA quick_check;' 2>/dev/null | head -n1)" == "ok" ]] || return 1
  fi
  # The sidecars are now folded in; drop them so the staged database is a
  # single self-contained file (never a WAL that restore could misread).
  for sfx in -wal -shm -journal; do
    [[ -e "${target}${sfx}" ]] && rm -f "${target}${sfx}"
  done
  return 0
}

# Online backup via SQLite's own backup API ('.backup'). The .backup dot-command
# does not parse SQL, and the path is passed inside double quotes, so a name
# made only of the allowed characters cannot escape. The SOURCE is opened
# read-only. VACUUM INTO is deliberately not used here or anywhere.
sqlite_snapshot_online() {
  local db="$1" target="$2"
  [[ -f "$db" ]] || return 1
  command -v sqlite3 >/dev/null 2>&1 || return 1
  mkdir -p "$(dirname "$target")" || return 1
  sqlite3 -readonly -- "$db" ".timeout 10000" ".backup \"${target}\"" 2>/dev/null || return 1
  [[ -s "$target" ]] || return 1
  return 0
}

# Last-resort copy with the stack STOPPED. Re-validates the path, re-classifies
# by header, copies without following symlinks, folds in any sidecar and
# REQUIRES PRAGMA quick_check to pass. A genuine non-SQLite file is skipped; any
# other failure is fatal to the run. Returns 0 ok, 1 failure, 2 non-SQLite,
# 3 rejected path. Sets SNAPSHOT_REL.
cold_copy_db() {
  local db="$1"
  SNAPSHOT_REL=""
  valid_rel_path "$db" || return 3
  SNAPSHOT_REL="${db#"${HAVEN_DATA_DIR}/"}"
  [[ -f "$db" && ! -L "$db" ]] || return 1
  classify_db_file "$db" || return 1
  (( DB_IS_SQLITE )) || return 2
  # A cold copy that cannot be verified is not a backup; refuse to pretend.
  command -v sqlite3 >/dev/null 2>&1 || return 1
  sqlite_snapshot_paused "$db" "${STAGING_DIR}/databases/${SNAPSHOT_REL}"
}

# AVAILABILITY: always resume services and clean staged copies, even on failure.
# The staging directory is removed only for a whole single-process run (today's
# behaviour). --stage-only KEEPS it (the upload unit is its consumer).
# --upload-only KEEPS it on failure so the unit's own retry can re-upload; a
# successful upload removes it explicitly in the run block below.
cleanup() {
  local rc=$?
  unpause_webui || rc=1
  restart_stopped
  # An integrity check never touches staging: a capture or upload may own it.
  if [[ "$MODE" == "check" ]]; then
    _vs_close || { event "check_scratch" "scratch_erased=no" "severity=high"; rc=1; }
  else
    rm -rf -- "${STAGING_DIR}.qcheck" "${STAGING_DIR}/.qcheck" 2>/dev/null || true
    if [[ "$RUN_PHASE" == "both" ]] && [[ -d "$STAGING_DIR" ]]; then
      rm -rf "$STAGING_DIR" 2>/dev/null || true
    fi
  fi
  exit "$rc"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'die "Failed at line ${LINENO}: ${BASH_COMMAND}"' ERR

# The log's mode follows the mode. In system mode the status container reads
# this file as a NON-owner (uid 1000, plus exactly one supplementary gid), so
# group-read on the backup account's group is what makes the tile work; the file
# is never world-readable. User mode keeps 0600, byte-identical to before.
if [[ "$HAVEN_BACKUP_MODE" == "system" ]]; then
  LOG_MODE=640
else
  LOG_MODE=600
fi
if touch "$BACKUP_LOG" 2>/dev/null; then
  chmod "$LOG_MODE" "$BACKUP_LOG" 2>/dev/null || true
fi

# Which backup unit names apply? The shared helper resolved them from
# HAVEN_BACKUP_MODE, so this script and doctor.sh/install.sh cannot
# disagree. Only the enabled/disabled state of the nightly timer is reported,
# from a fixed platform.txt line. Names only -- never a path, never a credential.
TIMER_SCOPE="$HAVEN_BACKUP_SYSTEMCTL_SCOPE"
BACKUP_TIMER_UNIT="$HAVEN_BACKUP_TIMER_UNIT"

master_timer_state() {
  systemctl "$TIMER_SCOPE" is-enabled "$BACKUP_TIMER_UNIT" 2>/dev/null || echo unknown
}

# --- Capability-safe readability probe -------------------------------------
# In system mode the capture unit runs as the backup account with
# AmbientCapabilities=CAP_DAC_READ_SEARCH. Linux DROPS file capabilities for the
# access(2) family (and therefore access()-based tests like `find -readable` and
# the `[[ -r ]]` operator) whenever the process's REAL uid is not 0 -- even
# though open(2) still succeeds. So those tests would report a readable file as
# unreadable. Probe with open(2) instead; scripts/lib/read-probe.sh holds the
# probe. Used by the preflight and classify_db_file() when the run is in system
# mode, while the current access()-based checks are kept in user mode.
PROBE_OPEN=0
if [[ "$HAVEN_BACKUP_MODE" == "system" ]]; then
  PROBE_OPEN=1
fi
# shellcheck source=scripts/lib/read-probe.sh
source "${HAVEN_LIB_DIR}/read-probe.sh"

# The readability test the preflight and classify_db_file() share. In user mode
# it is access()-based, exactly as before; in system mode it opens the path.
readable_path() {
  if (( PROBE_OPEN )); then
    probe_can_read "$1"
  else
    [[ -r "$1" ]]
  fi
}

# --- Fixed STATUS file: the stage/upload contract --------------------------
# The capture unit writes STAGING_DIR/STATUS; the upload unit reads it. It holds
# a fixed word per line and never a discovered name or a credential. The first
# field is complete|incomplete; every later field is a FIXED reason code (the
# same codes event() already logs), so a restore or a test can classify a run
# without parsing free text.
write_status() {
  local f="${STAGING_DIR}/STATUS" first reason
  if (( INCOMPLETE_COUNT > 0 )); then
    first="incomplete"
  else
    first="complete"
  fi
  {
    printf 'status=%s\n' "$first"
    printf 'consistency=%s\n' "${CONSISTENCY:-unknown}"
    printf 'reason_count=%d\n' "${#INCOMPLETE_REASONS[@]}"
    for reason in "${INCOMPLETE_REASONS[@]}"; do
      printf 'reason=%s\n' "$reason"
    done
  } > "${f}.tmp"
  mv -f "${f}.tmp" "$f"
}

# Read the STATUS file written by --stage-only. Sets STATUS_STATE (complete or
# incomplete) and STATUS_CONSISTENCY (a fixed word: paused|online|cold).
# Returns 1 when it is missing or has no status line.
STATUS_STATE=""
STATUS_CONSISTENCY=""
read_status() {
  local f="${STAGING_DIR}/STATUS" line
  STATUS_STATE=""
  STATUS_CONSISTENCY=""
  [[ -f "$f" ]] || return 1
  while IFS= read -r line || [[ -n "$line" ]]; do
    case "$line" in
      status=complete)          STATUS_STATE="complete" ;;
      status=incomplete)        STATUS_STATE="incomplete" ;;
      consistency=paused)       STATUS_CONSISTENCY="paused" ;;
      consistency=online)       STATUS_CONSISTENCY="online" ;;
      consistency=cold)         STATUS_CONSISTENCY="cold" ;;
    esac
  done < "$f"
  [[ -n "$STATUS_STATE" ]] || return 1
  return 0
}

# --- Encrypted staging (#561, ADR-0011 amendment 2026-12-22) ----------------
# In system mode the root helper (backup-staging.sh prepare) creates the staging
# directory as an fscrypt directory under a throwaway key that exists only in
# kernel memory, and records the key's public identifier in the root-owned
# control directory. This unprivileged probe prints ONE fixed word:
#   absent | unencrypted | encrypted | locked | unverified
# "encrypted" means the policy matches the root record and the key is present.
STAGING_RECORD="${CONTROL_RUN_DIR}/staging"
STAGING_ENCRYPTED=0
staging_state() {
  local word=""
  word="$(python3 -IB "$PERSONA_KEYS_TOOL" staging-status "$STAGING_DIR" "$STAGING_RECORD" 2>/dev/null)" || true
  case "$word" in
    absent|unencrypted|encrypted|locked|unverified) printf '%s' "$word" ;;
    *) printf 'unverified' ;;
  esac
}

# Reuse the directory the root helper prepared (keeping its policy), emptied.
# Anything else is replaced by a plain directory, as before; an encrypted
# persona is then NOT captured (see the persona loop), never written here.
prepare_staging_dir() {
  STAGING_ENCRYPTED=0
  if [[ "$(staging_state)" == encrypted && -d "$STAGING_DIR" && ! -L "$STAGING_DIR" ]]; then
    find "$STAGING_DIR" -mindepth 1 -delete 2>/dev/null || true
    if [[ -z "$(find "$STAGING_DIR" -mindepth 1 -print -quit 2>/dev/null)" ]]; then
      STAGING_ENCRYPTED=1
    fi
  fi
  if (( ! STAGING_ENCRYPTED )); then
    rm -rf "$STAGING_DIR"
    mkdir -p "$STAGING_DIR"
  fi
  # SQLite's temporary files (quick_check) stay inside staging (#667).
  export SQLITE_TMPDIR="$STAGING_DIR"
  mkdir -p "${STAGING_DIR}/databases" "${STAGING_DIR}/files" "${STAGING_DIR}/env" \
           "${STAGING_DIR}/host" "${STAGING_DIR}/hermes"
  chmod 700 "$STAGING_DIR"
}

# ---------------------------------------------------------------------------
# STEP 1. Load credentials -- skipped entirely by --stage-only, which must hold
# no credential and use no network.
# ---------------------------------------------------------------------------
if [[ "$RUN_PHASE" != "stage" ]]; then
[[ -f "$R2_ENV_FILE" ]] || die "No credentials at ${R2_ENV_FILE}. Run ./install.sh to configure backups."
[[ -f "$RESTIC_PW_FILE" ]] || die "No repository password at ${RESTIC_PW_FILE}."

# Credential file mode. A systemd LoadCredential= copy lands in
# $CREDENTIALS_DIRECTORY, a root-owned tmpfs systemd materialises fresh on every
# start; the files arrive mode 0400 (or 0440) and CANNOT be chmod 600 -- this
# unit does not own that tmpfs and the copy is recreated each run. So accept
# 0400/0440 ONLY for a file resolved under $CREDENTIALS_DIRECTORY. A file
# sourced from HAVEN_BACKUP_CRED_DIR (the user-mode path) still has to be
# exactly 0600, and its failure message keeps the chmod 600 advice.
_cred_file_mode_ok() {
  local f="$1" perms="$2"
  if [[ -n "${CREDENTIALS_DIRECTORY:-}" && "$f" == "${CREDENTIALS_DIRECTORY}/"* ]]; then
    # 0400/0440 are what systemd materialises; 0600 is accepted too because it is
    # strictly narrower than 0440 and a manual tmpfs copy may use it.
    [[ "$perms" == "400" || "$perms" == "440" || "$perms" == "600" ]]
  else
    [[ "$perms" == "600" ]]
  fi
}
for f in "$R2_ENV_FILE" "$RESTIC_PW_FILE"; do
  perms="$(stat -c '%a' "$f" 2>/dev/null || echo '???')"
  _cred_file_mode_ok "$f" "$perms" && continue
  if [[ -n "${CREDENTIALS_DIRECTORY:-}" && "$f" == "${CREDENTIALS_DIRECTORY}/"* ]]; then
    die "${f} has permissions ${perms}; a systemd LoadCredential copy must be 0400 or 0440."
  fi
  die "${f} has permissions ${perms}; expected 600. Fix with: chmod 600 ${f}"
done

# SECURITY: parsed line by line, never sourced. 'source' would execute $(...).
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
    printf -v "$_k" '%s' "$_v"
    export "${_k?}"
  fi
done < "$R2_ENV_FILE"
unset _line _k _v
export RESTIC_PASSWORD_FILE="$RESTIC_PW_FILE"

[[ -n "${RESTIC_REPOSITORY:-}" ]]     || die "RESTIC_REPOSITORY not set in ${R2_ENV_FILE}"
[[ -n "${AWS_ACCESS_KEY_ID:-}" ]]     || die "AWS_ACCESS_KEY_ID not set in ${R2_ENV_FILE}"
[[ -n "${AWS_SECRET_ACCESS_KEY:-}" ]] || die "AWS_SECRET_ACCESS_KEY not set in ${R2_ENV_FILE}"
command -v restic >/dev/null 2>&1 || die "restic is not installed. Run: sudo apt-get install -y restic"
fi

BACKUP_HOST="${RESTIC_HOST:-$(hostname -s)}"

# --upload-only never captures, so refuse unless a completed capture is present.
# It also copies the STATUS outcome into the INCOMPLETE_* tracking, so the
# complete:true/false tag and the event line reflect the CAPTURE's outcome
# (only fixed reason codes, never a discovered name).
if [[ "$RUN_PHASE" == "upload" ]]; then
  [[ -d "$STAGING_DIR" ]] || die "--upload-only: no staging directory at ${STAGING_DIR}; run --stage-only first."
  # An encrypted staging directory without its key (a reboot, a remount) holds
  # only ciphertext. Never upload that.
  case "$(staging_state)" in
    locked|unverified) die "--upload-only: the staged copy is encrypted and its key is not present or not verified (reason=staging_locked); nothing was uploaded." ;;
  esac
  read_status || die "--upload-only: no STATUS file in ${STAGING_DIR}; run --stage-only first."
  if [[ "$STATUS_STATE" == "incomplete" ]]; then
    INCOMPLETE_COUNT=1
    while IFS= read -r _l || [[ -n "$_l" ]]; do
      [[ "$_l" == reason=* ]] && INCOMPLETE_REASONS+=("${_l#reason=}")
    done < "${STAGING_DIR}/STATUS"
    unset _l
  fi
  # stage_backup() did not run, so the counters it normally fills are seeded
  # here. The capture's database counts live in the staged tree, not in this
  # process; only the fixed STATUS outcome is carried across. No data tree is
  # read.
  DB_COUNT=0
  DB_FAILED=0
fi

# ---------------------------------------------------------------------------
# D7: restic cache ownership.
# systemd's CacheDirectory= chowns only the TOP directory. A nested cache
# directory left behind by an earlier root run (install.sh's --init, or a manual
# `sudo`) stays root-owned, and restic then reports "unable to open cache: ...
# permission denied" three levels down: <cache>/<repo>/snapshots/<prefix>/.
# Probing only the top directory and its immediate children passed such a cache,
# so the failure stayed invisible until restic burned its retries.
#
# The probe therefore descends to the depth restic actually writes (bounded:
# depth 3, directories only, symlinks never followed) and uses open(2) so it is
# correct under a capability. When the configured cache is unusable it falls back
# to a directory this uid CAN write: the unit's RuntimeDirectory, then the work
# directory, then restic's own default (unset RESTIC_CACHE_DIR).
#
# A fallback is a workaround, not a fix. In SYSTEM mode an unusable cache with no
# writable fallback is FATAL: the run aborts in seconds and names the offending
# path, its owner and its mode. USER mode keeps the earlier non-fatal behaviour:
# it unsets RESTIC_CACHE_DIR and continues.
CACHE_PROBE_MAXDEPTH=3

_haven_cache_dir_writable() { # <dir>
  local probe="${1}/.haven-write-probe.$$"
  ( : > "$probe" ) 2>/dev/null || return 1
  rm -f "$probe" 2>/dev/null || true
}

# Print the first directory under <dir> (inclusive) this uid cannot write and
# return 0; return 1 when every one of them is writable.
_haven_cache_offender() { # <dir>
  local dir="$1" sub
  [[ -d "$dir" ]] || return 1
  while IFS= read -r -d '' sub; do
    if ! _haven_cache_dir_writable "$sub"; then
      printf '%s\n' "$sub"
      return 0
    fi
  # -P never follows a symlink inside the cache.
  done < <(find -P "$dir" -mindepth 0 -maxdepth "$CACHE_PROBE_MAXDEPTH" -type d -print0 2>/dev/null)
  return 1
}

_haven_cache_writable() { # <dir>
  # offender prints and succeeds only when something is NOT writable.
  ! _haven_cache_offender "$1" >/dev/null
}

# A symlink anywhere in the cache is reported, never traversed.
_haven_cache_warn_symlinks() { # <dir>
  local link
  while IFS= read -r -d '' link; do
    warn "restic cache contains a symlink (not followed): ${link}"
    event "restic_cache_symlink_ignored" "severity=low" "path=${link}"
  done < <(find -P "$1" -mindepth 1 -maxdepth "$CACHE_PROBE_MAXDEPTH" -type l -print0 2>/dev/null)
}

prepare_restic_cache() {
  local dir="${RESTIC_CACHE_DIR:-}" fallback offender=""
  [[ -n "$dir" ]] || return 0
  # A cache directory that does not exist yet is left alone: restic creates it
  # on first use, which is the normal fresh-install path and must stay
  # byte-identical in both modes. Only a PRE-EXISTING tree this uid cannot write
  # (the root-owned nested subdir left by an earlier root run) is healed.
  [[ -e "$dir" ]] || return 0
  _haven_cache_warn_symlinks "$dir"
  offender="$(_haven_cache_offender "$dir")" || return 0
  warn "restic cache ${offender} is not writable by uid $(id -u); selecting a writable cache."
  event "restic_cache_unwritable" "severity=low" "configured=${dir}" "path=${offender}"
  for fallback in \
      "${RUNTIME_DIRECTORY%%:*}/restic-cache" \
      "${HAVEN_WORK_DIR:-}/.restic-cache" \
      "${TMPDIR:-/tmp}/haven-restic-cache-$(id -u)"; do
    [[ -n "$fallback" && "$fallback" != "/restic-cache" && "$fallback" != "/.restic-cache" ]] || continue
    if mkdir -p "$fallback" 2>/dev/null && _haven_cache_writable "$fallback"; then
      RESTIC_CACHE_DIR="$fallback"
      export RESTIC_CACHE_DIR
      warn "Using fallback restic cache ${fallback}."
      event "restic_cache_fallback" "severity=low" "path=${fallback}" "configured=${dir}"
      return 0
    fi
  done
  # No writable fallback left. System mode stops here, in seconds, naming what
  # to fix: a restic retry storm costs ~15 minutes a night and reports only
  # "restic backup failed".
  if [[ "$HAVEN_BACKUP_MODE" == "system" ]]; then
    local owner mode fix
    owner="$(stat -c '%u:%g' "$offender" 2>/dev/null || echo unknown)"
    mode="$(stat -c '%a' "$offender" 2>/dev/null || echo unknown)"
    fix="chown -R haven-backup:haven-backup ${offender}"
    event "restic_cache_unusable" "severity=high" "path=${offender}" \
          "owner=${owner}" "mode=${mode}" "fix=${fix}"
    die "restic cache ${offender} is not writable by uid $(id -u) and no fallback cache is writable (owner=${owner} mode=${mode}). Fix: sudo ${fix}"
  fi
  unset RESTIC_CACHE_DIR
  warn "Using restic's default cache location for uid $(id -u)."
  event "restic_cache_default" "severity=low"
  return 0
}
# The capture phase calls no restic command, so it needs no cache. The integrity
# check never uses the persistent one (#667).
[[ "$RUN_PHASE" == "stage" || "$MODE" == "check" ]] || prepare_restic_cache

# ---------------------------------------------------------------------------
# STEP 2. --init : create the repository
# ---------------------------------------------------------------------------
if [[ "$MODE" == "init" ]]; then
  log "Initialising restic repository..."
  if restic snapshots >/dev/null 2>&1; then
    ok "Repository already initialised. Nothing to do."
    exit 0
  fi
  restic init || die "restic init failed. Check your R2 credentials and bucket name."
  event "repo_initialised" "host=${BACKUP_HOST}"
  ok "Repository created."
  cat <<'MSG'

  IMPORTANT -- do this now, not later:

  Store your repository password somewhere OFF this Pi. A password manager is
  ideal. If the disk dies and the password died with it, your backups are
  permanently unreadable. Restic has no recovery mechanism, by design.

MSG
  exit 0
fi

# ---------------------------------------------------------------------------
# --forget-personas: credentials and cache are loaded above exactly as for an
# upload. Hand off to the removal script with them in the environment. RUN_PHASE
# is "forget", so no staging directory (an upload may be waiting on it) is ever
# touched by this mode.
# ---------------------------------------------------------------------------
if [[ "$MODE" == "forget" ]]; then
  export BACKUP_HOST
  exec bash "${HAVEN_APP_DIR}/backup/backup-forget-persona.sh"
fi

# ---------------------------------------------------------------------------
# STEP 3. --check : verify integrity
# ---------------------------------------------------------------------------
if [[ "$MODE" == "check" ]]; then
  # restic's cache and temporary files go to the encrypted scratch directory.
  # Without it the check still runs, with no cache at all: skipping it would
  # hide a damaged backup.
  CHECK_RESTIC=(restic)
  if _vs_open; then
    event "check_scratch" "scratch_encrypted=yes"
    (( ! _VS_MANUAL )) || log "The scratch key is destroyed when this check ends."
  else
    unset RESTIC_CACHE_DIR
    CHECK_RESTIC+=(--no-cache)
    event "check_scratch" "scratch_encrypted=no" "cache=none"
    warn "No encrypted scratch directory: checking without any cache."
  fi
  log "Verifying repository integrity (reads ~5% of data; this takes a while)..."
  if "${CHECK_RESTIC[@]}" check --read-data-subset=5%; then
    event "check_success" "subset=5%"
    ok "Repository is healthy."
    exit 0
  else
    event "check_failed" "severity=critical"
    die "INTEGRITY CHECK FAILED. Do not trust these backups until resolved."
  fi
fi

# ---------------------------------------------------------------------------
# STEP 4. Capture application data consistently -- stage_backup()
#
# Capture (stage) and upload are separate functions that share ONLY the staging
# directory and the manifest, so a later card can run them as separate systemd
# units. stage_backup() fills STAGING_DIR and the manifest; upload_backup()
# reads them. Neither introduces a new $HOME- or repo-relative path.
# ---------------------------------------------------------------------------
stage_backup() {
# --- Read-access preflight. Runs BEFORE any container is touched. -----------
# The backup runs as whoever invoked it (a systemd --user unit runs as the
# human user), while with HAVEN_UID set the stack writes hermes_data as the
# stack uid. If this process cannot read a data tree, nothing under it can be
# captured -- and a cold copy that stopped the agent for nothing killed
# in-flight sessions (incident B1, 2026-10-15). So detect it here, be honest
# about it, and stop no container. A discovered name is NEVER printed: only the
# fixed tree label and numeric uids reach the log.
DATA_UNREADABLE=0
for _tree_var in HAVEN_HERMES_DATA_DIR HAVEN_WEBUI_DATA_DIR; do
  _tree="${!_tree_var}"
  [[ -d "$_tree" ]] || continue
  # User mode uses the access()-based find (unchanged). System mode probes with
  # open(2), because access() reports CAP_DAC_READ_SEARCH-readable files as
  # unreadable when the real uid is not 0. -xdev stays on one filesystem; stderr
  # is suppressed so no hostile path can leak through an error message.
  if (( PROBE_OPEN )); then
    _unreadable="$(find_unreadable "$_tree")"
  else
    _unreadable="$(find "$_tree" -xdev ! -readable -print -quit 2>/dev/null)"
  fi
  if [[ -n "$_unreadable" ]]; then
    case "$_tree_var" in
      HAVEN_HERMES_DATA_DIR) _tree_label="hermes_data" ;;
      HAVEN_WEBUI_DATA_DIR)  _tree_label="webui_data" ;;
      *)                         _tree_label="unknown" ;;
    esac
    _owner="$(stat -c '%u:%g' "$_tree" 2>/dev/null || echo unknown)"
    event "backup_data_unreadable" "tree=${_tree_label}" \
          "owner_uid_gid=${_owner}" "run_uid=$(id -u)"
    mark_incomplete "backup_data_unreadable:${_tree_label}"
    warn "The backup runs as uid $(id -u) but ${_tree_label} is owned by ${_owner} and is not readable by this process, so nothing under it can be captured. This run is INCOMPLETE and will not be retried. Run the backup as the account that owns the data, or grant this account read access to it."
    DATA_UNREADABLE=1
  fi
done
unset _tree_var _tree _tree_label _owner _unreadable

[[ "$MODE" == "dryrun" ]] || log "Capturing application state..."
prepare_staging_dir

# A dry run measures; it never stops the fleet. Guard the pause call site so no
# docker pause/inspect happens there, and still record a sane CONSISTENCY. In
# external mode the root helper did the pausing, so read its list (no docker
# command) to report a truthful value; locally nothing was paused.
if [[ "$MODE" == "dryrun" ]]; then
  if (( EXTERNAL_CONTROL )); then
    read_paused_containers
    if (( ${#PAUSED_CONTAINERS[@]} == ${#APP_CONTAINERS[@]} )); then CONSISTENCY="paused"; else CONSISTENCY="online"; fi
  else
    CONSISTENCY="online"
  fi
elif pause_webui; then
  CONSISTENCY="paused"
  ok "Paused for point-in-time capture: ${PAUSED_CONTAINERS[*]}"
else
  unpause_webui || die "Could not resume app containers before online capture."
  CONSISTENCY="online"
  ok "Capturing SQLite databases online."
fi

# ---------------------------------------------------------------------------
# Durable hermes_data: ONE exclude list, used for BOTH the file capture and the
# database discovery. hermes_data holds the retired shared Hermes' state (#565); it
# is captured while it exists. We capture it by EXCLUSION, not by an
# allow-list, because an allow-list once dropped state (a rebuilt-by-hand
# BACKLOG.md) that lived only in state.db.
#
# Directory entries end with '/'; file/glob entries do not. 'profiles/*/home/'
# drops each profile's throwaway HOME. The *.db*-family entries are excluded
# here because live SQLite is captured as a consistent snapshot instead (see
# discover_databases below), never copied while in use.
# ---------------------------------------------------------------------------
HERMES_DATA="${HAVEN_DATA_DIR}/hermes_data"
WEBUI_DATA="${HAVEN_DATA_DIR}/webui_data"
# Live SQLite files and their sidecars. They are captured as consistent
# snapshots by the database step, never copied by rsync. Sidecars are matched
# with their database suffix, so an ordinary file such as "notes-journal" is
# not mistaken for one.
SQLITE_LIVE_PATTERNS=(
  '*.db' '*.sqlite' '*.sqlite3'
  '*.db-wal' '*.db-shm' '*.db-journal'
  '*.sqlite-wal' '*.sqlite-shm' '*.sqlite-journal'
  '*.sqlite3-wal' '*.sqlite3-shm' '*.sqlite3-journal'
)
HERMES_EXCLUDES=(
  'tools/' 'hermes-agent/' 'installs/' 'cache/' 'image_cache/' 'audio_cache/'
  'lsp/' 'node_modules/' 'venv/' '.venv/' '__pycache__/' '.git/' 'logs/'
  'runtime/' 'sandboxes/' 'terminal-sessions/' 'profiles/*/home/'
  # Backups are never captured into backups (self-recursion). Deliberately a
  # BARE name, so hermes_prune_names prunes every directory named exactly
  # "backups" under hermes_data -- except inside a workspace (below).
  'backups/'
  '*.pyc' '*.log' '*.lock' '*.pid' '*.sock'
  'models_dev_cache.json' 'models_dev_cache.etag' 'provider_models_cache.json'
  '*.db' '*.sqlite' '*.sqlite3' '*-wal' '*-shm' '*-journal'
)
# Workspaces hold the user's own projects, so the list above does NOT apply
# inside them: a project may legitimately own a tools/, logs/, backups/ or
# .git/ directory, a Cargo.lock or a *.log file. Only rebuildable content
# (below) and live SQLite files are left out of a workspace.
HERMES_WORKSPACES=('workspace' 'profiles/*/workspace')
WORKSPACE_REBUILDABLE=('node_modules/' 'venv/' '.venv/' '__pycache__/' '.cache/' '*.pyc' '*.sock')
# webui_data is captured by exclusion too. uploads/ keeps its own plain copy
# (user file names are not restricted), and the legacy webui_data/caddy tree
# and re-downloadable model caches are left out.
WEBUI_EXCLUDES=('/uploads/' '/caddy/' '/cache/' '/models/' '__pycache__/' '*.pyc' '*.sock')
# A persona's Matrix keys stay out of every backup (ADR-0015, #631): the key
# store directory holds crypto.db and its companions, the access token and the
# recovery key. Paths are relative to <persona>_data/persona, the Hermes home,
# with its named profiles and the older matrix/store layout Hermes still reads.
MATRIX_KEY_DIRS=(platforms/matrix/store matrix/store 'profiles/*/platforms/matrix/store' 'profiles/*/matrix/store')

# A link on the way to a key store, or directly inside one, can put key bytes
# under a path that the list above does not exclude.
matrix_keys_linked() {  # <hermes home>
  (
    shopt -s nullglob dotglob
    [[ ! -L "$1/profiles" ]] || exit 0
    for home in "$1" "$1"/profiles/*; do
      for p in "$home" "$home"/{platforms,matrix} "$home"/platforms/matrix \
          "$home"/{platforms/matrix,matrix}/store "$home"/{platforms/matrix,matrix}/store/*; do
        [[ ! -L "$p" ]] || exit 0
      done
    done
    exit 1
  )
}

# rsync arguments for the lists above (null-separated for mapfile). rsync takes
# the FIRST matching rule, so the workspace rules come before the general list.
hermes_rsync_excludes() {
  local x w
  for w in "${HERMES_WORKSPACES[@]}"; do
    for x in "${WORKSPACE_REBUILDABLE[@]}" "${SQLITE_LIVE_PATTERNS[@]}"; do
      printf '%s\0' "--exclude=/${w}/${x}" "--exclude=/${w}/**/${x}"
    done
  done
  for w in "${HERMES_WORKSPACES[@]}"; do printf '%s\0' "--include=/${w}/***"; done
  for x in "${HERMES_EXCLUDES[@]}"; do printf '%s\0' "--exclude=${x}"; done
}

webui_rsync_excludes() {
  local x
  for x in "${WEBUI_EXCLUDES[@]}" "${SQLITE_LIVE_PATTERNS[@]}"; do printf '%s\0' "--exclude=${x}"; done
}

# Bare directory names to prune during discovery -- derived from the SAME list
# so the two can never drift. Only simple names (no '/') are emitted here; see
# hermes_prune_paths for path-pattern entries.
hermes_prune_names() {
  local x name
  for x in "${HERMES_EXCLUDES[@]}"; do
    [[ "$x" == */ ]] || continue
    name="${x%/}"
    [[ "$name" == */* ]] && continue
    printf '%s\0' "$name"
  done
}

# Directory entries that carry a '/', e.g. 'profiles/*/home/'. Emitted for use
# as -path predicates, so per-profile home is pruned by its PATH pattern -- NOT
# by a bare -name home, which would wrongly prune every directory named home.
# The workspace roots are pruned here too: they get their own traversal.
hermes_prune_paths() {
  local x pat
  for x in "${HERMES_EXCLUDES[@]}"; do
    [[ "$x" == */ ]] || continue
    pat="${x%/}"
    [[ "$pat" == */* ]] || continue
    printf '%s\0' "$pat"
  done
  for pat in "${HERMES_WORKSPACES[@]}"; do
    [[ "$pat" == */* ]] && printf '%s\0' "$pat"
  done
}

# Turn ONE path entry (e.g. 'profiles/*/home') into anchored find predicates.
# find's '*' crosses '/', so a lone -path "$HERMES_DATA/profiles/*/home" would
# also match deeper trees such as profiles/<p>/workspace/proj/home. Pairing it
# with an anchored ! -path that requires an EXTRA component
# ("$HERMES_DATA/profiles/*/*/home") leaves EXACTLY the one-component case that
# rsync's profile-home exclusion matches. The real $HERMES_DATA prefix anchors
# the match, so nothing outside profiles/<one>/home is ever pruned.
hermes_prune_path_args() {
  local pat="$1" head tail
  head="${pat%/*}"
  tail="${pat##*/}"
  printf '%s\0' -path "${HERMES_DATA}/${pat}" '!' -path "${HERMES_DATA}/${head}/*/${tail}"
}

# Snapshot one discovered database. Codes are captured by the caller so the
# cold-copy fallback can retry a FAILURE but never a rejected or non-SQLite path.
# Returns:
#   0  captured successfully
#   1  capture failed, or the file is unreadable (candidate for cold copy)
#   2  file is NOT SQLite (16-byte header); skipped, never fatal
#   3  path REJECTED by the allow-list; counted, raw name never logged
# Sets SNAPSHOT_REL (repo-relative path) for the caller's logging.
SNAPSHOT_REL=""
snapshot_one_db() {
  local db="$1" rel target
  SNAPSHOT_REL=""

  # Attacker-controlled path: refuse it before any copy or sqlite3 call.
  if ! valid_rel_path "$db"; then
    return 3
  fi
  rel="${db#"${HAVEN_DATA_DIR}/"}"
  SNAPSHOT_REL="$rel"
  target="${STAGING_DIR}/databases/${rel}"

  # Classify by the 16-byte header, never by the file name. A genuine
  # non-SQLite file is skipped; an unreadable file is a failure, so the
  # cold-copy fallback gets a chance before the run dies.
  if ! classify_db_file "$db"; then
    return 1
  fi
  if (( ! DB_IS_SQLITE )); then
    return 2
  fi

  if [[ "$CONSISTENCY" == "paused" ]]; then
    sqlite_snapshot_paused "$db" "$target" || return 1
  else
    sqlite_snapshot_online "$db" "$target" || return 1
  fi
  return 0
}

# Discover every live SQLite database at RUN TIME. Covers the whole hermes_data
# tree (state.db, kanban.db, shared-state.db, kanban/boards/*/kanban.db,
# cron/executions.db, profiles/*/state.db, profiles/*/cron/*.db, ...) plus the
# two Open WebUI databases. Fills DISCOVERED_DBS.
#
# The prune expression is built from the SAME exclude list so the two can never
# drift: simple directory names become -name predicates, path patterns (e.g.
# 'profiles/*/home') become ANCHORED -path predicates (see hermes_prune_path_args).
# A bare -name home is deliberately NOT used -- it would prune every directory
# named home, and an unanchored -path would prune deeper 'home' dirs too.
#
# find runs in a process substitution, so its stderr is redirected into a file
# and its exit status absorbed with '|| true'. Without that, a find error on an
# unreadable entry fired the inherited ERR trap and logged a spurious
# backup_failed while the run carried on. Any output there is a real readability
# problem: it is counted, makes the run INCOMPLETE, and is reported.
discover_databases() {
  DISCOVERED_DBS=()
  local prune=() p args=() first=1 db root
  local err_file="${STAGING_DIR}/.discovery.errors"
  local webui_err="${STAGING_DIR}/.discovery.webui.errors"
  local -a db_names=() rebuild=() workspaces=()
  : > "$err_file" 2>/dev/null || true
  : > "$webui_err" 2>/dev/null || true
  for p in '*.db' '*.sqlite' '*.sqlite3'; do
    (( ${#db_names[@]} )) && db_names+=(-o)
    db_names+=(-name "$p")
  done

  if [[ -d "$HERMES_DATA" ]]; then
    while IFS= read -r -d '' p; do
      (( first )) || prune+=(-o)
      prune+=(-name "$p")
      first=0
    done < <(hermes_prune_names)
    while IFS= read -r -d '' p; do
      mapfile -d '' -t args < <(hermes_prune_path_args "$p")
      (( first )) || prune+=(-o)
      prune+=( \( "${args[@]}" \) )
      first=0
    done < <(hermes_prune_paths)
    (( first )) || prune+=(-o)
    prune+=(-path "${HERMES_DATA}/workspace")
    while IFS= read -r -d '' db; do
      DISCOVERED_DBS+=("$db")
    done < <(find "$HERMES_DATA" \( "${prune[@]}" \) -prune -o \
               -type f \( "${db_names[@]}" \) -print0 \
               2>>"$err_file" || true)

    # Workspaces: only rebuildable directories are skipped, the same set the
    # file copy leaves out (hermes_rsync_excludes), so both traversals agree.
    first=1
    for p in "${WORKSPACE_REBUILDABLE[@]}"; do
      [[ "$p" == */ ]] || continue
      (( first )) || rebuild+=(-o)
      rebuild+=(-name "${p%/}")
      first=0
    done
    [[ -d "${HERMES_DATA}/workspace" && ! -L "${HERMES_DATA}/workspace" ]] &&
      workspaces+=("${HERMES_DATA}/workspace")
    if [[ -d "${HERMES_DATA}/profiles" && ! -L "${HERMES_DATA}/profiles" ]]; then
      while IFS= read -r -d '' root; do
        workspaces+=("$root")
      done < <(find "${HERMES_DATA}/profiles" -mindepth 2 -maxdepth 2 -type d -name workspace -print0 \
                 2>>"$err_file" || true)
    fi
    for root in "${workspaces[@]}"; do
      while IFS= read -r -d '' db; do
        DISCOVERED_DBS+=("$db")
      done < <(find "$root" \( "${rebuild[@]}" \) -type d -prune -o \
                 -type f \( "${db_names[@]}" \) -print0 \
                 2>>"$err_file" || true)
    done
  elif [[ -e "$HERMES_DATA" ]]; then
    printf 'hermes_data exists but is not a readable directory\n' >> "$err_file"
  fi

  # webui_data: webui.db, vector_db/chroma.sqlite3 and any other SQLite file,
  # skipping the same trees the file copy leaves out.
  if [[ -d "$WEBUI_DATA" ]]; then
    local wprune=() wfirst=1
    for p in "${WEBUI_EXCLUDES[@]}"; do
      [[ "$p" == */ ]] || continue
      (( wfirst )) || wprune+=(-o)
      if [[ "$p" == /* ]]; then
        wprune+=(-path "${WEBUI_DATA}${p%/}")
      else
        wprune+=(-name "${p%/}")
      fi
      wfirst=0
    done
    while IFS= read -r -d '' db; do
      DISCOVERED_DBS+=("$db")
    done < <(find "$WEBUI_DATA" \( "${wprune[@]}" \) -prune -o \
               -type f \( "${db_names[@]}" \) -print0 \
               2>>"$webui_err" || true)
  fi

  if [[ -s "$err_file" ]]; then
    event "hermes_data_unreadable" "count=1"
    mark_incomplete "hermes_data_unreadable"
    warn "Some durable-state entries could not be read; this run is INCOMPLETE."
  fi
  if [[ -s "$webui_err" ]]; then
    event "webui_data_unreadable" "count=1"
    mark_incomplete "webui_data_unreadable"
    warn "Some webui_data entries could not be read; this run is INCOMPLETE."
  fi
  rm -f "$err_file" "$webui_err" 2>/dev/null || true
  return 0
}

DB_COUNT=0
DB_FAILED=0
DB_NONSQLITE=0
DB_PLAIN_FAILED=0
DB_REJECTED=0
FAILED_DBS=()
NONSQLITE_DBS=()

# Paths are staged RELATIVE TO THE REPO (e.g. databases/webui_data/webui.db).
# restore.sh relies on this layout.
# Copy a validated, regular, non-symlink file into files/ at its repo-relative
# path -- where rsync would have put it had its name not matched a database
# pattern. The caller has already run valid_rel_path and classify_db_file.
copy_plain_file() {  # <abs path> <repo-relative path>
  local dest="${STAGING_DIR}/files/$2"
  [[ -f "$1" && ! -L "$1" ]] || return 1
  mkdir -p -- "$(dirname -- "$dest")" || return 1
  cp --no-dereference --preserve=mode,timestamps -- "$1" "$dest" 2>/dev/null
}

discover_databases
if (( ${#DISCOVERED_DBS[@]} > 0 )); then
  [[ "$MODE" == "dryrun" ]] || log "Found ${#DISCOVERED_DBS[@]} database file(s) to snapshot."
fi

for db in "${DISCOVERED_DBS[@]}"; do
  rc=0
  snapshot_one_db "$db" || rc=$?
  case "$rc" in
    0) DB_COUNT=$(( DB_COUNT + 1 )) ;;
    1) DB_FAILED=$(( DB_FAILED + 1 )); FAILED_DBS+=("$db")
       warn "Could not capture ${SNAPSHOT_REL} via SQLite." ;;
    2) DB_NONSQLITE=$(( DB_NONSQLITE + 1 )); NONSQLITE_DBS+=("$SNAPSHOT_REL")
       # Not SQLite by its header, so there is nothing to snapshot. The file
       # was left out of the rsync (by name), so copy it as a plain file.
       if copy_plain_file "$db" "$SNAPSHOT_REL"; then
         warn "${SNAPSHOT_REL} is not a SQLite database (header); copied as a plain file."
       else
         DB_PLAIN_FAILED=$(( DB_PLAIN_FAILED + 1 ))
         warn "${SNAPSHOT_REL} is not a SQLite database (header) and could not be copied."
       fi ;;
    3) DB_REJECTED=$(( DB_REJECTED + 1 ))
       # Count only. The raw name is attacker-controlled and is NEVER logged.
       warn "A discovered path failed the name allow-list; skipping it." ;;
  esac
done
if (( DB_REJECTED > 0 )); then
  event "db_path_rejected" "count=${DB_REJECTED}"
  mark_incomplete "db_path_rejected"
fi
if (( DB_PLAIN_FAILED > 0 )); then
  event "plain_db_copy_failed" "count=${DB_PLAIN_FAILED}"
  mark_incomplete "plain_db_copy_failed"
fi

# --- Allow-list durable non-database state ---------------------------------
# A partial rsync (exit 23/24: some files vanished or could not be transferred)
# means durable state is missing from the snapshot, so the run is INCOMPLETE.
# Other rsync exit codes are loud warnings as before. The label is a fixed
# string, never a path, so no untrusted name reaches the event log.
rsync_classify() {
  local rc="$1" label="$2"
  if (( rc == 23 || rc == 24 )); then
    event "rsync_partial" "source=${3}" "exit=${rc}"
    mark_incomplete "rsync_partial:${3}"
    warn "rsync for ${label} was partial (exit ${rc}); this run is INCOMPLETE."
  elif (( rc != 0 )); then
    warn "rsync reported issues copying ${label}; continuing."
  fi
}

if [[ -d "${HAVEN_DATA_DIR}/webui_data/uploads" ]]; then
  mkdir -p "${STAGING_DIR}/files/webui_data/uploads"
  rc=0; rsync -a "${HAVEN_DATA_DIR}/webui_data/uploads/" "${STAGING_DIR}/files/webui_data/uploads/" 2>/dev/null || rc=$?
  rsync_classify "$rc" "Open WebUI uploads" "webui_uploads"
fi

# The rest of webui_data is captured by exclusion, so new durable state is never
# silently missed. Left out: uploads/ (copied above), re-downloadable model
# caches, the legacy webui_data/caddy tree, and live SQLite files (the database
# step snapshots those).
if [[ -d "$WEBUI_DATA" ]]; then
  mkdir -p "${STAGING_DIR}/files/webui_data"
  mapfile -d '' -t WEBUI_RSYNC_EXCL < <(webui_rsync_excludes)
  rc=0
  rsync -a "${WEBUI_RSYNC_EXCL[@]}" \
    "${WEBUI_DATA}/" "${STAGING_DIR}/files/webui_data/" 2>/dev/null || rc=$?
  rsync_classify "$rc" "Open WebUI data" "webui_data"
  unset WEBUI_RSYNC_EXCL
fi

# Durable hermes_data: capture the WHOLE tree by exclusion (see HERMES_EXCLUDES).
# NOTE: webui/ is deliberately KEPT. hermes/Dockerfile clones the Hermes WebUI
# INTO the image, so the application code is not user state; ~/.hermes/webui
# holds durable user data (attachments/, sessions/, settings.json,
# workspaces.json, last_workspace.txt). The generic rules already drop its
# *.log files and cache *.json.
if [[ -d "$HERMES_DATA" ]]; then
  mkdir -p "${STAGING_DIR}/files/hermes_data"
  mapfile -d '' -t HERMES_RSYNC_EXCL < <(hermes_rsync_excludes)
  rc=0
  rsync -a "${HERMES_RSYNC_EXCL[@]}" \
    "${HERMES_DATA}/" "${STAGING_DIR}/files/hermes_data/" 2>/dev/null || rc=$?
  rsync_classify "$rc" "durable hermes_data" "hermes_data"
  unset HERMES_RSYNC_EXCL
fi

if [[ -d "${HAVEN_HERMES_HOME_DIR}" ]]; then
  rc=0
  rsync -a \
    --exclude='cache/' --exclude='tools/' --exclude='installs/' \
    --exclude='node_modules/' --exclude='.git/' --exclude='venv/' --exclude='.venv/' \
    --exclude='__pycache__/' --exclude='*.pyc' \
    --exclude='*.db' --exclude='*.sqlite' --exclude='*.sqlite3' \
    "${HAVEN_HERMES_HOME_DIR}/" "${STAGING_DIR}/hermes/" 2>/dev/null || rc=$?
  rsync_classify "$rc" "the .hermes durable state" "dot_hermes"
fi

# The Kanidm login database (#682): only Kanidm's own consistent backups, never
# its live files. The newest scheduled one and the newest pre-upgrade one go to
# files/kanidm/, readable by this account alone. Nothing happens on a host that
# never turned Kanidm on. The files hold password hashes and passkeys.
local login_state=/etc/haven/kanidm login_dir="$HAVEN_DATA_DIR/kanidm/data/backup"
local login_kind login_file login_real login_online=0
[[ "${HAVEN_KANIDM_TEST:-}" != 1 || -z "${HAVEN_KANIDM_STATE:-}" ]] || login_state="$HAVEN_KANIDM_STATE"
if [[ "$MODE" != dryrun && -f "$login_state/domain" ]]; then
  # Kanidm can write there, so a link is never followed: a linked directory
  # lists nothing, and the copy starts from inside the directory it verified.
  login_real="$(cd -P -- "$HAVEN_DATA_DIR" 2>/dev/null && pwd -P)/kanidm/data/backup" || login_real=""
  for login_kind in backup pre-upgrade; do
    # The names hold a fixed-width UTC time or a version before it, so the newest is picked by age.
    login_file="$(find "$login_dir" -maxdepth 1 -type f -name "${login_kind}-*.json.gz" -printf '%T@\t%f\n' \
      2>/dev/null | sort -n | tail -n1 | cut -f2)" || login_file=""
    [[ "$login_file" =~ ^[A-Za-z0-9.:-]+$ ]] || continue
    if { [[ -d "$STAGING_DIR/files/kanidm" ]] || mkdir -m 0700 -- "$STAGING_DIR/files/kanidm"; } &&
       (umask 077; to="$(cd -- "$STAGING_DIR/files/kanidm" && pwd)" && cd -P -- "$login_dir" &&
          [[ "$(pwd -P)" == "$login_real" ]] && cp --no-dereference -- "./$login_file" "$to/$login_file") 2>/dev/null &&
       [[ -f "$STAGING_DIR/files/kanidm/$login_file" && ! -L "$STAGING_DIR/files/kanidm/$login_file" ]]; then
      [[ "$login_kind" != backup ]] || login_online=1
    else
      rm -f -- "$STAGING_DIR/files/kanidm/$login_file"
    fi
  done
  if [[ -f "$login_state/enabled" ]] && (( ! login_online )); then
    mark_incomplete "login_backup_missing"
    event "login_backup_missing" "severity=high"
    warn "Kanidm is on, but none of its backups could be captured."
  fi
fi

# OPENHANDS_STATE_DIR is no longer captured: the legacy OpenHands runtime is
# retired (ADR-0012) and its state stays in place on the host.

# The userns-remap offset (ADR-0013): 0 is rootful. An unsafe or invalid source
# is never read as 0 silently; the run is marked incomplete.
local userns_base
# shellcheck source=scripts/lib/userns-base.sh
source "${HAVEN_LIB_DIR}/userns-base.sh"
if ! userns_base="$(haven_userns_base 2>/dev/null)"; then
  userns_base=0
  mark_incomplete "userns_base_invalid"
fi

local identity_record="$HAVEN_DATA_DIR/.persona-identities"
local identity_capture=absent identity_copy="$STAGING_DIR/env/persona-identities"
if [[ -e "$identity_record" || -L "$identity_record" ]]; then
  # shellcheck source=scripts/lib/persona-reservations.sh
  source "${HAVEN_LIB_DIR}/persona-reservations.sh"
  identity_capture=incomplete
  if [[ -f "$identity_record" && ! -L "$identity_record" &&
        "$(stat -c '%u:%g:%a:%h' -- "$identity_record" 2>/dev/null)" == 0:0:600:1 ]] &&
     install -m 0600 -- "$identity_record" "$identity_copy" &&
     persona_validate_reservations "$identity_copy"; then
    identity_capture=complete
  else
    rm -f -- "$identity_copy"
    mark_incomplete "persona_identities_incomplete"
  fi
fi

# #684: who the owner of Haven is and other people's Matrix accounts. The owner of
# each persona is in its declaration, staged below.
local owner_record=/etc/haven/owners/state.json
[[ "${HAVEN_OWNER_TEST:-}" != 1 || -z "${HAVEN_OWNER_STATE:-}" ]] || owner_record="$HAVEN_OWNER_STATE"
if [[ -e "$owner_record" || -L "$owner_record" ]] &&
   ! { [[ -f "$owner_record" && ! -L "$owner_record" ]] &&
       install -m 0600 -- "$owner_record" "$STAGING_DIR/env/persona-owners.json"; }; then
  mark_incomplete "persona_owners_incomplete"
fi
# #687: beside it, the persona limits an admin set, whose sign-in an admin reset, when sessions
# were last ended, a changed Matrix link that waits for its person, and accounts Haven locked.
local owner_extra owner_file
for owner_extra in limits resets ended relinks locks; do
  owner_file="${owner_record%/*}/${owner_extra}.json"
  if [[ -e "$owner_file" || -L "$owner_file" ]] &&
     ! { [[ -f "$owner_file" && ! -L "$owner_file" ]] &&
         install -m 0600 -- "$owner_file" "$STAGING_DIR/env/persona-${owner_extra}.json"; }; then
    mark_incomplete "persona_owners_incomplete"
  fi
done

# Persona declarations (/etc/haven/personas/*.env) are staged under env/personas
# and nothing else under /etc/haven is read: above all not persona-keys/ (ADR-0011).
# Only a fixed-name glob of that one directory is opened, never a listing of
# /etc/haven, and names must pass persona_valid_name before they are used.
# The name validator is loaded only when a declaration or persona storage exists.
need_persona_lib() {
  declare -F persona_valid_name >/dev/null && return 0
  # shellcheck source=scripts/lib/persona-reservations.sh
  source "${HAVEN_LIB_DIR}/persona-reservations.sh"
}
local decl_state=absent decl_count=0 decl_file decl_name
local -a decl_names=()
if [[ -e "$PERSONA_DECLARATIONS" || -L "$PERSONA_DECLARATIONS" ]]; then
  decl_state=complete
  if [[ -d "$PERSONA_DECLARATIONS" && ! -L "$PERSONA_DECLARATIONS" ]]; then
    for decl_file in "$PERSONA_DECLARATIONS"/*.env; do
      [[ -e "$decl_file" || -L "$decl_file" ]] || continue
      decl_name="${decl_file##*/}"; decl_name="${decl_name%.env}"
      need_persona_lib
      if ! persona_valid_name "$decl_name" || [[ "$decl_name" == canvas ]]; then
        decl_state=incomplete
        continue
      fi
      decl_names+=("$decl_name")
      decl_count=$(( decl_count + 1 ))
      if [[ -f "$decl_file" && ! -L "$decl_file" ]] &&
         mkdir -p -- "$STAGING_DIR/env/personas" &&
         (umask 077; install -m 0600 -- "$decl_file" "$STAGING_DIR/env/personas/$decl_name.env") 2>/dev/null; then
        :
      else
        rm -f -- "$STAGING_DIR/env/personas/$decl_name.env"
        decl_state=incomplete
      fi
    done
  else
    decl_state=incomplete
  fi
  if [[ "$decl_state" == incomplete ]]; then
    mark_incomplete "persona_declarations_incomplete"
    event "persona_declarations" "status=incomplete" "count=${decl_count}"
  fi
fi

# A reservation record that is missing while a persona is declared, or while
# persona storage exists, would leave a snapshot that cannot restore ownership.
if [[ "$identity_capture" == absent ]]; then
  data_dir_personas=0
  for _pd in "$HAVEN_DATA_DIR"/*_data; do
    [[ -d "$_pd" ]] || continue
    _pn="${_pd##*/}"; _pn="${_pn%_data}"
    case "$_pn" in hermes|webui|ollama|canvas|backup|deploy) continue ;; esac
    need_persona_lib
    persona_valid_name "$_pn" && [[ "$_pn" != canvas ]] && data_dir_personas=$(( data_dir_personas + 1 ))
  done
  unset _pd _pn
  if (( decl_count > 0 || data_dir_personas > 0 )); then
    identity_capture=incomplete
    mark_incomplete "persona_identities_missing"
    event "persona_identities_missing" "declared=${decl_count}" "data_dirs=${data_dir_personas}"
    warn "Persona declarations or storage exist but the identity reservation record is missing."
  fi
  unset data_dir_personas
fi
# Each declared persona needs its storage and a reservation.
local decl_no_data=0 decl_no_reservation=0
for decl_name in "${decl_names[@]}"; do
  [[ -d "$HAVEN_DATA_DIR/${decl_name}_data" && ! -L "$HAVEN_DATA_DIR/${decl_name}_data" ]] ||
    decl_no_data=$(( decl_no_data + 1 ))
  if [[ "$identity_capture" == complete ]] && ! grep -q -- "^${decl_name}:" "$identity_copy"; then
    decl_no_reservation=$(( decl_no_reservation + 1 ))
  fi
done
if (( decl_no_data > 0 )); then
  mark_incomplete "persona_declared_no_data"
  event "persona_declared_no_data" "count=${decl_no_data}"
fi
if (( decl_no_reservation > 0 )); then
  mark_incomplete "persona_declared_no_reservation"
  event "persona_declared_no_reservation" "count=${decl_no_reservation}"
fi

local canvas_state=absent canvas_ids=none canvas_owner canvas_key canvas_path
local canvas_root="$HAVEN_DATA_DIR/canvas_data"
if [[ -e "$canvas_root" || -L "$canvas_root" ]]; then
  canvas_state=incomplete
  canvas_ids="$(_haven_file_get "$HAVEN_STACK_ENV_FILE" CANVAS_UID):$(_haven_file_get "$HAVEN_STACK_ENV_FILE" CANVAS_GID)"
  if [[ -e "$canvas_root/settings-key.recovered" || -L "$canvas_root/settings-key.recovered" ]]; then
    canvas_key=""
    if [[ -f "$canvas_root/settings-key.recovered" && ! -L "$canvas_root/settings-key.recovered" &&
          "$(stat -c '%u:%a' -- "$canvas_root/settings-key.recovered" 2>/dev/null)" == 0:600 &&
          "$(realpath -e -- "$canvas_root/settings-key.recovered" 2>/dev/null)" == "$canvas_root/settings-key.recovered" ]]; then
      canvas_key="$(< "$canvas_root/settings-key.recovered")"
    fi
  else
    canvas_key="$(_haven_file_get "$HAVEN_STACK_ENV_FILE" CANVAS_STATE_KEY)"
  fi
  # Under userns-remap the mounted children carry base + id (ADR-0013). The
  # manifest keeps the plain ids; a restore adds the base of its own host.
  canvas_owner="$canvas_ids"
  if (( userns_base != 0 )) && [[ "$canvas_ids" =~ ^([1-9][0-9]*):([1-9][0-9]*)$ ]]; then
    canvas_owner="$(( BASH_REMATCH[1] + userns_base )):$(( BASH_REMATCH[2] + userns_base ))"
  fi
  # Only the system capture helper may attest that there are no writers.
  # Copy each authorized root separately so relative symlinks cannot escape it.
  if (( EXTERNAL_CONTROL )) && [[ "$MODE" != dryrun &&
       -f "$CONTROL_RUN_DIR/canvas-ready" && ! -L "$CONTROL_RUN_DIR/canvas-ready" &&
       "$canvas_ids" =~ ^[1-9][0-9]*:[1-9][0-9]*$ &&
       "$canvas_key" =~ ^[A-Za-z0-9+/]{43}=$ &&
       "$(stat -c '%u:%a' -- "$canvas_root" 2>/dev/null)" == 0:700 ]]; then
    canvas_state=complete
    for canvas_path in persona projects; do
      if [[ ! -d "$canvas_root/$canvas_path" ||
            "$(realpath -e -- "$canvas_root/$canvas_path" 2>/dev/null)" != "$canvas_root/$canvas_path" ||
            "$(stat -c '%u:%g:%a' -- "$canvas_root/$canvas_path" 2>/dev/null)" != "$canvas_owner:700" ]] ||
         ! mkdir -p -- "$STAGING_DIR/files/canvas_data/$canvas_path" ||
         ! rsync -ax --safe-links --no-devices --no-specials --no-owner --no-group \
            --chmod=Du=rwx,Dgo=,Fu+rw,Fgo= "$canvas_root/$canvas_path/" \
            "$STAGING_DIR/files/canvas_data/$canvas_path/" >/dev/null 2>&1; then
        canvas_state=incomplete
        break
      fi
    done
    if [[ "$canvas_state" == complete ]]; then
      (umask 077; printf '%s\n' "$canvas_key" > "$STAGING_DIR/env/canvas-state-key") ||
        canvas_state=incomplete
    fi
  fi
  unset canvas_key
  if [[ "$canvas_state" != complete ]]; then
    # A partial cold copy must not be mistaken for a recoverable Canvas tree.
    rm -rf -- "$STAGING_DIR/files/canvas_data" "$STAGING_DIR/env/canvas-state-key"
    mark_incomplete "canvas_capture_incomplete"
    warn "Canvas cold capture was unavailable or incomplete."
  fi
  event "canvas_capture" "status=$canvas_state"
fi

# Declared persona trees: every app directory under each reserved persona's
# private root, named by the reservation record. Ownership is not stored; the
# record restores it. The root helper pauses running persona containers.
local persona_capture=absent persona_list="" persona_consistency=online
local persona_name persona_uid persona_gid persona_root persona_child persona_owner
local persona_excludes=() matrix_dir
local persona_state persona_state_out persona_skipped="" staging_word staging_gate_marked=0
if [[ "$identity_capture" == incomplete ]]; then
  persona_capture=incomplete
elif [[ "$identity_capture" == complete ]]; then
  # "paused" only when the root helper recorded a pause with no failure: a
  # failed pause or container listing leaves persona-pause-failed (#560).
  if (( EXTERNAL_CONTROL )) && [[ -f "$CONTROL_RUN_DIR/persona-paused" && ! -L "$CONTROL_RUN_DIR/persona-paused" &&
        ! -e "$CONTROL_RUN_DIR/persona-pause-failed" && ! -L "$CONTROL_RUN_DIR/persona-pause-failed" ]]; then
    persona_consistency=paused
  fi
  while IFS=: read -r persona_name persona_uid persona_gid; do
    persona_root="$HAVEN_DATA_DIR/${persona_name}_data"
    [[ "$persona_name" != canvas ]] && [[ -e "$persona_root" || -L "$persona_root" ]] || continue
    [[ "$persona_capture" == absent ]] && persona_capture=complete
    persona_list+="${persona_list:+,}$persona_name"
    [[ "$MODE" != dryrun ]] || continue
    if [[ -L "$persona_root" || ! -d "$persona_root" ||
          "$(stat -c '%u:%g:%a' -- "$persona_root" 2>/dev/null)" != 0:0:700 ]]; then
      persona_capture=incomplete
      continue
    fi
    # ADR-0011: read the encryption state before touching the tree. A locked
    # persona (key absent) or one whose state cannot be verified shows encoded
    # names and ciphertext, so it is skipped and the capture is marked
    # incomplete. Only fixed state words are logged, never tool output.
    persona_state=unverified
    if persona_state_out="$(python3 -IB "$PERSONA_KEYS_TOOL" status "$persona_name" "$persona_root" 2>/dev/null)"; then
      case "$persona_state_out" in unencrypted|encrypted) persona_state="$persona_state_out" ;; esac
    elif [[ "$persona_state_out" == locked ]]; then
      persona_state=locked
    fi
    # An encrypted persona is copied only into encrypted staging whose key is
    # present now. Never to plain staging (#561); the reason is a fixed word.
    if [[ "$persona_state" == encrypted ]]; then
      staging_word="$(staging_state)"
      if [[ "$staging_word" != encrypted ]]; then
        persona_state=unstaged
        if (( ! staging_gate_marked )); then
          staging_gate_marked=1
          mark_incomplete "persona_staging_${staging_word}"
        fi
      fi
    fi
    if [[ "$persona_state" != unencrypted && "$persona_state" != encrypted ]]; then
      persona_capture=incomplete
      persona_skipped+="${persona_skipped:+,}$persona_name:$persona_state"
      warn "Persona $persona_name is $persona_state and was not captured."
      continue
    fi
    while IFS= read -r -d '' persona_child; do
      # The root-owned secrets directory (#428) is captured too; other children are persona-owned.
      persona_owner="$(( persona_uid + userns_base )):$(( persona_gid + userns_base ))"
      [[ "$persona_child" != .secrets ]] || persona_owner=0:0
      persona_excludes=()
      # #695: a readable file browser password, left by an earlier release until
      # persona-files-account.py removes it, never enters a new backup.
      if [[ "$persona_child" == .secrets ]]; then
        persona_excludes+=(--exclude=/files-admin-password --exclude=/files-config.yaml '--exclude=/.new.*')
      fi
      if [[ "$persona_child" == persona ]]; then
        # Fail closed: nothing of this Hermes home is copied until the link is gone.
        if matrix_keys_linked "$persona_root/$persona_child"; then
          persona_capture=incomplete
          event "persona_matrix_keys" "status=linked" "persona=$persona_name"
          warn "Persona $persona_name has a link in its Matrix key store path; its Hermes home was not captured."
          continue
        fi
        for matrix_dir in "${MATRIX_KEY_DIRS[@]}"; do persona_excludes+=("--exclude=/$matrix_dir/"); done
      fi
      # The provisioner admits only app-shaped, persona-owned private directories.
      if [[ ! "$persona_child" =~ ^[a-z][a-z0-9-]{0,15}$ && "$persona_child" != .secrets || -L "$persona_root/$persona_child" ||
            ! -d "$persona_root/$persona_child" ||
            "$(stat -c '%u:%g:%a' -- "$persona_root/$persona_child" 2>/dev/null)" != "$persona_owner:700" ]] ||
         ! mkdir -p -- "$STAGING_DIR/files/personas/$persona_name/$persona_child" ||
         ! rsync -ax --safe-links --no-devices --no-specials --no-owner --no-group \
            --exclude='node_modules/' --exclude='__pycache__/' --exclude='.cache/' "${persona_excludes[@]}" \
            --chmod=Du=rwx,Dgo=,Fu+rw,Fgo= "$persona_root/$persona_child/" \
            "$STAGING_DIR/files/personas/$persona_name/$persona_child/" >/dev/null 2>&1; then
        persona_capture=incomplete
      fi
    done < <(find "$persona_root" -mindepth 1 -maxdepth 1 -printf '%f\0' 2>/dev/null)
  done < "$identity_copy"
fi
if [[ "$persona_capture" == incomplete ]]; then
  mark_incomplete "persona_capture_incomplete"
  warn "Declared persona capture was unavailable or incomplete."
fi
[[ "$persona_capture" == absent ]] ||
  event "persona_capture" "status=$persona_capture" "personas=${persona_list:-none}" "consistency=$persona_consistency" "skipped=${persona_skipped:-none}"

# Persona and Canvas databases are checked in staging (the weekly restore test
# does not read persona data). A copy is checked, never the staged file itself,
# so the staged WAL is left as captured. A failure under a projects/ tree is an
# event only: a user project may hold a deliberately broken fixture.
check_staged_databases() {
  local root f head16 rel sfx qdir="${STAGING_DIR}/.qcheck" res
  local checked=0 bad=0 bad_projects=0 unverifiable=0
  [[ "$MODE" != dryrun ]] || return 0
  for root in "$STAGING_DIR/files/personas" "$STAGING_DIR/files/canvas_data"; do
    [[ -d "$root" ]] || continue
    while IFS= read -r -d '' f; do
      head16="$(od -An -v -tx1 -N16 -- "$f" 2>/dev/null)" || continue
      head16="${head16//[[:space:]]/}"
      [[ "$head16" == "$SQLITE_MAGIC" ]] || continue
      if ! command -v sqlite3 >/dev/null 2>&1; then
        unverifiable=1
        break 2
      fi
      checked=$(( checked + 1 ))
      rel="/${f#"$STAGING_DIR/files/"}"
      rm -rf -- "$qdir"
      mkdir -m 0700 -- "$qdir" || { unverifiable=1; break 2; }
      res=""
      if cp --no-dereference -- "$f" "$qdir/db" 2>/dev/null; then
        for sfx in -wal -shm -journal; do
          [[ -f "${f}${sfx}" && ! -L "${f}${sfx}" ]] && cp --no-dereference -- "${f}${sfx}" "${qdir}/db${sfx}" 2>/dev/null
        done
        res="$(sqlite3 "$qdir/db" 'PRAGMA quick_check;' 2>/dev/null | head -n1)" || res=""
      fi
      if [[ "$res" != ok ]]; then
        if [[ "$rel" == */projects/* ]]; then bad_projects=$(( bad_projects + 1 )); else bad=$(( bad + 1 )); fi
      fi
    done < <(find "$root" -type f \( -name '*.db' -o -name '*.sqlite' -o -name '*.sqlite3' \) -print0 2>/dev/null)
  done
  rm -rf -- "$qdir"
  if (( unverifiable )); then
    event "db_quick_check_unavailable" "reason=no_sqlite3"
    mark_incomplete "db_quick_check_unavailable"
  fi
  if (( bad_projects > 0 )); then
    event "db_quick_check_failed" "scope=projects" "count=${bad_projects}" "severity=low"
  fi
  if (( bad > 0 )); then
    event "db_quick_check_failed" "scope=state" "count=${bad}" "severity=high"
    mark_incomplete "db_quick_check_failed"
    warn "${bad} persona or Canvas database(s) failed quick_check in staging; this run is INCOMPLETE."
  fi
  return 0
}
check_staged_databases

unpause_webui || die "Could not resume app containers after capture."
[[ "$MODE" == "dryrun" ]] || ok "Capture complete; application services resumed."

# --- Cold-copy fallback ----------------------------------------------------
# Uses the SAME run-time discovered list, never a hardcoded one. A database that
# could not be captured online is retried with its client container STOPPED and
# MUST pass quick_check. The cold copy now stops ONLY the containers the FAILED
# databases need, and NEVER calls die(): a database it still cannot capture is
# reported (cold_copy_failed) and left out of the snapshot, which makes the run
# INCOMPLETE (exit 3) rather than aborting it (exit 1) into a retry loop. That
# is exactly what backup/README.md documents. A genuine non-SQLite file is
# skipped, not fatal; a REJECTED path is skipped too (it was counted and already
# made the run incomplete).
if (( DB_FAILED > 0 )); then
  warn "${DB_FAILED} database(s) could not be captured online."
  if (( EXTERNAL_CONTROL )); then
    # The cold copy needs container control, which this unit does not hold: the
    # capture unit has no docker socket by design. Leave the database out of the
    # snapshot (INCOMPLETE) -- never reach for a docker command here.
    event "cold_copy_skipped" "reason=external_control" "failed_dbs=${DB_FAILED}"
    warn "Skipping the cold copy: container control is external to this unit."
    mark_incomplete "cold_copy_skipped:external_control"
  elif (( DATA_UNREADABLE )); then
    # The preflight already proved this process cannot read the data. Stopping
    # the stack here would only kill in-flight agent sessions for nothing.
    event "cold_copy_skipped" "reason=data_unreadable" "failed_dbs=${DB_FAILED}"
    warn "Skipping the cold copy: a data tree is not readable by this process. No container will be stopped."
    mark_incomplete "cold_copy_skipped:data_unreadable"
  elif ! command -v docker >/dev/null 2>&1; then
    # No docker: nothing can be stopped and no cold copy is possible. That is a
    # missing snapshot, not an abort -- mark it INCOMPLETE and keep the run.
    event "cold_copy_skipped" "reason=docker_unavailable" "failed_dbs=${DB_FAILED}"
    warn "Cannot produce consistent database copies and cannot fall back: docker is unavailable."
    mark_incomplete "cold_copy_skipped:docker_unavailable"
  else
    # Which containers do the FAILED databases need? Match their absolute paths
    # against the fixed data-dir prefixes (ours, not container-provided).
    wfail=0; afail=0
    for db in "${FAILED_DBS[@]}"; do
      [[ "$db" == "${HAVEN_WEBUI_DATA_DIR}/"* ]] && wfail=1
      [[ "$db" == "${HAVEN_HERMES_DATA_DIR}/"* ]] && afail=1
    done

    # webui_frozen = the container owning the failed databases is frozen
    # (stopped/paused) at a single point in time, so they may be copied cold.
    # When there is nothing to freeze it counts as frozen; a database whose
    # container could NOT be frozen is left out of the snapshot instead of being
    # copied while it is still being written. hermes_data has no writer.
    webui_frozen=0; stop_failed=0
    (( wfail )) || webui_frozen=1

    cold_targets=()
    (( wfail )) && cold_targets+=(open-webui)
    for c in "${cold_targets[@]}"; do
      is_running "$c" || continue
      if docker stop "$c" >/dev/null 2>&1; then
        STOPPED_CONTAINERS+=("$c")
        [[ "$c" == "open-webui" ]] && webui_frozen=1
      else
        # Do NOT die: unable to stop is an INCOMPLETE run, not an abort, and
        # nothing may be copied while the database is still being written.
        stop_failed=1
        mark_incomplete "cold_copy_stop_failed:${c}"
        warn "Could not stop ${c}; its databases will not be cold-copied."
      fi
    done
    # A paused stack is already frozen at a single point in time.
    [[ "$CONSISTENCY" == "paused" ]] && webui_frozen=1

    if (( stop_failed )); then
      # Restart anything already stopped; copy nothing while a writer is live.
      restart_stopped
    else
      cold_handled=0
      if (( wfail && ! webui_frozen )); then
        warn "open-webui could not be frozen, so its failed databases stay out of this snapshot; the run is INCOMPLETE."
        mark_incomplete "cold_copy_stop_failed:open-webui"
        cold_handled=1
      fi
      if (( (wfail && webui_frozen) || afail )); then
        warn "Falling back to a cold copy. Only the containers the failed databases need are stopped."
        event "cold_copy_fallback" "failed_dbs=${DB_FAILED}"
        CONSISTENCY="cold"
        sleep 3
        for db in "${FAILED_DBS[@]}"; do
          [[ -f "$db" && ! -L "$db" ]] || continue
          # Skip a database whose container is not frozen: it is left out (which
          # makes the run incomplete) rather than copied while being written.
          if [[ "$db" == "${HAVEN_WEBUI_DATA_DIR}/"* ]] && (( ! webui_frozen )); then
            continue
          fi
          crc=0; cold_copy_db "$db" || crc=$?
          case "$crc" in
            0) DB_COUNT=$(( DB_COUNT + 1 )) ;;
            2) warn "Skipping cold copy of non-SQLite ${SNAPSHOT_REL}." ;;
            3) : ;;   # rejected: already counted, already incomplete
            *) # Cannot capture even cold: report it, keep the other databases,
               # drop any partial staging, and make the run INCOMPLETE -- never
               # die into a retry loop.
               rm -f "${STAGING_DIR}/databases/${SNAPSHOT_REL}" 2>/dev/null || true
               event "cold_copy_failed" "severity=high"
               warn "Cold copy could not capture ${SNAPSHOT_REL}; it stays out of the snapshot and this run is INCOMPLETE."
               mark_incomplete "cold_copy_failed" ;;
          esac
        done
        restart_stopped
        cold_handled=1
      fi
      if (( ! cold_handled )); then
        # No container could be stopped for the failed databases (e.g. it was not
        # running), so the cold copy is skipped entirely. The databases stay out
        # of the snapshot, which is what makes the run INCOMPLETE -- never 0.
        event "cold_copy_skipped" "reason=no_container_stopped" "failed_dbs=${DB_FAILED}"
        warn "No container may be stopped for the failed databases, so they stay out of this snapshot; the run is INCOMPLETE."
        mark_incomplete "cold_copy_skipped:no_container_stopped"
      fi
    fi
  fi
fi

# Open WebUI's own database is the chat history. A run without it is not
# complete, whatever else was captured (a missing, replaced or uncapturable file).
if [[ ! -s "${STAGING_DIR}/databases/webui_data/webui.db" ]]; then
  event "webui_db_missing" "severity=high"
  mark_incomplete "webui_db_missing"
  warn "webui.db is not in this snapshot; the run is INCOMPLETE."
fi

if (( DB_NONSQLITE > 0 )); then
  event "non_sqlite_db_skipped" "count=${DB_NONSQLITE}" \
        "paths=$(printf '%s,' "${NONSQLITE_DBS[@]}" | cut -c1-160)"
  warn "${DB_NONSQLITE} file(s) matched a database extension but are not SQLite; copied as plain files."
fi

[[ "$MODE" == "dryrun" ]] || ok "Captured ${DB_COUNT} database(s) (${CONSISTENCY})."

# ---------------------------------------------------------------------------
# STEP 4b. Capture host and platform state
# ---------------------------------------------------------------------------
[[ "$MODE" == "dryrun" ]] || log "Capturing host and platform state..."
HOST_DIR="${STAGING_DIR}/host"

OLLAMA_MODEL_COUNT=0
if (( EXTERNAL_CONTROL )); then
  # The capture unit holds no docker socket, so it makes NO docker call: the
  # root helper collected the host facts, and we copy them in. The ollama model
  # list is what the helper captured under host-info/.
  if [[ -d "${CONTROL_RUN_DIR}/host-info" ]]; then
    cp -a "${CONTROL_RUN_DIR}/host-info/." "${HOST_DIR}/" 2>/dev/null || true
    if [[ -f "${HOST_DIR}/ollama-models.txt" ]]; then
      OLLAMA_MODEL_COUNT="$(wc -l < "${HOST_DIR}/ollama-models.txt" 2>/dev/null | tr -d ' ')"
    fi
  fi
else
if is_running ollama; then
  docker exec ollama ollama list 2>/dev/null \
    | awk 'NR>1 {print $1}' > "${HOST_DIR}/ollama-models.txt" || true
  mkdir -p "${HOST_DIR}/modelfiles"
  while IFS= read -r m; do
    [[ -z "$m" ]] && continue
    safe="${m//[^A-Za-z0-9._-]/_}"
    docker exec ollama ollama show --modelfile "$m" \
      > "${HOST_DIR}/modelfiles/${safe}.Modelfile" 2>/dev/null || true
  done < "${HOST_DIR}/ollama-models.txt"
  OLLAMA_MODEL_COUNT="$(wc -l < "${HOST_DIR}/ollama-models.txt" 2>/dev/null | tr -d ' ')"
fi

if [[ -f "${HAVEN_ENV_FILE}" ]]; then
  "${COMPOSE[@]}" config --images > "${HOST_DIR}/container-images.txt" 2>/dev/null || true
fi
fi

for f in docker-compose.yml docker-compose.override.yml; do
  if [[ -f "${HAVEN_APP_DIR}/${f}" ]]; then
    cp -a "${HAVEN_APP_DIR}/${f}" "${HOST_DIR}/${f}" 2>/dev/null || true
  fi
done

for d in openwebui openhands hermes scripts status; do
  if [[ -d "${HAVEN_APP_DIR}/${d}" ]]; then
    mkdir -p "${HOST_DIR}/${d}"
    cp -a "${HAVEN_APP_DIR}/${d}/." "${HOST_DIR}/${d}/" 2>/dev/null || true
  fi
done

if command -v git >/dev/null 2>&1 && [[ -d "${HAVEN_APP_DIR}/.git" ]]; then
  {
    printf 'commit=%s\n' "$(git -C "$HAVEN_APP_DIR" rev-parse HEAD 2>/dev/null || echo unknown)"
    printf 'branch=%s\n' "$(git -C "$HAVEN_APP_DIR" rev-parse --abbrev-ref HEAD 2>/dev/null || echo unknown)"
    printf 'remote=%s\n' "$(git -C "$HAVEN_APP_DIR" config --get remote.origin.url 2>/dev/null || echo none)"
    printf 'dirty=%s\n'  "$(git -C "$HAVEN_APP_DIR" status --porcelain 2>/dev/null | wc -l | tr -d ' ')"
  } > "${HOST_DIR}/git-state.txt" 2>/dev/null || true
  git -C "$HAVEN_APP_DIR" diff HEAD > "${HOST_DIR}/uncommitted.patch" 2>/dev/null || true
  [[ -s "${HOST_DIR}/uncommitted.patch" ]] || rm -f "${HOST_DIR}/uncommitted.patch"
fi

# PRETTY_NAME from an os-release file, read as text and never executed. A
# missing, unreadable or oversized file, or no value, gives "unknown".
os_pretty_name() {  # FILE
  local line value=""
  if [[ -f "$1" && -r "$1" ]] && (( $(stat -L -c %s -- "$1") <= 65536 )); then
    while read -r line || [[ -n "$line" ]]; do
      [[ "$line" != PRETTY_NAME=* ]] || value="${line#PRETTY_NAME=}"
    done < "$1"
  fi
  case "$value" in
    \"*\") value="$(printf '%s\n' "${value:1:-1}" | sed 's/\\\([$"\\`]\)/\1/g')" ;;
    \'*\') value="${value:1:-1}" ;;
  esac
  printf '%s\n' "${value:-unknown}"
}

{
  printf 'hostname=%s\n'       "$(hostname -s 2>/dev/null)"
  printf 'os=%s\n'             "$(os_pretty_name /etc/os-release)"
  printf 'kernel=%s\n'         "$(uname -r 2>/dev/null)"
  printf 'arch=%s\n'           "$(uname -m 2>/dev/null)"
  printf 'total_ram_mb=%s\n'   "$(awk '/^MemTotal:/ {print int($2/1024)}' /proc/meminfo 2>/dev/null)"
  if (( EXTERNAL_CONTROL )); then
    # No docker socket here: the helper captured docker's version into
    # host-info/platform-docker.txt (or it is simply n/a).
    if [[ -f "${HOST_DIR}/platform-docker.txt" ]]; then
      printf 'docker=%s\n' "$(cat "${HOST_DIR}/platform-docker.txt" 2>/dev/null)"
    else
      printf 'docker=%s\n' 'n/a'
    fi
  else
    printf 'docker=%s\n'       "$(docker version --format '{{.Server.Version}}' 2>/dev/null || echo n/a)"
  fi
  printf 'tailscale_host=%s\n' "$(tailscale status --json 2>/dev/null | jq -r '.Self.HostName // "unknown"' 2>/dev/null || echo unknown)"
  printf 'backup_timer=%s\n'   "$(master_timer_state)"
} > "${HOST_DIR}/platform.txt" 2>/dev/null || true

chmod -R go-rwx "$HOST_DIR" 2>/dev/null || true

# ---------------------------------------------------------------------------
# STEP 4c. Stage the stack settings file (API keys and sign-in settings).
# On a bootstrapped system-mode host env/.env below is a copy of the paths-only
# layout file (HAVEN_ENV_FILE); the secrets live in HAVEN_STACK_ENV_FILE, a
# different file. It is staged 0600 as env/stack.env when it is a regular file
# (never a symlink). If it is a different file and cannot be copied, the run is
# INCOMPLETE. Its content is never printed, logged or put in the manifest.
# ---------------------------------------------------------------------------
stack_env_state=same_as_env
if [[ "$HAVEN_STACK_ENV_FILE" != "$HAVEN_ENV_FILE" && ! "$HAVEN_STACK_ENV_FILE" -ef "$HAVEN_ENV_FILE" ]]; then
  stack_env_state=incomplete
  if [[ -f "$HAVEN_STACK_ENV_FILE" && ! -L "$HAVEN_STACK_ENV_FILE" ]] &&
     (umask 077; install -m 0600 -- "$HAVEN_STACK_ENV_FILE" "${STAGING_DIR}/env/stack.env") 2>/dev/null; then
    stack_env_state=complete
  else
    rm -f -- "${STAGING_DIR}/env/stack.env"
    mark_incomplete "stack_env_incomplete"
    warn "The stack settings file could not be copied; this run is INCOMPLETE."
  fi
  event "stack_env_capture" "status=${stack_env_state}"
fi

# ---------------------------------------------------------------------------
# STEP 5. Write a manifest
# ---------------------------------------------------------------------------
cat > "${STAGING_DIR}/MANIFEST.txt" <<MANIFEST
haven backup manifest
=========================
created_utc        : $(date -u +%Y-%m-%dT%H:%M:%SZ)
source_host        : ${BACKUP_HOST}
consistency_method : ${CONSISTENCY}
run_status         : $( (( INCOMPLETE_COUNT > 0 )) && echo "incomplete" || echo "complete" )
databases_captured : ${DB_COUNT}
persona_identities : ${identity_capture}
persona_declarations: ${decl_state} (${decl_count})
stack_env          : ${stack_env_state}
canvas_capture     : ${canvas_state}
canvas_owner       : $( [[ "$canvas_state" == complete ]] && printf '%s' "$canvas_ids" || printf '%s' n/a )
persona_capture    : ${persona_capture} (${persona_list:-none}; ${persona_consistency})
persona_skipped    : ${persona_skipped:-none} (locked, unverified or unstaged encrypted personas; not captured)
ollama_models      : ${OLLAMA_MODEL_COUNT:-0} (names only; weights not backed up)
restic_version     : $(restic version 2>/dev/null | head -n1)
layout             : repo-relative (v2)

Contents
--------
databases/   Consistent SQLite snapshots, repo-relative, discovered at run time
             (webui_data/... and hermes_data/...).
files/       Uploads, vector data, and the whole durable hermes_data tree
             (rebuildable/volatile content excluded), repo-relative.
             canvas_data/{persona,projects} is a cold copy when present.
             personas/<persona>/<dir> copies each declared persona app tree;
             ownership comes from persona-identities on restore.
hermes/      Durable ~/.hermes state; runtime/cache content excluded.
host/        Compose files, scripts, Caddyfile, model list, host metadata.
env/         Active .env configuration (paths and names only on a bootstrapped host).
             stack.env is the stack settings file (API keys, sign-in settings) when
             it is a separate file; restore.sh saves it as .restored-<stamp>.
             personas/<name>.env are the persona declarations.
             canvas-state-key accompanies a complete Canvas cold copy.
             persona-identities records reserved host persona UID/GID pairs.

To restore, see backup/restore.sh in the haven repository.
MANIFEST

# ---------------------------------------------------------------------------
# STEP 6. Stage the configuration file
# ---------------------------------------------------------------------------
if [[ -f "${HAVEN_ENV_FILE}" ]]; then
  cp -a "${HAVEN_ENV_FILE}" "${STAGING_DIR}/env/.env"
  chmod 600 "${STAGING_DIR}/env/.env"
fi

# An unreadable staged entry (from an incomplete rsync) can make du fail; that
# must not abort an otherwise-finished run via the ERR trap, so absorb it.
STAGED_MB="$(du -sm "$STAGING_DIR" 2>/dev/null | cut -f1 || true)"
STAGED_MB="${STAGED_MB:-?}"

# STEP 7. Write STATUS. A fixed, secret-free record of what this capture did, so
# the upload unit can classify the run without reading a data tree, and a test
# can assert the outcome without parsing prose.
write_status
}   # end stage_backup()

# The dry-run report runs AFTER stage_backup(), so --dry-run exercises the whole
# capture path and still uploads nothing. It exits 0 itself, which is why no
# caller reaches upload_backup() in dry-run mode. STAGED_MB is set by
# stage_backup(); the fallback keeps the report safe in --upload-only, where
# stage_backup() did not run.
dry_run_report() {
  [[ -n "${STAGED_MB:-}" ]] || STAGED_MB="$(du -sm "$STAGING_DIR" 2>/dev/null | cut -f1 || true)"
  STAGED_MB="${STAGED_MB:-?}"
  log "Dry run -- nothing will be uploaded."
  printf '\n  Staged %s MB:\n\n' "$STAGED_MB"
  # head -40 closes the pipe early; under pipefail that is SIGPIPE (141) and
  # would abort the report. Absorb it, as elsewhere in this file.
  find "$STAGING_DIR" -maxdepth 3 -mindepth 1 -printf '    %y %P\n' 2>/dev/null | head -40 || true
  printf '\n  Repository: %s\n\n' "${RESTIC_REPOSITORY}"
  exit 0
}

# ---------------------------------------------------------------------------
# STEP 7. Upload -- upload_backup()
#
# Only the staging directory is passed to restic. Live application data is
# never uploaded directly, guaranteeing every snapshot is consistent.
#
# An INCOMPLETE run still uploads -- partial data is worth keeping -- but it is
# tagged complete:false so a restore can see at a glance that durable state was
# missing, and it exits with EXIT_INCOMPLETE rather than reporting success.
# ---------------------------------------------------------------------------
upload_backup() {
# In upload phase, stage_backup() did not run, so STAGED_MB and CONSISTENCY come
# from the staged tree and the STATUS file (never from a data tree).
if [[ "$RUN_PHASE" == "upload" ]]; then
  : "${STAGED_MB:=$(du -sm "$STAGING_DIR" 2>/dev/null | cut -f1)}"
  STAGED_MB="${STAGED_MB:-?}"
  if [[ -n "$STATUS_CONSISTENCY" ]]; then
    CONSISTENCY="$STATUS_CONSISTENCY"
  else
    CONSISTENCY="${CONSISTENCY:-unknown}"
  fi
fi

log "Checking restic repository status..."
# Restic output can include backend URLs and paths. Use only its documented
# exit codes, with a generic fallback for older versions and other failures.
local probe_rc=0 reason guidance
restic snapshots >/dev/null 2>&1 || probe_rc=$?
if (( probe_rc != 0 )); then
  case "$probe_rc" in
    10) reason=repository_missing
        guidance="Verify the configured repository location and confirm the repository exists." ;;
    11) reason=repository_lock_failed
        guidance="Check for another Restic operation holding the repository lock." ;;
    12) reason=repository_password_incorrect
        guidance="Verify the repository password used by this backup." ;;
    *)  reason=repository_access_unknown
        guidance="Check backend connectivity, credentials, permissions, and cache access." ;;
  esac
  die "Restic repository probe failed: reason=${reason} restic_exit=${probe_rc}. ${guidance}"
fi

if (( INCOMPLETE_COUNT > 0 )); then
  COMPLETE_TAG="complete:false"
else
  COMPLETE_TAG="complete:true"
fi

log "Uploading to R2 (${STAGED_MB} MB staged, deduplicated against previous runs)..."
BACKUP_START=$SECONDS

# D6b: decide on RESTIC's exit status, not tee's. `set -o pipefail` makes the
# pipeline non-zero when tee cannot write the log, which would otherwise make a
# SAVED snapshot look like a failed backup (and log event=backup_failed). The
# `if` reads the pipeline's aggregate status (so a restic failure still fails);
# PIPESTATUS is captured into an array IMMEDIATELY (the first simple command
# after a pipeline resets it), then [0] is restic's own status and [1] tee's.
if restic backup "$STAGING_DIR" \
      --host "$BACKUP_HOST" \
      --tag haven \
      --tag "consistency:${CONSISTENCY}" \
      --tag "$COMPLETE_TAG" \
      --exclude-caches \
      --one-file-system 2>&1 | tee -a "$BACKUP_LOG"; then
  _pipe_status=(0 0)
else
  _pipe_status=("${PIPESTATUS[@]}")
fi
_restic_rc="${_pipe_status[0]}"; _tee_rc="${_pipe_status[1]}"
if (( _restic_rc == 0 )); then
  if (( _tee_rc != 0 )); then
    warn "Backup succeeded, but the log ${BACKUP_LOG} could not be written; the run is still successful."
    event "backup_log_write_failed" "severity=low" "detail=tee_exit_${_tee_rc}"
  fi
  BACKUP_SECONDS=$(( SECONDS - BACKUP_START ))
  if (( INCOMPLETE_COUNT > 0 )); then
    event "backup_incomplete" "host=${BACKUP_HOST}" "staged_mb=${STAGED_MB}" \
          "databases=${DB_COUNT}" "consistency=${CONSISTENCY}" \
          "duration_s=${BACKUP_SECONDS}" "reasons=$(printf '%s,' "${INCOMPLETE_REASONS[@]}" | cut -c1-160)"
    warn "Backup uploaded but INCOMPLETE: durable state is missing from this snapshot."
  else
    event "backup_success" "host=${BACKUP_HOST}" "staged_mb=${STAGED_MB}" \
          "databases=${DB_COUNT}" "consistency=${CONSISTENCY}" \
          "duration_s=${BACKUP_SECONDS}"
    ok "Backup complete in ${BACKUP_SECONDS}s."
  fi
else
  die "restic backup failed. See ${BACKUP_LOG}."
fi

# ---------------------------------------------------------------------------
# STEP 8. Retention
# ---------------------------------------------------------------------------
log "Applying retention policy (${KEEP_DAILY}d / ${KEEP_WEEKLY}w / ${KEEP_MONTHLY}m)..."
if restic forget \
      --host "$BACKUP_HOST" \
      --tag haven --tag hybrid-ai \
      --group-by host,tags \
      --keep-daily "$KEEP_DAILY" \
      --keep-weekly "$KEEP_WEEKLY" \
      --keep-monthly "$KEEP_MONTHLY" \
      --prune 2>&1 | tee -a "$BACKUP_LOG"; then
  _pipe_status=(0 0)
else
  _pipe_status=("${PIPESTATUS[@]}")
fi
_restic_rc="${_pipe_status[0]}"; _tee_rc="${_pipe_status[1]}"
if (( _restic_rc == 0 )); then
  if (( _tee_rc != 0 )); then
    warn "Retention succeeded, but the log ${BACKUP_LOG} could not be written."
    event "backup_log_write_failed" "severity=low" "detail=tee_exit_${_tee_rc}"
  fi
  event "retention_applied" "daily=${KEEP_DAILY}" "weekly=${KEEP_WEEKLY}" "monthly=${KEEP_MONTHLY}"
  ok "Retention applied."
else
  warn "Retention step failed. Backup itself is safe."
  event "retention_failed" "severity=medium"
fi

# ---------------------------------------------------------------------------
# STEP 9. Report
# ---------------------------------------------------------------------------
SNAP_COUNT="$(restic snapshots --host "$BACKUP_HOST" --tag haven --tag hybrid-ai --json 2>/dev/null | jq 'length' 2>/dev/null || echo '?')"
event "backup_run_complete" "snapshots_retained=${SNAP_COUNT}"

printf '\n'
ok "Done. ${SNAP_COUNT} snapshot(s) retained for host ${BACKUP_HOST}."
printf '    Restore with : ./backup/restore.sh\n'
printf '    Verify with  : ./backup/backup.sh --check\n\n'
}   # end upload_backup()

# --- Run. One of three shapes:
#   both   (default) stage, then upload. A run that missed durable state still
#          uploads, but reports INCOMPLETE and exits 3.
#   stage  capture only; write STATUS; keep staging; exit 0 (complete) or 3.
#   upload upload the existing staging directory; remove it on success; exit 0
#          (complete) or 3 (incomplete). The ERR trap is cleared before any
#          deliberate non-zero exit so it is not re-labelled a failure.
# A --dry-run uses the both shape: it stages for real, then dry_run_report()
# prints the staged report and exits 0, so upload_backup() is never reached.
case "$RUN_PHASE" in
  stage)
    stage_backup
    trap - ERR
    if (( INCOMPLETE_COUNT > 0 )); then
      ok "Capture finished INCOMPLETE; staging kept at ${STAGING_DIR}."
      exit "$EXIT_INCOMPLETE"
    fi
    ok "Capture complete; staging kept at ${STAGING_DIR}."
    exit 0
    ;;
  upload)
    upload_backup
    trap - ERR
    # Only a SUCCESSFUL upload removes the staged plaintext. A failure keeps it
    # so the upload unit's bounded retry can try again.
    rm -rf "$STAGING_DIR" 2>/dev/null || true
    if [[ "$STATUS_STATE" == "incomplete" ]] || (( INCOMPLETE_COUNT > 0 )); then
      exit "$EXIT_INCOMPLETE"
    fi
    exit 0
    ;;
  *)
    stage_backup
    if [[ "$MODE" == "dryrun" ]]; then
      trap - ERR
      dry_run_report
    fi
    upload_backup
    if (( INCOMPLETE_COUNT > 0 )); then
      trap - ERR
      exit "$EXIT_INCOMPLETE"
    fi
    ;;
esac
