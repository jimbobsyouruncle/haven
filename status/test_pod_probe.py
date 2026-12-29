#!/usr/bin/env python3
"""
FILE: status/test_pod_probe.py
PURPOSE (plain English):
    Offline fixture tests for status/app.py's GPU pod and Matrix server rows
    (the Matrix cases are described at _matrix_cases below). No Docker, no
    network, no root: socket.getaddrinfo is stubbed per case and the env is set
    per case, so each case exercises the real probe_pod() branch it names.

    The tile answers "can the pod be woken?", not "is the pod reachable?". A
    stopped pod is normal, so an unresolved MagicDNS name must never paint the
    panel fail: it reports info when a RunPod API key is configured (the pod can
    be woken) and warn when none is (it cannot).

    Proven here:
      (a) name set, getaddrinfo raises OSError, RUNPOD_KEY_PRESENT=1 -> info,
          hint names --wake-runpod;
      (b) same but RUNPOD_KEY_PRESENT empty -> warn, and never fail;
      (c) getaddrinfo resolves an address outside [IP_ADDRESS]/10 -> fail with
          the existing out-of-mesh hint;
      (d) RUNPOD_HOST unset -> warn;
      (e) every tile has exactly the {name, state, detail, hint} shape, and
          neither detail nor hint leaks the host name or any IP address.

    Against the unpatched status/app.py this harness fails: cases (a) and (b)
    both returned fail there, and the unpatched module had no RUNPOD_KEY_PRESENT
    read at all.

USAGE:
    python3 status/test_pod_probe.py

EXIT CODES:
    0  every assertion passed
    1  one or more assertions failed
"""

import importlib.util
import json
import os
import re
import socket
import sys

PASS = 0
FAIL = 0


def ok(msg: str) -> None:
    global PASS
    PASS += 1
    print(f"ok   {msg}")


def bad(msg: str) -> None:
    global FAIL
    FAIL += 1
    print(f"FAIL {msg}", file=sys.stderr)


def check(label: str, got, want) -> None:
    if got == want:
        ok(label)
    else:
        bad(f"{label} (want {want!r}, got {got!r})")


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_PATH = os.path.join(REPO_ROOT, "status", "app.py")

HOST_NAME = "pod-abc.tailnet.ts.net"
IP_RE = re.compile(r"\d{1,3}(\.\d{1,3}){3}")


def load_app():
    """Fresh import each call: app.py reads env at import time."""
    spec = importlib.util.spec_from_file_location("status_app_pod_under_test", APP_PATH)
    if spec is None or spec.loader is None:
        print(f"FAIL cannot load {APP_PATH}", file=sys.stderr)
        sys.exit(1)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def set_env(host, key_present):
    if host is None:
        os.environ.pop("RUNPOD_HOST", None)
    else:
        os.environ["RUNPOD_HOST"] = host
    if key_present is None:
        os.environ.pop("RUNPOD_KEY_PRESENT", None)
    else:
        os.environ["RUNPOD_KEY_PRESENT"] = key_present


def stub_getaddrinfo(behavior):
    """behavior: 'raise' or a string address to resolve."""
    def fake(*args, **kwargs):
        if behavior == "raise":
            raise OSError("Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (behavior, 0))]
    socket.getaddrinfo = fake


def shape(tile):
    check("tile has exactly the {name,state,detail,hint} shape",
          sorted(tile.keys()), ["detail", "hint", "name", "state"])
    check("tile is named 'GPU pod'", tile["name"], "GPU pod")


def no_leak(label, tile):
    # Never echo the value: RUNPOD_HOST is masked in all output, including CI.
    blob = f"{tile['detail']} {tile['hint']}"
    if HOST_NAME in blob:
        bad(f"{label}: the MagicDNS host name leaked into detail/hint")
    else:
        ok(f"{label}: host name absent from detail/hint")
    if IP_RE.search(blob):
        bad(f"{label}: an IP address leaked into detail/hint")
    else:
        ok(f"{label}: no IP address in detail/hint")


# --- the Matrix server row (#668) ------------------------------------------
# One case per row of the issue's table. docker_get is a stub; the last case
# uses the real one against a socket that is not there. The fake Docker data
# carries a server name, an account, a room ID and a log line: none may leave.
_PRIVATE = ("chat.private.test", "alice", "!room", "SYNAPSE-LOG-LINE")
_INSPECT = "/containers/haven-synapse/json"


def _inspect(status, health=None):
    state = {"Status": status}
    if health:
        state["Health"] = {"Status": health, "Log": [
            {"Output": "SYNAPSE-LOG-LINE @alice:chat.private.test !room:chat.private.test"}]}
    return json.dumps({"State": state,
                       "Config": {"Env": ["SERVER_NAME=chat.private.test"]}}).encode()


def _listing(*names):
    return json.dumps([{"Names": ["/" + name]} for name in names]).encode()


def _matrix_app(flag, answers):
    if flag is None:
        os.environ.pop("HAVEN_MATRIX_STATUS", None)
    else:
        os.environ["HAVEN_MATRIX_STATUS"] = flag
    app = load_app()
    app.asked = []

    def fake(path, timeout=5.0):
        app.asked.append(path)
        return answers.get(path)
    app.docker_get = fake
    return app


def _row(state, detail, hint=""):
    return {"name": "Matrix server", "state": state, "detail": detail, "hint": hint}


def _others_ok(app):
    """Every other probe answers ok, so overall shows the Matrix row alone."""
    fine = {"name": "x", "state": "ok", "detail": "", "hint": ""}
    app.probe_http = lambda *a: dict(fine)
    for name in ("probe_pod", "probe_models", "probe_backups", "probe_data"):
        setattr(app, name, lambda: dict(fine))
    for name in ("probe_containers", "probe_resources", "probe_jobs", "recent_errors"):
        setattr(app, name, lambda: [])
    app.container_logs = lambda *a: []
    app._CACHE_TTL = 0


def _matrix_cases():
    logs = "docker logs --tail 50 haven-synapse"
    unit = "systemctl status haven-matrix"
    unknown = _row("warn", "cannot tell", "sudo ./install.sh")
    missing = _row("fail", "container not found", "sudo ./install.sh")
    bad_logs = _row("fail", "not answering its health check", logs)
    running = {_INSPECT: _inspect("running", "healthy")}
    cases = [
        ("off", "off", running, _row("info", "off"), "ok"),
        ("healthy", "on", running, _row("ok", "running"), "ok"),
        ("starting", "on", {_INSPECT: _inspect("running", "starting")},
         _row("warn", "starting up"), "warn"),
        ("unhealthy", "on", {_INSPECT: _inspect("running", "unhealthy")}, bad_logs, "fail"),
        ("restarting", "on", {_INSPECT: _inspect("restarting", "unhealthy")}, bad_logs, "fail"),
        ("stopped", "on", {_INSPECT: _inspect("exited", "unhealthy")},
         _row("fail", "stopped", unit), "fail"),
        ("paused", "on", {_INSPECT: _inspect("paused", "healthy")},
         _row("warn", "paused", "docker unpause haven-synapse"), "warn"),
        ("missing", "on", {"/containers/json": _listing("ollama", "haven-synapse-old")},
         missing, "fail"),
        ("nothing runs", "on", {"/containers/json": b"[]"}, missing, "fail"),
        ("left out", "left_out", running,
         _row("fail", "left out of the last deploy",
              "sudo ./scripts/matrix-server.sh status"), "fail"),
        ("proxy unreachable", "on", {}, unknown, "warn"),
        ("inspect fails for a listed container", "on",
         {"/containers/json": _listing("haven-synapse")}, unknown, "warn"),
        ("unreadable list", "on", {"/containers/json": b"not json"}, unknown, "warn"),
        ("unreadable inspect", "on", {_INSPECT: b"not json"}, unknown, "warn"),
        ("no health check", "on", {_INSPECT: _inspect("running")}, unknown, "warn"),
        ("flag unset", None, running, unknown, "warn"),
        ("flag empty", "", running, unknown, "warn"),
        ("flag unexpected", "yes", running, unknown, "warn"),
    ]
    for label, flag, answers, want, overall in cases:
        app = _matrix_app(flag, answers)
        check(f"matrix {label}: row", app.probe_matrix(), want)
        _others_ok(app)
        data = app.collect_status()
        check(f"matrix {label}: in Services",
              [r for r in data["services"] if r["name"] == "Matrix server"], [want])
        check(f"matrix {label}: overall", data["overall"], overall)
        check(f"matrix {label}: names and state in /status/api",
              {"name": "Matrix server", "state": want["state"]}
              in app.small_summary(data)["services"], True)
        out = json.dumps(data) + app.build_diagnostic()
        check(f"matrix {label}: bundle has the row", "Matrix server" in out, True)
        check(f"matrix {label}: nothing private", [w for w in _PRIVATE if w in out], [])
        check(f"matrix {label}: Docker is asked for nothing else",
              sorted(set(app.asked) - {_INSPECT, "/containers/json"}), [])

    os.environ["DOCKER_SOCKET"] = os.path.join(REPO_ROOT, "no-such-socket")
    os.environ["HAVEN_MATRIX_STATUS"] = "on"
    check("matrix real docker_get, no socket", load_app().probe_matrix(), unknown)


try:
    _matrix_cases()

    # (a) stopped pod, key present -> info -----------------------------------
    print("== (a) unresolved name, RUNPOD_KEY_PRESENT=1 ==")
    set_env(HOST_NAME, "1")
    stub_getaddrinfo("raise")
    app = load_app()
    check("RUNPOD_KEY_PRESENT read as a presence flag",
          getattr(app, "RUNPOD_KEY_PRESENT", "<missing>"), "1")
    tile = app.probe_pod()
    shape(tile)
    check("(a) unresolved + key -> state info", tile["state"], "info")
    if "--wake-runpod" in tile["hint"]:
        ok("(a) hint names --wake-runpod")
    else:
        bad(f"(a) hint does not name --wake-runpod: {tile['hint']!r}")
    no_leak("(a)", tile)

    # (b) stopped pod, no key -> warn, never fail ----------------------------
    print("\n== (b) unresolved name, RUNPOD_KEY_PRESENT unset ==")
    set_env(HOST_NAME, None)
    stub_getaddrinfo("raise")
    app = load_app()
    tile = app.probe_pod()
    shape(tile)
    check("(b) unresolved + no key -> state warn", tile["state"], "warn")
    if tile["state"] != "fail":
        ok("(b) state is never fail")
    else:
        bad("(b) state is fail")
    no_leak("(b)", tile)

    # (c) resolved outside the mesh -> fail ----------------------------------
    print("\n== (c) resolved address outside [IP_ADDRESS]/10 ==")
    set_env(HOST_NAME, "1")
    stub_getaddrinfo("10.0.0.5")
    app = load_app()
    tile = app.probe_pod()
    shape(tile)
    check("(c) out-of-mesh address -> state fail", tile["state"], "fail")
    if "The pipe will refuse to send prompts" in tile["hint"]:
        ok("(c) hint is the existing out-of-mesh hint")
    else:
        bad(f"(c) unexpected hint: {tile['hint']!r}")
    no_leak("(c)", tile)

    # (d) host unset -> warn -------------------------------------------------
    print("\n== (d) RUNPOD_HOST unset ==")
    set_env(None, "1")
    stub_getaddrinfo("raise")
    app = load_app()
    tile = app.probe_pod()
    shape(tile)
    check("(d) host unset -> state warn", tile["state"], "warn")
    no_leak("(d)", tile)

finally:
    pass

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
