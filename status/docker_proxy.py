#!/usr/bin/env python3
"""Read-only Docker API proxy for the status service (ADR-0013 B, #532).

Runs on the host as haven-docker-proxy.service, so it works the same with and
without userns-remap; no container mounts the real Docker socket. It answers
exactly three requests and refuses everything else:

    GET /containers/json
    GET /containers/<name>/json
    GET /containers/<name>/logs?stdout=0|1&stderr=0|1&timestamps=0|1&tail=1..1000

It never forwards client bytes. The request is parsed strictly, then a fresh
upstream request is built from the validated path, so smuggled headers, a
second pipelined request, an Upgrade or a body cannot reach Docker.
Any request that does not fit is refused with 400/403/405/431, never repaired.
"""
import os
import re
import socket
import socketserver
import stat
import sys
import threading

LISTEN = os.getenv("PROXY_SOCKET", "/run/docker-proxy/docker.sock")
UPSTREAM = os.getenv("DOCKER_SOCKET", "/var/run/docker.sock")
MAX_HEAD = 8192
MAX_RESPONSE = 4 * 1024 * 1024
TIMEOUT = 10.0
SLOTS = threading.BoundedSemaphore(8)

NAME = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
HEAD_SAFE = re.compile(rb"[\x20-\x7e]*")
REQUEST_LINE = re.compile(rb"([A-Z]+) (/[A-Za-z0-9/_.=&?-]*) HTTP/1\.[01]")
HEADER = re.compile(rb"([!#$%&'*+.^_`|~0-9A-Za-z-]+):[ \t]*([\x21-\x7e][\x20-\x7e]*)?")
REFUSED_HEADERS = {b"upgrade", b"transfer-encoding", b"expect", b"te", b"trailer"}
LOG_KEYS = {"stdout": {"0", "1"}, "stderr": {"0", "1"}, "timestamps": {"0", "1"}}


class Refused(Exception):
    def __init__(self, code, reason):
        super().__init__(reason)
        self.code = code
        self.reason = reason


def valid_target(target):
    """Return the normalised upstream path for an allowed target, else raise."""
    path, sep, query = target.partition("?")
    if "?" in query or "//" in path or "/." in path or "./" in path:
        raise Refused(403, "path")
    if path == "/containers/json":
        if sep:
            raise Refused(403, "query")
        return path
    parts = path.split("/")
    if len(parts) != 4 or parts[0] != "" or parts[1] != "containers" or not NAME.fullmatch(parts[2]):
        raise Refused(403, "path")
    if parts[3] == "json":
        if sep:
            raise Refused(403, "query")
        return path
    if parts[3] != "logs":
        raise Refused(403, "path")
    seen = {}
    for pair in query.split("&") if sep else ():
        key, eq, value = pair.partition("=")
        if not eq or key in seen:
            raise Refused(403, "query")
        if key == "tail":
            if not re.fullmatch(r"[1-9][0-9]{0,3}", value) or int(value) > 1000:
                raise Refused(403, "query")
        elif key not in LOG_KEYS or value not in LOG_KEYS[key]:
            raise Refused(403, "query")
        seen[key] = value
    if sep and not seen:
        raise Refused(403, "query")
    return path + (sep + query if sep else "")


def parse_request(head):
    """Validate a complete request head (bytes up to and excluding the blank line)."""
    if not HEAD_SAFE.fullmatch(head.replace(b"\r\n", b"")) or b"\n" in head.replace(b"\r\n", b"") \
            or b"\r" in head.replace(b"\r\n", b""):
        raise Refused(400, "bytes")
    lines = head.split(b"\r\n")
    match = REQUEST_LINE.fullmatch(lines[0])
    if not match:
        raise Refused(400, "request line")
    if match.group(1) != b"GET":
        raise Refused(405, "method")
    hosts = 0
    for line in lines[1:]:
        header = HEADER.fullmatch(line)
        if not header:  # includes obsolete folded lines
            raise Refused(400, "header")
        name, value = header.group(1).lower(), header.group(2) or b""
        if name in REFUSED_HEADERS:
            raise Refused(400, "header")
        if name == b"content-length" and value != b"0":
            raise Refused(400, "body")
        if name == b"connection" and value.lower() not in (b"close", b"keep-alive"):
            raise Refused(400, "header")
        hosts += name == b"host"
    if hosts > 1:
        raise Refused(400, "host")
    return valid_target(match.group(2).decode("ascii"))


def read_head(conn):
    data = b""
    while b"\r\n\r\n" not in data:
        stripped = data.replace(b"\r\n", b"")
        if stripped.endswith(b"\r"):
            stripped = stripped[:-1]
        if b"\n" in stripped or b"\r" in stripped:  # bare LF or CR: never a valid head
            raise Refused(400, "bytes")
        if len(data) > MAX_HEAD:
            raise Refused(431, "too large")
        chunk = conn.recv(1024)
        if not chunk:
            raise Refused(400, "incomplete")
        data += chunk
    head, _, rest = data.partition(b"\r\n\r\n")
    if len(head) > MAX_HEAD:
        raise Refused(431, "too large")
    if rest:  # a body or a pipelined second request
        raise Refused(400, "trailing bytes")
    return head


def reply(conn, code, reason):
    body = reason.encode("ascii", "replace")
    conn.sendall(b"HTTP/1.0 %d Refused\r\nContent-Type: text/plain\r\nContent-Length: %d\r\n"
                 b"Connection: close\r\n\r\n%s" % (code, len(body), body))


def forward(conn, path):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as up:
        up.settimeout(TIMEOUT)
        up.connect(UPSTREAM)
        up.sendall(b"GET %s HTTP/1.0\r\nHost: docker\r\nConnection: close\r\n\r\n" % path.encode("ascii"))
        total = 0
        while True:
            chunk = up.recv(65536)
            if not chunk:
                return
            total += len(chunk)
            if total > MAX_RESPONSE:
                return
            conn.sendall(chunk)


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        if not SLOTS.acquire(blocking=False):
            return
        try:
            self.request.settimeout(TIMEOUT)
            try:
                path = parse_request(read_head(self.request))
            except Refused as exc:
                reply(self.request, exc.code, exc.reason)
                return
            try:
                forward(self.request, path)
            except OSError:
                pass
        except OSError:
            pass
        finally:
            SLOTS.release()


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def server_bind(self):
        super().server_bind()
        # Only root and the status group can reach it: the directory is root-owned,
        # setgid and 2750, so the socket already has that group.
        os.chmod(self.server_address, 0o660)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions


def prepare(listen):
    directory = os.path.dirname(listen)
    st = os.lstat(directory)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) & 0o027:
        raise RuntimeError("proxy socket directory must be owned by the proxy user, with no group write and no other access")
    try:
        if stat.S_ISSOCK(os.lstat(listen).st_mode):
            os.unlink(listen)
        else:
            raise RuntimeError("refusing to replace a non-socket")
    except FileNotFoundError:
        pass


def main():
    prepare(LISTEN)
    old = os.umask(0o177)
    try:
        server = Server(LISTEN, Handler)
    finally:
        os.umask(old)
    print(f"[docker-proxy] read-only, listening on {LISTEN}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as exc:
        print(f"[docker-proxy] {exc}", file=sys.stderr)
        sys.exit(1)
