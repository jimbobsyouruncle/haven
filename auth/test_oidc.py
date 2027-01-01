"""Offline tests for the sign-in through Kanidm (#683).

A fake Kanidm stands in for the one connection the service makes to it. The
signature tests need PyJWT and cryptography, which the image pins; where they
are missing those tests are skipped and the rest use unsigned tokens.
scripts/test-kanidm.py --real runs this file inside the built image, then signs
in against a real Kanidm.
"""

import base64
import contextlib
import functools
import hashlib
import hmac
import http.client
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest import mock
import urllib.parse

import app
from test_auth import DOMAIN, PASSWORD, ROOT, SECRET, USER, ServerCase

try:
    import jwt
    signs = jwt.algorithms.has_crypto
except ImportError:
    jwt, signs = None, False

ISSUER = "https://id.%s/oauth2/openid/haven" % DOMAIN
APEX = "https://" + DOMAIN
ADMIN = "admin." + DOMAIN


@functools.lru_cache(maxsize=None)
def signing_key(name):
    """A throwaway P-256 key, which ES256 needs, made by openssl and never stored here.

    The auth image has no openssl command, so test-kanidm.py --real makes the keys
    and mounts them at HAVEN_TEST_KEYS.
    """
    directory = os.environ.get("HAVEN_TEST_KEYS")
    if directory:
        return Path(directory, name + ".pem").read_text()
    return subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout"],
                          check=True, capture_output=True, text=True).stdout


def b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def assembled(header, claims, key=None):
    """A token no library should make: unsigned, or signed with a shared key."""
    text = b64(json.dumps(header).encode()) + "." + b64(json.dumps(claims).encode())
    return text + "." + (b64(hmac.new(key, text.encode(), hashlib.sha256).digest()) if key else "")


def write_private(path, text):
    """How the fixture hands the service a file: readable by its owner alone."""
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
        handle.write(text)


class FakeKanidm:
    def __init__(self):
        self.client_secret = secrets.token_urlsafe(32)
        self.people = {"ann": ["haven_admins"], "bob": ["haven_users"], "eve": []}
        self.disabled, self.codes, self.refresh, self.issued = set(), {}, {}, []
        self.down, self.extra, self.counter = False, {}, 0
        if signs:
            es256 = jwt.get_algorithm_by_name("ES256")
            public = json.loads(es256.to_jwk(es256.prepare_key(signing_key("kanidm")).public_key()))
            self.jwks = {"keys": [dict(public, kid="one", alg="ES256", use="sig")]}
        else:
            self.jwks = {"keys": []}

    def claims(self, person, nonce, auth_time, **changes):
        now = int(time.time())
        claims = {"iss": ISSUER, "aud": "haven", "azp": "haven", "sub": "uuid-" + person, "iat": now,
                  "exp": now + 900, "nonce": nonce, "auth_time": auth_time, "groups": self.people[person]}
        claims.update(self.extra)
        claims.update(changes)
        return claims

    def token(self, person, nonce, auth_time, **changes):
        claims = self.claims(person, nonce, auth_time, **changes)
        if not signs:
            return json.dumps(claims)
        return jwt.encode(claims, signing_key("kanidm"), algorithm="ES256", headers={"kid": "one"})

    def authorize(self, location, person, auth_time=None):
        """What Kanidm does in the browser: the callback's code and state."""
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(location).query))
        self.counter += 1
        code = "code-%d" % self.counter
        self.codes[code] = (person, query, int(time.time()) if auth_time is None else auth_time)
        return code, query["state"]

    def issue(self, person, nonce, auth_time):
        self.counter += 1
        refresh = "refresh-token-%d" % self.counter
        self.refresh[refresh] = (person, nonce, auth_time)
        token = self.token(person, nonce, auth_time)
        self.issued += [refresh, token]
        return {"id_token": token, "refresh_token": refresh, "access_token": "unused"}

    def call(self, domain, signin, path, form=None):
        if self.down:
            raise app._Unreachable()
        if path.endswith("public_key.jwk"):
            return self.jwks
        if signin["secret"] != self.client_secret:
            raise app._Refused(401)
        if form["grant_type"] == "authorization_code":
            person, query, auth_time = self.codes.pop(form["code"], (None, None, None))
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            if (person is None or form["redirect_uri"] != query["redirect_uri"]
                    or base64.urlsafe_b64encode(digest).decode().rstrip("=") != query["code_challenge"]):
                raise app._Refused(400)
            return self.issue(person, query["nonce"], auth_time)
        person, nonce, auth_time = self.refresh.pop(form["refresh_token"], (None, None, None))
        if person is None or person in self.disabled:
            raise app._Refused(400)
        return self.issue(person, nonce, auth_time)


class SignInCase(ServerCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory)
        self.overrides = {"HAVEN_AUTH_SIGNIN_DIR": self.directory}
        super().setUp()
        self.kanidm = app._Kanidm(DOMAIN, APEX + "/auth/oidc/callback", 86400)
        self.server.RequestHandlerClass.kanidm = self.kanidm
        self.fake = FakeKanidm()
        patches = [mock.patch.object(app, "_call", self.fake.call)]
        if not signs:
            patches.append(mock.patch.object(app, "_signed_claims", lambda keys, token, issuer: json.loads(token)))
        self.errors = io.StringIO()
        patches.append(contextlib.redirect_stderr(self.errors))
        for patch in patches:
            patch.__enter__()
            self.addCleanup(patch.__exit__, None, None, None)
        self.switch(True)

    def switch(self, on, client_secret=None):
        secret_now = self.fake.client_secret if client_secret is None else client_secret
        for name, text in (("client", secret_now), ("ca.pem", "dummy-ca")):
            path = Path(self.directory, name)
            if on:
                write_private(path, text + "\n")
            else:
                path.unlink(missing_ok=True)

    def get(self, path, *cookies, host=DOMAIN):
        headers = {"Host": host, "X-Forwarded-Host": host}      # Caddy always says
        if cookies:
            headers["Cookie"] = "; ".join(cookies)
        return self.request("GET", path, headers=headers)

    def begin(self, path="/auth/login", target=ROOT + "welcome", *cookies):
        """Start a sign-in; returns Kanidm's address and the browser's cookie."""
        status, headers, _ = self.get(path + "?next=" + urllib.parse.quote(target, safe=""), *cookies)
        self.assertEqual(status, 302)
        self.assertTrue(headers["Location"].startswith("https://id.%s/ui/oauth2?" % DOMAIN))
        return headers["Location"], headers["Set-Cookie"].split(";")[0]

    def finish(self, code, state, *cookies):
        return self.get("/auth/oidc/callback?" + urllib.parse.urlencode({"code": code, "state": state}), *cookies)

    def sign_in(self, person="ann", auth_time=None, path="/auth/login", cookies=()):
        location, browser = self.begin(path, ROOT + "welcome", *cookies)
        status, headers, body = self.finish(*self.fake.authorize(location, person, auth_time), browser, *cookies)
        cookie = headers.get("Set-Cookie", "").split(";")[0]
        return status, cookie if cookie.startswith("haven_auth=") else None, headers, body

    def session(self, person="ann", auth_time=None):
        status, cookie, _, _ = self.sign_in(person, auth_time)
        self.assertEqual(status, 302)
        return cookie

    def check(self, cookie):
        return self.get("/verify", cookie)[0]

    def age(self, seconds):
        """As if that much time had passed since Kanidm was last asked."""
        for row in self.kanidm._rows.values():
            row["checked"] -= seconds
            row["tried"] -= seconds


class SignInTests(SignInCase):
    def test_admin_signs_in(self):
        status, cookie, headers, body = self.sign_in()
        self.assertEqual((status, headers["Location"]), (302, ROOT + "welcome"))
        self.assertIn("Domain=%s; Path=/; Secure; HttpOnly; SameSite=Lax" % DOMAIN, headers["Set-Cookie"])
        self.assertEqual(self.check(cookie), 200)

    def test_request_to_kanidm(self):
        location, browser = self.begin()
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(location).query))
        self.assertEqual(query["code_challenge_method"], "S256")
        self.assertEqual(query["redirect_uri"], APEX + "/auth/oidc/callback")
        self.assertTrue(min(len(query[k]) for k in ("state", "nonce", "code_challenge")) >= 43)
        self.assertNotIn("max_age", query)
        self.assertTrue(browser.startswith("__Host-haven_oidc="))
        self.assertEqual(self.begin("/auth/login", ROOT, browser)[1], browser)

    def test_no_password_page(self):
        status, headers, body = self.get("/auth/login")
        self.assertEqual((status, body), (302, b""))
        status, headers, _ = self.post(USER, PASSWORD)
        self.assertEqual(status, 403)
        self.assertNotIn("Set-Cookie", headers)
        cookie = self.session()
        status, headers, _ = self.request("POST", "/auth/reauth", body="password=" + PASSWORD,
                                          headers={"Origin": APEX, "Cookie": cookie})
        self.assertEqual(status, 403)

    def test_admins_only(self):
        for person in ("bob", "eve"):
            with self.subTest(person=person):
                status, cookie, headers, body = self.sign_in(person)
                self.assertEqual((status, cookie), (403, None))
                self.assertIn(b"Only Haven admins", body)
        self.assertEqual(self.kanidm._rows, {})

    def test_bad_claims(self):
        for name, value in (("nonce", "other"), ("azp", "haven_webui"), ("groups", "haven_admins"), ("sub", 1)):
            with self.subTest(claim=name):
                self.fake.extra = {name: value}
                self.assertEqual(self.sign_in()[:2], (403, None))

    def test_replayed_or_altered_callback(self):
        location, browser = self.begin()
        code, state = self.fake.authorize(location, "ann")
        for changed in ((code, state + "x", browser), (code, state), (code, state, "__Host-haven_oidc=" + "a" * 43)):
            with self.subTest(changed=changed[1:]):
                status, headers, _ = self.finish(*changed)
                self.assertEqual(status, 403)
                self.assertNotIn("Set-Cookie", headers)
                location, browser = self.begin()
                code, state = self.fake.authorize(location, "ann")
        self.assertEqual(self.finish(code, state, browser)[0], 302)
        self.assertEqual(self.finish(code, state, browser)[0], 403)
        self.assertEqual(len(self.kanidm._rows), 1)

    def test_swapped_code(self):
        """A code issued for another sign-in fails PKCE."""
        first, _ = self.begin()
        code, _ = self.fake.authorize(first, "ann")
        second, browser = self.begin()
        _, state = self.fake.authorize(second, "ann")
        self.assertEqual(self.finish(code, state, browser)[0], 403)

    def test_old_sign_in_attempt(self):
        location, browser = self.begin()
        code, state = self.fake.authorize(location, "ann")
        self.kanidm._pending[state]["started"] -= app.SIGNIN_SECONDS
        self.assertEqual(self.finish(code, state, browser)[0], 403)

    def test_disabled_account_and_lost_role(self):
        self.assertLessEqual(app.RECHECK_SECONDS + app.KANIDM_TIMEOUT, 60)
        for change in (lambda: self.fake.disabled.add("ann"),
                       lambda: self.fake.people.update(ann=["haven_users"]),
                       lambda: self.fake.people.update(ann=[])):
            self.fake.disabled.clear()
            self.fake.people["ann"] = ["haven_admins"]
            cookie = self.session()
            for _ in range(2):      # the rotated refresh token is kept
                self.age(app.RECHECK_SECONDS)
                self.assertEqual(self.check(cookie), 200)
            change()
            self.age(app.RECHECK_SECONDS)
            self.assertEqual(self.check(cookie), 302)
            self.assertEqual(self.kanidm._rows, {})

    def test_kanidm_down(self):
        cookie = self.session()
        self.fake.down = True
        self.age(app.OUTAGE_SECONDS - 5)
        self.assertEqual(self.check(cookie), 200)
        self.age(5)
        self.assertEqual(self.check(cookie), 302)
        self.assertEqual(self.sign_in()[:2], (503, None))
        self.fake.down = False
        self.assertEqual(self.check(cookie), 302)

    def test_sign_out(self):
        cookie = self.session()
        status, _, _ = self.request("POST", "/auth/logout", headers={"Cookie": cookie, "Origin": "https://evil." + DOMAIN})
        self.assertEqual((status, self.check(cookie)), (403, 200))
        self.assertIn(b'action="/auth/logout"', self.get("/auth/logout", cookie)[2])
        status, headers, _ = self.request("POST", "/auth/logout", headers={"Cookie": cookie, "Origin": APEX})
        self.assertEqual(status, 302)
        self.assertIn("Max-Age=0", headers["Set-Cookie"])
        self.assertEqual(self.check(cookie), 302)

    def test_console_sign_out_link(self):
        status, headers, _ = self.get("/auth/admin-signout", host=ADMIN)
        self.assertEqual((status, headers["Location"]), (302, ROOT + "auth/logout"))

    def test_two_cookies(self):
        cookie = self.session()
        for on in (True, False):
            self.switch(on)
            for path in ("/verify", "/verify-admin", "/auth/login", "/auth/admin-session"):
                with self.subTest(path=path, kanidm=on):
                    self.assertEqual(self.get(path, cookie, "haven_auth=planted", host=ADMIN)[0], 403)
            status, _, _ = self.request("GET", "/verify", headers={"Cookie": cookie + "; " + cookie})
            self.assertEqual(status, 403)

    def test_console_needs_a_new_sign_in(self):
        old = int(time.time()) - 3600
        cookie = self.session(auth_time=old)
        status, headers, _ = self.get("/auth/admin-session", cookie, host=ADMIN)
        self.assertEqual(status, 302)
        self.assertTrue(headers["Location"].startswith(ROOT + "auth/reauth?next="))
        location, browser = self.begin("/auth/reauth", ROOT, cookie)
        self.assertIn("max_age=0", location)
        # Kanidm answering with the earlier sign-in is refused, prompt or no prompt.
        for claims in ({}, {"auth_time": None}):
            self.fake.extra = claims
            status, again, _, _ = self.sign_in(auth_time=old, path="/auth/reauth", cookies=(cookie,))
            self.assertEqual((status, again), (403, None))
        self.fake.extra = {}
        status, fresh, _, _ = self.sign_in(path="/auth/reauth", cookies=(cookie,))
        self.assertEqual(status, 302)
        self.assertEqual(self.check(cookie), 302)       # the earlier session is replaced
        status, headers, _ = self.get("/auth/admin-session", fresh, host=ADMIN)
        admin = headers["Set-Cookie"].split(";")[0]
        self.assertTrue(admin.startswith("__Host-haven_admin="))
        self.assertEqual(self.get("/verify-admin", fresh, admin, host=ADMIN)[0], 200)
        self.fake.disabled.add("ann")
        self.age(app.RECHECK_SECONDS)
        self.assertEqual(self.get("/verify-admin", fresh, admin, host=ADMIN)[0], 302)

    def test_console_limits_stay(self):
        self.assertEqual((self.config.admin_idle, self.config.admin_max_age), (1800, 28800))

    def test_switch(self):
        cookie = self.session()
        password = "haven_auth=" + app.sign_expiry(SECRET.encode(), int(time.time()) + 60)
        self.assertEqual((self.check(cookie), self.check(password)), (200, 302))
        self.fake.down = True
        self.switch(False)
        self.assertEqual((self.check(cookie), self.check(password)), (302, 200))
        self.assertEqual(self.post(USER, PASSWORD)[0], 302)
        self.assertEqual(self.finish("code", "state")[0], 404)
        self.switch(True)
        self.assertEqual(self.check(password), 302)
        # On but unreadable: nobody, and still no password.
        self.switch(True, client_secret="")
        self.assertEqual((self.check(password), self.post(USER, PASSWORD)[0]), (302, 403))
        status, _, body = self.get("/auth/login")
        self.assertEqual(status, 503)
        self.assertIn(b"sign-in off", body)

    def test_switch_is_not_on_the_web(self):
        before = sorted((p.name, p.read_bytes()) for p in Path(self.directory).iterdir())
        for method in ("GET", "POST"):
            for path in ("/auth/sign-in", "/auth/sign-in/off", "/auth/kanidm"):
                self.assertEqual(self.request(method, path)[0], 404)
        self.assertEqual(before, sorted((p.name, p.read_bytes()) for p in Path(self.directory).iterdir()))
        template = Path(__file__).resolve().parents[1] / "docker-compose.yml.tmpl"
        if template.exists():
            self.assertIn("- /etc/haven/kanidm/signin:/signin:ro\n", template.read_text())

    def test_no_token_leaves_the_service(self):
        seen = []
        location, browser = self.begin()
        code, state = self.fake.authorize(location, "ann")
        status, headers, body = self.finish(code, state, browser)
        cookie = headers["Set-Cookie"].split(";")[0]
        seen.append(str(headers) + body.decode())
        self.age(app.RECHECK_SECONDS)
        seen.append(str(self.get("/verify", cookie)[1:]))
        self.fake.disabled.add("ann")
        self.age(app.RECHECK_SECONDS)
        seen.append(str(self.get("/verify", cookie)[1:]))
        browser_saw = "".join(seen)
        logged = self.errors.getvalue()
        for secret in self.fake.issued + [self.fake.client_secret]:
            self.assertNotIn(secret, browser_saw + logged)
        self.assertIn("GET /auth/oidc/callback", logged)
        for secret in (code, state, cookie.partition("=")[2]):
            self.assertNotIn(secret, logged)

    def test_check_for_the_switch(self):
        self.assertEqual(app._check_signin(self.config), 0)
        self.switch(True, client_secret="wrong")
        self.assertEqual(app._check_signin(self.config), 1)
        self.switch(True)
        self.fake.down = True
        self.assertEqual(app._check_signin(self.config), 1)
        self.switch(False)
        self.assertEqual(app._check_signin(self.config), 1)


class EndedSessionTests(SignInCase):
    """#687: root's sessions.json ends sessions and says what to tell a person."""

    def setUp(self):
        super().setUp()
        self.published = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.published)
        config = self.server.RequestHandlerClass.config
        config.access_dir = config.statement_dir = self.published
        self.kanidm.access_dir = self.published
        self.now = int(time.time())

    def publish(self, ended=None, notices=None, links=None, text=None):
        Path(self.published, "sessions.json").write_text(text or json.dumps(
            {"version": 1, "ended": ended or {}, "notices": notices or {}, "links": links or {}}))

    def test_an_end_ends_the_open_session_at_once_and_wants_a_fresh_sign_in(self):
        cookie = self.session(auth_time=self.now - 100)
        self.assertEqual(self.check(cookie), 200)
        self.publish(ended={"uuid-ann": self.now - 50})
        self.assertEqual(self.check(cookie), 302)       # no wait for the next check with Kanidm
        self.assertEqual(self.kanidm._rows, {})
        # A browser still signed in at Kanidm is sent back there to sign in again.
        status, new, headers, _ = self.sign_in(auth_time=self.now - 100)
        self.assertEqual((status, new), (302, None))
        self.assertIn("max_age=0", headers["Location"])
        status, new, _, _ = self.sign_in(auth_time=int(time.time()), path="/auth/login")
        self.assertEqual(status, 302)
        self.assertEqual(self.check(new), 200)

    def test_a_kanidm_that_does_not_sign_in_again_is_refused(self):
        self.publish(ended={"uuid-ann": self.now + 100})
        location, browser = self.begin()
        status, headers, _ = self.finish(*self.fake.authorize(location, "ann"), browser)
        again = headers["Location"]
        self.assertIn("max_age=0", again)
        status, headers, body = self.finish(*self.fake.authorize(again, "ann"), browser)
        self.assertEqual(status, 403)                   # once, not a loop
        self.assertEqual(self.kanidm._rows, {})

    def test_another_persons_session_stays(self):
        cookie = self.session()
        self.publish(ended={"uuid-bob": self.now + 100})
        self.assertEqual(self.check(cookie), 200)

    def test_a_file_that_cannot_be_read_opens_nothing_and_signs_nobody_in(self):
        cookie = self.session()
        self.publish(text="not json")
        self.assertEqual(self.check(cookie), 302)
        status, new, _, _ = self.sign_in()
        self.assertEqual((status, new), (503, None))
        self.publish()
        self.assertEqual(self.check(cookie), 200)

    def test_the_notice_is_shown_at_sign_in_until_dismissed(self):
        self.publish(notices={"uuid-ann": [{"at": self.now, "name": "<b>eve</b>", "what": "sign-in"}]},
                     links={"uuid-ann": "other"})
        status, cookie, headers, _ = self.sign_in()
        self.assertTrue(headers["Location"].startswith(APEX + "/auth/notice?next="), headers["Location"])
        for _ in range(2):      # reading it does not dismiss it
            status, _, body = self.get("/auth/notice?next=" + urllib.parse.quote(ROOT + "welcome"), cookie)
            self.assertEqual(status, 200)
            self.assertIn(b"&lt;b&gt;eve&lt;/b&gt;</strong> reset your sign-in", body)
            self.assertIn(b'name="viewport"', body)      # readable on a phone
            self.assertIn(b"/matrix-link", body)
        form = urllib.parse.urlencode({"next": ROOT + "welcome", "through": str(self.now)})
        for origin, who in (("https://evil." + DOMAIN, cookie), (APEX, "haven_auth=nothing")):
            status = self.request("POST", "/auth/notice", body=form, headers={"Origin": origin, "Cookie": who})[0]
            self.assertEqual(status, 403)
        status, headers, _ = self.request("POST", "/auth/notice", body=form,
                                          headers={"Origin": APEX, "Cookie": cookie})
        self.assertEqual((status, headers["Location"]), (302, ROOT + "welcome"))
        body = self.get("/auth/notice", cookie)[2]
        self.assertNotIn(b"reset your", body)
        self.assertIn(b"/matrix-link", body)        # a change waits until it is answered
        # A later reset is shown again; another person's is never shown.
        self.publish(notices={"uuid-ann": [{"at": self.now + 5, "name": "eve", "what": "Matrix password"}],
                              "uuid-bob": [{"at": self.now + 9, "name": "zed", "what": "sign-in"}]})
        body = self.get("/auth/notice", cookie)[2]
        self.assertIn(b"reset your Matrix password", body)
        self.assertNotIn(b"zed", body)


    def test_dismissing_never_hides_a_notice_that_is_not_there_yet(self):
        row = lambda at: {"at": at, "name": "eve", "what": "sign-in"}
        self.publish(notices={"uuid-ann": [row(self.now - 20), row(self.now - 10)]})
        cookie = self.sign_in()[1]
        headers = {"Origin": APEX, "Cookie": cookie}
        for through in ("999999999999", str(self.now), str(self.now - 15)):     # none is a published time
            form = urllib.parse.urlencode({"next": ROOT, "through": through})
            self.assertEqual(self.request("POST", "/auth/notice", body=form, headers=headers)[0], 403, through)
        self.assertIn(b"reset your", self.get("/auth/notice", cookie)[2])
        # A value from the future that is already stored hides nothing.
        with open(os.path.join(self.published, "dismissed.json"), "w") as out:
            json.dump({"uuid-ann": 999999999999}, out)
        self.assertIn(b"reset your", self.get("/auth/notice", cookie)[2])
        form = urllib.parse.urlencode({"next": ROOT, "through": str(self.now - 10)})
        self.assertEqual(self.request("POST", "/auth/notice", body=form, headers=headers)[0], 302)
        self.assertEqual(self.get("/auth/notice", cookie)[0], 302)


class OpenWebuiTests(SignInCase):
    """#693: Open WebUI keeps its own token in the browser, and opens without a form."""

    def setUp(self):
        super().setUp()
        self.marker = Path(self.directory, "webui")
        self.marker.touch()

    def answer(self, method, path, cookies=(), headers=None):
        """Status and every header, repeated ones included."""
        link = http.client.HTTPConnection("localhost", self.port, timeout=5)
        send = {"Host": DOMAIN, "X-Forwarded-Host": DOMAIN, **(headers or {})}
        if cookies:
            send["Cookie"] = "; ".join(cookies)
        try:
            link.request(method, path, headers=send)
            reply = link.getresponse()
            reply.read()
            return reply.status, reply.headers
        finally:
            link.close()

    def callback(self, person, cookies=()):
        location, browser = self.begin("/auth/login", ROOT, *cookies)
        code, state = self.fake.authorize(location, person)
        return self.answer("GET", "/auth/oidc/callback?" + urllib.parse.urlencode({"code": code, "state": state}),
                           (browser, *cookies))

    def forgets(self, headers):
        cleared = {value.split("=")[0] for value in headers.get_all("Set-Cookie") or () if "Max-Age=0" in value}
        return headers.get("Clear-Site-Data") == '"storage"' and {"token", "oauth_session_id"} <= cleared

    def test_a_new_sign_in_drops_open_webui_state(self):
        self.fake.people["cat"] = ["haven_admins"]
        status, headers = self.callback("ann")
        self.assertEqual(status, 302)
        self.assertTrue(self.forgets(headers))
        cookie = headers.get_all("Set-Cookie")[0].split(";")[0]
        self.assertTrue(cookie.startswith("haven_auth="))
        status, headers = self.callback("ann", (cookie,))       # the same person again, as for the console
        self.assertEqual(status, 302)
        self.assertFalse(self.forgets(headers))
        cookie = headers.get_all("Set-Cookie")[0].split(";")[0]
        status, headers = self.callback("cat", (cookie,))       # someone else in the same browser
        self.assertTrue(self.forgets(headers))

    def test_sign_out_drops_it(self):
        cookie = self.callback("ann")[1].get_all("Set-Cookie")[0].split(";")[0]
        status, headers = self.answer("POST", "/auth/logout", (cookie,), {"Origin": APEX, "Content-Length": "0"})
        self.assertEqual(status, 302)
        self.assertTrue(self.forgets(headers))

    def test_nothing_changes_while_open_webui_has_its_own_password(self):
        self.marker.unlink()
        status, headers = self.callback("ann")
        cookie = headers.get_all("Set-Cookie")[0].split(";")[0]
        self.assertFalse(self.forgets(headers))
        self.assertEqual(self.answer("GET", "/verify", (cookie,), self.page("/"))[0], 200)
        self.assertFalse(self.forgets(self.answer("POST", "/auth/logout", (cookie,), {"Origin": APEX})[1]))

    @staticmethod
    def page(uri, **changes):
        return {"X-Forwarded-Method": "GET", "X-Forwarded-Uri": uri, "Sec-Fetch-Dest": "document", **changes}

    def test_the_first_page_goes_to_kanidm(self):
        cookie = self.callback("ann")[1].get_all("Set-Cookie")[0].split(";")[0]
        status, headers = self.answer("GET", "/verify", (cookie,), self.page("/"))
        self.assertEqual((status, headers.get("Location")), (302, ROOT + "oauth/oidc/login"))
        # Never the sign-in's own pages, a signed-in browser, another site or an app's own request.
        for uri, cookies, changes in (
                ("/auth", (), {}), ("/auth?error=refused", (), {}), ("/oauth/oidc/callback?code=x", (), {}),
                ("/", ("token=abc",), {}), ("/", (), {"Sec-Fetch-Dest": "empty"}),
                ("/", (), {"X-Forwarded-Method": "POST"}), ("/", (), {"X-Forwarded-Host": ADMIN})):
            with self.subTest(uri=uri, cookies=cookies, changes=changes):
                got = self.answer("GET", "/verify", (cookie, *cookies), self.page(uri, **changes))[0]
                self.assertEqual(got, 200)


@unittest.skipUnless(signs, "PyJWT and cryptography are in the image")
class StatementKeyTests(unittest.TestCase):
    def test_the_identity_statement_is_signed_with_a_key_of_this_start(self):
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.serialization import load_pem_public_key

        with tempfile.TemporaryDirectory() as directory:
            first, second = app._new_signer(directory), app._new_signer(directory)
            self.assertEqual(os.listdir(directory), ["console.pub"])
            path = Path(directory, "console.pub")
            self.assertEqual(path.stat().st_mode & 0o777, 0o644)
            public = path.read_bytes()
        self.assertNotIn(b"PRIVATE", public)
        text, _, signature = app._statement(second, "uuid-ann", "admin", int(time.time())).partition(".")
        load_pem_public_key(public).verify(base64.urlsafe_b64decode(signature + "=="), text.encode())
        with self.assertRaises(InvalidSignature):        # an earlier start's key is not trusted
            load_pem_public_key(public).verify(first.sign(text.encode()), text.encode())


@unittest.skipUnless(signs, "PyJWT and cryptography are in the image")
class SignatureTests(SignInCase):
    def refused(self, token, nonce="n"):
        with self.assertRaises(app._Refused):
            self.kanidm._admin({"secret": self.fake.client_secret}, token, nonce)

    def test_signature_algorithm_issuer_audience_expiry(self):
        now = int(time.time())
        good = self.fake.token("ann", "n", now)
        self.kanidm._admin({"secret": self.fake.client_secret}, good, "n")
        head, _, signature = good.split(".")
        # Right in every claim, so each token below is refused for what it forges.
        claims = self.fake.claims("ann", "n", now)
        header = {"typ": "JWT", "kid": "one"}
        shared = secrets.token_bytes(32)
        symmetric = assembled(dict(header, alg="HS256"), claims, shared)
        jwt.decode(symmetric, shared, algorithms=["HS256"], audience="haven")     # well formed
        forged = {
            "another key": jwt.encode(claims, signing_key("other"), algorithm="ES256", headers={"kid": "one"}),
            "unknown key": jwt.encode(claims, signing_key("kanidm"), algorithm="ES256", headers={"kid": "two"}),
            "no signature": assembled(dict(header, alg="none"), claims),
            "shared key": symmetric,
            "changed claims": ".".join((head, b64(json.dumps(dict(claims, sub="uuid-eve")).encode()), signature)),
            "issuer": self.fake.token("ann", "n", now, iss=ISSUER + "x"),
            "audience": self.fake.token("ann", "n", now, aud="haven_webui"),
            "expired": self.fake.token("ann", "n", now, exp=now - 60),
            "not a token": "garbage",
        }
        for name, token in forged.items():
            with self.subTest(token=name):
                self.refused(token)


if __name__ == "__main__":
    unittest.main()
