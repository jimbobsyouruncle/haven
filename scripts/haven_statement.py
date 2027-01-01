"""Checks the auth service's statement of who is asking (ADR-0016, #685), for the root agent (#686).

The auth service signs <claims>.<signature> with an Ed25519 key that never leaves
it and writes the public half to PUBLIC_KEY. A statement is good for one purpose
and for 60 seconds at most. The standard library has no Ed25519, so openssl
checks the signature. Never log a statement.
"""
import base64
import json
import os
import re
import stat
import subprocess
import tempfile
import time

PUBLIC_KEY = '/etc/haven/statement/console.pub'
CONSOLE = 'haven-console'
_SECONDS, _SKEW = 60, 5
_SHAPE = re.compile(r'([A-Za-z0-9_-]{1,1024})\.([A-Za-z0-9_-]{86})')
_ID = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}')


def _decode(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


def _public_key(path):
    """The key file is written by the auth service, so it is read as data: no link, a small regular file."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(descriptor, 'rb') as handle:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError('not a file')
        return handle.read(4096)


def _signed(public, message, signature):
    with tempfile.TemporaryDirectory() as work:
        paths = {}
        for name, data in (('key', public), ('message', message), ('signature', signature)):
            paths[name] = os.path.join(work, name)
            with open(paths[name], 'wb') as handle:
                handle.write(data)
        result = subprocess.run(
            ['openssl', 'pkeyutl', '-verify', '-pubin', '-inkey', paths['key'], '-rawin', '-in', paths['message'],
             '-sigfile', paths['signature']], capture_output=True, timeout=10, check=False)
    return result.returncode == 0


def verify(statement, purpose, key_path=PUBLIC_KEY, now=None):
    """(user ID, role) of a statement made for `purpose` and still valid, else None."""
    try:
        match = _SHAPE.fullmatch(statement)
        if not match or not _signed(_public_key(key_path), match[1].encode('ascii'), _decode(match[2])):
            return None
        claims = json.loads(_decode(match[1]))
        now = time.time() if now is None else now
        if not (set(claims) == {'purpose', 'sub', 'role', 'iat', 'exp'} and claims['purpose'] == purpose
                and _ID.fullmatch(claims['sub']) and claims['role'] in ('admin', 'user')
                and type(claims['iat']) is int and type(claims['exp']) is int
                and 0 < claims['exp'] - claims['iat'] <= _SECONDS
                and claims['iat'] - _SKEW <= now < claims['exp']):
            return None
        return claims['sub'], claims['role']
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, subprocess.SubprocessError):
        return None
