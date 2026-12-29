#!/usr/bin/env bash
# Offline fixture for persona-archive.sh (#402). Run as root in a disposable
# environment. Accounts, Docker, Caddy and the persona firewall are stubs; the
# real archive, provisioning, route and key scripts run on a scratch tree.
# A private mount namespace gives the scripts their own /run lock directory.
set -euo pipefail
umask 077
scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
(( EUID == 0 )) || { echo 'This fixture needs root for directory ownership.' >&2; exit 1; }
if [[ "${HAVEN_ARCHIVE_TEST_NS:-}" != 1 ]]; then
  # shellcheck disable=SC2016 # Expanded by the child shell.
  exec unshare --mount env HAVEN_ARCHIVE_TEST_NS=1 bash -c \
    'mount --make-rprivate / && mount -t tmpfs tmpfs /run && exec bash "$0"' "${BASH_SOURCE[0]}"
fi

scratch="$(mktemp -d /tmp/haven-archive-test.XXXXXXXX)"
data="$scratch/data"
finish() {
  if mountpoint -q -- "$data/gamma_data"; then umount -- "$data/gamma_data"; fi
  rm -rf -- "$scratch"
}
trap finish EXIT
tree="$scratch/tree"
mkdir -p "$tree/scripts" "$scratch/bin" "$scratch/nss" "$data/caddy/persona-files" "$scratch/personas"
chmod 0755 "$data" "$data/caddy" "$data/caddy/persona-files" "$scratch/personas"
cp -R "$scripts/lib" "$tree/scripts/lib"
cp "$scripts/"{persona-archive.sh,provision-persona.sh,persona-routes.sh,persona-keys.py,persona-app-check.py} \
  "$tree/scripts/"
cp -R "$scripts/../persona-apps" "$tree/persona-apps"
log="$scratch/calls.log"
: > "$log"

# Matrix accounts (#631): the real tool; the server is Matrix off, so nothing is reached.
cp "$scripts/"{matrix-admin.py,haven-secrets.py} "$tree/scripts/"
cp "$scripts/matrix-cleanup.py" "$tree/scripts/matrix-cleanup-real.py"
# $CONTROL/stop-VERB stops the persona script once, at that Matrix step.
cat > "$tree/scripts/matrix-cleanup.py" <<'EOF_MATRIX'
import os, runpy, sys
here = os.path.dirname(os.path.abspath(__file__))
stop = os.path.join(os.path.dirname(os.path.dirname(here)), "stop-" + sys.argv[1])
if os.path.exists(stop):
    os.remove(stop)
    sys.exit(1)
runpy.run_path(os.path.join(here, "matrix-cleanup-real.py"), run_name="__main__")
EOF_MATRIX
export HAVEN_MATRIX_TEST=1 HAVEN_MATRIX_STATE="$scratch/matrix"
mkdir -m 0700 "$HAVEN_MATRIX_STATE"
cat > "$tree/scripts/matrix-server.sh" <<'EOF_MATRIX'
printf 'matrix %s\n' "$1" >> "$CONTROL/calls.log"
printf 'enabled=no\nname=example.test\n'
EOF_MATRIX
accounts() { # NAME=PERSONA...: the account record
  local pair rows=''
  for pair in "$@"; do rows+="${rows:+,}\"${pair%%=*}\":{\"persona\":\"${pair#*=}\",\"profile\":\"default\"}"; done
  printf '{"version":1,"accounts":{%s}}\n' "$rows" > "$HAVEN_MATRIX_STATE/profiles.json"
}

export FIXTURE="$scratch/nss" CONTROL="$scratch" HAVEN_ENV_FILE="$scratch/layout.env"
export HAVEN_PERSONA_DECLARATIONS="$scratch/personas"
export HAVEN_PERSONA_ENCRYPTION_TEST=1
export HAVEN_PERSONA_KEYS="$scratch/etc/persona-keys" HAVEN_PERSONA_ENCRYPTION="$scratch/no-marker"
mkdir -m 0755 "$scratch/etc"
printf 'HAVEN_DATA_DIR=%s\n' "$data" > "$HAVEN_ENV_FILE"
printf 'occupied:x:999:998::/nonexistent:/usr/sbin/nologin\n' > "$FIXTURE/passwd"
printf 'occupied:x:998:\n' > "$FIXTURE/group"
: > "$FIXTURE/shadow"

cat > "$tree/scripts/persona-firewall.py" <<'EOF'
import pathlib, sys
# The archive runs this with a cleared environment; the scratch root is two up.
control = pathlib.Path(__file__).resolve().parents[2]
with open(control / "calls.log", "a") as log:
    log.write("firewall " + " ".join(sys.argv[1:]) + "\n")
if (control / "firewall-fail-once").exists():
    (control / "firewall-fail-once").unlink()
    sys.exit("Persona firewall: removal failed (stub)")
print("removed: network, firewall rules")
EOF
cat > "$scratch/bin/docker" <<'EOF'
#!/usr/bin/env bash
if [[ " $* " == *" ps "* ]]; then cat -- "$CONTROL/containers" 2>/dev/null; exit 0; fi
printf 'docker %s\n' "$*" >> "$CONTROL/calls.log"
EOF
cat > "$scratch/bin/date" <<'EOF'
#!/usr/bin/env bash
cat -- "$CONTROL/now"
EOF
cat > "$scratch/bin/getent" <<'EOF'
#!/usr/bin/env bash
set -eu
db="$1"
if (( $# == 1 )); then cat "$FIXTURE/$db"; exit; fi
awk -F: -v key="$2" -v db="$db" '
  $1 == key || (db != "shadow" && $3 == key) {print; found=1}
  END {if (!found) exit 2}
' "$FIXTURE/$db"
EOF
cat > "$scratch/bin/groupadd" <<'EOF'
#!/usr/bin/env bash
printf '%s:x:%s:\n' "$5" "$3" >> "$FIXTURE/group"
EOF
cat > "$scratch/bin/useradd" <<'EOF'
#!/usr/bin/env bash
printf '%s:x:%s:%s::%s:%s\n' "${13}" "$3" "$5" "$9" "${11}" >> "$FIXTURE/passwd"
printf '%s:!:::::::\n' "${13}" >> "$FIXTURE/shadow"
EOF
# Removal stubs accept only the exact argument vector the script must use.
for db in passwd group; do
  tool=userdel; [[ "$db" == group ]] && tool=groupdel
  cat > "$scratch/bin/$tool" <<EOF
#!/usr/bin/env bash
set -eu
[[ \$# == 2 && "\$1" == -- ]]
printf '$tool %s\n' "\$2" >> "\$CONTROL/calls.log"
for file in $db \$([[ $db == passwd ]] && echo shadow); do
  awk -F: -v name="\$2" '\$1 != name' "\$FIXTURE/\$file" > "\$FIXTURE/\$file.new"
  mv -- "\$FIXTURE/\$file.new" "\$FIXTURE/\$file"
done
EOF
done
cat > "$scratch/bin/pgrep" <<'EOF'
#!/usr/bin/env bash
[[ "$1" == --uid && -e "$CONTROL/busy-$2" ]]
EOF
cat > "$scratch/bin/id" <<'EOF'
#!/usr/bin/env bash
getent passwd "$2" | cut -d: -f4
EOF
chmod +x "$scratch/bin/"*
export PATH="$scratch/bin:$PATH"
printf '20261219T120000Z\n' > "$scratch/now"

archive() { "$tree/scripts/persona-archive.sh" "$@"; }
provision() { "$tree/scripts/provision-persona.sh" "$@"; }
reject() {
  local expected="$1"
  shift
  if archive "$@" > "$scratch/error" 2>&1; then
    printf 'Unexpected success for %s\n' "$*" >&2
    exit 1
  fi
  grep -qF -- "$expected" "$scratch/error" || { cat "$scratch/error" >&2; exit 1; }
}
declare_persona() {
  printf 'PERSONA_ID=%s\nPERSONA_APPS=%s\n' "$1" "$2" > "$scratch/personas/$1.env"
}
listing() { (cd -- "$1" && find . -printf '%P %i %u %g %m %s\n' | sort); }

# alpha: provisioned with two apps, files kept, then disabled.
declare_persona alpha hermes,files
provision --declaration < "$scratch/personas/alpha.env" >/dev/null
printf 'keep this\n' > "$data/alpha_data/projects/notes.md"
printf 'state\n' > "$data/alpha_data/persona/state"
chown -R --reference="$data/alpha_data/projects" "$data/alpha_data/projects/notes.md" "$data/alpha_data/persona/state"
IFS=: read -r _ alpha_uid alpha_gid < <(grep '^alpha:' "$data/.persona-identities")
printf 'import persona_app alpha files 192.0.2.2 8080\n' > "$data/caddy/persona-files/alpha.caddy"
chmod 0644 "$data/caddy/persona-files/alpha.caddy"

# Refusals, each before any change.
reject 'Persona alpha is enabled' alpha
declare_persona alpha ''
# A key record in the store format. Encryption is off in this fixture, so it
# is placed once the persona is disabled; only its move is checked here.
mkdir -m 0700 "$HAVEN_PERSONA_KEYS"
printf 'haven-persona-key v1 %s %s %s\n' "$(printf '%032x' 1)" "$(printf '%024x' 2)" "$(printf '%0160x' 3)" \
  > "$HAVEN_PERSONA_KEYS/alpha.key"
chmod 0600 "$HAVEN_PERSONA_KEYS/alpha.key"
cp -- "$HAVEN_PERSONA_KEYS/alpha.key" "$scratch/alpha.key.expected"
printf '0123456789ab running\n' > "$scratch/containers"
reject 'has a running container' alpha
printf '0123456789ab paused\n' > "$scratch/containers"
reject 'has a running container' alpha
: > "$scratch/containers"
for name in ../alpha alpha/x Alpha 'alpha beta' '' -alpha hermes webui backup canvas; do
  reject 'non-reserved lowercase persona name' "$name"
done
reject 'Usage' alpha extra
reject 'No declaration' nobody
mkdir -m 0700 "$data/persona-archive"
mkdir -m 0700 "$data/persona-archive/alpha-20261219T120000Z"
reject 'already exists' alpha
rmdir "$data/persona-archive/alpha-20261219T120000Z"
# A declaration that is a symlink, or writable by others, is refused.
mv "$scratch/personas/alpha.env" "$scratch/alpha.env"
ln -s "$scratch/alpha.env" "$scratch/personas/alpha.env"
reject 'root-controlled regular file' alpha
rm "$scratch/personas/alpha.env"
mv "$scratch/alpha.env" "$scratch/personas/alpha.env"
# beta: a symlink in place of its data directory.
declare_persona beta ''
ln -s "$data/alpha_data" "$data/beta_data"
reject 'Unsafe persona data directory' beta
rm "$data/beta_data"
# gamma: a mount point in place of its data directory.
declare_persona gamma ''
mkdir -m 0700 "$data/gamma_data"
mount -t tmpfs -o mode=0700 tmpfs "$data/gamma_data"
reject 'is a mount point' gamma
umount "$data/gamma_data"
rmdir "$data/gamma_data"
[[ ! -s "$log" && -e "$data/caddy/persona-files/alpha.caddy" && -d "$data/alpha_data" ]] ||
  { echo 'A refusal changed state.' >&2; cat "$log" >&2; exit 1; }
printf 'Archive refusals passed.\n'

# A failure before the moves changes no data; the rerun completes.
before="$(listing "$data/alpha_data")"
declaration_before="$(cat "$scratch/personas/alpha.env")"
touch "$scratch/firewall-fail-once"
reject 'network and firewall rules' alpha
[[ ! -e "$data/caddy/persona-files/alpha.caddy" && "$(listing "$data/alpha_data")" == "$before" ]]
# A failure after the data move leaves a resumable archive.
chmod 0644 "$HAVEN_PERSONA_KEYS/alpha.key"
reject 'encryption key file' alpha
target="$data/persona-archive/alpha-20261219T120000Z"
[[ -e "$target/.archiving" && -d "$target/alpha_data" && ! -e "$data/alpha_data" ]]
chmod 0600 "$HAVEN_PERSONA_KEYS/alpha.key"
printf '20261219T130000Z\n' > "$scratch/now"
archive alpha > "$scratch/output"
grep -qF 'resuming the archive' "$scratch/output"
grep -qF "identity haven-alpha removed" "$scratch/output"

# Same inodes, contents and owners under the archive; nothing at the old paths.
[[ "$(listing "$target/alpha_data")" == "$before" ]]
[[ "$(cat "$target/alpha_data/projects/notes.md")" == 'keep this' ]]
[[ "$(cat "$target/alpha.env")" == "$declaration_before" && ! -e "$scratch/personas/alpha.env" ]]
[[ "$(stat -c '%u:%g:%a' "$data/persona-archive" "$target" "$target/alpha.env")" == $'0:0:700\n0:0:700\n0:0:600' ]]
[[ ! -e "$target/.archiving" && ! -e "$data/alpha_data" ]]
[[ ! -e "$data/caddy/persona-files/alpha.caddy" ]]
[[ ! -e "$HAVEN_PERSONA_KEYS/alpha.key" ]]
cmp -- "$scratch/alpha.key.expected" "$HAVEN_PERSONA_KEYS/archived/alpha-20261219T120000Z.key"
grep -qx 'firewall --remove haven-persona-alpha' "$log"
grep -q '^docker .* exec haven-proxy caddy reload ' "$log"
grep -qx 'userdel haven-alpha' "$log"
if grep -q '^haven-alpha:' "$FIXTURE/passwd" "$FIXTURE/group" "$FIXTURE/shadow"; then
  echo 'The archived identity is still present.' >&2; exit 1
fi
grep -qx "alpha:$alpha_uid:$alpha_gid" "$data/.persona-identities"
grep -qx 'identity=removed' "$target/ARCHIVE"
grep -qx 'key=archived' "$target/ARCHIVE"
[[ "$(archive alpha)" == "persona alpha: already archived in $target" ]]
printf 'Archive and resume passed.\n'

# delta: an identity in use is left in place, and the archive still completes.
declare_persona delta files
provision --declaration < "$scratch/personas/delta.env" >/dev/null
declare_persona delta ''
IFS=: read -r _ delta_uid _ < <(grep '^delta:' "$data/.persona-identities")
touch "$scratch/busy-$delta_uid"
archive delta > "$scratch/output"
grep -qF 'identity haven-delta left in place: processes run as UID' "$scratch/output"
grep -q '^haven-delta:' "$FIXTURE/passwd"
grep -q '^identity=left in place' "$data/persona-archive/delta-20261219T130000Z/ARCHIVE"
grep -qx 'key=none' "$data/persona-archive/delta-20261219T130000Z/ARCHIVE"
# A disabled persona that never had storage is archived too.
declare_persona epsilon ''
archive epsilon > "$scratch/output"
grep -qF 'has no data directory' "$scratch/output"
grep -qF 'no verified provisioning reservation' "$scratch/output"
printf 'Identity handling passed.\n'

# The documented restore steps (persona-apps/GUIDE.md) bring alpha back with
# its files and its reserved owner.
ARCHIVE="$target" PERSONA=alpha
DATA_DIR=${ARCHIVE%/persona-archive/*}
KEYS="$HAVEN_PERSONA_KEYS" DECLARATIONS="$scratch/personas"
[[ "$DATA_DIR" == "$data" ]]
[[ ! -e "$DATA_DIR/${PERSONA}_data" && ! -e "$DECLARATIONS/$PERSONA.env" ]]
mv -T -- "$ARCHIVE/${PERSONA}_data" "$DATA_DIR/${PERSONA}_data"
mv -T -- "$ARCHIVE/$PERSONA.env" "$DECLARATIONS/$PERSONA.env"
if [[ -e "$KEYS/archived/${ARCHIVE##*/}.key" ]]; then
  mv -T -- "$KEYS/archived/${ARCHIVE##*/}.key" "$KEYS/$PERSONA.key"
fi
rm -- "$ARCHIVE/ARCHIVE" && rmdir -- "$ARCHIVE"
# Encryption is off in this fixture, so the restored key file is set aside
# again; test-persona-encryption.sh covers the unlock step on real fscrypt.
mv -- "$KEYS/alpha.key" "$scratch/restored.key"
provision "$PERSONA" > /dev/null
provision "$PERSONA" --check > /dev/null
declare_persona alpha hermes,files
[[ "$(provision --declaration --check < "$scratch/personas/alpha.env")" == \
   "persona=alpha uid=$alpha_uid gid=$alpha_gid apps=hermes,files data_dir=$data" ]]
[[ "$(cat "$data/alpha_data/projects/notes.md")" == 'keep this' ]]
[[ "$(stat -c '%u:%g' "$data/alpha_data/projects/notes.md")" == "$alpha_uid:$alpha_gid" ]]
grep -q "^haven-alpha:x:$alpha_uid:$alpha_gid:" "$FIXTURE/passwd"
printf 'Restore passed.\n'

# --- Matrix accounts (#631) --------------------------------------------------
! grep -q '^matrix ' "$log" || { echo 'A persona without an account ran a Matrix command.' >&2; exit 1; }
declare_persona kappa hermes
provision --declaration < "$scratch/personas/kappa.env" >/dev/null
declare_persona kappa ''
list="$data/kappa_data/persona/platforms/matrix/haven"
mkdir -p "$list"
printf 'mxc://example.test/kept1\n' > "$list/files.txt"
printf '20261219T150000Z\n' > "$scratch/now"
accounts helper=kappa writer=other
cp -- "$HAVEN_MATRIX_STATE/profiles.json" "$scratch/record.good"
# An unreadable record: nothing is changed.
printf '{' > "$HAVEN_MATRIX_STATE/profiles.json"
reject 'cannot be read safely. Nothing was changed.' kappa
[[ -d "$data/kappa_data" && -f "$scratch/personas/kappa.env" ]]
cp -- "$scratch/record.good" "$HAVEN_MATRIX_STATE/profiles.json"
# Stopped at the Matrix step: a rerun resumes, and keeps the file list.
: > "$scratch/stop-archive"
reject "Could not record the persona's Matrix accounts" kappa
target="$data/persona-archive/kappa-20261219T150000Z"
[[ -e "$target/.archiving" && -d "$target/kappa_data" ]]
archive kappa > "$scratch/output"
grep -qx 'matrix accounts: lock pending, retried while Matrix is on (accounts=1 unread=0)' "$scratch/output"
[[ ! -e "$target/.archiving" ]]
grep -q '"helper": {"persona": "kappa", "profile": "default", "archive": "kappa-20261219T150000Z"}' \
  "$HAVEN_MATRIX_STATE/profiles.json"
grep -q '"writer": {"persona": "other", "profile": "default"}' "$HAVEN_MATRIX_STATE/profiles.json"
grep -q '"listed": \["kept1"\]' "$HAVEN_MATRIX_STATE/held/helper.json"
[[ "$(stat -c '%u:%a' "$HAVEN_MATRIX_STATE/held" "$HAVEN_MATRIX_STATE/held/helper.json")" == $'0:700\n0:600' ]]
! grep -qE 'kept1|mxc:' "$scratch/output" || { echo 'The archive output names a file.' >&2; exit 1; }
printf 'Matrix accounts at archive passed.\n'

# No code path deletes persona data: the only removals are stopped containers,
# the original declaration after a verified copy and the script's own marker.
mapfile -t removals < <(grep -nE '(^|[^a-z_-])(rm|rmdir|shred|unlink|userdel -r|find .*-delete)( |$)' \
  "$scripts/persona-archive.sh" | grep -v '^[0-9]*: *#')
# shellcheck disable=SC2016 # The patterns are literal source text.
[[ ${#removals[@]} == 3 && "${removals[0]}" == *'"${docker_cli[@]}" rm -- "${stale[@]}"'* &&
   "${removals[1]}" == *'rm -- "$declaration"' && "${removals[2]}" == *'rm -- "$target/.archiving"' ]] ||
  { printf 'Unexpected removals in persona-archive.sh:\n'; printf '%s\n' "${removals[@]}"; exit 1; } >&2
printf 'Persona archive fixtures passed.\n'
