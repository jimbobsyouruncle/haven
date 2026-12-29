#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-doctor-backup-counts.sh
# PURPOSE (plain English):
#   Proves doctor.sh's backup-failure count by RUNNING doctor.sh against a
#   synthetic backup log -- it does not grep the text of doctor.sh.
#
#   The defect: one failed backup RUN writes TWO event=backup_failed lines
#   (backup.sh's die() logs the event, then the ERR trap calls die again), but
#   doctor.sh counted LINES, so 58 lines reported "58 backup failure(s)" for 29
#   real failures. It must count DISTINCT ts= values -- runs -- since the last
#   event=backup_success, which still resets the count.
#
#   Fully OFFLINE. No Docker, no network, no root. The host commands doctor.sh
#   probes are stubbed on PATH, so the only thing that moves the count is the
#   fixture log.
#
#   Proven here:
#     (1) three failed runs (six lines, three distinct ts=) -> the warn says
#         "3 backup failure(s)", NOT 6; exactly one extra warning, no new
#         failures, exit 1 and NEVER 2;
#     (2) the count resets at the last event=backup_success: two runs before it
#         and one after -> "1 backup failure(s)";
#     (3) a clean log (one success) -> no failure warning at all;
#     (4) event=check_failed lines are counted the same way (distinct ts=) and
#         share the warning.
#   Case (1) fails against a doctor.sh that counts lines (it would say 6).
#
#   #560 adds: (7) the bootstrap layout (system mode: the units' state directory,
#   not HAVEN_WORK_DIR, holds restore-test-result, forget-result and scratch
#   copies), (8) no restore-test result yet and inactive timers, (9) a failed
#   integrity check survives the next backup_success, (10) a failed retention,
#   (11) the repository probe needs a recent complete:true snapshot.
#
# USAGE:
#   bash scripts/test-doctor-backup-counts.sh [path-to-doctor.sh]
#
#   The path defaults to doctor.sh at the repository root, resolved from this
#   script's own location so the harness runs from anywhere. Point it at a copy
#   of the base doctor.sh to prove the harness FAILS without the fix:
#     git show origin/main:doctor.sh > /tmp/doctor-base.sh
#     bash scripts/test-doctor-backup-counts.sh /tmp/doctor-base.sh
#
# EXIT CODES:
#   0  every assertion passed
#   1  one or more assertions failed
#   2  a required tool is missing, or doctor.sh was not found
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
      *"top hermes-agent"*)  echo '7 hermes gateway run'; exit 0 ;;
      *"exec hermes-agent"*) exit 1 ;;
    esac
    case "$tmpl" in
      *".Mounts"*)       echo 'false'; exit 0 ;;
      *".Config.User"*)  echo '10001'; exit 0 ;;
      *".State.Status"*) echo running; exit 0 ;;
      *".State.Health"*) echo none; exit 0 ;;
      *"RestartCount"*)  echo 0; exit 0 ;;
      *"PortBindings"*)  printf '%s:3001 [IP_ADDRESS]:3001 ' "$BRIDGE_IP"; exit 0 ;;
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
  hostname) for a in "$@"; do [[ "$a" == "-I" ]] && { echo '[IP_ADDRESS] '; exit 0; }; done; echo host ;;
  uname) for a in "$@"; do [[ "$a" == "-m" ]] && { echo aarch64; exit 0; }; done; echo Linux ;;
  nproc) echo 4 ;;
  tailscale)
    for a in "$@"; do
      case "$a" in
        status) echo '{"BackendState":"Running","Peer":{}}'; exit 0 ;;
        ip) echo '[IP_ADDRESS]'; exit 0 ;;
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
BRIDGE_IP="${BRIDGE_IP:-[IP_ADDRESS]}"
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

LOG_THREE="$WORK/three.log"
LOG_RESET="$WORK/reset.log"
LOG_CLEAN="$WORK/clean.log"
LOG_CHECK="$WORK/check.log"

TS_A="$(date -u -d '5 hours ago' +%Y-%m-%dT%H:%M:%SZ)"
TS_B="$(date -u -d '4 hours ago' +%Y-%m-%dT%H:%M:%SZ)"
TS_C="$(date -u -d '3 hours ago' +%Y-%m-%dT%H:%M:%SZ)"
TS_OK="$(date -u -d '2 hours ago' +%Y-%m-%dT%H:%M:%SZ)"

# (1) three failed runs, each writing its pair of lines: six lines, three runs.
{
  for ts in "$TS_A" "$TS_B" "$TS_C"; do
    printf 'EVENT ts=%s event=backup_failed detail=stub\n' "$ts"
    printf 'EVENT ts=%s event=backup_failed detail=stub\n' "$ts"
  done
} > "$LOG_THREE"

# (2) two runs before the last success, one after it.
{
  printf 'EVENT ts=%s event=backup_failed detail=stub\n' "$TS_A"
  printf 'EVENT ts=%s event=backup_failed detail=stub\n' "$TS_A"
  printf 'EVENT ts=%s event=backup_success detail=stub\n' "$TS_OK"
  printf 'EVENT ts=%s event=backup_failed detail=stub\n' "$TS_B"
  printf 'EVENT ts=%s event=backup_failed detail=stub\n' "$TS_B"
} > "$LOG_RESET"

# (3) baseline: a log with no success and NO failures. The only difference from
# the three-run log is the failure count itself, so any other check that fires
# on this stub host fires in both runs.
printf 'EVENT ts=%s event=retention_applied detail=stub\n' "$TS_OK" > "$LOG_CLEAN"

# (4) two check_failed runs, two lines each.
{
  for ts in "$TS_A" "$TS_B"; do
    printf 'EVENT ts=%s event=check_failed detail=stub\n' "$ts"
    printf 'EVENT ts=%s event=check_failed detail=stub\n' "$ts"
  done
} > "$LOG_CHECK"

summary_count() { # <outfile> <passed|warning|failure>
  sed -n "s/.*[^0-9]\\([0-9][0-9]*\\) $2(s).*/\\1/p" "$1" | tail -1
}

# run_doctor <tag> <backup log>
# Sets RC, OUT, PASSED, WARNED, FAILED. EXTRA_ENV holds extra K=V settings (the
# bootstrap-layout cases), DOCTOR_FLAGS the doctor.sh arguments.
EXTRA_ENV=(HAVEN_FIXTURE=1)
DOCTOR_FLAGS=(--no-cloud)
run_doctor() {
  local tag="$1" log="$2"
  OUT="$WORK/out.$tag"
  (
    cd "$APPD" || exit 1
    PATH="$BIN:$PATH" HOME="$WORK/home" SHELL=/bin/bash USER=fixture \
    REAL_JQ="$REAL_JQ" BRIDGE_IP="$BRIDGE_IP" \
    HAVEN_APP_DIR="$APPD" HAVEN_ENV_FILE="$APPD/.env" \
    HAVEN_DATA_DIR="$APPD" HAVEN_LOG_DIR="$APPD" HAVEN_WORK_DIR="$APPD" \
    HAVEN_HERMES_DATA_DIR="$APPD/hermes_data" \
    HAVEN_BACKUP_CRED_DIR="$CRED" BACKUP_LOG="$log" \
    env "${EXTRA_ENV[@]}" \
    timeout 120 bash "$APPD/doctor.sh" "${DOCTOR_FLAGS[@]}"
  ) > "$OUT" 2>&1
  RC=$?
  PASSED="$(summary_count "$OUT" passed)"; PASSED="${PASSED:-0}"
  WARNED="$(summary_count "$OUT" warning)"; WARNED="${WARNED:-0}"
  FAILED="$(summary_count "$OUT" failure)"; FAILED="${FAILED:-0}"
}

echo "== Running doctor.sh backup-count tests =="

# --- (3) baseline: a clean log, so the count is zero -----------------------
run_doctor clean "$LOG_CLEAN"
BASE_RC=$RC; BASE_WARNED=$WARNED; BASE_FAILED=$FAILED
if grep -q "backup failure(s) since the last successful backup" "$OUT"; then
  fail "clean: a baseline log with no backup_failed line produced a failure warning"
else
  pass "clean: no failure warning from a baseline with no failed run"
fi
if grep -q "No successful backup recorded yet" "$OUT"; then
  pass "clean: the baseline reaches the count site (no success recorded)"
else
  fail "clean: the baseline never reached the count site"
fi

# --- (1) three failed runs (six lines) -> three failures -------------------
run_doctor three "$LOG_THREE"
if grep -q "3 backup failure(s) since the last successful backup" "$OUT"; then
  pass "three runs: the warn counts DISTINCT runs (3), not lines (6)"
else
  fail "three runs: no warn naming 3 backup failure(s)"
fi
if grep -q "6 backup failure(s) since the last successful backup" "$OUT"; then
  fail "three runs: the warn counted lines (6) instead of runs"
else
  pass "three runs: the warn never reports the line count (6)"
fi
if [[ "$WARNED" == "$((BASE_WARNED + 1))" ]]; then
  pass "three runs: exactly one extra warning over the baseline"
else
  fail "three runs: warnings ${WARNED}, baseline ${BASE_WARNED} (want exactly one more)"
fi
if [[ "$FAILED" == "$BASE_FAILED" ]]; then
  pass "three runs: no new failures in the summary"
else
  fail "three runs: summary failures ${FAILED}, baseline ${BASE_FAILED}"
fi
if [[ "$RC" == "$BASE_RC" ]]; then
  pass "three runs: exit code ${RC} equals the baseline (the count moves nothing)"
else
  fail "three runs: exit code ${RC} differs from the baseline (${BASE_RC})"
fi

# --- (2) the last success resets the count --------------------------------
run_doctor reset "$LOG_RESET"
if grep -q "1 backup failure(s) since the last successful backup" "$OUT"; then
  pass "reset: only the runs after the last success are counted (1)"
else
  fail "reset: no warn naming 1 backup failure(s) after the last success"
fi
if grep -q "2 backup failure(s) since the last successful backup" "$OUT"; then
  fail "reset: the count was not reset by the last event=backup_success"
else
  pass "reset: the earlier runs are not carried past the last success"
fi

# --- (4) check_failed lines count the same way ----------------------------
run_doctor check "$LOG_CHECK"
if grep -q "2 backup failure(s) since the last successful backup" "$OUT"; then
  pass "check: two check_failed runs (four lines) count as 2, not 4"
else
  fail "check: no warn naming 2 backup failure(s) for the check_failed runs"
fi
if grep -q "4 backup failure(s) since the last successful backup" "$OUT"; then
  fail "check: the warn counted lines (4) instead of runs"
else
  pass "check: the warn never reports the line count (4)"
fi

# --- (5) the last backup-removal result (#507) -----------------------------
# doctor.sh reads ${HAVEN_WORK_DIR}/forget-result (fixed format, no secrets).
printf 'time=%s exit=0\npersona=alpha status=removed reason=rewrite_and_prune_ok\n' "$TS_OK" > "$APPD/forget-result"
run_doctor forget-ok "$LOG_CLEAN"
if grep -q "Last backup removal (${TS_OK}): 1 removed, 0 blocked by Object Lock, 0 busy, 0 failed" "$OUT"; then
  pass "forget: a removed result is shown"
else
  fail "forget: no removed result line"
fi
printf 'time=%s exit=4\npersona=alpha status=blocked_object_lock reason=delete_denied_rewrite\n' "$TS_OK" > "$APPD/forget-result"
run_doctor forget-blocked "$LOG_CLEAN"
if grep -q "Last backup removal (${TS_OK}): 0 removed, 1 blocked by Object Lock" "$OUT" &&
   grep -q "stays in R2 until its Object Lock expires" "$OUT" && [[ "$WARNED" == "$((BASE_WARNED + 1))" ]]; then
  pass "forget: an Object Lock block is a warning that names the manual steps"
else
  fail "forget: Object Lock block not reported as one warning"
fi
rm -f "$APPD/forget-result"
run_doctor forget-none "$LOG_CLEAN"
if grep -q "Last backup removal" "$OUT"; then
  fail "forget: a result line appeared with no result file"
else
  pass "forget: nothing shown when no removal was ever requested"
fi

# --- (6) the weekly restore test result (#523) -------------------------------
# doctor.sh reads ${HAVEN_WORK_DIR}/restore-test-result (fixed format, no secrets).
RTF="$APPD/restore-test-result"
write_rt() { # <time> <status> <reason> <removed>
  printf 'time=%s exit=0 status=%s reason=%s\nsnapshot=abcd1234 databases_checked=3 databases_passed=3 persona_paths=7 scratch_removed=%s\n' "$1" "$2" "$3" "$4" > "$RTF"
}
rm -f "$RTF"
run_doctor rt-none "$LOG_CLEAN"
if grep -q "weekly restore test" "$OUT"; then
  fail "restore test: a line appeared with no result file"
else
  pass "restore test: nothing shown before the first weekly run"
fi
write_rt "$TS_OK" success ok yes
run_doctor rt-ok "$LOG_CLEAN"
if grep -q "Last weekly restore test (${TS_OK}: success, 3/3 database(s) passed, scratch removed: yes)" "$OUT" &&
   [[ "$WARNED" == "$BASE_WARNED" && "$FAILED" == "$BASE_FAILED" ]]; then
  pass "restore test: a recent success is a pass with no new warning or failure"
else
  fail "restore test: recent success not reported as a clean pass"
fi
TS_OLD="$(date -u -d '9 days ago' +%Y-%m-%dT%H:%M:%SZ)"
write_rt "$TS_OLD" success ok yes
run_doctor rt-old "$LOG_CLEAN"
if grep -q "Last weekly restore test is older than 8 days" "$OUT" && [[ "$WARNED" == "$((BASE_WARNED + 1))" && "$FAILED" == "$BASE_FAILED" ]]; then
  pass "restore test: a result older than 8 days is one warning"
else
  fail "restore test: stale result not reported as one warning"
fi
write_rt "$TS_OK" failed integrity_failed yes
run_doctor rt-failed "$LOG_CLEAN"
if grep -q "Last weekly restore test FAILED (.*reason: integrity_failed)" "$OUT" && [[ "$WARNED" == "$((BASE_WARNED + 1))" && "$FAILED" == "$BASE_FAILED" ]]; then
  pass "restore test: a failed result is one warning naming the reason"
else
  fail "restore test: failed result not reported as one warning"
fi
write_rt "$TS_OK" success ok no
run_doctor rt-dirty "$LOG_CLEAN"
if grep -q "did not remove its scratch copy" "$OUT" && [[ "$FAILED" == "$((BASE_FAILED + 1))" ]]; then
  pass "restore test: a result whose scratch was not removed is a failure"
else
  fail "restore test: unremoved scratch copy not reported as a failure"
fi
write_rt "$TS_OK" success ok yes
mkdir -p "$APPD/.restore-test-ABC123"
run_doctor rt-leftover "$LOG_CLEAN"
if grep -q "restore-test scratch copy is still on disk" "$OUT" && [[ "$FAILED" == "$((BASE_FAILED + 1))" ]]; then
  pass "restore test: a leftover scratch directory is a failure"
else
  fail "restore test: leftover scratch directory not reported as a failure"
fi
rmdir "$APPD/.restore-test-ABC123"

# --- #667: the encrypted validation scratch -----------------------------------
write_scratch_rt() { # <encrypted> <erased>
  write_rt "$TS_OK" success ok yes
  sed -i "2s/\$/ scratch_encrypted=$1 scratch_erased=$2/" "$RTF"
}
write_scratch_rt yes yes
run_doctor vs-erased "$LOG_CLEAN"
if [[ "$WARNED" == "$BASE_WARNED" && "$FAILED" == "$BASE_FAILED" ]]; then
  pass "scratch: an erased result is a clean pass"
else
  fail "scratch: an erased result was reported"
fi
write_scratch_rt yes no
run_doctor vs-not-erased "$LOG_CLEAN"
if grep -q "did not confirm its scratch key was destroyed" "$OUT" && [[ "$FAILED" == "$((BASE_FAILED + 1))" ]]; then
  pass "scratch: an unconfirmed erasure is a failure"
else
  fail "scratch: an unconfirmed erasure was not a failure"
fi
rm -f "$RTF"
VSC="$WORK/control"; mkdir -p "$VSC" "$WORK/cache"
VS_ENV=(HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_BACKUP_CONTROL_DIR="$VSC" RESTIC_CACHE_DIR="$WORK/cache")
vs_doctor() { EXTRA_ENV=("${VS_ENV[@]}"); run_doctor "$1" "$LOG_CLEAN"; EXTRA_ENV=(HAVEN_FIXTURE=1); }
vs_doctor vs-clean
CLEAN_WARNED="$WARNED"; CLEAN_FAILED="$FAILED"
: > "$VSC/validation"
vs_doctor vs-record
if grep -q "validation scratch key outlived its run" "$OUT" && [[ "$FAILED" == "$((CLEAN_FAILED + 1))" ]]; then
  pass "scratch: a key that outlives its run is a failure"
else
  fail "scratch: an outliving key was not a failure"
fi
rm -f "$VSC/validation"
mkdir "$APPD/.validation"
vs_doctor vs-left
if grep -q "validation scratch directory is left over" "$OUT" &&
   [[ "$FAILED" == "$((CLEAN_FAILED + 1))" || "$WARNED" == "$((CLEAN_WARNED + 1))" ]]; then
  pass "scratch: a leftover directory is reported"
else
  fail "scratch: a leftover directory was not reported"
fi
rmdir "$APPD/.validation"
mkdir -p "$WORK/cache/restic-check-cache-1"
vs_doctor vs-cache
if grep -q "restic check cache is left over" "$OUT" && [[ "$WARNED" == "$((CLEAN_WARNED + 1))" && "$FAILED" == "$CLEAN_FAILED" ]]; then
  pass "scratch: a leftover check cache is one warning"
else
  fail "scratch: a leftover check cache was not one warning"
fi
rm -rf "$WORK/cache"

# --- (7) #560: the bootstrap layout --------------------------------------------
# Bootstrap sets HAVEN_WORK_DIR=/var/lib/haven/work, but the system units write
# restore-test-result, forget-result and the scratch copy to StateDirectory
# (/var/lib/haven-backup). doctor.sh must read the units' directory in system mode.
UNIT_STATE="$WORK/var-lib-haven-backup"
BOOT_WORK="$WORK/var-lib-haven-work"
mkdir -p "$UNIT_STATE" "$BOOT_WORK"
BOOT_ENV=(HAVEN_BACKUP_MODE=system HAVEN_WORK_DIR="$BOOT_WORK" HAVEN_BACKUP_STATE_DIR="$UNIT_STATE")
boot_doctor() { # <tag> <log>
  EXTRA_ENV=("${BOOT_ENV[@]}")
  run_doctor "$1" "$2"
  EXTRA_ENV=(HAVEN_FIXTURE=1)
}
# HAVEN_WORK_DIR in run_doctor is set before EXTRA_ENV, so the bootstrap value wins.
printf 'time=%s exit=1 status=failed reason=integrity_failed\nsnapshot=abcd1234 databases_checked=3 databases_passed=2 persona_paths=7 scratch_removed=yes\n' "$TS_OK" > "$UNIT_STATE/restore-test-result"
boot_doctor boot-failed "$LOG_CLEAN"
if grep -q "Last weekly restore test FAILED (.*reason: integrity_failed)" "$OUT"; then
  pass "bootstrap layout: a failed restore test in the units' directory is reported"
else
  fail "bootstrap layout: the failed restore test in the units' directory was not read"
fi
rm -f "$UNIT_STATE/restore-test-result"
mkdir -p "$UNIT_STATE/.restore-test-LEFTOVER"
boot_doctor boot-leftover "$LOG_CLEAN"
if grep -q "restore-test scratch copy is still on disk" "$OUT"; then
  pass "bootstrap layout: a leftover scratch copy in the units' directory is a failure"
else
  fail "bootstrap layout: the leftover scratch copy in the units' directory was not found"
fi
if grep -q "1 test scratch candidate(s)" "$OUT"; then
  pass "bootstrap layout: the retained-restore count uses the units' directory"
else
  fail "bootstrap layout: the retained-restore count missed the units' directory"
fi
rmdir "$UNIT_STATE/.restore-test-LEFTOVER"
printf 'time=%s exit=0\npersona=alpha status=blocked_object_lock reason=delete_denied_rewrite\n' "$TS_OK" > "$UNIT_STATE/forget-result"
boot_doctor boot-forget "$LOG_CLEAN"
if grep -q "Last backup removal (${TS_OK}): 0 removed, 1 blocked by Object Lock" "$OUT"; then
  pass "bootstrap layout: the removal result in the units' directory is reported"
else
  fail "bootstrap layout: the removal result in the units' directory was not read"
fi
rm -f "$UNIT_STATE/forget-result"
# Files left in the old work directory are not what the units write: ignored.
printf 'time=%s exit=1 status=failed reason=stale_location\nsnapshot=x databases_checked=1 databases_passed=0 persona_paths=0 scratch_removed=yes\n' "$TS_OK" > "$BOOT_WORK/restore-test-result"
boot_doctor boot-work-dir "$LOG_CLEAN"
if grep -q "stale_location" "$OUT"; then
  fail "bootstrap layout: doctor still reads HAVEN_WORK_DIR in system mode"
else
  pass "bootstrap layout: HAVEN_WORK_DIR is not read in system mode"
fi
rm -f "$BOOT_WORK/restore-test-result"
# User mode keeps HAVEN_WORK_DIR (existing behaviour, same directory for both).

# --- (8) no result yet, and the timers ------------------------------------------
boot_doctor boot-none "$LOG_CLEAN"
if grep -q "No weekly restore test result yet" "$OUT"; then
  pass "no result: system mode says there is no weekly restore test result yet"
else
  fail "no result: no 'No weekly restore test result yet' line"
fi
if grep -q "weekly restore-test timer is not active" "$OUT" && grep -q "integrity-check timer is not active" "$OUT"; then
  pass "no result: inactive restore-test and integrity-check timers are warnings"
else
  fail "no result: inactive timers are not reported"
fi
ACTIVE_BIN="$WORK/bin-active"; mkdir -p "$ACTIVE_BIN"
cat > "$ACTIVE_BIN/systemctl" <<'SYSCTL'
#!/usr/bin/env bash
case " $* " in *" is-active "*) exit 0 ;; esac
exit 1
SYSCTL
chmod +x "$ACTIVE_BIN/systemctl"
EXTRA_ENV=("${BOOT_ENV[@]}" "PATH=$ACTIVE_BIN:$BIN:$PATH")
run_doctor boot-active "$LOG_CLEAN"; EXTRA_ENV=(HAVEN_FIXTURE=1)
if grep -q "Weekly restore-test timer active" "$OUT" && grep -q "Integrity-check timer active" "$OUT"; then
  pass "timers: active timers pass"
else
  fail "timers: active timers were not reported as passing"
fi
if grep -q "timer is not active" "$OUT"; then
  fail "timers: an active timer was still warned about"
else
  pass "timers: no warning when both timers are active"
fi

# --- (9) the integrity check outlives the next backup_success --------------------
LOG_CHKFAIL="$WORK/chkfail.log"
{
  printf 'EVENT ts=%s event=check_failed severity=critical\n' "$TS_A"
  printf 'EVENT ts=%s event=backup_success detail=stub\n' "$TS_OK"
} > "$LOG_CHKFAIL"
run_doctor chk-failed "$LOG_CHKFAIL"
if grep -q "The last repository integrity check FAILED" "$OUT"; then
  pass "integrity: a later backup_success does not clear a failed check"
else
  fail "integrity: the failed check was cleared by a later backup_success"
fi
{
  printf 'EVENT ts=%s event=check_failed severity=critical\n' "$TS_A"
  printf 'EVENT ts=%s event=check_success subset=5%%\n' "$TS_B"
  printf 'EVENT ts=%s event=backup_success detail=stub\n' "$TS_OK"
} > "$LOG_CHKFAIL"
run_doctor chk-ok "$LOG_CHKFAIL"
if grep -q "integrity check FAILED" "$OUT"; then
  fail "integrity: a later check_success did not clear the warning"
else
  pass "integrity: a later check_success clears the warning"
fi
run_doctor chk-none "$LOG_CLEAN"
if grep -q "No integrity check result recorded yet" "$OUT"; then
  pass "integrity: no result yet is said"
else
  fail "integrity: no 'no result yet' line"
fi

# --- (10) retention -----------------------------------------------------------------
LOG_RET="$WORK/ret.log"
{
  printf 'EVENT ts=%s event=backup_success detail=stub\n' "$TS_A"
  printf 'EVENT ts=%s event=retention_failed severity=medium\n' "$TS_A"
} > "$LOG_RET"
run_doctor ret-failed "$LOG_RET"
if grep -q "last backup retention step FAILED" "$OUT"; then
  pass "retention: a failed last retention event is a warning"
else
  fail "retention: a failed retention event was not reported"
fi
printf 'EVENT ts=%s event=retention_applied daily=7\n' "$TS_OK" >> "$LOG_RET"
run_doctor ret-ok "$LOG_RET"
if grep -q "retention step FAILED" "$OUT"; then
  fail "retention: a later retention_applied did not clear the warning"
else
  pass "retention: a later retention_applied clears the warning"
fi

# --- (11) the repository probe needs a recent complete snapshot ---------------------
RESTIC_BIN="$WORK/bin-restic"; mkdir -p "$RESTIC_BIN"
RESTIC_ARGS="$WORK/restic.args"
cat > "$RESTIC_BIN/restic" <<'RESTIC'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$RESTIC_ARGS"
[[ "${RESTIC_FAIL:-0}" != 1 ]] || exit 1
[[ -n "${RESTIC_PASSWORD_FILE:-}" ]] || exit 1
printf '%s' "${RESTIC_JSON:-[]}"
RESTIC
chmod +x "$RESTIC_BIN/restic"
cloud_doctor() { # <tag> <json> [fail]
  : > "$RESTIC_ARGS"
  EXTRA_ENV=("PATH=$RESTIC_BIN:$BIN:$PATH" "RESTIC_ARGS=$RESTIC_ARGS" "RESTIC_JSON=$2" "RESTIC_FAIL=${3:-0}")
  DOCTOR_FLAGS=()
  run_doctor "$1" "$LOG_CLEAN"
  DOCTOR_FLAGS=(--no-cloud)
  EXTRA_ENV=(HAVEN_FIXTURE=1)
}
snap_json() { printf '[{"time":"%s.123456789+00:00","tags":["haven","complete:true"]}]' "$1"; }
cloud_doctor repo-empty '[]'
if grep -q "reachable, but it holds no complete snapshot" "$OUT" && ! grep -q "Backup repository reachable;" "$OUT"; then
  pass "repository: an empty repository is no longer a pass"
else
  fail "repository: an empty repository still passes the probe"
fi
cloud_doctor repo-recent "$(snap_json "$(date -u -d '5 hours ago' +%Y-%m-%dT%H:%M:%S)")"
if grep -q "Backup repository reachable; newest complete snapshot 5h old" "$OUT"; then
  pass "repository: a recent complete snapshot passes"
else
  fail "repository: a recent complete snapshot did not pass"
fi
cloud_doctor repo-old "$(snap_json "$(date -u -d '40 hours ago' +%Y-%m-%dT%H:%M:%S)")"
if grep -q "newest complete snapshot is 40h old" "$OUT" && [[ "$FAILED" == "$BASE_FAILED" ]]; then
  pass "repository: a snapshot older than 36 hours is a warning, never a failure"
else
  fail "repository: an old snapshot was not a plain warning"
fi
cloud_doctor repo-down '[]' 1
if grep -q "Could not reach the backup repository" "$OUT"; then
  pass "repository: an unreachable repository keeps the generic warning"
else
  fail "repository: an unreachable repository lost its warning"
fi
if grep -q -- '--json --tag haven,complete:true' "$RESTIC_ARGS" && ! grep -q -- '--last' "$RESTIC_ARGS"; then
  pass "repository: the probe asks for complete snapshots and no longer uses --last"
else
  fail "repository: unexpected restic arguments: $(cat "$RESTIC_ARGS")"
fi

# --- (12) #561: encrypted backup staging -----------------------------------------
# A leftover staging directory with no backup unit active, and a plain one on a
# host with persona encryption on, are warnings (never failures). systemctl and
# lsattr are stubs: the unit states come from ST_STATE, the directory's flags
# from ST_FLAGS ("E" = encrypted).
ST_BIN="$WORK/bin-staging"; mkdir -p "$ST_BIN"
cat > "$ST_BIN/systemctl" <<'SYSCTL'
#!/usr/bin/env bash
case " $* " in
  *" show "*haven-backup-cleanup.service*) [[ -z "${ST_CLEANUP_STATE:-}" ]] || { printf '%s\n' "$ST_CLEANUP_STATE"; exit 0; } ;;&
  *" show "*) [[ -n "${ST_STATE:-}" ]] || exit 1; printf '%s\n' "$ST_STATE"; exit 0 ;;
  *" is-active "*) exit 0 ;;
esac
exit 1
SYSCTL
cat > "$ST_BIN/lsattr" <<'LSATTR'
#!/usr/bin/env bash
printf '%s %s\n' "${ST_FLAGS:--------------e-------}" "${*: -1}"
LSATTR
chmod +x "$ST_BIN/systemctl" "$ST_BIN/lsattr"
ST_MARKER="$WORK/persona-encryption"
staging_doctor() { # <tag> <unit state or empty> <flags> <marker yes|no>
  rm -f "$ST_MARKER"; [[ "$4" == yes ]] && printf 'on\n' > "$ST_MARKER"
  EXTRA_ENV=("${BOOT_ENV[@]}" "PATH=$ST_BIN:$BIN:$PATH" "ST_STATE=$2" "ST_FLAGS=$3"
             HAVEN_PERSONA_ENCRYPTION_TEST=1 "HAVEN_PERSONA_ENCRYPTION=$ST_MARKER")
  run_doctor "$1" "$LOG_CLEAN"; EXTRA_ENV=(HAVEN_FIXTURE=1)
}
ENC_FLAGS='--------------E-------'
rm -rf "$UNIT_STATE/.backup-staging"
staging_doctor st-none inactive "$ENC_FLAGS" yes
ST_BASE_WARNED=$WARNED; ST_BASE_FAILED=$FAILED
if ! grep -q "backup staging directory" "$OUT"; then
  pass "staging: no staging directory, nothing said"
else
  fail "staging: a missing staging directory was reported"
fi
mkdir -p "$UNIT_STATE/.backup-staging"
staging_doctor st-left inactive "$ENC_FLAGS" yes
if grep -q "A backup staging directory is left over and no backup unit is active" "$OUT" &&
   [[ "$WARNED" == "$((ST_BASE_WARNED + 1))" && "$FAILED" == "$ST_BASE_FAILED" ]]; then
  pass "staging: an encrypted leftover with no unit active is one warning"
else
  fail "staging: leftover not reported as one warning (warned $WARNED, base $ST_BASE_WARNED)"
fi
staging_doctor st-failed failed "$ENC_FLAGS" yes
if grep -q "left over and no backup unit is active" "$OUT"; then
  pass "staging: failed units count as not active"
else
  fail "staging: failed units were treated as active"
fi
for busy in active activating deactivating; do
  staging_doctor "st-$busy" "$busy" "$ENC_FLAGS" yes
  if ! grep -q "backup staging directory" "$OUT" && [[ "$WARNED" == "$ST_BASE_WARNED" ]]; then
    pass "staging: a $busy backup unit is not a leftover (an upload may be retrying)"
  else
    fail "staging: a $busy backup unit was reported as a leftover"
  fi
done
staging_doctor st-unknown "" "$ENC_FLAGS" yes
if ! grep -q "backup staging directory" "$OUT"; then
  pass "staging: an unreadable unit state is not reported as a leftover"
else
  fail "staging: an unreadable unit state was reported as a leftover"
fi
staging_doctor st-plain active "" yes
if grep -q "staging directory is not encrypted although persona encryption is on" "$OUT" &&
   [[ "$FAILED" == "$ST_BASE_FAILED" ]]; then
  pass "staging: an unencrypted directory on a host with encryption on is a warning, even mid-run"
else
  fail "staging: unencrypted staging on an encrypted host was not a warning"
fi
staging_doctor st-plain-off inactive "" no
if ! grep -q "not encrypted although persona encryption is on" "$OUT" && grep -q "left over and no backup unit" "$OUT"; then
  pass "staging: without the encryption marker only the leftover is reported"
else
  fail "staging: unencrypted staging on a host without encryption was misreported"
fi
rm -rf "$UNIT_STATE/.backup-staging"

# --- (13) #575: a failed cleanup unit, or a key record that outlives its run ------
# The staging directory is gone in both cases (the upload unit removes it), so the
# directory check above is silent. ST_CLEANUP_STATE sets only the cleanup unit.
ST_CTRL="$WORK/control-575"; rm -rf "$ST_CTRL"; mkdir -p "$ST_CTRL"
cleanup_doctor() { # <tag> <cleanup state> <other state>
  rm -f "$ST_MARKER"; printf 'on\n' > "$ST_MARKER"
  EXTRA_ENV=("${BOOT_ENV[@]}" "PATH=$ST_BIN:$BIN:$PATH" "ST_STATE=$3" "ST_CLEANUP_STATE=$2"
             HAVEN_PERSONA_ENCRYPTION_TEST=1 "HAVEN_PERSONA_ENCRYPTION=$ST_MARKER"
             "HAVEN_BACKUP_CONTROL_DIR=$ST_CTRL")
  run_doctor "$1" "$LOG_CLEAN"; EXTRA_ENV=(HAVEN_FIXTURE=1)
}
cleanup_doctor cl-ok inactive inactive
CL_BASE_WARNED=$WARNED; CL_BASE_FAILED=$FAILED
if ! grep -q "haven-backup-cleanup.service failed\|key record outlives" "$OUT"; then
  pass "cleanup: an idle cleanup unit and no record say nothing"
else
  fail "cleanup: a healthy cleanup unit was reported"
fi
cleanup_doctor cl-failed failed inactive
if grep -q "haven-backup-cleanup.service failed" "$OUT" &&
   [[ "$WARNED" == "$((CL_BASE_WARNED + 1))" && "$FAILED" == "$CL_BASE_FAILED" ]]; then
  pass "cleanup: a failed cleanup unit is one warning (no staging directory needed)"
else
  fail "cleanup: a failed cleanup unit was not one warning (warned $WARNED, base $CL_BASE_WARNED)"
fi
printf 'haven-backup-staging v1 513ddecbf1dbef2298aef335fcea3267\n' > "$ST_CTRL/staging"
cleanup_doctor cl-record inactive inactive
if grep -q "key record outlives its run" "$OUT" && [[ "$WARNED" == "$((CL_BASE_WARNED + 1))" ]]; then
  pass "cleanup: a record with no backup unit active is one warning"
else
  fail "cleanup: a leftover record was not one warning (warned $WARNED, base $CL_BASE_WARNED)"
fi
cleanup_doctor cl-both failed inactive
if [[ "$WARNED" == "$((CL_BASE_WARNED + 1))" ]]; then
  pass "cleanup: a failed unit with a record is still one warning"
else
  fail "cleanup: a failed unit with a record warned $((WARNED - CL_BASE_WARNED)) times"
fi
cleanup_doctor cl-busy inactive active
if ! grep -q "key record outlives" "$OUT"; then
  pass "cleanup: a record during an active backup is normal"
else
  fail "cleanup: a record during an active backup was reported"
fi
rm -rf "$ST_CTRL"

echo "---"
if (( FAILURES != 0 )); then
  echo "FAILURES: ${FAILURES}" >&2
  exit 1
fi
echo "All backup-count assertions passed (${PASS})."
exit 0
