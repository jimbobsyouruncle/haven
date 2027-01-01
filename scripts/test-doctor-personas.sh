#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-doctor-personas.sh
# PURPOSE (plain English):
#   Proves doctor.sh's declared-persona checks by RUNNING doctor.sh against
#   synthetic declarations, Docker answers and backup logs. Fully OFFLINE: no
#   Docker, no network, no root. Host commands are stubbed on PATH.
#
#   Proven here, each against a baseline run with no declarations:
#     (1) no declarations -> no Personas section and no new warning;
#     (2) a disabled declaration -> information only;
#     (3) enabled apps running and covered by a newer complete capture -> passes;
#     (4) an enabled app that is not running -> exactly one extra warning;
#     (5) a declaration newer than the last capture -> no false alarm;
#     (6) a capture that omits the persona, or is incomplete -> one warning;
#     (7) a declaration this account cannot read (root-owned 0600) -> its
#         running containers are still reported, as information only;
#     (8) persona encryption (ADR-0011) with a stub key tool and synthetic
#         sentinel "key bytes": no marker -> unencrypted, information only;
#         marker -> encrypted passes, and a locked persona, a key file and
#         policy that disagree, an unprogrammed device key or a disabled boot
#         unit each fail; no output ever carries tool output or the sentinel.
#     (9) a leftover <persona>_data.plaintext warns with the persona name and
#         the owner removal command, never a file name or content, a symlink
#         or non-directory is a warning without detail, an encrypted persona
#         gets one flash-residue note, an unencrypted host gets neither, and
#         doctor removes nothing.
#    (10) #560: coverage uses the capture that belongs to the LATEST backup run
#         (an old persona_capture line no longer passes), a persona never
#         captured warns once a run has completed after its declaration,
#         disabled personas are covered, a skipped persona's reason is named,
#         consistency=online warns, unhealthy and restarting apps are reported
#         once, and the firewall check calls persona-firewall.py --check
#         (read-only) only with root.
#
# USAGE:
#   bash scripts/test-doctor-personas.sh [path-to-doctor.sh]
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
mkdir -p "$BIN" "$APPD/scripts/lib" "$CRED" "$WORK/home" "$WORK/ws"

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
      *"com.docker.compose.project=haven-persona-"*)
        if [[ " $* " == *" -q "* ]]; then printf '%b' "${PERSONA_HERMES_CID:-}"; exit 0; fi
        # The status listing asks for {{.Status}}; the running listing does not.
        if [[ "$*" == *".Status"* ]]; then printf '%b' "${PERSONA_STATUS:-}"; else printf '%b' "${PERSONA_RUNNING:-}"; fi
        exit 0 ;;
      *"top persona-cid"*)  echo '7 hermes gateway run'; exit 0 ;;
      *"exec persona-cid"*) exit 1 ;;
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
cp "$REPO_ROOT/scripts/lib/secret-guard-integrity.sh" "$APPD/scripts/lib/"
mkdir -p "$APPD/hermes/patches/webui"; cp "$REPO_ROOT/hermes/patches/webui/0001-haven-agent-guard.patch" "$APPD/hermes/patches/webui/"
cp "$DOCTOR" "$APPD/doctor.sh"
chmod +x "$APPD/doctor.sh"

# Credentials: doctor.sh only reaches the failure count when it sees the pair.
printf 'ACCOUNT_ID=fixture\n' > "$CRED/r2.env"
printf 'fixture\n' > "$CRED/repo-password"
chmod 600 "$CRED/r2.env" "$CRED/repo-password"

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

DECL="$WORK/personas"
mkdir -p "$DECL" "$WORK/hs"
printf 'Filename\t\tType\t\tSize\t\tUsed\t\tPriority\n' > "$WORK/hs/swaps-off"
TS_OLD="$(date -u -d '3 hours ago' +%Y-%m-%dT%H:%M:%SZ)"
TS_NEW="$(date -u -d '1 hour ago' +%Y-%m-%dT%H:%M:%SZ)"
LOG="$WORK/backup.log"

summary_count() { # <outfile> <passed|warning|failure>
  sed -n "s/.*[^0-9]\\([0-9][0-9]*\\) $2(s).*/\\1/p" "$1" | tail -1
}

# run_doctor <tag> <declarations dir>. Sets OUT, WARNED, FAILED.
run_doctor() {
  OUT="$WORK/out.$1"
  (
    cd "$APPD" || exit 1
    PATH="$BIN:$PATH" HOME="$WORK/home" SHELL=/bin/bash USER=fixture \
    REAL_JQ="$REAL_JQ" BRIDGE_IP="$BRIDGE_IP" PERSONA_RUNNING="${PERSONA_RUNNING:-}" \
    PERSONA_STATUS="${PERSONA_STATUS:-}" PERSONA_HERMES_CID="${PERSONA_HERMES_CID:-}" DOCTOR_PERSONA_FIREWALL_TEST="${DOCTOR_PERSONA_FIREWALL_TEST:-}" \
    HAVEN_APP_DIR="$APPD" HAVEN_ENV_FILE="$APPD/.env" \
    HAVEN_DATA_DIR="$APPD" HAVEN_LOG_DIR="$APPD" HAVEN_WORK_DIR="$APPD" \
    HAVEN_HERMES_DATA_DIR="$APPD/hermes_data" HAVEN_PERSONA_DECLARATIONS="$2" \
    HAVEN_BACKUP_CRED_DIR="$CRED" BACKUP_LOG="$LOG" \
    DOCTOR_PROC_SWAPS="${HS_SWAPS:-$WORK/hs/swaps-off}" DOCTOR_CORE_PATTERN="${HS_PATTERN:-|/bin/false}" \
    DOCTOR_CORE_ULIMIT="${HS_ULIMIT:-0}" DOCTOR_COREDUMP_CONF="${HS_CONF:-$WORK/hs/absent.conf}" \
    DOCTOR_COREDUMP_DIR="${HS_DIR:-$WORK/hs/absent-dir}" \
    timeout 120 bash "$APPD/doctor.sh" --no-cloud
  ) > "$OUT" 2>&1
  WARNED="$(summary_count "$OUT" warning)"; WARNED="${WARNED:-0}"
  FAILED="$(summary_count "$OUT" failure)"; FAILED="${FAILED:-0}"
}
expect() { # <label> <extra warnings> <pattern or ''>
  if [[ "$WARNED" == "$((BASE_WARNED + $2))" && "$FAILED" == "$BASE_FAILED" ]]; then
    pass "$1: $2 extra warning(s), no new failure"
  else
    fail "$1: warnings ${WARNED}/${BASE_WARNED}, failures ${FAILED}/${BASE_FAILED}"
  fi
  if [[ -z "$3" ]] || grep -q -- "$3" "$OUT"; then
    pass "$1: reports '${3:-baseline}'"
  else
    fail "$1: missing '$3'"
  fi
}
# A run logs its capture first and its terminal event after it, as backup.sh does.
capture() { # <ts> <status> <personas> [consistency] [skipped]
  printf 'EVENT ts=%s event=persona_capture status=%s personas=%s consistency=%s skipped=%s\n' \
    "$1" "$2" "$3" "${4:-paused}" "${5:-none}" > "$LOG"
  printf 'EVENT ts=%s event=backup_success detail=stub\n' "$1" >> "$LOG"
}
declare_alpha() { # <apps> <declaration time>
  printf 'PERSONA_ID=alpha\nPERSONA_APPS=%s\n' "$1" > "$DECL/alpha.env"
  touch -d "$2" "$DECL/alpha.env"
}

echo "== Running doctor.sh declared-persona tests =="
capture "$TS_NEW" complete alpha
run_doctor base "$WORK/absent"
BASE_WARNED=$WARNED; BASE_FAILED=$FAILED
if grep -q '^Personas' "$OUT" || grep -q 'Persona alpha' "$OUT"; then
  fail "none: a host without declarations shows a Personas section"
else
  pass "none: no Personas section without declarations"
fi

declare_alpha '' '4 hours ago'
run_doctor disabled "$DECL"
expect "disabled" 0 "Persona alpha is disabled"

declare_alpha hermes,notes '4 hours ago'
PERSONA_RUNNING='hermes\nnotes\n' run_doctor healthy "$DECL"
expect "healthy" 0 "Persona alpha apps running: hermes,notes"
expect "healthy coverage" 0 "Persona alpha data included in the latest backup capture"

# #565: the shared container's checks now run against the persona's Hermes.
PERSONA_HERMES_CID='persona-cid\n' PERSONA_RUNNING='hermes\nnotes\n' run_doctor hermes-checks "$DECL"
for want in 'Secret guard' 'WebUI agent guard' 'shellcheck' 'gateway process is running' 'code location'; do
  if grep -q "Persona alpha: .*$want" "$OUT"; then pass "persona Hermes: checks $want"
  else fail "persona Hermes: no '$want' line"; fi
done

PERSONA_RUNNING='hermes\n' run_doctor stopped "$DECL"
expect "stopped app" 1 "Persona alpha apps not running: notes"

declare_alpha hermes,notes '30 minutes ago'
PERSONA_RUNNING='hermes\nnotes\n' run_doctor new "$DECL"
expect "new declaration" 0 "not yet in a backup capture"

declare_alpha hermes,notes '4 hours ago'
capture "$TS_NEW" complete beta
PERSONA_RUNNING='hermes\nnotes\n' run_doctor omitted "$DECL"
expect "omitted persona" 1 "Persona alpha data was not in the latest backup capture"

capture "$TS_NEW" incomplete alpha
PERSONA_RUNNING='hermes\nnotes\n' run_doctor incomplete "$DECL"
expect "incomplete capture" 1 "Latest persona backup capture was incomplete"

capture "$TS_OLD" complete alpha
declare_alpha hermes,notes '2 hours ago'
PERSONA_RUNNING='hermes\nnotes\n' run_doctor stale "$DECL"
expect "declaration after capture" 0 "not yet in a backup capture"

# (7) A root-owned 0600 declaration, as doctor sees it when run without root:
# mode 000 makes it unreadable to this account too. Container state is still
# reported from the file name, as information only.
if (( EUID == 0 )); then
  echo "SKIPPED: (7) unreadable declaration: root reads any file."
else
  declare_alpha hermes,notes '4 hours ago'
  chmod 000 "$DECL/alpha.env"
  PERSONA_RUNNING='notes\nhermes\n' run_doctor unreadable "$DECL"
  expect "unreadable declaration" 0 "Persona alpha apps running: hermes,notes. Declaration not readable by this account; run doctor as root"
  PERSONA_RUNNING='' run_doctor unreadable-stopped "$DECL"
  expect "unreadable declaration, nothing running" 0 "Persona alpha apps running: none."
  chmod 600 "$DECL/alpha.env"
fi

# (10) #560: coverage by the capture of the LATEST run, disabled personas,
# a skipped persona's reason, consistency=online, app health and the firewall.
declare_alpha hermes,notes '5 hours ago'
PERSONA_RUNNING='hermes\nnotes\n' run_doctor cov-base "$DECL"
# An old capture that lists alpha, then a newer run with no persona capture at
# all: the old line must not pass as "latest".
{
  printf 'EVENT ts=%s event=persona_capture status=complete personas=alpha consistency=paused skipped=none\n' "$TS_OLD"
  printf 'EVENT ts=%s event=backup_success detail=stub\n' "$TS_OLD"
  printf 'EVENT ts=%s event=retention_applied daily=7\n' "$TS_OLD"
  printf 'EVENT ts=%s event=backup_success detail=stub\n' "$TS_NEW"
} > "$LOG"
PERSONA_RUNNING='hermes\nnotes\n' run_doctor stale-capture "$DECL"
expect "old capture is not the latest run's" 1 "the latest run recorded no persona capture"
if grep -q "Persona alpha data included in the latest backup capture" "$OUT"; then
  fail "old capture: a persona_capture from an earlier run passed as the latest"
else
  pass "old capture: an earlier run's persona_capture does not pass as the latest"
fi
# A persona that was never captured, with runs completed after its declaration,
# is a warning, not information forever.
{
  printf 'EVENT ts=%s event=persona_capture status=complete personas=beta consistency=paused skipped=none\n' "$TS_NEW"
  printf 'EVENT ts=%s event=backup_success detail=stub\n' "$TS_NEW"
} > "$LOG"
PERSONA_RUNNING='hermes\nnotes\n' run_doctor never-captured "$DECL"
expect "never captured persona" 1 "Persona alpha data was not in the latest backup capture"
# A capture still in progress (after the last terminal event) is not final.
{
  printf 'EVENT ts=%s event=backup_success detail=stub\n' "$TS_NEW"
  printf 'EVENT ts=%s event=persona_capture status=complete personas=alpha consistency=paused skipped=none\n' "$TS_NEW"
} > "$LOG"
PERSONA_RUNNING='hermes\nnotes\n' run_doctor in-progress "$DECL"
expect "capture of a run in progress" 1 "recorded no persona capture"
# Disabled personas keep their storage in the backup, so they are checked too.
declare_alpha '' '5 hours ago'
capture "$TS_NEW" complete beta
run_doctor disabled-uncovered "$DECL"
expect "disabled persona missing from the capture" 1 "Persona alpha data was not in the latest backup capture"
capture "$TS_NEW" complete alpha
run_doctor disabled-covered "$DECL"
expect "disabled persona in the capture" 0 "Persona alpha data included in the latest backup capture"
# A skipped persona is named with its reason.
declare_alpha hermes,notes '5 hours ago'
capture "$TS_NEW" incomplete alpha paused alpha:locked
PERSONA_RUNNING='hermes\nnotes\n' run_doctor skipped "$DECL"
expect "skipped persona" 1 "skipped by the latest backup capture (.*): locked"
# consistency=online is a warning of its own.
capture "$TS_NEW" complete alpha online
PERSONA_RUNNING='hermes\nnotes\n' run_doctor online "$DECL"
expect "online persona capture" 1 "captured while its apps were running (consistency=online"
capture "$TS_NEW" complete alpha paused
# App health: unhealthy or restarting apps are reported once, not as "not running".
PERSONA_RUNNING='hermes\nnotes\n' PERSONA_STATUS='hermes Up 2 minutes (healthy)\nnotes Up 1 minute (unhealthy)\n' run_doctor unhealthy "$DECL"
expect "unhealthy app" 1 "Persona alpha apps unhealthy or restarting: notes"
if grep -q "Persona alpha apps running:" "$OUT"; then fail "unhealthy app: still reported as running"; else pass "unhealthy app: not reported as healthy"; fi
PERSONA_RUNNING='hermes\n' PERSONA_STATUS='hermes Up 2 minutes\nnotes Restarting (1) 3 seconds ago\n' run_doctor restarting "$DECL"
expect "restarting app" 1 "Persona alpha apps unhealthy or restarting: notes"
if grep -q "apps not running" "$OUT"; then fail "restarting app: also reported as not running"; else pass "restarting app: reported once"; fi
PERSONA_RUNNING='hermes\nnotes\n' PERSONA_STATUS='hermes Up 2 minutes (healthy)\nnotes Up 1 minute\n' run_doctor healthy-status "$DECL"
expect "healthy status text" 0 "Persona alpha apps running: hermes,notes"

# The firewall check reuses persona-firewall.py's verification in read-only
# --check mode. The scripts below are stubs; the test flag stands in for root.
FW_LOG="$WORK/fw.log"; FW_ANSWER="$WORK/fw.answer"
cat > "$APPD/scripts/provision-persona.sh" <<'PROV'
#!/usr/bin/env bash
printf 'persona=alpha uid=900 gid=900 apps=hermes,notes internet=false data_dir=/srv/haven\n'
PROV
cat > "$APPD/scripts/persona-app-check.py" <<'APPCHK'
import sys
print("hermes alpha 2 10.231.120.66 8080")
print("notes alpha 3 10.231.120.67 8000")
APPCHK
cat > "$APPD/scripts/persona-firewall.py" <<FWSTUB
import sys
open("$FW_LOG", "a").write(" ".join(sys.argv[1:]) + "\n")
text = open("$FW_ANSWER").read().split("|")
print(text[0])
sys.exit(int(text[1]))
FWSTUB
chmod +x "$APPD/scripts/provision-persona.sh"
: > "$FW_LOG"
printf 'verified|0' > "$FW_ANSWER"
DOCTOR_PERSONA_FIREWALL_TEST=1 PERSONA_RUNNING='hermes\nnotes\n' run_doctor fw-ok "$DECL"
expect "firewall verified" 0 "Persona alpha network and firewall rules verified"
if [[ "$(tail -1 "$FW_LOG")" == "--check haven-persona-alpha false 900 2:8080 3:8000" ]]; then
  pass "firewall: the read-only --check mode is called with the persona's identity and routes"
else
  fail "firewall: unexpected arguments: $(tail -1 "$FW_LOG")"
fi
if grep -qv '^--check ' "$FW_LOG"; then fail "firewall: a non --check invocation reached persona-firewall.py"; else pass "firewall: only --check is ever invoked (nothing is changed)"; fi
printf 'mismatch: iptables-filter,iptables-raw|1' > "$FW_ANSWER"
DOCTOR_PERSONA_FIREWALL_TEST=1 PERSONA_RUNNING='hermes\nnotes\n' run_doctor fw-bad "$DECL"
expect "firewall mismatch" 1 "Persona alpha firewall differs from its policy: iptables-filter,iptables-raw"
printf 'Persona firewall: check failed (CalledProcessError)|1' > "$FW_ANSWER"
DOCTOR_PERSONA_FIREWALL_TEST=1 PERSONA_RUNNING='hermes\nnotes\n' run_doctor fw-err "$DECL"
expect "firewall could not be verified" 0 "Persona alpha: firewall could not be verified"
if grep -q "CalledProcessError" "$OUT"; then fail "firewall: tool output was echoed"; else pass "firewall: tool output is never echoed"; fi
: > "$FW_LOG"
PERSONA_RUNNING='hermes\nnotes\n' run_doctor fw-nonroot "$DECL"
if [[ ! -s "$FW_LOG" ]]; then pass "firewall: not run without root"; else fail "firewall: ran without root"; fi
rm -f "$APPD/scripts/provision-persona.sh" "$APPD/scripts/persona-app-check.py" "$APPD/scripts/persona-firewall.py"
capture "$TS_NEW" complete alpha

# (8) Persona encryption. The key tool is a stub: its answer comes from files,
# and it also writes a sentinel "key" to stdout and stderr so the test can prove
# doctor never echoes tool output. Nothing here is a real key.
SENTINEL="c0ffee$(printf 'ab%.0s' {1..29})"
export PK_DIR="$WORK/pk" PK_SENTINEL="$SENTINEL"
mkdir -p "$PK_DIR"
cat > "$APPD/scripts/persona-keys.py" <<'PYSTUB'
import os, sys
sentinel = os.environ["PK_SENTINEL"]
sys.stderr.write(sentinel + "\n")
def answer(name):
    try:
        return open(os.path.join(os.environ["PK_DIR"], name)).read().strip()
    except OSError:
        return "1:" + sentinel
cmd = sys.argv[1]
state = answer("device" if cmd == "device" else sys.argv[2])
code, _, text = state.partition(":")
print(text)
sys.exit(int(code))
PYSTUB
pk() { printf '%s\n' "$2" > "$PK_DIR/$1"; }
MARKER="$WORK/marker"
export HAVEN_PERSONA_ENCRYPTION_TEST=1
# A systemctl stub whose answer for is-enabled is a file.
cat > "$BIN/systemctl" <<'SYSTEMCTL'
#!/usr/bin/env bash
[[ "$1" == is-enabled && -e "${PK_DIR}/units-enabled" ]] && exit 0
exit 1
SYSTEMCTL
chmod +x "$BIN/systemctl"
mkdir -p "$APPD/alpha_data"
declare_alpha hermes,notes '4 hours ago'
capture "$TS_NEW" complete alpha
pk alpha '0:unencrypted'
PERSONA_RUNNING='hermes\nnotes\n' HAVEN_PERSONA_ENCRYPTION="$MARKER" run_doctor enc-base "$DECL"
# Baseline including the stub tool, with no marker: information only.
# The no-marker baseline carries one warning (#504: personas cannot be created); runs with the marker do not.
ENC_BASE_FAILED=$FAILED; ENC_BASE_WARNED=$((WARNED - 1))
pk alpha '0:unencrypted'
PERSONA_RUNNING='hermes\nnotes\n' HAVEN_PERSONA_ENCRYPTION="$MARKER" run_doctor enc-none "$DECL"
if grep -q 'Persona alpha is unencrypted\.' "$OUT"; then pass "no marker: persona reported unencrypted"; else fail "no marker: persona not reported unencrypted"; fi
if [[ "$FAILED" == "$ENC_BASE_FAILED" && "$WARNED" == "$((ENC_BASE_WARNED + 1))" ]]; then
  pass "no marker: only the missing-marker warning"; else fail "no marker: counts changed"; fi
if ! grep -q 'survive in flash storage\|leftover plaintext' "$OUT"; then pass "unencrypted host: no flash note and no leftover warning"; else fail "unencrypted host: unexpected flash note or leftover warning"; fi

: > "$MARKER"
touch "$PK_DIR/units-enabled"
pk device '0:programmed'
pk alpha '0:encrypted'
PERSONA_RUNNING='hermes\nnotes\n' HAVEN_PERSONA_ENCRYPTION="$MARKER" run_doctor enc-ok "$DECL"
if grep -q 'Persona alpha is encrypted and its key is present' "$OUT"; then pass "marker: encrypted persona passes"; else fail "marker: encrypted persona not reported"; fi
if grep -q 'device key is programmed' "$OUT"; then pass "marker: device key reported programmed"; else fail "marker: device key not reported"; fi
if [[ "$FAILED" == "$ENC_BASE_FAILED" ]]; then pass "marker: no failure when healthy"; else fail "marker: unexpected failure"; fi
if [[ "$(grep -c 'survive in flash storage' "$OUT")" == 1 ]]; then pass "encrypted persona: flash note appears once"; else fail "encrypted persona: flash note missing or repeated"; fi
if ! grep -q 'leftover plaintext' "$OUT" && [[ "$WARNED" == "$ENC_BASE_WARNED" ]]; then pass "encrypted persona without leftover: no leftover warning"; else fail "encrypted persona without leftover: unexpected warning"; fi
# A marker that is a symlink is unsafe, as provisioning also refuses it.
rm -f "$MARKER"; ln -s "$WORK" "$MARKER"
PERSONA_RUNNING='hermes\nnotes\n' HAVEN_PERSONA_ENCRYPTION="$MARKER" run_doctor enc-link "$DECL"
if grep -q 'marker is not a root-owned regular file' "$OUT" && [[ "$FAILED" -gt "$ENC_BASE_FAILED" ]]; then
  pass "symlinked marker: reported as a failure"; else fail "symlinked marker not reported"; fi
rm -f "$MARKER"; : > "$MARKER"

expect_fail() { # <label> <pattern>
  PERSONA_RUNNING='hermes\nnotes\n' HAVEN_PERSONA_ENCRYPTION="$MARKER" run_doctor "enc-$1" "$DECL"
  if [[ "$FAILED" == "$((ENC_BASE_FAILED + 1))" ]] && grep -q -- "$2" "$OUT"; then
    pass "$1: exactly one failure reporting '$2'"
  else
    fail "$1: failures ${FAILED}/${ENC_BASE_FAILED}, missing '$2'"
  fi
}
pk alpha '3:locked'
expect_fail "locked persona" 'Persona alpha is encrypted and locked'
pk alpha '1:'
expect_fail "key file and policy disagree" 'Persona alpha encryption state is inconsistent'
rm -f "$PK_DIR/alpha"
expect_fail "tool refuses" 'Persona alpha encryption state is inconsistent'
pk alpha '0:encrypted'
pk device '1:'
expect_fail "device key not programmed" 'device key is missing or not programmed'
pk device '0:programmed'
rm -f "$PK_DIR/units-enabled"
PERSONA_RUNNING='hermes\nnotes\n' HAVEN_PERSONA_ENCRYPTION="$MARKER" run_doctor enc-units "$DECL"
if [[ "$FAILED" == "$((ENC_BASE_FAILED + 2))" ]] && grep -q 'haven-persona-keys.service is not enabled' "$OUT"; then
  pass "boot units not enabled: one failure per unit"; else fail "boot units not enabled: not reported as two failures"; fi

# Leftover plaintext directory from persona-encrypt.sh. A file inside carries a
# sentinel name and content that must never be printed or touched.
pk alpha '0:encrypted'; pk device '0:programmed'; touch "$PK_DIR/units-enabled"
mkdir -p "$APPD/alpha_data.plaintext"
LEFT_NAME="leftover-secret-name-$$"
printf 'leftover-secret-content\n' > "$APPD/alpha_data.plaintext/$LEFT_NAME"
PERSONA_RUNNING='hermes\nnotes\n' HAVEN_PERSONA_ENCRYPTION="$MARKER" run_doctor enc-left "$DECL"
if [[ "$WARNED" == "$((ENC_BASE_WARNED + 1))" && "$FAILED" == "$ENC_BASE_FAILED" ]] \
   && grep -q 'Persona alpha has a leftover plaintext directory' "$OUT" \
   && grep -qF -- "persona-encrypt.sh alpha --remove-plaintext" "$OUT"; then
  pass "leftover plaintext: one warning naming the persona with the removal command"
else
  fail "leftover plaintext: warning or removal command missing"
fi
if grep -qF -- "$LEFT_NAME" "$OUT" || grep -q 'leftover-secret-content' "$OUT"; then
  fail "leftover plaintext: output names a file or content"; else pass "leftover plaintext: no file name or content printed"; fi
if [[ "$(grep -c 'survive in flash storage' "$OUT")" == 1 ]]; then pass "leftover plus encrypted: flash note once"; else fail "leftover plus encrypted: flash note count wrong"; fi
if [[ -f "$APPD/alpha_data.plaintext/$LEFT_NAME" ]]; then pass "leftover plaintext: doctor removed nothing"; else fail "leftover plaintext: doctor removed content"; fi
# A leftover on an unencrypted host warns but gives no flash note.
rm -f "$MARKER"; : > "$MARKER"; pk alpha '0:unencrypted'
PERSONA_RUNNING='hermes\nnotes\n' HAVEN_PERSONA_ENCRYPTION="$MARKER" run_doctor enc-left-unenc "$DECL"
if grep -q 'Persona alpha has a leftover plaintext directory' "$OUT" && ! grep -q 'flash storage' "$OUT"; then
  pass "unencrypted persona with leftover: warning, no flash note"; else fail "unencrypted persona with leftover: wrong output"; fi
# A symlink or a regular file at the path is a warning without detail, and the
# link is not followed.
rm -rf "$APPD/alpha_data.plaintext"
mkdir -p "$WORK/elsewhere"; printf 'x\n' > "$WORK/elsewhere/$LEFT_NAME"
ln -s "$WORK/elsewhere" "$APPD/alpha_data.plaintext"
PERSONA_RUNNING='hermes\nnotes\n' HAVEN_PERSONA_ENCRYPTION="$MARKER" run_doctor enc-left-link "$DECL"
if [[ "$WARNED" == "$((ENC_BASE_WARNED + 1))" ]] && grep -q 'Persona alpha has a leftover plaintext path that is not a plain directory' "$OUT" \
   && ! grep -qF -- "$LEFT_NAME" "$OUT" && ! grep -qF -- "$WORK/elsewhere" "$OUT" && ! grep -q 'rm -rf' "$OUT"; then
  pass "symlinked leftover: warning without detail, not followed"; else fail "symlinked leftover: wrong output"; fi
rm -f "$APPD/alpha_data.plaintext"; : > "$APPD/alpha_data.plaintext"
PERSONA_RUNNING='hermes\nnotes\n' HAVEN_PERSONA_ENCRYPTION="$MARKER" run_doctor enc-left-file "$DECL"
if [[ "$WARNED" == "$((ENC_BASE_WARNED + 1))" ]] && grep -q 'leftover plaintext path that is not a plain directory' "$OUT"; then
  pass "non-directory leftover: warning without detail"; else fail "non-directory leftover: wrong output"; fi
rm -f "$APPD/alpha_data.plaintext"

# No run printed the sentinel key bytes or any tool output.
if grep -rqF -- "$SENTINEL" "$WORK"/out.enc-* ; then
  fail "doctor output contains tool output (sentinel key bytes)"
else
  pass "doctor output never contains key bytes or tool output"
fi
rm -f "$MARKER"

# (10) ADR-0011 readiness block (#489): while the marker does not exist, one
# information line per remaining step; "Ready" only when every machine-checkable
# step is done. Stubs: findmnt and dumpe2fs (answers from files), the key tool
# (device), systemctl (units-enabled) and python3 (CRYPTO_OK for the import).
rm -f "$MARKER"
export HAVEN_PERSONA_ENCRYPTION="$MARKER" RD_DIR="$WORK/rd"
mkdir -p "$RD_DIR"
# findmnt is a symlink to the shared stub: replace the link, never write through it.
cat > "$BIN/findmnt.new" <<'EOF'
#!/usr/bin/env bash
case "$*" in *"-no SOURCE,FSTYPE"*) cat "$RD_DIR/fs" 2>/dev/null; exit 0 ;; esac
echo '/dev/nvme0n1p2'
EOF
cat > "$BIN/dumpe2fs" <<'EOF'
#!/usr/bin/env bash
cat "$RD_DIR/features" 2>/dev/null
echo "${PK_SENTINEL:-}" >&2
EOF
cat > "$BIN/python3" <<'EOF'
#!/usr/bin/env bash
case "$*" in *"import cryptography"*) [[ -e "$RD_DIR/crypto" ]] && exit 0; exit 1 ;; esac
exec /usr/bin/python3 "$@"
EOF
chmod +x "$BIN/findmnt.new" "$BIN/dumpe2fs" "$BIN/python3"
mv -f "$BIN/findmnt.new" "$BIN/findmnt"
rd_state() { # <crypto yes|no> <fs ext4|xfs> <encrypt yes|no> <device programmed|unprogrammed> <units yes|no>
  rm -f "$RD_DIR/crypto" "$PK_DIR/units-enabled"
  [[ "$1" == yes ]] && : > "$RD_DIR/crypto"
  printf '/dev/sda1 %s\n' "$2" > "$RD_DIR/fs"
  if [[ "$3" == yes ]]; then echo 'Filesystem features:      has_journal extent encrypt metadata_csum' > "$RD_DIR/features"
  else echo 'Filesystem features:      has_journal extent metadata_csum' > "$RD_DIR/features"; fi
  if [[ "$4" == programmed ]]; then pk device '0:programmed'; else pk device '1:'"$SENTINEL"; fi
  [[ "$5" == yes ]] && : > "$PK_DIR/units-enabled"
  return 0
}
rd_expect() { # <label> <pattern>
  if grep -qF -- "$2" "$OUT"; then pass "readiness $1: '$2'"; else fail "readiness $1: missing '$2'"; fi
}
rd_absent() {
  if grep -qF -- "$2" "$OUT"; then fail "readiness $1: unexpected '$2'"; else pass "readiness $1: no '$2'"; fi
}
PERSONA_RUNNING='' run_doctor rd-base "$WORK/absent"
RD_BASE_W=$WARNED; RD_BASE_F=$FAILED

rd_state no ext4 no unprogrammed no
PERSONA_RUNNING='' run_doctor rd-none "$WORK/absent"
rd_expect none "Persona encryption readiness"
rd_expect none "personas cannot be created until the marker exists"
rd_expect none "1. python3-cryptography: not importable"
rd_expect none "2. Data filesystem: not ext4 with the encrypt feature"
rd_expect none "3. Device key: not programmed"
rd_expect none "4. Boot units: not both enabled"
rd_expect none "5. Owner checks doctor cannot read"
rd_expect none "Not ready"
rd_absent none "Ready: create the marker"
if [[ "$WARNED" == "$RD_BASE_W" && "$FAILED" == "$RD_BASE_F" ]]; then pass "readiness is information only"; else fail "readiness changed warning or failure counts"; fi
if grep -qF -- "$SENTINEL" "$OUT"; then fail "readiness output carries tool output"; else pass "readiness output carries no tool output"; fi

rd_state yes ext4 no unprogrammed yes
PERSONA_RUNNING='' run_doctor rd-crypto "$WORK/absent"
rd_expect crypto-units "1. python3-cryptography: importable (done)"
rd_expect crypto-units "4. Boot units: both enabled (done)"
rd_expect crypto-units "2. Data filesystem: not ext4 with the encrypt feature"
rd_absent crypto-units "Ready: create the marker"

rd_state yes xfs yes programmed yes
PERSONA_RUNNING='' run_doctor rd-xfs "$WORK/absent"
rd_expect not-ext4 "2. Data filesystem: not ext4 with the encrypt feature"
rd_absent not-ext4 "Ready: create the marker"

rd_state yes ext4 yes unprogrammed yes
PERSONA_RUNNING='' run_doctor rd-nokey "$WORK/absent"
rd_expect fs-done "2. Data filesystem: ext4 with the encrypt feature (done)"
rd_expect fs-done "3. Device key: not programmed"
rd_absent fs-done "Ready: create the marker"

rd_state yes ext4 yes programmed no
PERSONA_RUNNING='' run_doctor rd-nounits "$WORK/absent"
rd_expect no-units "3. Device key: programmed (done)"
rd_expect no-units "4. Boot units: not both enabled"
rd_absent no-units "Ready: create the marker"

rd_state yes ext4 yes programmed yes
PERSONA_RUNNING='' run_doctor rd-ready "$WORK/absent"
rd_expect ready "Ready: create the marker"
rd_expect ready "5. Owner checks doctor cannot read"
rd_absent ready "Not ready"
if [[ "$WARNED" == "$RD_BASE_W" && "$FAILED" == "$RD_BASE_F" ]]; then pass "ready state is information only"; else fail "ready state changed counts"; fi

# With the marker present the readiness block and its warning are gone.
: > "$MARKER"
PERSONA_RUNNING='' run_doctor rd-marked "$WORK/absent"
rd_absent marked "personas cannot be created until the marker exists"
rd_absent marked "Persona encryption readiness"
rm -f "$MARKER"


# (10) Persona plaintext outside encrypted storage (#398): swap type, core-dump
# storage and stored dumps. Stubbed /proc/swaps, core_pattern, ulimit, coredump
# config and dump directory. Information and warnings only; nothing is removed.
declare_alpha hermes,notes '4 hours ago'
capture "$TS_NEW" complete alpha
rm -f "$MARKER"
export -n HAVEN_PERSONA_ENCRYPTION_TEST
PERSONA_RUNNING='hermes\nnotes\n' run_doctor hs-base "$DECL"
HS_BASE_W=$WARNED; HS_BASE_F=$FAILED
hs_has() { if grep -q -- "$2" "$OUT"; then pass "host storage $1: '$2'"; else fail "host storage $1: missing '$2'"; fi; }
hs_lacks() { if grep -q -- "$2" "$OUT"; then fail "host storage $1: unexpected '$2'"; else pass "host storage $1: no '$2'"; fi; }
hs_run() { PERSONA_RUNNING='hermes\nnotes\n' run_doctor "$1" "$DECL"; }
hs_warn() {
  if [[ "$WARNED" == "$((HS_BASE_W + $2))" && "$FAILED" == "$HS_BASE_F" ]]; then pass "host storage $1: $2 extra warning(s), no failure"
  else fail "host storage $1: warnings ${WARNED}/${HS_BASE_W} failures ${FAILED}/${HS_BASE_F}"; fi
}
hs_has base "Swap is off"
hs_has base "dumps are discarded"
export HS_ULIMIT=0

printf 'Filename\tType\tSize\tUsed\tPriority\n/dev/zram0\tpartition\t4194300\t0\t100\n' > "$WORK/hs/swaps-zram"
HS_SWAPS="$WORK/hs/swaps-zram" hs_run zram; hs_has zram "Swap is zram only"; hs_warn zram 0
printf 'Filename\tType\tSize\tUsed\tPriority\n/var/swap\tfile\t1000\t0\t-2\n' > "$WORK/hs/swaps-file"
HS_SWAPS="$WORK/hs/swaps-file" hs_run swapfile; hs_has swapfile "Swap is active on 1 device"; hs_warn swapfile 1
hs_lacks swapfile "/var/swap"
printf 'Filename\tType\tSize\tUsed\tPriority\n/dev/zram0\tpartition\t1\t0\t100\n/dev/mmcblk0p3\tpartition\t1\t0\t-2\n' > "$WORK/hs/swaps-mixed"
HS_SWAPS="$WORK/hs/swaps-mixed" hs_run swap-mixed; hs_warn swap-mixed 1

HS_PATTERN='|/lib/systemd/systemd-coredump %P %u' hs_run coredump-default
hs_has coredump-default "systemd-coredump can store dumps"; hs_warn coredump-default 1
printf '[Coredump]\nStorage=none\nProcessSizeMax=0\n' > "$WORK/hs/coredump-none.conf"
HS_PATTERN='|/lib/systemd/systemd-coredump %P' HS_CONF="$WORK/hs/coredump-none.conf" hs_run coredump-none
hs_has coredump-none "Storage=none"; hs_warn coredump-none 0
printf '[Coredump]\nStorage=external\n' > "$WORK/hs/coredump-ext.conf"
HS_PATTERN='|/lib/systemd/systemd-coredump %P' HS_CONF="$WORK/hs/coredump-ext.conf" hs_run coredump-ext; hs_warn coredump-ext 1
mkdir -p "$WORK/hs/coredump-ext.conf.d"; printf '[Coredump]\nStorage=none\n' > "$WORK/hs/coredump-ext.conf.d/haven.conf"
HS_PATTERN='|/lib/systemd/systemd-coredump %P' HS_CONF="$WORK/hs/coredump-ext.conf" hs_run coredump-dropin
hs_has coredump-dropin "Storage=none"; hs_warn coredump-dropin 0
HS_PATTERN='core' HS_ULIMIT=unlimited hs_run core-files; hs_has core-files "core limit is unlimited"; hs_warn core-files 1
HS_PATTERN='core' HS_ULIMIT=0 hs_run core-limit0; hs_has core-limit0 "core limit is 0"; hs_warn core-limit0 0

mkdir -p "$WORK/hs/dumps"; : > "$WORK/hs/dumps/core.secret-name.zst"
HS_DIR="$WORK/hs/dumps" hs_run stored; hs_has stored "1 stored core dump file"; hs_warn stored 1
hs_lacks stored "secret-name"
if [[ -e "$WORK/hs/dumps/core.secret-name.zst" ]]; then pass "doctor removes no core dump"; else fail "doctor removed a core dump"; fi
rm -f "$WORK/hs/dumps"/*; HS_DIR="$WORK/hs/dumps" hs_run empty-dir; hs_has empty-dir "No stored core dumps"
run_doctor hs-none "$WORK/absent"
hs_lacks no-persona "Persona plaintext outside encrypted storage"

# #684: a missing or malformed owner is reported, and never read as a fine one.
# doctor.sh runs from the scratch app, so it gets the real owner tool's answer
# through a stand-in that keeps its exit codes.
mkdir -p "$APPD/scripts"
printf 'import os, sys\nprint(os.environ["OWNER_OUT"])\nsys.exit(int(os.environ["OWNER_RC"]))\n' \
  > "$APPD/scripts/persona-owner.py"
export HAVEN_OWNER_TEST=1 OWNER_OUT='' OWNER_RC=0
declare_alpha '' '4 hours ago'
run_doctor owner-ok "$DECL"; hs_has owner-ok "Every persona and archive has an owner"
OWNER_RC=3 run_doctor owner-none "$DECL"; hs_has owner-none "Persona owners are not assigned yet"
hs_warn owner-none 0
OWNER_RC=1 OWNER_OUT='persona alpha' run_doctor owner-bad "$DECL"; hs_has owner-bad "No readable owner: persona alpha"
OWNER_RC=2 run_doctor owner-unread "$DECL"; hs_has owner-unread "Persona owners could not be read"
unset HAVEN_OWNER_TEST OWNER_OUT OWNER_RC

# #695: a declared file browser needs the sign-in's public key; nothing else does.
export HAVEN_FILES_KEY_FILE="$WORK/files.pub"
declare_alpha '' '4 hours ago'
run_doctor key-unused "$DECL"; hs_lacks key-unused "key of the Haven sign-in"
sed -i 's/^PERSONA_APPS=.*/PERSONA_APPS=hermes,files/' "$DECL/alpha.env"
run_doctor key-missing "$DECL"; hs_has key-missing "File browsers stay closed: the key of the Haven sign-in"
printf -- '-----BEGIN PUBLIC KEY-----\nsynthetic\n-----END PUBLIC KEY-----\n' > "$HAVEN_FILES_KEY_FILE"
run_doctor key-there "$DECL"; hs_has key-there "The file browsers have the key of the Haven sign-in"
unset HAVEN_FILES_KEY_FILE

# #695: a readable password fails; a locked persona, which cannot be opened, only warns.
printf 'import os, sys\nprint(os.environ["FILES_OUT"])\nsys.exit(int(os.environ["FILES_RC"]))\n' \
  > "$APPD/scripts/persona-files-account.py"
export HAVEN_PERSONA_FILES_TEST=1 FILES_OUT='' FILES_RC=0
declare_alpha '' '4 hours ago'
run_doctor files-clean "$DECL"; hs_has files-clean "No readable file browser password is stored"
files_warned="$WARNED" files_failed="$FAILED"
FILES_RC=3 FILES_OUT='alpha: locked' run_doctor files-locked "$DECL"
hs_has files-locked "Old file browser passwords: alpha: locked"; hs_has files-locked "Unlock the persona"
if (( WARNED == files_warned + 1 && FAILED == files_failed )); then pass "a locked persona is one warning"
else fail "a locked persona: warnings ${WARNED}/${files_warned}, failures ${FAILED}/${files_failed}"; fi
FILES_RC=1 FILES_OUT='alpha: stored' run_doctor files-stored "$DECL"
hs_has files-stored "Reconcile the personas"
if (( FAILED == files_failed + 1 )); then pass "a readable password is one failure"
else fail "a readable password: failures ${FAILED}/${files_failed}"; fi
unset HAVEN_PERSONA_FILES_TEST FILES_OUT FILES_RC

echo "---"
if (( FAILURES != 0 )); then
  echo "FAILURES: ${FAILURES}" >&2
  exit 1
fi
echo "All declared-persona doctor assertions passed (${PASS})."
exit 0
