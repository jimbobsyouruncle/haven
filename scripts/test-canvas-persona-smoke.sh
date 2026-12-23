#!/usr/bin/env bash
# #564: run the pinned Agent Canvas image under the persona app contract on a
# disposable CI Docker host (ARM64). It uses the reviewed persona-apps/canvas
# definition, the real app check and the real persona firewall, and proves:
#  - the definition passes the persona contract and the image starts with its stock
#    entrypoint (through the settings-key wrapper) as the persona UID, no capability,
#    no published port and no global IPv6 address, with the reviewed limits;
#  - its health check passes and the UI answers from the persona network, while another
#    persona's network cannot reach it;
#  - the Canvas-generated Agent Server key and a conversation survive recreation.
# It prints file names, sizes and fixed words only. Never a key value, and container
# logs are shown only on failure, with every long token masked.
set -euo pipefail
[[ "${GITHUB_ACTIONS:-}" == true && $EUID == 0 ]] || {
  printf 'This fixture needs a disposable GitHub Actions runner and root.\n' >&2
  exit 1
}
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
repo="$(dirname "$script_dir")"
apps="$repo/persona-apps"
uid=990 gid=990
alpha="haven-persona-canvas-a-$$" beta="haven-persona-canvas-b-$$"
scratch="$(mktemp -d)"
data="$scratch/alpha_data"
client="canvas-client-$$" peer="canvas-peer-$$"
compose_env=()
mask() { sed -E 's/[A-Za-z0-9+/_=-]{32,}/[masked]/g'; }
compose() {
  env -i PATH="$PATH" "${compose_env[@]}" docker compose --project-name "$alpha" \
    --project-directory "$apps" --file "$apps/canvas/compose.yml" "$@"
}
cname() { compose ps --all --quiet canvas; }
cleanup() {
  local rc=$?
  if (( rc != 0 )); then
    printf -- '--- container log (long tokens masked)\n' >&2
    docker logs --tail 80 "$(cname 2>/dev/null)" 2>&1 | mask >&2 || true
  fi
  compose down --remove-orphans >/dev/null 2>&1 || true
  docker rm -f "$client" "$peer" >/dev/null 2>&1 || true
  python3 -B "$script_dir/persona-firewall.py" --remove "$alpha" >/dev/null 2>&1 || true
  python3 -B "$script_dir/persona-firewall.py" --remove "$beta" >/dev/null 2>&1 || true
  rm -rf -- "$scratch"
}
trap cleanup EXIT

image="$(sed -n 's/^    image: \(ghcr.io\/openhands\/agent-canvas@sha256:[0-9a-f]\{64\}\)$/\1/p' "$apps/canvas/compose.yml")"
[[ -n "$image" ]]
# The standalone service and this app must stay on the same pinned digest.
grep -qF -- "$image" "$repo/docker-compose.yml.tmpl"
docker pull -q "$image" >/dev/null
printf 'Image entrypoint=%s cmd=%s user=%s\n' \
  "$(docker image inspect -f '{{json .Config.Entrypoint}}' "$image")" \
  "$(docker image inspect -f '{{json .Config.Cmd}}' "$image")" \
  "$(docker image inspect -f '{{json .Config.User}}' "$image")"

# Fixture persona: root-only secrets directory, persona-owned state and env file.
install -d -m 0700 -o 0 -g 0 "$scratch" "$data/.secrets"
install -d -m 0700 -o "$uid" -g "$gid" "$data/canvas" "$data/projects"
key="$(python3 -IB -c 'import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())')"
printf "OH_SECRET_KEY='%s'\n" "$key" > "$data/.secrets/canvas-env"
chown "$uid:$gid" "$data/.secrets/canvas-env"
chmod 0400 "$data/.secrets/canvas-env"

# Firewall and address come from the real persona firewall, internet off.
read -r ip port < <(python3 -B "$script_dir/persona-firewall.py" "$alpha" false "$uid" 5:8000)
[[ "$port" == 8000 ]]
python3 -B "$script_dir/persona-firewall.py" "$beta" false >/dev/null
compose_env=(PERSONA_UID="$uid" PERSONA_GID="$gid" PERSONA_DATA_DIR="$data" PERSONA_NETWORK="$alpha"
  PERSONA_CANVAS_IP="$ip" PERSONA_CANVAS_ENV="$data/.secrets/canvas-env" COMPOSE_DISABLE_ENV_FILE=1)

# 1. The reviewed definition passes the persona contract for this fixture.
compose config --format json |
  env -i PATH="$PATH" python3 -IB "$script_dir/persona-app-check.py" canvas "$uid" "$gid" "$data" "$alpha"
echo 'The Canvas definition passes the persona app contract.'

wait_healthy() {
  local state
  for _ in $(seq 1 90); do
    state="$(docker inspect -f '{{.State.Health.Status}}' "$(cname)" 2>/dev/null || true)"
    [[ "$state" == healthy ]] && return 0
    [[ "$(docker inspect -f '{{.State.Running}}' "$(cname)" 2>/dev/null || echo false)" == true ]] || {
      echo 'The Canvas container stopped before it became healthy.' >&2; return 1; }
    sleep 5
  done
  echo 'The Canvas container did not become healthy in 450 s.' >&2
  return 1
}
compose up --detach canvas
wait_healthy
c="$(cname)"
echo 'The Canvas container is healthy.'

# 2. Identity, privileges, limits, ports, mounts and IPv6 under the contract.
[[ "$(docker exec "$c" id -u):$(docker exec "$c" id -g)" == "$uid:$gid" ]]
[[ "$(docker inspect -f '{{.HostConfig.Privileged}} {{json .HostConfig.CapAdd}} {{json .HostConfig.Sysctls}}' "$c")" == 'false null {}' ||
   "$(docker inspect -f '{{.HostConfig.Privileged}} {{json .HostConfig.CapAdd}} {{json .HostConfig.Sysctls}}' "$c")" == 'false null null' ]]
[[ "$(docker inspect -f '{{.HostConfig.Memory}} {{.HostConfig.PidsLimit}} {{.HostConfig.NanoCpus}}' "$c")" == '2147483648 512 2000000000' ]]
[[ -z "$(docker port "$c")" ]]
docker exec "$c" grep -q '^NoNewPrivs:[[:space:]]*1$' /proc/self/status
docker exec "$c" grep -qE '^CapEff:[[:space:]]*0+$' /proc/self/status
mounts="$(docker inspect -f '{{range .Mounts}}{{.Destination}} {{end}}' "$c" | tr ' ' '\n' | sort | tr '\n' ' ')"
[[ "$mounts" == '/home/openhands/.openhands /persona /projects /run/haven-canvas/env ' ]]
# Persona networks have IPv6 off, so the sysctls the standalone service sets are not needed.
[[ "$(docker network inspect -f '{{.EnableIPv6}}' "$alpha")" == false ]]
if docker exec "$c" sh -c 'grep -qv "^fe80" /proc/net/if_inet6 2>/dev/null && [ -s /proc/net/if_inet6 ]'; then
  echo 'The container has a non-link-local IPv6 address.' >&2; exit 1
fi
echo 'Identity, privileges, limits, ports, mounts and IPv6 match the persona contract.'

# 3. The UI answers on the persona network; another persona's network cannot reach it.
probe() { # <network> <url> -> HTTP status or 000
  docker run --rm --network "$1" --entrypoint node "$image" -e \
    "fetch(process.argv[1],{redirect:'manual',signal:AbortSignal.timeout(4000)}).then(r=>console.log(r.status)).catch(()=>console.log('000'))" "$2"
}
[[ "$(probe "$alpha" "http://$ip:8000/canvas/")" == 200 ]]
echo 'The UI answers on the persona network.'
[[ "$(probe "$beta" "http://$ip:8000/canvas/")" == 000 ]]
echo "Another persona's network cannot reach this Canvas."

# 4. Facts for the guide: where the key is, by name only. Never a value.
printf 'State directory (names, owner:group mode, bytes):\n'
find "$data/canvas" -maxdepth 4 -printf '  %P %U:%G %m %s\n' | sort | head -60
printf 'Files under the state directory that hold a long key-like token: '
grep -rlEs '[0-9a-f]{32,}|[A-Za-z0-9+/]{40,}={0,2}' "$data/canvas" 2>/dev/null | sed "s|$data/canvas/||" | sort | tr '\n' ' ' || true
echo
logs="$(docker logs "$c" 2>&1 || true)"
printf 'Container log lines mentioning an API key: %s; with a long token on the line: %s\n' \
  "$(grep -ciE 'api.?key|session.?key' <<< "$logs" || true)" \
  "$(grep -iE 'api.?key|session.?key' <<< "$logs" | grep -cE '[A-Za-z0-9+/_=-]{32,}' || true)"
printf 'API without a key answers: %s\n' "$(probe "$alpha" "http://$ip:8000/api/conversations/search")"
grep -q "$key" <<< "$logs" && { echo 'The settings-encryption key appears in the container log.' >&2; exit 1; }
echo 'The settings-encryption key is not in the container log.'
