#!/usr/bin/env python3
"""Manage per-persona fscrypt keys as root (ADR-0011).

Commands:
  service-create matrix DIR
                       Root only (#629, ADR-0015). Encrypt the empty, root:root 0700
                       DIR under a new key, wrapped with the device key and kept in
                       /etc/haven/service-keys, apart from persona keys and not in
                       backups. If interrupted after the key was stored, run it again:
                       it finishes the still empty DIR with that key. It never
                       replaces a key, and there is no delete command.
  service-unlock matrix DIR
                       Root only. Unwrap the key, check DIR's policy matches it and
                       add it to the keyring. Safe to repeat.
  service-status matrix DIR
                       Root only. Print one word: encrypted or absent (exit 0), locked
                       (3), or incomplete, unencrypted, missing-key, mismatch or
                       unverified (4). Never reads the device key.
  create PERSONA DIR   Generate, wrap and store a new key for PERSONA, add it to
                       the filesystem keyring and set a v2 policy on the empty,
                       root-owned DIR. Undone completely if any step fails.
  status PERSONA DIR   Print "unencrypted" or "encrypted". Exit 3 if DIR is
                       encrypted and its key is not present, 1 if the key file
                       and the directory policy disagree. The only command
                       that runs without root: the haven-backup capture account
                       reads the store and DIR through CAP_DAC_READ_SEARCH.
  unlock DATA_DIR      Unwrap and add the key of every stored persona whose
                       DATA_DIR/<persona>_data uses it. Used at boot.
  device               Print "programmed" if the Pi OTP device key is readable and
                       not all zero, else fail. The key is never printed.
  discard PERSONA DIR  Remove PERSONA's key from the keyring and delete its key
                       file. Used to roll back a failed provisioning.
  archive PERSONA NAME Move PERSONA's key file to archived/NAME.key in the store,
                       where NAME is PERSONA-<UTC timestamp> (persona-archive.sh).
                       The key stays wrapped and is never deleted.
  restore PERSONA NAME Move archived/NAME.key back to PERSONA.key (persona-restore.sh).
                       Refuses if PERSONA already has a key file. Run unlock afterwards.
  erase PERSONA DIR    Crypto-erase PERSONA (ADR-0011 "Delete"): remove its key for all
                       users from the kernel, delete its key file, then remove the
                       ciphertext tree DIR and run fstrim. DIR is an absolute
                       .../PERSONA_data path with no symlink in it.
  erase-archive NAME DIR
                       The same for an archived persona: key archived/NAME.key, DIR
                       is .../NAME/PERSONA_data. Exit 4 and nothing is touched if the
                       persona is not encrypted (the shred fallback is the caller's).
                       Both stop before deleting anything if the key is still busy
                       and report what is left if a later step fails. Backups hold
                       no key (ADR-0011): this never touches them.

  staging-create, -status and -destroy also take the validation scratch directory
  .../.validation (#667), with its own record. No other name is accepted.

  staging-create DIR RECORD
                       Root only (#561, ADR-0011 amendment). Create the empty backup
                       staging directory DIR (.../.backup-staging) as an fscrypt v2
                       directory under a new random key that is never stored, hand it
                       to haven-backup (0700) and record the key identifier (not
                       secret) in RECORD. Undone completely if any step fails.
  staging-status DIR RECORD
                       Print absent, unencrypted, encrypted, locked or unverified.
                       "encrypted" needs the policy to match RECORD and the key to be
                       present. Exit 3 for locked or unverified. Needs no root.
  staging-destroy DIR RECORD
                       Root only. Remove the key named in RECORD for all users, delete
                       DIR without following symlinks or crossing a mount, confirm the
                       key is absent (retrying if files were busy), then drop RECORD.
                       A key is never taken from the directory.

Unwrapped keys exist only in this process's memory and reach the kernel
directly through FS_IOC_ADD_ENCRYPTION_KEY. They are never written to a file,
an argument, the environment, a pipe or a log, and the ioctl buffer that held
one is zeroed after use. No fscrypt userspace tool is needed.
"""
import errno
import fcntl
import os
import pwd
import re
import stat
import struct
import subprocess
import sys
import time

# Test fixtures may relocate host paths only with the test-only flag set.
# Production callers cannot redirect the key store through the environment.
TEST_FLAG = 'HAVEN_PERSONA_ENCRYPTION_TEST'


def host_path(variable, default, environ=os.environ):
    if environ.get(TEST_FLAG) == '1' and environ.get(variable):
        return environ[variable]
    return default


STORE = host_path('HAVEN_PERSONA_KEYS', '/etc/haven/persona-keys')
FORMAT = 'haven-persona-key v1'
WRAP_INFO = b'haven persona key wrap v1'
NAME = re.compile(r'[a-z][a-z0-9-]{0,25}')
IDENTIFIER = re.compile(r'[0-9a-f]{32}')
RESERVED = {'backup', 'deploy', 'hermes', 'ollama', 'webui'}
MASTER_KEY_BYTES = 64
NONCE_BYTES = 12

# <linux/fscrypt.h> ioctls on any file of the filesystem. The numbers encode
# the argument struct sizes and are checked against the header in the tests.
SET_POLICY = 0x800C6613            # _IOR('f', 19, struct fscrypt_policy_v1)
GET_POLICY_EX = 0xC0096616         # _IOWR('f', 22, __u8[9])
ADD_KEY = 0xC0506617               # _IOWR('f', 23, struct fscrypt_add_key_arg), 80
REMOVE_KEY_ALL_USERS = 0xC0406619  # _IOWR('f', 25, struct fscrypt_remove_key_arg), 64
GET_KEY_STATUS = 0xC080661A        # _IOWR('f', 26, struct fscrypt_get_key_status_arg), 128
KEY_SPEC_TYPE_IDENTIFIER = 2
KEY_STATUS_ABSENT = 1
KEY_STATUS_PRESENT = 2
REMOVAL_FILES_BUSY = 0x1
POLICY_V2 = 2
MODE_AES_256_XTS = 1
MODE_AES_256_CTS = 4
FLAGS_PAD_32 = 0x03


class KeyError_(Exception):
    """An expected refusal, reported without a traceback or key material."""


def fail(message):
    raise KeyError_(message)


def check_name(persona):
    if not NAME.fullmatch(persona) or persona in RESERVED:
        fail('Use a non-reserved lowercase persona name.')


# --- Device key and wrapping ------------------------------------------------

def parse_device_key(output):
    """Return the 32-byte OTP key, refusing a missing or all-zero key."""
    text = ''.join(output.split()).lower()
    if not re.fullmatch(r'[0-9a-f]{64}', text):
        fail('The device key could not be read.')
    key = bytes.fromhex(text)
    if not any(key):
        fail('The device key is not programmed.')
    return key


def read_device_key():
    try:
        result = subprocess.run(
            ['rpi-otp-private-key'], stdin=subprocess.DEVNULL,
            capture_output=True, check=False, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        fail('The device key could not be read.')
    if result.returncode != 0:
        fail('The device key could not be read.')
    return parse_device_key(result.stdout.decode('ascii', 'replace'))


def wrapping_key(device_key, info=WRAP_INFO):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=info).derive(device_key)


def associated_data(persona, identifier):
    return f'{FORMAT}\0{persona}\0{identifier}'.encode('ascii')


def wrap(kek, persona, identifier, key):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(NONCE_BYTES)
    sealed = AESGCM(kek).encrypt(nonce, key, associated_data(persona, identifier))
    return f'{FORMAT} {identifier} {nonce.hex()} {sealed.hex()}\n'.encode('ascii')


def parse_record(data):
    try:
        text = data.decode('ascii')
    except UnicodeDecodeError:
        fail('Invalid persona key file.')
    match = re.fullmatch(
        re.escape(FORMAT) + r' ([0-9a-f]{32}) ([0-9a-f]{24}) ([0-9a-f]{160})\n', text)
    if not match:
        fail('Invalid persona key file.')
    return match.group(1), bytes.fromhex(match.group(2)), bytes.fromhex(match.group(3))


def unwrap(kek, persona, data):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    identifier, nonce, sealed = parse_record(data)
    try:
        key = AESGCM(kek).decrypt(nonce, sealed, associated_data(persona, identifier))
    except InvalidTag:
        fail('The persona key could not be unwrapped with this device key.')
    if len(key) != MASTER_KEY_BYTES:
        fail('Invalid persona key file.')
    return identifier, key


# --- Key store --------------------------------------------------------------

def check_store(create=False):
    """Return True when the store exists. It must be root:root 0700."""
    try:
        info = os.lstat(STORE)
    except FileNotFoundError:
        if not create:
            return False
        parent = os.path.dirname(STORE)
        pinfo = os.lstat(parent)
        if not stat.S_ISDIR(pinfo.st_mode) or pinfo.st_uid != 0 or pinfo.st_mode & 0o022:
            fail('The persona key store parent must be controlled by root.')
        os.mkdir(STORE, 0o700)
        os.chown(STORE, 0, 0)
        info = os.lstat(STORE)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
            or stat.S_IMODE(info.st_mode) != 0o700):
        fail('The persona key store must be a root:root 0700 directory.')
    return True


def key_path(persona):
    return os.path.join(STORE, f'{persona}.key')


def read_key_file(persona):
    """Return the stored record, or None. Refuse anything but a 0600 root file."""
    if not check_store():
        return None
    return read_record(key_path(persona))


def read_record(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError:
        fail('Unsafe persona key file.')
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            fail('Unsafe persona key file.')
        return handle.read(4096)


def sync_store():
    fd = os.open(STORE, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_key_file(persona, record):
    check_store(create=True)
    final = key_path(persona)
    if os.path.lexists(final):
        fail('A key file already exists for this persona. Review it before provisioning.')
    stage = os.path.join(STORE, f'.{persona}.key.new')
    if os.path.lexists(stage):
        os.unlink(stage)
    fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, record)
        os.fsync(fd)
    finally:
        os.close(fd)
    # Do not replace a key file that appeared meanwhile.
    os.link(stage, final)
    os.unlink(stage)
    sync_store()


def delete_key_file(persona, path=None):
    try:
        os.unlink(path or key_path(persona))
    except FileNotFoundError:
        return
    sync_store()


# --- Filesystem -------------------------------------------------------------

def mount_root(path):
    """The mount point holding path, found without following symlinks."""
    path = os.path.abspath(path)
    device = os.lstat(path).st_dev
    while path != '/':
        parent = os.path.dirname(path)
        if os.lstat(parent).st_dev != device:
            break
        path = parent
    return path


def open_directory(path):
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        fail('The persona data directory could not be opened.')


def get_policy(path):
    """Return the v2 key identifier of path, or None if it is not encrypted."""
    fd = open_directory(path)
    try:
        return policy_of_fd(fd)
    finally:
        os.close(fd)


def policy_of_fd(fd):
    """Return the v2 key identifier of an open directory, or None."""
    buffer = bytearray(struct.pack('=Q', 24) + bytes(24))
    try:
        fcntl.ioctl(fd, GET_POLICY_EX, buffer)
    except OSError as error:
        if error.errno in (errno.ENODATA, errno.ENOTTY, errno.EOPNOTSUPP, errno.EINVAL):
            return None
        fail('The encryption policy could not be read.')
    version, contents, filenames, flags, data_unit = buffer[8:13]
    if (version != POLICY_V2 or contents != MODE_AES_256_XTS
            or filenames != MODE_AES_256_CTS or flags != FLAGS_PAD_32 or data_unit != 0):
        fail('The persona data directory has an unexpected encryption policy.')
    return bytes(buffer[16:32]).hex()


def policy_v2(identifier):
    """struct fscrypt_policy_v2 for Haven's fixed modes, 24 bytes."""
    return struct.pack('=5B3x', POLICY_V2, MODE_AES_256_XTS, MODE_AES_256_CTS,
                       FLAGS_PAD_32, 0) + bytes.fromhex(identifier)


def key_specifier(identifier=None):
    """struct fscrypt_key_specifier by v2 identifier, 40 bytes."""
    spec = bytes.fromhex(identifier) if identifier else bytes(16)
    return struct.pack('=II', KEY_SPEC_TYPE_IDENTIFIER, 0) + spec + bytes(16)


def filesystem_ioctl(path, request, buffer, action):
    """Run an ioctl on a directory path, or on an open directory descriptor."""
    fd = path if isinstance(path, int) else open_directory(path)
    try:
        fcntl.ioctl(fd, request, buffer)
    except OSError as error:
        fail(f'The kernel refused to {action} ({errno.errorcode.get(error.errno, error.errno)}).')
    finally:
        if fd is not path:
            os.close(fd)


def add_key(mount, key):
    """Add a raw key to the filesystem keyring and return its identifier."""
    if len(key) != MASTER_KEY_BYTES:
        fail('Invalid persona key length.')
    # struct fscrypt_add_key_arg (80 bytes) followed by raw[raw_size].
    buffer = bytearray(key_specifier() + struct.pack('=II', len(key), 0) + bytes(32))
    buffer += key
    try:
        filesystem_ioctl(mount, ADD_KEY, buffer, 'add the persona key')
        identifier = bytes(buffer[8:24]).hex()
    finally:
        buffer[:] = bytes(len(buffer))
    if not IDENTIFIER.fullmatch(identifier) or not any(bytes.fromhex(identifier)):
        fail('The kernel returned an unexpected key identifier.')
    return identifier


def key_status(identifier, mount):
    buffer = bytearray(key_specifier(identifier) + bytes(128 - 40))
    filesystem_ioctl(mount, GET_KEY_STATUS, buffer, 'report the key status')
    return struct.unpack_from('=I', buffer, 64)[0]


def key_present(identifier, mount):
    return key_status(identifier, mount) == KEY_STATUS_PRESENT


def remove_key(identifier, mount, allow_busy=False):
    """Remove the key for every user. Refuse if files still hold it open,
    unless allow_busy, which returns True when they do (retry later)."""
    buffer = bytearray(key_specifier(identifier) + bytes(64 - 40))
    filesystem_ioctl(mount, REMOVE_KEY_ALL_USERS, buffer, 'remove the persona key')
    busy = bool(struct.unpack_from('=I', buffer, 40)[0] & REMOVAL_FILES_BUSY)
    if busy and not allow_busy:
        fail('The persona key is still in use. Stop its users and retry.')
    return busy


def set_policy(path, identifier):
    filesystem_ioctl(path, SET_POLICY, bytearray(policy_v2(identifier)),
                     'set the encryption policy')


# --- Commands ---------------------------------------------------------------

def require_root_directory(path, empty=False):
    info = os.lstat(path)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
            or stat.S_IMODE(info.st_mode) != 0o700):
        fail('The persona data directory must be a root:root 0700 directory.')
    if empty and os.listdir(path):
        fail('A new encrypted persona directory must be empty.')


def create(persona, path):
    check_name(persona)
    require_root_directory(path, empty=True)
    if get_policy(path) is not None:
        fail('The directory is already encrypted.')
    if read_key_file(persona) is not None:
        fail('A key file already exists for this persona. Review it before provisioning.')
    kek = wrapping_key(read_device_key())
    mount = mount_root(path)
    key = os.urandom(MASTER_KEY_BYTES)
    identifier = add_key(mount, key)
    stored = False
    try:
        write_key_file(persona, wrap(kek, persona, identifier, key))
        stored = True
        del key
        set_policy(path, identifier)
        if get_policy(path) != identifier:
            fail('The encryption policy could not be verified.')
        if not key_present(identifier, mount):
            fail('The new persona key is not present.')
    except BaseException:
        if stored:
            delete_key_file(persona)
        try:
            remove_key(identifier, mount)
        except KeyError_:
            pass
        raise
    print(f'persona={persona} encrypted key={identifier}')


def status(persona, path):
    check_name(persona)
    identifier = get_policy(path)
    record = read_key_file(persona)
    if identifier is None and record is None:
        print('unencrypted')
        return 0
    if identifier is None or record is None or parse_record(record)[0] != identifier:
        fail('The persona key file and its data directory policy disagree.')
    if not key_present(identifier, mount_root(path)):
        print('locked')
        return 3
    print('encrypted')
    return 0


def unlock(data_dir):
    if not check_store():
        print('No persona keys.')
        return 0
    kek = None
    failed = []
    for entry in sorted(os.listdir(STORE)):
        if entry.startswith('.') or not entry.endswith('.key'):
            continue
        persona = entry[:-4]
        try:
            check_name(persona)
            path = os.path.join(data_dir, f'{persona}_data')
            record = read_key_file(persona)
            if record is None:
                continue
            identifier = parse_record(record)[0]
            if get_policy(path) != identifier:
                fail('The key file does not match the persona data directory.')
            mount = mount_root(path)
            if not key_present(identifier, mount):
                if kek is None:
                    kek = wrapping_key(read_device_key())
                identifier, key = unwrap(kek, persona, record)
                if add_key(mount, key) != identifier:
                    fail('The kernel reported a different key identifier.')
                del key
                if not key_present(identifier, mount):
                    fail('The persona key is not present after unlock.')
            print(f'persona {persona}: unlocked')
        except (KeyError_, OSError) as error:
            message = error if isinstance(error, KeyError_) else 'storage error'
            print(f'persona {persona}: stays locked: {message}', file=sys.stderr)
            failed.append(persona)
    if failed:
        print(f'persona-keys: could not unlock {" ".join(failed)}', file=sys.stderr)
        return 1
    return 0


def device():
    read_device_key()
    print('programmed')


def discard(persona, path):
    check_name(persona)
    record = read_key_file(persona)
    if record is None:
        return 0
    identifier = parse_record(record)[0]
    mount = mount_root(path)
    if key_status(identifier, mount) != KEY_STATUS_ABSENT:
        remove_key(identifier, mount)
        if key_status(identifier, mount) != KEY_STATUS_ABSENT:
            fail('The persona key is still in use. Stop its users and retry.')
    delete_key_file(persona)
    return 0


def archive(persona, name):
    check_name(persona)
    if not re.fullmatch(re.escape(persona) + r'-[0-9]{8}T[0-9]{6}Z', name):
        fail('The archive name must be PERSONA-<UTC timestamp>.')
    record = read_key_file(persona)
    archived = os.path.join(STORE, 'archived')
    target = os.path.join(archived, f'{name}.key')
    if record is None:
        print('key=archived' if os.path.lexists(target) else 'key=none')
        return 0
    parse_record(record)
    try:
        os.mkdir(archived, 0o700)
        os.chown(archived, 0, 0)
    except FileExistsError:
        pass
    info = os.lstat(archived)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
            or stat.S_IMODE(info.st_mode) != 0o700):
        fail('The archived key directory must be a root:root 0700 directory.')
    # Never replace an archived key. unlock skips this directory, so an
    # archived persona stays locked until its key is restored by hand.
    if os.path.lexists(target):
        fail('An archived key with this name already exists.')
    os.link(key_path(persona), target)
    os.unlink(key_path(persona))
    for directory in (archived, STORE):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    print('key=archived')
    return 0


def restore(persona, name):
    """Reverse archive: move archived/NAME.key back to PERSONA.key."""
    check_name(persona)
    if not re.fullmatch(re.escape(persona) + r'-[0-9]{8}T[0-9]{6}Z', name):
        fail('The archive name must be PERSONA-<UTC timestamp>.')
    record = read_key_file(persona)
    archived = os.path.join(STORE, 'archived')
    target = os.path.join(archived, f'{name}.key')
    if not os.path.lexists(target):
        # Already moved back by an earlier run, or never archived.
        print('key=restored' if record is not None else 'key=none')
        return 0
    if record is not None:
        fail('A key file for this persona already exists.')
    info = os.lstat(archived)
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_gid != 0
            or stat.S_IMODE(info.st_mode) != 0o700):
        fail('The archived key directory must be a root:root 0700 directory.')
    parse_record(read_record(target))
    os.link(target, key_path(persona))
    os.unlink(target)
    for directory in (archived, STORE):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    print('key=restored')
    return 0


# --- Crypto-erase -----------------------------------------------------------

ARCHIVE_NAME = re.compile(r'([a-z][a-z0-9-]{0,25})-[0-9]{8}T[0-9]{6}Z')
MAX_DEPTH = 64


def remove_tree(parent_fd, name, device, depth=0, limit=MAX_DEPTH):
    """Unlink name under parent_fd without following symlinks or crossing devices."""
    if depth > limit:
        fail('The persona data tree is nested too deeply.')
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError:
        fail('A directory in the persona data tree could not be opened.')
    try:
        if os.fstat(fd).st_dev != device:
            fail('The persona data tree crosses a mount point.')
        with os.scandir(fd) as entries:
            children = [(e.name, e.is_dir(follow_symlinks=False)) for e in entries]
        for child, is_dir in children:
            if is_dir:
                remove_tree(fd, child, device, depth + 1, limit)
            else:
                os.unlink(child, dir_fd=fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent_fd)


def trim(mount):
    try:
        result = subprocess.run(['fstrim', '--', mount], stdin=subprocess.DEVNULL,
                                capture_output=True, check=False, timeout=600)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def check_erase_path(path, parent_name, leaf):
    """DIR must be absolute, symlink-free, named exactly as expected."""
    if (not os.path.isabs(path) or os.path.normpath(path) != path
            or os.path.basename(path) != leaf
            or (parent_name and os.path.basename(os.path.dirname(path)) != parent_name)):
        fail('The path is not the expected persona data directory.')
    if os.path.realpath(os.path.dirname(path)) != os.path.dirname(path):
        fail('The persona data path must not contain a symlink.')


def crypto_erase(label, persona, path, key_file):
    """Steps of ADR-0011 "Delete". Returns the exit status."""
    parent = os.path.dirname(path)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    if info is not None and (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
                             or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != 0o700):
        fail('The persona data directory must be a root:root 0700 directory.')
    if check_store():
        record = read_record(key_file)
    else:
        record = None
    identifier = get_policy(path) if info is not None else None
    if record is not None:
        stored = parse_record(record)[0]
        if info is not None and identifier != stored:
            fail('The persona key file and its data directory policy disagree.')
        identifier = stored
    elif info is not None and identifier is None:
        print(f'persona={label} unencrypted')
        return 4
    if identifier is None:
        print(f'persona={label} already-erased')
        return 0
    mount = mount_root(path if info is not None else parent)
    left = []
    # 1. Remove the key for all users. Nothing is deleted until it is ABSENT.
    if key_status(identifier, mount) != KEY_STATUS_ABSENT:
        remove_key(identifier, mount)
        if key_status(identifier, mount) != KEY_STATUS_ABSENT:
            fail('The persona key is still in use. Stop its users and retry. Nothing was deleted.')
    # 2. Delete the key file and sync the store.
    try:
        delete_key_file(None, key_file)
    except OSError:
        fail('The key was removed from the kernel but its key file could not be deleted. '
             'Left: key file, data directory (locked). Run erase again.')
    # 3. Remove the ciphertext tree.
    if info is not None:
        try:
            pfd = open_directory(parent)
            try:
                remove_tree(pfd, os.path.basename(path), os.lstat(parent).st_dev)
            finally:
                os.close(pfd)
        except (KeyError_, OSError) as error:
            detail = error if isinstance(error, KeyError_) else 'storage error'
            fail(f'The key and key file are gone but the ciphertext tree was not fully removed '
                 f'({detail}). Left: undecryptable data directory. Run erase again.')
    trimmed = trim(mount)
    if not trimmed:
        left.append('fstrim failed: run fstrim on the data filesystem')
    print(f'persona={label} erased trimmed={"yes" if trimmed else "no"}')
    for item in left:
        print(f'persona-keys: {item}', file=sys.stderr)
    return 0


def erase(persona, path):
    check_name(persona)
    check_erase_path(path, None, f'{persona}_data')
    return crypto_erase(persona, persona, path, key_path(persona))


def erase_archive(name, path):
    match = ARCHIVE_NAME.fullmatch(name)
    if not match:
        fail('The archive name must be PERSONA-<UTC timestamp>.')
    persona = match.group(1)
    check_name(persona)
    check_erase_path(path, name, f'{persona}_data')
    if os.path.lexists(os.path.join(os.path.dirname(path), '.archiving')):
        fail('The archive is still being written. Finish or resume the archive first.')
    archived = os.path.join(STORE, 'archived')
    if check_store():
        try:
            info = os.lstat(archived)
        except FileNotFoundError:
            info = None
        if info is not None and (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
                                 or info.st_gid != 0 or stat.S_IMODE(info.st_mode) != 0o700):
            fail('The archived key directory must be a root:root 0700 directory.')
    return crypto_erase(name, persona, path, os.path.join(archived, f'{name}.key'))


# --- Backup staging (#561, ADR-0011 amendment) ---------------------------
# The capture stages plaintext under a directory that haven-backup can write,
# so every step works through directory descriptors: no symlink is followed and
# no mount is crossed. The per-run key lives only in this process's memory and
# then in the kernel. Only its public identifier is recorded, in a root-owned
# file on tmpfs, and destroy removes only the key named there.

STAGING_NAME = '.backup-staging'
STAGING_RECORD = 'haven-backup-staging v1'
# The two directory names accepted, each with its own record header, so the
# record of one can never name the key of the other (#667: validation scratch).
STAGING_KINDS = {STAGING_NAME: STAGING_RECORD, '.validation': 'haven-backup-validation v1'}
# A test restore nests the staged tree a few levels deeper than staging does.
STAGING_MAX_DEPTH = 128
STAGING_RECORD_NAME = 'staging'
BACKUP_ACCOUNT = host_path('HAVEN_BACKUP_ACCOUNT', 'haven-backup')
KEY_REMOVAL_ATTEMPTS = 5


def record_owner():
    """The only uid that may own the staging record (root; a test fixture's uid)."""
    return os.geteuid() if os.environ.get(TEST_FLAG) == '1' else 0


def check_staging_path(path):
    """Return (parent, name): absolute, normalised, named exactly, no symlink above."""
    if (not isinstance(path, str) or not os.path.isabs(path) or os.path.normpath(path) != path
            or os.path.basename(path) not in STAGING_KINDS):
        fail('The path is not the backup staging directory.')
    parent = os.path.dirname(path)
    if os.path.realpath(parent) != parent:
        fail('The backup staging path must not contain a symlink.')
    return parent, os.path.basename(path)


def open_staging_parent(parent):
    try:
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        fail('The backup work directory could not be opened.')
    return fd


def open_staging(pfd, name):
    """Open the staging directory itself, never through a symlink."""
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pfd)


def parse_staging_record(data, header=STAGING_RECORD):
    try:
        text = data.decode('ascii')
    except UnicodeDecodeError:
        fail('Invalid backup staging record.')
    match = re.fullmatch(re.escape(header) + r' ([0-9a-f]{32})\n', text)
    if not match:
        fail('Invalid backup staging record.')
    return match.group(1)


def read_staging_record(record_path, header=STAGING_RECORD):
    """Return the recorded key identifier, or None when there is no record."""
    try:
        fd = os.open(record_path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError:
        fail('Unsafe backup staging record.')
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != record_owner()
                or info.st_mode & 0o022 or info.st_nlink != 1):
            fail('Unsafe backup staging record.')
        return parse_staging_record(handle.read(256), header)


def publish_staging_record(record_path, identifier, gid, header=STAGING_RECORD):
    """Write the record atomically in its root-owned directory."""
    directory, name = os.path.split(record_path)
    try:
        dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        fail('The backup control directory could not be opened.')
    try:
        info = os.fstat(dfd)
        if info.st_uid != record_owner() or info.st_mode & 0o022:
            fail('The backup control directory must be controlled by root.')
        pending = f'.{name}.new'
        try:
            os.unlink(pending, dir_fd=dfd)
        except FileNotFoundError:
            pass
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o640, dir_fd=dfd)
        try:
            os.fchown(fd, -1, gid)
            os.fchmod(fd, 0o640)
            os.write(fd, f'{header} {identifier}\n'.encode('ascii'))
        except BaseException:
            os.unlink(pending, dir_fd=dfd)
            raise
        finally:
            os.close(fd)
        os.rename(pending, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    finally:
        os.close(dfd)


def remove_staging_record(record_path):
    try:
        os.unlink(record_path)
    except FileNotFoundError:
        pass


def backup_account():
    try:
        entry = pwd.getpwnam(BACKUP_ACCOUNT)
    except KeyError:
        fail('The backup account does not exist.')
    return entry.pw_uid, entry.pw_gid


def staging_create(path, record_path):
    """Create the empty staging directory, encrypted under a new key. Undone on failure."""
    parent, name = check_staging_path(path)
    uid, gid = backup_account()
    pfd = open_staging_parent(parent)
    identifier = None
    made = False
    fd = None
    try:
        device = os.fstat(pfd).st_dev
        try:
            os.mkdir(name, 0o700, dir_fd=pfd)
        except OSError:
            fail('The staging directory could not be created.')
        made = True
        try:
            fd = open_staging(pfd, name)
        except OSError:
            fail('The new staging directory could not be opened.')
        info = os.fstat(fd)
        if (not stat.S_ISDIR(info.st_mode) or info.st_dev != device or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o700 or os.listdir(fd)):
            fail('The new staging directory is not empty and owned by root.')
        if policy_of_fd(fd) is not None:
            fail('The new staging directory is already encrypted.')
        key = bytearray(os.urandom(MASTER_KEY_BYTES))
        try:
            identifier = add_key(fd, key)
        finally:
            key[:] = bytes(len(key))
            del key
        set_policy(fd, identifier)
        if policy_of_fd(fd) != identifier:
            fail('The staging encryption policy could not be verified.')
        if not key_present(identifier, fd):
            fail('The staging key is not present.')
        # The directory was created 0700 and verified so above; chown keeps the mode.
        os.fchown(fd, uid, gid)
        publish_staging_record(record_path, identifier, gid, STAGING_KINDS[name])
    except BaseException:
        # Undo everything: the key, the directory, any record.
        if identifier is not None:
            try:
                remove_key(identifier, pfd, allow_busy=True)
            except (KeyError_, OSError):
                pass
        if made:
            try:
                remove_tree(pfd, name, os.fstat(pfd).st_dev)
            except (KeyError_, OSError):
                pass
        try:
            remove_staging_record(record_path)
        except OSError:
            pass
        raise
    finally:
        if fd is not None:
            os.close(fd)
        os.close(pfd)
    print('staging=encrypted')
    return 0


def staging_state(path, record_path):
    """absent, unencrypted, encrypted, locked or unverified. Never raises."""
    try:
        parent, name = check_staging_path(path)
        pfd = open_staging_parent(parent)
    except KeyError_:
        return 'unverified'
    try:
        try:
            fd = open_staging(pfd, name)
        except FileNotFoundError:
            return 'absent'
        except OSError:
            return 'unverified'
        try:
            info = os.fstat(fd)
            if info.st_dev != os.fstat(pfd).st_dev or info.st_uid != os.geteuid():
                return 'unverified'
            try:
                identifier = policy_of_fd(fd)
            except KeyError_:
                return 'unverified'
            if identifier is None:
                return 'unencrypted'
            try:
                if not key_present(identifier, fd):
                    return 'locked'
                recorded = read_staging_record(record_path, STAGING_KINDS[name])
            except (KeyError_, OSError):
                return 'unverified'
            return 'encrypted' if recorded == identifier else 'unverified'
        finally:
            os.close(fd)
    finally:
        os.close(pfd)


def staging_status(path, record_path):
    """Print the state. Exit 0 for absent, unencrypted or encrypted; 3 otherwise."""
    state = staging_state(path, record_path)
    print(state)
    return 0 if state in ('absent', 'unencrypted', 'encrypted') else 3


def staging_destroy(path, record_path, sleep=time.sleep):
    """Remove the recorded key, delete the tree, confirm the key is absent."""
    parent, name = check_staging_path(path)
    identifier = read_staging_record(record_path, STAGING_KINDS[name])
    pfd = open_staging_parent(parent)
    try:
        device = os.fstat(pfd).st_dev
        # 1. Remove the recorded key for all users. Busy files are retried below.
        if identifier is not None and key_status(identifier, pfd) != KEY_STATUS_ABSENT:
            remove_key(identifier, pfd, allow_busy=True)
        # 2. Delete whatever is at the path, without following it.
        tree_error = None
        try:
            try:
                info = os.lstat(name, dir_fd=pfd)
            except FileNotFoundError:
                info = None
            if info is not None and stat.S_ISDIR(info.st_mode):
                remove_tree(pfd, name, device, 0, STAGING_MAX_DEPTH)
            elif info is not None:
                os.unlink(name, dir_fd=pfd)
        except (KeyError_, OSError) as error:
            tree_error = error if isinstance(error, KeyError_) else 'storage error'
        # 3. Confirm the key is absent, retrying after the files are gone.
        if identifier is not None:
            for attempt in range(KEY_REMOVAL_ATTEMPTS):
                if key_status(identifier, pfd) == KEY_STATUS_ABSENT:
                    break
                remove_key(identifier, pfd, allow_busy=True)
                if key_status(identifier, pfd) == KEY_STATUS_ABSENT:
                    break
                if attempt + 1 < KEY_REMOVAL_ATTEMPTS:
                    sleep(1)
            else:
                fail('The staging key is still in use. Left: the key and its record. Run again.')
        if tree_error is not None:
            fail(f'The staging tree was not fully removed ({tree_error}). Left: a directory '
                 f'that is unreadable without its key. Run again.')
        if identifier is not None:
            remove_staging_record(record_path)
    finally:
        os.close(pfd)
    print('staging=destroyed')
    return 0


# --- Service keys (#629, ADR-0015) ------------------------------------------
# One fscrypt key per named Haven service, apart from the persona keys: its own
# store, HKDF info and associated data, so a record of one kind never unwraps as
# the other. The persona boot unlock never reads this store. Nothing here
# deletes or replaces a key.

SERVICES = ('matrix',)
SERVICE_STORE = host_path('HAVEN_SERVICE_KEYS', '/etc/haven/service-keys')
SERVICE_FORMAT = 'haven-service-key v1'
SERVICE_WRAP_INFO = b'haven service key wrap v1'


def check_service(name):
    if name not in SERVICES:
        fail('Unknown service. The only service is matrix.')


def service_data(name, identifier):
    return f'{SERVICE_FORMAT}\0{name}\0{identifier}'.encode('ascii')


def service_wrap(kek, name, identifier, key):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(NONCE_BYTES)
    sealed = AESGCM(kek).encrypt(nonce, key, service_data(name, identifier))
    return f'{SERVICE_FORMAT} {identifier} {nonce.hex()} {sealed.hex()}\n'.encode('ascii')


def parse_service_record(data):
    match = re.fullmatch(re.escape(SERVICE_FORMAT.encode('ascii'))
                         + rb' ([0-9a-f]{32}) ([0-9a-f]{24}) ([0-9a-f]{160})\n', data)
    if not match:
        fail('Invalid service key file.')
    identifier, nonce, sealed = (group.decode('ascii') for group in match.groups())
    return identifier, bytes.fromhex(nonce), bytes.fromhex(sealed)


def service_unwrap(kek, name, data):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    identifier, nonce, sealed = parse_service_record(data)
    try:
        key = AESGCM(kek).decrypt(nonce, sealed, service_data(name, identifier))
    except InvalidTag:
        fail('The service key could not be unwrapped with this device key.')
    if len(key) != MASTER_KEY_BYTES:
        fail('Invalid service key file.')
    return identifier, key


def private_to_caller(info, mode):
    """Owned by the caller, which outside the unit tests is root, with exactly mode."""
    return (info.st_uid == os.geteuid() and info.st_gid == os.getegid()
            and stat.S_IMODE(info.st_mode) == mode)


def service_store(create=False):
    """Return True when the store exists. It must be root:root 0700."""
    try:
        info = os.lstat(SERVICE_STORE)
    except FileNotFoundError:
        if not create:
            return False
        parent = os.path.dirname(SERVICE_STORE)
        pinfo = os.lstat(parent)
        if not stat.S_ISDIR(pinfo.st_mode) or pinfo.st_uid != os.geteuid() or pinfo.st_mode & 0o022:
            fail('The service key store parent must be controlled by root.')
        os.mkdir(SERVICE_STORE, 0o700)
        sync_directory(parent)
        info = os.lstat(SERVICE_STORE)
    if not stat.S_ISDIR(info.st_mode) or not private_to_caller(info, 0o700):
        fail('The service key store must be a root:root 0700 directory.')
    return True


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_service_record(name):
    """Return the stored record, or None. Refuse anything but a 0600 root file."""
    if not service_store():
        return None
    try:
        fd = os.open(os.path.join(SERVICE_STORE, f'{name}.key'),
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        fail('Unsafe service key file.')
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or not private_to_caller(info, 0o600) or info.st_nlink != 1:
            fail('Unsafe service key file.')
        return handle.read(4096)


def write_service_record(name, record):
    """Publish the record durably. os.link never replaces an existing key."""
    service_store(create=True)
    final = os.path.join(SERVICE_STORE, f'{name}.key')
    stage = os.path.join(SERVICE_STORE, f'.{name}.key.new')
    if os.path.lexists(stage):
        os.unlink(stage)
    fd = os.open(stage, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, record)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.link(stage, final)
    os.unlink(stage)
    sync_directory(SERVICE_STORE)


def drop_published_stage(name):
    """A crash between publishing a record and unstaging it leaves two links."""
    if not service_store():
        return
    stage = os.path.join(SERVICE_STORE, f'.{name}.key.new')
    final = os.path.join(SERVICE_STORE, f'{name}.key')
    if (os.path.lexists(stage) and os.path.lexists(final)
            and os.path.samestat(os.lstat(stage), os.lstat(final))):
        os.unlink(stage)
        sync_directory(SERVICE_STORE)


def require_service_directory(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        fail('The service directory does not exist.')
    if os.path.realpath(path) != path:
        fail('The service directory must be an absolute path without symlinks.')
    if not stat.S_ISDIR(info.st_mode) or not private_to_caller(info, 0o700):
        fail('The service directory must be a root:root 0700 directory.')


def service_policy(path):
    try:
        return get_policy(path)
    except KeyError_:
        fail('The service directory policy is unexpected or could not be read.')


def service_create(name, path):
    """Encrypt an empty directory under a new key.

    The key is stored durably before the policy is set. A run interrupted in
    between leaves a stored key and an empty, unencrypted directory; running
    again encrypts that directory with the same key.
    """
    check_service(name)
    require_service_directory(path)
    if service_policy(path) is not None:
        fail('The service directory is already encrypted.')
    if os.listdir(path):
        fail('The service directory is not empty.')
    drop_published_stage(name)
    record = read_service_record(name)
    kek = wrapping_key(read_device_key(), SERVICE_WRAP_INFO)
    mount = mount_root(path)
    if record is None:
        identifier, key = None, os.urandom(MASTER_KEY_BYTES)
    else:
        identifier, key = service_unwrap(kek, name, record)
    added = add_key(mount, key)
    try:
        if record is None:
            write_service_record(name, service_wrap(kek, name, added, key))
        elif added != identifier:
            fail('The kernel reported a different key identifier.')
        del key
        set_policy(path, added)
        if service_policy(path) != added or not key_present(added, mount):
            fail('The encryption policy could not be verified.')
    except BaseException:
        # The stored key stays: a rerun needs it, and nothing else may make one.
        try:
            remove_key(added, mount)
        except KeyError_:
            pass
        raise
    print(f'service={name} encrypted')


def service_unlock(name, path):
    check_service(name)
    require_service_directory(path)
    record = read_service_record(name)
    if record is None:
        fail('The service key is missing.')
    identifier = parse_service_record(record)[0]
    policy = service_policy(path)
    if policy is None:
        fail('The service directory is not encrypted.')
    if policy != identifier:
        fail('The service key does not match the service directory.')
    identifier, key = service_unwrap(wrapping_key(read_device_key(), SERVICE_WRAP_INFO), name, record)
    mount = mount_root(path)
    if add_key(mount, key) != identifier:
        fail('The kernel reported a different key identifier.')
    del key
    if not key_present(identifier, mount):
        fail('The service key is not present after unlock.')
    print(f'service={name} unlocked')


def service_state(name, path):
    """One word for the doctor checks. Never reads the device key."""
    try:
        record = read_service_record(name)
        if not os.path.lexists(path):
            return 'absent' if record is None else 'mismatch'
        require_service_directory(path)
        policy = service_policy(path)
        if policy is None:
            if os.listdir(path):
                return 'unencrypted'
            return 'absent' if record is None else 'incomplete'
        if record is None:
            return 'missing-key'
        if parse_service_record(record)[0] != policy:
            return 'mismatch'
        return 'encrypted' if key_present(policy, mount_root(path)) else 'locked'
    except (KeyError_, OSError):
        return 'unverified'


def service_status(name, path):
    """Exit 0 for encrypted or absent, 3 for locked, 4 for anything to repair."""
    check_service(name)
    state = service_state(name, path)
    print(state)
    return {'encrypted': 0, 'absent': 0, 'locked': 3}.get(state, 4)


# Read-only commands. Backup capture runs as the unprivileged haven-backup
# account (#509); every command that writes or changes a key stays root-only.
UNPRIVILEGED = {'status', 'staging-status'}


def main(argv):
    if os.geteuid() != 0 and (not argv or argv[0] not in UNPRIVILEGED):
        fail('Run as root.')
    os.umask(0o077)
    commands = {'create': (create, 2), 'status': (status, 2),
                'unlock': (unlock, 1), 'device': (device, 0), 'discard': (discard, 2), 'archive': (archive, 2),
                'restore': (restore, 2), 'erase': (erase, 2),
                'erase-archive': (erase_archive, 2),
                'staging-create': (staging_create, 2), 'staging-status': (staging_status, 2),
                'staging-destroy': (staging_destroy, 2), 'service-create': (service_create, 2),
                'service-unlock': (service_unlock, 2), 'service-status': (service_status, 2)}
    if len(argv) < 1 or argv[0] not in commands or len(argv) - 1 != commands[argv[0]][1]:
        fail('Usage: persona-keys.py {create|status|discard|erase} PERSONA DIR | '
             'erase-archive NAME DIR | staging-create|staging-status|staging-destroy DIR RECORD | archive|restore PERSONA NAME | unlock DATA_DIR | device | '
             'service-create|service-unlock|service-status matrix DIR')
    function, _ = commands[argv[0]]
    return function(*argv[1:]) or 0


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyError_ as error:
        print(f'persona-keys: {error}', file=sys.stderr)
        sys.exit(1)
    except OSError as error:
        print(f'persona-keys: storage error: {error.strerror}', file=sys.stderr)
        sys.exit(1)
