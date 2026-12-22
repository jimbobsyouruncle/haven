#!/usr/bin/env bash
# Offline tests for scripts/lib/userns-setup.sh and scripts/userns-init.sh (#554).
# Docker, systemctl, useradd and getent are stubs on PATH; every path is inside a
# scratch directory. Nothing touches the real Docker daemon, /etc or the host.
# Runs as a normal user; chown is a stub that logs.
set -uo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf -- "${tmp:?}"' EXIT
fail=0
check() { if [[ "$2" == "$3" ]]; then echo "ok   $1"; else echo "FAIL $1 (expected '$2', got '$3')"; fail=1; fi; }

bin="$tmp/bin" fake="$tmp/fake" etc="$tmp/etc" data="$tmp/data"
mkdir -p "$bin" "$fake" "$etc"
stub() { cat > "$bin/$1"; chmod +x "$bin/$1"; }
stub docker <<STUB
#!/bin/bash
echo "docker \$*" >> "$fake/log"
case "\$*" in
  *SecurityOptions*) [[ -e "$fake/remapped" ]] && echo '["name=seccomp","name=userns"]' || echo '["name=seccomp"]' ;;
  'ps -aq') cat "$fake/containers" 2>/dev/null ;;
  'images -q') cat "$fake/images" 2>/dev/null ;;
  'volume ls -q') cat "$fake/volumes" 2>/dev/null ;;
esac
exit 0
STUB
stub systemctl <<STUB
#!/bin/bash
echo "systemctl \$*" >> "$fake/log"
if [[ "\$*" == 'restart docker' ]]; then
  [[ ! -e "$fake/restart-fails" ]] || exit 1
  if grep -q '"userns-remap"' "$etc/daemon.json" 2>/dev/null; then touch "$fake/remapped"; else rm -f "$fake/remapped"; fi
fi
STUB
stub useradd <<<$'#!/bin/bash\necho "useradd $*" >> '"$fake/log"
stub getent <<STUB
#!/bin/bash
[[ "\$1" == passwd && -n "\${2:-}" ]] && exit 2
cat "$fake/ids" 2>/dev/null
exit 0
STUB

reset() {
  rm -rf "$data" "$fake" "$etc"; mkdir -p "$data" "$fake" "$etc"; : > "$fake/log"
}
# EUID is readonly in bash, so the root check is exercised through a copy of the
# library with the one test line swapped; the production file is not edited.
# shellcheck disable=SC2016 # the replacement text is meant literally
sed 's/(( EUID == 0 ))/[[ "${HAVEN_TEST_ROOT:-0}" == 1 ]]/' "$here/lib/userns-setup.sh" > "$tmp/userns-setup-test.sh"
mkdir -p "$tmp/lib"; cp "$tmp/userns-setup-test.sh" "$tmp/lib/userns-setup.sh"
run() {
  rc=0
  out="$(HAVEN_TEST_ROOT="${ROOT:-1}" PATH="$bin:$PATH" bash -c '
    source "$1/lib/userns-setup.sh"
    userns_fresh_setup "$2" "$3/daemon.json" "$3" "$3/userns-base"; rc=$?
    echo "base=${USERNS_NEW_BASE:-}"; exit $rc' _ "$tmp" "$data" "$etc" 2>&1)" || rc=$?
}
logged() { grep -c "$1" "$fake/log" || true; }

# 1. New host: account, subid range, daemon.json, base file, restart; rc 10.
reset
echo '{"log-driver": "json-file"}' > "$etc/daemon.json"
run
check "new host: rc 10" 10 "$rc"
check "new host: base reported" "base=196608" "$(tail -n1 <<<"$out")"
check "new host: remap key" haven-remap "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["userns-remap"])' "$etc/daemon.json")"
check "new host: other keys kept" json-file "$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["log-driver"])' "$etc/daemon.json")"
check "new host: subuid" "haven-remap:196608:65536" "$(cat "$etc/subuid")"
check "new host: subgid" "haven-remap:196608:65536" "$(cat "$etc/subgid")"
check "new host: base file" 196608 "$(cat "$etc/userns-base")"
check "new host: account created" 1 "$(logged '^useradd ')"
check "new host: docker restarted" 1 "$(logged '^systemctl restart docker')"

# 1b. Same, with no daemon.json at all.
reset
run
check "new host, no daemon.json: rc 10" 10 "$rc"

# 2. Re-run on a remapped host: nothing is touched.
touch "$fake/remapped"; : > "$fake/log"; before="$(cat "$etc/daemon.json")"
run
check "remapped host: rc 0" 0 "$rc"
check "remapped host: nothing changed" 0 "$(logged '^useradd \|^systemctl')"
check "remapped host: daemon.json same" "$before" "$(cat "$etc/daemon.json")"

# 3. Existing rootful hosts are left alone and pointed to the cutover script.
for what in data containers images volumes; do
  reset; echo '{"log-driver": "json-file"}' > "$etc/daemon.json"
  case "$what" in
    data) mkdir -p "$data/webui_data" ;;
    *) echo abc123 > "$fake/$what" ;;
  esac
  before="$(cat "$etc/daemon.json")"
  run
  check "existing host ($what): rc 0" 0 "$rc"
  check "existing host ($what): points to cutover" yes "$([[ "$out" == *userns-cutover.sh* ]] && echo yes || echo no)"
  check "existing host ($what): no change" "0 $before" "$(logged '^useradd \|^systemctl') $(cat "$etc/daemon.json")"
  check "existing host ($what): no new files" no "$([[ -e "$etc/subuid" || -e "$etc/userns-base" ]] && echo yes || echo no)"
done

# 4. Conflicts stop the setup and change nothing.
reset; echo 'alice:196000:65536' > "$etc/subuid"
run
check "range overlap: rc 1" 1 "$rc"
check "range overlap: message" yes "$([[ "$out" == *"overlaps 196608"* ]] && echo yes || echo no)"
check "range overlap: nothing changed" "0 no" "$(logged '^useradd \|^systemctl') $([[ -e "$etc/daemon.json" || -e "$etc/userns-base" ]] && echo yes || echo no)"
reset; echo 'haven-remap:300000:65536' > "$etc/subgid"
run
check "other range for the remap user: rc 1" 1 "$rc"
reset; echo 'svc:x:196700:196700::/:/bin/false' > "$fake/ids"
run
check "id in use by an account: rc 1" 1 "$rc"
reset; echo '{broken' > "$etc/daemon.json"
run
check "unreadable daemon.json: rc 1" 1 "$rc"
check "unreadable daemon.json: message" yes "$([[ "$out" == *daemon.json* ]] && echo yes || echo no)"
check "unreadable daemon.json: left as found" '{broken' "$(cat "$etc/daemon.json")"
reset; echo '{"userns-remap": "default"}' > "$etc/daemon.json"
run
check "daemon.json already has a remap: rc 1" 1 "$rc"
reset; echo '[1]' > "$etc/daemon.json"
run
check "daemon.json not an object: rc 1" 1 "$rc"

# 5. Not root: nothing changes, rc 11.
reset; ROOT=0 run
check "not root: rc 11" 11 "$rc"
check "not root: nothing changed" 0 "$(logged '^useradd \|^systemctl')"

# 6. Docker will not restart: the old daemon.json is put back, no base file.
reset; echo '{"log-driver": "json-file"}' > "$etc/daemon.json"; touch "$fake/restart-fails"
run
check "restart fails: rc 1" 1 "$rc"
check "restart fails: daemon.json restored" '{"log-driver": "json-file"}' "$(cat "$etc/daemon.json")"
check "restart fails: no base file" no "$([[ -e "$etc/userns-base" ]] && echo yes || echo no)"

# 6b. Data directories: mapped owners for new ones, existing ones never re-owned.
stub chown <<<$'#!/bin/bash\necho "chown $*" >> '"$fake/log"
mk() { PATH="$bin:$PATH" bash -c 'source "$1/lib/userns-setup.sh"; shift; userns_mkdir_mapped "$@"' _ "$here" "$@"; }
reset
mk "$data/caddy" 0 0 196608 0
check "new dir: mapped root owner" "chown 196608:196608 $data/caddy" "$(grep ^chown "$fake/log")"
: > "$fake/log"; mk "$data/hermes_data" 999 983 196608 0
check "new dir: mapped service owner" "chown 197607:197591 $data/hermes_data" "$(grep ^chown "$fake/log")"
: > "$fake/log"; mk "$data/caddy" 0 0 196608 0
check "existing empty dir, remap not new: not re-owned" 0 "$(logged ^chown)"
mkdir -p "$data/old"; touch "$data/old/f"
mk "$data/old" 999 983 196608 1
check "existing dir with data: never re-owned" 0 "$(logged ^chown)"
mkdir -p "$data/empty"
mk "$data/empty" 999 983 196608 1
check "empty dir on a just-remapped host: re-owned" "chown 197607:197591 $data/empty" "$(grep ^chown "$fake/log")"
: > "$fake/log"; mk "$data/rootful" 999 983 0 0
check "rootful host: no chown" 0 "$(logged ^chown)"

# 7. Wiring: both callers use the one library and no copy of the steps.
for f in install.sh scripts/userns-cutover.sh scripts/userns-init.sh; do
  check "$f sources the shared library" 1 "$(grep -c 'lib/userns-setup.sh"$' "$here/../$f")"
done
check "cutover has no private daemon.json writer" 0 "$(grep -c 'conf\["userns-remap"\]' "$here/userns-cutover.sh")"
check "install.sh has no private daemon.json writer" 0 "$(grep -c 'conf\["userns-remap"\]' "$here/../install.sh")"
check "install.sh calls the fresh-host setup" 1 "$(grep -c '^  userns_fresh_setup ' "$here/../install.sh")"

exit "$fail"
