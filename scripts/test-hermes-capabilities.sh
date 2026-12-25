#!/usr/bin/env bash
# CI only, on the disposable ARM64 runner, after the Hermes smoke build (#602).
# Builds the image with both Finance capabilities and checks it from inside, with
# no network, as the runtime uid. Also checks the plain image is unchanged.
set -euo pipefail
[[ "${GITHUB_ACTIONS:-}" == true ]]
repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
plain="${1:-hermes-nonroot-smoke}"
image=hermes-capabilities
name=hermes-capabilities-ci
trap 'docker rm -f "$name" >/dev/null 2>&1 || true' EXIT

docker run --rm --entrypoint cat "$plain" /etc/hermes/config.yaml | cmp - "$repo/hermes/managed/config.yaml"
docker run --rm --entrypoint sh "$plain" -c '[ ! -e /opt/haven/capabilities ]'
echo "ok   the image without a selection has the tracked managed config and no capability"

docker build --build-arg HAVEN_UID=10001 --build-arg HAVEN_GID=10001 \
  --build-arg HAVEN_CAPABILITIES="finance-calc owl-retirement" -t "$image" "$repo/hermes"

docker run -d --name "$name" --network none --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /root/.hermes:uid=10001,gid=10001,mode=0700 --entrypoint sleep "$image" 1800 >/dev/null
docker cp "$repo/scripts/hermes-capabilities-probe.py" "$name:/tmp/probe.py"
# The lease directories the CMD creates, and one named profile.
docker exec "$name" bash -c 'for l in $(find /opt/hermes-agent/installs -type l -name .leases); do
  mkdir -p "$(readlink "$l")"; done; mkdir -p /root/.hermes/profiles/probe'

docker exec "$name" sh -c '! find /opt/haven -writable -print | grep .'
echo "ok   the runtime uid cannot write to any capability environment"

for home in /root/.hermes /root/.hermes/profiles/probe; do
  for path in webui cron; do
    echo "--- $path, HERMES_HOME=$home"
    docker exec -e HERMES_HOME="$home" "$name" sh -c 'exec "$HERMES_WEBUI_PYTHON" -B /tmp/probe.py "$1"' sh "$path"
  done
done

# doctor's integrity check, against the real image.
# shellcheck source=scripts/lib/secret-guard-integrity.sh
source "$repo/scripts/lib/secret-guard-integrity.sh"
result="$(secret_guard_integrity "$name" "$repo" 0)"
printf '%s\n' "$result"
[[ "$(head -n 1 <<<"$result")" == "ok -" ]]
echo "ok   the integrity check passes with capabilities"
