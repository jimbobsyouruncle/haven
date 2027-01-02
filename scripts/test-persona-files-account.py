#!/usr/bin/env python3
"""Offline checks of scripts/persona-files-account.py. Docker is a stand-in; the data is made up."""
import importlib.util
import os
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location('account', os.path.join(HERE, 'persona-files-account.py'))
account = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(account)
LOCKED = account.locked

OLD = 'synthetic-old-password-000000000'


class FakeDocker:
    def __init__(self):
        self.calls, self.inputs, self.up, self.code, self.hang = [], [], {}, 0, False
        self.state, self.stops = 'running', True

    def __call__(self, args, **kwargs):
        self.calls.append(args)
        if args[0] == 'ps':
            persona = next(a for a in args if 'haven-persona-' in a).rsplit('haven-persona-', 1)[1]
            shown = f'status={self.state}' in args and persona in self.up
            return subprocess.CompletedProcess(args, 0, f'{self.up[persona]} {self.state}\n'.encode() if shown else b'')
        if args[0] == 'stop' and self.stops:
            self.up = {p: c for p, c in self.up.items() if c != args[1]}
        if args[0] == 'run':
            if self.hang:
                raise subprocess.TimeoutExpired(args, 1)
            self.inputs.append(kwargs['input'])
            return subprocess.CompletedProcess(args, self.code)
        return subprocess.CompletedProcess(args, 0)

    def runs(self):
        return [call for call in self.calls if call[0] == 'run']


class AccountTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.data = scratch.name
        self.docker = FakeDocker()
        self.addCleanup(setattr, account, 'docker', account.docker)
        self.addCleanup(setattr, account, 'locked', account.locked)
        account.docker = self.docker
        account.locked = lambda persona, state: False
        with open(os.path.join(self.data, '.persona-identities'), 'w') as handle:
            handle.write('alpha:995:996\nbeta:997:997\n')

    def state(self, persona='alpha', where=None, record=True, files=True):
        state = os.path.join(where or self.data, f'{persona}_data')
        for name in ('projects', '.secrets') + (('files',) if files else ()):
            os.makedirs(os.path.join(state, name), exist_ok=True)
        if record:
            for name in ('files-admin-password', 'files-config.yaml', '.new.crash', 'canvas-env'):
                with open(os.path.join(state, '.secrets', name), 'w') as handle:
                    handle.write(OLD)
            hours_ago = time.time() - 2 * account.STALE
            os.utime(os.path.join(state, '.secrets', '.new.crash'), (hours_ago, hours_ago))
        return state

    def secrets_of(self, state):
        return sorted(os.listdir(os.path.join(state, '.secrets')))

    def test_password_is_replaced_and_only_then_the_copies_go(self):
        state = self.state()
        self.assertTrue(account.handle(self.data, 'alpha', state, True))
        self.assertEqual(self.secrets_of(state), ['canvas-env'])
        run = self.docker.runs()[0]
        self.assertEqual(run[-5:], ['user', 'set', 'admin', '--admin', '--password'])
        for flag, value in (('--network', 'none'), ('--log-driver', 'none'), ('--user', '995:996'),
                            ('--cap-drop', 'ALL'), ('--security-opt', 'no-new-privileges')):
            self.assertEqual(run[run.index(flag) + 1], value)
        self.assertIn('@sha256:', run[-6])
        self.assertIn(f'type=bind,source={state}/projects,target=/folder,readonly', run)

    def test_new_password_is_random_and_only_on_standard_input(self):
        state = self.state()
        account.handle(self.data, 'alpha', state, True, always=True)
        account.handle(self.data, 'alpha', state, True, always=True)
        first, second = (value.decode().strip() for value in self.docker.inputs)
        self.assertNotEqual(first, second)
        self.assertNotIn(first, (OLD, 'admin', ''))
        self.assertGreaterEqual(len(first), 32)
        for call in self.docker.calls:
            self.assertNotIn(first, ' '.join(call))
        for root, _, names in os.walk(self.data):
            for name in names:
                with open(os.path.join(root, name), 'rb') as handle:
                    self.assertNotIn(first.encode(), handle.read())

    def test_a_failure_keeps_every_copy_and_can_be_run_again(self):
        state = self.state()
        for broken in ('code', 'hang'):
            self.docker.code, self.docker.hang = (1, False) if broken == 'code' else (0, True)
            with self.assertRaises(account.Failed):
                account.handle(self.data, 'alpha', state, True)
            self.assertIn('files-admin-password', self.secrets_of(state))
        self.assertEqual(self.docker.calls[-1][:2], ['rm', '--force'])
        self.docker.code, self.docker.hang = 0, False
        account.handle(self.data, 'alpha', state, True)
        self.assertEqual(self.secrets_of(state), ['canvas-env'])

    def test_a_run_stopped_part_way_through_removing_is_finished_by_the_next(self):
        state = self.state()
        unlink, done = os.unlink, []

        def interrupted(name, **kwargs):
            if done:
                raise KeyboardInterrupt()
            done.append(name)
            unlink(name, **kwargs)
        account.os.unlink = interrupted
        try:
            with self.assertRaises(KeyboardInterrupt):
                account.handle(self.data, 'alpha', state, True)
        finally:
            account.os.unlink = unlink
        self.assertTrue(account.copies(state))
        self.assertTrue(account.handle(self.data, 'alpha', state, True))
        self.assertEqual(self.secrets_of(state), ['canvas-env'])
        self.assertEqual(self.docker.calls[-2][:2], ['rm', '--force'])     # a container left behind

    def test_user_files_and_the_database_are_never_removed(self):
        state = self.state()
        for name in ('projects/files-admin-password', 'files/database.sqlite', 'files/files-config.yaml'):
            with open(os.path.join(state, name), 'w') as handle:
                handle.write('made up')
        self.assertTrue(account.sweep(self.data, [].append))
        account.handle(self.data, 'alpha', state, True, always=True)
        self.assertEqual(os.listdir(os.path.join(state, 'projects')), ['files-admin-password'])
        self.assertEqual(sorted(os.listdir(os.path.join(state, 'files'))), ['database.sqlite', 'files-config.yaml'])

    def test_a_password_in_a_leftover_directory_only_is_not_thrown_away(self):
        state = self.state(files=False)
        aside = self.state(where=os.path.join(self.data, 'tmp'))
        os.rename(aside, os.path.join(self.data, 'alpha_data.plaintext'))
        with self.assertRaises(account.Failed):
            account.handle(self.data, 'alpha', state, True)
        for path in (state, os.path.join(self.data, 'alpha_data.plaintext')):
            self.assertIn('files-admin-password', self.secrets_of(path))

    def test_a_locked_persona_is_reported_not_failed_and_cleaned_once_unlocked(self):
        state = self.state('alpha')
        account.locked = lambda persona, path: True
        lines = []
        self.assertTrue(account.sweep(self.data, lines.append))
        self.assertEqual(account.check(self.data, lines.append), 3)
        self.assertTrue(all('after its unlock' in line for line in lines), lines)
        self.assertEqual(self.docker.runs(), [])
        self.assertIn('files-admin-password', self.secrets_of(state))
        account.locked = lambda persona, path: False
        # The launcher's step, which it runs before the app starts.
        account.handle(self.data, 'alpha', state, True, always=not account.running('alpha'))
        self.assertEqual(len(self.docker.runs()), 1)
        self.assertEqual(self.secrets_of(state), ['canvas-env'])

    def test_a_paused_or_restarting_file_browser_is_live_and_nothing_changes(self):
        state = self.state('alpha')
        before = self.secrets_of(state)
        self.docker.up = {'alpha': 'c0ffee'}
        for self.docker.state in ('paused', 'restarting'):
            with self.subTest(state=self.docker.state):
                self.assertTrue(account.running('alpha'))
                with self.assertRaises(account.Failed):
                    account.handle(self.data, 'alpha', state, True, always=not account.running('alpha'))
                self.assertFalse(account.sweep(self.data, [].append))
                self.assertEqual(self.secrets_of(state), before)
        self.assertFalse([call for call in self.docker.calls if call[0] in ('stop', 'run', 'rm')])

    def test_a_file_browser_that_does_not_stay_stopped_is_left_alone(self):
        state = self.state('alpha')
        self.docker.up, self.docker.stops = {'alpha': 'c0ffee'}, False
        with self.assertRaises(account.Failed):
            account.handle(self.data, 'alpha', state, True)
        self.assertEqual(self.docker.runs(), [])
        self.assertIn('files-admin-password', self.secrets_of(state))

    def test_a_staging_file_of_a_change_still_running_is_left(self):
        state = self.state('alpha')
        with open(os.path.join(state, '.secrets', '.new.fresh'), 'w') as handle:
            handle.write(OLD)
        self.assertTrue(account.sweep(self.data, [].append))
        self.assertEqual(self.secrets_of(state), ['.new.fresh', 'canvas-env'])

    def test_a_running_file_browser_is_stopped_first(self):
        self.docker.up = {'alpha': 'c0ffee'}
        account.handle(self.data, 'alpha', self.state(), True)
        order = [call[0] for call in self.docker.calls]
        self.assertLess(order.index('stop'), order.index('run'))

    def test_start_without_a_copy_acts_only_when_nothing_runs(self):
        self.state(record=False)
        self.docker.up = {'alpha': 'c0ffee'}
        account.handle(self.data, 'alpha', os.path.join(self.data, 'alpha_data'), True,
                       always=not account.running('alpha'))
        self.assertEqual(self.docker.runs(), [])
        self.docker.up = {}
        account.handle(self.data, 'alpha', os.path.join(self.data, 'alpha_data'), True,
                       always=not account.running('alpha'))
        self.assertEqual(len(self.docker.runs()), 1)

    def test_a_new_persona_without_storage_is_refused(self):
        state = self.state(record=False, files=False)
        with self.assertRaises(account.Failed):
            account.handle(self.data, 'alpha', state, True, always=True)
        self.assertEqual(self.docker.runs(), [])

    def test_no_reserved_identity_keeps_the_copies(self):
        state = self.state('gamma')
        with self.assertRaises(account.Failed):
            account.handle(self.data, 'gamma', state, True)
        self.assertIn('files-admin-password', self.secrets_of(state))

    def test_links_are_not_followed(self):
        state = self.state(record=False)
        outside = os.path.join(self.data, 'outside')
        os.makedirs(outside)
        open(os.path.join(outside, 'files-admin-password'), 'w').close()
        os.rmdir(os.path.join(state, '.secrets'))
        os.symlink(outside, os.path.join(state, '.secrets'))
        with self.assertRaises(account.Failed):
            account.handle(self.data, 'alpha', state, True)
        self.assertTrue(os.path.exists(os.path.join(outside, 'files-admin-password')))

    def test_sweep_cleans_live_archived_and_leftover_copies(self):
        live = self.state('alpha')
        aside = self.state('alpha', where=os.path.join(self.data, 'tmp'), files=False)
        os.rename(aside, os.path.join(self.data, 'alpha_data.plaintext'))
        archives = os.path.join(self.data, 'persona-archive')
        made = {}
        for stamp, key in (('20260101T000000Z', 'none'), ('20260102T000000Z', 'archived')):
            folder = os.path.join(archives, f'beta-{stamp}')
            made[key] = self.state('beta', where=folder)
            with open(os.path.join(folder, 'ARCHIVE'), 'w') as handle:
                handle.write(f'persona=beta\nkey={key}\n')
        lines = []
        self.assertTrue(account.sweep(self.data, lines.append))
        for state in (live, made['none'], os.path.join(self.data, 'alpha_data.plaintext')):
            self.assertEqual(self.secrets_of(state), ['canvas-env'], state)
        self.assertIn('files-admin-password', self.secrets_of(made['archived']))
        self.assertNotIn(OLD, ' '.join(lines))
        runs = len(self.docker.runs())
        self.assertTrue(account.sweep(self.data, lines.append))
        self.assertEqual(len(self.docker.runs()), runs, 'a second sweep has nothing to do')

    def test_the_folders_of_shared_services_are_not_personas(self):
        # With the real persona-keys.py, which refuses these names: #735, a failed deploy.
        account.locked = LOCKED
        self.state()
        for name in account.RESERVED:
            os.mkdir(os.path.join(self.data, f'{name}_data'))
        lines = []
        self.assertTrue(account.sweep(self.data, lines.append), lines)
        self.assertEqual(account.check(self.data, lines.append), 0, lines)
        self.assertEqual([line.split(':')[0] for line in lines], ['alpha'])
        spec = importlib.util.spec_from_file_location('keys', os.path.join(HERE, 'persona-keys.py'))
        keys = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(keys)
        self.assertEqual(account.RESERVED, keys.RESERVED)

    def test_sweep_leaves_a_running_file_browser_alone(self):
        state = self.state('alpha')
        self.docker.up = {'alpha': 'c0ffee'}
        lines = []
        self.assertFalse(account.sweep(self.data, lines.append))
        self.assertIn('files-admin-password', self.secrets_of(state))
        self.assertFalse([call for call in self.docker.calls if call[0] in ('stop', 'run')])

    def test_check_names_what_still_holds_a_copy_and_reads_no_content(self):
        self.state('alpha')
        lines = []
        self.assertEqual(account.check(self.data, lines.append), 1)
        self.assertEqual(lines, ['alpha: a readable file browser password is still stored'])
        self.assertTrue(account.sweep(self.data, lines.append))
        self.assertEqual(account.check(self.data, lines.append), 0)

    def test_sweep_reports_what_it_could_not_clean(self):
        self.state('alpha')
        self.state('beta')
        account.locked = lambda persona, state: persona == 'alpha'
        self.docker.code = 1
        lines = []
        self.assertFalse(account.sweep(self.data, lines.append))       # beta failed; alpha is only locked
        self.assertTrue(any(line.startswith('alpha: locked') for line in lines))
        self.assertTrue(any(line.startswith('beta: NOT cleaned') for line in lines))


if __name__ == '__main__':
    unittest.main()
