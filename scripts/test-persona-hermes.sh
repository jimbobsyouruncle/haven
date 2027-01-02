#!/usr/bin/env bash
# Run on the disposable ARM runner beside the existing Hermes smoke container.
set -euo pipefail
[[ "${GITHUB_ACTIONS:-}" == true && $EUID == 0 ]]
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
scratch="$(mktemp -d)"
export HAVEN_ENV_FILE="$scratch/haven.env"
# #504: new personas need the host marker; this runner fixture has no ext4 encryption,
# so it uses the test-only plaintext fixture flag.
export HAVEN_PERSONA_ENCRYPTION_TEST=1
persona="hermes-ci"
project="haven-persona-$persona"
declaration="$scratch/persona.env"
printf 'HAVEN_DATA_DIR=%s\n' "$scratch" > "$HAVEN_ENV_FILE"
printf 'PERSONA_ID=%s\nPERSONA_APPS=hermes,files,sample-web\nPERSONA_INTERNET=false\n' "$persona" > "$declaration"
# #695: a made-up key of the Haven sign-in. The runner has no auth service.
openssl ecparam -name secp384r1 -genkey -noout -out "$scratch/files.key"
openssl pkey -in "$scratch/files.key" -pubout -out "$scratch/files.pub"
export HAVEN_FILES_KEY_FILE="$scratch/files.pub"

cleanup() {
  "$script_dir/persona-hermes.sh" down < "$declaration" || true
  docker image rm "$project-hermes-matrix" >/dev/null 2>&1 || true
  docker network rm "$project" >/dev/null 2>&1 || true
  rm -rf -- "$scratch"
}
trap cleanup EXIT

identity="$("$script_dir/provision-persona.sh" --declaration < "$declaration")"
expected_uid="$(sed -E 's/^persona=[^ ]+ uid=([0-9]+) .*/\1/' <<< "$identity")"

wait_for_webui() {
  local target="${2:-http://127.0.0.1:8501/}"
  for _ in {1..30}; do
    if docker exec "$1" curl --fail --silent --max-time 2 "$target" >/dev/null; then
      return 0
    fi
    [[ "$(docker inspect -f '{{.State.Running}}' "$1")" == true ]] || break
    sleep 2
  done
  printf 'WebUI %s was unavailable from %s\n' "$target" "$1" >&2
  return 1
}
verify_mounts() {
  docker inspect "$1" | jq -e --arg base "$scratch/${persona}_data" '
    .[0].Mounts | sort_by(.Destination) | map([.Type, .Source, .Destination]) ==
    [
      ["bind", ($base + "/persona"), "/root/.hermes"],
      ["bind", ($base + "/projects"), "/root/workspace"]
    ]' >/dev/null
}

container_id() {
  docker ps -q --filter "label=com.docker.compose.project=$project" \
    --filter "label=com.docker.compose.service=$1"
}

"$script_dir/persona-hermes.sh" up < "$declaration" | tee "$scratch/up.out"
first="$(container_id hermes)"
files="$(container_id files)"
sample="$(container_id sample-web)"
[[ -n "$files" && -n "$sample" ]]
# Every reviewed route, Hermes' WebUI included, gets the reserved address the
# launcher prints.
for route in "persona_files_signed files $files 8080" "persona_app sample $sample 8000" "persona_app hermes $first 8501"; do
  read -r snippet host id port <<< "$route"
  address="$(docker inspect -f "{{(index .NetworkSettings.Networks \"$project\").IPAddress}}" "$id")"
  grep -qx "Caddy route: import $snippet $persona $host $address $port" "$scratch/up.out"
done
wait_for_webui "$first"
# The first-run wizard is skipped without opening the WebUI's local-only gate.
docker exec "$first" curl --fail --silent --max-time 15 \
  http://127.0.0.1:8501/api/onboarding/status | jq -e '.completed == true' >/dev/null
docker inspect "$first" | jq -e '.[0].Config.Env | map(split("=")[0]) as $names |
  ($names | index("HERMES_WEBUI_SKIP_ONBOARDING")) and
  ($names | index("HERMES_WEBUI_ONBOARDING_OPEN") | not) and
  ($names | index("HERMES_WEBUI_TRUST_FORWARDED_FOR") | not)' >/dev/null
wait_for_webui "$first" http://files:8080/health

# #695: the real file browser, asked by another app of the same persona.
statement() {  # GROUP SUBJECT SECONDS
  python3 -IB - "$scratch/files.key" "$@" <<'PY'
import base64, json, subprocess, sys, time
key, group, subject, seconds = sys.argv[1:]
def b64(raw): return base64.urlsafe_b64encode(raw).rstrip(b'=').decode()
claims = {'sub': subject, 'groups': [group], 'exp': int(time.time()) + int(seconds)}
head = b64(b'{"alg":"ES384","typ":"JWT"}') + '.' + b64(json.dumps(claims).encode())
der = subprocess.run(['openssl', 'dgst', '-sha384', '-sign', key], input=head.encode(),
                     capture_output=True, check=True).stdout
at, raw = 2, b''
for _ in range(2):
    size = der[at + 1]
    raw += der[at + 2:at + 2 + size].lstrip(b'\0').rjust(48, b'\0')
    at += 2 + size
print(head + '.' + b64(raw))
PY
}
answer() {  # HEADER [PATH] [METHOD]
  docker exec "$first" curl --silent --output /dev/null --write-out '%{http_code}' --max-time 10 \
    --request "${3:-GET}" --header "$1" "http://files:8080${2:-/api/resources?source=folder&path=/}"
}
signed() { answer "X-Haven-Files: $(statement "$@")"; }
[[ "$(answer 'X-Nothing: 1')" == 401 ]]
[[ "$(signed "files-$persona" haven-owner 60)" == 200 ]]
[[ "$(signed files-other haven-owner 60)" == 403 ]]
[[ "$(signed "files-$persona" haven-owner -5)" =~ ^40[13]$ ]]
[[ "$(signed "files-$persona" admin 60)" == 401 ]]
for guess in admin '' password; do
  [[ "$(answer "X-Password: $guess" '/api/auth/login?username=admin' POST)" =~ ^40[13]$ ]]
done
# No readable password in the persona's data, and none generated in the log.
[[ ! -e "$scratch/${persona}_data/.secrets" ]]
files_log="$(docker logs "$files" 2>&1)"
[[ "$files_log" != *'Generated initial'* ]]
# The account tool as the deploy, doctor and the launcher call it, unstubbed, with
# real Docker and the real key tool, on a made-up leftover of an earlier release.
account() { python3 -IB "$script_dir/persona-files-account.py" "$@"; }
secrets="$scratch/${persona}_data/.secrets"
install -d -m 0700 "$secrets"
# Root-only, as the earlier release wrote it: provisioning refuses any other mode.
install -m 0600 /dev/null "$secrets/files-admin-password"
printf 'made-up-old-password\n' > "$secrets/files-admin-password"
status=0; account check "$scratch" || status=$?
(( status == 1 ))
status=0; found="$(account sweep "$scratch")" || status=$?
(( status == 1 )) && [[ "$found" == *'its file browser is running'* ]]
# The start stops the running container by its Compose labels before it acts.
"$script_dir/persona-hermes.sh" restart files < "$declaration"
[[ ! -e "$secrets/files-admin-password" && -n "$(container_id files)" && "$(container_id files)" != "$files" ]]
files="$(container_id files)"
account check "$scratch"
account sweep "$scratch"

# The deploy step as the host runs it: reconcile, launcher, account tool and route
# writer, on what an earlier release left. Only the proxy, which this runner does
# not have, is stood in for: its validate and reload, and the signed-out check.
mkdir -p "$scratch/shim" "$scratch/declarations" "$scratch/caddy/persona-files"
chmod 0755 "$scratch/declarations" "$scratch/caddy" "$scratch/caddy/persona-files"
cat > "$scratch/shim/docker" <<EOF
#!/usr/bin/env bash
if [[ "\${3:-} \${4:-}" == 'exec haven-proxy' ]]; then
  [[ "\$5" != printenv ]] || echo haven.test
  exit 0
fi
exec "$(command -v docker)" "\$@"
EOF
printf '#!/bin/sh\nprintf "302 https://haven.test/auth/login?next=x"\n' > "$scratch/shim/curl"
chmod 0755 "$scratch/shim/docker" "$scratch/shim/curl"
install -m 0600 "$declaration" "$scratch/declarations/$persona.env"
route="$scratch/caddy/persona-files/$persona.caddy"
printf 'import persona_app %s files 10.0.0.2 8080\n' "$persona" > "$route"
# A running persona, and an unencrypted archive of it, each with a readable copy.
archive="$scratch/persona-archive/$persona-20270101T000000Z"
old="$archive/${persona}_data"
install -d -m 0700 "$archive" "$old" "$old/.secrets"
install -d -o "$expected_uid" -g "$(stat -c %g "$scratch/${persona}_data/files")" "$old/files" "$old/projects"
printf 'key=none\n' > "$archive/ARCHIVE"
for copy in "$secrets" "$old/.secrets"; do
  install -m 0600 /dev/null "$copy/files-admin-password"
  printf 'made-up-old-password\n' > "$copy/files-admin-password"
done
deploy="$(PATH="$scratch/shim:$PATH" HAVEN_PERSONA_DECLARATIONS="$scratch/declarations" \
  "$script_dir/persona-reconcile.sh")"
printf '%s\n' "$deploy"
[[ "$deploy" == *'old file browser password replaced'* ]]
[[ ! -e "$secrets/files-admin-password" && ! -e "$old/.secrets/files-admin-password" ]]
files="$(container_id files)"
[[ -n "$files" ]]
address="$(docker inspect -f "{{(index .NetworkSettings.Networks \"$project\").IPAddress}}" "$files")"
grep -qx "import persona_files_signed $persona files $address 8080" "$route"
account check "$scratch"
rm -rf -- "$scratch/persona-archive"
# The reconcile rebuilds from cache and may replace the containers, as a deploy
# does. The checks below go on with the ones that run now.
first="$(container_id hermes)"
sample="$(container_id sample-web)"
[[ -n "$first" && -n "$sample" ]]
wait_for_webui "$first"
wait_for_webui hermes-nonroot-smoke
verify_mounts "$first"
[[ "$(docker exec "$first" id -u)" == "$expected_uid" ]]
docker exec "$first" sh -c 'printf retained >/root/.hermes/persona-smoke'
docker exec "$first" sh -c 'printf shared >/root/workspace/persona-shared'
[[ "$(docker exec "$files" cat /folder/persona-shared)" == shared ]]
# The synthetic second app serves the shared folder read-only on the persona bridge.
wait_for_webui "$first" http://sample-web:8000/persona-shared
[[ "$(docker exec "$first" curl --fail --silent http://sample-web:8000/persona-shared)" == shared ]]
if docker exec "$sample" sh -c ': >/shared/sample-web-write' 2>/dev/null; then
  printf 'sample-web could write the shared folder\n' >&2
  exit 1
fi
docker exec "$files" sh -c 'printf companion >/folder/persona-shared'
[[ "$(docker exec "$first" cat /root/workspace/persona-shared)" == companion ]]
docker exec hermes-nonroot-smoke test ! -e /root/.hermes/persona-smoke
"$script_dir/persona-hermes.sh" up < "$declaration"
second="$(container_id hermes)"
[[ -n "$second" && "$first" != "$second" ]]
wait_for_webui "$second"
verify_mounts "$second"
[[ "$(docker exec "$second" cat /root/.hermes/persona-smoke)" == retained ]]
[[ "$(docker exec "$(container_id files)" cat /folder/persona-shared)" == companion ]]
wait_for_webui hermes-nonroot-smoke

# Disabling the second app removes only its container and keeps its directory.
printf 'PERSONA_ID=%s\nPERSONA_APPS=hermes,files\nPERSONA_INTERNET=false\n' "$persona" > "$declaration"
"$script_dir/persona-hermes.sh" reconcile < "$declaration"
[[ -z "$(container_id sample-web)" && "$(container_id hermes)" == "$second" ]]
[[ -d "$scratch/${persona}_data/sample-web" ]]
[[ "$(docker exec "$second" cat /root/workspace/persona-shared)" == companion ]]

# #631: the real Compose merge of the Matrix overlay and the real image names,
# with a synthetic record that names this persona. Only the launcher's image
# choice reads it: the launcher runs the firewall under env -i, so the firewall
# keeps reading /etc/haven/matrix, which this runner does not have. Its rules are
# those of the runs above; test-persona-network.sh covers the Matrix route.
[[ ! -e /etc/haven/matrix/profiles.json ]]
export HAVEN_MATRIX_TEST=1 HAVEN_MATRIX_STATE="$scratch/matrix"
record="$HAVEN_MATRIX_STATE/profiles.json"
install -d -m 0755 "$HAVEN_MATRIX_STATE"
printf '{"version":1,"accounts":{"ci":{"persona":"%s","profile":"default"}}}\n' "$persona" > "$record"
chmod 0600 "$record"
image_name() {
  local name
  name="$(docker inspect -f '{{.Config.Image}}' "$(container_id hermes)")"
  printf '%s\n' "${name%:latest}"
}
image_id() { docker inspect -f '{{.Image}}' "$(container_id hermes)"; }
matrix_imports() {
  docker exec -w /opt/hermes-agent "$(container_id hermes)" /opt/hermes-agent/.hermes/venv/bin/python -B -c '
import mautrix, olm
from plugins.platforms.matrix.adapter import MatrixAdapter
assert MatrixAdapter._haven_guarded'
}
plain_id="$(image_id)"
[[ "$(image_name)" == "$project-hermes" ]]

# The build reuses every layer below the Matrix one from the runs above.
SECONDS=0
"$script_dir/persona-hermes.sh" reconcile < "$declaration"
printf 'The Matrix image build and start took %ss.\n' "$SECONDS"
[[ "$(image_name)" == "$project-hermes-matrix" ]]
wait_for_webui "$(container_id hermes)"
matrix_imports
matrix_id="$(image_id)"
before="$(container_id hermes)"

"$script_dir/persona-hermes.sh" restart hermes < "$declaration"
[[ "$(container_id hermes)" != "$before" ]]
[[ "$(image_name)" == "$project-hermes-matrix" && "$(image_id)" == "$matrix_id" ]]
wait_for_webui "$(container_id hermes)"

printf '{"version":1,"accounts":{}}\n' > "$record"
"$script_dir/persona-hermes.sh" reconcile < "$declaration"
[[ "$(image_name)" == "$project-hermes" && "$(image_id)" == "$plain_id" ]]
wait_for_webui "$(container_id hermes)"
if matrix_imports 2>/dev/null; then
  printf 'The plain image still has the Matrix libraries\n' >&2
  exit 1
fi
[[ "$(docker exec "$(container_id hermes)" cat /root/.hermes/persona-smoke)" == retained ]]
printf 'The Matrix image selection checks passed.\n'

# #695 rollback: an earlier release starts this database with password sign-in on
# and no password configured. The account made above keeps it from generating one.
files_image="$(docker inspect -f '{{.Config.Image}}' "$(container_id files)")"
"$script_dir/persona-hermes.sh" down < "$declaration"
cat > "$scratch/earlier.yaml" <<'EOF'
http:
  port: 8080
server:
  cacheDir: /home/filebrowser/data/tmp
  sources:
    - path: /folder
      config:
        defaultEnabled: true
EOF
chmod 0644 "$scratch/earlier.yaml"
state="$scratch/${persona}_data"
earlier="$(docker run --detach --network none \
  --user "$(stat -c %u "$state/files"):$(stat -c %g "$state/files")" \
  --env FILEBROWSER_CONFIG=/etc/haven-filebrowser.yaml \
  --volume "$state/projects:/folder" --volume "$state/files:/home/filebrowser/data" \
  --volume "$scratch/earlier.yaml:/etc/haven-filebrowser.yaml:ro" "$files_image")"
for _ in {1..30}; do
  docker exec "$earlier" curl --fail --silent --max-time 2 http://127.0.0.1:8080/health >/dev/null && break
  sleep 2
done
docker exec "$earlier" curl --fail --silent --max-time 2 http://127.0.0.1:8080/health >/dev/null
generated=0
earlier_log="$(docker logs "$earlier" 2>&1)"
[[ "$earlier_log" != *'Generated initial'* ]] || generated=1
docker rm --force "$earlier" >/dev/null
(( generated == 0 ))
printf 'The file browser sign-in checks passed.\n'
