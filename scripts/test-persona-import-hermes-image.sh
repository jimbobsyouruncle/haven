#!/usr/bin/env bash
# #563 acceptance: with the PINNED Hermes image, a copied job fires once from the
# persona and never from the source. Also proves the pinned gateway serves a named
# profile that sits beside default, which the import relies on (ADR-0003).
#
#   sudo bash scripts/test-persona-import-hermes-image.sh IMAGE
#
# IMAGE is an image built from hermes/Dockerfile (CI passes the one the smoke job
# just built). Needs root, Docker and about six minutes. Synthetic data only:
# a no-model, script-only job, no network, no key and no host path outside a
# scratch directory. Containers are named and removed by this script alone.
#
# Not run on a machine without Docker. Outside CI that prints NOT RUN and exits
# 0, so a missing runtime is never mistaken for a pass; in CI it is a failure.
set -euo pipefail
export LC_ALL=C

script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
image="${1:-${HAVEN_HERMES_IMAGE:-}}"
[[ -n "$image" ]] || { printf 'Usage: test-persona-import-hermes-image.sh IMAGE\n' >&2; exit 2; }
if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  if [[ "${GITHUB_ACTIONS:-}" == true ]]; then printf 'FAIL: Docker is not available in CI.\n' >&2; exit 1; fi
  printf 'NOT RUN: no Docker daemon here. This test needs the pinned Hermes image.\n'
  exit 0
fi
(( EUID == 0 )) || { printf 'Run as root: the import changes file ownership.\n' >&2; exit 1; }

uid=10001 gid=10001
scratch="$(mktemp -d /tmp/haven-import-image.XXXXXXXX)"
chmod 0755 "$scratch"
source_name="haven-import-source-$$" persona_name="haven-import-persona-$$"
cleanup() {
  docker rm -f "$source_name" "$persona_name" >/dev/null 2>&1 || true
  rm -rf -- "$scratch"
}
trap cleanup EXIT

hermes_data="$scratch/data/hermes_data"
persona_data="$scratch/data/ciso_data"
mkdir -p "$hermes_data/profiles/ciso/scripts" "$persona_data/persona" "$persona_data/projects"
chmod 0700 "$persona_data"
chown -R "$uid:$gid" "$scratch/data/hermes_data" "$persona_data/persona"
# The container path of the profile is the same in both places: that is why the
# profile keeps its name (ADR-0003), and a job may name this absolute path.
fires=/root/.hermes/profiles/ciso/fires.log
printf '#!/bin/sh\necho fired >> %s\n' "$fires" > "$hermes_data/profiles/ciso/scripts/fixture-job.sh"
chmod 0755 "$hermes_data/profiles/ciso/scripts/fixture-job.sh"
chown "$uid:$gid" "$hermes_data/profiles/ciso/scripts/fixture-job.sh"

# Author the job with the image's own scheduler code, so the record is exactly
# what this Hermes writes. A script-only job needs no model, key or network.
docker run --rm --user "$uid:$gid" --cap-drop ALL --security-opt no-new-privileges --network none \
  -e HERMES_HOME=/root/.hermes/profiles/ciso -e PYTHONPATH=/opt/hermes-agent \
  -v "$hermes_data:/root/.hermes" "$image" \
  /opt/hermes-agent/.hermes/venv/bin/python -c '
from cron.jobs import create_job
job = create_job(prompt="fixture job", schedule="in 2m", name="fixture once", script="fixture-job.sh",
                 no_agent=True, deliver="local")
print("created", job["name"])
'

# Import into the persona with the real worker (root: real chown to the persona identity).
python3 -IB "$script_dir/persona-import-hermes-profile.py" apply \
  --hermes-data "$hermes_data" --persona-data "$persona_data" --persona ciso --profile ciso \
  --uid "$uid" --gid "$gid" --claim-wait 0 --accept-warnings

python3 - "$hermes_data" "$persona_data" <<'PY'
import json, pathlib, sys
src, dst = (pathlib.Path(p) for p in sys.argv[1:])
def runnable(j):
    return bool(j.get('enabled', True)) and j.get('state') != 'paused' and not j.get('paused_at')
a = json.loads((src / 'profiles/ciso/cron/jobs.json').read_text())['jobs']
b = json.loads((dst / 'persona/profiles/ciso/cron/jobs.json').read_text())['jobs']
assert len(a) == len(b) == 1, (len(a), len(b))
assert not runnable(a[0]) and (src / 'profiles/ciso/gateway.parked').exists(), 'source is still live'
assert runnable(b[0]) and not (dst / 'persona/profiles/ciso/gateway.parked').exists(), 'persona job is not live'
print('before start: source paused and parked, persona job live')
PY

run_gateway() { # NAME DATA_DIR
  docker run -d --name "$1" --user "$uid:$gid" --cap-drop ALL --security-opt no-new-privileges \
    --network none -v "$2:/root/.hermes" "$image" >/dev/null
}
run_gateway "$source_name" "$hermes_data"
run_gateway "$persona_name" "$persona_data/persona"

# The job runs in about two minutes. Wait for the persona to fire it.
deadline=$((SECONDS + 420))
while [[ ! -s "$persona_data/persona/profiles/ciso/fires.log" ]]; do
  (( SECONDS < deadline )) || {
    printf 'FAIL: the persona never fired the copied job.\n' >&2
    docker logs --tail 40 "$persona_name" >&2 || true
    exit 1
  }
  for name in "$source_name" "$persona_name"; do
    [[ "$(docker inspect -f '{{.State.Running}}' "$name")" == true ]] || {
      printf 'FAIL: container %s stopped.\n' "$name" >&2; docker logs --tail 40 "$name" >&2 || true; exit 1; }
  done
  sleep 5
done
# Give both gateways at least one more tick, so a second firing from either would show.
sleep 100

persona_fires="$(wc -l < "$persona_data/persona/profiles/ciso/fires.log")"
if [[ "$persona_fires" != 1 ]]; then printf 'FAIL: the persona fired the job %s times.\n' "$persona_fires" >&2; exit 1; fi
if [[ -e "$hermes_data/profiles/ciso/fires.log" ]]; then
  printf 'FAIL: the source fired the job.\n' >&2; exit 1
fi
python3 - "$hermes_data" "$persona_data" <<'PY'
import json, pathlib, sys
src, dst = (pathlib.Path(p) for p in sys.argv[1:])
a = json.loads((src / 'profiles/ciso/cron/jobs.json').read_text())['jobs'][0]
rest = json.loads((dst / 'persona/profiles/ciso/cron/jobs.json').read_text())['jobs']
assert (a.get('repeat') or {}).get('completed', 0) == 0, 'the source recorded a run'
# A finished one-shot may stay as a completed record or be removed; either way it ran once.
assert not rest or rest[0].get('state') == 'completed' or (rest[0].get('repeat') or {}).get('completed', 0) == 1, \
    'the persona did not record exactly one run'
print('persona ran the copied job once; the source ran it zero times')
PY
printf 'PASS: the pinned image fired the copied job once from the persona and not from the source.\n'
