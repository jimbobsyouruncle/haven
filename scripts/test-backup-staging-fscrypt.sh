#!/usr/bin/env bash
# shellcheck disable=SC2016 # Single quotes keep arguments for the child shells.
# Real fscrypt fixture for the encrypted backup staging directory (#561, ADR-0011
# amendment). Run as root in a disposable environment with e2fsprogs, setpriv
# and python3. A scratch ext4 image with the `encrypt` feature is loop-mounted;
# `nobody` stands in for the haven-backup capture account. Nothing touches
# /etc, Docker, R2 or a backup repository. scripts/test-persona-encryption.sh
# runs this file, so CI needs no extra step.
#
# The second half runs the validation routines (#667) against the same images:
# the real restore.sh, backup.sh --check, helper and key tool, with a stub restic,
# at their real fixed paths inside a private mount namespace. Needs sqlite3 too.
set -Eeuo pipefail
umask 022
trap 'printf "staging fixture failed at line %s: %s\n" "$LINENO" "$BASH_COMMAND" >&2' ERR

(( EUID == 0 )) || { echo 'This fixture needs root to mount a scratch filesystem.' >&2; exit 1; }
for tool in mkfs.ext4 mount setpriv unshare lsattr sqlite3 flock; do
  command -v "$tool" >/dev/null || { echo "Missing $tool." >&2; exit 1; }
done
scripts="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
scratch="$(mktemp -d /tmp/haven-staging-test.XXXXXXXX)"
chmod 0755 "$scratch"
mnt="$scratch/mnt"          # encrypt-capable ext4
plain="$scratch/plain"      # ext4 WITHOUT the encrypt feature
finish() {
  local m
  for m in "$mnt" "$plain"; do
    if mountpoint -q -- "$m"; then umount -- "$m"; fi
  done
  rm -rf -- "${scratch:?}"
}
trap finish EXIT

mkdir "$mnt" "$plain" "$scratch/control" "$scratch/tool"
# The capture account may not be able to enter the checkout, so it gets a copy.
install -m 0755 "$scripts/persona-keys.py" "$scratch/tool/persona-keys.py"
tool="$scratch/tool/persona-keys.py"
truncate -s 64M "$scratch/fs.img" "$scratch/plain.img"
mkfs.ext4 -q -F -b 4096 -O encrypt "$scratch/fs.img"
mkfs.ext4 -q -F -b 4096 "$scratch/plain.img"
mount -o loop -- "$scratch/fs.img" "$mnt"
mount -o loop -- "$scratch/plain.img" "$plain"
for m in "$mnt" "$plain"; do
  rmdir -- "${m:?}/lost+found"
  mkdir -m 0755 "$m/work"
done

work="$mnt/work"
staging="$work/.backup-staging"
control="$scratch/control"
record="$control/staging"
outside="$scratch/outside"
account=nobody
# test-persona-encryption.sh puts a stub id on PATH; use the real one.
account_uid="$(command -p id -u "$account")"
account_gid="$(command -p id -g "$account")"
[[ "$account_uid" =~ ^[0-9]+$ && "$account_gid" =~ ^[0-9]+$ ]] || { echo "Cannot resolve the fixture account." >&2; exit 1; }
chgrp "$account_gid" "$control"
chmod 2750 "$control"
# haven-backup owns /var/lib/haven-backup, so the account can rename and replace entries in it.
chown "$account_uid:$account_gid" "$work"
mkdir -m 0755 "$outside"
printf 'precious\n' > "$outside/keep"

keys() {
  HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_BACKUP_ACCOUNT="$account" python3 -IB "$tool" "$@"
}
# The capture account, as the capture and upload units run it: no capability.
as_account() { setpriv --reuid="$account_uid" --regid="$account_gid" --clear-groups --inh-caps=-all "$@"; }
# Status as the capture account, with no test flag, exactly as backup.sh runs it.
# test-persona-encryption.sh exports the test flag; the real account runs without it.
account_status() { as_account env -u HAVEN_PERSONA_ENCRYPTION_TEST python3 -IB "$tool" staging-status "$staging" "$record"; }
# Independent kernel views, written from <linux/fscrypt.h>, not through persona-keys.py.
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
# Compare, and say what was seen when it differs.
eq() {
  [[ "$1" == "$2" ]] || { printf 'expected [%s] but got [%s] (line %s)\n' "$2" "$1" "${BASH_LINENO[0]}" >&2; exit 1; }
}
recorded_id() { cut -d' ' -f3 "$record"; }
nothing_left() {
  [[ ! -e "$staging" && ! -L "$staging" && ! -e "$record" ]]
}
remount() {
  umount -- "$mnt"
  mount -o loop -- "$scratch/fs.img" "$mnt"
}

marker_name="haven-staging-name-$RANDOM$RANDOM"
marker_text="haven-staging-content-$RANDOM$RANDOM"
control_text="haven-staging-control-$RANDOM$RANDOM"

# --- Create, use as the capture account, destroy ---------------------------------
eq "$(keys staging-create "$staging" "$record")" staging=encrypted
id1="$(recorded_id)"
[[ "$id1" =~ ^[0-9a-f]{32}$ ]]
eq "$(raw_policy "$staging")" "$(expected_policy "$id1")"
eq "$(raw_key_status "$id1" "$mnt")" Present
eq "$(stat -c '%u:%g:%a' "$staging")" "$account_uid:$account_gid:700"
eq "$(stat -c '%u:%a' "$record")" 0:640
eq "$(account_status)" encrypted
# The record holds the public identifier and nothing else.
[[ "$(wc -l < "$record")" == 1 && "$(cat "$record")" == "haven-backup-staging v1 $id1" ]]
# Files staged by the capture account are readable while the key is present.
as_account mkdir "$staging/files"
as_account sh -c 'printf "%s\n" "$1" > "$2"' _ "$marker_text" "$staging/files/$marker_name"
eq "$(as_account cat "$staging/files/$marker_name")" "$marker_text"
eq "$(cat "$staging/files/$marker_name")" "$marker_text"
printf '%s\n' "$control_text" > "$work/control-plain"
destroy_out="$(keys staging-destroy "$staging" "$record" 2>&1)"
[[ "$destroy_out" == staging=destroyed ]]
[[ "$destroy_out" != *"$id1"* ]]
nothing_left
eq "$(raw_key_status "$id1" "$mnt")" Absent
eq "$(keys staging-destroy "$staging" "$record")" staging=destroyed   # repeatable
remount
# The unmount flushed everything: the image holds the plaintext control, but not the
# destroyed staging data or its name.
grep -aqF "$control_text" "$scratch/fs.img"
for text in "$marker_text" "$marker_name"; do
  if grep -aqF "$text" "$scratch/fs.img"; then
    echo 'Destroyed staging data is readable on disk.' >&2; exit 1
  fi
done

# --- A new key for every run --------------------------------------------------------
keys staging-create "$staging" "$record" >/dev/null
id2="$(recorded_id)"
[[ "$id2" != "$id1" ]]
keys staging-destroy "$staging" "$record" >/dev/null

# --- A failed create leaves nothing -------------------------------------------------
plain_work="$plain/work"
reject 'refused' keys staging-create "$plain_work/.backup-staging" "$record"
[[ ! -e "$plain_work/.backup-staging" && ! -e "$record" ]]
reject 'could not be' keys staging-create "$work/missing/.backup-staging" "$record"
# An existing path is never adopted.
mkdir "$staging"
reject 'could not be created' keys staging-create "$staging" "$record"
rmdir "$staging"
[[ ! -e "$record" ]]

# --- A symlinked or swapped staging path is never followed -------------------------
ln -s "$outside" "$staging"
reject 'could not be created' keys staging-create "$staging" "$record"
[[ "$(account_status || true)" == unverified ]]
keys staging-destroy "$staging" "$record" >/dev/null
[[ ! -L "$staging" && "$(cat "$outside/keep")" == precious ]]
# A symlink inside the tree, and the whole directory swapped for a symlink by the
# capture account, which owns the directory that holds the path.
keys staging-create "$staging" "$record" >/dev/null
id3="$(recorded_id)"
as_account ln -s "$outside" "$staging/link"
as_account mv "$staging" "$work/swapped-away"
as_account ln -s "$outside" "$staging"
[[ "$(account_status || true)" == unverified ]]
keys staging-destroy "$staging" "$record" >/dev/null
eq "$(raw_key_status "$id3" "$mnt")" Absent
[[ "$(cat "$outside/keep")" == precious && ! -L "$staging" ]]
rm -rf -- "${work:?}/swapped-away"
eq "$(ls "$outside")" keep
# Destroy takes the key from the record only. A second staging directory made
# under another key must keep its key when the first is destroyed.
keys staging-create "$staging" "$record" >/dev/null
id4="$(recorded_id)"
mkdir "$work/second"
keys staging-create "$work/second/.backup-staging" "$scratch/second-record" >/dev/null
id_second="$(cut -d' ' -f3 "$scratch/second-record")"
keys staging-destroy "$staging" "$record" >/dev/null
eq "$(raw_key_status "$id4" "$mnt")" Absent
eq "$(raw_key_status "$id_second" "$mnt")" Present
keys staging-destroy "$work/second/.backup-staging" "$scratch/second-record" >/dev/null
rmdir "$work/second"

# --- A mount is never crossed ----------------------------------------------------------
keys staging-create "$staging" "$record" >/dev/null
id5="$(recorded_id)"
if unshare -m --propagation private bash -c '
  set -e
  mount -t tmpfs tmpfs "$1"
  printf "kept\n" > "$1/file"
  if HAVEN_PERSONA_ENCRYPTION_TEST=1 python3 -IB "$2" staging-destroy "$1" "$3" > "$4" 2>&1; then
    echo "destroy crossed a mount point" >&2; exit 1
  fi
  [[ "$(cat "$1/file")" == kept ]]
' _ "$staging" "$tool" "$record" "$scratch/error"; then
  grep -Fq 'mount point' "$scratch/error" || { cat "$scratch/error" >&2; exit 1; }
else
  cat "$scratch/error" >&2; exit 1
fi
# The key was removed anyway (the data is unreadable); the next run finishes the job.
eq "$(raw_key_status "$id5" "$mnt")" Absent
[[ -d "$staging" ]]
keys staging-destroy "$staging" "$record" >/dev/null
nothing_left

# --- Busy files: the removal is retried after the delete ---------------------------------
keys staging-create "$staging" "$record" >/dev/null
id6="$(recorded_id)"
as_account sh -c 'printf "busy\n" > "$1"' _ "$staging/busy"
bash -c "sleep 2" < "$staging/busy" &
holder=$!
keys staging-destroy "$staging" "$record" >/dev/null
wait "$holder"
nothing_left
eq "$(raw_key_status "$id6" "$mnt")" Absent
# A file held open for longer than the retries fails the unit, keeps the record
# and leaves the key to the next run.
keys staging-create "$staging" "$record" >/dev/null
id7="$(recorded_id)"
as_account sh -c 'printf "busy\n" > "$1"' _ "$staging/busy"
bash -c "sleep 9" < "$staging/busy" &
holder=$!
reject 'still in use' keys staging-destroy "$staging" "$record"
[[ -e "$record" && ! -e "$staging" ]]
eq "$(raw_key_status "$id7" "$mnt")" "Incompletely removed"
wait "$holder"
keys staging-destroy "$staging" "$record" >/dev/null
nothing_left
eq "$(raw_key_status "$id7" "$mnt")" Absent

# --- Remount without the key: unreadable, and the next run clears it ----------------------
keys staging-create "$staging" "$record" >/dev/null
id8="$(recorded_id)"
as_account mkdir "$staging/files"
as_account sh -c 'printf "%s\n" "$1" > "$2"' _ "$marker_text" "$staging/files/$marker_name"
remount
for text in "$marker_text" "$marker_name"; do
  if grep -aqF "$text" "$scratch/fs.img"; then
    echo 'Staged data is readable on disk without its key.' >&2; exit 1
  fi
done
eq "$(raw_key_status "$id8" "$mnt")" Absent
[[ "$(account_status || true)" == locked ]]
[[ ! -e "$staging/files" ]]
if as_account cat "$staging/files/$marker_name" 2>/dev/null; then
  echo 'A locked staging directory is readable.' >&2; exit 1
fi
rm -f -- "$record"   # /run is gone after a real reboot
# The leftover is deleted without a key, and a new run starts clean.
eq "$(keys staging-destroy "$staging" "$record")" staging=destroyed
nothing_left
keys staging-create "$staging" "$record" >/dev/null
[[ -z "$(ls -A "$staging")" ]]
eq "$(account_status)" encrypted
keys staging-destroy "$staging" "$record" >/dev/null
nothing_left

printf 'Backup staging fscrypt fixtures passed.\n'

# --- Validation scratch (#667) ----------------------------------------------------------
app="$scratch/app"
mkdir -p "$app/scripts" "$scratch/bin" "$scratch/creds" "$scratch/log" "$scratch/snapshot/databases" "$scratch/snapshot/env"
cp -R "$scripts/lib" "$scripts/persona-keys.py" "$app/scripts/"
cp -R "$scripts/../backup" "$app/"
: > "$app/.env"
scratch_text="haven-validation-content-$RANDOM$RANDOM"
sqlite3 "$scratch/snapshot/databases/webui.db" "create table t(v); insert into t values('$scratch_text');"
printf 'KEY=%s\n' "$scratch_text" > "$scratch/snapshot/env/stack.env"
printf 'RESTIC_REPOSITORY=s3:https://example.invalid/bucket\nAWS_ACCESS_KEY_ID=t\nAWS_SECRET_ACCESS_KEY=t\n' > "$scratch/creds/r2.env"
printf 'pw\n' > "$scratch/creds/repo-password"
chmod 0400 "$scratch/creds/r2.env" "$scratch/creds/repo-password"
chown -R "$account_uid:$account_gid" "$scratch/creds" "$scratch/log"
cat > "$scratch/bin/restic" <<'STUB'
#!/usr/bin/env bash
# The stub writes the known marker to every place a validation run gives it, then
# signals that it is there and, when asked, waits or fails.
cache=""
if [[ "$1" == --no-cache ]]; then shift; else cache="$RESTIC_CACHE_DIR"; fi
pause() { : > "$FIXTURE/log/ready"; [[ ! -e "$FIXTURE/log/hold" ]] || sleep 60; [[ ! -e "$FIXTURE/log/fail" ]] || exit 1; }
case "$1" in
  ls) printf '{"id":"beef5678ffff","short_id":"beef5678"}\n' ;;
  stats) printf '{"total_size":1000}\n' ;;
  restore)
    while [[ "$1" != --target ]]; do shift; done
    cp -r "$FIXTURE/snapshot/." "$2/"
    cp "$FIXTURE/snapshot/env/stack.env" "$cache/blob"
    cp "$FIXTURE/snapshot/env/stack.env" "$TMPDIR/temporary"
    pause ;;
  check)
    if [[ -n "$cache" ]]; then
      mkdir -p "$cache/restic-check-cache-1"
      cp "$FIXTURE/snapshot/env/stack.env" "$cache/restic-check-cache-1/blob"
      pause
    fi ;;
esac
exit 0
STUB
printf '#!/usr/bin/env bash\necho inactive\n' > "$scratch/bin/systemctl"
# The test-restore size guard wants 1 GiB free; the scratch image is 64 MiB.
printf '#!/usr/bin/env bash\nprintf "Avail\\n50000000000\\n"\n' > "$scratch/bin/df"
chmod 0755 "$scratch/bin/restic" "$scratch/bin/systemctl" "$scratch/bin/df"
chmod -R a+rX "$app" "$scratch/snapshot"

cat > "$scratch/validation.sh" <<'INNER'
set -Eeuo pipefail
trap 'printf "validation fixture failed at line %s: %s\n" "$LINENO" "$BASH_COMMAND" >&2; cat "$FIXTURE/log/out" >&2 || true' ERR
# The real fixed paths, private to this mount namespace.
mount -t tmpfs tmpfs /run
mount -t tmpfs tmpfs /var/lib
mkdir -m 2750 /run/haven-backup-control
chgrp "$account_gid" /run/haven-backup-control
chmod 2750 /run/haven-backup-control
mkdir /var/lib/haven-backup
mount --bind "$backing" /var/lib/haven-backup
state=/var/lib/haven-backup
scratch_dir="$state/.validation"
app="$FIXTURE/app"
common=(env -u HAVEN_PERSONA_ENCRYPTION_TEST -u HAVEN_PERSONA_KEYS_TOOL PATH="$FIXTURE/bin:/usr/sbin:/usr/bin:/sbin:/bin"
  FIXTURE="$FIXTURE" HOME="$FIXTURE/log" HAVEN_APP_DIR="$app" HAVEN_ENV_FILE="$app/.env" HAVEN_STACK_ENV_FILE="$app/.env"
  HAVEN_DATA_DIR="$app" HAVEN_LOG_DIR="$FIXTURE/log" HAVEN_WORK_DIR="$state" HAVEN_BACKUP_MODE=system
  CREDENTIALS_DIRECTORY="$FIXTURE/creds" BACKUP_LOG="$FIXTURE/log/backup.log" RESTIC_CACHE_DIR="$state/persistent-cache")
# Root's steps. The test flag only swaps the backup account for the fixture one.
_root() { "${common[@]}" HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_BACKUP_ACCOUNT=nobody "$@"; }
# The routine as its unit runs it: the backup account, no capability.
_routine() { setpriv --reuid="$account_uid" --regid="$account_gid" --clear-groups --inh-caps=-all "${common[@]}" "$@"; }
_helper() { _root INVOCATION_ID=f1 bash "$app/backup/backup-staging.sh" "$@" > "$FIXTURE/log/helper" 2>&1; }
_key_status() {
  python3 -IB -c '
import fcntl, os, struct, sys
fd = os.open(sys.argv[2], os.O_RDONLY | os.O_DIRECTORY)
b = bytearray(struct.pack("=II", 2, 0) + bytes.fromhex(sys.argv[1]) + bytes(104))
fcntl.ioctl(fd, 0xC080661A, b)
print(struct.unpack_from("=I", b, 64)[0])' "$1" "$state"
}
_key_of() { cut -d' ' -f3 "/run/haven-backup-control/$1"; }
_on_disk() { sync -f "$state"; grep -aqF "$scratch_text" "$image"; }
_ready() { for _ in $(seq 1 100); do [[ -e "$FIXTURE/log/ready" ]] && return 0; sleep 0.1; done; return 1; }
_erased() { # <key id>
  [[ "$(_key_status "$1")" == 1 && ! -e "$scratch_dir" && ! -e /run/haven-backup-control/validation ]]
  if _on_disk; then echo 'Validation plaintext is readable on disk.' >&2; return 1; fi
}
_listing() { find "$state" -mindepth 1 ! -name restore-test-result ! -name restore-test.lock -printf '%P %s\n' | sort; }
if [[ "$mode" == plain ]]; then
  # No encrypt feature: nothing restored, fixed reason; the check runs, no cache.
  before="$(_listing)"
  _helper prepare-scratch restore-test
  if _routine HAVEN_VALIDATION_RUN=restore-test INVOCATION_ID=f1 bash "$app/backup/restore.sh" --scheduled > "$FIXTURE/log/out" 2>&1; then exit 1; fi
  grep -q 'status=failed reason=scratch_not_encrypted$' "$state/restore-test-result"
  if _root bash "$app/backup/restore.sh" --test > "$FIXTURE/log/out" 2>&1; then exit 1; fi
  _helper prepare-scratch check
  _routine HAVEN_VALIDATION_RUN=check INVOCATION_ID=f1 bash "$app/backup/backup.sh" --check > "$FIXTURE/log/out" 2>&1
  grep -q 'scratch_encrypted=no' "$FIXTURE/log/out"
  _helper destroy-scratch check
  [[ "$before" == "$(_listing)" && ! -e "$scratch_dir" ]]
  exit 0
fi

mkdir -p "$state/persistent-cache"
printf 'kept\n' > "$state/persistent-cache/sentinel"
chown -R "$account_uid:$account_gid" "$state/persistent-cache"
before="$(_listing)"
# Each routine, as its unit runs it: success, failure, TERM and a hard kill.
for kind in restore-test check; do
  if [[ "$kind" == check ]]; then run=(bash "$app/backup/backup.sh" --check); inside="$scratch_dir/cache/restic-check-cache-1/blob"
  else run=(bash "$app/backup/restore.sh" --scheduled); inside="$scratch_dir/cache/blob"; fi
  for outcome in success failure term kill; do
    rm -f "$FIXTURE/log/ready" "$FIXTURE/log/hold" "$FIXTURE/log/fail"
    [[ "$outcome" != failure ]] || : > "$FIXTURE/log/fail"
    [[ "$outcome" != term && "$outcome" != kill ]] || : > "$FIXTURE/log/hold"
    _helper prepare-scratch "$kind"
    id="$(_key_of validation)"
    [[ "$(_key_status "$id")" == 2 ]]
    setsid setpriv --reuid="$account_uid" --regid="$account_gid" --clear-groups --inh-caps=-all \
      "${common[@]}" HAVEN_VALIDATION_RUN="$kind" INVOCATION_ID=f1 "${run[@]}" > "$FIXTURE/log/out" 2>&1 &
    pid=$!
    _ready
    rc=0
    if [[ "$outcome" == term || "$outcome" == kill ]]; then
      grep -qF "$scratch_text" "$inside"   # readable during the run, under its key
      [[ "$outcome" != term ]] || kill -TERM -- "-$pid"
      [[ "$outcome" != kill ]] || kill -KILL -- "-$pid"
    fi
    wait "$pid" || rc=$?
    if [[ "$outcome" == success ]]; then (( rc == 0 )); else (( rc != 0 )); fi
    _helper destroy-scratch "$kind"
    grep -q 'scratch_encrypted=yes scratch_erased=yes' "$FIXTURE/log/helper"
    _erased "$id"
  done
done
rm -f "$FIXTURE/log/ready" "$FIXTURE/log/hold" "$FIXTURE/log/fail"
[[ "$before" == "$(_listing)" ]]   # nothing outside the scratch, caches unchanged

# By hand, as root: the directory is root's alone and gone afterwards.
: > "$FIXTURE/log/hold"
setsid "${common[@]}" HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_BACKUP_ACCOUNT=nobody \
  bash "$app/backup/restore.sh" --test > "$FIXTURE/log/out" 2>&1 &
pid=$!
_ready
id="$(_key_of validation)"
[[ "$(stat -c '%u:%a' "$scratch_dir")" == 0:700 ]]
grep -qF "$scratch_text" "$scratch_dir/cache/blob"
if _root bash "$app/backup/restore.sh" --test > "$FIXTURE/log/second" 2>&1; then exit 1; fi
grep -q busy "$FIXTURE/log/second"
kill -TERM -- "-$pid"
wait "$pid" || true
_erased "$id"
rm -f "$FIXTURE/log/hold" "$FIXTURE/log/ready"

# Staging and scratch never touch each other's key.
_root python3 -IB "$app/scripts/persona-keys.py" staging-create "$state/.backup-staging" /run/haven-backup-control/staging >/dev/null
_helper prepare-scratch check
sid="$(_key_of staging)"; vid="$(_key_of validation)"
if _root python3 -IB "$app/scripts/persona-keys.py" staging-destroy "$scratch_dir" /run/haven-backup-control/staging >/dev/null 2>&1; then exit 1; fi
_helper destroy-scratch check
[[ "$(_key_status "$vid")" == 1 && "$(_key_status "$sid")" == 2 && -d "$state/.backup-staging" ]]
_helper prepare-scratch check
vid="$(_key_of validation)"
_root bash "$app/backup/backup-staging.sh" destroy > "$FIXTURE/log/helper" 2>&1
[[ "$(_key_status "$sid")" == 1 && "$(_key_status "$vid")" == 2 && -d "$scratch_dir" ]]
_helper destroy-scratch check

# Left for the outer script: a run that lost power, its copy never destroyed.
: > "$FIXTURE/log/hold"
_helper prepare-scratch restore-test
setsid setpriv --reuid="$account_uid" --regid="$account_gid" --clear-groups --inh-caps=-all \
  "${common[@]}" HAVEN_VALIDATION_RUN=restore-test INVOCATION_ID=f1 bash "$app/backup/restore.sh" --scheduled > "$FIXTURE/log/out" 2>&1 &
pid=$!
_ready
kill -KILL -- "-$pid"
wait "$pid" || true
INNER

_validation() { # <mode> <backing directory> <image>
  env FIXTURE="$scratch" mode="$1" backing="$2" image="$3" scratch_text="$scratch_text" \
    account_uid="$account_uid" account_gid="$account_gid" \
    unshare -m --propagation private bash "$scratch/validation.sh"
}
mkdir "$work/validation" "$plain/work/validation"
chown "$account_uid:$account_gid" "$work/validation" "$plain/work/validation"
_validation plain "$plain/work/validation" "$scratch/plain.img"
_validation encrypted "$work/validation" "$scratch/fs.img"
# A remount drops the key: the leftover is unreadable and the next run clears it.
remount
if grep -aqF "$scratch_text" "$scratch/fs.img"; then
  echo 'Validation plaintext is readable on disk without its key.' >&2; exit 1
fi
[[ -d "$work/validation/.validation" && ! -e "$work/validation/.validation/cache" ]]
# The real id again, not the stub test-persona-encryption.sh puts on PATH.
PATH=/usr/sbin:/usr/bin:/sbin:/bin HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_BACKUP_ACCOUNT=nobody HAVEN_APP_DIR="$app" HAVEN_ENV_FILE="$app/.env" \
  HAVEN_VALIDATION_DIR="$work/validation/.validation" HAVEN_BACKUP_CONTROL_DIR="$control" \
  bash "$app/backup/backup-staging.sh" destroy-scratch manual
[[ ! -e "$work/validation/.validation" ]]

printf 'Validation scratch fscrypt fixtures passed.\n'
