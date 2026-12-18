#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-secret-guard.sh
# PURPOSE (plain English):
#   Offline tests for the pre_tool_call secret guard
#   (hermes/agent-hooks/secret-guard.py), for the image layer that ships it
#   (hermes/managed/, ADR-0010 option B, #365), and for the read-only check,
#   doctor line and deploy step that verify that layer.
#
#   Fully offline: NO network, NO real ~/.hermes, NO container. `docker` is a
#   stub on PATH that maps the check's read-only exec calls onto a fixture
#   container root and fixture `config get` answers. Everything happens in a
#   mktemp directory that is removed on exit.
#
# WHAT IS PROVEN:
#   Block paths      a secret-file argument, an env-dump command, a
#                    secret-harvest shell command -> {"action":"block"} exit 0
#   Allow path       a benign payload -> {} exit 0
#   FAIL-CLOSED      malformed JSON, non-object JSON, empty stdin, wrong
#                    hook_event_name, missing tool_name, non-dict tool_input
#                    -> {"action":"block"} exit 2
#   Layer files      hermes/managed/config.yaml declares exactly the managed
#                    entry the check expects (isolated interpreter, '.*',
#                    fail_closed, timeout 10) with consent pinned;
#                    managed.env pins the process settings; the managed-scope
#                    patch drops every environment input; install.sh no longer
#                    places or declares a per-profile guard or asks for consent
#   Integrity        scripts/lib/secret-guard-integrity.sh: a clean layer and
#                    profiles are ok; a missing, symlinked, edited,
#                    wrongly-owned or writable layer part is DRIFT; a managed
#                    directory that follows the environment is DRIFT; a
#                    weakened, extended or missing profile entry and missing
#                    consent are DRIFT; no transport, unreadable metadata, an
#                    unreadable profile or a missing tracked file is
#                    UNVERIFIED, never ok; profile names and config values are
#                    not leaked; every docker call is read-only, as the
#                    container's own user
#   Doctor           doctor_secret_guard_integrity: one PASS; one FAIL naming
#                    the layer and profile reasons; WARN when it cannot decide
#   Deploy           verify_secret_guard_integrity and
#                    remove_legacy_secret_guard_copies under install.sh's
#                    set -Eeuo pipefail + ERR trap: events recorded, never
#                    aborts; legacy per-profile copies are removed only after
#                    an ok check, only the exact owned file and empty
#                    directory, never through a symlink, never a dot profile,
#                    never another owner's; drift or unverified keeps them
#                    (rollback); consent is warned about only when missing
#
# The container-level evidence (a real image, the runtime uid, gateway and
# WebUI) is not offline; see the PR for the scratch-container run.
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
# The managed layer files (ADR-0010 option B, #365).
# ---------------------------------------------------------------------------
echo
echo "== managed layer files =="
LIB="$REPO/scripts/lib/secret-guard-integrity.sh"
# shellcheck source=scripts/lib/secret-guard-integrity.sh
source "$LIB"
MCFG="$REPO/hermes/managed/config.yaml"
MENV="$REPO/hermes/managed/managed.env"
rc=0
python3 - "$MCFG" "$SECRET_GUARD_MANAGED_HOOKS" "$SECRET_GUARD_IMAGE_PATH" <<'PY' || rc=$?
import json, shlex, sys, yaml
cfg = yaml.safe_load(open(sys.argv[1]))
want = json.loads(sys.argv[2])
assert set(cfg) == {"hooks", "hooks_auto_accept"}, sorted(cfg)
assert set(cfg["hooks"]) == {"pre_tool_call"}, sorted(cfg["hooks"])
assert cfg["hooks"]["pre_tool_call"] == want, "managed list differs from the integrity lib"
assert cfg["hooks_auto_accept"] is True
(entry,) = want
argv = shlex.split(entry["command"])
assert argv == ["/usr/local/bin/python3", "-I", sys.argv[3]], argv
assert entry["matcher"] == ".*" and entry["fail_closed"] is True and entry["timeout"] == 10
PY
check "(M1) config.yaml declares exactly the lib's managed entry, isolated interpreter, consent pinned" "0" "$rc"
check "(M2) managed.env pins safe mode off and blanks the loader variables" \
  $'HERMES_SAFE_MODE=0\nLD_PRELOAD=\nLD_AUDIT=\nLD_LIBRARY_PATH=' "$(cat "$MENV")"
if grep -q 'install_secret_guard_hook\|config set hooks.pre_tool_call\|Grant consent per profile' "$REPO/install.sh"; then
  bad "(M3) install.sh still places, declares or asks consent for a per-profile guard"
else
  ok "(M3) install.sh no longer places, declares or asks consent for a per-profile guard"
fi
PATCH="$REPO/hermes/patches/0002-haven-managed-scope-dir.patch"
if grep -q '^-    override = os.environ.get("HERMES_MANAGED_DIR"' "$PATCH" &&
   grep -q '^-    elif _under_pytest():' "$PATCH" &&
   ! grep -q '^+.*os.environ' "$PATCH"; then
  ok "(M4) the managed-scope patch drops every environment input to the managed directory"
else
  bad "(M4) the managed-scope patch does not drop the environment inputs"
fi

# ---------------------------------------------------------------------------
# Integrity check: a fixture container root behind a stub docker.
# ---------------------------------------------------------------------------
echo
echo "== integrity check (image layer, stub docker) =="
ME="$(id -u)"
APP="$WORK/app"
CTR="$WORK/ctr"
CFG="$WORK/cfg"
DATA="$WORK/data"
BIN="$WORK/bin"
mkdir -p "$APP/hermes/agent-hooks" "$APP/hermes/managed" "$CFG" "$BIN"
cp "$GUARD" "$APP/hermes/agent-hooks/secret-guard.py"
cp "$MCFG" "$MENV" "$APP/hermes/managed/"

reset_ctr() {
  local p
  if [[ -d "$CTR" ]]; then chmod -R u+w "${CTR:?}"; fi
  rm -rf "${CTR:?}" "${DATA:?}" "${CFG:?}"
  mkdir -p "$CTR/etc/hermes" "$CTR/opt/haven/agent-hooks" "$CFG"
  cp "$MCFG" "$CTR/etc/hermes/config.yaml"
  cp "$MENV" "$CTR/etc/hermes/.env"
  cp "$GUARD" "$CTR/opt/haven/agent-hooks/secret-guard.py"
  chmod 0755 "$CTR/etc/hermes" "$CTR/opt/haven" "$CTR/opt/haven/agent-hooks"
  chmod 0644 "$CTR/etc/hermes/config.yaml" "$CTR/etc/hermes/.env"
  chmod 0555 "$CTR/opt/haven/agent-hooks/secret-guard.py"
  for p in default alpha; do
    printf '%s\n' "$SECRET_GUARD_MANAGED_HOOKS" > "$CFG/$p.hooks"
    printf 'true\n' > "$CFG/$p.accept"
  done
  # default is the root; alpha is a named profile. A dot profile, a named
  # `default` and a plain file are not checked.
  mkdir -p "$DATA/profiles/alpha" "$DATA/profiles/.hidden" "$DATA/profiles/default"
  : > "$DATA/profiles/stray-file"
  : > "$WORK/docker.argv"
  rm -f "$WORK/layer.fail"
  export DOCKER_RUNNING=true OVERRIDE_BREAKS=0
}

# Stub docker. `inspect` answers from DOCKER_RUNNING. `exec` maps the three
# read-only commands the lib uses onto the fixture: the metadata script runs
# against CTR, sha256sum hashes the CTR copy, and `config get` answers from
# CFG/<profile>.hooks|.accept (a CFG/<profile>.fail file makes it error). With
# OVERRIDE_BREAKS=1 an -e HERMES_MANAGED_DIR=... makes the managed entry
# disappear, as an unpatched Hermes does. Every argv is logged.
cat > "$BIN/docker" <<'STUB'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "$WORK/docker.argv"
if [[ "$1" == inspect ]]; then printf '%s\n' "${DOCKER_RUNNING:-false}"; exit 0; fi
[[ "$1" == exec ]] || exit 99
shift
override=0
while [[ "$1" == -e ]]; do
  [[ "$2" == HERMES_MANAGED_DIR=* ]] && override=1
  shift 2
done
[[ "$1" == hermes-agent ]] || exit 98
shift
case "$1" in
  /bin/sh)
    [[ -f "$WORK/layer.fail" ]] && exit 1
    script="$3"; shift 4
    mapped=()
    for p in "$@"; do mapped+=("$CTR$p"); done
    exec /bin/sh -c "${script//\/usr\/bin\/stat/stat}" sh "${mapped[@]}" ;;
  /usr/bin/sha256sum)
    sha256sum -- "$CTR$3" 2>/dev/null | sed "s#$CTR##" ;;
  /opt/hermes-agent/.hermes/bin/hermes)
    profile="$3" key="$6"
    [[ "$5" == get && "$7" == --json ]] || exit 97
    [[ -f "$CFG/$profile.fail" ]] && { echo "boom"; exit 3; }
    if [[ "$key" == hooks.pre_tool_call ]]; then
      if (( override && OVERRIDE_BREAKS )); then echo "Config key not set: hooks.pre_tool_call"; exit 1; fi
      [[ -f "$CFG/$profile.hooks" ]] || { echo "Config key not set: hooks.pre_tool_call"; exit 1; }
      cat "$CFG/$profile.hooks"
    else
      [[ -f "$CFG/$profile.accept" ]] || { echo "Config key not set: hooks_auto_accept"; exit 1; }
      cat "$CFG/$profile.accept"
    fi ;;
  *) exit 96 ;;
esac
STUB
chmod +x "$BIN/docker"
export WORK CTR CFG

integ() { PATH="$BIN:$PATH" secret_guard_integrity "$DATA" "$APP" "${1:-$ME}"; }

reset_ctr
check "(I1) a clean layer and profiles are ok; dot, named-default and non-directory entries are skipped" \
  $'ok -\nok default\nok alpha' "$(integ)"
DOCKER_RUNNING=false
check "(I2) hermes-agent not running is unverified, never ok" "unverified - no_transport" "$(integ)"
check "(I2) no docker at all is unverified" "unverified - no_transport" \
  "$(PATH="/usr/bin:/bin" secret_guard_integrity "$DATA" "$APP" "$ME")"
reset_ctr
chmod u+w "$CTR/opt/haven/agent-hooks/secret-guard.py"
printf '# planted\n' >> "$CTR/opt/haven/agent-hooks/secret-guard.py"
chmod 0555 "$CTR/opt/haven/agent-hooks/secret-guard.py"
check "(I3) an edited guard is guard_hash drift" "drift - guard_hash" "$(integ | head -1)"
reset_ctr
mv "$CTR/opt/haven/agent-hooks/secret-guard.py" "$WORK/real-guard.py"
ln -s "$WORK/real-guard.py" "$CTR/opt/haven/agent-hooks/secret-guard.py"
check "(I4) a symlinked guard is guard_symlink drift" "drift - guard_symlink" "$(integ | head -1)"
rm -f "$CTR/opt/haven/agent-hooks/secret-guard.py" "$WORK/real-guard.py"
check "(I4) a missing guard is guard_missing drift" "drift - guard_missing" "$(integ | head -1)"
reset_ctr
chmod 0775 "$CTR/etc/hermes"; chmod 0666 "$CTR/etc/hermes/config.yaml"; chmod 0777 "$CTR/opt/haven"
check "(I5) writable layer modes are drift" "drift - etc_dir_mode,managed_config_mode,haven_dir_mode" "$(integ | head -1)"
reset_ctr
check "(I6) a layer not owned by root is drift in every part" \
  "drift - etc_dir_owner,managed_config_owner,managed_env_owner,haven_dir_owner,hooks_dir_owner,guard_owner" \
  "$(integ 0 | head -1)"
reset_ctr
printf 'HERMES_SAFE_MODE=1\n' > "$CTR/etc/hermes/.env"
printf 'hooks: {}\n' > "$CTR/etc/hermes/config.yaml"
check "(I7) edited managed files are hash drift" "drift - managed_config_hash,managed_env_hash" "$(integ | head -1)"
reset_ctr
mv "$CTR/etc/hermes" "$WORK/decoy"; ln -s "$WORK/decoy" "$CTR/etc/hermes"
check "(I7) a symlinked /etc/hermes is drift and its files are not hashed through it" \
  "drift - etc_dir_symlink" "$(integ | head -1 | cut -d, -f1)"
rm -f "$CTR/etc/hermes"; rm -rf "${WORK:?}/decoy"
reset_ctr
OVERRIDE_BREAKS=1
check "(I8) a managed directory that follows the environment is dir_override drift" \
  "drift - dir_override" "$(integ | head -1)"
reset_ctr
printf '%s\n' '[{"command":"/usr/local/bin/python3 -I /opt/haven/agent-hooks/secret-guard.py","matcher":".*","timeout":10,"fail_closed":false}]' > "$CFG/alpha.hooks"
check "(I9) a weakened entry is managed_entry_missing" "drift alpha managed_entry_missing" "$(integ | grep alpha)"
jq -c '. + [{"command":"/x","matcher":".*"}]' <<<"$SECRET_GUARD_MANAGED_HOOKS" > "$CFG/alpha.hooks"
check "(I9) an extra hook means the managed list was not applied" "drift alpha managed_entry_missing" "$(integ | grep alpha)"
rm -f "$CFG/alpha.hooks"; printf 'false\n' > "$CFG/alpha.accept"
check "(I9) no entry and no consent are both named" "drift alpha managed_entry_missing,consent_missing" "$(integ | grep alpha)"
rm -f "$CFG/default.accept"
check "(I9) a key that is not set is consent_missing for default" "drift default consent_missing" "$(integ | grep default)"
reset_ctr
: > "$CFG/alpha.fail"
check "(I10) an unreadable profile config is unverified, never ok" "unverified alpha config_get_failed" "$(integ | grep alpha)"
reset_ctr
rm -f "$APP/hermes/managed/managed.env"
check "(I11) a missing tracked file is unverified" "unverified - source_missing" "$(integ | head -1)"
cp "$MENV" "$APP/hermes/managed/"
reset_ctr
mkdir -p "$DATA/profiles/bad name;x"
printf '%s\n' "$SECRET_GUARD_MANAGED_HOOKS" > "$CFG/bad name;x.hooks"; printf 'true\n' > "$CFG/bad name;x.accept"
out="$(integ)"
check "(I12) an odd profile name prints as unnamed" "ok unnamed" "$(grep unnamed <<<"$out")"
if grep -q 'python3\|true' <<<"$out"; then bad "(I12) config values were printed"; else ok "(I12) no config values printed"; fi
if grep -Eq -- '(^| )-u( |$)|--user|config set|--privileged' "$WORK/docker.argv"; then
  bad "(I13) the check ran something other than read-only commands as the container user"
else
  ok "(I13) every docker call is read-only and runs as the container's own user"
fi
reset_ctr
mv "$DATA/profiles" "$WORK/real-profiles"; ln -s "$WORK/real-profiles" "$DATA/profiles"
check "(I14) a symlinked profiles/ is unverified; default is still checked" \
  $'ok -\nok default\nunverified - profiles_unreadable' "$(integ)"
rm -f "$DATA/profiles"; rm -rf "${WORK:?}/real-profiles"
reset_ctr
: > "$WORK/layer.fail"
check "(I15) unreadable layer metadata is unverified" "unverified - layer_unreadable" "$(integ | head -1)"

# ---------------------------------------------------------------------------
# doctor.sh and install.sh wrappers: the exact function bodies, extracted.
# ---------------------------------------------------------------------------
extract_function() {
  local file="$1" name="$2"
  awk -v fn="$name" '
    $0 ~ "^" fn "\\(\\) \\{" { inside = 1 }
    inside { print }
    inside && /^\}$/ { exit }
  ' "$file"
}

echo
echo "== doctor wrapper =="
DOC_FN="$(extract_function "$REPO/doctor.sh" doctor_secret_guard_integrity)"
[[ -n "$DOC_FN" ]] || bad "could not extract doctor_secret_guard_integrity"
cat > "$WORK/doctor-shim.sh" <<EOF
pass() { printf 'PASS %s\n' "\$1"; }
warn() { printf 'WARN %s\n' "\$1"; }
fail() { printf 'FAIL %s\n' "\$1"; }
source "$LIB"
$DOC_FN
EOF
doc() { PATH="$BIN:$PATH" bash -c "source '$WORK/doctor-shim.sh'; doctor_secret_guard_integrity '$DATA' '$APP' '${1:-$ME}'"; }
reset_ctr
check "(D1) one PASS line when intact" \
  "PASS Secret guard in force from the image layer in 2 profile(s): root-owned, tracked hashes, managed fail-closed entry and consent" "$(doc)"
printf 'x: 1\n' >> "$CTR/etc/hermes/config.yaml"; printf 'false\n' > "$CFG/alpha.accept"
check "(D2) one FAIL naming the layer and the profile" \
  "FAIL Secret guard DRIFT: image layer: managed_config_hash; alpha: consent_missing" "$(doc)"
reset_ctr; DOCKER_RUNNING=false
check "(D3) WARN, never PASS, with hermes-agent stopped" "WARN Secret guard not checked: hermes-agent is not running" "$(doc)"
reset_ctr; : > "$CFG/alpha.fail"
check "(D4) WARN, never PASS, when a profile cannot be read" "WARN Secret guard check incomplete: alpha: config_get_failed" "$(doc)"
reset_ctr; : > "$WORK/layer.fail"
check "(D5) WARN, never PASS, when the layer cannot be read" "WARN Secret guard check incomplete: layer_unreadable" "$(doc)"

echo
echo "== deploy: verify, then remove legacy copies =="
{
  printf 'set -Eeuo pipefail\n'
  printf 'trap '"'"'echo TRAPPED'"'"' ERR\n'
  printf 'warn()  { printf "[ ! ] %%s\\n" "$*"; }\n'
  printf 'ok()    { printf "[ OK ] %%s\\n" "$*"; }\n'
  printf 'event() { local name="$1"; shift; printf "EVENT event=%%s %%s\\n" "$name" "$*" >> "$INSTALL_LOG"; }\n'
  printf 'source %q\n' "$LIB"
  printf 'APP_DIR=%q\nHAVEN_HERMES_DATA_DIR=%q\n' "$APP" "$DATA"
  extract_function "$REPO/install.sh" verify_secret_guard_integrity
  extract_function "$REPO/install.sh" _legacy_guard_find
  extract_function "$REPO/install.sh" remove_legacy_secret_guard_copies
} > "$WORK/deploy-shim.sh"
INSTALL_LOG="$WORK/install.log"
export INSTALL_LOG
deploy_run() {
  : > "$INSTALL_LOG"
  PATH="$BIN:$PATH" bash -c "source '$WORK/deploy-shim.sh'
    verify_secret_guard_integrity '$ME' || true
    echo \"STATUS=\$SECRET_GUARD_INTEGRITY\"
    remove_legacy_secret_guard_copies '${1:-$ME}' || true
    echo DONE" > "$WORK/deploy.out" 2>&1
}
legacy() {
  local p
  for p in "$@"; do
    mkdir -p "$DATA/profiles/$p/agent-hooks"
    cp "$GUARD" "$DATA/profiles/$p/agent-hooks/secret-guard.py"
    chmod 0755 "$DATA/profiles/$p/agent-hooks" "$DATA/profiles/$p/agent-hooks/secret-guard.py"
  done
}
reset_ctr
legacy alpha .hidden
mkdir -p "$DATA/profiles/beta/agent-hooks"; cp "$GUARD" "$DATA/profiles/beta/agent-hooks/secret-guard.py"
printf 'keep\n' > "$DATA/profiles/beta/agent-hooks/notes.txt"
rm -rf "${WORK:?}/outside"
mkdir -p "$WORK/outside/agent-hooks"; cp "$GUARD" "$WORK/outside/agent-hooks/secret-guard.py"
ln -s "$WORK/outside" "$DATA/profiles/linked"
mkdir -p "$DATA/profiles/gamma"; ln -s "$WORK/outside/agent-hooks" "$DATA/profiles/gamma/agent-hooks"
mkdir -p "$DATA/profiles/delta/agent-hooks/secret-guard.py"
for p in beta linked gamma delta; do
  printf '%s\n' "$SECRET_GUARD_MANAGED_HOOKS" > "$CFG/$p.hooks"; printf 'true\n' > "$CFG/$p.accept"
done
deploy_run
check "(V1) a clean layer verifies" "STATUS=ok" "$(grep STATUS "$WORK/deploy.out")"
if grep -q 'EVENT event=secret_guard_integrity_ok ok=6' "$INSTALL_LOG"; then ok "(V1) secret_guard_integrity_ok recorded"
else bad "(V1) no secret_guard_integrity_ok event: $(cat "$INSTALL_LOG")"; fi
if [[ ! -e "$DATA/profiles/alpha/agent-hooks" ]]; then ok "(V2) the legacy copy and its empty directory are removed"
else bad "(V2) the legacy copy was not removed"; fi
if [[ -f "$DATA/profiles/.hidden/agent-hooks/secret-guard.py" ]]; then ok "(V2) a dot profile is left alone"
else bad "(V2) a dot profile was touched"; fi
if [[ ! -e "$DATA/profiles/beta/agent-hooks/secret-guard.py" && -f "$DATA/profiles/beta/agent-hooks/notes.txt" ]]; then
  ok "(V2) a directory holding other files keeps them and stays"
else bad "(V2) beta's agent-hooks/ was mishandled"; fi
if [[ -f "$WORK/outside/agent-hooks/secret-guard.py" && -L "$DATA/profiles/linked" && -L "$DATA/profiles/gamma/agent-hooks" ]]; then
  ok "(V3) nothing is removed through a symlinked profile or agent-hooks/"
else bad "(V3) a removal followed a symlink"; fi
if [[ -d "$DATA/profiles/delta/agent-hooks/secret-guard.py" ]]; then ok "(V3) a directory named like the guard is left alone"
else bad "(V3) a non-file guard path was removed"; fi
if grep -q 'EVENT event=secret_guard_legacy_remove_failed removed=3 left=2' "$INSTALL_LOG"; then
  ok "(V4) the leftover directories are reported, not forced"
else bad "(V4) unexpected removal event: $(grep legacy "$INSTALL_LOG")"; fi
if grep -q TRAPPED "$WORK/deploy.out" || ! grep -q '^DONE$' "$WORK/deploy.out"; then
  bad "(V4) the deploy aborted or the ERR trap fired: $(cat "$WORK/deploy.out")"
else ok "(V4) the ERR trap did not fire and the deploy continued"; fi
rm -f "$DATA/profiles/beta/agent-hooks/notes.txt"; rm -rf "${DATA:?}/profiles/delta"
deploy_run
if grep -q 'EVENT event=secret_guard_legacy_removed removed=1' "$INSTALL_LOG" && [[ ! -e "$DATA/profiles/beta/agent-hooks" ]]; then
  ok "(V5) a later deploy removes what is now removable"
else bad "(V5) second deploy: $(grep legacy "$INSTALL_LOG")"; fi
deploy_run
if grep -q legacy "$INSTALL_LOG"; then bad "(V5) a deploy with nothing left recorded a removal"
else ok "(V5) a deploy with nothing left is a no-op"; fi

reset_ctr; legacy alpha
chmod u+w "$CTR/opt/haven/agent-hooks/secret-guard.py"; printf '#\n' >> "$CTR/opt/haven/agent-hooks/secret-guard.py"
chmod 0555 "$CTR/opt/haven/agent-hooks/secret-guard.py"
deploy_run
check "(V6) drift fails the check" "STATUS=failed" "$(grep STATUS "$WORK/deploy.out")"
if [[ -f "$DATA/profiles/alpha/agent-hooks/secret-guard.py" ]]; then ok "(V6) legacy copies stay while the layer is drifted (rollback kept)"
else bad "(V6) legacy copies were removed despite drift"; fi
if grep -q 'EVENT event=secret_guard_integrity_failed drift=1 unverified=0 ok=2' "$INSTALL_LOG" &&
   grep -q 'Secret guard DRIFT: - guard_hash' "$WORK/deploy.out"; then ok "(V6) drift is recorded and named"
else bad "(V6) drift not recorded: $(cat "$INSTALL_LOG" "$WORK/deploy.out")"; fi
if grep -q TRAPPED "$WORK/deploy.out" || ! grep -q '^DONE$' "$WORK/deploy.out"; then bad "(V6) drift aborted the deploy"
else ok "(V6) drift never aborts the deploy"; fi

reset_ctr; legacy alpha; DOCKER_RUNNING=false
deploy_run
check "(V7) no transport is unverified" "STATUS=unverified" "$(grep STATUS "$WORK/deploy.out")"
if [[ -f "$DATA/profiles/alpha/agent-hooks/secret-guard.py" ]] && grep -q 'secret_guard_integrity_unverified unverified=1 ok=0' "$INSTALL_LOG"; then
  ok "(V7) legacy copies stay while unverified"
else bad "(V7) unverified run: $(cat "$INSTALL_LOG")"; fi

reset_ctr; legacy alpha; printf 'false\n' > "$CFG/alpha.accept"
deploy_run
if grep -q 'Hook consent is not in force for that profile' "$WORK/deploy.out"; then ok "(V8) missing consent gets its own warning"
else bad "(V8) no consent warning"; fi
reset_ctr; legacy alpha
deploy_run
if grep -qi 'consent' "$WORK/deploy.out"; then bad "(V8) a clean deploy still talks about consent"
else ok "(V8) a clean deploy prints no consent warning"; fi

reset_ctr; legacy alpha
: > "$INSTALL_LOG"
PATH="$BIN:$PATH" bash -c "source '$WORK/deploy-shim.sh'; SECRET_GUARD_INTEGRITY=ok; remove_legacy_secret_guard_copies 0" > "$WORK/deploy.out" 2>&1
if [[ -f "$DATA/profiles/alpha/agent-hooks/secret-guard.py" ]]; then ok "(V9) copies not owned by the expected uid are never removed"
else bad "(V9) a copy with another owner was removed"; fi
if [[ -d "$CTR" ]]; then chmod -R u+w "${CTR:?}"; fi

# ---------------------------------------------------------------------------
echo
printf '%d passed, %d failed\n' "$PASS" "$FAIL"
(( FAIL == 0 ))
