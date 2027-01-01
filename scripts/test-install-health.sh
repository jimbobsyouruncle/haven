#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-install-health.sh
# PURPOSE (plain English):
#   Offline tests for install.sh's service health gate. They need NO root, NO
#   Docker and NO network: every host command install.sh probes is stubbed on
#   PATH, and the whole run is pointed at a scratch app/data tree.
#
#   The bug this covers (B37 D7): a failed hermes-agent health wait only printed
#   a warning, so install.sh still logged install_success and exited 0. The
#   bootstrap trusts that exit code before it cuts over, so an unhealthy Hermes
#   would have been cut over. The fix sets HEALTH_FAILED=1 on a failed Hermes
#   wait, so install.sh exits non-zero and never logs install_success.
#
# CASES:
#   * a healthy open-webui -> install.sh exits 0 and logs install_success
#   * an unhealthy open-webui -> install.sh exits 1 and logs install_failed
#     reason=healthcheck, with no install_success
#   * the Hermes wait window is 300 s (raised from 120 s for a cold first start)
#   * every log() line carries a UTC timestamp, and the run prints the
#     per-phase duration summary (the deploy build-phase card)
#
# USAGE:
#   bash scripts/test-install-health.sh
#
# EXIT CODES:
#   0  every case passed
#   1  one or more cases failed
#   2  a required tool is missing
# ---------------------------------------------------------------------------
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
[[ -f "${REPO}/install.sh" ]] || { echo "FATAL: cannot find install.sh" >&2; exit 2; }
for t in mktemp stat grep cmp; do
  command -v "$t" >/dev/null 2>&1 || { echo "error: $t is required" >&2; exit 2; }
done

PASS=0
FAIL=0
ok()   { PASS=$(( PASS + 1 )); printf 'ok   %s\n' "$*"; }
bad()  { FAIL=$(( FAIL + 1 )); printf 'FAIL %s\n' "$*" >&2; }
check() { if [[ "$2" == "$3" ]]; then ok "$1"; else bad "$1 (expected '$2', got '$3')"; fi; }

WORK="$(mktemp -d)"
if [[ "${KEEP:-0}" == "1" ]]; then
  printf 'keeping %s\n' "$WORK"
else
  trap 'rm -rf -- "$WORK"' EXIT
fi

# --- scratch app + layout ----------------------------------------------------
APP="$WORK/haven"
BIN="$WORK/bin"
BIN_ROOT="$WORK/bin-root"
SYSD="$WORK/systemd"
mkdir -p "$APP/scripts/lib" "$APP/deploy" "$BIN" "$BIN_ROOT" "$SYSD" "$WORK/data" "$WORK/log" "$WORK/work" \
         "$WORK/ws" "$WORK/repos" "$WORK/conf" "$WORK/restic" \
         "$WORK/etc/haven"
cp "$REPO/install.sh" "$APP/install.sh"
cp "$REPO/scripts/lib/haven-env.sh" "$APP/scripts/lib/"
[ -f "$REPO/scripts/lib/progress.sh" ] || { echo "FATAL: scripts/lib/progress.sh is missing" >&2; exit 2; }
cp "$REPO/scripts/lib/progress.sh" "$APP/scripts/lib/"

# install.sh sources scripts/lib/tls.sh and its TLS render step reads the
# tracked templates, so the scratch app tree must carry them too.
mkdir -p "$APP/status"
cp "$REPO/scripts/lib/tls.sh" "$APP/scripts/lib/"
cp "$REPO/scripts/lib/installer-env-render.sh" "$APP/scripts/lib/"
cp "$REPO/scripts/lib/secret-guard-integrity.sh" "$APP/scripts/lib/"
cp "$REPO/scripts/lib/userns-base.sh" "$APP/scripts/lib/"
cp "$REPO/scripts/lib/userns-setup.sh" "$APP/scripts/lib/"
cp "$REPO/scripts/lib/admin-network.sh" "$APP/scripts/lib/"
cp "$REPO/scripts/lib/matrix.sh" "$APP/scripts/lib/"
cp "$REPO/status/Caddyfile.tmpl" "$APP/status/Caddyfile.tmpl"
cp "$REPO/docker-compose.yml.tmpl" "$APP/docker-compose.yml.tmpl"
cp "$REPO/deploy/haven-firewall.service" "$APP/deploy/"
cp "$REPO/deploy/haven-persona-keys.service" "$REPO/deploy/haven-persona-start.service" "$APP/deploy/"
# Give the scratch workspace a git dir so install writes the exclude.
mkdir -p "$APP/openhands" "$WORK/ws/.git/info"
: > "$WORK/ws/.git/info/exclude"
# The agent scripts are not under test here; stub them so the run is quiet.
printf '#!/usr/bin/env bash\nexit 0\n' > "$APP/scripts/setup-agent-workspace.sh"
chmod +x "$APP/scripts/"*.sh

LAYOUT="$WORK/etc/haven/haven.env"
STACK="$WORK/etc/haven/stack.env"
{
  printf 'HAVEN_APP_DIR=%s\n' "$APP"
  printf 'HAVEN_ENV_FILE=%s\n' "$LAYOUT"
  printf 'HAVEN_STACK_ENV_FILE=%s\n' "$STACK"
  printf 'HAVEN_DATA_DIR=%s\n' "$WORK/data"
  printf 'HAVEN_LOG_DIR=%s\n' "$WORK/log"
  printf 'HAVEN_WORK_DIR=%s\n' "$WORK/work"
  printf 'OPENHANDS_WORKSPACE=%s\n' "$WORK/ws"
  printf 'AGENT_REPOS_DIR=%s\n' "$WORK/repos"
  printf 'OPENHANDS_STATE_DIR=%s\n' "$WORK/ohstate"
  printf 'BACKUP_CONF_DIR=%s\n' "$WORK/conf"
  printf 'RESTIC_CACHE_DIR=%s\n' "$WORK/restic"
  printf 'HAVEN_HERMES_HOME_DIR=%s\n' "$WORK/hermes"
  printf 'HAVEN_BACKUP_MODE=system\n'
  printf 'BACKUP_CONTAINER_CONTROL=external\n'
  printf 'HAVEN_UID=1000\n'
  printf 'HAVEN_GID=1000\n'
} > "$LAYOUT"
chmod 644 "$LAYOUT"

# --- stubs -------------------------------------------------------------------
for d in docker git jq openssl sqlite3 rsync tailscale hostname nproc \
         loginctl setfacl apt-get restic; do
  cat > "$BIN/$d" <<'EOF'
#!/usr/bin/env bash
printf "%s stub\n" "$0"
exit 0
EOF
done
cat > "$BIN/docker" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${DOCKER_COMPOSE_ARGV_LOG:-/dev/null}"
printf '%s stub\n' "$0"
exit 0
EOF
# sudo logs its argv and then swallows the call, exactly as before. This
# asserts about the firewall step only, never "sudo was never called".
cat > "$BIN/sudo" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${SUDO_ARGV_LOG:-/dev/null}"
exit 0
EOF
# `id` answers without a real account; chown is a no-op.
cat > "$BIN/id" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == "-u" ]]; then printf "1000\n"; exit 0; fi
if [[ "${1:-}" == "-g" ]]; then printf "1000\n"; exit 0; fi
exec /usr/bin/id "$@"
EOF
# chown records its argv; the cache-reconcile cases also let it clear the
# foreign-owner marker the find stub reports, so a second run sees a repaired
# cache (see the cache-reconcile section at the end).
cat > "$BIN/chown" <<'EOF'
#!/usr/bin/env bash
# The new dedicated directory is an independent ownership operation, not a
# cache repair. Keep its log separate so it cannot clear the cache fixture.
if [[ "$#" == 2 && "$1" =~ ^1000:[0-9]+$ && "$2" == "$FIXTURE_DATA_DIR/status-verifier" ]]; then
  printf '%s\n' "$*" >> "${SOCKET_CHOWN_ARGV_LOG:?}"
  exit 0
fi
if [[ "$#" == 2 && "$1" =~ ^0:[0-9]+$ && "$2" == "$FIXTURE_DATA_DIR/docker-proxy" ]]; then
  exit 0
fi
printf '%s\n' "$*" >> "${CHOWN_ARGV_LOG:-/dev/null}"
rm -f "${FOREIGN_MARKER:-/nonexistent}" 2>/dev/null || true
exit 0
EOF
# find is used by NO other step of install.sh, so modelling the reconcile's
# ownership walk here cannot mask a different call: only the `-print -quit`
# query (the first foreign-owned entry) is answered from the marker file;
# every other invocation runs the real find.
cat > "$BIN/find" <<'EOF'
#!/usr/bin/env bash
if [[ "${*: -1}" == "-quit" ]]; then
  [[ -n "${FOREIGN_MARKER:-}" && -f "${FOREIGN_MARKER}" ]] && cat "${FOREIGN_MARKER}"
  exit 0
fi
exec /usr/bin/find "$@"
EOF
# sleep returns at once so the wait loops spin without real delay.
printf '#!/usr/bin/env bash\nexit 0\n' > "$BIN/sleep"
# getent resolves a docker group and any host name.
cat > "$BIN/getent" <<'EOF'
#!/usr/bin/env bash
case "${1:-}" in
  group) printf 'docker:x:999:\n' ;;
  hosts) printf '127.0.0.1 %s\n' "${2:-}" ;;
  passwd)
    # The cache-reconcile cases choose whether the backup account exists.
    # getent exits 2 for an entry it cannot find, like the real tool.
    [[ "${RECONCILE_ACCOUNT:-1}" == "1" ]] || exit 2
    printf 'haven-backup:x:999:999::/var/lib/haven-backup:/usr/sbin/nologin\n'
    exit 0 ;;
esac
exit 0
EOF
# curl: every endpoint is healthy except open-webui, which follows
# WEBUI_HEALTH ("ok" by default, anything else fails).
cat > "$BIN/curl" <<'EOF'
#!/usr/bin/env bash
# Records every argv (so the TLS probe's --resolve can be asserted), and
# answers the HTTPS status readiness probe from FIX_STATUS_HTTPS_CODE. The
# probe reads %{http_code} from -w, so the code is printed only when -w is
# given; every other endpoint answers healthy.
printf '%s\n' "$*" >> "${CURL_ARGV_LOG:-/dev/null}"
url=""; has_w=0; has_loc=0
for a in "$@"; do
  case "$a" in http*) url="$a" ;; esac
  [[ "$a" == *"%{http_code}"* ]] && has_w=1
  [[ "$a" == *"%{redirect_url}"* ]] && has_loc=1
done
case "$url" in
  *3000/health*) [[ "${WEBUI_HEALTH:-ok}" == "ok" ]] && exit 0 || exit 1 ;;
  https://status.*/status/healthz)
    code="${FIX_STATUS_HTTPS_CODE:-200}"
    if [[ "$has_loc" == "1" ]]; then
      printf '%s' "${FIX_STATUS_HTTPS_LOC:-}"
    elif [[ "$has_w" == "1" ]]; then
      printf '%s' "$code"
    fi
    [[ "$code" == 2* || "$code" == 302 ]] && exit 0 || exit 22 ;;
  *) [[ "$has_w" == "1" ]] && printf '200'
     exit 0 ;;
esac
EOF
# install: record the argv, then do the real copy so the mode and the bytes are
# genuine (the .sandbox-gitconfig assertions depend on that).
cat > "$BIN/install" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${INSTALL_ARGV_LOG:-/dev/null}"
# The cache reconcile runs `install -d -o haven-backup -g haven-backup
# <cache>`; that account does not exist on the builder host, so create the
# directory as this uid and report success.
case " $* " in
  *" -o haven-backup "*)
    for a in "$@"; do last="$a"; done
    mkdir -p "$last"
    exit 0 ;;
esac
exec /usr/bin/install "$@"
EOF
# systemctl: record the argv and answer from a scratch state directory. It also
# has to satisfy the backup scheduler's system-mode calls (daemon-reload, cat,
# enable --now, is-enabled, is-active) or that step starts failing.
cat > "$BIN/systemctl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${SYSTEMCTL_LOG:-/dev/null}"
[[ "${1:-}" == "--user" ]] && shift
cmd="${1:-}"; unit="${2:-}"
state="${SYSTEMCTL_STATE:-/nonexistent}"
case "$cmd" in
  daemon-reload|reload|start|restart|stop|disable) exit 0 ;;
  cat)
    [[ -f "${SYSTEMCTL_UNIT_DIR:-/nonexistent}/${unit}" ]] && exit 0
    case "$unit" in haven-backup*|haven-check*) exit 0 ;; esac
    exit 1 ;;
  enable)
    [[ "$unit" == "--now" ]] && unit="${3:-}"
    [[ -n "$unit" ]] && : > "${state}/${unit}.enabled"
    exit 0 ;;
  is-enabled)
    if [[ -e "${state}/${unit}.enabled" ]]; then printf 'enabled\n'; exit 0; fi
    printf 'disabled\n'; exit 1 ;;
  is-active) printf 'active\n'; exit 0 ;;
  *) exit 0 ;;
esac
EOF
# apt-get: record argv, fail on demand, and on success create the flag file
# the python3 wrappers read, so a "package install" can change the answer.
cat > "$BIN/apt-get" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${APT_ARGV_LOG:-/dev/null}"
(( ${APT_RC:-0} == 0 )) || exit "$APT_RC"
[[ -n "${APT_FLAG:-}" ]] && : > "$APT_FLAG"
exit 0
EOF
chmod +x "$BIN"/*

# Root variant: only `id` differs, so it must win on PATH ahead of $BIN.
cat > "$BIN_ROOT/id" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == "-u" ]]; then printf "0\n"; exit 0; fi
if [[ "${1:-}" == "-g" ]]; then printf "1000\n"; exit 0; fi
exec /usr/bin/id "$@"
EOF
chmod +x "$BIN_ROOT/id"

# A PATH with no systemctl anywhere: symlink farm over the real bin dirs, with
# the stubs layered on top and systemctl left out.
BIN_NOSYS="$WORK/bin-nosystemctl"
mkdir -p "$BIN_NOSYS" "$WORK/sysstate"
for d in /usr/bin /usr/local/bin /usr/sbin; do
  for f in "$d"/*; do
    b="${f##*/}"
    [[ "$b" == "systemctl" ]] && continue
    [[ -e "$BIN_NOSYS/$b" ]] && continue
    ln -s "$f" "$BIN_NOSYS/$b"
  done
done
for f in "$BIN"/*; do
  b="${f##*/}"
  [[ "$b" == "systemctl" ]] && continue
  ln -sfn "$f" "$BIN_NOSYS/$b"
done
ln -sfn "$BIN_ROOT/id" "$BIN_NOSYS/id"

INSTALL_ARGV="$WORK/install-argv.log"
CURL_ARGV="$WORK/curl-argv.log"
SYSTEMCTL_ARGV="$WORK/systemctl-argv.log"
SUDO_ARGV="$WORK/sudo-argv.log"
CHOWN_ARGV="$WORK/chown-argv.log"

# run_install webui_health log [unit_dir] [install_argv_log] [path]
# The path argument picks the variant: ROOT_PATH for the privileged runs and
# BIN_NOSYS for the no-systemctl run. The default is the unprivileged stubs.
run_install() {
  local health="$1" log="$2" rc=0
  local unit_dir="${3:-$SYSD}" argv_log="${4:-$INSTALL_ARGV}"
  local run_path="${5:-$BIN:$PATH}"
  env -u HAVEN_APP_DIR -u HAVEN_DATA_DIR -u HAVEN_LOG_DIR \
      -u HAVEN_WORK_DIR -u HAVEN_STACK_ENV_FILE \
      -u OPENHANDS_WORKSPACE -u AGENT_REPOS_DIR -u OPENHANDS_STATE_DIR \
      -u BACKUP_CONF_DIR -u RESTIC_CACHE_DIR -u HAVEN_HERMES_HOME_DIR \
      -u HAVEN_BACKUP_MODE -u BACKUP_CONTAINER_CONTROL \
      -u HAVEN_UID -u HAVEN_GID -u HAVEN_LAYOUT_UID -u HAVEN_LAYOUT_GID \
      -u OPENROUTER_API_KEY -u CANVAS_STATE_KEY \
      PATH="$run_path" \
      HAVEN_ENV_FILE="$LAYOUT" \
      HAVEN_SYSTEMD_UNIT_DIR="$unit_dir" \
      INSTALL_ARGV_LOG="$argv_log" \
      CHOWN_ARGV_LOG="$CHOWN_ARGV" FIXTURE_DATA_DIR="$WORK/data" \
      SOCKET_CHOWN_ARGV_LOG="$WORK/socket-chown.argv" \
      FOREIGN_MARKER="${FOREIGN_MARKER:-}" \
      RECONCILE_ACCOUNT="${RECONCILE_ACCOUNT:-1}" \
      SUDO_ARGV_LOG="$SUDO_ARGV" \
      DOCKER_COMPOSE_ARGV_LOG="$WORK/docker-compose.argv" \
      SYSTEMCTL_LOG="$SYSTEMCTL_ARGV" \
      CURL_ARGV_LOG="${CURL_ARGV_LOG:-$CURL_ARGV}" \
      FIX_STATUS_HTTPS_CODE="${FIX_STATUS_HTTPS_CODE:-200}" \
      FIX_STATUS_HTTPS_LOC="${FIX_STATUS_HTTPS_LOC:-}" \
      SYSTEMCTL_STATE="$WORK/sysstate" \
      SYSTEMCTL_UNIT_DIR="$unit_dir" \
      WEBUI_HEALTH="$health" \
      LOCAL_DOMAIN=example.test RUNPOD_API_KEY=stub \
      RUNPOD_POD_ID=stub RUNPOD_HOST=stub PI_HOST=stub \
      PEER_HOSTNAMES="none" \
      USER=fixture \
      bash "$APP/install.sh" --non-interactive >> "$log" 2>&1 || rc=$?
  return "$rc"
}
ROOT_PATH="$BIN_ROOT:$BIN:$PATH"

INSTALL_LOG="$WORK/log/install.log"

# ---------------------------------------------------------------------------
# Keys nothing uses (#650). No run above or below is given an OpenRouter or
# Canvas key, so a prompt for one would fail a --non-interactive run.
leftover_fresh_checks() {
  check "a fresh install writes no unused key" "0" \
    "$(grep -cE '^(OPENROUTER_API_KEY|CANVAS_STATE_KEY)=' "$STACK")"
  check "a fresh install creates no OpenHands state folder" "no" \
    "$([[ -e "$WORK/ohstate" ]] && echo yes || echo no)"
}

# ---------------------------------------------------------------------------
echo "== the retired apps are not waited for =="
if grep -qE 'wait_for "hermes-agent"' "$REPO/install.sh"; then
  bad "install.sh still waits for the retired shared Hermes (#565)"
else
  ok "install.sh no longer waits for the retired shared Hermes"
fi
if grep -qE 'wait_for "openhands"' "$REPO/install.sh"; then
  bad "install.sh still waits for the retired OpenHands app (ADR-0012)"
else
  ok "install.sh no longer waits for the retired OpenHands app"
fi

# ---------------------------------------------------------------------------
echo
echo "== a healthy open-webui exits 0 and logs install_success =="
: > "$INSTALL_LOG"
rc=0
run_install ok "$WORK/healthy.log" || rc=$?
check "install.sh exits 0 when every service is healthy" "0" "$rc"
leftover_fresh_checks
if grep -q '^compose -p haven .* up ' "$WORK/docker-compose.argv"; then
  ok "installer keeps the haven Compose project from a haven checkout"
else
  bad "installer derives a different Compose project from the new root"
fi
if grep -q 'EVENT .*event=install_success' "$INSTALL_LOG"; then
  ok "install_success was logged"
else
  bad "install_success was not logged"
  sed 's/^/      /' "$WORK/healthy.log" >&2
fi
if grep -q 'EVENT .*event=install_failed' "$INSTALL_LOG"; then
  bad "install_failed was logged on a healthy run"
else
  ok "no install_failed event on a healthy run"
fi

# ---------------------------------------------------------------------------
echo
echo "== the retired shared Hermes data (#565) =="
if [[ -e "$WORK/data/hermes_data" ]]; then
  bad "a fresh install created hermes_data"
else
  ok "a fresh install creates no hermes_data"
fi
mkdir -p "$WORK/data/hermes_data/profiles/ciso"
printf 'retained\n' > "$WORK/data/hermes_data/profiles/ciso/state.db"
chmod 700 "$WORK/data/hermes_data/profiles"
hermes_tree() { (cd "$WORK/data/hermes_data" && find . -printf '%p %y %m %u %g %s %T@\n' && find . -type f -exec sha256sum {} +) | LC_ALL=C sort; }
HERMES_BEFORE="$(hermes_tree)"
: > "$WORK/docker-compose.argv"
rc=0
run_install ok "$WORK/upgrade.log" || rc=$?
check "an upgrade with retained hermes_data exits 0" "0" "$rc"
check "the upgrade leaves hermes_data unchanged" "$HERMES_BEFORE" "$(hermes_tree)"
if grep -qF -- '--remove-orphans' <<< "$(grep -E '^compose .* up ' "$WORK/docker-compose.argv")"; then
  ok "compose up removes orphans, so the retired hermes-agent container goes"
else
  bad "compose up does not remove the retired hermes-agent container"
fi
if grep -qE '^compose .* down .*(-v|--volumes)' "$WORK/docker-compose.argv"; then
  bad "the upgrade removed volumes"
else
  ok "the upgrade removes no volumes"
fi
rm -rf "$WORK/data/hermes_data"

# ---------------------------------------------------------------------------
echo
echo "== the deploy log is timestamped and timed per phase =="
if grep -q '^\[ \* \] ' "$WORK/healthy.log"; then
  ok "the healthy run printed log() lines"
else
  bad "the healthy run printed no log() lines"
fi
unstamped="$(grep '^\[ \* \] ' "$WORK/healthy.log" \
  | grep -cvE '^\[ \* \] [0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z ' || true)"
check "every log() line carries a UTC timestamp" "0" "${unstamped:-0}"
if grep -q 'Phase durations (s): pull=' "$WORK/healthy.log"; then
  ok "the per-phase duration summary was printed"
else
  bad "the per-phase duration summary was not printed"
  sed 's/^/      /' "$WORK/healthy.log" >&2
fi

# ---------------------------------------------------------------------------
echo
echo "== an unhealthy open-webui exits non-zero and logs install_failed (D7) =="
: > "$INSTALL_LOG"
rc=0
run_install bad "$WORK/unhealthy.log" || rc=$?
check "install.sh exits non-zero when open-webui is unhealthy" "1" "$rc"
if grep -q 'EVENT .*event=install_failed.*reason=healthcheck' "$INSTALL_LOG"; then
  ok "install_failed reason=healthcheck was logged"
else
  bad "install_failed reason=healthcheck was not logged"
fi
if grep -q 'EVENT .*event=install_success' "$INSTALL_LOG"; then
  bad "install_success was logged despite an unhealthy open-webui"
else
  ok "install_success was NOT logged for an unhealthy open-webui"
fi
if grep -q 'open-webui did not become healthy' "$WORK/unhealthy.log"; then
  ok "the failed Open WebUI wait is reported"
else
  bad "the failed Open WebUI wait was not reported"
fi

# ---------------------------------------------------------------------------
echo
echo "== git ownership: no blanket safe.directory =="
if ! grep -qF "safe.directory '*'" "$REPO/doctor.sh" \
   && ! grep -Eq "safe\.directory[[:space:]]*=[[:space:]]*['\"]?\\*" "$REPO/doctor.sh"; then
  ok "doctor.sh recommends no blanket safe.directory"
else
  bad "doctor.sh still recommends a blanket safe.directory"
fi
# Behavioural: the legacy workspace is retained data now (ADR-0012). The
# install path no longer prepares or refreshes it: it writes no sandbox config,
# changes nothing under the clone and pulls no agent-server image.
: > "$WORK/gitcfg.log"
: > "$WORK/docker-compose.argv"
WS_BEFORE="$(cd "$WORK/ws" && find . -printf '%p %m\n' | LC_ALL=C sort)"
rc=0
run_install ok "$WORK/gitcfg.log" || rc=$?
cp "$WORK/docker-compose.argv" "$WORK/gitcfg-docker.log" 2>/dev/null || : > "$WORK/gitcfg-docker.log"
check "install.sh exits 0 with the retired workspace in place" "0" "$rc"
if [[ -e "$WORK/ws/.sandbox-gitconfig" ]]; then
  bad "install.sh still writes .sandbox-gitconfig into the retired workspace"
else
  ok "install.sh writes no .sandbox-gitconfig into the retired workspace"
fi
check "install.sh leaves the retired workspace tree unchanged" "$WS_BEFORE" \
  "$(cd "$WORK/ws" && find . -printf '%p %m\n' | LC_ALL=C sort)"
if [[ ! -s "$WORK/gitcfg-docker.log" ]]; then
  bad "the docker argv log is empty, so the image check proves nothing"
elif grep -qF 'openhands-agent-server' "$WORK/gitcfg-docker.log"; then
  bad "install.sh still pulls or runs the retired agent-server image"
else
  ok "install.sh no longer pulls or runs the retired agent-server image"
fi
if grep -qF -e "\"\${APP_DIR}/scripts/setup-agent-workspace.sh\"" -e 'prepare_openhands_workspace' \
     <(grep -v '^[[:space:]]*#' "$REPO/install.sh"); then
  bad "install.sh still runs the retired workspace preparation"
else
  ok "install.sh no longer runs the retired workspace preparation"
fi

# ---------------------------------------------------------------------------
echo
echo "== the deploy path installs and enables the boot firewall unit =="
UNIT="haven-firewall.service"
UNIT_SRC="$REPO/deploy/haven-firewall.service"
UNIT_INSTALLED="$SYSD/$UNIT"

# The firewall step must not shell out through sudo at all. Match only the argv
# that would belong to this step: the unit, systemctl, or an install of the
# unit.
firewall_sudo() {
  grep -E "haven-firewall|systemctl|(^|[[:space:]])install([[:space:]].*/)?haven" \
    "$SUDO_ARGV" 2>/dev/null || true
}

# (a) fresh root run: install the unit 0644 into the scratch unit dir, reload,
# enable, verify. The installer must not start it, and must never use sudo.
rm -f "$UNIT_INSTALLED"; : > "$INSTALL_ARGV"; : > "$SYSTEMCTL_ARGV"; : > "$SUDO_ARGV"
rm -rf "${WORK:?}/sysstate"; mkdir -p "$WORK/sysstate"
: > "$INSTALL_LOG"
rc=0
run_install ok "$WORK/fw-fresh.log" "$SYSD" "$INSTALL_ARGV" "$ROOT_PATH" || rc=$?
check "root run with the firewall unit exits 0" "0" "$rc"

if grep -F -- "-m 0644" "$INSTALL_ARGV" | grep -F "$APP/deploy/$UNIT $UNIT_INSTALLED.tmp" >/dev/null; then
  ok "install recorded -m 0644 of the unit into the scratch unit dir"
else
  bad "install did not record a -m 0644 copy of the unit into the scratch unit dir"
  sed 's/^/      /' "$INSTALL_ARGV" >&2
fi
if [[ -f "$UNIT_INSTALLED" ]]; then
  ok "the unit file exists in the scratch unit dir"
else
  bad "the unit file was not written to the scratch unit dir"
fi
check "the installed unit has mode 0644" "644" "$(stat -c '%a' "$UNIT_INSTALLED" 2>/dev/null)"
if cmp -s "$UNIT_SRC" "$UNIT_INSTALLED"; then
  ok "the installed unit matches the shipped unit"
else
  bad "the installed unit differs from the shipped unit"
fi
if grep -qxF 'daemon-reload' "$SYSTEMCTL_ARGV"; then
  ok "systemctl daemon-reload was recorded"
else
  bad "systemctl daemon-reload was not recorded"
fi
if grep -qxF "enable $UNIT" "$SYSTEMCTL_ARGV"; then
  ok "systemctl enable $UNIT was recorded"
else
  bad "systemctl enable $UNIT was not recorded"
fi
if grep -qxF "is-enabled $UNIT" "$SYSTEMCTL_ARGV"; then
  ok "systemctl is-enabled $UNIT verified the result"
else
  bad "systemctl is-enabled $UNIT was not run"
fi
if grep -E '^(enable|start|restart|disable) ' "$SYSTEMCTL_ARGV" | grep -- '--now' >/dev/null; then
  bad "the firewall unit was enabled with --now (rules must not be re-applied here)"
else
  ok "the firewall unit was enabled without --now"
fi
if grep -Eq '^(start|restart|disable) '"$UNIT"'$' "$SYSTEMCTL_ARGV"; then
  bad "the firewall unit was started, restarted or disabled"
else
  ok "the firewall unit was not started, restarted or disabled"
fi
if grep -q 'EVENT .*event=sandbox_firewall_unit_installed' "$INSTALL_LOG"; then
  ok "sandbox_firewall_unit_installed was logged"
else
  bad "sandbox_firewall_unit_installed was not logged"
fi
if grep -Eq '(^|[[:space:]])sudo([[:space:]]|$)' "$INSTALL_ARGV" "$SYSTEMCTL_ARGV"; then
  bad "sudo appears in a recorded install/systemctl argv"
else
  ok "no sudo in any recorded install/systemctl argv"
fi
if firewall_sudo | grep . >/dev/null; then
  bad "the firewall step shelled out through sudo"
  firewall_sudo | sed 's/^/      sudo /' >&2
else
  ok "the firewall step made no sudo call"
fi

# (b) rerun: byte-identical unit, still enabled, exit 0.
snapshot="$WORK/unit-first.bin"
cp "$UNIT_INSTALLED" "$snapshot" 2>/dev/null || true
: > "$SYSTEMCTL_ARGV"
rc=0
run_install ok "$WORK/fw-rerun.log" "$SYSD" "$INSTALL_ARGV" "$ROOT_PATH" || rc=$?
check "a second root run exits 0" "0" "$rc"
if cmp -s "$snapshot" "$UNIT_INSTALLED"; then
  ok "a second run leaves the unit byte-identical"
else
  bad "a second run changed the unit file"
fi
if [[ -e "$WORK/sysstate/$UNIT.enabled" ]]; then
  ok "the unit stays enabled after the rerun"
else
  bad "the unit is no longer enabled after the rerun"
fi
if grep -q 'already enabled' "$WORK/fw-rerun.log"; then
  ok "the rerun reports the unit as already enabled"
else
  bad "the rerun did not report the unit as already enabled"
fi
if grep -qxF "is-enabled $UNIT" "$SYSTEMCTL_ARGV"; then
  ok "the rerun still verifies is-enabled"
else
  bad "the rerun did not verify is-enabled"
fi

# (c) non-root: warn, exit 0, no install of the unit and no mutating systemctl.
rm -f "$UNIT_INSTALLED"; : > "$INSTALL_ARGV"; : > "$SYSTEMCTL_ARGV"; : > "$SUDO_ARGV"
rm -rf "${WORK:?}/sysstate"; mkdir -p "$WORK/sysstate"
: > "$INSTALL_LOG"
rc=0
run_install ok "$WORK/fw-nonroot.log" "$SYSD" "$INSTALL_ARGV" || rc=$?
check "a non-root run still exits 0" "0" "$rc"
if grep -q 'needs root to install' "$WORK/fw-nonroot.log"; then
  ok "the non-root run warns about the firewall unit"
else
  bad "the non-root run did not warn about the firewall unit"
fi
if grep -q 'EVENT .*event=sandbox_firewall_unit_failed .*reason=not_root' "$INSTALL_LOG"; then
  ok "sandbox_firewall_unit_failed reason=not_root was logged"
else
  bad "sandbox_firewall_unit_failed reason=not_root was not logged"
fi
if grep -qF "$UNIT" "$INSTALL_ARGV"; then
  bad "the non-root run recorded an install of the firewall unit"
else
  ok "the non-root run recorded no install of the firewall unit"
fi
if grep -Eq "^(enable|start|restart|disable|daemon-reload)" "$SYSTEMCTL_ARGV"; then
  bad "the non-root run recorded a mutating systemctl call"
else
  ok "the non-root run recorded no mutating systemctl call"
fi
if [[ -e "$UNIT_INSTALLED" ]]; then
  bad "the non-root run wrote the unit file"
else
  ok "the non-root run wrote no unit file"
fi
if firewall_sudo | grep . >/dev/null; then
  bad "the non-root run shelled out through sudo for the firewall step"
  firewall_sudo | sed 's/^/      sudo /' >&2
else
  ok "the non-root run made no sudo call for the firewall step"
fi

# (d) systemctl absent: warn, exit 0, and the unit is not installed.
rm -f "$UNIT_INSTALLED"; : > "$INSTALL_ARGV"; : > "$SYSTEMCTL_ARGV"; : > "$SUDO_ARGV"
: > "$INSTALL_LOG"
rc=0
run_install ok "$WORK/fw-nosystemctl.log" "$SYSD" "$INSTALL_ARGV" "$BIN_NOSYS" || rc=$?
check "a run without systemctl still exits 0" "0" "$rc"
if grep -q 'systemctl is unavailable' "$WORK/fw-nosystemctl.log"; then
  ok "the run without systemctl warns"
else
  bad "the run without systemctl did not warn"
fi
if grep -q 'EVENT .*event=sandbox_firewall_unit_failed .*reason=systemctl_missing' "$INSTALL_LOG"; then
  ok "sandbox_firewall_unit_failed reason=systemctl_missing was logged"
else
  bad "sandbox_firewall_unit_failed reason=systemctl_missing was not logged"
fi
if [[ -e "$UNIT_INSTALLED" ]]; then
  bad "the run without systemctl installed the unit anyway"
else
  ok "the run without systemctl installed nothing"
fi

# ---------------------------------------------------------------------------
echo
echo "== the backup cache ownership reconcile runs on every system-mode install =="
# Criterion: a root-owned nested directory under the cache must be converged by
# the installer, not by a by-hand chown, and a second run must do nothing. The
# reconcile rides install_backup_scheduler_system(), i.e. STEP 11, so these runs
# pass NO --no-start. The ownership walk is modelled (find -print -quit answers
# from FOREIGN_MARKER, chown clears it) because the builder host has neither a
# haven-backup account nor root.
# Regression for hosted runners whose Docker socket group is not 999.
GID_MARKER="$WORK/gid-marker"
printf 'foreign cache entry\n' > "$GID_MARKER"
env FIXTURE_DATA_DIR="$WORK/data" SOCKET_CHOWN_ARGV_LOG="$WORK/socket-chown.argv" \
  FOREIGN_MARKER="$GID_MARKER" CHOWN_ARGV_LOG="$CHOWN_ARGV" \
  "$BIN/chown" 1000:113 "$WORK/data/status-verifier"
if [[ -f "$GID_MARKER" ]] && grep -qxF "1000:113 $WORK/data/status-verifier" "$WORK/socket-chown.argv"; then
  ok "a non-default socket GID does not clear the cache ownership marker"
else
  bad "a non-default socket GID was mistaken for a cache repair"
fi
rm -f "$GID_MARKER"
CACHE_UNDER_TEST="$WORK/restic"
UNIT_INSTALLED="$SYSD/$UNIT"
# STEP 11 needs a syntactically valid backup.sh and system-mode credentials
# BEFORE it reaches the scheduler repair, which is where the reconcile runs. The
# credential files are fixed placeholders; nothing is read from them here.
mkdir -p "$APP/backup/system" "$WORK/conf"
cp "$REPO/backup/backup.sh" "$APP/backup/"
cp "$REPO"/backup/system/*.service "$REPO"/backup/system/*.timer "$APP/backup/system/"
printf 'RESTIC_REPOSITORY=s3:https://example.invalid/bucket\nAWS_ACCESS_KEY_ID=t\nAWS_SECRET_ACCESS_KEY=t\n' > "$WORK/conf/r2.env"
printf 'pw\n' > "$WORK/conf/repo-password"
chmod 600 "$WORK/conf/r2.env" "$WORK/conf/repo-password"
# System mode resolves the credentials to the credstore by default; name the
# scratch directory instead so the credential-exists path (and thus the
# scheduler repair, where the reconcile lives) is the one exercised.
cp "$LAYOUT" "$WORK/etc/haven/haven.env.no-cred-dir"
printf 'HAVEN_BACKUP_CRED_DIR=%s\n' "$WORK/conf" >> "$LAYOUT"

# (a) every installation: a foreign-owned entry is repaired once.
rm -f "$UNIT_INSTALLED"; : > "$INSTALL_ARGV"; : > "$SYSTEMCTL_ARGV"
rm -f "$CHOWN_ARGV"; rm -rf "${WORK:?}/sysstate"; mkdir -p "$WORK/sysstate"
mkdir -p "$CACHE_UNDER_TEST/repoX/snapshots/19"
FOREIGN_MARKER="$WORK/foreign-owner" && export FOREIGN_MARKER
printf '%s\n' "$CACHE_UNDER_TEST/repoX/snapshots/19" > "$FOREIGN_MARKER"
RECONCILE_ACCOUNT=1
: > "$INSTALL_LOG"
rc=0
run_install ok "$WORK/cache-repair.log" "$SYSD" "$INSTALL_ARGV" "$ROOT_PATH" || rc=$?
check "the cache-repair run exits 0" "0" "$rc"
if grep -q "EVENT .*event=backup_cache_ownership_repaired .*path=${CACHE_UNDER_TEST}" "$INSTALL_LOG"; then
  ok "backup_cache_ownership_repaired names the cache"
else
  bad "backup_cache_ownership_repaired was not logged"
  sed 's/^/      /' "$WORK/cache-repair.log" >&2
fi
if grep -qxF "haven-backup:haven-backup $CACHE_UNDER_TEST" "$CHOWN_ARGV" 2>/dev/null \
   || grep -qF -- "-R haven-backup:haven-backup $CACHE_UNDER_TEST" "$CHOWN_ARGV" 2>/dev/null; then
  ok "the repair chowns -R the resolved cache path only"
else
  bad "no chown -R of the resolved cache path was recorded"
  sed 's/^/      /' "$CHOWN_ARGV" >&2 || true
fi
if grep -qF "$WORK/data" "$CHOWN_ARGV" 2>/dev/null || grep -qF "$WORK/work" "$CHOWN_ARGV" 2>/dev/null; then
  bad "the repair chowned outside the cache (staging/work touched)"
else
  ok "the repair touched nothing outside the cache"
fi
if grep -qF '/etc/credstore' "$CHOWN_ARGV" 2>/dev/null; then
  bad "the repair touched the credstore"
else
  ok "the repair never touches the credstore"
fi

# (b) idempotence: the marker was cleared, so a second run repairs nothing.
: > "$CHOWN_ARGV"; : > "$INSTALL_LOG"
rc=0
run_install ok "$WORK/cache-rerun.log" "$SYSD" "$INSTALL_ARGV" "$ROOT_PATH" || rc=$?
check "the second cache run exits 0" "0" "$rc"
if grep -q 'EVENT .*event=backup_cache_ownership_repaired' "$INSTALL_LOG"; then
  bad "a second run emitted a repair event for an already-correct cache"
else
  ok "a second run emits no repair event"
fi
if [[ -s "$CHOWN_ARGV" ]]; then
  bad "a second run chowned an already-correct cache"
else
  ok "a second run performs no chown"
fi

# (c) missing account: warn + skipped event, exit 0, no chown.
: > "$CHOWN_ARGV"; : > "$INSTALL_LOG"
printf '%s\n' "$CACHE_UNDER_TEST/repoX/snapshots/19" > "$FOREIGN_MARKER"
RC_ACCOUNT_OLD="$RECONCILE_ACCOUNT"; RECONCILE_ACCOUNT=0
rc=0
run_install ok "$WORK/cache-noaccount.log" "$SYSD" "$INSTALL_ARGV" "$ROOT_PATH" || rc=$?
RECONCILE_ACCOUNT="$RC_ACCOUNT_OLD"
check "a run without the backup account exits 0" "0" "$rc"
if grep -q 'EVENT .*event=backup_cache_reconcile_skipped .*reason=no_account' "$INSTALL_LOG"; then
  ok "backup_cache_reconcile_skipped reason=no_account was logged"
else
  bad "backup_cache_reconcile_skipped reason=no_account was not logged"
fi
if [[ -s "$CHOWN_ARGV" ]]; then
  bad "a run without the backup account chowned the cache"
else
  ok "a run without the backup account performs no chown"
fi

# (c2) root-run cache isolation: the root-invoked backup (--init and the first
# backup) must NOT write into the unit cache, or it leaves root:root entries the
# haven-backup account can never write. Asserted on the CODE: run_backup
# overrides RESTIC_CACHE_DIR with the dedicated -root cache.
if grep -qF "RESTIC_CACHE_DIR=\"\$BACKUP_ROOT_CACHE_DIR\"" "$REPO/install.sh" \
   && grep -qF "BACKUP_ROOT_CACHE_DIR=\"\${RESTIC_CACHE_DIR}-root\"" "$REPO/install.sh"; then
  ok "run_backup gives the root-invoked backup its own cache"
else
  bad "run_backup does not isolate the root-invoked backup's cache"
fi
# Only the units keep a persistent cache (#667): run_backup empties the root
# run's cache afterwards, keeps backup.sh's exit code and follows no symlink.
RB="$WORK/run-backup"; mkdir -p "$RB/app/backup" "$RB/cache/sub" "$RB/outside"
: > "$RB/outside/keep"; ln -s "$RB/outside" "$RB/cache/link"; : > "$RB/cache/sub/blob"
printf '#!/usr/bin/env bash\nexit 3\n' > "$RB/app/backup/backup.sh"; chmod +x "$RB/app/backup/backup.sh"
mkdir -p "$RB/bin"; printf '#!/usr/bin/env bash\n' > "$RB/bin/warn"; chmod +x "$RB/bin/warn"
rc=0
(
  set -e
  eval "$(sed -n '/^  run_backup() {$/,/^  }$/p' "$REPO/install.sh")"
  PATH="$RB/bin:$PATH" BACKUP_MODE=system BACKUP_ROOT_CACHE_DIR="$RB/cache" \
    BACKUP_CRED_DIR="$RB" APP_DIR="$RB/app" run_backup --init
) || rc=$?
if [[ "$rc" == 3 && -d "$RB/cache" && -z "$(ls -A "$RB/cache")" && -e "$RB/outside/keep" ]]; then
  ok "run_backup empties the root cache, keeps the exit code and follows no symlink"
else
  bad "run_backup did not empty the root cache safely (rc=${rc})"
fi
if grep -qF 'Environment=RESTIC_CACHE_DIR=/var/cache/haven-backup' "$REPO/backup/system/haven-backup-upload.service"; then
  ok "the upload unit still pins the haven-backup cache"
else
  bad "the upload unit no longer pins the haven-backup cache"
fi

# (d) user mode is a no-op: no reconcile at all, even as root with an account.
: > "$CHOWN_ARGV"; : > "$INSTALL_LOG"
printf '%s\n' "$CACHE_UNDER_TEST/repoX/snapshots/19" > "$FOREIGN_MARKER"
LAYOUT_SAVED="$WORK/etc/haven/haven.env.user-mode"
sed 's/^HAVEN_BACKUP_MODE=system$/HAVEN_BACKUP_MODE=user/' "$LAYOUT" > "$LAYOUT_SAVED"
cp "$LAYOUT" "$WORK/etc/haven/haven.env.system-mode"
cp "$STACK" "$WORK/etc/haven/stack.env.system-mode"
cp "$LAYOUT_SAVED" "$LAYOUT"
# The installer writes BACKUP_LOG into the STACK file, and the earlier system
# runs pinned it at the system-mode path. Point it back at the user-mode log so
# the no-op case tests the reconcile, not a stale stack pin.
sed -i "s#^BACKUP_LOG=.*#BACKUP_LOG=${WORK}/log/backup.log#" "$STACK"
rc=0
run_install ok "$WORK/cache-usermode.log" "$SYSD" "$INSTALL_ARGV" "$ROOT_PATH" || rc=$?
cp "$WORK/etc/haven/haven.env.system-mode" "$LAYOUT"
cp "$WORK/etc/haven/stack.env.system-mode" "$STACK"
check "a user-mode run exits 0" "0" "$rc"
if grep -q 'event=backup_cache_ownership_repaired\|event=backup_cache_reconcile_skipped' "$INSTALL_LOG"; then
  bad "user mode ran the cache reconcile"
else
  ok "user mode is a no-op for the cache reconcile"
fi
if [[ -s "$CHOWN_ARGV" ]]; then
  bad "a user-mode run chowned the cache"
else
  ok "a user-mode run performs no chown"
fi

# ---------------------------------------------------------------------------
# B77: the readiness probe must not accept a redirect.
#
# With TLS on, port 80 is redirect-only, so waiting on http://<loopback>:80 and
# accepting the answer would either wait on a redirect page or pass against a
# plaintext bypass. The probe must instead wait on the certificate-bearing
# status name over HTTPS, with an explicit --resolve and no follow.
#
# TLS state is expressed the way a real host expresses it: in the stack env file
# that install.sh itself reads at STEP 2 (HAVEN_STACK_ENV_FILE). Setting
# TLS_ENABLED=yes in the process environment alone is NOT enough, because the
# stack file load overrides it -- which is exactly what the first version of
# this fixture got wrong. TLS_DOMAIN must also differ from LOCAL_DOMAIN, and
# ACME_EMAIL must contain one '@'; the fixture builds that address from
# fragments so the tracked source holds no address literal.
echo
echo "== B77: the status readiness probe is TLS-aware =="

AT='@'
FIX_EMAIL="operator${AT}proxy.example.test"
FIX_TLS_DOMAIN="proxy.example.test"

set_stack_tls() {  # on|off
  local want="$1" tmp
  tmp="$(mktemp)"
  grep -vE '^(TLS_ENABLED|TLS_DOMAIN|ACME_EMAIL|TLS_VALIDATION|ACME_DNS_PROVIDER)=' "$STACK" > "$tmp"
  {
    cat "$tmp"
    if [[ "$want" == "on" ]]; then
      printf 'TLS_ENABLED=yes\n'
      printf 'TLS_DOMAIN=%s\n' "$FIX_TLS_DOMAIN"
      printf 'ACME_EMAIL=%s\n' "$FIX_EMAIL"
      # http-01 keeps the fixture free of a credential FILE while still
      # exercising a real TLS-on render.
      printf 'TLS_VALIDATION=http\n'
      printf 'ACME_DNS_PROVIDER=cloudflare\n'
    else
      printf 'TLS_ENABLED=no\n'
      printf 'TLS_DOMAIN=%s\n' "$FIX_TLS_DOMAIN"
    fi
  } > "$STACK"
  rm -f -- "$tmp"
  chmod 600 "$STACK"
}

# Guard the guard: if the fixture cannot actually put the installer into TLS
# mode, say so instead of reporting a meaningless pass below.
set_stack_tls on
if grep -qx 'TLS_ENABLED=yes' "$STACK"; then
  ok "fixture: the stack env file asks for TLS"
else
  bad "fixture: the stack env file does not ask for TLS"
fi

: > "$CURL_ARGV"
run_install ok "$WORK/tls-probe-ok.log" || true
if grep -q -- '--resolve status.proxy.example.test:443:' "$CURL_ARGV"; then
  ok "TLS on: the status probe uses --resolve for the certificate-bearing name"
else
  bad "TLS on: the status probe does not use --resolve for status.<TLS_DOMAIN>"
fi
if grep -q 'https://status\.proxy\.example\.test/status/healthz' "$CURL_ARGV"; then
  ok "TLS on: the status probe targets https://status.<TLS_DOMAIN>/status/healthz"
else
  bad "TLS on: the status probe does not target the HTTPS status name"
fi
if grep -qE 'http://[^ ]*:80/status/healthz' "$CURL_ARGV"; then
  bad "TLS on: the status probe still probed port 80"
else
  ok "TLS on: the status probe no longer probes port 80"
fi
if grep -qE -- '(^| )-L( |$)|--location' "$CURL_ARGV"; then
  bad "TLS on: the status probe follows redirects (-L)"
else
  ok "TLS on: the status probe never follows a redirect"
fi

# A 308 on the HTTPS status name must NOT be accepted as ready.
: > "$CURL_ARGV"
rc=0
FIX_STATUS_HTTPS_CODE=308 run_install ok "$WORK/tls-probe-308.log" || rc=$?
if grep -q 'did not become healthy' "$WORK/tls-probe-308.log"; then
  ok "TLS on: a 308 over HTTPS is refused as not ready"
else
  bad "TLS on: a 308 over HTTPS was accepted as ready"
  sed 's/^/      /' "$WORK/tls-probe-308.log" | tail -30 >&2
fi
if grep -q '3xx is refused' "$WORK/tls-probe-308.log"; then
  ok "TLS on: the refusal names the 3xx rule"
else
  bad "TLS on: the refusal does not name the 3xx rule"
fi

# TLS off keeps today's port-80 probe, unchanged.
set_stack_tls off
: > "$CURL_ARGV"
run_install ok "$WORK/tls-off-probe.log" || true
if grep -qE 'http://[^ ]*:80/status/healthz' "$CURL_ARGV"; then
  ok "TLS off: the status probe is still the port-80 one"
else
  bad "TLS off: the port-80 status probe disappeared"
fi
if grep -q -- '--resolve' "$CURL_ARGV"; then
  bad "TLS off: the probe used --resolve, which it never did before"
else
  ok "TLS off: no --resolve is used"
fi

# ---------------------------------------------------------------------------
# B86: the readiness probe accepts ONE redirect shape -- a 302 to
# https://<TLS_DOMAIN>/auth/login, with ?next= ignored -- and nothing else.
# forward_auth sends every vhost, status.<TLS_DOMAIN> included, to the APEX
# login, so the Location host is the TLS apex, not the probed host.
# HEALTH_FAILED semantics are unchanged: a refused probe still only warns.
set_stack_tls on

# (a) status.<TLS_DOMAIN> probe answered by 302 to the APEX login: healthy,
# and no status-page warning. This is the healthy forward_auth behaviour.
: > "$CURL_ARGV"
rc=0
FIX_STATUS_HTTPS_CODE=302 \
  FIX_STATUS_HTTPS_LOC="https://${FIX_TLS_DOMAIN}/auth/login?next=%2Fstatus%2Fhealthz" \
  run_install ok "$WORK/tls-probe-login.log" || rc=$?
check "B86: a 302 to the apex /auth/login still exits 0" "0" "$rc"
if grep -q 'status page healthy after' "$WORK/tls-probe-login.log"; then
  ok "B86: a 302 to the apex /auth/login is healthy"
else
  bad "B86: a 302 to the apex /auth/login was not treated as healthy"
  sed 's/^/      /' "$WORK/tls-probe-login.log" | tail -20 >&2
fi
if grep -q 'Status reverse proxy initializing' "$WORK/tls-probe-login.log"; then
  bad "B86: a healthy TLS-on deploy still printed the status-page warning"
else
  ok "B86: a healthy TLS-on deploy prints no status-page warning"
fi

# (b) 302 anywhere else: refused, and it warns.
: > "$CURL_ARGV"
rc=0
FIX_STATUS_HTTPS_CODE=302 \
  FIX_STATUS_HTTPS_LOC="https://${FIX_TLS_DOMAIN}/somewhere-else" \
  run_install ok "$WORK/tls-probe-other.log" || rc=$?
check "B86: a 302 to another path still exits 0 (warn only)" "0" "$rc"
if grep -q 'did not become healthy' "$WORK/tls-probe-other.log"; then
  ok "B86: a 302 to another path is refused"
else
  bad "B86: a 302 to another path was accepted as ready"
fi
if grep -q 'Status reverse proxy initializing' "$WORK/tls-probe-other.log"; then
  ok "B86: a refused 302 warns about the status page"
else
  bad "B86: a refused 302 printed no status-page warning"
fi

# (c) 302 -> /auth/login on a DIFFERENT host: refused.
: > "$CURL_ARGV"
rc=0
FIX_STATUS_HTTPS_CODE=302 \
  FIX_STATUS_HTTPS_LOC="https://elsewhere.example.test/auth/login" \
  run_install ok "$WORK/tls-probe-other-host.log" || rc=$?
check "B86: a cross-host login 302 still exits 0 (warn only)" "0" "$rc"
if grep -q 'did not become healthy' "$WORK/tls-probe-other-host.log"; then
  ok "B86: a cross-host login 302 is refused"
else
  bad "B86: a cross-host login 302 was accepted as ready"
fi

# (c2) 302 -> /auth/login on a LOOKALIKE host (evil-<TLS_DOMAIN>): refused.
# The apex match is exact, never a suffix match.
: > "$CURL_ARGV"
rc=0
FIX_STATUS_HTTPS_CODE=302 \
  FIX_STATUS_HTTPS_LOC="https://evil-${FIX_TLS_DOMAIN}/auth/login" \
  run_install ok "$WORK/tls-probe-lookalike.log" || rc=$?
check "B86: a lookalike-host login 302 still exits 0 (warn only)" "0" "$rc"
if grep -q 'did not become healthy' "$WORK/tls-probe-lookalike.log"; then
  ok "B86: a lookalike-host login 302 is refused"
else
  bad "B86: a lookalike-host login 302 was accepted as ready"
fi

# (d) 200 is healthy and warns about nothing.
: > "$CURL_ARGV"
rc=0
FIX_STATUS_HTTPS_CODE=200 run_install ok "$WORK/tls-probe-200.log" || rc=$?
check "B86: a 200 still exits 0" "0" "$rc"
if grep -q 'status page healthy after' "$WORK/tls-probe-200.log"; then
  ok "B86: a 200 is healthy"
else
  bad "B86: a 200 is no longer healthy"
fi

# (e) 308 is still refused, with the B77 wording.
: > "$CURL_ARGV"
rc=0
FIX_STATUS_HTTPS_CODE=308 run_install ok "$WORK/tls-probe-308-b86.log" || rc=$?
check "B86: a 308 still exits 0 (warn only)" "0" "$rc"
if grep -q 'did not become healthy' "$WORK/tls-probe-308-b86.log"; then
  ok "B86: a 308 is still refused"
else
  bad "B86: a 308 was accepted as ready"
fi

# ---------------------------------------------------------------------------
echo
echo "== the legacy OpenHands runtime is retired on deploy (ADR-0012) =="
# A root run on a host that still has the retired conversation prune timer
# installed. Its own unit dir keeps the firewall assertions above independent.
RET_SYSD="$WORK/systemd-retire"
mkdir -p "$RET_SYSD"
# Retained data (ADR-0012 decision 2): sentinels in the state dir and in the
# workspace conversations tree. Nothing in the deploy may delete or move them.
mkdir -p "$WORK/ohstate" "$WORK/ws/conversations/c1"
printf 'keep\n' > "$WORK/ohstate/openhands.db"
printf 'keep\n' > "$WORK/ohstate/settings.json"
printf 'keep\n' > "$WORK/ws/conversations/c1/events.json"
: > "$RET_SYSD/haven-prune.timer"
: > "$RET_SYSD/haven-prune.service"
: > "$SYSTEMCTL_ARGV"
: > "$WORK/docker-compose.argv"
rm -rf "${WORK:?}/sysstate"; mkdir -p "$WORK/sysstate"
rc=0
run_install ok "$WORK/retire.log" "$RET_SYSD" "$INSTALL_ARGV" "$ROOT_PATH" || rc=$?
check "a root run on a host with the retired units exits 0" "0" "$rc"
DOCKER_RET="$(cat "$WORK/docker-compose.argv")"
COMPOSE_RET="$(grep -F 'compose' <<< "$DOCKER_RET" || true)"
if grep -qF 'docker-compose.openhands.yml' <<< "$COMPOSE_RET"; then
  bad "a compose call still passes the retired OpenHands overlay"
elif grep -qF 'hermes/docker-compose.hermes.yml' <<< "$COMPOSE_RET"; then
  bad "a compose call still passes the retired Hermes overlay (#565)"
elif [[ -n "$COMPOSE_RET" ]]; then
  ok "compose runs without the retired Hermes and OpenHands overlays"
else
  bad "no compose call was recorded"
fi
UP_RET="$(grep -F ' up ' <<< "$DOCKER_RET" || true)"
if grep -qF -- '--remove-orphans' <<< "$UP_RET"; then
  ok "compose up removes orphans, so the retired haven-openhands is removed"
else
  bad "compose up no longer removes orphans"
fi
have_line() { if grep -qxF -- "$2" <<< "$DOCKER_RET"; then ok "$1"; else bad "$1 (no '$2')"; fi; }
have_line "the retired sandboxes are looked up by name" "ps -q --filter name=oh-agent-server"
if grep -qE '^stop ' <<< "$DOCKER_RET"; then
  ok "running retired sandboxes are stopped"
else
  bad "running retired sandboxes are not stopped"
fi
if grep -qE '^(rm|container rm)( |$)' <<< "$DOCKER_RET"; then
  bad "a container was removed; retired sandboxes must only be stopped"
else
  ok "no container is removed, only stopped"
fi
# The stop itself, over stubs: what docker is given and what is said.
RS="$WORK/retire-stub"; mkdir -p "$RS"
cat > "$RS/docker" <<'EOF'
#!/usr/bin/env bash
case "$1" in
  ps) printf '%s' "$PS_OUT"; exit "$PS_RC" ;;
  stop) shift; printf 'stop %s:%s\n' "$#" "$*" >> "$CALLS"; exit "$STOP_RC" ;;
esac
exit 1
EOF
for said_by in ok warn event; do
  cat > "$RS/$said_by" <<'EOF'
#!/usr/bin/env bash
printf '%s %s\n' "${0##*/}" "$*" >> "$CALLS"
EOF
done
chmod +x "$RS"/*
retire() {  # PS-OUTPUT PS-EXIT STOP-EXIT -> calls and lines, joined with ";"
  : > "$WORK/retire.calls"
  PATH="$RS:$PATH" CALLS="$WORK/retire.calls" PS_OUT="$1" PS_RC="$2" STOP_RC="$3" bash -c "set -euo pipefail
$(sed -n '/^retire_legacy_openhands() {/,/^}/p' "$REPO/install.sh")
retire_legacy_openhands || true
echo deployed >> \"\$CALLS\""
  tr '\n' ';' < "$WORK/retire.calls"
}
check "every listed sandbox is one argument of one stop" \
  "stop 2:aaa bbb;ok Stopped the retired OpenHands sandbox container(s); they are kept, not removed.;event legacy_sandboxes_stopped;deployed;" \
  "$(retire $'aaa\nbbb\n' 0 0)"
check "no sandbox: nothing is stopped or said" "deployed;" "$(retire "" 0 0)"
check "a failed docker ps stops nothing" "deployed;" "$(retire $'aaa\n' 1 0)"
check "a failed stop warns and the deploy goes on" \
  "stop 1:aaa;warn Could not stop every retired OpenHands sandbox. Check: docker ps --filter name=oh-agent-server;event legacy_sandboxes_stop_failed;deployed;" \
  "$(retire $'aaa\n' 0 1)"
have_line "the retired haven-coder network is looked up" "network inspect haven-coder"
have_line "the empty haven-coder network is removed" "network rm haven-coder"
NETRM_RET="$(grep -E '^network rm ' <<< "$DOCKER_RET" || true)"
if grep -qvxF 'network rm haven-coder' <<< "$NETRM_RET"; then
  bad "a network other than haven-coder was removed"
else
  ok "no other network is removed"
fi
RM_LINE="$(grep -nxF 'network rm haven-coder' <<< "$DOCKER_RET" | head -1 | cut -d: -f1)"
UP_LINE="$(grep -nF ' up ' <<< "$DOCKER_RET" | grep -F -- '--remove-orphans' | tail -1 | cut -d: -f1)"
if [[ -n "$RM_LINE" && -n "$UP_LINE" ]] && (( RM_LINE > UP_LINE )); then
  ok "haven-coder is removed only after compose up has detached Hermes from it"
else
  bad "haven-coder removal is not ordered after compose up (rm=${RM_LINE:-none} up=${UP_LINE:-none})"
fi
FW_RET="$(grep -nF 'sandbox-firewall.sh" apply || FIREWALL_RC=$?' "$REPO/install.sh" | head -1 | cut -d: -f1)"
RETIRE_CALL="$(grep -n '^retire_legacy_openhands || true' "$REPO/install.sh" | cut -d: -f1)"
if [[ -n "$FW_RET" && -n "$RETIRE_CALL" ]] && (( RETIRE_CALL < FW_RET )); then
  ok "the retirement runs before the post-up firewall apply, which drops the removed bridge's rules"
else
  bad "the retirement does not run before the post-up firewall apply"
fi
if grep -qxF 'disable --now haven-prune.timer' "$SYSTEMCTL_ARGV"; then
  ok "the installed haven-prune.timer is stopped and disabled"
else
  bad "the installed haven-prune.timer was not disabled"
fi
if grep -Eq '^(enable|start) (--now )?haven-prune\.(timer|service)$' "$SYSTEMCTL_ARGV"; then
  bad "the retired conversation prune was enabled or started"
else
  ok "the retired conversation prune is never enabled or started"
fi
check "the retired prune unit files are left in place" "yes" \
  "$([[ -e "$RET_SYSD/haven-prune.timer" && -e "$RET_SYSD/haven-prune.service" ]] && echo yes || echo no)"
if grep -qF 'prune-conversations.sh' <(grep -v '^[[:space:]]*#' "$REPO/install.sh"); then
  bad "install.sh still runs the conversation prune"
else
  ok "install.sh no longer runs the conversation prune"
fi
if grep -q 'EVENT .*event=prune_retired' "$INSTALL_LOG"; then
  ok "prune_retired was logged"
else
  bad "prune_retired was not logged"
fi

# A host that never had the timer: nothing is disabled.
: > "$SYSTEMCTL_ARGV"
rc=0
run_install ok "$WORK/retire-none.log" "$SYSD" "$INSTALL_ARGV" "$ROOT_PATH" || rc=$?
check "a root run without the retired units exits 0" "0" "$rc"
if grep -qF 'haven-prune.timer' "$SYSTEMCTL_ARGV"; then
  bad "systemctl was asked about haven-prune.timer on a host without it"
else
  ok "nothing is disabled on a host without the retired timer"
fi

# ---------------------------------------------------------------------------
echo
echo "== an upgrade keeps leftover keys and the old folder as they are (#650) =="
# Synthetic values, in forms a rewrite would change: quotes and spaces.
LEFTOVERS=('OPENROUTER_API_KEY="sk-or-v1-SYNTHETIC-leftover"' "CANVAS_STATE_KEY='SYNTHETIC leftover='")
printf '%s\n' "${LEFTOVERS[@]}" >> "$STACK"
mkdir -p "$WORK/ohstate/.keys"
printf 'synthetic\n' > "$WORK/ohstate/.keys/provider"
chmod 700 "$WORK/ohstate"
state_snapshot() { (cd "$WORK/ohstate" && find . -type f -exec sha256sum {} + | sort); }
BEFORE_STATE="$(state_snapshot)"
for run in first second; do
  rc=0
  run_install ok "$WORK/leftover-$run.log" || rc=$?
  check "$run deploy with leftovers exits 0" "0" "$rc"
  for line in "${LEFTOVERS[@]}"; do
    check "$run deploy keeps the ${line%%=*} line byte for byte, once" "1 1" \
      "$(grep -cxF -- "$line" "$STACK") $(grep -c "^${line%%=*}=" "$STACK")"
  done
  check "$run deploy leaves the OpenHands state folder unchanged" "$BEFORE_STATE" "$(state_snapshot)"
done
if grep -qF 'SYNTHETIC' "$WORK"/leftover-*.log "$INSTALL_LOG"; then
  bad "the installer printed a leftover value"
else
  ok "the installer prints no leftover value"
fi

# ---------------------------------------------------------------------------
echo
echo "== retained OpenHands data and the revert overlay survive the retirement (ADR-0012) =="
for f in "$WORK/ohstate/openhands.db" "$WORK/ohstate/settings.json" \
         "$WORK/ws/conversations/c1/events.json"; do
  check "retained data is intact after two deploys: ${f#"$WORK"/}" "keep" "$(cat "$f" 2>/dev/null || echo missing)"
done
check "the retained conversations directory is still in place" "yes" \
  "$([[ -d "$WORK/ws/conversations" ]] && echo yes || echo no)"
# Static: no non-comment line of install.sh deletes or moves the retained
# trees, and the conversation prune script is never invoked from it.
INSTALL_CODE="$(grep -vE '^[[:space:]]*#' "$REPO/install.sh")"
DESTRUCTIVE_HITS="$(grep -E '(rm|rmdir|shred|mv|find)[^|;&]*(OPENHANDS_STATE_DIR|OPENHANDS_WORKSPACE|/conversations)' <<< "$INSTALL_CODE" \
  | grep -vE 'mkdir|chmod|chown' || true)"
if [[ -n "$DESTRUCTIVE_HITS" ]]; then
  bad "install.sh has a delete or move that touches the retained OpenHands data"
else
  ok "install.sh never deletes or moves OPENHANDS_STATE_DIR or the conversations tree"
fi
if grep -qE 'prune-conversations|haven-prune\.(service|timer)' <<< "$(grep -vE 'timer=haven-prune.timer|haven-prune.timer"' <<< "$INSTALL_CODE")"; then
  bad "install.sh still references the conversation prune beyond disabling the timer"
else
  ok "install.sh only references the conversation prune to disable its timer"
fi
check "the retired overlay file is gone from the tree (ADR-0012 step 3)" "no" \
  "$([[ -f "$REPO/openhands/docker-compose.openhands.yml" ]] && echo yes || echo no)"

# ---------------------------------------------------------------------------
echo
echo "== the deploy path installs and enables the persona boot units (ADR-0011) =="
PK_UNIT=haven-persona-keys.service
PS_UNIT=haven-persona-start.service
rm -f "$SYSD/$PK_UNIT" "$SYSD/$PS_UNIT"; : > "$INSTALL_ARGV"; : > "$SYSTEMCTL_ARGV"; : > "$SUDO_ARGV"
rm -rf "${WORK:?}/sysstate"; mkdir -p "$WORK/sysstate"; : > "$INSTALL_LOG"
rc=0
run_install ok "$WORK/pb-fresh.log" "$SYSD" "$INSTALL_ARGV" "$ROOT_PATH" || rc=$?
check "root run with the persona boot units exits 0" "0" "$rc"
for u in "$PK_UNIT" "$PS_UNIT"; do
  if cmp -s "$REPO/deploy/$u" "$SYSD/$u"; then ok "$u installed byte-identical"; else bad "$u not installed"; fi
  check "$u has mode 0644" "644" "$(stat -c '%a' "$SYSD/$u" 2>/dev/null)"
  if grep -qxF "enable $u" "$SYSTEMCTL_ARGV"; then ok "$u enabled"; else bad "$u not enabled"; fi
  if [[ -e "$WORK/sysstate/$u.enabled" ]]; then ok "$u reports enabled"; else bad "$u does not report enabled"; fi
  if grep -Eq "^(start|restart) $u|^enable --now $u" "$SYSTEMCTL_ARGV"; then
    bad "$u was started (it must only be enabled)"
  else
    ok "$u was not started"
  fi
done
if grep -q 'EVENT .*event=persona_boot_units_installed' "$INSTALL_LOG"; then ok "persona_boot_units_installed logged"; else bad "persona_boot_units_installed not logged"; fi
if grep -Eq '(^|[[:space:]])sudo([[:space:]]|$)' "$INSTALL_ARGV" "$SYSTEMCTL_ARGV"; then bad "sudo used"; else ok "no sudo used"; fi

# Non-root: nothing installed, one warning, exit 0.
rm -f "$SYSD/$PK_UNIT" "$SYSD/$PS_UNIT"; : > "$SYSTEMCTL_ARGV"; : > "$INSTALL_LOG"
rc=0
run_install ok "$WORK/pb-nonroot.log" "$SYSD" "$INSTALL_ARGV" || rc=$?
check "non-root run exits 0" "0" "$rc"
if [[ ! -e "$SYSD/$PK_UNIT" && ! -e "$SYSD/$PS_UNIT" ]]; then ok "non-root run installs no persona unit"; else bad "non-root run installed a persona unit"; fi
if grep -q 'EVENT .*event=persona_boot_units_failed .*reason=not_root' "$INSTALL_LOG"; then ok "reason=not_root logged"; else bad "reason=not_root not logged"; fi

# Persona encryption in use but python3-cryptography missing: fail before
# changing anything. Fixtures relocate the marker only with the test flag.
BIN_NOCRYPTO="$WORK/bin-nocrypto"
mkdir -p "$BIN_NOCRYPTO"
cat > "$BIN_NOCRYPTO/python3" <<'EOF'
#!/usr/bin/env bash
case "$*" in *"import cryptography"*) exit 1 ;; esac
exec /usr/bin/python3 "$@"
EOF
chmod +x "$BIN_NOCRYPTO/python3"
: > "$WORK/enc-marker"
: > "$SYSTEMCTL_ARGV"
rc=0
HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_PERSONA_ENCRYPTION="$WORK/enc-marker" HAVEN_PERSONA_KEYS="$WORK/enc-keys" \
  run_install ok "$WORK/pb-nocrypto.log" "$SYSD" "$INSTALL_ARGV" "$BIN_NOCRYPTO:$ROOT_PATH" || rc=$?
check "marker present and python3-cryptography missing: install fails closed" "1" "$rc"
if grep -q 'python3-cryptography is missing' "$WORK/pb-nocrypto.log"; then ok "the missing package is named"; else bad "missing package not named"; fi
if [[ ! -s "$SYSTEMCTL_ARGV" ]]; then ok "nothing was changed before the refusal"; else bad "systemctl ran before the refusal"; fi
# Without the marker and key store the package is not required (Jarvis today).
rc=0
HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_PERSONA_ENCRYPTION="$WORK/no-marker" HAVEN_PERSONA_KEYS="$WORK/no-keys" \
  run_install ok "$WORK/pb-nomarker.log" "$SYSD" "$INSTALL_ARGV" "$BIN_NOCRYPTO:$ROOT_PATH" || rc=$?
check "no marker: python3-cryptography is not required" "0" "$rc"
# The overrides are ignored without the test flag: this host's real paths decide.
if [[ -e /etc/haven/persona-encryption || -e /etc/haven/persona-keys ]]; then
  echo "SKIPPED: this host uses persona encryption."
else
  rc=0
  HAVEN_PERSONA_ENCRYPTION="$WORK/enc-marker" \
    run_install ok "$WORK/pb-noflag.log" "$SYSD" "$INSTALL_ARGV" "$BIN_NOCRYPTO:$ROOT_PATH" || rc=$?
  check "marker override without the test flag is ignored" "0" "$rc"
fi

# ---------------------------------------------------------------------------
echo
echo "== the deploy path installs the persona encryption packages (ADR-0011, #489) =="
APT_ARGV="$WORK/apt.argv"; APT_FLAG_FILE="$WORK/apt.flag"
BIN_PY="$WORK/bin-py"; BIN_PYOK="$WORK/bin-pyok"; BIN_OTP="$WORK/bin-otp"
mkdir -p "$BIN_PY" "$BIN_PYOK" "$BIN_OTP"
# import works only after the apt-get stub ran
cat > "$BIN_PY/python3" <<'EOF'
#!/usr/bin/env bash
case "$*" in *"import cryptography"*) [[ -e "$APT_FLAG" ]] && exit 0; exit 1 ;; esac
exec /usr/bin/python3 "$@"
EOF
cat > "$BIN_PYOK/python3" <<'EOF'
#!/usr/bin/env bash
case "$*" in *"import cryptography"*) exit 0 ;; esac
exec /usr/bin/python3 "$@"
EOF
printf '#!/usr/bin/env bash\nexit 0\n' > "$BIN_OTP/rpi-otp-private-key"
chmod +x "$BIN_PY/python3" "$BIN_PYOK/python3" "$BIN_OTP/rpi-otp-private-key"
printf 'Raspberry Pi 5 Model B Rev 1.0\0' > "$WORK/model-pi5"
printf 'Raspberry Pi 4 Model B Rev 1.5\0' > "$WORK/model-pi4"
EMARK="$WORK/no-marker"
# enc_install <tag> <path>: one install run with the persona fixtures exported.
# Sets ENC_RC and ENC_LOG. APT_RC, ENC_MODEL and EMARK are read from the caller.
enc_install() {
  ENC_LOG="$WORK/enc-$1.log"
  rm -f "$APT_FLAG_FILE" "$ENC_LOG"; : > "$APT_ARGV"; : > "$INSTALL_LOG"
  export APT_ARGV_LOG="$APT_ARGV" APT_FLAG="$APT_FLAG_FILE" APT_RC="${APT_RC:-0}" \
         HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_PERSONA_ENCRYPTION="$EMARK" \
         HAVEN_PERSONA_KEYS="$WORK/no-keys" HAVEN_PI_MODEL_FILE="${ENC_MODEL:-$WORK/model-pi4}"
  ENC_RC=0
  run_install ok "$ENC_LOG" "$SYSD" "$INSTALL_ARGV" "$2" || ENC_RC=$?
  unset APT_ARGV_LOG APT_FLAG APT_RC HAVEN_PERSONA_ENCRYPTION_TEST HAVEN_PERSONA_ENCRYPTION \
        HAVEN_PERSONA_KEYS HAVEN_PI_MODEL_FILE
}
APT_PKG='install -y --no-install-recommends python3-cryptography'

# Fresh host, no marker: the package is installed (exactly this command).
APT_RC=0 enc_install fresh "$BIN_PY:$ROOT_PATH"
check "fresh host: install exits 0" "0" "$ENC_RC"
check "fresh host: apt-get ran once with the pinned arguments" "$APT_PKG" "$(cat "$APT_ARGV")"
if grep -q 'EVENT .*event=persona_package_installed .*python3-cryptography' "$INSTALL_LOG"; then ok "install logged"; else bad "install not logged"; fi
if grep -q 'tune2fs\|otp' "$APT_ARGV"; then bad "apt-get was asked for more than the package"; else ok "no other package requested"; fi

# Already installed: apt-get is not called; a second run changes nothing.
APT_RC=0 enc_install present "$BIN_PYOK:$ROOT_PATH"
check "already installed: exits 0" "0" "$ENC_RC"
check "already installed: apt-get not called" "0" "$(wc -l < "$APT_ARGV" | tr -d ' ')"

# Non-encryption host where the install fails: warn and continue.
APT_RC=100 enc_install aptfail "$BIN_PY:$ROOT_PATH"
check "no marker, apt-get fails: install still exits 0" "0" "$ENC_RC"
if grep -q 'Could not install python3-cryptography' "$ENC_LOG"; then ok "a warning names the package"; else bad "no warning"; fi
if grep -q 'EVENT .*event=persona_package_failed' "$INSTALL_LOG"; then ok "failure logged"; else bad "failure not logged"; fi

# Not root: nothing is installed and no sudo is used, install exits 0.
APT_RC=0 enc_install nonroot "$BIN_PY:$BIN:$PATH"
check "non-root: install exits 0" "0" "$ENC_RC"
# It failed once in CI without a reason (#631): say why if it does again.
[ "$ENC_RC" = 0 ] || tail -n 25 "$ENC_LOG"
check "non-root: apt-get not called" "0" "$(wc -l < "$APT_ARGV" | tr -d ' ')"

# Encryption in use (marker): a failed install stops, a good one continues.
: > "$WORK/enc-marker"
EMARK="$WORK/enc-marker"
APT_RC=100 enc_install inuse-fail "$BIN_PY:$ROOT_PATH"
check "marker present, apt-get fails: install stops" "1" "$ENC_RC"
if grep -q 'python3-cryptography is missing' "$ENC_LOG"; then ok "the stop names the package"; else bad "stop does not name the package"; fi
APT_RC=0 enc_install inuse-ok "$BIN_PY:$ROOT_PATH"
check "marker present, apt-get installs it: install continues" "0" "$ENC_RC"
if grep -q 'Persona encryption (optional' "$ENC_LOG"; then bad "owner-step report printed with the marker present"; else ok "no owner-step report once the marker exists"; fi
EMARK="$WORK/no-marker"

# Pi 5: rpi-eeprom is installed when the OTP reader is missing; other hardware
# and a present reader are skipped; a failure only warns.
ENC_MODEL="$WORK/model-pi5" APT_RC=0 enc_install pi5 "$BIN_PYOK:$ROOT_PATH"
check "Pi 5 without rpi-otp-private-key: rpi-eeprom requested" "install -y --no-install-recommends rpi-eeprom" "$(cat "$APT_ARGV")"
ENC_MODEL="$WORK/model-pi5" APT_RC=100 enc_install pi5-fail "$BIN_PYOK:$ROOT_PATH"
check "Pi 5, apt-get fails: install exits 0" "0" "$ENC_RC"
if grep -q 'Could not install rpi-otp-private-key' "$ENC_LOG"; then ok "Pi 5 failure warns"; else bad "no Pi 5 warning"; fi
ENC_MODEL="$WORK/model-pi5" APT_RC=0 enc_install pi5-have "$BIN_OTP:$BIN_PYOK:$ROOT_PATH"
check "Pi 5 with the reader present: nothing requested" "0" "$(wc -l < "$APT_ARGV" | tr -d ' ')"
ENC_MODEL="$WORK/model-pi4" APT_RC=0 enc_install pi4 "$BIN_PYOK:$ROOT_PATH"
check "other hardware: nothing requested" "0" "$(wc -l < "$APT_ARGV" | tr -d ' ')"

# The owner-step report: printed without the marker, lists the steps that no
# script performs, in order, and the install never runs them.
APT_RC=0 enc_install report "$BIN_PYOK:$ROOT_PATH"
for needle in 'Persona encryption (optional' 'tune2fs -O encrypt' 'Program the Pi 5 OTP key' 'Create the marker /etc/haven/persona-encryption' 'Scratch Pi 5 test'; do
  if grep -qF "$needle" "$ENC_LOG"; then ok "report lists: $needle"; else bad "report is missing: $needle"; fi
done
if [[ "$(grep -nF 'tune2fs -O encrypt' "$ENC_LOG" | head -1 | cut -d: -f1)" -lt "$(grep -nF 'Program the Pi 5 OTP key' "$ENC_LOG" | head -1 | cut -d: -f1)" ]]; then ok "report keeps ADR-0011 order"; else bad "report order"; fi
if grep -Eq '(^|[[:space:]])(tune2fs|rpi-otp-private-key)([[:space:]]|$)' "$INSTALL_ARGV" "$APT_ARGV"; then bad "install ran an owner step"; else ok "install ran no owner step"; fi
# Idempotent: the same install again gives the same result.
APT_RC=0 enc_install report2 "$BIN_PYOK:$ROOT_PATH"
check "second run exits 0" "0" "$ENC_RC"

# ---------------------------------------------------------------------------
echo
printf '%d passed, %d failed\n' "$PASS" "$FAIL"
(( FAIL == 0 ))
