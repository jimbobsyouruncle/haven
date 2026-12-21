#!/usr/bin/env python3
"""Offline unit tests for the persona key wrapping in persona-keys.py (ADR-0011).

Needs python3-cryptography. Runs without root and touches no keyring.
"""
import contextlib
import importlib.util
import io
import os
import shutil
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
                 ['erase-archive', 'alpha-20201220T101010Z', self.data], [], ['bogus']]
        for argv in calls:
            with self.subTest(argv=argv), \
                    mock.patch.object(keys.os, 'geteuid', return_value=1000), \
                    self.assertRaisesRegex(keys.KeyError_, 'Run as root'):
                keys.main(argv)
        self.assertEqual(keys.UNPRIVILEGED, {'status'})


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


if __name__ == '__main__':
    unittest.main()
