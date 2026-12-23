#!/usr/bin/env python3
"""Offline tests for scripts/persona-import-hermes-profile.sh (#563, ADR-0003).

A synthetic multi-profile hermes_data is built in a scratch directory. The real
wrapper and worker run against it. Only persona-hermes.sh, provision-persona.sh
and persona-keys.py are stubs: no Docker, host path, network, R2 or backup is
touched. Run as a normal user (file ownership is then recorded, not changed) or
as root in CI (ownership is changed and read back). Every secret in the fixture
is a SENTINEL string, so a leak into any output or into another profile's copy
is a plain substring search. They are canary strings, not credentials.
"""
import hashlib
import json
import os
import pathlib
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = pathlib.Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
IS_ROOT = os.geteuid() == 0
# CI runs the ownership checks as root with the real offset. A user-namespace run
# can set a smaller one: only 0 or 65536 and up are valid values for the product.
BASE = int(os.environ.get('HAVEN_IMPORT_TEST_BASE', '165536'))
UID = GID = 777
MAPPED = (UID + BASE, GID + BASE)
SOURCE_OWNER = (10001, 10001)

CANARIES = {
    'tg_value': 'SENTINEL-PROFILE-TELEGRAM-TOKEN-9f31',
    'own_provider_value': 'SENTINEL-PROFILE-AUTH-TOKEN-4c82',
    'root_anthropic_value': 'SENTINEL-ROOT-ANTHROPIC-TOKEN-71ab',
    'root_openai_value': 'SENTINEL-ROOT-OPENAI-TOKEN-0d44',
    'root_dotenv_value': 'SENTINEL-ROOT-ENV-KEY-b6e1',
    'stack_value': 'SENTINEL-STACK-OPENROUTER-KEY-2a90',
    'other_profile_value': 'SENTINEL-OTHER-PROFILE-KEY-55c3',
    'webui_login_value': 'SENTINEL-WEBUI-PASSWORD-HASH-e8f7',
    'default_profile_value': 'SENTINEL-DEFAULT-PROFILE-KEY-13d9',
    'prompt': 'SENTINEL-PROMPT-TEXT-a7c0',
    'chat': 'SENTINEL-CHAT-TEXT-c19e',
    'other_chat_value': 'SENTINEL-OTHER-CHAT-TEXT-3b77',
    'untagged_chat_value': 'SENTINEL-UNTAGGED-CHAT-TEXT-8d12',
    'other_job_value': 'SENTINEL-OTHER-JOB-PROMPT-f640',
    'destination_value': 'SENTINEL-CHAT-DESTINATION-5e5e',
}
# Substrings that may never reach any output or log. Job and credential NAMES are
# allowed; values, prompts, chat text and destinations are not.
NEVER_PRINTED = [v for v in CANARIES.values()]
# Substrings that must never reach the persona at all.
NEVER_COPIED = [CANARIES[k] for k in ('other_profile_value', 'webui_login_value', 'default_profile_value', 'other_chat_value',
                                     'untagged_chat_value', 'other_job_value')]


def sha(path):
    return hashlib.sha256(pathlib.Path(path).read_bytes()).hexdigest()


def tree_state(root):
    """Everything about a tree that a read-only run must leave alone."""
    state = {}
    for path in sorted(pathlib.Path(root).rglob('*')):
        st = path.lstat()
        key = str(path.relative_to(root))
        digest = '' if path.is_symlink() or path.is_dir() or not path.is_file() else sha(path)
        state[key] = (st.st_mode, st.st_uid, st.st_size, st.st_mtime_ns, digest)
    return state


def job(name, schedule='0 7 * * *', enabled=True, state='scheduled', deliver='telegram',
        no_agent=False, script=None, prompt=None, provider=None, **extra):
    record = {
        'id': hashlib.sha256(name.encode()).hexdigest()[:12],
        'name': name,
        'prompt': prompt if prompt is not None else f'{CANARIES["prompt"]} for {name}',
        'schedule': {'kind': 'cron', 'expr': schedule, 'display': schedule},
        'schedule_display': schedule,
        'enabled': enabled,
        'state': state,
        'paused_at': None if enabled else '2026-12-01T00:00:00+00:00',
        'paused_reason': None if enabled else 'by the owner',
        'created_at': '2026-11-01T00:00:00+00:00',
        'next_run_at': '2026-12-23T07:00:00+00:00',
        'last_run_at': '2026-12-22T07:00:00+00:00',
        'deliver': f'{deliver}:{CANARIES["destination_value"]}' if deliver == 'telegram' else deliver,
        'origin': None,
        'no_agent': no_agent,
        'script': script,
        'provider': provider,
        'repeat': {'times': None, 'completed': 4},
    }
    record.update(extra)
    return record


def runnable(record):
    return bool(record.get('enabled', True)) and not (
        str(record.get('state') or '').strip() == 'paused' or bool(record.get('paused_at')))


def live_ids(jobs_file, parked_file):
    """Job ids a gateway would fire: runnable in a profile that is not parked."""
    jobs_file, parked_file = pathlib.Path(jobs_file), pathlib.Path(parked_file)
    if not jobs_file.exists() or parked_file.exists():
        return set()
    doc = json.loads(jobs_file.read_text())
    return {j['id'] for j in doc['jobs'] if runnable(j)}


class Fixture:
    """One scratch host: data dir, shared hermes_data, an empty persona, stubs."""

    def __init__(self, provider='anthropic', root_auth=True, root_env=False, stack_env=False,
                 profile_env_extra='', profile_provider_cred=False, delivery='telegram'):
        self.scratch = pathlib.Path(tempfile.mkdtemp(prefix='haven-import-test.'))
        os.chmod(self.scratch, 0o755)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
        self.data = self.scratch / 'data'
        self.tree = self.scratch / 'tree'
        self.control = self.scratch / 'control'
        self.outputs = []
        self.provider = provider
        self.delivery = delivery
        for directory in (self.data, self.tree / 'scripts', self.control, self.scratch / 'personas'):
            directory.mkdir(parents=True)
            os.chmod(directory, 0o755)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
        shutil.copytree(SCRIPTS / 'lib', self.tree / 'scripts' / 'lib')
        for name in ('persona-import-hermes-profile.sh', 'persona-import-hermes-profile.py'):
            shutil.copy(SCRIPTS / name, self.tree / 'scripts' / name)
        self._stubs()
        self.hermes = self.data / 'hermes_data'
        self.profile = self.hermes / 'profiles' / 'ciso'
        self.persona_data = self.data / 'ciso_data'
        self.persona = self.persona_data / 'persona'
        self.imported = self.persona / 'profiles' / 'ciso'
        self._source(provider, root_auth, root_env, stack_env, profile_env_extra, profile_provider_cred, delivery)
        self.persona_data.mkdir()
        os.chmod(self.persona_data, 0o700)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
        self.persona.mkdir()
        (self.persona_data / 'projects').mkdir()
        (self.persona / 'config.yaml').write_text('# fresh persona\n')
        if IS_ROOT:
            os.chown(self.persona, *MAPPED)
        (self.scratch / 'personas' / 'ciso.env').write_text(
            'PERSONA_ID=ciso\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n')
        (self.scratch / 'layout.env').write_text(f'HAVEN_DATA_DIR={self.data}\n')
        self.owner_log = self.scratch / 'owners.log'
        self.owner_log.write_text('')
        self.source_jobs_before = json.loads((self.profile / 'cron' / 'jobs.json').read_text())

    # -- stubs --------------------------------------------------------------
    def _stubs(self):
        scripts = self.tree / 'scripts'
        (scripts / 'provision-persona.sh').write_text(
            '#!/usr/bin/env bash\ncat >/dev/null\n'
            f'printf "persona=ciso uid={UID} gid={GID} apps=hermes internet=true data_dir=%s\\n" "{self.data}"\n')
        (scripts / 'persona-keys.py').write_text(
            'import pathlib, sys\n'
            f'state = pathlib.Path("{self.control}/keys").read_text().strip() if pathlib.Path("{self.control}/keys").exists() else "encrypted"\n'
            'print(state)\nsys.exit(3 if state == "locked" else 0)\n')
        (scripts / 'persona-hermes.sh').write_text(
            '#!/usr/bin/env bash\ncat >/dev/null\n'
            f'sha=$(sha256sum "{self.data}/hermes_data/profiles/ciso/cron/jobs.json" | cut -c1-16)\n'
            f'printf "%s source_jobs=%s\\n" "$1" "$sha" >> "{self.control}/calls.log"\n'
            f'if [[ -e "{self.control}/up-fails" && "$1" == up ]]; then exit 1; fi\n')
        for stub in ('provision-persona.sh', 'persona-hermes.sh'):
            os.chmod(scripts / stub, 0o755)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions

    # -- the synthetic host -----------------------------------------------------
    def _write(self, path, content, mode=0o600):
        path = pathlib.Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content) if isinstance(content, str) else path.write_bytes(content)
        os.chmod(path, mode)

    def _db(self, path, sessions, text):
        path = pathlib.Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE sessions (id TEXT, title TEXT)')
        conn.execute('CREATE TABLE messages (sid TEXT, body TEXT)')
        for n in range(sessions):
            conn.execute('INSERT INTO sessions VALUES (?, ?)', (f's{n}', f'chat {n}'))
            conn.execute('INSERT INTO messages VALUES (?, ?)', (f's{n}', text))
        conn.commit()
        conn.close()
        for suffix in ('-wal', '-shm'):
            pathlib.Path(str(path) + suffix).unlink(missing_ok=True)

    def _source(self, provider, root_auth, root_env, stack_env, extra_env, own_cred, delivery):
        h, p = self.hermes, self.profile
        jobs = [
            job('Daily security digest', deliver=delivery, no_agent=False),
            job('Weekly advisories', '0 8 * * 1', deliver=delivery, script='advisories.sh', no_agent=True),
            job('Paused experiment', '0 9 * * *', enabled=False, state='paused', deliver='local'),
        ]
        self._write(p / 'cron' / 'jobs.json', json.dumps({'jobs': jobs, 'updated_at': '2026-12-22T00:00:00+00:00'}, indent=2))
        self._write(p / 'cron' / 'output' / jobs[0]['id'] / '2026-12-22.md', f'{CANARIES["chat"]} digest output\n')
        config = f'model:\n  provider: {provider}\n  default: some-model\n' if provider else 'model:\n  default: some-model\n'
        self._write(p / 'config.yaml', config)
        env = f'TELEGRAM_BOT_TOKEN={CANARIES["tg_value"]}\nTELEGRAM_HOME_CHANNEL=123\n' + extra_env
        if own_cred:
            env += f'ANTHROPIC_API_KEY={CANARIES["own_provider_value"]}\n'
        self._write(p / '.env', env)
        self._write(p / 'auth.json', json.dumps({'version': 1, 'providers': {}}))
        self._write(p / 'SOUL.md', 'ciso soul\n')
        self._write(p / 'memories' / 'MEMORY.md', f'{CANARIES["chat"]} memory\n')
        self._write(p / 'sessions' / 'session_a.json', json.dumps({'messages': [CANARIES['chat']]}))
        self._write(p / 'sessions' / 'session_b.json', json.dumps({'messages': [CANARIES['chat']]}))
        self._write(p / 'scripts' / 'advisories.sh', '#!/bin/sh\necho advisories\n', 0o755)
        self._write(p / 'skills' / 'triage' / 'SKILL.md', 'skill\n')
        self._db(p / 'state.db', 3, CANARIES['chat'])
        self._db(p / 'cron' / 'extra.db', 1, 'x')
        # Runtime state, caches, logs and links that must not travel.
        for junk in ('gateway.pid', 'gateway.lock', 'gateway_state.json', 'auth.lock', 'cron/ticker_heartbeat',
                     'cache/blob', 'logs/agent.log', 'cron/.jobs.lock.bak.tmp'):
            self._write(p / junk, 'runtime\n')
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(p / 'gateway.sock'))
        listener.close()
        (p / 'evil-link').symlink_to(h / 'profiles' / 'other' / '.env')
        # Other profiles, the root profile and the WebUI.
        self._write(h / 'profiles' / 'other' / '.env', f'OTHER_KEY={CANARIES["other_profile_value"]}\n')
        self._write(h / 'profiles' / 'other' / 'cron' / 'jobs.json',
                    json.dumps({'jobs': [job('Other job', prompt=CANARIES['other_job_value'])]}))
        self._db(h / 'profiles' / 'other' / 'state.db', 2, CANARIES['other_chat_value'])
        self._write(h / 'config.yaml', 'model:\n  default: root\n')
        self._write(h / '.env', f'DEFAULT_KEY={CANARIES["default_profile_value"]}\n'
                    + (f'TELEGRAM_FALLBACK_KEY=1\nANTHROPIC_API_KEY={CANARIES["root_dotenv_value"]}\n' if root_env else ''))
        if root_auth:
            self._write(h / 'auth.json', json.dumps({'version': 1, 'providers': {
                'anthropic': {'value': CANARIES['root_anthropic_value']},
                'openai': {'value': CANARIES['root_openai_value']}}}))
        self._db(h / 'state.db', 4, CANARIES['default_profile_value'])
        self._write(h / 'webui' / 'settings.json', json.dumps({'password_hash': CANARIES['webui_login_value']}))
        sessions = h / 'webui' / 'sessions'
        for sid, tag, text in (('w1', 'ciso', 'chat'), ('w2', 'ciso', 'chat'), ('w3', 'ciso', 'chat'),
                               ('w4', 'other', 'other_chat_value'), ('w5', 'other', 'other_chat_value'),
                               ('w6', None, 'untagged_chat_value')):
            body = {'session_id': sid, 'messages': [CANARIES[text]]}
            if tag:
                body['profile'] = tag
            self._write(sessions / f'{sid}.json', json.dumps(body))
        self._write(sessions / '_index.json', json.dumps([{'session_id': 'w4'}]))
        self.stack_env = self.scratch / 'stack.env'
        self._write(self.stack_env, f'POSTGRES_PASSWORD=never-read\nOPENROUTER_API_KEY={CANARIES["stack_value"]}\n'
                    if stack_env else 'POSTGRES_PASSWORD=never-read\n', 0o600)
        if IS_ROOT:
            for path in [h, *h.rglob('*')]:
                os.lchown(path, *SOURCE_OWNER)
            os.chown(self.stack_env, 0, 0)

    # -- running ---------------------------------------------------------------------
    def run(self, *args, fail_at=None, extra_env=None, expect=None):
        env = {
            'PATH': os.environ['PATH'], 'HOME': str(self.scratch),
            'HAVEN_PERSONA_IMPORT_TEST': '1',
            'HAVEN_PERSONA_IMPORT_OWNER_LOG': str(self.owner_log),
            'HAVEN_PERSONA_APPLY_LOCK': str(self.scratch / 'apply.lock'),
            'HAVEN_PERSONA_DECLARATIONS': str(self.scratch / 'personas'),
            'HAVEN_ENV_FILE': str(self.scratch / 'layout.env'),
            'HAVEN_STACK_ENV_FILE': str(self.stack_env),
            'HAVEN_USERNS_BASE': str(BASE),
        }
        if fail_at:
            env['HAVEN_PERSONA_IMPORT_FAIL_AT'] = fail_at
        env.update(extra_env or {})
        cmd = ['bash', str(self.tree / 'scripts' / 'persona-import-hermes-profile.sh'), *args]
        result = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=300)
        text = result.stdout + result.stderr
        self.outputs.append(text)
        if expect is not None:
            assert result.returncode == expect, f'exit {result.returncode}, wanted {expect}:\n{text}'
        return result

    def calls(self):
        path = self.control / 'calls.log'
        return [line.split()[0] for line in path.read_text().splitlines()] if path.exists() else []

    def source_live(self):
        return live_ids(self.profile / 'cron' / 'jobs.json', self.profile / 'gateway.parked')

    def persona_live(self):
        return live_ids(self.imported / 'cron' / 'jobs.json', self.imported / 'gateway.parked')

    def cleanup(self):
        shutil.rmtree(self.scratch, ignore_errors=True)


class ImportTests(unittest.TestCase):
    def setUp(self):
        self.fx = None

    def tearDown(self):
        if self.fx:
            joined = '\n'.join(self.fx.outputs)
            for secret in NEVER_PRINTED:
                self.assertNotIn(secret, joined, 'a secret reached the output or logs')
            self.fx.cleanup()

    def fixture(self, **kwargs):
        self.fx = Fixture(**kwargs)
        return self.fx

    def assert_one_live_copy(self, fx):
        both = fx.source_live() & fx.persona_live()
        self.assertEqual(both, set(), 'a job is live in both places')

    def all_persona_bytes(self, fx):
        out = b''
        for path in fx.persona.rglob('*'):
            if path.is_file() and not path.is_symlink():
                out += path.read_bytes()
        return out

    # --- check -----------------------------------------------------------------------
    def test_check_is_default_read_only_and_names_only(self):
        fx = self.fixture()
        before = {name: tree_state(fx.data / name) for name in ('hermes_data', 'ciso_data')}
        result = fx.run('ciso', 'ciso', expect=0)
        explicit = fx.run('--check', 'ciso', 'ciso', expect=0)
        self.assertEqual(result.stdout, explicit.stdout)
        after = {name: tree_state(fx.data / name) for name in ('hermes_data', 'ciso_data')}
        self.assertEqual(before, after, 'check changed the data')
        out = result.stdout
        for expected in ('Daily security digest', 'Weekly advisories', 'Paused experiment',
                         'TELEGRAM_BOT_TOKEN', 'root auth.json', 'anthropic',
                         'WebUI chats tagged ciso (will copy): 3',
                         'tagged another profile (not copied): 2', 'no profile tag (not copied): 1',
                         'state.db sessions: 3', 'result: READY'):
            self.assertIn(expected, out)
        self.assertNotIn('openai', out)
        self.assertEqual(fx.calls(), [], 'check must not stop or start the persona')

    def test_check_flags_what_a_persona_does_not_have(self):
        fx = self.fixture()
        jobs_path = fx.profile / 'cron' / 'jobs.json'
        doc = json.loads(jobs_path.read_text())
        doc['jobs'][0]['workdir'] = '/agent-repos/haven'
        doc['jobs'][1]['base_url'] = 'http://ollama:11434/v1'
        doc['jobs'][2]['prompt'] = 'fetch https://host.tail1234.ts.net/x and ' + '.'.join(('100', '100', '1', '5'))
        jobs_path.write_text(json.dumps(doc))
        (fx.profile / 'scripts' / 'advisories.sh').write_text('curl http://open-webui:8080/\n' + '.'.join(('10', '1', '2', '3')) + '\n')
        result = fx.run('ciso', 'ciso', expect=0)
        for expected in ('/agent-repos mount', 'shared stack network host', 'tailnet name',
                         'tailnet address', 'private network address', 'scripts/advisories.sh'):
            self.assertIn(expected, result.stdout)
        refused = fx.run('--apply', 'ciso', 'ciso', expect=2)
        self.assertIn('--accept-warnings', refused.stdout)
        self.assertEqual(fx.calls(), [])
        self.assertFalse((fx.profile / 'gateway.parked').exists())

    # --- apply -------------------------------------------------------------------------
    def test_apply_selects_only_the_profile_and_ends_with_one_live_copy(self):
        fx = self.fixture()
        originals = {j['id'] for j in fx.source_jobs_before['jobs'] if runnable(j)}
        self.assertEqual(len(originals), 2)
        self.assertEqual(fx.source_live(), originals)
        source_hash = sha(fx.profile / 'cron' / 'jobs.json')[:16]
        fx.run('--apply', 'ciso', 'ciso', expect=0)
        # Order: stop, then (after the copy) start. Nothing was changed before the stop.
        self.assertEqual(fx.calls(), ['down', 'up'])
        down_line = (fx.control / 'calls.log').read_text().splitlines()[0]
        self.assertIn(f'source_jobs={source_hash}', down_line, 'the source was changed before the persona stopped')
        # One live copy: the persona has every original job running, the source none.
        self.assertEqual(fx.source_live(), set())
        self.assertEqual(fx.persona_live(), originals)
        self.assertTrue((fx.profile / 'gateway.parked').exists())
        self.assertFalse((fx.imported / 'gateway.parked').exists())
        # The persona's jobs match the originals; the source differs only by the pause.
        persona_jobs = json.loads((fx.imported / 'cron' / 'jobs.json').read_text())['jobs']
        self.assertEqual(persona_jobs, fx.source_jobs_before['jobs'])
        source_jobs = json.loads((fx.profile / 'cron' / 'jobs.json').read_text())['jobs']
        for before, after in zip(fx.source_jobs_before['jobs'], source_jobs):
            if runnable(before):
                self.assertEqual((after['enabled'], after['state']), (False, 'paused'))
                self.assertEqual(after['haven_import']['prior']['state'], 'scheduled')
            else:
                self.assertEqual(before, after)
        # Selected data arrived; runtime state, caches, logs and links did not.
        for rel in ('config.yaml', '.env', 'auth.json', 'SOUL.md', 'memories/MEMORY.md', 'sessions/session_a.json',
                    'scripts/advisories.sh', 'skills/triage/SKILL.md', 'cron/output'):
            self.assertTrue((fx.imported / rel).exists(), rel)
        for rel in ('gateway.pid', 'gateway.lock', 'gateway.sock', 'gateway_state.json', 'auth.lock', 'evil-link',
                    'cron/ticker_heartbeat', 'cache', 'logs'):
            self.assertFalse(os.path.lexists(fx.imported / rel), rel)
        self.assertTrue((fx.imported / 'scripts' / 'advisories.sh').stat().st_mode & 0o100, 'script lost its exec bit')
        # No other profile's data, no default-profile data and no WebUI login anywhere in the persona.
        everything = self.all_persona_bytes(fx)
        for secret in NEVER_COPIED:
            self.assertNotIn(secret.encode(), everything, secret)
        self.assertFalse((fx.persona / 'profiles' / 'other').exists())
        self.assertFalse((fx.persona / 'webui' / 'settings.json').exists())
        self.assertEqual(sorted(p.name for p in (fx.persona / 'webui' / 'sessions').iterdir()),
                         ['w1.json', 'w2.json', 'w3.json'])
        self.assertEqual((fx.persona / 'config.yaml').read_text(), '# fresh persona\n')
        # Databases are consistent copies, with no leftover journal or WAL.
        for sidecar in ('-wal', '-shm', '-journal'):
            self.assertFalse((fx.imported / ('state.db' + sidecar)).exists())
        for rel, sessions in (('state.db', 3), ('cron/extra.db', 1)):
            conn = sqlite3.connect(f'file:{fx.imported / rel}?immutable=1', uri=True)
            self.assertEqual(conn.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(conn.execute('SELECT count(*) FROM sessions').fetchone()[0], sessions)
            conn.close()
        # The source is unchanged apart from the pause and park marker.
        self.assertEqual((fx.profile / 'state.db').read_bytes()[:16], b'SQLite format 3\x00')
        self.assertTrue((fx.hermes / 'webui' / 'settings.json').exists())
        self.assertNotIn('.import', ' '.join(p.name for p in (fx.persona / 'profiles').iterdir()))
        self.assert_one_live_copy(fx)

    def test_ownership_and_private_modes(self):
        fx = self.fixture()
        fx.run('--apply', 'ciso', 'ciso', expect=0)
        for path in [fx.imported, *fx.imported.rglob('*'), *(fx.persona / 'webui').rglob('*')]:
            mode = path.lstat().st_mode & 0o777
            self.assertEqual(mode & 0o077, 0, f'{path.relative_to(fx.persona)} is not private ({mode:o})')
            self.assertFalse(path.is_symlink())
            if IS_ROOT:
                st = path.lstat()
                self.assertEqual((st.st_uid, st.st_gid), MAPPED, str(path.relative_to(fx.persona)))
        if not IS_ROOT:
            lines = [line.split('\t') for line in fx.owner_log.read_text().splitlines()]
            persona_lines = [entry for entry in lines if not entry[0].startswith('source:')]
            files = [p for p in fx.imported.rglob('*') if p.is_file()]
            self.assertGreaterEqual(len([e for e in persona_lines if e[0].startswith('profile:')]), len(files) - 2)
            # Every entry written for the persona carries the mapped IDs from HAVEN_USERNS_BASE
            # and a private mode. Entries for the source keep the source's own owner.
            for label, uid, gid, mode in persona_lines:
                self.assertEqual((uid, gid), (str(MAPPED[0]), str(MAPPED[1])), label)
                self.assertEqual(int(mode, 8) & 0o077, 0, label)
            for label, uid, gid, mode in lines:
                if label.startswith('source:'):
                    self.assertNotEqual(uid, str(MAPPED[0]), label)
        # No plaintext staging copy outside the persona directory.
        outside = [p for p in fx.scratch.rglob('*') if p.is_file() and CANARIES['tg_value'] in p.read_text(errors='ignore')
                   and fx.persona not in p.parents and fx.hermes not in p.parents and p != fx.stack_env]
        self.assertEqual(outside, [])

    # --- credentials -----------------------------------------------------------------------
    def test_root_auth_fallback_copies_only_the_provider_the_profile_uses(self):
        fx = self.fixture()
        fx.run('--apply', 'ciso', 'ciso', expect=0)
        auth = json.loads((fx.imported / 'auth.json').read_text())
        self.assertEqual(sorted(auth['providers']), ['anthropic'])
        self.assertEqual(auth['providers']['anthropic']['value'], CANARIES['root_anthropic_value'])
        self.assertNotIn(CANARIES['root_openai_value'].encode(), self.all_persona_bytes(fx))
        self.assertEqual((fx.imported / 'auth.json').stat().st_mode & 0o777, 0o600)

    def test_root_env_fallback_adds_one_name(self):
        fx = self.fixture(root_auth=False, root_env=True)
        out = fx.run('--check', 'ciso', 'ciso', expect=0).stdout
        self.assertIn('root .env ANTHROPIC_API_KEY', out)
        fx.run('--apply', 'ciso', 'ciso', expect=0)
        env = (fx.imported / '.env').read_text()
        self.assertIn(f'ANTHROPIC_API_KEY={CANARIES["root_dotenv_value"]}', env)
        self.assertNotIn('DEFAULT_KEY', env)
        self.assertNotIn(CANARIES['default_profile_value'], env)

    def test_stack_environment_key_is_copied_when_the_profile_uses_the_default_provider(self):
        fx = self.fixture(provider=None, root_auth=False, stack_env=True)
        out = fx.run('--check', 'ciso', 'ciso', expect=0).stdout
        self.assertIn('stack environment OPENROUTER_API_KEY', out)
        self.assertIn('assumed', out)
        fx.run('--apply', 'ciso', 'ciso', expect=0)
        env = (fx.imported / '.env').read_text()
        self.assertIn(f'OPENROUTER_API_KEY={CANARIES["stack_value"]}', env)
        self.assertNotIn('POSTGRES_PASSWORD', env + ''.join(p.read_text(errors='ignore') for p in fx.imported.rglob('*') if p.is_file()))

    def test_unresolved_credential_stops_by_name_and_changes_nothing(self):
        fx = self.fixture(root_auth=False)
        before = tree_state(fx.data)
        result = fx.run('--apply', 'ciso', 'ciso', expect=2)
        self.assertIn('ANTHROPIC_API_KEY', result.stdout)
        self.assertIn('BLOCKED', result.stdout)
        self.assertEqual(tree_state(fx.data), before)
        self.assertEqual(fx.calls(), [], 'the persona must not be stopped for a refused run')
        # The owner can accept a name explicitly; it is reported, never silent.
        done = fx.run('--apply', '--allow-unresolved', 'ANTHROPIC_API_KEY', 'ciso', 'ciso', expect=0)
        self.assertIn('accepted', done.stdout)

    def test_profile_own_credentials_need_nothing_from_the_root(self):
        fx = self.fixture(root_auth=False, profile_provider_cred=True)
        out = fx.run('--check', 'ciso', 'ciso', expect=0).stdout
        self.assertIn('profile .env ANTHROPIC_API_KEY', out)

    # --- delivery resolution ---------------------------------------------------------------
    def set_delivery(self, fx, **fields):
        """Give every source job local delivery, then set fields on the first job."""
        path = fx.profile / 'cron' / 'jobs.json'
        doc = json.loads(path.read_text())
        for record in doc['jobs']:
            record['deliver'] = 'local'
        doc['jobs'][0].update(fields)
        path.write_text(json.dumps(doc))

    def test_failure_deliver_origin_without_an_origin_object_needs_no_credential(self):
        fx = self.fixture()
        self.set_delivery(fx, failure_deliver='origin', origin=None)
        out = fx.run('--check', 'ciso', 'ciso', expect=0).stdout
        self.assertNotIn('ORIGIN_', out)
        self.assertIn('result: READY', out)
        for value in ('local', 'none', ''):  # a resolved local/none value needs no credential either
            self.set_delivery(fx, failure_deliver=value, origin={'platform': 'matrix'})
            self.assertNotIn('MATRIX_', fx.run('--check', 'ciso', 'ciso', expect=0).stdout)
        self.set_delivery(fx, failure_deliver='origin', origin=None)
        fx.run('--apply', 'ciso', 'ciso', expect=0)

    def test_failure_deliver_origin_resolves_to_the_origin_platform_and_copies_credentials(self):
        fx = self.fixture()
        with open(fx.hermes / '.env', 'a') as handle:
            handle.write(f'MATRIX_ACCESS_TOKEN={CANARIES["root_dotenv_value"]}\n')
        self.set_delivery(fx, failure_deliver='origin', origin={'platform': 'matrix', 'chat_id': 'room-1'})
        out = fx.run('--check', 'ciso', 'ciso', expect=0).stdout
        self.assertNotIn('ORIGIN_', out)
        self.assertIn('matrix', out)
        self.assertIn('root .env (fallback, will copy 1 names)', out)
        fx.run('--apply', 'ciso', 'ciso', expect=0)
        self.assertIn('MATRIX_ACCESS_TOKEN=', (fx.imported / '.env').read_text())

    def test_failure_deliver_origin_without_credentials_blocks_on_the_real_platform(self):
        fx = self.fixture()
        self.set_delivery(fx, failure_deliver='origin', origin={'platform': 'matrix', 'chat_id': 'room-1'})
        out = fx.run('--check', 'ciso', 'ciso', expect=2).stdout
        self.assertIn('MATRIX_*', out)
        self.assertNotIn('ORIGIN_', out)
        self.assertIn('job "Daily security digest" field failure_deliver', out)
        self.assertNotIn('room-1', out)
        self.assertEqual(fx.calls(), [])

    def test_webui_delivery_needs_no_credential_but_warns(self):
        for fields in ({'failure_deliver': 'origin', 'origin': {'platform': 'webui', 'chat_id': 'c-1'}},
                       {'deliver': 'webui'}, {'deliver': 'origin', 'origin': {'platform': 'webui', 'chat_id': 'c-1'}}):
            with self.subTest(fields=fields):
                fx = self.fixture()
                self.set_delivery(fx, **fields)
                field = 'failure_deliver' if 'failure_deliver' in fields else 'deliver'
                out = fx.run('--check', 'ciso', 'ciso', expect=0).stdout
                self.assertNotIn('WEBUI_', out)
                self.assertIn('delivery: webui -> no credential needed (Hermes has no webui delivery; '
                              "the job's output stays in its saved output)", out)
                self.assertIn(f'WARNING: job "Daily security digest" field {field}: webui delivery will fail on every run', out)
                self.assertNotIn('c-1', out)
                fx.run('--apply', 'ciso', 'ciso', expect=2)
                fx.run('--apply', '--accept-warnings', 'ciso', 'ciso', expect=0)
                self.assertNotIn('WEBUI_', (fx.imported / '.env').read_text())
                self.fx.cleanup()
                self.fx = None

    def test_real_external_platform_without_credentials_still_blocks_with_webui_present(self):
        fx = self.fixture()
        env_path = fx.profile / '.env'   # a profile with no telegram credentials
        env_path.write_text(''.join(line for line in env_path.read_text().splitlines(True)
                                    if not line.startswith('TELEGRAM_')))
        self.set_delivery(fx, deliver='telegram', failure_deliver='origin', origin={'platform': 'webui', 'chat_id': 'c-1'})
        out = fx.run('--check', 'ciso', 'ciso', expect=2).stdout
        self.assertIn('TELEGRAM_*', out)
        self.assertIn('job "Daily security digest" field deliver', out)
        self.assertNotIn('WEBUI_*', out)

    def test_unknown_or_malformed_delivery_stays_blocked_and_names_job_and_field(self):
        for fields, expected in (
                ({'failure_deliver': 'carrierpigeon:coop-7'}, 'CARRIERPIGEON_*'),
                ({'deliver': 'carrierpigeon:coop-7'}, 'CARRIERPIGEON_*'),
                ({'deliver': 'local,carrierpigeon'}, 'CARRIERPIGEON_*'),
                ({'failure_deliver': ['telegram']}, 'unrecognised delivery value'),
                ({'deliver': {'platform': 'telegram'}}, 'unrecognised delivery value'),
                ({'failure_deliver': '../etc'}, 'unrecognised delivery value')):
            with self.subTest(fields=fields):
                fx = self.fixture()
                self.set_delivery(fx, **fields)
                out = fx.run('--check', 'ciso', 'ciso', expect=2).stdout
                self.assertIn(expected, out)
                field = next(iter(fields))
                self.assertIn(f'job "Daily security digest" field {field}', out)
                self.assertNotIn('coop-7', out)
                self.assertIn('BLOCKED', out)
                self.fx.cleanup()
                self.fx = None

    # --- refusals ---------------------------------------------------------------------------
    def test_refuses_a_non_empty_persona(self):
        for label, prepare in (
            ('a chat', lambda fx: (fx.persona / 'webui' / 'sessions').mkdir(parents=True) or
             (fx.persona / 'webui' / 'sessions' / 'mine.json').write_text('{"profile": "x"}')),
            ('a job', lambda fx: (fx.persona / 'cron').mkdir() or
             (fx.persona / 'cron' / 'jobs.json').write_text(json.dumps({'jobs': [job('mine')]}))),
            ('a profile', lambda fx: (fx.persona / 'profiles' / 'ciso').mkdir(parents=True)),
            ('another profile', lambda fx: (fx.persona / 'profiles' / 'x').mkdir(parents=True)),
        ):
            with self.subTest(label):
                fx = self.fixture()
                prepare(fx)
                before = tree_state(fx.data)
                result = fx.run('--apply', 'ciso', 'ciso', expect=2)
                self.assertIn('BLOCKED', result.stdout)
                self.assertEqual(tree_state(fx.data), before)
                self.assertEqual(fx.calls(), [])
                self.assertFalse((fx.profile / 'gateway.parked').exists())
                fx.cleanup()
                self.fx = None

    def test_refuses_a_locked_or_unencrypted_persona_and_bad_names(self):
        fx = self.fixture()
        for state in ('locked', 'unencrypted'):
            (fx.control / 'keys').write_text(state)
            fx.run('--apply', 'ciso', 'ciso', expect=1)
        self.assertEqual(fx.calls(), [])
        (fx.control / 'keys').write_text('encrypted')
        fx.run('--apply', 'ciso', 'default', expect=1)
        fx.run('--apply', 'ciso', '../x', expect=1)
        fx.run('--apply', 'ciso', 'missing', expect=2)
        self.assertFalse((fx.profile / 'gateway.parked').exists())

    def test_refuses_a_profile_parked_by_something_else(self):
        fx = self.fixture()
        (fx.profile / 'gateway.parked').write_text('by hand\n')
        result = fx.run('--apply', 'ciso', 'ciso', expect=2)
        self.assertIn('already parked', result.stdout)
        self.assertEqual(fx.calls(), [])

    # --- interruption and re-run --------------------------------------------------------------
    def test_interruption_at_every_step_never_leaves_two_live_copies_and_rerun_finishes(self):
        for step in ('after-pause', 'mid-copy', 'after-copy', 'after-rename', 'after-sessions', 'before-activate',
                     'after-activate'):
            with self.subTest(step):
                fx = self.fixture()
                originals = fx.source_live()
                crashed = fx.run('--apply', 'ciso', 'ciso', fail_at=step, expect=75)
                self.assertIn('stays stopped', crashed.stderr)
                self.assertEqual(fx.calls(), ['down'], 'the persona must stay stopped after a crash')
                # After the crash, and so after any reboot, at most one copy is live.
                self.assert_one_live_copy(fx)
                if step != 'after-activate':
                    self.assertEqual(fx.persona_live(), set())
                self.assertTrue(fx.source_live() == set() or step == 'none')
                self.assertTrue((fx.profile / 'gateway.parked').exists())
                # Re-run continues and ends in the same state as an uninterrupted run.
                fx.run('--apply', 'ciso', 'ciso', expect=0)
                self.assertEqual(fx.persona_live(), originals)
                self.assertEqual(fx.source_live(), set())
                self.assert_one_live_copy(fx)
                self.assertEqual(sorted(p.name for p in (fx.persona / 'webui' / 'sessions').iterdir()),
                                 ['w1.json', 'w2.json', 'w3.json'])
                self.assertFalse((fx.persona / 'profiles' / '.import-ciso').exists())
                persona_jobs = json.loads((fx.imported / 'cron' / 'jobs.json').read_text())['jobs']
                self.assertEqual(persona_jobs, fx.source_jobs_before['jobs'])
                # A third run changes nothing.
                state = tree_state(fx.persona)
                fx.run('--apply', 'ciso', 'ciso', expect=0)
                self.assertEqual(tree_state(fx.persona), state)
                fx.cleanup()
                self.fx = None

    def test_a_job_still_running_in_the_source_keeps_the_copy_inert(self):
        fx = self.fixture()
        path = fx.profile / 'cron' / 'jobs.json'
        doc = json.loads(path.read_text())
        doc['jobs'][0]['fire_claim'] = {'by': 'gateway-1'}
        path.write_text(json.dumps(doc))
        result = fx.run('--apply', '--accept-warnings', 'ciso', 'ciso', extra_env={'HAVEN_IMPORT_CLAIM_WAIT': '0'})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn('still running', result.stdout)
        self.assertEqual(fx.persona_live(), set())
        self.assertEqual(fx.source_live(), set())
        self.assertFalse((fx.persona / 'profiles' / 'ciso').exists())
        # Once the run ends, the same command finishes.
        doc = json.loads(path.read_text())
        for record in doc['jobs']:
            record.pop('fire_claim', None)
        path.write_text(json.dumps(doc))
        fx.run('--apply', 'ciso', 'ciso', expect=0)
        self.assert_one_live_copy(fx)
        self.assertEqual(len(fx.persona_live()), 2)

    def test_a_failed_start_leaves_the_import_done_and_reports_it(self):
        fx = self.fixture()
        (fx.control / 'up-fails').write_text('')
        result = fx.run('--apply', 'ciso', 'ciso', expect=1)
        self.assertIn('did not start', result.stderr)
        self.assertEqual(fx.persona_live(), {j['id'] for j in fx.source_jobs_before['jobs'] if runnable(j)})
        self.assertEqual(fx.source_live(), set())

    # --- rollback ---------------------------------------------------------------------------------
    def test_rollback_pauses_the_copy_then_resumes_the_original(self):
        fx = self.fixture()
        fx.run('--apply', 'ciso', 'ciso', expect=0)
        fx.run('--rollback', 'ciso', 'ciso', expect=0)
        self.assertEqual(fx.calls(), ['down', 'up', 'down'])
        self.assertEqual(fx.persona_live(), set())
        self.assertTrue((fx.imported / 'gateway.parked').exists())
        self.assertFalse((fx.profile / 'gateway.parked').exists())
        restored = json.loads((fx.profile / 'cron' / 'jobs.json').read_text())['jobs']
        self.assertEqual(restored, fx.source_jobs_before['jobs'])
        self.assertEqual(fx.source_live(), {j['id'] for j in fx.source_jobs_before['jobs'] if runnable(j)})
        self.assert_one_live_copy(fx)
        # The persona is not restarted, and an import over the rolled-back copy is refused.
        again = fx.run('--apply', 'ciso', 'ciso', expect=2)
        self.assertIn('rolled-back', again.stdout)
        self.assertEqual(fx.source_live(), {j['id'] for j in fx.source_jobs_before['jobs'] if runnable(j)})
        # Rolling back twice is harmless.
        fx.run('--rollback', 'ciso', 'ciso', expect=0)

    def test_rollback_after_an_interrupted_import(self):
        for step in ('after-pause', 'mid-copy', 'after-copy', 'before-activate'):
            with self.subTest(step):
                fx = self.fixture()
                fx.run('--apply', 'ciso', 'ciso', fail_at=step, expect=75)
                fx.run('--rollback', 'ciso', 'ciso', expect=0)
                self.assert_one_live_copy(fx)
                self.assertEqual(fx.persona_live(), set())
                self.assertFalse((fx.profile / 'gateway.parked').exists())
                self.assertEqual(json.loads((fx.profile / 'cron' / 'jobs.json').read_text())['jobs'],
                                 fx.source_jobs_before['jobs'])
                fx.cleanup()
                self.fx = None

    def test_a_job_the_owner_had_paused_stays_paused_everywhere(self):
        fx = self.fixture()
        fx.run('--apply', 'ciso', 'ciso', expect=0)
        for path in (fx.profile, fx.imported):
            jobs = {j['name']: j for j in json.loads((path / 'cron' / 'jobs.json').read_text())['jobs']}
            self.assertFalse(runnable(jobs['Paused experiment']))
            self.assertNotIn('haven_import', jobs['Paused experiment'])

    def test_output_never_holds_a_secret_across_every_mode(self):
        fx = self.fixture()
        for args in (('--check',), ('--apply',), ('--check',), ('--rollback',)):
            fx.run(*args, 'ciso', 'ciso')
        fx.run('--apply', 'ciso', 'ciso')
        # tearDown asserts no sentinel appeared in any captured output.
        self.assertTrue(fx.outputs)


class RealLauncherLockTests(unittest.TestCase):
    """#583: the real persona-hermes.sh and provision-persona.sh lock code runs from
    --apply and --rollback (fake Docker, private mount namespace). A regression
    fails inside the script's own timeout, it never hangs."""

    def test_apply_and_rollback_do_not_deadlock_on_their_own_locks(self):
        if not IS_ROOT:
            probe = ['unshare', f'--map-users=0:{os.getuid()}:1', '--map-users=1:100000:65535',
                     f'--map-groups=0:{os.getgid()}:1', '--map-groups=1:100000:65535', '--mount', 'true']
            if shutil.which('unshare') is None or subprocess.run(probe, capture_output=True).returncode != 0:
                self.skipTest('needs a user namespace with a mapped ID range (CI runs this as root)')
        result = subprocess.run(['bash', str(SCRIPTS / 'test-persona-import-locks.sh')],
                                capture_output=True, text=True, timeout=240)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('lock checks passed', result.stdout)


if __name__ == '__main__':
    unittest.main(verbosity=2)
