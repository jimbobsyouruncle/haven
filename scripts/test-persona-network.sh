#!/usr/bin/env bash
# Run only on a disposable CI Docker host. The firewall remains until teardown
# of the runner, and the synthetic published listener is removed on exit.
set -euo pipefail
[[ "${GITHUB_ACTIONS:-}" == true && $EUID == 0 ]] || {
  printf 'This fixture needs a disposable GitHub Actions runner and root.\n' >&2
  exit 1
}
script_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
caddy_image='caddy:2.11.9-alpine@sha256:003a97808e781aa9f7e75cc2f43d34d461099031faf5e20faefb9f61126836f0'
alpha="haven-persona-test-a-$$"
beta="haven-persona-test-b-$$"
client="client-$$"
server="server-$$"
webui="webui-$$"
peer="peer-$$"
published="published-$$"
synapse="synapse-$$"
hermes="hermes-$$"
proxy="proxy-$$"
auth="auth-$$"
proxy_net="haven-persona-proxy"
auth_net="auth-net-$$"
scratch="$(mktemp -d)"

cleanup() {
  docker rm -f "$client" "$server" "$webui" "$peer" "$published" "$synapse" "$hermes" "$proxy" "$auth" >/dev/null 2>&1 || true
  docker network rm "$alpha" "$beta" "$proxy_net" "$auth_net" >/dev/null 2>&1 || true
  rm -rf -- "$scratch"
}
trap cleanup EXIT

launch_http() {
  docker run -d --name "$1" "${@:2}" --entrypoint /bin/sh "$caddy_image"  \
    -c 'mkdir -p /tmp/www && echo ready >/tmp/www/index.html && exec caddy file-server --listen :8080 --root /tmp/www' >/dev/null
}
launch_client() {
  docker run -d --name "$client" --network "$alpha" --dns 1.1.1.1 --dns 1.0.0.1  \
    --entrypoint /bin/sh "$caddy_image" -c 'exec sleep 120' >/dev/null
}
request() {
  docker exec "$client" wget -q -T 4 -O /dev/null "$1"
}
deny() {
  if request "$1"; then
    printf 'Unexpected access to %s\n' "$1" >&2
    exit 1
  fi
}
same_persona() {
  for _ in {1..5}; do
    if request "http://$server:8080"; then return 0; fi
    sleep 1
  done
  return 1
}

docker pull "$caddy_image" >/dev/null
python3 -B "$script_dir/persona-firewall.py" "$alpha" true
python3 -B "$script_dir/persona-firewall.py" "$beta" true
launch_http "$server" --network "$alpha"
launch_http "$peer" --network "$beta"
launch_http "$published" -p 8080
launch_client
same_persona
request "https://github.com/"
peer_ip="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$peer")"
gateway="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.Gateway}}{{end}}' "$client")"
published_port="$(docker inspect -f '{{(index (index .NetworkSettings.Ports "8080/tcp") 0).HostPort}}' "$published")"
docker run --rm --network "$beta" --entrypoint wget "$caddy_image" -q -T 4 -O /dev/null "http://$peer:8080"
curl --fail --silent --retry 3 --retry-connrefused "http://127.0.0.1:$published_port/" >/dev/null
deny "http://$peer_ip:8080"
deny "http://$gateway:$published_port"

docker rm -f "$client" "$server" >/dev/null
# Reviewed routes: FileBrowser's slot and port, a second WebUI port and the
# Hermes WebUI slot and the Agent Canvas slot (no backend runs there; the
# addresses must still derive).
routes="$(python3 -B "$script_dir/persona-firewall.py" "$alpha" false 900 2:8080 3:8000 4:8501 5:8000)"
[[ "$routes" == "10.231.120.66 8080"$'\n'"10.231.120.67 8000"$'\n'"10.231.120.68 8501"$'\n'"10.231.120.69 8000" ]]
backend=10.231.120.66 webui_ip=10.231.120.67
cat > "$scratch/backend.caddy" <<'EOF'
:8080 {
	header +Set-Cookie "haven_auth=blocked; Domain=fixture.test; Path=/; Secure; HttpOnly"
	header +Set-Cookie "filebrowser_quantum_jwt=kept; Path=/; Secure"
	respond "upstream cookies: {http.request.header.Cookie}"
}
EOF
docker run -d --name "$server" --network "$alpha" --ip "$backend" \
  -v "$scratch/backend.caddy:/etc/caddy/Caddyfile:ro" "$caddy_image" >/dev/null
# The second WebUI also listens on a port its route does not declare.
cat > "$scratch/webui.caddy" <<'EOF'
:8000, :9000 {
	header +Set-Cookie "haven_auth=blocked; Domain=fixture.test; Path=/; Secure; HttpOnly"
	respond "webui cookies: {http.request.header.Cookie} authorization: {http.request.header.Authorization}"
}
EOF
docker run -d --name "$webui" --network "$alpha" --ip "$webui_ip" \
  -v "$scratch/webui.caddy:/etc/caddy/Caddyfile:ro" "$caddy_image" >/dev/null
launch_client
same_persona
deny "https://github.com/"
deny 'http://1.1.1.1/'
deny "http://$peer_ip:8080"

for target in "$backend:8080" "$webui_ip:8000"; do
  if docker exec "$peer" wget -q -T 4 -O /dev/null "http://$target"; then
    printf 'Peer reached the internet-off route endpoint %s\n' "$target" >&2
    exit 1
  fi
done

# Reuse the production wildcard route and cookie handling. The fixture issues
# its own wildcard certificate and uses a real Haven auth verifier.
repo="$(dirname "$script_dir")"
(
  # shellcheck source=scripts/lib/tls.sh
  source "$script_dir/lib/tls.sh"
  tls_render_to_file "$repo/status/Caddyfile.tmpl" "on auth matrix matrixroute" "$scratch/rendered"
)
for section in trusted_only secure_headers drop_haven_headers auth same_origin_guard page_request dead_app dead_end hub_on_404 \
  persona_headers persona_proxy persona_files persona_app; do
  sed -n "/^(${section}) {$/,/^}$/p" "$scratch/rendered"
done > "$scratch/proxy.caddy"
cat >> "$scratch/proxy.caddy" <<'EOF'
(tls_dns) {
	tls internal
}
http://:8010 {
	respond "another port"
}
EOF
# shellcheck disable=SC2016 # Match the literal Caddy environment placeholder.
sed -n -e '/^http:\/\/:8009 {$/,/^}$/p' -e '/^https:\/\/\*\.{$TLS_DOMAIN} {$/,/^}$/p' "$scratch/rendered" >> "$scratch/proxy.caddy"
mkdir "$scratch/routes"
# A route file saved before #337 keeps working beside the generic form.
printf 'import persona_files test %s\nimport persona_app test web %s 8000\n' \
  "$backend" "$webui_ip" > "$scratch/routes/test.caddy"

docker network create "$auth_net" >/dev/null
docker network create --ipv6=false --subnet 10.231.32.0/29 \
  --opt com.docker.network.bridge.name=haven-files-in "$proxy_net" >/dev/null
docker build -q -t haven-auth:persona-fixture "$repo/auth" >/dev/null
# #685: the map of who owns each hostname. The password login is the owner of Haven.
mkdir -m 0755 "$scratch/access"
chmod 0755 "$scratch"
python3 -I -c 'import json, sys
owner = "11111111-1111-4111-8111-111111111111"
hosts = {"test-%s.fixture.test" % app: {"persona": "test", "owner": owner} for app in ("files", "web")}
json.dump({"version": 2, "owner": owner, "hosts": hosts}, sys.stdout)' > "$scratch/access/map.json"
chmod 0644 "$scratch/access/map.json"
docker run -d --name "$auth" --network "$auth_net" --network-alias auth \
  -v "$scratch/access:/access:ro" \
  -e TLS_DOMAIN=fixture.test -e HAVEN_AUTH_USER=fixture \
  -e HAVEN_AUTH_HASH=unused -e HAVEN_AUTH_COOKIE_SECRET=persona-fixture \
  haven-auth:persona-fixture >/dev/null
session="$(docker exec "$auth" python3 -c 'import app, time; print(app.sign_expiry(b"persona-fixture", int(time.time()) + 300))')"
docker run -d --name "$proxy" \
  --network "name=$proxy_net,ip=10.231.32.2,gw-priority=1" --network "$auth_net" \
  -p 127.0.0.1::443 -e TLS_DOMAIN=fixture.test \
  -v "$scratch/proxy.caddy:/etc/caddy/Caddyfile:ro" \
  -v "$scratch/routes:/data/persona-files:ro" "$caddy_image" >/dev/null
port="$(docker port "$proxy" 443/tcp | cut -d: -f2)"
curl_args=(--silent --show-error --insecure --noproxy '*' --max-time 5
  --resolve "test-files.fixture.test:$port:127.0.0.1"
  "https://test-files.fixture.test:$port/")
status="$(curl "${curl_args[@]}" --retry 5 --retry-all-errors --output /dev/null --write-out '%{http_code}')"
[[ "$status" == 302 ]]
curl "${curl_args[@]}" --fail \
  --cookie "first=kept; haven_auth=$session; filebrowser_quantum_jwt=fixture" \
  --dump-header "$scratch/headers" --output "$scratch/body"
[[ "$(cat "$scratch/body")" == 'upstream cookies: first=kept; filebrowser_quantum_jwt=fixture' ]]
! grep -i '^set-cookie:.*haven_auth' "$scratch/headers" || exit 1
grep -qi '^set-cookie: filebrowser_quantum_jwt=kept' "$scratch/headers"

# The generic route: Haven login first, then no Haven cookie or Authorization.
web_args=(--silent --show-error --insecure --noproxy '*' --max-time 5
  --resolve "test-web.fixture.test:$port:127.0.0.1" "https://test-web.fixture.test:$port/")
[[ "$(curl "${web_args[@]}" --output /dev/null --write-out '%{http_code}')" == 302 ]]
curl "${web_args[@]}" --fail -H 'Authorization: Bearer fixture-not-a-secret' \
  --cookie "first=kept; haven_auth=$session" \
  --dump-header "$scratch/web-headers" --output "$scratch/web-body"
[[ "$(cat "$scratch/web-body")" == 'webui cookies: first=kept authorization: ' ]]
! grep -i '^set-cookie:.*haven_auth' "$scratch/web-headers" || exit 1
# #564: the API and the WebSocket upgrade of a routed app are refused without the
# Haven login, as the page is, and pass with it. This is what Canvas relies on.
web_code() { # <path> [curl args...] -> HTTP status
  local path="$1"
  shift
  curl --silent --show-error --insecure --noproxy '*' --max-time 5 \
    --resolve "test-web.fixture.test:$port:127.0.0.1" "$@" --output /dev/null \
    --write-out '%{http_code}' "https://test-web.fixture.test:$port$path"
}
ws_args=(-H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Sec-WebSocket-Version: 13'
  -H 'Sec-WebSocket-Key: c2FtcGxlLW5vbmNlLTE2Ynl0ZQ==')
[[ "$(web_code /api/conversations)" == 302 ]]
[[ "$(web_code /sockets/events/x "${ws_args[@]}")" == 302 ]]
[[ "$(web_code /api/conversations --cookie "haven_auth=tampered$session")" == 302 ]]
[[ "$(web_code /api/conversations --cookie "haven_auth=$session")" == 200 ]]
# Caddy reaches only the declared port; the persona's other listener stays closed.
docker exec "$proxy" wget -q -T 4 -O /dev/null "http://$webui_ip:8000"
if docker exec "$proxy" wget -q -T 4 -O /dev/null "http://$webui_ip:9000"; then
  printf 'Caddy reached an undeclared persona port\n' >&2
  exit 1
fi

# The route to Matrix (#631): only a connected persona's Hermes, only that
# address and port. A stub stands in for Synapse and echoes what reached it.
cat > "$scratch/synapse.caddy" <<'EOF'
:8008 {
	respond "stub xff={http.request.header.X-Forwarded-For} real={http.request.header.X-Real-IP} fwd={http.request.header.Forwarded} cookie={http.request.header.Cookie}
"
}
EOF
docker run -d --name "$synapse" --network "$auth_net" --network-alias synapse \
  -v "$scratch/synapse.caddy:/etc/caddy/Caddyfile:ro" "$caddy_image" >/dev/null
docker run -d --name "$hermes" --network "$alpha" --ip 10.231.120.68 \
  --entrypoint /bin/sh "$caddy_image" -c \
  'mkdir -p /tmp/www && echo ready >/tmp/www/index.html && exec caddy file-server --listen :8501 --root /tmp/www' >/dev/null
synapse_ip="$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$synapse")"
matrix_url='http://10.231.32.2:8009/_matrix/client/versions'
from() { docker exec "$1" wget -q -T 4 -O /dev/null "$2"; }
closed() {
  if from "$1" "$2"; then
    printf 'Unexpected access from %s to %s\n' "$1" "$2" >&2
    exit 1
  fi
}
mkdir -m 0755 "$scratch/matrix"
fw=(env HAVEN_MATRIX_TEST=1 "HAVEN_MATRIX_STATE=$scratch/matrix" python3 -B "$script_dir/persona-firewall.py")
fw_args=("$alpha" false 900 2:8080 3:8000 4:8501 5:8000)
closed "$hermes" "$matrix_url"
printf '{"version":1,"accounts":{"fixture":{"persona":"%s","profile":"default"}}}\n' \
  "${alpha#haven-persona-}" > "$scratch/matrix/profiles.json"
chmod 0600 "$scratch/matrix/profiles.json"
"${fw[@]}" "${fw_args[@]}" >/dev/null
"${fw[@]}" "${fw_args[@]}" >/dev/null # repair is idempotent
[[ "$("${fw[@]}" --check "${fw_args[@]}")" == verified ]]
for _ in {1..5}; do if from "$hermes" "$matrix_url"; then break; fi; sleep 1; done
from "$hermes" "$matrix_url"
# Every target and source below is live, so a refusal is the firewall's.
from "$proxy" 'http://10.231.32.2:8010/'
from "$synapse" 'http://127.0.0.1:8008/'
from "$webui" "http://$backend:8080"
from "$peer" "http://$peer_ip:8080"
closed "$hermes" 'http://10.231.32.2:8009/_synapse/admin/v1/server_version'
closed "$hermes" 'http://10.231.32.2:8010/' # another Caddy port
# The sign-in page: served to Caddy's own namespace, not to Hermes.
sign_in() {
  nsenter -t "$(docker inspect -f '{{.State.Pid}}' "$1")" -n curl --silent --insecure --noproxy '*' \
    --max-time 4 --output /dev/null --resolve 'test-files.fixture.test:443:10.231.32.2' \
    'https://test-files.fixture.test/auth/login'
}
sign_in "$proxy"
if sign_in "$hermes"; then
  printf 'Hermes reached the sign-in page\n' >&2
  exit 1
fi
closed "$hermes" "http://$synapse_ip:8008/_matrix/client/versions"
closed "$hermes" "http://$peer_ip:8080"
closed "$webui" "$matrix_url" # another app of the same persona
closed "$peer" "$matrix_url" # another persona
closed "$peer" 'http://10.231.120.68:8501'
closed "$synapse" 'http://10.231.120.68:8501'
from "$proxy" 'http://10.231.120.68:8501' # the existing browser route still works
# Path rules. From Hermes the listener sees the bridge gateway and serves it;
# from any other source, here Caddy's own namespace, it serves nothing.
docker run --rm --network "container:$hermes" \
  -v "$script_dir/test-matrix-route.py:/probe.py:ro" --entrypoint python3 \
  haven-auth:persona-fixture -I /probe.py 10.231.32.2 8009 --echo
docker run --rm --network "container:$proxy" \
  -v "$script_dir/test-matrix-route.py:/probe.py:ro" --entrypoint python3 \
  haven-auth:persona-fixture -I /probe.py 10.231.32.2 8009 --outsider
rm "$scratch/matrix/profiles.json"
"${fw[@]}" "${fw_args[@]}" >/dev/null
[[ "$("${fw[@]}" --check "${fw_args[@]}")" == verified ]]
closed "$hermes" "$matrix_url"
docker rm -f "$hermes" >/dev/null

# Archive (#402): removal is refused while a container is attached and changes
# nothing. Then it removes the network and every rule for its bridge, and the
# other persona keeps its policy and traffic.
bridge_of() { printf 'hp%s' "$(printf '%s' "$1" | sha256sum | cut -c1-12)"; }
bridge_a="$(bridge_of "$alpha")" bridge_b="$(bridge_of "$beta")"
rules() {
  iptables -w 5 -t raw -S
  for family in iptables ip6tables; do
    for table in mangle filter; do "$family" -w 5 -t "$table" -S; done
  done
}
if python3 -B "$script_dir/persona-firewall.py" --remove "$alpha" >/dev/null 2>&1; then
  printf 'Removal succeeded with containers attached\n' >&2
  exit 1
fi
docker network inspect "$alpha" >/dev/null
grep -qw -- "$bridge_a" <<< "$(rules)"
docker rm -f "$client" "$server" "$webui" >/dev/null
[[ "$(python3 -B "$script_dir/persona-firewall.py" --remove "$alpha")" == 'removed: network, firewall rules' ]]
if docker network inspect "$alpha" >/dev/null 2>&1 || grep -qw -- "$bridge_a" <<< "$(rules)"; then
  printf 'Persona network or rules remain after removal\n' >&2
  exit 1
fi
grep -qw -- "$bridge_b" <<< "$(rules)"
docker run --rm --network "$beta" --entrypoint wget "$caddy_image" -q -T 4 -O /dev/null "http://$peer:8080"
[[ "$(python3 -B "$script_dir/persona-firewall.py" --remove "$alpha")" == 'removed: nothing left' ]]
