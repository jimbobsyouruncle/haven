#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/persona-unlock-boot.sh
# PURPOSE (plain English):
#   Boot-time entry point of haven-persona-keys.service (ADR-0011). Resolves
#   the data directory exactly like the provisioner, then asks the root key
#   tool to unlock every persona that has a stored key. The tool prints only
#   persona names and states, never key material.
#
#   FAIL CLOSED: an unsafe data directory or an unsafe tool exits non-zero and
#   unlocks nothing. A persona that cannot be unlocked stays locked and the
#   exit status is non-zero, so the unit fails visibly. No retry.
#
# EXIT CODES: 0 every persona unlocked (or none has a key), 1 otherwise.
# ---------------------------------------------------------------------------
set -euo pipefail
export LC_ALL=C
umask 077

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
die() { printf 'persona-unlock-boot: %s\n' "$*" >&2; exit 1; }
(( EUID == 0 )) || die "run as root."

# shellcheck source=scripts/lib/haven-env.sh
source "$script_dir/lib/haven-env.sh"
data="$HAVEN_DATA_DIR"
[[ "$data" != / && -d "$data" && ! -L "$data" ]] ||
  die "HAVEN_DATA_DIR must be an existing directory and not a symlink."
if [[ "$(stat -c '%u' -- "$data")" != 0 ]] || (( (8#$(stat -c '%a' -- "$data") & 022) != 0 )); then
  die "HAVEN_DATA_DIR must be owned and writable only by root."
fi

exec python3 -IB "$script_dir/persona-keys.py" unlock "$data"
