#!/usr/bin/env bash
# Delete a persona's archive as root (ADR-0009 delete_persona, issue #410).
#
#   persona-delete.sh --archive NAME   NAME is <persona>-<UTC timestamp>
#   persona-delete.sh --persona PERSONA
#
# The --persona form first runs persona-archive.sh (which refuses an enabled
# persona and moves data without copying it), then deletes the archive it just
# made. If the archive step fails, nothing is deleted. The target is always a
# direct child of ${HAVEN_DATA_DIR}/persona-archive/. Every check runs before
# anything is touched: no device file, hard link to a file outside the archive,
# mount point or other filesystem anywhere in the tree, and no .archiving
# marker. Symlinks, sockets and FIFOs are unlinked, never followed.
#
# Every delete is a secure delete (#505); there is no plain mode and no flag.
# An encrypted archive (key file or fscrypt policy) is crypto-erased by
# persona-keys.py erase-archive (ADR-0011 "Delete"). An unencrypted archive
# has every regular file overwritten once (shred -n 1 -z -u), the tree removed,
# synced and fstrim run; on flash that is not a guarantee, only crypto-erase
# is. The script deletes no backup and reads no restic or R2 credential. Afterwards it checks
# that no container of the persona or its log is left.
# Matrix (#631): the archive's accounts are queued for cleanup before anything is
# deleted, and tried after. The delete does not wait for the server: the result says
# "server cleanup: done" or "server cleanup: pending" (the cleanup timer goes on).
set -euo pipefail
export LC_ALL=C
umask 077

die() { printf 'persona-delete: %s\n' "$*" >&2; exit 1; }
usage() { die "Usage: persona-delete.sh (--archive ARCHIVE_NAME | --persona PERSONA)"; }
(( $# == 2 )) || usage
mode_flag="$1" subject="$2"
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/persona-reservations.sh
source "$script_dir/lib/persona-reservations.sh"
name_pattern='^([a-z][a-z0-9-]{0,25})-([0-9]{8})T([0-9]{6})Z$'
case "$mode_flag" in
  --archive)
    [[ "$subject" =~ $name_pattern ]] || die "Use an archive name of the form <persona>-<UTC timestamp>."
    persona="${BASH_REMATCH[1]}" name="$subject" ;;
  --persona) persona="$subject" name='' ;;
  *) usage ;;
esac
persona_valid_name "$persona" && [[ "$persona" != canvas ]] ||
  die "Use a non-reserved lowercase persona name other than canvas."
(( EUID == 0 )) || die "Run as root."
step() { printf 'persona-delete %s: %s\n' "$persona" "$*"; }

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

# shellcheck source=scripts/lib/haven-env.sh
source "$script_dir/lib/haven-env.sh"
# shellcheck source=scripts/lib/userns-base.sh
source "$script_dir/lib/userns-base.sh"
userns_base="$(haven_userns_base)" || die "HAVEN_USERNS_BASE is not a valid mapped-ID offset."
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

archives="$data/persona-archive"
project="haven-persona-$persona"
docker_cli=(docker --host unix:///var/run/docker.sock)
local_env=(env -i PATH="$PATH")
if [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 ]]; then
  local_env+=(HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_PERSONA_KEYS="${HAVEN_PERSONA_KEYS:-}")
fi

exec {delete_lock}>/run/haven-persona-delete.lock
flock -x -n "$delete_lock" || die "Another persona delete is running."

# The persona's container IDs, read before the archive step removes them, so
# the check at the end can prove their logs are gone too.
container_ids() {
  local ids id
  ids="$("${docker_cli[@]}" ps --all --no-trunc --filter "label=com.docker.compose.project=$project" \
    --format '{{.ID}}')" || die "Could not list the persona's containers."
  while read -r id; do
    [[ -z "$id" ]] && continue
    [[ "$id" =~ ^[0-9a-f]{64}$ ]] || die "Unexpected container listing."
    printf '%s\n' "$id"
  done <<< "$ids"
}
before_ids="$(container_ids)"

if [[ -z "$name" ]]; then
  output="$("$script_dir/persona-archive.sh" "$persona")" || die "The archive step failed. Nothing was deleted."
  # Only the archive this run made: "persona NAME: archived in PATH" as the last step line.
  last="$(grep -E '^persona [a-z0-9-]+: (archived in|already archived in) ' <<< "$output" | tail -n 1)" || true
  [[ "$last" == "persona $persona: archived in "* ]] || die "The persona was not archived by this run. Nothing was deleted."
  made="${last#"persona $persona: archived in "}"
  [[ "$made" == "$archives"/* && "${made#"$archives"/}" =~ $name_pattern ]] ||
    die "The persona was not archived by this run. Nothing was deleted."
  name="${made#"$archives"/}"
  [[ "${BASH_REMATCH[1]}" == "$persona" ]] ||
    die "The archive name does not match the persona. Nothing was deleted."
  step "archived as $name"
fi

target="$archives/$name"
[[ -d "$archives" && ! -L "$archives" && "$(metadata "$archives")" == 0:0:700 ]] ||
  die "$archives must be a root:root 0700 directory."
require_unmounted "$archives"
data_dev="$(stat -c '%d' -- "$data")"
[[ "$(stat -c '%d' -- "$archives")" == "$data_dev" ]] ||
  die "$archives must be on the same filesystem as HAVEN_DATA_DIR."
[[ -d "$target" && ! -L "$target" && "$(metadata "$target")" == 0:0:700 ]] ||
  die "No such archive, or it is not a root:root 0700 directory."
[[ "$(realpath -e -- "$target")" == "$archives/$name" && "$(realpath -e -- "$archives")" == "$archives" ]] ||
  die "The archive path resolves outside the archive directory."
require_unmounted "$target"
! exists "$target/.archiving" || die "The archive is still being written. Finish or resume the archive first."

# The whole tree, before anything is touched. Symlinks, sockets and FIFOs are
# normal in persona data (Python venvs, node_modules/.bin, app sockets). They
# are only unlinked, never followed: rm -r, the key tool and shred (regular
# files only) do not follow them, so a symlink cannot reach outside the archive.
[[ -z "$(find -P "$target" \( -type b -o -type c \) -print -quit)" ]] ||
  die "The archive holds a device file. Nothing was deleted."
while IFS= read -r -d '' dir; do require_unmounted "$dir"; done < <(find -P "$target" -type d -print0)
[[ "$(find -P "$target" -printf '%D\n' | sort -u)" == "$data_dev" ]] ||
  die "The archive crosses a filesystem boundary. Nothing was deleted."
# A hard link is allowed only when every name of that file is inside the
# archive, so shred can never overwrite a file that lives on elsewhere.
# Columns: names found in the archive, inode, link count.
[[ -z "$(find -P "$target" -type f -links +1 -printf '%i %n\n' | sort | uniq -c |
  awk '$1 != $3 { print; exit }')" ]] ||
  die "The archive holds a file hard-linked from outside it. Nothing was deleted."

# shellcheck source=scripts/lib/matrix.sh
source "$script_dir/lib/matrix.sh"
# Recorded before the data is gone, so an interrupted delete forgets no account.
queued=''
if matrix_recorded; then
  queued="$(matrix_accounts "$script_dir" delete "$name")" ||
    die "Could not record the server cleanup of the persona's Matrix accounts. Nothing was deleted."
fi

# Encrypted: crypto-erase (key removed first, then the ciphertext tree, then fstrim).
erase=none
rc=0
erased="$("${local_env[@]}" python3 -IB "$script_dir/persona-keys.py" erase-archive "$name" "$target/${persona}_data")" || rc=$?
case "$rc" in
  0) erase=crypto; step "crypto-erase: ${erased#persona="$name" }" ;;
  4) erase=none ;; # unencrypted
  *) die "Crypto-erase failed (status $rc). Nothing else was deleted." ;;
esac
! exists "$target/${persona}_data" || [[ "$erase" == none ]] ||
  die "The data directory is still present after crypto-erase."

if [[ "$erase" == none ]]; then
  erase=shred
  # Files only: -type f, no symlink is followed, -xdev never crosses a mount.
  find -P "$target" -xdev -type f -print0 | xargs -0 -r shred -n 1 -z -u --
fi
rm -r --one-file-system -- "$target"
! exists "$target" || die "The archive is still present."
sync -f -- "$archives"
mount="$(findmnt -n -o TARGET -T "$data")" || die "The archive was deleted, but its filesystem could not be found for fstrim."
fstrim -- "$mount" || die "The archive was deleted, but fstrim failed. Run fstrim on the data filesystem."

# Nothing may remain: no container of the persona, no container log directory.
left="$(container_ids)" || die "The archive was deleted, but the persona's containers could not be checked."
[[ -z "$left" ]] || die "The archive was deleted, but a container of the persona remains."
if [[ -n "$before_ids" ]]; then
  root="$("${docker_cli[@]}" info --format '{{.DockerRootDir}}')" || die "The archive was deleted, but the Docker data directory could not be read to check logs."
  [[ "$root" == /* && "$root" != *..* ]] || die "Unexpected Docker data directory."
  # Under userns-remap container state lives in the <base>.<gid> sub-root. A
  # parent root has no containers/<id>, so the check below would pass falsely.
  if (( userns_base != 0 )); then
    [[ "${root##*/}" =~ ^${userns_base}\.[0-9]+$ ]] || die "Docker data directory is not the remapped sub-root."
  fi
  while read -r id; do
    ! exists "$root/containers/$id" || die "The archive was deleted, but a container log directory remains."
  done <<< "$before_ids"
fi

printf 'persona-delete: deleted archive=%s mode=secure erase=%s\n' "$name" "$erase"
printf 'Backups still hold its data until their retention expires. See persona-apps/GUIDE.md to remove it from backups.\n'
if [[ -n "$queued" ]]; then
  read -ra tokens <<< "$queued"
  matrix_accounts "$script_dir" finish "${tokens[@]}" ||
    printf 'server cleanup: pending (accounts=%s)\n' "${#tokens[@]}"
fi
