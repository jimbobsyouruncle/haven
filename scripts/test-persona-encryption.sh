#!/usr/bin/env bash
# Real fscrypt fixture for ADR-0011 on a scratch ext4 image. Run as root in a
# disposable environment with e2fsprogs and python3-cryptography. No fscrypt
# userspace tool is used; the kernel is read back with raw ioctls below.
# Accounts and the Pi OTP device key are fixtures; nothing touches /etc.
set -euo pipefail
umask 077

(( EUID == 0 )) || { echo 'This fixture needs root to mount a scratch filesystem.' >&2; exit 1; }
for tool in mkfs.ext4 mount lsattr; do
  command -v "$tool" >/dev/null || { echo "Missing $tool." >&2; exit 1; }
done
scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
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
export HAVEN_SERVICE_KEYS="$scratch/etc/service-keys"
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
chmod +x "$scratch/bin/"*
export PATH="$scratch/bin:$PATH"

device_a="$(printf '%064x' 0xa11ce)"
device_b="$(printf '%064x' 0xb0b)"
set_device() { printf '%s\n' "$1" > "$scratch/otp"; }
provision() { "$scripts/provision-persona.sh" "$@"; }
keys() { python3 -IB "$scripts/persona-keys.py" "$@"; }
# Independent kernel views, written from <linux/fscrypt.h> rather than through
# persona-keys.py: the raw v2 policy bytes of a directory, and a key's status.
raw_policy() {
  python3 -IB -c '
import fcntl, os, struct, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)
buffer = bytearray(struct.pack("=Q", 24) + bytes(24))
fcntl.ioctl(fd, 0xC0096616, buffer)
print(bytes(buffer[8:32]).hex())' "$1"
}
raw_key_status() {
  python3 -IB -c '
import fcntl, os, struct, sys
fd = os.open(sys.argv[2], os.O_RDONLY | os.O_DIRECTORY)
buffer = bytearray(struct.pack("=II", 2, 0) + bytes.fromhex(sys.argv[1]) + bytes(16 + 88))
fcntl.ioctl(fd, 0xC080661A, buffer)
print({1: "Absent", 2: "Present", 3: "Incompletely removed"}[struct.unpack_from("=I", buffer, 64)[0]])' "$1" "$2"
}
# Policy v2, AES-256-XTS (1), AES-256-CTS (4), padding 32 (3), default data unit.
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
key_id() { cut -d' ' -f3 "$HAVEN_PERSONA_KEYS/$1.key"; }

# Fixture-only plaintext (the test flag is set): an existing plaintext persona, no key store.
set_device "$device_a"
provision plain >/dev/null
[[ "$(keys status plain "$data/plain_data")" == unencrypted ]]
[[ ! -e "$HAVEN_PERSONA_KEYS" ]]

# The marker must be a root-owned regular file.
ln -s "$scratch/otp" "$HAVEN_PERSONA_ENCRYPTION"
reject 'encryption marker' provision plain --check
rm -- "$HAVEN_PERSONA_ENCRYPTION"
install -m 0600 /dev/null "$HAVEN_PERSONA_ENCRYPTION"

# An unprogrammed device key fails closed: no directory and no key file.
set_device "$(printf '%064d' 0)"
reject 'not programmed' provision zero
[[ ! -e "$data/zero_data" && ! -e "$HAVEN_PERSONA_KEYS/zero.key" ]]
[[ -z "$(find "$data" -maxdepth 1 -name '.persona-provision.*')" ]]

# A new persona is encrypted with a v2 policy and its own wrapped key.
set_device "$device_a"
result="$(provision beta)"
[[ "$result" == "persona=beta uid="*" data_dir=$data" ]]
IFS=: read -r _ uid gid < <(awk -F: '$1 == "beta"' "$data/.persona-identities")
[[ "$(keys status beta "$data/beta_data")" == encrypted ]]
[[ "$(stat -c '%u:%g:%a' "$HAVEN_PERSONA_KEYS")" == 0:0:700 ]]
[[ "$(stat -c '%u:%g:%a:%h' "$HAVEN_PERSONA_KEYS/beta.key")" == 0:0:600:1 ]]
id_beta="$(key_id beta)"
[[ "$(raw_policy "$data/beta_data")" == "$(expected_policy "$id_beta")" ]]
[[ "$(raw_key_status "$id_beta" "$data")" == Present ]]
[[ "$(lsattr -d "$data/beta_data")" =~ ^[^[:space:]]*E ]]
[[ "$(stat -c '%u:%g:%a' "$data/beta_data")" == 0:0:700 ]]
for child in persona projects; do
  [[ "$(stat -c '%u:%g:%a' "$data/beta_data/$child")" == "$uid:$gid:700" ]]
done
# Without the test flag the key store override is ignored: the fixed host
# store holds no key for beta, so its policy has no matching key file.
[[ ! -e /etc/haven/persona-keys ]] ||
  { echo 'This host has a persona key store; use a disposable environment.' >&2; exit 1; }
HAVEN_PERSONA_ENCRYPTION_TEST='' reject 'disagree' keys status beta "$data/beta_data"
# Existing plaintext personas stay plaintext; migration is a separate step.
provision plain --check >/dev/null
[[ "$(keys status plain "$data/plain_data")" == unencrypted ]]

# A new app directory is created inside the encrypted persona.
printf 'PERSONA_ID=beta\nPERSONA_APPS=hermes,files\n' | provision --declaration >/dev/null
[[ "$(stat -c '%u:%g:%a' "$data/beta_data/files")" == "$uid:$gid:700" ]]
[[ "$(find "$data/beta_data" -maxdepth 1 -name '.persona-provision.*')" == '' ]]
[[ "$(raw_policy "$data/beta_data/files")" == "$(expected_policy "$id_beta")" ]]

marker_name="haven-name-marker-$RANDOM$RANDOM"
marker_text="haven-content-marker-$RANDOM$RANDOM"
control_text="haven-control-marker-$RANDOM$RANDOM"
printf '%s\n' "$marker_text" > "$data/beta_data/persona/$marker_name"
printf '%s\n' "$control_text" > "$data/plain_data/persona/control"
# Simulated reboot: unmounting drops every key from the filesystem keyring.
umount -- "$data"
# Control: the image holds the plaintext persona's bytes, not the encrypted ones.
grep -aqF "$control_text" "$scratch/fs.img"
for text in "$marker_text" "$marker_name"; do
  if grep -aqF "$text" "$scratch/fs.img"; then
    echo 'Encrypted persona data is readable on disk.' >&2; exit 1
  fi
done
mount -o loop -- "$scratch/fs.img" "$data"

# Locked: encoded names, unreadable content, and every start is refused.
[[ "$(keys status beta "$data/beta_data" || true)" == locked ]]
[[ ! -e "$data/beta_data/persona" ]]
reject 'locked' provision beta --check
reject 'locked' provision beta
printf 'PERSONA_ID=beta\nPERSONA_APPS=hermes\n' > "$scratch/beta.env"
reject 'locked' "$scripts/persona-hermes.sh" up < "$scratch/beta.env"

# Another device key cannot unlock it, and the persona stays locked.
set_device "$device_b"
reject 'stays locked' keys unlock "$data"
[[ "$(keys status beta "$data/beta_data" || true)" == locked ]]
# The boot unlock with this Pi's key restores access with no owner input.
set_device "$device_a"
[[ "$(keys unlock "$data")" == 'persona beta: unlocked' ]]
[[ "$(cat "$data/beta_data/persona/$marker_name")" == "$marker_text" ]]
provision beta --check >/dev/null
# Unlock is idempotent.
keys unlock "$data" >/dev/null

# A key file swapped onto another persona is refused.
provision gamma >/dev/null
cp -- "$HAVEN_PERSONA_KEYS/gamma.key" "$scratch/gamma.key"
cp -- "$HAVEN_PERSONA_KEYS/beta.key" "$HAVEN_PERSONA_KEYS/gamma.key"
reject 'disagree' provision gamma --check
cp -- "$scratch/gamma.key" "$HAVEN_PERSONA_KEYS/gamma.key"
provision gamma --check >/dev/null

# An existing key file for a new persona is never overwritten.
printf 'keep\n' > "$HAVEN_PERSONA_KEYS/delta.key"
reject 'key file already exists' provision delta
[[ ! -e "$data/delta_data" && "$(cat "$HAVEN_PERSONA_KEYS/delta.key")" == keep ]]
rm -- "$HAVEN_PERSONA_KEYS/delta.key"

# Crypto-erase: the kernel key and the key file are gone, and even this Pi's
# device key cannot bring the data back.
keys discard beta "$data/beta_data"
[[ ! -e "$HAVEN_PERSONA_KEYS/beta.key" ]]
[[ "$(raw_key_status "$id_beta" "$data")" == Absent ]]
[[ ! -e "$data/beta_data/persona" ]]
reject 'disagree' keys status beta "$data/beta_data"
keys unlock "$data" >/dev/null
[[ ! -e "$data/beta_data/persona" ]]
if grep -aqF "$marker_name" "$scratch/fs.img"; then
  echo 'Encrypted file name is readable on disk.' >&2; exit 1
fi

# Archive (#402): the key file moves to the store's archived/ directory and the
# encrypted directory is renamed into the archive, as persona-archive.sh does.
# After a reboot the boot unlock skips it. The restore steps in
# persona-apps/GUIDE.md bring the plaintext back with this Pi's key.
printf '%s\n' "$marker_text" > "$data/gamma_data/persona/kept"
stamp=gamma-20261219T120000Z
mkdir -m 0700 "$data/persona-archive" "$data/persona-archive/$stamp"
reject 'archive name' keys archive gamma beta-20261219T120000Z
[[ "$(keys archive gamma "$stamp")" == key=archived ]]
mv -T -- "$data/gamma_data" "$data/persona-archive/$stamp/gamma_data"
[[ ! -e "$HAVEN_PERSONA_KEYS/gamma.key" ]]
[[ "$(stat -c '%u:%g:%a' "$HAVEN_PERSONA_KEYS/archived")" == 0:0:700 ]]
[[ "$(stat -c '%u:%g:%a:%h' "$HAVEN_PERSONA_KEYS/archived/$stamp.key")" == 0:0:600:1 ]]
[[ "$(keys archive gamma "$stamp")" == key=archived ]]
umount -- "$data"
mount -o loop -- "$scratch/fs.img" "$data"
keys unlock "$data" >/dev/null
[[ ! -e "$data/persona-archive/$stamp/gamma_data/persona" ]]
mv -T -- "$data/persona-archive/$stamp/gamma_data" "$data/gamma_data"
mv -T -- "$HAVEN_PERSONA_KEYS/archived/$stamp.key" "$HAVEN_PERSONA_KEYS/gamma.key"
[[ "$(keys unlock "$data")" == 'persona gamma: unlocked' ]]
[[ "$(cat "$data/gamma_data/persona/kept")" == "$marker_text" ]]
provision gamma --check >/dev/null

# Crypto-erase (#418). Busy files stop it before anything is deleted; then the
# key leaves the kernel and the store, the tree goes, and nothing prints a key.
id_gamma="$(key_id gamma)"
exec 9< "$data/gamma_data/persona/kept"
reject 'still in use' keys erase gamma "$data/gamma_data"
[[ -e "$HAVEN_PERSONA_KEYS/gamma.key" && -e "$data/gamma_data/persona/kept" ]]
exec 9<&-
erase_out="$(keys erase gamma "$data/gamma_data" 2>&1)"
[[ "$erase_out" == persona=gamma\ erased* ]]
[[ "$erase_out" != *"$id_gamma"* ]]
[[ ! -e "$HAVEN_PERSONA_KEYS/gamma.key" && ! -e "$data/gamma_data" ]]
[[ "$(raw_key_status "$id_gamma" "$data")" == Absent ]]
[[ "$(keys erase gamma "$data/gamma_data")" == 'persona=gamma already-erased' ]]
ln -s -- "$data" "$scratch/lnk"
reject 'symlink' keys erase gamma "$scratch/lnk/gamma_data"
# Archived persona: the key is archived/NAME.key and the tree is in the archive.
provision epsilon >/dev/null
printf '%s\n' "$marker_text" > "$data/epsilon_data/persona/kept"
id_epsilon="$(key_id epsilon)"
stamp=epsilon-20261220T120000Z
mkdir -m 0700 "$data/persona-archive/$stamp"
keys archive epsilon "$stamp" >/dev/null
mv -T -- "$data/epsilon_data" "$data/persona-archive/$stamp/epsilon_data"
keys erase-archive "$stamp" "$data/persona-archive/$stamp/epsilon_data" >/dev/null
[[ ! -e "$HAVEN_PERSONA_KEYS/archived/$stamp.key" && ! -e "$data/persona-archive/$stamp/epsilon_data" ]]
[[ -d "$data/persona-archive/$stamp" ]]
[[ "$(raw_key_status "$id_epsilon" "$data")" == Absent ]]
reject 'archive name' keys erase-archive epsilon "$data/epsilon_data"

# Service key (#629): a real v2 policy under its own store, beside a persona of
# the same name that the persona boot unlock must not confuse with it.
provision matrix >/dev/null
service="$data/matrix-server"
install -d -m 0700 "$service"
[[ "$(keys service-status matrix "$service")" == absent ]]
[[ "$(keys service-create matrix "$service")" == 'service=matrix encrypted' ]]
[[ "$(stat -c '%u:%g:%a' "$HAVEN_SERVICE_KEYS")" == 0:0:700 ]]
[[ "$(stat -c '%u:%g:%a:%h' "$HAVEN_SERVICE_KEYS/matrix.key")" == 0:0:600:1 ]]
id_service="$(cut -d' ' -f3 "$HAVEN_SERVICE_KEYS/matrix.key")"
[[ "$id_service" != "$(key_id matrix)" ]]
[[ "$(raw_policy "$service")" == "$(expected_policy "$id_service")" ]]
printf '%s\n' "$marker_text" > "$service/kept"
umount -- "$data"
mount -o loop -- "$scratch/fs.img" "$data"
keys unlock "$data" >/dev/null
[[ "$(keys service-status matrix "$service" || true)" == locked ]]
[[ ! -e "$service/kept" ]]
reject 'already encrypted' keys service-create matrix "$service"
set_device "$device_b"
reject 'could not be unwrapped' keys service-unlock matrix "$service"
set_device "$device_a"
keys service-unlock matrix "$service" >/dev/null
keys service-unlock matrix "$service" >/dev/null
[[ "$(cat "$service/kept")" == "$marker_text" ]]
cp -- "$HAVEN_PERSONA_KEYS/matrix.key" "$HAVEN_SERVICE_KEYS/matrix.key"
reject 'Invalid service key file' keys service-unlock matrix "$service"

# Encrypted backup staging (#561): its own scratch images, same root requirement.
bash "$scripts/test-backup-staging-fscrypt.sh"

printf 'Persona encryption fixtures passed.\n'
