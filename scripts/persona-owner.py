#!/usr/bin/env python3
"""Every persona's owner, as root on the host (ADR-0016, #684).

    sudo ./scripts/persona-owner.py assign NAME       give every persona without an owner to the
                                                      owner of Haven, NAME in Kanidm; asks first
    sudo ./scripts/persona-owner.py status
    sudo ./scripts/persona-owner.py link NAME ACCOUNT      a person's own Matrix account
    sudo ./scripts/persona-owner.py move PERSONA NAME      propose; nothing changes yet
    sudo ./scripts/persona-owner.py accept PERSONA CURRENT_OWNER [--restart]
    sudo ./scripts/persona-owner.py cancel PERSONA

The admin agent runs these for the console, with the user ID it checked (#686):
`grant PERSONA OWNER_ID HOURS` and `end PERSONA` (admin access, 24 hours at
most), `accept-by PERSONA OWNER_ID [--restart]` and `limit USER_ID N` (how many
personas a standard user may have; <state>'s folder holds limits.json).

The persona scripts use `map`, doctor uses `check` and the agent uses `first`.

The owner is a PERSONA_OWNER line with Kanidm's permanent user ID in the
persona's root-owned declaration. A missing or malformed one means nobody.
<state> holds the owner of Haven, other people's Matrix accounts and proposed
moves (root, 0600). <map> says for each persona hostname who owns it, and who
the owner of Haven is; the auth service may only read it and decides by it (#685).
apps.json beside it lists each persona's apps for the hub (#691).

Beside <state> are three records (#687), root only: ended.json says when each person's sessions
were last ended, resets.json who reset whose sign-in or Matrix password until they are told, and
relinks.json a changed Matrix account that its person has not accepted yet, and locks.json the
Matrix accounts Haven locked when it disabled their person. The first two, and
who has a change to accept, are published for the auth service as sessions.json beside <map>.
"""
import contextlib
import fcntl
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TEST = os.environ.get('HAVEN_OWNER_TEST') == '1'
STATE = (TEST and os.environ.get('HAVEN_OWNER_STATE')) or '/etc/haven/owners/state.json'
MAP = (TEST and os.environ.get('HAVEN_OWNER_MAP')) or '/etc/haven/access/map.json'
TTY = (TEST and os.environ.get('HAVEN_OWNER_TTY')) or '/dev/tty'
DECLARATIONS = os.environ.get('HAVEN_PERSONA_DECLARATIONS') or '/etc/haven/personas'
ROOT = os.geteuid() if TEST else 0
AUTH_GID = 10002                        # the auth container's group (#683)
GRANT_SECONDS = 24 * 3600
PERSONAS = 3                            # ADR-0016: a standard user's personas that are not archived
UUID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')
PERSONA = re.compile(r'[a-z][a-z0-9-]{0,25}')
ACCOUNT = re.compile(r'[a-z][a-z0-9._-]{0,31}')
ARCHIVE = re.compile(r'([a-z][a-z0-9-]{0,25})-[0-9]{8}T[0-9]{6}Z')
OWNER_LINE = re.compile(rb'(?m)^PERSONA_OWNER=(.*)$')
APPS_LINE = re.compile(rb'(?m)^PERSONA_APPS=([a-z0-9,-]*)$')


_Refused = type('_Refused', (Exception,), {})      # a fixed message, never a value


def _load_module(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _read(path, limit):
    """A small regular file that only root can change, following no link; None if there is none."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as handle:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != ROOT or info.st_mode & 0o022
                or info.st_nlink != 1 or info.st_size > limit):
            raise ValueError('not a root-controlled file')
        return handle.read(limit)


def _write(path, data, mode, uid, gid):
    handle, temporary = tempfile.mkstemp(prefix='.new.', suffix='.tmp', dir=os.path.dirname(path))
    try:
        with os.fdopen(handle, 'wb') as out:
            if os.geteuid() == 0:
                os.fchown(out.fileno(), uid, gid)
            os.fchmod(out.fileno(), mode)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.remove(temporary)
    folder = os.open(os.path.dirname(path), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(folder)
    finally:
        os.close(folder)


def _state():
    """The record, or None before the owner of Haven is recorded. A damaged one refuses."""
    try:
        text = _read(STATE, 256 * 1024)
        if text is None:
            return None
        data = json.loads(text)
        people, moves = data['people'], data['moves']
        if not (set(data) == {'version', 'first', 'people', 'moves', 'grants'} and data['version'] == 1
                and UUID.fullmatch(data['first']) and isinstance(data['grants'], dict)
                and all(UUID.fullmatch(who) and ACCOUNT.fullmatch(account) for who, account in people.items())
                and all(PERSONA.fullmatch(name) and set(move) == {'from', 'to', 'name'}
                        and UUID.fullmatch(move['from']) and UUID.fullmatch(move['to'])
                        and ACCOUNT.fullmatch(move['name']) for name, move in moves.items())):
            raise ValueError
        return data
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise _Refused(f'{STATE} cannot be read safely') from None


def _save(data):
    os.makedirs(os.path.dirname(STATE), mode=0o700, exist_ok=True)
    _write(STATE, (json.dumps(data, sort_keys=True) + '\n').encode(), 0o600, 0, 0)


ENDED, RESETS, RELINKS, LOCKS = 'ended.json', 'resets.json', 'relinks.json', 'locks.json'
REMOVALS = 'removals.json'      # people whose removal is not confirmed yet
EARLIER = 'earlier.json'        # Matrix accounts a person had before a change they accepted
UNTIDIED = 'tidy.json'          # people being deleted whose records are not cleared yet
MOST_NOTICES = 10                       # for one person; the oldest go first


def _records(name, good):
    """One of the records beside the state, {user: value}. A damaged one refuses."""
    path = os.path.join(os.path.dirname(STATE), name)
    try:
        text = _read(path, 256 * 1024)
        data = json.loads(text) if text else {}
        if not all(UUID.fullmatch(who) and good(value) for who, value in data.items()):
            raise ValueError
        return data
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise _Refused(f'{path} cannot be read safely') from None


def _keep(name, data):
    os.makedirs(os.path.dirname(STATE), mode=0o700, exist_ok=True)
    _write(os.path.join(os.path.dirname(STATE), name), (json.dumps(data, sort_keys=True) + '\n').encode(), 0o600, 0, 0)


def _ended():
    return _records(ENDED, lambda at: type(at) is int)


def _resets():
    """{user: [{by, name, at, what}]}. The first release of #687 kept one {by, at} for each user."""
    found = _records(RESETS, lambda value: all(
        UUID.fullmatch(row['by']) and type(row['at']) is int
        for row in (value if isinstance(value, list) else [value])))
    return {who: value if isinstance(value, list) else [value] for who, value in found.items()}


def _relinks():
    return _records(RELINKS, lambda account: ACCOUNT.fullmatch(account))


def _locks():
    return _records(LOCKS, lambda account: ACCOUNT.fullmatch(account))


def _removals():
    return _records(REMOVALS, lambda account: ACCOUNT.fullmatch(account))


def _earlier():
    return _records(EARLIER, lambda accounts: isinstance(accounts, list)
                    and all(ACCOUNT.fullmatch(account) for account in accounts))


def _untidied():
    return _records(UNTIDIED, lambda at: type(at) is int)


def _lock_matrix(uid, lock):
    """Lock a disabled person's linked account, or unlock one that Haven locked. Their link alone
    says which account is theirs; the server must confirm, and a run can be repeated."""
    if lock not in ('lock', 'unlock') or not UUID.fullmatch(uid):
        raise _Refused('usage')
    with _apply_lock():
        data, locked = _required(), _locks()
        account = data['people'].get(uid) if lock == 'lock' else locked.get(uid)
        if account is None:
            print('No account to change.')
            return
        admin = _load_module('haven_matrix_admin', 'matrix-admin.py')
        try:
            server = admin.Server()
            server.ready()
            with server.lock():
                accounts = admin.Accounts(server)
                found = accounts.target(account)
                if lock == 'lock':
                    if found.get('locked') and uid not in locked:
                        print('Already locked, not by Haven.')
                        return
                    locked[uid] = account       # first, so that an interrupted lock is still undone
                    _keep(LOCKS, locked)
                accounts.enable(account, lock == 'unlock')
                if bool((accounts.find(account) or {}).get('locked')) != (lock == 'lock'):
                    raise _Refused('Matrix did not confirm it')
        except admin.Refused as error:
            if lock == 'unlock' and str(error) in ('removed_account', 'unknown_account'):
                pass
            else:
                raise _Refused(f'Matrix did not confirm it: {error}') from None
        if lock == 'unlock':
            del locked[uid]
            _keep(LOCKS, locked)
    print('Locked.' if lock == 'lock' else 'Unlocked.')


def _map_folder(config):
    folder = os.path.dirname(MAP)
    group = int(config['base']) + AUTH_GID
    # Only root and the login service's group enter. `install -d` repairs an existing folder too.
    owned = ['-o', '0', '-g', str(group)] if os.geteuid() == 0 else []
    subprocess.run(['install', '-d', *owned, '-m', '0750', folder], check=True, capture_output=True)
    return folder, group


def _publish_sessions():
    """What the auth service needs of the records (#687): when sessions ended, and what to tell whom."""
    folder, group = _map_folder(_settings())
    notices = {who: [{'at': row['at'], 'name': str(row.get('name') or ''), 'what': row.get('what') or 'sign-in'}
                     for row in rows] for who, rows in _resets().items()}
    text = json.dumps({'version': 1, 'ended': _ended(), 'notices': notices, 'links': _relinks()}, sort_keys=True)
    _write(os.path.join(folder, 'sessions.json'), (text + '\n').encode(), 0o640, 0, group)


def _limits():
    """{user ID: how many personas}. Beside the record, so that an older release still reads that one."""
    text = _read(os.path.join(os.path.dirname(STATE), 'limits.json'), 256 * 1024)
    limits = json.loads(text) if text else {}
    if not all(UUID.fullmatch(who) and type(most) is int and 0 <= most <= 20 for who, most in limits.items()):
        raise ValueError('damaged limits')
    return limits


def _limit(who):
    return _limits().get(who, PERSONAS)


def _owner(path):
    """The owner in one declaration: its ID, None without the line, False if unreadable or malformed."""
    try:
        data = _read(path, 4096)
    except (OSError, ValueError):
        return False
    found = OWNER_LINE.findall(data or b'')
    if not found:
        return None if data is not None else False
    text = found[0].decode('ascii', 'replace')
    return text if len(found) == 1 and UUID.fullmatch(text) else False


def _set_owner(path, owner):
    info = os.lstat(path)
    data = _read(path, 4096)
    lines = [line for line in data.splitlines() if not line.startswith(b'PERSONA_OWNER=')]
    text = b'\n'.join(lines + [b'PERSONA_OWNER=' + owner.encode()]) + b'\n'
    if len(text) > 1024:      # the admin agent reads no more
        raise _Refused(f'{path} would become too long')
    # The temporary name never ends in .env, so nothing takes it for a declaration.
    _write(path, text, stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid)


def _live():
    """{persona: path} of the declared personas."""
    try:
        info = os.lstat(DECLARATIONS)
        names = os.listdir(DECLARATIONS)
    except FileNotFoundError:
        return {}
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != ROOT or info.st_mode & 0o022:
        raise _Refused(f'{DECLARATIONS} must be a root-controlled directory')
    return {name[:-4]: os.path.join(DECLARATIONS, name) for name in sorted(names)
            if name.endswith('.env') and PERSONA.fullmatch(name[:-4])}


def _settings():
    kanidm = _load_module('haven_kanidm', 'kanidm.py')
    try:
        return kanidm._settings()
    except kanidm.Refused as error:
        raise _Refused(str(error)) from None


def _archived():
    """{archive name: its declaration}. Only root writes below the archive directory."""
    top = os.path.join(_settings()['data'], 'persona-archive')
    try:
        names = os.listdir(top)
    except FileNotFoundError:
        return {}
    found = {}
    for name in sorted(names):
        match, folder = ARCHIVE.fullmatch(name), os.path.join(top, name)
        if not match:
            continue
        info = os.lstat(folder)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != ROOT or info.st_mode & 0o077:
            raise _Refused(f'{folder} must be a root-only directory')
        path = os.path.join(folder, match[1] + '.env')
        if any(os.path.lexists(os.path.join(folder, mark)) for mark in ('.archiving', '.restoring')):
            raise _Refused(f'{folder} is unfinished. Finish that archive or restore first')
        if os.path.lexists(path):
            found[name] = path
    return found


def _person(name):
    """(permanent ID, Haven groups) of a Kanidm account, over its internal API."""
    kanidm = _load_module('haven_kanidm', 'kanidm.py')
    if not kanidm.NAME.fullmatch(name) or kanidm.RESERVED.fullmatch(name):
        raise _Refused('a name is lowercase letters, digits, - or _, and not a built-in one')
    try:
        with kanidm._lock([kanidm.TOOL_LOCK], 'another kanidm command is running'):
            tool = kanidm._connect()
            tool.api.wait(10)
            token = (tool.store.get(*kanidm.RECORD) or {}).get('value')
            if not token:
                raise _Refused('no Kanidm token yet. Run: sudo ./scripts/kanidm.py setup')
            entry = tool.api.call('GET', f'/v1/person/{name}', token)
    except kanidm.Refused as error:
        raise _Refused(str(error)) from None
    if entry is None:
        raise _Refused(f'Kanidm has no person {name}')
    attrs = entry.get('attrs', {})
    uid = (attrs.get('uuid') or [''])[0]
    if attrs.get('name') != [name] or not UUID.fullmatch(uid):
        raise _Refused('Kanidm did not give a usable account')
    groups = {group.split('@')[0] for group in attrs.get('memberof', [])}
    return uid, groups & {kanidm.ADMINS, kanidm.USERS}


def _confirm(question, word):
    try:
        with open(TTY, encoding='utf-8') as terminal:
            print(f'{question}\nType {word} to go on: ', end='', file=sys.stderr, flush=True)
            if terminal.readline().strip() == word:
                return
    except OSError:
        raise _Refused('run this in a terminal') from None
    raise _Refused('not confirmed. Nothing was changed')


def _routes():
    """{app: hostname label} of every reviewed persona app, whether or not a persona runs it."""
    check = _load_module('haven_persona_app_check', 'persona-app-check.py')
    apps = [path.name for path in check.APPS_DIR.iterdir() if (path / 'route').exists()]
    return {app: route[0] for app, route in check.routes(apps, '100').items()}


def _apps(path, labels):
    """The hostname labels of the apps one declaration enables; none if it cannot be read."""
    try:
        found = APPS_LINE.search(_read(path, 4096) or b'')
    except (OSError, ValueError):
        return []
    return [labels[app] for app in found[1].decode().split(',') if app in labels] if found else []


def _grant(data, persona, owner, now):
    """The end of a running grant its owner made, of 24 hours at most. Anything else is no grant."""
    row = data['grants'].get(persona) if data else None
    if (owner and isinstance(row, dict) and set(row) == {'by', 'from', 'until'} and row['by'] == owner
            and type(row['from']) is int and type(row['until']) is int
            and row['from'] <= now < row['until'] <= row['from'] + GRANT_SECONDS):
        return {'until': row['until']}
    return None


def _write_map():
    """Write the map anew. If that fails there is no map, which refuses everything, never an old one.

    Beside it, apps.json says which apps each persona has, for the hub's list (#691). It opens
    nothing. A file of its own, because an older release refuses a map with anything new in it."""
    folder = os.path.dirname(MAP)
    apps_file = os.path.join(folder, 'apps.json')
    os.makedirs(folder, exist_ok=True)
    lock = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            config = _settings()
            _folder, group = _map_folder(config)
            _publish_sessions()
            domain, hosts, apps = config['domain'], {}, {}
            data, now, labels = _state(), int(time.time()), _routes()
            for persona, path in _live().items() if domain else ():
                owner = _owner(path) or None
                row = {'persona': persona, 'owner': owner}
                grant = _grant(data, persona, owner, now)
                if grant:
                    row['grant'] = grant
                hosts.update({f'{persona}-{label}.{domain}': row for label in sorted(labels.values())})
                apps[persona] = _apps(path, labels)
            first = data['first'] if data else None      # the password login is theirs
            text = json.dumps({'version': 2, 'owner': first, 'hosts': hosts}, sort_keys=True) + '\n'
            listed = json.dumps({'version': 1, 'apps': apps}, sort_keys=True) + '\n'
            _write(apps_file, listed.encode(), 0o640, 0, group)
            _write(MAP, text.encode(), 0o640, 0, group)
        except BaseException:
            for path in (MAP, apps_file):
                with contextlib.suppress(FileNotFoundError):
                    os.remove(path)
            raise
    finally:
        os.close(lock)


@contextlib.contextmanager
def _apply_lock():
    """One persona change at a time, as the admin agent and deploy take it."""
    secrets = _load_module('haven_secrets', 'haven-secrets.py')
    try:
        with secrets.apply_lock():
            yield
    except secrets.Busy:
        raise _Refused('another persona change is running. Try again when it ends') from None


def _pin(persona, marked, refused):
    """The Matrix account the persona obeys: its owner's. `marked` is the account marked as the owner's in
    matrix-admin.py, which stays the one of the owner of Haven."""
    try:
        data = _state()
    except _Refused:
        raise refused('record_unreadable') from None
    owner = _owner(os.path.join(DECLARATIONS, persona + '.env')) if persona in _live() else None
    if data is None and owner is None:
        return marked      # no owners yet: one account for all of Haven, as before
    if data is None or not owner:
        raise refused('no_owner')
    if owner == data['first']:
        return marked
    account = data['people'].get(owner)
    if not account or account == marked:
        raise refused('no_linked_account')
    return account


def _linked():
    data = _state()
    return set(data['people'].values()) if data else set()


def _everything():
    """[(label, path, owner)] of every live and archived persona."""
    rows = [(f'persona {name}', path) for name, path in _live().items()]
    rows += [(f'archive {name}', path) for name, path in _archived().items()]
    return [(label, path, _owner(path)) for label, path in rows]


def _required():
    data = _state()
    if data is None:
        raise _Refused('personas have no owners yet. Run: sudo ./scripts/persona-owner.py assign NAME')
    return data


def _declared(persona):
    path = _live().get(persona)
    if not path:
        raise _Refused('no declared persona has that name')
    owner = _owner(path)
    if not owner:
        raise _Refused('that persona has no readable owner. An admin cannot take it over with a move')
    return path, owner


def _assign(name):
    uid, groups = _person(name)
    if 'haven_admins' not in groups:
        raise _Refused(f'{name} is not a Haven admin')

    def look():
        data = _state()
        if data and data['first'] != uid:
            raise _Refused('another person is recorded as the owner of Haven. Nothing was changed')
        rows = _everything()
        return data, [row for row in rows if row[2] is None], [row for row in rows if row[2] is False]

    data, todo, broken = look()
    for label, _path, _none in broken:
        print(f'{label}: its owner line is malformed or unreadable. Left as it is.')
    if todo or data is None:
        personas = [row[0] for row in todo if row[0].startswith('persona ')]
        print(f'Person: {name} (user ID {uid})\nPersonas to give them: {len(personas)}\n'
              f'Archives to give them: {len(todo) - len(personas)}')
        for label, _path, _none in todo:
            print(f'  {label}')
        sys.stdout.flush()
        _confirm(f'{name} becomes the owner of Haven and of these.', name)
        with _apply_lock():
            data, now, _broken = look()
            if now != todo:
                raise _Refused('the personas changed meanwhile. Run the command again')
            for _label, path, _none in todo:
                _set_owner(path, uid)
            if data is None:
                _save({'version': 1, 'first': uid, 'people': {}, 'moves': {}, 'grants': {}})
        print('Done. No persona was restarted and no Matrix pairing changed.')
    else:
        print('Every persona and archive already has an owner. Nothing changed.')
    _write_map()


def _status():
    data = _state()
    print(f'owner of Haven: {data["first"] if data else "not assigned yet"}')
    for label, _path, owner in _everything():
        print(f'{label}: {owner or ("no owner" if owner is None else "MALFORMED owner")}')
    for who, account in sorted(data['people'].items()) if data else ():
        print(f'Matrix account of {who}: {account}')
    for persona, move in sorted(data['moves'].items()) if data else ():
        print(f'proposed move of {persona} to {move["name"]}: waiting for its owner')


def _check():
    """For doctor: 0 all have an owner, 1 names those that do not, 3 not assigned yet."""
    rows = _everything()
    if _state() is None and all(owner is None for _label, _path, owner in rows):
        return 3
    bad = [label for label, _path, owner in rows if not owner]
    if _state() is None:
        bad.append('the record of the owner of Haven')
    print(', '.join(bad))
    return 1 if bad else 0


def _link(name, account):
    uid, groups = _person(name)
    if not groups:
        raise _Refused(f'{name} is not a Haven person')
    admin = _load_module('haven_matrix_admin', 'matrix-admin.py')
    with _apply_lock():
        data = _required()
        if uid == data['first']:
            raise _Refused('the owner of Haven uses the account marked as theirs under Accounts')
        if uid in _removals():
            raise _Refused(f'the removal of {name} is unfinished')
        if data['people'].get(uid) == account:
            print('Already linked.')
            return
        _free(admin, data, uid, account)
        if uid in data['people']:       # a change is theirs to accept (ADR-0016)
            pending = _relinks()
            pending[uid] = account
            _keep(RELINKS, pending)
            _publish_sessions()
            print(f'Proposed: {name} must accept {account} before anything changes.')
            return
        data['people'][uid] = account
        _save(data)
    print(f'{account} is now the Matrix account of {name}.')


def _free(admin, data, uid, account):
    """Refuse an account that is not an active person's, or is already somebody's. One that somebody
    else had before stays theirs: they know its password, and removing them erases it."""
    earlier = [held for who, accounts_held in _earlier().items() if who != uid for held in accounts_held]
    try:
        accounts = admin.Accounts(admin.Server())
        accounts.target(account, change=False)
        if account in (accounts.owner(), *data['people'].values(), *earlier):
            raise _Refused('that account is another person\'s')
    except admin.Refused as error:
        raise _Refused(f'Matrix refused that account: {error}') from None


def _answer_link(uid, answer, seen, restart):
    """The person's own answer to a changed Matrix link. `uid` is theirs, from their signed statement,
    and `seen` the account their page showed: an answer is for that one only."""
    if answer not in ('yes', 'no') or not UUID.fullmatch(uid):
        raise _Refused('usage')
    with _apply_lock():
        data, pending = _required(), _relinks()
        account = pending.pop(uid, None)
        if account is None:
            raise _Refused('no changed Matrix account is waiting for you')
        if account != seen:
            raise _Refused(f'{seen} is no longer the one waiting for you. Look at the new one and answer again')
        if answer == 'yes':
            _free(_load_module('haven_matrix_admin', 'matrix-admin.py'), data, uid, account)
            # Their personas obey the old account until the pairing is ended; the new one needs a new code.
            for persona, path in sorted(_live().items()):
                if _owner(path) == uid:
                    _release_matrix(persona, restart)
            # Recorded before the link moves, so that removing them still erases the old account.
            earlier, old = _earlier(), data['people'].get(uid)
            held = [each for each in dict.fromkeys([*earlier.get(uid, []), old]) if each and each != account]
            if held:
                earlier[uid] = held
            else:
                earlier.pop(uid, None)
            _keep(EARLIER, earlier)
            data['people'][uid] = account
            _save(data)
        _keep(RELINKS, pending)
        _publish_sessions()
    print('Accepted. Connect your personas to Matrix again.' if answer == 'yes' else 'Declined. Nothing changed.')


def _move(persona, name):
    uid, groups = _person(name)
    if not groups:
        raise _Refused(f'{name} is not a Haven person')
    with _apply_lock():
        data = _required()
        _path, owner = _declared(persona)
        if uid == owner:
            raise _Refused(f'{name} already owns it')
        data['moves'][persona] = {'from': owner, 'to': uid, 'name': name}
        _save(data)
    print(f'Proposed. Nothing has changed. Only its current owner may agree, with:\n'
          f'  sudo ./scripts/persona-owner.py accept {persona} THEIR_NAME --restart')


def _release_matrix(persona, restart):
    """End the persona's Matrix pairings (persona-matrix.py). Without an account record there are none."""
    if not os.path.lexists(os.path.join(_load_module('haven_matrix_record', 'matrix_record.py').STATE,
                                        'profiles.json')):
        return
    matrix = _load_module('haven_persona_matrix', 'persona-matrix.py')
    try:
        matrix.Connect(matrix.MA.Server(), matrix.Host())._release(persona, restart)
    except (matrix.Refused, matrix.HS.Busy, matrix.HS.Refusal) as error:
        hint = ' (add --restart)' if str(error) == 'restart_needed' else ''
        raise _Refused(f'the Matrix pairing could not be ended: {error}{hint}. The owner is unchanged') from None


def _set_limit(who, most):
    if not UUID.fullmatch(who) or not re.fullmatch(r'1?[0-9]|20', most):
        raise _Refused('use a user ID and a number from 0 to 20')
    with _apply_lock():
        limits = dict(_limits(), **{who: int(most)})
        folder = os.path.dirname(STATE)
        os.makedirs(folder, mode=0o700, exist_ok=True)
        _write(os.path.join(folder, 'limits.json'), (json.dumps(limits, sort_keys=True) + '\n').encode(), 0o600, 0, 0)


def _give_access(persona, uid, hours):
    """The owner lets admins open the persona. A new grant replaces a running one; nothing renews itself."""
    if not re.fullmatch(r'[1-9]|1[0-9]|2[0-4]', hours):
        raise _Refused('a grant lasts 1 to 24 hours')
    with _apply_lock():
        data = _required()
        _path, owner = _declared(persona)
        if uid != owner:
            raise _Refused('only the owner of a persona can grant access to it')
        now = int(time.time())
        data['grants'][persona] = {'by': owner, 'from': now, 'until': now + int(hours) * 3600}
        _save(data)
    _write_map()


def _end_access(persona):
    with _apply_lock():
        data = _required()
        data['grants'].pop(persona, None)
        _save(data)
    _write_map()


def _accept_by(persona, uid, restart):
    _accept(persona, uid, restart, checked=True)


def _accept(persona, current, restart, checked=False):
    """`current` is the owner's Kanidm name, or with `checked` the ID the admin agent took from their
    signed statement, after the owner typed the persona's name in the console."""
    uid = current if checked else _person(current)[0]

    def look():
        data = _required()
        move = data['moves'].get(persona)
        path, owner = _declared(persona)
        if not move or move['from'] != owner:
            raise _Refused('no move of that persona is proposed')
        if uid != owner:
            raise _Refused(f'{current} does not own that persona. Only its owner can accept')
        return data, move, path

    _data, move, _path = look()
    target, groups = _person(move['name'])
    if target != move['to'] or not groups:
        raise _Refused('the new owner\'s account changed. Propose the move again')
    if 'haven_admins' not in groups and sum(
            1 for path in _live().values() if _owner(path) == target) >= _limit(target):
        raise _Refused('the new owner already has as many personas as they may have')
    if not checked:
        _confirm(f'{current} gives {persona}, with its chats and files, to {move["name"]}. Only go on if '
                 f'{current} agrees. This ends its Matrix pairing.', persona)
    with _apply_lock():
        data, now, path = look()
        if now != move:
            raise _Refused('the proposed move changed. Run the command again')
        _release_matrix(persona, restart)
        # No map while the owner changes: an interrupted move refuses everyone, never lets the old owner in.
        with contextlib.suppress(FileNotFoundError):
            os.remove(MAP)
        _set_owner(path, move['to'])
        del data['moves'][persona]
        data['grants'].pop(persona, None)
        _save(data)
    _write_map()
    print(f'{persona} now belongs to {move["name"]}. Connecting Matrix again needs their account and a new code.')


def _cancel(persona):
    with _apply_lock():
        data = _required()
        if not data['moves'].pop(persona, None):
            raise _Refused('no move of that persona is proposed')
        _save(data)
    print('Cancelled.')


def _main(argv):
    os.umask(0o077)
    commands = {'assign': (_assign, 1), 'status': (_status, 0), 'check': (_check, 0), 'link': (_link, 2),
                'move': (_move, 2), 'accept': (_accept, 2), 'cancel': (_cancel, 1), 'map': (_write_map, 0),
                'grant': (_give_access, 3), 'end': (_end_access, 1), 'accept-by': (_accept_by, 2),
                'limit': (_set_limit, 2), 'answer-link': (_answer_link, 3),
                'lock-matrix': (lambda uid: _lock_matrix(uid, 'lock'), 1),
                'unlock-matrix': (lambda uid: _lock_matrix(uid, 'unlock'), 1),
                'first': (lambda: print((_state() or {}).get('first', '')), 0)}
    accepting = argv[:1] in (['accept'], ['accept-by'], ['answer-link'])
    restart = accepting and argv[-1] == '--restart'
    words = argv[1:-1] if restart else argv[1:]
    try:
        if os.geteuid() != ROOT:
            raise _Refused('run as root')
        if not argv or argv[0] not in commands or len(words) != commands[argv[0]][1]:
            raise _Refused('usage: persona-owner.py assign NAME | status | link NAME ACCOUNT | move PERSONA NAME '
                           '| accept PERSONA CURRENT_OWNER [--restart] | cancel PERSONA')
        if accepting:
            words = [*words, restart]
        return commands[argv[0]][0](*words) or 0
    except _Refused as error:
        print(f'persona-owner: {error}', file=sys.stderr)
    except KeyboardInterrupt:
        print('persona-owner: interrupted', file=sys.stderr)
    except Exception as error:  # noqa: BLE001 - the type only: a message could quote a secret
        print(f'persona-owner: failed: {type(error).__name__}', file=sys.stderr)
    return 2


if __name__ == '__main__':
    sys.exit(_main(sys.argv[1:]))
