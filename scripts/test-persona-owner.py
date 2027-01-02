#!/usr/bin/env python3
"""Offline tests for scripts/persona-owner.py (#684): real declarations and record files, the stub Matrix
server and fake Hermes of test-persona-matrix.py, and a stand-in for Kanidm. No root, Docker or network."""
import collections
import ast
import contextlib
import importlib.util
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
OWN = os.path.realpath(tempfile.mkdtemp())
os.environ.update(HAVEN_OWNER_TEST='1', HAVEN_OWNER_STATE=OWN + '/owners/state.json',
                  HAVEN_OWNER_MAP=OWN + '/access/map.json', HAVEN_OWNER_TTY=OWN + '/tty')


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


P = load('persona_matrix_tests', 'test-persona-matrix.py')      # sets the Matrix test environment
pm, T, W = P.pm, P.T, P.W
OW = pm.OWNERS
Server = pm.MA.Server

ALICE, BOB, CAROL = ('%s-0000-4000-8000-000000000000' % (c * 8) for c in 'abc')
PEOPLE = {'alice': (ALICE, {'haven_admins'}), 'bob': (BOB, {'haven_users'}), 'carol': (CAROL, set())}
ARCHIVE = 'old-20260101T000000Z'


class Base(P.Base):
    def setUp(self):
        super().setUp()
        os.umask(0o022)      # main() leaves a stricter one behind
        shutil.rmtree(OWN, ignore_errors=True)
        os.makedirs(OWN + '/access')
        shutil.rmtree(W + '/personas', ignore_errors=True)
        for persona in ('research', 'writer'):
            self.declare(persona)
        self.archived = W + '/data/persona-archive/%s/old.env' % ARCHIVE
        shutil.rmtree(W + '/data/persona-archive', ignore_errors=True)
        os.makedirs(os.path.dirname(self.archived), mode=0o700)
        self.declare('old', path=self.archived, apps='')
        self.domain = 'example.test'
        self.word = None
        self.stub.users['bob-chat'] = {'admin': False}
        for target, name, value in (
                (OW, '_settings', lambda: {'data': W + '/data', 'domain': self.domain, 'base': '0'}),
                (OW, '_person', self.person), (OW, '_load_module', self.module),
                (pm.MA, 'Server', self.server), (pm, 'Host', lambda: self.host)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    real_load = staticmethod(OW._load_module)

    def module(self, name, file):
        if file == 'persona-matrix.py':
            return pm
        if file == 'matrix-admin.py':
            return pm.MA
        return self.real_load(name, file)

    def server(self):
        return Server(store=self.store, run=self.stub, sleep=lambda _: None)

    def person(self, name):
        if name not in PEOPLE:
            raise OW._Refused('no such person')
        return PEOPLE[name]

    def declare(self, persona, owner=None, path=None, apps='hermes'):
        path = path or W + '/personas/%s.env' % persona
        os.makedirs(os.path.dirname(path), exist_ok=True)
        text = 'PERSONA_ID=%s\nPERSONA_APPS=%s\nPERSONA_INTERNET=false\n' % (persona, apps)
        T.write(path, text + ('' if owner is None else 'PERSONA_OWNER=%s\n' % owner))
        os.chmod(path, 0o600)

    def declaration(self, persona='research'):
        return self.read(W + '/personas/%s.env' % persona)

    def owner(self, *argv, typed=None):
        word = typed or (argv[1] if argv[0] == 'assign' else argv[1] if len(argv) > 1 else '')
        T.write(OW.TTY, word + '\n')
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = OW._main(list(argv))
        self.printed.append(out.getvalue())
        return code, out.getvalue()

    def ok(self, *argv, **more):
        code, out = self.owner(*argv, **more)
        self.assertEqual(code, 0, out)
        return out

    def refused(self, text, *argv, **more):
        before = self.snapshot()
        code, out = self.owner(*argv, **more)
        self.assertEqual(code, 2, out)
        self.assertIn(text, out)
        self.assertEqual(self.snapshot(), before)

    def snapshot(self):
        """Every declaration and record, byte for byte."""
        found = {}
        for top in (W + '/personas', W + '/data/persona-archive', OWN + '/owners', W + '/state'):
            for folder, _dirs, files in os.walk(top):
                for name in files:
                    with open(os.path.join(folder, name), 'rb') as handle:
                        found[os.path.join(folder, name)] = handle.read()
        return found

    def state(self):
        return json.loads(self.read(OW.STATE))

    def hosts(self):
        return json.loads(self.read(OW.MAP))['hosts']

    def apps(self):
        made = json.loads(self.read(os.path.join(os.path.dirname(OW.MAP), 'apps.json')))
        self.assertEqual((sorted(made), made['version']), (['apps', 'version'], 1))
        return made['apps']

    def map_owner(self):
        made = json.loads(self.read(OW.MAP))
        self.assertEqual((sorted(made), made['version']), (['hosts', 'owner', 'version'], 2))
        return made['owner']


class Assign(Base):
    def test_everything_goes_to_the_owner_of_haven_once(self):
        self.assertEqual(self.owner('check')[0], 3)
        out = self.ok('assign', 'alice')
        for text in ('Person: alice', ALICE, 'Personas to give them: 2', 'Archives to give them: 1'):
            self.assertIn(text, out)
        line = 'PERSONA_OWNER=%s\n' % ALICE
        self.assertEqual(self.declaration(), 'PERSONA_ID=research\nPERSONA_APPS=hermes\nPERSONA_INTERNET=false\n' + line)
        self.assertTrue(self.read(self.archived).endswith(line))
        self.assertEqual(os.stat(W + '/personas/research.env').st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(OW.STATE).st_mode & 0o777, 0o600)
        self.assertEqual(self.owner('check')[0], 0)
        before, stamp = self.snapshot(), os.stat(W + '/personas/research.env').st_mtime_ns
        self.assertIn('Nothing changed', self.ok('assign', 'alice', typed='nothing is asked'))
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(os.stat(W + '/personas/research.env').st_mtime_ns, stamp)
        self.assertEqual(self.ok('first'), ALICE + '\n')

    def test_it_can_only_be_the_confirmed_admin(self):
        self.refused('not a Haven admin', 'assign', 'bob')
        self.refused('no such person', 'assign', 'mallory')
        self.refused('not confirmed', 'assign', 'alice', typed='bob')
        os.remove(OW.TTY)
        os.mkdir(OW.TTY)
        with mock.patch.object(OW, '_confirm', side_effect=OW._Refused('run this in a terminal')):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                self.assertEqual(OW._main(['assign', 'alice']), 2)
        self.assertFalse(os.path.exists(OW.STATE))
        os.rmdir(OW.TTY)
        self.ok('assign', 'alice')
        PEOPLE['dora'] = (CAROL, {'haven_admins'})
        self.addCleanup(PEOPLE.pop, 'dora')
        self.declare('writer')
        self.refused('another person is recorded', 'assign', 'dora')

    def test_malformed_owners_are_reported_left_and_mean_nobody(self):
        for bad in ('', 'alice', '*', ALICE.upper(), ALICE + '\nPERSONA_OWNER=' + BOB):
            self.declare('research', bad)
            self.assertIs(OW._owner(W + '/personas/research.env'), False, repr(bad))
        self.declare('research', 'anyone')
        out = self.ok('assign', 'alice')
        self.assertIn('persona research: its owner line is malformed', out)
        self.assertIn('PERSONA_OWNER=anyone', self.declaration())
        code, out = self.owner('check')
        self.assertEqual((code, out), (1, 'persona research\n'))
        self.assertIn('persona research: MALFORMED owner', self.ok('status'))
        self.assertIsNone(self.hosts()['research-hermes.example.test']['owner'])
        self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), 'no_owner')
        self.declare('writer')
        self.assertEqual(self.owner('check')[1], 'persona research, persona writer\n')

    def test_links_and_unsafe_files_are_never_followed_or_trusted(self):
        os.rename(W + '/personas/research.env', W + '/elsewhere')
        os.symlink(W + '/elsewhere', W + '/personas/research.env')
        kept = self.read(W + '/elsewhere')
        self.ok('assign', 'alice')
        self.assertEqual(self.read(W + '/elsewhere'), kept)
        self.assertEqual(self.owner('check')[0], 1)
        with mock.patch.object(OW.os, 'fstat', T.writable_by_others):      # a record others could change
            self.assertEqual(self.owner('check')[0], 2)
            self.assertEqual(self.error('add', 'writer', 'default', 'writer', '--restart'), 'record_unreadable')
            self.assertEqual(self.owner('map')[0], 2)
        self.assertFalse(os.path.exists(OW.MAP))      # no map rather than an old one

    def test_a_damaged_record_refuses(self):
        self.ok('assign', 'alice')
        good = self.state()
        for bad in ('{', '[]', json.dumps(dict(good, first='alice')), json.dumps(dict(good, people={BOB: '../x'})),
                    json.dumps(dict(good, moves={'research': {'from': ALICE}}))):
            T.write(OW.STATE, bad)
            self.assertEqual(self.owner('status')[0], 2, bad)


class Matrix(Base):
    def test_existing_pairings_are_untouched_and_the_owner_of_haven_stays_the_pin(self):
        self.add()      # before any owner, as today
        before, steps = self.read(W + '/state/profiles.json'), list(self.host.done)
        env = self.env()
        self.ok('assign', 'alice')
        self.assertEqual((self.read(W + '/state/profiles.json'), self.host.done, self.env()), (before, steps, env))
        self.connected('research')
        self.add('work', 'research-work')
        self.assertEqual(self.env('work')['MATRIX_ALLOWED_USERS'], P.OWNER)

    def test_an_owner_without_the_record_is_not_the_one_account_for_all(self):
        self.declare('research', BOB)
        self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), 'no_owner')

    def test_links(self):
        self.ok('assign', 'alice')
        self.declare('research', BOB)
        self.assertEqual(self.error('add', 'research', 'default', 'research', '--restart'), 'no_linked_account')
        self.add('default', 'writer', 'writer')
        self.refused('marked as theirs', 'link', 'alice', 'bob-chat')
        self.refused('not a Haven person', 'link', 'carol', 'bob-chat')
        self.refused('Matrix refused', 'link', 'bob', 'writer')      # a persona's account
        self.refused('Matrix refused', 'link', 'bob', 'nobody')
        self.refused('another person', 'link', 'bob', 'alice')
        self.ok('link', 'bob', 'bob-chat')
        self.assertIn('Already', self.ok('link', 'bob', 'bob-chat'))
        self.stub.users['other'] = {'admin': False}
        self.assertIn('must accept', self.ok('link', 'bob', 'other'))
        self.assertEqual(self.state()['people'], {BOB: 'bob-chat'})     # nothing changed yet
        self.assertEqual(self.error('add', 'writer', 'work', 'bob-chat', '--restart'), 'name_taken')
        self.add()
        self.assertEqual(self.env()['MATRIX_ALLOWED_USERS'], '@bob-chat:example.test')

    def test_a_changed_link_waits_for_that_person_and_then_ends_their_pairings(self):
        self.ok('assign', 'alice')
        self.ok('link', 'bob', 'bob-chat')
        self.declare('research', BOB)
        self.add('default', 'research', 'research')
        self.stub.users['other'] = {'admin': False}
        self.ok('link', 'bob', 'other')
        self.refused('no changed Matrix account', 'answer-link', ALICE, 'yes', 'other', '--restart')    # not theirs
        for answer in ('yes', 'no'):      # they saw a proposal that has since been replaced
            self.refused('is no longer the one', 'answer-link', BOB, answer, 'older', '--restart')
        self.assertIn('Declined', self.ok('answer-link', BOB, 'no', 'other', '--restart'))
        self.assertEqual(self.env()['MATRIX_ALLOWED_USERS'], '@bob-chat:example.test')
        self.refused('no changed Matrix account', 'answer-link', BOB, 'yes', 'other', '--restart')
        self.ok('link', 'bob', 'other')
        self.assertIn('Accepted', self.ok('answer-link', BOB, 'yes', 'other', '--restart'))
        self.assertEqual(self.state()['people'], {BOB: 'other'})
        self.assertNotIn('MATRIX_ALLOWED_USERS', self.env())
        self.add('default', 'research', 'research')
        self.assertEqual(self.env()['MATRIX_ALLOWED_USERS'], '@other:example.test')

    def test_disabling_locks_the_linked_account_and_enabling_unlocks_only_what_haven_locked(self):
        self.ok('assign', 'alice')
        self.ok('link', 'bob', 'bob-chat')
        locked = lambda: bool(self.stub.users['bob-chat'].get('locked'))
        self.assertIn('No account', self.ok('lock-matrix', CAROL))
        self.assertIn('Locked', self.ok('lock-matrix', BOB))
        self.assertTrue(locked())
        self.assertIn('Locked', self.ok('lock-matrix', BOB))        # again is harmless
        self.assertIn('Unlocked', self.ok('unlock-matrix', BOB))
        self.assertFalse(locked())
        self.stub.users['bob-chat']['locked'] = True                # by an admin, on the Matrix page
        self.assertIn('not by Haven', self.ok('lock-matrix', BOB))
        self.assertIn('No account', self.ok('unlock-matrix', BOB))
        self.assertTrue(locked())

    def test_a_lock_that_matrix_does_not_confirm_says_so_and_is_still_undone_later(self):
        self.ok('assign', 'alice')
        self.ok('link', 'bob', 'bob-chat')
        with mock.patch.object(pm.MA.Accounts, 'enable', lambda *_: None):
            code, out = self.owner('lock-matrix', BOB)
        self.assertEqual(code, 2, out)
        self.assertIn('did not confirm', out)
        self.assertEqual(json.loads(self.read(os.path.join(os.path.dirname(OW.STATE), OW.LOCKS))), {BOB: 'bob-chat'})
        self.assertIn('Unlocked', self.ok('unlock-matrix', BOB))

    def test_two_owners_each_persona_invites_and_obeys_only_its_own_owner(self):
        """#687: Bob owns research and Alice owns writer. While its owner has no linked account, writer
        is refused: it is never given Alice's or Bob's."""
        self.ok('assign', 'alice')
        self.ok('link', 'bob', 'bob-chat')
        self.declare('research', BOB)
        self.add('default', 'research', 'research')
        self.declare('writer', CAROL)
        before = sorted(self.stub.users), len(self.stub.rooms)
        self.assertEqual(self.error('add', 'writer', 'default', 'writer', '--restart'), 'no_linked_account')
        self.assertEqual((sorted(self.stub.users), len(self.stub.rooms)), before)
        self.declare('writer', ALICE)
        self.add('default', 'writer', 'writer')
        for persona, owner, other in (('research', '@bob-chat:example.test', P.OWNER),
                                      ('writer', P.OWNER, '@bob-chat:example.test')):
            env = self.env(persona=persona)
            room = self.stub.rooms[env['MATRIX_ALLOWED_ROOMS']]['request']
            self.assertEqual(room['invite'], [owner, '@%s:example.test' % persona])
            self.assertEqual(env['MATRIX_ALLOWED_USERS'], owner)
            self.assertNotIn(other, json.dumps([room, env]))

    def test_cleanup_deletes_the_uploads_of_the_personas_own_owner(self):
        self.ok('assign', 'alice')
        self.ok('link', 'bob', 'bob-chat')
        self.declare('research', BOB)
        self.add()
        pm.MC.queue(self.server(), 'research')
        self.assertEqual(pm.MC.load('research')['uploader'], 'bob-chat')
        self.add('default', 'writer', 'writer')
        pm.MC.queue(self.server(), 'writer')
        self.assertNotIn('uploader', pm.MC.load('writer'))


class Earlier(Base):
    def test_an_accepted_change_records_the_account_before_it(self):
        self.ok('assign', 'alice')
        self.ok('link', 'bob', 'bob-chat')
        self.stub.users['other'] = {'admin': False}
        self.ok('link', 'bob', 'other')
        self.ok('answer-link', BOB, 'yes', 'other', '--restart')
        self.assertEqual(OW._earlier(), {BOB: ['bob-chat']})
        with self.assertRaisesRegex(OW._Refused, "another person"):
            OW._free(OW._load_module('haven_matrix_admin', 'matrix-admin.py'), self.state(), ALICE, 'bob-chat')


class OneDefinitionEach(unittest.TestCase):
    def test_nothing_in_the_owner_tool_is_defined_twice(self):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'persona-owner.py')) as source:
            body = ast.parse(source.read()).body
        names = [node.name for node in body if isinstance(node, (ast.FunctionDef, ast.ClassDef))]
        names += [target.id for node in body if isinstance(node, ast.Assign)
                  for target in node.targets if isinstance(target, ast.Name)]
        self.assertEqual([name for name, count in collections.Counter(names).items() if count > 1], [])


class Move(Base):
    def setUp(self):
        super().setUp()
        self.add()
        self.ok('assign', 'alice')
        self.ok('link', 'bob', 'bob-chat')
        self.room = self.rows()['research']['room']

    def test_a_move_that_is_not_accepted_changes_nothing(self):
        declaration, record, env = self.declaration(), self.read(W + '/state/profiles.json'), self.env()
        steps = list(self.host.done)
        self.assertIn('Nothing has changed', self.ok('move', 'research', 'bob'))
        self.assertEqual((self.declaration(), self.read(W + '/state/profiles.json'), self.env(), self.host.done),
                         (declaration, record, env, steps))
        self.assertEqual(self.hosts()['research-hermes.example.test']['owner'], ALICE)
        self.refused('does not own', 'accept', 'research', 'bob', '--restart', typed='research')
        self.refused('not confirmed', 'accept', 'research', 'alice', '--restart', typed='no')
        self.refused('add --restart', 'accept', 'research', 'alice', typed='research')
        self.assertEqual(self.env(), env)
        self.ok('cancel', 'research')
        self.refused('no move', 'accept', 'research', 'alice', '--restart', typed='research')

    def test_refusals(self):
        self.refused('already owns', 'move', 'research', 'alice')
        self.refused('not a Haven person', 'move', 'research', 'carol')
        self.refused('no declared persona', 'move', 'old', 'bob')
        self.declare('writer', 'junk')
        self.refused('cannot take it over', 'move', 'writer', 'bob')
        self.ok('move', 'research', 'bob')
        self.host.state = 'locked'
        self.refused('persona_locked', 'accept', 'research', 'alice', '--restart', typed='research')

    def test_acceptance_ends_the_pairing_and_the_new_owner_starts_over(self):
        for name in ('pin.json', 'pairing.json'):
            os.makedirs(self.home() + '/platforms/matrix/haven', exist_ok=True)
            T.write(self.home() + '/platforms/matrix/haven/' + name, '{}')
        self.ok('move', 'research', 'bob')
        self.ok('accept', 'research', 'alice', '--restart', typed='research')
        self.assertIn('PERSONA_OWNER=' + BOB, self.declaration())
        self.assertEqual((self.state()['moves'], self.hosts()['research-hermes.example.test']['owner']), ({}, BOB))
        row = self.rows()['research']
        self.assertEqual((row['state'], row.get('room')), ('disconnected', None))
        self.assertTrue(self.stub.users['research']['locked'])
        self.assertNotIn(self.room, self.stub.rooms)
        self.assertEqual(self.env(), {})
        self.assertFalse(os.path.exists(self.home() + '/platforms/matrix/haven/pin.json'))
        self.assertFalse(os.path.exists(self.store_file('access-token')))
        self.assertIn('drop research default', self.host.done)
        self.add()
        room = self.rows()['research']['room']
        self.assertNotEqual(room, self.room)
        members = self.stub.rooms[room]['members']
        self.assertEqual((members['@bob-chat:example.test'], members.get(P.OWNER)), ('join', None))
        self.assertEqual(self.env()['MATRIX_ALLOWED_USERS'], '@bob-chat:example.test')

    def test_an_interrupted_move_leaves_no_map_rather_than_the_old_one(self):
        self.ok('move', 'research', 'bob')
        with mock.patch.object(OW, '_set_owner', side_effect=KeyboardInterrupt):
            self.assertEqual(self.owner('accept', 'research', 'alice', '--restart', typed='research')[0], 2)
        self.assertFalse(os.path.exists(OW.MAP))

    def test_a_pairing_that_cannot_be_ended_keeps_the_owner_and_can_be_run_again(self):
        self.ok('move', 'research', 'bob')
        declaration = self.declaration()
        self.host.fail = 'drop'
        code, out = self.owner('accept', 'research', 'alice', '--restart', typed='research')
        self.assertEqual(code, 2, out)
        self.assertEqual(self.declaration(), declaration)
        self.host.fail = None
        self.ok('accept', 'research', 'alice', '--restart', typed='research')
        self.assertIn('PERSONA_OWNER=' + BOB, self.declaration())


class Map(Base):
    def test_the_apps_of_each_persona_are_listed_beside_the_map(self):
        """#691: for the hub's list. The map itself keeps its form, so an older release still reads it."""
        self.ok('assign', 'alice')
        self.assertEqual(self.apps(), {'research': ['hermes'], 'writer': ['hermes']})
        self.declare('research', ALICE, apps='hermes,files,sample-web')
        self.declare('writer', ALICE, apps='')
        self.ok('map')
        self.assertEqual(self.apps(), {'research': ['hermes', 'files', 'sample'], 'writer': []})
        path = os.path.join(os.path.dirname(OW.MAP), 'apps.json')
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o640)
        with mock.patch.object(OW, '_routes', side_effect=OSError):
            self.assertEqual(self.owner('map')[0], 2)
        self.assertEqual((os.path.exists(path), os.path.exists(OW.MAP)), (False, False))

    def test_the_owner_of_haven_is_named_for_the_password_login(self):
        self.ok('map')
        self.assertIsNone(self.map_owner())
        self.ok('assign', 'alice')
        self.assertEqual(self.map_owner(), ALICE)

    def test_hosts_owners_and_mode(self):
        self.ok('map')
        hosts = self.hosts()
        self.assertEqual(hosts['research-hermes.example.test'], {'persona': 'research', 'owner': None})
        self.assertEqual({host.split('-')[0] for host in hosts}, {'research', 'writer'})
        self.assertIn('writer-files.example.test', hosts)
        self.assertEqual(os.stat(OW.MAP).st_mode & 0o777, 0o640)
        folder = os.path.dirname(OW.MAP)
        for before in (0o700, 0o777):                 # a new or an existing folder ends up the same
            shutil.rmtree(folder)
            os.umask(0)
            os.makedirs(folder, mode=before)
            os.umask(0o022)
            self.ok('map')
            made = os.stat(folder)
            self.assertEqual(made.st_mode & 0o777, 0o750)
            if os.geteuid() == 0:
                self.assertEqual((made.st_uid, made.st_gid), (0, OW.AUTH_GID))
                self.assertEqual(os.stat(OW.MAP).st_gid, OW.AUTH_GID)
        self.domain = ''
        self.ok('map')
        self.assertEqual(self.hosts(), {})

    def test_a_grant_exists_only_while_valid_and_never_over_24_hours(self):
        self.ok('assign', 'alice')
        now = int(time.time())
        good = {'by': ALICE, 'from': now - 10, 'until': now + 3600}
        for grant, kept in ((good, True), (dict(good, until=good['from'] + OW.GRANT_SECONDS), True),
                            (dict(good, until=good['from'] + OW.GRANT_SECONDS + 1), False),
                            (dict(good, until=now - 1), False), (dict(good, by=BOB), False),
                            (dict(good, **{'from': now + 60}), False), (dict(good, until=str(now + 9)), False),
                            (dict(good, extra=1), False), (True, False)):
            T.write(OW.STATE, json.dumps(dict(self.state(), grants={'research': grant})))
            os.chmod(OW.STATE, 0o600)
            self.ok('map')
            row = self.hosts()['research-hermes.example.test']
            self.assertEqual(row.get('grant'), {'until': grant['until']} if kept else None, grant)
            self.assertNotIn('grant', self.hosts()['writer-hermes.example.test'])


class Access(Base):
    """What the admin agent runs for the console (#686)."""

    def setUp(self):
        super().setUp()
        self.ok('assign', 'alice')

    def grant(self):
        return self.hosts()['research-hermes.example.test'].get('grant')

    def test_grant_and_end(self):
        for hours in ('0', '25', '-1', '1.5', '024'):
            self.refused('1 to 24 hours', 'grant', 'research', ALICE, hours)
        self.refused('only the owner', 'grant', 'research', BOB, '1')
        self.refused('no declared persona', 'grant', 'old', ALICE, '1')
        self.ok('grant', 'research', ALICE, '24')
        row = self.state()['grants']['research']
        self.assertEqual((row['by'], row['until'] - row['from'], self.grant()), (ALICE, 86400, {'until': row['until']}))
        self.ok('map')      # writing the map again does not extend it
        self.assertEqual(self.grant(), {'until': row['until']})
        self.ok('end', 'research')
        self.assertEqual((self.state()['grants'], self.grant()), ({}, None))

    def test_limits_live_beside_the_record_so_that_an_older_release_reads_it(self):
        before = self.read(OW.STATE)
        self.assertEqual(OW._limit(BOB), 3)
        for bad in (('alice', '4'), (BOB, '21'), (BOB, '-1'), (BOB, 'many')):
            self.refused('0 to 20', 'limit', *bad)
        self.ok('limit', BOB, '20')
        self.assertEqual((OW._limit(BOB), OW._limit(CAROL), self.read(OW.STATE)), (20, 3, before))
        self.assertEqual(os.stat(os.path.dirname(OW.STATE) + '/limits.json').st_mode & 0o777, 0o600)

    def test_the_owner_accepts_by_id_without_a_terminal(self):
        self.add()
        self.ok('move', 'research', 'bob')
        self.refused('does not own', 'accept-by', 'research', BOB, '--restart')
        os.remove(OW.TTY)
        self.ok('accept-by', 'research', ALICE, '--restart')
        self.assertIn('PERSONA_OWNER=' + BOB, self.declaration())

    def test_a_standard_user_takes_no_more_than_their_limit(self):
        self.ok('move', 'research', 'bob')
        self.ok('limit', BOB, '0')
        self.refused('as many personas', 'accept-by', 'research', ALICE, '--restart')
        self.ok('limit', BOB, '1')
        self.ok('accept-by', 'research', ALICE, '--restart')


class Lookup(unittest.TestCase):
    """The real Kanidm lookup, over a stand-in for its API."""

    def look(self, entry, name='ann', token='service-token'):
        kanidm = load('haven_kanidm_for_owner', 'kanidm.py')
        tool = mock.Mock()
        tool.store.get.return_value = {'value': token} if token else None
        tool.api.call.return_value = entry
        kanidm._connect, kanidm._lock = lambda: tool, lambda *_: contextlib.nullcontext()
        with mock.patch.object(OW, '_load_module', lambda *_: kanidm):
            return REAL_PERSON(name)

    def test_the_permanent_id_and_haven_groups(self):
        entry = {'attrs': {'name': ['ann'], 'uuid': [ALICE],
                           'memberof': ['haven_admins@id.example.test', 'idm_all_persons@id.example.test']}}
        self.assertEqual(self.look(entry), (ALICE, {'haven_admins'}))
        for bad in (None, {'attrs': {'name': ['ann']}}, {'attrs': {'name': ['other'], 'uuid': [ALICE]}},
                    {'attrs': {'name': ['ann'], 'uuid': ['ann']}}):
            with self.assertRaises(OW._Refused):
                self.look(bad)
        for name in ('idm_admin', '../x', 'A'):
            with self.assertRaises(OW._Refused):
                self.look(entry, name)
        with self.assertRaises(OW._Refused):
            self.look(entry, token=None)


REAL_PERSON = OW._person


if __name__ == '__main__':
    unittest.main(defaultTest=['Assign', 'Matrix', 'Earlier', 'OneDefinitionEach', 'Move', 'Map', 'Access', 'Lookup'])
