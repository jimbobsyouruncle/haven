#!/usr/bin/env python3
"""Offline unit tests for the persona key wrapping in persona-keys.py (ADR-0011).

Needs python3-cryptography. Runs without root and touches no keyring.
"""
import importlib.util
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


if __name__ == '__main__':
    unittest.main()
