#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/uninstall.sh
# PURPOSE (plain English):
#   The ONE privileged command that tears the haven stack down. It stops
#   and removes the containers, the two Docker networks, the systemd units and
#   the polkit rule, the sandbox-egress firewall rules the stack installed, and
#   the program directory. By DEFAULT it KEEPS the data; pass --remove-data to
#   delete that as well.
#
#   It is RE-RUNNABLE. A second run after a software-only uninstall reports the
#   leftovers and can then remove the data.
#
# KEPT, DELIBERATELY:
#   * every Docker image and the Docker build cache
#   * the haven and haven-backup system accounts
#   * anything outside the allowlist below; the script refuses to guess
#
# REMOVED:
#   * containers ollama, open-webui, haven-status, haven-docker-proxy, haven-proxy,
#     hermes-agent and haven-openhands; on a re-run, the OpenHands
#     sandboxes named oh-agent-server*
#   * Docker networks haven and haven-coder
#   * the haven-* systemd units in /etc/systemd/system (the admin agent is
#     stopped first), and the login user's
#     haven backup and check user units
#   * the polkit rule 50-haven-deploy.rules
#   * ONLY the DOCKER-USER rules tagged haven-sandbox-egress
#   * the selected /opt/haven or legacy /opt/hybrid-ai code root
#   * with --remove-data: the data, work, log, restic-cache and backup
#     credential directories, and /etc/haven
#
# BEFORE YOU START:
#   Disable the GitHub deploy.yml workflow. It runs on every push to main and
#   would re-install the stack on the next push.
#
# USAGE:
#   sudo scripts/uninstall.sh [--dry-run] [--keep-data | --remove-data] [--yes] \
#                             [--login-user <name>]
#
#     --dry-run      print the FULL plan and change nothing
#     --keep-data    keep the data directories (the default)
#     --remove-data  also remove the data directories
#     --yes          skip the interactive confirmation; the KEEP default stays
#     --login-user   the login account whose user units are disabled.
#                    Defaults to SUDO_USER.
#     -h | --help    print this header and exit 0
#
# TEST-ONLY:
#   HAVEN_UNINSTALL_ROOT  a filesystem prefix for the offline test. UNSET
#                             means "/" (the real filesystem), the default.
#                             scripts/test-uninstall.sh sets it to a scratch
#                             tree, so the whole script runs with no root, no
#                             Docker and no systemd.
#
# SECURITY:
#   No value from .env, stack.env or the credential store is ever read or
#   printed. Only names and paths reach the output. This script never calls
#   sudo, and it never flushes or deletes an iptables chain.
#
# EXIT CODES:
#   0  success, including a no-change re-run and a dry run
#   1  usage error
#   2  not run as root
# ---------------------------------------------------------------------------
set -Eeuo pipefail

# --- Output helpers --------------------------------------------------------
if [[ -t 1 ]]; then
  C_RST=$'\033[0m'; C_INF=$'\033[36m'; C_OK=$'\033[32m'
  C_WRN=$'\033[33m'; C_ERR=$'\033[31m'
else
  C_RST=""; C_INF=""; C_OK=""; C_WRN=""; C_ERR=""
fi
log()  { printf '%s[ * ]%s %s\n' "$C_INF" "$C_RST" "$*"; }
ok()   { printf '%s[ OK ]%s %s\n' "$C_OK"  "$C_RST" "$*"; }
warn() { printf '%s[ ! ]%s %s\n' "$C_WRN" "$C_RST" "$*" >&2; }
die()  { local code="$1"; shift; printf '%s[ X ]%s %s\n' "$C_ERR" "$C_RST" "$*" >&2; exit "$code"; }
hr()   { printf '%s%s%s\n' "$C_RST" "------------------------------------------------------------" "$C_RST"; }

usage() { awk 'NR==1{next} /^set -Eeuo pipefail/{exit} {sub(/^# ?/,""); print}' "${BASH_SOURCE[0]}"; }

# A glob that matches nothing expands to nothing rather than to itself, so the
# haven-* unit sweep below cannot try to remove a literal "haven-*".
shopt -s nullglob

# --- Test-only filesystem prefix -------------------------------------------
# UNSET (the default) means "/", the real filesystem. scripts/test-uninstall.sh
# sets HAVEN_UNINSTALL_ROOT to a scratch directory so the whole script can
# be exercised with no root, no Docker and no systemd.
# Transitional installed-process alias; unequal values refuse before action.
if [[ -v HAVEN_UNINSTALL_ROOT && -v HYBRID_AI_UNINSTALL_ROOT &&
      "$HAVEN_UNINSTALL_ROOT" != "$HYBRID_AI_UNINSTALL_ROOT" ]]; then
  printf 'haven-env: conflicting aliases for HAVEN_UNINSTALL_ROOT\n' >&2
  exit 2
fi
HAVEN_UNINSTALL_ROOT="${HAVEN_UNINSTALL_ROOT-${HYBRID_AI_UNINSTALL_ROOT-}}"
ROOT_PREFIX="${HAVEN_UNINSTALL_ROOT:-/}"
[[ "$ROOT_PREFIX" == /* ]] || { printf 'uninstall: HAVEN_UNINSTALL_ROOT must be an absolute path.\n' >&2; exit 1; }
ROOT_PREFIX="${ROOT_PREFIX%/}"
# Prefix a host path. With ROOT_PREFIX empty (the default "/") this is the
# identity. A path that already sits under the prefix is returned unchanged, so
# the prefix is never applied twice.
host_path() {
  local p="$1"
  if [[ -n "$ROOT_PREFIX" && ( "$p" == "$ROOT_PREFIX" || "$p" == "$ROOT_PREFIX"/* ) ]]; then
    printf '%s' "$p"
    return 0
  fi
  printf '%s' "${ROOT_PREFIX}$p"
}

# --- Argument parsing ------------------------------------------------------
# Parsed BEFORE the root check, so --help works for anyone and --dry-run is
# understood before anything is inspected.
DRY_RUN=0
DATA_CHOICE=""
ASSUME_YES=0
LOGIN_USER=""

while (( $# > 0 )); do
  case "$1" in
    --dry-run)      DRY_RUN=1; shift ;;
    --keep-data)    DATA_CHOICE="keep"; shift ;;
    --remove-data)  DATA_CHOICE="remove"; shift ;;
    --yes|-y)       ASSUME_YES=1; shift ;;
    --login-user)
      [[ -n "${2:-}" ]] || die 1 "--login-user needs a value (see --help)"
      LOGIN_USER="$2"; shift 2 ;;
    -h|--help)      usage; exit 0 ;;
    *) die 1 "unknown argument: $1 (see --help)" ;;
  esac
done

# --- Privilege -------------------------------------------------------------
# Root only. There is deliberately no bypass flag: the harness runs with a
# stubbed `id` instead. This script never calls sudo.
[[ "$(id -u)" == "0" ]] || die 2 "must run as root: sudo scripts/uninstall.sh"

LOGIN_USER="${LOGIN_USER:-${SUDO_USER:-}}"

# --- Fixed host paths (FHS defaults) ---------------------------------------
APP_DIR="$(host_path /opt/haven)"
ETC_DIR="$(host_path /etc/haven)"
LAYOUT_ENV="${ETC_DIR}/haven.env"
STACK_ENV="${ETC_DIR}/stack.env"
SYSTEMD_DIR="$(host_path /etc/systemd/system)"
POLKIT_DIRS=( "$(host_path /etc/polkit-1/rules.d)" "$(host_path /usr/share/polkit-1/rules.d)" )
POLKIT_RULE="50-haven-deploy.rules"
DATA_DIR="$(host_path /var/lib/haven)"
LOG_DIR="$(host_path /var/log/haven)"
WORK_DIR="${DATA_DIR}/work"
RESTIC_CACHE="$(host_path /var/cache/haven-backup)"
CRED_DIR="$(host_path /etc/credstore/haven-backup)"
# The agent workspace and the repo reference tree are SIBLINGS of the data dir,
# never children of it. The deploy and backup account homes are fixed layout
# paths with no env setting. The backup log directory is the directory of
# BACKUP_LOG, whose system-mode default is /var/log/haven-backup/backup.log.
AGENT_WS="$(host_path /var/lib/haven-agent)"
AGENT_REPOS="$(host_path /var/lib/haven-repos)"
DEPLOY_HOME="$(host_path /var/lib/haven-deploy)"
BACKUP_HOME="$(host_path /var/lib/haven-backup)"
BACKUP_LOG_DIR="$(host_path /var/log/haven-backup)"

# --- Layout-file reader (PARSE, never source) ------------------------------
# Read ONE key from a layout file, line by line. The value is DATA, never code,
# and it is never printed. Last match wins, matching scripts/lib/haven-env.sh.
parse_env_value() {
  local file="$1" key="$2" line candidate="" old_candidate="" raw
  local seen=0 old_seen=0 legacy=""
  [[ -f "$file" ]] || return 0
  [[ -r "$file" ]] || {
    printf "uninstall: unreadable layout; refusing defaults\n" >&2
    return 1
  }
  [[ "$key" != HAVEN_* ]] || legacy="HYBRID_AI_${key#HAVEN_}"
  while IFS= read -r line || [[ -n "$line" ]]; do
    [[ "$line" =~ ^[[:space:]]*([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]] || continue
    raw="${BASH_REMATCH[2]}"
    raw="${raw%\"}"; raw="${raw#\"}"
    raw="${raw%\'}"; raw="${raw#\'}"
    if [[ "${BASH_REMATCH[1]}" == "$key" ]]; then
      candidate="$raw"; seen=1
    elif [[ -n "$legacy" && "${BASH_REMATCH[1]}" == "$legacy" ]]; then
      old_candidate="$raw"; old_seen=1
    fi
  done < "$file"
  if (( seen && old_seen )) && [[ "$candidate" != "$old_candidate" ]]; then
    printf 'haven-env: conflicting aliases for %s; refusing configuration\n' "$key" >&2
    return 2
  fi
  if (( seen )); then printf '%s' "$candidate"; else printf '%s' "$old_candidate"; fi
}


# Apply one layout setting over a default. A relative value is refused with a
# message naming the SETTING; the value itself is never printed.
apply_layout_setting() { # varname setting
  local var="$1" name="$2" v
  v="$(parse_env_value "$LAYOUT_ENV" "$name")" || exit 2
  [[ -n "$v" ]] || return 0
  case "$v" in
    /*) printf -v "$var" '%s' "$v" ;;
    *)  warn "${name} is not an absolute path; ignoring it." ;;
  esac
  return 0
}

# Resolve every path. When a clone is present its own env library is the single
# source of truth; without a clone, fall back to the FHS defaults and the
# readable layout file.
resolve_paths() {
  # Resolve the selected root before loading its helper. A retained legacy
  # checkout must not become active merely because it still exists for rollback.
  apply_layout_setting APP_DIR HAVEN_APP_DIR
  APP_DIR="$(host_path "$APP_DIR")"
  if [[ ! -e "$LAYOUT_ENV" && ! -e "$APP_DIR" ]]; then
    APP_DIR="$(host_path /opt/hybrid-ai)"
  fi
  local clone_lib="${APP_DIR}/scripts/lib/haven-env.sh"
  if [[ -r "$clone_lib" ]]; then
    # Point the library's fallback probe at this run's layout file. With
    # ROOT_PREFIX "/" this equals the built-in default, so it is a no-op there.
    export HAVEN_ENV_FILE_FALLBACK="$LAYOUT_ENV"
    # The path is dynamic (it comes from the resolved app dir), so tell the
    # linter to skip following it rather than name a literal relative path.
    # shellcheck source=/dev/null
    source "$clone_lib"
    APP_DIR="$(host_path "$HAVEN_APP_DIR")"
    DATA_DIR="$(host_path "$HAVEN_DATA_DIR")"
    LOG_DIR="$(host_path "$HAVEN_LOG_DIR")"
    WORK_DIR="$(host_path "$HAVEN_WORK_DIR")"
    LAYOUT_ENV="$(host_path "$HAVEN_ENV_FILE")"
    ETC_DIR="$(dirname "$LAYOUT_ENV")"
    STACK_ENV="$(host_path "$HAVEN_STACK_ENV_FILE")"
    if [[ -n "${RESTIC_CACHE_DIR:-}" ]]; then
      RESTIC_CACHE="$(host_path "$RESTIC_CACHE_DIR")"
    fi
    if [[ -n "${HAVEN_BACKUP_CRED_DIR:-}" ]]; then
      CRED_DIR="$(host_path "$HAVEN_BACKUP_CRED_DIR")"
    fi
    # Sibling trees and the backup log directory, all resolved by the library.
    # Each keeps the built-in default when the library did not set it.
    if [[ -n "${OPENHANDS_WORKSPACE:-}" ]]; then
      AGENT_WS="$(host_path "$OPENHANDS_WORKSPACE")"
    fi
    if [[ -n "${AGENT_REPOS_DIR:-}" ]]; then
      AGENT_REPOS="$(host_path "$AGENT_REPOS_DIR")"
    fi
    if [[ -n "${BACKUP_LOG:-}" ]]; then
      BACKUP_LOG_DIR="$(host_path "$(dirname "$BACKUP_LOG")")"
    fi
    return 0
  fi

  warn "no clone at ${APP_DIR}; using the built-in FHS defaults and parsing ${LAYOUT_ENV}"
  apply_layout_setting APP_DIR      HAVEN_APP_DIR
  apply_layout_setting DATA_DIR     HAVEN_DATA_DIR
  apply_layout_setting LOG_DIR      HAVEN_LOG_DIR
  apply_layout_setting WORK_DIR     HAVEN_WORK_DIR
  apply_layout_setting RESTIC_CACHE RESTIC_CACHE_DIR
  apply_layout_setting CRED_DIR     HAVEN_BACKUP_CRED_DIR
  apply_layout_setting STACK_ENV    HAVEN_STACK_ENV_FILE
  apply_layout_setting AGENT_WS     OPENHANDS_WORKSPACE
  apply_layout_setting AGENT_REPOS  AGENT_REPOS_DIR
  # BACKUP_LOG is a FILE setting: the directory it lives in is what gets removed.
  local backup_log
  backup_log="$(parse_env_value "$LAYOUT_ENV" BACKUP_LOG)"
  if [[ -n "$backup_log" ]]; then
    case "$backup_log" in
      /*) BACKUP_LOG_DIR="$(dirname "$backup_log")" ;;
      *)  warn "BACKUP_LOG is not an absolute path; ignoring it." ;;
    esac
  fi
  APP_DIR="$(host_path "$APP_DIR")"
  DATA_DIR="$(host_path "$DATA_DIR")"
  LOG_DIR="$(host_path "$LOG_DIR")"
  WORK_DIR="$(host_path "$WORK_DIR")"
  RESTIC_CACHE="$(host_path "$RESTIC_CACHE")"
  CRED_DIR="$(host_path "$CRED_DIR")"
  STACK_ENV="$(host_path "$STACK_ENV")"
  AGENT_WS="$(host_path "$AGENT_WS")"
  AGENT_REPOS="$(host_path "$AGENT_REPOS")"
  BACKUP_LOG_DIR="$(host_path "$BACKUP_LOG_DIR")"
  return 0
}

resolve_paths

# --- What we are allowed to remove -----------------------------------------
# An exact prefix list. Anything a layout file names outside it is refused and
# left untouched. The two trailing glob prefixes mirror the documented
# /var/lib/haven* and /var/log/haven* allowlist entries.
ALLOW_EXACT=(
  "$(host_path /opt/haven)"
  "$(host_path /opt/hybrid-ai)"
  "$(host_path /var/cache/haven-backup)"
  "$(host_path /etc/haven)"
  "$(host_path /etc/credstore/haven-backup)"
)
ALLOW_GLOB=(
  "$(host_path /var/lib/haven)"
  "$(host_path /var/log/haven)"
)

allowlisted_path() { # path
  local p="$1" pre
  for pre in "${ALLOW_EXACT[@]}"; do
    if [[ "$p" == "$pre" || "$p" == "$pre"/* ]]; then return 0; fi
  done
  for pre in "${ALLOW_GLOB[@]}"; do
    if [[ "$p" == "$pre"* ]]; then return 0; fi
  done
  return 1
}

# --- The explicit inventories ----------------------------------------------
COMPOSE_FILES=(
  "${APP_DIR}/docker-compose.yml"
)
CONTAINER_NAMES=( ollama open-webui haven-status haven-docker-proxy haven-proxy hermes-agent haven-openhands )
SANDBOX_FILTER="oh-agent-server"
NETWORKS=( haven haven-coder )
# The admin agent goes first so no persona change starts during the teardown.
SYSTEM_UNITS=(
  haven-admin-agent.service
  haven-docker-proxy.service
  haven-firewall.service
  haven-persona-start.service
  haven-persona-keys.service
  haven-prune.service
  haven-prune.timer
  haven-secrets.service
  haven-secrets.timer
  haven-r2-rotation.service
  haven-r2-rotation.timer
  haven-matrix-cleanup.service
  haven-matrix-cleanup.timer
  haven-deploy@.service
  haven-backup-capture.service
  haven-backup-capture.timer
  haven-backup-check.service
  haven-backup-check.timer
  haven-backup-upload.service
  haven-backup-cleanup.service
  haven-backup-forget.service
  haven-backup-restore-test.service
  haven-backup-restore-test.timer
)
USER_UNITS=(
  haven-backup.service
  haven-backup.timer
  haven-check.service
  haven-check.timer
  haven-tls-check.service
  haven-tls-check.timer
)
FIREWALL_CHAIN="DOCKER-USER"
FIREWALL_TAG="haven-sandbox-egress"
IPT_LOCK_WAIT="5"
IPT=( iptables -w "$IPT_LOCK_WAIT" )

# The data directories, each with the setting that named it, so a refusal can
# name the setting. The last five are the bootstrapped siblings, the two fixed
# account homes and the backup log directory. Every entry is allowlist-checked.
DATA_SETTINGS=( HAVEN_DATA_DIR HAVEN_WORK_DIR HAVEN_LOG_DIR \
                RESTIC_CACHE_DIR HAVEN_BACKUP_CRED_DIR HAVEN_ENV_FILE \
                OPENHANDS_WORKSPACE AGENT_REPOS_DIR \
                "fixed-layout DEPLOY_HOME" "fixed-layout BACKUP_HOME" \
                "BACKUP_LOG directory" )
DATA_PATHS=( "$DATA_DIR" "$WORK_DIR" "$LOG_DIR" "$RESTIC_CACHE" "$CRED_DIR" "$ETC_DIR" \
             "$AGENT_WS" "$AGENT_REPOS" \
             "$DEPLOY_HOME" "$BACKUP_HOME" \
             "$BACKUP_LOG_DIR" )
DATA_ALLOWED=()
REMOVE_DATA=0

# True when $1 is a non-empty path not already present in DATA_PATHS before $2.
# Guards the removal loop against an empty entry and against a duplicate, so no
# path is ever rm'd twice and no empty string is ever rm'd.
unique_data_path() { # path index
  local p="$1" upto="$2" j
  [[ -n "$p" ]] || return 1
  for (( j = 0; j < upto; j++ )); do
    if [[ "${DATA_PATHS[j]}" == "$p" ]]; then return 1; fi
  done
  return 0
}

build_removal_plan() {
  local i
  DATA_ALLOWED=()
  for (( i = 0; i < ${#DATA_PATHS[@]}; i++ )); do
    if ! unique_data_path "${DATA_PATHS[i]}" "$i"; then
      # Empty or already handled: skip silently, never rm it.
      DATA_ALLOWED+=(2)
      continue
    fi
    if allowlisted_path "${DATA_PATHS[i]}"; then
      DATA_ALLOWED+=(1)
    else
      DATA_ALLOWED+=(0)
    fi
  done
  return 0
}

build_removal_plan

# --- Small capability probes -----------------------------------------------
have_docker()    { command -v docker    >/dev/null 2>&1; }
have_systemctl() { command -v systemctl >/dev/null 2>&1; }
account_uid()    { getent passwd "$1" 2>/dev/null | cut -d: -f3; }

# In --dry-run, print the action instead of running it.
act() {
  if (( DRY_RUN )); then
    printf '      [plan] %s\n' "$*"
    return 0
  fi
  "$@"
}

# --- Detection -------------------------------------------------------------
# Reported BEFORE any action. Three states: an existing install, remnants only,
# or nothing at all.
STATE=""
REMNANTS=()

install_present() {
  local f
  for f in "${COMPOSE_FILES[@]}"; do
    if [[ ! -f "$f" ]]; then return 1; fi
  done
  return 0
}

find_remnants() {
  local p d
  REMNANTS=()
  for p in "${DATA_PATHS[@]}"; do
    if [[ -e "$p" ]]; then REMNANTS+=("$p"); fi
  done
  for d in "${POLKIT_DIRS[@]}"; do
    if [[ -e "${d}/${POLKIT_RULE}" ]]; then REMNANTS+=("${d}/${POLKIT_RULE}"); fi
  done
  for p in "${SYSTEMD_DIR}"/haven-*; do
    REMNANTS+=("$p")
  done
  return 0
}

detect_state() {
  if install_present; then
    STATE="existing"
  else
    find_remnants
    if (( ${#REMNANTS[@]} > 0 )); then
      STATE="remnants"
    else
      STATE="none"
    fi
  fi
  return 0
}

report_detection() {
  hr; log "Detecting the haven stack"; hr
  case "$STATE" in
    existing)
      ok "existing install: ${APP_DIR} (all three compose files are present)"
      ;;
    remnants)
      warn "remnants only: no install at ${APP_DIR}, but these remain:"
      local p
      for p in "${REMNANTS[@]}"; do printf '      %s\n' "$p"; done
      ;;
    none)
      ok "nothing found: no install at ${APP_DIR} and no remnants under the data directories, /etc or systemd. Nothing to do."
      ;;
  esac
  return 0
}

report_data_paths() {
  local i
  hr; log "Data directories (KEPT by default)"; hr
  for (( i = 0; i < ${#DATA_PATHS[@]}; i++ )); do
    case "${DATA_ALLOWED[i]}" in
      1) printf '      %s\n' "${DATA_PATHS[i]}" ;;
      2) : ;;  # empty or already handled; nothing to show or remove
      *) warn "refusing to remove ${DATA_PATHS[i]} (setting ${DATA_SETTINGS[i]}): outside the allowlist. It is left untouched." ;;
    esac
  done
  return 0
}

# --- The KEEP-vs-remove decision -------------------------------------------
decide_data() {
  local p ans
  if (( DRY_RUN )); then
    if [[ "$DATA_CHOICE" == "remove" ]]; then
      printf '      [plan] remove the data directories listed above\n'
    else
      printf '      [plan] keep the data directories listed above (default)\n'
    fi
    return 0
  fi
  if [[ "$DATA_CHOICE" == "remove" ]]; then REMOVE_DATA=1; ok "data: will be removed (--remove-data)"; return 0; fi
  if [[ "$DATA_CHOICE" == "keep" ]];   then REMOVE_DATA=0; ok "data: will be kept (--keep-data)";     return 0; fi
  if (( ASSUME_YES )); then REMOVE_DATA=0; ok "data: will be kept (--yes; the default is KEEP)"; return 0; fi
  if [[ ! -t 0 ]]; then REMOVE_DATA=0; ok "data: will be kept (not a terminal; the default is KEEP)"; return 0; fi

  printf 'Remove these data directories too? [y/N] '
  ans=""
  read -r ans || ans=""
  case "$ans" in
    y|Y|yes|YES) REMOVE_DATA=1; ok "data: will be removed" ;;
    *)           REMOVE_DATA=0; ok "data: will be kept" ;;
  esac
  return 0
}

# --- Step: stop the admin agent, the scheduled jobs and the firewall unit --
# This runs FIRST, before the containers go, so no timer fires mid-teardown.
step_stop_units() {
  local u uid_num
  hr; log "Stopping the scheduled jobs and the boot firewall unit"; hr
  if ! have_systemctl; then
    warn "systemctl is unavailable; skipping the system unit inventory."
  else
    for u in "${SYSTEM_UNITS[@]}"; do
      case "$u" in
        *@.*) act systemctl disable "$u"      || warn "could not disable ${u} (it may not be installed)" ;;
        *)    act systemctl disable --now "$u" || warn "could not disable ${u} (it may not be installed)" ;;
      esac
    done
  fi

  if [[ -z "$LOGIN_USER" ]]; then
    warn "no --login-user and SUDO_USER is unset; skipping the user units."
    return 0
  fi
  uid_num="$(account_uid "$LOGIN_USER")"
  if [[ -z "$uid_num" ]]; then
    warn "could not resolve the uid for ${LOGIN_USER}; skipping the user units."
    return 0
  fi
  for u in "${USER_UNITS[@]}"; do
    act runuser -u "$LOGIN_USER" -- env "XDG_RUNTIME_DIR=/run/user/${uid_num}" \
      systemctl --user disable --now "$u" \
      || warn "could not disable the ${LOGIN_USER} user unit ${u} (it may not be installed)"
  done
  return 0
}

# --- Step: containers ------------------------------------------------------
step_containers() {
  hr; log "Removing the containers"; hr
  if [[ "$STATE" == "existing" ]]; then
    # The SAME compose shape install.sh uses: one env file, the project
    # directory and the same file.
    local -a compose=( docker compose -p haven --env-file "$STACK_ENV" --project-directory "$APP_DIR" \
      -f "$APP_DIR/docker-compose.yml" )
    if (( DRY_RUN )); then
      printf '      [plan] %s down --remove-orphans\n' "${compose[*]}"
      return 0
    fi
    if ! have_docker; then warn "docker is unavailable; skipping container removal."; return 0; fi
    "${compose[@]}" down --remove-orphans || warn "docker compose down reported a problem; continuing."
    return 0
  fi

  # Remnants: remove the known containers by NAME, then the sandboxes. No
  # compose call, and no filter that could match anything else.
  if (( DRY_RUN )); then
    printf '      [plan] docker rm -f %s\n' "${CONTAINER_NAMES[*]}"
    printf '      [plan] docker ps -aq --filter name=%s | xargs -r docker rm -f\n' "$SANDBOX_FILTER"
    return 0
  fi
  if ! have_docker; then warn "docker is unavailable; skipping container removal."; return 0; fi
  docker rm -f "${CONTAINER_NAMES[@]}" || warn "some containers were already gone; continuing."
  docker ps -aq --filter "name=$SANDBOX_FILTER" | xargs -r docker rm -f \
    || warn "the sandbox sweep reported a problem; continuing."
  return 0
}

# --- Step: networks --------------------------------------------------------
step_networks() {
  local n
  hr; log "Removing the Docker networks"; hr
  if ! have_docker; then warn "docker is unavailable; skipping network removal."; return 0; fi
  for n in "${NETWORKS[@]}"; do
    if (( DRY_RUN )); then
      printf '      [plan] docker network rm %s\n' "$n"
      continue
    fi
    docker network rm "$n" >/dev/null 2>&1 \
      || warn "could not remove network ${n} (already gone, or still in use)."
  done
  return 0
}

# --- Step: unit files and the polkit rule ----------------------------------
step_remove_unit_files() {
  local f base d
  hr; log "Removing the systemd unit files and the polkit rule"; hr
  if [[ -d "$SYSTEMD_DIR" ]]; then
    for f in "${SYSTEMD_DIR}"/haven-*; do
      base="$(basename "$f")"
      if [[ "$base" != haven-* ]]; then continue; fi
      if [[ "$(dirname "$f")" != "$SYSTEMD_DIR" ]]; then continue; fi
      if (( DRY_RUN )); then
        printf '      [plan] rm -rf %s\n' "$f"
        continue
      fi
      rm -rf -- "$f" || warn "could not remove ${f}"
    done
  fi
  for d in "${POLKIT_DIRS[@]}"; do
    f="${d}/${POLKIT_RULE}"
    if [[ ! -e "$f" ]]; then continue; fi
    if (( DRY_RUN )); then
      printf '      [plan] rm -f %s\n' "$f"
      continue
    fi
    rm -f -- "$f" || warn "could not remove ${f}"
  done
  return 0
}

step_reload_systemd() {
  if ! have_systemctl; then
    warn "systemctl is unavailable; skipping daemon-reload and the polkit reload."
    return 0
  fi
  act systemctl daemon-reload || warn "systemctl daemon-reload failed; units may linger in memory."
  if (( DRY_RUN )); then
    printf '      [plan] systemctl reload polkit\n'
    return 0
  fi
  systemctl reload polkit >/dev/null 2>&1 || systemctl restart polkit >/dev/null 2>&1 \
    || warn "could not reload polkit; reload it by hand: systemctl reload polkit"
  return 0
}

# --- Step: firewall --------------------------------------------------------
# Delete ONLY the DOCKER-USER rules whose comment is exactly the tag this stack
# installs. Never flush the chain, never delete the chain, never touch an
# untagged rule.
step_firewall() {
  local listing line body i tagged
  local -a toks rule
  hr; log "Removing the sandbox-egress firewall rules (tagged ${FIREWALL_TAG} only)"; hr
  if ! command -v iptables >/dev/null 2>&1; then
    warn "iptables is not installed; skipping the sandbox-egress rules. The exit code is unchanged."
    return 0
  fi
  if ! listing="$("${IPT[@]}" -S "$FIREWALL_CHAIN" 2>/dev/null)"; then
    warn "the ${FIREWALL_CHAIN} chain does not exist; skipping the sandbox-egress rules. The exit code is unchanged."
    return 0
  fi

  while IFS= read -r line; do
    [[ "$line" == "-A ${FIREWALL_CHAIN} "* ]] || continue
    body="${line#"-A ${FIREWALL_CHAIN} "}"
    read -r -a toks <<< "$body"
    tagged=0
    for (( i = 0; i < ${#toks[@]}; i++ )); do
      if [[ "${toks[i]}" == "--comment" && "${toks[i+1]:-}" == "$FIREWALL_TAG" ]]; then
        tagged=1
        break
      fi
    done
    if (( tagged == 0 )); then continue; fi
    if (( DRY_RUN )); then
      printf '      [plan] iptables -w %s -D %s %s\n' "$IPT_LOCK_WAIT" "$FIREWALL_CHAIN" "$body"
      continue
    fi
    read -r -a rule <<< "$body"
    "${IPT[@]}" -D "$FIREWALL_CHAIN" "${rule[@]}" \
      || warn "iptables refused to delete one tagged rule; continuing."
  done <<< "$listing"
  return 0
}

# --- Step: the program directory -------------------------------------------
step_remove_app_dir() {
  hr; log "Removing the program directory"; hr
  if ! allowlisted_path "$APP_DIR"; then
    warn "refusing to remove ${APP_DIR} (setting HAVEN_APP_DIR): outside the allowlist. It is left untouched."
    return 0
  fi
  if [[ ! -e "$APP_DIR" ]]; then
    ok "already gone: ${APP_DIR}"
    return 0
  fi
  if [[ -L "$APP_DIR" ]]; then
    warn "refusing a symlinked program directory"
    return 0
  fi
  if (( ! REMOVE_DATA )); then
    local durable
    for durable in "$DATA_DIR" "$STACK_ENV" "$WORK_DIR" "$LOG_DIR" "$RESTIC_CACHE" \
                   "$CRED_DIR" "$AGENT_WS" "$AGENT_REPOS"; do
      if [[ "$durable" == "$APP_DIR" || "$durable" == "$APP_DIR"/* ]]; then
        warn "keeping the program directory because it contains preserved data or secrets"
        return 0
      fi
    done
  fi
  # Leave the current directory before removing anything, so the script can
  # never delete its own working directory mid-run.
  cd / || true
  if (( DRY_RUN )); then
    printf '      [plan] rm -rf %s\n' "$APP_DIR"
    return 0
  fi
  rm -rf -- "$APP_DIR" || warn "could not remove ${APP_DIR}"
  return 0
}

# --- Step: the data directories --------------------------------------------
step_remove_data() {
  local i p
  hr; log "Data directories"; hr
  for (( i = 0; i < ${#DATA_PATHS[@]}; i++ )); do
    p="${DATA_PATHS[i]}"
    case "${DATA_ALLOWED[i]}" in
      2) continue ;;  # empty or already handled: never rm, never double-rm
      1) ;;
      *)
        warn "refusing to remove ${p} (setting ${DATA_SETTINGS[i]}): outside the allowlist. It is left untouched."
        continue ;;
    esac
    if (( ! REMOVE_DATA )); then
      ok "kept: ${p}"
      continue
    fi
    if [[ ! -e "$p" ]]; then
      ok "already gone: ${p}"
      continue
    fi
    if (( DRY_RUN )); then
      printf '      [plan] rm -rf %s\n' "$p"
      continue
    fi
    rm -rf -- "$p" || warn "could not remove ${p}"
  done
  return 0
}

# --- Main ------------------------------------------------------------------
detect_state
report_detection

if [[ "$STATE" == "none" ]]; then
  exit 0
fi

report_data_paths
decide_data

step_stop_units
step_containers
step_networks
step_remove_unit_files
step_reload_systemd
step_firewall
step_remove_app_dir
step_remove_data

hr
if (( DRY_RUN )); then
  ok "--dry-run: nothing was changed."
else
  ok "Teardown complete. Images, the Docker build cache and the haven system accounts were kept."
fi
hr
