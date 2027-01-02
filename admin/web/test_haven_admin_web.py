#!/usr/bin/env python3
"""Offline tests for the haven-admin web console (issues #348, #349, #350 and #388).

A real HTTP server on loopback talks to a fake agent on a real Unix socket in
a temporary directory. No root, Docker, Caddy or network beyond loopback.

    python3 -B admin/web/test_haven_admin_web.py
"""
import http.client
import http.server
import base64
import importlib.machinery
import hashlib
import contextlib
import html
import io
import importlib.util
import inspect
import json
import os
import re
import secrets
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
_loader = importlib.machinery.SourceFileLoader("haven_admin_web", str(HERE / "haven_admin_web.py"))
web = importlib.util.module_from_spec(importlib.util.spec_from_loader(_loader.name, _loader))
_loader.exec_module(web)

DOMAIN = "example.test"
ORIGIN = "https://admin.example.test"
HOSTILE = '<script>alert("x")</script>'
TOKEN = "t" * 43
CATALOG = {"apps": [{"app": "files", "browser_route": True}, {"app": "hermes", "browser_route": True},
                    {"app": "sample-web", "browser_route": False}]}
JOB = "0123456789abcdef0123456789abcdef"
WRITES = {"create_persona", "set_apps", "set_internet", "reapply_routes", "disable_persona", "enable_persona",
          "archive_persona", "restore_persona", "doctor", "app_credential_reveal", "app_credential_reset",
          "app_credential_set", "enable_persona_encryption", "encrypt_persona", "remove_persona_plaintext",
          "delete_persona", "backup_run", "secret_set", "github_token_set", "secret_rotate", "secret_policy_set", "key_reminder_set",
          "key_reminder_done", "cloudflare_rotate", "rotate_all_keys", "secrets_test",
          "matrix_profile_connect", "matrix_profile_disconnect", "matrix_profile_remove", "matrix_profile_code",
          "matrix_account_create", "matrix_password_reset", "matrix_account_update", "matrix_device_remove",
          "matrix_account_remove", "matrix_restart",
          "matrix_group_create", "matrix_group_members", "matrix_group_delete", "set_persona_limit",
          "user_invite", "user_reset", "user_role", "user_disable", "user_enable", "user_remove", "user_link_matrix",
          "matrix_link_answer"}      # user_remove_plan only reads
SECRETS = ("hunter2", "supersecretvalue123", "abcdefghijklmnop0123", "A1" * 20)
DOCTOR_RESULT = {
    "exit": 2, "overall": "fail", "summary": {"pass": 1, "warn": 1, "fail": 1}, "truncated": False,
    "groups": {
        "pass": [{"section": "Host", "text": "Disk 40% full"}],
        "warn": [{"section": "Host", "text": "memory API_TOKEN=supersecretvalue123"}],
        "fail": [{"section": HOSTILE, "text": f"{HOSTILE} is down password=hunter2"}],
    },
    "remedies": [{"level": "fail", "text": "Authorization: Bearer abcdefghijklmnop0123 <img src=x onerror=alert(1)>"}],
}


def statement(role):
    """A header shaped like the auth service's statement. Only the agent checks a signature."""
    claims = base64.urlsafe_b64encode(json.dumps({"role": role}).encode()).decode().rstrip("=")
    return {"X-Haven-Identity": f"{claims}.{'s' * 86}"}


def persona(name, apps=("hermes", "files"), routes=("files",), internet=False, **more):
    entry = {"persona": name, "apps": list(apps), "internet": internet, "enabled": bool(apps),
             "identity": "verified" if apps else "disabled",
             "routes": [{"app": app, "host": f"{name}-{app}"} for app in routes],
             "containers": {app: "running" for app in apps}, "backup": "covered", "last_apply": None}
    entry.update(more)
    return entry


class FakeAgent(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path):
        self.requests = []
        self.role = "admin"
        self.reply = {"ok": True, "result": {"personas": []}}
        # Replies for other operations; "list" (and anything unset) gets self.reply, and so does
        # "list_names" (#713), whose rows are the list's with less in them, unless a test sets its own.
        # Encryption is on by default (#504): without the marker a persona cannot be created.
        self.replies = {"catalog": {"ok": True, "result": CATALOG},
                        "matrix_cleanups": {"ok": True, "result": {"state": "ok", "open": [], "truncated": False}},
                        "encryption_status": {"ok": True, "result": {
                            "ready": True, "personas": [],
                            "host": {"cryptography": True, "boot_units": True, "filesystem": True,
                                     "device_key": True, "marker": "present"}}}}

        class Handler(socketserver.StreamRequestHandler):
            def handle(handler):
                request = json.loads(handler.rfile.readline())
                self.requests.append(request)
                op = request.get("op")
                reply = self.replies.get(op, self.replies.get("list", self.reply) if op == "list_names" else self.reply)
                # The agent says who is looking (#686): an admin unless a test says otherwise.
                if (self.role and isinstance(reply, dict) and op in ("list", "list_names", "catalog")
                        and isinstance(reply.get("result"), dict)):
                    reply = dict(reply, result={"viewer": {"role": self.role}, **reply["result"]})
                reply = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
                handler.wfile.write(reply + b"\n")

        super().__init__(path, Handler)


FIXTURE = json.loads((HERE / "fixtures" / "status_api.json").read_text(encoding="utf-8"))
DIAGNOSTIC = ("=" * 20 + "\n  haven DIAGNOSTIC BUNDLE\n" + "=" * 20 + "\ngenerated : 2026-12-20 09:30:12 UTC\n"
              "  [WARN] Hermes Agent  slow\n  [hermes-agent] ERROR request_failed password=hunter2hunter2\n")


class FakeStatus(http.server.ThreadingHTTPServer):
    """The status service: records every request, answers from `api` and `diagnostic`."""
    daemon_threads = True

    def __init__(self):
        self.requests = []
        self.api = {"code": 200, "type": "application/json; charset=utf-8", "body": json.dumps(FIXTURE).encode(), "delay": 0}
        self.diagnostic = {"code": 200, "type": "text/plain; charset=utf-8", "body": DIAGNOSTIC.encode(),
                           "extra": {"Content-Disposition": 'attachment; filename="../../evil.sh"'}}
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self):
                outer.requests.append((self.command, self.path))
                spec = outer.api if self.path == "/status/full" else outer.diagnostic
                time.sleep(spec.get("delay", 0))
                self.send_response(spec["code"])
                self.send_header("Content-Type", spec["type"])
                self.send_header("Content-Length", str(len(spec["body"])))
                for key, value in spec.get("extra", {}).items():
                    self.send_header(key, value)
                self.end_headers()
                try:
                    self.wfile.write(spec["body"])
                except OSError:
                    pass

            do_GET = do_POST = answer

        super().__init__(("127.0.0.1", 0), Handler)


def key_row(name, health="works", **more):
    handling = "reminder" if name in web.REMINDER_USES else "pasted"
    row = {"name": name, "credential": "A key", "provider": "Provider", "used": "somewhere", "handling": handling,
           "link": "https://console.runpod.io/user/settings", "persona": None, "required": True, "health": health,
           "checked": int(time.time()) if health in ("works", "rejected") else None, "unreachable": False,
           "date": None, "reminder": None, "disabled": False, "stale": False}
    row.update(more)
    return row


# One row for every result the page must tell apart.
KEY_FIXTURES = [
    key_row("openrouter-management"),
    key_row("runpod-api", "rejected"),
    key_row("cloudflare-management", "provider unreachable", required=False),
    key_row("cloudflare-dns", handling="rotated", unreachable=True),
    key_row("cloudflare-r2", "cannot be checked", handling="rotated"),
    key_row("openrouter-persona-alpha", stale=True, checked=1700000000, handling="rotated", persona="alpha"),
    key_row("openrouter-canvas-alpha", None, handling="rotated", persona="alpha"),
    key_row("github-persona-alpha", "not set up", persona="alpha", required=False),
    key_row("openrouter-persona-beta", "cannot be checked", disabled=True, handling="rotated", persona="beta"),
    key_row("tailscale-auth-key", "cannot be checked", date="2026-01-01", reminder="tailscale-auth-key"),
    key_row("pr-update-token", "not set up"),
]


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.socket_path = os.path.join(self.tmp.name, "agent.sock")
        self.agent = FakeAgent(self.socket_path)
        threading.Thread(target=self.agent.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.status = FakeStatus()
        threading.Thread(target=self.status.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.server = web.Server(("127.0.0.1", 0), DOMAIN, self.socket_path,
                                 ("127.0.0.1", self.status.server_address[1]), "127.0.0.1")
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.agent.shutdown()
        self.agent.server_close()
        self.status.shutdown()
        self.status.server_close()
        self.tmp.cleanup()

    def personas(self, *entries):
        self.agent.reply = {"ok": True, "result": {"personas": list(entries)}}

    def get(self, path="/personas", method="GET", headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            headers = dict(response.getheaders())
            headers["cookies"] = response.headers.get_all("Set-Cookie") or []
            return response.status, headers, response.read().decode()
        finally:
            conn.close()

    def post(self, path, fields, token=TOKEN, cookie=None, origin=ORIGIN, extra=None):
        headers = {"Content-Type": "application/x-www-form-urlencoded", "X-Forwarded-For": "192.0.2.7"}
        if origin is not None:
            headers["Origin"] = origin
        headers["Cookie"] = cookie if cookie is not None else f"__Host-haven_admin_csrf={TOKEN}"
        if token is not None:
            fields = [("csrf", token)] + list(fields)
        headers.update(extra or {})
        headers = {k: v for k, v in headers.items() if v is not None}
        return self.get(path, "POST", headers, urllib.parse.urlencode(fields))

    def writes(self):
        return [r for r in self.agent.requests if r.get("op") in WRITES]

    # rendering ------------------------------------------------------------

    def test_zero_personas(self):
        status, headers, body = self.get()
        self.assertEqual(status, 200)
        self.assertIn("No personas are declared yet", body)
        self.assertIn('<a href="/create">Create persona</a>', body)
        self.assertNotIn("haven_admin_persona", "".join(headers["cookies"]))

    def test_personas_table_links_each_name_to_its_page(self):
        self.personas(persona("assistant"), persona("research", apps=("hermes",), routes=("hermes",), internet=True,
                                                    last_apply={"op": "set_internet", "state": "failed",
                                                                "finished": "2026-12-17T10:00:00Z"}),
                      persona("paused", apps=(), routes=()))
        status, _, body = self.get("/personas")
        self.assertEqual(status, 200)
        for name in ("assistant", "research", "paused"):
            self.assertIn(f'<a href="/persona?name={name}">{name}</a>', body)
        self.assertIn("set_internet failed at 2026-12-17T10:00:00Z", body)
        self.assertIn("disabled", body)
        # Each valid row has a checkbox in its first cell (#478).
        self.assertEqual(body.count('<td class="select"><input type="checkbox" name="persona" value='), 3)
        self.assertIn('<span class="sr">Select</span>', body)
        # The table holds no app tiles, forms or create form.
        for absent in ("assistant-files.example.test", 'action="/apps"', 'action="/create"'):
            self.assertNotIn(absent, body)
        self.assertEqual(self.agent.requests, [{"op": "list"}])

    def test_one_persona_assistant_files_link(self):
        self.personas(persona("assistant"))
        status, _, body = self.get("/persona?name=assistant")
        self.assertEqual(status, 200)
        self.assertIn('href="https://assistant-files.example.test/"', body)
        self.assertIn('data-probe="https://assistant-files.example.test/"', body)
        self.assertIn('rel="noopener noreferrer"', body)
        self.assertIn("<strong>hermes</strong>: no browser route", body)
        self.assertIn("<h1>assistant</h1>", body)
        self.assertNotIn('class="chips"', body)
        self.assertEqual(self.agent.requests, [{"op": "list"}, {"op": "catalog"}])

    def test_persona_page_shows_only_that_persona(self):
        self.personas(persona("assistant"), persona("research", apps=("hermes",), routes=("hermes",), internet=True),
                      persona("paused", apps=(), routes=()))
        status, headers, body = self.get("/persona?name=research")
        self.assertEqual(status, 200)
        self.assertIn('href="https://research-hermes.example.test/"', body)
        self.assertNotIn("assistant-files.example.test", body)
        self.assertIn('<a class="nav-link sub is-selected" href="/persona?name=research" aria-current="true">', body)
        self.assertNotIn("haven_admin_persona", "".join(headers["cookies"]))  # the cookie is gone
        _, _, body = self.get("/persona?name=paused")
        self.assertIn("This persona is disabled", body)
        self.assertIn('action="/enable"', body)

    def test_unknown_or_hostile_persona_name_is_a_not_found_page(self):
        self.personas(persona("assistant"))
        for query in ("name=nobody", "name=Assistant", f"name={urllib.parse.quote(HOSTILE)}", "", "name=",
                      "name=assistant&name=assistant", "name=..%2Fx", "name=" + "a" * 27, "persona=assistant"):
            status, headers, body = self.get("/persona?" + query)
            self.assertEqual(status, 404, query)
            self.assertNotIn("<script>alert", body)
            self.assertNotIn("nobody", body)
            self.assertIn('<p class="empty">', body, query)
            self.assertNotIn('action="/apps"', body)
            self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("was not found", self.get("/persona?name=nobody")[2])
        self.assertEqual(self.writes(), [])
        # At most one list call per page load, and no catalog call without a known persona.
        self.agent.requests.clear()
        self.get("/persona?name=nobody")
        self.assertEqual(self.agent.requests, [{"op": "list"}])

    def test_an_outage_is_never_a_not_found_page(self):
        """Caddy sends a 404 page on to the hub (#690), which would hide why the page failed."""
        for reply, job in (({"ok": False, "error": "not_found", "message": "Unknown job id."}, 404), (b"not json", 502)):
            self.agent.reply = reply
            self.assertEqual(self.get(f"/job?id={JOB}")[0], job, reply)
        self.assertEqual(self.get("/persona?name=research")[0], 502)
        self.agent.reply = {"ok": True, "result": ["not", "an", "object"]}
        self.assertEqual(self.get(f"/job?id={JOB}")[0], 502)
        self.assertEqual(self.get("/persona?name=research")[0], 502)

    def test_persona_with_a_list_error_shows_it_without_forms(self):
        self.personas({"persona": "broken", "error": HOSTILE})
        status, _, body = self.get("/persona?name=broken")
        self.assertEqual(status, 200)
        self.assertIn("&lt;script&gt;", body)
        self.assertNotIn("<script>alert", body)
        self.assertNotIn('action="/apps"', body)

    def test_all_displayed_values_escaped(self):
        hostile = persona("assistant", apps=(HOSTILE, "files"), routes=("files",), backup=HOSTILE,
                          containers={"files": HOSTILE}, identity=HOSTILE,
                          last_apply={"op": HOSTILE, "state": HOSTILE, "finished": HOSTILE})
        hostile["routes"].append({"app": HOSTILE, "host": "assistant-x"})
        hostile["routes"].append({"app": "web", "host": '"><img src=x onerror=alert(1)>'})
        self.personas(hostile, {"persona": HOSTILE, "error": HOSTILE}, {"persona": None, "error": HOSTILE})
        _, _, body = self.get("/persona?name=assistant")
        self.assertNotIn("<script>alert", body)
        self.assertNotIn("<img", body)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;", body)
        # Invalid route values are never turned into links.
        self.assertNotIn("assistant-x.example.test", body)
        self.assertNotIn("onerror", body.replace("onerror=alert(1)&gt;", ""))
        # A refusal message from the agent is escaped too.
        self.agent.reply = {"ok": False, "error": "unsafe", "message": HOSTILE}
        status, _, body = self.get()
        self.assertEqual(status, 200)
        self.assertNotIn("<script>alert", body)
        self.assertIn('role="alert">&lt;script&gt;', body)

    def test_agent_unreachable_or_invalid(self):
        self.agent.reply = b"not json"
        _, _, body = self.get()
        self.assertIn("invalid response", body)
        self.agent.reply = {"ok": True, "result": ["not", "an", "object"]}
        _, _, body = self.get()
        self.assertIn("invalid response", body)
        self.agent.shutdown()
        self.agent.server_close()
        os.unlink(self.socket_path)
        status, _, body = self.get()
        self.assertEqual(status, 200)
        self.assertIn("The admin agent is not reachable.", body)

    # HTTP -----------------------------------------------------------------

    def test_methods_and_paths(self):
        for method in ("PUT", "PATCH", "DELETE", "OPTIONS"):
            status, headers, _ = self.get("/personas", method=method)
            self.assertEqual((status, headers.get("Allow")), (405, "GET, HEAD, POST"), method)
        for path in ("/", "/job", "/create/", "/static/console.js"):
            self.assertEqual(self.post(path, [("persona", "research")])[0], 404, path)
        self.assertEqual(self.get("/static/../etc/passwd")[0], 404)
        self.assertEqual(self.get("/favicon.ico")[0], 404)
        self.assertEqual(self.agent.requests, [])
        self.get("/personas", headers={"X-Forwarded-For": "192.0.2.7"})
        self.get("/personas", headers={"X-Forwarded-For": "192.0.2.7, 198.51.100.1"})
        self.get("/personas", method="HEAD")
        self.assertEqual([r for r in self.agent.requests if r["op"] == "list"],
                         [{"op": "list", "client": "192.0.2.7"}, {"op": "list"}, {"op": "list"}])

    def test_security_headers_and_static(self):
        status, headers, body = self.get("/healthz")
        self.assertEqual((status, body), (200, "ok\n"))
        csp = headers["Content-Security-Policy"]
        self.assertIn("default-src 'none'", csp)
        self.assertIn("script-src 'self'", csp)
        self.assertIn("connect-src https://*.example.test;", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Frame-Options"], "DENY")
        self.assertIn("form-action 'self'", csp)
        # Caddy sets no-referrer, which makes browsers send "Origin: null" on
        # POST; the page's meta policy restores the real Origin for its own forms.
        self.assertEqual(headers["Referrer-Policy"], "same-origin")
        _, _, body = self.get("/personas")
        self.assertIn('name="viewport"', body)
        self.assertIn('<meta name="referrer" content="same-origin">', body)
        self.assertNotIn("<style", body)
        self.assertNotIn("<script>", body)

    def test_static_files_are_a_fixed_allowlist(self):
        static = HERE / "static"
        for path, kind in (("/static/console.js", "text/javascript; charset=utf-8"),
                           ("/static/console.css", "text/css; charset=utf-8"),
                           ("/static/logo.svg", "image/svg+xml; charset=utf-8")):
            status, headers, body = self.get(path)
            self.assertEqual((status, headers["Content-Type"]), (200, kind), path)
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertIn("script-src 'self'", headers["Content-Security-Policy"])
            self.assertEqual(body, (static / path.rsplit("/", 1)[1]).read_text(encoding="utf-8"))
            self.assertEqual(self.get(path, method="HEAD")[:2][0], 200)
        self.assertIn('mode: "no-cors"', self.get("/static/console.js")[2])
        # The server serves nothing else from the directory, nor outside it.
        self.assertEqual(sorted(p.name for p in static.iterdir()), ["console.css", "console.js", "logo.svg"])
        for path in ("/static/", "/static", "/static/console.css/", "/static/Console.css", "/static/console.css%00",
                     "/static/%63onsole.css", "/static/../haven_admin_web.py", "/static/../static/console.css",
                     "/static/%2e%2e/haven_admin_web.py", "/static/..%2fhaven_admin_web.py",
                     "/static/%2e%2e%2f%2e%2e%2fetc/passwd", "/static//etc/passwd", "/static/.%2e/README.md",
                     "/static/..\\README.md", "/static/README.md", "/static/console.map"):
            self.assertEqual(self.get(path)[0], 404, path)
        self.assertEqual(self.agent.requests, [])

    def test_static_assets_have_no_external_urls_and_stay_small(self):
        total = 0
        for name in ("console.css", "console.js"):
            text = (HERE / "static" / name).read_text(encoding="utf-8")
            total += len(text.encode("utf-8"))
            self.assertNotIn("http://", text)
            self.assertNotIn("https://", text)
            self.assertNotIn("@import", text)
        self.assertLess(total, 24 * 1024)
        # The logo is self-contained and on every page.
        logo = (HERE / "static" / "logo.svg").read_text(encoding="utf-8")
        self.assertLess(len(logo), 2 * 1024)
        self.assertEqual(logo.count("http"), 1)  # the SVG namespace only
        for bad in ("<script", "style", "href", "url(", "<image", "<text"):
            self.assertNotIn(bad, logo)
        for path in ("/", "/create", "/system"):
            body = self.get(path)[2]
            self.assertIn('<link rel="icon" type="image/svg+xml" href="/static/logo.svg">', body, path)
            self.assertIn('<a class="brand" href="/"><span>Haven</span></a>', body, path)
        self.assertIn(".brand::before{", (HERE / "static" / "console.css").read_text(encoding="utf-8"))

    def test_pages_have_no_inline_script_style_or_style_attribute(self):
        self.agent.reply = {"ok": True, "result": {"personas": [persona("research"), persona("lab", apps=())]}}
        self.agent.replies["job"] = {"ok": True, "result": {"op": "doctor", "state": "succeeded", "steps": [],
                                                           "persona": None, "result": DOCTOR_RESULT}}
        self.agent.replies["status"] = {"ok": True, "result": persona("research")}
        pages = ["/", "/status", "/personas", "/persona?name=lab", "/persona?name=research", "/persona?name=nobody",
                 "/persona", "/create", "/create?with=hermes", "/system", f"/job?id={JOB}", "/disable?persona=research",
                 "/app-disable?persona=research&app=files", "/archive?persona=lab"]
        for path in pages:
            _, _, body = self.get(path)
            lowered = body.lower()
            self.assertIn('<meta name="referrer" content="same-origin">', body, path)
            self.assertIn('<link rel="stylesheet" href="/static/console.css">', body, path)
            self.assertNotIn("<style", lowered, path)
            self.assertNotRegex(lowered, r"<script(?![^>]*\bsrc=)", path)
            self.assertNotRegex(lowered, r"\sstyle\s*=", path)

    # sidebar shell (#438) ---------------------------------------------------

    def shell_pages(self):
        self.agent.reply = {"ok": True, "result": {"personas": [persona("research"), persona("lab", apps=())]}}
        self.agent.replies["job"] = {"ok": True, "result": {"op": "set_apps", "state": "succeeded", "steps": [],
                                                           "persona": "research"}}
        self.agent.replies["status"] = {"ok": True, "result": persona("research")}

    def current_items(self, body):
        import re
        return re.findall(r'<a class="nav-link[^"]*" href="([^"]*)" aria-current="page"', body)

    def test_every_page_renders_in_the_shell_with_one_current_item(self):
        expected = {"/": "/status", "/status": "/status", "/personas": "/personas", "/persona?name=lab": "/persona?name=lab",
                    "/create": "/create", "/archives": "/archives", "/system": "/system",
                    f"/job?id={JOB}": "/persona?name=research", "/disable?persona=research": "/persona?name=research",
                    "/archive?persona=lab": "/persona?name=lab"}
        self.shell_pages()
        for path, want in expected.items():
            self.agent.replies["status"] = {"ok": True, "result": persona("lab", apps=()) if "lab" in path
                                            else persona("research")}
            status, _, body = self.get(path)
            self.assertEqual(status, 200, path)
            for part in ('<nav id="nav" class="sidebar" aria-label="Console">', '<main id="content" tabindex="-1">',
                         'class="topbar"', 'class="page-header"', "admin.example.test"):
                self.assertIn(part, body, (path, part))
            for label in ("Status", "Personas", "Create persona", "Archived personas", "Hub", "System health"):
                self.assertIn(f"<span>{label}</span>", body, (path, label))
            for gone in ("Shared services", "Dashboard"):
                self.assertNotIn(f"<span>{gone}</span>", body, path)
            current = self.current_items(body)
            # A persona's pages mark that persona item (aria-current="true"), never a second "page" item.
            self.assertEqual(current, [want] if not want.startswith("/persona?") else [], path)
        _, _, body = self.get("/system")
        self.assertEqual(self.current_items(body), ["/system"])
        _, _, body = self.get("/personas")
        self.assertEqual(self.current_items(body), ["/personas"])
        _, _, body = self.get("/status")
        self.assertEqual(self.current_items(body), ["/status"])
        self.assertLess(body.index('href="/status"'), body.index('href="/personas"'))
        self.assertNotIn("<span>Dashboard</span>", body)
        self.agent.replies["status"] = {"ok": True, "result": persona("lab", apps=())}
        _, _, body = self.get("/archive?persona=lab")
        self.assertIn('href="/persona?name=lab" aria-current="true"', body)
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn('href="/persona?name=research" aria-current="true"', body)

    def test_sidebar_has_one_item_per_persona_and_a_skip_link_first(self):
        self.shell_pages()
        for path in ("/", "/personas", "/system", f"/job?id={JOB}", "/disable?persona=research"):
            _, _, body = self.get(path)
            self.assertIn('class="nav-link sub', body)
            self.assertEqual(body.count('class="nav-link sub'), 2, path)
            self.assertIn('href="/persona?name=research"', body)
            self.assertIn('href="/persona?name=lab"', body)
            first_link = body.index("<a ")
            self.assertTrue(body[first_link:].startswith('<a class="skip" href="#content">Skip to content</a>'), path)
            self.assertEqual(body.index('id="content"') > body.index('class="skip"'), True)
            # Reachable without JavaScript: the menu link goes to the nav anchor.
            self.assertIn('<a class="menu-link" href="#nav"', body)
            self.assertIn('<nav id="nav"', body)

    def test_sidebar_names_come_only_from_the_agents_list(self):
        self.agent.reply = {"ok": True, "result": {"personas": [
            persona("research"), persona(HOSTILE), persona("bad<b>", error="x"), {"persona": "x" * 40}]}}
        self.agent.replies["status"] = {"ok": True, "result": persona("research")}
        for path in ("/", "/personas", "/system", "/disable?persona=research"):
            _, _, body = self.get(path)
            self.assertEqual(body.count('class="nav-link sub'), 1, path)
            self.assertNotIn("<script>alert", body)
            self.assertNotIn("<b>", body)
        # A name in the query or a job that is not in the list never reaches the menu.
        self.agent.reply = {"ok": True, "result": {"personas": [persona("research")]}}
        self.agent.replies["job"] = {"ok": True, "result": {"op": "set_apps", "state": "failed", "steps": [],
                                                           "persona": "ghost"}}
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertEqual(body.count('class="nav-link sub'), 1)
        self.assertNotIn('class="nav-link sub is-selected', body)
        self.assertEqual(self.current_items(body), ["/personas"])
        self.agent.shutdown()
        self.agent.server_close()
        os.unlink(self.socket_path)
        status, _, body = self.get("/system", headers=statement("admin"))
        self.assertEqual((status, body.count('class="nav-link sub')), (200, 0))

    def test_shell_assets_stay_within_the_rules(self):
        css = (HERE / "static" / "console.css").read_text(encoding="utf-8")
        for token in ("--side-bg", "--space-2", "--radius", "prefers-color-scheme:dark", "focus-visible", ":target",
                      "max-width:48rem"):
            self.assertIn(token, css)
        icons = web.ICONS
        self.assertGreaterEqual(len(icons), 10)
        for name, markup in icons.items():
            self.assertNotIn("http", markup, name)
            self.assertNotIn("<script", markup, name)

    # forms (#349) ---------------------------------------------------------

    def token_from(self, body):
        marker = 'name="csrf" value="'
        start = body.index(marker) + len(marker)
        return body[start:body.index('"', start)]

    def test_forms_render_with_csrf_and_catalog(self):
        self.personas(persona("assistant"), persona("paused", apps=(), routes=()))
        _, headers, body = self.get("/persona?name=assistant")
        [csrf] = [c for c in headers["cookies"] if c.startswith("__Host-haven_admin_csrf=")]
        token = csrf.split(";")[0].split("=", 1)[1]
        for flag in ("Path=/", "Secure", "HttpOnly", "SameSite=Strict"):
            self.assertIn(flag, csrf)
        self.assertNotIn("Domain=", csrf)
        self.assertRegex(token, r"^[A-Za-z0-9_-]{43}$")
        self.assertEqual(self.token_from(body), token)
        # apps, internet, "Enable sample-web" (the one app assistant lacks), and the two credential forms
        self.assertEqual(body.count(f'value="{token}"'), 5)
        self.assertNotIn('action="/create"', body)
        _, _, create = self.get("/create", headers={"Cookie": f"__Host-haven_admin_csrf={TOKEN}"})
        self.assertEqual(create.count(f'value="{TOKEN}"'), 1)
        self.assertIn('action="/create"', create)
        self.assertIn('pattern="[a-z][a-z0-9\\-]{0,25}"', create)
        self.assertIn('data-reserved="backup canvas deploy hermes ollama webui"', create)
        self.assertIn('data-taken="assistant paused"', create)
        for app in ("files", "hermes", "sample-web"):
            self.assertIn(f'name="apps" value="{app}"', create)
        # The selected persona's change forms reflect its current state.
        self.assertIn("<h3>Change assistant</h3>", body)
        self.assertIn('name="apps" value="hermes" checked', body)
        self.assertIn('name="apps" value="sample-web">', body)
        self.assertIn('name="internet" value="on"', body)
        self.assertIn("Change network", body)
        for word in ("on", "lan", "tailscale", "off"):
            self.assertIn(f'name="internet" value="{word}"', body)
        # A valid token cookie is reused, not replaced.
        _, headers, body = self.get("/persona?name=assistant", headers={"Cookie": f"__Host-haven_admin_csrf={TOKEN}"})
        self.assertEqual([c for c in headers["cookies"] if "csrf" in c], [])
        self.assertEqual(self.token_from(body), TOKEN)
        # A disabled persona gets only the re-enable form, with no app ticked.
        _, _, body = self.get("/persona?name=paused")
        self.assertNotIn("<h3>Change paused</h3>", body)
        self.assertIn("<h3>Re-enable paused</h3>", body)
        self.assertIn('action="/enable"', body)
        self.assertNotIn(" checked", body.split('action="/enable"')[1].split("</form>")[0])
        self.assertNotIn('href="/disable?', body)
        # Without the catalog there is no form to send.
        self.agent.replies["catalog"] = {"ok": False, "error": "internal", "message": "no catalog"}
        _, _, body = self.get("/persona?name=assistant")
        self.assertNotIn('action="/apps"', body)
        self.assertIn("catalog is not available", body)
        _, _, body = self.get("/create")
        self.assertNotIn('action="/create"', body)
        self.assertIn("catalog is not available", body)

    def test_csrf_and_origin_refused_before_the_agent(self):
        good = [("persona", "research"), ("apps", "files"), ("internet", "off")]
        cases = {
            "no origin": dict(origin=None),
            "null origin": dict(origin="null"),
            "persona app origin": dict(origin="https://assistant-files.example.test"),
            "http origin": dict(origin="http://admin.example.test"),
            "origin with port": dict(origin="https://admin.example.test:8443"),
            "suffix origin": dict(origin="https://admin.example.test.evil.test"),
            "cross-site fetch": dict(extra={"Sec-Fetch-Site": "same-site"}),
            "no token": dict(token=None),
            "no cookie": dict(cookie=""),
            "wrong token": dict(token="u" * 43),
            "short token": dict(token="t" * 42, cookie="__Host-haven_admin_csrf=" + "t" * 42),
            "plain cookie name": dict(cookie=f"haven_admin_csrf={TOKEN}"),
            "two cookies": dict(cookie=f"__Host-haven_admin_csrf={TOKEN}; __Host-haven_admin_csrf={TOKEN}"),
        }
        for name, kwargs in cases.items():
            status, _, body = self.post("/create", good, **kwargs)
            self.assertEqual(status, 403, name)
            self.assertIn("Refused", body, name)
        status, _, _ = self.post("/create", good + [("csrf", TOKEN)])
        self.assertEqual(status, 403)
        self.assertEqual(self.agent.requests, [])
        # The same request with the exact Origin and a matching token goes through.
        self.agent.replies["create_persona"] = {"ok": True, "result": {"job": JOB}}
        status, headers, _ = self.post("/create", good, extra={"Sec-Fetch-Site": "same-origin"})
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))

    def test_form_validation_never_sends_an_unvalidated_value(self):
        self.personas(persona("assistant"))
        bad = {
            "uppercase": [("persona", "Research"), ("apps", "files"), ("internet", "off")],
            "leading digit": [("persona", "1abc"), ("apps", "files"), ("internet", "off")],
            "too long": [("persona", "a" * 27), ("apps", "files"), ("internet", "off")],
            "path": [("persona", "../etc"), ("apps", "files"), ("internet", "off")],
            "space": [("persona", "a b"), ("apps", "files"), ("internet", "off")],
            "newline": [("persona", "abc\nPERSONA_APPS=x"), ("apps", "files"), ("internet", "off")],
            "empty name": [("persona", ""), ("apps", "files"), ("internet", "off")],
            "reserved": [("persona", "hermes"), ("apps", "files"), ("internet", "off")],
            "reserved canvas": [("persona", "canvas"), ("apps", "files"), ("internet", "off")],
            "two names": [("persona", "a"), ("persona", "b"), ("apps", "files"), ("internet", "off")],
            "no apps": [("persona", "research"), ("internet", "off")],
            "unknown app": [("persona", "research"), ("apps", "nginx"), ("internet", "off")],
            "app path": [("persona", "research"), ("apps", "../files"), ("internet", "off")],
            "duplicate app": [("persona", "research"), ("apps", "files"), ("apps", "files"), ("internet", "off")],
            "internet maybe": [("persona", "research"), ("apps", "files"), ("internet", "true")],
            "no internet": [("persona", "research"), ("apps", "files")],
            "extra field": [("persona", "research"), ("apps", "files"), ("internet", "off"), ("image", "x")],
        }
        for name, fields in bad.items():
            status, _, body = self.post("/create", fields)
            self.assertEqual(status, 400, name)
            self.assertIn('class="banner" role="alert"', body, name)
            self.assertNotIn("PERSONA_APPS=x", body, name)
        for path, fields in (("/apps", [("persona", "assistant")]),
                             ("/apps", [("persona", "assistant"), ("apps", "files"), ("internet", "on")]),
                             ("/internet", [("persona", "assistant"), ("internet", "1")]),
                             ("/internet", [("persona", "-x"), ("internet", "on")])):
            self.assertEqual(self.post(path, fields)[0], 400, (path, fields))
        # Malformed bodies are refused before parsing reaches validation.
        base = {"Origin": ORIGIN, "Cookie": f"__Host-haven_admin_csrf={TOKEN}"}
        form = "application/x-www-form-urlencoded"
        for headers, body, code in (
                (dict(base, **{"Content-Type": "application/json"}), '{"persona":"x"}', 415),
                (dict(base, **{"Content-Type": form}), "a" * 5000, 413),
                (dict(base, **{"Content-Type": form}), f"csrf={TOKEN}&persona=%ff", 400),
                (dict(base, **{"Content-Type": form}), "&".join(["apps=files"] * 40), 400)):
            self.assertEqual(self.get("/create", "POST", headers, body)[0], code)
        self.assertEqual(self.writes(), [])

    def test_valid_forms_send_typed_values(self):
        self.personas(persona("assistant"))
        for op in ("create_persona", "set_apps", "set_internet"):
            self.agent.replies[op] = {"ok": True, "result": {"job": JOB}}
        for path, fields in (
                ("/create", [("persona", "research"), ("apps", "hermes"), ("apps", "files"), ("internet", "off")]),
                ("/apps", [("persona", "assistant"), ("apps", "files")]),
                ("/internet", [("persona", "assistant"), ("internet", "on")])):
            status, headers, _ = self.post(path, fields)
            self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"), path)
        self.assertEqual(self.writes(), [
            {"op": "create_persona", "persona": "research", "apps": ["hermes", "files"], "internet": False,
             "client": "192.0.2.7"},
            {"op": "set_apps", "persona": "assistant", "apps": ["files"], "client": "192.0.2.7"},
            {"op": "set_internet", "persona": "assistant", "internet": True, "client": "192.0.2.7"},
        ])
        # #567: the network settings.
        # #567: Internet, LAN only, Tailscale only and Off; nothing else is sent to the agent.
        self.personas(persona("assistant"), persona("lanbox", network="lan"), persona("tsbox", network="tailscale"),
                      persona("netbox", internet=True))
        _, _, table = self.get("/personas")
        for label in ("LAN only", "Tailscale only", "Internet", "Off"):
            self.assertIn(f'<span class="badge', table)
            self.assertIn(f">{label}</span>", table)
        _, _, page = self.get("/persona?name=lanbox")
        self.assertIn('name="internet" value="lan" checked', page)
        self.assertNotIn('name="internet" value="off" checked', page)
        for op in ("create_persona", "set_internet"):
            self.agent.replies[op] = {"ok": True, "result": {"job": JOB}}
        for word in ("lan", "tailscale"):
            self.assertEqual(self.post("/internet", [("persona", "assistant"), ("internet", word)])[0], 303)
            self.assertEqual(self.post("/create", [("persona", "x"), ("apps", "files"), ("internet", word)])[0], 303)
        self.assertEqual([w["internet"] for w in self.writes()[3:]], ["lan", "lan", "tailscale", "tailscale"])
        before = len(self.writes())
        for bad in ("true", "both", "LAN", "lan,tailscale", "", "1"):
            self.assertEqual(self.post("/internet", [("persona", "assistant"), ("internet", bad)])[0], 400, bad)
        self.assertEqual(len(self.writes()), before)

    def test_agent_refusal_and_bad_reply_are_shown(self):
        self.personas(persona("assistant"))
        self.agent.replies["create_persona"] = {"ok": False, "error": "busy", "message": HOSTILE}
        status, _, body = self.post("/create", [("persona", "research"), ("apps", "files"), ("internet", "on")])
        self.assertEqual(status, 409)
        self.assertIn('role="alert">&lt;script&gt;', body)
        self.assertNotIn("<script>alert", body)
        self.agent.replies["set_internet"] = {"ok": True, "result": {"job": "../../x"}}
        status, headers, body = self.post("/internet", [("persona", "assistant"), ("internet", "on")])
        self.assertEqual(status, 502)
        self.assertNotIn("Location", headers)
        self.assertIn("invalid response", body)

    # lifecycle (#350) -----------------------------------------------------

    def lifecycle_agent(self, apps=("hermes", "files")):
        entry = persona("assistant", apps=apps)
        self.personas(entry)
        self.agent.replies["status"] = {"ok": True, "result": entry}
        for op in ("set_apps", "disable_persona", "enable_persona", "archive_persona"):
            self.agent.replies[op] = {"ok": True, "result": {"job": JOB}}

    def test_lifecycle_controls_render(self):
        self.lifecycle_agent()
        _, _, body = self.get("/persona?name=assistant")
        self.assertIn('href="/disable?persona=assistant"', body)
        self.assertIn('href="/app-disable?persona=assistant&amp;app=files"', body)
        self.assertIn('href="/app-disable?persona=assistant&amp;app=hermes"', body)
        self.assertIn('action="/app-enable"', body)
        self.assertIn('name="app" value="sample-web"', body)
        self.assertIn("Its data is kept.", body)
        # The page links to the disable confirmation; it never posts a disable itself.
        self.assertNotIn('action="/disable"', body)
        self.assertNotIn('action="/app-disable"', body)
        self.assertEqual(self.writes(), [])

    def test_disable_confirmation_says_data_is_kept(self):
        self.lifecycle_agent()
        status, headers, body = self.get("/disable?persona=assistant",
                                         headers={"Cookie": f"__Host-haven_admin_csrf={TOKEN}"})
        self.assertEqual(status, 200)
        self.assertIn("Disable assistant?", body)
        self.assertIn("Nothing is deleted.", body)
        self.assertIn("including the files in <code>projects</code>", body)
        self.assertIn('action="/disable"', body)
        self.assertIn('name="confirm" value="yes"', body)
        self.assertEqual(self.token_from(body), TOKEN)
        status, _, body = self.get("/app-disable?persona=assistant&app=files")
        self.assertEqual(status, 200)
        self.assertIn("Disable files for assistant?", body)
        self.assertIn("Its data directory and the persona's <code>projects</code> files are kept", body)
        self.assertIn('name="app" value="files"', body)
        self.assertIn("Nothing is deleted.", body)
        # Showing a confirmation never changes anything.
        self.assertEqual(self.writes(), [])
        # Bad or stale targets get an error, not a confirmation.
        for path in ("/disable?persona=Bad", "/disable?persona=hermes", "/app-disable?persona=assistant&app=nope",
                     "/app-disable?persona=assistant&app=sample-web", "/app-disable?persona=assistant",
                     "/app-disable?persona=assistant&app=%3Cb%3E"):
            status, _, body = self.get(path)
            self.assertEqual(status, 400, path)
            self.assertNotIn('name="confirm"', body, path)
        self.lifecycle_agent(apps=("files",))
        status, _, body = self.get("/app-disable?persona=assistant&app=files")
        self.assertEqual(status, 400)
        self.assertIn("Disable the persona instead", body)
        self.lifecycle_agent(apps=())
        status, _, body = self.get("/disable?persona=assistant")
        self.assertEqual(status, 400)
        self.assertIn("already disabled", body)
        self.assertEqual(self.writes(), [])

    def test_disable_post_needs_confirmation(self):
        self.lifecycle_agent()
        for path, fields in (
                ("/disable", [("persona", "assistant")]),
                ("/disable", [("persona", "assistant"), ("confirm", "no")]),
                ("/disable", [("persona", "assistant"), ("confirm", "yes"), ("confirm", "yes")]),
                ("/app-disable", [("persona", "assistant"), ("app", "files")]),
                ("/app-disable", [("persona", "assistant"), ("app", "files"), ("confirm", "YES")])):
            status, _, body = self.post(path, fields)
            self.assertEqual(status, 400, (path, fields))
            self.assertIn('role="alert"', body)
        self.assertEqual(self.writes(), [])

    def test_lifecycle_csrf_and_origin_refused_before_the_agent(self):
        self.lifecycle_agent()
        forms = {"/disable": [("persona", "assistant"), ("confirm", "yes")],
                 "/enable": [("persona", "assistant"), ("apps", "files")],
                 "/app-disable": [("persona", "assistant"), ("app", "files"), ("confirm", "yes")],
                 "/app-enable": [("persona", "assistant"), ("app", "sample-web")]}
        for path, fields in forms.items():
            for kwargs in (dict(origin=None), dict(origin="https://assistant-files.example.test"),
                           dict(token="u" * 43), dict(cookie=""), dict(extra={"Sec-Fetch-Site": "cross-site"})):
                self.assertEqual(self.post(path, fields, **kwargs)[0], 403, (path, kwargs))
        # Nothing reached the agent at all, not even a read.
        self.assertEqual(self.agent.requests, [])

    def test_lifecycle_forms_send_validated_requests(self):
        self.lifecycle_agent()
        for path, fields in (
                ("/disable", [("persona", "assistant"), ("confirm", "yes")]),
                ("/app-disable", [("persona", "assistant"), ("app", "files"), ("confirm", "yes")]),
                ("/app-enable", [("persona", "assistant"), ("app", "sample-web")])):
            status, headers, _ = self.post(path, fields)
            self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"), path)
        self.lifecycle_agent(apps=())
        status, headers, _ = self.post("/enable", [("persona", "assistant"), ("apps", "hermes"), ("apps", "files")])
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        client = {"client": "192.0.2.7"}
        self.assertEqual(self.writes(), [
            dict({"op": "disable_persona", "persona": "assistant"}, **client),
            dict({"op": "set_apps", "persona": "assistant", "apps": ["hermes"]}, **client),
            dict({"op": "set_apps", "persona": "assistant", "apps": ["hermes", "files", "sample-web"]}, **client),
            dict({"op": "enable_persona", "persona": "assistant", "apps": ["hermes", "files"]}, **client),
        ])
        # The one-app forms read the persona's current apps from the agent.
        self.assertIn({"op": "status", "persona": "assistant", "client": "192.0.2.7"}, self.agent.requests)

    def test_lifecycle_form_validation(self):
        self.lifecycle_agent()
        bad = {
            "/disable": [[("persona", "Bad"), ("confirm", "yes")],
                         [("persona", "assistant"), ("confirm", "yes"), ("apps", "files")]],
            "/enable": [[("persona", "assistant")], [("persona", "assistant"), ("apps", "nope")],
                        [("persona", "../x"), ("apps", "files")],
                        [("persona", "assistant"), ("apps", "files"), ("internet", "on")]],
            "/app-disable": [[("persona", "assistant"), ("app", "sample-web"), ("confirm", "yes")],
                             [("persona", "assistant"), ("app", "../files"), ("confirm", "yes")],
                             [("persona", "assistant"), ("app", "files"), ("app", "hermes"), ("confirm", "yes")],
                             [("persona", "assistant"), ("apps", "files"), ("confirm", "yes")]],
            "/app-enable": [[("persona", "assistant"), ("app", "files")],
                            [("persona", "assistant"), ("app", "nginx")],
                            [("persona", "assistant"), ("app", "sample-web"), ("image", "x")],
                            [("persona", "hermes"), ("app", "sample-web")]],
        }
        for path, cases in bad.items():
            for fields in cases:
                status, _, body = self.post(path, fields)
                self.assertEqual(status, 400, (path, fields))
                self.assertIn('role="alert"', body)
        # The last app cannot be disabled alone, and a disabled persona gets no app enabled.
        self.lifecycle_agent(apps=("files",))
        status, _, body = self.post("/app-disable", [("persona", "assistant"), ("app", "files"), ("confirm", "yes")])
        self.assertEqual(status, 400)
        self.assertIn("Disable the persona instead", body)
        self.lifecycle_agent(apps=())
        status, _, body = self.post("/app-enable", [("persona", "assistant"), ("app", "files")])
        self.assertEqual(status, 400)
        self.assertIn("Re-enable it first", body)
        self.assertEqual(self.writes(), [])

    def test_app_disable_drops_apps_missing_from_the_catalog(self):
        self.lifecycle_agent(apps=("hermes", "files", "retired"))
        self.post("/app-disable", [("persona", "assistant"), ("app", "files"), ("confirm", "yes")])
        self.assertEqual(self.writes()[-1]["apps"], ["hermes"])

    def test_disable_job_says_data_is_kept(self):
        self.job("succeeded", [("provision", "succeeded", []), ("reconcile", "succeeded", []),
                               ("routes", "succeeded", [])], message="Completed.", op="disable_persona",
                 name="assistant")
        self.agent.replies["status"] = {"ok": True, "result": persona("assistant", apps=(), routes=())}
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn("assistant is disabled. Its data is kept.", body)
        self.assertIn("The declaration is saved only after provision and reconcile succeed", body)

    # archived personas, rehydrate (#445) -----------------------------------------

    RESTORE_NAME = "test-20261219T120000Z"

    def archives_agent(self, *archives, personas=()):
        self.personas(*personas)
        self.agent.replies["list_archives"] = {"ok": True, "result": {"archives": list(archives)}}
        self.agent.replies["restore_persona"] = {"ok": True, "result": {"job": JOB}}

    def listed(self, name=RESTORE_NAME, persona="test", **more):
        entry = {"archive": name, "persona": persona, "archived": "2026-12-19T12:00:00Z", "size": 4096,
                 "encrypted": True}
        entry.update(more)
        return entry

    def test_archives_page_empty_state_and_sidebar(self):
        self.archives_agent()
        status, headers, body = self.get("/archives")
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        self.assertIn("No archived personas.", body)
        self.assertIn('<a class="nav-link" href="/archives" aria-current="page">', body)
        self.assertIn("<h1>Archived personas</h1>", body)
        self.assertEqual(self.writes(), [])
        # The dashboard sidebar offers the page too.
        _, _, home = self.get("/personas")
        self.assertIn('href="/archives"', home)

    def test_archives_page_lists_rows_with_rehydrate_and_a_delete_link(self):
        self.archives_agent(self.listed(), self.listed("work-20261101T010203Z", "work", size=3 * 1024 * 1024,
                                                       encrypted=False, archived="2026-11-01T01:02:03Z"))
        _, _, body = self.get("/archives")
        self.assertIn(f'href="/restore?archive={self.RESTORE_NAME}"', body)
        self.assertIn("2026-12-19 12:00:00 UTC", body)
        self.assertIn("4.0 KiB", body)
        self.assertIn("3.0 MiB", body)
        self.assertIn(">encrypted<", body)
        self.assertIn(">not encrypted<", body)
        self.assertEqual(body.count("Delete permanently"), 3)  # two rows and the bulk button
        self.assertNotIn("Coming with #410", body)
        self.assertIn(f'href="/delete-archive?archive={self.RESTORE_NAME}">Delete permanently</a>', body)
        self.assertIn('href="/delete-archive?archive=work-20261101T010203Z">Delete permanently</a>', body)
        self.assertNotIn('method="post"', body.split("<main", 1)[1])  # links and a GET form, never a POST form
        self.assertEqual(self.writes(), [])

    def test_archives_page_disables_rehydrate_when_the_name_is_in_use(self):
        self.archives_agent(self.listed(), personas=[persona("test", apps=())])
        _, _, body = self.get("/archives")
        self.assertNotIn("/restore?archive=", body)
        self.assertIn("A persona named test already exists.", body)
        self.assertIn('<button type="button" disabled aria-describedby="why-test-20261219T120000Z">Rehydrate', body)

    def test_archives_page_escapes_and_drops_hostile_agent_values(self):
        self.archives_agent(self.listed(HOSTILE, HOSTILE), self.listed("../x-20261219T120000Z", "x"),
                            self.listed(persona="other"), self.listed(archived=HOSTILE), self.listed(size="9"),
                            self.listed("hermes-20261219T120000Z", "hermes"), "junk",
                            self.listed("ok-20261219T120000Z", "ok"))
        _, _, body = self.get("/archives")
        self.assertNotIn(HOSTILE, body)
        self.assertNotIn("<script>alert", body)
        self.assertEqual(body.count("/restore?archive="), 1)
        self.assertIn("/restore?archive=ok-20261219T120000Z", body)

    def test_archives_page_reports_an_agent_failure(self):
        self.agent.replies["list_archives"] = {"ok": False, "error": "failed", "message": "The archive list could not be read."}
        status, _, body = self.get("/archives")
        self.assertEqual(status, 200)
        self.assertIn("The archive list could not be read.", body)
        self.assertIn("No archived personas.", body)

    def test_restore_confirmation_says_disabled_and_posts_nothing(self):
        self.archives_agent(self.listed())
        status, headers, body = self.get(f"/restore?archive={self.RESTORE_NAME}",
                                         headers={"Cookie": f"__Host-haven_admin_csrf={TOKEN}"})
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        self.assertIn("Rehydrate test?", body)
        self.assertIn("<strong>disabled</strong>", body)
        self.assertIn("Nothing is deleted", body)
        self.assertIn('action="/restore"', body)
        self.assertIn(f'name="archive" value="{self.RESTORE_NAME}"', body)
        self.assertIn(f'name="csrf" value="{TOKEN}"', body)
        self.assertIn('name="confirm" value="yes"', body)
        self.assertEqual(self.writes(), [])

    def test_restore_confirmation_refuses_bad_unknown_and_taken_names(self):
        self.archives_agent(self.listed(), personas=[persona("test", apps=())])
        for query in (f"archive={self.RESTORE_NAME}",                                   # name in use
                      "archive=ghost-20261219T120000Z", "archive=../test-20261219T120000Z",
                      "archive=", "", "archive=a&archive=b", "archive=hermes-20261219T120000Z",
                      f"archive={urllib.parse.quote(HOSTILE)}"):
            with self.subTest(query=query):
                status, _, body = self.get(f"/restore?{query}")
                self.assertEqual(status, 400)
                self.assertNotIn('action="/restore"', body)
                self.assertNotIn(HOSTILE, body)
        self.assertEqual(self.writes(), [])

    def test_restore_post_sends_only_the_validated_archive(self):
        self.archives_agent(self.listed())
        status, headers, _ = self.post("/restore", [("archive", self.RESTORE_NAME), ("confirm", "yes")])
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual(self.writes(), [{"op": "restore_persona", "archive": self.RESTORE_NAME,
                                          "client": "192.0.2.7"}])

    def test_restore_post_needs_no_reauth_header(self):
        self.archives_agent(self.listed())
        self.assertEqual(self.post("/restore", [("archive", self.RESTORE_NAME), ("confirm", "yes")])[0], 303)
        self.assertNotIn("reauth_until", self.writes()[0])

    def test_restore_post_refusals_reach_no_agent_write(self):
        self.archives_agent(self.listed())
        good = [("archive", self.RESTORE_NAME), ("confirm", "yes")]
        cases = [
            ("no confirm", [("archive", self.RESTORE_NAME)], {}, 400),
            ("confirm no", [("archive", self.RESTORE_NAME), ("confirm", "no")], {}, 400),
            ("path chars", [("archive", "../test-20261219T120000Z"), ("confirm", "yes")], {}, 400),
            ("slash", [("archive", "a/test-20261219T120000Z"), ("confirm", "yes")], {}, 400),
            ("reserved", [("archive", "hermes-20261219T120000Z"), ("confirm", "yes")], {}, 400),
            ("empty", [("archive", ""), ("confirm", "yes")], {}, 400),
            ("repeated", good + [("archive", self.RESTORE_NAME)], {}, 400),
            ("extra field", good + [("persona", "test")], {}, 400),
            ("no archive", [("confirm", "yes")], {}, 400),
            ("no csrf", good, {"token": None}, 403),
            ("wrong csrf", good, {"token": "u" * 43}, 403),
            ("no origin", good, {"origin": None}, 403),
            ("other origin", good, {"origin": "https://evil.example"}, 403),
            ("cross-site", good, {"extra": {"Sec-Fetch-Site": "cross-site"}}, 403),
        ]
        for label, fields, options, expected in cases:
            with self.subTest(label):
                self.assertEqual(self.post("/restore", fields, **options)[0], expected)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.get("/restore", "PUT")[0], 405)

    def test_restore_post_shows_an_agent_refusal_on_the_archives_page(self):
        self.archives_agent(self.listed())
        self.agent.replies["restore_persona"] = {"ok": False, "error": "conflict", "message": "A persona with that name already exists."}
        status, _, body = self.post("/restore", [("archive", self.RESTORE_NAME), ("confirm", "yes")])
        self.assertGreaterEqual(status, 400)
        self.assertIn("A persona with that name already exists.", body)
        self.assertIn("<h1>Archived personas</h1>", body)

    def test_restore_job_page_links_to_the_persona_and_says_it_is_disabled(self):
        job = {"id": JOB, "op": "restore_persona", "persona": "test", "state": "succeeded", "message": "Completed.",
               "steps": [{"name": "restore", "state": "succeeded", "output": ["persona test: restored"]}]}
        self.agent.replies["job"] = {"ok": True, "result": job}
        self.personas(persona("test", apps=()))
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn("test is back and <strong>disabled</strong>", body)
        self.assertIn('href="/persona?name=test"', body)
        self.assertIn("Re-enable", body)
        self.assertIn("Move the archive&#x27;s data and declaration back", body)
        self.assertNotIn("status", [r["op"] for r in self.agent.requests])
        job.update(state="failed", message="A step failed.")
        job["steps"][0]["state"] = "failed"
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn("The archive was left in place.", body)
        self.assertNotIn("is back", body)

    # archive (#388) ---------------------------------------------------------

    ARCHIVE = [("persona", "assistant"), ("confirm", "yes"), ("typed", "assistant")]

    def test_archive_offered_for_an_enabled_persona_and_says_it_stops_first(self):
        self.lifecycle_agent()
        _, _, body = self.get("/persona?name=assistant")
        self.assertIn('href="/archive?persona=assistant"', body)
        self.assertIn("Its apps are stopped first, in the same job.", body)
        self.assertNotIn('action="/archive"', body)
        status, _, body = self.get("/archive?persona=assistant", headers={"Cookie": f"__Host-haven_admin_csrf={TOKEN}"})
        self.assertEqual(status, 200)
        self.assertIn("This persona is running.", body)
        self.assertIn("nothing is deleted", body)
        self.assertIn('name="typed" required', body)
        self.assertEqual(self.writes(), [])
        self.lifecycle_agent(apps=())
        _, _, body = self.get("/persona?name=assistant")
        self.assertIn('href="/archive?persona=assistant"', body)
        # The page links to the confirmation; it never posts an archive itself.
        self.assertNotIn('action="/archive"', body)
        self.assertEqual(self.writes(), [])

    def test_archive_confirmation_asks_for_the_name_and_warns_about_backups(self):
        self.lifecycle_agent(apps=())
        status, _, body = self.get("/archive?persona=assistant", headers={"Cookie": f"__Host-haven_admin_csrf={TOKEN}"})
        self.assertEqual(status, 200)
        self.assertIn("Archive assistant?", body)
        self.assertIn('action="/archive"', body)
        self.assertIn('name="confirm" value="yes"', body)
        self.assertIn('name="typed" required', body)
        self.assertIn('pattern="assistant"', body)
        self.assertNotIn('name="typed" value', body)
        self.assertIn("No persona data is deleted.", body)
        self.assertIn("Backups still hold this persona's data</strong> until their retention expires, about six "
                      "months", body)
        self.assertIn(f'href="{web.ARCHIVE_GUIDE}"', body)
        self.assertIn("persona-apps/GUIDE.md#8-archive-or-restore-a-persona", web.ARCHIVE_GUIDE)
        # No backup-removal option.
        self.assertNotIn("checkbox", body)
        self.assertEqual(self.token_from(body), TOKEN)
        # An enabled persona or a bad name gets an error, not a confirmation.
        for path in ("/archive?persona=Bad", "/archive?persona=hermes", "/archive?persona=..%2Fx", "/archive"):
            status, _, body = self.get(path)
            self.assertEqual(status, 400, path)
            self.assertNotIn('name="typed"', body, path)
        self.assertEqual(self.writes(), [])

    def test_archive_csrf_and_origin_refused_before_the_agent(self):
        self.lifecycle_agent(apps=())
        for kwargs in (dict(origin=None), dict(origin="https://assistant-files.example.test"), dict(origin="null"),
                       dict(token="u" * 43), dict(token=None), dict(cookie=""),
                       dict(extra={"Sec-Fetch-Site": "same-site"})):
            self.assertEqual(self.post("/archive", self.ARCHIVE, **kwargs)[0], 403, kwargs)
        self.assertEqual(self.agent.requests, [])

    FORGED = ("", "0", "1", "abc", "9" * 11, str(int(time.time()) + 600))

    def test_archive_ignores_any_reauth_header_and_needs_no_window(self):
        """#492: no re-entry window. The console neither requires nor reads X-Haven-Reauth-Until."""
        self.lifecycle_agent(apps=())
        for value in (None,) + self.FORGED:
            status, _, _ = self.post("/archive", self.ARCHIVE, extra={"X-Haven-Reauth-Until": value})
            self.assertEqual(status, 303, value)
            self.assertNotIn("reauth_until", self.writes()[-1])
        # Origin, CSRF and the typed name still decide.
        before = len(self.writes())
        self.assertEqual(self.post("/archive", self.ARCHIVE, origin=None)[0], 403)
        self.assertEqual(self.post("/archive", self.ARCHIVE, token="u" * 43)[0], 403)
        self.assertEqual(self.post("/archive", self.ARCHIVE, token=None)[0], 403)
        self.assertEqual(self.post("/archive", [("persona", "assistant"), ("confirm", "yes"), ("typed", "wrong")])[0], 400)
        self.assertEqual(self.post("/archive", [("persona", "assistant"), ("confirm", "yes")])[0], 400)
        self.assertEqual(len(self.writes()), before)

    # No password prompt in the console (#492; was #472) ---------------------
    PROMPT_PW = "Synthetic-haven-login-password-9876"

    def assert_page_safe(self, headers, body):
        """No inline script or style, the same CSP and no-store, and no password in the page."""
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertIn("script-src 'self'; style-src 'self'", headers["Content-Security-Policy"])
        self.assertIn("form-action 'self'", headers["Content-Security-Policy"])
        self.assertNotRegex(body, r"(?is)<script(?![^>]*\bsrc=)")
        self.assertNotRegex(body, r"(?is)<style")
        self.assertNotRegex(body, r"(?i)\sstyle=")
        self.assertNotRegex(body, r"(?i)\son[a-z]+=")
        self.assertNotIn(self.PROMPT_PW, body)
        self.assertNotIn(self.TYPED, body)

    def test_no_page_or_refusal_carries_a_password_prompt(self):
        self.credential_agent()
        self.lifecycle_agent(apps=())
        pages = ("/archive?persona=assistant", "/credential-set?persona=assistant", "/persona?name=assistant",
                 "/personas", "/disable?persona=assistant")
        for path in pages:
            status, headers, body = self.get(path)
            self.assertIn(status, (200, 400), path)
            self.assertNotIn("/auth/reauth", body, path)
            self.assertNotIn("data-reauth", body, path)
            self.assertNotIn("Confirm your password", body, path)
            self.assertIn("script-src 'self'; style-src 'self'", headers["Content-Security-Policy"])
        script = (HERE / "static" / "console.js").read_text()
        self.assertNotIn("reauth", script)
        self.assertNotIn("type=password", script)

    def test_forged_reauth_header_changes_nothing_and_is_not_forwarded(self):
        """A client-set X-Haven-Reauth-Until (Caddy also strips it) neither gates nor reaches the agent."""
        self.credential_agent()
        for value in (None,) + self.FORGED:
            status, _, body = self.post("/credential-reveal", self.REVEAL, extra={"X-Haven-Reauth-Until": value})
            self.assertEqual(status, 200, value)
            self.assertNotIn("reauth_until", self.writes()[-1])
            self.assertNotIn("/auth/reauth", body)

    def test_console_never_handles_the_password(self):
        """/auth/reauth is not a console path: Caddy sends it to the auth service (apex only now).
        If a body with a password ever reached the console it is refused unread, not logged, not echoed."""
        import contextlib
        import io
        self.credential_agent()
        log = io.StringIO()
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Origin": ORIGIN,
                   "Cookie": f"__Host-haven_admin_csrf={TOKEN}"}
        body = urllib.parse.urlencode({"password": self.PROMPT_PW, "next": ORIGIN + "/", "csrf": TOKEN})
        with contextlib.redirect_stderr(log):
            for method in ("POST", "GET"):
                path = "/auth/reauth" + ("?password=" + self.PROMPT_PW if method == "GET" else "")
                status, _, text = self.get(path, method, headers, body if method == "POST" else None)
                self.assertEqual(status, 404, method)
                self.assertNotIn(self.PROMPT_PW, text)
        self.assertNotIn(self.PROMPT_PW, log.getvalue())
        self.assertIn("POST /auth/reauth 404", log.getvalue())
        self.assertEqual(self.writes(), [])
        self.assertNotIn(self.PROMPT_PW, json.dumps(self.agent.requests))

    # FileBrowser password reveal and reset (#352) ------------------------------
    PW = "Synthetic_password_0123456789abcdef"
    REVEAL = [("persona", "assistant")]
    RESET = [("persona", "assistant")]

    def credential_agent(self, apps=("hermes", "files")):
        entry = persona("assistant", apps=apps)
        self.personas(entry)
        self.agent.replies["status"] = {"ok": True, "result": entry}
        for op in ("app_credential_reveal", "app_credential_reset"):
            self.agent.replies[op] = {"ok": True, "result": {"password": self.PW, "config": True}}

    def test_credential_buttons_only_for_a_persona_with_files(self):
        self.credential_agent()
        _, _, body = self.get("/persona?name=assistant")
        self.assertIn('action="/credential-reveal"', body)
        self.assertIn('action="/credential-reset"', body)
        self.assertIn("Reveal password", body)
        self.assertIn("Reset password", body)
        self.assertNotIn(self.PW, body)
        self.credential_agent(apps=("hermes",))
        _, _, body = self.get("/persona?name=assistant")
        self.assertNotIn("/credential-", body)
        self.credential_agent(apps=())
        _, _, body = self.get("/persona?name=assistant")
        self.assertNotIn("/credential-", body)

    def test_credential_csrf_and_origin_refused_before_the_agent(self):
        self.credential_agent()
        for path, fields in (("/credential-reveal", self.REVEAL), ("/credential-reset", self.RESET)):
            for kwargs in (dict(origin=None), dict(origin="https://assistant-files.example.test"), dict(origin="null"),
                           dict(token="u" * 43), dict(token=None), dict(cookie=""),
                           dict(extra={"Sec-Fetch-Site": "same-site"})):
                status, _, body = self.post(path, fields, **kwargs)
                self.assertEqual(status, 403, (path, kwargs))
                self.assertNotIn(self.PW, body)
        self.assertEqual(self.agent.requests, [])

    def test_credential_actions_need_no_window_but_keep_origin_and_csrf(self):
        self.credential_agent()
        for path, fields in (("/credential-reveal", self.REVEAL), ("/credential-reset", self.RESET)):
            self.assertEqual(self.post(path, fields)[0], 200, path)
            self.assertNotIn("reauth_until", self.writes()[-1])
        n = len(self.agent.requests)
        for kwargs in (dict(origin=None), dict(token="u" * 43)):
            self.assertEqual(self.post("/credential-reveal", self.REVEAL, **kwargs)[0], 403)
        self.assertEqual(len(self.agent.requests), n)

    def test_credential_form_validation(self):
        self.credential_agent()
        for path, fields in (
                ("/credential-reveal", []), ("/credential-reveal", [("persona", "../x")]),
                ("/credential-reveal", [("persona", "hermes")]), ("/credential-reveal", self.REVEAL + [("app", "hermes")]),
                ("/credential-reveal", self.REVEAL + [("password", "x")]),
                ("/credential-reset", self.RESET + [("confirm", "yes")]),
                ("/credential-reset", self.RESET + [("app", "files")])):
            status, _, body = self.post(path, fields)
            self.assertEqual(status, 400, (path, fields))
            self.assertNotIn(self.PW, body)
        self.assertEqual(self.writes(), [])

    def test_reveal_and_reset_send_only_the_validated_request_and_show_the_value_once(self):
        self.credential_agent()
        for path, fields, op, reset in (("/credential-reveal", self.REVEAL, "app_credential_reveal", False),
                                        ("/credential-reset", self.RESET, "app_credential_reset", True)):
            self.agent.requests.clear()
            status, headers, body = self.post(path, fields)
            self.assertEqual(status, 200)
            self.assertNotIn("Location", headers)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertIn(f"<code class=\"secret\" data-secret>{self.PW}</code>", body)
            self.assertIn("New password" if reset else "Current password", body)
            self.assertEqual(body.count(self.PW), 1)
            request = self.writes()[0]
            self.assertNotIn("reauth_until", request)
            self.assertEqual(request, {"op": op, "persona": "assistant", "app": "files", "client": "192.0.2.7"})
            # No script, link or form on the page can carry the value elsewhere.
            self.assertNotIn("<script", body.split("</head>")[1])
            self.assertNotIn(self.PW, "".join(headers.get("cookies", [])) + str(headers))
        # The password is in the response to the POST only: not in a later page or in the job view.
        for later in ("/", "/persona?name=assistant", "/system", f"/job?id={JOB}"):
            self.assertNotIn(self.PW, self.get(later)[2])

    def test_credential_value_is_escaped_and_checked(self):
        self.credential_agent()
        for bad in (HOSTILE, "short", "a" * 65, "has space " * 4, "x" * 30 + "\n", None, 7):
            self.agent.replies["app_credential_reveal"] = {"ok": True, "result": {"password": bad}}
            status, _, body = self.post("/credential-reveal", self.REVEAL)
            self.assertEqual(status, 502, bad)
            self.assertNotIn("<script>alert", body)
            self.assertIn("invalid response", body)

    def test_credential_refusals_from_the_agent_are_shown_without_a_value(self):
        self.credential_agent()
        for error, message in (("reauth_required", "Confirm your password again, then retry."),
                               ("not_found", "No FileBrowser password is recorded for this persona. Reset it to create one."),
                               ("conflict", "FileBrowser is not running for this persona. Start it, then retry."),
                               ("busy", "Another persona change is running. Try again later.")):
            self.agent.replies["app_credential_reset"] = {"ok": False, "error": error, "message": message}
            status, _, body = self.post("/credential-reset", self.RESET)
            self.assertEqual(status, 409)
            self.assertIn(message, body)
            self.assertNotIn(self.PW, body)

    def test_credential_value_never_reaches_the_console_log(self):
        import contextlib
        import io
        self.credential_agent()
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            self.assertEqual(self.post("/credential-reveal", self.REVEAL)[0], 200)
            self.assertEqual(self.post("/credential-reset", self.RESET)[0], 200)
            self.assertEqual(self.get("/job?id=" + JOB)[0], 200)
        self.assertIn("POST /credential-reveal 200", log.getvalue())
        self.assertNotIn(self.PW, log.getvalue())

    TYPED = "Synthetic-typed-passphrase-0123456789"
    SET = [("persona", "assistant"), ("password", TYPED), ("again", TYPED)]

    def test_set_form_and_links(self):
        self.credential_agent()
        status, _, body = self.get("/credential-set?persona=assistant")
        self.assertEqual(status, 200)
        self.assertIn('action="/credential-set"', body)
        self.assertEqual(body.count('type="password"'), 2)
        self.assertIn('minlength="24"', body)
        self.assertIn("24 to 64 letters, digits, hyphens or underscores", body)
        self.assertNotIn("/auth/reauth", body)  # no password prompt (#492)
        # Refused for a persona without files, a bad name or none.
        self.credential_agent(apps=("hermes",))
        for query in ("persona=assistant", "persona=../x", ""):
            self.assertEqual(self.get("/credential-set?" + query)[0], 400, query)
        # Offered on the persona page and after an apply that left files enabled.
        self.credential_agent()
        self.assertIn("/credential-set?persona=assistant", self.get("/persona?name=assistant")[2])
        self.agent.replies["job"] = {"ok": True, "result": {"id": JOB, "op": "set_apps", "persona": "assistant",
                                     "state": "succeeded", "steps": [], "message": "Completed."}}
        self.assertIn("Set FileBrowser password", self.get(f"/job?id={JOB}")[2])

    def test_set_refusals_before_the_agent(self):
        self.credential_agent()
        for kwargs in (dict(origin=None), dict(origin="null"), dict(token="u" * 43), dict(token=None),
                       dict(extra={"Sec-Fetch-Site": "same-site"})):
            self.assertEqual(self.post("/credential-set", self.SET, **kwargs)[0], 403, kwargs)
        self.assertEqual(self.agent.requests, [])

    def test_set_validation_never_echoes_the_value(self):
        self.credential_agent()
        bad = ("a" * 23, "a" * 65, "has space " * 4, HOSTILE * 3, "a" * 23 + "!", "")
        for value in bad:
            status, _, body = self.post("/credential-set", [("persona", "assistant"), ("password", value),
                                                            ("again", value)])
            self.assertEqual(status, 400, value)
            self.assertIn("24 to 64", body)
            self.assertNotIn("aaaaaaaaaaaa", body)
            self.assertNotIn("<script>alert", body)
        status, _, body = self.post("/credential-set", [("persona", "assistant"), ("password", self.TYPED),
                                                        ("again", self.TYPED + "x")])
        self.assertEqual(status, 400)
        self.assertIn("do not match", body)
        self.assertNotIn(self.TYPED, body)
        for fields in (self.SET[:2], self.SET + [("app", "files")], [("persona", "assistant"), ("again", self.TYPED)]):
            self.assertEqual(self.post("/credential-set", fields)[0], 400)
        self.assertEqual(self.writes(), [])

    def test_set_sends_the_value_to_the_agent_only_and_shows_none(self):
        import contextlib
        import io
        self.credential_agent()
        self.agent.replies["app_credential_set"] = {"ok": True, "result": {"config": True}}
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            status, headers, body = self.post("/credential-set", self.SET)
        self.assertEqual(status, 200)
        self.assertIn("password set", body)
        self.assertNotIn(self.TYPED, body + str(headers) + log.getvalue())
        request = self.writes()[0]
        self.assertNotIn("reauth_until", request)
        self.assertEqual(request, {"op": "app_credential_set", "persona": "assistant", "app": "files",
                                   "password": self.TYPED, "client": "192.0.2.7"})
        # An agent refusal shows its fixed message, never the value.
        self.agent.replies["app_credential_set"] = {"ok": False, "error": "failed",
                                                    "message": "FileBrowser did not accept the new password. Nothing was changed."}
        status, _, body = self.post("/credential-set", self.SET)
        self.assertEqual(status, 409)
        self.assertNotIn(self.TYPED, body)

    def test_failed_config_refresh_is_reported(self):
        self.credential_agent()
        self.agent.replies["app_credential_reset"] = {"ok": True, "result": {"password": self.PW, "config": False}}
        _, _, body = self.post("/credential-reset", self.RESET)
        self.assertIn("was not refreshed", body)
        self.assertEqual(body.count(self.PW), 1)

    def test_archive_needs_confirm_and_the_typed_name(self):
        self.lifecycle_agent(apps=())
        for fields in (
                [("persona", "assistant"), ("typed", "assistant")],
                [("persona", "assistant"), ("confirm", "no"), ("typed", "assistant")],
                [("persona", "assistant"), ("confirm", "yes")],
                [("persona", "assistant"), ("confirm", "yes"), ("typed", "")],
                [("persona", "assistant"), ("confirm", "yes"), ("typed", "Assistant")],
                [("persona", "assistant"), ("confirm", "yes"), ("typed", "assistant ")],
                [("persona", "assistant"), ("confirm", "yes"), ("typed", "assistan")],
                [("persona", "assistant"), ("confirm", "yes"), ("typed", "assistant"), ("typed", "assistant")],
                [("persona", "assistant"), ("confirm", "yes"), ("typed", HOSTILE)],
                [("persona", "../x"), ("confirm", "yes"), ("typed", "../x")],
                [("persona", "hermes"), ("confirm", "yes"), ("typed", "hermes")],
                self.ARCHIVE + [("apps", "files")],
                self.ARCHIVE + [("secure", "yes")]):
            status, _, body = self.post("/archive", fields)
            self.assertEqual(status, 400, fields)
            self.assertIn('role="alert"', body)
            self.assertNotIn("<script>alert", body)
        self.assertEqual(self.writes(), [])

    def test_archive_sends_the_validated_request(self):
        self.lifecycle_agent(apps=())
        status, headers, _ = self.post("/archive", self.ARCHIVE)
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        request = self.writes()[0]
        self.assertNotIn("reauth_until", request)
        self.assertEqual(request, {"op": "archive_persona", "persona": "assistant", "confirm": "assistant",
                                   "client": "192.0.2.7"})
        # An agent refusal (enabled meanwhile) is shown, not followed.
        self.agent.replies["archive_persona"] = {"ok": False, "error": "conflict",
                                                 "message": "That persona is enabled. Disable it before archiving it."}
        status, headers, body = self.post("/archive", self.ARCHIVE)
        self.assertEqual(status, 409)
        self.assertNotIn("Location", headers)
        self.assertIn("Disable it before archiving it.", body)

    def test_archive_job_view(self):
        self.job("running", [("archive", "running", [])], op="archive_persona", name="assistant")
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn("Remove containers, route and network, then move the data into the archive", body)
        self.assertIn('http-equiv="refresh"', body)
        self.job("succeeded", [("archive", "succeeded", ["persona assistant: archived"])], message="Completed.",
                 op="archive_persona", name="assistant")
        status, _, body = self.get(f"/job?id={JOB}")
        self.assertEqual(status, 200)
        self.assertIn("assistant is archived.", body)
        self.assertIn("about six months", body)
        self.assertIn(f'href="{web.ARCHIVE_GUIDE}"', body)
        self.assertNotIn("The declaration is saved only after", body)
        self.assertIn('<a href="/personas">Back to the console</a>', body)
        # The archived persona has no status to fetch.
        self.assertNotIn("status", [r.get("op") for r in self.agent.requests])
        self.job("failed", [("archive", "failed", ["could not"])], message="A step failed.",
                 op="archive_persona", name="assistant")
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn("Failed at step: Remove containers", body)
        self.assertIn("the archive resumes where it stopped", body)

    def test_archived_persona_leaves_the_dashboard(self):
        # After the job the agent no longer lists it; the old link falls back.
        self.personas(persona("other"))
        _, _, body = self.get("/persona?name=assistant")
        self.assertNotIn(">assistant<", body)

    # Hermes and internet (#386) -----------------------------------------------

    WARNING = ("Hermes needs a model provider it can reach. "
               "Internet reaches cloud models. LAN only and Tailscale only work with a model server on that network. Off reaches no model provider.")

    def create_section(self, body):
        return body.split('action="/create"')[1].split("</form>")[0]

    def test_hermes_preselected_defaults_internet_on_with_warning(self):
        self.personas(persona("assistant"))
        _, _, body = self.get("/create?with=hermes")
        form = self.create_section(body)
        self.assertIn('name="apps" value="hermes" checked', form)
        self.assertIn('name="internet" value="on" checked', form)
        self.assertNotIn('name="internet" value="off" checked', form)
        self.assertIn(f'data-model-warning>{self.WARNING}</p>', form)
        self.assertNotIn(" hidden data-model-warning", form)
        self.assertEqual(self.writes(), [])

    def test_other_creates_keep_internet_off(self):
        self.personas(persona("assistant"))
        for path in ("/create", "/create?with=files", "/create?with=nope", f"/create?with={urllib.parse.quote(HOSTILE)}"):
            _, _, body = self.get(path)
            form = self.create_section(body)
            self.assertIn('name="internet" value="off" checked', form, path)
            self.assertNotIn('name="internet" value="on" checked', form, path)
            self.assertNotIn('value="hermes" checked', form, path)
            self.assertIn(" hidden data-model-warning", form, path)  # warning present for JavaScript, but hidden
            self.assertNotIn("<script>alert", body)
        _, _, body = self.get("/create?with=files")
        self.assertIn('name="apps" value="files" checked', self.create_section(body))
        # The no-JavaScript fallback names the warning for a ticked Hermes.
        self.assertIn(f"<noscript><p class=\"hint warn\">If you pick Hermes: {self.WARNING}", self.create_section(body))
        self.assertIn('href="/create?with=hermes"', body)

    def test_hermes_with_internet_off_is_accepted_and_warned_on_result(self):
        self.personas(persona("assistant"))
        self.agent.replies["create_persona"] = {"ok": True, "result": {"job": JOB}}
        status, headers, _ = self.post("/create", [("persona", "research"), ("apps", "hermes"),
                                                   ("internet", "off")])
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        # The request to the agent is the unchanged schema.
        self.assertEqual(self.writes(), [{"op": "create_persona", "persona": "research", "apps": ["hermes"],
                                          "internet": False, "client": "192.0.2.7"}])
        self.job("succeeded", [("provision", "succeeded", []), ("reconcile", "succeeded", []),
                               ("routes", "succeeded", [])], message="Completed.")
        self.agent.replies["status"] = {"ok": True, "result": persona("research", apps=("hermes",))}
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn(self.WARNING, body)
        # Internet on, or no Hermes: no warning on the result page.
        self.agent.replies["status"] = {"ok": True, "result": persona("research", apps=("hermes",), internet=True)}
        self.assertNotIn(self.WARNING, self.get(f"/job?id={JOB}")[2])
        self.agent.replies["status"] = {"ok": True, "result": persona("research", apps=("files",))}
        self.assertNotIn(self.WARNING, self.get(f"/job?id={JOB}")[2])

    def test_canvas_is_a_normal_app_in_the_console(self):
        """#564: Canvas is one more catalog entry, covered by the same internet warning, with a
        developer starter; the app name does not collide with the reserved persona name."""
        canvas = ("Canvas needs a model provider it can reach. "
                  "Internet reaches cloud models. LAN only and Tailscale only work with a model server on that network. Off reaches no model provider.")
        both = ("Hermes and Canvas need a model provider they can reach. "
                "Internet reaches cloud models. LAN only and Tailscale only work with a model server on that network. Off reaches no model provider.")
        self.agent.replies["catalog"] = {"ok": True, "result": {"apps": CATALOG["apps"] + [
            {"app": "canvas", "browser_route": True}]}}
        self.personas(persona("assistant"))
        form = self.create_section(self.get("/create")[2])
        self.assertIn('name="apps" value="canvas" data-model-app>', form)
        self.assertIn('name="apps" value="hermes" data-model-app>', form)
        self.assertIn('name="apps" value="files">', form)  # not a model app
        self.assertIn('href="/create?with=developer"', form)
        self.assertIn(f'role="note" hidden data-model-warning>{both}</p>', form)
        self.assertIn(f"If you pick Hermes or Canvas: {both}", form)
        # The developer starter picks Canvas and files, internet on, with Canvas's warning.
        form = self.create_section(self.get("/create?with=developer")[2])
        self.assertIn('name="apps" value="canvas" checked', form)
        self.assertIn('name="apps" value="files" checked', form)
        self.assertNotIn('name="apps" value="hermes" checked', form)
        self.assertIn('name="internet" value="on" checked', form)
        self.assertIn(f'role="note" data-model-warning>{canvas}</p>', form)
        self.assertNotIn(" hidden data-model-warning", form)
        # Canvas alone also turns internet on from its own link.
        self.assertIn('name="internet" value="on" checked', self.create_section(self.get("/create?with=canvas")[2]))
        # Without Canvas in the catalog the starter does not exist.
        self.agent.replies["catalog"] = {"ok": True, "result": CATALOG}
        _, _, body = self.get("/create?with=developer")
        self.assertNotIn("with=developer", body)
        self.assertNotIn('value="canvas"', body)
        self.agent.replies["catalog"] = {"ok": True, "result": {"apps": CATALOG["apps"] + [
            {"app": "canvas", "browser_route": True}]}}
        # A persona with Canvas and internet off is warned beside the internet button, and on the result page.
        self.personas(persona("developer", apps=("canvas", "files"), routes=("canvas", "files")))
        _, _, body = self.get("/persona?name=developer")
        self.assertIn(canvas, body.split('action="/internet"')[1].split("</form>")[0])
        self.assertIn('href="https://developer-canvas.', body)
        self.agent.replies["create_persona"] = {"ok": True, "result": {"job": JOB}}
        self.job("succeeded", [("provision", "succeeded", []), ("reconcile", "succeeded", []),
                               ("routes", "succeeded", [])], message="Completed.")
        self.agent.replies["status"] = {"ok": True, "result": persona("developer", apps=("canvas", "files"),
                                                                       routes=("canvas", "files"))}
        self.assertIn(canvas, self.get(f"/job?id={JOB}")[2])
        # Create `developer` with Canvas and files; the reserved persona name canvas stays refused.
        status, _, _ = self.post("/create", [("persona", "developer"), ("apps", "canvas"), ("apps", "files"),
                                             ("internet", "on")])
        self.assertEqual(status, 303)
        self.assertEqual(self.writes()[-1]["apps"], ["canvas", "files"])
        before = len(self.writes())
        status, _, _ = self.post("/create", [("persona", "canvas"), ("apps", "canvas"), ("internet", "off")])
        self.assertEqual((status, len(self.writes())), (400, before))

    def test_persona_page_warns_beside_internet_button_only_with_hermes(self):
        self.personas(persona("assistant", internet=True))
        _, _, body = self.get("/persona?name=assistant")
        form = body.split('action="/internet"')[1].split("</form>")[0]
        self.assertIn(self.WARNING, form)
        self.assertIn("Change network", form)
        self.assertIn('name="internet" value="on" checked', form)
        self.personas(persona("assistant", apps=("files",), internet=True))
        _, _, body = self.get("/persona?name=assistant")
        self.assertNotIn(self.WARNING, body.split('action="/internet"')[1].split("</form>")[0])
        # Turning internet off for Hermes is still allowed: the agent gets the unchanged request.
        self.agent.replies["set_internet"] = {"ok": True, "result": {"job": JOB}}
        status, _, _ = self.post("/internet", [("persona", "assistant"), ("internet", "off")])
        self.assertEqual(status, 303)
        self.assertEqual(self.writes(), [{"op": "set_internet", "persona": "assistant", "internet": False,
                                          "client": "192.0.2.7"}])

    # job view -------------------------------------------------------------

    def job(self, state, steps, message=None, op="create_persona", name="research"):
        self.agent.replies["job"] = {"ok": True, "result": {
            "id": JOB, "op": op, "persona": name, "state": state, "created": "2026-12-18T10:00:00Z",
            "finished": None if state == "running" else "2026-12-18T10:01:00Z", "message": message,
            "steps": [{"name": n, "state": s, "output": o} for n, s, o in steps]}}

    def test_job_running_refreshes(self):
        self.job("running", [("provision", "succeeded", ["ok"]), ("reconcile", "running", []),
                             ("routes", "pending", [])])
        status, _, body = self.get(f"/job?id={JOB}")
        self.assertEqual(status, 200)
        self.assertIn('<meta http-equiv="refresh" content="2">', body)
        self.assertIn("Provision identity and storage", body)
        self.assertIn("Write routes and reload Caddy", body)
        self.assertIn('badge muted">pending', body)
        self.assertEqual(self.agent.requests[-1], {"op": "job", "id": JOB})
        self.assertNotIn({"op": "status", "persona": "research"}, self.agent.requests)

    def test_job_failure_names_the_step(self):
        self.job("failed", [("provision", "succeeded", []), ("reconcile", "failed", [HOSTILE, "exit 1"]),
                            ("routes", "pending", [])], message="A step failed. The declaration was not changed.")
        status, _, body = self.get(f"/job?id={JOB}")
        self.assertEqual(status, 200)
        self.assertIn("Failed at step: Start apps and apply the internet setting. "
                      "A step failed. The declaration was not changed.", body)
        self.assertIn("<details open><summary>Output</summary><pre>&lt;script&gt;", body)
        self.assertNotIn("<script>alert", body)
        self.assertNotIn('http-equiv="refresh"', body)
        self.assertIn('href="/create"', body)  # a failed create has no persona page yet
        self.job("failed", [("reconcile", "failed", [])], op="set_apps")
        self.assertIn('href="/persona?name=research"', self.get(f"/job?id={JOB}")[2])

    def test_job_success_shows_app_links(self):
        self.job("succeeded", [("provision", "succeeded", []), ("reconcile", "succeeded", []),
                               ("routes", "succeeded", [])], message="Completed.")
        self.agent.replies["status"] = {"ok": True, "result": persona("research")}
        status, _, body = self.get(f"/job?id={JOB}")
        self.assertEqual(status, 200)
        self.assertIn("Completed.", body)
        self.assertIn('href="https://research-files.example.test/"', body)
        self.assertEqual(self.agent.requests[-1], {"op": "status", "persona": "research"})

    def test_create_job_links_to_the_new_persona_page(self):
        self.job("succeeded", [("provision", "succeeded", [])], message="Completed.")
        self.agent.replies["status"] = {"ok": True, "result": persona("research")}
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn('<a href="/persona?name=research">Open the research page</a>', body)
        self.job("failed", [("provision", "failed", [])])
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn('<a href="/create">Back to Create persona</a>', body)

    def test_a_failed_create_lands_on_the_create_page(self):
        self.personas(persona("assistant"))
        status, _, body = self.post("/create", [("persona", "Bad Name"), ("apps", "files"), ("internet", "off")])
        self.assertEqual(status, 400)
        self.assertIn('action="/create"', body)
        self.assertIn("<h1>Create persona</h1>", body)
        self.assertNotIn("<table", body)
        self.agent.replies["create_persona"] = {"ok": False, "error": "conflict", "message": "exists"}
        status, _, body = self.post("/create", [("persona", "fresh"), ("apps", "files"), ("internet", "off")])
        self.assertIn('action="/create"', body)
        self.assertIn('role="alert">', body)
        self.assertEqual(self.writes()[-1]["op"], "create_persona")

    def test_a_failed_change_lands_on_that_personas_page(self):
        self.personas(persona("assistant"))
        self.agent.replies["set_internet"] = {"ok": False, "error": "busy", "message": "Another job is running."}
        status, _, body = self.post("/internet", [("persona", "assistant"), ("internet", "on")])
        self.assertIn("<h1>assistant</h1>", body)
        self.assertIn("Another job is running.", body)
        self.assertIn('action="/apps"', body)

    def test_job_ids_are_checked(self):
        for path in ("/job", "/job?id=", "/job?id=../x", f"/job?id={JOB}&id={JOB}", f"/job?id={JOB.upper()}",
                     f"/job?id={JOB}0"):
            self.assertEqual(self.get(path)[0], 404, path)
        self.assertEqual(self.agent.requests, [])
        self.agent.replies["job"] = {"ok": False, "error": "not_found", "message": "Unknown job id."}
        status, _, body = self.get(f"/job?id={JOB}")
        self.assertEqual(status, 404)
        self.assertIn("Unknown job id.", body)

    # doctor, deploy status and backup status -------------------------------

    def doctor_job(self, **more):
        job = {"id": JOB, "op": "doctor", "persona": None, "state": "succeeded", "message": "Doctor found failures.",
               "steps": [{"name": "doctor", "state": "succeeded", "output": []}], "result": DOCTOR_RESULT}
        job.update(more)
        self.agent.replies["job"] = {"ok": True, "result": job}

    def test_system_page_shows_deploy_and_backup_status(self):
        sha = "ab" * 20
        self.agent.replies["deploy_status"] = {"ok": True, "result": {
            "state": "failed", "commit": sha, "time": "2026-12-19T10:00:00Z", "result": "failed"}}
        self.agent.replies["backup_status"] = {"ok": True, "result": {
            "state": "warn", "last_success": "2026-12-18T02:00:00Z", "age_hours": 30, "last_event": "backup_incomplete",
            "last_event_time": "2026-12-19T02:00:00Z", "failures_since_success": 0, "incomplete_since_success": 1}}
        status, headers, body = self.get("/system")
        self.assertEqual(status, 200)
        self.assertIn(sha[:12], body)
        self.assertNotIn(sha, body)
        self.assertIn("2026-12-19T10:00:00Z", body)
        self.assertIn("(30 h ago)", body)
        self.assertIn("1 incomplete run(s)", body)
        self.assertIn('<form method="post" action="/doctor">', body)
        self.assertIn(f'name="csrf" value="', body)
        self.assertTrue(any(c.startswith("__Host-haven_admin_csrf=") for c in headers["cookies"]))
        self.assertEqual([r["op"] for r in self.agent.requests], ["list_names", "deploy_status", "backup_status"])
        self.assertIn('<a href="/backup-run">Start a backup</a>', body)
        self.assertIn('<a href="/deploy-log">Show the deploy log</a>', body)

    # backup_run and deploy_log (#429) -------------------------------------

    def test_backup_confirmation_page_changes_nothing(self):
        status, headers, body = self.get("/backup-run")
        self.assertEqual(status, 200)
        self.assertIn('<form method="post" action="/backup-run"', body)
        self.assertIn('name="confirm" value="yes"', body)
        self.assertEqual([r for r in self.agent.requests if r["op"] == "backup_run"], [])

    def test_backup_post_sends_one_fixed_request_and_shows_the_system_page(self):
        self.agent.replies["backup_run"] = {"ok": True, "result": {"started": True}}
        status, _, body = self.post("/backup-run", [("confirm", "yes")])
        self.assertEqual(status, 200)
        self.assertEqual([r for r in self.agent.requests if r["op"] == "backup_run"],
                         [{"op": "backup_run", "client": "192.0.2.7"}])
        self.assertIn("The backup was started.", body)
        self.assertIn("Latest backup", body)

    def test_backup_post_refuses_bad_origin_csrf_and_missing_confirm_before_the_agent(self):
        for kwargs in ({"origin": None}, {"origin": "https://evil.example"}, {"token": None}, {"token": "x" * 43},
                       {"cookie": ""}, {"extra": {"Sec-Fetch-Site": "cross-site"}}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.post("/backup-run", [("confirm", "yes")], **kwargs)[0], 403)
        self.assertEqual(self.post("/backup-run", [])[0], 400)
        self.assertEqual(self.post("/backup-run", [("confirm", "no")])[0], 400)
        self.assertEqual([r for r in self.agent.requests if r["op"] == "backup_run"], [])
        # A GET never starts a backup.
        self.get("/backup-run")
        self.assertEqual([r for r in self.agent.requests if r["op"] == "backup_run"], [])

    def test_backup_post_refuses_extra_fields_so_nothing_user_supplied_reaches_the_agent(self):
        for fields in ([("confirm", "yes"), ("unit", "x.service")], [("confirm", "yes"), ("argv", "a")],
                       [("confirm", "yes"), ("persona", "assistant")], [("confirm", "yes"), ("confirm", "yes")]):
            with self.subTest(fields=fields):
                self.assertEqual(self.post("/backup-run", fields)[0], 400)
        self.assertEqual([r for r in self.agent.requests if r["op"] == "backup_run"], [])

    def test_backup_post_shows_busy_and_unavailable_and_bad_replies(self):
        for reply, status in (({"ok": False, "error": "busy", "message": "A backup is already running. Try again when it finishes."}, 409),
                              ({"ok": False, "error": "unavailable", "message": HOSTILE}, None),
                              ({"ok": True, "result": {"started": "yes"}}, 502),
                              ({"ok": True, "result": "x"}, 502)):
            with self.subTest(reply=reply):
                self.agent.replies["backup_run"] = reply
                code, _, body = self.post("/backup-run", [("confirm", "yes")])
                self.assertGreaterEqual(code, 400)
                self.assertNotIn("<script>alert", body)
                self.assertNotIn("The backup was started.", body)
                self.assertIn('href="/backup-run"', body)

    def test_deploy_log_page_shows_the_masked_escaped_tail(self):
        sha = "ab" * 20
        self.agent.replies["deploy_status"] = {"ok": True, "result": {"state": "failed", "commit": sha,
                                                                      "time": "2026-12-19T10:00:00Z", "result": "failed"}}
        self.agent.replies["deploy_log"] = {"ok": True, "result": {"sha": sha, "truncated": True, "lines": [
            "step one", HOSTILE, "API_TOKEN=supersecretvalue123", "password=hunter2",
            "git https://bot:hunter2@example.test/r", "-----BEGIN RSA PRIVATE KEY-----", 5, None]}}
        status, _, body = self.get("/deploy-log")
        self.assertEqual(status, 200)
        self.assertIn("step one", body)
        self.assertIn("&lt;script&gt;", body)
        self.assertNotIn("<script>alert", body)
        for secret in SECRETS + ("BEGIN RSA PRIVATE KEY",):
            self.assertNotIn(secret, body)
        self.assertIn(sha[:12], body)
        self.assertEqual([r for r in self.agent.requests if r["op"] == "deploy_log"],
                         [{"op": "deploy_log", "sha": sha}])

    def test_deploy_log_page_without_a_recorded_deploy_or_with_agent_errors(self):
        self.agent.replies["deploy_status"] = {"ok": True, "result": {"state": "unknown", "commit": None}}
        self.assertEqual(self.get("/deploy-log")[0], 404)
        self.assertEqual([r for r in self.agent.requests if r["op"] == "deploy_log"], [])
        for commit in (HOSTILE, "../../etc/passwd", "AB" * 20, 7):
            self.agent.replies["deploy_status"] = {"ok": True, "result": {"commit": commit}}
            self.assertEqual(self.get("/deploy-log")[0], 404)
        self.assertEqual([r for r in self.agent.requests if r["op"] == "deploy_log"], [])
        sha = "ab" * 20
        self.agent.replies["deploy_status"] = {"ok": True, "result": {"commit": sha}}
        for reply in ({"ok": False, "error": "unsafe", "message": HOSTILE}, {"ok": True, "result": {"lines": "x"}},
                      {"ok": True, "result": "x"}):
            self.agent.replies["deploy_log"] = reply
            status, _, body = self.get("/deploy-log")
            self.assertGreaterEqual(status, 400)
            self.assertNotIn("<script>alert", body)

    def test_deploy_log_is_not_a_post_path(self):
        self.assertEqual(self.post("/deploy-log", [])[0], 404)

    def test_system_page_escapes_and_masks_agent_values(self):
        self.agent.replies["deploy_status"] = {"ok": True, "result": {
            "state": HOSTILE, "commit": HOSTILE, "time": HOSTILE, "result": HOSTILE}}
        self.agent.replies["backup_status"] = {"ok": True, "result": {
            "state": HOSTILE, "last_success": HOSTILE + " token=hunter2", "age_hours": HOSTILE,
            "last_event": HOSTILE, "last_event_time": "A1" * 20, "failures_since_success": HOSTILE}}
        _, _, body = self.get("/system")
        self.assertNotIn("<script>alert", body)
        for secret in SECRETS:
            self.assertNotIn(secret, body)

    def test_system_page_survives_agent_errors(self):
        self.agent.replies["deploy_status"] = {"ok": False, "error": "internal", "message": HOSTILE}
        self.agent.replies["backup_status"] = b"not json"
        status, _, body = self.get("/system")
        self.assertEqual(status, 200)
        self.assertNotIn("<script>alert", body)
        self.assertIn("Deploy status is not available.", body)
        self.assertIn("Backup status is not available.", body)

    def test_doctor_post_starts_one_fixed_request(self):
        self.agent.replies["doctor"] = {"ok": True, "result": {"job": JOB}}
        status, headers, _ = self.post("/doctor", [])
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual(self.agent.requests, [{"op": "doctor", "client": "192.0.2.7"}])

    def test_doctor_post_refuses_bad_origin_and_csrf_before_the_agent(self):
        for kwargs in ({"origin": None}, {"origin": "https://evil.example.test"}, {"origin": ORIGIN + ".evil.test"},
                       {"origin": "null"}, {"token": None}, {"token": "x" * 43}, {"cookie": ""},
                       {"extra": {"Sec-Fetch-Site": "cross-site"}}):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(self.post("/doctor", [], **kwargs)[0], 403)
        self.assertEqual(self.agent.requests, [])
        # A GET never starts doctor.
        self.assertNotIn("doctor", [r["op"] for r in self.agent.requests])
        self.get("/doctor")
        self.assertEqual(self.agent.requests, [])

    def test_doctor_post_refuses_extra_fields(self):
        for fields in ([("persona", "assistant")], [("args", "--cloud")], [("op", "set_apps")], [("extra", "x")]):
            with self.subTest(fields=fields):
                self.assertEqual(self.post("/doctor", fields)[0], 400)
        # The refusal page only lists personas; nothing was started.
        self.assertTrue(all(r["op"] in ("list", "catalog") for r in self.agent.requests))

    def test_doctor_already_running_is_shown_on_the_system_page(self):
        self.agent.replies["doctor"] = {"ok": False, "error": "busy", "message": "Doctor is already running. Try again when it finishes."}
        status, _, body = self.post("/doctor", [])
        self.assertEqual(status, 409)
        self.assertIn("Doctor is already running", body)
        self.assertIn('action="/doctor"', body)

    def test_doctor_job_groups_results_and_escapes_html(self):
        self.doctor_job()
        status, _, body = self.get(f"/job?id={JOB}")
        self.assertEqual(status, 200)
        self.assertLess(body.index("Failures (1)"), body.index("Warnings (1)"))
        self.assertLess(body.index("Warnings (1)"), body.index("Passed (1)"))
        self.assertIn("1 passed, 1 warning(s), 1 failure(s).", body)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; is down", body)
        self.assertNotIn("<script>alert", body)
        self.assertNotIn("<img", body)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", body)
        for secret in SECRETS:
            self.assertNotIn(secret, body)
        self.assertEqual([r["op"] for r in self.agent.requests], ["list_names", "job"])

    def test_doctor_job_running_and_failed(self):
        self.doctor_job(state="running", result=None, message=None,
                        steps=[{"name": "doctor", "state": "running", "output": []}])
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn('http-equiv="refresh"', body)
        self.assertNotIn("Failures", body)
        self.doctor_job(state="failed", result=None, message="Doctor could not run to the end.",
                        steps=[{"name": "doctor", "state": "failed", "output": []}])
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn("Failed at step: Run doctor.sh. Doctor could not run to the end.", body)
        self.assertNotIn('http-equiv="refresh"', body)

    def test_doctor_job_tolerates_malformed_results(self):
        for result in ({"groups": "x"}, {"groups": {"fail": ["x", None, {"text": 5}]}, "summary": []},
                       {"groups": {}, "overall": HOSTILE, "summary": {"pass": HOSTILE}}):
            with self.subTest(result=result):
                self.doctor_job(result=result)
                status, _, body = self.get(f"/job?id={JOB}")
                self.assertEqual(status, 200)
                self.assertNotIn("<script>alert", body)

    def test_dashboard_links_last_apply(self):
        self.personas(persona("assistant", last_apply={"id": JOB, "op": "set_apps", "state": "succeeded"}),
                      persona("other", last_apply={"id": "../x", "op": "set_apps", "state": "failed"}))
        _, _, body = self.get("/personas")
        self.assertIn(f'<a href="/job?id={JOB}">', body)
        self.assertNotIn("/job?id=../x", body)

    # status page (#440) -----------------------------------------------------

    def status_calls(self):
        return [r for r in self.status.requests]

    def agent_ops(self):
        return [r.get("op") for r in self.agent.requests]

    def test_status_page_renders_every_section_from_the_recorded_fixture(self):
        self.personas(persona("assistant"), persona("paused", apps=(), routes=()))
        self.agent.replies["deploy_status"] = {"ok": True, "result": {"state": "succeeded", "commit": "a" * 40,
                                                                      "time": "2026-12-20T08:00:00Z"}}
        self.agent.replies["backup_status"] = {"ok": True, "result": {"state": "ok", "age_hours": 5,
                                                                      "last_success": "2026-12-20T04:00:00Z"}}
        for path in ("/", "/status"):
            status, headers, body = self.get(path)
            self.assertEqual(status, 200, path)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertIn("<h1>Status</h1>", body)
            self.assertIn("Running, but some checks need attention", body)
            self.assertIn('class="banner status-warn"', body)
            self.assertIn("Generated 2026-12-20 09:30:12 UTC", body)
            for section in ("Services", "System checks", "Scheduled jobs: last run", "Recent errors", "Log tails",
                            "Diagnostics"):
                self.assertIn(f">{section}</h2>", body, (path, section))
            for item in FIXTURE["services"] + FIXTURE["checks"] + FIXTURE["jobs"]:
                self.assertIn(f"<strong>{web.e(item['name'])}</strong>", body, item["name"])
                self.assertIn(web.e(item["detail"]), body, item["detail"])
                if item["hint"]:
                    self.assertIn(web.e(item["hint"]), body)
            # The same states, as badges.
            self.assertEqual(body.count('<span class="badge ok">ok</span>'), 6)
            self.assertEqual(body.count('<span class="badge warn">warn</span>'), 4)
            self.assertEqual(body.count('<span class="badge bad">fail</span>'), 1)
            self.assertIn("[hermes-agent] ERROR request_failed: connection refused", body)
            for name in FIXTURE["logs"]:
                self.assertIn(f"{name}: last 40 lines</summary>", body)
            self.assertIn("WARN slow response from provider", body)
            self.assertIn('<form method="post" action="/diagnostic">', body)
            self.assertIn('name="csrf" value="', body)
            # Widgets at the top, each linking to its detail page.
            self.assertLess(body.index("At a glance"), body.index("Services</h2>"))
            self.assertIn('<a href="/personas"><strong>Personas</strong><span class="badge ok">1 enabled</span>'
                          '<span class="meta">1 disabled</span>', body)
            self.assertIn('<strong>Apps</strong><span class="badge ok">2 running</span><span class="meta">0 stopped</span>', body)
            self.assertIn('<a href="/system"><strong>Last backup</strong><span class="badge ok">ok</span>'
                          '<span class="meta">5 h ago</span>', body)
            self.assertIn('<a href="/system"><strong>Last deploy</strong><span class="badge ok">succeeded</span>'
                          f'<span class="meta">commit {"a" * 12}</span>', body)

    def test_status_fixture_matches_what_the_status_service_renders(self):
        spec = importlib.util.spec_from_file_location("status_app", HERE.parent.parent / "status" / "app.py")
        status_app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(status_app)
        # #479: the service no longer renders pages; its /status/full data is
        # what the console reads, and the small public summary is a subset.
        small = status_app.small_summary(FIXTURE)
        self.personas()
        _, _, body = self.get("/status")
        for item in FIXTURE["services"] + FIXTURE["checks"] + FIXTURE["jobs"]:
            self.assertIn({"name": item["name"], "state": item["state"]},
                          small["services"] + small["checks"] + small["jobs"])
            self.assertIn(web.e(item["name"]), body)
        for key in ("generated", "overall", "services", "checks", "jobs", "logs", "errors"):
            self.assertIn(key, FIXTURE)

    def test_one_status_call_and_one_call_per_agent_read(self):
        self.personas(persona("assistant"))
        for path in ("/", "/status"):
            self.agent.requests.clear()
            self.status.requests.clear()
            self.get(path)
            self.assertEqual(self.status_calls(), [("GET", "/status/full")], path)
            self.assertEqual(sorted(self.agent_ops()), ["backup_status", "deploy_status", "list", "list_names", "matrix_cleanups", "secrets_list"], path)

    def test_status_page_when_the_status_service_is_down(self):
        self.personas(persona("assistant"))
        self.status.shutdown()
        self.status.server_close()
        status, _, body = self.get("/status")
        self.assertEqual(status, 200)
        self.assertIn("Status unavailable</h2>", body)
        self.assertIn("The status service could not be reached.", body)
        self.assertIn("<strong>Personas</strong>", body)
        self.assertNotIn(">Services</h2>", body)
        self.assertNotIn("/diagnostic", body)
        self.assertEqual(self.current_items(body), ["/status"])

    def test_status_page_shows_an_info_row_as_information(self):
        plain = self.get("/status")[2]
        row = {"name": "Matrix server", "state": "info", "detail": "turned off", "hint": ""}
        self.status.api["body"] = json.dumps(dict(FIXTURE, services=FIXTURE["services"] + [row],
                                                  checks=FIXTURE["checks"] + [dict(row, state="<b>")])).encode()
        body = self.get("/status")[2]
        self.assertIn('<span class="badge muted">info</span> <strong>Matrix server</strong>', body)
        self.assertEqual(body.count('<span class="badge muted">unknown</span>'),
                         plain.count('<span class="badge muted">unknown</span>') + 1)      # only the made-up state
        # Nothing else on the page changes: no banner, widget or count treats it as a problem.
        for mark in ('class="badge warn"', 'class="badge bad"', 'class="banner'):
            self.assertEqual(body.count(mark), plain.count(mark), mark)

    def test_status_page_when_the_status_service_is_slow_or_wrong(self):
        self.personas(persona("assistant"))
        cases = [
            ({"delay": 1.5}, "did not answer in time"),
            ({"code": 500, "body": b"Traceback password=hunter2hunter2"}, "answered HTTP 500"),
            ({"code": 302, "body": b""}, "answered HTTP 302"),
            ({"body": b"x" * (web.MAX_STATUS + 1)}, "sent too much data"),
            ({"body": b"not json"}, "invalid response"),
            ({"body": b"[1, 2]"}, "invalid response"),
            ({"body": json.dumps({"overall": "great"}).encode()}, "invalid response"),
            ({"type": "text/html", "body": json.dumps(FIXTURE).encode()}, "invalid response"),
            ({"body": b"[" * 100000}, "invalid response"),
        ]
        old = web.STATUS_TIMEOUT
        web.STATUS_TIMEOUT = 0.3
        try:
            for change, reason in cases:
                self.status.api = dict({"code": 200, "type": "application/json", "body": b"{}", "delay": 0}, **change)
                started = time.monotonic()
                status, _, body = self.get("/")
                self.assertLess(time.monotonic() - started, 1.4, reason)
                self.assertEqual(status, 200, reason)
                self.assertIn("Status unavailable</h2>", body, reason)
                self.assertIn(reason, body)
                self.assertNotIn("hunter2", body)
                self.assertNotIn("Traceback", body)
                self.assertIn("<strong>Apps</strong>", body, reason)
        finally:
            web.STATUS_TIMEOUT = old

    def test_status_page_widgets_say_unknown_when_an_agent_read_fails(self):
        self.personas(persona("assistant"))
        self.agent.replies["deploy_status"] = {"ok": False, "error": "x", "message": "deploy read failed"}
        self.agent.replies["backup_status"] = b"not json"
        status, _, body = self.get("/status", headers=statement("admin"))
        self.assertEqual(status, 200)
        self.assertEqual(body.count('<span class="badge muted">unknown</span>'), 2)
        self.assertIn(">Services</h2>", body)
        self.agent.replies["list"] = {"ok": False, "error": "x", "message": "list failed"}
        self.agent.reply = {"ok": False, "error": "x", "message": "list failed"}
        _, _, body = self.get("/status", headers=statement("admin"))
        self.assertEqual(body.count('<span class="badge muted">unknown</span>'), 4)
        self.assertIn(">Services</h2>", body)
        self.assertEqual(body.count('class="nav-link sub'), 0)
        self.agent.shutdown()
        self.agent.server_close()
        os.unlink(self.socket_path)
        status, _, body = self.get("/status", headers=statement("admin"))
        self.assertEqual(status, 200)
        self.assertIn(">Services</h2>", body)
        self.assertEqual(body.count('<span class="badge muted">unknown</span>'), 4)

    def test_status_json_is_untrusted_escaped_masked_and_capped(self):
        self.personas()
        hostile = {"generated": HOSTILE, "overall": "fail",
                   "services": [{"name": HOSTILE, "state": HOSTILE, "detail": f"{HOSTILE} password=hunter2hunter2",
                                 "hint": "Authorization: Bearer abcdefghijklmnop0123"}, "junk", 7, None]
                               + [{"name": f"svc{i}", "state": "ok", "detail": "d"} for i in range(500)],
                   "checks": {"not": "a list"}, "jobs": [{"name": ["x"], "state": 5, "detail": {"a": 1}}],
                   "logs": {HOSTILE: [f"{HOSTILE} API_TOKEN=supersecretvalue123", 5, None] + ["l" * 5000] * 200,
                            **{f"log{i}": ["x"] for i in range(40)}},
                   "errors": [{"source": HOSTILE, "line": "A1" * 20 + HOSTILE}] * 100 + ["junk", 3]}
        self.status.api["body"] = json.dumps(hostile).encode()
        status, _, body = self.get("/status")
        self.assertEqual(status, 200)
        self.assertNotIn("<script>alert", body)
        self.assertNotIn("<img", body)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;", body)
        for secret in SECRETS:
            self.assertNotIn(secret, body)
        self.assertEqual(body.count('<li class="row">'), web.MAX_ROWS - 2)  # first MAX_ROWS entries, 3 of them junk, plus the jobs row
        self.assertEqual(body.count("</details>"), web.MAX_LOGS)
        self.assertLessEqual(body.count("[<script"), 0)
        self.assertEqual(body.count("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;]"), web.MAX_ERRORS)
        self.assertNotIn("l" * 401, body)
        self.assertIn('<span class="badge muted">unknown</span>', body)
        self.assertIn('class="banner status-fail"', body)
        self.assertNotIn("junk", body)
        self.assertLess(len(body), 300_000)

    def test_status_page_nothing_new_reaches_the_audit_log_or_agent(self):
        self.personas(persona("assistant"))
        self.get("/status")
        self.assertEqual(self.writes(), [])
        self.assertTrue(set(self.agent_ops()) <= {"list", "list_names", "deploy_status", "backup_status", "secrets_list", "matrix_cleanups"})

    def test_old_dashboard_bookmarks_redirect_to_the_new_pages(self):
        self.personas(persona("assistant"))
        for path, want in (("/?persona=assistant", "/persona?name=assistant"),
                           ("/?persona=assistant&with=hermes", "/persona?name=assistant"),
                           ("/?with=hermes", "/create?with=hermes"),
                           ("/personas?persona=assistant", "/persona?name=assistant"),
                           ("/personas?with=hermes", "/create?with=hermes"),
                           ("/personas?with=hermes#create", "/create?with=hermes"),
                           ("/?persona=nobody", "/persona?name=nobody"),  # the persona page says "not found"
                           (f"/?persona={urllib.parse.quote(HOSTILE)}", "/personas"),
                           (f"/?with={urllib.parse.quote(HOSTILE)}", "/personas"),
                           ("/?persona=a&persona=b", "/personas"), ("/?other=1", "/personas")):
            status, headers, body = self.get(path)
            self.assertEqual((status, headers["Location"]), (303, want), path)
            self.assertNotIn("<script>", body)
        self.assertEqual(self.agent.requests, [])
        self.assertEqual(self.status.requests, [])

    def test_personas_page_is_only_the_table(self):
        self.personas(persona("assistant"))
        status, _, body = self.get("/personas")
        self.assertEqual(status, 200)
        for gone in ("Open a persona's apps", "Create a persona", "Shared Haven services", 'class="chips"',
                     'id="create"', 'id="shared"', 'id="personas"'):
            self.assertNotIn(gone, body)
        self.assertEqual(self.status.requests, [])
        self.assertEqual(self.get("/dashboard")[0], 404)
        self.assertEqual(self.get("/status/api")[0], 404)  # the console never proxies the service's own paths

    def test_create_page_shows_only_the_form(self):
        self.personas(persona("assistant"))
        status, _, body = self.get("/create")
        self.assertEqual(status, 200)
        self.assertIn('action="/create"', body)
        self.assertIn('data-taken="assistant"', body)
        for gone in ("<table", 'class="tiles"', 'action="/apps"', "Shared services</h2>"):
            self.assertNotIn(gone, body)
        self.assertIn("<noscript>", body)  # the Hermes note also works with JavaScript off
        self.assertEqual(self.current_items(body), ["/create"])
        self.assertEqual(self.agent.requests, [{"op": "list_names"}, {"op": "catalog"}, {"op": "encryption_status"}])

    def test_the_old_hub_address_leads_to_the_personas_and_never_back_to_the_hub(self):
        """#691: Caddy sends /hub to the hub. This answers only while Caddy is still the older one."""
        for headers in (None, statement("admin")):
            status, answer, _ = self.get("/hub", headers=headers)
            self.assertEqual((status, answer["Location"]), (303, "/personas"))
        self.assertEqual(self.agent.requests, [])

    def test_new_pages_are_get_only_and_not_post_routes(self):
        for path in ("/persona", "/hub", "/personas", "/create/"):
            self.assertEqual(self.post(path, [("persona", "research")])[0], 404, path)
        self.assertEqual(self.get("/persona", "PUT")[0], 405)
        self.assertEqual(self.get("/hub", "HEAD")[0], 303)
        self.assertEqual(self.writes(), [])

    # diagnostic download (#440) ------------------------------------------------

    def test_diagnostic_post_downloads_a_masked_no_store_file(self):
        status, headers, body = self.post("/diagnostic", [])
        self.assertEqual(status, 200)
        self.assertEqual(self.status.requests, [("POST", "/status/diagnostic")])
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertTrue(headers["Content-Type"].startswith("text/plain"))
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        import re
        self.assertRegex(headers["Content-Disposition"], r'^attachment; filename="haven-diagnostic-\d{8}-\d{6}\.txt"$')
        self.assertNotIn("evil", headers["Content-Disposition"])
        self.assertIn("haven DIAGNOSTIC BUNDLE", body)
        self.assertIn("ERROR request_failed", body)
        self.assertNotIn("hunter2hunter2", body)
        self.assertEqual([r["op"] for r in self.agent.requests], ["catalog"])      # only: who is asking?

    def test_diagnostic_post_needs_the_origin_and_the_csrf_token_before_any_call(self):
        for kwargs in ({"origin": None}, {"origin": "https://evil.example"}, {"origin": "null"},
                       {"token": None}, {"token": "x" * 43}, {"cookie": ""},
                       {"extra": {"Sec-Fetch-Site": "cross-site"}}):
            status, headers, body = self.post("/diagnostic", [], **kwargs)
            self.assertEqual(status, 403, kwargs)
            self.assertNotIn("DIAGNOSTIC", body)
        self.assertEqual(self.status.requests, [])
        self.assertEqual(self.agent.requests, [])
        status, _, _ = self.post("/diagnostic", [("extra", "1")])
        self.assertEqual(status, 400)
        self.assertEqual(self.get("/diagnostic")[0], 404)
        self.assertEqual(self.get("/diagnostic", "HEAD")[0], 404)
        self.assertEqual(self.status.requests, [])

    def test_diagnostic_failures_show_the_status_page_with_a_fixed_reason(self):
        self.personas(persona("assistant"))
        for change, reason in (({"code": 500, "body": b"boom password=hunter2hunter2"}, "answered HTTP 500"),
                               ({"type": "text/html", "body": b"<script>x</script>"}, "invalid response"),
                               ({"body": b"x" * (web.MAX_STATUS + 1)}, "too much data")):
            self.status.diagnostic = dict({"code": 200, "type": "text/plain", "body": b"x"}, **change)
            status, headers, body = self.post("/diagnostic", [])
            self.assertEqual(status, 502, reason)
            self.assertIn(reason, body)
            self.assertNotIn("hunter2", body)
            self.assertNotIn("<script>x", body)
            self.assertNotIn("Content-Disposition", headers)

    def test_status_target_config(self):
        self.assertEqual(web.status_target({}), ("status", 8088))
        self.assertEqual(web.status_target({"HAVEN_ADMIN_STATUS": "status.internal:9000"}), ("status.internal", 9000))
        for bad in ("", "status", "status:0", "status:70000", "http://status:8088", "st atus:1", "status:8088/x",
                    "-x:80", "STATUS:80", "status:8088\n"):
            with self.assertRaises(SystemExit, msg=bad):
                web.status_target({"HAVEN_ADMIN_STATUS": bad})

    def test_status_service_is_the_only_new_peer_and_calls_are_fixed(self):
        # The console builds its status requests from fixed method/path pairs and one configured host.
        source = (HERE / "haven_admin_web.py").read_text(encoding="utf-8")
        self.assertEqual(sorted(set(__import__("re").findall(r'status_call\(\w+(?:\.\w+)*, "(\w+)", "([^"]+)"\)', source))),
                         [("GET", "/status/full"), ("POST", "/status/diagnostic")])
        for forbidden in ("urllib.request", "urlopen", "docker.sock", "requests."):
            self.assertNotIn(forbidden, source)

    # source pin (#440) -----------------------------------------------------------

    def serve(self, proxy):
        server = web.Server(("127.0.0.1", 0), DOMAIN, self.socket_path,
                            ("127.0.0.1", self.status.server_address[1]), proxy)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        return server.server_address[1]

    def raw(self, port, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, response.read().decode(), dict(response.getheaders())
        finally:
            conn.close()

    def test_a_peer_other_than_caddy_gets_a_fixed_403_before_anything_runs(self):
        port = self.serve("172.28.250.2")  # the test client is 127.0.0.1, not Caddy
        self.personas(persona("assistant"))
        form = {"Content-Type": "application/x-www-form-urlencoded", "Origin": ORIGIN,
                "Cookie": f"__Host-haven_admin_csrf={TOKEN}"}
        for method, path in (("GET", "/"), ("GET", "/status"), ("GET", "/personas"), ("GET", "/static/console.css"),
                             ("HEAD", "/system"), ("GET", "/healthz?x=1"), ("PUT", "/"), ("GET", "/job?id=" + JOB)):
            status, body, headers = self.raw(port, method, path)
            self.assertEqual(status, 403, (method, path))
            self.assertEqual(body, "" if method == "HEAD" else "Forbidden.\n")
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertNotIn("Set-Cookie", headers)
        for path in ("/diagnostic", "/create", "/archive"):
            status, body, _ = self.raw(port, "POST", path, form, f"csrf={TOKEN}")
            self.assertEqual((status, body), (403, "Forbidden.\n"), path)
        self.assertEqual(self.agent.requests, [])
        self.assertEqual(self.status.requests, [])

    def test_the_pinned_caddy_address_passes(self):
        port = self.serve("127.0.0.1")
        status, body, _ = self.raw(port, "GET", "/personas")
        self.assertEqual(status, 200)
        self.assertIn("No personas are declared yet", body)
        self.assertEqual(self.raw(port, "GET", "/healthz")[0], 200)
        self.assertEqual(self.raw(port, "POST", "/diagnostic", {"Content-Type": "application/x-www-form-urlencoded",
                                                                 "Origin": ORIGIN, "Cookie": f"__Host-haven_admin_csrf={TOKEN}"},
                                 f"csrf={TOKEN}")[0], 200)

    def test_no_pinned_address_refuses_every_peer_except_the_loopback_healthcheck(self):
        port = self.serve(None)
        for path in ("/", "/personas", "/static/console.js"):
            self.assertEqual(self.raw(port, "GET", path)[0], 403, path)
        self.assertEqual(self.raw(port, "GET", "/healthz")[0], 200)  # the container's own check
        self.assertEqual(self.raw(port, "POST", "/healthz")[0], 403)

    def test_proxy_addr_config_fails_closed(self):
        self.assertEqual(web.proxy_addr({"HAVEN_ADMIN_PROXY_ADDR": "172.28.250.2"}), "172.28.250.2")
        for bad in (None, "", "caddy", "172.28.250", "172.28.250.2/28", "172.28.250.2 ", "0.0.0.0", "127.0.0.1",
                    "224.0.0.1", "::1", "172.028.250.2", "172.28.250.256", "1.2.3.4\n"):
            env = {} if bad is None else {"HAVEN_ADMIN_PROXY_ADDR": bad}
            with self.assertRaises(SystemExit, msg=bad):
                web.proxy_addr(env)


    # Encryption page and actions (#490) ----------------------------------------

    def test_create_refused_without_the_encryption_marker(self):
        """#504: no marker, no create form and no create request reaches the agent."""
        fields = [("persona", "fresh"), ("apps", "files"), ("internet", "off")]
        for marker in ("absent", "invalid"):
            self.enc_status(marker=marker)
            self.agent.requests.clear()
            status, _, body = self.get("/create")
            self.assertEqual(status, 200)
            self.assertNotIn('action="/create"', body)
            self.assertIn("Persona encryption is not turned on for this host", body)
            self.assertIn('href="/encryption"', body)
            self.assertNotRegex(body, r"(?i)encryption is optional|optional encryption")
            status, _, body = self.post("/create", fields)
            self.assertEqual(status, 400)
            self.assertIn("Persona encryption is not turned on", body)
            self.assertNotIn("create_persona", [r["op"] for r in self.agent.requests])
        # An unreadable or failing status also fails closed.
        self.agent.replies["encryption_status"] = {"ok": False, "error": "unsafe", "message": "x"}
        self.assertNotIn('action="/create"', self.get("/create")[2])
        self.assertEqual(self.post("/create", fields)[0], 400)
        # With the marker the form and the create work as before.
        self.enc_status(marker="present")
        self.assertIn('action="/create"', self.get("/create")[2])
        self.agent.replies["create_persona"] = {"ok": True, "result": {"job": JOB}}
        self.assertEqual(self.post("/create", fields)[0], 303)

    def enc_status(self, marker="absent", ready=True, personas=(), **host):
        items = {"cryptography": ready, "boot_units": ready, "filesystem": ready, "device_key": ready}
        items.update(host)
        result = {"ready": ready and all(items.values()), "host": dict(items, marker=marker),
                  "personas": [dict(persona="alpha", state="unencrypted", plaintext=False, **{}) if not isinstance(p, dict)
                               else p for p in personas]}
        self.agent.replies["encryption_status"] = {"ok": True, "result": result}
        for op in ("enable_persona_encryption", "encrypt_persona", "remove_persona_plaintext"):
            self.agent.replies[op] = {"ok": True, "result": {"job": JOB}}
        self.personas()

    @staticmethod
    def enc(name, state="unencrypted", plaintext=False):
        return {"persona": name, "state": state, "plaintext": plaintext}

    COOKIE = {"Cookie": f"__Host-haven_admin_csrf={TOKEN}"}

    def test_encryption_page_in_the_sidebar_and_ready_to_turn_on(self):
        self.enc_status()
        status, headers, body = self.get("/encryption")
        self.assertEqual(status, 200)
        self.assert_page_safe(headers, body)
        self.assertIn("<h1>Encryption</h1>", body)
        self.assertIn('<a class="nav-link" href="/encryption" aria-current="page">', body)
        self.assertEqual(body.count("badge ok\">done"), 4)
        self.assertIn('href="/encryption-enable"', body)
        self.assertIn("Turn on encryption for new personas", body)
        self.assertNotIn("<form", body)  # the page itself only links to confirmation pages
        self.assertEqual(self.writes(), [])
        self.assertEqual([r["op"] for r in self.agent.requests if r["op"] != "list_names"], ["encryption_status"])
        _, _, other = self.get("/personas")
        self.assertIn('href="/encryption"', other)

    def test_encryption_page_every_readiness_state(self):
        owner = {"filesystem": "tune2fs -O encrypt", "device_key": "OTP key"}
        for item, label in (("cryptography", "install.sh"), ("boot_units", "install.sh"),
                            ("filesystem", "tune2fs -O encrypt"), ("device_key", "OTP key")):
            with self.subTest(item=item):
                self.enc_status(**{item: False})
                _, _, body = self.get("/encryption")
                self.assertIn('badge bad">not done', body)
                self.assertEqual(body.count('badge ok">done'), 3)
                self.assertIn(label, body)
                self.assertNotIn("/encryption-enable", body)
                self.assertIn("Not ready.", body)
                if item in owner:
                    self.assertIn("Owner step on the host", body)
                    self.assertIn("issues/389", body)
                    self.assertIn("This console never runs it and has no button for it", body)
        # Unknown readiness values never count as done.
        self.agent.replies["encryption_status"] = {"ok": True, "result": {
            "ready": True, "host": {"cryptography": "yes", "boot_units": 1, "filesystem": None, "device_key": True,
                                    "marker": "absent"}, "personas": []}}
        _, _, body = self.get("/encryption")
        self.assertIn('badge warn">unknown', body)
        self.assertNotIn("/encryption-enable", body)

    def test_encryption_page_has_no_button_for_tune2fs_otp_or_turning_off(self):
        for marker in ("absent", "present", "invalid"):
            for ready in (True, False):
                self.enc_status(marker=marker, ready=ready, personas=[self.enc("a", "unencrypted"),
                                                                       self.enc("b", "encrypted", True)])
                _, _, body = self.get("/encryption")
                self.assertNotIn("<form", body)
                self.assertNotIn("<button", body)
                self.assertNotRegex(body, r"(?i)turn off|disable encryption|remove the marker</a>|href=\"/[a-z-]*(tune2fs|otp)")
                for link in re.findall(r'href="(/[^"]*)"', body):
                    self.assertRegex(link, r"^/($|static/|encryption|encrypt\?|remove-plaintext\?|persona\?|status|personas|create|archives|hub|system|secrets|matrix|users|auth/admin-signout$)")
        self.assertEqual(self.writes(), [])

    def test_encryption_page_marker_states(self):
        self.enc_status(marker="present")
        _, _, body = self.get("/encryption")
        self.assertIn("Encryption is on for new personas.", body)
        self.assertIn("There is no turn-off here", body)
        self.assertNotIn("/encryption-enable", body)
        self.enc_status(marker="invalid")
        _, _, body = self.get("/encryption")
        self.assertIn("not a plain root-owned file", body)
        self.assertNotIn("/encryption-enable", body)

    def test_encryption_page_buttons_only_when_allowed(self):
        people = [self.enc("plain"), self.enc("done", "encrypted", True), self.enc("clean", "encrypted"),
                  self.enc("lockd", "locked", True), self.enc("bad", "inconsistent", True), self.enc("empty", "none")]
        self.enc_status(marker="present", personas=people)
        _, _, body = self.get("/encryption")
        self.assertIn('href="/encrypt?persona=plain"', body)
        self.assertIn('href="/remove-plaintext?persona=done"', body)
        for name in ("clean", "lockd", "bad", "empty"):
            self.assertNotIn(f"persona={name}\"", body.replace("/persona?name", ""))
        self.assertEqual(body.count('href="/encrypt?'), 1)
        self.assertEqual(body.count('href="/remove-plaintext?'), 1)
        for word in ("badge ok\">encrypted", "badge warn\">locked", "badge bad\">inconsistent", "badge muted\">none"):
            self.assertIn(word, body)
        self.assertIn("left over", body)
        # Without the marker an unencrypted persona has no Encrypt button.
        self.enc_status(marker="absent", personas=people)
        _, _, body = self.get("/encryption")
        self.assertNotIn("/encrypt?", body)
        self.assertIn("Turn on encryption first.", body)
        self.assertIn('href="/remove-plaintext?persona=done"', body)

    def test_encryption_page_escapes_and_drops_hostile_agent_values(self):
        self.enc_status(marker="present", personas=[
            {"persona": HOSTILE, "state": "encrypted", "plaintext": True},
            {"persona": "hermes", "state": "encrypted", "plaintext": True},
            {"persona": "ok", "state": HOSTILE, "plaintext": "yes"},
            "not a dict", {"persona": 7}])
        _, _, body = self.get("/encryption")
        self.assertNotIn(HOSTILE, body)
        self.assertNotIn("persona=hermes", body)
        self.assertIn('badge bad">inconsistent', body)  # an unknown state is never trusted
        self.assertNotIn("/remove-plaintext?persona=ok", body)

    def test_encryption_page_agent_failure_and_bad_reply(self):
        self.agent.replies["encryption_status"] = {"ok": False, "error": "unsafe", "message": "The declarations directory must be root-controlled."}
        self.personas()
        _, _, body = self.get("/encryption")
        self.assertIn("The declarations directory must be root-controlled.", body)
        self.assertIn("Encryption state unavailable.", body)
        self.assertNotIn("/encryption-enable", body)
        self.agent.replies["encryption_status"] = {"ok": True, "result": ["nope"]}
        _, _, body = self.get("/encryption")
        self.assertIn("invalid response", body)
        self.assertIn("Encryption state unavailable.", body)

    def test_enable_confirmation_lists_the_owner_checks_and_posts_nothing(self):
        self.enc_status()
        status, headers, body = self.get("/encryption-enable", headers=self.COOKIE)
        self.assertEqual(status, 200)
        self.assert_page_safe(headers, body)
        self.assertIn("Turn on encryption for new personas?", body)
        self.assertIn("scratch Pi 5 test", body)
        self.assertIn("backup checks on real hardware", body)
        self.assertIn("issues/389", body)
        self.assertIn("There is no turn-off here", body)
        self.assertIn('action="/encryption-enable"', body)
        self.assertIn('pattern="encrypt new personas"', body)
        self.assertIn(f'name="csrf" value="{TOKEN}"', body)
        self.assertNotIn('name="persona"', body)
        self.assertEqual(self.writes(), [])
        for kwargs in ({"ready": False}, {"marker": "present"}, {"marker": "invalid"}, {"filesystem": False}):
            self.enc_status(**kwargs)
            status, _, body = self.get("/encryption-enable")
            self.assertEqual(status, 400, kwargs)
            self.assertNotIn('action="/encryption-enable"', body)
        self.assertEqual(self.writes(), [])

    def test_encrypt_confirmation_warns_that_apps_stop(self):
        self.enc_status(marker="present", personas=[self.enc("alpha")])
        status, headers, body = self.get("/encrypt?persona=alpha", headers=self.COOKIE)
        self.assertEqual(status, 200)
        self.assert_page_safe(headers, body)
        self.assertIn("Encrypt alpha?", body)
        self.assertIn("alpha's apps stop while its data is copied", body)
        self.assertIn("Nothing is", body)
        self.assertIn('action="/encrypt"', body)
        self.assertIn('name="persona" value="alpha"', body)
        self.assertIn('name="confirm" value="yes"', body)
        self.assertIn('pattern="alpha"', body)
        self.assertEqual(self.writes(), [])

    def test_remove_plaintext_confirmation_repeats_the_flash_caveat(self):
        self.enc_status(marker="present", personas=[self.enc("alpha", "encrypted", True)])
        status, headers, body = self.get("/remove-plaintext?persona=alpha", headers=self.COOKIE)
        self.assertEqual(status, 200)
        self.assert_page_safe(headers, body)
        self.assertIn("permanently deletes", body)
        self.assertIn("not a guarantee", body)
        self.assertIn("survive in flash cells", body)
        self.assertIn("Backups also hold", body)
        self.assertIn('action="/remove-plaintext"', body)
        self.assertIn('pattern="alpha"', body)
        self.assertEqual(self.writes(), [])

    def test_persona_confirmations_refuse_wrong_state_and_bad_names(self):
        people = [self.enc("plain"), self.enc("done", "encrypted", True), self.enc("clean", "encrypted"),
                  self.enc("lockd", "locked", True), self.enc("bad", "inconsistent", True)]
        self.enc_status(marker="present", personas=people)
        refused = [("/encrypt", name) for name in ("done", "clean", "lockd", "bad", "ghost", "hermes", "canvas", "")]
        refused += [("/remove-plaintext", name) for name in ("plain", "clean", "lockd", "bad", "ghost", "hermes", "")]
        for path, name in refused:
            with self.subTest(path=path, name=name):
                status, _, body = self.get(f"{path}?persona={name}")
                self.assertEqual(status, 400)
                self.assertNotIn(f'action="{path}"', body)
        for query in ("persona=a&persona=b", "", "persona=../plain", f"persona={urllib.parse.quote(HOSTILE)}"):
            for path in ("/encrypt", "/remove-plaintext"):
                status, _, body = self.get(f"{path}?{query}")
                self.assertEqual(status, 400)
                self.assertNotIn(HOSTILE, body)
        # Encrypt also needs the marker.
        self.enc_status(marker="absent", personas=people)
        self.assertEqual(self.get("/encrypt?persona=plain")[0], 400)
        self.assertEqual(self.writes(), [])

    def test_enable_post_sends_only_the_typed_phrase(self):
        self.enc_status()
        status, headers, _ = self.post("/encryption-enable", [("typed", "encrypt new personas")])
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual(self.writes(), [{"op": "enable_persona_encryption", "phrase": "encrypt new personas",
                                          "client": "192.0.2.7"}])
        # By the owner's decision (#492) there is no re-entry window and no reauth field.
        self.assertNotIn("reauth_until", self.writes()[0])

    def test_enable_post_refusals_reach_no_agent_write(self):
        self.enc_status()
        good = [("typed", "encrypt new personas")]
        cases = [
            ("wrong phrase", [("typed", "encrypt")], {}, 400),
            ("case", [("typed", "Encrypt new personas")], {}, 400),
            ("trailing space", [("typed", "encrypt new personas ")], {}, 400),
            ("empty", [("typed", "")], {}, 400),
            ("no phrase", [], {}, 400),
            ("repeated", good + good, {}, 400),
            ("persona field", good + [("persona", "alpha")], {}, 400),
            ("extra field", good + [("confirm", "yes")], {}, 400),
            ("no csrf", good, {"token": None}, 403),
            ("wrong csrf", good, {"token": "u" * 43}, 403),
            ("no origin", good, {"origin": None}, 403),
            ("other origin", good, {"origin": "https://evil.example"}, 403),
            ("cross-site", good, {"extra": {"Sec-Fetch-Site": "cross-site"}}, 403),
        ]
        for label, fields, options, expected in cases:
            with self.subTest(label):
                self.assertEqual(self.post("/encryption-enable", fields, **options)[0], expected)
        self.assertEqual(self.writes(), [])

    def test_persona_posts_send_only_the_validated_name(self):
        self.enc_status(marker="present", personas=[self.enc("alpha"), self.enc("beta", "encrypted", True)])
        for path, op, name in (("/encrypt", "encrypt_persona", "alpha"),
                               ("/remove-plaintext", "remove_persona_plaintext", "beta")):
            fields = [("persona", name), ("confirm", "yes"), ("typed", name)]
            status, headers, _ = self.post(path, fields)
            self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"), path)
            self.assertEqual(self.writes()[-1], {"op": op, "persona": name, "confirm": name, "client": "192.0.2.7"})
            self.assertNotIn("reauth_until", self.writes()[-1])

    def test_persona_post_refusals_reach_no_agent_write(self):
        self.enc_status(marker="present", personas=[self.enc("alpha")])
        for path in ("/encrypt", "/remove-plaintext"):
            good = [("persona", "alpha"), ("confirm", "yes"), ("typed", "alpha")]
            cases = [
                ("wrong name", [("persona", "alpha"), ("confirm", "yes"), ("typed", "beta")], {}, 400),
                ("name case", [("persona", "alpha"), ("confirm", "yes"), ("typed", "Alpha")], {}, 400),
                ("empty name", [("persona", "alpha"), ("confirm", "yes"), ("typed", "")], {}, 400),
                ("no typed", [("persona", "alpha"), ("confirm", "yes")], {}, 400),
                ("no confirm", [("persona", "alpha"), ("typed", "alpha")], {}, 400),
                ("confirm no", [("persona", "alpha"), ("confirm", "no"), ("typed", "alpha")], {}, 400),
                ("no persona", [("confirm", "yes"), ("typed", "alpha")], {}, 400),
                ("reserved", [("persona", "hermes"), ("confirm", "yes"), ("typed", "hermes")], {}, 400),
                ("canvas", [("persona", "canvas"), ("confirm", "yes"), ("typed", "canvas")], {}, 400),
                ("path chars", [("persona", "../alpha"), ("confirm", "yes"), ("typed", "../alpha")], {}, 400),
                ("repeated", good + [("persona", "beta")], {}, 400),
                ("extra field", good + [("apps", "hermes")], {}, 400),
                ("phrase field", good + [("phrase", "encrypt new personas")], {}, 400),
                ("no csrf", good, {"token": None}, 403),
                ("wrong csrf", good, {"token": "u" * 43}, 403),
                ("no origin", good, {"origin": None}, 403),
                ("other origin", good, {"origin": "https://evil.example"}, 403),
                ("cross-site", good, {"extra": {"Sec-Fetch-Site": "cross-site"}}, 403),
            ]
            for label, fields, options, expected in cases:
                with self.subTest(path=path, case=label):
                    status, _, body = self.post(path, fields, **options)
                    self.assertEqual(status, expected)
                    self.assertNotIn("Alpha", body.replace("alpha", ""))
        self.assertEqual(self.writes(), [])

    def test_encryption_post_shows_an_agent_refusal_on_the_encryption_page(self):
        self.enc_status(marker="present", personas=[self.enc("alpha")])
        self.agent.replies["encrypt_persona"] = {"ok": False, "error": "conflict",
                                                  "message": "Only an unencrypted persona can be encrypted."}
        status, _, body = self.post("/encrypt", [("persona", "alpha"), ("confirm", "yes"), ("typed", "alpha")])
        self.assertGreaterEqual(status, 400)
        self.assertIn("Only an unencrypted persona can be encrypted.", body)
        self.assertIn("<h1>Encryption</h1>", body)
        self.agent.replies["remove_persona_plaintext"] = {"ok": True, "result": {"job": "bad"}}
        status, _, body = self.post("/remove-plaintext", [("persona", "alpha"), ("confirm", "yes"), ("typed", "alpha")])
        self.assertEqual(status, 502)
        self.assertIn("<h1>Encryption</h1>", body)

    def test_no_route_turns_encryption_off_or_runs_host_steps(self):
        for path in ("/encryption-disable", "/encryption-off", "/tune2fs", "/otp", "/decrypt", "/remove-marker"):
            self.assertEqual(self.get(path)[0], 404, path)
            self.assertEqual(self.post(path, [("typed", "x")])[0], 404, path)
        for path in web.FORMS:
            self.assertNotRegex(path, r"(?i)tune2fs|otp|disable-enc|decrypt|marker")
        self.assertEqual(self.writes(), [])

    def test_encryption_job_pages(self):
        steps = lambda name, state, out: [(name, state, out)]
        self.job("running", steps("encrypt", "running", []), op="encrypt_persona", name="alpha")
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn('<meta http-equiv="refresh" content="2">', body)
        self.assertIn("alpha's apps stop during the copy", body)
        self.assertIn("Copy the data into an encrypted directory", body)
        self.assertIn('href="/encryption"', body)
        self.job("succeeded", steps("encrypt", "succeeded", ["persona alpha: copy verified", HOSTILE]),
                 op="encrypt_persona", name="alpha", message="Completed.")
        self.agent.replies["status"] = {"ok": True, "result": persona("alpha", apps=("hermes",), routes=("hermes",))}
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn("alpha is encrypted and its apps are reconciled", body)
        self.assertIn("persona alpha: copy verified", body)
        self.assertNotIn(HOSTILE, body)
        self.assertIn("Open alpha", body)  # the app links, to check it works
        self.assertIn("Back to Encryption", body)
        self.job("failed", steps("encrypt", "failed", ["boom"]), op="encrypt_persona", name="alpha",
                 message="A step failed.")
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn("a rerun repeats the checks and resumes", body)
        # Removing the plaintext copy says what it was.
        self.agent.requests.clear()
        self.job("succeeded", steps("remove_plaintext", "succeeded", ["persona alpha: plaintext copy removed"]),
                 op="remove_persona_plaintext", name="alpha", message="Completed.")
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn("not a guarantee", body)
        self.assertIn("Back to Encryption", body)
        self.assertNotIn("status", [r["op"] for r in self.agent.requests])
        self.job("succeeded", steps("marker", "succeeded", []), op="enable_persona_encryption", name=None,
                 message="Completed.")
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn("Encryption is on for new personas.", body)
        self.assertIn("Create the encryption marker", body)
        self.assertNotIn("status", [r["op"] for r in self.agent.requests])

    def test_encryption_pages_render_without_an_agent(self):
        view = web.encryption_view({"host": {"cryptography": True, "boot_units": True, "filesystem": True,
                                              "device_key": True, "marker": "absent"}, "ready": True, "personas": []})
        page = web.render_encryption(DOMAIN, view, TOKEN)
        self.assertIn("Host readiness", page)
        self.assertIsNone(web.encryption_view("x"))
        self.assertIn("Encryption state unavailable", web.render_encryption(DOMAIN, None, TOKEN))

    # delete and secure delete (#410) ------------------------------------------

    def delete_job(self, state="succeeded", name="test", message="Completed."):
        self.agent.replies["job"] = {"ok": True, "result": {
            "id": JOB, "op": "delete_persona", "persona": name, "state": state, "created": "2026-12-21T10:00:00Z",
            "finished": "2026-12-21T10:01:00Z", "message": message,
            "steps": [{"name": "delete", "state": "succeeded" if state == "succeeded" else "failed",
                       "output": ["persona-delete: deleted"]}]}}

    def test_persona_pages_offer_delete_beside_archive_and_disable(self):
        self.bulk_agent()
        _, _, body = self.get("/persona?name=one")  # disabled
        self.assertIn('href="/delete?persona=one">Delete persona</a>', body)
        self.assertIn('href="/archive?persona=one">Archive persona</a>', body)
        _, _, body = self.get("/persona?name=live")  # enabled
        self.assertIn('href="/delete?persona=live">Delete persona</a>', body)
        self.assertEqual(self.writes(), [])

    def test_delete_confirmation_states_the_caveats_and_changes_nothing(self):
        self.bulk_agent()
        self.agent.replies["status"] = {"ok": True, "result": persona("one", apps=())}
        status, headers, body = self.get("/delete?persona=one", headers={"Cookie": f"__Host-haven_admin_csrf={TOKEN}"})
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        self.assertIn("Delete one permanently?", body)
        self.assertIn('action="/delete"', body)
        self.assertNotIn('name="mode"', body)  # no mode choice (#505)
        self.assertNotIn("Secure delete", body)
        self.assertIn('name="typed"', body)
        self.assertIn("cannot be undone from the Pi", body)
        self.assertIn("backups still hold this data", body)
        self.assertIn("only crypto-erase is a guarantee", body)
        # The encryption state is unknown here, so both effects are stated.
        self.assertIn("An encrypted persona or archive is crypto-erased", body)
        self.assertNotIn("is running", body)
        self.assertEqual(self.writes(), [])
        self.agent.replies["status"] = {"ok": True, "result": persona("live")}
        _, _, body = self.get("/delete?persona=live")
        self.assertIn("This persona is running.", body)
        self.assertIn("If that fails, nothing is deleted.", body)
        self.assertEqual(self.writes(), [])

    def test_delete_confirmation_states_the_effect_for_the_encryption_state(self):
        # #505: every delete is a secure delete; the page says which kind for this persona.
        self.bulk_agent()
        self.agent.replies["encryption_status"] = {"ok": True, "result": {
            "ready": True, "host": {"cryptography": True, "boot_units": True, "filesystem": True,
                                    "device_key": True, "marker": "present"},
            "personas": [self.enc("one", "encrypted"), self.enc("two", "unencrypted"), self.enc("live", "locked")]}}
        self.agent.replies["status"] = {"ok": True, "result": persona("one", apps=())}
        _, _, body = self.get("/delete?persona=one")
        self.assertIn("It is encrypted, so its key is destroyed first (crypto-erase)", body)
        self.assertNotIn("every file is overwritten once", body)
        self.agent.replies["status"] = {"ok": True, "result": persona("two", apps=())}
        _, _, body = self.get("/delete?persona=two")
        self.assertIn("It is not encrypted, so every file is overwritten once", body)
        self.assertNotIn("crypto-erase) and", body)
        self.agent.replies["status"] = {"ok": True, "result": persona("live", apps=())}
        _, _, body = self.get("/delete?persona=live")  # locked: say both
        self.assertIn("An encrypted persona or archive is crypto-erased", body)
        self.assertNotIn('name="mode"', body)
        self.assertEqual(self.writes(), [])

    def test_delete_confirmation_refuses_bad_names(self):
        self.bulk_agent()
        for query in ("", "persona=", "persona=../one", "persona=hermes", "persona=canvas", "persona=ONE",
                      f"persona={urllib.parse.quote(HOSTILE)}"):
            with self.subTest(query=query):
                status, _, body = self.get(f"/delete?{query}")
                self.assertEqual(status, 400)
                self.assertNotIn('action="/delete"', body)
                self.assertNotIn("<script>alert", body)
        self.assertEqual(self.writes(), [])

    def test_delete_post_sends_one_validated_request(self):
        self.bulk_agent()
        status, headers, _ = self.post("/delete", [("persona", "live"), ("confirm", "yes"), ("typed", "live")])
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual(self.writes()[-1], {"op": "delete_persona", "persona": "live", "confirm": "live",
                                             "client": "192.0.2.7"})
        self.assertNotIn("reauth_until", self.writes()[-1])

    def test_delete_post_refuses_a_wrong_name_mode_or_field_before_the_agent(self):
        self.bulk_agent()
        good = [("persona", "live"), ("confirm", "yes"), ("typed", "live")]
        cases = {
            "mistyped": [("persona", "live"), ("confirm", "yes"), ("typed", "liv")],
            "case": [("persona", "live"), ("confirm", "yes"), ("typed", "Live")],
            "empty typed": [("persona", "live"), ("confirm", "yes"), ("typed", "")],
            "other persona's name": [("persona", "live"), ("confirm", "yes"), ("typed", "one")],
            "no typed": [("persona", "live"), ("confirm", "yes")],
            "no confirm": [("persona", "live"), ("typed", "live")],
            "confirm no": [("persona", "live"), ("confirm", "no"), ("typed", "live")],
            # No mode exists (#505): any mode, even the old "delete", is an unexpected field.
            "old plain mode": good + [("mode", "delete")],
            "secure mode": good + [("mode", "secure")],
            "bad mode": good + [("mode", "rm -rf")],
            "empty mode": good + [("mode", "")],
            "path": [("persona", "../live"), ("confirm", "yes"), ("typed", "../live")],
            "reserved": [("persona", "hermes"), ("confirm", "yes"), ("typed", "hermes")],
            "canvas": [("persona", "canvas"), ("confirm", "yes"), ("typed", "canvas")],
            "hostile": [("persona", HOSTILE), ("confirm", "yes"), ("typed", HOSTILE)],
            "extra field": good + [("secure", "true")],
            "archive field": good + [("archive", "live-20261219T120000Z")],
        }
        for name, fields in cases.items():
            status, _, body = self.post("/delete", fields)
            self.assertEqual(status, 400, name)
            self.assertNotIn("<script>alert", body, name)
            self.assertNotIn("'liv'", body)
        self.assertEqual(self.writes(), [])

    def test_delete_posts_refuse_cross_origin_and_csrf_before_the_agent(self):
        self.bulk_agent()
        self.archives_agent(self.listed())
        forms = {"/delete": [("persona", "live"), ("confirm", "yes"), ("typed", "live")],
                 "/delete-archive": [("archive", self.RESTORE_NAME), ("confirm", "yes"), ("typed", self.RESTORE_NAME)],
                 "/bulk-delete": self.bulk_fields()}
        for path, fields in forms.items():
            for kwargs in (dict(origin=None), dict(origin="https://live-files.example.test"), dict(origin="null"),
                           dict(token="u" * 43), dict(token=None), dict(cookie=""),
                           dict(extra={"Sec-Fetch-Site": "cross-site"})):
                self.assertEqual(self.post(path, fields, **kwargs)[0], 403, (path, kwargs))
        self.assertEqual(self.agent.requests, [])
        for path in forms:  # a GET never changes anything
            self.assertEqual(self.get(path.replace("/bulk-delete", "/bulk?action=delete&persona=one"))[0] in (200, 400), True)
        self.assertEqual(self.writes(), [])

    def test_delete_archive_confirmation_and_post(self):
        self.archives_agent(self.listed(), self.listed("work-20261101T010203Z", "work", encrypted=False))
        status, headers, body = self.get(f"/delete-archive?archive={self.RESTORE_NAME}")
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        self.assertIn(f"Delete the archive {self.RESTORE_NAME} permanently?", body)
        self.assertIn("It is encrypted, so its key is destroyed first (crypto-erase)", body)
        self.assertNotIn('name="mode"', body)
        self.assertIn('action="/delete-archive"', body)
        self.assertIn("cannot be undone from the Pi", body)
        _, _, body = self.get("/delete-archive?archive=work-20261101T010203Z")
        self.assertIn("every file is overwritten once, the tree is removed, and the filesystem is trimmed", body)
        self.assertNotIn('name="mode"', body)
        self.assertEqual(self.writes(), [])
        self.agent.replies["delete_persona"] = {"ok": True, "result": {"job": JOB}}
        status, headers, _ = self.post("/delete-archive", [("archive", self.RESTORE_NAME), ("confirm", "yes"),
                                                           ("typed", self.RESTORE_NAME)])
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual(self.writes()[-1], {"op": "delete_persona", "archive": self.RESTORE_NAME,
                                             "confirm_archive": self.RESTORE_NAME, "client": "192.0.2.7"})
        # A mode is refused before the agent, whatever its value.
        for mode in ("delete", "secure", ""):
            self.agent.requests.clear()
            status, _, _ = self.post("/delete-archive", [("archive", self.RESTORE_NAME), ("confirm", "yes"),
                                                         ("typed", self.RESTORE_NAME), ("mode", mode)])
            self.assertEqual((status, self.writes()), (400, []), mode)

    def test_delete_archive_refuses_unknown_names_and_wrong_typed_names(self):
        self.archives_agent(self.listed())
        for query in ("archive=ghost-20261219T120000Z", "archive=../test-20261219T120000Z", "archive=", "",
                      "archive=hermes-20261219T120000Z", "archive=a&archive=b", f"archive={urllib.parse.quote(HOSTILE)}"):
            with self.subTest(query=query):
                status, _, body = self.get(f"/delete-archive?{query}")
                self.assertEqual(status, 400)
                self.assertNotIn('action="/delete-archive"', body)
                self.assertNotIn(HOSTILE, body)
        name = self.RESTORE_NAME
        for typed in ("", "test", name.upper(), name + " ", "other-20261219T120000Z"):
            status, _, _ = self.post("/delete-archive", [("archive", name), ("confirm", "yes"), ("typed", typed)])
            self.assertEqual(status, 400, typed)
        for archive in ("../" + name, name + "/x", "hermes-20261219T120000Z", "canvas-20261219T120000Z"):
            status, _, _ = self.post("/delete-archive", [("archive", archive), ("confirm", "yes"),
                                                         ("typed", archive)])
            self.assertEqual(status, 400, archive)
        self.assertEqual(self.writes(), [])

    def test_bulk_delete_page_and_post(self):
        self.bulk_agent()
        status, headers, body = self.get("/bulk?action=delete&persona=one&persona=live&persona=ghost")
        self.assertEqual(status, 200)
        self.assertTrue(headers["cookies"])
        self.assertIn('action="/bulk-delete"', body)
        for name in ("one", "live"):
            self.assertIn(f'name="typed.{name}"', body)
        self.assertEqual(body.count('name="typed.'), 2)
        self.assertIn("ghost was not found, so it was left out.", body)
        self.assertIn("Running personas are stopped first</strong> (live)", body)
        self.assertNotIn('name="mode"', body)
        self.assertIn("Delete 2 personas permanently?", body)
        self.assertEqual(self.writes(), [])
        fields = self.bulk_fields(["one", "live"])
        status, headers, _ = self.post("/bulk-delete", fields)
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual(self.writes(), [{"op": "delete_persona", "personas": ["one", "live"],
                                          "confirms": ["one", "live"], "client": "192.0.2.7"}])

    def test_bulk_delete_one_mistyped_name_refuses_the_whole_batch(self):
        self.bulk_agent()
        fields = self.bulk_fields(typed=[("typed.one", "one"), ("typed.two", "twp")])
        status, _, body = self.post("/bulk-delete", fields)
        self.assertEqual(status, 400)
        self.assertIn("nothing was deleted", body)
        self.assertIn("Check: two.", body)
        self.assertNotIn("twp", body)
        # No mode exists (#505): any mode field is an unexpected field and refused.
        for extra in ([("mode", "")], [("mode", "shred")], [("mode", "delete")], [("mode", "secure")],
                      [("mode", "delete"), ("mode", "secure")]):
            self.assertEqual(self.post("/bulk-delete", self.bulk_fields(extra=extra))[0], 400, extra)
        self.assertEqual(self.post("/bulk-delete", self.bulk_fields(["one", "one"], typed=[("typed.one", "one")]))[0], 400)
        self.assertEqual(self.post("/bulk-delete", self.bulk_fields(["../one"], typed=[("typed.../one", "../one")]))[0], 400)
        self.assertEqual(self.writes(), [])

    # "Also remove from backups" (#508) ---------------------------------------------

    def delete_pages(self):
        """The four delete confirmation pages, each as (name, body)."""
        self.bulk_agent()
        self.agent.replies["status"] = {"ok": True, "result": persona("one", apps=())}
        pages = {"persona": self.get("/delete?persona=one")[2],
                 "bulk personas": self.get("/bulk?action=delete&persona=one&persona=live")[2]}
        self.archives_agent(self.listed())
        pages["archive"] = self.get(f"/delete-archive?archive={self.RESTORE_NAME}")[2]
        self.bulk_archives_agent()
        pages["bulk archives"] = self.get(f"/archives-bulk?action=delete&archive={self.A1}&archive={self.A2}")[2]
        return pages

    def test_every_delete_form_has_an_unchecked_remove_from_backups_box(self):
        for name, body in self.delete_pages().items():
            with self.subTest(page=name):
                self.assertEqual(body.count('name="remove_from_backups"'), 1)
                box = re.search(r'<input type="checkbox" name="remove_from_backups"[^>]*>', body).group(0)
                self.assertNotIn("checked", box)
                self.assertIn('value="yes"', box)
                self.assertIn("Also remove from backups", body)
                self.assertIn("slow on a Pi", body)
                self.assertIn("Object Lock", body)
                self.assertIn("about six months", body)
                self.assertIn("backups still hold this data", body)  # the caveat for leaving it unticked
                form = body[body.index("<form"):]
                self.assertLess(form.index("remove_from_backups"), form.index('type="submit"'))
        # The archive and disable confirmations are not deletes and have no such box.
        self.bulk_agent()
        self.assertNotIn("remove_from_backups", self.get("/bulk?action=archive&persona=one")[2])
        self.assertNotIn("remove_from_backups", self.get("/bulk?action=disable&persona=live")[2])
        self.assertEqual(self.writes(), [])

    def test_a_ticked_box_sends_the_flag_and_an_unticked_one_sends_nothing(self):
        self.bulk_agent()
        self.archives_agent(self.listed())
        single = [("persona", "live"), ("confirm", "yes"), ("typed", "live")]
        archive = [("archive", self.RESTORE_NAME), ("confirm", "yes"), ("typed", self.RESTORE_NAME)]
        self.bulk_archives_agent()
        forms = {"/delete": single, "/delete-archive": archive, "/bulk-delete": self.bulk_fields(["one", "live"]),
                 "/bulk-delete-archives": self.archive_fields()}
        for path, fields in forms.items():
            with self.subTest(path=path):
                before = len(self.writes())
                self.assertEqual(self.post(path, fields)[0], 303)
                self.assertNotIn("remove_from_backups", self.writes()[before])
                self.assertEqual(self.post(path, fields + [("remove_from_backups", "yes")])[0], 303)
                self.assertIs(self.writes()[before + 1]["remove_from_backups"], True)
                self.assertEqual({k: v for k, v in self.writes()[before + 1].items() if k != "remove_from_backups"},
                                 self.writes()[before])

    def test_the_box_accepts_only_yes_once_and_only_on_delete_forms(self):
        self.bulk_agent()
        self.bulk_archives_agent()
        single = [("persona", "live"), ("confirm", "yes"), ("typed", "live")]
        for value in ("on", "true", "1", "", "no", "YES", "yes ", HOSTILE):
            for path, fields in (("/delete", single), ("/bulk-delete", self.bulk_fields(["one"]))):
                with self.subTest(value=value, path=path):
                    status, _, body = self.post(path, fields + [("remove_from_backups", value)])
                    self.assertEqual(status, 400)
                    self.assertNotIn("<script>alert", body)
        for path, fields in (("/delete", single), ("/bulk-delete", self.bulk_fields(["one"]))):
            self.assertEqual(self.post(path, fields + [("remove_from_backups", "yes"), ("remove_from_backups", "yes")])[0], 400)
        # Not a field of any other form.
        for path, fields in (("/disable", [("persona", "live"), ("confirm", "yes")]),
                             ("/bulk-disable", self.bulk_fields(["live"], typed=[])),
                             ("/bulk-archive", self.bulk_fields(["one"])),
                             ("/archive", [("persona", "one"), ("confirm", "yes"), ("typed", "one")]),
                             ("/bulk-restore", [("archive", self.A1), ("confirm", "yes")])):
            self.assertEqual(self.post(path, fields + [("remove_from_backups", "yes")])[0], 400, path)
        self.assertEqual(self.writes(), [])

    def test_the_job_page_shows_each_backup_result_apart_from_the_delete(self):
        self.delete_job("succeeded")
        states = [("removed", "rewrite_and_prune_ok"), ("blocked", "delete_denied_rewrite"), ("busy", "nightly_backup_active"),
                  ("failed", "rewrite_failed"), ("skipped", "delete_failed")]
        names = ["alpha", "bravo", "charlie", "delta", "echo"]
        self.agent.replies["job"]["result"]["backup"] = [{"persona": n, "state": s, "reason": r} for n, (s, r) in zip(names, states)]
        status, _, body = self.get(f"/job?id={JOB}")
        self.assertEqual(status, 200)
        self.assertIn('<span class="badge ok">succeeded</span>', body)  # the delete is a success whatever the backups did
        self.assertIn("Deleted. Nothing is left on the Pi to rehydrate.", body)
        for text in ("Removed from backups", "Blocked by Object Lock", "stays in the bucket until its lock expires",
                     "Not run: a backup or another removal was busy", "Failed", "Not requested"):
            self.assertIn(text, body)
        self.assertEqual(body.count(f'href="{web.ARCHIVE_GUIDE}"'), 3)  # blocked, busy and failed link the guide
        self.assertIn("<code>delete_denied_rewrite</code>", body)
        self.assertNotIn("<code>rewrite_and_prune_ok</code>", body)
        self.assertIn("only crypto-erase is a guarantee", body)
        self.assertNotIn("backups still hold this data", body)  # replaced by the per-persona result
        # Without the box the standing caveat stays.
        del self.agent.replies["job"]["result"]["backup"]
        self.assertIn("backups still hold this data", self.get(f"/job?id={JOB}")[2])

    def test_the_job_page_refreshes_while_the_backup_runs_and_checks_what_the_agent_sent(self):
        self.delete_job("running")
        self.agent.replies["job"]["result"]["backup"] = [
            {"persona": "alpha", "state": "running", "reason": ""},
            {"persona": "../x", "state": "removed", "reason": ""},
            {"persona": "bravo", "state": "<script>alert(1)</script>", "reason": ""},
            {"persona": "charlie", "state": "failed", "reason": "<script>alert(2)</script>"},
            "junk", {"persona": 7, "state": "removed"}]
        status, _, body = self.get(f"/job?id={JOB}")
        self.assertEqual(status, 200)
        self.assertIn('http-equiv="refresh"', body)
        self.assertIn("Running (slow on a Pi)", body)
        self.assertIn("<th scope=\"row\">alpha</th>", body)
        self.assertIn("<th scope=\"row\">charlie</th>", body)
        for bad in ("../x", "bravo", "<script>alert"):
            self.assertNotIn(bad, body)

    def test_delete_job_pages_show_the_caveats_and_offer_no_app_links(self):
        for state in ("succeeded", "failed"):
            self.delete_job(state)
            status, _, body = self.get(f"/job?id={JOB}")
            self.assertEqual(status, 200)
            self.assertIn("backups still hold this data", body)
            self.assertIn("only crypto-erase is a guarantee", body)
            self.assertIn('href="/personas"', body)
            self.assertNotIn("Open test", body)
        self.assertNotIn("status", [r["op"] for r in self.agent.requests])
        self.delete_job("succeeded")
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn("Deleted. Nothing is left on the Pi to rehydrate.", body)
        self.assertIn("Archive if needed, then delete", body)

    # bulk disable and archive (#478) ----------------------------------------

    def bulk_agent(self):
        self.personas(persona("one", apps=()), persona("two", apps=()), persona("live"), persona("three", apps=()))
        self.agent.replies["disable_persona"] = {"ok": True, "result": {"job": JOB}}
        self.agent.replies["archive_persona"] = {"ok": True, "result": {"job": JOB}}
        self.agent.replies["delete_persona"] = {"ok": True, "result": {"job": JOB}}

    def bulk_fields(self, names=("one", "two"), typed=None, extra=()):
        fields = [("persona", n) for n in names] + [("confirm", "yes")]
        fields += [(f"typed.{n}", n) for n in names] if typed is None else typed
        return fields + list(extra)

    def test_table_is_a_plain_get_form_with_checkboxes_and_a_delete_button(self):
        self.bulk_agent()
        self.personas(persona("one", apps=()), {"persona": "broken", "error": "unreadable"})
        status, _, body = self.get("/personas")
        self.assertEqual(status, 200)
        self.assertIn('<form method="get" action="/bulk" data-bulk>', body)
        self.assertIn('<input type="checkbox" name="persona" value="one" aria-label="Select one">', body)
        self.assertEqual(body.count('name="persona"'), 1)  # the error row has no checkbox
        self.assertIn("data-select-all hidden", body)
        self.assertIn('<button type="submit" name="action" value="disable">Disable</button>', body)
        self.assertIn('<button type="submit" name="action" value="archive">Archive</button>', body)
        self.assertIn('<button type="submit" name="action" value="delete">Delete</button>', body)
        self.assertNotIn("Coming with #410", body)
        # No persona has a checkbox when none is valid, and so there is no form.
        self.personas({"persona": "broken", "error": "unreadable"})
        _, _, body = self.get("/personas")
        self.assertNotIn("data-bulk", body)

    def test_bulk_page_lists_the_selection_and_drops_what_does_not_apply(self):
        self.bulk_agent()
        status, headers, body = self.get("/bulk?action=archive&persona=one&persona=live&persona=ghost&persona=two")
        self.assertEqual(status, 200)
        self.assertTrue(headers["cookies"])
        for name in ("one", "two"):
            self.assertIn(f'name="typed.{name}"', body)
            self.assertIn(f'<input type="hidden" name="persona" value="{name}">', body)
        self.assertEqual(body.count('name="typed.'), 3)
        self.assertNotIn("disable it first", body)
        self.assertIn('name="typed.live"', body)
        self.assertIn("Running personas are stopped first</strong> (live)", body)
        self.assertIn("ghost was not found, so it was left out.", body)
        self.assertIn('action="/bulk-archive"', body)
        self.assertIn("Archive 3 personas", body)
        self.assertIn("about six months", body)
        self.assertNotIn("password", body.lower().replace("passwords", ""))
        self.assertEqual(self.writes(), [])
        status, _, body = self.get("/bulk?action=disable&persona=one&persona=live&persona=two")
        self.assertEqual(status, 200)
        self.assertIn("one is already disabled, so it was left out.", body)
        self.assertIn('action="/bulk-disable"', body)
        self.assertIn("Disable 1 persona?", body)
        self.assertNotIn("typed.", body)  # no typed name for disable
        self.assertEqual(self.writes(), [])

    def test_bulk_page_refuses_hostile_empty_duplicate_and_oversize_selections(self):
        self.bulk_agent()
        many = "&".join(f"persona=p{i}" for i in range(21))
        exactly = "&".join(f"persona=p{i}" for i in range(20))
        for query in ("", "action=archive", "action=archive&persona=", "action=archive&persona=one&persona=one",
                      f"action=archive&persona={urllib.parse.quote(HOSTILE)}", "action=archive&persona=../one",
                      "action=archive&persona=hermes", "action=archive&persona=ONE", "action=archive&persona=one%0a",
                      "action=nuke&persona=one", "action=delete&persona=../one", "action=delete", "action=delete&persona=one&persona=one",
                      "action=Delete&persona=one", "action=archive&action=disable&persona=one",
                      "persona=one", "action=archive&persona=one&extra=1", f"action=archive&{many}",
                      f"action=archive&{many}&{many}"):
            status, _, body = self.get(f"/bulk?{query}")
            self.assertEqual(status, 400, query)
            self.assertIn('role="alert"', body, query)
            self.assertNotIn("<script>alert", body)
            self.assertNotIn("typed.", body)
        # Exactly the cap is accepted as far as the console goes; unknown names are then dropped.
        status, _, body = self.get(f"/bulk?action=archive&{exactly}")
        self.assertEqual(status, 400)
        self.assertIn("was not found", body)
        self.assertEqual(self.writes(), [])

    def test_bulk_archive_sends_one_validated_request(self):
        self.bulk_agent()
        status, headers, _ = self.post("/bulk-archive", self.bulk_fields())
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual(self.writes(), [{"op": "archive_persona", "personas": ["one", "two"],
                                          "confirms": ["one", "two"], "client": "192.0.2.7"}])
        # No re-entry window is asked of the console or passed on (#492).
        self.assertNotIn("reauth_until", self.writes()[0])
        status, headers, _ = self.post("/bulk-archive", self.bulk_fields(["one"]), extra={"X-Haven-Reauth-Until": None})
        self.assertEqual(status, 303)

    def test_bulk_archive_refuses_a_wrong_typed_name_before_the_agent(self):
        self.bulk_agent()
        fields = self.bulk_fields(typed=[("typed.one", "one"), ("typed.two", "twp")])
        status, _, body = self.post("/bulk-archive", fields)
        self.assertEqual(status, 400)
        self.assertEqual(self.writes(), [])
        self.assertIn("Check: two.", body)
        self.assertIn('aria-invalid="true"', body)
        self.assertEqual(body.count('aria-invalid="true"'), 1)
        self.assertNotIn("twp", body)  # the typed text is never echoed
        for typed in ([("typed.one", "one")],                                   # a missing field
                      [("typed.one", "one"), ("typed.two", "")],
                      [("typed.one", "one"), ("typed.two", "Two")],
                      [("typed.one", "two"), ("typed.two", "one")],             # swapped
                      [("typed.one", "one"), ("typed.two", "two"), ("typed.two", "two")],
                      [("typed.one", "one"), ("typed.two", HOSTILE)],
                      [("typed", "one"), ("typed", "two")],                     # the single form's field
                      []):
            status, _, body = self.post("/bulk-archive", self.bulk_fields(typed=typed))
            self.assertEqual(status, 400, typed)
            self.assertNotIn("<script>alert", body)
        self.assertEqual(self.writes(), [])

    def test_bulk_posts_refuse_hostile_duplicate_empty_oversize_and_extra_fields(self):
        self.bulk_agent()
        many = [f"p{i}" for i in range(21)]
        cap = [f"p{i}" for i in range(20)]
        bad = [
            ("empty", self.bulk_fields([], typed=[])),
            ("duplicate", self.bulk_fields(["one", "one"], typed=[("typed.one", "one")])),
            ("oversize", self.bulk_fields(many)),
            ("path", self.bulk_fields(["../one"], typed=[("typed.../one", "../one")])),
            ("reserved", self.bulk_fields(["hermes"])),
            ("hostile", self.bulk_fields([HOSTILE], typed=[(f"typed.{HOSTILE}", HOSTILE)])),
            ("no confirm", [("persona", "one"), ("typed.one", "one")]),
            ("confirm no", [("persona", "one"), ("confirm", "no"), ("typed.one", "one")]),
            ("extra field", self.bulk_fields(extra=[("secure", "yes")])),
            ("extra typed", self.bulk_fields(extra=[("typed.three", "three")])),
            ("apps", self.bulk_fields(extra=[("apps", "files")])),
            ("repeated confirm", self.bulk_fields(extra=[("confirm", "yes")])),
        ]
        for name, fields in bad:
            for path in ("/bulk-archive", "/bulk-disable"):
                status, _, body = self.post(path, fields)
                self.assertEqual(status, 400, (name, path))
                self.assertNotIn("<script>alert", body, name)
        self.assertEqual(self.writes(), [])
        # The cap itself passes through to the agent.
        status, _, _ = self.post("/bulk-disable", self.bulk_fields(cap, typed=[]))
        self.assertEqual(status, 303)
        self.assertEqual(self.writes()[-1]["personas"], cap)

    def test_bulk_disable_sends_one_request_with_no_typed_names(self):
        self.bulk_agent()
        status, headers, _ = self.post("/bulk-disable", [("persona", "live"), ("persona", "one"), ("confirm", "yes")])
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual(self.writes(), [{"op": "disable_persona", "personas": ["live", "one"], "client": "192.0.2.7"}])
        # A typed field is not part of the disable form.
        status, _, _ = self.post("/bulk-disable", [("persona", "live"), ("confirm", "yes"), ("typed.live", "live")])
        self.assertEqual(status, 400)
        self.assertEqual(len(self.writes()), 1)

    def test_bulk_posts_refuse_cross_origin_and_csrf_before_the_agent(self):
        self.bulk_agent()
        cases = {
            "no origin": dict(origin=None), "null origin": dict(origin="null"),
            "persona app origin": dict(origin="https://one-files.example.test"),
            "http origin": dict(origin="http://admin.example.test"),
            "suffix origin": dict(origin="https://admin.example.test.evil.test"),
            "cross-site fetch": dict(extra={"Sec-Fetch-Site": "cross-site"}),
            "no token": dict(token=None), "no cookie": dict(cookie=""), "wrong token": dict(token="u" * 43),
        }
        for path in ("/bulk-archive", "/bulk-disable"):
            for name, kwargs in cases.items():
                status, _, body = self.post(path, self.bulk_fields(), **kwargs)
                self.assertEqual(status, 403, (path, name))
                self.assertIn("Refused", body)
        status, _, _ = self.post("/bulk-archive", self.bulk_fields(extra=[("csrf", TOKEN)]))
        self.assertEqual(status, 403)
        # A GET never changes anything, and the old single paths do not accept a list.
        self.get("/bulk-archive")
        self.assertEqual(self.agent.requests, [])

    def test_bulk_agent_refusal_is_shown_not_followed(self):
        self.bulk_agent()
        self.agent.replies["archive_persona"] = {"ok": False, "error": "conflict",
                                                 "message": "That persona is enabled. Disable it before archiving it."}
        status, headers, body = self.post("/bulk-archive", self.bulk_fields())
        self.assertEqual(status, 409)
        self.assertNotIn("Location", headers)
        self.assertIn("Disable it before archiving it.", body)
        self.agent.replies["archive_persona"] = {"ok": True, "result": {"job": "nope"}}
        status, _, _ = self.post("/bulk-archive", self.bulk_fields())
        self.assertEqual(status, 502)

    def bulk_job(self, op, states, message):
        steps = []
        for name, state in states:
            steps.append({"name": f"{name}/{'archive' if op == 'archive_persona' else 'provision'}", "state": state, "output": []})
        self.agent.replies["job"] = {"ok": True, "result": {
            "id": JOB, "op": op, "persona": None, "personas": [n for n, _ in states], "state": "failed" if "failed" in
            [s for _, s in states] else "succeeded", "created": "2026-12-20T10:00:00Z", "finished": "2026-12-20T10:01:00Z",
            "message": message, "steps": steps,
            "results": [{"persona": n, "state": s} for n, s in states]}}

    def test_bulk_job_page_shows_each_persona_result(self):
        self.bulk_job("archive_persona", [("one", "succeeded"), ("two", "failed"), ("three", "succeeded")],
                      "2 of 3 personas completed.")
        status, _, body = self.get(f"/job?id={JOB}")
        self.assertEqual(status, 200)
        self.assertIn('<th scope="row">one</th><td data-label="Result"><span class="badge ok">succeeded</span>', body)
        self.assertIn('<th scope="row">two</th><td data-label="Result"><span class="badge bad">failed</span>', body)
        self.assertIn("two: Remove containers, route and network", body)
        self.assertIn("2 of 3 personas completed.", body)
        self.assertIn("No persona data was deleted", body)
        self.assertNotIn("status", [r.get("op") for r in self.agent.requests])  # no per-persona status fetch
        self.bulk_job("disable_persona", [("one", "succeeded"), ("two", "succeeded")], "Completed.")
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn("Each disabled persona keeps its data", body)

    def test_bulk_job_page_escapes_hostile_results(self):
        self.bulk_job("archive_persona", [(HOSTILE, "<b>x</b>")], "x")
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertNotIn("<script>alert", body)
        self.assertNotIn("<b>x</b>", body)

    def test_bulk_pages_have_no_inline_script_or_style(self):
        self.bulk_agent()
        self.bulk_job("archive_persona", [("one", "succeeded")], "Completed.")
        for path in ("/personas", "/bulk?action=archive&persona=one&persona=two", "/bulk?action=disable&persona=live",
                     "/bulk?action=archive&persona=live", "/bulk?action=archive", f"/job?id={JOB}"):
            _, _, body = self.get(path)
            lowered = body.lower()
            self.assertNotIn("<style", lowered, path)
            self.assertNotRegex(lowered, r"<script(?![^>]*\bsrc=)", path)
            self.assertNotRegex(lowered, r"\sstyle\s*=", path)
            self.assertNotRegex(lowered, r"\son[a-z]+\s*=", path)
        status, headers, _ = self.get("/personas")
        self.assertIn("script-src 'self'; style-src 'self'", headers["Content-Security-Policy"])
        script = (HERE / "static" / "console.js").read_text()
        self.assertIn("form[data-bulk]", script)
        self.assertNotIn("innerHTML", script)

    # bulk rehydrate and delete of archives (#506) --------------------------------

    A1, A2, A3 = "one-20261219T120000Z", "two-20261219T120000Z", "three-20261219T120000Z"

    def bulk_archives_agent(self, personas=()):
        self.archives_agent(self.listed(self.A1, "one"), self.listed(self.A2, "two", encrypted=False),
                            self.listed(self.A3, "three"), self.listed("one-20261220T120000Z", "one"),
                            personas=personas)
        self.agent.replies["delete_persona"] = {"ok": True, "result": {"job": JOB}}

    def archive_fields(self, names=None, typed=None, extra=()):
        names = names or [self.A1, self.A2]
        fields = [("archive", n) for n in names] + [("confirm", "yes")]
        fields += [(f"typed.{n}", n) for n in names] if typed is None else typed
        return fields + list(extra)

    def test_archives_page_is_a_plain_get_form_with_a_checkbox_per_row(self):
        self.bulk_archives_agent()
        _, _, body = self.get("/archives")
        self.assertIn('<form method="get" action="/archives-bulk" data-bulk>', body)
        self.assertIn(f'<input type="checkbox" name="archive" value="{self.A1}" aria-label="Select {self.A1}">', body)
        self.assertEqual(body.count('name="archive"'), 4)
        self.assertIn("data-select-all hidden", body)
        self.assertIn('<button type="submit" name="action" value="rehydrate">Rehydrate</button>', body)
        self.assertIn('<button type="submit" name="action" value="delete">Delete permanently</button>', body)
        self.assertIn(f'href="/restore?archive={self.A1}"', body)  # the single-row actions stay
        self.assertIn(f'href="/delete-archive?archive={self.A1}">Delete permanently</a>', body)
        self.assertEqual(self.writes(), [])

    def test_bulk_rehydrate_page_lists_and_leaves_out_with_a_reason(self):
        self.bulk_archives_agent(personas=[persona("three", apps=())])
        query = f"action=rehydrate&archive={self.A1}&archive={self.A2}&archive={self.A3}&archive=ghost-20261219T120000Z"
        status, headers, body = self.get(f"/archives-bulk?{query}")
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        self.assertTrue(headers["cookies"])
        self.assertIn("Rehydrate 2 archives?", body.replace(self.A3, ""))  # one and two
        self.assertIn('action="/bulk-restore"', body)
        self.assertIn(f"{self.A3}: a persona named three already exists, so it was left out.", body)
        self.assertIn("ghost-20261219T120000Z was not found, so it was left out.", body)
        self.assertEqual(body.count('name="archive"'), 2)
        self.assertNotIn('name="typed.', body)  # restore deletes nothing: no typed name
        self.assertIn("Nothing is deleted", body)
        self.assertEqual(self.writes(), [])
        # Two selected archives of one persona are both listed with the reason and left out.
        status, _, body = self.get(f"/archives-bulk?action=rehydrate&archive={self.A1}&archive=one-20261220T120000Z"
                                   f"&archive={self.A2}")
        self.assertEqual(status, 200)
        self.assertIn("2 archives of one are selected and only one can come back", body)
        self.assertEqual(body.count('name="archive"'), 1)
        self.assertIn(f'value="{self.A2}"', body)
        # Nothing eligible: a refusal page with no form.
        status, _, body = self.get(f"/archives-bulk?action=rehydrate&archive={self.A3}")
        self.assertEqual(status, 400)
        self.assertNotIn('action="/bulk-restore"', body)
        self.assertIn("No selected archive can take this action.", body)

    def test_bulk_rehydrate_post_sends_one_validated_request(self):
        self.bulk_archives_agent()
        fields = [("archive", self.A1), ("archive", self.A2), ("confirm", "yes")]
        status, headers, _ = self.post("/bulk-restore", fields)
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual(self.writes(), [{"op": "restore_persona", "archives": [self.A1, self.A2], "client": "192.0.2.7"}])

    def test_bulk_delete_archives_page_and_post(self):
        self.bulk_archives_agent()
        status, headers, body = self.get(f"/archives-bulk?action=delete&archive={self.A1}&archive={self.A2}")
        self.assertEqual(status, 200)
        self.assertTrue(headers["cookies"])
        self.assertIn("Delete 2 archives permanently?", body)
        self.assertIn('action="/bulk-delete-archives"', body)
        for name in (self.A1, self.A2):
            self.assertIn(f'name="typed.{name}"', body)
        self.assertEqual(body.count('name="typed.'), 2)
        self.assertIn("encrypted, so it is crypto-erased", body)
        self.assertIn("not encrypted, so it is overwritten and removed", body)
        self.assertIn("cannot be undone from the Pi", body)
        self.assertIn("only crypto-erase is a guarantee", body)
        self.assertNotIn('name="mode"', body)
        self.assertEqual(self.writes(), [])
        status, headers, _ = self.post("/bulk-delete-archives", self.archive_fields())
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual(self.writes(), [{"op": "delete_persona", "archives": [self.A1, self.A2],
                                          "confirm_archives": [self.A1, self.A2], "client": "192.0.2.7"}])

    def test_bulk_delete_archives_one_mistyped_name_refuses_the_whole_batch(self):
        self.bulk_archives_agent()
        fields = self.archive_fields(typed=[(f"typed.{self.A1}", self.A1), (f"typed.{self.A2}", "twp-20261219T120000Z")])
        status, _, body = self.post("/bulk-delete-archives", fields)
        self.assertEqual(status, 400)
        self.assertIn("nothing was deleted", body)
        self.assertIn(f"Check: {self.A2}.", body)
        self.assertNotIn("twp-", body)
        self.assertIn('aria-invalid="true"', body)
        self.assertEqual(self.writes(), [])
        # A missing typed field, an empty one and a typed name for the other archive all refuse the batch.
        for typed in ([(f"typed.{self.A1}", self.A1)], [(f"typed.{self.A1}", self.A1), (f"typed.{self.A2}", "")],
                      [(f"typed.{self.A1}", self.A2), (f"typed.{self.A2}", self.A1)]):
            self.assertEqual(self.post("/bulk-delete-archives", self.archive_fields(typed=typed))[0], 400)
        self.assertEqual(self.writes(), [])

    def test_bulk_archive_posts_refuse_hostile_duplicate_empty_oversize_and_extra_fields(self):
        self.bulk_archives_agent()
        too_many = [f"p{i}-20261219T120000Z" for i in range(21)]
        bad_lists = [[self.A1, self.A1], [self.A1, "../" + self.A2], [self.A1, "hermes-20261219T120000Z"],
                     [self.A1, "canvas-20261219T120000Z"], [self.A1, self.A2 + "/"], [self.A1, HOSTILE], [], too_many]
        for path in ("/bulk-restore", "/bulk-delete-archives"):
            for names in bad_lists:
                typed = [(f"typed.{n}", n) for n in names] if path == "/bulk-delete-archives" else []
                with self.subTest(path=path, names=names):
                    self.assertEqual(self.post(path, [("archive", n) for n in names] + [("confirm", "yes")] + typed)[0], 400)
            for extra in ([("mode", "secure")], [("mode", "")], [("secure", "true")], [("persona", "one")],
                          [("confirm", "yes")], [("csrf", "x")]):
                fields = self.archive_fields(extra=extra) if path == "/bulk-delete-archives" else \
                    [("archive", self.A1), ("confirm", "yes")] + extra
                self.assertIn(self.post(path, fields)[0], (400, 403), (path, extra))
            self.assertEqual(self.post(path, [("archive", self.A1)])[0], 400)  # no confirm=yes
        self.assertEqual(self.writes(), [])

    def test_bulk_archive_confirmation_refuses_bad_queries(self):
        self.bulk_archives_agent()
        too_many = "&".join(f"archive=p{i}-20261219T120000Z" for i in range(21))
        for query in ("", "action=rehydrate", "action=delete", "action=purge&archive=" + self.A1,
                      f"action=delete&action=rehydrate&archive={self.A1}", f"action=delete&archive={self.A1}&archive={self.A1}",
                      f"action=delete&archive=../{self.A1}", f"action=delete&archive={urllib.parse.quote(HOSTILE)}",
                      f"action=delete&archive=hermes-20261219T120000Z", f"action=delete&{too_many}",
                      f"action=delete&archive={self.A1}&mode=plain"):
            with self.subTest(query=query):
                status, _, body = self.get(f"/archives-bulk?{query}")
                self.assertEqual(status, 400)
                self.assertNotIn('action="/bulk-delete-archives"', body)
                self.assertNotIn(HOSTILE, body)
        self.assertEqual(self.writes(), [])

    def test_bulk_archive_posts_refuse_cross_origin_and_csrf_before_the_agent(self):
        self.bulk_archives_agent()
        for path, fields in (("/bulk-restore", [("archive", self.A1), ("confirm", "yes")]),
                             ("/bulk-delete-archives", self.archive_fields())):
            self.assertEqual(self.post(path, fields, origin="https://evil.example")[0], 403)
            self.assertEqual(self.post(path, fields, origin=None)[0], 403)
            self.assertEqual(self.post(path, fields, token=None)[0], 403)
            self.assertEqual(self.post(path, fields, token="x" * 43)[0], 403)
        self.assertEqual(self.writes(), [])

    def test_bulk_archive_agent_refusal_is_shown_not_followed(self):
        self.bulk_archives_agent()
        self.agent.replies["restore_persona"] = {"ok": False, "error": "conflict",
                                                 "message": "A persona with that name already exists."}
        status, headers, body = self.post("/bulk-restore", [("archive", self.A1), ("confirm", "yes")])
        self.assertEqual(status, 409)
        self.assertNotIn("Location", headers)
        self.assertIn("A persona with that name already exists.", body)
        self.agent.replies["restore_persona"] = {"ok": True, "result": {"job": "nope"}}
        self.assertEqual(self.post("/bulk-restore", [("archive", self.A1), ("confirm", "yes")])[0], 502)

    def archive_bulk_job(self, op, states, message):
        step = "restore" if op == "restore_persona" else "delete"
        self.agent.replies["job"] = {"ok": True, "result": {
            "id": JOB, "op": op, "persona": None, "archives": [n for n, _ in states],
            "state": "failed" if "failed" in [s for _, s in states] else "succeeded",
            "created": "2026-12-21T10:00:00Z", "finished": "2026-12-21T10:01:00Z", "message": message,
            "steps": [{"name": f"{n}/{step}", "state": s, "output": []} for n, s in states],
            "results": [{"archive": n, "state": s} for n, s in states]}}

    def test_bulk_archive_job_pages_show_each_archive_result(self):
        self.archive_bulk_job("restore_persona", [(self.A1, "succeeded"), (self.A2, "failed")], "1 of 2 archives completed.")
        status, _, body = self.get(f"/job?id={JOB}")
        self.assertEqual(status, 200)
        self.assertIn(f'<th scope="row">{self.A1}</th><td data-label="Result"><span class="badge ok">succeeded</span>', body)
        self.assertIn(f'<th scope="row">{self.A2}</th><td data-label="Result"><span class="badge bad">failed</span>', body)
        self.assertIn(f"{self.A2}: Move the archive", body.replace("Move the archive's data and declaration back and check the persona", "Move the archive"))
        self.assertIn("Each rehydrated persona is back and <strong>disabled</strong>", body)
        self.assertIn('href="/archives"', body)
        self.archive_bulk_job("delete_persona", [(self.A1, "succeeded"), (self.A2, "succeeded")], "Completed.")
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn(f'<th scope="row">{self.A2}</th>', body)
        self.assertIn("Nothing is left on the Pi to rehydrate.", body)
        self.assertIn("only crypto-erase is a guarantee", body)
        self.assertIn('href="/archives"', body)
        self.assertNotIn("status", [r.get("op") for r in self.agent.requests])

    def test_bulk_archive_job_page_escapes_hostile_results(self):
        self.archive_bulk_job("delete_persona", [(HOSTILE, "<b>x</b>")], "x")
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertNotIn("<script>alert", body)
        self.assertNotIn("<b>x</b>", body)

    def test_archives_pages_have_no_inline_script_or_style(self):
        self.bulk_archives_agent()
        for path in ("/archives", f"/archives-bulk?action=rehydrate&archive={self.A1}",
                     f"/archives-bulk?action=delete&archive={self.A1}"):
            _, _, body = self.get(path)
            lowered = body.lower()
            self.assertNotIn("<style", lowered, path)
            self.assertNotRegex(lowered, r"<script(?![^>]*\bsrc=)", path)
            self.assertNotRegex(lowered, r"\sstyle\s*=", path)
            self.assertNotRegex(lowered, r"\son[a-z]+\s*=", path)
        self.assertIn('input[name=archive]', (HERE / "static" / "console.js").read_text())

    # restyle of the persona page and remaining pages (#442) --------------------

    def test_persona_page_has_app_card_change_card_and_a_danger_zone(self):
        self.bulk_agent()
        _, _, body = self.get("/persona?name=live")  # enabled
        self.assertIn('<section class="card" aria-labelledby="p-apps"><h2 id="p-apps">Apps</h2>', body)
        self.assertIn('data-probe="', body)
        self.assertIn("<h3>Change live</h3>", body)
        zone = body[body.index('<section class="card danger-zone"'):]
        self.assertIn('<h2 id="p-danger">Danger zone</h2>', zone)
        for label in ("Disable persona", "Delete persona"):
            self.assertIn(f">{label}</a>", zone)  # distinct by label (and a CSS glyph), not colour alone
        self.assertNotIn("Apply apps", zone)
        self.assertNotIn("Turn internet", zone)
        self.assertIn('class="button danger"', zone)
        _, _, body = self.get("/persona?name=one")  # disabled
        zone = body[body.index('<section class="card danger-zone"'):]
        self.assertIn(">Archive persona</a>", zone)
        self.assertIn(">Delete persona</a>", zone)
        self.assertNotIn("Re-enable persona", zone)
        self.assertEqual(self.writes(), [])

    def test_the_hermes_internet_warning_is_a_callout(self):
        self.personas(persona("lab", apps=("hermes",), internet=False))
        _, _, body = self.get("/persona?name=lab")
        self.assertIn('<p class="callout warn" role="note" data-model-warning>', body)

    def test_confirmation_pages_are_callouts_and_keep_their_forms(self):
        self.bulk_agent()
        self.agent.replies["status"] = {"ok": True, "result": persona("one", apps=())}
        cookie = {"Cookie": f"__Host-haven_admin_csrf={TOKEN}"}
        _, _, body = self.get("/archive?persona=one", headers=cookie)
        self.assertIn('<div class="callout warn">', body)
        self.assertIn('name="typed"', body)
        self.assertIn('class="card"', body)
        self.agent.replies["status"] = {"ok": True, "result": persona("live")}
        _, _, body = self.get("/disable?persona=live", headers=cookie)
        self.assertIn('<div class="callout warn">', body)
        self.assertIn('action="/disable"', body)
        self.agent.replies["status"] = {"ok": True, "result": persona("one", apps=())}
        _, _, body = self.get("/delete?persona=one", headers=cookie)
        self.assertIn('<div class="callout bad">', body)
        self.assertIn('name="typed"', body)
        self.assertIn('class="danger"', body)
        self.assertEqual(self.writes(), [])

    def test_job_page_is_a_step_timeline_with_a_state_icon_per_step(self):
        self.job("failed", [("provision", "succeeded", []), ("reconcile", "failed", [HOSTILE]),
                            ("routes", "pending", []), ("verify", "running", [])],
                 message="A step failed.")
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn('<ol class="steps timeline"', body)
        self.assertEqual(body.count('<li class="step '), 4)
        for tone in ("ok", "bad", "muted", "warn"):
            self.assertIn(f'<span class="step-icon {tone}"><svg', body)
        self.assertIn("Failed at step:", body)
        self.assertNotIn("<script>alert", body)

    def test_system_page_widgets_and_doctor_results_are_cards_and_callouts(self):
        self.agent.reply = {"ok": True, "result": {"personas": []}}
        _, _, body = self.get("/system")
        self.assertEqual(body.count('<section class="card"'), 3)
        self.assertIn('<h2 id="deploy">Latest deploy</h2>', body)
        self.assertIn('action="/doctor"', body)
        self.doctor_job()
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn('<details class="callout bad doctor-fail" open>', body)
        self.assertIn('<details class="callout warn doctor-warn" open>', body)
        self.assertIn('<details class="callout ok doctor-pass">', body)
        self.assertNotIn("<script>alert", body)

    def test_restyled_pages_escape_hostile_names_and_stay_csp_clean(self):
        hostile = '"><script>alert(1)</script>'
        for page in (web.render_persona(DOMAIN, hostile, [persona("research")]),
                     web.render_delete_confirm(DOMAIN, "research", True, TOKEN, nav=("research",)),
                     web.render_confirm(DOMAIN, "/archive", "research", None, TOKEN, nav=("research",)),
                     web.render_confirm(DOMAIN, "/disable", "research", None, TOKEN, nav=("research",)),
                     web.render_system(DOMAIN, {"state": "failed", "commit": HOSTILE, "time": HOSTILE},
                                       {"state": "ok", "last_success": HOSTILE}, TOKEN, nav=("research",)),
                     web.render_create(DOMAIN, [persona("research")], catalog={"files": True}, csrf=TOKEN)):
            lowered = page.lower()
            self.assertNotIn("<script>alert", lowered)
            self.assertNotRegex(lowered, r"<script(?![^>]*\bsrc=)")
            self.assertNotIn("<style", lowered)
            self.assertNotRegex(lowered, r"\sstyle\s*=")
        self.assertIn("&lt;script&gt;", web.render_system(DOMAIN, {"state": "failed", "time": HOSTILE}, None, TOKEN))

    # secret manager (ADR-0014, #571) -----------------------------------------

    PASTED = "sk-or-v1-PASTEDCANARY0123456789abcdef"

    def secrets_reply(self, **more):
        day = 86400
        now = int(time.time())
        listing = {"management": True, "unmanaged": ["omega"], "secrets": [
            {"name": "openrouter-management", "kind": "management", "provider": "OpenRouter", "persona": None, "state": "stored"},
            {"name": "openrouter-persona-alpha", "kind": "persona", "provider": "OpenRouter", "persona": "alpha",
             "use": "alpha: Hermes", "state": "active", "limit": 10, "rotated": now - day, "next": now + 89 * day,
             "interval_days": 90, "hour": 3, "auto": True, "result": "ok", "pending": True}],
            "keys_to_renew": [
                {"name": "openrouter-persona-beta", "use": "beta: Hermes", "date": None, "state": "renew_now", "days": None,
                 "stale": False, "reason": "rotation failed", "link": None},
                {"name": "expired-key", "use": "Old key", "date": "2026-12-01", "state": "expired", "days": -22, "stale": False, "link": None},
                {"name": "seven", "use": "Soon key", "date": "2026-12-30", "state": "renew_now", "days": 7, "stale": False, "link": None},
                {"name": "thirty", "use": "Later key", "date": "2027-01-20", "state": "renew_soon", "days": 28, "stale": False, "link": None},
                {"name": "openrouter-management", "use": "OpenRouter management key", "date": "2027-06-01", "state": "ok", "days": 160,
                 "stale": True, "link": "https://openrouter.ai/settings/management-keys"},
                {"name": "nodate", "use": "No date key", "date": None, "state": "no_date", "days": None, "stale": False, "link": None},
                {"name": HOSTILE, "use": "x", "date": None, "state": "ok", "days": 1, "stale": False, "link": None},
                {"name": "evil", "use": HOSTILE, "date": "2027-01-01", "state": "ok", "days": 9, "stale": False,
                 "link": "https://evil.example/x"}]}
        listing.update(more)
        self.agent.replies["secrets_list"] = {"ok": True, "result": listing}

    def test_secrets_page_and_keys_to_renew_show_every_state_and_never_a_value(self):
        self.personas(persona("alpha"))
        self.secrets_reply()
        status, headers, page = self.get("/secrets")
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        for text in ("openrouter-persona-alpha", "OpenRouter", "alpha: Hermes", "Last rotation", "Next rotation", "Last result",
                     "Rotate now", "Save schedule", "Manage this key", "Test and store", 'type="password"', "stored"):
            self.assertIn(text, page)
        self.assertEqual(self.agent.requests.count({"op": "secrets_list"}), 1)
        # Every state, soonest first, from the fixture; the hostile row, a bad link and the hostile use are inert.
        _, _, status_page = self.get("/status")
        section = status_page[status_page.index('id="s-renew"'):]
        section = section[:section.index("</section>")]
        order = [section.index(f"<strong>{name}</strong>") for name in
                 ("openrouter-persona-beta", "expired-key", "seven", "thirty", "openrouter-management", "nodate")]
        self.assertEqual(order, sorted(order))
        for label in ("Expired", "Renew now", "Renew soon", "OK", "No date set", "rotation failed", "date not refreshed for 3 days",
                      "7 days left", "22 days ago", "Make a new key"):
            self.assertIn(label, section)
        self.assertEqual(section.count('class="badge ok">OK<'), 2)
        for absent in (HOSTILE, "evil.example", "Make a new key</a></span></li><li class=\"renew\"><strong>evil"):
            self.assertNotIn(absent, section)
        self.assertIn("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;", section)
        self.assertEqual(section.count("Make a new key"), 1)
        self.assertIn('href="https://openrouter.ai/settings/management-keys"', section)
        # The status service gets only its own request, and the page holds no value at all.
        self.assertEqual(self.status_calls(), [("GET", "/status/full")])
        self.assertNotIn("CANARY", page + status_page)
        self.assertNotRegex(page, r'<input[^>]+name="value"[^>]+value=')
        # No date set is a warning, never OK. A failed agent read says so on both pages.
        self.secrets_reply(keys_to_renew=[{"name": "nodate", "use": "k", "date": None, "state": "no_date", "days": None, "stale": False}])
        self.assertIn('class="badge warn">No date set<', self.get("/status")[2])
        # #592: a looked-up "never expires" is OK with no date warning; a failed lookup says so; an unknown note is dropped.
        self.secrets_reply(keys_to_renew=[
            {"name": "openrouter-management", "use": "Key", "date": None, "state": "ok", "days": None, "stale": False, "note": "never expires"},
            {"name": "thirty", "use": "Later", "date": "2027-01-20", "state": "ok", "days": 28, "stale": False, "note": "date lookup failed"},
            {"name": "other", "use": "Other", "date": None, "state": "ok", "days": None, "stale": False, "note": HOSTILE}])
        section = self.get("/status")[2]
        section = section[section.index('id="s-renew"'):]
        self.assertIn("Key; never expires", section)
        self.assertIn("2027-01-20; 28 days left; date lookup failed", section)
        self.assertNotIn("no date set</span></li><li class=\"renew\"><strong>openrouter", section)
        self.assertNotIn("Key; no date set", section)
        self.assertNotIn(HOSTILE, section)
        self.agent.replies["secrets_list"] = {"ok": False, "error": "failed", "message": "The secret list could not be read."}
        status, _, page = self.get("/secrets")
        self.assertEqual(status, 409)
        self.assertIn("The secret list could not be read.", page)
        self.assertIn("Key dates are unavailable", self.get("/status")[2])

    def test_secrets_page_groups_keys_into_sections_and_names_the_section_in_keys_to_renew(self):
        self.personas(persona("alpha"))
        self.secrets_reply()
        _, _, page = self.get("/secrets")
        hermes = page[page.index('id="s-sec-hermes"'):page.index('id="s-sec-tracked"')]
        tracked = page[page.index('id="s-sec-tracked"'):page.index('id="s-renew"')]
        self.assertIn("Model keys (Hermes)", hermes)
        for text in ("Management key", "Persona keys", "openrouter-persona-alpha", "Manage this key", "Test and store",
                     "Rotate now", "Used by", "Rotating"):
            self.assertIn(text, hermes)
        self.assertIn("Tracked keys", tracked)
        self.assertIn('action="/key-reminder"', tracked)
        self.assertIn("expired-key", tracked)
        self.assertNotIn("openrouter-persona-alpha", tracked)
        # An unowned key (a row with no date and no home) is listed under Other, never hidden.
        self.assertIn("<strong>nodate</strong></li></ul></section>", page)
        self.secrets_reply(keys_to_renew=[
            {"name": "openrouter-persona-beta", "use": "beta: Hermes", "date": None, "state": "renew_now", "days": None,
             "stale": False, "reason": "rotation failed", "link": None},
            {"name": "seven", "use": "Soon key", "date": "2026-12-30", "state": "renew_now", "days": 7, "stale": False, "link": None},
            {"name": "mystery", "use": "Unknown kind", "date": None, "state": "no_date", "days": None, "stale": False}])
        _, _, page = self.get("/secrets")
        other = page[page.index('id="s-sec-other"'):]
        other = other[:other.index("</section>")]
        self.assertIn("<strong>mystery</strong>", other)
        self.assertNotIn("seven", other)
        # Keys to renew stays one table in the same order and names each key's section.
        renew = page[page.index('id="s-renew"'):]
        renew = renew[:renew.index("</section>")]
        order = [renew.index(f"<strong>{n}</strong>") for n in ("openrouter-persona-beta", "seven", "mystery")]
        self.assertEqual(order, sorted(order))
        for text in ("Section: Model keys (Hermes).", "Section: Tracked keys.", "Section: Other."):
            self.assertIn(text, renew)
        # No section content is ever a value; the management form and rotation forms are unchanged.
        self.assertNotIn("CANARY", page)
        for text in ('action="/secret-set"', 'action="/secret-rotate"', 'action="/secret-policy"'):
            self.assertIn(text, page)
        # A section with nothing in it and no always flag is hidden.
        self.secrets_reply(management=False, unmanaged=[], secrets=[], keys_to_renew=[])
        saved = web.SECTIONS
        web.SECTIONS = saved + ({"id": "later", "title": "Later kind", "help": "h", "owns": lambda n, i: False,
                                 "render": lambda r, c: ""},)
        try:
            empty = self.get("/secrets")[2]
            self.assertNotIn("Later kind", empty)
            self.assertNotIn('id="s-sec-other"', empty)
        finally:
            web.SECTIONS = saved

    # key health (#651)

    def reply(self, keys, renew=()):
        listing = {"management": True, "secrets": [], "unmanaged": [], "keys_to_renew": list(renew)}
        if keys is not None:
            listing["keys"] = keys
        self.agent.replies["secrets_list"] = {"ok": True, "result": listing}

    @staticmethod
    def row(page, name):
        start = page.index(f'id="k-{name}"')
        return page[start:page.index("</li>", start)]

    def test_every_result_is_shown_problems_first(self):
        renew = [{"name": "tailscale-auth-key", "use": "Tailscale", "date": "2026-01-01", "state": "expired", "days": -9},
                 {"name": "own-key", "use": "Mine", "date": "2027-01-01", "state": "renew_soon", "days": 4}]
        self.reply(KEY_FIXTURES, renew)
        _, _, page = self.get("/secrets")
        for name, words in (
                ("openrouter-management", ("Works", "Pasted here", "Last checked: ", "No expiry date")),
                ("runpod-api", ("Rejected", "Make a new key", 'href="https://console.runpod.io/user/settings"')),
                ("cloudflare-management", ("Provider unreachable",)),
                ("cloudflare-dns", ("No answer last time", "the latest try got no answer", "Rotated by Haven")),
                ("cloudflare-r2", ("Cannot be checked", "Last checked: never")),
                ("openrouter-persona-alpha", ("Out of date", "Last checked: 2023-11-14", "more than 3 days")),
                ("openrouter-canvas-alpha", ("Not checked yet", "alpha: A key")),
                ("github-persona-alpha", ("Not set up", "paste a token")),
                ("openrouter-persona-beta", ("Disabled",)),
                ("tailscale-auth-key", ("Reminder only", "Haven does not hold this key", "Expired", "Expires: 2026-01-01",
                                        'name="date"', 'action="/key-reminder-remove"')),
                ("pr-update-token", ("Not set up", 'action="/key-reminder"', 'value="pr-update-token"',
                                     'value="GitHub Actions PR update token"'))):
            row = self.row(page, name)
            for word in words:
                self.assertIn(word, row, name)
            self.assertEqual(page.count(f'id="k-{name}"'), 1, name)
        for name in ("tailscale-auth-key", "pr-update-token"):
            self.assertNotIn(">Works<", self.row(page, name))
            self.assertNotIn('type="password"', self.row(page, name))
        for name in ("openrouter-persona-alpha", "cloudflare-dns"):
            self.assertNotIn(">Works<", self.row(page, name))
        self.assertLess(page.index('id="k-tailscale-auth-key"'), page.index('id="s-renew"'))
        # A reminder that fills a row is not listed again; another of the owner's is, with a place to link to.
        self.assertEqual(page.count('value="tailscale-auth-key"><button type="submit">Remove'), 1)
        self.assertIn('id="k-own-key"', page)
        summary = page[page.index('id="s-health"'):page.index('id="s-check"')]
        for text in ("1 working<", "1 rejected", "2 to renew", "2 not set up", "Test all keys"):
            self.assertIn(text, summary)
        order = [summary.index(f'href="#k-{n}"') for n in ("runpod-api", "own-key", "cloudflare-dns", "pr-update-token")]
        self.assertEqual(order, sorted(order))
        self.assertNotIn('href="#k-openrouter-management"', summary)
        self.assertNotIn('href="#k-github-persona-alpha"', summary, "optional and not set up is no problem")
        self.assertNotIn("No problem found", summary)
        self.reply([KEY_FIXTURES[0]])
        self.assertIn("No problem found", self.get("/secrets")[2])
        # A rejected key in Keys to renew says why, with its link.
        self.reply(KEY_FIXTURES, [{"name": "runpod-api", "use": "A key", "date": None, "state": "renew_now", "days": None,
                                   "reason": "rejected by the provider", "link": "https://console.runpod.io/user/settings"}])
        status = self.get("/status")[2]
        section = status[status.index('id="s-renew"'):]
        for text in ("rejected by the provider", "Make a new key"):
            self.assertIn(text, section[:section.index("</section>")])

    def test_a_missing_or_odd_key_list_is_unavailable_never_all_good(self):
        odd = [None, [], "keys", [key_row("runpod-api"), "x"], [key_row("runpod-api", "fine")],
               [key_row("runpod-api", checked=None)], [key_row("runpod-api", stale="no")],
               [key_row("runpod-api", used=HOSTILE)], [key_row(HOSTILE)],
               [key_row("tailscale-auth-key", "works")], [key_row("runpod-api", handling=["pasted"])]]
        for keys in odd:
            with self.subTest(keys=keys):
                self.reply(keys)
                status, _, page = self.get("/secrets")
                self.assertEqual(status, 200)
                self.assertIn("Key health is unavailable", page)
                for absent in ("No problem found", ">Works<", HOSTILE, 'id="k-runpod-api"'):
                    self.assertNotIn(absent, page)
                self.assertIn('action="/secret-set"', page)      # the existing forms still work
                self.assertIn("Key health is unavailable", self.get("/status")[2])

    def test_the_runpod_section_takes_its_state_from_the_key_row_only(self):
        # #675: a key typed on the host is in no "secrets" entry, but it works.
        for keys, word in (([key_row("runpod-api")], ">Works<"), ([key_row("runpod-api", "not set up")], ">Not set up<"),
                           (None, None)):
            with self.subTest(word=word):
                self.reply(keys)
                page = self.get("/secrets")[2]
                section = page[page.index('id="s-sec-runpod"'):]
                section = section[:section.index("</section>")]
                self.assertNotIn("installed here", page)
                self.assertIn('name="secret" value="runpod-api"', section)
                if word:
                    self.assertIn(word, self.row(section, "runpod-api"))
                else:
                    self.assertNotIn('class="badge', section)

    def test_the_key_test_takes_nothing_but_the_token(self):
        self.agent.replies["secrets_test"] = {"ok": True, "result": {"job": JOB}}
        for fields, more in (([("name", "runpod-api")], {}), ([("value", "x")], {}), ([("url", "https://evil.example")], {}),
                             ([], {"origin": "https://evil.example"}), ([], {"origin": None}), ([], {"token": None}),
                             ([], {"token": "u" * 43})):
            status, _, _ = self.post("/test-keys", fields, **more)
            self.assertIn(status, (400, 403), (fields, more))
        self.assertEqual(self.writes(), [])
        status, headers, _ = self.post("/test-keys", [])
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual(self.writes(), [{"op": "secrets_test", "client": "192.0.2.7"}])
        self.agent.replies["job"] = {"ok": True, "result": {"op": "secrets_test", "state": "running", "persona": None,
                                                            "steps": [{"name": "test_keys", "state": "running", "output": []}]}}
        page = self.get(f"/job?id={JOB}")[2]
        self.assertIn("still works", page)
        self.assertIn("Back to Secrets", page)
        self.agent.replies["secrets_test"] = {"ok": False, "error": "busy", "message": "A key test is already running."}
        status, _, page = self.post("/test-keys", [])
        self.assertEqual(status, 409)
        self.assertIn("A key test is already running.", page)

    def test_the_canvas_section_warns_before_rotating_and_names_its_own_key(self):
        """#600: hidden without Canvas; a persona with both apps gets one row in each section."""
        self.personas(persona("alpha"))
        self.secrets_reply()
        self.assertNotIn("Model keys (Canvas)", self.get("/secrets")[2])
        hermes = self.agent.replies["secrets_list"]["result"]["secrets"]
        canvas = dict(hermes[1], name="openrouter-canvas-alpha", kind="canvas", hour=5)
        self.secrets_reply(secrets=hermes + [canvas, dict(canvas, persona=HOSTILE)], unmanaged_canvas=["dev", HOSTILE], keys_to_renew=[
            {"name": "openrouter-canvas-alpha", "use": "alpha: Canvas", "date": None, "state": "renew_now", "days": None,
             "stale": False, "reason": "rotation overdue", "link": None}])
        _, _, page = self.get("/secrets")
        section = page[page.index('id="s-sec-canvas"'):page.index('id="s-sec-runpod"')]
        self.assertNotIn(HOSTILE, page)
        self.assertLess(section.index("keeps its old key"), section.index("Rotate now"))
        for text in ("openrouter-canvas-alpha", "alpha: Canvas", "Create a key", "<strong>dev</strong>", "Haven OpenRouter"):
            self.assertIn(text, section)
        self.assertNotIn("openrouter-persona-alpha", section)
        self.assertEqual(section.count('name="target" value="canvas"'), 3)      # rotate, schedule, create
        self.assertEqual(page.count('name="target"'), 3)
        self.assertIn("Section: Model keys (Canvas).", page)
        ids = re.findall(r' id="([^"]+)"', page)
        self.assertEqual(len(ids), len(set(ids)), "an id is used twice")
        self.agent.replies["secret_rotate"] = {"ok": True, "result": {"job": JOB}}
        self.agent.replies["secret_policy_set"] = {"ok": True, "result": {"done": True}}
        self.agent.requests.clear()
        self.assertEqual(self.post("/secret-rotate", [("persona", "dev"), ("target", "canvas"), ("mode", "create")])[0], 303)
        self.assertEqual(self.post("/secret-policy", [("persona", "alpha"), ("target", "canvas"), ("hour", "6")])[0], 200)
        self.assertEqual([(w["op"], w["persona"], w["target"]) for w in self.writes()],
                         [("secret_rotate", "dev", "canvas"), ("secret_policy_set", "alpha", "canvas")])
        self.agent.requests.clear()
        for path, fields in (("/secret-rotate", [("target", "files"), ("mode", "rotate")]), ("/secret-policy", [("target", "canvas")]),
                             ("/secret-policy", [("target", "hermes"), ("hour", "1")])):
            self.assertEqual(self.post(path, [("persona", "alpha")] + fields)[0], 400, fields)
        self.assertEqual(self.writes(), [])

    def test_the_cloudflare_section_shows_each_state_and_rotates_only_when_confirmed(self):
        self.personas(persona("alpha"))
        now = int(time.time())
        row = {"kind": "cloudflare", "provider": "Cloudflare", "persona": None, "use": "Backups", "state": "active", "auto": True,
               "rotated": now - 86400, "next": now + 89 * 86400, "result": "ok", "expires": None, "pending": False, "first": False,
               "problem": None}
        dns, r2 = dict(row, name="cloudflare-dns"), dict(row, name="cloudflare-r2")
        lease = dict(row, name="cloudflare-management", state="stored", rotated=None, next=None, result=None, expires="2027-04-26")
        due = {"name": "backup-password", "use": "Check the note", "date": "2027-03-27", "state": "renew_now", "days": 3, "repeat": True}

        def section(*rows, renew=()):
            self.secrets_reply(secrets=list(rows), keys_to_renew=list(renew))
            page = self.get("/secrets")[2]
            part = page[page.index('id="s-sec-cloudflare"'):]
            return part[:part.index("</section>")], page

        part, page = section(dns, r2, lease)
        self.assertEqual((part.count(">OK<"), part.count("Rotate now</button>"), part.count("not set up")), (3, 2, 0))
        self.assertIn("renews itself; expires 2027-04-26", part)
        self.assertNotIn('id="s-sec-other"', page)
        part, _ = section()
        self.assertEqual((part.count(">not set up<"), part.count("Rotate now</button>"), part.count(">OK<")), (3, 0, 0))
        part, _ = section(dict(dns, problem="rotation failed", result="failed: the app did not come back"),
                          dict(r2, pending=True, first=True, state="stored", rotated=None, next=None, result=None),
                          dict(lease, problem="renewal failed"))
        for text in ("rotation failed", "failed: the app did not come back", "waiting for a complete backup", "renewal failed"):
            self.assertIn(text, part)
        self.assertEqual((part.count("Rotate now</button>"), part.count(">OK<")), (1, 0))     # a failed key can be tried again
        part, _ = section(dict(dns, problem=HOSTILE, use=HOSTILE, result=HOSTILE[:60], expires=HOSTILE), dict(r2, name=HOSTILE))
        self.assertNotIn("<script>", part)
        # The Status page leads with the problem. A repeating check has its own words and a Checked button.
        failed = {"name": "cloudflare-dns", "use": "Caddy", "date": None, "state": "renew_now", "days": None, "reason": "rotation failed"}
        once = {"name": "once", "use": "u", "date": "2027-03-27", "state": "ok", "days": 90}
        managed = dict(once, name="cloudflare-management")
        _, page = section(dns, r2, lease, renew=[failed, due, once, managed])
        status = self.get("/status")[2]
        self.assertLess(status.index("Section: Cloudflare keys. Caddy; no date set; rotation failed"), status.index("Check due"))
        self.assertEqual((page.count(">Checked</button>"), page.count('action="/key-reminder-remove"')), (1, 2))
        self.assertIn('name="name" value="backup-password"', page)
        # The forms: fixed words only, and the box must be ticked.
        self.agent.replies["cloudflare_rotate"] = {"ok": True, "result": {"job": JOB}}
        self.agent.replies["key_reminder_done"] = {"ok": True, "result": {"done": True}}
        self.agent.requests.clear()
        for fields in ([("key", "dns")], [("key", "dns"), ("confirm", "no")], [("key", "management"), ("confirm", "yes")], [("confirm", "yes")],
                       [("key", "r2"), ("confirm", "yes"), ("take_over", "yes")], [("key", "r2"), ("key", "dns"), ("confirm", "yes")]):
            self.assertEqual(self.post("/cloudflare-rotate", fields)[0], 400, fields)
        self.assertEqual(self.post("/key-reminder-done", [("name", "Bad")])[0], 400)
        good = [("key", "r2"), ("confirm", "yes")]
        self.assertEqual(self.post("/cloudflare-rotate", good, origin="https://evil.example")[0], 403)
        self.assertEqual(self.post("/cloudflare-rotate", good, token="x" * 43)[0], 403)
        self.assertEqual(self.writes(), [])
        status, headers, _ = self.post("/cloudflare-rotate", good)
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        status, _, page = self.post("/key-reminder-done", [("name", "backup-password")])
        self.assertEqual(status, 200)
        self.assertIn("Checked. The reminder comes back", page)
        self.assertEqual(self.writes(), [{"op": "cloudflare_rotate", "key": "r2", "client": "192.0.2.7"},
                                         {"op": "key_reminder_done", "name": "backup-password", "client": "192.0.2.7"}])
        self.agent.replies["cloudflare_rotate"] = {"ok": False, "error": "conflict", "message": "Already waiting."}
        status, _, page = self.post("/cloudflare-rotate", good)
        self.assertEqual(status, 409)
        self.assertIn("Already waiting.", page)
        self.agent.replies["job"] = {"ok": True, "result": {"id": JOB, "op": "cloudflare_rotate", "persona": None, "state": "failed",
            "message": "A step failed.", "steps": [{"name": "cloudflare_r2", "state": "failed", "output": ["A backup job is running."]}]}}
        page = self.get(f"/job?id={JOB}")[2]
        for text in ("the next complete backup decides", "A backup job is running.", "Back to Secrets"):
            self.assertIn(text, page)

    def test_the_key_check_runs_when_asked_and_shows_each_finding(self):
        self.personas(persona("alpha"))
        self.secrets_reply()
        self.agent.requests.clear()
        page = self.get("/secrets")[2]
        self.assertIn("Check now</button>", page)
        self.assertNotIn("secrets_check", [r["op"] for r in self.agent.requests])
        self.agent.replies["secrets_check"] = {"ok": True, "result": {"personas": 2, "keys": 5, "findings": []}}
        self.assertIn("No problem found. Compared 5 keys in 2 personas.", self.get("/secrets?check=1")[2])
        findings = [{"code": code, "name": "TAVILY_API_KEY", "personas": ["alpha", "beta"]} for code in ("shared", "infrastructure", "changed")]
        findings.append({"code": "unreadable", "name": HOSTILE, "personas": []})
        self.agent.replies["secrets_check"] = {"ok": True, "result": {"personas": 2, "keys": 5, "findings": findings}}
        page = self.get("/secrets?check=1")[2]
        for text in ("in more than one persona", "own keys is inside a persona", "not the key Haven manages", "so it was not checked", "alpha, beta"):
            self.assertIn(text, page)
        self.assertNotIn("<script>", page)
        for answer in ({"ok": False, "error": "failed", "message": "x"}, {"ok": True, "result": {}},
                       {"ok": True, "result": {"findings": [{"code": "new"}]}}):
            self.agent.replies["secrets_check"] = answer
            status, _, page = self.get("/secrets?check=1")
            self.assertEqual((status, "The keys could not be checked." in page, "No problem found" in page), (200, True, False))

    def test_rotate_everything_needs_the_typed_phrase_and_lists_what_is_left(self):
        self.personas(persona("alpha"))
        self.secrets_reply()
        self.assertIn('href="/rotate-all"', self.get("/secrets")[2])
        self.agent.requests.clear()
        page = self.get("/rotate-all")[2]
        for text in ("Type <strong>rotate everything</strong>", "replace the two management keys below first", "GitHub tokens"):
            self.assertIn(text, page)
        self.agent.replies["rotate_all_keys"] = {"ok": True, "result": {"job": JOB}}
        good = [("phrase", "rotate everything")]
        for fields in ([], [("phrase", "yes")], good + [("take_over", "yes")], good * 2):
            self.assertEqual(self.post("/rotate-all", fields)[0], 400, fields)
        self.assertEqual(self.post("/rotate-all", good, origin="https://evil.example")[0], 403)
        self.assertEqual(self.post("/rotate-all", good, token="x" * 43)[0], 403)
        self.assertEqual(self.writes(), [])
        status, headers, _ = self.post("/rotate-all", good)
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual(self.writes(), [{"op": "rotate_all_keys", "rotate_phrase": "rotate everything", "client": "192.0.2.7"}])
        job = {"id": JOB, "op": "rotate_all_keys", "persona": None, "state": "failed", "message": "Some keys were not rotated.",
               "results": [{"key": "openrouter-persona-alpha", "state": "succeeded"}, {"key": "cloudflare-dns", "state": "failed"},
                           {"key": "openrouter-persona-gone", "state": "skipped"}, {"key": HOSTILE, "state": "failed"}],
               "steps": [{"name": "cloudflare-dns/cloudflare_dns", "state": "failed", "output": []}], "backup_started": True}
        self.agent.replies["job"] = {"ok": True, "result": job}
        page = self.get(f"/job?id={JOB}")[2]
        for text in ("openrouter-persona-gone", "skipped", "cloudflare-dns: ", "A backup was started.", "Haven cannot replace these", "Back to Secrets"):
            self.assertIn(text, page)
        for text in ("<script>", "Each disabled persona"):
            self.assertNotIn(text, page)
        self.agent.replies["job"] = {"ok": True, "result": dict(job, backup_started=False)}
        self.assertIn("the old backup key still works", self.get(f"/job?id={JOB}")[2])

    def test_secret_forms_validate_post_once_and_never_echo_or_expose_the_value(self):
        self.personas(persona("alpha"))
        self.secrets_reply()
        self.agent.replies["secret_set"] = {"ok": True, "result": {"stored": True}}
        self.agent.replies["secret_policy_set"] = {"ok": True, "result": {"done": True}}
        self.agent.replies["key_reminder_set"] = {"ok": True, "result": {"done": True}}
        self.agent.replies["secret_rotate"] = {"ok": True, "result": {"job": JOB}}
        paste = [("secret", "openrouter-management"), ("value", self.PASTED), ("again", self.PASTED)]
        status, headers, body = self.post("/secret-set", paste)
        self.assertEqual(status, 200)
        self.assertIn("tested and stored", body)
        self.assertNotIn("PASTED", body + json.dumps(headers))
        self.assertNotIn("Location", headers)
        (sent,) = [r for r in self.agent.requests if r.get("op") == "secret_set"]
        self.assertEqual((sent["secret"], sent["value"]), ("openrouter-management", self.PASTED))
        # Refused before any agent call, with a message that does not repeat the entry.
        self.agent.requests.clear()
        for fields in ([("secret", "openrouter-management"), ("value", self.PASTED), ("again", self.PASTED + "x")],
                       [("secret", "openrouter-management"), ("value", "sk-or-short"), ("again", "sk-or-short")],
                       [("secret", "openrouter-management"), ("value", "ghp_" + "a1" * 20), ("again", "ghp_" + "a1" * 20)],
                       [("secret", "other"), ("value", self.PASTED), ("again", self.PASTED)],
                       [("secret", "openrouter-management"), ("value", self.PASTED)],
                       paste + [("extra", "1")], paste + [("value", self.PASTED)]):
            status, _, body = self.post("/secret-set", fields)
            self.assertEqual(status, 400, fields)
            self.assertNotIn("PASTED", body)
            self.assertNotIn("a1a1", body)
        self.assertEqual(self.writes(), [])
        # Origin and CSRF come first. A paste in the query string is ignored: GET never writes.
        self.assertEqual(self.post("/secret-set", paste, origin="https://evil.example")[0], 403)
        self.assertEqual(self.post("/secret-set", paste, token="x" * 43)[0], 403)
        status, _, body = self.get("/secrets?value=" + self.PASTED)
        self.assertEqual((status, self.writes()), (200, []))
        self.assertNotIn("PASTED", body)
        # An agent refusal shows its fixed message, never the value.
        self.agent.replies["secret_set"] = {"ok": False, "error": "failed", "message": "OpenRouter did not accept that key. Nothing was stored."}
        status, _, body = self.post("/secret-set", paste)
        self.assertEqual(status, 409)
        self.assertIn("did not accept", body)
        self.assertNotIn("PASTED", body)
        # RunPod (#572): its own shape, and never plain success: Open WebUI may keep a saved key.
        self.agent.replies["secret_set"] = {"ok": True, "result": {"stored": True}}
        self.agent.requests.clear()
        runpod = "rpa_PASTEDCANARY0123456789ABCDEFGHIJKL"
        for wrong in (self.PASTED, "ghp_" + "a1" * 20, "rpa_short"):
            self.assertEqual(self.post("/secret-set", [("secret", "runpod-api"), ("value", wrong), ("again", wrong)])[0], 400)
        self.assertEqual(self.writes(), [])
        status, _, body = self.post("/secret-set", [("secret", "runpod-api"), ("value", runpod), ("again", runpod)])
        self.assertEqual(status, 200)
        self.assertIn("still uses the key saved there", body)
        self.assertNotIn("PASTED", body)
        self.assertEqual([(r["secret"], r["value"]) for r in self.writes()], [("runpod-api", runpod)])
        # GitHub (#572): fine-grained only, named repositories, fixed presets without risky permissions.
        self.agent.replies["github_token_set"] = {"ok": True, "result": {"stored": True}}
        self.agent.requests.clear()
        token = "github_pat_PASTEDCANARY_" + "a1" * 20
        form = [("persona", "alpha"), ("preset", "code"), ("repos", "o/r, o/s"), ("value", token), ("again", token)]
        classic = "ghp_" + "a1" * 20
        for wrong in ([("value", classic), ("again", classic)], [("preset", "admin")], [("repos", "o/..")], [("repos", "")]):
            changed = dict(form, **dict(wrong))
            status, _, body = self.post("/github-token", list(changed.items()))
            self.assertEqual(status, 400, wrong)
            self.assertNotIn("a1a1", body)
        self.assertEqual(self.writes(), [])
        status, _, body = self.post("/github-token", form)
        self.assertEqual(status, 200)
        self.assertNotIn("PASTED", body)
        self.assertEqual([(r["op"], r["repos"], r["value"]) for r in self.writes()], [("github_token_set", ["o/r", "o/s"], token)])
        for permissions in ("administration", "workflows", "secrets="):
            self.assertNotIn(permissions, "".join(re.findall(r'href="(https://github[^"]*)"', body)))
        self.assertEqual(len(re.findall(r'href="https://github\.com/settings/personal-access-tokens/new\?', body)), 2)
        # Policy: blank fields are left out, bounds are enforced here and again by the agent, auto is on/off only.
        self.agent.requests.clear()
        status, _, body = self.post("/secret-policy", [("persona", "alpha"), ("interval_days", "30"), ("hour", ""), ("limit", "25"), ("auto", "off")])
        self.assertEqual(status, 200)
        self.assertEqual(self.writes(), [{"op": "secret_policy_set", "persona": "alpha", "interval_days": 30, "limit": 25, "auto": False,
                                          "client": "192.0.2.7"}])
        self.agent.requests.clear()
        for fields in ([("persona", "alpha")], [("persona", "alpha"), ("interval_days", "6")], [("persona", "alpha"), ("hour", "24")],
                       [("persona", "alpha"), ("limit", "501")], [("persona", "alpha"), ("limit", "1e2")],
                       [("persona", "alpha"), ("auto", "maybe")], [("persona", "Bad"), ("hour", "1")]):
            self.assertEqual(self.post("/secret-policy", fields)[0], 400, fields)
        # Reminders: a key-shaped name or use is refused here, before the agent sees it.
        for fields in ([("name", "k"), ("use", self.PASTED), ("date", "2027-02-01")],
                       [("name", self.PASTED.lower()), ("use", "fine"), ("date", "2027-02-01")],
                       [("name", "k"), ("use", "github_pat_11ABCDEFG0123456789_abcdefghij"), ("date", "2027-02-01")],
                       [("name", "k"), ("use", "fine"), ("date", "2027-02-30")], [("name", "K"), ("use", "fine"), ("date", "2027-02-01")]):
            status, _, body = self.post("/key-reminder", fields)
            self.assertEqual(status, 400, fields)
            self.assertNotIn("PASTED", body)
        self.assertEqual(self.writes(), [])
        self.assertEqual(self.post("/key-reminder", [("name", "tailscale-key"), ("use", "Tailscale key (Pi)"), ("date", "2027-02-01")])[0], 200)
        self.assertEqual(self.post("/key-reminder-remove", [("name", "tailscale-key")])[0], 200)
        self.assertEqual([(w["op"], w.get("use")) for w in self.writes()], [("key_reminder_set", "Tailscale key (Pi)"), ("key_reminder_set", None)])
        # Rotate and Manage this key are jobs; take_over is only ever the word yes.
        self.agent.requests.clear()
        status, headers, _ = self.post("/secret-rotate", [("persona", "alpha"), ("mode", "create"), ("take_over", "yes")])
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual(self.writes()[0]["take_over"], True)
        self.assertEqual(self.post("/secret-rotate", [("persona", "alpha"), ("mode", "rotate"), ("take_over", "true")])[0], 400)
        self.assertEqual(self.post("/secret-rotate", [("persona", "alpha"), ("mode", "delete")])[0], 400)
        # The job page labels the key steps, and a key step that failed under a succeeded job is not a failed job.
        self.agent.replies["job"] = {"ok": True, "result": {
            "id": JOB, "op": "create_persona", "persona": "alpha", "state": "succeeded", "message": "Completed, but a key step failed. See Secrets.",
            "steps": [{"name": "provision", "state": "succeeded", "output": []}, {"name": "key_create", "state": "failed", "output": ["no"]}]}}
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertNotIn("Failed at step", body)
        self.assertIn("a key step failed", body)
        self.assertIn("Create the persona&#x27;s key", body)
        # No script, form or link posts the value anywhere but /secret-set.
        _, _, page = self.get("/secrets")
        self.assertEqual(re.findall(r'<form[^>]*action="([^"]+)"[^>]*>(?:(?!</form>).)*name="value"', page, re.S), ["/secret-set", "/secret-set", "/github-token"])
        self.assertEqual(page.count("<script"), 1)   # only the console's own script file

    # Matrix Server and Accounts (#646) ------------------------------------

    MPASS, MTYPED = "Gen3rated_canary-Passw0r", "typed Passw0rd canary!"
    EVIL = "<script>alert(1)</script>\u202e\u0007x"

    def matrix_server_agent(self, **more):
        person = dict(self.OWNER, name="kim", user_id="@kim:example.test", display_name=self.EVIL, kind="person")
        rows = [self.OWNER, person, dict(person, name="bot", kind="persona"), dict(person, name="old", state="removed"),
                dict(person, name="<b>", display_name="x")]
        status = {"state": "ok", "enabled": True, "server_name": "example.test", "directory": "encrypted",
                  "container": "healthy", "version": "1.167.1",
                  "storage": {"database_bytes": 2048, "media_bytes": 1, "free_bytes": 3},
                  "settings": {"max_upload": "50M", "media_expires_after": None, "federation": False,
                               "registration": False, "guests": False, "url_previews": False, "people_search": True}}
        self.matrix_agent(accounts={"state": "ok", "accounts": rows, "truncated": False}, **more)
        self.agent.replies["matrix_status"] = {"ok": True, "result": status}
        self.agent.replies["matrix_devices"] = {"ok": True, "result": {"state": "ok", "truncated": False, "devices": [
            {"device": 'A"B', "name": self.EVIL, "last_seen": 1798000000}, {"device": None, "name": "", "last_seen": None}]}}
        room = {"name": self.EVIL, "encrypted": True, "member_count": 2, "deleting": False, "delete_failed": False,
                "members": [{"name": "kim", "admin": True, "invited": False},
                            {"name": "sam", "admin": False, "invited": True}]}
        rooms = [dict(room, group=self.HAVEN, kind="haven"), dict(room, group=self.APP, kind="app", name="", encrypted=False),
                 dict(room, group=self.BOTS, kind="persona", name="chat",
                      members=[{"name": "bot", "admin": False, "invited": False}]),
                 dict(room, group=self.EMPTY, kind="haven", name="Twin", delete_failed=True,
                      members=[{"name": "sam", "admin": False, "invited": False}]),
                 dict(room, group="!twin:x.test", kind="haven", name="Twin",
                      members=[{"name": "kim", "admin": True, "invited": False}])]
        rows[2].update(persona="ciso", profile="work")
        self.agent.replies["matrix_groups"] = {"ok": True, "result": {"state": "ok", "groups": rooms, "truncated": True}}
        for op in ("matrix_group_create", "matrix_group_members", "matrix_group_delete"):
            self.agent.replies.setdefault(op, {"ok": True, "result": {"job": JOB}})
        for op in ("matrix_account_update", "matrix_device_remove", "matrix_account_remove", "matrix_restart"):
            self.agent.replies.setdefault(op, {"ok": True, "result": {"job": JOB}})
        self.agent.replies.setdefault("matrix_account_create",
                                      {"ok": True, "result": {"account": "new", "password": self.MPASS}})
        self.agent.replies.setdefault("matrix_password_reset",
                                      {"ok": True, "result": {"account": "kim", "password": self.MPASS}})

    HAVEN, APP, BOTS, EMPTY = "!haven:x.test", "!app:x.test", "!bots:x.test", "!empty:x.test"

    def test_matrix_groups_lists_every_room_in_plain_words(self):
        self.matrix_server_agent()
        body = html.unescape(self.get("/matrix")[2])
        order = [body.index(f'id="m-{part}"') for part in ("accounts", "groups", "server")]
        self.assertEqual(order, sorted(order))
        for words in ("cannot read the messages", "Group made here", "Group made in an app", "No name", "not encrypted",
                      "Chat with the agent ciso / work", "where Remove deletes this chat", "deletion failed",
                      "Not every room is listed", "Make a group"):
            self.assertIn(words, body)
        text = re.sub(r"<[^>]+>", "", body)
        for words in ("sam (invited)", "kim (admin)"):
            self.assertIn(words, text)
        self.assertEqual(re.findall(r'href="/matrix/group\?id=([^"]+)"', body),
                         [urllib.parse.quote(g, safe="") for g in (self.HAVEN, self.APP, self.EMPTY, "!twin:x.test")])
        for name in ("name=\"admin\"", "name=\"member\""):
            self.assertIn(name, body)
        offered = re.findall(r'name="member" value="([^"]+)"', body)
        self.assertEqual(offered, ["sam", "kim"])      # no agent, removed or made-up account
        raw = self.get("/matrix")[2]
        for never in ("<script>alert", "\u202e", "\u0007"):
            self.assertNotIn(never, raw)
        self.assertEqual(self.writes(), [])

    def test_matrix_group_pages(self):
        self.matrix_server_agent()

        def view(room, path="group"):
            status, _, body = self.get(f"/matrix/{path}?id={urllib.parse.quote(room)}")
            self.assertEqual(status, 200, room)
            return html.unescape(body)

        body = view(self.HAVEN)
        for words in ("keeps what they already received", "cannot be removed", 'name="remove" value="sam"'):
            self.assertIn(words, body)
        self.assertNotIn('name="remove" value="kim"', body)      # the admin
        self.assertNotIn("<script>alert(1)</script>\u202e", body)
        body = view("!twin:x.test")
        self.assertIn("not earlier ones", body)
        self.assertIn('<option value="sam">', body)
        self.assertNotIn('<option value="kim">', body)      # already in it
        body = view(self.APP)
        self.assertIn("managed in the app", body)
        self.assertNotIn('action="/matrix-group-member"', body)
        self.agent.replies["matrix_groups"]["result"]["groups"].append(
            {"group": "!gone:x.test", "kind": "app", "name": "", "encrypted": True, "members": [], "member_count": 0})
        body = view("!gone:x.test")
        for words in ("Empty room", "Everyone has left", "It can only be deleted", "group-delete?id="):
            self.assertIn(words, body)
        self.assertNotIn("made in an app", body)
        body = view(self.EMPTY)
        self.assertIn("Every admin has left", body)
        self.assertNotIn('action="/matrix-group-member"', body)
        self.assertIn("group-delete?id=", body)
        body = view(self.BOTS)
        self.assertNotIn('method="post" action="/matrix', body)
        self.assertNotIn('method="post" action="/matrix', view(self.BOTS, "group-delete"))
        body = view(self.APP, "group-delete")
        for words in ("Type the room ID", f">{self.APP}</code>", "permanent", "may keep copies"):
            self.assertIn(words, body)
        self.assertIn("Type the group's name", view(self.EMPTY, "group-delete"))
        for query in ("id=!nope:x", "id=x", "id=", ""):
            self.assertEqual(self.get("/matrix/group?" + query)[0], 400, query)
        self.agent.replies["matrix_groups"] = {"ok": False, "message": "canary slow"}
        self.assertIn("canary slow", self.get(f"/matrix/group?id={self.HAVEN}")[2])

    def test_matrix_group_forms(self):
        self.matrix_server_agent()
        create = [("name", "Fam <1>"), ("admin", "sam"), ("member", "kim"), ("member", "sam"), ("member", "kim")]
        cases = [("/matrix-group-create", create,
                  {"op": "matrix_group_create", "name": "Fam <1>", "admin": "sam", "members": ["kim"]}),
                 ("/matrix-group-create", [("name", "G"), ("admin", "sam")],
                  {"op": "matrix_group_create", "name": "G", "admin": "sam", "members": []}),
                 ("/matrix-group-member", [("group", self.HAVEN), ("add", "sam")],
                  {"op": "matrix_group_members", "group": self.HAVEN, "add": "sam"}),
                 ("/matrix-group-member", [("group", self.HAVEN), ("remove", "sam")],
                  {"op": "matrix_group_members", "group": self.HAVEN, "remove": "sam"}),
                 ("/matrix-group-delete", [("group", self.HAVEN), ("typed", "Fam")],
                  {"op": "matrix_group_delete", "group": self.HAVEN, "confirm": "Fam"})]
        for path, fields, request in cases:
            status, headers, _ = self.post(path, fields)
            self.assertEqual((status, headers.get("Location")), (303, f"/job?id={JOB}"), path)
            self.assertEqual(self.writes()[-1], dict(request, client="192.0.2.7"), path)
        sent = len(self.writes())
        for path, fields, _ in cases:
            for kwargs in ({"origin": None}, {"origin": "https://assistant-files.example.test"}, {"token": None},
                           {"token": "x" * 43}, {"cookie": ""}, {"extra": {"Sec-Fetch-Site": "cross-site"}}):
                self.assertEqual(self.post(path, fields, **kwargs)[0], 403, (path, kwargs))
            self.assertEqual(self.post(path, fields + [("extra", "1")])[0], 400, path)
        many = [("name", "G"), ("admin", "sam")] + [("member", f"p{n}") for n in range(20)]
        bad = [("/matrix-group-create", [("name", ""), ("admin", "sam")]),
               ("/matrix-group-create", [("name", "a\u202eb"), ("admin", "sam")]),
               ("/matrix-group-create", [("name", "G"), ("admin", "A B")]),
               ("/matrix-group-create", [("name", "G")]), ("/matrix-group-create", many),
               ("/matrix-group-member", [("group", self.HAVEN)]),
               ("/matrix-group-member", [("group", self.HAVEN), ("add", "a"), ("remove", "a")]),
               ("/matrix-group-member", [("group", "x"), ("add", "sam")]),
               ("/matrix-group-delete", [("group", self.HAVEN), ("typed", "")])]
        for path, fields in bad:
            self.assertEqual(self.post(path, fields)[0], 400, (path, fields))
        self.assertEqual(len(self.writes()), sent)
        # Nineteen members beside the admin still fit the form.
        self.assertEqual(self.post("/matrix-group-create", many[:-1])[0], 303)
        self.assertEqual(len(self.writes()[-1]["members"]), 19)
        for path, fields, _ in cases[2:]:
            self.agent.replies[web.FORMS[path][0]] = b"junk"
            status, _, body = self.post(path, fields)
            self.assertGreaterEqual(status, 500)
            self.assertIn("It may have happened", body)

    def test_matrix_group_job_page(self):
        self.matrix_server_agent(job={"ok": True, "result": {
            "id": JOB, "op": "matrix_group_members", "persona": None, "state": "succeeded", "message": "Done.",
            "matrix": {"group": self.HAVEN}, "steps": [{"name": "matrix_group_members", "state": "succeeded"}]}})
        body = self.get(f"/job?id={JOB}")[2]
        for words in ("Change group members", "Change the members", "Back to the group"):
            self.assertIn(words, body)

    def matrix_forms(self):
        return {"/matrix-account-add": {"once": "a" * 22, "account": "new", "display_name": "New", "password": "",
                                        "again": ""},
                "/matrix-account-reset": {"once": "b" * 22, "account": "kim", "password": "", "again": ""},
                "/matrix-account-update": {"account": "kim", "enabled": "no"},
                "/matrix-device-remove": {"account": "kim", "device": "-a b"},
                "/matrix-account-remove": {"account": "kim", "typed": "kim"},
                "/matrix-restart": {"restart": "yes"}}

    def test_matrix_accounts_and_server_are_shown_with_buttons_only_for_people(self):
        self.matrix_server_agent()
        status, headers, body = self.get("/matrix")
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        order = [body.index(f'id="m-{part}"') for part in ("agents", "accounts", "server", "phone")]
        self.assertEqual(order, sorted(order))
        self.assertEqual(re.findall(r'href="/matrix/account\?name=([^"]+)"', body), ["sam", "kim"])
        for words in ("Under Agents", "database 2.0 KiB", "1.167.1", "Open sign-up", "Restart the server",
                      "&lt;script&gt;alert(1)"):
            self.assertIn(words, body)
        for never in ("<script>alert", "\u202e", "\u0007", "<b>"):
            self.assertNotIn(never, body)
        self.assertEqual(self.writes(), [])

    def test_matrix_account_page(self):
        self.matrix_server_agent()
        status, _, body = self.get("/matrix/account?name=kim")
        self.assertEqual(status, 200)
        self.assertLess(body.index("Every device is signed out"), body.index("Reset the password</button>"))
        for words in ("recovery key", ">Disable</button>", "owner's account</button>", "account-remove?name=kim",
                      "2026-12-23", "Unnamed device", "Sign out every device", 'value="A&quot;B"'):
            self.assertIn(words, body)
        self.assertNotIn("<script>alert", body)
        self.assertNotIn("\u202e", body)
        body = self.get("/matrix/account?name=sam")[2]
        for never in (">Disable</button>", "account-remove?name", "Make this"):
            self.assertNotIn(never, body)
        self.assertIn("Reset the password", body)
        self.assertNotIn('type="submit" class="danger"', self.get("/matrix/account-remove?name=sam")[2])
        for name in ("bot", "old"):
            for path in ("account", "account-remove"):
                self.assertNotIn('method="post" action="/matrix', self.get(f"/matrix/{path}?name={name}")[2], name)
        for query in ("name=nobody", "name=../x", "name=%3Cb%3E", ""):
            self.assertEqual(self.get("/matrix/account?" + query)[0], 400, query)
        body = self.get("/matrix/account-remove?name=kim")[2]
        self.assertIn("The name can never be used again", body)
        self.agent.replies["matrix_devices"] = {"ok": False, "message": "slow"}
        self.assertIn("The devices could not be read", self.get("/matrix/account?name=kim")[2])

    def test_matrix_reads_fail_apart_and_offer_no_changes(self):
        forms = r'action="(/matrix-(?:account|restart|device|group)[a-z-]*)"'
        self.matrix_server_agent()
        every = ["/matrix-account-add", "/matrix-group-create", "/matrix-restart"]
        for op in ("matrix_profiles", "matrix_status", "matrix_accounts", "matrix_groups"):
            self.matrix_server_agent()
            self.agent.replies[op] = {"ok": False, "message": "canary slow"}
            status, _, body = self.get("/matrix")
            self.assertEqual(status, 200)
            self.assertIn("canary slow", body)
            found = re.findall(forms, body)
            self.assertEqual(found, {"matrix_profiles": every, "matrix_status": every[:2],
                                     "matrix_accounts": every[2:], "matrix_groups": every[::2]}[op], op)
            self.assertEqual('data-label="Profile"' in body, op != "matrix_profiles", op)
        for state in ("matrix_off", "directory_locked", "not_answering", "not_set_up", "unavailable", "busy"):
            self.matrix_server_agent()
            self.agent.replies["matrix_accounts"] = {"ok": True, "result": {"state": state}}
            if state == "busy":
                self.agent.replies["matrix_groups"] = {"ok": True, "result": {"state": state}}
            self.agent.requests.clear()
            body = html.unescape(self.get("/matrix")[2])
            self.assertIn(web.MATRIX_OFF[state], body)
            self.assertIn('id="m-agents"', body)
            # Restart stays: it needs only Matrix on and an unlocked directory (owner decision of 2026-12-29).
            self.assertEqual(re.findall(forms, body), ["/matrix-restart"], state)
            self.assertEqual(any(r.get("op") == "matrix_groups" for r in self.agent.requests), state == "busy")
            self.assertEqual("Not shown: see the message at the top." in body, state != "busy", state)
        for change in ({"enabled": False}, {"directory": "locked"}, {"directory": "unreadable"}):
            self.matrix_server_agent()
            self.agent.replies["matrix_status"]["result"].update(change)
            self.assertNotIn('action="/matrix-restart"', self.get("/matrix")[2], change)
        self.matrix_server_agent()
        self.agent.replies["matrix_status"]["result"].update(container="unhealthy")
        self.assertIn('action="/matrix-restart"', self.get("/matrix")[2])

    def test_matrix_admin_forms_send_exact_requests(self):
        self.matrix_server_agent()
        forms = self.matrix_forms()
        sent = {"/matrix-account-add": {"op": "matrix_account_create", "account": "new", "display_name": "New"},
                "/matrix-account-reset": {"op": "matrix_password_reset", "account": "kim"},
                "/matrix-account-update": {"op": "matrix_account_update", "account": "kim", "enabled": False},
                "/matrix-device-remove": {"op": "matrix_device_remove", "account": "kim", "device": "-a b"},
                "/matrix-account-remove": {"op": "matrix_account_remove", "account": "kim", "confirm": "kim"},
                "/matrix-restart": {"op": "matrix_restart"}}
        for path, request in sent.items():
            status, headers, _ = self.post(path, list(forms[path].items()))
            self.assertEqual(status, 200 if "once" in forms[path] else 303, path)
            self.assertEqual(self.writes()[-1], dict(request, client="192.0.2.7"), path)
        for fields, request in (({"display_name": "K"}, {"display_name": "K"}), ({"owner": "yes"}, {"owner": True}),
                                ({"enabled": "yes"}, {"enabled": True})):
            self.post("/matrix-account-update", list(dict(fields, account="kim").items()))
            self.assertEqual(self.writes()[-1], dict(request, op="matrix_account_update", account="kim",
                                                     client="192.0.2.7"))
        self.post("/matrix-device-remove", [("account", "kim"), ("all", "yes")])
        self.assertEqual(self.writes()[-1]["all"], True)

    def test_matrix_admin_forms_refuse_before_any_change(self):
        self.matrix_server_agent()
        for path, fields in self.matrix_forms().items():
            for kwargs in ({"origin": None}, {"origin": "https://assistant-files.example.test"}, {"origin": "null"},
                           {"token": None}, {"token": "x" * 43}, {"cookie": ""},
                           {"extra": {"Sec-Fetch-Site": "cross-site"}}):
                self.assertEqual(self.post(path, list(fields.items()), **kwargs)[0], 403, (path, kwargs))
        self.assertEqual(self.agent.requests, [])
        for path, fields in self.matrix_forms().items():
            bad = [dict(fields, extra="1"), dict(fields, account="A B")] if "account" in fields else [{}, {"restart": "no"}]
            if "password" in fields:
                bad += [dict(fields, password="short canary", again="short canary"),
                        dict(fields, password=self.MTYPED, again=self.MTYPED + "x"), dict(fields, once="x")]
            if path == "/matrix-account-add":
                bad += [dict(fields, display_name=""), dict(fields, display_name="a\u202eb")]
            if path == "/matrix-account-remove":
                bad += [dict(fields, typed="sam"), {"account": "kim"}]
            if path == "/matrix-account-update":
                bad += [{"account": "kim"}, dict(fields, owner="yes")]
            for each in bad:
                status, _, body = self.post(path, list(each.items()))
                self.assertEqual(status, 400, (path, each))
                self.assertNotIn("canary", body)
        self.assertEqual(self.writes(), [])

    def test_matrix_password_is_shown_once_and_a_reload_changes_nothing(self):
        self.matrix_server_agent()
        for path in ("/matrix-account-add", "/matrix-account-reset"):
            fields = list(self.matrix_forms()[path].items())
            status, headers, body = self.post(path, fields)
            self.assertEqual((status, headers["Cache-Control"], body.count(self.MPASS)), (200, "no-store", 1))
            self.assertIn('data-once="/matrix/account?name=', body)
            sent = len(self.writes())
            status, _, body = self.post(path, fields)
            self.assertEqual((status, len(self.writes())), (400, sent), path)
            self.assertNotIn(self.MPASS, body)
        self.agent.replies["matrix_password_reset"] = {"ok": True, "result": {"account": "kim"}}
        status, headers, body = self.post("/matrix-account-reset", [
            ("once", "c" * 22), ("account", "kim"), ("password", self.MTYPED), ("again", self.MTYPED)])
        self.assertEqual((status, self.writes()[-1]["password"]), (200, self.MTYPED))
        self.assertNotIn(self.MTYPED, body)
        self.assertNotIn(self.MTYPED, json.dumps(headers))
        for path in ("/matrix", "/matrix/account?name=kim"):
            body = self.get(path)[2]
            self.assertNotIn(self.MPASS, body)
            self.assertNotIn(self.MTYPED, body)

    def test_matrix_failures_never_read_as_done(self):
        fields = self.matrix_forms()
        refused = {"ok": False, "message": "That name is taken."}
        self.matrix_server_agent(matrix_account_create=refused)
        status, _, body = self.post("/matrix-account-add", list(fields["/matrix-account-add"].items()))
        self.assertEqual(status, 409)
        self.assertIn("That name is taken.", body)
        self.assertNotIn("may have happened", body)
        # A lost or unreadable answer: it may have happened.
        for reply in (b"junk", {"ok": True, "result": {}}, {"ok": True, "result": {"account": "kim", "password": "x"}},
                      {"ok": True, "result": {"account": "sam", "password": self.MPASS}}):
            for path in ("/matrix-account-reset", "/matrix-account-update"):
                self.matrix_server_agent()
                self.agent.replies[web.FORMS[path][0]] = reply
                each = dict(fields[path], **({"once": secrets.token_urlsafe(16)} if "once" in fields[path] else {}))
                status, _, body = self.post(path, list(each.items()))
                self.assertGreaterEqual(status, 500, (path, reply))
                self.assertIn("It may have happened", body)
                self.assertNotIn(self.MPASS, body)

    def test_matrix_account_job_page(self):
        self.matrix_server_agent(job={"ok": True, "result": {
            "id": JOB, "op": "matrix_account_update", "persona": None, "state": "unfinished",
            "message": "It did not finish in time.", "matrix": {"account": "kim", "error": "timeout"},
            "steps": [{"name": "matrix_account_update", "state": "unfinished", "output": []}]}})
        body = self.get(f"/job?id={JOB}")[2]
        for words in ("Change account kim", "unfinished", "It did not finish in time.", "Change the account",
                      'href="/matrix/account?name=kim"'):
            self.assertIn(words, body)

    # Matrix accounts for Hermes profiles (#632) ---------------------------

    MCODE = "K7QM2PZXAB"

    OWNER = {"name": "sam", "user_id": "@sam:example.test", "display_name": "Sam", "state": "active",
             "kind": "owner", "persona": None, "profile": None}

    def matrix_agent(self, rows=None, accounts=None, **more):
        row = {"profile": "default", "account": None, "state": "none", "chat": None, "pinned": False,
               "suggested": "assistant"}
        rows = [row] if rows is None else [dict(row, **each) for each in rows]
        self.personas(persona("assistant"), persona("plain", apps=("files",)))
        self.agent.replies["matrix_profiles"] = {"ok": True, "result": {"truncated": False, "personas": [
            {"persona": "assistant", "state": "ok", "profiles": rows, "truncated": False}]}}
        self.agent.replies["matrix_accounts"] = {"ok": True, "result": accounts or {
            "state": "ok", "accounts": [self.OWNER], "truncated": False}}
        self.agent.replies.setdefault("matrix_status", {"ok": True, "result": {"state": "unavailable"}})
        for op in ("matrix_profile_connect", "matrix_profile_disconnect", "matrix_profile_remove"):
            self.agent.replies[op] = {"ok": True, "result": {"job": JOB}}
        self.agent.replies["matrix_profile_code"] = {"ok": True, "result": {"code": self.MCODE, "expires_seconds": 600}}
        self.agent.replies.update(more)

    ROWS = [{"profile": "default", "account": "assistant", "state": "connected", "chat": "syncing", "pinned": True},
            {"profile": "work", "suggested": "assistant-work"},
            {"profile": "half", "account": "h1", "state": "adding"},
            {"profile": "off", "account": "d1", "state": "disconnected"},
            {"profile": "stuck", "account": "c1", "state": "cleanup_pending"},
            {"profile": "gone", "account": "m1", "state": "missing"}]

    def test_matrix_page_lists_profiles_with_the_buttons_for_each_state(self):
        self.matrix_agent(self.ROWS)
        status, headers, body = self.get("/matrix")
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        self.assertIn('href="/matrix" aria-current="page"', body)
        self.assertIn('<h2 id="m-agents">Agents</h2>', body)
        lines = re.findall(r'<th scope="row">assistant</th><td data-label="Profile" class="wrap">([a-z]+)</td>', body)
        self.assertEqual(lines, [row["profile"] for row in self.ROWS])      # one line per profile, connected or not
        actions = re.findall(r'href="/matrix/([a-z]+)\?persona=assistant&amp;profile=([a-z]+)"', body)
        self.assertEqual(actions, [("code", "default"), ("disconnect", "default"), ("remove", "default"),
                                   ("connect", "work"), ("connect", "half"), ("remove", "half"), ("connect", "off"),
                                   ("remove", "off"), ("remove", "stuck"), ("remove", "gone")])
        for words in ("Pair again", "Retry removal", "Profile is gone", "Add a phone", "can read each other"):
            self.assertIn(words, body)
        self.assertNotIn("coming soon", body.lower())
        self.assertEqual(self.writes(), [])

    def test_matrix_page_warns_of_a_connected_profile_without_a_model_key(self):
        connected = {"state": "connected", "chat": "syncing", "account": "a"}
        self.matrix_agent([dict(connected, model="none"), dict(connected, profile="work", account="b", model="none"),
                           dict(connected, profile="fine", account="c", model="ok"),
                           dict(connected, profile="unsure", account="d", model="unknown"),
                           dict(connected, profile="odd", account="f", model="<b>"),
                           dict(connected, profile="old", account="g"), {"profile": "idle", "model": "none"}])
        body = self.get("/matrix")[2]
        self.assertEqual(body.count("no model key"), 2)
        self.assertIn("Give the persona a key on the Secrets page.", body)
        self.assertIn("Disconnect, then Connect again, to give it the persona", body)
        self.assertNotIn("<b>", body)
        self.assertIn("shares its monthly limit", self.get("/matrix/connect?persona=assistant&profile=idle")[2])

    def test_matrix_phone_link_names_server_and_user_and_nothing_secret(self):
        self.matrix_agent()
        body = self.get("/matrix")[2]
        link = ("https://mobile.element.io/element/?account_provider=example.test"
                "&login_hint=mxid%3A%40sam%3Aexample.test")
        self.assertIn(f'href="{html.escape(link)}"', body)
        parsed = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)
        self.assertEqual(parsed, {"account_provider": ["example.test"], "login_hint": ["mxid:@sam:example.test"]})
        self.assertIn(web.qr_code.svg(link, "QR code of the Add a phone link below"), body)
        for words in ("does not contain your password", "Element's website", "home network or on Tailscale"):
            self.assertIn(words, html.unescape(body))
        self.assertNotIn(self.MCODE, body)

    def test_matrix_page_says_why_matrix_is_unusable_and_one_persona_hides_nothing(self):
        for state, words in web.MATRIX_OFF.items():
            self.matrix_agent(accounts={"state": state, "server": "canary"} if state != "owner_not_set" else
                              {"state": "ok", "accounts": [dict(self.OWNER, kind="person")]})
            body = html.unescape(self.get("/matrix")[2])
            self.assertIn(words, body, state)
            self.assertNotIn("Add a phone", body)
            self.assertNotIn("canary", body)
        for accounts in ({"state": "ok", "accounts": [dict(self.OWNER, user_id="@s:x.test/?a")]},
                         {"state": "ok", "accounts": [dict(self.OWNER, user_id=HOSTILE)]},
                         {"state": "ok", "accounts": [dict(self.OWNER, state="disabled")]}, {"state": HOSTILE}, ["x"]):
            self.matrix_agent(accounts=accounts)
            self.assertNotIn("Add a phone", self.get("/matrix")[2], accounts)
        self.matrix_agent()
        self.agent.replies["matrix_profiles"]["result"]["personas"].append(
            {"persona": "locked-one", "state": "locked", "profiles": []})
        body = self.get("/matrix")[2]
        self.assertIn("The persona is locked", body)
        self.assertIn("persona=assistant&amp;profile=default", body)
        self.agent.replies["matrix_profiles"] = {"ok": False, "message": "The agent could not complete the request."}
        status, _, body = self.get("/matrix")
        self.assertEqual(status, 200)
        self.assertIn("could not complete", body)

    def test_matrix_hostile_profile_and_account_names_are_dropped(self):
        self.matrix_agent([{"profile": HOSTILE}, {"profile": "../x"}, {"profile": "ok", "account": HOSTILE, "state": "connected"},
                           {"profile": "y", "state": HOSTILE}, {"profile": "a" * 64, "chat": HOSTILE, "suggested": HOSTILE}])
        self.agent.replies["matrix_profiles"]["result"]["personas"].append({"persona": HOSTILE, "state": "ok", "profiles": []})
        body = self.get("/matrix")[2]
        self.assertNotIn("<script>alert", body)
        self.assertEqual(re.findall(r'href="/matrix/[a-z]+\?persona=assistant&amp;profile=([^"]+)"', body), ["a" * 64])
        self.assertNotIn(HOSTILE, self.get(f"/matrix/connect?persona=assistant&profile={'a' * 64}")[2])

    def test_matrix_connect_form_from_the_persona_page(self):
        self.matrix_agent([{}, {"profile": "work", "suggested": "assistant-work"}])
        body = self.get("/persona?name=assistant")[2]
        self.assertIn('href="/matrix/connect?persona=assistant">Connect to Matrix</a>', body)
        self.assertNotIn("Connect to Matrix", self.get("/persona?name=plain")[2])
        status, _, body = self.get("/matrix/connect?persona=assistant")
        self.assertEqual(status, 200)
        self.assertIn('name="account" required maxlength="32"', body)
        self.assertIn('value="assistant"', body)
        self.assertIn('name="restart" value="yes" required', body)
        for words in ("interrupts its running chats and tasks", "up to an hour", "profile=work"):
            self.assertIn(words, html.unescape(body))
        body = self.get("/matrix/connect?persona=assistant&profile=work")[2]
        self.assertIn('value="assistant-work"', body)
        self.assertEqual(self.agent.requests[-2]["persona"], "assistant")      # one persona is read, not all
        for query in ("persona=../x", "persona=nobody", "persona=assistant&profile=nope", ""):
            self.assertEqual(self.get("/matrix/connect?" + query)[0], 400, query)
        self.assertEqual(self.writes(), [])
        # Nothing left to connect, or no profile yet: the Matrix page, not an error.
        for rows in (self.ROWS[:1], []):
            self.matrix_agent(rows)
            status, headers, _ = self.get("/matrix/connect?persona=assistant")
            self.assertEqual((status, headers["Location"]), (303, "/matrix"))

    def test_matrix_forms_send_exact_requests(self):
        self.matrix_agent(self.ROWS)
        cases = [
            ("/matrix-connect", [("profile", "work"), ("account", "assistant-work"), ("restart", "yes")],
             {"op": "matrix_profile_connect", "profile": "work", "account": "assistant-work", "restart": True}),
            ("/matrix-disconnect", [("profile", "default"), ("restart", "yes")],
             {"op": "matrix_profile_disconnect", "profile": "default", "restart": True}),
            ("/matrix-remove", [("profile", "default"), ("account", "assistant"), ("typed", "assistant"), ("restart", "yes")],
             {"op": "matrix_profile_remove", "profile": "default", "confirm_account": "assistant", "restart": True}),
        ]
        for path, fields, request in cases:
            status, headers, _ = self.post(path, [("persona", "assistant")] + fields)
            self.assertEqual((status, headers.get("Location")), (303, f"/job?id={JOB}"), path)
            self.assertEqual(self.writes()[-1], dict(request, persona="assistant", client="192.0.2.7"))

    def test_matrix_forms_refuse_before_any_change(self):
        self.matrix_agent(self.ROWS)
        good = {"/matrix-connect": {"persona": "assistant", "profile": "work", "account": "w", "restart": "yes"},
                "/matrix-disconnect": {"persona": "assistant", "profile": "default", "restart": "yes"},
                "/matrix-remove": {"persona": "assistant", "profile": "default", "account": "assistant",
                                   "typed": "assistant", "restart": "yes"},
                "/matrix-code": {"persona": "assistant", "profile": "default", "once": "o" * 22}}
        for path, fields in good.items():
            for kwargs in ({"origin": None}, {"origin": "https://assistant-files.example.test"}, {"origin": "null"},
                           {"token": None}, {"token": "x" * 43}, {"cookie": ""},
                           {"extra": {"Sec-Fetch-Site": "cross-site"}}):
                self.assertEqual(self.post(path, list(fields.items()), **kwargs)[0], 403, (path, kwargs))
            self.assertEqual(self.agent.requests, [], path)
        bad = [("persona", "../x"), ("persona", "hermes"), ("profile", "../x"), ("profile", HOSTILE), ("account", "A B"),
               ("account", "--restart"), ("typed", "other"), ("restart", "no"), ("restart", None), ("once", "short"),
               ("profile", None), ("extra", "1"), ("confirm", "yes")]
        for path, fields in good.items():
            for name, value in bad:
                if name in ("typed", "restart", "once", "account") and name not in fields:
                    continue
                changed = [(k, v) for k, v in dict(fields, **{name: value}).items() if v is not None]
                status, _, body = self.post(path, changed)
                self.assertEqual(status, 400, (path, name, value))
                self.assertNotIn("<script>alert", body)
        self.assertEqual(self.writes(), [])

    def test_matrix_refusal_from_the_agent_is_shown_on_the_form(self):
        self.matrix_agent(self.ROWS, matrix_profile_disconnect={"ok": False, "error": "busy",
                                                                "message": "Another persona change is running."})
        status, _, body = self.post("/matrix-disconnect", [("persona", "assistant"), ("profile", "default"), ("restart", "yes")])
        self.assertEqual(status, 409)
        self.assertIn("Another persona change is running.", body)
        self.assertIn('action="/matrix-disconnect"', body)

    def test_matrix_remove_page_needs_the_typed_name_and_says_what_stays(self):
        self.matrix_agent(self.ROWS)
        body = html.unescape(self.get("/matrix/remove?persona=assistant&profile=default")[2])
        for words in ("This is permanent", "may keep copies", "until it expires", 'name="typed" required'):
            self.assertIn(words, body)
        # A button that no longer fits the profile's state leads back, with nothing sent.
        self.assertEqual(self.get("/matrix/disconnect?persona=assistant&profile=work")[0], 400)
        self.assertEqual(self.writes(), [])

    def test_matrix_code_is_shown_once_and_never_from_a_get(self):
        self.matrix_agent([dict(self.ROWS[0], pinned=False)] + self.ROWS[1:])
        status, _, body = self.get("/matrix/code?persona=assistant&profile=default")
        self.assertEqual(status, 200)
        self.assertNotIn(self.MCODE, body)
        for words in ("accept the invitation", "within 10 minutes", "Pairing is needed once"):
            self.assertIn(words, body)
        once = re.search(r'name="once" value="([^"]+)"', body).group(1)
        self.assertEqual(self.writes(), [])
        fields = [("persona", "assistant"), ("profile", "default"), ("once", once)]
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            status, headers, body = self.post("/matrix-code", fields)
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        self.assertIn(f'id="matrix-code" data-secret>{self.MCODE}</code>', body)
        self.assertIn('data-copy="matrix-code" hidden', body)
        self.assertIn('<meta http-equiv="refresh" content="600;url=/matrix">', body)
        self.assertIn('data-once="/matrix/code?persona=assistant&amp;profile=default"', body)
        self.assertNotIn('class="qr"', body)             # no QR code: Element X has no link that fills in a message
        self.assertEqual(body.count(self.MCODE), 1)      # not in a link or an attribute
        self.assertNotIn(self.MCODE, log.getvalue())
        self.assertNotIn(self.MCODE, json.dumps(self.agent.requests))
        self.assertIn("Content-Security-Policy", headers)
        self.assertNotIn("style=", body)
        # A reload sends the same form: no new code is made, so the pairing is not reset.
        status, _, body = self.post("/matrix-code", fields)
        self.assertEqual(status, 400)
        self.assertIn("shown once", body)
        self.assertNotIn(self.MCODE, body)
        self.assertEqual(len(self.writes()), 1)
        self.assertNotIn(self.MCODE, self.get("/matrix/code?persona=assistant&profile=default")[2])

    def test_matrix_paired_profile_offers_only_pair_again_behind_a_confirmation(self):
        self.matrix_agent(self.ROWS)
        _, _, body = self.get("/matrix")
        self.assertIn("No code is needed again.", body)
        _, _, body = self.get("/matrix/code?persona=assistant&profile=default")
        self.assertIn("Paired. No code is needed again.", body)
        self.assertIn("The chat stops until you send the new code.", body)
        self.assertIn('name="pair_again" value="yes" required', body)
        self.assertNotIn(">Show code</button>", body)
        fields = [("persona", "assistant"), ("profile", "default")]
        self.post("/matrix-code", fields + [("once", "p" * 22), ("pair_again", "yes")])
        sent = [r for r in self.agent.requests if r["op"] == "matrix_profile_code"]
        self.assertIs(sent[-1]["pair_again"], True)
        count = len(sent)
        status, _, _ = self.post("/matrix-code", fields + [("once", "q" * 22), ("pair_again", "no")])
        self.assertEqual(status, 400)
        self.assertEqual(len([r for r in self.agent.requests if r["op"] == "matrix_profile_code"]), count)

    def test_matrix_code_refused_or_malformed_shows_no_code(self):
        for n, reply in enumerate(({"code": HOSTILE, "expires_seconds": 600}, {"code": self.MCODE},
                                   {"code": self.MCODE, "expires_seconds": "600"})):
            self.matrix_agent(self.ROWS, matrix_profile_code={"ok": True, "result": reply})
            status, _, body = self.post("/matrix-code", [("persona", "assistant"), ("profile", "default"), ("once", f"{n:022d}")])
            self.assertEqual(status, 502, reply)
            self.assertNotIn(self.MCODE, body)
        self.matrix_agent(self.ROWS, matrix_profile_code={"ok": False, "error": "not_syncing", "message": "Not syncing yet."})
        status, _, body = self.post("/matrix-code", [("persona", "assistant"), ("profile", "default"), ("once", "z" * 22)])
        self.assertEqual(status, 409)
        self.assertIn("Not syncing yet.", body)

    def matrix_job(self, op, state, **matrix):
        self.matrix_agent(job={"ok": True, "result": {
            "op": f"matrix_profile_{op}", "state": state, "persona": "assistant", "message": "Words from the agent.",
            "matrix": dict({"profile": "default"}, **matrix), "steps": [{"name": f"matrix_{op}", "state": state, "output": []}]}})
        return self.get(f"/job?id={JOB}")[2]

    def test_matrix_job_pages(self):
        body = self.matrix_job("connect", "running")
        self.assertIn("up to an hour", body)
        self.assertIn('content="2"', body)
        body = self.matrix_job("connect", "succeeded")
        self.assertIn('href="/matrix/code?persona=assistant&amp;profile=default">Show code</a>', body)
        self.assertIn("accept the invitation", body)
        self.assertNotIn('content="2"', body)
        body = self.matrix_job("remove", "unfinished")
        self.assertIn('class="banner" role="alert">Words from the agent.', body)
        self.assertIn('<span class="badge warn">unfinished</span>', body)
        self.assertNotIn("succeeded", body)
        body = self.matrix_job("disconnect", "failed", error="restart_needed")
        self.assertIn('href="/matrix/disconnect?persona=assistant&amp;profile=default">Confirm the restart</a>', body)
        self.assertNotIn(HOSTILE, self.matrix_job("connect", "succeeded", profile=HOSTILE))

    def test_qr_matches_an_independent_encoder_and_is_dark_on_white(self):
        # Made with python-qrcode 8 (level M, byte mode, same version and mask), the encoder this one does not use.
        rows = ["#######.#..##.#######", "#.....#..#.#..#.....#", "#.###.#.###...#.###.#", "#.###.#..#.##.#.###.#",
                "#.###.#..##.#.#.###.#", "#.....#.###...#.....#", "#######.#.#.#.#######", "..........##.........",
                "#.#...##.####..#..#.#", ".#.#...#.#....##.#.##", "..######.##..##.#..##", ".####....##.##..##.##",
                "..#.#.#...#..###..##.", "........#..#...#.....", "#######.#####.#.#.#.#", "#.....#...##.#...#..#",
                "#.###.#..#.#########.", "#.###.#..#.....#.##..", "#.###.#.###..#..#.###", "#.....#..##.#...#....",
                "#######.###..####...#"]
        self.assertEqual(["".join("#" if d else "." for d in row) for row in web.qr_code.matrix(self.MCODE)], rows)
        link = ("https://mobile.element.io/element/?account_provider=example.test"
                "&login_hint=mxid%3A%40sam%3Aexample.test")
        drawn = "\n".join("".join("#" if d else "." for d in row) for row in web.qr_code.matrix(link))
        self.assertEqual(hashlib.sha256(drawn.encode()).hexdigest(),
                         "f8818e1dd839a9fef67a3074722d516043460efb82434632946c03525f4efc9a")
        svg = web.qr_code.svg(self.MCODE, "label")
        self.assertIn('viewBox="0 0 29 29"', svg)      # 21 modules and a quiet zone of 4 each side
        self.assertIn('<rect width="29" height="29" fill="#fff"/><path fill="#000"', svg)
        self.assertNotIn(self.MCODE, svg)
        with self.assertRaises(ValueError):
            web.qr_code.matrix("x" * 667)


class IdentityTests(ConsoleTests):
    """#686: the statement of who is signed in goes to the agent with this request, and nowhere else."""

    vars().update({n: None for n in dir(ConsoleTests) if n.startswith("test_")})
    STATEMENT = "eyJzdWIiOiJzeW50aGV0aWMifQ." + "s" * 86

    def test_each_request_forwards_its_own_statement_and_keeps_none(self):
        self.personas(persona("assistant"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            status, headers, body = self.get(headers={"X-Haven-Identity": self.STATEMENT})
        self.assertEqual(status, 200)
        self.assertTrue(self.agent.requests)
        self.assertEqual({r.get("identity") for r in self.agent.requests}, {self.STATEMENT})
        for text in (body, str(headers), err.getvalue()):
            self.assertNotIn(self.STATEMENT, text)
        self.agent.requests.clear()
        self.get()      # the next request has none: the last one's is gone
        self.assertEqual({r.get("identity") for r in self.agent.requests}, {None})

    def test_a_form_post_and_every_read_of_a_slow_page_carry_it(self):
        self.personas(persona("assistant"))
        self.post("/internet", [("persona", "assistant"), ("internet", "off")],
                  extra={"X-Haven-Identity": self.STATEMENT})
        self.get("/matrix", headers={"X-Haven-Identity": self.STATEMENT})
        self.assertIn("matrix_accounts", [r["op"] for r in self.agent.requests])
        self.assertEqual({r.get("identity") for r in self.agent.requests}, {self.STATEMENT})

    def test_two_statements_are_none(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        self.addCleanup(conn.close)
        conn.putrequest("GET", "/personas")
        conn.putheader("X-Haven-Identity", self.STATEMENT)
        conn.putheader("X-Haven-Identity", self.STATEMENT)
        conn.endheaders()
        conn.getresponse().read()
        self.assertEqual([r for r in self.agent.requests if "identity" in r], [])

    def test_an_agent_from_before_the_statement_still_answers_during_a_deploy(self):
        self.agent.replies["catalog"] = {"ok": False, "error": "bad_request", "message": "Unexpected field."}
        self.get("/create", headers={"X-Haven-Identity": self.STATEMENT})
        self.assertEqual([r.get("identity") for r in self.agent.requests if r["op"] == "catalog"],
                         [self.STATEMENT, None])


def owned(name, yours=True, **more):
    extra = {k: more.pop(k) for k in ("grant_until", "move_to", "opened") if k in more}
    return persona(name, access={"yours": yours, **extra}, **more)


class RoleTests(ConsoleTests):
    """#686: what each role is shown. The agent judges; the console only chooses the pages."""

    vars().update({n: None for n in dir(ConsoleTests) if n.startswith("test_")})
    ADMIN_LINKS = ('href="/status"', 'href="/secrets"', 'href="/encryption"', 'href="/system"')

    def refused_by_the_agent(self):
        refusal = {"ok": False, "error": "sign_in", "message": "Haven could not tell who is asking."}
        self.agent.reply = refusal
        self.agent.replies = {}

    def test_every_page_and_form_has_a_rule(self):
        posts = web.ADMIN_POSTS + web.USER_POSTS
        self.assertEqual(sorted(posts), sorted([*web.FORMS, "/diagnostic"]))
        self.assertFalse(set(web.ADMIN_PAGES) & set(web.USER_PAGES))
        # A page that do_GET handles but neither table names would answer 404 to everyone: find it here.
        source = inspect.getsource(web.Handler.do_GET)
        named = set(re.findall(r'"(/[a-z/-]*)"', source)) - {"/static/"}
        self.assertEqual(named - set(web.ADMIN_PAGES + web.USER_PAGES), set())
        # The console's tables agree with the agent's: a form is an admin's exactly when its operation is.
        loader = importlib.machinery.SourceFileLoader("agent_rules", str(HERE.parent / "agent" / "haven_admin_agent.py"))
        agent = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(agent)
        for path, (op, _) in web.FORMS.items():
            self.assertEqual(path in web.ADMIN_POSTS, agent.RULES[op][2] is None, path)

    def test_admin_pages_are_refused_to_a_user_and_to_nobody(self):
        for role in ("user", "missing"):
            if role == "user":
                self.agent.role = "user"
                self.personas(owned("mine"))
            else:
                self.refused_by_the_agent()
            for path in web.ADMIN_PAGES:
                self.agent.requests.clear()
                # A forged claim of "admin" does not outlast the agent's answer.
                status, headers, body = self.get(path, headers=statement("admin"))
                if role == "user" and path == "/":
                    self.assertEqual((status, headers["Location"]), (303, "/personas"))
                    continue
                self.assertEqual(status, 403, (role, path))
                self.assertEqual({r["op"] for r in self.agent.requests}, {"list_names"}, path)
                for link in self.ADMIN_LINKS:
                    self.assertNotIn(link, body, (role, path))
            self.assertEqual(self.status.requests, [])

    def test_admin_forms_are_refused_to_a_user_and_to_nobody(self):
        self.agent.role = "user"
        for path in web.ADMIN_POSTS:
            self.agent.requests.clear()
            status, _, _ = self.post(path, [], extra=statement("user"))
            self.assertEqual(status, 403, path)
            self.assertEqual(self.writes(), [], path)
        self.refused_by_the_agent()
        status, _, _ = self.post("/diagnostic", [], extra=statement("admin"))
        self.assertEqual(status, 403)
        self.assertEqual(self.status.requests, [])

    def test_the_menu_follows_the_agents_answer_not_the_browser(self):
        self.personas(owned("mine"))
        _, _, body = self.get("/personas")
        for link in self.ADMIN_LINKS:
            self.assertIn(link, body)
        self.agent.role = "user"
        for headers in (statement("admin"), {"Cookie": "role=admin"}, {"X-Haven-Identity": "garbage"}, {}):
            _, _, body = self.get("/personas?role=admin" if not headers else "/personas", headers=headers)
            for link in self.ADMIN_LINKS:
                self.assertNotIn(link, body, headers)
        # No answer about the role and no readable claim: the smaller menu.
        self.agent.role = None
        for headers, shown in ((statement("admin"), True), (statement("user"), False), (statement("root"), False),
                               ({"X-Haven-Identity": "x.y"}, False), ({}, False)):
            _, _, body = self.get("/personas", headers=headers)
            self.assertEqual('href="/secrets"' in body, shown, headers)

    def test_a_users_pages_hold_nothing_of_an_admins(self):
        self.agent.role = "user"
        self.personas(owned("mine", network="lan", internet="lan"))
        _, _, body = self.get("/persona?name=mine")
        self.assertIn('value="off"', body)
        self.assertNotIn('value="tailscale"', body)
        self.assertIn('An admin set "LAN only"', body)
        self.agent.replies["status"] = {"ok": True, "result": owned("mine")}
        _, _, body = self.get("/delete?persona=mine")
        self.assertNotIn('name="remove_from_backups"', body)
        self.agent.requests.clear()
        status, _, body = self.get("/create")
        self.assertIn('action="/create"', body)
        self.assertNotIn("encryption_status", [r["op"] for r in self.agent.requests])
        self.agent.requests.clear()
        status, _, body = self.get("/matrix")
        self.assertEqual(sorted(r["op"] for r in self.agent.requests), ["list_names", "matrix_profiles"])
        self.assertNotIn("/matrix-account", body)

    def test_the_owner_grants_ends_and_sees_who_opened(self):
        self.personas(owned("mine"))
        _, _, body = self.get("/persona?name=mine")
        self.assertIn('action="/grant"', body)
        self.assertNotIn('action="/end-access"', body)
        self.assertNotIn("Opened by", body)
        for opened, said in (([], "No admin has opened it yet."), (None, "could not be read"),
                             ("x", "could not be read"), ([1], "could not be read")):
            self.personas(owned("mine", grant_until=1798815600, opened=opened))
            _, _, body = self.get("/persona?name=mine")
            self.assertIn(said, body, opened)
            self.assertEqual("No admin has opened it yet." in body, opened == [], opened)
        self.personas(owned("mine", grant_until=1798815600, opened=[{"account": HOSTILE, "time": "then"}]))
        _, _, body = self.get("/persona?name=mine")
        self.assertIn("You gave admins access until <strong>2027-01-01 15:00 UTC</strong>", body)
        self.assertIn('action="/end-access"', body)
        self.assertIn("Opened by", body)
        self.assertNotIn("<script>alert", body)
        for path, fields, sent in (("/grant", [("hours", "24")], {"op": "grant_access", "hours": 24}),
                                   ("/end-access", [], {"op": "end_access"})):
            self.agent.requests.clear()
            self.agent.replies[sent["op"]] = {"ok": True, "result": {"done": True}}
            status, headers, _ = self.post(path, [("persona", "mine"), *fields])
            self.assertEqual((status, headers["Location"]), (303, "/persona?name=mine"))
            self.assertEqual(self.writes() or self.agent.requests,
                             [{**sent, "persona": "mine", "client": "192.0.2.7"}])
        for hours in ("0", "25", "-1", "1.5", "", "024"):
            self.agent.requests.clear()
            status, _, _ = self.post("/grant", [("persona", "mine"), ("hours", hours)])
            self.assertEqual(status, 400, hours)
            self.assertNotIn("grant_access", [r["op"] for r in self.agent.requests])

    def test_the_owner_accepts_a_move_by_typing_the_name(self):
        self.personas(owned("mine", move_to="bob"))
        _, _, body = self.get("/persona?name=mine")
        self.assertIn("read your past conversations with it, and what it remembers about you", body)
        self.assertIn("This ends its Matrix pairing.", body)
        self.assertIn('name="restart" value="yes" required', body)
        self.agent.replies["accept_move"] = {"ok": True, "result": {"job": JOB}}
        status, _, _ = self.post("/accept-move", [("persona", "mine"), ("typed", "other"), ("restart", "yes")])
        self.assertEqual((status, [r for r in self.agent.requests if r["op"] == "accept_move"]), (400, []))
        status, headers, _ = self.post("/accept-move", [("persona", "mine"), ("typed", "mine"), ("restart", "yes")])
        self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
        self.assertEqual([r for r in self.agent.requests if r["op"] == "accept_move"],
                         [{"op": "accept_move", "persona": "mine", "confirm": "mine", "restart": True,
                           "client": "192.0.2.7"}])
        self.agent.replies["job"] = {"ok": True, "result": {"op": "accept_move", "state": "succeeded",
                                                            "persona": "mine", "steps": []}}
        _, _, body = self.get(f"/job?id={JOB}")
        self.assertIn("mine has its new owner", body)
        self.assertNotIn('class="tiles"', body)

    def test_an_admin_who_is_not_the_owner_is_told_what_they_cannot_do(self):
        entry = owned("theirs", yours=False, apps=("hermes", "files"), routes=("files",))
        self.personas(entry)
        for path in ("/persona?name=theirs",):
            _, _, body = self.get(path)
            self.assertIn("only its owner can open it", body)
            self.assertNotIn('href="https://theirs-files.', body)
        _, _, body = self.get("/persona?name=theirs")
        self.assertIn("Only the owner can open this persona's apps", body)
        for form in ('action="/grant"', 'action="/end-access"', 'action="/accept-move"', 'action="/credential-reveal"'):
            self.assertNotIn(form, body)
        self.assertIn('action="/apps"', body)      # still theirs to manage
        row = {"profile": "default", "account": "a", "state": "connected", "chat": "syncing", "pinned": False,
               "off": False, "no_key": False, "suggested": "a"}
        self.agent.replies["matrix_profiles"] = {"ok": True, "result": {"truncated": False, "personas": [
            {"persona": "theirs", "state": "ok", "truncated": False, "profiles": [row]}]}}
        _, _, body = self.get("/matrix")
        self.assertIn("/matrix/disconnect?", body)
        self.assertNotIn("/matrix/code?", body)
        _, _, body = self.get("/matrix/code?persona=theirs&profile=default")
        self.assertIn("Only the owner of theirs can pair", body)
        self.assertNotIn('action="/matrix-code"', body)
        self.personas(owned("theirs", yours=False, apps=("hermes", "files"), routes=("files",),
                            grant_until=1798815600))
        _, _, body = self.get("/persona?name=theirs")
        self.assertIn('href="https://theirs-files.', body)
        self.assertIn('action="/credential-reveal"', body)
        self.assertIn("has given admins access until", body)
        self.assertNotIn('action="/grant"', body)


UID = "%s-0000-4000-8000-000000000000" % ("b" * 8)
LINK = "https://id.example.test/ui/reset?token=LINK-CANARY-123"
MATRIX_PASSWORD = "M" * 24


def account(name="bob", **more):
    return dict({"user": UID, "name": name, "role": "user", "disabled": False, "ready": True,
                 "owner_of_haven": False, "owns": 1, "limit": 3, "matrix": None}, **more)


class UsersTests(ConsoleTests):
    """#687: the Users page, its confirmation pages and what a change shows once."""

    vars().update({n: None for n in dir(ConsoleTests) if n.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.users(account())
        self.answer("user_remove_plan", accounts=[], taken=None)

    def users(self, *people, state="ok", matrix=True, assigned=True, message=""):
        self.agent.replies["users"] = {"ok": True, "result": {
            "state": state, "message": message, "people": list(people), "assigned": assigned, "truncated": False,
            "matrix": {"on": matrix, "state": "ok" if matrix else "matrix_off",
                       "accounts": ["sam"] if matrix else []}}}

    def answer(self, op, **result):
        self.agent.replies[op] = {"ok": True, "result": result}

    def once(self):
        return secrets.token_urlsafe(16)

    def test_every_person_and_change_is_there_and_nothing_posts_from_the_list(self):
        self.users(account(), account("ann", user=UID.replace("b", "a"), role="admin", owner_of_haven=True))
        status, headers, body = self.get("/users")
        self.assertEqual((status, headers["Cache-Control"]), (200, "no-store"))
        self.assertNotIn('method="post"', body)
        for do in ("reset", "role", "disable", "remove", "link", "limit", "invite"):
            self.assertRegex(body, f'(do={do}&|name="do" value="{do}")')
        self.assertIn('name="matrix" value="yes" checked', body)
        owner = body.split("<bdi>ann</bdi>")[1]
        self.assertNotRegex(owner, "do=(disable|remove|role)")
        self.assertIn('href="/users" aria-current="page"', body)
        self.assertEqual(self.writes(), [])

    def test_standard_users_get_no_page_and_no_menu_entry(self):
        self.agent.role = "user"
        self.personas(owned("mine"))
        self.assertNotIn('href="/users"', self.get("/personas", headers=statement("user"))[2])
        for path in ("/users", f"/users/confirm?do=disable&user={UID}"):
            self.assertEqual(self.get(path, headers=statement("user"))[0], 403, path)
        for path in web.USER_MANAGEMENT_PATHS:
            self.assertEqual(self.post(path, [("user", UID)], extra=statement("user"))[0], 403, path)
        self.assertNotIn("users", [r["op"] for r in self.agent.requests])
        self.assertEqual(self.writes(), [])

    def test_while_nothing_can_be_changed_the_page_says_so_and_offers_nothing(self):
        self.users(state="unavailable", message="Haven asks for its old password at the moment.")
        status, _, body = self.get("/users")
        self.assertEqual(status, 200)
        self.assertIn("old password", body)
        self.assertNotRegex(body, "<form|do=")
        self.assertNotIn("<form", self.get(f"/users/confirm?do=disable&user={UID}")[2])

    def test_matrix_that_is_off_offers_no_account(self):
        self.users(account(), matrix=False)
        body = self.get("/users")[2]
        self.assertNotIn('name="matrix"', body)
        self.assertIn("Matrix is turned off", body)
        status, _, body = self.get("/users/confirm?do=invite&person=eve&role=user&matrix=yes")
        self.assertEqual(status, 400)
        self.assertNotIn('action="/user-invite"', body)

    def test_names_are_escaped(self):
        self.users(account(HOSTILE))
        for path in ("/users", f"/users/confirm?do=remove&user={UID}", f"/users/confirm?do=disable&user={UID}"):
            body = self.get(path)[2]
            self.assertNotIn(HOSTILE, body, path)
            self.assertIn("&lt;script&gt;", body, path)

    def test_each_change_is_confirmed_with_the_name_from_the_agent(self):
        for query, action in (("do=reset", "reset"), ("do=role&role=admin", "role"), ("do=disable", "disable"),
                              ("do=enable", "enable"), ("do=remove", "remove"), ("do=link&account=sam", "link"),
                              ("do=limit&max_personas=5", "limit")):
            with self.subTest(action=action):
                status, _, body = self.get(f"/users/confirm?{query}&user={UID}&person=mallory")
                self.assertEqual(status, 200)
                self.assertIn(f'action="/user-{action}"', body)
                self.assertIn('name="person" value="bob"', body)
                self.assertNotIn("mallory", body)
        link = self.get(f"/users/confirm?do=link&account=sam&user={UID}")[2]
        self.assertRegex(link, "Haven name</dt><dd><strong>bob</strong>.*Matrix account</dt><dd><strong>sam")
        self.assertEqual(self.writes(), [])

    def test_a_confirmation_that_does_not_fit_is_refused(self):
        for query in (f"do=nothing&user={UID}", "do=disable&user=" + UID.replace("b", "f"),
                      f"do=link&account=other&user={UID}", f"do=role&role=root&user={UID}",
                      f"do=limit&max_personas=99&user={UID}", "do=invite&person=admin&role=user",
                      "do=invite&person=eve&role=root"):
            status, _, body = self.get("/users/confirm?" + query)
            self.assertEqual(status, 400, query)
            self.assertNotIn('method="post" action="/user-', body, query)

    def test_the_changes_send_exactly_their_fields(self):
        named = [("user", UID), ("person", "bob")]
        self.answer("user_role", done=True)
        self.answer("user_disable", done=True, job=JOB)
        self.answer("user_enable", done=True)
        self.answer("user_remove", done=True)
        self.answer("user_link_matrix", done=True)
        self.answer("set_persona_limit", done=True)
        for path, fields, request, location in (
                ("/user-role", [("role", "admin")], {"op": "user_role", "role": "admin"}, "/users"),
                ("/user-disable", [], {"op": "user_disable"}, f"/job?id={JOB}"),
                ("/user-enable", [], {"op": "user_enable"}, "/users"),
                ("/user-remove", [("typed", "bob")], {"op": "user_remove", "typed": "bob"}, "/users"),
                ("/user-link", [("account", "sam")], {"op": "user_link_matrix", "account": "sam"}, "/users"),
                ("/user-limit", [("max_personas", "5")], {"op": "set_persona_limit", "max_personas": 5}, "/users")):
            with self.subTest(path=path):
                status, headers, _ = self.post(path, named + fields)
                self.assertEqual((status, headers.get("Location")), (303, location))
                sent = {k: v for k, v in self.writes()[-1].items() if k != "client"}
                self.assertEqual(sent, dict(request, user=UID))

    def test_a_wrong_form_reaches_nothing(self):
        named = [("user", UID), ("person", "bob")]
        for path, fields in (("/user-remove", named + [("typed", "bobby")]), ("/user-role", named + [("role", "x")]),
                             ("/user-disable", [("user", "bob"), ("person", "bob")]),
                             ("/user-disable", named + [("extra", "1")]),
                             ("/user-link", named + [("account", "@sam")]),
                             ("/user-limit", named + [("max_personas", "21")]),
                             ("/user-invite", [("person", "eve"), ("role", "user")])):
            status, _, body = self.post(path, fields)
            self.assertEqual(status, 400, (path, fields))
        self.assertEqual(self.writes(), [])

    def test_the_link_and_password_are_shown_once_and_never_logged(self):
        self.answer("user_invite", name="eve", link=LINK, matrix={
            "account": "eve", "made": True, "linked": True, "password": MATRIX_PASSWORD})
        fields = [("once", self.once()), ("person", "eve"), ("role", "user"), ("matrix", "yes")]
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            status, headers, body = self.post("/user-invite", fields)
        self.assertEqual((status, headers["Cache-Control"], "Location" in headers), (200, "no-store", False))
        self.assertIn(LINK, body)
        self.assertIn(MATRIX_PASSWORD, body)
        self.assertIn('data-once="/users"', body)
        for secret in ("LINK-CANARY", MATRIX_PASSWORD):
            self.assertNotIn(secret, log.getvalue() + json.dumps(headers))
        self.assertEqual({k: v for k, v in self.writes()[-1].items() if k != "client"},
                         {"op": "user_invite", "person": "eve", "role": "user", "matrix": True})
        status, _, body = self.post("/user-invite", fields)      # a reload
        self.assertEqual(status, 400)
        self.assertNotIn("LINK-CANARY", body)
        self.assertEqual(len(self.writes()), 1)
        for path in ("/users", "/personas"):
            self.assertNotIn("LINK-CANARY", self.get(path)[2])

    def test_a_partly_made_invite_says_what_is_left(self):
        words = "The account was made but not linked: that account is another person's. Link it on their row."
        self.answer("user_invite", name="eve", link=LINK, matrix={
            "account": "eve", "made": True, "linked": False, "password": MATRIX_PASSWORD, "message": words})
        status, _, body = self.post("/user-invite", [("once", self.once()), ("person", "eve"), ("role", "user")])
        self.assertEqual(status, 200)
        self.assertIn(html.escape(words), body)
        self.assertIn('class="callout warn"', body)

    def test_a_refusal_and_a_lost_answer_are_told_apart(self):
        named = [("user", UID), ("person", "bob")]
        self.agent.replies["user_enable"] = {"ok": False, "error": "conflict", "message": "They are the last."}
        status, _, body = self.post("/user-enable", named)
        self.assertEqual(status, 409)
        self.assertNotIn("may have happened", body)
        self.agent.replies["user_enable"] = b"garbage"
        status, _, body = self.post("/user-enable", named)
        self.assertEqual(status, 502)
        self.assertIn("may have happened", body)
        self.answer("user_reset", name="bob", link="https://elsewhere.test/x")
        status, _, body = self.post("/user-reset", named + [("once", self.once())])
        self.assertEqual(status, 502)
        self.assertNotIn("elsewhere.test", body)


    def test_a_reset_says_what_happens_and_links_its_job(self):
        body = self.get(f"/users/confirm?do=reset&user={UID}")[2]
        self.assertIn("they see that you did this", body)
        self.answer("user_reset", name="bob", link=LINK, job=JOB)
        status, _, body = self.post("/user-reset", [("once", self.once()), ("user", UID), ("person", "bob")])
        self.assertEqual(status, 200)
        self.assertIn(f"/job?id={JOB}", body)

    def test_changing_a_matrix_account_waits_for_them(self):
        self.users(account(matrix="old", proposed="sam"))
        body = self.get("/users")[2]
        self.assertIn("Waiting for them to accept the Matrix account sam", body)
        self.assertIn("Change their Matrix account", body)
        self.assertIn("until bob accepts", self.get(f"/users/confirm?do=link&account=sam&user={UID}")[2])

    def test_the_signed_in_person_accepts_or_declines_their_own(self):
        self.answer("matrix_link", account="new", current="old")
        status, _, body = self.get("/matrix-link")
        self.assertEqual(status, 200)
        self.assertIn('value="no">Decline', body)
        self.assertIn('name="account" value="new"', body)
        self.assertEqual(self.writes(), [])
        self.answer("matrix_link_answer", job=JOB)
        for choice in ("yes", "no"):
            status, headers, _ = self.post("/matrix-link-answer", [("accept", choice), ("account", "new")])
            self.assertEqual((status, headers["Location"]), (303, f"/job?id={JOB}"))
            self.assertEqual({k: v for k, v in self.writes()[-1].items() if k != "client"},
                             {"op": "matrix_link_answer", "accept": choice == "yes", "account": "new"})
        self.assertEqual(self.post("/matrix-link-answer", [("accept", "perhaps"), ("account", "new")])[0], 400)
        self.assertEqual(self.post("/matrix-link-answer", [("accept", "yes")])[0], 400)
        self.answer("matrix_link", account=None, current=None)
        self.assertNotIn("<form", self.get("/matrix-link")[2].split("<main")[1])


    def test_a_matrix_account_that_is_not_locked_or_still_locked_is_said_and_can_be_retried(self):
        for person, words, do in (
                (account(disabled=True, matrix="old", locked=False), "is <strong>not</strong> locked", "disable"),
                (account(disabled=True, matrix="old", locked=None), "cannot be asked", "disable"),
                (account(matrix="old", locked=True, locked_by_haven=True), "is still locked", "enable")):
            with self.subTest(do=do, words=words):
                self.users(person)
                body = self.get("/users")[2]
                self.assertIn(words, body)
                self.assertRegex(body, f'class="callout warn"><p>[^/]*.*?do={do}&')
        self.users(account(disabled=True, matrix="old", locked=True))
        self.assertNotRegex(self.get("/users")[2], "not</strong> locked|still locked")

    def test_the_reset_and_disable_pages_say_what_goes(self):
        self.assertIn("password and code are removed", self.get(f"/users/confirm?do=reset&user={UID}")[2])
        self.assertIn("Matrix account is locked", self.get(f"/users/confirm?do=disable&user={UID}")[2])


    def test_the_remove_page_lists_what_goes_and_what_stays_and_offers_nothing_unless_it_can(self):
        page = f"/users/confirm?do=remove&user={UID}"
        row = {"account": "old", "private": 2, "shared": 3, "files": 5}
        self.answer("user_remove_plan", accounts=[row], taken=None)
        body = self.get(page)[2]
        for words in ("account is erased first", "<strong>old</strong>", "uploaded files: <strong>5</strong>",
                      "Read receipts", "see it come and go", "no encryption keys",
                      "deleted: <strong>2</strong>", "stay: <strong>3</strong>", "What stays in Matrix", "up to 7 days", "nobody can take it",
                      "kept by that persona itself", 'name="typed"'):
            self.assertIn(words, body)
        self.assertNotIn("Matrix chats", body)
        self.answer("user_remove_plan", accounts=[row, dict(row, account="older")], taken=None)
        body = self.get(page)[2]
        self.assertIn("<strong>older</strong> (an earlier account of theirs)", body)
        self.assertIn('action="/user-remove"', body)
        self.answer("user_remove_plan", accounts=[], taken="older")
        body = self.get(page)[2]
        self.assertIn("older was theirs and is now recorded", body)
        self.assertNotIn('action="/user-remove"', body)
        self.answer("user_remove_plan", accounts=[], taken=None)
        self.assertIn("nothing is removed on Matrix", self.get(page)[2])
        for broken in ({"matrix": "old"}, {"accounts": [dict(row, account="<b>")]}, {"accounts": [{}]}):
            self.answer("user_remove_plan", **broken)
            self.assertNotIn('action="/user-remove"', self.get(page)[2])
        self.agent.replies["user_remove_plan"] = {"ok": False, "error": "conflict", "message": "Matrix is off."}
        body = self.get(page)[2]
        self.assertIn("Matrix is off.", body)
        self.assertNotIn('action="/user-remove"', body)
        self.assertEqual(self.writes(), [])

    def test_an_unfinished_removal_offers_only_to_finish_it(self):
        self.users(account(disabled=True, matrix="old", removing=True))
        body = self.get("/users")[2]
        self.assertIn("Finish removal", body)
        self.assertEqual(set(re.findall(r"do=([a-z]+)&", body)), {"remove"})


class ConfigTests(unittest.TestCase):
    def test_config_validation(self):
        self.assertEqual(web.config({"TLS_DOMAIN": "Example.Test"}),
                         ("example.test", 8090, "/run/haven-admin/agent.sock"))
        for bad in ("", "localhost", "example.test;", "*.example.test", "a b.test", "example.test/x"):
            with self.assertRaises(SystemExit, msg=bad):
                web.config({"TLS_DOMAIN": bad})
        with self.assertRaises(SystemExit):
            web.config({"TLS_DOMAIN": "example.test", "HAVEN_ADMIN_PORT": "80"})
        with self.assertRaises(SystemExit):
            web.config({"TLS_DOMAIN": "example.test", "HAVEN_ADMIN_SOCKET": "agent.sock"})


    def test_render_needs_no_agent(self):
        page = web.render_personas(DOMAIN, [], error=None)
        self.assertIn("No personas are declared yet", page)



class CapabilityTests(ConsoleTests):
    """#604: the grouped dropdown beside Hermes, the saved selection and the finance starter."""

    # Reuse the fixture only, not the parent's tests.
    vars().update({n: None for n in dir(ConsoleTests) if n.startswith("test_")})

    CAPABILITIES = [
        {"id": "finance-calc", "label": "Finance calculator", "description": "Calculators.", "subject": "Finance",
         "network": "none"},
        {"id": "owl-retirement", "label": "Retirement planner (Owl)", "description": "Planning.",
         "subject": "Finance", "network": "none"},
    ]

    def setUp(self):
        super().setUp()
        apps = CATALOG["apps"] + [{"app": "hermes", "browser_route": True}] * all(
            a["app"] != "hermes" for a in CATALOG["apps"])
        self.agent.replies["catalog"] = {"ok": True, "result": {"apps": apps, "capabilities": self.CAPABILITIES}}

    def test_capabilities_render_grouped_and_the_finance_starter_preselects(self):
        self.personas()
        body = self.get("/create")[2]
        self.assertIn("<summary data-capability-count>Capabilities: none selected</summary>", body)
        self.assertIn("<legend>Finance</legend>", body)
        for item in self.CAPABILITIES:
            self.assertIn(item["label"], body)
        body = self.get("/create?with=finance")[2]
        self.assertIn("Capabilities: 2 selected", body)
        for name in ("hermes", "files"):
            self.assertRegex(body, f'name="apps" value="{name}" checked')

    def test_the_selection_is_validated_and_cleared_without_hermes(self):
        self.personas(persona("alpha", apps=("hermes", "files")))
        self.agent.replies["set_apps"] = {"ok": True, "result": {"job": JOB}}
        base = [("persona", "alpha"), ("apps", "hermes"), ("apps", "files")]
        self.assertEqual(self.post("/apps", base + [("capabilities", "finance-calc")])[0], 303)
        self.assertEqual(self.post("/apps", [("persona", "alpha"), ("apps", "files"),
                                             ("capabilities", "finance-calc")])[0], 303)
        self.assertEqual([r["capabilities"] for r in self.writes()], [["finance-calc"], []])
        self.agent.requests.clear()
        for bad in ([("capabilities", "nope")], [("capabilities", "finance-calc")] * 2):
            self.assertEqual(self.post("/apps", base + bad)[0], 400)
        self.assertEqual(self.writes(), [])


    def test_delete_archive_and_rehydrate_pages_say_what_happens_to_matrix_accounts(self):
        self.bulk_agent()
        self.agent.replies["status"] = {"ok": True, "result": persona("one", apps=())}
        for path, words in (("/delete?persona=one", web.MATRIX_ON_DELETE), ("/archive?persona=one", web.MATRIX_ON_ARCHIVE),
                            ("/bulk?action=delete&persona=one", web.MATRIX_ON_DELETE)):
            self.assertIn(words, self.get(path, headers={"Cookie": f"__Host-haven_admin_csrf={TOKEN}"})[2], path)
        for page_body, words in (
                (web.render_delete_archive_confirm("example.test", "one-20261201T000000Z", True, TOKEN), web.MATRIX_ON_DELETE),
                (web.render_restore_confirm("example.test", "one-20261201T000000Z", TOKEN), web.MATRIX_ON_RESTORE),
                *((web.render_archive_bulk("example.test", action, [{"archive": "one-20261201T000000Z", "encrypted": True}],
                                           [], TOKEN), text)
                  for action, text in (("rehydrate", web.MATRIX_ON_RESTORE), ("delete", web.MATRIX_ON_DELETE)))):
            self.assertIn(words, page_body)

    def test_matrix_job_notes_never_call_a_pending_part_done(self):
        def notes(*steps):
            return web.render_matrix_notes({"steps": [{"name": name, "matrix": note} for name, note in steps]})
        out = notes(("alpha/delete", {"state": "pending", "accounts": 1}),
                    ("beta/delete", {"state": "done", "accounts": 2, "unread": 1, "refused_files": 3, "other_rooms": 4}))
        first, second = out.split("</div>")[:2]
        self.assertIn('class="callout warn"', first)
        self.assertIn("NOT finished", first)
        self.assertNotIn("confirmed", first)
        for words in ("Matrix, beta", "confirmed", "file list of 1", "3 listed", "4 room"):
            self.assertIn(words, second)
        out = notes(("restore", {"state": "unlock_pending", "accounts": 1, "connect_again": ["a", HOSTILE]}))
        self.assertIn("NOT unlocked", out)
        self.assertIn("connect again", out)
        self.assertNotIn(HOSTILE, out)
        for note in (None, "done", {"state": "canary"}, {"state": ["done"]}, {"state": "done", "accounts": True},
                     {"state": "done", "accounts": 10**9}, {"state": "unlocked", "accounts": 0}):
            self.assertEqual(notes(("delete", note)), "", note)
        self.assertEqual(web.render_matrix_notes({"steps": [{"name": "delete"}]}), "")

    def test_status_page_shows_open_matrix_work_only_when_there_is_some(self):
        self.personas(persona("assistant"))
        def page(result):
            self.agent.replies["matrix_cleanups"] = {"ok": True, "result": result}
            return self.get("/status")[2]
        self.assertNotIn("Matrix still open", page({"state": "ok", "open": [], "truncated": False}))
        body = page({"state": "ok", "truncated": True, "open": [
            {"name": "work", "what": "cleanup", "reason": "not_answering"}, {"name": HOSTILE, "what": "lock", "reason": "waiting"}]})
        for words in ("Matrix still open", "work</strong>: removal from the server is not finished",
                      "did not answer", "Not every one is shown", "every 15 minutes"):
            self.assertIn(words, body)
        self.assertNotIn(HOSTILE, body)
        self.assertIn("record of Matrix cleanups cannot be read", page({"state": "record_unreadable"}))
        for result in ({"state": "timeout"}, {}, None):
            self.assertIn("could not be checked", page(result))
        self.agent.replies["matrix_cleanups"] = {"ok": False, "error": "x", "message": "no"}
        self.assertIn("could not be checked", self.get("/status")[2])

    def test_matrix_page_keeps_accounts_of_a_persona_with_hermes_off(self):
        self.matrix_agent(self.ROWS)
        self.agent.replies["matrix_profiles"]["result"]["personas"][0]["hermes"] = False
        body = self.get("/matrix")[2]
        self.assertIn("(Hermes is off)", body)
        self.assertIn('href="/matrix/remove?persona=assistant', body)
        for action in ("connect", "code"):
            self.assertNotIn(f'href="/matrix/{action}?persona=assistant', body)
        self.assertEqual(self.get("/matrix/code?persona=assistant&profile=default")[0], 400)


class NamesTests(ConsoleTests):
    """#713: a page that needs no more than the names asks for the names."""

    vars().update({n: None for n in dir(ConsoleTests) if n.startswith("test_")})

    ARCHIVE = "gone-20261201T000000Z"

    def setUp(self):
        super().setUp()
        self.personas(persona("assistant"))
        self.agent.replies["status"] = {"ok": True, "result": persona("assistant")}
        self.agent.replies["list_archives"] = {"ok": True, "result": {"archives": [
            {"archive": self.ARCHIVE, "persona": "gone", "archived": "2026-12-01T00:00:00Z", "size": 10}]}}

    def pages(self):
        name = self.ARCHIVE
        return ("/create", "/archives", f"/restore?archive={name}", f"/archives-bulk?action=rehydrate&archive={name}",
                f"/delete-archive?archive={name}", "/delete?persona=assistant", "/system", "/secrets",
                "/encryption", "/matrix", "/rotate-all", "/backup-run", "/credential-set?persona=assistant")

    def ops(self):
        return [r["op"] for r in self.agent.requests]

    def test_pages_that_need_only_names_never_ask_for_the_full_list(self):
        for path in self.pages():
            with self.subTest(path=path):
                self.agent.requests.clear()
                _, _, body = self.get(path)
                self.assertIn('href="/persona?name=assistant"', body)
                self.assertNotIn("list", self.ops())
                self.assertEqual(self.ops().count("list_names"), 1)     # one answer serves the request

    def test_an_agent_from_before_is_asked_for_the_full_list(self):
        self.agent.replies["list_names"] = {"ok": False, "error": "unknown_op", "message": "Unknown operation."}
        for path in self.pages():
            with self.subTest(path=path):
                self.agent.requests.clear()
                _, _, body = self.get(path)
                self.assertIn('href="/persona?name=assistant"', body)
                self.assertEqual((self.ops().count("list_names"), self.ops().count("list")), (1, 1))

    def test_a_failed_names_read_is_shown_and_not_replaced(self):
        self.agent.replies["list_names"] = {"ok": False, "error": "internal", "message": "names failed"}
        for path in ("/create", "/archives", f"/restore?archive={self.ARCHIVE}", "/secrets"):
            with self.subTest(path=path):
                self.agent.requests.clear()
                _, _, body = self.get(path)
                self.assertNotIn("list", self.ops())
                self.assertIn("names failed", body)

    def test_the_pairing_rule_holds_with_names_alone(self):
        self.personas(owned("theirs", yours=False), owned("mine"))
        row = {"profile": "default", "account": "a", "state": "connected", "chat": "syncing", "pinned": False,
               "off": False, "no_key": False}
        self.agent.replies["matrix_profiles"] = {"ok": True, "result": {"personas": [
            {"persona": name, "state": "ok", "profiles": [row]} for name in ("theirs", "mine")], "truncated": False}}
        _, _, body = self.get("/matrix")
        self.assertNotIn("list", self.ops())
        self.assertIn("/matrix/code?persona=mine", body)
        self.assertNotIn("/matrix/code?persona=theirs", body)

    def test_the_status_reads_run_side_by_side(self):
        others = ("deploy_status", "backup_status", "secrets_list", "matrix_cleanups")
        met, beside = threading.Barrier(2, timeout=5), threading.Event()
        real, overlapped = web.call_agent, []

        def call(path, request, *more):
            if request["op"] == "list":
                overlapped.append(beside.wait(5))      # another read is on its way while `list` runs
            elif request["op"] in others:
                beside.set()
                met.wait()          # returns only when a second of these is waiting too
            return real(path, request, *more)
        with mock.patch.object(web, "call_agent", call):
            status, _, _ = self.get("/status")
        self.assertEqual((status, overlapped, met.broken), (200, [True], False))
        self.assertEqual(sorted(self.ops()), sorted([*others, "list", "list_names"]))

    def test_containers_that_cannot_be_read_are_unknown(self):
        self.personas(persona("assistant", containers=None))
        _, _, body = self.get("/status")
        self.assertIn("The containers could not be read.", body)
        self.assertNotIn("0 stopped", body)



if __name__ == "__main__":
    unittest.main(verbosity=2)
