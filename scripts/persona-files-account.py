#!/usr/bin/env python3
"""The file browser's local account, and the old readable copies of its password (#695).

People open a persona's file browser with their Haven sign-in, so nobody needs
its `admin` password. The account still has to exist: FileBrowser 2.1.1 prints a
generated password when it starts a database with no user and password sign-in
on, which an earlier release would. So before the container starts, `admin` gets
a random password that is thrown away. This also replaces the old password.
Only when that worked are the readable copies removed, so a run that stops part
way is simply run again.

  start DATA PERSONA   before the files app starts. Acts when there is a readable
                       copy or no files container is running.
  clean DATA PERSONA   for one persona that has a readable copy (restore).
  sweep DATA           every persona and every unencrypted archive that has one.
                       A running files app is left alone: its start does it. A
                       locked persona is only reported: it cannot be opened, so
                       it is cleaned after its unlock.
  check DATA           name every persona or archive that still has one. Exit 3
                       when the only thing to report is a locked persona.

A paused (the nightly backup) or restarting files container counts as live and
nothing is changed. No lock keeps a backup and a reconcile apart.

Run as root. The password goes to FileBrowser on standard input and nowhere else.
Nothing this prints holds a password, and FileBrowser's output is discarded.
"""
import fcntl
import os
import re
import secrets
import stat
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, '..', 'persona-apps', 'files')
DOCKER = ['docker', '--host', 'unix:///var/run/docker.sock']
PERSONA = re.compile(r'[a-z][a-z0-9-]{0,25}')
# `<name>_data` also belongs to shared services. persona-keys.py refuses these names as personas.
RESERVED = {'backup', 'deploy', 'hermes', 'ollama', 'webui'}
ARCHIVE = re.compile(r'([a-z][a-z0-9-]{0,25})-[0-9]{8}T[0-9]{6}Z')
IMAGE = re.compile(r'^\s*image:\s*(\S+@sha256:[0-9a-f]{64})\s*$', re.M)
# The record and the rendered configuration, and staging files a crash left behind.
# The provisioner (DATA lock) and the console's password change (apply lock) stage
# under `.new.` too. A start by hand holds no apply lock, so only a staging file
# too old to belong to a running change is counted.
COPIES = ('files-admin-password', 'files-config.yaml')
STAGED, STALE = '.new.', 3600
LIVE = ('running', 'paused', 'restarting')
TIMEOUT = 180


class Failed(Exception):
    """A refusal with a message that is safe to print."""


def _open_dir(path, parent=None):
    """An open descriptor of a real directory, never through a link; None when absent."""
    try:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    except FileNotFoundError:
        return None
    except OSError:
        raise Failed(f'{path} is not a directory that is safe to use') from None


def copies(state):
    """Names in STATE/.secrets that hold a readable file browser password."""
    top = _open_dir(state)
    if top is None:
        return []
    try:
        private = _open_dir('.secrets', top)
        if private is None:
            return []
        try:
            def left_behind(name):
                return name.startswith(STAGED) and time.time() - os.stat(
                    name, dir_fd=private, follow_symlinks=False).st_mtime > STALE
            return sorted(name for name in os.listdir(private) if name in COPIES or left_behind(name))
        finally:
            os.close(private)
    finally:
        os.close(top)


def remove_copies(state):
    names = copies(state)
    if not names:
        return
    top = _open_dir(state)
    private = _open_dir('.secrets', top)
    try:
        for name in names:
            os.unlink(name, dir_fd=private)
        os.fsync(private)
    finally:
        os.close(private)
        os.close(top)


def siblings(data, persona):
    """Copies an unfinished encryption may have left beside the data directory."""
    return [os.path.join(data, f'{persona}_data.{kind}') for kind in ('plaintext', 'encrypting')]


def identity(data, persona):
    """The persona's reserved UID and GID, from root's ledger."""
    try:
        with open(os.path.join(data, '.persona-identities'), encoding='ascii') as handle:
            for line in handle:
                fields = line.strip().split(':')
                if len(fields) == 3 and fields[0] == persona and all(f.isdigit() and int(f) for f in fields[1:]):
                    return int(fields[1]), int(fields[2])
    except (OSError, UnicodeError):
        pass
    raise Failed(f'no reserved identity for persona {persona}')


def image():
    with open(os.path.join(APP, 'compose.yml'), encoding='utf-8') as handle:
        found = IMAGE.findall(handle.read())
    if len(found) != 1:
        raise Failed('the files app does not name one pinned image')
    return found[0]


def docker(args, **kwargs):
    kwargs.setdefault('stdout', subprocess.DEVNULL)
    kwargs.setdefault('stderr', subprocess.DEVNULL)
    return subprocess.run(DOCKER + args, check=False, timeout=TIMEOUT, **kwargs)


def running(persona):
    """(ID, state) of the persona's files containers that may have the database open."""
    states = [part for state in LIVE for part in ('--filter', f'status={state}')]
    done = docker(['ps', '--all', '--format', '{{.ID}} {{.State}}',
                   '--filter', f'label=com.docker.compose.project=haven-persona-{persona}',
                   '--filter', 'label=com.docker.compose.service=files', *states],
                  stdout=subprocess.PIPE)
    if done.returncode != 0:
        raise Failed('could not list containers')
    return [tuple(line.split()) for line in done.stdout.decode('ascii', 'replace').splitlines()]


def stop(persona):
    """Stop the running files container. A paused or restarting one is left alone, with an error."""
    found = running(persona)
    if any(state != 'running' for _, state in found):
        raise Failed(f'persona {persona}: its file browser is paused or restarting (a backup pauses it); '
                     'nothing was changed. Try again, or stop that container first')
    for container, _ in found:
        if docker(['stop', container]).returncode != 0:
            raise Failed(f'persona {persona}: could not stop its file browser')
    if found and running(persona):
        raise Failed(f'persona {persona}: its file browser did not stay stopped; nothing was changed')


def set_account(state, persona, uid, gid):
    """Give `admin` a new random password that nothing keeps. The server must be stopped."""
    config = os.path.join(APP, 'filebrowser.yaml')
    name = f'haven-files-account-{persona}'

    def bind(source, target, read_only=False):
        return ['--mount', f'type=bind,source={source},target={target}' + (',readonly' if read_only else '')]

    args = ['run', '--rm', '--interactive', '--name', name, '--network', 'none', '--log-driver', 'none',
            '--user', f'{uid}:{gid}', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--memory', '256m', '--ulimit', 'core=0',
            '--env', 'FILEBROWSER_CONFIG=/etc/haven-filebrowser.yaml', '--env', f'HAVEN_PERSONA={persona}',
            # No server starts here, so no statement is checked: the key only has to be present.
            '--env', 'HAVEN_FILES_KEY=unused',
            *bind(os.path.join(state, 'projects'), '/folder', read_only=True),
            *bind(os.path.join(state, 'files'), '/home/filebrowser/data'),
            *bind(os.path.abspath(config), '/etc/haven-filebrowser.yaml', read_only=True),
            image(), 'user', 'set', 'admin', '--admin', '--password']
    docker(['rm', '--force', name])          # left by an interrupted run
    try:
        done = docker(args, input=secrets.token_urlsafe(32).encode('ascii') + b'\n')
    except subprocess.TimeoutExpired:
        docker(['rm', '--force', name])
        raise Failed(f'persona {persona}: setting the file browser account timed out') from None
    if done.returncode != 0:
        raise Failed(f'persona {persona}: FileBrowser did not set its account; nothing was removed')


def handle(data, persona, state, live, always=False):
    """Replace the password, then remove its readable copies. STATE is the data directory."""
    others = siblings(data, persona) if live else []
    if not always and not any(copies(path) for path in [state, *others]):
        return False
    top = _open_dir(state)
    if top is None:
        storage = None
    else:
        try:
            storage = _open_dir('files', top)
        finally:
            os.close(top)
    if storage is None:
        if always:
            raise Failed(f'persona {persona} has no files storage yet')
        # No database here to give a new password. One in a leftover copy of the
        # directory would keep the old one, so nothing is removed.
        if any(os.path.isdir(os.path.join(path, 'files')) for path in others):
            raise Failed(f'persona {persona}: its file browser data is only in a leftover copy; '
                         'finish the encryption first')
    else:
        os.close(storage)
        uid, gid = identity(data, persona)
        if live:
            stop(persona)
        set_account(state, persona, uid, gid)
    for path in [state, *others]:
        remove_copies(path)
    return True


def locked(persona, state):
    """True when the directory's encryption key is not loaded, so its names cannot be read."""
    done = subprocess.run([sys.executable, '-IB', os.path.join(HERE, 'persona-keys.py'), 'status', persona, state],
                          stdout=subprocess.DEVNULL, check=False, timeout=TIMEOUT)
    if done.returncode not in (0, 3):
        raise Failed(f'persona {persona}: its data encryption could not be verified')
    return done.returncode == 3


def archived_plain(archive):
    """True when persona-archive.sh recorded that this archive is not encrypted."""
    try:
        with open(os.path.join(archive, 'ARCHIVE'), encoding='ascii') as handle:
            return 'key=none' in handle.read().splitlines()
    except (OSError, UnicodeError):
        return False


def targets(data):
    """(label, persona, data directory, live) of everything a sweep looks at."""
    for name in sorted(os.listdir(data)):
        persona = name.removesuffix('_data').removesuffix('_data.plaintext').removesuffix('_data.encrypting')
        if (persona != name and PERSONA.fullmatch(persona) and persona not in RESERVED
                and os.path.isdir(os.path.join(data, name))):
            yield persona, persona, os.path.join(data, f'{persona}_data'), True
    archives = os.path.join(data, 'persona-archive')
    if os.path.isdir(archives) and not os.path.islink(archives):
        for name in sorted(os.listdir(archives)):
            match = ARCHIVE.fullmatch(name)
            if match:
                yield name, match[1], os.path.join(archives, name, f'{match[1]}_data'), False


def sweep(data, out=print):
    """Clean all that can be read now. False when something readable with a copy could not be cleaned."""
    good, seen = True, set()
    for label, persona, state, live in targets(data):
        if state in seen:
            continue
        seen.add(state)
        try:
            if not live and not archived_plain(os.path.dirname(state)):
                continue        # encrypted or unfinished: it is cleaned when it is restored
            if live and os.path.isdir(state) and locked(persona, state):
                out(f'{label}: locked; it is cleaned by the next start or deploy after its unlock')
                continue
            if live and any(copies(path) for path in [state, *siblings(data, persona)]) and running(persona):
                out(f'{label}: its file browser is running; start the persona again to clean it')
                good = False
                continue
            if handle(data, persona, state, live):
                out(f'{label}: old file browser password replaced and its readable copies removed')
        except (Failed, OSError, subprocess.SubprocessError) as error:
            out(f'{label}: NOT cleaned: {error if isinstance(error, Failed) else type(error).__name__}')
            good = False
    return good


def check(data, out=print):
    """0, 1 for a readable copy or a failed check, 3 for only locked ones. Reads names, never contents."""
    result, seen = 0, set()
    for label, persona, state, live in targets(data):
        if state in seen:
            continue
        seen.add(state)
        try:
            if not live and not archived_plain(os.path.dirname(state)):
                continue
            if live and os.path.isdir(state) and locked(persona, state):
                out(f'{label}: locked, not checked; it is cleaned by the next start or deploy after its unlock')
                result = result or 3
                continue
            if any(copies(path) for path in [state, *(siblings(data, persona) if live else [])]):
                out(f'{label}: a readable file browser password is still stored')
                result = 1
        except (Failed, OSError, subprocess.SubprocessError) as error:
            out(f'{label}: could not be checked: {error if isinstance(error, Failed) else type(error).__name__}')
            result = 1
    return result


def main(argv):
    if os.geteuid() != 0:
        raise Failed('run as root')
    command, args = (argv[0] if argv else ''), argv[1:]
    one = command in ('sweep', 'check')
    if command not in ('start', 'clean', 'sweep', 'check') or len(args) != (1 if one else 2):
        raise Failed('usage: persona-files-account.py {start|clean} DATA PERSONA | {sweep|check} DATA')
    data = os.path.abspath(args[0])
    if command == 'check':
        return check(data)
    # The provisioner's lock, so no directory is moved or staged into meanwhile.
    # Shared: the Hermes import holds it shared while it calls the launcher (#583).
    lock = os.open(data, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.flock(lock, fcntl.LOCK_SH)
        if command == 'sweep':
            return 0 if sweep(data) else 1
        persona = args[1]
        if not PERSONA.fullmatch(persona):
            raise Failed('invalid persona name')
        state = os.path.join(data, f'{persona}_data')
        handle(data, persona, state, True,
               always=command == 'start' and not running(persona))
        return 0
    finally:
        os.close(lock)


if __name__ == '__main__':
    try:
        sys.exit(main(sys.argv[1:]))
    except Failed as error:
        print(f'persona-files-account: {error}', file=sys.stderr)
        sys.exit(1)
