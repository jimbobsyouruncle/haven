#!/usr/bin/env python3
"""The owner's root tool for the Kanidm login server (ADR-0016, #681).

    sudo ./scripts/kanidm.py enable              turn it on (asks for the name)
    sudo ./scripts/kanidm.py status
    sudo ./scripts/kanidm.py setup              apply a new version's tiles and settings
    sudo ./scripts/kanidm.py create-admin NAME   first admin, prints a setup link
    sudo ./scripts/kanidm.py setup-link NAME     recovery: a new setup link
    sudo ./scripts/kanidm.py sign-in on          Haven signs you in through Kanidm (#683)
    sudo ./scripts/kanidm.py sign-in off         back to the old password; works with Kanidm down
    sudo ./scripts/kanidm.py set-email NAME      asks for the address Open WebUI knows them by
    sudo ./scripts/kanidm.py open-webui on NAME  Open WebUI signs in through Kanidm (#693)
    sudo ./scripts/kanidm.py open-webui off      back to Open WebUI's own password
    sudo ./scripts/kanidm.py disable             turn it off, keep the data
    sudo ./scripts/kanidm.py events [COUNT]      recent sign-ins and account changes (#689)

install.sh runs `prepare`: it writes the config, renews the certificate for the
hop from Caddy when it has less than a year left, copies in the log filter
(kanidm/log.py) with a Python to run it, and prints a config hash and the CA
certificate (public). With the Haven sign-in on it also runs `prepare-events`.

Secrets (the recovered idm_admin password, the API token, setup links, the
sign-in client secrets) are never printed, logged, or put in arguments or, on
this host, the environment. The one exception is a setup link, written once to
the terminal. The client secret is in signin/client, readable by root and the
auth service only; while that file exists, Haven signs people in through Kanidm.
Open WebUI's secret is in the root-only store (ADR-0014) and, while it signs in
through Kanidm, in webui/env, which only root and its container read and which
it loads as its environment. Email addresses are typed on the terminal and are
never printed or recorded here.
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
WEBUI, WEBUI_CLIENT = 'open-webui', 'haven_webui'
WEBUI_DIR = os.path.join(STATE, 'webui')        # mounted read-only into Open WebUI
WEBUI_LINKED = os.path.join(STATE, 'webui.linked')  # the owner turned it on; sign-in off keeps it
WEBUI_RECORD = ('service', 'open-webui-oidc')   # ADR-0014 root-only store
LINK_SECONDS = 3600                     # ADR-0016 allows 24 hours at most
CERT_DAYS, RENEW_SECONDS = 825, 365 * 86400
NAME = re.compile(r'[a-z][a-z0-9_-]{0,31}')
RESERVED = re.compile(r'(admin|idm_.*|haven.*|anonymous)')
LABEL = r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?'
DOMAIN = re.compile(rf'(?:{LABEL}\.)+[a-z]{{2,63}}')
EMAIL = re.compile(rf'[a-z0-9._%+-]{{1,64}}@(?:{LABEL}\.)+[a-z]{{2,63}}')
SECRET = re.compile(r'[A-Za-z0-9._~-]{16,256}')     # also safe to source in a shell

# Runs inside the Open WebUI container through its own models, so its database is
# never opened by hand. The request, with any email, arrives on stdin; the answer
# never holds an email.
WEBUI_PROGRAM = """# haven-kanidm: open-webui
import asyncio, json, os, sys, time, urllib.error, urllib.request

request = json.load(sys.stdin)
server = 'http://localhost:8080'


class Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_):
        return None


def fetch(path, body=None):
    headers = {'Content-Type': 'application/json'}
    data = None if body is None else json.dumps(body).encode()
    try:
        with urllib.request.build_opener(Stay).open(
                urllib.request.Request(server + path, data, headers), timeout=10) as reply:
            return reply.status, reply.headers, reply.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, b''


async def stored():
    from open_webui.models.config import Config
    from open_webui.models.users import Users
    result = await Users.get_users()
    users = result['users']
    email = request.get('email', '')
    return {
        'webui_auth': os.environ.get('WEBUI_AUTH', 'true').lower() == 'true',
        'matches': [{'id': u.id, 'role': u.role} for u in users if email and u.email.lower() == email],
        'holders': [u.id for u in users
                    if ((u.oauth or {}).get('oidc') or {}).get('sub') == request.get('sub', '-')],
        'linked': sum(1 for u in users if u.role == 'admin' and ((u.oauth or {}).get('oidc') or {}).get('sub')),
        'default_role': await Config.get('ui.default_user_role'),
        'signup': await Config.get('ui.enable_signup'),
        'url': await Config.get('webui.url'),
    }


async def link():
    from open_webui.models.users import Users
    await Users.update_user_oauth_by_id(request['id'], 'oidc', request['sub'])
    user = await Users.get_user_by_oauth_sub('oidc', request['sub'])
    return {'linked': bool(user) and user.id == request['id']}


def reach():
    import httpx        # what Open WebUI itself calls Kanidm with, certificate checked
    url = request['discovery']
    return {'reached': httpx.get(url, timeout=10).status_code == 200}


def effective():
    for _ in range(150):
        try:
            if fetch('/health')[0] == 200:
                break
        except OSError:
            pass
        time.sleep(2)
    config = json.loads(fetch('/api/config')[2])
    start = fetch('/oauth/oidc/login')
    return {
        'providers': sorted(config['oauth']['providers']),
        'signup': config['features']['enable_signup'],
        'password': fetch('/api/v1/auths/signin', {'email': 'probe@invalid.invalid', 'password': 'probe'})[0],
        'login': start[1].get('Location', '') if start[0] in (302, 303) else '',
    }


action = request['action']
answer = reach() if action == 'reach' else effective() if action == 'effective' else asyncio.run(
    stored() if action == 'look' else link())
print('HAVEN ' + json.dumps(answer))
"""


class Refused(Exception):
    """A fixed message that holds nothing secret."""


def _run(argv, timeout=120, **options):
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, **options)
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


def _linked():
    return os.path.isfile(WEBUI_LINKED)


def _webui_env(domain, secret):
    """Open WebUI's settings (names read in v0.13.4). Settings under oauth.* in its database are ignored."""
    home = f'https://{domain}'
    settings = {
        'ENABLE_OAUTH_PERSISTENT_CONFIG': 'false', 'ENABLE_OAUTH': 'true',
        'OPENID_PROVIDER_URL': _discovery(domain), 'OPENID_REDIRECT_URI': home + '/oauth/oidc/callback',
        'OAUTH_CLIENT_ID': WEBUI_CLIENT, 'OAUTH_CLIENT_SECRET': secret, 'OAUTH_CODE_CHALLENGE_METHOD': 'S256',
        'OAUTH_SCOPES': '"openid email profile"', 'OAUTH_PROVIDER_NAME': 'Haven', 'OAUTH_AUTO_REDIRECT': 'true',
        # Never by email: kanidm.py links the one account to Kanidm's permanent ID.
        'OAUTH_MERGE_ACCOUNTS_BY_EMAIL': 'false', 'ENABLE_OAUTH_EMAIL_FALLBACK': 'false',
        'OAUTH_UPDATE_EMAIL_ON_LOGIN': 'false', 'ENABLE_OAUTH_SIGNUP': 'true', 'DEFAULT_USER_ROLE': 'pending',
        'ENABLE_OAUTH_ROLE_MANAGEMENT': 'true', 'OAUTH_ROLES_CLAIM': 'haven_role',
        'OAUTH_ALLOWED_ROLES': 'admin', 'OAUTH_ADMIN_ROLES': 'admin', 'ENABLE_OAUTH_GROUP_MANAGEMENT': 'false',
        'ENABLE_OAUTH_TOKEN_EXCHANGE': 'false', 'ENABLE_OAUTH_ID_TOKEN_COOKIE': 'false',
        'ENABLE_PASSWORD_AUTH': 'false', 'ENABLE_SIGNUP': 'false', 'ENABLE_LOGIN_FORM': 'false',
        'WEBUI_AUTH_SIGNOUT_REDIRECT_URL': home + '/auth/logout',
        # The access log would hold the code and state of every sign-in.
        'UVICORN_ACCESS_LOG': 'false', 'AUDIT_UVICORN_LOGGER_NAMES': '""',
    }
    return ''.join(f'{key}={value}\n' for key, value in settings.items())


def _discovery(domain):
    return f'https://id.{domain}/oauth2/openid/{WEBUI_CLIENT}/.well-known/openid-configuration'


def _store():
    spec = importlib.util.spec_from_file_location('haven_secrets', os.path.join(HERE, 'haven-secrets.py'))
    secrets = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(secrets)
    return secrets.Store()


def _write_webui(base, domain, secret):
    if not SECRET.fullmatch(secret):
        raise Refused('the Open WebUI client secret is not in the expected form')
    group = int(base)
    if os.path.islink(WEBUI_DIR):
        raise Refused(f'{WEBUI_DIR} is a symlink')
    os.makedirs(WEBUI_DIR, exist_ok=True)
    _own(WEBUI_DIR, 0, group, 0o750)
    _put(os.path.join(WEBUI_DIR, 'env'), _webui_env(domain, secret), group, 0o640)
    _put(os.path.join(SIGNIN, 'webui'), '', 0, 0o644)       # for the auth service


def _remove_webui():
    """True if Open WebUI had its Kanidm settings."""
    found = False
    for path in (os.path.join(WEBUI_DIR, 'env'), os.path.join(SIGNIN, 'webui')):
        with contextlib.suppress(FileNotFoundError):
            os.remove(path)
            found = True
    return found


def _restart_webui():
    try:
        return _run(['docker', 'restart', WEBUI]).returncode == 0
    except Refused:
        return False


def _webui_password_back():
    """Needs only this disk to take effect at the next start; Docker to take effect now."""
    if _remove_webui() and not _restart_webui():
        print('kanidm: Open WebUI was not restarted. It asks for its password after: sudo docker restart open-webui',
              file=sys.stderr)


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
    _prepare_webui(config['base'], domain)
    _events_directory(config, 'kanidm')
    filtered = _runtime(directory, config['base'])
    ca = _read(os.path.join(directory, 'ca.pem'))
    digest = hashlib.sha256((_server_toml(host) + _read(os.path.join(directory, 'config', 'chain.pem'))
                             + filtered).encode())
    return digest.hexdigest(), base64.b64encode(ssl.PEM_cert_to_DER_cert(ca)).decode()


def _prepare_webui(base, domain):
    """A deploy keeps what the owner switched on, and turns nothing on."""
    if not (_linked() and _signed_in_through_kanidm()):
        _remove_webui()
        return
    try:
        secret = (_store().get(*WEBUI_RECORD) or {}).get('value', '')
        _write_webui(base, domain, secret)
    except Exception as error:      # the type only; a file already there is kept
        print(f'kanidm: warning: the Open WebUI settings were not rewritten: {type(error).__name__}', file=sys.stderr)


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
        """Haven (#683, the Hub tile) and Open WebUI (#693) as OpenID Connect clients, and a link tile (#690).

        A Kanidm tile is a client, so the link is a client nothing signs in with: its secret is never read.
        PKCE stays on. Only admins get scopes, so Kanidm refuses and shows nothing to anyone else until #679.
        """
        home = f'https://{self.domain}/'
        for name, title, landing, callback, scopes in (
                (CLIENT, 'Hub', f'https://hub.{self.domain}/', home + 'auth/oidc/callback',
                 ['openid', 'profile', 'groups_name']),
                (WEBUI_CLIENT, 'Open WebUI', home, home + 'oauth/oidc/callback', ['openid', 'email', 'profile']),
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
            if name == WEBUI_CLIENT and NO_CALLBACK in call('GET', path)['attrs'].get('oauth2_rs_origin', []):
                call('DELETE', f'{path}/_attr/oauth2_rs_origin', [NO_CALLBACK])     # it was a link tile (#690)
            call('POST', f'{path}/_scopemap/{ADMINS}', scopes)
        for group, role in ((ADMINS, 'admin'), (USERS, 'user')):
            call('POST', f'/v1/oauth2/{CLIENT}/_claimmap/haven_role/{group}', [role])
        call('POST', f'/v1/oauth2/{WEBUI_CLIENT}/_claimmap/haven_role/{ADMINS}', ['admin'])

    def _client_secret(self, client):
        secret = self.api.call('GET', f'/v1/oauth2/{client}/_basic_secret', self._admin_token())
        if not isinstance(secret, str) or not secret:
            raise Refused('Kanidm did not give the client secret')
        return secret

    def _write_client(self, base):
        """Hand the auth service its client secret. From then on it asks for no password."""
        secret = self._client_secret(CLIENT)
        _put(os.path.join(SIGNIN, 'client'), secret + '\n', int(base) + AUTH_UID, 0o640)

    @staticmethod
    def has_sign_in(call, ident):
        """Whether this person has set up a sign-in: True, False, or None if it cannot be read.

        `_credential/_status` tells of a password and code only; Kanidm 1.12 keeps passkeys in
        attributes of the person.
        """
        try:
            creds = call('GET', f'/v1/person/{ident}/_credential/_status')['creds']
            attrs = call('GET', f'/v1/person/{ident}')['attrs']
            found = [creds, attrs.get('passkeys', []), attrs.get('attested_passkeys', [])]
        except (Refused, KeyError, TypeError, AttributeError):
            return None
        return any(found) if all(isinstance(value, list) for value in found) else None

    def _an_admin_can_sign_in(self):
        admin = self._admin_token()

        def call(method, path):
            return self.api.call(method, path, admin)

        group = call('GET', f'/v1/group/{ADMINS}') or {}
        return any(self.has_sign_in(call, member.split('@')[0]) is True
                   for member in group.get('attrs', {}).get('member', []))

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

    def _admin_person(self, token, name):
        """(permanent ID, email or None) of a Haven admin."""
        person = self.api.call('GET', f'/v1/person/{name}', token)
        attrs = (person or {}).get('attrs', {})
        if ADMINS not in {group.split('@')[0] for group in attrs.get('memberof', [])}:
            raise Refused(f'{name} is not a Haven admin')
        return attrs['uuid'][0], (attrs.get('mail') or [None])[0]

    def set_email(self, token, name, email):
        user, _ = self._admin_person(token, name)
        with _recorded('email_set', account=name, user_id=user):
            self.api.call('PATCH', f'/v1/person/{name}', token, {'attrs': {'mail': [email]}})

    def _webui(self, request):
        """One step inside the Open WebUI container. Its output is never shown: it may hold private text."""
        result = self.command(['docker', 'exec', '-i', WEBUI, 'python3', '-c', WEBUI_PROGRAM],
                              input=json.dumps(request), timeout=420)      # a Pi takes minutes to start it
        for line in reversed(result.stdout.splitlines()):
            if line.startswith('HAVEN '):
                with contextlib.suppress(ValueError):
                    if not result.returncode:
                        return json.loads(line[6:])
        raise Refused(f'Open WebUI could not be asked ({request["action"]}). Is it running?')

    def _webui_ready(self, **wanted):
        """What must hold before Open WebUI is switched, from what it has stored itself."""
        mounts = self.command(['docker', 'inspect', '-f', '{{range .Mounts}}{{.Destination}} {{end}}', WEBUI])
        if mounts.returncode or '/haven-sso' not in mounts.stdout.split():
            raise Refused('Open WebUI cannot be switched yet. Deploy this version first: ./install.sh')
        found = self._webui({'action': 'look', **wanted})
        if not found['webui_auth']:
            raise Refused('Open WebUI runs with WEBUI_AUTH=false: it has no accounts to sign in to')
        if found['default_role'] not in (None, 'pending'):
            raise Refused('Open WebUI gives new accounts access. Set Admin Panel > Settings > General > '
                          'Default User Role to pending')
        if found['signup']:
            raise Refused('Open WebUI allows sign-up. Turn off Admin Panel > Settings > General > Enable New Sign Ups')
        if (found['url'] or '').rstrip('/') not in ('', f'https://{self.domain}'):
            raise Refused(f'Open WebUI has another WebUI URL. Set it to https://{self.domain} or empty it in its '
                          'Admin Panel')
        if not self._webui({'action': 'reach', 'discovery': _discovery(self.domain)})['reached']:
            raise Refused(f'Open WebUI cannot reach https://id.{self.domain}. Deploy this version first: ./install.sh')
        return found

    def webui_account(self, token, name):
        """(Open WebUI account ID, Kanidm ID) of the one admin account with this person's email."""
        user, email = self._admin_person(token, name)
        if not email:
            raise Refused(f'{name} has no email. Run: sudo ./scripts/kanidm.py set-email {name}')
        admin = self._admin_token()
        group = self.api.call('GET', '/v1/group/idm_people_self_mail_write', admin) or {}
        if group.get('attrs', {}).get('member'):
            raise Refused('people can change their own email in Kanidm. Empty the group idm_people_self_mail_write')
        found = self._webui_ready(email=email.lower(), sub=user)
        if len(found['matches']) != 1:
            raise Refused(f'{len(found["matches"])} Open WebUI accounts have the email of {name}; exactly one must. '
                          'Nothing was changed and the password stays on')
        account = found['matches'][0]
        if account['role'] != 'admin':
            raise Refused(f'the Open WebUI account with the email of {name} is not an admin')
        if set(found['holders']) - {account['id']}:
            raise Refused(f'another Open WebUI account is already the sign-in of {name}')
        return account['id'], user

    def webui_switch_on(self, base):
        """Hand Open WebUI its settings and restart it. Any failure leaves its password in use."""
        secret = self._client_secret(WEBUI_CLIENT)
        self.store.put(*WEBUI_RECORD, {'value': secret, 'stored': int(time.time())})
        try:
            _write_webui(base, self.domain, secret)
            if not _restart_webui():
                raise Refused('Open WebUI did not restart')
            now = self._webui({'action': 'effective'})
            if not ('oidc' in now['providers'] and not now['signup'] and now['password'] == 403
                    and now['login'].startswith(f'https://id.{self.domain}/ui/oauth2?')
                    and 'code_challenge_method=S256' in now['login']
                    and f'client_id={WEBUI_CLIENT}' in now['login']):
                raise Refused('Open WebUI did not take the Kanidm settings')
        except BaseException:
            _webui_password_back()
            raise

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
    return Kanidm(domain, _store(), api)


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
        _remove_webui()     # the deploy below recreates Open WebUI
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
    webui = 'Kanidm' if os.path.isfile(os.path.join(SIGNIN, 'webui')) else 'its own password'
    print(f'Open WebUI sign-in: {webui}')
    chain = os.path.join(config['data'], 'kanidm', 'config', 'chain.pem')
    ends = _run(['openssl', 'x509', '-in', chain, '-noout', '-enddate']).stdout.strip().partition('=')[2]
    print(f'internal certificate ends: {ends or "none"}')


def _refresh_client(kanidm):
    """A restore or a re-made registration can change a secret."""
    if _signed_in_through_kanidm():
        kanidm._write_client(_settings()['base'])
    if os.path.isfile(os.path.join(WEBUI_DIR, 'env')):
        if kanidm._client_secret(WEBUI_CLIENT) != (kanidm.store.get(*WEBUI_RECORD) or {}).get('value'):
            kanidm.webui_switch_on(_settings()['base'])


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
        if not _linked():
            print('Open WebUI keeps its own password until: sudo ./scripts/kanidm.py open-webui on NAME')
            return
        try:
            if not kanidm._webui_ready()['linked']:     # an Open WebUI database restored from before the link
                raise Refused('no Open WebUI admin account is linked. Run: sudo ./scripts/kanidm.py open-webui on NAME')
            kanidm.webui_switch_on(config['base'])
        except Refused as error:
            _webui_password_back()
            raise Refused(f'Haven signs you in through Kanidm, but Open WebUI still asks for its password: {error}') \
                from None
        print('Open WebUI signs in through Kanidm again.')


def _webui_on(name):
    if not NAME.fullmatch(name) or RESERVED.fullmatch(name):
        raise Refused('a name is lowercase letters, digits, - or _, and not a built-in one')
    with _lock(LOCKS, 'a deploy is running. Wait for it to finish'), \
            _lock([TOOL_LOCK], 'another kanidm command is running'):
        if not _signed_in_through_kanidm():
            raise Refused('turn on Haven\'s Kanidm sign-in first: sudo ./scripts/kanidm.py sign-in on')
        kanidm = _connect()
        kanidm.api.wait(10)
        token = kanidm.setup()
        account, user = kanidm.webui_account(token, name)
        with _recorded('open_webui_linked', account=name, user_id=user):
            if not kanidm._webui({'action': 'link', 'id': account, 'sub': user})['linked']:
                raise Refused('the account could not be linked')
            kanidm.webui_switch_on(_settings()['base'])
            _put(WEBUI_LINKED, '', 0, 0o644)
    print(f'The Open WebUI account of {name} now signs in through Kanidm, and its password is refused.\n'
          'Open it in a new private window. To go back: sudo ./scripts/kanidm.py open-webui off')


def _webui_off():
    with _lock(LOCKS, 'a deploy is running. Wait for it to finish'), \
            _lock([TOOL_LOCK], 'another kanidm command is running'):
        with contextlib.suppress(FileNotFoundError):
            os.remove(WEBUI_LINKED)
        _webui_password_back()
    print('Open WebUI asks for its own password again. Its accounts and chats are unchanged.')


def _set_email(name):
    if not NAME.fullmatch(name) or RESERVED.fullmatch(name):
        raise Refused('a name is lowercase letters, digits, - or _, and not a built-in one')
    with _lock([TOOL_LOCK], 'another kanidm command is running'):
        print(f'Email of {name}, as Open WebUI knows it: ', end='', file=sys.stderr, flush=True)
        with open(TTY) as terminal:
            email = terminal.readline().strip().lower()
        if not EMAIL.fullmatch(email):
            raise Refused('that is not an email address. Nothing was changed')
        kanidm = _connect()
        kanidm.api.wait(10)
        kanidm.set_email(kanidm.setup(), name, email)
    print(f'The email of {name} is set. Only this command can change it.')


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
                _webui_password_back()
        elif len(argv) == 3 and argv[:2] == ['open-webui', 'on']:
            _webui_on(argv[2])
        elif argv == ['open-webui', 'off']:
            with _recorded('open_webui_switched', method='password'):
                _webui_off()
        elif len(argv) == 2 and argv[0] == 'set-email':
            _set_email(argv[1])
        elif argv == ['prepare']:
            print(*prepare())
        elif len(argv) == 2 and argv[0] in ('create-admin', 'setup-link'):
            _person(*argv)
        else:
            raise Refused('usage: kanidm.py enable|disable|status|setup|sign-in on|off|open-webui on NAME|'
                          'open-webui off|set-email NAME|create-admin NAME|setup-link NAME|events')
    except Refused as error:
        print(f'kanidm: {error}', file=sys.stderr)
        return 1
    except Exception as error:      # the type only: a message could quote a secret
        print(f'kanidm: failed: {type(error).__name__}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
