#!/usr/bin/env bash
# Manage one provisioned persona Compose project from a trusted operator declaration.
set -euo pipefail
export LC_ALL=C

# restart takes one more argument, the app to restart (ADR-0014, #570).
if [[ "${1:-}" == restart ]]; then
  if [[ $# != 2 || ! "$2" =~ ^[a-z][a-z0-9-]*$ ]]; then
    printf 'Usage: persona-hermes.sh restart APP < persona.env\n' >&2
    exit 1
  fi
elif [[ $# != 1 || ! "$1" =~ ^(up|down|reconcile|internet-on|internet-off|lan-only|tailscale-only)$ ]]; then
  printf 'Usage: persona-hermes.sh {up|down|reconcile|internet-on|internet-off|lan-only|tailscale-only|restart APP} < persona.env\n' >&2
  exit 1
fi

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
apps_dir="$(cd -- "$script_dir/../persona-apps" && pwd)"
declaration="$(cat)"
identity="$("$script_dir/provision-persona.sh" --declaration --check <<< "$declaration")"
docker_cli=(docker --host unix:///var/run/docker.sock)
# The one validated mapped-ID offset (ADR-0013, #532). Rendered secret files are
# owned by uid + base, so the app check needs it (#587).
# shellcheck source=scripts/lib/userns-base.sh
source "$script_dir/lib/userns-base.sh"
userns_base="$(haven_userns_base)" || {
  printf 'HAVEN_USERNS_BASE is not a valid mapped-ID offset.\n' >&2
  exit 1
}
if [[ "$identity" =~ ^persona=([a-z][a-z0-9-]*)\ disabled$ ]]; then
  printf '%s\n' "$identity" >&2
  [[ "$1" == down || "$1" == reconcile ]] || exit 1
  # A disabled declaration stops and removes the project's containers. Persona
  # storage, identity and the reserved network are retained for re-enabling.
  project="haven-persona-${BASH_REMATCH[1]}"
  mapfile -t stale < <("${docker_cli[@]}" ps --all --quiet \
    --filter "label=com.docker.compose.project=$project")
  if (( ${#stale[@]} )); then
    "${docker_cli[@]}" stop "${stale[@]}" >/dev/null
    "${docker_cli[@]}" rm "${stale[@]}" >/dev/null
  fi
  exit 0
fi

identity_pattern='^persona=([a-z][a-z0-9-]*) uid=([1-9][0-9][0-9]) gid=([1-9][0-9][0-9]) apps=([a-z][a-z0-9,-]*)( internet=(true|false|lan|tailscale))? data_dir=(/.+)$'
if [[ ! "$identity" =~ $identity_pattern ]]; then
  printf 'Could not read the verified persona identity.\n' >&2
  exit 1
fi

persona="${BASH_REMATCH[1]}"
uid="${BASH_REMATCH[2]}"
gid="${BASH_REMATCH[3]}"
apps="${BASH_REMATCH[4]}"
internet="${BASH_REMATCH[6]:-true}"
data_dir="${BASH_REMATCH[7]}/${persona}_data"
# The provisioner has validated the whole declaration, this line included.
capabilities="$(sed -n 's/^PERSONA_CAPABILITIES=//p' <<< "$declaration")"
network="haven-persona-$persona"
IFS=, read -r -a services <<< "$apps"
restart_app=''
if [[ "$1" == restart ]]; then
  restart_app="$2"
  [[ ",$apps," == *",$restart_app,"* ]] || {
    printf 'App %s is not enabled for this persona.\n' "$restart_app" >&2
    exit 1
  }
fi

case "$1" in
  internet-on) setting=true ;;
  internet-off) setting=false ;;
  lan-only) setting=lan ;;
  tailscale-only) setting=tailscale ;;
  *) setting='' ;;
esac
if [[ -n "$setting" ]]; then
  # Rewrite only the network setting; keep the capability selection.
  printf 'PERSONA_ID=%s\nPERSONA_APPS=%s\nPERSONA_INTERNET=%s\n' "$persona" "$apps" "$setting"
  if [[ -n "$capabilities" ]]; then printf 'PERSONA_CAPABILITIES=%s\n' "$capabilities"; fi
  sed -n '/^PERSONA_OWNER=/p' <<< "$declaration"      # #684: the owner stays
  exit
fi

local_env=(env -i PATH="$PATH")
# Only enabled apps with a reviewed persona-apps/<app>/route get an ingress
# address. The firewall derives the same addresses from the reserved,
# non-reused UID; prepare_network refuses any disagreement.
route_list="$("${local_env[@]}" python3 -IB "$script_dir/persona-app-check.py" --routes "$apps" "$uid")"
route_env=() route_args=() expected_backends='' caddy_routes=()
while read -r app host slot address port; do
  [[ -n "${app:-}" ]] || continue
  app_var="${app^^}"
  route_env+=("PERSONA_${app_var//-/_}_IP=$address")
  route_args+=("$slot:$port")
  expected_backends+="$address $port"$'\n'
  snippet=persona_app
  [[ "$app" != files ]] || snippet=persona_files_signed
  caddy_routes+=("import $snippet $persona $host $address $port")
done <<< "$route_list"
(( ${#route_args[@]} == 0 )) || route_args=("$uid" "${route_args[@]}")

# An app provisioned with a rendered secret file (#428, #564) mounts it. The
# launcher passes .secrets/<app>-config.yaml as PERSONA_<APP>_CONFIG and
# .secrets/<app>-env as PERSONA_<APP>_ENV; an app without one keeps its reviewed
# default. A link or other non-regular entry stops the launch instead of
# falling back. Only paths are passed, never contents.
secret_env=()
for app in "${services[@]}"; do
  app_var="${app^^}"
  for kind in config.yaml:CONFIG env:ENV; do
    secret_file="$data_dir/.secrets/$app-${kind%%:*}"
    if [[ -e "$secret_file" || -L "$secret_file" ]]; then
      [[ -f "$secret_file" && ! -L "$secret_file" ]] || {
        printf 'The %s secret file is not a regular file.\n' "$app" >&2
        exit 1
      }
      secret_env+=("PERSONA_${app_var//-/_}_${kind##*:}=$secret_file")
    fi
  done
done

# #695: the files app checks statements that the auth service signs, with this
# public key. Without a usable key its container is left as it is and not started.
files_key='' files_held=''
if [[ ",$apps," == *,files,* ]]; then
  key_file="${HAVEN_FILES_KEY_FILE:-/etc/haven/statement/files.pub}"
  if [[ -f "$key_file" && ! -L "$key_file" ]] && (( $(stat -c '%s' -- "$key_file") <= 1024 )) &&
     [[ "$(head -n 1 -- "$key_file")" == '-----BEGIN PUBLIC KEY-----' ]]; then
    files_key="$(cat -- "$key_file")"
  elif [[ "$1" != down ]]; then
    files_held=1
    printf 'The file browser of persona %s is not started: the key of the Haven sign-in (%s) is missing or unusable. Deploy the auth service first.\n' \
      "$persona" "$key_file" >&2
  fi
fi

exec {lock}>/run/haven-persona-network.lock
flock -x "$lock"
compose=(
  PERSONA_UID="$uid" PERSONA_GID="$gid" PERSONA_DATA_DIR="$data_dir" PERSONA_NETWORK="$network"
  "${route_env[@]}" "${secret_env[@]}"
  # Read by the files definition only. Compose needs a value even for a command
  # that does not start that app; the account step and the key check decide that.
  PERSONA_NAME="$persona" PERSONA_FILES_KEY="${files_key:-unavailable}"
  # Read by the Hermes build only.
  PERSONA_CAPABILITIES="$capabilities"
  # Interpolate only verified persona values. The legacy stack env holds credentials.
  COMPOSE_DISABLE_ENV_FILE=1
  "${docker_cli[@]}" compose
  --project-name "$network"
  --project-directory "$apps_dir"
)
for app in "${services[@]}"; do compose+=(--file "$apps_dir/$app/compose.yml"); done

# #631: the Matrix libraries go only into the image of a persona with an account,
# which the root-only record names. Every verb that can build comes through here.
if [[ "$1" != down && ",$apps," == *,hermes,* ]]; then
  matrix="$(python3 -IB "$script_dir/persona-matrix-hermes.py" layer "$persona")" || {
    # An unreadable record says nothing about who is connected. Keep what this
    # persona last had, so no one loses Matrix or stops; its route stays closed.
    matrix=''
    if "${docker_cli[@]}" image inspect "$network-hermes-matrix" >/dev/null 2>&1; then matrix=on; fi
    printf 'WARNING: the Matrix record is unreadable or unsafe; persona %s is built %s the Matrix libraries, as before.\n' \
      "$persona" "$([[ -n "$matrix" ]] && printf with || printf without)" >&2
  }
  [[ "$matrix" != on ]] || compose+=(--file "$apps_dir/hermes/matrix.yml")
fi

# Check the effective definitions before touching containers or the firewall.
"${local_env[@]}" "${compose[@]}" config --format json |
  "${local_env[@]}" python3 -IB "$script_dir/persona-app-check.py" \
    "$apps" "$uid" "$gid" "$data_dir" "$network" "$userns_base"

prepare_network() {
  local backends
  backends="$("${local_env[@]}" python3 -B "$script_dir/persona-firewall.py" \
    "$network" "$internet" "${route_args[@]}")" || return 1
  [[ "$backends" == "${expected_backends%$'\n'}" ]] ||
    { printf 'Persona firewall reserved an unexpected address.\n' >&2; return 1; }
}

# #695: before the files app starts, its local `admin` account gets a random
# password nobody keeps, and old readable copies of one are removed. A failure
# leaves that app stopped; the other apps still start.
prepare_files() {
  [[ ",$apps," == *,files,* && -z "$files_held" ]] || return 0
  "${local_env[@]}" python3 -IB "$script_dir/persona-files-account.py" start "${data_dir%/*}" "$persona" ||
    files_held=1
}
# The services to start: all of them, without a files app that is held back.
startable() {
  started=()
  local app
  for app in "$@"; do
    [[ "$app" == files && -n "$files_held" ]] || started+=("$app")
  done
}
held_back() {
  [[ -z "$files_held" ]] || { printf 'Persona %s: the file browser was not started.\n' "$persona" >&2; exit 1; }
}

case "$1" in
  down)
    # Removing a disabled app's container never deletes its persona directory.
    "${local_env[@]}" "${compose[@]}" down --remove-orphans
    exit
    ;;
  up)
    "${local_env[@]}" "${compose[@]}" down --remove-orphans
    prepare_network
    ;;
  restart)
    # ADR-0014: restart one app so it reads a changed env file. Verify the
    # firewall in place first, as up does before an app starts. Never stop the
    # other apps or replace the network: if the check fails, nothing starts.
    prepare_network
    [[ "$restart_app" != files ]] || { prepare_files; held_back; }
    "${local_env[@]}" "${compose[@]}" up --detach --no-deps --force-recreate "$restart_app"
    exit
    ;;
  reconcile)
    # Verify the firewall in place so running, unchanged services keep running.
    # Fall back to a full stop only when the network itself must be replaced.
    if ! prepare_network; then
      printf 'Restarting %s to replace its network.\n' "$network" >&2
      "${local_env[@]}" "${compose[@]}" down --remove-orphans
      prepare_network
    fi
    ;;
esac
prepare_files
startable "${services[@]}"
# Compose recreates only changed services and removes disabled apps' containers.
# With nothing to start, no service is named to it: that would mean every one.
if (( ${#started[@]} )); then
  "${local_env[@]}" "${compose[@]}" up --build --detach --remove-orphans "${started[@]}"
fi
for route in "${caddy_routes[@]}"; do
  printf 'Caddy route: %s\n' "$route"
done
held_back
