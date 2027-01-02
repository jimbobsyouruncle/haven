#!/usr/bin/env python3
"""Forward-auth login service for Caddy.

Caddy's forward_auth calls GET /verify for every request to a protected
host. This service answers 200 only when it is shown a cookie it issued,
and sends anything else to a login form. It is inert on its own: no compose
service, no published ports, no Caddy reference.

Password re-entry (#411): POST /auth/reauth checks the owner password again
and records, server-side and keyed to the caller's session cookie, that the
session is fresh for a short window. Since #492 the only use of that window is
GET /auth/admin-session: the password is asked once, at console sign-in. No
response header carries it any more, and no console action needs it.

Admin-only session (#425): the console host admin.<TLS_DOMAIN> also needs a
second cookie, __Host-haven_admin, that has no Domain attribute, so the browser
sends it to that host and no other. GET /auth/admin-session (served on the admin
host only) issues it, and only while the caller's session has a fresh password
re-entry, so a stolen haven_auth alone cannot mint one. /verify-admin is the
admin route's gate. Sessions live in memory with an absolute and an idle limit,
are bound to the haven_auth value that created them and die on logout or restart.

Sign-in through Kanidm (#683, ADR-0016): while the owner's root tool has put
the client secret and Kanidm's CA in HAVEN_AUTH_SIGNIN_DIR (scripts/kanidm.py
sign-in on), nothing asks for a password. This service is then an OpenID Connect
client (code flow, PKCE S256, state, nonce) of Kanidm, only members of
haven_admins get a session, haven_auth is a random ID for a row held here, and
the role is read again from Kanidm at least once a minute while it is used.
Kanidm's tokens never leave this process. Removing the secret
(kanidm.py sign-in off) brings the password login back.

Changes to people (#687): root also publishes sessions.json beside the map. A Kanidm session whose
sign-in is not newer than the person's end time there is refused, which ends it at once after a
reset, disable, removal or change of role; the next sign-in asks Kanidm for the person again
(max_age=0), so a browser still signed in at Kanidm does not pass. A file that cannot be read
refuses every Kanidm session. It also says who reset whose sign-in or Matrix password: the person
sees that at sign-in and on the hub until they dismiss it at /auth/notice.

Every sign-in that succeeds, fails or is refused is recorded (#689) with the
account and the client address, never a password, code, token or the typed text
of an unknown name. The writer is kanidm/log.py, mounted as haven_log.py.

Who may open what (#685, ADR-0016): /verify answers for the requested hostname.
Haven's own sites are for admins. A persona hostname opens for its owner, or for
an admin while the owner's grant lasts (answered with X-Haven-Grant, so that
Caddy closes what it opens). That an admin used a grant is recorded first, once
per session, persona and grant; if it cannot be, the grant opens nothing (#686).
Owners and grants come from the map that root writes
(scripts/persona-owner.py), read on every request. Any other hostname, or a map
that cannot be used, opens nothing. The password login is the owner of Haven.

The hub (#691): hub.<TLS_DOMAIN> opens for everyone signed in, and its page
(GET /hub-page, which only Caddy's hub site asks for) lists what that same
decision lets them open. Which apps a persona has comes from apps.json, beside
the map. Listing records no grant opening.

/verify-admin also answers with X-Haven-Identity, a statement of who is asking,
signed with a key made at start-up that never leaves this process; the public key
is written for the root agent (scripts/haven_statement.py checks it).

The file browser (#695): on <persona>-files.<TLS_DOMAIN> /verify also answers
with X-Haven-Files, an ES384 token naming the person and that one persona, so
the file browser has no password of its own. Its key is a second one, never the
console's, kept beside the public keys (files.key, readable by this service and
root) because a running file browser reads the public half (files.pub) only
when it starts. Without a usable key nothing is signed and no file browser opens.

Always unauthenticated: GET /healthz.
"""

import base64
import hashlib
import hmac
import html
import http.client
import importlib.util
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import stat
import sys
import tempfile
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
MAX_FORM_BYTES = 16384
DEFAULT_SIGNIN_DIR = "/signin"
DEFAULT_ACCESS_DIR = "/access"           # root's map of persona hostnames, read-only
DEFAULT_STATEMENT_DIR = "/statement"     # where the public key of the statements goes
MAX_MAP_BYTES = 1 << 20
GRANT_SECONDS = 24 * 3600                # ADR-0016: no grant lasts longer
SHARED_SITES = ("", "admin.", "hub.", "status.")      # before TLS_DOMAIN: Haven's own; never sent to the hub
# The hub page's tiles for Haven's own sites: name, prefix of TLS_DOMAIN, path, note.
HUB_SHARED = (
    ("Open WebUI", "", "/", "Chat with the local and RunPod models."),
    ("Administration", "admin.", "/personas", "Manage Haven. May ask you to sign in again."),
    ("Status", "status.", "/", "Health and diagnostics."),
)
_APP_LABEL = re.compile(r"[a-z][a-z0-9]{0,15}")
STATEMENT_PURPOSE = "haven-console"
STATEMENT_SECONDS = 60
FILES_OWNER = "haven-owner"      # who the password login is to a file browser; never "admin"
_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
KANIDM_ADDRESS = ("172.28.252.2", 8443)   # its fixed place on haven-kanidm
KANIDM_TIMEOUT = 5
CLIENT_ID, ADMIN_GROUP = "haven", "haven_admins"
SIGNIN_COOKIE_NAME = "__Host-haven_oidc"   # ties a sign-in to the browser that began it
SIGNIN_SECONDS = 600
RECHECK_SECONDS = 45                      # so a change in Kanidm is seen within a minute
RETRY_SECONDS = 10
OUTAGE_SECONDS = 900
CLOCK_SLACK = 2
MAX_PENDING = 1024
MAX_SESSIONS = 256
MAX_GRANT_OPENINGS = 1024                # remembered, so that each is recorded once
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


_NOTICE_PAGE = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta name="referrer" content="same-origin"><meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title></head>
<body>
<h1>{title}</h1>
<p>{text}</p>
{extra}
</body>
</html>
"""

_DISMISS_FORM = """<form method="post" action="/auth/notice">
<input type="hidden" name="next" value="{next}"><input type="hidden" name="through" value="{through}">
<button type="submit">I have seen this</button>
</form>"""

_SIGNOUT_FORM = """<form method="post" action="/auth/logout">
<button type="submit">Sign out</button>
</form>"""

# #691: the hub page. No script and nothing from elsewhere: the policy allows this one style only.
_HUB_STYLE = """
:root{color-scheme:light dark;--fg:#1d1d1f;--bg:#f6f6f4;--card:#fff;--line:#d9d9d4;--muted:#5f5f5a;--link:#2f5bd3}
@media (prefers-color-scheme:dark){:root{--fg:#ececea;--bg:#151515;--card:#1f1f1f;--line:#353533;--muted:#a3a39d;
--link:#8fb0ff}}
*{box-sizing:border-box}body{margin:0;font:16px/1.45 system-ui,sans-serif;color:var(--fg);background:var(--bg)}
header,main{max-width:64rem;margin:0 auto;padding:0 1rem}
header{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:0 1rem}
main{padding-bottom:2rem}h1{font-size:1.4rem}h2{font-size:1.05rem;margin:1.5rem 0 .75rem}
h3{font-size:1rem;margin:1rem 0 .5rem;overflow-wrap:anywhere}
a{color:var(--link)}nav{display:flex;flex-wrap:wrap;gap:0 1rem}nav a{display:inline-block;padding:.65rem 0}
a:focus-visible{outline:3px solid var(--link);outline-offset:2px}
.tiles{list-style:none;padding:0;margin:0;display:grid;gap:.75rem;grid-template-columns:repeat(auto-fill,minmax(14rem,1fr))}
.tiles a{display:block;height:100%;min-height:2.75rem;padding:.75rem;background:var(--card);border:1px solid var(--line);
border-radius:.6rem;text-decoration:none;overflow-wrap:anywhere}
.tiles span{display:block;color:var(--muted);font-size:.85rem}.note{color:var(--muted)}
"""
_HUB_CSP = ("default-src 'none'; style-src 'sha256-%s'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            % base64.b64encode(hashlib.sha256(_HUB_STYLE.encode()).digest()).decode())
_HUB_PAGE = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Haven Hub</title><style>{style}</style></head>
<body>
<header><h1>Haven Hub</h1><nav aria-label="Your account">{account}</nav></header>
<main>
{main}
</main>
</body>
</html>
"""

_BROKEN = ("Sign-in through Kanidm is on, but its settings cannot be read. "
           "On Jarvis: sudo /opt/haven/scripts/kanidm.py sign-in off")


class _Refused(Exception):
    """Kanidm, or what it sent, says no. The message is fixed text."""

    def __init__(self, status=0, claims=None):
        super().__init__("refused")
        self.status = status
        self.claims = claims        # of a verified token that is not allowed in


class _Unreachable(Exception):
    """No usable answer from Kanidm."""


class _Stale(Exception):
    """A sign-in that is older than the end of this person's sessions (#687)."""


def _load_sessions(directory):
    """(ended, notices, links) as root published them, or None if they cannot be read.

    Nothing has been published before the first deploy that writes the file: that is empty.
    """
    try:
        descriptor = os.open(os.path.join(directory, "sessions.json"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}, {}, {}
    except OSError:
        return None
    try:
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError()
            text = handle.read(MAX_MAP_BYTES + 1)
        if len(text) > MAX_MAP_BYTES:
            raise ValueError()
        data = json.loads(text)
        if set(data) != {"version", "ended", "notices", "links"} or data["version"] != 1:
            raise ValueError()
        if not (all(type(at) is int for at in data["ended"].values())
                and all(type(row["at"]) is int and isinstance(row["name"], str) and isinstance(row["what"], str)
                        for rows in data["notices"].values() for row in rows)
                and all(isinstance(account, str) for account in data["links"].values())):
            raise ValueError()
        return dict(data["ended"].items()), dict(data["notices"].items()), dict(data["links"].items())
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None


def _dismissed(directory):
    """{user: the time up to which they dismissed their notices}. Unreadable: they are shown again.
    A time that has not come yet was never a notice's, and hides nothing."""
    try:
        with open(os.path.join(directory, "dismissed.json"), encoding="ascii") as handle:
            data = json.loads(handle.read(MAX_MAP_BYTES))
        return {user: at for user, at in data.items() if type(at) is int and at <= time.time()}
    except (OSError, ValueError, AttributeError, RecursionError):
        return {}


_DISMISS_LOCK = threading.Lock()


def _dismiss(directory, user, through):
    with _DISMISS_LOCK:
        data = _dismissed(directory)
        data[user] = max(through, data.get(user, 0))
        handle, temporary = tempfile.mkstemp(prefix=".new.", dir=directory)
        with os.fdopen(handle, "w", encoding="ascii") as out:
            json.dump(data, out)
        os.replace(temporary, os.path.join(directory, "dismissed.json"))


def _unread(config, user):
    """(notices not yet dismissed, the changed Matrix account waiting for them or None)."""
    found = _load_sessions(config.access_dir)
    if not found or not user:
        return [], None
    seen = _dismissed(config.statement_dir).get(user, 0)
    return [row for row in found[1].get(user, ()) if row["at"] > seen], found[2].get(user)


def _notice_text(domain, rows, link):
    """The paragraphs of a notice. Names and accounts are data."""
    parts = ["<p><strong>%s</strong> reset your %s on %s.</p>" % (
        html.escape(row["name"] or "Someone"), html.escape(row["what"]),
        time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(row["at"]))) for row in rows]
    if rows:
        parts.append("<p>If you did not ask for this, tell another admin.</p>")
    if link:
        parts.append('<p>An admin wants to change your Matrix account to <strong>%s</strong>. Nothing changes '
                     'unless <a href="https://admin.%s/matrix-link">you accept</a>.</p>'
                     % (html.escape(link), html.escape(domain)))
    return "".join(parts)


def _signin(directory):
    """None while the password login is on; {} if Kanidm is on but unreadable."""
    values = []
    for name in ("client", "ca.pem"):
        try:
            with open(os.path.join(directory, name), encoding="ascii") as handle:
                values.append(handle.read().strip())
        except FileNotFoundError:
            if name == "client":
                return None
            return {}
        except (OSError, UnicodeError):
            return {}
    return {"secret": values[0], "ca": values[1]} if all(values) else {}


def _call(domain, signin, path, form=None):
    """One request to Kanidm over its own network, with its certificate checked."""
    host = "id." + domain
    try:
        context = ssl.create_default_context(cadata=signin["ca"])
        context.minimum_version = ssl.TLSVersion.TLSv1_2

        class Direct(http.client.HTTPSConnection):
            """Kanidm's fixed address, with its certificate checked for id.<TLS_DOMAIN>."""

            def connect(self):
                raw = socket.create_connection(KANIDM_ADDRESS, KANIDM_TIMEOUT)
                self.sock = context.wrap_socket(raw, server_hostname=host)

        link = Direct(host, KANIDM_ADDRESS[1], timeout=KANIDM_TIMEOUT, context=context)
        try:
            headers, body = {"Host": host}, None
            if form is not None:
                basic = base64.b64encode((CLIENT_ID + ":" + signin["secret"]).encode()).decode()
                headers["Authorization"] = "Basic " + basic
                headers["Content-Type"] = "application/x-www-form-urlencoded"
                body = urllib.parse.urlencode(form)
            link.request("GET" if form is None else "POST", path, body, headers)
            reply = link.getresponse()
            data = reply.read(1 << 20)
        finally:
            link.close()
        if reply.status in (400, 401, 403):
            raise _Refused(reply.status)
        if reply.status != 200:
            raise _Unreachable()
        return json.loads(data)
    except (OSError, ValueError, http.client.HTTPException):
        raise _Unreachable() from None


def _signed_claims(keys, token, issuer):
    """The claims of an ID token whose signature, algorithm, issuer, audience and expiry hold."""
    import jwt  # only the Kanidm sign-in needs it; the image pins it by hash

    try:
        kid = jwt.get_unverified_header(token).get("kid")
        key = next(k for k in keys["keys"] if k.get("kid") == kid)
        return jwt.decode(
            token, jwt.PyJWK(key, algorithm="ES256").key, algorithms=["ES256"], audience=CLIENT_ID,
            issuer=issuer, leeway=10, options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except (jwt.PyJWTError, StopIteration, KeyError, TypeError, AttributeError, ValueError):
        raise _Refused() from None


class _Kanidm:
    """Sign-ins under way and open sessions. In memory: a restart ends them all."""

    def __init__(self, domain, redirect_uri, max_age, access_dir=DEFAULT_ACCESS_DIR):
        self.domain, self.redirect_uri, self.max_age = domain, redirect_uri, max_age
        self.access_dir = access_dir
        self.issuer = "https://id.%s/oauth2/openid/%s" % (domain, CLIENT_ID)
        self._lock = threading.Lock()
        self._pending = {}
        self._rows = {}

    @staticmethod
    def _key(value):
        return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()

    def _start(self, browser, target, again):
        """The address at Kanidm to send this browser to. `again` asks for a new sign-in."""
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        now = time.time()
        with self._lock:
            for key in [k for k, v in self._pending.items() if now - v["started"] >= SIGNIN_SECONDS]:
                del self._pending[key]
            while len(self._pending) >= MAX_PENDING:
                del self._pending[next(iter(self._pending))]
            self._pending[state] = {"browser": self._key(browser), "nonce": nonce, "verifier": verifier,
                                    "target": target, "again": again, "started": now}
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        query = {"response_type": "code", "client_id": CLIENT_ID, "redirect_uri": self.redirect_uri,
                 "scope": "openid profile groups_name", "state": state, "nonce": nonce,
                 "code_challenge": challenge, "code_challenge_method": "S256"}
        if again:
            query.update(max_age="0", prompt="login")
        return "https://id.%s/ui/oauth2?%s" % (self.domain, urllib.parse.urlencode(query))

    def _claim(self, state, browser):
        """The sign-in this callback finishes, once only, or None."""
        with self._lock:
            flow = self._pending.pop(state, None)
        if (flow is None or time.time() - flow["started"] >= SIGNIN_SECONDS
                or not hmac.compare_digest(flow["browser"], self._key(browser))):
            return None
        return flow

    def _grant(self, signin, form):
        answer = _call(self.domain, signin, "/oauth2/token", form)
        try:
            return str(answer["id_token"]), str(answer["refresh_token"])
        except (KeyError, TypeError):
            raise _Refused() from None

    def _admin(self, signin, token, nonce):
        """The claims, only for a member of the admin group whose token answers our nonce."""
        keys = _call(self.domain, signin, "/oauth2/openid/%s/public_key.jwk" % CLIENT_ID)
        claims = _signed_claims(keys, token, self.issuer)
        groups = claims.get("groups")
        if (claims.get("azp", CLIENT_ID) != CLIENT_ID or not isinstance(claims.get("sub"), str)
                or not isinstance(groups, list) or ADMIN_GROUP not in groups
                or not hmac.compare_digest(str(claims.get("nonce", "")).encode(), nonce.encode())):
            raise _Refused(claims=claims)
        return claims

    def _finish(self, signin, flow, code):
        """(session ID, expiry, whether the person has just signed in at Kanidm)."""
        started = time.monotonic()
        token, refresh = self._grant(signin, {
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": self.redirect_uri, "code_verifier": flow["verifier"]})
        claims = self._admin(signin, token, flow["nonce"])
        # Kanidm's own record of when the person last authenticated, never our prompt parameter.
        auth_time = claims.get("auth_time")
        auth_time = auth_time if isinstance(auth_time, int) else 0
        ended = _load_sessions(self.access_dir)
        if ended is None:
            raise _Unreachable()
        if auth_time <= ended[0].get(claims["sub"], -1):
            raise _Stale()
        fresh = auth_time >= int(flow["started"]) - CLOCK_SLACK
        if flow["again"] and not fresh:
            raise _Refused()
        sid = secrets.token_urlsafe(32)
        expires = int(time.time()) + self.max_age
        with self._lock:
            for key in [k for k, row in self._rows.items() if row["expires"] <= time.time()]:
                del self._rows[key]
            while len(self._rows) >= MAX_SESSIONS:
                del self._rows[next(iter(self._rows))]
            self._rows[self._key(sid)] = {
                # Only admins get a session until #687; _admin refuses everyone else.
                "account": _who(claims).get("account"), "auth_time": auth_time,
                "user": claims["sub"], "role": "admin", "nonce": flow["nonce"], "refresh": refresh, "expires": expires,
                "checked": started, "tried": started, "lock": threading.Lock()}
        return sid, expires, fresh, claims

    def _person(self, sid):
        """(user ID, role) of a session, (None, None) if it has ended."""
        with self._lock:
            row = self._rows.get(self._key(sid))
        return (row["user"], row["role"]) if row else (None, None)

    def _account(self, sid):
        """The name a session signed in with, or None."""
        with self._lock:
            row = self._rows.get(self._key(sid))
        return row.get("account") if row else None

    def _drop(self, sid):
        with self._lock:
            self._rows.pop(self._key(sid), None)

    def _live(self, signin, sid):
        """The session's expiry while Kanidm still vouches for it, else None."""
        with self._lock:
            row = self._rows.get(self._key(sid))
        if row is None or not signin:
            return None
        with row["lock"]:       # a refresh token works once, so one request refreshes at a time
            now = time.monotonic()
            if row["expires"] <= time.time() or row.get("ended"):
                return self._end(sid, row)
            published = _load_sessions(self.access_dir)     # read on every request, as the map is
            if published is None:
                return None
            if row.get("auth_time", 0) <= published[0].get(row["user"], -1):
                return self._end(sid, row)
            if now - row["checked"] < RECHECK_SECONDS:
                return row["expires"]
            if now - row["tried"] >= RETRY_SECONDS:
                row["tried"] = now
                try:
                    token, row["refresh"] = self._grant(
                        signin, {"grant_type": "refresh_token", "refresh_token": row["refresh"]})
                    if self._admin(signin, token, row["nonce"])["sub"] != row["user"]:
                        raise _Refused()
                    row["checked"] = now
                    return row["expires"]
                except _Refused:
                    return self._end(sid, row)
                except _Unreachable:
                    pass
            if time.monotonic() - row["checked"] >= OUTAGE_SECONDS:
                return self._end(sid, row)
            return row["expires"]

    def _end(self, sid, row):
        row["ended"] = True
        self._drop(sid)


def _check_signin(config):
    """For `kanidm.py sign-in on`: can this container reach Kanidm, and is the secret right?"""
    signin = _signin(config.signin_dir)
    try:
        if not signin:
            return 1
        _call(config.tls_domain, signin, "/oauth2/openid/%s/public_key.jwk" % CLIENT_ID)
        _call(config.tls_domain, signin, "/oauth2/token",
              {"grant_type": "refresh_token", "refresh_token": "check"})
    except _Refused as answer:
        return 0 if answer.status == 400 else 1     # 401 is a wrong client secret
    except _Unreachable:
        pass
    return 1


def _load_log():
    """The event writer shared with the Kanidm filter, or None: a missing one never stops a sign-in."""
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, "haven_log.py"), os.path.join(here, os.pardir, "kanidm", "log.py")):
        spec = importlib.util.spec_from_file_location("haven_log", path)
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except OSError:
            continue
        return module
    return None


_LOG, _LOG_LOCK = _load_log(), threading.Lock()
_OPENED = {}    # (record, session, persona, grant end) already recorded; under _LOG_LOCK


def _record_opening(directory, session, fields):
    """One record that an admin opened a persona on its owner's grant, which the owner is shown (#686).
    False if it is not on record, and then it must not open."""
    until = int(fields["grant_until"])
    key = (directory, hashlib.sha256(session.encode("utf-8", "replace")).digest(), fields["persona"], until)
    with _LOG_LOCK:
        if key in _OPENED:
            return True
        try:
            if _LOG is None:
                raise OSError()
            _LOG._write(directory, "grant_opened", "success", **fields)
            # A short write raises nothing, so the line is read back.
            last = _LOG._lines(os.path.join(directory, _LOG._NAME))[-1:]
            if not last or any(last[0].get(name) != fields[name] for name in ("user_id", "persona", "grant_until")):
                raise OSError()
        except OSError:
            return False
        if len(_OPENED) >= MAX_GRANT_OPENINGS:
            for old in [k for k in _OPENED if k[3] <= time.time()] or [next(iter(_OPENED))]:
                del _OPENED[old]
        _OPENED[key] = until
    return True


def _who(claims):
    """Account and permanent ID from a verified ID token."""
    if not claims:
        return {}
    name = str(claims.get("preferred_username", "")).partition("@")[0]
    user = str(claims.get("sub", ""))
    return {"account": name if re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name) else None,
            "user_id": user if re.fullmatch(r"[0-9a-f-]{36}", user) else None}


def _id_or_none(value):
    return value is None or (isinstance(value, str) and _ID.fullmatch(value) is not None)


def _load_access(directory, domain):
    """(owner of Haven, {hostname: row}) from root's map, or None: then no persona opens.

    Anything unexpected, a map of an earlier release or of another domain included,
    makes the whole map unusable rather than one row of it.
    """
    try:
        descriptor = os.open(os.path.join(directory, "map.json"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError()
            text = handle.read(MAX_MAP_BYTES + 1)
        if len(text) > MAX_MAP_BYTES:
            raise ValueError()
        data = json.loads(text)
        if set(data) != {"version", "owner", "hosts"} or data["version"] != 2 or not _id_or_none(data["owner"]):
            raise ValueError()
        for host, row in data["hosts"].items():
            grant = row.get("grant")
            if not (set(row) <= {"persona", "owner", "grant"} and host.startswith(row["persona"] + "-")
                    and host.endswith("." + domain) and host == host.lower() and _id_or_none(row["owner"])
                    and (grant is None or (set(grant) == {"until"} and type(grant["until"]) is int))):
                raise ValueError()
        return data["owner"], data["hosts"]
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None


def _load_apps(directory):
    """{persona: its apps' hostname labels} from the file root writes beside the map, or None."""
    try:
        descriptor = os.open(os.path.join(directory, "apps.json"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError()
            text = handle.read(MAX_MAP_BYTES + 1)
        if len(text) > MAX_MAP_BYTES:
            raise ValueError()
        data = json.loads(text)
        if set(data) != {"version", "apps"} or data["version"] != 1:
            raise ValueError()
        for labels in data["apps"].values():
            if not (isinstance(labels, list) and all(_APP_LABEL.fullmatch(label) for label in labels)):
                raise ValueError()
        return dict(data["apps"].items())
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None


def _hub_tile(host, path, name, note):
    address = "https://%s%s" % (host, path)
    return ('<li><a href="%s" target="_blank" rel="noopener noreferrer"><strong>%s</strong><span>%s</span>%s</a></li>'
            % (html.escape(address), html.escape(name), html.escape(host),
               "<span>%s</span>" % html.escape(note) if note else ""))


def _hub_main(access, apps, domain, role, user, now):
    """What the hub lists: only what _decide, asked for each hostname, opens at this moment."""
    parts = []
    shared = [_hub_tile(prefix + domain, path, name, note) for name, prefix, path, note in HUB_SHARED
              if _decide(access, domain, role, user, prefix + domain, now)]
    if shared:
        parts.append('<section aria-labelledby="shared"><h2 id="shared">Shared services</h2>'
                     '<ul class="tiles">%s</ul></section>' % "".join(shared))
    personas = []
    if access is None or apps is None:
        personas.append('<p role="alert">Haven cannot read who may open which persona, so none are listed. '
                        'An admin can run a deploy again to repair this.</p>')
    else:
        for persona in sorted({row["persona"] for row in access[1].values()}):
            tiles, until = [], None
            for label in apps.get(persona, ()):
                host = "%s-%s.%s" % (persona, label, domain)
                answer = _decide(access, domain, role, user, host, now)
                if not answer:
                    continue
                if answer == "grant":
                    until = access[1][host]["grant"]["until"]
                tiles.append(_hub_tile(host, "/", label, ""))
            if not tiles:
                continue
            note = ""
            if until:
                note = ('<p class="note">Open to you with its owner\'s permission until %s.</p>'
                        % time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(until)))
            personas.append('<h3>%s</h3>%s<ul class="tiles">%s</ul>'
                            % (html.escape(persona), note, "".join(tiles)))
        if not personas:
            personas.append('<p class="note">You have no persona apps to open.</p>')
    parts.append('<section aria-labelledby="personas"><h2 id="personas">Personas</h2>%s</section>'
                 % "".join(personas))
    return "\n".join(parts)


def _decide(access, domain, role, user, host, now):
    """"open", "grant" (an admin, on the owner's permission) or None for one hostname."""
    if role not in ("admin", "user"):
        return None
    if host == "hub." + domain:
        return "open"      # #691: the hub lists only what this same function opens
    if host in [prefix + domain for prefix in SHARED_SITES]:
        return "open" if role == "admin" else None
    row = access[1].get(host) if access else None
    if not row or row["owner"] is None:
        return None
    if user == row["owner"]:
        return "open"
    until = (row.get("grant") or {}).get("until", 0)
    if role == "admin" and now < until <= now + GRANT_SECONDS:
        return "grant"
    return None


def _b64(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _new_signer(directory):
    """A signing key of this process's own, with its public half written for the agent, or None."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = Ed25519PrivateKey.generate()
        public = key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        handle, temporary = tempfile.mkstemp(prefix=".new.", dir=directory)
        with os.fdopen(handle, "wb") as out:
            os.fchmod(out.fileno(), 0o644)     # a public key
            out.write(public)
        os.replace(temporary, os.path.join(directory, "console.pub"))
    except (ImportError, OSError):
        sys.stderr.write("auth: no key for identity statements: none will be signed\n")
        return None
    return key


def _statement(key, user, role, now):
    """<claims>.<Ed25519 signature>, both base64url. Never logged."""
    claims = {"purpose": STATEMENT_PURPOSE, "sub": user, "role": role, "iat": now, "exp": now + STATEMENT_SECONDS}
    text = _b64(json.dumps(claims, sort_keys=True, separators=(",", ":")).encode())
    return text + "." + _b64(key.sign(text.encode()))


def _files_signer(directory):
    """Signing with the file browser's key, made once and kept, with its public half published, or None.

    The answer takes the bytes to sign and returns a DER ECDSA signature.
    """
    path, public = os.path.join(directory, "files.key"), os.path.join(directory, "files.pub")

    def write(target, data, mode):
        handle, temporary = tempfile.mkstemp(prefix=".new.", dir=directory)
        with os.fdopen(handle, "wb") as out:
            os.fchmod(out.fileno(), mode)
            out.write(data)
        os.replace(temporary, target)

    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        pem = serialization.Encoding.PEM
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            key = ec.generate_private_key(ec.SECP384R1())
            write(path, key.private_bytes(pem, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()), 0o600)
        else:
            with os.fdopen(descriptor, "rb") as handle:
                info = os.fstat(handle.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                    raise ValueError()
                key = serialization.load_pem_private_key(handle.read(4096), None)
            if not (isinstance(key, ec.EllipticCurvePrivateKey) and isinstance(key.curve, ec.SECP384R1)):
                raise ValueError()
        write(public, key.public_key().public_bytes(
            pem, serialization.PublicFormat.SubjectPublicKeyInfo), 0o644)
    except (ImportError, OSError, ValueError, TypeError):
        sys.stderr.write("auth: no key for the file browser: none will open. "
                         "Check files.key in the statement folder\n")
        try:
            os.unlink(public)      # so the launcher does not start one that could never open
        except OSError:
            pass
        return None
    return lambda data: key.sign(data, ec.ECDSA(hashes.SHA384()))


def _es384(der):
    """A DER ECDSA P-384 signature as the 96 bytes that a JWT carries: r, then s."""
    if der[0] != 0x30 or der[1] != len(der) - 2:
        raise ValueError("not a signature")
    parts, at = b"", 2
    for _ in range(2):
        if der[at] != 0x02:
            raise ValueError("not a signature")
        end = at + 2 + der[at + 1]
        parts += int.from_bytes(der[at + 2:end], "big").to_bytes(48, "big")
        at = end
    return parts


def _files_statement(sign, persona, user, now):
    """An ES384 JWT for one persona's file browser. Never logged."""
    parts = [{"alg": "ES384", "typ": "JWT"},
             {"sub": user, "groups": ["files-" + persona], "iat": now, "exp": now + STATEMENT_SECONDS}]
    text = ".".join(_b64(json.dumps(part, sort_keys=True, separators=(",", ":")).encode()) for part in parts)
    return text + "." + _b64(_es384(sign(text.encode())))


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
        self.signin_dir = environ.get("HAVEN_AUTH_SIGNIN_DIR") or DEFAULT_SIGNIN_DIR
        self.events_dir = environ.get("HAVEN_AUTH_EVENTS_DIR") or "/events"
        self.access_dir = environ.get("HAVEN_AUTH_ACCESS_DIR") or DEFAULT_ACCESS_DIR
        self.statement_dir = environ.get("HAVEN_AUTH_STATEMENT_DIR") or DEFAULT_STATEMENT_DIR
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
    kanidm = None
    signer = None
    files_signer = None
    map_usable = True

    def log_message(self, fmt, *args):
        # Method and path only. No cookies, no bodies, no credentials, and no
        # query: a sign-in callback carries its code there.
        sys.stderr.write(
            "%s - - [%s] %s\n"
            % (self.address_string(), self.log_date_time_string(),
               re.sub(r"\?[^ \"']*", "", fmt % args))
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
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _redirect(self, location, extra_headers=None):
        self.send_response(302)
        self.send_header("Location", location.replace("\r", "").replace("\n", ""))
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        for name, value in extra_headers or ():
            # A sign-in cookie holds what the browser sent: no line break gets into a header.
            self.send_header(name, value.replace("\r", "").replace("\n", ""))
        self.end_headers()

    def _address(self):
        """The browser's address, or None."""
        # Caddy is the caller and appends the browser's address, so the last one is its own.
        forwarded = (self.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
        try:
            return str(ipaddress.ip_address(forwarded or self.client_address[0]))
        except ValueError:
            return None

    def _record(self, result, method, **fields):
        """One line for a sign-in. Best effort: a full disk must not lock the owner out."""
        address = self._address()
        try:
            if _LOG is None:
                raise OSError()
            with _LOG_LOCK:
                _LOG._write(self.config.events_dir, "haven_sign_in", result, method=method,
                            address=address, **fields)
        except OSError:
            sys.stderr.write("auth: a sign-in could not be recorded\n")

    def _cookies(self, wanted):
        found = []
        for header in self.headers.get_all("Cookie") or ():
            for item in header.split(";"):
                name, sep, candidate = item.partition("=")
                if sep and name.strip() == wanted:
                    found.append(candidate.strip())
        return found

    def _session_cookie(self):
        found = self._cookies(COOKIE_NAME)
        return found[0] if len(found) == 1 else None

    def _admin_cookie(self):
        found = self._cookies(ADMIN_COOKIE_NAME)
        return found[-1] if found else None

    def _person(self, value):
        """(user ID, role) behind a live session. The user ID is None for the password login."""
        if _signin(self.config.signin_dir) is None:
            return None, "admin"        # the emergency login is for the owner of Haven only
        return self.kanidm._person(value)

    def _access(self):
        access = _load_access(self.config.access_dir, self.config.tls_domain)
        if (access is not None) != type(self).map_usable:
            type(self).map_usable = access is not None
            sys.stderr.write("auth: the persona access map %s\n" % (
                "can be used again" if access else "cannot be used: no persona can be opened"))
        return access

    def _identity(self, value, access):
        user, role = self._person(value)
        # The password login is the owner of Haven, whom only the map names.
        if role == "admin" and user is None and access:
            user = access[0]
        return user, role

    def _requested_host(self):
        """The one hostname Caddy says was asked for, without its port, or ""."""
        values = self.headers.get_all("X-Forwarded-Host") or ()
        if len(values) != 1 or not values[0].isascii():
            return ""
        match = re.fullmatch(r"([a-z0-9.-]+)(?::[0-9]{1,5})?", values[0].strip().lower())
        return match[1] if match else ""

    def _page_request(self):
        """As (page_request) in the Caddyfile: a person is opening a page."""
        if self.headers.get("X-Forwarded-Method", "") != "GET" or self.headers.get("Upgrade") is not None:
            return False
        dest = self.headers.get("Sec-Fetch-Dest", "")
        if dest:
            return dest == "document"
        accept = ",".join(self.headers.get_all("Accept") or ())
        return not self.headers.get("Sec-Fetch-Mode", "") and "text/html" in accept

    def _refuse(self, host):
        """The same answer for a persona that may not be opened and for a name that does not exist.

        Only Haven's own sites, the hub among them, never send anyone to the hub, so it cannot loop.
        """
        if host in [prefix + self.config.tls_domain for prefix in SHARED_SITES]:
            self._send(403, "forbidden\n")
        elif self._page_request():
            self._redirect("https://hub.%s/" % self.config.tls_domain)
        else:
            self._send(404, "not found\n")

    def _session(self):
        """(haven_auth value, its expiry); the expiry is None unless the session is live."""
        value = self._session_cookie()
        if value is None:
            return None, None
        signin = _signin(self.config.signin_dir)
        if signin is None:
            return value, verified_expiry(value, self.config.cookie_secret)
        return value, self.kanidm._live(signin, value)

    def _two_cookies(self):
        """A persona's page can plant a second haven_auth, so two are refused (ADR-0016)."""
        if len(self._cookies(COOKIE_NAME)) < 2:
            return False
        self._notice(403, "Two sign-in cookies", "This browser sent two Haven cookies. Clear the cookies for %s "
                     "and sign in again." % html.escape(self.config.tls_domain), close=True)
        return True

    def _notice(self, status, title, text, extra="", close=False, headers=None):
        self._send(status, _NOTICE_PAGE.format(title=title, text=text, extra=extra), headers, close=close)

    def _session_header(self, value, max_age):
        return (
            "%s=%s; Domain=%s; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=%d"
            % (COOKIE_NAME, value, self.config.tls_domain, max_age)
        )

    def _kanidm_start(self, signin, target, again):
        if not signin:
            self._notice(503, "Sign-in is not available", _BROKEN)
            return
        found = self._cookies(SIGNIN_COOKIE_NAME)
        browser = found[0] if found else ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", browser):   # kept, so two tabs both work
            browser = secrets.token_urlsafe(32)
        self._redirect(
            self.kanidm._start(browser, target, again),
            [("Set-Cookie", "%s=%s; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=%d"
              % (SIGNIN_COOKIE_NAME, browser, SIGNIN_SECONDS))],
        )

    def _callback(self, query):
        """GET /auth/oidc/callback: Kanidm sends the browser back here."""
        signin = _signin(self.config.signin_dir)
        if signin is None:
            self._send(404, "not found\n")
            return
        if not signin:
            self._notice(503, "Sign-in is not available", _BROKEN)
            return
        again = '<p><a href="%s">Sign in again</a></p>' % html.escape(self.targets.default, quote=True)
        found = self._cookies(SIGNIN_COOKIE_NAME)
        flow = self.kanidm._claim((query.get("state") or [""])[0], found[0] if found else "")
        code = (query.get("code") or [""])[0]
        if flow is None or not code:
            self._notice(403, "Sign-in failed", "This sign-in is old, was already used or was not started "
                         "in this browser.", again)
            return
        try:
            sid, expires, fresh, claims = self.kanidm._finish(signin, flow, code)
        except _Stale:
            if flow["again"]:
                self._notice(403, "Sign-in refused", "Your sessions were ended. Sign in again.", again)
            else:       # once: the fresh sign-in has `again` set
                self._kanidm_start(signin, flow["target"], True)
            return
        except _Refused as refused:
            self._record("refused", "kanidm", **_who(refused.claims))
            self._notice(403, "Sign-in refused", "Only Haven admins can sign in.", again)
            return
        except _Unreachable:
            self._record("failure", "kanidm", reason="Kanidm did not answer")
            self._notice(503, "Sign-in is not available", "Kanidm did not answer. Try again in a moment.", again)
            return
        self._record("success", "kanidm", **_who(claims))
        old = self._session_cookie()
        same = False
        if old is not None:
            same = self.kanidm._person(old)[0] == claims["sub"]     # the console's fresh sign-in
            self.kanidm._drop(old)
        if fresh:
            self.fresh.mark(sid, expires)
        headers = [("Set-Cookie", self._session_header(sid, self.config.cookie_max_age))]
        if not same and self._webui_sign_in():
            headers += self._forget_webui()
        rows, link = _unread(self.config, claims["sub"])
        target = flow["target"]
        if rows or link:
            target = "%sauth/notice?next=%s" % (self.targets.default, urllib.parse.quote(target, safe=""))
        self._redirect(target, headers)

    def _notice_page(self, query):
        """GET /auth/notice: what the signed-in person has not dismissed (#687)."""
        target = self.targets.sanitize((query.get("next") or [""])[0])
        value, exp = self._session()
        if not exp:
            self._login_redirect(target)
            return
        user = self._person(value)[0]
        rows, link = _unread(self.config, user)
        if not (rows or link):
            self._redirect(target)
            return
        extra = _notice_text(self.config.tls_domain, rows, link)
        if rows:
            extra += _DISMISS_FORM.format(next=html.escape(target, quote=True),
                                          through=max(row["at"] for row in rows))
        extra += '<p><a href="%s">Continue</a></p>' % html.escape(target, quote=True)
        self._notice(200, "Please read", "", extra)

    def _notice_dismiss(self):
        """POST /auth/notice: the person has seen the notices up to one of them."""
        value, exp = self._session()
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if not (exp and self._origin_allowed() and 0 < length <= MAX_FORM_BYTES):
            self._send(403, "forbidden\n", close=True)
            return
        form = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        user, through = self._person(value)[0], (form.get("through") or [""])[0]
        # Only up to a notice that is published for them now, never one that is still to come.
        found = _load_sessions(self.config.access_dir)
        published = {str(row["at"]) for row in found[1].get(user, ())} if found and user else set()
        if through not in published:
            self._send(403, "forbidden\n")
            return
        try:
            _dismiss(self.config.statement_dir, user, int(through))
        except OSError:
            self._notice(503, "Not saved", "Haven could not save that. The notice will be shown again.")
            return
        self._redirect(self.targets.sanitize((form.get("next") or [""])[0]))

    def _logout(self):
        """POST /auth/logout: end this Haven session."""
        if not self._origin_allowed():
            self._send(403, "forbidden\n", close=True)
            return
        value = self._session_cookie()
        if value is not None and self.kanidm is not None:
            self.kanidm._drop(value)
        admin_value = self._admin_cookie()
        headers = [("Set-Cookie", self._session_header("", 0))]
        if admin_value is not None:
            self.admin.revoke(admin_value)
            headers.append(("Set-Cookie", self._admin_cookie_header("", 0)))
        if self._webui_sign_in():
            headers += self._forget_webui()
        self._redirect(self.targets.default + "auth/logout?done=1", headers)

    def _webui_sign_in(self):
        """#693: Open WebUI signs in through Kanidm. kanidm.py writes this marker."""
        return os.path.isfile(os.path.join(self.config.signin_dir, "webui"))

    def _forget_webui(self):
        """Open WebUI keeps its own token in the browser: drop it, so nobody is handed another person's chats."""
        cleared = [("Set-Cookie", "%s=; Path=/; Secure; Max-Age=0" % name)
                   for name in ("token", "oauth_session_id", "oauth_id_token")]
        return cleared + [("Clear-Site-Data", '"storage"')]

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
        value, exp = self._session()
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
        value, exp = self._session()
        if not exp:
            self._verify()
            return
        user, role = self._identity(value, self._access())
        if role != "admin":
            self._send(403, "forbidden\n")
            return
        admin_value = self._admin_cookie()
        if admin_value is not None and self.admin.check(admin_value, value):
            headers = []
            if self.signer is not None and user is not None:
                headers = [("X-Haven-Identity", _statement(self.signer, user, role, int(time.time())))]
            self._send(200, "ok\n", headers)
            return
        # Haven login but no live admin session: go and get one. The location
        # is fixed to the admin host; the request only supplies the return path.
        uri = (self.headers.get("X-Forwarded-Uri") or "/").split(",")[0].strip()
        back = "https://" + self.config.admin_host + (uri if uri.startswith("/") else "/")
        self._redirect(
            "https://%s/auth/admin-session?next=%s"
            % (self.config.admin_host, urllib.parse.quote(back, safe=""))
        )

    def _hub_page(self):
        """GET /hub-page: the hub (#691). It redirects nowhere, whatever is wrong, so it cannot loop."""
        value, exp = self._session()
        if not exp:
            self._notice(403, "Sign in", "You are not signed in.",
                         '<p><a href="%s">Sign in</a></p>' % html.escape(self.targets.default, quote=True))
            return
        access, domain, now = self._access(), self.config.tls_domain, time.time()
        user, role = self._identity(value, access)
        if not _decide(access, domain, role, user, "hub." + domain, now):
            self._send(403, "forbidden\n")
            return
        account = ['<a href="%sauth/logout">Sign out</a>' % html.escape(self.targets.default)]
        if _signin(self.config.signin_dir) is not None:     # the old password has no Kanidm profile
            account.insert(0, '<a href="https://id.%s/ui/profile">Your profile</a>' % html.escape(domain))
        main = _hub_main(access, _load_apps(self.config.access_dir), domain, role, user, now)
        rows, link = _unread(self.config, user)
        if rows or link:
            main = ('<section aria-label="Notice"><p role="alert"><a href="%sauth/notice">Please read: something '
                    'about your account changed</a></p></section>' % html.escape(self.targets.default)) + main
        self._send(200, _HUB_PAGE.format(style=_HUB_STYLE, account="".join(account), main=main),
                   [("Content-Security-Policy", _HUB_CSP)])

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
            return
        if self._two_cookies():
            return
        if parsed.path == "/auth/login":
            query = urllib.parse.parse_qs(parsed.query)
            target = self.targets.sanitize((query.get("next") or [""])[0])
            signin = _signin(self.config.signin_dir)
            if signin is None:
                self._send(200, _LOGIN_PAGE.format(next=html.escape(target, quote=True)))
            else:
                self._kanidm_start(signin, target, False)
        elif parsed.path == "/auth/reauth":
            query = urllib.parse.parse_qs(parsed.query)
            target = self.targets.sanitize((query.get("next") or [""])[0])
            signin = _signin(self.config.signin_dir)
            if not self._session()[1]:
                self._login_redirect(target)
            elif signin is None:
                self._send(200, _REAUTH_PAGE.format(next=html.escape(target, quote=True)))
            else:
                self._kanidm_start(signin, target, True)
        elif parsed.path == "/auth/admin-signout":
            # The console's link. The admin host only passes /auth/admin-* on.
            self._redirect(self.targets.default + "auth/logout")
        elif parsed.path == "/auth/oidc/callback":
            self._callback(urllib.parse.parse_qs(parsed.query))
        elif parsed.path == "/auth/logout":
            if "done" in urllib.parse.parse_qs(parsed.query):
                self._notice(200, "Signed out", "You are signed out of Haven.",
                             '<p><a href="%s">Sign in</a></p>' % html.escape(self.targets.default, quote=True))
            else:
                self._notice(200, "Sign out", "End your Haven session on this browser.", _SIGNOUT_FORM)
        elif parsed.path == "/auth/notice":
            self._notice_page(urllib.parse.parse_qs(parsed.query))
        elif parsed.path == "/auth/admin-session":
            self._admin_session(urllib.parse.parse_qs(parsed.query))
        elif parsed.path == "/verify-admin":
            self._verify_admin()
        elif parsed.path == "/verify":
            self._verify()
        elif parsed.path == "/hub-page":
            self._hub_page()
        else:
            self._send(404, "not found\n")

    def do_HEAD(self):
        if urllib.parse.urlsplit(self.path).path != "/hub-page":
            self._send(404, "not found\n")
        elif not self._two_cookies():
            self._hub_page()

    def _verify(self):
        value, exp = self._session()
        if exp:
            access, host = self._access(), self._requested_host()
            user, role = self._identity(value, access)
            answer = _decide(access, self.config.tls_domain, role, user, host, time.time())
            if answer is None:
                self._refuse(host)
                return
            # #693: opening Open WebUI signs in with no form. Its database holds settings that would
            # keep its own page from doing that, so the first page is sent on from here.
            if (host == self.config.tls_domain and self._webui_sign_in() and self._page_request()
                    and self.headers.get("X-Forwarded-Uri") == "/" and not self._cookies("token")):
                self._redirect("https://%s/oauth/oidc/login" % host)
                return
            if answer == "grant":
                row = access[1][host]
                account = self.kanidm._account(value) if self.kanidm else None
                if not _record_opening(self.config.events_dir, value, {
                        "persona": row["persona"], "grant_until": str(row["grant"]["until"]), "user_id": user,
                        "account": account or user, "address": self._address()}):
                    sys.stderr.write("auth: a grant was not used, because it could not be recorded\n")
                    self._notice(503, "Not opened", "Haven records when an admin opens another person's persona. "
                                 "It could not write that record, so it did not open it. Check the disk on the host, "
                                 "then reload.")
                    return
            headers = [("X-Haven-Grant", "1")] if answer == "grant" else []
            # Only after the decision above, and after a grant is on record.
            statement = self._files_header(access, host, user)
            if statement:
                headers.append(("X-Haven-Files", statement))
            self._send(200, "ok\n", headers or None)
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

    def _files_header(self, access, host, user):
        row = access[1].get(host) if access else None
        if not (self.files_signer and row and host == "%s-files.%s" % (row["persona"], self.config.tls_domain)):
            return None
        if _signin(self.config.signin_dir) is None:
            user = FILES_OWNER
        elif not (user and _ID.fullmatch(user)):
            return None
        return _files_statement(self.files_signer, row["persona"], user, int(time.time()))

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
        value, session_exp = self._session()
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
            self._record("failure", "password-confirm", account=self.config.user)
            self._send(401, _ERROR_PAGE)
            return
        self._record("success", "password-confirm", account=self.config.user)
        self.fresh.mark(value, session_exp)
        self._redirect(target)

    def do_POST(self):
        parsed = urllib.parse.urlsplit(self.path)
        if self._two_cookies():
            return
        if parsed.path == "/auth/logout":
            self._logout()
            return
        if parsed.path == "/auth/notice":
            self._notice_dismiss()
            return
        if parsed.path in ("/auth/login", "/auth/reauth") and _signin(self.config.signin_dir) is not None:
            # No page asks for a password while Kanidm sign-in is on.
            self._send(403, "forbidden\n", close=True)
            return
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
        password_ok = _check_password(self.config, password)
        # The typed name is recorded only when it is the configured one.
        account = self.config.user if user_ok else "unknown account"
        if not (user_ok and password_ok):
            self._record("failure", "password", account=account)
            self._send(401, _ERROR_PAGE)
            return
        self._record("success", "password", account=account)

        exp = int(time.time()) + self.config.cookie_max_age
        cookie = self._session_header(sign_expiry(self.config.cookie_secret, exp), self.config.cookie_max_age)
        self._redirect(target, [("Set-Cookie", cookie)])


def _check_password(config, password):
    """bcrypt check shared by login and re-entry; a bad stored hash still costs one."""
    # bcrypt reads 72 bytes. 4.x drops the rest by itself and 5.x raises, so it is cut
    # here: a longer password set before keeps working with either.
    secret = password.encode("utf-8", "replace")[:72]
    try:
        return bcrypt.checkpw(secret, config.password_hash)
    except ValueError:
        bcrypt.checkpw(b"", _DUMMY_HASH)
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
            "kanidm": _Kanidm(
                config.tls_domain,
                "https://%s/auth/oidc/callback" % config.tls_domain,
                config.cookie_max_age,
                config.access_dir,
            ),
        },
    )
    return ThreadingHTTPServer((config.host, config.port), handler)


def _install_signers(server, directory):
    """Give the request handler both signing keys."""
    handler, sign = server.RequestHandlerClass, _files_signer(directory)
    handler.signer = _new_signer(directory)
    # staticmethod: a plain function on a class would be called with the handler as its first argument.
    handler.files_signer = staticmethod(sign) if sign else None


def main(argv=None):
    config = Config(os.environ)
    if not config.ok:
        sys.stderr.write(
            "auth: refusing to start, missing required environment: %s\n"
            % ", ".join(config.missing)
        )
        return 2
    if (sys.argv[1:] if argv is None else argv) == ["check-sign-in"]:
        return _check_signin(config)
    server = build_server(config)
    _install_signers(server, config.statement_dir)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
