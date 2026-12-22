#!/usr/bin/env bash
# ADR-0013 option B, stage 2 (#532). Source it; do not run it.
#
# The ONE shell reader of the mapped-ID offset. Unset, empty or 0 means the
# current rootful runtime (offset 0, nothing changes). Anything else must be a
# plain decimal 65536..4294901759: the first ID of the daemon-wide userns-remap
# range. An invalid value is an error, never silently treated as 0.
# The admin agent reads the same variable (config_from_environment).
# #544: with the variable unset (not merely empty) the owner-set file
# /etc/haven/userns-base is the source; install.sh renders it into the agent env.
#
# haven_userns_base --file [FILE [OWNER_UID]]: the owner-set source (#544). Absent
# is rootful (0). Present, it must be a regular file (never a symlink) owned by
# root with no group or other write, holding one line with a valid offset.
# Anything else is an error with the reason on stderr, never read as 0.
# HAVEN_USERNS_BASE_FILE moves the path (tests); OWNER_UID is for tests only.
haven_userns_base() {
  if [[ "${1:-}" == --file || -z "${HAVEN_USERNS_BASE+x}" ]]; then
    local file="${2:-${HAVEN_USERNS_BASE_FILE:-/etc/haven/userns-base}}" owner="${3:-0}" state content
    if [[ ! -e "$file" && ! -L "$file" ]]; then printf '0\n'; return 0; fi
    state="$(stat -c '%u %g %a' -- "$file" 2>/dev/null)" || state=""
    if [[ -L "$file" || ! -f "$file" || ! "$state" =~ ^${owner}\ [0-9]+\ [0-7]*[0145][0145]$ ]]; then
      echo "${file} must be a regular, root-owned file with no group or other write (not a symlink)" >&2; return 1
    fi
    content="$(<"$file")" 2>/dev/null || { echo "cannot read ${file}" >&2; return 1; }
    if [[ -z "$content" || "$content" == *$'\n'* ]] || ! HAVEN_USERNS_BASE="$content" haven_userns_base; then
      echo "${file} must hold one line: 0, or a decimal 65536..4294901759" >&2; return 1
    fi
    return 0
  fi
  local value="${HAVEN_USERNS_BASE:-}"
  if [[ -z "$value" || "$value" == 0 ]]; then printf '0\n'; return 0; fi
  [[ "$value" =~ ^[1-9][0-9]{0,9}$ ]] && (( value >= 65536 && value <= 4294901759 )) || return 1
  printf '%s\n' "$value"
}
