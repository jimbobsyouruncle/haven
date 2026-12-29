#!/usr/bin/env python3
"""Haven's refusals for the Hermes Matrix adapter (ADR-0015, #630).

The image build copies this file beside the pinned adapter and a small patch calls
install() there. It replaces every path that could send or accept plain text, and
ties the chat to one owner, one room and one pinned cross-signing identity.

Credentials, one set for each Hermes profile (#631), in
<profile home>/platforms/matrix/store/, each a private file (0600):
  access-token  the only token used; environment, config and password are ignored
  profile       the name of the profile the token was made for
  recovery-key  written by the adapter at first start
They are read when the adapter connects. Changing or removing them does not end a
chat that is already connected: sign the account out on the server for that.

State, in <HERMES_HOME>/platforms/matrix/haven/:
  pairing.json  hash, expiry and attempt count of the one-time code
  pin.json      the owner and their master key, written when the code is accepted
  files.txt     one mxc:// id per line, for deleting the persona (#631)
  synced        empty; its time is the last sync that worked (persona-matrix-hermes.py)

`haven_guard.py new-code <state dir>` prints a code and forgets the old pin.
"""
import asyncio
import hashlib
import hmac
import io
import json
import logging
import os
import secrets
import stat
import sys
import time
from pathlib import Path

CODE_SECONDS, CODE_ATTEMPTS = 600, 5
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
MAX_MEDIA_BYTES = 50 * 1024 * 1024
MEGOLM = "m.megolm.v1.aes-sha2"
log = logging.getLogger(__name__)


class Refused(Exception):
    """Nothing is sent or acted on."""


class Decrypted:
    """Marks an event this process decrypted. Server JSON cannot create one."""

    def __init__(self, sender_key, forwarded):
        self.sender_key, self.forwarded = sender_key, forwarded


def _read(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _write(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = path.with_suffix(".new")
    with open(temp, "w", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
        json.dump(data, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)


def _digest(code):
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


def new_code(state, now=None):
    """Start connecting: a fresh code, and no pinned identity until it is used."""
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(10))
    (state / "pin.json").unlink(missing_ok=True)
    _write(state / "pairing.json", {"sha256": _digest(code), "attempts": 0,
                                    "expires": (now or time.time()) + CODE_SECONDS})
    return code


def pending_code(state, now=None):
    record = _read(state / "pairing.json")
    if record and (now or time.time()) < record["expires"] and record["attempts"] < CODE_ATTEMPTS:
        return record
    return None


def use_code(state, text, now=None):
    """True once, for the right code in time. Every other try counts."""
    record = pending_code(state, now)
    if record is None:
        return False
    record["attempts"] += 1
    _write(state / "pairing.json", record)
    if not hmac.compare_digest(record["sha256"], _digest(text)):
        return False
    (state / "pairing.json").unlink()
    return True


def record_files(state, content):
    """Durably list every mxc id an event's content names."""
    found, stack = [], [content]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            for key, value in item.items():
                if key in ("url", "thumbnail_url") and isinstance(value, str) and value.startswith("mxc://"):
                    if not any(c.isspace() for c in value):
                        found.append(value)
                else:
                    stack.append(value)
    if not found:
        return
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    listed = state / "files.txt"
    with open(listed, "a+", opener=lambda p, f: os.open(p, f, 0o600)) as handle:
        handle.seek(0)
        known = set(handle.read().split())
        handle.write("".join(f"{uri}\n" for uri in dict.fromkeys(found) if uri not in known))
        handle.flush()
        os.fsync(handle.fileno())


def thumbnail(data):
    """(PNG bytes, info, width, height) for an image, or None if it cannot be read."""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
            small = image.convert("RGBA")
            small.thumbnail((320, 320))
            out = io.BytesIO()
            small.save(out, "PNG")
    except Exception:
        return None
    png = out.getvalue()
    return png, {"mimetype": "image/png", "size": len(png), "w": small.width, "h": small.height}, width, height


def _secret_file(path):
    """The value in a private regular file with one name, or "". The file is not followed if it is a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_nlink != 1:
                return ""
            data = os.read(fd, 4097)
        finally:
            os.close(fd)
        text = data.decode("ascii").strip()
    except (OSError, UnicodeDecodeError):
        return ""
    return text if len(data) <= 4096 and all(" " <= c <= "~" for c in text) else ""


def _store():
    """The current profile's own key store. A link anywhere below the Hermes root refuses."""
    from hermes_constants import get_default_hermes_root, get_hermes_home
    store, root = get_hermes_home() / "platforms/matrix/store", get_default_hermes_root()
    if os.path.realpath(store) != os.path.join(os.path.realpath(root), os.path.relpath(store, root)):
        raise Refused("the key store must not be reached through a link")
    return store


def load_credentials(adapter):
    """Give the adapter the token from its own profile's store, and no other credential."""
    from hermes_constants import get_hermes_home, profile_name_for_home
    if not hasattr(adapter, "_access_token") or not hasattr(adapter, "_password"):
        raise Refused("the adapter no longer keeps its credentials where Haven expects them")
    adapter._access_token = adapter._password = ""
    store, profile = _store(), profile_name_for_home(get_hermes_home())
    if adapter._resolve_store_dir() != store:
        raise Refused("the old matrix/store folder would be used; remove it")
    if not profile or _secret_file(store / "profile") != profile:
        raise Refused(f"profile {profile!r} has no Matrix account of its own")
    token = _secret_file(store / "access-token")
    if not token or " " in token:
        raise Refused(f"profile {profile!r} has no usable Matrix access token")
    if os.path.lexists(store / "recovery-key") and not _secret_file(store / "recovery-key"):
        raise Refused(f"profile {profile!r} has a recovery key that is not a private file with a key in it")
    adapter._access_token = token


class Guard:
    """One connected adapter: its owner, its room and its hold on the client."""

    def __init__(self, adapter):
        owners, rooms = adapter._allowed_user_ids, adapter._allowed_room_ids
        if adapter._e2ee_mode != "required":
            raise Refused("MATRIX_E2EE_MODE must be 'required'")
        if len(owners) != 1 or len(rooms) != 1:
            raise Refused("set exactly one MATRIX_ALLOWED_USERS (the owner) and one MATRIX_ALLOWED_ROOMS")
        (self.owner,), (self.room,) = owners, rooms
        self.adapter = adapter
        self.client = self.olm = None
        self.lock, self.sending = asyncio.Lock(), asyncio.Lock()
        self.recipients = None  # the signed owner devices at the last send

    @property
    def state(self):
        return self.adapter._store_dir.parent / "haven"

    def pin(self):
        record = _read(self.state / "pin.json")
        return record["master_key"] if record and record.get("owner") == self.owner else None

    async def check_room(self):
        """The server says, right now, that the room is encrypted. Any failure refuses."""
        from mautrix.types import EventType, RoomID
        content = await self.client.get_state_event(RoomID(self.room), EventType.ROOM_ENCRYPTION)
        if not content or str(content.algorithm) != MEGOLM:
            raise Refused("the approved room is not encrypted")

    async def owner_master(self):
        """Fetch the owner's keys again and return the master key the server holds now."""
        from mautrix.types import CrossSigningUsage, UserID
        owner = UserID(self.owner)
        master = (await self.client.query_keys([owner])).master_keys.get(owner)
        if master is None:
            raise Refused("the owner has no cross-signing identity on the server")
        await self.olm._fetch_keys([owner], include_untracked=True)
        stored = (await self.olm.crypto_store.get_cross_signing_keys(owner)).get(CrossSigningUsage.MASTER)
        if stored is None or str(stored.key) != str(master.first_ed25519_key):
            raise Refused("the owner's keys could not be fetched")
        return str(stored.key)

    async def check_identity(self):
        pinned = self.pin()
        if pinned is None:
            raise Refused("the owner has not entered the one-time code")
        if await self.owner_master() != pinned:
            log.error("Haven: the owner's Matrix identity CHANGED. Chat stopped; connect the persona again.")
            raise Refused("the owner's Matrix identity changed; connect the persona again")
        return pinned

    async def signed_by(self, device, master):
        """Is this an owner device that the identity `master` signed?"""
        from mautrix.types import CrossSigner, CrossSigningUsage
        if str(device.user_id) != self.owner:
            return False
        store = self.olm.crypto_store
        keys = await store.get_cross_signing_keys(device.user_id)
        msk, ssk = keys.get(CrossSigningUsage.MASTER), keys.get(CrossSigningUsage.SELF)
        if msk is None or ssk is None or str(msk.key) != master:
            return False
        signer = CrossSigner(device.user_id, ssk.key)
        return bool(
            await store.is_key_signed_by(signer, CrossSigner(device.user_id, msk.key))
            and await store.is_key_signed_by(CrossSigner(device.user_id, device.signing_key), signer))

    def attach(self, client):
        """Take over every way this client encrypts, sends, uploads and decrypts."""
        from mautrix.crypto import attachments
        from mautrix.types import EventType, RoomID, TrustState, UserID
        self.client, self.olm = client, client.crypto
        olm = self.olm
        send, upload, share, decrypt = (client.send_message_event, client.upload_media,
                                        olm.share_group_session, olm.decrypt_megolm_event)
        # mautrix logs decrypted content, the one-time code included, at TRACE.
        logging.getLogger("mau.client.crypto").setLevel(logging.DEBUG)

        async def resolve_trust(device, allow_fetch=True):
            pinned = self.pin()
            if pinned and device.trust != TrustState.BLACKLISTED and await self.signed_by(device, pinned):
                return TrustState.CROSS_SIGNED_TOFU
            return TrustState.UNVERIFIED

        async def share_group_session(room_id, users):
            await share(room_id, [UserID(self.owner)])  # the server's member list picks nobody

        async def decrypt_megolm_event(evt):
            out = await decrypt(evt)
            session = await olm.crypto_store.get_group_session(evt.room_id, evt.content.session_id)
            out._haven = Decrypted(
                session.sender_key, list(session.forwarding_chain) not in ([], [session.sender_key]))
            if str(evt.room_id) == self.room:  # every type, before anything decides to open it
                record_files(self.state, out.content.serialize())
            return out

        async def send_message_event(room_id, event_type, content, **_ignored):
            if event_type != EventType.ROOM_MESSAGE or str(room_id) != self.room:
                raise Refused("only messages to the approved room are sent; reactions are off")
            async with self.sending:
                devices = await self.ready()
                if devices != self.recipients:
                    # mautrix misses a device that only lost its signature, and relies on the
                    # server's room list for removed ones. A new session needs neither.
                    await olm.crypto_store.remove_outbound_group_sessions([self.room])
                    self.recipients = devices
                encrypted = await client.encrypt(RoomID(self.room), event_type, content)
            return await send(RoomID(self.room), EventType.ROOM_ENCRYPTED, encrypted, disable_encryption=True)

        async def upload_media(*_args, **_kwargs):
            raise Refused("plain uploads are off")

        async def upload_encrypted(data):
            await self.ready()
            ciphertext, info = attachments.encrypt_attachment(data)
            uri = str(await upload(ciphertext, mime_type="application/octet-stream", size=len(ciphertext)))
            record_files(self.state, {"url": uri})
            return {**info.serialize(), "url": uri}

        olm.resolve_trust = resolve_trust
        olm.send_keys_min_trust = olm.share_keys_min_trust = TrustState.CROSS_SIGNED_TOFU
        olm.share_group_session, olm.decrypt_megolm_event = share_group_session, decrypt_megolm_event
        client.send_message_event, client.upload_media = send_message_event, upload_media
        self.upload = upload_encrypted

    async def ready(self):
        """Everything that must hold before a byte is sent. Returns who may read it."""
        from mautrix.types import UserID
        await self.check_room()
        pinned = await self.check_identity()
        devices = await self.olm.crypto_store.get_devices(UserID(self.owner)) or {}
        signed = frozenset([str(d.signing_key) for d in devices.values() if await self.signed_by(d, pinned)])
        if not signed:
            raise Refused("the owner has no device signed by the pinned identity")
        return signed

    async def pair(self, device, content):
        """Before a pin exists, the one-time code is the only thing that is read."""
        if pending_code(self.state) is None:
            return
        master = await self.owner_master()
        if not await self.signed_by(device, master):
            log.warning("Haven: ignored a message from a device the owner has not signed")
            return
        if content.get("msgtype") != "m.text" or not use_code(self.state, content.get("body", "")):
            return
        # A group session shared under an earlier pin must be gone before this one counts.
        await self.olm.crypto_store.remove_outbound_group_sessions([self.room])
        self.recipients = None
        _write(self.state / "pin.json", {"owner": self.owner, "master_key": master})
        log.info("Haven: the one-time code was accepted; the owner's identity is pinned")
        await self.adapter.send(self.room, "Connected. This chat now answers only your verified devices.")

    async def accept(self, event):
        """Should the adapter act on this event? Also consumes the one-time code."""
        from mautrix.types import UserID
        mark = getattr(event, "_haven", None)
        if not isinstance(mark, Decrypted):
            if str(event.room_id) == self.room and hasattr(getattr(event, "content", None), "serialize"):
                record_files(self.state, event.content.serialize())
            log.warning("Haven: ignored an event that did not arrive encrypted")
            return False
        if str(event.room_id) != self.room or str(event.sender) != self.owner or mark.forwarded:
            return False
        async with self.lock:
            paired = self.pin() is not None
            if paired:
                await self.check_identity()
            else:
                await self.owner_master()
            device = await self.olm.get_or_fetch_device_by_key(UserID(self.owner), mark.sender_key)
            if device is None:
                return False
            if not paired:
                await self.pair(device, event.content.serialize())
                return False
        if await self.signed_by(device, self.pin()):
            return True
        log.warning("Haven: ignored a message from a device the owner has not signed")
        return False


def install(module):
    """Replace the adapter's unsafe paths. A missing name means upstream moved: fail."""
    adapter = module.MatrixAdapter
    base = adapter.__mro__[1]
    names = ("connect", "_connect_setup_e2ee", "_on_room_message", "_on_reaction", "_upload_and_send",
             "_schedule_invite_join", "_join_room_by_id", "_resolve_room_identity", "_get_display_name",
             "_send_exec_approval_prompt", "send_model_picker", "send_choice_picker", "create_room",
             "set_presence", "redact_message", "_wire_plugin_handlers", "_abort_connect",
             "_resolve_store_dir", "disconnect", "_absorb_sync")
    functions = ("_standalone_send", "_scoped_recovery_key", "_recovery_key_output_path")
    missing = [n for n in names if not hasattr(adapter, n)] + [n for n in functions if not hasattr(module, n)]
    if missing:
        raise ImportError(f"Haven Matrix guard: the adapter no longer has {missing}")
    original = {n: getattr(adapter, n) for n in names}

    async def connect(self, *args, **kwargs):
        try:
            load_credentials(self)
            guard = self._haven = Guard(self)
        except Refused as exc:
            log.error("Haven: Matrix not started: %s", exc)
            if getattr(self, "_client", None) is not None:
                await self.disconnect()  # a reconnect must not leave the old session syncing
            return False
        self._reactions_enabled = False
        self._max_media_bytes = min(self._max_media_bytes, MAX_MEDIA_BYTES)
        return await original["connect"](self, *args, **kwargs)

    async def absorb_sync(self, *args, **kwargs):
        # A dead server or a revoked token leaves Hermes' status at "connected"; this stops moving.
        result = await original["_absorb_sync"](self, *args, **kwargs)
        try:
            self._haven.state.mkdir(mode=0o700, parents=True, exist_ok=True)
            marker = self._haven.state / "synced"
            marker.touch(mode=0o600)
        except OSError as exc:
            log.warning("Haven: cannot record the sync: %s", exc)
        return result

    async def setup_e2ee(self, client, api, state_store):
        if not await original["_connect_setup_e2ee"](self, client, api, state_store):
            return False
        try:
            if not getattr(client, "crypto", None):
                raise Refused("encryption is not available")
            guard = self._haven
            guard.attach(client)
            # Checked before the first sync: stopping a running sync can lose one-time keys.
            if not await self._join_room_by_id(guard.room):
                raise Refused("cannot join the approved room")
            await guard.check_room()
            if guard.pin():
                await guard.check_identity()
        except Exception as exc:
            log.error("Haven: Matrix not started: %s", exc)
            return await self._abort_connect(api, self._crypto_db)
        return True

    async def on_room_message(self, event):
        try:
            if not await self._haven.accept(event):
                return
        except Exception as exc:
            log.error("Haven: ignored a message: %s", exc)
            return
        await original["_on_room_message"](self, event)

    async def on_reaction(self, event):
        return None  # reactions are not encrypted, so they never mean anything

    async def upload_and_send(self, room_id, data, filename, content_type, msgtype, caption=None, reply_to=None,
                              metadata=None, is_voice=False, voice_metadata=None):
        if len(data) > self._max_media_bytes:
            return self._media_too_large(len(data))
        try:
            if room_id != self._haven.room:
                raise Refused("not the approved room")
            info = {"mimetype": content_type, "size": len(data)}
            content = {"msgtype": msgtype, "body": caption or filename, "filename": filename, "info": info}
            small = thumbnail(data) if msgtype == "m.image" else None
            content["file"] = await self._haven.upload(data)
            if small:
                png, info["thumbnail_info"], info["w"], info["h"] = small
                info["thumbnail_file"] = await self._haven.upload(png)
        except Exception as exc:
            log.error("Haven: file not sent: %s", exc)
            return module.SendResult(success=False, error=f"file not sent: {exc}")
        if is_voice:
            content["org.matrix.msc3245.voice"] = {}
            audio = {k: v for k in ("duration", "waveform") if (v := (voice_metadata or {}).get(k)) is not None}
            if "duration" in audio:
                info["duration"] = audio["duration"]
            if audio:
                content["org.matrix.msc1767.audio"] = audio
        self._apply_relation_metadata(content, reply_to=reply_to, metadata=metadata)
        return await self._send_content_event(room_id, content)

    def schedule_invite_join(self, room_id, *, is_direct=False, inviter=""):
        if room_id == self._haven.room and inviter == self._haven.owner:
            original["_schedule_invite_join"](self, room_id, is_direct=is_direct, inviter=inviter)

    async def join_room(self, room_id):
        if room_id != self._haven.room:
            return False
        return await original["_join_room_by_id"](self, room_id)

    async def room_identity(self, room_id, *, force_refresh=False):
        # Room names, topics and display names are unencrypted and the server can write them.
        return module.MatrixRoomIdentity(
            room_id=room_id, room_name=None, room_topic=None, canonical_alias=None, server_name=None,
            joined_member_count=2, is_direct_account_data=True, display_name="Haven",
            has_explicit_name=False, chat_type="dm", conflict=False)

    async def display_name(self, room_id, user_id):
        return user_id.removeprefix("@").split(":")[0]

    async def create_room(self, *args, **kwargs):
        return None

    async def set_presence(self, state="online", status_msg=""):
        return await original["set_presence"](self, state)

    async def redact_message(self, room_id, event_id, reason=""):
        return await original["redact_message"](self, room_id, event_id)

    async def standalone_send(*args, **kwargs):
        return {"error": "Haven: plain-text Matrix delivery is off"}

    for name, function in {
            "connect": connect, "_connect_setup_e2ee": setup_e2ee, "_on_room_message": on_room_message,
            "_on_reaction": on_reaction, "_upload_and_send": upload_and_send,
            "_schedule_invite_join": schedule_invite_join, "_join_room_by_id": join_room,
            "_resolve_room_identity": room_identity, "_get_display_name": display_name,
            "_absorb_sync": absorb_sync,
            "create_room": create_room, "set_presence": set_presence, "redact_message": redact_message,
            # Approvals and pickers fall back to typed commands, which arrive encrypted.
            "_send_exec_approval_prompt": base._send_exec_approval_prompt,
            "send_model_picker": None, "send_choice_picker": None,
            # Plugin handlers would see raw, unchecked events.
            "_wire_plugin_handlers": lambda self, native=None: None}.items():
        setattr(adapter, name, function)
    module._standalone_send = standalone_send
    module._scoped_recovery_key = lambda: _secret_file(_store() / "recovery-key")
    module._recovery_key_output_path = lambda: _store() / "recovery-key"
    adapter._haven_guarded = True


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "new-code":
        sys.exit("usage: haven_guard.py new-code <state dir>")
    print(new_code(Path(sys.argv[2])))
