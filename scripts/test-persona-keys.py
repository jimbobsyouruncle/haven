#!/usr/bin/env python3
"""Offline unit tests for the persona key wrapping in persona-keys.py (ADR-0011).

Needs python3-cryptography. Runs without root and touches no keyring.
"""
import contextlib
import importlib.util
import io
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('persona_keys', os.path.join(HERE, 'persona-keys.py'))
keys = importlib.util.module_from_spec(spec)
spec.loader.exec_module(keys)

DEVICE = bytes(range(1, 33))
OTHER_DEVICE = bytes(range(2, 34))
IDENTIFIER = '0123456789abcdef0123456789abcdef'


class DeviceKey(unittest.TestCase):
    def test_hex_with_whitespace(self):
        self.assertEqual(keys.parse_device_key(DEVICE.hex().upper() + '\n'), DEVICE)
        spaced = ' '.join(DEVICE.hex()[i:i + 8] for i in range(0, 64, 8))
        self.assertEqual(keys.parse_device_key(spaced), DEVICE)

    def test_unprogrammed_or_malformed_is_refused(self):
        for output in ('0' * 64, '', 'zz' * 32, DEVICE.hex()[:-2], DEVICE.hex() + '00'):
            with self.subTest(output=output), self.assertRaises(keys.KeyError_):
                keys.parse_device_key(output)


class Wrapping(unittest.TestCase):
    def setUp(self):
        self.kek = keys.wrapping_key(DEVICE)
        self.key = os.urandom(keys.MASTER_KEY_BYTES)
        self.record = keys.wrap(self.kek, 'alpha', IDENTIFIER, self.key)

    def test_round_trip_and_no_plaintext(self):
        self.assertEqual(keys.unwrap(self.kek, 'alpha', self.record), (IDENTIFIER, self.key))
        self.assertNotIn(self.key.hex().encode(), self.record)
        self.assertNotIn(self.key, self.record)
        self.assertTrue(self.record.startswith(b'haven-persona-key v1 ' + IDENTIFIER.encode()))

    def test_fresh_nonce_each_wrap(self):
        self.assertNotEqual(self.record, keys.wrap(self.kek, 'alpha', IDENTIFIER, self.key))

    def test_other_device_cannot_unwrap(self):
        with self.assertRaises(keys.KeyError_):
            keys.unwrap(keys.wrapping_key(OTHER_DEVICE), 'alpha', self.record)

    def test_record_is_bound_to_persona_and_identifier(self):
        with self.assertRaises(keys.KeyError_):
            keys.unwrap(self.kek, 'beta', self.record)
        swapped = self.record.replace(IDENTIFIER.encode(), b'f' * 32)
        with self.assertRaises(keys.KeyError_):
            keys.unwrap(self.kek, 'alpha', swapped)

    def test_tampering_is_detected(self):
        last = self.record[-2:-1]
        tampered = self.record[:-2] + (b'0' if last != b'0' else b'1') + b'\n'
        with self.assertRaises(keys.KeyError_):
            keys.unwrap(self.kek, 'alpha', tampered)

    def test_malformed_records_are_refused(self):
        for record in (b'', self.record.rstrip(b'\n'), self.record + b'x',
                       self.record.replace(b'v1', b'v2'), b'\xff' * 10):
            with self.subTest(record=record[:24]), self.assertRaises(keys.KeyError_):
                keys.parse_record(record)


class Names(unittest.TestCase):
    def test_only_valid_persona_names(self):
        keys.check_name('alpha-2')
        for name in ('', 'Alpha', '../x', 'a/b', 'hermes', 'backup', 'a' * 27, '.key'):
            with self.subTest(name=name), self.assertRaises(keys.KeyError_):
                keys.check_name(name)


def ioc(direction, number, size):
    return direction << 30 | size << 16 | ord('f') << 8 | number


HEADER = '/usr/include/linux/fscrypt.h'
ABI_PROBE = r'''
#include <stdio.h>
#include <stddef.h>
#include <linux/fscrypt.h>
int main(void) {
  printf("%lu %lu %lu %lu %lu\n",
    (unsigned long)FS_IOC_SET_ENCRYPTION_POLICY, (unsigned long)FS_IOC_GET_ENCRYPTION_POLICY_EX,
    (unsigned long)FS_IOC_ADD_ENCRYPTION_KEY, (unsigned long)FS_IOC_REMOVE_ENCRYPTION_KEY_ALL_USERS,
    (unsigned long)FS_IOC_GET_ENCRYPTION_KEY_STATUS);
  printf("%zu %zu %zu %zu %zu %zu %zu %zu %zu\n",
    sizeof(struct fscrypt_key_specifier), offsetof(struct fscrypt_key_specifier, u),
    sizeof(struct fscrypt_add_key_arg), offsetof(struct fscrypt_add_key_arg, raw_size),
    offsetof(struct fscrypt_remove_key_arg, removal_status_flags),
    sizeof(struct fscrypt_get_key_status_arg), offsetof(struct fscrypt_get_key_status_arg, status),
    sizeof(struct fscrypt_policy_v2), offsetof(struct fscrypt_policy_v2, master_key_identifier));
  printf("%d %d %d %d %d %d %d %d\n", FSCRYPT_KEY_SPEC_TYPE_IDENTIFIER, FSCRYPT_KEY_STATUS_ABSENT,
    FSCRYPT_KEY_STATUS_PRESENT, FSCRYPT_KEY_REMOVAL_STATUS_FLAG_FILES_BUSY, FSCRYPT_POLICY_V2,
    FSCRYPT_MODE_AES_256_XTS, FSCRYPT_MODE_AES_256_CTS, FSCRYPT_POLICY_FLAGS_PAD_32);
  return 0;
}
'''


class KernelInterface(unittest.TestCase):
    IDENTIFIER = 'a1' * 16

    def test_request_numbers_encode_the_struct_sizes(self):
        self.assertEqual(keys.SET_POLICY, ioc(2, 19, 12))
        self.assertEqual(keys.GET_POLICY_EX, ioc(3, 22, 9))
        self.assertEqual(keys.ADD_KEY, ioc(3, 23, 80))
        self.assertEqual(keys.REMOVE_KEY_ALL_USERS, ioc(3, 25, 64))
        self.assertEqual(keys.GET_KEY_STATUS, ioc(3, 26, 128))

    def test_structures(self):
        spec = keys.key_specifier(self.IDENTIFIER)
        self.assertEqual(len(spec), 40)
        self.assertEqual(spec[:8], struct.pack('=II', 2, 0))
        self.assertEqual(spec[8:24].hex(), self.IDENTIFIER)
        self.assertEqual(spec[24:], bytes(16))
        self.assertEqual(keys.key_specifier(), struct.pack('=II', 2, 0) + bytes(32))
        policy = keys.policy_v2(self.IDENTIFIER)
        self.assertEqual(policy, bytes([2, 1, 4, 3, 0, 0, 0, 0]) + bytes.fromhex(self.IDENTIFIER))

    def test_matches_the_kernel_header(self):
        compiler = shutil.which('cc') or shutil.which('gcc')
        if not compiler or not os.path.exists(HEADER):
            self.skipTest('needs a C compiler and the Linux UAPI headers')
        with tempfile.TemporaryDirectory() as scratch:
            source = os.path.join(scratch, 'abi.c')
            binary = os.path.join(scratch, 'abi')
            with open(source, 'w') as handle:
                handle.write(ABI_PROBE)
            subprocess.run([compiler, '-o', binary, source], check=True)
            lines = subprocess.run([binary], check=True, capture_output=True,
                                   text=True).stdout.split('\n')
        numbers, layout, values = ([int(x) for x in line.split()] for line in lines[:3])
        self.assertEqual(numbers, [keys.SET_POLICY, keys.GET_POLICY_EX, keys.ADD_KEY,
                                   keys.REMOVE_KEY_ALL_USERS, keys.GET_KEY_STATUS])
        self.assertEqual(layout, [40, 8, 80, 40, 40, 128, 64, 24, 8])
        self.assertEqual(values, [keys.KEY_SPEC_TYPE_IDENTIFIER, keys.KEY_STATUS_ABSENT,
                                  keys.KEY_STATUS_PRESENT, keys.REMOVAL_FILES_BUSY,
                                  keys.POLICY_V2, keys.MODE_AES_256_XTS,
                                  keys.MODE_AES_256_CTS, keys.FLAGS_PAD_32])

    def test_add_key_zeroes_the_buffer_and_returns_the_identifier(self):
        seen = []

        def fake_ioctl(path, request, buffer, action):
            self.assertEqual(request, keys.ADD_KEY)
            self.assertEqual(struct.unpack_from('=II', buffer, 40), (64, 0))
            self.assertEqual(bytes(buffer[80:]), key)
            buffer[8:24] = bytes.fromhex(self.IDENTIFIER)
            seen.append(buffer)

        key = os.urandom(keys.MASTER_KEY_BYTES)
        with mock.patch.object(keys, 'filesystem_ioctl', fake_ioctl):
            self.assertEqual(keys.add_key('/', key), self.IDENTIFIER)
        self.assertEqual(bytes(seen[0]), bytes(80 + 64))

    def test_add_key_zeroes_the_buffer_on_failure(self):
        seen = []

        def refuse(path, request, buffer, action):
            seen.append(buffer)
            keys.fail('refused')

        with mock.patch.object(keys, 'filesystem_ioctl', refuse):
            with self.assertRaises(keys.KeyError_):
                keys.add_key('/', os.urandom(keys.MASTER_KEY_BYTES))
        self.assertEqual(bytes(seen[0]), bytes(80 + 64))

    def test_wrong_key_length_is_refused(self):
        with self.assertRaises(keys.KeyError_):
            keys.add_key('/', bytes(32))

    def test_remove_refuses_busy_files(self):
        def busy(path, request, buffer, action):
            self.assertEqual(request, keys.REMOVE_KEY_ALL_USERS)
            struct.pack_into('=I', buffer, 40, keys.REMOVAL_FILES_BUSY)

        with mock.patch.object(keys, 'filesystem_ioctl', busy):
            with self.assertRaises(keys.KeyError_):
                keys.remove_key(self.IDENTIFIER, '/')

    def test_key_status_reads_the_status_field(self):
        def present(path, request, buffer, action):
            self.assertEqual(request, keys.GET_KEY_STATUS)
            self.assertEqual(len(buffer), 128)
            struct.pack_into('=I', buffer, 64, keys.KEY_STATUS_PRESENT)

        with mock.patch.object(keys, 'filesystem_ioctl', present):
            self.assertTrue(keys.key_present(self.IDENTIFIER, '/'))


class TestOnlyOverrides(unittest.TestCase):
    DEFAULT = '/etc/haven/persona-keys'

    def test_override_needs_the_test_flag(self):
        override = {'HAVEN_PERSONA_KEYS': '/tmp/elsewhere'}
        for flag in (None, '', '0', 'true', 'yes'):
            environ = dict(override)
            if flag is not None:
                environ[keys.TEST_FLAG] = flag
            with self.subTest(flag=flag):
                self.assertEqual(
                    keys.host_path('HAVEN_PERSONA_KEYS', self.DEFAULT, environ), self.DEFAULT)
        environ = dict(override, **{keys.TEST_FLAG: '1'})
        self.assertEqual(
            keys.host_path('HAVEN_PERSONA_KEYS', self.DEFAULT, environ), '/tmp/elsewhere')
        self.assertEqual(
            keys.host_path('HAVEN_PERSONA_KEYS', self.DEFAULT, {keys.TEST_FLAG: '1'}),
            self.DEFAULT)

    def test_store_ignores_the_environment_without_the_flag(self):
        code = ('import importlib.util, sys; '
                's = importlib.util.spec_from_file_location("k", sys.argv[1]); '
                'm = importlib.util.module_from_spec(s); s.loader.exec_module(m); '
                'print(m.STORE)')
        path = os.path.join(HERE, 'persona-keys.py')
        environ = {k: v for k, v in os.environ.items() if k != keys.TEST_FLAG}
        environ['HAVEN_PERSONA_KEYS'] = '/tmp/elsewhere'
        result = subprocess.run([sys.executable, '-IB', '-c', code, path], env=environ,
                                capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.strip(), self.DEFAULT)


class Store(unittest.TestCase):
    def test_missing_store_has_no_keys(self):
        old = keys.STORE
        keys.STORE = '/nonexistent/haven-persona-keys'
        try:
            self.assertIsNone(keys.read_key_file('alpha'))
        finally:
            keys.STORE = old

    def test_store_not_owned_by_root_is_refused(self):
        if os.geteuid() == 0:
            self.skipTest('ownership refusal needs a non-root owner')
        old = keys.STORE
        keys.STORE = os.path.dirname(HERE)
        try:
            with self.assertRaises(keys.KeyError_):
                keys.read_key_file('alpha')
        finally:
            keys.STORE = old


class UnprivilegedCaller(unittest.TestCase):
    """Backup capture runs status as the haven-backup account (#509)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.data = os.path.join(self.tmp, 'alpha_data')
        os.mkdir(self.data, 0o700)
        self.old_store = keys.STORE
        keys.STORE = os.path.join(self.tmp, 'no-store')

    def tearDown(self):
        keys.STORE = self.old_store
        shutil.rmtree(self.tmp)

    def test_status_runs_without_root(self):
        out = io.StringIO()
        with mock.patch.object(keys.os, 'geteuid', return_value=1000), \
                mock.patch.object(keys, 'get_policy', return_value=None), \
                contextlib.redirect_stdout(out):
            self.assertEqual(keys.main(['status', 'alpha', self.data]), 0)
        self.assertEqual(out.getvalue(), 'unencrypted\n')

    def test_every_other_command_still_needs_root(self):
        calls = [['create', 'alpha', self.data], ['unlock', self.tmp], ['device'],
                 ['discard', 'alpha', self.data], ['archive', 'alpha', 'alpha-20201220T101010Z'],
                 ['restore', 'alpha', 'alpha-20201220T101010Z'], ['erase', 'alpha', self.data],
                 ['erase-archive', 'alpha-20201220T101010Z', self.data], [], ['bogus'],
                 ['staging-create', self.data, self.tmp], ['staging-destroy', self.data, self.tmp]]
        for argv in calls:
            with self.subTest(argv=argv), \
                    mock.patch.object(keys.os, 'geteuid', return_value=1000), \
                    self.assertRaisesRegex(keys.KeyError_, 'Run as root'):
                keys.main(argv)
        self.assertEqual(keys.UNPRIVILEGED, {'status', 'staging-status'})


class CryptoErase(unittest.TestCase):
    """erase and erase-archive (ADR-0011 Delete). Ownership checks need root, so
    the full-flow tests skip without it; the root fixture is in
    test-persona-encryption.sh."""
    MARKER = b'persona-file-content-marker'

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.tmp = os.path.realpath(self.tmp)
        self.old_store = keys.STORE
        keys.STORE = os.path.join(self.tmp, 'store')
        os.mkdir(keys.STORE, 0o700)
        self.addCleanup(setattr, keys, 'STORE', self.old_store)
        self.data = os.path.join(self.tmp, 'alpha_data')

    def run_erase(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = keys.erase(*args)
            except keys.KeyError_ as error:
                return 'refused', out.getvalue(), str(error)
        return code, out.getvalue(), err.getvalue()

    def test_bad_names_are_refused(self):
        for name in ('', 'Alpha', '../alpha', 'a/b', 'hermes', 'backup', 'a' * 27):
            with self.subTest(name=name):
                self.assertEqual(self.run_erase(name, os.path.join(self.tmp, f'{name}_data'))[0], 'refused')
        for name in ('alpha', 'alpha-2020', 'alpha-20201220T101010', '../alpha-20201220T101010Z',
                     'hermes-20201220T101010Z', 'ALPHA-20201220T101010Z', 'alpha-20201220T101010Z/'):
            with self.subTest(archive=name), self.assertRaises(keys.KeyError_):
                keys.erase_archive(name, os.path.join(self.tmp, name, 'alpha_data'))

    def test_wrong_directory_names_are_refused(self):
        for path in ('alpha_data', self.tmp + '/beta_data', self.tmp + '/alpha_data/',
                     self.tmp + '/x/../alpha_data'):
            with self.subTest(path=path):
                self.assertEqual(self.run_erase('alpha', path)[0], 'refused')
        name = 'alpha-20201220T101010Z'
        with self.assertRaises(keys.KeyError_):
            keys.erase_archive(name, os.path.join(self.tmp, 'other', 'alpha_data'))

    def test_symlink_in_the_path_is_refused_and_not_followed(self):
        real = os.path.join(self.tmp, 'real')
        os.mkdir(real)
        victim = os.path.join(real, 'alpha_data')
        os.mkdir(victim)
        link = os.path.join(self.tmp, 'link')
        os.symlink(real, link)
        self.assertEqual(self.run_erase('alpha', os.path.join(link, 'alpha_data'))[0], 'refused')
        self.assertTrue(os.path.isdir(victim))
        os.symlink(real, self.data)
        with mock.patch.object(keys, 'get_policy', side_effect=AssertionError('followed')):
            self.assertEqual(self.run_erase('alpha', self.data)[0], 'refused')
        self.assertTrue(os.path.isdir(victim))

    def test_unfinished_archive_is_refused(self):
        name = 'alpha-20201220T101010Z'
        archive = os.path.join(self.tmp, name)
        os.mkdir(archive)
        open(os.path.join(archive, '.archiving'), 'w').close()
        with self.assertRaises(keys.KeyError_):
            keys.erase_archive(name, os.path.join(archive, 'alpha_data'))

    def test_remove_tree_does_not_follow_symlinks(self):
        outside = os.path.join(self.tmp, 'outside')
        os.mkdir(outside)
        open(os.path.join(outside, 'keep'), 'w').close()
        tree = os.path.join(self.tmp, 'tree')
        os.makedirs(os.path.join(tree, 'a', 'b'))
        open(os.path.join(tree, 'a', 'b', 'f'), 'w').close()
        os.symlink(outside, os.path.join(tree, 'a', 'link'))
        os.symlink('/etc/passwd', os.path.join(tree, 'file-link'))
        fd = os.open(self.tmp, os.O_RDONLY | os.O_DIRECTORY)
        try:
            keys.remove_tree(fd, 'tree', os.fstat(fd).st_dev)
            self.assertFalse(os.path.lexists(tree))
            os.symlink(outside, os.path.join(self.tmp, 'toplink'))
            with self.assertRaises(keys.KeyError_):
                keys.remove_tree(fd, 'toplink', os.fstat(fd).st_dev)
        finally:
            os.close(fd)
        self.assertTrue(os.path.exists(os.path.join(outside, 'keep')))

    def test_remove_tree_stops_at_another_device(self):
        os.mkdir(self.data)
        fd = os.open(self.tmp, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.assertRaises(keys.KeyError_):
                keys.remove_tree(fd, 'alpha_data', os.fstat(fd).st_dev + 1)
        finally:
            os.close(fd)
        self.assertTrue(os.path.isdir(self.data))

    # Full flows. They need root because the key store and directory must be root-owned.
    def make_persona(self, present=True, record=True):
        if os.geteuid() != 0:
            self.skipTest('ownership checks need root; see test-persona-encryption.sh')
        os.mkdir(self.data, 0o700)
        with open(os.path.join(self.data, 'ct'), 'wb') as handle:
            handle.write(self.MARKER)
        if record:
            kek = keys.wrapping_key(DEVICE)
            blob = keys.wrap(kek, 'alpha', IDENTIFIER, os.urandom(64))
            with open(keys.key_path('alpha'), 'wb') as handle:
                handle.write(blob)
            os.chmod(keys.key_path('alpha'), 0o600)
        state = {'status': keys.KEY_STATUS_PRESENT if present else keys.KEY_STATUS_ABSENT,
                 'removed': 0, 'trimmed': 0}

        def status(identifier, mount):
            return state['status']

        def remove(identifier, mount):
            state['removed'] += 1
            state['status'] = keys.KEY_STATUS_ABSENT

        patches = [mock.patch.object(keys, 'get_policy', lambda path: IDENTIFIER),
                   mock.patch.object(keys, 'key_status', status),
                   mock.patch.object(keys, 'remove_key', remove),
                   mock.patch.object(keys, 'mount_root', lambda path: self.tmp),
                   mock.patch.object(keys, 'trim', lambda mount: state.__setitem__('trimmed', 1) or True)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        return state

    def test_erase_removes_key_file_and_tree_and_prints_no_key(self):
        state = self.make_persona()
        code, out, err = self.run_erase('alpha', self.data)
        self.assertEqual(code, 0)
        self.assertEqual((state['removed'], state['trimmed']), (1, 1))
        self.assertFalse(os.path.lexists(self.data))
        self.assertFalse(os.path.lexists(keys.key_path('alpha')))
        self.assertEqual(out.strip(), 'persona=alpha erased trimmed=yes')
        for text in (out, err):
            self.assertNotIn(self.MARKER.decode(), text)
            self.assertNotIn(IDENTIFIER, text)

    def test_locked_persona_is_erased_without_a_removal_call(self):
        state = self.make_persona(present=False)
        self.assertEqual(self.run_erase('alpha', self.data)[0], 0)
        self.assertEqual(state['removed'], 0)
        self.assertFalse(os.path.lexists(self.data))

    def test_erase_is_repeatable(self):
        self.make_persona()
        self.run_erase('alpha', self.data)
        code, out, _ = self.run_erase('alpha', self.data)
        self.assertEqual((code, out.strip()), (0, 'persona=alpha already-erased'))

    def test_resume_after_the_key_file_was_deleted(self):
        self.make_persona(present=False, record=False)
        self.assertEqual(self.run_erase('alpha', self.data)[0], 0)
        self.assertFalse(os.path.lexists(self.data))

    def test_busy_key_deletes_nothing(self):
        state = self.make_persona()

        def busy(identifier, mount):
            keys.fail('The persona key is still in use. Stop its users and retry.')

        with mock.patch.object(keys, 'remove_key', busy):
            code, _, err = self.run_erase('alpha', self.data)
        self.assertEqual(code, 'refused')
        self.assertTrue(os.path.exists(os.path.join(self.data, 'ct')))
        self.assertTrue(os.path.exists(keys.key_path('alpha')))
        self.assertEqual(state['trimmed'], 0)

    def test_key_not_absent_after_removal_deletes_nothing(self):
        self.make_persona()
        with mock.patch.object(keys, 'remove_key', lambda identifier, mount: None):
            code, _, _ = self.run_erase('alpha', self.data)
        self.assertEqual(code, 'refused')
        self.assertTrue(os.path.exists(keys.key_path('alpha')))
        self.assertTrue(os.path.isdir(self.data))

    def test_unencrypted_persona_is_left_alone(self):
        self.make_persona(record=False)
        with mock.patch.object(keys, 'get_policy', lambda path: None):
            code, out, _ = self.run_erase('alpha', self.data)
        self.assertEqual((code, out.strip()), (4, 'persona=alpha unencrypted'))
        self.assertTrue(os.path.exists(os.path.join(self.data, 'ct')))

    def test_policy_mismatch_deletes_nothing(self):
        self.make_persona()
        with mock.patch.object(keys, 'get_policy', lambda path: 'f' * 32):
            self.assertEqual(self.run_erase('alpha', self.data)[0], 'refused')
        self.assertTrue(os.path.exists(keys.key_path('alpha')))

    def test_tree_failure_reports_what_is_left(self):
        self.make_persona()
        with mock.patch.object(keys, 'remove_tree', side_effect=OSError(5, 'io')):
            code, _, err = self.run_erase('alpha', self.data)
        self.assertEqual(code, 'refused')
        self.assertIn('Left:', err)
        self.assertFalse(os.path.lexists(keys.key_path('alpha')))
        self.assertTrue(os.path.isdir(self.data))

    def test_archive_uses_the_archived_key(self):
        state = self.make_persona(record=False)
        name = 'alpha-20201220T101010Z'
        archive = os.path.join(self.tmp, name)
        os.mkdir(archive, 0o700)
        os.rename(self.data, os.path.join(archive, 'alpha_data'))
        os.mkdir(os.path.join(keys.STORE, 'archived'), 0o700)
        record = keys.wrap(keys.wrapping_key(DEVICE), 'alpha', IDENTIFIER, os.urandom(64))
        target = os.path.join(keys.STORE, 'archived', f'{name}.key')
        with open(target, 'wb') as handle:
            handle.write(record)
        os.chmod(target, 0o600)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(keys.erase_archive(name, os.path.join(archive, 'alpha_data')), 0)
        self.assertFalse(os.path.lexists(target))
        self.assertFalse(os.path.lexists(os.path.join(archive, 'alpha_data')))
        self.assertTrue(os.path.isdir(archive))
        self.assertEqual(state['removed'], 1)


class FakeKernel:
    """Stands in for the fscrypt ioctls so the staging logic runs without root."""

    def __init__(self):
        self.present = {}      # key identifier -> removal calls still reporting busy
        self.policies = {}     # directory inode -> key identifier
        self.removals = []
        self.busy = 0          # removals that report FILES_BUSY before one succeeds
        self.fail_at = None
        self.key_object = None

    def maybe_fail(self, step):
        if self.fail_at == step:
            raise keys.KeyError_(f'injected failure at {step}')

    def add_key(self, target, key):
        self.maybe_fail('add')
        self.key_object = key
        identifier = __import__('hashlib').sha256(bytes(key)).hexdigest()[:32]
        self.present[identifier] = 'present'
        return identifier

    def set_policy(self, target, identifier):
        self.maybe_fail('policy')
        self.policies[os.fstat(target).st_ino] = identifier

    def policy_of_fd(self, fd):
        return self.policies.get(os.fstat(fd).st_ino)

    def key_status(self, identifier, target):
        return {'present': keys.KEY_STATUS_PRESENT, 'busy': 3}.get(
            self.present.get(identifier), keys.KEY_STATUS_ABSENT)

    def key_present(self, identifier, target):
        self.maybe_fail('present')
        return self.key_status(identifier, target) == keys.KEY_STATUS_PRESENT

    def remove_key(self, identifier, target, allow_busy=False):
        self.removals.append(identifier)
        if self.busy > 0:
            self.busy -= 1
            self.present[identifier] = 'busy'
            return True
        self.present.pop(identifier, None)
        return False


class ServiceKeys(unittest.TestCase):
    """service-create, -unlock and -status (#629) against a fake kernel."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.data = os.path.join(self.tmp, 'matrix-server')
        os.mkdir(self.data, 0o700)
        self.store = os.path.join(self.tmp, 'service-keys')
        self.personas = os.path.join(self.tmp, 'persona-keys')
        self.record = os.path.join(self.store, 'matrix.key')
        self.kernel = FakeKernel()
        self.device = DEVICE
        for name, value in [('SERVICE_STORE', self.store), ('STORE', self.personas),
                            ('mount_root', lambda path: path),
                            ('read_device_key', lambda: self.device)] + [
                (n, getattr(self.kernel, n)) for n in
                ('add_key', 'set_policy', 'policy_of_fd', 'key_present', 'remove_key')]:
            patch = mock.patch.object(keys, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        # The kernel takes a descriptor or a path for set_policy; the fake wants a descriptor.
        def set_policy(path, identifier):
            fd = os.open(path, os.O_RDONLY)
            try:
                self.kernel.set_policy(fd, identifier)
            finally:
                os.close(fd)
        patch = mock.patch.object(keys, 'set_policy', set_policy)
        patch.start()
        self.addCleanup(patch.stop)
        self.output = io.StringIO()
        redirect = contextlib.redirect_stdout(self.output)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def call(self, command, name='matrix', path=None):
        return command(name, path or self.data)

    def refused(self, message, command, **where):
        with self.assertRaisesRegex(keys.KeyError_, message):
            self.call(command, **where)

    def state(self):
        self.output.seek(0)
        self.output.truncate()
        code = self.call(keys.service_status)
        return self.output.getvalue().strip(), code

    def stored(self):
        with open(self.record, 'rb') as handle:
            return handle.read()

    def reboot(self):
        self.kernel.present.clear()

    def test_create_stores_a_wrapped_key_privately(self):
        self.assertEqual(self.state(), ('absent', 0))
        self.call(keys.service_create)
        self.assertEqual(stat.S_IMODE(os.stat(self.store).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.record).st_mode), 0o600)
        self.assertEqual(os.listdir(self.store), ['matrix.key'])
        record = self.stored()
        self.assertTrue(record.startswith(b'haven-service-key v1 '))
        kek = keys.wrapping_key(DEVICE, keys.SERVICE_WRAP_INFO)
        identifier, key = keys.service_unwrap(kek, 'matrix', record)
        self.assertEqual(self.kernel.policies[os.stat(self.data).st_ino], identifier)
        self.assertEqual(self.state(), ('encrypted', 0))
        for secret in (key.hex(), identifier, record.decode().split()[-1]):
            self.assertNotIn(secret, self.output.getvalue())
        self.assertFalse(os.path.exists(self.personas))

    def test_persona_and_service_records_cannot_be_swapped(self):
        persona_kek = keys.wrapping_key(DEVICE)
        service_kek = keys.wrapping_key(DEVICE, keys.SERVICE_WRAP_INFO)
        self.assertNotEqual(persona_kek, service_kek)
        key = os.urandom(keys.MASTER_KEY_BYTES)
        persona = keys.wrap(persona_kek, 'matrix', IDENTIFIER, key)
        service = keys.service_wrap(service_kek, 'matrix', IDENTIFIER, key)
        for data in (persona, persona.replace(b'persona', b'service')):
            with self.assertRaises(keys.KeyError_):
                keys.service_unwrap(service_kek, 'matrix', data)
        for data in (service, service.replace(b'service', b'persona')):
            with self.assertRaises(keys.KeyError_):
                keys.unwrap(persona_kek, 'matrix', data)
        # The associated data alone separates them, even under one wrapping key.
        with self.assertRaises(keys.KeyError_):
            keys.service_unwrap(persona_kek, 'matrix', persona.replace(b'persona', b'service'))

    def test_persona_named_matrix_is_separate(self):
        self.assertNotIn('matrix', keys.RESERVED)
        keys.check_name('matrix')
        self.call(keys.service_create)
        self.assertNotEqual(keys.key_path('matrix'), self.record)
        self.assertIsNone(keys.read_key_file('matrix'))
        os.mkdir(self.personas, 0o700)
        self.assertEqual(os.listdir(self.personas), [])
        with mock.patch.object(keys, 'check_store', lambda create=False: True):
            self.assertEqual(keys.unlock(self.tmp), 0)   # persona boot unlock
        self.assertEqual(self.output.getvalue(), 'service=matrix encrypted\n')
        self.assertEqual(os.listdir(self.store), ['matrix.key'])

    def test_only_the_allowlisted_service(self):
        for name in ('alpha', '../matrix', 'matrix.key', ''):
            for command in (keys.service_create, keys.service_unlock, keys.service_status):
                with self.subTest(name=name), self.assertRaisesRegex(keys.KeyError_, 'Unknown service'):
                    command(name, self.data)
        self.assertFalse(os.path.exists(self.store))

    def test_create_refuses_unsafe_directories(self):
        link = os.path.join(self.tmp, 'link')
        os.symlink(self.data, link)
        self.refused('without symlinks', keys.service_create, path=link)
        self.refused('does not exist', keys.service_create, path=self.data + '-missing')
        readable = os.path.join(self.tmp, 'readable')
        os.mkdir(readable)
        os.chmod(readable, 0o644)
        self.refused('root:root 0700', keys.service_create, path=readable)
        with mock.patch.object(os, 'geteuid', lambda: os.getuid() + 1):
            self.refused('root:root 0700', keys.service_create)
        open(os.path.join(self.data, 'file'), 'w').close()
        self.refused('not empty', keys.service_create)
        self.kernel.policies[os.stat(self.data).st_ino] = IDENTIFIER
        self.refused('already encrypted', keys.service_create)
        self.assertFalse(os.path.exists(self.store))
        self.assertEqual(self.kernel.present, {})

    def test_create_never_replaces_a_key(self):
        self.call(keys.service_create)
        record = self.stored()
        self.refused('already encrypted', keys.service_create)
        # A replaced, empty directory gets the same key, never a new one.
        os.rename(self.data, self.data + '-moved')
        os.mkdir(self.data, 0o700)
        self.kernel.policies.clear()
        self.device = OTHER_DEVICE
        self.refused('could not be unwrapped', keys.service_create)
        with open(self.record, 'wb') as handle:
            handle.write(b'junk')
        self.device = DEVICE
        self.refused('Invalid service key file', keys.service_create)
        self.assertEqual(self.stored(), b'junk')
        with self.assertRaises(FileExistsError):
            keys.write_service_record('matrix', record)
        self.assertEqual(self.stored(), b'junk')

    def test_interrupted_create_finishes_with_the_same_key(self):
        for step in ('policy', 'present'):
            with self.subTest(step=step):
                self.kernel.fail_at = step
                self.refused('injected', keys.service_create)
                record = self.stored()
                self.assertEqual(self.kernel.present, {})
                self.kernel.fail_at = None
                if step == 'policy':
                    self.assertEqual(self.state(), ('incomplete', 4))
                    self.refused('not encrypted', keys.service_unlock)
                    self.call(keys.service_create)
                    self.assertEqual(self.state(), ('encrypted', 0))
                else:   # The policy was set: locked until unlock adds the key.
                    self.assertEqual(self.state(), ('locked', 3))
                    self.call(keys.service_unlock)
                self.assertEqual(self.stored(), record)
                os.unlink(self.record)
                self.kernel.policies.clear()
                self.reboot()

    def test_crash_while_publishing_the_record_is_recoverable(self):
        self.kernel.fail_at = 'policy'
        self.refused('injected', keys.service_create)
        self.kernel.fail_at = None
        record = self.stored()
        os.link(self.record, os.path.join(self.store, '.matrix.key.new'))
        self.call(keys.service_create)
        self.assertEqual(os.listdir(self.store), ['matrix.key'])
        self.assertEqual(self.stored(), record)

    def test_unlock_is_idempotent_and_refusals_are_distinct(self):
        self.refused('key is missing', keys.service_unlock)
        self.call(keys.service_create)
        self.reboot()
        self.assertEqual(self.state(), ('locked', 3))
        self.device = OTHER_DEVICE
        self.refused('could not be unwrapped with this device key', keys.service_unlock)
        self.assertEqual(self.kernel.present, {})
        self.device = DEVICE
        self.call(keys.service_unlock)
        self.call(keys.service_unlock)
        self.assertEqual(self.state(), ('encrypted', 0))
        inode = os.stat(self.data).st_ino
        self.reboot()
        self.kernel.policies[inode] = 'f' * 32
        self.refused('does not match', keys.service_unlock)
        self.assertEqual(self.state(), ('mismatch', 4))
        del self.kernel.policies[inode]
        self.refused('not encrypted', keys.service_unlock)
        self.assertEqual(self.state(), ('incomplete', 4))
        open(os.path.join(self.data, 'plain'), 'w').close()
        self.assertEqual(self.state(), ('unencrypted', 4))
        self.assertEqual(self.kernel.present, {})

    def test_status_reports_damage_without_the_device_key(self):
        self.call(keys.service_create)
        with mock.patch.object(keys, 'read_device_key', side_effect=AssertionError):
            self.assertEqual(self.state(), ('encrypted', 0))
            os.chmod(self.record, 0o640)
            self.assertEqual(self.state(), ('unverified', 4))
            self.refused('Unsafe service key file', keys.service_unlock)
            os.unlink(self.record)
            self.assertEqual(self.state(), ('missing-key', 4))
            os.rmdir(self.data)
            self.assertEqual(self.state(), ('absent', 0))

    def test_store_default_and_commands_need_root(self):
        with mock.patch.dict(os.environ, {'HAVEN_SERVICE_KEYS': '/tmp/x'}, clear=True):
            self.assertEqual(keys.host_path('HAVEN_SERVICE_KEYS', '/etc/haven/service-keys'),
                             '/etc/haven/service-keys')
        with mock.patch.object(os, 'geteuid', lambda: 1000):
            for command in ('service-create', 'service-unlock', 'service-status'):
                with self.assertRaisesRegex(keys.KeyError_, 'Run as root'):
                    keys.main([command, 'matrix', self.data])


class BackupStaging(unittest.TestCase):
    """staging-create, -status and -destroy (#561) against a fake kernel."""

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.work = os.path.join(self.tmp, 'work')
        self.control = os.path.join(self.tmp, 'control')
        os.mkdir(self.work, 0o700)
        os.mkdir(self.control, 0o750)
        self.staging = os.path.join(self.work, '.backup-staging')
        self.record = os.path.join(self.control, 'staging')
        self.outside = os.path.join(self.tmp, 'outside')
        os.mkdir(self.outside)
        with open(os.path.join(self.outside, 'keep'), 'w') as handle:
            handle.write('precious')
        self.kernel = FakeKernel()
        env = mock.patch.dict(os.environ, {keys.TEST_FLAG: '1'})
        env.start()
        self.addCleanup(env.stop)
        for name in ('add_key', 'set_policy', 'policy_of_fd', 'key_status', 'key_present', 'remove_key'):
            patch = mock.patch.object(keys, name, getattr(self.kernel, name))
            patch.start()
            self.addCleanup(patch.stop)
        # A removed directory loses its policy; a new one may reuse its inode number.
        real_remove_tree = keys.remove_tree

        def remove_tree(*args):
            try:
                return real_remove_tree(*args)
            finally:
                self.kernel.policies.clear()

        patch = mock.patch.object(keys, 'remove_tree', remove_tree)
        patch.start()
        self.addCleanup(patch.stop)
        for patch in (mock.patch.object(keys, 'backup_account', lambda: (os.getuid(), os.getgid())),
                      mock.patch.object(keys.os, 'fchown', lambda *a: None)):
            patch.start()
            self.addCleanup(patch.stop)

    def create(self):
        self.kernel.policies.clear()   # the directory is new, whatever inode it gets
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            keys.staging_create(self.staging, self.record)
        return out.getvalue()

    def recorded_text(self):
        with open(self.record) as handle:
            return handle.read()

    def recorded_id(self):
        return self.recorded_text().split()[2]

    def destroy(self, *args, **kwargs):
        with contextlib.redirect_stdout(io.StringIO()):
            return keys.staging_destroy(self.staging, self.record, *args, **kwargs)

    def state(self):
        return keys.staging_state(self.staging, self.record)

    def tree(self, *names):
        os.makedirs(os.path.join(self.staging, *names[:-1]), exist_ok=True)
        with open(os.path.join(self.staging, *names), 'w') as handle:
            handle.write('plaintext')

    def assert_nothing_left(self):
        self.assertFalse(os.path.lexists(self.staging))
        self.assertFalse(os.path.lexists(self.record))
        self.assertFalse(os.path.lexists(os.path.join(self.control, '.staging.new')))
        self.assertEqual(self.kernel.present, {})

    def test_create_makes_an_encrypted_directory_and_records_only_the_identifier(self):
        out = self.create()
        self.assertEqual(out, 'staging=encrypted\n')
        info = os.lstat(self.staging)
        self.assertEqual((stat.S_IMODE(info.st_mode), os.listdir(self.staging)), (0o700, []))
        identifier = self.kernel.policies[info.st_ino]
        self.assertEqual(self.recorded_text(), f'haven-backup-staging v1 {identifier}\n')
        self.assertEqual(stat.S_IMODE(os.lstat(self.record).st_mode), 0o640)
        self.assertEqual(self.state(), 'encrypted')
        # The key bytes were wiped after use and appear nowhere on disk or in the output.
        key_object = self.kernel.key_object
        self.assertEqual(bytes(key_object), bytes(len(key_object)))
        self.assertNotIn(identifier, out)

    def test_each_run_gets_a_new_key(self):
        self.create()
        first = self.recorded_text()
        self.destroy()
        self.create()
        self.assertNotEqual(self.recorded_text(), first)

    def test_failed_create_undoes_every_step(self):
        for step in ('add', 'policy', 'present'):
            with self.subTest(step=step):
                self.kernel.fail_at = step
                with self.assertRaises(keys.KeyError_), contextlib.redirect_stdout(io.StringIO()):
                    keys.staging_create(self.staging, self.record)
                self.assert_nothing_left()
        # A failed policy verification and a failed record write are undone too.
        self.kernel.fail_at = None
        with mock.patch.object(keys, 'policy_of_fd', lambda fd: None), \
                self.assertRaises(keys.KeyError_):
            keys.staging_create(self.staging, self.record)
        self.assert_nothing_left()
        with mock.patch.object(keys, 'publish_staging_record',
                               side_effect=keys.KeyError_('record')), \
                self.assertRaises(keys.KeyError_):
            keys.staging_create(self.staging, self.record)
        self.assert_nothing_left()
        self.assertTrue(self.kernel.removals)

    def test_a_symlink_already_at_the_staging_path_is_refused_and_not_followed(self):
        os.symlink(self.outside, self.staging)
        with self.assertRaises(keys.KeyError_):
            keys.staging_create(self.staging, self.record)
        self.assertEqual(os.readlink(self.staging), self.outside)
        self.assertEqual(os.listdir(self.outside), ['keep'])
        self.assertEqual(self.kernel.present, {})

    def test_a_path_swapped_for_a_symlink_during_create_is_not_followed(self):
        real_mkdir = os.mkdir

        def swap(path, mode=0o777, *, dir_fd=None):
            real_mkdir(path, mode, dir_fd=dir_fd)
            os.rmdir(path, dir_fd=dir_fd)
            os.symlink(self.outside, path, dir_fd=dir_fd)

        with mock.patch.object(keys.os, 'mkdir', swap), self.assertRaises(keys.KeyError_):
            keys.staging_create(self.staging, self.record)
        self.assertEqual(os.listdir(self.outside), ['keep'])
        self.assertEqual(self.kernel.present, {})
        self.assertFalse(os.path.lexists(self.record))

    def test_an_unsafe_path_is_refused(self):
        os.symlink(self.work, os.path.join(self.tmp, 'link'))
        for path in ('.backup-staging', os.path.join(self.work, 'other'),
                     os.path.join(self.tmp, 'link', '.backup-staging'),
                     os.path.join(self.work, '..', 'work', '.backup-staging')):
            with self.subTest(path=path), self.assertRaises(keys.KeyError_):
                keys.staging_create(path, self.record)
        self.assertEqual(os.listdir(self.work), [])

    def test_validation_and_staging_never_take_each_others_key(self):
        scratch = os.path.join(self.work, '.validation')
        scratch_record = os.path.join(self.control, 'validation')
        self.create()
        self.kernel.policies.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            keys.staging_create(scratch, scratch_record)
        with open(scratch_record) as handle:
            self.assertTrue(handle.read().startswith('haven-backup-validation v1 '))
        for path, record in ((scratch, self.record), (self.staging, scratch_record)):
            with self.subTest(path=path), self.assertRaises(keys.KeyError_):
                keys.staging_destroy(path, record)
        self.assertEqual(len(self.kernel.present), 2)
        with contextlib.redirect_stdout(io.StringIO()):
            keys.staging_destroy(scratch, scratch_record)
        self.assertFalse(os.path.lexists(scratch))
        self.assertTrue(os.path.isdir(self.staging))
        self.assertEqual(list(self.kernel.present), [self.recorded_id()])

    def test_status_words(self):
        self.assertEqual(self.state(), 'absent')
        os.mkdir(self.staging, 0o700)
        self.assertEqual(self.state(), 'unencrypted')
        os.rmdir(self.staging)
        self.create()
        self.assertEqual(self.state(), 'encrypted')
        identifier = self.recorded_id()
        # The policy does not match the record: someone else's key, not ours.
        with open(self.record, 'w') as handle:
            handle.write(f'haven-backup-staging v1 {"f" * 32}\n')
        self.assertEqual(self.state(), 'unverified')
        os.unlink(self.record)
        self.assertEqual(self.state(), 'unverified')
        with open(self.record, 'w') as handle:
            handle.write(f'haven-backup-staging v1 {identifier}\n')
        os.chmod(self.record, 0o640)
        self.assertEqual(self.state(), 'encrypted')
        # Key gone (reboot, remount): locked, never "encrypted".
        self.kernel.present.clear()
        self.assertEqual(self.state(), 'locked')

    def test_status_refuses_a_symlinked_or_foreign_path(self):
        os.symlink(self.outside, self.staging)
        self.assertEqual(self.state(), 'unverified')
        os.unlink(self.staging)
        os.mkdir(self.staging, 0o700)
        with mock.patch.object(keys.os, 'geteuid', return_value=os.geteuid() + 1):
            self.assertEqual(self.state(), 'unverified')

    def test_status_command_exit_codes(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(keys.staging_status(self.staging, self.record), 0)
            os.mkdir(self.staging, 0o700)
            self.kernel.policies[os.lstat(self.staging).st_ino] = 'a' * 32
            self.assertEqual(keys.staging_status(self.staging, self.record), 3)
        self.assertEqual(out.getvalue(), 'absent\nlocked\n')

    def test_destroy_removes_the_recorded_key_and_the_tree(self):
        self.create()
        identifier = self.recorded_id()
        self.tree('files', 'personas', 'alpha', 'secret')
        os.symlink(self.outside, os.path.join(self.staging, 'files', 'link'))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            keys.staging_destroy(self.staging, self.record)
        self.assertEqual(out.getvalue(), 'staging=destroyed\n')
        self.assertEqual(self.kernel.removals, [identifier])
        self.assert_nothing_left()
        self.assertEqual(os.listdir(self.outside), ['keep'])

    def test_destroy_never_takes_a_key_from_the_directory(self):
        self.create()
        recorded = self.recorded_id()
        other = 'e' * 32
        self.kernel.present[other] = 'present'
        # The directory now claims another key (swapped by the capture account).
        self.kernel.policies[os.lstat(self.staging).st_ino] = other
        self.destroy()
        self.assertEqual(self.kernel.removals, [recorded])
        self.assertEqual(self.kernel.present, {other: 'present'})

    def test_destroy_without_a_record_deletes_the_tree_and_removes_no_key(self):
        os.mkdir(self.staging, 0o700)
        self.tree('leftover')
        self.kernel.present['d' * 32] = 'present'
        self.destroy()
        self.assertFalse(os.path.lexists(self.staging))
        self.assertEqual(self.kernel.removals, [])
        self.assertEqual(list(self.kernel.present), ['d' * 32])

    def test_destroy_is_repeatable_and_survives_a_missing_directory(self):
        self.destroy()
        self.create()
        os.rmdir(self.staging)
        self.destroy()
        self.destroy()
        self.assert_nothing_left()

    def test_destroy_after_a_failed_cleanup_removes_the_key_and_the_leftover_record(self):
        # #575: the cleanup unit failed before it ran, the upload unit had already
        # removed the directory, and the record and the loaded key were left.
        self.create()
        identifier = self.recorded_id()
        self.tree('files', 'secret')
        os.unlink(os.path.join(self.staging, 'files', 'secret'))
        os.rmdir(os.path.join(self.staging, 'files'))
        os.rmdir(self.staging)
        self.assertEqual(list(self.kernel.present), [identifier])
        self.assertTrue(os.path.exists(self.record))
        self.destroy()
        self.assertEqual(self.kernel.removals, [identifier])
        self.assert_nothing_left()
        self.destroy()   # and once more: nothing to do, nothing fails
        self.assert_nothing_left()

    def test_destroy_removes_a_stale_record_whose_key_is_already_gone(self):
        self.create()
        self.kernel.present.clear()
        os.rmdir(self.staging)
        self.destroy()
        self.assertEqual(self.kernel.removals, [])
        self.assert_nothing_left()

    def test_destroy_of_a_symlink_unlinks_it_and_leaves_the_target(self):
        os.symlink(self.outside, self.staging)
        self.destroy()
        self.assertFalse(os.path.lexists(self.staging))
        self.assertEqual(os.listdir(self.outside), ['keep'])

    def test_busy_files_are_retried_after_the_delete(self):
        self.create()
        self.tree('busy')
        self.kernel.busy = 2
        sleeps = []
        self.destroy(sleep=sleeps.append)
        self.assert_nothing_left()
        self.assertEqual(len(self.kernel.removals), 3)
        self.assertEqual(sleeps, [1])

    def test_a_key_that_stays_busy_fails_and_keeps_the_record_for_the_next_run(self):
        self.create()
        self.kernel.busy = 99
        with self.assertRaisesRegex(keys.KeyError_, 'still in use'):
            self.destroy(sleep=lambda seconds: None)
        self.assertFalse(os.path.lexists(self.staging))
        self.assertTrue(os.path.exists(self.record))
        self.kernel.busy = 0
        self.destroy()
        self.assert_nothing_left()

    def test_a_tree_that_cannot_be_removed_still_drops_the_key(self):
        self.create()
        with mock.patch.object(keys, 'remove_tree', side_effect=keys.KeyError_('crosses a mount point')), \
                self.assertRaisesRegex(keys.KeyError_, 'not fully removed'):
            self.destroy()
        self.assertEqual(self.kernel.present, {})
        self.assertTrue(os.path.isdir(self.staging))

    def test_an_unsafe_or_malformed_record_touches_nothing(self):
        os.mkdir(self.staging, 0o700)
        self.tree('keepme')
        for content in (b'', b'haven-backup-staging v1 zz\n', b'x' * 5000):
            with self.subTest(content=content[:10]):
                with open(self.record, 'wb') as handle:
                    handle.write(content)
                with self.assertRaises(keys.KeyError_):
                    self.destroy()
                self.assertTrue(os.path.exists(os.path.join(self.staging, 'keepme')))
        os.unlink(self.record)
        os.symlink(os.path.join(self.outside, 'keep'), self.record)
        with self.assertRaises(keys.KeyError_):
            self.destroy()
        self.assertTrue(os.path.exists(os.path.join(self.staging, 'keepme')))

    def test_a_record_only_root_may_own_is_required_without_the_test_flag(self):
        self.create()
        with mock.patch.dict(os.environ, {keys.TEST_FLAG: ''}):
            if os.geteuid() != 0:
                self.assertEqual(self.state(), 'unverified')
                with self.assertRaisesRegex(keys.KeyError_, 'Unsafe'):
                    keys.read_staging_record(self.record)


if __name__ == '__main__':
    unittest.main()
