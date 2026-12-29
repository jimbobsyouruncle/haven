#!/usr/bin/env python3
"""Offline tests for scripts/matrix-cleanup.py (#631), on the stub server of test-matrix-admin.py."""
import contextlib
import importlib.util
import io
import json
import os
import re
import shutil
import unittest
from urllib.parse import parse_qs, unquote, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


T = load('matrix_admin_tests', 'test-matrix-admin.py')      # first: it sets the test environment
mc = load('matrix_cleanup', 'matrix-cleanup.py')
W = T.W
BOT, OTHER, OWNER = ('@%s:example.test' % name for name in ('helper', 'writer', 'alice'))
ROOM, OTHER_ROOM, ODD = '!mine:example.test', '!other:example.test', '!odd:example.test'


class Stub(T.Stub):
    """Adds uploads, memberships and deactivation."""

    def __init__(self):
        super().__init__()
        self.media, self.broken, self.seen = {}, set(), []

    def api(self, method, path, body, token):
        self.seen.append((method, path, body))
        if token != T.TOKEN:
            return super().api(method, path, body, token)
        one = re.fullmatch(r'/_synapse/admin/v1/media/example\.test/([^/]+)', path)
        if one:
            if 'endpoint' in self.broken:
                return 404, {'errcode': 'M_UNRECOGNIZED'}
            if one[1] not in self.media:
                return 404, {'errcode': 'M_NOT_FOUND'}
            if method == 'DELETE' and 'file' not in self.broken:
                del self.media[one[1]]
                return 200, {}
            return 200, {'media_info': {'user_id': self.media[one[1]]}}
        uploads = re.fullmatch(r'/_synapse/admin/v1/users/(@[^/]+)/media', path)
        if uploads:
            if 'room' in self.broken:      # as if the purge had not held
                self.rooms[ROOM] = {'name': '', 'creator': OWNER, 'mark': {}, 'admins': {}, 'members': {}}
            mine = [key for key, user in self.media.items() if user == uploads[1]]
            if method == 'DELETE':
                gone = [] if 'uploads' in self.broken else mine[:2]      # a page at a time
                for key in gone:
                    del self.media[key]
                return 200, {'total': len(gone)}
            return 200, {'total': len(mine)}
        member = re.fullmatch(r'/_synapse/admin/v1/users/(@[^/]+)/memberships', path)
        if member:
            return 200, {'memberships': {r: room['members'][member[1]] for r, room in self.rooms.items()
                                         if room['members'].get(member[1]) in ('join', 'invite')}}
        name = path.rsplit('/', 1)[-1][1:].split(':')[0]
        if path.startswith('/_synapse/admin/v1/deactivate/'):
            self.changes.append((method, 'deactivate', name, body))
            if 'deactivate' not in self.broken:
                self.users[name]['deactivated'] = True
                if 'devices' not in self.broken:
                    self.devices.pop(name, None)
                for room in self.rooms.values():
                    room['members'].pop('@%s:example.test' % name, None)
            return 200, {}
        if path.endswith('/delete_devices') and 'devices' in self.broken:
            return 200, {}
        return super().api(method, path, body, token)


class Base(T.Base):
    def setUp(self):
        super().setUp()
        self.stub = Stub()
        self.server().setup()
        for name in ('helper', 'writer', 'alice'):
            self.stub.users[name] = {'admin': False}
        self.stub.devices = {'helper': {'D1': {'device_id': 'D1'}}, 'writer': {'D2': {'device_id': 'D2'}}}
        for room, bot in ((ROOM, BOT), (OTHER_ROOM, OTHER), (ODD, BOT)):
            self.stub.rooms[room] = {'name': '', 'creator': OWNER, 'mark': {}, 'admins': {},
                                     'members': {OWNER: 'join', bot: 'join'}}
        self.stub.media = {'own1': BOT, 'own2': BOT, 'own3': BOT, 'sent': OWNER, 'third': '@carol:example.test',
                           'theirs': OTHER, 'kept': OWNER}
        T.write(W + '/state/owner', 'alice\n')
        self.profiles({'helper': {'persona': 'research', 'profile': 'default', 'room': ROOM},
                       'writer': {'persona': 'writer', 'profile': 'default', 'room': OTHER_ROOM}})
        self.home = W + '/data/research_data/persona'
        self.list = self.home + '/platforms/matrix/haven/files.txt'
        os.makedirs(os.path.dirname(self.list))
        self.write_list('sent', 'own1', 'third', 'theirs', 'absent')

    def write_list(self, *ids, extra=''):
        T.write(self.list, ''.join('mxc://example.test/%s\n' % media_id for media_id in ids) + extra)

    def server(self):
        return mc.MA.Server(store=self.store, run=self.stub, sleep=lambda _: None)

    def tool(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = mc.main(list(argv), server=self.server())
        self.printed.append(out.getvalue())
        result = json.loads(out.getvalue())
        self.assertEqual(code, 0 if result['ok'] else 1)
        return result

    def queue(self):
        return self.tool('queue', 'helper', '--files', self.list)

    def only(self):
        row, = self.tool('run')['accounts']
        return row

    def read_json(self, path):
        with open(path) as handle:
            return json.load(handle)

    def rows(self):
        return self.read_json(W + '/state/profiles.json')['accounts']

    def record(self):
        return W + '/state/cleanup/helper.json'

    def clean(self):
        """What "done" promises, and that nothing else was touched."""
        self.assertEqual(sorted(self.stub.rooms), [ODD, OTHER_ROOM])
        self.assertEqual(sorted(self.stub.media), ['kept', 'theirs', 'third'])
        self.assertTrue(self.stub.users['helper']['deactivated'])
        self.assertFalse(self.stub.devices.get('helper'))
        self.assertEqual((list(self.rows()), os.path.exists(self.record())), (['writer'], False))
        self.assertEqual(self.stub.rooms[OTHER_ROOM]['members'], {OWNER: 'join', OTHER: 'join'})
        self.assertEqual((self.stub.devices['writer'], self.stub.users['writer']),
                         ({'D2': {'device_id': 'D2'}}, {'admin': False}))


class Cleanup(Base):
    def test_done_only_after_everything(self):
        queued = self.queue()
        self.assertEqual((queued['state'], queued['files'], queued['listed_files']), ('pending', 'read', 5))
        self.assertEqual((os.stat(W + '/state/cleanup').st_mode & 0o777, os.stat(self.record()).st_mode & 0o777),
                         (0o700, 0o600))
        self.assertEqual(self.tool('list')['accounts'][0]['name'], 'helper')
        shutil.rmtree(W + '/data/research_data')      # the persona is deleted before the server is cleaned
        self.assertEqual(self.only(), {'name': 'helper', 'state': 'done', 'files': 'read',
                                       'refused_files': 2, 'other_rooms': 1})
        self.clean()
        changes = [change for change in self.stub.changes if change[2] == 'helper']
        self.assertEqual([change[3] for change in changes], [{'locked': True}, {'erase': False}])
        self.assertNotIn('user_type', str(self.stub.seen))
        for media_id in ('sent', 'own1', 'third', 'theirs', T.TOKEN):
            self.assertNotIn(media_id, self.printed[-1])
        self.stub.argv.clear()
        self.assertEqual((self.tool('run'), self.tool('list'), self.stub.argv),      # nothing pending: no command
                         ({'ok': True, 'accounts': []}, {'ok': True, 'accounts': []}, []))

    def test_killed_after_every_request(self):
        start = self.stub.requests
        self.queue()
        self.assertEqual(self.only()['state'], 'done')
        total = self.stub.requests - start
        self.assertGreater(total, 20)
        for step in range(1, total + 1):
            self.setUp()
            self.queue()
            self.stub.die_after = self.stub.requests + step
            with self.assertRaises(T.Killed):
                self.tool('run')
            self.stub.die_after = None
            self.assertTrue(os.path.exists(self.record()), step)      # nothing is forgotten early
            self.assertIn('helper', self.rows(), step)
            self.assertEqual(self.only()['state'], 'done', step)
            self.clean()

    def test_an_interruption_while_forgetting(self):
        self.queue()
        real, mc.os.remove = mc.os.remove, lambda _: (_ for _ in ()).throw(T.Killed())
        try:
            with self.assertRaises(T.Killed):
                self.tool('run')
        finally:
            mc.os.remove = real
        self.assertTrue(os.path.exists(self.record()))
        self.stub.down = True      # already confirmed: the server is not needed again
        self.assertEqual(self.only()['state'], 'done')
        self.clean()

    def test_server_down_off_or_unhealthy(self):
        self.stub.down = True
        self.assertEqual(self.queue()['state'], 'pending')      # recording needs no server
        self.assertEqual(self.only()['error'], 'not_answering')
        self.stub.down = False
        for key, value, code in (('enabled', 'no', 'matrix_off'), ('directory', 'locked', 'directory_locked'),
                                 ('health', 'unhealthy', 'not_healthy')):
            old, self.stub.facts[key] = self.stub.facts[key], value
            self.assertEqual((self.only()['error'], self.tool('list')['accounts'][0]['error']), (code, code))
            self.stub.facts[key] = old
        with self.server().lock():
            self.assertEqual(self.only()['error'], 'busy')
        self.assertIn(ROOM, self.stub.rooms)
        self.assertEqual(len(self.stub.media), 7)
        self.assertEqual(self.only()['state'], 'done')

    def test_the_service_account_is_never_made(self):
        self.queue()
        self.store.clear()
        self.stub.ran.clear()
        self.assertEqual(self.only()['error'], 'not_set_up')
        self.assertEqual((set(self.stub.ran), self.store), ({'facts'}, {}))

    def test_each_check_that_fails_keeps_the_entry(self):
        for broken, code in (('deactivate', 'still_active'), ('devices', 'devices_left'), ('uploads', 'uploads_left'),
                             ('file', 'file_left'), ('endpoint', 'server_error'), ('purge', 'delete_failed'),
                             ('unfinished', 'delete_unfinished'), ('room', 'room_left')):
            self.setUp()
            self.queue()
            self.stub.broken.add(broken)
            self.stub.purge = {'purge': 'failed', 'unfinished': 'active'}.get(broken, 'complete')
            row = self.only()
            self.assertEqual((row['state'], row['error']), ('pending', code), broken)
            self.assertIn('helper', self.rows())
            self.assertTrue(os.path.exists(self.record()))
            self.stub.broken.clear()
            self.stub.purge, self.stub.tasks = 'complete', {}
            self.assertEqual(self.only()['state'], 'done', broken)
            self.clean()

    def test_records_that_would_harm_someone_else(self):
        self.queue()
        self.stub.users['helper']['admin'] = True
        self.assertEqual(self.only()['error'], 'not_a_persona_account')
        self.stub.users['helper']['admin'] = False
        self.profiles({'helper': {'persona': 'research', 'profile': 'default', 'room': ROOM},
                       'writer': {'persona': 'writer', 'profile': 'default', 'room': ROOM}})
        self.assertEqual(self.only()['error'], 'room_shared')
        self.assertEqual((len(self.stub.rooms), len(self.stub.media), self.stub.changes), (3, 7, []))
        for name, code in (('alice', 'unknown_account'), ('nobody', 'unknown_account')):
            self.assertEqual(self.tool('queue', name)['error'], code)
        self.profiles({'alice': {'persona': 'research', 'profile': 'default'}})
        self.assertEqual(self.tool('queue', 'alice')['error'], 'not_a_persona_account')
        for argv in (('queue',), ('run', 'helper'), ('list', '--files', 'x'), ('purge',)):
            self.assertEqual(self.tool(*argv)['error'], 'usage')

    def test_without_an_owner_the_list_waits(self):
        self.queue()
        os.remove(W + '/state/owner')
        row = self.only()
        self.assertEqual((row['error'], row['listed_files'], row['refused_files']), ('owner_not_set', 5, 0))
        self.assertIn('sent', self.stub.media)

    def test_an_account_that_was_never_made(self):
        self.profiles({'ghost': {'persona': 'research', 'profile': 'default'}})
        self.assertEqual(self.tool('queue', 'ghost')['files'], 'none')
        self.assertEqual(self.only()['state'], 'done')
        self.assertEqual((self.rows(), self.stub.changes), ({}, []))      # the PUT would have created it

    def test_a_damaged_record_refuses(self):
        self.queue()
        good = self.read_json(self.record())
        for bad in ('{', '[]', dict(good, version=2), dict(good, listed=['../x']), dict(good, room='x'),
                    dict(good, confirmed='no'), dict(good, extra=1)):
            T.write(self.record(), bad if isinstance(bad, str) else json.dumps(bad))
            self.assertEqual(self.tool('list')['error'], 'record_unreadable', bad)
            self.assertEqual(self.only()['error'], 'record_unreadable')
        os.remove(self.record())
        os.symlink('/dev/null', self.record())
        self.assertEqual(self.tool('list')['error'], 'record_unreadable')
        os.remove(self.record())
        T.write(W + '/state/profiles.json', '{')
        self.assertEqual(self.tool('queue', 'helper')['error'], 'record_unreadable')
        self.assertEqual(self.stub.changes, [])


class FileList(Base):
    """files.txt is written by the persona."""

    def read(self, path=None):
        return mc.read_list(path or self.list, 'research', 'example.test')

    def test_only_this_server_and_only_well_formed(self):
        self.write_list('a_b-C9', 'a_b-C9', extra='mxc://elsewhere.test/x\nmxc://example.test/../x\n\n'
                        'mxc://example.test/%s\nmxc://example.test/x y\n\x00\n' % ('a' * 256))
        self.assertEqual(self.read(), (['a_b-C9'], 5))

    def test_what_is_never_read(self):
        real = self.list + '.real'
        os.rename(self.list, real)
        self.assertIsNone(self.read())      # missing
        os.symlink(real, self.list)
        self.assertIsNone(self.read())
        os.remove(self.list)
        os.link(real, self.list)
        self.assertIsNone(self.read())
        os.remove(self.list)
        os.mkfifo(self.list)
        self.assertIsNone(self.read())      # and does not hang
        os.remove(self.list)
        os.mkdir(self.list)
        self.assertIsNone(self.read())
        os.rmdir(self.list)
        os.rename(real, self.list)
        self.assertEqual(len(self.read()[0]), 5)
        for below in ('/platforms', ''):      # a link for a parent, and for the persona's directory itself
            target = self.home + below if below else W + '/data/research_data'
            os.rename(target, target + '.real')
            os.symlink(target + '.real', target)
            self.assertIsNone(self.read(), target)
            os.remove(target)
            os.rename(target + '.real', target)
        for path in (self.list.replace('/persona/', '/persona/../persona/'), 'data/research_data/x/files.txt',
                     W + '/state/owner', self.home + '\x00'):
            self.assertIsNone(self.read(path), path)
        T.write(self.list, 'x' * (mc.MAX_LIST_BYTES + 1))
        self.assertIsNone(self.read())
        T.write(self.list, 'x\n' * (mc.MAX_LINES + 1))
        self.assertIsNone(self.read())

    def test_unread_is_recorded_and_shown(self):
        os.remove(self.list)
        os.symlink(W + '/state/owner', self.list)
        self.assertEqual(self.queue()['files'], 'unread')
        row = self.only()
        self.assertEqual((row['state'], row['files']), ('done', 'unread'))
        self.assertIn('sent', self.stub.media)


class Persona(Base):
    """The verbs persona-delete.sh, -archive.sh and -restore.sh use: every account of one persona."""

    ARCHIVE = 'research-20261219T120000Z'
    HELD = W + '/state/held'

    def setUp(self):
        super().setUp()
        self.stub.users['second'] = {'admin': False}
        self.stub.devices['second'] = {'D3': {'device_id': 'D3'}}
        self.stub.media.update({'w1': '@second:example.test'})
        self.profiles(dict(self.rows(), second={'persona': 'research', 'profile': 'work'}))
        folder = self.home + '/profiles/work/platforms/matrix/haven'
        os.makedirs(folder)
        T.write(folder + '/files.txt', 'mxc://example.test/w1\n')
        self.stub.changes.clear()

    def plain(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = mc.main(list(argv), server=self.server())
        self.printed.append(out.getvalue())
        self.assertEqual(code, 0, out.getvalue())
        for secret in ('sent', 'own1', 'w1', 'third', T.TOKEN, 'mxc:'):
            self.assertNotIn(secret, out.getvalue())
        return out.getvalue().splitlines()

    def archive(self, name=None):
        return self.plain('archive', name or self.ARCHIVE, '--data', W + '/data/research_data')

    def delete(self):
        tokens, = self.plain('delete', self.ARCHIVE) or ['']
        shutil.rmtree(W + '/data/research_data', ignore_errors=True)      # the local delete
        return self.plain('finish', *tokens.split()) if tokens else []

    def locked(self):
        return {name: bool(self.stub.users[name].get('locked')) for name in ('helper', 'second', 'writer')}

    def marks(self):
        return {name: row.get('archive') for name, row in self.rows().items()}

    def all_gone(self):
        self.assertEqual(sorted(self.stub.media), ['kept', 'theirs', 'third'])
        self.assertEqual(list(self.rows()), ['writer'])
        self.assertEqual((mc.names(), mc.names(mc.HELD)), ([], []))
        for name in ('helper', 'second'):
            self.assertTrue(self.stub.users[name]['deactivated'], name)
        self.assertNotIn('deactivated', self.stub.users['writer'])
        self.assertEqual(self.locked()['writer'], False)
        self.assertIn(OTHER_ROOM, self.stub.rooms)
        self.assertIn('D2', self.stub.devices['writer'])

    def test_no_account_no_command(self):
        self.profiles({'writer': {'persona': 'writer', 'profile': 'default'}})
        self.stub.argv.clear()
        for verb in (('check',), ('delete', self.ARCHIVE), ('restore', self.ARCHIVE)):
            self.assertEqual(self.plain(*verb), [])
        self.assertEqual(self.archive(), [])
        self.assertEqual((self.stub.argv, mc.names(mc.HELD)), ([], []))

    def test_archive_locks_and_restore_unlocks(self):
        self.assertEqual(self.archive(), ['matrix accounts: locked (accounts=2 unread=0)'])
        self.assertEqual(self.locked(), {'helper': True, 'second': True, 'writer': False})
        self.assertEqual(self.marks(), {'helper': self.ARCHIVE, 'second': self.ARCHIVE, 'writer': None})
        self.assertEqual(sorted(self.stub.devices), ['helper', 'second', 'writer'])      # still signed in
        self.assertEqual((os.stat(self.HELD).st_mode & 0o777, os.stat(self.HELD + '/helper.json').st_mode & 0o777),
                         (0o700, 0o600))
        self.stub.argv.clear()
        self.assertEqual((self.tool('run')['accounts'], self.stub.argv), ([], []))      # confirmed: no command
        self.assertEqual(self.plain('restore', self.ARCHIVE), ['matrix accounts: unlocked (accounts=2)'])
        self.assertEqual(self.locked(), {'helper': False, 'second': False, 'writer': False})
        self.assertEqual((set(self.marks().values()), mc.names(mc.HELD), mc.names()), ({None}, [], []))
        self.assertEqual(sorted(self.stub.devices), ['helper', 'second', 'writer'])
        self.assertEqual(self.stub.changes and {tuple(c[3]) for c in self.stub.changes}, {('locked',)})

    def test_archived_delete_uses_what_the_archive_kept(self):
        self.archive()
        shutil.rmtree(W + '/data/research_data')      # locked: nothing can be read any more
        self.assertEqual(self.delete(), ['server cleanup: done (accounts=2 unread=0 refused_files=2 other_rooms=1)'])
        self.all_gone()

    def test_a_new_persona_with_the_name_gets_nothing(self):
        self.archive()
        record = mc.importlib.util.spec_from_file_location('matrix_record', os.path.join(HERE, 'matrix_record.py'))
        module = mc.importlib.util.module_from_spec(record)
        record.loader.exec_module(module)
        module.OWNER_UID = os.geteuid()
        self.assertEqual((module.connected('research'), module.connected('writer')), (False, True))
        # Its own delete, and a restore of another archive of the name, leave these accounts alone.
        other = 'research-20261220T120000Z'
        self.assertEqual((self.archive(other), self.plain('delete', other), self.plain('restore', other)),
                         ([], [], []))
        self.assertEqual(self.locked(), {'helper': True, 'second': True, 'writer': False})
        self.assertEqual(self.marks()['helper'], self.ARCHIVE)
        self.plain('restore', self.ARCHIVE)
        self.assertEqual(module.connected('research'), True)

    def test_server_down_or_off_is_pending_and_retried(self):
        for key, value in (('down', True), ('enabled', 'no')):
            self.setUp()
            old = dict(self.stub.facts)
            if key == 'down':
                self.stub.down = True
            else:
                self.stub.facts[key] = value
            self.assertEqual(self.archive(),
                             ['matrix accounts: lock pending, retried while Matrix is on (accounts=2 unread=0)'])
            self.assertEqual([row['lock'] for row in self.tool('list')['locks']], ['locked', 'locked'])
            self.stub.down, self.stub.facts = False, old
            self.assertEqual([row['state'] for row in self.tool('run')['accounts']], ['done', 'done'])
            self.assertEqual(self.locked()['helper'], True)
            self.stub.down = True
            self.assertEqual(self.plain('restore', self.ARCHIVE),
                             ['matrix accounts: unlock pending, retried while Matrix is on (accounts=2)'])
            self.assertEqual([row['lock'] for row in self.tool('list')['locks']], ['unlocked', 'unlocked'])
            self.stub.down = False
            self.tool('run')
            self.assertEqual((self.locked()['helper'], mc.names(mc.HELD)), (False, []))
            self.stub.down = True
            lines = self.delete() if self.archive() else []
            self.assertEqual(lines, ['server cleanup: pending (accounts=2 unread=0 refused_files=0 other_rooms=0)'])
            self.stub.down = False
            self.assertEqual([row['state'] for row in self.tool('run')['accounts']], ['done', 'done'])
            self.all_gone()

    def test_unsafe_file_list_is_counted_not_followed(self):
        os.remove(self.list)
        os.symlink(W + '/state/owner', self.list)
        self.assertEqual(self.archive(), ['matrix accounts: locked (accounts=2 unread=1)'])
        self.assertEqual(self.delete()[0].split(' (')[1].split()[1], 'unread=1')
        self.assertIn('sent', self.stub.media)

    def test_an_unreadable_record_refuses(self):
        T.write(W + '/state/profiles.json', '{')
        for verb in (('check',), ('delete', self.ARCHIVE), ('restore', self.ARCHIVE),
                     ('archive', self.ARCHIVE, '--data', W + '/data/research_data')):
            self.assertEqual(self.tool(*verb)['error'], 'record_unreadable', verb)
        self.assertEqual(self.stub.changes, [])
        for verb in (('delete', 'research'), ('archive', self.ARCHIVE), ('finish',), ('finish', 'x'), ('restore',)):
            self.assertEqual(self.tool(*verb)['error'], 'usage', verb)

    def test_an_account_the_server_no_longer_has(self):
        self.archive()
        del self.stub.users['second']
        self.assertEqual(self.plain('restore', self.ARCHIVE),
                         ['matrix accounts: unlocked (accounts=1)', 'matrix accounts: connect again: second'])
        self.assertEqual(mc.names(mc.HELD), [])

    def test_a_busy_lock_is_waited_for(self):
        held = self.server().lock()
        held.__enter__()
        server = self.server()
        server.sleep = lambda _: held.__exit__(None, None, None)
        self.assertEqual(mc.discard(server, self.ARCHIVE), [])

    def test_killed_at_every_request_then_run_again(self):
        """A kill during archive, delete or restore; the same action again finishes and forgets nothing."""
        def steps(action):
            before = self.stub.requests
            action()
            return self.stub.requests - before

        def killed(action, step):
            self.stub.die_after = self.stub.requests + step
            with self.assertRaises(T.Killed):
                action()
            self.stub.die_after = None

        for prepare, action, check in (
                (lambda: None, self.archive, lambda: self.assertEqual(
                    (self.locked()['helper'], self.locked()['second']), (True, True))),
                (self.archive, lambda: self.plain('restore', self.ARCHIVE), lambda: self.assertEqual(
                    (self.locked()['helper'], self.locked()['second'], mc.names(mc.HELD)), (False, False, []))),
                (self.archive, self.delete, self.all_gone)):
            self.setUp()
            prepare()
            total = steps(action)
            self.assertGreater(total, 3)
            for step in range(1, total + 1):
                self.setUp()
                prepare()
                killed(action, step)
                for name in ('helper', 'second'):      # nothing is forgotten early
                    self.assertTrue(name in self.rows() or self.stub.users[name].get('deactivated'), step)
                action()
                self.plain('run')
                check()

    def test_killed_between_the_record_writes(self):
        for verb, action in (('archive', self.archive), ('delete', self.delete),
                             ('restore', lambda: self.plain('restore', self.ARCHIVE))):
            for count in range(1, 9):
                self.setUp()
                if verb != 'archive':
                    self.archive()
                real, left = mc.MA.save, [count]

                def save(path, text):
                    left[0] -= 1
                    if not left[0]:
                        raise T.Killed()
                    real(path, text)

                mc.MA.save = save
                try:
                    action()
                except T.Killed:
                    pass
                finally:
                    mc.MA.save = real
                action()
                self.plain('run')
                if verb == 'delete':
                    self.all_gone()
                else:
                    self.assertEqual(self.locked()['helper'], verb == 'archive', (verb, count))
                    self.assertEqual(self.marks()['helper'], self.ARCHIVE if verb == 'archive' else None)


if __name__ == '__main__':
    try:
        unittest.main()
    finally:
        shutil.rmtree(W, ignore_errors=True)
