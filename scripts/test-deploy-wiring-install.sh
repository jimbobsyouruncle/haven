#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-deploy-wiring-install.sh
# PURPOSE (plain English):
#   Offline tests for install.sh's re-application of the headless-deploy wiring
#   (the system unit and the polkit rule). They need NO root, NO Docker and NO
#   network: every host command install.sh probes is stubbed on PATH, and the
#   unit and polkit directories are redirected into a scratch tree.
#
#   The bug this covers: scripts/bootstrap.sh installs both files ONCE, on a
#   fresh device, and install.sh never mentioned them. A later fix to either
#   file therefore never reached an already-bootstrapped host. On 2026-10-22 the
#   host enforced a stale TimeoutStartSec=20min against the tree's 45min and
#   SIGTERM'd a deploy mid-build. install.sh now re-applies both files on every
#   deploy, so the host always matches the tree it is deploying.
#
# CASES:
#   (a) no unit installed            -> installed 0644, byte-identical to tree
#   (b) stale unit (20 min timeout)  -> replaced by the tree content
#   (c) absent / stale polkit rule   -> installed / refreshed, byte-identical
#   (d) the systemctl log never shows an enable or start of a
#       haven-deploy@* unit (the template must stay never-enabled)
#   (e) non-root                     -> warns, writes nothing, exit 0
#   (f) systemctl missing            -> warns, writes nothing, exit 0
#   (g) install.sh's exit status is unchanged in EVERY case
#   (h) a --no-start run still places both files
#   (i) the admin agent unit (#370): rendered with no placeholder left, 0644,
#       socket directory 0750 (a 0777 one is repaired), enabled and restarted
#       under the persona apply lock, idempotent; an unsafe data directory, a
#       symlinked socket directory or a held lock never restarts the agent.
#       Without a usable haven-admin identity it stays root:root and root-only
#   (j) the haven-admin console identity (#378): created once with a free
#       system UID = GID that no account, group, persona reservation or other
#       Haven ID uses, no home, no login; HAVEN_ADMIN_UID/GID in the stack env;
#       the socket directory root:<admin GID> 0750; a root 0600
#       admin-agent.env with the two IDs only; an idempotent rerun creates
#       nothing. A persona named admin, a shared UID/GID, a reserved UID, an
#       extra group or a login shell is refused: no account is created, the
#       IDs are empty, the directory is root:root and admin-agent.env removed
#   (k) service entry points (#372): every ExecStart script of each unit file
#       install.sh installs exists and equals a pinned list; a rename is an
#       owner decision
#
#   (l) the haven-admin network reconcile (#484): absent, correct, old config,
#       members off their pinned addresses, an ip_range,
#       with attached containers, and a removal failure (fake docker)
#
#   Against an install.sh without the wiring (the base commit) cases (a)-(c)
#   and (h) fail.
#
# USAGE:
#   bash scripts/test-deploy-wiring-install.sh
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
for t in mktemp stat grep cmp install; do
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

UNIT="haven-deploy@.service"
RULE="50-haven-deploy.rules"
UNIT_SRC="$REPO/deploy/$UNIT"
RULE_SRC="$REPO/deploy/$RULE"
[[ -f "$UNIT_SRC" ]] || { echo "FATAL: cannot find deploy/$UNIT" >&2; exit 2; }
[[ -f "$RULE_SRC" ]] || { echo "FATAL: cannot find deploy/$RULE" >&2; exit 2; }

# --- scratch app + layout ----------------------------------------------------
APP="$WORK/app"
BIN="$WORK/bin"
BIN_ROOT="$WORK/bin-root"
SYSD="$WORK/systemd"
POLKITD="$WORK/polkit-rules.d"
SBIND="$WORK/sbin"
mkdir -p "$APP/scripts/lib" "$APP/deploy" "$BIN" "$BIN_ROOT" "$SYSD" "$POLKITD" "$SBIND" \
         "$WORK/data" "$WORK/log" "$WORK/work" "$WORK/ws" "$WORK/repos" \
         "$WORK/ohstate" "$WORK/conf" "$WORK/restic" "$WORK/etc/haven" \
         "$WORK/sysstate"
cp "$REPO/install.sh" "$APP/install.sh"
cp "$REPO/scripts/lib/haven-env.sh" "$APP/scripts/lib/"
# The console source install.sh hashes into HAVEN_ADMIN_CODE_SHA (#431).
mkdir -p "$APP/admin/web"
cp "$REPO/admin/web/haven_admin_web.py" "$REPO/admin/web/qr_code.py" "$APP/admin/web/"
cp -R "$REPO/admin/web/static" "$APP/admin/web/"
# The console hash: sha256 over the sha256sum lines of the two sources and both static files (#438, #632).
admin_code_sha() { (cd "$APP/admin/web" && sha256sum haven_admin_web.py qr_code.py static/console.css static/console.js static/logo.svg | sha256sum | cut -d' ' -f1); }
if [[ -f "$REPO/scripts/lib/progress.sh" ]]; then
  cp "$REPO/scripts/lib/progress.sh" "$APP/scripts/lib/"
fi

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
cp "$UNIT_SRC" "$RULE_SRC" "$APP/deploy/"
cp "$REPO"/deploy/haven-secrets.{service,timer} "$REPO"/deploy/haven-r2-rotation.{service,timer} "$APP/deploy/"
mkdir -p "$APP/admin/agent"
cp "$REPO/admin/agent/haven-admin-agent.service" "$APP/admin/agent/"
mkdir -p "$APP/status"; cp "$REPO/status/haven-docker-proxy.service" "$APP/status/"
[[ -f "$REPO/deploy/haven-firewall.service" ]] && \
  cp "$REPO/deploy/haven-firewall.service" "$APP/deploy/"
mkdir -p "$APP/openhands" "$WORK/ws/.git/info"
[[ -f "$REPO/openhands/sandbox-gitconfig" ]] && \
  cp "$REPO/openhands/sandbox-gitconfig" "$APP/openhands/sandbox-gitconfig"
: > "$WORK/ws/.git/info/exclude"
# The agent scripts are not under test here; stub them so the run stays quiet.
printf '#!/usr/bin/env bash\nexit 0\n' > "$APP/scripts/setup-agent-workspace.sh"
# Make the scripts executable, as git records them.
chmod +x "$APP/scripts/"*.sh

LAYOUT="$WORK/etc/haven/haven.env"
STACK="$WORK/etc/haven/stack.env"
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
  printf 'HAVEN_BACKUP_MODE=system\n'
  printf 'BACKUP_CONTAINER_CONTROL=external\n'
  printf 'HAVEN_UID=1000\n'
  printf 'HAVEN_GID=1000\n'
} > "$LAYOUT"
chmod 644 "$LAYOUT"

# --- stubs -------------------------------------------------------------------
for d in docker git jq openssl sqlite3 rsync tailscale hostname \
         loginctl setfacl apt-get restic; do
  # shellcheck disable=SC2016  # $0 must expand inside the generated stub
  printf '#!/usr/bin/env bash\nprintf "%%s stub\\n" "$0"\nexit 0\n' > "$BIN/$d"
done
# sudo records its argv and swallows the call. install.sh does use sudo
# elsewhere, so the assertions below look only at unit/polkit/systemctl argv.
# nproc must answer with a number: install.sh uses it in arithmetic.
printf '#!/usr/bin/env bash\nprintf "4\\n"\n' > "$BIN/nproc"
cat > "$BIN/sudo" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${SUDO_ARGV_LOG:-/dev/null}"
exit 0
EOF
# `id` answers without a real account; chown is a no-op.
# shellcheck disable=SC2016  # $@ must expand inside the generated stub
printf '#!/usr/bin/env bash\nif [[ "${1:-}" == "-u" ]]; then printf "1000\\n"; exit 0; fi\nif [[ "${1:-}" == "-g" ]]; then printf "1000\\n"; exit 0; fi\nexec /usr/bin/id "$@"\n' > "$BIN/id"
printf '#!/usr/bin/env bash\nexit 0\n' > "$BIN/chown"
printf '#!/usr/bin/env bash\nexit 0\n' > "$BIN/sleep"
# getent, groupadd and useradd work on a scratch passwd/group/shadow set in
# NSS_DIR, so the haven-admin identity step runs for real against it.
cat > "$BIN/getent" <<'EOF'
#!/usr/bin/env bash
db="${1:-}" key="${2:-}"
case "$db" in
  hosts) printf '[IP_ADDRESS] %s\n' "${2:-}" ;;
  passwd|group|shadow)
    file="${NSS_DIR:-/nonexistent}/$db"
    [[ -f "$file" ]] || exit 2
    if [[ -z "$key" ]]; then cat "$file"; exit 0; fi
    awk -F: -v k="$key" -v db="$db" '$1 == k || (db != "shadow" && $3 == k) {print; f=1; exit} END {exit !f}' "$file" || exit 2
    exit 0 ;;
esac
exit 0
EOF
cat > "$BIN/groupadd" <<'EOF'
#!/usr/bin/env bash
printf 'groupadd %s\n' "$*" >> "${NSS_ARGV_LOG:-/dev/null}"
gid="" name=""
while (( $# )); do
  case "$1" in --gid) gid="$2"; shift 2 ;; --system|--) shift ;; *) name="$1"; shift ;; esac
done
printf '%s:x:%s:\n' "$name" "$gid" >> "$NSS_DIR/group"
EOF
cat > "$BIN/useradd" <<'EOF'
#!/usr/bin/env bash
printf 'useradd %s\n' "$*" >> "${NSS_ARGV_LOG:-/dev/null}"
uid="" gid="" home="" shell="" name=""
while (( $# )); do
  case "$1" in
    --uid) uid="$2"; shift 2 ;; --gid) gid="$2"; shift 2 ;;
    --home-dir) home="$2"; shift 2 ;; --shell) shell="$2"; shift 2 ;;
    --system|--no-user-group|--no-create-home|--) shift ;;
    *) name="$1"; shift ;;
  esac
done
printf '%s:x:%s:%s::%s:%s\n' "$name" "$uid" "$gid" "$home" "$shell" >> "$NSS_DIR/passwd"
printf '%s:!:20000::::::\n' "$name" >> "$NSS_DIR/shadow"
EOF
printf '#!/usr/bin/env bash\nexit 0\n' > "$BIN/curl"
# install: record the argv, then do the real copy so the mode and the bytes are
# genuine. CI is not root, so -o root -g root is stripped before exec'ing the
# real install: only the argv assertion cares about the ownership flags.
# The group asked for is remembered per path, so the root stat stub below can
# report it back as a real chgrp would have set it.
cat > "$BIN/install" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${INSTALL_ARGV_LOG:-/dev/null}"
args=() group=""
while (( $# )); do
  case "$1" in
    -o) shift 2; continue ;;
    -g) group="$2"; shift 2; continue ;;
  esac
  args+=("$1"); shift
done
if [[ -n "$group" && -n "${FAKE_GROUP_DB:-}" ]]; then
  [[ "$group" == root ]] && group=0
  printf '%s\t%s\n' "${args[-1]}" "$group" >> "$FAKE_GROUP_DB"
fi
exec /usr/bin/install "${args[@]}"
EOF
# systemctl: record the argv and answer from a scratch state directory. It has
# to satisfy the other install steps too (daemon-reload, cat, enable --now,
# is-enabled, is-active) or their own checks start failing.
cat > "$BIN/systemctl" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${SYSTEMCTL_LOG:-/dev/null}"
[[ "${1:-}" == "--user" ]] && shift
cmd="${1:-}"; unit="${2:-}"
state="${SYSTEMCTL_STATE:-/nonexistent}"
case "$cmd" in
  daemon-reload|reload|start|restart|stop|disable) exit 0 ;;
  cat)
    [[ -f "${SYSTEMCTL_UNIT_DIR:-/nonexistent}/${unit}" ]] && exit 0
    case "$unit" in haven-backup*|haven-check*) exit 0 ;; esac
    exit 1 ;;
  enable)
    [[ "$unit" == "--now" ]] && unit="${3:-}"
    [[ -n "$unit" ]] && : > "${state}/${unit}.enabled"
    exit 0 ;;
  is-enabled)
    if [[ -e "${state}/${unit}.enabled" ]]; then printf 'enabled\n'; exit 0; fi
    printf 'disabled\n'; exit 1 ;;
  is-active) printf 'active\n'; exit 0 ;;
  *) exit 0 ;;
esac
EOF
chmod +x "$BIN"/*

# Root variant: only `id` differs, so it must win on PATH ahead of $BIN.
# shellcheck disable=SC2016  # $@ must expand inside the generated stub
printf '#!/usr/bin/env bash\nif [[ "${1:-}" == "-u" ]]; then printf "0\\n"; exit 0; fi\nif [[ "${1:-}" == "-g" ]]; then printf "1000\\n"; exit 0; fi\nexec /usr/bin/id "$@"\n' > "$BIN_ROOT/id"
chmod +x "$BIN_ROOT/id"
# stat -c '%u %g %a' is how install.sh checks the admin agent directories. CI
# cannot create root-owned files, so the root variant reports owner and group 0
# (or STAT_FAKE_UID) with the real mode. Every other stat call is untouched.
cat > "$BIN_ROOT/stat" <<'EOF'
#!/usr/bin/env bash
if [[ "${1:-}" == "-c" && "${2:-}" == "%u %g %a" ]]; then
  mode="$(/usr/bin/stat -c '%a' "${@:3}")" || exit 1
  group="$(awk -F'\t' -v p="${*: -1}" '$1 == p {g = $2} END {print g + 0}' "${FAKE_GROUP_DB:-/dev/null}")"
  printf '%s %s %s\n' "${STAT_FAKE_UID:-0}" "$group" "$mode"
  exit 0
fi
exec /usr/bin/stat "$@"
EOF
# flock: record the argv and run the command without a real lock (/run is not
# writable in CI). FLOCK_BUSY=1 simulates a lock still held after the wait.
cat > "$BIN_ROOT/flock" <<'EOF'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${FLOCK_LOG:-/dev/null}"
[[ "${FLOCK_BUSY:-0}" == 1 ]] && exit 75
# The identity step locks an open descriptor: flock -x -w SECONDS FD.
[[ "$#" == 4 && "$1 $2" == "-x -w" && "$4" =~ ^[0-9]+$ ]] && exit "${FLOCK_ID_RC:-0}"
[[ "$1 $3" == "-E -w" ]] || exit 64
shift 5
exec "$@"
EOF
chmod +x "$BIN_ROOT/stat" "$BIN_ROOT/flock"
ROOT_PATH="$BIN_ROOT:$BIN:$PATH"

# A PATH with no systemctl anywhere: a symlink farm over the real bin dirs with
# the stubs layered on top and systemctl left out.
BIN_NOSYS="$WORK/bin-nosystemctl"
mkdir -p "$BIN_NOSYS"
for d in /usr/bin /usr/local/bin /usr/sbin; do
  for f in "$d"/*; do
    b="${f##*/}"
    [[ "$b" == "systemctl" ]] && continue
    [[ -e "$BIN_NOSYS/$b" ]] && continue
    ln -s "$f" "$BIN_NOSYS/$b"
  done
done
for f in "$BIN"/*; do
  b="${f##*/}"
  [[ "$b" == "systemctl" ]] && continue
  ln -sfn "$f" "$BIN_NOSYS/$b"
done
ln -sfn "$BIN_ROOT/id" "$BIN_NOSYS/id"

INSTALL_ARGV="$WORK/install-argv.log"
SYSTEMCTL_ARGV="$WORK/systemctl-argv.log"
SUDO_ARGV="$WORK/sudo-argv.log"
FLOCK_ARGV="$WORK/flock-argv.log"
NSS_DIR="$WORK/nss"
NSS_ARGV="$WORK/nss-argv.log"
FAKE_GROUP_DB="$WORK/fake-groups.tsv"
ADMIN_ENV="$WORK/etc/haven/admin-agent.env"
mkdir -p "$NSS_DIR"
# admin-agent.env goes only into a directory with no group or other write.
chmod 0755 "$WORK/etc/haven"
# reset_nss [extra passwd line] [extra group line] - a clean identity database:
# docker and haven-backup take GIDs 999 and 998, the login account 1000.
reset_nss() {
  printf '%s\n' 'root:x:0:0:root:/root:/bin/bash' 'fixture:x:1000:1000::/home/fixture:/bin/bash' \
    ${1:+"$1"} > "$NSS_DIR/passwd"
  printf '%s\n' 'root:x:0:' 'docker:x:999:' 'haven-backup:x:998:' 'fixture:x:1000:' \
    ${2:+"$2"} > "$NSS_DIR/group"
  printf '%s\n' 'root:*:20000::::::' > "$NSS_DIR/shadow"
  : > "$NSS_ARGV"
  rm -f "$WORK/data/.persona-identities"
}
reset_nss

# run_install log rc_name [extra args...] - the caller sets RUN_PATH and
# RUN_EXTRA for the variant.
run_install() {
  local log="$1" rc=0
  shift
  : > "$INSTALL_ARGV"; : > "$SYSTEMCTL_ARGV"; : > "$SUDO_ARGV"; : > "$FLOCK_ARGV"
  : > "$NSS_ARGV"; : > "$FAKE_GROUP_DB"
  env -u HAVEN_APP_DIR -u HAVEN_DATA_DIR -u HAVEN_LOG_DIR \
      -u HAVEN_WORK_DIR -u HAVEN_STACK_ENV_FILE \
      -u OPENHANDS_WORKSPACE -u AGENT_REPOS_DIR -u OPENHANDS_STATE_DIR \
      -u BACKUP_CONF_DIR -u RESTIC_CACHE_DIR -u HAVEN_HERMES_HOME_DIR \
      -u HAVEN_BACKUP_MODE -u BACKUP_CONTAINER_CONTROL \
      -u HAVEN_UID -u HAVEN_GID \
      -u HAVEN_POST_DEPLOY_VERIFY_CMD -u HAVEN_POST_DEPLOY_VERIFY_LOG \
      PATH="${RUN_PATH:-$BIN:$PATH}" \
      HAVEN_ENV_FILE="$LAYOUT" \
      HAVEN_SYSTEMD_UNIT_DIR="$SYSD" \
      HAVEN_POLKIT_RULES_DIR="$POLKITD" \
      HAVEN_SBIN_DIR="$SBIND" \
      INSTALL_ARGV_LOG="$INSTALL_ARGV" \
      SUDO_ARGV_LOG="$SUDO_ARGV" \
      SYSTEMCTL_LOG="$SYSTEMCTL_ARGV" \
      FLOCK_LOG="$FLOCK_ARGV" \
      NSS_DIR="$NSS_DIR" NSS_ARGV_LOG="$NSS_ARGV" FAKE_GROUP_DB="$FAKE_GROUP_DB" \
      HAVEN_ADMIN_AGENT_ENV="$ADMIN_ENV" \
      SYSTEMCTL_STATE="$WORK/sysstate" \
      SYSTEMCTL_UNIT_DIR="$SYSD" \
      LOCAL_DOMAIN=example.test OPENROUTER_API_KEY=stub RUNPOD_API_KEY=stub \
      RUNPOD_POD_ID=stub RUNPOD_HOST=stub PI_HOST=stub \
      PEER_HOSTNAMES="none" \
      USER=fixture \
      bash "$APP/install.sh" --non-interactive "$@" >> "$log" 2>&1 || rc=$?
  return "$rc"
}

reset_state() {
  rm -f "$SYSD/$UNIT" "$POLKITD/$RULE"
  rm -rf "${WORK:?}/sysstate"; mkdir -p "$WORK/sysstate"
}


# ---------------------------------------------------------------------------
echo "== (a) an absent unit is installed 0644 and byte-identical =="
reset_state
RUN_PATH="$ROOT_PATH"
: > "$WORK/a.log"
rc=0
run_install "$WORK/a.log" --no-start || rc=$?
check "(a) the run exits 0" "0" "$rc"
if [[ -f "$SYSD/$UNIT" ]]; then
  ok "(a) the unit was installed into the scratch unit dir"
else
  bad "(a) the unit was NOT installed"
  sed 's/^/      /' "$WORK/a.log" >&2
fi
check "(a) the installed unit has mode 0644" "644" "$(stat -c '%a' "$SYSD/$UNIT" 2>/dev/null)"
if cmp -s "$UNIT_SRC" "$SYSD/$UNIT"; then
  ok "(a) the installed unit is byte-identical to the tree"
else
  bad "(a) the installed unit differs from the tree"
fi
if grep -q 'EVENT .*event=deploy_unit_installed' "$WORK/log/install.log"; then
  ok "(a) deploy_unit_installed was logged"
else
  bad "(a) deploy_unit_installed was not logged"
fi

echo
echo "== (b) a stale unit is replaced by the tree content =="
stale_tmp="$WORK/stale.unit"
sed 's/^TimeoutStartSec=45min$/TimeoutStartSec=20min/' "$UNIT_SRC" > "$stale_tmp"
grep -qx 'TimeoutStartSec=20min' "$stale_tmp" \
  || bad "(b) could not build the stale fixture (no TimeoutStartSec=45min line)"
install -m 0644 "$stale_tmp" "$SYSD/$UNIT"
grep -qx 'TimeoutStartSec=20min' "$SYSD/$UNIT" \
  && ok "(b) the stale unit is in place before the run"
: > "$WORK/b.log"
rc=0
run_install "$WORK/b.log" --no-start || rc=$?
check "(b) the run exits 0" "0" "$rc"
if cmp -s "$UNIT_SRC" "$SYSD/$UNIT"; then
  ok "(b) the stale unit was refreshed to the tree content"
else
  bad "(b) the stale unit was NOT refreshed"
  diff -u "$UNIT_SRC" "$SYSD/$UNIT" | sed 's/^/      /' >&2 || true
fi
if grep -qx 'TimeoutStartSec=45min' "$SYSD/$UNIT"; then
  ok "(b) the host now enforces the 45-minute ceiling"
else
  bad "(b) the host does not enforce the 45-minute ceiling"
fi

echo
echo "== (c) the polkit rule is installed and refreshed byte-identically =="
reset_state
: > "$WORK/c.log"
rc=0
run_install "$WORK/c.log" --no-start || rc=$?
check "(c) the run exits 0" "0" "$rc"
if [[ -f "$POLKITD/$RULE" ]]; then
  ok "(c) the rule was installed into the scratch polkit dir"
else
  bad "(c) the rule was NOT installed"
  sed 's/^/      /' "$WORK/c.log" >&2
fi
check "(c) the installed rule has mode 0644" "644" "$(stat -c '%a' "$POLKITD/$RULE" 2>/dev/null)"
if cmp -s "$RULE_SRC" "$POLKITD/$RULE"; then
  ok "(c) the installed rule is byte-identical to the tree"
else
  bad "(c) the installed rule differs from the tree"
fi
if grep -q 'EVENT .*event=deploy_polkit_rule_installed' "$WORK/log/install.log"; then
  ok "(c) deploy_polkit_rule_installed was logged"
else
  bad "(c) deploy_polkit_rule_installed was not logged"
fi
if grep -qx 'reload polkit' "$SYSTEMCTL_ARGV"; then
  ok "(c) polkit was reloaded"
else
  bad "(c) polkit was not reloaded"
fi

# stale rule: corrupt the installed copy, re-run, expect the tree content back
printf '// stale\n' > "$POLKITD/$RULE"
: > "$WORK/c2.log"
rc=0
run_install "$WORK/c2.log" --no-start || rc=$?
check "(c) the refresh run exits 0" "0" "$rc"
if cmp -s "$RULE_SRC" "$POLKITD/$RULE"; then
  ok "(c) the stale rule was refreshed to the tree content"
else
  bad "(c) the stale rule was NOT refreshed"
  diff -u "$RULE_SRC" "$POLKITD/$RULE" | sed 's/^/      /' >&2 || true
fi

echo
echo "== (d) the template unit is never enabled and never started =="
if grep -E '^(enable|start|restart|stop|disable)[[:space:]]' "$SYSTEMCTL_ARGV" \
     | grep 'haven-deploy' >/dev/null; then
  bad "(d) systemctl was asked to enable/start/stop a haven-deploy unit"
  grep -E '^(enable|start|restart|stop|disable)[[:space:]]' "$SYSTEMCTL_ARGV" | sed 's/^/      /' >&2
else
  ok "(d) no enable/start/stop of any haven-deploy unit was recorded"
fi
if grep -qxF 'daemon-reload' "$SYSTEMCTL_ARGV"; then
  ok "(d) daemon-reload was recorded so the new unit is visible"
else
  bad "(d) daemon-reload was not recorded"
fi
if grep -Eq '^[[:space:]]*Restart=' "$UNIT_SRC"; then
  bad "(d) the unit gained a Restart= policy"
else
  ok "(d) the unit carries no Restart= policy"
fi
if grep -Eq '^[[:space:]]*TimeoutStartSec=45min' "$UNIT_SRC"; then
  ok "(d) the unit keeps TimeoutStartSec=45min"
else
  bad "(d) the unit lost TimeoutStartSec=45min"
fi

echo
echo "== idempotency: a second identical run succeeds and changes nothing =="
reset_state
: > "$WORK/idem1.log"
rc=0
run_install "$WORK/idem1.log" --no-start || rc=$?
check "the first run exits 0" "0" "$rc"
cp "$SYSD/$UNIT" "$WORK/unit-first.bin" 2>/dev/null || true
cp "$POLKITD/$RULE" "$WORK/rule-first.bin" 2>/dev/null || true
: > "$WORK/idem2.log"
rc=0
run_install "$WORK/idem2.log" --no-start || rc=$?
check "the second run exits 0" "0" "$rc"
if cmp -s "$WORK/unit-first.bin" "$SYSD/$UNIT"; then
  ok "the second run leaves the unit byte-identical"
else
  bad "the second run changed the unit file"
fi
if cmp -s "$WORK/rule-first.bin" "$POLKITD/$RULE"; then
  ok "the second run leaves the rule byte-identical"
else
  bad "the second run changed the rule file"
fi
if grep -qiE 'error|cannot|failed' "$WORK/idem2.log"; then
  bad "the second run printed an error"
  grep -iE 'error|cannot|failed' "$WORK/idem2.log" | sed 's/^/      /' >&2
else
  ok "the second run printed no error"
fi

echo
echo "== (e) a non-root run warns and writes nothing =="
reset_state
RUN_PATH="$BIN:$PATH"
: > "$WORK/e.log"
rc=0
run_install "$WORK/e.log" --no-start || rc=$?
check "(e) the non-root run still exits 0" "0" "$rc"
if grep -q 'needs root' "$WORK/e.log"; then
  ok "(e) the non-root run warns about the deploy wiring"
else
  bad "(e) the non-root run did not warn"
fi
if grep -q 'EVENT .*event=deploy_unit_install_failed .*reason=not_root' "$WORK/log/install.log"; then
  ok "(e) deploy_unit_install_failed reason=not_root was logged"
else
  bad "(e) deploy_unit_install_failed reason=not_root was not logged"
fi
if grep -q 'EVENT .*event=deploy_polkit_rule_install_failed .*reason=not_root' "$WORK/log/install.log"; then
  ok "(e) deploy_polkit_rule_install_failed reason=not_root was logged"
else
  bad "(e) deploy_polkit_rule_install_failed reason=not_root was not logged"
fi
if [[ -e "$SYSD/$UNIT" || -e "$POLKITD/$RULE" ]]; then
  bad "(e) the non-root run wrote a file"
else
  ok "(e) the non-root run wrote no file"
fi
if grep -q 'haven-deploy' "$INSTALL_ARGV" || grep -q 'haven-deploy' "$SYSTEMCTL_ARGV"; then
  bad "(e) the non-root run tried to install or reload the deploy unit"
else
  ok "(e) the non-root run made no install/systemctl call for the deploy wiring"
fi
if grep -q 'haven-deploy' "$SUDO_ARGV"; then
  bad "(e) the non-root run shelled out through sudo"
  grep 'haven-deploy' "$SUDO_ARGV" | sed 's/^/      sudo /' >&2
else
  ok "(e) the non-root run made no sudo call for the deploy wiring"
fi

echo
echo "== (f) a run without systemctl warns and writes nothing =="
reset_state
RUN_PATH="$BIN_NOSYS"
: > "$WORK/f.log"
rc=0
run_install "$WORK/f.log" --no-start || rc=$?
check "(f) the run without systemctl still exits 0" "0" "$rc"
if grep -q 'systemctl is unavailable' "$WORK/f.log"; then
  ok "(f) the run without systemctl warns"
else
  bad "(f) the run without systemctl did not warn"
fi
if grep -q 'EVENT .*event=deploy_unit_install_failed .*reason=systemctl_missing' "$WORK/log/install.log"; then
  ok "(f) deploy_unit_install_failed reason=systemctl_missing was logged"
else
  bad "(f) deploy_unit_install_failed reason=systemctl_missing was not logged"
fi
if [[ -e "$SYSD/$UNIT" || -e "$POLKITD/$RULE" ]]; then
  bad "(f) the run without systemctl installed a file anyway"
else
  ok "(f) the run without systemctl installed nothing"
fi

echo
echo "== (h) a --no-start run still places both files =="
reset_state
RUN_PATH="$ROOT_PATH"
: > "$WORK/h.log"
rc=0
run_install "$WORK/h.log" --no-start || rc=$?
check "(h) the --no-start run exits 0" "0" "$rc"
if [[ -f "$SYSD/$UNIT" && -f "$POLKITD/$RULE" ]]; then
  ok "(h) --no-start placed the unit and the rule"
else
  bad "(h) --no-start did not place the unit and the rule"
  sed 's/^/      /' "$WORK/h.log" >&2
fi
if grep -q -- '--no-start requested' "$WORK/h.log"; then
  ok "(h) the run really took the --no-start path"
else
  bad "(h) the run did not take the --no-start path"
fi

echo
echo "== (i) the admin agent unit is rendered, enabled and restarted under the lock =="
AGENT_UNIT="haven-admin-agent.service"
AGENT_DIR="$WORK/data/admin-agent"
reset_admin() {
  reset_state
  rm -f "$SYSD/$AGENT_UNIT"
  rm -rf "$AGENT_DIR"
  chmod 0755 "$WORK/data"
}
reset_admin
# A group-only haven-admin entry is not a usable identity, so (i) covers the
# root-only agent; (j) below covers the console identity.
reset_nss "" "haven-admin:x:995:"
mkdir -p "$AGENT_DIR"; chmod 0777 "$AGENT_DIR"
RUN_PATH="$ROOT_PATH"
: > "$WORK/i.log"
rc=0
run_install "$WORK/i.log" --no-start || rc=$?
check "(i) the run exits 0" "0" "$rc"
if [[ -f "$SYSD/$AGENT_UNIT" ]]; then
  ok "(i) the agent unit was installed"
else
  bad "(i) the agent unit was NOT installed"
  sed 's/^/      /' "$WORK/i.log" >&2
fi
check "(i) the agent unit has mode 0644" "644" "$(stat -c '%a' "$SYSD/$AGENT_UNIT" 2>/dev/null)"
if grep -q '@HAVEN_' "$SYSD/$AGENT_UNIT" 2>/dev/null; then
  bad "(i) the rendered unit still holds a placeholder"
else
  ok "(i) the rendered unit holds no placeholder"
fi
check "(i) ExecStart runs the agent from this checkout" \
  "ExecStart=/usr/bin/python3 -IB $APP/admin/agent/haven_admin_agent.py" \
  "$(grep '^ExecStart=' "$SYSD/$AGENT_UNIT" 2>/dev/null)"
check "(i) the agent is told this checkout" \
  "Environment=HAVEN_ADMIN_APP_DIR=$APP" \
  "$(grep '^Environment=HAVEN_ADMIN_APP_DIR=' "$SYSD/$AGENT_UNIT" 2>/dev/null)"
if diff <(sed "s|@HAVEN_APP_DIR@|$APP|g" "$REPO/admin/agent/$AGENT_UNIT") "$SYSD/$AGENT_UNIT" >/dev/null; then
  ok "(i) the unit differs from the template only by the rendered path"
else
  bad "(i) the unit differs from the template beyond the rendered path"
fi
check "(i) a 0777 socket directory is repaired to 0750" "750" "$(stat -c '%a' "$AGENT_DIR" 2>/dev/null)"
if grep -qxF -- "-d -o root -g 0 -m 0750 $AGENT_DIR" "$INSTALL_ARGV"; then
  ok "(i) the socket directory is made root:root 0750"
else
  bad "(i) the socket directory was not made root:root 0750"
  sed 's/^/      install /' "$INSTALL_ARGV" >&2
fi
if grep -qxF "enable $AGENT_UNIT" "$SYSTEMCTL_ARGV"; then
  ok "(i) the agent unit was enabled"
else
  bad "(i) the agent unit was not enabled"
fi
check "(i) the restart holds the persona apply lock" \
  "-E 75 -w 300 /run/haven-persona-apply.lock systemctl restart $AGENT_UNIT" \
  "$(grep -v '^-x ' "$FLOCK_ARGV")"
if grep -qxF "restart $AGENT_UNIT" "$SYSTEMCTL_ARGV"; then
  ok "(i) the agent unit was restarted"
else
  bad "(i) the agent unit was not restarted"
fi
if grep -q 'admin-agent.env' "$INSTALL_ARGV" || [[ -n "$(find "$WORK" -name 'admin-agent.env' -print -quit)" ]]; then
  bad "(i) the run wrote an admin-agent.env"
else
  ok "(i) the run wrote no admin-agent.env (root only without the identity)"
fi
if grep -q 'EVENT .*event=admin_agent_installed' "$WORK/log/install.log"; then
  ok "(i) admin_agent_installed was logged"
else
  bad "(i) admin_agent_installed was not logged"
fi

cp "$SYSD/$AGENT_UNIT" "$WORK/agent-first.unit" 2>/dev/null || true
: > "$WORK/i2.log"
rc=0
run_install "$WORK/i2.log" --no-start || rc=$?
check "(i) the rerun exits 0" "0" "$rc"
if cmp -s "$WORK/agent-first.unit" "$SYSD/$AGENT_UNIT"; then
  ok "(i) the rerun leaves the agent unit byte-identical"
else
  bad "(i) the rerun changed the agent unit"
fi
check "(i) the rerun keeps the socket directory 0750" "750" "$(stat -c '%a' "$AGENT_DIR" 2>/dev/null)"
if grep -q 'admin-agent' < <(grep -F '[ ! ]' "$WORK/i2.log"); then
  bad "(i) the rerun warned about the agent"
  grep -F '[ ! ]' "$WORK/i2.log" | grep 'admin-agent' | sed 's/^/      /' >&2
else
  ok "(i) the rerun printed no agent warning"
fi

# A persona change still holds the lock: the agent is not restarted.
: > "$WORK/i3.log"
rc=0
FLOCK_BUSY=1 run_install "$WORK/i3.log" --no-start || rc=$?
check "(i) a held lock still exits 0" "0" "$rc"
if grep -q 'persona change is still running' "$WORK/i3.log" &&
   ! grep -qxF "restart $AGENT_UNIT" "$SYSTEMCTL_ARGV"; then
  ok "(i) a held lock skips the restart and warns"
else
  bad "(i) a held lock did not skip the restart with a warning"
fi

# Unsafe layouts install nothing and never restart the agent.
for variant in group_write not_root symlink; do
  reset_admin
  case "$variant" in
    group_write) chmod 0775 "$WORK/data" ;;
    symlink) mkdir -p "$WORK/elsewhere"; ln -s "$WORK/elsewhere" "$AGENT_DIR" ;;
  esac
  : > "$WORK/i-$variant.log"
  rc=0
  if [[ "$variant" == not_root ]]; then
    STAT_FAKE_UID=1000 run_install "$WORK/i-$variant.log" --no-start || rc=$?
  else
    run_install "$WORK/i-$variant.log" --no-start || rc=$?
  fi
  check "(i) $variant: the run exits 0" "0" "$rc"
  if [[ -e "$SYSD/$AGENT_UNIT" ]] || grep -q "$AGENT_UNIT" "$SYSTEMCTL_ARGV"; then
    bad "(i) $variant: the agent unit was installed or touched"
  else
    ok "(i) $variant: the agent unit was neither installed nor touched"
  fi
  if grep -q "Not installing $AGENT_UNIT" "$WORK/i-$variant.log"; then
    ok "(i) $variant: the run warns"
  else
    bad "(i) $variant: the run did not warn"
  fi
done
if [[ -z "$(ls -A "$WORK/elsewhere")" ]]; then
  ok "(i) the symlinked socket directory was not followed"
else
  bad "(i) the symlinked socket directory was followed"
fi
reset_admin

echo
echo "== (i2) the read-only Docker proxy unit is rendered, enabled and restarted =="
PROXY_UNIT="haven-docker-proxy.service"
if diff <(sed -e "s|@HAVEN_APP_DIR@|$APP|g" -e "s|@HAVEN_DATA_DIR@|$WORK/data|g" "$REPO/status/$PROXY_UNIT") \
     "$SYSD/$PROXY_UNIT" >/dev/null && ! grep -q '@HAVEN_' "$SYSD/$PROXY_UNIT"; then
  ok "(i2) the unit differs from the template only by the rendered paths"
else
  bad "(i2) the unit was not rendered as expected"
fi
if grep -qxF "enable $PROXY_UNIT" "$SYSTEMCTL_ARGV" && grep -qxF "restart $PROXY_UNIT" "$SYSTEMCTL_ARGV"; then
  ok "(i2) the unit is enabled and restarted"
else
  bad "(i2) the unit was not enabled and restarted"
fi

echo
echo "== (j) the haven-admin console identity, socket group and admin-agent.env =="
stack_get() { grep -E "^$1=" "$STACK" | tail -1 | cut -d= -f2-; }
expect_no_identity() {  # LABEL LOG
  local label="$1" log="$2"
  check "(j) $label: HAVEN_ADMIN_UID is empty" "" "$(stack_get HAVEN_ADMIN_UID)"
  check "(j) $label: HAVEN_ADMIN_GID is empty" "" "$(stack_get HAVEN_ADMIN_GID)"
  if grep -qE '^(useradd|groupadd)' "$NSS_ARGV"; then
    bad "(j) $label: an account or group was created"
  else
    ok "(j) $label: no account or group was created"
  fi
  if [[ -e "$ADMIN_ENV" ]]; then
    bad "(j) $label: admin-agent.env is present"
  else
    ok "(j) $label: admin-agent.env is absent (the agent is root-only)"
  fi
  if grep -qxF -- "-d -o root -g 0 -m 0750 $AGENT_DIR" "$INSTALL_ARGV"; then
    ok "(j) $label: the socket directory is root:root 0750"
  else
    bad "(j) $label: the socket directory is not root:root 0750"
  fi
  if grep -q 'haven-admin console identity is unusable' "$log" &&
     grep -q 'EVENT .*event=admin_identity_failed' "$WORK/log/install.log"; then
    ok "(j) $label: the run warns and records admin_identity_failed"
  else
    bad "(j) $label: the run did not warn about the unusable identity"
  fi
}

reset_admin
reset_nss
# A persona reservation the ledger holds but no account uses yet must be skipped.
printf 'assistant:997:997\n' > "$WORK/data/.persona-identities"
chmod 0600 "$WORK/data/.persona-identities"
: > "$WORK/j.log"
rc=0
run_install "$WORK/j.log" --no-start || rc=$?
check "(j) the run exits 0" "0" "$rc"
check "(j) the group is created with the first free system GID" \
  "groupadd --system --gid 996 -- haven-admin" "$(grep '^groupadd' "$NSS_ARGV")"
check "(j) the account has no home, no login and its own group only" \
  "useradd --system --uid 996 --gid 996 --no-user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin -- haven-admin" \
  "$(grep '^useradd' "$NSS_ARGV")"
check "(j) HAVEN_ADMIN_UID is in the stack env" "996" "$(stack_get HAVEN_ADMIN_UID)"
check "(j) HAVEN_ADMIN_GID is in the stack env" "996" "$(stack_get HAVEN_ADMIN_GID)"
check "(j) HAVEN_ADMIN_CODE_SHA is the hash of the console source and static files (#431, #438)" \
  "$(admin_code_sha)" "$(stack_get HAVEN_ADMIN_CODE_SHA)"
check "(j) allocation holds the persona provisioning lock" "1" "$(grep -cE '^-x -w 60 [0-9]+$' "$FLOCK_ARGV")"
if grep -qxF -- "-d -o root -g 996 -m 0750 $AGENT_DIR" "$INSTALL_ARGV"; then
  ok "(j) the socket directory is made root:996 0750"
else
  bad "(j) the socket directory was not made root:<admin GID> 0750"
  sed 's/^/      install /' "$INSTALL_ARGV" >&2
fi
check "(j) admin-agent.env has mode 0600" "600" "$(stat -c '%a' "$ADMIN_ENV" 2>/dev/null)"
check "(j) admin-agent.env holds only the two IDs" \
  $'HAVEN_ADMIN_UID=996\nHAVEN_ADMIN_GID=996' "$(grep -v '^#' "$ADMIN_ENV" 2>/dev/null)"
check "(j) admin-agent.env leaves no temporary file" "" "$(find "${ADMIN_ENV%/*}" -name 'admin-agent.env.tmp' -print)"
if grep -qxF "restart $AGENT_UNIT" "$SYSTEMCTL_ARGV" &&
   grep -q 'EVENT .*event=admin_identity_created .*uid=996' "$WORK/log/install.log" &&
   grep -q 'EVENT .*event=admin_agent_installed' "$WORK/log/install.log"; then
  ok "(j) the agent is restarted with the identity and both events are logged"
else
  bad "(j) the agent was not restarted with the identity, or an event is missing"
fi

cp "$ADMIN_ENV" "$WORK/admin-env-first" 2>/dev/null || true
cp "$STACK" "$WORK/stack-first" 2>/dev/null || true
: > "$WORK/j2.log"
rc=0
run_install "$WORK/j2.log" --no-start || rc=$?
check "(j) the rerun exits 0" "0" "$rc"
if grep -qE '^(useradd|groupadd)' "$NSS_ARGV"; then
  bad "(j) the rerun created an account or group"
else
  ok "(j) the rerun creates nothing"
fi
check "(j) the rerun keeps the same UID" "996" "$(stack_get HAVEN_ADMIN_UID)"
check "(j) the rerun keeps the same console hash when the source is unchanged" \
  "$(admin_code_sha)" "$(stack_get HAVEN_ADMIN_CODE_SHA)"
check "(j) the stack env holds one HAVEN_ADMIN_UID and one HAVEN_ADMIN_GID" "2" \
  "$(grep -cE '^HAVEN_ADMIN_(UID|GID)=' "$STACK")"
if cmp -s "$WORK/admin-env-first" "$ADMIN_ENV"; then
  ok "(j) the rerun leaves admin-agent.env byte-identical"
else
  bad "(j) the rerun changed admin-agent.env"
fi
check "(j) the rerun keeps one haven-admin account" "1" "$(grep -c '^haven-admin:' "$NSS_DIR/passwd")"
if grep -qi 'admin' < <(grep -F '[ ! ]' "$WORK/j2.log"); then
  bad "(j) the rerun warned about the console"
else
  ok "(j) the rerun printed no console warning"
fi

# Refusals. Each starts from the identity created above, then breaks it.
refuse_case() {  # LABEL
  : > "$WORK/j-$1.log"
  rc=0
  run_install "$WORK/j-$1.log" --no-start || rc=$?
  check "(j) $1: the run exits 0" "0" "$rc"
  expect_no_identity "$1" "$WORK/j-$1.log"
}
ADMIN_PW='haven-admin:x:996:996::/nonexistent:/usr/sbin/nologin'
reset_nss "$ADMIN_PW" 'haven-admin:x:996:'
printf 'haven-admin:!:20000::::::\n' >> "$NSS_DIR/shadow"
printf 'admin:995:995\n' > "$WORK/data/.persona-identities"
refuse_case persona_admin
check "(j) persona_admin: the reason is logged" "1" "$(grep -c 'event=admin_identity_failed .*reason=persona_admin' "$WORK/log/install.log")"

reset_nss "$ADMIN_PW"$'\nother:x:1234:996::/home/other:/bin/sh' 'haven-admin:x:996:'
printf 'haven-admin:!:20000::::::\n' >> "$NSS_DIR/shadow"
refuse_case shared_gid

reset_nss "$ADMIN_PW" 'haven-admin:x:996:'
printf 'haven-admin:!:20000::::::\n' >> "$NSS_DIR/shadow"
printf 'assistant:996:996\n' > "$WORK/data/.persona-identities"
refuse_case persona_uid

reset_nss "$ADMIN_PW" $'haven-admin:x:996:\nstaff:x:50:haven-admin'
printf 'haven-admin:!:20000::::::\n' >> "$NSS_DIR/shadow"
refuse_case extra_group

reset_nss 'haven-admin:x:996:996::/nonexistent:/bin/bash' 'haven-admin:x:996:'
printf 'haven-admin:!:20000::::::\n' >> "$NSS_DIR/shadow"
refuse_case login_shell

reset_nss "$ADMIN_PW" 'haven-admin:x:996:'
printf 'haven-admin:notlocked:20000::::::\n' >> "$NSS_DIR/shadow"
refuse_case password_set

reset_nss 'haven-admin:x:1000:1000::/nonexistent:/usr/sbin/nologin' 'haven-admin:x:1000:'
printf 'haven-admin:!:20000::::::\n' >> "$NSS_DIR/shadow"
refuse_case haven_uid

reset_nss
FLOCK_ID_RC=1 refuse_case lock_busy
reset_admin
reset_nss

# ---------------------------------------------------------------------------
# (k) service entry points are pinned (#372). Every unit file that install.sh
# installs (found by its name in install.sh, so a new install is covered
# automatically) must run a script that exists and is in the pinned list.
# Renaming a unit's entry file breaks the unit during a deploy.
PINNED_ENTRY_POINTS='
haven-admin-agent.service admin/agent/haven_admin_agent.py
haven-backup-capture.service backup/backup-containers.sh
haven-backup-capture.service backup/backup-staging.sh
haven-backup-capture.service backup/backup.sh
haven-backup-cleanup.service backup/backup-staging.sh
haven-backup-check.service backup/backup-staging.sh
haven-backup-check.service backup/backup.sh
haven-backup-forget.service backup/backup.sh
haven-backup-restore-test.service backup/backup-staging.sh
haven-backup-restore-test.service backup/restore.sh
haven-backup-upload.service backup/backup.sh
haven-backup.service backup/backup.sh
haven-check.service backup/backup.sh
haven-deploy@.service scripts/deploy-instance.sh
haven-docker-prune.service scripts/prune-docker-cache.sh
haven-docker-proxy.service status/docker_proxy.py
haven-firewall.service scripts/sandbox-firewall.sh
haven-matrix-cleanup.service scripts/matrix-cleanup.py
haven-matrix.service scripts/matrix-server.sh
haven-persona-keys.service scripts/persona-unlock-boot.sh
haven-persona-start.service scripts/persona-reconcile.sh
haven-r2-rotation.service scripts/haven-secrets.py
haven-secrets.service scripts/haven-secrets.py
haven-tls-check.service scripts/tls-audit.sh
haven-tls-check.service scripts/tls-check.sh
'
found_entries=""
while IFS= read -r unit_file; do
  uname="$(basename "$unit_file")"
  grep -qF -- "$uname" "$REPO/install.sh" || continue
  while IFS= read -r rel; do
    found_entries+="${uname} ${rel}"$'\n'
  done < <(grep -E '^ExecStart(Pre)?=' "$unit_file" |
    grep -oE '(@HAVEN_APP_DIR@|__REPO_DIR__|/opt/haven)/[^[:space:]]+' |
    sed -E 's#^(@HAVEN_APP_DIR@|__REPO_DIR__|/opt/haven)/##' | sort -u)
done < <(cd "$REPO" && find . -name '*.service' -not -path './.git/*' | sed 's#^\./##' | sort | sed "s#^#$REPO/#")
found_entries="$(printf '%s' "$found_entries" | sort -u)"
pinned_sorted="$(printf '%s' "$PINNED_ENTRY_POINTS" | sed '/^$/d' | sort -u)"
missing_entries=""
while read -r uname rel; do
  [[ -n "$uname" ]] || continue
  [[ -f "$REPO/$rel" ]] || missing_entries+=" ${uname}:${rel}"
done <<< "$found_entries"
if [[ -z "$missing_entries" && "$found_entries" == "$pinned_sorted" && -n "$found_entries" ]]; then
  ok "(k) service entry points exist and match the pinned list"
else
  bad "(k) service entry points differ from the pinned list. Renaming a unit's entry file is an owner decision (see #372); deploys re-render units and a renamed script breaks the service. Missing files:${missing_entries:- none}. Found:
${found_entries}
Pinned:
${pinned_sorted}"
fi

# (l) the haven-admin network is moved to the pinned subnet before compose up
# (#484). A fake docker keeps its state in files and logs every call. Network
# state: $S/net (absent unless present), $S/subnet, $S/ipv6, $S/ctrs (ids).
echo "(l) haven-admin network reconcile (#484)"
OVERLAY="$REPO/admin/docker-compose.admin.yml"
ADMIN_LIB="$REPO/scripts/lib/admin-network.sh"
PINNED="$(bash -c 'source "$1"; admin_network_pinned_subnet "$2"' _ "$ADMIN_LIB" "$OVERLAY")"
PROXY_ADDR="$(sed -n 's/^ *HAVEN_ADMIN_PROXY_ADDR: *\([0-9.]*\).*/\1/p' "$OVERLAY")"
IPV4_PIN="$(bash -c 'source "$1"; admin_network_pinned_addrs "$2"' _ "$ADMIN_LIB" "$OVERLAY" | awk '$1 == "haven-proxy" { print $2 }')"
if python3 - "$PINNED" "$PROXY_ADDR" "$IPV4_PIN" <<'PY'
import ipaddress, sys
net = ipaddress.ip_network(sys.argv[1])
assert ipaddress.ip_address(sys.argv[2]) in net
assert sys.argv[2] == sys.argv[3]
PY
then ok "(l) pinned subnet ${PINNED} is read from the overlay and holds HAVEN_ADMIN_PROXY_ADDR ${PROXY_ADDR}"
else bad "(l) overlay subnet '${PINNED}', proxy addr '${PROXY_ADDR}' and Caddy ipv4_address '${IPV4_PIN}' drifted"; fi
PIN_ADDRS="$(bash -c 'source "$1"; admin_network_pinned_addrs "$2"' _ "$ADMIN_LIB" "$OVERLAY" | tr '\n' ';')"
check "(l) overlay pins each admin-net member (proxy .2, console .3, status .4)" \
  "haven-admin 172.28.250.3;haven-proxy 172.28.250.2;haven-status 172.28.250.4;" "$(printf '%s' "$PIN_ADDRS" | tr ';' '\n' | sort | tr '\n' ';')"
if awk '/admin_network_reconcile "\$APP_DIR/{r=NR} /"\$\{COMPOSE\[@\]\}" up "\$\{UP_ARGS/{u=NR} END{exit !(r && u && r<u)}' "$REPO/install.sh"; then
  ok "(l) install.sh reconciles the network before the compose up"
else bad "(l) install.sh does not call admin_network_reconcile before compose up"; fi

NETBIN="$WORK/netbin"; mkdir -p "$NETBIN"
cat > "$NETBIN/docker" <<'EOF'
#!/usr/bin/env bash
S="$NET_STATE"
printf '%s\n' "$*" >> "$S/calls"
case "$1 $2" in
  "network ls") [[ -f "$S/net" ]] && echo haven-admin; echo haven-canvas-egress; exit 0 ;;
  "network inspect")
    [[ "$3" == haven-admin && -f "$S/net" ]] || exit 1
    case "$*" in
      *IPv4Address*) [[ -f "$S/members" ]] && cat "$S/members" ;;
      *EnableIPv6*) echo "$(cat "$S/ipv6") $(cat "$S/subnet")|$(cat "$S/iprange" 2>/dev/null);" ;;
      *) tr '\n' ' ' < "$S/ctrs" ;;
    esac; exit 0 ;;
  "network disconnect") [[ "$3" == -f && "$4" == haven-admin ]] || exit 1
    grep -qx "$5" "$S/ctrs" || exit 1; echo "$5" >> "$S/disconnected"; exit 0 ;;
  "network rm") [[ "$3" == haven-admin ]] || exit 1
    [[ -f "$S/rm_fails" ]] && exit 1; mv "$S/net" "$S/net.gone"; exit 0 ;;
  "network connect") [[ "$3" == --ip && "$5" == haven-admin ]] || exit 1
    [[ -f "$S/connect_fails" ]] && exit 1
    echo "$6 $4" >> "$S/connected"; echo "$6 $4/28" >> "$S/members"; exit 0 ;;
  "inspect --format")
    if [[ -f "$S/console_running" && "$4" == haven-admin ]] || grep -qx "$4" "$S/running_names" 2>/dev/null; then echo true; else echo false; fi; exit 0 ;;
  "stop haven-admin") echo stopped >> "$S/stopped"; exit 0 ;;
esac
exit 1
EOF
chmod +x "$NETBIN/docker"

# net_case NAME SUBNET|absent IPV6 [CONTAINER_ID...]: a fresh fake network state.
net_case() {
  NET_STATE="$WORK/net-$1"; export NET_STATE; mkdir -p "$NET_STATE"
  : > "$NET_STATE/calls"; : > "$NET_STATE/ctrs"
  if [[ "$2" != absent ]]; then
    : > "$NET_STATE/net"; echo "$2" > "$NET_STATE/subnet"; echo "$3" > "$NET_STATE/ipv6"
    shift 3
    (( $# == 0 )) || printf '%s\n' "$@" > "$NET_STATE/ctrs"
  fi
}
net_run() {
  PATH="$NETBIN:$PATH" bash -c '
    ok() { :; }; warn() { :; }; log() { :; }
    event() { printf "%s\n" "$1" >> "$NET_STATE/events"; }
    source "$1"; admin_network_reconcile "$2"' _ "$ADMIN_LIB" "$OVERLAY"
}
# Only the haven-admin network is ever named by a mutating call.
only_admin() { ! grep -qvE '^(network (rm|disconnect) .*haven-admin|[^n]|network (ls|inspect))' "$NET_STATE/calls"; }

net_case absent absent; net_run; rc=$?
if (( rc == 0 )) && ! grep -qE '^(network rm|network disconnect|stop)' "$NET_STATE/calls"; then ok "(l) network absent: no action"
else bad "(l) network absent: rc=$rc calls: $(cat "$NET_STATE/calls")"; fi

net_case right "$PINNED" false aaa111
printf 'haven-proxy 172.28.250.2/28\nhaven-admin 172.28.250.3/28\nhaven-status 172.28.250.4/28\n' > "$NET_STATE/members"
net_run; rc=$?
if (( rc == 0 )) && ! grep -qE '^(network rm|network disconnect|stop)' "$NET_STATE/calls" && [[ -f "$NET_STATE/net" ]]; then
  ok "(l) network already correct: not removed, no container touched"
else bad "(l) network correct: rc=$rc calls: $(cat "$NET_STATE/calls")"; fi
net_run; rc=$?
if (( rc == 0 )) && [[ -f "$NET_STATE/net" ]]; then ok "(l) a second run on the correct network is still a no-op"
else bad "(l) rerun rc=$rc"; fi

net_case old 172.28.99.0/24 false cad000proxy cad111admin
: > "$NET_STATE/console_running"; net_run; rc=$?
if (( rc == 0 )) && [[ ! -f "$NET_STATE/net" ]] \
   && [[ "$(sort "$NET_STATE/disconnected")" == "$(printf 'cad000proxy\ncad111admin\n')" ]] \
   && [[ -f "$NET_STATE/stopped" ]] && only_admin \
   && ! grep -q 'haven-status' "$NET_STATE/calls"; then
  ok "(l) old subnet: haven-admin stopped, only the attached containers disconnected, network removed"
else bad "(l) old subnet: rc=$rc calls: $(cat "$NET_STATE/calls")"; fi
net_run; rc=$?
if (( rc == 0 )) && (( $(grep -c '^network rm' "$NET_STATE/calls") == 1 )); then
  ok "(l) rerun after removal (network absent) is a no-op"
else bad "(l) rerun after removal rc=$rc"; fi

# #484 recovery: the host's network has the right subnet but haven-admin took
# Caddy's .2 and status is on a dynamic address. Stale -> recreated cleanly, with
# only the attached containers disconnected (haven-status is attached here too, so
# the disconnect list comes from the network, never from the compose file).
net_case members "$PINNED" false cad000proxy cad111admin cad222status
printf 'haven-admin 172.28.250.2/28\nhaven-proxy 172.28.250.9/28\nhaven-status 172.28.250.5/28\n' > "$NET_STATE/members"
: > "$NET_STATE/console_running"; net_run; rc=$?
if (( rc == 0 )) && [[ ! -f "$NET_STATE/net" ]] && (( $(wc -l < "$NET_STATE/disconnected") == 3 )) && only_admin; then
  ok "(l) right subnet but a member off its pinned address: network recreated"
else bad "(l) member off pinned address rc=$rc calls: $(cat "$NET_STATE/calls")"; fi
# A container that is not pinned holding .2 is stale on its own.
net_case stranger "$PINNED" false cad999x
printf 'haven-proxy 172.28.250.2/28\nsome-other 172.28.250.4/28\n' > "$NET_STATE/members"
net_run; rc=$?
if (( rc == 0 )) && [[ ! -f "$NET_STATE/net" ]]; then ok "(l) an unpinned container holding a pinned address: network recreated"
else bad "(l) stranger on a pinned address rc=$rc"; fi
# An ip_range in the live ipam (a different config) is stale.
net_case iprange "$PINNED" false; echo 172.28.250.8/29 > "$NET_STATE/iprange"; net_run; rc=$?
if (( rc == 0 )) && [[ ! -f "$NET_STATE/net" ]]; then ok "(l) a live ip_range that the overlay lacks: network recreated"
else bad "(l) ip_range rc=$rc"; fi

# Docker renders an unset IPRange as a zero netip.Prefix: "invalid Prefix" (or
# <nil>, or empty). With members on their pinned addresses that is a no-op.
for zero in "invalid Prefix" "<nil>" ""; do
  net_case "zero-${#zero}" "$PINNED" false aaa111
  printf 'haven-proxy 172.28.250.2/28\nhaven-admin 172.28.250.3/28\nhaven-status 172.28.250.4/28\n' > "$NET_STATE/members"
  printf '%s' "$zero" > "$NET_STATE/iprange"; : > "$NET_STATE/events"
  net_run; rc=$?
  if (( rc == 0 )) && grep -qx admin_network_ok "$NET_STATE/events" && [[ -f "$NET_STATE/net" ]] \
     && ! grep -qE '^(network rm|network disconnect|stop)' "$NET_STATE/calls"; then
    ok "(l) zero IPRange '${zero}': no-op, admin_network_ok, nothing removed"
  else bad "(l) zero IPRange '${zero}' rc=$rc events: $(cat "$NET_STATE/events") calls: $(cat "$NET_STATE/calls")"; fi
done
# A zero Subnet is a mismatch, not a crash.
net_case zerosub "invalid Prefix" false; net_run; rc=$?
if (( rc == 0 )) && [[ ! -f "$NET_STATE/net" ]]; then ok "(l) zero Subnet: treated as a mismatch, network recreated"
else bad "(l) zero Subnet rc=$rc"; fi

net_case oldv6 "$PINNED" true; net_run; rc=$?
if (( rc == 0 )) && [[ ! -f "$NET_STATE/net" && ! -f "$NET_STATE/stopped" && ! -f "$NET_STATE/disconnected" ]]; then
  ok "(l) right subnet with IPv6 on: removed; console not running so not stopped; nothing to disconnect"
else bad "(l) ipv6 case rc=$rc"; fi

net_case rmfail 172.28.99.0/24 false cad000proxy; touch "$NET_STATE/rm_fails"; net_run; rc=$?
if (( rc != 0 )) && grep -qx admin_network_remove_failed "$NET_STATE/events" && [[ -f "$NET_STATE/net" ]]; then
  ok "(l) removal failure: reconcile fails"
else bad "(l) removal failure rc=$rc"; fi
if grep -qE 'die "Could not move the haven-admin network' "$REPO/install.sh"; then
  ok "(l) install.sh turns a reconcile failure into die, before compose up"
else bad "(l) install.sh has no die on reconcile failure"; fi

# Recreate path (#484): the network is removed while Caddy keeps running with an
# unchanged config; after compose up the post-up check puts every member back.
verify_run() {
  PATH="$NETBIN:$PATH" bash -c '
    ok() { :; }; warn() { :; }; log() { :; }
    event() { printf "%s\n" "$1" >> "$NET_STATE/events"; }
    source "$1"; ADMIN_NETWORK_DETACHED=("${@:3}"); admin_network_verify "$2"' _ "$ADMIN_LIB" "$OVERLAY" "$@"
}
net_case recreate 172.28.99.0/24 false cad000proxy cad111admin cad222status
printf 'haven-proxy 172.28.250.9/28\nhaven-admin 172.28.250.5/28\nhaven-status 172.28.250.4/28\n' > "$NET_STATE/members"
printf 'haven-proxy\nhaven-status\n' > "$NET_STATE/running_names"
PATH="$NETBIN:$PATH" bash -c '
  ok() { :; }; warn() { :; }; log() { :; }; event() { :; }
  source "$1"; admin_network_reconcile "$2"; printf "%s\n" "${ADMIN_NETWORK_DETACHED[@]}" > "$NET_STATE/detached"' _ "$ADMIN_LIB" "$OVERLAY"
if [[ "$(sort "$NET_STATE/detached")" == "$(printf 'haven-admin\nhaven-proxy\nhaven-status\n' | sort)" ]]; then
  ok "(l) reconcile records the names of the containers it detached"
else bad "(l) detached names: $(cat "$NET_STATE/detached")"; fi
# compose up recreated the network and only the changed services; proxy and
# status kept running but are no longer attached. Haven-admin was started by up.
: > "$NET_STATE/members"; echo haven-admin >> "$NET_STATE/running_names"
printf 'haven-admin 172.28.250.3/28\n' > "$NET_STATE/members"; : > "$NET_STATE/net"
: > "$NET_STATE/events"; verify_run haven-proxy haven-admin haven-status; rc=$?
if (( rc == 0 )) && grep -qx 'haven-proxy 172.28.250.2' "$NET_STATE/connected" \
   && grep -qx 'haven-status 172.28.250.4' "$NET_STATE/connected" && ! grep -q haven-admin "$NET_STATE/connected" \
   && grep -qx admin_network_reattach "$NET_STATE/events"; then
  ok "(l) after a recreate, running proxy (.2) and status (.4) are reattached at their pinned addresses"
else bad "(l) reattach after recreate rc=$rc connected: $(cat "$NET_STATE/connected" 2>&1)"; fi

net_case allgood "$PINNED" false aaa111
printf 'haven-proxy 172.28.250.2/28\nhaven-admin 172.28.250.3/28\nhaven-status 172.28.250.4/28\n' > "$NET_STATE/members"
printf 'haven-proxy\nhaven-admin\nhaven-status\n' > "$NET_STATE/running_names"
verify_run; rc=$?
if (( rc == 0 )) && ! grep -qE '^network (connect|disconnect|rm)' "$NET_STATE/calls"; then ok "(l) post-up check with everything correct does nothing"
else bad "(l) post-up check no-op rc=$rc calls: $(cat "$NET_STATE/calls")"; fi

net_case missing "$PINNED" false aaa111
printf 'haven-admin 172.28.250.3/28\nhaven-status 172.28.250.4/28\n' > "$NET_STATE/members"
printf 'haven-proxy\nhaven-admin\nhaven-status\n' > "$NET_STATE/running_names"
verify_run; rc=$?
if (( rc == 0 )) && [[ "$(cat "$NET_STATE/connected")" == "haven-proxy 172.28.250.2" ]]; then ok "(l) post-up check reattaches a missing running member once"
else bad "(l) missing member rc=$rc"; fi

touch "$NET_STATE/connect_fails"; printf 'haven-admin 172.28.250.3/28\n' > "$NET_STATE/members"
verify_run; rc=$?
if (( rc != 0 )); then ok "(l) post-up check fails the deploy when reattach fails"
else bad "(l) failed reattach returned 0"; fi

net_case stopped "$PINNED" false aaa111
printf 'haven-admin 172.28.250.3/28\n' > "$NET_STATE/members"; : > "$NET_STATE/running_names"
verify_run; rc=$?
if (( rc == 0 )) && ! grep -q '^network connect' "$NET_STATE/calls"; then ok "(l) a member that is not running is left alone"
else bad "(l) stopped member rc=$rc"; fi
# shellcheck disable=SC2016  # the patterns are literal text to find in install.sh
if grep -qE 'admin_network_verify "\$APP_DIR' "$REPO/install.sh" \
   && awk '/"\$\{COMPOSE\[@\]\}" up "\$\{UP_ARGS/{u=NR} /admin_network_verify "\$APP_DIR/{v=NR} END{exit !(u && v && u<v)}' "$REPO/install.sh"; then
  ok "(l) install.sh runs the post-up check after compose up and dies on failure"
else bad "(l) install.sh lacks the post-up check"; fi

# ---------------------------------------------------------------------------
echo
echo "== (m) the owner-set mapped-ID offset file is validated and rendered (#544) =="
UB_FILE="$WORK/userns-base"
export HAVEN_USERNS_BASE_FILE="$UB_FILE"
# Each row: label|content|mode|how. A fresh deploy with a console identity per row.
for row in 'absent||-|absent' 'zero|0\n|644|ok' 'valid|165536\n|644|ok' 'valid, no newline|165536|600|ok' \
  'junk|junk\n|644|bad' 'below range|65535\n|644|bad' 'above range|4294901760\n|644|bad' \
  'two lines|165536\n0\n|644|bad' 'empty||644|bad' 'leading zero|01\n|644|bad' 'leading space| 165536\n|644|bad' \
  'group-writable|165536\n|664|bad' 'world-writable|165536\n|646|bad' \
  'symlink|165536\n|644|link' 'not root-owned|165536\n|644|owner' 'directory||755|dir'; do
  IFS='|' read -r label content mode how <<< "$row"
  rm -rf "$UB_FILE"; reset_admin; reset_nss; rm -f "$ADMIN_ENV"; : > "$WORK/m.log"; rc=0
  case "$how" in
    absent) ;;
    link) printf '%b' "$content" > "$WORK/ub-target"; chmod 644 "$WORK/ub-target"; ln -s "$WORK/ub-target" "$UB_FILE" ;;
    dir) mkdir "$UB_FILE" ;;
    *) printf '%b' "$content" > "$UB_FILE"; chmod "$mode" "$UB_FILE" ;;
  esac
  if [[ "$how" == owner ]]; then STAT_FAKE_UID=1000 run_install "$WORK/m.log" --no-start || rc=$?
  else run_install "$WORK/m.log" --no-start || rc=$?; fi
  ids="HAVEN_ADMIN_UID=$(stack_get HAVEN_ADMIN_UID)"$'\n'"HAVEN_ADMIN_GID=$(stack_get HAVEN_ADMIN_GID)"
  env_now="$(grep -v '^#' "$ADMIN_ENV" 2>/dev/null)"
  case "$how" in
    absent) check "(m) $label: exits 0, agent env as before" "0 $ids" "$rc $env_now" ;;
    ok) want="$ids"; [[ "$content" == 0* ]] || want="$ids"$'\n'"HAVEN_USERNS_BASE=165536"
        check "(m) $label: exits 0, offset rendered only when set" "0 $want" "$rc $env_now"
        check "(m) $label: agent env stays 0600" "600" "$(stat -c '%a' "$ADMIN_ENV" 2>/dev/null)" ;;
    *) check "(m) $label: the deploy fails" "1" "$rc"
       if [[ -e "$ADMIN_ENV" ]] || grep -q "restart $AGENT_UNIT" "$SYSTEMCTL_ARGV"; then bad "(m) $label: the run still changed the agent"
       else ok "(m) $label: nothing was rendered or restarted"; fi
       if grep -q 'mapped-ID offset file' "$WORK/m.log"; then ok "(m) $label: the message names the file"
       else bad "(m) $label: no clear message"; fi ;;
  esac
  rm -rf "$UB_FILE"
done
# A re-deploy keeps the value byte-identical; removing the file drops it.
reset_admin; reset_nss; printf '165536\n' > "$UB_FILE"; chmod 644 "$UB_FILE"; rm -f "$ADMIN_ENV"
: > "$WORK/m.log"; run_install "$WORK/m.log" --no-start; cp "$ADMIN_ENV" "$WORK/m-first"
: > "$WORK/m2.log"; rc=0; run_install "$WORK/m2.log" --no-start || rc=$?
check "(m) re-deploy exits 0" "0" "$rc"
check "(m) the socket directory has the mapped console GID" "1" "$(grep -cxF -- "-d -o root -g $(( $(stack_get HAVEN_ADMIN_GID) + 165536 )) -m 0750 $AGENT_DIR" "$INSTALL_ARGV")"
if cmp -s "$WORK/m-first" "$ADMIN_ENV"; then ok "(m) a re-deploy keeps the value, byte-identical"; else bad "(m) the re-deploy changed the agent env"; fi
rm -f "$UB_FILE"; : > "$WORK/m3.log"; run_install "$WORK/m3.log" --no-start
check "(m) removing the file returns the socket directory to the plain GID" "1" "$(grep -cxF -- "-d -o root -g $(stack_get HAVEN_ADMIN_GID) -m 0750 $AGENT_DIR" "$INSTALL_ARGV")"
check "(m) removing the file drops the offset on the next deploy" "0" "$(grep -c USERNS "$ADMIN_ENV")"
# No console identity: the offset alone still reaches the agent.
printf '165536\n' > "$UB_FILE"; chmod 644 "$UB_FILE"; reset_admin; reset_nss "" "haven-admin:x:995:"; rm -f "$ADMIN_ENV"
: > "$WORK/m4.log"; run_install "$WORK/m4.log" --no-start
check "(m) valid file without an identity: the agent env holds only the offset" "HAVEN_USERNS_BASE=165536" "$(grep -v '^#' "$ADMIN_ENV" 2>/dev/null)"
rm -f "$UB_FILE"; unset HAVEN_USERNS_BASE_FILE

# ---------------------------------------------------------------------------
echo
printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
(( FAIL == 0 ))
