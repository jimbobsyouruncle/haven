#!/usr/bin/env python3
"""
FILE: status/app.py
PURPOSE (plain English):
    A small health API for the stack. The pages moved to the admin console
    (#440, #477); this service now answers whether Haven is up, publishes a
    names-and-states summary, and gives the console the full data over the
    internal network.

WHY THIS IS WRITTEN WITH ONLY THE PYTHON STANDARD LIBRARY:
    No Flask, no FastAPI, no pip install. Fewer dependencies means a smaller
    supply-chain surface and nothing to keep patched. It runs on the stock
    python:3.12-slim image with no build step, which also means no waiting
    for a Docker build on a Raspberry Pi.

SECURITY DESIGN -- please read before modifying:

    1. THIS SERVICE HOLDS NO SECRETS.
       It is deliberately NOT given the .env file, any API key, or any
       credential. It cannot leak what it does not have. If you find yourself
       wanting to add a credential here, reconsider.

    2. IT NEVER READS USER CONTENT.
       Chat databases, uploaded documents and vector stores are measured
       (file sizes, row counts) but never opened for their contents.

    3. IT IS READ-ONLY TOWARDS DOCKER.
       Only HTTP GET requests are issued to the Docker API. There is no code
       path in this file that starts, stops, or changes a container.
       See status/README.md for the important caveat about socket access.

    4. IT SERVES NO FILES FROM DISK.
       There is no static file handler and no user-controlled path is ever
       turned into a filesystem path, so path traversal is not possible.

    5. OUTPUT IS REDACTED ANYWAY.
       Log lines pass through the same redaction patterns as
       collect-diagnostics.sh, as defence in depth, in case a credential
       was written into a log by some upstream component.

    Access control is enforced in front of this service by Caddy, which
    restricts /status to private and Tailscale addresses. This app assumes
    it is never directly exposed to the internet.

ENDPOINTS (through Caddy, allowlisted by path):
    GET  /status/healthz       liveness probe for Docker
    GET  /status/health-summary  ok / warn / fail, HTTP 200 or 503
    GET  /status/api           small JSON: generated, overall, name + state
    GET  /, /status, /hub      302 to https://admin.<TLS_DOMAIN>/status or /hub;
                               plain-text note when TLS is off
ENDPOINTS (internal only, never routed by Caddy; refused when a forwarding
header is present):
    GET  /status/full          the full data, for the admin console
    POST /status/diagnostic    build a bundle for the admin console
"""

from __future__ import annotations

import errno
import http.client
import json
import os
import re
import socket
import socketserver
import sqlite3
import stat
import threading
import time
import urllib.parse
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple

# --- Configuration (all non-secret) -----------------------------------------
LISTEN_PORT = int(os.getenv("STATUS_PORT", "8088"))
BACKUP_SOCKET = os.getenv("STATUS_BACKUP_SOCKET", "")
LOCAL_DOMAIN = os.getenv("LOCAL_DOMAIN", "yourhostname.com")
# Public hostnames only, and both are non-secret. The container still receives
# no credential of any kind.
TLS_ENABLED = os.getenv("TLS_ENABLED", "no")
TLS_DOMAIN = os.getenv("TLS_DOMAIN", "")
DOCKER_SOCK = os.getenv("DOCKER_SOCKET", "/var/run/docker.sock")

OLLAMA_URL = os.getenv("OLLAMA_URL", "http://ollama:11434")
WEBUI_URL = os.getenv("WEBUI_URL", "http://open-webui:8080")

# The truthy set is scripts/lib/tls.sh's tls_is_on(), so the browser-facing
# names agree with what the installer and Caddy treat as "TLS on".
_TLS_ON_VALUES = ("1", "yes", "YES", "Yes", "true", "TRUE", "True")


# Browser-facing console address. Built ONLY from the configured TLS domain,
# never from a request header (Host, X-Forwarded-*), so a redirect cannot be
# steered to another site. A value that is not a plain DNS name is ignored.
_HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+$")

_TLS_OFF_NOTE = (
    "Haven status\n\n"
    "This install serves plain HTTP and has no admin console, so there is no\n"
    "status or hub page here.\n"
    "  /health        ok, warn or fail (HTTP 200 or 503)\n"
    "  /status/api    small JSON summary: each service and check with its state\n"
)


def console_url(page: str) -> Optional[str]:
    """https://admin.<TLS_DOMAIN>/<page>, or None when TLS is off or unset."""
    domain = TLS_DOMAIN.strip().lower()
    if TLS_ENABLED not in _TLS_ON_VALUES or not _HOSTNAME_RE.match(domain):
        return None
    return f"https://admin.{domain}/{page}"


RUNPOD_HOST = os.getenv("RUNPOD_HOST", "")
VLLM_PORT = os.getenv("VLLM_PORT", "8000")
# Presence flag only ("1" when the host set RUNPOD_API_KEY), never the key
# itself: the compose service passes a derived boolean, not a credential.
RUNPOD_KEY_PRESENT = os.getenv("RUNPOD_KEY_PRESENT", "")
# Whether the last deploy had Matrix off, on or left_out (scripts/lib/matrix.sh).
# Anything else means this container cannot tell.
MATRIX_STATUS = os.getenv("HAVEN_MATRIX_STATUS", "")
WEBUI_DATA = os.getenv("WEBUI_DATA_PATH", "/data/webui_data")
BACKUP_LOG = os.getenv("BACKUP_LOG_PATH", "/data/backup.log")
INSTALL_LOG = os.getenv("INSTALL_LOG_PATH", "/data/install.log")

# The journal command a hint names depends on which units this host installed.
# Derived from the install log (already mounted read-only) so no new setting is
# needed. In user mode the strings are exactly what the tile printed before.
BACKUP_USER_HINT = "journalctl --user -u haven-backup.service -n 50"
BACKUP_SYSTEM_HINT = "sudo journalctl -u haven-backup-upload.service -n 50"

WATCHED = [
    "ollama",
    "open-webui",
    "haven-status",
    "haven-proxy",
]

# ---------------------------------------------------------------------------
# Redaction -- mirrors the patterns in collect-diagnostics.sh
# ---------------------------------------------------------------------------
_REDACTIONS: List[Tuple[re.Pattern, str]] = [
    (re.compile(r"rpa_[A-Za-z0-9_-]{8,}"), "<REDACTED:runpod-key>"),
    (re.compile(r"sk-or-v1-[A-Za-z0-9_-]{8,}"), "<REDACTED:openrouter-key>"),
    (re.compile(r"tskey-[A-Za-z0-9_-]{8,}"), "<REDACTED:tailscale-key>"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"), "<REDACTED:aws-key-id>"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "<REDACTED:github-token>"),
    (re.compile(r"\bey[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
     "<REDACTED:jwt>"),
    (re.compile(r"([Bb]earer\s+)[A-Za-z0-9._~+/=-]{12,}"), r"\1<REDACTED:token>"),
    (re.compile(r"([Aa]uthorization:\s*)\S+"), r"\1<REDACTED>"),
    (re.compile(r"((?:api[_-]?key|secret|password|passwd|token)[\"']?\s*[=:]\s*[\"']?)"
                r"[A-Za-z0-9._~+/=-]{8,}", re.I), r"\1<REDACTED>"),
    (re.compile(r"(https?://)[^:@\s/]+:[^@\s]+@"), r"\1<REDACTED:userinfo>@"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "<REDACTED:private-key>"),
    (re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.(\d{1,3})\b"),
     r"100.x.x.\1"),
    (re.compile(r"\b(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}\b"), "<REDACTED:mac>"),
]

def _http_get(url: str, timeout: float):
    """Open only http(s) URLs; urllib would otherwise honour file://."""
    if urllib.parse.urlsplit(url).scheme not in ("http", "https"):
        raise ValueError(f"refusing non-http URL scheme: {url!r}")
    return urllib.request.urlopen(url, timeout=timeout)  # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected

def redact(text: str) -> str:
    """Strip anything credential-shaped. Applied to every log line we emit."""
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


# ---------------------------------------------------------------------------
# Docker API over the unix socket
# ---------------------------------------------------------------------------
class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 5.0):
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def docker_get(path: str, timeout: float = 5.0) -> Optional[bytes]:
    """Issue a GET against the Docker API. Returns None on any failure."""
    try:
        conn = _UnixHTTPConnection(DOCKER_SOCK, timeout=timeout)
        conn.request("GET", path)
        resp = conn.getresponse()
        if resp.status != 200:
            conn.close()
            return None
        body = resp.read()
        conn.close()
        return body
    except Exception:
        return None


def demux_docker_stream(raw: bytes) -> str:
    out: List[str] = []
    i, n = 0, len(raw)
    while i + 8 <= n:
        size = int.from_bytes(raw[i + 4:i + 8], "big")
        i += 8
        if size <= 0 or i + size > n:
            break
        out.append(raw[i:i + size].decode("utf-8", errors="replace"))
        i += size
    if not out:
        return raw.decode("utf-8", errors="replace")
    return "".join(out)


def container_logs(name: str, tail: int = 40) -> List[str]:
    raw = docker_get(
        f"/containers/{name}/logs?stdout=1&stderr=1&timestamps=0&tail={tail}",
        timeout=8.0,
    )
    if raw is None:
        return []
    text = demux_docker_stream(raw)
    return [redact(line) for line in text.splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Individual probes
# ---------------------------------------------------------------------------
def probe_http(name: str, url: str, hint: str) -> Dict[str, Any]:
    started = time.monotonic()
    try:
        with _http_get(url, timeout=5) as resp:
            ms = int((time.monotonic() - started) * 1000)
            if resp.status == 200:
                return {"name": name, "state": "ok",
                        "detail": f"responding in {ms} ms", "hint": ""}
            return {"name": name, "state": "warn",
                    "detail": f"HTTP {resp.status}", "hint": hint}
    except Exception as exc:
        return {"name": name, "state": "fail",
                "detail": type(exc).__name__, "hint": hint}


def probe_containers() -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for name in WATCHED:
        raw = docker_get(f"/containers/{name}/json")
        if raw is None:
            if name in ("haven-status", "haven-proxy"):
                continue
            results.append({"name": name, "state": "fail",
                            "detail": "container not found",
                            "hint": "Run ./install.sh to create it."})
            continue
        try:
            info = json.loads(raw)
        except json.JSONDecodeError:
            continue

        state = info.get("State", {})
        status = state.get("Status", "unknown")
        restarts = info.get("RestartCount", 0)
        health = (state.get("Health") or {}).get("Status")

        if status == "running":
            if health in (None, "healthy"):
                level, detail = "ok", "running"
            elif health == "starting":
                level, detail = "warn", "starting up"
            else:
                level, detail = "warn", f"running but {health}"
            if restarts > 5:
                level = "warn"
                detail += f" · {restarts} restarts"
            hint = ("" if level == "ok"
                    else f"docker compose --env-file .env logs --tail 50 {name}")
        elif status == "paused":
            level, detail = "warn", "paused"
            hint = (f"A backup was interrupted. Resume with: docker unpause {name}")
        else:
            level, detail = "fail", status
            hint = "Run ./install.sh to start it."

        results.append({"name": name, "state": level,
                        "detail": detail, "hint": hint})
    return results


def resolve_pod_address() -> str:
    """Resolve RUNPOD_HOST to one IPv4 address, or "" when it cannot.

    The MagicDNS name is resolved HERE, at probe time, because a RunPod worker's
    mesh address changes whenever the pod is recreated and a stored copy would
    go stale. This container has no `tailscale` binary, so the host-side
    equivalent (`tailscale ip -4`) is unavailable. Its resolver is MagicDNS via
    the `dns:` entry on the status service in docker-compose.yml, which is the
    container-side equivalent of `getent ahostsv4`: getaddrinfo asks that
    resolver. Only AF_INET is requested; the first IPv4 answer wins.
    """
    if not RUNPOD_HOST:
        return ""
    try:
        infos = socket.getaddrinfo(RUNPOD_HOST, VLLM_PORT, socket.AF_INET)
    except OSError:
        return ""
    for info in infos:
        addr = info[4][0]
        if isinstance(addr, str) and re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", addr):
            return addr
    return ""


def probe_pod() -> Dict[str, Any]:
    # Neither the name nor the address ever reaches detail/hint: the page is
    # served to a browser, and this tile is about health, not identity.
    if not RUNPOD_HOST:
        return {"name": "GPU pod", "state": "warn",
                "detail": "GPU pod MagicDNS name not configured",
                "hint": "Start the pod once, then re-run ./install.sh."}
    pod_addr = resolve_pod_address()
    if not pod_addr:
        # An unresolved name means the pod is stopped, which is normal. Wake
        # readiness decides the state: info when a key is configured (the pod
        # can be woken), warn when none is (it cannot). Never fail.
        if RUNPOD_KEY_PRESENT:
            return {"name": "GPU pod", "state": "info",
                    "detail": "stopped (normal — wakes on demand)",
                    "hint": "sudo ./install.sh --wake-runpod"}
        return {"name": "GPU pod", "state": "warn",
                "detail": "stopped and no RunPod API key is configured, so it "
                          "cannot be woken",
                "hint": "Run sudo ./install.sh to set RUNPOD_API_KEY."}
    mesh = re.match(r"^100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.", pod_addr)
    if not mesh:
        return {"name": "GPU pod", "state": "fail",
                "detail": "address is outside the Tailscale mesh range",
                "hint": "The pipe will refuse to send prompts. Re-run ./install.sh."}
    try:
        url = f"http://{pod_addr}:{VLLM_PORT}/v1/models"
        with _http_get(url, timeout=6) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            models = [m.get("id", "?") for m in body.get("data", [])]
            return {"name": "GPU pod", "state": "ok",
                    "detail": f"awake · serving {models[0] if models else 'a model'}",
                    "hint": ""}
    except Exception:
        return {"name": "GPU pod", "state": "info",
                "detail": "stopped (normal — wakes on demand)", "hint": ""}


def _matrix_row(state: str, detail: str, hint: str = "") -> Dict[str, Any]:
    return {"name": "Matrix server", "state": state, "detail": detail, "hint": hint}


def _matrix_listed() -> Optional[bool]:
    """Whether the proxy lists haven-synapse, or None when it cannot be asked."""
    try:
        listed = json.loads(docker_get("/containers/json") or b"")
        return any("/haven-synapse" in (item.get("Names") or []) for item in listed)
    except (ValueError, TypeError, AttributeError):
        return None


def probe_matrix() -> Dict[str, Any]:
    # Only fixed words leave here: the inspect data and Synapse's own output
    # hold the server name, account names and room IDs.
    if MATRIX_STATUS == "off":
        return _matrix_row("info", "off")
    if MATRIX_STATUS == "left_out":
        return _matrix_row("fail", "left out of the last deploy",
                           "sudo ./scripts/matrix-server.sh status")
    unknown = _matrix_row("warn", "cannot tell", "sudo ./install.sh")
    if MATRIX_STATUS != "on":
        return unknown
    raw = docker_get("/containers/haven-synapse/json")
    if raw is None:
        # docker_get gives None for "no such container" and for "no proxy".
        # The list only holds running containers, and answers for the proxy.
        if _matrix_listed() is False:
            return _matrix_row("fail", "container not found", "sudo ./install.sh")
        return unknown
    try:
        state = json.loads(raw)["State"]
        status = state["Status"]
        health = (state.get("Health") or {}).get("Status")
    except (ValueError, KeyError, TypeError, AttributeError):
        return unknown
    logs = "docker logs --tail 50 haven-synapse"
    if status == "paused":
        return _matrix_row("warn", "paused", "docker unpause haven-synapse")
    # "restarting" is a crash loop: its logs say why.
    if status == "restarting" or (status == "running" and health == "unhealthy"):
        return _matrix_row("fail", "not answering its health check", logs)
    if status != "running":
        return _matrix_row("fail", "stopped", "systemctl status haven-matrix")
    if health == "healthy":
        return _matrix_row("ok", "running")
    if health == "starting":
        return _matrix_row("warn", "starting up")
    return unknown


def probe_resources() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    try:
        st = os.statvfs("/data" if os.path.isdir("/data") else "/")
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        pct = int((1 - free / total) * 100) if total else 0
        gb_free = free / (1024 ** 3)
        if pct >= 90:
            lvl, hint = "fail", "Review disk cleanup in deploy/README.md."
        elif pct >= 75:
            lvl, hint = "warn", "Review disk cleanup in deploy/README.md and remove unused models."
        else:
            lvl, hint = "ok", ""
        out.append({"name": "Disk", "state": lvl,
                    "detail": f"{pct}% used · {gb_free:.1f} GB free", "hint": hint})
    except Exception:
        pass

    try:
        info: Dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2:
                    info[parts[0].rstrip(":")] = int(parts[1])
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", 0)
        if total:
            pct = int((1 - avail / total) * 100)
            lvl = "fail" if pct >= 95 else "warn" if pct >= 85 else "ok"
            hint = ("Use a smaller local model — the Pi is swapping."
                    if lvl != "ok" else "")
            out.append({"name": "Memory", "state": lvl,
                        "detail": f"{pct}% used · {avail // 1024} MiB available",
                        "hint": hint})
    except Exception:
        pass
    return out


def probe_models() -> Dict[str, Any]:
    try:
        with _http_get(f"{OLLAMA_URL}/api/tags", timeout=5) as resp:
            models = json.loads(resp.read()).get("models", [])
        if not models:
            return {"name": "Local models", "state": "warn",
                    "detail": "none installed",
                    "hint": "docker exec -it ollama ollama pull llama3.2:3b"}
        names = ", ".join(m.get("name", "?") for m in models[:3])
        extra = f" (+{len(models) - 3} more)" if len(models) > 3 else ""
        return {"name": "Local models", "state": "ok",
                "detail": f"{len(models)} · {names}{extra}", "hint": ""}
    except Exception:
        return {"name": "Local models", "state": "fail",
                "detail": "cannot query Ollama",
                "hint": "Check the ollama container logs."}


ABSENT_BACKUP_DETAIL = "no backup log found"
UNREADABLE_BACKUP_DETAIL = "backup log not readable"
EMPTY_BACKUP_DETAIL = "backup log is empty"
NO_SUCCESS_BACKUP_DETAIL = "no successful backup recorded"


def _owner_ids(path: str) -> str:
    """Owner uid:gid of the log, or "owner unknown" if stat itself fails.

    Numeric ids only: the tile already names the path, and nothing here adds a
    host account name or file content.
    """
    try:
        st = os.stat(path)
    except OSError:
        return "owner unknown"
    return f"owner {st.st_uid}:{st.st_gid}"


def probe_backups() -> Dict[str, Any]:
    if not os.path.exists(BACKUP_LOG):
        return {"name": "Backups", "state": "warn",
                "detail": ABSENT_BACKUP_DETAIL,
                "hint": "Configure backups by re-running ./install.sh."}
    last: Optional[str] = None
    failure_stamps: set = set()
    incomplete = 0
    read_lines = 0
    try:
        with open(BACKUP_LOG, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                read_lines += 1
                if "event=backup_success" in line:
                    match = re.search(r"ts=(\S+)", line)
                    if match:
                        last = match.group(1)
                    # A success resets the counters: report what has happened
                    # since the last fully successful run, not a total that only
                    # ever grows.
                    failure_stamps = set()
                    incomplete = 0
                elif "event=backup_failed" in line:
                    # One failed run logs TWO backup_failed lines (die() logs
                    # one, the ERR trap calls die again), so count DISTINCT ts=
                    # values -- runs -- not lines. A line with no ts= is still
                    # one run, and cannot be merged with another.
                    match = re.search(r"ts=(\S+)", line)
                    failure_stamps.add(match.group(1) if match else line.strip())
                elif "event=backup_incomplete" in line:
                    incomplete += 1
    except OSError:
        # A log that EXISTS but cannot be opened is a DIFFERENT fault from an
        # absent one: the backups may be fine and the reader blind. Say so, and
        # name the identity that failed and the file's owner so the fix (one
        # supplementary gid, or a log mode) is obvious from the tile.
        return {"name": "Backups", "state": "warn",
                "detail": (f"{UNREADABLE_BACKUP_DETAIL} — permission denied for "
                           f"uid {os.geteuid()}, {_owner_ids(BACKUP_LOG)}"),
                "hint": ("Give the status container read access: BACKUP_GROUP_GID "
                         "must be the backup group's gid.")}

    # A zero-byte file (a bind source Docker created empty) has no history yet.
    # It is neither absent nor unreadable, so it says exactly what it is.
    if read_lines == 0:
        return {"name": "Backups", "state": "warn",
                "detail": EMPTY_BACKUP_DETAIL,
                "hint": "The log exists but holds no lines yet; run ./backup/backup.sh."}

    if not last:
        return {"name": "Backups", "state": "warn",
                "detail": NO_SUCCESS_BACKUP_DETAIL,
                "hint": "Run one now: ./backup/backup.sh"}
    try:
        when = datetime.strptime(last, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        hours = int((datetime.now(timezone.utc) - when).total_seconds() // 3600)
    except ValueError:
        return {"name": "Backups", "state": "warn",
                "detail": f"last success {last}", "hint": ""}

    if hours <= 36:
        lvl, hint = "ok", ""
    elif hours <= 168:
        lvl, hint = "warn", _backup_journal_hint()
    else:
        lvl, hint = "fail", "Backups are not running. Try ./backup/backup.sh manually."
    detail = f"last success {hours}h ago"
    failures = len(failure_stamps)
    if failures:
        detail += f" · {failures} failure(s) logged"
    if incomplete:
        detail += f" · {incomplete} incomplete run(s) since the last success"
    return {"name": "Backups", "state": lvl, "detail": detail, "hint": hint}


def probe_data() -> Dict[str, Any]:
    db_path = os.path.join(WEBUI_DATA, "webui.db")
    if not os.path.exists(db_path):
        return {"name": "Data", "state": "warn", "detail": "webui.db not found",
                "hint": "Has Open WebUI started at least once?"}
    try:
        size_mb = os.path.getsize(db_path) / (1024 ** 2)
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3)
        try:
            chats = conn.execute("SELECT COUNT(*) FROM chat").fetchone()[0]
            funcs = conn.execute(
                "SELECT COUNT(*) FROM function WHERE is_active=1").fetchone()[0]
        finally:
            conn.close()
        return {"name": "Data", "state": "ok",
                "detail": f"{chats} chats · {funcs} active function(s) · {size_mb:.1f} MB",
                "hint": ""}
    except Exception as exc:
        return {"name": "Data", "state": "warn",
                "detail": f"could not read ({type(exc).__name__})",
                "hint": "Check integrity: ./doctor.sh"}


# ---------------------------------------------------------------------------
# JOB HISTORY
# ---------------------------------------------------------------------------
_JOB_EVENTS: Dict[str, Tuple[str, str]] = {
    "backup_success":          ("Backup", "ok"),
    "backup_incomplete":       ("Backup", "warn"),
    "backup_failed":           ("Backup", "fail"),
    "backup_run_complete":     ("Backup", "ok"),
    "check_success":           ("Integrity check", "ok"),
    "check_failed":            ("Integrity check", "fail"),
    "restore_success":         ("Restore", "ok"),
    "restore_failed":          ("Restore", "fail"),
    "restore_test_success":    ("Restore rehearsal", "ok"),
    "restore_test_failed":     ("Restore rehearsal", "fail"),
    "restore_test_unverified": ("Restore rehearsal", "warn"),
    "retention_applied":       ("Retention prune", "ok"),
    "retention_failed":        ("Retention prune", "fail"),
    "install_success":         ("Install / deploy", "ok"),
    "install_failed":          ("Install / deploy", "fail"),
    "install_aborted":         ("Install / deploy", "fail"),
    "repo_initialised":        ("Backup repo init", "ok"),
    "models_repulled":         ("Model re-pull", "ok"),
}

_JOB_MAX_AGE_H: Dict[str, Optional[int]] = {
    "Backup": 36,
    "Integrity check": 24 * 45,
    "Restore rehearsal": 24 * 120,
}

_EVENT_RE = re.compile(r"^EVENT\s+ts=(\S+)\s+event=(\S+)(.*)$")


def _parse_events(path: str, limit: int = 4000) -> List[Tuple[str, str, str]]:
    if not os.path.exists(path):
        return []
    out: List[Tuple[str, str, str]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh.readlines()[-limit:]:
                match = _EVENT_RE.match(line.strip())
                if match:
                    out.append((match.group(1), match.group(2), match.group(3).strip()))
    except OSError:
        return []
    return out


def _backup_journal_hint() -> str:
    """The journal command that can actually show this host's backup unit.

    The install log records which mode installed the schedule, and the LAST
    backup_schedule_installed event decides: its argument string carries
    mode=system in system mode and nothing in user mode. Anything else -- no
    such event, mode absent, an unreadable or missing log -- is treated as user
    mode, whose strings are byte-identical to what the tile printed before.
    """
    system = False
    for _stamp, name, rest in _parse_events(INSTALL_LOG):
        if name == "backup_schedule_installed":
            system = "mode=system" in rest
    return BACKUP_SYSTEM_HINT if system else BACKUP_USER_HINT


def _age_hours(stamp: str) -> Optional[int]:
    try:
        when = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return int((datetime.now(timezone.utc) - when).total_seconds() // 3600)
    except ValueError:
        return None


def _humanise(hours: Optional[int]) -> str:
    if hours is None:
        return "unknown"
    if hours < 1:
        return "just now"
    if hours < 24:
        return f"{hours}h ago"
    days = hours // 24
    return f"{days}d ago" if days < 14 else f"{days // 7}w ago"


def probe_jobs() -> List[Dict[str, Any]]:
    events: List[Tuple[str, str, str]] = []
    for path in (BACKUP_LOG, INSTALL_LOG):
        events.extend(_parse_events(path))
    events.sort(key=lambda item: item[0])

    latest: Dict[str, Dict[str, Any]] = {}
    for stamp, name, rest in events:
        mapped = _JOB_EVENTS.get(name)
        if not mapped:
            continue
        label, outcome = mapped
        latest[label] = {"ts": stamp, "outcome": outcome,
                         "event": name, "detail": redact(rest)[:160]}

    jobs: List[Dict[str, Any]] = []
    for label in ("Backup", "Integrity check", "Restore rehearsal",
                  "Retention prune", "Install / deploy"):
        entry = latest.get(label)
        if not entry:
            if label in ("Backup", "Integrity check"):
                jobs.append({"name": label, "state": "warn",
                             "detail": "never run",
                             "hint": "./backup/backup.sh" if label == "Backup"
                                     else "./backup/backup.sh --check"})
            continue

        hours = _age_hours(entry["ts"])
        when = _humanise(hours)
        state = {"ok": "ok", "fail": "fail", "warn": "warn"}.get(entry["outcome"], "info")
        wording = {"ok": "succeeded", "fail": "FAILED", "warn": "incomplete"}
        detail = f"{wording.get(entry['outcome'], entry['outcome'])} {when}"

        hint = ""
        if state == "fail":
            hint = "grep 'event=' backup.log | tail -20"
        else:
            max_age = _JOB_MAX_AGE_H.get(label)
            if max_age and hours is not None and hours > max_age:
                state = "warn"
                detail += " — overdue"
                hint = (_backup_journal_hint()
                        if label == "Backup" else "./backup/backup.sh --check")
        jobs.append({"name": label, "state": state, "detail": detail, "hint": hint})

    jobs.extend(_probe_timers())
    return jobs


def _probe_timers() -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    events = _parse_events(INSTALL_LOG)
    scheduled = any(name == "backup_schedule_installed" for _, name, _ in events)
    disabled = any(name in ("backup_setup_skipped", "backup_setup_declined")
                   for _, name, _ in events)
    if scheduled:
        out.append({"name": "Backup schedule", "state": "ok",
                    "detail": "nightly timer installed (03:15)", "hint": ""})
    elif disabled:
        out.append({"name": "Backup schedule", "state": "warn",
                    "detail": "not configured",
                    "hint": "Re-run ./install.sh to enable nightly backups."})
    return out


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------
def _safe(fn, fallback_name: str):
    try:
        return fn()
    except Exception as exc:
        return {"name": fallback_name, "state": "warn",
                "detail": f"check failed ({type(exc).__name__})", "hint": ""}


_CACHE: Dict[str, Any] = {"at": 0.0, "data": None}
_CACHE_TTL = float(os.getenv("STATUS_CACHE_TTL", "10"))
_CACHE_LOCK = threading.Lock()


def collect_status(force: bool = False) -> Dict[str, Any]:
    if not force and _CACHE_TTL > 0:
        with _CACHE_LOCK:
            if _CACHE["data"] is not None and (time.monotonic() - _CACHE["at"]) < _CACHE_TTL:
                return _CACHE["data"]
    data = _collect_status_uncached()
    if _CACHE_TTL > 0:
        with _CACHE_LOCK:
            _CACHE["at"] = time.monotonic()
            _CACHE["data"] = data
    return data


def _collect_status_uncached() -> Dict[str, Any]:
    with ThreadPoolExecutor(max_workers=11) as pool:
        futures = {
            "webui": pool.submit(_safe, lambda: probe_http(
                "Open WebUI", f"{WEBUI_URL}/health",
                "docker compose --env-file .env logs --tail 50 open-webui"), "Open WebUI"),
            "ollama": pool.submit(_safe, lambda: probe_http(
                "Ollama", f"{OLLAMA_URL}/api/tags",
                "docker compose --env-file .env logs --tail 50 ollama"), "Ollama"),
            "pod": pool.submit(_safe, probe_pod, "GPU pod"),
            "matrix": pool.submit(_safe, probe_matrix, "Matrix server"),
            "containers": pool.submit(_safe, probe_containers, "Containers"),
            "resources": pool.submit(_safe, probe_resources, "Resources"),
            "models": pool.submit(_safe, probe_models, "Local models"),
            "backups": pool.submit(_safe, probe_backups, "Backups"),
            "data": pool.submit(_safe, probe_data, "Data"),
            "jobs": pool.submit(_safe, probe_jobs, "Jobs"),
            "logs": pool.submit(lambda: {
                name: container_logs(name, 40) for name in ("open-webui", "ollama")}),
            "errors": pool.submit(_safe, recent_errors, "Errors"),
        }

        def get(key, default):
            try:
                return futures[key].result(timeout=25)
            except Exception:
                return default

        services = [get("webui", {}), get("ollama", {}), get("pod", {}),
                    get("matrix", {})]
        containers = get("containers", [])
        resources = get("resources", [])
        checks = (containers if isinstance(containers, list) else [containers])
        checks += (resources if isinstance(resources, list) else [resources])
        checks += [get("models", {}), get("backups", {}), get("data", {})]
        jobs_result = get("jobs", [])
        jobs = jobs_result if isinstance(jobs_result, list) else [jobs_result]
        logs = get("logs", {})
        errors = get("errors", [])

    services = [item for item in services if item]
    checks = [item for item in checks if item]

    worst = "ok"
    for item in services + checks + jobs:
        if item["state"] == "fail":
            worst = "fail"
            break
        if item["state"] == "warn":
            worst = "warn"

    return {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "overall": worst,
        "services": services,
        "checks": checks,
        "jobs": jobs,
        "logs": logs if isinstance(logs, dict) else {},
        "errors": errors if isinstance(errors, list) else [],
    }


def recent_errors() -> List[Dict[str, str]]:
    pattern = re.compile(
        r"\b(error|exception|traceback|critical|fatal|refused|timeout|denied|"
        r"failed|request_failed|request_degraded)\b", re.I)
    ignore = re.compile(r"(GET /health|/api/tags|0 failed|failures=0)", re.I)
    found: List[Dict[str, str]] = []
    for name in ("open-webui", "ollama"):
        for line in container_logs(name, 120):
            if pattern.search(line) and not ignore.search(line):
                found.append({"source": name, "line": line[:400]})
    return found[-25:]


# ---------------------------------------------------------------------------
# Diagnostic bundle
# ---------------------------------------------------------------------------
def build_diagnostic() -> str:
    data = collect_status()
    lines: List[str] = []
    add = lines.append

    add("=" * 63)
    add("  haven DIAGNOSTIC BUNDLE (generated from the status page)")
    add("=" * 63)
    add(f"generated : {data['generated']}")
    add(f"overall   : {data['overall'].upper()}")
    add("")
    add("ABOUT THIS FILE")
    add("---------------")
    add("Diagnostics for a self-hosted AI stack: Open WebUI, personas")
    add("and Ollama in Docker on a Raspberry Pi, with cloud inference fallback.")
    add("")
    add("This bundle contains NO credentials. Log lines are additionally passed")
    add("through a redaction filter. No chat content or documents were read.")
    add("")
    add("=" * 63)
    add("  SERVICES")
    add("=" * 63)
    for item in data["services"] + data["checks"]:
        add(f"  [{item['state'].upper():4}] {item['name']:<18} {item['detail']}")
        if item["hint"]:
            add(f"         fix: {item['hint']}")

    add("")
    add("=" * 63)
    add("  SCHEDULED JOBS (last run)")
    add("=" * 63)
    for item in data.get("jobs", []):
        add(f"  [{item['state'].upper():4}] {item['name']:<18} {item['detail']}")
        if item["hint"]:
            add(f"         fix: {item['hint']}")
    if not data.get("jobs"):
        add("  (no job history found)")

    add("")
    add("=" * 63)
    add("  RECENT ERRORS")
    add("=" * 63)
    if data["errors"]:
        for entry in data["errors"]:
            add(f"  [{entry['source']}] {entry['line']}")
    else:
        add("  (none detected)")

    for name, log_lines in data["logs"].items():
        add("")
        add("=" * 63)
        add(f"  LOG TAIL — {name}")
        add("=" * 63)
        for line in log_lines[-40:]:
            add(f"  {line}")

    add("")
    add("=" * 63)
    add("  END OF BUNDLE")
    add("=" * 63)
    return "\n".join(lines)


def small_summary(data: Dict[str, Any]) -> Dict[str, Any]:
    """The public /status/api body: names and states only.

    No detail, hint, log line or error text. Built from an allowlist of two
    keys per row, so a field added to the full data never leaks here.
    """
    def rows(items: Any) -> List[Dict[str, str]]:
        return [{"name": str(i.get("name", "")), "state": str(i.get("state", ""))}
                for i in (items if isinstance(items, list) else []) if isinstance(i, dict)]

    return {
        "generated": data["generated"],
        "overall": data["overall"],
        "services": rows(data.get("services")),
        "checks": rows(data.get("checks")),
        "jobs": rows(data.get("jobs")),
    }


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "haven-status"
    sys_version = ""

    def log_message(self, fmt: str, *args: Any) -> None:
        if os.getenv("STATUS_ACCESS_LOG", "0") == "1":
            super().log_message(fmt, *args)

    def _send(self, code: int, body: bytes, ctype: str,
              extra: Optional[Dict[str, str]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; "
                         "script-src 'unsafe-inline'; connect-src 'self'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _internal_only(self) -> bool:
        """True when this request did not come through a proxy.

        /status/full and /status/diagnostic are for the admin console, which
        reaches this service directly on the internal network. Caddy never
        routes them, and any request that passed through a proxy carries
        forwarding headers (Caddy's reverse_proxy always adds
        X-Forwarded-For), so refuse those here as defence in depth.
        """
        return not any(self.headers.get(h) for h in
                       ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto",
                        "Forwarded", "Via"))

    def _page_redirect(self, page: str) -> None:
        target = console_url(page)
        if target is None:
            self._send(200, _TLS_OFF_NOTE.encode(), "text/plain; charset=utf-8")
        else:
            self._send(302, b"", "text/plain; charset=utf-8", {"Location": target})

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        if path == "/status/healthz":
            self._send(200, b"ok", "text/plain; charset=utf-8")
        elif path == "/status/health-summary":
            try:
                overall = collect_status()["overall"]
            except Exception:
                overall = "fail"
            code = 200 if overall == "ok" else 503
            self._send(code, overall.encode(), "text/plain; charset=utf-8")
        elif path == "/status/api":
            try:
                body = json.dumps(small_summary(collect_status()), indent=2).encode()
            except Exception:
                self._send(503, b"unavailable", "text/plain; charset=utf-8")
                return
            self._send(200, body, "application/json; charset=utf-8")
        elif path == "/status/full" and self._internal_only():
            body = json.dumps(collect_status(), indent=2).encode()
            self._send(200, body, "application/json; charset=utf-8")
        elif path in ("/", "/status"):
            self._page_redirect("status")
        elif path == "/hub":
            self._page_redirect("hub")
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0].rstrip("/")
        if path == "/status/diagnostic" and self._internal_only():
            try:
                body = build_diagnostic().encode()
            except Exception as exc:
                body = f"Diagnostic generation failed: {type(exc).__name__}".encode()
                self._send(500, body, "text/plain; charset=utf-8")
                return
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
            self._send(200, body, "text/plain; charset=utf-8",
                       {"Content-Disposition":
                        f'attachment; filename="haven-diagnostic-{stamp}.txt"'})
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")


class BackupVerifierHandler(BaseHTTPRequestHandler):
    """Private Unix socket: no diagnostics, logs, credentials or general API."""

    def log_message(self, format: str, *args: Any) -> None:
        pass  # No request content in logs.

    def do_GET(self) -> None:
        code, body = 404, b""
        if self.path == "/backup":
            try:
                # Same live reader/identity as the browser tile, without its
                # log details/hints or unrelated service probes/cache.
                state = probe_backups()["state"]
                if state not in ("ok", "warn", "fail"):
                    raise ValueError("invalid backup state")
                code = 200
                body = json.dumps({"name": "Backups", "state": state}).encode()
            except Exception:
                code, body = 503, b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


class BackupVerifierServer(socketserver.UnixStreamServer):
    def get_request(self):
        conn, address = super().get_request()
        conn.settimeout(2)  # A partial local request cannot hold the reader forever.
        return conn, address

    def handle_error(self, request, client_address) -> None:
        pass  # Never log request contents or probe exceptions.


@contextmanager
def backup_verifier_socket(path: str):
    """Serve only inside a pre-provisioned 0700 directory owned by this UID."""
    if not path:
        yield  # Standalone development; Compose always configures the socket.
        return
    if not os.path.isabs(path):
        raise ValueError("backup socket must use an absolute path")
    parent = os.lstat(os.path.dirname(path))
    if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid()
            or stat.S_IMODE(parent.st_mode) != 0o700):
        raise ValueError("backup socket directory must be private and owned by status")
    try:
        old = os.lstat(path)
    except FileNotFoundError:
        old = None
    if old is not None:
        if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.geteuid():
            raise ValueError("refusing non-socket or foreign backup socket")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            try:
                probe.connect(path)
            except OSError as exc:
                if exc.errno != errno.ECONNREFUSED:
                    raise
            else:
                raise ValueError("backup socket is already active")
        os.unlink(path)  # Only a stale socket in the validated private directory.
    with BackupVerifierServer(path, BackupVerifierHandler) as server:
        os.chmod(path, 0o600)
        identity = os.lstat(path)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
            try:
                current = os.lstat(path)
                if (current.st_dev, current.st_ino) == (identity.st_dev, identity.st_ino):
                    os.unlink(path)
            except FileNotFoundError:
                pass


def main() -> None:
    with backup_verifier_socket(BACKUP_SOCKET):
        with ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), Handler) as server:
            server.daemon_threads = True
            print(f"[status] listening on :{LISTEN_PORT}", flush=True)
            print(f"[status] watching docker socket {DOCKER_SOCK}", flush=True)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass


if __name__ == "__main__":
    main()
