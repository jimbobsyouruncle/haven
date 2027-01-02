#!/usr/bin/env python3
"""Erase a person from the private Matrix server, as root (#687, owner decision of 2027-01-02).

  plan NAME     what `erase NAME` would remove. Reads only.
  erase NAME    remove it, and return only once the server confirms it

NAME is the account recorded as the person's; the caller reads it from that record and never
matches a name. Every step can be repeated, so a run that was stopped is simply run again.

Rooms are found by history, not by who is in them now: a room closed when a persona moved is in
no membership list and has no current state. A room where nobody but the person (and persona or
service accounts) was ever a member is purged. In every other room their events are redacted,
and another person is made an admin before they leave where they were the only one.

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
KEEP = {'m.room.create', 'm.room.power_levels', 'm.room.join_rules', 'm.room.history_visibility',
        'm.room.encryption', 'm.room.guest_access', 'm.room.redaction'}
# What the server's own bulk redaction covers; every other event is redacted one by one.
BULK = {'m.room.message', 'm.room.encrypted', 'm.room.member'}
PAGES = 10000          # of 100 rooms or events: a bound, never a silent cut


def content_left(event, user):
    """Whether an event they sent still says something of theirs."""
    content, kind = event.get('content') or {}, event.get('type')
    if not content or kind in KEEP or (event.get('unsigned') or {}).get('redacted_because'):
        return False
    if kind == 'm.room.member':      # their own name and picture; an invitation carries the other's
        return event.get('state_key') == user and any(key in content for key in ('displayname', 'avatar_url'))
    return True


class Person(MA.Groups):
    def __init__(self, server, name):
        super().__init__(server)
        self.name = name

    def pages(self, path, key, token_in, token_out, **query):
        start = None
        for _ in range(PAGES):
            asked = dict(query, limit=100, **({token_in: start} if start is not None else {}))
            page = self.ask('GET', path + '?' + urlencode(asked))
            yield from page.get(key, [])
            start = page.get(token_out)
            if start is None or not page.get(key):
                return
        raise Refused('too_much_to_list')

    def events(self, room, wanted):
        return self.pages('/_synapse/admin/v1/rooms/%s/messages' % MA.segment(room), 'chunk', 'from', 'end',
                          dir='b', filter=json.dumps(wanted))

    def rooms(self):
        """(room, private, their events that still have content) for every room they were ever in."""
        user = self.server.user_id(self.name)
        bots = {self.server.user_id(name) for name in [MA.ADMIN, *self.profiles]}
        for entry in self.pages('/_synapse/admin/v1/rooms', 'rooms', 'from', 'next_batch'):
            room = entry['room_id']
            members = {}
            for event in self.events(room, {'types': ['m.room.member']}):
                members.setdefault(event.get('state_key'), set()).add(event.get('content', {}).get('membership'))
            if user not in members:
                continue
            private = not set(members) - bots - {user}
            theirs = [] if private else [event for event in self.events(room, {'senders': [user]})
                                         if content_left(event, user)]
            yield room, private, theirs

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
        private = [alone for _room, alone, _theirs in self.rooms()]
        return {'exists': True, 'private': private.count(True), 'shared': private.count(False),
                'files': self.uploads()}

    def keep_an_admin(self, room):
        """Where they are the only admin in a room with other people, another person becomes one."""
        info = self.room(room)
        user = self.server.user_id(self.name)
        if not info or info['members'].get(user) != 'join':
            return
        bots = {self.server.user_id(name) for name in [MA.ADMIN, *self.profiles]}
        others = sorted(member for member, how in info['members'].items()
                        if how == 'join' and member != user and member not in bots)
        if others and not info['admins'].intersection(others):
            self.ask('POST', '/_synapse/admin/v1/rooms/%s/make_room_admin' % MA.segment(room),
                     {'user_id': others[0]})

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

    def reachable(self, room):
        """Whether anybody is still in a room. Nobody can ever join one that everyone has left."""
        info = self.room(room)
        return bool(info) and 'join' in info['members'].values()

    def redact(self, room, events):
        """Names, topics, reactions and the like, which the server's task leaves: the service account
        joins on a member's authority, redacts them, and leaves."""
        me = self.server.user_id(MA.ADMIN)
        try:
            self.ask('POST', '/_synapse/admin/v1/rooms/%s/make_room_admin' % MA.segment(room), {'user_id': me})
            self.ask('POST', '/_matrix/client/v3/rooms/%s/join' % MA.segment(room), {})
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
        bulk, single, private = [], [], []
        for room, alone, theirs in self.rooms():
            if alone:
                private.append(room)
                continue
            self.keep_an_admin(room)
            if any(event['type'] in BULK for event in theirs):
                bulk.append(room)
            others = [event for event in theirs if event['type'] not in BULK]
            if others and self.reachable(room):
                single.append((room, others))
        if bulk and not found.get('deactivated'):
            self.redact_bulk(bulk)
        for room, events in single:
            self.redact(room, events)
        for room in private:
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
        for room, alone, theirs in self.rooms():
            if alone:
                raise Refused('room_left')
            # In a room that everyone has left only their messages can still be redacted.
            if theirs and (self.reachable(room) or any(
                    event['type'] in ('m.room.message', 'm.room.encrypted') for event in theirs)):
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
