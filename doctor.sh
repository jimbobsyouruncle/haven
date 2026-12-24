#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: doctor.sh
# PURPOSE (plain English):
#   One command that checks everything and tells you, in plain language, what
#   is wrong and how to fix it. Run this first whenever something misbehaves.
#
#   It is completely read-only. It starts nothing, stops nothing, and changes
#   nothing -- so it is always safe to run, including on a system you think is
#   already broken.
#
# USAGE:
#   ./doctor.sh              run every check
#   ./doctor.sh --quiet      only show problems (good for cron)
#   ./doctor.sh --no-cloud   skip the checks that contact R2 (the backup
#                            repository). The single short RunPod API-key probe
#                            still runs when its preconditions are met.
#
# EXIT CODES (so you can use this in scripts or monitoring):
#   0  everything healthy
#   1  warnings only -- working, but something needs attention
#   2  one or more failures -- something is actually broken
# ---------------------------------------------------------------------------
set -uo pipefail   # deliberately NOT -e: a failing check must not abort the run

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR" || exit 1

# Every host path comes from the ONE shared helper. With no settings, the
# resolved paths are exactly today's.
# shellcheck source=scripts/lib/haven-env.sh
source "${SCRIPT_DIR}/scripts/lib/haven-env.sh"
# shellcheck source=scripts/lib/userns-base.sh
source "${SCRIPT_DIR}/scripts/lib/userns-base.sh"
# Resolving the pod's MagicDNS name to an address happens in ONE place, shared
# with collect-diagnostics.sh and install.sh.
# shellcheck source=scripts/lib/tailscale-resolve.sh
source "${SCRIPT_DIR}/scripts/lib/tailscale-resolve.sh"
# The secret-guard integrity check is shared with install.sh (ADR-0010).
# shellcheck source=scripts/lib/secret-guard-integrity.sh
source "${SCRIPT_DIR}/scripts/lib/secret-guard-integrity.sh"
APP_DIR="$HAVEN_APP_DIR"
ENV_FILE="$HAVEN_STACK_ENV_FILE"

QUIET=0
NO_CLOUD=0
for arg in "$@"; do
  case "$arg" in
    --quiet)    QUIET=1 ;;
    --no-cloud) NO_CLOUD=1 ;;
    -h|--help)  sed -n '2,23p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done

if [[ -t 1 ]]; then
  C_RST=$'\033[0m'; C_OK=$'\033[32m'; C_WRN=$'\033[33m'
  C_ERR=$'\033[31m'; C_DIM=$'\033[2m'; C_HDR=$'\033[1;36m'
else
  C_RST=""; C_OK=""; C_WRN=""; C_ERR=""; C_DIM=""; C_HDR=""
fi

PASS=0; WARN=0; FAIL=0
declare -a REMEDIES=()

section() { (( QUIET )) || printf '\n%s%s%s\n' "$C_HDR" "$1" "$C_RST"; }
info() { (( QUIET )) || printf '  %s-%s %s\n' "$C_DIM" "$C_RST" "$1"; }
pass() { PASS=$(( PASS + 1 )); (( QUIET )) || printf '  %s✓%s %s\n' "$C_OK" "$C_RST" "$1"; }
warn() {
  WARN=$(( WARN + 1 ))
  printf '  %s!%s %s\n' "$C_WRN" "$C_RST" "$1"
  [[ -n "${2:-}" ]] && REMEDIES+=("${C_WRN}!${C_RST} $2")
}
fail() {
  FAIL=$(( FAIL + 1 ))
  printf '  %s✗%s %s\n' "$C_ERR" "$C_RST" "$1"
  [[ -n "${2:-}" ]] && REMEDIES+=("${C_ERR}✗${C_RST} $2")
}

# Read one key from a resolved env file, stripping optional surrounding quotes.
# On a bootstrapped host the LAYOUT file (HAVEN_ENV_FILE, mode 0644) holds
# the path and identity settings while the STACK file
# (HAVEN_STACK_ENV_FILE, mode 0600) holds the secrets, so BOTH are searched
# and the first non-empty value wins. When the two are the same file (no
# bootstrap), the search is identical to reading that one file.
env_get() {
  local file v
  for file in "$HAVEN_ENV_FILE" "$HAVEN_STACK_ENV_FILE"; do
    [[ -n "$file" && -f "$file" ]] || continue
    v="$(grep -E "^$1=" "$file" 2>/dev/null | tail -1 | cut -d= -f2-)"
    v="${v%\"}"; v="${v#\"}"; v="${v%\'}"; v="${v#\'}"
    if [[ -n "$v" ]]; then printf '%s' "$v"; return 0; fi
  done
  printf '%s' ""
}

# Same idea, but for a named file, and it reports the two failure modes
# separately: "absent" when the file or the key line is missing/empty, and
# "unreadable" when the file exists but this user cannot read it. Only presence
# is ever tested; the value is returned to a shell variable and never printed.
env_key_state() {
  local file="$1" key="$2"
  [[ -f "$file" ]] || { printf 'absent'; return; }
  [[ -r "$file" ]] || { printf 'unreadable'; return; }
  local v
  v="$(grep -E "^${key}=" "$file" 2>/dev/null | tail -1 | cut -d= -f2-)"
  v="${v%\"}"; v="${v#\"}"; v="${v%\'}"; v="${v#\'}"
  if [[ -n "$v" ]]; then printf 'set'; else printf 'absent'; fi
  unset v
}

# hermes_data_ownership_counts DIR UID -- prints "<foreign> <guard>".
# <foreign> counts entries under DIR (DIR included) not owned by UID. Earlier
# revisions of install.sh placed each profile's agent-hooks/ directory and
# agent-hooks/secret-guard.py root-owned 0755. The guard now ships in the image
# (#365); install.sh leaves these legacy copies in place (inert under the image
# layer). While they remain (or after a restore of an older backup) exactly those
# paths, owned by uid 0, with mode exactly 0755 and of the expected type
# (directory, regular file), are counted as <guard> instead. A guard entry with any other owner, mode or type
# (a symlink, a setuid bit, a uid-1000 copy) stays <foreign>. Counts only.
hermes_data_ownership_counts() {
  local dir="$1" uid="$2" entry e_uid e_mode e_type e_rel foreign=0 guard=0
  # Profiles whose name starts with a dot are skipped by the installer.
  local dir_re='^profiles/[^/.][^/]*/agent-hooks$'
  local file_re='^profiles/[^/.][^/]*/agent-hooks/secret-guard\.py$'
  while IFS= read -r -d '' entry; do
    # Split by parameter expansion, not read: a name may hold any byte but
    # NUL, including spaces and newlines.
    e_uid="${entry%% *}";  entry="${entry#* }"
    e_mode="${entry%% *}"; entry="${entry#* }"
    e_type="${entry%% *}"; e_rel="${entry#* }"
    if [[ "$e_uid" == 0 && "$e_mode" == 755 ]] &&
       { [[ "$e_type" == d && "$e_rel" =~ $dir_re ]] ||
         [[ "$e_type" == f && "$e_rel" =~ $file_re ]]; }; then
      guard=$(( guard + 1 ))
    else
      foreign=$(( foreign + 1 ))
    fi
  done < <(find "$dir" ! -uid "$uid" -printf '%U %m %y %P\0' 2>/dev/null)
  printf '%s %s\n' "$foreign" "$guard"
}

# doctor_secret_guard_integrity DATA APP [OWNER_UID] -- ONE pass/warn/fail line
# for the pre_tool_call secret guard, plus at most one line each for drift and
# unverified parts (ADR-0010 option B with detection C, #365). The guard ships
# in the Hermes image; this checks the running container's layer against the
# tracked files and the managed entry and consent in every profile. Separate
# from the hermes_data ownership count. Drift is a FAIL; a check that could
# not decide is a WARN, never a PASS. OWNER_UID defaults to 0; only offline
# tests pass another.
doctor_secret_guard_integrity() {
  local data="$1" app="$2" owner="${3:-0}" line status name reason
  local ok=0 layer="" drift=0 unverified=0 drift_list="" unv_list=""
  while IFS= read -r line; do
    status="${line%% *}"; line="${line#* }"
    name="${line%% *}"; reason=""
    [[ "$line" == *" "* ]] && reason="${line#* }"
    if [[ "$name" == "-" ]]; then
      case "$status" in
        ok) layer="ok" ;;
        drift) layer="drift"; drift=$(( drift + 1 )); drift_list+="${drift_list:+; }image layer: ${reason}" ;;
        *) [[ -n "$layer" ]] || layer="unverified"
           unverified=$(( unverified + 1 )); unv_list+="${unv_list:+; }${reason}" ;;
      esac
      continue
    fi
    case "$status" in
      ok) ok=$(( ok + 1 )) ;;
      drift) drift=$(( drift + 1 )); drift_list+="${drift_list:+; }${name}: ${reason}" ;;
      *) unverified=$(( unverified + 1 )); unv_list+="${unv_list:+; }${name}: ${reason}" ;;
    esac
  done < <(secret_guard_integrity "$data" "$app" "$owner")

  if [[ "$unv_list" == "no_transport" ]]; then
    warn "Secret guard not checked: hermes-agent is not running" \
         "Start it with ./install.sh, then re-run ./doctor.sh."
    return 0
  fi
  if (( drift > 0 )); then
    fail "Secret guard DRIFT: ${drift_list}" \
         "The guard may not be in force. Investigate privately before changing anything, then rebuild Hermes from the approved revision with ./install.sh. Never edit the image by hand. See docs/TROUBLESHOOTING.md (secret-guard integrity drift)."
  fi
  if (( unverified > 0 )); then
    warn "Secret guard check incomplete: ${unv_list}" \
         "Re-run ./doctor.sh as root with hermes-agent running. See docs/TROUBLESHOOTING.md (secret-guard integrity drift)."
  fi
  if (( drift == 0 && unverified == 0 )) && [[ "$layer" == "ok" ]]; then
    pass "Secret guard in force from the image layer in ${ok} profile(s): root-owned, tracked hashes, managed fail-closed entry and consent"
  fi
  return 0
}

# --- RunPod control API: validate RUNPOD_API_KEY with ONE read-only query ---
# The pipe and install.sh both authenticate to RunPod with this key, so a key
# that was rotated or revoked surfaces weeks later as "the pod never wakes".
# Asking the control API once turns that into an immediate, precise answer.
#
# This is a QUERY only. doctor.sh is read-only toward RunPod: it never starts,
# stops or resumes a pod.
#
# The key is never printed, never placed in argv and never written inside the
# repository. It reaches curl through a 0600 --config file in a private temp
# directory that is removed on every exit path.
#
# Fail-safe rule: only an unambiguous auth rejection fails the run. A missing
# tool, a timeout, a network failure, a 5xx or a body that is not JSON prints a
# skip note and leaves the counters and the exit code alone -- a probe that
# cannot answer proves nothing.
RP_TMPDIR=""
cleanup_runpod_tmp() { [[ -n "$RP_TMPDIR" ]] && rm -rf "$RP_TMPDIR"; RP_TMPDIR=""; }
runpod_skip() { (( QUIET )) || printf '  %s-%s RunPod API-key check skipped (%s)\n' "$C_DIM" "$C_RST" "$1"; }

runpod_key_check() {
  local key="$1" pod="$2"
  local dir cfg payload body code rc query desired errlow
  dir="$(mktemp -d "${TMPDIR:-/tmp}/haven-doctor-runpod.XXXXXX" 2>/dev/null)"
  if [[ -z "$dir" ]]; then
    runpod_skip "no writable temp directory"
    return 0
  fi
  RP_TMPDIR="$dir"
  trap cleanup_runpod_tmp EXIT
  cfg="$dir/curl.cfg"; payload="$dir/payload.json"; body="$dir/body.json"

  # An env value that carries a control character could inject a config
  # directive, so drop them; the same escaping keeps a quote or a backslash
  # inside the double-quoted header value literal.
  key="${key//[[:cntrl:]]/}"
  key="${key//\\/\\\\}"
  key="${key//\"/\\\"}"

  ( umask 077; : > "$cfg" ) || { runpod_skip "cannot write a private curl config"; return 0; }
  {
    printf 'header = "Authorization: Bearer %s"\n' "$key"
    printf 'header = "Content-Type: application/json"\n'
  } > "$cfg" || { runpod_skip "cannot write a private curl config"; return 0; }

  query="query { pod(input: {podId: \"${pod}\"}) { id desiredStatus } }"
  jq -n --arg q "$query" '{query: $q}' > "$payload" 2>/dev/null \
    || { runpod_skip "cannot build the query payload"; return 0; }

  code="$(curl -sS --config "$cfg" --data-binary "@${payload}" \
            -o "$body" --max-time 15 -w '%{http_code}' \
            https://api.runpod.io/graphql 2>/dev/null)"
  rc=$?

  case "$code" in
    2??)
      if jq -e 'has("data") and (.data.pod != null)' "$body" >/dev/null 2>&1; then
        # A STOPPED pod is a PASS: asleep is the normal, money-saving state.
        desired="$(jq -r '.data.pod.desiredStatus // "UNKNOWN"' "$body" 2>/dev/null)"
        pass "RunPod API key accepted for pod ${pod} (desiredStatus: ${desired:-UNKNOWN})"
      else
        errlow="$(jq -r '.errors[0].message // empty' "$body" 2>/dev/null | tr '[:upper:]' '[:lower:]')"
        if [[ "$errlow" == *auth* || "$errlow" == *forbidden* \
              || "$errlow" == *"invalid api key"* || "$errlow" == *unauthori* ]]; then
          fail "RUNPOD_API_KEY was rejected by the RunPod API" \
               "Rotate the key in the RunPod console (Settings -> API Keys), update RUNPOD_API_KEY in ${ENV_FILE}, then re-run ./doctor.sh."
        else
          runpod_skip "the API answered HTTP ${code} without pod data"
        fi
      fi ;;
    401|403)
      fail "RUNPOD_API_KEY was rejected by the RunPod API" \
           "Rotate the key in the RunPod console (Settings -> API Keys), update RUNPOD_API_KEY in ${ENV_FILE}, then re-run ./doctor.sh." ;;
    *)
      # 000 is curl's "no answer"; anything else is a server or routing problem.
      # Neither says anything about the key.
      if (( rc != 0 )); then
        runpod_skip "the RunPod API was unreachable (curl exit ${rc})"
      else
        runpod_skip "the RunPod API answered HTTP ${code:-000}"
      fi ;;
  esac
  cleanup_runpod_tmp
}

# ---------------------------------------------------------------------------
# Hermes / kanban locations and thresholds.
# Overridable from the environment so the checks can be exercised against
# throwaway fixtures without touching the live deployment. Production defaults
# point at the real bind-mounted paths under the deployment directory.
# ---------------------------------------------------------------------------
HERMES_DATA_DIR="${HERMES_DATA_DIR:-${HAVEN_HERMES_DATA_DIR}}"
DOCTOR_TRIAGE_STALL_MIN="${DOCTOR_TRIAGE_STALL_MIN:-15}"
DEPLOY_ENV="${DEPLOY_ENV:-$HAVEN_ENV_FILE}"

# Every compose command must use the same project, env file and BOTH compose
# files (the base file and the Hermes overlay). Running without the overlay
# makes `--remove-orphans` treat hermes-agent as an orphan -- so remedies always
# print the full form. The legacy OpenHands overlay is retired (ADR-0012).
# BOTH resolved env files are passed: the layout file holds the host paths and
# identity settings, the stack file holds the runtime config and secrets. When
# the two resolve to the same path, passing it twice is accepted.
COMPOSE_CMD="docker compose -p haven --env-file ${HAVEN_ENV_FILE} --env-file ${ENV_FILE} --project-directory ${APP_DIR} -f ${APP_DIR}/docker-compose.yml -f ${APP_DIR}/hermes/docker-compose.hermes.yml"
# The haven-admin console overlay (ADR-0009, #378) is part of the stack only
# when install.sh deploys it: TLS and AUTH_ENABLED on and the haven-admin
# identity in the env file. The same predicate as install.sh.
ADMIN_CONSOLE_ON=0
case "$(env_get TLS_ENABLED)" in
  1|yes|YES|Yes|true|TRUE|True)
    case "$(env_get AUTH_ENABLED)" in
      1|yes|YES|Yes|true|TRUE|True|on|ON|On)
        if [[ -n "$(env_get HAVEN_ADMIN_UID)" && -n "$(env_get HAVEN_ADMIN_GID)" ]]; then
          ADMIN_CONSOLE_ON=1
        fi ;;
    esac ;;
esac
if (( ADMIN_CONSOLE_ON )); then
  COMPOSE_CMD+=" -f ${APP_DIR}/admin/docker-compose.admin.yml"
fi

(( QUIET )) || {
  printf '%s\n' "============================================================"
  printf '  haven health check  ::  %s\n' "$(date '+%Y-%m-%d %H:%M:%S')"
  printf '%s\n' "============================================================"
}

# ---------------------------------------------------------------------------
# 0. Paths
# ---------------------------------------------------------------------------
# Print the resolved host paths so a split layout is obvious at a glance. Only
# PATH settings are printed -- never a credential, a uid, or any other value
# from the env file. A path that was SET (present in the env file or the
# environment) but does not exist is a WARNING, never a failure: the directory
# may simply not have been created yet.
section "Paths"
# The helper records which settings were SET (by the environment or the env
# file) in HAVEN_EXPLICIT_SETTINGS. Only a SET path is warned about when it
# does not exist -- a default is never noise.
PATH_IS_EXPLICIT=" ${HAVEN_EXPLICIT_SETTINGS:-} "
for _name in HAVEN_APP_DIR HAVEN_ENV_FILE HAVEN_STACK_ENV_FILE \
             HAVEN_DATA_DIR \
             HAVEN_LOG_DIR HAVEN_WORK_DIR OPENHANDS_WORKSPACE \
             AGENT_REPOS_DIR OPENHANDS_STATE_DIR BACKUP_CONF_DIR \
             HAVEN_BACKUP_CRED_DIR \
             RESTIC_CACHE_DIR BACKUP_LOG; do
  _p="${!_name}"
  # HAVEN_BACKUP_CRED_DIR is the directory the Backups section actually
  # checks (mode-aware: the root-owned credstore in system mode, BACKUP_CONF_DIR
  # in user mode). BACKUP_CONF_DIR stays printed but is labelled as the
  # user-mode config setting, so the two paths cannot be confused (D11). Paths
  # only -- never a credential value.
  case "$_name" in
    BACKUP_CONF_DIR)        _label="BACKUP_CONF_DIR (user-mode config setting)" ;;
    HAVEN_BACKUP_CRED_DIR) _label="HAVEN_BACKUP_CRED_DIR (checked by the Backups section)" ;;
    *)                      _label="$_name" ;;
  esac
  pass "${_label} = ${_p}"
  if [[ "$_name" != "HAVEN_ENV_FILE" && "$_name" != "HAVEN_STACK_ENV_FILE" && ! -e "$_p" \
        && "$PATH_IS_EXPLICIT" == *" ${_name} "* ]]; then
    warn "${_name} is set but does not exist: ${_p}" \
         "Create it, or unset ${_name} to fall back to the default."
  fi
done
unset _name _p _label PATH_IS_EXPLICIT

# ---------------------------------------------------------------------------
# 1. Host prerequisites
# ---------------------------------------------------------------------------
section "Host"

ARCH="$(uname -m 2>/dev/null)"
if [[ "$ARCH" == "aarch64" || "$ARCH" == "x86_64" ]]; then
  pass "Architecture: ${ARCH}"
else
  fail "Architecture ${ARCH} is not 64-bit." \
       "Reflash with the 64-bit Raspberry Pi OS image. Ollama will not run on 32-bit."
fi

# Some of these have their own installers rather than an apt package, so the
# remedy text is per-tool rather than a generic "apt-get install".
install_hint() {
  case "$1" in
    docker)    printf 'curl -fsSL https://get.docker.com | sudo sh' ;;
    tailscale) printf 'curl -fsSL https://tailscale.com/install.sh | sudo sh' ;;
    getfacl)   printf 'sudo apt-get install -y acl' ;;
    *)         printf 'sudo apt-get install -y %s' "$1" ;;
  esac
}

for bin in docker jq curl; do
  if command -v "$bin" >/dev/null 2>&1; then
    pass "${bin} installed"
  else
    fail "${bin} is missing" "Install ${bin}: $(install_hint "$bin")"
  fi
done

# These are needed for backups, the mesh network and the agent workspace
# ACLs, but the core chat stack still works without them -- so they are
# warnings, not failures.
for bin in sqlite3 rsync restic tailscale getfacl; do
  if command -v "$bin" >/dev/null 2>&1; then
    pass "${bin} installed"
  else
    warn "${bin} is not installed" "Install ${bin}: $(install_hint "$bin")"
  fi
done

if docker info >/dev/null 2>&1; then
  pass "Docker daemon reachable"
else
  fail "Cannot talk to the Docker daemon" \
       "Is it running? Are you in the docker group? 'sudo usermod -aG docker \$USER', then log out and back in."
fi

# --- Disk -------------------------------------------------------------------
# A full disk is behind a surprising share of 'it just stopped working'.
DISK_PCT="$(df --output=pcent / 2>/dev/null | tail -1 | tr -dc '0-9')"
if [[ -n "$DISK_PCT" ]]; then
  if (( DISK_PCT >= 90 )); then
    fail "Disk ${DISK_PCT}% full" \
         "Review disk cleanup in deploy/README.md and remove unused Ollama models."
  elif (( DISK_PCT >= 75 )); then
    warn "Disk ${DISK_PCT}% full" "Review disk cleanup in deploy/README.md and remove unused models."
  else
    pass "Disk ${DISK_PCT}% used"
  fi
fi

# --- Storage type -----------------------------------------------------------
# After model size, this is the biggest performance factor on a Pi: NVMe loads
# models several times faster than an SD card, and SD cards wear out under the
# constant small writes a vector database produces.
ROOT_SRC="$(findmnt -n -o SOURCE / 2>/dev/null || echo '')"
case "$ROOT_SRC" in
  *nvme*)
    pass "Booted from NVMe (recommended)"
    # The drive's own endurance counter, if the nvme tool is available.
    if command -v nvme >/dev/null 2>&1; then
      USED="$(sudo -n nvme smart-log /dev/nvme0 2>/dev/null | awk -F: '/percentage_used/ {gsub(/[^0-9]/,"",$2); print $2}')"
      if [[ -n "$USED" ]]; then
        if [[ "$USED" -ge 80 ]]; then
          warn "NVMe write endurance ${USED}% consumed" "Plan a replacement; ensure backups are current."
        else
          pass "NVMe endurance: ${USED}% consumed"
        fi
      fi
    fi
    ;;
  *mmcblk*)
    # Catching this specific case is worth the extra check: an NVMe drive
    # present but not booted from means you paid for speed you are not
    # getting, and nothing else would ever tell you.
    if lsblk -dno NAME 2>/dev/null | grep '^nvme' >/dev/null; then
      fail "Booted from SD card even though an NVMe drive is installed" \
           "The SSD is idle while everything runs at SD speed. Fix the boot order: sudo raspi-config -> Advanced Options -> Boot Order -> NVMe/USB Boot"
    else
      warn "Booted from SD card" \
           "Model loads are several times slower and SD cards wear out under vector-DB writes. An NVMe SSD via the PCIe HAT is the recommended storage for this build."
    fi
    ;;
  *) [[ -n "$ROOT_SRC" ]] && pass "Root filesystem: ${ROOT_SRC}" ;;
esac

# --- Memory -----------------------------------------------------------------
TOTAL_MB="$(awk '/^MemTotal:/ {print int($2/1024)}' /proc/meminfo 2>/dev/null)"
if [[ -n "$TOTAL_MB" ]]; then
  if (( TOTAL_MB < 3500 )); then
    warn "Only ${TOTAL_MB} MiB RAM" "Stick to 1B local models on this machine."
  else
    pass "RAM: ${TOTAL_MB} MiB"
  fi

  # Capacity is rarely the real limit on a Pi -- memory BANDWIDTH is. A 16 GB
  # board can load an 8B model but will still only manage 1-3 tokens/sec,
  # because every token requires reading every weight. Flag oversized models
  # explicitly, since "it fits in RAM" misleads people into choosing them.
  if command -v docker >/dev/null 2>&1 && docker ps --format '{{.Names}}' 2>/dev/null | grep -x ollama >/dev/null; then
    BIG="$(docker exec ollama ollama list 2>/dev/null | awk 'NR>1 && $3+0 > 5 {print $1" ("$3$4")"}')"
    if [[ -n "$BIG" ]]; then
      warn "Large local model(s) installed: $(echo "$BIG" | tr '\n' ' ')" \
           "On a Pi these run at roughly 1-3 tok/s regardless of RAM (memory bandwidth, not capacity, is the limit). A 3B model is the interactive sweet spot; send hard work to the GPU pod."
    fi
  fi
fi

# --- Thermals ---------------------------------------------------------------
# A throttled Pi looks like a software performance problem but is not one.
if command -v vcgencmd >/dev/null 2>&1; then
  THROTTLED="$(vcgencmd get_throttled 2>/dev/null | cut -d= -f2)"
  if [[ "$THROTTLED" == "0x0" ]]; then
    pass "No thermal throttling"
  elif [[ -n "$THROTTLED" ]]; then
    warn "Throttling detected (${THROTTLED})" \
         "Add active cooling and verify you are using the official power supply."
  fi
fi

# --- Storage health ---------------------------------------------------------
if dmesg 2>/dev/null | grep -iE 'mmcblk.*(i/o error|failed)' >/dev/null; then
  fail "Storage I/O errors found in the kernel log" \
       "Your SD card may be failing. Back up now and replace it, ideally with an SSD."
fi

# ---------------------------------------------------------------------------
# 2. Configuration
# ---------------------------------------------------------------------------
section "Configuration"

if [[ -f "$ENV_FILE" ]]; then
  pass "env file present ($ENV_FILE)"
  PERMS="$(stat -c '%a' "$ENV_FILE" 2>/dev/null)"
  if [[ "$PERMS" == "600" ]]; then
    pass "env file permissions correct (600)"
  else
    fail "env file permissions are ${PERMS}, expected 600" "Fix: chmod 600 ${ENV_FILE}"
  fi

  for key in WEBUI_SECRET_KEY RUNPOD_API_KEY RUNPOD_POD_ID RUNPOD_HOST PEER_HOSTNAME; do
    if [[ -n "$(env_get "$key")" ]]; then
      pass "${key} is set"
    else
      warn "${key} is empty" "Re-run ./install.sh to populate it."
    fi
  done

  # The Hermes decomposer falls back to OpenRouter when no GPU pod is warm. If
  # this key is blank, every decompose tick fails and cards sit in Triage with
  # no visible error. Presence only -- the value is never printed.
  OR_KEY="$(env_get OPENROUTER_API_KEY)"
  if [[ -n "$OR_KEY" ]]; then
    pass "OPENROUTER_API_KEY is set in the env file"
  else
    warn "OPENROUTER_API_KEY is empty in the env file" \
         "The Hermes decomposer and the OpenRouter fallback need it. Set it (see .env.example), then: ${COMPOSE_CMD} up -d"
  fi
  unset OR_KEY

  # --- OpenRouter credential present for board profiles ---------------------
  # Each Hermes profile has its own .env under hermes_data/. A board-running
  # profile (default/builder/reviewer) with no OpenRouter key stalls its board
  # exactly like the deployment-wide case above. If hermes_data is absent there
  # are no profiles to check, so emit a single warn rather than one per path.
  if [[ ! -d "$HERMES_DATA_DIR" ]]; then
    warn "OpenRouter credential present for board profiles: ${HERMES_DATA_DIR} not present" \
         "No Hermes profiles on this host, so their OpenRouter credentials cannot be checked. Run ./install.sh to create ${HERMES_DATA_DIR}."
  else
    for prof_env in "${HERMES_DATA_DIR}/.env" \
                    "${HERMES_DATA_DIR}/profiles/builder/.env" \
                    "${HERMES_DATA_DIR}/profiles/reviewer/.env"; do
      case "$(env_key_state "$prof_env" OPENROUTER_API_KEY)" in
        set)        pass "OPENROUTER_API_KEY is set in ${prof_env}" ;;
        unreadable) warn "cannot read ${prof_env}" \
                         "The OpenRouter credential in this profile cannot be verified by this user." ;;
        *)          warn "OPENROUTER_API_KEY is missing or empty in ${prof_env}" \
                         "Set it in that profile's env file (see .env.example) and restart Hermes: ${COMPOSE_CMD} up -d hermes" ;;
      esac
    done
  fi

  # --- GPU pod MagicDNS name resolves inside the mesh ----------------------
  # The deployment stores the pod's MagicDNS NAME (RUNPOD_HOST), never an
  # address: a pod address changes whenever the pod is recreated, so a stored
  # copy goes stale. The name is resolved here and the RESOLVED ADDRESS is what
  # gets validated against [IP_ADDRESS]/10 -- never the name. Mesh addresses are
  # 100.64.x.x - 100.127.x.x; anything else means the pipe will refuse to send,
  # which is the safety net working correctly. Nothing here prints the name or
  # the address; at most a masked 100.x.x.x.
  #
  # POLICY: the deploy gate fails on CONFIGURATION ERRORS, never on a peer being
  # asleep. An on-demand GPU pod leaves the tailnet when it stops, so its
  # MagicDNS name stops resolving: that is the normal money-saving state, not a
  # misconfiguration, so it is a WARNING. A name that is not shaped like a pod
  # MagicDNS record (`<pod>.<tailnet>.ts.net`) is a configuration error and does
  # fail, because nothing could ever resolve it.
  POD_NAME="$(env_get RUNPOD_HOST)"
  if [[ -z "$POD_NAME" ]]; then
    warn "RUNPOD_HOST is empty" \
         "Re-run ./install.sh to record the pod's MagicDNS name."
  else
    POD_ADDR="$(resolve_mesh_address "$POD_NAME")"
    POD_RC=$?
    case "$POD_RC" in
      2)
        # No resolver on this host (no tailscale CLI, no getent), so the name
        # cannot be checked here. That is a gap in this host's tooling, not a
        # misconfiguration, so it must not touch the counters or the exit code.
        (( QUIET )) || printf '  %s-%s GPU pod MagicDNS name resolution skipped (no tailscale CLI and no getent on this host)\n' "$C_DIM" "$C_RST"
        (( QUIET )) || printf '  %s  Nothing is wrong with .env; run this check on the Pi.%s\n' "$C_DIM" "$C_RST" ;;
      1)
        # Unresolved. Whether that is a fault depends on the NAME's shape.
        # The MagicDNS pod record is `<pod>.<tailnet>.ts.net`: two non-empty
        # labels, then the .ts.net suffix, so no leading, trailing or doubled
        # dots. A stopped pod loses that record, so this is the normal
        # on-demand state. Any other shape cannot be a pod record at all, so it
        # is a configuration error.
        if [[ "$POD_NAME" =~ ^[^.]+\.[^.]+\.ts\.net$ ]]; then
          info "GPU pod DNS is unresolved, which is expected while an on-demand pod sleeps."
        else
          fail "RUNPOD_HOST does not resolve to an address and is not shaped like a pod MagicDNS name (expected <pod>.<tailnet>.ts.net, e.g. runpod-worker.example-tailnet.ts.net)" \
               "Re-run ./install.sh to record the pod's MagicDNS name."
        fi ;;
      0)
        if mesh_range_ok "$POD_ADDR"; then
          pass "RUNPOD_HOST resolves inside the Tailscale mesh"
        else
          fail "RUNPOD_HOST resolves to an address outside the Tailscale range" \
               "The pipe will refuse to send prompts. Re-run ./install.sh to rediscover the pod."
        fi ;;
    esac
    unset POD_ADDR
  fi
  unset POD_NAME

  # --- RunPod API key is accepted by the control API -----------------------
  # Deliberately NOT gated behind NO_CLOUD: the deploy gate runs
  # `./doctor.sh --no-cloud` and a revoked key is exactly what that gate must
  # catch. This is one short query against the RunPod control API -- nothing to
  # do with R2, which is what --no-cloud skips. Presence of the two settings is
  # already reported above, so a missing one only prints a skip note here.
  RUNPOD_KEY="$(env_get RUNPOD_API_KEY)"
  RUNPOD_POD="$(env_get RUNPOD_POD_ID)"
  if [[ -z "$RUNPOD_KEY" || -z "$RUNPOD_POD" ]]; then
    runpod_skip "RUNPOD_API_KEY or RUNPOD_POD_ID is not set"
  elif ! command -v curl >/dev/null 2>&1; then
    runpod_skip "curl is not installed"
  elif ! command -v jq >/dev/null 2>&1; then
    runpod_skip "jq is not installed"
  else
    runpod_key_check "$RUNPOD_KEY" "$RUNPOD_POD"
  fi
  unset RUNPOD_KEY RUNPOD_POD

  # --- Legacy agent state directory (retained, ADR-0012) -------------------
  # Holds the provider key entered in the retired 1.10 UI. Outside the repo
  # so it is never committed and never visible to an agent workspace.
  if [[ -d "$OPENHANDS_STATE_DIR" ]]; then
    OH_PERMS="$(stat -c '%a' "$OPENHANDS_STATE_DIR" 2>/dev/null)"
    if [[ "$OH_PERMS" == "700" ]]; then
      pass "${OPENHANDS_STATE_DIR} permissions correct (700)"
    else
      fail "${OPENHANDS_STATE_DIR} is ${OH_PERMS}, expected 700" \
           "Fix: chmod 700 ${OPENHANDS_STATE_DIR}"
    fi
  fi

  # --- Agent workspace isolation ------------------------------------------
  # THE control that keeps an agent workspace away from .env. The agent
  # has write access to its workspace (via an ACL for its own uid), so the
  # only thing that keeps it away from .env and the logs is the workspace
  # being a separate clone entirely.
  OH_WS="$(env_get OPENHANDS_WORKSPACE)"
  if [[ -n "$OH_WS" ]]; then
    OH_WS_REAL="$(readlink -f "$OH_WS" 2>/dev/null || echo "$OH_WS")"
    DEPLOY_REAL="$(readlink -f "$APP_DIR")"
    # The directory of EACH env file is guarded: the layout file and the stack
    # file. A workspace that IS either directory, or CONTAINS one, can read a
    # secret or a deployment setting, so both must be refused.
    ENV_DIR_REAL="$(dirname "$(readlink -f "$HAVEN_ENV_FILE" 2>/dev/null || echo "$HAVEN_ENV_FILE")")"
    STACK_ENV_DIR_REAL="$(dirname "$(readlink -f "$HAVEN_STACK_ENV_FILE" 2>/dev/null || echo "$HAVEN_STACK_ENV_FILE")")"
    if [[ "$OH_WS_REAL" == "$DEPLOY_REAL" ]]; then
      fail "OPENHANDS_WORKSPACE is the deployment directory" \
           "The agent sandbox could read the env file and the log files. Fix: ./scripts/setup-agent-workspace.sh"
    elif [[ "$OH_WS_REAL" == "$ENV_DIR_REAL" || "$OH_WS_REAL" == "$STACK_ENV_DIR_REAL" ]]; then
      fail "OPENHANDS_WORKSPACE is an env-file directory" \
           "That defeats the isolation. Fix: ./scripts/setup-agent-workspace.sh"
    elif [[ -e "${OH_WS}/.env" || -e "$HAVEN_ENV_FILE" && "$OH_WS_REAL" == "$ENV_DIR_REAL" || -e "$HAVEN_STACK_ENV_FILE" && "$OH_WS_REAL" == "$STACK_ENV_DIR_REAL" ]]; then
      fail "An env file exists inside the agent workspace" \
           "That defeats the isolation. Remove it: rm ${OH_WS}/.env"
    elif [[ -d "${OH_WS}/.git" ]]; then
      pass "Agent workspace isolated from the deployment directory"
    else
      warn "Agent workspace ${OH_WS} is not a git clone" \
           "The agent will start with an empty workspace. Fix: ./scripts/setup-agent-workspace.sh"
    fi
  fi
else
  fail "env file is missing ($ENV_FILE)" "Run ./install.sh to create it."
fi

# ---------------------------------------------------------------------------
# 3. Containers
# ---------------------------------------------------------------------------
section "Containers"

# Runtime mode (ADR-0013 B, #532, #554): remap is the supported mode; rootful is a warning.
if ! USERNS_BASE="$(haven_userns_base)"; then
  warn "HAVEN_USERNS_BASE is not a valid mapped-ID offset" "Unset it, or set the first ID of the daemon's remap range."
elif [[ "$(docker info --format '{{.SecurityOptions}}' 2>/dev/null)" == *userns* ]]; then
  if (( USERNS_BASE != 0 )); then info "Runtime mode: userns-remap (mapped-ID base ${USERNS_BASE})"
  else warn "Docker runs userns-remap but HAVEN_USERNS_BASE is unset" "Set it to the remap range's first ID, or Haven treats IDs as unmapped."; fi
elif (( USERNS_BASE != 0 )); then
  warn "HAVEN_USERNS_BASE is set but Docker is not running userns-remap" "Unset it until the daemon is remapped."
else warn "Haven runs without userns-remap (rootful runtime)" "A new host gets the remap from install.sh. An existing host is moved by the owner: sudo bash scripts/userns-cutover.sh check"; fi
# #544: the owner-set file and the offset install.sh rendered into the agent env must agree.
if ! FILE_BASE="$(haven_userns_base --file 2>&1)"; then
  fail "Mapped-ID offset file is unsafe or invalid: ${FILE_BASE}" "Fix or remove it, then re-run install.sh."
elif AGENT_ENV="${HAVEN_ADMIN_AGENT_ENV:-/etc/haven/admin-agent.env}"; [[ -r "$AGENT_ENV" ]]; then
  AGENT_BASE="$(sed -n 's/^HAVEN_USERNS_BASE=//p' "$AGENT_ENV" | tail -n 1)"
  [[ "${AGENT_BASE:-0}" == "$FILE_BASE" ]] ||
    fail "Mapped-ID offset differs: file ${FILE_BASE}, admin agent env ${AGENT_BASE:-0}" "Re-run install.sh so the agent env is rendered from the file."
fi

# The status page's container tiles come from this host service (ADR-0013, #534).
if command -v systemctl >/dev/null 2>&1; then
  if [[ "$(systemctl is-active haven-docker-proxy.service 2>/dev/null)" == active ]]; then
    pass "haven-docker-proxy running"
  else
    warn "haven-docker-proxy is not running; the status page shows no container health or logs" \
         "Check: journalctl -u haven-docker-proxy, then re-run ./install.sh"
  fi
fi

for svc in ollama open-webui haven-status haven-proxy; do
  STATE="$(docker inspect -f '{{.State.Status}}' "$svc" 2>/dev/null)"
  case "$STATE" in
    running)
      HEALTH="$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$svc" 2>/dev/null)"
      if [[ "$HEALTH" == "healthy" || "$HEALTH" == "none" ]]; then
        pass "${svc} running"
      elif [[ "$HEALTH" == "starting" ]]; then
        warn "${svc} still starting" "Give it a minute, then re-run this check."
      else
        warn "${svc} running but reported ${HEALTH}" \
             "Check logs: docker logs --tail 50 ${svc}"
      fi
      RESTARTS="$(docker inspect -f '{{.RestartCount}}' "$svc" 2>/dev/null || echo 0)"
      if [[ "${RESTARTS:-0}" -gt 5 ]]; then
        warn "${svc} has restarted ${RESTARTS} times" \
             "Something is crashing it. Check the logs and available memory."
      fi
      ;;
    paused)
      warn "${svc} is PAUSED" \
           "A backup may have been interrupted. Resume with: docker unpause ${svc}"
      ;;
    "")
      # A failed 'compose up' can leave the container renamed with its old ID
      # as a prefix (e.g. 5d0e433e7877_haven-proxy). It still runs, but
      # nothing that looks for the real name will find it.
      RENAMED="$(docker ps -a --format '{{.Names}}' 2>/dev/null | grep -E "^[0-9a-f]{12}_${svc}$" | head -1)"
      if [[ -n "$RENAMED" ]]; then
        warn "${svc} exists only under a leftover name: ${RENAMED}" \
             "A Compose run failed part-way. Fix: docker rm -f ${RENAMED} && ${COMPOSE_CMD} up -d"
      # The status page and proxy are optional conveniences; chat
      # works perfectly without them, so their absence is not a failure.
      elif [[ "$svc" == haven-* ]]; then
        warn "${svc} does not exist" "Optional. Run ./install.sh to add it."
      else
        fail "${svc} does not exist" "Run ./install.sh to create it."
      fi ;;
    *)
      fail "${svc} is ${STATE}" \
           "Start it with ./install.sh, or inspect: docker logs --tail 50 ${svc}" ;;
  esac
done

# --- Retired legacy OpenHands runtime (ADR-0012) ---------------------------
# The deploy removes haven-openhands (Compose --remove-orphans) and stops any
# OpenHands sandbox it left running. Either still running means the
# retirement did not complete. Stopped containers are only reported in the
# remedy text: removing them is a separate, owner-approved cleanup.
LEGACY_OH="$(docker ps --filter 'name=^haven-openhands$' --format '{{.Names}}' 2>/dev/null | head -1)"
LEGACY_SB="$(docker ps --filter name=oh-agent-server --format '{{.Names}}' 2>/dev/null | sed '/^$/d' | wc -l | tr -d ' ')"
if [[ -n "$LEGACY_OH" ]]; then
  warn "Retired legacy OpenHands container haven-openhands is still running" \
       "It is no longer part of the stack (ADR-0012). Re-run the deploy, or stop it: docker stop haven-openhands. Its data stays in place."
fi
if [[ "${LEGACY_SB:-0}" != 0 ]]; then
  warn "${LEGACY_SB} retired OpenHands sandbox container(s) still running" \
       "They are no longer used (ADR-0012). Stop them: docker ps -q --filter name=oh-agent-server | xargs -r docker stop"
fi
unset LEGACY_OH LEGACY_SB

if grep -Fq '  canvas:' "$APP_DIR/docker-compose.yml"; then
  CANVAS_UNIT_STATE="$(systemctl show -p ActiveState --value haven-canvas.service 2>/dev/null || true)"
  CANVAS_STATE="$(docker inspect -f '{{.State.Status}}:{{if .State.Health}}{{.State.Health.Status}}{{end}}' haven-canvas 2>/dev/null || true)"
  case "$CANVAS_UNIT_STATE:$CANVAS_STATE" in
    active:running:healthy) pass "Canvas Agent Server health probe passed" ;;
    activating:*) fail "Canvas is unavailable while starting or retrying" "Check journalctl -u haven-canvas.service -o short-monotonic, then rerun /opt/haven/doctor.sh." ;;
    *) fail "Canvas is unavailable" "Check haven-canvas.service and the Canvas supervisor journal." ;;
  esac
  if [[ $EUID == 0 ]]; then
    if bash "$APP_DIR/scripts/sandbox-firewall.sh" canvas-check; then
      pass "Canvas firewall policy matches the active bridge topology"
    else
      fail "Canvas firewall policy failed verification" "Check haven-canvas.service before restarting Canvas."
    fi
  fi
fi

# --- haven-admin console (ADR-0009, #378) ------------------------------------
# Diagnostics only, not security assurance. Deployed: the container must run
# and pass its health check. Not deployed: a leftover container is reported.
ADMIN_STATE="$(docker inspect -f '{{.State.Status}}:{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' haven-admin 2>/dev/null || true)"
if (( ADMIN_CONSOLE_ON )); then
  case "$ADMIN_STATE" in
    running:healthy) pass "haven-admin console running and healthy" ;;
    running:starting) warn "haven-admin console still starting" "Give it a minute, then re-run this check." ;;
    "") fail "haven-admin console does not exist" "TLS, AUTH_ENABLED and the haven-admin identity are set, so it should run. Re-run ./install.sh." ;;
    *) fail "haven-admin console is ${ADMIN_STATE}" "Check: docker logs --tail 50 haven-admin; journalctl -u haven-admin-agent" ;;
  esac
elif [[ -n "$ADMIN_STATE" ]]; then
  warn "haven-admin console exists (${ADMIN_STATE}) but is not configured" \
       "It needs TLS, AUTH_ENABLED=on and the haven-admin identity. Re-run ./install.sh to remove it."
fi

# --- Hermes :: shellcheck is present in the image ----------------------------
# The repo's own shell lint and the hermes harnesses assume shellcheck is in the
# image: it is an apt package in the root layer, and the runtime uid cannot add
# it (no root, and the layer cleans the apt lists). The binary itself is run:
# 'docker exec' needs an executable, so a shell builtin such as 'command -v'
# can never succeed there. Missing or unprobeable tooling is a WARNING only --
# the image dependency and the repository lint gate stay, but a convenience
# tool must not fail a deployment. Two read-only probes at most: one exec, plus
# one inspect only when the exec did not succeed.
SHELLCHECK_RC=0
docker exec hermes-agent shellcheck --version >/dev/null 2>&1 || SHELLCHECK_RC=$?
if (( SHELLCHECK_RC == 0 )); then
  pass "shellcheck present in the hermes-agent container"
else
  HERMES_RUNNING="$(docker inspect -f '{{.State.Running}}' hermes-agent 2>/dev/null || true)"
  if [[ "$HERMES_RUNNING" == "true" ]]; then
    warn "shellcheck is NOT present in the hermes-agent container" \
         "Check the running image against the approved digest and confirm shellcheck is installed there. Use the reviewed deployment procedure if replacement is needed."
  else
    warn "shellcheck presence in the hermes-agent container could not be checked" \
         "The container is absent or not running. Start it with ./install.sh, then re-run this check."
  fi
fi

# --- Hermes :: secret guard from the image layer (ADR-0010, #365) -----------
# Read-only. The guard, its declaration and consent ship root-owned in the
# image (/opt/haven, /etc/hermes). This detects a wrong image or a container
# changed by hand; the root-owned layer is what prevents the runtime from
# changing them.
if [[ -d "$HERMES_DATA_DIR" ]]; then
  doctor_secret_guard_integrity "$HERMES_DATA_DIR" "$APP_DIR"
fi

# --- Hermes :: WebUI agent guard patch (#401) ----------------------------------
# Read-only. The WebUI builds agents itself; the Haven patch makes each one
# register the declared pre_tool_call hooks (refusing to start otherwise) and
# caps its toolsets. Compare the module in the running image with the tracked
# patch and confirm the loader is wired. Diagnostic only, not an assurance.
# Called from the hermes-agent block below, once the container exists.
doctor_webui_agent_guard() {
  local patch="${APP_DIR}/hermes/patches/webui/0001-haven-agent-guard.patch"
  local want have running
  if [[ ! -f "$patch" ]]; then
    fail "WebUI agent guard patch is missing from the checkout" "Restore hermes/patches/webui/ from the approved revision."
    return 0
  fi
  want="$(awk '/^\+\+\+ b\/api\/haven_agent_guard\.py$/ {f=1; getline; next}
               f && /^diff --git / {f=0}
               f {print substr($0, 2)}' "$patch" | sha256sum | awk '{print $1}')"
  running="$(docker inspect -f '{{.State.Running}}' hermes-agent 2>/dev/null || true)"
  if [[ "$running" != "true" ]]; then
    warn "WebUI agent guard could not be checked" "hermes-agent is not running. Start it with ./install.sh, then re-run this check."
    return 0
  fi
  have="$(docker exec hermes-agent sha256sum /app/api/haven_agent_guard.py 2>/dev/null | awk '{print $1}')"
  if [[ -z "$have" ]]; then
    fail "WebUI agent guard is NOT present in the running hermes-agent image" \
         "WebUI chats may run without the declared pre_tool_call guard. Rebuild Hermes from the approved revision with ./install.sh."
  elif [[ "$have" != "$want" ]]; then
    fail "WebUI agent guard in the running image does not match the tracked patch" \
         "Rebuild Hermes from the approved revision with ./install.sh; do not edit the image by hand."
  elif ! docker exec hermes-agent grep -Fq '_haven_install(AIAgent)' /app/api/agent_runtime.py 2>/dev/null; then
    fail "WebUI agent guard is present but not wired into the agent loader" \
         "Rebuild Hermes from the approved revision with ./install.sh."
  else
    pass "WebUI agent guard matches the tracked patch and is wired into the agent loader"
  fi
}

# --- Hermes :: read-only reference tree, no legacy OpenHands clone ----------
#   1. /agent-repos is the reference tree of repository clones, mounted
#      READ-ONLY. If it ever became writable, Hermes could edit those clones.
#   2. The legacy OpenHands clone mounts (/workspace, /agent-repo) were
#      removed with that runtime (ADR-0012). A container that still has one
#      predates the change and needs recreating.
if docker info >/dev/null 2>&1; then
  if docker inspect hermes-agent >/dev/null 2>&1; then
    REPO_RW="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/agent-repos"}}{{.RW}}{{end}}{{end}}' hermes-agent 2>/dev/null)"
    if [[ "$REPO_RW" == "false" ]]; then
      pass "Hermes /agent-repos is mounted read-only"
    elif [[ "$REPO_RW" == "true" ]]; then
      fail "Hermes /agent-repos is mounted READ-WRITE" \
           "It must be ':ro'. Fix hermes/docker-compose.hermes.yml, then: ${COMPOSE_CMD} up -d hermes"
    else
      warn "Hermes has no /agent-repos mount" \
           "Hermes cannot read the repository reference tree. Check hermes/docker-compose.hermes.yml, then: ${COMPOSE_CMD} up -d hermes"
    fi
    LEGACY_MOUNTS="$(docker inspect -f '{{range .Mounts}}{{if or (eq .Destination "/workspace") (eq .Destination "/agent-repo")}}{{.Destination}} {{end}}{{end}}' hermes-agent 2>/dev/null)"
    LEGACY_FOUND=""
    for LEGACY_DEST in /workspace /agent-repo; do
      [[ " $LEGACY_MOUNTS " == *" $LEGACY_DEST "* ]] && LEGACY_FOUND="${LEGACY_FOUND:+$LEGACY_FOUND }$LEGACY_DEST"
    done
    if [[ -n "$LEGACY_FOUND" ]]; then
      warn "Hermes still mounts the retired OpenHands clone at ${LEGACY_FOUND}" \
           "Those mounts were removed (ADR-0012). Recreate the container: ${COMPOSE_CMD} up -d hermes"
    fi
    unset LEGACY_MOUNTS LEGACY_FOUND LEGACY_DEST

    doctor_webui_agent_guard

    # The gateway ("gateway run") is the long-lived process that drains the
    # kanban queue. Read-only host probe via docker top; never docker exec.
    if docker top hermes-agent 2>/dev/null \
         | grep -E '(^|[[:space:]])(hermes[[:space:]]+)?gateway[[:space:]]+run([[:space:]]|$)' >/dev/null; then
      pass "Hermes gateway process is running inside hermes-agent"
    else
      warn "Hermes gateway process NOT running inside hermes-agent" \
           "Inspect the gateway process and service startup logs locally before restarting Hermes."
    fi

    # --- Hermes code location (WARN only) ---------------------------------
    # Mapped paths show where PID 1 loaded native code. A path alone
    # cannot establish the integrity of the image or the backing mount.
    PID1_CODE_PATHS="$(docker exec hermes-agent sh -c 'cat /proc/1/maps' 2>/dev/null \
                       | awk '{print $6}' | grep -E '/venv/|/site-packages/' || true)"
    if [[ -z "$PID1_CODE_PATHS" ]]; then
      warn "Hermes WebUI code location could not be read" \
           "Could not read PID 1's mapped Python paths (container not running or no shell). Re-run when Hermes is up."
    elif printf '%s\n' "$PID1_CODE_PATHS" | grep '/root/\.hermes' >/dev/null; then
      warn "Hermes WebUI (PID 1) is running code from the data volume (/root/.hermes)" \
           "Inspect the running image digest, interpreter and backing mounts privately. If they differ from the approved pinned install, plan a controlled rebuild and recreate with rollback before changing the service."
    elif printf '%s\n' "$PID1_CODE_PATHS" | grep -vE '^/opt/hermes-agent/' >/dev/null; then
      warn "Hermes WebUI (PID 1) maps Python code outside the pinned install" \
           "Inspect the running image digest, interpreter and backing mounts privately."
    else
      pass "Hermes WebUI (PID 1) mapped Python paths are under /opt/hermes-agent"
    fi

    # --- Hermes effective uid ---------------------------------------------
    # WARN (never fail) while Hermes runs as uid 0: that is the legacy default
    # on every existing host, and the account migration sets HAVEN_UID to
    # move it to a dedicated non-root service uid.
    HERMES_RUN_UID="$(docker inspect -f '{{.Config.User}}' hermes-agent 2>/dev/null)"
    case "$HERMES_RUN_UID" in
      ""|"0"|"0:0"|"root"|"root:root")
        warn "Hermes runs as root (uid 0)" \
             "Check the installed identity configuration and use the reviewed identity migration procedure before changing the runtime UID or GID."
        ;;
      *)
        pass "Hermes runs as a non-root uid (${HERMES_RUN_UID})"
        ;;
    esac

    # hermes_data should be owned by the configured non-root uid. Count only,
    # never names: the report must not leak directory contents. Legacy
    # root-owned secret-guard copies are counted separately (see
    # hermes_data_ownership_counts).
    CFG_UID="$(env_get HAVEN_UID)"
    if [[ -n "$CFG_UID" && "$CFG_UID" != "0" && "$CFG_UID" =~ ^[0-9]+$ && -d "$HERMES_DATA_DIR" ]]; then
      read -r FOREIGN GUARD_ENTRIES <<<"$(hermes_data_ownership_counts "$HERMES_DATA_DIR" "$(( CFG_UID + ${USERNS_BASE:-0} ))")"
      if [[ "${FOREIGN:-0}" -gt 0 ]]; then
        warn "hermes_data has ${FOREIGN} entries owned by a UID other than HAVEN_UID=${CFG_UID}" \
             "Privately verify the intended owner, group, mount and read requirements for each affected entry, including credentials. Use the reviewed identity procedure for any targeted correction. Legacy root-owned 0755 secret-guard copies are not counted."
      else
        pass "hermes_data is owned by HAVEN_UID=${CFG_UID} (${GUARD_ENTRIES:-0} legacy root-owned secret-guard entries not counted; inert under the image layer)"
      fi
    fi
  else
    warn "hermes-agent container not found" "Cannot verify the /agent-repos mount. Run ./install.sh."
  fi

  # --- Kanban Triage not stalled --------------------------------------------
  # With kanban.auto_decompose enabled, a healthy card leaves Triage within
  # about 60s. A card that stays in Triage past the threshold -- whose only
  # event is 'created' -- means the decomposer never picked it up: the silent
  # failure that let a board sit idle for 35 minutes on 2026-10-13.
  #
  # Card text is untrusted input, so only ids and counts leave SQL; titles,
  # bodies, comments and event payloads are never selected or printed. The
  # database is opened read-only, and every failure path degrades to one warn.
  #
  # The threshold must be a whole number of minutes. A stray suffix (e.g.
  # "15m") would make the arithmetic below throw "value too great for base" and
  # print no Triage result at all, so validate it and fall back to 15.
  if [[ ! "$DOCTOR_TRIAGE_STALL_MIN" =~ ^[0-9]+$ ]]; then
    warn "DOCTOR_TRIAGE_STALL_MIN='${DOCTOR_TRIAGE_STALL_MIN}' is not a whole number of minutes" \
         "Using the default of 15 minutes. Set it to an integer (minutes), e.g. DOCTOR_TRIAGE_STALL_MIN=15 ./doctor.sh"
    DOCTOR_TRIAGE_STALL_MIN=15
  fi
  if [[ ! -d "$HERMES_DATA_DIR" ]]; then
    warn "Kanban Triage not stalled: ${HERMES_DATA_DIR} not present" \
         "No Hermes data on this host, so the kanban pipeline cannot be checked."
  elif ! command -v sqlite3 >/dev/null 2>&1; then
    warn "Kanban Triage not stalled: sqlite3 not available" \
         "Cannot read the kanban databases. Install sqlite3: sudo apt-get install -y sqlite3"
  else
    KANBAN_DBS=()
    for db in "${HERMES_DATA_DIR}"/kanban/boards/*/kanban.db; do
      [[ -f "$db" ]] && KANBAN_DBS+=("$db")
    done
    if (( ${#KANBAN_DBS[@]} == 0 )); then
      warn "Kanban Triage not stalled: no board database found" \
           "Expected ${HERMES_DATA_DIR}/kanban/boards/*/kanban.db. Create a board in the Hermes WebUI."
    else
      NOW_EPOCH="$(date +%s)"
      THRESH_EPOCH=$(( NOW_EPOCH - DOCTOR_TRIAGE_STALL_MIN * 60 ))
      for db in "${KANBAN_DBS[@]}"; do
        BOARD="$(basename "$(dirname "$db")")"
        # Counts come straight from SQL. The id list is the only per-row data
        # selected, and it is joined with sed -- no card text is ever read.
        # `set -o pipefail` (set at the top) makes $? reflect sqlite3's own
        # exit status, so a corrupt, locked, unreadable or non-SQLite file is
        # detected instead of being mistaken for a healthy empty result.
        STALL_COUNT="$(sqlite3 "file:${db}?mode=ro" \
          "SELECT COUNT(*) FROM tasks WHERE status='triage' AND created_at < ${THRESH_EPOCH};" 2>/dev/null \
          | head -1)"
        RC=$?
        if (( RC != 0 )) || [[ ! "$STALL_COUNT" =~ ^[0-9]+$ ]]; then
          warn "Kanban Triage not stalled: cannot query board ${BOARD}" \
               "The kanban database at ${db} could not be read (corrupt, locked, non-SQLite or unreadable). Inspect it read-only, e.g.: sqlite3 \"file:${db}?mode=ro\" 'PRAGMA quick_check;'. See docs/TROUBLESHOOTING.md."
          continue
        fi
        if [[ "$STALL_COUNT" == "0" ]]; then
          pass "Kanban Triage not stalled on board ${BOARD}"
          continue
        fi
        # Of those, how many have no event other than 'created' -- the failure
        # signature: the decomposer never touched them.
        CREATED_ONLY="$(sqlite3 "file:${db}?mode=ro" \
          "SELECT COUNT(*) FROM tasks t WHERE t.status='triage' AND t.created_at < ${THRESH_EPOCH} AND NOT EXISTS (SELECT 1 FROM task_events e WHERE e.task_id = t.id AND e.kind <> 'created');" 2>/dev/null \
          | head -1)"
        [[ "$CREATED_ONLY" =~ ^[0-9]+$ ]] || CREATED_ONLY="?"
        STALL_IDS="$(sqlite3 "file:${db}?mode=ro" \
          "SELECT id FROM tasks WHERE status='triage' AND created_at < ${THRESH_EPOCH};" 2>/dev/null \
          | sed '/^$/d' | tr '\n' ' ' | sed 's/ *$//')"
        warn "Kanban Triage stalled on board ${BOARD}: ${STALL_COUNT} task(s) older than ${DOCTOR_TRIAGE_STALL_MIN}m (ids: ${STALL_IDS}); ${CREATED_ONLY} have no event other than 'created'" \
             "The auto-decomposer is not picking up Triage cards. Check the auxiliary provider/credential: hermes -p default config get auxiliary ; confirm OPENROUTER_API_KEY is set in the default profile .env; then: ${COMPOSE_CMD} up -d --force-recreate hermes. See docs/TROUBLESHOOTING.md."
      done
    fi
  fi
fi

# ---------------------------------------------------------------------------
# 4. Services actually responding
# ---------------------------------------------------------------------------
section "Services"

if curl -fsS --max-time 5 http://127.0.0.1:11434/api/tags >/dev/null 2>&1; then
  MODELS="$(curl -fsS --max-time 5 http://127.0.0.1:11434/api/tags 2>/dev/null | jq -r '.models | length' 2>/dev/null || echo '?')"
  if [[ "$MODELS" == "0" ]]; then
    warn "Ollama is running but has no models" \
         "Pull one: docker exec -it ollama ollama pull llama3.2:3b"
  else
    pass "Ollama responding (${MODELS} model(s))"
  fi
else
  fail "Ollama is not responding on port 11434" \
       "Check: docker logs --tail 50 ollama"
fi

if curl -fsS --max-time 5 http://127.0.0.1:3000/health >/dev/null 2>&1; then
  pass "Open WebUI responding on port 3000"
else
  fail "Open WebUI is not responding on port 3000" \
       "Check: docker logs --tail 50 open-webui"
fi

# Check every logical path the proxy is supposed to serve. Checking them
# individually means a single broken route is identified precisely, rather
# than reported as a vague "the proxy is unhappy".
#
# TLS changes what port 80 answers. With TLS enabled the LOCAL_DOMAIN sites on
# port 80 are redirect-only (B77), so content must be checked on the
# certificate-bearing TLS_DOMAIN names over 443 instead. A redirect is never a
# healthy content answer: a 3xx here is a FAILURE naming the code and URL.
PROXY_TLS_VAL="$(env_get TLS_ENABLED | tr '[:upper:]' '[:lower:]')"
case "$PROXY_TLS_VAL" in
  yes|true|1|on) PROXY_TLS_ON=1 ;;
  *)             PROXY_TLS_ON=0 ;;
esac

if (( PROXY_TLS_ON )); then
  # Probe by certificate-bearing name, resolved to this host's own address, so
  # SNI and the Host header agree without touching real DNS. No -L: a redirect
  # is observed and judged, never followed into looking healthy.
  PROXY_TLS_DOMAIN="$(env_get TLS_DOMAIN)"
  PROXY_LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"

  if [[ -z "$PROXY_TLS_DOMAIN" || -z "$PROXY_LAN_IP" ]]; then
    warn "TLS is on but TLS_DOMAIN or this host's address could not be resolved" \
         "Set TLS_DOMAIN in .env, then re-run ./doctor.sh"
  else
    # --resolve pins the HOST BEING PROBED to this host's own address, so
    # hermes./status. names get the same treatment as the apex and nothing
    # reaches real DNS. No -L: a redirect is observed and judged, never
    # followed into looking healthy.
    proxy_https_code() {  # URL [HOST]
      local host="${2:-$PROXY_TLS_DOMAIN}"
      curl -sS -o /dev/null -w '%{http_code}' --max-time 6 \
        --resolve "${host}:443:${PROXY_LAN_IP}" "$1" 2>/dev/null || true
    }
    # curl resolves the Location header against the request URL, so this is the
    # absolute URL a follow WOULD visit. It is computed, never followed.
    proxy_https_location() {  # URL [HOST]
      local host="${2:-$PROXY_TLS_DOMAIN}"
      curl -sS -o /dev/null -w '%{redirect_url}' --max-time 6 \
        --resolve "${host}:443:${PROXY_LAN_IP}" "$1" 2>/dev/null || true
    }
    # The only redirect that is a healthy answer (B86): a 302 to exactly
    # /auth/login on the configured TLS APEX domain. forward_auth sends every
    # vhost -- apex and subdomains alike -- to the apex login, so a subdomain
    # probe that lands on https://<TLS_DOMAIN>/auth/login is correct behaviour,
    # not a mismatch. The ?next= query is ignored; the host must match the apex
    # exactly, so an unrelated or lookalike host still fails. Every other 3xx
    # stays refused -- accepting 3xx in general would reopen the redirect-only
    # bypass B77 closed.
    proxy_https_login_gate() {  # CODE LOCATION APEX_DOMAIN
      local code="$1" loc="$2" apex="$3"
      case "$code" in
        200|503|401|403) return 0 ;;
        302) [[ "${loc%%\?*}" == "https://${apex}/auth/login" ]] ;;
        *) return 1 ;;
      esac
    }
    proxy_https_gate_answer() {  # URL HOST
      local url="$1" host="$2" code loc=""
      code="$(proxy_https_code "$url" "$host")"
      if [[ "$code" == "302" ]]; then
        loc="$(proxy_https_location "$url" "$host")"
      fi
      proxy_https_login_gate "$code" "$loc" "$PROXY_TLS_DOMAIN"
    }
    # Verdicts, mirroring the port-80 rule this replaces: 200/503 means the
    # route answered and 401/403 stays a warn, exactly as before. A 302 to
    # /auth/login on the apex domain is an answer, whichever vhost was probed;
    # every other 3xx is called out
    # by name and FAILS, because with TLS on a redirect means the request
    # landed on a redirect-only site instead of the certificate-bearing one --
    # and it is NEVER followed, so a redirect cannot look healthy by following.
    proxy_https_verdict() {  # PATH LABEL [HOST]
      local path="$1" label="$2" host="${3:-$PROXY_TLS_DOMAIN}" code loc="" accepted=0
      code="$(proxy_https_code "https://${host}${path}" "$host")"
      if [[ "$code" == "302" ]]; then
        loc="$(proxy_https_location "https://${host}${path}" "$host")"
      fi
      proxy_https_login_gate "$code" "$loc" "$PROXY_TLS_DOMAIN" && accepted=1
      # #479: /hub and /status are pages in the admin console, so the apex
      # answers a 302 to exactly https://admin.<TLS_DOMAIN><path>. Any other
      # location still FAILS below.
      if [[ "$code" == "302" && "$loc" == "https://admin.${PROXY_TLS_DOMAIN}${path}" ]]; then
        PROXY_HTTPS_RUN=$(( PROXY_HTTPS_RUN + 1 ))
        pass "Proxy: ${path} -> ${label} over HTTPS (HTTP 302 to the admin console)"
        return 0
      fi
      PROXY_HTTPS_RUN=$(( PROXY_HTTPS_RUN + 1 ))
      if (( accepted )); then
        case "$code" in
          401|403) warn "Proxy: ${path} over HTTPS returned HTTP ${code}" \
                        "Check the Caddyfile and: docker logs --tail 30 haven-proxy" ;;
          302)     pass "Proxy: ${path} -> ${label} over HTTPS (HTTP 302 to /auth/login)" ;;
          *)       pass "Proxy: ${path} -> ${label} over HTTPS (HTTP ${code})" ;;
        esac
      else
        case "$code" in
          3??) fail "Proxy: ${path} over HTTPS returned a redirect (HTTP ${code}): https://${host}${path}" \
                     "Port 80 redirects, port 443 serves. This request was answered by a redirect-only site, so content is not reachable. Check: docker logs --tail 30 haven-proxy" ;;
          *)   warn "Proxy: ${path} over HTTPS returned HTTP ${code}" \
                     "Check the Caddyfile and: docker logs --tail 30 haven-proxy" ;;
        esac
      fi
    }

    # #479: the full status data is for the console only and must never be
    # served through Caddy. 404 is the answer; a login redirect that comes
    # first is also not a serve. Any 2xx FAILS.
    proxy_https_full_not_served() {  # HOST
      local host="$1" code loc=""
      code="$(proxy_https_code "https://${host}/status/full" "$host")"
      if [[ "$code" == "302" ]]; then
        loc="$(proxy_https_location "https://${host}/status/full" "$host")"
        proxy_https_login_gate "$code" "$loc" "$PROXY_TLS_DOMAIN" || code="302 to ${loc:-nowhere}"
      fi
      case "$code" in
        404|302|401|403) pass "Proxy: https://${host}/status/full is not served (HTTP ${code})" ;;
        2*) fail "Proxy: https://${host}/status/full was served (HTTP ${code})" \
                 "The full status data must stay internal. Check status/Caddyfile and: docker logs --tail 30 haven-proxy" ;;
        *)  warn "Proxy: https://${host}/status/full returned HTTP ${code:-none}, expected 404" \
                 "Check: docker logs --tail 30 haven-proxy" ;;
      esac
    }

    # How many of the six route checks actually ran. Zero is a warn, never a
    # pass: a skipped probe must not read as a verified proxy.
    PROXY_HTTPS_RUN=0
    if proxy_https_gate_answer "https://${PROXY_TLS_DOMAIN}/status/healthz" "$PROXY_TLS_DOMAIN"; then
      pass "Proxy: /status responding over HTTPS (https://${PROXY_TLS_DOMAIN})"
      proxy_https_verdict /hub          "hub page"
      proxy_https_verdict /app/         "Open WebUI"
      proxy_https_verdict /health       "health summary"
      proxy_https_verdict /openwebui    "Open WebUI alias"
      proxy_https_verdict /status/healthz "status page" "status.${PROXY_TLS_DOMAIN}"
      proxy_https_verdict /             "hermes site" "hermes.${PROXY_TLS_DOMAIN}"
    else
      warn "Proxy: https://${PROXY_TLS_DOMAIN}/status/healthz is not answering over HTTPS" \
           "With TLS on, port 80 redirects only. Check: docker logs --tail 30 haven-proxy; docker logs --tail 30 haven-status"
    fi
    proxy_https_full_not_served "$PROXY_TLS_DOMAIN"
    proxy_https_full_not_served "status.${PROXY_TLS_DOMAIN}"
    if (( PROXY_HTTPS_RUN > 0 )); then
      pass "Proxy: HTTPS route checks run: ${PROXY_HTTPS_RUN}/6"
    else
      warn "Proxy: HTTPS route checks run: 0/6" \
           "No HTTPS route was checked, so the proxy is not verified. Check: docker logs --tail 30 haven-proxy"
    fi

    # The bypass guard (B77): an application path on port 80 must answer 3xx,
    # never content. A 200 here is the plaintext bypass, so it FAILS and names
    # the code and the URL. -L is absent on purpose: following the redirect
    # would hide the very status being judged.
    proxy_http_redirect_only() {  # HOST PATH
      local host="$1" path="$2" code
      code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 6 \
                -H "Host: ${host}" "http://${PROXY_LAN_IP}${path}" 2>/dev/null || true)"
      case "$code" in
        3??) pass "Proxy: port 80 answers ${code} for ${host}${path} (redirect-only)" ;;
        *)   fail "Proxy: port 80 returned HTTP ${code:-none} for ${host}${path}, expected a 3xx redirect" \
                   "Plain HTTP must not serve content when TLS is on. Check status/Caddyfile and: docker logs --tail 30 haven-proxy" ;;
      esac
    }
    # The admin console (#378): a signed-out request must be sent to the
    # Haven login, never served. Diagnostics only: this runs from the host, so
    # it cannot show the LAN/tailnet allowlist refusing other networks.
    if (( ADMIN_CONSOLE_ON )); then
      admin_host="admin.${PROXY_TLS_DOMAIN}"
      admin_code="$(proxy_https_code "https://${admin_host}/" "$admin_host")"
      admin_loc=""
      if [[ "$admin_code" == "302" ]]; then
        admin_loc="$(proxy_https_location "https://${admin_host}/" "$admin_host")"
      fi
      if [[ "$admin_code" == "302" && "${admin_loc%%\?*}" == "https://${PROXY_TLS_DOMAIN}/auth/login" ]]; then
        pass "Proxy: signed-out https://${admin_host}/ is sent to the Haven login (HTTP 302)"
      elif [[ "$admin_code" == 2* ]]; then
        fail "Proxy: signed-out https://${admin_host}/ was served (HTTP ${admin_code}) without the Haven login" \
             "The console must sit behind the login. Check AUTH_ENABLED and status/Caddyfile (import auth before the admin route), then re-run ./install.sh."
      else
        warn "Proxy: signed-out https://${admin_host}/ returned HTTP ${admin_code:-none}, expected a 302 to the Haven login" \
             "Check: docker logs --tail 30 haven-proxy; docker logs --tail 30 haven-admin"
      fi
      unset admin_host admin_code admin_loc
    fi

    proxy_http_redirect_only "${PROXY_TLS_DOMAIN}" /hub
    proxy_http_redirect_only "status.${PROXY_TLS_DOMAIN}" /status/healthz
    proxy_http_redirect_only "hermes.${PROXY_TLS_DOMAIN}" /
    unset -f proxy_http_redirect_only
    unset -f proxy_https_code proxy_https_location proxy_https_login_gate \
              proxy_https_gate_answer proxy_https_verdict \
              proxy_https_full_not_served
    unset PROXY_HTTPS_RUN
  fi
elif curl -fsS --max-time 5 http://127.0.0.1:80/status/healthz >/dev/null 2>&1; then
  pass "Proxy: /status responding"
  for route in "/hub:hub page" "/app/:Open WebUI" "/health:health summary"; do
    path="${route%%:*}"; label="${route#*:}"
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 6 "http://127.0.0.1:80${path}" 2>/dev/null)"
    # /health returns 503 by design when any check is degraded; that is the
    # endpoint working correctly, not a routing failure.
    if [[ "$code" =~ ^(200|503)$ ]]; then
      pass "Proxy: ${path} -> ${label} (HTTP ${code})"
    else
      warn "Proxy: ${path} returned HTTP ${code}" \
           "Check the Caddyfile and: docker logs --tail 30 haven-proxy"
    fi
  done
  # #479: with TLS off, /hub and /status answer a plain-text note (no console),
  # and the full status data is never routed.
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 6 "http://127.0.0.1:80/status/full" 2>/dev/null)"
  if [[ "$code" == "404" ]]; then
    pass "Proxy: /status/full is not served (HTTP 404)"
  else
    fail "Proxy: /status/full returned HTTP ${code:-none}, expected 404" \
         "The full status data must stay internal. Check status/Caddyfile and: docker logs --tail 30 haven-proxy"
  fi
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 6 "http://127.0.0.1:80/openwebui" 2>/dev/null)"
  if [[ "$code" == "302" ]]; then
    pass "Proxy: /openwebui redirects to the site root / (expected)"
  else
    warn "Proxy: /openwebui returned HTTP ${code}, expected 302" \
         "Open WebUI cannot be served under a subpath; this alias must redirect."
  fi
else
  warn "Status page not reachable on port 80" \
       "Optional feature. Chat still works on :3000. Check: docker logs --tail 30 haven-proxy; docker logs --tail 30 haven-status"
fi

# ---------------------------------------------------------------------------
# 5a2. Sandbox network containment (WARNING-ONLY)
#
# Placed outside the container-inspect gate for the same reason as 5a: the
# rules live in the host's DOCKER-USER chain, so the answer does not depend on
# any container being detected.
#
# WARNING-ONLY: delegate to the firewall's read-only check mode so bridge,
# port, CIDR, identity and ordering expectations cannot drift from apply.
# Unavailable probes are explicitly skipped, never reported as healthy.
SBX_SKIP=""
SBX_RESULT=""
SBX_RC=0
if [[ "$(uname -s 2>/dev/null)" != "Linux" ]]; then
  SBX_SKIP="not a Linux host"
elif [[ ! -r "$SCRIPT_DIR/scripts/sandbox-firewall.sh" ]]; then
  SBX_SKIP="scripts/sandbox-firewall.sh unavailable"
else
  SBX_RESULT="$(bash "$SCRIPT_DIR/scripts/sandbox-firewall.sh" check 2>&1)" || SBX_RC=$?
  case "$SBX_RC" in
    0) pass "Sandbox firewall: $SBX_RESULT" ;;
    6) SBX_SKIP="$SBX_RESULT" ;;
    *) warn "Sandbox firewall: current policy not verified: $SBX_RESULT" \
         "Inspect the reported missing, out-of-policy or ordering issue; scripts/sandbox-firewall.sh check is read-only. Applying or changing firewall rules requires operator authorization. The boot service remains haven-firewall.service." ;;
  esac
fi
if [[ -n "$SBX_SKIP" ]]; then
  (( QUIET )) || printf '  %s-%s sandbox firewall check skipped (%s)\n' "$C_DIM" "$C_RST" "$SBX_SKIP"
fi
unset SBX_RESULT SBX_SKIP SBX_RC

# ---------------------------------------------------------------------------
# 5b. Agent clone credentials
#
# The retired 1.10 app-server cloned with `https://<token>@github.com/...`, and git
# stores that URL verbatim in project/<repo>/.git/config. The token is then on
# disk in plain text. Hand-stripping the URL does not hold: the next clone
# rewrites it. Later agent-server versions (>= 1.37.0) stopped it and the
# runtime is now retired; detection stays the control here regardless. A credential
# still on disk is now a defect, not a tolerable warning, so this check FAILS
# the deploy (exit 2 -> red). An unreadable config or a missing check is still
# only a warning -- neither proves a credential is present.
# ---------------------------------------------------------------------------
section "Agent clones"

CRED_CHECK="${APP_DIR}/scripts/check-git-remotes.sh"
CRED_ROOTS=()
# Each root is used only when it is set AND exists; either one may be absent.
OH_WS_CRED="${OPENHANDS_WORKSPACE:-$(env_get OPENHANDS_WORKSPACE)}"
if [[ -n "$OH_WS_CRED" && -d "$OH_WS_CRED" ]]; then
  CRED_ROOTS+=("$OH_WS_CRED")
fi
AR_DIR="${AGENT_REPOS_DIR:-$(env_get AGENT_REPOS_DIR)}"
if [[ -n "$AR_DIR" && -d "$AR_DIR" ]]; then
  CRED_ROOTS+=("$AR_DIR")
fi

if (( ${#CRED_ROOTS[@]} == 0 )); then
  pass "No agent clone directories found to scan"
elif [[ ! -x "$CRED_CHECK" ]]; then
  warn "Agent clone credential check is missing or not executable" \
       "Restore scripts/check-git-remotes.sh from the repository."
else
  # The check prints only `<path>: <key>` lines -- never a URL or a token --
  # so it is safe to relay them. Exit 0 clean, 1 findings, 2 unreadable.
  CRED_RC=0
  CRED_OUT="$("$CRED_CHECK" "${CRED_ROOTS[@]}" 2>/dev/null)" || CRED_RC=$?
  if (( CRED_RC == 0 )); then
    pass "No agent clone embeds a credential in a git remote"
  elif [[ -n "$CRED_OUT" ]]; then
    while IFS= read -r cline; do
      [[ -n "$cline" ]] || continue
      fail "Credential embedded in a git remote: ${cline}" \
           "Rotate that token in GitHub, then re-run ./doctor.sh. Do not hand-strip the URL: the next clone rewrites it. See docs/TROUBLESHOOTING.md for why."
    done <<<"$CRED_OUT"
  else
    warn "An agent clone git config could not be read" \
         "Check the file permissions under: ${CRED_ROOTS[*]}. See docs/TROUBLESHOOTING.md."
  fi
fi

# --- Agent repo reference-tree freshness (read-only) ------------------------
# scripts/sync-agent-repos.sh --check reads INVENTORY.md and confirms every
# listed repo is still present and on the recorded HEAD. It uses no network and
# writes nothing. Exit 0 is a pass; exit 1 (stale, or a skipped row) or exit 2
# (missing dir, HEAD mismatch, inventory unreadable) is a WARNING here, never a
# failure -- a stale reference tree must not turn a deploy red.
SYNC_CHECK="${APP_DIR}/scripts/sync-agent-repos.sh"
AR_SET="${AGENT_REPOS_DIR:-$(env_get AGENT_REPOS_DIR)}"
if [[ -z "$AR_SET" ]]; then
  : # Reference tree not configured; nothing to check.
elif [[ ! -d "$AR_SET" ]]; then
  warn "Agent repo reference tree directory is missing: ${AR_SET}" \
       "Verify the configured reference tree path and inventory before provisioning or syncing."
elif [[ ! -x "$SYNC_CHECK" ]]; then
  warn "Agent repo sync check is missing or not executable" \
       "Restore scripts/sync-agent-repos.sh from the repository."
else
  SYNC_RC=0
  SYNC_OUT="$("$SYNC_CHECK" --check 2>&1)" || SYNC_RC=$?
  if (( SYNC_RC == 0 )); then
    pass "Agent repo reference tree inventory is fresh and matches"
  else
    # Name the repos. Only the per-repo "check:" lines are relayed, reduced to
    # a repo name and a fixed status word, both matched against a strict
    # pattern: never a path, URL or free text. Grouped as "status: a, b".
    SYNC_GROUPS=()
    declare -A SYNC_NAMES=()
    while IFS= read -r SYNC_LINE; do
      [[ "$SYNC_LINE" == *"check: "* ]] || continue
      SYNC_LINE="$(tr -cd '[:print:]' <<< "${SYNC_LINE#*check: }")"
      if [[ "$SYNC_LINE" =~ ^([A-Za-z0-9._-]+):\ (skipped:[A-Za-z0-9._-]+|stale|error|no\ recorded\ HEAD)$ ]]; then
        SYNC_KEY="${BASH_REMATCH[2]}"; SYNC_REPO="${BASH_REMATCH[1]}"
      elif [[ "$SYNC_LINE" =~ ^HEAD\ mismatch\ for\ ([A-Za-z0-9._-]+): ]]; then
        SYNC_KEY="HEAD mismatch"; SYNC_REPO="${BASH_REMATCH[1]}"
      elif [[ "$SYNC_LINE" =~ ^missing\ directory\ for\ ([A-Za-z0-9._-]+): ]]; then
        SYNC_KEY="missing"; SYNC_REPO="${BASH_REMATCH[1]}"
      elif [[ "$SYNC_LINE" =~ ^inventory\ is\ stale:\ generated\ ([0-9]+)h\ ago ]]; then
        SYNC_KEY="inventory age"; SYNC_REPO="${BASH_REMATCH[1]}h"
      else
        continue
      fi
      [[ -v "SYNC_NAMES[$SYNC_KEY]" ]] || SYNC_GROUPS+=("$SYNC_KEY")
      SYNC_NAMES[$SYNC_KEY]+="${SYNC_NAMES[$SYNC_KEY]:+, }${SYNC_REPO}"
    done <<< "$SYNC_OUT"
    SYNC_DETAIL=""
    for SYNC_KEY in "${SYNC_GROUPS[@]}"; do
      SYNC_DETAIL+="${SYNC_DETAIL:+; }${SYNC_KEY}: ${SYNC_NAMES[$SYNC_KEY]}"
    done
    (( ${#SYNC_DETAIL} <= 300 )) || SYNC_DETAIL="${SYNC_DETAIL:0:297}..."
    warn "Agent repo reference tree check reported a problem (exit ${SYNC_RC})${SYNC_DETAIL:+ (${SYNC_DETAIL})}" \
         "Run scripts/sync-agent-repos.sh --check locally to inspect inventory age, skipped or stale rows, missing or mismatched HEADs and errors. Review ownership and working trees before authorizing a sync."
    unset SYNC_GROUPS SYNC_NAMES SYNC_LINE SYNC_KEY SYNC_REPO SYNC_DETAIL
  fi
  unset SYNC_OUT
fi

# ---------------------------------------------------------------------------
# 6. Network
# ---------------------------------------------------------------------------
section "Tailscale"

if command -v tailscale >/dev/null 2>&1; then
  TS_STATE="$(tailscale status --json 2>/dev/null | jq -r '.BackendState // "Unknown"' 2>/dev/null || echo Unknown)"
  if [[ "$TS_STATE" == "Running" ]]; then
    SELF="$(tailscale ip -4 2>/dev/null | head -1)"
    pass "Tailscale connected (this node: ${SELF:-unknown})"

    # Match either the role-based name or the legacy one, so this check keeps
    # working whichever you called the pod. install.sh prefers runpod-worker.
    PEER_JSON="$(tailscale status --json 2>/dev/null | jq -r '
      (.Peer // {}) | to_entries | map(.value)
      | map(select((.HostName // "") | ascii_downcase | test("runpod-(worker|vllm)")))
      | .[0] // empty' 2>/dev/null)"

    if [[ -n "$PEER_JSON" ]]; then
      PEER_NAME="$(printf '%s' "$PEER_JSON" | jq -r '.HostName // "?"' 2>/dev/null)"
      ONLINE="$(printf '%s' "$PEER_JSON" | jq -r '.Online // false' 2>/dev/null)"
      if [[ "$ONLINE" == "true" ]]; then
        pass "GPU pod '${PEER_NAME}' is online"
      else
        # This is the normal, money-saving state. Not a problem.
        pass "GPU pod '${PEER_NAME}' known but stopped (normal - it wakes on demand)"
      fi
    else
      info "No GPU pod peer is visible, which is expected while an on-demand pod sleeps."
      info "If end-to-end GPU validation is required and a billable wake is authorized, use sudo ./install.sh --wake-runpod."
    fi
  else
    fail "Tailscale backend state: ${TS_STATE}" "Run: sudo tailscale up"
  fi
else
  warn "Tailscale is not installed" "Install it: curl -fsSL https://tailscale.com/install.sh | sudo sh"
fi

# ---------------------------------------------------------------------------
# 6a. /etc/resolv.conf ownership: tailscaled in direct-file mode
#
# On the Pi, tailscaled itself owns /etc/resolv.conf. That is intended, not
# damage: this host runs neither systemd-resolved nor resolvconf, so tailscaled
# falls back to writing the file directly and re-applies it on every DNS
# reconfig. Its own health line -- "System DNS config not ideal.
# /etc/resolv.conf overwritten." -- is that mode announcing itself, which is
# expected-benign here. See https://tailscale.com/s/dns-fight.
#
# This check is INFORMATIONAL: the expected state prints a note and moves no
# counter, so the exit code is unchanged. fail() is never called. The single
# warn() case is a CHANGED state: the health line is present but the file is
# not tailscaled-generated, so something else has taken ownership. Only the
# header line is read; no nameserver value and no file content is printed. A
# missing CLI, an unreachable daemon or an unreadable file skips.
#
# DOCTOR_RESOLV_CONF is an INTERNAL test seam, like
# HAVEN_POST_DEPLOY_VERIFY_LOG: it names a different file to inspect so an
# offline harness can drive the check without touching the real /etc. Unset, it
# is exactly /etc/resolv.conf.
# ---------------------------------------------------------------------------
resolv_skip() { (( QUIET )) || printf '  %s-%s resolv.conf ownership check skipped (%s)\n' "$C_DIM" "$C_RST" "$1"; }
DOCTOR_RESOLV_CONF="${DOCTOR_RESOLV_CONF:-/etc/resolv.conf}"
TS_HEALTH_JSON=""
TS_HEALTH_TXT=""
TS_RESOLV_WARNING=0
RESOLV_TS_HEADER=0
if ! command -v tailscale >/dev/null 2>&1; then
  resolv_skip "tailscale CLI is not installed"
elif ! TS_HEALTH_JSON="$(tailscale status --json 2>/dev/null)"; then
  resolv_skip "tailscale status is not available (daemon unreachable)"
elif ! TS_HEALTH_TXT="$(printf '%s' "$TS_HEALTH_JSON" | jq -r '(.Health // [])[]?' 2>/dev/null)"; then
  resolv_skip "tailscale status is not readable JSON"
elif [[ ! -r "$DOCTOR_RESOLV_CONF" ]]; then
  resolv_skip "${DOCTOR_RESOLV_CONF} is not readable"
else
  if printf '%s\n' "$TS_HEALTH_TXT" | grep -Fi 'resolv.conf overwritten' >/dev/null; then
    TS_RESOLV_WARNING=1
  fi
  if head -n 5 "$DOCTOR_RESOLV_CONF" 2>/dev/null | grep -F 'resolv.conf(5) file generated by tailscale' >/dev/null; then
    RESOLV_TS_HEADER=1
  fi
  if (( TS_RESOLV_WARNING )) && (( RESOLV_TS_HEADER )); then
    (( QUIET )) || printf '  %s-%s tailscaled owns %s in direct-file mode; its "System DNS config not ideal. /etc/resolv.conf overwritten." health line is expected and benign here (https://tailscale.com/s/dns-fight)\n' \
      "$C_DIM" "$C_RST" "$DOCTOR_RESOLV_CONF"
  elif (( TS_RESOLV_WARNING )); then
    warn "Tailscale reports the '/etc/resolv.conf overwritten' health line, but ${DOCTOR_RESOLV_CONF} does NOT carry the tailscaled header: something else owns the file now (the documented state has changed)" \
         "Inspect without changing DNS: ls -l ${DOCTOR_RESOLV_CONF} and tailscale status --json | jq .Health. Then read the resolv.conf ownership section of docs/TROUBLESHOOTING.md."
  fi
fi
unset TS_HEALTH_JSON TS_HEALTH_TXT TS_RESOLV_WARNING RESOLV_TS_HEADER

# ---------------------------------------------------------------------------
# 7. Backups
#
# A backup that silently stopped working is one of the most damaging failure
# modes here, precisely because nothing appears wrong until you need it.
# ---------------------------------------------------------------------------
section "Backups"

# Which units run the nightly backup? One setting decides, and the shared helper
# resolves every derived name so doctor.sh cannot disagree with install.sh or
# backup.sh. In system mode the two-unit privilege split installs SYSTEM units
# (capture + upload) and stores credentials in the root-owned credstore; in user
# mode the per-user unit is used, exactly as before.
BACKUP_MODE="$HAVEN_BACKUP_MODE"
BACKUP_TIMER_UNIT="$HAVEN_BACKUP_TIMER_UNIT"
BACKUP_SERVICE_NAME="$HAVEN_BACKUP_SERVICE_UNIT"
TIMER_SYSTEMCTL=(systemctl "$HAVEN_BACKUP_SYSTEMCTL_SCOPE")
JOURNAL_SCOPE="$HAVEN_BACKUP_JOURNAL_SCOPE"
BACKUP_CONF="$HAVEN_BACKUP_CRED_DIR"
# The system units keep their state (restore-test-result, forget-result and any
# .restore-test-* scratch copy) in StateDirectory=haven-backup, which is NOT the
# HAVEN_WORK_DIR that bootstrap sets (/var/lib/haven/work). Read the units'
# directory in system mode; user mode keeps HAVEN_WORK_DIR.
if [[ "$BACKUP_MODE" == "system" ]]; then
  BACKUP_STATE_DIR="${HAVEN_BACKUP_STATE_DIR:-/var/lib/haven-backup}"
else
  BACKUP_STATE_DIR="$HAVEN_WORK_DIR"
fi
if [[ -f "${BACKUP_CONF}/r2.env" && -f "${BACKUP_CONF}/repo-password" ]]; then
  pass "Backup credentials present"

  for f in "${BACKUP_CONF}/r2.env" "${BACKUP_CONF}/repo-password"; do
    P="$(stat -c '%a' "$f" 2>/dev/null)"
    if [[ "$P" == "600" ]]; then
      pass "$(basename "$f") permissions correct"
    else
      fail "$(basename "$f") permissions are ${P}, expected 600" "Fix: chmod 600 ${f}"
    fi
  done

  if command -v systemctl >/dev/null 2>&1; then
    if "${TIMER_SYSTEMCTL[@]}" is-active "$BACKUP_TIMER_UNIT" >/dev/null 2>&1; then
      NEXT="$("${TIMER_SYSTEMCTL[@]}" list-timers "$BACKUP_TIMER_UNIT" --no-pager 2>/dev/null | awk 'NR==2 {print $1, $2}')"
      pass "Nightly backup timer active${NEXT:+ (next: ${NEXT})}"
    else
      fail "Backup timer is not active" \
           "Enable it: ${TIMER_SYSTEMCTL[*]} enable --now ${BACKUP_TIMER_UNIT}"
    fi

    # The integrity check and (system mode) the weekly restore test only help if
    # their timers run: a silent timer leaves no result to warn about.
    if "${TIMER_SYSTEMCTL[@]}" is-active "$HAVEN_BACKUP_CHECK_TIMER_UNIT" >/dev/null 2>&1; then
      pass "Integrity-check timer active"
    else
      warn "The backup integrity-check timer is not active" \
           "Enable it: ${TIMER_SYSTEMCTL[*]} enable --now ${HAVEN_BACKUP_CHECK_TIMER_UNIT}"
    fi
    if [[ "$BACKUP_MODE" == "system" ]]; then
      if "${TIMER_SYSTEMCTL[@]}" is-active haven-backup-restore-test.timer >/dev/null 2>&1; then
        pass "Weekly restore-test timer active"
      else
        warn "The weekly restore-test timer is not active" \
             "Enable it: ${TIMER_SYSTEMCTL[*]} enable --now haven-backup-restore-test.timer"
      fi
    fi

    # In user mode, without linger, user timers do not run when you are logged
    # out -- which means the nightly backup silently never happens. System mode
    # units run regardless of login, so this check applies to user mode only.
    if [[ "$BACKUP_MODE" != "system" ]] && command -v loginctl >/dev/null 2>&1; then
      if loginctl show-user "$USER" 2>/dev/null | grep 'Linger=yes' >/dev/null; then
        pass "Linger enabled (backups run while logged out)"
      else
        fail "Linger is NOT enabled - backups will not run when you log out" \
             "Fix: sudo loginctl enable-linger $USER"
      fi
    fi
  fi

  # --- How old is the last successful backup? -------------------------------
  if [[ -f "$BACKUP_LOG" ]]; then
    LAST="$(grep 'event=backup_success' "$BACKUP_LOG" 2>/dev/null | tail -1 | grep -o 'ts=[^ ]*' | cut -d= -f2)"
    if [[ -n "$LAST" ]]; then
      LAST_EPOCH="$(date -d "$LAST" +%s 2>/dev/null || echo 0)"
      if (( LAST_EPOCH > 0 )); then
        AGE_H=$(( ( $(date +%s) - LAST_EPOCH ) / 3600 ))
        if (( AGE_H <= 36 )); then
          pass "Last successful backup ${AGE_H}h ago"
        elif (( AGE_H <= 168 )); then
          warn "Last successful backup was ${AGE_H}h ago" \
               "Expected nightly. Check: journalctl ${JOURNAL_SCOPE} -u ${BACKUP_SERVICE_NAME} -n 50"
        else
          fail "Last successful backup was ${AGE_H}h ago (over a week)" \
               "Backups are not running. Run ./backup/backup.sh manually to see the error."
        fi
      fi
    else
      warn "No successful backup recorded yet" "Run one now: ./backup/backup.sh"
    fi

    # Count failures and incomplete runs SINCE THE LAST successful backup.
    # Counting the whole file made these numbers only ever grow, even after a
    # clean run; a success must reset them. Severity stays warn.
    #
    # A failed RUN writes TWO backup_failed lines (die() logs the event, the
    # ERR trap calls die again), so count DISTINCT ts= values -- runs -- not
    # matching lines. A matching line with no ts= is still one run.
    SINCE_LAST="$(awk '/event=backup_success/{buf=""} {buf=buf $0 "\n"} END{printf "%s", buf}' "$BACKUP_LOG" 2>/dev/null || true)"
    RECENT_FAIL="$(printf '%s' "$SINCE_LAST" \
      | grep 'event=backup_failed\|event=check_failed' 2>/dev/null \
      | awk '{ if (match($0, /ts=[^ ]+/)) print substr($0, RSTART, RLENGTH); else print $0 }' \
      | sort -u | wc -l || true)"
    RECENT_INCOMPLETE="$(printf '%s' "$SINCE_LAST" | grep -c 'event=backup_incomplete' 2>/dev/null || true)"
    RECENT_FAIL="${RECENT_FAIL:-0}"
    RECENT_FAIL="${RECENT_FAIL//[[:space:]]/}"
    RECENT_INCOMPLETE="${RECENT_INCOMPLETE:-0}"
    if (( RECENT_FAIL > 0 )); then
      warn "${RECENT_FAIL} backup failure(s) since the last successful backup" \
           "Review: grep 'event=backup_failed' \"\$BACKUP_LOG\" | tail -5"
    fi
    if (( RECENT_INCOMPLETE > 0 )); then
      warn "${RECENT_INCOMPLETE} incomplete backup run(s) since the last successful backup" \
           "An incomplete run missed durable state. Review: grep 'event=backup_incomplete' \"\$BACKUP_LOG\" | tail -5"
    fi

    # The integrity check is judged by its own last result. A later nightly
    # backup_success does not make a failed check go away (#560): the warning
    # stays until a later check_success.
    CHECK_LAST="$(grep -E 'event=check_(failed|success)( |$)' "$BACKUP_LOG" 2>/dev/null | tail -1 || true)"
    if [[ "$CHECK_LAST" == *"event=check_failed"* ]]; then
      CHECK_TS="$(grep -o 'ts=[^ ]*' <<< "$CHECK_LAST" | head -1 | cut -d= -f2 || true)"
      warn "The last repository integrity check FAILED (${CHECK_TS:-unknown time})" \
           "Do not trust these backups until it passes. Review: grep 'event=check_' \"\$BACKUP_LOG\" | tail -5; then run ./backup/backup.sh --check"
    elif [[ -z "$CHECK_LAST" ]]; then
      info "No integrity check result recorded yet."
    fi

    # Retention: a failed prune leaves the repository growing. The last
    # retention event decides.
    RET_LAST="$(grep -E 'event=retention_(applied|failed)( |$)' "$BACKUP_LOG" 2>/dev/null | tail -1 || true)"
    if [[ "$RET_LAST" == *"event=retention_failed"* ]]; then
      RET_TS="$(grep -o 'ts=[^ ]*' <<< "$RET_LAST" | head -1 | cut -d= -f2 || true)"
      warn "The last backup retention step FAILED (${RET_TS:-unknown time}); old snapshots are not being pruned" \
           "The backup itself is safe. Review: grep 'event=retention_' \"\$BACKUP_LOG\" | tail -5"
    fi
  fi

  # --- Last "remove a persona from backups" result (#507) -------------------
  # Reads only the fixed-format result file backup-forget-persona.sh writes (no
  # credential, URL, path or restic output). Absent = never requested. Every
  # field is matched against a fixed word list before it is shown.
  FORGET_RESULT="${BACKUP_STATE_DIR}/forget-result"
  if [[ -f "$FORGET_RESULT" && ! -L "$FORGET_RESULT" ]]; then
    F_TIME="$(sed -n '1s/^time=\([0-9TZ:-]*\) .*/\1/p' "$FORGET_RESULT" 2>/dev/null | head -c 20)"
    F_REMOVED="$(grep -c '^persona=[a-z0-9-]* status=removed reason=' "$FORGET_RESULT" 2>/dev/null || true)"
    F_BLOCKED="$(grep -c '^persona=[a-z0-9-]* status=blocked_object_lock reason=' "$FORGET_RESULT" 2>/dev/null || true)"
    F_BUSY="$(grep -c '^persona=[a-z0-9-]* status=busy reason=' "$FORGET_RESULT" 2>/dev/null || true)"
    F_FAILED="$(grep -c '^\(persona=[a-z0-9-]*\|request=refused\) status=failed reason=' "$FORGET_RESULT" 2>/dev/null || true)"
    F_SUMMARY="${F_REMOVED:-0} removed, ${F_BLOCKED:-0} blocked by Object Lock, ${F_BUSY:-0} busy, ${F_FAILED:-0} failed"
    if (( ${F_BLOCKED:-0} > 0 )); then
      warn "Last backup removal (${F_TIME:-unknown time}): ${F_SUMMARY}" \
           "The data stays in R2 until its Object Lock expires. Run the persona guide's 'Remove an archived persona from backups' steps from the trusted retention machine."
    elif (( ${F_FAILED:-0} > 0 || ${F_BUSY:-0} > 0 )); then
      warn "Last backup removal (${F_TIME:-unknown time}): ${F_SUMMARY}" \
           "Nothing was lost. Request it again, or see: journalctl -u haven-backup-forget.service -n 20"
    else
      pass "Last backup removal (${F_TIME:-unknown time}): ${F_SUMMARY}"
    fi
  fi

  # --- Last weekly restore test (#523) ---------------------------------------
  # Reads only the fixed-format result restore.sh --scheduled writes (no
  # credential, path or restic output); every field is matched against a fixed
  # pattern before it is shown. Absent = no weekly test has run yet.
  RT_FILE="${BACKUP_STATE_DIR}/restore-test-result"
  RT_LEFT="$(find "${BACKUP_STATE_DIR}" -maxdepth 1 -name '.restore-test-*' -print -quit 2>/dev/null || true)"
  RT_RUNNING=0
  if systemctl "${HAVEN_BACKUP_SYSTEMCTL_SCOPE:---system}" is-active --quiet haven-backup-restore-test.service 2>/dev/null; then RT_RUNNING=1; fi
  if [[ -f "$RT_FILE" && ! -L "$RT_FILE" ]]; then
    RT_TIME="$(sed -n '1s/^time=\([0-9TZ:-]*\) .*/\1/p' "$RT_FILE" 2>/dev/null | head -c 20)"
    RT_STATUS="$(sed -n '1s/.* status=\(success\|failed\) reason=.*/\1/p' "$RT_FILE" 2>/dev/null | head -c 10)"
    RT_REASON="$(sed -n '1s/.* reason=\([a-z0-9_]*\)$/\1/p' "$RT_FILE" 2>/dev/null | head -c 40)"
    RT_DB="$(sed -n '2s/.* databases_passed=\([0-9]*\) .*/\1/p' "$RT_FILE" 2>/dev/null | head -c 9)"
    RT_DBN="$(sed -n '2s/.* databases_checked=\([0-9]*\) .*/\1/p' "$RT_FILE" 2>/dev/null | head -c 9)"
    RT_REMOVED="$(sed -n '2s/.* scratch_removed=\(yes\|no\)$/\1/p' "$RT_FILE" 2>/dev/null | head -c 3)"
    RT_EPOCH="$(date -d "${RT_TIME:-@0}" +%s 2>/dev/null || echo 0)"
    RT_SUMMARY="${RT_TIME:-unknown time}: ${RT_STATUS:-unknown}, ${RT_DB:-0}/${RT_DBN:-0} database(s) passed, scratch removed: ${RT_REMOVED:-unknown}"
    if [[ "$RT_REMOVED" != yes ]]; then
      fail "Last weekly restore test (${RT_SUMMARY}) did not remove its scratch copy" \
           "Remove it: sudo /opt/haven/backup/restore.sh --clean-scratch (persona data is never restored into it)."
    elif [[ "$RT_STATUS" != success ]]; then
      warn "Last weekly restore test FAILED (${RT_SUMMARY}; reason: ${RT_REASON:-unknown})" \
           "See: journalctl -u haven-backup-restore-test.service -n 30"
    elif (( RT_EPOCH == 0 || $(date +%s) - RT_EPOCH > 8 * 86400 )); then
      warn "Last weekly restore test is older than 8 days (${RT_SUMMARY})" \
           "Check: systemctl list-timers 'haven-backup*'; journalctl -u haven-backup-restore-test.service -n 30"
    else
      pass "Last weekly restore test (${RT_SUMMARY})"
    fi
  elif [[ "$BACKUP_MODE" == "system" ]]; then
    # Say so: silence here looked the same as "all good".
    info "No weekly restore test result yet (the first run is scheduled weekly)."
  fi
  if [[ -n "$RT_LEFT" ]] && (( ! RT_RUNNING )); then
    fail "A restore-test scratch copy is still on disk" \
         "Remove it: sudo /opt/haven/backup/restore.sh --clean-scratch"
  fi

  # Encrypted backup staging (#561, ADR-0011). The capture stages persona plaintext
  # under an fscrypt directory with a throwaway key, and haven-backup-cleanup.service
  # crypto-erases it. Report a directory left over with no backup unit active, and a
  # plain one on a host with persona encryption on (encrypted personas would then be
  # skipped). Reads only the directory's own attributes; it never opens it or a key.
  ST_DIR="${BACKUP_STATE_DIR}/.backup-staging"
  if [[ "$BACKUP_MODE" == "system" ]] && { [[ -e "$ST_DIR" ]] || [[ -L "$ST_DIR" ]]; }; then
    ST_MARKER=/etc/haven/persona-encryption
    ST_OWNER=0
    if [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 && -n "${HAVEN_PERSONA_ENCRYPTION:-}" ]]; then
      ST_MARKER="$HAVEN_PERSONA_ENCRYPTION"
      ST_OWNER="$(id -u)"
    fi
    ST_ENCRYPTION_ON=0
    ST_CAN_READ=0
    if (( EUID == 0 )) || [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 ]]; then ST_CAN_READ=1; fi
    if [[ -f "$ST_MARKER" && ! -L "$ST_MARKER" && "$(stat -c %u -- "$ST_MARKER" 2>/dev/null)" == "$ST_OWNER" ]]; then
      ST_ENCRYPTION_ON=1
    fi
    # Active, activating (also waiting to retry) or unreadable counts as running.
    ST_IDLE=1
    for ST_UNIT in haven-backup-capture.service haven-backup-upload.service haven-backup-cleanup.service; do
      case "$(systemctl "${HAVEN_BACKUP_SYSTEMCTL_SCOPE:---system}" show -p ActiveState --value "$ST_UNIT" 2>/dev/null)" in
        inactive|failed) ;;
        *) ST_IDLE=0 ;;
      esac
    done
    ST_FLAGS="$(lsattr -d -- "$ST_DIR" 2>/dev/null | awk '{print $1}' | head -n1 || true)"
    if [[ -L "$ST_DIR" || ! -d "$ST_DIR" ]]; then
      ST_FLAGS=""
    fi
    if (( ST_IDLE )); then
      warn "A backup staging directory is left over and no backup unit is active" \
           "It holds staged data. Clear it: sudo systemctl start haven-backup-cleanup.service (the next capture also clears it)."
    fi
    if (( ST_ENCRYPTION_ON && ST_CAN_READ )) && [[ "$ST_FLAGS" != *E* ]]; then
      warn "The backup staging directory is not encrypted although persona encryption is on" \
           "Encrypted personas are not captured into it. Check: findmnt -no SOURCE,FSTYPE -T ${BACKUP_STATE_DIR} matches /var/lib/haven (ext4 with encrypt); journalctl -u haven-backup-capture.service -n 30"
    fi
  fi

  # The cleanup unit's own result and the key record it should have removed (#575).
  # A failed cleanup leaves the throwaway key loaded and its record behind even when
  # the staging directory is already gone, so the directory check above says nothing.
  # The record directory is root:haven-backup 2750: without root the record is
  # simply not visible, and then only the unit state is reported.
  if [[ "$BACKUP_MODE" == "system" ]]; then
    CL_UNIT=haven-backup-cleanup.service
    CL_RECORD=/run/haven-backup-control/staging
    if [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 && -n "${HAVEN_BACKUP_CONTROL_DIR:-}" ]]; then
      CL_RECORD="${HAVEN_BACKUP_CONTROL_DIR}/staging"
    fi
    CL_STATE="$(systemctl "${HAVEN_BACKUP_SYSTEMCTL_SCOPE:---system}" show -p ActiveState --value "$CL_UNIT" 2>/dev/null || true)"
    CL_IDLE=1
    for CL_U in haven-backup-capture.service haven-backup-upload.service "$CL_UNIT"; do
      case "$(systemctl "${HAVEN_BACKUP_SYSTEMCTL_SCOPE:---system}" show -p ActiveState --value "$CL_U" 2>/dev/null)" in
        inactive|failed) ;;
        *) CL_IDLE=0 ;;
      esac
    done
    if [[ "$CL_STATE" == failed ]]; then
      warn "haven-backup-cleanup.service failed: the staging key may still be loaded" \
           "Read: sudo journalctl -u haven-backup-cleanup.service -n 30. Retry: sudo systemctl reset-failed haven-backup-cleanup.service && sudo systemctl start haven-backup-cleanup.service (the next capture also clears it)."
    elif (( CL_IDLE )) && [[ -e "$CL_RECORD" || -L "$CL_RECORD" ]]; then
      warn "A backup staging key record outlives its run and no backup unit is active" \
           "The key may still be loaded. Clear it: sudo systemctl start haven-backup-cleanup.service (the next capture also clears it)."
    fi
  fi

  if (( ! NO_CLOUD )); then
    # RESTIC_PASSWORD_FILE is resolved here with backup.sh's precedence (a
    # CREDENTIALS_DIRECTORY from systemd wins, else ${BACKUP_CONF}) so all three
    # backup scripts share one canonical order. doctor.sh is a manual read-only
    # tool, never a systemd unit, so the CREDENTIALS_DIRECTORY branch is
    # defensive only: the ${BACKUP_CONF} fallback is what actually runs.
    # shellcheck disable=SC2016
    PW_FILE="$(
      timeout 30 bash -c '
        set -a; while IFS= read -r l; do
          [[ "$l" =~ ^[[:space:]]*[#] ]] && continue
          [[ "$l" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]] && printf -v "${BASH_REMATCH[1]}" "%s" "${BASH_REMATCH[2]}" && export "${BASH_REMATCH[1]}"
        done < "$1"; set +a
        if [[ -n "${CREDENTIALS_DIRECTORY:-}" ]]; then
          RESTIC_PW_FILE="${CREDENTIALS_DIRECTORY}/repo-password"
        else
          RESTIC_PW_FILE="$2/repo-password"
        fi
        [[ -r "$RESTIC_PW_FILE" ]] || { printf "%s" "$RESTIC_PW_FILE"; exit 3; }
        export RESTIC_PASSWORD_FILE="$RESTIC_PW_FILE"
        out="$(restic snapshots --json --tag haven,complete:true 2>/dev/null)" || exit 4
        newest=0
        while IFS= read -r t; do
          e="$(date -d "$t" +%s 2>/dev/null || echo 0)"
          (( e > newest )) && newest="$e"
        done < <(grep -oE "\"time\":\"[^\"]+\"" <<< "$out" | sed -E "s/.*:\"(.*)\"/\1/")
        printf "%s" "$newest"' _ "${BACKUP_CONF}/r2.env" "${BACKUP_CONF}"
    )"
    PROBE_RC=$?
    if (( PROBE_RC == 0 )); then
      # An empty repository answers the probe too. Reachable is not enough: a
      # recent complete:true snapshot must exist. The nightly threshold (36 h)
      # is the one used for the log above. Warn-only.
      PROBE_NEWEST="${PW_FILE//[^0-9]/}"
      if (( ${PROBE_NEWEST:-0} == 0 )); then
        warn "Backup repository reachable, but it holds no complete snapshot" \
             "Run one now and check it: ./backup/backup.sh; restic snapshots --tag haven,complete:true"
      else
        PROBE_AGE_H=$(( ( $(date +%s) - PROBE_NEWEST ) / 3600 ))
        if (( PROBE_AGE_H <= 36 )); then
          pass "Backup repository reachable; newest complete snapshot ${PROBE_AGE_H}h old"
        else
          warn "Backup repository reachable, but its newest complete snapshot is ${PROBE_AGE_H}h old" \
               "Expected nightly. Check: journalctl ${JOURNAL_SCOPE} -u ${BACKUP_SERVICE_NAME} -n 50"
        fi
      fi
    elif (( PROBE_RC == 3 )); then
      warn "Backup repository password file is missing or unreadable: ${PW_FILE}" \
           "Fix: check ${BACKUP_CONF}/repo-password permissions"
    else
      warn "Could not reach the backup repository" \
           "Check network and R2 credentials: ./backup/backup.sh --dry-run"
    fi
  fi
else
  warn "Backups are not configured" \
       "Set them up by re-running ./install.sh - this is your only protection against a failed disk."
fi

# ---------------------------------------------------------------------------
# 7b. Declared personas
#
# Report only discrepancies an operator can act on: identity/storage that fails
# the provisioner check, an enabled app that is not running, and declared data
# that the newest backup capture did not cover. Nothing is reported when no
# persona is declared, and a declaration newer than the last capture waits for
# the next backup instead of warning.
# ---------------------------------------------------------------------------
PERSONA_DECLARATIONS="${HAVEN_PERSONA_DECLARATIONS:-/etc/haven/personas}"
shopt -s nullglob
PERSONA_FILES=("$PERSONA_DECLARATIONS"/*.env)
shopt -u nullglob
if (( ${#PERSONA_FILES[@]} )); then
  section "Personas"
  # The capture that belongs to the LATEST run. A run is the capture events
  # followed by its terminal event (backup_success, backup_incomplete or
  # backup_failed; a failed run writes the last one twice). A persona_capture
  # written before an earlier run's terminal event is not the latest run's, and
  # one written after the last terminal event belongs to a run still in progress.
  PERSONA_CAPTURE=""
  LAST_RUN_TS=""
  if [[ -r "$BACKUP_LOG" ]]; then
    PERSONA_CAPTURE="$(awk '
      /event=persona_capture / { cap = $0; prevterm = 0; next }
      /event=(backup_success|backup_incomplete|backup_failed)( |$)/ {
        if (!prevterm) latest = cap
        cap = ""; prevterm = 1; next }
      /event=/ { prevterm = 0 }
      END { print latest }' "$BACKUP_LOG" 2>/dev/null || true)"
    LAST_RUN_TS="$(grep -E 'event=(backup_success|backup_incomplete)( |$)' "$BACKUP_LOG" 2>/dev/null | tail -1 | grep -o 'ts=[^ ]*' | cut -d= -f2 || true)"
  fi
  PC_TS="$(grep -o 'ts=[^ ]*' <<< "$PERSONA_CAPTURE" | cut -d= -f2 || true)"
  PC_STATUS="$(grep -o 'status=[a-z]*' <<< "$PERSONA_CAPTURE" | cut -d= -f2 || true)"
  PC_LIST=",$(grep -o 'personas=[a-z0-9,-]*' <<< "$PERSONA_CAPTURE" | cut -d= -f2 || true),"
  PC_SKIPPED=",$(grep -o 'skipped=[a-z0-9:,-]*' <<< "$PERSONA_CAPTURE" | cut -d= -f2 || true),"
  PC_CONSISTENCY="$(grep -o 'consistency=[a-z]*' <<< "$PERSONA_CAPTURE" | cut -d= -f2 || true)"
  LAST_RUN_EPOCH="$(date -d "${LAST_RUN_TS:-@0}" +%s 2>/dev/null || echo 0)"
  if [[ "$PC_CONSISTENCY" == online ]]; then
    warn "Persona data was captured while its apps were running (consistency=online, ${PC_TS})" \
         "The pause did not complete, so open databases came from SQLite's online backup. Review: journalctl -u haven-backup-capture.service -n 30"
  fi

  # Does the latest backup run cover persona $1 (declaration file $2)? A
  # declaration newer than the last completed run only waits for the next run;
  # after that, a persona missing from the run's capture is a warning.
  persona_coverage() {
    local pn="$1" pf="$2" decl_epoch skip_reason
    decl_epoch="$(stat -c %Y -- "$pf" 2>/dev/null || echo 0)"
    if (( LAST_RUN_EPOCH == 0 )) || (( decl_epoch > LAST_RUN_EPOCH )); then
      info "Persona ${pn} is not yet in a backup capture; the next backup includes it."
    elif [[ -z "$PERSONA_CAPTURE" ]]; then
      warn "Persona ${pn} data was not in the latest backup capture (the latest run recorded no persona capture)" \
           "Persona storage is captured by the system-mode backup. Review: grep 'event=persona_' \"\$BACKUP_LOG\" | tail -5"
    elif skip_reason="$(grep -oE "(^|,)${pn}:[a-z]+" <<< "$PC_SKIPPED" | head -1 | cut -d: -f2)" && [[ -n "$skip_reason" ]]; then
      warn "Persona ${pn} data was skipped by the latest backup capture (${PC_TS}): ${skip_reason}" \
           "A locked or unverifiable encrypted persona, or one with no encrypted staging to copy into, is not captured. Check: systemctl status haven-persona-keys; journalctl -u haven-backup-capture.service -n 30"
    elif [[ "$PC_LIST" != *",${pn},"* ]]; then
      warn "Persona ${pn} data was not in the latest backup capture (${PC_TS})" \
           "Persona storage is captured by the system-mode backup. Review: grep 'event=persona_capture' \"\$BACKUP_LOG\" | tail -3"
    elif [[ "$PC_STATUS" != complete ]]; then
      warn "Latest persona backup capture was ${PC_STATUS:-unknown} (${PC_TS})" \
           "Review: grep 'event=persona_capture' \"\$BACKUP_LOG\" | tail -3"
    else
      pass "Persona ${pn} data included in the latest backup capture"
    fi
  }

  # Read-only: reuses persona-firewall.py's own verification (its policy and
  # verify()) against the live rules. Nothing is created, changed or removed.
  persona_firewall_check() {
    local pn="$1" pf="$2" papps="$3" ident uid internet routes slot port fw_out fw_rc setting
    local -a rargs=()
    if ! ident="$("$SCRIPT_DIR/scripts/provision-persona.sh" --declaration --check < "$pf" 2>/dev/null)" ||
       [[ ! "$ident" =~ ^persona=[a-z][a-z0-9-]*\ uid=([1-9][0-9][0-9])\ gid=[1-9][0-9][0-9]\ apps=[a-z][a-z0-9,-]*(\ internet=(true|false|lan|tailscale))?\ data_dir=/.+$ ]]; then
      info "Persona ${pn}: firewall not checked (identity could not be verified)."
      return 0
    fi
    uid="${BASH_REMATCH[1]}"; internet="${BASH_REMATCH[3]:-true}"
    if ! routes="$(env -i PATH="$PATH" python3 -IB "$SCRIPT_DIR/scripts/persona-app-check.py" --routes "$papps" "$uid" 2>/dev/null)"; then
      info "Persona ${pn}: firewall not checked (app routes could not be read)."
      return 0
    fi
    while read -r _ _ slot _ port; do
      [[ -n "${slot:-}" ]] && rargs+=("${slot}:${port}")
    done <<< "$routes"
    (( ${#rargs[@]} == 0 )) || rargs=("$uid" "${rargs[@]}")
    fw_rc=0
    fw_out="$(env -i PATH="$PATH" python3 -B "$SCRIPT_DIR/scripts/persona-firewall.py" --check \
      "haven-persona-${pn}" "$internet" ${rargs[@]+"${rargs[@]}"} 2>/dev/null)" || fw_rc=$?
    if (( fw_rc == 0 )) && [[ "$fw_out" == verified ]]; then
      case "$internet" in
        lan) setting="LAN only" ;; tailscale) setting="Tailscale only" ;;
        false) setting="Off" ;; *) setting="Internet" ;;
      esac
      pass "Persona ${pn} network and firewall rules verified (network setting: ${setting})"
    elif (( fw_rc == 1 )) && [[ "$fw_out" =~ ^mismatch:\ ([a-z0-9,-]+)$ ]]; then
      warn "Persona ${pn} firewall differs from its policy: ${BASH_REMATCH[1]}" \
           "Re-apply it: sudo ${SCRIPT_DIR}/scripts/persona-hermes.sh reconcile < ${pf}"
    else
      info "Persona ${pn}: firewall could not be verified."
    fi
  }

  for PF in "${PERSONA_FILES[@]}"; do
    PN="$(basename "$PF" .env)"
    if [[ ! -r "$PF" ]]; then
      # A root-owned 0600 declaration (ADR-0009). Its app list is unknown here,
      # so report the running containers from the file name alone: information
      # only, never a warning or failure.
      if PRUNNING="$(docker ps --filter "label=com.docker.compose.project=haven-persona-${PN}" \
           --filter status=running --format '{{.Label "com.docker.compose.service"}}' 2>/dev/null)"; then
        PRUNNING="$(sort -u <<< "$PRUNNING" | grep -E '^[A-Za-z0-9._-]+$' | paste -sd, - || true)"
        info "Persona ${PN} apps running: ${PRUNNING:-none}. Declaration not readable by this account; run doctor as root to compare with the declared apps and check identity, storage and backup coverage."
      else
        info "Persona ${PN}: declaration and Docker are not readable by this account; run doctor as root."
      fi
      continue
    fi
    PAPPS="$(sed -n '2s/^PERSONA_APPS=//p' "$PF")"
    if [[ -z "$PAPPS" ]]; then
      info "Persona ${PN} is disabled; its storage is retained."
      # Its storage is still captured, so its coverage is still checked.
      persona_coverage "$PN" "$PF"
      continue
    fi
    if (( EUID == 0 )); then
      if "$SCRIPT_DIR/scripts/provision-persona.sh" --declaration --check < "$PF" >/dev/null 2>&1; then
        pass "Persona ${PN} identity and storage verified"
      else
        fail "Persona ${PN} failed its identity and storage check" \
             "Review: sudo ${SCRIPT_DIR}/scripts/provision-persona.sh --declaration --check < ${PF}"
      fi
    else
      info "Persona ${PN}: run doctor as root to verify identity and storage."
    fi
    if PRUNNING="$(docker ps --filter "label=com.docker.compose.project=haven-persona-${PN}" \
         --filter status=running --format '{{.Label "com.docker.compose.service"}}' 2>/dev/null)"; then
      # A running app can still be unhealthy, and a restarting one is not
      # "running": ask for the status text once and name those apps.
      PSTATUS="$(docker ps --filter "label=com.docker.compose.project=haven-persona-${PN}" \
         --format '{{.Label "com.docker.compose.service"}} {{.Status}}' 2>/dev/null || true)"
      PBAD="$(grep -E '\(unhealthy\)|Restarting' <<< "$PSTATUS" | awk '{print $1}' \
         | grep -E '^[A-Za-z0-9._-]+$' | sort -u | paste -sd, - || true)"
      PMISSING=()
      IFS=, read -r -a PAPP_LIST <<< "$PAPPS"
      for PA in "${PAPP_LIST[@]}"; do
        grep -qxF -- "$PA" <<< "$PRUNNING" || [[ ",${PBAD}," == *",${PA},"* ]] || PMISSING+=("$PA")
      done
      if [[ -n "$PBAD" ]]; then
        warn "Persona ${PN} apps unhealthy or restarting: ${PBAD}" \
             "Check: docker ps --filter label=com.docker.compose.project=haven-persona-${PN}; then docker logs <container>"
      fi
      if (( ${#PMISSING[@]} )); then
        warn "Persona ${PN} apps not running: ${PMISSING[*]}" \
             "Persona apps stay stopped after a host restart. Start them: sudo ${SCRIPT_DIR}/scripts/persona-hermes.sh reconcile < ${PF}"
      elif [[ -z "$PBAD" ]]; then
        pass "Persona ${PN} apps running: ${PAPPS}"
      fi
    else
      info "Persona ${PN}: Docker is not readable by this account; app state not checked."
    fi
    if (( EUID == 0 )) || [[ "${DOCTOR_PERSONA_FIREWALL_TEST:-}" == 1 ]]; then
      persona_firewall_check "$PN" "$PF" "$PAPPS"
    fi
    persona_coverage "$PN" "$PF"
  done

  # ADR-0011: encryption state per declared persona. Only fixed state words are
  # printed, never key material. The root key tool does the reading; without
  # root the state is not checked. Without the host marker every persona is
  # unencrypted, information only.
  PE_MARKER=/etc/haven/persona-encryption
  PE_TOOL=("$SCRIPT_DIR/scripts/persona-keys.py")
  if [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 && -n "${HAVEN_PERSONA_ENCRYPTION:-}" ]]; then
    PE_MARKER="$HAVEN_PERSONA_ENCRYPTION"
  fi
  PE_OWNER=0
  [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 ]] && PE_OWNER="$(id -u)"
  PE_ROOT=0
  if (( EUID == 0 )) || [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 ]]; then PE_ROOT=1; fi
  PE_MARKED=0
  if [[ -e "$PE_MARKER" || -L "$PE_MARKER" ]]; then
    if [[ -f "$PE_MARKER" && ! -L "$PE_MARKER" && "$(stat -c %u -- "$PE_MARKER" 2>/dev/null)" == "$PE_OWNER" ]]; then
      PE_MARKED=1
    else
      fail "The persona encryption marker is not a root-owned regular file" \
           "Review ${PE_MARKER}. Provisioning refuses to run until it is fixed."
    fi
  fi
  if (( PE_MARKED )); then
    if (( PE_ROOT )); then
      if [[ "$(python3 -IB "${PE_TOOL[@]}" device 2>/dev/null)" == programmed ]]; then
        pass "Persona encryption device key is programmed"
      else
        fail "Persona encryption is on but the Pi device key is missing or not programmed" \
             "Encrypted personas cannot unlock. Programming the OTP key is an owner host step (ADR-0011)."
      fi
    else
      info "Persona encryption: run doctor as root to check the device key."
    fi
    for PE_UNIT in haven-persona-keys.service haven-persona-start.service; do
      if systemctl is-enabled "$PE_UNIT" >/dev/null 2>&1; then
        pass "${PE_UNIT} is enabled"
      else
        fail "${PE_UNIT} is not enabled" \
             "Encrypted personas will not unlock and start after a reboot. Re-run ./install.sh as root."
      fi
    done
  fi
  PE_ANY_ENC=0
  for PF in "${PERSONA_FILES[@]}"; do
    PN="$(basename "$PF" .env)"
    PE_DIR="${HAVEN_DATA_DIR}/${PN}_data"
    if [[ ! "$PN" =~ ^[a-z][a-z0-9-]{0,25}$ ]]; then
      continue
    fi
    # A leftover from persona-encrypt.sh. Diagnostic only: nothing is read from
    # inside it, followed or removed, so no file name or content can be printed.
    PE_ASIDE="${HAVEN_DATA_DIR}/${PN}_data.plaintext"
    if [[ -L "$PE_ASIDE" || ( -e "$PE_ASIDE" && ! -d "$PE_ASIDE" ) ]]; then
      warn "Persona ${PN} has a leftover plaintext path that is not a plain directory" \
           "Review it as the owner. Doctor does not read or remove it."
    elif [[ -d "$PE_ASIDE" ]]; then
      warn "Persona ${PN} has a leftover plaintext directory from its encryption migration" \
           "After confirming the persona works, remove it (overwrite, remove, fstrim) as root: sudo ${SCRIPT_DIR}/scripts/persona-encrypt.sh ${PN} --remove-plaintext"
    fi
    if [[ ! -d "$PE_DIR" ]]; then
      info "Persona ${PN}: no data directory yet; encryption state not checked."
    elif (( ! PE_ROOT )); then
      info "Persona ${PN}: run doctor as root to check encryption."
    else
      PE_RC=0
      PE_STATE="$(python3 -IB "${PE_TOOL[@]}" status "$PN" "$PE_DIR" 2>/dev/null)" || PE_RC=$?
      case "${PE_RC}:${PE_STATE}" in
        0:unencrypted)
          if (( PE_MARKED )); then
            info "Persona ${PN} is unencrypted (an existing persona; migration to encryption is opt-in)."
          else
            info "Persona ${PN} is unencrypted."
          fi ;;
        0:encrypted) pass "Persona ${PN} is encrypted and its key is present"; PE_ANY_ENC=1 ;;
        3:locked)
          PE_ANY_ENC=1
          fail "Persona ${PN} is encrypted and locked: its key is not present" \
               "Its apps are refused until it unlocks. Check: systemctl status haven-persona-keys" ;;
        *)
          fail "Persona ${PN} encryption state is inconsistent or could not be verified" \
               "A key file without a policy, a policy without a key file, or an unsafe key store. Run as root: python3 -IB ${SCRIPT_DIR}/scripts/persona-keys.py status ${PN} ${PE_DIR}" ;;
      esac
    fi
  done
  if (( PE_ANY_ENC )); then
    info "Encrypted personas: plaintext written before a migration may survive in flash storage (wear levelling). Only the key protects data written after it."
  fi
  unset PE_ANY_ENC PE_ASIDE PE_OWNER PE_MARKER PE_TOOL PE_ROOT PE_MARKED PE_UNIT PE_DIR PE_RC PE_STATE
  unset PERSONA_CAPTURE PC_TS PC_STATUS PC_LIST PC_EPOCH PF PN PAPPS PRUNNING PMISSING PAPP_LIST PA PDECL_EPOCH
fi
HS_PERSONAS=${#PERSONA_FILES[@]}
unset PERSONA_DECLARATIONS PERSONA_FILES

# ADR-0011 readiness. Until the owner creates the host marker, say which steps
# remain, in ADR-0011 order, with fixed words only: never tool output or key
# material. Information only; it changes no pass, warning or failure count.
RD_MARKER=/etc/haven/persona-encryption
if [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 && -n "${HAVEN_PERSONA_ENCRYPTION:-}" ]]; then
  RD_MARKER="$HAVEN_PERSONA_ENCRYPTION"
fi
if [[ ! -e "$RD_MARKER" && ! -L "$RD_MARKER" ]]; then
  section "Persona encryption readiness"
  # #504: encryption is mandatory for every new persona, so no marker means none can be created.
  warn "Persona encryption is not turned on: personas cannot be created until the marker exists" \
       "Finish the encryption host steps listed below (console Encryption page or ADR-0011), then create the persona."
  RD_ROOT=0
  if (( EUID == 0 )) || [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 ]]; then RD_ROOT=1; fi
  RD_TODO=0
  if python3 -I -c 'import cryptography' >/dev/null 2>&1; then
    info "1. python3-cryptography: importable (done)"
  else
    info "1. python3-cryptography: not importable. Run ./install.sh as root; it installs the package."
    RD_TODO=1
  fi
  if (( RD_ROOT )); then
    RD_FS="$(findmnt -no SOURCE,FSTYPE -T "${HAVEN_DATA_DIR}" 2>/dev/null | head -1 || true)"
    RD_SRC="${RD_FS%% *}"; RD_TYPE="${RD_FS##* }"
    RD_FEAT=""
    [[ "$RD_TYPE" == ext4 && -n "$RD_SRC" ]] && RD_FEAT="$(dumpe2fs -h "$RD_SRC" 2>/dev/null | grep -i '^Filesystem features:' || true)"
    if grep -qw encrypt <<< "$RD_FEAT"; then
      info "2. Data filesystem: ext4 with the encrypt feature (done)"
    else
      info "2. Data filesystem: not ext4 with the encrypt feature. Owner host step: tune2fs -O encrypt on the unmounted data filesystem (ADR-0011). No script runs it."
      RD_TODO=1
    fi
    if [[ "$(python3 -IB "$SCRIPT_DIR/scripts/persona-keys.py" device 2>/dev/null)" == programmed ]]; then
      info "3. Device key: programmed (done)"
    else
      info "3. Device key: not programmed or not readable. Owner host step: program the Pi 5 OTP key (ADR-0011). It cannot be undone. No script runs it."
      RD_TODO=1
    fi
    unset RD_FS RD_SRC RD_TYPE RD_FEAT
  else
    info "2. Data filesystem: run doctor as root to check it."
    info "3. Device key: run doctor as root to check it."
    RD_TODO=1
  fi
  RD_UNITS=1
  for RD_UNIT in haven-persona-keys.service haven-persona-start.service; do
    systemctl is-enabled "$RD_UNIT" >/dev/null 2>&1 || RD_UNITS=0
  done
  if (( RD_UNITS )); then
    info "4. Boot units: both enabled (done)"
  else
    info "4. Boot units: not both enabled. Run ./install.sh as root."
    RD_TODO=1
  fi
  info "5. Owner checks doctor cannot read: the scratch Pi 5 test, and the backup checks on real hardware (listed on #389)."
  if (( RD_TODO )); then
    info "Not ready: finish steps 1 to 4 above before creating the marker."
  else
    info "Ready: create the marker once the owner checks in step 5 are done: sudo install -m 0644 -o root -g root /dev/null ${RD_MARKER}"
  fi
  unset RD_ROOT RD_TODO RD_UNITS RD_UNIT
fi
unset RD_MARKER

# ---------------------------------------------------------------------------
# 7c. Host storage that can hold persona plaintext (#398, ADR-0011)
#
# fscrypt covers only <persona>_data. Swap on flash and stored core dumps can
# still carry persona memory where crypto-erase on delete does not reach. Only
# shown when a persona is declared. Read-only: nothing here changes the host,
# and no dump or swap content is read. Seams for offline tests (like
# DOCTOR_RESOLV_CONF): DOCTOR_PROC_SWAPS, DOCTOR_CORE_PATTERN,
# DOCTOR_CORE_ULIMIT, DOCTOR_COREDUMP_CONF (a file, plus a sibling .d dir) and
# DOCTOR_COREDUMP_DIR.
# ---------------------------------------------------------------------------
if (( HS_PERSONAS )); then
  section "Persona plaintext outside encrypted storage"
  HS_SWAPS="${DOCTOR_PROC_SWAPS:-/proc/swaps}"
  if [[ ! -r "$HS_SWAPS" ]]; then
    info "Swap: ${HS_SWAPS} is not readable; swap type not checked."
  else
    HS_ZRAM=0; HS_FLASH=0
    while read -r HS_NAME _; do
      [[ -z "$HS_NAME" || "$HS_NAME" == Filename ]] && continue
      if [[ "$HS_NAME" == /dev/zram* ]]; then HS_ZRAM=$((HS_ZRAM + 1)); else HS_FLASH=$((HS_FLASH + 1)); fi
    done < "$HS_SWAPS"
    if (( HS_FLASH )); then
      warn "Swap is active on ${HS_FLASH} device(s) or file(s) that are not zram; persona memory can reach unencrypted flash" \
           "Owner step: swapoff it and remove it from /etc/fstab (and dphys-swapfile: set CONF_SWAPSIZE=0), or use zram only. Doctor changes nothing."
    elif (( HS_ZRAM )); then
      pass "Swap is zram only (memory-backed, not on flash)"
    else
      pass "Swap is off"
    fi
    unset HS_ZRAM HS_FLASH HS_NAME
  fi

  HS_PATTERN="${DOCTOR_CORE_PATTERN:-}"
  [[ -z "$HS_PATTERN" && -r /proc/sys/kernel/core_pattern ]] && HS_PATTERN="$(head -n1 /proc/sys/kernel/core_pattern 2>/dev/null || true)"
  HS_ULIMIT="${DOCTOR_CORE_ULIMIT:-$(ulimit -c 2>/dev/null || echo unknown)}"
  HS_CONF="${DOCTOR_COREDUMP_CONF:-/etc/systemd/coredump.conf}"
  HS_STORAGE=""
  for HS_F in "$HS_CONF" "${HS_CONF}.d"/*.conf; do
    [[ -r "$HS_F" ]] || continue
    HS_V="$(sed -n 's/^[[:space:]]*Storage[[:space:]]*=[[:space:]]*\([A-Za-z]*\).*/\1/p' "$HS_F" 2>/dev/null | tail -n1)"
    [[ -n "$HS_V" ]] && HS_STORAGE="$HS_V"
  done
  if [[ -z "$HS_PATTERN" ]]; then
    info "Core dumps: kernel core_pattern is not readable; not checked."
  elif [[ "$HS_PATTERN" == "|"*systemd-coredump* ]]; then
    case "${HS_STORAGE:-external}" in
      none) pass "Core dumps: systemd-coredump Storage=none (dumps are discarded)" ;;
      *) warn "Core dumps: systemd-coredump can store dumps (Storage=${HS_STORAGE:-external, the default}); a crash can write persona memory to flash" \
              "Owner step: set Storage=none in /etc/systemd/coredump.conf.d/haven.conf and run systemctl daemon-reload. Doctor changes nothing." ;;
    esac
  elif [[ "$HS_PATTERN" == "|/bin/false"* ]]; then
    pass "Core dumps: core_pattern pipes to /bin/false (dumps are discarded)"
  elif [[ "$HS_PATTERN" == "|"* ]]; then
    info "Core dumps: handled by a custom core_pattern helper; its storage is not checked."
  elif [[ "$HS_ULIMIT" == 0 ]]; then
    pass "Core dumps: core_pattern writes files, but this account's core limit is 0"
  else
    warn "Core dumps: core_pattern writes core files and the core limit is ${HS_ULIMIT}" \
         "Owner step: set 'kernel.core_pattern=|/bin/false' or 'ulimit -c 0' for the services. Persona containers set ulimits core 0 already."
  fi
  HS_DIR="${DOCTOR_COREDUMP_DIR:-/var/lib/systemd/coredump}"
  if [[ -d "$HS_DIR" && -r "$HS_DIR" && -x "$HS_DIR" ]]; then
    HS_N="$(find "$HS_DIR" -maxdepth 1 -type f 2>/dev/null | wc -l | tr -d ' ')"
    if (( HS_N > 0 )); then
      warn "${HS_N} stored core dump file(s) in ${HS_DIR}; they may hold persona memory in plaintext" \
           "Owner step: review with coredumpctl list, then delete them: sudo rm -- ${HS_DIR}/*. Doctor removes nothing."
    else
      pass "No stored core dumps in ${HS_DIR}"
    fi
  fi
  unset HS_SWAPS HS_PATTERN HS_ULIMIT HS_CONF HS_STORAGE HS_F HS_V HS_DIR HS_N
fi
unset HS_PERSONAS

# ---------------------------------------------------------------------------
# 8. Data
# ---------------------------------------------------------------------------
section "Data"

for d in "$HAVEN_WEBUI_DATA_DIR" "$HAVEN_OLLAMA_DATA_DIR"; do
  if [[ -d "$d" ]]; then
    SZ="$(du -sh "$d" 2>/dev/null | cut -f1)"
    pass "$(basename "$d") present (${SZ})"
  else
    warn "$(basename "$d") does not exist ($d)" "It will be created on the next ./install.sh run."
  fi
done

if [[ -d "$HAVEN_WEBUI_DATA_DIR" ]] && command -v sqlite3 >/dev/null 2>&1; then
  DB="$HAVEN_WEBUI_DATA_DIR/webui.db"
  if [[ -f "$DB" ]]; then
    # Read-only integrity check; does not lock out the running application.
    RESULT="$(sqlite3 "file:${DB}?mode=ro" 'PRAGMA quick_check;' 2>/dev/null | head -1)"
    if [[ "$RESULT" == "ok" ]]; then
      pass "webui.db passes a quick integrity check"
    elif [[ -n "$RESULT" ]]; then
      fail "webui.db integrity check returned: ${RESULT}" \
           "Restore from backup: ./backup/restore.sh"
    fi
  fi
fi

# Distinguish recovery copies from test scratch. Host capacity is checked separately.
RESTORE_ROLLBACK="$(find "$HAVEN_DATA_DIR" -maxdepth 1 -type d \( -name 'webui_data.pre-restore-*' -o -name 'hermes_data.pre-restore-*' \) 2>/dev/null | wc -l)"
RESTORE_SCRATCH="$(find "$BACKUP_STATE_DIR" -maxdepth 1 -type d -name '.restore-test-*' 2>/dev/null | wc -l)"
if (( RESTORE_ROLLBACK > 0 || RESTORE_SCRATCH > 0 )); then
  info "Retained restore data: ${RESTORE_ROLLBACK} rollback candidate(s), ${RESTORE_SCRATCH} test scratch candidate(s). See cleanup epic #215."
  info "Verify recovery and retention requirements and get owner authorization before any cleanup."
fi

# ---------------------------------------------------------------------------
# Conversation disk growth (WARNING-ONLY)
#
# Every conversation leaves its own directory under the conversations root, so
# an old install can quietly grow past what the disk can hold. A doctor run is
# a health report, not a cleanup, so this check only reports the measured size
# and count and suggests reviewing retention: it never calls fail() and therefore
# adds no path to exit 2.
#
# THE SKIP PATH EXISTS because the root lives on the host deployment: it may be
# absent on a fresh clone, unreadable for a non-root run, or meaningless on a
# non-Linux host. Those cases print one dim "skipped" line and leave the exit
# code exactly as it would have been -- nothing below can leave a non-zero
# status behind.
#
# Read-only: find, du, wc and tr only -- no mkdir, no chmod, no writes. Symlinks
# at depth 1 are neither counted as directories nor followed.
# ---------------------------------------------------------------------------
CONV_SKIP=""
CONV_ROOT=""
if [[ "$(uname -s 2>/dev/null)" != "Linux" ]]; then
  CONV_SKIP="not a Linux host"
else
  OH_WS_CRED="${OPENHANDS_WORKSPACE:-$(env_get OPENHANDS_WORKSPACE)}"
  CONV_ROOT="${OH_WS_CRED}/conversations"
  if [[ -z "$OH_WS_CRED" ]]; then
    CONV_SKIP="OPENHANDS_WORKSPACE not set"
  elif [[ ! -d "$CONV_ROOT" ]]; then
    CONV_SKIP="conversations root not present"
  elif [[ ! -r "$CONV_ROOT" || ! -x "$CONV_ROOT" ]]; then
    CONV_SKIP="conversations root not readable"
  fi
fi

if [[ -n "$CONV_SKIP" ]]; then
  (( QUIET )) || printf '  %s-%s conversation growth check skipped (%s)\n' "$C_DIM" "$C_RST" "$CONV_SKIP"
else
  CONV_DIRS="$(find "$CONV_ROOT" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | wc -l | tr -d ' ')"
  CONV_DIRS="${CONV_DIRS:-0}"
  CONV_KIB="$(du -sk "$CONV_ROOT" 2>/dev/null | cut -f1)"
  CONV_KIB="${CONV_KIB:-0}"
  # Render KiB as a human-readable unit without adding a dependency.
  CONV_HUMAN="$(awk -v k="$CONV_KIB" 'BEGIN {
    split("KiB MiB GiB TiB", u, " "); i = 1
    while (k >= 1024 && i < 4) { k /= 1024; i++ }
    printf (i == 1 ? "%d %s" : "%.1f %s"), k, u[i]
    exit
  }' </dev/null)"
  if (( CONV_KIB > 1024 * 1024 )); then
    warn "conversations root holds ${CONV_DIRS} director(ies), ${CONV_HUMAN} (${CONV_ROOT})" \
         "Review conversation ownership and retention requirements before reclaiming space."
  else
    pass "conversations root is ${CONV_HUMAN} across ${CONV_DIRS} director(ies)"
  fi
fi

# ---------------------------------------------------------------------------
# Lease-less conversation directories are retained by default. Count
# them without following symlinks or recommending a change to prune policy.
LL_SKIP="$CONV_SKIP"
if [[ -z "$LL_SKIP" && ! -d "$CONV_ROOT" ]]; then
  LL_SKIP="conversations root not present"
fi

if [[ -n "$LL_SKIP" ]]; then
  (( QUIET )) || printf '  %s-%s lease-less conversation check skipped (%s)\n' "$C_DIM" "$C_RST" "$LL_SKIP"
else
  LEASELESS=0
  while IFS= read -r -d '' _ll_entry; do
    [[ -L "$_ll_entry" ]] && continue
    [[ -d "$_ll_entry" ]] || continue
    [[ -e "$_ll_entry/owner_lease.json" ]] && continue
    LEASELESS=$(( LEASELESS + 1 ))
  done < <(find "$CONV_ROOT" -mindepth 1 -maxdepth 1 -print0 2>/dev/null)
  unset _ll_entry
  if (( LEASELESS > 0 )); then
    info "${LEASELESS} conversation director(ies) have no owner_lease.json and are retained by default."
    info "Verify lifecycle ownership, quarantine and retention requirements before considering cleanup."
  else
    pass "every conversation directory carries an owner lease"
  fi
  unset LEASELESS
fi
unset LL_SKIP

# ---------------------------------------------------------------------------
# 9. TLS certificates
#
# Certificate health is only meaningful when TLS is enabled, so this section is
# skipped entirely on a plain HTTP install. When TLS is on, scripts/tls-check.sh
# probes the live endpoint and reports how many days the served certificate has
# left. The script is read-only, so doctor.sh stays read-only.
# ---------------------------------------------------------------------------
section "TLS certificates"

TLS_ENABLED_VAL="$(env_get TLS_ENABLED | tr '[:upper:]' '[:lower:]')"
case "$TLS_ENABLED_VAL" in
  yes|true|1|on) TLS_IS_ON=1 ;;
  *)             TLS_IS_ON=0 ;;
esac

if (( ! TLS_IS_ON )); then
  (( QUIET )) || printf '  %s-%s skipped (TLS disabled)\n' "$C_DIM" "$C_RST"
elif [[ ! -f "${SCRIPT_DIR}/scripts/tls-check.sh" ]]; then
  (( QUIET )) || printf '  %s-%s skipped (scripts/tls-check.sh not installed)\n' "$C_DIM" "$C_RST"
else
  # Hand the check the values env_get already resolved. env_get accepts a value
  # from EITHER resolved file, while --env-file names exactly one, so passing
  # the values keeps the watchdog and this section from disagreeing.
  TLS_OUT="$(TLS_ENABLED=yes \
               TLS_HOSTS="$(env_get TLS_HOSTS)" \
               LOCAL_DOMAIN="$(env_get LOCAL_DOMAIN)" \
               TLS_PROBE_ADDR="$(env_get TLS_PROBE_ADDR)" \
               bash "${SCRIPT_DIR}/scripts/tls-check.sh" --quiet 2>&1)"
  TLS_RC=$?
  # The last line is the script's own one-line summary; it names the overall
  # severity and the counts, which is exactly what the operator needs next.
  TLS_SUMMARY="$(printf '%s\n' "$TLS_OUT" | tail -1)"
  case "$TLS_RC" in
    0) pass "served TLS certificate(s) healthy (${TLS_SUMMARY})" ;;
    1) warn "a served TLS certificate is inside the warning window (${TLS_SUMMARY})" \
            "Inspect with: ${SCRIPT_DIR}/scripts/tls-check.sh  (Caddy renews at ~30 days; check the proxy's logs if the serial has not changed)" ;;
    2) fail "a served TLS certificate is expired or inside the critical window (${TLS_SUMMARY})" \
            "Run ${SCRIPT_DIR}/scripts/tls-check.sh for the host and serial, then check that the proxy container is running and can reach the ACME directory." ;;
    3) fail "the TLS certificate check could not validate a certificate (${TLS_SUMMARY})" \
            "Run ${SCRIPT_DIR}/scripts/tls-check.sh for the full report; a staging CA also lands here by design." ;;
    *) warn "the TLS certificate check returned an unexpected exit code (${TLS_RC}): ${TLS_SUMMARY}" \
            "Run ${SCRIPT_DIR}/scripts/tls-check.sh by hand and inspect its output." ;;
  esac
  unset TLS_OUT TLS_SUMMARY
fi
unset TLS_ENABLED_VAL TLS_IS_ON

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
printf '\n%s\n' "============================================================"
printf '  %s%d passed%s   %s%d warning(s)%s   %s%d failure(s)%s\n' \
  "$C_OK" "$PASS" "$C_RST" "$C_WRN" "$WARN" "$C_RST" "$C_ERR" "$FAIL" "$C_RST"
printf '%s\n' "============================================================"

if (( ${#REMEDIES[@]} > 0 )); then
  printf '\n  %sWhat to do%s\n\n' "$C_HDR" "$C_RST"
  for r in "${REMEDIES[@]}"; do
    printf '  %s\n\n' "$r"
  done
fi

if (( FAIL > 0 )); then
  printf '  %sMore help: docs/TROUBLESHOOTING.md%s\n\n' "$C_DIM" "$C_RST"
  exit 2
elif (( WARN > 0 )); then
  printf '  %sWorking, but see the notes above.%s\n\n' "$C_DIM" "$C_RST"
  exit 1
else
  printf '  %sEverything looks healthy.%s\n\n' "$C_OK" "$C_RST"
  exit 0
fi
