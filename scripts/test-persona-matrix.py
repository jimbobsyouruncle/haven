#!/usr/bin/env python3
"""Offline tests for scripts/persona-matrix.py (#631): the stub server of test-matrix-cleanup.py, a fake
Hermes, and the real file script on real files. No root or Docker."""
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


C = load('matrix_cleanup_tests', 'test-matrix-cleanup.py')      # first: it sets the test environment
T, W = C.T, C.W
LOCK = W + '.apply.lock'
os.environ['HAVEN_PERSONA_APPLY_LOCK'] = LOCK
# The owner record of #684: none here, and declarations trusted as this user's.
os.environ.setdefault('HAVEN_OWNER_TEST', '1')
os.environ.setdefault('HAVEN_OWNER_STATE', W + '/owners.json')
os.umask(0o022)      # the owner tool refuses a declarations folder others can write
pm = load('persona_matrix', 'persona-matrix.py')

OWNER = '@alice:example.test'
CODE = 'ABCDEFGH23'


class Stub(C.Stub):
    """Adds persona sign-in and rooms without a name."""

    def __init__(self):
        super().__init__()
        self.logins, self.tokens, self.passwords = 0, [], []
        self.limited = False

    def api(self, method, path, body, token):
        if path == '/_matrix/client/v3/login' and body.get('device_id') is None:
            user = body['identifier']['user'][1:].split(':')[0]
            account = self.users.get(user, {})
            if self.limited:
                return 429, {}
            if account.get('password') != body['password'] or account.get('locked') or account.get('deactivated'):
                return 403, {}
            self.logins += 1
            self.tokens.append('syt_bot_token_%d' % self.logins)
            self.passwords.append(body['password'])
            self.devices[user] = {'DEV%d' % self.logins: {'device_id': 'DEV%d' % self.logins}}
            return 200, {'access_token': self.tokens[-1], 'device_id': 'DEV%d' % self.logins}
        if token == T.TOKEN and path == '/_matrix/client/v3/createRoom' and 'name' not in body:
            status, answer = super().api(method, path, dict(body, name=''), token)
            self.rooms[answer['room_id']]['request'] = body
            return status, answer
        if method == 'PUT' and path.startswith('/_synapse/admin/v2/users/') and 'password' in body:
            user = path.rsplit('/', 1)[1][1:].split(':')[0]
            self.passwords.append(body['password'])
            self.devices.pop(user, None)      # a new password signs out every device
        return super().api(method, path, body, token)


class Hermes:
    def __init__(self, host, persona, profile):
        self.host, self.persona, self.profile = host, persona, profile

    def container(self):
        return None      # the file script then runs on the host, against real files

    def probe(self, mode='check'):
        if self.host.stopped:
            return 'stopped'
        return self.host.words.get(self.profile, 'syncing')

    plan = pm.PH.Hermes.plan

    def launch(self, *verb):
        self.host.step('launch %s %s' % (self.persona, ' '.join(verb)))
        self.host.stopped = False

    def apply(self):
        self.host.step('apply %s %s' % (self.persona, self.profile))
        return self.probe()

    def drop(self):
        self.host.step('drop %s %s' % (self.persona, self.profile))


class Host(pm.Host):
    def __init__(self):
        super().__init__()
        self.words, self.stopped, self.state, self.done = {}, False, 'encrypted', []
        self.die_at, self.fail = None, None

    def step(self, what):
        self.done.append(what)
        if self.die_at == len(self.done):
            raise T.Killed
        if self.fail and what.startswith(self.fail):
            raise SystemExit('no')

    def personas(self):
        return ['research', 'writer']

    def identity(self, persona):
        return pm.HS.Identity(os.getuid(), os.getgid(), W + '/data')

    def apps(self, persona):
        return ['hermes']

    def encryption(self, persona):
        return self.state

    def hermes(self, persona, profile):
        return Hermes(self, persona, profile)

    def files(self, persona, profile, action, **more):
        self.step('files %s %s' % (action, profile))
        return super().files(persona, profile, action, **more)

    def new_code(self, persona, profile):
        return CODE


class Base(T.Base):
    def setUp(self):
        super().setUp()
        self.stub, self.host = Stub(), Host()
        self.server().setup()
        self.stub.users['alice'] = {'admin': False}
        T.write(W + '/state/owner', 'alice\n')
        for persona in ('research', 'writer'):
            T.write(W + '/personas/%s.env' % persona, '')
            for profile in ('default', 'work'):
                os.makedirs(self.home(profile, persona), exist_ok=True)

    def home(self, profile='default', persona='research'):
        return W + '/data/%s_data/persona' % persona + ('' if profile == 'default' else '/profiles/' + profile)

    def server(self):
        return pm.MA.Server(store=self.store, run=self.stub, sleep=lambda _: None)

    def tool(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pm.main(list(argv), server=self.server(), host=self.host)
        self.printed.append(out.getvalue() + err.getvalue())
        self.assertEqual(len(out.getvalue().splitlines()), 1)
        result = json.loads(out.getvalue())
        self.assertEqual(code, 0 if result['ok'] else 1)
        return result

    def error(self, *argv):
        return self.tool(*argv).get('error')

    def add(self, profile='default', name='research', persona='research'):
        result = self.tool('add', persona, profile, name, '--restart')
        self.assertTrue(result['ok'], result)
        return result

    def rows(self):
        return pm.MA.profile_accounts()

    def read(self, path):
        with open(path) as handle:
            return handle.read()

    def env(self, profile='default', persona='research'):
        return dict(line.split('=', 1) for line in self.read(self.home(profile, persona) + '/.env').splitlines()
                    if line.startswith('MATRIX_'))

    def store_file(self, name, profile='default', persona='research'):
        return self.home(profile, persona) + '/platforms/matrix/store/' + name

    def connected(self, name, profile='default', persona='research'):
        """Everything a finished add promises: one account, one room, matching files."""
        row = self.rows()[name]
        self.assertEqual((row['persona'], row['profile'], row['state']), (persona, profile, 'connected'))
        user = '@%s:example.test' % name
        account = self.stub.users[name]
        self.assertEqual((account['user_type'], account['admin'], account['locked'], account.get('deactivated', False)),
                         ('bot', False, False, False))
        rooms = [room for room, data in self.stub.rooms.items() if data['members'].get(user) == 'join']
        self.assertEqual(rooms, [row['room']])
        room = self.stub.rooms[row['room']]
        self.assertEqual((room['members'][OWNER], room['members'][T.ME]), ('join', 'leave'))
        self.assertEqual(room['admins'], {T.ME: 100, OWNER: 100})
        self.assertNotIn(pm.MA.MADE_HERE, room['mark'])
        env = self.env(profile, persona)
        self.assertEqual((env['MATRIX_USER_ID'], env['MATRIX_ALLOWED_USERS'], env['MATRIX_ALLOWED_ROOMS'],
                          env['MATRIX_HOME_ROOM'], env['MATRIX_E2EE_MODE'], env['MATRIX_ACCESS_TOKEN'],
                          env['MATRIX_HOMESERVER']),
                         (user, OWNER, row['room'], row['room'], 'required', 'haven-store-' + user,
                          'http://10.231.32.2:8009'))
        device, = self.stub.devices[name]
        self.assertEqual(env['MATRIX_DEVICE_ID'], device)
        self.assertEqual(self.read(self.store_file('access-token', profile, persona)),
                         'syt_bot_token_%s\n' % device[3:])
        self.assertEqual(self.read(self.store_file('profile', profile, persona)), profile + '\n')
        for file in ('access-token', 'profile'):
            self.assertEqual(os.stat(self.store_file(file, profile, persona)).st_mode & 0o777, 0o600)

    def silent(self):
        """No token, password or code in anything printed, run or recorded."""
        everything = ''.join(self.printed) + str(self.stub.argv) + str(self.host.done) + json.dumps(dict(os.environ))
        everything += self.read(W + '/state/profiles.json') if os.path.exists(W + '/state/profiles.json') else ''
        for secret in self.stub.tokens + self.stub.passwords + [CODE, T.TOKEN]:
            self.assertNotIn(secret, everything)


class Add(Base):
    def test_two_profiles_side_by_side_and_nothing_else_touched(self):
        keep = b'# mine\nOPENAI_API_KEY=abc\r\nexport MATRIX_REACTIONS=no\nLAST=1'
        Path(self.home() + '/.env').write_bytes(keep + b'\nMATRIX_PASSWORD_X=1\n  export MATRIX_ACCESS_TOKEN=old\n')
        os.chmod(self.home() + '/.env', 0o640)
        other = self.home('work', 'writer') + '/.env'
        T.write(other, 'MATRIX_ACCESS_TOKEN=theirs\n')
        self.assertEqual(self.add()['chat'], 'syncing')
        self.add('work', 'research-work')
        self.connected('research')
        self.connected('research-work', 'work')
        self.assertTrue(Path(self.home() + '/.env').read_bytes().startswith(keep + b'\nMATRIX_PASSWORD_X=1\n'))
        self.assertNotIn(b'=old', Path(self.home() + '/.env').read_bytes())
        self.assertEqual(os.stat(self.home() + '/.env').st_mode & 0o777, 0o640)
        self.assertNotEqual(self.env()['MATRIX_ACCESS_TOKEN'], self.env('work')['MATRIX_ACCESS_TOKEN'])
        self.assertEqual(self.read(other), 'MATRIX_ACCESS_TOKEN=theirs\n')
        self.assertEqual(self.host.done[:4], ['launch research reconcile', 'files write default',
                                              'apply research default', 'launch research reconcile'])
        rows = {row['profile']: row for row in self.tool('list', 'research')['profiles']}
        self.assertEqual((rows['default']['account'], rows['default']['state'], rows['default']['chat'],
                          rows['work']['pinned']), ('research', 'connected', 'syncing', False))
        self.assertEqual(self.tool('list', 'writer')['profiles'][1]['suggested'], 'writer-work')
        self.silent()

    def test_refusals_change_nothing(self):
        self.stub.users.update(bob={'admin': False}, gone={'deactivated': True}, old={'user_type': 'bot'})
        self.profiles({'taken': {'persona': 'writer', 'profile': 'default'}})

        def state():
            return json.dumps([self.stub.users, self.stub.rooms], sort_keys=True), self.rows(), self.host.done[:]

        before = state()
        for argv, code in (
                (('nobody', 'default', 'x'), 'unknown_persona'), (('research', '../x', 'x'), 'bad_profile'),
                (('research', 'absent', 'x'), 'unknown_profile'), (('research', 'default', 'X'), 'bad_name'),
                (('research', 'default', 'haven-admin'), 'reserved_name'),
                (('research', 'default', 'writer'), 'reserved_name'),
                (('research', 'default', 'archived'), 'reserved_name'),
                (('research', 'default', 'alice'), 'name_taken'), (('research', 'default', 'bob'), 'name_taken'),
                (('research', 'default', 'old'), 'name_taken'), (('research', 'default', 'taken'), 'name_taken'),
                (('research', 'default', 'gone'), 'name_removed')):
            self.assertEqual(self.error('add', *argv, '--restart'), code, argv)
        self.assertEqual(self.error('add', 'research', 'default', 'research'), 'restart_needed')
        for attribute, value, code in (('state', 'unencrypted', 'persona_not_encrypted'),
                                       ('state', 'locked', 'persona_locked')):
            setattr(self.host, attribute, value)
            self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), code)
            self.host.state = 'encrypted'
        with mock.patch.object(self.host, 'apps', lambda _: ['files']):
            self.assertEqual(self.error('add', 'research', 'default', 'research'), 'no_hermes')
        for key, value, code in (('health', 'starting', 'not_healthy'), ('enabled', 'no', 'matrix_off')):
            old, self.stub.facts[key] = self.stub.facts[key], value
            self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), code)
            self.stub.facts[key] = old
        os.remove(W + '/state/owner')
        self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), 'owner_not_set')
        T.write(W + '/state/owner', 'alice\n')
        with self.server().lock():
            self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), 'busy')
        with pm.HS.apply_lock():
            self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), 'busy')
        self.assertEqual(state(), before)

    def test_restart_is_only_asked_for_when_it_will_happen(self):
        self.add()
        self.assertEqual(self.error('add', 'research', 'default', 'research'), 'already_connected')
        self.assertEqual(self.error('add', 'research', 'default', 'other', '--restart'), 'profile_has_account')
        # A second account on a profile the gateway serves: it rescans, so nothing to ask.
        self.assertTrue(self.tool('add', 'research', 'work', 'research-work')['ok'])
        self.tool('disconnect', 'research', 'work', '--restart')
        self.host.words['work'] = 'unserved'
        self.assertEqual(self.error('add', 'research', 'work', 'research-work'), 'restart_needed')
        self.host.stopped = True      # nothing runs, so nothing is interrupted
        self.host.words.clear()
        self.assertTrue(self.tool('add', 'research', 'work', 'research-work')['ok'])

    def test_four_accounts_at_most(self):
        for name in ('a', 'b', 'c', 'd', 'e'):
            os.makedirs(self.home(name), exist_ok=True)
        for name in ('a', 'b', 'c', 'd'):
            self.add(name, 'research-' + name)
        self.assertEqual(self.error('add', 'research', 'e', 'research-e', '--restart'), 'too_many_accounts')
        self.add('default', 'writer', 'writer')

    def test_an_archived_personas_accounts_are_not_this_personas(self):
        old = {'persona': 'research', 'profile': 'default', 'room': '!old:example.test', 'state': 'connected',
               'archive': 'research-20260101T000000Z'}
        kept = dict(old, profile='work', state='disconnected')
        self.profiles({'research': old, 'research-work': kept, 'a': kept, 'b': kept})
        self.assertEqual({row['state'] for row in self.tool('list', 'research')['profiles']}, {'none'})
        self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), 'name_taken')
        for argv in (('code', 'research', 'default', '--json-code'),
                     ('disconnect', 'research', 'default', '--restart'),
                     ('remove', 'research', 'default', '--confirm', 'research', '--restart')):
            self.assertEqual(self.error(*argv), 'unknown_account')
        self.add('default', 'fresh')      # four archived rows do not count towards the limit
        self.tool('remove', 'research', 'default', '--confirm', 'fresh', '--restart')
        self.assertEqual(self.rows(), {'research': old, 'research-work': kept, 'a': kept, 'b': kept})

    def persona_script(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(pm.MC.main(list(argv), server=self.server()), 0, out.getvalue())
        return out.getvalue()

    def test_archive_restore_and_delete_of_connected_accounts(self):
        archive = 'research-20260101T000000Z'
        self.add()
        self.add('work', 'research-work')
        self.tool('disconnect', 'research', 'work', '--restart')
        before, devices = self.rows(), dict(self.stub.devices['research'])
        self.assertIn('locked', self.persona_script('archive', archive, '--data', W + '/data/research_data'))
        self.assertEqual({row['state'] for row in self.tool('list', 'research')['profiles']}, {'none'})
        self.assertTrue(self.stub.users['research']['locked'])
        self.assertIn('unlocked', self.persona_script('restore', archive))
        self.assertEqual((self.rows(), self.stub.devices['research']), (before, devices))      # same login
        self.assertFalse(self.stub.users['research']['locked'])
        self.assertEqual({row['profile']: row['state'] for row in self.tool('list', 'research')['profiles']},
                         {'default': 'connected', 'work': 'disconnected'})
        self.add('work', 'research-work')      # a disconnected one connects again
        self.persona_script('archive', archive, '--data', W + '/data/research_data')
        tokens = self.persona_script('delete', archive).split()
        self.assertIn('server cleanup: done (accounts=2', self.persona_script('finish', *tokens))
        self.assertEqual(self.rows(), {})
        for name in ('research', 'research-work'):
            self.assertTrue(self.stub.users[name]['deactivated'])

    def test_hostile_profile_names_and_links(self):
        root = self.home() + '/profiles'
        os.makedirs(W + '/elsewhere')
        os.symlink(W + '/elsewhere', root + '/linked')
        for name in ('A', '-p', 'a b', 'x;id', 'a' * 65, 'default', '.hidden', 'new\nline'):
            os.mkdir(root + '/' + name)
        T.write(root + '/plain', '')
        rows = self.tool('list', 'research')
        self.assertEqual([row['profile'] for row in rows['profiles']], ['default', 'work'])
        self.assertEqual(self.error('add', 'research', 'linked', 'linked', '--restart'), 'unknown_profile')
        for number in range(60):
            os.mkdir(root + '/p%02d' % number)
        rows = self.tool('list', 'research')
        self.assertEqual((len(rows['profiles']), rows['truncated']), (1 + pm.MAX_PROFILES, True))
        shutil.rmtree(root)
        os.symlink(W + '/elsewhere', root)
        os.makedirs(W + '/elsewhere/work')
        self.assertEqual([row['profile'] for row in self.tool('list', 'research')['profiles']], ['default'])

    def test_hostile_env_and_store_are_refused_and_left(self):
        env, outside = self.home() + '/.env', W + '/outside'
        T.write(outside, 'ROOT=1\n')
        for make in (lambda: os.symlink(outside, env), lambda: os.link(outside, env), lambda: os.mkfifo(env),
                     lambda: T.write(env, 'x' * 300000), lambda: os.mkdir(env)):
            make()
            self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), 'unsafe_files')
            self.assertEqual(self.read(outside), 'ROOT=1\n')
            os.rmdir(env) if os.path.isdir(env) else os.remove(env)
        os.makedirs(W + '/theft')
        for link in ('platforms', 'platforms/matrix/store'):
            shutil.rmtree(self.home() + '/platforms', ignore_errors=True)
            os.makedirs(os.path.dirname(self.home() + '/' + link), exist_ok=True)
            os.symlink(W + '/theft', self.home() + '/' + link)
            self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), 'unsafe_files')
            self.assertEqual(os.listdir(W + '/theft'), [])
            os.remove(self.home() + '/' + link)
        os.makedirs(self.home() + '/matrix/store')
        self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), 'old_store')
        os.rmdir(self.home() + '/matrix/store')
        self.add()
        self.connected('research')

    def test_kill_after_every_step_then_run_again(self):
        start = self.stub.requests
        self.add()
        requests, steps = self.stub.requests - start, len(self.host.done)
        for kill, number in [('server', n) for n in range(1, requests + 1)] + [('host', n) for n in range(1, steps + 1)]:
            self.setUp()
            if kill == 'server':
                self.stub.die_after = self.stub.requests + number
            else:
                self.host.die_at = number
            with self.assertRaises(T.Killed, msg=(kill, number)):
                self.tool('add', 'research', 'default', 'research', '--restart')
            self.stub.die_after = self.host.die_at = None
            result = self.tool('add', 'research', 'default', 'research', '--restart')
            self.assertTrue(result['ok'], (kill, number, result))
            self.connected('research')
            self.assertEqual(len([r for r in self.stub.rooms.values() if r['creator'] == T.ME]), 1, (kill, number))
            self.silent()

    def test_an_unfinished_add_can_be_removed_without_orphans(self):
        start = self.stub.requests
        self.add()
        total = self.stub.requests - start
        for number in range(1, total + 1):
            self.setUp()
            self.stub.die_after = self.stub.requests + number
            with contextlib.suppress(T.Killed):
                self.tool('add', 'research', 'default', 'research', '--restart')
            self.stub.die_after = None
            if 'research' not in self.rows():
                self.assertNotIn('research', self.stub.users)
                continue
            result = self.tool('remove', 'research', 'default', '--confirm', 'research', '--restart')
            self.assertEqual(result.get('state'), 'done', (number, result))
            self.assertEqual(self.rows(), {})
            self.assertEqual([r for r in self.stub.rooms.values() if r['creator'] == T.ME], [], number)

    def test_failures_are_codes_and_resumable(self):
        self.stub.limited = True
        self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), 'rate_limited')
        self.stub.limited, self.host.fail = False, 'launch'
        self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), 'restart_failed')
        self.assertEqual(self.rows()['research']['state'], 'adding')
        self.host.fail = None
        self.add()
        self.connected('research')


class Code(Base):
    def test_shown_once_and_only_where_asked(self):
        self.add()
        os.environ['HAVEN_MATRIX_TTY'] = W + '/tty'
        self.addCleanup(os.environ.pop, 'HAVEN_MATRIX_TTY')
        self.assertEqual(self.tool('code', 'research', 'default'), {'ok': True, 'shown': 'terminal'})
        self.assertIn(CODE, self.read(W + '/tty'))
        self.silent()
        self.assertEqual(self.tool('code', 'research', 'default', '--json-code'),
                         {'ok': True, 'code': CODE, 'expires_seconds': 600})
        os.environ['HAVEN_MATRIX_TTY'] = W + '/no/tty'
        with mock.patch.object(self.host, 'new_code') as made:
            self.assertEqual(self.error('code', 'research', 'default'), 'no_terminal')
            made.assert_not_called()
            self.host.words['default'] = 'not-syncing'
            self.assertEqual(self.error('code', 'research', 'default', '--json-code'), 'not_syncing')
            self.assertEqual(self.error('code', 'research', 'work', '--json-code'), 'unknown_account')
            self.host.words.clear()
            self.tool('disconnect', 'research', 'default', '--restart')
            self.assertEqual(self.error('code', 'research', 'default', '--json-code'), 'not_connected')
            made.assert_not_called()

    def test_the_real_reader_accepts_only_a_code(self):
        host, hermes = pm.Host(), mock.Mock()
        hermes.container.return_value = 'cid'
        with mock.patch.object(host, 'hermes', return_value=hermes):
            for answer, good in ((CODE, True), ('ABCDEFGH2', False), ('ABCDEFGH2O', False), (None, False),
                                 (CODE + '\nx', False)):
                with mock.patch.object(pm.PH, 'run', return_value=answer) as run:
                    if good:
                        self.assertEqual(host.new_code('research', 'work'), CODE)
                        self.assertEqual(run.call_args[0][0][-2:],
                                         ['new-code', '/root/.hermes/profiles/work/platforms/matrix/haven'])
                    else:
                        with self.assertRaisesRegex(pm.Refused, 'code_failed'):
                            host.new_code('research', 'work')

    def test_the_container_gets_the_token_on_stdin_only(self):
        host, hermes, seen = pm.Host(), mock.Mock(), {}
        hermes.container.return_value = 'cid'

        def run(argv, **kwargs):
            seen.update(argv=argv, **kwargs)
            return subprocess.CompletedProcess(argv, 0, 'ok\n', '')

        with mock.patch.object(host, 'hermes', return_value=hermes), mock.patch.object(pm.subprocess, 'run', run):
            persona = mock.Mock()
            persona.name = 'research'
            self.assertEqual(host.files(persona, 'work', 'write', token='syt_secret', keep=False, env={}), 'ok')
        self.assertNotIn('syt_secret', str(seen['argv']))
        self.assertIn('syt_secret', seen['input'])
        self.assertEqual((seen['argv'][1:5], 'user' in seen), (['--host', 'unix:///var/run/docker.sock', 'exec', '-i'],
                                                                False))


class Leave(Base):
    def two(self):
        self.add()
        self.add('work', 'research-work')
        for profile in ('default', 'work'):
            folder = self.home(profile) + '/platforms/matrix/haven'
            os.makedirs(folder, exist_ok=True)
            T.write(folder + '/pin.json', '{}')
            media = 'up' + profile
            self.stub.media[media] = OWNER
            T.write(folder + '/files.txt', 'mxc://example.test/%s\n' % media)
        self.host.done.clear()

    def untouched(self):
        self.connected('research-work', 'work')
        self.assertTrue(os.path.exists(self.home('work') + '/platforms/matrix/haven/pin.json'))
        self.assertIn('upwork', self.stub.media)

    def gone_locally(self, listed):
        self.assertEqual(self.env(), {})
        self.assertFalse(os.path.exists(self.home() + '/platforms/matrix/store'))
        haven = self.home() + '/platforms/matrix/haven'
        self.assertFalse(os.path.exists(haven + '/pin.json'))
        self.assertEqual(os.path.exists(haven + '/files.txt'), listed)

    def test_the_recovery_key_stays_for_the_same_account_only(self):
        self.two()
        key, store = self.store_file('recovery-key'), os.path.dirname(self.store_file('x'))

        def connected_with(mode=0o600, text='EsTc keep me'):
            T.write(key, text)
            os.chmod(key, mode)
            T.write(store + '/crypto.db', 'old device')
            os.makedirs(store + '/more/deep', exist_ok=True)

        connected_with()
        self.tool('disconnect', 'research', 'default', '--restart')
        self.assertEqual((os.listdir(store), os.stat(store).st_mode & 0o777), (['recovery-key'], 0o700))
        self.add()
        self.assertEqual(self.read(key), 'EsTc keep me')
        self.assertEqual(sorted(os.listdir(store)), ['access-token', 'profile', 'recovery-key'])
        self.untouched()
        # The guard would refuse these, so they go.
        for mode, text in ((0o644, 'EsTc'), (0o600, ''), (0o600, 'x' * 5000)):
            connected_with(mode, text)
            self.tool('disconnect', 'research', 'default', '--restart')
            self.assertFalse(os.path.lexists(store), (mode, len(text)))
            self.add()
        for make in (os.symlink, os.link):
            T.write(W + '/outside', 'not yours')
            os.path.lexists(key) and os.remove(key)
            make(W + '/outside', key)
            self.tool('disconnect', 'research', 'default', '--restart')
            self.assertFalse(os.path.lexists(store))
            self.assertEqual(self.read(W + '/outside'), 'not yours')
            self.add()
        # Remove deletes it, and a new account never inherits one that was left behind.
        connected_with()
        self.tool('remove', 'research', 'default', '--confirm', 'research', '--restart')
        self.assertFalse(os.path.lexists(store))
        for name in ('research', 'fresh'):      # a reused name, then a new one
            os.makedirs(store, exist_ok=True)
            connected_with()
            self.add('default', name)
            self.assertEqual(sorted(os.listdir(store)), ['access-token', 'profile'])
            self.tool('remove', 'research', 'default', '--confirm', name, '--restart')
        self.silent()

    def test_disconnect_keeps_the_chat_and_add_reconnects(self):
        self.two()
        room = self.rows()['research']['room']
        T.write(self.home() + '/.env', self.read(self.home() + '/.env') + 'KEEP=1\n')
        self.assertEqual(self.error('disconnect', 'research', 'default'), 'restart_needed')
        self.assertEqual(self.tool('disconnect', 'research', 'default', '--restart'),
                         {'ok': True, 'name': 'research', 'local': 'removed'})
        self.gone_locally(listed=True)
        self.assertEqual(self.read(self.home() + '/.env'), 'KEEP=1\n')
        self.assertEqual((self.stub.users['research']['locked'], self.stub.devices.get('research', {})), (True, {}))
        self.assertEqual((self.rows()['research']['state'], self.rows()['research']['room']), ('disconnected', room))
        self.assertEqual(self.host.done, ['files clear default', 'drop research default'])
        self.untouched()
        self.add()
        self.connected('research')
        self.assertEqual(self.rows()['research']['room'], room)
        self.silent()

    def test_disconnect_needs_the_server_first(self):
        self.two()
        self.stub.facts['health'] = 'unhealthy'
        before = self.read(self.home() + '/.env')
        self.assertEqual(self.error('disconnect', 'research', 'default', '--restart'), 'not_healthy')
        self.assertEqual((self.read(self.home() + '/.env'), self.host.done), (before, []))

    def test_remove_leaves_nothing_and_the_name_is_free_again(self):
        self.two()
        room = self.rows()['research']['room']
        self.assertEqual(self.error('remove', 'research', 'default', '--confirm', 'x', '--restart'), 'not_confirmed')
        self.assertEqual(self.error('remove', 'research', 'default', '--confirm', 'research'), 'restart_needed')
        result = self.tool('remove', 'research', 'default', '--confirm', 'research', '--restart')
        self.assertEqual((result['state'], result['files'], result['refused_files'], result['local'],
                          result['network']), ('done', 'read', 0, 'removed', 'reapplied'))
        self.gone_locally(listed=False)
        self.assertNotIn(room, self.stub.rooms)
        self.assertNotIn('updefault', self.stub.media)
        self.assertTrue(self.stub.users['research']['deactivated'])
        self.assertEqual(list(self.rows()), ['research-work'])
        self.assertEqual(self.host.done, ['files purge default', 'drop research default', 'launch research reconcile'])
        self.untouched()
        self.add()      # the same name, for the same persona
        self.connected('research')

    def test_removing_the_last_account_rebuilds_instead_of_restarting_twice(self):
        self.add()
        self.host.done.clear()
        self.tool('remove', 'research', 'default', '--confirm', 'research', '--restart')
        self.assertEqual(self.host.done, ['files purge default', 'launch research reconcile'])

    def test_remove_with_the_server_down_is_pending_and_blocks_the_name(self):
        self.two()
        self.stub.facts['health'] = 'unhealthy'
        result = self.tool('remove', 'research', 'default', '--confirm', 'research', '--restart')
        self.assertEqual((result['state'], result['files'], result['network']), ('pending', 'read', 'pending'))
        self.gone_locally(listed=False)
        self.stub.facts['health'] = 'healthy'
        self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), 'cleanup_pending')
        self.assertEqual(self.error('disconnect', 'research', 'default', '--restart'), 'cleanup_pending')
        self.assertEqual(self.tool('list', 'research')['profiles'][0]['state'], 'cleanup_pending')
        result = self.tool('remove', 'research', 'default', '--confirm', 'research', '--restart')
        self.assertEqual((result['state'], result['files']), ('done', 'read'))
        self.assertNotIn('updefault', self.stub.media)

    def test_missing_profile_and_stopped_persona(self):
        self.two()
        self.host.stopped = True
        shutil.rmtree(self.home('work'))
        rows = {row['profile']: row['state'] for row in self.tool('list', 'research')['profiles']}
        self.assertEqual(rows, {'default': 'connected', 'work': 'missing'})
        result = self.tool('remove', 'research', 'work', '--confirm', 'research-work')
        self.assertEqual((result['state'], result['files'], result['local']), ('done', 'unread', 'missing'))
        result = self.tool('remove', 'research', 'default', '--confirm', 'research')      # real files, on the host
        self.assertEqual((result['state'], result['local'], result['network']), ('done', 'removed', 'on_next_start'))
        self.gone_locally(listed=False)
        self.assertEqual([what for what in self.host.done if not what.startswith('files')], [])

    def test_a_locked_persona_keeps_its_file_list(self):
        self.two()
        self.host.state = 'locked'
        self.assertEqual(self.error('remove', 'research', 'default', '--confirm', 'research', '--restart'),
                         'persona_locked')

    def test_hostile_local_files_do_not_stop_the_server_side(self):
        self.two()
        shutil.rmtree(self.home() + '/platforms/matrix/store')
        os.symlink(self.home('work') + '/platforms/matrix/store', self.home() + '/platforms/matrix/store')
        result = self.tool('remove', 'research', 'default', '--confirm', 'research', '--restart')
        self.assertEqual((result['state'], result['local']), ('done', 'left'))
        self.untouched()

    def test_kill_after_every_step_then_run_again(self):
        for command in (('disconnect', 'research', 'default', '--restart'),
                        ('remove', 'research', 'default', '--confirm', 'research', '--restart')):
            self.setUp()
            self.two()
            start = self.stub.requests
            self.assertTrue(self.tool(*command)['ok'])
            requests, steps = self.stub.requests - start, len(self.host.done)
            for kill, number in ([('server', n) for n in range(1, requests + 1)]
                                 + [('host', n) for n in range(1, steps + 1)]):
                self.setUp()
                self.two()
                if kill == 'server':
                    self.stub.die_after = self.stub.requests + number
                else:
                    self.host.die_at = len(self.host.done) + number
                with self.assertRaises(T.Killed, msg=(command[0], kill, number)):
                    self.tool(*command)
                self.stub.die_after = self.host.die_at = None
                result = self.tool(*command)
                if 'research' in self.rows() or result['ok']:
                    self.assertTrue(result['ok'], (command[0], kill, number, result))
                else:      # killed after the server confirmed and the record was dropped
                    self.assertEqual(result['error'], 'unknown_account', (kill, number))
                self.gone_locally(listed=command[0] == 'disconnect')
                self.assertEqual(self.stub.devices.get('research', {}), {})
                if command[0] == 'remove':
                    self.assertEqual((list(self.rows()), self.stub.users['research']['deactivated']),
                                     (['research-work'], True), (kill, number))
                self.untouched()

KEY, THEIRS = 'sk-or-v1-synthetic' + 'a' * 24, 'sk-or-v1-synthetic' + 'b' * 24
CODEX = 'model:\n  default: gpt-x\n  provider: openai-codex\n  base_url: https://chatgpt.com/backend-api/codex\n'


class ModelKey(Base):
    '''`add` gives a named profile with neither a key nor a provider of its own the persona's key.'''

    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o022))      # as on the host: only the owner writes the data folders
        super().setUp()
        self.put('.env', 'OPENROUTER_API_KEY=%s\n' % KEY, 'default')

    def put(self, name, text, profile='work', persona='research'):
        T.write(self.home(profile, persona) + '/' + name, text)

    def other_lines(self, profile='work'):
        path = self.home(profile) + '/.env'
        lines = Path(path).read_bytes().splitlines() if os.path.exists(path) else []
        return [line for line in lines if not line.startswith(b'MATRIX_')]

    def connect(self, profile='work'):
        return self.add(profile, 'research' if profile == 'default' else 'research-' + profile)['model']

    def again(self):
        self.assertTrue(self.tool('disconnect', 'research', 'work', '--restart')['ok'])
        return self.connect()

    def word(self, profile='work'):
        return {row['profile']: row['model'] for row in self.tool('list', 'research')['profiles']}[profile]

    def quiet(self):
        self.silent()
        everything = ''.join(self.printed) + str(self.stub.argv) + str(self.host.done) + str(self.rows())
        self.assertNotIn('synthetic' + 'a' * 24, everything)
        self.assertNotIn('synthetic' + 'b' * 24, everything)

    def test_copied_before_hermes_reads_the_profile_and_kept(self):
        self.put('.env', '# mine\nGH_TOKEN=ghp_synthetic\nOPENROUTER_API_KEY=\n')
        self.assertEqual(self.word(), 'none')
        seen = []
        step = self.host.step
        self.host.step = lambda what: (seen.append(KEY in self.read(self.home('work') + '/.env')), step(what))
        self.assertEqual(self.connect(), 'shared')
        self.assertTrue(seen[0], 'the key was not there at the first Hermes step')
        self.assertEqual(self.other_lines(), [b'# mine', b'GH_TOKEN=ghp_synthetic',
                                              b'OPENROUTER_API_KEY=' + KEY.encode()])
        self.assertEqual(os.stat(self.home('work') + '/.env').st_mode & 0o077, 0)
        self.assertEqual(self.word(), 'ok')
        self.assertTrue(self.tool('disconnect', 'research', 'work', '--restart')['ok'])
        self.assertIn(KEY.encode(), Path(self.home('work') + '/.env').read_bytes())
        self.assertEqual(self.connect(), 'shared')
        self.assertTrue(self.tool('remove', 'research', 'work', '--confirm', 'research-work', '--restart')['ok'])
        self.assertIn(KEY.encode(), Path(self.home('work') + '/.env').read_bytes())
        self.quiet()

    def test_connecting_again_repairs_a_profile_connected_without_a_key(self):
        os.remove(self.home() + '/.env')
        self.assertEqual(self.connect(), 'none')
        self.put('.env', 'OPENROUTER_API_KEY=%s\n' % KEY, 'default')
        self.assertEqual(self.again(), 'shared')
        self.assertIn(KEY.encode(), Path(self.home('work') + '/.env').read_bytes())
        self.quiet()

    def test_a_key_is_never_replaced(self):
        for text in ('OPENROUTER_API_KEY=%s\n' % THEIRS, 'export OPENROUTER_API_KEY=%s\n' % THEIRS,
                     'OPENROUTER_API_KEY="hand typed"\n'):
            with self.subTest(text[:25]):
                self.put('.env', text)
                self.assertEqual(self.connect(), 'own')
                self.assertEqual(self.other_lines(), text.encode().splitlines())
                self.assertEqual(self.word(), 'ok')
                self.assertTrue(self.tool('remove', 'research', 'work', '--confirm', 'research-work', '--restart')['ok'])
                self.stub.users.pop('research-work')
        self.quiet()

    def test_a_key_written_after_the_look_is_not_replaced(self):
        self.put('.env', 'OPENROUTER_API_KEY=%s\n' % THEIRS)
        with mock.patch.object(pm, 'model_setup', lambda *_: (None, False)):
            connect = pm.Connect(self.server(), self.host)
            self.assertEqual(connect.share_key(pm.Persona(self.host, 'research'), 'work'), 'unknown')
        self.assertEqual(self.other_lines(), [b'OPENROUTER_API_KEY=' + THEIRS.encode()])

    def test_a_profile_with_a_provider_of_its_own_is_left_alone(self):
        login = {'version': 1, 'active_provider': 'openai-codex', 'providers': {'openai-codex': {'t': 'x'}}}
        pool = {'credential_pool': {'anthropic': [{'source': 'manual'}]}}
        cases = [('config.yaml', CODEX), ('config.yaml', 'model:\n  provider: "anthropic"  # mine\n'),
                 ('config.yaml', 'model:\n  provider: custom\n  base_url: http://llm:1/v1\n'),
                 ('config.yaml', 'model:\n  base_url: http://llm:1/v1\n'),
                 ('config.yaml', 'model:\n  api_key: abc\n'),
                 ('.env', 'OPENAI_API_KEY=abc\n'), ('.env', 'export ANTHROPIC_API_KEY="abc"\n'),
                 ('.env', 'OLLAMA_BASE_URL=http://llm:1\n'), ('.env', 'OPENROUTER_BASE_URL=http://mirror/v1\n'),
                 ('.env', 'HERMES_INFERENCE_PROVIDER=nous\n'),
                 ('auth.json', json.dumps(login)), ('auth.json', json.dumps(pool))]
        for name, text in cases:
            with self.subTest(text=text):
                self.put(name, text)
                self.assertEqual((self.word(), self.connect()), ('ok', 'own'))
                self.assertNotIn(KEY.encode(), b''.join(self.other_lines()))
                for file in ('.env', 'config.yaml', 'auth.json'):
                    os.path.exists(self.home('work') + '/' + file) and os.remove(self.home('work') + '/' + file)
                self.assertTrue(self.tool('remove', 'research', 'work', '--confirm', 'research-work', '--restart')['ok'])
                self.stub.users.pop('research-work')
        self.quiet()

    def test_settings_that_choose_no_provider_get_the_key(self):
        seeded = {'version': 1, 'providers': {}, 'active_provider': None,
                  'credential_pool': {'copilot': [{'source': 'gh_cli'}], 'openrouter': [{'source': 'env:X'}], 'z': []}}
        cases = [('config.yaml', ''), ('config.yaml', 'model: anthropic/claude\n'), ('config.yaml', 'model: {}\n'),
                 ('config.yaml', "model: ''\nterminal:\n  cwd: /tmp\n"),
                 ('config.yaml', '# top\ntoolsets:\n- web\nmodel:\n  default: a/b\n  provider: openrouter\n'
                                 '  base_url: https://openrouter.ai/api/v1\n  extra:\n    deep: 1\nagent:\n  x: |\n'
                                 '    model:\n      provider: nous\n'),
                 ('config.yaml', 'model:\n  provider: auto\n'),
                 ('config.yaml', 'onboarding:\n  seen:\n    profile_build_offered: true\n'),
                 ('.env', 'GH_TOKEN=x\nGITHUB_TOKEN=x\nTAVILY_API_KEY=x\nOPENAI_API_KEY=\nXAI_API_KEY= # none\n'),
                 ('auth.json', json.dumps(seeded))]
        for name, text in cases:
            with self.subTest(text=text):
                self.put(name, text)
                self.assertEqual((self.word(), self.connect()), ('none', 'shared'))
                for file in ('.env', 'config.yaml', 'auth.json'):
                    os.path.exists(self.home('work') + '/' + file) and os.remove(self.home('work') + '/' + file)
                self.assertTrue(self.tool('remove', 'research', 'work', '--confirm', 'research-work', '--restart')['ok'])
                self.stub.users.pop('research-work')
        self.quiet()

    def test_what_cannot_be_read_for_certain_is_left_alone(self):
        outside = W + '/outside'
        T.write(outside, '')
        cases = [('config.yaml', text) for text in (
            '{model: {provider: nous}}\n', 'model: {provider: nous}\n', 'model: *other\n', 'model: &a\n  provider: x\n',
            'model:\n\tprovider: nous\n', 'model:\n  <<: *base\n', 'model:\n  provider: >\n    nous\n',
            'model:\n  default:\n    provider: nous\n', 'model:\n  provider: auto\n  provider: nous\n',
            'model: a\nmodel:\n  provider: nous\n', 'model: a\n  provider: nous\n', 'a: 1\n---\nmodel: b\n',
            'model:\n    provider: auto\n  base_url: x\n', '? model\n: {}\n', 'x' * (pm.HS.MAX_ENV + 1))]
        cases += [('auth.json', text) for text in ('[', '[]', '{"credential_pool": [1]}', '[' * 100000)]
        cases += [('config.yaml', os.symlink), ('config.yaml', os.link), ('auth.json', os.symlink),
                  ('.env', os.symlink), ('.env', os.link), ('config.yaml', os.mkfifo)]
        for name, text in cases:
            with self.subTest(name=name, text=str(text)[:40]):
                path = self.home('work') + '/' + name
                if text is os.mkfifo:
                    os.mkfifo(path)
                elif callable(text):
                    text(outside, path)
                else:
                    self.put(name, text)
                persona = pm.Persona(self.host, 'research')
                connect = pm.Connect(self.server(), self.host)
                self.assertEqual((pm.model_word(persona, 'work'), connect.share_key(persona, 'work')),
                                 ('unknown', 'unknown'))
                self.assertNotIn(KEY.encode(), Path(outside).read_bytes())
                if name != '.env':
                    self.assertFalse(os.path.exists(self.home('work') + '/.env'))
                os.remove(path)

    def test_nothing_to_give(self):
        os.remove(self.home() + '/.env')
        self.put('.env', 'OPENROUTER_API_KEY=%s\n' % THEIRS, 'work', 'writer')      # another persona's
        self.assertEqual((self.connect(), self.connect('default')), ('none', 'none'))
        self.assertNotIn(THEIRS.encode(), Path(self.home('work') + '/.env').read_bytes())
        self.assertEqual((self.word(), self.word('default')), ('none', 'none'))
        self.quiet()

    def test_a_change_of_the_key_that_is_unfinished_is_waited_for(self):
        for kind, record in (('pending', {'step': 'recorded'}), ('secret', {'state': 'deleting', 'value': KEY})):
            with self.subTest(kind):
                self.store.put(kind, 'openrouter-persona-research', record)
                persona = pm.Persona(self.host, 'research')
                self.assertEqual(pm.Connect(self.server(), self.host).share_key(persona, 'work'), 'skipped')
                self.assertFalse(os.path.exists(self.home('work') + '/.env'))
                del self.store[kind, 'openrouter-persona-research']
        self.store.put('pending', 'openrouter-persona-writer', {'step': 'recorded'})      # another persona's
        self.assertEqual(self.connect(), 'shared')

    def test_rotation_and_every_interrupted_step_of_it_keep_the_copy_in_step(self):
        keys, made = {}, []      # ident: value, what the provider still accepts

        class Provider:
            def create_key(self, management, label, limit, expires, workspace=None):
                made.append(1)
                ident = 'k%d' % len(made)
                keys[ident] = 'sk-or-v1-synthetic' + ident.rjust(24, '0')
                return keys[ident], ident

            def delete_key(self, management, ident):
                keys.pop(ident, None)

            test_key = find_by_label = workspace_of = lambda *_: None

        class Restarts(Host):
            restart = lambda *_: None
            running = lambda *_: True

            def stack_env(self):
                raise OSError

        Provider.find_by_label = lambda *_: []
        # Plain records: this job has no cryptography package, and test-haven-secrets.py covers the encryption.
        for name, plain in (('derive_store_key', lambda key: key),
                            ('seal', lambda key, kind, name, data: json.dumps(data).encode()),
                            ('unseal', lambda key, kind, name, record: json.loads(record))):
            patch = mock.patch.object(pm.HS, name, plain)
            patch.start()
            self.addCleanup(patch.stop)
        store = pm.HS.Store(W + '/secrets', device_key_reader=lambda: b'S' * 32, owner_uid=os.geteuid())
        store.put('secret', 'openrouter-management', {'value': 'synthetic-management'})
        step = None

        def checkpoint(name):
            if name == step:
                raise T.Killed

        manager = pm.HS.Manager(store, Provider(), Restarts(), checkpoint=checkpoint)
        manager.limit = 5
        manager.rotate('research', create=True, take_over=True)
        self.assertEqual(self.connect(), 'shared')

        def in_step():
            values = [pm.model_setup(pm.Persona(self.host, 'research'), name)[0] for name in ('default', 'work')]
            self.assertEqual(values[0], values[1])
            self.assertIn(values[0], keys.values())
            self.assertNotIn('changed', [row['code'] for row in manager.check()['findings']])
            return values[0]

        for step in ('lock', 'intent', 'created', 'recorded', 'tested', 'written', 'restarted', 'checked', 'stored',
                     'committed', 'deleted-old', None):
            with self.subTest(step=step):
                before = in_step()
                if step:
                    with self.assertRaises(T.Killed):
                        manager.rotate('research')      # without --take-over
                    step_was, step = step, None
                    manager.recover('research')
                else:
                    manager.rotate('research')
                    self.assertNotEqual(in_step(), before)
                in_step()

    def test_a_copy_that_fails_half_way_does_not_break_the_connection(self):
        self.put('.env', 'LAST=1\n')
        rename = os.rename

        def fail(src, dst, **where):
            if str(src).startswith('.haven-') and str(src).endswith('.tmp'):
                raise OSError('disk full near %s' % KEY)
            return rename(src, dst, **where)

        with mock.patch.object(os, 'rename', fail):
            self.assertEqual(self.connect(), 'unknown')
        self.connected('research-work', 'work')
        self.assertEqual(self.other_lines(), [b'LAST=1'])
        self.assertEqual([name for name in os.listdir(self.home('work')) if name.startswith('.haven')], [])
        self.quiet()
        self.assertEqual(self.again(), 'shared')


class Arguments(Base):
    def test_usage_echoes_nothing(self):
        for argv in ((), ('add', 'research'), ('remove', 'research', 'default'), ('list', 'a', 'b'),
                     ('add', 'research', 'default', 'x', '--token', 'syt_typed')):
            self.assertEqual(self.tool(*argv), {'ok': False, 'error': 'usage'})
        self.assertNotIn('syt_typed', ''.join(self.printed))


if __name__ == '__main__':
    unittest.main()
