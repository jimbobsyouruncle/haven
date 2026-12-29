#!/usr/bin/env python3
"""Manage the private Matrix server's accounts, as root on the host (ADR-0015, #645).

  status                                   needs no admin token
  accounts
  account-add NAME [--display-name TEXT] [--password-stdin]
  account-rename NAME TEXT
  password-reset NAME [--password-stdin]   signs out every device
  account-disable NAME | account-enable NAME
  account-remove NAME --confirm NAME       permanent: the name is never free again
  owner NAME                               mark the owner's account

Every command prints one JSON line: {"ok": true, ...} or {"ok": false, "error": CODE}.
A generated password is in that line once. --password-stdin reads one line (or asks
twice on a terminal). The first change after `enable` makes the @haven-admin service
account and restarts the server twice. Reads never do: until then `accounts` answers
not_set_up. If the stored password is lost while the server still has the account,
setup ends in service_account_conflict and nothing here repairs that.

The admin token and the account's password are kept in the ADR-0014 root-only store
(kind "service", name "matrix-admin"), so no key listing or rotation sees them. They
and every request go to the server on standard input, from inside its container:
/_synapse stays closed in Caddy.

Other root tools (#631) use the same account only through this file: load it as a
module, then
    server = Server()
    server.ready()
    with server.lock():
        server.setup()      # only before a change: may restart the server
        status, body = server.call('GET', '/_synapse/admin/...')
"""
import argparse
import contextlib
import fcntl
import getpass
import importlib.util
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
from urllib.parse import quote, urlencode

HERE = os.path.dirname(os.path.abspath(__file__))


def load_secrets_tool():
    spec = importlib.util.spec_from_file_location('haven_secrets', os.path.join(HERE, 'haven-secrets.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


HS = load_secrets_tool()
TEST = os.environ.get('HAVEN_MATRIX_TEST') == '1'
SERVER_SCRIPT = os.path.join(HERE, 'matrix-server.sh')
STATE = (TEST and os.environ.get('HAVEN_MATRIX_STATE')) or '/etc/haven/matrix'
LOCK = STATE + '.admin.lock' if TEST else '/run/lock/haven-matrix-admin.lock'
ADMIN = 'haven-admin'
RECORD = ('service', 'matrix-admin')
NAME = re.compile(r'[a-z][a-z0-9._-]{0,31}')       # what this tool makes and changes
ROOM = re.compile(r'![!-~]{1,254}')
MAX_TEXT = 100

# Runs inside the container. The request, token included, arrives on stdin.
CLIENT = '''
import json, sys, urllib.error, urllib.request
try:
    ask = json.load(sys.stdin)
    headers = {"Content-Type": "application/json"}
    if ask["token"]:
        headers["Authorization"] = "Bearer " + ask["token"]
    body = None if ask["body"] is None else json.dumps(ask["body"]).encode()
    request = urllib.request.Request("http://127.0.0.1:8008" + ask["path"], body, headers, method=ask["method"])
    try:
        with urllib.request.urlopen(request, timeout=60) as reply:
            status, data = reply.status, reply.read()
    except urllib.error.HTTPError as error:
        status, data = error.code, error.read()
    print(json.dumps({"status": status, "body": json.loads(data or b"{}")}))
except Exception as error:
    sys.exit("failed: " + type(error).__name__)
'''


class Refused(Exception):
    """Carries one of the fixed error codes, never server text or a value."""


def clean(text):
    """A name someone chose: bounded, without control or direction characters."""
    if not isinstance(text, str):
        return ''
    return ''.join(c for c in text if not unicodedata.category(c).startswith('C'))[:MAX_TEXT]


def root_file(path, limit=64 * 1024):
    """The text of a root-controlled file, or None if there is none. Anything else raises."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != HS.ROOT_UID or info.st_mode & 0o022
                or info.st_size > limit):
            raise ValueError('not a root-controlled file')
        return handle.read(limit).decode('utf-8')


def profile_accounts():
    """The accounts that belong to a persona's Hermes profile (#631 writes this file).

    <state>/profiles.json, root 0600:
      {"version": 1, "accounts": {NAME: {"persona": P, "profile": Q, "room": "!id:server"}}}
    "room" is optional. An entry is written before its account is made and removed
    after its removal is complete. No file means none; a bad file refuses.
    """
    try:
        text = root_file(os.path.join(STATE, 'profiles.json'))
        if text is None:
            return {}
        data = json.loads(text)
        if set(data) != {'version', 'accounts'} or data['version'] != 1 or not isinstance(data['accounts'], dict):
            raise ValueError
        for name, row in data['accounts'].items():
            if not (NAME.fullmatch(name) and {'persona', 'profile'} <= set(row) <= {'persona', 'profile', 'room'}
                    and HS.PERSONA_NAME.fullmatch(row['persona']) and HS.PROFILE_NAME.fullmatch(row['profile'])
                    and ('room' not in row or ROOM.fullmatch(row['room']))):
                raise ValueError
        return data['accounts']
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise Refused('record_unreadable') from None


class Server:
    """The running server, as @haven-admin."""

    def __init__(self, store=None, run=subprocess.run, sleep=time.sleep):
        self.store, self.run, self.sleep = HS.Store() if store is None else store, run, sleep
        self._facts, self._token = None, None

    def command(self, argv, data=''):
        try:
            return self.run(argv, input=data, capture_output=True, text=True, timeout=600, check=False)
        except (OSError, subprocess.SubprocessError, UnicodeError):
            raise Refused('host_command_failed') from None

    def script(self, name, data=''):
        return self.command(['bash', SERVER_SCRIPT, name], data)

    def facts(self):
        if self._facts is None:
            result = self.script('facts')
            if result.returncode:
                raise Refused('host_command_failed')
            self._facts = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
        return self._facts

    @contextlib.contextmanager
    def lock(self):
        """One Matrix change at a time."""
        fd = os.open(LOCK, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Refused('busy') from None
            yield
        finally:
            os.close(fd)

    def request(self, method, path, body=None, token=None):
        ask = json.dumps({'method': method, 'path': path, 'body': body, 'token': token})
        result = self.command(['docker', 'exec', '-i', 'haven-synapse', 'python', '-c', CLIENT], ask)
        try:
            answer = json.loads(result.stdout)
            if result.returncode or not isinstance(answer['body'], dict):
                raise ValueError
            return answer['status'], answer['body']
        except (ValueError, KeyError, TypeError):
            raise Refused('not_answering') from None

    def ready(self):
        facts = self.facts()
        if facts.get('enabled') != 'yes' or not facts.get('name'):
            raise Refused('matrix_off')
        if facts.get('directory') != 'encrypted':
            raise Refused('directory_locked')

    def wait(self):
        for _ in range(90):
            with contextlib.suppress(Refused):
                if self.request('GET', '/_matrix/client/versions')[0] == 200:
                    return
            self.sleep(2)
        raise Refused('not_answering')

    def user_id(self, name):
        return '@%s:%s' % (name, self.facts()['name'])

    def login(self, password):
        # One fixed device, so signing in again replaces the old token.
        status, body = self.request('POST', '/_matrix/client/v3/login', {
            'type': 'm.login.password', 'identifier': {'type': 'm.id.user', 'user': ADMIN},
            'password': password, 'device_id': 'HAVENADMIN'})
        if status == 429:
            raise Refused('rate_limited')
        return body.get('access_token') if status == 200 else None

    def token(self):
        """A working token, restarting nothing: the stored one, or a new sign-in with the stored password."""
        if self._token:
            return self._token
        record = self.store.get(*RECORD) or {}
        if record.get('value') and self.request('GET', '/_matrix/client/v3/account/whoami',
                                                token=record['value'])[0] == 200:
            self._token = record['value']
            return self._token
        token = None
        if record.get('password'):
            token = self.login(record['password'])
        elif self.request('GET', '/_matrix/client/versions')[0] != 200:
            raise Refused('not_answering')
        if not token:
            raise Refused('not_set_up')
        return self.adopt(record['password'], token)

    def adopt(self, password, token):
        status, body = self.request('GET', '/_synapse/admin/v2/users/' + quote(self.user_id(ADMIN)), token=token)
        if status != 200 or body.get('admin') not in (True, 1):
            raise Refused('service_account_conflict')
        self.store.put(*RECORD, {'password': password, 'value': token, 'stored': int(time.time())})
        self._token = token
        return token

    def setup(self):
        """Before a change: close a registration left open, and make the service account if none works."""
        if self.facts().get('registration') == 'open':
            if self.script('start').returncode:
                raise Refused('setup_failed')
            self.facts()['registration'] = 'closed'
        self.wait()
        try:
            self.token()
            return
        except Refused as error:
            if str(error) != 'not_set_up':
                raise
        record = self.store.get(*RECORD) or {}
        if not record.get('password'):
            # Stored before the account exists, so an interruption never loses it.
            record = {'password': secrets.token_urlsafe(48)}
            self.store.put(*RECORD, record)
        made = self.script('register-admin', record['password'] + '\n')
        if 'a deploy is running' in made.stderr:
            raise Refused('busy')
        self.wait()
        token = self.login(record['password'])
        if not token:
            taken = 'M_USER_IN_USE' in made.stderr
            raise Refused('service_account_conflict' if taken else 'setup_failed')
        self.adopt(record['password'], token)

    def call(self, method, path, body=None):
        return self.request(method, path, body, self.token())


class Accounts:
    def __init__(self, server):
        self.server = server
        self.profiles = profile_accounts()

    def ask(self, method, path, body=None, want=200):
        status, answer = self.server.call(method, path, body)
        if status != want:
            raise Refused('rate_limited' if status == 429 else 'server_error')
        return answer

    def path(self, prefix, name):
        return prefix + quote(self.server.user_id(name))

    def find(self, name):
        """One account, as the first step of a change: names already refused restart nothing."""
        self.server.setup()
        status, body = self.server.call('GET', self.path('/_synapse/admin/v2/users/', name))
        if status == 404 and body.get('errcode') == 'M_NOT_FOUND':
            return None
        if status != 200:
            raise Refused('server_error')
        return body

    def owner(self):
        try:
            text = root_file(os.path.join(STATE, 'owner'))
            if text is None:
                return None
            if not NAME.fullmatch(text.rstrip('\n')):
                raise ValueError
            return text.rstrip('\n')
        except (OSError, ValueError):
            raise Refused('record_unreadable') from None

    def persona_names(self):
        """Declared personas and every name that was ever given an identity."""
        try:
            names = set(HS.Host().personas())
            data = os.path.dirname(self.server.facts()['data'])
            ledger = root_file(os.path.join(data, '.persona-identities')) or ''
            return names | {line.split(':', 1)[0] for line in ledger.splitlines()}
        except (OSError, ValueError, KeyError, HS.Refusal):
            raise Refused('record_unreadable') from None

    def target(self, name):
        """An account a write may change."""
        if not NAME.fullmatch(name):
            raise Refused('bad_name')
        if name == ADMIN:
            raise Refused('service_account')
        if name in self.profiles:
            raise Refused('persona_account')
        found = self.find(name)
        if found is None:
            raise Refused('unknown_account')
        if found.get('deactivated'):
            raise Refused('removed_account')
        return found

    def not_owner(self, name):
        owner = self.owner()
        if owner is None:
            raise Refused('owner_not_set')      # which account to protect is not known yet
        if name == owner:
            raise Refused('owner_account')

    def listing(self):
        owner, rows, start = self.owner(), [], '0'
        while start is not None and len(rows) < 1000:
            query = urlencode({'from': start, 'limit': 100, 'guests': 'false', 'deactivated': 'true', 'locked': 'true'})
            page = self.ask('GET', '/_synapse/admin/v2/users?' + query)
            for user in page.get('users', []):
                name = clean(user.get('name', '').partition(':')[0].lstrip('@'))
                if name == ADMIN:
                    continue
                profile = self.profiles.get(name, {})
                rows.append({
                    'name': name, 'user_id': clean(user.get('name')),
                    'display_name': clean(user.get('displayname')),
                    'state': 'removed' if user.get('deactivated') else 'disabled' if user.get('locked') else 'active',
                    'kind': 'persona' if profile else 'owner' if name == owner else 'person',
                    'persona': profile.get('persona'), 'profile': profile.get('profile')})
            start = page.get('next_token')
        return {'accounts': rows, 'truncated': start is not None}

    def add(self, name, display, password):
        if not NAME.fullmatch(name):
            raise Refused('bad_name')
        if name == ADMIN or name in self.profiles or name in self.persona_names():
            raise Refused('reserved_name')
        display = check_text(name if display is None else display)
        # The server's PUT would silently replace an existing account's password.
        found = self.find(name)
        if found is not None:
            raise Refused('name_removed' if found.get('deactivated') else 'name_taken')
        generated = None if password else secrets.token_urlsafe(18)
        self.ask('PUT', self.path('/_synapse/admin/v2/users/', name),
                 {'password': password or generated, 'displayname': display, 'admin': False}, want=201)
        return shown({'name': name, 'user_id': self.server.user_id(name)}, generated)

    def rename(self, name, display):
        self.target(name)
        self.ask('PUT', self.path('/_synapse/admin/v2/users/', name), {'displayname': check_text(display)})
        return {'name': name}

    def reset(self, name, password):
        self.target(name)
        generated = None if password else secrets.token_urlsafe(18)
        self.ask('POST', self.path('/_synapse/admin/v1/reset_password/', name),
                 {'new_password': password or generated, 'logout_devices': True})
        return shown({'name': name}, generated)

    def enable(self, name, enabled):
        self.target(name)
        if not enabled:
            self.not_owner(name)
        self.ask('PUT', self.path('/_synapse/admin/v2/users/', name), {'locked': not enabled})
        return {'name': name, 'state': 'active' if enabled else 'disabled'}

    def remove(self, name, confirm):
        if confirm != name:
            raise Refused('not_confirmed')
        self.target(name)
        self.not_owner(name)
        self.ask('POST', self.path('/_synapse/admin/v1/deactivate/', name), {'erase': True})
        if not (self.find(name) or {}).get('deactivated'):
            raise Refused('not_confirmed_by_server')
        return {'name': name, 'state': 'removed'}

    def mark_owner(self, name):
        if self.target(name).get('locked'):
            raise Refused('disabled_account')
        self.owner()      # a damaged record is not silently replaced
        fd, new = tempfile.mkstemp(dir=STATE, prefix='.owner.')      # 0600
        with os.fdopen(fd, 'w') as handle:
            handle.write(name + '\n')
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(new, os.path.join(STATE, 'owner'))
        return {'name': name}


def shown(result, generated):
    if generated:
        result['password'] = generated
    return result


def check_text(text):
    if not text.strip() or clean(text) != text:
        raise Refused('bad_display_name')
    return text


def read_password(stream):
    if stream.isatty():
        password = getpass.getpass('Password (16 characters or more): ')
        if getpass.getpass('The same password again: ') != password:
            raise Refused('passwords_differ')
    else:
        password = stream.readline(1024).rstrip('\n')
    if not 16 <= len(password) <= 128 or not password.isprintable():
        raise Refused('bad_password')
    return password


def status(server):
    facts = server.facts()
    result = {'enabled': facts.get('enabled') == 'yes', 'server_name': facts.get('name') or None,
              'directory': facts.get('directory') or 'unreadable', 'container': facts.get('health') or 'none',
              'version': None, 'service_account': None, 'storage': None, 'settings': None}
    with contextlib.suppress(Refused):
        code, body = server.request('GET', '/_synapse/admin/v1/server_version')
        if code == 200:
            result['version'] = clean(body.get('server_version'))
    if result['directory'] != 'encrypted':
        return result
    with contextlib.suppress(HS.Refusal, OSError):
        result['service_account'] = bool((server.store.get(*RECORD) or {}).get('value'))
    data = os.path.join(facts.get('data', ''), 'synapse')
    with contextlib.suppress(OSError):
        space = os.statvfs(data)
        sizes = {'database_bytes': 0, 'media_bytes': 0}
        for folder, _, files in os.walk(data):
            key = 'database_bytes' if folder == data else 'media_bytes'
            for file in files:
                if folder != data or file.startswith('homeserver.db'):
                    with contextlib.suppress(FileNotFoundError):
                        sizes[key] += os.lstat(os.path.join(folder, file)).st_size
        result['storage'] = dict(sizes, free_bytes=space.f_bavail * space.f_frsize)
    with contextlib.suppress(OSError, ValueError, KeyError):
        with open(os.path.join(facts.get('data', ''), 'config', 'homeserver.yaml'), encoding='utf-8') as handle:
            config = json.load(handle)
        result['settings'] = {
            'max_upload': config['max_upload_size'],
            'media_expires_after': config['media_retention']['local_media_lifetime'],
            'federation': config['send_federation'], 'registration': config['enable_registration'],
            'guests': config['allow_guest_access'], 'url_previews': config['url_preview_enabled'],
            'people_search': config['user_directory']['enabled']}
    return result


def parse(argv):
    class Parser(argparse.ArgumentParser):
        def error(self, message):      # argparse would echo the arguments
            raise Refused('usage')

    parser = Parser(prog='matrix-admin.py', add_help=False, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True, parser_class=Parser)
    for command in ('status', 'accounts', 'account-add', 'account-rename', 'password-reset', 'account-disable',
                    'account-enable', 'account-remove', 'owner'):
        sub = commands.add_parser(command, add_help=False, allow_abbrev=False)
        if command not in ('status', 'accounts'):
            sub.add_argument('name')
        if command == 'account-add':
            sub.add_argument('--display-name')
        if command == 'account-rename':
            sub.add_argument('display_name')
        if command in ('account-add', 'password-reset'):
            sub.add_argument('--password-stdin', action='store_true')
        if command == 'account-remove':
            sub.add_argument('--confirm', required=True)
    return parser.parse_args(argv)


def run(args, server, stdin):
    if args.command == 'status':
        return status(server)
    password = read_password(stdin) if getattr(args, 'password_stdin', False) else None
    server.ready()
    with server.lock():
        accounts = Accounts(server)      # a damaged record refuses before anything changes
        if args.command == 'accounts':
            return accounts.listing()
        if args.command == 'account-add':
            return accounts.add(args.name, args.display_name, password)
        if args.command == 'account-rename':
            return accounts.rename(args.name, args.display_name)
        if args.command == 'password-reset':
            return accounts.reset(args.name, password)
        if args.command == 'account-remove':
            return accounts.remove(args.name, args.confirm)
        if args.command == 'owner':
            return accounts.mark_owner(args.name)
        return accounts.enable(args.name, args.command == 'account-enable')


def main(argv=None, server=None, stdin=None):
    try:
        args = parse(sys.argv[1:] if argv is None else argv)
        if os.geteuid() != 0 and not TEST:
            raise Refused('not_root')
        result, code = dict(run(args, server or Server(), stdin or sys.stdin), ok=True), 0
    except Refused as error:
        result, code = {'ok': False, 'error': str(error)}, 1
    except HS.Refusal:
        result, code = {'ok': False, 'error': 'store_unavailable'}, 1
    except KeyboardInterrupt:
        result, code = {'ok': False, 'error': 'interrupted'}, 1
    except Exception:  # noqa: BLE001 - never a traceback, which could show values
        result, code = {'ok': False, 'error': 'internal'}, 1
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == '__main__':
    sys.excepthook = lambda *_: None
    sys.exit(main())
