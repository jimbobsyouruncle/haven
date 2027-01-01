#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/lib/secret-guard-integrity.sh
# PURPOSE (plain English):
#   The ONE read-only check that the pre_tool_call secret guard is in force
#   for every profile of a persona's Hermes. doctor.sh sources it.
#   Source it; do not run it.
#
# WHAT IT CHECKS (ADR-0010 option B with detection C, issue #365):
#   The guard and its declaration ship in the Hermes image, root-owned and
#   outside hermes_data: the guard at /opt/haven/agent-hooks/secret-guard.py,
#   the declaration and hook consent in /etc/hermes/config.yaml, and pinned
#   process settings in /etc/hermes/.env. The runtime uid cannot change them.
#   This check DETECTS a wrong image or a container changed by hand. It never
#   repairs anything.
#
#   Over `docker exec` into the running persona Hermes container, as the
#   container's own user, read-only:
#     1. the layer: no symlinks, owned by OWNER_UID, exact modes, and each
#        file's SHA-256 equal to the tracked file in APP_DIR;
#     2. the managed directory cannot be moved or switched off from the
#        process environment;
#     3. every profile, `default` included, reports exactly the managed
#        hooks.pre_tool_call list and hooks_auto_accept: true. The layer fails
#        open on a parse error, so this also proves the managed file parses.
#
# WHAT THIS PROVIDES:
#   secret_guard_integrity CONTAINER APP_DIR [OWNER_UID]
#     Prints one line for the layer, then one line per profile:
#       ok -                       the layer is intact
#       drift - <reason>[,...]     the layer is wrong
#       unverified - <reason>      the layer could not be checked
#       ok <profile>
#       drift <profile> <reason>[,...]
#       unverified <profile> <reason>
#     With no transport it prints only "unverified - no_transport".
#     Profiles are `default` (/root/.hermes) and each directory under
#     /root/.hermes/profiles whose name does not start with a dot, listed
#     inside the container: persona data is private to root on the host. A named
#     profile called `default` is skipped: `-p default` always means the root.
#     OWNER_UID defaults to 0 (root). Only the offline tests pass another value.
#
#   Layer drift reasons (each is a FAIL):
#     <part>_missing|_symlink|_type|_owner|_mode   for etc_dir, managed_config,
#                       managed_env, haven_dir, hooks_dir and guard
#     capabilities_invalid  the image's capability list is not a list of ids
#     <part>_hash       guard, managed_config or managed_env differs from the
#                       tracked file
#     dir_override      an environment variable moved or disabled /etc/hermes
#   Profile drift reasons (each is a FAIL):
#     managed_entry_missing  hooks.pre_tool_call is not exactly the managed list
#     consent_missing        hooks_auto_accept is not true
#   Unverified reasons (a WARN; the check could not decide):
#     no_transport      no docker, or the container is not running
#     layer_unreadable  the layer's metadata could not be read
#     source_missing    a tracked file is absent from APP_DIR
#     profiles_unreadable  the profiles directory could not be listed (`default`
#                       is still checked)
#     config_get_failed the Hermes CLI could not read the profile's config
#
# PRIVACY: only profile names that match a plain name pattern are printed
# (others print as "unnamed"). Config values and CLI output are never printed.
#
# Safe under `set -Eeuo pipefail` with an ERR trap (install.sh): every command
# that may fail is tested or has a fallback.
#
# LIMITS: a point-in-time check of the running container. It is diagnostics
# for the image layer, which is the control; it is not a security assurance.
# ---------------------------------------------------------------------------

SECRET_GUARD_CONTAINER=""   # set by secret_guard_integrity
SECRET_GUARD_CONTAINER_CLI="/opt/hermes-agent/.hermes/bin/hermes"
SECRET_GUARD_IMAGE_PATH="/opt/haven/agent-hooks/secret-guard.py"
# The effective hooks.pre_tool_call every profile must report. Keep in step
# with hermes/managed/config.yaml; scripts/test-secret-guard.sh compares them.
SECRET_GUARD_MANAGED_HOOKS='[{"command":"/usr/local/bin/python3 -I /opt/haven/agent-hooks/secret-guard.py","matcher":".*","timeout":10,"fail_closed":true}]'

# _sg_safe_name NAME -- print NAME when it is a plain profile name, else "unnamed".
_sg_safe_name() {
  if [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]]; then
    printf '%s' "$1"
  else
    printf 'unnamed'
  fi
}

# _sg_join REASON... -- print the reasons comma-separated (no IFS change).
_sg_join() {
  local out="" r
  for r in "$@"; do out+="${out:+,}${r}"; done
  printf '%s' "$out"
}

# _sg_running -- succeed when docker exists and the container is running.
_sg_running() {
  command -v docker >/dev/null 2>&1 &&
    [[ "$(docker inspect -f '{{.State.Running}}' "$SECRET_GUARD_CONTAINER" 2>/dev/null)" == "true" ]]
}

# _sg_exec ARG... -- docker exec into the container as its own user.
_sg_exec() {
  docker exec "$SECRET_GUARD_CONTAINER" "$@"
}

# _sg_cli_json PROFILE KEY [ENV...] -- print the profile's KEY as JSON.
# Returns 0 with the value, 1 when the key is not set (prints "null"), 2 on
# any other error. Read-only: `config get` only. ENV entries (NAME=VALUE) are
# passed to `docker exec -e`.
_sg_cli_json() {
  local profile="$1" key="$2" out rc=0 e
  shift 2
  local -a envs=()
  for e in "$@"; do envs+=(-e "$e"); done
  out="$(docker exec "${envs[@]}" "$SECRET_GUARD_CONTAINER" "$SECRET_GUARD_CONTAINER_CLI" \
    -p "$profile" config get "$key" --json 2>&1)" || rc=$?
  if (( rc == 1 )) && [[ "$out" == "Config key not set: ${key}" ]]; then
    printf 'null'
    return 1
  fi
  (( rc == 0 )) || return 2
  printf '%s' "$out"
}

# _sg_hooks_ok JSON -- succeed when JSON equals the managed hooks list.
_sg_hooks_ok() {
  printf '%s' "$1" | jq -e --argjson want "$SECRET_GUARD_MANAGED_HOOKS" '. == $want' >/dev/null 2>&1
}

# _sg_layer APP_DIR OWNER -- print the layer line.
_sg_layer() {
  local app="$1" owner="$2" i meta e_uid e_mode e_type part kind mode
  local want have line rc
  local -a reasons=() parts paths kinds modes lines
  parts=(etc_dir managed_config managed_env haven_dir hooks_dir guard)
  paths=(/etc/hermes /etc/hermes/config.yaml /etc/hermes/.env /opt/haven
         /opt/haven/agent-hooks "$SECRET_GUARD_IMAGE_PATH")
  kinds=(directory file file directory directory file)
  modes=(755 644 644 755 755 555)

  # One exec for all metadata. The script is fixed text; the paths are
  # positional arguments. Each path prints exactly one line.
  # expanded by the container's sh, not here
  if ! meta="$(_sg_exec /bin/sh -c 'for p in "$@"; do
        if [ -L "$p" ]; then echo symlink
        elif [ ! -e "$p" ]; then echo missing
        else /usr/bin/stat -c "%u %a %F" -- "$p" 2>/dev/null || echo unreadable
        fi
      done' sh "${paths[@]}" 2>/dev/null)"; then
    printf 'unverified - layer_unreadable\n'
    return 0
  fi
  mapfile -t lines <<<"$meta"
  if (( ${#lines[@]} != ${#paths[@]} )); then
    printf 'unverified - layer_unreadable\n'
    return 0
  fi
  for i in "${!parts[@]}"; do
    part="${parts[$i]}"; kind="${kinds[$i]}"; mode="${modes[$i]}"; line="${lines[$i]}"
    case "$line" in
      symlink) reasons+=("${part}_symlink"); continue ;;
      missing) reasons+=("${part}_missing"); continue ;;
      unreadable) printf 'unverified - layer_unreadable\n'; return 0 ;;
    esac
    e_uid="${line%% *}"; line="${line#* }"
    e_mode="${line%% *}"; e_type="${line#* }"
    case "$e_type" in
      directory) ;;
      "regular file"|"regular empty file") e_type="file" ;;
    esac
    if [[ "$e_type" != "$kind" ]]; then reasons+=("${part}_type"); continue; fi
    [[ "$e_uid" == "$owner" ]] || reasons+=("${part}_owner")
    [[ "$e_mode" == "$mode" ]] || reasons+=("${part}_mode")
  done

  # Hashes of the three files against the tracked sources.
  local -a hparts=(guard managed_config managed_env)
  local -a hsrc=("${app%/}/hermes/agent-hooks/secret-guard.py"
                 "${app%/}/hermes/managed/config.yaml"
                 "${app%/}/hermes/managed/managed.env")
  local -a hdst=("$SECRET_GUARD_IMAGE_PATH" /etc/hermes/config.yaml /etc/hermes/.env)
  # #602: the root-owned list of capabilities built into the image, if any.
  local selected
  local -a selected_ids=()
  # expanded by the container's sh, not here
  if ! selected="$(_sg_exec /bin/sh -c 'if [ -e "$1" ]; then cat -- "$1"; fi' sh \
      /opt/haven/capabilities/selected 2>/dev/null)"; then
    printf 'unverified - layer_unreadable\n'
    return 0
  fi
  if [[ -n "$selected" && ! "$selected" =~ ^[a-z0-9\ -]+$ ]]; then
    reasons+=("capabilities_invalid")
    selected=""
  fi

  for i in "${!hparts[@]}"; do
    if [[ ! -f "${hsrc[$i]}" ]]; then
      printf 'unverified - source_missing\n'
      return 0
    fi
    # A part already reported missing, a symlink or the wrong type has no
    # meaningful hash.
    case " ${reasons[*]} " in
      *" ${hparts[$i]}_missing "*|*" ${hparts[$i]}_symlink "*|*" ${hparts[$i]}_type "*) continue ;;
    esac
    if [[ "${hparts[$i]}" == managed_config && -n "$selected" ]]; then
      # #602: the image adds its selected capabilities to the managed config.
      # The same script that built it says what that file must now be.
      # The ids are separate words, on the one line the check above allows.
      read -r -a selected_ids <<<"$selected"
      want="$(set -o pipefail; python3 -I -B "${app%/}/hermes/capabilities/catalog.py" config "${hsrc[$i]}" "${selected_ids[@]}" \
        2>/dev/null | sha256sum | cut -d' ' -f1)" || want=""
    else
      want="$(sha256sum -- "${hsrc[$i]}" 2>/dev/null | cut -d' ' -f1)" || want=""
    fi
    have="$(_sg_exec /usr/bin/sha256sum -- "${hdst[$i]}" 2>/dev/null | cut -d' ' -f1)" || have=""
    if [[ -z "$have" ]]; then
      printf 'unverified - layer_unreadable\n'
      return 0
    fi
    [[ -n "$want" && "$have" == "$want" ]] || reasons+=("${hparts[$i]}_hash")
  done

  # The managed directory must not follow the process environment.
  rc=0
  have="$(_sg_cli_json default hooks.pre_tool_call \
    "HERMES_MANAGED_DIR=/nonexistent" "PYTEST_CURRENT_TEST=haven-integrity")" || rc=$?
  if (( rc != 2 )) && ! _sg_hooks_ok "$have"; then
    reasons+=("dir_override")
  fi

  if ((${#reasons[@]})); then
    printf 'drift - %s\n' "$(_sg_join "${reasons[@]}")"
  else
    printf 'ok -\n'
  fi
}

# _sg_profile PROFILE -- print the line for one profile.
_sg_profile() {
  local profile="$1" name json rc
  local -a reasons=()
  name="$(_sg_safe_name "$profile")"
  rc=0
  json="$(_sg_cli_json "$profile" hooks.pre_tool_call)" || rc=$?
  if (( rc == 2 )); then printf 'unverified %s config_get_failed\n' "$name"; return 0; fi
  _sg_hooks_ok "$json" || reasons+=("managed_entry_missing")
  rc=0
  json="$(_sg_cli_json "$profile" hooks_auto_accept)" || rc=$?
  if (( rc == 2 )); then printf 'unverified %s config_get_failed\n' "$name"; return 0; fi
  [[ "$json" == "true" ]] || reasons+=("consent_missing")
  if ((${#reasons[@]})); then
    printf 'drift %s %s\n' "$name" "$(_sg_join "${reasons[@]}")"
  else
    printf 'ok %s\n' "$name"
  fi
}

secret_guard_integrity() {
  local app="$2" owner="${3:-0}" names profile
  SECRET_GUARD_CONTAINER="$1"

  if ! _sg_running; then
    printf 'unverified - no_transport\n'
    return 0
  fi
  _sg_layer "$app" "$owner"

  _sg_profile default
  # expanded by the container's sh, not here
  if ! names="$(_sg_exec /bin/sh -c 'r="$1"
      if [ -L "$r" ] || { [ -e "$r" ] && [ ! -d "$r" ]; }; then exit 3; fi
      [ -d "$r" ] || exit 0
      [ -r "$r" ] && [ -x "$r" ] || exit 3
      for d in "$r"/*; do if [ -d "$d" ]; then printf "%s\n" "${d##*/}"; fi; done' \
      sh /root/.hermes/profiles 2>/dev/null)"; then
    printf 'unverified - profiles_unreadable\n'
    return 0
  fi
  while IFS= read -r profile; do
    case "$profile" in ""|.*|default) continue ;; esac
    _sg_profile "$profile"
  done <<<"$names"
  return 0
}
