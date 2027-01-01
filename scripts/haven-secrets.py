#!/usr/bin/env python3
"""Root-only secret store and OpenRouter key rotation for personas (ADR-0014, #570).

Commands (run as root; every mutating one takes the persona apply lock):
  set-management openrouter
                  Store the OpenRouter management key after the provider accepts it.
                  The value is read from a hidden prompt on the terminal, from
                  --fd N, or from standard input when that is not a terminal.
                  Never from an argument.
  set-runpod      Test a pasted RunPod API key, write it as RUNPOD_API_KEY in the
                  stack env file and recreate Open WebUI, the one service that uses
                  it. If Open WebUI does not come back, the old value is put back.
                  The value is read as for set-management.
  set-github PERSONA --preset read|code --repo OWNER/NAME [--repo ...] [--take-over]
                  Test a pasted fine-grained GitHub token against the named
                  repositories, write it as GH_TOKEN in the persona's env file and
                  in every named Hermes profile's, restart its Hermes and revoke
                  the token Haven held before. The preset is recorded as
                  requested; GitHub does not report it back.
  create PERSONA [--limit USD] [--take-over]
                  Create the persona's own OpenRouter key with a monthly limit and
                  install it as OPENROUTER_API_KEY in the persona's Hermes env file
                  and in each named profile's env file that already sets one.
                  Refuses an env file that already holds a key unless --take-over.
  rotate PERSONA [--take-over]
                  The six ADR-0014 steps: create, test, write, restart, check,
                  delete the old key. A value changed outside Haven stops the
                  rotation (exit 3) unless --take-over.
  disable PERSONA | enable PERSONA | delete PERSONA
                  Persona lifecycle for the key. enable makes a new key when the
                  provider no longer has it. delete is retried until it succeeds.
  recover [PERSONA]
                  Finish or undo an interrupted rotation from its pending record.
                  Every mutating command does this first for its persona.
  --app canvas    With create, rotate, disable, enable, delete, recover or policy: the
                  separate key of the persona's Agent Canvas (#600), kept in Canvas as
                  the provider connection "Haven OpenRouter". Canvas must be running
                  for create and rotate. No app is restarted. Default: hermes.
  cloudflare-target ACCOUNT_ID ZONE_ID
                  Host only: name the one Cloudflare account and zone Haven may make a
                  DNS token for (#573). Neither is a secret. No request can change them.
  set-management cloudflare
                  Store the Cloudflare management token (an account token that can edit
                  Account API Tokens). The value is read as for set-management openrouter.
  renew-management cloudflare
                  Move that token's expiry date forward now. rotate-due does this by itself
                  before the date comes close. The value and permissions stay the same.
  rotate-dns [--take-over]
                  Replace the token Caddy uses for certificates: create it from the fixed
                  template, test it with a DNS record, write HAVEN_TLS_TOKEN_FILE and its
                  mapped copy, reload Caddy, then delete the old token. The first run needs
                  --take-over, because it replaces a hand-made token.
  policy-dns [--interval-days N] [--hour H] [--auto on|off]
                  The DNS token's schedule.
  rotate-r2 [--take-over | --due]
                  Replace the R2 token the backups use: create it from the fixed template for
                  the one bucket in r2.env, test it, and write both of its values to r2.env.
                  The old token is deleted after the next complete backup, or put back if that
                  backup fails. The first run needs --take-over. --due is what
                  haven-r2-rotation.timer runs every hour, as its own unit.
  policy-r2 [--interval-days N] [--hour H] [--auto on|off]
                  The R2 token's schedule.
  policy PERSONA [--interval-days N] [--hour H] [--limit USD] [--auto on|off]
                  Set a managed key's rotation interval, quiet hour, monthly limit
                  and automatic-rotation switch within fixed bounds (#571). A new
                  limit applies to the next rotation.
  reminder-set NAME USE YYYY-MM-DD [--every DAYS] | reminder-remove NAME
                  A tracked key: a name, where it is used and a renew-by date.
                  Never a value; text shaped like a key is refused (#571).
                  With --every it is a check that comes back.
  reminder-done NAME
                  A check is done: ask again after its number of days, from today.
  refresh-expiry [--stale]
                  Ask OpenRouter for each held key's own expiry (GET /key on the one
                  fixed host) and record the date, "never expires" or "lookup failed".
                  --stale skips keys looked up recently (#592).
  rotate-due      What haven-secrets.timer runs every hour: finish interrupted
                  rotations, refresh stale expiry dates, renew the Cloudflare
                  management token when its date comes close, then rotate each key that is
                  due and in its quiet hour. One rotation at a time; a held persona
                  lock is skipped and tried again at the next run.
  test-keys       Ask each key's own provider, read-only, whether the key works (#650).
                  rotate-due does this by itself once a day.
  health [--runpod-checked]
                  One "pass|warn|fail<TAB>text" line per finding, for doctor.sh. No
                  provider call. --runpod-checked: doctor reported the RunPod key.
  list [--json]   Names, states and dates only. Never a value. The JSON also has
                  "keys": every expected key with its health, set up or not (#650).

Exit codes: 0 done, 1 refused, 2 a provider or host step failed (state restored),
3 stopped because the value changed outside Haven, 4 a step is left to retry,
75 the persona apply lock is held (try again later).

Store: /etc/haven/secrets/, root:root 0700, one 0600 file per secret holding one
AES-256-GCM record under a key derived with HKDF-SHA256 from the Pi OTP device key
(read through persona-keys.py) and its own info string. The associated data binds
the format version, the record kind and the secret name. The device key, the
derived key and every value stay in memory: they are never written unencrypted,
never put in an argument, the environment of a child process, output or a log.
All output passes through a scrubber that hides every value this process holds.
"""
import contextlib
import datetime
import errno
import fcntl
import getpass
import hashlib
import hmac
import importlib.util
import json
import os
import re
import ssl
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))

# Test fixtures may relocate host paths only with the test-only flag set.
# Production callers cannot redirect the store or lock through the environment.
TEST_FLAG = 'HAVEN_PERSONA_ENCRYPTION_TEST'


def host_path(variable, default, environ=os.environ):
    if environ.get(TEST_FLAG) == '1' and environ.get(variable):
        return environ[variable]
    return default


TLS_TOKEN_DIR = host_path('HAVEN_TLS_TOKEN_DIR', '/etc/haven/acme')
R2_ENV = host_path('HAVEN_R2_ENV_FILE', '/etc/credstore/haven-backup/r2.env')     # system-mode backups only
TEST_MODE = os.environ.get(TEST_FLAG) == '1'
STORE = host_path('HAVEN_SECRETS_DIR', '/etc/haven/secrets')
APPLY_LOCK = host_path('HAVEN_PERSONA_APPLY_LOCK', '/run/haven-persona-apply.lock')
DECLARATIONS = host_path('HAVEN_PERSONA_DECLARATIONS', '/etc/haven/personas')
# Only the offline fixtures may run without being root; ownership is then the caller's.
ROOT_UID = os.geteuid() if TEST_MODE else 0

FORMAT = 'haven-secret v1'
STORE_INFO = b'haven secret store v1'     # HKDF info, distinct from ADR-0011's wrap info
NONCE_BYTES = 12
MAX_RECORD = 64 * 1024
MAX_ENV = 1024 * 1024

# --- Fixed tables -----------------------------------------------------------
# A request can never supply a path, a variable name or an app. Part 1 has one
# managed secret kind. Later parts add rows here, in review, not by request.
MANAGEMENT = {'openrouter': 'openrouter-management', 'cloudflare': 'cloudflare-management'}
CLOUDFLARE_TARGET, DNS_SECRET, R2_SECRET = 'cloudflare-target', 'cloudflare-dns', 'cloudflare-r2'
DESTINATIONS = {
    'openrouter-persona': {
        'file': ('persona', '.env'),       # below <data_dir>/<persona>_data
        'variable': 'OPENROUTER_API_KEY',
        'app': 'hermes',
        'every_profile': False,            # a named profile without the variable may use another provider
    },
    'github-persona': {
        'file': ('persona', '.env'),
        'variable': 'GH_TOKEN',
        'app': 'hermes',
        'every_profile': True,
    },
}
REMINDER_NAME = re.compile(r'[a-z][a-z0-9-]{0,31}')
REMINDER_USE = re.compile(r'[A-Za-z0-9 .,()/-]{1,80}')
REMINDER_DATE = re.compile(r'(20[2-9][0-9])-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])')
# Text that looks like a key: a known prefix, or a long mixed token. A reminder holds a name, never a value.
KEY_SHAPED = re.compile(r'(?i)\b(sk-|github_pat_|gh[pousr]_|xox[a-z]-|tskey-|akia|bearer|-----begin)|'
                        r'(?=[A-Za-z0-9_+/=-]*[0-9])(?=[A-Za-z0-9_+/=-]*[A-Za-z])[A-Za-z0-9_+/=-]{20,}')
KEY_NAMED = re.compile(r'(?i)(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIALS?)$')
SHOWN_VARIABLE = re.compile(r'[A-Z][A-Z0-9_]{0,63}')
MAX_FINDINGS = 100
MIN_INTERVAL, MAX_INTERVAL = 7, 365
# openrouter-persona-<persona> is the Hermes key and openrouter-canvas-<persona> the Canvas key (#600). The word
# after "openrouter-" is fixed, so no persona name can make one name equal the other.
SECRET_NAME = re.compile(r'openrouter-(management|(persona|canvas)-[a-z][a-z0-9-]{0,25})|runpod-api|github-persona-[a-z][a-z0-9-]{0,25}|'
                         r'cloudflare-(management|target|dns|r2)')
# Root tools' own credentials: a record kind apart, so listing, health, the timer and every rotation
# never see them. matrix-admin is the Matrix server's admin account (ADR-0015, scripts/matrix-admin.py);
# kanidm-admin is the login server's service token and open-webui-oidc Open WebUI's sign-in
# secret (ADR-0016, scripts/kanidm.py).
SERVICE_NAME = re.compile(r'matrix-admin|kanidm-admin|open-webui-oidc')
# A named Hermes profile is persona/profiles/<name>, with its own .env that wins over the default one.
PROFILE_NAME = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
MAX_PROFILES = 50
PERSONA_NAME = re.compile(r'[a-z][a-z0-9-]{0,25}')
RESERVED = {'backup', 'deploy', 'hermes', 'ollama', 'webui'}
KEY_VALUE = re.compile(r'sk-or-[A-Za-z0-9_-]{16,200}')
IDENT = re.compile(r'[A-Za-z0-9]{8,128}')
WORKSPACE = re.compile(r'[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')     # an OpenRouter workspace's id
RUNPOD_SECRET = 'runpod-api'
RUNPOD_VARIABLE = 'RUNPOD_API_KEY'
# Another provider's key is refused by its prefix, so it is never sent to RunPod.
RUNPOD_VALUE = re.compile(r'(?!sk-|github_pat_|gh[pousr]_)[A-Za-z0-9_-]{32,200}')
POD_ID = re.compile(r'[a-z0-9]{8,64}')
# Fine-grained tokens only: a classic ghp_ token never matches.
GITHUB_VALUE = re.compile(r'github_pat_[A-Za-z0-9_]{30,240}')
REPOSITORY = re.compile(r'[A-Za-z0-9][A-Za-z0-9-]{0,38}/(?!\.\.?$)[A-Za-z0-9._-]{1,100}')
MAX_REPOS = 10
PRESETS = ('read', 'code')
# The forms Caddy's Cloudflare plugin accepts, without user tokens (cfut_) and other providers' keys.
CLOUDFLARE_VALUE = re.compile(r'cfat_[A-Za-z0-9_-]{32,256}|(?!sk-|github_pat_|gh[pousr]_|cf[a-z]+_)[A-Za-z0-9_-]{35,50}')
CLOUDFLARE_ID = re.compile(r'[0-9a-f]{32}')
# The DNS token's whole template. Caddy finds the zone by name before it writes a record, so it needs Zone Read too.
DNS_PERMISSIONS = ('DNS Write', 'Zone Read')
ZONE_SCOPE = 'com.cloudflare.api.account.zone'
# The R2 token's whole template. R2 has no permission to write without deleting, so this includes delete.
R2_PERMISSIONS, R2_SCOPE = ('Workers R2 Storage Bucket Item Write',), 'com.cloudflare.edge.r2.bucket'
R2_REPOSITORY = re.compile(r's3:https://([0-9a-f]{32})(?:\.(eu|us|fedramp))?\.r2\.cloudflarestorage\.com/'
                           r'([a-z0-9][a-z0-9-]{1,61}[a-z0-9])(?:/[A-Za-z0-9._/-]*)?')
# Every unit that loads the backup credentials, and the capture that starts the upload.
R2_UPLOAD = 'haven-backup-upload.service'
R2_UNITS = ('haven-backup-capture.service', R2_UPLOAD, 'haven-backup-check.service', 'haven-backup-forget.service',
            'haven-backup-restore-test.service')

DEFAULT_LIMIT = 10          # USD a month, for a persona's key
MIN_LIMIT, MAX_LIMIT = 1, 500
DEFAULT_HOUR = 3            # quiet hour (UTC) for automatic rotation
INTERVAL_DAYS = 90          # ADR-0014 default rotation interval
EXPIRY_MARGIN_DAYS = 30     # expiry is the next planned rotation plus this
QUIET_HOURS = 3             # a due key is tried in its quiet hour and the two after it
RETRY_AFTER = 20 * 3600     # one automatic attempt a day
LEASE_DAYS = 120            # the Cloudflare management token's life after each renewal...
LEASE_LEFT_DAYS = 60        # ...and the days left at which the timer renews it
OVERDUE_GRACE = 2 * 86400   # a due key waits for its quiet hour; later than this is overdue

OK, REFUSED, FAILED, EXTERNAL, RETRY, BUSY = 0, 1, 2, 3, 4, 75

# `list` prints only these fixed words and whole numbers, never a stored string.
STATE_TEXT = {'active': 'active', 'disabled': 'disabled', 'deleting': 'deleting'}
RESULT_TEXT = {text: text for text in (
    'ok', 'enabled', 'disabled', 'delete pending', 'failed: the app did not come back', 'failed: rotation did not finish',
    'failed: the backup did not finish', 'stopped: value changed outside Haven', 'waiting: Canvas was not ready')}


CHECK_TEXT = {'shared': 'is the same key in more than one persona', 'infrastructure': "is one of Haven's own keys, inside a persona",
              'changed': 'is not the key Haven manages', 'unreadable': 'could not be checked'}
EXPIRY_TEXT = {'date': 'date recorded', 'never': 'never expires', 'failed': 'failed', 'unreachable': 'failed'}


def count(value):
    """A whole number as text, or '-'."""
    return '%d' % value if isinstance(value, int) and not isinstance(value, bool) else '-'


class Refusal(Exception):
    """An expected refusal. The message never carries a value."""


class Failed(Exception):
    """A provider or host step failed. The message never carries a value.

    retry=True means a later step is left to finish and the same command (or
    recover) runs it.
    """

    def __init__(self, message, retry=False):
        super().__init__(message)
        self.retry = retry


class NotReady(Failed):
    """Canvas is stopped, unreachable or busy. Every key stays as it is; try again later."""


class ProfileGone(Refusal):
    """A named profile's directory no longer exists."""


class ExternalChange(Exception):
    """The managed value was changed outside Haven."""


class Killed(BaseException):
    """Raised by test checkpoints to stand for a killed process. Never caught here."""


# --- Output ------------------------------------------------------------------

class Scrubber:
    """Hides every secret value this process has seen, wherever it would be printed.

    It remembers only SHA-256 digests of value-like tokens (8 or more of
    A-Z a-z 0-9 _ -), so the scrubber itself never holds a value, and it hides a
    token wherever the digest matches. Anything shaped like an OpenRouter key is
    hidden too, even one this process never saw.
    """

    TOKEN = re.compile(r'[A-Za-z0-9_-]{8,}')

    def __init__(self):
        self.digests = set()

    @staticmethod
    def digest(token):
        return hashlib.sha256(token.encode('utf-8')).hexdigest()

    def add(self, value):
        for token in self.TOKEN.findall(value or ''):
            self.digests.add(self.digest(token))

    def clean(self, text):
        text = self.TOKEN.sub(lambda m: '[hidden]' if self.digest(m.group()) in self.digests else m.group(), text)
        return KEY_VALUE.sub('[hidden]', text)


SCRUB = Scrubber()


def say(message, stream=None):
    (stream or sys.stdout).write(SCRUB.clean(str(message)) + '\n')
    (stream or sys.stdout).flush()


# --- Device key and store ------------------------------------------------------

def load_persona_keys():
    spec = importlib.util.spec_from_file_location('persona_keys', os.path.join(HERE, 'persona-keys.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_device_key():
    """The Pi OTP key through the existing persona-keys.py reader. Never printed."""
    keys = load_persona_keys()
    try:
        return keys.read_device_key()
    except keys.KeyError_ as exc:
        raise Refusal(str(exc)) from None


def derive_store_key(device_key):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=STORE_INFO).derive(device_key)


def associated_data(kind, name):
    return f'{FORMAT}\0{kind}\0{name}'.encode('ascii')


def seal(key, kind, name, data):
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(NONCE_BYTES)
    plain = json.dumps(data, sort_keys=True).encode('utf-8')
    sealed = AESGCM(key).encrypt(nonce, plain, associated_data(kind, name))
    return f'{FORMAT} {nonce.hex()} {sealed.hex()}\n'.encode('ascii')


def unseal(key, kind, name, record):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        match = re.fullmatch(re.escape(FORMAT) + r' ([0-9a-f]{24}) ([0-9a-f]{32,})\n', record.decode('ascii'))
    except UnicodeDecodeError:
        match = None
    if not match:
        raise Refusal('Invalid secret record.')
    try:
        plain = AESGCM(key).decrypt(bytes.fromhex(match.group(1)), bytes.fromhex(match.group(2)),
                                    associated_data(kind, name))
    except InvalidTag:
        raise Refusal('A secret record could not be opened with this device key.') from None
    return json.loads(plain)


O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class Store:
    """Encrypted records in a root-only directory, opened without following links."""

    def __init__(self, path=None, device_key_reader=None, owner_uid=None):
        self.path = path or STORE
        self.read_device_key = device_key_reader or read_device_key
        self.owner = ROOT_UID if owner_uid is None else owner_uid
        self._key = None

    def key(self):
        if self._key is None:
            self._key = derive_store_key(self.read_device_key())
        return self._key

    @contextlib.contextmanager
    def directory(self, create=False):
        try:
            fd = os.open(self.path, O_DIR)
        except FileNotFoundError:
            if not create:
                yield None
                return
            parent = os.path.dirname(self.path)
            info = os.lstat(parent)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != self.owner or info.st_mode & 0o022:
                raise Refusal('The secret store parent must be controlled by root.') from None
            old = os.umask(0o077)
            try:
                os.mkdir(self.path, 0o700)
            finally:
                os.umask(old)
            os.chown(self.path, self.owner, os.getegid() if TEST_MODE else 0)
            fd = os.open(self.path, O_DIR)
        except OSError:
            raise Refusal('The secret store is not a plain directory.') from None
        try:
            info = os.fstat(fd)
            if info.st_uid != self.owner or stat.S_IMODE(info.st_mode) != 0o700:
                raise Refusal('The secret store must be root:root 0700.')
            yield fd
        finally:
            os.close(fd)

    @staticmethod
    def check(kind, name):
        pattern = {'reminder': REMINDER_NAME, 'service': SERVICE_NAME}.get(kind, SECRET_NAME)
        if kind not in ('secret', 'pending', 'reminder', 'health', 'service') or not pattern.fullmatch(name):
            raise Refusal('Unknown secret.')
        return f'{name}.{kind}'

    def get(self, kind, name):
        file = self.check(kind, name)
        with self.directory() as dfd:
            if dfd is None:
                return None
            try:
                fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=dfd)
            except FileNotFoundError:
                return None
            except OSError:
                raise Refusal('A secret file is not a plain file.') from None
            with os.fdopen(fd, 'rb') as handle:
                info = os.fstat(handle.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != self.owner
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > MAX_RECORD):
                    raise Refusal('A secret file is linked, wrongly owned or not 0600.')
                record = handle.read(MAX_RECORD + 1)
        data = unseal(self.key(), kind, name, record)
        SCRUB.add(data.get('value'))
        for sub in ('new', 'old'):
            if isinstance(data.get(sub), dict):
                SCRUB.add(data[sub].get('value'))
        return data

    def put(self, kind, name, data):
        file = self.check(kind, name)
        record = seal(self.key(), kind, name, data)
        tmp = f'.tmp-{os.getpid()}-{os.urandom(4).hex()}'
        with self.directory(create=True) as dfd:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
            try:
                with os.fdopen(fd, 'wb') as handle:
                    handle.write(record)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.rename(tmp, file, src_dir_fd=dfd, dst_dir_fd=dfd)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp, dir_fd=dfd)
                raise
            os.fsync(dfd)

    def delete(self, kind, name):
        file = self.check(kind, name)
        with self.directory() as dfd:
            if dfd is None:
                return
            with contextlib.suppress(FileNotFoundError):
                os.unlink(file, dir_fd=dfd)
            os.fsync(dfd)

    def names(self, kind):
        with self.directory() as dfd:
            if dfd is None:
                return []
            found = []
            for entry in os.listdir(dfd):
                if entry.endswith('.' + kind) and (REMINDER_NAME if kind == 'reminder' else SECRET_NAME).fullmatch(
                        entry[:-len(kind) - 1]):
                    found.append(entry[:-len(kind) - 1])
            return sorted(found)


# --- Env file writer -------------------------------------------------------------

class Identity:
    """A persona's mapped owner on the host and its data directory."""

    def __init__(self, uid, gid, data_dir):
        self.uid, self.gid, self.data_dir = uid, gid, data_dir


class EnvFile:
    """One persona env file: a fixed destination, opened without following links.

    profile '' is the default profile (persona/.env), otherwise persona/profiles/<profile>/.env.
    """

    def __init__(self, persona, identity, destination='openrouter-persona', profile=''):
        if destination not in DESTINATIONS:
            raise Refusal('Unknown destination.')
        if profile and not PROFILE_NAME.fullmatch(profile):
            raise Refusal('Unknown profile.')
        self.below = ['profiles', profile] if profile else []
        table = DESTINATIONS[destination]
        self.variable = table['variable']
        self.pattern = GITHUB_VALUE if destination == 'github-persona' else KEY_VALUE
        self.parts = table['file']
        self.persona = persona
        self.identity = identity
        self.line = re.compile(rb'(?:export[ \t]+)?' + re.escape(self.variable.encode()) + rb'[ \t]*=')

    def _open_dir(self, below=None):
        """Walk to the file's directory one component at a time, never through a link."""
        below = self.below if below is None else below
        fd = os.open('/', O_DIR)
        try:
            names = [p for p in self.identity.data_dir.split('/') if p] + [f'{self.persona}_data', self.parts[0]]
            root = len(names) - 2          # root's own directory; everything below it is the persona's
            names += below
            for index, part in enumerate(names):
                try:
                    nxt = os.open(part, O_DIR, dir_fd=fd)
                except OSError as exc:
                    if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                        raise Refusal('A persona env path component is a link or not a directory.') from None
                    if exc.errno == errno.ENOENT:
                        if index > root + 1:
                            raise ProfileGone('The Hermes profile does not exist.') from None
                        raise Refusal('The persona env directory does not exist.') from None
                    raise
                os.close(fd)
                fd = nxt
                info = os.fstat(fd)
                if index == root and (info.st_uid != ROOT_UID or info.st_mode & 0o022):
                    raise Refusal('The persona data directory is not controlled by root.')
                if index > root and info.st_uid not in (self.identity.uid, ROOT_UID):
                    raise Refusal('The persona env directory has the wrong owner.')
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _read(self, dfd):
        """Return the file bytes, or None if absent. Refuse links, hard links, wrong owner."""
        name = self.parts[1]
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=dfd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENXIO, errno.EISDIR):
                raise Refusal('The persona env file is a symlink or not a regular file.') from None
            raise
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise Refusal('The persona env file is not a regular file.')
            if info.st_nlink != 1:
                raise Refusal('The persona env file is hard-linked.')
            if info.st_uid != self.identity.uid:
                raise Refusal('The persona env file has the wrong owner.')
            if info.st_size > MAX_ENV:
                raise Refusal('The persona env file is too large.')
            return handle.read(MAX_ENV + 1)

    def _find(self, data):
        """Return (index, value) of the managed line in split lines, or (None, None)."""
        lines = data.split(b'\n')
        hits = [i for i, line in enumerate(lines) if self.line.match(line.lstrip(b' \t'))]
        if not hits:
            return lines, None, None
        if len(hits) > 1:
            raise Refusal(f'{self.variable} appears more than once in the persona env file.')
        line = lines[hits[0]]
        simple = re.fullmatch(re.escape(self.variable.encode()) + rb'=(.*)', line.rstrip(b'\r'))
        if not simple:
            raise Refusal(f'{self.variable} is written in a form Haven will not edit.')
        value = simple.group(1)
        if len(value) >= 2 and value[:1] == value[-1:] and value[:1] in (b'"', b"'"):
            value = value[1:-1]
        try:
            return lines, hits[0], value.decode('ascii')
        except UnicodeDecodeError:
            raise Refusal(f'{self.variable} holds a value Haven cannot read.') from None

    def read_value(self):
        dfd = self._open_dir()
        try:
            data = self._read(dfd)
        finally:
            os.close(dfd)
        if data is None:
            return None
        value = self._find(data)[2]
        SCRUB.add(value)
        return value or None

    def restore(self, value, expect):
        """Put back a value read from this file earlier, whatever its form."""
        pattern, self.pattern = self.pattern, re.compile(r'[\x21-\x7e]+')
        try:
            self.replace(value, expect)
        finally:
            self.pattern = pattern

    def replace(self, value, expect):
        """Set the variable to value (None removes it) if it still holds expect.

        Every other line is kept byte for byte. The file is replaced atomically with
        the persona's owner and mode 0600.
        """
        if value is not None and not self.pattern.fullmatch(value):
            raise Refusal('The new key is not in the expected form.')
        dfd = self._open_dir()
        try:
            data = self._read(dfd)
            lines, index, current = self._find(data) if data is not None else ([b''], None, None)
            if (current or None) != expect:
                raise ExternalChange()
            if value is None:
                if index is not None:
                    del lines[index]
            else:
                new = self.variable.encode() + b'=' + value.encode('ascii')
                if index is not None:
                    lines[index] = new + (b'\r' if lines[index].endswith(b'\r') else b'')
                else:
                    if lines and lines[-1] == b'':
                        lines[-1:] = [new, b'']
                    else:
                        lines.append(new)
                        lines.append(b'')
            out = b'\n'.join(lines)
            tmp = f'.haven-{os.getpid()}-{os.urandom(4).hex()}.tmp'
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
            try:
                with os.fdopen(fd, 'wb') as handle:
                    os.fchown(handle.fileno(), self.identity.uid, self.identity.gid)
                    os.fchmod(handle.fileno(), 0o600)
                    handle.write(out)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.rename(tmp, self.parts[1], src_dir_fd=dfd, dst_dir_fd=dfd)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp, dir_fd=dfd)
                raise
            os.fsync(dfd)
        finally:
            os.close(dfd)


class PersonaEnv:
    """The managed variable in the persona's default profile and its named profiles.

    Values are handled as {profile: value or None}, with '' for the default profile.
    """

    def __init__(self, persona, identity, destination='openrouter-persona'):
        self.make = lambda profile: EnvFile(persona, identity, destination, profile)
        self.every_profile = DESTINATIONS[destination]['every_profile']

    def profiles(self):
        """Names of the persona's named profiles. A linked profile is refused: Hermes would read it, Haven would not."""
        try:
            dfd = self.make('')._open_dir(['profiles'])
        except ProfileGone:
            return []
        try:
            found = []
            for name in sorted(os.listdir(dfd)):
                if not PROFILE_NAME.fullmatch(name):
                    continue
                try:
                    mode = os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode
                except FileNotFoundError:
                    continue
                if stat.S_ISLNK(mode):
                    raise Refusal('A Hermes profile is a link.')
                if stat.S_ISDIR(mode):
                    found.append(name)
            if len(found) > MAX_PROFILES:
                raise Refusal(f'The persona has more than {MAX_PROFILES} Hermes profiles.')
            return found
        finally:
            os.close(dfd)

    def read(self, names):
        """{profile: value} for the given profiles. One that was removed meanwhile is left out."""
        values = {}
        for name in names:
            with contextlib.suppress(ProfileGone):
                values[name] = self.make(name).read_value()
        return values

    def targets(self):
        """Every place this secret goes, with its current value. The default profile is always one."""
        values = self.read([''] + self.profiles())
        return {name: value for name, value in values.items() if not name or value or self.every_profile}

    def write(self, value, old):
        """Set value in every place in old that still holds its old value."""
        for name, was in old.items():
            with contextlib.suppress(ProfileGone):
                self.make(name).replace(value, expect=was)

    def restore(self, value, old):
        """Put the old value back in every place that holds value. True if one did."""
        changed = False
        for name, now in self.read(old).items():
            if now == value and old[name] != value:
                self.make(name).restore(old[name], expect=value)
                changed = True
        return changed


# --- Stack env file (#572) ---------------------------------------------------------

def env_values(data):
    """(name, value) for each assignment in an env file."""
    for line in data.decode('ascii', 'replace').splitlines():
        match = re.fullmatch(r'\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*', line)
        if match:
            value = match[2]
            if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
                value = value[1:-1]
            yield match[1], value


def key_like(name, value):
    """True for a variable named like a credential that holds more than a placeholder."""
    return bool(KEY_NAMED.search(name)) and len(value) >= 16 and any(c.isdigit() for c in value)


class StackEnv(EnvFile):
    """RUNPOD_API_KEY in the root-owned stack env file. Every other line is kept."""

    def __init__(self, path, owner=None):
        self.variable = RUNPOD_VARIABLE
        self.line = re.compile(rb'(?:export[ \t]+)?' + RUNPOD_VARIABLE.encode() + rb'[ \t]*=')
        self.path = path
        self.owner = ROOT_UID if owner is None else owner

    def _load(self):
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        except OSError:
            raise Refusal('The stack env file is missing or not a plain file.') from None
        with os.fdopen(fd, 'rb') as handle:
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != self.owner
                    or info.st_mode & 0o022 or info.st_size > MAX_ENV):
                raise Refusal('The stack env file must be a root-owned regular file that only root can write.')
            return handle.read(MAX_ENV + 1), info

    def read_value(self):
        value = self._find(self._load()[0])[2]
        SCRUB.add(value)
        return value or None

    def replace(self, value, expect):
        """Set the variable (None removes it) if it still holds expect. Atomic, same mode and owner."""
        data, info = self._load()
        lines, index, current = self._find(data)
        if (current or None) != expect:
            raise ExternalChange()
        if value is None:
            if index is not None:
                del lines[index]
        else:
            new = self.variable.encode() + b'=' + value.encode('ascii')
            if index is not None:
                lines[index] = new
            elif lines and lines[-1] == b'':
                lines[-1:] = [new, b'']
            else:
                lines += [new, b'']
        tmp = f'{self.path}.haven-{os.getpid()}-{os.urandom(4).hex()}.tmp'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            with os.fdopen(fd, 'wb') as handle:
                os.fchown(handle.fileno(), info.st_uid, info.st_gid)
                os.fchmod(handle.fileno(), stat.S_IMODE(info.st_mode))
                handle.write(b'\n'.join(lines))
                handle.flush()
                os.fsync(handle.fileno())
            os.rename(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise

    def pod_id(self):
        found = re.findall(rb'(?m)^RUNPOD_POD_ID=["\']?([^"\'\r\n]*)', self._load()[0])
        value = found[-1].decode('ascii', 'replace') if found else ''
        return value if POD_ID.fullmatch(value) else None

    def setting(self, name):
        """A plain setting (never a secret) from the stack env file, or ''."""
        found = re.findall(rb'(?m)^' + name.encode() + rb'=["\']?([^"\'\r\n]*)', self._load()[0])
        return found[-1].decode('ascii', 'replace') if found else ''


# --- DNS token files (#573) ----------------------------------------------------------

class DnsTokenFiles:
    """HAVEN_TLS_TOKEN_FILE and, under userns-remap, the copy Caddy's mapped root reads.

    The running proxy has one of them bind-mounted by inode, so they are rewritten in place. The pending record
    holds the old and the new value before the first write, which makes a half-written file recoverable.
    """

    def __init__(self, path, mount=''):
        name = os.path.basename(path)
        if not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._-]{0,99}', name) or path != f'{TLS_TOKEN_DIR}/{name}':
            raise Refusal(f'HAVEN_TLS_TOKEN_FILE must name a file directly in {TLS_TOKEN_DIR}.')
        if mount and mount != f'{TLS_TOKEN_DIR}-mapped/{name}':
            raise Refusal('HAVEN_TLS_TOKEN_MOUNT is not the expected copy of the DNS token.')
        self.paths = [path] + ([mount] if mount else [])      # the last one is what Caddy reads

    @contextlib.contextmanager
    def _open(self, path, flags):
        try:
            dfd = os.open(os.path.dirname(path), O_DIR)
        except OSError:
            raise Refusal('The DNS token directory is missing or a link.') from None
        try:
            info = os.fstat(dfd)
            if info.st_uid != ROOT_UID or info.st_mode & 0o022:
                raise Refusal('The DNS token directory is not controlled by root.')
            try:
                fd = os.open(os.path.basename(path), flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, dir_fd=dfd)
            except OSError:
                raise Refusal('A DNS token file is missing, a link or not writable.') from None
        finally:
            os.close(dfd)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077 or info.st_size > 4096
                    or (path == self.paths[0] and info.st_uid != ROOT_UID)):
                raise Refusal('A DNS token file is linked, wrongly owned, too large or readable by others.')
            yield fd
        finally:
            os.close(fd)

    def _raw(self, path):
        with self._open(path, os.O_RDONLY) as fd:
            return os.pread(fd, 4097, 0)

    @staticmethod
    def _text(raw):
        value = raw.decode('ascii', 'replace').rstrip('\r\n')
        SCRUB.add(value)
        return value

    def values(self):
        return [self._text(self._raw(path)) for path in self.paths]

    def digest(self):
        """SHA-256 of the file Caddy reads, to compare with what the container sees. Never printed."""
        return hashlib.sha256(self._raw(self.paths[-1])).hexdigest()

    def _put(self, path, value, accept):
        with self._open(path, os.O_RDWR) as fd:
            raw = os.pread(fd, 4097, 0)
            if not accept(self._text(raw)):
                return False
            data = value.encode('ascii') + (b'\n' if raw.endswith(b'\n') else b'')
            if os.pwrite(fd, data, 0) != len(data):
                raise OSError('short write')
            os.ftruncate(fd, len(data))
            os.fsync(fd)
            return True

    def write(self, value, expect):
        for path in self.paths:
            if not self._put(path, value, lambda now: now == expect):
                raise ExternalChange()

    @staticmethod
    def torn(now, new, old):
        """True for what a power loss during a write can leave: one value cut short or with the other's tail."""
        return now not in (new, old) and any(now.startswith(v) or v.startswith(now) for v in (new, old))

    def restore(self, new, old):
        """Put old back in every file that holds new, or a half-written value. An outside value is left alone."""
        for path in self.paths:
            self._put(path, old, lambda now: now == new or self.torn(now, new, old))


# --- R2 backup credentials (#573) ----------------------------------------------------

class R2File:
    """The backup units' r2.env. The key ID and the secret change together, in one rename; other lines are kept.

    systemd copies the file for each unit when it starts, so a running backup keeps the pair it started with.
    """

    KEY, SECRET = 'AWS_ACCESS_KEY_ID', 'AWS_SECRET_ACCESS_KEY'

    def __init__(self, path=None):
        self.path = path or R2_ENV

    def _load(self):
        folder = os.path.dirname(self.path)
        try:
            info = os.lstat(folder)
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        except OSError:
            raise Refusal('The backup credentials are not in the system credential directory.') from None
        with os.fdopen(fd, 'rb') as handle:
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022:
                raise Refusal('The backup credential directory is not controlled by root.')
            info = os.fstat(handle.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != ROOT_UID
                    or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > 65536):
                raise Refusal('r2.env must be a regular file with mode 0600 that belongs to root.')
            return handle.read(), info

    @staticmethod
    def _field(data, name):
        found = re.findall(rb'(?m)^' + name.encode() + rb'=(.*)$', data)
        if len(found) != 1:
            raise Refusal(f'r2.env must set {name} exactly once.')
        return found[0].decode('ascii', 'replace').strip('\r').strip('"\'')

    def pair(self, data=None):
        data = self._load()[0] if data is None else data
        pair = [self._field(data, self.KEY), self._field(data, self.SECRET)]
        SCRUB.add(pair[1])
        if not CLOUDFLARE_ID.fullmatch(pair[0]) or not re.fullmatch(r'[0-9a-f]{64}', pair[1]) or b'\nAWS_SESSION_TOKEN=' in data:
            raise Refusal('r2.env does not hold the key pair of a Cloudflare R2 token.')
        return pair

    def bucket(self):
        """(account, jurisdiction, bucket) from the repository address."""
        found = R2_REPOSITORY.fullmatch(self._field(self._load()[0], 'RESTIC_REPOSITORY'))
        if not found:
            raise Refusal('RESTIC_REPOSITORY in r2.env is not a Cloudflare R2 address.')
        return found[1], found[2] or 'default', found[3]

    def replace(self, pair, expect):
        data, info = self._load()
        if self.pair(data) != expect:
            raise ExternalChange()
        for name, value in zip((self.KEY, self.SECRET), pair):
            data = re.sub(rb'(?m)^' + name.encode() + rb'=.*$', (name + '=' + value).encode('ascii'), data)
        tmp = f'{self.path}.haven-{os.getpid()}-{os.urandom(4).hex()}.tmp'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            with os.fdopen(fd, 'wb') as handle:
                os.fchown(handle.fileno(), info.st_uid, info.st_gid)
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.rename(tmp, self.path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        folder = os.open(os.path.dirname(self.path), O_DIR)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)


def r2_pair(ident, value):
    """R2's S3 key pair for a token: its ID, and the SHA-256 of its value."""
    secret = hashlib.sha256(value.encode('ascii')).hexdigest()
    SCRUB.add(secret)
    return [ident, secret]


# --- Agent Canvas (#600) --------------------------------------------------------------------

CANVAS_CONNECTION = 'Haven OpenRouter'     # the connection's display name; its id is recorded after creation
CANVAS_IDENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}')
# Runs inside the persona's own Canvas container as the persona's user, so nothing is opened on the network and
# Canvas's server key never leaves the container: this program reads it there and prints only the fields below.
# The request, with the provider key, arrives on standard input. The program text is fixed.
CANVAS_CLIENT = r'''
const fs = require("fs");
const done = (o) => { process.stdout.write(JSON.stringify(o)); process.exit(0); };
(async () => {
  const req = JSON.parse(fs.readFileSync(0, "utf8"));
  const key = fs.readFileSync("/persona/.openhands/agent-canvas/api-key.txt", "utf8").trim();
  const call = async (method, path, body) => {
    const r = await fetch("http://127.0.0.1:" + (process.env.AGENT_SERVER_PORT || "18000") + path, {
      method, redirect: "error", signal: AbortSignal.timeout(20000),
      headers: { "X-Session-API-Key": key, "content-type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body) });
    if (!r.ok) { await r.arrayBuffer(); const e = new Error("http"); e.http = r.status; throw e; }
    return r.json();
  };
  const base = "/api/llm/provider-connections";
  const brief = (c) => ({ id: String(c.id), name: String(c.display_name), updated: c.updated_at });
  if (req.op === "state") {
    const list = await call("GET", base);
    const running = await call("GET", "/api/conversations/count?status=running");
    done({ ok: true, running, connections: list.slice(0, 64).map(brief) });
  }
  if (req.op === "install") {
    const c = req.id ? await call("PATCH", base + "/" + encodeURIComponent(req.id), { api_key: req.key })
      : await call("POST", base, { display_name: req.name, provider: "openrouter", api_key: req.key });
    done({ ok: true, connection: brief(c) });
  }
  if (req.op === "refresh") {
    // Canvas copies a linked connection's key into its active settings. Replace that copy; the model stays.
    const s = await call("GET", "/api/settings");
    const llm = (s.agent_settings || {}).llm;
    if (llm && llm.provider_connection_id === req.id)
      await call("PATCH", "/api/settings", { agent_settings_diff: { llm: { api_key: req.key } } });
    done({ ok: true });
  }
  done({ ok: false, http: 0 });
})().catch((e) => done({ ok: false, http: e.http || 0 }));
'''


# --- Host (launcher, firewall identity) -----------------------------------------------

LAUNCHER = os.path.join(HERE, 'persona-hermes.sh')
PROVISION = os.path.join(HERE, 'provision-persona.sh')
USERNS_LIB = os.path.join(HERE, 'lib', 'userns-base.sh')
HAVEN_ENV_LIB = os.path.join(HERE, 'lib', 'haven-env.sh')
DOCKER = ['docker', '--host', 'unix:///var/run/docker.sock']
IDENTITY = re.compile(r'persona=([a-z][a-z0-9-]*) uid=([1-9][0-9][0-9]) gid=([1-9][0-9][0-9])'
                      r'(?: apps=[a-z][a-z0-9,-]*)?(?: internet=(?:true|false|lan|tailscale))? data_dir=(/.+)')


def clean_env():
    """The only environment any child process gets. No secret is ever in it."""
    return {'PATH': os.environ.get('PATH', '/usr/sbin:/usr/bin:/sbin:/bin'), 'LC_ALL': 'C'}


class Host:
    """The persona launcher, provisioner and Docker, as the tool uses them."""

    def __init__(self, settle=5, wait=60):
        self.settle, self.wait = settle, wait

    def run(self, argv, stdin=None, timeout=300, data=None):
        source = {'input': data} if data is not None else {'stdin': stdin if stdin is not None else subprocess.DEVNULL}
        try:
            result = subprocess.run(argv, capture_output=True, env=clean_env(), timeout=timeout, check=False, **source)
        except (OSError, subprocess.TimeoutExpired):
            raise Failed('A host command could not run.') from None
        return result

    def stack_env(self):
        result = self.run(['bash', '-c', 'source "$1" >/dev/null && printf %s "$HAVEN_STACK_ENV_FILE"', '_', HAVEN_ENV_LIB])
        path = result.stdout.decode('utf-8', 'replace')
        if result.returncode != 0 or not path.startswith('/'):
            raise Refusal('The stack env file could not be found.')
        return StackEnv(path)

    def backup_units(self):
        """(busy, last upload). The last upload is (start time, complete, failed), or None if systemd has no record."""
        busy, upload = False, None
        for unit in R2_UNITS:
            result = self.run(['systemctl', '--system', 'show', '--timestamp=unix', '-p', 'LoadState,ActiveState,Result,'
                               'ExecMainStatus,ExecMainStartTimestamp', '--', unit], timeout=30)
            state = dict(line.split('=', 1) for line in result.stdout.decode('ascii', 'replace').splitlines() if '=' in line)
            if result.returncode != 0 or state.get('LoadState') != 'loaded':
                raise Refusal('The system backup units are not installed, so the R2 token cannot be rotated.')
            busy = busy or state.get('ActiveState') not in ('inactive', 'failed')      # an unknown state counts as busy
            started = re.fullmatch(r'@([0-9]+)', state.get('ExecMainStartTimestamp', ''))
            if unit == R2_UPLOAD and started:
                good = state.get('Result') == 'success'
                upload = (int(started[1]), good and state.get('ExecMainStatus') == '0', not good)
        return busy, upload

    def restart_webui(self):
        """Recreate only Open WebUI, so it reads the stack env file again, and check it stays up."""
        script = ('set -euo pipefail; source "$1" >/dev/null; docker compose -p haven --env-file "$HAVEN_STACK_ENV_FILE" '
                  '--project-directory "$HAVEN_APP_DIR" -f "$HAVEN_APP_DIR/docker-compose.yml" up -d --no-deps open-webui')
        if self.run(['bash', '-c', script, '_', HAVEN_ENV_LIB], timeout=120).returncode != 0:
            raise Failed('Open WebUI could not be recreated.')
        time.sleep(self.settle)
        state = self.run(DOCKER + ['inspect', '--format', '{{.State.Running}} {{.State.Restarting}}', 'open-webui'],
                         timeout=60)
        if state.stdout.decode('ascii', 'replace').split() != ['true', 'false']:
            raise Failed('Open WebUI did not stay up.')

    def dns(self):
        """(token files, domain) when Caddy gets its certificates through a Cloudflare DNS token."""
        env = self.stack_env()
        if (env.setting('TLS_ENABLED').lower() not in ('1', 'yes', 'true')
                or (env.setting('TLS_VALIDATION') or 'dns') != 'dns'
                or (env.setting('ACME_DNS_PROVIDER') or 'cloudflare') != 'cloudflare'):
            raise Refusal('Haven does not use a Cloudflare DNS token for its certificates.')
        return DnsTokenFiles(env.setting('HAVEN_TLS_TOKEN_FILE'), env.setting('HAVEN_TLS_TOKEN_MOUNT')), env.setting('TLS_DOMAIN')

    def proxy_running(self):
        state = self.run(DOCKER + ['inspect', '--format', '{{.State.Running}}', 'haven-proxy'], timeout=60)
        word = state.stdout.decode('ascii', 'replace').strip()
        if state.returncode != 0 or word not in ('true', 'false'):
            raise Failed('The state of the proxy could not be read.', retry=True)
        return word == 'true'

    def proxy_digest(self):
        """SHA-256 of the token file as the proxy container sees it, or None."""
        result = self.run(DOCKER + ['exec', 'haven-proxy', 'sha256sum', '/run/secrets/cloudflare_dns_token'], timeout=60)
        match = re.match(rb'([0-9a-f]{64}) ', result.stdout)
        return match.group(1).decode('ascii') if result.returncode == 0 and match else None

    def proxy_reload(self):
        """Make Caddy read the token again, without dropping connections. --force: the config text is the same.

        Caddy can print a token it rejects, so its output is never shown.
        """
        return self.run(DOCKER + ['exec', 'haven-proxy', 'caddy', 'reload', '--force', '--config', '/etc/caddy/Caddyfile',
                                  '--adapter', 'caddyfile'], timeout=120).returncode == 0

    def identity(self, persona):
        result = self.run(['bash', PROVISION, persona, '--check'])
        match = IDENTITY.fullmatch(result.stdout.decode('utf-8', 'replace').strip())
        if result.returncode != 0 or not match or match.group(1) != persona:
            raise Refusal('The persona is not provisioned.')
        base = self.run(['bash', '-c', 'source "$1" && haven_userns_base', '_', USERNS_LIB])
        offset = base.stdout.decode('ascii', 'replace').strip()
        if base.returncode != 0 or not offset.isdigit():
            raise Refusal('The mapped-ID offset is invalid.')
        return Identity(int(match.group(2)) + int(offset), int(match.group(3)) + int(offset), match.group(4))

    def personas(self):
        """The declared personas, from root's own directory."""
        try:
            info = os.lstat(DECLARATIONS)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022:
                raise Refusal('The persona declarations are not a root-controlled directory.')
            names = sorted(name[:-4] for name in os.listdir(DECLARATIONS) if name.endswith('.env'))
        except FileNotFoundError:
            return []
        return [name for name in names if PERSONA_NAME.fullmatch(name) and name not in RESERVED]

    def apps(self, persona):
        """The apps a declared persona runs, from the declaration in root's own directory."""
        fd = os.open(os.path.join(DECLARATIONS, f'{persona}.env'), os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        with os.fdopen(fd, 'rb') as handle:
            found = re.search(rb'(?m)^PERSONA_APPS=([a-z0-9,-]*)$', handle.read(4096))
        return found[1].decode('ascii').split(',') if found else []

    def restart(self, persona, app):
        directory = DECLARATIONS
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022:
            raise Refusal('The persona declarations are not a root-controlled directory.')
        dfd = os.open(directory, O_DIR)
        try:
            try:
                fd = os.open(f'{persona}.env', os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
            except OSError:
                raise Refusal('The persona has no declaration.') from None
        finally:
            os.close(dfd)
        with os.fdopen(fd, 'rb') as declaration:
            info = os.fstat(declaration.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT_UID or info.st_mode & 0o022
                    or info.st_nlink != 1):
                raise Refusal('The persona declaration is not a root-controlled regular file.')
            if declaration.readline().rstrip(b'\n') != f'PERSONA_ID={persona}'.encode():
                raise Refusal('The persona declaration does not match its name.')
            # The buffered seek may not move the shared descriptor offset the child inherits.
            os.lseek(declaration.fileno(), 0, os.SEEK_SET)
            result = self.run(['bash', LAUNCHER, 'restart', app], stdin=declaration)
        if result.returncode != 0:
            tail = result.stderr.decode('utf-8', 'replace').strip().splitlines()[-3:]
            raise Failed(f'The persona launcher could not restart {app} (exit {result.returncode}). '
                         + ' | '.join(tail)[:400])

    def containers(self, persona, app):
        """The IDs of the app's running containers."""
        return self.run(DOCKER + ['ps', '--quiet', '--filter', f'label=com.docker.compose.project=haven-persona-{persona}',
                                  '--filter', f'label=com.docker.compose.service={app}',
                                  '--filter', 'status=running'], timeout=60).stdout.split()

    def canvas(self, persona, request):
        """One fixed request to the persona's Canvas. The answer is the persona's: the caller checks every field.

        NotReady means no usable answer, so a change may or may not have been made.
        """
        ids = self.containers(persona, 'canvas')
        if len(ids) != 1 or not re.fullmatch(rb'[0-9a-f]{12,64}', ids[0]):
            raise NotReady('Canvas is not running.')
        try:
            result = self.run(DOCKER + ['exec', '--interactive', ids[0].decode('ascii'), 'node', '-e', CANVAS_CLIENT],
                              data=json.dumps(request).encode('utf-8'), timeout=90)
            answer = json.loads(result.stdout) if result.returncode == 0 and len(result.stdout) <= MAX_RECORD else None
        except (Failed, ValueError, RecursionError):
            answer = None
        if not isinstance(answer, dict):
            raise NotReady('Canvas did not answer.')
        if answer.get('ok') is not True:
            code = answer.get('http')
            if isinstance(code, int) and 400 <= code < 500:
                raise Refusal(f'Canvas refused the request (HTTP {code}).')
            raise NotReady('Canvas did not answer.')
        return answer

    def running(self, persona, app):
        """True if the app's container is up and stays up for a short settle time."""
        deadline = time.monotonic() + self.wait
        while True:
            ids = self.containers(persona, app)
            if ids:
                time.sleep(self.settle)
                state = self.run(DOCKER + ['inspect', '--format', '{{.State.Running}} {{.State.Restarting}}',
                                           ids[0].decode('ascii', 'replace')], timeout=60)
                if state.stdout.decode().split() == ['true', 'false']:
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(2)


# --- OpenRouter ----------------------------------------------------------------------------

class ProviderError(Exception):
    """A provider call failed. The message never carries a value, URL or response body."""

    def __init__(self, message, missing=False, unreachable=False):
        super().__init__(message)
        self.missing = missing
        self.unreachable = unreachable


def expiry_day(stamp, provider):
    """A provider's time as YYYY-MM-DD (UTC), or None for no expiry."""
    if stamp is None:
        return None
    try:
        if not isinstance(stamp, str) or len(stamp) > 40:
            raise ValueError
        when = datetime.datetime.fromisoformat(stamp.replace('Z', '+00:00'))
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.timezone.utc)
        day = when.astimezone(datetime.timezone.utc).date().isoformat()
    except ValueError:
        day = ''
    if not REMINDER_DATE.fullmatch(day):
        raise ProviderError(f'{provider} sent an unreadable expiry date.')
    return day


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class OpenRouter:
    """Key management against the one fixed host, over verified HTTPS only."""

    BASE = 'https://openrouter.ai/api/v1'

    def __init__(self):
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()))

    def _call(self, method, path, bearer, body=None):
        data = None if body is None else json.dumps(body).encode('utf-8')
        request = urllib.request.Request(
            self.BASE + path, data=data, method=method,
            headers={'Authorization': 'Bearer ' + bearer, 'Accept': 'application/json',
                     'Content-Type': 'application/json', 'User-Agent': 'haven-secrets'})
        try:
            with self.opener.open(request, timeout=20) as response:
                raw = response.read(1024 * 1024)
        except urllib.error.HTTPError as exc:
            raise ProviderError(f'OpenRouter answered HTTP {exc.code}.', missing=exc.code == 404) from None
        except (urllib.error.URLError, OSError, ValueError):
            raise ProviderError('OpenRouter could not be reached.', unreachable=True) from None
        try:
            return json.loads(raw) if raw else {}
        except ValueError:
            raise ProviderError('OpenRouter sent an unreadable answer.') from None

    @staticmethod
    def _ident(value):
        if not isinstance(value, str) or not IDENT.fullmatch(value):
            raise ProviderError('OpenRouter sent an unexpected key identifier.')
        return value

    def verify_management(self, management):
        """A key that can list keys is a management key."""
        self._call('GET', '/keys', management)

    def workspace_of(self, management, ident):
        """The workspace a key is in, or None when OpenRouter no longer has the key."""
        try:
            answer = self._call('GET', f'/keys/{self._ident(ident)}', management)
        except ProviderError as exc:
            if exc.missing:
                return None
            raise
        data = answer.get('data') if isinstance(answer, dict) else None
        found = data.get('workspace_id') if isinstance(data, dict) else None
        if not isinstance(found, str) or not WORKSPACE.fullmatch(found):
            raise ProviderError("OpenRouter did not report the key's workspace.")
        return found

    def create_key(self, management, label, limit, expires_at, workspace=None):
        """Without a workspace, OpenRouter puts the key in the default one."""
        body = {'name': label, 'limit': limit, 'limit_reset': 'monthly', 'expires_at': expires_at}
        if workspace:
            body['workspace_id'] = workspace
        answer = self._call('POST', '/keys', management, body)
        value = answer.get('key') if isinstance(answer, dict) else None
        data = answer.get('data') if isinstance(answer, dict) else None
        if not isinstance(value, str) or not KEY_VALUE.fullmatch(value) or not isinstance(data, dict):
            raise ProviderError('OpenRouter sent an unexpected answer.')
        SCRUB.add(value)
        return value, self._ident(data.get('hash'))

    def test_key(self, value):
        answer = self._call('GET', '/key', value)
        data = answer.get('data') if isinstance(answer, dict) else None
        if not isinstance(data, dict) or data.get('is_provisioning_key') is True:
            raise ProviderError('OpenRouter did not accept the new key.')

    def key_expiry(self, value):
        """The key's own expiry as YYYY-MM-DD (UTC), or None when OpenRouter says it never expires.

        A missing field or an unreadable time is an error, never a guess.
        """
        answer = self._call('GET', '/key', value)
        data = answer.get('data') if isinstance(answer, dict) else None
        if not isinstance(data, dict) or 'expires_at' not in data:
            raise ProviderError('OpenRouter did not report an expiry date.')
        return expiry_day(data['expires_at'], 'OpenRouter')

    def set_disabled(self, management, ident, disabled):
        self._call('PATCH', f'/keys/{self._ident(ident)}', management, {'disabled': bool(disabled)})

    def delete_key(self, management, ident):
        try:
            self._call('DELETE', f'/keys/{self._ident(ident)}', management)
        except ProviderError as exc:
            if not exc.missing:
                raise

    def find_by_label(self, management, label, workspace=None):
        """Without a workspace, OpenRouter lists only the default one."""
        found, offset, where = [], 0, f'&workspace_id={workspace}' if workspace else ''
        for _ in range(20):
            answer = self._call('GET', f'/keys?offset={offset}{where}', management)
            rows = answer.get('data') if isinstance(answer, dict) else None
            if not isinstance(rows, list) or not rows:
                break
            found += [self._ident(r.get('hash')) for r in rows if isinstance(r, dict) and r.get('name') == label]
            offset += len(rows)
        return found


class RunPod:
    """One read-only query against the one fixed host, the same one doctor.sh makes."""

    URL = 'https://api.runpod.io/graphql'

    def __init__(self):
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()))

    def test_key(self, value, pod):
        query = 'query { pod(input: {podId: "%s"}) { id } }' % pod
        request = urllib.request.Request(
            self.URL, data=json.dumps({'query': query}).encode('utf-8'), method='POST',
            headers={'Authorization': 'Bearer ' + value, 'Content-Type': 'application/json',
                     'User-Agent': 'haven-secrets'})
        try:
            with self.opener.open(request, timeout=20) as response:
                answer = json.loads(response.read(1024 * 1024))
        except urllib.error.HTTPError as exc:
            raise ProviderError(f'RunPod answered HTTP {exc.code}.') from None
        except (urllib.error.URLError, OSError, ValueError):
            raise ProviderError('RunPod could not be reached or sent an unreadable answer.') from None
        data = answer.get('data') if isinstance(answer, dict) else None
        if not isinstance(data, dict) or not isinstance(data.get('pod'), dict):
            raise ProviderError('RunPod did not accept the key for the configured pod.')


class GitHub:
    """Fixed calls to the one fixed host: sign-in, repository reach and credential revocation."""

    BASE = 'https://api.github.com'

    def __init__(self):
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()))

    def _call(self, path, bearer=None, body=None):
        headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'haven-secrets',
                   'X-GitHub-Api-Version': '2022-11-28'}
        if bearer:
            headers['Authorization'] = 'Bearer ' + bearer
        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        request = urllib.request.Request(self.BASE + path, data=data, headers=headers,
                                         method='GET' if data is None else 'POST')
        try:
            with self.opener.open(request, timeout=20) as response:
                response.read(1024 * 1024)
                return response.headers
        except urllib.error.HTTPError as exc:
            raise ProviderError(f'GitHub answered HTTP {exc.code}.', missing=exc.code == 404) from None
        except (urllib.error.URLError, OSError, ValueError):
            raise ProviderError('GitHub could not be reached.', unreachable=True) from None

    def check(self, value, repositories):
        """The token's expiry date (None if it has none) after it signs in and reaches every repository."""
        headers = self._call('/user', value)
        for repository in repositories:
            try:
                self._call('/repos/' + repository, value)
            except ProviderError as exc:
                raise ProviderError(f'The token cannot reach {repository}. {exc}') from None
        day = (headers.get('GitHub-Authentication-Token-Expiration') or '')[:10]
        return day if REMINDER_DATE.fullmatch(day) and valid_date(day) else None

    def revoke(self, value):
        self._call('/credentials/revoke', body={'credentials': [value]})


class Cloudflare:
    """Account tokens on the one fixed host, for one account and one zone. Offers what Manager needs of a provider.

    The new token's permissions come only from DNS_PERMISSIONS and the zone only from the host's own record.
    """

    BASE = 'https://api.cloudflare.com/client/v4'
    permissions, scope = DNS_PERMISSIONS, ZONE_SCOPE
    CHECK = 'haven token check'
    tries, pause = 6, 5         # a new token can take some seconds to work everywhere

    def __init__(self, account, zone, domain=''):
        if not CLOUDFLARE_ID.fullmatch(account or '') or not CLOUDFLARE_ID.fullmatch(zone or ''):
            raise Refusal('The Cloudflare account and zone IDs are 32 lowercase hexadecimal characters each.')
        self.tokens, self.zone, self.domain, self.expires = f'/accounts/{account}/tokens', zone, domain, None
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()))

    def _call(self, method, path, bearer, body=None):
        request = urllib.request.Request(
            self.BASE + path, data=None if body is None else json.dumps(body).encode('utf-8'), method=method,
            headers={'Authorization': 'Bearer ' + bearer, 'Accept': 'application/json',
                     'Content-Type': 'application/json', 'User-Agent': 'haven-secrets'})
        try:
            with self.opener.open(request, timeout=20) as response:
                answer = json.loads(response.read(4 * 1024 * 1024))
        except urllib.error.HTTPError as exc:
            raise ProviderError(f'Cloudflare answered HTTP {exc.code}.', missing=exc.code == 404) from None
        except (urllib.error.URLError, OSError, ValueError):
            raise ProviderError('Cloudflare could not be reached or sent an unreadable answer.', unreachable=True) from None
        if not isinstance(answer, dict) or answer.get('success') is not True:
            raise ProviderError('Cloudflare did not accept the request.')
        return answer.get('result')

    def _rows(self, method, path, bearer):
        rows = self._call(method, path, bearer)
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ProviderError('Cloudflare sent an unexpected answer.')
        return rows

    @staticmethod
    def _ident(row):
        value = row.get('id') if isinstance(row, dict) else None
        if not isinstance(value, str) or not CLOUDFLARE_ID.fullmatch(value):
            raise ProviderError('Cloudflare sent an unexpected identifier.')
        return value

    def _active(self, value):
        found = self._call('GET', self.tokens + '/verify', value)
        if not isinstance(found, dict) or found.get('status') != 'active':
            raise ProviderError('Cloudflare does not report the token as active.')
        return found

    def verify_management(self, management):
        """The token's expiry day (None if it has none), after it proves it can list the account's tokens."""
        found = self._active(management)
        self._rows('GET', self.tokens + '?page=1&per_page=50', management)
        return expiry_day(found.get('expires_on'), 'Cloudflare')

    def _own_token(self, management):
        """The management token's own record, reduced to what an update sends back."""
        ident = self._ident(self._active(management))
        row = self._call('GET', f'{self.tokens}/{ident}', management)
        try:
            same = {'name': row['name'], 'policies': [
                {'effect': p['effect'], 'resources': p['resources'],
                 'permission_groups': sorted(({'id': self._ident(g)} for g in p['permission_groups']), key=lambda g: g['id'])}
                for p in row['policies']]}
            same.update({k: row[k] for k in ('condition', 'not_before') if row.get(k)})
            found = row['id']
        except (KeyError, TypeError, AttributeError):
            raise ProviderError('Cloudflare sent an unexpected answer.') from None
        if found != ident or not same['policies']:
            raise ProviderError('Cloudflare sent an unexpected answer.')
        return ident, same

    def extend_management(self, management, expires_at):
        """Change only the management token's expiry date, and prove that nothing else changed. Returns the new day."""
        ident, before = self._own_token(management)
        self._call('PUT', f'{self.tokens}/{ident}', management, dict(before, expires_on=expires_at, status='active'))
        for left in reversed(range(self.tries)):      # the change can take some seconds to show everywhere
            day = self.verify_management(management)
            if day == expires_at[:10] and self._own_token(management) == (ident, before):
                return day
            if left:
                time.sleep(self.pause)
        raise ProviderError('Cloudflare did not renew the management token as asked. Check it at Cloudflare.')

    def policy(self, management):
        """The fixed template, with the permission names looked up as Cloudflare's IDs."""
        groups = self._rows('GET', self.tokens + '/permission_groups', management)
        idents = []
        for name in self.permissions:
            hits = [g for g in groups if g.get('name') == name and g.get('scopes') == [self.scope]]
            if len(hits) != 1:
                raise ProviderError('Cloudflare does not list the expected permissions.')
            idents.append(self._ident(hits[0]))
        return {'effect': 'allow', 'permission_groups': [{'id': i} for i in idents],
                'resources': {f'{self.scope}.{self.target()}': '*'}}

    def target(self):
        return self.zone

    def workspace_of(self, _management, _ident):
        return None      # Cloudflare has no workspaces

    def create_key(self, management, label, _limit, expires_at, workspace=None):
        policy = self.policy(management)
        made = self._call('POST', self.tokens, management, {'name': label, 'policies': [policy], 'expires_on': expires_at})
        value = made.get('value') if isinstance(made, dict) else None
        if not isinstance(value, str) or not CLOUDFLARE_VALUE.fullmatch(value):
            raise ProviderError('Cloudflare sent an unexpected answer.')
        SCRUB.add(value)
        # The token must grant exactly the template. Otherwise the caller deletes it by its label.
        got = made.get('policies')
        got = got[0] if isinstance(got, list) and len(got) == 1 and isinstance(got[0], dict) else {}
        if (got.get('effect') != 'allow' or got.get('resources') != policy['resources']
                or sorted(self._ident(g) for g in got.get('permission_groups') or [])
                != sorted(g['id'] for g in policy['permission_groups'])):
            raise ProviderError('Cloudflare made a token that differs from the template.')
        self.expires = expires_at[:10]
        return value, self._ident(made)

    def test_key(self, value):
        """The token is active, finds the zone the way Caddy does, and can add and remove a record."""
        for left in reversed(range(self.tries)):
            try:
                return self._test(value)
            except ProviderError:
                if not left:
                    raise
            time.sleep(self.pause)

    def _test(self, value):
        self._active(value)
        zone = self._call('GET', f'/zones/{self.zone}', value)
        name = zone.get('name') if isinstance(zone, dict) else None
        if not isinstance(name, str) or not re.fullmatch(r'[a-z0-9.-]{3,253}', name):
            raise ProviderError('Cloudflare sent an unexpected zone.')
        if self.domain != name and not self.domain.endswith('.' + name):
            raise ProviderError('The recorded Cloudflare zone does not hold TLS_DOMAIN.')
        if [z.get('id') for z in self._rows('GET', f'/zones?name={name}', value)] != [self.zone]:
            raise ProviderError('The token does not find the zone by its name.')
        records, record = f'/zones/{self.zone}/dns_records', f'_haven-token-check.{self.domain}'
        # A record that an interrupted check left behind goes first.
        for row in self._rows('GET', f'{records}?type=TXT&name={record}', value):
            if row.get('name') == record and self.CHECK in str(row.get('content')):
                self._call('DELETE', f'{records}/{self._ident(row)}', value)
        made = self._call('POST', records, value, {'type': 'TXT', 'name': record, 'content': f'"{self.CHECK}"', 'ttl': 60})
        self._call('DELETE', f'{records}/{self._ident(made)}', value)

    def delete_key(self, management, ident):
        try:
            self._call('DELETE', f'{self.tokens}/{self._ident({"id": ident})}', management)
        except ProviderError as exc:
            if not exc.missing:
                raise

    def find_by_label(self, management, label, workspace=None):
        found = []
        for page in range(1, 41):
            rows = self._rows('GET', f'{self.tokens}?page={page}&per_page=50', management)
            found += [self._ident(r) for r in rows if r.get('name') == label]
            if not rows:
                return found
        raise ProviderError('The Cloudflare account has too many tokens to search.')


def s3_headers(host, path, query, key, secret, stamp, region='auto'):
    """The headers of a GET without a body, signed with AWS Signature Version 4."""
    scope, empty = f'{stamp[:8]}/{region}/s3/aws4_request', hashlib.sha256(b'').hexdigest()
    signed = 'host;x-amz-content-sha256;x-amz-date'
    canonical = f'GET\n{path}\n{query}\nhost:{host}\nx-amz-content-sha256:{empty}\nx-amz-date:{stamp}\n\n{signed}\n{empty}'
    text = f'AWS4-HMAC-SHA256\n{stamp}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}'
    mac = ('AWS4' + secret).encode()
    for part in (*scope.split('/'), text):
        mac = hmac.new(mac, part.encode(), hashlib.sha256).digest()
    return {'x-amz-content-sha256': empty, 'x-amz-date': stamp, 'Authorization':
            f'AWS4-HMAC-SHA256 Credential={key}/{scope}, SignedHeaders={signed}, Signature={mac.hex()}'}


class R2Tokens(Cloudflare):
    """Account tokens for the one backup bucket. The bucket comes only from r2.env."""

    permissions, scope = R2_PERMISSIONS, R2_SCOPE
    tries = 12

    def __init__(self, account, zone, jurisdiction, bucket):
        super().__init__(account, zone)
        self.account, self.jurisdiction, self.bucket = account, jurisdiction, bucket

    def target(self):
        return f'{self.account}_{self.jurisdiction}_{self.bucket}'

    def check_current(self, management, ident):
        """Refuse unless the token in use is this account's and may already write and delete, so nothing is widened."""
        try:
            policies = self._call('GET', f'{self.tokens}/{self._ident({"id": ident})}', management)['policies']
            names = {g['name'] for p in policies for g in p['permission_groups'] if p['effect'] == 'allow'}
            denied = any(p['effect'] != 'allow' for p in policies)
        except ProviderError as exc:
            if not exc.missing:
                raise
            raise Refusal('The backup token in use is not an account token of the recorded Cloudflare account.') from None
        except (KeyError, TypeError):
            raise ProviderError('Cloudflare sent an unexpected answer.') from None
        if denied or not names & {*R2_PERMISSIONS, 'Workers R2 Storage Write'}:
            raise Refusal('The backup token in use cannot write and delete, and Haven does not make a wider one.')

    def _test(self, value):
        """The token is active and its key pair can list the bucket."""
        self._list(*r2_pair(self._ident(self._active(value)), value))

    def _list(self, key, secret):
        """One S3 ListObjectsV2 request for one name."""
        host = f'{self.account}{"" if self.jurisdiction == "default" else "." + self.jurisdiction}.r2.cloudflarestorage.com'
        path, query = f'/{self.bucket}', 'list-type=2&max-keys=1'
        headers = s3_headers(host, path, query, key, secret, time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()))
        request = urllib.request.Request(f'https://{host}{path}?{query}', headers=dict(headers, **{'User-Agent': 'haven-secrets'}))
        try:
            with self.opener.open(request, timeout=20) as response:
                if b'<ListBucketResult' not in response.read(65536):
                    raise ProviderError('R2 sent an unexpected answer.')
        except urllib.error.HTTPError as exc:
            raise ProviderError(f'R2 answered HTTP {exc.code}.') from None
        except (urllib.error.URLError, OSError, ValueError):
            raise ProviderError('R2 could not be reached.', unreachable=True) from None


PROVIDERS = {'openrouter': OpenRouter}


def github_secret(persona):
    return f'github-persona-{persona}'


def revoke_old(manager, name, github):
    """Revoke superseded tokens Haven held, unless another persona's record still uses one. True if none is left."""
    entry = manager.store.get('secret', name)
    if not entry or not entry.get('revoke'):
        return True
    in_use = set()
    for other in manager.store.names('secret'):
        if other.startswith('github-persona-'):
            in_use.add((manager.store.get('secret', other) or {}).get('value'))
    left = []
    for token in entry['revoke']:
        if token in in_use:
            continue
        SCRUB.add(token)
        try:
            github.revoke(token)
        except ProviderError:
            left.append(token)
    entry['revoke'] = left
    if left or entry.get('value'):
        manager.store.put('secret', name, entry)
    else:
        manager.store.delete('secret', name)      # a deleted persona's record, fully revoked
    return not left


def set_github(manager, persona, value, preset, repositories, github, take_over=False):
    """Test, install, restart, revoke the old one. Under the persona apply lock."""
    manager.check_persona(persona)
    if preset not in PRESETS:
        raise Refusal('Choose the read or the code preset.')
    repositories = sorted(set(repositories))
    if not 0 < len(repositories) <= MAX_REPOS or not all(REPOSITORY.fullmatch(r) for r in repositories):
        raise Refusal(f'Name 1 to {MAX_REPOS} repositories as owner/name.')
    name = github_secret(persona)
    env = PersonaEnv(persona, manager.host.identity(persona), 'github-persona')
    entry = manager.store.get('secret', name) or {}
    held, current = entry.get('value'), env.targets()
    foreign = any(v and v not in (held, value) for v in current.values())
    if held and foreign and not take_over:
        raise ExternalChange()
    try:
        expires = github.check(value, repositories)
    except ProviderError as exc:
        raise Refusal(f'The token was not accepted; nothing was changed. {exc}') from None
    app = DESTINATIONS['github-persona']['app']
    try:
        env.write(value, current)
    except Exception:
        env.restore(value, current)
        raise
    ok = False
    try:
        manager.host.restart(persona, app)
        ok = manager.host.running(persona, app)
    except (Failed, Refusal):
        ok = False
    if not ok:
        env.restore(value, current)
        with contextlib.suppress(Failed, Refusal):
            manager.host.restart(persona, app)
        raise Failed('Hermes did not come back with the new token. The old value was put back.')
    old = [t for t in entry.get('revoke', []) + [held] if t and t != value]
    manager.store.put('secret', name, {
        'value': value, 'stored': int(manager.clock()), 'preset': preset, 'repos': repositories,
        'expiry': 'date' if expires else 'never', 'expires': expires, 'revoke': sorted(set(old))})
    revoked = revoke_old(manager, name, github)
    return {'held': bool(held), 'foreign': foreign, 'revoked': revoked}


def set_runpod(manager, value, provider):
    """Test, write, recreate Open WebUI; put the old value back if it does not come back. Under the lock."""
    env = manager.host.stack_env()
    pod = env.pod_id()
    if not pod:
        raise Refusal('RUNPOD_POD_ID is not set in the stack env file, so the key cannot be tested.')
    try:
        provider.test_key(value, pod)
    except ProviderError as exc:
        raise Failed(f'The key was not accepted; nothing was changed. {exc}') from None
    old = env.read_value()
    env.replace(value, expect=old)
    try:
        manager.host.restart_webui()
    except Failed as exc:
        env.replace(old, expect=value)
        with contextlib.suppress(Failed):
            manager.host.restart_webui()
        raise Failed(f'{exc} The old key was put back.') from None
    manager.store.put('secret', RUNPOD_SECRET, {'value': value, 'stored': int(manager.clock())})


# --- Rotation --------------------------------------------------------------------------------

APP_PREFIX = {'hermes': 'openrouter-persona-', 'canvas': 'openrouter-canvas-'}


def app_of(name):
    """(app, persona) for a persona's OpenRouter record name, else (None, None)."""
    for app, prefix in APP_PREFIX.items():
        if name.startswith(prefix):
            return app, name[len(prefix):]
    return None, None


def valid_date(text):
    try:
        datetime.date.fromisoformat(text)
    except ValueError:
        return False
    return True


def now_iso(epoch):
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class Manager:
    """Create, rotate, disable, enable and delete a persona's key, restart-safe.

    A pending record in the store holds the new and old values before any env file
    is written. recover() reads those env files to decide whether to finish or undo,
    so a kill at any point leaves exactly one working key.
    """

    app = 'hermes'
    label = 'haven-'

    def __init__(self, store, provider, host, clock=time.time, checkpoint=None):
        self.store, self.provider, self.host, self.clock = store, provider, host, clock
        self.checkpoint = checkpoint or (lambda step: None)

    # -- helpers
    def secret(self, persona):
        return APP_PREFIX[self.app] + persona

    def management(self):
        data = self.store.get('secret', MANAGEMENT['openrouter'])
        if not data:
            raise Refusal('No OpenRouter management key is stored. Run set-management first.')
        return data['value']

    @staticmethod
    def check_persona(persona):
        if not PERSONA_NAME.fullmatch(persona or '') or persona in RESERVED:
            raise Refusal('Use a non-reserved lowercase persona name.')

    def env(self, persona):
        return PersonaEnv(persona, self.host.identity(persona))

    @staticmethod
    def old_values(pending):
        """{profile: value} before the rotation. A record from before named profiles has the default one only."""
        old = pending.get('old') or {}
        return {'': old.get('value') or None, **(old.get('profiles') or {})}

    def record_result(self, persona, text):
        entry = self.store.get('secret', self.secret(persona))
        if entry:
            entry['result'] = text
            entry['result_at'] = int(self.clock())
            self.store.put('secret', self.secret(persona), entry)

    def app_ok(self, persona):
        return self.host.running(persona, DESTINATIONS['openrouter-persona']['app'])

    def restart(self, persona):
        self.host.restart(persona, DESTINATIONS['openrouter-persona']['app'])

    def try_delete(self, management, ident):
        if ident:
            self.provider.delete_key(management, ident)

    # -- recovery
    def recover(self, persona):
        """Finish or undo an interrupted rotation. Returns a text, or None if none was pending."""
        self.check_persona(persona)
        secret = self.secret(persona)
        pending = self.store.get('pending', secret)
        if not pending:
            return None
        management = self.management()
        step, old = pending['step'], pending.get('old')
        if step == 'creating':
            # The key may exist at the provider without its value being recorded.
            for ident in self.provider.find_by_label(management, pending['label'], pending.get('workspace')):
                self.provider.delete_key(management, ident)
            self.store.delete('pending', secret)
            return 'undone: an unfinished new key was removed'
        if step == 'committed':
            self.try_delete(management, old.get('ident'))
            self.store.delete('pending', secret)
            return 'finished: the old key was removed'
        return self.recover_written(persona, pending)

    def recover_written(self, persona, pending):
        """Finish or undo from what the env files hold now."""
        new = pending['new']
        before = self.old_values(pending)
        current = self.env(persona).read(before)
        written = [name for name, value in current.items() if value == new['value']]
        changed = [name for name, value in current.items() if value not in (new['value'], before[name])]
        if changed:
            # Something else is in a file: leave it, and take the new key out of any other file.
            self.undo(persona, pending, restore=bool(written))
            self.record_result(persona, 'stopped: value changed outside Haven')
            return 'stopped: the value was changed outside Haven'
        if len(written) < len(current):
            self.undo(persona, pending, restore=bool(written))
            return 'undone: the old key stays in use'
        ok = False
        try:
            self.restart(persona)
            ok = self.app_ok(persona)
        except (Failed, ProviderError):
            ok = False
        if ok:
            self.commit(persona, pending)
            return 'finished: the new key is in use'
        self.undo(persona, pending, restore=True)
        return 'undone: the app did not come back with the new key'

    def undo(self, persona, pending, restore):
        """Put the old value back (if it was replaced), then delete the new key."""
        management = self.management()
        secret = self.secret(persona)
        new = pending['new']
        if restore:
            changed = self.env(persona).restore(new['value'], self.old_values(pending))
            self.checkpoint('restored')
            if changed:
                with contextlib.suppress(Failed, ProviderError):
                    self.restart(persona)
        pending['step'] = 'undoing'
        self.store.put('pending', secret, pending)
        self.provider.delete_key(management, new['ident'])
        self.checkpoint('new-deleted')
        self.store.delete('pending', secret)

    def commit(self, persona, pending):
        """Step 6: record the new key as current, delete the old key, clear the pending record."""
        management = self.management()
        secret = self.secret(persona)
        new, old = pending['new'], pending.get('old') or {}
        entry = self.store.get('secret', secret) or {}
        entry.update({'value': new['value'], 'ident': new['ident'], 'limit': pending['limit'],
                      'state': 'active', 'rotated': int(self.clock()), 'result': 'ok',
                      'result_at': int(self.clock()), 'created': entry.get('created', int(self.clock()))})
        entry.pop('expiry', None)      # the next lookup reads the new key's own date
        entry.pop('expiry_at', None)
        entry.pop('renew', None)
        for field in ('connection', 'expires', 'bucket', 'workspace'):
            if field in pending:
                entry[field] = pending[field]
        self.store.put('secret', secret, entry)
        self.checkpoint('stored')
        pending['step'] = 'committed'
        self.store.put('pending', secret, pending)
        self.checkpoint('committed')
        self.try_delete(management, old.get('ident'))
        self.checkpoint('deleted-old')
        self.store.delete('pending', secret)

    # -- the six steps
    def rotate(self, persona, take_over=False, create=False):
        self.check_persona(persona)
        secret = self.secret(persona)
        self.recover(persona)
        management = self.management()
        entry = self.store.get('secret', secret)
        if create and entry:
            raise Refusal('This persona already has a managed key. Use rotate.')
        if not create and not entry:
            raise Refusal('This persona has no managed key. Use create.')
        if entry and entry.get('state') != 'active':
            raise Refusal('The key is not active. Enable it first.')
        found, old = self.look(persona, entry, take_over)
        old['ident'] = entry['ident'] if entry else None
        limit = entry['limit'] if entry else self.limit
        label = f'{self.label}{persona}-{now_iso(self.clock())[:10].replace("-", "")}-{os.urandom(3).hex()}'
        interval = ((entry or {}).get('interval_days', INTERVAL_DAYS) + EXPIRY_MARGIN_DAYS) * 86400
        expires = now_iso(self.clock() + interval)
        pending = {'step': 'creating', 'label': label, 'limit': limit, 'old': old, 'new': None}
        workspace = self.workspace(management, entry)
        if workspace:
            pending['workspace'] = workspace
        self.checkpoint('lock')
        # Step 2: record the intent, create the key, record it as pending. No env file yet.
        self.store.put('pending', secret, pending)
        self.checkpoint('intent')
        try:
            value, ident = self.provider.create_key(management, label, limit, expires, workspace)
        except ProviderError as exc:
            self.recover(persona)                      # remove a key that may exist unrecorded
            raise Failed(f'Step 2: the provider did not create the key. {exc}') from None
        self.checkpoint('created')
        SCRUB.add(value)
        pending.update({'step': 'created', 'new': {'value': value, 'ident': ident}})
        self.store.put('pending', secret, pending)
        self.checkpoint('recorded')
        # Step 3: test the new key. On failure delete it and change nothing.
        try:
            self.provider.test_key(value)
        except ProviderError as exc:
            self.undo(persona, pending, restore=False)
            raise Failed(f'Step 3: the new key was refused by the provider. {exc}') from None
        self.checkpoint('tested')
        self.install(persona, pending, found)
        self.checkpoint('checked')
        if pending['step'] == 'waiting':       # R2: the next complete backup decides, see R2Manager
            return 'written: waiting for a complete backup'
        # Step 6.
        try:
            self.commit(persona, pending)
        except ProviderError as exc:
            raise Failed(f'Step 6: the old key was not deleted yet; recover finishes it. {exc}', retry=True) from None
        return 'rotated' if not create else 'created'

    def workspace(self, management, entry):
        """Where the new key goes: with the key it replaces, so a key the owner moved stays where it was moved to."""
        if not entry:
            return None
        try:
            return self.provider.workspace_of(management, entry['ident']) or entry.get('workspace')
        except ProviderError as exc:
            raise Failed(f"Step 2: the key's workspace was not read; nothing was changed. {exc}") from None

    def look(self, persona, entry, take_over):
        """Before a key is made: where the value goes and what is there now. Stops if it was changed outside Haven."""
        env = self.env(persona)
        current = env.targets()
        if entry and any(value != entry['value'] for value in current.values()):
            self.record_result(persona, 'stopped: value changed outside Haven')
            if not take_over:
                raise ExternalChange()
        if not entry and any(current.values()) and not take_over:
            raise Refusal('The persona env file already holds a key. Use --take-over to replace it.')
        return (env, current), {'value': current[''], 'profiles': {name: value for name, value in current.items() if name}}

    def install(self, persona, pending, found):
        """Steps 4 and 5. On any failure the old values are back and the new key is deleted."""
        (env, current), value = found, pending['new']['value']
        # Step 4: write the env files and restart only the app that uses them.
        try:
            env.write(value, current)
        except ExternalChange:
            self.undo(persona, pending, restore=True)
            self.record_result(persona, 'stopped: value changed outside Haven')
            raise
        except (OSError, Refusal) as exc:
            # Some files may hold the new key, and a rename may have landed before a late error.
            self.undo(persona, pending, restore=True)
            raise Failed(f'Step 4: an env file was not written. {exc}') from None
        self.checkpoint('written')
        # Steps 4 and 5: restart, then check that the app is running. Otherwise put the old value back.
        ok, reason = False, ''
        try:
            self.restart(persona)
            self.checkpoint('restarted')
            ok = self.app_ok(persona)
            reason = '' if ok else 'the app is not running'
        except (Failed, ProviderError) as exc:
            reason = str(exc)
        if not ok:
            self.undo(persona, pending, restore=True)
            self.record_result(persona, 'failed: the app did not come back')
            raise Failed(f'Step 5: {reason or "the app did not come back"}. The old key was put back.')

    limit = DEFAULT_LIMIT

    def set_policy(self, persona, changes):
        """Change a managed key's schedule, quiet hour, monthly limit or switch. Takes effect at the next run."""
        self.check_persona(persona)
        secret = self.secret(persona)
        entry = self.store.get('secret', secret)
        if not entry:
            raise Refusal('This persona has no managed key.')
        for field, (low, high) in (('interval_days', (MIN_INTERVAL, MAX_INTERVAL)), ('hour', (0, 23)),
                                   ('limit', (MIN_LIMIT, MAX_LIMIT))):
            if field in changes and not (isinstance(changes[field], int) and low <= changes[field] <= high):
                raise Refusal(f'{field} is out of range.')
        if 'auto' in changes and not isinstance(changes['auto'], bool):
            raise Refusal('auto must be on or off.')
        entry.update(changes)
        self.store.put('secret', secret, entry)
        return 'policy set'

    def set_reminder(self, name, use, date, every=None):
        if not REMINDER_NAME.fullmatch(name or ''):
            raise Refusal('Use a lowercase name of up to 32 letters, digits and hyphens.')
        if not REMINDER_USE.fullmatch(use or '') or KEY_SHAPED.search(use) or KEY_SHAPED.search(name):
            raise Refusal('The text is not accepted. A reminder holds a name and a use, never a key.')
        if not REMINDER_DATE.fullmatch(date or '') or not valid_date(date):
            raise Refusal('Use a real date as YYYY-MM-DD.')
        # The console sends no interval, so changing a check's date there keeps it repeating.
        every = every or (self.store.get('reminder', name) or {}).get('every')
        self.store.put('reminder', name, {'use': use, 'date': date, 'set': int(self.clock()), 'source': 'owner',
                                          **({'every': every} if every else {})})
        return 'reminder set'

    def reminder_done(self, name):
        entry = self.store.get('reminder', name) if REMINDER_NAME.fullmatch(name or '') else None
        if not entry or not entry.get('every'):
            raise Refusal('No repeating reminder has that name.')
        entry.update(date=now_iso(self.clock() + entry['every'] * 86400)[:10], set=int(self.clock()))
        self.store.put('reminder', name, entry)
        return f'next check on {entry["date"]}'

    def remove_reminder(self, name):
        if not REMINDER_NAME.fullmatch(name or ''):
            raise Refusal('Use a lowercase name of up to 32 letters, digits and hyphens.')
        self.store.delete('reminder', name)
        return 'reminder removed'

    def listing(self):
        """Names, states, whole numbers and fixed words only. Never a value."""
        pending = self.store.names('pending')
        rows = []
        for name in self.store.names('secret'):
            data = self.store.get('secret', name)
            if name == RUNPOD_SECRET:
                rows.append({'name': name, 'kind': 'pasted', 'provider': 'runpod', 'persona': None, 'state': 'stored',
                             'stored': data.get('stored') if isinstance(data.get('stored'), int) else None,
                             'result': None, 'pending': False, 'expiry': None, 'expires': None})
                continue
            if name.startswith('github-persona-'):
                rows.append({'name': name, 'kind': 'github', 'provider': 'github', 'persona': name[len('github-persona-'):],
                             'state': 'stored', 'preset': data.get('preset'), 'repos': data.get('repos') or [],
                             'stored': data.get('stored') if isinstance(data.get('stored'), int) else None,
                             'result': None, 'pending': bool(data.get('revoke')),
                             'expiry': data.get('expiry'), 'expires': data.get('expires')})
                continue
            if name == CLOUDFLARE_TARGET:
                continue
            app, persona = app_of(name)
            managed = app is not None or name in (DNS_SECRET, R2_SECRET)
            interval = data.get('interval_days', INTERVAL_DAYS)
            auto = data.get('auto', True) is not False
            rotated = data.get('rotated')
            rows.append({
                'name': name, 'kind': name if name.startswith('cloudflare-') else
                {'hermes': 'persona', 'canvas': 'canvas'}.get(app, 'management'),
                'provider': name.split('-', 1)[0], 'persona': persona,
                'state': STATE_TEXT.get(data.get('state'), 'stored'), 'limit': data.get('limit'),
                'rotated': rotated if isinstance(rotated, int) else None,
                'stored': data.get('stored') if isinstance(data.get('stored'), int) else None,
                'interval_days': interval, 'hour': data.get('hour', DEFAULT_HOUR), 'auto': auto,
                'next': (rotated if data.get('renew') is True else rotated + interval * 86400)
                if managed and auto and isinstance(rotated, int) else None,
                'result': RESULT_TEXT.get(data.get('result')), 'pending': name in pending,
                'expiry': data.get('expiry') if data.get('expiry') in ('date', 'never', 'failed') else None,
                'expires': data.get('expires') if isinstance(data.get('expires'), str)
                and REMINDER_DATE.fullmatch(data['expires']) else None,
                'renewal': 'failed' if data.get('renewal') == 'failed' else None})
        reminders = []
        for name in self.store.names('reminder'):
            data = self.store.get('reminder', name)
            reminders.append({'name': name, 'use': data.get('use'), 'date': data.get('date'), 'set': data.get('set'),
                              'every': data.get('every'),
                              'source': 'provider' if data.get('source') == 'provider' else 'owner',
                              'refreshed': data.get('refreshed', data.get('set'))})
        # A first rotation that has not finished has only a pending record, so no row above shows it.
        known = {row['name'] for row in rows}
        return {'secrets': rows, 'reminders': reminders, 'waiting': [name for name in pending if name not in known]}

    # -- expiry lookup (#592)
    def look_up_expiry(self, name):
        """Record a held key's own expiry. A failed lookup keeps the old date and says so. Returns a fixed word."""
        entry = self.store.get('secret', name)
        if not name.startswith('openrouter-') or not entry or not isinstance(entry.get('value'), str):
            return 'skipped'
        unreachable = False
        try:
            day = self.provider.key_expiry(entry['value'])
            state = 'date' if day else 'never'
            entry['expires'] = day
        except ProviderError as exc:
            day, state, unreachable = entry.get('expires'), 'failed', exc.unreachable
        entry['expiry'], entry['expiry_at'] = state, int(self.clock())
        self.store.put('secret', name, entry)
        if name == MANAGEMENT['openrouter'] and state != 'failed':
            # The Keys to renew table reads this reminder. An owner's own date is replaced only by a real one.
            reminder = self.store.get('reminder', name)
            if state == 'date':
                self.store.put('reminder', name, {'use': 'OpenRouter management key', 'date': day, 'set': int(self.clock()),
                                                  'source': 'provider', 'refreshed': int(self.clock())})
            elif reminder and reminder.get('source') == 'provider':
                self.store.delete('reminder', name)
        return 'unreachable' if unreachable else state

    def refresh_expiry(self, stale_only=False):
        """Look up every held OpenRouter key's expiry, the management key first. Stops when OpenRouter is unreachable."""
        pending = self.store.names('pending')
        for name in sorted(self.store.names('secret'), key=lambda n: (n != MANAGEMENT['openrouter'], n)):
            # Only OpenRouter's own keys are ever sent to OpenRouter.
            if not SECRET_NAME.fullmatch(name) or not name.startswith('openrouter-') or name in pending:
                continue
            entry = self.store.get('secret', name) or {}
            if entry.get('state', 'stored') not in ('active', 'stored'):
                continue
            wait = 3600 if entry.get('expiry') == 'failed' else 86400
            checked = entry.get('expiry_at')
            if stale_only and isinstance(checked, int) and 0 <= self.clock() - checked < wait:
                continue
            if self.look_up_expiry(name) == 'unreachable':
                break
        return 'expiry looked up'

    # -- the timer (#572)
    def due(self, entry):
        """True if the timer should try this key now: due, in its quiet hour and not tried today."""
        now, rotated = self.clock(), entry.get('rotated')
        if entry.get('state') == 'active' and entry.get('renew') is True:
            return True      # the provider no longer has the key in use, so every run tries
        if entry.get('state') != 'active' or entry.get('auto', True) is False or not isinstance(rotated, int):
            return False
        if now < rotated + entry.get('interval_days', INTERVAL_DAYS) * 86400:
            return False
        hour = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).hour
        if (hour - entry.get('hour', DEFAULT_HOUR)) % 24 >= QUIET_HOURS:
            return False
        attempted = entry.get('attempted')
        return not isinstance(attempted, int) or not 0 <= now - attempted < RETRY_AFTER

    def rotate_if_due(self, persona):
        """Finish an interrupted rotation, then rotate if due. Returns a text or None. Call under the lock."""
        secret = self.secret(persona)
        recovered = self.recover(persona)
        entry = self.store.get('secret', secret)
        if not entry or not self.due(entry):
            return recovered
        entry['attempted'] = int(self.clock())
        self.store.put('secret', secret, entry)
        self.limit = entry.get('limit', DEFAULT_LIMIT)
        try:
            return 'key ' + self.rotate(persona)
        except ExternalChange:
            raise
        except NotReady:
            # Not a failed rotation: the hourly run tries again, and a key left too long shows as overdue.
            latest = self.store.get('secret', secret) or {}
            latest.pop('attempted', None)
            latest.update({'result': 'waiting: Canvas was not ready', 'result_at': int(self.clock())})
            self.store.put('secret', secret, latest)
            raise
        except Exception:
            latest = self.store.get('secret', secret) or {}
            if latest.get('result') != 'failed: the app did not come back':
                self.record_result(persona, 'failed: rotation did not finish')
            raise

    def health(self):
        """(level, text) rows for doctor.sh: fixed words, names and dates. Never a value."""
        data, now = self.listing(), self.clock()
        today = datetime.datetime.fromtimestamp(now, datetime.timezone.utc).date()
        found = []

        def date_row(name, date, what, late='fail'):
            days = (datetime.date.fromisoformat(date) - today).days
            if days <= 7:
                found.append((late, f'{name}: {what} {"expired" if days < 0 else "expires"} {date}'))
            elif days <= 30:
                found.append(('warn', f'{name}: {what} expires {date}'))

        management, pasted = None, []
        for row in data['secrets']:
            name = row['name']
            if row['kind'] == 'github':
                if row['expires']:
                    date_row(name, row['expires'], 'the token')
                else:
                    found.append(('warn', f'{name}: no expiry date is set'))
                if row['pending']:
                    found.append(('warn', f'{name}: the previous token is not revoked yet'))
                continue
            if row['kind'] in ('pasted', MANAGEMENT['cloudflare']):
                pasted.append(name)
                continue
            if row['kind'] == 'management':
                management = row
                continue
            if row['state'] != 'active':
                continue
            if (row['result'] or '').startswith(('failed', 'stopped')):
                found.append(('fail', f'{name}: last rotation {row["result"]}'))
            if row['next'] is not None and row['next'] + OVERDUE_GRACE < now:
                found.append(('fail', f'{name}: rotation is overdue'))
            if row['pending']:
                found.append(('warn', f'{name}: a rotation is waiting to finish'))
            if row['expiry'] == 'failed':
                found.append(('warn', f'{name}: the expiry date lookup failed'))
            # With automatic rotation on, a key is replaced 30 days before it expires.
            if row['expires'] and (not row['auto'] or (datetime.date.fromisoformat(row['expires']) - today).days <= 7):
                date_row(name, row['expires'], 'the key')
        reminders = {r['name']: r for r in data['reminders']
                     if isinstance(r['date'], str) and REMINDER_DATE.fullmatch(r['date']) and valid_date(r['date'])}
        if management:
            name = management['name']
            if name not in reminders and management['expiry'] != 'never':
                found.append(('warn', f'{name}: no expiry or replace-by date is recorded'))
            if management['expiry'] == 'failed':
                found.append(('warn', f'{name}: the expiry date lookup failed'))
        if (self.store.get('secret', MANAGEMENT['cloudflare']) or {}).get('renewal') == 'failed':
            found.append(('warn', f'{MANAGEMENT["cloudflare"]}: Haven could not check or renew the token; it tries again daily'))
        for name in pasted:
            if name not in reminders:
                found.append(('warn', f'{name}: no replace-by date is recorded'))
        # A key only used elsewhere cannot break this host, so its date never stops a deploy (#677).
        elsewhere = {filling_reminder(dict(name=key[0], credential=key[1], handling=key[4]), reminders)
                     for key in KEYS if key[4] == 'reminder'}
        for name, reminder in sorted(reminders.items()):
            if not reminder['every']:
                date_row(name, reminder['date'], 'the key', 'warn' if name in elsewhere else 'fail')
            elif (datetime.date.fromisoformat(reminder['date']) - today).days <= 7:
                found.append(('warn', f'{name}: due {reminder["date"]}: {reminder["use"]}. Afterwards run reminder-done {name}'))
        found += [('warn', f'{name}: a first rotation is waiting to finish') for name in data['waiting']]
        if not found and data['secrets']:
            found.append(('pass', 'No key needs renewal and no rotation has failed'))
        return found

    # -- are the keys kept apart?
    def check(self):
        """Compare the keys in the persona env files with each other and with Haven's own. Changes nothing.

        Returns counts and findings of fixed codes, persona names and variable names. Never a value.
        """
        found, holders, own, count_keys = [], {}, set(), 0

        def add(code, name, personas):
            shown = name if SHOWN_VARIABLE.fullmatch(name) and not KEY_SHAPED.search(name) else 'another variable'
            row = {'code': code, 'name': shown, 'personas': sorted(personas)}
            if row not in found:
                found.append(row)

        managed = {}
        for name in self.store.names('secret'):
            data = self.store.get('secret', name) or {}
            value, (app, persona) = data.get('value'), app_of(name)
            if not isinstance(value, str):
                continue
            if app == 'canvas':
                holders.setdefault(value, {})[persona] = 'OPENROUTER_API_KEY'
            elif app == 'hermes':
                managed[persona, 'OPENROUTER_API_KEY'] = name, value
            elif name.startswith('github-persona-'):
                managed[name[len('github-persona-'):], 'GH_TOKEN'] = name, value
            else:
                own.add(value)
                if name == R2_SECRET and isinstance(data.get('ident'), str):
                    own.add(r2_pair(data['ident'], value)[1])
        try:
            own |= {value for name, value in env_values(self.host.stack_env()._load()[0]) if key_like(name, value)}
        except (OSError, Refusal, Failed):
            add('unreadable', 'STACK_ENV', [])
        personas, waiting = self.host.personas(), self.store.names('pending')
        for persona in personas:
            try:
                env = self.env(persona)
                files = []
                for profile in [''] + env.profiles():
                    file = env.make(profile)
                    with contextlib.suppress(ProfileGone):
                        dfd = file._open_dir()
                        try:
                            files.append((profile, dict(env_values(file._read(dfd) or b''))))
                        finally:
                            os.close(dfd)
            except (OSError, Refusal, Failed):
                add('unreadable', 'ENV_FILE', [persona])
                continue
            for profile, values in files:
                for name, value in values.items():
                    if value in own:
                        add('infrastructure', name, [persona])
                    elif key_like(name, value):
                        holders.setdefault(value, {}).setdefault(persona, name)
                        count_keys += 1
                for variable in ('OPENROUTER_API_KEY', 'GH_TOKEN'):
                    record, value = managed.get((persona, variable), (None, None))
                    if record and record not in waiting and (values.get(variable) or not profile) and values.get(variable) != value:
                        add('changed', variable, [persona])
        for where in holders.values():
            if len(where) > 1:
                add('shared', where[min(where)], where)
        found.sort(key=lambda row: (row['code'], row['name'], row['personas']))
        return {'personas': len(personas), 'keys': count_keys, 'findings': found[:MAX_FINDINGS]}

    def disable(self, persona, enable=False):
        self.check_persona(persona)
        self.recover(persona)
        return self.set_state(persona, enable)

    def set_state(self, persona, enable):
        secret = self.secret(persona)
        entry = self.store.get('secret', secret)
        if not entry:
            raise Refusal('This persona has no managed key.')
        if entry.get('state') not in ('active', 'disabled'):
            raise Refusal('The key is being deleted.')
        management = self.management()
        try:
            self.provider.set_disabled(management, entry['ident'], not enable)
        except ProviderError as exc:
            if enable and exc.missing:
                # The provider no longer has it: make a new key in its place.
                entry['state'] = 'active'
                if self.app == 'canvas':
                    entry['renew'] = True      # Canvas may not be up yet; the timer goes on until it is
                self.store.put('secret', secret, entry)
                return self.rotate(persona, take_over=False)
            raise Failed(f'The provider did not change the key. {exc}') from None
        entry['state'] = 'active' if enable else 'disabled'
        entry['result'] = 'enabled' if enable else 'disabled'
        entry['result_at'] = int(self.clock())
        self.store.put('secret', secret, entry)
        return 'enabled' if enable else 'disabled'

    def delete_github(self, persona, github):
        """Revoke and forget a deleted persona's GitHub token."""
        self.check_persona(persona)
        name = github_secret(persona)
        entry = self.store.get('secret', name)
        if not entry:
            return 'nothing to delete'
        entry['revoke'] = sorted(set(entry.get('revoke', []) + [t for t in [entry.get('value')] if t]))
        entry['value'] = None
        self.store.put('secret', name, entry)
        if not revoke_old(self, name, github):
            raise Failed('GitHub did not revoke the token; Haven tries again each hour.', retry=True)
        return 'deleted'

    def delete(self, persona):
        self.check_persona(persona)
        secret = self.secret(persona)
        self.recover(persona)
        entry = self.store.get('secret', secret)
        if not entry:
            return 'nothing to delete'
        management = self.management()
        try:
            self.provider.delete_key(management, entry['ident'])
        except ProviderError as exc:
            entry['state'] = 'deleting'
            entry['result'] = 'delete pending'
            entry['result_at'] = int(self.clock())
            self.store.put('secret', secret, entry)
            raise Failed(f'The provider did not delete the key; delete it again. {exc}', retry=True) from None
        self.store.delete('secret', secret)
        return 'deleted'


class CanvasManager(Manager):
    """The key of a persona's Agent Canvas (#600): a provider connection inside Canvas instead of an env file.

    Canvas never gives a stored key back, so an old value cannot be put back after a write. The order is therefore
    forward-only: replacing the key is one request that either happened or did not. The connection's own update time
    says which. Until that is known, both keys are kept at the provider, so the one Canvas holds always works.
    """

    app = 'canvas'
    label = 'haven-canvas-'
    wait = 180           # Canvas needs a minute or two after its container starts
    WINDOW = 120         # a write that Haven began lands within this many seconds or not at all

    @classmethod
    def of(cls, manager):
        found = cls(manager.store, manager.provider, manager.host, manager.clock, manager.checkpoint)
        found.limit = manager.limit
        return found

    def state(self, persona, ident=None, wait=0):
        """(running conversations, {'id', 'updated'} or None): the recorded connection, or the one with Haven's name."""
        deadline = time.monotonic() + wait
        while True:
            try:
                answer = self.host.canvas(persona, {'op': 'state'})
                break
            except NotReady as exc:
                if 'not running' in str(exc) or time.monotonic() >= deadline:
                    raise
            time.sleep(5)
        running, rows = answer.get('running'), answer.get('connections')
        if count(running) == '-' or not isinstance(rows, list):
            raise NotReady('Canvas sent an unexpected answer.')
        rows = [(self.connection(r), r.get('name')) for r in rows]
        hits = [c for c, _ in rows if c['id'] == ident] or [c for c, name in rows if name == CANVAS_CONNECTION]
        if len(hits) > 1:
            raise Refusal(f'Canvas has more than one connection named "{CANVAS_CONNECTION}". Delete or rename the others.')
        return running, hits[0] if hits else None

    @staticmethod
    def connection(row):
        """{'id', 'updated'} from Canvas's answer, checked."""
        if not (isinstance(row, dict) and isinstance(row.get('id'), str) and CANVAS_IDENT.fullmatch(row['id'])
                and count(row.get('updated')) != '-'):
            raise NotReady('Canvas sent an unexpected answer.')
        return {'id': row['id'], 'updated': row['updated']}

    def look(self, persona, entry, take_over):
        self.host.identity(persona)
        known = (entry or {}).get('connection')
        running, found = self.state(persona, (known or {}).get('id'), wait=self.wait)
        if entry and found != known:
            self.record_result(persona, 'stopped: value changed outside Haven')
            if not take_over:
                raise ExternalChange()
        if not entry and found and not take_over:
            raise Refusal(f'Canvas already has a connection named "{CANVAS_CONNECTION}". Use --take-over to replace its key.')
        if entry and running and not entry.get('renew'):
            raise NotReady('A conversation is running in Canvas, and it would lose its key. Wait for it or pause it.')
        return found, {}

    def install(self, persona, pending, found):
        new = pending['new']
        # The connection's time has whole seconds: a write in the same second as the last one would look like none.
        while found and self.clock() < found['updated'] + 1 <= self.clock() + 2:
            time.sleep(0.2)
        pending.update({'step': 'writing', 'began': int(self.clock()), 'before': found})
        self.store.put('pending', self.secret(persona), pending)
        self.checkpoint('writing')
        try:
            answer = self.host.canvas(persona, {'op': 'install', 'id': found['id'] if found else None,
                                                'key': new['value'], 'name': CANVAS_CONNECTION})
            pending['connection'] = self.connection(answer.get('connection'))
            self.store.put('pending', self.secret(persona), pending)      # from here no clock is needed to tell
        except NotReady:
            pass            # it may have been written: settle() asks Canvas
        except Refusal as exc:
            self.undo(persona, pending, restore=False)
            raise Failed(f'Step 4: {exc} The old key stays in use.') from None
        self.checkpoint('written')
        try:
            written = self.settle(persona, pending)
        except NotReady as exc:
            raise Failed(f'Step 5: {exc} Both keys are kept; recover finishes it.', retry=True) from None
        if not written:
            raise Failed('Step 4: Canvas did not take the new key. The old key stays in use.')

    def settle(self, persona, pending):
        """Did Canvas take the new key? True: it is in use everywhere Canvas keeps it. False: undone."""
        before, began, confirmed = pending['before'], pending['began'], pending.get('connection')
        _, now = self.state(persona, (confirmed or before or {}).get('id'))
        if now == before and not confirmed:
            if 0 <= self.clock() - began < self.WINDOW:
                raise NotReady('It is not clear yet whether Canvas took the new key.')
            self.undo(persona, pending, restore=False)
            return False
        if now != confirmed if confirmed else now is None or not began - 1 <= now['updated'] <= began + self.WINDOW:
            self.undo(persona, pending, restore=False)
            self.record_result(persona, 'stopped: value changed outside Haven')
            raise ExternalChange()
        try:
            self.host.canvas(persona, {'op': 'refresh', 'id': now['id'], 'key': pending['new']['value']})
        except Refusal as exc:
            raise NotReady(f'{exc} Its active settings may still hold the old key.') from None
        self.checkpoint('refreshed')
        pending['connection'] = now
        return True

    def recover_written(self, persona, pending):
        if pending['step'] != 'writing':       # created, or already being undone: Canvas never saw the new key
            self.undo(persona, pending, restore=False)
            return 'undone: the old key stays in use'
        try:
            if not self.settle(persona, pending):
                return 'undone: the old key stays in use'
        except ExternalChange:
            return 'stopped: the value was changed outside Haven'
        self.commit(persona, pending)
        return 'finished: the new key is in use'

    def drop(self, persona):
        """Settle an interrupted rotation when Canvas may be gone. Returns the provider's keys left to act on."""
        try:
            self.recover(persona)
        except (NotReady, Refusal):
            pass
        pending = self.store.get('pending', self.secret(persona))
        return pending, [pending['new']['ident']] if pending and pending.get('new') else []

    def disable(self, persona, enable=False):
        self.check_persona(persona)
        pending, more = self.drop(persona)
        entry = self.store.get('secret', self.secret(persona))
        if not pending:
            return self.set_state(persona, enable)
        if not entry:
            if enable:
                raise NotReady('Canvas is not ready, so the first key is not installed yet.')
            return self.delete(persona)        # a first key that was never confirmed
        # Canvas may hold either key of an unsettled rotation, so both get the same state.
        for ident in more + [entry['ident']]:
            try:
                self.provider.set_disabled(self.management(), ident, not enable)
            except ProviderError as exc:
                if not exc.missing:
                    raise Failed(f'The provider did not change the key. {exc}', retry=True) from None
        word = 'enabled' if enable else 'disabled'
        entry.update({'state': 'active' if enable else 'disabled', 'result': word, 'result_at': int(self.clock())})
        self.store.put('secret', self.secret(persona), entry)
        return word

    def delete(self, persona):
        self.check_persona(persona)
        pending, more = self.drop(persona)
        for ident in more:
            try:
                self.provider.delete_key(self.management(), ident)
            except ProviderError as exc:
                raise Failed(f'The provider did not delete the key; delete it again. {exc}', retry=True) from None
        if pending:
            self.store.delete('pending', self.secret(persona))
        return super().delete(persona)


class DnsManager(Manager):
    """The Cloudflare token Caddy uses for certificates (#573). There is one, so the persona argument is a fixed word.

    A token is deleted only when neither the files nor the running Caddy can still hold it. While that is not
    certain, both tokens stay valid and the hourly timer settles it.
    """

    app = 'dns'
    limit = None

    @classmethod
    def of(cls, manager):
        target = manager.store.get('secret', CLOUDFLARE_TARGET)
        if not target:
            raise Refusal('No Cloudflare zone is recorded. Run cloudflare-target first.')
        return cls(manager.store, Cloudflare(target['account'], target['zone']), manager.host, manager.clock,
                   manager.checkpoint)

    def secret(self, persona):
        return DNS_SECRET

    def management(self):
        data = self.store.get('secret', MANAGEMENT['cloudflare'])
        if not data:
            raise Refusal('No Cloudflare management token is stored. Run set-management cloudflare first.')
        return data['value']

    def look(self, persona, entry, take_over):
        files, self.provider.domain = self.host.dns()
        values = files.values()
        if len(set(values)) != 1 or not self.host.proxy_running() or self.host.proxy_digest() != files.digest():
            raise Refusal('Caddy does not run with the current DNS token file. Run install.sh again first.')
        if not CLOUDFLARE_VALUE.fullmatch(values[0]) and not values[0].startswith('cfut_'):
            raise Refusal('The DNS token file does not hold a Cloudflare token.')
        if entry and values[0] != entry['value']:
            self.record_result(persona, 'stopped: value changed outside Haven')
            if not take_over:
                raise ExternalChange()
        if not entry and not take_over:
            raise Refusal('The DNS token was made by hand. Use --take-over to replace it.')
        return files, {'value': values[0]}

    def load(self, files):
        """True if the running Caddy sees the current file and has read it."""
        return self.host.proxy_digest() == files.digest() and self.host.proxy_reload()

    def install(self, persona, pending, found):
        pending.update({'step': 'writing', 'expires': self.provider.expires})
        self.store.put('pending', DNS_SECRET, pending)
        self.checkpoint('writing')
        try:
            found.write(pending['new']['value'], expect=pending['old']['value'])
            self.checkpoint('written')
            loaded = self.host.proxy_running() and self.load(found)
        except ExternalChange:
            self.undo(persona, pending, restore=True)
            self.record_result(persona, 'stopped: value changed outside Haven')
            raise
        except (OSError, Refusal, Failed) as exc:
            self.undo(persona, pending, restore=True)
            raise Failed(f'Step 4: the new token was not installed. {exc} The old token was put back.') from None
        if not loaded:
            self.undo(persona, pending, restore=True)
            self.record_result(persona, 'failed: the app did not come back')
            raise Failed('Step 5: Caddy did not load the new token. The old token was put back.')
        self.checkpoint('loaded')

    def undo(self, persona, pending, restore):
        if restore:
            files, _ = self.host.dns()
            files.restore(pending['new']['value'], pending['old']['value'])
            self.checkpoint('restored')
            # A stopped Caddy holds no token and reads the file when it starts.
            if self.host.proxy_running() and not self.load(files):
                raise Failed('The old token is back in its file, but Caddy did not load it. Both tokens are kept; '
                             'recover finishes it.', retry=True)
        super().undo(persona, pending, restore=False)

    def recover_written(self, persona, pending):
        if pending['step'] != 'writing':       # created, or already put back: Caddy does not have the new token
            self.undo(persona, pending, restore=False)
            return 'undone: the old key stays in use'
        files, _ = self.host.dns()
        new, old = pending['new']['value'], pending['old']['value']
        values = files.values()
        outside = [v for v in values if v not in (new, old) and not files.torn(v, new, old)]
        if set(values) == {new} and self.host.proxy_running() and self.load(files):
            self.commit(persona, pending)
            return 'finished: the new key is in use'
        self.undo(persona, pending, restore=True)
        if outside:
            self.record_result(persona, 'stopped: value changed outside Haven')
            return 'stopped: the value was changed outside Haven'
        return 'undone: the old key stays in use'


class R2Manager(Manager):
    """The R2 token of the backups (#573). There is one, so the persona argument is a fixed word.

    Both tokens stay valid from the write until an upload that started after it ends. A complete one deletes the
    old token and a failed one puts it back. Nothing is written or deleted while a unit that loads the pair runs.
    """

    app = 'r2'
    limit = None
    FAILED = 'backup-token-rotation'

    @classmethod
    def of(cls, manager, file=None):
        target, file = manager.store.get('secret', CLOUDFLARE_TARGET), file or R2File()
        if not target:
            raise Refusal('No Cloudflare account is recorded. Run cloudflare-target first.')
        account, jurisdiction, bucket = file.bucket()
        if account != target['account']:
            raise Refusal('The backup bucket is not in the recorded Cloudflare account.')
        made = cls(manager.store, R2Tokens(account, target['zone'], jurisdiction, bucket), manager.host, manager.clock,
                   manager.checkpoint)
        made.file = file
        return made

    def secret(self, persona):
        return R2_SECRET

    management = DnsManager.management

    def idle(self):
        if self.host.backup_units()[0]:
            raise Busy()

    def look(self, persona, entry, take_over):
        if self.store.get('pending', R2_SECRET):
            raise Refusal('A new R2 token is already waiting for a complete backup.')
        self.idle()
        pair, bucket = self.file.pair(), self.provider.target()
        if entry and entry.get('bucket') != bucket:
            raise Refusal('The backup bucket in r2.env is not the one Haven made its token for.')
        if entry and pair != r2_pair(entry['ident'], entry['value']):
            self.record_result(persona, 'stopped: value changed outside Haven')
            if not take_over:
                raise ExternalChange()
        if not entry and not take_over:
            raise Refusal('The R2 token was made by hand. Use --take-over to replace it.')
        self.provider.check_current(self.management(), pair[0])
        return pair, {'pair': pair}

    def install(self, persona, pending, found):
        pending.update({'step': 'writing', 'expires': self.provider.expires, 'bucket': self.provider.target()})
        # The token that was in the file is the one to delete, also when it was made by hand or changed outside.
        pending['old']['ident'] = found[0]
        self.store.put('pending', R2_SECRET, pending)
        self.checkpoint('writing')
        try:
            self.idle()
            self.file.replace(self.new_pair(pending), expect=found)
        except (Busy, ExternalChange):
            self.undo(persona, pending, restore=False)
            raise
        except (OSError, Refusal, Failed) as exc:
            self.undo(persona, pending, restore=True)
            raise Failed(f'Step 4: the new key was not written. {exc} The old key stays in use.') from None
        self.checkpoint('written')
        self.wait(pending)

    def commit(self, persona, pending):
        held = (self.store.get('secret', R2_SECRET) or {}).get('ident')
        if held not in (pending['new']['ident'], pending['old']['ident']):
            self.try_delete(self.management(), held)      # r2.env was changed outside, so Haven's own token is unused
        self.store.delete('reminder', self.FAILED)
        super().commit(persona, pending)

    @staticmethod
    def new_pair(pending):
        return r2_pair(pending['new']['ident'], pending['new']['value'])

    def wait(self, pending):
        pending.update({'step': 'waiting', 'written': int(self.clock())})
        self.store.put('pending', R2_SECRET, pending)
        self.checkpoint('waiting')

    def undo(self, persona, pending, restore):
        if restore and self.file.pair() == self.new_pair(pending):
            self.file.replace(pending['old']['pair'], expect=self.new_pair(pending))
            self.checkpoint('restored')
            self.idle()        # a job that started in between has the new pair: keep both until it ends
        super().undo(persona, pending, restore=False)

    def recover_written(self, persona, pending):
        if pending['step'] not in ('writing', 'waiting'):      # the new token was never, or is no longer, in the file
            self.undo(persona, pending, restore=False)
            return 'undone: the old key stays in use'
        busy, upload = self.host.backup_units()
        if busy:
            raise Busy()
        SCRUB.add(pending['old']['pair'][1])
        now = self.file.pair()
        if now != self.new_pair(pending):
            self.undo(persona, pending, restore=False)
            if now == pending['old']['pair']:
                return 'undone: the old key stays in use'
            self.record_result(persona, 'stopped: value changed outside Haven')
            return 'stopped: the value was changed outside Haven'
        if pending['step'] == 'writing':
            self.wait(pending)
        elif upload and upload[0] > pending['written']:
            if upload[1]:
                self.commit(persona, pending)
                return 'finished: a complete backup used the new key and the old one was deleted'
            if upload[2]:
                self.undo(persona, pending, restore=True)
                if not self.store.get('secret', R2_SECRET):      # nothing else records a failed first rotation
                    self.set_reminder(self.FAILED, 'The first R2 token rotation failed, start it again',
                                      now_iso(self.clock())[:10], every=MIN_INTERVAL)
                self.record_result(persona, 'failed: the backup did not finish')
                return 'undone: the backup failed, so the old key was put back'
        return None      # no upload yet, or an incomplete one: both tokens stay valid


def set_cloudflare_target(manager, account, zone):
    """Record the one account and zone. Typed on the host only: the admin agent has no operation for it."""
    Cloudflare(account, zone)
    known = manager.store.get('secret', CLOUDFLARE_TARGET)
    if manager.store.get('pending', DNS_SECRET):
        raise Refusal('A DNS token rotation is waiting to finish. Run recover first.')
    held = any(manager.store.get(*row) for row in (('secret', DNS_SECRET), ('secret', R2_SECRET), ('pending', R2_SECRET)))
    if known and known['account'] != account and held:
        raise Refusal('Haven holds a token in the recorded account, so the account cannot change.')
    manager.store.put('secret', CLOUDFLARE_TARGET, {'account': account, 'zone': zone})


def set_cloudflare_management(manager, value):
    """Test and store the Cloudflare management token. Returns its expiry day, or None."""
    provider = DnsManager.of(manager).provider
    try:
        day = provider.verify_management(value)
    except ProviderError as exc:
        raise Failed(f'The provider did not accept the management token. {exc}') from None
    manager.store.put('secret', MANAGEMENT['cloudflare'], {'value': value, 'stored': int(manager.clock())})
    record_management_day(manager, day)
    return day


def record_management_day(manager, day):
    name = MANAGEMENT['cloudflare']
    if day:
        manager.store.put('reminder', name, {'use': 'Cloudflare management token', 'date': day,
                                             'set': int(manager.clock()), 'source': 'owner'})
    else:
        manager.store.delete('reminder', name)


def renew_management(manager, now=False):
    """Once a day, read the management token's expiry date and move it forward when it comes close.

    The value stays the same, so an interruption loses nothing: the next run reads the real date again. A token
    without an expiry date is left alone, and a later date is never brought forward. Returns a text or None.
    """
    name = MANAGEMENT['cloudflare']
    entry = manager.store.get('secret', name)
    if not entry:
        raise Refusal('No Cloudflare management token is stored. Run set-management cloudflare first.')
    clock, checked = manager.clock(), entry.get('checked')
    if not now and isinstance(checked, int) and 0 <= clock - checked < RETRY_AFTER:
        return None
    provider, done = DnsManager.of(manager).provider, None
    try:
        day = provider.verify_management(entry['value'])
        record_management_day(manager, day)
        wanted = now_iso(clock + LEASE_DAYS * 86400)
        if day and day < (wanted if now else now_iso(clock + LEASE_LEFT_DAYS * 86400))[:10]:
            day = provider.extend_management(entry['value'], wanted)
            record_management_day(manager, day)
            done = f'renewed until {day}'
        entry['renewal'] = 'ok'
    except ProviderError as exc:
        if exc.unreachable:       # says nothing about the token, so the next hourly run tries again
            raise
        entry.update(renewal='failed', checked=int(clock))
        manager.store.put('secret', name, entry)
        raise Failed(f'The management token was not renewed. {exc}') from None
    entry['checked'] = int(clock)
    manager.store.put('secret', name, entry)
    return done or (f'no renewal needed: it {"expires " + day if day else "has no expiry date"}' if now else None)


# --- The expected keys and their health (#650) ---------------------------------------
# Every key Haven holds, and the keys used elsewhere that expire. A reminder has a name and a date, never a value.
# (name, credential as the README writes it, provider, where used, handling, page for a new one, expected)
NEW_CLOUDFLARE_TOKEN = 'https://dash.cloudflare.com/?to=/:account/api-tokens'
NEW_GITHUB_TOKEN = 'https://github.com/settings/personal-access-tokens/new'
KEYS = (
    (MANAGEMENT['openrouter'], 'OpenRouter management key', 'OpenRouter', "Creates each persona's key", 'pasted',
     'https://openrouter.ai/settings/management-keys', True),
    (RUNPOD_SECRET, RUNPOD_VARIABLE, 'RunPod', 'Open WebUI and install.sh', 'pasted',
     'https://console.runpod.io/user/settings', True),
    (MANAGEMENT['cloudflare'], 'Cloudflare management token', 'Cloudflare', 'Makes the DNS and backup keys', 'pasted',
     NEW_CLOUDFLARE_TOKEN, False),
    (DNS_SECRET, 'Cloudflare DNS token', 'Cloudflare', 'Caddy: HTTPS certificates', 'rotated', NEW_CLOUDFLARE_TOKEN,
     False),
    (R2_SECRET, R2File.KEY + ' and ' + R2File.SECRET, 'Cloudflare R2', 'Backups', 'rotated',
     'https://dash.cloudflare.com/?to=/:account/r2/api-tokens', False),
    ('tailscale-auth-key', 'TAILSCALE_AUTH_KEY', 'Tailscale', 'RunPod pod template', 'reminder',
     'https://login.tailscale.com/admin/settings/keys', True),
    ('pr-update-token', 'PR_UPDATE_TOKEN', 'GitHub', 'GitHub Actions: PR update train', 'reminder', NEW_GITHUB_TOKEN,
     True),
)
# The same for each persona, listed for the apps it runs: (app, name prefix, the rest as above). All are optional.
PERSONA_KEYS = (
    ('hermes', APP_PREFIX['hermes'], 'Persona Hermes OpenRouter key', 'OpenRouter', "the persona's Hermes", 'rotated',
     'https://openrouter.ai/settings/keys'),
    ('canvas', APP_PREFIX['canvas'], 'Persona Canvas OpenRouter key', 'OpenRouter', "the persona's Canvas", 'rotated',
     'https://openrouter.ai/settings/keys'),
    ('hermes', 'github-persona-', 'GH_TOKEN', 'GitHub', "the persona's Hermes", 'pasted', NEW_GITHUB_TOKEN),
)
WORKS, REJECTED, UNREACHABLE = 'works', 'rejected', 'provider unreachable'
UNCHECKABLE, ABSENT = 'cannot be checked', 'not set up'
HEALTH_EVERY = 23 * 3600      # one check a day from the hourly timer...
HEALTH_RETRY = 3600           # ...and again an hour after no usable answer
HEALTH_STALE = 3 * 86400
HEALTH_TIMEOUT = 10


def expected_keys(manager):
    """The fixed list as rows, with the persona rows for each persona's apps and for every key held."""
    fields = ('name', 'credential', 'provider', 'used', 'handling', 'link')
    rows = [dict(zip(fields, key[:6]), persona=None, required=key[6]) for key in KEYS]
    held, personas, apps = manager.store.names('secret'), [], {}
    with contextlib.suppress(Exception):
        personas = manager.host.personas()
    for persona in personas:
        with contextlib.suppress(Exception):
            apps[persona] = manager.host.apps(persona)
    for app, prefix, *rest in PERSONA_KEYS:
        names = {prefix + p for p, found in apps.items() if app in found}
        for name in sorted(names | {n for n in held if n.startswith(prefix)}):
            rows.append(dict(zip(fields, [name, *rest]), persona=name[len(prefix):], required=False))
    return rows


def key_source(manager, name):
    """(value, record, reason) of a key Haven can read. reason: why it is not checked, else None."""
    if name == RUNPOD_SECRET:      # the stack env file, so a key typed there by hand is covered
        try:
            value = manager.host.stack_env().read_value()
        except Exception:  # noqa: BLE001 - an unreadable file says nothing about the key
            return None, {}, UNCHECKABLE
        return value, {}, None
    entry = manager.store.get('secret', name) or {}
    value = entry.get('value')
    if not isinstance(value, str) or not value:
        return None, entry, ABSENT
    return value, entry, None if entry.get('state', 'stored') in ('active', 'stored') else UNCHECKABLE


def health_record(manager, name):
    """The last check of a key. One that cannot be read counts as never checked."""
    with contextlib.suppress(Refusal, ValueError):
        record = manager.store.get('health', name)
        if record and {'result', 'checked', 'tried', 'unreachable', 'mac'} <= record.keys():
            return record
    return None


def key_mac(store, value):
    """Ties a health result to the value it was for, without keeping the value."""
    return hmac.new(store.key(), b'haven key health\0' + value.encode('utf-8'), hashlib.sha256).hexdigest()


def http_probe(url, headers, data=None):
    """(status, headers, body) of one call: verified HTTPS, no proxy, no redirect. Status 0: no answer."""
    try:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect(),
            urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        request = urllib.request.Request(url, data=data, headers=dict(headers, **{'User-Agent': 'haven-secrets'}))
        try:
            with opener.open(request, timeout=HEALTH_TIMEOUT) as response:
                return response.status, response.headers, response.read(1024 * 1024)
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers, b''
    except Exception:  # noqa: BLE001 - never shown: it could quote a header
        return 0, {}, b''


def json_object(body):
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def key_request(manager, name, value, entry):
    """(url, headers, body, judge) for the one read-only call, or None when the key cannot be checked.

    A value goes out only if it has the form of its own provider's key. judge(status, body) returns WORKS or
    REJECTED, or None for an answer that is no verdict. Only HTTP 401, or the provider's own word, rejects.
    """
    def verdict(accepted, rejected=lambda status, answer: False):
        def judge(status, body):
            answer = json_object(body)
            if status == 401 or rejected(status, answer):
                return REJECTED
            return WORKS if status == 200 and accepted(answer, body) else None
        return judge

    bearer = {'Authorization': 'Bearer ' + value, 'Accept': 'application/json'}
    if name.startswith('openrouter-') and KEY_VALUE.fullmatch(value):
        return OpenRouter.BASE + '/key', bearer, None, verdict(lambda a, _: isinstance(a.get('data'), dict))
    if name == RUNPOD_SECRET and RUNPOD_VALUE.fullmatch(value):
        pod = manager.host.stack_env().pod_id()
        if not pod:
            return None
        query = json.dumps({'query': 'query { pod(input: {podId: "%s"}) { id } }' % pod}).encode('utf-8')
        return (RunPod.URL, dict(bearer, **{'Content-Type': 'application/json'}), query, verdict(
            lambda a, _: isinstance(a.get('data'), dict) and isinstance(a['data'].get('pod'), dict),
            lambda status, a: status == 200 and bool(re.search(
                r'(?i)unauthori[sz]ed|unauthenticated|invalid api key', str(a.get('errors'))))))
    if name.startswith('github-persona-') and GITHUB_VALUE.fullmatch(value):
        return (GitHub.BASE + '/user', dict(bearer, Accept='application/vnd.github+json'), None,
                verdict(lambda a, _: isinstance(a.get('login'), str)))
    if name in (MANAGEMENT['cloudflare'], DNS_SECRET) and CLOUDFLARE_VALUE.fullmatch(value):
        account = (manager.store.get('secret', CLOUDFLARE_TARGET) or {}).get('account')
        if not CLOUDFLARE_ID.fullmatch(account or ''):
            return None

        def status_of(answer):
            result = answer.get('result') if answer.get('success') is True else None
            return result.get('status') if isinstance(result, dict) else None

        return (f'{Cloudflare.BASE}/accounts/{account}/tokens/verify', bearer, None, verdict(
            lambda a, _: status_of(a) == 'active',
            lambda status, a: status == 200 and status_of(a) in ('disabled', 'expired')))
    if name == R2_SECRET:      # the copy in the store; r2.env is not read
        found = re.fullmatch(r'([0-9a-f]{32})_(default|eu|us|fedramp)_([a-z0-9][a-z0-9-]{1,61}[a-z0-9])',
                             str(entry.get('bucket')))
        ident = entry.get('ident')
        if not found or not isinstance(ident, str) or not CLOUDFLARE_ID.fullmatch(ident) \
                or not CLOUDFLARE_VALUE.fullmatch(value):
            return None
        account, jurisdiction, bucket = found.groups()
        host = f'{account}{"" if jurisdiction == "default" else "." + jurisdiction}.r2.cloudflarestorage.com'
        path, query = f'/{bucket}', 'list-type=2&max-keys=1'
        headers = s3_headers(host, path, query, *r2_pair(ident, value), time.strftime('%Y%m%dT%H%M%SZ', time.gmtime()))
        return f'https://{host}{path}?{query}', headers, None, verdict(lambda _, body: b'<ListBucketResult' in body)
    return None


def record_github_expiry(manager, name, value, headers):
    day = (headers.get('GitHub-Authentication-Token-Expiration') or '')[:10]
    day = day if REMINDER_DATE.fullmatch(day) and valid_date(day) else None
    with contextlib.suppress(Busy), apply_lock():
        entry = manager.store.get('secret', name)
        if entry and entry.get('value') == value and entry.get('expires') != day:
            entry.update(expires=day, expiry='date' if day else 'never')
            manager.store.put('secret', name, entry)


def check_key(manager, name, due_only, down):
    """One key's check. It writes only the health record, never a key, and restarts nothing."""
    value, entry, reason = key_source(manager, name)
    record = health_record(manager, name)
    if value is None:
        if record:
            manager.store.delete('health', name)
        return
    mac, now = key_mac(manager.store, value), int(manager.clock())
    if record and record.get('mac') != mac:
        record = None         # the key was replaced since
    if due_only and record and 0 <= now - record['tried'] < (HEALTH_RETRY if record['unreachable'] else HEALTH_EVERY):
        return
    request = None if reason else key_request(manager, name, value, entry)
    result, checked, unreachable = UNCHECKABLE, None, False
    if request:
        url, headers, data, judge = request
        host = urllib.parse.urlsplit(url).hostname
        status, answered, body = (0, {}, b'') if host in down else http_probe(url, headers, data)
        if status in (0, 429) or status >= 500:
            down.add(host)    # its other keys would only wait for the same outage
        result, checked = judge(status, body), now
        if key_source(manager, name)[0] != value:
            return            # replaced during the call: the answer is about the old key
        if result is None:    # keep the last answer and its date
            last = record if record and record['result'] in (WORKS, REJECTED) else None
            result, checked, unreachable = (last['result'], last['checked'], True) if last else (UNREACHABLE, None, True)
        elif result == WORKS and name.startswith('github-persona-'):
            record_github_expiry(manager, name, value, answered)
    manager.store.put('health', name, {'result': result, 'checked': checked, 'tried': now,
                                       'unreachable': unreachable, 'mac': mac})


def check_keys(manager, due_only=False):
    """Check every key Haven can read. One that fails never stops the others."""
    down = set()
    for row in expected_keys(manager):
        if row['handling'] == 'reminder':
            continue
        try:
            check_key(manager, row['name'], due_only, down)
        except Exception as exc:  # noqa: BLE001 - never a traceback, and the other keys still run
            say(f'{row["name"]}: health check: unexpected {type(exc).__name__}.', sys.stderr)


def filling_reminder(row, reminders):
    """The name of the owner's reminder for this row's key, or None."""
    if row['name'] in reminders:
        return row['name']
    if row['handling'] == 'reminder':      # another name, but it says which key: "RunPod pod Tailscale auth key"
        plain = lambda text: re.sub(r'[^a-z0-9]', '', str(text).lower())
        for name, data in sorted(reminders.items()):
            if plain(row['credential']) in plain(name) or plain(row['credential']) in plain(data.get('use')):
                return name
    return None


def key_rows(manager):
    """Every expected key with its health: names, fixed words, whole numbers and dates."""
    reminders = {name: manager.store.get('reminder', name) for name in manager.store.names('reminder')}
    rows = []
    for row in expected_keys(manager):
        filled = filling_reminder(row, reminders)
        health, checked, unreachable, date, disabled = ABSENT, None, False, None, False
        if row['handling'] == 'reminder':
            health = UNCHECKABLE if filled else ABSENT
        else:
            value, entry, reason = key_source(manager, row['name'])
            if value is not None:
                record = health_record(manager, row['name'])
                if record and record.get('mac') == key_mac(manager.store, value):
                    health, checked, unreachable = record['result'], record['checked'], record['unreachable']
                else:
                    health = None      # not checked yet
                if reason:
                    health, checked, disabled = UNCHECKABLE, None, True
                date = entry.get('expires')
            elif reason == UNCHECKABLE:
                health = UNCHECKABLE
        if filled:
            date = reminders[filled].get('date')
        date = date if isinstance(date, str) and REMINDER_DATE.fullmatch(date) and valid_date(date) else None
        rows.append(dict(row, health=health, checked=checked, unreachable=unreachable, date=date, reminder=filled,
                         disabled=disabled))
    return rows


def key_health(manager, runpod_checked=False):
    """(level, text) rows for doctor.sh about the expected keys."""
    now, found = manager.clock(), []
    for row in key_rows(manager):
        name, health, checked = row['name'], row['health'], row['checked']
        if (name == RUNPOD_SECRET and runpod_checked) or row['disabled']:
            continue
        since = '' if checked is None else f' since {now_iso(checked)[:10]}'
        if health == REJECTED:
            found.append(('fail', f'{name}: {row["provider"]} rejected the key (checked {now_iso(checked)[:10]})'))
        elif row['handling'] == 'reminder':
            if row['date'] is None:
                found.append(('warn', f'{name}: no renewal date is set; run reminder-set {name}'))
        elif health == ABSENT:
            if row['required']:
                found.append(('warn', f'{name}: expected, but not set up'))
        elif health == UNCHECKABLE:
            found.append(('warn', f'{name}: the key cannot be checked'))
        elif checked is None or now - checked > HEALTH_STALE:
            found.append(('warn', f'{name}: the key has not been checked{since}; run test-keys'))
    return found


# --- Input, locks, commands ----------------------------------------------------------------------

def read_value(fd=None, stdin=None, pattern=KEY_VALUE, what='OpenRouter management key'):
    """Read a value from fd N, standard input (if not a terminal) or a hidden prompt."""
    if fd is not None:
        chunks = []
        with os.fdopen(os.dup(fd), 'rb') as handle:
            chunks.append(handle.read(4097))
        raw = b''.join(chunks)
    else:
        stream = stdin or sys.stdin
        if stream.isatty():
            raw = getpass.getpass(f'{what} (hidden): ').encode('utf-8', 'replace')
        else:
            raw = stream.buffer.read(4097)
    if len(raw) > 4096:
        raise Refusal('The value is too long.')
    text = raw.decode('ascii', 'replace').rstrip('\r\n')
    SCRUB.add(text)
    if not pattern.fullmatch(text):
        raise Refusal(f'The value is not in the form of the {what}.')
    return text


@contextlib.contextmanager
def apply_lock(environ=os.environ):
    """The persona apply lock: reuse the admin agent's descriptor, or take it without waiting."""
    given = environ.get('HAVEN_APPLY_LOCK_FD')
    if given:
        if not re.fullmatch(r'[3-9]|[1-9][0-9]{1,3}', given) or not os.path.samefile(f'/proc/self/fd/{given}', APPLY_LOCK):
            raise Refusal('HAVEN_APPLY_LOCK_FD is not the persona apply lock.')
        fd, own = int(given), False
    else:
        fd, own = os.open(APPLY_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600), True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy() from None
        yield
    finally:
        if own:
            os.close(fd)


class Busy(Exception):
    pass


def parse(argv):
    """Strict hand parsing. Nothing from argv is echoed back."""
    if not argv:
        raise Refusal('Usage: haven-secrets.py COMMAND ... (see the module help).')
    command, rest = argv[0], argv[1:]
    options = {'fd': None, 'limit': DEFAULT_LIMIT, 'take_over': False, 'json': False, 'policy': {},
               'preset': None, 'repos': [], 'app': 'hermes'}
    positional = []
    i = 0
    while i < len(rest):
        arg = rest[i]
        if arg == '--take-over':
            options['take_over'] = True
        elif arg == '--json':
            options['json'] = True
        elif arg in ('--stale', '--due', '--runpod-checked'):
            options[arg[2:]] = True
        elif arg == '--app':
            i += 1
            if i >= len(rest) or rest[i] not in APP_PREFIX:
                raise Refusal('--app needs hermes or canvas.')
            options['app'] = rest[i]
        elif arg in ('--preset', '--repo'):
            i += 1
            if i >= len(rest):
                raise Refusal('A flag is missing its value.')
            if arg == '--preset':
                options['preset'] = rest[i]
            else:
                options['repos'].append(rest[i])
        elif arg in ('--fd', '--limit', '--interval-days', '--hour', '--auto', '--every'):
            i += 1
            if i >= len(rest):
                raise Refusal('A flag is missing its value.')
            if arg == '--auto':
                if rest[i] not in ('on', 'off'):
                    raise Refusal('--auto needs on or off.')
                options['policy']['auto'] = rest[i] == 'on'
            elif arg in ('--interval-days', '--hour'):
                if not re.fullmatch(r'[0-9]{1,3}', rest[i]):
                    raise Refusal(f'{arg} needs a whole number.')
                options['policy']['interval_days' if arg == '--interval-days' else 'hour'] = int(rest[i])
            elif arg == '--every':
                if not re.fullmatch(r'[0-9]{1,3}', rest[i]) or not MIN_INTERVAL <= int(rest[i]) <= MAX_INTERVAL:
                    raise Refusal(f'--every must be from {MIN_INTERVAL} to {MAX_INTERVAL} days.')
                options['every'] = int(rest[i])
            elif arg == '--fd':
                if not re.fullmatch(r'[3-9]|[1-9][0-9]{1,3}', rest[i]):
                    raise Refusal('--fd needs a descriptor number.')
                options['fd'] = int(rest[i])
            else:
                if not re.fullmatch(r'[0-9]{1,4}', rest[i]) or not MIN_LIMIT <= int(rest[i]) <= MAX_LIMIT:
                    raise Refusal(f'--limit must be a whole number of USD from {MIN_LIMIT} to {MAX_LIMIT}.')
                options['limit'] = int(rest[i])
                options['policy']['limit'] = int(rest[i])
        elif arg.startswith('-'):
            raise Refusal('Unknown option.')
        else:
            positional.append(arg)
        i += 1
    shapes = {'set-management': 1, 'renew-management': 1, 'create': 1, 'rotate': 1, 'disable': 1, 'enable': 1, 'delete': 1,
              'recover': (0, 1), 'list': 0, 'refresh-expiry': 0, 'policy': 1, 'reminder-set': 3, 'reminder-remove': 1, 'reminder-done': 1,
              'rotate-due': 0, 'health': 0, 'test-keys': 0, 'check': 0, 'set-runpod': 0,
              'set-github': 1, 'delete-github': 1,
              'cloudflare-target': 2, 'rotate-dns': 0, 'policy-dns': 0, 'rotate-r2': 0, 'policy-r2': 0}
    if command not in shapes:
        raise Refusal('Unknown command.')
    allowed = shapes[command] if isinstance(shapes[command], tuple) else (shapes[command],)
    if len(positional) not in allowed:
        raise Refusal('Wrong number of arguments.')
    if options['fd'] is not None and command not in ('set-management', 'set-runpod', 'set-github'):
        raise Refusal('--fd applies to set-management, set-runpod and set-github only.')
    if options['app'] != 'hermes' and command not in ('create', 'rotate', 'disable', 'enable', 'delete', 'recover', 'policy'):
        raise Refusal('--app does not apply to this command.')
    if (options['preset'] or options['repos']) and command != 'set-github':
        raise Refusal('--preset and --repo apply to set-github only.')
    if options['limit'] != DEFAULT_LIMIT and command not in ('create', 'policy'):
        raise Refusal('--limit applies to create and policy only.')
    if (options['json'] and command != 'list') or (options['policy'].keys() - {'limit'} and command not in ('policy', 'policy-dns', 'policy-r2')):
        raise Refusal('That option does not apply to this command.')
    if command == 'renew-management' and positional != ['cloudflare']:
        raise Refusal('Only the Cloudflare management token can be renewed.')
    if command in ('policy-dns', 'policy-r2') and 'limit' in options['policy']:
        raise Refusal('A Cloudflare token has no limit.')
    if options.get('due') and (command != 'rotate-r2' or options['take_over']):
        raise Refusal('--due applies to rotate-r2 only, without --take-over.')
    if command in ('policy', 'policy-dns', 'policy-r2') and not options['policy']:
        raise Refusal('Give at least one setting to change.')
    if options.get('every') and command != 'reminder-set':
        raise Refusal('--every applies to reminder-set only.')
    if options.get('runpod-checked') and command != 'health':
        raise Refusal('--runpod-checked applies to health only.')
    if options.get('stale') and command != 'refresh-expiry':
        raise Refusal('--stale applies to refresh-expiry only.')
    if options['take_over'] and command not in ('create', 'rotate', 'set-github', 'rotate-dns', 'rotate-r2'):
        raise Refusal('--take-over applies to create, rotate, rotate-dns, rotate-r2 and set-github only.')
    return command, positional, options


def make_manager(provider=None, host=None, store=None, checkpoint=None):
    provider = provider or PROVIDERS['openrouter']()
    return Manager(store or Store(), provider, host or Host(), checkpoint=checkpoint)


def for_app(manager, app):
    if app == 'dns':
        return DnsManager.of(manager)
    return CanvasManager.of(manager) if app == 'canvas' else manager


def check_due_keys(manager):
    try:
        check_keys(manager, due_only=True)
    except Exception as exc:  # noqa: BLE001 - a health check never fails the timer run
        say(f'key health: unexpected {type(exc).__name__}.', sys.stderr)


def rotate_due(manager_factory):
    """One timer run. The lock is taken per key, so the console is never held for the whole run."""
    manager = manager_factory()
    names = manager.store.names('secret')
    # A first Canvas key that is not settled yet has only a pending record.
    names += [n for n in manager.store.names('pending')
              if (app_of(n)[0] == 'canvas' or n == DNS_SECRET) and n not in names]
    if not names:
        check_due_keys(manager)        # a key typed into the stack env file has no record
        return OK
    failed = busy = False
    try:
        with apply_lock():
            manager.refresh_expiry(stale_only=True)
    except Busy:
        busy = True
    except Exception as exc:  # noqa: BLE001 - a date lookup never stops the rotations
        say(f'expiry refresh: unexpected {type(exc).__name__}.', sys.stderr)
    for name in names:
        if name.startswith('github-persona-'):
            try:
                with apply_lock():
                    revoke_old(manager_factory(), name, GitHub())
            except Busy:
                busy = True
            except Exception as exc:  # noqa: BLE001 - a revocation retry never stops the rotations
                say(f'{name}: unexpected {type(exc).__name__}.', sys.stderr)
            continue
        app, persona = {DNS_SECRET: ('dns', 'dns'), MANAGEMENT['cloudflare']: ('lease', None)}.get(name) or app_of(name)
        if app is None:
            continue
        who = {'hermes': persona, 'dns': 'DNS token', 'lease': 'Cloudflare management token'}.get(app, f'{persona} (Canvas)')
        try:
            with apply_lock():
                result = (renew_management(manager_factory()) if app == 'lease' else
                          for_app(manager_factory(), app).rotate_if_due(persona))
            if result:
                say(f'{who}: {result}.')
        except Busy:
            busy = True
            say(f'{who}: a persona change is running; trying again at the next run.', sys.stderr)
        except NotReady as exc:
            busy = True
            say(f'{who}: {exc} Trying again at the next run.', sys.stderr)
        except ExternalChange:
            failed = True
            say(f'{who}: the key was changed outside Haven; nothing was replaced.', sys.stderr)
        except (Refusal, Failed, ProviderError) as exc:
            failed = True
            say(f'{who}: {exc}', sys.stderr)
        except Exception as exc:  # noqa: BLE001 - never a traceback, and the other keys still run
            failed = True
            say(f'{who}: unexpected {type(exc).__name__}.', sys.stderr)
    check_due_keys(manager_factory())      # last, so no provider's outage delays a rotation
    return FAILED if failed else BUSY if busy else OK


def r2_due(r2):
    """One run of haven-r2-rotation.timer: settle a waiting token, then rotate if due and no backup job runs."""
    entry = r2.store.get('secret', R2_SECRET)
    if not r2.store.get('pending', R2_SECRET) and entry and r2.due(entry):
        r2.idle()
    result = r2.recover('r2') if r2.store.get('pending', R2_SECRET) else r2.rotate_if_due('r2')
    if result:
        say(f'R2 token: {result}.')


def run_command(argv, manager_factory=make_manager, stdin=None, runpod_factory=RunPod, github_factory=GitHub):
    command, positional, options = parse(argv)
    if os.geteuid() != 0 and not TEST_MODE:
        raise Refusal('Run as root.')
    if command == 'set-runpod':
        value = read_value(options['fd'], stdin, RUNPOD_VALUE, 'RunPod API key')
        with apply_lock():
            set_runpod(manager_factory(), value, runpod_factory())
        say('The RunPod key was tested, installed and Open WebUI restarted. Open WebUI may still use a key saved in '
            'the RunPod function settings: clear RUNPOD_API_KEY there. The pod template has its own copy of the RunPod '
            'key: replace it there too, or the pod cannot shut itself down and keeps billing. Only then delete the old '
            'key at RunPod.')
        return OK
    if command == 'set-github':
        value = read_value(options['fd'], stdin, GITHUB_VALUE, 'fine-grained GitHub token')
        with apply_lock():
            done = set_github(manager_factory(), positional[0], value, options['preset'], options['repos'],
                              github_factory(), options['take_over'])
        say(f'{positional[0]}: the token was tested, installed and Hermes restarted.')
        if done['foreign']:
            say('The token that was there before was not held by Haven: delete it at GitHub yourself.')
        if not done['revoked']:
            say('The previous token is not revoked yet; Haven tries again each hour.')
        return OK
    if command == 'delete-github':
        with apply_lock():
            say(f'{positional[0]}: {manager_factory().delete_github(positional[0], github_factory())}.')
        return OK
    if command == 'rotate-due':
        return rotate_due(manager_factory)
    if command == 'test-keys':
        manager = manager_factory()
        check_keys(manager)
        for row in key_rows(manager):
            checked = f' (checked {now_iso(row["checked"])[:10]})' if row['checked'] is not None else ''
            late = '; no answer this time' if row['unreachable'] else ''
            say(f'{row["name"]}: {row["health"] or "not checked yet"}{checked}{late}')
        return OK
    if command == 'health':
        manager = manager_factory()
        found, keys = manager.health(), key_health(manager, options.get('runpod-checked', False))
        if keys:
            found = [row for row in found if row[0] != 'pass'] + keys
        for level, text in found + [
                ('fail' if row['code'] in ('shared', 'infrastructure') else 'warn',
                 f'{row["name"]} {CHECK_TEXT[row["code"]]}: {", ".join(row["personas"]) or "Haven"}')
                for row in manager.check()['findings']]:
            say(f'{level}\t{text}')
        return OK
    if command == 'check':
        say(json.dumps(manager_factory().check(), sort_keys=True, separators=(',', ':')))
        return OK
    if command == 'list' and options['json']:
        manager = manager_factory()
        listing = dict(manager.listing(), keys=key_rows(manager))
        say(json.dumps(listing, sort_keys=True, separators=(',', ':')))
        return OK
    if command == 'list':
        manager = manager_factory()
        for name in manager.store.names('secret'):
            data = manager.store.get('secret', name)
            pending = ' pending' if name in manager.store.names('pending') else ''
            say(f'{name} state={STATE_TEXT.get(data.get("state"), "stored")} limit={count(data.get("limit"))} '
                f'rotated={count(data.get("rotated"))} result={RESULT_TEXT.get(data.get("result"), "-")}{pending}')
        return OK
    if command == 'set-management':
        if positional[0] not in MANAGEMENT:
            raise Refusal('Unknown provider.')
        manager = manager_factory()
        if positional[0] == 'cloudflare':
            value = read_value(options['fd'], stdin, CLOUDFLARE_VALUE, 'Cloudflare account token')
            with apply_lock():
                day = set_cloudflare_management(manager, value)
            say('The Cloudflare management token was tested and stored. ' + (f'It expires {day}.' if day else
                'It has no expiry date: make one that has, or set a replace-by date with reminder-set.'))
            return OK
        value = read_value(options['fd'], stdin)
        try:
            manager.provider.verify_management(value)
        except ProviderError as exc:
            raise Failed(f'The provider did not accept the management key. {exc}') from None
        manager.store.put('secret', MANAGEMENT[positional[0]], {'value': value, 'stored': int(time.time())})
        say('The OpenRouter management key was tested and stored.')
        try:
            with apply_lock():
                found = manager.look_up_expiry(MANAGEMENT[positional[0]])
            say('Expiry lookup: ' + EXPIRY_TEXT.get(found, 'failed') + '.')
        except Busy:
            say('Expiry lookup: left for the next refresh.')
        return OK
    with apply_lock():
        manager = manager_factory()
        manager.limit = options['limit']
        if command == 'recover':
            todo = [(options['app'], positional[0])] if positional else [
                app_of(n) for n in manager.store.names('pending') if app_of(n)[0]]
            if not positional and manager.store.get('pending', DNS_SECRET):
                say(f'DNS token: {DnsManager.of(manager).recover("dns")}')
            for app, persona in todo:
                say(f'{persona}{" (Canvas)" if app == "canvas" else ""}: '
                    f'{for_app(manager, app).recover(persona) or "nothing pending"}')
            return OK
        if command == 'refresh-expiry':
            manager.refresh_expiry(stale_only=options.get('stale', False))
            say('Expiry dates refreshed.')
            return OK
        if command == 'cloudflare-target':
            set_cloudflare_target(manager, *positional)
            say('The Cloudflare account and zone were recorded.')
            return OK
        if command == 'renew-management':
            say(f'Cloudflare management token: {renew_management(manager, now=True)}.')
            return OK
        if command in ('rotate-dns', 'policy-dns'):
            dns = DnsManager.of(manager)
            if command == 'policy-dns':
                say(f'DNS token: {dns.set_policy("dns", options["policy"])}.')
                return OK
            entry = manager.store.get('secret', DNS_SECRET)
            result = dns.rotate('dns', take_over=options['take_over'], create=not entry)
            say(f'DNS token: {result}. Caddy uses the new token.')
            if options['take_over']:
                say('If the token that was there before was made by hand, delete it at Cloudflare yourself.')
            return OK
        if command in ('rotate-r2', 'policy-r2'):
            if options.get('due') and R2_SECRET not in manager.store.names('secret') + manager.store.names('pending'):
                return OK
            r2 = R2Manager.of(manager)
            if command == 'policy-r2':
                say(f'R2 token: {r2.set_policy("r2", options["policy"])}.')
            elif options.get('due'):
                r2_due(r2)
            else:
                say(f'R2 token: {r2.rotate("r2", options["take_over"], create=not manager.store.get("secret", R2_SECRET))}.')
                say('Both tokens work until then. Haven checks every hour, then deletes the old token by itself, '
                    'or puts it back if the backup fails.')
            return OK
        if command == 'reminder-set':
            say(manager.set_reminder(*positional, every=options.get('every')))
            return OK
        if command == 'reminder-done':
            say(manager.reminder_done(positional[0]))
            return OK
        if command == 'reminder-remove':
            say(manager.remove_reminder(positional[0]))
            return OK
        persona, manager = positional[0], for_app(manager, options['app'])
        if command == 'policy':
            say(f'{persona}: {manager.set_policy(persona, options["policy"])}.')
            return OK
        if command == 'create':
            result = manager.rotate(persona, take_over=options['take_over'], create=True)
        elif command == 'rotate':
            result = manager.rotate(persona, take_over=options['take_over'])
        elif command == 'disable':
            result = manager.disable(persona)
        elif command == 'enable':
            result = manager.disable(persona, enable=True)
        else:
            result = manager.delete(persona)
        say(f'{persona}: {"Canvas " if manager.app == "canvas" else ""}key {result}.')
        if manager.app == 'canvas' and result in ('created', 'rotated'):
            say(f'In Canvas, link an LLM profile to the connection "{CANVAS_CONNECTION}" once. A conversation that already '
                'existed keeps its old key until you pick its model again.')
        return OK


def main(argv=None, manager_factory=make_manager, stdin=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        return run_command(argv, manager_factory, stdin)
    except Busy:
        say('A persona change or a backup job is running. Try again when it has finished.', sys.stderr)
        return BUSY
    except ExternalChange:
        say('The key was changed outside Haven, in a Hermes profile, in Canvas, in the DNS token file or in r2.env. The rotation stopped and nothing was replaced. '
            'Run it again with --take-over to replace the outside value.', sys.stderr)
        return EXTERNAL
    except Refusal as exc:
        say(f'haven-secrets: {exc}', sys.stderr)
        return REFUSED
    except (Failed, ProviderError) as exc:
        say(f'haven-secrets: {exc}', sys.stderr)
        return RETRY if getattr(exc, 'retry', False) else FAILED
    except KeyboardInterrupt:
        say('haven-secrets: interrupted; a pending record is finished or undone on the next run.', sys.stderr)
        return FAILED
    except Exception as exc:  # noqa: BLE001 - never a traceback, which could show values
        say(f'haven-secrets: unexpected {type(exc).__name__}; nothing more is shown to avoid leaking a value.',
            sys.stderr)
        return FAILED


if __name__ == '__main__':
    sys.excepthook = lambda *_: None
    sys.exit(main())
