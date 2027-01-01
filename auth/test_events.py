"""What the auth service records about sign-ins (#689). Offline."""

import io
import json
from pathlib import Path
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.parse

import app
from test_access import ALICE, BOB, CAROL, MINE, OPENING, SECRET, SHARED, THEIRS, WEBSOCKET, AccessCase
from test_auth import DOMAIN, PASSWORD, ROOT, USER, ServerCase
from test_oidc import APEX, SignInCase


class Recorded:
    def events_dir(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        self.events = Path(directory, "events.jsonl")
        return directory

    def records(self):
        if not self.events.exists():
            return []
        return [json.loads(line) for line in self.events.read_text().splitlines()]

    def last(self):
        record = dict(self.records()[-1])
        self.assertRegex(record.pop("time"), r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(record.pop("event"), "haven_sign_in")
        return record


class PasswordEvents(Recorded, ServerCase):
    def setUp(self):
        self.overrides = {"HAVEN_AUTH_EVENTS_DIR": self.events_dir()}
        super().setUp()

    def login(self, username, password, address="192.168.1.20"):
        body = urllib.parse.urlencode({"username": username, "password": password, "next": ROOT})
        # A browser's own X-Forwarded-For comes first; Caddy appends the real address last.
        return self.request("POST", "/auth/login", body=body, headers={
            "Content-Type": "application/x-www-form-urlencoded", "X-Forwarded-For": "6.6.6.6, " + address})

    def test_success_and_failure(self):
        self.assertEqual(self.login(USER, PASSWORD)[0], 302)
        self.assertEqual(self.last(), {"result": "success", "method": "password", "account": USER,
                                       "address": "192.168.1.20"})
        self.assertEqual(self.login(USER, "wrong-password-typed")[0], 401)
        self.assertEqual((self.last()["result"], self.last()["account"]), ("failure", USER))
        self.assertEqual(len(self.records()), 2)
        self.assertEqual(self.events.stat().st_mode & 0o777, 0o600)

    def test_an_unknown_name_is_never_written(self):
        typed = 'my-secret-password"\n{"event": "forged"}'
        self.assertEqual(self.login(typed, PASSWORD, address="not an address\x1b")[0], 401)
        self.assertEqual(self.last(), {"result": "failure", "method": "password", "account": "unknown account"})
        text = self.events.read_text()
        self.assertEqual(len(text.splitlines()), 1)
        for secret in ("my-secret", "forged", PASSWORD):
            self.assertNotIn(secret, text)

    def test_password_confirm(self):
        cookie = self.login(USER, PASSWORD)[1]["Set-Cookie"].split(";")[0]
        for password, status, result in (("wrong", 401, "failure"), (PASSWORD, 302, "success")):
            got = self.request("POST", "/auth/reauth", body=urllib.parse.urlencode({"password": password}),
                               headers={"Origin": APEX, "Cookie": cookie})[0]
            self.assertEqual((got, self.last()["result"], self.last()["method"]), (status, result, "password-confirm"))

    def test_a_record_that_cannot_be_written_does_not_stop_a_sign_in(self):
        self.config.events_dir = "/nonexistent/events"
        with mock.patch("sys.stderr", io.StringIO()) as said:
            self.assertEqual(self.login(USER, PASSWORD)[0], 302)
        self.assertIn("could not be recorded", said.getvalue())


class GrantOpenings(Recorded, AccessCase):
    """#686: that an admin used an owner's grant is on record before it opens anything."""

    def setUp(self):
        super().setUp()
        self.config.events_dir = self.events_dir()
        self.until = int(time.time()) + 3600
        self.publish(grant={"bob": self.until})
        self.admin = self.person(CAROL)

    def openings(self):
        return [r for r in self.records() if r["event"] == "grant_opened"]

    def test_one_record_for_each_session_persona_and_grant(self):
        for host in THEIRS * 3:
            self.assertEqual(self.ask(host, self.admin, **{"X-Forwarded-For": "6.6.6.6, 192.168.1.9"})[0], 200)
        [record] = self.openings()
        self.assertRegex(record.pop("time"), r"Z$")
        # A session from before the account name was kept is recorded by its user ID.
        self.assertEqual(record, {"event": "grant_opened", "result": "success", "persona": "bob", "user_id": CAROL,
                                  "account": CAROL, "address": "192.168.1.9", "grant_until": str(self.until)})
        self.publish(grant={"bob": self.until + 60})                     # a new grant
        self.assertEqual(self.opens(THEIRS[0], self.admin), "grant")
        self.assertEqual(len(self.openings()), 2)
        # The owner's own access, and an admin's other sites, are no use of a grant.
        self.assertTrue(self.opens(THEIRS[0], self.person(BOB, "user")))
        self.assertTrue(self.opens(SHARED[1], self.admin))
        self.assertEqual(len(self.openings()), 2)

    def test_the_account_name_is_kept_at_sign_in(self):
        self.fake.extra = {"preferred_username": "ann@id." + DOMAIN}
        self.assertEqual(self.opens(THEIRS[0], self.session("ann")), "grant")
        self.assertEqual(self.openings()[-1]["account"], "ann")

    def test_parallel_requests_write_one_record(self):
        seen = []
        threads = [threading.Thread(target=lambda: seen.append(self.opens(THEIRS[0], self.admin))) for _ in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((seen, len(self.openings())), (["grant"] * 12, 1))

    def test_a_grant_that_cannot_be_recorded_opens_nothing(self):
        owner = self.person(ALICE)
        good, self.config.events_dir = self.config.events_dir, "/nonexistent/events"
        with mock.patch("sys.stderr", io.StringIO()) as said:
            for headers in (OPENING, WEBSOCKET, {}):
                status, answer, body = self.ask(THEIRS[0], self.admin, **headers)
                self.assertEqual(status, 503)
                self.assertNotIn("X-Haven-Grant", answer)
                self.assertIn(b"could not write that record", body)
            # Everything else is as before.
            self.assertEqual(self.opens(MINE[0], owner), "open")
            self.assertEqual(self.opens(SHARED[0], self.admin), "open")
            self.assertEqual(self.opens(SHARED[1], owner), "open")
            self.assertTrue(self.session("ann"))
        self.assertIn("could not be recorded", said.getvalue())
        self.config.events_dir = good                                    # and it opens once it can be recorded
        self.assertEqual(self.opens(THEIRS[0], self.admin), "grant")

    def test_no_writer_or_a_torn_line_opens_nothing(self):
        with mock.patch("sys.stderr", io.StringIO()):
            with mock.patch.object(app, "_LOG", None):
                self.assertFalse(self.opens(THEIRS[0], self.admin))
            self.events.write_text('{"time": "2027-01-01T00:0')             # a write the disk cut short
            self.assertFalse(self.opens(THEIRS[0], self.admin))
        self.assertEqual(self.opens(THEIRS[0], self.admin), "grant")         # the next line is whole

    def test_what_is_remembered_is_bounded(self):
        with mock.patch.object(app, "MAX_GRANT_OPENINGS", 2), mock.patch.dict(app._OPENED, clear=True):
            for user in (CAROL, ALICE, "44444444-4444-4444-8444-444444444444"):
                self.assertEqual(self.opens(THEIRS[0], self.person(user)), "grant")
            self.assertEqual(len(app._OPENED), 2)

    def test_the_password_login_is_recorded_as_the_owner_of_haven(self):
        self.switch(False)
        cookie = "haven_auth=" + app.sign_expiry(SECRET.encode(), int(time.time()) + 60)
        self.assertEqual(self.opens(THEIRS[0], cookie), "grant")
        self.assertEqual((self.openings()[-1]["account"], self.openings()[-1]["user_id"]), (ALICE, ALICE))


class KanidmEvents(Recorded, SignInCase):
    def setUp(self):
        directory = self.events_dir()
        original = app.Config.__init__

        def configured(config, environ):
            original(config, dict(environ, HAVEN_AUTH_EVENTS_DIR=directory))

        with mock.patch.object(app.Config, "__init__", configured):
            super().setUp()
        self.ids = {person: "0" * 8 + "-0000-0000-0000-%012d" % number
                    for number, person in enumerate(("ann", "bob"), 1)}

    def claims_of(self, person):
        self.fake.extra = {"sub": self.ids[person], "preferred_username": person + "@id." + DOMAIN}

    def test_success_and_refused(self):
        self.claims_of("ann")
        cookie = self.session("ann")
        self.assertEqual(self.last(), {"result": "success", "method": "kanidm", "account": "ann",
                                       "user_id": self.ids["ann"], "address": "127.0.0.1"})
        self.assertEqual(self.check(cookie), 200)
        self.claims_of("bob")       # not an admin
        self.assertEqual(self.sign_in("bob")[:2], (403, None))
        self.assertEqual((self.last()["result"], self.last()["account"], self.last()["user_id"]),
                         ("refused", "bob", self.ids["bob"]))
        text = self.events.read_text()
        for secret in self.fake.issued + [self.fake.client_secret, cookie.partition("=")[2], "code-"]:
            self.assertNotIn(secret, text)

    def test_kanidm_not_answering(self):
        location, browser = self.begin()
        code, state = self.fake.authorize(location, "ann")
        self.fake.down = True
        self.assertEqual(self.finish(code, state, browser)[0], 503)
        self.assertEqual((self.last()["result"], self.last()["reason"]), ("failure", "Kanidm did not answer"))


if __name__ == "__main__":
    unittest.main()
