#!/usr/bin/env bash
# Throwaway ARM64 proof for #681. Not part of Haven and never merged.
#
#   sudo bash kanidm-proof.sh start    temporary Kanidm at https://id.<TLS_DOMAIN>
#   sudo bash kanidm-proof.sh verify   did a passkey get enrolled?
#   sudo bash kanidm-proof.sh stop     remove everything start made
#
# start adds one container, one volume and one internal network, joins the running
# haven-proxy to that network, and adds one route file (and its public CA file) for
# the running Caddy. The route sits behind the normal Haven sign-in. No Haven file,
# setting, secret or container is changed or restarted.
set -euo pipefail
export LC_ALL=C
umask 077

IMAGE=docker.io/kanidm/server@sha256:d806c9b1ed39ee066b4128afc09d9b5ede5dd815e6b9ee272aef44f21976677f
WANT_ARCH="${PROOF_ARCH:-aarch64}"
readonly NAME=haven-kanidm-proof
readonly PROXY=haven-proxy
PERSON=proof
ID=10001
caddy_args=(--config /etc/caddy/Caddyfile --adapter caddyfile)

die()  { printf 'kanidm-proof: %s\n' "$*" >&2; exit 1; }
note() { printf 'kanidm-proof: %s\n' "$*"; }
dk()   { docker --host unix:///var/run/docker.sock "$@"; }

(( EUID == 0 )) || die "run with sudo."
for tool in docker openssl python3 tar; do command -v "$tool" >/dev/null || die "$tool is missing."; done

domain="$(dk exec "$PROXY" printenv TLS_DOMAIN)" || die "cannot read TLS_DOMAIN from $PROXY."
[[ "$domain" =~ ^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$ ]] || die "TLS_DOMAIN is not usable."
host="id.$domain"
data="$(dk inspect -f '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}' "$PROXY")"
[[ "$data" == /*/* && -d "$data/persona-files" && ! -L "$data/persona-files" ]] ||
  die "the proxy's route directory was not found."
readonly routes="$data/persona-files"

reload() {
  dk exec "$PROXY" caddy validate "${caddy_args[@]}" >/dev/null 2>&1 &&
    dk exec "$PROXY" caddy reload "${caddy_args[@]}" >/dev/null 2>&1
}

remove_all() {
  local bad=0
  if [[ -e "$routes/$NAME.caddy" ]]; then
    rm -f -- "${routes:?}/${NAME:?}.caddy"
    reload || { bad=1; note "Caddy did not reload after the route was removed."; }
  fi
  rm -f -- "${routes:?}/${NAME:?}.ca"
  dk rm -f "$NAME" >/dev/null 2>&1 || true
  dk network disconnect "$NAME" "$PROXY" >/dev/null 2>&1 || true
  dk network rm "$NAME" >/dev/null 2>&1 || true
  dk volume rm "$NAME" >/dev/null 2>&1 || true
  if dk container inspect "$NAME" >/dev/null 2>&1; then bad=1; note "container $NAME is still there."; fi
  if dk network inspect "$NAME" >/dev/null 2>&1; then bad=1; note "network $NAME is still there."; fi
  if dk volume inspect "$NAME" >/dev/null 2>&1; then bad=1; note "volume $NAME is still there."; fi
  return "$bad"
}

# Talk to Kanidm directly over its own network, checking its certificate.
# The recovered password goes in on stdin, never in arguments.
api() {  # invite|status
  local ip
  ip="$(dk inspect -f "{{(index .NetworkSettings.Networks \"$NAME\").IPAddress}}" "$NAME")"
  dk exec "$NAME" /sbin/kanidmd scripting recover-account -c /data/server.toml idm_admin 2>/dev/null |
    python3 -I -c '
import http.client, json, socket, ssl, sys
mode, host, ip, person, ca = sys.argv[1:]
secret = None
for line in sys.stdin:
    try:
        found = json.loads(line)
    except ValueError:
        continue
    if isinstance(found, dict):
        secret = found.get("output") or found.get("password") or secret
if not isinstance(secret, str):
    sys.exit("kanidm-proof: could not recover the setup account.")
context = ssl.create_default_context(cadata=ca)

class Direct(http.client.HTTPSConnection):
    def connect(self):
        raw = socket.create_connection((ip, 8443), 15)
        self.sock = context.wrap_socket(raw, server_hostname=host)

headers = {"Content-Type": "application/json"}
def call(method, path, body=None):
    link = Direct(host, 8443, timeout=15)
    link.request(method, path, None if body is None else json.dumps(body), headers)
    reply = link.getresponse()
    text = reply.read()
    session = reply.getheader("X-KANIDM-AUTH-SESSION-ID")
    if session:
        headers["X-KANIDM-AUTH-SESSION-ID"] = session
    if reply.status != 200:
        sys.exit("kanidm-proof: %s %s answered %d" % (method, path, reply.status))
    return json.loads(text) if text else None

call("POST", "/v1/auth", {"step": {"init2": {"username": "idm_admin", "issue": "token", "privileged": True}}})
call("POST", "/v1/auth", {"step": {"begin": "password"}})
done = call("POST", "/v1/auth", {"step": {"cred": {"password": secret}}})
headers["Authorization"] = "Bearer " + done["state"]["success"]
if mode == "invite":
    call("POST", "/v1/person", {"attrs": {"name": [person], "displayname": ["Proof"]}})
    reset = call("GET", "/v1/person/%s/_credential/_update_intent/3600" % person)
    print("https://%s/ui/reset?token=%s" % (host, reset["token"]))
else:
    found = call("GET", "/v1/person/%s" % person)
    keys = (found or {}).get("attrs", {}).get("passkeys", [])
    print("passkeys enrolled: %d" % len(keys))
    sys.exit(0 if keys else 3)
' "$1" "$host" "$ip" "$PERSON" "$(cat -- "$routes/$NAME.ca")"
}

start() {
  [[ "$(uname -m)" == "$WANT_ARCH" ]] || die "this machine is $(uname -m), not $WANT_ARCH."
  if [[ -e "$routes/$NAME.caddy" ]] || dk container inspect "$NAME" >/dev/null 2>&1; then
    die "an earlier proof is still there. Run: sudo bash $0 stop"
  fi

  work="$(mktemp -d)"
  trap 'code=$?; trap - EXIT; rm -rf -- "${work:?}"; if (( code )); then note "failed; removing everything."; remove_all || true; fi; exit "$code"' EXIT

  note "pulling the pinned image"
  dk pull -q "$IMAGE" >/dev/null
  [[ "$WANT_ARCH" != aarch64 || "$(dk image inspect -f '{{.Architecture}}' "$IMAGE")" == arm64 ]] ||
    die "the pulled image is not arm64."

  # A private CA for the hop from Caddy to Kanidm. Its key is deleted with $work.
  ( cd "$work"
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 3 -subj "/CN=haven kanidm proof" \
      -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign \
      -keyout ca.key -out ca.pem
    openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -subj "/CN=haven kanidm proof leaf" -keyout key.pem -out leaf.csr
    printf 'subjectAltName=DNS:%s\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n' "$host" > ext
    openssl x509 -req -in leaf.csr -CA ca.pem -CAkey ca.key -CAcreateserial -days 3 -extfile ext -out leaf.pem
    cat leaf.pem ca.pem > chain.pem ) >/dev/null 2>&1 || die "could not make the certificates."

  dk network create --internal "$NAME" >/dev/null
  subnet="$(dk network inspect "$NAME" | python3 -I -c '
import json, sys
net = json.load(sys.stdin)[0]
found = [c.get("Subnet") for c in ((net.get("IPAM") or {}).get("Config") or [])] + [c.get("subnet") for c in net.get("subnets", [])]
print(next(s for s in found if s and ":" not in s))')"
  cat > "$work/server.toml" <<TOML
version = "2"
bindaddress = "0.0.0.0:8443"
db_path = "/data/kanidm.db"
adminbindpath = "/data/kanidmd.sock"
tls_chain = "/data/chain.pem"
tls_key = "/data/key.pem"
domain = "$host"
origin = "https://$host"

[http_client_address_info]
x-forward-for = ["$subnet"]
TOML
  dk volume create "$NAME" >/dev/null
  # Fill the volume from inside a container, so user-ID mapping is right by itself.
  tar -C "$work" -c server.toml chain.pem key.pem |
    dk run --rm -i --network none -v "$NAME:/data" --entrypoint sh "$(dk inspect -f '{{.Image}}' "$PROXY")" \
      -c "tar -x -C /data && chown -R $ID:$ID /data && chmod 700 /data && chmod 400 /data/server.toml /data/chain.pem /data/key.pem"

  note "starting Kanidm: unprivileged, read-only, no capabilities, no published port"
  dk run -d --name "$NAME" --network "$NAME" --network-alias kanidm-proof --restart no \
    --user "$ID:$ID" --read-only --cap-drop ALL --security-opt no-new-privileges \
    --memory 512m --pids-limit 256 -v "$NAME:/data" \
    "$IMAGE" /sbin/kanidmd server -c /data/server.toml >/dev/null
  for (( i = 0; i < 60; i++ )); do
    if dk exec "$NAME" /sbin/kanidmd scripting healthcheck -c /data/server.toml >/dev/null 2>&1; then break; fi
    if [[ "$(dk inspect -f '{{.State.Running}}' "$NAME")" != true ]]; then
      dk logs --tail 30 "$NAME" >&2; die "Kanidm stopped by itself."
    fi
    sleep 2
  done
  (( i < 60 )) || { dk logs --tail 30 "$NAME" >&2; die "Kanidm was not healthy after 2 minutes."; }
  note "Kanidm is healthy on $(uname -m)"

  dk network connect "$NAME" "$PROXY"
  install -m 0644 "$work/ca.pem" "$routes/$NAME.ca"
  cat > "$work/route" <<CADDY
@kanidm_proof host $host
handle @kanidm_proof {
	reverse_proxy https://kanidm-proof:8443 {
		header_up Host {host}
		header_up Cookie "(^|;)[[:blank:]]*haven_auth[[:blank:]]*=[^;]*" ""
		header_up -Authorization
		header_down Set-Cookie "^[[:blank:]]*haven_auth[[:blank:]]*=.*" ""
		header_down -Clear-Site-Data
		transport http {
			tls_server_name $host
			tls_trust_pool file /data/persona-files/$NAME.ca
		}
	}
}
CADDY
  install -m 0644 "$work/route" "$routes/$NAME.caddy"
  reload || die "Caddy refused the temporary route."
  note "Caddy serves https://$host, behind the Haven sign-in"
  link="$(api invite)"
  printf '\nSetup link, valid for 1 hour. Open it in a browser signed in to Haven:\n\n  %s\n\n' "$link"
}

case "${1:-}" in
  start) start ;;
  verify)
    api status
    dk stats --no-stream --format 'memory: {{.MemUsage}}' "$NAME"
    ;;
  stop)
    remove_all || die "not everything was removed; see above."
    note "removed. Haven is as it was."
    ;;
  *) die "usage: kanidm-proof.sh start|verify|stop" ;;
esac
