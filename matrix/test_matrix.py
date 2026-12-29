#!/usr/bin/env python3
"""Offline tests for the Matrix server files (#629). No Synapse, no network."""
import asyncio
import json
import re
import sys
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent


class Refusal(Exception):
    pass


errors = types.ModuleType("synapse.api.errors")
errors.SynapseError = Refusal
errors.Codes = types.SimpleNamespace(FORBIDDEN="M_FORBIDDEN")
module_api = types.ModuleType("synapse.module_api")
module_api.NOT_SPAM = "NOT_SPAM"
sys.modules.update({"synapse": types.ModuleType("synapse"), "synapse.api": types.ModuleType("synapse.api"),
                    "synapse.api.errors": errors, "synapse.module_api": module_api})
sys.path[:0] = [str(HERE), str(HERE / "synapse")]
import haven_guard  # noqa: E402
import render_config  # noqa: E402

ID, MEGOLM = "$abc_DEF-123", "m.megolm.v1.aes-sha2"
CIPHER = {"algorithm": MEGOLM, "ciphertext": "AwgAEnAC+/=", "sender_key": "k/y+", "device_id": "DEV", "session_id": "s"}
ENCRYPTION = {"type": "m.room.encryption", "content": {"algorithm": MEGOLM}}
THREAD = {"rel_type": "m.thread", "event_id": ID, "is_falling_back": True, "m.in_reply_to": {"event_id": ID}}


def frozen(value):
    """Synapse hands modules read-only mappings, not dicts."""
    if isinstance(value, dict):
        return types.MappingProxyType({key: frozen(item) for key, item in value.items()})
    return value


PERSONA, ADMIN = "@p:b.test", "@haven-admin:b.test"


class Api:
    """The two things the module asks Synapse: the server's name and an account's type."""

    server_name = "b.test"

    def __init__(self, types_by_user=None, broken=False):
        self.types, self.broken, self.asked = types_by_user or {PERSONA: "bot"}, broken, []

    def register_third_party_rules_callbacks(self, **callbacks):
        pass

    def register_spam_checker_callbacks(self, **callbacks):
        pass

    async def get_userinfo_by_id(self, user):
        self.asked.append(user)
        if self.broken:
            raise OSError("database gone")
        return None if user.startswith("@unknown") else types.SimpleNamespace(user_type=self.types.get(user))


def allowed(kind, content, state_key=None, sender="@a:b.test", state=None, api=None):
    event = types.SimpleNamespace(type=kind, content=frozen(content), state_key=state_key, sender=sender,
                                  is_state=lambda: state_key is not None)
    guard = haven_guard.HavenGuard(None, api or Api())
    return asyncio.run(guard.check_event_allowed(event, state or {}))[0]


def member(membership, target=PERSONA, sender=PERSONA, before=None, inviter=ADMIN, **extra):
    state = {} if before is None else {("m.room.member", target): types.SimpleNamespace(
        content=frozen({"membership": before}), sender=inviter)}
    return allowed("m.room.member", {"membership": membership}, target, sender, state, **extra)


def relation(value):
    return allowed("m.room.encrypted", dict(CIPHER, **{"m.relates_to": value}))


class Events(unittest.TestCase):
    def test_normal_chat(self):
        self.assertTrue(allowed("m.room.encrypted", CIPHER))
        for value in ({"m.in_reply_to": {"event_id": ID}}, {"rel_type": "m.replace", "event_id": ID}, THREAD,
                      {"rel_type": "m.reference", "event_id": ID}):
            self.assertTrue(relation(value), value)
        self.assertTrue(allowed("m.reaction", {"m.relates_to": {"rel_type": "m.annotation", "event_id": ID, "key": "👍"}}))
        self.assertTrue(allowed("m.room.redaction", {}))
        self.assertTrue(allowed("m.room.redaction", {"redacts": ID}))

    def test_plain_content(self):
        for kind in ("m.room.message", "m.sticker", "org.example.note"):
            self.assertFalse(allowed(kind, {"body": "secret"}), kind)
            self.assertFalse(allowed(kind, {"body": "secret"}, ""), kind)
        for change in ({"body": "secret"}, {"org.example": "secret"}, {"ciphertext": "a secret"}, {"ciphertext": 1},
                       {"ciphertext": None}, {"algorithm": "none"}, {"sender_key": "a secret"}, {"device_id": {}},
                       {"session_id": "x" * 256}):
            self.assertFalse(allowed("m.room.encrypted", dict(CIPHER, **change)), change)
        self.assertFalse(allowed("m.room.encrypted", {"algorithm": MEGOLM}))
        self.assertFalse(allowed("m.room.redaction", {"reason": "secret"}))

    def test_relations_cannot_carry_text(self):
        for value in ("secret", None, [], {"body": "secret"}, dict(THREAD, key="secret"), {"rel_type": "m.replace"},
                      {"rel_type": "secret", "event_id": ID}, {"rel_type": ["m.thread"], "event_id": ID},
                      {"rel_type": "m.thread", "event_id": "a secret"}, {"rel_type": "m.thread", "event_id": 1},
                      {"m.in_reply_to": "secret"}, {"m.in_reply_to": {"event_id": ID, "body": "secret"}},
                      {"m.in_reply_to": {"event_id": "$a b"}}, dict(THREAD, is_falling_back="secret")):
            self.assertFalse(relation(value), value)
        good = {"rel_type": "m.annotation", "event_id": ID, "key": "ok"}
        for change in ({"key": "two words"}, {"key": "x" * 65}, {"key": 1}, {"key": ""}, {"rel_type": "m.replace"},
                       {"extra": "secret"}, {"event_id": None}):
            self.assertFalse(allowed("m.reaction", {"m.relates_to": dict(good, **change)}), change)
        for content in ({}, {"m.relates_to": "secret"}, {"m.relates_to": good, "body": "secret"}):
            self.assertFalse(allowed("m.reaction", content), content)

    def test_membership_and_state(self):
        for membership in ("invite", "join", "leave", "ban", "knock"):
            self.assertTrue(allowed("m.room.member", {"membership": membership, "displayname": "A"}, "@a:b.test"))
            for extra in ({"reason": "secret"}, {"avatar_url": "mxc://b.test/x"}, {"reason": 1}):
                self.assertFalse(allowed("m.room.member", dict(extra, membership=membership), "@a:b.test"), extra)
        self.assertTrue(allowed("m.room.name", {"name": "Chat"}, ""))
        self.assertFalse(allowed("m.room.avatar", {"url": "mxc://b.test/x"}, ""))
        self.assertTrue(allowed("m.room.encryption", {"algorithm": MEGOLM, "rotation_period_msgs": 100}, ""))
        for content, key in (({}, ""), ({"algorithm": MEGOLM}, "x"), ({"algorithm": MEGOLM, "note": "secret"}, "")):
            self.assertFalse(allowed("m.room.encryption", content, key), content)

    def test_errors_refuse(self):
        broken = types.SimpleNamespace(type="m.room.encrypted")
        guard = haven_guard.HavenGuard(None, Api())
        self.assertEqual(asyncio.run(guard.check_event_allowed(broken, {})), (False, None))


class Personas(unittest.TestCase):
    def test_joins_only_on_the_admins_invitation(self):
        self.assertTrue(member("join", before="invite"))
        self.assertTrue(member("join", before="join", inviter=PERSONA))  # a display name change
        self.assertTrue(member("leave", before="join"))
        self.assertTrue(member("leave", before="invite"))
        for before, inviter in (("invite", "@a:b.test"), ("invite", "@p2:b.test"), ("invite", "@haven-admin:evil"),
                                ("leave", ADMIN), ("knock", ADMIN), ("ban", ADMIN), (None, ADMIN)):
            self.assertFalse(member("join", before=before, inviter=inviter), (before, inviter))

    def test_invites_knocks_and_acting_on_others(self):
        for membership in ("invite", "leave", "ban"):
            self.assertFalse(member(membership, target="@a:b.test", before="join"), membership)
        self.assertFalse(member("knock"))
        self.assertFalse(member("invite", before="leave"))

    def test_no_rooms_and_no_room_state(self):
        for kind, content in (("m.room.create", {}), ("m.room.power_levels", {}), ("m.room.name", {"name": "x"}),
                              ("m.room.join_rules", {"join_rule": "public"}), ("m.room.tombstone", {}),
                              ("m.room.encryption", {"algorithm": MEGOLM})):
            self.assertFalse(allowed(kind, content, "", PERSONA), kind)
            self.assertTrue(allowed(kind, content, "", ADMIN), kind)

    def test_messages_need_no_lookup(self):
        api = Api(broken=True)
        self.assertTrue(allowed("m.room.encrypted", CIPHER, sender=PERSONA, api=api))
        self.assertEqual(api.asked, [])

    def test_people_and_the_admin_are_unaffected(self):
        for who in (ADMIN, "@a:b.test"):
            self.assertTrue(member("invite", sender=who), who)  # also inviting a persona
            self.assertTrue(member("join", target=who, sender=who), who)
            self.assertTrue(member("ban", sender=who), who)

    def test_a_failed_lookup_refuses(self):
        self.assertFalse(member("join", before="invite", api=Api(broken=True)))
        self.assertFalse(member("join", target="@a:b.test", sender="@a:b.test", api=Api(broken=True)))
        self.assertFalse(allowed("m.room.create", {}, "", "@unknown:b.test"))


class Rooms(unittest.TestCase):
    def create(self, config, user="@a:b.test", api=None):
        requester = types.SimpleNamespace(user=types.SimpleNamespace(to_string=lambda: user))
        try:
            asyncio.run(haven_guard.HavenGuard(None, api or Api()).on_create_room(requester, config, False))
        except Refusal as refusal:
            return refusal.args[0] != 403
        return True

    def test_create_room(self):
        self.assertTrue(self.create({"initial_state": [ENCRYPTION, {"type": "m.room.guest_access", "content": {}}]}))
        refused = [[], [dict(ENCRYPTION, state_key="x")], [dict(ENCRYPTION, content={})], "secret", None, [1], [{}],
                   [ENCRYPTION, dict(ENCRYPTION, content={})], [dict(ENCRYPTION, content="secret")]]
        refused += [[ENCRYPTION, {"type": kind, "content": {}}]
                    for kind in ("m.room.avatar", "m.room.message", "m.room.member", ["m.room.name"])]
        for state in refused:
            self.assertFalse(self.create({"initial_state": state}), state)
        self.assertFalse(self.create({}))
        good = {"initial_state": [ENCRYPTION]}
        self.assertTrue(self.create(good, ADMIN))
        self.assertFalse(self.create(good, PERSONA))
        self.assertFalse(self.create(good, api=Api(broken=True)))


class Uploads(unittest.TestCase):
    def check(self, data, fail=False):
        class File:
            async def write_chunks_to(self, take):
                if fail:
                    raise OSError("gone")
                for start in range(0, len(data), 3):
                    take(data[start:start + 3])
        return asyncio.run(haven_guard.HavenGuard.check_media(None, File(), None))

    def test_uploads(self):
        self.assertEqual(self.check(b"\x00\x11random-ciphertext" * 9), "NOT_SPAM")
        for head in (b"\x89PNG\r\n\x1a\n", b"%PDF-1.7", b"\xff\xd8\xff\xe0", b"PK\x03\x04", b"\0\0\0 ftypisom"):
            self.assertEqual(self.check(head + bytes(40)), "M_FORBIDDEN", head)
        self.assertEqual(self.check(b"x", fail=True), "M_FORBIDDEN")


EXPECTED = {
    "server_name": "example.test", "public_baseurl": "https://matrix.example.test/", "pid_file": "/tmp/homeserver.pid",
    "listeners": [{"port": 8008, "type": "http", "tls": False, "x_forwarded": True, "bind_addresses": ["0.0.0.0"],
                   "resources": [{"names": ["client"], "compress": False}]}],
    "database": {"name": "sqlite3", "args": {"database": "/data/homeserver.db"}},
    "log_config": "/config/log.yaml", "media_store_path": "/data/media", "signing_key_path": "/config/signing.key",
    "report_stats": False, "trusted_key_servers": [], "federation_domain_whitelist": [], "send_federation": False,
    "allow_public_rooms_over_federation": False, "allow_public_rooms_without_auth": False,
    "enable_registration": False, "allow_guest_access": False, "enable_3pid_changes": False,
    "url_preview_enabled": False, "enable_authenticated_media": True, "presence": {"enabled": False},
    "user_directory": {"enabled": False}, "push": {"include_content": False},
    "encryption_enabled_by_default_for_room_type": "all", "max_upload_size": "50M", "max_avatar_size": 1,
    "media_retention": {"local_media_lifetime": "90d"},
    "modules": [{"module": "haven_guard.HavenGuard", "config": {}}],
}


class Files(unittest.TestCase):
    def test_config_by_value(self):
        # Exact equality: a missing, unknown or changed key fails.
        self.assertEqual(json.loads(render_config.render("example.test")), EXPECTED)
        for bad in (None, "", "localhost", "Example.test", "a b.test", 'x.test","enable_registration":true,"y":"a.test',
                    "x.test\n", "@SERVER_NAME@", "-a.test"):
            with self.assertRaises(ValueError, msg=bad):
                render_config.render(bad)
        self.assertEqual(render_config.main([]), 1)
        log = json.loads((HERE / "log.yaml").read_text())
        self.assertEqual((log["root"]["level"], sorted(log)),
                         ("WARNING", ["disable_existing_loggers", "formatters", "handlers", "root", "version"]))

    def test_overlay(self):
        text = (HERE / "docker-compose.matrix.yml").read_text()
        lines = [line.strip() for line in text.splitlines() if not line.strip().startswith("#")]
        self.assertRegex(text, r"(?m)^    image: ghcr\.io/element-hq/synapse:v\d+\.\d+\.\d+@sha256:[0-9a-f]{64}$")
        for line in ('user: "991:991"', "read_only: true", "- ALL", "- no-new-privileges:true", "mem_limit: 512m",
                     "internal: true", "com.docker.network.bridge.gateway_mode_ipv4: isolated",
                     "TMPDIR: /data/tmp"):
            self.assertIn(line, lines)
        for word in ("ports:", "privileged", "cap_add", "docker.sock", "network_mode", "env_file", "secrets:"):
            self.assertFalse([line for line in lines if line.startswith(word)], word)
        # Two mounts, both inside the encrypted directory; only /data is writable.
        self.assertEqual(lines.count("create_host_path: false"), 2)
        mounts = re.findall(r"source: \S.*?/matrix-server/(\w+)\n\s+target: (\S+)(\n\s+read_only: true)?", text)
        self.assertEqual([(m[0], m[1], bool(m[2])) for m in mounts],
                         [("synapse", "/data", False), ("config", "/config", True)])
        self.assertEqual(text.count("type: bind"), 2)


if __name__ == "__main__":
    unittest.main()
