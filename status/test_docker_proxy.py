#!/usr/bin/env python3
"""Offline tests for status/docker_proxy.py: real Unix sockets, a fake Docker."""
import importlib.util
import os
from pathlib import Path
import socket
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parent
app_spec = importlib.util.spec_from_file_location("status_app_for_proxy", ROOT / "app.py")
app = importlib.util.module_from_spec(app_spec)
app_spec.loader.exec_module(app)
spec = importlib.util.spec_from_file_location("docker_proxy_under_test", ROOT / "docker_proxy.py")
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


class FakeDocker(threading.Thread):
    """Records every byte it receives and answers 200 with a marker."""

    def __init__(self, path):
        super().__init__(daemon=True)
        self.received = []
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(path)
        self.sock.listen(8)

    def run(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                data += chunk
            self.received.append(data)
            conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nok")
            conn.close()


class ProxyTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="dpx-")
        self.addCleanup(work.cleanup)
        root = Path(work.name)
        run = root / "run"
        run.mkdir(mode=0o700)
        self.upstream = FakeDocker(str(root / "docker.sock"))
        self.upstream.start()
        self.addCleanup(self.upstream.sock.close)
        self.path = str(run / "docker.sock")
        self.saved = (proxy.UPSTREAM, proxy.LISTEN)
        proxy.UPSTREAM, proxy.LISTEN = str(root / "docker.sock"), self.path
        proxy.prepare(self.path)
        self.server = proxy.Server(self.path, proxy.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

        def stop():
            self.server.shutdown()
            self.server.server_close()
            proxy.UPSTREAM, proxy.LISTEN = self.saved
        self.addCleanup(stop)

    def send(self, raw):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(4)
            client.connect(self.path)
            client.sendall(raw)
            out = b""
            try:
                while chunk := client.recv(4096):
                    out += chunk
            except (ConnectionResetError, BrokenPipeError):
                pass
        return out

    def get(self, target, version="1.1", extra=""):
        return self.send(f"GET {target} HTTP/{version}\r\nHost: docker\r\n{extra}\r\n".encode())

    def assertRefused(self, out):
        self.assertTrue(out.startswith(b"HTTP/1.0 4"), out)
        self.assertEqual(self.upstream.received, [], "a refused request reached Docker")

    # allowed ---------------------------------------------------------------
    def test_allowed_requests_are_rebuilt_not_forwarded(self):
        for target in ("/containers/json", "/containers/haven-status/json", "/containers/ollama/logs",
                       "/containers/open-webui/logs?stdout=1&stderr=1&timestamps=0&tail=40",
                       "/containers/" + "ab" * 32 + "/json"):
            with self.subTest(target=target):
                self.upstream.received.clear()
                out = self.get(target, extra="User-Agent: x\r\nX-Smuggle: 1\r\n")
                self.assertTrue(out.endswith(b"ok") and out.startswith(b"HTTP/1.0 200"), out)
                self.assertEqual(self.upstream.received,
                                 [f"GET {target} HTTP/1.0\r\nHost: docker\r\nConnection: close\r\n\r\n".encode()])

    def test_http_10_client_allowed(self):
        self.assertTrue(self.get("/containers/json", "1.0").endswith(b"ok"))

    # refused verbs -----------------------------------------------------------
    def test_every_other_verb_refused(self):
        for verb in ("POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS", "CONNECT", "TRACE", "get", "BREW"):
            with self.subTest(verb=verb):
                self.assertRefused(self.send(f"{verb} /containers/json HTTP/1.1\r\nHost: d\r\n\r\n".encode()))

    # refused paths -----------------------------------------------------------
    def test_other_paths_refused(self):
        for target in (
            "/", "/version", "/info", "/events", "/images/json", "/volumes", "/networks", "/_ping",
            "/containers", "/containers/", "/containers/json/", "/containers/a/exec", "/containers/a/attach",
            "/containers/a/start", "/containers/a/stop", "/containers/a/kill", "/containers/a/archive",
            "/containers/a/export", "/containers/a/stats", "/containers/a/top", "/containers/a/changes",
            "/containers/a/json/x", "/containers/a/logs/x", "/containers/prune", "/containers/create",
            "/v1.43/containers/json", "/containers/a/b/json", "/exec/abc/start", "/build", "/session",
            "/grpc", "/services", "/swarm", "/plugins", "/system/df", "/distribution/x/json",
        ):
            with self.subTest(target=target):
                self.assertRefused(self.get(target))

    def test_normalisation_tricks_refused(self):
        for target in (
            "/containers/../version", "/containers/a/../../info", "/containers/./json", "/containers/a/./json",
            "/containers//json", "//containers/json", "/containers/%2e%2e/version", "/containers/a%2fjson",
            "/containers/a%2Fjson", "/containers/%2e/json", "/containers/a/json%00", "/containers/a/json%0d%0a",
            "/containers/a\\json", "/containers/A/json", "/containers/-a/json", "/containers/_a/json",
            "/containers/a b/json", "/containers/" + "a" * 65 + "/json", "/containers/a/json#x",
            "/containers/a/json;x", "/containers/a/JSON", "/Containers/a/json", "/containers/a/json/..",
            "/containers/.hidden/json", "/containers/..%2fversion/json",
        ):
            with self.subTest(target=target):
                self.assertRefused(self.get(target))

    def test_absolute_uri_and_authority_forms_refused(self):
        for target in ("http://docker/containers/json", "http://localhost/containers/json",
                       "unix:///var/run/docker.sock/containers/json", "*", "docker:80", "containers/json"):
            with self.subTest(target=target):
                self.assertRefused(self.get(target))

    # refused queries ------------------------------------------------------------
    def test_queries_refused(self):
        for target in (
            "/containers/json?all=1", "/containers/json?", "/containers/a/json?x=1", "/containers/a/json?",
            "/containers/a/logs?follow=1", "/containers/a/logs?follow=true&tail=1", "/containers/a/logs?since=1",
            "/containers/a/logs?tail=0", "/containers/a/logs?tail=1001", "/containers/a/logs?tail=all",
            "/containers/a/logs?tail=-1", "/containers/a/logs?tail=01", "/containers/a/logs?tail=1&tail=2",
            "/containers/a/logs?stdout=2", "/containers/a/logs?stdout=true", "/containers/a/logs?",
            "/containers/a/logs?&", "/containers/a/logs?stdout", "/containers/a/logs?stdout=1&&tail=1",
            "/containers/a/logs?tail=1?x=1", "/containers/a/logs?until=5", "/containers/a/logs?details=1",
            "/containers/a/logs?tail=%31", "/containers/a/logs?tail=1%26follow=1",
        ):
            with self.subTest(target=target):
                self.assertRefused(self.get(target))

    # smuggling, upgrade, hijack ----------------------------------------------------
    def test_upgrade_and_hijack_refused(self):
        for extra in ("Upgrade: tcp\r\n", "Connection: Upgrade\r\nUpgrade: websocket\r\n", "Connection: upgrade\r\n",
                      "Upgrade: h2c\r\nConnection: Upgrade, HTTP2-Settings\r\n", "Expect: 100-continue\r\n", "TE: trailers\r\n"):
            with self.subTest(extra=extra):
                self.assertRefused(self.get("/containers/a/json", extra=extra))

    def test_bodies_and_smuggling_refused(self):
        cases = {
            "content-length": "Content-Length: 5\r\n\r\nhello",
            "chunked": "Transfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
            "te+cl": "Content-Length: 4\r\nTransfer-Encoding: chunked\r\n\r\n",
            "obfuscated te": "Transfer-Encoding : chunked\r\n\r\n",
            "tab te": "Transfer-Encoding:\tchunked\r\n\r\n",
            "folded": "X-A: b\r\n continued\r\n\r\n",
            "bare lf": "X-A: b\nTransfer-Encoding: chunked\r\n\r\n",
            "bare cr": "X-A: b\rTransfer-Encoding: chunked\r\n\r\n",
            "nul": "X-A: b\x00\r\n\r\n",
            "two hosts": "Host: other\r\n\r\n",
            "trailing bytes": "\r\nGET /version HTTP/1.1\r\nHost: d\r\n\r\n",
            "pipelined": "\r\nPOST /containers/a/kill HTTP/1.1\r\nHost: d\r\n\r\n",
        }
        for label, tail in cases.items():
            with self.subTest(case=label):
                self.upstream.received.clear()
                self.assertRefused(self.send(f"GET /containers/json HTTP/1.1\r\nHost: d\r\n{tail}".encode("latin-1")))

    def test_request_line_smuggling_refused(self):
        for raw in (b"GET /containers/json HTTP/1.1 extra\r\nHost: d\r\n\r\n",
                    b"GET  /containers/json HTTP/1.1\r\nHost: d\r\n\r\n",
                    b"GET /containers/json HTTP/2.0\r\nHost: d\r\n\r\n",
                    b"GET /containers/json\r\nHost: d\r\n\r\n",
                    b"GET /containers/json HTTP/1.1\nHost: d\n\n",
                    b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n",
                    b"GET /containers/json HTTP/1.1\r\nHost: d\r\n\r\nGET /version HTTP/1.1\r\n\r\n",
                    b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03\r\n\r\n",
                    b"GET /containers/json\xff HTTP/1.1\r\nHost: d\r\n\r\n"):
            with self.subTest(raw=raw):
                self.assertRefused(self.send(raw))

    def test_oversized_head_refused(self):
        self.assertRefused(self.send(b"GET /containers/json HTTP/1.1\r\nX: " + b"a" * 20000 + b"\r\n\r\n"))

    def test_incomplete_request_does_not_reach_docker(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(4)
            client.connect(self.path)
            client.sendall(b"GET /containers/json HTTP/1.1\r\nHost: d\r\n")
            client.shutdown(socket.SHUT_WR)
            out = client.recv(4096)
        self.assertTrue(out.startswith(b"HTTP/1.0 400"))
        self.assertEqual(self.upstream.received, [])

    def test_every_request_status_issues_is_allowed(self):
        """status/app.py talks to the proxy exactly like it talked to Docker."""
        self.addCleanup(setattr, app, "DOCKER_SOCK", app.DOCKER_SOCK)
        app.DOCKER_SOCK = self.path
        self.assertEqual(app.docker_get("/containers/haven-status/json"), b"ok")
        app.container_logs("open-webui", tail=40)
        self.assertEqual(len(self.upstream.received), 2)
        self.assertIn(b"GET /containers/open-webui/logs?stdout=1&stderr=1&timestamps=0&tail=40 HTTP/1.0",
                      self.upstream.received[1])
        for name in app.WATCHED:
            self.assertRegex(name, proxy.NAME.pattern)

    # sockets ---------------------------------------------------------------------
    def test_socket_is_owner_and_group_only(self):
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o660)

    def test_socket_inherits_the_directory_group(self):
        with tempfile.TemporaryDirectory(prefix="dpx-") as base:
            run = os.path.join(base, "run")
            os.mkdir(run)
            gid = next((g for g in os.getgroups() if g != os.getegid()), None)
            if os.geteuid() == 0:
                gid = 197607
            if gid is None:
                self.skipTest("needs root or a second group")
            os.chown(run, -1, gid)
            os.chmod(run, 0o2750)  # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
            path = os.path.join(run, "docker.sock")
            proxy.prepare(path)
            with proxy.Server(path, proxy.Handler):
                self.assertEqual(os.stat(path).st_gid, gid)

    def test_prepare_refuses_open_directory_and_non_socket(self):
        with tempfile.TemporaryDirectory(prefix="dpx-") as base:
            old = os.umask(0)
            try:
                os.mkdir(os.path.join(base, "open"), 0o755)
                os.mkdir(os.path.join(base, "writable"), 0o770)
                os.mkdir(os.path.join(base, "closed"), 0o700)
            finally:
                os.umask(old)
            with self.assertRaises(RuntimeError):
                proxy.prepare(os.path.join(base, "open", "docker.sock"))
            with self.assertRaises(RuntimeError):
                proxy.prepare(os.path.join(base, "writable", "docker.sock"))
            Path(base, "closed", "docker.sock").write_text("x")
            with self.assertRaises(RuntimeError):
                proxy.prepare(os.path.join(base, "closed", "docker.sock"))

    def test_source_has_no_write_verb_or_exec(self):
        text = (ROOT / "docker_proxy.py").read_text()
        for word in ("POST", "DELETE", "/exec", "/attach"):
            self.assertNotIn(f'"{word}', text.replace("# ", ""))
        self.assertNotIn("subprocess", text)
        self.assertNotIn("import os, sys", text)


if __name__ == "__main__":
    unittest.main()
