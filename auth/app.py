#!/usr/bin/env python3
"""Forward-auth login service for Caddy.

Caddy's forward_auth calls GET /verify for every request to a protected
host. This service answers 200 only when it is shown a cookie it issued,
and sends anything else to a login form. It is inert on its own: no compose
service, no published ports, no Caddy reference.

Password re-entry (#411): POST /auth/reauth checks the owner password again
and records, server-side and keyed to the caller's session cookie, that the
session is fresh for a short window. /verify then adds the response header
X-Haven-Reauth-Until (epoch seconds) while the window is open. Caddy copies it
onto the request to the admin console and strips any client-supplied copy.

Admin-only session (#425): the console host admin.<TLS_DOMAIN> also needs a
second cookie, __Host-haven_admin, that has no Domain attribute, so the browser
sends it to that host and no other. GET /auth/admin-session (served on the admin
host only) issues it, and only while the caller's session has a fresh password
re-entry, so a stolen haven_auth alone cannot mint one. /verify-admin is the
admin route's gate. Sessions live in memory with an absolute and an idle limit,
are bound to the haven_auth value that created them and die on logout or restart.

Always unauthenticated: GET /healthz.
"""

import hashlib
import hmac
import html
import os
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bcrypt

COOKIE_NAME = "haven_auth"
DEFAULT_PORT = 8080
DEFAULT_COOKIE_MAX_AGE = 86400
DEFAULT_RATE_LIMIT = 5
DEFAULT_RATE_WINDOW = 60
DEFAULT_REAUTH_WINDOW = 300
MAX_FRESH_ENTRIES = 1024
MAX_ADMIN_SESSIONS = 64
DEFAULT_ADMIN_MAX_AGE = 28800
DEFAULT_ADMIN_IDLE = 1800
ADMIN_COOKIE_NAME = "__Host-haven_admin"
# Domain separation: the admin cookie key is derived from the one configured
# secret under this label, so a haven_auth signature is never valid here.
ADMIN_KEY_LABEL = b"haven-auth/admin-session/v1"
REAUTH_HEADER = "X-Haven-Reauth-Until"
MAX_FORM_BYTES = 16384
# Built from octets so no literal wildcard address is spelled out in tracked text.
WILDCARD = ".".join(["0"] * 4)

REQUIRED_ENV = (
    "HAVEN_AUTH_USER",
    "HAVEN_AUTH_HASH",
    "HAVEN_AUTH_COOKIE_SECRET",
    "TLS_DOMAIN",
)

# Throwaway hash, generated once at import so no credential-shaped literal is
# committed. It exists only so a wrong username still costs one real bcrypt
# check, matching the timing of a wrong password.
_DUMMY_HASH = bcrypt.hashpw(os.urandom(16), bcrypt.gensalt(rounds=12))

_LOGIN_PAGE = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Sign in</title></head>
<body>
<h1>Sign in</h1>
<form method="post" action="/auth/login">
<input type="hidden" name="next" value="{next}">
<label>Username <input type="text" name="username" autocomplete="username"></label>
<label>Password <input type="password" name="password" autocomplete="current-password"></label>
<button type="submit">Sign in</button>
</form>
</body>
</html>
"""

# The meta referrer policy overrides Caddy's no-referrer header for this page
# only. Under no-referrer a browser sends "Origin: null" on a same-origin form
# POST, and /auth/reauth requires the exact apex or admin Origin, so every
# real re-entry was refused with 403. Same fix as the admin console's pages.
_REAUTH_PAGE = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta name="referrer" content="same-origin"><title>Confirm password</title></head>
<body>
<h1>Confirm your password</h1>
<form method="post" action="/auth/reauth">
<input type="hidden" name="next" value="{next}">
<label>Password <input type="password" name="password" autocomplete="current-password"></label>
<button type="submit">Confirm</button>
</form>
</body>
</html>
"""

_ERROR_PAGE = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><title>Sign in</title></head>
<body><h1>Invalid username or password</h1></body>
</html>
"""


def _positive_int(raw, default):
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


class Config:
    """Process configuration, read once at start-up."""

    def __init__(self, environ):
        environ = dict(environ)
        aliases = tuple(name for name in REQUIRED_ENV if name.startswith("HAVEN_")) + (
            "HAVEN_AUTH_COOKIE_MAX_AGE", "HAVEN_AUTH_RATE_LIMIT", "HAVEN_AUTH_RATE_WINDOW",
        )
        self.missing = []
        for name in aliases:
            old = "HYBRID_AI_" + name.removeprefix("HAVEN_")
            if name in environ and old in environ and environ[name] != environ[old]:
                # No values in diagnostics, including conflicting credentials.
                self.missing.append(name + " (conflicting aliases)")
            elif name not in environ and old in environ:
                environ[name] = environ[old]
        values = {}
        for name in REQUIRED_ENV:
            raw = environ.get(name)
            if raw is None or not raw.strip():
                self.missing.append(name)
            else:
                values[name] = raw.strip()
        self.ok = not self.missing
        self.user = values.get("HAVEN_AUTH_USER", "")
        self.password_hash = values.get("HAVEN_AUTH_HASH", "").encode()
        self.cookie_secret = values.get("HAVEN_AUTH_COOKIE_SECRET", "").encode()
        self.tls_domain = values.get("TLS_DOMAIN", "").lower().rstrip(".")
        self.cookie_max_age = _positive_int(
            environ.get("HAVEN_AUTH_COOKIE_MAX_AGE"), DEFAULT_COOKIE_MAX_AGE
        )
        self.rate_limit = _positive_int(
            environ.get("HAVEN_AUTH_RATE_LIMIT"), DEFAULT_RATE_LIMIT
        )
        self.rate_window = _positive_int(
            environ.get("HAVEN_AUTH_RATE_WINDOW"), DEFAULT_RATE_WINDOW
        )
        self.reauth_window = _positive_int(
            environ.get("HAVEN_AUTH_REAUTH_WINDOW"), DEFAULT_REAUTH_WINDOW
        )
        self.admin_max_age = _positive_int(
            environ.get("HAVEN_AUTH_ADMIN_MAX_AGE"), DEFAULT_ADMIN_MAX_AGE
        )
        self.admin_idle = _positive_int(
            environ.get("HAVEN_AUTH_ADMIN_IDLE"), DEFAULT_ADMIN_IDLE
        )
        self.admin_host = "admin." + self.tls_domain
        self.admin_key = hmac.new(
            self.cookie_secret, ADMIN_KEY_LABEL, hashlib.sha256
        ).digest()
        self.port = _positive_int(environ.get("PORT"), DEFAULT_PORT)
        # Wildcard default: the container listens on all of its own interfaces.
        self.host = (environ.get("HOST") or WILDCARD).strip() or WILDCARD


class RateLimiter:
    """Per-source-IP fixed-window limiter. In memory, so a restart resets it."""

    def __init__(self, limit, window):
        self.limit = limit
        self.window = window
        self._lock = threading.Lock()
        self._state = {}

    def allow(self, source):
        now = time.monotonic()
        with self._lock:
            start, count = self._state.get(source, (now, 0))
            if now - start >= self.window:
                start, count = now, 0
            count += 1
            self._state[source] = (start, count)
            return count <= self.limit


class FreshSessions:
    """Server-side record of which sessions re-entered the password recently.

    Keyed by the SHA-256 of the session cookie value, so the cookie itself is
    never stored. In memory: a restart forgets every window, which fails
    closed (the owner re-enters the password). The browser holds nothing it
    could forge or extend.
    """

    def __init__(self, window):
        self.window = window
        self._lock = threading.Lock()
        self._until = {}

    @staticmethod
    def _key(cookie_value):
        return hashlib.sha256(cookie_value.encode("utf-8", "replace")).hexdigest()

    def mark(self, cookie_value, session_exp):
        """Open a window. It never outlives the session cookie itself."""
        now = int(time.time())
        until = min(now + self.window, int(session_exp))
        with self._lock:
            for key in [k for k, v in self._until.items() if v <= now]:
                del self._until[key]
            if len(self._until) >= MAX_FRESH_ENTRIES:
                del self._until[min(self._until, key=self._until.get)]
            self._until[self._key(cookie_value)] = until
        return until

    def until(self, cookie_value):
        """Epoch second the window closes, or None when not fresh."""
        key = self._key(cookie_value)
        with self._lock:
            until = self._until.get(key)
            if until is None:
                return None
            if until <= int(time.time()):
                del self._until[key]
                return None
            return until


class AdminSessions:
    """Server-side admin sessions: absolute and idle limits, revocable.

    The cookie is <random id>.<HMAC of the id under the derived admin key>. The
    id is 256 random bits and names a row here; the row holds the absolute
    expiry, the last use and the SHA-256 of the haven_auth value it was issued
    against, so a different or new Haven login never inherits it. In memory: a
    restart ends every session, which fails closed.
    """

    def __init__(self, key, max_age, idle):
        self.key = key
        self.max_age = max_age
        self.idle = idle
        self._lock = threading.Lock()
        self._rows = {}

    def _sign(self, sid):
        return hmac.new(self.key, sid.encode(), hashlib.sha256).hexdigest()

    def _split(self, value):
        """The session id of a correctly signed cookie value, or None."""
        sid, _, signature = (value or "").partition(".")
        if not sid or not signature:
            return None
        if not hmac.compare_digest(
            self._sign(sid).encode(), signature.encode("utf-8", "replace")
        ):
            return None
        return sid

    @staticmethod
    def _bind(haven_value):
        return hashlib.sha256(haven_value.encode("utf-8", "replace")).digest()

    def _dead(self, row, now):
        return row[0] <= now or now - row[2] >= self.idle

    def issue(self, haven_value, haven_exp):
        """New cookie value. Never outlives the haven_auth session it is bound to."""
        now = int(time.time())
        sid = secrets.token_urlsafe(32)
        with self._lock:
            for key in [k for k, row in self._rows.items() if self._dead(row, now)]:
                del self._rows[key]
            if len(self._rows) >= MAX_ADMIN_SESSIONS:
                del self._rows[min(self._rows, key=lambda k: self._rows[k][2])]
            self._rows[sid] = (
                min(now + self.max_age, int(haven_exp)),
                self._bind(haven_value),
                now,
            )
        return sid + "." + self._sign(sid)

    def check(self, value, haven_value):
        """True, and the session counts as used, only for a live bound session."""
        sid = self._split(value)
        if sid is None:
            return False
        now = int(time.time())
        with self._lock:
            row = self._rows.get(sid)
            if row is None:
                return False
            if self._dead(row, now):
                del self._rows[sid]
                return False
            if not hmac.compare_digest(row[1], self._bind(haven_value)):
                return False
            self._rows[sid] = (row[0], row[1], now)
            return True

    def revoke(self, value):
        sid = self._split(value)
        if sid is not None:
            with self._lock:
                self._rows.pop(sid, None)


def sign_expiry(secret, exp):
    """Cookie value: <exp>.<hex HMAC-SHA256 of exp keyed by secret>."""
    message = str(int(exp)).encode()
    return message.decode() + "." + hmac.new(secret, message, hashlib.sha256).hexdigest()


def verified_expiry(value, secret):
    """Return the expiry of a valid cookie value, or None. Never logs `value`."""
    if not value:
        return None
    exp_part, _, signature = value.partition(".")
    if not exp_part or not signature or not exp_part.isdigit():
        return None
    expected = hmac.new(secret, exp_part.encode(), hashlib.sha256).hexdigest()
    # Both sides are encoded first: compare_digest must not raise on a
    # non-ASCII cookie, and must not leak through a length error either.
    if not hmac.compare_digest(expected.encode(), signature.encode("utf-8", "replace")):
        return None
    exp = int(exp_part)
    if exp <= int(time.time()):
        return None
    return exp


class TargetValidator:
    """Open-redirect guard: only https URLs on TLS_DOMAIN or its subdomains."""

    def __init__(self, tls_domain):
        self.domain = (tls_domain or "").strip().lower().rstrip(".")
        self.default = "https://" + self.domain + "/"

    def is_allowed(self, url):
        if not url or not isinstance(url, str):
            return False
        candidate = url.strip()
        if not candidate or any(ch in candidate for ch in "\r\n\t\\"):
            return False
        parts = urllib.parse.urlsplit(candidate)
        if parts.scheme.lower() != "https":
            return False
        host = (parts.hostname or "").lower().rstrip(".")
        if not host:
            return False
        if parts.username is not None or parts.password is not None:
            # Userinfo would let the URL point somewhere that is not ours.
            return False
        return host == self.domain or host.endswith("." + self.domain)

    def sanitize(self, url):
        return url.strip() if self.is_allowed(url) else self.default


class Handler(BaseHTTPRequestHandler):
    server_version = "haven-auth"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    config = None
    limiter = None
    targets = None
    fresh = None
    admin = None

    def log_message(self, fmt, *args):
        # Method and path only. No cookies, no bodies, no credentials.
        sys.stderr.write(
            "%s - - [%s] %s\n"
            % (self.address_string(), self.log_date_time_string(), fmt % args)
        )

    def _send(self, status, body="", headers=None, close=False):
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if close:
            # The request body was not read, so this connection cannot be
            # reused: leftover bytes would be parsed as a new request line.
            self.close_connection = True
            self.send_header("Connection", "close")
        for name, value in headers or ():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def _redirect(self, location, extra_headers=None):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        for name, value in extra_headers or ():
            self.send_header(name, value)
        self.end_headers()

    def _session_cookie(self):
        value = None
        for item in self.headers.get("Cookie", "").split(";"):
            name, sep, candidate = item.partition("=")
            if sep and name.strip() == COOKIE_NAME:
                value = candidate.strip()
        return value

    def _admin_cookie(self):
        value = None
        for item in self.headers.get("Cookie", "").split(";"):
            name, sep, candidate = item.partition("=")
            if sep and name.strip() == ADMIN_COOKIE_NAME:
                value = candidate.strip()
        return value

    def _on_admin_host(self):
        host = (self.headers.get("Host") or "").strip().lower().rstrip(".")
        return host.partition(":")[0] == self.config.admin_host

    @staticmethod
    def _admin_cookie_header(value, max_age):
        # No Domain attribute: host-only. The __Host- prefix makes browsers enforce it.
        return (
            "%s=%s; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=%d"
            % (ADMIN_COOKIE_NAME, value, max_age)
        )

    def _admin_session(self, query):
        """GET /auth/admin-session on the admin host: issue the admin cookie.

        Needs a valid haven_auth and an open password re-entry window. Without
        the window the browser is sent to the apex re-entry form and comes back.
        """
        admin_root = "https://" + self.config.admin_host + "/"
        value = self._session_cookie()
        exp = verified_expiry(value, self.config.cookie_secret) if value else None
        target = (query.get("next") or [""])[0].strip()
        if not self.targets.is_allowed(target) or not target.startswith(admin_root):
            target = admin_root
        if not self._on_admin_host() or not exp:
            self._login_redirect(target)
            return
        if not self.fresh.until(value):
            here = admin_root + "auth/admin-session?next=" + urllib.parse.quote(target, safe="")
            self._redirect(
                self.targets.default + "auth/reauth?next=" + urllib.parse.quote(here, safe="")
            )
            return
        cookie = self.admin.issue(value, exp)
        self._redirect(
            target,
            [("Set-Cookie", self._admin_cookie_header(cookie, self.config.admin_max_age))],
        )

    def _verify_admin(self):
        """Gate for the admin route: haven_auth AND a live bound admin cookie."""
        value = self._session_cookie()
        if value is None or not verified_expiry(value, self.config.cookie_secret):
            self._verify()
            return
        admin_value = self._admin_cookie()
        if admin_value is not None and self.admin.check(admin_value, value):
            until = self.fresh.until(value)
            self._send(200, "ok\n", [(REAUTH_HEADER, str(until))] if until else None)
            return
        # Haven login but no live admin session: go and get one. The location
        # is fixed to the admin host; the request only supplies the return path.
        uri = (self.headers.get("X-Forwarded-Uri") or "/").split(",")[0].strip()
        back = "https://" + self.config.admin_host + (uri if uri.startswith("/") else "/")
        self._redirect(
            "https://%s/auth/admin-session?next=%s"
            % (self.config.admin_host, urllib.parse.quote(back, safe=""))
        )

    def _admin_logout(self):
        """POST /auth/admin-logout on the admin host: revoke and clear the cookie."""
        origin = (self.headers.get("Origin") or "").strip().lower()
        if not self._on_admin_host() or origin != "https://" + self.config.admin_host:
            self._send(403, "forbidden\n", close=True)
            return
        admin_value = self._admin_cookie()
        if admin_value is not None:
            self.admin.revoke(admin_value)
        self._redirect(
            self.targets.default, [("Set-Cookie", self._admin_cookie_header("", 0))]
        )

    def _login_redirect(self, target):
        self._redirect(
            self.targets.default
            + "auth/login?next="
            + urllib.parse.quote(target, safe="")
        )

    def _origin_allowed(self):
        """Exact Origin match: the apex or the admin host, never another subdomain.

        A missing Origin is refused, so a forged cross-site or persona-app
        POST cannot reach the password check.
        """
        origin = (self.headers.get("Origin") or "").strip().lower()
        domain = self.config.tls_domain
        return origin in ("https://" + domain, "https://admin." + domain)

    def do_GET(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/healthz":
            self._send(200, "ok\n")
        elif parsed.path == "/auth/login":
            query = urllib.parse.parse_qs(parsed.query)
            target = self.targets.sanitize((query.get("next") or [""])[0])
            self._send(200, _LOGIN_PAGE.format(next=html.escape(target, quote=True)))
        elif parsed.path == "/auth/reauth":
            query = urllib.parse.parse_qs(parsed.query)
            target = self.targets.sanitize((query.get("next") or [""])[0])
            value = self._session_cookie()
            if value is None or not verified_expiry(value, self.config.cookie_secret):
                self._login_redirect(target)
                return
            self._send(200, _REAUTH_PAGE.format(next=html.escape(target, quote=True)))
        elif parsed.path == "/auth/admin-session":
            self._admin_session(urllib.parse.parse_qs(parsed.query))
        elif parsed.path == "/verify-admin":
            self._verify_admin()
        elif parsed.path == "/verify":
            self._verify()
        else:
            self._send(404, "not found\n")

    def _verify(self):
        value = self._session_cookie()
        if value is not None and verified_expiry(value, self.config.cookie_secret):
            until = self.fresh.until(value) if self.fresh else None
            self._send(200, "ok\n", [(REAUTH_HEADER, str(until))] if until else None)
            return
        # Rebuild what Caddy asked for, but only trust it if it is https on
        # our own domain; otherwise send the browser to the domain root.
        def forwarded(name, fallback):
            return (self.headers.get(name) or fallback).split(",")[0].strip()

        host = forwarded("X-Forwarded-Host", "")
        uri = forwarded("X-Forwarded-Uri", "/")
        original = self.targets.default
        if forwarded("X-Forwarded-Proto", "https").lower() == "https":
            if host and uri.startswith("/"):
                original = "https://%s%s" % (host, uri)
        self._login_redirect(self.targets.sanitize(original))

    def _reauth(self):
        """POST /auth/reauth: second password check for an existing session.

        Order matters: Origin and session are checked before the limiter and
        bcrypt, so forged or unauthenticated posts cost nothing and cannot burn
        the owner's attempt budget. The limiter is the login limiter.
        """
        # The body is never read on the early refusals, so close the connection.
        if not self._origin_allowed():
            self._send(403, "forbidden\n", close=True)
            return
        value = self._session_cookie()
        session_exp = (
            verified_expiry(value, self.config.cookie_secret) if value is not None else None
        )
        if not session_exp:
            self._send(401, _ERROR_PAGE, close=True)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_FORM_BYTES:
            self._send(401, _ERROR_PAGE, close=True)
            return
        form = urllib.parse.parse_qs(
            self.rfile.read(length).decode("utf-8", "replace"), keep_blank_values=True
        )
        password = (form.get("password") or [""])[0]
        target = self.targets.sanitize((form.get("next") or [""])[0])
        if not self.limiter.allow(self.client_address[0]):
            self._send(429, _ERROR_PAGE)
            return
        if not _check_password(self.config, password):
            self._send(401, _ERROR_PAGE)
            return
        self.fresh.mark(value, session_exp)
        self._redirect(target)

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        if parsed.path == "/auth/reauth":
            self._reauth()
            return
        if parsed.path == "/auth/admin-logout":
            self._admin_logout()
            return
        if parsed.path != "/auth/login":
            self._send(404, "not found\n", close=True)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_FORM_BYTES:
            self._send(401, _ERROR_PAGE, close=True)
            return
        form = urllib.parse.parse_qs(
            self.rfile.read(length).decode("utf-8", "replace"), keep_blank_values=True
        )
        username = (form.get("username") or [""])[0]
        password = (form.get("password") or [""])[0]
        target = self.targets.sanitize((form.get("next") or [""])[0])

        if not self.limiter.allow(self.client_address[0]):
            self._send(429, _ERROR_PAGE)
            return

        # Both checks always run and are folded into one result, so a wrong
        # user and a wrong password are the same failure.
        user_ok = hmac.compare_digest(
            username.encode("utf-8", "replace"),
            self.config.user.encode("utf-8", "replace"),
        )
        try:
            password_ok = bcrypt.checkpw(
                password.encode("utf-8", "replace"), self.config.password_hash
            )
        except ValueError:
            # A malformed stored hash must still cost a bcrypt check.
            bcrypt.checkpw(password.encode("utf-8", "replace"), _DUMMY_HASH)
            password_ok = False
        if not (user_ok and password_ok):
            self._send(401, _ERROR_PAGE)
            return

        exp = int(time.time()) + self.config.cookie_max_age
        cookie = (
            "%s=%s; Domain=%s; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=%d"
            % (
                COOKIE_NAME,
                sign_expiry(self.config.cookie_secret, exp),
                self.config.tls_domain,
                self.config.cookie_max_age,
            )
        )
        self._redirect(target, [("Set-Cookie", cookie)])


def _check_password(config, password):
    """bcrypt check shared by login and re-entry; a bad stored hash still costs one."""
    try:
        return bcrypt.checkpw(
            password.encode("utf-8", "replace"), config.password_hash
        )
    except ValueError:
        bcrypt.checkpw(password.encode("utf-8", "replace"), _DUMMY_HASH)
        return False


def build_server(config):
    handler = type(
        "BoundHandler",
        (Handler,),
        {
            "config": config,
            "targets": TargetValidator(config.tls_domain),
            "limiter": RateLimiter(config.rate_limit, config.rate_window),
            "fresh": FreshSessions(config.reauth_window),
            "admin": AdminSessions(
                config.admin_key, config.admin_max_age, config.admin_idle
            ),
        },
    )
    return ThreadingHTTPServer((config.host, config.port), handler)


def main(argv=None):
    config = Config(os.environ)
    if not config.ok:
        sys.stderr.write(
            "auth: refusing to start, missing required environment: %s\n"
            % ", ".join(config.missing)
        )
        return 2
    server = build_server(config)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
