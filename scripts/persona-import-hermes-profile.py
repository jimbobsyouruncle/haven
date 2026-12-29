#!/usr/bin/env python3
"""Copy one named Hermes profile from the shared hermes_data into a persona (#563).

Run through scripts/persona-import-hermes-profile.sh, which checks the persona
identity and encryption, takes the apply lock and stops and starts the persona.
This worker does the data work:

  check     read-only report of what would be copied and what cannot be satisfied
  apply     park and pause the source, copy, verify, then activate the copy
  rollback  pause the copy, then resume the source

Output rules: names and counts only. Never a key value, a prompt or chat text.
The importer reads every source and persona path with O_NOFOLLOW file
descriptors and never follows a link. Nothing is staged outside the persona
directory, which is encrypted at rest (ADR-0011).

One live copy (ADR-0003, #563): the source profile is parked and its jobs are
paused before anything is copied. The copy's jobs are written paused and are
resumed only after the source is verified paused. Rollback pauses the copy
before it resumes the source. A crash at any point leaves at most one live copy.
"""
import argparse
import contextlib
import errno
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import stat
import sys
import time
from datetime import datetime, timezone

TEST_FLAG = 'HAVEN_PERSONA_IMPORT_TEST'
TEST = os.environ.get(TEST_FLAG) == '1'
SQLITE_MAGIC = b'SQLite format 3\x00'
MARKER_NAME = '.haven-import.json'
PARK_NAME = 'gateway.parked'
PARK_TEXT = b'haven-import persona=%s\n'
CHUNK = 1 << 20
SCAN_LIMIT = 256 * 1024

# Runtime state, locks, caches, logs and snapshots are not history. Sockets,
# pid and lock files, and anything derived at start-up are rebuilt by Hermes.
SKIP_DIRS = {
    'cache', 'image_cache', 'audio_cache', '__pycache__', 'logs', 'backups',
    'state-snapshots', 'checkpoints', 'browser-profile', 'bot-desktop',
    'terminal-sessions', 'pending_messages', 'node_modules',
}
SKIP_FILES = {
    'gateway.pid', 'gateway.lock', 'gateway_state.json', 'gateway.sock',
    'processes.json', 'channel_directory.json', '.restart_notify.json',
    'serve_restart_pending', 'auth.lock', 'context_length_cache.yaml',
    PARK_NAME, MARKER_NAME,
}
SKIP_SUFFIXES = ('.pid', '.lock', '.sock', '.tmp', '-wal', '-shm', '-journal', '.pyc')
SKIP_PREFIXES = ('.update_', '.hermes-update-', 'ticker_', '.jobs_', '.tmp')
DB_SUFFIXES = ('.db', '.sqlite', '.sqlite3')

# Provider id -> any one of these names makes it usable. Names only.
PROVIDER_ENV = {
    'openrouter': ('OPENROUTER_API_KEY',),
    'anthropic': ('ANTHROPIC_API_KEY', 'ANTHROPIC_TOKEN', 'CLAUDE_CODE_OAUTH_TOKEN'),
    'openai': ('OPENAI_API_KEY',),
    'gemini': ('GEMINI_API_KEY', 'GOOGLE_API_KEY'),
    'google': ('GEMINI_API_KEY', 'GOOGLE_API_KEY'),
    'deepseek': ('DEEPSEEK_API_KEY',),
    'xai': ('XAI_API_KEY',),
    'groq': ('GROQ_API_KEY',),
    'mistral': ('MISTRAL_API_KEY',),
    'zai': ('ZAI_API_KEY', 'GLM_API_KEY'),
    'kimi': ('KIMI_API_KEY', 'MOONSHOT_API_KEY'),
    'minimax': ('MINIMAX_API_KEY',),
}
NO_KEY_PROVIDERS = {'ollama', 'lmstudio', 'vllm', 'llamacpp', 'local', 'custom'}
# Stack-environment names a profile may take over. Empty: no service receives a
# shared provider key any more, and a leftover one is never copied (#650).
STACK_ENV_NAMES = ()
DEFAULT_PROVIDER = 'openrouter'
NO_DELIVERY = {'', 'local', 'none', 'file', 'null'}
# Platforms Hermes accepts as a job's origin but never delivers to, and that need no credential.
# Pinned Hermes (HERMES_COMMIT in hermes/Dockerfile): the WebUI stamps origin platform `webui`
# (hermes-webui api/streaming.py), but gateway/config.py Platform has no `webui` member, so
# cron/scheduler_delivery.py (the Platform(platform_name) step of the delivery routine) records
# "unknown platform 'webui'" and delivers nothing; the output stays in the job's saved output.
# Nothing reads a WEBUI_* credential. Every other platform stays fail-closed.
NO_CREDENTIAL_UNDELIVERABLE = {'webui'}
CREDENTIAL_SUFFIXES = ('_API_KEY', '_TOKEN', '_SECRET', '_KEY', '_PASSWORD')

ENV_RE = re.compile(r'^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=')
CONFIG_PROVIDER_RE = re.compile(r'^\s*-?\s*provider\s*:\s*[\'"]?([A-Za-z0-9._-]+)[\'"]?\s*(?:#.*)?$')
CONFIG_BASEURL_RE = re.compile(r'^\s*base_url\s*:\s*[\'"]?([^\s\'"#]+)')
CONFIG_VAR_RE = re.compile(r'\$\{([A-Z][A-Z0-9_]*)\}')
STACK_HOST_RE = re.compile(r'(?<![A-Za-z0-9_.-])(ollama|open-?webui|hermes-agent|host\.docker\.internal)(?![A-Za-z0-9_-])', re.I)
TAILNET_RE = re.compile(r'\.ts\.net(?![A-Za-z0-9-])', re.I)
IPV4_RE = re.compile(r'(?<![0-9.])([0-9]{1,3}(?:\.[0-9]{1,3}){3})(?![0-9.])')
CGNAT = ipaddress.IPv4Network((int.from_bytes(bytes((100, 64, 0, 0)), 'big'), 10))
NAME_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')
SID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')

OWNER_LOG = os.environ.get('HAVEN_PERSONA_IMPORT_OWNER_LOG') if TEST else None
FAIL_AT = os.environ.get('HAVEN_PERSONA_IMPORT_FAIL_AT') if TEST else None


class Stop(Exception):
    """A refusal with a message that holds names and counts only."""


def say(line=''):
    print(line, flush=True)


def checkpoint(name):
    """Test only: end the process at a named step, as a crash would."""
    if FAIL_AT == name:
        say(f'test checkpoint {name}: stopping')
        os._exit(75)


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat()


# --- fd-relative file access: no path is ever followed through a link ---------

O_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def open_abs_dir(path):
    """Open an absolute directory one component at a time, refusing links."""
    fd = os.open('/', O_DIR)
    try:
        for part in [p for p in path.split('/') if p]:
            nxt = os.open(part, O_DIR, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def open_dir_at(dfd, *parts, create=None):
    """Open nested directories below dfd. create=(mode, uid, gid) makes missing ones."""
    fd = os.dup(dfd)
    try:
        for part in parts:
            try:
                nxt = os.open(part, O_DIR, dir_fd=fd)
            except FileNotFoundError:
                if create is None:
                    raise
                os.mkdir(part, create[0], dir_fd=fd)
                nxt = os.open(part, O_DIR, dir_fd=fd)
                chown_fd(nxt, create[1], create[2], part, 0o700)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def lstat_at(dfd, name):
    try:
        return os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def read_at(dfd, name, limit=None):
    """Read a regular file below dfd. None when it does not exist."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENXIO, errno.EISDIR):
            raise Stop(f'{name} is not a regular file') from None
        raise
    with os.fdopen(fd, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise Stop(f'{name} is not a regular file')
        return handle.read() if limit is None else handle.read(limit)


def chown_fd(fd, uid, gid, label, mode):
    """Give a created entry to the persona identity. Test runs record instead."""
    if os.geteuid() == 0:
        os.fchown(fd, uid, gid)
    elif OWNER_LOG:
        with open(OWNER_LOG, 'a', encoding='utf-8') as log:
            log.write(f'{label}\t{uid}\t{gid}\t{mode:o}\n')
    else:
        raise Stop('Run as root.')


def create_file_at(dfd, name, data, uid, gid, mode=0o600, mtime_ns=None, label=None):
    """Create or replace a private file below dfd through a temporary name."""
    tmp = f'.import-{os.getpid()}-{name}.tmp'
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fchmod(fd, mode)
        chown_fd(fd, uid, gid, label or name, mode)
        if mtime_ns is not None:
            os.utime(fd, ns=(mtime_ns, mtime_ns))
        os.fsync(fd)
        os.rename(tmp, name, src_dir_fd=dfd, dst_dir_fd=dfd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp, dir_fd=dfd)
        raise
    finally:
        os.close(fd)


def remove_tree_at(dfd, name):
    """Remove a directory tree below dfd without following links."""
    st = lstat_at(dfd, name)
    if st is None:
        return
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(name, dir_fd=dfd)
        return
    sub = os.open(name, O_DIR, dir_fd=dfd)
    try:
        for entry in os.listdir(sub):
            remove_tree_at(sub, entry)
    finally:
        os.close(sub)
    os.rmdir(name, dir_fd=dfd)


def sqlite_uri(path):
    """Read-only URI that leaves the source directory as it is. With no -wal file
    nothing is pending, so immutable=1 is exact and creates no -shm or -wal; with
    one (a running gateway holds it) mode=ro reads it where it already is."""
    from urllib.parse import quote
    pending = os.path.exists(path + '-wal')
    return 'file:' + quote(path) + ('?mode=ro' if pending else '?immutable=1')


def is_sqlite_header(head):
    return head[:16] == SQLITE_MAGIC


# Fixed statements only: a table name is never put into SQL text. The chat tables
# are counted; every other table is compared by name through the schema.
COUNT_SQL = {
    'sessions': 'SELECT count(*) FROM sessions',
    'messages': 'SELECT count(*) FROM messages',
}


def table_counts(conn):
    """Table names plus the chat counts, enough to show a copy lost nothing."""
    names = sorted(name for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
    counts = {'tables': names}
    for table, statement in COUNT_SQL.items():
        if table in names:
            try:
                counts[table] = conn.execute(statement).fetchone()[0]
            except sqlite3.Error:
                counts[table] = None
    return counts


# --- jobs.json -----------------------------------------------------------------

def parse_jobs(raw):
    """Return (document, jobs). Anything but a jobs list or a bare list is refused."""
    text = raw.decode('utf-8-sig')
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = json.loads(text, strict=False)
    if isinstance(data, list):
        return {'jobs': data}, data
    if isinstance(data, dict) and isinstance(data.get('jobs'), list):
        return data, data['jobs']
    raise Stop('cron/jobs.json has a shape this importer does not copy (expected a list of jobs)')


def dump_jobs(doc, jobs):
    out = dict(doc)
    out['jobs'] = jobs
    out['updated_at'] = now_iso()
    return (json.dumps(out, indent=2, ensure_ascii=False) + '\n').encode('utf-8')


def has_pause_marker(job):
    return str(job.get('state') or '').strip() == 'paused' or bool(job.get('paused_at'))


def is_runnable(job):
    """Hermes' own test: the scheduler may fire the job."""
    return bool(job.get('enabled', True)) and not has_pause_marker(job)


def prior_of(job):
    return {key: job.get(key) for key in ('enabled', 'state', 'paused_at', 'paused_reason')} | {
        'has': [key for key in ('enabled', 'state', 'paused_at', 'paused_reason') if key in job]}


def apply_pause(job, owner, state, reason):
    prior = job.get('haven_import', {}).get('prior') if isinstance(job.get('haven_import'), dict) else None
    job['haven_import'] = {'state': state, 'persona': owner[0], 'profile': owner[1],
                           'prior': prior or prior_of(job)}
    job['enabled'] = False
    job['state'] = 'paused'
    job['paused_at'] = now_iso()
    job['paused_reason'] = reason
    return job


def restore_prior(job):
    marker = job.pop('haven_import', None)
    prior = marker.get('prior') if isinstance(marker, dict) else None
    if not isinstance(prior, dict):
        return job
    have = set(prior.get('has') or [])
    for key in ('enabled', 'state', 'paused_at', 'paused_reason'):
        if key in have:
            job[key] = prior.get(key)
        else:
            job.pop(key, None)
    return job


def job_label(job):
    name = job.get('name')
    return str(name).strip() if isinstance(name, str) and name.strip() else str(job.get('id') or 'unnamed')


def job_schedule(job):
    sched = job.get('schedule_display')
    if isinstance(sched, str) and sched:
        return sched
    spec = job.get('schedule')
    if isinstance(spec, dict):
        return str(spec.get('display') or spec.get('expr') or spec.get('run_at') or spec.get('kind') or '?')
    return str(spec or '?')


DELIVERY_FIELDS = ('deliver', 'failure_deliver')
INVALID_DELIVERY = '?'


def delivery_platforms(job, field='deliver'):
    """The platform types a job's delivery field targets, never the destination.

    One resolution for every delivery field: `origin` becomes the platform of the
    job's origin object (local when it has none), a missing or empty value is local,
    and a value of an unexpected type yields INVALID_DELIVERY so it fails closed.
    """
    value = job.get(field)
    if value is None:
        return ['local']
    if not isinstance(value, str):
        return [INVALID_DELIVERY]
    found = []
    for target in value.split(','):
        platform = target.split(':', 1)[0].strip().lower()
        if platform == 'origin':
            origin = job.get('origin')
            platform = str(origin.get('platform') or '').strip().lower() if isinstance(origin, dict) else ''
        found.append(platform or 'local')
    return sorted(set(found))


def delivery_platform(job):
    """The platform shown for a job's deliver field."""
    return ','.join(delivery_platforms(job, 'deliver'))


class JobsFile:
    """cron/jobs.json under Hermes' own cross-process lock (cron/.jobs.lock)."""

    def __init__(self, cron_fd, uid=None, gid=None, tag='source'):
        self.cron_fd = cron_fd
        self.uid, self.gid = uid, gid
        self.tag = tag

    def read(self):
        raw = read_at(self.cron_fd, 'jobs.json')
        if raw is None:
            return {'jobs': []}, [], None
        doc, jobs = parse_jobs(raw)
        return doc, jobs, lstat_at(self.cron_fd, 'jobs.json')

    @contextlib.contextmanager
    def locked(self, wait=30):
        st = lstat_at(self.cron_fd, 'jobs.json') or os.fstat(self.cron_fd)
        owner = (self.uid if self.uid is not None else st.st_uid,
                 self.gid if self.gid is not None else st.st_gid)
        fd = os.open('.jobs.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=self.cron_fd)
        try:
            chown_fd(fd, owner[0], owner[1], f'{self.tag}:cron/.jobs.lock', 0o600)
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if time.monotonic() > deadline:
                        raise Stop('cron/jobs.json is locked by another process') from None
                    time.sleep(0.2)
            yield
        finally:
            os.close(fd)

    def write(self, doc, jobs):
        st = lstat_at(self.cron_fd, 'jobs.json')
        if st is not None:
            uid, gid, mode = st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)
        else:
            owner = os.fstat(self.cron_fd)
            uid, gid, mode = owner.st_uid, owner.st_gid, 0o600
        if self.uid is not None:
            uid, gid, mode = self.uid, self.gid, 0o600
        create_file_at(self.cron_fd, 'jobs.json', dump_jobs(doc, jobs), uid, gid, mode, label=f'{self.tag}:cron/jobs.json')


# --- the source ------------------------------------------------------------------

class Source:
    def __init__(self, hermes_data, profile):
        self.path = hermes_data
        self.profile = profile
        try:
            self.root = open_abs_dir(hermes_data)
        except OSError as exc:
            raise Stop(f'cannot open the shared hermes_data ({exc.strerror})') from None
        try:
            self.pdir = open_dir_at(self.root, 'profiles', profile)
        except FileNotFoundError:
            raise Stop(f'profile {profile} does not exist in the shared hermes_data') from None
        except OSError as exc:
            raise Stop(f'profile {profile} is not a plain directory ({exc.strerror})') from None
        try:
            self.cron = open_dir_at(self.pdir, 'cron')
        except FileNotFoundError:
            self.cron = None
        self.jobs_file = JobsFile(self.cron) if self.cron is not None else None

    def parked(self):
        st = lstat_at(self.pdir, PARK_NAME)
        if st is None:
            return None
        text = read_at(self.pdir, PARK_NAME, 4096) or b''
        m = re.fullmatch(rb'haven-import persona=([a-z0-9-]+)\n?', text)
        return m.group(1).decode() if m else '?'

    def jobs(self):
        if self.jobs_file is None:
            return {'jobs': []}, []
        doc, jobs, _ = self.jobs_file.read()
        return doc, jobs

    def read_env(self, which):
        dfd = self.pdir if which == 'profile' else self.root
        raw = read_at(dfd, '.env')
        return parse_env(raw) if raw is not None else {}

    def read_auth(self, which):
        dfd = self.pdir if which == 'profile' else self.root
        raw = read_at(dfd, 'auth.json')
        if raw is None:
            return {}
        try:
            data = json.loads(raw.decode('utf-8-sig'))
        except (ValueError, UnicodeDecodeError):
            raise Stop(f'{"profile" if which == "profile" else "root"} auth.json is not valid JSON') from None
        return data if isinstance(data, dict) else {}

    def webui_sessions(self):
        """Return (selected ids, other-profile count, untagged count, unreadable count)."""
        try:
            sdir = open_dir_at(self.root, 'webui', 'sessions')
        except FileNotFoundError:
            return [], 0, 0, 0
        selected, other, untagged, bad = [], 0, 0, 0
        try:
            for entry in sorted(os.listdir(sdir)):
                if entry.startswith('_') or not entry.endswith('.json') or '.tmp.' in entry:
                    continue
                sid = entry[:-5]
                st = lstat_at(sdir, entry)
                if st is None or not stat.S_ISREG(st.st_mode) or not SID_RE.match(sid):
                    bad += 1
                    continue
                try:
                    data = json.loads((read_at(sdir, entry) or b'').decode('utf-8-sig'))
                except (ValueError, UnicodeDecodeError):
                    bad += 1
                    continue
                tag = data.get('profile') if isinstance(data, dict) else None
                if not isinstance(tag, str) or not tag:
                    untagged += 1
                elif tag == self.profile:
                    selected.append(sid)
                else:
                    other += 1
        finally:
            os.close(sdir)
        return selected, other, untagged, bad


def parse_env(raw):
    entries = {}
    for line in raw.decode('utf-8', 'replace').splitlines():
        match = ENV_RE.match(line)
        if match and not line.lstrip().startswith('#'):
            entries[match.group(1)] = line
    return entries


# --- credentials ---------------------------------------------------------------------

def norm_provider(value):
    return re.sub(r'[_\s]+', '-', value.strip().lower())


def auth_has(auth, provider):
    providers = auth.get('providers')
    pool = auth.get('credential_pool')
    return (isinstance(providers, dict) and bool(providers.get(provider))) or (
        isinstance(pool, dict) and isinstance(pool.get(provider), list) and bool(pool.get(provider)))


def read_stack_env(path):
    """Read the named stack keys only. The rest of the file is never kept."""
    found = {}
    if not path:
        return found
    try:
        with open(path, 'rb') as handle:
            raw = handle.read()
    except OSError:
        return found
    for name, line in parse_env(raw).items():
        if name in STACK_ENV_NAMES:
            found[name] = line
    return found


def config_facts(config_text):
    providers, base_urls, variables = set(), [], set()
    for line in config_text.splitlines():
        if line.lstrip().startswith('#'):
            continue
        match = CONFIG_PROVIDER_RE.match(line)
        if match and match.group(1).lower() not in ('true', 'false', 'null', 'auto'):
            providers.add(norm_provider(match.group(1)))
        match = CONFIG_BASEURL_RE.match(line)
        if match:
            base_urls.append(match.group(1))
        variables.update(CONFIG_VAR_RE.findall(line))
    return providers, base_urls, variables


def find_references(text):
    """Categories of things a persona does not have. Never the matching text."""
    found = set()
    if '/agent-repos' in text:
        found.add('/agent-repos mount')
    if STACK_HOST_RE.search(text):
        found.add('shared stack network host')
    if TAILNET_RE.search(text):
        found.add('tailnet name')
    for match in IPV4_RE.finditer(text):
        try:
            addr = ipaddress.IPv4Address(match.group(1))
        except ValueError:
            continue
        if addr in CGNAT:
            found.add('tailnet address')
        elif addr.is_private and not addr.is_loopback:
            found.add('private network address')
    return found


class Plan:
    """What the profile uses, where each credential comes from and what is missing."""

    def __init__(self, source, stack_env, allow_unresolved):
        self.source = source
        self.blockers, self.warnings, self.notes = [], [], []
        self.jobs_doc, self.jobs = source.jobs()
        self.profile_env = source.read_env('profile')
        self.root_env = source.read_env('root')
        self.profile_auth = source.read_auth('profile')
        self.root_auth = source.read_auth('root')
        self.stack = read_stack_env(stack_env)
        self.root_auth_copy = {}     # section -> {provider: value}
        self.env_copy = {}           # name -> raw line
        self.credentials = []        # (kind, name, where)
        self.allow = set(allow_unresolved)
        self.config_text = (read_at(source.pdir, 'config.yaml') or b'').decode('utf-8', 'replace')
        self.references = []         # (where, category)
        self._resolve()
        self._references()

    def _unresolved(self, kind, name, via=''):
        needed = f' (needed by {via})' if via else ''
        if name in self.allow:
            self.credentials.append((kind, name, 'unresolved, accepted by the owner' + needed))
        else:
            self.credentials.append((kind, name, 'UNRESOLVED' + needed))
            self.blockers.append(f'credential {name} ({kind}) cannot be resolved{needed}; stopping')

    def _find_env(self, names):
        for name in names:
            if name in self.profile_env:
                return 'profile', name
        for name in names:
            if name in self.root_env:
                return 'root-env', name
        for name in names:
            if name in self.stack and name in STACK_ENV_NAMES:
                return 'stack', name
        return None, None

    def _resolve(self):
        providers, base_urls, variables = config_facts(self.config_text)
        agent_jobs = [j for j in self.jobs if isinstance(j, dict) and not j.get('no_agent')]
        for job in self.jobs:
            if isinstance(job, dict) and isinstance(job.get('provider'), str) and job['provider'].strip():
                providers.add(norm_provider(job['provider']))
        assumed = False
        if not providers and agent_jobs:
            providers.add(DEFAULT_PROVIDER)
            assumed = True
        for provider in sorted(providers):
            if provider in NO_KEY_PROVIDERS:
                self.credentials.append(('provider', provider, 'no key needed'))
                continue
            note = ' (assumed: no provider is set, the shared stack default)' if assumed else ''
            if auth_has(self.profile_auth, provider):
                self.credentials.append(('provider', provider, 'profile auth.json' + note))
                continue
            names = PROVIDER_ENV.get(provider) or tuple(
                f'{provider.upper().replace("-", "_")}{suffix}' for suffix in ('_API_KEY',))
            where, name = self._find_env(names)
            if where == 'profile':
                self.credentials.append(('provider', provider, f'profile .env {name}' + note))
            elif auth_has(self.root_auth, provider):
                self.credentials.append(('provider', provider, 'root auth.json (fallback, will copy the entry)' + note))
                for section in ('providers', 'credential_pool'):
                    value = (self.root_auth.get(section) or {}).get(provider) if isinstance(self.root_auth.get(section), dict) else None
                    if value:
                        self.root_auth_copy.setdefault(section, {})[provider] = value
            elif where == 'root-env':
                self.credentials.append(('provider', provider, f'root .env {name} (fallback, will copy)' + note))
                self.env_copy[name] = self.root_env[name]
            elif where == 'stack':
                self.credentials.append(('provider', provider, f'stack environment {name} (shared key, will copy)' + note))
                self.env_copy[name] = self.stack[name]
            else:
                self._unresolved('provider', names[0])
        for name in sorted(variables):
            if name in self.profile_env:
                self.credentials.append(('config variable', name, 'profile .env'))
            elif name in self.root_env:
                self.credentials.append(('config variable', name, 'root .env (fallback, will copy)'))
                self.env_copy[name] = self.root_env[name]
            elif name in self.stack:
                self.credentials.append(('config variable', name, 'stack environment (shared key, will copy)'))
                self.env_copy[name] = self.stack[name]
            else:
                self._unresolved('config variable', name)
        platforms = {}               # platform -> [(job label, field)], names only
        for job in self.jobs:
            if not isinstance(job, dict):
                continue
            for field in DELIVERY_FIELDS:
                for platform in delivery_platforms(job, field):
                    platforms.setdefault(platform, []).append((job_label(job), field))
        for platform in sorted(platforms):
            if platform in NO_DELIVERY:
                continue
            users = platforms[platform]
            if platform in NO_CREDENTIAL_UNDELIVERABLE:
                self.credentials.append(('delivery', platform,
                    'no credential needed (Hermes has no %s delivery; the job\'s output stays in its saved output)' % platform))
                for label, field in users:
                    self.warnings.append(f'job "{label}" field {field}: {platform} delivery will fail on every run '
                                         f'(Hermes cannot deliver to {platform}); the output stays in the job\'s saved output')
                continue
            if platform == INVALID_DELIVERY or not re.fullmatch(r'[a-z][a-z0-9_-]*', platform):
                for label, field in users:
                    self.blockers.append(f'job "{label}" field {field}: unrecognised delivery value; stopping')
                self.credentials.append(('delivery', 'unrecognised value', 'UNRESOLVED'))
                continue
            prefix = re.sub(r'[^A-Z0-9]', '_', platform.upper()) + '_'
            own = [n for n in self.profile_env if n.startswith(prefix)]
            if own:
                self.credentials.append(('delivery', platform, f'profile .env ({len(own)} names)'))
                continue
            root = [n for n in self.root_env if n.startswith(prefix)]
            if root:
                self.credentials.append(('delivery', platform, f'root .env (fallback, will copy {len(root)} names)'))
                for name in root:
                    self.env_copy[name] = self.root_env[name]
            else:
                via = ', '.join(f'job "{label}" field {field}' for label, field in users)
                self._unresolved('delivery', f'{prefix}*', via)
        own_names = sorted(self.profile_env)
        self.credentials.append(('profile .env', f'{len(own_names)} names', ', '.join(own_names) or '-'))

    def _references(self):
        pdir = self.source.pdir
        text = self.config_text
        for category in sorted(find_references(text)):
            self.references.append(('config.yaml', category))
        for job in self.jobs:
            if not isinstance(job, dict):
                continue
            blob = '\n'.join(str(job.get(key) or '') for key in
                             ('prompt', 'script', 'workdir', 'base_url', 'model', 'monitor_url', 'deliver'))
            for category in sorted(find_references(blob)):
                self.references.append((f'job "{job_label(job)}"', category))
        try:
            sdir = open_dir_at(pdir, 'scripts')
        except OSError:
            sdir = None
        if sdir is not None:
            try:
                for entry in sorted(os.listdir(sdir)):
                    st = lstat_at(sdir, entry)
                    if st is None or not stat.S_ISREG(st.st_mode) or st.st_size > SCAN_LIMIT:
                        continue
                    blob = (read_at(sdir, entry, SCAN_LIMIT) or b'').decode('utf-8', 'replace')
                    for category in sorted(find_references(blob)):
                        self.references.append((f'scripts/{entry}', category))
            finally:
                os.close(sdir)
        for where, category in self.references:
            self.warnings.append(f'{where} refers to a {category}, which a persona does not have')


# --- the persona -----------------------------------------------------------------------

def persona_state(persona_fd, profile, selected_ids):
    """Describe the persona: empty, resumable, active, rolled-back or refused."""
    reasons = []
    state = 'empty'
    profiles = None
    with contextlib.suppress(FileNotFoundError):
        profiles = open_dir_at(persona_fd, 'profiles')
    marker = None
    if profiles is not None:
        try:
            for entry in sorted(os.listdir(profiles)):
                if entry == f'.import-{profile}':
                    state = 'staging'
                elif entry == profile:
                    raw = None
                    with contextlib.suppress(OSError, Stop):
                        pdir = open_dir_at(profiles, profile)
                        raw = read_at(pdir, MARKER_NAME)
                        os.close(pdir)
                    try:
                        marker = json.loads(raw.decode()) if raw else None
                    except ValueError:
                        marker = None
                    if not isinstance(marker, dict) or marker.get('state') not in ('inert', 'active', 'rolled-back'):
                        reasons.append(f'profiles/{profile} exists and is not an import of this tool')
                    else:
                        state = marker['state']
                elif not entry.startswith('.'):
                    reasons.append('the persona already has another profile')
        finally:
            os.close(profiles)
    live = 0
    with contextlib.suppress(FileNotFoundError):
        cron = open_dir_at(persona_fd, 'cron')
        try:
            raw = read_at(cron, 'jobs.json')
        finally:
            os.close(cron)
        live = len(parse_jobs(raw)[1]) if raw else 0
    sessions = []
    with contextlib.suppress(FileNotFoundError):
        sdir = open_dir_at(persona_fd, 'webui', 'sessions')
        try:
            sessions = [e[:-5] for e in os.listdir(sdir)
                        if e.endswith('.json') and not e.startswith('_') and '.tmp.' not in e]
        finally:
            os.close(sdir)
    if live:
        reasons.append(f'the persona already has {live} scheduled job(s)')
    foreign = [s for s in sessions if s not in set(selected_ids)]
    if foreign:
        reasons.append(f'the persona already has {len(foreign)} chat(s)')
    if sessions and state == 'empty':
        reasons.append('the persona already has chats')
    if state == 'rolled-back':
        reasons.append('the persona holds a rolled-back import; create a fresh persona to import again')
    return state, reasons, marker


# --- copying -----------------------------------------------------------------------------

class Copier:
    def __init__(self, uid, gid, overrides):
        self.uid, self.gid = uid, gid
        self.overrides = overrides      # relpath -> bytes, replaces or adds the file
        self.files = {}                 # relpath -> (size, sha256) for plain files
        self.dbs = {}                   # relpath -> (integrity, table counts)
        self.dirs = 0
        self.skipped = {}               # category -> count
        self.bytes = 0
        self.seen = 0

    def skip(self, category):
        self.skipped[category] = self.skipped.get(category, 0) + 1

    @staticmethod
    def wanted(name, is_dir):
        if is_dir:
            return name not in SKIP_DIRS
        return not (name in SKIP_FILES or name.endswith(SKIP_SUFFIXES) or name.startswith(SKIP_PREFIXES))

    def copy_dir(self, src_fd, dst_fd, rel=''):
        for name in sorted(os.listdir(src_fd)):
            path = f'{rel}{name}'
            st = lstat_at(src_fd, name)
            if st is None:
                continue
            if stat.S_ISLNK(st.st_mode):
                self.skip('symbolic links')
                continue
            if stat.S_ISDIR(st.st_mode):
                if not self.wanted(name, True):
                    self.skip(f'runtime directory {name}/')
                    continue
                os.mkdir(name, 0o700, dir_fd=dst_fd)
                sub_dst = os.open(name, O_DIR, dir_fd=dst_fd)
                try:
                    chown_fd(sub_dst, self.uid, self.gid, f'profile:{path}/', 0o700)
                    sub_src = os.open(name, O_DIR, dir_fd=src_fd)
                    try:
                        self.copy_dir(sub_src, sub_dst, path + '/')
                    finally:
                        os.close(sub_src)
                    os.utime(sub_dst, ns=(st.st_atime_ns, st.st_mtime_ns))
                finally:
                    os.close(sub_dst)
                self.dirs += 1
            elif stat.S_ISREG(st.st_mode):
                if not self.wanted(name, False):
                    self.skip('runtime files')
                    continue
                self.copy_file(src_fd, dst_fd, name, path, st)
            else:
                self.skip('sockets and special files')

    def copy_file(self, src_fd, dst_fd, name, path, st):
        self.seen += 1
        if self.seen == 6:
            checkpoint('mid-copy')
        mode = 0o700 if st.st_mode & 0o111 else 0o600
        if path in self.overrides:
            create_file_at(dst_fd, name, self.overrides[path], self.uid, self.gid, mode, st.st_mtime_ns, f'profile:{path}')
            data = self.overrides[path]
            self.files[path] = (len(data), hashlib.sha256(data).hexdigest())
            self.bytes += len(data)
            return
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=src_fd)
        try:
            head = os.pread(fd, 16, 0)
            if name.endswith(DB_SUFFIXES) and is_sqlite_header(head):
                self.copy_database(src_fd, dst_fd, name, path, st, mode)
                return
            out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dst_fd)
            try:
                digest, size = hashlib.sha256(), 0
                while True:
                    block = os.read(fd, CHUNK)
                    if not block:
                        break
                    digest.update(block)
                    size += len(block)
                    view = memoryview(block)
                    while view:
                        view = view[os.write(out, view):]
                os.fchmod(out, mode)
                chown_fd(out, self.uid, self.gid, f'profile:{path}', mode)
                os.utime(out, ns=(st.st_atime_ns, st.st_mtime_ns))
                os.fsync(out)
            finally:
                os.close(out)
        finally:
            os.close(fd)
        self.files[path] = (size, digest.hexdigest())
        self.bytes += size

    def copy_database(self, src_fd, dst_fd, name, path, st, mode):
        """SQLite's backup method: a consistent copy of a database in use."""
        src_path = os.path.join(Source.current.path, 'profiles', Source.current.profile, path)
        out = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dst_fd)
        try:
            chown_fd(out, self.uid, self.gid, f'profile:{path}', mode)
        finally:
            os.close(out)
        dest = sqlite3.connect(f'/proc/self/fd/{dst_fd}/{name}')
        try:
            src = sqlite3.connect(sqlite_uri(src_path), uri=True)
            try:
                src.backup(dest)
                source_counts = table_counts(src)
            finally:
                src.close()
            dest.commit()
            integrity = dest.execute('PRAGMA integrity_check').fetchone()[0]
            counts = table_counts(dest)
        finally:
            dest.close()
        for suffix in ('-wal', '-shm', '-journal'):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name + suffix, dir_fd=dst_fd)
        out = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dst_fd)
        try:
            os.fchmod(out, mode)
            os.utime(out, ns=(st.st_atime_ns, st.st_mtime_ns))
            os.fsync(out)
        finally:
            os.close(out)
        if integrity != 'ok':
            raise Stop(f'database {path} failed its integrity check after the copy')
        if counts != source_counts:
            raise Stop(f'database {path} changed while it was copied; run the import again')
        self.dbs[path] = counts
        self.bytes += os.stat(name, dir_fd=dst_fd).st_size


# Set by main so the database copy can build a path for SQLite.
Source.current = None


def add_missing_overrides(stage_fd, copier):
    """Files the copy must hold that the source profile did not (merged credentials)."""
    for path, data in copier.overrides.items():
        if path in copier.files:
            continue
        parts = path.split('/')
        fd = open_dir_at(stage_fd, *parts[:-1], create=(0o700, copier.uid, copier.gid)) if len(parts) > 1 else os.dup(stage_fd)
        try:
            create_file_at(fd, parts[-1], data, copier.uid, copier.gid, 0o600, label=f'profile:{path}')
        finally:
            os.close(fd)
        copier.files[path] = (len(data), hashlib.sha256(data).hexdigest())


def verify_stage(stage_fd, copier, uid, gid):
    """Read the copy back: every file and database present, nothing else, private."""
    seen = set()

    def walk(dfd, rel):
        for name in sorted(os.listdir(dfd)):
            path = f'{rel}{name}'
            st = lstat_at(dfd, name)
            if stat.S_ISDIR(st.st_mode):
                _check_entry(st, path + '/', True)
                sub = os.open(name, O_DIR, dir_fd=dfd)
                try:
                    walk(sub, path + '/')
                finally:
                    os.close(sub)
            elif stat.S_ISREG(st.st_mode):
                _check_entry(st, path, False)
                seen.add(path)
                if path in copier.files:
                    digest, size = hashlib.sha256(), 0
                    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dfd)
                    try:
                        while True:
                            block = os.read(fd, CHUNK)
                            if not block:
                                break
                            digest.update(block)
                            size += len(block)
                    finally:
                        os.close(fd)
                    if (size, digest.hexdigest()) != copier.files[path]:
                        raise Stop(f'{path} does not match the source after the copy')
                elif path not in copier.dbs:
                    raise Stop(f'{path} was not part of the copy')
            else:
                raise Stop(f'{path} is not a plain file or directory')

    def _check_entry(st, path, is_dir):
        if os.geteuid() == 0 and (st.st_uid, st.st_gid) != (uid, gid):
            raise Stop(f'{path} is not owned by the persona identity')
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise Stop(f'{path} is not private')

    walk(stage_fd, '')
    missing = (set(copier.files) | set(copier.dbs)) - seen
    if missing:
        raise Stop(f'{len(missing)} copied file(s) are missing from the copy')
    for path in copier.dbs:
        parts = path.split('/')
        dfd = open_dir_at(stage_fd, *parts[:-1]) if len(parts) > 1 else os.dup(stage_fd)
        try:
            conn = sqlite3.connect(f'/proc/self/fd/{dfd}/{parts[-1]}')
            try:
                if conn.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise Stop(f'database {path} failed its integrity check')
                if table_counts(conn) != copier.dbs[path]:
                    raise Stop(f'database {path} does not match the copy')
            finally:
                conn.close()
            for suffix in ('-wal', '-shm', '-journal'):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(parts[-1] + suffix, dir_fd=dfd)
        finally:
            os.close(dfd)


# --- report -------------------------------------------------------------------------------

def count_chats(source):
    """Profile chat counts. Counts only, never a session or a message."""
    result = {}
    sdir = None
    with contextlib.suppress(OSError):
        sdir = open_dir_at(source.pdir, 'sessions')
    if sdir is not None:
        try:
            result['profile session files'] = sum(1 for e in os.listdir(sdir) if e.endswith('.json'))
        finally:
            os.close(sdir)
    for name in ('state.db',):
        st = lstat_at(source.pdir, name)
        if st is None or not stat.S_ISREG(st.st_mode):
            continue
        path = os.path.join(source.path, 'profiles', source.profile, name)
        try:
            conn = sqlite3.connect(sqlite_uri(path), uri=True)
            try:
                counts = table_counts(conn)
            finally:
                conn.close()
            result['state.db sessions'] = counts.get('sessions', 0)
            result['state.db messages'] = counts.get('messages', 0)
        except sqlite3.Error as exc:
            result['state.db'] = f'unreadable ({type(exc).__name__})'
    return result


def report(source, plan, persona_info, selected, other, untagged, bad, mode):
    say(f'source: shared hermes_data, profile {source.profile}')
    parked = source.parked()
    say(f'source gateway.parked: {"no" if parked is None else "yes (" + parked + ")"}')
    say(f'jobs: {len(plan.jobs)}')
    for job in plan.jobs:
        if not isinstance(job, dict):
            continue
        marker = job.get('haven_import')
        say(f'  - "{job_label(job)}" schedule={job_schedule(job)} '
            f'enabled={"yes" if job.get("enabled", True) else "no"} '
            f'state={job.get("state") or "scheduled"} deliver={delivery_platform(job)} '
            f'agent={"no" if job.get("no_agent") else "yes"}'
            + (f' (held by import for {marker.get("persona")})' if isinstance(marker, dict) else ''))
    say('credentials (names only, values are never printed):')
    for kind, name, where in plan.credentials:
        say(f'  - {kind}: {name} -> {where}')
    if plan.env_copy:
        say(f'  will add {len(plan.env_copy)} name(s) to the copy\'s .env: {", ".join(sorted(plan.env_copy))}')
    for section, value in plan.root_auth_copy.items():
        say(f'  will add to the copy\'s auth.json {section}: {", ".join(sorted(value))}')
    say('chats:')
    for label, value in count_chats(source).items():
        say(f'  - {label}: {value}')
    say(f'  - WebUI chats tagged {source.profile} (will copy): {len(selected)}')
    say(f'  - WebUI chats tagged another profile (not copied): {other}')
    say(f'  - WebUI chats with no profile tag (not copied): {untagged}')
    if bad:
        say(f'  - WebUI chat files that could not be read (not copied): {bad}')
    say('not copied: the WebUI login settings, other profiles, runtime state, logs, caches, links')
    say(f'persona state: {persona_info}')


def verdict(plan, reasons, accept_warnings, mode, quiet=False):
    blockers = list(plan.blockers) + list(reasons)
    warnings = list(plan.warnings)
    if quiet:
        say = lambda line='': None  # noqa: E731 -- the same report was just shown by --check
    else:
        say = globals()['say']
    if blockers or warnings:
        say('cannot satisfy or must be confirmed:')
    for item in blockers:
        say(f'  BLOCKED: {item}')
    for item in warnings:
        say(f'  WARNING: {item}')
    if blockers:
        say(f'result: BLOCKED ({len(blockers)})')
        return 2
    if warnings and mode == 'apply' and not accept_warnings:
        say(f'result: {len(warnings)} warning(s) need --accept-warnings before --apply')
        return 2
    say('result: READY' + (f' with {len(warnings)} warning(s)' if warnings else ''))
    return 0


# --- the three modes ---------------------------------------------------------------------------

def pause_source(source, persona, reason):
    """Park the profile and pause its runnable jobs. Idempotent."""
    owner = (persona, source.profile)
    st = lstat_at(source.pdir, PARK_NAME)
    if st is None:
        pst = os.fstat(source.pdir)
        create_file_at(source.pdir, PARK_NAME, PARK_TEXT % persona.encode(), pst.st_uid, pst.st_gid, 0o600,
                       label=f'source:{PARK_NAME}')
    paused = 0
    if source.jobs_file is not None:
        with source.jobs_file.locked():
            doc, jobs, _ = source.jobs_file.read()
            changed = False
            for job in jobs:
                if isinstance(job, dict) and is_runnable(job):
                    apply_pause(job, owner, 'source-paused', reason)
                    paused += 1
                    changed = True
            if changed:
                source.jobs_file.write(doc, jobs)
    return paused


def source_claims(source):
    _, jobs = source.jobs()
    # Only jobs this import paused can still be mid-run; a claim on a job the owner had
    # already paused is not a run in progress.
    return [job_label(j) for j in jobs if isinstance(j, dict) and isinstance(j.get('haven_import'), dict)
            and (j.get('fire_claim') or j.get('run_claim'))]


def source_is_quiet(source, persona):
    if source.parked() != persona:
        return False
    _, jobs = source.jobs()
    return not any(isinstance(j, dict) and is_runnable(j) for j in jobs)


def resume_source(source, persona):
    resumed = 0
    if source.jobs_file is not None:
        with source.jobs_file.locked():
            doc, jobs, _ = source.jobs_file.read()
            changed = False
            for job in jobs:
                marker = job.get('haven_import') if isinstance(job, dict) else None
                if isinstance(marker, dict) and marker.get('persona') == persona:
                    restore_prior(job)
                    resumed += 1
                    changed = True
            if changed:
                source.jobs_file.write(doc, jobs)
    if source.parked() == persona:
        os.unlink(PARK_NAME, dir_fd=source.pdir)
    return resumed


def persona_profile_dir(persona_fd, profile, name=None):
    return open_dir_at(persona_fd, 'profiles', name or profile)


def persona_jobs(persona_fd, profile, uid, gid):
    cron = open_dir_at(persona_fd, 'profiles', profile, 'cron')
    return JobsFile(cron, uid, gid, tag='persona'), cron


def set_marker(persona_fd, profile, uid, gid, state, extra=None):
    pdir = persona_profile_dir(persona_fd, profile)
    try:
        body = {'version': 1, 'state': state, 'profile': profile, 'at': now_iso()}
        body.update(extra or {})
        create_file_at(pdir, MARKER_NAME, (json.dumps(body, indent=2) + '\n').encode(), uid, gid, 0o600,
                       label=f'profiles/{profile}/{MARKER_NAME}')
    finally:
        os.close(pdir)


def do_check(args, source, persona_fd):
    selected, other, untagged, bad = source.webui_sessions()
    plan = Plan(source, args.stack_env, args.allow_unresolved)
    state, reasons, _ = persona_state(persona_fd, source.profile, selected)
    parked = source.parked()
    if parked not in (None, args.persona):
        reasons.append('the source profile is already parked by another persona or by hand')
    say('persona-import: read-only check, nothing was changed')
    report(source, plan, state, selected, other, untagged, bad, 'check')
    return verdict(plan, reasons, args.accept_warnings, 'apply' if args.for_apply else 'check')


def do_apply(args, source, persona_fd):
    uid, gid = args.uid, args.gid
    selected, other, untagged, bad = source.webui_sessions()
    plan = Plan(source, args.stack_env, args.allow_unresolved)
    state, reasons, _ = persona_state(persona_fd, source.profile, selected)
    parked = source.parked()
    if parked not in (None, args.persona):
        reasons.append('the source profile is already parked by another persona or by hand')
    if state == 'active':
        say(f'persona-import: {source.profile} is already imported into {args.persona}')
        if not source_is_quiet(source, args.persona):
            raise Stop('the source profile is not parked and paused; run --rollback or investigate')
        say('result: complete')
        return 0
    if not args.preflighted:
        report(source, plan, state, selected, other, untagged, bad, 'apply')
    code = verdict(plan, reasons, args.accept_warnings, 'apply', quiet=args.preflighted)
    if code:
        return code
    profile = source.profile
    owner = (args.persona, profile)

    say('step 1: park the source profile and pause its jobs')
    paused = pause_source(source, args.persona, 'Held while the Haven import copies this profile to a persona.')
    say(f'  paused {paused} job(s); the source stays paused until you roll back')
    checkpoint('after-pause')
    deadline = time.monotonic() + args.claim_wait
    while source_claims(source):
        if time.monotonic() > deadline:
            raise Stop('a source job is still running; the source stays paused. Run --apply again '
                       'when it finishes, or --rollback')
        time.sleep(1)
    pause_source(source, args.persona, 'Held while the Haven import copies this profile to a persona.')

    profiles_fd = open_dir_at(persona_fd, 'profiles', create=(0o700, uid, gid))
    stage_name = f'.import-{profile}'
    try:
        if state in ('empty', 'staging'):
            say('step 2: copy the profile into the persona (inside its encrypted directory)')
            remove_tree_at(profiles_fd, stage_name)
            doc, jobs = source.jobs()
            persona_docs = []
            for job in jobs:
                if not isinstance(job, dict):
                    continue
                job = json.loads(json.dumps(job))
                for claim in ('fire_claim', 'run_claim'):
                    job.pop(claim, None)
                restore_prior(job)
                if is_runnable(job):
                    apply_pause(job, owner, 'inert', 'Held by the Haven import until the source is verified paused.')
                persona_docs.append(job)
            overrides = {}
            if source.jobs_file is not None:
                overrides['cron/jobs.json'] = dump_jobs(doc, persona_docs)
            env_raw = read_at(source.pdir, '.env') or b''
            if plan.env_copy:
                text = env_raw.decode('utf-8', 'replace')
                if text and not text.endswith('\n'):
                    text += '\n'
                text += ''.join(line + '\n' for _, line in sorted(plan.env_copy.items()))
                overrides['.env'] = text.encode('utf-8')
            if plan.root_auth_copy:
                auth = dict(plan.profile_auth) or {'version': plan.root_auth.get('version', 1)}
                for section, values in plan.root_auth_copy.items():
                    merged = dict(auth.get(section) or {})
                    for provider, value in values.items():
                        merged.setdefault(provider, value)
                    auth[section] = merged
                auth.setdefault('providers', {})
                overrides['auth.json'] = (json.dumps(auth, indent=2) + '\n').encode('utf-8')
            os.mkdir(stage_name, 0o700, dir_fd=profiles_fd)
            stage = os.open(stage_name, O_DIR, dir_fd=profiles_fd)
            try:
                chown_fd(stage, uid, gid, f'profiles/{stage_name}/', 0o700)
                Source.current = source
                copier = Copier(uid, gid, overrides)
                copier.copy_dir(source.pdir, stage)
                add_missing_overrides(stage, copier)
                checkpoint('after-copy')
                say('step 3: verify the copy')
                verify_stage(stage, copier, uid, gid)
                create_file_at(stage, MARKER_NAME, (json.dumps({
                    'version': 1, 'state': 'inert', 'profile': profile, 'at': now_iso(),
                    'jobs': len(persona_docs)}, indent=2) + '\n').encode(), uid, gid, 0o600)
            finally:
                os.close(stage)
            if len(persona_docs) != len(jobs):
                raise Stop('job count mismatch after the copy')
            say(f'  copied {len(copier.files) + len(copier.dbs)} file(s), {copier.dirs} folder(s), '
                f'{copier.bytes} byte(s); {len(copier.dbs)} database(s) by SQLite backup')
            for category, count in sorted(copier.skipped.items()):
                say(f'  not copied: {count} {category}')
            os.rename(stage_name, profile, src_dir_fd=profiles_fd, dst_dir_fd=profiles_fd)
            checkpoint('after-rename')
        else:
            say('step 2: the copy from an earlier run is kept; verifying it')
        # Chats outside the profile: only those tagged for this profile.
        say('step 4: copy the WebUI chats tagged for this profile')
        copied = copy_sessions(source, persona_fd, selected, uid, gid)
        say(f'  copied {copied} chat(s); the WebUI rebuilds its index when the persona starts')
        checkpoint('after-sessions')
    finally:
        os.close(profiles_fd)

    say('step 5: check the source is still parked and paused, then resume the copy')
    pause_source(source, args.persona, 'Held while the Haven import copies this profile to a persona.')
    if not source_is_quiet(source, args.persona):
        raise Stop('the source profile is not paused; the copy stays paused')
    checkpoint('before-activate')
    jobs_file, cron = persona_jobs(persona_fd, profile, uid, gid)
    try:
        with jobs_file.locked():
            doc, jobs, _ = jobs_file.read()
            active = 0
            for job in jobs:
                if isinstance(job, dict) and isinstance(job.get('haven_import'), dict):
                    restore_prior(job)
                    active += 1
            jobs_file.write(doc, jobs)
    finally:
        os.close(cron)
    set_marker(persona_fd, profile, uid, gid, 'active', {'jobs': len(jobs)})
    checkpoint('after-activate')
    say(f'  resumed {active} job(s) in the persona; {len(jobs)} job(s) in total')
    say('result: imported (the shared profile stays parked and paused until you delete it)')
    return 0


def copy_sessions(source, persona_fd, selected, uid, gid):
    if not selected:
        return 0
    sdir = open_dir_at(source.root, 'webui', 'sessions')
    dst = open_dir_at(persona_fd, 'webui', 'sessions', create=(0o700, uid, gid))
    try:
        for sid in selected:
            data = read_at(sdir, f'{sid}.json')
            if data is None:
                raise Stop('a chat disappeared while it was copied; run the import again')
            create_file_at(dst, f'{sid}.json', data, uid, gid, 0o600, label=f'webui/sessions/{sid}.json')
        with contextlib.suppress(FileNotFoundError):
            os.unlink('_index.json', dir_fd=dst)
        names = {f'{sid}.json' for sid in selected}
        if not names <= set(os.listdir(dst)):
            raise Stop('not every chat reached the persona')
    finally:
        os.close(sdir)
        os.close(dst)
    return len(selected)


def do_rollback(args, source, persona_fd):
    uid, gid, profile = args.uid, args.gid, source.profile
    say('persona-import: rollback')
    persona_has = False
    with contextlib.suppress(FileNotFoundError):
        os.close(persona_profile_dir(persona_fd, profile))
        persona_has = True
    paused = 0
    if persona_has:
        say('step 1: pause the copy first')
        jobs_file, cron = persona_jobs(persona_fd, profile, uid, gid)
        try:
            with jobs_file.locked():
                doc, jobs, _ = jobs_file.read()
                for job in jobs:
                    if isinstance(job, dict) and is_runnable(job):
                        apply_pause(job, (args.persona, profile), 'rolled-back',
                                    'Paused by the Haven import rollback.')
                        paused += 1
                jobs_file.write(doc, jobs)
                _, after, _ = jobs_file.read()
        finally:
            os.close(cron)
        if any(isinstance(j, dict) and is_runnable(j) for j in after):
            raise Stop('a persona job is still runnable; the source stays paused')
        pdir = persona_profile_dir(persona_fd, profile)
        try:
            create_file_at(pdir, PARK_NAME, PARK_TEXT % args.persona.encode(), uid, gid, 0o600)
        finally:
            os.close(pdir)
        set_marker(persona_fd, profile, uid, gid, 'rolled-back')
        say(f'  paused {paused} job(s) in the persona and parked its profile')
    checkpoint('after-rollback-pause')
    say('step 2: resume the source profile')
    if source.parked() not in (None, args.persona):
        raise Stop('the source profile was parked by something else; leaving it alone')
    resumed = resume_source(source, args.persona)
    say(f'  resumed {resumed} job(s) in the shared Hermes and removed its park marker')
    say('result: rolled back. The persona is stopped and its copy is paused and parked.')
    return 0


def main(argv):
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('mode', choices=('check', 'apply', 'rollback'))
    parser.add_argument('--hermes-data', required=True)
    parser.add_argument('--persona-data', required=True)
    parser.add_argument('--persona', required=True)
    parser.add_argument('--profile', required=True)
    parser.add_argument('--uid', type=int, required=True)
    parser.add_argument('--gid', type=int, required=True)
    parser.add_argument('--stack-env', default='')
    parser.add_argument('--accept-warnings', action='store_true')
    parser.add_argument('--allow-unresolved', action='append', default=[])
    parser.add_argument('--claim-wait', type=int, default=120)
    parser.add_argument('--for-apply', action='store_true')
    parser.add_argument('--preflighted', action='store_true')
    args = parser.parse_args(argv)
    if not NAME_RE.match(args.profile) or args.profile == 'default':
        raise Stop('the profile name must be a named Hermes profile')
    os.umask(0o077)
    source = Source(args.hermes_data, args.profile)
    persona_root = open_abs_dir(args.persona_data)
    try:
        persona_fd = open_dir_at(persona_root, 'persona')
    except OSError as exc:
        raise Stop(f'the persona has no plain persona/ directory ({exc.strerror})') from None
    try:
        return {'check': do_check, 'apply': do_apply, 'rollback': do_rollback}[args.mode](args, source, persona_fd)
    finally:
        os.close(persona_fd)


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1:]))
    except Stop as stop:
        say(f'persona-import: {stop}')
        sys.exit(2)
    except (OSError, sqlite3.Error, ValueError) as exc:
        # Type and errno only: a message could carry file content.
        say(f'persona-import: failed ({type(exc).__name__}, errno {getattr(exc, "errno", "-")}); '
            f'the source stays as it is. Run --apply again or --rollback.')
        sys.exit(1)
