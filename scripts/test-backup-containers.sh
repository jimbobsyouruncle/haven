#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-backup-containers.sh
# PURPOSE (plain English):
#   Offline tests for backup/backup-containers.sh, the ONE root helper that is
#   allowed to talk to Docker in system mode. They need no Docker, no network
#   and no root: a stub `docker` records the argv it is given, and a stub `id`
#   lets the root-only gate be exercised from an unprivileged test run.
#
# COVERED:
#   a) non-root -> exit 1 (root-only gate)
#   b) an unknown verb, and a verb plus an extra argument -> exit 2
#   c) pause    -> pauses exactly the fixed APP_CONTAINERS that are running,
#                  records only a complete pause, never stops/starts a container
#   d) unpause  -> is idempotent and succeeds (exit 0) when nothing was paused
#   e) the helper takes NO container name from its arguments: `pause open-webui`
#      is a usage error, not a pause of open-webui
#   f) host-info -> writes docker's version and the model list under the
#                   runtime dir only
#   g) it never issues `docker stop`, `docker start`, `docker kill` or
#      `docker rm` in any verb
#
# USAGE:
#   bash scripts/test-backup-containers.sh
#
# EXIT CODES:
#   0  every case passed
#   1  one or more cases failed
#   2  a required tool is missing
# ---------------------------------------------------------------------------
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_SRC="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
HELPER="$REPO_SRC/backup/backup-containers.sh"

if [[ ! -f "$HELPER" ]]; then
  echo "FATAL: cannot find $HELPER" >&2
  exit 2
fi
command -v mktemp >/dev/null 2>&1 || { echo "error: mktemp is required" >&2; exit 2; }

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

PASS=0; FAIL=0
ok()   { PASS=$(( PASS + 1 )); printf 'ok   %s\n' "$*"; }
bad()  { FAIL=$(( FAIL + 1 )); printf 'FAIL %s\n' "$*" >&2; }
assert() { local d="$1"; shift; if "$@"; then ok "$d"; else bad "$d"; fi; }

BIN="$WORK/bin"; mkdir -p "$BIN"
DOCKER_LOG="$WORK/docker.log"
RUN_DIR="$WORK/run"
export DOCKER_LOG

# Use a private stand-in for /run and the tester's UID/GID for the trusted owner
# and reader group. The production helper has a fixed path and no override.
mkdir -p "$WORK/backup"
ln -s "$REPO_SRC/scripts" "$WORK/scripts"
sed -e "s|^CONTROL_RUN_DIR=.*|CONTROL_RUN_DIR='$RUN_DIR'|" \
    -e "s|^CONTROL_GROUP=.*|CONTROL_GROUP=$(id -g)|" \
    -e "s/0:700/$(id -u):700/; s/0:2750/$(id -u):2750/" \
    "$HELPER" > "$WORK/backup/backup-containers.sh"
HELPER="$WORK/backup/backup-containers.sh"

# Stub docker: record argv; report a running status for the containers we want
# "up"; return 0 for pause/unpause. It never actually touches a container.
cat > "$BIN/docker" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$DOCKER_LOG"
case "$1" in
  inspect)
    # $* == inspect -f {{.State.Status}} <name>
    name="${@: -1}"
    if [[ "$3" == '{{.State.Paused}}' ]]; then echo true; exit 0; fi
    case "${RUNNING_NAMES:-}" in
      *"${name}"*) echo running ;;
      *) echo exited ;;
    esac
    exit 0 ;;
  pause) [[ "${2:-}" != "${FAIL_PAUSE:-}" ]] ;;
  unpause) [[ "${2:-}" != "${FAIL_UNPAUSE:-}" ]] ;;
  ps)
    if [[ "$*" == *haven-canvas* ]]; then printf '%s' "${CANVAS_WRITERS:-}"
    elif [[ "$*" == *com.docker.compose.project* ]]; then
      [[ "${FAIL_PERSONA_PS:-0}" != 1 ]] || exit 1
      printf '%b' "${PERSONA_PS:-}"
    else printf '%s\n' "${STILL_PAUSED:-}"; fi ;;
  exec)
    # ollama list -> a header plus one model name
    printf 'NAME\tSIZE\nllama3:latest\t4GB\n'
    exit 0 ;;
  version) echo '27.0.0'; exit 0 ;;
  *) exit 0 ;;
esac
EOF

cat > "$BIN/systemctl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$SYSTEMCTL_LOG"
case "$1" in
  show) printf '%s\n' "${CANVAS_ACTIVITY:-inactive}" ;;
  stop)
    if [[ ${INTERRUPT_STOP:-0} == 1 ]]; then
      kill -TERM "$PPID"
      exit 143
    fi ;;
  is-enabled) [[ ${CANVAS_UNIT_ENABLED:-1} == 1 ]] ;;
esac
EOF
export SYSTEMCTL_LOG="$WORK/systemctl.log"

# Stub id: `id -u` prints the UID override; `id <user>` succeeds when the user
# is in ID_USERS. This is how the root-only gate is exercised without root.
cat > "$BIN/id" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == "-u" ]]; then
  echo "${ID_UID_OVERRIDE:-0}"
  exit 0
fi
case " ${ID_USERS:-} " in
  *" ${1:-} "*) exit 0 ;;
  *) exit 1 ;;
esac
EOF

chmod +x "$BIN"/*

run_helper() { # env... -- verb...
  local -a envs=() args=()
  local seen=0
  for a in "$@"; do
    if [[ "$a" == "--" ]]; then seen=1; continue; fi
    if (( seen )); then args+=("$a"); else envs+=("$a"); fi
  done
  : > "$DOCKER_LOG"
  HELPER_RC=0
  env "${envs[@]}" bash "$HELPER" "${args[@]}" > "$WORK/out" 2>&1 || HELPER_RC=$?
}

BASE_ENV=(
  "PATH=$BIN:$PATH"
  "RUNNING_NAMES=open-webui hermes-agent ollama"
  "ID_UID_OVERRIDE=0"
)

echo "== backup-containers.sh tests =="

# a) root-only gate: a non-root caller is refused with exit 1.
run_helper "PATH=$BIN:$PATH" "ID_UID_OVERRIDE=1000" -- pause
assert "non-root is refused" test "$HELPER_RC" -eq 1

printf 'CANVAS_ENABLED=on\n' > "$WORK/canvas.env"
CANVAS_ENV=("${BASE_ENV[@]}" "HAVEN_STACK_ENV_FILE=$WORK/canvas.env" "BACKUP_NO_PAUSE=1")
run_helper "${CANVAS_ENV[@]}" CANVAS_ACTIVITY=active -- pause
assert "active Canvas is stopped through its supervisor" grep -Fxq 'stop haven-canvas.service' "$SYSTEMCTL_LOG"
assert "only a confirmed cold Canvas tree receives a ready record" test -f "$RUN_DIR/canvas-ready"
run_helper "${CANVAS_ENV[@]}" -- unpause
assert "cleanup resumes the previously running Canvas supervisor" grep -Fxq 'start haven-canvas.service' "$SYSTEMCTL_LOG"
assert "cleanup withdraws the Canvas cold capture record" test ! -e "$RUN_DIR/canvas-ready"

: > "$SYSTEMCTL_LOG"
run_helper "${CANVAS_ENV[@]}" CANVAS_ACTIVITY=activating -- pause
assert "backup cancels pending Canvas recovery" grep -Fxq 'stop haven-canvas.service' "$SYSTEMCTL_LOG"
assert "backup records pending Canvas recovery for release" test -f "$RUN_DIR/canvas-resume"
run_helper "${CANVAS_ENV[@]}" -- unpause
assert "backup restores pending recovery through the supervisor" grep -Fxq 'start haven-canvas.service' "$SYSTEMCTL_LOG"

: > "$SYSTEMCTL_LOG"
run_helper "${CANVAS_ENV[@]}" -- pause
run_helper "${CANVAS_ENV[@]}" -- unpause
assert "a previously stopped Canvas is never started" bash -c "! grep -q '^start ' '$SYSTEMCTL_LOG'"
run_helper "${CANVAS_ENV[@]}" CANVAS_ACTIVITY=active CANVAS_UNIT_ENABLED=0 -- pause
run_helper "${CANVAS_ENV[@]}" CANVAS_UNIT_ENABLED=0 -- unpause
assert "a previously disabled supervisor is never started" bash -c "! grep -q '^start ' '$SYSTEMCTL_LOG'"

: > "$SYSTEMCTL_LOG"
run_helper "${CANVAS_ENV[@]}" CANVAS_ACTIVITY=active INTERRUPT_STOP=1 -- pause
assert "interrupted stop retains its prior running-state record" test -f "$RUN_DIR/canvas-resume"
assert "interrupted stop grants no cold capture" test ! -e "$RUN_DIR/canvas-ready"
run_helper "${CANVAS_ENV[@]}" -- unpause
assert "interruption cleanup attempts safe supervisor recovery" grep -Fxq 'start haven-canvas.service' "$SYSTEMCTL_LOG"

run_helper "${CANVAS_ENV[@]}" -- canvas-restore-hold
assert "restore obtains an exclusive writer hold" test "$HELPER_RC" -eq 0
run_helper "${CANVAS_ENV[@]}" -- pause
assert "backup cannot publish readiness during restore" test ! -e "$RUN_DIR/canvas-ready"
run_helper "${CANVAS_ENV[@]}" -- unpause
assert "backup cleanup retains the restore hold" test -f "$RUN_DIR/canvas-hold"
run_helper "${CANVAS_ENV[@]}" -- canvas-restore-release
assert "restore owner can release its hold" test ! -e "$RUN_DIR/canvas-hold"

# b) usage errors: no verb, and an unknown verb -> exit 2.
run_helper "${BASE_ENV[@]}" --
assert "no verb is a usage error" test "$HELPER_RC" -eq 2
run_helper "${BASE_ENV[@]}" -- frobnicate
assert "unknown verb is a usage error" test "$HELPER_RC" -eq 2

# e) no container name may come from the arguments.
run_helper "${BASE_ENV[@]}" -- pause open-webui
assert "a container name argument is a usage error (never taken from argv)" test "$HELPER_RC" -eq 2
assert "the rejected invocation issued no docker command" bash -c "[[ ! -s '$DOCKER_LOG' ]]"

# c) pause pauses exactly the fixed set that is running and records it.
rm -rf "$RUN_DIR"
run_helper "${BASE_ENV[@]}" -- pause
assert "pause succeeds" test "$HELPER_RC" -eq 0
assert "pause pauses open-webui"       bash -c "grep -qx 'pause open-webui' '$DOCKER_LOG'"
assert "pause pauses hermes-agent"     bash -c "grep -qx 'pause hermes-agent' '$DOCKER_LOG'"
assert "pause records exactly the paused set" \
  bash -c "[[ \"\$(cat '$RUN_DIR/paused')\" == \$'open-webui\nhermes-agent' ]]"
assert "pause never stops a container"  bash -c "! grep -Eq '^(stop|start|kill|rm) ' '$DOCKER_LOG'"
assert "pause never starts a container" bash -c "! grep -q '^start ' '$DOCKER_LOG'"

# c2) a container that is not running is skipped, never started.
rm -rf "$RUN_DIR"
run_helper "PATH=$BIN:$PATH" \
  "RUNNING_NAMES=open-webui" "ID_UID_OVERRIDE=0" -- pause
assert "pause skips a container that is not running" \
  bash -c "! grep -qx 'pause hermes-agent' '$DOCKER_LOG'"
assert "pause avoids freezing either writer if one is down" \
  bash -c "! grep -q '^pause ' '$DOCKER_LOG'"
assert "stopped writer leaves an empty record for online capture" test ! -s "$RUN_DIR/paused"

run_helper "${BASE_ENV[@]}" "BACKUP_NO_PAUSE=1" -- pause
assert "policy opt-out leaves an empty record" test ! -s "$RUN_DIR/paused"
assert "policy opt-out makes no Docker call" test ! -s "$DOCKER_LOG"
run_helper "${BASE_ENV[@]}" -- unpause
assert "cleanup after online fallback makes no Docker call" test ! -s "$DOCKER_LOG"

run_helper "${BASE_ENV[@]}" "FAIL_PAUSE=hermes-agent" -- pause
assert "partial pause recovers and permits online capture" test "$HELPER_RC" -eq 0
assert "partial pause resumes the first writer" grep -qx 'unpause open-webui' "$DOCKER_LOG"
assert "partial pause leaves an empty record" test ! -s "$RUN_DIR/paused"

run_helper "${BASE_ENV[@]}" "FAIL_PAUSE=hermes-agent" "FAIL_UNPAUSE=open-webui" "STILL_PAUSED=open-webui" -- pause
assert "unconfirmed rollback fails capture" test "$HELPER_RC" -eq 1
assert "unconfirmed rollback retains the recovery record" test -s "$RUN_DIR/paused"
run_helper "${BASE_ENV[@]}" "BACKUP_NO_PAUSE=1" -- pause
assert "next capture resumes writers before replacing a recovery record" grep -qx 'unpause open-webui' "$DOCKER_LOG"
assert "recovered run can use online capture" test ! -s "$RUN_DIR/paused"

# d) unpause is idempotent and succeeds when nothing is paused.
rm -rf "$RUN_DIR"
run_helper "${BASE_ENV[@]}" -- unpause
assert "unpause succeeds when nothing is paused" test "$HELPER_RC" -eq 0
assert "unpause unpauses the fixed set" \
  bash -c "grep -qx 'unpause open-webui' '$DOCKER_LOG' && grep -qx 'unpause hermes-agent' '$DOCKER_LOG'"
assert "unpause never stops or starts a container" \
  bash -c "! grep -Eq '^(stop|start|kill|rm) ' '$DOCKER_LOG'"
assert "unpause clears the paused record" bash -c "[[ ! -e '$RUN_DIR/paused' ]]"

# f) host-info writes docker's version and the model list under the run dir.
rm -rf "$RUN_DIR"
run_helper "${BASE_ENV[@]}" -- host-info
assert "host-info succeeds" test "$HELPER_RC" -eq 0
assert "host-info records docker's server version" \
  bash -c "grep -qx '27.0.0' '$RUN_DIR/host-info/platform-docker.txt'"
assert "host-info records the model names" \
  bash -c "grep -qx 'llama3:latest' '$RUN_DIR/host-info/ollama-models.txt'"
assert "host-info never stops or starts a container" \
  bash -c "! grep -Eq '^(stop|start|kill|rm) ' '$DOCKER_LOG'"

# Protect the real output modes and reject unsafe filesystem layouts.
assert "control directory is owner-writable and group-readable" test "$(stat -c %a "$RUN_DIR")" = 2750
assert "host facts are group-readable and owner-writable only" test "$(stat -c %a "$RUN_DIR/host-info/platform-docker.txt")" = 640
assert "host-info directory inherits the read-only group" test "$(stat -c %a "$RUN_DIR/host-info")" = 2750

OUTSIDE="$WORK/outside"
mkdir "$OUTSIDE"
printf 'sentinel\n' > "$OUTSIDE/record"
chmod 2770 "$RUN_DIR"
run_helper "${BASE_ENV[@]}" -- host-info
assert "rejects group-writable control directory" test "$HELPER_RC" -eq 1
assert "does not repair or claim an unsafe directory" test "$(stat -c %a "$RUN_DIR")" = 2770

rm -rf "$RUN_DIR"
ln -s "$OUTSIDE" "$RUN_DIR"
run_helper "${BASE_ENV[@]}" -- host-info
assert "rejects a substituted control directory" test "$HELPER_RC" -eq 1
assert "substitution creates no files outside control path" test ! -e "$OUTSIDE/host-info"
run_helper "${BASE_ENV[@]}" -- unpause
assert "unsafe control path does not prevent container recovery" grep -qx 'unpause open-webui' "$DOCKER_LOG"

rm "$RUN_DIR"
run_helper "${BASE_ENV[@]}" -- pause
rm "$RUN_DIR/paused"
ln -s "$OUTSIDE/record" "$RUN_DIR/paused"
ln -s "$OUTSIDE" "$RUN_DIR/host-info"
run_helper "${BASE_ENV[@]}" "BACKUP_CONTROL_RUN_DIR=$OUTSIDE" -- host-info
assert "host-info replaces a stale link within the trusted directory" test ! -L "$RUN_DIR/host-info"
assert "privileged writer ignores a control path environment override" test ! -e "$OUTSIDE/host-info"
run_helper "${BASE_ENV[@]}" -- pause
assert "pause replaces a stale link within the trusted directory" test ! -L "$RUN_DIR/paused"
assert "outside record is untouched" grep -qx sentinel "$OUTSIDE/record"

# h) running declared persona containers are paused by Compose label and only
#    the recorded IDs are resumed. Other projects and odd labels are ignored.
rm -rf "$RUN_DIR"
PERSONA_ENV=("${BASE_ENV[@]}" 'PERSONA_PS=aaaaaaaaaaaa haven-persona-alpha\nbbbbbbbbbbbb haven\ncccccccccccc haven-persona-../x\n')
run_helper "${PERSONA_ENV[@]}" -- pause
assert "pause pauses a declared persona container" grep -qx 'pause aaaaaaaaaaaa' "$DOCKER_LOG"
assert "pause ignores other Compose projects" bash -c "! grep -Eq '^pause (bbbbbbbbbbbb|cccccccccccc)' '$DOCKER_LOG'"
assert "pause records only the persona container" test "$(cat "$RUN_DIR/persona-paused")" = aaaaaaaaaaaa
run_helper "${PERSONA_ENV[@]}" -- unpause
assert "unpause resumes the recorded persona container" grep -qx 'unpause aaaaaaaaaaaa' "$DOCKER_LOG"
assert "unpause clears the persona record" test ! -e "$RUN_DIR/persona-paused"
run_helper "${PERSONA_ENV[@]}" BACKUP_NO_PAUSE=1 -- pause
assert "BACKUP_NO_PAUSE also leaves personas running" bash -c "! grep -q '^pause aaaa' '$DOCKER_LOG'"
assert "a clean persona pause leaves no failure marker" test ! -e "$RUN_DIR/persona-pause-failed"

# i) a failed persona pause, or a failed container listing, is recorded in a
#    fixed marker so backup.sh reports "online" instead of "paused".
rm -rf "$RUN_DIR"
run_helper "${PERSONA_ENV[@]}" FAIL_PAUSE=aaaaaaaaaaaa -- pause
assert "a failed persona pause does not fail the helper" test "$HELPER_RC" -eq 0
assert "a failed persona pause leaves a failure marker" test -f "$RUN_DIR/persona-pause-failed"
assert "the container ID is still recorded so unpause can retry" test "$(cat "$RUN_DIR/persona-paused")" = aaaaaaaaaaaa
run_helper "${PERSONA_ENV[@]}" -- unpause
assert "a successful resume clears the failure marker" test ! -e "$RUN_DIR/persona-pause-failed"
rm -rf "$RUN_DIR"
run_helper "${PERSONA_ENV[@]}" FAIL_PERSONA_PS=1 -- pause
assert "a failed container listing leaves a failure marker" test -f "$RUN_DIR/persona-pause-failed"
run_helper "${PERSONA_ENV[@]}" BACKUP_NO_PAUSE=1 -- pause
assert "a later opt-out run clears a stale failure marker" test ! -e "$RUN_DIR/persona-pause-failed"

# The other root helper of the capture unit (encrypted staging, #561) has its own
# offline test; run it here so CI covers it with this step.
bash "$SCRIPT_DIR/test-backup-staging.sh" || FAIL=$(( FAIL + 1 ))

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
(( FAIL == 0 ))
