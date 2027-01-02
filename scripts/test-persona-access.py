#!/usr/bin/env python3
"""Who may open what, through a real Caddy (#685): the rendered routes, the real
auth service and stub apps on loopback. Grant limits of 4 minutes are cut to 3
seconds; nothing else about the proxy is changed but scheme, ports and TLS.

Caddy comes from CADDY_BIN, then `caddy` on PATH, then docker (the pinned stock
image, host networking). Without one of them, or without bcrypt, the tests are
skipped; without Caddy, REQUIRE_CADDY=1 fails instead. test-same-origin-guard.sh
runs this file.

Where the cryptography library is here, the auth service signs with its own keys,
attached by the function that main() uses, and one run starts the service as its
own process, as the deploy does (#695). Without it OpenSSL stand-ins sign, and
REQUIRE_CADDY=1 fails instead.
"""
import http.client
import http.server
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from types import SimpleNamespace

APP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(APP, 'auth'), os.path.join(APP, 'scripts')]
try:
    import app
    import haven_statement
    from test_auth import DOMAIN, OWNER as ALICE, PASSWORD, USER, base_env, write_map
    from test_access import BOB, CAROL, OpenSSLFilesKey, OpenSSLKey, rows
except ImportError as error:
    if error.name != 'bcrypt':
        raise
    if os.environ.get('REQUIRE_CADDY') == '1':
        sys.exit('no bcrypt, but REQUIRE_CADDY=1')
    # CI installs bcrypt for every change to auth/ or the Caddyfile template.
    print('[SKIP] no bcrypt: the access tests need the auth service')
    sys.exit(0)

IMAGE = 'caddy@sha256:4851e54a46b206517c574821bb5cc67f170d2156041e9fbc4c9193b45e84a75b'
LIMIT = 3                                   # seconds, for the 4 minutes
OPENING = {'Sec-Fetch-Dest': 'document', 'Sec-Fetch-Mode': 'navigate'}
SOCKET = {'Connection': 'Upgrade', 'Upgrade': 'websocket', 'Sec-Fetch-Site': 'same-origin'}
REAL_KEYS = importlib.util.find_spec('cryptography') is not None


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(APP, path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def compose_environment(path, service):
    """{NAME: value as written} of one service's environment, from a compose file."""
    with open(os.path.join(APP, path)) as handle:
        text = handle.read()
    block = re.search(r'^  %s:\n((?:    .*\n|\n)+)' % service, text, re.M).group(1)
    block = re.search(r'^    environment:\n((?:      .*\n)+)', block, re.M).group(1)
    return dict(re.findall(r'^      ([A-Z_]+): (.*)$', block, re.M))


def find_caddy():
    binary = os.environ.get('CADDY_BIN') or shutil.which('caddy')
    if binary:
        return [binary]
    return ['docker'] if shutil.which('docker') else None


class Stub(http.server.BaseHTTPRequestHandler):
    """A persona app or a Haven service: tells what reached it. /stream* and upgrades stay open."""
    protocol_version = 'HTTP/1.1'
    seen = []

    def handle_any(self):
        type(self).seen.append((self.server.role, self.path, dict(self.headers)))
        length = int(self.headers.get('Content-Length') or 0)
        if length:
            self.rfile.read(length)
        ticking = 'idle' not in self.path
        if self.path.startswith('/drop'):     # a failing service: no answer, or half of one
            self.close_connection = True
            if self.path.startswith('/drop-midway'):
                self.send_response(200)
                self.send_header('Content-Length', '100')
                self.end_headers()
                self.wfile.write(b'half')
            return
        streams = self.path.startswith(('/stream', '/api/events'))
        if self.headers.get('Upgrade') and not streams:     # these never switch
            self.send_response(101)
            self.send_header('Upgrade', 'websocket')
            self.send_header('Connection', 'Upgrade')
            self.end_headers()
            return self.hold(ticking)
        self.send_response(200)
        if streams:
            self.send_header('Content-Type', 'text/event-stream')
            self.send_header('Connection', 'close')
            self.end_headers()
            self.wfile.write(b'data: open\n\n')
            return self.hold(ticking)
        body = json.dumps({'role': self.server.role, 'headers': dict(self.headers)}).encode()
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Set-Cookie', 'app_session=made-up; Path=/')
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def hold(self, ticking):
        self.close_connection = True
        try:
            for _ in range(LIMIT * 40):
                time.sleep(0.1)
                if ticking:
                    self.wfile.write(b'data: tick\n\n')
                    self.wfile.flush()
        except OSError:
            pass

    do_GET = do_POST = do_HEAD = handle_any

    def log_message(self, *args):
        pass


def serve(server):
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def free_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


def rendered(work, variant):
    script = ('set -euo pipefail\n'
              'export HAVEN_APP_DIR="$1"\n'
              'source "$1/scripts/lib/tls.sh"\n'
              'LOCAL_DOMAIN=home.test TLS_ENABLED=yes TLS_DOMAIN="$2" ACME_EMAIL=a@example.test '
              'TLS_VALIDATION=dns ACME_DNS_PROVIDER=cloudflare ACME_CA="$TLS_CA_STAGING_URL" AUTH_ENABLED=on '
              'HAVEN_AUTH_USER=u HAVEN_AUTH_HASH=h\n'
              'tls_prepare_render_values "$4"\n'
              'tls_render_to_file "$1/status/Caddyfile.tmpl" "$4" "$3"\n')
    out = os.path.join(work, 'rendered')
    subprocess.run(['bash', '-c', script, 'render', APP, DOMAIN, out, variant], check=True, capture_output=True)
    with open(out) as handle:
        return handle.read()


def for_loopback(text, ports, work):
    """Only what a test cannot have: TLS, upstream addresses, ports and the 4 minutes."""
    hop = re.search(r'^\tservers 127\.0\.0\.1:8011 \{\n.*?^\t\}\n', text, re.M | re.S).group(0)
    assert hop.count('write 4m') == 1 and text.count('stream_timeout 4m') == 1
    options = text[:text.index('(trusted_only) {')]
    logs = ''.join(found.group(0) for found in re.finditer(r'^\tlog(?: \w+)? \{\n.*?^\t\}\n', options, re.M | re.S))
    head = '{\n\tauto_https off\n\tadmin off\n\thttp_port %d\n%s%s}\n' % (ports['caddy'], hop, logs)
    body = text[text.index('(trusted_only) {'):text.index('# --- HTTP -> HTTPS redirect')]
    body = re.sub(r'^\(tls_dns\) \{\n.*?^\}\n', '', body, flags=re.M | re.S)
    body = body.replace('\timport tls_dns\n', '')
    body = re.sub(r'^https://id\.\{\$TLS_DOMAIN\} \{\n.*?^\}\n', '', body, flags=re.M | re.S)     # needs Kanidm's CA
    body = re.sub(r'^https://', 'http://', body, flags=re.M)
    text = head + body
    for name, port in (('auth:8080', 'auth'), ('haven-admin:8090', 'console'), ('open-webui:8080', 'webui'),
                       ('ollama:11434', 'webui'), ('status:8088', 'status')):
        text = text.replace(name, '127.0.0.1:%d' % ports[port])
    for old, new in (('8011', str(ports['hop'])), ('write 4m', 'write %ds' % LIMIT),
                     ('stream_timeout 4m', 'stream_timeout %ds' % LIMIT), ('/data/persona-files/', work + '/routes/')):
        text = text.replace(old, new)
    return text


class Running(unittest.TestCase):
    """The rendered Caddyfile and the real auth service, with stand-ins behind them."""
    VARIANT = 'on dns auth kanidm'

    @classmethod
    def files_port(cls, ports):
        """Where the file browser's route leads: the stand-in, except for the real one."""
        return ports['app']

    @classmethod
    def start_auth(cls, signin):
        """The handler inside this process, so that a test can plant a signed-in person."""
        for name in ('client', 'ca.pem'):
            with open(os.path.join(signin, name), 'w') as handle:
                handle.write('stub\n')
        config = app.Config(base_env(HAVEN_AUTH_ACCESS_DIR=cls.access, HAVEN_AUTH_SIGNIN_DIR=signin,
                                     HOST='127.0.0.1', HAVEN_AUTH_EVENTS_DIR=cls.work + '/events'))   # #686
        config.port = 0
        cls.auth = serve(app.build_server(config))
        cls.auth.handle_error = lambda *args: None      # Caddy drops connections it is done with
        cls.addClassCleanup(cls.auth.server_close)
        cls.addClassCleanup(cls.auth.shutdown)
        cls.handler = cls.auth.RequestHandlerClass
        cls.handler.log_message = lambda *args: None
        if REAL_KEYS:
            app._install_signers(cls.auth, cls.statement)       # as main() does
            cls.key = SimpleNamespace(public=os.path.join(cls.statement, 'console.pub'))
            cls.files_key = OpenSSLFilesKey(cls.work)           # only to check what was signed
            cls.files_key.public = os.path.join(cls.statement, 'files.pub')
        else:
            if os.environ.get('REQUIRE_CADDY') == '1':
                raise RuntimeError('no cryptography, but REQUIRE_CADDY=1')
            cls.key = OpenSSLKey(cls.work)
            cls.handler.signer = cls.key
            cls.files_key = OpenSSLFilesKey(cls.work)
            cls.handler.files_signer = staticmethod(cls.files_key)
        return cls.auth.server_address[1]

    @classmethod
    def setUpClass(cls):
        caddy = find_caddy()
        cls.work = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.work)
        signin, cls.access, cls.statement = (os.path.join(cls.work, name) for name in ('signin', 'access', 'statement'))
        for directory in (signin, cls.access, cls.statement, cls.work + '/routes', cls.work + '/events'):
            os.mkdir(directory)
        auth_port = cls.start_auth(signin)
        ports = {'auth': auth_port, 'caddy': free_port(), 'hop': free_port(), 'dead': free_port()}
        for role in ('app', 'console', 'webui', 'status'):
            stub = serve(http.server.ThreadingHTTPServer(('127.0.0.1', 0), Stub))
            stub.role = role
            stub.handle_error = lambda *args: None      # cut streams are the point
            setattr(cls, role + '_stub', stub)
            cls.addClassCleanup(stub.server_close)
            cls.addClassCleanup(stub.shutdown)
            ports[role] = stub.server_address[1]
        cls.port = ports['caddy']

        files = cls.files_port(ports)
        with open(cls.work + '/routes/personas.caddy', 'w') as handle:
            for persona in ('alice', 'bob'):
                handle.write('import persona_app %s hermes 127.0.0.1 %d\n' % (persona, ports['app']))
                handle.write('import persona_files_signed %s files 127.0.0.1 %d\n' % (persona, files))
            handle.write('import persona_app bob canvas 127.0.0.1 %d\n' % ports['dead'])
        config_file = cls.work + '/Caddyfile'
        with open(config_file, 'w') as handle:
            handle.write(for_loopback(rendered(cls.work, cls.VARIANT), ports, cls.work))
        environment = dict(os.environ, TLS_DOMAIN=DOMAIN, LOCAL_DOMAIN='home.test')
        run = ['run', '--config', config_file, '--adapter', 'caddyfile']
        log = open(cls.work + '/caddy.log', 'w')
        cls.addClassCleanup(log.close)
        if caddy == ['docker']:
            name = 'haven-access-test-%d' % os.getpid()
            command = ['docker', 'run', '--rm', '--name', name, '--network', 'host', '-e', 'TLS_DOMAIN',
                       '-e', 'LOCAL_DOMAIN', '-v', cls.work + ':' + cls.work + ':ro,z', IMAGE, 'caddy', *run]
        else:
            command = [*caddy, *run]
        process = subprocess.Popen(command, env=environment, stdout=log, stderr=log)

        def stop():
            if caddy == ['docker']:
                subprocess.run(['docker', 'rm', '-f', name], capture_output=True, check=False)
            process.terminate()
            process.wait(timeout=30)
        cls.addClassCleanup(stop)
        for _ in range(240):
            with socket.socket() as probe:
                if not probe.connect_ex(('127.0.0.1', cls.port)):
                    return
            time.sleep(0.5)
        with open(cls.work + '/caddy.log') as handle:
            raise RuntimeError('Caddy did not start: ' + handle.read()[-3000:])

    def setUp(self):
        self.publish()
        Stub.seen.clear()

    def publish(self, owners=None, grant=None):
        write_map(self.access, rows(owners or {'alice': ALICE, 'bob': BOB}, grant))

    def person(self, user, role='admin'):
        sid = 'session-%s-%s' % (user, role)
        kanidm = self.handler.kanidm
        kanidm._rows[kanidm._key(sid)] = {
            'user': user, 'role': role, 'nonce': 'n', 'refresh': 'r', 'expires': int(time.time()) + 600,
            'checked': time.monotonic() + 600, 'tried': time.monotonic(), 'lock': threading.Lock()}
        return 'haven_auth=' + sid

    def connect(self, host, cookie=None, method='GET', path='/x', headers=None, body=None):
        sent = dict(headers or {}, Host=host)
        if cookie:
            sent['Cookie'] = cookie
        link = http.client.HTTPConnection('127.0.0.1', self.port, timeout=LIMIT * 6)
        link.request(method, path, body=body, headers=sent)
        return link

    def ask(self, host, cookie=None, method='GET', path='/x', headers=None, body=None):
        link = self.connect(host, cookie, method, path, headers, body)
        try:
            reply = link.getresponse()
            answer = {name.lower(): value for name, value in reply.getheaders() if name.lower() != 'date'}
            return reply.status, answer, reply.read()
        finally:
            link.close()

    def lasts(self, cookie, path, headers=None, expect=None):
        """Seconds until an open stream or socket on bob's app is closed, up to twice the limit."""
        link = socket.create_connection(('127.0.0.1', self.port), timeout=LIMIT * 2)
        self.addCleanup(link.close)
        sent = dict(headers or {}, Host='bob-hermes.' + DOMAIN, Cookie=cookie)
        link.sendall(('GET %s HTTP/1.1\r\n%s\r\n' % (
            path, ''.join('%s: %s\r\n' % item for item in sent.items()))).encode())
        started, got = time.monotonic(), b''
        try:
            while time.monotonic() - started < LIMIT * 2:
                chunk = link.recv(4096)
                if not chunk:
                    break
                got += chunk
        except socket.timeout:
            pass
        except OSError:
            pass
        self.assertIn(expect or (b' 101 ' if headers else b' 200 '), got.split(b'\r\n')[0] + b' ')
        return time.monotonic() - started


class FailedProxy(Running):
    def logged(self):
        with open(self.work + '/caddy.log') as handle:
            return [json.loads(line) for line in handle if line.startswith('{')]

    def failures(self, host, cookie, path):
        """The request headers Caddy logged for one failed request."""
        def requests(skip):
            return [line['request']['headers'] for line in self.logged()[skip:] if 'request' in line]

        before = len(self.logged())
        link = self.connect(host, cookie, path=path)
        try:
            link.getresponse().read()
        except (http.client.HTTPException, OSError):
            pass
        link.close()
        for _ in range(20):      # Caddy writes a line after it has answered
            if requests(before):
                break
            time.sleep(0.1)
        return requests(before)

    def test_a_failed_proxy_logs_no_statement_and_a_grant_nothing_more(self):
        admin, owner = self.person(CAROL), self.person(BOB)
        session = self.handler.admin.issue(admin.partition('=')[2], int(time.time()) + 60)
        console = (('admin.' + DOMAIN, admin + '; __Host-haven_admin=' + session))
        self.publish(grant={'bob': int(time.time()) + 600})
        seen = []
        # Caddy logs half an answer. It does not log a 502 that handle_errors answers (#690),
        # so the other failures are only looked for in the whole log.
        for path in ('/drop', '/drop-midway'):
            with self.subTest(console=path):
                Stub.seen.clear()
                lines = self.failures(*console, path)
                self.assertTrue(lines or path == '/drop', 'Caddy logged no failure')
                seen.append(Stub.seen[-1][2]['X-Haven-Identity'])     # it was sent to the console
        stub = type(self).console_stub
        address = stub.server_address
        stub.shutdown()
        stub.server_close()
        try:
            with self.subTest(console='refused'):
                self.failures(*console, '/refused')
        finally:
            again = serve(http.server.ThreadingHTTPServer(address, Stub))
            again.role, again.handle_error = 'console', stub.handle_error
            type(self).console_stub = again
            self.addClassCleanup(again.server_close)
            self.addClassCleanup(again.shutdown)
        for path in ('/drop', '/drop-midway'):
            with self.subTest(files=path):
                Stub.seen.clear()
                self.failures('bob-files.' + DOMAIN, owner, path)
                seen.append(Stub.seen[-1][2]['X-Haven-Files'])
        for path in ('/drop', '/drop-midway'):
            with self.subTest(app=path):
                theirs = self.failures('bob-hermes.' + DOMAIN, owner + '; kept=1', path)
                granted = self.failures('bob-hermes.' + DOMAIN, admin + '; kept=1', path)
                self.assertTrue(path == '/drop' or theirs and granted, 'Caddy logged no failure')
                names = {name for headers in granted for name in headers}
                self.assertLessEqual(names - {name for headers in theirs for name in headers},
                                     {'X-Haven-Grant', 'X-Haven-Upstream'})
        time.sleep(0.5)
        with open(self.work + '/caddy.log') as handle:
            text = handle.read()
        for secret in ['X-Haven-Identity', 'X-Haven-Files', admin.partition('=')[2], owner.partition('=')[2], session, 'kept=1', *seen]:
            self.assertNotIn(secret, text)


class WithoutKanidm(FailedProxy):
    VARIANT = 'on dns auth'     # the other logger writes the failures here


class Through(Running):
    def test_each_hostname_for_each_person(self):
        now = int(time.time())
        people = {'owner': self.person(ALICE), 'another user': self.person(CAROL, 'user'),
                  'bob, a standard user': self.person(BOB, 'user'), 'admin': self.person(CAROL)}
        shared = {DOMAIN: 200, 'status.' + DOMAIN: 302, 'admin.' + DOMAIN: 302}
        want = {'owner': (True, True, False), 'another user': (False, False, False),
                'bob, a standard user': (False, False, True), 'admin': (True, False, False)}
        for grant, bobs_for_admin in ((None, False), ({'bob': now + 60}, True), ({'bob': now - 1}, False)):
            self.publish(grant=grant)
            for who, cookie in people.items():
                open_shared, open_alice, open_bob = want[who]
                if who == 'admin':
                    open_alice, open_bob = False, bobs_for_admin
                if who == 'owner':
                    open_bob = bobs_for_admin               # alice is an admin too
                for extra in ({}, SOCKET):
                    for persona, opens in (('alice', open_alice), ('bob', open_bob)):
                        for app_name in ('hermes', 'files'):
                            with self.subTest(who=who, grant=grant, app=persona + app_name, socket=bool(extra)):
                                link = self.connect('%s-%s.%s' % (persona, app_name, DOMAIN), cookie, headers=extra)
                                status = link.getresponse().status
                                link.close()
                                self.assertEqual(status, (101 if extra else 200) if opens else 404)
                for host, status in shared.items():
                    with self.subTest(who=who, host=host):
                        got = self.ask(host, cookie, path='/')[0]
                        if not open_shared:
                            self.assertEqual(got, 403)
                        elif host != 'admin.' + DOMAIN:     # the console wants its own session too
                            self.assertEqual(got, status)
                with self.subTest(who=who, host='hub'):       # #691: for everyone signed in
                    self.assertEqual(self.ask('hub.' + DOMAIN, cookie, path='/')[0], 200)
        for host in ['alice-hermes.' + DOMAIN, 'nobody-hermes.' + DOMAIN, 'hub.' + DOMAIN, *shared]:
            for extra in ({}, OPENING, SOCKET):
                status, answer, _ = self.ask(host, headers=extra)
                self.assertEqual(status, 302)
                self.assertTrue(answer['location'].startswith('https://%s/auth/login?next=' % DOMAIN))

    def test_the_hub_is_a_page_that_redirects_nowhere(self):
        host, owner = 'hub.' + DOMAIN, self.person(BOB, 'user')
        with open(os.path.join(self.access, 'apps.json'), 'w') as handle:
            json.dump({'version': 1, 'apps': {'alice': ['hermes'], 'bob': ['files']}}, handle)
        self.addCleanup(os.remove, os.path.join(self.access, 'apps.json'))
        for path in ('/', '/nothing', '/hub', '/auth/logout'):
            with self.subTest(path=path):
                status, answer, body = self.ask(host, owner, path=path, headers=OPENING)
                self.assertEqual(status, 200)
                self.assertNotIn('location', answer)
                self.assertIn(b'https://bob-files.' + DOMAIN.encode(), body)
                self.assertNotIn(b'alice', body)
                self.assertIn("default-src 'none'", answer['content-security-policy'])
                self.assertEqual(answer['cache-control'], 'no-store')
                status, answer, _ = self.ask(host, path=path, headers=OPENING)
                self.assertEqual(status, 302)
                self.assertTrue(answer['location'].startswith('https://%s/auth/login?next=' % DOMAIN))
        status, _, body = self.ask(host, owner, 'HEAD')
        self.assertEqual((status, body), (200, b''))
        os.remove(os.path.join(self.access, 'map.json'))
        status, answer, body = self.ask(host, owner, headers=OPENING)
        self.assertEqual((status, b'cannot read who may open' in body), (200, True))
        self.assertNotIn('location', answer)
        self.publish()

    def test_a_refused_persona_and_an_unknown_name_cannot_be_told_apart(self):
        older = {'Accept': 'text/html'}
        cases = [('GET', OPENING), ('GET', older), ('GET', {}), ('GET', SOCKET), ('HEAD', older),
                 ('POST', dict(OPENING, **{'Sec-Fetch-Site': 'same-origin'})), ('GET', dict(SOCKET, Accept='text/html'))]
        for cookie in (self.person(CAROL), self.person(CAROL, 'user')):
            for method, headers in cases:
                with self.subTest(method=method, headers=headers):
                    answers = [self.ask(host + '.' + DOMAIN, cookie, method, headers=headers)
                               for host in ('bob-hermes', 'bob-canvas', 'nobody-hermes', 'wiki')]
                    self.assertEqual(answers, answers[:1] * 4)
                    page = method == 'GET' and 'Upgrade' not in headers and headers
                    self.assertEqual(answers[0][0], 302 if page else 404)
                    if page:
                        self.assertEqual(answers[0][1]['location'], 'https://hub.%s/' % DOMAIN)
        self.assertEqual([hit for hit in Stub.seen if hit[0] == 'app'], [])

    def test_what_a_client_claims_reaches_nothing(self):
        cookie, bob = self.person(CAROL), self.person(BOB)
        forged = {'X-Haven-Identity': 'forged', 'X-Haven-Grant': '1', 'X-Haven-Upstream': '127.0.0.1:1',
                  'X-Forwarded-Host': 'alice-hermes.' + DOMAIN}
        self.assertEqual(self.ask('bob-hermes.' + DOMAIN, cookie, headers=forged)[0], 404)
        admin = self.handler.admin.issue(cookie.partition('=')[2], int(time.time()) + 60)
        both = cookie + '; __Host-haven_admin=' + admin
        for host, who, path in (('bob-hermes.' + DOMAIN, bob, '/x'), (DOMAIN, cookie, '/'), (DOMAIN, cookie, '/ollama/x'),
                                (DOMAIN, cookie, '/health'), ('status.' + DOMAIN, cookie, '/status/api'),
                                ('admin.' + DOMAIN, both, '/x')):
            with self.subTest(host=host, path=path):
                Stub.seen.clear()
                status, _, body = self.ask(host, who, path=path, headers=forged)
                self.assertEqual(status, 200)
                got = {name.lower(): value for name, value in json.loads(body)['headers'].items()}
                self.assertNotIn('x-haven-grant', got)
                if host.startswith('admin.'):
                    self.assertEqual(haven_statement.verify(got['x-haven-identity'], 'haven-console', self.key.public),
                                     (CAROL, 'admin'))
                else:
                    self.assertNotIn('x-haven-identity', got)

    def test_what_a_grant_opened_is_closed_within_its_limit_and_the_owners_is_not(self):
        admin, owner = self.person(CAROL), self.person(BOB)
        streams = [('/stream', None), ('/stream-idle', None), ('/socket', SOCKET), ('/socket-idle', SOCKET)]
        self.publish(grant={'bob': int(time.time()) + 600})
        for path, headers in streams:
            with self.subTest(path=path, who='admin'):
                self.assertLess(self.lasts(admin, path, headers), LIMIT + 1.5)
            with self.subTest(path=path, who='owner'):
                self.assertGreaterEqual(self.lasts(owner, path, headers), LIMIT * 2 - 0.5)
        # A stream asked for as if it were a socket: the app answers it without switching, so it
        # would have no limit. The admin gets the status only; the owner gets the stream.
        for name, headers in (('no Connection', {'Upgrade': 'websocket'}), ('another protocol', {
                'Connection': 'Upgrade', 'Upgrade': 'h2c'}), ('a socket', SOCKET)):
            with self.subTest(disguise=name):
                headers = dict(headers, **{'Sec-Fetch-Site': 'same-origin'})
                status, _, body = self.ask('bob-hermes.' + DOMAIN, admin, path='/stream', headers=headers)
                self.assertEqual((status, body), (200, b''))
                self.assertGreaterEqual(self.lasts(owner, '/stream', headers, b' 200 '), LIMIT * 2 - 0.5)
        # Ended: the next request is refused, so nothing can be opened again.
        self.publish()
        self.assertEqual(self.ask('bob-hermes.' + DOMAIN, admin)[0], 404)

    def test_the_hop_keeps_the_request_and_dead_apps(self):
        admin, owner = self.person(CAROL), self.person(BOB)
        self.publish(grant={'bob': int(time.time()) + 600})
        host = 'bob-hermes.' + DOMAIN
        for cookie in (admin, owner):
            status, _, body = self.ask(host, cookie + '; kept=1', path='/a?b=c')
            got = {name.lower(): value for name, value in json.loads(body)['headers'].items()}
            self.assertEqual((status, got['host']), (200, host))
            self.assertIn('kept=1', got['cookie'])
            self.assertNotIn('haven_auth', got['cookie'])
            self.assertNotIn('x-haven-upstream', got)
            status, answer, _ = self.ask('bob-canvas.' + DOMAIN, cookie, headers=OPENING)
            self.assertEqual((status, answer['location']), (302, 'https://hub.%s/' % DOMAIN))

    def test_the_file_browser_gets_the_statement_and_nothing_else_that_signs_in(self):
        admin, owner = self.person(CAROL), self.person(BOB)
        self.publish(grant={'bob': int(time.time()) + 600})
        host = 'bob-files.' + DOMAIN
        for cookie, who in ((owner, BOB), (admin, CAROL)):
            status, answer, body = self.ask(
                host, cookie + '; kept=1', path='/a?jwt=stolen&b=c&auth=stolen',
                headers={'Authorization': 'Bearer stolen', 'X-Haven-Files': 'forged'})
            got = {name.lower(): value for name, value in json.loads(body)['headers'].items()}
            self.assertEqual(status, 200)
            self.assertEqual(self.files_key.claims(got['x-haven-files'])['sub'], who)
            for name in ('cookie', 'authorization', 'x-haven-grant', 'x-haven-upstream'):
                self.assertNotIn(name, got)
            self.assertNotIn('set-cookie', answer)
            self.assertEqual(Stub.seen[-1][1], '/a?b=c')

    def test_no_other_service_is_sent_a_file_browser_statement(self):
        admin = self.person(CAROL)
        session = self.handler.admin.issue(admin.partition('=')[2], int(time.time()) + 60)
        for host, who, path in (('bob-hermes.' + DOMAIN, self.person(BOB), '/x'), (DOMAIN, admin, '/'),
                                (DOMAIN, admin, '/ollama/x'), ('status.' + DOMAIN, admin, '/status/api'),
                                ('admin.' + DOMAIN, admin + '; __Host-haven_admin=' + session, '/x')):
            with self.subTest(host=host, path=path):
                status, _, body = self.ask(host, who, path=path, headers={'X-Haven-Files': 'forged'})
                self.assertEqual(status, 200)
                got = {name.lower() for name in json.loads(body)['headers']}
                self.assertNotIn('x-haven-files', got)

    def test_old_share_links_open_nothing(self):
        owner, host = self.person(BOB), 'bob-files.' + DOMAIN
        for path in ('/public/share', '/public/share/abc/x', '/Public/Share/abc', '/public/share%2Fabc',
                     '/public/api/resources?hash=abc', '/public/api/share/info?hash=abc',
                     '/public/api/resources/download?path=/&hash=abc', '/x/../public/share/abc'):
            with self.subTest(path=path):
                Stub.seen.clear()
                self.assertEqual(self.ask(host, owner, path=path)[0], 403)
                self.assertEqual(Stub.seen, [])
        # What the file browser's own pages use.
        for path in ('/public/static/x.js', '/public/api/users?username=self',
                     '/public/api/settings/user-defaults', '/api/resources?hash=abc'):
            with self.subTest(path=path):
                self.assertEqual(self.ask(host, owner, path=path)[0], 200)

    def test_the_event_stream_has_a_limit_even_for_the_owner(self):
        link = self.connect('bob-files.' + DOMAIN, self.person(BOB), path='/api/events')
        self.addCleanup(link.close)
        started = time.monotonic()
        reply = link.getresponse()
        self.assertEqual(reply.status, 200)
        try:
            reply.read()
        except (http.client.HTTPException, OSError):
            pass
        self.assertLess(time.monotonic() - started, LIMIT + 1.5)

    def test_a_move_and_a_lost_map_apply_to_the_next_request(self):
        cookie, host = self.person(BOB), 'bob-hermes.' + DOMAIN
        self.assertEqual(self.ask(host, cookie)[0], 200)
        self.publish(owners={'alice': ALICE, 'bob': ALICE})
        self.assertEqual(self.ask(host, cookie)[0], 404)
        self.publish()
        os.remove(os.path.join(self.access, 'map.json'))
        self.assertEqual(self.ask(host, cookie)[0], 404)


@unittest.skipUnless(shutil.which('docker') or os.environ.get('REQUIRE_CADDY') == '1', 'needs docker')
class RealFileBrowser(Running):
    """#695: bob's file browser is the pinned image with the reviewed configuration."""

    @classmethod
    def files_port(cls, ports):
        with open(APP + '/persona-apps/files/compose.yml') as handle:
            image = re.search(r'image: (\S+@sha256:[0-9a-f]{64})', handle.read()).group(1)
        with open(cls.files_key.public) as handle:
            public = handle.read().rstrip('\n')                 # as the launcher's $(cat) does
        environment = {'FILEBROWSER_CONFIG': '/etc/haven-filebrowser.yaml', 'HAVEN_PERSONA': 'bob',
                       'HAVEN_FILES_KEY': public}
        assert set(environment) == set(compose_environment('persona-apps/files/compose.yml', 'files'))

        # The database is made as the launcher makes it before the app starts.
        uid, gid = os.getuid() or 1000, os.getgid() or 1000
        data = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, data, True)
        state = os.path.join(data, 'bob_data')
        for path in (data, state, state + '/projects', state + '/files'):
            if path != data:
                os.mkdir(path)
            if os.getuid() == 0:
                os.chown(path, uid, gid)
        with open(data + '/.persona-identities', 'w') as handle:
            handle.write('bob:%d:%d\n' % (uid, gid))
        account = load('persona_files_account', 'scripts/persona-files-account.py')
        assert account.handle(data, 'bob', state, True, always=True)

        port, name = free_port(), 'haven-files-test-%d-%s' % (os.getpid(), cls.__name__.lower())
        cls.addClassCleanup(subprocess.run, ['docker', 'rm', '-f', name], capture_output=True, check=False)
        command = ['docker', 'run', '-d', '--name', name, '--user', '%d:%d' % (uid, gid), '--cap-drop', 'ALL',
                   '-p', '127.0.0.1:%d:8080' % port]
        for source, target in ((state + '/projects', '/folder'), (state + '/files', '/home/filebrowser/data'),
                               (APP + '/persona-apps/files/filebrowser.yaml', '/etc/haven-filebrowser.yaml:ro,z')):
            command += ['-v', source + ':' + target]
        for key, value in environment.items():
            command += ['-e', key + '=' + value]
        subprocess.run(command + [image], check=True, capture_output=True, timeout=600)
        cls.direct = port
        return port

    def direct_status(self, headers):
        link = http.client.HTTPConnection('127.0.0.1', self.direct, timeout=LIMIT * 6)
        self.addCleanup(link.close)
        link.request('GET', '/api/users?username=self', headers=headers)
        return link.getresponse().status

    def test_the_haven_sign_in_opens_the_files_and_nothing_else_does(self):
        host, owner = 'bob-files.' + DOMAIN, self.person(BOB, 'user')
        for _ in range(120):
            if self.ask(host, owner, path='/health')[0] == 200:
                break
            time.sleep(0.5)
        status, _, body = self.ask(host, owner, path='/api/users?username=self')
        self.assertEqual(status, 200)
        user = json.loads(body)
        self.assertEqual(user['username'], BOB)
        self.assertFalse(user['permissions']['admin'] or user['permissions']['share'] or user['permissions']['api'])
        files = '/api/resources?source=%s&path=' % urllib.parse.quote(user['scopes'][0]['name'])
        same = {'Sec-Fetch-Site': 'same-origin', 'Content-Length': '0'}
        self.assertEqual(self.ask(host, owner, 'POST', files + '/made-up.txt', same)[0], 200)
        self.assertIn(b'made-up.txt', self.ask(host, owner, path=files + '/')[2])
        self.assertEqual(self.ask(host, owner, 'DELETE', files + '/made-up.txt', same)[0], 200)
        self.assertEqual(self.ask(host, self.person(CAROL, 'user'), path='/api/users?username=self')[0], 404)
        self.assertEqual(self.direct_status({}), 401)
        self.assertEqual(self.direct_status({'X-Password': 'admin'}), 401)


@unittest.skipUnless(REAL_KEYS or os.environ.get('REQUIRE_CADDY') == '1', 'needs cryptography')
class RealService(RealFileBrowser):
    """#695: the auth service as the deploy starts it: its own process, laid out as in its image,
    with the environment of the compose file and nothing attached or replaced by the test.
    The sign-in is the password login, which needs no Kanidm."""

    @classmethod
    def start_auth(cls, signin):
        image = os.path.join(cls.work, 'image')                 # auth/Dockerfile and the log.py mount
        os.mkdir(image)
        shutil.copy(APP + '/auth/app.py', image + '/app.py')
        shutil.copy(APP + '/kanidm/log.py', image + '/haven_log.py')
        given = base_env()
        environment = {}
        for name, written in compose_environment('docker-compose.yml.tmpl', 'auth').items():
            default = re.fullmatch(r'\$\{%s:-(.*)\}' % name, written).group(1)
            environment[name] = given.get(name, default)
        port = free_port()
        environment.update(PATH=os.environ['PATH'], PYTHONUNBUFFERED='1', HOST='127.0.0.1', PORT=str(port),
                           HAVEN_AUTH_SIGNIN_DIR=signin, HAVEN_AUTH_ACCESS_DIR=cls.access,   # the volumes
                           HAVEN_AUTH_EVENTS_DIR=cls.work + '/events', HAVEN_AUTH_STATEMENT_DIR=cls.statement)
        cls.service_log = cls.work + '/auth.log'
        with open(cls.service_log, 'w') as log:
            process = subprocess.Popen([sys.executable, image + '/app.py'], env=environment, cwd=image,
                                       stdout=log, stderr=log)
        cls.addClassCleanup(process.wait, timeout=30)
        cls.addClassCleanup(process.terminate)
        for _ in range(240):
            with socket.socket() as probe:
                if not probe.connect_ex(('127.0.0.1', port)):
                    break
            time.sleep(0.25)
        cls.files_key = SimpleNamespace(public=os.path.join(cls.statement, 'files.pub'))
        return port

    def test_the_haven_sign_in_opens_the_files_and_nothing_else_does(self):
        self.publish({'alice': ALICE, 'bob': ALICE})
        form = urllib.parse.urlencode({'username': USER, 'password': PASSWORD})
        status, headers, _ = self.ask(DOMAIN, None, 'POST', '/auth/login',
                                      {'Content-Type': 'application/x-www-form-urlencoded'}, form)
        self.assertEqual(status, 302)
        cookie = headers['set-cookie'].split(';')[0]
        host = 'bob-files.' + DOMAIN
        for _ in range(120):
            if self.ask(host, cookie, path='/health')[0] == 200:
                break
            time.sleep(0.5)
        status, _, page = self.ask(host, cookie, path='/', headers=OPENING)
        self.assertEqual(status, 200)
        self.assertIn(b'<html', page.lower())
        status, _, body = self.ask(host, cookie, path='/api/users?username=self')
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body)['username'], 'haven-owner')
        self.assertEqual(self.direct_status({}), 401)
        with open(self.service_log) as handle:
            self.assertNotIn('Traceback', handle.read())


if __name__ == '__main__':
    if not find_caddy():
        if os.environ.get('REQUIRE_CADDY') == '1':
            sys.exit('no caddy or docker, but REQUIRE_CADDY=1')
        print('[SKIP] no caddy or docker: the access tests need a real Caddy')
        sys.exit(0)
    unittest.main(verbosity=1)
