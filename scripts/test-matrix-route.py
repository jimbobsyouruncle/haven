#!/usr/bin/env python3
"""Probe the path rules of the persona route to Matrix (#631) on a live Caddy.

Usage: test-matrix-route.py HOST PORT [--echo | --outsider]

Sends raw requests, so nothing is normalised on the way out. A request passed
the route when the answer carries Caddy's `Via` header; Caddy's own refusal
does not. --echo also checks the headers that a stub server says it received.
--outsider expects every request refused: run it from an address the listener
does not serve. Synthetic values only. Called by test-persona-network.sh.
"""
import re
import socket
import sys

C, M = "/_matrix/client", "/_matrix/media"
V3 = C + "/v3"
ROOM, USER = "%21abc%3Ahaven.test", "%40bot%3Ahaven.test"

# What the pinned Hermes adapter and its mautrix library call.
ALLOWED = [("GET", C + "/versions"), ("OPTIONS", C + "/versions"), ("HEAD", C + "/versions"),
           ("GET", V3 + "/account/whoami"),
           ("GET", V3 + "/sync?timeout=0&filter=%7B%22a%22%3A%22%3B%22%7D"),
           *(("POST", f"{V3}/keys/{name}") for name in
             ("upload", "query", "claim", "device_signing/upload", "signatures/upload")),
           ("PUT", V3 + "/sendToDevice/m.room.encrypted/t1"),
           ("PUT", f"{V3}/rooms/{ROOM}/send/m.room.encrypted/t1"),
           ("GET", f"{V3}/rooms/{ROOM}/state"),
           ("GET", f"{V3}/rooms/{ROOM}/state/m.room.encryption"),
           ("GET", f"{V3}/rooms/{ROOM}/members"), ("GET", f"{V3}/rooms/{ROOM}/joined_members"),
           ("GET", f"{V3}/rooms/{ROOM}/event/%24ev"), ("GET", V3 + "/joined_rooms"),
           ("POST", f"{V3}/join/{ROOM}"), ("POST", f"{V3}/rooms/{ROOM}/leave"),
           ("POST", f"{V3}/rooms/{ROOM}/invite"), ("POST", V3 + "/createRoom"),
           ("PUT", f"{V3}/rooms/{ROOM}/redact/%24ev/t1"),
           ("POST", f"{V3}/rooms/{ROOM}/receipt/m.read/%24ev"),
           ("POST", f"{V3}/rooms/{ROOM}/read_markers"),
           ("PUT", f"{V3}/rooms/{ROOM}/typing/{USER}"), ("PUT", f"{V3}/presence/{USER}/status"),
           ("GET", f"{V3}/profile/{USER}/displayname"),
           ("PUT", f"{V3}/user/{USER}/account_data/m.cross_signing.master"),
           ("POST", f"{V3}/user/{USER}/filter"), ("DELETE", V3 + "/devices/DEV"),
           ("GET", V3 + "/room_keys/version"),
           ("PUT", f"{V3}/room_keys/keys/{ROOM}/ab%2Fcd%2Bef?version=1"),
           ("PUT", f"{V3}/user/{USER}/account_data/m.secret_storage.key.ab%2F%2Fcd"),
           ("POST", M + "/v3/upload?filename=a.bin"), ("GET", M + "/v3/config"),
           ("GET", C + "/v1/media/config"),
           ("GET", C + "/v1/media/download/haven.test/abc"),
           ("GET", C + "/v1/media/thumbnail/haven.test/abc?width=32&height=32"),
           ("GET", M + "/v3/download/haven.test/abc")]

REFUSED = [("GET", target) for target in (
    "/", "/health", "/_matrix", "/_matrix/client", "/_matrix/static/", "/.well-known/matrix/client",
    "/_synapse/admin/v1/server_version", "/_synapse/admin/v2/users", "/_synapse/client/pick_idp",
    "/_matrix/federation/v1/version", "/_matrix/key/v2/server",
    V3 + "/login", C + "/r0/login", C + "/api/v1/login", C + "/v1/login/get_token",
    C + "/unstable/org.matrix.msc3882/login/get_token", V3 + "/register",
    V3 + "/register/available", V3 + "/logout", V3 + "/logout/all", V3 + "/refresh",
    V3 + "/account/password", V3 + "/account/password/email/requestToken",
    V3 + "/account/deactivate", V3 + "/account/3pid", V3 + "/delete_devices",
    V3 + "/admin/whois/" + USER, C + "/r0/admin/whois/" + USER,
    V3 + "/auth/m.login.password/fallback/web", V3 + "/login/sso/redirect", V3 + "/password_policy",
    # Mixed case.
    "/_Matrix/client/versions", "/_matrix/Client/versions", V3 + "/LOGIN", V3 + "/Admin/whois/x",
    # Percent-encoding.
    V3 + "/%6Cogin", V3 + "/%4Cogin", "/_matrix/%63lient/versions", "/%5Fmatrix/client/versions",
    "/_matrix%2Fclient/versions", V3 + "%2Flogin", V3 + "/account%2Fpassword",
    # Dot and empty segments.
    C + "/../../_synapse/admin/v1/server_version", C + "/%2e%2e/%2E%2E/_synapse/admin/v2/users",
    V3 + "/x%2F..%2F..%2F_synapse", "/_synapse/admin/v1/x/../../../_matrix/client/versions",
    C + "/./versions", V3 + "/..", V3 + "/%2e", "//_matrix/client/versions",
    "/_matrix//client/versions", C + "//versions", V3 + "//login", V3 + "/x%2F%2F..",
    # Characters Caddy would re-encode before forwarding.
    V3 + "\\..\\login", V3 + "/x{%2F", V3 + '/a"b',
    # A token in the query would reach Caddy's error log.
    V3 + "/sync?access_token=SENTINEL", V3 + "/sync?a=1&access_token=SENTINEL",
    V3 + "/sync?access%5Ftoken=SENTINEL", V3 + "/sync?access_token=SENTINEL;x",
    V3 + "/sync?x;access_token=SENTINEL", V3 + "/sync?access_token=SENTINEL&y=%zz",
    # Absolute form.
    "http://synapse:8008" + C + "/versions",
)] + [(method, C + "/versions") for method in ("TRACE", "PATCH", "PROPFIND", "get", "CONNECT")]

failures = 0


def check(label, condition):
    global failures
    if not condition:
        print("FAIL: " + label)
        failures += 1


def send(address, payload):
    """Everything the listener answers to these bytes."""
    with socket.create_connection(address, timeout=10) as sock:
        sock.sendall(payload)
        data = b""
        try:
            while chunk := sock.recv(65536):
                data += chunk
        except TimeoutError:
            pass
    return data.decode("latin-1")


def request(address, method, target, headers=""):
    body = "Content-Length: 0\r\n" if method in ("PUT", "POST") else ""
    return send(address, f"{method} {target} HTTP/1.1\r\nHost: matrix.haven.test\r\n"
                         f"{headers}{body}Connection: close\r\n\r\n".encode("latin-1"))


def passed(answer):
    return re.search(r"(?im)^via:.*caddy", answer) is not None


def status(answer):
    found = re.match(r"HTTP/1\.[01] (\d{3})", answer)
    return int(found[1]) if found else 0


def main(host, port, mode=""):
    address = (host, int(port))
    token = "Authorization: Bearer SENTINEL\r\n"
    for method, target in ALLOWED:
        got = passed(request(address, method, target, token))
        check(f"{'refused' if not got else 'served'}: {method} {target}", got != (mode == "--outsider"))
    for method, target in REFUSED:
        answer = request(address, method, target, token)
        check(f"not refused: {method} {target} -> {status(answer)}",
              not passed(answer) and status(answer) in (308, 400, 404, 405, 501))
    # Request smuggling: whatever Caddy makes of the framing, the hidden
    # request is judged on its own and never reaches the server.
    hidden = "GET /_synapse/admin/v1/server_version HTTP/1.1\r\nHost: x\r\n\r\n"
    chunked = "0\r\n\r\n" + hidden
    start = f"POST {V3}/keys/query HTTP/1.1\r\nHost: x\r\n"
    for label, head, body in (
            ("length and chunked", f"Content-Length: {len(chunked)}\r\nTransfer-Encoding: chunked\r\n", chunked),
            ("two lengths", f"Content-Length: 0\r\nContent-Length: {len(hidden)}\r\n", hidden),
            ("unknown transfer encoding", f"Content-Length: {len(chunked)}\r\nTransfer-Encoding: xchunked\r\n", chunked),
            ("space before the colon", f"Content-Length: 0\r\nTransfer-Encoding : chunked\r\n", chunked),
            ("hidden request after the body", "Content-Length: 0\r\n", hidden)):
        answer = send(address, (start + head + "\r\n" + body).encode("latin-1"))
        check(f"smuggled request served ({label})",
              len(re.findall(r"(?im)^via:.*caddy", answer)) <= 1
              and "server_version" not in answer and "/_synapse" not in answer)
    if mode == "--echo":
        answer = request(address, "GET", C + "/versions", token
                         + "X-Forwarded-For: 203.0.113.9\r\nX-Real-IP: 203.0.113.9\r\n"
                           "Forwarded: for=203.0.113.9\r\nCookie: haven_auth=SENTINEL\r\n")
        check("a client address header or cookie reached the server: " + answer,
              "xff=" in answer and "203.0.113.9" not in answer and "cookie=\n" in answer + "\n")
    print(f"{len(ALLOWED)} allowed and {len(REFUSED)} refused requests probed")
    if failures:
        sys.exit(f"FAILURES: {failures}")
    print("Persona Matrix route path rules passed.")


if __name__ == "__main__":
    main(*sys.argv[1:])
