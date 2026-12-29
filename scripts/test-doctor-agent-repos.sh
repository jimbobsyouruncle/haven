#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-doctor-agent-repos.sh
# PURPOSE (plain English):
#   Proves doctor.sh's checks for leftovers of the retired legacy OpenHands
#   runtime (ADR-0012) by RUNNING doctor.sh. Fully OFFLINE: no Docker, no
#   network, no root. Host commands are stubbed on PATH. (The shared Hermes and
#   agent reference-tree checks this file also covered went with #565.)
#
#   Proven here:
#     (1) the baseline: nothing of the retired runtime is left, no warning;
#     (7) a still-running haven-openhands warns once;
#     (8) still-running oh-agent-server sandboxes warn once, with the count;
#    (10) an .env with the retired runtime settings changes nothing.
#
# USAGE:
#   bash scripts/test-doctor-agent-repos.sh [path-to-doctor.sh]
# ---------------------------------------------------------------------------
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"

DOCTOR="${1:-$REPO_ROOT/doctor.sh}"
if [[ ! -f "$DOCTOR" ]]; then
  echo "FAIL: doctor.sh not found: $DOCTOR" >&2
  exit 2
fi

for t in mktemp stat date git bash timeout sort wc; do
  command -v "$t" >/dev/null 2>&1 || { echo "FAIL: ${t} is required" >&2; exit 2; }
done
REAL_JQ="$(command -v jq || true)"

WORK="$(mktemp -d)"
trap 'chmod -R u+rwX "$WORK" 2>/dev/null; rm -rf -- "$WORK"' EXIT

PASS=0
FAILURES=0
pass() { PASS=$((PASS + 1)); echo "PASS: $1"; }
fail() { echo "FAIL: $1" >&2; FAILURES=$((FAILURES + 1)); }

BIN="$WORK/bin"
APPD="$WORK/app"
CRED="$WORK/cred"
mkdir -p "$BIN" "$APPD/scripts/lib" "$CRED" "$WORK/home" "$WORK/ws" "$WORK/ohstate"

# --- PATH stubs -------------------------------------------------------------
# One dispatcher, linked under every name doctor.sh probes. Each branch pins a
# fixed answer so an unrelated check can never flip between runs and move the
# exit code or the summary counts the comparisons rely on.
cat > "$BIN/stub" <<'STUB'
#!/usr/bin/env bash
trap '' PIPE
me="$(basename "$0")"
case "$me" in
  docker)
    for a in "$@"; do [[ "$a" == "info" ]] && exit 0; done
    for a in "$@"; do [[ "$a" == "network" ]] && exit 1; done
    tmpl=""; prev=""
    for a in "$@"; do [[ "$prev" == "-f" ]] && tmpl="$a"; prev="$a"; done
    case "$*" in
      *"com.docker.compose.project=haven-persona-"*) printf '%b' "${PERSONA_RUNNING:-}"; exit 0 ;;
      # The retired legacy runtime: absent unless a case says otherwise.
      *"{{.State.Status}} haven-openhands") exit 1 ;;
      *"name=^haven-openhands\$"*) printf '%s' "${LEGACY_OH:-}"; exit 0 ;;
      *"ps --filter name=oh-agent-server"*) printf '%b' "${LEGACY_SB:-}"; exit 0 ;;
    esac
    case "$tmpl" in
      *".Mounts"*)       echo 'false'; exit 0 ;;
      *".Config.User"*)  echo '10001'; exit 0 ;;
      *".State.Status"*) echo running; exit 0 ;;
      *".State.Health"*) echo none; exit 0 ;;
      *"RestartCount"*)  echo 0; exit 0 ;;
      *"PortBindings"*)  printf '%s:3001 192.0.2.10:3001 ' "$BRIDGE_IP"; exit 0 ;;
      *"println ."*)
        printf '%s\n' 'SANDBOX_HOST_PORT=3001' \
          'SANDBOX_CONTAINER_URL_PATTERN=http://example.test:{port}' \
          'OH_PERMITTED_CORS_ORIGINS_0=http://localhost:3001'
        exit 0 ;;
    esac
    exit 1 ;;
  curl)
    url="${*: -1}"
    case "$url" in
      *":11434/api/tags") printf '%s' '{"models":[{"name":"llama3.2:3b"}]}'; exit 0 ;;
      *":3000/health") exit 0 ;;
      *":3001/"*) exit 0 ;;
      *"/health") exit 0 ;;
    esac
    exit 7 ;;
  jq)
    prog=""
    for a in "$@"; do
      case "$a" in -*) continue ;; *) prog="$a"; break ;; esac
    done
    case "$prog" in
      *'has("items")'*|*'@tsv'*|*'next_page_id'*) exit 0 ;;
      *) exec "$REAL_JQ" "$@" ;;
    esac ;;
  getfacl) printf 'user:10001:rwx\ndefault:user:10001:rwx\n'; exit 0 ;;
  iptables) printf '%s\n' '-P INPUT ACCEPT' '-A DOCKER-USER -j RETURN'; exit 0 ;;
  df) printf 'Use%%\n 41%%\n' ;;
  findmnt) echo '/dev/nvme0n1p2' ;;
  nvme|lsblk|vcgencmd|getent) exit 1 ;;
  dmesg|ip) exit 0 ;;
  hostname) for a in "$@"; do [[ "$a" == "-I" ]] && { echo '192.0.2.10 '; exit 0; }; done; echo host ;;
  uname) for a in "$@"; do [[ "$a" == "-m" ]] && { echo aarch64; exit 0; }; done; echo Linux ;;
  nproc) echo 4 ;;
  tailscale)
    for a in "$@"; do
      case "$a" in
        status) echo '{"BackendState":"Running","Peer":{}}'; exit 0 ;;
        ip) echo '192.0.2.10'; exit 0 ;;
      esac
    done
    exit 0 ;;
  systemctl|journalctl|sqlite3|rsync|restic|mountpoint) exit 1 ;;
  *) exit 0 ;;
esac
STUB
chmod +x "$BIN/stub"
# The host-side bind doctor.sh expects when it reads the port bindings. Taken
# from doctor.sh itself so the stub can never drift from the real check.
BRIDGE_IP="$(sed -n "s/.*\"\$BINDINGS\" == \*\"\([^:\"]*\):\\\${OH_PORT}\".*/\1/p" "$DOCTOR" | head -1)"
BRIDGE_IP="${BRIDGE_IP:-192.0.2.10}"
for n in docker curl jq getfacl iptables df findmnt nvme lsblk dmesg vcgencmd \
         hostname getent uname nproc tailscale systemctl journalctl sqlite3 \
         rsync restic mountpoint ip; do
  ln -sf "$BIN/stub" "$BIN/$n"
done

# --- scratch app ------------------------------------------------------------
cp "$REPO_ROOT/scripts/lib/haven-env.sh" "$APPD/scripts/lib/"
cp "$DOCTOR" "$APPD/doctor.sh"
chmod +x "$APPD/doctor.sh"

# Credentials: doctor.sh only reaches the failure count when it sees the pair.
printf 'ACCOUNT_ID=fixture\n' > "$CRED/r2.env"
printf 'fixture\n' > "$CRED/repo-password"
chmod 600 "$CRED/r2.env" "$CRED/repo-password"

# The baseline is a host without leftover keys or folders (#650).
rmdir "$WORK/ohstate"
( cd "$WORK/ws" && git init -q && touch .keep ) >/dev/null 2>&1

# Minimal env so the Configuration checks pass rather than fail. Placeholders
# only; none is a real credential and none is printed.
cat > "$APPD/.env" <<EOF
WEBUI_SECRET_KEY=fixture
RUNPOD_API_KEY=fixture
RUNPOD_POD_ID=fixture
PEER_HOSTNAME=fixture
OPENHANDS_WORKSPACE=$WORK/ws
OPENHANDS_STATE_DIR=$WORK/ohstate
EOF
chmod 600 "$APPD/.env"

summary_count() { # <outfile> <passed|warning|failure>
  sed -n "s/.*[^0-9]\\([0-9][0-9]*\\) $2(s).*/\\1/p" "$1" | tail -1
}

# run_doctor <tag>. Sets OUT, WARNED, FAILED.
run_doctor() {
  OUT="$WORK/out.$1"
  (
    cd "$APPD" || exit 1
    PATH="$BIN:$PATH" HOME="$WORK/home" SHELL=/bin/bash USER=fixture \
    REAL_JQ="$REAL_JQ" BRIDGE_IP="$BRIDGE_IP" \
    HAVEN_APP_DIR="$APPD" HAVEN_ENV_FILE="$APPD/.env" \
    HAVEN_DATA_DIR="$APPD" HAVEN_LOG_DIR="$APPD" HAVEN_WORK_DIR="$APPD" \
    HAVEN_HERMES_DATA_DIR="$APPD/hermes_data" HAVEN_PERSONA_DECLARATIONS="$WORK/absent" \
    HAVEN_BACKUP_CRED_DIR="$CRED" BACKUP_LOG="$WORK/backup.log" \
    timeout 120 bash "$APPD/doctor.sh" --no-cloud
  ) > "$OUT" 2>&1
  WARNED="$(summary_count "$OUT" warning)"; WARNED="${WARNED:-0}"
  FAILED="$(summary_count "$OUT" failure)"; FAILED="${FAILED:-0}"
}
expect() { # <label> <extra warnings> <fixed string>
  if [[ "$WARNED" == "$((BASE_WARNED + $2))" && "$FAILED" == "$BASE_FAILED" ]]; then
    pass "$1: $2 extra warning(s), no new failure"
  else
    fail "$1: warnings ${WARNED}/${BASE_WARNED}, failures ${FAILED}/${BASE_FAILED}"
  fi
  if grep -qF -- "$3" "$OUT"; then
    pass "$1: reports '$3'"
  else
    fail "$1: missing '$3'"
  fi
}

echo "== Running doctor.sh retired-runtime tests =="
run_doctor fresh
BASE_WARNED=$WARNED; BASE_FAILED=$FAILED
if ! grep -qiF 'retired' "$WORK/out.fresh"; then
  pass "(1) baseline: no retirement warning"
else
  fail "(1) baseline: unexpected retirement warning"
fi

# (7) the retired app container is still running.
LEGACY_OH='haven-openhands' run_doctor legacy-app
expect "(7) legacy app" 1 "Retired legacy OpenHands container haven-openhands is still running"

# (8) two retired sandboxes are still running.
LEGACY_SB='oh-agent-server-a\noh-agent-server-b\n' run_doctor legacy-sandboxes
expect "(8) legacy sandboxes" 1 "2 retired OpenHands sandbox container(s) still running"

# (10) Upgrade fixture (#420): an .env written by an older install still
# carries the retired 1.10 runtime settings. Doctor must ignore them: the same
# counts as the baseline, and no OpenHands app-server, sandbox or startup-grace
# line. The leftover-container warnings of (7) and (8) are the only legacy
# lines doctor may print, and only for a container that is still running.
cp "$APPD/.env" "$WORK/env.before-old-vars"
cat >> "$APPD/.env" <<'EOF2'
OPENHANDS_PORT=3001
OPENHANDS_IMAGE=docker.openhands.dev/openhands/openhands:1.10
OPENHANDS_AGENT_IMAGE_REPOSITORY=ghcr.io/jimbobsyouruncle/openhands-agent-server-hybrid
OPENHANDS_AGENT_IMAGE_TAG=1.37.1-python-hybrid.3
OPENHANDS_SANDBOX_HOST=jarvis.lan
OPENHANDS_SANDBOX_UID=10001
OPENHANDS_STARTUP_GRACE_SECONDS=120
OPENHANDS_LOG_ALL_EVENTS=false
OPENHANDS_MEM_LIMIT=3g
OPENHANDS_CPUS=2.5
EOF2
cp "$APPD/.env" "$WORK/env.with-old-vars"
run_doctor old-env
if [[ "$WARNED" == "$BASE_WARNED" && "$FAILED" == "$BASE_FAILED" ]]; then
  pass "(10) an .env with the retired variables gives the baseline counts"
else
  fail "(10) retired variables changed the counts: warnings ${WARNED}/${BASE_WARNED}, failures ${FAILED}/${BASE_FAILED}"
fi
# The retained-data variables OPENHANDS_WORKSPACE and OPENHANDS_STATE_DIR are
# still reported; everything else about the retired runtime is gone.
LEFT="$(grep -iE 'OpenHands|sandbox image|startup grace|SANDBOX_HOST' "$OUT" | grep -vE 'OPENHANDS_(WORKSPACE|STATE_DIR)')"
if [[ -n "$LEFT" ]]; then
  fail "(10) doctor printed a retired-runtime line for an old .env"
  printf '%s\n' "$LEFT" >&2
else
  pass "(10) doctor prints no OpenHands app-server, sandbox or startup-grace line"
fi
if cmp -s "$APPD/.env" "$WORK/env.with-old-vars"; then
  pass "(10) doctor leaves the old .env untouched"
else
  fail "(10) doctor rewrote the .env"
fi

# (11) Keys nothing uses (#650): silent without them (the baseline), one warning
# each with them, no value printed, nothing changed.
cp "$WORK/env.before-old-vars" "$APPD/.env"
if ! grep -qF 'Leftover' "$WORK/out.fresh" && ! grep -qF 'does not exist: '"$WORK/ohstate" "$WORK/out.fresh"; then
  pass "(11) no leftover: doctor says nothing, also about the absent folder"
else
  fail "(11) doctor reported a leftover on a clean host"
fi
# An empty line holds no key.
printf 'OPENROUTER_API_KEY=\nCANVAS_STATE_KEY=""\n' >> "$APPD/.env"
run_doctor empty-lines
if [[ "$WARNED" == "$BASE_WARNED" ]] && ! grep -qF 'Leftover' "$OUT"; then
  pass "(11) empty lines are not reported"
else
  fail "(11) empty lines were reported as leftover keys"
fi
cp "$WORK/env.before-old-vars" "$APPD/.env"
printf 'OPENROUTER_API_KEY=SENTINEL-openrouter\nCANVAS_STATE_KEY=SENTINEL-canvas\n' >> "$APPD/.env"
cp "$APPD/.env" "$WORK/env.leftovers"
mkdir -m 700 "$WORK/ohstate"
printf 'SENTINEL-state\n' > "$WORK/ohstate/settings.json"
run_doctor leftovers
expect "(11) stack OpenRouter key" 3 "Leftover key nothing uses: OPENROUTER_API_KEY"
expect "(11) Canvas state key" 3 "sed -i '/^CANVAS_STATE_KEY=/d' '$APPD/.env'"
expect "(11) OpenHands folder" 3 "sudo rm -rf -- '$WORK/ohstate'"
if ! grep -qF 'SENTINEL' "$OUT" && ! grep -qF 'Backups still need' "$OUT"; then
  pass "(11) no value is printed"
else
  fail "(11) doctor printed a value or a Canvas data step without Canvas data"
fi
if cmp -s "$APPD/.env" "$WORK/env.leftovers" && [[ "$(cat "$WORK/ohstate/settings.json")" == SENTINEL-state ]]; then
  pass "(11) doctor changes nothing"
else
  fail "(11) doctor changed a leftover"
fi
mkdir "$APPD/canvas_data"
run_doctor canvas-data
if grep -qF "Backups still need this key: first keep what you need from $APPD/canvas_data" "$OUT"; then
  pass "(11) with canvas_data present, the key is removed only after the folder"
else
  fail "(11) the Canvas key step ignores canvas_data"
fi
rm -rf -- "${APPD:?}/canvas_data"

echo "---"
if (( FAILURES != 0 )); then
  echo "FAILURES: ${FAILURES}" >&2
  exit 1
fi
echo "All agent repo reference-tree doctor assertions passed (${PASS})."
exit 0
