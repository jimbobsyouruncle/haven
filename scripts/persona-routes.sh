#!/usr/bin/env bash
# Regenerate each declared persona's Caddy route file from its reviewed app
# routes, then validate, reload and check every route behind Haven login.
#
# Routes come from the same source as the launcher: the verified declaration
# and persona-app-check.py --routes, whose addresses the firewall derives
# independently from the reserved UID. Run after the persona has reconciled.
set -euo pipefail
export LC_ALL=C
umask 077

usage() { printf 'Usage: persona-routes.sh [--dry-run] [PERSONA]\n' >&2; exit 2; }
die() { printf 'persona-routes: %s\n' "$*" >&2; exit 1; }

dry_run=0 only=''
for arg in "$@"; do
  case "$arg" in
    --dry-run) dry_run=1 ;;
    -*) usage ;;
    *) [[ -z "$only" ]] || usage; only="$arg" ;;
  esac
done
[[ -z "$only" || "$only" =~ ^[a-z][a-z0-9-]*$ ]] || die "invalid persona name."
(( EUID == 0 )) || die "run as root."

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
declarations="${HAVEN_PERSONA_DECLARATIONS:-/etc/haven/personas}"
# shellcheck source=scripts/lib/haven-env.sh
source "$script_dir/lib/haven-env.sh"
# shellcheck source=scripts/lib/userns-base.sh
source "$script_dir/lib/userns-base.sh"
userns_base="$(haven_userns_base)" || die "HAVEN_USERNS_BASE is not a valid mapped-ID offset."
caddy_dir="$HAVEN_DATA_DIR/caddy"
routes_dir="$caddy_dir/persona-files"
docker_cli=(docker --host unix:///var/run/docker.sock)
caddy_args=(--config /etc/caddy/Caddyfile --adapter caddyfile)
validate=("${docker_cli[@]}" exec haven-proxy caddy validate "${caddy_args[@]}")
reload=("${docker_cli[@]}" exec haven-proxy caddy reload "${caddy_args[@]}")
local_env=(env -i PATH="$PATH")

# Declarations and route files decide what Caddy serves, so only root may change them.
# Files in Caddy's own data directory may also belong to its mapped root (ADR-0013):
# that is the same account that serves them. OWNER 0 is rootful.
trusted() {  # PATH [OWNER]
  local owner
  owner="$(stat -c '%u' -- "$1")" || return 1
  [[ ! -L "$1" && ( "$owner" == 0 || "$owner" == "${2:-0}" ) ]] &&
    (( (8#$(stat -c '%a' -- "$1") & 022) == 0 ))
}
if [[ ! -d "$declarations" ]] || ! trusted "$declarations"; then
  die "$declarations must be a root-controlled directory."
fi
[[ -d "$caddy_dir" && ! -L "$caddy_dir" ]] || die "$caddy_dir must be an existing directory."
if [[ -e "$routes_dir" || -L "$routes_dir" ]]; then
  if [[ ! -d "$routes_dir" ]] || ! trusted "$routes_dir" "$userns_base"; then
    die "$routes_dir must be a root-controlled directory."
  fi
elif (( ! dry_run )); then
  mkdir -m 0755 -- "$routes_dir"
  if (( userns_base != 0 )); then chown -h -- "$userns_base:$userns_base" "$routes_dir"; fi
fi

work="$(mktemp -d)"
stage=''
cleanup() { rm -rf -- "$work" ${stage:+"$stage"}; }
trap cleanup EXIT
if [[ -d "$routes_dir" ]]; then
  # One writer at a time; the reconcile never writes these files.
  exec {lock}<"$routes_dir"
  if (( dry_run )); then flock -s "$lock"; else flock -x "$lock"; fi
fi

shopt -s nullglob
if [[ -n "$only" ]]; then
  files=("$declarations/$only.env")
  [[ -e "${files[0]}" ]] || die "no declaration for persona $only."
else
  files=("$declarations"/*.env)
fi

identity_pattern='^persona=([a-z][a-z0-9-]*) uid=([1-9][0-9][0-9]) gid=[1-9][0-9][0-9] apps=([a-z][a-z0-9,-]*)( internet=(true|false|lan|tailscale))? data_dir=/.+$'
# Print one import line per reviewed route of an enabled app. The files app has
# its own: Caddy passes it the Haven statement and no credential (#695).
derive() {
  local file="$1" name="$2" identity apps uid app host address port snippet
  identity="$("$script_dir/provision-persona.sh" --declaration --check < "$file")" || return 1
  [[ "$identity" == "persona=$name disabled" ]] && return 0
  [[ "$identity" =~ $identity_pattern && "${BASH_REMATCH[1]}" == "$name" ]] || return 1
  uid="${BASH_REMATCH[2]}" apps="${BASH_REMATCH[3]}"
  "${local_env[@]}" python3 -IB "$script_dir/persona-app-check.py" --routes "$apps" "$uid" > "$work/$name.list" ||
    return 1
  while read -r app host _ address port; do
    [[ -n "${app:-}" && -n "${port:-}" ]] || return 1
    snippet=persona_app
    [[ "$app" != files ]] || snippet=persona_files_signed
    printf 'import %s %s %s %s %s\n' "$snippet" "$name" "$host" "$address" "$port"
  done < "$work/$name.list"
}

failed=() changed=() declared=()
declare -A urls=()
for file in "${files[@]}"; do
  name="${file##*/}" name="${name%.env}"
  declared+=("$name")
  target="$routes_dir/$name.caddy"
  if ! { [[ "$name" =~ ^[a-z][a-z0-9-]*$ && -f "$file" ]] && trusted "$file" && [[ "$(stat -c '%h' -- "$file")" == 1 ]] &&
         [[ "$(head -n 1 -- "$file")" == "PERSONA_ID=$name" ]]; }; then
    printf 'persona %s: declaration must be a root-controlled regular file matching its PERSONA_ID.\n' "$name" >&2
    failed+=("$name"); continue
  fi
  if [[ -e "$target" || -L "$target" ]] &&
     ! { [[ -f "$target" ]] && trusted "$target" "$userns_base" && [[ "$(stat -c '%h' -- "$target")" == 1 ]]; }; then
    printf 'persona %s: %s must be a root-controlled regular file; left unchanged.\n' "$name" "$target" >&2
    failed+=("$name"); continue
  fi
  if ! derive "$file" "$name" > "$work/$name.caddy"; then
    printf 'persona %s: could not derive its routes; route file left unchanged.\n' "$name" >&2
    failed+=("$name"); continue
  fi
  while read -r _ _ persona host _ _; do
    urls[$name]+="https://$persona-$host."
    urls[$name]+=$'\n'
  done < "$work/$name.caddy"
  current=/dev/null
  [[ -e "$target" ]] && current="$target"
  if [[ -s "$work/$name.caddy" ]] && cmp -s -- "$current" "$work/$name.caddy"; then
    printf 'persona %s: route file unchanged\n' "$name"
  elif [[ ! -s "$work/$name.caddy" && "$current" == /dev/null ]]; then
    printf 'persona %s: no browser routes\n' "$name"
  else
    changed+=("$name")
    if (( dry_run )); then
      new="$work/$name.caddy"
      [[ -s "$new" ]] || new=/dev/null
      diff -u --label "$target (current)" --label "$target (new)" -- "$current" "$new" || true
    fi
  fi
done

if [[ -z "$only" && -d "$routes_dir" ]]; then
  for route in "$routes_dir"/*.caddy; do
    name="${route##*/}" name="${name%.caddy}"
    [[ " ${declared[*]} " == *" $name "* ]] ||
      printf 'route file %s has no persona declaration; left unchanged.\n' "$route" >&2
  done
fi

hosts() { for name in "$@"; do printf '%s' "${urls[$name]:-}"; done; }

if (( dry_run )); then
  if (( ${#changed[@]} )); then
    printf 'Would update route files for: %s\n' "${changed[*]}"
    printf 'Would run: %s\n' "${validate[*]}" "${reload[*]}"
  else
    printf 'No route file changes; Caddy would not be reloaded.\n'
  fi
  while read -r url; do
    [[ -z "$url" ]] || printf 'Would check: %s<TLS_DOMAIN>/ redirects to Haven login when signed out\n' "$url"
  done < <(hosts "${declared[@]}")
  if (( ${#failed[@]} )); then die "failed for ${failed[*]}"; fi
  exit 0
fi

restore() {
  local name target
  for name in "${changed[@]}"; do
    target="$routes_dir/$name.caddy"
    if [[ -e "$stage/$name.old" ]]; then
      mv -T -- "$stage/$name.old" "$target"
    else
      rm -f -- "$target"
    fi
  done
  sync -f -- "$routes_dir"
}

if (( ${#changed[@]} )); then
  # Keep each previous file as a hard link in a private stage beside it, so a
  # failed validation or reload restores the same inode with one rename.
  stage="$(mktemp -d -- "$routes_dir/.persona-routes.XXXXXXXX")"
  for name in "${changed[@]}"; do
    target="$routes_dir/$name.caddy"
    mode=0644
    if [[ -e "$target" ]]; then
      mode="$(stat -c '%a' -- "$target")"
      ln -- "$target" "$stage/$name.old"
    fi
    if [[ -s "$work/$name.caddy" ]]; then
      cp -- "$work/$name.caddy" "$stage/$name.new"
      chown -h -- "$userns_base:$userns_base" "$stage/$name.new"
      chmod -- "$mode" "$stage/$name.new"
      mv -T -- "$stage/$name.new" "$target"
      printf 'persona %s: route file updated\n' "$name"
    else
      # A persona without routed apps keeps no stale route to an old address.
      rm -- "$target"
      printf 'persona %s: route file removed\n' "$name"
    fi
  done
  sync -f -- "$routes_dir"
  # Caddy output can quote configuration, so report fixed messages only.
  if ! "${validate[@]}" > /dev/null 2>&1; then
    restore
    die "Caddy rejected the new route files; previous files restored. Inspect with: sudo ${validate[*]}"
  fi
  if ! "${reload[@]}" > /dev/null 2>&1; then
    restore
    die "Caddy reload failed and kept its running configuration; previous files restored."
  fi
  printf 'Caddy reloaded.\n'
else
  printf 'No route file changes; Caddy not reloaded.\n'
fi

# #684: the map of who owns each persona hostname.
[[ ! -f "$script_dir/persona-owner.py" ]] || python3 -IB "$script_dir/persona-owner.py" map ||
  printf 'WARNING: the persona owner map could not be written; it was removed.\n' >&2

# Signed out, each route must answer with Haven's login redirect. Query the
# local proxy directly so DNS and outbound proxies play no part.
checks="$(hosts "${declared[@]}")"
if [[ -n "$checks" ]]; then
  domain="$("${docker_cli[@]}" exec haven-proxy printenv TLS_DOMAIN 2>/dev/null)" || domain=''
  if [[ ! "$domain" =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$ ]]; then
    failed+=("verification")
    printf 'Could not read TLS_DOMAIN from haven-proxy; routes not verified.\n' >&2
  else
    while read -r url; do
      [[ -n "$url" ]] || continue
      host="${url#https://}$domain"
      result="$("${local_env[@]}" curl -q --silent --noproxy '*' --proto '=https' --max-time 10 \
        --resolve "$host:443:127.0.0.1" --output /dev/null \
        --write-out '%{http_code} %{redirect_url}' "https://$host/" 2>/dev/null)" || result=''
      if [[ "$result" == "302 https://$domain/auth/login?next="* ]]; then
        printf 'https://%s/: redirects to Haven login when signed out\n' "$host"
      else
        status="${result%% *}"
        printf 'https://%s/: did not redirect to Haven login (got %s)\n' "$host" "${status:-no response}" >&2
        failed+=("$host")
      fi
    done <<< "$checks"
  fi
fi

if (( ${#failed[@]} )); then die "failed for ${failed[*]}"; fi
