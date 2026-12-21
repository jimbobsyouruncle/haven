#!/usr/bin/env bash
# ADR-0013 option B, stage 2 (#532). Source it; do not run it.
#
# The ONE shell reader of the mapped-ID offset. Unset, empty or 0 means the
# current rootful runtime (offset 0, nothing changes). Anything else must be a
# plain decimal 65536..4294901759: the first ID of the daemon-wide userns-remap
# range. An invalid value is an error, never silently treated as 0.
# The admin agent reads the same variable (config_from_environment).
haven_userns_base() {
  local value="${HAVEN_USERNS_BASE:-}"
  if [[ -z "$value" || "$value" == 0 ]]; then printf '0\n'; return 0; fi
  [[ "$value" =~ ^[1-9][0-9]{0,9}$ ]] && (( value >= 65536 && value <= 4294901759 )) || return 1
  printf '%s\n' "$value"
}
