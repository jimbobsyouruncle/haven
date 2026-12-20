#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-same-origin-guard.sh
# PURPOSE (plain English):
#   Tests the #412 same-origin guard in status/Caddyfile.tmpl (ADR-0008).
#   haven_auth is shared across *.<TLS_DOMAIN>, so a page served by one
#   persona's app is same-site with every other persona's apps and with the
#   shared hermes.<TLS_DOMAIN>. The guard refuses (403) any request that is
#   not GET, HEAD or OPTIONS, and any request carrying an Upgrade header
#   (WebSocket), unless Sec-Fetch-Site is exactly `same-origin` or, when that
#   header is absent, Origin is exactly https://<Host>. It runs BEFORE the
#   login gate, so a refused request reaches neither auth nor the app.
#
#   Part 1 (offline, text only): renders the template and checks that the guard
#   is defined once, imported by persona_app, the shared Hermes site and the
#   wildcard route, and that each import sits ahead of the auth gate.
#   Part 2 (real Caddy, local backends): renders the "on dns auth" Caddyfile,
#   rewrites only what a unit test cannot have (https:// -> http://, upstream
#   addresses, TLS solver, ACME global options), runs a real Caddy on loopback
#   and sends requests. Two stub backends record every hit, so a refused
#   request is proven not to reach auth or the app. Admin, apex and status
#   sites are checked to be unaffected.
#
#   Caddy comes from CADDY_BIN, then `caddy` on PATH, then docker (the pinned
#   caddy:2.11.9-alpine image, host networking). With none of them, Part 2 is
#   skipped with a message, unless REQUIRE_CADDY=1 (set in CI), which fails.
#
# HOW TO RUN IT:
#   ./scripts/test-same-origin-guard.sh
# ---------------------------------------------------------------------------
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/lib/haven-env.sh
source "${SCRIPT_DIR}/lib/haven-env.sh"
if ! haven_env_load; then
  printf 'FATAL: haven_env_load failed; cannot resolve the repository directory.\n' >&2
  exit 2
fi
# shellcheck source=scripts/lib/tls.sh
source "${HAVEN_APP_DIR}/scripts/lib/tls.sh"

WORK="$(mktemp -d)"
PIDS=()
CADDY_CONTAINER=''
cleanup() {
  local pid
  for pid in "${PIDS[@]}"; do kill "$pid" 2>/dev/null || true; done
  if [[ -n "$CADDY_CONTAINER" ]]; then docker rm -f "$CADDY_CONTAINER" >/dev/null 2>&1 || true; fi
  rm -rf -- "$WORK"
}
trap cleanup EXIT

FAILED=0
pass() { printf '[ OK ] %s\n' "$*"; }
fail() { printf '[FAIL] %s\n' "$*" >&2; FAILED=1; }

LOCAL_DOMAIN="jarvis.lan"
# shellcheck disable=SC2034 # read by tls.sh
TLS_ENABLED="yes"
TLS_DOMAIN="test.example"
ACME_EMAIL="ci@test.example"
# shellcheck disable=SC2034 # read by tls.sh
TLS_VALIDATION="dns"
ACME_DNS_PROVIDER="cloudflare"
ACME_CA="$TLS_CA_STAGING_URL"
AUTH_ENABLED="on"
HAVEN_AUTH_USER="DUMMY_AUTH_USER_NOT_A_SECRET"
HAVEN_AUTH_HASH="\$2a\$14\$DUMMYDUMMYDUMMYDUMMYDUMMYDUMMYDUMMYDUMMYDUMMYDUMMY"

render() {  # VARIANTS OUTFILE
  tls_prepare_render_values "$1"
  tls_render_to_file "${HAVEN_APP_DIR}/status/Caddyfile.tmpl" "$1" "$2"
}
render "on dns auth" "$WORK/auth.Caddyfile"
render "on dns" "$WORK/noauth.Caddyfile"

# --- Part 1: structure --------------------------------------------------------
# First line number of PATTERN inside the block that starts at HEADER_RE (a
# top-level or tab-indented line) and ends at the first line equal to CLOSE.
block() {  # FILE HEADER_RE CLOSE
  H="$2" C="$3" awk '$0 ~ ENVIRON["H"] {f=1} f {print} f && $0 == ENVIRON["C"] {exit}' "$1"
}
guard_def="$(grep -c '^(same_origin_guard) {' "$WORK/auth.Caddyfile" || true)"
[[ "$guard_def" == 1 ]] && pass "the guard snippet is defined once" || fail "guard snippet defined ${guard_def} times"
grep -q '^(same_origin_guard) {' "$WORK/noauth.Caddyfile" &&
  pass "the guard is defined with auth off (shared Hermes is guarded too)" ||
  fail "the guard is missing from the auth-off TLS render"

# Offline guard-before-auth ordering in each block that has both.
order_ok() {  # NAME TEXT
  local g a
  g="$(grep -n 'import same_origin_guard' <<<"$2" | head -1 | cut -d: -f1 || true)"
  a="$(grep -n 'import auth' <<<"$2" | head -1 | cut -d: -f1 || true)"
  if [[ -n "$g" && -n "$a" && "$g" -lt "$a" ]]; then pass "$1: guard runs before the login gate"
  else fail "$1: guard (${g:-none}) is not ahead of auth (${a:-none})"; fi
}
order_ok "shared Hermes site" "$(block "$WORK/auth.Caddyfile" '^https://hermes\.' '}')"
order_ok "wildcard persona route" "$(block "$WORK/auth.Caddyfile" '^https://\*\.' '}')"
grep -q 'import same_origin_guard' <<<"$(block "$WORK/noauth.Caddyfile" '^https://hermes\.' '}')" &&
  ! grep -q 'import auth' "$WORK/noauth.Caddyfile" &&
  pass "auth-off render guards shared Hermes and has no auth import" ||
  fail "auth-off render lost the Hermes guard or gained an auth import"
persona_app="$(block "$WORK/auth.Caddyfile" '^\(persona_app\) \{' '}')"
grep -q 'import same_origin_guard' <<<"$persona_app" &&
  pass "persona_app imports the guard" || fail "persona_app does not import the guard"
other_sites=0
for host in status canvas; do
  if grep -q 'import same_origin_guard' <<<"$(block "$WORK/auth.Caddyfile" "^https://${host}\\." '}')"; then
    fail "${host}.<domain> imports the guard (scope is persona apps and shared Hermes)"; other_sites=1
  fi
done
(( other_sites )) || pass "no other site imports the guard"

# --- Part 2: real Caddy -------------------------------------------------------
run_mode=''
if [[ -n "${CADDY_BIN:-}" ]]; then run_mode=bin
elif command -v caddy >/dev/null 2>&1; then CADDY_BIN="$(command -v caddy)"; run_mode=bin
elif command -v docker >/dev/null 2>&1; then run_mode=docker
fi
if [[ -z "$run_mode" ]]; then
  if [[ "${REQUIRE_CADDY:-0}" == 1 ]]; then fail "no caddy or docker, but REQUIRE_CADDY=1"
  else printf '[SKIP] no caddy or docker: request tests need a real Caddy (CI runs them)\n'; fi
  exit "$FAILED"
fi

free_port() { python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])'; }
CADDY_PORT="$(free_port)"; AUTH_PORT="$(free_port)"; APP_PORT="$(free_port)"

cat > "$WORK/stub.py" <<'EOF'
import http.server, sys
role, port, log = sys.argv[1], int(sys.argv[2]), sys.argv[3]
class H(http.server.BaseHTTPRequestHandler):
    def handle_any(self):
        with open(log, "a") as f:
            f.write(f"{role} {self.command} {self.path}\n")
        n = int(self.headers.get("Content-Length") or 0)
        if n: self.rfile.read(n)
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD": self.wfile.write(body)
    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = handle_any
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
EOF
: > "$WORK/hits"
python3 -I "$WORK/stub.py" auth "$AUTH_PORT" "$WORK/hits" & PIDS+=($!)
python3 -I "$WORK/stub.py" app "$APP_PORT" "$WORK/hits" & PIDS+=($!)

mkdir -p "$WORK/routes"
printf 'import persona_app alpha hermes 127.0.0.1 %s\nimport persona_app beta files 127.0.0.1 %s\n' \
  "$APP_PORT" "$APP_PORT" > "$WORK/routes/personas.caddy"

# Only environment-shaped edits: scheme, upstreams, TLS solver, global options.
{
  printf '{\n\tauto_https off\n\tadmin off\n\thttp_port %s\n}\n' "$CADDY_PORT"
  awk '/^# --- HTTP -> HTTPS redirect/ {exit} f {print} /^\(trusted_only\) \{/ && !f {f=1; print}' "$WORK/auth.Caddyfile" |
    awk '/^\(tls_dns\) \{/ {skip=1} !skip {print} skip && /^\}$/ {skip=0}' |
    grep -v '^[[:space:]]*import tls_dns$' |
    sed -E -e 's#^https://#http://#' \
      -e "s#auth:8080#127.0.0.1:${AUTH_PORT}#g" \
      -e "s#(hermes:8501|haven-admin:8090|open-webui:8080|status:8088|ollama:11434)#127.0.0.1:${APP_PORT}#g" \
      -e "s#/data/persona-files/#${WORK}/routes/#"
} > "$WORK/test.Caddyfile"
export TLS_DOMAIN LOCAL_DOMAIN ACME_EMAIL ACME_CA

if [[ "$run_mode" == bin ]]; then
  "$CADDY_BIN" run --config "$WORK/test.Caddyfile" --adapter caddyfile >"$WORK/caddy.log" 2>&1 & PIDS+=($!)
else
  CADDY_CONTAINER="haven-guard-test-$$"
  docker run -d --rm --name "$CADDY_CONTAINER" --network host \
    -e TLS_DOMAIN -e LOCAL_DOMAIN -e ACME_EMAIL -e ACME_CA \
    -v "$WORK:$WORK:ro" \
    caddy@sha256:4851e54a46b206517c574821bb5cc67f170d2156041e9fbc4c9193b45e84a75b \
    caddy run --config "$WORK/test.Caddyfile" --adapter caddyfile >/dev/null
fi
up=0
for _ in $(seq 1 60); do
  if curl -s -o /dev/null -m 2 -H "Host: status.${TLS_DOMAIN}" "http://127.0.0.1:${CADDY_PORT}/"; then up=1; break; fi
  sleep 0.5
done
if (( ! up )); then
  fail "Caddy did not start"; cat "$WORK/caddy.log" >&2 2>/dev/null || docker logs "$CADDY_CONTAINER" >&2 || true
  exit 1
fi

# send HOST METHOD [curl header args...]  -> sets CODE, AUTH_HITS, APP_HITS
send() {
  local host="$1" method="$2"; shift 2
  : > "$WORK/hits"
  CODE="$(curl -s -o /dev/null -m 10 -w '%{http_code}' -X "$method" -H "Host: ${host}" "$@" "http://127.0.0.1:${CADDY_PORT}/x")"
  sleep 0.15
  AUTH_HITS="$(grep -c '^auth ' "$WORK/hits" || true)"
  APP_HITS="$(grep -c '^app ' "$WORK/hits" || true)"
}
refused() {  # DESC HOST METHOD [headers...]
  local desc="$1"; shift
  send "$@"
  if [[ "$CODE" == 403 && "$AUTH_HITS" == 0 && "$APP_HITS" == 0 ]]; then pass "refused 403, no auth or app hit: $desc"
  else fail "$desc: want 403 with no hits; got $CODE (auth=$AUTH_HITS app=$APP_HITS)"; fi
}
passes() {  # DESC HOST METHOD [headers...]
  local desc="$1"; shift
  send "$@"
  if [[ "$CODE" == 200 && "$APP_HITS" == 1 ]]; then pass "passes: $desc"
  else fail "$desc: want 200 reaching the app; got $CODE (auth=$AUTH_HITS app=$APP_HITS)"; fi
}

# Targets: two persona routes and the shared Hermes site.
PEER="https://beta-files.${TLS_DOMAIN}"
for host in "alpha-hermes.${TLS_DOMAIN}" "beta-files.${TLS_DOMAIN}" "hermes.${TLS_DOMAIN}"; do
  own="https://${host}"
  [[ "$host" == beta-files.* ]] && other="https://alpha-hermes.${TLS_DOMAIN}" || other="$PEER"
  t="[$host]"
  refused "$t cross-site POST from a peer persona subdomain" "$host" POST -H 'Sec-Fetch-Site: same-site' -H "Origin: ${other}"
  refused "$t cross-origin POST" "$host" POST -H 'Sec-Fetch-Site: cross-site' -H 'Origin: https://evil.example'
  refused "$t POST with Sec-Fetch-Site none" "$host" POST -H 'Sec-Fetch-Site: none'
  refused "$t same-site Sec-Fetch-Site wins over a matching Origin" "$host" POST -H 'Sec-Fetch-Site: same-site' -H "Origin: ${own}"
  for m in PUT PATCH DELETE; do refused "$t cross-site $m" "$host" "$m" -H 'Sec-Fetch-Site: same-site'; done
  passes "$t same-origin POST" "$host" POST -H 'Sec-Fetch-Site: same-origin' -H "Origin: ${own}" -d x=1
  [[ "$AUTH_HITS" == 1 ]] && pass "$t same-origin POST still went through auth once" || fail "$t same-origin POST auth hits: $AUTH_HITS"
  passes "$t same-origin DELETE" "$host" DELETE -H 'Sec-Fetch-Site: same-origin'

  passes "$t GET with no headers is unaffected" "$host" GET
  passes "$t cross-site GET is unaffected" "$host" GET -H 'Sec-Fetch-Site: same-site' -H "Origin: ${other}"
  passes "$t HEAD is unaffected" "$host" HEAD -I -H 'Sec-Fetch-Site: cross-site'
  passes "$t OPTIONS is unaffected" "$host" OPTIONS -H 'Sec-Fetch-Site: cross-site'

  # Sec-Fetch-Site absent: exact Origin fallback.
  passes "$t no Sec-Fetch-Site, matching Origin" "$host" POST -H "Origin: ${own}"
  refused "$t no Sec-Fetch-Site, foreign Origin" "$host" POST -H 'Origin: https://evil.example'
  refused "$t no Sec-Fetch-Site, peer persona Origin" "$host" POST -H "Origin: ${other}"
  refused "$t no Sec-Fetch-Site and no Origin" "$host" POST
  refused "$t Origin with another scheme" "$host" POST -H "Origin: http://${host}"
  refused "$t Origin with another port" "$host" POST -H "Origin: https://${host}:8443"
  refused "$t Origin with a suffix host" "$host" POST -H "Origin: ${own}.evil"
  refused "$t Origin with a prefix host" "$host" POST -H "Origin: https://x${host}"
  refused "$t Origin with a trailing slash" "$host" POST -H "Origin: ${own}/"
  refused "$t Origin with different case" "$host" POST -H "Origin: https://${host^^}"
  refused "$t Origin null" "$host" POST -H 'Origin: null'
  refused "$t empty Origin" "$host" POST -H 'Origin;'
  refused "$t two Origin headers" "$host" POST -H "Origin: ${own}" -H 'Origin: https://evil.example'
  refused "$t Sec-Fetch-Site with different case" "$host" POST -H 'Sec-Fetch-Site: Same-Origin'
  refused "$t Sec-Fetch-Site padded value" "$host" POST -H 'Sec-Fetch-Site: same-origin, cross-site'

  # WebSocket upgrades are a GET, but get the same check.
  ws=(-H 'Connection: Upgrade' -H 'Upgrade: websocket')
  refused "$t cross-site WebSocket upgrade from a peer" "$host" GET "${ws[@]}" -H 'Sec-Fetch-Site: same-site' -H "Origin: ${other}"
  refused "$t WebSocket upgrade, Sec-Fetch-Site cross-site" "$host" GET "${ws[@]}" -H 'Sec-Fetch-Site: cross-site'
  refused "$t WebSocket upgrade, foreign Origin only" "$host" GET "${ws[@]}" -H 'Origin: https://evil.example'
  refused "$t WebSocket upgrade, no Sec-Fetch-Site or Origin" "$host" GET "${ws[@]}"
  refused "$t WebSocket upgrade, Upgrade token in other case" "$host" GET -H 'Connection: Upgrade' -H 'Upgrade: WebSocket' -H 'Sec-Fetch-Site: same-site'
  refused "$t non-websocket Upgrade token" "$host" GET -H 'Connection: Upgrade' -H 'Upgrade: h2c' -H 'Sec-Fetch-Site: same-site'
  passes "$t same-origin WebSocket upgrade" "$host" GET "${ws[@]}" -H 'Sec-Fetch-Site: same-origin' -H "Origin: ${own}"
  passes "$t WebSocket upgrade, matching Origin fallback" "$host" GET "${ws[@]}" -H "Origin: ${own}"
done

# Unknown persona host under the wildcard: guarded before login, GET still 404s.
refused "[gamma-app] cross-site POST to an unrouted persona host" "gamma-app.${TLS_DOMAIN}" POST -H 'Sec-Fetch-Site: same-site'
send "gamma-app.${TLS_DOMAIN}" GET
[[ "$CODE" == 404 ]] && pass "unrouted persona host GET still falls through to 404" || fail "unrouted GET gave $CODE"

# Everything else is unchanged: no Sec-Fetch-Site or Origin needed.
passes "admin console POST is outside the guard (#411 handling kept)" "admin.${TLS_DOMAIN}" POST
[[ "$AUTH_HITS" == 2 ]] && pass "admin still makes both forward_auth calls (#411)" || fail "admin auth hits: $AUTH_HITS (want 2)"
passes "status site POST is unaffected" "status.${TLS_DOMAIN}" POST
passes "apex POST is unaffected" "${TLS_DOMAIN}" POST

if (( FAILED )); then
  printf '\nsame-origin guard tests FAILED\n' >&2
  exit 1
fi
printf '\nsame-origin guard tests passed\n'
