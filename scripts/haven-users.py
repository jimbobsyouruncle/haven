#!/usr/bin/env python3
"""The people who can sign in, as root on the host, for the admin agent (ADR-0016, "Managing users", #687).

  list                     who there is, and whether anything can be changed
  ready                    only the latter
  invite NAME admin|user   create the person and print a one-time setup link
  reset ID                 remove their passkeys, password and code; a new setup link
  note-matrix ACCOUNT      before the Matrix password of another person's account is reset
  role ID admin|user
  disable ID | enable ID
  remove ID NAME           their Matrix data first, then the person; refused while they own
                           a persona or an archive
  remove-start ID NAME     disable them and record the removal, before it is carried out
  plan ID                  what removing them would erase; reads only

ID is Kanidm's permanent user ID. Names can change and be reused. `--by ID`, which the
agent puts first, is the signed-in admin: they must still be one, and not disabled.

The Kanidm part is kanidm.py, loaded as a module, with the service token it stored.
Every command prints one JSON line: {"ok": true, ...} or {"ok": false, "error": CODE}.
A setup link is in that line once and nowhere else: never in a log, an argument or the
environment. Reset, disable, remove and a changed role end the person's Haven sessions at
once; whoever reset another person's sign-in is told to them at their next one. Nothing changes while Haven asks for its old password or Kanidm is silent.
Linking a Matrix account and the persona limit stay in persona-owner.py.
"""
import contextlib
import datetime
import importlib.util
import io
import json
import os
import re
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


K = _load('haven_kanidm', 'kanidm.py')
O = _load('haven_persona_owner', 'persona-owner.py')

GROUPS = {'admin': K.ADMINS, 'user': K.USERS}
BUILT_IN = '00000000-0000-0000-0000-'      # Kanidm's own accounts. They are never touched.
GONE = '1970-01-01T00:00:00+00:00'
MOST = 200
LINK = re.compile(r'https://id\.[a-z0-9.-]+/ui/reset\?token=[A-Za-z0-9._~-]+')


class Refused(Exception):
    """Carries one of the fixed codes, never text from Kanidm."""


def clean(text):
    """A name someone chose: bounded, without control or direction characters."""
    return ''.join(c for c in text if c.isprintable())[:64] if isinstance(text, str) else ''


def _past(values):
    """Whether an account_expire has passed. One that cannot be read counts as passed."""
    if not values:
        return False
    try:
        return datetime.datetime.fromisoformat(values[0].replace('Z', '+00:00')).timestamp() <= time.time()
    except (ValueError, TypeError, AttributeError, OverflowError):
        return True


def connect():
    """(tool, service token), or the reason nothing can be changed."""
    if not K._enabled() or not K._recorded_domain():
        raise Refused('kanidm_off')
    if not K._signed_in_through_kanidm():
        raise Refused('password_login')
    try:
        tool = K._connect()
        tool.api.wait(5)
    except K.Refused:
        raise Refused('not_answering') from None
    token = (tool.store.get(*K.RECORD) or {}).get('value')
    if not token or not tool._token_works(token):
        raise Refused('no_token')
    return tool, token


class Users:
    def __init__(self, tool, token, by=None):
        self.tool, self.token, self.by = tool, token, by

    def call(self, method, path, body=None):
        return self.tool.api.call(method, path, self.token, body)

    def _row(self, entry):
        """One person from Kanidm's answer, or None for a built-in or unreadable one."""
        attrs = (entry or {}).get('attrs', {})
        user, name = (attrs.get('uuid') or [''])[0], (attrs.get('name') or [''])[0]
        if not O.UUID.fullmatch(user) or user.startswith(BUILT_IN) or not clean(name):
            return None
        groups = {group.split('@')[0] for group in attrs.get('memberof', [])}
        return {'user': user, 'name': name, 'disabled': _past(attrs.get('account_expire')),
                'role': 'admin' if K.ADMINS in groups else 'user' if K.USERS in groups else 'none'}

    def _ready(self, ident):
        """Whether they have set up a sign-in: True, False, or None if it cannot be read.

        Each caller reads None as the safer answer.
        """
        return self.tool.has_sign_in(self.call, ident)

    def people(self):
        found = self.call('GET', '/v1/person') or []
        return [row for row in map(self._row, found) if row]

    def person(self, user):
        if not O.UUID.fullmatch(user):
            raise Refused('unknown_person')
        row = self._row(self.call('GET', f'/v1/person/{user}'))
        if not row or row['user'] != user:
            raise Refused('unknown_person')
        return row

    def actor(self):
        """The signed-in admin, asked again: a session may be up to a minute behind a change."""
        if self.by is None:
            return
        try:
            row = self.person(self.by)
        except Refused:
            raise Refused('not_admin') from None
        if row['role'] != 'admin' or row['disabled']:
            raise Refused('not_admin')

    def keep_an_admin(self, row):
        """Another enabled admin who can sign in must stay."""
        if row['role'] == 'admin' and not any(
                other['role'] == 'admin' and not other['disabled'] and other['user'] != row['user']
                and self._ready(other['user']) is True for other in self.people()):
            raise Refused('last_admin')

    @staticmethod
    def owner_of_haven():
        return (O._state() or {}).get('first')

    def listing(self):
        data = O._state()
        try:
            held = [owner for _label, _path, owner in O._everything()]
        except O._Refused:      # an unfinished archive: the list still shows
            held = None
        limits, rows, proposed, locked = O._limits(), self.people(), O._relinks(), O._locks()
        removals = O._removals()
        for row in rows:
            row.update(name=clean(row['name']), ready=self._ready(row['user']) is not False,
                       owner_of_haven=bool(data) and data['first'] == row['user'],
                       owns=None if held is None else held.count(row['user']),
                       limit=limits.get(row['user'], O.PERSONAS),
                       matrix=data['people'].get(row['user']) if data else None,
                       proposed=proposed.get(row['user']), locked_by_haven=row['user'] in locked,
                       removing=row['user'] in removals)
        rows.sort(key=lambda row: row['name'])
        return {'people': rows[:MOST], 'truncated': len(rows) > MOST, 'assigned': bool(data)}

    def _end(self, user):
        """End their Haven sessions: the auth service refuses any sign-in made up to now."""
        try:
            ended = O._ended()
            ended[user] = int(time.time())
            O._keep(O.ENDED, ended)
            O._publish_sessions()
        except Exception:  # noqa: BLE001 - the change is made: say what is not
            raise Refused('not_ended') from None

    def _note(self, user, what):
        """Kept until they dismiss it, whatever happens to their role meanwhile."""
        if self.by is None or self.by == user:
            return
        resets = O._resets()
        row = {'by': self.by, 'name': clean(self.person(self.by)['name']), 'at': int(time.time()), 'what': what}
        resets[user] = (resets.get(user, []) + [row])[-O.MOST_NOTICES:]
        O._keep(O.RESETS, resets)
        O._publish_sessions()

    def note_matrix(self, account):
        data = O._state()
        people = dict(data['people']) if data else {}
        if data:        # the owner of Haven's is the one marked under Matrix, Accounts
            try:
                admin = O._load_module('haven_matrix_admin', 'matrix-admin.py')
                marked = admin.Accounts(admin.Server()).owner()
            except Exception:      # then nobody can say whom to tell, and nothing may be changed
                raise Refused('owner_unknown') from None
            if marked:
                people[data['first']] = marked
        for user, name in people.items():
            if name == account:
                self._note(user, 'Matrix password')
        return {}

    def _record(self, event, row, **more):
        K._record(event, 'success', account=row['name'], user_id=row['user'], by=self.by, **more)

    def _link(self, name):
        """A setup link, one hour: kanidm.py makes it and records that one was made."""
        shown = io.StringIO()
        self.tool.setup_link(self.token, name, shown)
        found = LINK.search(shown.getvalue())
        if not found:
            raise Refused('no_link')
        return found[0]

    def invite(self, name, role):
        if not K.NAME.fullmatch(name) or K.RESERVED.fullmatch(name):
            raise Refused('bad_name')
        row = self._row(self.call('GET', f'/v1/person/{name}'))
        # A setup link for the owner of Haven's account goes to nobody else.
        if row and self.by not in (None, row['user']) and row['user'] == self.owner_of_haven():
            raise Refused('owner_of_haven')
        if row and row['user'] in O._removals():
            raise Refused('removing')
        # Run again after it stopped part way: only someone who never set up a sign-in is finished.
        if row and (self._ready(name) is not False or row['disabled'] or row['role'] not in ('none', role)):
            raise Refused('exists')
        existed = bool(row)
        if not row:
            try:
                self.call('POST', '/v1/person', {'attrs': {'name': [name], 'displayname': [name]}})
            except K.Refused:
                raise Refused('name_taken') from None
            row = self._row(self.call('GET', f'/v1/person/{name}'))
            if not row:
                raise Refused('not_confirmed')
            self._record('account_created', row)
        if row['role'] == 'none':
            self.call('POST', f'/v1/group/{GROUPS[role]}/_attr/member', [name])
            self._record('role_changed', row, role=GROUPS[role])
        link = self._link(name)
        if existed:     # a second link for an account that was there already
            self._note(row['user'], 'sign-in')
        data = O._state()
        return {'user': row['user'], 'name': name, 'link': link,
                'matrix': data['people'].get(row['user']) if data else None}

    def reset(self, user):
        row = self.person(user)
        other = self.by is not None and self.by != user
        if other and user == self.owner_of_haven():
            raise Refused('owner_of_haven')
        # Until they use the link they cannot sign in, so another admin who can must stay.
        if self._ready(user) is not False:
            try:
                self.keep_an_admin(row)
            except Refused:
                raise Refused('reset_last_admin') from None
        self._note(user, 'sign-in')     # before anything is removed, and before anyone sees the link
        self._remove_credentials(user)
        self._end(user)
        link = self._link(row['name'])
        return {'user': user, 'name': clean(row['name']), 'link': link, 'admin': row['role'] == 'admin'}

    def _remove_credentials(self, user):
        """A lost key, password or code stops working, and Kanidm ends the sessions made with it."""
        try:
            for attribute in ('passkeys', 'attested_passkeys', 'primary_credential'):
                self.call('DELETE', f'/v1/person/{user}/_attr/{attribute}')
        except K.Refused:
            raise Refused('not_removed') from None
        if self._ready(user) is not False:
            raise Refused('not_removed')

    def role(self, user, role):
        row = self.person(user)
        if row['role'] == role:
            return {'changed': False}
        if role != 'admin':
            if user == self.owner_of_haven():
                raise Refused('owner_of_haven')
            self.keep_an_admin(row)
        # Admin is taken away first and given first: an interrupted change never leaves extra access.
        steps = [('DELETE', K.ADMINS), ('POST', K.USERS)] if role == 'user' else \
            [('POST', K.ADMINS), ('DELETE', K.USERS)]
        for method, group in steps:
            self.call(method, f'/v1/group/{group}/_attr/member', [row['name']])
        self._record('role_changed', row, role=GROUPS[role])
        self._end(user)
        return {'changed': True, 'admin': row['role'] == 'admin'}

    def disable(self, user):
        row = self.person(user)
        if user == self.owner_of_haven():
            raise Refused('owner_of_haven')
        self.keep_an_admin(row)
        self.call('PUT', f'/v1/person/{user}/_attr/account_expire', [GONE])
        self._record('account_disabled', row)
        self._end(user)
        return {'changed': True, 'admin': row['role'] == 'admin'}

    def enable(self, user):
        row = self.person(user)
        self.call('DELETE', f'/v1/person/{user}/_attr/account_expire')
        self._record('account_enabled', row)
        return {'changed': True}

    def _removable(self, user):
        row = self.person(user)
        if user == self.owner_of_haven():
            raise Refused('owner_of_haven')
        self.keep_an_admin(row)
        owners = [owner for _label, _path, owner in O._everything()]
        if user in owners:
            raise Refused('owns')
        if False in owners:      # an unreadable owner line may be theirs
            raise Refused('owner_unreadable')
        return row

    def _accounts(self, user):
        """The accounts recorded as theirs, the current one first, never one that only has their name."""
        data = O._state()
        current = O._removals().get(user) or (data['people'].get(user) if data else None)
        return list(dict.fromkeys(each for each in [current, *O._earlier().get(user, [])] if each))

    def _elses(self, user):
        """Accounts now recorded as another person's: never erased for this one."""
        data = O._state()
        return {account for records in (data['people'] if data else {}, O._relinks(), O._removals())
                for who, account in records.items() if who != user}

    def _erasure(self, command, account, also):
        try:
            tool = O._load_module('haven_matrix_erase', 'matrix-erase.py')
            return tool.run([command, account, *also], tool.MA.Server())
        except Exception as error:
            if str(error) in ('persona_account', 'owner_account'):
                raise Refused('account_taken') from None
            raise Refused('matrix_unconfirmed' if command == 'plan' else 'matrix_not_erased') from None

    def _planned(self, user):
        """(what erasing each of their accounts would remove, None), or ([], the account that may not be)."""
        accounts, elses, found = self._accounts(user), self._elses(user), []
        for account in accounts:
            if account in elses:
                return [], account
            try:
                result = self._erasure('plan', account, [each for each in accounts if each != account])
            except Refused as refused:
                if str(refused) == 'account_taken':
                    return [], account
                raise
            found.append({'account': account, **result})
        return found, None

    def plan(self, user):
        self._removable(user)
        found, taken = self._planned(user)
        return {'accounts': found, 'taken': taken}

    def remove_start(self, user, typed):
        """Everything that must hold before anything is erased, then nobody can sign in as them."""
        row = self._removable(user)
        if typed != row['name']:
            raise Refused('wrong_name')
        accounts = self._accounts(user)
        if accounts:
            if self._elses(user).intersection(accounts):
                raise Refused('account_taken')
            removals = O._removals()
            if user not in removals:
                if self._planned(user)[1]:      # Matrix answers, and every account may be erased
                    raise Refused('account_taken')
                removals[user] = accounts[0]
                O._keep(O.REMOVALS, removals)
        self.call('PUT', f'/v1/person/{user}/_attr/account_expire', [GONE])
        self._record('account_disabled', row)
        self._end(user)
        return {'changed': True, 'admin': row['role'] == 'admin'}

    def remove(self, user, typed):
        row = self._removable(user)
        if typed != row['name']:
            raise Refused('wrong_name')
        accounts = self._accounts(user)
        if accounts:
            self.remove_start(user, typed)
            for account in accounts:                # each returns only once the server confirms it
                self._erasure('erase', account, [each for each in accounts if each != account])
        # Noted before they are deleted: from then on nobody can ask for them by name, and what is
        # left of their records is cleared by `sweep` if it is not cleared here.
        untidied = O._untidied()
        untidied[user] = int(time.time())
        O._keep(O.UNTIDIED, untidied)
        try:
            self.call('DELETE', f'/v1/person/{user}')
        except K.Refused:
            if not self._gone(user):
                raise
        done = {'changed': True, 'admin': row['role'] == 'admin'}
        self._record('account_removed', row)
        return done if self._forget(user) else dict(done, untidy=True)

    def _gone(self, user):
        return self._row(self.call('GET', f'/v1/person/{user}')) is None

    def _forget(self, user):
        """Clear what is recorded of a person who is deleted. Safe to repeat; False if not all of it."""
        try:
            for name, records in ((O.RESETS, O._resets()), (O.RELINKS, O._relinks()), (O.LOCKS, O._locks()),
                                  (O.REMOVALS, O._removals()), (O.EARLIER, O._earlier())):
                if records.pop(user, None) is not None:
                    O._keep(name, records)
            limits = O._limits()
            if limits.pop(user, None) is not None:
                O._write(os.path.join(os.path.dirname(O.STATE), 'limits.json'),
                         (json.dumps(limits, sort_keys=True) + '\n').encode(), 0o600, 0, 0)
            data = O._state()
            if data and data['people'].pop(user, None):
                O._save(data)
            self._end(user)
            untidied = O._untidied()
            untidied.pop(user, None)
            O._keep(O.UNTIDIED, untidied)
        except Exception:  # noqa: BLE001 - they are deleted: say what is left, and do it next time
            return False
        return True

    def sweep(self):
        for user in O._untidied():
            if self._gone(user):
                self._forget(user)


CHANGES = {'invite': 2, 'reset': 1, 'role': 2, 'disable': 1, 'enable': 1, 'remove-start': 2, 'remove': 2, 'note-matrix': 1}


def run(argv):
    by = None
    if argv[:1] == ['--by'] and len(argv) > 2 and O.UUID.fullmatch(argv[1]):
        by, argv = argv[1], argv[2:]
    command, words = (argv[0], argv[1:]) if argv else ('', [])
    if command in ('list', 'ready') and not words:
        users = Users(*connect(), by)
        users.actor()
        if command != 'list':
            return {}
        if O._untidied():      # a removal whose records are still to be cleared, if nothing else is running
            with contextlib.suppress(Refused, O._Refused, K.Refused), O._apply_lock(), K._lock([K.TOOL_LOCK], 'busy'):
                users.sweep()
        return users.listing()
    if command == 'plan' and len(words) == 1:
        users = Users(*connect(), by)
        users.actor()
        return users.plan(words[0])
    if CHANGES.get(command) != len(words) or command in ('invite', 'role') and words[1] not in GROUPS:
        raise Refused('usage')
    # The apply lock, so that no persona changes hands meanwhile; the tool lock, so that of
    # two changes the second sees what the first left.
    with O._apply_lock(), K._lock([K.TOOL_LOCK], 'busy'):
        users = Users(*connect(), by)
        users.actor()
        with contextlib.suppress(Refused, K.Refused):
            users.sweep()
        if command not in ('remove', 'remove-start') and words[0] in O._removals():
            raise Refused('removing')
        return getattr(users, command.replace('-', '_'))(*words)


def main(argv=None):
    os.umask(0o077)
    try:
        if os.geteuid() != O.ROOT:
            raise Refused('not_root')
        result, code = dict(run(sys.argv[1:] if argv is None else argv), ok=True), 0
    except Refused as error:
        result, code = {'ok': False, 'error': str(error)}, 1
    except O._Refused as error:
        result, code = {'ok': False, 'error': 'busy' if 'is running' in str(error) else 'owner_record'}, 1
    except K.Refused as error:
        result, code = {'ok': False, 'error': 'busy' if str(error) == 'busy' else 'kanidm_refused'}, 1
    except KeyboardInterrupt:
        result, code = {'ok': False, 'error': 'interrupted'}, 1
    except Exception:  # noqa: BLE001 - never a traceback, which could show a link
        result, code = {'ok': False, 'error': 'internal'}, 1
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == '__main__':
    sys.excepthook = lambda *_: None
    sys.exit(main())
