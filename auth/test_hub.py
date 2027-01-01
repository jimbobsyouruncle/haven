"""Offline tests for the hub page (#691): what it lists is what /verify opens, and nothing else.

scripts/test-persona-access.py checks the same page with a real Caddy in front.
"""

import json
import os
from pathlib import Path
import re
import time
import unittest

import app
from test_access import ALICE, BOB, CAROL, HUB_HOST, MINE, SHARED, THEIRS, AccessCase, rows
from test_auth import DOMAIN, SECRET, write_map

APPS = {"alice": ["hermes", "files"], "bob": ["hermes", "files"]}
PROFILE = "https://id.%s/ui/profile" % DOMAIN
LOGOUT = "https://%s/auth/logout" % DOMAIN


def host_of(persona, label):
    return "%s-%s.%s" % (persona, label, DOMAIN)


class HubCase(AccessCase):
    def setUp(self):
        super().setUp()
        self.apps(APPS)

    def apps(self, apps):
        with open(os.path.join(self.access, "apps.json"), "w") as handle:
            json.dump({"version": 1, "apps": apps}, handle)

    def page(self, cookie, method="GET"):
        status, headers, body = self.request(method, "/hub-page", headers={"Cookie": cookie} if cookie else {})
        self.assertNotIn("Location", headers)       # whatever is wrong, the hub sends nobody anywhere
        return status, headers, body.decode()

    def listed(self, body):
        """The hostnames the page's tiles link to."""
        links = set(re.findall(r'<li><a href="https://([^/"]+)/', body))
        self.assertEqual(body.count("<li>"), len(links))
        return links


class WhatIsListed(HubCase):
    def compare(self, cookie, apps=APPS):
        """Every tile is a hostname /verify opens for this person now, and every such one has a tile."""
        candidates = [DOMAIN, "admin." + DOMAIN, "status." + DOMAIN]
        candidates += [host_of(persona, label) for persona in apps for label in apps[persona]]
        status, _, body = self.page(cookie)
        self.assertEqual(status, 200)
        listed = self.listed(body)
        # Asked after the page: /verify records the use of a grant, which the page must not.
        self.assertEqual(listed, {host for host in candidates if self.opens(host, cookie)})
        for persona in apps:
            shown = any(host.startswith(persona + "-") for host in listed)
            self.assertEqual("<h3>%s</h3>" % persona in body, shown)
            if not shown:
                self.assertNotIn(persona, body)
        return listed

    def test_each_person_with_and_without_a_grant(self):
        everything = {DOMAIN, "admin." + DOMAIN, "status." + DOMAIN}
        alices = {host_of("alice", "hermes"), host_of("alice", "files")}
        bobs = {host_of("bob", "hermes"), host_of("bob", "files")}
        now = int(time.time())
        people = {"owner": self.person(ALICE), "admin": self.person(CAROL), "user": self.person(BOB, "user"),
                  "nobody": self.person(CAROL, "user")}
        for grant, on in ((None, False), ({"bob": now + 600}, True), ({"bob": now - 1}, False)):
            self.publish(grant=grant)
            want = {"owner": everything | alices | (bobs if on else set()),
                    "admin": everything | (bobs if on else set()), "user": bobs, "nobody": set()}
            for who, cookie in people.items():
                with self.subTest(who=who, grant=grant):
                    self.assertEqual(self.compare(cookie), want[who])

    def test_a_person_with_no_persona_is_told_so(self):
        _, _, body = self.page(self.person(CAROL, "user"))
        self.assertIn("You have no persona apps to open.", body)
        for absent in ("alice", "bob", "Shared services", "Administration"):
            self.assertNotIn(absent, body)

    def test_a_grant_is_shown_and_listing_records_nothing(self):
        until = int(time.time()) + 600
        self.publish(grant={"bob": until})
        body = self.page(self.person(CAROL))[2]
        said = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(until))
        self.assertIn("with its owner's permission until %s." % said, body)
        self.assertEqual(os.listdir(self.config.events_dir), [])
        self.assertNotIn("permission", self.page(self.person(BOB, "user"))[2])

    def test_only_the_apps_a_persona_has(self):
        apps = {"alice": ["files"], "bob": []}          # bob is disabled
        self.apps(apps)
        self.assertNotIn(host_of("alice", "hermes"), self.compare(self.person(ALICE), apps))
        self.assertNotIn("bob", self.page(self.person(BOB, "user"))[2])
        # An app the map has no hostname for is not listed.
        self.apps({"alice": ["files", "unknown"]})
        self.assertEqual(self.compare(self.person(ALICE, "user"), {"alice": ["files"]}), {host_of("alice", "files")})


class WhenThingsAreWrong(HubCase):
    def test_an_unreadable_map_or_app_list_names_no_persona(self):
        admin, user = self.person(ALICE), self.person(BOB, "user")
        shared = {DOMAIN, "admin." + DOMAIN, "status." + DOMAIN}
        mapped, listed = Path(self.access, "map.json"), Path(self.access, "apps.json")
        good = {mapped: mapped.read_text(), listed: listed.read_text()}
        bad = [None, "", "{", "[]", json.dumps({"version": 9, "apps": {}}),
               json.dumps({"version": 1, "apps": {"alice": "files"}}),
               json.dumps({"version": 1, "apps": {"alice": ["<script>"]}}), " " * (app.MAX_MAP_BYTES + 1)]
        for path in (mapped, listed):
            for text in bad:
                with self.subTest(file=path.name, text=(text or "")[:30]):
                    if text is None:
                        path.unlink()
                    else:
                        path.write_text(text)
                    for cookie, want in ((admin, shared), (user, set())):
                        status, _, body = self.page(cookie)
                        self.assertEqual((status, self.listed(body)), (200, want))
                        self.assertIn("cannot read who may open which persona", body)
                        for name in ("alice", "bob"):
                            self.assertNotIn(name, body)
                    path.write_text(good[path])

    def test_every_name_is_escaped_and_nothing_runs_or_comes_from_elsewhere(self):
        name = '"><script>alert(1)&amp;'        # no "/", which no directory name holds
        write_map(self.access, {host_of(name, "files"): {"persona": name, "owner": ALICE}})
        self.apps({name: ["files"]})
        status, headers, body = self.page(self.person(ALICE))
        self.assertEqual(status, 200)
        self.assertIn("&quot;&gt;&lt;script&gt;alert(1)&amp;amp;", body)
        for absent in ("<script", "<img", "<link", "<iframe", "<form", " src=", "url(", "@import"):
            self.assertNotIn(absent, body)
        self.assertIsNone(re.search(r"<[^>]*\son[a-z]+=", body))
        for target in re.findall(r'href="([^"]*)"', body):
            self.assertRegex(target, r"^https://[^/]*%s/" % re.escape(DOMAIN))
        style = re.search(r"<style>(.*)</style>", body, re.S)[1]
        digest = app.base64.b64encode(app.hashlib.sha256(style.encode()).digest()).decode()
        self.assertEqual(headers["Content-Security-Policy"],
                         "default-src 'none'; style-src 'sha256-%s'; base-uri 'none'; form-action 'none'; "
                         "frame-ancestors 'none'" % digest)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Frame-Options"], "DENY")

    def test_signed_out_two_cookies_and_other_methods(self):
        for cookie in (None, "haven_auth=stale"):
            status, _, body = self.page(cookie)
            self.assertEqual(status, 403)
            self.assertIn('<a href="https://%s/">Sign in</a>' % DOMAIN, body)
            self.assertNotIn("alice", body)
        cookie = self.person(ALICE)
        self.assertEqual(self.page(cookie + "; " + cookie)[0], 403)
        status, headers, body = self.page(cookie, "HEAD")
        self.assertEqual((status, body), (200, ""))
        self.assertGreater(int(headers["Content-Length"]), 0)
        self.assertEqual(self.request("HEAD", "/verify", headers={"Cookie": cookie})[0], 404)
        self.assertEqual(self.request("POST", "/hub-page", headers={"Cookie": cookie})[0], 404)

    def test_the_old_password_lists_the_same_without_the_profile_link(self):
        self.publish(grant={"bob": int(time.time()) + 600})
        before = self.page(self.person(ALICE))[2]
        self.assertIn('<a href="%s">Your profile</a>' % PROFILE, before)
        self.assertIn('<a href="%s">Sign out</a>' % LOGOUT, before)
        self.switch(False)
        cookie = "haven_auth=" + app.sign_expiry(SECRET.encode(), int(time.time()) + 60)
        status, _, body = self.page(cookie)
        self.assertEqual((status, self.listed(body)), (200, self.listed(before)))
        self.assertIn(host_of("bob", "files"), self.listed(body))
        self.assertNotIn("/ui/profile", body)
        self.assertIn('<a href="%s">Sign out</a>' % LOGOUT, body)


class TheOnlyChange(unittest.TestCase):
    def test_every_other_hostname_is_decided_as_before(self):
        now = 1000
        access = (ALICE, rows({"alice": ALICE, "bob": BOB}, {"bob": now + 60}))
        for role in ("admin", "user", None, "other"):
            for user in (ALICE, BOB, CAROL, None):
                for host in SHARED + MINE + THEIRS + ["x." + DOMAIN, "hub.x." + DOMAIN, "xhub." + DOMAIN, ""]:
                    want = None
                    if role in ("admin", "user"):
                        owner = access[1].get(host, {}).get("owner")
                        if host in SHARED:
                            want = "open" if role == "admin" else None
                        elif owner and user == owner:
                            want = "open"
                        elif host in THEIRS and role == "admin":
                            want = "grant"
                    self.assertEqual(app._decide(access, DOMAIN, role, user, host, now), want, (role, user, host))
                self.assertEqual(app._decide(access, DOMAIN, role, user, HUB_HOST, now),
                                 "open" if role in ("admin", "user") else None)


class Contrast(unittest.TestCase):
    def test_text_has_at_least_4_5_to_1_in_both_themes(self):
        def light(colour):
            digits = colour[1:] if len(colour) == 7 else "".join(2 * c for c in colour[1:])
            channels = [int(digits[i:i + 2], 16) / 255 for i in (0, 2, 4)]
            linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
            return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

        themes = app._HUB_STYLE.split("@media (prefers-color-scheme:dark)")
        self.assertEqual(len(themes), 2)
        for theme in themes:
            colours = dict(re.findall(r"--(\w+):(#[0-9a-f]{3,6})", theme))
            for text in ("fg", "muted", "link"):
                for ground in ("bg", "card"):
                    pair = sorted((light(colours[text]), light(colours[ground])), reverse=True)
                    self.assertGreaterEqual((pair[0] + 0.05) / (pair[1] + 0.05), 4.5, (text, ground))


if __name__ == "__main__":
    unittest.main()
