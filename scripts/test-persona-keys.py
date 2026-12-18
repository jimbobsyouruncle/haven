#!/usr/bin/env python3
"""Offline unit tests for the persona key wrapping in persona-keys.py (ADR-0011).

Needs python3-cryptography. Runs without root and touches no keyring.
"""
import importlib.util
import os
import subprocess
import sys
import unittest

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
