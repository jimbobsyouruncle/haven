#!/usr/bin/env bash
# Restore an archived persona as root (ADR-0009 archive_persona, issue #444).
# The counterpart of persona-archive.sh; the same steps in reverse.
#
#   persona-restore.sh ARCHIVE_NAME   ARCHIVE_NAME is <persona>-<UTC timestamp>,
#                                     a directory of ${HAVEN_DATA_DIR}/persona-archive/
#   persona-restore.sh --list         one tab-separated line per archive: name,
#                                     persona, archived time (UTC), size in bytes,
#                                     encrypted (yes|no). Reads only.
#
# Renames the data directory back (never a copy, so owners and modes, including
# the root-only .secrets directory, are kept), moves an archived key file back
# and unlocks it, moves the declaration back, then runs provision-persona.sh
# PERSONA and --check. The persona comes back disabled. The archive directory is
# removed only after all of that succeeds, so a failure leaves it in place and
# a rerun resumes. It refuses a persona name that is already in use. It prints
# no file contents, and never reads the persona's secrets. The Matrix accounts
# the archive holds are unlocked (matrix-cleanup.py restore, #631), or retried later.
set -euo pipefail
export LC_ALL=C
umask 077

die() { printf 'persona-restore: %s\n' "$*" >&2; exit 1; }
(( $# == 1 )) || die "Usage: persona-restore.sh ARCHIVE_NAME | --list"
arg="$1"
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/persona-reservations.sh
source "$script_dir/lib/persona-reservations.sh"
name_pattern='^([a-z][a-z0-9-]{0,25})-([0-9]{8})T([0-9]{6})Z$'
if [[ "$arg" != --list ]]; then
  [[ "$arg" =~ $name_pattern ]] || die "Use an archive name of the form <persona>-<UTC timestamp>, such as research-20261219T120000Z."
  persona="${BASH_REMATCH[1]}"
  persona_valid_name "$persona" && [[ "$persona" != canvas ]] ||
    die "The archive name does not carry a valid, non-reserved persona name."
fi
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

declarations="${HAVEN_PERSONA_DECLARATIONS:-/etc/haven/personas}"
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

archives="$data/persona-archive"
ledger="$data/.persona-identities"
check_archives() {
  [[ -d "$archives" && ! -L "$archives" && "$(metadata "$archives")" == 0:0:700 ]] ||
    die "$archives must be a root:root 0700 directory."
  require_unmounted "$archives"
  [[ "$(stat -c '%d' -- "$archives")" == "$(stat -c '%d' -- "$data")" ]] ||
    die "$archives must be on the same filesystem as HAVEN_DATA_DIR."
}
# A persona data directory: root:root 0700, no symlink, no mount point.
check_data() {
  [[ -d "$1" && ! -L "$1" && "$(metadata "$1")" == 0:0:700 ]] ||
    die "Unsafe persona data directory: it must be a root:root 0700 directory, not a symlink."
  require_unmounted "$1"
  local entry
  for entry in "$1"/* "$1"/.[!.]*; do
    if [[ -d "$entry" && ! -L "$entry" ]]; then require_unmounted "$entry"; fi
  done
}
# Read the ARCHIVE summary written by persona-archive.sh. Sets key_state.
read_summary() {
  local file="$1" lines
  [[ -f "$file" && ! -L "$file" ]] && trusted "$file" || return 1
  [[ "$(stat -c '%h' -- "$file")" == 1 ]] && (( $(stat -c '%s' -- "$file") <= 4096 )) || return 1
  mapfile -t lines < "$file"
  (( ${#lines[@]} == 4 )) && [[ "${lines[0]}" == "persona=$2" && "${lines[1]}" == "archive=$3" &&
    "${lines[2]}" == identity=* && ( "${lines[3]}" == key=archived || "${lines[3]}" == key=none ) ]] || return 1
  key_state="${lines[3]#key=}"
}

if [[ "$arg" == --list ]]; then
  exists "$archives" || exit 0
  check_archives
  for dir in "$archives"/*; do
    entry="${dir##*/}"
    [[ "$entry" =~ $name_pattern ]] || continue
    listed="${BASH_REMATCH[1]}" day="${BASH_REMATCH[2]}" clock="${BASH_REMATCH[3]}"
    persona_valid_name "$listed" && [[ "$listed" != canvas ]] || continue
    [[ -d "$dir" && ! -L "$dir" && "$(metadata "$dir")" == 0:0:700 ]] || continue
    exists "$dir/.archiving" && continue
    key_state=''
    read_summary "$dir/ARCHIVE" "$listed" "$entry" || continue
    size="$(du -sb -- "$dir")" || continue
    printf '%s\t%s\t%s-%s-%sT%s:%s:%sZ\t%s\t%s\n' "$entry" "$listed" \
      "${day:0:4}" "${day:4:2}" "${day:6:2}" "${clock:0:2}" "${clock:2:2}" "${clock:4:2}" \
      "${size%%$'\t'*}" "$([[ "$key_state" == archived ]] && echo yes || echo no)"
  done
  exit 0
fi

name="$arg"
archive="$archives/$name"
state="$data/${persona}_data"
declaration="$declarations/$persona.env"
step() { printf 'persona %s: %s\n' "$persona" "$*"; }
if [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 && -n "${HAVEN_PERSONA_KEYS:-}" ]]; then
  key_store="$HAVEN_PERSONA_KEYS"
else
  key_store=/etc/haven/persona-keys
fi
local_env=(env -i PATH="$PATH")
if [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 ]]; then
  local_env+=(HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_PERSONA_KEYS="${HAVEN_PERSONA_KEYS:-}")
fi
if [[ ! -d "$declarations" ]] || ! trusted "$declarations"; then
  die "$declarations must be a root-controlled directory."
fi

# One archive operation at a time, shared with persona-archive.sh.
exec {archive_lock}>/run/haven-persona-archive.lock
flock -x -n "$archive_lock" || die "Another persona archive or restore is running."

exists "$archives" || die "There are no archives."
check_archives
[[ -d "$archive" && ! -L "$archive" && "$(metadata "$archive")" == 0:0:700 ]] ||
  die "No usable archive $name: it must be a root:root 0700 directory, not a symlink."
require_unmounted "$archive"
! exists "$archive/.archiving" || die "Archive $name is unfinished. Run persona-archive.sh $persona to finish it."
resuming=''
exists "$archive/.restoring" && resuming=1
if ! exists "$archive/ARCHIVE"; then
  # Only the marker is left: an earlier run finished all but removing it.
  if [[ -n "$resuming" ]] && [[ "$(find "$archive" -mindepth 1 -maxdepth 1 | wc -l)" == 1 ]]; then
    rm -- "$archive/.restoring"
    rmdir -- "$archive"
    step "already restored; removed the empty archive directory"
    exit 0
  fi
  die "Archive $name has no ARCHIVE summary."
fi
key_state=''
read_summary "$archive/ARCHIVE" "$persona" "$name" || die "The ARCHIVE summary of $name is missing or unsafe."
# shellcheck source=scripts/lib/matrix.sh
source "$script_dir/lib/matrix.sh"
if matrix_recorded; then
  matrix_accounts "$script_dir" check >/dev/null ||
    die "The Matrix account record in $(matrix_state_dir) cannot be read safely. Nothing was changed."
fi
for entry in "$archive"/* "$archive"/.[!.]*; do
  exists "$entry" || continue
  case "${entry##*/}" in
    ARCHIVE|.restoring|"${persona}_data"|"$persona.env") ;;
    *) die "Unexpected entry in archive $name. Review it." ;;
  esac
done
archived_state="$archive/${persona}_data"
archived_declaration="$archive/$persona.env"
archived_key="$key_store/archived/$name.key"

# Each piece is either still in the archive, already back (a resumed run) or,
# for the data directory and the key, absent. Both places holding a piece, or a
# name already in use without a restore under way, is a refusal.
for piece in "$state:$archived_state" "$declaration:$archived_declaration" \
  "$key_store/$persona.key:$archived_key"; do
  there="${piece%%:*}" here="${piece#*:}"
  if exists "$there" && [[ -z "$resuming" ]]; then die "Persona name $persona is already in use ($there exists)."; fi
  if exists "$there" && exists "$here"; then die "Both $there and its archived copy exist. Review them."; fi
done
if exists "$archived_state"; then check_data "$archived_state"; fi
if exists "$state"; then check_data "$state"; fi
if exists "$archived_declaration"; then
  source_declaration="$archived_declaration"
elif exists "$declaration"; then
  source_declaration="$declaration"
else
  die "The archive has no declaration."
fi
[[ -f "$source_declaration" ]] && trusted "$source_declaration" &&
  [[ "$(stat -c '%h' -- "$source_declaration")" == 1 &&
     "$(head -n 1 -- "$source_declaration")" == "PERSONA_ID=$persona" ]] ||
  die "The declaration must be a root-controlled regular file matching its PERSONA_ID."
identity="$("$script_dir/provision-persona.sh" --declaration --check < "$source_declaration")" ||
  die "The archived declaration is invalid."
[[ "$identity" == "persona=$persona disabled" ]] ||
  die "The archived declaration is not disabled. Restore only brings a persona back disabled."
if [[ "$key_state" == archived ]] && ! exists "$archived_key" && ! exists "$key_store/$persona.key"; then
  die "The archive records an encryption key, but no archived key file exists."
fi
if exists "$archived_state" || exists "$state"; then
  # The reservation gives the files' owner back to the same IDs.
  reserved=''
  if [[ -f "$ledger" && ! -L "$ledger" && "$(stat -c '%u:%g:%a:%h' -- "$ledger")" == 0:0:600:1 ]] &&
     persona_validate_reservations "$ledger"; then
    reserved="$(awk -F: -v n="$persona" '$1 == n' "$ledger")"
  fi
  [[ -n "$reserved" ]] ||
    die "No verified UID/GID reservation for $persona in $ledger. Its files would not keep their owner."
fi

[[ -n "$resuming" ]] || { : > "$archive/.restoring"; sync -f -- "$archive"; step "restoring from $archive"; }
[[ -z "$resuming" ]] || step "resuming the restore from $archive"

# Hold the data directory lock for the moves, as provisioning does.
exec {data_lock}<"$data"
flock -x "$data_lock"
if exists "$archived_state"; then
  rename "$archived_state" "$state" || die "Could not rename the data directory out of the archive. Nothing was copied."
  sync -f -- "$data"
  step "moved ${persona}_data back"
elif exists "$state"; then
  step "${persona}_data is already back"
else
  step "has no data directory"
fi
if [[ "$key_state" == archived ]]; then
  restored="$("${local_env[@]}" python3 -IB "$script_dir/persona-keys.py" restore "$persona" "$name")" ||
    die "Could not move the persona's encryption key file back."
  [[ "$restored" == key=restored ]] || die "The persona's encryption key file is missing."
  step "encryption key file is back in the key store"
fi
if exists "$archived_declaration"; then
  # The declaration lives outside the data filesystem on most hosts, so copy,
  # verify and remove it, as persona-archive.sh does. It is configuration, not
  # persona data.
  if ! rename "$archived_declaration" "$declaration" 2>/dev/null; then
    rm -f -- "$declarations/.$persona.env.new"
    cp --preserve=mode,ownership,timestamps -T -- "$archived_declaration" "$declarations/.$persona.env.new"
    sync -f -- "$declarations"
    cmp -s -- "$archived_declaration" "$declarations/.$persona.env.new" || die "The declaration copy differs."
    rename "$declarations/.$persona.env.new" "$declaration"
    rm -- "$archived_declaration"
  fi
  sync -f -- "$declarations"
  step "moved the declaration back"
fi
exec {data_lock}<&-

if [[ "$key_state" == archived ]]; then
  # Unlock prints one line per persona; ours must be among the unlocked.
  # Another persona's failure must not block this restore.
  unlocked="$("${local_env[@]}" python3 -IB "$script_dir/persona-keys.py" unlock "$data" || true)"
  grep -qxF "persona $persona: unlocked" <<< "$unlocked" ||
    die "Could not unlock the persona's data. Fix the cause and run the command again."
  step "unlocked"
fi
"$script_dir/provision-persona.sh" "$persona" || die "Provisioning failed. The archive is kept. Run the command again."
"$script_dir/provision-persona.sh" "$persona" --check || die "The provisioning check failed. The archive is kept."
# #695: an archive made by an earlier release may hold a readable file browser
# password. It is replaced and removed now; on failure the next start does it.
python3 -IB "$script_dir/persona-files-account.py" clean "$data" "$persona" ||
  printf 'WARNING: an old file browser password is still stored for %s. It is removed when the persona starts.\n' "$persona" >&2
# Before the archive goes, so that a failure here can be run again.
if matrix_recorded; then
  matrix_accounts "$script_dir" restore "$name" ||
    die "Could not give the persona its Matrix accounts back. The archive is kept. Run the command again."
fi

rm -- "$archive/ARCHIVE" "$archive/.restoring"
rmdir -- "$archive"
sync -f -- "$archives"
# #684: the map of who owns each persona hostname.
[[ ! -f "$script_dir/persona-owner.py" ]] || python3 -IB "$script_dir/persona-owner.py" map ||
  printf 'WARNING: the persona owner map could not be written; it was removed.\n' >&2
step "restored. It is disabled: turn it on in the admin console (Re-enable persona, choose its apps), which starts its apps and writes its routes"
