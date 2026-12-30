#!/usr/bin/env python3
"""Offline tests for scripts/haven-secrets.py (ADR-0014, #570).

Needs python3-cryptography. Runs without root, Docker, a network, the OTP key or
any provider: the provider, the launcher and the device key are fakes, and every
path is relocated with the test-only flag. Values are canaries that must never
appear in output, argument lists, child environments or any file except the
persona env file (the destination) and the encrypted store.
"""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import pty
import re
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRATCH = tempfile.mkdtemp(prefix='haven-secrets-test-')
os.environ['HAVEN_PERSONA_ENCRYPTION_TEST'] = '1'
os.environ['HAVEN_SECRETS_DIR'] = os.path.join(SCRATCH, 'unused-store')
os.environ['HAVEN_PERSONA_APPLY_LOCK'] = os.path.join(SCRATCH, 'apply.lock')
os.environ['HAVEN_TLS_TOKEN_DIR'] = os.path.join(SCRATCH, 'acme')
os.environ['HAVEN_PERSONA_DECLARATIONS'] = os.path.join(SCRATCH, 'declarations')
for variable in ('HAVEN_APPLY_LOCK_FD',):
    os.environ.pop(variable, None)

spec = importlib.util.spec_from_file_location('haven_secrets', os.path.join(HERE, 'haven-secrets.py'))
hs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hs)
PROBE = hs.http_probe
hs.http_probe = lambda url, headers, data=None: (0, {}, b'')     # no test calls a provider

DEVICE = bytes(range(1, 33))
OTHER_DEVICE = bytes(range(2, 34))
MANAGEMENT = 'sk-or-v1-MGMTCANARY0123456789abcdef'
HAND = 'sk-or-v1-HANDCANARY0123456789abcdef'
OUTSIDE = 'sk-or-v1-OUTSIDECANARY0123456789ab'
UID, GID = os.geteuid(), os.getegid()
# Modes built from named bits, for the fixtures that make a path too open on purpose.
PRIVATE_DIR = stat.S_IRWXU
GROUP_DIR = stat.S_IRWXU | stat.S_IRWXG
OPEN_DIR = stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH
GROUP_WRITABLE_FILE = stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IWGRP | stat.S_IROTH
STEPS = ['lock', 'intent', 'created', 'recorded', 'tested', 'written', 'restarted', 'checked',
         'stored', 'committed', 'deleted-old']


DEFAULT_WORKSPACE = '00000000-0000-4000-8000-000000000001'
OWN_WORKSPACE = '00000000-0000-4000-8000-0000000000c1'


# --- Fakes ---------------------------------------------------------------------

class FakeProvider:
    """OpenRouter stand-in. With a path its state survives a killed process."""

    def __init__(self, path=None):
        self.path = path
        self.keys, self.counter = {}, 0
        self.fail = {}
        self.fail_delete = set()
        self.expiry_calls, self.expiry_shape, self.management_expiry = [], False, None
        self.load()

    def load(self):
        if self.path and os.path.exists(self.path):
            data = json.load(open(self.path))
            self.keys, self.counter = data['keys'], data['counter']

    def save(self):
        if self.path:
            with open(self.path, 'w') as handle:
                json.dump({'keys': self.keys, 'counter': self.counter}, handle)

    def _maybe(self, op):
        if self.fail.get(op):
            raise hs.ProviderError(f'The fake {op} failed.')

    def seed(self, value, label='hand-made'):
        self.counter += 1
        ident = f'ident{self.counter:08d}'
        self.keys[ident] = {'value': value, 'label': label, 'disabled': False}
        self.save()
        return ident

    def verify_management(self, management):
        self._maybe('verify')
        if management != MANAGEMENT:
            raise hs.ProviderError('OpenRouter answered HTTP 401.')

    def workspace_of(self, management, ident):
        self.load()
        self._maybe('workspace')
        return self.keys[ident].get('workspace', DEFAULT_WORKSPACE) if ident in self.keys else None

    def create_key(self, management, label, limit, expires_at, workspace=None):
        self.load()
        self._maybe('create')
        self.counter += 1
        value = f'sk-or-v1-NEWCANARY{self.counter:04d}0123456789abcdef'
        ident = f'ident{self.counter:08d}'
        self.keys[ident] = {'value': value, 'label': label, 'disabled': False, 'limit': limit, 'expires': expires_at,
                            'workspace': workspace or DEFAULT_WORKSPACE}
        self.save()
        if self.fail.get('create-lost'):      # created, but the answer never arrived
            raise hs.ProviderError('The fake answer was lost.')
        return value, ident

    def test_key(self, value):
        self.load()
        self._maybe('test')
        if not self.accepts(value):
            raise hs.ProviderError('OpenRouter answered HTTP 401.')

    def key_expiry(self, value):
        self.expiry_calls.append(value)
        self._maybe('expiry')
        if self.expiry_shape:
            raise hs.ProviderError('OpenRouter did not report an expiry date.')
        if value == MANAGEMENT:
            return self.management_expiry
        self.load()
        for key in self.keys.values():
            if key['value'] == value:
                return (key.get('expires') or '')[:10] or None
        raise hs.ProviderError('OpenRouter answered HTTP 401.')

    def set_disabled(self, management, ident, disabled):
        self.load()
        self._maybe('disable')
        if ident not in self.keys:
            raise hs.ProviderError('OpenRouter answered HTTP 404.', missing=True)
        self.keys[ident]['disabled'] = bool(disabled)
        self.save()

    def delete_key(self, management, ident):
        self.load()
        self._maybe('delete')
        if ident in self.fail_delete:
            raise hs.ProviderError('The fake delete failed.')
        self.keys.pop(ident, None)
        self.save()

    def find_by_label(self, management, label, workspace=None):
        """Like OpenRouter: one workspace at a time, the default one if none is named."""
        self.load()
        return [i for i, k in self.keys.items()
                if k['label'] == label and k.get('workspace', DEFAULT_WORKSPACE) == (workspace or DEFAULT_WORKSPACE)]

    def accepts(self, value):
        self.load()
        return any(k['value'] == value and not k['disabled'] for k in self.keys.values())

    def managed_active(self, persona):
        self.load()
        return {i: k for i, k in self.keys.items()
                if k['label'].startswith(f'haven-{persona}-') and not k['disabled']}


def env_value(path, variable='OPENROUTER_API_KEY'):
    if not os.path.exists(path):
        return None
    for line in open(path, 'rb').read().decode().split('\n'):
        if line.startswith(variable + '='):
            return line.split('=', 1)[1].strip('\r') or None
    return None


FAKE_POD = 'runpodCANARY' + '7' * 24


class FakeHost:
    """Launcher and Docker stand-in. The app reads its key when it starts."""

    def __init__(self, tree, provider):
        self.tree, self.provider = tree, provider
        self.restarts, self.snapshot = [], {}
        self.fail_restart = False
        self.hook = None

    def identity(self, persona):
        return hs.Identity(UID, GID, self.tree.data)

    def personas(self):
        return sorted(name[:-5] for name in os.listdir(self.tree.data) if name.endswith('_data'))

    def stack_env(self):
        path = os.path.join(self.tree.base, 'stack.env')
        if not os.path.exists(path):
            with open(path, 'w') as handle:
                handle.write(f'# stack\n{hs.RUNPOD_VARIABLE}={FAKE_POD}\nWEBUI_PORT=3000\n')
            os.chmod(path, 0o600)
        return hs.StackEnv(path, owner=UID)

    def apps(self, persona):
        return ['hermes']

    def restart(self, persona, app):
        if self.fail_restart:
            raise hs.Failed('The persona launcher could not restart hermes (exit 1).')
        self.restarts.append((persona, app))
        self.snapshot[persona] = env_value(self.tree.env(persona))
        if self.hook:
            self.hook()

    def running(self, persona, app):
        return self.provider.accepts(self.snapshot.get(persona))


class Tree:
    """A scratch persona data directory and key store."""

    def __init__(self, personas=('alpha', 'beta')):
        self.base = tempfile.mkdtemp(dir=SCRATCH)
        os.chmod(self.base, PRIVATE_DIR)
        self.data = os.path.join(self.base, 'data')
        self.store_path = os.path.join(self.base, 'secrets')
        os.mkdir(self.data, 0o700)
        os.mkdir(self.store_path, 0o700)
        for persona in personas:
            os.mkdir(os.path.join(self.data, f'{persona}_data'), 0o700)
            os.mkdir(os.path.join(self.data, f'{persona}_data', 'persona'), 0o700)
            with open(self.env(persona), 'w') as handle:
                handle.write('# Hermes settings\nHERMES_MODEL=x/y\nOTHER_KEY=keep-me\n')
            os.chmod(self.env(persona), 0o600)
        self.provider = FakeProvider()
        self.host = FakeHost(self, self.provider)

    def env(self, persona):
        return os.path.join(self.data, f'{persona}_data', 'persona', '.env')

    def store(self, device=DEVICE):
        return hs.Store(self.store_path, device_key_reader=lambda: device, owner_uid=UID)

    def manager(self, checkpoint=None, provider=None, host=None):
        manager = hs.Manager(self.store(), provider or self.provider, host or self.host, checkpoint=checkpoint)
        return manager

    def with_management(self):
        self.store().put('secret', 'openrouter-management', {'value': MANAGEMENT})
        return self

    def tree_text(self):
        """Every byte under the scratch tree except the persona env files."""
        found = b''
        for root, _, files in os.walk(self.base):
            for name in files:
                path = os.path.join(root, name)
                if name != '.env' and not os.path.islink(path):
                    found += open(path, 'rb').read()
        return found


def killer(step):
    def checkpoint(name):
        if name == step:
            raise hs.Killed()
    return checkpoint


@contextlib.contextmanager
def captured():
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        yield out, err


# --- Store -----------------------------------------------------------------------------

class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tree = Tree()

    def test_store(self):
        """Each case runs on fresh fixtures; a failure names its case."""
        def round_trip_is_encrypted_and_root_only():
            store = self.tree.store()
            store.put('secret', 'openrouter-management', {'value': MANAGEMENT})
            self.assertEqual(store.get('secret', 'openrouter-management')['value'], MANAGEMENT)
            path = os.path.join(self.tree.store_path, 'openrouter-management.secret')
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(self.tree.store_path).st_mode), 0o700)
            data = self.tree.tree_text()
            for needle in (MANAGEMENT.encode(), DEVICE, DEVICE.hex().encode(), hs.derive_store_key(DEVICE),
                           hs.derive_store_key(DEVICE).hex().encode()):
                self.assertNotIn(needle, data)
            self.assertEqual(os.listdir(self.tree.store_path), ['openrouter-management.secret'])

        def key_uses_its_own_info_string():
            keys = hs.load_persona_keys()
            self.assertNotEqual(hs.STORE_INFO, keys.WRAP_INFO)
            self.assertNotEqual(hs.derive_store_key(DEVICE), keys.wrapping_key(DEVICE))
            self.assertNotEqual(hs.derive_store_key(DEVICE), hs.derive_store_key(OTHER_DEVICE))

        def other_device_key_cannot_open_the_store():
            self.tree.store().put('secret', 'openrouter-management', {'value': MANAGEMENT})
            with self.assertRaises(hs.Refusal):
                self.tree.store(OTHER_DEVICE).get('secret', 'openrouter-management')

        def record_is_bound_to_its_name_and_kind():
            store = self.tree.store()
            store.put('secret', 'openrouter-persona-alpha', {'value': HAND})
            base = self.tree.store_path
            os.link(os.path.join(base, 'openrouter-persona-alpha.secret'), os.path.join(base, 'x'))
            os.unlink(os.path.join(base, 'x'))
            data = open(os.path.join(base, 'openrouter-persona-alpha.secret'), 'rb').read()
            for target in ('openrouter-persona-beta.secret', 'openrouter-persona-alpha.pending'):
                with open(os.path.join(base, target), 'wb') as handle:
                    handle.write(data)
                os.chmod(os.path.join(base, target), 0o600)
            with self.assertRaises(hs.Refusal):
                store.get('secret', 'openrouter-persona-beta')
            with self.assertRaises(hs.Refusal):
                store.get('pending', 'openrouter-persona-alpha')

        def tampering_is_detected():
            store = self.tree.store()
            store.put('secret', 'openrouter-management', {'value': MANAGEMENT})
            path = os.path.join(self.tree.store_path, 'openrouter-management.secret')
            record = open(path, 'rb').read()
            flipped = record[:-2] + (b'0' if record[-2:-1] != b'0' else b'1') + b'\n'
            open(path, 'wb').write(flipped)
            with self.assertRaises(hs.Refusal):
                store.get('secret', 'openrouter-management')

        def unsafe_store_files_and_directory_are_refused():
            store = self.tree.store()
            store.put('secret', 'openrouter-management', {'value': MANAGEMENT})
            path = os.path.join(self.tree.store_path, 'openrouter-management.secret')
            os.chmod(path, 0o640)
            with self.assertRaises(hs.Refusal):
                store.get('secret', 'openrouter-management')
            os.chmod(path, 0o600)
            os.link(path, path + '.link')
            with self.assertRaises(hs.Refusal):
                store.get('secret', 'openrouter-management')
            os.unlink(path + '.link')
            os.rename(path, path + '.real')
            os.symlink(path + '.real', path)
            with self.assertRaises(hs.Refusal):
                store.get('secret', 'openrouter-management')
            os.unlink(path)
            os.rename(path + '.real', path)
            os.chmod(self.tree.store_path, OPEN_DIR)
            with self.assertRaises(hs.Refusal):
                store.get('secret', 'openrouter-management')
            os.chmod(self.tree.store_path, PRIVATE_DIR)
            alias = self.tree.store_path + '-link'
            os.symlink(self.tree.store_path, alias)
            with self.assertRaises(hs.Refusal):
                hs.Store(alias, device_key_reader=lambda: DEVICE, owner_uid=UID).get('secret', 'openrouter-management')

        def unknown_secrets_are_refused():
            store = self.tree.store()
            for name in ('../x', 'openrouter-management/../x', 'cloudflare-zone', 'openrouter-persona-Hermes!',
                         'openrouter-persona-', 'github-token'):
                with self.subTest(name=name), self.assertRaises(hs.Refusal):
                    store.put('secret', name, {'value': HAND})
            with self.assertRaises(hs.Refusal):
                store.put('other', 'openrouter-management', {'value': HAND})
            self.assertEqual(os.listdir(self.tree.store_path), [])

        def missing_store_is_created_root_only():
            gone = os.path.join(self.tree.base, 'new-secrets')
            store = hs.Store(gone, device_key_reader=lambda: DEVICE, owner_uid=UID)
            self.assertIsNone(store.get('secret', 'openrouter-management'))
            store.put('secret', 'openrouter-management', {'value': MANAGEMENT})
            self.assertEqual(stat.S_IMODE(os.stat(gone).st_mode), 0o700)

        cases = (round_trip_is_encrypted_and_root_only, key_uses_its_own_info_string, other_device_key_cannot_open_the_store, record_is_bound_to_its_name_and_kind, tampering_is_detected, unsafe_store_files_and_directory_are_refused, unknown_secrets_are_refused, missing_store_is_created_root_only,)
        for case in cases:
            with self.subTest(case=case.__name__):
                self.setUp()
                case()


# --- Env file writer ----------------------------------------------------------------------

class EnvTests(unittest.TestCase):
    def setUp(self):
        self.tree = Tree()
        self.path = self.tree.env('alpha')
        self.env = hs.EnvFile('alpha', hs.Identity(UID, GID, self.tree.data))
        self.value = 'sk-or-v1-FRESHCANARY0123456789abcd'

    def write(self, data):
        with open(self.path, 'wb') as handle:
            handle.write(data)

    def test_env_file(self):
        """Each case runs on fresh fixtures; a failure names its case."""
        def only_the_managed_line_changes():
            original = b'# top\r\nA=1\nOPENROUTER_API_KEY="' + HAND.encode() + b'"\n\n  indented = yes\nZ=last'
            self.write(original)
            self.assertEqual(self.env.read_value(), HAND)
            self.env.replace(self.value, expect=HAND)
            expected = original.replace(b'OPENROUTER_API_KEY="' + HAND.encode() + b'"',
                                        b'OPENROUTER_API_KEY=' + self.value.encode())
            self.assertEqual(open(self.path, 'rb').read(), expected)
            self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
            self.assertEqual(os.stat(self.path).st_uid, UID)

        def a_missing_line_or_file_is_added_and_removed_cleanly():
            before = open(self.path, 'rb').read()
            self.env.replace(self.value, expect=None)
            self.assertEqual(open(self.path, 'rb').read(), before + b'OPENROUTER_API_KEY=' + self.value.encode() + b'\n')
            self.env.replace(None, expect=self.value)
            self.assertEqual(open(self.path, 'rb').read(), before)
            os.unlink(self.path)
            self.env.replace(self.value, expect=None)
            self.assertEqual(open(self.path, 'rb').read(), b'OPENROUTER_API_KEY=' + self.value.encode() + b'\n')
            self.write(b'NO_NEWLINE=1')
            self.env.replace(self.value, expect=None)
            self.assertEqual(open(self.path, 'rb').read(), b'NO_NEWLINE=1\nOPENROUTER_API_KEY=' + self.value.encode() + b'\n')

        def a_changed_value_is_not_overwritten():
            self.write(b'OPENROUTER_API_KEY=' + OUTSIDE.encode() + b'\nA=1\n')
            before = open(self.path, 'rb').read()
            with self.assertRaises(hs.ExternalChange):
                self.env.replace(self.value, expect=HAND)
            self.assertEqual(open(self.path, 'rb').read(), before)
            self.assertEqual(os.listdir(os.path.dirname(self.path)), ['.env'])

        def a_symlinked_env_file_is_refused():
            os.rename(self.path, self.path + '.real')
            os.symlink(self.path + '.real', self.path)
            real = open(self.path + '.real', 'rb').read()
            for action in (self.env.read_value, lambda: self.env.replace(self.value, expect=None)):
                with self.assertRaises(hs.Refusal):
                    action()
            self.assertEqual(open(self.path + '.real', 'rb').read(), real)
            self.assertTrue(os.path.islink(self.path))

        def a_hard_linked_env_file_is_refused():
            other = os.path.join(self.tree.base, 'elsewhere')
            os.link(self.path, other)
            before = open(other, 'rb').read()
            for action in (self.env.read_value, lambda: self.env.replace(self.value, expect=None)):
                with self.assertRaises(hs.Refusal):
                    action()
            self.assertEqual(open(other, 'rb').read(), before)

        def a_wrongly_owned_env_file_is_refused():
            wrong = hs.EnvFile('alpha', hs.Identity(UID + 1, GID, self.tree.data))
            before = open(self.path, 'rb').read()
            for action in (wrong.read_value, lambda: wrong.replace(self.value, expect=None)):
                with self.assertRaises(hs.Refusal):
                    action()
            self.assertEqual(open(self.path, 'rb').read(), before)

        def a_fifo_is_refused_without_blocking():
            os.unlink(self.path)
            os.mkfifo(self.path)
            with self.assertRaises(hs.Refusal):
                self.env.read_value()

        def a_linked_path_component_is_refused():
            real = os.path.join(self.tree.data, 'alpha_data', 'persona')
            os.rename(real, real + '.real')
            os.symlink(real + '.real', real)
            with self.assertRaises(hs.Refusal):
                self.env.read_value()
            os.unlink(real)
            os.rename(real + '.real', real)
            os.rename(os.path.join(self.tree.data, 'alpha_data'), os.path.join(self.tree.data, 'real'))
            os.symlink(os.path.join(self.tree.data, 'real'), os.path.join(self.tree.data, 'alpha_data'))
            with self.assertRaises(hs.Refusal):
                self.env.read_value()

        def unsafe_data_directories_are_refused():
            data = os.path.join(self.tree.data, 'alpha_data')
            os.chmod(data, GROUP_DIR)
            with self.assertRaises(hs.Refusal):
                self.env.read_value()
            os.chmod(data, PRIVATE_DIR)
            # The persona directory must belong to the persona (or root).
            with mock.patch.object(hs, 'ROOT_UID', UID + 1), self.assertRaises(hs.Refusal):
                hs.EnvFile('alpha', hs.Identity(UID + 2, GID, self.tree.data)).read_value()

        def ambiguous_lines_are_refused_and_unchanged():
            for body in (b'OPENROUTER_API_KEY=a\nOPENROUTER_API_KEY=b\n', b'OPENROUTER_API_KEY = spaced\n',
                         b'export OPENROUTER_API_KEY=x\n', b'  OPENROUTER_API_KEY=x\n'):
                with self.subTest(body=body):
                    self.write(body)
                    with self.assertRaises(hs.Refusal):
                        self.env.replace(self.value, expect=None)
                    self.assertEqual(open(self.path, 'rb').read(), body)

        def a_commented_line_is_not_the_variable():
            self.write(b'# OPENROUTER_API_KEY=old\nA=1\n')
            self.assertIsNone(self.env.read_value())
            self.env.replace(self.value, expect=None)
            self.assertEqual(open(self.path, 'rb').read(),
                             b'# OPENROUTER_API_KEY=old\nA=1\nOPENROUTER_API_KEY=' + self.value.encode() + b'\n')

        def a_value_that_could_inject_a_line_is_refused():
            before = open(self.path, 'rb').read()
            for value in ('sk-or-v1-abcdefghijklmnop\nEVIL=1', 'plain', 'sk-or-v1-short', '', 'sk-or-v1-abcdefghijklmnop ;x'):
                with self.subTest(value=value), self.assertRaises(hs.Refusal):
                    self.env.replace(value, expect=None)
            self.assertEqual(open(self.path, 'rb').read(), before)

        def unknown_destination_is_refused():
            with self.assertRaises(hs.Refusal):
                hs.EnvFile('alpha', hs.Identity(UID, GID, self.tree.data), destination='stack-env')
            self.assertEqual(list(hs.DESTINATIONS), ['openrouter-persona', 'github-persona'])
            self.assertEqual(hs.DESTINATIONS['openrouter-persona']['variable'], 'OPENROUTER_API_KEY')

        cases = (only_the_managed_line_changes, a_missing_line_or_file_is_added_and_removed_cleanly, a_changed_value_is_not_overwritten, a_symlinked_env_file_is_refused, a_hard_linked_env_file_is_refused, a_wrongly_owned_env_file_is_refused, a_fifo_is_refused_without_blocking, a_linked_path_component_is_refused, unsafe_data_directories_are_refused, ambiguous_lines_are_refused_and_unchanged, a_commented_line_is_not_the_variable, a_value_that_could_inject_a_line_is_refused, unknown_destination_is_refused,)
        for case in cases:
            with self.subTest(case=case.__name__):
                self.setUp()
                case()


# --- Rotation -------------------------------------------------------------------------------

class RotationBase(unittest.TestCase):
    def setUp(self):
        self.tree = Tree().with_management()
        self.provider, self.host = self.tree.provider, self.tree.host

    def create(self, **kwargs):
        return self.tree.manager().rotate('alpha', create=True, **kwargs)

    def assert_one_working_key(self, persona='alpha'):
        """The env value works at the provider, and Haven holds exactly that one managed key."""
        value = env_value(self.tree.env(persona))
        self.assertIsNotNone(value)
        self.assertTrue(self.provider.accepts(value), 'the key in the env file is refused')
        active = self.provider.managed_active(persona)
        managed = [i for i, k in active.items() if k['value'] == value]
        store = self.tree.store()
        self.assertIsNone(store.get('pending', f'openrouter-persona-{persona}'), 'a pending record is left')
        if managed:
            self.assertEqual(list(active), managed, 'a second managed key is still active')
            self.assertEqual(store.get('secret', f'openrouter-persona-{persona}')['value'], value)
        else:
            self.assertEqual(active, {}, 'a managed key is active but unused')

    def assert_other_untouched(self):
        self.assertEqual(env_value(self.tree.env('beta')), None)
        self.assertTrue(all(p == 'alpha' for p, _ in self.host.restarts))
        self.assertIn('OTHER_KEY=keep-me', open(self.tree.env('alpha')).read())


class RotationSteps(RotationBase):

    def test_rotation_steps(self):
        """Each case runs on fresh fixtures; a failure names its case."""
        def create_then_rotate_runs_all_six_steps():
            seen = []
            self.assertEqual(self.tree.manager(checkpoint=seen.append).rotate('alpha', create=True), 'created')
            self.assertEqual(seen, STEPS)
            first = env_value(self.tree.env('alpha'))
            self.assert_one_working_key()
            key = next(iter(self.provider.managed_active('alpha').values()))
            self.assertEqual(key['limit'], hs.DEFAULT_LIMIT)
            self.assertRegex(key['expires'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
            self.assertEqual(self.tree.manager().rotate('alpha'), 'rotated')
            second = env_value(self.tree.env('alpha'))
            self.assertNotEqual(first, second)
            self.assertFalse(self.provider.accepts(first), 'the old key still works')
            self.assert_one_working_key()
            self.assertEqual(self.host.restarts, [('alpha', 'hermes')] * 2)
            self.assert_other_untouched()
            text = open(self.tree.env('alpha')).read()
            self.assertEqual(text.count('OPENROUTER_API_KEY='), 1)
            self.assertTrue(text.startswith('# Hermes settings\nHERMES_MODEL=x/y\nOTHER_KEY=keep-me\n'))

        def the_old_key_works_until_the_last_step_and_the_pending_record_is_written_first():
            self.create()
            old = env_value(self.tree.env('alpha'))
            store = self.tree.store()
            states = {}

            def look(step):
                pending = store.get('pending', 'openrouter-persona-alpha')
                states[step] = (self.provider.accepts(old), env_value(self.tree.env('alpha')) == old,
                                bool(pending and pending['new']))
            self.tree.manager(checkpoint=look).rotate('alpha')
            self.assertEqual(states['created'], (True, True, False))
            self.assertEqual(states['recorded'], (True, True, True), 'pending is recorded before any env write')
            self.assertEqual(states['written'], (True, False, True))
            self.assertEqual(states['committed'], (True, False, True))
            self.assertEqual(states['deleted-old'], (False, False, True))

        def limit_is_the_requested_monthly_limit():
            manager = self.tree.manager()
            manager.limit = 25
            manager.rotate('alpha', create=True)
            self.assertEqual(next(iter(self.provider.managed_active('alpha').values()))['limit'], 25)
            self.assertEqual(self.tree.store().get('secret', 'openrouter-persona-alpha')['limit'], 25)

        def create_refuses_a_persona_that_has_a_key_and_rotate_one_that_has_none():
            with self.assertRaises(hs.Refusal):
                self.tree.manager().rotate('alpha')
            self.create()
            with self.assertRaises(hs.Refusal):
                self.create()

        def bad_persona_names_are_refused():
            for name in ('', '../x', 'Alpha', 'hermes', 'a/b', 'x' * 40, '-a'):
                with self.subTest(name=name), self.assertRaises(hs.Refusal):
                    self.tree.manager().rotate(name, create=True)
            self.assertEqual(self.provider.keys, {})

        def no_management_key_means_nothing_happens():
            tree = Tree()
            with self.assertRaises(hs.Refusal):
                tree.manager().rotate('alpha', create=True)
            self.assertEqual((tree.provider.keys, tree.host.restarts), ({}, []))

        def a_hand_entered_key_needs_take_over_and_is_never_deleted():
            hand = self.provider.seed(HAND)
            with open(self.tree.env('alpha'), 'a') as handle:
                handle.write(f'OPENROUTER_API_KEY={HAND}\n')
            with self.assertRaises(hs.Refusal):
                self.create()
            self.assertEqual(env_value(self.tree.env('alpha')), HAND)
            self.create(take_over=True)
            self.assertNotEqual(env_value(self.tree.env('alpha')), HAND)
            self.assertIn(hand, self.provider.keys, 'Haven must not delete a key it never made')
            self.assert_one_working_key()

        cases = (create_then_rotate_runs_all_six_steps, the_old_key_works_until_the_last_step_and_the_pending_record_is_written_first, limit_is_the_requested_monthly_limit, create_refuses_a_persona_that_has_a_key_and_rotate_one_that_has_none, bad_persona_names_are_refused, no_management_key_means_nothing_happens, a_hand_entered_key_needs_take_over_and_is_never_deleted,)
        for case in cases:
            with self.subTest(case=case.__name__):
                self.setUp()
                case()


class RotationFailures(RotationBase):
    def seeded(self):
        self.create()
        return env_value(self.tree.env('alpha'))

    def test_rotation_failures(self):
        """Each case runs on fresh fixtures; a failure names its case."""
        def every_provider_and_host_failure_leaves_one_working_key():
            cases = [('create', {}), ('create-lost', {}), ('test', {}), ('restart', {}), ('not-running', {})]
            for flow in ('create', 'rotate'):
                for name, _ in cases:
                    with self.subTest(flow=flow, failure=name):
                        self.setUp()
                        old = self.seeded() if flow == 'rotate' else None
                        manager = self.tree.manager()
                        if name in ('create', 'create-lost', 'test'):
                            self.provider.fail[name] = True
                        elif name == 'restart':
                            self.host.fail_restart = True
                        else:
                            self.host.running = lambda persona, app: False
                        with self.assertRaises(hs.Failed):
                            manager.rotate('alpha', create=flow == 'create')
                        self.provider.fail.clear()
                        self.host.fail_restart = False
                        self.assertEqual(env_value(self.tree.env('alpha')), old, 'the old value must be back')
                        if flow == 'rotate':
                            self.assertTrue(self.provider.accepts(old))
                        # Only the old key may remain at the provider; no new key is left behind.
                        expected = {i for i, k in self.provider.keys.items() if k['value'] == old} if old else set()
                        self.assertEqual(set(self.provider.keys), expected, 'a new key was left at the provider')
                        self.assertIsNone(self.tree.store().get('pending', 'openrouter-persona-alpha'))

        def a_failed_env_write_leaves_the_old_key():
            old = self.seeded()
            with mock.patch.object(hs.EnvFile, 'replace', side_effect=OSError('disk full')):
                with self.assertRaises(hs.Failed):
                    self.tree.manager().rotate('alpha')
            self.assertEqual(env_value(self.tree.env('alpha')), old)
            self.assert_one_working_key()

        def a_failed_restart_puts_the_old_value_back_and_restarts_again():
            old = self.seeded()
            self.host.restarts.clear()
            self.host.running = lambda persona, app: self.provider.accepts(self.host.snapshot.get(persona)) and len(self.host.restarts) > 1
            with self.assertRaises(hs.Failed):
                self.tree.manager().rotate('alpha')
            self.assertEqual(env_value(self.tree.env('alpha')), old)
            self.assertEqual(len(self.host.restarts), 2, 'one restart for the new key, one back to the old')
            self.assert_one_working_key()

        def a_delete_failure_in_the_last_step_is_finished_by_recover():
            old = self.seeded()
            old_ident = next(iter(self.provider.managed_active('alpha')))
            self.provider.fail_delete.add(old_ident)
            with self.assertRaises(hs.Failed) as caught:
                self.tree.manager().rotate('alpha')
            self.assertTrue(caught.exception.retry)
            self.assertEqual(len(self.provider.managed_active('alpha')), 2)
            self.assertNotEqual(env_value(self.tree.env('alpha')), old)
            restarts = len(self.host.restarts)
            self.provider.fail_delete.clear()
            self.assertIn('old key was removed', self.tree.manager().recover('alpha'))
            self.assertEqual(len(self.host.restarts), restarts, 'finishing must not restart the app again')
            self.assertFalse(self.provider.accepts(old))
            self.assert_one_working_key()

        def a_failed_cleanup_after_a_failed_step_is_retried():
            old = self.seeded()
            self.provider.fail['test'] = True
            self.provider.fail['delete'] = True
            with self.assertRaises((hs.Failed, hs.ProviderError)):
                self.tree.manager().rotate('alpha')
            self.assertEqual(env_value(self.tree.env('alpha')), old)
            self.provider.fail.clear()
            self.tree.manager().recover('alpha')
            self.assertEqual(env_value(self.tree.env('alpha')), old)
            self.assert_one_working_key()

        cases = (every_provider_and_host_failure_leaves_one_working_key, a_failed_env_write_leaves_the_old_key, a_failed_restart_puts_the_old_value_back_and_restarts_again, a_delete_failure_in_the_last_step_is_finished_by_recover, a_failed_cleanup_after_a_failed_step_is_retried,)
        for case in cases:
            with self.subTest(case=case.__name__):
                self.setUp()
                case()


class Workspaces(RotationBase):
    """A new key goes to the OpenRouter workspace of the key it replaces."""

    def moved(self):
        """A managed key that the owner moved to another workspace. Its value stays the same."""
        self.create()
        ident, = self.provider.managed_active('alpha')
        self.provider.keys[ident]['workspace'] = OWN_WORKSPACE
        self.provider.save()
        return ident

    def where(self):
        self.assert_one_working_key()
        key, = self.provider.managed_active('alpha').values()
        return key['workspace']

    def test_a_first_key_and_an_unmoved_key_stay_in_the_default_workspace(self):
        self.create()
        self.assertEqual(self.where(), DEFAULT_WORKSPACE)
        self.tree.manager().rotate('alpha')
        self.assertEqual(self.where(), DEFAULT_WORKSPACE)

    def test_each_rotation_after_a_move_stays_in_the_workspace(self):
        old = self.moved()
        for _ in range(2):
            self.assertEqual(self.tree.manager().rotate('alpha'), 'rotated')
            self.assertEqual(self.where(), OWN_WORKSPACE)
        self.assertNotIn(old, self.provider.keys)

    def test_a_key_deleted_at_openrouter_is_replaced_in_its_last_known_workspace(self):
        self.moved()
        self.tree.manager().rotate('alpha')
        self.provider.keys.clear()
        self.provider.save()
        self.assertEqual(self.tree.manager().rotate('alpha'), 'rotated')
        self.assertEqual(self.where(), OWN_WORKSPACE)

    def test_an_unreadable_workspace_changes_nothing(self):
        self.moved()
        before, old = dict(self.provider.keys), env_value(self.tree.env('alpha'))
        self.provider.fail['workspace'] = True
        with self.assertRaises(hs.Failed):
            self.tree.manager().rotate('alpha')
        self.assertEqual((self.provider.keys, env_value(self.tree.env('alpha'))), (before, old))
        self.assertIsNone(self.tree.store().get('pending', 'openrouter-persona-alpha'))

    def test_a_key_whose_value_was_lost_is_removed_from_the_workspace(self):
        old = self.moved()
        self.provider.fail['create-lost'] = True
        with self.assertRaises(hs.Failed):
            self.tree.manager().rotate('alpha')
        self.assertEqual(list(self.provider.keys), [old])


class Interruptions(RotationBase):
    def run_killed(self, flow, step):
        manager = self.tree.manager(checkpoint=killer(step))
        try:
            manager.rotate('alpha', create=flow == 'create')
        except hs.Killed:
            pass
        else:
            self.fail(f'{step} was never reached')

    def test_interruptions(self):
        """Each case runs on fresh fixtures; a failure names its case."""
        def a_kill_at_every_step_leaves_one_working_key():
            for flow in ('create', 'rotate'):
                for step in STEPS:
                    with self.subTest(flow=flow, step=step):
                        self.setUp()
                        if flow == 'rotate':
                            self.create()
                        self.run_killed(flow, step)
                        # The next run, whichever command, finishes or undoes it first.
                        self.tree.manager().recover('alpha')
                        if flow == 'create' and step in ('lock', 'intent', 'created', 'recorded', 'tested'):
                            self.assertIsNone(env_value(self.tree.env('alpha')))
                            self.assertEqual(self.provider.keys, {})
                        else:
                            self.assert_one_working_key()
                        self.assertEqual(self.provider.managed_active('beta'), {})
                        # And a normal run afterwards works.
                        if self.tree.store().get('secret', 'openrouter-persona-alpha'):
                            self.tree.manager().rotate('alpha')
                        else:
                            self.create()
                        self.assert_one_working_key()

        def the_next_command_recovers_without_being_asked():
            for step in STEPS:
                with self.subTest(step=step):
                    self.setUp()
                    self.create()
                    self.run_killed('rotate', step)
                    self.tree.manager().rotate('alpha')
                    self.assert_one_working_key()
                    self.assertEqual(len(self.provider.keys), 1)

        def a_kill_while_undoing_a_failed_check_is_recovered():
            for step in ('restored', 'new-deleted'):
                with self.subTest(step=step):
                    self.setUp()
                    old = (self.create(), env_value(self.tree.env('alpha')))[1]
                    self.host.running = lambda persona, app: False
                    with self.assertRaises(hs.Killed):
                        self.tree.manager(checkpoint=killer(step)).rotate('alpha')
                    del self.host.running
                    self.tree.manager().recover('alpha')
                    self.assertEqual(env_value(self.tree.env('alpha')), old)
                    self.assert_one_working_key()

        def a_second_kill_during_recovery_is_still_recoverable():
            self.create()
            self.run_killed('rotate', 'written')
            with self.assertRaises(hs.Killed):
                self.tree.manager(checkpoint=killer('stored')).recover('alpha')
            self.tree.manager().recover('alpha')
            self.assert_one_working_key()

        def a_kill_after_creating_but_before_recording_leaves_no_orphan_key():
            self.run_killed('create', 'created')
            self.assertEqual(len(self.provider.keys), 1, 'the key exists at the provider only')
            self.tree.manager().recover('alpha')
            self.assertEqual(self.provider.keys, {})

        def a_kill_with_a_hand_key_in_place_keeps_it_working():
            self.provider.seed(HAND)
            with open(self.tree.env('alpha'), 'a') as handle:
                handle.write(f'OPENROUTER_API_KEY={HAND}\n')
            for step in STEPS:
                with self.subTest(step=step):
                    manager = self.tree.manager(checkpoint=killer(step))
                    with self.assertRaises(hs.Killed):
                        manager.rotate('alpha', create=True, take_over=True)
                    self.tree.manager().recover('alpha')
                    value = env_value(self.tree.env('alpha'))
                    self.assertTrue(self.provider.accepts(value))
                    self.assertLessEqual(len(self.provider.managed_active('alpha')), 1)
                    self.assertIsNone(self.tree.store().get('pending', 'openrouter-persona-alpha'))
                    # Reset for the next step: back to the hand key only.
                    self.provider.keys = {i: k for i, k in self.provider.keys.items() if k['label'] == 'hand-made'}
                    self.tree.store().delete('secret', 'openrouter-persona-alpha')
                    self.host.snapshot.clear()
                    text = ''.join(l for l in open(self.tree.env('alpha')).read().splitlines(True)
                                   if not l.startswith('OPENROUTER_API_KEY='))
                    open(self.tree.env('alpha'), 'w').write(text + f'OPENROUTER_API_KEY={HAND}\n')

        cases = (a_kill_at_every_step_leaves_one_working_key, the_next_command_recovers_without_being_asked, a_kill_while_undoing_a_failed_check_is_recovered, a_second_kill_during_recovery_is_still_recoverable, a_kill_after_creating_but_before_recording_leaves_no_orphan_key, a_kill_with_a_hand_key_in_place_keeps_it_working,)
        for case in cases:
            with self.subTest(case=case.__name__):
                self.setUp()
                case()


class ExternalChanges(RotationBase):

    def test_external_changes(self):
        """Each case runs on fresh fixtures; a failure names its case."""
        def a_value_changed_outside_haven_stops_the_rotation():
            self.create()
            mine = env_value(self.tree.env('alpha'))
            outside = self.provider.seed(OUTSIDE)
            text = open(self.tree.env('alpha')).read().replace(mine, OUTSIDE)
            open(self.tree.env('alpha'), 'w').write(text)
            keys, restarts = dict(self.provider.keys), list(self.host.restarts)
            with self.assertRaises(hs.ExternalChange):
                self.tree.manager().rotate('alpha')
            self.assertEqual(env_value(self.tree.env('alpha')), OUTSIDE)
            self.assertEqual((self.provider.keys, self.host.restarts), (keys, restarts))
            entry = self.tree.store().get('secret', 'openrouter-persona-alpha')
            self.assertIn('outside', entry['result'])
            self.assertEqual(entry['value'], mine, 'Haven keeps the record until the owner decides')
            self.assertIn(outside, self.provider.keys)
            # Taking over replaces the outside value and removes Haven's unused key.
            self.tree.manager().rotate('alpha', take_over=True)
            self.assertNotEqual(env_value(self.tree.env('alpha')), OUTSIDE)
            self.assertIn(outside, self.provider.keys, 'the outside key is the owner to delete')
            self.assert_one_working_key()

        def a_removed_value_also_counts_as_changed():
            self.create()
            open(self.tree.env('alpha'), 'w').write('A=1\n')
            with self.assertRaises(hs.ExternalChange):
                self.tree.manager().rotate('alpha')

        def a_change_while_the_rotation_runs_is_never_overwritten():
            self.create()
            mine = env_value(self.tree.env('alpha'))

            def edit(step):
                if step == 'tested':
                    text = open(self.tree.env('alpha')).read().replace(mine, OUTSIDE)
                    open(self.tree.env('alpha'), 'w').write(text)
            before = len(self.provider.keys)
            with self.assertRaises(hs.ExternalChange):
                self.tree.manager(checkpoint=edit).rotate('alpha')
            self.assertEqual(env_value(self.tree.env('alpha')), OUTSIDE)
            self.assertEqual(len(self.provider.keys), before, 'the new key must be deleted')
            self.assertIsNone(self.tree.store().get('pending', 'openrouter-persona-alpha'))

        def a_change_after_an_interruption_stops_recovery_and_removes_the_unused_key():
            self.create()
            mine = env_value(self.tree.env('alpha'))
            manager = self.tree.manager(checkpoint=killer('recorded'))
            with self.assertRaises(hs.Killed):
                manager.rotate('alpha')
            text = open(self.tree.env('alpha')).read().replace(mine, OUTSIDE)
            open(self.tree.env('alpha'), 'w').write(text)
            self.assertIn('outside Haven', self.tree.manager().recover('alpha'))
            self.assertEqual(env_value(self.tree.env('alpha')), OUTSIDE)
            self.assertEqual(len(self.provider.keys), 1)
            self.assertIsNone(self.tree.store().get('pending', 'openrouter-persona-alpha'))

        cases = (a_value_changed_outside_haven_stops_the_rotation, a_removed_value_also_counts_as_changed, a_change_while_the_rotation_runs_is_never_overwritten, a_change_after_an_interruption_stops_recovery_and_removes_the_unused_key,)
        for case in cases:
            with self.subTest(case=case.__name__):
                self.setUp()
                case()


class Lifecycle(RotationBase):

    def test_lifecycle(self):
        """Each case runs on fresh fixtures; a failure names its case."""
        def disable_enable_delete():
            self.create()
            ident = next(iter(self.provider.managed_active('alpha')))
            value = env_value(self.tree.env('alpha'))
            self.assertEqual(self.tree.manager().disable('alpha'), 'disabled')
            self.assertTrue(self.provider.keys[ident]['disabled'])
            self.assertFalse(self.provider.accepts(value))
            with self.assertRaises(hs.Refusal):
                self.tree.manager().rotate('alpha')
            self.assertEqual(self.tree.manager().disable('alpha', enable=True), 'enabled')
            self.assertTrue(self.provider.accepts(value))
            restarts = len(self.host.restarts)
            self.assertEqual(self.tree.manager().delete('alpha'), 'deleted')
            self.assertEqual(self.provider.keys, {})
            self.assertIsNone(self.tree.store().get('secret', 'openrouter-persona-alpha'))
            self.assertEqual(len(self.host.restarts), restarts, 'none of these restart the app')
            self.assertEqual(self.tree.manager().delete('alpha'), 'nothing to delete')

        def enable_makes_a_new_key_when_the_provider_lost_it():
            self.create()
            lost = next(iter(self.provider.keys))
            self.tree.manager().disable('alpha')
            del self.provider.keys[lost]
            self.assertEqual(self.tree.manager().disable('alpha', enable=True), 'rotated')
            self.assert_one_working_key()

        def a_delete_failure_is_reported_and_retried():
            self.create()
            self.provider.fail['delete'] = True
            with self.assertRaises(hs.Failed) as caught:
                self.tree.manager().delete('alpha')
            self.assertTrue(caught.exception.retry)
            self.assertEqual(self.tree.store().get('secret', 'openrouter-persona-alpha')['state'], 'deleting')
            with self.assertRaises(hs.Refusal):
                self.tree.manager().disable('alpha')
            self.provider.fail.clear()
            self.assertEqual(self.tree.manager().delete('alpha'), 'deleted')
            self.assertEqual(self.provider.keys, {})

        def a_provider_failure_never_changes_the_recorded_state_of_disable():
            self.create()
            self.provider.fail['disable'] = True
            with self.assertRaises(hs.Failed):
                self.tree.manager().disable('alpha')
            self.assertEqual(self.tree.store().get('secret', 'openrouter-persona-alpha')['state'], 'active')

        def disable_without_a_key_is_refused():
            with self.assertRaises(hs.Refusal):
                self.tree.manager().disable('alpha')

        cases = (disable_enable_delete, enable_makes_a_new_key_when_the_provider_lost_it, a_delete_failure_is_reported_and_retried, a_provider_failure_never_changes_the_recorded_state_of_disable, disable_without_a_key_is_refused,)
        for case in cases:
            with self.subTest(case=case.__name__):
                self.setUp()
                case()


# --- No value anywhere it must not be ------------------------------------------------------------

class NoLeaks(RotationBase):
    def command(self, *argv, stdin=b'', manager=None):
        factory = (lambda: manager) if manager else (lambda: self.tree.manager())
        with captured() as (out, err), mock.patch.object(hs, 'apply_lock', contextlib.nullcontext):
            code = hs.main(list(argv), factory,
                           stdin=io.TextIOWrapper(io.BytesIO(stdin)))
        return code, out.getvalue() + err.getvalue()

    def all_canaries(self):
        found = {MANAGEMENT, HAND, OUTSIDE}
        for key in self.provider.keys.values():
            found.add(key['value'])
        return {c for c in found if c}

    def test_no_leaks(self):
        """Each case runs on fresh fixtures; a failure names its case."""
        def flows_print_no_value():
            outputs = []
            code, text = self.command('set-management', 'openrouter', stdin=(MANAGEMENT + '\n').encode(),
                                      manager=self.tree.manager(provider=self.provider))
            self.assertEqual(code, 0)
            outputs.append(text)
            for argv in (('create', 'alpha'), ('rotate', 'alpha'), ('disable', 'alpha'), ('enable', 'alpha'),
                         ('list',), ('recover',), ('delete', 'alpha'), ('rotate', 'ghost-one'), ('bogus',),
                         ('rotate', 'alpha', '--limit', '5'), ('rotate', MANAGEMENT)):
                code, text = self.command(*argv)
                outputs.append(text)
                if argv[0] == 'create':
                    self.assertEqual(code, 0, text)
            joined = '\n'.join(outputs)
            self.assertTrue(joined.strip())
            for canary in self.all_canaries() | {'CANARY'}:
                self.assertNotIn(canary, joined)
            self.assertNotIn('Traceback', joined)

        def failures_print_no_value_even_if_a_message_carries_one():
            self.create()
            value = env_value(self.tree.env('alpha'))
            self.provider.test_key = mock.Mock(side_effect=hs.ProviderError(f'refused {MANAGEMENT} and {value}'))
            code, text = self.command('rotate', 'alpha')
            self.assertEqual(code, 2)
            self.assertNotIn(MANAGEMENT, text)
            self.assertNotIn(value, text)
            self.assertIn('[hidden]', text)
            self.host.fail_restart = False
            self.host.restart = mock.Mock(side_effect=hs.Failed(f'launcher said {value}'))
            self.provider.test_key = lambda v: None
            code, text = self.command('rotate', 'alpha')
            self.assertNotIn(value, text)

        def an_unexpected_exception_shows_its_type_only():
            self.create()
            self.provider.create_key = mock.Mock(side_effect=RuntimeError(f'boom {MANAGEMENT}'))
            code, text = self.command('rotate', 'alpha')
            self.assertEqual(code, 2)
            self.assertIn('RuntimeError', text)
            self.assertNotIn(MANAGEMENT, text)
            self.assertNotIn('Traceback', text)

        def files_hold_no_plaintext_value_outside_the_env_file():
            self.create()
            self.tree.manager().rotate('alpha')
            data = self.tree.tree_text()
            for canary in self.all_canaries() | {b'CANARY'.decode()}:
                self.assertNotIn(canary.encode(), data)
            self.assertNotIn(DEVICE, data)
            self.assertNotIn(hs.derive_store_key(DEVICE), data)
            self.assertEqual(sorted(os.listdir(self.tree.store_path)),
                             ['openrouter-management.secret', 'openrouter-persona-alpha.secret'])
            # Neither the stored values nor the pending record are readable without the key.
            for name in os.listdir(self.tree.store_path):
                self.assertTrue(open(os.path.join(self.tree.store_path, name), 'rb').read().startswith(b'haven-secret v1 '))

        def the_launcher_gets_no_value_in_arguments_or_environment():
            os.makedirs(os.environ['HAVEN_PERSONA_DECLARATIONS'], mode=0o700, exist_ok=True)
            declaration = os.path.join(os.environ['HAVEN_PERSONA_DECLARATIONS'], 'alpha.env')
            with open(declaration, 'w') as handle:
                handle.write('PERSONA_ID=alpha\nPERSONA_APPS=hermes\n')
            os.chmod(declaration, 0o600)
            calls = []

            def fake_run(argv, **kwargs):
                calls.append((argv, kwargs))
                return subprocess.CompletedProcess(argv, 0, b'', b'')
            with mock.patch.dict(os.environ, {'LEAK': MANAGEMENT, 'HAVEN_SECRET_VALUE': HAND}), \
                    mock.patch.object(hs.subprocess, 'run', fake_run), \
                    mock.patch.object(hs, 'DECLARATIONS', os.environ['HAVEN_PERSONA_DECLARATIONS']):
                hs.Host().restart('alpha', 'hermes')
            (argv, kwargs), = calls
            self.assertEqual(argv, ['bash', hs.LAUNCHER, 'restart', 'hermes'])
            self.assertEqual(set(kwargs['env']), {'PATH', 'LC_ALL'})
            blob = json.dumps([argv, kwargs['env']])
            for canary in (MANAGEMENT, HAND, 'CANARY'):
                self.assertNotIn(canary, blob)

        def the_launcher_reads_the_whole_declaration_on_stdin():
            directory = os.environ['HAVEN_PERSONA_DECLARATIONS']
            os.makedirs(directory, mode=0o700, exist_ok=True)
            declaration = os.path.join(directory, 'alpha.env')
            text = 'PERSONA_ID=alpha\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n'
            with open(declaration, 'w') as handle:
                handle.write(text)
            os.chmod(declaration, 0o600)
            launcher = os.path.join(SCRATCH, 'fake-launcher.sh')
            with open(launcher, 'w') as handle:
                handle.write('#!/bin/bash\ncmp -s - "$2" || { echo "stdin differs" >&2; exit 1; }\n')
            with mock.patch.object(hs, 'DECLARATIONS', directory), mock.patch.object(hs, 'LAUNCHER', launcher):
                hs.Host().restart('alpha', declaration)

        def declaration_checks():
            directory = os.environ['HAVEN_PERSONA_DECLARATIONS']
            os.makedirs(directory, mode=0o700, exist_ok=True)
            path = os.path.join(directory, 'alpha.env')
            with mock.patch.object(hs, 'DECLARATIONS', directory), \
                    mock.patch.object(hs.subprocess, 'run', lambda argv, **kw: subprocess.CompletedProcess(argv, 0, b'', b'')):
                open(path, 'w').write('PERSONA_ID=other\n')
                os.chmod(path, 0o600)
                with self.assertRaises(hs.Refusal):
                    hs.Host().restart('alpha', 'hermes')
                open(path, 'w').write('PERSONA_ID=alpha\n')
                os.chmod(path, GROUP_WRITABLE_FILE)
                with self.assertRaises(hs.Refusal):
                    hs.Host().restart('alpha', 'hermes')
                os.chmod(path, 0o600)
                os.link(path, path + '.2')
                with self.assertRaises(hs.Refusal):
                    hs.Host().restart('alpha', 'hermes')
                os.unlink(path + '.2')
                os.unlink(path)
                os.symlink('/etc/passwd', path)
                with self.assertRaises(hs.Refusal):
                    hs.Host().restart('alpha', 'hermes')
                os.unlink(path)

        def source_never_prints_or_logs_directly():
            source = open(os.path.join(HERE, 'haven-secrets.py')).read()
            for forbidden in ('print(', 'import logging', 'import traceback', 'traceback.', 'argparse',
                              'os.putenv', 'shell=True'):
                self.assertNotIn(forbidden, source, forbidden)

        def scrubber_hides_what_it_has_seen_and_key_shapes():
            scrubber = hs.Scrubber()
            scrubber.add('plain-token-12345678')
            self.assertEqual(scrubber.clean('a plain-token-12345678, b'), 'a [hidden], b')
            self.assertEqual(scrubber.clean('other-token-12345678 and ' + HAND), 'other-token-12345678 and [hidden]')
            self.assertFalse(any('plain-token' in digest for digest in scrubber.digests))

        cases = (flows_print_no_value, failures_print_no_value_even_if_a_message_carries_one, an_unexpected_exception_shows_its_type_only, files_hold_no_plaintext_value_outside_the_env_file, the_launcher_gets_no_value_in_arguments_or_environment, the_launcher_reads_the_whole_declaration_on_stdin, declaration_checks, source_never_prints_or_logs_directly, scrubber_hides_what_it_has_seen_and_key_shapes,)
        for case in cases:
            with self.subTest(case=case.__name__):
                self.setUp()
                case()


class ProviderRequests(unittest.TestCase):
    """The real OpenRouter class against a fake opener: fixed host, no redirects, no body leaks."""

    def setUp(self):
        self.provider = hs.OpenRouter()
        self.requests = []

    def answer(self, status=200, body=b'{}'):
        def open_(request, timeout=None):
            self.requests.append(request)
            if status != 200:
                import urllib.error
                raise urllib.error.HTTPError(request.full_url, status, 'x', {}, io.BytesIO(body))
            return _Response(body)
        self.provider.opener = mock.Mock(open=open_)

    def test_openrouter_requests(self):
        """Each case runs on fresh fixtures; a failure names its case."""
        def create_sends_only_a_key_management_request_to_the_fixed_host():
            value = 'sk-or-v1-PROVIDERCANARY0123456789abcd'
            self.answer(body=json.dumps({'key': value, 'data': {'hash': 'abcdef012345'}}).encode())
            got = self.provider.create_key(MANAGEMENT, 'haven-alpha-1', 10, '2027-04-23T00:00:00Z')
            self.assertEqual(got, (value, 'abcdef012345'))
            request, = self.requests
            self.assertEqual(request.full_url, 'https://openrouter.ai/api/v1/keys')
            self.assertEqual(request.get_method(), 'POST')
            self.assertEqual(request.get_header('Authorization'), 'Bearer ' + MANAGEMENT)
            body = json.loads(request.data)
            self.assertEqual(sorted(body), ['expires_at', 'limit', 'limit_reset', 'name'])
            self.assertEqual(body['limit_reset'], 'monthly')
            self.provider.create_key(MANAGEMENT, 'haven-alpha-1', 10, '2027-04-23T00:00:00Z', OWN_WORKSPACE)
            self.assertEqual(json.loads(self.requests[1].data), dict(body, workspace_id=OWN_WORKSPACE))
            self.assertNotIn(MANAGEMENT, request.full_url + request.data.decode())

        def errors_carry_the_status_and_never_the_body():
            self.answer(status=401, body=f'denied {MANAGEMENT}'.encode())
            with self.assertRaises(hs.ProviderError) as caught:
                self.provider.verify_management(MANAGEMENT)
            self.assertNotIn(MANAGEMENT, str(caught.exception))
            self.assertIn('401', str(caught.exception))
            self.answer(status=404)
            with self.assertRaises(hs.ProviderError) as caught:
                self.provider.set_disabled(MANAGEMENT, 'abcdef012345', True)
            self.assertTrue(caught.exception.missing)
            self.provider.delete_key(MANAGEMENT, 'abcdef012345')   # a missing key is already deleted

        def unexpected_answers_and_identifiers_are_refused():
            self.answer(body=b'{"key": "not-a-key", "data": {"hash": "abcdef012345"}}')
            with self.assertRaises(hs.ProviderError):
                self.provider.create_key(MANAGEMENT, 'l', 10, 'x')
            self.answer(body=b'<html>')
            with self.assertRaises(hs.ProviderError):
                self.provider.verify_management(MANAGEMENT)
            self.answer()
            self.requests.clear()
            for ident in ('../x', 'a/b', 'a?b', '', 'short'):
                with self.subTest(ident=ident), self.assertRaises(hs.ProviderError):
                    self.provider.delete_key(MANAGEMENT, ident)
            self.assertEqual(self.requests, [], 'a bad identifier must not reach the network')

        def a_redirect_is_never_followed():
            import urllib.request
            handler = hs._NoRedirect()
            self.assertIsNone(handler.redirect_request(mock.Mock(), None, 302, 'x', {}, 'https://evil.example/'))
            self.assertTrue(any(isinstance(h, hs._NoRedirect) for h in self.provider.opener.handlers))
            self.assertTrue(self.provider.BASE.startswith('https://openrouter.ai/'))
            self.assertTrue(any(isinstance(h, urllib.request.HTTPSHandler) for h in self.provider.opener.handlers))

        def find_by_label_pages():
            pages = [json.dumps({'data': [{'name': 'a', 'hash': 'aaaaaaaa11'}, {'name': 'b', 'hash': 'bbbbbbbb22'}]}),
                     json.dumps({'data': [{'name': 'b', 'hash': 'cccccccc33'}]}), json.dumps({'data': []})]
            self.provider._call = lambda method, path, bearer, body=None: json.loads(pages.pop(0))
            self.assertEqual(self.provider.find_by_label(MANAGEMENT, 'b'), ['bbbbbbbb22', 'cccccccc33'])

        def the_workspace_is_read_and_the_search_stays_in_it():
            self.answer(body=json.dumps({'data': {'workspace_id': OWN_WORKSPACE}}).encode())
            self.assertEqual(self.provider.workspace_of(MANAGEMENT, 'abcdef012345'), OWN_WORKSPACE)
            request, = self.requests
            self.assertEqual((request.full_url, request.get_method(), request.data),
                             ('https://openrouter.ai/api/v1/keys/abcdef012345', 'GET', None))
            for body in (b'{"data": {}}', b'{"data": {"workspace_id": null}}', b'{"data": {"workspace_id": "a&offset=9"}}', b'[]'):
                with self.subTest(body=body):
                    self.answer(body=body)
                    with self.assertRaises(hs.ProviderError):
                        self.provider.workspace_of(MANAGEMENT, 'abcdef012345')
            self.answer(status=404)
            self.assertIsNone(self.provider.workspace_of(MANAGEMENT, 'abcdef012345'))
            self.answer(status=403)
            with self.assertRaises(hs.ProviderError):
                self.provider.workspace_of(MANAGEMENT, 'abcdef012345')
            self.answer()
            self.requests.clear()
            self.provider.find_by_label(MANAGEMENT, 'b', OWN_WORKSPACE)
            self.assertEqual(self.requests[0].full_url,
                             f'https://openrouter.ai/api/v1/keys?offset=0&workspace_id={OWN_WORKSPACE}')

        def expiry_lookup_reads_the_keys_own_date_over_the_fixed_host():
            self.answer(body=b'{"data": {"expires_at": "2027-03-01T23:30:00-05:00"}}')
            self.assertEqual(self.provider.key_expiry(MANAGEMENT), '2027-03-02')
            request, = self.requests
            self.assertEqual((request.full_url, request.get_method(), request.data), ('https://openrouter.ai/api/v1/key', 'GET', None))
            self.assertEqual(request.get_header('Authorization'), 'Bearer ' + MANAGEMENT)
            self.assertNotIn(MANAGEMENT, request.full_url)
            self.answer(body=b'{"data": {"expires_at": null}}')
            self.assertIsNone(self.provider.key_expiry(MANAGEMENT))
            self.answer(body=b'{"data": {"expires_at": "2027-03-01T00:00:00Z"}}')
            self.assertEqual(self.provider.key_expiry(MANAGEMENT), '2027-03-01')
            for body in (b'{"data": {}}', b'{"data": {"expires_at": "soon"}}', b'{"data": {"expires_at": 5}}',
                         b'{"data": {"expires_at": "1999-01-01T00:00:00Z"}}', b'[]', b'{"data": 3}', b'<html>'):
                with self.subTest(body=body):
                    self.answer(body=body)
                    with self.assertRaises(hs.ProviderError):
                        self.provider.key_expiry(MANAGEMENT)
            self.answer(status=401, body=f'denied {MANAGEMENT}'.encode())
            with self.assertRaises(hs.ProviderError) as caught:
                self.provider.key_expiry(MANAGEMENT)
            self.assertNotIn(MANAGEMENT, str(caught.exception))

        cases = (expiry_lookup_reads_the_keys_own_date_over_the_fixed_host, create_sends_only_a_key_management_request_to_the_fixed_host, errors_carry_the_status_and_never_the_body, unexpected_answers_and_identifiers_are_refused, a_redirect_is_never_followed, find_by_label_pages, the_workspace_is_read_and_the_search_stays_in_it,)
        for case in cases:
            with self.subTest(case=case.__name__):
                self.setUp()
                case()


class ExpiryLookup(RotationBase):
    """#592: the key's own expiry is looked up, recorded and shown without a manual date."""

    def run_tool(self, *argv):
        with captured() as (out, err), mock.patch.object(hs, 'apply_lock', contextlib.nullcontext):
            code = hs.main(list(argv), lambda: self.tree.manager())
        return code, out.getvalue() + err.getvalue()

    def entry(self, name='openrouter-management'):
        return self.tree.store().get('secret', name)

    def test_expiry_lookup(self):
        """Each case runs on fresh fixtures; a failure names its case."""
        def a_pasted_management_key_gets_its_date_and_feeds_keys_to_renew():
            self.provider.management_expiry = '2027-05-01'
            with mock.patch.object(hs, 'read_value', return_value=MANAGEMENT):
                code, text = self.run_tool('set-management', 'openrouter')
            self.assertEqual(code, 0, text)
            self.assertIn('date recorded', text)
            self.assertEqual(self.provider.expiry_calls, [MANAGEMENT])
            row = self.tree.manager().listing()['secrets'][0]
            self.assertEqual((row['expiry'], row['expires']), ('date', '2027-05-01'))
            reminder, = self.tree.manager().listing()['reminders']
            self.assertEqual((reminder['name'], reminder['date'], reminder['source']),
                             ('openrouter-management', '2027-05-01', 'provider'))

        def a_null_date_means_never_expires_and_drops_only_a_provider_date():
            manager = self.tree.manager()
            manager.set_reminder('openrouter-management', 'Management key', '2027-03-01')
            self.assertEqual(manager.look_up_expiry('openrouter-management'), 'never')
            self.assertEqual(self.entry()['expiry'], 'never')
            self.assertEqual(manager.listing()['reminders'][0]['source'], 'owner', 'the owner date stays')
            self.provider.management_expiry = '2027-05-01'
            manager.look_up_expiry('openrouter-management')
            self.provider.management_expiry = None
            manager.look_up_expiry('openrouter-management')
            self.assertEqual(manager.store.names('reminder'), [], 'a stale provider date is removed')

        def a_failed_lookup_keeps_the_old_date_and_says_so():
            manager = self.tree.manager()
            self.provider.management_expiry = '2027-05-01'
            manager.look_up_expiry('openrouter-management')
            for mode in ('fail', 'shape'):
                self.provider.fail['expiry'] = mode == 'fail'
                self.provider.expiry_shape = mode == 'shape'
                self.assertEqual(manager.look_up_expiry('openrouter-management'), 'failed')
                row = manager.listing()['secrets'][0]
                self.assertEqual((row['expiry'], row['expires']), ('failed', '2027-05-01'))
                self.assertEqual(manager.listing()['reminders'][0]['date'], '2027-05-01')
            self.assertEqual(self.entry()['value'], MANAGEMENT)

        def persona_keys_record_their_creation_date_and_refresh_skips_recent_lookups():
            self.create()
            persona = 'openrouter-persona-alpha'
            manager = self.tree.manager()
            code, text = self.run_tool('refresh-expiry')
            self.assertEqual(code, 0, text)
            self.assertEqual(self.entry(persona)['expiry'], 'date')
            self.assertRegex(self.entry(persona)['expires'], r'^20[0-9]{2}-[0-9]{2}-[0-9]{2}$')
            self.provider.expiry_calls.clear()
            self.assertEqual(self.run_tool('refresh-expiry', '--stale')[0], 0)
            self.assertEqual(self.provider.expiry_calls, [], 'looked up within a day')
            manager.clock = lambda: time.time() + 2 * 86400
            manager.refresh_expiry(stale_only=True)
            self.assertEqual(len(self.provider.expiry_calls), 2)
            self.assertEqual(self.provider.expiry_calls[0], MANAGEMENT, 'the management key goes first')
            # A rotation clears the old key's date; unreachable stops the pass; other states are skipped.
            self.tree.manager().rotate('alpha')
            self.assertIsNone(self.entry(persona).get('expiry'))
            self.provider.expiry_calls.clear()
            self.provider.fail['expiry'] = True
            self.tree.manager().refresh_expiry()
            self.assertEqual(self.provider.expiry_calls, [MANAGEMENT, self.entry(persona)['value']])
            self.tree.manager().disable('alpha')
            self.provider.expiry_calls.clear()
            self.tree.manager().refresh_expiry()
            self.assertEqual(self.provider.expiry_calls, [MANAGEMENT])

        def no_key_reaches_any_output_argument_or_record():
            self.create()
            self.provider.management_expiry = '2027-05-01'
            code, text = self.run_tool('refresh-expiry')
            listing = json.dumps(self.tree.manager().listing())
            for value in self.provider_values():
                self.assertNotIn(value, text + listing)
                self.assertNotIn(value.encode(), self.tree.tree_text())
            self.assertEqual(self.run_tool('refresh-expiry', 'extra')[0], 1)
            self.assertEqual(self.run_tool('list', '--stale')[0], 1)
            self.assertEqual(self.run_tool('refresh-expiry', '--json')[0], 1)

        cases = (a_pasted_management_key_gets_its_date_and_feeds_keys_to_renew, a_null_date_means_never_expires_and_drops_only_a_provider_date,
                 a_failed_lookup_keeps_the_old_date_and_says_so, persona_keys_record_their_creation_date_and_refresh_skips_recent_lookups,
                 no_key_reaches_any_output_argument_or_record)
        for case in cases:
            with self.subTest(case=case.__name__):
                self.setUp()
                case()

    def provider_values(self):
        return [MANAGEMENT] + [k['value'] for k in self.provider.keys.values()]


class Timer(RotationBase):
    """rotate-due and health (#572), with the fake provider and host."""

    DAY = 86400

    def created(self, persona='alpha', **policy):
        manager = self.tree.manager()
        manager.rotate(persona, create=True)
        if policy:
            manager.set_policy(persona, policy)
        return self.tree.store().get('secret', f'openrouter-persona-{persona}')

    def at(self, days, hour, rotated, checkpoint=None):
        """A manager whose clock is `days` after the rotation, at `hour` UTC."""
        when = (rotated // self.DAY + days) * self.DAY + hour * 3600 + 300
        manager = self.tree.manager(checkpoint=checkpoint)
        manager.clock = lambda: when
        return manager

    def test_a_key_rotates_only_when_due_in_its_hour_and_once_a_day(self):
        entry = self.created(hour=3, interval_days=7)
        rotated, old = entry['rotated'], entry['value']
        for days, hour in ((6, 3), (8, 2), (8, 6), (8, 14)):
            self.assertIsNone(self.at(days, hour, rotated).rotate_if_due('alpha'), (days, hour))
        self.assertEqual(env_value(self.tree.env('alpha')), old)
        self.assertEqual(self.at(8, 4, rotated).rotate_if_due('alpha'), 'key rotated')
        self.assertNotEqual(env_value(self.tree.env('alpha')), old)

    def test_off_disabled_and_unmanaged_keys_are_left_alone(self):
        rotated = self.created(auto=False, interval_days=7)['rotated']
        self.assertIsNone(self.at(30, 3, rotated).rotate_if_due('alpha'))
        self.assertIsNone(self.at(30, 3, rotated).rotate_if_due('beta'))
        self.tree.manager().set_policy('alpha', {'auto': True})
        self.tree.manager().disable('alpha')
        self.assertIsNone(self.at(30, 3, rotated).rotate_if_due('alpha'))

    def test_a_failed_rotation_is_recorded_tried_once_a_day_and_reported(self):
        entry = self.created(interval_days=7)
        rotated = entry['rotated']
        self.tree.provider.fail['create'] = True
        with self.assertRaises(hs.Failed):
            self.at(8, 3, rotated).rotate_if_due('alpha')
        self.assertIsNone(self.at(8, 4, rotated).rotate_if_due('alpha'))
        self.assertEqual(env_value(self.tree.env('alpha')), entry['value'])
        rows = self.at(11, 12, rotated).health()
        self.assertIn(('fail', 'openrouter-persona-alpha: last rotation failed: rotation did not finish'), rows)
        self.assertIn(('fail', 'openrouter-persona-alpha: rotation is overdue'), rows)
        self.assertNotIn('sk-or-', str(rows))

    def test_health_reports_dates_and_passes_when_all_is_well(self):
        self.created()
        manager = self.tree.manager()
        self.assertEqual(manager.health(), [('warn', 'openrouter-management: no expiry or replace-by date is recorded')])
        today = hs.datetime.datetime.fromtimestamp(manager.clock(), hs.datetime.timezone.utc).date()
        for days, level in ((-1, 'fail'), (5, 'fail'), (20, 'warn'), (200, 'pass')):
            manager.set_reminder('openrouter-management', 'management key', (today + hs.datetime.timedelta(days)).isoformat())
            self.assertEqual([row[0] for row in manager.health()], [level], days)

    def test_a_held_lock_is_skipped_and_exits_busy(self):
        self.created()
        original = hs.apply_lock

        @contextlib.contextmanager
        def held():
            raise hs.Busy()
            yield

        hs.apply_lock = held
        try:
            with captured() as (_, err):
                code = hs.rotate_due(self.tree.manager)
        finally:
            hs.apply_lock = original
        self.assertEqual(code, hs.BUSY)
        self.assertIn('trying again', err.getvalue())


class RunPodKey(RotationBase):
    """set-runpod (#572): a fake RunPod, a scratch stack env file and no Docker."""

    NEW = 'rpa_NEWCANARY0123456789ABCDEFGHIJKLMNOP'
    OLD = 'rpa_OLDCANARY0123456789ABCDEFGHIJKLMNOP'

    def setUp(self):
        super().setUp()
        self.path = os.path.join(self.tree.base, 'stack.env')
        with open(self.path, 'w') as handle:
            handle.write(f'A=1\nRUNPOD_POD_ID=abcd1234efgh\nRUNPOD_API_KEY={self.OLD}\nB=2\n')
        os.chmod(self.path, 0o600)
        self.restarts, self.down, self.refuse, self.tested = [], 0, False, []
        test = self

        def restart_webui():
            test.restarts.append(env_value(test.path, 'RUNPOD_API_KEY'))
            if len(test.restarts) <= test.down:
                raise hs.Failed('Open WebUI did not stay up.')

        class Fake:
            def test_key(self, value, pod):
                test.tested.append((value, pod))
                if test.refuse:
                    raise hs.ProviderError('RunPod answered HTTP 401.')

        self.tree.host.stack_env = lambda: hs.StackEnv(self.path, owner=UID)
        self.tree.host.restart_webui = restart_webui
        self.provider = Fake

    def install(self, value=None):
        with captured() as (out, err):
            try:
                hs.set_runpod(self.tree.manager(), value or self.NEW, self.provider())
                failure = None
            except (hs.Refusal, hs.Failed) as exc:
                failure = str(exc)
        self.assertNotIn('CANARY', out.getvalue() + err.getvalue() + str(failure))
        return failure

    def test_the_command_warns_about_the_pods_copy_of_the_key(self):
        with captured() as (out, _), mock.patch.object(hs.os, 'geteuid', return_value=UID):
            hs.run_command(['set-runpod'], self.tree.manager, stdin=io.TextIOWrapper(io.BytesIO(self.NEW.encode())),
                           runpod_factory=self.provider)
        self.assertLess(out.getvalue().index('pod template'), out.getvalue().index('delete the old'))

    def test_a_tested_key_replaces_only_its_line_and_restarts_open_webui(self):
        self.assertIsNone(self.install())
        self.assertEqual(open(self.path).read(),
                         f'A=1\nRUNPOD_POD_ID=abcd1234efgh\nRUNPOD_API_KEY={self.NEW}\nB=2\n')
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual((self.tested, self.restarts), ([(self.NEW, 'abcd1234efgh')], [self.NEW]))
        rows = self.tree.manager().listing()['secrets']
        self.assertIn(('runpod-api', 'pasted'), [(r['name'], r['kind']) for r in rows])
        self.assertIn(('warn', 'runpod-api: no replace-by date is recorded'), self.tree.manager().health())

    def test_a_refused_key_changes_nothing_and_a_dead_webui_gets_the_old_key_back(self):
        before = open(self.path).read()
        self.refuse = True
        self.assertIn('nothing was changed', self.install())
        self.refuse, self.down = False, 1
        self.assertIn('old key was put back', self.install())
        self.assertEqual(open(self.path).read(), before)
        self.assertEqual(self.restarts, [self.NEW, self.OLD])

    def test_the_runpod_key_is_never_sent_to_openrouter(self):
        self.assertIsNone(self.install())
        self.tree.manager().refresh_expiry()
        self.assertEqual(self.tree.manager().look_up_expiry('runpod-api'), 'skipped')
        self.assertNotIn(self.NEW, self.tree.provider.expiry_calls)

    def test_other_providers_keys_and_unsafe_files_are_refused(self):
        for value in (MANAGEMENT, 'github_pat_' + 'a1' * 30, 'ghp_' + 'a1' * 20, 'short'):
            self.assertIsNone(hs.RUNPOD_VALUE.fullmatch(value), value[:6])
        os.chmod(self.path, GROUP_WRITABLE_FILE)
        self.assertIn('only root can write', self.install())
        self.assertEqual(self.restarts, [])


class GitHubToken(RotationBase):
    """set-github (#572): a fake GitHub; nothing leaves the machine."""

    OLD = 'github_pat_OLDCANARY_' + 'a1' * 20
    NEW = 'github_pat_NEWCANARY_' + 'b2' * 20

    def setUp(self):
        super().setUp()
        test = self
        self.refuse, self.revoke_fails, self.revoked, self.up = None, False, [], True
        self.tree.host.running = lambda persona, app: test.up

        class Fake:
            expires = '2027-03-24'

            def check(self, value, repositories):
                if test.refuse:
                    raise hs.ProviderError(test.refuse)
                return self.expires

            def revoke(self, value):
                if test.revoke_fails:
                    raise hs.ProviderError('GitHub could not be reached.')
                test.revoked.append(value)

        self.github = Fake()

    def install(self, value, persona='alpha', **kwargs):
        with captured() as (out, err):
            try:
                result = hs.set_github(self.tree.manager(), persona, value, 'code', ['o/r'], self.github, **kwargs)
            except (hs.Refusal, hs.Failed, hs.ExternalChange) as exc:
                result = exc
        self.assertNotIn('CANARY', out.getvalue() + err.getvalue() + str(result))
        return result

    def token(self, persona='alpha'):
        return env_value(self.tree.env(persona), 'GH_TOKEN')

    def test_install_renew_and_revoke_only_what_haven_held(self):
        with open(self.tree.env('alpha'), 'a') as handle:
            handle.write('GH_TOKEN=ghp_handmade\n')
        self.assertEqual(self.install(self.OLD), {'held': False, 'foreign': True, 'revoked': True})
        self.assertEqual((self.token(), self.revoked), (self.OLD, []))
        self.assertIn('OTHER_KEY=keep-me', open(self.tree.env('alpha')).read())
        self.assertIsNone(self.token('beta'))
        self.assertEqual(self.tree.host.restarts, [('alpha', 'hermes')])
        self.revoke_fails = True
        self.assertFalse(self.install(self.NEW)['revoked'])
        self.assertIn(('warn', 'github-persona-alpha: the previous token is not revoked yet'),
                      self.tree.manager().health())
        self.revoke_fails = False
        self.assertTrue(hs.revoke_old(self.tree.manager(), 'github-persona-alpha', self.github))
        self.assertEqual(self.revoked, [self.OLD])
        row = [r for r in self.tree.manager().listing()['secrets'] if r['kind'] == 'github'][0]
        self.assertEqual((row['expires'], row['preset'], row['repos']), ('2027-03-24', 'code', ['o/r']))
        self.assertNotIn('CANARY', json.dumps(self.tree.manager().listing()))

    def test_refusals_change_nothing_and_a_dead_app_gets_the_old_value_back(self):
        self.refuse = 'The token cannot reach o/r.'
        self.assertIn('nothing was changed', str(self.install(self.NEW)))
        self.refuse = None
        with open(self.tree.env('alpha'), 'a') as handle:
            handle.write('GH_TOKEN=ghp_handmade\n')
        self.up = False
        self.assertIn('put back', str(self.install(self.NEW)))
        self.assertEqual((self.token(), self.revoked), ('ghp_handmade', []))
        self.assertIsNone(self.tree.store().get('secret', 'github-persona-alpha'))
        self.assertIsNone(hs.GITHUB_VALUE.fullmatch('ghp_' + 'a1' * 20))

    def test_outside_changes_need_take_over_and_shared_tokens_are_not_revoked(self):
        self.install(self.OLD)
        self.install(self.OLD, persona='beta')
        path = self.tree.env('alpha')
        text = open(path).read().replace(self.OLD, 'ghp_changedoutside')
        with open(path, 'w') as handle:
            handle.write(text)
        self.assertIsInstance(self.install(self.NEW), hs.ExternalChange)
        self.assertTrue(self.install(self.NEW, take_over=True)['revoked'])
        self.assertEqual((self.token(), self.revoked), (self.NEW, []))   # beta still uses the old one
        with captured():
            self.assertEqual(self.tree.manager().delete_github('beta', self.github), 'deleted')
        self.assertEqual(self.revoked, [self.OLD])
        self.assertIsNone(self.tree.store().get('secret', 'github-persona-beta'))

    def test_no_expiry_shows_as_no_date(self):
        self.github.expires = None
        self.install(self.NEW)
        self.assertIn(('warn', 'github-persona-alpha: no expiry date is set'), self.tree.manager().health())

    def test_the_client_refuses_an_unreachable_repository(self):
        client = hs.GitHub()

        def call(path, bearer=None, body=None):
            if path == '/repos/o/hidden':
                raise hs.ProviderError('GitHub answered HTTP 404.')
            return {'GitHub-Authentication-Token-Expiration': '2027-03-24 00:00:00 UTC'}

        client._call = call
        self.assertEqual(client.check(self.NEW, ['o/r']), '2027-03-24')
        with self.assertRaisesRegex(hs.ProviderError, 'cannot reach o/hidden'):
            client.check(self.NEW, ['o/r', 'o/hidden'])


class KeyCheck(RotationBase):
    """The comparison of the persona keys: fixed codes and names, never a value."""

    SHARED = 'tvly-CANARY0123456789abcdef'

    def add(self, persona, text):
        with open(self.tree.env(persona), 'a') as handle:
            handle.write(text)

    def findings(self):
        before = self.tree.tree_text(), [open(self.tree.env(p)).read() for p in ('alpha', 'beta')]
        with captured() as (out, err):
            self.assertEqual(hs.run_command(['check'], lambda: self.tree.manager()), hs.OK)
        self.assertNotIn('CANARY', out.getvalue() + err.getvalue())
        self.assertEqual(before, (self.tree.tree_text(), [open(self.tree.env(p)).read() for p in ('alpha', 'beta')]))
        result = json.loads(out.getvalue())
        return [(r['code'], r['name'], r['personas']) for r in result['findings']], result

    def test_separate_keys_pass(self):
        self.host.stack_env()
        self.create()
        self.tree.manager().rotate('beta', create=True)
        self.add('alpha', 'TAVILY_API_KEY=your-key-goes-right-here\nMODEL_NAME=shared-model-name-0123456789\n')
        self.add('beta', 'TAVILY_API_KEY=your-key-goes-right-here\nMODEL_NAME=shared-model-name-0123456789\n')
        found, result = self.findings()
        self.assertEqual((found, result['personas'], result['keys']), ([], 2, 2))

    def test_a_key_in_two_personas_is_found_in_any_spelling_and_profile(self):
        self.host.stack_env()
        self.add('alpha', f'export TAVILY_API_KEY="{self.SHARED}"\n')
        path = os.path.join(self.tree.data, 'beta_data', 'persona', 'profiles', 'work')
        os.makedirs(path, mode=0o700)
        with open(os.path.join(path, '.env'), 'w') as handle:
            handle.write(f"SEARCH_TOKEN = '{self.SHARED}'\n")
        self.assertEqual(self.findings()[0], [('shared', 'TAVILY_API_KEY', ['alpha', 'beta'])])
        with captured() as (out, _):
            hs.run_command(['health'], lambda: self.tree.manager())
        self.assertIn('fail\tTAVILY_API_KEY is the same key in more than one persona: alpha, beta', out.getvalue())
        self.assertNotIn('CANARY', out.getvalue())

    def test_the_same_key_twice_in_one_persona_is_not_shared(self):
        self.host.stack_env()
        self.add('alpha', f'A_KEY={self.SHARED}\nB_KEY={self.SHARED}\n')
        self.assertEqual(self.findings()[0], [])

    def test_a_haven_key_inside_a_persona_is_found_under_any_name(self):
        self.host.stack_env()
        store = self.tree.store()
        store.put('secret', 'cloudflare-r2', {'value': 'cfat_CANARY' + 'r' * 40, 'ident': 'a' * 32})
        half = hs.r2_pair('a' * 32, 'cfat_CANARY' + 'r' * 40)[1]
        self.add('alpha', f'NOTE={MANAGEMENT}\n')
        self.add('beta', f'AWS_SECRET_ACCESS_KEY={half}\nMY_POD={FAKE_POD}\n')
        self.assertEqual(self.findings()[0], [('infrastructure', 'AWS_SECRET_ACCESS_KEY', ['beta']),
                                              ('infrastructure', 'MY_POD', ['beta']), ('infrastructure', 'NOTE', ['alpha'])])

    def test_a_changed_key_a_canvas_key_and_a_key_shaped_name(self):
        self.host.stack_env()
        self.create()
        value = env_value(self.tree.env('alpha'))
        with open(self.tree.env('alpha'), 'w') as handle:
            handle.write(f'OPENROUTER_API_KEY={HAND}\n')
        self.tree.store().put('secret', 'openrouter-canvas-beta', {'value': HAND, 'state': 'active'})
        self.assertEqual(self.findings()[0], [('changed', 'OPENROUTER_API_KEY', ['alpha']),
                                              ('shared', 'OPENROUTER_API_KEY', ['alpha', 'beta'])])
        self.tree.store().put('pending', 'openrouter-persona-alpha', {'step': 'created'})      # a rotation is under way
        self.assertNotIn('changed', [f[0] for f in self.findings()[0]])
        self.assertNotIn(value, str(self.findings()))
        name = 'A1B2C3D4E5F6G7H8I9J0K1L2_KEY'
        self.add('alpha', f'{name}={self.SHARED}\n')
        self.add('beta', f'{name}={self.SHARED}\n')
        self.assertIn(('shared', 'another variable', ['alpha', 'beta']), self.findings()[0])

    def test_what_cannot_be_read_is_reported_and_the_rest_is_still_checked(self):
        os.unlink(self.tree.env('alpha'))
        os.symlink(self.tree.env('beta'), self.tree.env('alpha'))
        with unittest.mock.patch.object(self.host, 'stack_env', side_effect=hs.Refusal('CANARY')):
            self.assertEqual(self.findings()[0], [('unreadable', 'ENV_FILE', ['alpha']), ('unreadable', 'STACK_ENV', [])])


class NamedProfiles(RotationBase):
    """A named Hermes profile has its own env file, which wins over the default one (#572)."""

    NEW = 'github_pat_NEWCANARY_' + 'b2' * 20

    def profile(self, name, text='', persona='alpha'):
        path = os.path.join(self.tree.data, f'{persona}_data', 'persona', 'profiles', name)
        os.makedirs(path, mode=0o700)
        with open(os.path.join(path, '.env'), 'w') as handle:
            handle.write('PROFILE_KEY=keep\n' + text)
        return os.path.join(path, '.env')

    def managed(self):
        """alpha with one key in its default profile and in the named profile work, and one keyless profile."""
        self.create()
        value = env_value(self.tree.env('alpha'))
        self.work = self.profile('work', f'OPENROUTER_API_KEY={value}\n')
        self.other = self.profile('codex')
        return value

    def assert_same_working_key(self):
        self.assert_one_working_key()
        self.assertEqual(env_value(self.work), env_value(self.tree.env('alpha')))
        self.assertIsNone(env_value(self.other), 'a profile without the key must not get one')
        self.assertIn('PROFILE_KEY=keep', open(self.work).read())

    def test_rotation_covers_each_profile_that_has_the_key(self):
        old = self.managed()
        self.host.restarts.clear()
        self.tree.manager().rotate('alpha')
        self.assert_same_working_key()
        self.assertFalse(self.provider.accepts(old))
        self.assertEqual(self.host.restarts, [('alpha', 'hermes')])
        self.assertEqual(stat.S_IMODE(os.stat(self.work).st_mode), 0o600)

    def test_a_profile_with_its_own_key_needs_take_over(self):
        old = self.managed()
        own = self.provider.seed(HAND)
        with open(self.work, 'w') as handle:
            handle.write(f'OPENROUTER_API_KEY={HAND}\nPROFILE_KEY=keep\n')
        with self.assertRaises(hs.ExternalChange):
            self.tree.manager().rotate('alpha')
        self.assertEqual((env_value(self.work), env_value(self.tree.env('alpha'))), (HAND, old))
        self.tree.manager().rotate('alpha', take_over=True)
        self.assert_same_working_key()
        self.assertIn(own, self.provider.keys, 'Haven must not delete a key it never made')
        self.setUp()
        self.profile('work', f'OPENROUTER_API_KEY={HAND}\n')
        with self.assertRaises(hs.Refusal):
            self.create()

    def test_every_failure_puts_each_profile_back(self):
        for failure in ('restart', 'not-running', 'second-write', 'changed'):
            with self.subTest(failure=failure):
                self.setUp()
                old = self.managed()
                self.provider.seed(HAND)
                with open(self.work, 'w') as handle:
                    handle.write(f'OPENROUTER_API_KEY={HAND}\nPROFILE_KEY=keep\n')
                manager, patch, expected = self.tree.manager(), contextlib.nullcontext(), HAND
                if failure == 'restart':
                    self.host.fail_restart = True
                elif failure == 'not-running':
                    self.host.running = lambda persona, app: False
                elif failure == 'second-write':
                    real = hs.EnvFile.replace

                    def replace(env, value, expect):
                        if env.below and 'NEWCANARY' in value:
                            raise OSError('disk full')
                        return real(env, value, expect)
                    patch = mock.patch.object(hs.EnvFile, 'replace', replace)
                else:
                    expected = OUTSIDE

                    def edit(step):
                        if step == 'tested':
                            with open(self.work, 'w') as handle:
                                handle.write(f'OPENROUTER_API_KEY={OUTSIDE}\n')
                    manager = self.tree.manager(checkpoint=edit)
                with patch, self.assertRaises((hs.Failed, hs.ExternalChange)):
                    manager.rotate('alpha', take_over=True)
                self.assertEqual((env_value(self.tree.env('alpha')), env_value(self.work)), (old, expected))
                self.assertEqual(len(self.provider.managed_active('alpha')), 1, 'the new key must be deleted')
                self.assertIsNone(self.tree.store().get('pending', 'openrouter-persona-alpha'))

    def test_a_kill_between_or_after_the_writes_is_recovered(self):
        for step in STEPS + ['between']:
            with self.subTest(step=step):
                self.setUp()
                self.managed()
                real = hs.EnvFile.replace

                def replace(env, value, expect):
                    if step == 'between' and env.below:
                        raise hs.Killed()
                    return real(env, value, expect)
                with mock.patch.object(hs.EnvFile, 'replace', replace), self.assertRaises(hs.Killed):
                    self.tree.manager(checkpoint=killer(step)).rotate('alpha')
                if step == 'between':
                    self.assertNotEqual(env_value(self.work), env_value(self.tree.env('alpha')))
                self.tree.manager().recover('alpha')
                self.assert_same_working_key()
                self.tree.manager().rotate('alpha')
                self.assert_same_working_key()

    def test_a_profile_removed_during_an_interruption_does_not_block_recovery(self):
        self.managed()
        with self.assertRaises(hs.Killed):
            self.tree.manager(checkpoint=killer('written')).rotate('alpha')
        os.unlink(self.work)
        os.rmdir(os.path.dirname(self.work))
        self.assertIn('new key is in use', self.tree.manager().recover('alpha'))
        self.assert_one_working_key()

    def test_a_record_from_before_named_profiles_is_still_recovered(self):
        self.managed()
        with self.assertRaises(hs.Killed):
            self.tree.manager(checkpoint=killer('recorded')).rotate('alpha')
        store = self.tree.store()
        pending = store.get('pending', 'openrouter-persona-alpha')
        del pending['old']['profiles']
        store.put('pending', 'openrouter-persona-alpha', pending)
        self.assertIn('old key stays', self.tree.manager().recover('alpha'))
        self.assert_same_working_key()

    def test_unsafe_profiles_are_refused_before_a_key_is_made(self):
        for kind in ('linked-profile', 'linked-directory', 'linked-file'):
            with self.subTest(kind=kind):
                self.setUp()
                self.managed()
                profiles = os.path.dirname(os.path.dirname(self.work))
                if kind == 'linked-profile':
                    os.symlink(os.path.dirname(self.work), os.path.join(profiles, 'alias'))
                elif kind == 'linked-directory':
                    os.rename(profiles, profiles + '-real')
                    os.symlink(profiles + '-real', profiles)
                else:
                    os.rename(self.work, self.work + '.real')
                    os.symlink(self.work + '.real', self.work)
                before = dict(self.provider.keys)
                with self.assertRaises(hs.Refusal):
                    self.tree.manager().rotate('alpha')
                self.assertEqual(self.provider.keys, before)
        for name in ('../x', '.import-ciso', 'a/b', 'UP'):
            with self.assertRaises(hs.Refusal):
                hs.EnvFile('alpha', hs.Identity(UID, GID, self.tree.data), profile=name)

    def install(self, up=True, **kwargs):
        self.host.running = lambda persona, app: up
        github = mock.Mock()
        github.check.return_value = '2027-03-24'
        return hs.set_github(self.tree.manager(), 'alpha', self.NEW, 'read', ['o/r'], github, **kwargs)

    def test_a_github_token_reaches_every_profile_and_is_undone_everywhere(self):
        self.managed()
        with open(self.work, 'a') as handle:
            handle.write('GH_TOKEN=ghp_handmade\n')
        paths = (self.tree.env('alpha'), self.work, self.other)
        with self.assertRaises(hs.Failed):
            self.install(up=False)
        self.assertEqual([env_value(p, 'GH_TOKEN') for p in paths], [None, 'ghp_handmade', None])
        self.assertTrue(self.install()['foreign'])
        self.assertEqual([env_value(p, 'GH_TOKEN') for p in paths], [self.NEW] * 3)
        self.assertIsNone(env_value(self.tree.env('beta'), 'GH_TOKEN'))
        with open(self.other, 'w') as handle:
            handle.write('GH_TOKEN=ghp_changedoutside\n')
        with self.assertRaises(hs.ExternalChange):
            self.install()


class FakeCanvas:
    """The pinned Agent Server's behaviour as tested for #600: a connection's key is never given back, the active
    settings and each conversation hold their own copy, and a write moves the connection's update time."""

    def __init__(self, clock):
        self.clock, self.rows, self.active, self.running, self.mode, self.calls = clock, {}, None, 0, 'up', []

    def add(self, key, name=hs.CANVAS_CONNECTION, ident='conn1'):
        self.rows[ident] = {'key': key, 'name': name, 'updated': int(self.clock())}

    def link(self, ident='conn1'):
        """The owner activates an LLM profile linked to the connection."""
        self.active = {'id': ident, 'key': self.rows[ident]['key']}

    def keys(self):
        """Every key a new conversation could use."""
        return [r['key'] for r in self.rows.values()] + ([self.active['key']] if self.active else [])

    def __call__(self, persona, request):
        self.calls.append(request['op'])
        mode, op = self.mode, request['op']
        if mode == 'down' or mode == f'down-at-{op}':
            raise hs.NotReady('Canvas is not running.')
        if mode == f'refuse-{op}':
            raise hs.Refusal('Canvas refused the request (HTTP 422).')
        brief = lambda i: {'id': i, 'name': self.rows[i]['name'], 'updated': self.rows[i]['updated']}   # noqa: E731
        if op == 'state':
            return {'ok': True, 'running': self.running, 'connections': [brief(i) for i in self.rows]}
        if op == 'install':
            ident = request['id'] or f'conn{len(self.rows) + 1}'
            row = self.rows.setdefault(ident, {'name': request['name']})
            row.update(key=request['key'], updated=int(self.clock()))
            if mode.startswith('lost'):               # written, but the answer never arrived
                self.mode = 'down' if mode == 'lost-then-down' else 'up'
                raise hs.NotReady('Canvas did not answer.')
            return {'ok': True, 'connection': brief(ident)}
        if self.active and self.active['id'] == request['id']:
            self.active['key'] = request['key']
        return {'ok': True}


class CanvasKey(RotationBase):
    """#600: the OpenRouter key of a persona's Agent Canvas, separate from its Hermes key."""

    NAME = 'openrouter-canvas-alpha'
    STEPS = ['lock', 'intent', 'created', 'recorded', 'tested', 'writing', 'written', 'refreshed', 'checked',
             'stored', 'committed', 'deleted-old']

    def setUp(self):
        super().setUp()
        self.now = 1798000000
        self.canvas = self.host.canvas = FakeCanvas(self.clock)
        sleep = mock.patch.object(hs.time, 'sleep')
        sleep.start()
        self.addCleanup(sleep.stop)

    def clock(self):
        self.now += 1
        return self.now

    def manager(self, checkpoint=None):
        manager = hs.CanvasManager.of(self.tree.manager(checkpoint=checkpoint))
        manager.clock, manager.wait = self.clock, 0
        return manager

    def made(self, linked=True):
        self.assertEqual(self.manager().rotate('alpha', create=True), 'created')
        if linked:
            self.canvas.link()
        return self.canvas.rows['conn1']['key']

    def entry(self):
        return self.tree.store().get('secret', self.NAME)

    def pending(self):
        return self.tree.store().get('pending', self.NAME)

    def assert_canvas_works(self):
        for key in self.canvas.keys():
            self.assertTrue(self.provider.accepts(key), 'Canvas holds a key the provider refuses')

    def assert_settled(self):
        self.assert_canvas_works()
        self.assertIsNone(self.pending())
        self.assertEqual(set(self.canvas.keys()), {self.entry()['value']})
        self.assertEqual([k['value'] for k in self.provider.keys.values()], [self.entry()['value']])

    def test_create_and_rotate_reach_every_copy_and_delete_the_old_key_last(self):
        old, seen = self.made(), []

        def look(step):
            seen.append(step)
            self.assertEqual(self.provider.accepts(old), step != 'deleted-old', step)
            self.assert_canvas_works()
        self.assertEqual(self.manager(checkpoint=look).rotate('alpha'), 'rotated')
        self.assertEqual(seen, self.STEPS)
        self.assertNotIn(old, self.canvas.keys())
        self.assert_settled()
        self.assertEqual(self.host.restarts, [], 'no app is restarted')
        self.assertEqual(self.entry()['connection']['id'], 'conn1')

    def test_hermes_and_canvas_keys_are_independent(self):
        self.create()
        hermes, restarts = env_value(self.tree.env('alpha')), list(self.host.restarts)
        canvas = self.made()
        self.manager().set_policy('alpha', {'limit': 40, 'hour': 5})
        self.manager().rotate('alpha')
        self.assertEqual((env_value(self.tree.env('alpha')), self.host.restarts), (hermes, restarts))
        self.assertNotIn('hour', self.tree.store().get('secret', 'openrouter-persona-alpha'))
        canvas, calls = self.canvas.keys(), len(self.canvas.calls)
        self.tree.manager().rotate('alpha')
        self.assertEqual((self.canvas.keys(), len(self.canvas.calls)), (canvas, calls))
        self.assertEqual({k['limit'] for k in self.provider.managed_active('canvas-alpha').values()}, {40})
        self.manager().delete('alpha')
        self.assert_one_working_key()

    def test_no_persona_name_makes_one_record_name_equal_another(self):
        for persona in ('alpha', 'canvas', 'canvas-alpha', 'persona-alpha', 'management'):
            names = [hs.APP_PREFIX[app] + persona for app in hs.APP_PREFIX]
            self.assertEqual([hs.app_of(n) for n in names], [('hermes', persona), ('canvas', persona)])
        self.assertEqual(hs.app_of('openrouter-management'), (None, None))
        self.assertEqual(hs.app_of('github-persona-alpha'), (None, None))

    def test_every_failure_leaves_canvas_a_working_key(self):
        modes = ('down', 'down-at-install', 'down-at-refresh', 'refuse-install', 'refuse-refresh', 'refuse-state',
                 'lost', 'lost-then-down')
        for linked in (False, True):
            for failure in ('create', 'create-lost', 'test') + modes:
                with self.subTest(failure=failure, linked=linked):
                    self.setUp()
                    self.made(linked)
                    if failure in modes:
                        self.canvas.mode = failure
                    else:
                        self.provider.fail[failure] = True
                    with contextlib.suppress(hs.Failed, hs.Refusal):
                        self.manager().rotate('alpha')
                    self.assert_canvas_works()
                    # Trying again at once, while it is still broken, is no worse.
                    with contextlib.suppress(hs.Failed, hs.Refusal):
                        self.manager().recover('alpha')
                    self.assert_canvas_works()
                    self.canvas.mode = 'up'
                    self.provider.fail.clear()
                    self.now += 3600
                    self.manager().recover('alpha')
                    self.assert_settled()
                    self.manager().rotate('alpha')
                    self.assert_settled()

    def test_a_kill_at_every_step_is_finished_or_undone(self):
        for later in (0, 3600):
            for step in self.STEPS:
                with self.subTest(step=step, later=later):
                    self.setUp()
                    self.made()
                    with self.assertRaises(hs.Killed):
                        self.manager(checkpoint=killer(step)).rotate('alpha')
                    self.assert_canvas_works()
                    self.now += later
                    if step == 'writing' and not later:
                        # A request may still be on its way: nothing is deleted yet.
                        with self.assertRaises(hs.NotReady):
                            self.manager().recover('alpha')
                        self.assert_canvas_works()
                        self.now += 3600
                    self.manager().recover('alpha')
                    self.assert_settled()

    def test_a_first_key_interrupted_while_canvas_is_down_is_finished_by_the_timer(self):
        self.canvas.mode = 'lost-then-down'
        with self.assertRaises(hs.Failed) as caught:
            self.manager().rotate('alpha', create=True)
        self.assertTrue(caught.exception.retry)
        self.assertIsNone(self.entry())

        def factory():
            manager = self.tree.manager()
            manager.clock = self.clock
            return manager
        with captured() as (_, err):
            self.assertEqual(hs.rotate_due(factory), hs.BUSY)
        self.assertIn('Trying again', err.getvalue())
        self.canvas.mode = 'up'
        with captured() as (out, _):
            self.assertEqual(hs.rotate_due(factory), hs.OK)
        self.assertIn('the new key is in use', out.getvalue())
        self.assert_settled()

    def test_a_change_made_in_canvas_stops_unless_taken_over(self):
        self.made()
        for change in ('edited', 'deleted'):
            with self.subTest(change=change):
                outside = self.provider.seed(OUTSIDE)
                if change == 'edited':
                    self.canvas.rows['conn1'].update(key=OUTSIDE, updated=int(self.clock()))
                else:
                    self.canvas.rows.clear()
                    self.canvas.active = None
                with self.assertRaises(hs.ExternalChange):
                    self.manager().rotate('alpha')
                self.assertEqual(self.entry()['result'], 'stopped: value changed outside Haven')
                self.manager().rotate('alpha', take_over=True)
                self.assertIn(outside, self.provider.keys, 'Haven must not delete a key it never made')
                del self.provider.keys[outside]
                self.canvas.link(self.entry()['connection']['id'])
                self.assert_settled()

    def test_an_existing_connection_needs_take_over_and_others_are_never_touched(self):
        hand = self.provider.seed(HAND)
        self.canvas.add(HAND, name='My own', ident='mine')
        self.canvas.link('mine')
        self.canvas.add(OUTSIDE)
        with self.assertRaises(hs.Refusal):
            self.manager().rotate('alpha', create=True)
        self.manager().rotate('alpha', create=True, take_over=True)
        self.assertEqual((self.canvas.rows['mine']['key'], self.canvas.active['key']), (HAND, HAND))
        self.assertNotEqual(self.canvas.rows['conn1']['key'], OUTSIDE)
        self.assertIn(hand, self.provider.keys)
        self.canvas.add(OUTSIDE, ident='conn2')
        self.canvas.rows['conn1']['name'] = 'Renamed'      # still found by its id
        self.assertEqual(self.manager().state('alpha', 'conn1')[1]['id'], 'conn1')

    def test_a_running_conversation_or_a_stopped_canvas_postpones_the_rotation(self):
        old = self.made()
        self.manager().set_policy('alpha', {'interval_days': 7, 'hour': 3})
        self.now = (self.now // 86400 + 9) * 86400 + 3 * 3600
        for state in ({'running': 1}, {'mode': 'down'}):
            for name, value in state.items():
                setattr(self.canvas, name, value)
            keys = dict(self.provider.keys)
            with self.assertRaises(hs.NotReady):
                self.manager().rotate_if_due('alpha')
            self.assertEqual((self.canvas.keys(), self.provider.keys), ([old, old], keys))
            self.assertEqual(self.entry()['result'], 'waiting: Canvas was not ready')
            self.canvas.running, self.canvas.mode = 0, 'up'
        late = self.manager()
        late.clock = lambda: self.now + 5 * 86400
        self.assertIn(('fail', f'{self.NAME}: rotation is overdue'), late.health())
        # The next hourly run in the quiet hours does it; no day is lost.
        self.now += 3600
        self.assertEqual(self.manager().rotate_if_due('alpha'), 'key rotated')
        self.assert_settled()

    def test_lifecycle(self):
        value = self.made()
        self.canvas.mode = 'down'                 # an archived persona has no running Canvas
        self.assertEqual(self.manager().disable('alpha'), 'disabled')
        self.assertFalse(self.provider.accepts(value))
        self.assertEqual(self.manager().disable('alpha', enable=True), 'enabled')
        self.assertTrue(self.provider.accepts(value))
        # The provider lost it: the timer goes on until Canvas is up, at any hour and with the schedule off.
        self.manager().set_policy('alpha', {'auto': False})
        self.provider.keys.clear()
        with self.assertRaises(hs.NotReady):
            self.manager().disable('alpha', enable=True)
        with self.assertRaises(hs.NotReady):
            self.manager().rotate_if_due('alpha')
        self.canvas.mode, self.canvas.running = 'up', 1
        self.assertEqual(self.manager().rotate_if_due('alpha'), 'key rotated')
        self.assert_settled()
        self.assertIsNone(self.manager().rotate_if_due('alpha'))
        self.assertEqual(self.manager().delete('alpha'), 'deleted')
        self.assertEqual((self.provider.keys, self.entry()), ({}, None))
        self.assertEqual(self.manager().delete('alpha'), 'nothing to delete')

    def test_archive_and_delete_do_not_wait_for_canvas_to_settle_a_rotation(self):
        for first in (True, False):
            for refuse in (True, False):
                with self.subTest(first=first, refuse=refuse):
                    self.setUp()
                    if not first:
                        self.made()
                    self.canvas.mode = 'lost-then-down'
                    with self.assertRaises(hs.Failed):
                        self.manager().rotate('alpha', create=first)
                    if refuse:
                        self.canvas.mode = 'refuse-state'
                    self.manager().disable('alpha')
                    self.assertFalse(any(self.provider.accepts(k) for k in self.canvas.keys()))
                    if not first:
                        self.manager().disable('alpha', enable=True)
                        self.assert_canvas_works()
                    self.manager().delete('alpha')
                    self.assertEqual((self.provider.keys, self.pending(), self.entry()), ({}, None, None))

    def test_a_persona_without_canvas_is_unaffected(self):
        self.canvas.mode = 'down'
        with self.assertRaises(hs.NotReady):
            self.manager().rotate('beta', create=True)
        self.assertEqual((self.provider.keys, self.tree.store().names('secret')), ({}, ['openrouter-management']))
        self.create()
        calls = len(self.canvas.calls)
        with captured():
            hs.rotate_due(self.tree.manager)
        self.assertEqual(len(self.canvas.calls), calls)
        self.assert_one_working_key()

    def test_the_command_line_selects_the_app_and_shows_no_value(self):
        def run(*argv):
            with captured() as (out, err):
                code = hs.main(list(argv), lambda: self.tree.manager())
            text = out.getvalue() + err.getvalue()
            self.assertNotIn('CANARY', text)
            return code, text
        self.canvas.clock = time.time
        code, text = run('create', 'alpha', '--app', 'canvas', '--limit', '7')
        self.assertEqual(code, hs.OK, text)
        self.assertIn(hs.CANVAS_CONNECTION, text)
        self.assertEqual((self.entry()['limit'], self.host.restarts), (7, []))
        self.assertEqual(run('policy', 'alpha', '--app', 'canvas', '--hour', '9')[0], hs.OK)
        rows = {r['name']: r for r in json.loads(run('list', '--json')[1])['secrets']}
        self.assertEqual((rows[self.NAME]['kind'], rows[self.NAME]['persona'], rows[self.NAME]['hour']), ('canvas', 'alpha', 9))
        self.assertEqual(run('recover')[0], hs.OK)
        self.assertEqual(run('delete', 'alpha', '--app', 'canvas')[0], hs.OK)
        for argv in (('rotate', 'alpha', '--app'), ('rotate', 'alpha', '--app', 'files'), ('list', '--app', 'canvas'),
                     ('set-github', 'alpha', '--app', 'canvas'), ('rotate-due', '--app', 'canvas')):
            self.assertEqual(run(*argv)[0], hs.REFUSED, argv)

    def test_the_request_reaches_the_container_on_standard_input_only(self):
        host, seen = hs.Host(), []
        answers = {}

        def fake(argv, **kwargs):
            seen.append((argv, kwargs))
            out = answers['ids'] if 'ps' in argv else answers['out']
            return subprocess.CompletedProcess(argv, answers.get('rc', 0), out, b'')
        with mock.patch.object(hs.subprocess, 'run', fake):
            answers.update(ids=b'0123456789ab\n', out=b'{"ok": true}')
            host.canvas('alpha', {'op': 'install', 'key': HAND})
            argv, kwargs = seen[-1]
            self.assertIn('0123456789ab', argv)
            self.assertIn(HAND, kwargs['input'].decode())
            for argv, kwargs in seen:
                self.assertNotIn(HAND, str(argv) + str(kwargs['env']))
            self.assertIn('label=com.docker.compose.project=haven-persona-alpha', seen[0][0])
            for ids, out, rc, error in ((b'', b'', 0, hs.NotReady), (b'0123456789ab\nba9876543210\n', b'', 0, hs.NotReady),
                                        (b'--privileged\n', b'', 0, hs.NotReady), (b'0123456789ab', b'nonsense', 0, hs.NotReady),
                                        (b'0123456789ab', b'[]', 0, hs.NotReady), (b'0123456789ab', b'{"ok": true}', 1, hs.NotReady),
                                        (b'0123456789ab', b'{"ok": true, "x": "' + b'a' * hs.MAX_RECORD + b'"}', 0, hs.NotReady),
                                        (b'0123456789ab', b'{"ok": false, "http": 500}', 0, hs.NotReady),
                                        (b'0123456789ab', b'{"ok": false, "http": "x"}', 0, hs.NotReady),
                                        (b'0123456789ab', b'{"ok": false, "http": 422}', 0, hs.Refusal)):
                answers.update(ids=ids, out=out, rc=rc)
                with self.subTest(ids=ids, out=out[:40]), self.assertRaises(error):
                    host.canvas('alpha', {'op': 'state'})

    def test_an_unexpected_answer_from_canvas_changes_nothing(self):
        old = self.made()
        good = {'id': 'conn1', 'name': hs.CANVAS_CONNECTION, 'updated': 5}
        for answer in ({}, {'running': True, 'connections': []}, {'running': 0, 'connections': {}},
                       {'running': 0, 'connections': [dict(good, id='../x')]}, {'running': 0, 'connections': [dict(good, updated='5')]},
                       {'running': 0, 'connections': ['x']}, {'running': 0, 'connections': [good, dict(good, id='conn2')]}):
            with self.subTest(answer=answer), mock.patch.object(self.host, 'canvas', lambda persona, request: dict(answer, ok=True)):
                manager = self.manager()
                with self.assertRaises((hs.NotReady, hs.Refusal)):
                    manager.state('alpha')
        self.assertEqual(self.canvas.keys(), [old, old])


class FakeCloudflareApi:
    """Cloudflare stand-in behind hs.Cloudflare._call: it keeps real templates, tokens and records."""

    ACCOUNT, ZONE = 'a' * 32, 'b' * 32
    MANAGEMENT = 'cfat_MGMTCANARY' + 'm' * 32
    HAND = 'HANDCANARY' + 'h' * 30
    GROUPS = [{'id': f'{n:032x}', 'name': name, 'scopes': [scope]} for n, (name, scope) in enumerate([
        ('DNS Write', hs.ZONE_SCOPE), ('Zone Read', hs.ZONE_SCOPE), ('DNS Read', hs.ZONE_SCOPE),
        ('Zone Read', 'com.cloudflare.api.account'), ('Account API Tokens Write', 'com.cloudflare.api.account')], 1)]

    def __init__(self):
        self.tokens = {'c' * 32: {'value': self.HAND, 'name': 'hand', 'policies': []}}
        self.records, self.requests, self.fail, self.count = {}, [], set(), 0
        self.expires, self.widen = '2027-06-01T00:00:00Z', False
        self.own = {'id': 'd' * 32, 'name': 'mgmt', 'status': 'active', 'condition': {'request_ip': {'in': ['192.0.2.0/24']}},
                    'policies': [{'id': '9' * 32, 'effect': 'allow', 'resources': {f'com.cloudflare.api.account.{self.ACCOUNT}': '*'},
                                  'permission_groups': [{'id': f'{5:032x}', 'name': 'Account API Tokens Write'}]}]}
        self.drift = {}

    def accepts(self, value):
        return any(t['value'] == value for t in self.tokens.values())

    def call(self, provider, method, path, bearer, body=None):
        self.requests.append((method, path, bearer, body))
        path = path.split('?')[0]
        for word in self.fail:
            if (method + ' ' + path).startswith(word):
                raise hs.ProviderError('The fake call failed.')
        base = f'/accounts/{self.ACCOUNT}/tokens'
        if path == base + '/verify':
            if bearer == self.MANAGEMENT:
                return {'id': 'd' * 32, 'status': 'active', 'expires_on': self.expires}
            if self.accepts(bearer):
                return {'id': 'e' * 32, 'status': 'active'}
            raise hs.ProviderError('Cloudflare answered HTTP 401.')
        if path.startswith(base):
            if bearer != self.MANAGEMENT:
                raise hs.ProviderError('Cloudflare answered HTTP 403.')
            if path == base + '/permission_groups':
                return self.GROUPS
            if path == base + '/' + 'd' * 32:
                if method == 'PUT':      # replaces the whole record, as Cloudflare does
                    self.expires = body['expires_on']
                    self.own = dict(body, id='d' * 32, **self.drift)
                return dict(self.own, expires_on=self.expires)
            if method == 'POST':
                self.count += 1
                ident = f'{self.count + 100:032x}'
                made = {'value': f'cfat_NEWCANARY{self.count:04d}' + 'n' * 30, 'name': body['name'], 'policies': body['policies']}
                self.tokens[ident] = made
                if 'lost' in self.fail:
                    raise hs.ProviderError('The fake answer was lost.')
                extra = [{'effect': 'allow', 'resources': {'*': '*'}, 'permission_groups': []}] if self.widen else []
                return dict(made, id=ident, policies=body['policies'] + extra)
            if method == 'DELETE':
                self.tokens.pop(path[len(base) + 1:], None)
                return {}
            page = int(self.requests[-1][1].split('page=')[1].split('&')[0])
            return [{'id': i, 'name': t['name']} for i, t in self.tokens.items()] if page == 1 else []
        if not self.accepts(bearer):
            raise hs.ProviderError('Cloudflare answered HTTP 403.')
        if path == '/zones':
            return [{'id': self.ZONE, 'name': 'example.com'}]
        records = f'/zones/{self.ZONE}/dns_records'
        if path == f'/zones/{self.ZONE}':
            return {'id': self.ZONE, 'name': 'example.com'}
        if path == records and method == 'POST':
            self.count += 1
            self.records[f'{self.count + 100:032x}'] = dict(body)
            return {'id': f'{self.count + 100:032x}'}
        if path == records:
            return [dict(r, id=i) for i, r in self.records.items()]
        assert method == 'DELETE' and path.startswith(records + '/'), path
        self.records.pop(path[len(records) + 1:])
        return {}


class FakeCaddy(hs.Host):
    """Caddy keeps the token it last loaded, and sees the file through the inode it was started with."""

    def __init__(self, files):
        super().__init__(settle=0, wait=0)
        self.files, self.up, self.fail_reload, self.reloads = files, True, 0, 0
        self.inode = open(files.paths[-1], 'rb')
        self.token = self.seen()

    def seen(self):
        return os.pread(self.inode.fileno(), 4096, 0).decode().strip()

    def dns(self):
        return self.files, 'ai.example.com'

    def proxy_running(self):
        return self.up

    def proxy_digest(self):
        return hashlib.sha256(os.pread(self.inode.fileno(), 4096, 0)).hexdigest()

    def proxy_reload(self):
        self.reloads += 1
        if self.fail_reload:
            self.fail_reload -= 1
            return False
        self.token = self.seen()
        return True


class DnsToken(unittest.TestCase):
    KILLS = ('intent', 'created', 'recorded', 'tested', 'writing', 'between', 'written', 'loaded', 'checked',
             'stored', 'committed', 'deleted-old')

    def setUp(self):
        self.addCleanup(mock.patch.stopall)
        self.fresh()

    def fresh(self, managed=True, mapped=True):
        mock.patch.stopall()
        self.api = FakeCloudflareApi()
        api = self.api
        mock.patch.object(hs.Cloudflare, '_call', lambda p, *a, **k: api.call(p, *a, **k)).start()
        mock.patch.object(hs.Cloudflare, 'pause', 0).start()
        self.tree = Tree()
        name = f'token{os.urandom(4).hex()}'
        path = f'{hs.TLS_TOKEN_DIR}/{name}'
        paths = [path] + ([f'{hs.TLS_TOKEN_DIR}-mapped/{name}'] if mapped else [])
        for each in paths:
            os.makedirs(os.path.dirname(each), mode=0o700, exist_ok=True)
            with open(each, 'w') as handle:
                handle.write(api.HAND + '\n')
            os.chmod(each, 0o600)
        self.files = hs.DnsTokenFiles(*paths)
        self.caddy = FakeCaddy(self.files)
        self.addCleanup(self.caddy.inode.close)
        store = self.tree.store()
        store.put('secret', hs.CLOUDFLARE_TARGET, {'account': api.ACCOUNT, 'zone': api.ZONE})
        store.put('secret', 'cloudflare-management', {'value': api.MANAGEMENT})
        if managed:
            self.dns().rotate('dns', take_over=True, create=True)
            api.tokens.pop('c' * 32)      # the owner deletes the hand-made one
            self.first = self.caddy.token
            api.requests.clear()

    def base(self, checkpoint=None):
        return self.tree.manager(checkpoint=checkpoint, host=self.caddy)

    def dns(self, checkpoint=None):
        return hs.DnsManager.of(self.base(checkpoint))

    def settled(self):
        """One token at Cloudflare, and it is the one in every file, in Caddy and in the store."""
        self.assertEqual(set(self.files.values()), {self.caddy.token})
        self.assertEqual([t['value'] for t in self.api.tokens.values()], [self.caddy.token])
        self.assertEqual(self.tree.store().get('secret', 'cloudflare-dns')['value'], self.caddy.token)
        self.assertIsNone(self.tree.store().get('pending', 'cloudflare-dns'))
        self.assertEqual(self.api.records, {})

    def test_a_rotation_is_tested_loaded_and_only_then_deletes_the_old_token(self):
        for mapped in (True, False):
            self.fresh(mapped=mapped)
            self.assertEqual(self.dns().rotate('dns'), 'rotated')
            self.assertNotEqual(self.caddy.token, self.first)
            self.settled()
            calls = [(m, p.split('?')[0].split('/')[-1] if m != 'DELETE' else p.split('/')[-2]) for m, p, _, _ in self.api.requests]
            self.assertLess(calls.index(('POST', 'dns_records')), calls.index(('DELETE', 'tokens')))
            for path in self.files.paths:
                self.assertEqual(open(path).read(), self.caddy.token + '\n')
                self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_the_template_is_fixed(self):
        self.dns().rotate('dns')
        body = next(b for m, p, _, b in self.api.requests if m == 'POST' and p.endswith('/tokens'))
        self.assertEqual(set(body), {'name', 'policies', 'expires_on'})
        self.assertEqual(body['policies'], [{
            'effect': 'allow', 'permission_groups': [{'id': f'{1:032x}'}, {'id': f'{2:032x}'}],
            'resources': {f'com.cloudflare.api.account.zone.{self.api.ZONE}': '*'}}])
        for argv in (['rotate-dns', self.api.ZONE], ['rotate-dns', '--zone', self.api.ZONE], ['rotate-dns', '--repo', 'a/b'],
                     ['rotate-dns', '--app', 'canvas'], ['policy-dns', '--limit', '10'], ['policy-dns']):
            with self.assertRaises(hs.Refusal):
                hs.parse(argv)
        for zone in ('*', self.api.ZONE.upper(), self.api.ZONE + '/x', ''):
            with self.assertRaises(hs.Refusal):
                hs.Cloudflare(self.api.ACCOUNT, zone)
        # An answer with more than the template is refused and the token removed.
        self.api.widen, before = True, self.caddy.token
        with self.assertRaises(hs.Failed):
            self.dns().rotate('dns')
        self.assertEqual(self.caddy.token, before)
        self.settled()

    def test_every_failure_leaves_the_old_token_in_use(self):
        zone = f'/zones/{self.api.ZONE}'
        for fail in ('lost', 'GET /zones', f'POST {zone}', f'DELETE {zone}', 'POST /accounts'):
            with self.subTest(fail=fail):
                self.fresh()
                self.api.fail = {fail}
                with self.assertRaises(hs.Failed):
                    self.dns().rotate('dns')
                self.assertEqual(self.caddy.token, self.first)
                self.assertEqual(self.caddy.reloads, 1)      # the first installation only
                self.api.records.clear()
                self.settled()
        self.fresh()
        self.caddy.fail_reload = 1
        with self.assertRaises(hs.Failed):
            self.dns().rotate('dns')
        self.assertEqual(self.caddy.token, self.first)
        self.settled()

    def test_both_tokens_are_kept_until_it_is_certain_which_one_caddy_holds(self):
        self.caddy.fail_reload = 3
        for run in (lambda: self.dns().rotate('dns'), lambda: self.dns().recover('dns')):
            with self.assertRaises(hs.Failed) as caught:
                run()
            self.assertTrue(caught.exception.retry)
            self.assertEqual(len(self.api.tokens), 2)
            self.assertEqual(set(self.files.values()), {self.first})
        self.dns().recover('dns')
        self.assertEqual(self.caddy.token, self.first)
        self.settled()

    def test_an_undeleted_old_token_is_deleted_later(self):
        self.api.fail = {'DELETE /accounts'}
        with self.assertRaises(hs.Failed) as caught:
            self.dns().rotate('dns')
        self.assertTrue(caught.exception.retry)
        self.assertEqual(len(self.api.tokens), 2)
        self.api.fail = set()
        self.dns().recover('dns')
        self.assertNotEqual(self.caddy.token, self.first)
        self.settled()

    def test_a_kill_at_every_step_leaves_a_working_token_and_is_settled(self):
        for step in self.KILLS:
            for restarted in (False, True):
                with self.subTest(step=step, restarted=restarted):
                    self.fresh()
                    put, done = hs.DnsTokenFiles._put, []

                    def once(files, path, value, accept):
                        result = put(files, path, value, accept)
                        done.append(path)
                        if step == 'between':
                            raise hs.Killed()
                        return result
                    with mock.patch.object(hs.DnsTokenFiles, '_put', once), self.assertRaises(hs.Killed):
                        self.dns(killer(step)).rotate('dns')
                    self.assertTrue(self.api.accepts(self.caddy.token))
                    for value in self.files.values():
                        self.assertTrue(self.api.accepts(value))
                    if restarted:
                        self.caddy.token = self.caddy.seen()
                    self.dns().recover('dns')
                    self.settled()

    def test_a_kill_while_undoing_is_settled(self):
        for step in ('restored', 'new-deleted'):
            with self.subTest(step=step):
                self.fresh()
                self.caddy.fail_reload = 1
                with self.assertRaises(hs.Killed):
                    self.dns(killer(step)).rotate('dns')
                self.assertTrue(self.api.accepts(self.caddy.token))
                self.dns().recover('dns')
                self.assertEqual(self.caddy.token, self.first)
                self.settled()

    def test_a_half_written_file_gets_the_old_token_back(self):
        for keep in (0, 9, 30):
            self.fresh()
            with self.assertRaises(hs.Killed):
                self.dns(killer('written')).rotate('dns')
            with open(self.files.paths[0], 'r+') as handle:
                handle.truncate(keep)
            self.dns().recover('dns')
            self.assertEqual(self.caddy.token, self.first)
            self.settled()

    def test_an_outside_change_stops_and_is_kept(self):
        outside = 'cfut_OUTSIDECANARY' + 'o' * 32
        for path in self.files.paths:
            open(path, 'w').write(outside + '\n')
        with self.assertRaises(hs.ExternalChange):
            self.dns().rotate('dns')
        self.assertEqual(set(self.files.values()), {outside})
        self.assertEqual(len(self.api.tokens), 1)
        self.dns().rotate('dns', take_over=True)
        self.settled()
        # Changed while a rotation was interrupted: left alone, and the unused new token is removed.
        with self.assertRaises(hs.Killed):
            self.dns(killer('writing')).rotate('dns')
        for path in self.files.paths:
            open(path, 'w').write(outside + '\n')
        self.assertIn('outside', self.dns().recover('dns'))
        self.assertEqual(set(self.files.values()), {outside})
        self.assertEqual(len(self.api.tokens), 1)

    def test_a_first_rotation_needs_take_over_and_a_proxy_in_step(self):
        self.fresh(managed=False)
        with self.assertRaises(hs.Refusal):
            self.dns().rotate('dns', create=True)
        self.caddy.up = False
        with self.assertRaises(hs.Refusal):
            self.dns().rotate('dns', take_over=True, create=True)
        self.caddy.up = True
        # A file replaced by rename: the running container still sees the old inode.
        path = self.files.paths[-1]
        open(path + '.new', 'w').write(self.api.HAND)
        os.chmod(path + '.new', 0o600)
        os.rename(path + '.new', path)
        with self.assertRaises(hs.Refusal):
            self.dns().rotate('dns', take_over=True, create=True)
        self.assertEqual(len(self.api.tokens), 1)

    def test_unsafe_token_files_are_refused(self):
        for path, mount in (('/etc/passwd', ''), (f'{hs.TLS_TOKEN_DIR}/../x', ''), (f'{hs.TLS_TOKEN_DIR}/a', '/etc/passwd'),
                            (f'{hs.TLS_TOKEN_DIR}/a/b', ''), ('', '')):
            with self.assertRaises(hs.Refusal):
                hs.DnsTokenFiles(path, mount)
        path = self.files.paths[0]
        os.link(path, path + '.link')
        with self.assertRaises(hs.Refusal):
            self.files.values()
        os.rename(path + '.link', path + '.real')
        os.unlink(path)
        os.symlink(path + '.real', path)
        with self.assertRaises(hs.Refusal):
            self.files.values()
        os.unlink(path)
        os.rename(path + '.real', path)
        os.chmod(path, GROUP_WRITABLE_FILE)
        with self.assertRaises(hs.Refusal):
            self.files.values()

    def test_the_timer_rotates_when_due_and_health_reports(self):
        store = self.tree.store()
        entry = store.get('secret', 'cloudflare-dns')
        now = time.time()
        hour = time.gmtime(now).tm_hour
        entry.update(rotated=int(now) - 91 * 86400, hour=hour)
        store.put('secret', 'cloudflare-dns', entry)
        with captured() as (out, err):
            self.assertEqual(hs.rotate_due(self.base), hs.OK)
        self.assertIn('DNS token: key rotated', out.getvalue())
        self.settled()
        with captured():
            hs.rotate_due(self.base)
        self.assertEqual(len([r for r in self.api.requests if r[0] == 'POST' and r[1].endswith('/tokens')]), 1)
        self.assertEqual(store.get('reminder', 'cloudflare-management')['date'], '2027-06-01')     # read by the timer
        store.delete('reminder', 'cloudflare-management')
        self.assertIn(('warn', 'cloudflare-management: no replace-by date is recorded'), self.base().health())
        entry = store.get('secret', 'cloudflare-dns')
        entry.update(rotated=int(now) - 100 * 86400, attempted=int(now))
        store.put('secret', 'cloudflare-dns', entry)
        self.assertIn(('fail', 'cloudflare-dns: rotation is overdue'), self.base().health())

    def lease(self, days):
        self.api.expires = hs.now_iso(time.time() + days * 86400)
        self.api.requests.clear()
        entry = self.tree.store().get('secret', 'cloudflare-management')
        entry.pop('checked', None)
        self.tree.store().put('secret', 'cloudflare-management', entry)

    def puts(self):
        return [b for m, _, _, b in self.api.requests if m == 'PUT']

    def reminder(self):
        return self.tree.store().get('reminder', 'cloudflare-management')

    def test_the_timer_renews_the_management_token_and_changes_only_its_date(self):
        before = dict(self.api.own)
        self.lease(61)
        with captured():
            self.assertEqual(hs.rotate_due(self.base), hs.OK)
        self.assertEqual(self.puts(), [])
        self.assertEqual(self.reminder()['date'], self.api.expires[:10])      # the date comes from Cloudflare
        self.lease(59)
        with captured() as (out, err):
            self.assertEqual(hs.rotate_due(self.base), hs.OK)
            count = len(self.api.requests)
            self.assertEqual(hs.rotate_due(self.base), hs.OK)
        self.assertEqual(len(self.api.requests), count)      # one check a day
        self.assertIn('Cloudflare management token: renewed until ', out.getvalue())
        self.assertNotIn('CANARY', out.getvalue() + err.getvalue())
        body, = self.puts()
        self.assertEqual({k: body[k] for k in ('name', 'condition', 'status')}, {k: before[k] for k in ('name', 'condition', 'status')})
        self.assertEqual(body['policies'], [{'effect': 'allow', 'resources': before['policies'][0]['resources'],
                                             'permission_groups': [{'id': f'{5:032x}'}]}])
        self.assertEqual(set(body), {'name', 'condition', 'status', 'policies', 'expires_on'})
        self.assertEqual(self.reminder()['date'], hs.now_iso(time.time() + hs.LEASE_DAYS * 86400)[:10])

    def test_a_failed_renewal_is_reported_and_tried_again(self):
        warning = ('warn', 'cloudflare-management: Haven could not check or renew the token; it tries again daily')
        other = [{'effect': 'allow', 'resources': {'*': '*'}, 'permission_groups': [{'id': f'{1:032x}'}]}]
        for fail, drift in (({'PUT /accounts'}, {}), (set(), {'policies': other}), (set(), {'condition': None})):
            with self.subTest(fail=fail, drift=drift):
                self.fresh()
                self.lease(20)
                self.api.fail, self.api.drift = fail, drift
                with captured():
                    self.assertEqual(hs.rotate_due(self.base), hs.FAILED)
                self.assertIn(warning, self.base().health())
                self.assertEqual({r['name']: r['renewal'] for r in self.base().listing()['secrets']}['cloudflare-management'], 'failed')
        self.fresh()
        self.lease(20)
        self.api.fail = {'PUT /accounts'}
        with captured():
            hs.rotate_due(self.base)
        self.assertIn(('warn', f'cloudflare-management: the key expires {self.api.expires[:10]}'), self.base().health())
        self.lease(20)
        self.api.fail = set()
        with captured():
            self.assertEqual(hs.rotate_due(self.base), hs.OK)
        self.assertNotIn(warning, self.base().health())
        # An outage says nothing about the token: no warning, and the next hourly run tries again.
        self.lease(20)
        with captured(), mock.patch.object(hs.Cloudflare, '_call', side_effect=hs.ProviderError('down', unreachable=True)):
            self.assertEqual(hs.rotate_due(self.base), hs.FAILED)
        self.assertNotIn(warning, self.base().health())
        with captured():
            hs.rotate_due(self.base)
        self.assertEqual(len(self.puts()), 1)

    def test_renewing_by_hand_never_shortens_or_adds_a_date(self):
        def run():
            with captured() as (out, _):
                self.assertEqual(hs.main(['renew-management', 'cloudflare'], self.base), hs.OK)
            return out.getvalue()
        self.lease(90)
        self.assertIn('renewed until', run())
        self.lease(365)
        self.assertIn('no renewal needed: it expires', run())
        self.assertEqual(self.puts(), [])
        self.api.expires = None
        self.assertIn('has no expiry date', run())
        self.assertEqual(self.puts(), [])
        with self.assertRaises(hs.Refusal):
            hs.parse(['renew-management', 'openrouter'])

    def test_commands_show_no_value_and_never_mix_providers(self):
        def run(argv, value=None):
            stdin = mock.Mock(isatty=lambda: False, buffer=io.BytesIO((value or '').encode()))
            with captured() as (out, err):
                code = hs.main(argv, self.base, stdin)
            text = out.getvalue() + err.getvalue()
            for token in ('CANARY', self.api.ZONE, self.api.ACCOUNT):
                self.assertNotIn(token, text)
            return code, text
        self.assertEqual(run(['set-management', 'cloudflare'], self.api.MANAGEMENT)[0], hs.OK)
        self.assertEqual(self.tree.store().get('reminder', 'cloudflare-management')['date'], '2027-06-01')
        for wrong in (MANAGEMENT, 'cfut_' + 'x' * 48, 'github_pat_' + 'x' * 34):
            self.api.requests.clear()
            self.assertEqual(run(['set-management', 'cloudflare'], wrong)[0], hs.REFUSED)
            self.assertEqual(self.api.requests, [])
        self.assertEqual(run(['cloudflare-target', 'f' * 32, self.api.ZONE])[0], hs.REFUSED)      # another account
        self.assertEqual(run(['cloudflare-target', self.api.ACCOUNT, '*'])[0], hs.REFUSED)
        self.assertEqual(run(['cloudflare-target', self.api.ACCOUNT, self.api.ZONE])[0], hs.OK)
        self.assertEqual(run(['policy-dns', '--interval-days', '30'])[0], hs.OK)
        self.assertEqual(run(['rotate-dns'])[0], hs.OK)
        self.settled()
        code, text = run(['list', '--json'])
        kinds = {row['name']: row['kind'] for row in json.loads(text)['secrets']}
        # The admin agent shows only kinds it knows, and "management" means OpenRouter's key there.
        self.assertEqual(kinds, {'cloudflare-management': 'cloudflare-management', 'cloudflare-dns': 'cloudflare-dns'})
        with self.assertRaises(hs.Killed):
            self.dns(killer('written')).rotate('dns')
        self.assertIn('finished', run(['recover'])[1])
        self.settled()
        self.assertNotIn(b'CANARY', self.tree.tree_text())
        self.assertEqual(self.tree.provider.expiry_calls, [])
        self.assertEqual(hs.Manager(self.tree.store(), self.tree.provider, self.caddy).refresh_expiry(), 'expiry looked up')
        self.assertEqual(self.tree.provider.expiry_calls, [])

    def test_host_commands_carry_no_value_and_hide_caddys_output(self):
        host, seen = hs.Host(), []

        def run(argv, **_):
            seen.append(argv)
            return subprocess.CompletedProcess(argv, 1, b'true\n', b"API token 'cfat_LEAKCANARY' appears invalid")
        with mock.patch.object(host, 'run', run), captured() as (out, err):
            self.assertFalse(host.proxy_reload())
            self.assertIsNone(host.proxy_digest())
            with self.assertRaises(hs.Failed):
                host.proxy_running()
        self.assertNotIn('LEAK', out.getvalue() + err.getvalue() + str(seen))

    def test_settings_come_from_the_stack_env_file(self):
        path = os.path.join(self.tree.base, 'stack.env')
        name = os.path.basename(self.files.paths[0])
        good = {'TLS_ENABLED': 'yes', 'TLS_VALIDATION': 'dns', 'ACME_DNS_PROVIDER': 'cloudflare', 'TLS_DOMAIN': 'ai.example.com',
                'HAVEN_TLS_TOKEN_FILE': self.files.paths[0], 'HAVEN_TLS_TOKEN_MOUNT': self.files.paths[1]}
        host = hs.Host()
        for change, fine in (({}, True), ({'HAVEN_TLS_TOKEN_MOUNT': ''}, True), ({'TLS_ENABLED': 'no'}, False),
                             ({'TLS_VALIDATION': 'http'}, False), ({'ACME_DNS_PROVIDER': 'rfc2136'}, False),
                             ({'HAVEN_TLS_TOKEN_FILE': f'/tmp/{name}'}, False)):
            with open(path, 'w') as handle:
                handle.write(''.join(f'{k}={v}\n' for k, v in {**good, **change}.items()))
            os.chmod(path, 0o600)
            with self.subTest(change=change), mock.patch.object(host, 'stack_env', lambda: hs.StackEnv(path)):
                if fine:
                    self.assertEqual(host.dns()[1], 'ai.example.com')
                else:
                    with self.assertRaises(hs.Refusal):
                        host.dns()


class FakeR2Api(FakeCloudflareApi):
    """The same account with a backup bucket: a token's key pair is its ID and the SHA-256 of its value."""

    BUCKET = 'haven-backup'
    GROUPS = FakeCloudflareApi.GROUPS + [{'id': f'{n:032x}', 'name': name, 'scopes': [scope]} for n, (name, scope) in enumerate([
        ('Workers R2 Storage Bucket Item Write', hs.R2_SCOPE), ('Workers R2 Storage Bucket Item Read', hs.R2_SCOPE),
        ('Workers R2 Storage Write', 'com.cloudflare.api.account')], 20)]

    def __init__(self):
        super().__init__()
        self.tokens = {'c' * 32: {'value': self.HAND, 'name': 'hand', 'policies': [
            {'effect': 'allow', 'permission_groups': [{'id': f'{20:032x}'}], 'resources': {}}]}}

    def pairs(self):
        return [[i, hashlib.sha256(t['value'].encode()).hexdigest()] for i, t in self.tokens.items()]

    def call(self, provider, method, path, bearer, body=None):
        base = f'/accounts/{self.ACCOUNT}/tokens/'
        if method == 'GET' and path == base + 'verify' and bearer != self.MANAGEMENT:
            self.requests.append((method, path, bearer, body))
            return {'status': 'active', 'id': next(i for i, t in self.tokens.items() if t['value'] == bearer)}
        if method == 'GET' and re.fullmatch(base + '[0-9a-f]{32}', path):
            token = self.tokens.get(path[len(base):])
            if not token:
                raise hs.ProviderError('Cloudflare answered HTTP 404.', missing=True)
            names = {g['id']: g['name'] for g in self.GROUPS}
            return {'policies': [dict(p, permission_groups=[dict(g, name=names[g['id']]) for g in p['permission_groups']])
                                 for p in token['policies']]}
        return super().call(provider, method, path, bearer, body)

    def list(self, provider, key, secret):
        if 'list' in self.fail or [key, secret] not in self.pairs():
            raise hs.ProviderError('R2 answered HTTP 403.')


class FakeBackups(hs.Host):
    """The backup units. A run loads the pair from r2.env when it starts, as systemd does."""

    def __init__(self, path, api):
        super().__init__(settle=0, wait=0)
        self.path, self.api, self.now, self.busy, self.upload = path, api, 1_800_000_000, False, None

    def backup_units(self):
        return self.busy, self.upload

    def backup(self, complete=True):
        self.now += 86400
        works = hs.R2File(self.path).pair() in self.api.pairs()
        self.upload = (self.now, works and complete, not works)
        self.now += 600


class R2Token(unittest.TestCase):
    KILLS = ('intent', 'created', 'recorded', 'tested', 'writing', 'written', 'waiting')
    HEAD = '# made by install.sh\nRESTIC_REPOSITORY=s3:https://{}.r2.cloudflarestorage.com/{}\nRESTIC_PASSWORD_FILE=/x/repo-password\n'

    def setUp(self):
        self.addCleanup(mock.patch.stopall)
        self.fresh()

    def fresh(self, managed=True):
        mock.patch.stopall()
        self.api = api = FakeR2Api()
        mock.patch.object(hs.Cloudflare, '_call', lambda p, *a, **k: api.call(p, *a, **k)).start()
        mock.patch.object(hs.R2Tokens, '_list', lambda p, *a: api.list(p, *a)).start()
        mock.patch.object(hs.Cloudflare, 'pause', 0).start()
        self.tree = Tree()
        folder = os.path.join(self.tree.base, 'credstore')
        os.mkdir(folder, 0o700)
        self.path = os.path.join(folder, 'r2.env')
        mock.patch.object(hs, 'R2_ENV', self.path).start()
        self.put(api.pairs()[0])
        self.host = FakeBackups(self.path, api)
        store = self.tree.store()
        store.put('secret', hs.CLOUDFLARE_TARGET, {'account': api.ACCOUNT, 'zone': api.ZONE})
        store.put('secret', 'cloudflare-management', {'value': api.MANAGEMENT})
        self.hand = self.pair()
        if managed:
            self.r2().rotate('r2', take_over=True, create=True)
            self.host.backup()
            self.r2().recover('r2')
            self.first = self.pair()

    def put(self, pair, account=None, bucket=None, tail='AWS_DEFAULT_REGION=auto\nRESTIC_HOST=pi\n'):
        with open(self.path, 'w') as handle:
            handle.write(self.HEAD.format(account or self.api.ACCOUNT, bucket or self.api.BUCKET)
                         + 'AWS_ACCESS_KEY_ID={}\nAWS_SECRET_ACCESS_KEY={}\n'.format(*pair) + tail)
        os.chmod(self.path, 0o600)

    def pair(self):
        return hs.R2File(self.path).pair()

    def base(self, checkpoint=None):
        manager = self.tree.manager(checkpoint=checkpoint, host=self.host)
        manager.clock = lambda: self.host.now
        return manager

    def r2(self, checkpoint=None):
        return hs.R2Manager.of(self.base(checkpoint))

    def run_main(self, *argv):
        with captured() as (out, err):
            code = hs.main(list(argv), self.base)
        text = out.getvalue() + err.getvalue()
        for secret in ('CANARY', self.api.ACCOUNT, self.api.BUCKET, *(p[1] for p in self.api.pairs())):
            self.assertNotIn(secret, text)
        return code, text

    def settled(self):
        """One token at Cloudflare, and it is the one in r2.env and in the store."""
        self.assertEqual(self.api.pairs(), [self.pair()])
        self.assertIsNone(self.tree.store().get('pending', 'cloudflare-r2'))
        self.assertEqual(os.listdir(os.path.dirname(self.path)), ['r2.env'])

    def test_the_old_token_goes_only_after_a_complete_backup(self):
        before = open(self.path).read()
        code, text = self.run_main('rotate-r2')
        self.assertEqual(code, hs.OK, text)
        new = self.pair()
        self.assertNotEqual(new, self.first)
        self.assertEqual(open(self.path).read(), before.replace(self.first[0], new[0]).replace(self.first[1], new[1]))
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(self.run_main('rotate-r2', '--due'), (hs.OK, ''))      # the last upload is older
        self.host.busy = True
        self.assertEqual(self.run_main('rotate-r2', '--due')[0], hs.BUSY)
        self.host.busy = False
        self.host.backup(complete=False)
        self.assertEqual(self.run_main('rotate-r2', '--due'), (hs.OK, ''))
        self.assertCountEqual(self.api.pairs(), [self.first, new])
        self.assertEqual(self.run_main('rotate-r2')[0], hs.REFUSED)             # one at a time
        self.assertIn(('warn', 'cloudflare-r2: a rotation is waiting to finish'), self.base().health())
        self.host.backup()
        self.assertIn('finished', self.run_main('rotate-r2', '--due')[1])
        self.assertEqual(self.pair(), new)
        self.settled()
        self.assertNotIn(b'CANARY', self.tree.tree_text())

    def test_a_failed_backup_puts_the_old_token_back(self):
        self.run_main('rotate-r2')
        self.api.tokens[self.pair()[0]]['value'] += 'x'      # the new token stops working
        self.host.backup()
        self.assertIn('old key was put back', self.run_main('rotate-r2', '--due')[1])
        self.assertEqual(self.pair(), self.first)
        self.settled()
        self.assertIn(('fail', 'cloudflare-r2: last rotation failed: the backup did not finish'), self.base().health())

    def test_nothing_runs_beside_a_backup_job(self):
        self.host.busy, count = True, len(self.api.requests)
        self.assertEqual(self.run_main('rotate-r2')[0], hs.BUSY)
        self.assertEqual(len(self.api.requests), count)
        self.host.busy = False
        def start(step):      # a job starts after the token was made
            self.host.busy = step == 'writing' or self.host.busy
        with self.assertRaises(hs.Busy):
            self.r2(start).rotate('r2')
        self.assertEqual(self.pair(), self.first)
        self.settled()
        # A job that starts while the old pair goes back may hold the new one, so both stay until it ends.
        self.host.busy = False
        self.r2().rotate('r2')
        self.host.now += 10
        self.host.upload = (self.host.now, False, True)
        def restart(step):
            self.host.busy = step == 'restored' or self.host.busy
        with self.assertRaises(hs.Busy):
            self.r2(restart).recover('r2')
        self.assertEqual(len(self.api.tokens), 2)
        self.host.busy = False
        self.r2().recover('r2')
        self.assertEqual(self.pair(), self.first)
        self.settled()

    def test_a_kill_at_every_step_leaves_a_working_pair_and_is_settled(self):
        for step in self.KILLS:
            with self.subTest(step=step):
                self.fresh()
                with self.assertRaises(hs.Killed):
                    self.r2(killer(step)).rotate('r2')
                self.assertIn(self.pair(), self.api.pairs())
                self.r2().recover('r2')
                self.assertIn(self.pair(), self.api.pairs())
                self.host.backup()
                self.r2().recover('r2')
                self.settled()
        for step in ('stored', 'committed', 'deleted-old', 'restored', 'new-deleted'):
            with self.subTest(step=step):
                self.fresh()
                self.r2().rotate('r2')
                self.host.backup()
                if step in ('restored', 'new-deleted'):
                    self.host.upload = (self.host.now, False, True)
                with self.assertRaises(hs.Killed):
                    self.r2(killer(step)).recover('r2')
                self.assertIn(self.pair(), self.api.pairs())
                self.r2().recover('r2')
                self.settled()

    def test_the_template_is_fixed_and_never_wider(self):
        self.r2().rotate('r2')
        body = [b for m, p, _, b in self.api.requests if m == 'POST'][-1]
        self.assertEqual(set(body), {'name', 'policies', 'expires_on'})
        self.assertEqual(body['policies'], [{'effect': 'allow', 'permission_groups': [{'id': f'{20:032x}'}], 'resources': {
            f'com.cloudflare.edge.r2.bucket.{self.api.ACCOUNT}_default_{self.api.BUCKET}': '*'}}])
        for argv in (['rotate-r2', 'other-bucket'], ['rotate-r2', '--repo', 'a/b'], ['policy-r2', '--limit', '5'], ['policy-r2'],
                     ['rotate-r2', '--due', '--take-over'], ['rotate-dns', '--due']):
            with self.assertRaises(hs.Refusal):
                hs.parse(argv)
        # Another bucket or account in r2.env, or a token in use that cannot delete, is refused before a token is made.
        cases = [dict(bucket='other-bucket'), dict(account='f' * 32), dict(bucket='x/../y'), 'read', 'gone']
        for case in cases:
            with self.subTest(case=case):
                self.fresh()
                if case == 'read':
                    self.api.tokens[self.first[0]]['policies'][0]['permission_groups'] = [{'id': f'{21:032x}'}]
                elif case == 'gone':
                    self.api.tokens.clear()
                else:
                    self.put(self.first, **case)
                self.api.requests.clear()
                self.assertEqual(self.run_main('rotate-r2')[0], hs.REFUSED)
                self.assertEqual([r for r in self.api.requests if r[0] != 'GET'], [])
        self.fresh()
        self.api.widen = True
        self.assertEqual(self.run_main('rotate-r2')[0], hs.FAILED)
        self.assertEqual(self.pair(), self.first)
        self.settled()

    def test_a_token_that_cannot_list_the_bucket_changes_nothing(self):
        for fail in ('list', 'lost', 'POST /accounts'):
            with self.subTest(fail=fail):
                self.fresh()
                self.api.fail = {fail}
                self.assertEqual(self.run_main('rotate-r2')[0], hs.FAILED)
                self.assertEqual(self.pair(), self.first)
                self.settled()

    def test_a_first_rotation_and_an_outside_change_need_take_over(self):
        self.fresh(managed=False)
        self.assertEqual(self.run_main('rotate-r2')[0], hs.REFUSED)
        self.assertEqual(self.run_main('rotate-r2', '--due'), (hs.OK, ''))
        self.assertEqual(self.pair(), self.hand)
        self.assertEqual(self.run_main('rotate-r2', '--take-over')[0], hs.OK)
        self.host.backup()
        self.run_main('rotate-r2', '--due')
        self.settled()                                   # the hand-made token is gone too
        self.api.tokens['c' * 32] = {'value': self.api.HAND, 'name': 'hand', 'policies': [
            {'effect': 'allow', 'permission_groups': [{'id': f'{20:032x}'}], 'resources': {}}]}
        self.put(self.hand)
        self.assertEqual(self.run_main('rotate-r2')[0], hs.EXTERNAL)
        self.assertEqual(self.pair(), self.hand)
        self.assertEqual(self.run_main('rotate-r2', '--take-over')[0], hs.OK)
        self.host.backup()
        self.run_main('rotate-r2', '--due')
        self.settled()                                   # the one Haven held as well
        # A pair that somebody writes while a token waits is kept.
        self.run_main('rotate-r2')
        self.put(['9' * 32, '8' * 64])
        self.assertIn('changed outside', self.run_main('rotate-r2', '--due')[1])
        self.assertEqual(self.pair(), ['9' * 32, '8' * 64])

    def test_doctor_sees_a_first_rotation_that_waits_or_failed(self):
        self.fresh(managed=False)
        self.run_main('rotate-r2', '--take-over')
        self.assertIn(('warn', 'cloudflare-r2: a first rotation is waiting to finish'), self.base().health())
        self.assertEqual(self.base().listing()['waiting'], ['cloudflare-r2'])      # the console's only sign of it (#622)
        self.api.tokens[self.pair()[0]]['value'] += 'x'
        self.host.backup()
        self.run_main('rotate-r2', '--due')
        self.assertEqual(self.pair(), self.hand)
        failed = [text for level, text in self.base().health() if text.startswith('backup-token-rotation: due ')]
        self.assertEqual(len(failed), 1)
        self.run_main('rotate-r2', '--take-over')
        self.host.backup()
        self.assertIn('finished', self.run_main('rotate-r2', '--due')[1])
        self.assertFalse([t for _, t in self.base().health() if 'backup-token-rotation' in t or 'waiting' in t])
        self.assertEqual(self.base().listing()['waiting'], [])

    def test_a_check_comes_back_after_it_is_done(self):
        day = lambda n: hs.now_iso(self.host.now + n * 86400)[:10]
        due = lambda: [text for level, text in self.base().health() if text.startswith('backup-password')]
        use = 'Check that the LastPass note matches the Pi'
        self.assertEqual(self.run_main('reminder-set', 'backup-password', use, day(90), '--every', '90')[0], hs.OK)
        self.host.now += 82 * 86400
        self.assertEqual(due(), [])
        self.host.now += 20 * 86400      # late: still one warning, never a failure
        self.assertEqual(due(), [f'backup-password: due {day(-12)}: {use}. Afterwards run reminder-done backup-password'])
        self.assertIn(day(90), self.run_main('reminder-done', 'backup-password')[1])
        self.assertEqual(due(), [])
        self.assertEqual(self.run_main('reminder-set', 'backup-password', use, day(3))[0], hs.OK)      # as the console does
        self.assertEqual(self.tree.store().get('reminder', 'backup-password')['every'], 90)
        self.assertEqual(self.run_main('reminder-set', 'once', 'A key', day(60))[0], hs.OK)
        for argv in (('reminder-done', 'once'), ('reminder-done', 'missing'), ('reminder-done', '../x'), ('list', '--every', '30'),
                     ('reminder-set', 'x', 'A key', day(9), '--every', '6'), ('reminder-set', 'x', 'A key', day(9), '--every', '366')):
            self.assertEqual(self.run_main(*argv)[0], hs.REFUSED)

    def test_only_its_own_command_touches_the_backup_credentials(self):
        self.run_main('rotate-r2')
        with mock.patch.object(hs, 'R2File', side_effect=AssertionError('r2.env was read')):
            for argv in (['recover'], ['rotate-due'], ['list'], ['list', '--json'], ['health'], ['policy-dns', '--hour', '4']):
                self.run_main(*argv)
        self.assertIsNotNone(self.tree.store().get('pending', 'cloudflare-r2'))

    def test_the_timer_rotates_when_due_and_waits_for_backup_jobs(self):
        store = self.tree.store()
        entry = store.get('secret', 'cloudflare-r2')
        self.assertEqual(self.run_main('rotate-r2', '--due'), (hs.OK, ''))
        entry.update(rotated=self.host.now - 91 * 86400, hour=time.gmtime(self.host.now).tm_hour)
        store.put('secret', 'cloudflare-r2', entry)
        self.host.busy = True
        self.assertEqual(self.run_main('rotate-r2', '--due')[0], hs.BUSY)
        self.host.busy = False
        self.assertIn('waiting for a complete backup', self.run_main('rotate-r2', '--due')[1])

    def test_unsafe_credential_files_are_refused(self):
        def swap():
            os.rename(self.path, self.path + '.real')
            os.symlink(self.path + '.real', self.path)
        good = self.first
        for name, change in (
                ('mode', lambda: os.chmod(self.path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP)), ('link', swap),
                ('hard link', lambda: os.link(self.path, self.path + '.x')),
                ('session token', lambda: self.put(good, tail='AWS_SESSION_TOKEN=x\n')),
                ('twice', lambda: self.put(good, tail=f'AWS_ACCESS_KEY_ID={good[0]}\n')),
                ('other key', lambda: self.put(['AKIA' + 'X' * 16, good[1]])), ('missing', lambda: os.unlink(self.path))):
            with self.subTest(name=name):
                self.fresh()
                good = self.first
                change()
                self.assertEqual(self.run_main('rotate-r2')[0], hs.REFUSED)
        # The directory: writable by its group, owned by somebody else, or not a directory.
        self.fresh()
        for mode, owner in ((stat.S_IFDIR | 0o770, UID), (stat.S_IFDIR | 0o700, UID + 1), (stat.S_IFLNK | 0o700, UID)):
            with self.subTest(mode=mode, owner=owner), mock.patch.object(
                    hs.os, 'lstat', return_value=mock.Mock(st_mode=mode, st_uid=owner)), self.assertRaises(hs.Refusal):
                hs.R2File().pair()
        self.assertEqual(hs.R2File().pair(), self.first)

    def test_the_request_signature_matches_the_published_aws_example(self):
        made = hs.s3_headers('examplebucket.s3.amazonaws.com', '/', 'max-keys=2&prefix=J', 'AKIAIOSFODNN7EXAMPLE',
                             'wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY', '20130524T000000Z', 'us-east-1')
        self.assertTrue(made['Authorization'].endswith(
            'Signature=34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7'))

    def test_the_bucket_request_goes_to_the_one_bucket_and_shows_no_key(self):
        mock.patch.stopall()
        seen = []
        for where, host in (('default', 'a' * 32 + '.r2'), ('eu', 'a' * 32 + '.eu.r2')):
            provider = hs.R2Tokens('a' * 32, 'b' * 32, where, 'haven-backup')
            provider.opener = mock.Mock(open=lambda request, timeout: seen.append(request) or _Response(b'<ListBucketResult/>'))
            provider._list('c' * 32, 'SECRETCANARY')
            self.assertEqual(seen[-1].full_url, f'https://{host}.cloudflarestorage.com/haven-backup?list-type=2&max-keys=1')
            self.assertNotIn('CANARY', str(seen[-1].header_items()) + seen[-1].full_url)
        provider.opener = mock.Mock(open=lambda request, timeout: _Response(b'<html>'))
        with self.assertRaises(hs.ProviderError):
            provider._list('c' * 32, 'SECRETCANARY')

    def test_the_unit_states_are_read_from_systemd(self):
        states = {}
        def run(argv, **_):
            self.assertEqual(argv[:3], ['systemctl', '--system', 'show'])
            text = {'LoadState': 'loaded', 'ActiveState': 'inactive', **states.get(argv[-1], {})}
            return subprocess.CompletedProcess(argv, 0, ''.join(f'{k}={v}\n' for k, v in text.items()).encode(), b'')
        host = hs.Host()
        host.run = run
        self.assertEqual(host.backup_units(), (False, None))
        done = {'ExecMainStartTimestamp': '@1800000000'}
        for extra, want in (({'Result': 'success', 'ExecMainStatus': '0'}, (True, False)),
                            ({'Result': 'success', 'ExecMainStatus': '3'}, (False, False)),
                            ({'Result': 'exit-code', 'ExecMainStatus': '1', 'ActiveState': 'failed'}, (False, True))):
            states[hs.R2_UPLOAD] = dict(done, **extra)
            self.assertEqual(host.backup_units(), (False, (1800000000, *want)))
        for unit in hs.R2_UNITS:
            for state in ('active', 'activating', 'deactivating', ''):
                states.clear()
                states[unit] = {'ActiveState': state}
                self.assertTrue(host.backup_units()[0])
        states[hs.R2_UNITS[0]] = {'LoadState': 'not-found'}
        with self.assertRaises(hs.Refusal):
            host.backup_units()


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


# --- Command line (separate processes) -------------------------------------------------------------

def driver():
    """Run main() in a fresh process with fakes. Used by the kill and prompt tests."""
    config = json.loads(os.environ['HAVEN_SECRETS_TEST_DRIVER'])
    tree = Tree.__new__(Tree)
    tree.base, tree.data, tree.store_path = config['base'], config['data'], config['store']
    provider = FakeProvider(config['provider'])
    host = FakeHost(tree, provider)
    host.snapshot = {}
    snapshot_file = os.path.join(config['base'], 'snapshot.json')
    if os.path.exists(snapshot_file):
        host.snapshot = json.load(open(snapshot_file))
    original_restart = host.restart

    def restart(persona, app):
        original_restart(persona, app)
        json.dump(host.snapshot, open(snapshot_file, 'w'))
    host.restart = restart

    def checkpoint(name):
        if name == config.get('kill_at'):
            os.kill(os.getpid(), signal.SIGKILL)
    hs.PROVIDERS['openrouter'] = lambda: provider
    manager_store = hs.Store(config['store'], device_key_reader=lambda: DEVICE, owner_uid=UID)
    sys.exit(hs.main(sys.argv[1:], lambda: hs.Manager(manager_store, provider, host, checkpoint=checkpoint)))


class KeyHealth(RotationBase):
    """#650: the expected keys, one read-only check per provider, and what doctor hears."""

    GITHUB = 'github_pat_GITHUBCANARY0123456789abcdefghij'
    CF_MANAGEMENT, CF_DNS, R2_TOKEN = ('cfat_' + word + 'CANARY0123456789abcdef0123456789' for word in ('MGMT', 'DNS', 'R2'))
    RUNPOD = FAKE_POD
    ACCOUNT, R2_IDENT = 'a' * 32, 'b' * 32
    GOOD = {'openrouter.ai': b'{"data": {}}', 'api.runpod.io': b'{"data": {"pod": {"id": "x"}}}',
            'api.github.com': b'{"login": "x"}', 'api.cloudflare.com': b'{"success": true, "result": {"status": "active"}}',
            'r2': b'<ListBucketResult/>'}

    def setUp(self):
        super().setUp()
        store = self.tree.store()
        for name, value in (('openrouter-persona-alpha', HAND), ('github-persona-alpha', self.GITHUB),
                            ('cloudflare-management', self.CF_MANAGEMENT), ('cloudflare-dns', self.CF_DNS)):
            store.put('secret', name, {'value': value, 'state': 'active'})
        store.put('secret', 'cloudflare-r2', {'value': self.R2_TOKEN, 'ident': self.R2_IDENT, 'state': 'active',
                                              'bucket': self.ACCOUNT + '_eu_backups'})
        store.put('secret', 'cloudflare-target', {'account': self.ACCOUNT, 'zone': 'c' * 32})
        self.stack(f'RUNPOD_API_KEY={self.RUNPOD}\nRUNPOD_POD_ID=abcdefgh1234\n')
        self.calls, self.answers, self.now = [], {}, 1_800_000_000
        patch = mock.patch.object(hs, 'http_probe', self.probe)
        patch.start()
        self.addCleanup(patch.stop)

    def stack(self, text):
        path = os.path.join(self.tree.base, 'stack.env')
        with open(path, 'w') as handle:
            handle.write(text)
        os.chmod(path, 0o600)

    @staticmethod
    def group(host):
        return 'r2' if host.endswith('.r2.cloudflarestorage.com') else host

    def probe(self, url, headers, data=None):
        group = self.group(url.split('/')[2])
        self.calls.append((group, url, headers, data))
        return self.answers.get(group, (200, {}, self.GOOD[group]))

    def manager(self):
        manager = self.tree.manager()
        manager.clock = lambda: self.now
        return manager

    def rows(self):
        return {row['name']: row for row in hs.key_rows(self.manager())}

    HELD = {'openrouter-management': 'openrouter.ai', 'openrouter-persona-alpha': 'openrouter.ai',
            'runpod-api': 'api.runpod.io', 'github-persona-alpha': 'api.github.com',
            'cloudflare-management': 'api.cloudflare.com', 'cloudflare-dns': 'api.cloudflare.com', 'cloudflare-r2': 'r2'}

    def test_an_empty_store_lists_every_expected_key_as_not_set_up(self):
        tree = Tree(personas=())
        self.tree, self.answers = tree, {}
        self.stack('WEBUI_PORT=3000\n')
        with captured() as (out, _):
            self.assertEqual(hs.run_command(['list', '--json'], self.manager), hs.OK)
        data = json.loads(out.getvalue())
        self.assertEqual({row['name'] for row in data['keys']}, {key[0] for key in hs.KEYS})
        self.assertEqual({(row['health'], row['date']) for row in data['keys']}, {(hs.ABSENT, None)})
        self.assertEqual(data['secrets'], [], 'existing readers see no new rows')
        self.assertEqual([text.split(':')[0] for _, text in hs.key_health(self.manager())],
                         ['openrouter-management', 'runpod-api', 'tailscale-auth-key', 'pr-update-token'])

    def test_only_a_rejection_shows_as_rejected_for_each_provider(self):
        answers = {'works': None, 'rejected': (401, {}, b''), 'unreachable': (0, {}, b''), 'rate limited': (429, {}, b''),
                   'forbidden': (403, {}, b''), 'server error': (500, {}, b''), 'redirect': (302, {}, b''),
                   'unreadable': (200, {}, b'<html>nope')}
        for group in self.GOOD:
            names = [name for name, host in self.HELD.items() if host == group]
            for case, answer in answers.items():
                with self.subTest(provider=group, case=case):
                    self.answers = {}
                    for name in names:
                        self.tree.store().delete('health', name)
                    if answer:
                        self.answers[group] = answer
                    hs.check_keys(self.manager())
                    rows = self.rows()
                    expected = {'works': hs.WORKS, 'rejected': hs.REJECTED}.get(case, hs.UNREACHABLE)
                    self.assertEqual({rows[n]['health'] for n in names}, {expected})
                    self.assertEqual({rows[n]['health'] for n in self.HELD if n not in names}, {hs.WORKS})
        # An answer that is no verdict keeps the last result and its date.
        self.answers = {}
        hs.check_keys(self.manager())
        first, self.now = self.now, self.now + 86400
        self.answers = {group: (503, {}, b'') for group in self.GOOD}
        hs.check_keys(self.manager())
        self.assertEqual({(r['health'], r['checked'], r['unreachable']) for n, r in self.rows().items() if n in self.HELD},
                         {(hs.WORKS, first, True)})

    def test_a_providers_own_word_rejects_and_a_missing_pod_does_not(self):
        for group, body, expected in (
                ('api.cloudflare.com', b'{"success": true, "result": {"status": "disabled"}}', hs.REJECTED),
                ('api.cloudflare.com', b'{"success": true, "result": {"status": "expired"}}', hs.REJECTED),
                ('api.cloudflare.com', b'{"success": false, "errors": []}', hs.UNREACHABLE),
                ('api.runpod.io', b'{"errors": [{"message": "Unauthorized"}]}', hs.REJECTED),
                ('api.runpod.io', b'{"data": {"pod": null}}', hs.UNREACHABLE)):
            with self.subTest(body=body):
                for name in self.HELD:
                    self.tree.store().delete('health', name)
                self.answers = {group: (200, {}, body)}
                hs.check_keys(self.manager())
                name = 'runpod-api' if group == 'api.runpod.io' else 'cloudflare-dns'
                self.assertEqual(self.rows()[name]['health'], expected)

    def test_each_key_goes_only_to_its_own_provider_and_no_value_is_shown(self):
        with captured() as (out, err):
            for command in (['test-keys'], ['list', '--json'], ['health']):
                self.assertEqual(hs.run_command(command, self.manager), hs.OK)
        values = {MANAGEMENT: 'openrouter.ai', HAND: 'openrouter.ai', self.RUNPOD: 'api.runpod.io',
                  self.GITHUB: 'api.github.com', self.CF_MANAGEMENT: 'api.cloudflare.com',
                  self.CF_DNS: 'api.cloudflare.com'}
        secret = hashlib.sha256(self.R2_TOKEN.encode()).hexdigest()
        for group, url, headers, data in self.calls:
            sent = url + str(headers) + str(data)
            self.assertEqual({host for value, host in values.items() if value in sent} - {group}, set(), url)
            self.assertNotIn(self.R2_TOKEN, sent)
            self.assertNotIn(secret, sent, 'R2 gets a signature, not the secret')
        self.assertEqual(sorted(c[0] for c in self.calls), sorted(self.HELD.values()))
        self.assertIn('runpod-api: works', out.getvalue())
        for value in (*values, self.R2_TOKEN, secret):
            self.assertNotIn(value, out.getvalue() + err.getvalue())
            self.assertNotIn(value.encode(), self.tree.tree_text().replace(f'RUNPOD_API_KEY={self.RUNPOD}'.encode(), b''))

    def test_a_value_in_another_providers_form_is_not_sent(self):
        self.stack(f'RUNPOD_API_KEY={self.GITHUB}\nRUNPOD_POD_ID=abcdefgh1234\n')
        self.tree.store().put('secret', 'openrouter-persona-alpha', {'value': self.GITHUB, 'state': 'active'})
        hs.check_keys(self.manager())
        self.assertNotIn('api.runpod.io', [c[0] for c in self.calls])
        self.assertEqual(self.rows()['runpod-api']['health'], hs.UNCHECKABLE)
        self.assertEqual(self.rows()['openrouter-persona-alpha']['health'], hs.UNCHECKABLE)

    def test_a_check_changes_no_key_restarts_nothing_and_needs_no_lock(self):
        snapshot = lambda: ({n: self.tree.store().get('secret', n) for n in self.tree.store().names('secret')},
                            open(self.tree.env('alpha'), 'rb').read(),
                            open(os.path.join(self.tree.base, 'stack.env'), 'rb').read())
        before = snapshot()
        self.answers = {group: (401, {}, b'') for group in self.GOOD}
        with hs.apply_lock():
            hs.check_keys(self.manager())
        self.assertEqual(snapshot(), before)
        self.assertEqual(self.tree.host.restarts, [])

    def test_github_refreshes_the_expiry_date(self):
        self.answers = {'api.github.com': (200, {'GitHub-Authentication-Token-Expiration': '2027-04-01 10:00:00 UTC'}, b'{"login": "x"}')}
        hs.check_keys(self.manager())
        entry = self.tree.store().get('secret', 'github-persona-alpha')
        self.assertEqual((entry['expires'], entry['expiry'], entry['value']), ('2027-04-01', 'date', self.GITHUB))

    def test_the_timer_checks_once_a_day_and_an_outage_never_delays_a_rotation(self):
        self.tree.provider.seed(MANAGEMENT)
        self.tree.store().delete('secret', 'openrouter-persona-alpha')
        self.tree.manager().rotate('alpha', create=True, take_over=True)
        self.tree.manager().set_policy('alpha', {'interval_days': 7})
        old = self.tree.store().get('secret', 'openrouter-persona-alpha')
        self.now = (old['rotated'] // 86400 + 9) * 86400 + 3 * 3600
        self.answers = {group: (0, {}, b'') for group in self.GOOD}
        for name in ('cloudflare-dns', 'cloudflare-r2', 'cloudflare-management', 'github-persona-alpha'):
            self.tree.store().delete('secret', name)
        with captured(), mock.patch.object(hs.OpenRouter, 'key_expiry', return_value=None):
            self.assertEqual(hs.rotate_due(self.manager), hs.OK)
        self.assertNotEqual(env_value(self.tree.env('alpha')), old['value'])
        self.assertEqual(sorted(c[0] for c in self.calls), ['api.runpod.io', 'openrouter.ai'],
                         'one call to a host that is down, and the other provider is still asked')
        for wait, asked in ((60, 0), (hs.HEALTH_RETRY, 2), (hs.HEALTH_RETRY, 2)):
            self.now, self.calls = self.now + wait, []
            hs.check_keys(self.manager(), due_only=True)
            self.assertEqual(len(self.calls), asked, wait)
        self.answers, self.now = {}, self.now + hs.HEALTH_RETRY
        hs.check_keys(self.manager(), due_only=True)
        for wait, asked in ((3600, 0), (hs.HEALTH_EVERY, 3)):
            self.now, self.calls = self.now + wait, []
            hs.check_keys(self.manager(), due_only=True)
            self.assertEqual(len(self.calls), asked, wait)

    def test_doctor_rows_and_a_replaced_key(self):
        self.answers = {'api.runpod.io': (401, {}, b'')}
        hs.check_keys(self.manager())
        texts = lambda **kw: [(level, text) for level, text in hs.key_health(self.manager(), **kw)
                              if not text.startswith(('tailscale', 'pr-update'))]
        self.assertEqual([(level, text.split(':')[0]) for level, text in texts()], [('fail', 'runpod-api')])
        self.assertEqual(texts(runpod_checked=True), [])
        self.now += hs.HEALTH_STALE + 1
        self.assertIn(('warn', 'openrouter-management: the key has not been checked since 2027-01-15; run test-keys'),
                      texts(runpod_checked=True))
        self.stack(f'RUNPOD_API_KEY={self.RUNPOD}x\nRUNPOD_POD_ID=abcdefgh1234\n')
        self.assertIsNone(self.rows()['runpod-api']['health'], 'the old result was for the old key')
        self.assertIn(('warn', 'runpod-api: the key has not been checked; run test-keys'), texts())
        with captured() as (out, _):
            self.assertEqual(hs.run_command(['health', '--runpod-checked'], self.manager), hs.OK)
        self.assertNotIn('runpod-api: the key', out.getvalue())
        with self.assertRaises(hs.Refusal):
            hs.parse(['list', '--runpod-checked'])

    def test_a_key_used_elsewhere_has_no_value_and_a_reminder_fills_its_row(self):
        reminders = [key for key in hs.KEYS if key[4] == 'reminder']
        self.assertEqual([key[1] for key in reminders], ['TAILSCALE_AUTH_KEY', 'PR_UPDATE_TOKEN'])
        for name, *_ in reminders:
            with self.assertRaises(hs.Refusal):
                self.tree.store().put('secret', name, {'value': HAND})
            self.assertIsNone(self.rows()[name]['date'])
        self.manager().set_reminder('pod-tailscale', 'RunPod pod Tailscale auth key', '2027-02-01')
        hs.check_keys(self.manager())
        row = self.rows()['tailscale-auth-key']
        self.assertEqual((row['health'], row['date'], row['reminder']), (hs.UNCHECKABLE, '2027-02-01', 'pod-tailscale'))
        self.assertEqual(sum('TAILSCALE' in r['credential'] for r in self.rows().values()), 1)
        self.assertEqual(self.rows()['pr-update-token']['health'], hs.ABSENT)

    def test_a_date_for_a_key_used_elsewhere_warns_and_never_fails_doctor(self):
        # #677: nothing on this host uses these keys, so a passed date must not stop a deploy.
        today = hs.datetime.datetime.fromtimestamp(self.now, hs.datetime.timezone.utc).date()
        day = lambda days: (today + hs.datetime.timedelta(days)).isoformat()
        rows = lambda name: [row for row in self.manager().health() if row[1].startswith(name + ':')]
        for name, use in (('tailscale-auth-key', 'pod key'), ('pr-update-token', 'train'),
                          ('pod-tailscale', 'RunPod pod Tailscale auth key')):
            for days, word in ((-5, 'expired'), (5, 'expires'), (20, 'expires')):
                self.manager().set_reminder(name, use, day(days))
                self.assertEqual(rows(name), [('warn', f'{name}: the key {word} {day(days)}')], days)
            self.manager().set_reminder(name, use, day(200))
            self.assertEqual(rows(name), [])
            self.tree.store().delete('reminder', name)
        # A date for a key Haven holds, or one it does not know, still fails.
        for name in ('openrouter-management', 'runpod-api', 'own-key'):
            self.manager().set_reminder(name, 'a key', day(-5))
            self.assertEqual(rows(name), [('fail', f'{name}: the key expired {day(-5)}')])

    def test_the_call_follows_no_redirect_and_no_proxy_and_is_short(self):
        with mock.patch.object(hs.urllib.request, 'build_opener') as build:
            build.return_value.open.side_effect = OSError('secret header')
            self.assertEqual(PROBE('https://openrouter.ai/api/v1/key', {}), (0, {}, b''))
        proxy, redirect, _ = build.call_args[0]
        self.assertEqual(proxy.proxies, {})
        self.assertIsInstance(redirect, hs._NoRedirect)
        self.assertEqual(build.return_value.open.call_args[1], {'timeout': 10})

    def test_the_readme_table_and_the_list_agree(self):
        with open(os.path.join(HERE, '..', 'README.md')) as handle:
            section = handle.read().split('## External account dependencies')[1].split('\n###')[0]
        table = {}
        for line in section.split('\n'):
            cells = [cell.strip().replace('`', '').replace('*', '') for cell in line.split('|')[1:-1]]
            if len(cells) == 6 and cells[-1] in ('rotated', 'pasted', 'reminder only'):
                table.update(dict.fromkeys(cells[0].split(' and '), cells[-1]))
        word = {'reminder': 'reminder only'}
        listed = {part: word.get(handling, handling)
                  for credential, handling in [(k[1], k[4]) for k in hs.KEYS] + [(k[2], k[5]) for k in hs.PERSONA_KEYS]
                  for part in credential.split(' and ')}
        self.assertEqual(table, listed)


class Processes(unittest.TestCase):
    def setUp(self):
        self.tree = Tree().with_management()
        self.provider_path = os.path.join(self.tree.base, 'provider.json')
        self.tree.provider.path = self.provider_path
        self.tree.provider.save()

    def run_driver(self, *argv, stdin=b'', kill_at=None, pass_fds=(), tty=False):
        config = {'base': self.tree.base, 'data': self.tree.data, 'store': self.tree.store_path,
                  'provider': self.provider_path, 'kill_at': kill_at}
        env = dict(os.environ, HAVEN_SECRETS_TEST_DRIVER=json.dumps(config))
        return subprocess.run([sys.executable, '-IB', os.path.abspath(__file__), *argv], input=stdin,
                              capture_output=True, env=env, pass_fds=pass_fds, timeout=60)

    def test_processes(self):
        """Each case runs on fresh fixtures; a failure names its case."""
        def a_real_kill_at_each_step_is_recovered_by_the_next_process():
            self.assertEqual(self.run_driver('create', 'alpha').returncode, 0)
            for step in STEPS[1:]:
                with self.subTest(step=step):
                    result = self.run_driver('rotate', 'alpha', kill_at=step)
                    self.assertEqual(result.returncode, -signal.SIGKILL)
                    self.assertEqual(self.run_driver('recover').returncode, 0)
                    provider = FakeProvider(self.provider_path)
                    value = env_value(self.tree.env('alpha'))
                    self.assertTrue(provider.accepts(value))
                    self.assertEqual(len(provider.managed_active('alpha')), 1)
                    self.assertEqual(len(provider.keys), 1)

        def set_management_from_standard_input_and_a_descriptor():
            os.unlink(os.path.join(self.tree.store_path, 'openrouter-management.secret'))
            result = self.run_driver('set-management', 'openrouter', stdin=(MANAGEMENT + '\n').encode())
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn(MANAGEMENT.encode(), result.stdout + result.stderr)
            self.assertEqual(self.tree.store().get('secret', 'openrouter-management')['value'], MANAGEMENT)
            os.unlink(os.path.join(self.tree.store_path, 'openrouter-management.secret'))
            read, write = os.pipe()
            os.write(write, MANAGEMENT.encode())
            os.close(write)
            result = self.run_driver('set-management', 'openrouter', '--fd', str(read), pass_fds=(read,))
            os.close(read)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn(MANAGEMENT.encode(), result.stdout + result.stderr)
            self.assertEqual(self.tree.store().get('secret', 'openrouter-management')['value'], MANAGEMENT)

        def a_wrong_management_key_is_refused_and_not_stored():
            os.unlink(os.path.join(self.tree.store_path, 'openrouter-management.secret'))
            wrong = 'sk-or-v1-WRONGCANARY0123456789abcdef'
            result = self.run_driver('set-management', 'openrouter', stdin=wrong.encode())
            self.assertEqual(result.returncode, 2)
            self.assertNotIn(wrong.encode(), result.stdout + result.stderr)
            self.assertEqual(os.listdir(self.tree.store_path), [])
            result = self.run_driver('set-management', 'openrouter', stdin=b'not a key')
            self.assertEqual(result.returncode, 1)
            self.assertNotIn(b'not a key', result.stdout + result.stderr)

        def the_hidden_prompt_does_not_echo():
            os.unlink(os.path.join(self.tree.store_path, 'openrouter-management.secret'))
            config = {'base': self.tree.base, 'data': self.tree.data, 'store': self.tree.store_path,
                      'provider': self.provider_path, 'kill_at': None}
            env = dict(os.environ, HAVEN_SECRETS_TEST_DRIVER=json.dumps(config))
            pid, fd = pty.fork()
            if pid == 0:
                os.execve(sys.executable, [sys.executable, '-IB', os.path.abspath(__file__), 'set-management', 'openrouter'], env)
            seen = b''
            sent = False
            deadline = __import__('time').monotonic() + 30
            while __import__('time').monotonic() < deadline:
                ready, _, _ = select.select([fd], [], [], 1)
                if ready:
                    try:
                        chunk = os.read(fd, 4096)
                    except OSError:
                        break
                    if not chunk:
                        break
                    seen += chunk
                    if b'hidden' in seen and not sent:
                        os.write(fd, MANAGEMENT.encode() + b'\n')
                        sent = True
            _, status = os.waitpid(pid, 0)
            self.assertTrue(sent, seen)
            self.assertEqual(os.waitstatus_to_exitcode(status), 0, seen)
            self.assertNotIn(MANAGEMENT.encode(), seen, 'the prompt echoed the value')
            self.assertEqual(self.tree.store().get('secret', 'openrouter-management')['value'], MANAGEMENT)

        def nothing_from_the_command_line_is_echoed_or_accepted_as_a_value():
            for argv in (('rotate', MANAGEMENT), ('create', 'alpha', MANAGEMENT), ('set-management', MANAGEMENT),
                         ('set-management', 'cloudflare'), ('set-management', 'openrouter', MANAGEMENT),
                         ('rotate', 'alpha', f'--limit={MANAGEMENT}'), ('--' + MANAGEMENT,), (MANAGEMENT,),
                         ('set-management', 'openrouter', '--fd', MANAGEMENT), ('create', 'alpha', '--limit', '0'),
                         ('create', 'alpha', '--limit', '501'), ('create', 'alpha', '--limit', '1e3'),
                         ('rotate', 'alpha', '--fd', '5'), ('delete', 'alpha', '--take-over'), (),
                         ('rotate', 'alpha', '--wat-CANARY1'), ('wat-CANARY2',), ('set-management', 'wat-CANARY3'),
                         ('create', 'wat-CANARY4')):
                with self.subTest(argv=argv):
                    result = self.run_driver(*argv, stdin=b'')
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertNotIn(b'CANARY', result.stdout + result.stderr)
                    self.assertNotIn(b'Traceback', result.stderr)
            self.assertEqual(os.listdir(self.tree.store_path), ['openrouter-management.secret'])

        def it_refuses_to_run_without_root():
            if os.geteuid() == 0:
                return   # needs a non-root run
            env = {k: v for k, v in os.environ.items() if not k.startswith('HAVEN_')}
            result = subprocess.run([sys.executable, '-IB', os.path.join(HERE, 'haven-secrets.py'), 'list'],
                                    capture_output=True, env=env, timeout=60)
            self.assertEqual(result.returncode, 1)
            self.assertIn(b'Run as root', result.stderr)
            self.assertNotIn(b'Traceback', result.stderr)

        def a_held_apply_lock_is_not_waited_for():
            import fcntl
            fd = os.open(os.environ['HAVEN_PERSONA_APPLY_LOCK'], os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                result = self.run_driver('rotate', 'alpha')
            finally:
                os.close(fd)
            self.assertEqual(result.returncode, 1, 'the driver bypasses the lock only through its manager')
            # Through the real lock helper: busy, not waiting.
            fd = os.open(os.environ['HAVEN_PERSONA_APPLY_LOCK'], os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                with self.assertRaises(hs.Busy), hs.apply_lock():
                    pass
            finally:
                os.close(fd)

        cases = (a_real_kill_at_each_step_is_recovered_by_the_next_process, set_management_from_standard_input_and_a_descriptor, a_wrong_management_key_is_refused_and_not_stored, the_hidden_prompt_does_not_echo, nothing_from_the_command_line_is_echoed_or_accepted_as_a_value, it_refuses_to_run_without_root, a_held_apply_lock_is_not_waited_for,)
        for case in cases:
            with self.subTest(case=case.__name__):
                self.setUp()
                case()


    def test_policy_reminders_and_listing(self):
        """#571: policy bounds, key-shaped reminders refused, the JSON listing holds no value."""
        self.assertEqual(self.run_driver('create', 'alpha').returncode, 0)
        before = self.tree.store().get('secret', 'openrouter-persona-alpha')
        ok = self.run_driver('policy', 'alpha', '--interval-days', '30', '--hour', '4', '--limit', '25', '--auto', 'off')
        self.assertEqual(ok.returncode, 0, ok.stderr)
        entry = self.tree.store().get('secret', 'openrouter-persona-alpha')
        self.assertEqual((entry['interval_days'], entry['hour'], entry['limit'], entry['auto']), (30, 4, 25, False))
        self.assertEqual(entry['value'], before['value'], 'a policy change never touches the key')
        for argv in (('policy', 'alpha'), ('policy', 'alpha', '--interval-days', '6'), ('policy', 'alpha', '--interval-days', '366'),
                     ('policy', 'alpha', '--hour', '24'), ('policy', 'alpha', '--limit', '501'), ('policy', 'alpha', '--auto', 'maybe'),
                     ('policy', 'beta', '--hour', '1'), ('policy', 'openrouter-management', '--hour', '1'),
                     ('policy', 'alpha', '--hour', 'CANARY1'), ('list', '--auto', 'on'), ('rotate', 'alpha', '--hour', '3')):
            with self.subTest(argv=argv):
                result = self.run_driver(*argv)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertNotIn(b'CANARY', result.stdout + result.stderr)
        self.assertEqual(self.tree.store().get('secret', 'openrouter-persona-alpha')['hour'], 4)
        good = self.run_driver('reminder-set', 'tailscale-key', 'Tailscale auth key for the Pi', '2027-02-01')
        self.assertEqual(good.returncode, 0, good.stderr)
        self.assertEqual(self.run_driver('reminder-set', 'openrouter-management', 'Management key', '2027-03-01').returncode, 0)
        for argv in (('reminder-set', 'k', 'sk-or-v1-0123456789abcdef0123', '2027-02-01'),
                     ('reminder-set', 'k', 'use github_pat_11ABCDEFG0123456789_abcdefghij', '2027-02-01'),
                     ('reminder-set', 'k', 'ghp_0123456789abcdefghij0123456789abcd', '2027-02-01'),
                     ('reminder-set', 'k', 'abc123DEF456ghi789JKL012mno', '2027-02-01'),
                     ('reminder-set', 'sk-or-v1-0123456789abcdef0123', 'fine', '2027-02-01'),
                     ('reminder-set', 'Bad Name', 'fine', '2027-02-01'), ('reminder-set', 'k', 'fine', '2027-02-30'),
                     ('reminder-set', 'k', 'fine', '27-02-01'), ('reminder-set', 'k', 'bad;chars', '2027-02-01'),
                     ('reminder-set', 'k', 'x' * 81, '2027-02-01'), ('reminder-set', 'k', 'fine'),
                     ('reminder-remove',), ('reminder-remove', 'Bad')):
            with self.subTest(argv=argv):
                result = self.run_driver(*argv)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertNotIn(b'0123456789abcdef', result.stdout + result.stderr)
        self.assertEqual(self.tree.store().names('reminder'), ['openrouter-management', 'tailscale-key'])
        listing = self.run_driver('list', '--json')
        self.assertEqual(listing.returncode, 0, listing.stderr)
        for value in (MANAGEMENT, entry['value']):
            self.assertNotIn(value.encode(), listing.stdout + listing.stderr)
        data = json.loads(listing.stdout)
        persona = [row for row in data['secrets'] if row['kind'] == 'persona'][0]
        self.assertEqual((persona['persona'], persona['interval_days'], persona['hour'], persona['auto'], persona['next']),
                         ('alpha', 30, 4, False, None))
        self.assertEqual([r['name'] for r in data['reminders']], ['openrouter-management', 'tailscale-key'])
        self.assertTrue(all(set(row) <= {'name', 'kind', 'provider', 'persona', 'state', 'limit', 'rotated', 'stored',
                                         'interval_days', 'hour', 'auto', 'next', 'result', 'pending', 'expiry', 'expires',
                                         'renewal'} for row in data['secrets']))
        self.assertEqual(self.run_driver('reminder-remove', 'tailscale-key').returncode, 0)
        self.assertEqual(self.tree.store().names('reminder'), ['openrouter-management'])


class ServiceRecord(RotationBase):
    """The Matrix admin credential (#645): sealed like a key, and no key to anything that handles keys."""

    def test_listing_health_check_and_timer_never_see_it(self):
        self.create()
        def seen():
            manager = self.tree.manager()
            with captured() as (out, err):
                code = hs.rotate_due(self.tree.manager)
                for command in (['list'], ['list', '--json'], ['health']):
                    hs.main(command, manager_factory=self.tree.manager)
            return manager.listing(), manager.health(), manager.check(), code, out.getvalue(), err.getvalue()
        before = seen()
        token = 'syt_synthetic_matrix_admin_token'
        store = self.tree.store()
        store.put('service', 'matrix-admin', {'value': token, 'password': 'synthetic-password-' * 3})
        self.assertEqual(store.get('service', 'matrix-admin')['value'], token)
        self.assertEqual(seen(), before)
        self.assertNotIn(token.encode(), self.tree.tree_text())
        for name in ('secret', 'pending', 'reminder'):
            self.assertNotIn('matrix-admin', store.names(name))
        for kind, name in (('secret', 'matrix-admin'), ('service', 'openrouter-management')):
            with self.assertRaises(hs.Refusal):
                store.get(kind, name)


if __name__ == '__main__':
    if os.environ.get('HAVEN_SECRETS_TEST_DRIVER'):
        driver()
    unittest.main()
