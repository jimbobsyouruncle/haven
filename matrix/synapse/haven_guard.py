"""Haven's refusals for the Matrix server (ADR-0015, #629). A Synapse module.

It refuses plain messages, rooms without encryption, pictures, free-text
membership reasons and recognisably unencrypted uploads. Anything unexpected,
including an error in this module, refuses. It is a safety net against
mistakes: encryption itself is done by the clients.

A persona account (user type "bot") creates no room, invites nobody, changes no
room state and joins only on an invitation from @haven-admin. Whatever makes a
persona's account must set the type in the same call that creates it: the admin
API, PUT /_synapse/admin/v2/users/<id> with {"user_type": "bot", "admin": false}.
No person or service account may have that type, and nothing may clear it: it is
the only thing that marks a persona. Only a server admin can set or change it.
To-device messages between two persona accounts cannot be stopped here.

Still accepted as plain text: room names and topics, display names and other
profile fields, account data and to-device messages.
"""
import re
from collections.abc import Mapping

from synapse.api.errors import Codes, SynapseError
from synapse.module_api import NOT_SPAM

MEGOLM = "m.megolm.v1.aes-sha2"
PERSONA_TYPE = "bot"  # Synapse's user_type; see the module docstring
# State events a room needs. No m.room.avatar: pictures are refused.
ROOM_STATE = {"m.room.power_levels", "m.room.join_rules", "m.room.history_visibility", "m.room.guest_access",
              "m.room.name", "m.room.topic", "m.room.canonical_alias", "m.room.pinned_events", "m.room.server_acl"}
SERVER_STATE = {"m.room.create", "m.room.member", "m.room.tombstone"}
ENCRYPTION_KEYS = {"algorithm", "rotation_period_ms", "rotation_period_msgs"}
ENCRYPTED_KEYS = {"algorithm", "ciphertext", "sender_key", "device_id", "session_id", "m.relates_to"}
RELATION_KEYS = {"rel_type", "event_id", "m.in_reply_to", "is_falling_back"}
RELATIONS = {"m.replace", "m.thread", "m.reference"}
BASE64 = re.compile(r"[A-Za-z0-9+/=_-]+")
TOKEN = re.compile(r"[!-~]{1,255}")  # printable ASCII, no spaces
EVENT_ID = re.compile(r"\$[A-Za-z0-9+/=_.:-]{1,254}")
# File signatures. All are three bytes or more, so ciphertext rarely matches.
MAGIC = (b"\x89PNG\r\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"%PDF-", b"PK\x03\x04", b"PK\x05\x06",
         b"\x1f\x8b\x08", b"7z\xbc\xaf\x27\x1c", b"RIFF", b"OggS", b"ID3", b"\x7fELF", b"\xd0\xcf\x11\xe0",
         b"II*\x00", b"MM\x00*", b"fLaC", b"\x1a\x45\xdf\xa3", b"BZh9", b"\xfd7zXZ\x00", b"\x28\xb5\x2f\xfd",
         b"Rar!\x1a\x07", b"SQLite format 3\x00")


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def encryption_ok(content):
    return content.get("algorithm") == MEGOLM and set(content) <= ENCRYPTION_KEYS and all(
        isinstance(content[key], int) for key in set(content) - {"algorithm"})


def relation_ok(relation):
    """The unencrypted relation beside a ciphertext: ids and fixed words only."""
    if not isinstance(relation, Mapping) or not set(relation) <= RELATION_KEYS:
        return False
    if ("rel_type" in relation) != ("event_id" in relation):
        return False
    if "rel_type" in relation and not (relation["rel_type"] in RELATIONS and matches(EVENT_ID, relation["event_id"])):
        return False
    if "m.in_reply_to" in relation:
        reply = relation["m.in_reply_to"]
        if not (isinstance(reply, Mapping) and set(reply) == {"event_id"} and matches(EVENT_ID, reply["event_id"])):
            return False
    return isinstance(relation.get("is_falling_back", False), bool)


def encrypted_ok(content):
    return (set(content) <= ENCRYPTED_KEYS
            and content.get("algorithm") == MEGOLM
            and matches(BASE64, content.get("ciphertext"))
            and all(matches(TOKEN, content[key]) for key in ("sender_key", "device_id", "session_id") if key in content)
            and ("m.relates_to" not in content or relation_ok(content["m.relates_to"])))


def reaction_ok(content):
    relation = content.get("m.relates_to")
    if set(content) != {"m.relates_to"} or not isinstance(relation, Mapping):
        return False
    key = relation.get("key")
    return (set(relation) == {"rel_type", "event_id", "key"} and relation["rel_type"] == "m.annotation"
            and matches(EVENT_ID, relation["event_id"])
            and isinstance(key, str) and 0 < len(key.encode()) <= 64 and not any(c.isspace() for c in key))


def event_ok(event):
    content = event.content
    if not event.is_state():
        if event.type == "m.room.encrypted":
            return encrypted_ok(content)
        if event.type == "m.reaction":
            return reaction_ok(content)
        # A redaction carries its target at most, never a reason.
        return (event.type == "m.room.redaction" and set(content) <= {"redacts"}
                and all(matches(EVENT_ID, value) for value in content.values()))
    if event.type == "m.room.encryption":
        return event.state_key == "" and encryption_ok(content)
    if event.type == "m.room.member":
        return content.get("reason") in (None, "") and content.get("avatar_url") in (None, "")
    return event.type in ROOM_STATE | SERVER_STATE


async def sender_is_persona(api, user_id):
    """Raises if the server cannot say, so that the caller refuses."""
    info = await api.get_userinfo_by_id(user_id)
    if info is None:
        raise LookupError("unknown sender")
    return info.user_type == PERSONA_TYPE


def persona_may_send(event, state_events, inviter):
    """A persona's only state events: leave, and join after the invitation of `inviter`."""
    if event.type != "m.room.member" or event.state_key != event.sender:
        return False
    membership = event.content.get("membership")
    if membership == "leave":
        return True
    before = state_events.get(("m.room.member", event.sender))
    if membership != "join" or before is None:
        return False
    was = before.content.get("membership")
    return was == "join" or (was == "invite" and before.sender == inviter)


def room_request_ok(config):
    """createRoom is checked before anything exists, so a refusal leaves no half room."""
    encrypted = False
    for state in config.get("initial_state", []):
        kind, content = state["type"], state["content"]
        if kind == "m.room.encryption":
            if state.get("state_key", "") != "" or not encryption_ok(content):
                return False
            encrypted = True
        elif kind not in ROOM_STATE:
            return False
    return encrypted


class HavenGuard:
    def __init__(self, config, api):
        self.api = api
        api.register_third_party_rules_callbacks(
            check_event_allowed=self.check_event_allowed, on_create_room=self.on_create_room)
        api.register_spam_checker_callbacks(check_media_file_for_spam=self.check_media)

    async def check_event_allowed(self, event, state_events):
        try:
            allowed = event_ok(event) is True
            # Only state events are restricted for personas, so a message costs no lookup.
            if allowed and event.is_state() and await sender_is_persona(self.api, event.sender):
                allowed = persona_may_send(event, state_events, f"@haven-admin:{self.api.server_name}")
            return allowed, None
        except Exception:  # fail closed, and keep the content out of the log
            return False, None

    async def on_create_room(self, requester, config, is_requester_admin):
        try:
            # Asked here too, so that a persona's request leaves nothing behind.
            allowed = (not await sender_is_persona(self.api, requester.user.to_string())
                       and room_request_ok(config))
        except Exception:
            allowed = False
        if not allowed:
            raise SynapseError(403, "Haven refuses this room: it must be encrypted and without pictures",
                               Codes.FORBIDDEN)

    async def check_media(self, file_wrapper, file_info):
        head = bytearray()

        def take(chunk):
            head.extend(chunk[:max(0, 16 - len(head))])

        try:
            await file_wrapper.write_chunks_to(take)
        except Exception:
            return Codes.FORBIDDEN
        if head.startswith(MAGIC) or head[4:8] == b"ftyp":
            return Codes.FORBIDDEN
        return NOT_SPAM
