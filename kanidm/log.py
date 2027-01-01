"""Haven's record of sign-ins and account changes (#689): one JSON line per event.

Three writers, each with a directory of its own under $HAVEN_DATA_DIR/events: the
Kanidm container (kanidm/), the auth service (auth/) and the root tool (admin/).
`sudo ./scripts/kanidm.py events` reads all three.

In the Kanidm container this file is also PID 1. Kanidm logs the address of every
request, and a setup link's address holds its token, so its output goes through a
pipe held here, in memory only, to a filter that keeps only the events and fields
below. Nothing else of it is written anywhere. The pipe is drained even when the
filter is stuck or gone, so Kanidm never blocks or fails on its own logging.
Needs only the standard library.
"""
import calendar
import contextlib
import fcntl
import ipaddress
import json
import os
import re
import select
import signal
import stat
import subprocess
import sys
import time

_SOURCES = ('kanidm', 'auth', 'admin')
_NAME, _OLD = 'events.jsonl', 'events.jsonl.1'
_MAX_BYTES = 2 * 1024 * 1024        # a file is rotated at this size
_ROTATE_AGE = 30 * 86400            # or this long after its first record
_OLD_AGE = 60 * 86400               # and the rotated one is removed this long after its last
_SHOW_AGE = _ROTATE_AGE + _OLD_AGE  # nothing older is shown
_LINE_LIMIT = 16384                 # a longer line of Kanidm's is dropped
_UNKNOWN = 'unknown account'
_FORMAT = '%Y-%m-%dT%H:%M:%SZ'


# --- the files -------------------------------------------------------------

def _stamp(when=None):
    return time.strftime(_FORMAT, time.gmtime(when))


def _when(record):
    try:
        return calendar.timegm(time.strptime(record['time'], _FORMAT))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _lines(path, limit=2 * _MAX_BYTES):
    """The records of a regular file; a link or anything else reads as empty."""
    try:
        handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return []
    with os.fdopen(handle, 'rb') as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            return []
        data = file.read(limit)
    records = []
    for line in data.split(b'\n'):
        with contextlib.suppress(ValueError, RecursionError):
            record = json.loads(line)
            if isinstance(record, dict) and _when(record) is not None:
                records.append(record)
    return records


def _prune(directory, now=None):
    """Keep the size and age limits."""
    now = time.time() if now is None else now
    path, old = os.path.join(directory, _NAME), os.path.join(directory, _OLD)
    with contextlib.suppress(FileNotFoundError):
        first = _lines(path, _LINE_LIMIT)[:1]
        if os.lstat(path).st_size >= _MAX_BYTES or (first and now - _when(first[0]) >= _ROTATE_AGE):
            os.replace(path, old)
    with contextlib.suppress(FileNotFoundError):
        if now - os.lstat(old).st_mtime >= _OLD_AGE:
            os.remove(old)


def _write(directory, event, result, when=None, **fields):
    """Append one record, readable by its writer and root only. Empty fields are left out."""
    _prune(directory)
    record = {'time': _stamp(when), 'event': event, 'result': result}
    record.update({key: str(value)[:128] for key, value in fields.items() if value})
    # ASCII with every control character escaped: a value cannot start a second line.
    line = (json.dumps(record, ensure_ascii=True) + '\n').encode('ascii')
    handle = os.open(os.path.join(directory, _NAME), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        os.write(handle, line)
    finally:
        os.close(handle)


def _events(base, now=None):
    """Every writer's records, oldest first. `source` says which directory held it."""
    now = time.time() if now is None else now
    found = []
    for source in _SOURCES:
        for name in (_OLD, _NAME):
            found += [{**record, 'source': source} for record in _lines(os.path.join(base, source, name))
                      if now - _when(record) < _SHOW_AGE]
    return sorted(found, key=_when)


# --- the filter ------------------------------------------------------------
# The wording of Kanidm 1.12. test-kanidm.py --real fails if an upgrade changes it.

_ID = r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}'
_ACCOUNT = r'[a-z][a-z0-9_-]{0,63}'
_HEAD = re.compile(rf'({_ID}) (?:INFO|WARN|ERROR) +(.*)')
_REQUEST = re.compile(r'request \[ [^\]]*\] method: [A-Z]+ \| uri: \S* \| version: HTTP/[0-9.]+ \| '
                      r'connection_address: "[^"]*" \| client_address: "([0-9a-fA-F.:]{2,45})" \| '
                      rf'status_code: \d+ \| latency: \d+ \| kopid: "{_ID}"')
_EVENT = re.compile(r'[┝┕│━ ]*(?:ｉ|🚨|🚧|🔐|🔓) \[(?:info|warn|error)\]: (.*?)(?: \| event_tag_id: \d+)?')
_AUDIT = re.compile(r'🚧 \[warn\]:  \| audit_event: (\{.*\})')
_ISSUED = r'Issuing \w+ session \([a-z_]+\) %s for (%s)@%s (%s)'
_INITIAL = re.compile(rf'Initiating Authentication Session \| username: (\S+) \| .*\| uuid: ({_ID})')
_SETTINGS = re.compile(rf'Initiating Credential Update Session \|.*?\b({_ID})\b.*')
_REFUSED = re.compile(r'Identity does not have access to the requested scopes\b.*')
_IDENTITY = re.compile(rf'User\( ({_ACCOUNT})@[a-z0-9.-]+, ({_ID}) \)')


def _address(value):
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


class _Filter:
    """Turns Kanidm's lines into records. A line it does not know is dropped."""

    def __init__(self, host, emit):
        self.emit, self.requests = emit, {}
        spn = re.escape(host)
        self.issued = re.compile(_ISSUED % (_ID, _ACCOUNT, spn, _ID))
        self.spn = re.compile(rf'({_ACCOUNT})@{spn}')

    def _request(self, key):
        """What the lines of one request have said so far. The oldest are forgotten."""
        while len(self.requests) >= 512 and key not in self.requests:
            del self.requests[next(iter(self.requests))]
        return self.requests.setdefault(key, {})

    def _feed(self, line):
        head = _HEAD.fullmatch(line)
        if not head:
            return
        key, body = head.groups()
        if key == '00000000-0000-0000-0000-000000000000':
            self._audit(body)
            return
        request = _REQUEST.fullmatch(body)
        if request:
            self._request(key)['address'] = _address(request[1])
            return
        event = _EVENT.fullmatch(body)
        if event:
            self._event(self._request(key), event[1])

    def _audit(self, body):
        found = _AUDIT.fullmatch(body)
        if not found:
            return
        denied = json.loads(found[1]).get('AuthenticationDenied')
        if not isinstance(denied, dict):
            return
        spn, user = self.spn.fullmatch(str(denied.get('spn'))), str(denied.get('uuid'))
        source, when = denied.get('source'), denied.get('time')
        self.emit('sign_in', 'failure', when=when if isinstance(when, int) and 0 < when < 2**33 else None,
                  account=spn[1] if spn else _UNKNOWN, user_id=user if re.fullmatch(_ID, user) else None,
                  address=_address(str(source.get('Https'))) if isinstance(source, dict) else None)

    def _event(self, request, message):
        address = request.get('address')
        issued = self.issued.fullmatch(message)
        initial = _INITIAL.fullmatch(message)
        settings = _SETTINGS.fullmatch(message)
        if issued:
            self.emit('sign_in', 'success', account=issued[1], user_id=issued[2], actor=issued[1], address=address)
        elif initial:
            # Kanidm logs this only for a name that exists, which may be typed as its ID.
            name = initial[1].partition('@')[0]
            request['account'] = name if re.fullmatch(_ACCOUNT, name) else None
            request['user_id'] = initial[2]
        elif message.startswith('Auth result: NoMatchingEntries'):
            self.emit('sign_in', 'failure', account=_UNKNOWN, address=address)
        elif message.startswith('Auth result: Denied') and 'user_id' in request:
            # Refused before any factor (expired or disabled): there is no audit event for that.
            self.emit('sign_in', 'failure', account=request.get('account'), user_id=request['user_id'],
                      address=address)
        elif message == 'Account is softlocked.':
            self.emit('sign_in', 'failure', reason='locked', address=address)
        elif settings:
            self.emit('sign_in_settings_opened', 'success', user_id=settings[1], address=address)
        elif _REFUSED.fullmatch(message):
            who = _IDENTITY.search(message)
            if who:
                self.emit('haven_sign_in', 'refused', account=who[1], user_id=who[2], reason='not allowed',
                          address=address)


def _host(config):
    with open(config) as handle:
        return re.search(r'^domain = "([a-z0-9.-]+)"$', handle.read(), re.M)[1]


def _filter(pipe, directory, host):
    """Read Kanidm's lines until the pipe closes. A bad line or a failed write drops that record only."""
    def emit(event, result, **fields):
        try:
            _write(directory, event, result, **fields)
        except OSError as error:
            print(f'haven-log: could not record an event: {type(error).__name__}', file=sys.stderr, flush=True)

    sieve, buffer, skipping = _Filter(host, emit), b'', False
    while True:
        if not select.select([pipe], [], [], 3600)[0]:
            with contextlib.suppress(OSError):
                _prune(directory)
            continue
        chunk = os.read(pipe, 65536)
        if not chunk:
            return
        *lines, buffer = (buffer + chunk).split(b'\n')
        for line in lines:
            if skipping or len(line) > _LINE_LIMIT:
                skipping = False
                continue
            with contextlib.suppress(Exception):    # never print what a line held
                sieve._feed(line.decode('utf-8', 'replace'))
        if len(buffer) > _LINE_LIMIT:
            buffer, skipping = b'', True


# --- PID 1 of the Kanidm container -----------------------------------------

def _start_filter(close, directory, host):
    """A forked filter; returns its ID and the end of its pipe to write to, which never blocks."""
    read, write = os.pipe()
    with contextlib.suppress(OSError):
        fcntl.fcntl(write, 1031, 1 << 20)       # F_SETPIPE_SZ: room for a burst
    child = os.fork()
    if child == 0:
        try:
            os.close(write)
            os.close(close)
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            signal.signal(signal.SIGINT, signal.SIG_IGN)
            _filter(read, directory, host)
        finally:
            os._exit(0)
    os.close(read)
    os.set_blocking(write, False)
    return child, write


def _relay(directory, config, command):
    """Run Kanidm, and pass its output to the filter without ever waiting for it."""
    os.umask(0o077)
    server = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, lambda received, _: server.send_signal(received))
    output, host = server.stdout.fileno(), _host(config)
    (child, sink), started = _start_filter(output, directory, host), time.monotonic()
    while True:
        chunk = os.read(output, 65536)
        if not chunk:
            break
        try:
            os.write(sink, chunk)               # what does not fit is lost, never waited for
        except BlockingIOError:
            pass
        except OSError:                         # the filter is gone
            if time.monotonic() - started >= 1:
                os.close(sink)
                with contextlib.suppress(ChildProcessError):
                    os.waitpid(child, os.WNOHANG)       # never Kanidm's own status
                (child, sink), started = _start_filter(output, directory, host), time.monotonic()
    os.close(sink)
    code = server.wait()
    return code if code >= 0 else 128 - code


def _main(argv):
    if len(argv) < 4 or argv[0] != 'relay':
        print('usage: log.py relay DIRECTORY SERVER_TOML COMMAND...', file=sys.stderr)
        return 2
    try:
        return _relay(argv[1], argv[2], argv[3:])
    except Exception as error:          # the type only: a message could quote Kanidm's output
        print(f'haven-log: failed: {type(error).__name__}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(_main(sys.argv[1:]))
