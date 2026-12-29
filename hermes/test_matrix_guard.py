#!/usr/bin/env python3
"""Offline negatives for Haven's Matrix guard (ADR-0015, #630), one group per acceptance item.

mautrix is replaced by small fakes: this checks Haven's decisions, not the
library's cryptography. The live run against Synapse is recorded in the PR.

Run: python3 hermes/test_matrix_guard.py
"""
import asyncio
import collections
import enum
import importlib.util
import logging
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

HERE = Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("haven_guard", HERE / "matrix" / "haven_guard.py")
guard_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard_module)

OWNER, ROOM, PIN = "@owner:h", "!room:h", "MASTER1"
Trust = enum.IntEnum("Trust", {"BLACKLISTED": -100, "UNVERIFIED": 0, "CROSS_SIGNED_TOFU": 100})
Usage = enum.Enum("Usage", "MASTER SELF")
Signer = collections.namedtuple("Signer", "user key")


def _fake_mautrix():
    fake = {name: types.ModuleType(name) for name in
            ("mautrix", "mautrix.types", "mautrix.crypto", "mautrix.crypto.attachments")}
    kinds = fake["mautrix.types"]
    kinds.EventType = NS(ROOM_MESSAGE="m.room.message", ROOM_ENCRYPTED="m.room.encrypted",
                         ROOM_ENCRYPTION="m.room.encryption", REACTION="m.reaction")
    kinds.RoomID = kinds.UserID = str
    kinds.TrustState, kinds.CrossSigningUsage, kinds.CrossSigner = Trust, Usage, Signer

    def encrypt_attachment(data):
        if fake["mautrix.crypto.attachments"].broken:
            raise RuntimeError("cannot encrypt")
        return b"cipher:" + data[::-1], NS(serialize=lambda: {"key": "k"})

    attachments = fake["mautrix.crypto.attachments"]
    attachments.broken, attachments.encrypt_attachment = False, encrypt_attachment
    fake["mautrix.crypto"].attachments = attachments
    sys.modules.update(fake)
    return attachments


ATTACHMENTS = _fake_mautrix()


def _fake_hermes_constants():
    """The three things the guard asks Hermes. HOME.path is the profile being served."""
    fake = types.ModuleType("hermes_constants")
    home = NS(path=None, root=None)
    fake.get_hermes_home = lambda: home.path
    fake.get_default_hermes_root = lambda: home.root
    fake.profile_name_for_home = lambda path: "default" if path == home.root else path.name
    sys.modules["hermes_constants"] = fake
    return home


HOME = _fake_hermes_constants()


def _adapter_for(path, token="env-token"):
    return NS(_access_token=token, _password="env-password",
              _resolve_store_dir=lambda: path / "platforms/matrix/store")


class CredentialTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        HOME.root = Path(tmp.name).resolve() / "hermes"
        HOME.root.mkdir()

    def account(self, name, token):
        """What Haven writes for one profile. Returns (profile home, key store)."""
        home = HOME.root if name == "default" else HOME.root / "profiles" / name
        store = home / "platforms/matrix/store"
        store.mkdir(parents=True)
        for file, value in (("access-token", token), ("profile", name)):
            self.write(store / file, value + "\n")
        return home, store

    def write(self, path, text):
        path.unlink(missing_ok=True)
        with open(path, "w", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
            handle.write(text)

    def load(self, home):
        HOME.path = home
        adapter = _adapter_for(home)
        try:
            guard_module.load_credentials(adapter)
        except guard_module.Refused:
            self.assertEqual((adapter._access_token, adapter._password), ("", ""))  # nothing left to use
            return None
        self.assertEqual(adapter._password, "")
        return adapter._access_token

    def test_two_profiles_side_by_side_and_one_without_an_account(self):
        default, _ = self.account("default", "token-d")
        alpha, _ = self.account("alpha", "token-a")
        beta = HOME.root / "profiles" / "beta"
        beta.mkdir()
        self.assertEqual([self.load(p) for p in (default, alpha, beta)], ["token-d", "token-a", None])

    def test_environment_config_and_password_are_ignored(self):
        home = HOME.root / "profiles" / "alpha"
        home.mkdir(parents=True)
        self.assertIsNone(self.load(home))  # the adapter arrived with a token and a password

    def test_a_renamed_profile_or_a_copied_store_stops(self):
        home, store = self.account("alpha", "token-a")
        renamed = home.rename(home.with_name("gamma"))
        self.assertIsNone(self.load(renamed))
        self.write(renamed / "platforms/matrix/store/profile", "gamma")
        self.assertEqual(self.load(renamed), "token-a")

    def test_bad_credential_files(self):
        home, store = self.account("alpha", "token-a")
        _, other = self.account("beta", "token-b")
        token = store / "access-token"
        for text in ("", "two words", "x" * 4097, "x" * 4096 + "\n\n", "tok\u00e9n", "a\nb"):
            self.write(token, text)
            self.assertIsNone(self.load(home), repr(text[:20]))
        for name in ("access-token", "profile", "recovery-key"):
            path = store / name
            good = "alpha" if name == "profile" else "value"
            self.write(path, good)
            self.assertIsNotNone(self.load(home), name)
            for mode in (0o640, 0o604):
                path.chmod(mode)
                self.assertIsNone(self.load(home), (name, mode))
            path.unlink()
            path.symlink_to(other / "access-token")
            self.assertIsNone(self.load(home), name)
            path.unlink()
            os.link(other / "access-token", path)
            self.assertIsNone(self.load(home), name)
            path.unlink()
            os.mkfifo(path, 0o600)
            self.assertIsNone(self.load(home), name)
            path.unlink()
            path.mkdir(0o700)
            self.assertIsNone(self.load(home), name)
            path.rmdir()
            self.write(path, good)

    def test_no_link_below_the_hermes_root(self):
        _, other = self.account("beta", "token-b")
        for index, part in enumerate(("", "platforms", "platforms/matrix", "platforms/matrix/store")):
            home, _ = self.account(f"p{index}", "token")
            link = home / part
            link.rename(HOME.root / f"moved{index}")
            link.symlink_to(HOME.root / "profiles" / "beta" / part)
            self.assertIsNone(self.load(home), part)

    def test_the_old_store_folder_is_not_used(self):
        home, _ = self.account("alpha", "token-a")
        HOME.path = home
        adapter = _adapter_for(home)
        adapter._resolve_store_dir = lambda: home / "matrix/store"
        with self.assertRaisesRegex(guard_module.Refused, "old matrix/store"):
            guard_module.load_credentials(adapter)

    def test_an_adapter_without_the_expected_fields_refuses(self):
        home, _ = self.account("alpha", "token-a")
        HOME.path = home
        adapter = _adapter_for(home)
        del adapter._access_token
        with self.assertRaises(guard_module.Refused):
            guard_module.load_credentials(adapter)


def device(key, user=OWNER):
    return NS(user_id=user, signing_key=key, trust=Trust.UNVERIFIED)


class Server:
    """What the homeserver says, and what was fetched from it."""

    def __init__(self):
        self.encryption = NS(algorithm=guard_module.MEGOLM)
        self.master = PIN
        self.devices = {"phone": device("phone")}
        self.signed = {("ssk-" + PIN, PIN), ("phone", "ssk-" + PIN)}
        self.sent, self.uploads, self.shared = [], [], []


class World:
    """A guard attached to a fake client, olm machine and adapter."""

    def __init__(self, state_dir, server=None):
        server = self.server = server or Server()
        world = self

        class Store:
            async def get_cross_signing_keys(self, user):
                return {Usage.MASTER: NS(key=server.master), Usage.SELF: NS(key="ssk-" + server.master)}

            async def is_key_signed_by(self, target, signer):
                return (target.key, signer.key) in server.signed

            async def get_devices(self, user):
                return server.devices

            async def get_group_session(self, room, session):
                return NS(sender_key=session, forwarding_chain=world.chain)

            async def remove_outbound_group_sessions(self, rooms):
                if world.remove_fails:
                    raise OSError("store error")
                world.removed.append((rooms, (Path(state_dir) / "haven" / "pin.json").exists()))

        async def fetch(users, include_untracked=False):
            return None

        async def share(room, users):
            server.shared.append(users)

        async def decrypt(evt):
            return NS(room_id=evt.room_id, sender=evt.sender,
                      content=NS(serialize=lambda: evt.plain))

        async def by_key(user, key):
            return server.devices.get(key)

        async def query(users):
            return NS(master_keys={OWNER: NS(first_ed25519_key=server.master)} if server.master else {})

        async def state(room, kind):
            if isinstance(server.encryption, Exception):
                raise server.encryption
            return server.encryption

        async def send(room, kind, content, **kwargs):
            server.sent.append((room, kind, content))
            return "$1"

        async def upload(data, **kwargs):
            server.uploads.append((data, kwargs))
            return f"mxc://h/{len(server.uploads)}"

        async def encrypt(room, kind, content):
            return {"ciphertext": content}

        self.olm = NS(crypto_store=Store(), _fetch_keys=fetch, share_group_session=share,
                      decrypt_megolm_event=decrypt, get_or_fetch_device_by_key=by_key)
        self.client = NS(crypto=self.olm, query_keys=query, get_state_event=state, encrypt=encrypt,
                         send_message_event=send, upload_media=upload)
        self.replies, self.chain, self.removed, self.remove_fails = [], [], [], False

        async def reply(room, text):
            self.replies.append(text)
            await self.client.send_message_event(room, "m.room.message", {"body": text})

        self.adapter = NS(_allowed_user_ids={OWNER}, _allowed_room_ids={ROOM}, _e2ee_mode="required",
                          _store_dir=Path(state_dir) / "store", send=reply)
        self.guard = guard_module.Guard(self.adapter)
        self.guard.attach(self.client)

    async def receive(self, body, sender=OWNER, key="phone", room=ROOM, **content):
        event = NS(room_id=room, sender=sender, content=NS(session_id=key),
                   plain={"msgtype": "m.text", "body": body, **content})
        return await self.guard.accept(await self.olm.decrypt_megolm_event(event))

    async def say(self, text="secret"):
        await self.client.send_message_event(ROOM, "m.room.message", {"body": text})

    async def pair(self):
        await self.receive(guard_module.new_code(self.guard.state))


class GuardTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        ATTACHMENTS.broken = False
        self.world = World(self.tmp)
        self.server, self.guard = self.world.server, self.world.guard
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)

    async def refused(self, awaitable):
        before = len(self.server.sent), len(self.server.uploads)
        with self.assertRaises(Exception):
            await awaitable
        self.assertEqual((len(self.server.sent), len(self.server.uploads)), before)

    async def test_nothing_is_sent_unless_the_room_check_succeeds_and_says_encrypted(self):
        await self.world.pair()
        for answer in (None, NS(algorithm="m.other"), OSError("server error")):
            self.server.encryption = answer
            await self.refused(self.world.say())
            await self.refused(self.guard.upload(b"file"))

    async def test_only_encrypted_messages_to_the_approved_room(self):
        await self.world.pair()
        await self.world.say()
        self.assertEqual(self.server.sent[-1][1], "m.room.encrypted")
        await self.refused(self.client_send("!other:h", "m.room.message"))
        await self.refused(self.client_send(ROOM, "m.reaction"))
        await self.refused(self.world.client.upload_media(b"plain"))

    def client_send(self, room, kind):
        return self.world.client.send_message_event(room, kind, {}, disable_encryption=True)

    async def test_start_needs_required_mode_one_owner_and_one_room(self):
        good = dict(_allowed_user_ids={OWNER}, _allowed_room_ids={ROOM}, _e2ee_mode="required")
        for change in ({"_e2ee_mode": "optional"}, {"_e2ee_mode": "off"}, {"_allowed_room_ids": set()},
                       {"_allowed_user_ids": set()}, {"_allowed_user_ids": {OWNER, "@b:h"}}):
            with self.assertRaises(guard_module.Refused):
                guard_module.Guard(NS(**{**good, **change}))

    async def test_a_device_the_server_adds_gets_no_keys(self):
        await self.world.pair()
        self.server.devices["added"] = device("added")
        self.assertEqual(await self.world.olm.resolve_trust(self.server.devices["added"]), Trust.UNVERIFIED)
        self.assertEqual(await self.world.olm.resolve_trust(self.server.devices["phone"]), Trust.CROSS_SIGNED_TOFU)
        self.assertEqual(self.world.olm.send_keys_min_trust, Trust.CROSS_SIGNED_TOFU)
        self.assertEqual(self.world.olm.share_keys_min_trust, Trust.CROSS_SIGNED_TOFU)
        self.assertFalse(await self.world.receive("hi", key="added"))
        del self.server.devices["phone"]
        await self.refused(self.world.say())  # nobody left who may read it

    async def test_a_changed_set_of_signed_devices_starts_a_new_session(self):
        self.server.devices["laptop"] = device("laptop")
        self.server.signed.add(("laptop", "ssk-" + PIN))
        await self.world.pair()

        async def new_session():
            del self.world.removed[:]
            await self.world.say()
            return bool(self.world.removed)

        await self.world.say()
        self.assertFalse(await new_session())
        self.server.signed.discard(("laptop", "ssk-" + PIN))  # still on the account
        self.assertTrue(await new_session())
        self.server.signed.add(("laptop", "ssk-" + PIN))
        self.assertTrue(await new_session())
        del self.server.devices["laptop"]  # signed out
        self.assertTrue(await new_session())
        self.assertFalse(await new_session())
        self.guard.recipients = None  # as after a restart, with the session still stored
        self.assertTrue(await new_session())

    async def test_old_sessions_are_dropped_before_the_pin_is_written(self):
        code = guard_module.new_code(self.guard.state)
        self.world.remove_fails = True
        with self.assertRaises(OSError):
            await self.world.receive(code)
        self.assertIsNone(self.guard.pin())
        await self.refused(self.world.say())

    async def test_another_member_gets_no_keys(self):
        await self.world.pair()
        await self.world.olm.share_group_session(ROOM, [OWNER, "@intruder:h"])
        self.assertEqual(self.server.shared[-1], [OWNER])
        stranger = device("phone", user="@intruder:h")
        self.assertEqual(await self.world.olm.resolve_trust(stranger), Trust.UNVERIFIED)

    async def test_unencrypted_foreign_and_forwarded_events_start_nothing(self):
        await self.world.pair()
        self.assertTrue(await self.world.receive("hello"))
        forged = NS(room_id=ROOM, sender=OWNER, mautrix={"was_encrypted": True, "trust_state": 300},
                    _haven={"sender_key": "phone"})
        self.assertFalse(await self.guard.accept(forged))
        self.assertFalse(await self.world.receive("x", sender="@intruder:h"))
        self.assertFalse(await self.world.receive("x", room="!other:h"))
        self.world.chain = ["someone-else", "phone"]
        self.assertFalse(await self.world.receive("x"))

    async def test_wrong_expired_reused_or_unencrypted_codes_pin_nothing(self):
        code = guard_module.new_code(self.guard.state)
        plain = NS(room_id=ROOM, sender=OWNER, content=NS(serialize=lambda: {"body": code}))
        self.assertFalse(await self.guard.accept(plain))
        self.server.devices["added"] = device("added")
        await self.world.receive(code, key="added")  # right code, unsigned device
        await self.world.receive("WRONG")
        self.assertIsNone(self.guard.pin())
        self.assertEqual(self.world.replies, [])
        await self.refused(self.world.say())  # nothing else is answered before a code
        self.assertFalse(await self.world.receive("what is in my files?"))
        for _ in range(guard_module.CODE_ATTEMPTS):
            await self.world.receive("WRONG")
        await self.world.receive(code)  # out of attempts
        self.assertIsNone(self.guard.pin())
        late = guard_module.new_code(self.guard.state, now=1)
        await self.world.receive(late)  # expired
        self.assertIsNone(self.guard.pin())
        self.assertEqual(self.server.sent, [])

    async def test_a_code_works_once_and_is_not_logged(self):
        code = guard_module.new_code(self.guard.state)
        records = []
        handler = logging.Handler()
        handler.emit = lambda record: records.append(record.getMessage())
        logging.disable(logging.NOTSET)
        root = logging.getLogger()
        root.addHandler(handler)
        self.addCleanup(root.removeHandler, handler)
        root.setLevel(1)
        self.addCleanup(root.setLevel, logging.WARNING)
        await self.world.receive(f" {code.lower()} ")
        self.assertEqual(self.guard.pin(), PIN)
        self.assertEqual(self.world.removed[0], ([ROOM], False))
        self.assertEqual(len(self.world.replies), 1)
        self.assertNotIn(code, " ".join(records).upper())
        self.assertNotIn(code, (self.guard.state / "pin.json").read_text())
        self.assertFalse(guard_module.use_code(self.guard.state, code))

    async def test_a_replaced_identity_stops_the_chat_also_with_a_new_key_store(self):
        await self.world.pair()
        server = Server()
        server.master = "MASTER2"
        server.signed = {("ssk-MASTER2", "MASTER2"), ("phone", "ssk-MASTER2")}
        fresh = World(self.tmp, server)  # only the pin file survives
        with self.assertRaisesRegex(guard_module.Refused, "identity changed"):
            await fresh.say()
        with self.assertRaisesRegex(guard_module.Refused, "identity changed"):
            await fresh.receive("hello")
        self.assertEqual(await fresh.olm.resolve_trust(server.devices["phone"]), Trust.UNVERIFIED)
        self.assertEqual((server.sent, server.uploads), ([], []))
        server.master = None  # the server withholds the identity: the check did not succeed
        await self.refused(fresh.say())

    async def test_files_are_encrypted_nameless_and_never_sent_plain(self):
        await self.world.pair()
        info = await self.guard.upload(b"photo")
        data, kwargs = self.server.uploads[-1]
        self.assertNotIn(b"photo", data)
        self.assertEqual(kwargs, {"mime_type": "application/octet-stream", "size": len(data)})
        self.assertIn(info["url"], (self.guard.state / "files.txt").read_text())
        ATTACHMENTS.broken = True
        await self.refused(self.guard.upload(b"document"))

    async def test_every_file_is_listed_before_anything_decides_to_open_it(self):
        await self.world.receive(  # not paired: nothing is opened, everything is listed
            "photo", url="mxc://h/plain-url", file={"url": "mxc://h/file"},
            info={"size": 10 ** 9, "thumbnail_url": "mxc://h/thumb-url", "thumbnail_file": {"url": "mxc://h/thumb"}},
            **{"m.new_content": {"file": {"url": "mxc://h/edit"}}})
        await self.world.receive("sticker", url="mxc://h/sticker", key="unknown-device")
        await self.world.receive("elsewhere", url="mxc://h/other-room", room="!other:h")
        await self.world.receive("again", url="mxc://h/sticker")
        listed = (self.guard.state / "files.txt").read_text().split()
        self.assertEqual(sorted(listed), sorted(f"mxc://h/{n}" for n in (
            "plain-url", "file", "thumb-url", "thumb", "edit", "sticker")))
        self.assertEqual((self.guard.state / "files.txt").stat().st_mode & 0o777, 0o600)


class ConnectTest(unittest.IsolatedAsyncioTestCase):
    async def test_a_refused_reconnect_ends_the_old_session(self):
        names = ("_connect_setup_e2ee", "_on_room_message", "_on_reaction", "_upload_and_send",
                 "_schedule_invite_join", "_join_room_by_id", "_resolve_room_identity", "_get_display_name",
                 "_send_exec_approval_prompt", "send_model_picker", "send_choice_picker", "create_room",
                 "set_presence", "redact_message", "_wire_plugin_handlers", "_abort_connect", "_absorb_sync", "connect")
        base = type("Base", (), {"_send_exec_approval_prompt": None})
        adapter = type("MatrixAdapter", (base,), {name: None for name in names})
        ended = []

        async def disconnect(self):
            ended.append(True)

        adapter.disconnect = disconnect
        adapter._resolve_store_dir = lambda self: HOME.path / "platforms/matrix/store"
        guard_module.install(NS(MatrixAdapter=adapter, _standalone_send=None, _scoped_recovery_key=None,
                                _recovery_key_output_path=None))
        with tempfile.TemporaryDirectory() as tmp:
            HOME.root = HOME.path = Path(tmp).resolve()
            instance = adapter()
            instance._access_token, instance._password, instance._client = "old", "", object()
            logging.disable(logging.CRITICAL)
            self.addCleanup(logging.disable, logging.NOTSET)
            self.assertFalse(await instance.connect())
        self.assertEqual((ended, instance._access_token), ([True], ""))


class SyncMarkTest(unittest.IsolatedAsyncioTestCase):
    async def test_only_a_sync_that_worked_is_marked(self):
        names = ("connect", "_connect_setup_e2ee", "_on_room_message", "_on_reaction", "_upload_and_send",
                 "_schedule_invite_join", "_join_room_by_id", "_resolve_room_identity", "_get_display_name",
                 "_send_exec_approval_prompt", "send_model_picker", "send_choice_picker", "create_room",
                 "set_presence", "redact_message", "_wire_plugin_handlers", "_abort_connect",
                 "_resolve_store_dir", "disconnect")

        async def absorb(self, data):
            if data is None:
                raise ValueError("sync failed")
            return "batch"

        base = type("Base", (), {"_send_exec_approval_prompt": None})
        adapter = type("MatrixAdapter", (base,), {**{name: None for name in names}, "_absorb_sync": absorb})
        guard_module.install(NS(MatrixAdapter=adapter, _standalone_send=None, _scoped_recovery_key=None,
                                _recovery_key_output_path=None))
        with tempfile.TemporaryDirectory() as tmp:
            instance = adapter()
            instance._haven = NS(state=Path(tmp) / "haven")
            marker = instance._haven.state / "synced"
            with self.assertRaises(ValueError):
                await instance._absorb_sync(None)
            self.assertFalse(marker.exists())
            self.assertEqual(await instance._absorb_sync({}), "batch")
            os.utime(marker, (0, 0))
            await instance._absorb_sync({})
            self.assertGreater(marker.stat().st_mtime, 0)


class InstallTest(unittest.TestCase):
    def test_install_replaces_the_unsafe_paths_or_fails(self):
        base = type("Base", (), {"_send_exec_approval_prompt": lambda self: None})
        names = ("connect", "_connect_setup_e2ee", "_on_room_message", "_on_reaction", "_upload_and_send",
                 "_schedule_invite_join", "_join_room_by_id", "_resolve_room_identity", "_get_display_name",
                 "_send_exec_approval_prompt", "send_model_picker", "send_choice_picker", "create_room",
                 "set_presence", "redact_message", "_wire_plugin_handlers", "_abort_connect",
                 "_resolve_store_dir", "disconnect", "_absorb_sync")
        adapter = type("MatrixAdapter", (base,), {name: (lambda self: "upstream") for name in names})
        functions = ("_standalone_send", "_scoped_recovery_key", "_recovery_key_output_path")
        module = NS(MatrixAdapter=adapter, **{name: (lambda: "from env") for name in functions})
        for name in functions:
            partial = NS(**{k: v for k, v in vars(module).items() if k != name})
            with self.assertRaisesRegex(ImportError, name):
                guard_module.install(partial)
        guard_module.install(module)
        with tempfile.TemporaryDirectory() as tmp:
            HOME.root = HOME.path = Path(tmp).resolve()
            self.assertEqual(module._scoped_recovery_key(), "")  # no file: never the environment's
            self.assertEqual(module._recovery_key_output_path(), HOME.path / "platforms/matrix/store/recovery-key")
        self.assertIs(adapter._send_exec_approval_prompt, base._send_exec_approval_prompt)
        self.assertIsNone(adapter.send_model_picker)
        self.assertIn("plain-text Matrix delivery is off", asyncio.run(module._standalone_send())["error"])
        self.assertIsNone(asyncio.run(adapter._on_reaction(adapter(), None)))
        del adapter._on_reaction
        with self.assertRaises(ImportError):
            guard_module.install(module)

    def test_only_the_matrix_layer_patches_the_adapter(self):
        dockerfile = (HERE / "Dockerfile").read_text()
        layer = dockerfile[dockerfile.index('ARG HAVEN_MATRIX=""'):dockerfile.index("rm -rf /tmp/matrix")]
        self.assertLess(layer.index('"") exit 0'), layer.index("0003-haven-matrix-guard.patch\"; \\"))
        self.assertEqual(dockerfile.count('apply "$lock/0003-haven-matrix-guard.patch"'), 1)
        self.assertIn("haven_guard.install(", (HERE / "patches" / "0003-haven-matrix-guard.patch").read_text())


if __name__ == "__main__":
    unittest.main()
