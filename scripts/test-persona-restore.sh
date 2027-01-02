#!/usr/bin/env bash
# Offline fixture for persona-restore.sh (#444). Run as root in a disposable
# environment. Accounts, Docker, Caddy, the persona firewall and fscrypt unlock
# are stubs; the real archive, restore, provisioning and key-file scripts run
# on a scratch tree, so every restore reverses a real persona-archive.sh run.
# test-persona-encryption.sh covers the real fscrypt unlock.
# A private mount namespace gives the scripts their own /run lock directory.
# A private mount namespace gives the scripts their own /run lock directory.
set -euo pipefail
umask 077
scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
(( EUID == 0 )) || { echo 'This fixture needs root for directory ownership.' >&2; exit 1; }
if [[ "${HAVEN_RESTORE_TEST_NS:-}" != 1 ]]; then
  # Expanded by the child shell.
  exec unshare --mount env HAVEN_RESTORE_TEST_NS=1 bash -c \
    'mount --make-rprivate / && mount -t tmpfs tmpfs /run && exec bash "$0"' "${BASH_SOURCE[0]}"
fi

scratch="$(mktemp -d /tmp/haven-restore-test.XXXXXXXX)"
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
cp "$scripts/"{persona-archive.sh,persona-restore.sh,provision-persona.sh,persona-routes.sh,persona-app-check.py,persona-files-account.py} \
  "$tree/scripts/"
cp "$scripts/persona-keys.py" "$tree/scripts/persona-keys.py"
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

restore() { "$tree/scripts/persona-restore.sh" "$@"; }
refuse() {
  local expected="$1"
  shift
  if restore "$@" > "$scratch/error" 2>&1; then
    printf 'Unexpected success for %s\n' "$*" >&2
    exit 1
  fi
  grep -qF -- "$expected" "$scratch/error" || { cat "$scratch/error" >&2; exit 1; }
}
# Everything a restore could touch, with inodes, owners and modes (no contents).
snapshot() {
  find "$data" "$scratch/personas" "$HAVEN_PERSONA_KEYS" -printf '%p %i %u %g %m %s\n' 2>/dev/null | sort
}
now() { printf '%s\n' "$1" > "$scratch/now"; }
gone() { [[ ! -e "$1" && ! -L "$1" ]]; }
mkdir -m 0700 "$HAVEN_PERSONA_KEYS"
keys="$HAVEN_PERSONA_KEYS"
put_key() {
  printf 'haven-persona-key v1 %s %s %s\n' "$(printf '%032x' 1)" "$(printf '%024x' 2)" "$(printf '%0160x' 3)" \
    > "$keys/$1.key"
  chmod 0600 "$keys/$1.key"
}

# The password copies an earlier release left (#695): provisioning makes none now.
old_copies() {  # NAME
  local state="$data/$1_data" uid gid
  IFS=: read -r _ uid gid < <(awk -F: -v n="$1" '$1 == n' "$data/.persona-identities")
  mkdir -m 0700 "$state/.secrets"
  printf 'synthetic-old-password-of-%s\n' "$1" > "$state/.secrets/files-admin-password"
  printf 'synthetic: config\n' > "$state/.secrets/files-config.yaml"
  chmod 600 "$state/.secrets/files-admin-password"
  chmod 400 "$state/.secrets/files-config.yaml"
  chown "$uid:$gid" "$state/.secrets/files-config.yaml"
}
# alpha: two apps, old FileBrowser copies, an encrypted-persona key file.
declare_persona alpha hermes,files
# #684: the owner stays with the persona through archive and restore.
echo 'PERSONA_OWNER=11111111-0000-4000-8000-000000000000' >> "$scratch/personas/alpha.env"
provision --declaration < "$scratch/personas/alpha.env" >/dev/null
old_copies alpha
printf 'keep this\n' > "$data/alpha_data/projects/notes.md"
chown -R --reference="$data/alpha_data/projects" "$data/alpha_data/projects/notes.md"
IFS=: read -r _ alpha_uid alpha_gid < <(grep '^alpha:' "$data/.persona-identities")
[[ "$(stat -c '%u:%g:%a' "$data/alpha_data/.secrets" "$data/alpha_data/.secrets/files-admin-password")" == $'0:0:700\n0:0:600' ]]
secret_text="$(cat "$data/alpha_data/.secrets/files-admin-password")"
declaration_alpha="$(cat "$scratch/personas/alpha.env")"
declare_persona alpha ''
echo 'PERSONA_OWNER=11111111-0000-4000-8000-000000000000' >> "$scratch/personas/alpha.env"
put_key alpha
cp -- "$keys/alpha.key" "$scratch/alpha.key.expected"
alpha_before="$(listing "$data/alpha_data")"
now 20261219T120000Z
archive alpha > /dev/null
# beta: plain persona, files data. gamma: declared, never had storage.
declare_persona beta files
provision --declaration < "$scratch/personas/beta.env" >/dev/null
printf 'beta data\n' > "$data/beta_data/files/b.txt"
declare_persona beta ''
beta_before="$(listing "$data/beta_data")"
now 20261219T130000Z
archive beta > /dev/null
declare_persona gamma ''
now 20261219T140000Z
archive gamma > /dev/null
a="alpha-20261219T120000Z" b="beta-20261219T130000Z" g="gamma-20261219T140000Z"
archives="$data/persona-archive"
[[ -d "$archives/$a/alpha_data" && ! -e "$data/alpha_data" && -e "$keys/archived/$a.key" ]]
# From here the fscrypt unlock is a stub that needs the data directory and the
# key file in place; restore delegates to the real script, status is stubbed.
mv "$tree/scripts/persona-keys.py" "$tree/scripts/persona-keys-real.py"
cat > "$tree/scripts/persona-keys.py" <<'PY'
import os, sys
here = os.path.dirname(os.path.abspath(__file__))
control = os.path.dirname(os.path.dirname(here))
command = sys.argv[1]
with open(os.path.join(control, "calls.log"), "a") as log:
    log.write("keys " + command + "\n")
if command == "restore":
    os.execv(sys.executable, [sys.executable, "-IB", os.path.join(here, "persona-keys-real.py")] + sys.argv[1:])
if command == "status":
    print("unencrypted")
    sys.exit(0)
assert command == "unlock"
flag = os.path.join(control, "unlock-fail-once")
if os.path.exists(flag):
    os.unlink(flag)
    print("persona alpha: stays locked: stub", file=sys.stderr)
    sys.exit(1)
store, data = os.environ["HAVEN_PERSONA_KEYS"], sys.argv[2]
for entry in sorted(os.listdir(store)):
    if entry.endswith(".key") and os.path.isdir(os.path.join(data, entry[:-4] + "_data")):
        print(f"persona {entry[:-4]}: unlocked")
PY
: > "$log"

# --list: one stable tab-separated line per finished archive, nothing changed.
mkdir -m 0700 "$archives/delta-20261219T150000Z"                      # no ARCHIVE
mkdir -m 0700 "$archives/epsilon-20261219T150000Z"                    # unfinished
printf 'persona=epsilon\narchive=epsilon-20261219T150000Z\nidentity=removed\nkey=none\n' \
  > "$archives/epsilon-20261219T150000Z/ARCHIVE"
: > "$archives/epsilon-20261219T150000Z/.archiving"
ln -s "$a" "$archives/zeta-20261219T150000Z"
mkdir -m 0700 "$archives/not-an-archive"
snapshot_before="$(snapshot)"
restore --list > "$scratch/list"
mapfile -t rows < "$scratch/list"
size() { du -sb -- "$archives/$1" | cut -f1; }
[[ "${#rows[@]}" == 3 ]]
[[ "${rows[0]}" == "$(printf '%s\talpha\t2026-12-19T12:00:00Z\t%s\tyes' "$a" "$(size "$a")")" ]]
[[ "${rows[1]}" == "$(printf '%s\tbeta\t2026-12-19T13:00:00Z\t%s\tno' "$b" "$(size "$b")")" ]]
[[ "${rows[2]}" == "$(printf '%s\tgamma\t2026-12-19T14:00:00Z\t%s\tno' "$g" "$(size "$g")")" ]]
awk -F'\t' 'NF != 5 || $4 !~ /^[0-9]+$/ || $5 !~ /^(yes|no)$/ {exit 1}' "$scratch/list"
[[ "$(restore --list)" == "$(cat "$scratch/list")" && "$(snapshot)" == "$snapshot_before" ]]
if grep -qF -- "$secret_text" "$scratch/list"; then echo 'The list shows a secret.' >&2; exit 1; fi
rmdir "$archives/delta-20261219T150000Z" "$archives/not-an-archive"
rm -- "$archives/zeta-20261219T150000Z" "$archives/epsilon-20261219T150000Z/.archiving" \
  "$archives/epsilon-20261219T150000Z/ARCHIVE"
rmdir "$archives/epsilon-20261219T150000Z"
snapshot_before="$(snapshot)"
printf 'List passed.\n'

# Refusals, each before any change.
refuse Usage
refuse Usage "$a" extra
refuse Usage --list "$a"
for name in alpha ../"$a" "$archives/$a" "$a/" "./$a" '' Alpha-20261219T120000Z hermes-20261219T120000Z \
  canvas-20261219T120000Z backup-20261219T120000Z alpha-2026 "alpha-20261219T120000Z " -- -alpha-20261219T120000Z; do
  if (( ${#name} == 0 )); then refuse 'archive name' ''; else refuse 'archive name' "$name"; fi
done
refuse 'No usable archive' nobody-20261219T120000Z
ln -s "$a" "$archives/zeta-20261219T150000Z"
refuse 'No usable archive' zeta-20261219T150000Z
rm -- "$archives/zeta-20261219T150000Z"
mkdir -m 0700 "$archives/delta-20261219T150000Z"
refuse 'no ARCHIVE summary' delta-20261219T150000Z
rmdir "$archives/delta-20261219T150000Z"
chmod 0770 "$archives/$b"
refuse 'No usable archive' "$b"
chmod 0700 "$archives/$b"
chown 1:1 "$archives/$b"
refuse 'No usable archive' "$b"
chown 0:0 "$archives/$b"
: > "$archives/$a/.archiving"
refuse 'is unfinished' "$a"
rm -- "$archives/$a/.archiving"
: > "$archives/$a/extra"
refuse 'Unexpected entry' "$a"
rm -- "$archives/$a/extra"
# A summary that does not match the archive name, and unsafe modes.
cp -- "$archives/$a/ARCHIVE" "$scratch/ARCHIVE.good"
sed 's/^persona=alpha/persona=beta/' "$scratch/ARCHIVE.good" > "$archives/$a/ARCHIVE"
refuse 'ARCHIVE summary' "$a"
cat -- "$scratch/ARCHIVE.good" > "$archives/$a/ARCHIVE"
chmod 0660 "$archives/$a/ARCHIVE"
refuse 'ARCHIVE summary' "$a"
chmod 0600 "$archives/$a/ARCHIVE"
# An enabled archived declaration is not restored (restore only returns disabled personas).
cp -- "$archives/$a/alpha.env" "$scratch/alpha.env.good"
printf 'PERSONA_ID=alpha\nPERSONA_APPS=files\n' > "$archives/$a/alpha.env"
refuse 'archived declaration is invalid' "$a"
cat -- "$scratch/alpha.env.good" > "$archives/$a/alpha.env"
# An encrypted archive whose key file is gone.
mv "$keys/archived/$a.key" "$scratch/key.aside"
refuse 'no archived key file' "$a"
mv "$scratch/key.aside" "$keys/archived/$a.key"
[[ "$(snapshot)" == "$snapshot_before" ]]
# A name already in use: declaration, data directory, key file.
declare_persona alpha ''
refuse 'already in use' "$a"
rm -- "$scratch/personas/alpha.env"
mkdir -m 0700 "$data/alpha_data"
refuse 'already in use' "$a"
rmdir "$data/alpha_data"
put_key alpha
refuse 'already in use' "$a"
rm -- "$keys/alpha.key"
# A reservation that is gone would hand the files to new IDs.
cp -- "$data/.persona-identities" "$scratch/identities.good"
grep -v '^alpha:' "$scratch/identities.good" > "$data/.persona-identities" || true
refuse 'UID/GID reservation' "$a"
cp -- "$scratch/identities.good" "$data/.persona-identities"
[[ "$(snapshot)" == "$snapshot_before" ]]
[[ ! -s "$log" ]] || { echo 'A refusal ran a command.' >&2; cat "$log" >&2; exit 1; }
printf 'Restore refusals passed.\n'

# alpha: a failure after the moves leaves the archive; the rerun resumes.
touch "$scratch/unlock-fail-once"
if restore "$a" > "$scratch/output" 2>&1; then echo 'The unlock failure was not reported.' >&2; exit 1; fi
grep -qF 'Could not unlock' "$scratch/output"
[[ -e "$archives/$a/ARCHIVE" && -e "$archives/$a/.restoring" && -d "$data/alpha_data" &&
   -f "$scratch/personas/alpha.env" && -f "$keys/alpha.key" && ! -e "$keys/archived/$a.key" ]]
[[ "$(restore --list)" == "$a	alpha	"* ]]
restore "$a" > "$scratch/output"
grep -qF 'resuming the restore' "$scratch/output"
grep -qF 'alpha_data is already back' "$scratch/output"
grep -qF 'persona alpha: restored.' "$scratch/output"
gone "$archives/$a"
# Everything but the removed copies is as it was: same inodes, owners and modes.
[[ "$(listing "$data/alpha_data" | grep -v secrets)" == "$(grep -v secrets <<< "$alpha_before")" ]]
# The same data directory, and the old file browser password replaced before its
# readable copies are removed (#695).
[[ "$(stat -c '%u:%g:%a' "$data/alpha_data" "$data/alpha_data/.secrets")" == $'0:0:700\n0:0:700' ]]
gone "$data/alpha_data/.secrets/files-admin-password"
gone "$data/alpha_data/.secrets/files-config.yaml"
grep -q -- ' run .*--network none .*user set admin --admin --password$' "$log"
[[ "$(cat "$data/alpha_data/projects/notes.md")" == 'keep this' ]]
[[ "$(stat -c '%u:%g' "$data/alpha_data/projects/notes.md")" == "$alpha_uid:$alpha_gid" ]]
# The secret is never printed or logged.
if grep -qF -- "$secret_text" "$scratch/output" "$scratch/error" "$log"; then
  echo 'A secret was printed.' >&2; exit 1
fi
# The declaration and key file are back, the persona is disabled, owners are kept.
[[ "$(stat -c '%u:%g:%a' "$scratch/personas/alpha.env")" == 0:0:600 ]]
[[ "$(provision --declaration --check < "$scratch/personas/alpha.env")" == 'persona=alpha disabled' ]]
cmp -- "$scratch/alpha.key.expected" "$keys/alpha.key"
[[ "$(stat -c '%u:%g:%a' "$keys/alpha.key")" == 0:0:600 ]]
grep -qx 'keys unlock' "$log"
grep -q "^haven-alpha:x:$alpha_uid:$alpha_gid:" "$FIXTURE/passwd"
grep -qx "alpha:$alpha_uid:$alpha_gid" "$data/.persona-identities"
grep -qx 'PERSONA_OWNER=11111111-0000-4000-8000-000000000000' "$scratch/personas/alpha.env"
declare_persona alpha hermes,files
echo 'PERSONA_OWNER=11111111-0000-4000-8000-000000000000' >> "$scratch/personas/alpha.env"
[[ "$(provision --declaration --check < "$scratch/personas/alpha.env")" == \
   "persona=alpha uid=$alpha_uid gid=$alpha_gid apps=hermes,files data_dir=$data" ]]
[[ "$(cat "$scratch/personas/alpha.env")" == "$declaration_alpha" ]]
refuse 'No usable archive' "$a"
printf 'Encrypted restore and resume passed.\n'

# beta: a crash after the data move (marker written, data renamed back).
mv -T -- "$archives/$b/beta_data" "$data/beta_data"
: > "$archives/$b/.restoring"
restore "$b" > "$scratch/output"
grep -qF 'resuming the restore' "$scratch/output"
grep -qF 'moved the declaration back' "$scratch/output"
if grep -qF 'unlocked' "$scratch/output"; then echo 'A plain persona was unlocked.' >&2; exit 1; fi
[[ "$(listing "$data/beta_data")" == "$beta_before" && -f "$scratch/personas/beta.env" ]]
gone "$archives/$b"
[[ "$(cat "$data/beta_data/files/b.txt")" == 'beta data' ]]
# A name taken by a new persona is not merged: both places holding a piece is
# refused, and the archive stays.
printf 'PERSONA_ID=gamma\nPERSONA_APPS=\n' > "$scratch/personas/gamma.env"
: > "$archives/$g/.restoring"
refuse 'Both' "$g"
rm -- "$scratch/personas/gamma.env"
# gamma never had storage.
restore "$g" > "$scratch/output"
grep -qF 'has no data directory' "$scratch/output"
[[ -f "$scratch/personas/gamma.env" ]]
gone "$archives/$g"
# A restore that finished all but removing its marker is closed out.
mkdir -m 0700 "$archives/$g"
: > "$archives/$g/.restoring"
restore "$g" > "$scratch/output"
grep -qF 'already restored' "$scratch/output"
gone "$archives/$g"
# Data a provisioning check rejects keeps the archive for a rerun.
d="delta-20261219T150000Z"
mkdir -m 0700 "$archives/$d" "$archives/$d/delta_data"
printf 'PERSONA_ID=delta\nPERSONA_APPS=\n' > "$archives/$d/delta.env"
printf 'persona=delta\narchive=%s\nidentity=removed\nkey=none\n' "$d" > "$archives/$d/ARCHIVE"
chown 999:998 "$archives/$d/delta_data"
refuse 'Unsafe persona data directory' "$d"
[[ -d "$archives/$d/delta_data" && ! -e "$data/delta_data" && ! -e "$scratch/personas/delta.env" ]]
printf 'Restore resume and failure handling passed.\n'

# --- Matrix accounts (#631) --------------------------------------------------
! grep -q '^matrix ' "$log" || { echo 'A persona without an account ran a Matrix command.' >&2; exit 1; }
cp "$scripts/persona-keys.py" "$tree/scripts/persona-keys.py"      # the unlock stub above is done with
declare_persona kappa hermes
provision --declaration < "$scratch/personas/kappa.env" >/dev/null
declare_persona kappa ''
accounts helper=kappa writer=other
now 20261219T160000Z
archive kappa > /dev/null
k=kappa-20261219T160000Z
cp -- "$HAVEN_MATRIX_STATE/profiles.json" "$scratch/record.good"
printf '{' > "$HAVEN_MATRIX_STATE/profiles.json"
refuse 'cannot be read safely. Nothing was changed.' "$k"
[[ -d "$archives/$k/kappa_data" && ! -e "$data/kappa_data" ]]
cp -- "$scratch/record.good" "$HAVEN_MATRIX_STATE/profiles.json"
: > "$scratch/stop-restore"
refuse 'Could not give the persona its Matrix accounts back' "$k"
[[ -f "$archives/$k/ARCHIVE" ]]
grep -q '"archive": "kappa-20261219T160000Z"' "$HAVEN_MATRIX_STATE/profiles.json"
restore "$k" > "$scratch/output"
grep -qx 'matrix accounts: unlock pending, retried while Matrix is on (accounts=1)' "$scratch/output"
gone "$archives/$k"
if grep -q '"archive"' "$HAVEN_MATRIX_STATE/profiles.json"; then echo 'Still the archive account.' >&2; exit 1; fi
grep -q '"helper": {"persona": "kappa"' "$HAVEN_MATRIX_STATE/profiles.json"
[[ -f "$HAVEN_MATRIX_STATE/held/helper.json" && ! -e "$HAVEN_MATRIX_STATE/held/writer.json" ]]
printf 'Matrix accounts at restore passed.\n'

# Rename only: the script copies nothing but the declaration, and no code path
# removes persona data, key files or secrets.
# The patterns are literal source text.
mapfile -t copies < <(grep -nE '(^|[^a-z_-])(cp|mv|rsync|tar|dd|cat)( |$)' "$scripts/persona-restore.sh" | grep -v '^[0-9]*: *#')
[[ ${#copies[@]} == 1 && "${copies[0]}" == *"cp --preserve=mode,ownership,timestamps -T -- \"\$archived_declaration\""* ]] ||
  { printf 'Unexpected copies in persona-restore.sh:\n'; printf '%s\n' "${copies[@]}"; exit 1; } >&2
mapfile -t removals < <(grep -nE '(^|[^a-z_-])(rm|rmdir|shred|unlink|find .*-delete)( |$)' \
  "$scripts/persona-restore.sh" | grep -v '^[0-9]*: *#')
for line in "${removals[@]}"; do
  case "$line" in
    *"rm -- \"\$archive/.restoring\""*|*"rmdir -- \"\$archive\""*|*"rm -f -- \"\$declarations/.\$persona.env.new\""*|\
    *"rm -- \"\$archived_declaration\""*|*"rm -- \"\$archive/ARCHIVE\" \"\$archive/.restoring\""*) ;;
    *) printf 'Unexpected removal in persona-restore.sh: %s\n' "$line" >&2; exit 1 ;;
  esac
done
printf 'Persona restore fixtures passed.\n'
