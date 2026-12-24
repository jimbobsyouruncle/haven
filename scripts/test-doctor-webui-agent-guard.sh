#!/usr/bin/env bash
# Offline fixtures for doctor.sh's WebUI agent guard check (#401).
#
# Extracts doctor_webui_agent_guard from doctor.sh and runs it against a
# docker stub (a shell function, never an executable file) and the tracked
# patch. Proves: a matching, wired module passes; a missing, altered or
# unwired module fails; a stopped container only warns; a checkout without
# the patch fails. The harness fails against a doctor.sh without the check.
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PATCH_SRC="$ROOT/hermes/patches/webui/0001-haven-agent-guard.patch"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
FAILURES=0
ok() { echo "PASS: $1"; }
bad() { echo "FAIL: $1" >&2; FAILURES=$((FAILURES + 1)); }

FUNC="$(awk '/^doctor_webui_agent_guard\(\) \{/ {f=1} f {print} f && /^\}/ {exit}' "$ROOT/doctor.sh")"
if [[ -z "$FUNC" ]]; then
  echo "FAIL: doctor.sh has no doctor_webui_agent_guard function" >&2
  exit 1
fi
eval "$FUNC"

# The module text the build installs, and its hash.
MODULE="$WORK/haven_agent_guard.py"
awk '/^\+\+\+ b\/api\/haven_agent_guard\.py$/ {f=1; getline; next}
     f && /^diff --git / {f=0}
     f {print substr($0, 2)}' "$PATCH_SRC" > "$MODULE"
GOOD_SHA="$(sha256sum "$MODULE" | awk '{print $1}')"
[[ -s "$MODULE" ]] || bad "fixture: the module could not be read from the patch"

# Recorders doctor's pass/warn/fail are replaced with.
LAST=""; P=0; W=0; F=0
pass() { P=$((P + 1)); LAST="pass: $1"; }
warn() { W=$((W + 1)); LAST="warn: $1"; }
fail() { F=$((F + 1)); LAST="fail: $1"; }

# docker stub state.
RUNNING=true; HAVE_SHA="$GOOD_SHA"; WIRED=0
docker() {
  case "$*" in
    "inspect -f {{.State.Running}} persona-hermes") echo "$RUNNING" ;;
    "exec persona-hermes sha256sum /app/api/haven_agent_guard.py")
      [[ -n "$HAVE_SHA" ]] || return 1
      echo "$HAVE_SHA  /app/api/haven_agent_guard.py" ;;
    "exec persona-hermes grep -Fq _haven_install(AIAgent) /app/api/agent_runtime.py") return "$WIRED" ;;
    *) echo "unexpected docker call: $*" >&2; return 99 ;;
  esac
}

APP_DIR="$WORK/app"
mkdir -p "$APP_DIR/hermes/patches/webui"
cp "$PATCH_SRC" "$APP_DIR/hermes/patches/webui/"

check() {  # name expected-kind expected-substring
  P=0; W=0; F=0; LAST=""
  doctor_webui_agent_guard persona-hermes
  local total=$((P + W + F))
  if [[ "$total" == 1 && "$LAST" == "$2: "* && "$LAST" == *"$3"* ]]; then
    ok "$1"
  else
    bad "$1 (got ${total} line(s), last: ${LAST:-none})"
  fi
}

check "matching and wired module passes" pass "matches the tracked patch"
HAVE_SHA="";  check "missing module fails" fail "NOT present"
HAVE_SHA="0000"; check "altered module fails" fail "does not match"
HAVE_SHA="$GOOD_SHA"; WIRED=1; check "unwired loader fails" fail "not wired"
WIRED=0; RUNNING=false; check "stopped container only warns" warn "could not be checked"
RUNNING=true; rm "$APP_DIR/hermes/patches/webui/0001-haven-agent-guard.patch"
check "checkout without the patch fails" fail "missing from the checkout"

echo "---"
echo "FAILURES: $FAILURES"
(( FAILURES == 0 ))
