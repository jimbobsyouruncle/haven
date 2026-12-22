#!/usr/bin/env bash
# userns-cutover.sh on a scratch copy of a host: real files and owners, stub
# Docker, systemd and deploy step. Run as root by test-userns-base.sh; touches
# nothing outside its temporary directory and needs no Docker or network.
set -euo pipefail
(( EUID == 0 )) || { echo 'run as root' >&2; exit 2; }
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf -- "${tmp:?}"' EXIT
fail=0
check() { # LABEL WANT GOT
  if [[ "$2" == "$3" ]]; then echo "ok   $1"; else echo "FAIL $1 (expected '$2', got '$3')"; fail=1; fi
}

app="$tmp/app" data="$tmp/data" bin="$tmp/bin" fake="$tmp/fake"
mkdir -p "$app/scripts/lib" "$data" "$bin" "$fake" "$tmp/etc" "$tmp/personas" "$tmp/locks"
cp "$here/userns-cutover.sh" "$here/persona-reown.py" "$app/scripts/"
cp "$here/lib/haven-env.sh" "$here/lib/userns-base.sh" "$app/scripts/lib/"
printf 'HAVEN_APP_DIR=%s\nHAVEN_DATA_DIR=%s\n' "$app" "$data" > "$tmp/haven.env"

# --- a host like Jarvis: mixed owners, hard links and sockets ---------------
mkdir -p "$data"/{ollama_data/models,webui_data,caddy,hermes_data/{cache,venv,profiles/p/agent-hooks}} \
  "$data"/canvas_data/{persona,projects} "$data"/alice_data/{files,persona,.secrets} \
  "$data/persona-archive/bob-1/bob_data/files" "$data/other"
touch "$data"/{ollama_data/models/blob,webui_data/webui.db,caddy/cert,canvas_data/persona/s} \
  "$data"/alice_data/{files/f,.secrets/files-admin-password,.secrets/files-config.yaml} \
  "$data/persona-archive/bob-1/bob_data/files/f" "$data/hermes_data/cache/lib.py" "$data/other/f"
ln "$data/hermes_data/cache/lib.py" "$data/hermes_data/venv/lib.py"
( cd "$data/hermes_data" && python3 -c 'import socket; socket.socket(socket.AF_UNIX).bind("gateway.sock")' )
chown -R 999:983 "$data/ollama_data" "$data/hermes_data" "$data/webui_data"
chown 0:0 "$data/webui_data/webui.db" "$data/ollama_data/models/blob"
chown -R 0:0 "$data/hermes_data/profiles/p/agent-hooks"
chown -R 980:980 "$data"/canvas_data/{persona,projects}
chown -R 979:979 "$data/alice_data/files" "$data/alice_data/persona" "$data/alice_data/.secrets/files-config.yaml"
chown -R 977:977 "$data/persona-archive/bob-1/bob_data/files"
touch "$tmp/personas/alice.env"
owners() { ( cd "$data" && find . -printf '%p %U:%G\n' | sort ); }
owner() { stat -c '%u:%g' -- "$data/$1"; }
original="$(owners)"

# --- stubs ------------------------------------------------------------------
stub() { cat > "$bin/$1"; chmod +x "$bin/$1"; }
stub docker <<STUB
#!/bin/bash
echo "docker \$*" >> "$fake/log"
case "\$*" in
  *DockerRootDir*) echo "$tmp" ;;
  *SecurityOptions*) [[ -e "$fake/remapped" ]] && echo '["name=seccomp","name=userns"]' || echo '["name=seccomp"]' ;;
  'ps -q') [[ ! -e "$fake/running" ]] || echo abc ;;
  stop*) rm -f "$fake/running" ;;
esac
STUB
stub systemctl <<STUB
#!/bin/bash
echo "systemctl \$*" >> "$fake/log"
case "\$*" in
  *ExecMainExitTimestamp*) cat "$fake/backup-time" ;;
  *'-p Result'*) echo success ;;
  is-active*) echo inactive; exit 3 ;;
  'restart docker')
    rm -f "$fake/remapped"
    if grep -q '"userns-remap": "haven-remap"' "$tmp/etc/daemon.json" 2>/dev/null; then
      [[ -e "$fake/no-remap" ]] || touch "$fake/remapped"
    fi ;;
  stop*capture.timer*) touch "$fake/timers-stopped" ;;
  start*capture.timer*) rm -f "$fake/timers-stopped" ;;
esac
STUB
stub systemd-run <<'STUB'
#!/bin/bash
while [[ "$1" == --* ]]; do shift; done
exec "$@"
STUB
stub journalctl <<<'#!/bin/bash'
stub git <<<$'#!/bin/bash\necho 0123456789012345678901234567890123456789'
stub useradd <<<$'#!/bin/bash\necho "useradd $*" >> '"$fake/log"
stub df <<<$'#!/bin/bash\necho Avail; cat '"$fake/free"
stub getent <<STUB
#!/bin/bash
[[ \$# == 1 ]] || exit 2
echo "x:x:\$(cat "$fake/used-id"):1::/:/x"
STUB
# The deploy step sees started timers and, like doctor, fails without them.
cat > "$app/scripts/deploy-remote.sh" <<STUB
#!/bin/bash
echo "deploy \$1 base=\$(cat "$tmp/etc/userns-base" 2>/dev/null || echo none)" >> "$fake/log"
[[ ! -e "$fake/timers-stopped" ]] || { echo 'Backup timer is not active'; exit 1; }
[[ ! -e "$fake/deploy-fails" ]] || exit 1
touch "$fake/running"
STUB
date > "$fake/backup-time"; echo 78 > "$fake/free"; echo 1000 > "$fake/used-id"; touch "$fake/running"
echo 'status=success' > "$tmp/restore-result"
echo 'aaron:100000:65536' | tee "$tmp/etc/subuid" > "$tmp/etc/subgid"
echo '{"log-driver": "json-file"}' > "$tmp/etc/daemon.json"
daemon_before="$(cat "$tmp/etc/daemon.json")"

run() {  # ANSWER COMMAND; sets rc and out
  rc=0
  out="$(printf '%s\n' "$1" | env -i PATH="$bin:$PATH" HAVEN_ENV_FILE="$tmp/haven.env" \
    HAVEN_PERSONA_DECLARATIONS="$tmp/personas" HAVEN_USERNS_BASE_FILE="$tmp/etc/userns-base" \
    HAVEN_CUTOVER_DAEMON_JSON="$tmp/etc/daemon.json" HAVEN_CUTOVER_SUBID_DIR="$tmp/etc" \
    HAVEN_CUTOVER_STATE="$tmp/state" HAVEN_CUTOVER_RESTORE_RESULT="$tmp/restore-result" \
    HAVEN_CUTOVER_LOCKS="$tmp/locks" bash "$app/scripts/userns-cutover.sh" "$2" 2>&1)" || rc=$?
}
has() { [[ "$out" == *"$1"* ]] && echo yes || echo no; }
changed() { grep -Eq '^(systemctl (stop|start|restart|disable)|docker stop|deploy|useradd)' "$fake/log" && echo yes || echo no; }

# --- check ------------------------------------------------------------------
: > "$fake/log"
run '' check
check "check: a host like Jarvis is ready" "0 yes" "$rc $(has 'RESULT: READY')"
[[ $rc == 0 ]] || printf '%s\n' "$out"
check "check: changes nothing" "no $original" "$(changed) $(owners)"
mkfifo "$data/hermes_data/pipe" "$data/alice_data/files/pipe"
run '' check
check "check: every refusal is listed, not only the first" "1 yes yes" \
  "$rc $(has 'STOP  hermes_data: special file') $(has 'STOP  alice_data/files: special file')"
unlink "$data/hermes_data/pipe"; unlink "$data/alice_data/files/pipe"
refuses() { run SWITCH switch; check "switch refuses $1" "1 yes no $original" "$rc $(has 'NOT READY') $(changed) $(owners)"; }
echo 10 > "$fake/free"; refuses "a full disk"; echo 78 > "$fake/free"
date -d '2 days ago' > "$fake/backup-time"; refuses "an old backup"; date > "$fake/backup-time"
echo 'status=failed' > "$tmp/restore-result"; refuses "a failed restore test"; echo 'status=success' > "$tmp/restore-result"
echo 200000 > "$fake/used-id"; refuses "an account inside the id range"; echo 1000 > "$fake/used-id"
echo 'x:190000:65536' >> "$tmp/etc/subuid"; refuses "an overlapping subuid range"; sed -i '$d' "$tmp/etc/subuid"
echo '{"userns-remap": "default"}' > "$tmp/etc/daemon.json"; refuses "an existing remap"
echo "$daemon_before" > "$tmp/etc/daemon.json"
run no switch
check "switch: any other answer cancels" "1 no $original" "$rc $(changed) $(owners)"
run '' rollback
check "rollback without a switch is refused" "1 no" "$rc $(changed)"
exec {held}> "$tmp/locks/haven-deploy.lock"; flock "$held"
run SWITCH switch
check "switch refuses while a deploy runs" "1 yes no" "$rc $(has 'a deploy is running') $(changed)"
exec {held}>&-

# --- switch -----------------------------------------------------------------
run SWITCH switch
check "switch: succeeds" "0 yes" "$rc $(has 'RESULT: SWITCHED')"
[[ $rc == 0 ]] || printf '%s\n' "$out"
check "switch: the deploy sees the offset" yes \
  "$(grep -qx 'deploy 0123456789012345678901234567890123456789 base=196608' "$fake/log" && echo yes || echo no)"
check "switch: daemon.json keeps its settings" "json-file haven-remap" \
  "$(python3 -c 'import json,sys; c=json.load(open(sys.argv[1])); print(c["log-driver"], c["userns-remap"])' "$tmp/etc/daemon.json")"
check "switch: the range is added once" "1 1" \
  "$(grep -cx 'haven-remap:196608:65536' "$tmp/etc/subuid") $(grep -cx 'haven-remap:196608:65536' "$tmp/etc/subgid")"
check "switch: container root's file" 196608:196608 "$(owner webui_data/webui.db)"
check "switch: a mixed-owner directory" 197607:197591 "$(owner webui_data)"
check "switch: a hard link" 197607:197591 "$(owner hermes_data/venv/lib.py)"
check "switch: a socket" 197607:197591 "$(owner hermes_data/gateway.sock)"
check "switch: Hermes' root-owned guard stays root" 0:0 "$(owner hermes_data/profiles/p/agent-hooks)"
check "switch: a persona file" 197587:197587 "$(owner alice_data/files/f)"
check "switch: a persona's parent and root-only secret stay root" "0:0 0:0 197587:197587" \
  "$(owner alice_data) $(owner alice_data/.secrets/files-admin-password) $(owner alice_data/.secrets/files-config.yaml)"
check "switch: an archived persona" "0:0 197585:197585" \
  "$(owner persona-archive/bob-1) $(owner persona-archive/bob-1/bob_data/files/f)"
check "switch: anything else is left alone" 0:0 "$(owner other/f)"
run SWITCH switch
check "switch: a second switch is refused" "1 yes" "$rc $(has 'already on')"

# --- rollback after containers changed the data -----------------------------
unlink "$data/webui_data/webui.db"; touch "$data/webui_data/webui.db" "$data/webui_data/new"
chown 196608:196608 "$data/webui_data/webui.db" "$data/webui_data/new"
run ROLLBACK rollback
check "rollback: succeeds" "0 yes" "$rc $(has 'RESULT: ROLLED BACK')"
[[ $rc == 0 ]] || printf '%s\n' "$out"
check "rollback: new files belong to root again" 0:0 "$(owner webui_data/new)"
unlink "$data/webui_data/new"
check "rollback: every original owner is back" "$original" "$(owners)"
check "rollback: Docker's settings and the offset" "$daemon_before no no" \
  "$(cat "$tmp/etc/daemon.json") $([[ -e "$tmp/etc/userns-base" ]] && echo yes || echo no) $([[ -e "$fake/remapped" ]] && echo yes || echo no)"

# --- a switch that stops part-way -------------------------------------------
part() {  # LABEL FAULT
  touch "$fake/$2"
  run SWITCH switch
  check "$1: the switch fails and names the way back" "yes yes" "$( ((rc)) && echo yes || echo no) $(has 'userns-cutover.sh rollback')"
  unlink "$fake/$2"
  run ROLLBACK rollback
  check "$1: rollback restores everything" "0 $original $daemon_before" "$rc $(owners) $(cat "$tmp/etc/daemon.json")"
  [[ $rc == 0 ]] || printf '%s\n' "$out"
}
part "Docker ignores the remap" no-remap
part "the stack does not start" deploy-fails
unlink "$tmp/etc/daemon.json"
run SWITCH switch; run ROLLBACK rollback
check "a host without daemon.json has none after rollback" "0 no" "$rc $([[ -e "$tmp/etc/daemon.json" ]] && echo yes || echo no)"

(( fail )) || echo "PASS: userns-cutover"
exit "$fail"
