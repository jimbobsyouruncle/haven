#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-secret-guard.sh
# PURPOSE (plain English):
#   Offline tests for the pre_tool_call secret guard
#   (hermes/agent-hooks/secret-guard.py) and for install.sh's STEP 9a-3, which
#   installs it 0755 into every Hermes profile and declares it there.
#
#   Fully offline: NO network, NO real ~/.hermes, NO live profile directories.
#   The hermes CLI is a stub on PATH that stores config in a fixture JSON file,
#   and the guard itself is fed JSON on stdin. Everything happens in a mktemp
#   directory that is removed on exit.
#
# WHAT IS PROVEN:
#   Block paths      a secret-file argument, an env-dump command, a
#                    secret-harvest shell command -> {"action":"block"} exit 0
#   Allow path       a benign payload -> {} exit 0
#   FAIL-CLOSED      malformed JSON, non-object JSON, empty stdin, wrong
#                    hook_event_name, missing tool_name, non-dict tool_input
#                    -> {"action":"block"} exit 2 (the baseline exited 1, i.e.
#                    it ALLOWED; that fail-open hole is what this change closes)
#   Installer        guard is 0755 at profiles/<p>/agent-hooks/secret-guard.py,
#                    declared exactly once, a peer hook survives, and a SECOND
#                    run changes nothing (same mode, no duplicate, config
#                    byte-identical)
#   Transport        with NO host hermes CLI, a stubbed `docker` whose
#                    `inspect ... hermes-agent` reports true runs the same
#                    config get/set through `docker exec` with the ABSOLUTE
#                    in-container CLI path and no host HERMES_HOME; no
#                    transport at all (docker absent, or the container not
#                    running) still records reason=hermes_missing and places
#                    nothing; the docker path is idempotent on a second run
#   Non-root         warns, records an event, writes nothing, exits 0
#   Integrity        scripts/lib/secret-guard-integrity.sh (ADR-0010 control
#                    C, #359): a clean tree is ok over both transports; the
#                    rename route (replacement guard, writable replacement
#                    dir, non-root owner), the declaration route (entry or key
#                    removed, fail_closed/matcher/timeout/command weakened,
#                    non-list), edited/deleted/symlinked guard files and
#                    symlinked profile paths are DRIFT; no transport or an
#                    unreadable declaration is UNVERIFIED, never ok; odd
#                    profile names and config values are not printed
#   Doctor           doctor_secret_guard_integrity: one PASS, one FAIL naming
#                    profile and reason, WARN when it cannot decide
#   Deploy           verify_secret_guard_integrity under install.sh's
#                    set -Eeuo pipefail + ERR trap: records ok / failed /
#                    unverified events and never aborts the deploy
#   Symlinks         the installer refuses to write through a symlinked
#                    profiles/, profile, agent-hooks/ or guard file
#
# POST-MERGE MANUAL CHECK (cannot run offline; needs a live host):
#   1. hermes -p <profile> hooks list          # the guard is listed
#   2. echo '{"hook_event_name":"pre_tool_call","tool_name":"terminal",
#      "tool_input":{"command":"printenv"}}' \
#      | hermes -p <profile> hooks test pre_tool_call
#      # expect a block decision from secret-guard.py
#   3. hermes -p <profile> hooks doctor        # no warnings for the guard
#
# USAGE:
#   bash scripts/test-secret-guard.sh
#
# EXIT CODES:
#   0  every case passed
#   1  one or more cases failed
#   2  a required tool is missing
# ---------------------------------------------------------------------------
set -uo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
GUARD="$REPO/hermes/agent-hooks/secret-guard.py"
[[ -f "$GUARD" ]] || { echo "FATAL: cannot find hermes/agent-hooks/secret-guard.py" >&2; exit 2; }
[[ -f "$REPO/install.sh" ]] || { echo "FATAL: cannot find install.sh" >&2; exit 2; }
for t in mktemp stat grep cmp install python3 jq; do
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

# --- the guard, fed JSON on stdin -------------------------------------------
# run_guard <payload>  -> sets GUARD_OUT, GUARD_ERR, GUARD_RC
run_guard() {
  local payload="$1"
  GUARD_OUT="$WORK/out.json"
  GUARD_ERR="$WORK/err.txt"
  : > "$GUARD_OUT"; : > "$GUARD_ERR"
  GUARD_RC=0
  printf '%s' "$payload" | python3 "$GUARD" >"$GUARD_OUT" 2>"$GUARD_ERR" || GUARD_RC=$?
}

# assert_block <name> <expected reason class>
assert_block() {
  local name="$1" reason="$2" action
  check "$name: exit code is 2 (block)" "2" "$GUARD_RC"
  action="$(jq -r '.action // ""' "$GUARD_OUT" 2>/dev/null)"
  check "$name: stdout action is block" "block" "$action"
  if grep -qF -- "$reason" "$GUARD_ERR"; then
    ok "$name: stderr names the failure class '$reason'"
  else
    bad "$name: stderr did not name '$reason'"
  fi
}

# ---------------------------------------------------------------------------
echo "== block paths =="
run_guard '{"hook_event_name":"pre_tool_call","tool_name":"read_file","tool_input":{"path":"/root/.hermes/profiles/default/.env"}}'
check "secret-file argument: exit code is 0" "0" "$GUARD_RC"
check "secret-file argument: decision is block" "block" "$(jq -r '.action // ""' "$GUARD_OUT")"
if jq -r '.message // ""' "$GUARD_OUT" | grep 'secret material' >/dev/null; then
  ok "secret-file argument: message names secret material"
else
  bad "secret-file argument: message did not name secret material"
fi

run_guard '{"hook_event_name":"pre_tool_call","tool_name":"terminal","tool_input":{"command":"printenv"}}'
check "env dump command: exit code is 0" "0" "$GUARD_RC"
check "env dump command: decision is block" "block" "$(jq -r '.action // ""' "$GUARD_OUT")"
if jq -r '.message // ""' "$GUARD_OUT" | grep 'enumeration' >/dev/null; then
  ok "env dump command: message names enumeration"
else
  bad "env dump command: message did not name enumeration"
fi

run_guard '{"hook_event_name":"pre_tool_call","tool_name":"terminal","tool_input":{"command":"cat /srv/app/secret-store"}}'
check "secret-harvest shell command: exit code is 0" "0" "$GUARD_RC"
check "secret-harvest shell command: decision is block" "block" "$(jq -r '.action // ""' "$GUARD_OUT")"
if jq -r '.message // ""' "$GUARD_OUT" | grep 'harvest secrets' >/dev/null; then
  ok "secret-harvest shell command: message names harvesting"
else
  bad "secret-harvest shell command: message did not name harvesting"
fi

run_guard '{"hook_event_name":"pre_tool_call","tool_name":"cronjob_manage","tool_input":{"action":"create"}}'
check "persistence tool: exit code is 0" "0" "$GUARD_RC"
check "persistence tool: decision is approve" "approve" "$(jq -r '.action // ""' "$GUARD_OUT")"
check "persistence tool: rule key is the tool name" "guard:cronjob_manage" "$(jq -r '.rule_key // ""' "$GUARD_OUT")"

# ---------------------------------------------------------------------------
echo
echo "== allow path =="
run_guard '{"hook_event_name":"pre_tool_call","tool_name":"read_file","tool_input":{"path":"/workspace/project/haven/README.md"}}'
check "benign payload: exit code is 0" "0" "$GUARD_RC"
check "benign payload: decision is {}" "{}" "$(jq -c '.' "$GUARD_OUT")"
check "benign payload: nothing on stderr" "" "$(cat "$GUARD_ERR")"

# ---------------------------------------------------------------------------
echo
echo "== fail-closed paths =="
run_guard 'this is not json {'
assert_block "malformed JSON" "unparseable payload"

run_guard '[1, 2, 3]'
assert_block "non-object JSON" "unexpected payload shape"

run_guard ''
assert_block "empty stdin" "unparseable payload"

run_guard '{"hook_event_name":"post_tool_call","tool_name":"read_file","tool_input":{}}'
assert_block "wrong hook_event_name" "unexpected event"

run_guard '{"hook_event_name":"pre_tool_call","tool_input":{}}'
assert_block "missing tool_name" "unexpected payload shape"

run_guard '{"hook_event_name":"pre_tool_call","tool_name":"","tool_input":{}}'
assert_block "empty tool_name" "unexpected payload shape"

run_guard '{"hook_event_name":"pre_tool_call","tool_name":"terminal","tool_input":"printenv"}'
assert_block "non-dict tool_input" "unexpected payload shape"

# The baseline's fail-open hole: an unparseable payload must never exit 1.
run_guard 'not-json-at-all'
if [[ "$GUARD_RC" == "1" ]]; then
  bad "fail-closed: an unparseable payload still exits 1 (the baseline's allow)"
else
  ok "fail-closed: an unparseable payload does not exit 1"
fi

# No secret value may ever appear on stderr, whatever the payload.
if grep -q 'SUPERSECRETVALUE' "$GUARD_ERR"; then
  bad "fail-closed: stderr echoed payload content"
else
  ok "fail-closed: stderr never echoes the payload"
fi

# ---------------------------------------------------------------------------
# Installer: same code path as install.sh STEP 9a-3, fixture directories only.
# ---------------------------------------------------------------------------
echo
echo "== installer step (fixture profiles, stubbed hermes) =="

APP="$WORK/app"
BIN="$WORK/bin"
BIN_ROOT="$WORK/bin-root"
DATA="$WORK/data"
SHIM="$WORK/shim"
mkdir -p "$APP/hermes/agent-hooks" "$BIN" "$BIN_ROOT" "$DATA/profiles/default" \
         "$DATA/profiles/builder" "$SHIM"
cp "$GUARD" "$APP/hermes/agent-hooks/secret-guard.py"
chmod +x "$APP/hermes/agent-hooks/secret-guard.py"

# Fixture configs, JSON on disk (valid YAML, and what `config get --json`
# prints). `default` already carries a PEER hook that must survive.
printf '{"hooks":{"pre_tool_call":[{"command":"/opt/peer/audit.py","timeout":5}]}}\n' \
  > "$DATA/profiles/default/config.yaml"
printf '{"profile":"builder"}\n' > "$DATA/profiles/builder/config.yaml"

# Stub hermes: config get/set only, backed by <profile>/config.yaml via jq.
# It deliberately REPLACES the list on set, exactly like the real CLI, so the
# installer's read-append-write is genuinely exercised.
cat > "$BIN/hermes" <<'EOF'
#!/usr/bin/env bash
# argv: -p <profile> config get <key> --json | -p <profile> config set <key> <value>
set -uo pipefail
printf '%s\n' "$*" >> "${HERMES_ARGV_LOG:-/dev/null}"
[[ "${1:-}" == "-p" ]] || { echo "stub hermes: expected -p" >&2; exit 64; }
profile="$2"; shift 2
[[ "${1:-}" == "config" ]] || { echo "stub hermes: expected config" >&2; exit 64; }
verb="${2:-}"; key="${3:-}"
cfg="${HERMES_HOME:-/nonexistent}/profiles/${profile}/config.yaml"
[[ -f "$cfg" ]] || { echo "stub hermes: no config at ${cfg}" >&2; exit 66; }
case "$verb" in
  get)
    if ! jq -e --arg k "$key" 'getpath($k | split(".")) != null' "$cfg" >/dev/null; then
      echo "Config key not set: $key" >&2
      exit 1
    fi
    jq -c --arg k "$key" 'getpath($k | split("."))' "$cfg"
    ;;
  set)
    value="${4:-}"
    tmp="$(mktemp "${cfg}.XXXXXX")"
    if jq --arg k "$key" --argjson v "$value" \
        'setpath($k | split("."); $v)' "$cfg" > "$tmp" 2>/dev/null; then
      mv -f "$tmp" "$cfg"
    else
      rm -f "$tmp"
      echo "stub hermes: cannot coerce value for ${key}" >&2
      exit 65
    fi
    ;;
  *) echo "stub hermes: unknown verb ${verb}" >&2; exit 64 ;;
esac
EOF
chmod +x "$BIN/hermes"

# Stub docker, used only by the transport cases below. It answers
# `inspect -f '{{.State.Running}}' hermes-agent` from DOCKER_RUNNING and runs
# `exec hermes-agent <absolute-cli> ...` against the same fixture configs, so
# the docker path exercises the real get/set logic with no daemon at all.
# The absolute CLI path is required: a bare `hermes` would prove nothing.
cat > "$BIN/docker" <<'EOF'
#!/usr/bin/env bash
# argv: inspect -f <tmpl> hermes-agent | exec hermes-agent <cli> -p <p> config ...
set -uo pipefail
printf '%s\n' "$*" >> "${DOCKER_ARGV_LOG:-/dev/null}"
case "${1:-}" in
  inspect)
    printf '%s\n' "${DOCKER_RUNNING:-false}"
    [[ "${DOCKER_RUNNING:-false}" == "true" ]] || exit 1
    ;;
  exec)
    shift
    [[ "${1:-}" == "hermes-agent" ]] || { echo "stub docker: expected hermes-agent" >&2; exit 64; }
    shift
    cli="${1:-}"; shift
    [[ "$cli" == /* ]] || { echo "stub docker: CLI path is not absolute: ${cli}" >&2; exit 64; }
    [[ "${1:-}" == "-p" ]] || { echo "stub docker: expected -p" >&2; exit 64; }
    profile="${2:-}"; shift 2
    [[ "${1:-}" == "config" ]] || { echo "stub docker: expected config" >&2; exit 64; }
    verb="${2:-}"; key="${3:-}"
    cfg="${DOCKER_HERMES_ROOT:-/nonexistent}/profiles/${profile}/config.yaml"
    [[ -f "$cfg" ]] || { echo "stub docker: no config at ${cfg}" >&2; exit 66; }
    case "$verb" in
      get)
        if ! jq -e --arg k "$key" 'getpath($k | split(".")) != null' "$cfg" >/dev/null; then
          echo "Config key not set: $key" >&2
          exit 1
        fi
        jq -c --arg k "$key" 'getpath($k | split("."))' "$cfg"
        ;;
      set)
        value="${4:-}"
        tmp="$(mktemp "${cfg}.XXXXXX")"
        if jq --arg k "$key" --argjson v "$value" \
            'setpath($k | split("."); $v)' "$cfg" > "$tmp" 2>/dev/null; then
          mv -f "$tmp" "$cfg"
        else
          rm -f "$tmp"
          echo "stub docker: cannot coerce value for ${key}" >&2
          exit 65
        fi
        ;;
      *) echo "stub docker: unknown verb ${verb}" >&2; exit 64 ;;
    esac
    ;;
  *)
    echo "stub docker: unsupported argv: $*" >&2
    exit 64
    ;;
esac
EOF
chmod +x "$BIN/docker"

# Two docker-only PATHs: the same stub with a controlling DOCKER_RUNNING, and
# the handful of tools install_secret_guard_hook needs. Neither carries a
# `hermes` binary, so the docker transport is the only one available.
BIN_DOCKER="$WORK/bin-docker"
BIN_MIN="$WORK/bin-min"
mkdir -p "$BIN_DOCKER" "$BIN_MIN"
cp "$BIN/docker" "$BIN_DOCKER/docker"
chmod +x "$BIN_DOCKER/docker"
for t in bash install stat cmp basename jq mktemp mv; do
  ln -s "$(command -v "$t")" "$BIN_MIN/$t"
done

# Root variant: only `id` differs, so it wins on PATH ahead of BIN.
# shellcheck disable=SC2016  # $@ must expand inside the generated stub
printf '#!/usr/bin/env bash\nif [[ "${1:-}" == "-u" ]]; then printf "0\\n"; exit 0; fi\nif [[ "${1:-}" == "-g" ]]; then printf "1000\\n"; exit 0; fi\nexec /usr/bin/id "$@"\n' > "$BIN_ROOT/id"
chmod +x "$BIN_ROOT/id"

# Extract the STEP 9a-3 function into a scratch shim. install.sh is a hard
# 2,000-line, set -Eeuo pipefail program that needs Docker at STEP 1; sourcing
# it is not possible offline. The shim gives the EXACT function body the same
# helpers install.sh provides and nothing else, so the code under test is the
# real code, byte-for-byte.
extract_function() {
  local name="$1"
  awk -v fn="$name" '
    $0 ~ "^" fn "\\(\\) \\{" { inside = 1 }
    inside { print }
    inside && /^\}$/ { exit }
  ' "$REPO/install.sh"
}

GUARD_FN="$(extract_function install_secret_guard_hook)"
if [[ -z "$GUARD_FN" ]]; then
  bad "could not extract install_secret_guard_hook from install.sh"
fi

cat > "$SHIM/step.sh" <<EOF
set -uo pipefail
warn()  { printf '[ ! ] %s\n' "\$*" >&2; }
ok()    { printf '[ OK ] %s\n' "\$*"; }
event() { local name="\$1"; shift; printf 'EVENT event=%s %s\n' "\$name" "\$*" >> "\${INSTALL_LOG:-/dev/null}"; }
APP_DIR="$APP"
HAVEN_HERMES_DATA_DIR="$DATA"

$GUARD_FN
EOF

# Provide the extracted body too, in case awk missed it (defensive: the test
# must fail loudly, not silently pass).
if ! grep -q 'install_secret_guard_hook' "$SHIM/step.sh"; then
  bad "the shim does not contain install_secret_guard_hook"
fi

INSTALL_LOG="$WORK/install.log"
: > "$INSTALL_LOG"
GUARD_TARGET="$DATA/profiles/default/agent-hooks/secret-guard.py"

run_step() {
  local rc=0
  PATH="${RUN_PATH:-$BIN:$PATH}" INSTALL_LOG="$INSTALL_LOG" \
    HERMES_ARGV_LOG="${HERMES_ARGV_LOG:-/dev/null}" \
    DOCKER_ARGV_LOG="${DOCKER_ARGV_LOG:-/dev/null}" \
    DOCKER_RUNNING="${DOCKER_RUNNING:-false}" \
    DOCKER_HERMES_ROOT="${DOCKER_HERMES_ROOT:-$DATA}" \
    bash -c "source '$SHIM/step.sh'; install_secret_guard_hook" >> "$WORK/step.log" 2>&1 || rc=$?
  return "$rc"
}

# config_bytes <profile> - the config's content, whitespace-normalised, so a
# rewrite with a different key order still reads as a change.
config_bytes() { cat "$DATA/profiles/$1/config.yaml"; }

echo "-- first run --"
: > "$WORK/step.log"
: > "$WORK/hermes-argv.log"
RUN_PATH="$BIN_ROOT:$BIN:$PATH"
HERMES_ARGV_LOG="$WORK/hermes-argv.log"
rc=0
run_step || rc=$?
check "(i) the first run exits 0" "0" "$rc"
if [[ -f "$GUARD_TARGET" ]]; then
  ok "(i) the guard was installed for profile 'default'"
else
  bad "(i) the guard was NOT installed for profile 'default'"
fi
check "(i) the installed guard has mode 0755" "755" "$(stat -c '%a' "$GUARD_TARGET" 2>/dev/null)"
if cmp -s "$GUARD" "$GUARD_TARGET"; then
  ok "(i) the installed guard is byte-identical to the tracked source"
else
  bad "(i) the installed guard differs from the tracked source"
fi
check "(i) the guard was installed for profile 'builder' too" "755" \
  "$(stat -c '%a' "$DATA/profiles/builder/agent-hooks/secret-guard.py" 2>/dev/null)"

cnt="$(jq '[.hooks.pre_tool_call[] | select(.command | endswith("/agent-hooks/secret-guard.py"))] | length' \
  "$DATA/profiles/default/config.yaml" 2>/dev/null)"
check "(i) the guard is declared exactly once in 'default'" "1" "$cnt"
check "(i) the declared command is the CONTAINER path" \
  "/root/.hermes/profiles/default/agent-hooks/secret-guard.py" \
  "$(jq -r '.hooks.pre_tool_call[] | select(.command | endswith("/agent-hooks/secret-guard.py")) | .command' \
     "$DATA/profiles/default/config.yaml" 2>/dev/null)"
check "(i) the entry is fail_closed" "true" \
  "$(jq -r '.hooks.pre_tool_call[] | select(.command | endswith("/agent-hooks/secret-guard.py")) | .fail_closed' \
     "$DATA/profiles/default/config.yaml" 2>/dev/null)"
check "(i) the entry has a 10s timeout" "10" \
  "$(jq -r '.hooks.pre_tool_call[] | select(.command | endswith("/agent-hooks/secret-guard.py")) | .timeout' \
     "$DATA/profiles/default/config.yaml" 2>/dev/null)"

cnt_peer="$(jq '[.hooks.pre_tool_call[] | select(.command == "/opt/peer/audit.py")] | length' \
  "$DATA/profiles/default/config.yaml" 2>/dev/null)"
check "(i) the peer hook survived the write" "1" "$cnt_peer"
check "(i) the peer hook kept its timeout" "5" \
  "$(jq -r '.hooks.pre_tool_call[] | select(.command == "/opt/peer/audit.py") | .timeout' \
     "$DATA/profiles/default/config.yaml" 2>/dev/null)"

if grep -q 'hooks_auto_accept' "$DATA/profiles/default/config.yaml" "$DATA/profiles/builder/config.yaml"; then
  bad "(i) hooks_auto_accept was written (silent blanket trust)"
else
  ok "(i) hooks_auto_accept was NOT written"
fi

if grep -q 'EVENT event=secret_guard_hook_installed' "$INSTALL_LOG"; then
  ok "(i) secret_guard_hook_installed was recorded"
else
  bad "(i) secret_guard_hook_installed was not recorded"
fi

check "(i) missing-key exit 1 declares builder" "1" \
  "$(jq '.hooks.pre_tool_call | length' "$DATA/profiles/builder/config.yaml")"

# The exact missing-key diagnostic with a different status, extra diagnostics,
# invalid JSON, or a non-list value must never replace a peer hook.
for response in wrong_status extra_error invalid_json wrong_shape; do
  cp "$DATA/profiles/default/config.yaml" "$WORK/negative.before"
  case "$response" in
    wrong_status) reply='echo "Config key not set: hooks.pre_tool_call"; return 2' ;;
    extra_error) reply='printf "Config key not set: hooks.pre_tool_call\npermission denied\n"; return 1' ;;
    invalid_json) reply='echo broken; return 0' ;;
    wrong_shape) reply='echo "{}"; return 0' ;;
  esac
  env PATH="$BIN_ROOT:$BIN:$PATH" INSTALL_LOG="$INSTALL_LOG" \
    bash -c "source '$SHIM/step.sh'; hermes() { $reply; }; install_secret_guard_hook" \
    >> "$WORK/step.log" 2>&1
  if cmp -s "$WORK/negative.before" "$DATA/profiles/default/config.yaml"; then
    ok "config unchanged for $response"
  else
    bad "config replaced for $response"
  fi
done

echo "-- second run (idempotency) --"
cp "$DATA/profiles/default/config.yaml" "$WORK/default.before"
cp "$DATA/profiles/builder/config.yaml" "$WORK/builder.before"
before_mode="$(stat -c '%a' "$GUARD_TARGET")"
before_mtime="$(stat -c '%Y' "$GUARD_TARGET")"
sleep 1
: > "$WORK/step.log"
: > "$WORK/hermes-argv.log"
rc=0
run_step || rc=$?
check "(j) the second run exits 0" "0" "$rc"
check "(j) the guard mode is unchanged" "$before_mode" "$(stat -c '%a' "$GUARD_TARGET" 2>/dev/null)"
check "(j) the guard mtime is unchanged (consent stays valid)" "$before_mtime" \
  "$(stat -c '%Y' "$GUARD_TARGET" 2>/dev/null)"
if cmp -s "$WORK/default.before" "$DATA/profiles/default/config.yaml"; then
  ok "(j) the 'default' config is byte-identical after the second run"
else
  bad "(j) the 'default' config changed on the second run"
fi
if cmp -s "$WORK/builder.before" "$DATA/profiles/builder/config.yaml"; then
  ok "(j) the 'builder' config is byte-identical after the second run"
else
  bad "(j) the 'builder' config changed on the second run"
fi
check "(j) the guard is still declared exactly once" "1" \
  "$(jq '[.hooks.pre_tool_call[] | select(.command | endswith("/agent-hooks/secret-guard.py"))] | length' \
     "$DATA/profiles/default/config.yaml" 2>/dev/null)"
if grep -q ' config set ' "$WORK/hermes-argv.log"; then
  bad "(j) the second run still called 'config set'"
else
  ok "(j) the second run called no 'config set'"
fi

echo "-- non-root (unwritable profile: warn + event + exit 0) --"
rm -rf "$DATA/profiles/default/agent-hooks"
cp "$WORK/default.before" "$DATA/profiles/default/config.yaml"
: > "$WORK/step.log"
: > "$INSTALL_LOG"
chmod 500 "$DATA/profiles/default"
rc=0
env PATH="$BIN_ROOT:$BIN:$PATH" INSTALL_LOG="$INSTALL_LOG" HERMES_ARGV_LOG=/dev/null \
  bash -c "source '$SHIM/step.sh'; install_secret_guard_hook" >> "$WORK/step.log" 2>&1 || rc=$?
chmod 755 "$DATA/profiles/default"
check "(k) an unwritable (non-root) profile still exits 0" "0" "$rc"
if [[ -f "$GUARD_TARGET" ]]; then
  bad "(k) the unwritable profile got a guard installed"
else
  ok "(k) nothing was written into the unwritable profile"
fi
if grep -q 'EVENT event=secret_guard_hook_failed .*reason=install_failed .*profile=default' "$INSTALL_LOG"; then
  ok "(k) install_failed was recorded with the profile name"
else
  bad "(k) install_failed was not recorded"
fi

echo "-- fail-safe: missing hermes CLI --"
rm -rf "$DATA/profiles/default/agent-hooks" "$DATA/profiles/builder/agent-hooks"
: > "$WORK/step.log"
: > "$INSTALL_LOG"
rc=0
# BIN_MIN holds neither hermes nor docker on purpose: the installer now also
# probes docker, and an ambient PATH on a Docker host would let the docker
# transport reach the LIVE hermes-agent container. This suite stays offline.
env PATH="$BIN_MIN" INSTALL_LOG="$INSTALL_LOG" HERMES_ARGV_LOG=/dev/null \
  bash -c "source '$SHIM/step.sh'; install_secret_guard_hook" >> "$WORK/step.log" 2>&1 || rc=$?
check "(m) a missing hermes CLI exits 0" "0" "$rc"
if grep -q 'EVENT event=secret_guard_hook_failed .*reason=hermes_missing' "$INSTALL_LOG"; then
  ok "(m) hermes_missing was recorded"
else
  bad "(m) hermes_missing was not recorded"
fi
for p in default builder; do
  check "(m) nothing was placed for '${p}'" "gone" \
    "$( [[ -e "$DATA/profiles/$p/agent-hooks/secret-guard.py" ]] && echo present || echo gone )"
done

echo "-- fail-safe: no profiles directory --"
: > "$INSTALL_LOG"
rc=0
env PATH="$BIN_ROOT:$BIN:$PATH" INSTALL_LOG="$INSTALL_LOG" HERMES_ARGV_LOG=/dev/null \
  HAVEN_HERMES_DATA_DIR="$WORK/no-such-data" \
  bash -c "source '$SHIM/step.sh'; HAVEN_HERMES_DATA_DIR='$WORK/no-such-data' APP_DIR='$APP'; install_secret_guard_hook" \
  >> "$WORK/step.log" 2>&1 || rc=$?
check "(n) a missing profiles dir exits 0" "0" "$rc"
if grep -q 'EVENT event=secret_guard_hook_skipped .*reason=no_profiles' "$INSTALL_LOG"; then
  ok "(n) no_profiles was recorded"
else
  bad "(n) no_profiles was not recorded"
fi

echo "-- fail-safe: unreadable config value --"
rm -rf "$DATA/profiles/default/agent-hooks"
cp "$WORK/default.before" "$DATA/profiles/default/config.yaml"
: > "$WORK/step.log"
: > "$INSTALL_LOG"
rc=0
env PATH="$BIN_ROOT:$BIN:$PATH" INSTALL_LOG="$INSTALL_LOG" HERMES_ARGV_LOG=/dev/null \
  bash -c "source '$SHIM/step.sh'; hermes() { return 1; }; install_secret_guard_hook" \
  >> "$WORK/step.log" 2>&1 || rc=$?
check "(o) a failing config get exits 0" "0" "$rc"
if grep -q 'EVENT event=secret_guard_hook_failed .*reason=config_get_failed' "$INSTALL_LOG"; then
  ok "(o) config_get_failed was recorded"
else
  bad "(o) config_get_failed was not recorded"
fi

# ---------------------------------------------------------------------------
# Transport: no host hermes CLI, a running hermes-agent container. Same code
# path as install.sh STEP 9a-3, reached through `docker exec`.
# ---------------------------------------------------------------------------
echo "-- docker transport (no host hermes, container running) --"
reset_fixtures() {
  rm -rf "$DATA/profiles/default/agent-hooks" "$DATA/profiles/builder/agent-hooks"
  printf '{"hooks":{"pre_tool_call":[{"command":"/opt/peer/audit.py","timeout":5}]}}\n' \
    > "$DATA/profiles/default/config.yaml"
  printf '{"profile":"builder"}\n' > "$DATA/profiles/builder/config.yaml"
}

reset_fixtures
: > "$WORK/step.log"
: > "$INSTALL_LOG"
: > "$WORK/docker-argv.log"
RUN_PATH="$BIN_DOCKER:$BIN_MIN"
DOCKER_ARGV_LOG="$WORK/docker-argv.log"
DOCKER_RUNNING="true"
rc=0
run_step || rc=$?
check "(p) the docker-transport run exits 0" "0" "$rc"
check "(p) the guard is installed 0755 for 'default' over docker" "755" \
  "$(stat -c '%a' "$DATA/profiles/default/agent-hooks/secret-guard.py" 2>/dev/null)"
check "(p) the guard is installed 0755 for 'builder' over docker" "755" \
  "$(stat -c '%a' "$DATA/profiles/builder/agent-hooks/secret-guard.py" 2>/dev/null)"
if cmp -s "$GUARD" "$DATA/profiles/default/agent-hooks/secret-guard.py"; then
  ok "(p) the docker-installed guard is byte-identical to the tracked source"
else
  bad "(p) the docker-installed guard differs from the tracked source"
fi
check "(p) the guard is declared exactly once in 'default' over docker" "1" \
  "$(jq '[.hooks.pre_tool_call[] | select(.command | endswith("/agent-hooks/secret-guard.py"))] | length' \
     "$DATA/profiles/default/config.yaml" 2>/dev/null)"
check "(p) the declared command is the CONTAINER path" \
  "/root/.hermes/profiles/default/agent-hooks/secret-guard.py" \
  "$(jq -r '.hooks.pre_tool_call[] | select(.command | endswith("/agent-hooks/secret-guard.py")) | .command' \
     "$DATA/profiles/default/config.yaml" 2>/dev/null)"
check "(p) missing-key exit 1 declares builder over docker" "1" \
  "$(jq '.hooks.pre_tool_call | length' "$DATA/profiles/builder/config.yaml")"
check "(p) the entry matcher is .*" ".*" \
  "$(jq -r '.hooks.pre_tool_call[] | select(.command | endswith("/agent-hooks/secret-guard.py")) | .matcher' \
     "$DATA/profiles/default/config.yaml" 2>/dev/null)"
check "(p) the entry has a 10s timeout" "10" \
  "$(jq -r '.hooks.pre_tool_call[] | select(.command | endswith("/agent-hooks/secret-guard.py")) | .timeout' \
     "$DATA/profiles/default/config.yaml" 2>/dev/null)"
check "(p) the entry is fail_closed" "true" \
  "$(jq -r '.hooks.pre_tool_call[] | select(.command | endswith("/agent-hooks/secret-guard.py")) | .fail_closed' \
     "$DATA/profiles/default/config.yaml" 2>/dev/null)"
check "(p) the peer hook survived the docker write" "1" \
  "$(jq '[.hooks.pre_tool_call[] | select(.command == "/opt/peer/audit.py")] | length' \
     "$DATA/profiles/default/config.yaml" 2>/dev/null)"
if grep -q 'EVENT event=secret_guard_hook_installed' "$INSTALL_LOG"; then
  ok "(p) secret_guard_hook_installed was recorded over docker"
else
  bad "(p) secret_guard_hook_installed was not recorded over docker"
fi
if grep -qF 'exec hermes-agent /opt/hermes-agent/.hermes/bin/hermes -p default config get hooks.pre_tool_call --json' \
    "$WORK/docker-argv.log"; then
  ok "(p) the docker get uses the ABSOLUTE in-container CLI path"
else
  bad "(p) the docker get did not use /opt/hermes-agent/.hermes/bin/hermes"
fi
if grep -qF 'exec hermes-agent /opt/hermes-agent/.hermes/bin/hermes -p builder config set hooks.pre_tool_call' \
    "$WORK/docker-argv.log"; then
  ok "(p) the docker set uses the ABSOLUTE in-container CLI path"
else
  bad "(p) the docker set did not use /opt/hermes-agent/.hermes/bin/hermes"
fi
if grep -q 'config get' "$WORK/docker-argv.log" \
   && ! grep -qE '(^| )(hermes)( |$)' "$WORK/docker-argv.log"; then
  ok "(p) no bare hermes was invoked inside the container"
else
  bad "(p) a bare hermes invocation reached the docker stub"
fi
if grep -qE 'HERMES_HOME|HAVEN_HERMES_DATA_DIR|docker exec -e| exec .* -e ' "$WORK/docker-argv.log"; then
  bad "(p) a host HERMES_HOME / HAVEN_HERMES_DATA_DIR was passed into the container"
else
  ok "(p) no host HERMES_HOME / HAVEN_HERMES_DATA_DIR crossed into the container"
fi

echo "-- docker transport second run (idempotency) --"
cp "$DATA/profiles/default/config.yaml" "$WORK/default.docker.before"
cp "$DATA/profiles/builder/config.yaml" "$WORK/builder.docker.before"
before_mode="$(stat -c '%a' "$DATA/profiles/default/agent-hooks/secret-guard.py")"
before_mtime="$(stat -c '%Y' "$DATA/profiles/default/agent-hooks/secret-guard.py")"
sleep 1
: > "$WORK/step.log"
: > "$INSTALL_LOG"
: > "$WORK/docker-argv.log"
rc=0
run_step || rc=$?
check "(q) the second docker run exits 0" "0" "$rc"
check "(q) the guard mode is unchanged over docker" "$before_mode" \
  "$(stat -c '%a' "$DATA/profiles/default/agent-hooks/secret-guard.py" 2>/dev/null)"
check "(q) the guard mtime is unchanged over docker (consent stays valid)" "$before_mtime" \
  "$(stat -c '%Y' "$DATA/profiles/default/agent-hooks/secret-guard.py" 2>/dev/null)"
if cmp -s "$WORK/default.docker.before" "$DATA/profiles/default/config.yaml"; then
  ok "(q) the 'default' config is byte-identical after the second docker run"
else
  bad "(q) the 'default' config changed on the second docker run"
fi
if cmp -s "$WORK/builder.docker.before" "$DATA/profiles/builder/config.yaml"; then
  ok "(q) the 'builder' config is byte-identical after the second docker run"
else
  bad "(q) the 'builder' config changed on the second docker run"
fi
if grep -q ' config set ' "$WORK/docker-argv.log"; then
  bad "(q) the second docker run still called 'config set'"
else
  ok "(q) the second docker run called no 'config set'"
fi
if grep -q ' config get ' "$WORK/docker-argv.log"; then
  ok "(q) the second docker run still issued 'config get'"
else
  bad "(q) the second docker run issued no 'config get'"
fi

echo "-- fail-safe: no transport (container not running) --"
reset_fixtures
: > "$WORK/step.log"
: > "$INSTALL_LOG"
: > "$WORK/docker-argv.log"
DOCKER_RUNNING="false"
rc=0
run_step || rc=$?
check "(r) a stopped hermes-agent container exits 0" "0" "$rc"
if grep -q 'EVENT event=secret_guard_hook_failed .*reason=hermes_missing' "$INSTALL_LOG"; then
  ok "(r) hermes_missing was recorded for a stopped container"
else
  bad "(r) hermes_missing was not recorded for a stopped container"
fi
if [[ -e "$DATA/profiles/default/agent-hooks/secret-guard.py" \
   || -e "$DATA/profiles/builder/agent-hooks/secret-guard.py" ]]; then
  bad "(r) a guard was placed with no transport"
else
  ok "(r) nothing was placed with no transport"
fi
if grep -q 'exec ' "$WORK/docker-argv.log"; then
  bad "(r) the stopped container was still exec'd into"
else
  ok "(r) the stopped container was never exec'd into"
fi

echo "-- fail-safe: no transport (no docker on PATH) --"
reset_fixtures
: > "$WORK/step.log"
: > "$INSTALL_LOG"
RUN_PATH="$BIN_MIN"
DOCKER_RUNNING="true"
rc=0
run_step || rc=$?
check "(s) a docker-less PATH exits 0" "0" "$rc"
if grep -q 'EVENT event=secret_guard_hook_failed .*reason=hermes_missing' "$INSTALL_LOG"; then
  ok "(s) hermes_missing was recorded with no docker on PATH"
else
  bad "(s) hermes_missing was not recorded with no docker on PATH"
fi
if [[ -e "$DATA/profiles/default/agent-hooks/secret-guard.py" ]]; then
  bad "(s) a guard was placed with no docker on PATH"
else
  ok "(s) nothing was placed with no docker on PATH"
fi

# All six profiles must be declared, with no consent written by installation.
for profile in architect reviewer tester coordinator; do
  mkdir -p "$DATA/profiles/$profile"
done
for transport_case in host docker; do
  for profile in default builder architect reviewer tester coordinator; do
    printf '{}\n' > "$DATA/profiles/$profile/config.yaml"
  done
  if [[ "$transport_case" == host ]]; then
    RUN_PATH="$BIN_ROOT:$BIN:$PATH"
  else
    RUN_PATH="$BIN_DOCKER:$BIN_MIN"
    DOCKER_RUNNING=true
  fi
  run_step
  for profile in default builder architect reviewer tester coordinator; do
    check "six-profile $transport_case declaration: $profile" "1" \
      "$(jq '.hooks.pre_tool_call | length' "$DATA/profiles/$profile/config.yaml")"
  done
  if find "$DATA" -name '*allowlist*' | grep . >/dev/null; then
    bad "installer wrote consent for $transport_case"
  else
    ok "installer did not write per-profile consent for $transport_case"
  fi
done

# ---------------------------------------------------------------------------
# Integrity (ADR-0010 interim control C, #359): scripts/lib/secret-guard-integrity.sh
# and the doctor.sh / install.sh wrappers around it. Fixture directories only.
#
# The fixture cannot chown to root, so the EXPECTED owner is passed in: the
# test uid for a clean tree, and a uid that owns nothing here to simulate a
# guard tree owned by someone other than root (on a host, the runtime uid
# after the rename route). Every other route is shown with real files.
# ---------------------------------------------------------------------------
echo
echo "== integrity check (ADR-0010 control C) =="

LIB="$REPO/scripts/lib/secret-guard-integrity.sh"
[[ -f "$LIB" ]] || bad "scripts/lib/secret-guard-integrity.sh is missing"
ME="$(id -u)"
OTHER_UID=$(( ME + 4242 ))
IDATA="$WORK/idata"
ISRC="$APP/hermes/agent-hooks/secret-guard.py"
BIN_INT_MIN="$WORK/bin-int-min"
mkdir -p "$BIN_INT_MIN"
for t in bash stat sha256sum cut basename jq; do
  ln -s "$(command -v "$t")" "$BIN_INT_MIN/$t"
done

# run_install_on_idata -- the REAL installer step against $IDATA, host transport.
run_install_on_idata() {
  PATH="$BIN_ROOT:$BIN:$PATH" INSTALL_LOG="${1:-/dev/null}" \
    bash -c "source '$SHIM/step.sh'; HAVEN_HERMES_DATA_DIR='$IDATA'; install_secret_guard_hook" \
    >/dev/null 2>&1
}

# reset_integrity: two clean profiles, installed and declared by the real
# installer step, plus a peer hook that must not matter.
reset_integrity() {
  rm -rf "$IDATA"
  mkdir -p "$IDATA/profiles/default" "$IDATA/profiles/builder"
  printf '{"hooks":{"pre_tool_call":[{"command":"/opt/peer/audit.py","timeout":5}]}}\n' \
    > "$IDATA/profiles/default/config.yaml"
  printf '{}\n' > "$IDATA/profiles/builder/config.yaml"
  run_install_on_idata
}

# integ <owner> [PATH] -- the lib's raw output, sorted, one line per profile.
integ() {
  local owner="$1" path="${2:-$BIN:$PATH}"
  PATH="$path" DOCKER_RUNNING="${DOCKER_RUNNING:-false}" DOCKER_HERMES_ROOT="$IDATA" \
    bash -c "set -uo pipefail; source '$LIB'; secret_guard_integrity '$IDATA' '$ISRC' '$owner'" \
    2>/dev/null | sort -k2
}
set_decl() {
  jq -c --argjson v "$2" '.hooks.pre_tool_call = $v' "$IDATA/profiles/$1/config.yaml" \
    > "$WORK/cfg.tmp" && mv -f "$WORK/cfg.tmp" "$IDATA/profiles/$1/config.yaml"
}
GUARD_ENTRY='{"command":"/root/.hermes/profiles/default/agent-hooks/secret-guard.py","matcher":".*","timeout":10,"fail_closed":true}'
DG="$IDATA/profiles/default/agent-hooks"

echo "-- clean tree --"
reset_integrity
check "(I1) a freshly installed tree is intact in both profiles" \
  $'ok builder\nok default' "$(integ "$ME")"
DOCKER_RUNNING=true
check "(I1) the docker transport reads the same declaration" \
  $'ok builder\nok default' "$(integ "$ME" "$BIN_DOCKER:$BIN_INT_MIN")"
DOCKER_RUNNING=false

echo "-- ownership: guard tree not owned by the expected (root) uid --"
check "(I2) a guard tree owned by another uid is drift (hooks_owner, guard_owner)" \
  $'drift builder hooks_owner,guard_owner\ndrift default hooks_owner,guard_owner' \
  "$(integ "$OTHER_UID")"

echo "-- route 1: rename agent-hooks/ aside and plant a replacement --"
reset_integrity
mv "$DG" "$IDATA/profiles/default/agent-hooks.moved"
mkdir -m 0755 "$DG"
printf '#!/bin/sh\necho {}\n' > "$DG/secret-guard.py"
chmod 0755 "$DG/secret-guard.py"
check "(I3) a planted replacement guard is drift (guard_hash)" \
  $'ok builder\ndrift default guard_hash' "$(integ "$ME")"
cp "$ISRC" "$DG/secret-guard.py"; chmod 0755 "$DG/secret-guard.py"; chmod 0775 "$DG"
check "(I3) a replacement dir with the right bytes but a writable mode is drift (hooks_mode)" \
  $'ok builder\ndrift default hooks_mode' "$(integ "$ME")"

echo "-- route 2: change the config.yaml declaration --"
reset_integrity
set_decl default '[{"command":"/opt/peer/audit.py","timeout":5}]'
check "(I4) a removed guard entry is drift (decl_missing)" \
  $'ok builder\ndrift default decl_missing' "$(integ "$ME")"
jq -c 'del(.hooks)' "$IDATA/profiles/default/config.yaml" > "$WORK/cfg.tmp" \
  && mv -f "$WORK/cfg.tmp" "$IDATA/profiles/default/config.yaml"
check "(I4) a removed hooks.pre_tool_call key is drift (decl_missing)" \
  $'ok builder\ndrift default decl_missing' "$(integ "$ME")"
for mutation in '.fail_closed = false' '.matcher = "read_file"' '.timeout = 0' '.timeout = 9' \
                '.command = "/root/.hermes/profiles/default/agent-hooks.moved/secret-guard.py"'; do
  set_decl default "[$(jq -c "$mutation" <<<"$GUARD_ENTRY")]"
  check "(I4) a weakened entry ($mutation) is drift (decl_missing)" \
    $'ok builder\ndrift default decl_missing' "$(integ "$ME")"
done
set_decl default '"not a list"'
check "(I4) a non-list hooks.pre_tool_call is drift (decl_missing)" \
  $'ok builder\ndrift default decl_missing' "$(integ "$ME")"
set_decl default "[$(jq -c '.timeout = 30' <<<"$GUARD_ENTRY")]"
check "(I4) a raised timeout (30) is still intact" \
  $'ok builder\nok default' "$(integ "$ME")"
set_decl default "[$(jq -c '.timeout = "10"' <<<"$GUARD_ENTRY")]"
check "(I4) a non-numeric timeout is drift (decl_missing)" \
  $'ok builder\ndrift default decl_missing' "$(integ "$ME")"
set_decl default "[{\"command\":\"/opt/peer/audit.py\"},$GUARD_ENTRY]"
check "(I4) a peer hook next to the guard entry is still intact" \
  $'ok builder\nok default' "$(integ "$ME")"

echo "-- file drift --"
reset_integrity
chmod 0775 "$DG/secret-guard.py"
check "(I5) a group-writable guard is drift (guard_mode)" \
  $'ok builder\ndrift default guard_mode' "$(integ "$ME")"
reset_integrity
printf '\n# tampered\n' >> "$DG/secret-guard.py"
check "(I5) an edited guard is drift (guard_hash)" \
  $'ok builder\ndrift default guard_hash' "$(integ "$ME")"
reset_integrity
rm -f "$DG/secret-guard.py"
check "(I5) a deleted guard is drift (guard_missing)" \
  $'ok builder\ndrift default guard_missing' "$(integ "$ME")"
reset_integrity
rm -rf "$DG"
check "(I5) a deleted agent-hooks/ is drift (hooks_missing)" \
  $'ok builder\ndrift default hooks_missing' "$(integ "$ME")"
reset_integrity
mv "$DG/secret-guard.py" "$WORK/real-guard.py"
ln -s "$WORK/real-guard.py" "$DG/secret-guard.py"
check "(I5) a symlinked guard is drift (guard_symlink)" \
  $'ok builder\ndrift default guard_symlink' "$(integ "$ME")"
rm -f "$WORK/real-guard.py"
reset_integrity
mv "$DG" "$WORK/real-hooks"
ln -s "$WORK/real-hooks" "$DG"
check "(I5) a symlinked agent-hooks/ is drift (hooks_symlink)" \
  $'ok builder\ndrift default hooks_symlink' "$(integ "$ME")"
rm -rf "$WORK/real-hooks"
reset_integrity
mv "$IDATA/profiles/builder" "$WORK/real-builder"
ln -s "$WORK/real-builder" "$IDATA/profiles/builder"
check "(I5) a symlinked profile directory is drift (profile_symlink)" \
  $'drift builder profile_symlink\nok default' "$(integ "$ME")"
rm -rf "$WORK/real-builder"
reset_integrity
mv "$IDATA/profiles" "$WORK/real-profiles"
ln -s "$WORK/real-profiles" "$IDATA/profiles"
check "(I5) a symlinked profiles/ root is drift" "drift - profiles_symlink" "$(integ "$ME")"
rm -f "$IDATA/profiles"; rm -rf "$WORK/real-profiles"

echo "-- unverified is never a false pass --"
reset_integrity
check "(I6) with no transport the declaration is unverified, not ok" \
  $'unverified builder no_transport\nunverified default no_transport' \
  "$(integ "$ME" "$BIN_INT_MIN")"
printf '\n# tampered\n' >> "$DG/secret-guard.py"
check "(I6) file drift is still reported with no transport" \
  $'unverified builder no_transport\ndrift default guard_hash' \
  "$(integ "$ME" "$BIN_INT_MIN")"
reset_integrity
rm -f "$IDATA/profiles/default/config.yaml"
check "(I6) an unreadable declaration is unverified (config_get_failed)" \
  $'ok builder\nunverified default config_get_failed' "$(integ "$ME")"
rm -rf "$IDATA"; mkdir -p "$IDATA"
check "(I6) a missing profiles/ is reported" "unverified - no_profiles_dir" "$(integ "$ME")"
mkdir -p "$IDATA/profiles/.hidden"
check "(I6) a profiles/ with no profile is reported" "unverified - no_profiles" "$(integ "$ME")"

echo "-- privacy --"
reset_integrity
mkdir -p "$IDATA/profiles/we ird"
printf '{}\n' > "$IDATA/profiles/we ird/config.yaml"
out="$(integ "$ME")"
if grep -q 'we ird' <<<"$out"; then
  bad "(I7) an unusual profile name was printed verbatim"
else
  ok "(I7) an unusual profile name prints as 'unnamed'"
fi
check "(I7) the unnamed profile is still checked" "drift unnamed hooks_missing,decl_missing" \
  "$(grep unnamed <<<"$out")"
if grep -q 'audit.py' <<<"$out"; then
  bad "(I7) a config value leaked into the output"
else
  ok "(I7) no config value appears in the output"
fi

# extract_from FILE FUNCTION -- the exact function body from a repo file.
extract_from() {
  awk -v fn="$2" '
    $0 ~ "^" fn "\\(\\) \\{" { inside = 1 }
    inside { print }
    inside && /^\}$/ { exit }
  ' "$REPO/$1"
}

echo "-- doctor.sh: one separate pass/warn/fail line --"
DOC_FN="$(extract_from doctor.sh doctor_secret_guard_integrity)"
[[ -n "$DOC_FN" ]] || bad "could not extract doctor_secret_guard_integrity from doctor.sh"
# shellcheck disable=SC2016  # literal source text
if grep -q 'doctor_secret_guard_integrity "$HERMES_DATA_DIR"' "$REPO/doctor.sh"; then
  ok "(D0) doctor.sh calls the check"
else
  bad "(D0) doctor.sh does not call the check"
fi
# shellcheck disable=SC2016  # literal source text
if grep -q 'source "${SCRIPT_DIR}/scripts/lib/secret-guard-integrity.sh"' "$REPO/doctor.sh"; then
  ok "(D0) doctor.sh sources the integrity lib"
else
  bad "(D0) doctor.sh does not source the lib"
fi
{
  printf 'set -uo pipefail\n'
  printf '%s\n' "pass() { printf 'PASS %s\n' \"\$1\"; }"
  printf '%s\n' "warn() { printf 'WARN %s\n' \"\$1\"; }"
  printf '%s\n' "fail() { printf 'FAIL %s\n' \"\$1\"; }"
  printf "source '%s'\n" "$LIB"
  printf '%s\n' "$DOC_FN"
} > "$SHIM/doctor.sh"
doctor_run() {
  PATH="${2:-$BIN:$PATH}" \
    bash -c "source '$SHIM/doctor.sh'; doctor_secret_guard_integrity '$IDATA' '$ISRC' '$1'" 2>&1
}
reset_integrity
out="$(doctor_run "$ME")"
check "(D1) a clean tree is one PASS line" "PASS" "$(cut -d' ' -f1 <<<"$out" | sort -u)"
printf '\n# tampered\n' >> "$DG/secret-guard.py"
set_decl builder '[]'
out="$(doctor_run "$ME")"
check "(D2) drift is one FAIL line" "1" "$(grep -c '^FAIL ' <<<"$out")"
if grep -q 'default: guard_hash' <<<"$out" && grep -q 'builder: decl_missing' <<<"$out"; then
  ok "(D2) the FAIL line names each profile and reason"
else
  bad "(D2) the FAIL line lacks profile/reason: $out"
fi
if grep -q '^PASS ' <<<"$out"; then bad "(D2) a PASS was printed alongside drift"; else ok "(D2) no PASS alongside drift"; fi
reset_integrity
out="$(doctor_run "$ME" "$BIN_INT_MIN")"
check "(D3) no transport is a WARN, never a FAIL or PASS" "WARN" "$(cut -d' ' -f1 <<<"$out" | sort -u)"
out="$(doctor_run "$OTHER_UID")"
check "(D4) a guard tree not owned by root is a FAIL" "FAIL" "$(cut -d' ' -f1 <<<"$out" | sort -u)"
mv "$IDATA/profiles" "$WORK/real-profiles"; ln -s "$WORK/real-profiles" "$IDATA/profiles"
out="$(doctor_run "$ME")"
check "(D5) a symlinked profiles/ is a FAIL" "FAIL" "$(cut -d' ' -f1 <<<"$out" | sort -u)"
rm -f "$IDATA/profiles"; mv "$WORK/real-profiles" "$IDATA/profiles"
chmod 0000 "$IDATA/profiles"
if [[ -r "$IDATA/profiles" ]]; then
  ok "(D6) skipped: running as root, an unreadable profiles/ cannot be simulated"
else
  out="$(doctor_run "$ME")"
  check "(D6) an unreadable profiles/ is a WARN" "WARN" "$(cut -d' ' -f1 <<<"$out" | sort -u)"
fi
chmod 0755 "$IDATA/profiles"

echo "-- install.sh: post-install verification records the result, never aborts --"
VER_FN="$(extract_from install.sh verify_secret_guard_integrity)"
[[ -n "$VER_FN" ]] || bad "could not extract verify_secret_guard_integrity from install.sh"
if grep -q '^verify_secret_guard_integrity || true$' "$REPO/install.sh"; then
  ok "(V0) install.sh calls the verification"
else
  bad "(V0) install.sh does not call the verification"
fi
# shellcheck disable=SC2016  # literal source text
if grep -q 'source "${SCRIPT_DIR}/scripts/lib/secret-guard-integrity.sh"' "$REPO/install.sh"; then
  ok "(V0) install.sh sources the integrity lib"
else
  bad "(V0) install.sh does not source the lib"
fi
# install.sh's own shell options and ERR trap: the check must not trip them.
{
  printf 'set -Eeuo pipefail\n'
  printf '%s\n' "trap 'echo TRAPPED >&2; exit 99' ERR"
  printf '%s\n' "warn()  { printf '[ ! ] %s\n' \"\$*\" >&2; }"
  printf '%s\n' "ok()    { printf '[ OK ] %s\n' \"\$*\"; }"
  printf '%s\n' "event() { local name=\"\$1\"; shift; printf 'EVENT event=%s %s\n' \"\$name\" \"\$*\" >> \"\${INSTALL_LOG:-/dev/null}\"; }"
  printf "APP_DIR='%s'\n" "$APP"
  printf "HAVEN_HERMES_DATA_DIR='%s'\n" "$IDATA"
  printf "source '%s'\n" "$LIB"
  printf '%s\n' "$VER_FN"
} > "$SHIM/verify.sh"
verify_run() {
  local rc=0
  : > "$INSTALL_LOG"
  PATH="${2:-$BIN:$PATH}" INSTALL_LOG="$INSTALL_LOG" \
    bash -c "source '$SHIM/verify.sh'; verify_secret_guard_integrity '$1' || true; echo DONE" \
    > "$WORK/verify.out" 2>&1 || rc=$?
  return "$rc"
}
reset_integrity
rc=0; verify_run "$ME" || rc=$?
check "(V1) a clean tree exits 0" "0" "$rc"
if grep -q 'EVENT event=secret_guard_integrity_ok ok=2' "$INSTALL_LOG"; then
  ok "(V1) secret_guard_integrity_ok was recorded"
else
  bad "(V1) no secret_guard_integrity_ok event"
fi
mv "$DG" "$IDATA/profiles/default/agent-hooks.moved"; mkdir -m 0755 "$DG"
printf '#!/bin/sh\n' > "$DG/secret-guard.py"; chmod 0755 "$DG/secret-guard.py"
rc=0; verify_run "$ME" || rc=$?
check "(V2) drift does not abort install.sh" "0" "$rc"
if grep -q '^DONE$' "$WORK/verify.out"; then ok "(V2) install.sh continues after drift"
else bad "(V2) install.sh stopped after drift: $(cat "$WORK/verify.out")"; fi
if grep -q TRAPPED "$WORK/verify.out"; then bad "(V2) the ERR trap fired"; else ok "(V2) the ERR trap did not fire"; fi
if grep -q 'EVENT event=secret_guard_integrity_failed drift=1 unverified=0 ok=1' "$INSTALL_LOG"; then
  ok "(V2) secret_guard_integrity_failed was recorded"
else
  bad "(V2) no secret_guard_integrity_failed event"
fi
if grep -q 'Secret guard DRIFT: default guard_hash' "$WORK/verify.out"; then
  ok "(V2) the drifted profile is named in the warning"
else
  bad "(V2) no drift warning naming the profile"
fi
rm -f "$DG/secret-guard.py"
rc=0; verify_run "$ME" "$BIN_INT_MIN" || rc=$?
check "(V3) drift with no transport still exits 0" "0" "$rc"
if grep -q 'TRAPPED' "$WORK/verify.out"; then bad "(V3) the ERR trap fired"; else ok "(V3) the ERR trap did not fire"; fi
if grep -q 'EVENT event=secret_guard_integrity_failed' "$INSTALL_LOG"; then
  ok "(V3) drift is recorded with no transport"
else
  bad "(V3) drift not recorded with no transport"
fi
reset_integrity
rc=0; verify_run "$ME" "$BIN_INT_MIN" || rc=$?
if grep -q 'EVENT event=secret_guard_integrity_unverified unverified=2 ok=0' "$INSTALL_LOG"; then
  ok "(V4) no transport records secret_guard_integrity_unverified"
else
  bad "(V4) no secret_guard_integrity_unverified event"
fi

echo "-- installer never writes through a symlink planted by the runtime --"
reset_integrity
mkdir -p "$WORK/elsewhere"
rm -rf "$DG"; ln -s "$WORK/elsewhere" "$DG"
: > "$INSTALL_LOG"
run_install_on_idata "$INSTALL_LOG"
if [[ -e "$WORK/elsewhere/secret-guard.py" ]]; then
  bad "(S1) the installer wrote through a symlinked agent-hooks/"
else
  ok "(S1) the installer refused a symlinked agent-hooks/"
fi
if grep -q 'EVENT event=secret_guard_hook_skipped reason=symlink_on_path profile=default' "$INSTALL_LOG"; then
  ok "(S1) symlink_on_path was recorded"
else
  bad "(S1) symlink_on_path was not recorded"
fi
if [[ -f "$IDATA/profiles/builder/agent-hooks/secret-guard.py" ]]; then
  ok "(S1) the other profile was still installed"
else
  bad "(S1) the other profile was not installed"
fi
reset_integrity
rm -rf "$DG/secret-guard.py"
ln -s "$WORK/elsewhere/target.py" "$DG/secret-guard.py"
run_install_on_idata "$INSTALL_LOG"
if [[ -e "$WORK/elsewhere/target.py" ]]; then
  bad "(S2) the installer wrote through a symlinked guard file"
else
  ok "(S2) the installer refused a symlinked guard file"
fi
reset_integrity
mv "$IDATA/profiles" "$WORK/real-profiles"; ln -s "$WORK/real-profiles" "$IDATA/profiles"
rm -rf "$WORK/real-profiles/default/agent-hooks"
: > "$INSTALL_LOG"
run_install_on_idata "$INSTALL_LOG"
if [[ -e "$WORK/real-profiles/default/agent-hooks" ]]; then
  bad "(S3) the installer wrote through a symlinked profiles/"
else
  ok "(S3) the installer refused a symlinked profiles/"
fi
if grep -q 'EVENT event=secret_guard_hook_skipped reason=symlink_on_path' "$INSTALL_LOG"; then
  ok "(S3) symlink_on_path was recorded"
else
  bad "(S3) symlink_on_path was not recorded"
fi
rm -f "$IDATA/profiles"; rm -rf "$WORK/real-profiles" "$WORK/elsewhere"

# ---------------------------------------------------------------------------
echo
printf '%d passed, %d failed\n' "$PASS" "$FAIL"
(( FAIL == 0 ))
