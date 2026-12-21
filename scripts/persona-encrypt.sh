#!/usr/bin/env bash
# Encrypt one existing persona in place as root (ADR-0011 migration, issue #417).
#
#   persona-encrypt.sh PERSONA
#   persona-encrypt.sh PERSONA --remove-plaintext
#
# Opt-in and one persona at a time. Refuses unless the host marker
# /etc/haven/persona-encryption exists. It stops the persona's apps, creates
# <persona>_data.encrypting beside the data directory with its own new key,
# copies the tree with owners, modes (including the root-only .secrets
# directory) and timestamps kept, without following symlinks or crossing mount
# points, compares the two trees, then renames the plaintext directory to
# <persona>_data.plaintext and the staging directory into place. It then runs
# the provisioning check and reconciles the persona's apps.
#
# Migration never deletes the plaintext directory: it prints the owner command
# to do that. The separate --remove-plaintext form (issue #490, also run by the
# admin console) deletes exactly <persona>_data.plaintext, and only when the
# persona's data directory is encrypted with its key present, the provisioning
# check passes, and the plaintext path is a real directory on the data
# filesystem (no symlink, mount point or nested mount). Every delete is a
# secure delete (#505): no device file or file hard-linked from outside, then
# shred -n 1 -z -u on regular files, rm of the tree, sync and fstrim. That is not
# a crypto-erase: data written before the migration may survive in flash cells. A failure before the renames removes only the staging directory and its
# new key, so a rerun starts clean. A failure after them keeps both directories
# and a rerun repeats the check and the reconcile. It prints no file contents,
# secrets or key material.
set -euo pipefail
export LC_ALL=C
umask 077

die() { printf 'persona-encrypt: %s\n' "$*" >&2; exit 1; }
remove_plaintext=0
case "$#:${2:-}" in
  1:) ;;
  2:--remove-plaintext) remove_plaintext=1 ;;
  *) die "Usage: persona-encrypt.sh PERSONA [--remove-plaintext]" ;;
esac
persona="$1"
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/persona-reservations.sh
source "$script_dir/lib/persona-reservations.sh"
persona_valid_name "$persona" && [[ "$persona" != canvas ]] ||
  die "Use a non-reserved lowercase persona name (Canvas is not migrated here)."
(( EUID == 0 )) || die "Run as root."

exists() { [[ -e "$1" || -L "$1" ]]; }
metadata() { stat -c '%u:%g:%a' -- "$1"; }
trusted() {
  [[ ! -L "$1" && "$(stat -c '%u' -- "$1")" == 0 ]] &&
    (( (8#$(stat -c '%a' -- "$1") & 022) == 0 ))
}
require_unmounted() {
  local result=0
  mountpoint -q -- "$1" || result=$?
  (( result == 32 )) || die "$1 is a mount point or could not be inspected."
}
# rename(2) only: a move across filesystems fails instead of copying.
rename() { python3 -IBc 'import os, sys; os.rename(sys.argv[1], sys.argv[2])' "$1" "$2"; }
step() { printf 'persona %s: %s\n' "$persona" "$*"; }
keys() { python3 -IB "$script_dir/persona-keys.py" "$@"; }

# The host marker, as provision-persona.sh reads it. Only the test fixtures may
# relocate it, and only with the test flag.
marker=/etc/haven/persona-encryption
if [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 && -n "${HAVEN_PERSONA_ENCRYPTION:-}" ]]; then
  marker="$HAVEN_PERSONA_ENCRYPTION"
fi
# Removing a leftover needs the encrypted state, not the marker.
if (( ! remove_plaintext )); then
  [[ -f "$marker" && ! -L "$marker" && "$(stat -c '%u' -- "$marker")" == 0 ]] ||
    die "Encryption is not enabled on this host: the root-owned marker $marker does not exist."
fi

# shellcheck source=scripts/lib/haven-env.sh
source "$script_dir/lib/haven-env.sh"
data="$HAVEN_DATA_DIR"
[[ "$data" != / && "$_HAVEN_DATA_DIR_RAW" == "$data" ]] || die "HAVEN_DATA_DIR resolves through a symlink."
path="$data"
while [[ "$path" != / ]]; do
  [[ -d "$path" && ! -L "$path" ]] || die "HAVEN_DATA_DIR must be a directory path without symlinks."
  read -r owner mode < <(stat -c '%u %a' -- "$path")
  if [[ "$owner" != 0 ]] || (( (8#$mode & 022) != 0 && (8#$mode & 01000) == 0 )); then
    die "HAVEN_DATA_DIR and its ancestors must be controlled by root."
  fi
  path="$(dirname -- "$path")"
done
trusted "$data" || die "HAVEN_DATA_DIR must be writable only by root."

state="$data/${persona}_data"
stage="$data/${persona}_data.encrypting"
aside="$data/${persona}_data.plaintext"
declarations="${HAVEN_PERSONA_DECLARATIONS:-/etc/haven/personas}"
declaration="$declarations/$persona.env"
{ [[ -d "$declarations" ]] && trusted "$declarations"; } ||
  die "$declarations must be a root-controlled directory."
[[ -f "$declaration" ]] && trusted "$declaration" && [[ "$(stat -c '%h' -- "$declaration")" == 1 &&
   "$(head -n 1 -- "$declaration")" == "PERSONA_ID=$persona" ]] ||
  die "The persona has no root-controlled declaration $declaration matching its PERSONA_ID."

# The same lock as the admin agent and deployment: no apply runs during the copy.
# The admin agent already holds it and hands the descriptor down in
# HAVEN_APPLY_LOCK_FD. The descriptor must be that very lock file, and locking it
# again from this process succeeds only if nobody else holds it.
lock_file=/run/haven-persona-apply.lock
if [[ -n "${HAVEN_APPLY_LOCK_FD:-}" ]]; then
  [[ "$HAVEN_APPLY_LOCK_FD" =~ ^([3-9]|[1-9][0-9]{1,3})$ && "/proc/self/fd/$HAVEN_APPLY_LOCK_FD" -ef "$lock_file" ]] ||
    die "HAVEN_APPLY_LOCK_FD is not the persona apply lock."
  flock -x -n "$HAVEN_APPLY_LOCK_FD" || die "A persona apply is running. Try again when it finishes."
else
  exec {apply_lock}>"$lock_file"
  flock -x -n "$apply_lock" || die "A persona apply is running. Try again when it finishes."
fi

# A persona data directory: root:root 0700, no symlink, no mount point anywhere
# inside, so the copy cannot cross into another filesystem.
check_data() {
  [[ -d "$1" && ! -L "$1" && "$(metadata "$1")" == 0:0:700 ]] ||
    die "Unsafe persona data directory: it must be a root:root 0700 directory, not a symlink."
  require_unmounted "$1"
  [[ "$(find "$1" -printf '%D\n' | sort -u | wc -l)" == 1 &&
     "$(stat -c '%d' -- "$1")" == "$(stat -c '%d' -- "$data")" ]] ||
    die "Persona data holds a mount point or another filesystem."
}
# Remove only the staging directory and the key made for it. The key is
# discarded after the contents are gone, so an interrupted cleanup can still be
# recognised and repeated.
clean_stage() {
  if exists "$stage"; then
    find "$stage" -mindepth 1 -maxdepth 1 -exec rm -rf --one-file-system -- {} +
  fi
  keys discard "$persona" "$data"
  if exists "$stage"; then rmdir -- "$stage"; fi
}
# "unencrypted", "encrypted", "locked", or a refusal for a key file and policy
# that disagree. The result is one word on stdout.
dir_state() {
  local result=0 word
  word="$(keys status "$persona" "$1")" || result=$?
  (( result == 0 || result == 3 )) || die "The persona's key file and data directory policy disagree. Review them before migrating."
  printf '%s\n' "$word"
}
finish() {
  # The apps start only once the data is in place and verified.
  "$script_dir/provision-persona.sh" "$persona" --check ||
    die "The provisioning check failed. Both directories are kept. Run the command again."
  "$script_dir/persona-hermes.sh" reconcile < "$declaration" ||
    die "Reconcile failed. Both directories are kept. Run the command again."
  step "encrypted. Its apps are reconciled."
  printf 'persona %s: the old plaintext directory is intact at %s\n' "$persona" "$aside"
  printf 'persona %s: plaintext written before this migration may still survive in flash cells. This command did not crypto-erase it.\n' "$persona"
  printf 'persona %s: after confirming the persona works, remove the plaintext copy (overwrite, remove, fstrim) as root with:\n  sudo %q %q --remove-plaintext\n' "$persona" "$script_dir/persona-encrypt.sh" "$persona"
}

stage_ours() {
  # A staging directory this command made: no symlink, root:root 0700, and its
  # policy matches the persona's key file.
  [[ -d "$stage" && ! -L "$stage" && "$(metadata "$stage")" == 0:0:700 ]] || return 1
  local word='' result=0
  word="$(keys status "$persona" "$stage" 2>/dev/null)" || result=$?
  if (( result == 0 )) && [[ "$word" == unencrypted ]]; then
    # Interrupted right after mkdir: an empty directory and no key yet.
    [[ -z "$(find "$stage" -mindepth 1 -print -quit)" ]]
    return
  fi
  (( result == 0 || result == 3 )) && [[ "$word" == encrypted || "$word" == locked ]]
}

if (( remove_plaintext )); then
  # Delete exactly "$aside", a path built from the validated name and the
  # root-controlled data directory. Every refusal leaves it untouched.
  exists "$aside" || die "Persona $persona has no plaintext copy to remove."
  [[ ! -L "$aside" ]] || die "$aside is a symlink. Review it and remove it yourself."
  [[ -d "$aside" ]] || die "$aside is not a directory. Review it and remove it yourself."
  check_data "$aside"
  exists "$state" || die "Persona $persona has no data directory: the plaintext copy is the only one."
  check_data "$state"
  [[ "$(dir_state "$state")" == encrypted ]] ||
    die "Persona $persona is not encrypted with its key present. The plaintext copy stays."
  "$script_dir/provision-persona.sh" "$persona" --check ||
    die "The provisioning check failed. The plaintext copy stays."
  # A secure delete, as persona-delete.sh does it (#505): refuse a device file or
  # a file hard-linked from outside before anything is touched, overwrite every
  # regular file once, remove the tree, sync, then fstrim. Symlinks, sockets and
  # FIFOs are unlinked, never followed (shred gets regular files only).
  [[ -z "$(find -P "$aside" \( -type b -o -type c \) -print -quit)" ]] ||
    die "The plaintext copy holds a device file. It stays."
  [[ -z "$(find -P "$aside" -type f -links +1 -printf '%i %n\n' | sort | uniq -c |
    awk '$1 != $3 { print; exit }')" ]] ||
    die "The plaintext copy holds a file hard-linked from outside it. It stays."
  mount="$(findmnt -n -o TARGET -T "$data")" || die "Could not find the data filesystem for fstrim. The plaintext copy stays."
  step "overwriting and removing the plaintext copy"
  find -P "$aside" -xdev -type f -print0 | xargs -0 -r shred -n 1 -z -u --
  rm -r --one-file-system -- "$aside"
  ! exists "$aside" || die "Could not remove all of $aside. Run the command again."
  sync -f -- "$data"
  fstrim -- "$mount" || die "The plaintext copy was removed, but fstrim failed. Run fstrim on the data filesystem."
  step "plaintext copy overwritten, removed and trimmed. On flash storage this is not a guarantee: only a crypto-erase is, and this data was written before the migration."
  exit 0
fi

if exists "$stage" && exists "$state"; then
  # A staging directory beside a data directory: left by an earlier run that
  # failed or was killed before the renames. Only ours is removed, never the
  # data directory.
  stage_ours || die "$stage exists and is not a staging directory of this command. Review it and remove it yourself."
  [[ ! "$(lsattr -d -- "$state")" =~ ^[^[:space:]]*E ]] ||
    die "$stage exists beside an encrypted ${persona}_data. Review it."
  step "removing the staging directory left by an earlier failed run"
  clean_stage
fi
state_word=''
if exists "$state"; then
  check_data "$state"
  state_word="$(dir_state "$state")"
fi
if [[ "$state_word" == encrypted || "$state_word" == locked ]]; then
  # Already migrated: a rerun after a failed check or reconcile.
  exists "$aside" ||
    die "${persona}_data is already encrypted. Nothing to migrate."
  if [[ "$state_word" == locked ]]; then
    unlocked="$(keys unlock "$data" || true)"
    grep -qxF "persona $persona: unlocked" <<< "$unlocked" ||
      die "Could not unlock the persona's data."
  fi
  step "already migrated; repeating the check"
  finish
  exit 0
fi

if ! exists "$state"; then
  # Interrupted between the two renames: the plaintext is aside, the staging
  # directory is complete. Finish the second rename.
  if ! { exists "$aside" && stage_ours; }; then die "Persona ${persona} has no data directory to migrate."; fi
  check_data "$aside"
  step "resuming: moving the staged encrypted directory into place"
  rename "$stage" "$state"
  sync -f -- "$data"
  if [[ "$(dir_state "$state")" == locked ]]; then
    unlocked="$(keys unlock "$data" || true)"
    grep -qxF "persona $persona: unlocked" <<< "$unlocked" ||
      die "Could not unlock the persona's data."
  fi
  finish
  exit 0
fi

# A fresh migration of a plaintext directory.
exists "$aside" && die "$aside already exists. Review it, then remove it yourself, before migrating again."
# Stop the persona's apps, then require that none is left.
step "stopping its apps"
"$script_dir/persona-hermes.sh" down < "$declaration" || die "Could not stop the persona's apps."
running="$(docker --host unix:///var/run/docker.sock ps --all --quiet \
  --filter "label=com.docker.compose.project=haven-persona-$persona")" ||
  die "Could not list the persona's containers."
[[ -z "$running" ]] || die "The persona still has containers. Stop them, then run the command again."

need="$(du -sx --block-size=1 -- "$state" | cut -f1)"
have="$(df --output=avail --block-size=1 -- "$data" | tail -n 1 | tr -d ' ')"
(( have > need + need / 10 + 16777216 )) || die "Not enough free space on the data filesystem for a second copy."

migrated=''
cleanup() {
  if [[ -n "$migrated" ]]; then return; fi
  if exists "$stage"; then clean_stage || printf 'persona-encrypt: could not remove %s. Run the command again.\n' "$stage" >&2; fi
  printf 'persona-encrypt: nothing was replaced. The persona'"'"'s apps are stopped; run persona-hermes.sh reconcile < %s to start them.\n' "$declaration" >&2
}
trap cleanup EXIT
mkdir -m 0700 -- "$stage"
keys create "$persona" "$stage" >/dev/null
step "copying into the encrypted directory"
cp -a --one-file-system -- "$state/." "$stage/" || die "The copy failed. Nothing was replaced."
sync -f -- "$stage"
python3 -IB - "$state" "$stage" <<'PY' || die "The copy differs from the original. Nothing was replaced."
import filecmp, os, stat, sys

old, new = sys.argv[1:3]
bad = []

def entries(root):
    found = {}
    for here, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            full = os.path.join(here, name)
            found[os.path.relpath(full, root)] = full
    return found

a, b = entries(old), entries(new)
for rel in sorted(set(a) ^ set(b)):
    bad.append(rel)
for rel in sorted(set(a) & set(b)):
    x, y = os.lstat(a[rel]), os.lstat(b[rel])
    same = (stat.S_IFMT(x.st_mode) == stat.S_IFMT(y.st_mode) and x.st_uid == y.st_uid
            and x.st_gid == y.st_gid and stat.S_IMODE(x.st_mode) == stat.S_IMODE(y.st_mode)
            and x.st_mtime_ns == y.st_mtime_ns)
    if same and stat.S_ISREG(x.st_mode):
        same = x.st_size == y.st_size and filecmp.cmp(a[rel], b[rel], shallow=False)
    elif same and stat.S_ISLNK(x.st_mode):
        same = os.readlink(a[rel]) == os.readlink(b[rel])
    if not same:
        bad.append(rel)
if bad:
    print(f'{len(bad)} entries differ, first: {bad[0]}', file=sys.stderr)
    sys.exit(1)
PY
step "copy verified"

exec {data_lock}<"$data"
flock -x "$data_lock"
rename "$state" "$aside"
sync -f -- "$data"
if ! rename "$stage" "$state"; then
  if rename "$aside" "$state"; then
    die "Could not move the encrypted directory into place. The plaintext is back where it was."
  fi
  migrated=1 # Keep the staged copy: a rerun finishes the second rename.
  die "Could not move either directory. Both are kept; run the command again."
fi
sync -f -- "$data"
migrated=1
exec {data_lock}<&-
step "swapped; the plaintext directory is kept as $aside"
finish
