#!/usr/bin/env python3
"""
FILE: status/test_hub_urls.py
PURPOSE (plain English):
    Offline tests for the small status API (#479). The pages moved to the admin
    console (#440, #477); status/app.py now answers only:
      /status/healthz, /status/health-summary, /status/api (names and states),
      /, /status and /hub (302 to the console, or a plain-text note with TLS
      off), and, for the console only, /status/full and /status/diagnostic.

    Proven here, against a real HTTP server on loopback with synthetic data
    (no Docker, no network beyond loopback):
      (a) /status/api carries only generated, overall and name + state per
          row: no log tail, error line, detail or hint text;
      (b) /status/full still returns the full data, and so does the diagnostic
          POST, when the request did not pass through a proxy;
      (c) a request carrying a forwarding header (what Caddy adds) is refused
          404 on /status/full and /status/diagnostic, in every path spelling
          the handler accepts;
      (d) TLS on: / and /status answer 302 to https://admin.<TLS_DOMAIN>/status
          and /hub to .../hub, built from the configured domain only: a forged
          Host or X-Forwarded-Host never changes the target; an unusable
          TLS_DOMAIN gives the note, never a redirect;
      (e) TLS off: /, /status and /hub answer a plain-text note naming /health
          and /status/api;
      (f) render_html, render_hub and the diagnostic page are gone, and the
          server identity is unchanged.

USAGE:
    python3 status/test_hub_urls.py

EXIT CODES:
    0  every assertion passed
    1  one or more assertions failed
"""

import http.client
import importlib.util
import json
import os
import sys
import threading
from http.server import ThreadingHTTPServer

PASS = 0
FAIL = 0

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_PATH = os.path.join(REPO_ROOT, "status", "app.py")

SECRET_LINE = "Traceback: secret-token-in-log"
FULL = {
    "generated": "2026-01-01 00:00:00 UTC",
    "overall": "warn",
    "services": [{"name": "Open WebUI", "state": "ok", "detail": "up 12ms", "hint": "docker logs x"}],
    "checks": [{"name": "Backups", "state": "warn", "detail": "stale 40h", "hint": "run backup"}],
    "jobs": [{"name": "Backup", "state": "ok", "detail": "ok", "hint": ""}],
    "logs": {"open-webui": [SECRET_LINE]},
    "errors": [{"source": "open-webui", "line": SECRET_LINE}],
}


def ok(msg):
    global PASS
    PASS += 1
    print(f"ok   {msg}")


def bad(msg):
    global FAIL
    FAIL += 1
    print(f"FAIL {msg}", file=sys.stderr)


def check(label, got, want):
    if got == want:
        ok(label)
    else:
        bad(f"{label} (want {want!r}, got {got!r})")


def load(tls_enabled, tls_domain):
    """Fresh import per case: app.py reads its environment at import time."""
    os.environ["LOCAL_DOMAIN"] = "jarvis.lan"
    os.environ["TLS_ENABLED"] = tls_enabled
    os.environ["TLS_DOMAIN"] = tls_domain
    spec = importlib.util.spec_from_file_location("status_app_under_test", APP_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.collect_status = lambda force=False: FULL
    return mod


class Server:
    def __init__(self, mod):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), mod.Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def request(self, method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        out = (resp.status, {k.lower(): v for k, v in resp.getheaders()}, body)
        conn.close()
        return out

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


# --- (a), (b), (c), (f): TLS on ---------------------------------------------
mod = load("yes", "daemonhub.dev")
srv = Server(mod)
try:
    code, hdrs, body = srv.request("GET", "/status/api")
    check("/status/api answers 200 JSON", (code, hdrs["content-type"].split(";")[0]),
          (200, "application/json"))
    data = json.loads(body)
    check("/status/api keys are exactly generated, overall and the three lists",
          sorted(data), ["checks", "generated", "jobs", "overall", "services"])
    check("/status/api rows carry only name and state",
          sorted({k for rows in (data["services"], data["checks"], data["jobs"]) for r in rows for k in r}),
          ["name", "state"])
    check("/status/api keeps the names and states", data["checks"], [{"name": "Backups", "state": "warn"}])
    for needle in (SECRET_LINE, "stale 40h", "docker logs", "up 12ms", "run backup", "Traceback"):
        check(f"/status/api has no {needle!r}", needle in body.decode(), False)
    check("/status/api has no logs or errors key", ("logs" in data, "errors" in data), (False, False))

    code, _, body = srv.request("GET", "/status/full")
    check("/status/full still has the full data internally", (code, json.loads(body)), (200, FULL))
    code, _, body = srv.request("GET", "/status/full/")
    check("/status/full/ (trailing slash) is the same internal endpoint", code, 200)
    code, hdrs, body = srv.request("POST", "/status/diagnostic")
    check("the diagnostic bundle is still built for the console",
          (code, "attachment" in hdrs.get("content-disposition", "")), (200, True))

    for fwd in ({"X-Forwarded-For": "203.0.113.9"}, {"X-Forwarded-Host": "x.example"},
                {"X-Forwarded-Proto": "https"}, {"Forwarded": "for=203.0.113.9"}, {"Via": "1.1 caddy"}):
        name = next(iter(fwd))
        for path in ("/status/full", "/status/full/", "/status/full?x=1", "//status/full"):
            code, _, body = srv.request("GET", path, fwd)
            check(f"{name}: GET {path} is 404 and leaks nothing",
                  (code, SECRET_LINE in body.decode()), (404, False))
        check(f"{name}: POST /status/diagnostic is 404",
              srv.request("POST", "/status/diagnostic", fwd)[0], 404)
    for path in ("/status/FULL", "/STATUS/full", "/status//full", "/status%2Ffull",
                 "/status/full%00", "/status/api/full", "/status/healthz/full"):
        code, _, body = srv.request("GET", path)
        check(f"GET {path} is not the full data", (code, SECRET_LINE in body.decode()), (404, False))

    check("/status/healthz is ok", srv.request("GET", "/status/healthz")[::2], (200, b"ok"))
    check("/status/health-summary reports the overall state with 503 for warn",
          (srv.request("GET", "/status/health-summary")[0], srv.request("GET", "/status/health-summary")[2]),
          (503, b"warn"))
    check("an unknown path is 404", srv.request("GET", "/nope")[0], 404)

    # (d) redirects
    for path, want in (("/", "/status"), ("/status", "/status"), ("/status/", "/status"), ("/hub", "/hub"),
                       ("/hub/", "/hub"), ("/status?x=1", "/status")):
        code, hdrs, _ = srv.request("GET", path)
        check(f"TLS on: GET {path} -> 302 to the console",
              (code, hdrs.get("location")), (302, "https://admin.daemonhub.dev" + want))
    for forged in ({"Host": "evil.example"}, {"X-Forwarded-Host": "evil.example"},
                   {"Forwarded": "host=evil.example"}, {"Origin": "https://evil.example"}):
        for path in ("/status", "/hub", "/"):
            code, hdrs, _ = srv.request("GET", path, forged)
            check(f"TLS on: forged {next(iter(forged))} cannot steer {path}",
                  (code, hdrs.get("location", "").startswith("https://admin.daemonhub.dev/")), (302, True))
    code, hdrs, _ = srv.request("GET", "//evil.example/hub")
    check("a protocol-relative path never redirects off-site", hdrs.get("location"), None)
    check("the console's names are gone", [hasattr(mod, n) for n in ("render_html", "render_hub", "_CSS")],
          [False, False, False])
    check("HTTP server identity stays compatible", mod.Handler.server_version, "haven-status")
finally:
    srv.close()

# --- (d) an unusable TLS_DOMAIN never redirects -----------------------------
for label, domain in (("empty", ""), ("path injection", "evil.example/x"), ("userinfo", "a@evil.example"),
                      ("scheme", "https://evil.example"), ("single label", "localhost"),
                      ("newline", "a.example\nSet-Cookie: x=1"), ("space", "a.example b")):
    mod = load("yes", domain)
    srv = Server(mod)
    try:
        code, hdrs, body = srv.request("GET", "/status")
        check(f"TLS on with an unusable TLS_DOMAIN ({label}): no redirect, just the note",
              (code, "location" in hdrs, b"/health" in body), (200, False, True))
    finally:
        srv.close()

# --- (e) TLS off -------------------------------------------------------------
mod = load("no", "daemonhub.dev")
srv = Server(mod)
try:
    for path in ("/", "/status", "/hub", "/hub/"):
        code, hdrs, body = srv.request("GET", path)
        check(f"TLS off: GET {path} answers a plain-text note",
              (code, hdrs["content-type"].split(";")[0], "location" in hdrs), (200, "text/plain", False))
        text = body.decode()
        check(f"TLS off: the {path} note points to /health and /status/api",
              ("/health" in text and "/status/api" in text), True)
        check(f"TLS off: the {path} note has no markup or domain", ("<" in text, "daemonhub.dev" in text),
              (False, False))
    check("TLS off: /status/full is still internal-only data", srv.request("GET", "/status/full")[0], 200)
    check("TLS off: /status/full with a forwarding header is 404",
          srv.request("GET", "/status/full", {"X-Forwarded-For": "1.2.3.4"})[0], 404)
finally:
    srv.close()

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
