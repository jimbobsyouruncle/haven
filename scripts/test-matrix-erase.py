#!/usr/bin/env python3
"""Offline tests for scripts/matrix-erase.py (#687), on a small stand-in for the server.

The stand-in behaves as Synapse v1.167.1 did when the tool was run against it: a room closed when
a persona moved has no current state and is in no membership list; the bulk redaction covers only
messages and memberships; nobody can join a room that everyone has left."""
import contextlib
import importlib.util
import json
import os
import re
import shutil
import tempfile
import unittest
from unittest import mock
from urllib.parse import parse_qs, unquote, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


T = load('matrix_admin_tests', 'test-matrix-admin.py')      # first: it sets the test environment
erase = load('matrix_erase', 'matrix-erase.py')
MA, W = erase.MA, T.W


def full(name):
    return '@%s:example.test' % name


ZED, PAL, BOT, ADMIN = full('zed'), full('pal'), full('helper'), full(MA.ADMIN)


class Server:
    """Rooms as {room: [events]}; membership and state are read from the events."""

    def __init__(self):
        self.users = {name: {'deactivated': False, 'locked': False} for name in ('zed', 'pal', MA.ADMIN)}
        self.rooms, self.closed, self.admins, self.media = {}, set(), {}, {'m1': ZED, 'm2': PAL}
        self.log, self.broken, self.count, self.powerless = [], set(), 0, set()
        self.joins_meanwhile = None      # (room, user) who joins while the redactions run

    # What the tool asks of matrix-admin's Server.
    def facts(self):
        return {'name': 'example.test', 'enabled': 'yes'}

    def user_id(self, name):
        return full(name)

    def ready(self):
        if 'off' in self.broken:
            raise MA.Refused('matrix_off')

    def setup(self):
        pass

    def token(self):
        return 'x'

    def sleep(self, _seconds):
        pass

    @contextlib.contextmanager
    def lock(self):
        yield

    # Building.
    def event(self, room, sender, kind, content, state_key=None):
        self.count += 1
        row = {'event_id': '$e%d' % self.count, 'sender': sender, 'type': kind, 'content': content}
        if state_key is not None:
            row['state_key'] = state_key
        self.rooms.setdefault(room, []).append(row)
        return row

    def room(self, room, *members, admin=ZED, closed=False):
        for member in members:
            self.event(room, member, 'm.room.member', {'membership': 'join', 'displayname': 'n'}, member)
        self.admins[room] = {admin}
        self.event(room, admin, 'm.room.power_levels', {'users': {admin: 100}}, '')
        if closed:
            self.closed.add(room)

    def member(self, room, user):
        found = None
        for row in self.rooms.get(room, ()):
            if row['type'] == 'm.room.member' and row['state_key'] == user:
                found = row['content']['membership']
        return found

    def present(self, room):
        return room not in self.closed and any(
            self.member(room, user) == 'join' for user in (ZED, PAL, BOT, ADMIN))

    def levels(self, room):
        found = [row for row in self.rooms[room] if row['type'] == 'm.room.power_levels']
        return dict(found[-1]['content']['users']) if found else {}

    def set_level(self, room, user, level):
        users = self.levels(room)
        if users.get(user) != level:
            self.event(room, self.admins and next(iter(self.admins[room])), 'm.room.power_levels',
                       {'users': dict(users, **{user: level})}, '')

    def redact(self, row):
        kept = {'membership': row['content']['membership']} if row['type'] == 'm.room.member' else {}
        row.update(content=kept, unsigned={'redacted_because': {}})

    def leave(self, room, user):
        self.event(room, user, 'm.room.member', {'membership': 'leave'}, user)

    def request(self, method, path, body=None, token=None):
        self.log.append((method, path.split('?')[0]))
        url = urlsplit(path)
        query = {key: values[0] for key, values in parse_qs(url.query).items()}
        parts = [unquote(part) for part in url.path.split('/') if part]
        if parts[-1] == 'rooms' and parts[2] == 'rooms' or url.path == '/_synapse/admin/v1/rooms':
            return 200, {'rooms': [{'room_id': room} for room in sorted(self.rooms)]}
        if parts[-1] == 'messages':
            room, wanted = parts[-2], json.loads(query['filter'])
            if 'history' in self.broken:
                return 200, {}
            chunk = [dict(row) for row in self.rooms.get(room, ())
                     if row['type'] in wanted.get('types', [row['type']])
                     and row['sender'] in wanted.get('senders', [row['sender']])]
            return 200, {'chunk': chunk[::-1]}      # newest first
        if parts[-1] == 'state':
            room = parts[-2]
            if not self.present(room):
                return (200, {'state': []}) if room in self.rooms else (404, {'errcode': 'M_NOT_FOUND'})
            users = {row['state_key'] for row in self.rooms[room] if row['type'] == 'm.room.member'}
            state = [{'type': 'm.room.member', 'state_key': user, 'sender': user,
                      'content': {'membership': self.member(room, user)}} for user in users]
            latest = {}
            for row in self.rooms[room]:
                if row['type'] in (*erase.RESTATED, 'm.room.power_levels'):
                    latest[row['type']] = row
            state += [dict(row) for row in latest.values()]
            return 200, {'state': state}
        if parts[-1] == 'make_room_admin':
            room, user = parts[-2], body['user_id']
            if not self.present(room) or room in self.powerless:
                return 400, {'errcode': 'M_UNKNOWN', 'error': 'No local admin user in room'}
            self.admins.setdefault(room, set()).add(user)
            self.set_level(room, user, 100)
            if user == ADMIN and self.member(room, ADMIN) != 'join':       # the server invites it in the name of a member with the right to
                sender = ZED if self.member(room, ZED) == 'join' else PAL
                self.event(room, sender, 'm.room.member', {'membership': 'invite', 'displayname': 'a'}, ADMIN)
            return 200, {}
        if parts[-1] == 'join':
            self.event(parts[-2], ADMIN, 'm.room.member', {'membership': 'join'}, ADMIN)
            return 200, {}
        if parts[-1] == 'leave':
            self.leave(parts[-2], ADMIN)
            return 200, {}
        if len(parts) > 2 and parts[-2] == 'state':
            self.event(parts[-3], ADMIN, parts[-1], body, '')
            if parts[-1] == 'm.room.power_levels':
                self.admins[parts[-3]] = {user for user, level in body['users'].items() if level >= 100}
            return 200, {}
        if len(parts) > 3 and parts[-3] == 'redact':
            for row in self.rooms[parts[-4]]:
                if row['event_id'] == parts[-2] and 'redaction' not in self.broken:
                    self.redact(row)
            return 200, {}
        if parts[-1] == 'delete_status' or 'delete_status' in parts:
            if parts[-2] == 'delete_status' and parts[-1].startswith('task'):
                return 200, {'status': 'complete'}
            return 404, {'errcode': 'M_NOT_FOUND'}
        if method == 'DELETE' and parts[-2] == 'rooms':
            del self.rooms[parts[-1]]
            return 200, {'delete_id': 'task' + str(len(self.log))}
        if parts[-1] == 'override_ratelimit':
            return 200, {}
        if 'redact_status' in parts:
            return 200, {'status': 'complete', 'failed_redactions': {'$x': 'no'} if 'bulk' in self.broken else {}}
        user = next((part for part in parts if part.startswith('@')), None)
        name = user[1:].split(':')[0] if user else None
        if parts[-1] == 'redact':
            for room in body['rooms']:
                for row in self.rooms[room]:
                    if row['sender'] == user and row['type'] in erase.BULK and 'bulk' not in self.broken:
                        self.redact(row)
            if self.joins_meanwhile:
                room, who = self.joins_meanwhile
                self.event(room, who, 'm.room.member', {'membership': 'join'}, who)
                self.joins_meanwhile = None
            return 200, {'redact_id': 'r1'}
        if parts[-1] == 'memberships':
            return 200, {'memberships': {}}
        if parts[-1] == 'joined_rooms':
            return 200, {'joined_rooms': [room for room in self.rooms
                                          if room not in self.closed and self.member(room, user) == 'join']}
        if parts[-1] == 'media':
            mine = [key for key, owner in self.media.items() if owner == user]
            if method == 'DELETE':
                for key in mine:
                    del self.media[key]
            return 200, {'total': len(mine)}
        if parts[-1] == 'devices':
            return 200, {'devices': []}
        if 'deactivate' in parts:
            self.users[name]['deactivated'] = True
            for room in list(self.rooms):
                if room not in self.closed and self.member(room, user) in ('join', 'invite'):
                    self.leave(room, user)
            return 200, {}
        if parts[-2] == 'users':
            if name not in self.users:
                return 404, {'errcode': 'M_NOT_FOUND'}
            if method == 'PUT':
                self.users[name].update(body)
            return 200, dict(self.users[name])
        raise AssertionError((method, path))

    def call(self, method, path, body=None):
        return self.request(method, path, body, 'x')


class Base(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state)
        self.server, self.owner = Server(), 'pal'
        for target, name, value in ((MA, 'profile_accounts', lambda: {'helper': {'persona': 'p', 'profile': 'd'}}),
                                    (MA.Accounts, 'owner', lambda _self: self.owner)):
            before = getattr(target, name)
            setattr(target, name, value)
            self.addCleanup(setattr, target, name, before)
        server = self.server
        server.room('!alone', ZED)
        server.room('!mine', ZED, BOT)
        server.room('!moved', BOT, ZED, closed=True)        # a persona moved away from them
        server.room('!ours', ZED, PAL, BOT)
        server.room('!past', PAL, ZED, admin=PAL)
        server.leave('!past', ZED)
        server.room('!theirs', PAL, admin=PAL)
        for room in ('!mine', '!moved', '!ours', '!past'):
            server.event(room, ZED, 'm.room.message', {'body': 'secret'})
        server.event('!ours', ZED, 'm.room.name', {'name': 'secret'}, '')
        server.event('!ours', ZED, 'm.reaction', {'m.relates_to': {'key': 'secret'}})
        server.event('!past', ZED, 'm.reaction', {'m.relates_to': {'key': 'secret'}})
        server.room('!dead', PAL, ZED)                      # everybody has left this one
        server.event('!dead', ZED, 'm.room.message', {'body': 'secret'})
        server.leave('!dead', PAL)
        server.leave('!dead', ZED)
        server.event('!ours', ZED, 'm.room.member', {'membership': 'invite', 'displayname': 'pal'}, PAL)
        server.event('!ours', PAL, 'm.room.member', {'membership': 'join'}, PAL)
        server.event('!ours', PAL, 'm.room.message', {'body': 'kept'})

    def run_tool(self, command, name='zed'):
        return erase.run([command, name], self.server)

    def theirs(self):
        # Not the invitations the tool's own admin step makes: they are made after their name is cleared.
        return [row for rows in self.server.rooms.values() for row in rows
                if erase.content_left(row, ZED) and row.get('state_key') != ADMIN]

    def name_of(self, room):
        return [(row['sender'], row['content']) for row in self.server.rooms[room] if row['type'] == 'm.room.name'][-1]


class Erase(Base):
    def test_the_plan_counts_and_changes_nothing(self):
        self.assertEqual(self.run_tool('plan'), {'exists': True, 'private': 4, 'shared': 2, 'files': 1})
        self.assertEqual({method for method, _ in self.server.log}, {'GET'})
        self.assertEqual(self.run_tool('plan', 'nobody'), {'exists': False, 'private': 0, 'shared': 0, 'files': 0})

    def test_everything_of_theirs_goes_and_what_others_wrote_stays(self):
        self.assertEqual(self.run_tool('erase'), {'erased': True})
        self.assertEqual(sorted(self.server.rooms), ['!ours', '!past', '!theirs'])      # the moved one too
        self.assertEqual(self.theirs(), [])
        self.assertIn('kept', json.dumps(self.server.rooms))
        self.assertEqual(self.server.media, {'m2': PAL})
        self.assertTrue(self.server.users['zed']['deactivated'])
        self.assertEqual(self.name_of('!ours'), (ADMIN, {'name': 'secret'}))        # the others keep the name
        self.assertIn(PAL, self.server.admins['!ours'])             # not left without an admin
        self.assertNotIn('!past', [room for room, users in self.server.admins.items() if ZED in users])
        for room in self.server.rooms:
            self.assertNotEqual(self.server.member(room, ADMIN), 'join')
        self.assertEqual(self.run_tool('erase'), {'erased': True})      # again is harmless

    def test_they_are_locked_before_anything_is_erased(self):
        self.run_tool('erase')
        changes = [(method, path) for method, path in self.server.log
                   if method != 'GET' and not path.endswith('override_ratelimit')]
        self.assertEqual(changes[0][0], 'PUT')
        self.assertIn('/_synapse/admin/v2/users/', changes[0][1])
        self.assertTrue(self.server.users['zed']['locked'])

    def test_unconfirmed_redaction_stops_before_the_account_and_can_be_finished(self):
        for broken, error in (('bulk', 'redaction_failed'), ('redaction', 'content_left')):
            with self.subTest(broken=broken):
                self.setUp()
                self.server.broken.add(broken)
                with self.assertRaisesRegex(MA.Refused, error):
                    self.run_tool('erase')
                if broken == 'bulk':
                    self.assertFalse(self.server.users['zed']['deactivated'])
                    self.assertIn('!mine', self.server.rooms)
                self.assertTrue(self.server.users['zed']['locked'])
                self.server.broken.clear()
                self.assertEqual(self.run_tool('erase'), {'erased': True})
                self.assertEqual(self.theirs(), [])

    def test_their_name_and_picture_go_from_memberships_others_wrote_too(self):
        row = self.server.event('!ours', PAL, 'm.room.member', {'membership': 'invite', 'displayname': 'zed'}, ZED)
        self.run_tool('erase')
        self.assertEqual(row['content'], {'membership': 'invite'})
        self.assertNotIn('"displayname": "n"', json.dumps([
            event for rows in self.server.rooms.values() for event in rows if event.get('state_key') == ZED]))

    def test_invitations_they_sent_are_redacted_for_the_copy_of_their_name_they_carry(self):
        row = self.server.event('!ours', ZED, 'm.room.member', {'membership': 'invite', 'displayname': 'pal'}, PAL)
        self.server.event('!ours', PAL, 'm.room.member', {'membership': 'join'}, PAL)
        self.run_tool('erase')
        self.assertEqual(row['content'], {'membership': 'invite'})

    def test_a_room_with_only_personas_or_service_accounts_left_is_purged(self):
        self.server.room('!bots', BOT, ADMIN, PAL, ZED)
        self.server.leave('!bots', PAL)
        self.run_tool('erase')
        self.assertNotIn('!bots', self.server.rooms)
        self.assertNotIn('!dead', self.server.rooms)
        self.assertIn('!past', self.server.rooms)       # pal is still there

    def test_an_unreadable_history_purges_nothing(self):
        before = sorted(self.server.rooms)
        self.server.broken.add('history')
        with self.assertRaises(KeyError):
            self.run_tool('erase')
        self.assertEqual(sorted(self.server.rooms), before)
        self.assertFalse(self.server.users['zed']['deactivated'])

    def test_where_nobody_may_let_the_service_account_in_only_messages_go(self):
        self.server.powerless.add('!ours')
        self.assertEqual(self.run_tool('erase'), {'erased': True})
        self.assertEqual({row['type'] for row in self.theirs()}, {'m.room.name', 'm.reaction', 'm.room.member'})

    def test_the_owner_of_haven_a_persona_and_a_server_that_is_off_are_refused(self):
        for name, error in (('pal', 'owner_account'), ('helper', 'persona_account'), (MA.ADMIN, 'persona_account')):
            with self.assertRaisesRegex(MA.Refused, error):
                self.run_tool('erase', name)
        self.server.broken.add('off')
        with self.assertRaisesRegex(MA.Refused, 'matrix_off'):
            self.run_tool('erase')
        self.assertEqual([entry for entry in self.server.log if entry[0] != 'GET'], [])

    def test_a_room_somebody_joined_during_the_redactions_is_kept_and_cleaned(self):
        self.server.joins_meanwhile = ('!mine', PAL)
        self.assertEqual(self.run_tool('erase'), {'erased': True})
        self.assertIn('!mine', self.server.rooms)
        self.assertEqual(self.theirs(), [])
        self.assertNotIn(('DELETE', '/_synapse/admin/v2/rooms/%21mine'), self.server.log)

    def test_the_service_account_stays_where_it_was_and_keeps_only_the_power_it_had(self):
        self.server.room('!persona', ADMIN, ZED, BOT, PAL, admin=ADMIN)       # tidy() keeps it here
        self.server.event('!persona', ZED, 'm.reaction', {'m.relates_to': {'key': 'secret'}})
        self.run_tool('erase')
        self.assertEqual(self.server.member('!persona', ADMIN), 'join')
        self.assertEqual(self.server.levels('!persona'), {ADMIN: 100})
        self.assertEqual(self.theirs(), [])
        for room in ('!ours', '!past'):
            self.assertNotEqual(self.server.member(room, ADMIN), 'join')
            self.assertNotIn(ADMIN, self.server.levels(room), room)

    def test_an_account_deactivated_before_is_still_erased(self):
        self.server.users['zed']['deactivated'] = True
        for room in list(self.server.rooms):
            if room not in self.server.closed and self.server.member(room, ZED) == 'join':
                self.server.leave(room, ZED)
        self.assertEqual(self.run_tool('erase'), {'erased': True})
        self.assertEqual(self.theirs(), [])
        self.assertIn(('POST', '/_synapse/admin/v1/deactivate/%40zed%3Aexample.test'), self.server.log)

    def test_the_user_tool_runs_this_tool_as_it_is(self):
        tool = load('haven_users_tool', 'haven-users.py')
        real = tool.O._load_module

        def loaded(name, file):      # the real module, with only the server and its records stood in
            module = real(name, file)
            module.MA.Server = lambda: self.server
            module.MA.profile_accounts = MA.profile_accounts
            module.MA.Accounts.owner = MA.Accounts.owner
            return module

        users = tool.Users(None, None)
        with mock.patch.object(tool.O, '_load_module', loaded):
            self.assertEqual(users._erasure('plan', 'zed', [])['private'], 4)
            users._erasure('erase', 'zed', [])
            with self.assertRaisesRegex(tool.Refused, 'account_taken'):
                users._erasure('plan', 'pal', [])
        self.assertTrue(self.server.users['zed']['deactivated'])

    def test_a_name_shown_with_the_membership_before_goes_too(self):
        # Seen on v1.167.1: an account deactivated earlier still showed its name beside its leave.
        self.server.leave('!ours', ZED)
        row = self.server.rooms['!ours'][-1]
        row['unsigned'] = {'prev_content': {'membership': 'join', 'displayname': 'zed'}}
        self.run_tool('erase')
        self.assertNotIn('prev_content', row['unsigned'])

    def test_their_other_accounts_are_not_another_person_in_a_room(self):
        self.server.users['zed-old'] = {'deactivated': False, 'locked': False}
        self.server.room('!selves', ZED, full('zed-old'))
        self.assertEqual(erase.run(['erase', 'zed', 'zed-old'], self.server), {'erased': True})
        self.assertNotIn('!selves', self.server.rooms)


if __name__ == '__main__':
    unittest.main()
