#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-status-backup-log-env.sh
# PURPOSE (plain English):
#   Offline fixture test for the BACKUP_LOG line in install.sh's STEP 8 .env
#   template. No root, no Docker, no network: every host command install.sh
#   probes is stubbed on PATH, and the whole run is pointed at a scratch
#   app/data/log tree with --no-start so install.sh writes the env file and
#   stops before touching Docker.
#
#   WHY THIS EXISTS: docker-compose.yml now builds the status service's
#   read-only backup-log mount from ${BACKUP_LOG:?...}, so the mount source is
#   whatever scripts/lib/haven-env.sh resolved. docker-compose.yml used to
#   mount ${HAVEN_LOG_DIR}/backup.log unconditionally, which in SYSTEM mode
#   is a file nothing writes: the units append to their LogsDirectory=
#   (/var/log/haven-backup/backup.log). The status page therefore said
#   "no successful backup recorded" forever on a host whose backups worked.
#   STEP 8 now writes the RESOLVED value
#     BACKUP_LOG=${BACKUP_LOG}
#   so the reader (status container) and the writer (units or backup.sh) name
#   one path, and an owner override survives every reinstall.
#
# CASES:
#   (a) user mode, unset     -> <log dir>/backup.log is written, i.e. exactly
#                               the path the old compose expression rendered
#   (b) system mode, unset   -> /var/log/haven-backup/backup.log is written
#   (c) system mode, owner-set value in the stack env file -> preserved
#                               byte-for-byte, and again on a second run
#   (d) user mode, owner-set value -> preserved byte-for-byte
#
#   Against an install.sh without the template line the key is absent from the
#   written .env, so every case fails.
#
# USAGE:
#   bash scripts/test-status-backup-log-env.sh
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
for t in mktemp stat grep; do
  command -v "$t" >/dev/null 2>&1 || { echo "error: $t is required" >&2; exit 2; }
done

SYSTEM_LOG="/var/log/haven-backup/backup.log"
OVER="$(mktemp -d)/owner-backup.log"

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
APP="$WORK/app"
BIN="$WORK/bin"
mkdir -p "$APP/scripts/lib" "$BIN" "$WORK/data" "$WORK/log" "$WORK/work" \
         "$WORK/ws" "$WORK/repos" "$WORK/ohstate" "$WORK/conf" "$WORK/restic" \
         "$WORK/etc/haven" "$WORK/ws/.git/info"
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
printf '#!/usr/bin/env bash\nexit 0\n' > "$APP/scripts/setup-agent-workspace.sh"
chmod +x "$APP/scripts/"*.sh

LAYOUT="$WORK/etc/haven/haven.env"
STACK="$WORK/etc/haven/stack.env"
write_layout() { # mode [extra KEY=VALUE lines...]
  local mode="$1"; shift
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
    printf 'HAVEN_BACKUP_MODE=%s\n' "$mode"
    printf 'BACKUP_CONTAINER_CONTROL=external\n'
    printf 'HAVEN_UID=1000\n'
    printf 'HAVEN_GID=1000\n'
    local line
    for line in "$@"; do printf '%s\n' "$line"; done
  } > "$LAYOUT"
  chmod 644 "$LAYOUT"
}

# --- stubs -------------------------------------------------------------------
for d in docker git jq openssl sqlite3 rsync tailscale hostname nproc \
         loginctl setfacl apt-get sudo restic; do
  # shellcheck disable=SC2016  # $0 must expand inside the generated stub
  printf '#!/usr/bin/env bash\nprintf "%%s stub\\n" "$0"\nexit 0\n' > "$BIN/$d"
done
# id: the uid/gid the fixture reports. ID_STUB_UID=0 makes install.sh take its
# root-only code paths (STEP 7's ownership repair) without needing root.
# shellcheck disable=SC2016  # $@ must expand inside the generated stub
printf '%s\n' '#!/usr/bin/env bash' \
  'if [[ "${1:-}" == "-u" ]]; then printf "%s\\n" "${ID_STUB_UID:-1000}"; exit 0; fi' \
  'if [[ "${1:-}" == "-g" ]]; then printf "1000\\n"; exit 0; fi' \
  'exec /usr/bin/id "$@"' > "$BIN/id"
# chown: record the argv and do nothing. CI is not root, and the point of the
# STEP 7 case is the MODE the installer sets, not a real ownership change.
# shellcheck disable=SC2016  # $* must expand inside the generated stub
printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$*" >> "${CHOWN_LOG:-/dev/null}"\nexit 0\n' > "$BIN/chown"
printf '#!/usr/bin/env bash\nexit 0\n' > "$BIN/sleep"
# getent: resolves the docker group AND the backup account's group BY NAME, so a
# case can prove the installer looks the backup gid up rather than reusing 999.
cat > "$BIN/getent" <<'EOF'
#!/usr/bin/env bash
case "${1:-}" in
  group)
    case "${2:-}" in
      haven-backup) printf 'haven-backup:x:%s:\n' "${GETENT_BACKUP_GID-982}" ;;
      docker)           printf 'docker:x:999:\n' ;;
      *) exit 2 ;;
    esac
    ;;
  hosts) printf '[IP_ADDRESS] %s\n' "${2:-}" ;;
esac
exit 0
EOF
cat > "$BIN/curl" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
chmod +x "$BIN"/*

run_install() { # log
  local log="$1" rc=0
  env -u HAVEN_APP_DIR -u HAVEN_DATA_DIR -u HAVEN_LOG_DIR \
      -u HAVEN_WORK_DIR -u HAVEN_STACK_ENV_FILE \
      -u OPENHANDS_WORKSPACE -u AGENT_REPOS_DIR -u OPENHANDS_STATE_DIR \
      -u BACKUP_CONF_DIR -u RESTIC_CACHE_DIR -u HAVEN_HERMES_HOME_DIR \
      -u HAVEN_BACKUP_MODE -u BACKUP_CONTAINER_CONTROL \
      -u HAVEN_UID -u HAVEN_GID -u HAVEN_LAYOUT_UID -u HAVEN_LAYOUT_GID \
      -u BACKUP_LOG -u BACKUP_GROUP_GID -u BACKUP_GROUP_GID_DEFAULT \
      ID_STUB_UID="${ID_STUB_UID:-1000}" CHOWN_LOG="${CHOWN_LOG:-/dev/null}" \
      GETENT_BACKUP_GID="${GETENT_BACKUP_GID-982}" \
      PATH="$BIN:$PATH" \
      HAVEN_ENV_FILE="$LAYOUT" \
      LOCAL_DOMAIN=example.test OPENROUTER_API_KEY=stub RUNPOD_API_KEY=stub \
      RUNPOD_POD_ID=stub RUNPOD_HOST=stub PI_HOST=stub \
      PEER_HOSTNAMES="none" \
      USER=fixture \
      bash "$APP/install.sh" --non-interactive --no-start >> "$log" 2>&1 || rc=$?
  return "$rc"
}

env_value() { # file key
  grep -E "^$2=" "$1" 2>/dev/null | head -n1 | cut -d= -f2-
}

LOG="$WORK/install.log"

# ---------------------------------------------------------------------------
echo "== (a) user mode writes <log dir>/backup.log, the old compose path =="
write_layout user
: > "$LOG"
rm -f "$STACK"
rc=0
run_install "$LOG" || rc=$?
check "install.sh exits 0 with --no-start" "0" "$rc"
check "the user-mode backup log path was written" \
      "$WORK/log/backup.log" "$(env_value "$STACK" BACKUP_LOG)"

# ---------------------------------------------------------------------------
echo
check "a deploy with Matrix off records it for the status page (#668)" \
      "off" "$(env_value "$STACK" HAVEN_MATRIX_STATUS)"
# Enabled without TLS: the next run must replace the value, not keep or add one.
mkdir -p "$WORK/matrix"; : > "$WORK/matrix/enabled"
rc=0
HAVEN_MATRIX_TEST=1 HAVEN_MATRIX_STATE="$WORK/matrix" run_install "$LOG" || rc=$?
check "install.sh exits 0 with Matrix left out" "0" "$rc"
check "a left-out deploy records left_out" \
      "left_out" "$(env_value "$STACK" HAVEN_MATRIX_STATUS)"
rc=0
run_install "$LOG" || rc=$?
check "the next run with Matrix off records off again, once" \
      "HAVEN_MATRIX_STATUS=off" "$(grep '^HAVEN_MATRIX_STATUS=' "$STACK")"

# ---------------------------------------------------------------------------
echo
echo "== (b) system mode writes the units' LogsDirectory= path =="
write_layout system
: > "$LOG"
rm -f "$STACK"
rc=0
run_install "$LOG" || rc=$?
check "install.sh exits 0 in system mode" "0" "$rc"
check "the system-mode backup log path was written" \
      "$SYSTEM_LOG" "$(env_value "$STACK" BACKUP_LOG)"

# ---------------------------------------------------------------------------
echo
echo "== (c) a system-mode owner override is preserved across reruns =="
: > "$LOG"
{
  printf 'BACKUP_LOG=%s\n' "$OVER"
} > "$STACK"
chmod 600 "$STACK"
rc=0
run_install "$LOG" || rc=$?
check "install.sh exits 0 with an override" "0" "$rc"
check "the owner override survived the rewrite" "$OVER" "$(env_value "$STACK" BACKUP_LOG)"
: > "$LOG"
rc=0
run_install "$LOG" || rc=$?
check "a second run exits 0" "0" "$rc"
check "the override is unchanged on the second run" "$OVER" "$(env_value "$STACK" BACKUP_LOG)"

# ---------------------------------------------------------------------------
echo
echo "== (d) a user-mode owner override is preserved byte-for-byte =="
write_layout user
: > "$LOG"
{
  printf 'BACKUP_LOG=%s\n' "$OVER"
} > "$STACK"
chmod 600 "$STACK"
rc=0
run_install "$LOG" || rc=$?
check "install.sh exits 0 with a user-mode override" "0" "$rc"
check "the user-mode override survived the rewrite" "$OVER" "$(env_value "$STACK" BACKUP_LOG)"

# ---------------------------------------------------------------------------
echo
echo "== (e) user mode: BACKUP_GROUP_GID is the container's own primary gid =="
# The user-mode log stays 0600, so the only supplementary gid that grants no new
# access is the primary gid the container already has (DOCKER_GID, written to
# the stack file as the `user:` gid).
write_layout user
: > "$LOG"
rm -f "$STACK"
rc=0
run_install "$LOG" || rc=$?
check "install.sh exits 0 in user mode" "0" "$rc"
check "user mode writes the primary gid (no new access)" \
      "$(env_value "$STACK" DOCKER_GID)" "$(env_value "$STACK" BACKUP_GROUP_GID)"

# ---------------------------------------------------------------------------
echo
echo "== (f) system mode: BACKUP_GROUP_GID is resolved BY NAME =="
# 982 is the backup group's gid in the getent stub and appears nowhere else, so
# a value of 999 (the docker gid install.sh already knows) fails this case.
write_layout system
: > "$LOG"
rm -f "$STACK"
rc=0
run_install "$LOG" || rc=$?
check "install.sh exits 0 in system mode" "0" "$rc"
check "system mode writes the haven-backup group's gid" \
      "982" "$(env_value "$STACK" BACKUP_GROUP_GID)"

# ---------------------------------------------------------------------------
echo
echo "== (g) system mode: an owner override is preserved byte-for-byte =="
: > "$LOG"
{ printf 'BACKUP_GROUP_GID=1234\n'; } > "$STACK"
chmod 600 "$STACK"
rc=0
run_install "$LOG" || rc=$?
check "install.sh exits 0 with a gid override" "0" "$rc"
check "the owner gid override survived the rewrite" \
      "1234" "$(env_value "$STACK" BACKUP_GROUP_GID)"
: > "$LOG"
rc=0
run_install "$LOG" || rc=$?
check "a second run exits 0" "0" "$rc"
check "the gid override is unchanged on the second run" \
      "1234" "$(env_value "$STACK" BACKUP_GROUP_GID)"

# ---------------------------------------------------------------------------
echo
echo "== (h) system mode: the group must exist, or the installer fails closed =="
write_layout system
: > "$LOG"
rm -f "$STACK"
rc=0
GETENT_BACKUP_GID="" run_install "$LOG" || rc=$?
check "a missing haven-backup group is fatal" "1" "$rc"
if grep -q 'haven-backup group does not exist' "$LOG"; then
  ok "the failure names the missing group"
else
  bad "the failure does not name the missing group"
fi

# ---------------------------------------------------------------------------
echo
echo "== (i) system mode STEP 7: an existing log is repaired to 0640 =="
# STEP 7 only repairs ownership/mode as root, so the id stub reports uid 0 and
# chown is stubbed (this harness must not need root). The MODE is real. The log
# is relocated into the scratch tree through BACKUP_LOG, exactly as an owner
# override would be, so nothing under /var/log is touched.
SYSLOG_DIR="$WORK/syslog"
mkdir -p "$SYSLOG_DIR"
SYSLOG="$SYSLOG_DIR/backup.log"
printf 'EVENT ts=x event=backup_success\n' > "$SYSLOG"
chmod 600 "$SYSLOG"
write_layout system "BACKUP_LOG=$SYSLOG"
: > "$LOG"
rm -f "$STACK"
CHOWN_LOG="$WORK/chown.argv"
: > "$CHOWN_LOG"
rc=0
ID_STUB_UID=0 CHOWN_LOG="$CHOWN_LOG" \
  run_install "$LOG" || rc=$?
check "install.sh exits 0 with root-like id" "0" "$rc"
check "STEP 7 leaves the system-mode log at 0640" "640" \
      "$(stat -c '%a' "$SYSLOG" 2>/dev/null || echo missing)"
if grep -q 'haven-backup:haven-backup' "$CHOWN_LOG"; then
  ok "STEP 7 keeps owner haven-backup:haven-backup"
else
  bad "STEP 7 did not chown to haven-backup:haven-backup"
fi

# Private transport provisioning is idempotent and never follows a symlink.
check "status verifier directory is private" "700" \
      "$(stat -c '%a' "$WORK/data/status-verifier")"
if grep -qxF "$(env_value "$STACK" STATUS_UID):$(env_value "$STACK" DOCKER_GID) $WORK/data/status-verifier" "$CHOWN_LOG"; then
  ok "root provisioning assigns the status numeric UID and primary GID"
else
  bad "private socket directory identity was not assigned"
fi
check "the Docker proxy directory is setgid and closed to others" "2750" \
      "$(stat -c '%a' "$WORK/data/docker-proxy")"

# ADR-0013: under userns-remap every id the status container uses is BASE + id.
BASE_FILE="$WORK/userns-base"
printf '165536\n' > "$BASE_FILE"; chmod 644 "$BASE_FILE"
cat > "$BIN/stat" <<EOF
#!/usr/bin/env bash
[[ "\$*" == "-c %u %g %a -- $BASE_FILE" ]] && { echo "0 0 644"; exit; }
exec /usr/bin/stat "\$@"
EOF
chmod +x "$BIN/stat"
: > "$CHOWN_LOG"
rc=0
HAVEN_USERNS_BASE_FILE="$BASE_FILE" ID_STUB_UID=0 CHOWN_LOG="$CHOWN_LOG" run_install "$LOG" || rc=$?
check "install.sh exits 0 with an offset" "0" "$rc"
su="$(( $(env_value "$STACK" STATUS_UID) + 165536 ))" dg="$(( $(env_value "$STACK" DOCKER_GID) + 165536 ))"
for line in "$su:$dg $WORK/data/status-verifier" "0:$dg $WORK/data/docker-proxy" \
            "haven-backup:$(( 982 + 165536 )) $SYSLOG"; do
  if grep -qxF "$line" "$CHOWN_LOG"; then ok "mapped ids: ${line%% *} on ${line##*/}"
  else bad "mapped ids: no chown $line"; fi
done
rm -f "$BASE_FILE" "$BIN/stat"
write_layout user
rm -f "$STACK"
mv "$WORK/data/status-verifier" "$WORK/data/saved-verifier"
ln -s saved-verifier "$WORK/data/status-verifier"
rc=0
run_install "$LOG" || rc=$?
check "symlink verifier directory is refused" "1" "$rc"
check "symlink target permissions remain private" "700" \
      "$(stat -c '%a' "$WORK/data/saved-verifier")"

# ---------------------------------------------------------------------------
echo
printf '%d passed, %d failed\n' "$PASS" "$FAIL"
(( FAIL == 0 ))
