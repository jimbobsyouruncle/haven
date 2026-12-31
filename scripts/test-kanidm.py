#!/usr/bin/env python3
"""Tests for the Kanidm login server wiring (ADR-0016, #681).

    python3 -B scripts/test-kanidm.py               offline: a fake API, stubs and the renderer
    sudo python3 -B scripts/test-kanidm.py --real   real Kanidm and Caddy containers

--real needs Docker (or Podman behind a `docker` shim inside `podman unshare
--rootless-netns`) and root for the file ownership. It refuses to run beside an
existing haven-kanidm and removes only what it made.
"""
import contextlib
import hashlib
import hmac
import importlib.util
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import types

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
W = os.path.realpath(tempfile.mkdtemp())
os.environ.update(HAVEN_KANIDM_TEST='1', HAVEN_KANIDM_STATE=W + '/state', HAVEN_ENV_FILE=W + '/env',
                  HAVEN_STACK_ENV_FILE=W + '/env', HAVEN_DATA_DIR=W + '/data', HAVEN_USERNS_BASE='0')

spec = importlib.util.spec_from_file_location('kanidm_tool', HERE + '/kanidm.py')
K = importlib.util.module_from_spec(spec)
spec.loader.exec_module(K)

FAILED = []


def check(what, good):
    print(('ok   ' if good else 'FAIL ') + what)
    if not good:
        FAILED.append(what)


def refused(action):
    with contextlib.suppress(K.Refused):
        action()
        return False
    return True


sh = lambda script, **env: subprocess.run(   # noqa: E731
    ['bash', '-euc', script], capture_output=True, text=True, cwd=APP, env={**os.environ, **env}, check=False)


def render(variants, template='status/Caddyfile.tmpl', ca='Q0E='):
    result = sh('source scripts/lib/tls.sh; tls_render_template "$T" "$V" | tls_substitute', T=template,
                V=variants, HAVEN_KANIDM_CA=ca, TLS_RENDER_SECRET_NAME='dns_token')
    assert result.returncode == 0, result.stderr
    return result.stdout


# The Kanidm site block of a render.
site = lambda text: text[text.index('https://id.{$TLS_DOMAIN}'):text.index('# --- HTTP -> HTTPS redirect')]   # noqa: E731


def new_store():
    records = {}
    return types.SimpleNamespace(records=records, get=lambda *key: records.get(key),
                                 put=lambda kind, name, data: records.update({(kind, name): data}))


def fake_api():
    """Just enough of Kanidm's API for the tool; every request is kept."""
    fake = types.SimpleNamespace(entries={}, log=[], tokens={})

    def password_token(username, password):
        assert (username, password) == ('idm_admin', 'RECOVERED-PW')
        return 'admin-session'

    def call(method, path, token, body=None):
        fake.log.append((method, path, body, token))
        kind, _, rest = path[4:].partition('/')
        name, _, tail = rest.partition('/')
        if path == '/v1/self':
            if token not in fake.tokens.values():
                raise K.Refused('401')
            return {'youare': {'attrs': {'name': ['haven_service']}}}
        if tail == '_api_token':
            if method == 'GET':
                return [{'token_id': ident} for ident in fake.tokens]
            fake.tokens[str(len(fake.log))] = 'SERVICE-TOKEN-%d' % len(fake.log)
            return fake.tokens[str(len(fake.log))]
        if tail.startswith('_api_token/'):
            del fake.tokens[tail.split('/')[1]]
        elif tail.startswith('_credential/_update_intent/'):
            return {'token': 'LINK-TOKEN'}
        elif method == 'POST' and not name or name == '_basic':
            new = body['attrs']['name'][0]
            assert (kind, new) not in fake.entries, 'created twice'
            fake.entries[(kind, new)] = dict(body['attrs'])
        elif method == 'GET':
            attrs = fake.entries.get((kind, name))
            return None if attrs is None else {'attrs': attrs}
        elif method == 'PATCH':
            fake.entries[(kind, name)].update(body['attrs'])
        elif tail == '_attr/credential_type_minimum':
            fake.entries[(kind, name)]['credential_type_minimum'] = body
        elif tail == '_attr/member':
            for member in body:
                person = fake.entries.get(('person', member))
                if person is not None:
                    person.setdefault('memberof', []).append(name + '@id.haven.test')
        return None

    fake.password_token, fake.call = password_token, call
    return fake


TILES = {'haven': ('Hub', 'https://hub.haven.test/'),
         'haven_webui': ('Open WebUI', 'https://haven.test/'),
         'haven_console': ('Administration', 'https://admin.haven.test/')}


tiles = lambda entries: {name: (attrs['displayname'][0], attrs['oauth2_rs_origin_landing'][0])   # noqa: E731
                         for (kind, name), attrs in entries.items() if kind == 'oauth2'}


def offline():
    fake, store, argvs = fake_api(), new_store(), []

    def command(argv):
        argvs.append(argv)
        return subprocess.CompletedProcess(argv, 0, 'noise\n{"output": "RECOVERED-PW"}\n', '')

    kanidm = K.Kanidm('haven.test', store, fake, command)
    # The registration #681 made, as it is on a host that already runs Kanidm.
    fake.entries[('oauth2', 'haven')] = {'displayname': ['Haven'], 'oauth2_rs_origin_landing': ['https://haven.test/']}
    out, terminal = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        token = kanidm.setup()
        again = kanidm.setup()
        kanidm.create_admin(token, 'ann')
        kanidm.create_admin(token, 'ann')
        kanidm.setup_link(token, 'ann', terminal)
    check('setup is repeatable and keeps a working token', again == token == store.records[K.RECORD]['value'])
    for group in (K.ADMINS, K.USERS):
        check(f'{group} requires two factors',
              fake.entries[('group', group)]['credential_type_minimum'] == ['mfa'])
    scoped = [path for _, path, _, _ in fake.log if '_scopemap/' in path]
    check('only admins can sign in to Haven', scoped and all(path.endswith(K.ADMINS) for path in scoped))
    check('the client uses a strict redirect and PKCE is never turned off',
          any(body == ['https://haven.test/auth/oidc/callback'] for _, _, body, _ in fake.log)
          and not any('disable_pkce' in path and method != 'DELETE' for method, path, _, _ in fake.log))
    check('three tiles, the existing client updated to the hub', tiles(fake.entries) == TILES)
    check('a link tile has no redirect a service answers', {
        (path.split('/')[3], body[0]) for _, path, body, _ in fake.log if path.endswith('_attr/oauth2_rs_origin')}
        == {('haven', 'https://haven.test/auth/oidc/callback'), ('haven_console', K.NO_CALLBACK),
            ('haven_webui', K.NO_CALLBACK)})
    check('no client secret is read', not any('secret' in path for _, path, _, _ in fake.log))
    check('the link is on the terminal only', 'token=LINK-TOKEN' in terminal.getvalue() and not out.getvalue())
    seen = json.dumps(argvs)
    check('no secret is in a command line', not any(s in seen for s in ('RECOVERED-PW', token, 'LINK-TOKEN')))
    check('person operations use the service token, not idm_admin',
          all(used == token for _, path, _, used in fake.log if path.startswith('/v1/person')))
    fake.tokens.clear()
    check('a lost or refused token is replaced', kanidm.setup() != token and len(fake.tokens) == 1)
    fake.entries[('person', 'bob')] = {'memberof': [K.USERS + '@id.haven.test']}
    check('a standard user is not promoted', refused(lambda: kanidm.create_admin(token, 'bob')))
    fake.entries[('person', 'eve')] = {}
    check('no link for a person outside both groups', refused(lambda: kanidm.setup_link(token, 'eve', terminal)))
    for name in ('idm_admin', 'admin', 'haven_service', 'anonymous', 'A b', '../x'):
        check(f'name {name!r} is refused', refused(lambda: K._person('setup-link', name)))

    K._connect = lambda: (_ for _ in ()).throw(ValueError('SECRET-IN-MESSAGE'))
    error = io.StringIO()
    K.TTY = W + '/tty'
    with contextlib.redirect_stderr(error):
        code = K.main(['setup-link', 'ann'])
    check('an unexpected error shows its type only', code == 1 and 'SECRET' not in error.getvalue())

    check('the token has a place in the root-only store',
          re.search(r"SERVICE_NAME = re\.compile\(r'[^']*\bkanidm-admin\b", open(HERE + '/haven-secrets.py').read()))


def offline_render():
    template = open(APP + '/status/Caddyfile.tmpl').read()
    stripped, found = re.subn(r'^#@kanidm\n.*?(?=^#@on\n)', '', template, flags=re.S | re.M)
    without = W + '/Caddyfile.tmpl'
    with open(without, 'w') as out:
        out.write(stripped)
    check('the template has its three Kanidm parts', found == 3)
    for variants in ('off', 'on', 'on dns', 'on dns auth', 'on dns auth matrix matrixroute'):
        check(f'off: the Caddyfile is unchanged byte for byte ({variants})',
              render(variants) == render(variants, without))
    block = site(render('on dns auth kanidm'))
    check('the route is for trusted networks, not personas, and not behind the Haven login',
          'import trusted_only' in block and 'abort @from_persona' in block and '10.231.0.0/16' in block
          and 'import auth' not in block and 'forward_auth' not in block)
    check('Kanidm keeps no logs, which would hold setup links',
          'driver: "none"' in open(APP + '/kanidm/docker-compose.kanidm.yml').read())
    check('Caddy redacts the link from what it logs', 'replace token REDACTED' in render('on dns auth kanidm'))
    check('admin APIs are not reachable', 'path /v1 /v1/* /scim /scim/*' in block)
    check('the Haven cookie is stripped both ways',
          'header_up Cookie' in block and 'header_down Set-Cookie' in block)
    check('the upstream certificate is checked',
          'trust_der Q0E=' in block and 'insecure' not in block and 'tls_server_name id.{$TLS_DOMAIN}' in block)

    overlay = open(APP + '/kanidm/docker-compose.kanidm.yml').read()
    check('the image is pinned by digest', re.search(r'image: docker\.io/kanidm/server:[\d.]+@sha256:[0-9a-f]{64}\n', overlay))
    for wanted in ('user: "10001:10001"', 'read_only: true', '- ALL', 'no-new-privileges:true', 'internal: true'):
        check(f'the overlay has {wanted}', wanted in overlay)
    check('no published port, LDAP, or the shared network on Kanidm',
          not re.search(r'ports:|ldap|expose:', overlay) and 'default' not in overlay.split('  proxy:')[0])

    gate = ('die() { echo "die: $*"; exit 1; }; warn() { echo warn; }; event() { echo "$1"; }\n'
            'source scripts/lib/tls.sh\n')
    result = sh(gate + 'kanidm_deploy_gate .; echo "$HAVEN_KANIDM_ACTIVE"; tls_variants',
                TLS_ENABLED='yes', AUTH_ENABLED='on', TLS_DOMAIN='haven.test')
    check('never enabled: left out silently', result.stdout == '0\non dns auth\n')
    os.makedirs(W + '/state', exist_ok=True)
    for name, text in (('domain', 'haven.test\n'), ('enabled', '')):
        with open(f'{W}/state/{name}', 'w') as out:
            out.write(text)
    result = sh(gate + 'kanidm_deploy_gate .; tls_variants', TLS_ENABLED='yes', AUTH_ENABLED='off')
    check('without the login build it is left out', result.stdout == 'warn\nwarn\nkanidm_left_out\non dns\n')
    check('the route needs the login build', 'kanidm' not in sh(gate + 'tls_variants', TLS_ENABLED='yes',
                                                                HAVEN_KANIDM_ACTIVE='1').stdout)
    check('the same domain is accepted', sh(gate + 'kanidm_refuse_domain_change', TLS_DOMAIN='haven.test').returncode == 0)
    check('another domain is refused', sh(gate + 'kanidm_refuse_domain_change', TLS_DOMAIN='other.test').returncode == 1)

    os.makedirs(W + '/data', exist_ok=True)
    with open(W + '/env', 'w') as out:
        out.write('TLS_DOMAIN=haven.test\n')
    first, second = K.prepare(), K.prepare()
    check('a re-run keeps the certificate', first == second)
    K.RENEW_SECONDS = (K.CERT_DAYS + 1) * 86400
    check('a certificate near its end is replaced', K.prepare()[1] != first[1])
    check('the CA key is not kept', sorted(os.listdir(W + '/data/kanidm/config')) ==
          ['chain.pem', 'key.pem', 'server.toml'] and sorted(os.listdir(W + '/data/kanidm')) ==
          ['ca.pem', 'config', 'data'])


def owner():
    """enable, status, create-admin and disable as typed, with docker, install.sh and Kanidm stubbed."""
    shutil.rmtree(W + '/state', ignore_errors=True)
    real_run, fake, docker_calls = K._run, fake_api(), []
    fake.wait = lambda *_: None

    def run(argv, **options):
        if argv[0] != 'docker':
            return real_run(argv, **options)
        docker_calls.append(argv)
        out = '{"output": "RECOVERED-PW"}' if 'recover-account' in argv else 'running'
        return subprocess.CompletedProcess(argv, 0, out, '')

    K._run, K.INSTALL, K.TTY = run, ['true'], W + '/tty'
    K._connect = lambda: K.Kanidm('haven.test', new_store(), fake, run)

    def command(*argv, typed='', tls='yes', auth='on'):
        with open(W + '/env', 'w') as out:
            out.write(f'TLS_ENABLED={tls}\nTLS_DOMAIN=haven.test\nAUTH_ENABLED={auth}\n')
        with open(W + '/tty', 'w') as out:
            out.write(typed)
        said = io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            code = K.main(list(argv))
        return code, said.getvalue()

    check('enable needs the login gate', command('enable', typed='id.haven.test\n', auth='off')[0] == 1)
    check('enable needs the address typed', command('enable', typed='haven.test\n')[0] == 1
          and not os.path.exists(W + '/state'))
    check('enable records the domain and deploys', command('enable', typed='id.haven.test\n')[0] == 0
          and open(W + '/state/domain').read() == 'haven.test\n' and os.path.exists(W + '/state/enabled'))
    logged = len(fake.log)
    code, said = command('setup')
    check('setup applies a new version and shows no link or token', code == 0 and len(fake.log) > logged
          and 'LINK-TOKEN' not in said + open(W + '/tty').read() and 'SERVICE-TOKEN' not in said
          and not any('_update_intent' in path for _, path, _, _ in fake.log[logged:]))
    check('status reports it', 'enabled: yes\naddress: https://id.haven.test' in command('status')[1])
    code, said = command('create-admin', 'ann')
    check('the first admin gets a link on the terminal, not on stdout',
          code == 0 and 'LINK-TOKEN' in open(W + '/tty').read() and 'LINK-TOKEN' not in said)
    check('disable removes the container and keeps the data', command('disable')[0] == 0
          and not os.path.exists(W + '/state/enabled') and os.path.isdir(W + '/data/kanidm/data')
          and ['docker', 'rm', '-f', 'haven-kanidm'] in docker_calls)
    check('an unknown command is refused', command('nonsense')[0] == 1)


def totp(secret):
    counter = struct.pack('>Q', int(time.time()) // secret['step'])
    digest = hmac.new(bytes(secret['secret']), counter, getattr(hashlib, secret['algo'])).digest()
    at = digest[-1] & 15
    return (struct.unpack('>I', digest[at:at + 4])[0] & 0x7fffffff) % 10 ** secret['digits']


def docker(*args, good=True):
    result = subprocess.run(['docker', *args], capture_output=True, text=True, check=False)
    if good and result.returncode:
        sys.exit(f'docker {args[0]} failed: {result.stderr[-500:]}')
    return result


def curl(address, path, *more):
    return subprocess.run(['curl', '-sk', '--resolve', f'id.haven.test:443:{address}', '-D', '-', '-o', '/dev/null',
                           *more, 'https://id.haven.test' + path], capture_output=True, text=True, check=False).stdout


def real():
    mine = {'network': ['haven-kanidm', 'haven-kanidm-persona'], 'container': ['haven-kanidm', 'haven-kanidm-caddy']}
    for kind, names in mine.items():
        for name in names:
            if docker(kind, 'inspect', name, good=False).returncode == 0:
                sys.exit(f'{name} already exists; not touching it')
    image = re.search(r'image: (docker\.io/kanidm/\S+)', open(APP + '/kanidm/docker-compose.kanidm.yml').read())[1]
    os.chmod(W, 0o711)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
    os.makedirs(W + '/state')
    os.makedirs(W + '/data')
    for name, text in (('state/domain', 'haven.test\n'), ('state/enabled', ''), ('env', 'TLS_DOMAIN=haven.test\n')):
        with open(f'{W}/{name}', 'w') as out:
            out.write(text)
    _, ca = K.prepare()
    directory = W + '/data/kanidm'
    try:
        docker('network', 'create', '--internal', '--subnet', '172.28.252.0/28', 'haven-kanidm')
        docker('run', '-d', '--name', 'haven-kanidm', '--network', 'haven-kanidm', '--ip', '172.28.252.2',
               '--user', '10001:10001', '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
               '--memory', '512m', '--log-driver', 'none', '-v', directory + '/data:/data:Z', '-v', directory + '/config:/config:ro,Z',
               image, '/sbin/kanidmd', 'server', '-c', '/config/server.toml')
        K.Api('id.haven.test', directory + '/ca.pem').wait()
        health = re.search(r'test: \["CMD", (.*)\]', open(APP + '/kanidm/docker-compose.kanidm.yml').read())[1]
        check('Kanidm runs unprivileged, read-only and without capabilities, and its health check passes',
              docker('exec', 'haven-kanidm', *json.loads(f'[{health}]'), good=False).returncode == 0)
        merged()
        flows(directory, ca)
    finally:
        for name in mine['container']:
            docker('rm', '-f', name, good=False)
        for name in mine['network']:
            docker('network', 'rm', name, good=False)


def merged():
    """Compose's own reading of the overlay over the rendered stack file."""
    if docker('compose', 'version', good=False).returncode:
        print('skip Compose merge: no Compose plugin')
        return
    base = W + '/compose.yml'
    with open(base, 'w') as out:
        out.write(render('on dns auth', 'docker-compose.yml.tmpl'))
    env = W + '/compose.env'
    with open(env, 'w') as out:
        out.write(f'HAVEN_DATA_DIR={W}/data\nHAVEN_LOG_DIR={W}\nBACKUP_LOG={W}/b.log\nLOCAL_DOMAIN=haven.test\n'
                  'DOCKER_GID=999\nBACKUP_GROUP_GID=1000\nSTATUS_UID=1000\nHAVEN_TLS_TOKEN_FILE=/dev/null\n'
                  f'HAVEN_POST_DEPLOY_VERIFY_LOG={W}/v.log\n')
    result = docker('compose', '--env-file', env, '--project-directory', APP, '-f', base,
                    '-f', APP + '/kanidm/docker-compose.kanidm.yml', 'config', '--format', 'json')
    services = json.loads(result.stdout)['services']
    members = sorted(name for name, service in services.items() if 'kanidm-net' in service.get('networks', {}))
    check('only Caddy and the auth service share Kanidm\'s network', members == ['auth', 'kanidm', 'proxy'])
    check('the proxy keeps its other networks', {'default', 'persona-proxy'} <= set(services['proxy']['networks']))


def flows(directory, ca):
    api = K.Api('id.haven.test', directory + '/ca.pem')
    store, terminal = new_store(), io.StringIO()
    kanidm = K.Kanidm('haven.test', store, api)
    token = kanidm.setup()
    check('setup can run again and keeps the token', kanidm.setup() == token)
    kanidm.create_admin(token, 'ann')
    kanidm.create_admin(token, 'ann')
    kanidm.setup_link(token, 'ann', terminal)
    link = re.search(r'token=(\S+)', terminal.getvalue())[1]

    post = lambda path, body: api._request('POST', path, body, {})[:2]      # noqa: E731

    anonymous = api._request('POST', '/v1/person', {'attrs': {'name': ['mallory'], 'displayname': ['m']}}, {})[0]
    check('there is no public sign-up', anonymous in (401, 403))

    passwords = {}

    def enrol(name, intent, group):
        status, answer = post('/v1/credential/_exchange_intent', intent)
        assert status == 200, status
        session = answer[0]
        status, state = post('/v1/credential/_update', [{'password': 'Correct-horse-battery-staple-42'}, session])
        assert status == 200, status
        check(f'{group}: a password alone cannot be saved', not state['can_commit']
              and post('/v1/credential/_commit', session)[0] != 200)
        _, state = post('/v1/credential/_update', ['totpgenerate', session])
        secret = state['mfaregstate']['TotpCheck']
        passwords[name] = secret
        _, state = post('/v1/credential/_update', [{'totpverify': [totp(secret), 'phone']}, session])
        check(f'{group}: password plus a one-time code is saved', state['can_commit']
              and post('/v1/credential/_commit', session)[0] == 200)

    enrol('ann', link, K.ADMINS)
    # A haven_users member cannot be made by this tool yet (#679); make one as the service would.
    api.call('POST', '/v1/person', token, {'attrs': {'name': ['bob'], 'displayname': ['bob']}})
    api.call('POST', f'/v1/group/{K.USERS}/_attr/member', token, ['bob'])
    made = api.call('GET', '/v1/person/bob/_credential/_update_intent/600', token)
    enrol('bob', made['token'], K.USERS)

    def applinks(name):
        """What this person's Applications page lists, after a password and one-time code sign-in."""
        headers = {}
        for step in ({'init2': {'username': name, 'issue': 'token', 'privileged': False}}, {'begin': 'passwordmfa'},
                     {'cred': {'totp': totp(passwords[name])}},
                     {'cred': {'password': 'Correct-horse-battery-staple-42'}}):
            status, answer, session = api._request('POST', '/v1/auth', {'step': step}, headers)
            assert status == 200, status
            if session:
                headers['X-KANIDM-AUTH-SESSION-ID'] = session
        listed = api.call('GET', '/v1/self/_applinks', answer['state']['success'])
        return {link['Oauth2']['name']: (link['Oauth2']['display_name'], link['Oauth2']['redirect_url'])
                for link in listed}

    check('an admin sees exactly the three tiles', applinks('ann') == TILES)
    check('a person outside haven_admins sees none', applinks('bob') == {})
    # Back to what #681 registered, as on a host that already runs Kanidm; then setup twice.
    admin = kanidm._admin_token()
    api.call('PATCH', '/v1/oauth2/haven', admin,
             {'attrs': {'displayname': ['Haven'], 'oauth2_rs_origin_landing': ['https://haven.test/']}})
    kanidm.setup()
    kanidm.setup()
    check('setup updates an existing registration and can run twice', applinks('ann') == TILES)
    client = api.call('GET', '/v1/oauth2/haven', kanidm._admin_token())['attrs']
    check('the sign-in client keeps its name, callback and claim map',
          'https://haven.test/auth/oidc/callback' in client['oauth2_rs_origin']
          and any('haven_role' in value for value in client['oauth2_rs_claim_map']))

    print('--- Caddy')
    rendered = render('on dns auth kanidm', ca=ca)
    snippets = ''.join(re.search(rf'^\({name}\) \{{\n.*?^\}}\n', rendered, re.S | re.M)[0]
                       for name in ('trusted_only', 'secure_headers', 'hsts'))
    config = os.path.dirname(directory) + '/Caddyfile'
    with open(config, 'w') as out:
        logs = ''.join(re.findall(r'^\tlog\b.*?^\t\}\n', rendered, re.S | re.M))
        out.write('{\n\tlocal_certs\n\tskip_install_trust\n' + logs + '}\n' + snippets + '(tls_dns) {\n}\n'
                  + site(rendered))
    # A stand-in persona network. PERSONA_PREFIX moves it, matcher included, on a host that already uses 10.231.
    prefix = os.environ.get('PERSONA_PREFIX', '10.231')
    with open(config) as out:
        moved = out.read().replace('10.231.0.0/16', prefix + '.0.0/16')
    with open(config, 'w') as out:
        out.write(moved)
    persona = prefix + '.251.2'
    docker('network', 'create', '--subnet', prefix + '.251.0/28', 'haven-kanidm-persona')
    docker('create', '--name', 'haven-kanidm-caddy', '--network', 'haven-kanidm-persona', '--ip', persona,
           '--add-host', 'kanidm:172.28.252.2', '-e', 'TLS_DOMAIN=haven.test',
           '-v', config + ':/etc/caddy/Caddyfile:ro,Z', 'docker.io/library/caddy:2.11.9-alpine')
    docker('network', 'connect', '--ip', '172.28.252.3', 'haven-kanidm', 'haven-kanidm-caddy')
    os.chmod(config, 0o644)
    docker('start', 'haven-kanidm-caddy')
    address = '172.28.252.3'
    for _ in range(30):
        if '200' in curl(address, '/status'):
            break
        time.sleep(1)
    check('the sign-in page is served over the checked hop', ' 200' in curl(address, '/ui/login'))
    check('OpenID discovery is served',
          ' 200' in curl(address, '/oauth2/openid/haven/.well-known/openid-configuration'))
    for path in ('/v1/auth', '/v1/self', '/%76%31/self', '//v1/self', '/V1/self', '/scim/v1/Entry'):
        check(f'{path} is a 404 at Caddy', ' 404' in curl(address, path, '--path-as-is'))
    check('a persona network gets nothing', 'HTTP/' not in curl(persona, '/ui/login'))
    curl(address, '/ui/reset?token=' + link)
    docker('stop', 'haven-kanidm')
    check('a stopped Kanidm is a 502', ' 502' in curl(address, '/ui/reset?token=LEAKCHECK-' + link))
    logs = docker('logs', 'haven-kanidm-caddy')
    logs = logs.stdout + logs.stderr
    check('Caddy logged the failure with the link redacted', 'token=REDACTED' in logs)
    check('no token or setup link is in any container log', link not in logs and token not in logs
          and link not in str(docker('logs', 'haven-kanidm', good=False)))


if __name__ == '__main__':
    try:
        if sys.argv[1:] == ['--real']:
            real()
        else:
            offline_render()
            offline()
            owner()
    finally:
        subprocess.run(['rm', '-rf', '--', W], check=False)
    sys.exit(1 if FAILED else 0)
