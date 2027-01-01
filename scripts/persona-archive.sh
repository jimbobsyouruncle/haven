#!/usr/bin/env bash
# Archive a disabled persona as root (ADR-0009 archive_persona, issue #402).
#
# Moves the persona's data directory and declaration into a new root-only
# directory, ${HAVEN_DATA_DIR}/persona-archive/<persona>-<UTC timestamp>/, and
# its encryption key file, if any, to the key store's archived/ directory.
# The data directory moves with one rename and is never copied. Before that it
# removes the persona's stopped containers, route file, network and firewall
# rules, and afterwards its Unix user and group where provisioning created
# them. A persona's Matrix accounts are locked on the server and marked as the
# archive's (matrix-cleanup.py archive, #631); a server that cannot be reached
# leaves the lock pending and does not stop the archive. It deletes no persona data and keeps the UID/GID reservation, so a
# restore gets the same owner. A rerun after a partial failure resumes the
# same archive. Restore steps: persona-apps/GUIDE.md.
set -euo pipefail
export LC_ALL=C
umask 077

die() { printf 'persona-archive: %s\n' "$*" >&2; exit 1; }
(( $# == 1 )) || die "Usage: persona-archive.sh PERSONA"
persona="$1"
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/persona-reservations.sh
source "$script_dir/lib/persona-reservations.sh"
persona_valid_name "$persona" && [[ "$persona" != canvas ]] ||
  die "Use a non-reserved lowercase persona name other than canvas."
(( EUID == 0 )) || die "Run as root."
step() { printf 'persona %s: %s\n' "$persona" "$*"; }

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
# As provisioning requires: root owns every ancestor, and only sticky ones
# such as /tmp may be writable by others.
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
# shellcheck source=scripts/lib/matrix.sh
source "$script_dir/lib/matrix.sh"
# An unreadable record cannot say which accounts the persona has: change nothing.
if matrix_recorded; then
  matrix_accounts "$script_dir" check >/dev/null ||
    die "The Matrix account record in $(matrix_state_dir) cannot be read safely. Nothing was changed."
fi
if [[ ! -d "$declarations" ]] || ! trusted "$declarations"; then
  die "$declarations must be a root-controlled directory."
fi

declaration="$declarations/$persona.env"
state="$data/${persona}_data"
archives="$data/persona-archive"
route="$data/caddy/persona-files/$persona.caddy"
project="haven-persona-$persona"
account="haven-$persona"
ledger="$data/.persona-identities"
docker_cli=(docker --host unix:///var/run/docker.sock)
local_env=(env -i PATH="$PATH")
if [[ "${HAVEN_PERSONA_ENCRYPTION_TEST:-}" == 1 ]]; then
  local_env+=(HAVEN_PERSONA_ENCRYPTION_TEST=1 HAVEN_PERSONA_KEYS="${HAVEN_PERSONA_KEYS:-}")
fi

# One archive at a time. The admin agent already holds the apply lock.
exec {archive_lock}>/run/haven-persona-archive.lock
flock -x -n "$archive_lock" || die "Another persona archive is running."

check_archives() {
  [[ -d "$archives" && ! -L "$archives" && "$(metadata "$archives")" == 0:0:700 ]] ||
    die "$archives must be a root:root 0700 directory."
  require_unmounted "$archives"
  [[ "$(stat -c '%d' -- "$archives")" == "$(stat -c '%d' -- "$data")" ]] ||
    die "$archives must be on the same filesystem as HAVEN_DATA_DIR."
}
check_state() {
  [[ -d "$state" && ! -L "$state" && "$(metadata "$state")" == 0:0:700 ]] ||
    die "Unsafe persona data directory: it must be a root:root 0700 directory, not a symlink."
  require_unmounted "$state"
  local entry
  for entry in "$state"/* "$state"/.[!.]*; do
    if [[ -d "$entry" && ! -L "$entry" ]]; then require_unmounted "$entry"; fi
  done
}

# Find an unfinished archive of this persona to resume, and earlier ones.
target='' finished=() checked_declaration=''
if exists "$archives"; then
  check_archives
  for dir in "$archives"/*; do
    [[ "${dir##*/}" =~ ^$persona-[0-9]{8}T[0-9]{6}Z$ ]] || continue
    if exists "$dir/.archiving"; then
      [[ -z "$target" ]] || die "More than one unfinished archive of $persona. Review $archives."
      target="$dir"
    else
      finished+=("$dir")
    fi
  done
fi

if exists "$declaration"; then
  [[ -f "$declaration" ]] && trusted "$declaration" && [[ "$(stat -c '%h' -- "$declaration")" == 1 &&
     "$(head -n 1 -- "$declaration")" == "PERSONA_ID=$persona" ]] ||
    die "The declaration must be a root-controlled regular file matching its PERSONA_ID."
  identity="$("$script_dir/provision-persona.sh" --declaration --check < "$declaration")" ||
    die "The declaration is invalid."
  [[ "$identity" == "persona=$persona disabled" ]] ||
    die "Persona $persona is enabled. Disable it first (PERSONA_APPS=)."
  checked_declaration="$(cat -- "$declaration")"
  [[ -z "$target" ]] || ! exists "$target/$persona.env" ||
    die "Both $declaration and the archived declaration exist. Review them."
elif [[ -z "$target" ]]; then
  if ! exists "$state" && (( ${#finished[@]} )); then
    step "already archived in ${finished[-1]}"
    exit 0
  fi
  die "No declaration for persona $persona. Only a declared, disabled persona can be archived."
fi
if exists "$state"; then
  check_state
  [[ -z "$target" ]] || ! exists "$target/${persona}_data" ||
    die "Both $state and the archived data directory exist. Review them."
fi
if [[ -z "$target" ]]; then
  target="$archives/$persona-$(date -u +%Y%m%dT%H%M%SZ)"
  ! exists "$target" || die "The archive directory $target already exists."
fi

listing="$("${docker_cli[@]}" ps --all --filter "label=com.docker.compose.project=$project" \
  --format '{{.ID}} {{.State}}')" || die "Could not list the persona's containers."
stale=()
while read -r id status; do
  [[ -n "${id:-}" ]] || continue
  [[ "$id" =~ ^[0-9a-f]{12,64}$ ]] || die "Unexpected container listing."
  case "$status" in
    running|paused|restarting) die "Persona $persona has a running container. Disable it first." ;;
  esac
  stale+=("$id")
done <<< "$listing"
if (( ${#stale[@]} )); then
  "${docker_cli[@]}" rm -- "${stale[@]}" >/dev/null || die "Could not remove the persona's stopped containers."
  step "removed ${#stale[@]} stopped container(s)"
fi

# A disabled persona's route file is removed and Caddy reloaded.
if exists "$declaration"; then
  "$script_dir/persona-routes.sh" "$persona" || die "Could not remove the persona's browser route."
fi
! exists "$route" || die "The route file $route is still present."
step "no browser route"

exec {network_lock}>/run/haven-persona-network.lock
flock -x "$network_lock"
removed="$("${local_env[@]}" python3 -B "$script_dir/persona-firewall.py" --remove "$project")" ||
  die "Could not remove the persona's network and firewall rules."
exec {network_lock}>&-
step "network and firewall: ${removed#removed: }"

# Hold the data directory lock for the moves, as provisioning does.
exec {data_lock}<"$data"
flock -x "$data_lock"
# A persona re-enabled meanwhile is not archived.
if exists "$declaration" && [[ "$(cat -- "$declaration")" != "$checked_declaration" ]]; then
  die "The declaration changed during the archive. Run the command again."
fi
if [[ ! -e "$target" ]]; then
  if ! exists "$archives"; then
    mkdir -m 0700 -- "$archives"
    chown -- 0:0 "$archives"
  fi
  check_archives
  mkdir -m 0700 -- "$target"
  : > "$target/.archiving"
  sync -f -- "$archives"
  step "archiving to $target"
else
  [[ -d "$target" && ! -L "$target" && "$(metadata "$target")" == 0:0:700 ]] ||
    die "Unsafe archive directory $target."
  step "resuming the archive in $target"
fi
name="${target##*/}"

if exists "$state"; then
  check_state
  rename "$state" "$target/${persona}_data" ||
    die "Could not rename the data directory into the archive. Nothing was copied."
  sync -f -- "$target"
  step "moved ${persona}_data"
elif exists "$target/${persona}_data"; then
  step "${persona}_data is already archived"
else
  step "has no data directory"
fi

# While the data is still unlocked: the delete of this archive needs files.txt.
if matrix_recorded; then
  matrix_accounts "$script_dir" archive "$name" --data "$target/${persona}_data" ||
    die "Could not record the persona's Matrix accounts. Run the command again."
fi

key="$("${local_env[@]}" python3 -IB "$script_dir/persona-keys.py" archive "$persona" "$name")" ||
  die "Could not archive the persona's encryption key file."
case "$key" in
  key=archived) step "encryption key file is in the key store's archived/$name.key" ;;
  *) step "has no encryption key file" ;;
esac

lookup() {
  local rc=0
  getent "$@" || rc=$?
  (( rc == 0 || rc == 2 )) || return 1
}
# Remove the account and group only if they are exactly what provisioning
# created, from the reservation, and unused. Otherwise leave them and say why.
remove_identity() {
  local reservation='' uid gid user group shadow entries name actual_uid actual_gid home login password
  if [[ -f "$ledger" && ! -L "$ledger" && "$(stat -c '%u:%g:%a:%h' -- "$ledger")" == 0:0:600:1 ]] &&
     persona_validate_reservations "$ledger"; then
    reservation="$(awk -F: -v name="$persona" '$1 == name' "$ledger")"
  fi
  [[ -n "$reservation" ]] || { printf 'left in place: no verified provisioning reservation'; return; }
  IFS=: read -r _ uid gid <<< "$reservation"
  if ! user="$(lookup passwd "$account")" || ! group="$(lookup group "$account")" ||
     ! entries="$(lookup passwd)"; then
    printf 'left in place: identity lookup failed'; return
  fi
  if [[ -z "$user$group" ]]; then printf 'removed'; return; fi
  if [[ -n "$user" ]]; then
    IFS=: read -r name _ actual_uid actual_gid _ home login <<< "$user"
    shadow="$(lookup shadow "$account")" || { printf 'left in place: identity lookup failed'; return; }
    IFS=: read -r _ password _ <<< "$shadow"
    [[ "$name" == "$account" && "$actual_uid" == "$uid" && "$actual_gid" == "$gid" &&
       "$home" == /nonexistent && "$login" == /usr/sbin/nologin &&
       ( "$password" == '!'* || "$password" == '*'* ) && "$(id -G "$account")" == "$gid" ]] ||
      { printf 'left in place: the account differs from what provisioning created'; return; }
  fi
  if [[ -n "$group" && "$group" != "$account":*:"$gid": ]]; then
    printf 'left in place: the group has members or a different GID'; return
  fi
  awk -F: -v name="$account" -v uid="$uid" -v gid="$gid" \
    '($3 == uid || $4 == gid) && $1 != name {exit 1}' <<< "$entries" ||
    { printf 'left in place: another account shares its UID or GID'; return; }
  local rc=0
  pgrep --uid "$uid" >/dev/null || rc=$?
  (( rc == 1 )) || { printf 'left in place: processes run as UID %s or could not be checked' "$uid"; return; }
  if [[ -n "$user" ]]; then
    userdel -- "$account" >/dev/null || { printf 'left in place: userdel failed'; return; }
  fi
  group="$(lookup group "$account")" || { printf 'left in place: identity lookup failed'; return; }
  if [[ -n "$group" ]]; then
    groupdel -- "$account" >/dev/null || { printf 'left in place: groupdel failed'; return; }
  fi
  printf 'removed'
}
identity="$(remove_identity)"
step "identity $account $identity"

printf 'persona=%s\narchive=%s\nidentity=%s\n%s\n' "$persona" "$name" "$identity" "$key" \
  > "$target/.ARCHIVE.new"
rename "$target/.ARCHIVE.new" "$target/ARCHIVE"

# The declaration lives outside the data filesystem on most hosts. Copy it
# into the archive, verify the copy, then remove the original. It is a
# configuration file, not persona data.
if exists "$declaration"; then
  if ! rename "$declaration" "$target/$persona.env" 2>/dev/null; then
    cp --preserve=mode,ownership,timestamps -T -- "$declaration" "$target/.$persona.env.new"
    sync -f -- "$target"
    cmp -s -- "$declaration" "$target/.$persona.env.new" || die "The declaration copy differs."
    rename "$target/.$persona.env.new" "$target/$persona.env"
    sync -f -- "$target"
    rm -- "$declaration"
  fi
  sync -f -- "$declarations"
  step "moved the declaration"
fi

rm -- "$target/.archiving"
sync -f -- "$target"
step "archived in $target"
# #684: the map of who owns each persona hostname.
[[ ! -f "$script_dir/persona-owner.py" ]] || python3 -IB "$script_dir/persona-owner.py" map ||
  printf 'WARNING: the persona owner map could not be written; it was removed.\n' >&2
printf 'Backups still hold its data until their retention expires. See persona-apps/GUIDE.md to restore it or to remove it from backups.\n'
