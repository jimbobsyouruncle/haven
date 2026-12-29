#!/usr/bin/env python3
"""Offline tests for scripts/matrix-admin.py (#645): a stub server behind the real client code. No root or Docker."""
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
from urllib.parse import unquote, urlsplit

FSTAT = os.fstat
W = os.path.realpath(tempfile.mkdtemp())
os.environ.update(HAVEN_MATRIX_TEST='1', HAVEN_MATRIX_STATE=W + '/state',
                  HAVEN_PERSONA_ENCRYPTION_TEST='1', HAVEN_PERSONA_DECLARATIONS=W + '/personas')
HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('matrix_admin', os.path.join(HERE, 'matrix-admin.py'))
ma = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ma)

TYPED = 'correct horse battery staple'
TOKEN = 'syt_stub_token'
ME, ALICE, BOB = ('@%s:example.test' % name for name in ('haven-admin', 'alice', 'bob'))


def write(path, text):
    with open(path, 'w') as handle:
        handle.write(text)
    os.chmod(path, 0o600)


def writable_by_others(fd):
    info = list(FSTAT(fd))
    info[0] |= 0o022
    return os.stat_result(info)


class Killed(BaseException):
    pass


class Stub:
    """matrix-server.sh and the admin API, as subprocess.run sees them."""

    def __init__(self):
        self.users, self.argv, self.ran, self.changes = {}, [], [], []
        self.facts = {'enabled': 'yes', 'name': 'example.test', 'directory': 'encrypted', 'data': W + '/data/matrix-server',
                      'health': 'healthy', 'registration': 'closed'}
        self.down = self.register_dies = self.deploying = False
        self.rooms, self.tasks, self.devices = {}, {}, {}
        self.requests, self.die_after, self.purge, self.made = 0, None, 'complete', 0

    def __call__(self, argv, **kwargs):
        self.argv.append(argv)
        done = lambda code=0, out='', err='': subprocess.CompletedProcess(argv, code, out, err)
        if argv[0] == 'bash':
            command = argv[2]
            self.ran.append(command)
            if command == 'facts':
                return done(out=''.join('%s=%s\n' % row for row in self.facts.items()))
            if command == 'start':
                self.facts['registration'] = 'closed'
            if command == 'register-admin':
                if self.deploying:
                    return done(1, err='matrix-server: a deploy is running.')
                if 'haven-admin' in self.users:
                    return done(1, err='refused: M_USER_IN_USE')
                self.users['haven-admin'] = {'password': kwargs['input'].rstrip('\n'), 'admin': True}
                if self.register_dies:      # killed after the account was made
                    self.facts['registration'] = 'open'
                    raise subprocess.TimeoutExpired(argv, 1)
            return done()
        if self.down:
            return done(1, err='failed: URLError')
        ask = json.loads(kwargs['input'])
        self.requests += 1
        if self.die_after is not None and self.requests > self.die_after:
            raise Killed      # a killed process sends nothing more, not even from a `finally`
        status, body = self.api(ask['method'], unquote(urlsplit(ask['path']).path), ask['body'], ask['token'])
        if self.requests == self.die_after:
            raise Killed
        return done(out=json.dumps({'status': status, 'body': body}))

    def room_api(self, method, path, body):
        """Just enough of rooms, with the membership rules that matter here."""
        if path.endswith('/memberships'):
            return 200, {'memberships': {r: room['members'][ME] for r, room in self.rooms.items()
                                         if ME in room['members']}}
        if path == '/_matrix/client/v3/createRoom':
            self.made += 1
            room = '!r%d:example.test' % self.made
            self.rooms[room] = {'name': body['name'], 'mark': body['creation_content'], 'creator': ME,
                                'members': dict({user: 'invite' for user in body['invite']}, **{ME: 'join'}),
                                'admins': dict(body['power_level_content_override']['users']), 'request': body}
            return 200, {'room_id': room}
        if path == '/_synapse/admin/v1/rooms':
            return 200, {'rooms': [{'room_id': r} for r in self.rooms]}
        if '/delete_status' in path:
            if path.startswith('/_synapse/admin/v2/rooms/delete_status/'):
                room = path.rsplit('/', 1)[1][2:]
                if self.tasks[room] == 'complete':
                    self.rooms.pop(room, None)
                return 200, {'status': self.tasks[room]}
            room = path.split('/')[-2]
            found = self.tasks.get(room)
            return (200, {'results': [{'delete_id': 'd-' + room, 'status': found}]}) if found else (404, {})
        if method == 'DELETE':
            room = path.rsplit('/', 1)[1]
            self.tasks[room] = self.purge.pop(0) if isinstance(self.purge, list) else self.purge
            return 200, {'delete_id': 'd-' + room}
        match = re.fullmatch(r'.*/(![^/]+)/(state|make_room_admin|join|leave|kick)|.*/(join)/(![^/]+)', path)
        room, what = (match[1], match[2]) if match[1] else (match[4], 'admin_join')
        if room not in self.rooms:
            return 404, {'errcode': 'M_NOT_FOUND'}
        members = self.rooms[room]['members']
        inside = members.get(ME) == 'join'
        if what == 'state':
            state = [{'type': 'm.room.create', 'sender': self.rooms[room]['creator'], 'content': self.rooms[room]['mark']},
                     {'type': 'm.room.name', 'content': {'name': self.rooms[room]['name']}},
                     {'type': 'm.room.encryption', 'content': {}},
                     {'type': 'm.room.power_levels', 'content': {'users': self.rooms[room]['admins']}}]
            state += [{'type': 'm.room.member', 'state_key': user, 'sender': ME, 'content': {'membership': how}}
                      for user, how in members.items()]
            return 200, {'state': state}
        if what == 'make_room_admin':
            members[ME] = 'invite'
        elif what == 'join' and members.get(ME) == 'invite':
            members[ME] = 'join'
        elif what == 'leave' and members.get(ME) in ('join', 'invite'):
            members[ME] = 'leave'
        elif what == 'admin_join' and inside:
            members[body['user_id']] = 'join'
        elif what == 'kick' and inside:
            members[body['user_id']] = 'leave'
        else:
            return 403, {'errcode': 'M_FORBIDDEN'}
        return 200, {}

    def api(self, method, path, body, token):
        if path == '/_matrix/client/versions':
            return 200, {}
        if path == '/_synapse/admin/v1/server_version':
            return 200, {'server_version': '1.167.1'}
        if path == '/_matrix/client/v3/login':
            user = self.users.get(body['identifier']['user'])
            if user and user['password'] == body['password']:
                return 200, {'access_token': TOKEN}
            return 403, {'errcode': 'M_FORBIDDEN'}
        if token != TOKEN:
            return 401, {'errcode': 'M_UNKNOWN_TOKEN'}
        if path == '/_matrix/client/v3/account/whoami':
            return 200, {}
        if path.endswith('/override_ratelimit'):
            return 200, {}
        if path.endswith(('/memberships', '/createRoom')) or '/rooms' in path or '/join' in path:
            return self.room_api(method, path, body)
        if path.endswith('/devices'):
            name = path.split('/')[-2][1:].split(':')[0]
            return 200, {'devices': list(self.devices.get(name, {}).values())}
        if path.endswith('/delete_devices'):
            name = path.split('/')[-2][1:].split(':')[0]
            for device in body['devices']:
                del self.devices[name][device]
            return 200, {}
        if path == '/_synapse/admin/v2/users':
            return 200, {'users': [dict(user, name='@%s:example.test' % name) for name, user in self.users.items()]}
        kind, name = re.fullmatch(r'/_synapse/admin/v[12]/(users|reset_password|deactivate)/(.+)', path).groups()
        name = unquote(name)[1:].split(':')[0]
        if method != 'GET':
            self.changes.append((method, kind, name, body))
        if method == 'PUT':
            new = name not in self.users
            self.users.setdefault(name, {}).update(body)
            return (201 if new else 200), {}
        if name not in self.users:
            return 404, {'errcode': 'M_NOT_FOUND'}
        if kind == 'reset_password':
            self.users[name]['password'] = body['new_password']
        if kind == 'deactivate':
            self.users[name]['deactivated'] = True
        return 200, dict(self.users[name])


class Store(dict):
    def get(self, kind, name):
        return dict(self[kind, name]) if (kind, name) in self else None

    def put(self, kind, name, data):
        self[kind, name] = dict(data)


class Base(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(W)
        for folder in (W, W + '/state', W + '/personas', W + '/data', W + '/data/matrix-server',
                       W + '/data/matrix-server/synapse', W + '/data/matrix-server/synapse/media'):
            os.mkdir(folder, 0o700)
        write(W + '/personas/research.env', '')
        write(W + '/data/.persona-identities', 'research:901:901\narchived:902:902\n')
        self.stub, self.store, self.printed = Stub(), Store(), []

    def run_tool(self, *argv, stdin=''):
        server = ma.Server(store=self.store, run=self.stub, sleep=lambda _: None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = ma.main(list(argv), server=server, stdin=io.StringIO(stdin))
        self.printed.append(out.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(code, 0 if result['ok'] else 1)
        return result

    def error(self, *argv, **kwargs):
        return self.run_tool(*argv, **kwargs).get('error')

    def profiles(self, accounts):
        write(W + '/state/profiles.json', json.dumps({'version': 1, 'accounts': accounts}))


class Credential(Base):
    def set_up(self):
        server = ma.Server(store=self.store, run=self.stub, sleep=lambda _: None)
        server.setup()

    def test_a_read_never_sets_up(self):
        self.assertEqual(self.error('accounts'), 'not_set_up')
        self.stub.facts['registration'] = 'open'
        self.assertEqual(self.error('accounts'), 'not_set_up')
        self.assertEqual((self.stub.ran, self.store, self.stub.users), (['facts', 'facts'], {}, {}))
        self.stub.down = True
        self.assertEqual(self.error('accounts'), 'not_answering')

    def test_refused_names_restart_nothing(self):
        for argv in (('account-add', 'research'), ('account-remove', 'bob', '--confirm', 'b'),
                     ('password-reset', 'haven-admin')):
            self.assertFalse(self.run_tool(*argv)['ok'])
        self.assertEqual((set(self.stub.ran), self.store), ({'facts'}, {}))

    def test_a_read_renews_with_the_stored_password(self):
        self.set_up()
        del self.store['service', 'matrix-admin']['value']
        self.stub.ran.clear()
        self.assertTrue(self.run_tool('accounts')['ok'])
        self.assertEqual((self.stub.ran, self.store['service', 'matrix-admin']['value']), (['facts'], TOKEN))

    def test_made_once_and_reused(self):
        self.assertTrue(self.run_tool('account-add', 'bob')['ok'])
        self.assertTrue(self.run_tool('accounts')['ok'])
        self.assertEqual(self.stub.ran.count('register-admin'), 1)
        record = self.store['service', 'matrix-admin']
        self.assertEqual(record['value'], TOKEN)
        secret = record['password']
        for text in self.printed + [' '.join(map(str, argv)) for argv in self.stub.argv]:
            self.assertNotIn(secret, text)
            self.assertNotIn(TOKEN, text)

    def test_recovers_from_each_interruption(self):
        self.stub.register_dies = True
        self.assertEqual(self.error('account-add', 'bob'), 'host_command_failed')
        self.stub.register_dies = False
        self.assertTrue(self.run_tool('accounts')['ok'])      # signs in, but leaves registration to a change
        self.assertEqual((self.stub.ran.count('start'), self.stub.facts['registration']), (0, 'open'))
        self.assertTrue(self.run_tool('account-add', 'bob')['ok'])
        self.assertEqual((self.stub.ran.count('start'), self.stub.facts['registration']), (1, 'closed'))
        self.assertEqual(self.stub.ran.count('register-admin'), 1)

    def test_an_account_it_cannot_sign_into(self):
        self.stub.users['haven-admin'] = {'password': 'someone else chose this', 'admin': False}
        self.assertEqual(self.error('account-add', 'bob'), 'service_account_conflict')
        self.assertEqual(self.error('accounts'), 'not_set_up')

    def test_off_locked_silent_and_busy_change_nothing(self):
        for key, value, code in (('enabled', 'no', 'matrix_off'), ('directory', 'locked', 'directory_locked')):
            old, self.stub.facts[key] = self.stub.facts[key], value
            self.assertEqual(self.error('account-add', 'bob'), code)
            self.stub.facts[key] = old
        self.stub.down = True
        self.assertEqual(self.error('account-add', 'bob'), 'not_answering')
        self.stub.down, self.stub.deploying = False, True
        self.assertEqual(self.error('account-add', 'bob'), 'busy')
        self.stub.deploying = False
        del self.store['service', 'matrix-admin']
        with ma.Server(store=self.store, run=self.stub).lock():
            self.assertEqual(self.error('account-add', 'bob'), 'busy')
        self.assertEqual((self.stub.users, self.store), ({}, {}))


class Accounts(Base):
    set_up = Credential.set_up

    def add(self, name):
        return self.run_tool('account-add', name)

    def test_lifecycle(self):
        made = self.run_tool('account-add', 'alice', '--password-stdin', stdin=TYPED + '\n')
        self.assertEqual((made['user_id'], 'password' in made), ('@alice:example.test', False))
        self.assertNotIn(TYPED, ''.join(self.printed) + str(self.stub.argv))
        shown = self.add('bob')['password']
        self.assertGreaterEqual(len(shown), 16)
        self.assertEqual(self.stub.users['bob']['password'], shown)
        self.assertEqual(self.error('account-disable', 'bob'), 'owner_not_set')
        self.assertTrue(self.run_tool('owner', 'alice')['ok'])
        for command in (('account-disable', 'alice'), ('account-remove', 'alice', '--confirm', 'alice')):
            self.assertEqual(self.error(*command), 'owner_account')
        self.run_tool('account-rename', 'bob', 'Bobby')
        self.assertEqual(self.run_tool('account-disable', 'bob')['state'], 'disabled')
        self.assertEqual(self.error('owner', 'bob'), 'disabled_account')
        self.assertEqual(self.run_tool('account-enable', 'bob')['state'], 'active')
        new = self.run_tool('password-reset', 'bob')['password']
        self.assertEqual(self.stub.changes[-1][3], {'new_password': new, 'logout_devices': True})
        self.assertEqual(self.error('account-remove', 'bob', '--confirm', 'bo'), 'not_confirmed')
        self.assertEqual(self.run_tool('account-remove', 'bob', '--confirm', 'bob')['state'], 'removed')
        self.assertEqual(self.stub.changes[-1][3], {'erase': True})
        rows = {row['name']: row for row in self.run_tool('accounts')['accounts']}
        self.assertEqual(sorted(rows), ['alice', 'bob'])      # the service account is hidden
        self.assertEqual((rows['alice']['kind'], rows['bob']['state'], rows['bob']['display_name']),
                         ('owner', 'removed', 'Bobby'))

    def test_names_that_are_refused_change_nothing(self):
        self.profiles({'helper': {'persona': 'research', 'profile': 'default'}})
        self.add('carol')
        self.stub.users['gone'] = {'deactivated': True}
        before = json.dumps(self.stub.users, sort_keys=True), len(self.stub.changes)
        for name, code in (('carol', 'name_taken'), ('gone', 'name_removed'), ('research', 'reserved_name'),
                           ('archived', 'reserved_name'), ('helper', 'reserved_name'), ('haven-admin', 'reserved_name'),
                           ('Carol', 'bad_name'), ('a/b', 'bad_name')):
            self.assertEqual(self.error('account-add', name), code, name)
        after = json.dumps(self.stub.users, sort_keys=True), len(self.stub.changes)
        self.assertEqual(before, after)

    def test_persona_and_service_accounts_refuse_every_write(self):
        self.set_up()
        self.stub.users['helper'] = {'password': 'x'}
        self.profiles({'helper': {'persona': 'research', 'profile': 'default', 'room': '!a:example.test'}})
        for name, code in (('helper', 'persona_account'), ('haven-admin', 'service_account')):
            for command in (['account-rename', name, 'New'], ['password-reset', name], ['account-disable', name],
                            ['account-enable', name], ['account-remove', name, '--confirm', name], ['owner', name]):
                self.assertEqual(self.error(*command), code, command)
        self.assertEqual(self.stub.changes, [])
        row = self.run_tool('accounts')['accounts'][0]
        self.assertEqual((row['kind'], row['persona'], row['profile']), ('persona', 'research', 'default'))

    def test_a_bad_record_refuses(self):
        for text in ('{', '[]', '{"version": 2, "accounts": {}}', '{"version": 1, "accounts": []}',
                     '{"version": 1, "accounts": {"a": {"persona": "p"}}}'):
            write(W + '/state/profiles.json', text)
            self.assertEqual(self.error('account-add', 'dave'), 'record_unreadable', text)
        self.profiles({})
        with mock.patch.object(ma.os, 'fstat', writable_by_others):
            self.assertEqual(self.error('account-add', 'dave'), 'record_unreadable')
        os.remove(W + '/state/profiles.json')
        os.symlink('/dev/null', W + '/state/profiles.json')
        self.assertEqual(self.error('account-add', 'dave'), 'record_unreadable')
        os.remove(W + '/state/profiles.json')
        write(W + '/state/owner', '../x\n')
        self.assertEqual(self.error('account-remove', 'dave', '--confirm', 'dave'), 'unknown_account')
        self.assertEqual(self.error('accounts'), 'record_unreadable')
        os.remove(W + '/state/owner')
        os.remove(W + '/data/.persona-identities')
        os.mkdir(W + '/data/.persona-identities', 0o700)
        self.assertEqual(self.error('account-add', 'dave'), 'record_unreadable')
        self.assertEqual(self.stub.changes, [])

    def test_untrusted_text_and_passwords(self):
        self.set_up()
        self.stub.users['eve'] = {'displayname': 'a\x1b[2J\u202eb\n' + 'c' * 500}
        shown = self.run_tool('accounts')['accounts'][0]['display_name']
        self.assertEqual((shown[:6], len(shown)), ('a[2Jbc', 100))
        for bad in ('x\x1by', ' ', 'n' * 101):
            self.assertEqual(self.error('account-add', 'fay', '--display-name', bad), 'bad_display_name')
        for bad in ('short password', 'p' * 129, 'sixteen characters\x07'):
            self.assertEqual(self.error('account-add', 'fay', '--password-stdin', stdin=bad), 'bad_password')
            self.assertNotIn(bad, self.printed[-1])
        self.assertEqual(self.error('account-add', 'fay', '--password', TYPED), 'usage')
        self.assertNotIn(TYPED, self.printed[-1])
        self.assertNotIn('fay', self.stub.users)

    def test_status(self):
        write(W + '/data/matrix-server/synapse/homeserver.db', 'x' * 10)
        write(W + '/data/matrix-server/synapse/media/file', 'x' * 4)
        result = self.run_tool('status')
        self.assertEqual((result['version'], result['container'], result['service_account']), ('1.167.1', 'healthy', False))
        self.assertEqual((result['storage']['database_bytes'], result['storage']['media_bytes']), (10, 4))
        self.assertNotIn('register-admin', self.stub.ran)
        self.stub.facts['enabled'], self.stub.down = 'no', True
        self.assertEqual(self.run_tool('status')['enabled'], False)


class Devices(Base):
    def test_listed_without_addresses_and_signed_out(self):
        self.run_tool('account-add', 'bob')
        self.stub.devices['bob'] = {
            key: {'device_id': key, 'display_name': 'Phone\x1b', 'last_seen_ts': 5000, 'last_seen_ip': '192.0.2.7'}
            for key in ('AAA', 'BBB', 'CCC')}
        rows = self.run_tool('account-devices', 'bob')['devices']
        self.assertEqual(rows[0], {'device': 'AAA', 'name': 'Phone', 'last_seen': 5})
        self.assertNotIn('192.0.2.7', self.printed[-1])
        self.assertEqual(self.error('device-remove', 'bob', 'ZZZ'), 'unknown_device')
        for argv in (('bob',), ('bob', 'AAA', '--all')):
            self.assertEqual(self.error('device-remove', *argv), 'usage')
        self.assertEqual(self.run_tool('device-remove', 'bob', 'AAA')['removed'], 1)
        self.assertEqual(sorted(self.stub.devices['bob']), ['BBB', 'CCC'])
        self.assertEqual(self.run_tool('device-remove', 'bob', '--all')['removed'], 2)

    def test_persona_and_service_accounts_are_refused(self):
        self.set_up()
        self.profiles({'helper': {'persona': 'research', 'profile': 'default'}})
        for name, code in (('helper', 'persona_account'), ('haven-admin', 'service_account')):
            self.assertEqual(self.error('account-devices', name), code)
            self.assertEqual(self.error('device-remove', name, '--all'), code)

    set_up = Credential.set_up


class Groups(Base):
    def setUp(self):
        super().setUp()
        for name in ('alice', 'bob', 'carol'):
            self.run_tool('account-add', name)

    def make(self):
        return self.run_tool('group-create', 'Family', '--admin', 'alice', '--member', 'bob')['group']

    def present(self):
        return [r for r, room in self.stub.rooms.items() if room['members'].get(ME) in ('join', 'invite')]

    def test_created_private_encrypted_and_left(self):
        room = self.make()
        made = self.stub.rooms[room]
        self.assertEqual(made['members'], {ALICE: 'join', BOB: 'join', ME: 'leave'})
        request = made['request']
        self.assertEqual((request['room_version'], request['preset']), ('11', 'private_chat'))
        self.assertEqual([e['type'] for e in request['initial_state']], ['m.room.encryption', 'm.room.history_visibility'])
        self.assertEqual(request['initial_state'][1]['content'], {'history_visibility': 'joined'})
        self.assertEqual(request['power_level_content_override'], {'users': {ME: 100, ALICE: 100}})
        row = self.run_tool('groups')['groups'][0]
        self.assertEqual((row['kind'], row['member_count'], row['service_present'], row['deleting']),
                         ('haven', 2, False, False))

    def test_members(self):
        room = self.make()
        carol = '@carol:example.test'
        self.assertTrue(self.run_tool('group-add', room, 'carol')['changed'])
        self.assertFalse(self.run_tool('group-add', room, 'carol')['changed'])
        self.assertTrue(self.run_tool('group-remove', room, 'carol')['changed'])
        self.assertFalse(self.run_tool('group-remove', room, 'carol')['changed'])
        self.assertEqual(self.stub.rooms[room]['members'][carol], 'leave')
        self.assertEqual(self.error('group-remove', room, 'alice'), 'group_admin')
        self.stub.users['bob']['deactivated'] = True
        self.assertEqual(self.error('group-add', room, 'bob'), 'removed_account')
        self.assertTrue(self.run_tool('group-remove', room, 'bob')['changed'])
        self.stub.rooms[room]['members'][ALICE] = 'leave'
        self.assertEqual(self.error('group-add', room, 'carol'), 'group_has_no_admin')
        self.assertEqual(self.present(), [])
        self.assertEqual(self.run_tool('group-delete', room, '--confirm', 'Family')['state'], 'deleted')

    def test_refusals(self):
        room = self.make()
        self.stub.rooms['!app:example.test'] = {'name': 'Family', 'creator': ALICE, 'mark': {},
                                                'members': {ALICE: 'join'}, 'admins': {ALICE: 100}}
        self.stub.rooms['!fake:example.test'] = {'name': '', 'creator': ALICE, 'mark': {'dev.haven.group': True},
                                                 'members': {ALICE: 'join'}, 'admins': {ALICE: 100}}
        for other in ('!app:example.test', '!fake:example.test'):
            self.assertEqual(self.error('group-add', other, 'carol'), 'not_haven_group')
        self.assertEqual(self.error('group-add', 'Family', 'carol'), 'bad_group')
        self.assertEqual(self.error('group-create', ' ', '--admin', 'alice'), 'bad_group_name')
        self.assertEqual(self.error('group-create', 'x', '--admin', 'haven-admin'), 'service_account')
        self.assertEqual(self.error('group-create', 'x', '--admin', 'nobody'), 'unknown_account')
        many = [part for number in range(20) for part in ('--member', 'm%d' % number)]
        self.assertEqual(self.error('group-create', 'x', '--admin', 'alice', *many), 'too_many_members')
        self.profiles({'helper': {'persona': 'research', 'profile': 'default', 'room': '!app:example.test'},
                       'carol': {'persona': 'research', 'profile': 'other'}})
        self.stub.rooms[room]['members']['@carol:example.test'] = 'join'
        for target in ('!app:example.test', room):       # by its recorded ID, and by a persona account inside it
            for argv in (('group-add', target, 'bob'), ('group-remove', target, 'bob'),
                         ('group-delete', target, '--confirm', 'Family')):
                self.assertEqual(self.error(*argv), 'persona_room', argv)
        self.assertEqual(self.error('group-create', 'x', '--admin', 'carol'), 'persona_account')
        self.assertEqual((self.stub.tasks, len(self.stub.rooms)), ({}, 3))
        kinds = {row['group']: row['kind'] for row in self.run_tool('groups')['groups']}
        self.assertEqual(kinds, {room: 'persona', '!app:example.test': 'persona', '!fake:example.test': 'app'})

    def test_odd_rooms_from_an_app(self):
        self.assertEqual(ma.segment('!a/../b?c'), '%21a%2F..%2Fb%3Fc')
        self.stub.rooms['!odd:example.test'] = {'name': 'a\x1bb' * 90, 'creator': ALICE, 'mark': {},
                                                     'members': {ALICE: 'join'}, 'admins': {ALICE: '100'}}
        result = self.run_tool('groups')
        self.assertTrue(result['ok'], result)
        row = result['groups'][0]
        self.assertEqual((len(row['name']), row['members'][0]['admin'], row['members'][0]['name']), (100, False, 'alice'))

    def test_deletion_is_done_only_when_the_server_says_so(self):
        room = self.make()
        self.assertEqual(self.error('group-delete', room, '--confirm', 'family'), 'not_confirmed')
        self.stub.purge = 'active'
        self.assertEqual(self.error('group-delete', room, '--confirm', 'Family'), 'delete_unfinished')
        self.assertTrue(self.run_tool('groups')['groups'][0]['deleting'])
        self.stub.tasks[room] = 'complete'      # the server finished on its own
        del self.stub.rooms[room]
        self.assertEqual(self.run_tool('group-delete', room, '--confirm', 'Family')['state'], 'deleted')
        self.assertEqual(self.stub.rooms, {})
        self.assertEqual(self.error('group-delete', '!gone:example.test', '--confirm', 'x'), 'unknown_group')
        room = self.make()
        self.stub.purge = 'failed'
        self.assertEqual(self.error('group-delete', room, '--confirm', 'Family'), 'delete_failed')
        self.assertTrue(self.run_tool('groups')['groups'][0]['delete_failed'])
        self.stub.purge = ['failed', 'complete']      # the server's purge fails once
        self.assertEqual(self.run_tool('group-delete', room, '--confirm', 'Family')['state'], 'deleted')
        self.assertEqual(self.stub.purge, [])

    def test_killed_after_every_request(self):
        """Whatever a kill interrupts, the next change leaves @haven-admin in no group."""
        def prepare(command):
            self.setUp()
            if command == 'group-create':
                return [command, 'Family', '--admin', 'alice', '--member', 'bob']
            room = self.make()
            if command == 'group-delete':
                return [command, room, '--confirm', 'Family']
            return [command, room, 'carol' if command == 'group-add' else 'bob']

        for command in ('group-create', 'group-add', 'group-remove', 'group-delete'):
            argv = prepare(command)
            start = self.stub.requests
            self.assertTrue(self.run_tool(*argv)['ok'])
            total, stranded = self.stub.requests - start, 0
            for step in range(1, total + 1):
                argv = prepare(command)
                self.stub.die_after = self.stub.requests + step
                with self.assertRaises(Killed):
                    self.run_tool(*argv)
                stranded += bool(self.present())
                self.stub.die_after = None
                self.assertTrue(self.run_tool('account-rename', 'carol', 'C')['ok'])
                self.assertEqual(self.present(), [], (command, step))
                if command == 'group-create':
                    for room in self.stub.rooms.values():      # made whole or not at all
                        self.assertEqual((room['members'][ALICE], room['members'][BOB]), ('join', 'join'), step)
            if command != 'group-delete':
                self.assertTrue(stranded, command)      # the kills did land while it was inside


if __name__ == '__main__':
    try:
        unittest.main()
    finally:
        shutil.rmtree(W, ignore_errors=True)
