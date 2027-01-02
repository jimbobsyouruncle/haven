#!/usr/bin/env python3
"""Tests for the Kanidm login server (ADR-0016, #681), its upgrades, restore and checks (#682), and
Haven's sign-in through it (#683).

    python3 -B scripts/test-kanidm.py               offline: a fake API, stubs and the renderer
    sudo python3 -B scripts/test-kanidm.py --real   real Kanidm and Caddy containers

--real needs Docker (or Podman behind a `docker` shim inside `podman unshare
--rootless-netns`) and root for the file ownership. It refuses to run beside an
existing haven-kanidm and removes only what it made.
"""
import contextlib
import datetime
import gzip
import hashlib
import hmac
import http.client
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import socket
import ssl
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import types
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(HERE)
W = os.path.realpath(tempfile.mkdtemp())
os.environ.update(HAVEN_KANIDM_TEST='1', HAVEN_KANIDM_STATE=W + '/state', HAVEN_ENV_FILE=W + '/env',
                  HAVEN_STACK_ENV_FILE=W + '/env', HAVEN_DATA_DIR=W + '/data', HAVEN_USERNS_BASE='0',
                  HAVEN_KANIDM_NO_COPY='1')      # offline tests copy no Python; --real does

sys.path.insert(0, HERE)
import haven_statement  # noqa: E402

spec = importlib.util.spec_from_file_location('kanidm_tool', HERE + '/kanidm.py')
K = importlib.util.module_from_spec(spec)
spec.loader.exec_module(K)

spec = importlib.util.spec_from_file_location('kanidm_upkeep', HERE + '/kanidm-upkeep.py')
U = importlib.util.module_from_spec(spec)
spec.loader.exec_module(U)

OVERLAY = APP + '/kanidm/docker-compose.kanidm.yml'
AUTH_IMAGE, BOB = 'haven-kanidm-test-auth', []

FAILED = []
PASSWORD = 'Correct-horse-battery-staple-42'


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


def uid(name):
    return '00000000-0000-4000-8000-%s' % hashlib.sha256(name.encode()).hexdigest()[:12]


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
            if kind == 'person':
                fake.entries[(kind, new)]['uuid'] = [uid(new)]
        elif method == 'GET':
            attrs = fake.entries.get((kind, name))
            return None if attrs is None else {'attrs': attrs}
        elif method == 'PATCH':
            fake.entries[(kind, name)].update(body['attrs'])
        elif tail == '_attr/credential_type_minimum':
            fake.entries[(kind, name)]['credential_type_minimum'] = body
        elif tail == '_attr/oauth2_rs_origin':
            origins = fake.entries[(kind, name)].setdefault('oauth2_rs_origin', [])
            if method == 'DELETE':
                origins[:] = [value for value in origins if value not in body]
            else:
                origins.extend(value for value in body if value not in origins)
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
    # A host from #690 has Open WebUI's client as a link-only tile.
    fake.entries[('oauth2', 'haven_webui')]['oauth2_rs_origin'] = [K.NO_CALLBACK]
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        kanidm.setup()
        kanidm.setup()
    check('the link-only client becomes the one Open WebUI signs in with, and stays so',
          fake.entries[('oauth2', 'haven_webui')]['oauth2_rs_origin'] == ['https://haven.test/oauth/oidc/callback']
          and len(tiles(fake.entries)) == 3)
    webui_calls = [(m, p_, body) for m, p_, body, _ in fake.log if p_.startswith('/v1/oauth2/haven_webui')]
    check('Open WebUI gets the email and an admin role claim for admins only',
          ('POST', '/v1/oauth2/haven_webui/_scopemap/haven_admins', ['openid', 'email', 'profile']) in webui_calls
          and ('POST', '/v1/oauth2/haven_webui/_claimmap/haven_role/haven_admins', ['admin']) in webui_calls
          and not any(K.USERS in p_ for _, p_, _ in webui_calls))
    check('the client uses a strict redirect and PKCE is never turned off',
          any(body == ['https://haven.test/auth/oidc/callback'] for _, _, body, _ in fake.log)
          and not any('disable_pkce' in path and method != 'DELETE' for method, path, _, _ in fake.log))
    check('three tiles, the existing client updated to the hub', tiles(fake.entries) == TILES)
    check('the link tile has no redirect a service answers', {
        (path.split('/')[3], body[0]) for method, path, body, _ in fake.log
        if method == 'POST' and path.endswith('_attr/oauth2_rs_origin')}
        == {('haven', 'https://haven.test/auth/oidc/callback'), ('haven_console', K.NO_CALLBACK),
            ('haven_webui', 'https://haven.test/oauth/oidc/callback')})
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
    check('the template has its four Kanidm parts', found == 4)
    apex = lambda text: text[text.index('\nhttps://{$TLS_DOMAIN} {'):text.index('\nhttps://status.{$TLS_DOMAIN} {')]  # noqa: E731
    own = re.search(r'\thandle /auth \{\n(.*?)\n\t\}\n', apex(render('on dns auth kanidm')), re.S)
    check("Open WebUI's own /auth page, where its sign-in ends, reaches it behind the Haven login",
          bool(own) and 'import trusted_only' in own[1] and 'import auth' in own[1]
          and 'reverse_proxy open-webui:8080' in own[1] and 'handle /auth {' not in render('on dns auth'))
    for variants in ('off', 'on', 'on dns', 'on dns auth', 'on dns auth matrix matrixroute'):
        check(f'off: the Caddyfile is unchanged byte for byte ({variants})',
              render(variants) == render(variants, without))
    block = site(render('on dns auth kanidm'))
    check('the route is for trusted networks, not personas, and not behind the Haven login',
          'import trusted_only' in block and 'abort @from_persona' in block and '10.231.0.0/16' in block
          and 'import auth' not in block and 'forward_auth' not in block)
    check('Kanidm keeps no logs, which would hold setup links',
          'driver: "none"' in open(APP + '/kanidm/docker-compose.kanidm.yml').read())
    check('Caddy redacts links, codes and return addresses from what it logs', all(
        f'replace {key} REDACTED' in render('on dns auth kanidm') for key in ('token', 'code', 'state', 'next')))
    check('the pictures are Haven\'s own', '/srv/kanidm-branding' in block and block.index('@kanidm_brand')
          < block.index('reverse_proxy'))
    style = open(APP + '/kanidm/branding/override.css').read()
    drawn = dict(re.findall(r'\.oauth2-img#(\w+) \{ content: url\(/pkg/img/(tile-[a-z-]+\.svg)\) \}', style))
    check('the style file has one picture for each tile', set(drawn) == set(TILES)
          and len(set(drawn.values())) == len(TILES) and style.count('.oauth2-img') == len(TILES))
    shapes = [open(f'{APP}/kanidm/branding/{name}').read() for name in drawn.values()]
    check('the tile pictures hold no script, event handler or outside reference', all(
        set(re.findall(r'<([^\s/>]+)', shape)) <= {'svg', 'mask', 'g', 'path', 'circle', 'rect'}
        and not re.search(r'\son\w+\s*=|href|<!|&', shape)
        and set(re.findall(r'url\(([^)]*)\)', shape)) == {'#m'} for shape in shapes))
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

    check('a password reset keeps the auth service on Kanidm\'s network',
          '! kanidm_enabled || COMPOSE+=(-f "$APP_DIR/kanidm/docker-compose.kanidm.yml")'
          in open(APP + '/scripts/reset-passwords.sh').read())
    gate = ('die() { echo "die: $*"; exit 1; }; warn() { echo warn; }; event() { echo "$1"; }\n'
            'source scripts/lib/tls.sh\n')
    result = sh(gate + 'kanidm_deploy_gate .; echo "$HAVEN_KANIDM_ACTIVE"; tls_variants',
                TLS_ENABLED='yes', AUTH_ENABLED='on', TLS_DOMAIN='haven.test')
    check('never enabled: left out silently', result.stdout == '0\non dns auth\n')
    os.makedirs(W + '/state', exist_ok=True)
    for name, text in (('domain', 'haven.test\n'), ('enabled', '')):
        with open(f'{W}/state/{name}', 'w') as out:
            out.write(text)
    for path in (W + '/state/webui/env', W + '/state/signin/webui'):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as out:
            out.write('X=1\n')
    result = sh(gate + 'kanidm_deploy_gate .; tls_variants', TLS_ENABLED='yes', AUTH_ENABLED='off')
    check('and Open WebUI then asks for its own password again',
          not os.path.exists(W + '/state/webui/env') and not os.path.exists(W + '/state/signin/webui'))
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
          ['ca.pem', 'config', 'data', 'runtime'])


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

    def switch(command, fake, docker_calls):
        """`sign-in on|off` (#683)."""
        client, plain, enrolled, works = K.SIGNIN + '/client', fake.call, [], [True]

        def call(method, path, token, body=None):
            if path == '/v1/oauth2/haven/_basic_secret':
                return 'CLIENT-SECRET'
            if path.endswith('/_credential/_status'):
                return {'creds': enrolled}
            if (method, path) == ('GET', '/v1/group/haven_admins'):
                return {'attrs': {**plain(method, path, token)['attrs'], 'member': ['ann@id.haven.test']}}
            return plain(method, path, token, body)

        fake.call, stubbed = call, K._run
        K._run = lambda argv, **options: (subprocess.CompletedProcess(argv, 0 if works[0] else 1, '', '')
                                          if 'check-sign-in' in argv else stubbed(argv, **options))
        check('deploying prepares the directory, with sign-in off',
              os.stat(K.SIGNIN + '/ca.pem').st_mode & 0o777 == 0o644 and not os.path.exists(client))
        check('sign-in stays off until an admin has a passkey or code',
              command('sign-in', 'on')[0] == 1 and not os.path.exists(client))
        enrolled.append({'uuid': 'x'})
        works[0] = False
        check('and when the auth service cannot reach Kanidm, nothing is changed',
              command('sign-in', 'on')[0] == 1 and not os.path.exists(client))
        works[0] = True
        code, said = command('sign-in', 'on')
        check('sign-in on writes the client secret for the auth group and shows it nowhere',
              code == 0 and open(client).read() == 'CLIENT-SECRET\n' and os.stat(client).st_mode & 0o777 == 0o640
              and 'CLIENT-SECRET' not in said + open(W + '/tty').read() + json.dumps(docker_calls))
        check('a deploy and setup keep it on', K.prepare() and command('setup')[0] == 0 and os.path.exists(client)
              and 'Haven sign-in: Kanidm' in command('status')[1])
        gate = ('die() { exit 1; }; warn() { echo "$1"; }; event() { :; }; source scripts/lib/tls.sh\n'
                'kanidm_deploy_gate .')
        check('a deploy that leaves Kanidm out says how to get back in',
              'sign-in off' in sh(gate, TLS_ENABLED='yes', AUTH_ENABLED='off').stdout)
        connect, K._connect = K._connect, lambda: (_ for _ in ()).throw(K.Refused('Kanidm is not answering'))
        stubbed_run, K._run = K._run, lambda *_, **__: (_ for _ in ()).throw(K.Refused('docker is down'))
        check('sign-in off needs neither Kanidm nor Docker',
              command('sign-in', 'off')[0] == 0 and not os.path.exists(client)
              and command('sign-in', 'off')[0] == 0)
        K._connect, K._run = connect, stubbed_run
        check('a deploy keeps it off', K.prepare() and not os.path.exists(client))
        command('sign-in', 'on')
        fake.call = plain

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
    switch(command, fake, docker_calls)
    check('disable switches sign-in off, removes the container and keeps the data', command('disable')[0] == 0
          and not os.path.exists(K.SIGNIN + '/client')
          and not os.path.exists(W + '/state/enabled') and os.path.isdir(W + '/data/kanidm/data')
          and ['docker', 'rm', '-f', 'haven-kanidm'] in docker_calls)
    check('an unknown command is refused', command('nonsense')[0] == 1)


def open_webui():
    """`set-email`, `open-webui on|off` and what sign-in and deploys do to it (#693), with both stubbed."""
    shutil.rmtree(W + '/state', ignore_errors=True)
    shutil.rmtree(W + '/data/events', ignore_errors=True)
    real_run, fake, calls, store = K._run, fake_api(), [], new_store()
    fake.wait = lambda *_: None
    email, secret = 'owner.private@example.test', 'WEBUI-CLIENT-SECRET-0123456789'
    ann = uid('ann')
    found = {'webui_auth': True, 'matches': [{'id': 'OWUI-1', 'role': 'admin'}], 'holders': [], 'linked': 1,
             'default_role': 'pending', 'signup': False, 'url': None}
    good = {'providers': ['oidc'], 'signup': False, 'password': 403,
            'login': 'https://id.haven.test/ui/oauth2?client_id=haven_webui&code_challenge_method=S256'}
    state = {'found': dict(found), 'now': dict(good), 'reached': True, 'linked': True, 'mounts': '/app /haven-sso',
             'docker': True}
    asked, plain, members = [], fake.call, {}

    def call(method, path, token, body=None):
        if path.endswith('/_basic_secret'):
            return secret if 'haven_webui' in path else 'CLIENT-SECRET'
        if path == '/v1/group/idm_people_self_mail_write':
            return {'attrs': dict(members)}
        return plain(method, path, token, body)

    def run(argv, **options):
        if argv[0] != 'docker':
            return real_run(argv, **options)
        if not state['docker']:
            raise K.Refused('docker is down')
        calls.append(argv)
        out = '{"output": "RECOVERED-PW"}' if 'recover-account' in argv else ''
        if argv[1] == 'inspect':
            out = state['mounts']
        if argv[1:4] == ['exec', '-i', 'open-webui']:
            request = json.loads(options['input'])
            asked.append(request)
            action = request['action']
            if action == 'effective' and state['now'] == 'interrupted':
                raise KeyboardInterrupt
            answer = {'look': state['found'], 'reach': {'reached': state['reached']},
                      'link': {'linked': state['linked']}, 'effective': state['now']}[action]
            out = 'a log line\nHAVEN ' + json.dumps(answer)
        return subprocess.CompletedProcess(argv, 0, out, '')

    fake.call, K._run, K.TTY = call, run, W + '/tty'
    K._connect = lambda: K.Kanidm('haven.test', store, fake, run)
    K._store = lambda: store
    for directory in (K.SIGNIN, W + '/data'):
        os.makedirs(directory, exist_ok=True)
    put(W + '/state/domain', 'haven.test\n')
    put(W + '/state/enabled', '')
    put(W + '/env', 'TLS_ENABLED=yes\nTLS_DOMAIN=haven.test\nAUTH_ENABLED=on\n')
    K.prepare()
    said = io.StringIO()

    def command(*argv, typed=''):
        with open(W + '/tty', 'w') as out:
            out.write(typed)
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            return K.main(list(argv))

    env, marker, linked = K.WEBUI_DIR + '/env', K.SIGNIN + '/webui', K.WEBUI_LINKED
    off = lambda: not os.path.exists(env) and not os.path.exists(marker)     # noqa: E731
    untouched = lambda: off() and not os.path.exists(linked) and not any(    # noqa: E731
        request['action'] == 'link' for request in asked) and ['docker', 'restart', 'open-webui'] not in calls

    kanidm = K._connect()
    with contextlib.redirect_stdout(said):
        kanidm.create_admin(kanidm.setup(), 'ann')
    check('it needs Haven to sign in through Kanidm first', command('open-webui', 'on', 'ann') == 1 and untouched())
    put(K.SIGNIN + '/client', 'CLIENT-SECRET\n')
    check('a person without an email is refused', command('open-webui', 'on', 'ann') == 1 and untouched())
    check('a wrong address is refused', command('set-email', 'ann', typed='not an address\n') == 1
          and command('set-email', 'ann', typed="a'$(id)@example.test\n") == 1
          and 'mail' not in fake.entries[('person', 'ann')])
    check('the tool sets a person\'s email, typed and never an argument',
          command('set-email', 'ann', typed=email.upper() + '\n') == 0
          and fake.entries[('person', 'ann')]['mail'] == [email])
    check('only for a Haven admin', command('set-email', 'bob', typed=email + '\n') == 1)

    for what, key, value in (
            ('no account has the email', 'matches', []),
            ('several accounts have it', 'matches', found['matches'] * 2),
            ('the account is not an admin', 'matches', [{'id': 'OWUI-1', 'role': 'user'}]),
            ('another account is already that sign-in', 'holders', ['OWUI-2']),
            ('new accounts would get access', 'default_role', 'user'),
            ('sign-up is on', 'signup', True),
            ('another WebUI URL is stored', 'url', 'http://pi:3000'),
            ('accounts are off', 'webui_auth', False)):
        state['found'] = {**found, key: value}
        check(f'refused, and nothing is changed, when {what}',
              command('open-webui', 'on', 'ann') == 1 and untouched())
    state['found'] = dict(found)
    for what, key, value, back in (('Open WebUI cannot reach Kanidm', 'reached', False, True),
                                   ('the new version is not deployed', 'mounts', '/app', '/app /haven-sso')):
        state[key] = value
        check(f'refused, and nothing is changed, when {what}',
              command('open-webui', 'on', 'ann') == 1 and untouched())
        state[key] = back
    members['member'] = ['ann@id.haven.test']
    check('refused while people can change their own email', command('open-webui', 'on', 'ann') == 1 and untouched())
    members.clear()

    for what, now in (('Open WebUI still accepts a password', {**good, 'password': 400}),
                      ('the settings did not take', {**good, 'providers': []}),
                      ('the command is interrupted', 'interrupted')):
        state['now'] = now
        del calls[:]
        with contextlib.suppress(KeyboardInterrupt):
            command('open-webui', 'on', 'ann')
        check(f'the password stays in use when {what}', off() and not os.path.exists(linked)
              and calls.count(['docker', 'restart', 'open-webui']) == 2)
    state['now'] = dict(good)

    del asked[:]
    check('open-webui on links the one account to Kanidm\'s permanent ID', command('open-webui', 'on', 'ann') == 0
          and {'action': 'link', 'id': 'OWUI-1', 'sub': ann} in asked and os.path.exists(linked))
    settings = dict(line.split('=', 1) for line in open(env).read().splitlines())
    check('the settings never link by email, refuse passwords and keep PKCE',
          (settings['OAUTH_MERGE_ACCOUNTS_BY_EMAIL'], settings['ENABLE_PASSWORD_AUTH'],
           settings['OAUTH_CODE_CHALLENGE_METHOD'], settings['ENABLE_OAUTH_ID_TOKEN_COOKIE'],
           settings['DEFAULT_USER_ROLE'], settings['ENABLE_OAUTH_PERSISTENT_CONFIG'],
           settings['OAUTH_ALLOWED_ROLES'], settings['UVICORN_ACCESS_LOG'])
          == ('false', 'false', 'S256', 'false', 'pending', 'false', 'admin', 'false'))
    check('a shell reads the settings as written', sh(
        'set -a; . "$F"; printf "%s|%s|%s" "$OAUTH_SCOPES" "$OAUTH_CLIENT_SECRET" "$AUDIT_UVICORN_LOGGER_NAMES"',
        F=env).stdout == f'openid email profile|{secret}|')
    check('they are for root and the container only, and the secret is in the store',
          os.stat(env).st_mode & 0o777 == 0o640 and os.stat(K.WEBUI_DIR).st_mode & 0o777 == 0o750
          and store.records[K.WEBUI_RECORD]['value'] == secret and os.path.exists(marker))
    events = ''.join(open(os.path.join(root, name)).read()
                     for root, _, names in os.walk(W + '/data/events') for name in names)
    check('no secret or email is printed, recorded or put in a command line',
          'open_webui_linked' in events and not any(
              value in text for value in (secret, email, email.upper(), 'RECOVERED-PW')
              for text in (said.getvalue(), events, json.dumps(calls))))
    check('status shows it', command('status') == 0 and 'Open WebUI sign-in: Kanidm' in said.getvalue())

    del calls[:]
    check('sign-in off gives Open WebUI its password back and restarts it', command('sign-in', 'off') == 0 and off()
          and os.path.exists(linked) and ['docker', 'restart', 'open-webui'] in calls)
    K.prepare()
    check('a deploy keeps it so', off())
    stubbed = run
    K._run = lambda argv, **options: (subprocess.CompletedProcess(argv, 0, '', '')
                                      if 'check-sign-in' in argv else stubbed(argv, **options))
    K.Kanidm._an_admin_can_sign_in, real_can = lambda _: True, K.Kanidm._an_admin_can_sign_in
    check('sign-in on takes it away again', command('sign-in', 'on') == 0 and os.path.exists(env))
    command('sign-in', 'off')
    state['found'] = {**found, 'signup': True}
    check('unless its stored settings no longer allow that',
          command('sign-in', 'on') == 1 and off() and os.path.exists(K.SIGNIN + '/client'))
    command('sign-in', 'off')
    state['found'] = {**found, 'linked': 0}
    check('or no account is linked any more', command('sign-in', 'on') == 1 and off())
    state['found'] = dict(found)
    command('sign-in', 'on')
    os.remove(env)
    K.prepare()
    check('a deploy restores the settings of a host that has it on', os.path.exists(env) and os.path.exists(marker))
    state['docker'] = False
    check('sign-in off works without Docker, and says what is left', command('sign-in', 'off') == 0 and off()
          and 'sudo docker restart open-webui' in said.getvalue())
    state['docker'] = True
    command('sign-in', 'on')
    check('open-webui off returns to its password, and stays off',
          command('open-webui', 'off') == 0 and off() and not os.path.exists(linked)
          and command('sign-in', 'on') == 0 and off())
    K.Kanidm._an_admin_can_sign_in = real_can

    command('open-webui', 'on', 'ann')
    check('disable gives the password back', command('disable') == 0 and off())
    K._run = real_run


def compose_command():
    """The command Compose gives Open WebUI: its own start, with the Kanidm settings only when there are any."""
    text = render('on dns auth', 'docker-compose.yml.tmpl')
    found = re.search(r'command: (\["bash", "-c", .*\])\n', text)
    check('the login build mounts the settings read-only into Open WebUI, and no other render does',
          bool(found) and 'target: /haven-sso\n        read_only: true' in text
          and all('haven-sso' not in render(v, 'docker-compose.yml.tmpl') for v in ('off', 'on', 'on dns')))
    work = W + '/start'
    os.makedirs(work, exist_ok=True)
    put(work + '/start.sh', 'echo "started ${ENABLE_PASSWORD_AUTH:-as-today}"\n')
    script = json.loads(found[1])[2].replace('/haven-sso', work + '/sso')

    def start():
        return subprocess.run(['bash', '-c', script], cwd=work, capture_output=True, text=True, check=False,
                              env={'PATH': os.environ['PATH']}).stdout

    os.makedirs(work + '/sso', exist_ok=True)
    before = start()
    put(work + '/sso/env', 'ENABLE_PASSWORD_AUTH=false\n')
    check('without a settings file Open WebUI starts as today, with one it gets them',
          (before, start()) == ('started as-today\n', 'started false\n'))


def account_records():
    """Every account change the root tool can make is recorded (#689), and a failed one."""
    L = K._log()
    directory = W + '/data/events/admin'
    shutil.rmtree(W + '/data/events', ignore_errors=True)
    shutil.rmtree(W + '/state', ignore_errors=True)
    os.makedirs(W + '/state')
    fake, said = fake_api(), io.StringIO()
    fake.wait = lambda *_: None
    K._connect = lambda: K.Kanidm('haven.test', new_store(), fake,
                                  lambda argv: subprocess.CompletedProcess(argv, 0, '{"output": "RECOVERED-PW"}', ''))
    K.TTY = W + '/tty'

    def command(*argv):
        before = len(L._lines(directory + '/events.jsonl'))
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            code = K.main(list(argv))
        made = L._lines(directory + '/events.jsonl')[before:]
        return code, [(r['event'], r['result'], r.get('account')) for r in made], made

    code, made, records = command('create-admin', 'ann')
    check('a new admin is recorded: created, made admin, setup link', code == 0 and made ==
          [('account_created', 'success', 'ann'), ('role_changed', 'success', 'ann'),
           ('setup_link_made', 'success', 'ann')])
    check('with the permanent ID, the role and who did it',
          {r['user_id'] for r in records} == {uid('ann')} and records[1]['role'] == 'haven_admins'
          and all(r['actor'].startswith('root') for r in records))
    check('a new setup link is recorded', command('setup-link', 'ann')[:2] ==
          (0, [('setup_link_made', 'success', 'ann')]))
    check('a link for a name that does not exist is a failure without the typed text',
          command('setup-link', 'hunter2')[:2] == (1, [('setup_link_made', 'failure', 'unknown account')]))
    check('so is a name that is not a name', command('create-admin', 'Secret Pass!')[:2] ==
          (1, [('account_created', 'failure', 'unknown account')]))
    fake.entries[('person', 'bob')] = {'name': ['bob'], 'uuid': [uid('bob')], 'memberof': [K.USERS + '@x']}
    check('a refused role change is recorded', command('create-admin', 'bob')[:2] ==
          (1, [('role_changed', 'failure', 'bob')]))
    plain = fake.call

    def broken(method, path, token, body=None):
        if method == 'POST' and path == '/v1/person' or '_update_intent' in path:
            raise K.Refused('Kanidm refused')
        return plain(method, path, token, body)

    fake.call = broken
    check('a failed account creation and a failed link are recorded',
          command('create-admin', 'carol')[:2] == (1, [('account_created', 'failure', 'carol')])
          and command('setup-link', 'ann')[:2] == (1, [('setup_link_made', 'failure', 'ann')]))
    fake.call = plain
    connect, K._connect = K._connect, lambda: (_ for _ in ()).throw(K.Refused('Kanidm is off'))
    check('a change that cannot start is recorded', command('setup-link', 'ann')[:2] ==
          (1, [('setup_link_made', 'failure', 'unknown account')]))
    check('switching sign-in is recorded, both ways and when refused',
          command('sign-in', 'on')[1] == [('sign_in_switched', 'failure', None)]
          and command('sign-in', 'off')[1] == [('sign_in_switched', 'success', None)])
    K._connect = connect
    kept = open(directory + '/events.jsonl').read()
    check('no link or token is in the record', 'LINK-TOKEN' not in kept and 'SERVICE-TOKEN' not in kept
          and 'hunter2' not in kept and 'Secret' not in kept)
    code, _, _ = command('events', '3')
    shown = said.getvalue().strip().splitlines()[-3:]
    check('events shows the last ones, one JSON line each', code == 0
          and [json.loads(line)['source'] for line in shown] == ['admin'] * 3 and command('events', 'x')[0] == 1)
    check('the directories are closed to others',
          os.stat(W + '/data/events').st_mode & 0o777 == 0o711 and os.stat(directory).st_mode & 0o777 == 0o700
          and os.stat(directory + '/events.jsonl').st_mode & 0o777 == 0o600)


# Lines as Kanidm 1.12.4 writes them, with a setup link's request line among them.
ANN, REQUEST = 'b058f714-4712-4631-b3c7-f899fb6eb2d2', '270d6874-13bb-499a-9a88-140d2f25ce3b'
TAG = ' | event_tag_id: 10'


def kanidm_line(message, level='INFO', icon='ｉ', tag='info', request=REQUEST):
    return f'{request} {level:<8}    ┝━ {icon} [{tag}]: {message}'


def request_line(uri, request=REQUEST):
    return (f'{request} INFO     request [ 17.0ms | 0.42% / 100.00% ] method: POST | uri: {uri} | version: HTTP/1.1 | '
            'connection_address: "172.28.252.3:58854" | client_address: "192.168.1.20" | status_code: 200 | '
            f'latency: 17 | kopid: "{request}"')


NIL = ('00000000-0000-0000-0000-000000000000 WARN     🚧 [warn]:  | audit_event: {"AuthenticationDenied":'
       '{"source":{"Https":"192.168.1.20"},"uuid":"%s","spn":"%s","time":1798809132}}' % (ANN, '%s'))


def log_lines():
    """The filter keeps only the listed events and fields (#689)."""
    L, got = K._log(), []
    sieve = L._Filter('id.haven.test', lambda event, result, **fields: got.append(
        (event, result, {key: value for key, value in fields.items() if value})))

    def feed(*lines):
        del got[:]
        for line in lines:
            with contextlib.suppress(Exception):    # as the filter's loop does
                sieve._feed(line)
        return list(got)

    issued = f'Issuing Token session (privilege_capable) {REQUEST} for ann@id.haven.test {ANN}{TAG}'
    check('a successful sign-in', feed(request_line('/v1/auth'), kanidm_line(issued)) ==
          [('sign_in', 'success', {'account': 'ann', 'user_id': ANN, 'actor': 'ann', 'address': '192.168.1.20'})])
    check('a failed one', feed(NIL % 'ann@id.haven.test') ==
          [('sign_in', 'failure', {'account': 'ann', 'user_id': ANN, 'address': '192.168.1.20', 'when': 1798809132})])
    unknown = kanidm_line('Auth result: NoMatchingEntries | event_tag_id: 12', 'ERROR', '🚨', 'error')
    check('a name Kanidm does not know',
          feed(unknown) == [('sign_in', 'failure', {'account': 'unknown account', 'address': '192.168.1.20'})])
    denied = kanidm_line('Auth result: Denied: account expired' + TAG)
    initial = kanidm_line(f'Initiating Authentication Session | username: ann | issue: Token | privileged: false | '
                          f'uuid: {ANN}')
    check('an account refused before any factor', feed(initial, denied) ==
          [('sign_in', 'failure', {'account': 'ann', 'user_id': ANN, 'address': '192.168.1.20'})])
    check('a denial after a factor is left to the audit event, so it is one record',
          feed(kanidm_line('Auth result: Denied: incorrect password' + TAG, request=ANN)) == [])
    check('sign-in settings being opened', feed(kanidm_line(
        f'Initiating Credential Update Session{TAG} | entry: {ANN} | account.uuid: {ANN}'))[0][0::2] ==
          ('sign_in_settings_opened', {'user_id': ANN, 'address': '192.168.1.20'}))
    refusal = kanidm_line(f'Identity does not have access to the requested scopes{TAG} | ident: User( '
                          f'bob@id.haven.test, {ANN} ) ({REQUEST}, read only) | requested_scopes: {{"openid"}}',
                          'WARN', '🚧', 'warn')
    check('someone who may not open Haven', feed(refusal)[0][:2] == ('haven_sign_in', 'refused')
          and got[0][2]['account'] == 'bob')
    check('anything else is dropped', feed(
        request_line('/ui/reset?token=SECRET-LINK-TOKEN'), 'Logging filter initialized: x',
        kanidm_line('Persisting auth session | session_id: ' + ANN), kanidm_line('Auth result: Continue (TOTP)' + TAG),
        kanidm_line(issued.replace('Issuing', 'Granting')), 'x' + kanidm_line(issued),
        kanidm_line(issued.replace('id.haven.test', 'evil.test')), kanidm_line(issued + ' and more'),
        kanidm_line('Attempting to create user \'' + issued), 'SECRET-LINK-TOKEN') == [])
    check('a request address never comes with a record',
          'SECRET-LINK-TOKEN' not in json.dumps(feed(request_line('/ui/reset?token=SECRET-LINK-TOKEN'),
                                                     kanidm_line(issued))))


def log_files():
    """Writing, rotation and age, and what the reader takes from a directory a container can write (#689)."""
    L, base = K._log(), tempfile.mkdtemp(dir=W)
    directory = base + '/kanidm'
    os.mkdir(directory)
    path = directory + '/events.jsonl'
    L._write(directory, 'sign_in', 'success', account='ann\n{"event":"forged"}\x1b[2J', reason=None)
    text = open(path, 'rb').read()
    check('a value cannot add a line or drive a terminal, and an empty one is left out',
          text.count(b'\n') == 1 and b'\x1b' not in text and b'reason' not in text)
    size, L._MAX_BYTES = L._MAX_BYTES, 400
    for _ in range(40):
        L._write(directory, 'sign_in', 'failure', account='ann')
    check('the files stay within their size', sorted(os.listdir(directory)) == ['events.jsonl', 'events.jsonl.1']
          and all(os.path.getsize(directory + '/' + name) < 600 for name in os.listdir(directory)))
    L._MAX_BYTES = size
    later = time.time() + L._ROTATE_AGE + 1
    L._prune(directory, later)
    check('a month-old file is rotated', os.listdir(directory) == ['events.jsonl.1'])
    check('nothing past its age is shown', L._events(base, time.time() + L._SHOW_AGE + 1) == []
          and L._events(base))
    L._prune(directory, time.time() + L._OLD_AGE + 1)
    check('and the rotated file is removed', os.listdir(directory) == [])
    with open(base + '/secret', 'w') as out:
        out.write('{"time": "%s", "event": "not-yours"}\n' % L._stamp())
    os.symlink(base + '/secret', path)
    os.mkfifo(path + '.1')
    check('a link or a pipe in place of a file is not read', L._events(base) == [])
    check('and is not written through', refused_io(lambda: L._write(directory, 'sign_in', 'success')))
    with open(base + '/secret') as file:
        check('the file behind the link is unchanged', file.read().count('\n') == 1)


def runtime():
    """The Python for the filter: copied once for each pinned image, and kept if a later copy fails (#689)."""
    directory, real_run, calls, works = tempfile.mkdtemp(dir=W), K._run, [], [False]

    def run(argv, **options):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0 if works[0] else 1, '', '')

    del os.environ['HAVEN_KANIDM_NO_COPY']
    K._run = run
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            check('with no Python for the filter, prepare fails', refused(lambda: K._runtime(directory, '0')))
            works[0] = True
            first = K._runtime(directory, '0')
            check('it comes from the auth service\'s pinned image, offline and without capabilities',
                  calls[-1][:7] == ['docker', 'run', '--rm', '--network', 'none', '--cap-drop', 'ALL']
                  and any(re.fullmatch(r'python:\S+@sha256:[0-9a-f]{64}', part) for part in calls[-1]))
            made = len(calls)
            check('and is not copied again', K._runtime(directory, '0') == first and len(calls) == made)
            with open(directory + '/runtime/.image', 'w') as out:
                out.write('python:older\n')
            works[0] = False
            check('a failed copy keeps the earlier one, and the deploy goes on',
                  K._runtime(directory, '0').startswith('python:older\n') and sorted(os.listdir(directory)) ==
                  ['runtime'] and os.path.isfile(directory + '/runtime/log.py'))
    finally:
        K._run, os.environ['HAVEN_KANIDM_NO_COPY'] = real_run, '1'


def refused_io(action):
    with contextlib.suppress(OSError):
        action()
        return False
    return True


def relay():
    """PID 1 in the Kanidm container, with a stand-in server: it never stops for its filter (#689)."""
    base = tempfile.mkdtemp(dir=W)
    events, toml, server = base + '/events', base + '/server.toml', base + '/server.py'
    os.mkdir(events)
    with open(toml, 'w') as out:
        out.write('domain = "id.haven.test"\n')
    # Writes what it is told to, and far more than the pipes hold, then says it got through.
    with open(server, 'w') as out:
        out.write('import os, sys, signal\n'
                  'signal.signal(signal.SIGTERM, lambda *_: os._exit(7))\n'
                  'for order in sys.stdin:\n'
                  '    word = order.strip()\n'
                  '    if word == "flood":\n'
                  '        for _ in range(4000):\n'
                  '            print("noise SECRET-LINK-TOKEN " * 100, flush=True)\n'
                  f'    else:\n        print({NIL!r} % word, flush=True)\n'
                  '    print("SECRET-LINK-TOKEN", file=sys.stderr, flush=True)\n'
                  '    open(os.environ["DONE"], "a").write(word + "\\n")\n')
    process = subprocess.Popen(
        [sys.executable, '-I', '-B', APP + '/kanidm/log.py', 'relay', events, toml, sys.executable, '-u', server],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={'DONE': base + '/done'})

    def wait(good):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            with contextlib.suppress(OSError):
                if good():
                    return True
            time.sleep(0.1)
        return False

    def order(word):
        process.stdin.write((word + '\n').encode())
        process.stdin.flush()
        return wait(lambda: word in open(base + '/done').read().split())

    def accounts():
        return [record['account'] for record in K._log()._lines(events + '/events.jsonl')]

    def filters():
        with open(f'/proc/{process.pid}/task/{process.pid}/children') as file:
            children = [int(pid) for pid in file.read().split()]
        return [pid for pid in children if server.encode() not in open(f'/proc/{pid}/cmdline', 'rb').read()
                or b'log.py' in open(f'/proc/{pid}/cmdline', 'rb').read()]

    try:
        order('ann@id.haven.test')
        check('the relay records what the server logs', wait(lambda: accounts() == ['ann']))
        first = filters()
        os.kill(first[0], signal.SIGSTOP)
        check('a stuck filter does not hold the server up', order('flood'))
        os.kill(first[0], signal.SIGKILL)
        time.sleep(1.2)
        check('nor does a killed one', order('dan@id.haven.test'))
        check('and it is started again', wait(lambda: order('eve@id.haven.test') and 'eve' in accounts())
              and filters() != first)
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=30)        # before stdin closes, which would end the stand-in by itself
        out, err = process.communicate(timeout=30)
        check('a stop reaches the server, and its exit status is the container\'s', process.returncode == 7)
        check('none of the server\'s output comes out of the relay', out == b'' and b'SECRET' not in err)
        check('only events were written', os.listdir(events) == ['events.jsonl']
              and 'SECRET' not in open(events + '/events.jsonl').read())
    finally:
        process.kill()


def refused_by(module, action):
    with contextlib.suppress(module.Refused):
        action()
        return False
    return True


def image(number):
    return 'docker.io/kanidm/server:' + number


def pin(number):
    """A Compose file that pins another release, for the tool and for install.sh."""
    os.environ['HAVEN_KANIDM_COMPOSE'] = U.COMPOSE = f'{W}/pin-{number}.yml'
    with open(U.COMPOSE, 'w') as out:
        out.write(f'services:\n  kanidm:\n    image: {image(number)}\n')


def unpin():
    os.environ.pop('HAVEN_KANIDM_COMPOSE', None)
    U.COMPOSE = OVERLAY


def put(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w') as out:
        out.write(text)


def releases():
    """An upgrade that skips a release is refused before anything changes; others back up first."""
    shutil.rmtree(W + '/state', ignore_errors=True)
    shutil.rmtree(W + '/data', ignore_errors=True)
    put(W + '/env', 'TLS_DOMAIN=haven.test\n')

    check('the release date of the pinned release is recorded', U._series(U._pinned()) == U.RELEASE[0])
    check('the recorded first image is what #681 shipped', U.BASELINE.startswith(image('1.12.4@sha256:')))
    for old, new, good in (('1.12.4', '1.12.9', True), ('1.12.4', '1.13.0', True), ('1.13.0', '1.12.4', True),
                           ('1.12.4', '1.14.0', False), ('1.14.0', '1.12.4', False), ('1.12.4', '2.13.0', False)):
        check(f'{old} to {new} is {"accepted" if good else "refused"}',
              refused_by(U.K, lambda: U._allowed(image(old), image(new))) != good)

    gate = ('die() { echo "die: $*"; exit 1; }; warn() { echo warn; }; event() { echo "$1"; }\n'
            'source scripts/lib/tls.sh\n')
    on = {'TLS_ENABLED': 'yes', 'AUTH_ENABLED': 'on', 'TLS_DOMAIN': 'haven.test'}
    pin('1.14.0')
    check('off: a skipped release is ignored', sh(gate + 'kanidm_refuse_release_skip .', **on).returncode == 0)
    put(W + '/state/domain', 'haven.test\n')
    put(W + '/state/enabled', '')
    put(W + '/data/kanidm/data/kanidm.db', 'DATABASE')

    install = open(APP + '/install.sh').read()
    refusal = install.index('( tls_load_env_file_values "$ENV_FILE"; tls_apply_flags; matrix_refuse_domain_change )')
    check('install.sh refuses it before the first thing it writes', 'kanidm_refuse_release_skip "$SCRIPT_DIR"' in
          install[:refusal] and refusal < install.index('if (( DRY_RUN )); then'))
    env = W + '/install.env'
    put(env, 'TLS_ENABLED=yes\nTLS_VALIDATION=dns\nTLS_DOMAIN=haven.test\nAUTH_ENABLED=on\n')
    before = (open(env).read(), sorted(os.walk(W + '/state')), sorted(os.walk(W + '/data')))
    result = sh('./install.sh --dry-run', HAVEN_ENV_FILE=env, HAVEN_STACK_ENV_FILE=env)
    check('install.sh stops on a skipped release and changes nothing',
          result.returncode != 0 and 'one release at a time' in result.stderr
          and before == (open(env).read(), sorted(os.walk(W + '/state')), sorted(os.walk(W + '/data'))))
    result = sh(gate + 'kanidm_deploy_gate .', **on)
    check('the deploy gate stops too, before it writes a config or a backup',
          result.returncode == 1 and 'die:' in result.stdout
          and os.listdir(W + '/data/kanidm/data') == ['kanidm.db'] and not os.path.exists(W + '/data/kanidm/config'))
    check('kanidm.py enable is refused too', refused_by(U.K, U._before_enable))

    calls, running, broken = [], {'image': image('1.12.4'), 'status': 'running'}, []
    real_run = U.K._run

    def run(argv, **options):
        if argv[0] != 'docker':
            return real_run(argv, **options)
        calls.append(argv[1])
        if argv[1] == 'inspect':
            template = argv[3]
            return subprocess.CompletedProcess(argv, 0, running['image' if 'Image' in template else 'status'], '')
        if argv[1] == 'run':
            calls.append(argv[argv.index('/sbin/kanidmd') - 1])
            target = W + '/data/kanidm' + argv[argv.index('backup', argv.index('/sbin/kanidmd')) + 1]
            with gzip.open(target, 'wt') as out:
                out.write('{"version": "1.12", "entries": []}' if not broken else '{"vers')
        return subprocess.CompletedProcess(argv, 0, '', '')

    U.K._run = run
    pin('1.13.0')
    backups = lambda: sorted(os.listdir(W + '/data/kanidm/data/backup'))       # noqa: E731
    quiet = contextlib.redirect_stderr(io.StringIO())
    with quiet:
        U.pre_upgrade()
    order = [c for c in calls if c != 'inspect']
    check('an upgrade stops the server, backs up with the old image and starts it again',
          order == ['stop', 'run', image('1.12.4'), 'start'] and len(backups()) == 1
          and backups()[0].startswith('pre-upgrade-1.12.4-'))
    broken.append(True)
    del calls[:]
    check('a backup that is not complete stops the upgrade, with the server started again',
          refused_by(U.K, U.pre_upgrade) and calls[-1] == 'start')
    broken.clear()
    running['image'] = image('1.13.0')
    del calls[:]
    U.pre_upgrade()
    check('a container already on the new image is not backed up again', set(calls) == {'inspect'})
    running['image'] = image('1.12.4')
    with contextlib.redirect_stderr(io.StringIO()):
        for _ in range(U.PRE_KEPT + 2):
            U.pre_upgrade()
    check('only the newest pre-upgrade backups are kept', len(backups()) == U.PRE_KEPT)

    check('before the first record, the image of #681 counts', U._recorded() == U.BASELINE)
    answered = types.SimpleNamespace(wait=lambda *_: None)
    real_api, U._api = U._api, lambda *_: answered
    running['image'] = image('1.13.0')
    U.deployed()
    check('the running image is recorded once it answers', U._recorded() == image('1.13.0'))
    pin('1.14.0')
    check('and the next release is then accepted', not refused_by(U.K, U._check_release))

    def silent(*_):
        raise U.K.Refused('Kanidm did not answer')

    U._api = lambda *_: types.SimpleNamespace(wait=silent)
    running['image'] = image('1.14.0')
    check('an image that never answers is not recorded',
          refused_by(U.K, U.deployed) and U._recorded() == image('1.13.0'))
    U._api, U.K._run = real_api, real_run
    unpin()


def restore_refusals():
    """What `restore` checks before it stops anything."""
    real_run, calls = U.K._run, []

    def run(argv, **options):
        if argv[0] != 'docker':
            return real_run(argv, **options)
        calls.append(argv[1])
        return subprocess.CompletedProcess(argv, 0, U._pinned() if argv[1] == 'inspect' else '', '')

    U.K._run, U.K.TTY = run, W + '/tty'
    good, old, cut = W + '/good.json.gz', W + '/old.json.gz', W + '/cut.json.gz'
    whole = '{"version": "%s", "entries": []}' % U._series(U._pinned())
    for path, text in ((good, whole), (old, '{"version": "0.9", "entries": []}'), (cut, whole[:-5])):
        with gzip.open(path, 'wt') as out:
            out.write(text)
    put(W + '/tty', 'yes\n')
    with contextlib.redirect_stderr(io.StringIO()):
        check('a backup of another release is refused', refused_by(U.K, lambda: U.restore(old)))
        check('an incomplete backup is refused', refused_by(U.K, lambda: U.restore(cut)))
        check('a restore needs the address typed', refused_by(U.K, lambda: U.restore(good)))
    check('none of them stopped or ran anything', set(calls) == {'inspect'})

    put(W + '/tty', 'id.haven.test\n')
    database = W + '/data/kanidm/data/kanidm.db'
    for name, answer in (('a failed restore', (1, '')), ('a restore that does nothing', (0, 'setup failed'))):
        def failing(argv, **options):
            if argv[0] != 'docker' or argv[1] != 'run':
                return run(argv, **options)
            put(database, 'HALF WRITTEN')
            return subprocess.CompletedProcess(argv, answer[0], answer[1], '')

        U.K._run = failing
        put(database, 'DATABASE')
        del calls[:]
        with contextlib.redirect_stderr(io.StringIO()):
            refused_it = refused_by(U.K, lambda: U.restore(good))
        check(f'{name} puts the old database back and starts the server',
              refused_it and open(database).read() == 'DATABASE' and calls[-2:] == ['stop', 'start']
              and not os.path.exists(W + '/data/kanidm/data/restore'))

    # A restore brings back the backup's client secret, so the auth service needs it at once (#683).
    def working(argv, **options):
        if argv[0] != 'docker' or argv[1] != 'run':
            return run(argv, **options)
        return subprocess.CompletedProcess(argv, 0, 'Restore Success', '')

    fake, store, asked = fake_api(), new_store(), []
    plain, real_connect, client = fake.call, U.K._connect, U.K.SIGNIN + '/client'

    def call(method, path, token, body=None):
        if path.endswith('/_basic_secret'):
            asked.append(path)
            return 'RESTORED-SECRET'
        return plain(method, path, token, body)

    fake.call, fake.wait = call, lambda *_: None

    def recovered(argv):
        return subprocess.CompletedProcess(argv, 0, '{"output": "RECOVERED-PW"}', '')

    U.K._run, U.K._connect = working, lambda: U.K.Kanidm('haven.test', store, fake, recovered)
    put(database, 'DATABASE')
    os.makedirs(U.K.SIGNIN, exist_ok=True)
    said = io.StringIO()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
        U.restore(good)
        stayed_off = not asked and not os.path.exists(client)
        put(client, 'SECRET-FROM-BEFORE')
        U.restore(good)
    check('a restore with sign-in off leaves it off', stayed_off)
    check('a restore with sign-in on hands the auth service the restored client secret, and shows it nowhere',
          open(client).read() == 'RESTORED-SECRET\n' and os.stat(client).st_mode & 0o777 == 0o640
          and 'RESTORED-SECRET' not in said.getvalue())
    os.remove(client)
    U.K._run, U.K._connect = real_run, real_connect


def planted_links():
    """Kanidm can write under data/. A link planted there is refused, its target is untouched."""
    real_run, real_private = U.K._run, U._private
    calls, leave = [], {}
    data, outside = W + '/data/kanidm/data', W + '/outside'
    put(outside + '/file', 'HOST FILE')
    put(outside + '/dir/kanidm.db', 'HOST DIRECTORY')
    good = W + '/good.json.gz'

    def state():
        return [(path, open(path).read() if os.path.isfile(path) else sorted(os.listdir(path)),
                 os.lstat(path).st_mode, os.lstat(path).st_uid, os.lstat(path).st_gid)
                for path in (outside + '/file', outside + '/dir', outside + '/dir/kanidm.db')]

    def run(argv, **options):
        if argv[0] != 'docker':
            return real_run(argv, **options)
        calls.append(argv[1])
        if argv[1] == 'inspect':
            answer = 'running' if 'Status' in argv[3] else U._pinned() if not leave.get('old') else leave['old']
            return subprocess.CompletedProcess(argv, 0, answer, '')
        if argv[1] == 'run' and leave.get('act'):
            leave['act']()
        return subprocess.CompletedProcess(argv, 1 if argv[1] == 'run' else 0, '', '')

    def plant(name):
        shutil.rmtree(data, ignore_errors=True)
        put(data + '/kanidm.db', 'DATABASE')
        if name:
            with contextlib.suppress(FileNotFoundError):
                os.remove(f'{data}/{name}')
            os.symlink(outside + ('/dir' if name in ('restore', 'previous', 'backup') else '/file'), f'{data}/{name}')

    def attempt(action):
        del calls[:]
        before = state()
        with contextlib.redirect_stderr(io.StringIO()):
            stopped_it = refused_by(U.K, action)
        return stopped_it and state() == before

    U.K._run, U.K.TTY = run, W + '/tty'
    put(W + '/tty', 'id.haven.test\n')
    for name in (*U.DATABASE, 'restore', 'previous', 'backup'):
        plant(name)
        check(f'restore refuses a link at {name}, changes nothing and starts Kanidm again',
              attempt(lambda: U.restore(good)) and calls[-2:] == ['stop', 'start'] and 'run' not in calls)
        pin('1.13.0')
        leave['old'] = image('1.12.4')
        plant(name)
        check(f'the backup before an upgrade refuses a link at {name}',
              attempt(U.pre_upgrade) and calls[-2:] == ['stop', 'start'] and 'run' not in calls)
        unpin()
        leave.clear()

    plant(None)
    os.symlink(good, W + '/link.json.gz')
    check('a linked backup file is refused before anything stops',
          attempt(lambda: U.restore(W + '/link.json.gz')) and 'stop' not in calls)

    def swap():         # the old image leaves a link where its backup should be
        shutil.rmtree(data + '/backup')
        os.symlink(outside + '/dir', data + '/backup')

    pin('1.13.0')
    leave.update(old=image('1.12.4'), act=swap)
    plant(None)
    check('a link left by the backup command is not followed', attempt(U.pre_upgrade) and calls[-1] == 'start')
    unpin()

    def swap_previous():
        shutil.rmtree(data + '/previous')
        os.symlink(outside + '/dir', data + '/previous')

    leave.clear()
    leave['act'] = swap_previous
    plant(None)
    check('a link left by a failed restore is not copied back',
          attempt(lambda: U.restore(good)) and calls[-1] == 'start'
          and open(data + '/kanidm.db').read() == 'DATABASE')

    def cannot(*_):
        raise U.K.Refused('no space')

    leave.clear()
    plant(None)
    U._private = cannot
    check('a failure while preparing the restore starts Kanidm again',
          attempt(lambda: U.restore(good)) and calls[-2:] == ['stop', 'start'])
    U.K._run, U._private = real_run, real_private


def doctor():
    """Silent while off; fails when Kanidm is down or its backup is too old."""
    real_run = U.K._run
    state = {'status': 'running', 'health': 'healthy', 'started': '2020-01-01T00:00:00.5Z'}

    def run(argv, **options):
        if argv[0] != 'docker':
            return real_run(argv, **options)
        template = argv[3]
        key = 'started' if 'StartedAt' in template else 'health' if 'Health' in template else 'status'
        return subprocess.CompletedProcess(argv, 0 if state['status'] else 1, state[key], '')

    U.K._run = run
    K.prepare()
    released, U.RELEASE = U.RELEASE, (U._series(U._pinned()), datetime.date(2026, 11, 1))     # fixed dates below
    backups = W + '/data/kanidm/data/backup'
    shutil.rmtree(backups, ignore_errors=True)      # Kanidm makes it
    newest = backups + '/backup-2026-01-01T00:00:00Z.json.gz'
    put(newest, 'x')
    early = U.RELEASE[1] + datetime.timedelta(days=10)

    def levels(today=early):
        return [level for level, _, _ in U.doctor(today)]

    def says(word, today=early):
        return ' '.join(level for level, message, _ in U.doctor(today) if word in message)

    check('a healthy server with a fresh backup passes', levels() == ['pass'] * 4)
    os.utime(newest, (time.time() - U.MAX_AGE - 60,) * 2)
    check('a backup that is too old fails', says('backup') == 'fail')
    state['started'] = time.strftime('%Y-%m-%d %H:%M:%S.000000001 +0000 UTC', time.gmtime())
    check('just after a start it only warns', says('backup') == 'warn')
    state['started'] = '2020-01-01T00:00:00Z'
    os.remove(newest)
    check('no backup at all fails', says('backup') == 'fail')
    put(newest, 'x')
    state['health'] = 'unhealthy'
    check('an unhealthy server fails', says('down') == 'fail')
    state['status'] = 'exited'
    check('a stopped server fails', says('down') == 'fail')
    state['status'], state['health'] = 'running', 'healthy'
    check('support ends four months after the release', U._support_ends() == datetime.date(2027, 3, 1))
    check('a release near its end warns', says('support', datetime.date(2027, 2, 10)) == 'warn')
    check('an ended release warns', says('ended', datetime.date(2027, 4, 1)) == 'warn')
    os.remove(W + '/data/kanidm/config/chain.pem')
    check('a missing certificate fails', says('certificate') == 'fail')

    block = re.search(r'^KANIDM_STATE=.*?^unset KANIDM_STATE\n', open(APP + '/doctor.sh').read(), re.M | re.S)[0]
    script = ('SCRIPT_DIR=$PWD; pass() { echo "pass $1"; }; warn() { echo "warn $1|$2"; }\n'
              'fail() { echo "fail $1|$2"; }\n' + block)
    stubs = W + '/bin'
    os.makedirs(stubs, exist_ok=True)
    os.symlink(shutil.which('false'), stubs + '/docker')     # every docker call fails
    result = sh(script, PATH=stubs + ':' + os.environ['PATH'])
    check('doctor.sh reports what the helper says',
          result.returncode == 0 and 'fail Kanidm is down (no container)|Run sudo' in result.stdout)
    os.remove(W + '/state/enabled')
    result = sh(script, PATH=stubs + ':' + os.environ['PATH'])
    check('doctor.sh says nothing while Kanidm is off',
          U.doctor() == [] and result.stdout == '' and result.returncode == 0)
    U.K._run, U.RELEASE = real_run, released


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


def start(directory, image):
    command = json.loads(re.search(r'command: (\[.*?\])\n', open(OVERLAY).read(), re.S)[1])   # as Compose runs it
    docker('run', '-d', '--name', 'haven-kanidm', '--network', 'haven-kanidm', '--ip', '172.28.252.2',
           '--user', '10001:10001', '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
           '--no-healthcheck',      # the image's own looks for /data/server.toml; Compose sets ours
           '--memory', '512m', '--log-driver', 'none', '-v', directory + '/data:/data:Z',
           '-v', directory + '/config:/config:ro,Z', '-v', directory + '/runtime:/haven:ro,Z',
           '-v', os.path.dirname(directory) + '/events/kanidm:/events:Z', image, *command)
    K.Api('id.haven.test', directory + '/ca.pem').wait()


def sign_in(api, name, secret):
    """Password plus one-time code, as a person does; returns the account's permanent ID."""
    headers = {}
    for step in ({'init2': {'username': name, 'issue': 'token', 'privileged': False}}, {'begin': 'passwordmfa'},
                 {'cred': {'totp': totp(secret)}}, {'cred': {'password': PASSWORD}}):
        status, answer, session = api._request('POST', '/v1/auth', {'step': step}, headers)
        assert status == 200, status
        if session:
            headers['X-KANIDM-AUTH-SESSION-ID'] = session
    return api.call('GET', '/v1/self', answer['state']['success'])['youare']['attrs']['uuid']


def recovery(directory, image, secret):
    """Kanidm's own backups, the backup before an upgrade, and a restore into a scratch server."""
    print('--- backup and restore')
    docker('start', 'haven-kanidm')
    api = K.Api('id.haven.test', directory + '/ca.pem')
    api.wait()
    identity = sign_in(api, 'ann', secret)
    backups = directory + '/data/backup'
    deadline = time.monotonic() + 90
    while not any(map(U.ONLINE.fullmatch, os.listdir(backups))) and time.monotonic() < deadline:
        time.sleep(3)
    check('Kanidm writes its own backup into the backup directory', any(map(U.ONLINE.fullmatch, os.listdir(backups))))
    report = U.doctor()
    healthy = [level for level, _, _ in report][:1] == ['pass'] and 'fail' not in [level for level, _, _ in report]
    check('doctor passes on the running server', healthy)
    if not healthy:
        print(report)       # fixed messages only

    os.environ['HAVEN_KANIDM_COMPOSE'] = U.COMPOSE = W + '/pin.yml'
    with open(U.COMPOSE, 'w') as out:                   # the same release under another name: an image change
        out.write(f'services:\n  kanidm:\n    image: {image.split("@")[0]}\n')
    U.pre_upgrade()
    saved = W + '/saved.json.gz'
    name = next(n for n in os.listdir(backups) if U.PRE.fullmatch(n))
    shutil.copyfile(backups + '/' + name, saved)
    check('the backup before an upgrade is complete and the server runs again',
          U._backup_series(saved) == U.RELEASE[0] and sign_in_after_wait(api, 'ann', secret) == identity)
    check('the backup directory is closed to others', os.stat(directory + '/data').st_mode & 0o77 == 0)

    docker('rm', '-f', 'haven-kanidm')                  # the database is lost
    shutil.rmtree(directory)
    K.prepare()
    start(directory, image)
    api = K.Api('id.haven.test', directory + '/ca.pem')
    store = new_store()
    fresh = K.Kanidm('haven.test', store, api)
    token = fresh.setup()
    fresh.create_admin(token, 'later')
    U.K._connect = lambda: U.K.Kanidm('haven.test', store, U.K.Api('id.haven.test', directory + '/ca.pem'))
    U.K.TTY = W + '/tty'
    with open(U.K.TTY, 'w') as out:
        out.write('id.haven.test\n')
    U.restore(saved)
    check('the account from the backup signs in to the scratch server with the same user ID',
          sign_in_after_wait(api, 'ann', secret) == identity)
    service = store.records[K.RECORD]['value']
    check('the service token works after the restore, and what came after the backup is gone',
          api.call('GET', '/v1/person/later', service) is None
          and api.call('GET', '/v1/person/bob', service) is not None)


def sign_in_after_wait(api, name, secret):
    api.wait()
    return sign_in(api, name, secret)


def real():
    del os.environ['HAVEN_KANIDM_NO_COPY']
    mine = {'network': ['haven-kanidm', 'haven-kanidm-persona'],
            'container': ['haven-kanidm', 'haven-kanidm-caddy', 'haven-auth']}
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
        with open(directory + '/config/server.toml') as out:
            config = out.read()
        with open(directory + '/config/server.toml', 'w') as out:       # every minute, not every 6 hours
            out.write(config.replace('00 */6 * * *', '* * * * *'))
        start(directory, image)
        health = re.search(r'test: \["CMD", (.*)\]', open(APP + '/kanidm/docker-compose.kanidm.yml').read())[1]
        check('Kanidm runs unprivileged, read-only and without capabilities, and its health check passes',
              docker('exec', 'haven-kanidm', *json.loads(f'[{health}]'), good=False).returncode == 0)
        merged()
        secret = flows(directory, ca)
        signing_in(directory, secret)
        recovery(directory, image, secret)
    finally:
        for name in mine['container']:
            docker('rm', '-f', name, good=False)
        for name in mine['network']:
            docker('network', 'rm', name, good=False)
        docker('image', 'rm', AUTH_IMAGE, good=False)


class Browser:
    """A person's browser, as far as a sign-in needs one: cookies, redirects and Kanidm's forms."""

    def __init__(self, directory, name, secret):
        self.name, self.secret, self.kanidm, self.haven, self.asked = name, secret, {}, {}, []
        self.context = ssl.create_default_context(cafile=directory + '/ca.pem')

    def send(self, jar, link, method, path, host, form=None):
        headers = {'Host': host, 'Accept': 'text/html', 'Origin': 'https://' + host}
        if jar is self.haven:
            headers['X-Forwarded-Host'] = host       # Caddy always says (#685)
        if jar:
            headers['Cookie'] = '; '.join(f'{key}={value}' for key, value in jar.items())
        body = None
        if form is not None:
            body, headers['Content-Type'] = urllib.parse.urlencode(form), 'application/x-www-form-urlencoded'
        try:
            link.request(method, path, body, headers)
            reply = link.getresponse()
            page = reply.read().decode()
        finally:
            link.close()
        for value in reply.headers.get_all('Set-Cookie') or ():
            key, _, rest = value.partition(';')[0].partition('=')
            jar[key] = rest
            if not rest or 'Max-Age=0' in value:
                del jar[key]
        return reply.status, reply.headers.get('Location'), page, reply.headers

    def auth(self, path, host='haven.test', method='GET'):
        link = http.client.HTTPConnection('172.28.252.4', 8080, timeout=30)
        return self.send(self.haven, link, method, path, host)[:3]

    def at_kanidm(self, url):
        """Follow Kanidm's pages from its authorisation address back to Haven, or to a refusal."""
        context, method, form = self.context, 'GET', None

        class Direct(http.client.HTTPSConnection):
            def connect(self):
                raw = socket.create_connection(('172.28.252.2', 8443), 30)
                self.sock = context.wrap_socket(raw, server_hostname='id.haven.test')

        for _ in range(20):
            parts = urllib.parse.urlsplit(url)
            path = parts.path + ('?' + parts.query if parts.query else '')
            status, location, page, headers = self.send(
                self.kanidm, Direct('id.haven.test', timeout=30), method, path, 'id.haven.test', form)
            location = location or headers.get('HX-Redirect')
            method, form = 'GET', None
            if location:
                if location.startswith('https://haven.test/'):
                    return location
                url = urllib.parse.urljoin(url, location)
                continue
            action = re.search(r'action="(/ui/(?:login/\w+|oauth2/consent))"', page)
            if not action:
                return None
            step, method = action[1], 'POST'
            url = 'https://id.haven.test' + step
            self.asked.append(step.rsplit('/', 1)[1])
            hidden = dict(re.findall(r'name="(consent_token|redirect|mech)" value="([^"]*)"', page))
            form = {'begin': {'username': self.name}, 'totp': {'totp': totp(self.secret)}, 'pw': {'password': PASSWORD},
                    'consent': hidden, 'mech_choose': hidden}[self.asked[-1]]
        return None

    def visit(self, path):
        """Start at a Haven sign-in address; returns the status Haven answers Kanidm's callback with."""
        del self.asked[:]
        status, location, _ = self.auth(path)
        assert status == 302 and location.startswith('https://id.haven.test/ui/oauth2?'), status
        self.callback = self.at_kanidm(location)
        if self.callback is None:
            return None
        return self.auth(self.callback[len('https://haven.test'):])[0]


def signing_in(directory, secret):
    """The built auth image signs in against the real Kanidm, and the root switch moves both ways."""
    print('--- Haven sign-in')
    docker('start', 'haven-kanidm')
    api = K.Api('id.haven.test', directory + '/ca.pem')
    api.wait()
    docker('build', '-q', '-t', AUTH_IMAGE, APP + '/auth')
    keys = W + '/test-keys'            # throwaway keys for the tests: the image has no openssl command
    os.makedirs(keys)
    for name in ('kanidm', 'other'):
        K._openssl('ecparam', '-name', 'prime256v1', '-genkey', '-noout', '-out', f'{keys}/{name}.pem')
        K._own(f'{keys}/{name}.pem', 0, K.AUTH_UID, 0o640)
    K._own(keys, 0, K.AUTH_UID, 0o750)
    result = docker('run', '--rm', '--network', 'none', '-v', APP + '/auth:/t:ro,z', '-v', keys + ':/keys:ro,z',
                    '-e', 'HAVEN_TEST_KEYS=/keys', '-w', '/t', AUTH_IMAGE,
                    'python3', '-B', '-m', 'unittest', 'test_oidc', good=False)
    check('the sign-in tests, signatures included, pass inside the image',
          result.returncode == 0 and 'skipped' not in result.stderr)
    if result.returncode:
        print(result.stderr[-3000:])

    old = 'the-old-haven-password'
    hashed = docker('run', '--rm', '--network', 'none', AUTH_IMAGE, 'python3', '-c',
                    f'import bcrypt; print(bcrypt.hashpw(b"{old}", bcrypt.gensalt(4)).decode())').stdout.strip()
    signin = W + '/state/signin'
    ann = Browser(directory, 'ann', secret)

    events = K._events_directory({'data': W + '/data', 'base': '0'}, 'auth')

    def auth_records():
        return [(r['result'], r.get('method'), r.get('account')) for r in K._log()._lines(events + '/events.jsonl')]

    statement = W + '/statement'         # where the auth service writes its public key (#685)
    os.makedirs(statement)
    K._own(statement, K.AUTH_UID, K.AUTH_UID, 0o755)

    access = W + '/access'               # root publishes sessions.json here (#687)
    os.makedirs(access, exist_ok=True)
    K._own(access, 0, K.AUTH_UID, 0o750)

    def deploy_auth():
        docker('rm', '-f', 'haven-auth', good=False)
        docker('run', '-d', '--name', 'haven-auth', '--network', 'haven-kanidm', '--ip', '172.28.252.4',
               '--read-only', '--cap-drop', 'ALL', '-e', 'TLS_DOMAIN=haven.test', '-e', 'HAVEN_AUTH_USER=owner',
               '-e', 'HAVEN_AUTH_HASH=' + hashed, '-e', 'HAVEN_AUTH_COOKIE_SECRET=dummy-cookie-secret',
               '-e', 'HAVEN_AUTH_RATE_LIMIT=50', '-v', signin + ':/signin:ro,z', '-v', events + ':/events:z',
               '-v', APP + '/kanidm/log.py:/app/haven_log.py:ro,z', '-v', statement + ':/statement:z',
               '-v', access + ':/access:ro,z', AUTH_IMAGE)
        for _ in range(30):
            with contextlib.suppress(OSError, http.client.HTTPException):
                if ann.auth('/healthz')[0] == 200:
                    return
            time.sleep(1)

    deploy_auth()

    def password_login():
        link = http.client.HTTPConnection('172.28.252.4', 8080, timeout=30)
        jar = {}
        status = ann.send(jar, link, 'POST', '/auth/login', 'haven.test',
                          {'username': 'owner', 'password': old, 'next': 'https://haven.test/'})[0]
        return status, jar

    check('before the switch, the password login works', password_login()[0] == 302 and ann.auth('/auth/login')[0] == 200)
    check('the password sign-in is recorded by the auth container', auth_records()[-1:] ==
          [('success', 'password', 'owner')])
    store = new_store()
    K._connect = lambda: K.Kanidm('haven.test', store, K.Api('id.haven.test', directory + '/ca.pem'))
    said = io.StringIO()
    with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
        code = K.main(['sign-in', 'on'])
    check('sign-in on: an admin is enrolled, and the auth service reaches Kanidm with its secret', code == 0)
    if code:
        print(said.getvalue())
    client = signin + '/client'
    info = os.stat(client)
    check('the client secret is for root and the auth service only, and is not shown',
          (info.st_mode & 0o777, info.st_uid, info.st_gid) == (0o640, 0, K.AUTH_UID)
          and open(client).read().strip() not in said.getvalue())
    check('now the password is refused', password_login() == (403, {}))

    check('an admin signs in through Kanidm and the callback opens a session',
          ann.visit('/auth/login?next=https://hub.haven.test/') == 302 and 'haven_auth' in ann.haven
          and ann.auth('/verify')[0] == 200)
    check('the same callback cannot be used twice', ann.auth(ann.callback[len('https://haven.test'):])[0] == 403)
    check('and the Kanidm sign-in to Haven, with its account', auth_records()[-1] == ('success', 'kanidm', 'ann'))
    first = ann.haven['haven_auth']
    time.sleep(3)       # past the clock slack, so the earlier sign-in is old
    check('a plain sign-in reuses Kanidm\'s session', ann.visit('/auth/login?next=https://haven.test/') == 302
          and not {'totp', 'pw'} & set(ann.asked))
    check('which the console does not accept',
          ann.auth('/auth/admin-session', 'admin.haven.test')[1].startswith('https://haven.test/auth/reauth?'))
    check('the console asks Kanidm for the factors again and then opens',
          ann.visit('/auth/reauth?next=https://admin.haven.test/') == 302 and {'totp', 'pw'} <= set(ann.asked)
          and ann.auth('/auth/admin-session', 'admin.haven.test')[1] == 'https://admin.haven.test/'
          and ann.auth('/verify-admin', 'admin.haven.test')[0] == 200 and ann.haven['haven_auth'] != first)
    link = http.client.HTTPConnection('172.28.252.4', 8080, timeout=30)
    identity = ann.send(ann.haven, link, 'GET', '/verify-admin', 'admin.haven.test')[3].get('X-Haven-Identity')
    # The ID that owns personas is the one Kanidm knows the person by.
    ann_id = api.call('GET', '/v1/person/ann', store.records[K.RECORD]['value'])['attrs']['uuid'][0]
    check('the console is told who is asking, in a statement the agent can check',
          haven_statement.verify(identity or '', 'haven-console', statement + '/console.pub') == (ann_id, 'admin'))

    token = store.records[K.RECORD]['value']
    made = api.call('GET', '/v1/person/bob/_credential/_status', token)
    bob = Browser(directory, 'bob', BOB[0])
    check('bob has a passkey or code, as a standard user', bool(made['creds']) and bob.visit('/auth/login') is None
          and 'haven_auth' not in bob.haven)
    check('and Kanidm\'s refusal of someone who is not an admin is recorded',
          ('haven_sign_in', 'refused', 'bob') in [record[:3] for record in kanidm_records()])
    api.call('POST', f'/v1/group/{K.ADMINS}/_attr/member', token, ['bob'])
    bob = Browser(directory, 'bob', BOB[0])
    time.sleep(31)      # a one-time code cannot be used twice
    check('made an admin, the same person signs in', bob.visit('/auth/login') == 302 and bob.auth('/verify')[0] == 200)

    # #687: what a reset, disable, removal or changed role publishes.
    bob_id = api.call('GET', '/v1/person/bob', token)['attrs']['uuid'][0]

    def publish(ended):
        with open(access + '/sessions.json', 'w') as out:
            json.dump({'version': 1, 'ended': ended, 'notices': {}, 'links': {}}, out)
        K._own(access + '/sessions.json', 0, K.AUTH_UID, 0o640)

    time.sleep(31)      # a one-time code cannot be used twice
    publish({bob_id: int(time.time())})
    check('an ended session is refused on its next request', bob.auth('/verify')[0] == 302)
    time.sleep(2)
    del bob.asked[:]
    first = bob.at_kanidm(bob.auth('/auth/login')[1])
    again = bob.auth(first[len('https://haven.test'):])[1] if first else ''
    check('Kanidm\'s open session alone does not sign them in again: Haven asks for a fresh sign-in',
          'max_age=0' in again and 'haven_auth' not in bob.haven or bob.auth('/verify')[0] == 302)
    second = bob.at_kanidm(again) if again else None
    check('and a fresh sign-in with the factors opens a new session',
          bool(second) and {'totp', 'pw'} <= set(bob.asked)
          and bob.auth(second[len('https://haven.test'):])[0] == 302 and bob.auth('/verify')[0] == 200)

    gone = ['1970-01-01T00:00:00+00:00']
    api.call('DELETE', f'/v1/group/{K.ADMINS}/_attr/member', token, ['bob'])
    api.call('PUT', '/v1/person/ann/_attr/account_expire', token, gone)
    time.sleep(47)
    check('a disabled account loses its session within a minute', ann.auth('/verify')[0] == 302)
    logs = docker('logs', 'haven-auth')
    logs = logs.stdout + logs.stderr
    check('the auth log holds no code, state or token',
          'GET /auth/oidc/callback' in logs and not re.search(r'code=|state=|eyJ', logs))
    check('so does a person removed from the admin group', bob.auth('/verify')[0] == 302)
    for attribute in ('passkeys', 'attested_passkeys', 'primary_credential'):      # as a reset does (#687)
        api.call('DELETE', f'/v1/person/bob/_attr/{attribute}', token)
    check('the service token removes a person\'s passkeys, password and code',
          K.Kanidm.has_sign_in(lambda method, path: api.call(method, path, token), 'bob') is False)
    api.call('DELETE', '/v1/person/ann/_attr/account_expire', token, gone)

    time.sleep(1)
    check('ann signs in again once enabled', ann.visit('/auth/login') == 302)
    docker('stop', 'haven-kanidm')
    check('with Kanidm down an open session still works', ann.auth('/verify')[0] == 200)
    with contextlib.redirect_stdout(io.StringIO()):
        code = K.main(['sign-in', 'off'])
    status, jar = password_login()
    check('sign-in off works with Kanidm down, and the old password opens a session at once',
          code == 0 and status == 302 and 'haven_auth' in jar and ann.auth('/verify')[0] == 302)
    deploy_auth()
    check('and stays off when the container is made again', password_login()[0] == 302)
    docker('start', 'haven-kanidm')
    api.wait()
    with contextlib.redirect_stdout(io.StringIO()):
        K.main(['sign-in', 'on'])
    deploy_auth()
    check('on stays on when the container is made again',
          password_login() == (403, {}) and ann.visit('/auth/login') == 302)
    check('after all that, no event holds a code, token or password',
          no_secret_kept(PASSWORD, old, store.records[K.RECORD]['value'], 'eyJ'))
    docker('rm', '-f', 'haven-auth')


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
                  f'HAVEN_POST_DEPLOY_VERIFY_LOG={W}/v.log\nTLS_DOMAIN=haven.test\n')
    result = docker('compose', '--env-file', env, '--project-directory', APP, '-f', base,
                    '-f', APP + '/kanidm/docker-compose.kanidm.yml', 'config', '--format', 'json')
    services = json.loads(result.stdout)['services']
    members = sorted(name for name, service in services.items() if 'kanidm-net' in service.get('networks', {}))
    check('only Caddy and the auth service share Kanidm\'s network', members == ['auth', 'kanidm', 'proxy'])
    check('Open WebUI finds the public Kanidm name at Caddy, on its own network',
          services['proxy']['networks']['default']['aliases'] == ['id.haven.test']
          and list(services['open-webui']['networks']) == ['default'])
    mounts = {mount['target']: mount for mount in services['proxy']['volumes']}
    check('Caddy reads the branding folder, and keeps its own mounts', {'/etc/caddy/Caddyfile', '/data'} <= set(mounts)
          and mounts['/srv/kanidm-branding'].get('read_only') and os.path.isdir(mounts['/srv/kanidm-branding']['source']))
    check('the proxy keeps its other networks', {'default', 'persona-proxy'} <= set(services['proxy']['networks']))


def kanidm_records(settle=2):
    """What the filter wrote from the real server's output."""
    time.sleep(settle)
    return [(r['event'], r['result'], r.get('account'), r.get('user_id'))
            for r in K._log()._events(W + '/data/events') if r['source'] == 'kanidm']


def attempt(api, name, *steps):
    headers = {}
    for step in ({'init2': {'username': name, 'issue': 'token', 'privileged': False}}, *steps):
        status, _, session = api._request('POST', '/v1/auth', {'step': step}, headers)
        if status != 200:
            return
        if session:
            headers['X-KANIDM-AUTH-SESSION-ID'] = session


def recorded_sign_ins(api, token, secret):
    """#689's acceptance, against the pinned image. It fails if an upgrade changes Kanidm's wording."""
    print('--- sign-in records')
    ann = api.call('GET', '/v1/person/ann', token)['attrs']['uuid'][0]
    time.sleep(31)          # a one-time code cannot be used twice
    before = kanidm_records()
    sign_in(api, 'ann', secret)
    check('one successful sign-in makes one record',
          kanidm_records()[len(before):] == [('sign_in', 'success', 'ann', ann)])
    before = kanidm_records()
    attempt(api, 'ann', {'begin': 'passwordmfa'}, {'cred': {'totp': (totp(secret) + 1) % 10 ** 6}})
    check('one failed sign-in makes one record',
          kanidm_records()[len(before):] == [('sign_in', 'failure', 'ann', ann)])
    before = kanidm_records()
    attempt(api, 'typed-by-mistake-passw0rd')
    check('an unknown name is "unknown account"',
          kanidm_records()[len(before):] == [('sign_in', 'failure', 'unknown account', None)])
    api.call('PUT', '/v1/person/ann/_attr/account_expire', token, ['1970-01-01T00:00:00+00:00'])
    before = kanidm_records()
    attempt(api, 'ann')
    check('a disabled account trying is one record',
          kanidm_records()[len(before):] == [('sign_in', 'failure', 'ann', ann)])
    api.call('DELETE', '/v1/person/ann/_attr/account_expire', token)
    check('opening a setup link is recorded for its account',
          ('sign_in_settings_opened', 'success', None, ann) in kanidm_records(0))

    # The filter is a child of PID 1: kill it and Kanidm keeps answering, and it comes back.
    kill = ('import os, signal\n'
            'for p in os.listdir("/proc"):\n'
            '    if p.isdigit() and p not in ("1", str(os.getpid())):\n'
            '        if b"/haven/log.py" in open("/proc/%s/cmdline" % p, "rb").read():\n'
            '            os.kill(int(p), signal.SIGKILL)\n')
    docker('exec', 'haven-kanidm', '/haven/lib/ld-musl.so.1', '--library-path', '/haven/lib', '/haven/bin/python3',
           '-I', '-c', kill)
    api.wait(10)
    before = kanidm_records()
    for _ in range(2):
        time.sleep(2)
        attempt(api, 'nobody-there')
    check('with the filter killed Kanidm still answers, and the filter is started again',
          ('sign_in', 'failure', 'unknown account', None) in kanidm_records()[len(before):])


def no_secret_kept(*secrets_):
    """No event file or Docker log holds a setup link, a token, a password or an address."""
    kept = str(docker('logs', 'haven-kanidm', good=False))
    for root, _, files in os.walk(W + '/data/events'):
        for name in files:
            with open(os.path.join(root, name)) as file:
                kept += file.read()
    return not any(secret in kept for secret in secrets_) and 'token=' not in kept and '/ui/' not in kept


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
        status, state = post('/v1/credential/_update', [{'password': PASSWORD}, session])
        assert status == 200, status
        check(f'{group}: a password alone cannot be saved', not state['can_commit']
              and post('/v1/credential/_commit', session)[0] != 200)
        _, state = post('/v1/credential/_update', ['totpgenerate', session])
        secret = state['mfaregstate']['TotpCheck']
        passwords[name] = secret
        _, state = post('/v1/credential/_update', [{'totpverify': [totp(secret), 'phone']}, session])
        check(f'{group}: password plus a one-time code is saved', state['can_commit']
              and post('/v1/credential/_commit', session)[0] == 200)
        return secret

    ann = enrol('ann', link, K.ADMINS)
    # A haven_users member cannot be made by this tool yet (#679); make one as the service would.
    api.call('POST', '/v1/person', token, {'attrs': {'name': ['bob'], 'displayname': ['bob']}})
    api.call('POST', f'/v1/group/{K.USERS}/_attr/member', token, ['bob'])
    made = api.call('GET', '/v1/person/bob/_credential/_update_intent/600', token)
    BOB.append(enrol('bob', made['token'], K.USERS))

    def sign_in(name):
        """A session from a password and a one-time code."""
        headers = {}
        for step in ({'init2': {'username': name, 'issue': 'token', 'privileged': False}}, {'begin': 'passwordmfa'},
                     {'cred': {'totp': totp(passwords[name])}},
                     {'cred': {'password': 'Correct-horse-battery-staple-42'}}):
            status, answer, session = api._request('POST', '/v1/auth', {'step': step}, headers)
            assert status == 200, status
            if session:
                headers['X-KANIDM-AUTH-SESSION-ID'] = session
        return answer['state']['success']

    def applinks(name):
        """What this person's Applications page lists."""
        listed = api.call('GET', '/v1/self/_applinks', sign_in(name))
        return {link['Oauth2']['name']: (link['Oauth2']['display_name'], link['Oauth2']['redirect_url'])
                for link in listed}

    check('an admin sees exactly the three tiles', applinks('ann') == TILES)
    check('a person outside haven_admins sees none', applinks('bob') == {})
    recorded_sign_ins(api, token, ann)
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

    def branding(address, link):
        """Haven's name and pictures, never Kanidm's."""
        def body(path, *more):
            return subprocess.run(['curl', '-skf', *more, '--compressed', '--resolve', f'id.haven.test:443:{address}',
                                   'https://id.haven.test' + path], capture_output=True, check=False).stdout

        ours = {}
        for name in os.listdir(APP + '/kanidm/branding'):
            with open(f'{APP}/kanidm/branding/{name}', 'rb') as file:
                ours[file.read()] = name
        # Kanidm's own pictures, from the running image. img/icons/ holds plain symbols, not Kanidm's.
        archive = subprocess.run(['docker', 'cp', 'haven-kanidm:/hpkg/img', '-'], capture_output=True, check=True).stdout
        names = tarfile.open(fileobj=io.BytesIO(archive)).getnames()
        pictures = sorted(name for name in names if re.fullmatch(r'img/[^/]+\.(svg|png|jpe?g|gif|webp)', name))
        missed = [name for name in pictures if body('/pkg/' + name) not in ours]
        check(f'all {len(pictures)} Kanidm pictures are replaced {missed or ""}', pictures and not missed)
        check('the sign-in logo is the Haven logo', ours.get(body('/pkg/img/logo-square.svg?v=x')) == 'logo.svg')
        check('the style file and the app name are ours', ours.get(body('/pkg/override.css')) == 'override.css'
              and ours.get(body('/manifest.webmanifest')) == 'manifest.webmanifest')
        check('other page files still come from Kanidm', b'<svg' in body('/pkg/img/icons/key.svg')
              and len(body('/pkg/style.css')) > 1000)
        # override.css finds Kanidm's own name by its place on the page.
        named = r'class="kanidm_logo" />\s*<h[23]>Kanidm id\.haven\.test</h[23]>'
        check('Kanidm\'s name is where the style file replaces it', re.search(named, body('/ui/login').decode())
              and re.search(named, body('/ui/reset').decode()))
        setup = body('/ui/reset?token=' + link).decode()
        check('and on the setup page', re.search(r'<div class="text-center">\s*<h3>[^<]*</h3>\s*<p>.*?</p>\s*'
                                                 r'<p><strong>Kanidm domain:</strong>[^<]*</p>\s*</div>', setup, re.S))
        # override.css gives each tile its picture by the client's name, which is the picture's id.
        apps = body('/ui/apps', '-H', 'Authorization: Bearer ' + sign_in('ann')).decode()
        bar = r'<a class="navbar-brand[^>]*>\s*<img[^>]*>\s*<div class="ps-2">Kanidm id\.haven\.test</div>\s*</a>'
        check('and in the top bar after signing in', re.search(bar, apps))
        style = body('/pkg/override.css').decode()
        drawn = dict(re.findall(r'\.oauth2-img#(\w+) \{ content: url\((\S+?)\) \}', style))
        check('every tile has its own picture', set(drawn) == set(TILES) and len(set(drawn.values())) == len(TILES)
              and all(ours.get(body(path)) == path.rsplit('/', 1)[1] for path in drawn.values())
              and all(re.search(rf'class="oauth2-img"[^>]*\sid="{name}"', apps) for name in TILES))
        check('a client with no picture of its own keeps the plain icon',
              ours.get(body('/pkg/img/icon-oauth2.svg')) == 'apps.svg')

    print('--- Caddy')
    rendered = render('on dns auth kanidm', ca=ca)
    snippets = ''.join(re.search(rf'^\({name}\) \{{\n.*?^\}}\n', rendered, re.S | re.M)[0]
                       for name in ('trusted_only', 'secure_headers', 'drop_haven_headers', 'hsts', 'page_request',
                                    'hub_on_404'))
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
           '-v', config + ':/etc/caddy/Caddyfile:ro,Z', '-v', APP + '/kanidm/branding:/srv/kanidm-branding:ro',
           'docker.io/library/caddy:2.11.9-alpine')
    docker('network', 'connect', '--ip', '172.28.252.3', 'haven-kanidm', 'haven-kanidm-caddy')
    os.chmod(config, 0o644)
    docker('start', 'haven-kanidm-caddy')
    address = '172.28.252.3'
    for _ in range(30):
        if '200' in curl(address, '/status'):
            break
        time.sleep(1)
    check('the sign-in page is served over the checked hop', ' 200' in curl(address, '/ui/login'))
    fresh = io.StringIO()
    kanidm.setup_link(token, 'ann', fresh)
    branding(address, re.search(r'token=(\S+)', fresh.getvalue())[1])
    # #710: a tile is rewritten to its file name alone. Anything else gets an empty refusal, with or without asking
    # for a page: no file, no redirect and no loop.
    for path, status in (('/pkg/img/tile-none.svg', '404'), ('/pkg/img/TILE-HUB.SVG', '404'),
                         ('/pkg/img/tile-%5c..%5clogo.svg', '404'), ('/pkg/img/tile-%3F%7Benv.TLS_DOMAIN%7D.svg', '404'),
                         ('/pkg/img/tile-%00.svg', '400')):
        replies = [curl(address, path, '--path-as-is', *more).lower()
                   for more in ((), ('-H', 'Accept: text/html'))]
        check(f'no tile, a plain {status}: {path}', all(
            reply.split()[1:2] == [status] and '\ncontent-length: 0\n' in reply.replace('\r', '')
            and '\nlocation:' not in reply for reply in replies))
    # Encoded slashes that climb out of /pkg are not a tile request: Kanidm answers, as for any other unknown path.
    check('a tile name cannot climb out of the folder', all(
        ' 404' in curl(address, path, '--path-as-is') for path in (
            '/pkg/img/tile-%2f..%2f..%2f..%2fetc%2fpasswd.svg', '/pkg/img/tile-..%2f..%2fCaddyfile.svg')))
    check('OpenID discovery is served',
          ' 200' in curl(address, '/oauth2/openid/haven/.well-known/openid-configuration'))
    for path in ('/v1/auth', '/v1/self', '/%76%31/self', '//v1/self', '/V1/self', '/scim/v1/Entry',
                 '/ui/admin/persons', '/ui/api/admin/groups', '/ui/%61pi/admin/persons'):
        check(f'{path} is a 404 at Caddy', ' 404' in curl(address, path, '--path-as-is'))
    # #690: only Kanidm's own 404 for a page a person opens goes to the hub.
    page = ('-H', 'Accept: text/html')
    for path in ('/nothing', '/ui/nothing?x=1'):
        reply = curl(address, path, *page).lower()
        check(f'a page Kanidm does not have goes to the hub: {path}',
              ' 302' in reply and 'location: https://hub.haven.test/' in reply.splitlines())
        check(f'and is still a 404 for anything else: {path}', ' 404' in curl(address, path))
    for path in ('/ui/login', '/ui/reset?token=' + link, '/ui/reset?token=not-a-link', '/ui/oauth2?client_id=nothing',
                 '/oauth2/openid/haven/.well-known/openid-configuration', '/pkg/style.css', '/pkg/nothing.css',
                 '/v1/self', '/ui/admin/persons'):
        reply = curl(address, path, *page)
        check(f'the same answer with or without asking for a page: {path.partition("?")[0]}',
              'hub.haven.test' not in reply and reply.split()[1:2] == curl(address, path).split()[1:2])
    check('a persona network gets nothing', 'HTTP/' not in curl(persona, '/ui/login'))
    curl(address, '/ui/reset?token=' + link)
    docker('stop', 'haven-kanidm')
    check('a stopped Kanidm is a 502', ' 502' in curl(address, '/ui/reset?token=LEAKCHECK-' + link))
    logs = docker('logs', 'haven-kanidm-caddy')
    logs = logs.stdout + logs.stderr
    check('Caddy logged the failure with the link redacted', 'token=REDACTED' in logs)
    check('no token or setup link is in any container log', link not in logs and token not in logs
          and link not in str(docker('logs', 'haven-kanidm', good=False)))
    docker('start', 'haven-kanidm')
    api.wait()
    check('the Kanidm events hold no setup link, token or password',
          kanidm_records() and no_secret_kept(link, token, PASSWORD, 'LEAKCHECK', 'typed-by-mistake'))
    docker('stop', 'haven-kanidm')
    return ann


if __name__ == '__main__':
    try:
        if sys.argv[1:] == ['--real']:
            real()
        else:
            offline_render()
            offline()
            owner()
            account_records()
            compose_command()
            open_webui()
            log_lines()
            log_files()
            relay()
            runtime()
            releases()
            restore_refusals()
            planted_links()
            doctor()
    finally:
        subprocess.run(['rm', '-rf', '--', W], check=False)
    sys.exit(1 if FAILED else 0)
