#!/usr/bin/env bash
# Manage one provisioned persona Compose project from a trusted operator declaration.
set -euo pipefail
export LC_ALL=C

if [[ $# != 1 || ! "$1" =~ ^(up|down|reconcile|internet-on|internet-off)$ ]]; then
  printf 'Usage: persona-hermes.sh {up|down|reconcile|internet-on|internet-off} < persona.env\n' >&2
  exit 1
fi

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
apps_dir="$(cd -- "$script_dir/../persona-apps" && pwd)"
identity="$("$script_dir/provision-persona.sh" --declaration --check)"
docker_cli=(docker --host unix:///var/run/docker.sock)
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

identity_pattern='^persona=([a-z][a-z0-9-]*) uid=([1-9][0-9][0-9]) gid=([1-9][0-9][0-9]) apps=([a-z][a-z0-9,-]*)( internet=(true|false))? data_dir=(/.+)$'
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
network="haven-persona-$persona"
IFS=, read -r -a services <<< "$apps"

case "$1" in
  internet-on) printf 'PERSONA_ID=%s\nPERSONA_APPS=%s\nPERSONA_INTERNET=true\n' "$persona" "$apps"; exit ;;
  internet-off) printf 'PERSONA_ID=%s\nPERSONA_APPS=%s\nPERSONA_INTERNET=false\n' "$persona" "$apps"; exit ;;
esac

# Only the existing FileBrowser route has an approved ingress address. The
# firewall derives the same address from the reserved, non-reused UID.
files_ip='' files_args=()
if [[ ",$apps," == *,files,* ]]; then
  offset=$(( uid * 8 + 2 ))
  files_ip="10.231.$(( offset / 256 )).$(( offset % 256 ))"
  files_args=("$uid")
fi

exec {lock}>/run/haven-persona-network.lock
flock -x "$lock"
local_env=(env -i PATH="$PATH")
compose=(
  PERSONA_UID="$uid" PERSONA_GID="$gid" PERSONA_DATA_DIR="$data_dir" PERSONA_NETWORK="$network"
  PERSONA_FILES_IP="$files_ip"
  # Interpolate only verified persona values. The legacy stack env holds credentials.
  COMPOSE_DISABLE_ENV_FILE=1
  "${docker_cli[@]}" compose
  --project-name "$network"
  --project-directory "$apps_dir"
)
for app in "${services[@]}"; do compose+=(--file "$apps_dir/$app/compose.yml"); done

# Check the effective definitions before touching containers or the firewall.
"${local_env[@]}" "${compose[@]}" config --format json |
  "${local_env[@]}" python3 -IB "$script_dir/persona-app-check.py" \
    "$apps" "$uid" "$gid" "$data_dir" "$network" "$files_ip"

prepare_network() {
  local backend
  backend="$("${local_env[@]}" python3 -B "$script_dir/persona-firewall.py" \
    "$network" "$internet" "${files_args[@]}")" || return 1
  [[ "$backend" == "$files_ip" ]] || { printf 'Persona firewall reserved an unexpected address.\n' >&2; return 1; }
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
# Compose recreates only changed services and removes disabled apps' containers.
"${local_env[@]}" "${compose[@]}" up --build --detach --remove-orphans "${services[@]}"
if [[ -n "$files_ip" ]]; then
  printf 'Caddy route: import persona_files %s %s\n' "$persona" "$files_ip"
fi
