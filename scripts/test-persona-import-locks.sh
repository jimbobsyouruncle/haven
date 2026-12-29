#!/usr/bin/env bash
# Offline lock checks for scripts/persona-import-hermes-profile.sh (#583).
#
# The real importer, the real persona-hermes.sh launcher and the REAL
# provision-persona.sh (so its data-directory lock code) run from --apply and
# --rollback. Only Docker, the firewall, the key tool and the data worker are
# stubs. The worker stub does not copy anything: at the point where the copy
# would run it checks, from separate processes, that provisioning and deployment
# are still locked out. A private mount namespace gives the run its own /run,
# a root-controlled data directory, and a private account database; nothing on
# the host (Docker, /etc, R2, backups) is read or changed.
#
# Every importer run is wrapped in a timeout: a lock regression fails the test
# with "HANG" instead of hanging CI. The last case proves it by running a copy
# of the importer with the old exclusive data lock and requiring the timeout.
set -euo pipefail
scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ "${HAVEN_LOCKS_TEST_NS:-}" != 1 ]]; then
  if (( EUID == 0 )); then
    ns=(unshare --mount)
  else
    # A normal user needs a mapped ID range so the fixtures can own files as the persona.
    ns=(unshare --map-users=0:"$(id -u)":1 --map-users=1:100000:65535
        --map-groups=0:"$(id -g)":1 --map-groups=1:100000:65535 --mount)
  fi
  # shellcheck disable=SC2016 # Expanded by the child shell.
  exec "${ns[@]}" env HAVEN_LOCKS_TEST_NS=1 bash -c \
    'mount --make-rprivate / && mount -t tmpfs tmpfs /run && mount -t tmpfs tmpfs /mnt && exec bash "$0"' \
    "${BASH_SOURCE[0]}"
fi

scratch="$(mktemp -d)"
holders=()
cleanup() {
  local pid
  for pid in "${holders[@]}"; do kill "$pid" 2>/dev/null || true; done
  rm -rf -- "$scratch"
}
trap cleanup EXIT
tree="$scratch/tree" bin="$scratch/bin" data=/mnt/haven log="$scratch/calls.log"
mkdir -p "$tree/scripts" "$bin" "$scratch/personas"
cp -R "$scripts/lib" "$tree/scripts/lib"
cp -R "$scripts/../persona-apps" "$tree/persona-apps"
cp "$scripts/persona-import-hermes-profile.sh" "$scripts/persona-hermes.sh" "$scripts/provision-persona.sh" \
   "$scripts/persona-app-check.py" "$scripts/persona-matrix-hermes.py" "$scripts/matrix_record.py" "$tree/scripts/"

# A private account database with the persona's account (the real provisioner reads it).
printf 'root:x:0:0:root:/root:/bin/sh\nhaven-ciso:x:995:995::/nonexistent:/usr/sbin/nologin\n' > "$scratch/passwd"
printf 'root:x:0:\nhaven-ciso:x:995:\n' > "$scratch/group"
printf 'root:!:19000:0:99999:7:::\nhaven-ciso:!:19000::::::\n' > "$scratch/shadow"
for name in passwd group shadow; do mount --bind "$scratch/$name" "/etc/$name"; done

# A root-controlled data directory with one provisioned, encrypted-looking persona.
mkdir -m 0755 "$data" "$data/hermes_data" "$data/ciso_data"
chmod 0700 "$data/ciso_data"
for child in persona projects; do mkdir -m 0700 "$data/ciso_data/$child"; chown 995:995 "$data/ciso_data/$child"; done
printf 'ciso:995:995\n' > "$data/.persona-identities"
chmod 0600 "$data/.persona-identities"
printf 'PERSONA_ID=ciso\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n' > "$scratch/personas/ciso.env"
printf 'HAVEN_DATA_DIR=%s\n' "$data" > "$scratch/layout.env"

# Stubs: key status, firewall addresses and the data worker.
printf 'print("encrypted")\n' > "$tree/scripts/persona-keys.py"
cat > "$tree/scripts/persona-firewall.py" <<'EOF'
import sys
for route in sys.argv[4:]:
    slot, port = route.split(":")
    offset = int(sys.argv[3]) * 16 + int(slot)
    print(f"10.231.{64 + offset // 256}.{offset % 256}", port)
EOF
cat > "$tree/scripts/persona-import-hermes-profile.py" <<'EOF'
import os, subprocess, sys
log = os.environ["LOCKTEST_LOG"]
data, apply_lock = os.environ["LOCKTEST_DATA"], os.environ["LOCKTEST_APPLY"]
mode = sys.argv[1]
def note(text):
    with open(log, "a") as handle:
        handle.write(text + "\n")
if mode == "check":
    sys.exit(0)
def held(path):
    # A fresh open file description: it conflicts with a lock this tree's parent holds.
    return subprocess.run(["flock", "-n", "-x", path, "true"]).returncode == 1
provision = subprocess.run(["timeout", "3", os.environ["LOCKTEST_PROVISION"], "ciso"],
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode
note(f"worker {mode}: data={'held' if held(data) else 'OPEN'} apply={'held' if held(apply_lock) else 'OPEN'} "
     f"provision={'blocked' if provision == 124 else 'RAN'}")
EOF

# Docker stub: Compose-shaped JSON for the hermes app, and a lock probe on down and up.
cat > "$bin/compose-config.py" <<'EOF'
import json, os, sys
argv = sys.argv[1:]
apps_dir = argv[argv.index("--project-directory") + 1]
data, user = os.environ["PERSONA_DATA_DIR"], f"{os.environ['PERSONA_UID']}:{os.environ['PERSONA_GID']}"
def bind(source, target):
    return {"type": "bind", "source": source, "target": target, "bind": {"create_host_path": False}}
service = {"user": user, "security_opt": ["no-new-privileges:true"], "cap_drop": ["ALL"], "restart": "no",
           "build": {"context": os.path.join(apps_dir, "../hermes")},
           "networks": {"persona": {"ipv4_address": os.environ["PERSONA_HERMES_IP"]}}, "expose": ["8501"],
           "volumes": [bind(data + "/persona", "/root/.hermes"), bind(data + "/projects", "/w")]}
print(json.dumps({"name": os.environ["PERSONA_NETWORK"], "services": {"hermes": service},
                  "networks": {"persona": {"name": os.environ["PERSONA_NETWORK"], "external": True}}}))
EOF
cat > "$bin/docker" <<EOF
#!/usr/bin/env bash
args=" \$* "
if [[ "\$args" == *" config --format json "* ]]; then exec python3 -IB "$bin/compose-config.py" "\$@"; fi
for verb in down up; do
  if [[ "\$args" == *" \$verb "* ]]; then
    state=held; flock -n -x "$data" true && state=OPEN
    apply=held; flock -n -x /run/haven-persona-apply.lock true && apply=OPEN
    printf 'launcher %s: data=%s apply=%s\n' "\$verb" "\$state" "\$apply" >> "$log"
  fi
done
EOF
chmod +x "$bin/docker" "$tree/scripts/"*.sh
export PATH="$bin:$PATH"
export HAVEN_PERSONA_IMPORT_TEST=1 HAVEN_PERSONA_DECLARATIONS="$scratch/personas" HAVEN_ENV_FILE="$scratch/layout.env"
export HAVEN_USERNS_BASE=0 HAVEN_IMPORT_LOCK_WAIT=2
export LOCKTEST_LOG="$log" LOCKTEST_DATA="$data" LOCKTEST_APPLY=/run/haven-persona-apply.lock
export LOCKTEST_PROVISION="$tree/scripts/provision-persona.sh"

pass=0
fail() { printf 'FAIL: %s\n' "$1" >&2; printf -- '--- output\n' >&2; cat "$scratch/out" >&2; printf -- '--- calls\n' >&2; cat "$log" >&2; exit 1; }
ok() { pass=$((pass + 1)); printf 'PASS: %s\n' "$1"; }
# run LIMIT SCRIPT ARGS...: bounded, never hangs the suite.
run() {
  local limit="$1" script="$2" rc=0
  shift 2
  : > "$log"
  timeout "$limit" bash "$tree/scripts/$script" "$@" > "$scratch/out" 2>&1 || rc=$?
  return "$rc"
}
expect_rc() { # <label> <want> <limit> <script> args...
  local label="$1" want="$2" rc=0
  shift 2
  run "$@" || rc=$?
  if (( rc == 124 )); then fail "HANG: $label did not finish (a lock regression)"; fi
  [[ "$rc" == "$want" ]] || fail "$label: exit $rc, wanted $want"
}
has() { grep -qF -- "$2" "$log" || fail "$1: missing '$2' in the calls"; }
said() { grep -qF -- "$2" "$scratch/out" || fail "$1: missing '$2' in the output"; }

importer=persona-import-hermes-profile.sh
expect_rc "--apply completes" 0 60 "$importer" --apply --accept-warnings ciso ciso
has "--apply stop" 'launcher down: data=held apply=held'
has "--apply copy" 'worker apply: data=held apply=held provision=blocked'
has "--apply start" 'launcher up: data=held apply=held'
said "--apply" 'persona-import: done.'
ok "--apply: the real launcher and provisioner run, and no provisioning or deployment can start from the stop to the start"

expect_rc "--rollback completes" 0 60 "$importer" --rollback ciso ciso
has "--rollback stop" 'launcher down: data=held apply=held'
has "--rollback copy" 'worker rollback: data=held apply=held provision=blocked'
if grep -q 'launcher up' "$log"; then fail "--rollback must leave the persona stopped"; fi
ok "--rollback: same locks held from the stop to the end, and the persona stays stopped"

expect_rc "--check completes" 0 60 "$importer" --check ciso ciso
ok "--check still takes only the shared lock"

# A busy apply lock: say what is awaited, give up, change nothing.
( flock -x 9; sleep 60 ) 9>/run/haven-persona-apply.lock &
holders+=("$!")
sleep 0.5
expect_rc "a busy apply lock" 1 30 "$importer" --apply --accept-warnings ciso ciso
said "apply lock" 'waiting up to 2s for the persona apply lock'
said "apply lock" 'Gave up after 2s'
[[ ! -s "$log" ]] || fail "a busy apply lock must change nothing"
kill "${holders[-1]}" 2>/dev/null || true
wait "${holders[-1]}" 2>/dev/null || true
ok "a busy apply lock is announced, bounded and changes nothing"

# A provisioner holding the data lock exclusively.
( flock -x 9; sleep 60 ) 9< "$data" &
holders+=("$!")
sleep 0.5
expect_rc "a busy data lock" 1 30 "$importer" --apply --accept-warnings ciso ciso
said "data lock" "Gave up after 2s waiting for the persona identity check"
[[ ! -s "$log" ]] || fail "a busy data lock must change nothing"
kill "${holders[-1]}" 2>/dev/null || true
wait "${holders[-1]}" 2>/dev/null || true
expect_rc "the apply lock is released after giving up" 0 60 "$importer" --apply --accept-warnings ciso ciso
ok "a busy data lock is named in the message, bounded and changes nothing; the next run works"

# The test must catch the old behaviour: an exclusive data lock held across the launcher calls.
# shellcheck disable=SC2016 # The pattern is literal.
sed 's/^take_lock "\$lock" -s "\$data_lock_what"$/take_lock "$lock" -x "$data_lock_what"/' \
  "$tree/scripts/$importer" > "$tree/scripts/regression.sh"
if cmp -s "$tree/scripts/$importer" "$tree/scripts/regression.sh"; then fail "regression copy was not changed"; fi
rc=0
run 15 regression.sh --apply --accept-warnings ciso ciso || rc=$?
(( rc == 124 )) || fail "the old exclusive lock must hang the apply (exit $rc)"
ok "the timeout catches the old exclusive-lock deadlock"

printf '%d lock checks passed\n' "$pass"
