#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: install.sh
# PURPOSE (plain English):
#   This is the one script you run on the Raspberry Pi to set everything up.
#   You can run it as many times as you like -- it is "idempotent", meaning
#   running it twice does the same thing as running it once[cite: 1]. Nothing breaks and
#   no data is lost. The CI/CD pipeline runs it on every deploy for that reason.
#
# WHAT IT DOES, IN ORDER:
#   1. Checks that required programs (docker, git, jq, curl, openssl, sqlite3,
#      rsync, tailscale, htpasswd) are installed, and stops with instructions if any are
#      missing.
#   2. Refreshes the read-only agent repo reference tree Hermes reads at
#      /agent-repos, so it is current even if a later step fails or stops. A
#      failure here is a warning, not a stop, and it needs no prompt (it runs in
#      both interactive and --non-interactive modes).
#   3. Loads your existing .env file, if there is one, so it only asks you for
#      things it does not already know. It evaluates the version to determine
#      if the structure needs to be upgraded.
#   4. Reads your Pi's RAM and works out a safe memory budget for Ollama.
#   5. Generates a login-session encryption key, but only the first time.
#   6. Prompts you for your local domain, OpenRouter key, and RunPod credentials.
#   7. Asks Tailscale for the network address of your cloud GPU pod (read-only).
#      It does NOT start the pod unless you opt in: set RUNPOD_AUTO_WAKE=1 (or
#      true) in .env, or pass --wake-runpod for a single run. Off by default.
#   8. Creates the data folders if they do not exist (never overwrites them).
#   9. Writes the .env file with locked-down permissions.
#  10. Starts the core stack, OpenHands, Hermes Agent, and status reverse proxy,
#      then closes the sandbox port exposure with DOCKER-USER drops.
#  11. Verifies local DNS resolution for your subdomains and gives exact Pi-hole rules.
#
# HOW TO RUN IT:
#   ./install.sh                   normal, interactive -- asks for anything missing
#   ./install.sh --non-interactive  never prompts; fails instead. Used by CI.
#   ./install.sh --no-start          write .env but do not touch Docker
#   ./install.sh --wake-runpod       start the RunPod GPU pod this run if it is
#                                    offline, even if RUNPOD_AUTO_WAKE=0
#                                    (RUNPOD_AUTO_WAKE=1 in .env does it every run)
#   ./install.sh --help              show this usage summary
#
# OPT-IN TLS / ACME (docs/tls-acme-design.md). Off by default. With TLS off,
# nothing about this installer changes: same files, same URLs, no prompt under
# --non-interactive. Each flag has an .env equivalent, and a flag wins over it.
#
#   --tls                     TLS_ENABLED=1          enable HTTPS
#   --no-tls                  TLS_ENABLED=0          render the TLS-less variant
#   --tls-domain <name>       TLS_DOMAIN             base domain (default daemonhub.dev)
#   --tls-email <addr>        ACME_EMAIL             ACME account email (required)
#   --tls-validation <m>      TLS_VALIDATION         dns | http | tlsalpn (default dns)
#   --tls-dns-provider <p>    ACME_DNS_PROVIDER      cloudflare | rfc2136 (default cloudflare)
#   --tls-acme-ca <ca>        ACME_CA                staging | production | https:// URL
#                                                    (default staging)
#   --tls-token-file <path>   HAVEN_TLS_TOKEN_FILE
#                                                    PATH to the operator-owned 0600 root
#                                                    credential file. NEVER the token.
#   --dry-run                 HAVEN_DRY_RUN=1    print the files it would write, a
#                                                    unified diff of status/Caddyfile and
#                                                    docker-compose.yml, and validate both.
#                                                    Writes no host file; exits 0.
#                                                    ONE side effect: on the TLS
#                                                    DNS-01 path it builds the
#                                                    DNS-capable validation image
#                                                    (haven-caddy:2.11.9-dns)
#                                                    from ./caddy, so the render
#                                                    can be validated at all. A
#                                                    Docker image is build cache,
#                                                    not host state.
#
#   Example, preview first:
#     ./install.sh --dry-run --tls --tls-domain daemonhub.dev \
#       --tls-email you@example.org --tls-validation dns \
#       --tls-dns-provider cloudflare \
#       --tls-token-file /etc/haven/acme/cloudflare_dns_token
# ---------------------------------------------------------------------------

# "set -Eeuo pipefail" makes bash strict and safe:
#   -e  stop immediately if any command fails
#   -u  stop if an undefined variable is used (catches typos)
#   -o pipefail  a failure anywhere in a pipeline fails the whole pipeline
#   -E  make sure our error trap works inside functions
set -Eeuo pipefail

# Work from the folder this script lives in, no matter where it was called from.
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"
if [[ "$SCRIPT_DIR" == /opt/haven && -e /etc/hybrid-ai/hybrid-ai.env ]]; then
  echo 'install: legacy host identity requires the reviewed migration driver' >&2
  exit 2
fi

# Every host path comes from the ONE shared helper. With no settings, the
# resolved paths are exactly today's.
# shellcheck source=scripts/lib/haven-env.sh
source "${SCRIPT_DIR}/scripts/lib/haven-env.sh"
# shellcheck source=scripts/lib/build-gate.sh
source "${SCRIPT_DIR}/scripts/lib/build-gate.sh"
# shellcheck source=scripts/lib/installer-env-render.sh
source "${SCRIPT_DIR}/scripts/lib/installer-env-render.sh"
# shellcheck source=scripts/lib/secret-guard-integrity.sh
source "${SCRIPT_DIR}/scripts/lib/secret-guard-integrity.sh"

APP_DIR="$HAVEN_APP_DIR"
# The stack's env file: the one handed to `docker compose --env-file` and the
# one this installer WRITES. HAVEN_ENV_FILE is the layout file and is only
# ever read. With HAVEN_STACK_ENV_FILE unset the two are the same path, so
# behaviour is byte-identical to before.
ENV_FILE="$HAVEN_STACK_ENV_FILE"
DATA_DIR="$HAVEN_DATA_DIR"
LOG_DIR="$HAVEN_LOG_DIR"
WORK_DIR="$HAVEN_WORK_DIR"
TARGET_ENV_VERSION="2"

# Peer hostnames to search for, in priority order.
PEER_HOSTNAMES="${PEER_HOSTNAMES:-runpod-worker runpod-vllm}"
PEER_HOSTNAME="${PEER_HOSTNAME:-${PEER_HOSTNAMES%% *}}"
NON_INTERACTIVE=0
NO_START=0
WAKE_RUNPOD_FLAG=0
DRY_RUN="${HAVEN_DRY_RUN:-0}"
[[ "$DRY_RUN" == "1" || "$DRY_RUN" == "true" ]] && DRY_RUN=1 || DRY_RUN=0

# --- Opt-in TLS / ACME flags (docs/tls-acme-design.md section 8.2) ---------
# Flags are recorded here and applied AFTER .env is loaded, so a flag wins over
# the value in .env, and .env wins over a prompt. Nothing here holds a secret:
# --tls-token-file takes a PATH, never the token.
TLS_ARG_ENABLED=""
TLS_ARG_DOMAIN=""
TLS_ARG_EMAIL=""
TLS_ARG_VALIDATION=""
TLS_ARG_DNS_PROVIDER=""
TLS_ARG_CA=""
TLS_ARG_TOKEN_FILE=""

tls_flag_value() {  # FLAG VALUE
  case "$1" in
    --tls-domain)       TLS_ARG_DOMAIN="$2" ;;
    --tls-email)        TLS_ARG_EMAIL="$2" ;;
    --tls-validation)   TLS_ARG_VALIDATION="$2" ;;
    --tls-dns-provider) TLS_ARG_DNS_PROVIDER="$2" ;;
    --tls-acme-ca)      TLS_ARG_CA="$2" ;;
    --tls-token-file)   TLS_ARG_TOKEN_FILE="$2" ;;
  esac
}

_TLS_PENDING=""
for arg in "$@"; do
  if [[ -n "$_TLS_PENDING" ]]; then
    tls_flag_value "$_TLS_PENDING" "$arg"
    _TLS_PENDING=""
    continue
  fi
  case "$arg" in
    --non-interactive) NON_INTERACTIVE=1 ;;
    --no-start)         NO_START=1 ;;
    --wake-runpod)      WAKE_RUNPOD_FLAG=1 ;;
    --tls)              TLS_ARG_ENABLED="yes" ;;
    --no-tls)           TLS_ARG_ENABLED="no" ;;
    --tls-domain=*)       tls_flag_value --tls-domain       "${arg#*=}" ;;
    --tls-email=*)        tls_flag_value --tls-email        "${arg#*=}" ;;
    --tls-validation=*)   tls_flag_value --tls-validation   "${arg#*=}" ;;
    --tls-dns-provider=*) tls_flag_value --tls-dns-provider "${arg#*=}" ;;
    --tls-acme-ca=*)      tls_flag_value --tls-acme-ca      "${arg#*=}" ;;
    --tls-token-file=*)   tls_flag_value --tls-token-file   "${arg#*=}" ;;
    --tls-domain|--tls-email|--tls-validation|--tls-dns-provider|--tls-acme-ca|--tls-token-file)
      _TLS_PENDING="$arg" ;;
    --dry-run)          DRY_RUN=1 ;;
    -h|--help)
      sed -n '2,66p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *) echo "Unknown argument: $arg" >&2; exit 2 ;;
  esac
done
[[ -z "$_TLS_PENDING" ]] || { echo "Missing value for ${_TLS_PENDING}" >&2; exit 2; }
unset _TLS_PENDING

# --- Output helpers --------------------------------------------------------
if [[ -t 1 ]]; then
  C_RST=$'\033[0m'; C_INF=$'\033[36m'; C_OK=$'\033[32m'
  C_WRN=$'\033[33m'; C_ERR=$'\033[31m'; C_DIM=$'\033[2m'
else
  C_RST=""; C_INF=""; C_OK=""; C_WRN=""; C_ERR=""; C_DIM=""
fi
log()  { printf '%s[ * ]%s %s %s\n' "$C_INF" "$C_RST" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
ok()   { printf '%s[ OK ]%s %s\n' "$C_OK"  "$C_RST" "$*"; }
warn() { printf '%s[ ! ]%s %s\n'  "$C_WRN" "$C_RST" "$*" >&2; }
die()  { printf '%s[ X ]%s %s\n'  "$C_ERR" "$C_RST" "$*" >&2; exit 1; }
hr()   { printf '%s%s%s\n' "$C_DIM" "------------------------------------------------------------" "$C_RST"; }

INSTALL_LOG="$HAVEN_INSTALL_LOG"
event() {
  local name="$1"; shift
  printf 'EVENT ts=%s event=%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$name" "$*" \
    >> "$INSTALL_LOG" 2>/dev/null || true
}
touch "$INSTALL_LOG" 2>/dev/null && chmod 600 "$INSTALL_LOG" 2>/dev/null || true
event "install_start" "args=$*" "user=${USER:-unknown}"

trap 'event "install_aborted" "line=${LINENO}"; die "Failed at line ${LINENO}: ${BASH_COMMAND}"' ERR
# The progress heartbeat must never outlive the run that started it.
trap 'haven_progress_stop' EXIT

hr
printf '  haven :: local control plane bootstrap\n'
hr

# ---------------------------------------------------------------------------
# Opt-in TLS / ACME helper. Sourced, never executed. It owns the section 1.4
# tradeoff text, the prompts (8.1), the validation (8.5), the managed-region
# renderer (8.3/8.4) and the --dry-run report. It never reads or writes a token
# value, only the path.
# ---------------------------------------------------------------------------
# shellcheck source=scripts/lib/tls.sh
source "${SCRIPT_DIR}/scripts/lib/tls.sh"

# --dry-run runs BEFORE the dependency probe and the Docker daemon check: it
# must work on a host that is not yet provisioned. It writes no host file. On
# the TLS DNS-01 path it builds the DNS-capable validation image (see the
# --dry-run note in the usage text); that is its only side effect.
if (( DRY_RUN )); then
  tls_load_env_file_values "$ENV_FILE"
  tls_apply_flags
  if tls_is_on; then
    tls_validate_settings
  else
    tls__ok "TLS_ENABLED is not yes: the dry run renders the TLS-less variant."
  fi
  hr
  tls_dry_run
  hr
  exit 0
fi

# ---------------------------------------------------------------------------
# STEP 1. Dependency probe
# ---------------------------------------------------------------------------
log "Probing host dependencies..."

MISSING=()
for bin in docker git jq curl openssl sqlite3 rsync htpasswd; do
  command -v "$bin" >/dev/null 2>&1 || MISSING+=("$bin")
done
command -v tailscale >/dev/null 2>&1 || MISSING+=("tailscale")

if ((${#MISSING[@]} > 0)); then
  warn "Missing required binaries: ${MISSING[*]}"
  cat <<'EOF'

  Install them first. On Raspberry Pi OS / Debian / Ubuntu:

    sudo apt-get update
    sudo apt-get install -y git jq curl openssl sqlite3 rsync restic apache2-utils
    curl -fsSL https://get.docker.com | sudo sh
    curl -fsSL https://tailscale.com/install.sh | sudo sh
    sudo usermod -aG docker "$USER"   # then log out and back in

EOF
  die "Dependency check failed."
fi

if ! docker compose version >/dev/null 2>&1; then
  die "'docker compose' (v2 plugin) not available. Install docker-compose-plugin."
fi

if ! docker info >/dev/null 2>&1; then
  die "Cannot talk to the Docker daemon. Is it running, and is $USER in the 'docker' group?"
fi

ok "docker $(docker version --format '{{.Server.Version}}' 2>/dev/null || echo '?')"
ok "compose $(docker compose version --short 2>/dev/null || echo '?')"
ok "jq $(jq --version 2>/dev/null)"
ok "sqlite3 $(sqlite3 --version 2>/dev/null | awk '{print $1}')"
ok "tailscale $(tailscale version 2>/dev/null | head -n1 || echo '?')"

# --- Make our own helper scripts executable --------------------------------
for _s in scripts/setup-agent-workspace.sh scripts/sync-agent-repos.sh \
          scripts/sandbox-firewall.sh \
          openhands/scripts/openhands-control.sh \
          doctor.sh collect-diagnostics.sh backup/backup.sh backup/restore.sh \
          runpod/start.sh; do
  _f="${APP_DIR}/${_s}"
  [[ -f "$_f" ]] || continue
  if [[ ! -x "$_f" ]]; then
    if chmod +x "$_f" 2>/dev/null; then
      ok "Made ${_s} executable."
    else
      warn "Could not chmod +x ${_s}. Run it manually: chmod +x ${_s}"
    fi
  fi
done
unset _s _f

# ---------------------------------------------------------------------------
# Refresh the read-only reference tree Hermes sees at /agent-repos first, so it
# is current even when a later install step fails or stops. A failure here is a
# warning, not a stop, and it needs no prompt. The script reads AGENT_REPOS_DIR
# and OPENHANDS_WORKSPACE from the environment, or parses .env itself, and falls
# back to the same defaults this installer writes below.
# ---------------------------------------------------------------------------
log "Syncing the read-only agent repo reference tree..."
"${APP_DIR}/scripts/sync-agent-repos.sh" \
  || warn "Agent repo sync failed; Hermes sees a stale tree at ${AGENT_REPOS_DIR}. Re-run scripts/sync-agent-repos.sh by hand."

# ---------------------------------------------------------------------------
# STEP 2. Load existing .env
# ---------------------------------------------------------------------------
if [[ -f "$ENV_FILE" ]]; then
  log "Existing .env found -- preserving current values."

  while IFS= read -r _line || [[ -n "$_line" ]]; do
    [[ "$_line" =~ ^[[:space:]]*# ]] && continue
    [[ "$_line" =~ ^[[:space:]]*$ ]] && continue
    if [[ "$_line" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]]; then
      _k="${BASH_REMATCH[1]}"
      _v="${BASH_REMATCH[2]}"
      _k="$(haven_key "$_k")"
      _v="${_v%\"}"; _v="${_v#\"}"
      _v="${_v%\'}"; _v="${_v#\'}"
      printf -v "$_k" '%s' "$_v"
      export "${_k?}"
    else
      warn "Ignoring malformed line in .env (contents withheld)."
    fi
  done < "$ENV_FILE"
  unset _line _k _v

  CURRENT_ENV_VERSION="${ENV_VERSION:-0}"
  if [[ "$CURRENT_ENV_VERSION" != "$TARGET_ENV_VERSION" ]]; then
    log "Upgrading .env format (v${CURRENT_ENV_VERSION} -> v${TARGET_ENV_VERSION})..."
  else
    log ".env is up to date (v${TARGET_ENV_VERSION})."
  fi
else
  log "No .env present -- generating from scratch (v${TARGET_ENV_VERSION})."
fi

# ---------------------------------------------------------------------------
# STEP 2b. Migrate stale OpenHands image pins
# ---------------------------------------------------------------------------
# Older installs pinned the app-server at :1.8 and the agent-server at
# 1.26.0-python. Those images embed credentials in git clone URLs and reach
# model context, which 1.10 / 1.37.1-python fix. Older installs also set
# OPENHANDS_AGENT_IMAGE_REPOSITORY to the canonical ghcr.io/openhands/agent-server,
# which the app server reserves for its own bundled SDK version: with that exact
# repository set it silently re-pins AGENT_SERVER_IMAGE_TAG, so the 1.37.1-python
# tag never takes effect. STEP 8 rewrites the .env as ${VAR:-default}, so a stale
# value loaded above would survive every deploy and the new default would never
# take effect. Unset the EXACT stale values here so the ${VAR:-default} in STEP 8
# then writes the new pin. Any other value is an owner-chosen pin and is preserved
# untouched. Idempotent: after one run the loaded value no longer matches, so a
# second run migrates nothing.
#
# The next migration cuts the sandbox over from the stock agent-server to the
# derived hybrid image (ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid),
# which adds the tooling the repo's ShellCheck gate needs. It is PAIR-EXACT on
# purpose: it unsets OPENHANDS_AGENT_IMAGE_REPOSITORY and
# OPENHANDS_AGENT_IMAGE_TAG only when BOTH load as the OLD default pair
# (docker.openhands.dev/openhands/agent-server AND 1.37.1-python). A deployed
# host carries that pair verbatim, so the two independent unsets above would not
# clear it and ${VAR:-default} in STEP 8 would keep the stale pair forever. The
# pair check is used instead of two independent unsets so that a host which
# customised EITHER half is treated as an owner-chosen pin: unsets keyed off the
# value alone would silently reset a custom tag to the new default. On a partial
# match both values are left untouched and the pin is logged as left alone.
#
# The next migration cuts the hybrid image over from the TAGGED build it first
# shipped (ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid at
# 1.37.1-python-hybrid.1) to the current hybrid tag (the hybrid.3 build, whose
# Semgrep is raised to 1.179.0 to match the CI SAST gate). This one is PAIR-EXACT
# too, and for the same reason: an already-migrated host carries the hybrid.1
# pair verbatim in its stack env, and STEP 8 preserves an explicit value as an
# owner pin, so without this branch the host would stay on hybrid.1 forever. The
# pair check keeps a host which customised EITHER half (a private repository, or
# a self-built tag) on its owner-chosen pin -- unsets keyed off the value alone
# would silently reset it. Idempotent: after one run the loaded pair no longer
# matches, so a second run migrates nothing.
#
# The final migration is the last one: it bumps the hybrid.2 pair (the hybrid.2
# build, whose ShellCheck was raised to 0.11.0) to the current hybrid.3 tag. It
# is PAIR-EXACT for the same reason again -- a host that already took hybrid.2
# carries that pair verbatim, and STEP 8 would preserve it as an owner pin, so
# without this branch the host would stay on hybrid.2 forever. Idempotent: after
# one run the loaded pair no longer matches, so a second run migrates nothing.
if [[ "${OPENHANDS_IMAGE:-}" == "docker.openhands.dev/openhands/openhands:1.8" ]]; then
  log "Migrating OPENHANDS_IMAGE off the stale :1.8 pin to the current default."
  unset OPENHANDS_IMAGE
fi
if [[ "${OPENHANDS_AGENT_IMAGE_TAG:-}" == "1.26.0-python" ]]; then
  log "Migrating OPENHANDS_AGENT_IMAGE_TAG off the stale 1.26.0-python pin to the current default."
  unset OPENHANDS_AGENT_IMAGE_TAG
fi
if [[ "${OPENHANDS_AGENT_IMAGE_REPOSITORY:-}" == "ghcr.io/openhands/agent-server" ]]; then
  log "Migrating OPENHANDS_AGENT_IMAGE_REPOSITORY off the canonical ghcr.io/openhands/agent-server repository to the current default."
  unset OPENHANDS_AGENT_IMAGE_REPOSITORY
fi
if [[ "${OPENHANDS_AGENT_IMAGE_REPOSITORY:-}" == "docker.openhands.dev/openhands/agent-server" \
   && "${OPENHANDS_AGENT_IMAGE_TAG:-}" == "1.37.1-python" ]]; then
  log "Migrating the stock agent-server pin (docker.openhands.dev/openhands/agent-server:1.37.1-python) to the derived hybrid image."
  unset OPENHANDS_AGENT_IMAGE_REPOSITORY
  unset OPENHANDS_AGENT_IMAGE_TAG
elif [[ "${OPENHANDS_AGENT_IMAGE_REPOSITORY:-}" == "ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid" \
     && "${OPENHANDS_AGENT_IMAGE_TAG:-}" == "1.37.1-python-hybrid.1" ]]; then
  log "Migrating the derived hybrid image pin (ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid:1.37.1-python-hybrid.1) to the current hybrid tag."
  unset OPENHANDS_AGENT_IMAGE_REPOSITORY
  unset OPENHANDS_AGENT_IMAGE_TAG
elif [[ "${OPENHANDS_AGENT_IMAGE_REPOSITORY:-}" == "ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid" \
     && "${OPENHANDS_AGENT_IMAGE_TAG:-}" == "1.37.1-python-hybrid.2" ]]; then
  log "Migrating the derived hybrid image pin (ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid:1.37.1-python-hybrid.2) to the current hybrid tag."
  unset OPENHANDS_AGENT_IMAGE_REPOSITORY
  unset OPENHANDS_AGENT_IMAGE_TAG
elif [[ -n "${OPENHANDS_AGENT_IMAGE_REPOSITORY:-}" || -n "${OPENHANDS_AGENT_IMAGE_TAG:-}" ]]; then
  log "Leaving the OpenHands agent-server image pin alone (not a known stale default pair)."
fi

# Advance previous managed defaults. Other explicit image overrides survive.
case "${OLLAMA_IMAGE:-}" in
  ollama/ollama:0.34.4|ollama/ollama:0.40.16@sha256:910d0d8107b538fb0894e63163eb195de0cc7aefcbc666dc62d3b18f71124592)
    unset OLLAMA_IMAGE
    ;;
esac

# Advance the previous managed Open WebUI default. Custom and recovery pins survive.
case "${WEBUI_IMAGE:-}" in
  ghcr.io/open-webui/open-webui:v0.11.4)
    unset WEBUI_IMAGE
    ;;
esac

# Advance only the former managed DNS image defaults. An explicit custom
# tag or immutable recovery reference survives rendering.
case "${CADDY_IMAGE:-}" in
  haven-caddy:2.8.4-dns|haven-caddy:2.11.7-dns)
    log "Migrating CADDY_IMAGE off a retired managed Caddy pin to the current default."
    unset CADDY_IMAGE
    ;;
esac

# The last migration retires the STORED pod mesh address. Older installs wrote
# the GPU pod's Tailscale address into .env as TAILSCALE_IP, and every consumer
# read that stored copy. A RunPod worker's address changes whenever the pod is
# recreated, so the copy went stale and the pipe dialled a peer that was no
# longer there. No component reads TAILSCALE_IP any more: the single stored
# value is the pod's MagicDNS NAME (RUNPOD_HOST), resolved at use time.
#
# The old address is dropped ONLY when it still matches what RUNPOD_HOST
# resolves to today, i.e. when it is provably the same peer and carries no
# information the name does not. Any other value (a hand-entered address, a
# peer that has since moved, or a name that does not resolve here) might be the
# owner's only record of it, so it is preserved verbatim -- first in the run's
# memory, then re-appended to the written .env as a comment-documented legacy
# line. Idempotent: after one run the value is gone, so a second run sees
# nothing to migrate.
_TAILSCALE_IP_PRESERVED=""
if [[ -n "${TAILSCALE_IP:-}" ]]; then
  # shellcheck source=scripts/lib/tailscale-resolve.sh
  source "${SCRIPT_DIR}/scripts/lib/tailscale-resolve.sh"
  _ts_resolved="$(resolve_mesh_address "${RUNPOD_HOST:-}")" || _ts_resolved=""
  if [[ -n "$_ts_resolved" && "${TAILSCALE_IP}" == "$_ts_resolved" ]]; then
    log "Migrating TAILSCALE_IP to the MagicDNS name RUNPOD_HOST=${RUNPOD_HOST}: a stored mesh address is no longer needed."
    unset TAILSCALE_IP
  else
    log "Leaving the stored TAILSCALE_IP alone (does not match the address RUNPOD_HOST resolves to); it is no longer read by any component."
    _TAILSCALE_IP_PRESERVED="$TAILSCALE_IP"
    unset TAILSCALE_IP
  fi
  unset _ts_resolved
fi

# The shared helper above already resolved every LAYOUT-managed setting from
# HAVEN_ENV_FILE (the layout file): the host paths, the agent workspace, the
# Hermes home, the mode selectors and the identity that decides which uid the
# whole stack runs as. The stack file loaded just above supplies runtime config
# and secrets only. On a bootstrapped host the two files are DIFFERENT, and a
# legacy stack file still carries the OLD values (empty HAVEN_UID=, the login
# home's OPENHANDS_WORKSPACE, and so on). Letting those win would drop the stack
# to uid 0 and point the containers at the trees migration moved away, so restore
# the layout-resolved values here.
#
# When HAVEN_STACK_ENV_FILE is unset the stack file IS the layout file and
# the helper read the SAME file, so every line below is an exact no-op.
HAVEN_UID="$HAVEN_LAYOUT_UID"
HAVEN_GID="$HAVEN_LAYOUT_GID"
OPENHANDS_WORKSPACE="$HAVEN_LAYOUT_OPENHANDS_WORKSPACE"
AGENT_REPOS_DIR="$HAVEN_LAYOUT_AGENT_REPOS_DIR"
OPENHANDS_STATE_DIR="$HAVEN_LAYOUT_OPENHANDS_STATE_DIR"
export HAVEN_UID HAVEN_GID OPENHANDS_WORKSPACE AGENT_REPOS_DIR OPENHANDS_STATE_DIR

# ---------------------------------------------------------------------------
# STEP 3. Work out memory budget
# ---------------------------------------------------------------------------
log "Calculating resource allocation..."

TOTAL_KB="$(awk '/^MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null || echo 0)"
TOTAL_MB=$(( TOTAL_KB / 1024 ))
CPU_CORES="$(nproc 2>/dev/null || echo 1)"
ARCH="$(uname -m)"

if (( TOTAL_MB <= 0 )); then
  warn "Could not read /proc/meminfo; assuming 4 GB."
  TOTAL_MB=4096
fi

if   (( TOTAL_MB <= 2048 )); then OLLAMA_MEM_LIMIT_MB=$(( TOTAL_MB - 768 ))
elif (( TOTAL_MB <= 4096 )); then OLLAMA_MEM_LIMIT_MB=$(( TOTAL_MB * 60 / 100 ))
elif (( TOTAL_MB <= 8192 )); then OLLAMA_MEM_LIMIT_MB=$(( TOTAL_MB * 65 / 100 ))
else                              OLLAMA_MEM_LIMIT_MB=$(( TOTAL_MB - 5120 ))
fi
(( OLLAMA_MEM_LIMIT_MB < 1024 )) && OLLAMA_MEM_LIMIT_MB=1024
OLLAMA_MEM_LIMIT="${OLLAMA_MEM_LIMIT_MB}m"

if   (( TOTAL_MB <= 4096 )); then WEBUI_MEM_LIMIT="1024m"
elif (( TOTAL_MB <= 8192 )); then WEBUI_MEM_LIMIT="2048m"
else                              WEBUI_MEM_LIMIT="3072m"
fi

if   (( TOTAL_MB <= 4096 )); then OLLAMA_CONTEXT_LENGTH="${OLLAMA_CONTEXT_LENGTH:-4096}"
elif (( TOTAL_MB <= 8192 )); then OLLAMA_CONTEXT_LENGTH="${OLLAMA_CONTEXT_LENGTH:-8192}"
else                              OLLAMA_CONTEXT_LENGTH="${OLLAMA_CONTEXT_LENGTH:-16384}"
fi

OLLAMA_NUM_PARALLEL="${OLLAMA_NUM_PARALLEL:-1}"
OLLAMA_MAX_LOADED_MODELS="${OLLAMA_MAX_LOADED_MODELS:-1}"

if (( TOTAL_MB >= 15000 )); then
  OLLAMA_KEEP_ALIVE="${OLLAMA_KEEP_ALIVE:-30m}"
elif (( TOTAL_MB >= 7000 )); then
  OLLAMA_KEEP_ALIVE="${OLLAMA_KEEP_ALIVE:-15m}"
else
  OLLAMA_KEEP_ALIVE="${OLLAMA_KEEP_ALIVE:-5m}"
fi

OLLAMA_FLASH_ATTENTION="${OLLAMA_FLASH_ATTENTION:-1}"
OLLAMA_KV_CACHE_TYPE="${OLLAMA_KV_CACHE_TYPE:-f16}"

if (( CPU_CORES >= 4 )); then
  OLLAMA_CPUS="${OLLAMA_CPUS:-$(awk "BEGIN{printf \"%.1f\", ${CPU_CORES} - 0.5}")}"
  WEBUI_CPUS="${WEBUI_CPUS:-2.0}"
elif (( CPU_CORES >= 2 )); then
  OLLAMA_CPUS="${OLLAMA_CPUS:-$(awk "BEGIN{printf \"%.1f\", ${CPU_CORES} - 0.5}")}"
  WEBUI_CPUS="${WEBUI_CPUS:-1.0}"
else
  OLLAMA_CPUS="${OLLAMA_CPUS:-1.0}"
  WEBUI_CPUS="${WEBUI_CPUS:-1.0}"
fi

ok "host: ${ARCH}, ${CPU_CORES} cores, ${TOTAL_MB} MiB RAM"
ok "ollama: limit ${OLLAMA_MEM_LIMIT}, context ${OLLAMA_CONTEXT_LENGTH}, keep-alive ${OLLAMA_KEEP_ALIVE}"
ok "cpu shares: ollama ${OLLAMA_CPUS}, open-webui ${WEBUI_CPUS}"
ok "open-webui: limit ${WEBUI_MEM_LIMIT}"

# --- Storage check ---------------------------------------------------------
ROOT_SRC="$(findmnt -n -o SOURCE / 2>/dev/null || echo '')"
case "$ROOT_SRC" in
  *mmcblk*)
    if lsblk -dno NAME 2>/dev/null | grep '^nvme' >/dev/null; then
      warn "An NVMe drive is installed, but this Pi booted from the SD card."
      warn "Everything will run at SD speed while the SSD sits idle."
      warn "Fix: sudo raspi-config -> Advanced Options -> Boot Order -> NVMe/USB"
      event "storage_warning" "type=nvme_present_but_sd_boot"
    else
      warn "Running from an SD card."
      warn "Model loads will be several times slower than NVMe, and sustained"
      warn "vector-database writes wear SD cards out within months."
      warn "NVMe via the PCIe HAT is the recommended storage for this build."
      event "storage_warning" "type=sdcard"
    fi
    ;;
  *nvme*)
    ok "Running from NVMe — recommended configuration."
    event "storage_ok" "type=nvme"
    ;;
esac

# ---------------------------------------------------------------------------
# STEP 3b. Identity for the status container and the sandbox
# ---------------------------------------------------------------------------
# When HAVEN_UID/HAVEN_GID are set, they drive BOTH the status
# container uid and the OpenHands sandbox uid, so the whole stack runs as the
# dedicated non-root service account. Unset keeps today's behaviour exactly:
# the login account's uid/gid.
STATUS_UID="${HAVEN_UID:-$(id -u)}"
STACK_GID="${HAVEN_GID:-$(id -g)}"
if [[ -S /var/run/docker.sock ]]; then
  DOCKER_GID="$(stat -c '%g' /var/run/docker.sock 2>/dev/null || echo 999)"
else
  DOCKER_GID="$(getent group docker 2>/dev/null | cut -d: -f3 || echo 999)"
  DOCKER_GID="${DOCKER_GID:-999}"
fi
ok "status page identity: uid=${STATUS_UID} docker gid=${DOCKER_GID}"
if [[ -n "${HAVEN_UID:-}" ]]; then
  ok "stack runs as HAVEN_UID=${STATUS_UID} gid=${STACK_GID}"
fi

# The backup log's group gid. In system mode the log is 0640 owned by
# haven-backup, and the status container reads it through exactly one
# supplementary group, so the gid must be the haven-backup group's. It is
# resolved BY NAME (numeric ids differ per host and appear nowhere in the repo)
# and this installer fails closed if the group cannot be found: a status
# container with the wrong gid leaves the Backups tile blind while the backup
# log reports success.
# In user mode the log stays 0600 owned by the invoking account, so the only
# value that grants nothing new is the primary gid the container already has.
if [[ "$HAVEN_BACKUP_MODE" == "system" ]]; then
  BACKUP_GROUP_GID_DEFAULT="$(getent group haven-backup 2>/dev/null | cut -d: -f3 || true)"
  [[ "$BACKUP_GROUP_GID_DEFAULT" =~ ^[0-9]+$ ]] \
    || die "the haven-backup group does not exist, so the status container cannot be granted read access to BACKUP_LOG. Create it (useradd --system haven-backup) and re-run ./install.sh."
else
  BACKUP_GROUP_GID_DEFAULT="${DOCKER_GID:-999}"
fi
ok "backup log group gid for the status container: ${BACKUP_GROUP_GID_DEFAULT}"

# ---------------------------------------------------------------------------
# STEP 4. Session encryption key
# ---------------------------------------------------------------------------
if [[ -z "${WEBUI_SECRET_KEY:-}" ]]; then
  WEBUI_SECRET_KEY="$(openssl rand -hex 32)"
  ok "Generated new WEBUI_SECRET_KEY."
else
  ok "Reusing existing WEBUI_SECRET_KEY (sessions preserved)."
fi

# ---------------------------------------------------------------------------
# STEP 4b. Login-gate session cookie signing key
# ---------------------------------------------------------------------------
# A fresh host needs a strong per-host key before the gate can be switched on.
# Generated when unset (like WEBUI_SECRET_KEY) so flipping AUTH_ENABLED=on
# later needs no extra run; never printed or logged. Rotating it is the
# documented manual act (replace the value -> every live session drops).
if [[ -z "${HAVEN_AUTH_COOKIE_SECRET:-}" ]]; then
  HAVEN_AUTH_COOKIE_SECRET="$(openssl rand -hex 32)"
  ok "Generated new HAVEN_AUTH_COOKIE_SECRET."
else
  ok "Reusing existing HAVEN_AUTH_COOKIE_SECRET (signing secret not rotated)."
fi

# ---------------------------------------------------------------------------
# STEP 5. Credential and local domain prompts
# ---------------------------------------------------------------------------
prompt_secret() {
  local __var="$1" __label="$2" __silent="${3:-0}" __val=""
  if [[ -n "${!__var:-}" ]]; then
    ok "${__label}: already set."
    return 0
  fi
  if (( NON_INTERACTIVE )); then
    die "${__label} (${__var}) missing and --non-interactive was requested."
  fi
  while [[ -z "$__val" ]]; do
    if (( __silent )); then
      read -r -s -p "    Enter ${__label}: " __val < /dev/tty; echo
    else
      read -r -p "    Enter ${__label}: " __val < /dev/tty
    fi
    [[ -z "$__val" ]] && warn "Value cannot be empty."
  done
  printf -v "$__var" '%s' "$__val"
}

log "Configuring local network and API credentials..."
prompt_secret LOCAL_DOMAIN       "Local DNS Domain Name (e.g. yourhostname.com)" 0
prompt_secret OPENROUTER_API_KEY "OpenRouter API key" 1
prompt_secret RUNPOD_API_KEY     "RunPod API key" 1
prompt_secret RUNPOD_POD_ID      "RunPod pod ID"  0
prompt_secret RUNPOD_HOST        "RunPod MagicDNS (e.g., runpod-worker.tailXXXX.ts.net)" 0
prompt_secret PI_HOST            "Raspberry Pi MagicDNS (e.g., jarvis.tailXXXX.ts.net)" 0

# --- Opt-in TLS / ACME (docs/tls-acme-design.md section 8.1) ---------------
# Flags win over .env, .env wins over a prompt, and each question is skipped
# when its value already exists -- exactly how prompt_secret behaves. With
# TLS_ENABLED not yes, this block asks one question and stops.
tls_apply_flags
tls_prompt_flow
# Fail closed before any render or write: the render no longer carries the
# credentials, so `caddy validate` can no longer catch an empty value. This is
# the control that replaces it (docs/tls-acme-design.md section 4.7). No-op
# unless TLS is on AND AUTH_ENABLED=on.
tls_auth_fail_closed
case "${CANVAS_ENABLED:-off}" in
  off) ;;
  on)
    # shellcheck source=scripts/lib/canvas.sh
    source "${SCRIPT_DIR}/scripts/lib/canvas.sh"
    [[ "$APP_DIR" == /opt/haven && $EUID == 0 ]] ||
      die "Canvas requires Haven's canonical system installation."
    if ! tls_is_on || ! tls_auth_is_on; then
      die "Canvas requires TLS and Haven authentication."
    fi
    canvas_check_identity "$HAVEN_DATA_DIR/canvas_data" "${CANVAS_UID:-}" "${CANVAS_GID:-}" ||
      die "Provision the dedicated haven-canvas account and its private canvas_data directory."
    [[ "$CANVAS_UID" != "${HAVEN_UID:-}" && "$CANVAS_GID" != "${HAVEN_GID:-}" &&
       "${CANVAS_SESSION_KEY:-}" =~ ^[a-f0-9]{64}$ ]] ||
      die "Canvas requires its own UID/GID and a 32-byte hex Agent Server key."
    if [[ -z "${CANVAS_STATE_KEY:-}" ]]; then
      CANVAS_STATE_KEY="$(openssl rand -base64 32)" || die "Could not generate Canvas settings key."
    fi
    [[ "$CANVAS_STATE_KEY" =~ ^[A-Za-z0-9+/]{43}=$ ]] ||
      die "CANVAS_STATE_KEY must be a base64-encoded 32-byte settings key."
    TLS_HOSTS+=",canvas.$TLS_DOMAIN"
    ;;
  *) die "CANVAS_ENABLED must be on or off." ;;
esac
if tls_is_on; then
  event "tls_enabled" "domain=${TLS_DOMAIN}" "validation=${TLS_VALIDATION}" \
    "ca=$(tls_ca_label "${TLS_CA_URL}")"
elif tls_auth_is_on; then
  # The gate renders only on the HTTPS sites, which do not exist while TLS is
  # off, so AUTH_ENABLED=on gates nothing until TLS is enabled. warn() is
  # warning-only: it never changes this script's exit status.
  tls_auth_without_tls_warning
fi

# ---------------------------------------------------------------------------
# STEP 6. Find the GPU pod on the Tailscale network
# ---------------------------------------------------------------------------
log "Querying Tailscale mesh for peer '${PEER_HOSTNAME}'..."

TS_JSON=""
DISCOVERED_IP=""
# The matched peer's MagicDNS name. This is what .env records: a name is stable
# across pod recreation, an address is not.
DISCOVERED_DNS=""
PEER_ONLINE="false"
MATCHED_PEER=""

query_tailnet() {
    if TS_JSON="$(tailscale status --json 2>/dev/null)"; then
        BACKEND_STATE="$(printf '%s' "$TS_JSON" | jq -r '.BackendState // "Unknown"')"
        SELF_IP="$(printf '%s' "$TS_JSON" | jq -r '.Self.TailscaleIPs[]? | select(test("^100\\."))' | head -n1)"

        if [[ "$BACKEND_STATE" != "Running" ]]; then
            warn "Tailscale backend state is '${BACKEND_STATE}' (expected 'Running'). Run: sudo tailscale up"
        else
            ok "tailnet up; this node = ${SELF_IP:-unknown}"
        fi

        for _peer in $PEER_HOSTNAMES; do
            _ip="$(
                printf '%s' "$TS_JSON" | jq -r --arg peer "$_peer" '
                    (.Peer // {})
                    | to_entries
                    | map(.value)
                    | map(select(
                        ((.HostName // "") | ascii_downcase | contains($peer | ascii_downcase))
                        or ((.DNSName // "") | ascii_downcase | startswith(($peer | ascii_downcase) + "."))
                      ))
                    | sort_by((.Online // false) | not)
                    | .[0].TailscaleIPs[]? // empty
                  ' | grep -E '^100\.' | head -n1 || true
            )"

            [[ -z "$_ip" ]] && continue

            DISCOVERED_IP="$_ip"
            MATCHED_PEER="$_peer"
            # The peer's MagicDNS name, lowercased with its trailing dot
            # stripped: that is the form `tailscale ip -4 <name>` and the
            # container resolver both accept.
            DISCOVERED_DNS="$(
                printf '%s' "$TS_JSON" | jq -r --arg peer "$_peer" '
                    (.Peer // {}) | to_entries | map(.value)
                    | map(select(
                        ((.HostName // "") | ascii_downcase | contains($peer | ascii_downcase))
                        or ((.DNSName // "") | ascii_downcase | startswith(($peer | ascii_downcase) + "."))
                      ))
                    | sort_by((.Online // false) | not)
                    | .[0].DNSName // empty
                  ' 2>/dev/null | head -n1 | tr '[:upper:]' '[:lower:]' | sed 's/\.$//' || true
            )"
            PEER_ONLINE="$(
                printf '%s' "$TS_JSON" | jq -r --arg peer "$_peer" '
                    (.Peer // {}) | to_entries | map(.value)
                    | map(select(((.HostName // "") | ascii_downcase | contains($peer | ascii_downcase))))
                    | .[0].Online // false
                  ' 2>/dev/null || echo false
            )"
            break
        done
        unset _peer _ip
    else
        warn "'tailscale status --json' failed. Is tailscaled running?"
    fi
}

query_tailnet

# RunPod auto-wake is opt-in: only the exact values "1" or "true" in
# RUNPOD_AUTO_WAKE, or the --wake-runpod flag (this run only), enable it.
# The setting itself is written back to .env unchanged by the Step 8 rewrite.
RUNPOD_AUTO_WAKE="${RUNPOD_AUTO_WAKE:-0}"
WAKE_ENABLED=0
if (( WAKE_RUNPOD_FLAG )) || [[ "$RUNPOD_AUTO_WAKE" == "1" || "$RUNPOD_AUTO_WAKE" == "true" ]]; then
    WAKE_ENABLED=1
fi

if [[ "$PEER_ONLINE" != "true" && "$WAKE_ENABLED" != "1" ]]; then
    log "RunPod auto-wake disabled (RUNPOD_AUTO_WAKE=${RUNPOD_AUTO_WAKE}); not starting the GPU pod."
fi

if [[ "$PEER_ONLINE" != "true" && "$WAKE_ENABLED" == "1" ]]; then
    if [[ -n "${RUNPOD_API_KEY:-}" && -n "${RUNPOD_POD_ID:-}" ]]; then
        warn "Peer '${PEER_HOSTNAME}' is offline or missing. Checking RunPod status..."
        
        RUNPOD_STATUS=$(curl -s -X POST \
            -H "Content-Type: application/json" \
            -H "Authorization: Bearer ${RUNPOD_API_KEY}" \
            -d "{\"query\": \"query { pod(input: {podId: \\\"${RUNPOD_POD_ID}\\\"}) { id desiredStatus } }\"}" \
            https://api.runpod.io/graphql | jq -r '.data.pod.desiredStatus // "STOPPED"' 2>/dev/null || echo "UNKNOWN")

        if [ "$RUNPOD_STATUS" != "RUNNING" ]; then
            warn "RunPod worker is stopped. Sending start command for pod ${RUNPOD_POD_ID}..."
            curl -s -X POST \
                -H "Content-Type: application/json" \
                -H "Authorization: Bearer ${RUNPOD_API_KEY}" \
                -d "{\"query\": \"mutation { podResume(input: {podId: \\\"${RUNPOD_POD_ID}\\\"}) { id desiredStatus } }\"}" \
                https://api.runpod.io/graphql > /dev/null || warn "RunPod resume request failed; continuing."
        fi

        log "Waiting for worker to boot and join tailnet (up to 3 minutes)..."
        RETRIES=18
        WAIT_TIME=10
        
        for ((i=1; i<=RETRIES; i++)); do
            sleep $WAIT_TIME
            query_tailnet
            if [[ "$PEER_ONLINE" == "true" ]]; then
                ok "Peer '${MATCHED_PEER}' came online at ${DISCOVERED_IP}"
                break
            else
                warn "Still waiting for 'runpod-worker' to register (Attempt $i of $RETRIES)..."
            fi
        done
    else
        warn "RUNPOD_API_KEY or RUNPOD_POD_ID not set in .env; skipping auto-wake."
    fi
fi

if [[ -n "${DISCOVERED_IP:-}" ]]; then
    if [[ "$PEER_ONLINE" == "true" ]]; then
        ok "Peer '${MATCHED_PEER}' online at ${DISCOVERED_IP}"
    elif [[ "$WAKE_ENABLED" == "1" ]]; then
        ok "Peer '${MATCHED_PEER}' known at ${DISCOVERED_IP} (offline — worker did not respond to wake)"
    else
        ok "Peer '${MATCHED_PEER}' known at ${DISCOVERED_IP} (offline — auto-wake disabled)"
    fi
fi

# .env records the peer's MagicDNS NAME, never its address: the address changes
# whenever the pod is recreated, so a stored copy goes stale. An owner-set
# RUNPOD_HOST always wins; discovery only fills it in when it is empty.
if [[ -z "${RUNPOD_HOST:-}" && -n "${DISCOVERED_DNS:-}" ]]; then
    RUNPOD_HOST="$DISCOVERED_DNS"
    log "Recorded the pod's MagicDNS name as RUNPOD_HOST=${RUNPOD_HOST}"
elif [[ -z "${RUNPOD_HOST:-}" ]]; then
    warn "No MagicDNS name recorded: no peer (tried: ${PEER_HOSTNAMES}) was in the tailnet and RUNPOD_HOST is empty."
    warn "Set RUNPOD_HOST in .env to the pod's MagicDNS name, e.g. runpod-worker.tailXXXX.ts.net"
fi

if [[ -n "${DISCOVERED_IP:-}" && ! "$DISCOVERED_IP" =~ ^100\.([0-9]{1,3}\.){2}[0-9]{1,3}$ ]]; then
    warn "'${DISCOVERED_IP}' does not look like a 100.x.x.x mesh address."
fi

# --- OpenHands: workspace path and browser-reachable sandbox host ----------
# OPENHANDS_WORKSPACE is resolved by the shared helper above, from the
# environment, an existing env file, or the default sibling directory.
# AGENT_REPOS_DIR is resolved by the shared helper the same way. Refreshed near
# the start of every run by scripts/sync-agent-repos.sh, before .env is loaded.
if [[ -z "${OPENHANDS_SANDBOX_HOST:-}" ]]; then
  _default_ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}')"
  if (( NON_INTERACTIVE )); then
    OPENHANDS_SANDBOX_HOST="$_default_ip"
    warn "OPENHANDS_SANDBOX_HOST defaulted to ${OPENHANDS_SANDBOX_HOST}"
  else
    read -r -p "    Host your browser uses to reach this Pi (e.g. jarvis.lan) [${_default_ip}]: " OPENHANDS_SANDBOX_HOST < /dev/tty
    OPENHANDS_SANDBOX_HOST="${OPENHANDS_SANDBOX_HOST:-$_default_ip}"
  fi
  unset _default_ip
fi
[[ -n "$OPENHANDS_SANDBOX_HOST" ]] || die "OPENHANDS_SANDBOX_HOST could not be determined."

# ---------------------------------------------------------------------------
# STEP 7. Data folders
# ---------------------------------------------------------------------------
log "Ensuring persistent host mounts..."

for f in "$HAVEN_INSTALL_LOG" "$BACKUP_LOG"; do
  if [[ "$HAVEN_BACKUP_MODE" == "system" && "$f" == "$BACKUP_LOG" ]]; then
    # In system mode the backup log lives in the units' LogsDirectory=
    # (/var/log/haven-backup) and is written by the haven-backup account.
    # install.sh must not leave a root:root 0600 file the account cannot append
    # to: as root it repairs the ownership of an existing file; otherwise it
    # leaves the path to LogsDirectory=, which systemd creates and owns on the
    # first unit start. User mode is unchanged (the log is created 0600 by the
    # invoking account, below).
    # The repair makes the file readable by the account that writes it AND by
    # the status container's supplementary group (0640, group haven-backup).
    # It never widens the log to the world, and it converges an existing host on
    # the next deploy with no by-hand chmod or chown step.
    if [[ -e "$f" && "$(id -u)" == "0" ]]; then
      chown haven-backup:haven-backup "$f" 2>/dev/null || true
      chmod 640 "$f" 2>/dev/null || true
    fi
    continue
  fi
  [[ -e "$f" ]] || { : > "$f"; chmod 600 "$f"; }
  if [[ -d "$f" ]]; then
    warn "$(basename "$f") is a directory (created by an earlier Docker run). Replacing it."
    rmdir "$f" 2>/dev/null && : > "$f" && chmod 600 "$f"
  fi
done

mkdir -p "$HAVEN_CADDY_DATA_DIR"
chmod 700 "$HAVEN_CADDY_DATA_DIR"
mkdir -p "$HAVEN_HERMES_DATA_DIR"

# Private status-to-host verification transport. Never publish the status API
# or grant the verifier access to Docker/session credentials.
STATUS_VERIFY_DIR="${HAVEN_DATA_DIR}/status-verifier"
[[ ! -L "$STATUS_VERIFY_DIR" ]] || die "status verifier directory must not be a symlink"
if [[ "$(id -u)" == 0 ]]; then
  install -d -m 0700 "$STATUS_VERIFY_DIR"
  chown "$STATUS_UID:$DOCKER_GID" "$STATUS_VERIFY_DIR"
else
  [[ "$(id -u)" == "$STATUS_UID" ]] || die "status verifier directory requires installation as the configured status UID or root"
  install -d -m 0700 "$STATUS_VERIFY_DIR"
fi

mkdir -p "$OPENHANDS_STATE_DIR"
chmod 700 "$OPENHANDS_STATE_DIR"

mkdir -p "$RESTIC_CACHE_DIR"
# A root-invoked backup.sh -- the --init below and the first-backup prompt -- must
# not write into the cache the units use. Entries it creates are root:root and
# the haven-backup account can never write them: that is the shape of the
# 42-hour outage (a root-owned nested directory under the unit cache silently
# disabling every scheduled upload). run_backup() points a root run here instead.
BACKUP_ROOT_CACHE_DIR="${RESTIC_CACHE_DIR}-root"
if [[ "$HAVEN_BACKUP_MODE" == "system" && "$(id -u)" == "0" ]]; then
  mkdir -p "$BACKUP_ROOT_CACHE_DIR"
  chmod 700 "$BACKUP_ROOT_CACHE_DIR"
fi

for d in "$HAVEN_OLLAMA_DATA_DIR" "$HAVEN_WEBUI_DATA_DIR" "$HAVEN_HERMES_DATA_DIR"; do
  if [[ -d "$d" ]]; then
    ok "$d exists ($(du -sh "$d" 2>/dev/null | cut -f1 || echo '0') on disk) -- untouched."
  else
    mkdir -p "$d"
    ok "$d created."
  fi
done

# ---------------------------------------------------------------------------
# STEP 7b. The haven-admin console identity (ADR-0009, #378)
# ---------------------------------------------------------------------------
# The web console (admin/docker-compose.admin.yml) runs as the dedicated system
# account haven-admin. It belongs to no persona and nothing else uses its UID or
# GID: the agent accepts that UID on its socket, and the socket directory and
# socket carry that GID. The account is created once, like a persona account
# (UID = GID from the free system range, no home, no login, locked password),
# and validated on every deploy. It is never deleted, so its IDs are never
# reused.
#
# Allocation holds the persona provisioning lock on HAVEN_DATA_DIR and skips
# every ID in the persona reservation ledger, so the two never pick the same
# pair. A persona named "admin" maps to the same account name; its reservation
# makes this step refuse, and provision-persona.sh refuses an existing account
# that has no reservation.
#
# Fail-safe: any problem warns and leaves HAVEN_ADMIN_UID/GID empty. The console
# is then not deployed and the agent stays root-only. Never sudo, never dies.
ADMIN_IDENTITY_REASON=""
admin_identity_check() {  # validate the existing account; sets the IDs
  local account=haven-admin user group shadow passwd_entries group_entries
  local name uid gid home login_shell gname ggid members password used n
  user="$(getent passwd "$account")" || user=""
  group="$(getent group "$account")" || group=""
  if [[ -z "$user" || -z "$group" ]]; then
    ADMIN_IDENTITY_REASON=partial_identity; return 1
  fi
  IFS=: read -r name _ uid gid _ home login_shell <<< "$user"
  IFS=: read -r gname _ ggid members <<< "$group"
  shadow="$(getent shadow "$account")" || shadow=""
  IFS=: read -r _ password _ <<< "$shadow"
  if [[ "$name" != "$account" || "$gname" != "$account" ||
        ! "$uid" =~ ^[1-9][0-9]*$ || "$gid" != "$ggid" || ! "$gid" =~ ^[1-9][0-9]*$ ||
        "$home" != /nonexistent || "$login_shell" != /usr/sbin/nologin ||
        -n "$members" || ( "$password" != '!'* && "$password" != '*'* ) ]]; then
    ADMIN_IDENTITY_REASON=unexpected_account; return 1
  fi
  passwd_entries="$(getent passwd)" || passwd_entries=""
  group_entries="$(getent group)" || group_entries=""
  if [[ -z "$passwd_entries" || -z "$group_entries" ]]; then
    ADMIN_IDENTITY_REASON=nss; return 1
  fi
  # Nothing else may share the UID or GID, and the account is in no other group.
  if ! awk -F: -v a="$account" -v u="$uid" -v g="$gid" \
         '$1 != a && ($3 == u || $4 == g) {exit 1}' <<< "$passwd_entries" ||
     ! awk -F: -v a="$account" -v g="$gid" '
         $1 != a && $3 == g {exit 1}
         {n = split($4, m, ","); for (i = 1; i <= n; i++) if (m[i] == a) exit 1}
       ' <<< "$group_entries"; then
    ADMIN_IDENTITY_REASON=shared_id; return 1
  fi
  for used in "${ADMIN_RESERVED_IDS[@]}"; do
    if [[ "$used" == "$uid" || "$used" == "$gid" ]]; then
      ADMIN_IDENTITY_REASON=shared_id; return 1
    fi
  done
  for n in "${!ADMIN_LEDGER_IDS[@]}"; do
    if [[ "$n" == "$uid" || "$n" == "$gid" ]]; then
      ADMIN_IDENTITY_REASON=persona_id; return 1
    fi
  done
  HAVEN_ADMIN_UID="$uid" HAVEN_ADMIN_GID="$gid"
}

admin_identity_resolve() {  # under the lock: validate, or create then validate
  local account=haven-admin ledger="${HAVEN_DATA_DIR}/.persona-identities"
  local user group passwd_entries group_entries pname puid pgid candidate=""
  local -A taken=()
  ADMIN_LEDGER_IDS=()
  if [[ -e "$ledger" || -L "$ledger" ]]; then
    if [[ -L "$ledger" || ! -f "$ledger" || ! -r "$ledger" ]]; then
      ADMIN_IDENTITY_REASON=ledger; return 1
    fi
    while IFS=: read -r pname puid pgid; do
      if [[ "$pname" == admin ]]; then ADMIN_IDENTITY_REASON=persona_admin; return 1; fi
      if [[ "$puid" =~ ^[0-9]+$ ]]; then ADMIN_LEDGER_IDS[$puid]=1; fi
      if [[ "$pgid" =~ ^[0-9]+$ ]]; then ADMIN_LEDGER_IDS[$pgid]=1; fi
    done < "$ledger"
  fi
  user="$(getent passwd "$account")" || user=""
  group="$(getent group "$account")" || group=""
  if [[ -n "$user$group" ]]; then
    admin_identity_check
    return
  fi
  passwd_entries="$(getent passwd)" || passwd_entries=""
  group_entries="$(getent group)" || group_entries=""
  if [[ -z "$passwd_entries" || -z "$group_entries" ]]; then
    ADMIN_IDENTITY_REASON=nss; return 1
  fi
  [[ -x /usr/sbin/nologin ]] || { ADMIN_IDENTITY_REASON=nologin_missing; return 1; }
  while IFS=: read -r _ _ puid pgid _; do
    taken[${puid:-x}]=1 taken[${pgid:-x}]=1
  done <<< "$passwd_entries"
  while IFS=: read -r _ _ pgid _; do taken[${pgid:-x}]=1; done <<< "$group_entries"
  for puid in "${!ADMIN_LEDGER_IDS[@]}" "${ADMIN_RESERVED_IDS[@]}"; do taken[$puid]=1; done
  # The same low system range and the same both-namespace test as personas.
  for ((puid = 999; puid >= 100; puid--)); do
    if [[ -v "taken[$puid]" ]]; then continue; fi
    if [[ -z "$(getent passwd "$puid")$(getent group "$puid")" ]]; then
      candidate="$puid"; break
    fi
  done
  [[ -n "$candidate" ]] || { ADMIN_IDENTITY_REASON=no_free_id; return 1; }
  if ! groupadd --system --gid "$candidate" -- "$account" ||
     ! useradd --system --uid "$candidate" --gid "$candidate" --no-user-group \
         --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin -- "$account"; then
    ADMIN_IDENTITY_REASON=create_failed; return 1
  fi
  event "admin_identity_created" "uid=${candidate}"
  admin_identity_check
}

ensure_admin_identity() {
  local lock_fd id rc=0
  HAVEN_ADMIN_UID="" HAVEN_ADMIN_GID="" ADMIN_IDENTITY_REASON=""
  # Numbers other Haven identities already use, account or not.
  ADMIN_RESERVED_IDS=(0)
  for id in "${HAVEN_UID:-}" "${HAVEN_GID:-}" "${STATUS_UID:-}" "${STACK_GID:-}" \
            "${DOCKER_GID:-}" "${BACKUP_GROUP_GID_DEFAULT:-}" "${CANVAS_UID:-}" "${CANVAS_GID:-}"; do
    if [[ "$id" =~ ^[0-9]+$ ]]; then ADMIN_RESERVED_IDS+=("$id"); fi
  done
  declare -gA ADMIN_LEDGER_IDS=()
  if [[ "$(id -u)" != 0 ]]; then
    log "The haven-admin console identity needs root; the console is not deployed by this run."
    event "admin_identity_skipped" "reason=not_root"
    return 0
  fi
  if [[ -L "$HAVEN_DATA_DIR" || ! -d "$HAVEN_DATA_DIR" ]] ||
     ! exec {lock_fd}<"$HAVEN_DATA_DIR"; then
    ADMIN_IDENTITY_REASON=data_dir
  elif ! flock -x -w 60 "$lock_fd"; then
    exec {lock_fd}<&-
    ADMIN_IDENTITY_REASON=lock_busy
  else
    admin_identity_resolve || rc=$?
    exec {lock_fd}<&-
  fi
  if [[ -n "$ADMIN_IDENTITY_REASON" ]] || (( rc != 0 )); then
    HAVEN_ADMIN_UID="" HAVEN_ADMIN_GID=""
    warn "The haven-admin console identity is unusable (${ADMIN_IDENTITY_REASON:-error}); the console is not deployed and the admin agent stays root-only."
    event "admin_identity_failed" "reason=${ADMIN_IDENTITY_REASON:-error}"
    return 0
  fi
  ok "haven-admin console identity: uid=${HAVEN_ADMIN_UID} gid=${HAVEN_ADMIN_GID}"
  event "admin_identity_ok" "uid=${HAVEN_ADMIN_UID}"
  return 0
}
ensure_admin_identity || true
export HAVEN_ADMIN_UID HAVEN_ADMIN_GID

# ---------------------------------------------------------------------------
# STEP 8. Write .env
# ---------------------------------------------------------------------------
log "Writing ${ENV_FILE} ..."

TMP_ENV="$(mktemp "$(dirname -- "$ENV_FILE")/.env.XXXXXX")"
chmod 600 "$TMP_ENV"

cat > "$TMP_ENV" <<EOF
# ---------------------------------------------------------------------------
# GENERATED BY install.sh -- $(date -u +"%Y-%m-%dT%H:%M:%SZ")
# Contains live credentials. Never commit. Mode 0600.
# Re-run ./install.sh to regenerate; your values are preserved.
# ---------------------------------------------------------------------------
ENV_VERSION=${TARGET_ENV_VERSION}

# --- Local control plane & reverse proxy -----------------------------------
LOCAL_DOMAIN=${LOCAL_DOMAIN}

OLLAMA_MEM_LIMIT=${OLLAMA_MEM_LIMIT}
WEBUI_MEM_LIMIT=${WEBUI_MEM_LIMIT}
OLLAMA_CPUS=${OLLAMA_CPUS}
WEBUI_CPUS=${WEBUI_CPUS}
OLLAMA_CONTEXT_LENGTH=${OLLAMA_CONTEXT_LENGTH}
OLLAMA_NUM_PARALLEL=${OLLAMA_NUM_PARALLEL}
OLLAMA_MAX_LOADED_MODELS=${OLLAMA_MAX_LOADED_MODELS}
OLLAMA_KEEP_ALIVE=${OLLAMA_KEEP_ALIVE}
OLLAMA_FLASH_ATTENTION=${OLLAMA_FLASH_ATTENTION}
OLLAMA_KV_CACHE_TYPE=${OLLAMA_KV_CACHE_TYPE}

# --- Container image pins --------------------------------------------------
OLLAMA_IMAGE=${OLLAMA_IMAGE:-ollama/ollama:0.40.17@sha256:ccc42bcd3d5fcf7ab0d532b300382154e1a4da56fc666bdb313b78ebdd912754}
WEBUI_IMAGE=${WEBUI_IMAGE:-ghcr.io/open-webui/open-webui:v0.13.4@sha256:fe2e541eeb25a88fdcc95c046d10228ec7959c80af2c1019c6d53428cd6f3518}

# --- Status page identity --------------------------------------------------
STATUS_UID=${STATUS_UID}
DOCKER_GID=${DOCKER_GID}

# --- Open WebUI ------------------------------------------------------------
WEBUI_SECRET_KEY=${WEBUI_SECRET_KEY}
WEBUI_AUTH=${WEBUI_AUTH:-true}
RAG_EMBEDDING_MODEL=${RAG_EMBEDDING_MODEL:-sentence-transformers/all-MiniLM-L6-v2}
ENABLE_OPENAI_API=${ENABLE_OPENAI_API:-false}

# --- OpenRouter API --------------------------------------------------------
OPENROUTER_API_KEY=${OPENROUTER_API_KEY:-}
OPENROUTER_MODEL=${OPENROUTER_MODEL:-qwen/qwen-2.5-coder-32b-instruct}

# --- Cloud inference plane -------------------------------------------------
# The pod is named, not addressed: RUNPOD_HOST is its MagicDNS name and every
# consumer resolves it at use time. An owner-set value survives a re-run; the
# ${VAR:-default} form falls back to what STEP 6 discovered.
RUNPOD_HOST=${RUNPOD_HOST:-${DISCOVERED_DNS}}
PI_HOST=${PI_HOST}
PEER_HOSTNAME=${PEER_HOSTNAME}
PEER_HOSTNAMES=${PEER_HOSTNAMES}
RUNPOD_API_KEY=${RUNPOD_API_KEY}
RUNPOD_POD_ID=${RUNPOD_POD_ID}
RUNPOD_AUTO_WAKE=${RUNPOD_AUTO_WAKE}
VLLM_PORT=${VLLM_PORT:-8000}
VLLM_MODEL_NAME=${VLLM_MODEL_NAME:-Qwen/Qwen2.5-Coder-32B-Instruct-AWQ}
POD_WARMUP_TIMEOUT=${POD_WARMUP_TIMEOUT:-600} 
VLLM_DISPLAY_NAME=${VLLM_DISPLAY_NAME:-Qwen2.5-Coder-32B (RunPod)} 
VLLM_REQUEST_TIMEOUT=${VLLM_REQUEST_TIMEOUT:-900} 
VLLM_MAX_TOKENS=${VLLM_MAX_TOKENS:-4096} 
PIPE_LOG_LEVEL=${PIPE_LOG_LEVEL:-INFO}

# --- Hermes Agent system orchestrator -------------------------------------
HERMES_PORT=${HERMES_PORT:-8501}
HERMES_API_PORT=${HERMES_API_PORT:-8642}
HERMES_MEM_LIMIT=${HERMES_MEM_LIMIT:-2048m}
HERMES_CPUS=${HERMES_CPUS:-1.5}
# Dedicated non-root uid/gid for the Hermes image. No default is written: leaving
# these unset keeps the legacy uid 0. Set them during the account migration.
HAVEN_UID=${HAVEN_UID:-}
HAVEN_GID=${HAVEN_GID:-}

# --- Host paths (optional relocation) --------------------------------------
# All host paths resolve through scripts/lib/haven-env.sh. Left commented,
# they default to the deployment directory; uncomment to split the layout.
#HAVEN_APP_DIR=${APP_DIR}
#HAVEN_DATA_DIR=${DATA_DIR}
#HAVEN_LOG_DIR=${LOG_DIR}
#HAVEN_WORK_DIR=${WORK_DIR}


# The backup log the status service mounts read-only. WRITTEN, not commented:
# docker-compose.yml interpolates BACKUP_LOG fail-closed for that bind. The
# value is the one scripts/lib/haven-env.sh already resolved from the mode
# (user: $HAVEN_LOG_DIR/backup.log, system: the units' LogsDirectory=), so
# the reader cannot drift from the writer.
BACKUP_LOG=${BACKUP_LOG}

# The ONE supplementary group the status container is given, so it can read the
# backup log without the file becoming world-readable and without the service
# running as root. Scripts/lib/haven-env.sh does not resolve this setting;
# install.sh does, by NAME: the haven-backup group's gid in system mode (the
# log's group owner), and the container's own primary gid in user mode (which
# grants no new access). Written as ${VAR:-default} so an owner override
# survives every reinstall. docker-compose.yml fails closed if it is unset.
BACKUP_GROUP_GID=${BACKUP_GROUP_GID:-${BACKUP_GROUP_GID_DEFAULT}}

# --- OpenHands maintenance agent -------------------------------------------
OPENHANDS_PORT=${OPENHANDS_PORT:-3001}
OPENHANDS_WORKSPACE=${OPENHANDS_WORKSPACE}
# Read-only local copy of every non-fork repo you own. Mounted into Hermes at
# /agent-repos. Refreshed on every deploy by scripts/sync-agent-repos.sh.
AGENT_REPOS_DIR=${AGENT_REPOS_DIR}
OPENHANDS_SANDBOX_HOST=${OPENHANDS_SANDBOX_HOST}
OPENHANDS_STATE_DIR=${OPENHANDS_STATE_DIR}
OPENHANDS_IMAGE=${OPENHANDS_IMAGE:-docker.openhands.dev/openhands/openhands:1.10}
OPENHANDS_AGENT_IMAGE_REPOSITORY=${OPENHANDS_AGENT_IMAGE_REPOSITORY:-ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid}
OPENHANDS_AGENT_IMAGE_TAG=${OPENHANDS_AGENT_IMAGE_TAG:-1.37.1-python-hybrid.3}
$(installer_render_openhands_grace "${OPENHANDS_STARTUP_GRACE_SECONDS:-}")
OPENHANDS_LOG_ALL_EVENTS=${OPENHANDS_LOG_ALL_EVENTS:-false}
OPENHANDS_MEM_LIMIT=${OPENHANDS_MEM_LIMIT:-3g}
OPENHANDS_CPUS=${OPENHANDS_CPUS:-2.5}

# --- Agent Canvas public Developer persona -----------------------------------
CANVAS_ENABLED=${CANVAS_ENABLED:-off}
CANVAS_UID=${CANVAS_UID:-}
CANVAS_GID=${CANVAS_GID:-}
CANVAS_SESSION_KEY=${CANVAS_SESSION_KEY:-}
CANVAS_STATE_KEY=${CANVAS_STATE_KEY:-}
CANVAS_PASSWORD_HASH=$(tls_compose_escape "${CANVAS_PASSWORD_HASH:-}")

# --- haven-admin web console (ADR-0009, #378) --------------------------------
# The dedicated haven-admin account, validated by install.sh on every run (not
# a secret). Empty keeps the console undeployed and the admin agent root-only.
HAVEN_ADMIN_UID=${HAVEN_ADMIN_UID}
HAVEN_ADMIN_GID=${HAVEN_ADMIN_GID}

# --- Docker build-cache cap ------------------------------------------------
# haven-docker-prune.timer runs scripts/prune-docker-cache.sh daily at
# 04:35 to cap the Docker BUILD CACHE (cache only; never images, containers,
# volumes or bind-mounted data). This size is handed to whichever cap flag the
# local docker supports (--max-used-space, else --keep-storage).
HAVEN_BUILD_CACHE_CAP=${HAVEN_BUILD_CACHE_CAP:-15GB}

# --- Conversation prune (quarantine sweep) ---------------------------------
# Read by scripts/prune-conversations.sh (haven-prune.timer, daily 04:20).
# ALLOW_LEASE_LESS is written empty: a directory with no owner_lease.json is
# refused, never moved, unless the owner sets 1. QUARANTINE_RETENTION_DAYS is
# written as 90, so the quarantine root is bounded by default.
#
# RETENTION_DAYS uses ${VAR-default}, NOT ${VAR:-default}: an explicitly EMPTY
# value is the documented opt-out that restores the never-delete behaviour, so
# a reinstall must preserve it rather than silently re-enable deletion. Unset
# still yields 90. The script resolves the same way at run time, and it also
# reads 0 as an opt-out.
$(installer_render_prune_settings "${HAVEN_PRUNE_ALLOW_LEASE_LESS:-}" ${HAVEN_PRUNE_QUARANTINE_RETENTION_DAYS+"$HAVEN_PRUNE_QUARANTINE_RETENTION_DAYS"})

# --- Opt-in TLS / ACME (docs/tls-acme-design.md section 8.3) ---------------
# Paths, names and public values only. The DNS token itself is NOT here and
# never will be: only the path to the operator-owned 0600 root file.
TLS_ENABLED=${TLS_ENABLED:-no}
TLS_DOMAIN=${TLS_DOMAIN:-}
ACME_EMAIL=${ACME_EMAIL:-}
$(tls_render_acme_ca "${ACME_CA:-}")
TLS_VALIDATION=${TLS_VALIDATION:-dns}
ACME_DNS_PROVIDER=${ACME_DNS_PROVIDER:-cloudflare}
HAVEN_TLS_TOKEN_FILE=${HAVEN_TLS_TOKEN_FILE:-}
TLS_HOSTS=${TLS_HOSTS:-}
ACME_AUTO_HTTPS=${ACME_AUTO_HTTPS:-disable_redirects}
CADDY_IMAGE=${CADDY_IMAGE:-haven-caddy:2.11.9-dns}
# Login gate for the *.daemonhub.dev HTTPS sites. off by default: the rendered
# Caddyfile is then byte-identical to the one without the gate. Turn it on with
# AUTH_ENABLED=on plus HAVEN_AUTH_USER and a bcrypt HAVEN_AUTH_HASH.
AUTH_ENABLED=${AUTH_ENABLED:-off}
# The auth user and hash are escaped for Docker Compose: every literal dollar
# sign is doubled so Compose's env-file interpolation yields the operator's
# original bytes in the container (a raw bcrypt hash would lose its fragments).
# The normalizer is idempotent: it collapses doubled signs back to one, then
# escapes once, so a re-run is byte-identical and an already-escaped value is
# never quadrupled. (scripts/lib/tls.sh: tls_compose_escape.)
HAVEN_AUTH_USER=$(tls_compose_escape "${HAVEN_AUTH_USER:-}")
HAVEN_AUTH_HASH=$(tls_compose_escape "${HAVEN_AUTH_HASH:-}")
# The session cookie signing key. The installer generates a strong, per-host,
# random value when it is unset (STEP 4b, openssl rand -hex 32) and writes it
# here; it is never printed. Rotation is an explicit replacement of the value
# in this 0600 file -> every live session drops. (The command is spelled
# without backticks: this block is an unquoted heredoc, so a backtick would
# run at render time.)
HAVEN_AUTH_COOKIE_SECRET=$(tls_compose_escape "${HAVEN_AUTH_COOKIE_SECRET:-}")
# Session lifetime in seconds. The auth service defaults to 86400 (24h) when
# unset; the installer writes that default so the value is visible in the file.
HAVEN_AUTH_COOKIE_MAX_AGE=${HAVEN_AUTH_COOKIE_MAX_AGE:-86400}

# --- Zero-trace ------------------------------------------------------------
SCARF_NO_ANALYTICS=true
DO_NOT_TRACK=true
ANONYMIZED_TELEMETRY=false
EOF

# Retain unowned keys verbatim, including vendor settings. Never source the file
# or expose its contents. Canonicalize only the explicit platform alias list.
declare -A _haven_rendered_keys=()
# This known retired key has its own preserve-or-remove migration above/below;
# it is not an unowned vendor extension to blindly reappend.
_haven_rendered_keys[TAILSCALE_IP]=1
while IFS= read -r _line || [[ -n "$_line" ]]; do
  [[ "$_line" =~ ^([A-Za-z_][A-Za-z0-9_]*)= ]] || continue
  _haven_rendered_keys["${BASH_REMATCH[1]}"]=1
done < "$TMP_ENV"
if [[ -f "$ENV_FILE" ]]; then
  while IFS= read -r _line || [[ -n "$_line" ]]; do
    [[ "$_line" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)$ ]] || continue
    _k="${BASH_REMATCH[1]}"; _v="${BASH_REMATCH[2]}"
    _k="$(haven_key "$_k")"
    if [[ ! -v "_haven_rendered_keys[$_k]" ]]; then
      printf '%s=%s\n' "$_k" "$_v" >> "$TMP_ENV"
    fi
  done < "$ENV_FILE"
  unset _line _k _v
fi
unset _haven_rendered_keys _line
mv -f "$TMP_ENV" "$ENV_FILE"
chmod 600 "$ENV_FILE"
ok ".env written (0600)."

# ---------------------------------------------------------------------------
# STEP 8b. Render the TLS / non-TLS variants of the two managed files
# ---------------------------------------------------------------------------
# Both files are rendered from their .tmpl siblings, one managed region each,
# and the previous file is replaced rather than appended to, so a re-run is a
# no-op and a TLS-off run converges back to today's bytes. Validation gates the
# move: a bad render leaves the previous file in place. Certificates and the
# operator's token file are never read, moved or deleted here.
# A TLS DNS-01 render is validated with the DNS-capable proxy image, which this
# step therefore builds first (idempotent cache hit on a re-run). The image
# would otherwise not exist yet: STEP 9 `compose up` builds it.
#
# Canvas and the render. The supervisor rereads the rendered docker-compose.yml
# and Caddyfile on every start, so a start between this render and STEP 9
# `compose up` would run Canvas from a render whose proxy and networks are not
# up yet. A deploy that turns Canvas off stops and disables it here. A deploy
# that keeps it on leaves the running supervisor and its gates alone through
# pull and build, and installs a runtime drop-in whose ExecCondition skips every
# new start of the unit: a Restart= retry, a backup resume or a docker.service
# pull-in. canvas_stop_for_start stops Canvas and lifts the hold just before
# `compose up`, and STEP 9b starts it again as before. If the deploy dies in
# between, the hold stays in /run: Canvas keeps serving the previous deployment
# and is not started from the incomplete render until the next deploy or a
# reboot. If the hold cannot be written, Canvas is stopped here as before.
CANVAS_UNIT=haven-canvas.service
CANVAS_DEPLOY_HOLD="/run/systemd/system/${CANVAS_UNIT}.d/50-haven-deploy-hold.conf"
CANVAS_DEPLOY_HELD=0

canvas_hold_for_deploy() {
  mkdir -p -- "${CANVAS_DEPLOY_HOLD%/*}" &&
    printf '%s\n' '# Written by install.sh for the length of one deploy.' '[Service]' \
      "ExecCondition=/bin/sh -c 'echo \"Canvas start deferred until the Haven deploy starts the stack.\" >&2; exit 1'" \
      > "${CANVAS_DEPLOY_HOLD}.tmp" &&
    chmod 0644 -- "${CANVAS_DEPLOY_HOLD}.tmp" &&
    mv -f -- "${CANVAS_DEPLOY_HOLD}.tmp" "$CANVAS_DEPLOY_HOLD" &&
    systemctl daemon-reload && return 0
  rm -f -- "${CANVAS_DEPLOY_HOLD}.tmp" "$CANVAS_DEPLOY_HOLD"
  systemctl daemon-reload || true
  return 1
}

canvas_before_render() {
  if [[ "${CANVAS_ENABLED:-off}" == off ]]; then
    systemctl stop "$CANVAS_UNIT" || die "Could not stop the Canvas supervisor before rendering."
    systemctl disable "$CANVAS_UNIT" || die "Could not disable Canvas at boot."
  elif canvas_hold_for_deploy; then
    CANVAS_DEPLOY_HELD=1
    log "Canvas keeps running through pull and build; new starts wait for the stack."
  else
    warn "Could not defer Canvas starts; stopping Canvas for the whole deploy."
    systemctl stop "$CANVAS_UNIT" || die "Could not stop the Canvas supervisor before rendering."
  fi
}

canvas_stop_for_start() {
  systemctl stop "$CANVAS_UNIT" || return 1
  rm -f -- "$CANVAS_DEPLOY_HOLD" && systemctl daemon-reload
}

if [[ "$APP_DIR" == /opt/haven && $EUID == 0 ]] && (( ! NO_START )) &&
   systemctl cat "$CANVAS_UNIT" >/dev/null 2>&1; then
  canvas_before_render
fi
tls_render_and_install

# Keep an owner's legacy TAILSCALE_IP value byte-for-byte. STEP 2b refused to
# migrate it because it did not match the address RUNPOD_HOST resolves to, so
# it may be the owner's only record of that peer. It is re-appended verbatim,
# under a comment that says nothing reads it.
if [[ -n "${_TAILSCALE_IP_PRESERVED:-}" ]]; then
  {
    printf '\n# Legacy value kept verbatim from the previous .env. No component reads it\n'
    printf '# any more: the MagicDNS name RUNPOD_HOST is resolved at use time.\n'
    printf 'TAILSCALE_IP=%s\n' "$_TAILSCALE_IP_PRESERVED"
  } >> "$ENV_FILE"
fi


# ---------------------------------------------------------------------------
# STEP 9. Launch
# ---------------------------------------------------------------------------
hr
log "Preparing the OpenHands workspace..."
if (( NON_INTERACTIVE )); then
  "${APP_DIR}/scripts/setup-agent-workspace.sh" --non-interactive \
    || warn "Agent workspace setup failed; OpenHands will not start until it exists."
else
  "${APP_DIR}/scripts/setup-agent-workspace.sh" \
    || warn "Agent workspace setup failed; OpenHands will not start until it exists."
fi

prepare_openhands_workspace() {
  # -n: fail instead of prompting for a password, so CI never hangs.
  local SUDO=(sudo)
  if (( NON_INTERACTIVE )); then SUDO=(sudo -n); fi
  if ! command -v setfacl >/dev/null 2>&1; then
    "${SUDO[@]}" apt-get install -y acl || return 1
  fi
  local img="${OPENHANDS_AGENT_IMAGE_REPOSITORY:-ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid}:${OPENHANDS_AGENT_IMAGE_TAG:-1.37.1-python-hybrid.3}"
  docker pull -q "$img" >/dev/null || return 1
  local uid
  uid="$(docker run --rm --entrypoint id "$img" -u openhands)" || return 1
  [[ -d "$OPENHANDS_WORKSPACE/.git" ]] || return 1
  mkdir -p "$OPENHANDS_WORKSPACE/project" "$OPENHANDS_WORKSPACE/conversations"
  # The overlay bind-mounts this file at /etc/gitconfig. The mount source must
  # exist before docker starts the sandbox, or docker creates a DIRECTORY in its
  # place. 0644 so the sandbox uid can read it; re-running rewrites it.
  install -m 0644 "${APP_DIR}/openhands/sandbox-gitconfig" \
    "$OPENHANDS_WORKSPACE/.sandbox-gitconfig" || return 1
  "${SUDO[@]}" chown -R "${STATUS_UID}:${STACK_GID}" "$OPENHANDS_WORKSPACE/project" "$OPENHANDS_WORKSPACE/conversations" "$OPENHANDS_WORKSPACE/.sandbox-gitconfig" || return 1
  "${SUDO[@]}" setfacl -R -m "u:${uid}:rwx" "$OPENHANDS_WORKSPACE" || return 1
  "${SUDO[@]}" setfacl -R -d -m "u:${uid}:rwx" "$OPENHANDS_WORKSPACE" || return 1
  # Keep agent runtime folders out of the clone's git status
  local ex="$OPENHANDS_WORKSPACE/.git/info/exclude" d
  for d in conversations/ project/ .sandbox-gitconfig; do grep -qxF "$d" "$ex" 2>/dev/null || echo "$d" >> "$ex"; done
  ok "OpenHands workspace ready for sandbox uid ${uid}."
}
prepare_openhands_workspace || warn "OpenHands workspace ACLs not applied (needs sudo). Re-run ./install.sh interactively, then check with ./doctor.sh"

# ---------------------------------------------------------------------------
# STEP 9a. Install and enable the boot firewall unit
# ---------------------------------------------------------------------------
# STEP 9b applies the DOCKER-USER rules for this run, but Docker recreates an
# empty DOCKER-USER chain on every boot, so those rules are gone after a reboot.
# haven-firewall.service re-applies them at boot. scripts/bootstrap.sh has
# always installed and enabled it; the deploy path did not, so a host deployed
# for weeks could reboot with an empty chain. Install it on every deploy.
#
# This sits before the --no-start exit so both paths install the unit. Enable
# ONLY: STEP 9b already applied the rules, this is boot persistence, so no
# --now, no start and no restart.
#
# Fail-safe, never fail-closed: it never calls sudo, never dies and never
# changes this script's exit status. Without root, systemctl or the unit
# template it warns and records an event.
#
# HAVEN_SYSTEMD_UNIT_DIR is a HARNESS-ONLY override for
# scripts/test-install-health.sh, which installs into a scratch directory. Do
# not document it: it is not in .env.example and not in STEP 8's .env template.
install_firewall_unit() {
  local unit="haven-firewall.service"
  local unit_dir="${HAVEN_SYSTEMD_UNIT_DIR:-/etc/systemd/system}"
  local source_file="${APP_DIR}/deploy/${unit}"
  local target_file="${unit_dir}/${unit}"
  local was_enabled=0

  if [[ "$(id -u)" != "0" ]]; then
    warn "haven-firewall.service needs root to install into ${unit_dir}; not calling sudo."
    warn "Re-run ./install.sh as root so the boot firewall unit is installed and enabled."
    event "sandbox_firewall_unit_failed" "reason=not_root"
    return 0
  fi

  if ! command -v systemctl >/dev/null 2>&1; then
    warn "systemctl is unavailable; install and enable ${unit} by hand."
    event "sandbox_firewall_unit_failed" "reason=systemctl_missing"
    return 0
  fi

  if [[ ! -f "$source_file" ]]; then
    warn "Missing firewall unit file: ${source_file}"
    event "sandbox_firewall_unit_failed" "reason=template_missing"
    return 0
  fi

  if ! install -m 0644 "$source_file" "${target_file}.tmp"; then
    rm -f "${target_file}.tmp"
    warn "Could not stage ${unit} in ${unit_dir}."
    event "sandbox_firewall_unit_failed" "reason=copy_failed"
    return 0
  fi
  if ! mv -f "${target_file}.tmp" "$target_file"; then
    warn "Could not move ${unit} into ${unit_dir}."
    event "sandbox_firewall_unit_failed" "reason=move_failed"
    return 0
  fi

  if ! systemctl daemon-reload; then
    warn "system daemon reload failed; ${unit} is installed but may not be visible yet."
    event "sandbox_firewall_unit_failed" "reason=daemon_reload"
    return 0
  fi

  if systemctl is-enabled "$unit" >/dev/null 2>&1; then
    was_enabled=1
  fi

  if ! systemctl enable "$unit" >/dev/null 2>&1; then
    warn "Could not enable ${unit}; boot firewall persistence is not in place."
    event "sandbox_firewall_unit_failed" "reason=enable"
    return 0
  fi

  if [[ "$(systemctl is-enabled "$unit" 2>/dev/null)" != "enabled" ]]; then
    warn "${unit} is installed but not enabled; the boot firewall rules stay off."
    event "sandbox_firewall_unit_failed" "reason=not_enabled"
    return 0
  fi

  if (( was_enabled )); then
    ok "${unit} already enabled (boot firewall persistence in place)."
  else
    ok "Installed and enabled ${unit} (boot firewall persistence)."
  fi
  event "sandbox_firewall_unit_installed"
  return 0
}

# ---------------------------------------------------------------------------
# STEP 9a-1. Re-apply the headless-deploy wiring (system unit + polkit rule)
# ---------------------------------------------------------------------------
# scripts/bootstrap.sh installs these ONCE, on a fresh device. Until now that was
# the only install path, so a later fix to either file never reached a host that
# had already been bootstrapped. On 2026-10-22 the host enforced a stale
# TimeoutStartSec=20min against the tree's 45min and SIGTERM'd a deploy
# mid-build; the raise had to be copied over by hand.
#
# Re-applying on every deploy closes that gap: the files here are tracked and
# review-gated, so the host always matches the tree it is deploying.
#
# SELF-REFERENCE IS SAFE AND INTENDED. During a deploy this script runs INSIDE a
# running instance of this very unit. The running instance keeps the
# configuration it loaded; overwriting the file plus `systemctl daemon-reload`
# only changes what the NEXT instantiation starts with. The current deploy is
# unaffected, and the new content takes effect from the next deploy.
#
# NEVER enable and NEVER start the unit: it is an instantiated template, and the
# polkit rule grants only `start` of `haven-deploy@<40-hex>.service`. No
# `Restart=` policy is added either (incident B1).
#
# Both functions sit before the --no-start exit so both paths place the files,
# and neither is gated on HAVEN_BACKUP_MODE: this is not backup related.
#
# Fail-safe, never fail-closed: no sudo, never dies and never changes this
# script's exit status. A failed copy leaves the previous file in place, so the
# host keeps working with the unit it already has.
#
# HAVEN_SYSTEMD_UNIT_DIR and HAVEN_POLKIT_RULES_DIR are the HARNESS-ONLY
# overrides for scripts/test-deploy-wiring-install.sh, which installs into
# scratch directories. Do not document them.
install_deploy_unit() {
  local unit="haven-deploy@.service"
  local unit_dir="${HAVEN_SYSTEMD_UNIT_DIR:-/etc/systemd/system}"
  local source_file="${APP_DIR}/deploy/${unit}"
  local target_file="${unit_dir}/${unit}"

  if [[ "$(id -u)" != "0" ]]; then
    warn "${unit} needs root to install into ${unit_dir}; not calling sudo."
    warn "Re-run ./install.sh as root so the headless-deploy unit is re-applied."
    event "deploy_unit_install_failed" "reason=not_root"
    return 0
  fi

  if ! command -v systemctl >/dev/null 2>&1; then
    warn "systemctl is unavailable; install ${unit} by hand."
    event "deploy_unit_install_failed" "reason=systemctl_missing"
    return 0
  fi

  if [[ ! -f "$source_file" ]]; then
    warn "Missing deploy unit file: ${source_file}"
    event "deploy_unit_install_failed" "reason=template_missing"
    return 0
  fi

  if ! install -m 0644 "$source_file" "${target_file}.tmp"; then
    rm -f "${target_file}.tmp"
    warn "Could not stage ${unit} in ${unit_dir}."
    event "deploy_unit_install_failed" "reason=copy_failed"
    return 0
  fi
  if ! mv -f "${target_file}.tmp" "$target_file"; then
    warn "Could not move ${unit} into ${unit_dir}."
    event "deploy_unit_install_failed" "reason=move_failed"
    return 0
  fi

  if ! systemctl daemon-reload; then
    warn "system daemon reload failed; ${unit} is installed but may not be visible yet."
    event "deploy_unit_install_failed" "reason=daemon_reload"
    return 0
  fi

  ok "Re-applied ${unit} (never enabled; effective from the next deploy)."
  event "deploy_unit_installed"
  return 0
}

# The polkit rule is copied byte-identical from the tree: it grants `start` of one
# unit shape and nothing else. The first existing rules directory wins, in the
# same order scripts/bootstrap.sh probes.
install_deploy_polkit_rule() {
  local rule="50-haven-deploy.rules"
  local source_file="${APP_DIR}/deploy/${rule}"
  local polkit_dir="" target_file="" d

  if [[ "$(id -u)" != "0" ]]; then
    warn "${rule} needs root to install; not calling sudo."
    warn "Re-run ./install.sh as root so the deploy polkit rule is re-applied."
    event "deploy_polkit_rule_install_failed" "reason=not_root"
    return 0
  fi

  if ! command -v systemctl >/dev/null 2>&1; then
    warn "systemctl is unavailable; install ${rule} and reload polkit by hand."
    event "deploy_polkit_rule_install_failed" "reason=systemctl_missing"
    return 0
  fi

  for d in ${HAVEN_POLKIT_RULES_DIR:+"$HAVEN_POLKIT_RULES_DIR"} \
           /etc/polkit-1/rules.d /usr/share/polkit-1/rules.d; do
    if [[ -d "$d" ]]; then polkit_dir="$d"; break; fi
  done
  if [[ -z "$polkit_dir" ]]; then
    warn "No polkit rules directory found; install ${rule} by hand."
    event "deploy_polkit_rule_install_failed" "reason=rules_dir_missing"
    return 0
  fi

  if [[ ! -f "$source_file" ]]; then
    warn "Missing polkit rule file: ${source_file}"
    event "deploy_polkit_rule_install_failed" "reason=template_missing"
    return 0
  fi

  target_file="${polkit_dir}/${rule}"
  if ! install -m 0644 "$source_file" "${target_file}.tmp"; then
    rm -f "${target_file}.tmp"
    warn "Could not stage ${rule} in ${polkit_dir}."
    event "deploy_polkit_rule_install_failed" "reason=copy_failed"
    return 0
  fi
  if ! mv -f "${target_file}.tmp" "$target_file"; then
    warn "Could not move ${rule} into ${polkit_dir}."
    event "deploy_polkit_rule_install_failed" "reason=move_failed"
    return 0
  fi

  if ! { systemctl reload polkit || systemctl restart polkit; }; then
    warn "Could not reload polkit; reload it by hand: systemctl reload polkit"
    event "deploy_polkit_rule_install_failed" "reason=polkit_reload"
    return 0
  fi

  ok "Re-applied ${rule} into ${polkit_dir} (0644)."
  event "deploy_polkit_rule_installed"
  return 0
}

# ---------------------------------------------------------------------------
# STEP 9a-2. Install and enable the prune units (conversations and Docker cache)
# ---------------------------------------------------------------------------
# Two timers, two independent daily jobs, installed together:
#   * haven-prune.timer        (04:20) quarantines stale OpenHands
#     conversations. It QUARANTINES and never deletes them. install.sh also runs
#     the script once after the stack is up (run_prune_catch_up), catch-up only.
#   * haven-docker-prune.timer (04:35) caps the Docker BUILD CACHE so
#     repeated rebuilds of the multi-GB stack images cannot fill the disk. It is
#     cache only: no images, containers, volumes or bind-mounted data.
#
# UNCONDITIONAL: this is not gateable and must never appear inside the backup
# gate, because pruning is unrelated to whether backups are configured. It sits
# before the --no-start exit so both deploy paths install the timers.
#
# Fail-safe, never fail-closed: it never calls sudo, never dies and never
# changes this script's exit status. Without root, systemctl or the unit
# template it warns and records an event.
#
# HAVEN_SYSTEMD_UNIT_DIR is the same HARNESS-ONLY override the firewall step
# uses for scripts/test-install-health.sh; it is not documented anywhere else.
install_prune_scheduler() {
  local unit timer
  local unit_dir="${HAVEN_SYSTEMD_UNIT_DIR:-/etc/systemd/system}"
  local units=(haven-prune.service haven-prune.timer \
               haven-docker-prune.service haven-docker-prune.timer)
  local timers=(haven-prune.timer haven-docker-prune.timer)

  if [[ "$(id -u)" != "0" ]]; then
    warn "The prune units need root to install into ${unit_dir}; not calling sudo."
    warn "Re-run ./install.sh as root so the daily conversation prune is scheduled."
    event "prune_schedule_failed" "reason=not_root"
    return 0
  fi

  if ! command -v systemctl >/dev/null 2>&1; then
    warn "systemctl is unavailable; install and enable haven-prune.timer by hand."
    event "prune_schedule_failed" "reason=systemctl_missing"
    return 0
  fi

  for unit in "${units[@]}"; do
    if [[ ! -f "${APP_DIR}/deploy/${unit}" ]]; then
      warn "Missing prune unit file: ${APP_DIR}/deploy/${unit}"
      event "prune_schedule_failed" "reason=template_missing" "unit=${unit}"
      return 0
    fi
  done

  for unit in "${units[@]}"; do
    local source_file="${APP_DIR}/deploy/${unit}"
    local target_file="${unit_dir}/${unit}"
    if ! install -m 0644 "$source_file" "${target_file}.tmp"; then
      rm -f "${target_file}.tmp"
      warn "Could not stage ${unit} in ${unit_dir}."
      event "prune_schedule_failed" "reason=copy_failed" "unit=${unit}"
      return 0
    fi
    if ! mv -f "${target_file}.tmp" "$target_file"; then
      warn "Could not move ${unit} into ${unit_dir}."
      event "prune_schedule_failed" "reason=move_failed" "unit=${unit}"
      return 0
    fi
  done

  if ! systemctl daemon-reload; then
    warn "system daemon reload failed; the prune units may not be visible yet."
    event "prune_schedule_failed" "reason=daemon_reload"
    return 0
  fi

  # enable and start are separate calls on purpose: scripts/test-install-health.sh
  # asserts that no "enable --now" appears in this script's systemctl argv.
  # Every failure path here warns, names the unit and returns 0: a prune
  # schedule can never fail a deploy.
  for timer in "${timers[@]}"; do
    if ! systemctl enable "$timer" >/dev/null 2>&1; then
      warn "Could not enable ${timer}; that daily prune is not scheduled."
      event "prune_schedule_failed" "reason=enable" "unit=${timer}"
      return 0
    fi
    if ! systemctl start "$timer" >/dev/null 2>&1; then
      warn "Could not start ${timer}; it is enabled but not running."
      event "prune_schedule_failed" "reason=start" "unit=${timer}"
      return 0
    fi
    if [[ "$(systemctl is-enabled "$timer" 2>/dev/null)" != "enabled" ]]; then
      warn "${timer} is installed but not enabled."
      event "prune_schedule_failed" "reason=not_enabled" "unit=${timer}"
      return 0
    fi
    if [[ "$(systemctl is-active "$timer" 2>/dev/null)" != "active" ]]; then
      warn "${timer} is enabled but not active."
      event "prune_schedule_failed" "reason=not_active" "unit=${timer}"
      return 0
    fi
  done

  ok "Installed and enabled haven-prune.timer (daily conversation prune) and haven-docker-prune.timer (daily Docker build-cache cap)."
  event "prune_schedule_installed"
  return 0
}

# Catch-up prune: the timer above is the primary mechanism. This one-shot call
# exists only for a host that was off or had not re-deployed for a while, so the
# tree is swept once after the stack comes up. It never dies and never changes
# this script's exit status.
run_prune_catch_up() {
  local script="${APP_DIR}/scripts/prune-conversations.sh"

  if [[ ! -f "$script" ]]; then
    warn "Catch-up prune skipped: ${script} is not installed."
    event "prune_catch_up_skipped" "reason=script_missing"
    return 0
  fi

  if ! bash "$script"; then
    warn "Catch-up prune failed; the daily timer will retry. Nothing was deleted."
    event "prune_catch_up_failed"
    return 0
  fi

  ok "Catch-up conversation prune completed (quarantine only)."
  event "prune_catch_up_completed"
  return 0
}

# ---------------------------------------------------------------------------
# STEP 9a-3. Install and declare the pre_tool_call secret-guard hook
# ---------------------------------------------------------------------------
# The guard (hermes/agent-hooks/secret-guard.py) is tracked source; on the host
# it is inert until it is placed under a profile AND declared in that profile's
# config.yaml. Nothing declared it before, so it never ran.
#
# Two halves, both per profile present under ${HAVEN_HERMES_DATA_DIR}/profiles:
#   1. place the file at profiles/<p>/agent-hooks/secret-guard.py, mode 0755
#      (the runtime executes it, so 0644 is dead weight);
#   2. declare it through the SUPPORTED path only -- `hermes config get` then
#      `hermes config set`. There is no `hermes hooks add` verb. `config set`
#      on hooks.pre_tool_call REPLACES the list, so the current value is read
#      first, the guard entry is appended to it, and the whole list is written
#      back: a peer hook is never dropped.
#
# The `command` written is the CONTAINER path (/root/.hermes/profiles/<p>/...),
# because that is the path the runtime executes. hermes_data is bind-mounted at
# /root/.hermes (hermes/docker-compose.hermes.yml), so HERMES_HOME points the
# CLI at that same tree on the host.
#
# TWO TRANSPORTS, resolved once before the loop:
#   1. a `hermes` CLI on the host PATH -- run it directly with
#      HERMES_HOME=${HAVEN_HERMES_DATA_DIR} so it sees the bind-mounted tree;
#   2. otherwise, if `docker` exists and the `hermes-agent` container reports
#      State.Running=true -- run the SAME calls inside that container through
#      `docker exec` and the absolute in-container CLI path
#      (/opt/hermes-agent/.hermes/bin/hermes). No host HERMES_HOME is passed in:
#      the container's own /root/.hermes profile root already points at the
#      bind mount.
# Neither transport available: warn and record reason=hermes_missing, leaving
# the host exactly as it was.
#
# On a fresh boot STEP 9a-3 runs BEFORE `docker compose up`, so the container
# does not exist yet and only the skip is possible there. The skip sets
# SECRET_GUARD_HOOK_RETRY_AFTER_START=1, and install.sh calls this function a
# second time right after the stack starts. The second call is a no-op when the
# first one had a transport.
#
# Idempotent by CONTENT, not just by presence: an installed file whose bytes and
# mode already match is left untouched, because the consent allowlist records
# the script's mtime -- rewriting the same bytes every deploy would silently
# invalidate the owner's approval. A second run installs nothing, writes no
# config and leaves the tree byte-identical.
#
# Consent is NOT granted here. hooks_auto_accept is never set: the owner grants
# it per profile (TTY approval, or --accept-hooks / HERMES_ACCEPT_HOOKS=1 for one
# run). An unconsented hook is skipped with a visible warning, by design.
#
# Fail-safe, never fail-closed: no sudo, never dies, never changes this script's
# exit status. A missing CLI, a missing profiles dir, an unreadable config or a
# failed `config get/set` warns and records an event, leaving the host exactly
# as it was.
install_secret_guard_hook() {
  local source_file="${APP_DIR}/hermes/agent-hooks/secret-guard.py"
  local profiles_root="${HAVEN_HERMES_DATA_DIR}/profiles"
  local guard_name="secret-guard.py"
  local profile_dir profile target_dir target config_file existing merged
  local container_command installed=0 declared=0 skipped=0
  local transport="none" container_cli="/opt/hermes-agent/.hermes/bin/hermes"
  local get_rc set_rc

  SECRET_GUARD_HOOK_RETRY_AFTER_START=0

  if [[ ! -f "$source_file" ]]; then
    warn "Missing tracked secret guard: ${source_file}; nothing to install."
    event "secret_guard_hook_failed" "reason=template_missing"
    return 0
  fi

  # The runtime uid owns hermes_data, so it can plant a symlink on this path.
  # Root must never write the guard through one (ADR-0010).
  if [[ -L "$profiles_root" ]]; then
    warn "${profiles_root} is a symlink; refusing to install the secret guard through it."
    event "secret_guard_hook_skipped" "reason=symlink_on_path"
    return 0
  fi

  if [[ ! -d "$profiles_root" ]]; then
    warn "No Hermes profiles under ${profiles_root} yet; secret guard not installed."
    event "secret_guard_hook_skipped" "reason=no_profiles"
    return 0
  fi

  # Resolve the transport ONCE, before the profile loop. The `command -v` probes
  # are guarded so `set -e` cannot trip on a missing binary.
  if command -v hermes >/dev/null 2>&1; then
    transport="host"
  elif command -v docker >/dev/null 2>&1 \
    && [[ "$(docker inspect -f '{{.State.Running}}' hermes-agent 2>/dev/null)" == "true" ]]; then
    transport="docker"
  fi

  if [[ "$transport" == "none" ]]; then
    warn "No hermes transport: neither a host hermes CLI nor a running hermes-agent container."
    warn "The secret guard cannot be declared in any profile yet."
    warn "It is declared on the next deploy once either is available: hermes -p <profile> config set hooks.pre_tool_call ..."
    event "secret_guard_hook_failed" "reason=hermes_missing"
    SECRET_GUARD_HOOK_RETRY_AFTER_START=1
    return 0
  fi

  for profile_dir in "$profiles_root"/*/; do
    [[ -d "$profile_dir" ]] || continue
    profile="$(basename -- "$profile_dir")"
    case "$profile" in .*) continue ;; esac

    target_dir="${profile_dir%/}/agent-hooks"
    target="${target_dir}/${guard_name}"

    # profiles/<p>/ belongs to the runtime uid, which can swap any of these for
    # a symlink. Refuse rather than let root write through it; doctor and the
    # post-install integrity check report the profile as drifted (ADR-0010).
    if [[ -L "${profile_dir%/}" || -L "$target_dir" || -L "$target" ]]; then
      warn "Profile '${profile}': a symlink sits on the secret guard path; refusing to write through it."
      event "secret_guard_hook_skipped" "reason=symlink_on_path" "profile=${profile}"
      skipped=$(( skipped + 1 ))
      continue
    fi

    # 1. Place the guard, 0755 in a root-owned 0755 directory. The runtime MUST
    # be able to read and execute it -- it runs as HAVEN_UID, which is not
    # root on a migrated host -- while the directory stays unwritable to that
    # uid, so the agent cannot replace the guard that constrains it.
    if [[ -f "$target" && "$(stat -c '%a' "$target" 2>/dev/null)" == "755" ]] \
       && cmp -s "$source_file" "$target"; then
      :
    else
      if ! install -d -m 0755 "$target_dir" \
         || ! install -m 0755 "$source_file" "$target"; then
        warn "Could not install the secret guard for profile '${profile}' at ${target}."
        event "secret_guard_hook_failed" "reason=install_failed" "profile=${profile}"
        continue
      fi
    fi
    installed=$(( installed + 1 ))

    # 2. Declare it in this profile's config, read-then-append-then-write.
    config_file="${profile_dir%/}/config.yaml"
    if [[ ! -f "$config_file" || ! -r "$config_file" ]]; then
      warn "Profile '${profile}' has no readable config.yaml; secret guard not declared."
      event "secret_guard_hook_skipped" "reason=config_unreadable" "profile=${profile}"
      skipped=$(( skipped + 1 ))
      continue
    fi

    container_command="/root/.hermes/profiles/${profile}/agent-hooks/${guard_name}"

    get_rc=0
    if [[ "$transport" == "docker" ]]; then
      existing="$(docker exec hermes-agent "$container_cli" \
        -p "$profile" config get hooks.pre_tool_call --json 2>&1)" || get_rc=$?
    else
      existing="$(HERMES_HOME="$HAVEN_HERMES_DATA_DIR" \
        hermes -p "$profile" config get hooks.pre_tool_call --json 2>&1)" || get_rc=$?
    fi
    # Hermes exits 1 for an absent key. Accept only that exact diagnostic;
    # transport, permission, parse and all other errors must not erase hooks.
    # Keep diagnostics captured (never log config values or raw CLI output).
    if (( get_rc == 1 )) && [[ "$existing" == 'Config key not set: hooks.pre_tool_call' ]]; then
      existing='[]'
      get_rc=0
    fi
    if (( get_rc != 0 )); then
      warn "Could not read hooks.pre_tool_call for profile '${profile}'; not declared."
      event "secret_guard_hook_failed" "reason=config_get_failed" "profile=${profile}"
      skipped=$(( skipped + 1 ))
      continue
    fi

    if printf '%s' "$existing" | jq -e --arg cmd "$container_command" \
        'type == "array" and any(.[]?; type == "object" and (.command? // "") == $cmd)' \
        >/dev/null 2>&1; then
      declared=$(( declared + 1 ))
      continue
    fi

    # A value that is neither a list nor null is a shape this step does not
    # understand; refuse rather than overwrite a peer hook.
    if ! printf '%s' "$existing" | jq -e 'type == "array" or . == null' >/dev/null 2>&1; then
      warn "hooks.pre_tool_call for profile '${profile}' is not a list; refusing to replace it."
      event "secret_guard_hook_skipped" "reason=unexpected_config_shape" "profile=${profile}"
      skipped=$(( skipped + 1 ))
      continue
    fi

    if ! merged="$(printf '%s' "$existing" | jq -c --arg cmd "$container_command" \
        '((if type == "array" then . else [] end) + [{"command": $cmd, "matcher": ".*", "timeout": 10, "fail_closed": true}])')"; then
      warn "Could not build the hooks.pre_tool_call list for profile '${profile}'."
      event "secret_guard_hook_failed" "reason=config_merge_failed" "profile=${profile}"
      skipped=$(( skipped + 1 ))
      continue
    fi

    set_rc=0
    if [[ "$transport" == "docker" ]]; then
      docker exec hermes-agent "$container_cli" \
        -p "$profile" config set hooks.pre_tool_call "$merged" >/dev/null 2>&1 || set_rc=$?
    else
      HERMES_HOME="$HAVEN_HERMES_DATA_DIR" \
        hermes -p "$profile" config set hooks.pre_tool_call "$merged" >/dev/null 2>&1 || set_rc=$?
    fi
    if (( set_rc != 0 )); then
      warn "Could not declare the secret guard in profile '${profile}'."
      event "secret_guard_hook_failed" "reason=config_set_failed" "profile=${profile}"
      skipped=$(( skipped + 1 ))
      continue
    fi
    declared=$(( declared + 1 ))
  done

  if (( installed == 0 && declared == 0 )); then
    warn "Secret guard: nothing installed and nothing declared (${skipped} profile(s) skipped)."
    event "secret_guard_hook_failed" "reason=no_profile_updated"
    return 0
  fi

  ok "Secret guard: ${installed} profile(s) installed, ${declared} declared, ${skipped} skipped."
  warn "Grant consent per profile (unconsented hooks are skipped): run hermes -p <profile> hooks list, then approve at the TTY prompt or run once with HERMES_ACCEPT_HOOKS=1."
  event "secret_guard_hook_installed" "installed=${installed}" "declared=${declared}" "skipped=${skipped}"
  return 0
}

# ---------------------------------------------------------------------------
# STEP 9a-4. Verify secret-guard integrity (ADR-0010 interim control C, #359)
# ---------------------------------------------------------------------------
# Read-only. The runtime uid owns profiles/<p>/ and config.yaml, so it can
# rename the root-owned agent-hooks/ aside or drop the hook declaration, and
# STEP 9a-3 does not undo either: `install -d` keeps a runtime-owned directory
# and the step only appends a missing declaration. This reports every drifted
# profile and records an event. It never repairs and never aborts the deploy
# here, so the later steps (the sandbox firewall above all) still run; the
# deploy FAILS on drift because scripts/deploy-remote.sh runs doctor.sh, which
# fails on the same check.
verify_secret_guard_integrity() {
  local owner="${1:-0}" line status drift=0 unverified=0 ok_n=0
  local source_file="${APP_DIR}/hermes/agent-hooks/secret-guard.py"
  [[ -d "$HAVEN_HERMES_DATA_DIR" ]] || return 0
  while IFS= read -r line; do
    status="${line%% *}"
    case "$status" in
      ok) ok_n=$(( ok_n + 1 )) ;;
      drift)
        drift=$(( drift + 1 ))
        warn "Secret guard DRIFT: ${line#drift }"
        ;;
      *) unverified=$(( unverified + 1 )) ;;
    esac
  done < <(secret_guard_integrity "$HAVEN_HERMES_DATA_DIR" "$source_file" "$owner")
  if (( drift > 0 )); then
    warn "The Hermes runtime may have disabled its secret guard. Investigate privately; see docs/TROUBLESHOOTING.md (secret-guard integrity drift)."
    event "secret_guard_integrity_failed" "drift=${drift}" "unverified=${unverified}" "ok=${ok_n}"
  elif (( unverified > 0 )); then
    event "secret_guard_integrity_unverified" "unverified=${unverified}" "ok=${ok_n}"
  else
    ok "Secret guard integrity verified in ${ok_n} profile(s)."
    event "secret_guard_integrity_ok" "ok=${ok_n}"
  fi
  return 0
}

# ---------------------------------------------------------------------------
# STEP 9a-3. Install the host admin agent (ADR-0009, #370)
# ---------------------------------------------------------------------------
# admin/agent/haven-admin-agent.service is rendered with @HAVEN_APP_DIR@ set to
# this checkout, replaced atomically, enabled and restarted on every deploy so
# the running agent matches the tree.
#
# The socket directory ${HAVEN_DATA_DIR}/admin-agent is root:<admin GID> 0750,
# and the root-owned 0600 /etc/haven/admin-agent.env names the haven-admin UID
# and GID (STEP 7b), so the agent also accepts the console's peer UID and makes
# its socket 0660 with that group. The file holds no secret. Without a usable
# identity the directory is root:root 0750 and the file is removed, so only
# root can connect, through the haven-admin CLI.
#
# The restart holds /run/haven-persona-apply.lock, which every agent write job
# holds until it ends, so a deploy never kills a persona change halfway. If a
# job is still running after the wait, the old agent keeps running until the
# next deploy.
#
# Uninstall: scripts/uninstall.sh stops and removes the unit; by hand,
# systemctl disable --now haven-admin-agent.service, remove the unit and
# daemon-reload. Declarations and Haven keep working (ADR-0009).
#
# Fail-safe like the units above: never sudo, never dies, never changes this
# script's exit status. HAVEN_SYSTEMD_UNIT_DIR and HAVEN_ADMIN_AGENT_ENV are
# harness-only overrides for scripts/test-deploy-wiring-install.sh.
install_admin_agent() {
  local unit="haven-admin-agent.service"
  local unit_dir="${HAVEN_SYSTEMD_UNIT_DIR:-/etc/systemd/system}"
  local source_file="${APP_DIR}/admin/agent/${unit}"
  local target_file="${unit_dir}/${unit}"
  local sock_dir="${HAVEN_DATA_DIR}/admin-agent"
  local agent_env="${HAVEN_ADMIN_AGENT_ENV:-/etc/haven/admin-agent.env}"
  local lock="/run/haven-persona-apply.lock"
  local rendered parent_state env_dir_state sock_gid=0 rc=0
  if [[ -n "${HAVEN_ADMIN_UID:-}" && -n "${HAVEN_ADMIN_GID:-}" ]]; then
    sock_gid="$HAVEN_ADMIN_GID"
  fi

  if [[ "$(id -u)" != "0" ]]; then
    warn "${unit} needs root to install into ${unit_dir}; not calling sudo."
    event "admin_agent_install_failed" "reason=not_root"
    return 0
  fi
  if ! command -v systemctl >/dev/null 2>&1; then
    warn "systemctl is unavailable; install ${unit} by hand."
    event "admin_agent_install_failed" "reason=systemctl_missing"
    return 0
  fi
  if [[ ! -f "$source_file" ]]; then
    warn "Missing admin agent unit template: ${source_file}"
    event "admin_agent_install_failed" "reason=template_missing"
    return 0
  fi
  # The path goes into a unit file: allow only characters systemd and the
  # placeholder substitution treat literally.
  if [[ ! "$APP_DIR" =~ ^/[A-Za-z0-9._/-]+$ ]]; then
    warn "Not installing ${unit}: the checkout path has characters a unit file cannot hold safely."
    event "admin_agent_install_failed" "reason=unsafe_app_dir"
    return 0
  fi
  # Only root may be able to replace the socket directory, so its parent must
  # be root-owned with no group or other write (the FHS /var/lib/haven layout).
  parent_state="$(stat -c '%u %g %a' -- "$HAVEN_DATA_DIR" 2>/dev/null)" || parent_state=""
  if [[ -L "$HAVEN_DATA_DIR" || ! "$parent_state" =~ ^0\ [0-9]+\ [0-7]*[0145][0145]$ ]]; then
    warn "Not installing ${unit}: ${HAVEN_DATA_DIR} must be a root-owned directory with no group or other write."
    event "admin_agent_install_failed" "reason=unsafe_data_dir"
    return 0
  fi
  if [[ -L "$sock_dir" ]] || { [[ -e "$sock_dir" ]] && [[ ! -d "$sock_dir" ]]; }; then
    warn "Not installing ${unit}: ${sock_dir} exists and is not a plain directory."
    event "admin_agent_install_failed" "reason=unsafe_socket_dir"
    return 0
  fi
  if ! install -d -o root -g "$sock_gid" -m 0750 "$sock_dir" ||
     [[ "$(stat -c '%u %g %a' -- "$sock_dir" 2>/dev/null)" != "0 ${sock_gid} 750" ]]; then
    warn "Could not create ${sock_dir} as root:${sock_gid} 0750."
    event "admin_agent_install_failed" "reason=socket_dir"
    return 0
  fi
  # admin-agent.env: written only with a usable identity, removed otherwise.
  # Its directory must be root-owned with no group or other write, and the path
  # must not be a symlink or anything but a regular file.
  env_dir_state="$(stat -c '%u %g %a' -- "${agent_env%/*}" 2>/dev/null)" || env_dir_state=""
  if [[ -L "${agent_env%/*}" || ! "$env_dir_state" =~ ^0\ [0-9]+\ [0-7]*[0145][0145]$ ]] ||
     [[ -L "$agent_env" ]] || { [[ -e "$agent_env" ]] && [[ ! -f "$agent_env" ]]; }; then
    warn "Not installing ${unit}: ${agent_env} or its directory is not a safe root-owned path."
    event "admin_agent_install_failed" "reason=unsafe_env_file"
    return 0
  fi
  if (( sock_gid != 0 )); then
    if ! { ( umask 077
             { printf '# Written by install.sh (ADR-0009, #378). Not a secret.\n'
               printf 'HAVEN_ADMIN_UID=%s\nHAVEN_ADMIN_GID=%s\n' "$HAVEN_ADMIN_UID" "$HAVEN_ADMIN_GID"
             } > "${agent_env}.tmp" ) &&
           chown root:root "${agent_env}.tmp" &&
           chmod 0600 "${agent_env}.tmp" &&
           mv -f "${agent_env}.tmp" "$agent_env"; }; then
      rm -f "${agent_env}.tmp"
      warn "Could not write ${agent_env}."
      event "admin_agent_install_failed" "reason=env_file"
      return 0
    fi
  elif ! rm -f -- "$agent_env"; then
    warn "Could not remove ${agent_env}; the agent may still accept a stale console UID."
    event "admin_agent_install_failed" "reason=env_file"
    return 0
  fi

  rendered="$(<"$source_file")"
  rendered="${rendered//@HAVEN_APP_DIR@/$APP_DIR}"
  if [[ "$rendered" == *@HAVEN_* ]]; then
    warn "The rendered ${unit} still holds a placeholder; not installing it."
    event "admin_agent_install_failed" "reason=placeholder_left"
    return 0
  fi
  if ! { printf '%s\n' "$rendered" > "${target_file}.tmp" &&
         chmod 0644 "${target_file}.tmp" &&
         mv -f "${target_file}.tmp" "$target_file"; }; then
    rm -f "${target_file}.tmp"
    warn "Could not install ${unit} into ${unit_dir}."
    event "admin_agent_install_failed" "reason=copy_failed"
    return 0
  fi
  if ! systemctl daemon-reload; then
    warn "system daemon reload failed; ${unit} is installed but may not be visible yet."
    event "admin_agent_install_failed" "reason=daemon_reload"
    return 0
  fi
  if ! systemctl enable "$unit" >/dev/null 2>&1; then
    warn "Could not enable ${unit}."
    event "admin_agent_install_failed" "reason=enable"
    return 0
  fi
  if ! command -v flock >/dev/null 2>&1; then
    warn "flock is unavailable; not restarting ${unit} without the persona apply lock."
    event "admin_agent_install_failed" "reason=flock_missing"
    return 0
  fi
  flock -E 75 -w 300 "$lock" systemctl restart "$unit" || rc=$?
  if (( rc == 75 )); then
    warn "A persona change is still running; ${unit} was not restarted and keeps its previous code until the next deploy."
    event "admin_agent_install_failed" "reason=lock_busy"
    return 0
  elif (( rc != 0 )) || [[ "$(systemctl is-active "$unit" 2>/dev/null)" != "active" ]]; then
    warn "${unit} did not start. Check: journalctl -u ${unit}"
    event "admin_agent_install_failed" "reason=not_active"
    return 0
  fi
  if (( sock_gid != 0 )); then
    ok "Installed and restarted ${unit} (socket in ${sock_dir} for root and the haven-admin console)."
  else
    ok "Installed and restarted ${unit} (root-only socket in ${sock_dir})."
  fi
  event "admin_agent_installed"
  return 0
}

install_firewall_unit || true
install_deploy_unit || true
install_deploy_polkit_rule || true
install_prune_scheduler || true
install_admin_agent || true
SECRET_GUARD_HOOK_RETRY_AFTER_START=0
install_secret_guard_hook || true

if (( NO_START )); then
  hr; ok "--no-start requested. Environment prepared; Docker untouched."
  warn "Sandbox firewall rules not applied: DOCKER-USER does not exist until Docker starts. haven-firewall.service applies them at boot."
  hr
  exit 0
fi

# Keep the deployed stack identity when the installation directory changes.
COMPOSE=(
  docker compose -p haven
  --env-file "$ENV_FILE"
  --project-directory "$APP_DIR"
  -f "$APP_DIR/docker-compose.yml"
  -f "$APP_DIR/openhands/docker-compose.openhands.yml"
  -f "$APP_DIR/hermes/docker-compose.hermes.yml"
)
# The haven-admin console overlay (ADR-0009, #378), only behind the Haven login:
# TLS and AUTH_ENABLED on (the admin route exists only in that render) and the
# STEP 7b identity resolved. Otherwise the overlay is left out, so the
# `--remove-orphans` below removes a console an earlier deploy started and the
# proxy leaves the internal haven-admin network. Builds use the files without
# it: haven-admin runs the status image that the status build produces, so the
# same image is never built twice in one run.
COMPOSE_BUILD=("${COMPOSE[@]}")
if tls_is_on && tls_auth_is_on && [[ -n "${HAVEN_ADMIN_UID:-}" && -n "${HAVEN_ADMIN_GID:-}" ]]; then
  COMPOSE+=(-f "$APP_DIR/admin/docker-compose.admin.yml")
  log "haven-admin console: deployed at https://admin.${TLS_DOMAIN}"
  event "admin_console_enabled"
else
  log "haven-admin console: not deployed (needs TLS, AUTH_ENABLED=on and the haven-admin identity)."
  event "admin_console_disabled"
fi
# Only the firewall supervisor explicitly enables the Canvas profile.
export COMPOSE_PROFILES=''

if [[ "${CANVAS_ENABLED:-off}" == on ]]; then
  if ! docker network inspect haven-canvas-egress >/dev/null 2>&1; then
    docker network create --driver bridge --ipv6=false \
      --opt com.docker.network.bridge.name=haven-canvas-eg \
      --opt com.docker.network.bridge.enable_icc=false \
      --label dev.haven.canvas=egress haven-canvas-egress >/dev/null ||
      die "Could not create the dedicated Canvas egress bridge."
  fi
  "${COMPOSE[@]}" --profile canvas pull canvas ||
    die "Could not pull the qualified Canvas image."
fi

export COMPOSE_HTTP_TIMEOUT=600
export DOCKER_CLIENT_TIMEOUT=600

# Per-phase wall-clock, printed as a summary at the end. `SECONDS` is bash's
# own counter, so nothing has to be timed by hand.
PHASE_PULL=0
PHASE_BUILD=0
PHASE_UP=0
_phase_mark=$SECONDS

log "Pulling container images..."
haven_progress_start "pull"
MAX_RETRIES=5
ATTEMPT=1

while [ $ATTEMPT -le $MAX_RETRIES ]; do
    if "${COMPOSE[@]}" pull --ignore-buildable; then
        log "All images pulled successfully."
        break
    else
        warn "Pull timed out or failed (Attempt $ATTEMPT of $MAX_RETRIES). Retrying in 10 seconds..."
        sleep 10
        ATTEMPT=$((ATTEMPT + 1))
    fi
done
haven_progress_stop
PHASE_PULL=$(( SECONDS - _phase_mark )); _phase_mark=$SECONDS

if [ $ATTEMPT -gt $MAX_RETRIES ]; then
    die "Failed to pull images after $MAX_RETRIES attempts. Please check network routing."
fi

# Non-root Hermes preflight. A no-op unless HAVEN_UID is set and non-zero.
# It refuses (before anything is started) when the uid is not a system account,
# or when hermes_data holds entries that uid cannot read. Read-only; no sudo.
# See scripts/check-hermes-nonroot.sh.
if ! "${APP_DIR}/scripts/check-hermes-nonroot.sh"; then
  die "Refusing to start: the Hermes non-root uid is not usable (see above)."
fi

# ---------------------------------------------------------------------------
# Deciding whether the Hermes image has to be rebuilt
# ---------------------------------------------------------------------------
# The image carries the sha of the inputs it was built from. Rebuild only when
# that sha differs from the sha of the inputs now. Every uncertain case -- no
# image, no label, an unreadable label, any error -- rebuilds, so the gate can
# never leave a stale image serving.
#
# The gate lives in scripts/lib/build-gate.sh. The pinned BUILD_INPUTS_SHA is
# exported around the build so compose can pass it as the build arg; without
# it the label would be the Dockerfile default and every deploy would rebuild.
build_gate_decide "$APP_DIR" "$ENV_FILE"
if [[ "$BUILD_GATE_DECISION" == "cache" ]]; then
  log "build-gate: cache hit (${BUILD_GATE_SHA})"
  event "build_gate_cache_hit" "sha=${BUILD_GATE_SHA}"
else
  log "build-gate: rebuild (${BUILD_GATE_REASON})"
  event "build_gate_rebuild" "reason=${BUILD_GATE_REASON}" "sha=${BUILD_GATE_SHA}"
fi

log "Starting full Hybrid-AI control plane stack..."
# Docker's build cache covers status, auth and the TLS proxy. The Hermes
# input check lets us skip its heavier build without hiding other Dockerfile updates.
build_services=()
if [[ "$BUILD_GATE_DECISION" == "cache" ]]; then
  build_services=(status)
  if tls_is_on; then
    build_services+=(proxy)
    if tls_auth_is_on; then
      build_services+=(auth)
    fi
  fi
fi
log "Building images..."
haven_progress_start "build"
if ! BUILD_INPUTS_SHA="$BUILD_GATE_SHA" "${COMPOSE_BUILD[@]}" build "${build_services[@]}"; then
  haven_progress_stop
  PHASE_BUILD=$(( SECONDS - _phase_mark ))
  event "stack_build_failed"
  warn "docker compose build failed."
  die "Control plane image build did not complete."
fi
haven_progress_stop
PHASE_BUILD=$(( SECONDS - _phase_mark )); _phase_mark=$SECONDS

if [[ "${HAVEN_DESIRED_DEPLOY:-0}" == 1 ]]; then
  proxy_image="$("${COMPOSE[@]}" config --format json | jq -er '.services.proxy.image')" ||
    die "Could not resolve the configured Caddy image."
  proxy_image_id="$(docker image inspect --format '{{.Id}}' "$proxy_image")" ||
    die "Could not identify the local Caddy image."
  [[ "$proxy_image_id" =~ ^sha256:[0-9a-f]{64}$ ]] ||
    die "Invalid local Caddy image identity."
  CADDY_VALIDATE_IMAGE="$proxy_image_id" tls_validate_caddyfile "$APP_DIR/status/Caddyfile" ||
    die "The local Caddy image refused the validated configuration."
fi
# STEP 2 exported every key from the stack env file into this shell, so the
# login-gate pair is still here in its Compose-escaped file form. Compose reads
# the process environment ahead of --env-file, so leaving it set would hand the
# container the escaped bytes instead of the operator's value (a 60-byte bcrypt
# hash arrives as 63 bytes and every password is refused). Drop only these two
# from this shell before the start; the env file itself carries them intact.
# The fail-closed empty-value check already ran in STEP 5 (tls_auth_fail_closed).
unset HAVEN_AUTH_HASH HAVEN_AUTH_USER
unset CANVAS_PASSWORD_HASH

# Canvas ran through pull and build (STEP 8b). Stop it through its supervisor
# only now, before the firewall apply and `compose up` recreate the proxy and
# networks it depends on. A failure here leaves the start hold in place.
if (( CANVAS_DEPLOY_HELD )); then
  canvas_stop_for_start || die "Could not stop the Canvas supervisor before starting the stack."
fi

HAVEN_CADDY_CONFIG_HASH="$(sha256sum "$APP_DIR/status/Caddyfile")" ||
  die "Could not hash the validated Caddy configuration."
export HAVEN_CADDY_CONFIG_HASH="${HAVEN_CADDY_CONFIG_HASH%% *}"
UP_ARGS=(-d --remove-orphans)
if [[ "${HAVEN_DESIRED_DEPLOY:-0}" == 1 ]]; then
  "${COMPOSE[@]}" config --quiet || die "Full Compose configuration failed validation."
  "${APP_DIR}/scripts/sandbox-firewall.sh" apply || die "Sandbox firewall could not be installed."
  UP_ARGS+=(--no-build --wait --wait-timeout 300)
fi
if ! "${COMPOSE[@]}" up "${UP_ARGS[@]}"; then
  PHASE_UP=$(( SECONDS - _phase_mark ))
  event "stack_start_failed"
  warn "docker compose up failed. Recent logs:"
  "${COMPOSE[@]}" logs --tail 40 2>/dev/null || true
  die "Control plane did not start."
fi
PHASE_UP=$(( SECONDS - _phase_mark )); _phase_mark=$SECONDS
event "stack_started"

# STEP 9a-3 ran before the stack existed, so on a bare device it could only skip
# for lack of a transport. Retry now that the hermes-agent container is up. The
# flag is set only by the hermes_missing path, so this is a no-op whenever the
# first call had a transport.
if (( ${SECRET_GUARD_HOOK_RETRY_AFTER_START:-0} )); then
  install_secret_guard_hook || true
fi
verify_secret_guard_integrity || true


# ---------------------------------------------------------------------------
# STEP 9b. Close the sandbox port exposure
# ---------------------------------------------------------------------------
# Docker only creates DOCKER-USER once the daemon is up, so this runs after the
# stack starts. install.sh already runs as root in the deploy path, so the
# script is called directly and never through sudo. A host without the chain
# (for example Docker present but not running) is a warning, not a failure:
# haven-firewall.service applies the same rules at the next boot.
log "Applying sandbox firewall rules..."
FIREWALL_RC=0
if [[ -x "${APP_DIR}/scripts/sandbox-firewall.sh" ]]; then
  "${APP_DIR}/scripts/sandbox-firewall.sh" apply || FIREWALL_RC=$?
else
  FIREWALL_RC=127
fi
case "$FIREWALL_RC" in
  0)
    event "sandbox_firewall_applied"
    ;;
  4)
    event "sandbox_firewall_skipped" "reason=no-docker-user"
    warn "DOCKER-USER does not exist yet, so the sandbox firewall rules were not applied. haven-firewall.service applies them at boot."
    ;;
  *)
    event "sandbox_firewall_failed" "rc=${FIREWALL_RC}"
    warn "scripts/sandbox-firewall.sh exited ${FIREWALL_RC}; sandbox ports may still be reachable. Re-run it by hand as root."
    ;;
esac

if [[ "${CANVAS_ENABLED:-off}" == on ]]; then
  unit_dir="${HAVEN_SYSTEMD_UNIT_DIR:-/etc/systemd/system}"
  if ! { install -m 0644 "$APP_DIR/deploy/haven-canvas.service" "$unit_dir/haven-canvas.service.tmp" &&
         mv -f "$unit_dir/haven-canvas.service.tmp" "$unit_dir/haven-canvas.service" &&
         systemctl daemon-reload &&
         systemctl enable haven-canvas.service; }; then
    die "Could not install the Canvas supervisor."
  fi
  if ! systemctl start haven-canvas.service; then
    systemctl stop haven-canvas.service || die "Could not cancel Canvas recovery after a failed startup gate."
    die "Canvas did not pass its firewall/startup gate. Check haven-canvas.service."
  fi
fi

# ---------------------------------------------------------------------------
# STEP 10. Verify service health and check local DNS resolution
# ---------------------------------------------------------------------------
# Per-phase summary. Printed once the deploy phases are done, and again on the
# health-failure exit, so a slow phase is always attributable.
print_phase_summary() {
  log "Phase durations (s): pull=${PHASE_PULL} build=${PHASE_BUILD} up=${PHASE_UP} verify=$(( SECONDS - _phase_mark ))"
  event "phase_durations" "pull=${PHASE_PULL}" "build=${PHASE_BUILD}" \
    "up=${PHASE_UP}" "verify=$(( SECONDS - _phase_mark ))"
}

log "Verifying service health..."
haven_progress_start "verify"

wait_for() {
  local label="$1" url="$2" max="$3" waited=0
  while (( waited < max )); do
    if curl -fsS --max-time 5 "$url" >/dev/null 2>&1; then
      ok "${label} healthy after ${waited}s."
      event "healthcheck_pass" "service=${label}" "seconds=${waited}"
      return 0
    fi
    sleep 5
    waited=$(( waited + 5 ))
    printf '\r    waiting for %s... %ds' "$label" "$waited"
  done
  printf '\n'
  warn "${label} did not become healthy within ${max}s."
  event "healthcheck_fail" "service=${label}" "seconds=${max}"
  return 1
}

# wait_for_https LABEL URL RESOLVE_HOST RESOLVE_IP MAX APEX_DOMAIN [REQUIRED_STATUS]
#
# The TLS sibling of wait_for: probes URL over HTTPS with an explicit
# --resolve of RESOLVE_HOST to RESOLVE_IP, this host's own address, so SNI and Host agree without real
# DNS. It never follows a redirect (-L is absent) and it treats a 3xx as NOT
# ready, because with TLS on a 3xx means the request landed on a redirect-only
# site instead of the certificate-bearing one. The single exception is the
# login gate below: a 302 to /auth/login on APEX_DOMAIN is the auth gate
# answering, which is healthy. Any other non-2xx is also not ready. Kept
# separate so wait_for's signature and behaviour stay unchanged for every
# other caller.
wait_for_https() {
  local label="$1" url="$2" resolve_host="$3" resolve_ip="$4" max="$5" apex="$6" required_status="${7:-}" waited=0 code loc=""
  while (( waited < max )); do
    code="$(curl -sS -o /dev/null -w '%{http_code}' --max-time 5 \
              --resolve "${resolve_host}:443:${resolve_ip}" "$url" 2>/dev/null || true)"
    loc=""
    if [[ "$code" == "302" ]]; then
      loc="$(curl -sS -o /dev/null -w '%{redirect_url}' --max-time 5 \
                --resolve "${resolve_host}:443:${resolve_ip}" "$url" 2>/dev/null || true)"
    fi
    if [[ -z "$required_status" || "$code" == "$required_status" ]] &&
       tls_https_login_gate "$code" "$loc" "$apex"; then
      ok "${label} healthy after ${waited}s (HTTP ${code} over HTTPS)."
      event "healthcheck_pass" "service=${label}" "seconds=${waited}"
      return 0
    fi
    sleep 5
    waited=$(( waited + 5 ))
    printf '\r    waiting for %s... %ds' "$label" "$waited"
  done
  printf '\n'
  warn "${label} did not become healthy within ${max}s (last HTTP ${code:-none} over HTTPS; 3xx is refused)."
  event "healthcheck_fail" "service=${label}" "seconds=${max}"
  return 1
}
HEALTH_FAILED=0
wait_for "ollama"       "http://127.0.0.1:11434/api/tags" 60  || HEALTH_FAILED=1

if EFFECTIVE_CTX="$(docker exec ollama sh -c 'printf "%s" "${OLLAMA_CONTEXT_LENGTH:-}"' 2>/dev/null)"; then
  if [[ "$EFFECTIVE_CTX" != "$OLLAMA_CONTEXT_LENGTH" ]]; then
    warn "Ollama did not receive OLLAMA_CONTEXT_LENGTH. Context will be 4096."
    event "context_length_not_applied" "requested=${OLLAMA_CONTEXT_LENGTH}"
  elif docker exec ollama ollama --version 2>/dev/null | grep -E '\b0\.([0-9]|1[01])\.' >/dev/null; then
    warn "Ollama ${OLLAMA_IMAGE:-pinned} predates OLLAMA_CONTEXT_LENGTH support."
    warn "The variable is set but ignored; every model runs at 4096 tokens."
    warn "Fix: set OLLAMA_IMAGE to a current release in .env and re-run ./install.sh"
    event "context_length_unsupported" "requested=${OLLAMA_CONTEXT_LENGTH}"
  else
    ok "Context length ${OLLAMA_CONTEXT_LENGTH} applied."
  fi
fi

wait_for "open-webui"   "http://127.0.0.1:3000/health"    600 || HEALTH_FAILED=1
# Hermes is a core service: a failed wait sets HEALTH_FAILED, so install.sh
# exits non-zero instead of logging install_success. 300 s covers a cold first
# start on the Pi (a first run builds and imports the agent tree).
wait_for "hermes-agent" "http://127.0.0.1:${HERMES_PORT:-8501}" 300 || HEALTH_FAILED=1
wait_for "openhands"    "http://127.0.0.1:${OPENHANDS_PORT:-3001}" 240 || warn "OpenHands initializing..."
# With TLS on, port 80 is redirect-only (B77), so the readiness probe must hit
# the certificate-bearing status name over HTTPS and refuse a 3xx. The one
# exception is the apex-login redirect: forward_auth answers every vhost,
# status.<apex> included, with https://<apex>/auth/login, which is healthy.
# With TLS off, the port-80 probe is unchanged.
tls_state="$(printf '%s' "${TLS_ENABLED:-no}" | tr '[:upper:]' '[:lower:]')"
case "$tls_state" in
  yes|true|1|on)
    tls_status_host="status.${TLS_DOMAIN:-}"
    tls_probe_ip="$(hostname -I 2>/dev/null | awk '{print $1}')"
    if [[ -z "${TLS_DOMAIN:-}" || -z "$tls_probe_ip" ]]; then
      warn "TLS is on but TLS_DOMAIN or this host's address could not be resolved; skipping the HTTPS status probe."
      event "healthcheck_skip" "service=status page" "reason=no-tls-host"
      [[ "${HAVEN_DESIRED_DEPLOY:-0}" != 1 ]] || HEALTH_FAILED=1
    else
      required_status=""
      if [[ "${HAVEN_DESIRED_DEPLOY:-0}" == 1 ]] && tls_auth_is_on; then required_status=302; fi
      wait_for_https "status page" "https://${tls_status_host}/status/healthz" \
        "$tls_status_host" "$tls_probe_ip" 60 "$TLS_DOMAIN" "${required_status:-}" || {
          warn "Status reverse proxy initializing..."
          [[ "${HAVEN_DESIRED_DEPLOY:-0}" != 1 ]] || HEALTH_FAILED=1
        }
    fi
    if [[ "${CANVAS_ENABLED:-off}" == on ]]; then
      canvas_host="canvas.$TLS_DOMAIN"
      if ! wait_for_https "Canvas login gate" "https://$canvas_host/canvas" \
        "$canvas_host" "${tls_probe_ip:-127.0.0.1}" 60 "$TLS_DOMAIN" 302; then
        systemctl stop haven-canvas.service
        HEALTH_FAILED=1
      fi
    fi
    unset tls_status_host tls_probe_ip
    ;;
  *)
    wait_for "status page"  "http://127.0.0.1:80/status/healthz" 60 || {
      warn "Status reverse proxy initializing..."
      [[ "${HAVEN_DESIRED_DEPLOY:-0}" != 1 ]] || HEALTH_FAILED=1
    }
    ;;
esac
unset tls_state
haven_progress_stop
print_phase_summary

hr
"${COMPOSE[@]}" ps
hr

if (( HEALTH_FAILED )); then
  event "install_failed" "reason=healthcheck"
  warn "One or more core services are unhealthy. Diagnostic logs below."
  hr
  "${COMPOSE[@]}" logs --tail 40 2>/dev/null || true
  hr
  warn "The stack is running but not serving."
  warn "Run ./doctor.sh for a full diagnosis, or see docs/TROUBLESHOOTING.md"
  exit 1
fi

# --- Verify local DNS subdomains -------------------------------------------
PI_LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
DOMAINS_TO_CHECK=(
  "$LOCAL_DOMAIN"
  "hermes.$LOCAL_DOMAIN"
  "status.$LOCAL_DOMAIN"
)
MISSING_DNS=()

log "Verifying local DNS resolution for ${LOCAL_DOMAIN} subdomains..."
for domain in "${DOMAINS_TO_CHECK[@]}"; do
  if ! getent hosts "$domain" >/dev/null 2>&1; then
    MISSING_DNS+=("$domain")
  fi
done

# Section 8.5: the certificate name is checked too, and a miss only warns.
tls_check_dns

# ---------------------------------------------------------------------------
# STEP 11. Encrypted offsite backups (Cloudflare R2 via restic)
# ---------------------------------------------------------------------------
# HAVEN_BACKUP_MODE decides WHICH backup units are installed. The shared
# helper resolves every derived name and path below, so install.sh, doctor.sh
# and backup.sh cannot disagree. "user" (the default) installs the per-user
# units under ~/.config/systemd/user, exactly as before. "system" installs the
# two-unit privilege split from backup/system/ into /etc/systemd/system,
# running as the dedicated haven-backup account; this needs root, and card
# F creates that account once (see backup/README.md).
BACKUP_MODE="$HAVEN_BACKUP_MODE"

# Credentials live OUTSIDE the app/data/work trees. In user mode that is
# BACKUP_CONF_DIR; in system mode root writes them to the credstore the units
# read via LoadCredential=. HAVEN_BACKUP_CRED_DIR resolves this choice.
BACKUP_CRED_DIR="$HAVEN_BACKUP_CRED_DIR"
R2_ENV_FILE="${BACKUP_CRED_DIR}/r2.env"
RESTIC_PW_FILE="${BACKUP_CRED_DIR}/repo-password"

# User-mode units (unchanged). System mode installs the backup/system set.
BACKUP_UNITS=(
  haven-backup.service
  haven-backup.timer
  haven-check.service
  haven-check.timer
  # TLS certificate health watchdog. Its templates live in deploy/, not
  # backup/; the install loop below falls back to that directory. The timer is
  # only ENABLED when TLS_ENABLED is true (see the enable block below), so a
  # TLS-off install keeps exactly the schedule it had.
  haven-tls-check.service
  haven-tls-check.timer
)
SYSTEM_UNITS=(
  haven-backup-capture.service
  haven-backup-capture.timer
  haven-backup-upload.service
  haven-backup-check.service
  haven-backup-check.timer
)

# Install (or refresh) the system-mode units into /etc/systemd/system. Requires
# root; card E's deploy unit runs install.sh as root after migration, so this is
# the normal path there. It never calls sudo: when it is not root it verifies
# and warns only. In system mode it NEVER installs the user units.
# ---------------------------------------------------------------------------
# Backup cache ownership reconcile (install-time convergence).
# Runs on EVERY installation in system mode as root, because it rides the
# scheduler-repair path. Its job is to converge an existing host with no by-hand
# chown: a nested directory under the cache that an earlier root run left
# root-owned (or any other foreign owner) is handed to the backup account.
# Never fatal: every failure warns, logs, and returns 0, so install.sh's exit
# status cannot depend on it. It changes ownership only (never a mode) and only
# inside the resolved cache path -- never /var/lib/haven-backup (staging) and
# never /etc/credstore/haven-backup.
reconcile_backup_cache_ownership() {
  local cache="${RESTIC_CACHE_DIR:-}" foreign link

  [[ "$BACKUP_MODE" == "system" ]] || return 0
  [[ "$(id -u)" == "0" ]] || return 0
  # A "/" or a relative value here would make the chown -R below catastrophic.
  [[ "$cache" == /* && "$cache" != "/" ]] || return 0

  if ! getent passwd haven-backup >/dev/null 2>&1; then
    warn "The haven-backup account does not exist; leaving ${cache} alone."
    event "backup_cache_reconcile_skipped" "reason=no_account" "path=${cache}"
    return 0
  fi

  if ! install -d -o haven-backup -g haven-backup "$cache"; then
    warn "Could not create or own ${cache}; its ownership was not reconciled."
    event "backup_cache_reconcile_skipped" "reason=install_dir_failed" "path=${cache}"
    return 0
  fi

  # A symlink inside the cache is reported, never followed.
  while IFS= read -r -d '' link; do
    warn "Backup cache contains a symlink (not followed): ${link}"
    event "backup_cache_symlink_ignored" "path=${link}"
  done < <(find -P "$cache" -mindepth 1 -type l -print0 2>/dev/null)

  # Cheap walk: stop at the FIRST foreign-owned entry, so a correct cache costs
  # one stat per entry and no chown at all (idempotent: no repair event).
  foreign="$(find -P "$cache" -xdev ! -user haven-backup -print -quit 2>/dev/null)"
  if [[ -z "$foreign" ]]; then
    ok "Backup cache ownership is correct (${cache})."
    return 0
  fi

  if ! chown -R haven-backup:haven-backup "$cache"; then
    warn "Could not repair backup cache ownership under ${cache} (first foreign entry: ${foreign})."
    event "backup_cache_reconcile_skipped" "reason=chown_failed" "path=${cache}" "offending=${foreign}"
    return 0
  fi
  ok "Backup cache ownership repaired (${cache})."
  event "backup_cache_ownership_repaired" "path=${cache}"
  return 0
}

install_backup_scheduler_system() {
  local unit source_file target_file
  local install_failed=0
  # HAVEN_SYSTEMD_UNIT_DIR is the same HARNESS-ONLY override every other
  # unit-installing step already honours. The offline tests point it at a scratch
  # directory; on a host it is unset and this is /etc/systemd/system.
  local unit_dir="${HAVEN_SYSTEMD_UNIT_DIR:-/etc/systemd/system}"

  if [[ "$(id -u)" != "0" ]]; then
    warn "System-mode backup units need root to install into ${unit_dir}."
    warn "Re-run this installer as root (card E's deploy unit does). Not calling sudo."
    event "backup_schedule_failed" "reason=not_root"
    return 1
  fi

  if ! command -v systemctl >/dev/null 2>&1; then
    warn "systemctl is unavailable. Install the units in backup/system/ manually."
    event "backup_schedule_missing" "reason=systemctl_missing"
    return 1
  fi

  log "Installing backup system units into ${unit_dir}..."
  for unit in "${SYSTEM_UNITS[@]}"; do
    source_file="${APP_DIR}/backup/system/${unit}"
    target_file="${unit_dir}/${unit}"

    if [[ ! -f "$source_file" ]]; then
      warn "Missing backup system unit template: ${source_file}"
      event "backup_unit_install_failed" "unit=${unit}" "reason=template_missing"
      install_failed=1
      continue
    fi

    # Paths in these units are already absolute (/opt/haven/...), so unlike
    # the user units there is no __REPO_DIR__ placeholder to render; copy as-is.
    if ! install -m 0644 "$source_file" "${target_file}.tmp"; then
      warn "Could not stage ${unit}."
      rm -f "${target_file}.tmp"
      event "backup_unit_install_failed" "unit=${unit}" "reason=copy_failed"
      install_failed=1
      continue
    fi
    mv -f "${target_file}.tmp" "$target_file"
  done

  if (( install_failed )); then
    warn "One or more backup system units could not be installed."
    return 1
  fi

  if ! systemctl daemon-reload; then
    warn "system daemon reload failed."
    event "backup_schedule_failed" "reason=daemon_reload"
    return 1
  fi

  for unit in "${SYSTEM_UNITS[@]}"; do
    if systemctl cat "$unit" >/dev/null 2>&1; then
      ok "${unit} installed."
    else
      warn "${unit} is not visible to the system systemd manager."
      event "backup_unit_install_failed" "unit=${unit}" "reason=not_loaded"
      install_failed=1
    fi
  done
  if (( install_failed )); then
    return 1
  fi

  # Rides the every-installation scheduler repair: converge the cache's
  # ownership now that the units (and their CacheDirectory=) are in place.
  reconcile_backup_cache_ownership || true

  if systemctl enable --now haven-backup-capture.timer >/dev/null 2>&1; then
    ok "Backup capture timer enabled and active."
  else
    warn "Backup capture timer could not be enabled or started."
    event "backup_timer_failed"
    return 1
  fi
  if systemctl enable --now haven-backup-check.timer >/dev/null 2>&1; then
    ok "Integrity-check timer enabled and active."
  else
    warn "Integrity-check timer could not be enabled or started."
    event "check_timer_failed"
    return 1
  fi

  if ! systemctl is-enabled haven-backup-capture.timer >/dev/null 2>&1 ||
     ! systemctl is-active haven-backup-capture.timer >/dev/null 2>&1; then
    warn "Backup capture timer verification failed."
    event "backup_timer_verification_failed"
    return 1
  fi
  if ! systemctl is-enabled haven-backup-check.timer >/dev/null 2>&1 ||
     ! systemctl is-active haven-backup-check.timer >/dev/null 2>&1; then
    warn "Integrity-check timer verification failed."
    event "check_timer_verification_failed"
    return 1
  fi

  event "backup_schedule_installed" "units=${#SYSTEM_UNITS[@]}" "mode=system"
  return 0
}

install_backup_scheduler() {
  # In system mode this dispatches to the two-unit installer and NEVER touches
  # the user units.
  if [[ "$BACKUP_MODE" == "system" ]]; then
    install_backup_scheduler_system
    return $?
  fi

  local unit_dir="${HOME}/.config/systemd/user"
  local unit source_file target_file
  local install_failed=0

  if ! command -v systemctl >/dev/null 2>&1; then
    warn "systemctl is unavailable. Schedule backup/backup.sh manually."
    event "backup_schedule_missing" "reason=systemctl_missing"
    return 1
  fi

  mkdir -p "$unit_dir"
  chmod 700 "${HOME}/.config" 2>/dev/null || true
  chmod 700 "${HOME}/.config/systemd" 2>/dev/null || true
  chmod 700 "$unit_dir" 2>/dev/null || true

  log "Installing backup systemd user units..."
  for unit in "${BACKUP_UNITS[@]}"; do
    source_file="${APP_DIR}/backup/${unit}"
    # The TLS watchdog units live in deploy/ with the other host units.
    [[ -f "$source_file" ]] || source_file="${APP_DIR}/deploy/${unit}"
    target_file="${unit_dir}/${unit}"

    if [[ ! -f "$source_file" ]]; then
      warn "Missing backup unit template: ${source_file}"
      event "backup_unit_install_failed" "unit=${unit}" "reason=template_missing"
      install_failed=1
      continue
    fi

    if ! sed "s|__REPO_DIR__|${APP_DIR}|g" "$source_file" > "${target_file}.tmp"; then
      warn "Could not render ${unit}."
      rm -f "${target_file}.tmp"
      event "backup_unit_install_failed" "unit=${unit}" "reason=render_failed"
      install_failed=1
      continue
    fi

    chmod 0644 "${target_file}.tmp"
    mv -f "${target_file}.tmp" "$target_file"
  done

  if (( install_failed )); then
    warn "One or more backup units could not be installed."
    return 1
  fi

  if ! systemctl --user daemon-reload; then
    warn "systemd user daemon reload failed."
    event "backup_schedule_failed" "reason=daemon_reload"
    return 1
  fi

  for unit in "${BACKUP_UNITS[@]}"; do
    if systemctl --user cat "$unit" >/dev/null 2>&1; then
      ok "${unit} installed."
    else
      warn "${unit} is not visible to the systemd user manager."
      event "backup_unit_install_failed" "unit=${unit}" "reason=not_loaded"
      install_failed=1
    fi
  done

  if (( install_failed )); then
    return 1
  fi

  if systemctl --user enable --now haven-backup.timer >/dev/null 2>&1; then
    ok "Backup timer enabled and active."
  else
    warn "Backup timer could not be enabled or started."
    event "backup_timer_failed"
    return 1
  fi

  if systemctl --user enable --now haven-check.timer >/dev/null 2>&1; then
    ok "Integrity-check timer enabled and active."
  else
    warn "Integrity-check timer could not be enabled or started."
    event "check_timer_failed"
    return 1
  fi

  if ! systemctl --user is-enabled haven-backup.timer >/dev/null 2>&1 ||
     ! systemctl --user is-active haven-backup.timer >/dev/null 2>&1; then
    warn "Backup timer verification failed."
    event "backup_timer_verification_failed"
    return 1
  fi

  if ! systemctl --user is-enabled haven-check.timer >/dev/null 2>&1 ||
     ! systemctl --user is-active haven-check.timer >/dev/null 2>&1; then
    warn "Integrity-check timer verification failed."
    event "check_timer_verification_failed"
    return 1
  fi

  # TLS certificate watchdog. Enabled ONLY when TLS is on, so a TLS-off install
  # is behaviourally identical to before. The units are installed above either
  # way; an inactive timer does nothing.
  tls_enabled_val="$(grep -E '^[[:space:]]*TLS_ENABLED=' "${HAVEN_STACK_ENV_FILE:-/dev/null}" 2>/dev/null | tail -1 | cut -d= -f2-)"
  tls_enabled_val="${tls_enabled_val//\"/}"; tls_enabled_val="${tls_enabled_val//\'/}"
  tls_enabled_val="$(printf '%s' "$tls_enabled_val" | tr '[:upper:]' '[:lower:]')"
  case "$tls_enabled_val" in
    yes|true|1|on)
      if systemctl --user enable --now haven-tls-check.timer >/dev/null 2>&1; then
        ok "TLS certificate watchdog timer enabled and active (daily 06:10)."
      else
        warn "TLS certificate watchdog timer could not be enabled or started."
        event "tls_check_timer_failed"
      fi
      if ! systemctl --user is-enabled haven-tls-check.timer >/dev/null 2>&1 ||
         ! systemctl --user is-active haven-tls-check.timer >/dev/null 2>&1; then
        warn "TLS certificate watchdog timer verification failed."
        event "tls_check_timer_verification_failed"
      fi
      ;;
    *)
      printf '  (skipped: TLS disabled)\n'
      ;;
  esac
  unset tls_enabled_val

  # Linger requires root. Do not invoke sudo from this installer because that
  # would make non-interactive deployments dependent on sudo policy.
  if command -v loginctl >/dev/null 2>&1; then
    if loginctl show-user "$USER" 2>/dev/null | grep '^Linger=yes$' >/dev/null; then
      ok "Linger enabled; user timers continue after logout and across boot."
    else
      warn "Linger is disabled; user timers may stop when no user session exists."
      warn "Optional for unattended operation: sudo loginctl enable-linger ${USER}"
      event "backup_linger_disabled" "user=${USER}"
    fi
  fi

  event "backup_schedule_installed" "units=${#BACKUP_UNITS[@]}"
  return 0
}

setup_backups() {
  local backups_configured=0
  local newly_configured=0
  local cf_account="" cf_bucket="" cf_key_id="" cf_secret=""
  local tmp_env="" pw1="" pw2="" _ans="" _gen="" _first=""

  # Run backup.sh with the credentials the mode uses. In system mode the files
  # live in the root-owned credstore, so point backup.sh at it the same way the
  # units' LoadCredential= does.
  run_backup() {
    if [[ "$BACKUP_MODE" == "system" ]]; then
      # The root-run cache keeps root:root entries out of the unit cache, so
      # --init and the first backup cannot create the root-owned tree that
      # disables the haven-backup account's uploads.
      RESTIC_CACHE_DIR="$BACKUP_ROOT_CACHE_DIR" \
        CREDENTIALS_DIRECTORY="$BACKUP_CRED_DIR" "${APP_DIR}/backup/backup.sh" "$@"
    else
      "${APP_DIR}/backup/backup.sh" "$@"
    fi
  }

  if ! command -v restic >/dev/null 2>&1; then
    warn "restic is not installed. Backups cannot be configured."
    printf '    Install it with: sudo apt-get install -y restic\n'
    event "backup_setup_skipped" "reason=restic_missing"
    return 1
  fi

  if ! bash -n "${APP_DIR}/backup/backup.sh"; then
    warn "backup/backup.sh has a syntax error. Backup scheduling was not changed."
    event "backup_setup_failed" "reason=backup_script_syntax"
    return 1
  fi

  if [[ -f "$R2_ENV_FILE" && -f "$RESTIC_PW_FILE" ]]; then
    backups_configured=1
    ok "Backup credentials already configured (${BACKUP_CRED_DIR})."
  elif [[ -f "$R2_ENV_FILE" || -f "$RESTIC_PW_FILE" ]]; then
    warn "Backup configuration is incomplete. Both r2.env and repo-password are required."
    event "backup_setup_incomplete"
  fi

  if (( ! backups_configured )); then
    if (( NON_INTERACTIVE )); then
      warn "Backups are not configured; skipping credential prompts in non-interactive mode."
      event "backup_setup_skipped" "reason=non_interactive"
      return 1
    fi

    hr
    printf '  %sEncrypted offsite backups%s\n\n' "$C_INF" "$C_RST"
    printf '  Your chat history, documents, and vector database can be backed up\n'
    printf '  nightly to Cloudflare R2, encrypted on this Pi before upload.\n'
    printf '  Cloudflare stores only ciphertext and cannot read any of it.\n\n'

    read -r -p "  Configure backups now? [Y/n]: " _ans < /dev/tty
    if [[ "${_ans,,}" == "n" ]]; then
      warn "Skipping. Re-run ./install.sh at any time to configure backups."
      event "backup_setup_declined"
      return 1
    fi

    mkdir -p "$BACKUP_CRED_DIR"
    chmod 700 "$BACKUP_CRED_DIR"

    while [[ -z "$cf_account" ]]; do
      read -r -p "    Cloudflare account ID: " cf_account < /dev/tty
      cf_account="${cf_account#https://}"
      cf_account="${cf_account#http://}"
      cf_account="${cf_account%%/*}"
      cf_account="${cf_account%%.r2.cloudflarestorage.com*}"
      cf_account="$(printf '%s' "$cf_account" | tr -d '[:space:]')"
      [[ -n "$cf_account" ]] || warn "Account ID cannot be empty."
    done

    read -r -p "    R2 bucket name [haven-backup]: " cf_bucket < /dev/tty
    cf_bucket="${cf_bucket:-haven-backup}"
    cf_bucket="$(printf '%s' "$cf_bucket" | tr -d '[:space:]')"

    while [[ -z "$cf_key_id" ]]; do
      read -r -p "    R2 Access Key ID: " cf_key_id < /dev/tty
      cf_key_id="$(printf '%s' "$cf_key_id" | tr -d '[:space:]')"
    done

    while [[ -z "$cf_secret" ]]; do
      read -r -s -p "    R2 Secret Access Key: " cf_secret < /dev/tty
      echo
      cf_secret="$(printf '%s' "$cf_secret" | tr -d '[:space:]')"
    done

    if [[ ! -f "$RESTIC_PW_FILE" ]]; then
      printf '\n    A repository password encrypts your backups.\n'
      read -r -p "    Generate a strong one automatically? [Y/n]: " _gen < /dev/tty

      if [[ "${_gen,,}" == "n" ]]; then
        while :; do
          read -r -s -p "    Enter repository password: " pw1 < /dev/tty
          echo
          read -r -s -p "    Confirm: " pw2 < /dev/tty
          echo
          [[ "$pw1" == "$pw2" && -n "$pw1" ]] && break
          warn "Passwords did not match, or were empty."
        done
        printf '%s\n' "$pw1" > "$RESTIC_PW_FILE"
      else
        openssl rand -base64 48 > "$RESTIC_PW_FILE"
      fi
      chmod 600 "$RESTIC_PW_FILE"
    fi

    tmp_env="$(mktemp "${BACKUP_CRED_DIR}/.r2.XXXXXX")"
    chmod 600 "$tmp_env"
    cat > "$tmp_env" <<EOF2
# haven backup credentials -- generated $(date -u +%Y-%m-%dT%H:%M:%SZ)
RESTIC_REPOSITORY=s3:https://${cf_account}.r2.cloudflarestorage.com/${cf_bucket}
RESTIC_PASSWORD_FILE=${RESTIC_PW_FILE}
AWS_ACCESS_KEY_ID=${cf_key_id}
AWS_SECRET_ACCESS_KEY=${cf_secret}
AWS_DEFAULT_REGION=auto
RESTIC_HOST=$(hostname -s)
EOF2
    mv -f "$tmp_env" "$R2_ENV_FILE"
    chmod 600 "$R2_ENV_FILE"
    unset cf_secret pw1 pw2
    ok "Credentials written to ${R2_ENV_FILE} (0600)."

    log "Initialising the encrypted repository..."
    if run_backup --init; then
      newly_configured=1
      event "backup_repo_ready" "bucket=${cf_bucket}"
    else
      warn "Repository initialisation failed. Check credentials and bucket name."
      event "backup_setup_failed" "reason=init"
      return 1
    fi
  fi

  # Scheduler repair runs on every installation, even when credentials already exist.
  install_backup_scheduler || warn "Backup credentials exist, but scheduler installation needs attention."

  if (( newly_configured )); then
    read -r -p "  Run the first backup now? [Y/n]: " _first < /dev/tty
    if [[ "${_first,,}" != "n" ]]; then
      if run_backup; then
        ok "First backup completed successfully."
        event "backup_validation_success"
      else
        warn "First backup failed. See backup.log."
        event "backup_validation_failed"
      fi
    fi

    hr
    printf '  %sSTORE YOUR REPOSITORY PASSWORD SOMEWHERE OFF THIS PI.%s\n\n' "$C_WRN" "$C_RST"
    printf '    cat %s\n\n' "$RESTIC_PW_FILE"
    hr
  fi

  return 0
}

setup_backups || true

event "install_success" \
  "ollama_limit=${OLLAMA_MEM_LIMIT}" \
  "peer_named=${RUNPOD_HOST:+yes}" \
  "backups=$([[ -f "$R2_ENV_FILE" && -f "$RESTIC_PW_FILE" ]] && echo configured || echo none)"

hr
ok "Control plane stack is up."

if [[ "${HAVEN_DESIRED_DEPLOY:-0}" != 1 ]]; then run_prune_catch_up || true; fi

# Section 7.4: ONE set of names, not two. With TLS on the certificate-bearing
# names are printed and the old http://<LOCAL_DOMAIN> block is gone; with TLS
# off this output is byte-identical to before. The OpenHands row below stays
# loopback in both cases: it is reachable only through the SSH tunnel.
if tls_is_on; then
  url_scheme="https"
  url_domain="${TLS_DOMAIN}"
else
  url_scheme="http"
  url_domain="${LOCAL_DOMAIN}"
fi
printf '\n    Service Hub  : %s://%s/hub\n' "${url_scheme}" "${url_domain}"
printf '    Open WebUI   : %s://%s\n' "${url_scheme}" "${url_domain}"
printf '    OpenHands    : SSH tunnel to http://127.0.0.1:%s\n' "${OPENHANDS_PORT:-3001}"
printf '    Hermes Agent : %s://hermes.%s\n' "${url_scheme}" "${url_domain}"
printf '    Status Page  : %s://status.%s\n' "${url_scheme}" "${url_domain}"
printf '    Ollama API   : %s://%s/ollama/\n' "${url_scheme}" "${url_domain}"
printf '    vLLM peer    : http://%s:%s/v1  (on demand)\n\n' "${RUNPOD_HOST:-<unresolved>}" "${VLLM_PORT:-8000}"
tls_print_ca_caution

if ((${#MISSING_DNS[@]} > 0)); then
  hr
  warn "ACTION REQUIRED: Pi-hole DNS entries are missing!"
  printf 'The following subdomains do not currently resolve to this Pi IP (%s):\n' "${PI_LAN_IP:-192.168.x.x}"
  for missing in "${MISSING_DNS[@]}"; do
    printf '  - %s\n' "$missing"
  done
  printf '\nAdd these A Records in your Pi-hole (Local DNS -> DNS Records):\n'
  for missing in "${MISSING_DNS[@]}"; do
    printf '  %-32s --> %s\n' "$missing" "${PI_LAN_IP:-192.168.x.x}"
  done
  hr
else
  ok "All required local hostnames resolve successfully via local DNS!"
fi

printf '\n  Next steps:\n'
printf '    1. Open %s://%s and log in / set up admin\n' "${url_scheme}" "${url_domain}"
printf '    2. Open %s://hermes.%s to view persistent memories and skills\n' "${url_scheme}" "${url_domain}"
printf '    3. From your client, run: ssh -N -L 127.0.0.1:%s:127.0.0.1:%s %s@%s\n' \
  "${OPENHANDS_PORT:-3001}" "${OPENHANDS_PORT:-3001}" "${USER}" "${PI_HOST}"
printf '       Then open http://127.0.0.1:%s for OpenHands\n' "${OPENHANDS_PORT:-3001}"
printf '    4. Check stack health at %s://status.%s or run ./doctor.sh\n\n' "${url_scheme}" "${url_domain}"
