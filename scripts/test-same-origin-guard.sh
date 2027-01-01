#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/test-same-origin-guard.sh
# PURPOSE (plain English):
#   Tests the #412 same-origin guard in status/Caddyfile.tmpl (ADR-0008).
#   haven_auth is shared across *.<TLS_DOMAIN>, so a page served by one
#   persona's app is same-site with every other persona's apps and with the
#   The guard refuses (403) any request that is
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
#   Part 3 (same Caddy): the #690 dead ends. Opening a page under an unknown
#   name, or on an app that cannot be reached, goes to hub.<TLS_DOMAIN>;
#   nothing else does, and an outage of auth or the console never redirects.
#   An unknown page on an address that does exist goes there too, including a
#   404 from the console, the auth service or Kanidm (stubbed here;
#   test-kanidm.py --real runs the real one).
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
STRICT_CONTAINER=''
cleanup() {
  local pid
  for pid in "${PIDS[@]}"; do kill "$pid" 2>/dev/null || true; done
  local container
  for container in "$CADDY_CONTAINER" "$STRICT_CONTAINER"; do
    [[ -z "$container" ]] || docker rm -f "$container" >/dev/null 2>&1 || true
  done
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
# Every site the request tests serve. The persona route to Matrix binds an
# address only a real host has, so it is cut out again below.
render "on dns auth matrix matrixroute kanidm" "$WORK/sites.Caddyfile"

# --- Part 1: structure --------------------------------------------------------
# First line number of PATTERN inside the block that starts at HEADER_RE (a
# top-level or tab-indented line) and ends at the first line equal to CLOSE.
block() {  # FILE HEADER_RE CLOSE
  H="$2" C="$3" awk '$0 ~ ENVIRON["H"] {f=1} f {print} f && $0 == ENVIRON["C"] {exit}' "$1"
}
guard_def="$(grep -c '^(same_origin_guard) {' "$WORK/auth.Caddyfile" || true)"
ok_if() {  # DESC COMMAND...
  local desc="$1"; shift
  if "$@"; then pass "$desc"; else fail "$desc"; fi
}
ok_if "the guard snippet is defined once" test "$guard_def" = 1
ok_if "the guard is defined with auth off (persona routes are guarded too)" \
  grep -q '^(same_origin_guard) {' "$WORK/noauth.Caddyfile"

# Offline guard-before-auth ordering in each block that has both.
order_ok() {  # NAME TEXT
  local g a
  g="$(grep -n 'import same_origin_guard' <<<"$2" | head -1 | cut -d: -f1 || true)"
  a="$(grep -n 'import auth' <<<"$2" | head -1 | cut -d: -f1 || true)"
  if [[ -n "$g" && -n "$a" && "$g" -lt "$a" ]]; then pass "$1: guard runs before the login gate"
  else fail "$1: guard (${g:-none}) is not ahead of auth (${a:-none})"; fi
}
order_ok "wildcard persona route" "$(block "$WORK/auth.Caddyfile" '^https://\*\.' '}')"
ok_if "the retired shared Hermes has no site" \
  test "$(grep -c '^https://hermes\.' "$WORK/auth.Caddyfile" || true)" = 0
auth_imports="$(grep -c 'import auth' "$WORK/noauth.Caddyfile" || true)"
ok_if "auth-off render has no auth import" test "$auth_imports" = 0
persona_app="$(block "$WORK/auth.Caddyfile" '^\(persona_app\) \{' '}')"
ok_if "persona_app imports the guard" grep -q 'import same_origin_guard' <<<"$persona_app"
other_sites=0
for host in status canvas; do
  if grep -q 'import same_origin_guard' <<<"$(block "$WORK/auth.Caddyfile" "^https://${host}\\." '}')"; then
    fail "${host}.<domain> imports the guard (scope is persona apps and shared Hermes)"; other_sites=1
  fi
done
(( other_sites )) || pass "no other site imports the guard"

# Caddy orders abort after route and handle, so an allowlist written at site
# level next to either never runs. Every site, in every optional variant.
render "on dns auth matrix matrixroute kanidm" "$WORK/all.Caddyfile"
late="$(awk '/^[^\t#}].*\{$/ {site=$0; t=0; h=0} /^\timport trusted_only$/ {t=1} /^\t(route|handle[^ ]*)( [^{]*)? \{$/ {h=1}
  /^}$/ {if (t && h) print site; t=0; h=0}' "$WORK/all.Caddyfile")"
ok_if "no site puts the network allowlist where it cannot run${late:+: $late}" test -z "$late"

# #479, offline: every proxy line to the status service sits behind a path
# allowlist matcher, and no render names the internal paths at all.
render "off" "$WORK/off.Caddyfile"
for variant in auth noauth off; do
  f="$WORK/${variant}.Caddyfile"
  # The one unmatched proxy is /health, which rewrites to the health summary.
  bare="$(awk '/reverse_proxy +status:8088/ && prev !~ /rewrite \* \/status\/health-summary/ {print} {prev=$0}' "$f")"
  ok_if "[$variant] every status:8088 proxy is behind an allowlist matcher (bar /health)" test -z "$bare"
  ok_if "[$variant] no route names /status/full or /status/diagnostic" \
    bash -c '! grep -v "^[[:space:]]*#" "$1" | grep -Eq "status/(full|diagnostic)"' _ "$f"
  ok_if "[$variant] the status allowlist names no internal path" \
    bash -c '! grep -E "@status_open +path" "$1" | grep -Eq "full|diagnostic"' _ "$f"
done
ok_if "[off] TLS off has no console redirect" bash -c '! grep -q "admin\.{\$TLS_DOMAIN}/status\|https://admin\." "$1"' _ "$WORK/off.Caddyfile"
ok_if "[auth] TLS on redirects /status and /hub to the console, built from TLS_DOMAIN" \
  bash -c 'grep -q "redir @status_page https://admin.test.example/status 302" "$1" || grep -q "redir @status_page https://admin.{\$TLS_DOMAIN}/status 302" "$1"' _ "$WORK/auth.Caddyfile"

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
CADDY_PORT="$(free_port)"; AUTH_PORT="$(free_port)"; APP_PORT="$(free_port)"; STATUS_PORT="$(free_port)"
WEBUI_PORT="$(free_port)"; ADMIN_PORT="$(free_port)"; DEAD_PORT="$(free_port)"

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
        if "hangup" in self.path:  # a running app that drops the connection
            self.close_connection = True
            return
        # A server's own "not found": Kanidm, the console and the auth service.
        if self.headers.get("X-Stub-Missing") and (role != "auth" or self.path.startswith(("/auth/", "/hub-page"))):
            body = b"upstream-not-found"
            self.send_response(404)
            self.send_header("X-Upstream", "kept")
            self.send_header("Set-Cookie", "haven_auth=planted; Path=/")
            self.send_header("Clear-Site-Data", '"cookies"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD": self.wfile.write(body)
            return
        if role == "auth" and self.headers.get("X-Signed-Out"):
            self.send_response(302)
            self.send_header("Location", "http://login.invalid/")
        else:
            self.send_response(502 if "own502" in self.path else 200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD": self.wfile.write(body)
    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = handle_any
    def log_message(self, *a): pass
http.server.ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
EOF
: > "$WORK/hits"
python3 -I "$WORK/stub.py" auth "$AUTH_PORT" "$WORK/hits" & PIDS+=($!); AUTH_PID=$!
python3 -I "$WORK/stub.py" app "$WEBUI_PORT" "$WORK/hits" & PIDS+=($!); WEBUI_PID=$!
python3 -I "$WORK/stub.py" app "$ADMIN_PORT" "$WORK/hits" & PIDS+=($!); ADMIN_PID=$!
python3 -I "$WORK/stub.py" app "$APP_PORT" "$WORK/hits" & PIDS+=($!)
# #479: the status service gets its own stub so a hit on it is told apart.
python3 -I "$WORK/stub.py" status "$STATUS_PORT" "$WORK/hits" & PIDS+=($!)

mkdir -p "$WORK/routes"
# gamma-web is a stopped app; delta-web is one whose container name is gone.
printf 'import persona_app alpha hermes 127.0.0.1 %s\nimport persona_app beta files 127.0.0.1 %s\n' \
  "$APP_PORT" "$APP_PORT" > "$WORK/routes/personas.caddy"
printf 'import persona_app gamma web 127.0.0.1 %s\nimport persona_app delta web gone.invalid 80\n' \
  "$DEAD_PORT" >> "$WORK/routes/personas.caddy"

# Only environment-shaped edits: scheme, upstreams, TLS solver, global options.
{
  printf '{\n\tauto_https off\n\tadmin off\n\thttp_port %s\n}\n' "$CADDY_PORT"
  awk '/^# --- HTTP -> HTTPS redirect/ {exit} f {print} /^\(trusted_only\) \{/ && !f {f=1; print}' "$WORK/sites.Caddyfile" |
    awk '/^http:\/\/:8009 \{/ {skip=1} !skip {print} skip && /^\}$/ {skip=0}' |
    sed -e '/^\t\t\ttransport http {$/,/^\t\t\t}$/d' -e "s#https://kanidm:8443#127.0.0.1:${APP_PORT}#" \
      -e "s#synapse:8008#127.0.0.1:${APP_PORT}#g" |
    awk '/^\(tls_dns\) \{/ {skip=1} !skip {print} skip && /^\}$/ {skip=0}' |
    grep -v '^[[:space:]]*import tls_dns$' |
    sed -E -e 's#^https://#http://#' \
      -e "s#auth:8080#127.0.0.1:${AUTH_PORT}#g" \
      -e "s#haven-admin:8090#127.0.0.1:${ADMIN_PORT}#g" \
      -e "s#open-webui:8080#127.0.0.1:${WEBUI_PORT}#g" \
      -e "s#(hermes:8501|ollama:11434)#127.0.0.1:${APP_PORT}#g" \
      -e "s#status:8088#127.0.0.1:${STATUS_PORT}#g" \
      -e "s#/data/persona-files/#${WORK}/routes/#"
} > "$WORK/test.Caddyfile"
export TLS_DOMAIN LOCAL_DOMAIN ACME_EMAIL ACME_CA

CADDY_TEST_IMAGE='caddy@sha256:4851e54a46b206517c574821bb5cc67f170d2156041e9fbc4c9193b45e84a75b'
if [[ "$run_mode" == bin ]]; then
  "$CADDY_BIN" run --config "$WORK/test.Caddyfile" --adapter caddyfile >"$WORK/caddy.log" 2>&1 & PIDS+=($!)
else
  CADDY_CONTAINER="haven-guard-test-$$"
  docker run -d --rm --name "$CADDY_CONTAINER" --network host \
    -e TLS_DOMAIN -e LOCAL_DOMAIN -e ACME_EMAIL -e ACME_CA \
    -v "$WORK:$WORK:ro" \
    "$CADDY_TEST_IMAGE" \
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

# send HOST METHOD [curl header args...]  -> sets CODE, LOCATION, AUTH_HITS,
# APP_HITS, STATUS_HITS. REQ_PATH (default /x) is sent exactly as written.
# No pause is needed before counting: a stub writes its hit before it answers,
# and Caddy answers after the stub. The log is never cut, so a late hit would
# land in the next request's count, or in the settle check at the end.
SEEN="$(wc -l < "$WORK/hits")"
send() {
  local host="$1" method="$2" new; shift 2
  local target=(); [[ -n "${REQ_TARGET:-}" ]] && target=(--request-target "$REQ_TARGET")
  : > "$WORK/body"
  CODE="$(curl -s -o "$WORK/body" -m 10 --path-as-is -D "$WORK/hdrs" -w '%{http_code}' -X "$method" -H "Host: ${host}" "${target[@]}" "$@" "http://127.0.0.1:${CADDY_PORT}${REQ_PATH:-/x}" || true)"
  LOCATION="$(tr -d '\r' < "$WORK/hdrs" | awk -F': ' 'tolower($1)=="location" {print $2; exit}')"
  new="$(tail -n "+$((SEEN + 1))" "$WORK/hits")"
  AUTH_HITS="$(grep -c '^auth ' <<<"$new" || true)"
  APP_HITS="$(grep -c '^app ' <<<"$new" || true)"
  STATUS_HITS="$(grep -c '^status ' <<<"$new" || true)"
  SEEN=$((SEEN + AUTH_HITS + APP_HITS + STATUS_HITS))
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

# Targets: two persona routes.
PEER="https://beta-files.${TLS_DOMAIN}"
for host in "alpha-hermes.${TLS_DOMAIN}" "beta-files.${TLS_DOMAIN}"; do
  own="https://${host}"
  [[ "$host" == beta-files.* ]] && other="https://alpha-hermes.${TLS_DOMAIN}" || other="$PEER"
  t="[$host]"
  refused "$t cross-site POST from a peer persona subdomain" "$host" POST -H 'Sec-Fetch-Site: same-site' -H "Origin: ${other}"
  refused "$t cross-origin POST" "$host" POST -H 'Sec-Fetch-Site: cross-site' -H 'Origin: https://evil.example'
  refused "$t POST with Sec-Fetch-Site none" "$host" POST -H 'Sec-Fetch-Site: none'
  refused "$t same-site Sec-Fetch-Site wins over a matching Origin" "$host" POST -H 'Sec-Fetch-Site: same-site' -H "Origin: ${own}"
  for m in PUT PATCH DELETE; do refused "$t cross-site $m" "$host" "$m" -H 'Sec-Fetch-Site: same-site'; done
  passes "$t same-origin POST" "$host" POST -H 'Sec-Fetch-Site: same-origin' -H "Origin: ${own}" -d x=1
  ok_if "$t same-origin POST still went through auth once" test "$AUTH_HITS" = 1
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
refused "[omega-app] cross-site POST to an unrouted persona host" "omega-app.${TLS_DOMAIN}" POST -H 'Sec-Fetch-Site: same-site'
send "omega-app.${TLS_DOMAIN}" GET
ok_if "unrouted persona host GET still falls through to 404" test "$CODE" = 404

# Everything else is unchanged: no Sec-Fetch-Site or Origin needed.
passes "admin console POST is outside the guard (#411 handling kept)" "admin.${TLS_DOMAIN}" POST
ok_if "admin still makes both forward_auth calls (#411)" test "$AUTH_HITS" = 2
REQ_PATH=/status/api send "status.${TLS_DOMAIN}" POST
ok_if "status site POST to an allowed path is unaffected by the guard" test "$CODE$STATUS_HITS" = 2001
passes "apex POST is unaffected" "${TLS_DOMAIN}" POST

# --- #479: the status service is a small health API ---------------------------
# /status/full (and the console's /status/diagnostic) must never reach the
# status service through Caddy, on any host, and /status, /hub and the status
# host's / redirect to the console built from the configured domain only.
hosts=("${TLS_DOMAIN}" "status.${TLS_DOMAIN}" "admin.${TLS_DOMAIN}"
  "alpha-hermes.${TLS_DOMAIN}" "omega-app.${TLS_DOMAIN}" "unknown.example" "127.0.0.1")
tricks=(/status/full /status/full/ /status/FULL /STATUS/full //status/full /status//full
  /status/./full /status/api/../full /status%2Ffull /status%2ffull /status/%66ull
  '/status/full?x=1' /status/full%00 /status/full%20 /status/diagnostic /status/diagnostic/
  /status/api/ /status/api/full /status/healthz/full /statusfull /status/)
for host in "${hosts[@]}"; do
  for trick in "${tricks[@]}"; do
    for method in GET POST; do
      REQ_PATH="$trick" send "$host" "$method"
      if [[ "$STATUS_HITS" != 0 ]]; then
        fail "[$host] $method $trick reached the status service (code $CODE)"
      fi
      # Where the host's own /status* handle (apex) or catch-all route (status
      # host) must answer, Caddy itself answers 404. An encoded or doubled
      # slash may fall through to the apex's Open WebUI catch-all instead,
      # which is a different service; the status stub is never hit either way.
      if [[ "$trick" == *[fFdD][uUiI][lLaA]* ]]; then
        if [[ "$host" == "status.${TLS_DOMAIN}" ]] ||
          [[ "$host" == "${TLS_DOMAIN}" && "${trick,,}" == /status/* && "$trick" != *%66* ]]; then
          [[ "$CODE" == 404 ]] || fail "[$host] $method $trick: want 404 from Caddy, got $CODE"
        fi
      fi
    done
  done
done
pass "no host routes /status/full or /status/diagnostic (any case, slash, dot, encoding) to the status service"
for host in "${TLS_DOMAIN}" "status.${TLS_DOMAIN}"; do
  for path in /status/full /status/full/ /STATUS/FULL /status/diagnostic; do
    REQ_PATH="$path" send "$host" GET
    ok_if "[$host] GET $path is 404" test "$CODE" = 404
  done
done
for path in /status/healthz /status/health-summary /status/api; do
  for host in "${TLS_DOMAIN}" "status.${TLS_DOMAIN}"; do
    REQ_PATH="$path" send "$host" GET
    ok_if "[$host] GET $path reaches the status service" test "$CODE$STATUS_HITS" = 2001
  done
done
REQ_PATH=/health send "${TLS_DOMAIN}" GET
ok_if "apex /health still reaches the status service" test "$STATUS_HITS" = 1

console="https://admin.${TLS_DOMAIN}"
# One checker: WANT is `hub` (302 to exactly the configured hub, not cached),
# another URL (302 to exactly it, without touching the status service) or a
# status code that must come with no Location at all.
HUB="https://hub.${TLS_DOMAIN}/"
ends() {  # WANT DESC HOST METHOD [curl args...]
  local want="$1" desc="$2"; shift 2
  send "$@"
  if [[ "$want" == hub ]]; then
    if [[ "$CODE" == 302 && "$LOCATION" == "$HUB" ]] && grep -qi '^cache-control: no-store' "$WORK/hdrs"; then
      pass "to the hub: $desc"
    else fail "$desc: want 302 to $HUB, not cached; got $CODE ${LOCATION:-no Location}"; fi
  elif [[ "$want" == https://* ]]; then
    if [[ "$CODE" == 302 && "$LOCATION" == "$want" && "$STATUS_HITS" == 0 ]]; then pass "302 to $want: $desc"
    else fail "$desc: want 302 to $want; got $CODE ${LOCATION:-no Location} (status hits $STATUS_HITS)"; fi
  elif [[ "$CODE" == "$want" && -z "$LOCATION" ]]; then pass "$want, no redirect: $desc"
  else fail "$desc: want $want with no Location; got $CODE ${LOCATION:-no Location}"; fi
}
REQ_PATH=/ ends "${console}/status" "status host /" "status.${TLS_DOMAIN}" GET
REQ_PATH=/status ends "${console}/status" "status host /status" "status.${TLS_DOMAIN}" GET
REQ_PATH=/status/ ends "${console}/status" "status host /status/" "status.${TLS_DOMAIN}" GET
REQ_PATH=/status ends "${console}/status" "apex /status" "${TLS_DOMAIN}" GET
REQ_PATH=/hub ends "$HUB" "apex /hub" "${TLS_DOMAIN}" GET
REQ_PATH=/hub/ ends "$HUB" "apex /hub/" "${TLS_DOMAIN}" GET
# The target comes from the configured domain only, never from request headers.
REQ_PATH=/status ends "${console}/status" "forged X-Forwarded-Host is ignored" "status.${TLS_DOMAIN}" GET -H 'X-Forwarded-Host: evil.example'
REQ_PATH=/hub ends "$HUB" "forged Forwarded header is ignored" "${TLS_DOMAIN}" GET -H 'Forwarded: host=evil.example'
REQ_PATH='/hub?next=https://evil.example' ends "$HUB" "query string is not copied into the target" "${TLS_DOMAIN}" GET
REQ_TARGET="http://evil.example/hub" send "${TLS_DOMAIN}" GET
ok_if "absolute-form request target to another host never redirects off-site" \
  bash -c '[[ -z "$1" || "$1" == "$2"* ]]' _ "$LOCATION" "$HUB"
unset REQ_PATH REQ_TARGET

# --- #690: dead ends go to the hub -------------------------------------------
# Every line below is one request: WANT is `hub` (302 to exactly the configured
# hub) or a status code that must come with no Location at all.
# A browser opening a page over HTTPS, and over plain HTTP (no Sec-Fetch-*).
OPEN=(-H 'Sec-Fetch-Dest: document' -H 'Sec-Fetch-Mode: navigate' -H 'Sec-Fetch-Site: none')
PLAIN=(-H 'Accept: text/html,application/xhtml+xml,*/*;q=0.8')

for host in "hermes.${LOCAL_DOMAIN}" "a.b.${LOCAL_DOMAIN}" "a.b.${TLS_DOMAIN}" unknown.example 192.0.2.10 127.0.0.1; do
  ends hub "unknown http name ${host}" "$host" GET "${PLAIN[@]}"
done
ends 404 "unknown http name, a script or image request" "hermes.${LOCAL_DOMAIN}" GET
ends 404 "unknown http name, POST" "hermes.${LOCAL_DOMAIN}" POST "${PLAIN[@]}"
ends 404 "unknown http name, WebSocket" "hermes.${LOCAL_DOMAIN}" GET "${PLAIN[@]}" -H 'Connection: Upgrade' -H 'Upgrade: websocket'
REQ_PATH=/status/healthz ends 200 "the proxy healthcheck (loopback, unlisted name) still answers" 127.0.0.1 GET
ok_if "the healthcheck answer comes from Caddy, not the status service" test "$STATUS_HITS" = 0

unknown="omega-app.${TLS_DOMAIN}"
ends hub "unknown name under the domain, signed in" "$unknown" GET "${OPEN[@]}"
ends hub "unknown name under the domain, no Sec-Fetch headers" "$unknown" GET "${PLAIN[@]}"
send "$unknown" GET "${OPEN[@]}" -H 'X-Signed-Out: 1'
ok_if "signed out, an unknown name goes to the sign-in and not the hub" test "$CODE $LOCATION" = "302 http://login.invalid/"
ends 404 "unknown name, fetch()" "$unknown" GET -H 'Sec-Fetch-Dest: empty' -H 'Sec-Fetch-Mode: cors' -H 'Accept: text/html'
ends 404 "unknown name, a frame" "$unknown" GET -H 'Sec-Fetch-Dest: iframe' -H 'Sec-Fetch-Mode: navigate' -H 'Accept: text/html'
ends 404 "unknown name, a request that does not ask for HTML" "$unknown" GET
ends 404 "unknown name, same-origin POST" "$unknown" POST "${PLAIN[@]}" -H 'Sec-Fetch-Site: same-origin'
ends 403 "unknown name, cross-site POST is still refused by the guard" "$unknown" POST "${OPEN[@]}" -H 'Sec-Fetch-Site: cross-site'
ends 404 "unknown name, same-origin WebSocket" "$unknown" GET -H 'Sec-Fetch-Site: same-origin' -H 'Connection: Upgrade' -H 'Upgrade: websocket' -H 'Accept: text/html'
REQ_PATH='/x?next=https://evil.example' ends hub "the request cannot choose the target" "$unknown" GET "${PLAIN[@]}" \
  -H 'X-Forwarded-Host: evil.example' -H 'Forwarded: host=evil.example'
ends hub "a forged Host picks nothing but the configured hub" evil.example GET "${PLAIN[@]}"

hub="hub.${TLS_DOMAIN}"
send "$hub" GET "${OPEN[@]}"
ok_if "the hub address opens the hub page of the auth service, after the sign-in" \
  test "$CODE $LOCATION $AUTH_HITS" = "200  2"
REQ_PATH=/nothing send "$hub" GET "${OPEN[@]}"
ok_if "an unknown page on the hub is the hub, with no redirect" test "$CODE $LOCATION $AUTH_HITS" = "200  2"
REQ_PATH=/nothing send "$hub" GET "${OPEN[@]}" -H 'X-Signed-Out: 1'
ok_if "signed out, an unknown page on the hub asks for the sign-in" test "$CODE $LOCATION" = "302 http://login.invalid/"
send "$hub" GET "${OPEN[@]}" -H 'X-Stub-Missing: 1'
ok_if "an older auth service: the hub leads to the console's personas" \
  test "$CODE $LOCATION" = "302 https://admin.${TLS_DOMAIN}/personas"
REQ_PATH=/personas send "admin.${TLS_DOMAIN}" GET "${OPEN[@]}" -H 'X-Stub-Missing: 1'
ok_if "and that page never leads back to the hub" test "$CODE $LOCATION" = "404 "
for old in /hub /hub/; do
  REQ_PATH="$old" ends "$HUB" "console ${old}" "admin.${TLS_DOMAIN}" GET "${OPEN[@]}"
done
send "$hub" GET "${OPEN[@]}" -H 'X-Signed-Out: 1'
ok_if "the hub address asks for the sign-in" test "$CODE $LOCATION" = "302 http://login.invalid/"
ends 404 "POST to the hub" "$hub" POST -H 'Sec-Fetch-Site: same-origin'

for dead in "gamma-web.${TLS_DOMAIN}" "delta-web.${TLS_DOMAIN}"; do
  own=(-H 'Sec-Fetch-Site: same-origin')
  ends hub "stopped app ${dead}" "$dead" GET "${OPEN[@]}"
  ends hub "stopped app ${dead}, no Sec-Fetch headers" "$dead" GET "${PLAIN[@]}"
  ends 502 "stopped app ${dead}, background request" "$dead" GET -H 'Sec-Fetch-Dest: empty' -H 'Sec-Fetch-Mode: cors'
  ends 502 "stopped app ${dead}, image request" "$dead" GET -H 'Accept: image/*'
  ends 502 "stopped app ${dead}, POST" "$dead" POST "${own[@]}" "${PLAIN[@]}"
  ends 502 "stopped app ${dead}, WebSocket" "$dead" GET "${own[@]}" "${PLAIN[@]}" -H 'Connection: Upgrade' -H 'Upgrade: websocket'
done
for host in "alpha-hermes.${TLS_DOMAIN}" "${TLS_DOMAIN}"; do
  REQ_PATH=/own502 ends 502 "${host}: an app's own 502 is left alone" "$host" GET "${OPEN[@]}"
  REQ_PATH=/hangup ends 502 "${host}: a running app that drops the connection" "$host" GET "${OPEN[@]}"
done

# An unknown page on an address that does exist, answered by Caddy itself.
for spot in "status.${TLS_DOMAIN} /nothing" "status.${TLS_DOMAIN} /status/nothing" "status.${TLS_DOMAIN} /status/full" \
  "${TLS_DOMAIN} /status/nothing" "${TLS_DOMAIN} /status/full" "${TLS_DOMAIN} /hub/nothing" "matrix.${TLS_DOMAIN} /" \
  "matrix.${TLS_DOMAIN} /nothing"; do
  host="${spot% *}"; REQ_PATH="${spot#* }"
  ends hub "unknown page ${host}${REQ_PATH}" "$host" GET "${OPEN[@]}"
  ok_if "${host}${REQ_PATH}: nothing is forwarded to a service" test "$APP_HITS$STATUS_HITS" = 00
  ends 404 "${host}${REQ_PATH}, a script request" "$host" GET -H 'Sec-Fetch-Dest: empty' -H 'Sec-Fetch-Mode: cors'
  ends 404 "${host}${REQ_PATH}, an image request" "$host" GET -H 'Accept: image/*'
  ends 404 "${host}${REQ_PATH}, POST" "$host" POST "${PLAIN[@]}" -H 'Sec-Fetch-Site: same-origin'
  ends 404 "${host}${REQ_PATH}, WebSocket" "$host" GET "${PLAIN[@]}" -H 'Connection: Upgrade' -H 'Upgrade: websocket'
  if [[ "$host" != matrix.* ]]; then
    send "$host" GET "${OPEN[@]}" -H 'X-Signed-Out: 1'
    ok_if "${host}${REQ_PATH}: signed out, the sign-in comes first" test "$CODE $LOCATION" = "302 http://login.invalid/"
  fi
done
for path in /_matrix/key/v2/server /_matrix /_synapse/admin/v1/users; do
  REQ_PATH="$path" ends 404 "the Matrix API keeps its own error: ${path}" "matrix.${TLS_DOMAIN}" GET "${OPEN[@]}"
done

# A server's own 404: to the hub for a page, unchanged for anything else.
MISSING=(-H 'X-Stub-Missing: 1')
untouched() {  # DESC HOST METHOD [curl args...]: the server's 404, as it sent it bar the Haven cookie.
  local desc="$1"; shift
  send "$@" "${MISSING[@]}"
  if [[ "$CODE" == 404 && -z "$LOCATION" ]] && grep -qi '^x-upstream: kept' "$WORK/hdrs" &&
    { [[ "$2" == HEAD ]] || grep -q upstream-not-found "$WORK/body"; }; then pass "own 404 kept: $desc"
  else fail "$desc: want the server's 404; got $CODE ${LOCATION:-no Location}"; fi
  # The auth service is the one server whose Haven cookie is its own.
  [[ "${REQ_PATH:-}" == /auth/* ]] || ok_if "$desc: no Haven cookie or Clear-Site-Data gets through" \
    test "$(grep -Eic '^(set-cookie: *haven_auth|clear-site-data)' "$WORK/hdrs" || true)" = 0
}
for spot in "admin.${TLS_DOMAIN} /nothing" "admin.${TLS_DOMAIN} /persona" "admin.${TLS_DOMAIN} /auth/admin-nothing" \
  "${TLS_DOMAIN} /auth/nothing" "id.${TLS_DOMAIN} /nothing" "id.${TLS_DOMAIN} /ui/nothing"; do
  host="${spot% *}"; REQ_PATH="${spot#* }"
  ends hub "a server's 404 for a page: ${host}${REQ_PATH}" "$host" GET "${OPEN[@]}" "${MISSING[@]}"
  ends hub "a server's 404, no Sec-Fetch headers: ${host}${REQ_PATH}" "$host" GET "${PLAIN[@]}" "${MISSING[@]}"
  untouched "${host}${REQ_PATH} fetch()" "$host" GET -H 'Sec-Fetch-Dest: empty' -H 'Sec-Fetch-Mode: cors'
  untouched "${host}${REQ_PATH} image" "$host" GET -H 'Accept: image/*'
  untouched "${host}${REQ_PATH} POST" "$host" POST "${PLAIN[@]}" -H 'Sec-Fetch-Site: same-origin'
  ends 200 "a page the server has: ${host}${REQ_PATH}" "$host" GET "${OPEN[@]}"
done
REQ_PATH=/nothing send "admin.${TLS_DOMAIN}" GET "${OPEN[@]}" "${MISSING[@]}" -H 'X-Signed-Out: 1'
ok_if "signed out, an unknown console page goes to the sign-in" test "$CODE $LOCATION" = "302 http://login.invalid/"
# Paths that keep their own 404: what the hub and the sign-in lead through, so
# there is no loop, and Kanidm's setup links, OpenID Connect and files.
for spot in "admin.${TLS_DOMAIN} /personas" "admin.${TLS_DOMAIN} /deploy-log" "${TLS_DOMAIN} /auth/login" \
  "id.${TLS_DOMAIN} /ui/oauth2?client_id=x" "id.${TLS_DOMAIN} /ui/oauth2/consent" "id.${TLS_DOMAIN} /ui/login" \
  "id.${TLS_DOMAIN} /ui/login/begin" "id.${TLS_DOMAIN} /ui/reset?token=x" "id.${TLS_DOMAIN} /oauth2/openid/x" \
  "id.${TLS_DOMAIN} /.well-known/x" "id.${TLS_DOMAIN} /pkg/x.css" "id.${TLS_DOMAIN} /status"; do
  host="${spot% *}"; REQ_PATH="${spot#* }"
  untouched "${host}${REQ_PATH}" "$host" GET "${OPEN[@]}"
done
for path in /v1/self /scim/v1/Entry /ui/admin/persons /ui/api/admin/groups; do
  REQ_PATH="$path" ends 404 "blocked Kanidm admin address ${path}" "id.${TLS_DOMAIN}" GET "${OPEN[@]}"
done
REQ_PATH='/nothing?token=LEAKCHECK' ends hub "the requested address is not carried along" "id.${TLS_DOMAIN}" GET "${OPEN[@]}" "${MISSING[@]}"
caddy_output() { if [[ "$run_mode" == bin ]]; then cat "$WORK/caddy.log"; else docker logs "$CADDY_CONTAINER" 2>&1; fi; }
ok_if "the requested address is in no proxy log" test "$(caddy_output | grep -c LEAKCHECK || true)" = 0
unset REQ_PATH

# Each outage: a plain error, never a redirect, so the hub cannot loop.
kill "$WEBUI_PID"; wait "$WEBUI_PID" 2>/dev/null || true
ends hub "stopped Open WebUI" "${TLS_DOMAIN}" GET "${OPEN[@]}"
ends 502 "stopped Open WebUI, API POST" "${TLS_DOMAIN}" POST
kill "$ADMIN_PID"; wait "$ADMIN_PID" 2>/dev/null || true
REQ_PATH=/personas ends 502 "console down: its pages are a plain error" "admin.${TLS_DOMAIN}" GET "${OPEN[@]}"
send "$hub" GET "${OPEN[@]}"
ok_if "console down: the hub still opens" test "$CODE $LOCATION" = "200 "
kill "$AUTH_PID"; wait "$AUTH_PID" 2>/dev/null || true
for host in "$hub" "admin.${TLS_DOMAIN}" "${TLS_DOMAIN}" "alpha-hermes.${TLS_DOMAIN}" "gamma-web.${TLS_DOMAIN}" "$unknown"; do
  ends 502 "auth down: ${host}" "$host" GET "${OPEN[@]}"
done
unset REQ_PATH

# Untrusted networks: the same config with loopback taken off the allowlist, so
# these requests are the outsider's. Every dead end must still just hang up.
STRICT_PORT="$(free_port)"
sed -e "s/http_port ${CADDY_PORT}/http_port ${STRICT_PORT}/" -e 's#remote_ip 127\.0\.0\.1/8 ::1 #remote_ip #' \
  "$WORK/test.Caddyfile" > "$WORK/strict.Caddyfile"
ok_if "the untrusted-source fixture dropped loopback" bash -c '! grep -q "not remote_ip 127" "$1"' _ "$WORK/strict.Caddyfile"
if [[ "$run_mode" == bin ]]; then
  "$CADDY_BIN" run --config "$WORK/strict.Caddyfile" --adapter caddyfile >"$WORK/strict.log" 2>&1 & PIDS+=($!)
else
  STRICT_CONTAINER="haven-guard-strict-$$"
  docker run -d --rm --name "$STRICT_CONTAINER" --network host \
    -e TLS_DOMAIN -e LOCAL_DOMAIN -e ACME_EMAIL -e ACME_CA \
    -v "$WORK:$WORK:ro" "$CADDY_TEST_IMAGE" \
    caddy run --config "$WORK/strict.Caddyfile" --adapter caddyfile >/dev/null
fi
for _ in $(seq 1 60); do
  (exec 3<>"/dev/tcp/127.0.0.1/${STRICT_PORT}") 2>/dev/null && break
  sleep 0.5
done
CADDY_PORT="$STRICT_PORT"
for host in "hermes.${LOCAL_DOMAIN}" 192.0.2.10 "$unknown" "gamma-web.${TLS_DOMAIN}" "$hub" "admin.${TLS_DOMAIN}" "status.${TLS_DOMAIN}" "id.${TLS_DOMAIN}" "matrix.${TLS_DOMAIN}"; do
  ends 000 "untrusted source is aborted: ${host}" "$host" GET "${OPEN[@]}" "${PLAIN[@]}"
done

sleep 0.5
ok_if "no backend hit arrived after its request was counted" test "$(wc -l < "$WORK/hits")" = "$SEEN"

# --- #685: who may open what, with the real auth service behind Caddy ---------
ok_if "access by owner, role and grant (test-persona-access.py)" python3 -B "${HAVEN_APP_DIR}/scripts/test-persona-access.py"

if (( FAILED )); then
  printf '\nsame-origin guard tests FAILED\n' >&2
  exit 1
fi
printf '\nsame-origin guard tests passed\n'
