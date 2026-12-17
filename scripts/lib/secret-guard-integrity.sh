#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/lib/secret-guard-integrity.sh
# PURPOSE (plain English):
#   The ONE read-only check that the pre_tool_call secret guard is still in
#   place for every Hermes profile. doctor.sh and install.sh both source it.
#   Source it; do not run it.
#
# WHY (ADR-0010, interim control C, issue #359):
#   profiles/<p>/ and profiles/<p>/config.yaml belong to the Hermes runtime
#   uid. That uid can rename the root-owned agent-hooks/ directory aside, plant
#   its own guard, or drop the hook declaration, and Hermes then skips the
#   guard instead of blocking. This check DETECTS that drift after the fact.
#   It does not prevent it; ADR-0010 option A is the preventive fix.
#
# WHAT THIS PROVIDES:
#   secret_guard_integrity DATA_DIR SOURCE_FILE [OWNER_UID]
#     Walks DATA_DIR/profiles/* the way install_secret_guard_hook does
#     (dot-named entries skipped) and prints one line per profile:
#       ok <profile>
#       drift <profile> <reason>[,<reason>...]
#       unverified <profile> <reason>
#     A problem with DATA_DIR/profiles itself prints one line with "-" as the
#     profile: "drift - profiles_symlink", "unverified - no_profiles_dir",
#     "unverified - unreadable" or "unverified - no_profiles".
#     OWNER_UID defaults to 0 (root). Only the offline tests pass another value.
#
#   Drift reasons (each is a FAIL; the guard may not be running):
#     profile_symlink   profiles/<p> is a symlink
#     hooks_missing     agent-hooks/ is absent
#     hooks_symlink     agent-hooks/ is a symlink
#     hooks_type        agent-hooks/ is not a directory
#     hooks_owner       agent-hooks/ is not owned by OWNER_UID (the rename route)
#     hooks_mode        agent-hooks/ mode is not exactly 0755
#     guard_missing     agent-hooks/secret-guard.py is absent
#     guard_symlink     the guard is a symlink
#     guard_type        the guard is not a regular file
#     guard_owner       the guard is not owned by OWNER_UID
#     guard_mode        the guard mode is not exactly 0755
#     guard_hash        the guard's SHA-256 differs from SOURCE_FILE
#     decl_missing      hooks.pre_tool_call has no entry with the container
#                       command, matcher '.*', fail_closed true and a
#                       timeout of at least 10 (install.sh writes 10; an owner
#                       may raise it)
#   Unverified reasons (a WARN; the check could not decide):
#     no_transport      neither a host `hermes` CLI nor a running hermes-agent
#                       container is available to read the declaration
#     config_get_failed the Hermes CLI could not read hooks.pre_tool_call
#     source_missing    the tracked SOURCE_FILE is absent
#
# PRIVACY: only profile names that match a plain name pattern are printed
# (others print as "unnamed"). Config values and CLI output are never printed.
#
# Safe under `set -Eeuo pipefail` with an ERR trap (install.sh): every command
# that may fail is tested or has a fallback.
#
# LIMITS: this is a point-in-time check. A runtime that disables the guard,
# acts and restores it between two runs is not seen. Hermes's own consent
# allowlist is not checked here.
# ---------------------------------------------------------------------------

SECRET_GUARD_NAME="secret-guard.py"
SECRET_GUARD_CONTAINER_CLI="/opt/hermes-agent/.hermes/bin/hermes"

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

# _sg_check_entry PATH KIND OWNER PREFIX -- append reasons for one path to
# the caller's `reasons` array. KIND is "directory" or "regular file".
_sg_check_entry() {
  local path="$1" kind="$2" owner="$3" prefix="$4" meta e_uid e_mode e_type
  if [[ -L "$path" ]]; then reasons+=("${prefix}_symlink"); return 1; fi
  if [[ ! -e "$path" ]]; then reasons+=("${prefix}_missing"); return 1; fi
  # stat does not follow the (already excluded) symlink; %F is the file type.
  meta="$(stat -c '%u %a %F' -- "$path" 2>/dev/null)" || { reasons+=("${prefix}_missing"); return 1; }
  e_uid="${meta%% *}"; meta="${meta#* }"
  e_mode="${meta%% *}"; e_type="${meta#* }"
  # "regular empty file" is still a regular file.
  [[ "$e_type" == "regular empty file" ]] && e_type="regular file"
  if [[ "$e_type" != "$kind" ]]; then reasons+=("${prefix}_type"); return 1; fi
  [[ "$e_uid" == "$owner" ]] || reasons+=("${prefix}_owner")
  [[ "$e_mode" == 755 ]] || reasons+=("${prefix}_mode")
  return 0
}

# _sg_transport DATA_DIR -- print "host", "docker" or "none". Same order as
# install_secret_guard_hook: a host CLI first, then the running container.
_sg_transport() {
  if command -v hermes >/dev/null 2>&1; then
    printf 'host'
  elif command -v docker >/dev/null 2>&1 &&
       [[ "$(docker inspect -f '{{.State.Running}}' hermes-agent 2>/dev/null)" == "true" ]]; then
    printf 'docker'
  else
    printf 'none'
  fi
}

# _sg_hooks_json TRANSPORT DATA_DIR PROFILE -- print hooks.pre_tool_call as
# JSON. Returns 0 with the value, 1 when the key is not set (prints "[]"),
# 2 on any other error. Read-only: `config get` only.
_sg_hooks_json() {
  local transport="$1" data="$2" profile="$3" out rc=0
  if [[ "$transport" == "docker" ]]; then
    out="$(docker exec hermes-agent "$SECRET_GUARD_CONTAINER_CLI" \
      -p "$profile" config get hooks.pre_tool_call --json 2>&1)" || rc=$?
  else
    out="$(HERMES_HOME="$data" hermes -p "$profile" config get hooks.pre_tool_call --json 2>&1)" || rc=$?
  fi
  if (( rc == 1 )) && [[ "$out" == 'Config key not set: hooks.pre_tool_call' ]]; then
    printf '[]'
    return 1
  fi
  (( rc == 0 )) || return 2
  printf '%s' "$out"
}

secret_guard_integrity() {
  local data="$1" source_file="$2" owner="${3:-0}"
  local root="${data%/}/profiles" entry profile name hooks guard cmd json rc
  local transport want_hash have_hash any=0
  local -a reasons

  if [[ -L "$root" ]]; then printf 'drift - profiles_symlink\n'; return 0; fi
  if [[ ! -d "$root" ]]; then printf 'unverified - no_profiles_dir\n'; return 0; fi
  if [[ ! -r "$root" || ! -x "$root" ]]; then printf 'unverified - unreadable\n'; return 0; fi

  want_hash=""
  if [[ -f "$source_file" ]]; then
    want_hash="$(sha256sum -- "$source_file" 2>/dev/null | cut -d' ' -f1)" || want_hash=""
  fi
  transport="$(_sg_transport)"

  for entry in "$root"/*; do
    [[ -e "$entry" || -L "$entry" ]] || continue
    profile="$(basename -- "$entry")"
    case "$profile" in .*) continue ;; esac
    # install_secret_guard_hook iterates "$root"/*/, so only directories (and
    # symlinks to directories) are profiles. A stray plain file is not one.
    [[ -d "$entry" ]] || continue
    any=1
    name="$(_sg_safe_name "$profile")"
    reasons=()

    if [[ -L "$entry" ]]; then
      printf 'drift %s profile_symlink\n' "$name"
      continue
    fi

    hooks="${entry}/agent-hooks"
    guard="${hooks}/${SECRET_GUARD_NAME}"
    if _sg_check_entry "$hooks" "directory" "$owner" "hooks"; then
      if _sg_check_entry "$guard" "regular file" "$owner" "guard"; then
        if [[ -z "$want_hash" ]]; then
          printf 'unverified %s source_missing\n' "$name"
          continue
        fi
        have_hash="$(sha256sum -- "$guard" 2>/dev/null | cut -d' ' -f1)" || have_hash=""
        [[ -n "$have_hash" && "$have_hash" == "$want_hash" ]] || reasons+=("guard_hash")
      fi
    fi

    cmd="/root/.hermes/profiles/${profile}/agent-hooks/${SECRET_GUARD_NAME}"
    if [[ "$transport" == "none" ]]; then
      if ((${#reasons[@]})); then
        printf 'drift %s %s\n' "$name" "$(_sg_join "${reasons[@]}")"
      else
        printf 'unverified %s no_transport\n' "$name"
      fi
      continue
    fi
    rc=0
    json="$(_sg_hooks_json "$transport" "$data" "$profile")" || rc=$?
    if (( rc == 2 )); then
      if ((${#reasons[@]})); then
        printf 'drift %s %s\n' "$name" "$(_sg_join "${reasons[@]}")"
      else
        printf 'unverified %s config_get_failed\n' "$name"
      fi
      continue
    fi
    if ! printf '%s' "$json" | jq -e --arg cmd "$cmd" '
          type == "array" and any(.[]?;
            type == "object"
            and .command == $cmd
            and .matcher == ".*"
            and (.timeout | type) == "number" and .timeout >= 10
            and .fail_closed == true)' >/dev/null 2>&1; then
      reasons+=("decl_missing")
    fi

    if ((${#reasons[@]})); then
      printf 'drift %s %s\n' "$name" "$(_sg_join "${reasons[@]}")"
    else
      printf 'ok %s\n' "$name"
    fi
  done

  (( any )) || printf 'unverified - no_profiles\n'
  return 0
}
