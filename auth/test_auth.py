"""Offline tests for the forward-auth login service.

Every test drives the real server over loopback. Nothing here touches a
network beyond localhost, Docker, or a live domain.
"""

import contextlib
import hashlib
import hmac
import http.client
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bcrypt  # noqa: E402
import app  # noqa: E402

# Tests bind loopback only, never the wildcard.
LOOPBACK = ".".join(["127", "0", "0", "1"])

DOMAIN = "example.test"
USER = "dummy-user"
PASSWORD = "dummy-password-not-real"
SECRET = "dummy-cookie-secret-not-real"
MAX_AGE = 86400
LOGIN = "https://" + DOMAIN + "/auth/login?next="
ROOT = "https://" + DOMAIN + "/"
SEEN = b"Invalid username or password"

HASH = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()

FAILED = {
    "wrong password": (USER, "wrong-password"),
    "wrong user": ("someone-else", PASSWORD),
    "empty": ("", ""),
    "no password": (USER, ""),
    "no user": ("", PASSWORD),
}


def base_env(**overrides):
    env = {
        "HAVEN_AUTH_USER": USER,
        "HAVEN_AUTH_HASH": HASH,
        "HAVEN_AUTH_COOKIE_SECRET": SECRET,
        "TLS_DOMAIN": DOMAIN,
    }
    env.update(overrides)
    return env


OWNER = "11111111-1111-4111-8111-111111111111"     # the owner of Haven


def write_map(directory, hosts=None, owner=OWNER, version=2):
    """The map of persona hostnames that scripts/persona-owner.py writes."""
    with open(os.path.join(directory, "map.json"), "w") as handle:
        json.dump({"version": version, "owner": owner, "hosts": hosts or {}}, handle)


class ServerCase(unittest.TestCase):
    """Boots the real handler on an ephemeral loopback port."""

    overrides = None

    def setUp(self):
        self.access = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.access)
        write_map(self.access)
        self.config = app.Config(base_env(HAVEN_AUTH_ACCESS_DIR=self.access, **(self.overrides or {})))
        self.assertTrue(self.config.ok, "test env must satisfy required variables")
        handler = type(
            "TestHandler",
            (app.Handler,),
            {
                "config": self.config,
                "limiter": app.RateLimiter(
                    self.config.rate_limit, self.config.rate_window
                ),
                "targets": app.TargetValidator(self.config.tls_domain),
                "fresh": app.FreshSessions(self.config.reauth_window),
                "admin": app.AdminSessions(
                    self.config.admin_key,
                    self.config.admin_max_age,
                    self.config.admin_idle,
                ),
            },
        )
        self.server = ThreadingHTTPServer((LOOPBACK, 0), handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("localhost", self.port, timeout=5)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def post(self, username, password, next_url=None):
        if next_url is None:
            next_url = "https://%s/welcome" % DOMAIN
        return self.request(
            "POST",
            "/auth/login",
            body=urllib.parse.urlencode(
                {"username": username, "password": password, "next": next_url}
            ),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    def verify(self, value=None, headers=None):
        sent = dict({"X-Forwarded-Host": DOMAIN}, **(headers or {}))     # Caddy always says
        if value is not None:
            sent["Cookie"] = "haven_auth=%s" % value
        return self.request("GET", "/verify", headers=sent)

    def signed(self, exp):
        return app.sign_expiry(SECRET.encode(), exp)

    def assert_login(self, location, original):
        self.assertEqual(location, LOGIN + urllib.parse.quote(original, safe=""))


class VerifyTests(ServerCase):
    def test_old_cookie(self):
        value = self.signed(int(time.time()) + 60)
        status, headers, _ = self.request("GET", "/verify",
                                          headers={"Cookie": "hybrid_ai_auth=" + value})
        self.assertEqual(status, 302)
        self.assertIn("auth/login", headers["Location"])

    def test_healthz_open(self):
        status, headers, body = self.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertNotIn("Set-Cookie", headers)
        self.assertIn(b"ok", body)

    def test_valid_cookie(self):
        status, headers, body = self.verify(self.signed(int(time.time()) + 300))
        self.assertEqual(status, 200)
        self.assertNotIn("Location", headers)
        self.assertEqual(body.strip(), b"ok")

    def test_bad_cookies(self):
        exp = int(time.time()) + 300
        _, _, signature = self.signed(exp).partition(".")
        flipped = ("0" if signature[0] != "0" else "1") + signature[1:]
        cases = {
            "expired": self.signed(int(time.time()) - 10),
            "bad signature": "%d.%s" % (exp, flipped),
            "missing": None,
            "garbage": "garbage",
            "dot only": ".",
            "non numeric": "abc.def",
            "extra parts": "123.456.789",
            "hex tail": "123.zz",
        }
        for label, value in cases.items():
            with self.subTest(case=label):
                status, headers, _ = self.verify(value)
                self.assertEqual(status, 302)
                self.assertTrue(headers["Location"].startswith(LOGIN))

    def test_next_rebuilt(self):
        status, headers, _ = self.verify(
            headers={
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": DOMAIN,
                "X-Forwarded-Uri": "/dashboard?tab=one&x=2",
            }
        )
        self.assertEqual(status, 302)
        self.assert_login(headers["Location"], "https://%s/dashboard?tab=one&x=2" % DOMAIN)

    def test_next_fallback(self):
        for proto, host, uri in (
            ("https", "evil.example", "/steal"),
            ("http", DOMAIN, "/downgrade"),
            ("https", "", "/no-host"),
        ):
            with self.subTest(proto=proto, host=host, uri=uri):
                status, headers, _ = self.verify(
                    headers={
                        "X-Forwarded-Proto": proto,
                        "X-Forwarded-Host": host,
                        "X-Forwarded-Uri": uri,
                    }
                )
                self.assertEqual(status, 302)
                self.assert_login(headers["Location"], ROOT)

    def test_cookie_signature(self):
        exp = int(time.time()) + 600
        value = app.sign_expiry(b"unit-secret", exp)
        message = str(exp).encode()
        expected = hmac.new(b"unit-secret", message, hashlib.sha256).hexdigest()
        self.assertEqual(value, message.decode() + "." + expected)
        self.assertEqual(app.verified_expiry(value, b"unit-secret"), exp)
        self.assertIsNone(app.verified_expiry(value, b"another-secret"))


class LoginTests(ServerCase):
    def test_form(self):
        status, _, body = self.request(
            "GET",
            "/auth/login?next=" + urllib.parse.quote("https://app.%s/x" % DOMAIN, safe=""),
        )
        self.assertEqual(status, 200)
        self.assertIn(b'<form method="post" action="/auth/login">', body)
        self.assertIn(b'name="username"', body)
        self.assertIn(b'name="password"', body)
        self.assertIn(b'name="next"', body)
        self.assertIn(('value="https://app.%s/x"' % DOMAIN).encode(), body)
        self.assertNotIn(b"<script", body)
        self.assertNotIn(b'src="', body)

    def test_hostile_next(self):
        hostile = [
            "http://%s/path" % DOMAIN,
            "https://evil.example/",
            "https://evil-%s/" % DOMAIN,
            "https://%s.evil.example/" % DOMAIN,
            "//evil.example/",
            "javascript:alert(1)",
            "/path",
            "",
            "https://user" + chr(64) + "host/" + DOMAIN,
            "https://user:pw" + chr(64) + DOMAIN + "/",
        ]
        for value in hostile:
            with self.subTest(value=value):
                status, _, body = self.request(
                    "GET", "/auth/login?next=" + urllib.parse.quote(value, safe="")
                )
                self.assertEqual(status, 200)
                self.assertIn(('value="%s"' % ROOT).encode(), body)

    def test_success_cookie(self):
        status, headers, _ = self.post(USER, PASSWORD)
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], "https://%s/welcome" % DOMAIN)
        cookie = headers["Set-Cookie"]
        for attribute in (
            "Domain=%s" % DOMAIN,
            "Path=/",
            "Secure",
            "HttpOnly",
            "SameSite=Lax",
            "Max-Age=%d" % MAX_AGE,
        ):
            self.assertIn(attribute, cookie)

        value = cookie.split(";", 1)[0].partition("=")[2]
        self.assertIsNotNone(app.verified_expiry(value, SECRET.encode()))
        self.assertEqual(self.verify(value)[0], 200)

    def test_success_next(self):
        status, headers, _ = self.post(USER, PASSWORD, next_url="https://evil.example/")
        self.assertEqual(status, 302)
        self.assertEqual(headers["Location"], ROOT)

    def test_generic_failure(self):
        seen = set()
        for label, (username, password) in FAILED.items():
            with self.subTest(case=label):
                status, headers, body = self.post(username, password)
                self.assertEqual(status, 401)
                self.assertIn(SEEN, body)
                self.assertNotIn("Set-Cookie", headers)
                self.assertNotIn("Location", headers)
                if username:
                    self.assertNotIn(username.encode(), body)
                if password:
                    self.assertNotIn(password.encode(), body)
                seen.add(
                    (
                        status,
                        body,
                        tuple(
                            sorted(
                                (k, v)
                                for k, v in headers.items()
                                if k.lower() != "date"
                            )
                        ),
                    )
                )
        self.assertEqual(len(seen), 1, "failures must be byte-identical")


class LongPasswordTests(ServerCase):
    """bcrypt reads 72 bytes; 5.x raises on more, 4.x did not. Same answers with either."""

    # 24 three-byte characters are the 72 bytes; the rest was never part of the hash.
    LONG = "\u20ac" * 24 + "tail"
    overrides = {
        "HAVEN_AUTH_HASH": bcrypt.hashpw(("\u20ac" * 24).encode(), bcrypt.gensalt(rounds=4)).decode(),
        "HAVEN_AUTH_RATE_LIMIT": "100",
    }

    def reauth(self, password):
        return self.request(
            "POST", "/auth/reauth",
            body=urllib.parse.urlencode({"password": password}),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": APEX,
                     "Cookie": "haven_auth=%s" % self.signed(int(time.time()) + 60)},
        )

    def test_an_existing_long_password_keeps_working(self):
        for password in (self.LONG, "\u20ac" * 24):
            self.assertEqual(self.post(USER, password)[0], 302)
            self.assertEqual(self.reauth(password)[0], 302)

    def test_a_wrong_long_password_is_refused_after_one_check(self):
        for password in ("x" * 73, "x" * 5000, "\u20ac" * 23 + "abcd", "\u20ac" * 23, "a\x00b" + "x" * 80):
            for attempt in (lambda: self.post(USER, password), lambda: self.reauth(password)):
                with mock.patch.object(app.bcrypt, "checkpw", wraps=bcrypt.checkpw) as checks:
                    status, _, body = attempt()
                self.assertEqual(status, 401, len(password))
                self.assertIn(SEEN, body)
                self.assertEqual(checks.call_count, 1, len(password))

    def test_a_malformed_stored_hash_still_costs_a_check(self):
        self.config.password_hash = b"not-a-hash"
        for attempt in (lambda: self.post(USER, self.LONG), lambda: self.reauth(self.LONG)):
            with mock.patch.object(app.bcrypt, "checkpw", wraps=bcrypt.checkpw) as checks:
                self.assertEqual(attempt()[0], 401)
            self.assertEqual(checks.call_count, 2)


class RateLimitTests(ServerCase):
    overrides = {"HAVEN_AUTH_RATE_LIMIT": "3", "HAVEN_AUTH_RATE_WINDOW": "60"}

    def test_rate_limit(self):
        for attempt in range(3):
            with self.subTest(attempt=attempt):
                self.assertEqual(self.post("nobody", "wrong")[0], 401)

        refused = self.post("nobody", "wrong")
        self.assertEqual(refused[0], 429)
        self.assertNotIn("Set-Cookie", refused[1])
        self.assertNotIn("Location", refused[1])

        # The window is still closed, so even correct credentials are refused.
        self.assertEqual(self.post(USER, PASSWORD)[0], 429)

        self.server.RequestHandlerClass.limiter._state.clear()
        self.assertEqual(self.post(USER, PASSWORD)[0], 302)


APEX = "https://" + DOMAIN
ADMIN = "https://admin." + DOMAIN
FRESH = "X-Haven-Reauth-Until"


class FrozenClock(ServerCase):
    """The clock stands still and moves only by at(). The limits are whole seconds, so on the real
    clock a second could pass between opening a session and reading it, and end it early."""

    def setUp(self):
        super().setUp()
        self.now = time.time()
        frozen = mock.patch.object(app.time, "time", lambda: self.now)
        frozen.start()
        self.addCleanup(frozen.stop)

    def at(self, offset):
        return mock.patch.object(app.time, "time", lambda: self.now + offset)


class ReauthTests(FrozenClock):
    """#411: POST /auth/reauth and the server-side freshness window.

    Since #492 the window is read only by GET /auth/admin-session (the password at console
    sign-in). No response carries X-Haven-Reauth-Until.
    """

    overrides = {"HAVEN_AUTH_RATE_LIMIT": "3", "HAVEN_AUTH_RATE_WINDOW": "60"}

    def cookie(self, exp=None):
        return self.signed(exp or int(time.time()) + 3600)

    def fresh_until(self, value):
        """The auth service's own record of the window, read straight from its store."""
        return self.server.RequestHandlerClass.fresh.until(value)

    def reauth(self, value, password=None, origin=APEX, next_url=None):
        if password is None:
            password = PASSWORD
        headers = {"Content-Type": "application/x-www-form-urlencoded"}
        if value is not None:
            headers["Cookie"] = "haven_auth=%s" % value
        if origin is not None:
            headers["Origin"] = origin
        return self.request(
            "POST",
            "/auth/reauth",
            body=urllib.parse.urlencode(
                {"password": password, "next": next_url or ADMIN + "/"}
            ),
            headers=headers,
        )

    def test_not_fresh_by_default(self):
        status, headers, _ = self.verify(self.cookie())
        self.assertEqual(status, 200)
        self.assertNotIn(FRESH, headers)

    def test_correct_password_sets_freshness(self):
        value = self.cookie()
        before = int(time.time())
        status, headers, _ = self.reauth(value)
        self.assertEqual((status, headers["Location"]), (302, ADMIN + "/"))
        self.assertNotIn("Set-Cookie", headers)
        status, headers, _ = self.verify(value)
        self.assertEqual(status, 200)
        self.assertNotIn(FRESH, headers)  # #492: the window is never sent to Caddy
        until = self.fresh_until(value)
        self.assertGreaterEqual(until, before + 300)
        self.assertLessEqual(until, int(time.time()) + 300)

    def test_admin_origin_accepted(self):
        self.assertEqual(self.reauth(self.cookie(), origin=ADMIN)[0], 302)

    def test_window_never_outlives_session(self):
        value = self.cookie(int(time.time()) + 60)
        self.assertEqual(self.reauth(value)[0], 302)
        until = self.fresh_until(value)
        self.assertLessEqual(until, int(time.time()) + 60)

    def test_wrong_password(self):
        value = self.cookie()
        for password in ("wrong-password", "", PASSWORD + "x"):
            with self.subTest(password=password):
                status, headers, body = self.reauth(value, password=password)
                self.assertEqual(status, 401)
                self.assertNotIn("Location", headers)
                self.assertNotIn("Set-Cookie", headers)
                self.assertIn(SEEN, body)
        self.assertIsNone(self.fresh_until(value))

    def test_expired_window(self):
        value = self.cookie()
        self.assertEqual(self.reauth(value)[0], 302)
        with self.at(299):
            self.assertIsNotNone(self.fresh_until(value))
        with self.at(301):
            self.assertIsNone(self.fresh_until(value))

    def test_not_replayable_across_sessions(self):
        mine = self.cookie(int(time.time()) + 3600)
        other = self.cookie(int(time.time()) + 3601)
        self.assertEqual(self.reauth(mine)[0], 302)
        self.assertIsNotNone(self.fresh_until(mine))
        # A different valid session never inherits the window.
        self.assertIsNone(self.fresh_until(other))
        # A forged cookie (bad signature) neither verifies nor sees it.
        forged = str(int(time.time()) + 3600) + "." + "0" * 64
        status, headers, _ = self.verify(forged)
        self.assertEqual(status, 302)
        self.assertNotIn(FRESH, headers)

    def test_server_state_keeps_no_cookie_or_password(self):
        value = self.cookie()
        self.reauth(value)
        store = self.server.RequestHandlerClass.fresh
        self.assertNotIn(value, store._until)
        self.assertNotIn(PASSWORD, repr(store._until))

    def test_restart_forgets_freshness(self):
        value = self.cookie()
        self.reauth(value)
        self.server.RequestHandlerClass.fresh._until.clear()
        self.assertIsNone(self.fresh_until(value))

    def test_origin_required_and_exact(self):
        value = self.cookie()
        bad = (
            None,
            "null",
            "http://" + DOMAIN,
            "https://evil.example",
            "https://" + DOMAIN + ".evil.example",
            "https://alice-files." + DOMAIN,
            "https://hermes." + DOMAIN,
            APEX + ":8443",
        )
        for origin in bad:
            with self.subTest(origin=origin):
                status, headers, _ = self.reauth(value, origin=origin)
                self.assertEqual(status, 403)
                self.assertNotIn("Location", headers)
        self.assertIsNone(self.fresh_until(value))

    def test_forged_origin_does_not_burn_rate_limit(self):
        value = self.cookie()
        for _ in range(6):
            self.assertEqual(self.reauth(value, origin="https://evil.example")[0], 403)
        self.assertEqual(self.reauth(value)[0], 302)

    def test_session_required(self):
        for value in (None, "garbage", self.signed(int(time.time()) - 5),
                      str(int(time.time()) + 60) + "." + "0" * 64):
            with self.subTest(value=value):
                status, headers, _ = self.reauth(value)
                self.assertEqual(status, 401)
                self.assertNotIn("Location", headers)
        # Unauthenticated posts do not spend the attempt budget either.
        self.assertEqual(self.reauth(self.cookie())[0], 302)

    def test_client_freshness_header_is_ignored(self):
        value = self.cookie()
        status, headers, _ = self.verify(value, headers={FRESH: str(int(time.time()) + 999)})
        self.assertEqual(status, 200)
        self.assertNotIn(FRESH, headers)

    def test_rate_limit_shared_with_login(self):
        value = self.cookie()
        for _ in range(3):
            self.assertEqual(self.reauth(value, password="nope")[0], 401)
        status, headers, _ = self.reauth(value)
        self.assertEqual(status, 429)
        self.assertNotIn("Location", headers)
        self.assertIsNone(self.fresh_until(value))
        # The login limiter is the same one: it is exhausted too.
        self.assertEqual(self.post(USER, PASSWORD)[0], 429)

    def test_next_is_validated(self):
        status, headers, _ = self.reauth(self.cookie(), next_url="https://evil.example/")
        self.assertEqual((status, headers["Location"]), (302, ROOT))

    def test_form_page(self):
        value = self.cookie()
        status, _, body = self.request(
            "GET",
            "/auth/reauth?next=" + urllib.parse.quote(ADMIN + "/", safe=""),
            headers={"Cookie": "haven_auth=" + value},
        )
        self.assertEqual(status, 200)
        self.assertIn(b'action="/auth/reauth"', body)
        self.assertIn(('value="%s/"' % ADMIN).encode(), body)
        # Caddy sends Referrer-Policy: no-referrer, under which browsers post
        # "Origin: null". The page must override it so the exact Origin check
        # below can pass for a real browser.
        self.assertIn(b'<meta name="referrer" content="same-origin">', body)
        status, headers, _ = self.request("GET", "/auth/reauth")
        self.assertEqual(status, 302)
        self.assertIn("auth/login", headers["Location"])

    def test_no_secret_in_logs_or_responses(self):
        value = self.cookie()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            outcomes = [
                self.reauth(value, password="wrong-secret-attempt"),
                self.reauth(value),
                self.reauth(value, origin="https://evil.example"),
            ]
            self.verify(value)
        logged = err.getvalue()
        self.assertIn("/auth/reauth", logged)
        for secret in (PASSWORD, "wrong-secret-attempt", value, value.split(".")[1],
                       SECRET, HASH):
            self.assertNotIn(secret, logged)
        for _, headers, body in outcomes:
            self.assertNotIn(PASSWORD.encode(), body)
            self.assertNotIn("Set-Cookie", headers)


class AdminSessionTests(FrozenClock):
    """#425: the host-only admin cookie and the /verify-admin gate."""

    HOST = "admin." + DOMAIN
    NAME = "__Host-haven_admin"

    def haven(self, exp=None):
        return self.signed(exp or int(time.time()) + 3 * 86400)

    def cookies(self, haven=None, admin=None):
        parts = []
        if haven is not None:
            parts.append("haven_auth=%s" % haven)
        if admin is not None:
            parts.append("%s=%s" % (self.NAME, admin))
        return {"Cookie": "; ".join(parts)} if parts else {}

    def make_fresh(self, haven):
        headers = {"Content-Type": "application/x-www-form-urlencoded",
                   "Cookie": "haven_auth=%s" % haven, "Origin": APEX}
        status = self.request(
            "POST", "/auth/reauth",
            body=urllib.parse.urlencode({"password": PASSWORD, "next": ADMIN + "/"}),
            headers=headers)[0]
        self.assertEqual(status, 302)

    def issue(self, haven, host=None, query=""):
        headers = dict(self.cookies(haven), Host=self.HOST if host is None else host)
        return self.request("GET", "/auth/admin-session" + query, headers=headers)

    def admin_cookie(self, headers):
        first = headers["Set-Cookie"].split(";")[0]
        name, _, value = first.partition("=")
        self.assertEqual(name, self.NAME)
        return value

    def gate(self, haven=None, admin=None, extra=None):
        headers = dict(self.cookies(haven, admin), **(extra or {}))
        return self.request("GET", "/verify-admin", headers=headers)

    def session(self):
        """A haven cookie with an open re-entry window and its admin cookie."""
        haven = self.haven()
        self.make_fresh(haven)
        status, headers, _ = self.issue(haven)
        self.assertEqual(status, 302)
        return haven, self.admin_cookie(headers)

    def test_haven_auth_alone_is_refused(self):
        haven = self.haven()
        status, headers, _ = self.gate(haven)
        self.assertEqual(status, 302)
        self.assertEqual(
            headers["Location"],
            "https://%s/auth/admin-session?next=%s"
            % (self.HOST, urllib.parse.quote(ADMIN + "/", safe="")),
        )
        self.assertNotIn("Set-Cookie", headers)
        # Fresh re-entry does not stand in for the admin cookie either.
        self.make_fresh(haven)
        self.assertEqual(self.gate(haven)[0], 302)

    def test_admin_cookie_alone_is_refused(self):
        haven, admin = self.session()
        for sent in (None, "", "garbage"):
            status, headers, _ = self.gate(sent, admin)
            self.assertEqual(status, 302)
            self.assertIn("/auth/login?next=", headers["Location"])

    def test_issue_needs_fresh_password(self):
        haven = self.haven()
        status, headers, _ = self.issue(haven, query="?next=" + urllib.parse.quote(ADMIN + "/job?id=1", safe=""))
        self.assertEqual(status, 302)
        self.assertNotIn("Set-Cookie", headers)
        loc = urllib.parse.urlsplit(headers["Location"])
        self.assertEqual((loc.netloc, loc.path), (DOMAIN, "/auth/reauth"))
        back = urllib.parse.parse_qs(loc.query)["next"][0]
        self.assertTrue(back.startswith(ADMIN + "/auth/admin-session?next="))
        self.make_fresh(haven)
        status, headers, _ = self.issue(haven, query="?next=" + urllib.parse.quote(ADMIN + "/job?id=1", safe=""))
        self.assertEqual((status, headers["Location"]), (302, ADMIN + "/job?id=1"))
        self.assertTrue(headers["Set-Cookie"].startswith(self.NAME + "="))

    def test_issue_after_the_window_closes_asks_for_the_password_again(self):
        """#492: the password is asked at sign-in. A closed window sends the browser to the form."""
        haven = self.haven()
        self.make_fresh(haven)
        with self.at(301):
            status, headers, _ = self.issue(haven)
        self.assertEqual(status, 302)
        self.assertNotIn("Set-Cookie", headers)
        self.assertEqual(urllib.parse.urlsplit(headers["Location"]).path, "/auth/reauth")

    def test_issue_needs_haven_auth(self):
        for sent in (None, "garbage", self.signed(int(time.time()) - 5)):
            status, headers, _ = self.issue(sent)
            self.assertEqual(status, 302)
            self.assertNotIn("Set-Cookie", headers)
            self.assertIn("/auth/login?next=", headers["Location"])

    def test_cookie_is_host_only_and_strict(self):
        haven = self.haven()
        self.make_fresh(haven)
        _, headers, _ = self.issue(haven)
        attrs = [part.strip() for part in headers["Set-Cookie"].split(";")]
        names = [part.split("=")[0].lower() for part in attrs]
        self.assertNotIn("domain", names)
        self.assertEqual(attrs[0].split("=")[0], "__Host-haven_admin")
        for flag in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/",
                     "Max-Age=%d" % self.config.admin_max_age):
            self.assertIn(flag, attrs)
        self.assertEqual(self.config.admin_max_age, 28800)
        self.assertEqual(self.config.admin_idle, 1800)

    def test_only_the_admin_host_issues(self):
        haven = self.haven()
        self.make_fresh(haven)
        for host in (DOMAIN, "alice-files." + DOMAIN, "hermes." + DOMAIN,
                     "evil-admin." + DOMAIN, "admin." + DOMAIN + ".evil.test", ""):
            status, headers, _ = self.issue(haven, host=host)
            self.assertEqual(status, 302, host)
            self.assertNotIn("Set-Cookie", headers, host)

    def test_next_stays_on_the_admin_host(self):
        haven = self.haven()
        self.make_fresh(haven)
        for hostile in ("https://evil.test/", "https://%s/x" % DOMAIN,
                        "https://alice-files.%s/" % DOMAIN, "http://%s/" % self.HOST,
                        "https://%s.evil.test/" % self.HOST, "//evil.test/"):
            location = self.issue(haven, query="?next=" + urllib.parse.quote(hostile, safe=""))[1]["Location"]
            self.assertEqual(location, ADMIN + "/", hostile)

    def test_both_cookies_pass_and_carry_no_freshness_header(self):
        haven, admin = self.session()
        status, headers, _ = self.gate(haven, admin)
        self.assertEqual(status, 200)
        self.assertNotIn(FRESH, headers)  # #492: no freshness header is sent to the console
        self.make_fresh(self.haven(int(time.time()) + 3 * 86400 + 1))
        # Another Haven login (another cookie value) does not carry the session.
        other = self.haven(int(time.time()) + 3 * 86400 + 1)
        self.assertEqual(self.gate(other, admin)[0], 302)

    def test_client_forged_freshness_header_is_ignored(self):
        haven, admin = self.session()
        with self.at(400):  # the real window (300 s) has closed
            status, headers, _ = self.gate(
                haven, admin, {FRESH: str(int(time.time()) + 9999)})
        self.assertEqual(status, 200)
        self.assertNotIn(FRESH, headers)

    def test_idle_limit(self):
        haven, admin = self.session()
        with self.at(1799):
            self.assertEqual(self.gate(haven, admin)[0], 200)
        # The use at +1799 restarts the idle clock; 1801 s of silence ends it.
        with self.at(1799 + 1500):
            self.assertEqual(self.gate(haven, admin)[0], 200)
        with self.at(1799 + 1500 + 1801):
            self.assertEqual(self.gate(haven, admin)[0], 302)
        with self.at(1799 + 1500):  # gone for good, not just late
            self.assertEqual(self.gate(haven, admin)[0], 302)

    def test_absolute_limit(self):
        haven, admin = self.session()
        offset = 0
        while offset < 28800 - 600:  # keep it busy so only the absolute limit applies
            offset += 600
            with self.at(offset):
                self.assertEqual(self.gate(haven, admin)[0], 200, offset)
        with self.at(28801):
            self.assertEqual(self.gate(haven, admin)[0], 302)

    def test_limits_are_settable(self):
        config = app.Config(base_env(HAVEN_AUTH_ADMIN_MAX_AGE="600", HAVEN_AUTH_ADMIN_IDLE="60"))
        self.assertEqual((config.admin_max_age, config.admin_idle), (600, 60))
        config = app.Config(base_env(HAVEN_AUTH_ADMIN_MAX_AGE="0", HAVEN_AUTH_ADMIN_IDLE="x"))
        self.assertEqual((config.admin_max_age, config.admin_idle), (28800, 1800))

    def test_never_outlives_the_haven_session(self):
        haven = self.haven(int(time.time()) + 120)
        self.make_fresh(haven)
        admin = self.admin_cookie(self.issue(haven)[1])
        with self.at(100):
            self.assertEqual(self.gate(haven, admin)[0], 200)
        with self.at(121):
            self.assertEqual(self.gate(haven, admin)[0], 302)

    def logout(self, admin, origin=None, host=None):
        headers = dict(self.cookies(None, admin), Host=host or self.HOST)
        if origin is not None:
            headers["Origin"] = origin
        return self.request("POST", "/auth/admin-logout", body="", headers=headers)

    def test_logout_revokes_the_cookie_value(self):
        haven, admin = self.session()
        status, headers, _ = self.logout(admin, origin=ADMIN)
        self.assertEqual(status, 302)
        cleared = headers["Set-Cookie"]
        self.assertTrue(cleared.startswith(self.NAME + "=;"))
        self.assertIn("Max-Age=0", cleared)
        self.assertNotIn("Domain", cleared)
        # Replaying the very same cookie value after logout fails.
        self.assertEqual(self.gate(haven, admin)[0], 302)

    def test_logout_refuses_other_origins_and_hosts(self):
        haven, admin = self.session()
        for origin, host in ((None, None), ("https://evil.test", None), (APEX, None),
                             ("https://alice-files." + DOMAIN, None), (ADMIN, DOMAIN)):
            status, headers, _ = self.logout(admin, origin=origin, host=host)
            self.assertEqual(status, 403, (origin, host))
            self.assertNotIn("Set-Cookie", headers)
        self.assertEqual(self.gate(haven, admin)[0], 200)
        self.assertEqual(self.request("GET", "/auth/admin-logout",
                                      headers=self.cookies(None, admin))[0], 404)

    def test_forged_and_foreign_values_are_refused(self):
        haven, admin = self.session()
        sid = admin.partition(".")[0]
        wrong_key = hmac.new(SECRET.encode(), sid.encode(), hashlib.sha256).hexdigest()
        for forged in (sid, sid + ".", sid + "." + "0" * 64, sid + "." + wrong_key,
                       "other." + admin.partition(".")[2], haven, "\xff.\xff", ""):
            self.assertEqual(self.gate(haven, forged)[0], 302, forged)

    def test_key_is_domain_separated_from_haven_auth(self):
        self.assertNotEqual(self.config.admin_key, self.config.cookie_secret)
        self.assertEqual(len(self.config.admin_key), 32)
        # A haven_auth cookie is never an admin cookie and vice versa.
        haven, admin = self.session()
        self.assertIsNone(app.verified_expiry(admin, self.config.cookie_secret))
        self.assertIsNone(app.verified_expiry(admin, self.config.admin_key))

    def test_restart_ends_sessions(self):
        haven, admin = self.session()
        fresh = app.AdminSessions(self.config.admin_key, 60, 60)
        self.assertFalse(fresh.check(admin, haven))

    def test_store_is_bounded(self):
        store = app.AdminSessions(self.config.admin_key, 3600, 3600)
        haven = self.haven()
        values = [store.issue(haven, int(time.time()) + 3600)
                  for _ in range(app.MAX_ADMIN_SESSIONS + 10)]
        self.assertLessEqual(len(store._rows), app.MAX_ADMIN_SESSIONS)
        self.assertTrue(store.check(values[-1], haven))

    def test_no_secret_in_logs(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            haven, admin = self.session()
            self.gate(haven, admin)
            self.logout(admin, origin=ADMIN)
        logged = err.getvalue()
        self.assertIn("/auth/admin-session", logged)
        for secret in (admin, admin.partition(".")[0], haven, SECRET, PASSWORD,
                       self.config.admin_key.hex()):
            self.assertNotIn(secret, logged)


class FreshSessionsTests(unittest.TestCase):
    def test_bounded_and_pruned(self):
        store = app.FreshSessions(60)
        exp = int(time.time()) + 3600
        for index in range(app.MAX_FRESH_ENTRIES + 50):
            store.mark("cookie-%d" % index, exp)
        self.assertLessEqual(len(store._until), app.MAX_FRESH_ENTRIES)
        self.assertIsNotNone(store.until("cookie-%d" % (app.MAX_FRESH_ENTRIES + 49)))

    def test_window_setting(self):
        self.assertEqual(app.Config(base_env()).reauth_window, 300)
        self.assertEqual(
            app.Config(base_env(HAVEN_AUTH_REAUTH_WINDOW="120")).reauth_window, 120
        )
        self.assertEqual(
            app.Config(base_env(HAVEN_AUTH_REAUTH_WINDOW="0")).reauth_window, 300
        )


class StartupTests(unittest.TestCase):
    def test_legacy_import(self):
        env = {name.replace("HAVEN_", "HYBRID_AI_"): value
               for name, value in base_env().items()}
        config = app.Config(env)
        self.assertTrue(config.ok)
        self.assertEqual(config.password_hash, HASH.encode())
        self.assertEqual(config.cookie_secret, SECRET.encode())

    def test_aliases(self):
        config = app.Config(base_env(HYBRID_AI_AUTH_COOKIE_SECRET="other-synthetic-secret"))
        self.assertFalse(config.ok)
        self.assertNotIn("other-synthetic-secret", str(config.missing))
        self.assertNotIn(SECRET, str(config.missing))


    app_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.py")

    def child_env(self, **overrides):
        # Inherit the parent environment. The child needs HOME/PYTHONPATH to
        # import bcrypt from user-site; a bare dict of auth vars is not enough.
        env = dict(os.environ)
        env.update(base_env(**overrides))
        return env

    def test_env_exits(self):
        for name in app.REQUIRED_ENV:
            for label, value in (("absent", None), ("blank", "   ")):
                with self.subTest(variable=name, case=label):
                    env = self.child_env()
                    if value is None:
                        env.pop(name)
                    else:
                        env[name] = value
                    result = subprocess.run(
                        [sys.executable, self.app_path],
                        env=env,
                        capture_output=True,
                        timeout=30,
                    )
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn(name.encode(), result.stderr)
                    for secret in (PASSWORD, SECRET, HASH):
                        self.assertNotIn(secret.encode(), result.stderr)

    def test_valid_env_runs(self):
        env = self.child_env(PORT="0")
        proc = subprocess.Popen(
            [sys.executable, self.app_path],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            time.sleep(1.0)
            self.assertIsNone(proc.poll(), "valid env must not exit")
        finally:
            proc.terminate()
            proc.wait(timeout=10)


class ImageHealthcheckTests(ServerCase):
    """Execute the image's probe against the real handler on a scratch port."""

    def probe(self, port):
        dockerfile = Path(__file__).with_name("Dockerfile").read_text()
        healthcheck = dockerfile.split("HEALTHCHECK ", 1)[1].split("\n\n", 1)[0]
        command = healthcheck.split("CMD ", 1)[1].strip()
        # Keep the shipped interpreter, URL host, path, timeout and status
        # predicate; only the port changes to avoid reserving production 8080.
        command = command.replace(":8080/healthz", f":{port}/healthz")
        return subprocess.run(
            shlex.split(command), capture_output=True, timeout=5, check=False
        )

    def test_image_probe_accepts_unauthenticated_health(self):
        self.assertEqual(self.probe(self.port).returncode, 0)

    def test_image_probe_rejects_unavailable_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.assertNotEqual(self.probe(self.port).returncode, 0)

    def test_image_probe_rejects_unhealthy_response(self):
        def unhealthy(handler):
            handler.send_response(503)
            handler.end_headers()

        self.server.RequestHandlerClass.do_GET = unhealthy
        self.assertNotEqual(self.probe(self.port).returncode, 0)


if __name__ == "__main__":
    unittest.main()
