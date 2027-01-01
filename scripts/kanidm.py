#!/usr/bin/env python3
"""The owner's root tool for the Kanidm login server (ADR-0016, #681).

    sudo ./scripts/kanidm.py enable              turn it on (asks for the name)
    sudo ./scripts/kanidm.py status
    sudo ./scripts/kanidm.py setup              apply a new version's tiles and settings
    sudo ./scripts/kanidm.py create-admin NAME   first admin, prints a setup link
    sudo ./scripts/kanidm.py setup-link NAME     recovery: a new setup link
    sudo ./scripts/kanidm.py sign-in on          Haven signs you in through Kanidm (#683)
    sudo ./scripts/kanidm.py sign-in off         back to the old password; works with Kanidm down
    sudo ./scripts/kanidm.py disable             turn it off, keep the data
    sudo ./scripts/kanidm.py events [COUNT]      recent sign-ins and account changes (#689)

install.sh runs `prepare`: it writes the config, renews the certificate for the
hop from Caddy when it has less than a year left, copies in the log filter
(kanidm/log.py) with a Python to run it, and prints a config hash and the CA
certificate (public). With the Haven sign-in on it also runs `prepare-events`.

Secrets (the recovered idm_admin password, the API token, setup links, the
sign-in client secret) are never printed, logged, or put in arguments or the
environment. The one exception is a setup link, written once to the terminal.
The client secret is in signin/client, readable by root and the auth service
only; while that file exists, Haven signs people in through Kanidm.
Every step can be run again.
"""
import base64
import contextlib
import fcntl
import hashlib
import http.client
import importlib.util
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
TEST = os.environ.get('HAVEN_KANIDM_TEST') == '1'


def _seam(variable, default):
    return (TEST and os.environ.get(variable)) or default


STATE = _seam('HAVEN_KANIDM_STATE', '/etc/haven/kanidm')
TTY = _seam('HAVEN_KANIDM_TTY', '/dev/tty')
INSTALL = [_seam('HAVEN_KANIDM_INSTALL', os.path.join(APP, 'install.sh')), '--non-interactive']
LOCKS = ([STATE + '.lock'] if TEST else ['/run/lock/hybrid-ai-deploy.lock', '/run/lock/haven-deploy.lock'])
TOOL_LOCK = STATE + '.tool.lock' if TEST else '/run/lock/haven-kanidm.lock'
CONTAINER, ADDRESS, PORT = 'haven-kanidm', '172.28.252.2', 8443
PROXY_ADDRESS = '172.28.252.3'          # the only peer whose X-Forwarded-For counts
UID = 10001                             # Kanidm's user in the container
AUTH_UID, AUTH_CONTAINER = 10002, 'haven-auth'
SIGNIN = os.path.join(STATE, 'signin')  # mounted read-only into the auth service
SERVICE, ADMINS, USERS, CLIENT = 'haven_service', 'haven_admins', 'haven_users', 'haven'
RECORD = ('service', 'kanidm-admin')    # ADR-0014 root-only store
NO_CALLBACK = 'https://link-only.invalid/'  # a redirect address nothing can serve
LINK_SECONDS = 3600                     # ADR-0016 allows 24 hours at most
CERT_DAYS, RENEW_SECONDS = 825, 365 * 86400
NAME = re.compile(r'[a-z][a-z0-9_-]{0,31}')
RESERVED = re.compile(r'(admin|idm_.*|haven.*|anonymous)')
LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
DOMAIN = re.compile(rf'(?:{LABEL}\.)+[a-z]{{2,63}}')


class Refused(Exception):
    """A fixed message that holds nothing secret."""


def _run(argv, **options):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False, **options)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise Refused(f'could not run {os.path.basename(argv[0])}') from None


def _read(path):
    try:
        with open(path) as handle:
            return handle.read()
    except OSError:
        return ''


def _recorded_domain():
    return _read(os.path.join(STATE, 'domain')).strip()


def _enabled():
    return os.path.isfile(os.path.join(STATE, 'enabled'))


def _log():
    """kanidm/log.py: the event files (#689), and the filter the container runs."""
    spec = importlib.util.spec_from_file_location('haven_log', os.path.join(APP, 'kanidm', 'log.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _events_directory(config, name):
    """$HAVEN_DATA_DIR/events/<writer>, open to that writer and root only."""
    base = os.path.join(config['data'], 'events')
    owner = 0 if name == 'admin' else int(config['base']) + (UID if name == 'kanidm' else AUTH_UID)
    for path, user, mode in ((base, 0, 0o711), (os.path.join(base, name), owner, 0o700)):
        if os.path.islink(path):
            raise Refused(f'{path} is a symlink')
        os.makedirs(path, exist_ok=True)
        _own(path, user, user, mode)
    return os.path.join(base, name)


def _record(event, result, **fields):
    """One line for an account change. It never stops the change itself."""
    actor = 'root'
    sudo = os.environ.get('SUDO_USER', '')
    if re.fullmatch(r'[a-z_][a-z0-9_.-]{0,31}', sudo) and sudo != 'root':
        actor = 'root (sudo by %s)' % sudo
    try:
        _log()._write(_events_directory(_settings(), 'admin'), event, result, actor=actor, **fields)
    except Exception as error:      # the type only
        print(f'kanidm: warning: {event} was not recorded: {type(error).__name__}', file=sys.stderr)


@contextlib.contextmanager
def _recorded(event, **fields):
    """Records how the block ended. What it adds to `fields` is recorded too."""
    try:
        yield fields
    except BaseException:
        _record(event, 'failure', **fields)
        raise
    _record(event, 'success', **fields)


def _runtime(directory, base):
    """A Python for the log filter, copied from the image the auth service is built from: Kanidm's has none.

    Returns what identifies it and the filter, so that a change recreates the container.
    """
    pin = re.search(r'^FROM (python:[\w.-]+@sha256:[0-9a-f]{64})$', _read(os.path.join(APP, 'auth', 'Dockerfile')), re.M)
    source = _read(os.path.join(APP, 'kanidm', 'log.py'))
    if not pin or not source:
        raise Refused('the Python image for the log filter is not pinned, or kanidm/log.py is missing')
    runtime, owner = os.path.join(directory, 'runtime'), int(base)
    if os.path.islink(runtime):
        raise Refused(f'{runtime} is a symlink')
    marker = os.path.join(runtime, '.image')
    if _read(marker) != pin[1] + '\n':
        new = runtime + '.new'
        shutil.rmtree(new, ignore_errors=True)
        os.mkdir(new)
        _own(new, owner, owner, 0o755)
        copy = ('umask 022; mkdir /out/bin /out/lib; cp /lib/ld-musl-*.so.1 /out/lib/ld-musl.so.1; '
                'cp /usr/local/lib/libpython3*.so.1.0 /out/lib/; cp /usr/local/bin/python3 /out/bin/python3; '
                'cp -R /usr/local/lib/python3.[0-9]* /out/lib/')
        try:
            copied = _seam('HAVEN_KANIDM_NO_COPY', '') or not _run(
                ['docker', 'run', '--rm', '--network', 'none', '--cap-drop', 'ALL', '--security-opt',
                 'no-new-privileges', '-v', new + ':/out:z', pin[1], 'sh', '-euc', copy]).returncode
        except Refused:
            copied = False
        if copied:
            _put(os.path.join(new, '.image'), pin[1] + '\n', 0, 0o644)
            shutil.rmtree(runtime, ignore_errors=True)
            os.rename(new, runtime)
        else:
            shutil.rmtree(new, ignore_errors=True)
            if not _read(marker):
                raise Refused('could not copy the Python for the log filter')
            # Leaving Kanidm out of the deploy would be worse than an older Python.
            print('kanidm: warning: kept the earlier Python for the log filter', file=sys.stderr)
    _put(os.path.join(runtime, 'log.py'), source, 0, 0o644)
    return _read(marker) + source


def _settings():
    """Paths, TLS settings and the mapped-ID offset, from the same helpers install.sh uses."""
    script = ('source "$1/haven-env.sh"; source "$1/userns-base.sh"; base="$(haven_userns_base --file)"; '
              'f="$HAVEN_STACK_ENV_FILE"; printf "%s\\n" "$HAVEN_DATA_DIR" "$base"; '
              'for k in TLS_ENABLED TLS_VALIDATION TLS_DOMAIN AUTH_ENABLED; do '
              'printf "%s\\n" "$(_haven_file_get "$f" "$k")"; done')
    result = _run(['bash', '-euc', script, 'kanidm', os.path.join(HERE, 'lib')])
    values = result.stdout.split('\n')[:-1]
    if result.returncode or len(values) != 6:
        raise Refused('could not read the Haven settings or the mapped-ID offset')
    keys = ('data', 'base', 'tls', 'validation', 'domain', 'auth')
    return dict(zip(keys, values))


def _own(path, uid, gid, mode):
    if not TEST or os.geteuid() == 0:
        os.chown(path, uid, gid)
    os.chmod(path, mode)


def _put(path, text, gid, mode):
    handle, temporary = tempfile.mkstemp(prefix='.new.', dir=os.path.dirname(path))
    with os.fdopen(handle, 'w') as out:
        out.write(text)
    _own(temporary, 0, gid, mode)
    os.replace(temporary, path)


def _openssl(*args):
    result = _run(['openssl', *args])
    if result.returncode:
        raise Refused('openssl failed')
    return result.stdout


def _certificate_good(directory, host):
    ca, chain = os.path.join(directory, 'ca.pem'), os.path.join(directory, 'config', 'chain.pem')
    key = os.path.join(directory, 'config', 'key.pem')
    try:
        _openssl('x509', '-in', chain, '-noout', '-checkend', str(RENEW_SECONDS))
        _openssl('verify', '-CAfile', ca, '-verify_hostname', host, chain)
        return _openssl('x509', '-in', chain, '-noout', '-pubkey') == _openssl('pkey', '-in', key, '-pubout')
    except Refused:
        return False


def _issue_certificate(directory, host, gid):
    """A new CA and server certificate. The CA key is thrown away, so only this pair is ever trusted."""
    with tempfile.TemporaryDirectory() as work:
        def at(name):
            return os.path.join(work, name)
        curve = ('-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256', '-nodes')
        _openssl('req', '-x509', *curve, '-days', str(CERT_DAYS), '-subj', '/CN=Haven Kanidm CA',
                '-addext', 'basicConstraints=critical,CA:TRUE', '-addext', 'keyUsage=critical,keyCertSign',
                '-keyout', at('ca.key'), '-out', at('ca.pem'))
        _openssl('req', *curve, '-subj', '/CN=Haven Kanidm', '-keyout', at('key.pem'), '-out', at('csr'))
        with open(at('ext'), 'w') as out:
            out.write(f'subjectAltName=DNS:{host}\nbasicConstraints=critical,CA:FALSE\n'
                      'keyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n'
                      'authorityKeyIdentifier=keyid\n')
        _openssl('x509', '-req', '-in', at('csr'), '-CA', at('ca.pem'), '-CAkey', at('ca.key'),
                '-CAcreateserial', '-days', str(CERT_DAYS), '-extfile', at('ext'), '-out', at('leaf.pem'))
        _put(os.path.join(directory, 'config', 'key.pem'), _read(at('key.pem')), gid, 0o640)
        _put(os.path.join(directory, 'config', 'chain.pem'), _read(at('leaf.pem')) + _read(at('ca.pem')), gid, 0o640)
        _put(os.path.join(directory, 'ca.pem'), _read(at('ca.pem')), 0, 0o644)


def _signed_in_through_kanidm():
    return os.path.isfile(os.path.join(SIGNIN, 'client'))


def _publish(directory, base):
    """What the auth service reads: Kanidm's CA, and the client secret while sign-in is on."""
    if os.path.islink(SIGNIN):
        raise Refused(f'{SIGNIN} is a symlink')
    os.makedirs(SIGNIN, exist_ok=True)
    _own(SIGNIN, 0, 0, 0o755)
    _put(os.path.join(SIGNIN, 'ca.pem'), _read(os.path.join(directory, 'ca.pem')), 0, 0o644)
    if _signed_in_through_kanidm():
        _own(os.path.join(SIGNIN, 'client'), 0, int(base) + AUTH_UID, 0o640)


def _sign_in_off():
    """Needs nothing but root and this disk, so it works when Kanidm or Docker does not."""
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(SIGNIN, 'client'))


def _server_toml(host):
    return (f'version = "2"\nbindaddress = "0.0.0.0:{PORT}"\ndb_path = "/data/kanidm.db"\n'
            'adminbindpath = "/data/kanidmd.sock"\ntls_chain = "/config/chain.pem"\n'
            f'tls_key = "/config/key.pem"\ndomain = "{host}"\norigin = "https://{host}"\n\n'
            f'[http_client_address_info]\nx-forward-for = ["{PROXY_ADDRESS}/32"]\n\n'
            # #682: Kanidm's own consistent backup, which the nightly backup takes.
            '[online_backup]\npath = "/data/backup"\nschedule = "00 */6 * * *"\nversions = 8\n')


def prepare():
    """Write the config and certificate; return (config hash, CA as base64 DER)."""
    config = _settings()
    domain = _recorded_domain()
    if not _enabled() or not DOMAIN.fullmatch(domain):
        raise Refused('Kanidm is not enabled')
    host, directory = 'id.' + domain, os.path.join(config['data'], 'kanidm')
    uid = int(config['base']) + UID
    for path, user, group, mode in ((directory, 0, 0, 0o711), (os.path.join(directory, 'data'), uid, uid, 0o700),
                                    (os.path.join(directory, 'config'), 0, uid, 0o750)):
        if os.path.islink(path):
            raise Refused(f'{path} is a symlink')
        os.makedirs(path, exist_ok=True)
        _own(path, user, group, mode)
    if not _certificate_good(directory, host):
        _issue_certificate(directory, host, uid)
    _put(os.path.join(directory, 'config', 'server.toml'), _server_toml(host), uid, 0o640)
    _publish(directory, config['base'])
    _events_directory(config, 'kanidm')
    filtered = _runtime(directory, config['base'])
    ca = _read(os.path.join(directory, 'ca.pem'))
    digest = hashlib.sha256((_server_toml(host) + _read(os.path.join(directory, 'config', 'chain.pem'))
                             + filtered).encode())
    return digest.hexdigest(), base64.b64encode(ssl.PEM_cert_to_DER_cert(ca)).decode()


class Api:
    """Kanidm's REST API over its internal network, with its certificate checked."""

    def __init__(self, host, cafile):
        self.host, self.context = host, ssl.create_default_context(cafile=cafile)

    def _request(self, method, path, body, headers):
        context, host = self.context, self.host

        class Direct(http.client.HTTPSConnection):
            def connect(self):
                raw = socket.create_connection((ADDRESS, PORT), 30)
                self.sock = context.wrap_socket(raw, server_hostname=host)

        link = Direct(host, PORT, timeout=30)
        try:
            link.request(method, path, None if body is None else json.dumps(body),
                         {'Content-Type': 'application/json', **headers})
            reply = link.getresponse()
            data = reply.read()
            session = reply.getheader('X-KANIDM-AUTH-SESSION-ID')
            return reply.status, json.loads(data) if reply.status == 200 and data else None, session
        except (OSError, ValueError, http.client.HTTPException):
            raise Refused('Kanidm is not answering') from None
        finally:
            link.close()

    def wait(self, seconds=120):
        """Until the web server answers: the health command can succeed a little before it."""
        deadline = time.monotonic() + seconds
        while True:
            with contextlib.suppress(Refused):
                if self._request('GET', '/status', None, {})[0] == 200:
                    return
            if time.monotonic() > deadline:
                raise Refused('Kanidm did not answer. See "If it does not start" in docs/haven/kanidm-login.md')
            time.sleep(2)

    def call(self, method, path, token, body=None):
        status, answer, _ = self._request(method, path, body, {'Authorization': 'Bearer ' + token})
        if status != 200:
            # The path names only fixed words and account names; bodies are never shown.
            raise Refused(f'Kanidm refused {method} {path.split("/_credential")[0]} ({status})')
        return answer

    def password_token(self, username, password):
        headers, answer = {}, None
        for step in ({'init2': {'username': username, 'issue': 'token', 'privileged': True}},
                     {'begin': 'password'}, {'cred': {'password': password}}):
            status, answer, session = self._request('POST', '/v1/auth', {'step': step}, headers)
            if status != 200:
                raise Refused('the recovered account could not sign in')
            if session:
                headers['X-KANIDM-AUTH-SESSION-ID'] = session
        try:
            return answer['state']['success']
        except (TypeError, KeyError):
            raise Refused('the recovered account could not sign in') from None


class Kanidm:
    def __init__(self, domain, store, api, command=_run):
        self.domain, self.store, self.api, self.command = domain, store, api, command

    def _admin_token(self):
        """A short session as idm_admin. Recovery sets a new random password that is never stored."""
        result = self.command(['docker', 'exec', CONTAINER, '/sbin/kanidmd', 'scripting', 'recover-account',
                               '-c', '/config/server.toml', 'idm_admin'])
        secret = None
        for line in result.stdout.splitlines():
            with contextlib.suppress(ValueError, AttributeError):
                secret = json.loads(line).get('output') or secret
        if result.returncode or not isinstance(secret, str):
            raise Refused('could not recover idm_admin. Is Kanidm running?')
        return self.api.password_token('idm_admin', secret)

    def _token_works(self, token):
        with contextlib.suppress(Refused, TypeError, KeyError):
            return self.api.call('GET', '/v1/self', token)['youare']['attrs']['name'] == [SERVICE]
        return False

    def setup(self):
        """Make Kanidm match ADR-0016, then return a working service token."""
        admin = self._admin_token()

        def call(method, path, body=None):
            return self.api.call(method, path, admin, body)

        if call('GET', f'/v1/service_account/{SERVICE}') is None:
            call('POST', '/v1/service_account',
                 {'attrs': {'name': [SERVICE], 'displayname': ['Haven'], 'entry_managed_by': ['idm_admins']}})
        call('POST', '/v1/group/idm_people_admins/_attr/member', [SERVICE])
        for group in (ADMINS, USERS):
            if call('GET', f'/v1/group/{group}') is None:
                call('POST', '/v1/group', {'attrs': {'name': [group], 'entry_managed_by': [SERVICE]}})
            call('POST', f'/v1/group/{group}/_attr/class', ['account_policy'])
            call('PUT', f'/v1/group/{group}/_attr/credential_type_minimum', ['mfa'])
            if (call('GET', f'/v1/group/{group}') or {}).get('attrs', {}).get('credential_type_minimum') != ['mfa']:
                raise Refused(f'two factors are not required for {group}')
        self._register_client(call)

        record = self.store.get(*RECORD) or {}
        if record.get('value') and self._token_works(record['value']):
            return record['value']
        path = f'/v1/service_account/{SERVICE}/_api_token'
        for old in call('GET', path) or []:
            call('DELETE', f'{path}/{old["token_id"]}')
        token = call('POST', path, {'label': 'haven', 'expiry': None, 'read_write': True, 'compact': False})
        self.store.put(*RECORD, {'value': token, 'stored': int(time.time())})
        return token

    def _register_client(self, call):
        """Haven as an OpenID Connect client (#683 uses it), shown as the Hub tile, and two link tiles (#690).

        A Kanidm tile is a client, so the links are clients nothing signs in with: their secrets are never read.
        PKCE stays on. Only admins get scopes, so Kanidm refuses and shows nothing to anyone else until #679.
        """
        home = f'https://{self.domain}/'
        for name, title, landing, callback, scopes in (
                (CLIENT, 'Hub', f'https://hub.{self.domain}/', home + 'auth/oidc/callback',
                 ['openid', 'profile', 'groups_name']),
                ('haven_webui', 'Open WebUI', home, NO_CALLBACK, ['openid']),
                ('haven_console', 'Administration', f'https://admin.{self.domain}/', NO_CALLBACK, ['openid'])):
            path = f'/v1/oauth2/{name}'
            shown = {'displayname': [title], 'oauth2_rs_origin_landing': [landing]}
            if call('GET', path) is None:
                call('POST', '/v1/oauth2/_basic',
                     {'attrs': {'name': [name], 'oauth2_strict_redirect_uri': ['true'], **shown}})
            else:
                call('PATCH', path, {'attrs': shown})
            if 'oauth2_allow_insecure_client_disable_pkce' in call('GET', path).get('attrs', {}):
                call('DELETE', f'{path}/_attr/oauth2_allow_insecure_client_disable_pkce')
            call('POST', f'{path}/_attr/oauth2_rs_origin', [callback])
            call('POST', f'{path}/_scopemap/{ADMINS}', scopes)
        for group, role in ((ADMINS, 'admin'), (USERS, 'user')):
            call('POST', f'/v1/oauth2/{CLIENT}/_claimmap/haven_role/{group}', [role])

    def _write_client(self, base):
        """Hand the auth service its client secret. From then on it asks for no password."""
        secret = self.api.call('GET', f'/v1/oauth2/{CLIENT}/_basic_secret', self._admin_token())
        if not isinstance(secret, str) or not secret:
            raise Refused('Kanidm did not give the client secret')
        _put(os.path.join(SIGNIN, 'client'), secret + '\n', int(base) + AUTH_UID, 0o640)

    def _an_admin_can_sign_in(self):
        admin = self._admin_token()
        group = self.api.call('GET', f'/v1/group/{ADMINS}', admin) or {}
        for member in group.get('attrs', {}).get('member', []):
            path = f'/v1/person/{member.split("@")[0]}/_credential/_status'
            with contextlib.suppress(Refused, AttributeError):
                if self.api.call('GET', path, admin).get('creds'):
                    return True
        return False

    def _groups_of(self, token, name):
        person = self.api.call('GET', f'/v1/person/{name}', token)
        if person is None:
            return None
        return {group.split('@')[0] for group in person.get('attrs', {}).get('memberof', [])}

    def create_admin(self, token, name):
        groups = self._groups_of(token, name)
        if groups is None:
            with _recorded('account_created', account=name) as made:
                self.api.call('POST', '/v1/person', token, {'attrs': {'name': [name], 'displayname': [name]}})
                made['user_id'] = self._user_id(token, name)
        if ADMINS not in (groups or ()):
            with _recorded('role_changed', account=name, user_id=self._user_id(token, name), role=ADMINS):
                if USERS in (groups or ()):
                    raise Refused(f'{name} is a standard user; this command does not promote anyone')
                self.api.call('POST', f'/v1/group/{ADMINS}/_attr/member', token, [name])
        else:
            self.api.call('POST', f'/v1/group/{ADMINS}/_attr/member', token, [name])

    def _user_id(self, token, name):
        with contextlib.suppress(Refused, AttributeError, KeyError, IndexError, TypeError):
            return self.api.call('GET', f'/v1/person/{name}', token)['attrs']['uuid'][0]
        return None

    def setup_link(self, token, name, terminal):
        """Only for members of a Haven group, so the two-factor policy always applies."""
        # A name Kanidm does not know is recorded as unknown: it may be a password typed by mistake.
        user = self._user_id(token, name)
        with _recorded('setup_link_made', account=name if user else 'unknown account', user_id=user):
            if not {ADMINS, USERS} & (self._groups_of(token, name) or set()):
                raise Refused(f'{name} is not a Haven person')
            made = self.api.call('GET', f'/v1/person/{name}/_credential/_update_intent/{LINK_SECONDS}', token)
            terminal.write(f'\nSetup link for {name}, valid for 1 hour and shown only now:\n\n'
                           f'  https://id.{self.domain}/ui/reset?token={made["token"]}\n\n')
            terminal.flush()


@contextlib.contextmanager
def _lock(paths, message):
    handles = []
    try:
        for path in paths:
            handles.append(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600))
            try:
                fcntl.flock(handles[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise Refused(message) from None
        yield
    finally:
        for handle in handles:
            os.close(handle)


def _connect():
    domain, config = _recorded_domain(), _settings()
    if not _enabled() or not domain:
        raise Refused('Kanidm is off. Run: sudo ./scripts/kanidm.py enable')
    api = Api('id.' + domain, os.path.join(config['data'], 'kanidm', 'ca.pem'))
    spec = importlib.util.spec_from_file_location('haven_secrets', os.path.join(HERE, 'haven-secrets.py'))
    secrets = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(secrets)
    return Kanidm(domain, secrets.Store(), api)


def _deploy():
    if subprocess.run(INSTALL, check=False).returncode:
        raise Refused('the deploy failed. Fix the cause and run this command again')


def _enable():
    with _lock(LOCKS, 'a deploy is running. Wait for it to finish'):
        config = _settings()
        domain = config['domain']
        if (config['tls'].lower() not in ('1', 'yes', 'true') or config['validation'] not in ('', 'dns')
                or config['auth'].lower() not in ('1', 'yes', 'true', 'on') or not DOMAIN.fullmatch(domain)):
            raise Refused('needs TLS_ENABLED=yes, TLS_VALIDATION=dns, TLS_DOMAIN and AUTH_ENABLED=on')
        if _recorded_domain() not in ('', domain):
            raise Refused(f'passkeys belong to id.{_recorded_domain()}. Set TLS_DOMAIN back')
        print(f'The login server will be https://id.{domain}. This name can NEVER be changed:\n'
              'changing it breaks every passkey.', file=sys.stderr)
        print(f'Type id.{domain} to confirm: ', end='', file=sys.stderr, flush=True)
        with open(TTY) as terminal:
            if terminal.readline().strip() != 'id.' + domain:
                raise Refused('the name did not match. Nothing was changed')
        os.makedirs(STATE, exist_ok=True)
        # A non-root install.sh must read the two files by name (the domain guard). Neither is secret.
        os.chmod(STATE, 0o711)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
        # #682: never turn on a release that the kept database cannot take.
        upkeep = os.path.join(HERE, 'kanidm-upkeep.py')
        if subprocess.run([sys.executable, '-IB', upkeep, 'before-enable'], check=False).returncode:
            raise Refused('Kanidm was not turned on')
        for name, text in (('domain', domain + '\n'), ('enabled', '')):
            _put(os.path.join(STATE, name), text, 0, 0o644)
        prepare()
        _deploy()
    with _lock([TOOL_LOCK], 'another kanidm command is running'):
        kanidm = _connect()
        kanidm.api.wait()
        kanidm.setup()
    print(f'Kanidm runs at https://id.{domain}. Next: sudo ./scripts/kanidm.py create-admin NAME')


def _disable():
    with _lock(LOCKS, 'a deploy is running. Wait for it to finish'):
        _sign_in_off()
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(STATE, 'enabled'))
        _run(['docker', 'rm', '-f', CONTAINER])
        print('Off. The database, its token and the name are kept. Haven asks for its own password.')
        _deploy()


def _status():
    config, domain = _settings(), _recorded_domain()
    state = _run(['docker', 'inspect', '-f', '{{.State.Status}}', CONTAINER])
    print(f'enabled: {"yes" if _enabled() else "no"}')
    print(f'address: {"https://id." + domain if domain else "not set"}')
    print(f'container: {state.stdout.strip() if state.returncode == 0 else "none"}')
    print(f'Haven sign-in: {"Kanidm" if _signed_in_through_kanidm() else "password"}')
    chain = os.path.join(config['data'], 'kanidm', 'config', 'chain.pem')
    ends = _run(['openssl', 'x509', '-in', chain, '-noout', '-enddate']).stdout.strip().partition('=')[2]
    print(f'internal certificate ends: {ends or "none"}')


def _refresh_client(kanidm):
    """A restore or a re-made registration can change the secret."""
    if _signed_in_through_kanidm():
        kanidm._write_client(_settings()['base'])


def _sign_in_on():
    with _lock([TOOL_LOCK], 'another kanidm command is running'):
        kanidm = _connect()
        kanidm.api.wait(10)
        kanidm.setup()
        if not kanidm._an_admin_can_sign_in():
            raise Refused('no admin has a passkey or code yet. Run create-admin NAME and finish the setup link')
        config = _settings()
        _publish(os.path.join(config['data'], 'kanidm'), config['base'])
        was_on = _signed_in_through_kanidm()
        kanidm._write_client(config['base'])
        check = ['docker', 'exec', AUTH_CONTAINER, 'python3', '-IB', '/app/app.py', 'check-sign-in']
        try:
            works = _run(check).returncode == 0
        except Refused:
            works = False
        if not works:
            if not was_on:
                _sign_in_off()
            raise Refused('the auth service cannot reach Kanidm. Deploy this version first: ./install.sh')
    print('Haven now signs you in through Kanidm. If that fails: sudo ./scripts/kanidm.py sign-in off')


def _person(action, name):
    event = 'account_created' if action == 'create-admin' else 'setup_link_made'
    if not NAME.fullmatch(name) or RESERVED.fullmatch(name):
        _record(event, 'failure', account='unknown account')    # never the typed text
        raise Refused('a name is lowercase letters, digits, - or _, and not a built-in one')
    with _lock([TOOL_LOCK], 'another kanidm command is running'), open(TTY, 'w') as terminal:
        try:
            kanidm = _connect()
            kanidm.api.wait(10)
            token = kanidm.setup()
            _refresh_client(kanidm)
        except BaseException:
            _record(event, 'failure', account='unknown account')    # the name was never checked
            raise
        if action == 'create-admin':
            kanidm.create_admin(token, name)
        kanidm.setup_link(token, name, terminal)


def _show_events(count):
    if not re.fullmatch(r'[1-9][0-9]{0,5}', count):
        raise Refused('COUNT is a number')
    log = _log()
    base = os.path.join(_settings()['data'], 'events')
    for record in log._events(base)[-int(count):]:
        print(json.dumps(record, ensure_ascii=True))    # escaped: nothing can drive the terminal


def main(argv):
    os.umask(0o077)
    try:
        if not TEST and os.geteuid() != 0:
            raise Refused('run as root')
        if argv == ['enable']:
            with _recorded('kanidm_enabled'):
                _enable()
        elif argv == ['disable']:
            with _recorded('kanidm_disabled'):
                _disable()
        elif argv == ['status']:
            _status()
        elif argv == ['events'] or (len(argv) == 2 and argv[0] == 'events'):
            _show_events(argv[1] if len(argv) == 2 else '50')
        elif argv == ['prepare-events']:
            _events_directory(_settings(), 'auth')
        elif argv == ['setup']:
            with _lock([TOOL_LOCK], 'another kanidm command is running'):
                kanidm = _connect()
                kanidm.api.wait(10)
                kanidm.setup()
                _refresh_client(kanidm)
            print('Kanidm matches this version of Haven.')
        elif argv == ['sign-in', 'on']:
            with _recorded('sign_in_switched', method='kanidm'):
                _sign_in_on()
        elif argv == ['sign-in', 'off']:
            with _recorded('sign_in_switched', method='password'):
                _sign_in_off()
            print('Haven asks for its old password again.')
        elif argv == ['prepare']:
            print(*prepare())
        elif len(argv) == 2 and argv[0] in ('create-admin', 'setup-link'):
            _person(*argv)
        else:
            raise Refused('usage: kanidm.py enable|disable|status|setup|sign-in on|off|create-admin NAME|setup-link NAME|events')
    except Refused as error:
        print(f'kanidm: {error}', file=sys.stderr)
        return 1
    except Exception as error:      # the type only: a message could quote a secret
        print(f'kanidm: failed: {type(error).__name__}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
