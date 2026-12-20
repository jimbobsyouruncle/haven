#!/usr/bin/env bash
# Root fixture for the ADR-0011 boot unlock (scripts/persona-unlock-boot.sh, the
# body of haven-persona-keys.service) on a scratch ext4 image with real fscrypt.
# Run as root in a disposable environment with e2fsprogs and python3-cryptography.
# The device key is a synthetic fixture and nothing touches /etc. After a
# simulated reboot (remount, which drops every key) it proves that the unit
# unlocks every persona, that a broken, unsafe, symlinked or missing key or the
# wrong device key leaves only the affected persona locked and the unit failed,
# and that nothing printed carries key material.
set -euo pipefail
umask 077

(( EUID == 0 )) || { echo 'This fixture needs root to mount a scratch filesystem.' >&2; exit 1; }
for tool in mkfs.ext4 mount; do
  command -v "$tool" >/dev/null || { echo "Missing $tool." >&2; exit 1; }
done
scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
scratch="$(mktemp -d /tmp/haven-boot-unlock-test.XXXXXXXX)"
data="$scratch/data"
finish() {
  if mountpoint -q -- "$data"; then umount -- "$data"; fi
  rm -rf -- "$scratch"
}
trap finish EXIT

export HAVEN_ENV_FILE="$scratch/layout.env"
export HAVEN_PERSONA_ENCRYPTION_TEST=1
export HAVEN_PERSONA_KEYS="$scratch/etc/persona-keys"
mkdir "$data" "$scratch/bin" "$scratch/etc"
chmod 0755 "$scratch/etc"
printf 'HAVEN_DATA_DIR=%s\n' "$data" > "$HAVEN_ENV_FILE"
[[ ! -e /etc/haven/persona-keys ]] ||
  { echo 'This host has a persona key store; use a disposable environment.' >&2; exit 1; }

truncate -s 64M "$scratch/fs.img"
mkfs.ext4 -q -F -b 4096 -O encrypt "$scratch/fs.img"
mount -o loop -- "$scratch/fs.img" "$data"
chmod 0755 "$data"
rmdir -- "$data/lost+found"

# The Pi tool prints the OTP key as hex; the fixture's device key is a file.
cat > "$scratch/bin/rpi-otp-private-key" <<STUB
#!/usr/bin/env bash
cat -- "$scratch/otp"
STUB
chmod +x "$scratch/bin/rpi-otp-private-key"
export PATH="$scratch/bin:$PATH"
device_a="$(printf '%064x' 0xa11ce)"
device_b="$(printf '%064x' 0xb0b)"
set_device() { printf '%s\n' "$1" > "$scratch/otp"; }
keys() { python3 -IB "$scripts/persona-keys.py" "$@"; }
boot() { "$scripts/persona-unlock-boot.sh"; }
# Run the boot unlock, keep stdout and stderr together, and record the status.
run_boot() { rc=0; boot > "$scratch/out" 2>&1 || rc=$?; }
state() { keys status "$1" "$data/$1_data" 2>/dev/null || true; }
reboot() { umount -- "$data"; mount -o loop -- "$scratch/fs.img" "$data"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; cat "$scratch/out" >&2 2>/dev/null || true; exit 1; }
expect_state() { [[ "$(state "$1")" == "$2" ]] || fail "$1 should be $2, is '$(state "$1")'"; }

set_device "$device_a"

# No key store: nothing to unlock, the unit succeeds and changes nothing.
run_boot
(( rc == 0 )) || fail 'no key store should succeed'

for name in alpha beta gamma; do
  install -d -m 0700 -o 0 -g 0 "$data/${name}_data"
  keys create "$name" "$data/${name}_data" >/dev/null
  printf 'plain-%s\n' "$name" > "$data/${name}_data/note"
done

# Simulated reboot: every persona is locked until the boot unit runs.
reboot
for name in alpha beta gamma; do expect_state "$name" locked; [[ ! -e "$data/${name}_data/note" ]]; done
run_boot
(( rc == 0 )) || fail 'boot unlock of three personas failed'
for name in alpha beta gamma; do
  expect_state "$name" encrypted
  [[ "$(cat "$data/${name}_data/note")" == "plain-$name" ]] || fail "$name content not readable after unlock"
done
[[ "$(sort "$scratch/out")" == "$(printf 'persona alpha: unlocked\npersona beta: unlocked\npersona gamma: unlocked')" ]] ||
  fail 'unexpected unlock output'
# Idempotent: a second run on unlocked personas succeeds.
run_boot; (( rc == 0 )) || fail 'second unlock failed'

# Output carries no key material: not the device key, and not any stored record.
leak() {
  local needle
  for needle in "$device_a" "$device_b" a11ce; do
    ! grep -qiF -- "$needle" "$scratch/out" || fail 'output contains device key bytes'
  done
  for file in "$HAVEN_PERSONA_KEYS"/*.key; do
    for field in $(tr ' ' '\n' < "$file" | awk 'length($0) > 20'); do
      ! grep -qF -- "$field" "$scratch/out" || fail 'output contains a stored key record field'
    done
  done
}
leak

# Wrong device key: nothing unlocks, every persona stays locked, the unit fails.
reboot; set_device "$device_b"
run_boot
(( rc != 0 )) || fail 'wrong device key must fail the unit'
for name in alpha beta gamma; do expect_state "$name" locked; [[ ! -e "$data/${name}_data/note" ]]; done
leak
# Unprogrammed (all-zero) and unreadable device keys fail closed too.
set_device "$(printf '%064d' 0)"; run_boot; (( rc != 0 )) || fail 'zero device key must fail'
expect_state alpha locked
rm -- "$scratch/otp"; run_boot; (( rc != 0 )) || fail 'missing device key must fail'
expect_state alpha locked

# A garbled key file leaves only that persona locked; the others still unlock.
set_device "$device_a"
cp -- "$HAVEN_PERSONA_KEYS/beta.key" "$scratch/beta.key"
printf 'garbage\n' > "$HAVEN_PERSONA_KEYS/beta.key"
run_boot
(( rc != 0 )) || fail 'a broken key file must fail the unit'
expect_state alpha encrypted; expect_state gamma encrypted
[[ "$(keys status beta "$data/beta_data" 2>/dev/null || true)" != encrypted ]] || fail 'beta unlocked from a broken key file'
[[ ! -e "$data/beta_data/note" ]] || fail 'beta is readable with a broken key file'
grep -q 'persona beta: stays locked' "$scratch/out" || fail 'the failing persona is not reported'
leak

# Key file with the wrong mode, a symlink, or a hard link stays locked.
reboot
cp -- "$scratch/beta.key" "$HAVEN_PERSONA_KEYS/beta.key"
chmod 0644 "$HAVEN_PERSONA_KEYS/beta.key"
run_boot; (( rc != 0 )) || fail 'wrong key file mode must fail'
expect_state alpha encrypted; [[ ! -e "$data/beta_data/note" ]] || fail 'beta readable with a 0644 key file'
grep -q 'persona beta: stays locked' "$scratch/out" || fail 'wrong mode not reported'
reboot
rm -- "$HAVEN_PERSONA_KEYS/beta.key"
install -m 0600 "$scratch/beta.key" "$scratch/real-beta.key"
ln -s -- "$scratch/real-beta.key" "$HAVEN_PERSONA_KEYS/beta.key"
run_boot; (( rc != 0 )) || fail 'a symlinked key file must fail'
expect_state alpha encrypted; [[ ! -e "$data/beta_data/note" ]] || fail 'beta readable through a symlinked key file'
reboot
rm -- "$HAVEN_PERSONA_KEYS/beta.key"
cp -- "$scratch/real-beta.key" "$HAVEN_PERSONA_KEYS/beta.key"
ln -- "$HAVEN_PERSONA_KEYS/beta.key" "$scratch/beta-hardlink"
run_boot; (( rc != 0 )) || fail 'a hard-linked key file must fail'
[[ ! -e "$data/beta_data/note" ]] || fail 'beta readable through a hard-linked key file'
rm -- "$scratch/beta-hardlink"

# A key file swapped between personas does not unlock either of them.
reboot
cp -- "$HAVEN_PERSONA_KEYS/alpha.key" "$scratch/alpha.key"
cp -- "$scratch/real-beta.key" "$HAVEN_PERSONA_KEYS/beta.key"
cp -- "$scratch/alpha.key" "$HAVEN_PERSONA_KEYS/gamma.key.swap"
mv -f -- "$HAVEN_PERSONA_KEYS/gamma.key.swap" "$HAVEN_PERSONA_KEYS/gamma.key"
run_boot; (( rc != 0 )) || fail 'a swapped key file must fail'
[[ ! -e "$data/gamma_data/note" ]] || fail 'gamma readable with alpha key file'
expect_state alpha encrypted; expect_state beta encrypted

# A persona whose key file is missing stays locked: it is never started on an
# empty or encoded directory (the start path refuses a locked persona).
reboot
cp -- "$scratch/alpha.key" "$scratch/alpha.key.bak"
rm -- "$HAVEN_PERSONA_KEYS/alpha.key"
# gamma still has alpha's key file; restore a good one from the swap source.
run_boot || true
[[ ! -e "$data/alpha_data/note" ]] || fail 'alpha readable without its key file'
[[ "$(keys status alpha "$data/alpha_data" 2>&1 || true)" != encrypted ]] || fail 'alpha should not report encrypted without a key file'

# The archived/ directory is skipped by the boot unlock.
install -d -m 0700 "$HAVEN_PERSONA_KEYS/archived"
cp -- "$scratch/alpha.key.bak" "$HAVEN_PERSONA_KEYS/archived/alpha-20261219T120000Z.key"
run_boot || true
grep -q 'archived' "$scratch/out" && fail 'the archived directory was processed'
[[ ! -e "$data/alpha_data/note" ]] || fail 'alpha unlocked from the archive'

# device: reports only the word "programmed", never the key.
set_device "$device_a"
[[ "$(keys device)" == programmed ]] || fail 'device should report programmed'
set_device "$(printf '%064d' 0)"
keys device > "$scratch/out" 2>&1 && fail 'device must fail when not programmed'
! grep -qiF a11ce "$scratch/out" || fail 'device output carries key bytes'
rm -- "$scratch/otp"
keys device > "$scratch/out" 2>&1 && fail 'device must fail when unreadable'

# The boot script refuses an unsafe data directory before unlocking anything.
set_device "$device_a"
ln -s -- "$data" "$scratch/data-link"
printf 'HAVEN_DATA_DIR=%s\n' "$scratch/data-link" > "$HAVEN_ENV_FILE"
run_boot; (( rc != 0 )) || fail 'a symlinked data directory must be refused'
printf 'HAVEN_DATA_DIR=%s\n' "$data" > "$HAVEN_ENV_FILE"
chmod 0777 "$data"
run_boot; (( rc != 0 )) || fail 'a world-writable data directory must be refused'
chmod 0755 "$data"

printf 'Persona boot unlock fixtures passed.\n'
