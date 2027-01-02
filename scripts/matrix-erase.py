#!/usr/bin/env python3
"""Erase a person from the private Matrix server, as root (#687, owner decision of 2027-01-02).

  plan NAME     what `erase NAME` would remove. Reads only.
  erase NAME    remove it, and return only once the server confirms it

NAME is the account recorded as the person's; the caller reads it from that record and never
matches a name. Every step can be repeated, so a run that was stopped is simply run again.

Rooms are found by history, not by who is in them now: a room closed when a persona moved is in
no membership list and has no current state. A room that no other person is in (persona and service
accounts are not persons) is purged, once every room's membership has been read. In every room that
stays, what they sent and their name and picture are redacted; a name or topic of the room that was
theirs is first set again by the service account, so that the others keep it; and another person is
made an admin where they were the only one.

Prints one JSON line: {"ok": true, ...} or {"ok": false, "error": CODE}.
"""
import contextlib
import importlib.util
import itertools
import json
import os
import sys
from urllib.parse import urlencode

spec = importlib.util.spec_from_file_location(
    'haven_matrix_admin', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'matrix-admin.py'))
MA = importlib.util.module_from_spec(spec)
spec.loader.exec_module(MA)
Refused = MA.Refused

# What a room is made of: redacting these would change how it behaves for everybody else.
KEEP = {'m.room.create', 'm.room.member', 'm.room.power_levels', 'm.room.join_rules',
        'm.room.history_visibility', 'm.room.encryption', 'm.room.guest_access', 'm.room.redaction'}
BULK = {'m.room.message', 'm.room.encrypted'}      # the server's own task covers these
RESTATED = ('m.room.name', 'm.room.topic')
PAGES = 10000          # of 100 rooms or events: a bound, never a silent cut


def sent_invitation(event, user):
    return (event.get('type') == 'm.room.member' and event.get('state_key') != user
            and event.get('sender') == user)


def content_left(event, user):
    """Whether an event still says something of theirs: what they sent, or their name and picture in
    a membership, whoever wrote it."""
    content, kind = event.get('content') or {}, event.get('type')
    if not content or 'redacted_because' in (event.get('unsigned') or {}):
        return False
    if kind == 'm.room.member':
        if event.get('state_key') == user:
            return any(content.get(key) for key in ('displayname', 'avatar_url'))
        # An invitation they sent carries a copy of their own membership, name and all, beside it.
        return event.get('sender') == user and content.get('membership') == 'invite'
    return event.get('sender') == user and kind not in KEEP


class Person(MA.Groups):
    def __init__(self, server, name):
        super().__init__(server)
        self.name, self.no_admin, self.invitations = name, set(), set()

    def pages(self, path, key, token_in, token_out, **query):
        """Every row. An answer without its list is an error, never an empty one."""
        start = None
        for _ in range(PAGES):
            asked = dict(query, limit=100, **({token_in: start} if start is not None else {}))
            page = self.ask('GET', path + '?' + urlencode(asked))
            yield from page[key]
            following = page.get(token_out)
            if following is None or following == start:
                return
            start = following
        raise Refused('too_much_to_list')

    def events(self, room, wanted):
        return self.pages('/_synapse/admin/v1/rooms/%s/messages' % MA.segment(room), 'chunk', 'from', 'end',
                          dir='b', filter=json.dumps(wanted))

    def state(self, room):
        return self.ask('GET', '/_synapse/admin/v1/rooms/%s/state' % MA.segment(room))['state']

    def persons(self, members):
        bots = {self.server.user_id(name) for name in [MA.ADMIN, *self.profiles]}
        return sorted(set(members) - bots - {self.server.user_id(self.name)})

    def rooms(self):
        """(room, gone, what is theirs in it) for every room they were ever in. `gone`: no other
        person is in it, by its history and by its current state alike."""
        user = self.server.user_id(self.name)
        for entry in self.pages('/_synapse/admin/v1/rooms', 'rooms', 'from', 'next_batch'):
            room = entry['room_id']
            history = list(self.events(room, {'types': ['m.room.member']}))      # newest first
            latest = {}
            for event in history:
                latest.setdefault(event['state_key'], event['content'].get('membership'))
            if user not in latest:
                continue
            joined = {who for who, how in latest.items() if how == 'join'}
            joined |= {event['state_key'] for event in self.state(room)
                       if event['type'] == 'm.room.member' and event['content'].get('membership') == 'join'}
            if not self.persons(joined):
                yield room, True, []
                continue
            sent = self.events(room, {'senders': [user]})
            theirs = {event['event_id']: event for event in [*history, *sent] if content_left(event, user)}
            yield room, False, list(theirs.values())

    def uploads(self):
        return self.ask('GET', self.path('/_synapse/admin/v1/users/', self.name) + '/media?limit=1').get('total', 0)

    def joined(self):
        return self.ask('GET', self.path('/_synapse/admin/v1/users/', self.name) + '/joined_rooms')['joined_rooms']

    def account(self):
        """Their account, or None. Never a persona's, the service account's or the marked owner's."""
        if self.name == MA.ADMIN or self.name in self.profiles:
            raise Refused('persona_account')
        found = self.find(self.name)
        if found is not None and self.name == self.owner():
            raise Refused('owner_account')
        return found

    def plan(self):
        if self.account() is None:
            return {'exists': False, 'private': 0, 'shared': 0, 'files': 0}
        gone = [alone for _room, alone, _theirs in self.rooms()]
        return {'exists': True, 'private': gone.count(True), 'shared': gone.count(False),
                'files': self.uploads()}

    def keep_an_admin(self, room):
        """Where they are the only admin in a room that stays, another person becomes one."""
        info = self.room(room)
        user = self.server.user_id(self.name)
        if not info or info['members'].get(user) != 'join':
            return
        others = self.persons(member for member, how in info['members'].items() if how == 'join')
        if others and not info['admins'].intersection(others):
            self.make_admin(room, others[0])

    def make_admin(self, room, user):
        """Whether it was done. Not where nobody in the room has the right to: then it stays as it is."""
        status, _ = self.server.call('POST', '/_synapse/admin/v1/rooms/%s/make_room_admin' % MA.segment(room),
                                     {'user_id': user})
        if status == 400:
            self.no_admin.add(room)
        elif status != 200:
            raise Refused('server_error')
        return status == 200

    def redact_bulk(self, rooms):
        """Their messages and profile in these rooms, by the server's own task, as them."""
        task = self.ask('POST', self.path('/_synapse/admin/v1/user/', self.name) + '/redact', {'rooms': rooms})
        for _ in range(1800):
            state = self.ask('GET', '/_synapse/admin/v1/user/redact_status/' + MA.segment(task['redact_id']))
            if state.get('status') == 'complete' and not state.get('failed_redactions'):
                return
            if state.get('status') in ('complete', 'failed'):
                raise Refused('redaction_failed')
            self.server.sleep(2)
        raise Refused('redaction_unfinished')

    def restate(self, room):
        """A name or topic of the room that was theirs is set again as it is, by the service account,
        before theirs is redacted: the others keep it, and an interrupted run loses nothing."""
        user = self.server.user_id(self.name)
        for event in self.state(room):
            if event['type'] in RESTATED and event['sender'] == user and event['content']:
                self.ask('PUT', '/_matrix/client/v3/rooms/%s/state/%s' % (MA.segment(room), event['type']),
                         event['content'])

    def redact(self, room, events):
        """What the server's task leaves: the service account joins on a member's authority, redacts
        it, and leaves. A room with nobody left who may let it in is noted."""
        if not self.make_admin(room, self.server.user_id(MA.ADMIN)):
            return
        try:
            self.ask('POST', '/_matrix/client/v3/rooms/%s/join' % MA.segment(room), {})
            self.restate(room)
            for event in events:
                self.ask('PUT', '/_matrix/client/v3/rooms/%s/redact/%s/haven-erase-%s' % (
                    MA.segment(room), MA.segment(event['event_id']), MA.segment(event['event_id'])), {})
        finally:
            self.leave(room)

    def erase(self):
        found = self.account()
        if found is None:
            return
        self.prepare()
        user_v1 = self.path('/_synapse/admin/v1/users/', self.name)
        if not found.get('deactivated'):
            # Before anything is erased: nobody can sign in, on any device, from here on.
            self.ask('PUT', self.path('/_synapse/admin/v2/users/', self.name), {'locked': True})
        if not found.get('deactivated'):
            # First, so that no new membership carries the name or the picture.
            self.ask('PUT', self.path('/_synapse/admin/v2/users/', self.name),
                     {'displayname': '', 'avatar_url': ''})
        found_rooms = list(self.rooms())      # all membership is read before anything is purged
        # Letting the service account in, below, invites it in their name; their own membership carries
        # no name by now, so only the invitations that were there at the start have to be redacted.
        user = self.server.user_id(self.name)
        self.invitations = {event['event_id'] for _room, _gone, theirs in found_rooms
                            for event in theirs if sent_invitation(event, user)}
        bulk = [room for room, _gone, theirs in found_rooms if any(e['type'] in BULK for e in theirs)]
        for room, gone, _theirs in found_rooms:
            if not gone:
                self.keep_an_admin(room)
        if bulk and not found.get('deactivated'):
            self.redact_bulk(bulk)
        for room, _gone, theirs in found_rooms:
            others = [event for event in theirs if event['type'] not in BULK]
            if others:
                self.redact(room, others)
        for room, gone, _theirs in found_rooms:
            if gone:
                self.purge(room, block=True)
        for _ in range(PAGES):
            if not self.ask('DELETE', user_v1 + '/media?limit=100').get('total'):
                break
        if not found.get('deactivated'):
            self.ask('POST', self.path('/_synapse/admin/v1/deactivate/', self.name), {'erase': True})
        self.confirm()

    def confirm(self):
        """From the server's answers, before anybody is told it is gone. Deactivation leaves rooms
        in the background, so that one is waited for."""
        if not (self.find(self.name) or {}).get('deactivated'):
            raise Refused('still_active')
        if self.device_rows(self.name):
            raise Refused('devices_left')
        if self.uploads() != 0:
            raise Refused('uploads_left')
        for _ in range(150):
            if not self.joined():
                break
            self.server.sleep(2)
        else:
            raise Refused('rooms_not_left')
        user = self.server.user_id(self.name)
        for room, gone, theirs in self.rooms():
            theirs = [event for event in theirs
                      if not sent_invitation(event, user) or event['event_id'] in self.invitations]
            if gone:
                raise Refused('room_left')
            # Where nobody may let the service account in, only their messages could be redacted.
            if theirs and (room not in self.no_admin or any(event['type'] in BULK for event in theirs)):
                raise Refused('content_left')


def run(argv, server):
    if len(argv) != 2 or argv[0] not in ('plan', 'erase'):
        raise Refused('usage')
    command, name = argv
    if not MA.NAME.fullmatch(name):
        raise Refused('bad_name')
    server.ready()
    with server.lock():
        person = Person(server, name)
        if command == 'plan':
            server.token()
            return person.plan()
        person.erase()
        return {'erased': True}


def main(argv=None, server=None):
    try:
        if os.geteuid() != 0 and not MA.TEST:
            raise Refused('not_root')
        result, code = dict(run(sys.argv[1:] if argv is None else argv, server or MA.Server()), ok=True), 0
    except Refused as error:
        result, code = {'ok': False, 'error': str(error)}, 1
    except MA.HS.Refusal:
        result, code = {'ok': False, 'error': 'store_unavailable'}, 1
    except Exception:  # noqa: BLE001 - never a traceback with what the server said
        result, code = {'ok': False, 'error': 'internal'}, 1
    with contextlib.suppress(BrokenPipeError):
        print(json.dumps(result))
    return code


if __name__ == '__main__':
    sys.exit(main())
