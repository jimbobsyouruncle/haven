#!/usr/bin/env python3
"""Delete a Hermes profile's Matrix account and what it left on the server, as root (ADR-0015, #631).

  queue NAME [--files PATH]   record that the account is to be cleaned up
  run                         try every recorded cleanup
  list                        show the unfinished ones

For the persona scripts, about every account of one persona. ARCHIVE is the
archive's directory name. These print plain lines, not JSON, and nothing when the
persona has no account:
  check                       refuse if the account record cannot be read
  archive ARCHIVE --data DIR  keep each files.txt from DIR, the persona's data
                              directory, mark the accounts as the archive's, lock them
  delete ARCHIVE              queue them all, before the data is deleted; prints tokens
  finish TOKEN...             after it: try them, "server cleanup: done" or "pending"
  restore ARCHIVE             give them back to the persona and unlock them

NAME is an account in <state>/profiles.json. PATH is that profile's
platforms/matrix/haven/files.txt, read here because it is deleted with the persona.

Every command prints one JSON line: {"ok": true, ...} or {"ok": false, "error": CODE}.
queue and each account in run and list carry:
  name, state "pending" or "done", files "read", "unread" (a path was given but the
  file was missing or unsafe, so none of its files are deleted) or "none",
  refused_files (lines not of this server, or not uploaded by the owner or the account),
  other_rooms (rooms Haven did not record: left by deactivating, never purged),
  and, while pending, listed_files still to delete and the last error (or null).
"done" is said once, after the server confirmed everything; the account then
leaves profiles.json and its name can be used again.

Other root tools load this file as a module:
  queue(server, NAME, files=None)   works with Matrix off or down; raises Refused('busy')
  run(server)                       never restarts the server or makes the service account
  pending()                         the unfinished ones; also how to test a NAME
where server is matrix-admin's Server(). Whoever connects an account must refuse a
NAME that pending() lists, and must unlock a reused one (PUT "locked": false).

<state>/cleanup/NAME.json (root, 0600) holds all a cleanup needs, so it resumes
after any interruption, without the persona's data. <state>/held/NAME.json is the
same record for an archived persona's account, whose data is then locked. run also
retries a lock or unlock that the server has not confirmed; a lock keeps the
account's device and token, so restore brings it back.
"""
import argparse
import contextlib
import importlib.util
import json
import os
import re
import stat
import sys

spec = importlib.util.spec_from_file_location(
    'haven_matrix_admin', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'matrix-admin.py'))
MA = importlib.util.module_from_spec(spec)
spec.loader.exec_module(MA)
Refused = MA.Refused

FOLDER = os.path.join(MA.STATE, 'cleanup')
HELD = os.path.join(MA.STATE, 'held')
MEDIA_ID = r'[A-Za-z0-9_-]{1,255}'
MAX_LIST_BYTES, MAX_LINES = 1024 * 1024, 10000
FIELDS = {'version', 'persona', 'profile', 'room', 'files', 'listed', 'refused', 'other_rooms', 'error', 'confirmed'}


def names(folder=FOLDER):
    try:
        found = os.listdir(folder)
    except FileNotFoundError:
        return []
    return sorted(file[:-5] for file in found if file.endswith('.json') and MA.NAME.fullmatch(file[:-5]))


def load(name, folder=FOLDER):
    """The record for NAME, or None. A damaged one refuses."""
    try:
        text = MA.root_file(os.path.join(folder, name + '.json'), 4 * MAX_LIST_BYTES)
        if text is None:
            return None
        rec = json.loads(text)
        if not (set(rec) - {'uploader'} == FIELDS and MA.NAME.fullmatch(rec.get('uploader', 'x'))
                and rec['version'] == 1 and rec['files'] in ('read', 'unread', 'none')
                and MA.HS.PERSONA_NAME.fullmatch(rec['persona']) and MA.HS.PROFILE_NAME.fullmatch(rec['profile'])
                and (rec['room'] is None or MA.ROOM.fullmatch(rec['room']))
                and all(re.fullmatch(MEDIA_ID, item) for item in rec['listed'])
                and type(rec['refused']) is int and type(rec['other_rooms']) is int
                and type(rec['confirmed']) is bool
                and (rec['error'] is None or re.fullmatch(r'[a-z_]{1,40}', rec['error']))):
            raise ValueError
        return rec
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        raise Refused('record_unreadable') from None


def store(name, rec, folder=FOLDER):
    os.makedirs(folder, mode=0o700, exist_ok=True)
    MA.save(os.path.join(folder, name + '.json'), json.dumps(rec) + '\n')


def _uploader(rec):
    """Keep whose uploads may go with the account, while the persona's owner can still be read (#684)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'persona-owner.py')
    if not os.path.exists(path):
        return
    owners = importlib.util.spec_from_file_location('haven_persona_owner', path)
    module = importlib.util.module_from_spec(owners)
    owners.loader.exec_module(module)
    with contextlib.suppress(Exception):      # unknown: only the marked owner's and the account's own go
        account = module._pin(rec['persona'], None, Refused)
        if account:      # None: the account marked as the owner's
            rec['uploader'] = account


def blank(row):
    return {'version': 1, 'persona': row['persona'], 'profile': row['profile'], 'room': None, 'files': 'none',
            'listed': [], 'refused': 0, 'other_rooms': 0, 'error': None, 'confirmed': False}


def merge(rec, read):
    """Add what one reading of files.txt found. A later failed reading takes nothing back."""
    if read is not None:
        rec.update(files='read', listed=list(dict.fromkeys(rec['listed'] + read[0])),
                   refused=max(rec['refused'], read[1]))
    elif rec['files'] == 'none':
        rec['files'] = 'unread'


def drop(name, folder):
    with contextlib.suppress(FileNotFoundError):
        os.remove(os.path.join(folder, name + '.json'))


def save_accounts(accounts):
    MA.save(os.path.join(MA.STATE, 'profiles.json'), json.dumps({'version': 1, 'accounts': accounts}) + '\n')


@contextlib.contextmanager
def waited(server):
    """The Matrix lock, after up to five minutes: a persona script must not fail because a retry is running."""
    for left in reversed(range(150)):
        try:
            with server.lock():
                yield
            return
        except Refused as error:
            if str(error) != 'busy' or not left:
                raise
        server.sleep(2)


def shown(name, rec, state='pending'):
    row = {'name': name, 'state': state, 'files': rec['files'], 'refused_files': rec['refused'],
           'other_rooms': rec['other_rooms']}
    if state == 'pending':
        row.update(listed_files=len(rec['listed']), error=rec['error'])
    return row


def read_list(path, persona, domain):
    """(media IDs, refused lines) from a files.txt the persona wrote, or None.

    The persona controls everything from its own directory down, so no link is
    followed from there and only a small, ordinary file is read.
    """
    parts, top = path.split('/'), persona + '_data'
    if not path.startswith('/') or top not in parts or any(part in ('', '.', '..') for part in parts[1:]):
        return None
    start = parts.index(top)
    try:
        fd = os.open('/'.join(parts[:start]) or '/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            for index in range(start, len(parts)):
                # O_NONBLOCK: opening a pipe must not wait for a writer.
                kind = os.O_NONBLOCK if index == len(parts) - 1 else os.O_DIRECTORY
                below = os.open(parts[index], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | kind, dir_fd=fd)
                os.close(fd)
                fd = below
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_LIST_BYTES:
                return None
            with open(fd, 'rb', closefd=False) as handle:
                data = handle.read(MAX_LIST_BYTES + 1)      # it may still be growing
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return None
    lines = data.decode('utf-8', 'replace').split('\n')
    if len(data) > MAX_LIST_BYTES or len(lines) > MAX_LINES + 1:
        return None
    wanted = re.compile('mxc://%s/(%s)' % (re.escape(domain), MEDIA_ID))
    found, refused = [], 0
    for line in filter(None, lines):
        match = wanted.fullmatch(line)
        if match:
            found.append(match[1])
        else:
            refused += 1
    return list(dict.fromkeys(found)), refused


def queue(server, name, files=None, lock=None):
    with lock or server.lock():
        admin = MA.Accounts(server)      # a damaged profiles.json refuses
        row = admin.profiles.get(name)
        if row is None:
            raise Refused('unknown_account')
        if name in (MA.ADMIN, admin.owner()):
            raise Refused('not_a_persona_account')
        rec = load(name)
        if rec is None:      # what an archive kept, if it did; there "confirmed" was about the lock
            rec = dict(load(name, HELD) or blank(row), confirmed=False, error=None)
        rec['room'] = row.get('room', rec['room'])
        if 'archive' not in row:      # a live persona of that name may be another one
            _uploader(rec)
        if files is not None:
            domain = server.facts().get('name')
            if not domain:
                raise Refused('matrix_off')
            merge(rec, read_list(files, rec['persona'], domain))
        store(name, rec)
        drop(name, HELD)
        return shown(name, rec)


def media(admin, path):
    """What the server holds about one file, or None once it has none."""
    status, body = admin.server.call('GET', path)
    if status == 404 and body.get('errcode') == 'M_NOT_FOUND':      # not just any 404
        return None
    if status != 200 or not isinstance(body.get('media_info'), dict):
        raise Refused('server_error')
    return body['media_info']


def delete_listed(admin, name, rec):
    """The listed files, each only if the owner or this account uploaded it."""
    if not rec['listed']:
        return
    owner = admin.owner()
    if owner is None:
        raise Refused('owner_not_set')      # keep the list: nobody can be refused for good yet
    allowed = {admin.server.user_id(rec.get('uploader', owner)), admin.server.user_id(name)}
    domain = MA.segment(admin.server.facts()['name'])
    done = 0
    try:
        for media_id in list(rec['listed']):
            path = '/_synapse/admin/v1/media/%s/%s' % (domain, media_id)
            found = media(admin, path)
            if found is not None and found.get('user_id') in allowed:
                admin.ask('DELETE', path)
                if media(admin, path) is not None:
                    raise Refused('file_left')
            elif found is not None:
                rec['refused'] += 1
            rec['listed'].remove(media_id)
            done += 1
            if done % 50 == 0:      # a long list goes on where it stopped
                store(name, rec)
    finally:
        store(name, rec)


def clean_up(admin, name, rec):
    """Every step can be repeated. Returns only when the server confirms there is nothing left."""
    found = admin.find(name)
    # The record is Haven's own, but a mistake in it must not cost a person their account.
    if found is not None and (found.get('admin') or name == admin.owner()):
        raise Refused('not_a_persona_account')
    room = rec['room']
    if room and any(row.get('room') == room for other, row in admin.profiles.items() if other != name):
        raise Refused('room_shared')
    user_v1 = admin.path('/_synapse/admin/v1/users/', name)
    user_v2 = admin.path('/_synapse/admin/v2/users/', name)
    if found is not None:
        if not found.get('deactivated'):
            admin.ask('PUT', user_v2, {'locked': True})      # never "user_type": it marks a persona account
        devices = list(admin.device_rows(name))
        if devices:
            admin.ask('POST', user_v2 + '/delete_devices', {'devices': devices})
        # Counted before deactivating, which leaves every room.
        joined = admin.ask('GET', user_v1 + '/memberships').get('memberships', {})
        others = sum(1 for other, how in joined.items() if other != room and how in ('join', 'invite', 'knock'))
        rec['other_rooms'] = max(rec['other_rooms'], others)
        store(name, rec)
    if room:
        tasks = admin.deletions(room)
        running = [task['delete_id'] for task in tasks if task['status'] in ('scheduled', 'active')]
        statuses = {task['status'] for task in tasks}
        # A failed purge can leave a room that no longer answers for its state.
        if running or admin.room(room) is not None or ('failed' in statuses and 'complete' not in statuses):
            admin.purge(room, running[0] if running else None, block=True)
    if found is not None:
        for _ in range(MAX_LINES):
            if not admin.ask('DELETE', user_v1 + '/media?limit=100').get('total'):
                break
    delete_listed(admin, name, rec)
    if found is not None:
        if not found.get('deactivated'):
            # Without "erase", which would stop the name being used again.
            admin.ask('POST', admin.path('/_synapse/admin/v1/deactivate/', name), {'erase': False})
        # Verify, from the server's answers, before anything is forgotten.
        if not (admin.find(name) or {}).get('deactivated'):
            raise Refused('still_active')
        if admin.device_rows(name):
            raise Refused('devices_left')
        if admin.ask('GET', user_v1 + '/media?limit=1').get('total') != 0:
            raise Refused('uploads_left')
    if room and admin.room(room) is not None:
        raise Refused('room_left')


def forget(name, rec):
    """A confirmed cleanup: the account leaves profiles.json, then its entry goes."""
    accounts = MA.profile_accounts()
    if accounts.pop(name, None) is not None:
        save_accounts(accounts)
    drop(name, HELD)
    os.remove(os.path.join(FOLDER, name + '.json'))


def reach(server):
    """A server that answers, with a token. Never a restart or a new service account."""
    server.ready()
    if server.facts().get('health') != 'healthy':
        raise Refused('not_healthy')
    server.token()


def reason(error):
    """The fixed word for a failure, so one account never stops the others and no traceback shows."""
    if isinstance(error, Refused):
        return str(error)
    return 'store_unavailable' if isinstance(error, MA.HS.Refusal) else 'internal'


def attempt(server, name, lock=None):
    with lock or server.lock():
        rec = load(name)
        if rec is None:
            return None
        try:
            if not rec['confirmed']:
                reach(server)
                clean_up(MA.Groups(server), name, rec)
                rec.update(confirmed=True, error=None)
                store(name, rec)
            forget(name, rec)
            return shown(name, rec, 'done')
        except Exception as error:  # noqa: BLE001
            rec['error'] = reason(error)
        store(name, rec)
        return shown(name, rec)


def settle(server, name, lock=None):
    """Lock an archived persona's account, or unlock a restored one's, as profiles.json says.

    None when there is nothing to ask the server. "gone" is a restored persona whose
    account the server no longer has: it must be connected again.
    """
    with lock or server.lock():
        rec = load(name, HELD)
        if rec is None:
            return None
        row = MA.profile_accounts().get(name)
        if row is None or load(name):      # the account is being cleaned up instead
            drop(name, HELD)
            return None
        wanted = 'archive' in row
        if wanted and rec['confirmed']:
            return None
        state, error = 'done', None
        try:
            reach(server)
            admin = MA.Accounts(server)
            found = admin.find(name)
            if found is not None and not found.get('deactivated'):
                if found.get('admin') or name == admin.owner():
                    raise Refused('not_a_persona_account')
                admin.ask('PUT', admin.path('/_synapse/admin/v2/users/', name), {'locked': wanted})
                if bool((admin.find(name) or {}).get('locked')) != wanted:
                    raise Refused('not_confirmed_by_server')
            elif not wanted:
                state = 'gone'
        except Exception as caught:  # noqa: BLE001
            state, error = 'pending', reason(caught)
        if wanted or state == 'pending':
            store(name, dict(rec, confirmed=state == 'done', error=error), HELD)
        else:
            drop(name, HELD)
        return {'name': name, 'state': state, 'lock': 'locked' if wanted else 'unlocked', 'error': error}


def hold(server, archive, data):
    """Archive: keep what a later delete needs, give the accounts to the archive, lock them."""
    persona = MA.ARCHIVE.fullmatch(archive)[1]
    with waited(server):
        accounts = MA.profile_accounts()
        chosen = sorted(name for name, row in accounts.items()
                        if row['persona'] == persona and row.get('archive', archive) == archive)
        if not chosen:
            return []
        try:
            domain = server.facts().get('name')
        except Refused:
            domain = None
        unread = 0
        for name in chosen:
            row = accounts[name]
            row['archive'] = archive
            if load(name):
                continue
            rec = load(name, HELD) or blank(row)
            rec['room'] = row.get('room', rec['room'])
            _uploader(rec)
            home = data + '/persona' + ('' if row['profile'] == 'default' else '/profiles/' + row['profile'])
            merge(rec, read_list(home + '/platforms/matrix/haven/files.txt', persona, domain) if domain else None)
            unread += rec['files'] == 'unread'
            store(name, dict(rec, confirmed=False), HELD)      # before the mark, so it is never missing
        save_accounts(accounts)
    failed = [row for name in chosen if (row := settle(server, name, waited(server))) and row['state'] == 'pending']
    return ['matrix accounts: %s (accounts=%d unread=%d)' % (
        'lock pending, retried while Matrix is on' if failed else 'locked', len(chosen), unread)]


def discard(server, archive):
    """Delete: queue every account of the archive. Returns what finish needs to report."""
    with waited(server):
        chosen = sorted(name for name, row in MA.profile_accounts().items() if row.get('archive') == archive)
    rows = [queue(server, name, lock=waited(server)) for name in chosen]
    return [' '.join('%s:%s:%d' % (row['name'], row['files'], row['refused_files']) for row in rows)] if rows else []


def finish(server, tokens):
    """Try the queued cleanups and say how they went, without ever calling one done early."""
    state, unread, refused, others = 'done', 0, 0, 0
    for token in tokens:
        match = re.fullmatch(r'([a-z][a-z0-9._-]{0,31}):(read|unread|none):([0-9]{1,6})', token)
        if not match:
            raise Refused('usage')
        try:
            # None: the timer finished it meanwhile.
            row = attempt(server, match[1], waited(server)) or {'state': 'done'}
        except Refused:
            row = {'state': 'pending'}
        if row['state'] != 'done':
            state = 'pending'
        unread += row.get('files', match[2]) == 'unread'
        refused += max(int(match[3]), row.get('refused_files', 0))
        others += row.get('other_rooms', 0)
    return ['server cleanup: %s (accounts=%d unread=%d refused_files=%d other_rooms=%d)' % (
        state, len(tokens), unread, refused, others)]


def unhold(server, archive):
    """Restore: the archive's accounts are the persona's again, and unlocked."""
    persona = MA.ARCHIVE.fullmatch(archive)[1]
    with waited(server):
        accounts = MA.profile_accounts()
        chosen = sorted(name for name, row in accounts.items() if row['persona'] == persona and (
            row.get('archive') == archive or ('archive' not in row and load(name, HELD))))
        for name in chosen:
            if accounts[name].pop('archive', None) and not load(name):
                store(name, dict(load(name, HELD) or blank(accounts[name]), confirmed=False), HELD)
        if chosen:
            save_accounts(accounts)
    rows = [row for name in chosen if (row := settle(server, name, waited(server)))]
    if not rows:
        return []
    gone = [row['name'] for row in rows if row['state'] == 'gone']
    lines = ['matrix accounts: %s (accounts=%d)' % (
        'unlock pending, retried while Matrix is on' if any(row['state'] == 'pending' for row in rows)
        else 'unlocked', len(rows) - len(gone))]
    return lines + ['matrix accounts: connect again: %s' % ' '.join(gone)] * bool(gone)


def run(server):
    rows = []
    for name in names():      # none: no command is run at all
        try:
            row = attempt(server, name)
        except Refused as error:
            row = {'name': name, 'state': 'pending', 'error': str(error)}
        if row:
            rows.append(row)
    for name in names(HELD):      # a confirmed lock runs no command either
        try:
            row = settle(server, name)
        except Refused as error:
            row = {'name': name, 'state': 'pending', 'error': str(error)}
        if row:
            rows.append(row)
    return rows


def pending():
    return [shown(name, rec) for name in names() if (rec := load(name))]


def locks():
    """Locks and unlocks the server has not confirmed."""
    accounts = MA.profile_accounts()
    return [{'name': name, 'lock': 'locked' if 'archive' in accounts[name] else 'unlocked', 'error': rec['error']}
            for name in names(HELD) if name in accounts and (rec := load(name, HELD))
            and not ('archive' in accounts[name] and rec['confirmed'])]


def main(argv=None, server=None):
    class Parser(argparse.ArgumentParser):
        def error(self, message):      # argparse would echo the arguments
            raise Refused('usage')

    try:
        parser = Parser(prog='matrix-cleanup.py', add_help=False, allow_abbrev=False)
        parser.add_argument('command', choices=('queue', 'run', 'list', 'check', 'archive', 'delete', 'finish',
                                                'restore'))
        parser.add_argument('name', nargs='*')
        parser.add_argument('--files')
        parser.add_argument('--data')
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
        command, given = args.command, args.name
        wanted = 0 if command in ('run', 'list', 'check') else 1
        if ((len(given) != wanted and not (command == 'finish' and given))
                or (args.files is not None and command != 'queue') or (args.data is not None) != (command == 'archive')
                or (command in ('archive', 'delete', 'restore') and not MA.ARCHIVE.fullmatch(given[0]))):
            raise Refused('usage')
        if os.geteuid() != 0 and not MA.TEST:
            raise Refused('not_root')
        server = server or MA.Server()
        if command == 'queue':
            result = queue(server, given[0], args.files)
        elif command == 'run':
            result = {'accounts': run(server)}
        elif command == 'list':
            waiting = locks()
            result = {'accounts': pending(), **({'locks': waiting} if waiting else {})}
        else:      # for the persona scripts: plain lines
            if command == 'check':
                MA.profile_accounts()
                lines = []
            elif command == 'archive':
                lines = hold(server, given[0], args.data)
            else:
                lines = {'delete': discard, 'restore': unhold}.get(command, finish)(
                    server, given if command == 'finish' else given[0])
            for line in lines:
                print(line)
            return 0
        result, code = dict(result, ok=True), 0
    except Refused as error:
        result, code = {'ok': False, 'error': str(error)}, 1
    except KeyboardInterrupt:
        result, code = {'ok': False, 'error': 'interrupted'}, 1
    except Exception:  # noqa: BLE001 - never a traceback, which could show values
        result, code = {'ok': False, 'error': 'internal'}, 1
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == '__main__':
    sys.excepthook = lambda *_: None
    sys.exit(main())
