#!/usr/bin/env python3
"""Upgrades, restore and health checks for the Kanidm login server (#682).

    sudo ./scripts/kanidm-upkeep.py restore FILE   replace the login database with a backup

The rest is for install.sh, kanidm.py and doctor.sh:

    check-release    refuse a pinned image that skips a release (changes nothing)
    before-enable    the same, before `kanidm.py enable` changes anything
    pre-upgrade      back up with the running image before it is replaced
    deployed         record the image that is now running on the database
    doctor           one "level<TAB>message<TAB>remedy" line per check

The login database holds password hashes, passkeys and one-time code secrets.
Backups stay in its root-only directory, and Kanidm's output is never printed.

Kanidm can write under data/, so nothing there is trusted: root changes it only
while the server is stopped, and never follows a link in it.
"""
import contextlib
import datetime
import gzip
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time

_spec = importlib.util.spec_from_file_location(
    'kanidm_tool', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'kanidm.py'))
K = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(K)

COMPOSE = K._seam('HAVEN_KANIDM_COMPOSE', os.path.join(K.APP, 'kanidm', 'docker-compose.kanidm.yml'))
# What every host ran before the running image was recorded (#681).
BASELINE = ('docker.io/kanidm/server:1.12.4'
            '@sha256:d806c9b1ed39ee066b4128afc09d9b5ede5dd815e6b9ee272aef44f21976677f')
# The pinned release and the day it was published. An upgrade to a new release changes both
# (scripts/test-kanidm.py checks it). Kanidm supports each release for 4 months.
RELEASE = ('1.12', datetime.date(2026, 11, 1))
SUPPORT_MONTHS, WARN_DAYS = 4, 30
MAX_AGE = 26 * 3600         # Kanidm backs up every 6 hours
GRACE = 7 * 3600            # a container this young may not have made one yet
CERT_WARN = 30 * 86400
PRE_KEPT = 5
ONLINE = re.compile(r'backup-.*\.json\.gz')
PRE = re.compile(r'pre-upgrade-.*\.json\.gz')
DATABASE = ('kanidm.db', 'kanidm.db-wal', 'kanidm.db-shm')


def _version(image):
    match = re.search(r':(\d+)\.(\d+)\.(\d+)(?:@|$)', image)
    if not match:
        raise K.Refused('could not read the Kanidm version from the image name')
    return tuple(int(part) for part in match.groups())


def _series(image):
    return '%d.%d' % _version(image)[:2]


def _pinned():
    match = re.search(r'^\s*image: (docker\.io/kanidm/server:\S+)$', K._read(COMPOSE), re.M)
    if not match:
        raise K.Refused('no Kanidm image is pinned')
    return match[1]


def _recorded():
    """The image that last ran on the database, or '' if Kanidm was never on."""
    image = K._read(os.path.join(K.STATE, 'image')).strip()
    return image or (BASELINE if K._recorded_domain() else '')


def _record(image):
    K._put(os.path.join(K.STATE, 'image'), image + '\n', 0, 0o644)


def _allowed(old, new):
    """The same release or the next one; one back, so that a failed upgrade can be undone."""
    if _version(old)[0] != _version(new)[0] or not -1 <= _version(new)[1] - _version(old)[1] <= 1:
        raise K.Refused(f'Kanidm cannot go from {_series(old)} to {_series(new)}: it takes one release at a time. '
                        'Nothing was changed. See "Upgrades" in docs/haven/kanidm-login.md')


def _check_release():
    if K._enabled() and _recorded():
        _allowed(_recorded(), _pinned())


def _before_enable():
    if _recorded():
        _allowed(_recorded(), _pinned())
    else:
        _record(_pinned())


def _inspect(template):
    result = K._run(['docker', 'inspect', '-f', template, K.CONTAINER])
    return result.stdout.strip() if result.returncode == 0 else ''


def _container_image():
    """The image the container was made from, or '' when there is none or it names no release."""
    image = _inspect('{{.Config.Image}}')
    return image if re.search(r':\d+\.\d+\.\d+(?:@|$)', image) else ''


def _directory():
    config = K._settings()
    return os.path.join(config['data'], 'kanidm'), int(config['base']) + K.UID


def _expect(path, kind):
    """Refuse a link, or anything else that is not the file or directory expected there."""
    if os.path.lexists(path) and not kind(os.lstat(path).st_mode):
        raise K.Refused(f'{path} is not what Kanidm makes (a link?). It was left alone')


def _check_data(data):
    """Before root changes anything under data/, with the server stopped."""
    for name in DATABASE:
        _expect(os.path.join(data, name), stat.S_ISREG)
    for name in ('restore', 'previous', 'backup'):
        _expect(os.path.join(data, name), stat.S_ISDIR)


def _private(path, uid):
    with contextlib.suppress(FileExistsError):
        os.mkdir(path, 0o700)
    handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        K._own(handle, uid, uid, 0o700)
    finally:
        os.close(handle)


def _open(path):
    """A regular file, never through a link."""
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise K.Refused(f'{path} is missing or is a link') from None
    if not stat.S_ISREG(os.fstat(handle).st_mode):
        os.close(handle)
        raise K.Refused(f'{path} is not a file')
    return os.fdopen(handle, 'rb')


def _docker(*args):
    result = K._run(['docker', *args])
    if result.returncode:
        raise K.Refused(f'docker {args[0]} failed')
    return result


def _kanidmd(image, root, *args):
    """One offline kanidmd command on the database of the stopped server. Nothing it prints is kept."""
    return K._run(['docker', 'run', '--rm', '--log-driver', 'none', '--network', 'none', '--user', f'{K.UID}:{K.UID}',
                   '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                   '-v', f'{root}/data:/data', '-v', f'{root}/config:/config:ro',
                   image, '/sbin/kanidmd', 'database', *args, '-c', '/config/server.toml'])


def _backup_series(path):
    """The release that wrote a backup; refuses anything that is not a whole Kanidm backup."""
    try:
        with _open(path) as raw, (gzip.GzipFile(fileobj=raw) if path.endswith('.gz') else raw) as handle:
            found = json.load(handle)['version']
    except (OSError, EOFError, ValueError, KeyError, TypeError):
        raise K.Refused('that is not a complete Kanidm backup') from None
    if not isinstance(found, str) or not re.fullmatch(r'\d+\.\d+', found):
        raise K.Refused('that is not a complete Kanidm backup')
    return found


def pre_upgrade():
    """Back up with the image in use, before anything replaces it."""
    if not K._enabled():
        return
    root, uid = _directory()
    data = os.path.join(root, 'data')
    if not os.path.lexists(os.path.join(data, 'kanidm.db')):
        return
    _check_release()
    # A container already on the pinned image has had its backup; the database may be migrated.
    old = _container_image() or _recorded()
    if old == _pinned():
        return
    _allowed(old, _pinned())
    backups = os.path.join(data, 'backup')
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    name = 'pre-upgrade-%s-%s.json.gz' % ('.'.join(map(str, _version(old))), stamp)
    running = _inspect('{{.State.Status}}') in ('running', 'restarting')
    if running:
        _docker('stop', K.CONTAINER)
    try:
        _check_data(data)
        _private(backups, uid)
        result = _kanidmd(old, root, 'backup', '/data/backup/' + name)
        _check_data(data)       # again: that command could write there
        if result.returncode or _backup_series(os.path.join(backups, name)) != _series(old):
            raise K.Refused('the backup before the upgrade failed. Nothing was upgraded')
        kept = sorted((os.path.join(backups, n) for n in os.listdir(backups) if PRE.fullmatch(n)),
                      key=lambda path: os.lstat(path).st_mtime)
        for path in kept[:-PRE_KEPT]:
            os.remove(path)
    finally:
        if running:
            _docker('start', K.CONTAINER)
    print(f'Kanidm: backed up as {name} before the upgrade to {_series(_pinned())}', file=sys.stderr)


def _api(domain, root):
    return K.Api('id.' + domain, os.path.join(root, 'ca.pem'))


def deployed():
    """Record the running image, only once it answers: then the database is at its release."""
    image = _container_image()
    if not K._enabled() or not image:
        return
    _api(K._recorded_domain(), _directory()[0]).wait(120)
    _record(image)


def _replace(source, target, uid):
    """Copy to a new file of Kanidm's own; a link at either end is never followed."""
    with _open(source) as original:
        with contextlib.suppress(FileNotFoundError):
            os.remove(target)
        with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as copy:
            shutil.copyfileobj(original, copy)
            K._own(copy.fileno(), uid, uid, 0o600)


def restore(path):
    """Replace the login database with a backup. The database it replaces is kept beside it."""
    with K._recorded('login_database_restored'):
        _restore(path)


def _restore(path):
    with K._lock(K.LOCKS, 'a deploy is running. Wait for it to finish'), \
            K._lock([K.TOOL_LOCK], 'another kanidm command is running'):
        domain = K._recorded_domain()
        image = _inspect('{{.Config.Image}}') and (_container_image() or _recorded())
        if not K._enabled() or not image:
            raise K.Refused('Kanidm is not on. Run: sudo ./scripts/kanidm.py enable')
        found = _backup_series(path)
        if found != _series(image):
            raise K.Refused(f'this backup is from Kanidm {found}, and {_series(image)} is deployed. '
                            'Deploy the matching release first')
        print(f'Every account and passkey of https://id.{domain} is replaced by what {os.path.basename(path)} holds.\n'
              f'Type id.{domain} to confirm: ', end='', file=sys.stderr, flush=True)
        with open(K.TTY) as terminal:
            if terminal.readline().strip() != 'id.' + domain:
                raise K.Refused('the name did not match. Nothing was changed')
        root, uid = _directory()
        data = os.path.join(root, 'data')
        incoming, previous = os.path.join(data, 'restore'), os.path.join(data, 'previous')
        name = 'restore.json.gz' if path.endswith('.gz') else 'restore.json'
        _docker('stop', K.CONTAINER)
        try:
            _check_data(data)
            shutil.rmtree(incoming, ignore_errors=True)
            _private(incoming, uid)
            _replace(path, os.path.join(incoming, name), uid)
            shutil.rmtree(previous, ignore_errors=True)
            _private(previous, uid)
            for item in DATABASE:
                if os.path.lexists(os.path.join(data, item)):
                    _replace(os.path.join(data, item), os.path.join(previous, item), uid)
            good = False
            try:
                result = _kanidmd(image, root, 'restore', '/data/restore/' + name)
                # kanidmd can exit 0 without restoring, so its success line is required too.
                good = result.returncode == 0 and 'Restore Success' in result.stdout + result.stderr
            finally:
                if not good:
                    _expect(previous, stat.S_ISDIR)     # the restore could write there
                    for item in DATABASE:
                        with contextlib.suppress(FileNotFoundError):
                            os.remove(os.path.join(data, item))
                        if os.path.lexists(os.path.join(previous, item)):
                            _replace(os.path.join(previous, item), os.path.join(data, item), uid)
            if not good:
                raise K.Refused('the restore failed. The database from before is back in place')
        finally:
            shutil.rmtree(incoming, ignore_errors=True)
            _docker('start', K.CONTAINER)
        _record(image)
        kanidm = K._connect()
        kanidm.api.wait()
        kanidm.setup()              # replaces the service token if the backup does not know it
        K._refresh_client(kanidm)   # and the auth service gets the backup's client secret (#683)
    print('Restored. The database from before is kept in ' + previous)


def _support_ends():
    month = RELEASE[1].month - 1 + SUPPORT_MONTHS
    return RELEASE[1].replace(year=RELEASE[1].year + month // 12, month=month % 12 + 1)


def _age_of_start():
    started = _inspect('{{.State.StartedAt}}')
    match = re.match(r'(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d:\d\d)(?:\.\d+)? ?(Z|[+-]\d\d:?\d\d)', started)
    if not match:
        return None
    zone = '+0000' if match[3] == 'Z' else match[3].replace(':', '')
    begun = datetime.datetime.strptime(f'{match[1]} {match[2]} {zone}', '%Y-%m-%d %H:%M:%S %z')
    return time.time() - begun.timestamp()


def doctor(today=None):
    """Read-only. Silent while Kanidm is off."""
    if not K._enabled():
        return []
    lines = []

    def say(level, message, remedy=''):
        lines.append((level, message, remedy))

    docs = 'See docs/haven/kanidm-login.md'
    status = _inspect('{{.State.Status}}')
    health = _inspect('{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}')
    if status != 'running' or health == 'unhealthy':
        say('fail', f'Kanidm is down ({status or "no container"}{", unhealthy" if health == "unhealthy" else ""})',
            f'Run sudo ./scripts/kanidm.py status, then "If it does not start". {docs}')
    elif health == 'starting':
        say('warn', 'Kanidm is still starting', 'Give it a minute, then run this check again.')
    else:
        say('pass', 'Kanidm running')
    try:
        image = _pinned()
        if _series(image) != RELEASE[0]:
            say('warn', f'The release date of Kanidm {_series(image)} is not recorded',
                'Set RELEASE in scripts/kanidm-upkeep.py.')
        else:
            left = (_support_ends() - (today or datetime.date.today())).days
            if left <= WARN_DAYS:
                say('warn', f'Kanidm {RELEASE[0]} support ' + (f'ends in {left} days' if left > 0 else 'has ended')
                    + f' ({_support_ends()})', f'Take the next release. {docs}')
            else:
                say('pass', f'Kanidm {RELEASE[0]} is supported until {_support_ends()}')
    except K.Refused as error:
        say('warn', str(error))
    if not K.TEST and os.geteuid() != 0:
        say('warn', 'The Kanidm certificate and backup were not checked', 'Run sudo ./doctor.sh')
        return lines
    root = _directory()[0]
    chain = os.path.join(root, 'config', 'chain.pem')

    def lasts(seconds):
        return K._run(['openssl', 'x509', '-in', chain, '-noout', '-checkend', str(seconds)]).returncode == 0

    if not lasts(0):
        say('fail', 'The Kanidm certificate is missing or has expired', 'Run ./install.sh to replace it.')
    elif not lasts(CERT_WARN):
        say('warn', 'The Kanidm certificate expires within 30 days', 'Run ./install.sh to replace it.')
    else:
        say('pass', 'Kanidm certificate valid')
    backups = os.path.join(root, 'data', 'backup')
    times = []
    with contextlib.suppress(FileNotFoundError):
        times = [os.path.getmtime(os.path.join(backups, n)) for n in os.listdir(backups) if ONLINE.fullmatch(n)]
    age = time.time() - max(times) if times else None
    if age is not None and age <= MAX_AGE:
        say('pass', f'Kanidm backup is {int(age // 3600)} hours old')
    else:
        started = _age_of_start() if status == 'running' else None
        what = 'No Kanidm backup yet' if age is None else f'The last Kanidm backup is {int(age // 3600)} hours old'
        if started is not None and started < GRACE:
            say('warn', what + '; the server started recently', 'One is made every 6 hours.')
        else:
            say('fail', what, f'Kanidm makes one every 6 hours. Check free disk space. {docs}')
    return lines


def main(argv):
    os.umask(0o077)
    try:
        if argv == ['check-release']:       # also run by a non-root install.sh
            _check_release()
            return 0
        if argv == ['doctor']:
            for line in doctor():
                print(*line, sep='\t')
            return 0
        if not K.TEST and os.geteuid() != 0:
            raise K.Refused('run as root')
        if argv == ['before-enable']:
            _before_enable()
        elif argv == ['deployed']:
            deployed()
        elif argv == ['pre-upgrade']:
            with K._lock([K.TOOL_LOCK], 'another kanidm command is running'):
                pre_upgrade()
        elif len(argv) == 2 and argv[0] == 'restore':
            restore(os.path.abspath(argv[1]))     # a link is refused, not resolved
        else:
            raise K.Refused('usage: kanidm-upkeep.py restore FILE')
    except K.Refused as error:
        print(f'kanidm: {error}', file=sys.stderr)
        return 1
    except Exception as error:      # the type only: a message could quote a secret
        print(f'kanidm: failed: {type(error).__name__}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
