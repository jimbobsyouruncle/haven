#!/usr/bin/env python3
"""Connect a persona's Hermes profiles to Matrix, as root on the host (ADR-0015, #631).

  list PERSONA
  add PERSONA PROFILE NAME [--restart]           connect, or connect again after disconnect
  code PERSONA PROFILE [--json-code]             show the one-time code, once
  disconnect PERSONA PROFILE [--restart]         sign out and lock; the chat and recovery key stay
  remove PERSONA PROFILE --confirm NAME [--restart]     delete the account and its chat

PROFILE is "default" or a profile made in Hermes; NAME is the Matrix account to make.
--restart agrees to interrupt the persona's running chats and tasks; without it a
command that would do so answers restart_needed and changes nothing.

Every command prints one JSON line: {"ok": true, ...} or {"ok": false, "error": CODE}.
list: profiles (profile, account, state none|adding|connected|disconnected|
cleanup_pending|missing, chat, pinned, suggested, model ok|none|unknown) and
truncated. add: name, user_id, chat, model shared|own|none|skipped|unknown.
code: shown, or with --json-code the code and expires_seconds.
disconnect: name, local. remove: the cleanup row of matrix-cleanup.py, local and
network. chat, pinned and model are the persona's own report. Run any command that
was interrupted again.

add gives a named profile the persona's own OpenRouter key (the default profile's)
only when it has neither a key nor a model provider of its own; see share_key.

Locks: the persona apply lock, then the Matrix lock inside it. The Matrix lock is
never held while Hermes is built or restarted.
"""
import argparse
import importlib.util
import json
import os
import re
import secrets
import subprocess
import sys
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MC = load('haven_matrix_cleanup', 'matrix-cleanup.py')
MA, HS, Refused = MC.MA, MC.MA.HS, MC.MA.Refused
PH = load('haven_persona_matrix_hermes', 'persona-matrix-hermes.py')
FIREWALL = load('haven_persona_firewall', 'persona-firewall.py')
GUARD = load('haven_guard', '../hermes/matrix/haven_guard.py')      # for the code's form; standard library only
OWNERS = load('haven_persona_owner', 'persona-owner.py')      # whose account a persona obeys (#684)

HOMESERVER = 'http://%s:%s' % (FIREWALL.PROXY_IP, FIREWALL.MATRIX_PORT)
MAX_ACCOUNTS, MAX_PROFILES, MAX_ENTRIES = 4, HS.MAX_PROFILES, 1000
ROOM_MARK = 'dev.haven.account'       # in the creation event, so an unrecorded room is found again
TOKEN = re.compile(r'[!#-&(-\[\]-~]{1,1024}')       # printable, no space, quote or backslash
GUARD_PATH = '/opt/hermes-agent/plugins/platforms/matrix/haven_guard.py'

# What Hermes takes as a model provider of a profile's own (hermes_cli/auth.py). GH_TOKEN is not here: Haven
# gives it to every profile.
OWN_PROVIDER = frozenset(("""
    AI_GATEWAY_API_KEY ALIBABA_CODING_PLAN_API_KEY ALIBABA_CODING_PLAN_CN_API_KEY ALIBABA_TOKEN_PLAN_API_KEY
    ALIBABA_TOKEN_PLAN_CN_API_KEY ANTHROPIC_API_KEY ANTHROPIC_TOKEN ARCEEAI_API_KEY AWS_ACCESS_KEY_ID
    AWS_BEARER_TOKEN_BEDROCK AWS_PROFILE AZURE_FOUNDRY_API_KEY CLAUDE_CODE_OAUTH_TOKEN COMMANDCODE_API_KEY
    COPILOT_GITHUB_TOKEN DASHSCOPE_API_KEY DEEPINFRA_API_KEY DEEPSEEK_API_KEY FIREWORKS_API_KEY GEMINI_API_KEY
    GLM_API_KEY GMI_API_KEY GOOGLE_API_KEY HF_TOKEN KILOCODE_API_KEY KIMI_API_KEY KIMI_CN_API_KEY
    KIMI_CODING_API_KEY LM_API_KEY META_API_KEY META_MODEL_API_KEY MINIMAX_API_KEY MINIMAX_CN_API_KEY
    MODEL_API_KEY NEBIUS_API_KEY NEBIUS_TOKEN_FACTORY_API_KEY NOVITA_API_KEY NVIDIA_API_KEY OLLAMA_API_KEY
    OPENAI_API_KEY OPENCODE_GO_API_KEY OPENCODE_ZEN_API_KEY RAMP_ROUTER_API_KEY ROUTER_API_KEY STEPFUN_API_KEY
    TOKENHUB_API_KEY TOKENPLAN_API_KEY UPSTAGE_API_KEY XAI_API_KEY XIAOMI_API_KEY ZAI_API_KEY Z_AI_API_KEY
    ACTUAL_BASE_URL ANTHROPIC_BASE_URL AZURE_FOUNDRY_BASE_URL BEDROCK_BASE_URL CUSTOM_BASE_URL GEMINI_BASE_URL
    LM_BASE_URL OLLAMA_BASE_URL OPENAI_BASE_URL
""").split())
MODEL_DECIDES = ('provider', 'default', 'model', 'base_url', 'api_key', 'api')


def _scalar(text):
    """A one-line YAML value as text ('' for none), or None for anything this reader does not follow."""
    text = text.strip()
    if text[:1] in ('"', "'"):
        match = re.fullmatch(r'(["\'])([^"\'\\]*)\1(\s+#.*)?', text)
        return match[2] if match else None
    text = re.sub(r'(^|\s)#.*', '', text).strip()
    if text in ('~', 'null', 'Null', 'NULL', '{}', '[]'):
        return ''
    return None if text[:1] in tuple('{[&*!|>%@`') else text


def model_block(config):
    """The top-level `model` entry of a config.yaml as {key: value}, or None when it is not certain. The host
    has no YAML library to rely on; Hermes writes plain block mappings, and anything else is left alone."""
    found, top, indent, child, seen = {}, None, 0, None, False
    for line in config.splitlines():
        text = line.lstrip(' ')
        depth = len(line) - len(text)
        if not text.strip() or text.startswith('#'):
            continue
        if text.startswith('\t'):
            return None
        match = re.fullmatch(r'("?\'?)([A-Za-z0-9_][A-Za-z0-9_.-]*)\1[ \t]*:(?:[ \t]+(.*))?', text.rstrip())
        if not depth:
            if match:
                top, indent, child = match[2], 0, None
                if top == 'model':
                    value = _scalar(match[3] or '')
                    if seen or value is None:
                        return None
                    seen = True
                    if value:
                        found, top = {'default': value}, 'scalar model'
            elif not (text == '---' and top is None) and not (text.startswith('- ') and top != 'model'):
                return None
        elif top == 'scalar model':
            return None
        elif top == 'model':
            indent = indent or depth
            if depth > indent and child and child not in MODEL_DECIDES:
                continue
            value = _scalar(match[3] or '') if match and depth == indent else None
            if value is None or match[2] in found:
                return None
            child, found[match[2]] = None if value else match[2], value
    return found


def _elsewhere(url):
    return bool(url) and urlsplit(url).hostname != 'openrouter.ai'


def model_setup(persona, profile):
    """(its OpenRouter key or None, whether it has a provider of its own: True, False or None for unsure).
    The persona writes these files: read as root with the env writer's checks, bounded, no link followed."""
    file = HS.EnvFile(persona.name, persona.identity, 'openrouter-persona', '' if profile == 'default' else profile)
    dfd = file._open_dir()
    try:
        texts = []
        for name in ('.env', 'config.yaml', 'auth.json'):
            file.parts = (file.parts[0], name)
            texts.append(file._read(dfd) or b'')
    finally:
        os.close(dfd)
    env = {name: '' if value.startswith('#') else value for name, value in HS.env_values(texts[0])}
    key = env.get('OPENROUTER_API_KEY') or None
    HS.SCRUB.add(key)
    own = (any(env.get(name) for name in OWN_PROVIDER) or _elsewhere(env.get('OPENROUTER_BASE_URL'))
           or env.get('HERMES_INFERENCE_PROVIDER', '').lower() not in ('', 'auto', 'openrouter'))
    # A login: env: and gh_cli pool rows only mirror variables, which were read above.
    auth = json.loads(texts[2] or b'{}')
    pool = auth.get('credential_pool') or {}
    rows = [row for entries in pool.values() for row in entries]
    own = own or bool(auth.get('active_provider') or any((auth.get('providers') or {}).values())
                      or any(not str(row.get('source', '')).startswith(('env:', 'gh_cli')) for row in rows))
    block = model_block(texts[1].decode('utf-8'))
    if block is None:
        return key, own or None
    return key, bool(own or block.get('provider', '').lower() not in ('', 'auto', 'openrouter')
                     or _elsewhere(block.get('base_url')) or block.get('api_key') or block.get('api'))


def model_word(persona, profile):
    """Whether the profile has something to answer with: 'ok', 'none' or 'unknown'. Never a value."""
    try:
        key, own = model_setup(persona, profile)
    except Exception:      # a file Haven does not read; the text is never shown
        return 'unknown'
    return 'ok' if key or own else 'unknown' if own is None else 'none'


# Runs as the persona user, inside its container or, when that is stopped, on the
# host. Root never writes in that tree. The request, token included, is on stdin.
FILES = r'''
import json, os, re, shutil, stat, sys
ask = json.load(sys.stdin)
root, profile, action = ask["root"], ask["profile"], ask["action"]
home = root if profile == "default" else os.path.join(root, "profiles", profile)
MANAGED = re.compile(rb"(\xef\xbb\xbf)?[ \t]*(export[ \t]+)?MATRIX_(ACCESS_TOKEN|HOMESERVER|USER_ID|DEVICE_ID|"
                     rb"ALLOWED_USERS|ALLOWED_ROOMS|E2EE_MODE|HOME_ROOM)[ \t]*=")
def say(word):
    print(word)
    sys.exit()
def real(path):      # no link anywhere below the Hermes root
    return os.path.realpath(path) == os.path.normpath(os.path.join(os.path.realpath(root), os.path.relpath(path, root)))
def put(path, data, mode):
    try:
        os.unlink(path + ".haven-new")
    except FileNotFoundError:
        pass
    fd = os.open(path + ".haven-new", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(fd)
    os.replace(path + ".haven-new", path)
def private(path):      # what the guard accepts as a key; anything else would stop the connection
    info = os.lstat(path)
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not info.st_mode & 0o077
            and 0 < info.st_size <= 4096)
def empty(store, keep):      # the recovery key can stay: the account's next device is signed with it
    for name in os.listdir(store) if os.path.lexists(store) else ():
        path = os.path.join(store, name)
        if name == "recovery-key" and keep and private(path):
            continue
        if stat.S_ISDIR(os.lstat(path).st_mode):
            shutil.rmtree(path)
        else:
            os.unlink(path)
    if os.path.lexists(store) and not os.listdir(store):
        os.rmdir(store)
try:
    if not (real(home) and os.path.isdir(home)):
        say("missing")
    env, store, haven = home + "/.env", home + "/platforms/matrix/store", home + "/platforms/matrix/haven"
    old, mode = b"", 0o600
    try:
        fd = os.open(env, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        pass
    else:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 262144:
                say("unsafe")
            old, mode = handle.read(262144), stat.S_IMODE(info.st_mode) & 0o644
    new = b"".join(line for line in old.splitlines(True) if not MANAGED.match(line))
    if not (real(store) and real(haven)):
        say("unsafe")
    if action == "write":
        if os.path.lexists(home + "/matrix/store"):      # the adapter would use it instead
            say("old_store")
        empty(store, ask["keep"])      # a new device needs a new key store
        os.makedirs(store, 0o700, exist_ok=True)
        os.chmod(store, 0o700)
        put(store + "/access-token", ask["token"].encode() + b"\n", 0o600)
        put(store + "/profile", profile.encode() + b"\n", 0o600)
        if new and not new.endswith((b"\n", b"\r")):
            new += b"\n"
        new += "".join("%s=%s\n" % item for item in ask["env"].items()).encode()
    if new != old:
        put(env, new, mode)
    if action != "write":
        empty(store, action == "clear")
        # A new connection needs a new code. The file list stays while the room does.
        for name in ("pin.json", "pairing.json", "synced") + (("files.txt",) if action == "purge" else ()):
            try:
                os.unlink(haven + "/" + name)
            except FileNotFoundError:
                pass
    say("ok")
except (OSError, ValueError):
    say("unsafe")
'''


def below(base, *parts):
    """A descriptor of a directory under base, following no link below it, or None."""
    fd = None
    try:
        fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        for part in parts:
            inner = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = inner
        return fd
    except OSError:
        if fd is not None:
            os.close(fd)
        return None


class Persona:
    """One declared persona on the host: who it runs as, where its profiles are and its Hermes."""

    def __init__(self, host, name):
        if name not in host.personas():
            raise Refused('unknown_persona')
        try:
            identity = host.identity(name)
        except HS.Refusal:
            raise Refused('unknown_persona') from None
        self.host, self.name, self.uid, self.gid, self.base = host, name, identity.uid, identity.gid, identity.data_dir
        self.identity = identity
        self.data = os.path.join(self.base, name + '_data')

    def parts(self, profile):
        return [self.name + '_data', 'persona'] + ([] if profile == 'default' else ['profiles', profile])

    def home(self, profile):
        return os.path.join(self.base, *self.parts(profile))

    def exists(self, profile):
        fd = below(self.base, *self.parts(profile))
        if fd is not None:
            os.close(fd)
        return fd is not None

    def profiles(self):
        """(names, truncated). The persona picks these names: only the fixed form, and a bounded number."""
        names = ['default'] if self.exists('default') else []
        fd = below(self.base, self.name + '_data', 'persona', 'profiles')
        if fd is None:
            return names, False
        found, truncated = [], False
        try:
            with os.scandir(fd) as entries:
                for count, entry in enumerate(entries):
                    if count >= MAX_ENTRIES:
                        truncated = True
                        break
                    if (entry.name != 'default' and HS.PROFILE_NAME.fullmatch(entry.name)
                            and entry.is_dir(follow_symlinks=False)):
                        found.append(entry.name)
        finally:
            os.close(fd)
        return names + sorted(found)[:MAX_PROFILES], truncated or len(found) > MAX_PROFILES

    def pinned(self, profile):
        fd = below(self.base, *self.parts(profile), 'platforms', 'matrix', 'haven')
        if fd is None:
            return False
        try:
            os.stat('pin.json', dir_fd=fd, follow_symlinks=False)
            return True
        except OSError:
            return False
        finally:
            os.close(fd)


class Host(HS.Host):
    """What this command does on the host beside the Matrix server."""

    def encryption(self, persona):
        """'encrypted', 'unencrypted' or 'locked' (persona-keys.py)."""
        result = self.run([sys.executable, '-IB', os.path.join(HERE, 'persona-keys.py'), 'status', persona.name,
                           persona.data])
        word = result.stdout.decode('ascii', 'replace').strip()
        if word not in ('encrypted', 'unencrypted', 'locked'):
            raise Refused('host_command_failed')
        return word

    def hermes(self, persona, profile):
        return PH.Hermes(persona, profile)

    def files(self, persona, profile, action, **more):
        """One word from FILES: ok, missing, unsafe or old_store."""
        cid = self.hermes(persona.name, profile).container()
        ask = dict(more, profile=profile, action=action, root='/root/.hermes' if cid else persona.home('default'))
        options = {}
        if cid:
            argv = [*PH.DOCKER, 'exec', '-i', cid, '/usr/local/bin/python3', '-I', '-B', '-c', FILES]
        else:
            argv = [sys.executable, '-I', '-B', '-c', FILES]
            if os.geteuid() == 0:
                options = {'user': persona.uid, 'group': persona.gid, 'extra_groups': []}
        try:
            done = subprocess.run(argv, input=json.dumps(ask), capture_output=True, text=True, errors='replace',
                                  timeout=120, check=False, **options)
        except (OSError, subprocess.SubprocessError):
            raise Refused('host_command_failed') from None
        word = done.stdout.strip()
        return word if done.returncode == 0 and word in ('ok', 'missing', 'unsafe', 'old_store') else 'unsafe'

    def new_code(self, persona, profile):
        hermes = self.hermes(persona, profile)
        cid = hermes.container()
        home = '/root/.hermes' + ('' if profile == 'default' else '/profiles/' + profile)
        code = cid and PH.run([*PH.DOCKER, 'exec', cid, '/usr/local/bin/python3', '-I', '-B', GUARD_PATH, 'new-code',
                               home + '/platforms/matrix/haven'])
        if not code or len(code) != 10 or not set(code) <= set(GUARD.CODE_ALPHABET):
            raise Refused('code_failed')
        return code


def _restarting(action):
    """persona-matrix-hermes.py stops the process on a failure; here that is an error code."""
    try:
        return action()
    except SystemExit:
        raise Refused('restart_failed') from None


class Connect:
    def __init__(self, server, host):
        self.server, self.host = server, host

    # --- the record, always changed under the Matrix lock ---
    def entries(self, persona):
        """The live persona's accounts. A row with "archive" belongs to an archived persona, perhaps of
        the same name: its name stays taken, and it is never shown, counted or changed here."""
        return {name: row for name, row in MA.profile_accounts().items()
                if row['persona'] == persona and 'archive' not in row}

    def entry(self, persona, profile):
        found = [(name, row) for name, row in self.entries(persona).items() if row['profile'] == profile]
        return found[0] if found else (None, None)

    def account(self, persona, profile):
        name, row = self.entry(persona, profile)
        if name is None:
            raise Refused('unknown_account')
        return name, row

    def record(self, name, **change):
        accounts = MA.profile_accounts()
        accounts[name] = dict(accounts.get(name, {}), **change)
        MA.save(os.path.join(MA.STATE, 'profiles.json'), json.dumps({'version': 1, 'accounts': accounts}) + '\n')

    def persona(self, name, profile):
        if not (HS.PERSONA_NAME.fullmatch(name) and HS.PROFILE_NAME.fullmatch(profile)):
            raise Refused('bad_profile')
        return Persona(self.host, name)

    def healthy(self):
        self.server.ready()
        return self.server.facts().get('health') == 'healthy'

    def share_key(self, persona, profile):
        """Give a named profile with neither a key nor a provider of its own the persona's OpenRouter key, the
        default profile's current one, under the apply lock. A key is never replaced or taken from another
        persona. Returns shared, own, none (no key to give), skipped (a change of the key is unfinished) or
        unknown (not certain, or not written). Never raises: the connection goes on without it."""
        try:
            key, own = model_setup(persona, profile)
            mine = HS.EnvFile(persona.name, persona.identity)
            if key:
                return 'shared' if profile != 'default' and key == mine.read_value() else 'own'
            if own is not False:
                return 'own' if own else 'unknown'
            if profile == 'default':
                return 'none'
            secret = 'openrouter-persona-' + persona.name
            entry = self.server.store.get('secret', secret) or {}
            # An unfinished rotation puts the old or the new value in place; a copy made now would be missed.
            if self.server.store.get('pending', secret) or entry.get('state') == 'deleting':
                return 'skipped'
            value = mine.read_value()
            if not value:
                return 'none'
            HS.EnvFile(persona.name, persona.identity, 'openrouter-persona', profile).replace(value, expect=None)
            return 'shared'
        except Exception:      # the text could name a file's content; the word says enough
            return 'unknown'

    # --- commands ---
    def listing(self, name):
        persona = Persona(self.host, name)
        if self.host.encryption(persona) == 'locked':
            raise Refused('persona_locked')
        found, truncated = persona.profiles()
        accounts = {row['profile']: (account, row) for account, row in self.entries(name).items()}
        rows = []
        for profile in found + sorted(set(accounts) - set(found)):
            account, row = accounts.get(profile, (None, {}))
            state = row.get('state', 'connected') if account else 'none'
            exists = persona.exists(profile)
            if account and MC.load(account):
                state = 'cleanup_pending'
            elif account and not exists:
                state = 'missing'
            suggested = name if profile == 'default' else '%s-%s' % (name, profile)
            rows.append({'profile': profile, 'account': account, 'state': state,
                         'chat': self.host.hermes(name, profile).probe() if state == 'connected' else None,
                         'pinned': exists and persona.pinned(profile),
                         'model': model_word(persona, profile) if exists else 'unknown',
                         'suggested': suggested if not account and MA.NAME.fullmatch(suggested) else None})
        return {'profiles': rows, 'truncated': truncated}

    def add(self, name, profile, account, restart):
        persona = self.persona(name, profile)
        if not MA.NAME.fullmatch(account):
            raise Refused('bad_name')
        if 'hermes' not in self.host.apps(name):
            raise Refused('no_hermes')
        with HS.apply_lock():
            if not self.healthy():
                raise Refused('not_healthy')
            encryption = self.host.encryption(persona)
            if encryption != 'encrypted':
                raise Refused('persona_locked' if encryption == 'locked' else 'persona_not_encrypted')
            if not persona.exists(profile):
                raise Refused('unknown_profile')
            hermes = self.host.hermes(name, profile)
            with self.server.lock():
                admin = MA.Groups(self.server)
                owner = OWNERS._pin(name, admin.owner(), Refused)
                if owner is None:
                    raise Refused('owner_not_set')
                mine, row = self.entry(name, profile)
                if mine not in (None, account):
                    raise Refused('profile_has_account')
                if MC.load(account):
                    raise Refused('cleanup_pending')
                if account == MA.ADMIN or (account != name and account in admin.persona_names()):
                    raise Refused('reserved_name')
                if account in (owner, admin.owner(), *OWNERS._linked()) or (mine is None and account in admin.profiles):
                    raise Refused('name_taken')
                if row and row.get('state', 'connected') == 'connected':
                    raise Refused('already_connected')
                others = [other for other in self.entries(name) if other != account and not MC.load(other)]
                if len(others) >= MAX_ACCOUNTS:
                    raise Refused('too_many_accounts')
                word = hermes.probe()
                # The persona's first account rebuilds its Hermes with the Matrix libraries.
                rebuild = not self.entries(name).keys() - {account} and (row is None or row.get('state') == 'adding')
                if not restart and word != 'stopped' and (rebuild or hermes.plan(word) == 'restart'):
                    raise Refused('restart_needed')
                admin.prepare()
                found = admin.find(account)
                if found is not None:
                    # Only an account Haven made for a persona is ever taken over.
                    ours = found.get('user_type') == 'bot' and not found.get('admin')
                    if mine is None and not found.get('deactivated'):
                        raise Refused('name_taken')
                    if not ours:
                        raise Refused('name_removed' if found.get('deactivated') else 'name_taken')
                self.record(account, persona=name, profile=profile, state='adding')
                admin.profiles = MA.profile_accounts()
                token, device = self.sign_in(admin, account, found)
                # Another account's recovery key would stop a new one from making its own.
                same = found is not None and not found.get('deactivated')
                room = self.room(admin, account, owner)
            model = self.share_key(persona, profile)      # before Hermes reads the profile
            _restarting(lambda: hermes.launch('reconcile'))
            for _ in range(30):      # a named profile is served without another restart once the gateway is up
                if profile == 'default' or hermes.probe() not in ('down', 'stopped'):
                    break
                self.server.sleep(4)
            user = self.server.user_id(account)
            self.write(persona, profile, token, same, {
                'MATRIX_HOMESERVER': HOMESERVER, 'MATRIX_USER_ID': user, 'MATRIX_DEVICE_ID': device,
                'MATRIX_ALLOWED_USERS': self.server.user_id(owner), 'MATRIX_ALLOWED_ROOMS': room,
                'MATRIX_E2EE_MODE': 'required', 'MATRIX_HOME_ROOM': room,
                # A placeholder, different for each account; the guard takes the token from the store.
                'MATRIX_ACCESS_TOKEN': 'haven-store-' + user})
            chat = _restarting(hermes.apply)
            with self.server.lock():
                self.record(account, state='connected')
        return {'name': account, 'user_id': user, 'chat': chat, 'model': model}

    def write(self, persona, profile, token, keep, env):
        word = self.host.files(persona, profile, 'write', token=token, keep=keep, env=env)
        if word != 'ok':
            raise Refused({'missing': 'unknown_profile', 'old_store': 'old_store'}.get(word, 'unsafe_files'))

    def sign_in(self, admin, account, found):
        """A token on a new device. The password is random, used once and kept nowhere."""
        password = secrets.token_urlsafe(48)
        change = {'password': password, 'locked': False}      # a lock survives removal and reuse of a name
        if found is None or found.get('deactivated'):
            change.update(user_type='bot', admin=False)      # the mark the server's rules read
            if found is not None:
                change['deactivated'] = False
        for _ in range(30):      # a new database answers 500 to a reactivation until its updates finish
            status, _body = self.server.call('PUT', admin.path('/_synapse/admin/v2/users/', account), change)
            if status != 500:
                break
            self.server.sleep(2)
        if status not in (200, 201):
            raise Refused('server_error')
        status, body = self.server.request('POST', '/_matrix/client/v3/login', {
            'type': 'm.login.password', 'password': password,
            'identifier': {'type': 'm.id.user', 'user': self.server.user_id(account)}})
        if status == 429:
            raise Refused('rate_limited')
        token, device = body.get('access_token'), body.get('device_id')
        if status != 200 or not all(isinstance(v, str) and TOKEN.fullmatch(v) for v in (token, device)):
            raise Refused('server_error')
        return token, device

    def unrecorded_room(self, admin, account):
        """A room made for this account by an add that stopped before recording it."""
        me = self.server.user_id(MA.ADMIN)
        joined = admin.ask('GET', admin.path('/_synapse/admin/v1/users/', MA.ADMIN) + '/memberships')
        for room, how in joined.get('memberships', {}).items():
            if how != 'join':
                continue
            state = admin.ask('GET', '/_synapse/admin/v1/rooms/%s/state' % MA.segment(room)).get('state', [])
            if any(event.get('type') == 'm.room.create' and event.get('sender') == me
                   and event.get('content', {}).get(ROOM_MARK) == account for event in state):
                return room
        return None

    def room(self, admin, account, owner):
        """The account's one private encrypted room, with both in it and @haven-admin out."""
        me, users = self.server.user_id(MA.ADMIN), [self.server.user_id(n) for n in (owner, account)]
        room = admin.profiles[account].get('room') or self.unrecorded_room(admin, account)
        info = room and admin.room(room)
        if not info:
            room = admin.ask('POST', '/_matrix/client/v3/createRoom', {
                'room_version': '11', 'preset': 'private_chat', 'visibility': 'private', 'invite': users,
                'creation_content': {ROOM_MARK: account},      # never the group mark of matrix-admin.py
                'power_level_content_override': {'users': {me: 100, users[0]: 100}},
                'initial_state': [
                    {'type': 'm.room.encryption', 'state_key': '', 'content': {'algorithm': 'm.megolm.v1.aes-sha2'}},
                    {'type': 'm.room.history_visibility', 'state_key': '',
                     'content': {'history_visibility': 'joined'}}]})['room_id']
        self.record(account, room=room)
        admin.profiles = MA.profile_accounts()
        info = admin.room(room)
        missing = [user for user in users if info['members'].get(user) != 'join']
        try:
            if missing and info['members'].get(me) != 'join':
                with admin.inside(room, info):
                    for user in missing:
                        admin.join(room, user)
            else:
                for user in missing:      # both join before @haven-admin leaves
                    admin.join(room, user)
        finally:
            admin.leave(room)
        return room

    def code(self, name, profile):
        persona = self.persona(name, profile)
        account, row = self.account(name, profile)
        if row.get('state', 'connected') != 'connected' or MC.load(account):
            raise Refused('not_connected')
        if not persona.exists(profile):
            raise Refused('unknown_profile')
        if self.host.hermes(name, profile).probe() != 'syncing':
            raise Refused('not_syncing')
        return self.host.new_code(name, profile)

    def sign_out(self, account):
        """Lock the account and end its logins, if the server has it."""
        admin = MA.Groups(self.server)
        admin.prepare()
        found = admin.find(account)
        if found is None or found.get('deactivated'):
            return
        if found.get('admin') or account == admin.owner():
            raise Refused('not_a_persona_account')
        path = admin.path('/_synapse/admin/v2/users/', account)
        admin.ask('PUT', path, {'locked': True})      # never "user_type"
        devices = list(admin.device_rows(account))
        if devices:
            admin.ask('POST', path + '/delete_devices', {'devices': devices})
        if admin.device_rows(account):
            raise Refused('devices_left')

    def disconnect(self, name, profile, restart):
        persona = self.persona(name, profile)
        with HS.apply_lock():
            account, _row = self.account(name, profile)
            if MC.load(account):
                raise Refused('cleanup_pending')
            hermes = self.host.hermes(name, profile)
            if not restart and hermes.probe() not in ('stopped', 'parked', 'missing'):
                raise Refused('restart_needed')
            if not self.healthy():
                raise Refused('not_healthy')
            with self.server.lock():      # the server first: removing files alone leaves it connected
                self.sign_out(account)
                self.record(account, state='disconnected')
            local = self.local(persona, profile, 'clear')
            _restarting(hermes.drop)
        return {'name': account, 'local': local}

    def _release(self, name, restart):
        """End every pairing of a persona that moves to another person (#684), under the apply lock. The old
        owner loses the room, and connecting again makes a new one and needs a new code. Every step can be
        repeated."""
        live = {account: row for account, row in self.entries(name).items() if not MC.load(account)}
        if not live:
            return
        persona = Persona(self.host, name)
        if self.host.encryption(persona) == 'locked':
            raise Refused('persona_locked')
        running = [row['profile'] for row in live.values()
                   if self.host.hermes(name, row['profile']).probe() not in ('stopped', 'parked', 'missing')]
        if running and not restart:
            raise Refused('restart_needed')
        if not self.healthy():
            raise Refused('not_healthy')
        for account, row in live.items():
            with self.server.lock():      # the server first: removing files alone leaves it connected
                self.sign_out(account)
                admin = MA.Groups(self.server)
                admin.prepare()
                room = row.get('room') or self.unrecorded_room(admin, account)
                if room:
                    self._close(admin, room)
                accounts = MA.profile_accounts()
                accounts[account].pop('room', None)
                accounts[account]['state'] = 'disconnected'
                MA.save(os.path.join(MA.STATE, 'profiles.json'), json.dumps({'version': 1, 'accounts': accounts}) + '\n')
            if self.local(persona, row['profile'], 'clear') == 'left':
                raise Refused('unsafe_files')
            _restarting(self.host.hermes(name, row['profile']).drop)

    def _close(self, admin, room):
        """Take everyone out of a persona's room and block it. Nothing is purged: phones and server keep the chat."""
        if admin.room(room) is None:
            return
        task = admin.ask('DELETE', '/_synapse/admin/v2/rooms/' + MA.segment(room),
                         {'purge': False, 'block': True})['delete_id']
        for _ in range(60):
            state = admin.ask('GET', '/_synapse/admin/v2/rooms/delete_status/' + MA.segment(task)).get('status')
            if state in ('complete', 'failed'):
                break
            self.server.sleep(2)
        info = admin.room(room)
        if state != 'complete' or (info and any(how in ('join', 'invite') for how in info['members'].values())):
            raise Refused('room_left')

    def local(self, persona, profile, action):
        """What became of the profile's own files. Never stops the server side."""
        if not persona.exists(profile):
            return 'missing'
        return 'removed' if self.host.files(persona, profile, action) == 'ok' else 'left'

    def remove(self, name, profile, confirm, restart):
        persona = self.persona(name, profile)
        with HS.apply_lock():
            account, row = self.account(name, profile)
            if confirm != account:
                raise Refused('not_confirmed')
            if self.host.encryption(persona) == 'locked':      # the file list could not be read
                raise Refused('persona_locked')
            hermes = self.host.hermes(name, profile)
            running = hermes.probe() != 'stopped'
            if running and not restart:
                raise Refused('restart_needed')
            healthy = self.healthy()
            with self.server.lock():
                if not MC.load(account):
                    if healthy:
                        self.sign_out(account)
                        if 'room' not in row:
                            room = self.unrecorded_room(MA.Groups(self.server), account)
                            if room:
                                self.record(account, room=room)
                    elif row.get('state') == 'adding' and 'room' not in row:
                        raise Refused('not_healthy')      # a room may exist that nothing names yet
                    self.record(account, state='disconnected')
            # Queued while the file list can still be read; then the persona's copies go.
            MC.queue(self.server, account, os.path.join(persona.home(profile), 'platforms/matrix/haven/files.txt'))
            local = self.local(persona, profile, 'purge')
            result = MC.attempt(self.server, account)
            done = result['state'] == 'done'
            network = 'pending' if not done else 'on_next_start'
            # Without its last account a persona is rebuilt, which restarts it anyway.
            if running and not (done and not self.entries(name)):
                _restarting(hermes.drop)
            if done and running:
                try:
                    _restarting(lambda: hermes.launch('reconcile'))
                    network = 'reapplied'
                except Refused:
                    network = 'failed'      # the account is gone; persona-reconcile.sh reapplies
        return dict(result, local=local, network=network)


def parse(argv):
    class Parser(argparse.ArgumentParser):
        def error(self, message):      # argparse would echo the arguments
            raise Refused('usage')

    parser = Parser(prog='persona-matrix.py', add_help=False, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True, parser_class=Parser)
    for command, wanted in (('list', 'persona'), ('add', 'persona profile name --restart'),
                            ('code', 'persona profile --json-code'), ('disconnect', 'persona profile --restart'),
                            ('remove', 'persona profile --confirm --restart')):
        sub = commands.add_parser(command, add_help=False, allow_abbrev=False)
        for argument in wanted.split():
            options = {}
            if argument in ('--restart', '--json-code'):
                options = {'action': 'store_true'}
            elif argument == '--confirm':
                options = {'required': True}
            sub.add_argument(argument, **options)
    return parser.parse_args(argv)


def run(args, tool):
    if args.command == 'list':
        return tool.listing(args.persona)
    if args.command == 'add':
        return tool.add(args.persona, args.profile, args.name, args.restart)
    if args.command == 'disconnect':
        return tool.disconnect(args.persona, args.profile, args.restart)
    if args.command == 'remove':
        return tool.remove(args.persona, args.profile, args.confirm, args.restart)
    if args.json_code:
        with HS.apply_lock():
            return {'code': tool.code(args.persona, args.profile), 'expires_seconds': GUARD.CODE_SECONDS}
    # The terminal is opened first: a code that cannot be shown is never made.
    try:
        terminal = open((MA.TEST and os.environ.get('HAVEN_MATRIX_TTY')) or '/dev/tty', 'w', encoding='ascii')
    except OSError:
        raise Refused('no_terminal') from None
    with terminal, HS.apply_lock():
        code = tool.code(args.persona, args.profile)
        terminal.write('One-time code (10 minutes, send it in the chat): %s\n' % code)
    return {'shown': 'terminal'}


def main(argv=None, server=None, host=None):
    try:
        args = parse(sys.argv[1:] if argv is None else argv)
        if os.geteuid() != 0 and not MA.TEST:
            raise Refused('not_root')
        result, code = dict(run(args, Connect(server or MA.Server(), host or Host())), ok=True), 0
    except Refused as error:
        result, code = {'ok': False, 'error': str(error)}, 1
        if str(error) == 'restart_needed' and sys.stderr.isatty():
            print("This restarts the persona's Hermes and interrupts its running chats and tasks. "
                  'Run it again with --restart to go on.', file=sys.stderr)
    except HS.Busy:
        result, code = {'ok': False, 'error': 'busy'}, 1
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
