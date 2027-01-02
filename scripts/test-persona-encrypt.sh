#!/usr/bin/env bash
# Real fscrypt fixture for persona-encrypt.sh (ADR-0011 migration, #417) on a
# scratch ext4 image. Run as root in a disposable environment with e2fsprogs
# and python3-cryptography. Accounts, Docker and the Pi OTP device key are
# fixtures; the real provisioning, key and migration scripts run. Nothing
# touches /etc.
# A private mount namespace gives the scripts their own /run lock directory.
set -euo pipefail
umask 077
# Say which line failed: an assertion that fails under set -e is otherwise silent.
trap 'printf "test-persona-encrypt.sh: line %s failed\n" "$LINENO" >&2' ERR

(( EUID == 0 )) || { echo 'This fixture needs root to mount a scratch filesystem.' >&2; exit 1; }
for tool in mkfs.ext4 mount lsattr; do
  command -v "$tool" >/dev/null || { echo "Missing $tool." >&2; exit 1; }
done
scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
if [[ "${HAVEN_ENCRYPT_TEST_NS:-}" != 1 ]]; then
  # Expanded by the child shell.
  exec unshare --mount env HAVEN_ENCRYPT_TEST_NS=1 bash -c \
    'mount --make-rprivate / && mount -t tmpfs tmpfs /run && exec bash "$0"' "${BASH_SOURCE[0]}"
fi
scratch="$(mktemp -d /tmp/haven-encryption-test.XXXXXXXX)"
data="$scratch/data"
finish() {
  if mountpoint -q -- "$data"; then umount -- "$data"; fi
  rm -rf -- "$scratch"
}
trap finish EXIT

export FIXTURE="$scratch/nss"
export HAVEN_ENV_FILE="$scratch/layout.env"
# The path overrides are honoured only with the test-only flag.
export HAVEN_PERSONA_ENCRYPTION_TEST=1
export HAVEN_PERSONA_KEYS="$scratch/etc/persona-keys"
export HAVEN_PERSONA_ENCRYPTION="$scratch/etc/persona-encryption"
mkdir "$FIXTURE" "$data" "$scratch/bin" "$scratch/etc"
chmod 0755 "$scratch/etc"
printf 'HAVEN_DATA_DIR=%s\n' "$data" > "$HAVEN_ENV_FILE"
: > "$FIXTURE/shadow"
# The provisioner refuses an empty account database, as test-provision-persona.sh seeds it.
printf 'occupied:x:999:998::/nonexistent:/usr/sbin/nologin\n' > "$FIXTURE/passwd"
printf 'occupied:x:998:\n' > "$FIXTURE/group"

truncate -s 64M "$scratch/fs.img"
mkfs.ext4 -q -F -b 4096 -O encrypt "$scratch/fs.img"
mount -o loop -- "$scratch/fs.img" "$data"
chmod 0755 "$data"
rmdir -- "$data/lost+found"

cat > "$scratch/bin/getent" <<'STUB'
#!/usr/bin/env bash
set -eu
db="$1"
if (( $# == 1 )); then cat "$FIXTURE/$db"; exit; fi
awk -F: -v key="$2" -v db="$db" '
  $1 == key || (db != "shadow" && $3 == key) {print; found=1}
  END {if (!found) exit 2}
' "$FIXTURE/$db"
STUB
cat > "$scratch/bin/groupadd" <<'STUB'
#!/usr/bin/env bash
set -eu
printf '%s:x:%s:\n' "$5" "$3" >> "$FIXTURE/group"
STUB
cat > "$scratch/bin/useradd" <<'STUB'
#!/usr/bin/env bash
set -eu
printf '%s:x:%s:%s::%s:%s\n' "${13}" "$3" "$5" "$9" "${11}" >> "$FIXTURE/passwd"
printf '%s:!:::::::\n' "${13}" >> "$FIXTURE/shadow"
STUB
cat > "$scratch/bin/id" <<'STUB'
#!/usr/bin/env bash
set -eu
getent passwd "$2" | cut -d: -f4
STUB
# The Pi tool prints the OTP key as hex; the fixture's device key is a file.
cat > "$scratch/bin/rpi-otp-private-key" <<STUB
#!/usr/bin/env bash
cat -- "$scratch/otp"
STUB
# shred and fstrim record their calls (#505), then do the real work (fstrim is a no-op).
cat > "$scratch/bin/shred" <<STUB
#!/usr/bin/env bash
printf 'shred %s\n' "\$*" | cut -c1-40 >> "$scratch/shred-fstrim.log"
exec /usr/bin/shred "\$@"
STUB
cat > "$scratch/bin/fstrim" <<STUB
#!/usr/bin/env bash
printf 'fstrim %s\n' "\${@: -1}" >> "$scratch/shred-fstrim.log"
STUB
chmod +x "$scratch/bin/"*
export PATH="$scratch/bin:$PATH"

# The migration runs from a copy of the scripts whose app launcher is a stub.
tree="$scratch/tree"
mkdir -p "$tree/scripts" "$scratch/personas"
chmod 0755 "$scratch/personas"
cp -R "$scripts/lib" "$tree/scripts/lib"
cp "$scripts/"{persona-encrypt.sh,provision-persona.sh,persona-keys.py} "$tree/scripts/"
cp -R "$scripts/../persona-apps" "$tree/persona-apps"
export CONTROL="$scratch" HAVEN_PERSONA_DECLARATIONS="$scratch/personas"
: > "$scratch/calls.log"
cat > "$tree/scripts/persona-hermes.sh" <<'STUB'
#!/usr/bin/env bash
printf 'hermes %s\n' "$1" >> "$CONTROL/calls.log"
STUB
chmod +x "$tree/scripts/persona-hermes.sh"
# Containers the Docker stub reports for the persona's Compose project.
cat > "$scratch/bin/docker" <<'STUB'
#!/usr/bin/env bash
if [[ " $* " == *" ps "* ]]; then cat -- "$CONTROL/containers" 2>/dev/null; exit 0; fi
STUB
# cp fails after its real run (a partial copy) or damages one copied file.
real_cp="$(command -v cp)"
cat > "$scratch/bin/cp" <<STUB
#!/usr/bin/env bash
"$real_cp" "\$@" || exit \$?
if [[ -e "\$CONTROL/cp-fail" ]]; then exit 1; fi
if [[ -e "\$CONTROL/cp-corrupt" ]]; then printf x >> "\${@: -1}persona/note.txt"; fi
STUB
chmod +x "$scratch/bin/"*

device_a="$(printf '%064x' 0xa11ce)"
set_device() { printf '%s\n' "$1" > "$scratch/otp"; }
provision() { "$tree/scripts/provision-persona.sh" "$@"; }
keys() { python3 -IB "$tree/scripts/persona-keys.py" "$@"; }
encrypt() { "$tree/scripts/persona-encrypt.sh" "$@"; }
raw_policy() {
  python3 -IB -c '
import fcntl, os, struct, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)
buffer = bytearray(struct.pack("=Q", 24) + bytes(24))
fcntl.ioctl(fd, 0xC0096616, buffer)
print(bytes(buffer[8:32]).hex())' "$1"
}
expected_policy() { printf '0201040300000000%s\n' "$1"; }
reject() {
  local expected="$1"
  shift
  if "$@" > "$scratch/error" 2>&1; then
    printf 'Unexpected success for %s\n' "$*" >&2
    exit 1
  fi
  grep -Fq -- "$expected" "$scratch/error" || { cat "$scratch/error" >&2; exit 1; }
}
declare_persona() { printf 'PERSONA_ID=%s\nPERSONA_APPS=%s\n' "$1" "$2" > "$scratch/personas/$1.env"; }
# Names, inodes' owners, modes, sizes, mtimes and link targets, no contents.
listing() { (cd -- "$1" && find . -printf '%p %y %U:%G %m %s %T@ %l\n' | sort); }
listing_files() { (cd -- "$1" && find . -type f -print0 | sort -z | xargs -0 sha256sum); }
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
fixture_persona() {
  local name="$1" uid gid
  declare_persona "$name" hermes,files
  provision --declaration < "$scratch/personas/$name.env" >/dev/null
  old_copies "$name"
  IFS=: read -r _ uid gid < <(awk -F: -v n="$name" '$1 == n' "$data/.persona-identities")
  printf 'note of %s\n' "$name" > "$data/${name}_data/persona/note.txt"
  mkdir -p "$data/${name}_data/projects/deep/er"
  printf 'deep\n' > "$data/${name}_data/projects/deep/er/file"
  ln -s ../persona/note.txt "$data/${name}_data/projects/link"
  ln "$data/${name}_data/persona/note.txt" "$data/${name}_data/persona/hard.txt"
  chmod 0640 "$data/${name}_data/persona/note.txt"
  chown -R "$uid:$gid" "$data/${name}_data/persona" "$data/${name}_data/projects"
  touch -d '2020-01-02 03:04:05' "$data/${name}_data/persona/note.txt" "$data/${name}_data/projects/deep/er/file"
  touch -h -d '2020-02-03 04:05:06' "$data/${name}_data/projects/link"
  touch -d '2020-03-04 05:06:07' "$data/${name}_data/projects/deep"
}
no_stage() { [[ ! -e "$data/$1_data.encrypting" && ! -e "$HAVEN_PERSONA_KEYS/$1.key" ]]; }

# Plaintext personas exist before the host marker does.
set_device "$device_a"
for name in alpha beta gamma delta; do fixture_persona "$name"; done
IFS=: read -r _ alpha_uid alpha_gid < <(awk -F: '$1 == "alpha"' "$data/.persona-identities")
secret_text="$(cat "$data/alpha_data/.secrets/files-admin-password")"
alpha_before="$(listing "$data/alpha_data")"
alpha_sums="$(listing_files "$data/alpha_data")"
[[ "$(stat -c '%u:%g:%a' "$data/alpha_data/.secrets" "$data/alpha_data/.secrets/files-admin-password")" == $'0:0:700\n0:0:600' ]]

# Refused without the host marker, and nothing changes.
reject 'not enabled' encrypt alpha
no_stage alpha
[[ "$(listing "$data/alpha_data")" == "$alpha_before" ]]
install -m 0600 /dev/null "$HAVEN_PERSONA_ENCRYPTION"
reject Usage encrypt
reject Usage encrypt alpha beta
for name in canvas Alpha ../alpha backup; do reject 'persona name' encrypt "$name"; done
reject 'declaration' encrypt nobody
rm -- "$HAVEN_PERSONA_ENCRYPTION"
ln -s "$scratch/otp" "$HAVEN_PERSONA_ENCRYPTION"
reject 'not enabled' encrypt alpha
rm -- "$HAVEN_PERSONA_ENCRYPTION"
install -m 0600 /dev/null "$HAVEN_PERSONA_ENCRYPTION"

# Refusals before any change: a symlinked or mounted data directory, a foreign
# staging directory, and containers that are still running.
declare_persona zed hermes
ln -s alpha_data "$data/zed_data"
reject 'Unsafe persona data directory' encrypt zed
rm -- "$data/zed_data"
mkdir -m 0700 "$data/mnt_data"
mount -t tmpfs -o mode=0700 tmpfs "$data/mnt_data"
declare_persona mnt hermes
reject 'mount point' encrypt mnt
umount -- "$data/mnt_data"
rmdir -- "$data/mnt_data"
mkdir -m 0700 "$data/alpha_data.encrypting"
printf 'foreign\n' > "$data/alpha_data.encrypting/keep"
reject 'not a staging directory' encrypt alpha
[[ "$(cat "$data/alpha_data.encrypting/keep")" == foreign ]]
rm -r -- "$data/alpha_data.encrypting"
mkdir -m 0700 "$data/alpha_data.plaintext"
reject 'already exists' encrypt alpha
rmdir -- "$data/alpha_data.plaintext"
printf 'abc123\n' > "$scratch/containers"
reject 'still has containers' encrypt alpha
rm -- "$scratch/containers"
no_stage alpha
[[ "$(listing "$data/alpha_data")" == "$alpha_before" ]]
# Mounts nested inside the persona directory are refused too.
mkdir "$data/gamma_data/projects/nested"
mount -t tmpfs tmpfs "$data/gamma_data/projects/nested"
reject 'mount point' encrypt gamma
umount -- "$data/gamma_data/projects/nested"
rmdir -- "$data/gamma_data/projects/nested"
no_stage gamma

# An unprogrammed device key stops the migration: nothing left behind.
set_device "$(printf '%064d' 0)"
reject 'not programmed' encrypt beta
no_stage beta
[[ ! -e "$data/beta_data.plaintext" && "$(keys status beta "$data/beta_data")" == unencrypted ]]
set_device "$device_a"

# A failed copy leaves no staging directory and no key; a rerun succeeds.
beta_before="$(listing "$data/beta_data")"
: > "$scratch/cp-fail"
reject 'The copy failed' encrypt beta
rm -- "$scratch/cp-fail"
no_stage beta
[[ "$(listing "$data/beta_data")" == "$beta_before" && ! -e "$data/beta_data.plaintext" ]]
# A copy that does not compare equal is never put in place.
: > "$scratch/cp-corrupt"
reject 'differs' encrypt beta
rm -- "$scratch/cp-corrupt"
no_stage beta
[[ "$(listing "$data/beta_data")" == "$beta_before" && ! -e "$data/beta_data.plaintext" ]]

# The migration. Its output shows no secret and no key material.
: > "$scratch/calls.log"
encrypt alpha > "$scratch/out" 2>&1
if grep -qF -- "$secret_text" "$scratch/out" || grep -qiE 'key=|[0-9a-f]{32}' "$scratch/out"; then
  echo 'The migration output shows a secret or key.' >&2; exit 1
fi
grep -qF "persona-encrypt.sh alpha --remove-plaintext" "$scratch/out"
if grep -qF "rm -rf" "$scratch/out"; then exit 1; fi
grep -qF 'survive in flash cells' "$scratch/out"
[[ "$(grep -c . "$scratch/calls.log")" == 2 && "$(sed -n 1p "$scratch/calls.log")" == 'hermes down' &&
   "$(sed -n 2p "$scratch/calls.log")" == 'hermes reconcile' ]]
# The old directory is intact beside it, including owners, modes and mtimes.
[[ "$(listing "$data/alpha_data.plaintext")" == "$alpha_before" ]]
[[ "$(listing_files "$data/alpha_data.plaintext")" == "$alpha_sums" ]]
[[ ! -e "$data/alpha_data.encrypting" ]]
# The new directory is encrypted and equal: same owners, modes, links, secrets.
[[ "$(keys status alpha "$data/alpha_data")" == encrypted ]]
[[ "$(raw_policy "$data/alpha_data")" == "$(expected_policy "$(cut -d' ' -f3 "$HAVEN_PERSONA_KEYS/alpha.key")")" ]]
[[ "$(lsattr -d "$data/alpha_data")" =~ ^[^[:space:]]*E ]]
[[ "$(listing_files "$data/alpha_data")" == "$alpha_sums" ]]
shape() { awk '{print $1, $2, $3, $4}'; }
[[ "$(listing "$data/alpha_data" | shape)" == "$(shape <<< "$alpha_before")" ]]
[[ "$(stat -c '%u:%g:%a' "$data/alpha_data" "$data/alpha_data/.secrets" \
   "$data/alpha_data/.secrets/files-admin-password")" == $'0:0:700\n0:0:700\n0:0:600' ]]
[[ "$(stat -c '%u:%g:%a' "$data/alpha_data/.secrets/files-config.yaml")" == "$alpha_uid:$alpha_gid:400" ]]
[[ "$(readlink "$data/alpha_data/projects/link")" == ../persona/note.txt ]]
[[ "$(stat -c '%i' "$data/alpha_data/persona/note.txt")" == "$(stat -c '%i' "$data/alpha_data/persona/hard.txt")" ]]
[[ "$(stat -c '%Y' "$data/alpha_data/persona/note.txt")" == "$(date -d '2020-01-02 03:04:05' +%s)" ]]
provision alpha --check >/dev/null
# Other personas are untouched.
[[ "$(keys status gamma "$data/gamma_data")" == unencrypted ]]
# A rerun repeats the check and reconcile, changes nothing else.
alpha_after="$(listing "$data/alpha_data.plaintext")"
encrypt alpha > "$scratch/out" 2>&1
grep -qF 'already migrated' "$scratch/out"
[[ "$(listing "$data/alpha_data.plaintext")" == "$alpha_after" ]]
# A third run of an unmigrated-looking name that is encrypted without an old
# directory is refused.
mv -T -- "$data/alpha_data.plaintext" "$scratch/alpha.plain"
reject 'already encrypted' encrypt alpha
mv -T -- "$scratch/alpha.plain" "$data/alpha_data.plaintext"

# New writes are ciphertext on disk, and a reboot locks then unlocks the persona.
marker_name="haven-name-marker-$RANDOM$RANDOM"
marker_text="haven-content-marker-$RANDOM$RANDOM"
printf '%s\n' "$marker_text" > "$data/alpha_data/persona/$marker_name"
sync
umount -- "$data"
for text in "$marker_text" "$marker_name"; do
  if grep -aqF "$text" "$scratch/fs.img"; then echo 'Migrated data is readable on disk.' >&2; exit 1; fi
done
mount -o loop -- "$scratch/fs.img" "$data"
[[ "$(keys status alpha "$data/alpha_data" || true)" == locked ]]
[[ "$(keys unlock "$data")" == 'persona alpha: unlocked' ]]
[[ "$(cat "$data/alpha_data/persona/$marker_name")" == "$marker_text" ]]

# A staging directory left by a killed run (key made, copy half done) is
# recognised, removed with its key, and the migration then completes.
mkdir -m 0700 "$data/gamma_data.encrypting"
keys create gamma "$data/gamma_data.encrypting" >/dev/null
printf 'half\n' > "$data/gamma_data.encrypting/partial"
encrypt gamma > "$scratch/out" 2>&1
grep -qF 'earlier failed run' "$scratch/out"
[[ "$(keys status gamma "$data/gamma_data")" == encrypted && -d "$data/gamma_data.plaintext" ]]
[[ ! -e "$data/gamma_data/partial" && ! -e "$data/gamma_data.encrypting" ]]

# A run killed between the two renames resumes: the plaintext is aside, the
# staged copy is complete.
mkdir -m 0700 "$data/delta_data.encrypting"
keys create delta "$data/delta_data.encrypting" >/dev/null
cp -a --one-file-system -- "$data/delta_data/." "$data/delta_data.encrypting/"
mv -T -- "$data/delta_data" "$data/delta_data.plaintext"
encrypt delta > "$scratch/out" 2>&1
grep -qF 'resuming' "$scratch/out"
[[ "$(keys status delta "$data/delta_data")" == encrypted && ! -e "$data/delta_data.encrypting" ]]
[[ "$(cat "$data/delta_data/persona/note.txt")" == 'note of delta' ]]
provision delta --check >/dev/null
# beta migrates normally after its earlier failed attempts.
encrypt beta >/dev/null
[[ "$(keys status beta "$data/beta_data")" == encrypted && -d "$data/beta_data.plaintext" ]]

# --- encrypt.sh PERSONA --remove-plaintext (#490) ---------------------------
# Every refusal leaves the plaintext leftover intact. alpha, beta, gamma and
# delta are encrypted and each has a leftover directory beside it.
plain_sums() { listing_files "$data/$1_data.plaintext"; }
alpha_plain="$(plain_sums alpha)"
reject Usage encrypt alpha --remove
reject Usage encrypt alpha --remove-plaintext extra
reject Usage encrypt alpha --remove-plaintext --remove-plaintext
for name in canvas Alpha ../alpha backup; do reject 'persona name' encrypt "$name" --remove-plaintext; done
reject 'declaration' encrypt nobody --remove-plaintext
reject 'no plaintext copy' encrypt zed --remove-plaintext

# An unencrypted persona (made before the marker exists) keeps its leftover.
rm -- "$HAVEN_PERSONA_ENCRYPTION"
fixture_persona eps
install -m 0600 /dev/null "$HAVEN_PERSONA_ENCRYPTION"
[[ "$(keys status eps "$data/eps_data")" == unencrypted ]]
mkdir -m 0700 "$data/eps_data.plaintext"
printf 'keep\n' > "$data/eps_data.plaintext/keep"
reject 'not encrypted' encrypt eps --remove-plaintext
[[ "$(cat "$data/eps_data.plaintext/keep")" == keep && -d "$data/eps_data" ]]

# A locked persona (key not present after a remount) keeps its leftover.
umount -- "$data"
mount -o loop -- "$scratch/fs.img" "$data"
[[ "$(keys status alpha "$data/alpha_data" || true)" == locked ]]
reject 'not encrypted' encrypt alpha --remove-plaintext
[[ "$(plain_sums alpha)" == "$alpha_plain" ]]
keys unlock "$data" >/dev/null
[[ "$(keys status alpha "$data/alpha_data")" == encrypted ]]

# A symlink is never followed or removed.
mkdir -m 0700 "$scratch/decoy"
printf 'decoy\n' > "$scratch/decoy/file"
mv -T -- "$data/delta_data.plaintext" "$scratch/delta.plain"
ln -s "$scratch/decoy" "$data/delta_data.plaintext"
reject 'symlink' encrypt delta --remove-plaintext
[[ -L "$data/delta_data.plaintext" && "$(cat "$scratch/decoy/file")" == decoy ]]
rm -- "$data/delta_data.plaintext"
mv -T -- "$scratch/delta.plain" "$data/delta_data.plaintext"
# A regular file at that path is refused too.
mv -T -- "$data/beta_data.plaintext" "$scratch/beta.plain"
printf 'file\n' > "$data/beta_data.plaintext"
reject 'not a directory' encrypt beta --remove-plaintext
rm -- "$data/beta_data.plaintext"
mv -T -- "$scratch/beta.plain" "$data/beta_data.plaintext"

# A mount point at the leftover, or inside it, is refused and nothing is removed.
beta_plain="$(plain_sums beta)"
mount -t tmpfs -o mode=0700 tmpfs "$data/beta_data.plaintext"
printf 'inside\n' > "$data/beta_data.plaintext/inside"
reject 'mount point' encrypt beta --remove-plaintext
[[ "$(cat "$data/beta_data.plaintext/inside")" == inside ]]
umount -- "$data/beta_data.plaintext"
[[ "$(plain_sums beta)" == "$beta_plain" ]]
gamma_plain="$(plain_sums gamma)"
mkdir "$data/gamma_data.plaintext/projects/nested"
mount -t tmpfs tmpfs "$data/gamma_data.plaintext/projects/nested"
printf 'inside\n' > "$data/gamma_data.plaintext/projects/nested/inside"
reject 'mount point' encrypt gamma --remove-plaintext
[[ "$(cat "$data/gamma_data.plaintext/projects/nested/inside")" == inside ]]
umount -- "$data/gamma_data.plaintext/projects/nested"
rmdir -- "$data/gamma_data.plaintext/projects/nested"
[[ "$(plain_sums gamma)" == "$gamma_plain" ]]

# A persona that fails the provisioning check keeps its leftover.
delta_plain="$(plain_sums delta)"
mv -T -- "$data/delta_data/projects" "$scratch/delta.projects"
reject 'provisioning check failed' encrypt delta --remove-plaintext
[[ "$(plain_sums delta)" == "$delta_plain" ]]
mv -T -- "$scratch/delta.projects" "$data/delta_data/projects"
provision delta --check >/dev/null

# The apply lock: a lock held by someone else refuses; an inherited descriptor
# must be the lock file itself.
exec {held}>/run/haven-persona-apply.lock
exec {mine}>/run/haven-persona-apply.lock
flock -x "$held"
reject 'apply is running' encrypt alpha --remove-plaintext
# An inherited descriptor cannot take a lock another descriptor holds.
HAVEN_APPLY_LOCK_FD=$mine reject 'apply is running' encrypt alpha --remove-plaintext
HAVEN_APPLY_LOCK_FD=2 reject 'not the persona apply lock' encrypt alpha --remove-plaintext
HAVEN_APPLY_LOCK_FD=x reject 'not the persona apply lock' encrypt alpha --remove-plaintext
exec {other}>"$scratch/other.lock"
HAVEN_APPLY_LOCK_FD=$other reject 'not the persona apply lock' encrypt alpha --remove-plaintext
[[ "$(plain_sums alpha)" == "$alpha_plain" ]]
exec {held}>&- {other}>&-

# A device file, or a file hard-linked from outside the leftover, is refused (#505)
# and nothing is touched: a shred must never overwrite a file that lives on elsewhere.
: > "$scratch/shred-fstrim.log"
mknod -m 0600 "$data/alpha_data.plaintext/null" c 1 3
reject 'device file' encrypt alpha --remove-plaintext
rm -- "$data/alpha_data.plaintext/null"
printf 'elsewhere\n' > "$data/elsewhere"
ln "$data/elsewhere" "$data/alpha_data.plaintext/linked"
reject 'hard-linked from outside' encrypt alpha --remove-plaintext
rm -- "$data/alpha_data.plaintext/linked" "$data/elsewhere"
[[ ! -s "$scratch/shred-fstrim.log" && "$(plain_sums alpha)" == "$alpha_plain" ]]

# Success: only alpha's leftover is removed, and its output says what it was.
beta_state="$(listing "$data/beta_data")"
HAVEN_APPLY_LOCK_FD=$mine encrypt alpha --remove-plaintext > "$scratch/out" 2>&1
exec {mine}>&-
grep -qF 'not a guarantee' "$scratch/out"
# Every regular file was overwritten by shred -n 1 -z -u, then the filesystem was trimmed.
grep -q '^shred -n 1 -z -u -- ' "$scratch/shred-fstrim.log" && grep -qx "fstrim $data" "$scratch/shred-fstrim.log"
[[ "$(tail -n 1 "$scratch/shred-fstrim.log")" == "fstrim $data" ]]
if grep -qF -- "$secret_text" "$scratch/out" || grep -qiE 'key=|[0-9a-f]{32}' "$scratch/out"; then
  echo 'The removal output shows a secret or key.' >&2; exit 1
fi
[[ ! -e "$data/alpha_data.plaintext" && "$(keys status alpha "$data/alpha_data")" == encrypted ]]
# (alpha_data gained a test file above, so compare the migrated note, not the whole tree.)
[[ "$(cat "$data/alpha_data/persona/note.txt")" == 'note of alpha' ]]
provision alpha --check >/dev/null
# The other personas' leftovers and data are untouched, and a rerun refuses.
[[ "$(plain_sums beta)" == "$beta_plain" && "$(plain_sums gamma)" == "$gamma_plain" ]]
[[ "$(plain_sums delta)" == "$delta_plain" && "$(listing "$data/beta_data")" == "$beta_state" ]]
[[ "$(cat "$data/eps_data.plaintext/keep")" == keep ]]
reject 'no plaintext copy' encrypt alpha --remove-plaintext
# Removal does not need the marker.
rm -- "$HAVEN_PERSONA_ENCRYPTION"
encrypt beta --remove-plaintext >/dev/null
[[ ! -e "$data/beta_data.plaintext" && "$(keys status beta "$data/beta_data")" == encrypted ]]
install -m 0600 /dev/null "$HAVEN_PERSONA_ENCRYPTION"

printf 'Persona migration fixtures passed.\n'
