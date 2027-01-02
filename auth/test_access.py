"""Offline tests for who may open which hostname, and for the signed identity statement (#685).

scripts/test-persona-access.py checks the same with a real Caddy in front. The
statements here are signed by openssl where cryptography is not installed, and
checked by scripts/haven_statement.py as the root agent will.
"""

import base64
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import app
from test_auth import DOMAIN, OWNER, SECRET, write_map
from test_oidc import SignInCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    import haven_statement
except ImportError:         # inside the image there is no scripts folder
    haven_statement = None

BOB = "22222222-2222-4222-8222-222222222222"
CAROL = "33333333-3333-4333-8333-333333333333"
ALICE = OWNER                                   # the owner of Haven
SHARED = [DOMAIN, "admin." + DOMAIN, "status." + DOMAIN]       # Haven's own sites for admins
HUB_HOST = "hub." + DOMAIN                                       # for everyone signed in (#691)
MINE = ["alice-hermes." + DOMAIN, "alice-files." + DOMAIN, "alice-canvas." + DOMAIN, "alice-sample." + DOMAIN]
THEIRS = ["bob-hermes." + DOMAIN, "bob-files." + DOMAIN]
UNKNOWN = ["nobody-hermes." + DOMAIN, "alice-unknown." + DOMAIN, "wiki." + DOMAIN, DOMAIN + ".", "evil.example"]
HUB = "https://hub.%s/" % DOMAIN
OPENING = {"X-Forwarded-Method": "GET", "Sec-Fetch-Dest": "document"}
WEBSOCKET = {"X-Forwarded-Method": "GET", "Connection": "Upgrade", "Upgrade": "websocket", "Accept": "text/html"}


def rows(owners, grant=None):
    """The map's hosts: {persona: owner}, every app of each; `grant` is {persona: end}."""
    found = {}
    for host in MINE + THEIRS:
        persona = host.split("-")[0]
        row = {"persona": persona, "owner": owners.get(persona)}
        if grant and persona in grant:
            row["grant"] = {"until": grant[persona]}
        found[host] = row
    return found


class AccessCase(SignInCase):
    def setUp(self):
        super().setUp()
        # A grant opens only once it is on record (#686).
        self.config.events_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.config.events_dir)
        self.publish()

    def publish(self, owners=None, grant=None, **changes):
        write_map(self.access, rows(owners or {"alice": ALICE, "bob": BOB}, grant), **changes)

    def person(self, user, role="admin"):
        """A live session. A standard user cannot get one until #687, so it is made here."""
        sid = "session-%s-%s" % (user, role)
        self.kanidm._rows[self.kanidm._key(sid)] = {
            "user": user, "role": role, "nonce": "n", "refresh": "r", "expires": int(time.time()) + 600,
            "checked": time.monotonic() + 600, "tried": time.monotonic(), "lock": app.threading.Lock()}
        return "haven_auth=" + sid

    def ask(self, host, cookie=None, **more):
        headers = {"X-Forwarded-Host": host, "X-Forwarded-Method": "GET"}
        if cookie:
            headers["Cookie"] = cookie
        headers.update(more)
        status, answer, body = self.request("GET", "/verify", headers=headers)
        answer.pop("Date", None)
        return status, answer, body

    def opens(self, host, cookie):
        """"open", "grant" or False."""
        status, answer, _ = self.ask(host, cookie)
        if status != 200:
            return False
        return "grant" if answer.get("X-Haven-Grant") == "1" else "open"


class Hostnames(AccessCase):
    def table(self, cookie, **expected):
        for group, want in expected.items():
            for host in {"shared": SHARED, "mine": MINE, "theirs": THEIRS, "unknown": UNKNOWN}[group]:
                with self.subTest(host=host):
                    self.assertEqual(self.opens(host, cookie), want)

    def test_owner(self):
        self.table(self.person(ALICE), shared="open", mine="open", theirs=False, unknown=False)
        # A standard user opens their own and nothing else.
        self.table(self.person(BOB, "user"), shared=False, mine=False, theirs="open", unknown=False)

    def test_another_user(self):
        self.table(self.person(CAROL, "user"), shared=False, mine=False, theirs=False, unknown=False)

    def test_admin_without_current_and_expired_grant(self):
        admin = self.person(CAROL)
        self.table(admin, shared="open", mine=False, theirs=False)
        self.publish(grant={"bob": int(time.time()) + 3600})
        self.table(admin, mine=False, theirs="grant", unknown=False)
        self.table(self.person(CAROL, "user"), theirs=False)      # a grant is for admins
        self.table(self.person(BOB, "user"), theirs="open")       # the owner needs none
        self.publish(grant={"bob": int(time.time()) - 1})
        self.table(admin, theirs=False)

    def test_a_grant_is_checked_on_every_request(self):
        now = int(time.time())
        admin = self.person(CAROL)
        self.publish(grant={"bob": now + 60})
        self.assertEqual(self.opens(THEIRS[0], admin), "grant")
        with mock.patch.object(app.time, "time", return_value=now + 60):     # the map is not rewritten
            self.assertFalse(self.opens(THEIRS[0], admin))
        self.publish(grant={"bob": now + app.GRANT_SECONDS + 60})            # longer than any grant
        self.assertFalse(self.opens(THEIRS[0], admin))

    def test_signed_out(self):
        for host in SHARED + [HUB_HOST] + MINE + THEIRS + UNKNOWN[:3]:
            for headers in ({}, OPENING, WEBSOCKET):
                status, answer, _ = self.ask(host, **headers)
                self.assertEqual(status, 302)
                self.assertTrue(answer["Location"].startswith("https://%s/auth/login?next=" % DOMAIN))

    def test_the_hostname_is_the_one_caddy_names(self):
        cookie = self.person(ALICE)
        self.assertTrue(self.opens(MINE[0].upper() + ":443", cookie))
        for bad in ("", MINE[0] + ", " + THEIRS[0], THEIRS[0] + ":" + MINE[0], "x@" + MINE[0], MINE[0] + "/x"):
            self.assertFalse(self.opens(bad, cookie), bad)
        status, _, _ = self.request("GET", "/verify", headers={"Cookie": cookie, "Host": MINE[0]})
        self.assertEqual(status, 404)

    def test_a_role_change_a_move_and_an_ended_grant_apply_to_the_next_request(self):
        admin, other = self.person(CAROL), self.person(BOB, "user")
        self.publish(grant={"bob": int(time.time()) + 60})
        self.assertEqual((self.opens(THEIRS[0], admin), self.opens(DOMAIN, admin)), ("grant", "open"))
        self.publish()                                                       # ended early
        self.assertFalse(self.opens(THEIRS[0], admin))
        self.publish(owners={"alice": ALICE, "bob": CAROL})                  # moved
        self.assertEqual((self.opens(THEIRS[0], admin), self.opens(THEIRS[0], other)), ("open", False))
        self.kanidm._rows[self.kanidm._key("session-%s-admin" % CAROL)]["role"] = "user"
        self.assertEqual((self.opens(THEIRS[0], admin), self.opens(DOMAIN, admin)), ("open", False))

    def test_the_password_login_is_the_owner_of_haven(self):
        self.switch(False)
        cookie = "haven_auth=" + app.sign_expiry(SECRET.encode(), int(time.time()) + 60)
        self.table(cookie, shared="open", mine="open", theirs=False, unknown=False)
        self.publish(grant={"bob": int(time.time()) + 60})
        self.table(cookie, theirs="grant")
        # Before owners are assigned nobody has a persona, and the map names no owner of Haven.
        write_map(self.access, rows({}), owner=None)
        self.table(cookie, shared="open", mine=False, theirs=False)

    def test_a_persona_without_an_owner_opens_for_nobody(self):
        self.publish(owners={"bob": BOB}, grant={"alice": int(time.time()) + 60})
        for cookie in (self.person(ALICE), self.person(CAROL)):
            self.table(cookie, mine=False)

    def test_an_unusable_map_opens_no_persona(self):
        owner, admin = self.person(ALICE), self.person(CAROL)
        good = rows({"alice": ALICE, "bob": BOB})
        path = Path(self.access, "map.json")

        def broken(text):
            path.unlink(missing_ok=True)
            if text is not None:
                path.write_text(text)

        def hosts(host, **row):
            return json.dumps({"version": 2, "owner": ALICE, "hosts": dict(good, **{
                host: dict({"persona": "alice", "owner": ALICE}, **row)})})

        cases = {
            "missing": None, "empty": "", "not JSON": "{", "a list": "[]",
            "an earlier release": json.dumps({"version": 1, "hosts": good}),
            "another version": json.dumps({"version": 3, "owner": ALICE, "hosts": good}),
            "a bad owner of Haven": json.dumps({"version": 2, "owner": "alice", "hosts": good}),
            "another domain": hosts("alice-files.other.example"),
            "a host of another persona": hosts("bob-files." + DOMAIN),
            "a shared site as a persona": hosts(DOMAIN),
            "a bad owner": hosts(MINE[0], owner="*"),
            "no owner field": json.dumps({"version": 2, "owner": ALICE, "hosts": {MINE[0]: {"persona": "alice"}}}),
            "an unknown field": hosts(MINE[0], public=True),
            "a bad grant": hosts(MINE[0], grant={"until": "never"}),
            "too large": json.dumps({"version": 2, "owner": ALICE, "hosts": good}) + " " * app.MAX_MAP_BYTES,
        }
        for name, text in cases.items():
            with self.subTest(case=name):
                broken(text)
                for host in MINE + THEIRS:
                    self.assertFalse(self.opens(host, owner))
                    self.assertFalse(self.opens(host, admin))
                self.assertEqual(self.opens(DOMAIN, admin), "open")     # Haven itself stays reachable
        broken(None)
        path.mkdir()
        self.assertFalse(self.opens(MINE[0], owner))
        path.rmdir()
        os.symlink(__file__, path)
        self.assertFalse(self.opens(MINE[0], owner))
        self.assertIn("map cannot be used", self.errors.getvalue())
        broken(None)
        self.publish()
        self.assertTrue(self.opens(MINE[0], owner))
        self.assertIn("map can be used again", self.errors.getvalue())


class Refusals(AccessCase):
    def test_a_persona_one_may_not_open_looks_like_a_name_that_does_not_exist(self):
        cases = {"opening a page": OPENING, "an older browser": {"X-Forwarded-Method": "GET", "Accept": "text/html"},
                 "a script": {}, "an image": {"Sec-Fetch-Dest": "image", "Accept": "text/html"},
                 "a POST": dict(OPENING, **{"X-Forwarded-Method": "POST"}), "a WebSocket": WEBSOCKET,
                 "a HEAD": {"X-Forwarded-Method": "HEAD", "Accept": "text/html"}}
        for who in (self.person(CAROL), self.person(CAROL, "user")):
            for name, headers in cases.items():
                with self.subTest(case=name):
                    answers = [self.ask(host, who, **headers) for host in [THEIRS[0], MINE[1]] + UNKNOWN]
                    self.assertEqual(answers, answers[:1] * len(answers))
                    status, answer, body = answers[0]
                    if name in ("opening a page", "an older browser"):
                        self.assertEqual((status, answer["Location"], answer["Cache-Control"], body),
                                         (302, HUB, "no-store", b""))
                    else:
                        self.assertEqual((status, body), (404, b"not found\n"))
                        self.assertNotIn("Location", answer)

    def test_havens_own_sites_never_send_anyone_to_the_hub(self):
        user = self.person(CAROL, "user")
        for host in SHARED:
            status, answer, body = self.ask(host, user, **OPENING)
            self.assertEqual((status, body), (403, b"forbidden\n"))
            self.assertNotIn("Location", answer)

    def test_the_hub_opens_for_everyone_signed_in(self):
        """#691: the only change to who can open what."""
        for who in (self.person(ALICE), self.person(CAROL), self.person(CAROL, "user"), self.person(BOB, "user")):
            for headers in ({}, OPENING, WEBSOCKET):
                status, answer, body = self.ask(HUB_HOST, who, **headers)
                self.assertEqual((status, body), (200, b"ok\n"))
                self.assertNotIn("X-Haven-Grant", answer)
        self.assertIsNone(app._decide(None, DOMAIN, None, CAROL, HUB_HOST, 0))      # still no role, no entry

    def test_only_admins_can_sign_in(self):
        self.assertEqual(self.sign_in("bob")[:2], (403, None))

    def test_the_console_gate_is_for_admins(self):
        cookie = self.person(CAROL, "user")
        admin = self.server.RequestHandlerClass.admin.issue(cookie.partition("=")[2], int(time.time()) + 60)
        status, headers, _ = self.get("/verify-admin", cookie, "__Host-haven_admin=" + admin, host="admin." + DOMAIN)
        self.assertEqual(status, 403)
        self.assertNotIn("X-Haven-Identity", headers)


class OpenSSLKey:
    """Signs as the service's key does, for hosts without cryptography."""

    def __init__(self, directory, name="key"):
        self.private = os.path.join(directory, name + ".pem")
        self.public = os.path.join(directory, name + ".pub")
        subprocess.run(["openssl", "genpkey", "-algorithm", "ed25519", "-out", self.private], check=True,
                       capture_output=True)
        subprocess.run(["openssl", "pkey", "-in", self.private, "-pubout", "-out", self.public], check=True,
                       capture_output=True)

    def sign(self, data):
        with tempfile.NamedTemporaryFile() as message:
            message.write(data)
            message.flush()
            return subprocess.run(["openssl", "pkeyutl", "-sign", "-inkey", self.private, "-rawin", "-in",
                                   message.name], check=True, capture_output=True).stdout


@unittest.skipUnless(haven_statement and shutil.which("openssl"), "needs scripts/ and openssl")
class Statements(AccessCase):
    def setUp(self):
        super().setUp()
        self.keys = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.keys)
        self.key = OpenSSLKey(self.keys)
        self.server.RequestHandlerClass.signer = self.key

    def check(self, statement, **more):
        return haven_statement.verify(statement, more.pop("purpose", "haven-console"), self.key.public, **more)

    def statement(self, cookie):
        admin = self.server.RequestHandlerClass.admin.issue(cookie.partition("=")[2], int(time.time()) + 60)
        status, headers, _ = self.get("/verify-admin", cookie, "__Host-haven_admin=" + admin, host="admin." + DOMAIN)
        self.assertEqual(status, 200)
        return headers.get("X-Haven-Identity")

    def test_the_console_is_told_who_is_asking(self):
        self.assertEqual(self.check(self.statement(self.person(CAROL))), (CAROL, "admin"))
        self.switch(False)
        cookie = "haven_auth=" + app.sign_expiry(SECRET.encode(), int(time.time()) + 60)
        self.assertEqual(self.check(self.statement(cookie)), (ALICE, "admin"))
        write_map(self.access, owner=None)
        self.assertIsNone(self.statement(cookie))       # no user ID, no statement

    def test_not_for_other_requests_and_never_logged(self):
        cookie = self.person(CAROL)
        status, headers, _ = self.ask(DOMAIN, cookie)
        self.assertNotIn("X-Haven-Identity", headers)
        statement = self.statement(cookie)
        self.assertNotIn(statement.split(".")[1], self.errors.getvalue())

    def test_forged_altered_expired_and_replaced_statements(self):
        now = int(time.time())
        good = app._statement(self.key, CAROL, "admin", now)
        self.assertEqual(self.check(good), (CAROL, "admin"))
        text, signature = good.split(".")
        claims = json.loads(base64.urlsafe_b64decode(text + "=" * (-len(text) % 4)))

        def signed(key=self.key, drop=(), **changes):
            body = {name: value for name, value in dict(claims, **changes).items() if name not in drop}
            part = app._b64(json.dumps(body).encode())
            return part + "." + app._b64(key.sign(part.encode()))

        other = app._statement(self.key, BOB, "user", now)
        refused = {
            "nothing": "", "not a statement": "a.b", "no signature": text, "unsigned": text + "." + "A" * 86,
            "forged with another key": signed(OpenSSLKey(self.keys, "other")),
            "altered": app._b64(json.dumps(dict(claims, sub=BOB)).encode()) + "." + signature,
            "altered signature": text + "." + ("A" if signature[0] != "A" else "B") + signature[1:],
            "claims of another statement": other.split(".")[0] + "." + signature,
            "signature of another statement": text + "." + other.split(".")[1],
            "another purpose": signed(purpose="haven-app"), "too long a life": signed(exp=now + 61),
            "no life": signed(exp=now), "from the future": signed(iat=now + 30, exp=now + 80),
            "unknown role": signed(role="root"), "no user": signed(sub="*"), "no purpose": signed(drop=("purpose",)),
            "an extra claim": signed(grant=True), "two in one": good + "." + signature, "a line more": good + "\n",
        }
        for name, statement in refused.items():
            with self.subTest(case=name):
                self.assertIsNone(self.check(statement))
        self.assertIsNone(self.check(good, now=now + app.STATEMENT_SECONDS))
        self.assertIsNone(self.check(good, purpose="haven-app"))
        self.assertIsNone(haven_statement.verify(good, "haven-console", self.keys + "/missing"))
        os.symlink(self.key.public, self.keys + "/link")
        self.assertIsNone(haven_statement.verify(good, "haven-console", self.keys + "/link"))


class OpenSSLFilesKey:
    """Signs and checks as the file browser's key does, for hosts without cryptography."""

    def __init__(self, directory, name="files"):
        self.directory = directory
        self.private = os.path.join(directory, name + ".pem")
        self.public = os.path.join(directory, name + ".pub")
        subprocess.run(["openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-384",
                        "-out", self.private], check=True, capture_output=True)
        subprocess.run(["openssl", "pkey", "-in", self.private, "-pubout", "-out", self.public], check=True,
                       capture_output=True)

    def __call__(self, data):
        return subprocess.run(["openssl", "dgst", "-sha384", "-sign", self.private], input=data, check=True,
                              capture_output=True).stdout

    def claims(self, statement):
        """The claims of a statement that this key signed, or None."""
        head, body, signature = statement.split(".")
        raw = base64.urlsafe_b64decode(signature + "==")
        parts = b""
        for number in (raw[:48], raw[48:]):
            number = number.lstrip(b"\0") or b"\0"
            number = (b"\0" if number[0] & 0x80 else b"") + number
            parts += bytes((2, len(number))) + number
        path = os.path.join(self.directory, "signature")
        with open(path, "wb") as out:
            out.write(bytes((0x30, len(parts))) + parts)
        checked = subprocess.run(["openssl", "dgst", "-sha384", "-verify", self.public, "-signature", path],
                                 input=(head + "." + body).encode(), capture_output=True, check=False)
        if checked.returncode or len(raw) != 96:
            return None
        assert json.loads(base64.urlsafe_b64decode(head + "==")) == {"alg": "ES384", "typ": "JWT"}
        return json.loads(base64.urlsafe_b64decode(body + "=="))


@unittest.skipUnless(shutil.which("openssl"), "needs openssl")
class FileBrowserStatements(AccessCase):
    def setUp(self):
        super().setUp()
        self.keys = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.keys)
        self.key = OpenSSLFilesKey(self.keys)
        # Through the wiring main() uses, with a plain function as _files_signer returns.
        with mock.patch.object(app, "_files_signer", lambda directory: lambda data: self.key(data)):
            app._install_signers(self.server, self.keys)
        self.host = "bob-files." + DOMAIN

    def told(self, host, cookie=None):
        status, headers, _ = self.ask(host, cookie)
        return status, headers.get("X-Haven-Files")

    def claims(self, cookie, host=None):
        status, statement = self.told(host or self.host, cookie)
        self.assertEqual(status, 200)
        return self.key.claims(statement)

    def test_who_is_told_what(self):
        now = int(time.time())
        claims = self.claims(self.person(BOB, "user"))
        self.assertEqual(set(claims), {"sub", "groups", "iat", "exp"})
        self.assertEqual((claims["sub"], claims["groups"]), (BOB, ["files-bob"]))
        self.assertLessEqual(claims["exp"] - claims["iat"], 60)
        self.assertGreater(claims["exp"], now)
        self.assertEqual(self.claims(self.person(ALICE), "alice-files." + DOMAIN)["groups"], ["files-alice"])

    def test_nobody_else_is_told_anything(self):
        now = int(time.time())
        for who, cookie in (("another user", self.person(CAROL, "user")), ("an admin", self.person(CAROL)),
                            ("signed out", None), ("an unknown session", "haven_auth=nobody")):
            with self.subTest(who=who):
                status, statement = self.told(self.host, cookie)
                self.assertNotEqual(status, 200)
                self.assertIsNone(statement)
        self.publish(grant={"bob": now - 1})
        self.assertEqual(self.told(self.host, self.person(CAROL)), (404, None))

    def test_only_on_a_file_browsers_own_hostname(self):
        cookie = self.person(ALICE)
        for host in ["alice-hermes." + DOMAIN, "alice-canvas." + DOMAIN, HUB_HOST, *SHARED]:
            with self.subTest(host=host):
                self.assertEqual(self.told(host, cookie), (200, None))

    def test_an_admin_on_a_grant_is_named_and_recorded_first(self):
        self.publish(grant={"bob": int(time.time()) + 600})
        self.assertEqual(self.claims(self.person(CAROL))["sub"], CAROL)
        self.assertTrue(os.listdir(self.config.events_dir))
        app._OPENED.clear()
        self.config.events_dir = "/nonexistent/events"
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.told(self.host, self.person(CAROL, "admin")), (503, None))

    def test_the_password_login_is_not_admin_to_the_file_browser(self):
        self.switch(False)
        cookie = "haven_auth=" + app.sign_expiry(SECRET.encode(), int(time.time()) + 60)
        claims = self.claims(cookie, "alice-files." + DOMAIN)
        self.assertEqual((claims["sub"], claims["groups"]), ("haven-owner", ["files-alice"]))

    def test_no_key_nothing_signed_and_never_logged(self):
        statement = self.told(self.host, self.person(BOB))[1]
        self.assertNotIn(statement.split(".")[1], self.errors.getvalue())
        self.server.RequestHandlerClass.files_signer = None
        self.assertEqual(self.told(self.host, self.person(BOB)), (200, None))

    @unittest.skipUnless(haven_statement, "needs scripts/")
    def test_the_console_and_the_agent_refuse_it(self):
        statement = self.told(self.host, self.person(BOB))[1]
        console = OpenSSLKey(self.keys, "console")
        for public in (console.public, self.key.public):
            self.assertIsNone(haven_statement.verify(statement, "haven-console", public))

    def test_only_a_der_signature_is_converted(self):
        short = bytes((0x30, 6, 2, 1, 1, 2, 1, 2))
        self.assertEqual(app._es384(short), (1).to_bytes(48, "big") + (2).to_bytes(48, "big"))
        for wrong in (b"", b"\x31\x00", bytes((0x30, 6, 3, 1, 1, 2, 1, 2))):
            with self.subTest(wrong=wrong), self.assertRaises((ValueError, IndexError)):
                app._es384(wrong)


try:
    from cryptography.hazmat.primitives import serialization
except ImportError:         # the image pins it; CI's host tests run without it
    serialization = None


@unittest.skipUnless(serialization and shutil.which("openssl"), "cryptography is in the image")
class FileBrowserAsInstalled(AccessCase):
    def test_the_service_answers_with_its_own_key(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        app._install_signers(self.server, directory)
        status, headers, _ = self.ask("bob-files." + DOMAIN, self.person(BOB))
        self.assertEqual(status, 200)
        elsewhere = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, elsewhere)
        checker = OpenSSLFilesKey(elsewhere)
        checker.public = os.path.join(directory, "files.pub")
        self.assertEqual(checker.claims(headers["X-Haven-Files"])["sub"], BOB)


@unittest.skipUnless(serialization, "cryptography is in the image")
class FilesKey(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory)
        self.private, self.public = (os.path.join(self.directory, name) for name in ("files.key", "files.pub"))

    def read(self, path):
        with open(path, "rb") as handle:
            return handle.read()

    def test_made_once_private_and_kept_over_restarts(self):
        self.assertIsNotNone(app._files_signer(self.directory))
        first = self.read(self.public)
        self.assertEqual(os.stat(self.private).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.public).st_mode & 0o777, 0o644)
        os.remove(self.public)
        sign = app._files_signer(self.directory)
        self.assertEqual(self.read(self.public), first)
        elsewhere = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, elsewhere)
        checker = OpenSSLFilesKey(elsewhere)
        checker.public = self.public
        for now in range(40):       # short and padded numbers both occur
            self.assertIsNotNone(checker.claims(app._files_statement(sign, "bob", BOB, now)))
        self.assertEqual(sorted(os.listdir(self.directory)), ["files.key", "files.pub"])

    def test_a_key_that_cannot_be_trusted_signs_nothing(self):
        app._files_signer(self.directory)
        good = self.read(self.private)

        def others_can_read():
            os.chmod(self.private, 0o640)

        def a_link():
            os.rename(self.private, self.private + ".real")
            os.symlink(self.private + ".real", self.private)

        def garbage():
            with open(self.private, "wb") as out:
                out.write(b"not a key")

        for damage in (others_can_read, a_link, garbage):
            with self.subTest(damage=damage.__name__):
                if os.path.lexists(self.private):
                    os.remove(self.private)
                with open(self.private, "wb") as out:
                    os.fchmod(out.fileno(), 0o600)
                    out.write(good)
                self.assertIsNotNone(app._files_signer(self.directory))
                damage()
                errors = io.StringIO()
                with contextlib.redirect_stderr(errors):
                    self.assertIsNone(app._files_signer(self.directory))
                self.assertIn("none will open", errors.getvalue())
                self.assertFalse(os.path.exists(self.public))


class SigningKey(unittest.TestCase):
    def test_no_key_no_statement(self):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.assertIsNone(app._new_signer("/nonexistent/statement"))
        self.assertIn("none will be signed", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
