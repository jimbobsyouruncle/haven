#!/usr/bin/env python3
"""Offline tests for scripts/haven-users.py (#687): the real tool, kanidm.py and persona-owner.py, real
declarations and records, and a stand-in for Kanidm's API. No root, Docker or network."""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from unittest import mock
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
W = os.path.realpath(tempfile.mkdtemp())
os.environ.update(HAVEN_KANIDM_TEST='1', HAVEN_KANIDM_STATE=W + '/kanidm', HAVEN_OWNER_TEST='1',
                  HAVEN_OWNER_STATE=W + '/owners/state.json', HAVEN_PERSONA_DECLARATIONS=W + '/personas',
                  HAVEN_OWNER_MAP=W + '/access/map.json',
                  HAVEN_PERSONA_ENCRYPTION_TEST='1', HAVEN_PERSONA_APPLY_LOCK=W + '/apply.lock')
os.environ.pop('HAVEN_APPLY_LOCK_FD', None)


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


H = load('haven_users_tool', 'haven-users.py')
K, O = H.K, H.O


def uid(letter):
    return '%s-0000-4000-8000-000000000000' % (letter * 8)


ANN, BEN, CAT = uid('a'), uid('b'), uid('c')


class Fake:
    """Kanidm's people and groups, in memory. Every call is kept.

    As Kanidm 1.12.4 answers: `_credential/_status` tells of the password and code only (`ready` here).
    Passkeys are only in the person's `passkeys` and `attested_passkeys` attributes."""

    def __init__(self):
        self.people, self.log, self.count, self.slow, self.answering = {}, [], 0, 0, True
        self.status = None      # set to answer something else for `_credential/_status`
        self.stuck = set()      # attributes that a DELETE leaves as they were

    def add(self, name, ident, groups=(), ready=True, **attrs):
        self.people[ident] = dict(attrs, name=[name], uuid=[ident], groups=set(groups), ready=ready)
        return ident

    def find(self, key):
        return next((row for ident, row in self.people.items() if key in (ident, row['name'][0])), None)

    def entry(self, row):
        attrs = {key: value for key, value in row.items() if key not in ('groups', 'ready')}
        attrs['memberof'] = [group + '@id.haven.test' for group in sorted(row['groups'])]
        return {'attrs': attrs}

    def wait(self, _seconds):
        if not self.answering:
            raise K.Refused('Kanidm did not answer')

    def call(self, method, path, token, body=None):
        assert token == 'SERVICE-TOKEN'
        self.log.append((method, path, body))
        parts = path.split('/')[2:]
        if path == '/v1/self':
            return {'youare': {'attrs': {'name': ['haven_service']}}}
        if parts[0] == 'group':
            if method == 'GET':
                return {'attrs': {'member': [row['name'][0] + '@id.haven.test' for row in self.people.values()
                                             if parts[1] in row['groups']]}}
            for name in body:
                row = self.find(name)
                (row['groups'].add if method == 'POST' else row['groups'].discard)(parts[1])
            return None
        if parts == ['person']:
            if method == 'GET':
                return [self.entry(row) for row in list(self.people.values())]
            name = body['attrs']['name'][0]
            if self.find(name) or name == 'taken':
                raise K.Refused('409')
            self.count += 1
            self.add(name, uid(str(self.count)), ready=False)
            return None
        row = self.find(parts[1])
        if parts[2:] == ['_credential', '_status']:
            return self.status if self.status is not None else {'creds': [1] if row['ready'] else []}
        if parts[2:3] == ['_credential']:
            return {'token': 'LINK-CANARY'}
        if parts[2:] == ['_attr', 'account_expire']:
            time.sleep(self.slow)
            if method == 'PUT':
                row['account_expire'] = body
            else:
                row.pop('account_expire', None)
            return None
        if method == 'DELETE' and parts[2:3] == ['_attr']:
            if parts[3] == 'primary_credential' and parts[3] not in self.stuck:
                row['ready'] = False
            elif parts[3] not in self.stuck:
                row.pop(parts[3], None)
            return None
        if method == 'DELETE':
            del self.people[row['uuid'][0]]
            return None
        return None if row is None else self.entry(row)


class Base(unittest.TestCase):
    def setUp(self):
        for entry in os.listdir(W):
            path = os.path.join(W, entry)
            shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)
        os.makedirs(W + '/kanidm/signin')
        for name, text in (('enabled', ''), ('domain', 'haven.test\n'), ('signin/client', 'x\n')):
            with open(W + '/kanidm/' + name, 'w') as out:
                out.write(text)
        os.makedirs(W + '/personas', mode=0o700)
        os.makedirs(W + '/owners', mode=0o700)
        self.fake = Fake()
        self.fake.add('ann', ANN, [K.ADMINS])
        self.fake.add('ben', BEN, [K.ADMINS])
        self.fake.add('cat', CAT, [K.USERS])
        self.events = []
        store = mock.Mock(get=lambda *_: {'value': 'SERVICE-TOKEN'})
        for target, name, value in (
                (K, '_connect', lambda: K.Kanidm('haven.test', store, self.fake)),
                (K, '_record', lambda event, result, **more: self.events.append((event, result, more))),
                (O, '_settings', lambda: {'data': W + '/data', 'domain': 'haven.test', 'base': '0'})):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def record(self, first=ANN, people=None):
        O._save({'version': 1, 'first': first, 'people': people or {}, 'moves': {}, 'grants': {}})

    def declare(self, persona, owner):
        path = W + '/personas/%s.env' % persona
        with open(path, 'w') as out:
            out.write('PERSONA_ID=%s\nPERSONA_APPS=\n' % persona + ('PERSONA_OWNER=%s\n' % owner if owner else ''))
        os.chmod(path, 0o600)

    def tool(self, *argv, by=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = H.main((['--by', by] if by else []) + list(argv))
        answer = json.loads(out.getvalue())
        self.assertEqual(code == 0, answer['ok'], answer)
        return answer

    def ok(self, *argv, **more):
        answer = self.tool(*argv, **more)
        self.assertTrue(answer['ok'], answer)
        return answer

    def refused(self, code, *argv, **more):
        before = json.dumps(self.fake.people, sort_keys=True, default=sorted)
        self.assertEqual(self.tool(*argv, **more), {'ok': False, 'error': code})
        self.assertEqual(json.dumps(self.fake.people, sort_keys=True, default=sorted), before)

    def kept(self, name):
        with open(W + '/owners/' + name) as handle:
            return json.load(handle)

    def published(self):
        with open(W + '/access/sessions.json') as handle:
            return json.load(handle)

    def groups(self, ident):
        return self.fake.people[ident]['groups']


class Reading(Base):
    def test_everyone_with_role_state_and_what_they_own(self):
        self.record(people={CAT: 'cat-chat'})
        self.declare('research', CAT)
        self.declare('writer', CAT)
        self.fake.add('idm_builtin', '00000000-0000-0000-0000-ffffff000000')
        self.fake.add('dan', uid('d'), account_expire=['1970-01-01T00:00:00Z'], ready=False)
        people = {row['name']: row for row in self.ok('list')['people']}
        self.assertEqual(sorted(people), ['ann', 'ben', 'cat', 'dan'])
        self.assertEqual((people['cat']['role'], people['cat']['owns'], people['cat']['matrix'],
                          people['cat']['limit']), ('user', 2, 'cat-chat', 3))
        self.assertEqual((people['dan']['role'], people['dan']['disabled'], people['dan']['ready']),
                         ('none', True, False))
        self.assertTrue(people['ann']['owner_of_haven'])

    def test_nothing_changes_on_the_password_login_or_while_kanidm_is_silent(self):
        changes = (('invite', 'eve', 'admin'), ('reset', CAT), ('role', CAT, 'admin'), ('disable', CAT),
                   ('enable', CAT), ('remove', CAT, 'cat'))
        os.remove(W + '/kanidm/signin/client')      # the emergency switch
        for argv in changes + (('list',), ('ready',)):
            self.refused('password_login', *argv)
        with open(W + '/kanidm/signin/client', 'w') as out:
            out.write('x\n')
        self.fake.answering = False
        for argv in changes:
            self.refused('not_answering', *argv)
        os.remove(W + '/kanidm/enabled')
        self.refused('kanidm_off', 'list')
        self.assertEqual(self.fake.log, [])


class Invite(Base):
    def test_a_new_person_gets_one_link_that_nothing_records(self):
        self.record()
        answer = self.ok('invite', 'eve', 'user', by=ANN)
        self.assertEqual(answer['link'], 'https://id.haven.test/ui/reset?token=LINK-CANARY')
        self.assertEqual(self.groups(answer['user']), {K.USERS})
        self.assertIn('/_update_intent/3600', self.fake.log[-1][1])      # one hour
        self.assertNotIn('CANARY', repr(self.events))
        self.assertEqual([event for event, _result, _more in self.events],
                         ['account_created', 'role_changed', 'setup_link_made'])

    def test_running_it_again_finishes_only_someone_who_never_signed_in(self):
        first = self.ok('invite', 'eve', 'user')['user']
        self.groups(first).clear()      # as if it had stopped before the group
        self.assertEqual(self.ok('invite', 'eve', 'user')['user'], first)
        self.assertEqual(self.groups(first), {K.USERS})
        self.refused('exists', 'invite', 'eve', 'admin')
        self.refused('exists', 'invite', 'cat', 'user')
        self.fake.people[first]['account_expire'] = [H.GONE]
        self.refused('exists', 'invite', 'eve', 'user')

    def test_names(self):
        for bad in ('admin', 'idm_admin', 'haven_service', 'Eve', '../x', '-x', ''):
            self.refused('bad_name', 'invite', bad, 'user')
        self.refused('name_taken', 'invite', 'taken', 'user')
        self.refused('usage', 'invite', 'eve', 'root')


class Changes(Base):
    def test_role_disable_enable_and_remove(self):
        self.record()
        self.ok('role', CAT, 'admin', by=ANN)
        self.assertEqual(self.groups(CAT), {K.ADMINS})
        self.ok('role', CAT, 'user', by=ANN)
        self.assertEqual(self.groups(CAT), {K.USERS})
        self.assertFalse(self.ok('role', CAT, 'user')['changed'])
        self.ok('disable', CAT, by=ANN)
        self.assertEqual(self.fake.people[CAT]['account_expire'], [H.GONE])
        self.ok('enable', CAT, by=ANN)
        self.assertNotIn('account_expire', self.fake.people[CAT])
        self.refused('wrong_name', 'remove', CAT, 'ben', by=ANN)
        self.ok('remove', CAT, 'cat', by=ANN)
        self.assertNotIn(CAT, self.fake.people)
        self.assertEqual(self.events[-1], ('account_removed', 'success', {'account': 'cat', 'user_id': CAT, 'by': ANN}))

    def test_only_an_id_that_kanidm_knows(self):
        for bad in (uid('f'), 'ben', 'x'):
            self.refused('unknown_person', 'disable', bad)
        self.fake.add('builtin', '00000000-0000-0000-0000-ffffff000000', [K.ADMINS])
        self.refused('unknown_person', 'disable', '00000000-0000-0000-0000-ffffff000000')

    def test_the_last_admin_who_can_sign_in_stays(self):
        self.fake.people[BEN]['ready'] = False      # invited, never set up
        self.fake.add('dan', uid('d'), [K.ADMINS], account_expire=[H.GONE])
        for argv in (('disable', ANN), ('role', ANN, 'user'), ('remove', ANN, 'ann')):
            self.refused('last_admin', *argv)
        self.ok('remove', BEN, 'ben')

    def test_the_owner_of_haven_is_not_disabled_demoted_removed_or_reset_by_others(self):
        self.record(first=ANN)
        for argv in (('disable', ANN), ('role', ANN, 'user'), ('remove', ANN, 'ann'), ('reset', ANN)):
            self.refused('owner_of_haven', *argv, by=BEN)
        self.assertIn('link', self.ok('reset', ANN, by=ANN))

    def test_a_person_who_owns_a_persona_or_an_archive_stays(self):
        self.record()
        self.declare('research', CAT)
        self.refused('owns', 'remove', CAT, 'cat')
        os.remove(W + '/personas/research.env')
        folder = W + '/data/persona-archive/old-20260101T000000Z'
        os.makedirs(folder, mode=0o700)
        with open(folder + '/old.env', 'w') as out:
            out.write('PERSONA_ID=old\nPERSONA_OWNER=%s\n' % CAT)
        os.chmod(folder + '/old.env', 0o600)
        self.refused('owns', 'remove', CAT, 'cat')
        with open(folder + '/.restoring', 'w'):
            pass
        self.refused('owner_record', 'remove', CAT, 'cat')
        shutil.rmtree(folder)
        self.declare('broken', 'someone')
        self.refused('owner_unreadable', 'remove', CAT, 'cat')

    def matrix(self, fail=()):
        """Stands in for matrix-erase.py: what it was asked, and what cannot be confirmed."""
        asked = []

        def erasure(_users, command, account, also):
            asked.append((command, account, self.fake.people.get(CAT, {}).get('account_expire')))
            if account in fail:
                raise H.Refused('account_taken')
            if command in fail:
                raise H.Refused('matrix_unconfirmed' if command == 'plan' else 'matrix_not_erased')
            return {'exists': True, 'private': 1, 'shared': 2, 'files': 3}

        patched = mock.patch.object(H.Users, '_erasure', erasure)
        patched.start()
        self.addCleanup(patched.stop)
        return asked

    def test_removing_erases_the_recorded_account_while_they_are_disabled_and_only_then_removes_them(self):
        self.record(people={CAT: 'cat-chat'})
        asked = self.matrix()
        self.assertEqual(self.ok('plan', CAT, by=ANN), {'ok': True, 'taken': None, 'accounts': [
            {'account': 'cat-chat', 'exists': True, 'private': 1, 'shared': 2, 'files': 3}]})
        self.assertNotIn(CAT, self.published()['ended'] if os.path.exists(W + '/access/sessions.json') else {})
        self.ok('remove', CAT, 'cat', by=ANN)
        self.assertEqual(asked[-1], ('erase', 'cat-chat', [H.GONE]))        # disabled before anything went
        self.assertNotIn(CAT, self.fake.people)
        self.assertEqual((O._state()['people'], O._removals()), ({}, {}))

    def test_an_unconfirmed_removal_stays_listed_and_can_only_be_finished(self):
        self.record(people={CAT: 'cat-chat'})
        self.matrix(fail=('erase',))
        self.assertEqual(self.tool('remove', CAT, 'cat', by=ANN), {'ok': False, 'error': 'matrix_not_erased'})
        self.assertIn(CAT, self.fake.people)
        self.assertEqual((O._removals(), self.fake.people[CAT]['account_expire']), ({CAT: 'cat-chat'}, [H.GONE]))
        row = next(row for row in self.ok('list')['people'] if row['user'] == CAT)
        self.assertTrue(row['removing'])
        for command in (('enable', CAT), ('reset', CAT), ('role', CAT, 'admin'), ('invite', 'cat', 'user')):
            self.assertEqual(self.tool(*command, by=ANN), {'ok': False, 'error': 'removing'}, command)
        self.matrix()
        self.ok('remove', CAT, 'cat', by=ANN)
        self.assertNotIn(CAT, self.fake.people)

    def test_nothing_starts_unless_matrix_answers(self):
        self.record(people={CAT: 'cat-chat'})
        self.matrix(fail=('plan',))
        for command in ('remove', 'remove-start'):
            self.refused('matrix_unconfirmed', command, CAT, 'cat', by=ANN)
        self.assertEqual(O._removals(), {})

    def test_without_a_recorded_account_nothing_is_asked_of_matrix(self):
        self.record(people={})
        asked = self.matrix()
        self.assertEqual(self.ok('plan', CAT, by=ANN), {'ok': True, 'taken': None, 'accounts': []})
        self.ok('remove', CAT, 'cat', by=ANN)
        self.assertEqual(asked, [])

    def test_accounts_they_had_before_are_erased_too(self):
        self.record(people={CAT: 'cat-chat'})
        O._keep(O.EARLIER, {CAT: ['cat-old']})
        asked = self.matrix()
        self.assertEqual([row['account'] for row in self.ok('plan', CAT, by=ANN)['accounts']],
                         ['cat-chat', 'cat-old'])
        self.ok('remove', CAT, 'cat', by=ANN)
        self.assertEqual([account for command, account, _ in asked if command == 'erase'], ['cat-chat', 'cat-old'])
        self.assertEqual(O._earlier(), {})

    def test_an_earlier_account_that_is_now_somebody_elses_stops_the_removal(self):
        for elses, refused in (({'people': {CAT: 'cat-chat', BEN: 'cat-old'}}, ()),
                               ({'people': {CAT: 'cat-chat'}}, ('cat-old',))):   # a persona's, or the owner's
            with self.subTest(refused=refused):
                self.record(**elses)
                O._keep(O.EARLIER, {CAT: ['cat-old']})
                asked = self.matrix(fail=refused)
                self.assertEqual(self.ok('plan', CAT, by=ANN), {'ok': True, 'taken': 'cat-old', 'accounts': []})
                self.refused('account_taken', 'remove', CAT, 'cat', by=ANN)
                self.assertNotIn('erase', [command for command, _account, _ in asked])
                self.assertNotIn('account_expire', self.fake.people[CAT])

    def test_records_not_cleared_after_the_delete_are_cleared_at_the_next_run(self):
        self.record(people={CAT: 'cat-chat'})
        self.matrix()
        keep = O._keep

        def fails(name, records):
            if name == O.REMOVALS and CAT not in records:
                raise OSError('disk full')
            keep(name, records)

        with mock.patch.object(O, '_keep', fails):
            self.assertEqual(self.ok('remove', CAT, 'cat', by=ANN)['untidy'], True)
        self.assertNotIn(CAT, self.fake.people)
        self.assertIn(CAT, O._removals())
        self.ok('list')
        self.assertEqual((O._removals(), O._untidied(), O._state()['people']), ({}, {}, {}))

    def test_an_admin_who_lost_the_role_or_was_disabled_can_do_nothing_more(self):
        self.refused('not_admin', 'disable', BEN, by=CAT)
        self.refused('not_admin', 'list', by=uid('f'))
        self.fake.people[BEN]['account_expire'] = [H.GONE]
        self.refused('not_admin', 'enable', BEN, by=BEN)

    def test_reset(self):
        self.record()
        self.assertIn('link', self.ok('reset', CAT, by=ANN))
        self.assertEqual([(row['by'], row['name'], row['what']) for row in self.kept('resets.json')[CAT]],
                         [(ANN, 'ann', 'sign-in')])
        self.assertNotIn('CANARY', json.dumps([self.kept('resets.json'), self.published()]))
        self.assertEqual(os.stat(W + '/owners/resets.json').st_mode & 0o777, 0o600)
        # Another admin's working sign-in, now that they are told of it.
        self.assertIn('link', self.ok('reset', BEN, by=ANN))
        self.assertEqual(self.published()['notices'][BEN][0]['name'], 'ann')

    def test_a_reset_removes_passkeys_password_and_code_before_it_gives_the_link(self):
        self.fake.people[CAT].update(passkeys=['old'], attested_passkeys=['old too'])
        self.fake.log.clear()
        self.assertIn('link', self.ok('reset', CAT, by=ANN))
        self.assertEqual((self.fake.people[CAT]['ready'], 'passkeys' in self.fake.people[CAT],
                          'attested_passkeys' in self.fake.people[CAT]), (False, False, False))
        paths = [(method, path) for method, path, _ in self.fake.log]
        removed = [i for i, (method, path) in enumerate(paths) if method == 'DELETE' and '/_attr/' in path]
        link = next(i for i, (_, path) in enumerate(paths) if 'update_intent' in path)
        self.assertEqual(len(removed), 3)
        self.assertLess(max(removed), link)

    def test_credentials_that_stay_mean_no_link(self):
        self.fake.people[CAT]['passkeys'] = ['old']
        self.fake.stuck = {'passkeys'}
        self.assertEqual(self.tool('reset', CAT, by=ANN), {'ok': False, 'error': 'not_removed'})
        self.assertFalse([path for _, path, _ in self.fake.log if 'update_intent' in path])

    def test_the_only_admin_who_can_sign_in_is_not_reset(self):
        self.fake.people[BEN]['ready'] = False
        self.refused('reset_last_admin', 'reset', ANN, by=ANN)
        self.refused('reset_last_admin', 'reset', ANN)            # root on the host has setup-link
        self.fake.people[BEN]['ready'] = True
        self.assertIn('link', self.ok('reset', ANN, by=ANN))
        self.refused('not_admin', 'reset', ANN, by=CAT)

    def test_resetting_your_own_ends_your_sessions_and_tells_nobody(self):
        self.assertIn('link', self.ok('reset', BEN, by=BEN))
        self.assertIn(BEN, self.published()['ended'])
        self.assertEqual(self.published()['notices'], {})

    def test_demote_reset_promote_still_tells_them_and_each_change_ends_their_sessions(self):
        with mock.patch.object(H.time, 'time', side_effect=[1000, 2000, 2001, 3000, 4000, 5000]):
            self.ok('role', BEN, 'user', by=ANN)
            self.assertEqual(self.published()['ended'][BEN], 1000)
            self.ok('reset', BEN, by=ANN)
            self.ok('role', BEN, 'admin', by=ANN)
        self.assertEqual([row['name'] for row in self.published()['notices'][BEN]], ['ann'])
        self.assertGreater(self.published()['ended'][BEN], 2000)

    def test_a_second_reset_adds_to_the_first_and_the_old_record_still_reads(self):
        with open(W + '/owners/resets.json', 'w') as out:
            json.dump({CAT: {'by': BEN, 'at': 5}}, out)        # as the release before wrote it
        os.chmod(W + '/owners/resets.json', 0o600)
        self.ok('reset', CAT, by=ANN)
        self.assertEqual([row['by'] for row in self.kept('resets.json')[CAT]], [BEN, ANN])

    def test_a_second_link_for_someone_who_never_signed_in_is_told_too(self):
        self.fake.people[BEN]['ready'] = False
        self.ok('invite', 'ben', 'admin', by=ANN)
        self.assertEqual(self.published()['notices'][BEN][0]['name'], 'ann')
        self.ok('invite', 'eve', 'user', by=ANN)            # a new person has nobody to be told about
        self.assertEqual(list(self.published()['notices']), [BEN])

    def test_disable_ends_sessions_and_removal_keeps_the_end_and_drops_the_notices(self):
        self.ok('reset', CAT, by=ANN)
        self.assertEqual(self.ok('disable', CAT, by=ANN)['admin'], False)
        self.assertIn(CAT, self.published()['ended'])
        self.ok('remove', CAT, 'cat', by=ANN)
        self.assertIn(CAT, self.published()['ended'])
        self.assertEqual(self.published()['notices'], {})
        self.assertEqual(os.stat(W + '/access/sessions.json').st_mode & 0o777, 0o640)

    def test_a_record_that_cannot_be_read_stops_the_reset_before_any_link_is_shown(self):
        with open(W + '/owners/resets.json', 'w') as out:
            out.write('not json')
        os.chmod(W + '/owners/resets.json', 0o600)
        self.assertEqual(self.tool('reset', CAT, by=ANN), {'ok': False, 'error': 'owner_record'})

    def test_a_matrix_password_reset_of_another_persons_account_is_told(self):
        self.record(people={CAT: 'cat-chat'})
        self.ok('note-matrix', 'nobody', by=ANN)
        self.assertFalse(os.path.exists(W + '/owners/resets.json'))
        self.ok('note-matrix', 'cat-chat', by=ANN)
        self.assertEqual(self.published()['notices'][CAT][0]['what'], 'Matrix password')
        self.assertNotIn(CAT, self.published()['ended'])


    def test_a_matrix_reset_is_refused_when_it_cannot_be_told_whose_account_it_is(self):
        self.record(people={CAT: 'cat-chat'})
        real = H.O._load_module

        def load(name, file):
            if file == 'matrix-admin.py':
                raise OSError('no Matrix tool')
            return real(name, file)

        with mock.patch.object(H.O, '_load_module', load):
            self.assertEqual(self.tool('note-matrix', 'cat-chat', by=ANN), {'ok': False, 'error': 'owner_unknown'})
        self.assertFalse(os.path.exists(W + '/owners/resets.json'))


class Passkeys(Base):
    """A person who set up only a passkey has a sign-in, though `_credential/_status` names none."""

    def passkey_only(self, ident, kind='passkeys'):
        self.fake.people[ident].update({'ready': False, kind: ['a passkey']})

    def test_invite_never_gives_a_link_to_their_account(self):
        for ident, name, role in ((BEN, 'ben', 'admin'), (CAT, 'cat', 'user')):
            for kind in ('passkeys', 'attested_passkeys'):
                with self.subTest(name=name, kind=kind):
                    self.passkey_only(ident, kind)
                    self.refused('exists', 'invite', name, role, by=ANN)
                    self.fake.people[ident].pop(kind)

    def test_a_reset_of_them_by_another_admin_is_noted(self):
        self.passkey_only(BEN)
        self.ok('reset', BEN, by=ANN)
        self.assertEqual(self.kept('resets.json')[BEN][0]['by'], ANN)

    def test_they_count_as_an_admin_who_can_sign_in(self):
        self.passkey_only(BEN)
        self.ok('disable', ANN)      # ben can still sign in
        self.ok('enable', ANN)
        self.fake.people[ANN]['ready'] = False
        self.refused('last_admin', 'disable', BEN)

    def test_the_list_shows_them_as_set_up(self):
        self.passkey_only(BEN)
        self.assertEqual({row['name']: row['ready'] for row in self.ok('list')['people']},
                         {'ann': True, 'ben': True, 'cat': True})

    def test_sign_in_can_be_turned_on_when_the_admins_use_only_passkeys(self):
        tool = K._connect()
        tool._admin_token = lambda: 'SERVICE-TOKEN'
        self.passkey_only(ANN)
        self.passkey_only(BEN)
        self.assertTrue(tool._an_admin_can_sign_in())
        for ident in (ANN, BEN):
            self.fake.people[ident].pop('passkeys')
        self.assertFalse(tool._an_admin_can_sign_in())

    def test_an_answer_that_cannot_be_read_opens_nothing(self):
        for status in ({}, {'creds': 'x'}, []):
            with self.subTest(status=status):
                self.fake.status = status
                self.refused('exists', 'invite', 'cat', 'user', by=ANN)
                self.refused('last_admin', 'disable', BEN)
                tool = K._connect()
                tool._admin_token = lambda: 'SERVICE-TOKEN'
                self.assertFalse(tool._an_admin_can_sign_in())

    def test_invite_does_not_give_another_admin_the_owner_of_havens_account(self):
        self.record(first=BEN)
        self.fake.people[BEN]['ready'] = False      # never set up
        self.refused('owner_of_haven', 'invite', 'ben', 'admin', by=ANN)
        self.assertIn('link', self.ok('invite', 'ben', 'admin', by=BEN))


class Together(Base):
    def both(self, first, second):
        """Two requests at once; how many were answered ok."""
        self.fake.slow = 0.3
        answers, out = [], io.StringIO()
        real = H.run

        def run(argv):
            try:
                result = real(argv)
            except Exception as error:
                answers.append(str(error))
                raise
            answers.append('ok')
            return result

        with mock.patch.object(H, 'run', run), contextlib.redirect_stdout(out):
            threads = [threading.Thread(target=H.main, args=(argv,)) for argv in (first, second)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        return sorted(answers)

    def test_two_admins_cannot_disable_each_other(self):
        first, second = ['--by', ANN, 'disable', BEN], ['--by', BEN, 'disable', ANN]
        answers = self.both(first, second)
        self.assertEqual(answers.count('ok'), 1, answers)
        # Run again afterwards, the one that lost sees what the other left.
        self.fake.slow = 0
        left = ANN if 'account_expire' in self.fake.people[BEN] else BEN
        self.refused('last_admin', 'disable', left)
        self.refused('not_admin', 'disable', left, by=BEN if left == ANN else ANN)

    def test_a_change_waits_for_a_persona_change(self):
        lock = os.open(W + '/apply.lock', os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, lock)
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX)
        self.refused('busy', 'disable', CAT)
        # The agent hands its own lock down instead.
        with mock.patch.dict(os.environ, HAVEN_APPLY_LOCK_FD=str(lock)):
            self.ok('disable', CAT)


if __name__ == '__main__':
    unittest.main()
