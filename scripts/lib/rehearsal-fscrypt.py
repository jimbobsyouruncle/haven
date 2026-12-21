#!/usr/bin/env python3
"""Synthetic fscrypt directory for the ADR-0013 rehearsal harness (root only).

Reuses the reviewed ioctl code of scripts/persona-keys.py but NEVER reads the
device key, the production key store or any
production persona: the master key is random, lives in a rehearsal-owned 0600
file and is destroyed with the rehearsal. Nothing is printed except fixed words.

  supported DIR            print yes or no (probes with a throwaway key)
  create DIR KEYFILE       encrypt the empty root:root 0700 DIR (new random key)
  status DIR KEYFILE       print unencrypted|encrypted|locked; exit 3 when locked
  lock DIR                 remove the key from the filesystem keyring
  unlock DIR KEYFILE       add the key back
  drop DIR                 lock if present, ignoring absence (teardown)
"""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile

spec = importlib.util.spec_from_file_location(
    "haven_persona_keys_for_rehearsal", Path(__file__).resolve().parent.parent / "persona-keys.py")
keys = importlib.util.module_from_spec(spec)
spec.loader.exec_module(keys)


def read_key(path):
    info = os.stat(path)
    if info.st_uid != os.getuid() or info.st_mode & 0o177:
        keys.fail("The rehearsal key file must be a root-only file.")
    data = Path(path).read_bytes()
    if len(data) != keys.MASTER_KEY_BYTES:
        keys.fail("Invalid rehearsal key length.")
    return data


def create(directory, keyfile):
    keys.require_root_directory(directory, empty=True)
    if keys.get_policy(directory) is not None:
        keys.fail("The directory is already encrypted.")
    key = os.urandom(keys.MASTER_KEY_BYTES)
    descriptor = os.open(keyfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(key)
    mount = keys.mount_root(directory)
    identifier = keys.add_key(mount, key)
    keys.set_policy(directory, identifier)
    if keys.get_policy(directory) != identifier or not keys.key_present(identifier, mount):
        keys.fail("The rehearsal encryption policy could not be verified.")
    print("encrypted")


def status(directory, keyfile):
    identifier = keys.get_policy(directory)
    if identifier is None:
        print("unencrypted")
        return 0
    if not Path(keyfile).is_file():
        keys.fail("The rehearsal key file is missing.")
    if not keys.key_present(identifier, keys.mount_root(directory)):
        print("locked")
        return 3
    print("encrypted")
    return 0


def lock(directory):
    identifier = keys.get_policy(directory)
    if identifier is None:
        keys.fail("The directory is not encrypted.")
    keys.remove_key(identifier, keys.mount_root(directory))
    print("locked")


def unlock(directory, keyfile):
    identifier = keys.get_policy(directory)
    if identifier is None:
        keys.fail("The directory is not encrypted.")
    if keys.add_key(keys.mount_root(directory), read_key(keyfile)) != identifier:
        keys.fail("The kernel reported a different key identifier.")
    print("encrypted")


def drop(directory):
    try:
        lock(directory)
    except (keys.KeyError_, OSError):
        pass


def supported(directory):
    """True when a throwaway directory beside DIR can take an fscrypt policy."""
    try:
        with tempfile.TemporaryDirectory(dir=directory, prefix=".fscrypt-probe.") as probe:
            os.chmod(probe, 0o700)
            mount = keys.mount_root(probe)
            identifier = keys.add_key(mount, os.urandom(keys.MASTER_KEY_BYTES))
            try:
                keys.set_policy(probe, identifier)
                ok = keys.get_policy(probe) == identifier
            finally:
                try:
                    keys.remove_key(identifier, mount)
                except keys.KeyError_:
                    pass
    except (keys.KeyError_, OSError):
        ok = False
    print("yes" if ok else "no")


def main(argv):
    if os.geteuid() != 0:
        keys.fail("Run as root.")
    os.umask(0o077)
    commands = {"supported": (supported, 1), "create": (create, 2), "status": (status, 2),
                "lock": (lock, 1), "unlock": (unlock, 2), "drop": (drop, 1)}
    if not argv or argv[0] not in commands or len(argv) - 1 != commands[argv[0]][1]:
        keys.fail("Usage: rehearsal-fscrypt.py {supported|lock|drop} DIR | {create|status|unlock} DIR KEYFILE")
    return commands[argv[0]][0](*argv[1:]) or 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except keys.KeyError_ as error:
        print(f"rehearsal-fscrypt: {error}", file=sys.stderr)
        sys.exit(1)
