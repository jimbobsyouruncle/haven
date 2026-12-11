#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-canvas-deploy-order.sh
# PURPOSE (plain English):
#   Proves the order of Canvas stop, build and start in install.sh (#323).
#   Canvas keeps running through pull and build. It is stopped through its
#   supervisor only just before `compose up`, and started again through it
#   afterwards. Between the render and that stop, a runtime drop-in skips every
#   new start of the unit, so Canvas never starts from a render whose stack is
#   not up yet.
#
# CASES:
#   (a) static order in install.sh: hold before render, render before pull and
#       build, the stop after the build and before the firewall apply and
#       `compose up`, and the supervisor start after `compose up`. The failed
#       startup gate still stops Canvas and fails the deploy.
#   (b) the functions themselves, with a stubbed systemctl: a deploy that keeps
#       Canvas on holds starts and stops nothing; a deploy that turns Canvas off
#       stops and disables it before the render; a hold that cannot be written
#       falls back to stopping Canvas before the render; the late stop lifts the
#       hold only after a successful stop.
#   (c) ROOT + systemd only: the real drop-in against a disposable fixture unit.
#       A running unit keeps running, a Restart= retry and an explicit start
#       are both skipped while held, and a start succeeds after the release.
#       Without root or systemd this case is reported as SKIPPED, not passed.
#
# USAGE:
#   bash scripts/test-canvas-deploy-order.sh        # (a) and (b)
#   sudo bash scripts/test-canvas-deploy-order.sh   # (a), (b) and (c)
#
# EXIT CODES: 0 every run case passed, 1 a case failed, 2 a tool is missing.
# ---------------------------------------------------------------------------
set -uo pipefail

REPO="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL="$REPO/install.sh"
[[ -f "$INSTALL" ]] || { echo "FATAL: cannot find install.sh" >&2; exit 2; }

PASS=0
FAIL=0
ok()  { PASS=$(( PASS + 1 )); printf 'ok   %s\n' "$*"; }
bad() { FAIL=$(( FAIL + 1 )); printf 'FAIL %s\n' "$*" >&2; }
check() { if [[ "$2" == "$3" ]]; then ok "$1"; else bad "$1 (expected '$2', got '$3')"; fi; }

WORK="$(mktemp -d)"
FIXTURE_UNIT=""
cleanup() {
  if [[ -n "$FIXTURE_UNIT" ]]; then
    systemctl stop "$FIXTURE_UNIT" >/dev/null 2>&1 || true
    rm -rf -- "/run/systemd/system/$FIXTURE_UNIT" "/run/systemd/system/$FIXTURE_UNIT.d"
    systemctl daemon-reload >/dev/null 2>&1 || true
    systemctl reset-failed "$FIXTURE_UNIT" >/dev/null 2>&1 || true
  fi
  rm -rf -- "$WORK"
}
trap cleanup EXIT

# first_line PATTERN [FROM]: the first install.sh line at or after FROM that
# matches the fixed string PATTERN, ignoring comment lines.
first_line() {
  awk -v pat="$1" -v from="${2:-1}" \
    'NR >= from && $0 !~ /^[[:space:]]*#/ && index($0, pat) { print NR; exit }' "$INSTALL"
}
before() {
  local label="$1" a="$2" b="$3"
  if [[ -n "$a" && -n "$b" ]] && (( a < b )); then ok "$label"; else bad "$label (lines '$a' then '$b')"; fi
}

echo "== (a) static order in install.sh =="
# Single-quoted patterns below are literal install.sh text, not expansions.
hold_call="$(first_line '  canvas_before_render')"
render="$(first_line 'tls_render_and_install' "${hold_call:-1}")"
pull="$(first_line 'pull --ignore-buildable')"
# shellcheck disable=SC2016
build="$(first_line 'build "${build_services[@]}"')"
late_stop="$(first_line '  canvas_stop_for_start || die')"
fw_apply="$(first_line 'sandbox-firewall.sh" apply || die')"
# shellcheck disable=SC2016
up="$(first_line 'up "${UP_ARGS[@]}"')"
start="$(first_line 'systemctl start haven-canvas.service')"
before "the Canvas render decision precedes the render" "$hold_call" "$render"
before "the render precedes the image pull" "$render" "$pull"
before "the pull precedes the build" "$pull" "$build"
before "the build precedes the Canvas stop" "$build" "$late_stop"
before "the Canvas stop precedes the desired-deploy firewall apply" "$late_stop" "$fw_apply"
before "the Canvas stop precedes compose up" "$late_stop" "$up"
before "compose up precedes the Canvas supervisor start" "$up" "$start"
check "the late stop runs only when the deploy held Canvas" \
  "if (( CANVAS_DEPLOY_HELD )); then" "$(sed -n "$(( late_stop - 1 ))p" "$INSTALL")"
# No other direct stop of the unit may run between the render and the build.
stray="$(awk -v a="$render" -v b="$build" \
  'NR > a && NR < b && $0 !~ /^[[:space:]]*#/ && /systemctl stop/' "$INSTALL" | wc -l)"
check "nothing else stops Canvas during pull and build" "0" "$stray"
# shellcheck disable=SC2016  # literal install.sh text
check "the hold lives in systemd's runtime unit directory" \
  'CANVAS_DEPLOY_HOLD="/run/systemd/system/${CANVAS_UNIT}.d/50-haven-deploy-hold.conf"' \
  "$(grep -F 'CANVAS_DEPLOY_HOLD="' "$INSTALL")"
gate="$(sed -n "$start,$(( start + 3 ))p" "$INSTALL")"
if [[ "$gate" == *"if ! systemctl start haven-canvas.service; then"* &&
      "$gate" == *"systemctl stop haven-canvas.service || die"* &&
      "$gate" == *'die "Canvas did not pass its firewall/startup gate.'* ]]; then
  ok "a failed startup gate still stops Canvas and fails the deploy"
else
  bad "the failed startup gate path changed"
fi
if grep -Eq 'docker (compose .*)?(start|run|up)[^|]*\bcanvas\b' <(grep -v '^[[:space:]]*#' "$INSTALL" | grep -v -- '--profile canvas pull canvas'); then
  bad "install.sh starts Canvas outside its supervisor"
else
  ok "install.sh starts Canvas only through haven-canvas.service"
fi

echo
echo "== (b) the Canvas deploy functions, stubbed =="
FUNCS="$WORK/funcs.sh"
for f in canvas_hold_for_deploy canvas_before_render canvas_stop_for_start; do
  sed -n "/^$f() {\$/,/^}\$/p" "$INSTALL" >> "$FUNCS"
done
check "all three functions were extracted" "3" "$(grep -c '^canvas_[a-z_]*() {$' "$FUNCS")"
mkdir -p "$WORK/bin"
cat > "$WORK/bin/systemctl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$TRACE"
[[ " $* " != *" ${SYSTEMCTL_FAIL:-none} "* ]]
EOF
chmod +x "$WORK/bin/systemctl"

# scenario NAME ENABLED [SYSTEMCTL_FAIL] [BLOCKED]: run the render decision,
# then a simulated pull and build, then the late stop, and record the trace.
scenario() {
  local enabled="$2" fail="${3:-none}" blocked="${4:-0}" dir="$WORK/$1"
  mkdir -p "$dir/run"
  # A regular file where the drop-in directory belongs: unwritable even as root.
  (( blocked )) && : > "$dir/run/haven-canvas.service.d"
  (
    export TRACE="$dir/trace" SYSTEMCTL_FAIL="$fail" PATH="$WORK/bin:$PATH"
    # The sourced functions call these and read these globals.
    # shellcheck disable=SC2329
    log() { :; }
    # shellcheck disable=SC2329
    warn() { :; }
    # shellcheck disable=SC2329
    die() { echo "die: $*" >> "$TRACE"; exit 1; }
    # shellcheck disable=SC2034
    CANVAS_ENABLED="$enabled"
    CANVAS_UNIT=haven-canvas.service
    CANVAS_DEPLOY_HOLD="$dir/run/${CANVAS_UNIT}.d/50-haven-deploy-hold.conf"
    CANVAS_DEPLOY_HELD=0
    # shellcheck source=/dev/null
    source "$FUNCS"
    canvas_before_render 2>/dev/null
    [[ -f "$CANVAS_DEPLOY_HOLD" ]] && echo "held" >> "$TRACE"
    echo "render pull build" >> "$TRACE"
    if (( CANVAS_DEPLOY_HELD )); then
      canvas_stop_for_start || { echo "late stop failed" >> "$TRACE"; exit 1; }
    fi
    [[ -e "$CANVAS_DEPLOY_HOLD" ]] && echo "hold remains" >> "$TRACE"
    echo "up" >> "$TRACE"
  ) || true
  tr '\n' '|' < "$dir/trace"
}

check "Canvas on: held, built while running, stopped and released before up" \
  "daemon-reload|held|render pull build|stop haven-canvas.service|daemon-reload|up|" \
  "$(scenario on on)"
hold="$WORK/on/run/haven-canvas.service.d/50-haven-deploy-hold.conf"
check "the released hold is gone" "absent" "$([[ -e "$hold" ]] && echo present || echo absent)"
check "Canvas off: stopped and disabled before the render, never held" \
  "stop haven-canvas.service|disable haven-canvas.service|render pull build|up|" \
  "$(scenario off off)"
check "unwritable hold: falls back to stopping Canvas before the render" \
  "daemon-reload|stop haven-canvas.service|render pull build|up|" \
  "$(scenario nohold on none 1)"
check "hold reload fails: the hold is removed and Canvas is stopped before the render" \
  "daemon-reload|daemon-reload|stop haven-canvas.service|render pull build|up|" \
  "$(scenario noreload on daemon-reload)"
check "late stop fails: the deploy stops before up and the hold stays" \
  "daemon-reload|held|render pull build|stop haven-canvas.service|late stop failed|" \
  "$(scenario nostop on stop)"
check "a failed late stop leaves the hold in place" "present" \
  "$([[ -e "$WORK/nostop/run/haven-canvas.service.d/50-haven-deploy-hold.conf" ]] && echo present || echo absent)"
check "the off path refuses a failed stop before the render" \
  "stop haven-canvas.service|die: Could not stop the Canvas supervisor before rendering.|" \
  "$(scenario offfail off stop)"

echo
echo "== (c) the real drop-in against a disposable systemd unit =="
if [[ $EUID != 0 ]] || ! command -v systemctl >/dev/null 2>&1 ||
   [[ ! -d /run/systemd/system ]]; then
  echo "SKIPPED (c): needs root and a running systemd. Run with sudo to exercise it."
else
  FIXTURE_UNIT="haven-canvas-hold-fixture-$$.service"
  printf '%s\n' '[Service]' 'ExecStart=/bin/sleep 600' 'Restart=on-failure' 'RestartSec=1' \
    > "/run/systemd/system/$FIXTURE_UNIT"
  systemctl daemon-reload
  state() { systemctl show -p ActiveState --value "$FIXTURE_UNIT"; }
  # wait_state WANT: poll for up to 10 seconds.
  wait_state() {
    local i
    for (( i = 0; i < 20; i++ )); do [[ "$(state)" == "$1" ]] && return 0; sleep 0.5; done
    return 1
  }
  real() {
    CANVAS_UNIT="$FIXTURE_UNIT"
    CANVAS_DEPLOY_HOLD="/run/systemd/system/${CANVAS_UNIT}.d/50-haven-deploy-hold.conf"
    log() { :; }; warn() { :; }; die() { echo "die: $*" >&2; return 1; }
    # shellcheck source=/dev/null
    source "$FUNCS"
    "$@"
  }
  systemctl start "$FIXTURE_UNIT"
  check "(c) the fixture unit starts" "active" "$(state)"
  pid="$(systemctl show -p MainPID --value "$FIXTURE_UNIT")"
  if real canvas_hold_for_deploy; then ok "(c) the hold installs"; else bad "(c) the hold did not install"; fi
  check "(c) the running unit keeps running under the hold" "active" "$(state)"
  check "(c) ... with the same process" "$pid" "$(systemctl show -p MainPID --value "$FIXTURE_UNIT")"
  systemctl kill -s KILL "$FIXTURE_UNIT"
  sleep 4
  if wait_state inactive; then
    ok "(c) a Restart= retry is skipped while held"
  else
    bad "(c) a Restart= retry ran while held (state $(state))"
  fi
  systemctl start "$FIXTURE_UNIT" || true
  sleep 1
  check "(c) an explicit start is skipped while held" "inactive" "$(state)"
  # systemd reports a start skipped by ExecCondition as Result=success, never
  # as a failure the backup resume or the installer would act on.
  result="$(systemctl show -p Result --value "$FIXTURE_UNIT")"
  case "$result" in
    success|exec-condition) ok "(c) a skipped start is not a unit failure ($result)" ;;
    *) bad "(c) a skipped start is not a unit failure (got '$result')" ;;
  esac
  if real canvas_stop_for_start; then ok "(c) stop and release succeed"; else bad "(c) stop and release failed"; fi
  check "(c) the drop-in is gone" "absent" \
    "$([[ -e "/run/systemd/system/$FIXTURE_UNIT.d/50-haven-deploy-hold.conf" ]] && echo present || echo absent)"
  systemctl start "$FIXTURE_UNIT"
  check "(c) the unit starts again after the release" "active" "$(state)"
fi

echo
printf '%d passed, %d failed\n' "$PASS" "$FAIL"
(( FAIL == 0 ))
