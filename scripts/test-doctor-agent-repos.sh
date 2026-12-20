#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-doctor-agent-repos.sh
# PURPOSE (plain English):
#   Proves doctor.sh's agent repo reference-tree check (#383) by RUNNING
#   doctor.sh, which runs the REAL scripts/sync-agent-repos.sh --check against
#   synthetic INVENTORY.md files and local git repos. Fully OFFLINE: no Docker,
#   no network, no root. Host commands are stubbed on PATH.
#
#   Proven here:
#     (1) a fresh, matching inventory passes with no warning (exit 0 path);
#         this run is the baseline for the counts below;
#     (2) error, stale and no-HEAD rows give exactly one extra WARNING (never a
#         failure) that names each repo under its status;
#     (3) a missing directory and an old inventory are named too, and the
#         warning carries no host path;
#     (4) a row whose name holds anything but a plain repo name is not relayed.
#
#   And the Hermes / legacy OpenHands checks of the retirement (ADR-0012):
#     (5) the baseline: /agent-repos read-only passes, no retirement warning;
#     (6) a Hermes container still mounting /workspace or /agent-repo warns once;
#     (7) a still-running haven-openhands warns once;
#     (8) still-running oh-agent-server sandboxes warn once, with the count;
#     (9) a read-write /agent-repos is a failure.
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
      *"top hermes-agent"*)  echo '7 hermes gateway run'; exit 0 ;;
      *"exec hermes-agent"*) exit 1 ;;
      # hermes-agent exists, so the Hermes mount checks run.
      "inspect hermes-agent") echo '[]'; exit 0 ;;
      # The retired legacy runtime: absent unless a case says otherwise.
      *"{{.State.Status}} haven-openhands") exit 1 ;;
      *"name=^haven-openhands\$"*) printf '%s' "${LEGACY_OH:-}"; exit 0 ;;
      *"ps --filter name=oh-agent-server"*) printf '%b' "${LEGACY_SB:-}"; exit 0 ;;
    esac
    case "$tmpl" in
      *'"/agent-repos"'*) echo "${AGENT_REPOS_RW:-false}"; exit 0 ;;
      *'"/workspace"'*)   printf '%s' "${LEGACY_HERMES_MOUNTS:-}"; exit 0 ;;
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

chmod 700 "$WORK/ohstate"
( cd "$WORK/ws" && git init -q && touch .keep ) >/dev/null 2>&1

# Minimal env so the Configuration checks pass rather than fail. Placeholders
# only; none is a real credential and none is printed.
cat > "$APPD/.env" <<EOF
WEBUI_SECRET_KEY=fixture
RUNPOD_API_KEY=fixture
RUNPOD_POD_ID=fixture
PEER_HOSTNAME=fixture
OPENROUTER_API_KEY=fixture
OPENHANDS_WORKSPACE=$WORK/ws
OPENHANDS_STATE_DIR=$WORK/ohstate
EOF
chmod 600 "$APPD/.env"

# The real --check, with the two libraries it sources.
cp "$REPO_ROOT/scripts/sync-agent-repos.sh" "$APPD/scripts/"
cp "$REPO_ROOT/scripts/lib/git-reason.sh" "$APPD/scripts/lib/"
chmod +x "$APPD/scripts/sync-agent-repos.sh"

REPOS="$WORK/repos"
mkdir -p "$REPOS"
GITID=(-c user.name=fixture -c user.email=fixture@example.invalid -c commit.gpgsign=false)
for r in haven runpod-hybrid-worker shared-actions hybrid-ai fresh-clone; do
  git init -q "$REPOS/$r"
  git -C "$REPOS/$r" "${GITID[@]}" commit -q --allow-empty -m init
done
head_of() { git -C "$REPOS/$1" rev-parse --short HEAD; }
NOW="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
OLD="$(date -u -d '100 hours ago' +%Y-%m-%dT%H:%M:%SZ)"

inventory() { # <generated ts> <row>... ; row = "name|head|status"
  local ts="$1" row name head status
  shift
  {
    printf '# Agent repo reference tree inventory\n\n'
    printf -- '- Generated (UTC): %s\n' "$ts"
    printf -- '- Directory: %s\n' "$REPOS"
    printf -- '- Totals: fixture\n\n'
    printf '| Repository | Default branch | HEAD | Status | Last sync (UTC) |\n'
    printf '| --- | --- | --- | --- | --- |\n'
    for row in "$@"; do
      IFS='|' read -r name head status <<< "$row"
      printf '| %s | main | %s | %s | %s |\n' "$name" "$head" "$status" "$ts"
    done
  } > "$REPOS/INVENTORY.md"
}

summary_count() { # <outfile> <passed|warning|failure>
  sed -n "s/.*[^0-9]\\([0-9][0-9]*\\) $2(s).*/\\1/p" "$1" | tail -1
}

# run_doctor <tag> <reference tree dir>. Sets OUT, WARNED, FAILED.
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
    AGENT_REPOS_DIR="$2" \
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
    grep -F 'reference tree' "$OUT" >&2 || true
  fi
}

echo "== Running doctor.sh agent repo reference-tree tests =="
# (1) fresh and matching: the exit-0 path still passes. It is also the
# baseline: every later case must add exactly one warning and no failure.
inventory "$NOW" "haven|$(head_of haven)|updated" "shared-actions|$(head_of shared-actions)|up-to-date"
run_doctor fresh "$REPOS"
BASE_WARNED=$WARNED; BASE_FAILED=$FAILED
if grep -qF 'Agent repo reference tree inventory is fresh and matches' "$OUT" \
   && ! grep -qF 'reference tree check reported' "$OUT"; then
  pass "(1) fresh: the check passes with no reference-tree warning"
else
  fail "(1) fresh: expected the pass line and no warning"
  grep -F 'reference tree' "$OUT" >&2 || true
fi

# (2) the Jarvis shape: two errors, one stale row, one row with no HEAD.
inventory "$NOW" "haven|$(head_of haven)|updated" \
  "runpod-hybrid-worker|$(head_of runpod-hybrid-worker)|error" \
  "shared-actions|$(head_of shared-actions)|error" \
  "hybrid-ai|$(head_of hybrid-ai)|stale" \
  "fresh-clone|-|cloned"
run_doctor named "$REPOS"
expect "(2) named" 1 "reported a problem (exit 1) (error: runpod-hybrid-worker, shared-actions; stale: hybrid-ai; no recorded HEAD: fresh-clone)"

# (3) a missing directory (exit 2) and an inventory older than the limit.
inventory "$OLD" "haven|$(head_of haven)|updated" "gone-repo|abc1234|updated" \
  "shared-actions|$(head_of shared-actions)|skipped:private"
run_doctor missing "$REPOS"
expect "(3) missing" 1 "reported a problem (exit 2) (missing: gone-repo; skipped:private: shared-actions; inventory age: 100h)"
if grep -qF "$WORK" < <(grep 'reference tree check reported' "$OUT"); then
  fail "(3) the warning carries a host path"
else
  pass "(3) the warning carries no host path"
fi

# (4) a row name that is not a plain repo name is never relayed.
inventory "$NOW" "haven|$(head_of haven)|updated" "x;\$(id)|-|error"
run_doctor odd "$REPOS"
if grep -qF -e 'x;' -e "\$(id)" < <(grep 'reference tree check reported' "$OUT"); then
  fail "(4) an odd row name was relayed"
elif grep -qF 'reference tree check reported a problem (exit 2)' "$OUT"; then
  pass "(4) an odd row name is dropped and the warning remains"
else
  fail "(4) expected the exit-2 warning"
  grep -F 'reference tree' "$OUT" >&2 || true
fi

# (5) the baseline run (1): Hermes reads only the read-only reference tree and
# nothing of the retired runtime is left.
if grep -qF 'Hermes /agent-repos is mounted read-only' "$WORK/out.fresh" \
   && ! grep -qiF 'retired' "$WORK/out.fresh"; then
  pass "(5) baseline: /agent-repos read-only passes and no retirement warning"
else
  fail "(5) baseline: expected the /agent-repos pass and no retirement warning"
fi
inventory "$NOW" "haven|$(head_of haven)|updated" "shared-actions|$(head_of shared-actions)|up-to-date"

# (6) a Hermes container created before the change still has the clone mounts.
LEGACY_HERMES_MOUNTS='/workspace /agent-repo ' run_doctor legacy-mounts "$REPOS"
expect "(6) legacy Hermes mounts" 1 "Hermes still mounts the retired OpenHands clone at /workspace /agent-repo"

# (7) the retired app container is still running.
LEGACY_OH='haven-openhands' run_doctor legacy-app "$REPOS"
expect "(7) legacy app" 1 "Retired legacy OpenHands container haven-openhands is still running"

# (8) two retired sandboxes are still running.
LEGACY_SB='oh-agent-server-a\noh-agent-server-b\n' run_doctor legacy-sandboxes "$REPOS"
expect "(8) legacy sandboxes" 1 "2 retired OpenHands sandbox container(s) still running"

# (9) a writable reference tree is a failure, not a warning.
AGENT_REPOS_RW=true run_doctor rw-repos "$REPOS"
if [[ "$FAILED" == "$((BASE_FAILED + 1))" ]] && grep -qF 'Hermes /agent-repos is mounted READ-WRITE' "$OUT"; then
  pass "(9) a read-write /agent-repos is one extra failure"
else
  fail "(9) expected one extra failure for a read-write /agent-repos (failures ${FAILED}/${BASE_FAILED})"
fi

# (10) Upgrade fixture (#420): an .env written by an older install still
# carries the retired 1.10 runtime settings. Doctor must ignore them: the same
# counts as the baseline, and no OpenHands app-server, sandbox or startup-grace
# line. The leftover-container warnings of (7) and (8) are the only legacy
# lines doctor may print, and only for a container that is still running.
inventory "$NOW" "haven|$(head_of haven)|updated" "shared-actions|$(head_of shared-actions)|up-to-date"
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
run_doctor old-env "$REPOS"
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

echo "---"
if (( FAILURES != 0 )); then
  echo "FAILURES: ${FAILURES}" >&2
  exit 1
fi
echo "All agent repo reference-tree doctor assertions passed (${PASS})."
exit 0
