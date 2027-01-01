#!/usr/bin/env bash
# Shared read-only facts about the private Matrix server (ADR-0015, #629).
# Source it; do not run it. It creates nothing.
#
# State, readable without root:
#   /etc/haven/matrix/server-name  the permanent server name, written once
#   /etc/haven/matrix/enabled      present while the owner has Matrix on
# HAVEN_MATRIX_STATE moves them, only with HAVEN_MATRIX_TEST=1.

matrix_state_dir() {
  if [[ "${HAVEN_MATRIX_TEST:-}" == 1 && -n "${HAVEN_MATRIX_STATE:-}" ]]; then
    printf '%s\n' "$HAVEN_MATRIX_STATE"
  else
    printf '/etc/haven/matrix\n'
  fi
}

# The recorded name, or nothing if Matrix was never enabled.
matrix_server_name() {
  local file
  file="$(matrix_state_dir)/server-name"
  [[ -f "$file" ]] || return 0
  head -n1 -- "$file"
}

matrix_enabled() { [[ -f "$(matrix_state_dir)/enabled" ]]; }

# For the persona delete, archive and restore scripts (#631). Without an account
# record no persona has an account, and nothing is run.
matrix_recorded() {
  local record
  record="$(matrix_state_dir)/profiles.json"
  [[ -e "$record" || -L "$record" ]]
}

# matrix-cleanup.py with a clean environment, stopped after ten minutes (inside
# the admin agent's step limit): every step it takes can be repeated, and its
# timer goes on where it stopped.
matrix_accounts() {  # SCRIPT_DIR COMMAND...
  local -a clean=(env -i PATH="$PATH")
  [[ "${HAVEN_MATRIX_TEST:-}" != 1 ]] || clean=()
  timeout --foreground 600 "${clean[@]}" python3 -IB "$1/matrix-cleanup.py" "${@:2}"
}

# True when a name is recorded and DOMAIN is another one. The name is part of
# every account and room, so this holds even while Matrix is off.
matrix_domain_conflict() {  # DOMAIN
  local recorded
  recorded="$(matrix_server_name)"
  [[ -n "$recorded" && -n "$1" && "$1" != "$recorded" ]]
}

# The encrypted directory, as persona-keys.py wants it: no symlink in the path.
matrix_data_dir() {  # HAVEN_DATA_DIR
  printf '%s/matrix-server\n' "$(realpath -m -- "$1")"
}

# The one fact about Matrix the status container gets (#668): off, on or
# left_out, kept in the stack env file for later Compose runs. Exported too:
# install.sh has already exported the file's previous value, and Compose lets
# the environment win over the file.
_matrix_status_flag() {  # off|on|left_out
  export HAVEN_MATRIX_STATUS="$1"
  [[ -n "${ENV_FILE:-}" && -f "$ENV_FILE" ]] || return 0
  if ! sed -i '/^HAVEN_MATRIX_STATUS=/d' "$ENV_FILE" ||
     ! printf 'HAVEN_MATRIX_STATUS=%s\n' "$1" >> "$ENV_FILE"; then
    warn "Could not record the Matrix state for the status page."
  fi
}

# For install.sh: Matrix is included only while enabled, served over HTTPS by
# DNS and its encrypted directory is open. Anything else leaves it out and the
# rest of Haven is deployed as usual. Uses tls_is_on, warn and event.
# install.sh, which has written ENV_FILE by now, reads the two results through
# matrix_active and matrix_export_config_hash.
matrix_deploy_gate() {  # APP_DIR
  HAVEN_MATRIX_ACTIVE=0
  HAVEN_MATRIX_CONFIG_HASH=""
  matrix_enabled || { _matrix_status_flag off; return 0; }
  if tls_is_on && [[ "${TLS_VALIDATION:-dns}" == dns ]] &&
     HAVEN_MATRIX_CONFIG_HASH="$("$1/scripts/matrix-server.sh" prepare)"; then
    HAVEN_MATRIX_ACTIVE=1
    _matrix_status_flag on
    event "matrix_included"
    return 0
  fi
  _matrix_status_flag left_out
  warn "Matrix is enabled but left out of this deploy (locked, unencrypted or without HTTPS by DNS)."
  warn "Check: sudo ./scripts/matrix-server.sh status, then run ./install.sh again."
  event "matrix_left_out"
}

# Whether matrix_deploy_gate included Matrix in this deploy.
matrix_active() { (( HAVEN_MATRIX_ACTIVE )); }

# The one gate result Compose reads, from the environment.
matrix_export_config_hash() { export HAVEN_MATRIX_CONFIG_HASH; }

# For doctor.sh: one line while off. Read-only: nothing here creates, unlocks or
# starts anything. Uses pass, warn, fail, info and env_get.
matrix_doctor() {  # APP_DIR
  local app="$1" MX_NAME MX_DOMAIN MX_DIR MX_STATE MX_PINNED MX_RUN MX_HEALTH="" MX_IMAGE="" MX_PORTS=""
  local -a MX_KEYS
  # Root-only records, shown even while Matrix is off. The names are account names (#631).
  MX_NAME=""
  for MX_DIR in "$(matrix_state_dir)"/cleanup/*.json; do      # unmatched without root
    [[ ! -e "$MX_DIR" ]] || { MX_DIR="${MX_DIR##*/}"; MX_NAME+=" ${MX_DIR%.json}"; }
  done
  [[ -z "$MX_NAME" ]] ||
    warn "Matrix account cleanup unfinished:${MX_NAME}" "See: sudo ./scripts/matrix-cleanup.py list"
  if ! matrix_enabled; then
    info "Matrix: off"
    return 0
  fi
  MX_NAME="$(matrix_server_name)"
  MX_DOMAIN="$(env_get TLS_DOMAIN)"
  if [[ -n "$MX_NAME" ]] && ! matrix_domain_conflict "$MX_DOMAIN"; then
    pass "Matrix server name ${MX_NAME}"
  else
    fail "The Matrix server name and TLS_DOMAIN disagree" \
         "The name cannot change. Set TLS_DOMAIN back to ${MX_NAME:-the recorded name}."
  fi
  MX_DIR="$(matrix_data_dir "$HAVEN_DATA_DIR")"
  if (( EUID == 0 )) || [[ "${HAVEN_MATRIX_TEST:-}" == 1 ]]; then
    MX_KEYS=(python3 -IB "${app}/scripts/persona-keys.py")
    [[ "${HAVEN_MATRIX_TEST:-}" != 1 ]] || MX_KEYS=("${HAVEN_MATRIX_KEYS:?}")
    MX_STATE="$("${MX_KEYS[@]}" service-status matrix "$MX_DIR" 2>/dev/null)" || true
    if [[ "$MX_STATE" == encrypted ]]; then
      pass "Matrix directory is encrypted and unlocked"
    else
      fail "Matrix directory is ${MX_STATE:-unreadable}" \
           "Matrix stays off. Run as root: ./scripts/matrix-server.sh status; a locked one: systemctl status haven-matrix."
    fi
    if [[ -f "$MX_DIR/config/registration.yaml" && "$(cat -- "$MX_DIR/config/registration.yaml")" != '{}' ]]; then
      fail "A Matrix registration secret was left behind" \
           "Run: sudo ./scripts/matrix-server.sh start"
    fi
  else
    info "Matrix: run doctor as root to check its encrypted directory."
  fi
  systemctl is-enabled haven-matrix.service >/dev/null 2>&1 ||
    warn "Matrix will not start after a reboot" "Run ./install.sh as root."
  MX_PINNED="$(sed -n 's/^    image: //p' "${app}/matrix/docker-compose.matrix.yml")"
  MX_RUN="$(docker inspect -f '{{.State.Health.Status}} {{.Config.Image}} {{len .HostConfig.PortBindings}}' haven-synapse 2>/dev/null)" || MX_RUN=""
  read -r MX_HEALTH MX_IMAGE MX_PORTS <<< "$MX_RUN" || true
  if [[ -z "$MX_RUN" ]]; then
    fail "The Matrix container is missing or cannot be inspected" "Run: sudo ./install.sh"
  else
    if [[ "$MX_HEALTH" == healthy ]]; then
      pass "Matrix server is healthy"
    else
      fail "Matrix server is ${MX_HEALTH}" "Check: docker logs haven-synapse"
    fi
    [[ "$MX_IMAGE" == "$MX_PINNED" ]] || warn "Matrix runs another image than the pinned one" "Run ./install.sh."
    [[ "$MX_PORTS" == 0 ]] || fail "The Matrix container publishes a port" "Only Caddy may reach it."
  fi
  (( $(df -Pk -- "$HAVEN_DATA_DIR" 2>/dev/null | awk 'NR == 2 {print $4 + 0}') >= 5 * 1024 * 1024 )) ||
    warn "Less than 5 GiB free for Matrix data" "Media expires after 90 days unopened; free space elsewhere."
}
