#!/usr/bin/env python3
"""Offline tests for haven-admin-agent: real Unix socket, fake persona scripts.

No root, Docker, Caddy or network. The fake scripts record their argv and
stdin and fail on request, so the apply sequence can be checked end to end.
"""
import base64
import fcntl
import importlib.machinery
import importlib.util
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
_loader = importlib.machinery.SourceFileLoader("haven_admin_agent", str(HERE / "haven_admin_agent.py"))
agent = importlib.util.module_from_spec(importlib.util.spec_from_loader(_loader.name, _loader))
_loader.exec_module(agent)

FAKE_SCRIPT = """#!/bin/sh
# Record the call, then fail if the test asked this step to fail.
here="$(dirname "$0")"
name="$(basename "$0")"
{ printf '%s' "$name"; for a in "$@"; do printf ' %s' "$a"; done; printf '\\n'; } >> "$here/calls.log"
if [ "$name" != persona-routes.sh ]; then cat > "$here/$name.stdin"; fi
echo "API_TOKEN=supersecretvalue123 progress for $name"
[ -f "$here/$name.matrix.${2:-}" ] && cat "$here/$name.matrix.${2:-}"
if [ "$name" = provision-persona.sh ] && [ "${2:-}" = --check ]; then
  id="$(sed -n '1s/^PERSONA_ID=//p' "$here/$name.stdin")"
  echo "persona=$id uid=901 gid=901 apps=hermes,files internet=true data_dir=/srv/haven"
fi
[ -e "$here/fail-$name" ] && { echo "failed step $name" >&2; exit 3; }
[ -e "$here/fail-$name.${1:-}" ] && { echo "failed step $name for ${1:-}" >&2; exit 3; }
[ -e "$here/slow-$name" ] && sleep 2
exit 0
"""

# persona-restore.sh (#445): records its argv like the other fakes; --list prints list.out.
FAKE_RESTORE = FAKE_SCRIPT.replace(
    'echo "API_TOKEN', '[ "${1:-}" = --list ] && { [ -e "$here/fail-$name" ] && exit 3; cat "$here/list.out"; exit 0; }\necho "API_TOKEN', 1)

FAKE_APP_CHECK = """import sys
print("hermes hermes 4 192.0.2.4 8501")
print("files files 2 192.0.2.2 8080")
"""

# Fake docker for the FileBrowser credential tests (#352): finds one files container,
# and records the exec argv, its environment and what arrives on stdin.
FAKE_DOCKER_FILES = """#!/bin/sh
here="$(dirname "$0")"
{ for a in "$@"; do printf '%s ' "$a"; done; printf '\\n'; } >> "$here/docker.log"
case "$1" in
  ps) case "$*" in
        *service=files*) [ -e "$here/no-files" ] || printf '%064d\\n' 7 ;;
        *) printf 'files\\trunning\\n' ;;
      esac ;;
  exec) cat > "$here/exec.stdin"; env > "$here/exec.env"; [ -e "$here/fail-exec" ] && exit 1; exit 0 ;;
esac
"""

# One "hermes" container for the persona asked about, or for each declared one.
FAKE_DOCKER = """#!/bin/sh
here="$(dirname "$0")"
all="$*"
{ for a in "$@"; do printf '%s ' "$a"; done; printf '\\n'; } >> "$here/docker.log"
case "$all" in
  *=haven-persona-*) names="${all#*=haven-persona-}"; names="${names%% *}" ;;
  *) names="$(ls "$here/personas" | sed -n 's/[.]env$//p')" ;;
esac
for name in $names; do printf '"haven-persona-%s"\\t"hermes"\\trunning\\n' "$name"; done
"""

# Synthetic doctor output in doctor.sh's plain (non-TTY) format. The secret-shaped
# values and markup are fixtures, not real credentials.
FAKE_DOCTOR = """#!/bin/sh
here="$(dirname "$0")"
{ printf 'doctor.sh'; for a in "$@"; do printf ' %s' "$a"; done; printf '\\n'; } >> "$here/scripts/calls.log"
env | sort > "$here/doctor.env"
[ -e "$here/slow-doctor" ] && sleep 2
cat "$here/doctor.out"
exit "$(cat "$here/doctor.rc" 2>/dev/null || echo 0)"
"""

DOCTOR_OUT = """============================================================
  haven health check  ::  2026-12-19 21:00:00
============================================================

Host
  \u2713 Disk 40% full
  - an info line is not a result
  ! Memory pressure high API_TOKEN=supersecretvalue123

Containers
  \u2713 ollama running
  \u2717 <script>alert(1)</script> is down
  \u2713 Authorization: Bearer abcdefghijklmnop0123 accepted

============================================================
  2 passed   1 warning(s)   1 failure(s)
============================================================

  What to do

  ! Free memory, then re-run. password=hunter2

  \u2717 Check: docker logs --tail 50 ollama

  More help: docs/TROUBLESHOOTING.md
"""

FAKE_JOURNALCTL = """#!/bin/sh
{ for a in "$@"; do printf '%s ' "$a"; done; printf '\\n'; } >> "$(dirname "$0")/journalctl.log"
cat "$(dirname "$0")/journal.out"
"""


# Persona encryption (#490). The fake key tool reports the state in keys-<persona> (a word, or
# nothing for unencrypted) and the device key from device-ok. The fake encrypt script records
# its argv, the inherited lock descriptor and the HAVEN_ environment.
FAKE_KEYS = """import os, sys
here = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(here, "keys.log"), "a") as log:
    log.write(" ".join(["persona-keys.py"] + sys.argv[1:]) + "\\n")
if sys.argv[1] == "device":
    if os.path.exists(os.path.join(here, "device-ok")):
        print("programmed"); sys.exit(0)
    print("persona-keys: The device key is not programmed.", file=sys.stderr); sys.exit(1)
word = open(os.path.join(here, "keys-" + sys.argv[2])).read().strip() if os.path.exists(os.path.join(here, "keys-" + sys.argv[2])) else "unencrypted"
if word == "inconsistent":
    print("persona-keys: disagree", file=sys.stderr); sys.exit(1)
print(word); sys.exit(3 if word == "locked" else 0)
"""
FAKE_ENCRYPT = """#!/bin/sh
here="$(dirname "$0")"
{ printf 'persona-encrypt.sh'; for a in "$@"; do printf ' %s' "$a"; done; printf '\\n'; } >> "$here/calls.log"
fd="${HAVEN_APPLY_LOCK_FD:-none}"
{ echo "fd=$fd"; [ "$fd" != none ] && readlink "/proc/self/fd/$fd"; env | grep '^HAVEN_'; } > "$here/encrypt.info"
echo "persona $1: step line"
echo "API_TOKEN=supersecretvalue123"
[ -e "$here/fail-persona-encrypt.sh" ] && { echo "boom" >&2; exit 3; }
[ -e "$here/slow-persona-encrypt.sh" ] && sleep 2
exit 0
"""
FAKE_FINDMNT = """#!/bin/sh
cat "$(dirname "$0")/findmnt.out"
"""
FAKE_DUMPE2FS = """#!/bin/sh
{ for a in "$@"; do printf '%s ' "$a"; done; printf '\\n'; } >> "$(dirname "$0")/dumpe2fs.log"
cat "$(dirname "$0")/dumpe2fs.out"
"""
FAKE_OK = """#!/bin/sh
[ -e "$(dirname "$0")/$(basename "$0").fail" ] && exit 1
exit 0
"""


# Fake systemctl for the backup start (#429): records its argv; `show` answers from
# <unit>.active (default inactive) and the `not-installed` flag; `start` fails if start.fail exists.
FAKE_SYSTEMCTL_BACKUP = """#!/bin/sh
here="$(dirname "$0")"
{ for a in "$@"; do printf '%s ' "$a"; done; printf '\\n'; } >> "$here/systemctl.log"
case "$2" in
  show) unit="$4"; load=loaded; [ -e "$here/not-installed" ] && load=not-found
        active=inactive; [ -e "$here/$unit.active" ] && active="$(cat "$here/$unit.active")"
        printf 'LoadState=%s\\nActiveState=%s\\n' "$load" "$active" ;;
  start) [ -e "$here/start.fail" ] && exit 1; exit 0 ;;
esac
"""

# Fake systemctl for the backup removal (#508). `show` answers like the backup fake; `start` plays the unit:
# it takes the request file, records what it saw, and writes result.body (with @NOW@ filled in) as the result.
FAKE_SYSTEMCTL_FORGET = """#!/bin/sh
here="$(dirname "$0")"
{ for a in "$@"; do printf '%s ' "$a"; done; printf '\\n'; } >> "$here/systemctl.log"
case "$2" in
  show) unit="$4"; load=loaded; [ -e "$here/not-installed" ] && load=not-found
        active=inactive; [ -e "$here/active" ] && active="$(cat "$here/active")"
        printf 'LoadState=%s\\nActiveState=%s\\n' "$load" "$active" ;;
  start) env > "$here/start.env"
         req="$here/state/forget-request"
         if [ -e "$req" ]; then cp "$req" "$here/request.seen"; stat -c '%a %g' "$req" > "$here/request.stat"; rm -f "$req"; fi
         [ -e "$here/sleep" ] && sleep 3
         [ -e "$here/result.body" ] && sed "s/@NOW@/$(date -u +%Y-%m-%dT%H:%M:%SZ)/" "$here/result.body" > "$here/state/forget-result"
         exit "$(cat "$here/start.rc" 2>/dev/null || echo 0)" ;;
esac
"""

SHA = "0123456789abcdef0123456789abcdef01234567"

# The secret tool (ADR-0014, #571): records its argv, stdin and lock descriptor; `list --json` prints list.json.
FAKE_TOOL = """import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
fd = os.environ.get("HAVEN_APPLY_LOCK_FD", "none")
record = {"argv": sys.argv[1:], "stdin": sys.stdin.read(), "fd": fd, "env": sorted(os.environ),
          "lock": os.readlink("/proc/self/fd/" + fd) if fd != "none" else None}
with open(os.path.join(here, "tool.log"), "a") as log:
    log.write(json.dumps(record) + "\\n")
rc = os.path.join(here, "rc-" + sys.argv[1])
if sys.argv[1] == "list" and os.path.exists(os.path.join(here, "list.json")):
    sys.stdout.write(open(os.path.join(here, "list.json")).read())
if sys.argv[1] == "check" and os.path.exists(os.path.join(here, "check.json")):
    sys.stdout.write(open(os.path.join(here, "check.json")).read())
sys.exit(int(open(rc).read()) if os.path.exists(rc) else 0)
"""


# persona-matrix.py and matrix-admin.py (#632): records argv and the lock descriptor, then prints noise and
# the answer in <tool>-<command>[-<persona>].out, as the real tools do (one JSON line, other words beside it).
FAKE_MATRIX = """import json, os, sys, time
here = os.path.dirname(os.path.abspath(__file__))
tool = os.path.basename(__file__)[:-3]
fd = os.environ.get("HAVEN_APPLY_LOCK_FD", "none")
with open(os.path.join(here, "matrix.log"), "a") as log:
    log.write(json.dumps({"tool": tool, "argv": sys.argv[1:], "env": sorted(os.environ),
                          "lock": os.readlink("/proc/self/fd/" + fd) if fd != "none" else None,
                          "stdin": sys.stdin.read() if "--password-stdin" in sys.argv else None}) + "\\n")
if os.path.exists(os.path.join(here, "matrix-slow")):
    time.sleep(3)
print("Restarting this persona's Hermes. token=BUILD-OUTPUT-CANARY", file=sys.stderr)
names = [tool + "-" + "-".join(sys.argv[1:3]), tool + "-" + sys.argv[1]]
for name in names:
    path = os.path.join(here, name + ".out")
    if os.path.exists(path):
        answer = open(path).read()
        break
else:
    answer = '{"ok": true}'
if '"sample": true' in answer:      # a made-up password, built here so that no test writes one to a file
    answer = json.dumps(dict(json.loads(answer), password="P" * 24))
print(answer)
sys.exit(0 if '"ok": true' in answer else 1)
"""


# Synthetic user IDs: the owner of Haven, another admin, and two standard users.
OWNER, ADMIN, BOB, CAROL = ("%s-0000-4000-8000-000000000000" % (c * 8) for c in "abcd")


def openssl(*args, data=b""):
    return subprocess.run(["openssl", *args], input=data, capture_output=True, check=True, timeout=30).stdout


def make_key(folder, name="console"):
    """An Ed25519 key pair as the auth service's: (private path, public path)."""
    private, public = Path(folder) / f"{name}.key", Path(folder) / f"{name}.pub"
    openssl("genpkey", "-algorithm", "ed25519", "-out", str(private))
    openssl("pkey", "-in", str(private), "-pubout", "-out", str(public))
    return private, public


def sign(private, user, role="admin", issued=None, seconds=60, purpose="haven-console"):
    issued = int(time.time()) if issued is None else issued
    claims = {"purpose": purpose, "sub": user, "role": role, "iat": issued, "exp": issued + seconds}
    text = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    with tempfile.NamedTemporaryFile() as message:
        message.write(text.encode())
        message.flush()
        signature = openssl("pkeyutl", "-sign", "-rawin", "-inkey", str(private), "-in", message.name)
    return text + "." + base64.urlsafe_b64encode(signature).decode().rstrip("=")


class AgentTests(unittest.TestCase):
    """The agent as the web console sees it, signed in as the owner of Haven unless a test says otherwise."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.root = root
        self.scripts = root / "app/scripts"
        self.scripts.mkdir(parents=True)
        for name in ("provision-persona.sh", "persona-hermes.sh", "persona-routes.sh", "persona-archive.sh",
                     "persona-restore.sh", "persona-delete.sh"):
            path = self.scripts / name
            path.write_text(FAKE_RESTORE if name == "persona-restore.sh" else FAKE_SCRIPT)
            path.chmod(0o755)
        (self.scripts / "persona-app-check.py").write_text(FAKE_APP_CHECK)
        for app, routed in (("hermes", True), ("files", True), ("sample-web", False), ("canvas", True)):
            base = root / "app/persona-apps" / app
            base.mkdir(parents=True)
            (base / "compose.yml").write_text("services: {}\n")
            if routed:
                (base / "route").write_text("host=x slot=2 port=1\n")
        (root / "app/persona-apps/projects").mkdir()
        (root / "app/persona-apps/projects/compose.yml").write_text("services: {}\n")
        docker = root / "docker"
        docker.write_text(FAKE_DOCKER)
        docker.chmod(0o755)
        doctor = root / "app/doctor.sh"
        doctor.write_text(FAKE_DOCTOR)
        doctor.chmod(0o755)
        (root / "app/doctor.out").write_text(DOCTOR_OUT)
        (root / "app/doctor.rc").write_text("2")
        journalctl = root / "journalctl"
        journalctl.write_text(FAKE_JOURNALCTL)
        journalctl.chmod(0o755)
        (root / "journal.out").write_text("")
        self.decl = root / "personas"
        self.decl.mkdir(mode=0o755)
        sockdir = root / "data/admin-agent"
        sockdir.mkdir(parents=True, mode=0o750)
        sockdir.chmod(0o750)
        # A root-owned marker by default (#504): a persona cannot be created without one.
        (root / "marker").touch(mode=0o644)
        (root / "marker").chmod(0o644)
        self.cfg = agent.Config(
            app_dir=root / "app", declarations=self.decl,
            socket_path=sockdir / "agent.sock", audit_log=root / "data/admin-audit/audit.log",
            lock_path=root / "apply.lock", backup_log=root / "backup.log",
            admin_uid=os.getuid(), admin_gid=os.getgid(), owner_uid=os.getuid(),
            docker=[str(docker)], data_dir=root / "data", journalctl=[str(journalctl)], doctor_lock_path=root / "doctor.lock",
            secrets_dir=root / "secrets",
            statement_key=root / "console.pub", owner_record=root / "owners/state.json",
        )
        self.cfg.marker = root / "marker"
        # The test process stands for the console (the admin UID), not for root on the command line.
        self.cfg.cli_uid = -1
        self.private, _ = make_key(root)
        (root / "owners").mkdir(mode=0o700)
        self.write_record()
        self.start_server()

    def start_server(self):
        ready = threading.Event()
        self.server = None

        def on_ready(server):
            self.server = server
            ready.set()

        self.thread = threading.Thread(target=agent.serve, args=(self.cfg, on_ready), daemon=True)
        self.thread.start()
        self.assertTrue(ready.wait(5), "agent did not start")

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(5)
        self.tmp.cleanup()

    # helpers ------------------------------------------------------------

    def raw(self, payload):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(10)
            sock.connect(str(self.cfg.socket_path))
            sock.sendall(payload)
            sock.shutdown(socket.SHUT_WR)
            data = b""
            while chunk := sock.recv(65536):
                data += chunk
        return json.loads(data)

    def write_record(self, **more):
        """The record of owners, as persona-owner.py writes it."""
        path = self.cfg.owner_record
        path.write_text(json.dumps(dict({"version": 1, "first": OWNER, "people": {}, "moves": {}, "grants": {}},
                                        **more)))
        path.chmod(0o600)

    def statement(self, user=OWNER, role="admin", **more):
        return sign(self.private, user, role, **more)

    def send(self, request):
        return self.raw(json.dumps(request).encode() + b"\n")

    def call(self, **request):
        return self.send(dict({"identity": self.statement()}, **request))

    def as_user(self, who, role="user", /, **request):
        return self.send(dict(request, identity=self.statement(who, role)))

    def audit_lines(self):
        """Audit records so far, or the recorded script calls with calls=True."""
        return [json.loads(line) for line in self.calls(self.cfg.audit_log)]

    def calls(self, path=None):
        path = path or self.scripts / "calls.log"
        return path.read_text().splitlines() if path.exists() else []

    def declare(self, name, text, mode=0o644):
        path = self.decl / f"{name}.env"
        path.write_text(text)
        path.chmod(mode)
        return path

    def wait_job(self, job_id):
        for _ in range(100):
            response = self.call(op="job", id=job_id)
            self.assertTrue(response["ok"], response)
            if response["result"]["state"] != "running":
                # The job's thread writes its last audit line after the state: let it end.
                for thread in threading.enumerate():
                    if "(run_" in thread.name:
                        thread.join(2)
                return response["result"]
            time.sleep(0.05)
        self.fail("job did not finish")

    # schema ---------------------------------------------------------------

    def test_schema_rejections_run_nothing(self):
        cases = [
            ({"op": "status", "persona": "Bad"}, "invalid_field"),
            ({"op": "status", "persona": "a" * 27}, "invalid_field"),
            ({"op": "status", "persona": "../etc"}, "invalid_field"),
            ({"op": "status", "persona": "x/../y"}, "invalid_field"),
            ({"op": "status", "persona": "hermes"}, "invalid_field"),
            ({"op": "status", "persona": "canvas"}, "invalid_field"),
            ({"op": "status", "persona": "-x"}, "invalid_field"),
            ({"op": "status", "persona": "ok\n"}, "invalid_field"),
            ({"op": "status", "persona": 7}, "invalid_field"),
            ({"op": "create_persona", "persona": "new", "apps": ["nope"], "internet": True}, "invalid_field"),
            ({"op": "create_persona", "persona": "new", "apps": ["../hermes"], "internet": True}, "invalid_field"),
            ({"op": "create_persona", "persona": "new", "apps": ["projects"], "internet": True}, "invalid_field"),
            ({"op": "create_persona", "persona": "new", "apps": ["hermes", "hermes"], "internet": True}, "invalid_field"),
            ({"op": "create_persona", "persona": "new", "apps": [], "internet": True}, "invalid_field"),
            ({"op": "create_persona", "persona": "new", "apps": "hermes", "internet": True}, "invalid_field"),
            ({"op": "create_persona", "persona": "new", "apps": ["hermes"], "internet": "true"}, "invalid_field"),
            ({"op": "create_persona", "persona": "new", "apps": ["hermes"], "internet": 1}, "invalid_field"),
            ({"op": "create_persona", "persona": "new", "apps": ["hermes"]}, "bad_request"),
            ({"op": "list", "extra": 1}, "bad_request"),
            ({"op": "set_apps", "persona": "x", "apps": ["hermes"], "image": "evil"}, "bad_request"),
            ({"op": "list", "client": "not an ip"}, "invalid_field"),
            ({"op": "job", "id": "../../etc/passwd"}, "invalid_field"),
            ({"op": "disable_persona"}, "bad_request"),
            ({"op": "disable_persona", "persona": "x", "apps": []}, "bad_request"),
            ({"op": "disable_persona", "persona": "../x"}, "invalid_field"),
            ({"op": "enable_persona", "persona": "x"}, "bad_request"),
            ({"op": "enable_persona", "persona": "x", "apps": []}, "invalid_field"),
            ({"op": "enable_persona", "persona": "x", "apps": ["nope"]}, "invalid_field"),
            ({"op": "enable_persona", "persona": "x", "apps": ["hermes"], "internet": True}, "bad_request"),
        ]
        for request, code in cases:
            with self.subTest(request=request):
                response = self.call(**request)
                self.assertEqual((response["ok"], response["error"]), (False, code))
        self.assertEqual(self.calls(), [])
        self.assertEqual(list(self.decl.iterdir()), [])

    def test_malformed_requests(self):
        for payload, code in [
            (b"not json\n", "bad_request"),
            (b"[1,2]\n", "bad_request"),
            (b'{"op":"list","op":"catalog"}\n', "bad_request"),
            (b'{"op":"list","pad":"' + b"x" * 5000 + b'"}\n', "bad_request"),
            (b"", "bad_request"),
        ]:
            with self.subTest(payload=payload[:30]):
                response = self.raw(payload)
                self.assertEqual(response["error"], code)

    def test_unknown_operation_refused(self):
        for op in ("exec", "shell", "LIST", "delete", "delete_archive", "rm", None):
            with self.subTest(op=op):
                response = self.call(op=op)
                self.assertEqual(response["error"], "unknown_op")
        self.assertTrue(all(line["op"] == "unknown" for line in self.audit_lines()))

    def test_socket_mode_admin_group_only(self):
        st = os.lstat(self.cfg.socket_path)
        self.assertEqual((stat.S_IMODE(st.st_mode), st.st_gid), (0o660, os.getgid()))

    def test_caller_not_allowed(self):
        self.cfg.allowed_uids = {0}  # only root may connect now
        response = self.call(op="list")
        self.assertEqual(response["error"], "forbidden")
        line = self.audit_lines()[-1]
        self.assertEqual((line["result"], line["peer_uid"], line["op"]), ("forbidden", os.getuid(), None))

    # reads ----------------------------------------------------------------

    def test_catalog_lists_only_reviewed_apps(self):
        response = self.call(op="catalog")
        apps = {item["app"]: item["browser_route"] for item in response["result"]["apps"]}
        self.assertEqual(apps, {"canvas": True, "files": True, "hermes": True, "sample-web": False})

    def test_list_and_status_existing_persona(self):
        self.declare("assistant", "PERSONA_ID=assistant\nPERSONA_APPS=hermes,files\nPERSONA_INTERNET=true\n")
        self.declare("paused", "PERSONA_ID=paused\nPERSONA_APPS=\n")
        self.cfg.backup_log.write_text("ts=2026-01-01T00:00:00Z event=other\n")
        response = self.call(op="list", client="192.0.2.10")
        personas = {p["persona"]: p for p in response["result"]["personas"]}
        assistant = personas["assistant"]
        self.assertEqual(assistant["apps"], ["hermes", "files"])
        self.assertTrue(assistant["internet"])
        self.assertEqual(assistant["identity"], "verified")
        self.assertEqual([r["host"] for r in assistant["routes"]], ["assistant-hermes", "assistant-files"])
        self.assertEqual(assistant["containers"], {"hermes": "running"})
        self.assertEqual(assistant["backup"], "pending")
        self.assertEqual((personas["paused"]["enabled"], personas["paused"]["identity"]), (False, "disabled"))
        self.assertIsNone(assistant["last_apply"])
        # Reads run only the check form of the provisioner.
        self.assertTrue(all(c == "provision-persona.sh --declaration --check" for c in self.calls()))
        self.assertEqual(self.call(op="status", persona="missing")["error"], "not_found")
        self.assertEqual(self.audit_lines()[0]["client"], "192.0.2.10")

        # #567: the network settings; an older declaration without one is Internet.
        # #567: four settings; true and false keep their meaning, a bad value is refused.
        live = self.decl / "assistant.env"
        self.assertEqual(agent.read_declaration(self.cfg, "paused")[2]["network"], "internet")  # no setting declared
        self.assertEqual((assistant["internet"], assistant["network"]), (True, "internet"))
        for value, word, network in (("lan", "lan", "lan"), ("tailscale", "tailscale", "tailscale"),
                                     (False, "false", "off"), (True, "true", "internet")):
            job = self.wait_job(self.call(op="set_internet", persona="assistant", internet=value)["result"]["job"])
            self.assertEqual(job["state"], "succeeded")
            self.assertEqual(live.read_text(), f"PERSONA_ID=assistant\nPERSONA_APPS=hermes,files\nPERSONA_INTERNET={word}\n")
            self.assertEqual(agent.read_declaration(self.cfg, "assistant")[2]["network"], network)
        # Changing apps keeps LAN only and Tailscale only.
        self.wait_job(self.call(op="set_internet", persona="assistant", internet="lan")["result"]["job"])
        self.wait_job(self.call(op="set_apps", persona="assistant", apps=["files"])["result"]["job"])
        self.assertIn("PERSONA_INTERNET=lan\n", live.read_text())
        for bad in ("both", "LAN", "on", 1, None, "lan,tailscale"):
            self.assertEqual(self.call(op="set_internet", persona="assistant", internet=bad)["error"], "invalid_field")
        response = self.call(op="create_persona", persona="homeonly", apps=["files"], internet="tailscale")
        self.assertEqual(self.wait_job(response["result"]["job"])["state"], "succeeded")
        self.assertIn("PERSONA_INTERNET=tailscale\n", (self.decl / "homeonly.env").read_text())

    def test_untrusted_or_malformed_declaration_refused(self):
        self.declare("loose", "PERSONA_ID=loose\nPERSONA_APPS=hermes\n", mode=0o666)
        self.assertEqual(self.call(op="status", persona="loose")["error"], "unsafe")
        self.declare("wrong", "PERSONA_ID=other\nPERSONA_APPS=hermes\n")
        self.assertEqual(self.call(op="status", persona="wrong")["error"], "unsafe")
        target = self.root / "outside.env"
        target.write_text("PERSONA_ID=link\nPERSONA_APPS=hermes\n")
        (self.decl / "link.env").symlink_to(target)
        self.assertEqual(self.call(op="status", persona="link")["error"], "unsafe")
        self.assertEqual(self.call(op="set_apps", persona="link", apps=["files"])["error"], "unsafe")
        self.assertEqual(self.calls(), [])

    # writes ---------------------------------------------------------------

    def test_create_refused_without_the_encryption_marker(self):
        """#504: nothing is staged, run or declared when the marker is absent or unsafe."""
        marker = self.cfg.marker
        for prepare in (lambda: marker.unlink(missing_ok=True), lambda: marker.symlink_to(self.root / "elsewhere"),
                        lambda: (marker.unlink(missing_ok=True), marker.touch(mode=0o666), marker.chmod(0o666))):
            prepare()
            response = self.call(op="create_persona", persona="research", apps=["files"], internet=False)
            self.assertFalse(response["ok"])
            self.assertIn("encryption", response["message"].lower())
            self.assertFalse((self.decl / "research.env").exists())
            self.assertEqual(self.calls(), [])
            marker.unlink(missing_ok=True)
        # Other writes on existing personas do not need the marker.
        self.declare("old", "PERSONA_ID=old\nPERSONA_APPS=files\n")
        self.assertTrue(self.call(op="disable_persona", persona="old")["ok"])

    def test_create_job_lifecycle(self):
        response = self.call(op="create_persona", persona="research", apps=["hermes", "files"], internet=False)
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual([(s["name"], s["state"]) for s in job["steps"]],
                         [("provision", "succeeded"), ("reconcile", "succeeded"), ("routes", "succeeded")])
        expected = f"PERSONA_ID=research\nPERSONA_APPS=hermes,files\nPERSONA_INTERNET=false\nPERSONA_OWNER={OWNER}\n"
        live = self.decl / "research.env"
        self.assertEqual(live.read_text(), expected)
        self.assertEqual(stat.S_IMODE(live.stat().st_mode), 0o600)
        self.assertEqual(self.calls(), ["provision-persona.sh --declaration",
                                        "persona-hermes.sh reconcile",
                                        "persona-routes.sh research"])
        self.assertEqual((self.scripts / "persona-hermes.sh.stdin").read_text(), expected)
        # Script output reaches the owner redacted; the audit never holds it.
        output = "\n".join(job["steps"][0]["output"])
        self.assertIn("API_TOKEN=<redacted>", output)
        self.assertNotIn("supersecretvalue123", output)
        audit = self.audit_lines()
        self.assertNotIn("supersecretvalue123", self.cfg.audit_log.read_text())
        self.assertTrue(any(l["result"] == f"accepted job={job['id']}" for l in audit))
        self.assertTrue(any(l["result"] == f"succeeded job={job['id']}" for l in audit))
        self.assertEqual(self.call(op="create_persona", persona="research", apps=["hermes"], internet=True)["error"],
                         "exists")
        # The dashboard shows the newest job per persona, without step output.
        listed = {p["persona"]: p for p in self.call(op="list")["result"]["personas"]}
        last = listed["research"]["last_apply"]
        self.assertEqual((last["id"], last["op"], last["state"]), (job["id"], "create_persona", "succeeded"))
        self.assertNotIn("steps", last)
        self.assertEqual(self.call(op="status", persona="research")["result"]["last_apply"]["id"], job["id"])

    def test_canvas_is_an_ordinary_app_and_not_a_persona_name(self):
        """#564: the app name canvas is a normal catalog entry (developer gets canvas and files);
        the reserved persona name canvas, which names the standalone service, stays refused."""
        response = self.call(op="create_persona", persona="developer", apps=["canvas", "files"], internet=True)
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual((self.decl / "developer.env").read_text(),
                         "PERSONA_ID=developer\nPERSONA_APPS=canvas,files\nPERSONA_INTERNET=true\n"
                         f"PERSONA_OWNER={OWNER}\n")
        listed = {p["persona"]: p for p in self.call(op="list")["result"]["personas"]}
        self.assertEqual(listed["developer"]["apps"], ["canvas", "files"])
        before = self.calls()
        for request in ({"op": "create_persona", "persona": "canvas", "apps": ["canvas"], "internet": False},
                        {"op": "set_apps", "persona": "canvas", "apps": ["canvas"]},
                        {"op": "create_persona", "persona": "developer2", "apps": ["canvas", "canvas"],
                         "internet": False}):
            with self.subTest(request=request):
                response = self.call(**request)
                self.assertFalse(response["ok"], response)
        self.assertEqual(self.calls(), before)

    def test_failed_script_leaves_declaration_unchanged(self):
        original = "PERSONA_ID=assistant\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n"
        live = self.declare("assistant", original)
        before = live.stat()
        for step in ("provision-persona.sh", "persona-hermes.sh"):
            with self.subTest(step=step):
                fail = self.scripts / f"fail-{step}"
                fail.touch()
                response = self.call(op="set_apps", persona="assistant", apps=["hermes", "files"])
                job = self.wait_job(response["result"]["job"])
                fail.unlink()
                self.assertEqual(job["state"], "failed")
                self.assertIn("not changed", job["message"])
                self.assertEqual(live.read_text(), original)
                self.assertEqual(live.stat().st_ino, before.st_ino)
                self.assertEqual(sorted(p.name for p in self.decl.iterdir()), ["assistant.env"])
        self.assertNotIn("persona-routes.sh assistant", self.calls())
        # The lock was released: a later change succeeds and keeps the file mode.
        job = self.wait_job(self.call(op="set_internet", persona="assistant", internet=False)["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual(live.read_text(), original.replace("true", "false"))
        self.assertEqual(stat.S_IMODE(live.stat().st_mode), 0o644)

    def test_disable_and_enable_keep_data(self):
        live = self.declare("assistant", "PERSONA_ID=assistant\nPERSONA_APPS=hermes,files\nPERSONA_INTERNET=false\n",
                            mode=0o600)
        data = self.root / "assistant_data/projects/notes.txt"
        data.parent.mkdir(parents=True)
        data.write_text("kept")
        job = self.wait_job(self.call(op="disable_persona", persona="assistant")["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        # The CLI disable: an empty app list, the internet setting and mode kept.
        disabled = "PERSONA_ID=assistant\nPERSONA_APPS=\nPERSONA_INTERNET=false\n"
        self.assertEqual(live.read_text(), disabled)
        self.assertEqual(stat.S_IMODE(live.stat().st_mode), 0o600)
        self.assertEqual((self.scripts / "persona-hermes.sh.stdin").read_text(), disabled)
        self.assertEqual(self.calls(), ["provision-persona.sh --declaration", "persona-hermes.sh reconcile",
                                        "persona-routes.sh assistant"])
        self.assertEqual(self.call(op="disable_persona", persona="assistant")["error"], "conflict")
        self.assertEqual(self.call(op="enable_persona", persona="ghost", apps=["files"])["error"], "not_found")
        job = self.wait_job(self.call(op="enable_persona", persona="assistant", apps=["files"])["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual(live.read_text(), "PERSONA_ID=assistant\nPERSONA_APPS=files\nPERSONA_INTERNET=false\n")
        self.assertEqual(self.call(op="enable_persona", persona="assistant", apps=["hermes"])["error"], "conflict")
        # No step ever removes data; the agent never touches persona storage.
        self.assertEqual(data.read_text(), "kept")
        ops = [(l["op"], l["result"].split(" ")[0]) for l in self.audit_lines()]
        self.assertIn(("disable_persona", "succeeded"), ops)
        self.assertIn(("enable_persona", "succeeded"), ops)

    def test_a_persona_keeps_its_owner_and_one_made_on_the_command_line_gets_the_owner_of_haven(self):
        # #684: every change rewrites the declaration, and none may drop or invent an owner.
        owner = "11111111-0000-4000-8000-000000000000"
        declared = "PERSONA_ID=assistant\nPERSONA_APPS=hermes\nPERSONA_INTERNET=false\n"
        for line in (f"PERSONA_OWNER={owner}\n", "PERSONA_OWNER=malformed\n"):
            live = self.declare("assistant", declared + line, mode=0o600)
            self.assertEqual(self.wait_job(self.call(op="disable_persona", persona="assistant")["result"]["job"])["state"],
                             "succeeded")
            self.assertEqual(live.read_text(), declared.replace("=hermes", "=") + line)
        tool = self.scripts / "persona-owner.py"
        tool.write_text(f"print('{owner}')\n")
        self.cfg.cli_uid = os.getuid()
        self.wait_job(self.call(op="create_persona", persona="research", apps=["hermes"], internet=False)["result"]["job"])
        self.assertTrue((self.decl / "research.env").read_text().endswith(f"PERSONA_OWNER={owner}\n"))
        tool.write_text("raise SystemExit(2)\n")
        self.assertEqual(self.call(op="create_persona", persona="other", apps=["hermes"], internet=False)["error"],
                         "failed")
        self.assertFalse((self.decl / "other.env").exists())

    def test_failed_disable_leaves_persona_enabled(self):
        original = "PERSONA_ID=assistant\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n"
        live = self.declare("assistant", original)
        (self.scripts / "fail-persona-hermes.sh").touch()
        job = self.wait_job(self.call(op="disable_persona", persona="assistant")["result"]["job"])
        self.assertEqual(job["state"], "failed")
        self.assertIn("not changed", job["message"])
        self.assertEqual(live.read_text(), original)

    def test_cli_disable_and_enable_requests(self):
        loader = importlib.machinery.SourceFileLoader("haven_admin_cli", str(HERE / "haven-admin"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        parse = module.build_parser().parse_args
        self.assertEqual(module.request_for(parse(["disable", "assistant"])),
                         {"op": "disable_persona", "persona": "assistant"})
        self.assertEqual(module.request_for(parse(["enable", "assistant", "hermes,files"])),
                         {"op": "enable_persona", "persona": "assistant", "apps": ["hermes", "files"]})

    # archive (#388) ---------------------------------------------------------

    def docker_calls(self):
        return self.calls(self.root / "docker.log")

    def test_archive_runs_only_the_archive_script(self):
        live = self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\nPERSONA_INTERNET=false\n", mode=0o600)
        response = self.call(op="archive_persona", persona="test", confirm="test", client="192.0.2.9")
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual((job["state"], job["op"], job["persona"]), ("succeeded", "archive_persona", "test"))
        self.assertEqual([(s["name"], s["state"]) for s in job["steps"]], [("archive", "succeeded")])
        # Exactly one fixed argv: the script and the validated name, no stdin.
        self.assertEqual(self.calls(), ["persona-archive.sh test"])
        self.assertEqual((self.scripts / "persona-archive.sh.stdin").read_text(), "")
        # The agent itself changes nothing: no Docker call, no declaration edit,
        # no staged file. Moving data is the script's job.
        self.assertEqual(self.docker_calls(), [])
        self.assertEqual(sorted(p.name for p in self.decl.iterdir()), ["test.env"])
        self.assertEqual(live.read_text(), "PERSONA_ID=test\nPERSONA_APPS=\nPERSONA_INTERNET=false\n")
        self.assertNotIn("supersecretvalue123", "\n".join(job["steps"][0]["output"]))
        audit = [l for l in self.audit_lines() if l["op"] == "archive_persona"]
        self.assertEqual([l["result"] for l in audit], [f"accepted job={job['id']}", f"succeeded job={job['id']}"])
        for line in audit:
            self.assertEqual((line["args"], line["client"], line["interface"]),
                             ({"confirm": "test", "persona": "test"}, "192.0.2.9", "web"))
        self.assertNotIn("supersecretvalue123", self.cfg.audit_log.read_text())
        # The fake docker does record calls: a read makes its one ps query.
        self.call(op="status", persona="test")
        self.assertEqual(len(self.docker_calls()), 1)
        self.assertTrue(self.docker_calls()[0].startswith("ps --all --filter label=com.docker.compose.project="))

    def test_archive_needs_no_reauth_window_only_the_typed_name(self):
        """#492: no re-entry window. A stale reauth_until is ignored, and the typed name still decides."""
        self.assertEqual(agent.FRESH_OPS, frozenset())
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n", mode=0o600)
        for wrong in ("", "tes", "TEST", "other"):
            response = self.call(op="archive_persona", persona="test", confirm=wrong)
            self.assertFalse(response["ok"], wrong)
            self.assertNotEqual(response["error"], "reauth_required")
        self.assertEqual(self.raw(json.dumps({"op": "archive_persona", "persona": "test"}).encode() + b"\n")["error"], "bad_request")
        self.assertEqual(self.calls(), [])
        # No value, a stale one and a junk one all pass the same: nothing reads reauth_until.
        for extra in ({}, {"reauth_until": 1}, {"reauth_until": "junk"}):
            self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n", mode=0o600)
            response = self.call(op="archive_persona", persona="test", confirm="test", **extra)
            self.assertTrue(response["ok"], response)
            self.wait_job(response["result"]["job"])
        self.assertEqual(self.calls(), ["persona-archive.sh test"] * 3)
        self.assertNotIn("reauth_until", self.cfg.audit_log.read_text())

    def test_archive_refusals_run_nothing(self):
        self.declare("live", "PERSONA_ID=live\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n")
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        cases = [
            ({"persona": "ghost", "confirm": "ghost"}, "not_found"),
            ({"persona": "test", "confirm": "tset"}, "invalid_field"),  # mistyped
            ({"persona": "test", "confirm": "Test"}, "invalid_field"),
            ({"persona": "test", "confirm": "test "}, "invalid_field"),
            ({"persona": "test", "confirm": ""}, "invalid_field"),
            ({"persona": "test", "confirm": "live"}, "invalid_field"),
            ({"persona": "test", "confirm": True}, "invalid_field"),
            ({"persona": "test", "confirm": ["test"]}, "invalid_field"),
            ({"persona": "../test", "confirm": "../test"}, "invalid_field"),
            ({"persona": "x/../test", "confirm": "x/../test"}, "invalid_field"),
            ({"persona": "test/", "confirm": "test/"}, "invalid_field"),
            ({"persona": "test\n", "confirm": "test\n"}, "invalid_field"),
            ({"persona": "-rf", "confirm": "-rf"}, "invalid_field"),
            ({"persona": "hermes", "confirm": "hermes"}, "invalid_field"),
            ({"persona": "canvas", "confirm": "canvas"}, "invalid_field"),
            ({"persona": "test"}, "bad_request"),                       # no confirmation
            ({"confirm": "test"}, "bad_request"),
            ({"persona": "test", "confirm": "test", "apps": []}, "bad_request"),
            ({"persona": "test", "confirm": "test", "path": "/srv"}, "bad_request"),
            ({"persona": "test", "confirm": "test", "secure": True}, "bad_request"),
        ]
        for fields, code in cases:
            with self.subTest(fields=fields):
                response = self.call(op="archive_persona", **fields)
                self.assertEqual((response["ok"], response["error"]), (False, code))
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.docker_calls(), [])
        self.assertNotIn("../test", self.cfg.audit_log.read_text())
        # Only delete_persona deletes (#410); these are not operations.
        for op in ("secure_delete_persona", "purge_persona"):
            self.assertEqual(self.call(op=op, persona="test", confirm="test")["error"], "unknown_op")

    # archive of a running persona (#518) -------------------------------------

    DISABLE_CALLS = ["provision-persona.sh --declaration", "persona-hermes.sh reconcile"]

    def test_archive_enabled_persona_disables_first_then_archives(self):
        live = self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=hermes,files\nPERSONA_INTERNET=false\n", mode=0o600)
        response = self.call(op="archive_persona", persona="test", confirm="test")
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual([s["name"] for s in job["steps"]], ["provision", "reconcile", "routes", "archive"])
        self.assertEqual(self.calls(), self.DISABLE_CALLS + ["persona-routes.sh test", "persona-archive.sh test"])
        self.assertEqual(live.read_text(), "PERSONA_ID=test\nPERSONA_APPS=\nPERSONA_INTERNET=false\n")

    def test_archive_failed_disable_leaves_the_persona_and_skips_the_archive(self):
        original = "PERSONA_ID=test\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n"
        live = self.declare("test", original)
        for failing in ("provision-persona.sh", "persona-hermes.sh"):
            with self.subTest(failing=failing):
                (self.scripts / f"fail-{failing}").touch()
                job = self.wait_job(self.call(op="archive_persona", persona="test", confirm="test")["result"]["job"])
                (self.scripts / f"fail-{failing}").unlink()
                self.assertEqual(job["state"], "failed")
                self.assertEqual(job["steps"][-1]["state"], "pending")
                self.assertNotIn("persona-archive.sh test", self.calls())
                if failing == "provision-persona.sh":
                    self.assertEqual(live.read_text(), original)

    def test_bulk_archive_mixes_enabled_and_disabled(self):
        self.declare("live", "PERSONA_ID=live\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n")
        self.bulk_declare(["off"])
        job = self.wait_job(self.raw_call(op="archive_persona", personas=["live", "off"],
                                          confirms=["live", "off"])["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual([s["name"] for s in job["steps"]],
                         ["live/provision", "live/reconcile", "live/routes", "live/archive", "off/archive"])
        self.assertEqual(self.calls(), self.DISABLE_CALLS + ["persona-routes.sh live", "persona-archive.sh live",
                                                            "persona-archive.sh off"])
        self.assertEqual([(r["persona"], r["state"]) for r in job["results"]], [("live", "succeeded"), ("off", "succeeded")])

    def test_bulk_archive_failed_disable_skips_only_that_archive(self):
        self.declare("live", "PERSONA_ID=live\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n")
        self.bulk_declare(["off"])
        (self.scripts / "fail-persona-hermes.sh").touch()
        job = self.wait_job(self.raw_call(op="archive_persona", personas=["live", "off"],
                                          confirms=["live", "off"])["result"]["job"])
        self.assertEqual(job["state"], "failed")
        self.assertEqual([(r["persona"], r["state"]) for r in job["results"]], [("live", "failed"), ("off", "succeeded")])
        self.assertNotIn("persona-archive.sh live", self.calls())
        self.assertIn("persona-archive.sh off", self.calls())

    def test_bulk_archive_with_an_enabled_persona_refuses_on_mistyped_name_or_hostile_input(self):
        self.declare("live", "PERSONA_ID=live\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n")
        many = [f"p{i}" for i in range(21)]
        for fields in ({"personas": ["live"], "confirms": ["lve"]},
                       {"personas": ["live", "live"], "confirms": ["live", "live"]},
                       {"personas": ["live", "../x"], "confirms": ["live", "../x"]},
                       {"personas": many, "confirms": many}):
            with self.subTest(fields=fields):
                self.assertFalse(self.raw_call(op="archive_persona", **fields)["ok"])
        self.assertEqual(self.calls(), [])

    def test_archive_failure_and_lock(self):
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        (self.scripts / "fail-persona-archive.sh").touch()
        job = self.wait_job(self.call(op="archive_persona", persona="test", confirm="test")["result"]["job"])
        self.assertEqual((job["state"], job["message"]), ("failed", "A step failed."))
        self.assertEqual(job["steps"][0]["state"], "failed")
        self.assertIn(("archive_persona", f"failed job={job['id']}"),
                      [(l["op"], l["result"]) for l in self.audit_lines()])
        fd = os.open(self.cfg.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(self.call(op="archive_persona", persona="test", confirm="test")["error"], "busy")
        finally:
            os.close(fd)
        self.assertEqual(self.calls(), ["persona-archive.sh test"])

    # bulk disable and archive (#478) ----------------------------------------

    def bulk_declare(self, names, apps=""):
        for name in names:
            self.declare(name, f"PERSONA_ID={name}\nPERSONA_APPS={apps}\nPERSONA_INTERNET=false\n", mode=0o600)

    def raw_call(self, **request):
        """A request with no re-entry value at all, as a bulk archive sends it."""
        return self.call(**request)

    # delete (#410) -----------------------------------------------------------

    DELETE_ARCHIVE = "test-20261219T120000Z"

    def make_archive(self, name=None):
        path = self.root / "data/persona-archive" / (name or self.DELETE_ARCHIVE)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def test_delete_disabled_persona_runs_only_the_delete_script(self):
        live = self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\nPERSONA_INTERNET=false\n", mode=0o600)
        response = self.call(op="delete_persona", persona="test", confirm="test", client="192.0.2.9")
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual((job["state"], job["op"], job["persona"]), ("succeeded", "delete_persona", "test"))
        self.assertEqual([(s["name"], s["state"]) for s in job["steps"]], [("delete", "succeeded")])
        # One fixed argv: the script, the form flag and the validated name. No stdin, no shell.
        self.assertEqual(self.calls(), ["persona-delete.sh --persona test"])
        self.assertEqual((self.scripts / "persona-delete.sh.stdin").read_text(), "")
        self.assertEqual(live.read_text(), "PERSONA_ID=test\nPERSONA_APPS=\nPERSONA_INTERNET=false\n")
        self.assertEqual(self.docker_calls(), [])
        audit = [l for l in self.audit_lines() if l["op"] == "delete_persona"]
        self.assertEqual([l["result"] for l in audit], [f"accepted job={job['id']}", f"succeeded job={job['id']}"])
        for line in audit:
            self.assertEqual((line["args"], line["client"]),
                             ({"confirm": "test", "persona": "test"}, "192.0.2.9"))
        self.assertNotIn("supersecretvalue123", self.cfg.audit_log.read_text())
        self.assertNotIn("supersecretvalue123", "\n".join(job["steps"][0]["output"]))
        self.assertNotIn("delete_persona", agent.FRESH_OPS)

    def test_every_delete_is_secure_and_takes_no_mode(self):
        # #505: the argv has no flag at all, for a persona, an archive or a batch; the script
        # has one behaviour. A request that names a mode, in any spelling, is refused.
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        self.wait_job(self.call(op="delete_persona", persona="test", confirm="test")["result"]["job"])
        self.assertEqual(self.calls(), ["persona-delete.sh --persona test"])
        self.make_archive()
        self.wait_job(self.call(op="delete_persona", archive=self.DELETE_ARCHIVE,
                                confirm_archive=self.DELETE_ARCHIVE)["result"]["job"])
        self.assertEqual(self.calls()[-1], f"persona-delete.sh --archive {self.DELETE_ARCHIVE}")
        self.declare("again", "PERSONA_ID=again\nPERSONA_APPS=\n")
        before = self.calls()
        for extra in ({"mode": "delete"}, {"mode": "secure"}, {"mode": ""}, {"secure": True}, {"secure": False}):
            with self.subTest(extra=extra):
                response = self.call(op="delete_persona", persona="again", confirm="again", **extra)
                self.assertEqual((response["ok"], response["error"]), (False, "bad_request"))
        self.assertEqual(self.calls(), before)

    def test_delete_enabled_persona_disables_first_then_deletes(self):
        live = self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=hermes,files\nPERSONA_INTERNET=false\n", mode=0o600)
        job = self.wait_job(self.call(op="delete_persona", persona="test", confirm="test")["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual([s["name"] for s in job["steps"]], ["provision", "reconcile", "routes", "delete"])
        self.assertEqual(self.calls(), ["provision-persona.sh --declaration", "persona-hermes.sh reconcile",
                                        "persona-routes.sh test", "persona-delete.sh --persona test"])
        self.assertEqual(live.read_text(), "PERSONA_ID=test\nPERSONA_APPS=\nPERSONA_INTERNET=false\n")

    def test_failed_disable_step_means_nothing_is_deleted(self):
        original = "PERSONA_ID=test\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n"
        live = self.declare("test", original)
        for failing in ("provision-persona.sh", "persona-hermes.sh"):
            with self.subTest(failing=failing):
                (self.scripts / f"fail-{failing}").touch()
                job = self.wait_job(self.call(op="delete_persona", persona="test", confirm="test")["result"]["job"])
                (self.scripts / f"fail-{failing}").unlink()
                self.assertEqual(job["state"], "failed")
                self.assertEqual(job["steps"][-1]["state"], "pending")
                self.assertNotIn("persona-delete.sh --persona test", self.calls())
                self.assertEqual(live.read_text(), original)

    def test_failed_delete_script_is_reported_failed(self):
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        (self.scripts / "fail-persona-delete.sh").touch()
        job = self.wait_job(self.call(op="delete_persona", persona="test", confirm="test")["result"]["job"])
        self.assertEqual(job["state"], "failed")
        self.assertIn(("delete_persona", f"failed job={job['id']}"),
                      [(l["op"], l["result"]) for l in self.audit_lines()])

    def test_delete_refusals_run_nothing(self):
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        self.make_archive()
        a = self.DELETE_ARCHIVE
        cases = [
            ({"persona": "ghost", "confirm": "ghost"}, "not_found"),
            ({"archive": "ghost-20261219T120000Z", "confirm_archive": "ghost-20261219T120000Z"}, "not_found"),
            ({"persona": "test", "confirm": "tset"}, "invalid_field"),   # mistyped
            ({"persona": "test", "confirm": "Test"}, "invalid_field"),
            ({"persona": "test", "confirm": "test "}, "invalid_field"),
            ({"persona": "test", "confirm": ""}, "invalid_field"),
            ({"persona": "test", "confirm": ["test"]}, "invalid_field"),
            ({"archive": a, "confirm_archive": "other-20261219T120000Z"}, "invalid_field"),
            ({"archive": a, "confirm_archive": a + " "}, "invalid_field"),
            ({"archive": a, "confirm_archive": "test"}, "invalid_field"),
            ({"persona": "test", "confirm": "test", "secure": "yes"}, "bad_request"),
            ({"persona": "test", "confirm": "test", "secure": True}, "bad_request"),
            ({"persona": "test", "confirm": "test", "mode": "delete"}, "bad_request"),    # the plain mode is gone (#505)
            ({"persona": "test", "confirm": "test", "mode": "secure"}, "bad_request"),
            ({"archive": a, "confirm_archive": a, "mode": "delete"}, "bad_request"),
            ({"personas": ["test"], "confirms": ["test"], "mode": "delete"}, "bad_request"),
            ({"persona": "test", "confirm": "test", "secure": False}, "bad_request"),
            ({"persona": "../test", "confirm": "../test"}, "invalid_field"),
            ({"persona": "x/../test", "confirm": "x/../test"}, "invalid_field"),
            ({"persona": "test\n", "confirm": "test\n"}, "invalid_field"),
            ({"persona": "-rf", "confirm": "-rf"}, "invalid_field"),
            ({"persona": "hermes", "confirm": "hermes"}, "invalid_field"),
            ({"persona": "canvas", "confirm": "canvas"}, "invalid_field"),
            ({"archive": "../" + a, "confirm_archive": "../" + a}, "invalid_field"),
            ({"archive": a + "/x", "confirm_archive": a + "/x"}, "invalid_field"),
            ({"archive": "/" + a, "confirm_archive": "/" + a}, "invalid_field"),
            ({"archive": "hermes-20261219T120000Z", "confirm_archive": "hermes-20261219T120000Z"}, "invalid_field"),
            ({"archive": "canvas-20261219T120000Z", "confirm_archive": "canvas-20261219T120000Z"}, "invalid_field"),
            ({"archive": "test-2026", "confirm_archive": "test-2026"}, "invalid_field"),
            ({"persona": "test"}, "bad_request"),                         # no confirmation
            ({"archive": a}, "bad_request"),
            ({}, "bad_request"),
            ({"persona": "test", "confirm": "test", "path": "/srv"}, "bad_request"),
            ({"persona": "test", "confirm": "test", "archive": a, "confirm_archive": a}, "bad_request"),
            ({"persona": "test", "confirm": "test", "personas": ["test"], "confirms": ["test"]}, "bad_request"),
            ({"persona": "test", "confirm_archive": a}, "bad_request"),
            ({"personas": ["test"], "confirm": "test"}, "bad_request"),
            ({"personas": ["test"]}, "bad_request"),
        ]
        for fields, code in cases:
            with self.subTest(fields=fields):
                response = self.call(op="delete_persona", **fields)
                self.assertEqual((response["ok"], response["error"]), (False, code))
        self.assertEqual(self.calls(), [])
        self.assertEqual(sorted(p.name for p in self.decl.iterdir()), ["test.env"])
        self.assertTrue(self.make_archive().is_dir())

    def test_delete_archive_must_be_a_real_directory_in_the_archive_directory(self):
        archives = self.root / "data/persona-archive"
        archives.mkdir()
        (archives / "file-20261219T120000Z").write_text("not a directory")
        outside = self.root / "outside"
        outside.mkdir()
        (archives / "link-20261219T120000Z").symlink_to(outside)
        for name in ("file-20261219T120000Z", "link-20261219T120000Z", "none-20261219T120000Z"):
            with self.subTest(name=name):
                response = self.call(op="delete_persona", archive=name, confirm_archive=name)
                self.assertEqual(response["error"], "not_found")
        self.assertEqual(self.calls(), [])
        self.assertTrue(outside.is_dir())
        self.make_archive()
        job = self.wait_job(self.call(op="delete_persona", archive=self.DELETE_ARCHIVE,
                                      confirm_archive=self.DELETE_ARCHIVE)["result"]["job"])
        self.assertEqual((job["state"], job["persona"]), ("succeeded", "test"))
        self.assertEqual(self.calls(), [f"persona-delete.sh --archive {self.DELETE_ARCHIVE}"])

    def test_delete_busy_runs_nothing(self):
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        held = os.open(self.cfg.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(held, fcntl.LOCK_EX)
        try:
            self.assertEqual(self.call(op="delete_persona", persona="test", confirm="test")["error"], "busy")
        finally:
            os.close(held)
        self.assertEqual(self.calls(), [])

    def test_bulk_delete_is_one_job_with_a_group_per_persona(self):
        self.declare("alpha", "PERSONA_ID=alpha\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n")
        self.declare("beta", "PERSONA_ID=beta\nPERSONA_APPS=\n")
        response = self.call(op="delete_persona", personas=["alpha", "beta"], confirms=["alpha", "beta"])
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual([r["state"] for r in job["results"]], ["succeeded", "succeeded"])
        self.assertEqual(self.calls(), [
            "provision-persona.sh --declaration", "persona-hermes.sh reconcile", "persona-routes.sh alpha",
            "persona-delete.sh --persona alpha", "persona-delete.sh --persona beta"])
        audit = [l for l in self.audit_lines() if l["op"] == "delete_persona"]
        self.assertEqual(sorted((l["args"]["persona"], l["result"].split(" ")[0]) for l in audit),
                         [("alpha", "accepted"), ("alpha", "succeeded"), ("beta", "accepted"), ("beta", "succeeded")])
        for line in audit:
            self.assertEqual(line["args"], {"persona": line["args"]["persona"], "confirm": line["args"]["persona"],
                                            })

    def test_bulk_delete_refuses_the_whole_batch_on_one_bad_entry(self):
        self.declare("alpha", "PERSONA_ID=alpha\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n")
        self.declare("beta", "PERSONA_ID=beta\nPERSONA_APPS=\n")
        cases = [
            ({"personas": ["alpha", "beta"], "confirms": ["alpha", "bata"]}, "invalid_field"),   # one mistyped name
            ({"personas": ["alpha", "beta"], "confirms": ["beta", "alpha"]}, "invalid_field"),   # wrong order
            ({"personas": ["alpha", "beta"], "confirms": ["alpha"]}, "invalid_field"),
            ({"personas": ["alpha", "alpha"], "confirms": ["alpha", "alpha"]}, "invalid_field"),
            ({"personas": ["alpha", "ghost"], "confirms": ["alpha", "ghost"]}, "not_found"),
            ({"personas": ["alpha", "../x"], "confirms": ["alpha", "../x"]}, "invalid_field"),
            ({"personas": ["alpha", "canvas"], "confirms": ["alpha", "canvas"]}, "invalid_field"),
            ({"personas": [], "confirms": []}, "invalid_field"),
            ({"personas": "alpha", "confirms": "alpha"}, "invalid_field"),
            ({"personas": [f"p{i}" for i in range(21)], "confirms": [f"p{i}" for i in range(21)]}, "invalid_field"),
        ]
        for fields, code in cases:
            with self.subTest(fields=fields):
                response = self.call(op="delete_persona", **fields)
                self.assertEqual((response["ok"], response["error"]), (False, code))
        self.assertEqual(self.calls(), [])
        self.assertEqual(sorted(p.name for p in self.decl.iterdir()), ["alpha.env", "beta.env"])

    def test_bulk_delete_partial_failure_carries_on(self):
        self.declare("alpha", "PERSONA_ID=alpha\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n")
        self.declare("beta", "PERSONA_ID=beta\nPERSONA_APPS=\n")
        (self.scripts / "fail-persona-hermes.sh").touch()  # alpha's disable fails: alpha is not deleted
        job = self.wait_job(self.call(op="delete_persona", personas=["alpha", "beta"],
                                      confirms=["alpha", "beta"])["result"]["job"])
        self.assertEqual(job["state"], "failed")
        self.assertEqual([r["state"] for r in job["results"]], ["failed", "succeeded"])
        self.assertNotIn("persona-delete.sh --persona alpha", self.calls())
        self.assertIn("persona-delete.sh --persona beta", self.calls())

    # remove_from_backups (#508) ---------------------------------------------

    def forget_setup(self, body=None, rc=0):
        """Install the fake systemctl and a state directory. `body` is the result the fake unit writes."""
        path = self.root / "systemctl"
        path.write_text(FAKE_SYSTEMCTL_FORGET)
        path.chmod(0o755)
        self.cfg.systemctl = [str(path)]
        state = self.root / "state"
        state.mkdir(mode=0o755, exist_ok=True)
        state.chmod(0o755)
        self.cfg.forget_dir, self.cfg.forget_gid = state, os.getgid()
        if body is not None:
            (self.root / "result.body").write_text(body)
        (self.root / "start.rc").write_text(str(rc))
        return state

    @staticmethod
    def forget_body(names, status="removed", code=0, reason="rewrite_and_prune_ok"):
        return f"time=@NOW@ exit={code}\n" + "".join(f"persona={n} status={status} reason={reason}\n" for n in names)

    def forget_starts(self):
        return [l for l in self.calls(self.root / "systemctl.log") if " start " in l]

    def delete_backup(self, **fields):
        response = self.call(op="delete_persona", **fields)
        self.assertTrue(response["ok"], response)
        return self.wait_job(response["result"]["job"])

    def backups(self, job):
        return {b["persona"]: (b["state"], b["reason"]) for b in job["backup"]}

    def test_delete_with_remove_from_backups_writes_the_request_and_starts_the_unit_once(self):
        state = self.forget_setup(self.forget_body(["test"]))
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        job = self.delete_backup(persona="test", confirm="test", remove_from_backups=True, client="192.0.2.9")
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual(self.backups(job), {"test": ("removed", "rewrite_and_prune_ok")})
        self.assertEqual(self.calls(), ["persona-delete.sh --persona test"])
        # The request is exactly what backup-forget-persona.sh reads: one name per line, 0640, group haven-backup.
        self.assertEqual((self.root / "request.seen").read_text(), "test\n")
        self.assertEqual((self.root / "request.stat").read_text().split(), ["640", str(os.getgid())])
        self.assertEqual(self.forget_starts(), ["--system start haven-backup-forget.service "])
        self.assertEqual(sorted(p.name for p in state.iterdir()), ["forget-result"])  # no temp file, request consumed
        env = dict(l.split("=", 1) for l in (self.root / "start.env").read_text().splitlines() if "=" in l)
        self.assertEqual(set(env) - {"PWD", "SHLVL", "_", "OLDPWD"}, {"PATH", "LC_ALL"})
        audit = [(l["args"], l["result"]) for l in self.audit_lines() if l["op"] == "delete_persona"]
        flagged = {"persona": "test", "confirm": "test", "remove_from_backups": True}
        self.assertEqual(audit[0], (flagged, f"accepted job={job['id']}"))
        self.assertEqual(audit[1], (flagged, f"succeeded job={job['id']}"))
        self.assertEqual(audit[2:], [({"persona": "test", "remove_from_backups": True}, f"backup=requested job={job['id']}"),
                                     ({"persona": "test", "remove_from_backups": True},
                                      f"backup=removed reason=rewrite_and_prune_ok job={job['id']}")])

    def test_delete_without_the_box_starts_no_backup_unit(self):
        self.forget_setup(self.forget_body(["test"]))
        for index, extra in enumerate(({}, {"remove_from_backups": False})):
            with self.subTest(extra=extra):
                name = f"test{index}"
                self.declare(name, f"PERSONA_ID={name}\nPERSONA_APPS=\n")
                job = self.delete_backup(persona=name, confirm=name, **extra)
                self.assertEqual(job["state"], "succeeded")
                self.assertNotIn("backup", job)
        self.assertEqual(self.calls(self.root / "systemctl.log"), [])
        self.assertEqual(list((self.root / "state").iterdir()), [])
        self.assertFalse(any("backup=" in l["result"] for l in self.audit_lines()))

    def test_bulk_delete_with_the_box_starts_one_run_for_the_whole_batch(self):
        self.forget_setup(self.forget_body(["alpha", "beta"]))
        self.declare("alpha", "PERSONA_ID=alpha\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n")
        self.declare("beta", "PERSONA_ID=beta\nPERSONA_APPS=\n")
        job = self.delete_backup(personas=["alpha", "beta"], confirms=["alpha", "beta"], remove_from_backups=True)
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual(self.backups(job), {"alpha": ("removed", "rewrite_and_prune_ok"),
                                             "beta": ("removed", "rewrite_and_prune_ok")})
        self.assertEqual((self.root / "request.seen").read_text(), "alpha\nbeta\n")
        self.assertEqual(self.forget_starts(), ["--system start haven-backup-forget.service "])
        accepted = [l for l in self.audit_lines() if l["result"].startswith("accepted")]
        self.assertEqual(sorted((l["args"]["persona"], l["args"]["remove_from_backups"]) for l in accepted),
                         [("alpha", True), ("beta", True)])
        per_persona = [l for l in self.audit_lines() if "backup=" in l["result"]]
        self.assertEqual(len(per_persona), 4)  # requested + outcome for each

    def test_archive_forms_request_the_archives_persona_once(self):
        self.forget_setup(self.forget_body(["test"]))
        self.make_archive()
        job = self.delete_backup(archive=self.DELETE_ARCHIVE, confirm_archive=self.DELETE_ARCHIVE, remove_from_backups=True)
        self.assertEqual(self.backups(job), {"test": ("removed", "rewrite_and_prune_ok")})
        self.assertEqual((self.root / "request.seen").read_text(), "test\n")
        (self.root / "result.body").write_text(self.forget_body(["test", "other"]))
        names = self.bulk_archives(["test-20261219T120000Z", "test-20261220T120000Z", "other-20261219T120000Z"])
        job = self.delete_backup(archives=names, confirm_archives=names, remove_from_backups=True)
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual(self.backups(job), {"test": ("removed", "rewrite_and_prune_ok"),
                                             "other": ("removed", "rewrite_and_prune_ok")})
        self.assertEqual((self.root / "request.seen").read_text(), "test\nother\n")
        self.assertEqual(len(self.forget_starts()), 2)

    def test_remove_from_backups_must_be_a_boolean_and_belongs_to_delete_only(self):
        self.forget_setup()
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        for value in ("true", "false", 1, 0, None, "yes", [], {}):
            with self.subTest(value=value):
                response = self.call(op="delete_persona", persona="test", confirm="test", remove_from_backups=value)
                self.assertEqual((response["ok"], response["error"]), (False, "invalid_field"))
        for fields in ({"op": "disable_persona", "persona": "test"}, {"op": "archive_persona", "persona": "test", "confirm": "test"},
                       {"op": "restore_persona", "archive": self.DELETE_ARCHIVE}):
            with self.subTest(fields=fields):
                response = self.call(remove_from_backups=True, **fields)
                self.assertEqual((response["ok"], response["error"]), (False, "bad_request"))
        # The flag does not complete or mix forms.
        for fields in ({}, {"persona": "test"}, {"persona": "test", "confirm": "test", "archive": self.DELETE_ARCHIVE}):
            response = self.call(op="delete_persona", remove_from_backups=True, **fields)
            self.assertEqual((response["ok"], response["error"]), (False, "bad_request"))
        self.assertEqual((self.calls(), self.forget_starts()), ([], []))

    def test_a_failed_delete_writes_no_request(self):
        state = self.forget_setup(self.forget_body(["test"]))
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        (self.scripts / "fail-persona-delete.sh").touch()
        job = self.delete_backup(persona="test", confirm="test", remove_from_backups=True)
        self.assertEqual(job["state"], "failed")
        self.assertEqual(self.backups(job), {"test": ("skipped", "delete_failed")})
        self.assertEqual((self.calls(self.root / "systemctl.log"), list(state.iterdir())), ([], []))

    def test_partial_batch_requests_only_the_personas_that_were_deleted(self):
        self.forget_setup(self.forget_body(["beta"]))
        self.declare("alpha", "PERSONA_ID=alpha\nPERSONA_APPS=hermes\n")
        self.declare("beta", "PERSONA_ID=beta\nPERSONA_APPS=\n")
        (self.scripts / "fail-persona-hermes.sh").touch()  # alpha's disable fails, so it is not deleted
        job = self.delete_backup(personas=["alpha", "beta"], confirms=["alpha", "beta"], remove_from_backups=True)
        self.assertEqual(job["state"], "failed")  # alpha's delete failed
        self.assertEqual([r["state"] for r in job["results"]], ["failed", "succeeded"])
        self.assertEqual(self.backups(job), {"alpha": ("skipped", "delete_failed"),
                                             "beta": ("removed", "rewrite_and_prune_ok")})
        self.assertEqual((self.root / "request.seen").read_text(), "beta\n")

    def test_backup_problems_never_fail_the_delete(self):
        cases = [("blocked_object_lock", 4, "delete_denied_rewrite", "blocked"), ("busy", 75, "nightly_backup_active", "busy"),
                 ("failed", 1, "rewrite_failed", "failed"), ("failed", 2, "persona_still_present", "failed")]
        for index, (status, code, reason, state) in enumerate(cases):
            with self.subTest(status=status, code=code):
                name = f"test{index}"
                self.forget_setup(self.forget_body([name], status, code, reason), rc=code)
                self.declare(name, f"PERSONA_ID={name}\nPERSONA_APPS=\n")
                job = self.delete_backup(persona=name, confirm=name, remove_from_backups=True)
                self.assertEqual(job["state"], "succeeded")
                self.assertEqual([s["state"] for s in job["steps"]], ["succeeded"])
                self.assertEqual(self.backups(job), {name: (state, reason)})
                self.assertIn(f"persona-delete.sh --persona {name}", self.calls())
                ended = [l["result"] for l in self.audit_lines() if l["args"] == {"persona": name, "confirm": name, "remove_from_backups": True}]
                self.assertEqual(ended, [f"accepted job={job['id']}", f"succeeded job={job['id']}"])
                # A refused or busy unit leaves nothing for the next start to replay.
                self.assertEqual([p.name for p in (self.root / "state").iterdir() if p.name != "forget-result"], [])

    def test_hostile_result_files_are_never_believed(self):
        ok = self.forget_body(["test"])
        old = "time=2020-01-01T00:00:00Z exit=0\npersona=test status=removed reason=rewrite_and_prune_ok\n"
        hostile = {
            "missing": None,
            "empty": "",
            "stale time": old,
            "no trailing newline": ok.rstrip("\n"),
            "extra line": ok + "persona=test status=removed reason=rewrite_and_prune_ok\n",
            "extra persona": ok + "persona=other status=removed reason=rewrite_and_prune_ok\n",
            "other persona only": self.forget_body(["other"]),
            "unknown status": self.forget_body(["test"], "success"),
            "removed with a failure code": self.forget_body(["test"], "removed", 1),
            "failed with a success code": self.forget_body(["test"], "failed", 0),
            "blocked with the wrong code": self.forget_body(["test"], "blocked_object_lock", 1),
            "busy with the wrong code": self.forget_body(["test"], "busy", 4),
            "reason with a path": self.forget_body(["test"], reason="/etc/shadow"),
            "reason with uppercase": self.forget_body(["test"], reason="Rewrite_OK"),
            "reason with a secret": self.forget_body(["test"], reason="AWS_SECRET_ACCESS_KEY=abc123"),
            "carriage return": ok.replace("\n", "\r\n"),
            "non-ascii": ok.replace("removed", "removéd"),
            "header only": "time=@NOW@ exit=0\n",
            "junk line": ok + "https://r2.example/bucket restic output\n",
            "refused with success": "time=@NOW@ exit=0\nrequest=refused status=failed reason=bad_request\n",
            "huge": ok + "x" * 8192 + "\n",
            "nul byte": ok.replace("test", "te\0st"),
        }
        for label, body in hostile.items():
            with self.subTest(label=label):
                self.forget_setup(body)
                if body is None:
                    (self.root / "result.body").unlink(missing_ok=True)
                self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
                job = self.delete_backup(persona="test", confirm="test", remove_from_backups=True)
                self.assertEqual(job["state"], "succeeded")  # the delete still stands
                self.assertEqual(self.backups(job), {"test": ("failed", "result_unreadable")})
                for text in ("shadow", "AWS_SECRET", "r2.example", "removéd"):
                    self.assertNotIn(text, json.dumps(job))

    def test_a_result_that_says_the_request_was_refused_is_reported_as_failed(self):
        self.forget_setup("time=@NOW@ exit=2\nrequest=refused status=failed reason=bad_request\n", rc=2)
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        job = self.delete_backup(persona="test", confirm="test", remove_from_backups=True)
        self.assertEqual((job["state"], self.backups(job)), ("succeeded", {"test": ("failed", "bad_request")}))

    def test_a_stale_result_from_an_earlier_run_is_not_believed(self):
        state = self.forget_setup()
        (state / "forget-result").write_text(self.forget_body(["test"]).replace("@NOW@", time.strftime(agent.UTCNOW, time.gmtime())))
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        job = self.delete_backup(persona="test", confirm="test", remove_from_backups=True)
        self.assertEqual(self.backups(job), {"test": ("failed", "result_unreadable")})

    def test_a_persona_whose_data_directory_is_present_is_never_requested(self):
        self.forget_setup(self.forget_body(["test"]))
        for kind in ("directory", "symlink"):
            with self.subTest(kind=kind):
                path = self.root / "data/test_data"
                if kind == "directory":
                    path.mkdir()
                else:
                    path.rmdir()
                    path.symlink_to(self.root / "nowhere")
                self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
                job = self.delete_backup(persona="test", confirm="test", remove_from_backups=True)
                self.assertEqual((job["state"], self.backups(job)), ("succeeded", {"test": ("skipped", "persona_present")}))
        self.assertEqual(self.calls(self.root / "systemctl.log"), [])
        self.assertEqual(list((self.root / "state").iterdir()), [])

    def test_a_request_already_waiting_or_a_symlink_in_its_place_is_never_overwritten_or_followed(self):
        state = self.forget_setup(self.forget_body(["test"]))
        target = self.root / "victim"
        target.write_text("keep\n")
        (state / "forget-request").symlink_to(target)
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        job = self.delete_backup(persona="test", confirm="test", remove_from_backups=True)
        self.assertEqual((job["state"], self.backups(job)), ("succeeded", {"test": ("busy", "request_pending")}))
        self.assertEqual((target.read_text(), (state / "forget-request").is_symlink()), ("keep\n", True))
        self.assertEqual(self.forget_starts(), [])

    def test_a_symlinked_or_writable_state_directory_is_refused(self):
        state = self.forget_setup(self.forget_body(["test"]))
        real = self.root / "real-state"
        real.mkdir()
        self.cfg.forget_dir = self.root / "link-state"
        self.cfg.forget_dir.symlink_to(real)
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        job = self.delete_backup(persona="test", confirm="test", remove_from_backups=True)
        self.assertEqual(self.backups(job), {"test": ("failed", "state_dir_unavailable")})
        self.cfg.forget_dir = state
        state.chmod(0o777)
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        job = self.delete_backup(persona="test", confirm="test", remove_from_backups=True)
        self.assertEqual(self.backups(job), {"test": ("failed", "state_dir_unsafe")})
        self.assertEqual((list(real.iterdir()), self.forget_starts()), ([], []))

    def test_a_missing_or_busy_unit_starts_nothing(self):
        self.forget_setup(self.forget_body(["test"]))
        for flag, content, expected in (("not-installed", "", ("failed", "unit_missing")), ("active", "active", ("busy", "unit_active")),
                                        ("active", "activating", ("busy", "unit_active"))):
            with self.subTest(flag=flag, content=content):
                (self.root / flag).write_text(content)
                self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
                job = self.delete_backup(persona="test", confirm="test", remove_from_backups=True)
                (self.root / flag).unlink()
                self.assertEqual((job["state"], self.backups(job)), ("succeeded", {"test": expected}))
        self.assertEqual((self.forget_starts(), list((self.root / "state").iterdir())), ([], []))

    def test_a_second_removal_from_this_agent_is_busy_not_queued(self):
        self.forget_setup(self.forget_body(["test"]))
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        self.assertTrue(self.server.agent._forget_lock.acquire(blocking=False))
        try:
            job = self.delete_backup(persona="test", confirm="test", remove_from_backups=True)
        finally:
            self.server.agent._forget_lock.release()
        self.assertEqual(self.backups(job), {"test": ("busy", "removal_running")})
        self.assertEqual(self.forget_starts(), [])

    def test_the_request_is_not_written_if_its_audit_line_cannot_be_written(self):
        state = self.forget_setup(self.forget_body(["test"]))
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        real = self.server.agent.audit

        def audit(record):
            if "backup=requested" in record["result"]:
                raise OSError("disk full")
            return real(record)

        self.server.agent.audit = audit
        try:
            job = self.delete_backup(persona="test", confirm="test", remove_from_backups=True)
        finally:
            self.server.agent.audit = real
        self.assertEqual((job["state"], self.backups(job)), ("succeeded", {"test": ("failed", "audit")}))
        self.assertEqual((self.forget_starts(), list(state.iterdir())), ([], []))

    def test_a_unit_that_outlives_the_wait_is_reported_failed_and_its_request_is_left_alone(self):
        self.forget_setup(self.forget_body(["test"]))
        (self.root / "sleep").touch()
        self.cfg.forget_timeout = 1
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        job = self.delete_backup(persona="test", confirm="test", remove_from_backups=True)
        self.assertEqual((job["state"], self.backups(job)), ("succeeded", {"test": ("failed", "timeout")}))

    def test_read_forget_result_is_strict_about_the_file_itself(self):
        state = self.forget_setup()
        body = self.forget_body(["test"]).replace("@NOW@", time.strftime(agent.UTCNOW, time.gmtime()))
        (state / "real").write_text(body)
        (state / "forget-result").symlink_to(state / "real")
        with self.assertRaises(ValueError):
            agent.read_forget_result(self.cfg, ["test"], int(time.time()))
        (state / "forget-result").unlink()
        os.mkfifo(state / "forget-result")
        with self.assertRaises(ValueError):
            agent.read_forget_result(self.cfg, ["test"], int(time.time()))
        (state / "forget-result").unlink()
        (state / "forget-result").write_text(body)
        self.assertEqual(agent.read_forget_result(self.cfg, ["test"], int(time.time())),
                         {"test": ("removed", "rewrite_and_prune_ok")})

    def test_delete_script_is_rooted_in_the_scripts_directory(self):
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        plan = agent.Agent(self.cfg).plan("delete_persona", {"persona": "test", "confirm": "test"})
        self.assertEqual(plan["steps"], [("delete", [str(self.cfg.scripts / "persona-delete.sh"), "--persona", "test"], False)])


    def test_bulk_archive_is_one_job_with_a_group_per_persona(self):
        self.bulk_declare(["one", "two"])
        response = self.raw_call(op="archive_persona", personas=["one", "two"], confirms=["one", "two"], client="192.0.2.9")
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual((job["state"], job["persona"], job["personas"]), ("succeeded", None, ["one", "two"]))
        self.assertEqual([(s["name"], s["state"]) for s in job["steps"]],
                         [("one/archive", "succeeded"), ("two/archive", "succeeded")])
        self.assertEqual(job["results"], [{"persona": "one", "state": "succeeded"}, {"persona": "two", "state": "succeeded"}])
        # Each persona's own fixed argv, in order; no stdin, no Docker call by the agent.
        self.assertEqual(self.calls(), ["persona-archive.sh one", "persona-archive.sh two"])
        self.assertEqual(self.docker_calls(), [])
        # One accepted line and one result line per persona.
        audit = [l for l in self.audit_lines() if l["op"] == "archive_persona"]
        self.assertEqual([(l["args"]["persona"], l["result"].split(" ")[0]) for l in audit],
                         [("one", "accepted"), ("two", "accepted"), ("one", "succeeded"), ("two", "succeeded")])
        for line in audit:
            self.assertEqual((line["args"]["confirm"], line["client"], line["interface"]), (line["args"]["persona"], "192.0.2.9", "web"))
        self.assertEqual(self.jobs_latest("one")["id"], job["id"])

    def jobs_latest(self, persona):
        return self.call(op="status", persona=persona)["result"]["last_apply"]

    def test_bulk_and_single_archive_need_no_reauth_window(self):
        self.bulk_declare(["one", "two"])
        for until in (None, 0, int(time.time()) - 5):
            response = self.raw_call(op="archive_persona", personas=["one"], confirms=["one"], reauth_until=until)
            self.assertTrue(response["ok"], response)
            self.wait_job(response["result"]["job"])
            self.declare("one", "PERSONA_ID=one\nPERSONA_APPS=\n", mode=0o600)
        # The single form needs no window either (#492), but still its typed name.
        self.assertEqual(self.raw_call(op="archive_persona", persona="two", confirm="nope")["ok"], False)
        response = self.raw_call(op="archive_persona", persona="two", confirm="two")
        self.assertTrue(response["ok"], response)
        self.wait_job(response["result"]["job"])

    def test_bulk_archive_refusals_run_nothing(self):
        self.bulk_declare(["one", "two"])
        self.declare("live", "PERSONA_ID=live\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n")
        many = [f"p{i}" for i in range(21)]
        cases = [
            ({"personas": ["one", "two"], "confirms": ["one", "twp"]}, "invalid_field"),   # a wrong name
            ({"personas": ["one", "two"], "confirms": ["two", "one"]}, "invalid_field"),   # swapped
            ({"personas": ["one", "two"], "confirms": ["one"]}, "invalid_field"),          # short
            ({"personas": ["one"], "confirms": ["one", "two"]}, "invalid_field"),
            ({"personas": ["one", "two"], "confirms": ["one", ""]}, "invalid_field"),
            ({"personas": ["one", "two"], "confirms": ["one", "Two"]}, "invalid_field"),
            ({"personas": ["one", "two"]}, "bad_request"),                                 # no typed names
            ({"personas": ["one", "two"], "confirms": ["one", "two"], "persona": "one"}, "bad_request"),
            ({"personas": ["one", "two"], "confirms": ["one", "two"], "confirm": "one"}, "bad_request"),
            ({"personas": ["one", "two"], "confirm": "one"}, "bad_request"),
            ({"personas": [], "confirms": []}, "invalid_field"),                           # empty
            ({"personas": many, "confirms": many}, "invalid_field"),                       # oversize
            ({"personas": ["one", "one"], "confirms": ["one", "one"]}, "invalid_field"),   # duplicate
            ({"personas": "one", "confirms": "one"}, "invalid_field"),
            ({"personas": [["one"]], "confirms": [["one"]]}, "invalid_field"),
            ({"personas": [1], "confirms": [1]}, "invalid_field"),
            ({"personas": [None], "confirms": [None]}, "invalid_field"),
            ({"personas": ["one", "../two"], "confirms": ["one", "../two"]}, "invalid_field"),
            ({"personas": ["one", "x/y"], "confirms": ["one", "x/y"]}, "invalid_field"),
            ({"personas": ["one", "two\n"], "confirms": ["one", "two\n"]}, "invalid_field"),
            ({"personas": ["one", "-rf"], "confirms": ["one", "-rf"]}, "invalid_field"),
            ({"personas": ["one", "hermes"], "confirms": ["one", "hermes"]}, "invalid_field"),  # reserved
            ({"personas": ["one", "canvas"], "confirms": ["one", "canvas"]}, "invalid_field"),
            ({"personas": ["one", "ghost"], "confirms": ["one", "ghost"]}, "not_found"),
            ({"personas": ["one", "two"], "confirms": ["one", "two"], "path": "/srv"}, "bad_request"),
        ]
        for fields, code in cases:
            with self.subTest(fields=fields):
                response = self.raw_call(op="archive_persona", **fields)
                self.assertEqual((response["ok"], response["error"]), (False, code))
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.docker_calls(), [])
        self.assertEqual(sorted(p.name for p in self.decl.iterdir()), ["live.env", "one.env", "two.env"])
        # An enabled persona is no longer refused (#518), but a mistyped name still refuses the whole batch.
        response = self.raw_call(op="archive_persona", personas=["one", "live"], confirms=["one", "liv"])
        self.assertEqual((response["ok"], response["error"]), (False, "invalid_field"))
        self.assertEqual(self.calls(), [])
        self.assertNotIn("../two", self.cfg.audit_log.read_text())
        # A request that is not valid JSON, or has a repeated key, is refused as before.
        self.assertEqual(self.raw(b'{"op":"archive_persona","personas":["one"],"personas":["two"],"confirms":["one"]}\n')["error"],
                         "bad_request")

    def test_bulk_archive_accepts_exactly_the_cap(self):
        names = [f"p{i}" for i in range(20)]
        self.bulk_declare(names)
        response = self.raw_call(op="archive_persona", personas=names, confirms=names)
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual(self.calls(), [f"persona-archive.sh {n}" for n in names])

    def test_bulk_archive_partial_failure_reports_each_persona(self):
        self.bulk_declare(["one", "two", "three"])
        (self.scripts / "fail-persona-archive.sh.two").touch()
        response = self.raw_call(op="archive_persona", personas=["one", "two", "three"], confirms=["one", "two", "three"])
        job = self.wait_job(response["result"]["job"])
        self.assertEqual(job["state"], "failed")
        self.assertIn("2 of 3", job["message"])
        self.assertEqual([(s["name"], s["state"]) for s in job["steps"]],
                         [("one/archive", "succeeded"), ("two/archive", "failed"), ("three/archive", "succeeded")])
        self.assertEqual([(r["persona"], r["state"]) for r in job["results"]],
                         [("one", "succeeded"), ("two", "failed"), ("three", "succeeded")])
        # The batch went on after the failure.
        self.assertEqual(self.calls(), ["persona-archive.sh one", "persona-archive.sh two", "persona-archive.sh three"])
        final = {l["args"]["persona"]: l["result"].split(" ")[0]
                 for l in self.audit_lines() if l["op"] == "archive_persona" and not l["result"].startswith("accepted")}
        self.assertEqual(final, {"one": "succeeded", "two": "failed", "three": "succeeded"})

    def test_bulk_archive_busy_runs_nothing(self):
        self.bulk_declare(["one", "two"])
        fd = os.open(self.cfg.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(self.raw_call(op="archive_persona", personas=["one", "two"], confirms=["one", "two"])["error"], "busy")
        finally:
            os.close(fd)
        self.assertEqual(self.calls(), [])

    def test_bulk_disable_runs_the_apply_sequence_per_persona_in_one_job(self):
        self.bulk_declare(["one", "two"], apps="hermes")
        response = self.call(op="disable_persona", personas=["one", "two"], client="192.0.2.9")
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual((job["state"], job["persona"], job["personas"]), ("succeeded", None, ["one", "two"]))
        self.assertEqual([s["name"] for s in job["steps"]],
                         [f"{p}/{s}" for p in ("one", "two") for s in ("provision", "reconcile", "routes")])
        self.assertEqual(self.calls(), ["provision-persona.sh --declaration", "persona-hermes.sh reconcile", "persona-routes.sh one",
                                        "provision-persona.sh --declaration", "persona-hermes.sh reconcile", "persona-routes.sh two"])
        for name in ("one", "two"):
            self.assertEqual((self.decl / f"{name}.env").read_text(), f"PERSONA_ID={name}\nPERSONA_APPS=\nPERSONA_INTERNET=false\n")
        self.assertEqual(sorted(p.name for p in self.decl.iterdir()), ["one.env", "two.env"])  # no staged file left
        audit = [l for l in self.audit_lines() if l["op"] == "disable_persona"]
        self.assertEqual([(l["args"], l["result"].split(" ")[0]) for l in audit],
                         [({"persona": "one"}, "accepted"), ({"persona": "two"}, "accepted"),
                          ({"persona": "one"}, "succeeded"), ({"persona": "two"}, "succeeded")])

    def test_bulk_disable_refusals_and_partial_failure(self):
        self.bulk_declare(["one", "two"], apps="hermes")
        self.declare("off", "PERSONA_ID=off\nPERSONA_APPS=\n")
        many = [f"p{i}" for i in range(21)]
        for fields, code in (({"personas": []}, "invalid_field"), ({"personas": many}, "invalid_field"),
                             ({"personas": ["one", "one"]}, "invalid_field"), ({"personas": ["one", "../two"]}, "invalid_field"),
                             ({"personas": ["one", "hermes"]}, "invalid_field"), ({"personas": "one"}, "invalid_field"),
                             ({"personas": ["one", "ghost"]}, "not_found"), ({"personas": ["one", "off"]}, "conflict"),
                             ({"personas": ["one"], "persona": "two"}, "bad_request"),
                             ({"personas": ["one"], "confirms": ["one"]}, "bad_request"), ({}, "bad_request")):
            with self.subTest(fields=fields):
                response = self.call(op="disable_persona", **fields)
                self.assertEqual((response["ok"], response["error"]), (False, code))
        self.assertEqual(self.calls(), [])
        # Nothing was staged by a refused batch.
        self.assertEqual(sorted(p.name for p in self.decl.iterdir()), ["off.env", "one.env", "two.env"])
        # A reconcile that fails for one persona leaves its declaration alone and the next persona still runs.
        (self.scripts / "fail-persona-hermes.sh.reconcile").touch()
        job = self.wait_job(self.call(op="disable_persona", personas=["one", "two"])["result"]["job"])
        self.assertEqual(job["state"], "failed")
        self.assertEqual([(s["name"], s["state"]) for s in job["steps"]],
                         [("one/provision", "succeeded"), ("one/reconcile", "failed"), ("one/routes", "skipped"),
                          ("two/provision", "succeeded"), ("two/reconcile", "failed"), ("two/routes", "skipped")])
        self.assertEqual(sorted(p.name for p in self.decl.iterdir()), ["off.env", "one.env", "two.env"])
        self.assertIn("hermes", (self.decl / "one.env").read_text())

    def test_bulk_disable_partial_failure_keeps_the_other_persona_disabled(self):
        self.bulk_declare(["one", "two"], apps="hermes")
        (self.scripts / "fail-persona-routes.sh.one").touch()
        job = self.wait_job(self.call(op="disable_persona", personas=["one", "two"])["result"]["job"])
        self.assertEqual([(r["persona"], r["state"]) for r in job["results"]], [("one", "failed"), ("two", "succeeded")])
        self.assertIn("1 of 2", job["message"])
        self.assertIn("PERSONA_APPS=\n", (self.decl / "two.env").read_text())


    # archives (#445) --------------------------------------------------------
    ARCHIVE = "test-20261219T120000Z"

    def archive_dir(self, name=ARCHIVE):
        path = self.root / "data/persona-archive" / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def test_list_archives_runs_only_the_list_flag_and_checks_every_line(self):
        (self.scripts / "list.out").write_text(
            f"{self.ARCHIVE}\ttest\t2026-12-19T12:00:00Z\t4096\tyes\n"
            "work-20261101T010203Z\twork\t2026-11-01T01:02:03Z\t10\tno\n"
            "persona-restore: noise on stderr\n"
            "../x-20261219T120000Z\tx\t2026-12-19T12:00:00Z\t1\tno\n"       # path characters
            "test-20261219T120000Z\twork\t2026-12-19T12:00:00Z\t1\tno\n"      # name and persona disagree
            "canvas-20261219T120000Z\tcanvas\t2026-12-19T12:00:00Z\t1\tno\n"  # reserved
            "<b>-20261219T120000Z\t<b>\t2026-12-19T12:00:00Z\t1\tno\n")
        response = self.call(op="list_archives")
        self.assertTrue(response["ok"], response)
        self.assertEqual(response["result"], {"archives": [
            {"archive": self.ARCHIVE, "persona": "test", "archived": "2026-12-19T12:00:00Z", "size": 4096,
             "encrypted": True},
            {"archive": "work-20261101T010203Z", "persona": "work", "archived": "2026-11-01T01:02:03Z",
             "size": 10, "encrypted": False}]})
        self.assertEqual(self.calls(), ["persona-restore.sh --list"])
        for fields in ({"archive": self.ARCHIVE}, {"path": "/"}):
            self.assertEqual(self.call(op="list_archives", **fields)["error"], "bad_request")
        self.assertEqual(self.calls(), ["persona-restore.sh --list"])
        # No archives: an empty list. A failing script: a refusal, no output echoed.
        (self.scripts / "list.out").write_text("")
        self.assertEqual(self.call(op="list_archives")["result"], {"archives": []})
        (self.scripts / "fail-persona-restore.sh").touch()
        response = self.call(op="list_archives")
        self.assertEqual((response["ok"], response["error"]), (False, "failed"))
        self.assertNotIn("failed step", json.dumps(response))

    def test_restore_runs_only_the_restore_script_with_the_archive_name(self):
        self.archive_dir()
        response = self.call(op="restore_persona", archive=self.ARCHIVE, client="192.0.2.9")
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual((job["state"], job["op"], job["persona"]), ("succeeded", "restore_persona", "test"))
        self.assertEqual([(s["name"], s["state"]) for s in job["steps"]], [("restore", "succeeded")])
        self.assertEqual(self.calls(), [f"persona-restore.sh {self.ARCHIVE}"])
        self.assertEqual((self.scripts / "persona-restore.sh.stdin").read_text(), "")
        self.assertEqual(self.docker_calls(), [])
        self.assertNotIn("supersecretvalue123", "\n".join(job["steps"][0]["output"]))
        audit = [l for l in self.audit_lines() if l["op"] == "restore_persona"]
        self.assertEqual([l["result"] for l in audit], [f"accepted job={job['id']}", f"succeeded job={job['id']}"])
        for line in audit:
            self.assertEqual((line["args"], line["client"]), ({"archive": self.ARCHIVE}, "192.0.2.9"))
        self.assertNotIn("supersecretvalue123", self.cfg.audit_log.read_text())

    def test_restore_needs_no_reauth_window_by_decision(self):
        # Owner decision on #445: restore deletes nothing and needs no password re-entry.
        self.assertNotIn("restore_persona", agent.FRESH_OPS)
        self.assertNotIn("list_archives", agent.FRESH_OPS)

    def test_restore_refusals_run_nothing(self):
        self.archive_dir()
        self.archive_dir("hermes-20261219T120000Z")
        self.declare("test", "PERSONA_ID=test\nPERSONA_APPS=\n")
        (self.root / "data/persona-archive/file-20261219T120000Z").write_text("not a directory")
        (self.root / "data/persona-archive/link-20261219T120000Z").symlink_to(self.root)
        cases = [
            ({"archive": self.ARCHIVE}, "conflict"),                     # name in use
            ({"archive": "ghost-20261219T120000Z"}, "not_found"),        # unknown archive
            ({"archive": "file-20261219T120000Z"}, "not_found"),         # not a directory
            ({"archive": "link-20261219T120000Z"}, "not_found"),         # a symlink
            ({"archive": "hermes-20261219T120000Z"}, "invalid_field"),   # reserved persona
            ({"archive": "../test-20261219T120000Z"}, "invalid_field"),
            ({"archive": "x/../test-20261219T120000Z"}, "invalid_field"),
            ({"archive": "/etc/passwd"}, "invalid_field"),
            ({"archive": "test-20261219T120000Z/"}, "invalid_field"),
            ({"archive": "test-20261219T120000Z\n"}, "invalid_field"),
            ({"archive": "test-20261219T120000Z extra"}, "invalid_field"),
            ({"archive": "test-2026121T120000Z"}, "invalid_field"),
            ({"archive": "Test-20261219T120000Z"}, "invalid_field"),
            ({"archive": "-rf-20261219T120000Z"}, "invalid_field"),
            ({"archive": "--list"}, "invalid_field"),
            ({"archive": ""}, "invalid_field"),
            ({"archive": None}, "invalid_field"),
            ({"archive": [self.ARCHIVE]}, "invalid_field"),
            ({"archive": 5}, "invalid_field"),
            ({}, "bad_request"),
            ({"archive": self.ARCHIVE, "persona": "test"}, "bad_request"),
            ({"archive": self.ARCHIVE, "path": "/srv"}, "bad_request"),
        ]
        for fields, code in cases:
            with self.subTest(fields=fields):
                response = self.call(op="restore_persona", **fields)
                self.assertEqual((response["ok"], response["error"]), (False, code))
        self.assertEqual(self.calls(), [])
        self.assertNotIn("../test", self.cfg.audit_log.read_text())
        # Only delete_persona deletes (#410); these are not operations.
        for op in ("delete_archive", "purge_archive"):
            self.assertEqual(self.call(op=op, archive=self.ARCHIVE)["error"], "unknown_op")

    def test_restore_failure_and_lock(self):
        self.archive_dir()
        (self.scripts / "fail-persona-restore.sh").touch()
        job = self.wait_job(self.call(op="restore_persona", archive=self.ARCHIVE)["result"]["job"])
        self.assertEqual((job["state"], job["message"]), ("failed", "A step failed."))
        self.assertIn(("restore_persona", f"failed job={job['id']}"),
                      [(l["op"], l["result"]) for l in self.audit_lines()])
        fd = os.open(self.cfg.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(self.call(op="restore_persona", archive=self.ARCHIVE)["error"], "busy")
        finally:
            os.close(fd)
        self.assertEqual(self.calls(), [f"persona-restore.sh {self.ARCHIVE}"])

    # bulk rehydrate and delete of archives (#506) -----------------------------

    BULK_ARCHIVES = ["one-20261219T120000Z", "two-20261219T120000Z", "three-20261219T120000Z"]

    def bulk_archives(self, names=None):
        names = names or self.BULK_ARCHIVES
        for name in names:
            self.archive_dir(name)
        return names

    def test_bulk_restore_is_one_job_with_a_group_per_archive(self):
        names = self.bulk_archives()
        response = self.call(op="restore_persona", archives=names, client="192.0.2.9")
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual((job["state"], job["op"], job["persona"]), ("succeeded", "restore_persona", None))
        self.assertEqual([(s["name"], s["state"]) for s in job["steps"]],
                         [(f"{n}/restore", "succeeded") for n in names])
        self.assertEqual([(r["archive"], r["state"]) for r in job["results"]], [(n, "succeeded") for n in names])
        self.assertEqual(self.calls(), [f"persona-restore.sh {n}" for n in names])
        self.assertEqual(self.docker_calls(), [])
        audit = [l for l in self.audit_lines() if l["op"] == "restore_persona"]
        self.assertEqual(sorted((l["args"]["archive"], l["result"].split(" ")[0]) for l in audit),
                         sorted([(n, "accepted") for n in names] + [(n, "succeeded") for n in names]))
        for line in audit:
            self.assertEqual(line["args"], {"archive": line["args"]["archive"]})
        self.assertNotIn("restore_persona", agent.FRESH_OPS)

    def test_bulk_restore_refuses_the_whole_batch_on_one_bad_entry(self):
        names = self.bulk_archives()
        self.archive_dir("taken-20261219T120000Z")
        self.archive_dir("hermes-20261219T120000Z")
        self.archive_dir("one-20261220T120000Z")  # a second archive of persona one
        self.declare("taken", "PERSONA_ID=taken\nPERSONA_APPS=\n")
        (self.root / "data/persona-archive/file-20261219T120000Z").write_text("x")
        (self.root / "data/persona-archive/link-20261219T120000Z").symlink_to(self.root)
        cases = [
            (["one-20261219T120000Z", "taken-20261219T120000Z"], "conflict"),             # name in use
            (["one-20261219T120000Z", "one-20261220T120000Z"], "conflict"),               # same persona twice
            (["one-20261219T120000Z", "ghost-20261219T120000Z"], "not_found"),
            (["one-20261219T120000Z", "file-20261219T120000Z"], "not_found"),
            (["one-20261219T120000Z", "link-20261219T120000Z"], "not_found"),
            (["one-20261219T120000Z", "one-20261219T120000Z"], "invalid_field"),          # duplicate
            (["one-20261219T120000Z", "hermes-20261219T120000Z"], "invalid_field"),       # reserved
            (["one-20261219T120000Z", "../two-20261219T120000Z"], "invalid_field"),
            (["one-20261219T120000Z", "two-20261219T120000Z/"], "invalid_field"),
            (["one-20261219T120000Z", "two-20261219T120000Z\n"], "invalid_field"),
            (["one-20261219T120000Z", "--list"], "invalid_field"),
            (["one-20261219T120000Z", None], "invalid_field"),
            ([], "invalid_field"),
            ("one-20261219T120000Z", "invalid_field"),
            ([f"p{i}-20261219T120000Z" for i in range(21)], "invalid_field"),
        ]
        for archives, code in cases:
            with self.subTest(archives=archives):
                response = self.call(op="restore_persona", archives=archives)
                self.assertEqual((response["ok"], response["error"]), (False, code))
        for fields in ({"archive": names[0], "archives": names[:1]}, {"archives": names, "persona": "one"},
                       {"archives": names, "confirm_archives": names}, {}):
            with self.subTest(fields=fields):
                self.assertEqual(self.call(op="restore_persona", **fields)["error"], "bad_request")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.docker_calls(), [])

    def test_bulk_restore_accepts_exactly_the_cap(self):
        names = [f"p{i}-20261219T120000Z" for i in range(20)]
        self.bulk_archives(names)
        job = self.wait_job(self.call(op="restore_persona", archives=names)["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual(len(self.calls()), 20)

    def test_bulk_restore_partial_failure_keeps_going(self):
        names = self.bulk_archives()
        (self.scripts / f"fail-persona-restore.sh.{names[1]}").touch()
        job = self.wait_job(self.call(op="restore_persona", archives=names)["result"]["job"])
        self.assertEqual(job["state"], "failed")
        self.assertIn("2 of 3 archives", job["message"])
        self.assertEqual([(r["archive"], r["state"]) for r in job["results"]],
                         [(names[0], "succeeded"), (names[1], "failed"), (names[2], "succeeded")])
        self.assertEqual(self.calls(), [f"persona-restore.sh {n}" for n in names])
        final = {l["args"]["archive"]: l["result"].split(" ")[0]
                 for l in self.audit_lines() if l["op"] == "restore_persona" and not l["result"].startswith("accepted")}
        self.assertEqual(final, {names[0]: "succeeded", names[1]: "failed", names[2]: "succeeded"})

    def test_bulk_restore_busy_runs_nothing(self):
        names = self.bulk_archives()
        held = os.open(self.cfg.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.call(op="restore_persona", archives=names)["error"], "busy")
        finally:
            os.close(held)
        self.assertEqual(self.calls(), [])

    def test_bulk_delete_archives_is_one_secure_job_with_one_typed_name_each(self):
        names = self.bulk_archives()
        response = self.call(op="delete_persona", archives=names, confirm_archives=names)
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual([(s["name"], s["state"]) for s in job["steps"]],
                         [(f"{n}/delete", "succeeded") for n in names])
        self.assertEqual([r["archive"] for r in job["results"]], names)
        self.assertEqual(self.calls(), [f"persona-delete.sh --archive {n}" for n in names])
        audit = [l for l in self.audit_lines() if l["op"] == "delete_persona"]
        self.assertEqual(len(audit), 6)
        for line in audit:
            self.assertEqual(line["args"], {"archive": line["args"]["archive"],
                                            "confirm_archive": line["args"]["archive"]})
        self.assertNotIn("delete_persona", agent.FRESH_OPS)

    def test_bulk_delete_archives_allows_two_archives_of_one_persona(self):
        names = self.bulk_archives(["one-20261219T120000Z", "one-20261220T120000Z"])
        job = self.wait_job(self.call(op="delete_persona", archives=names, confirm_archives=names)["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual(len(self.calls()), 2)

    def test_bulk_delete_archives_refuses_the_whole_batch_before_anything_runs(self):
        names = self.bulk_archives()
        (self.root / "data/persona-archive/file-20261219T120000Z").write_text("x")
        cases = [
            ({"archives": names, "confirm_archives": names[:2] + ["thrfe-20261219T120000Z"]}, "invalid_field"),  # mistyped
            ({"archives": names, "confirm_archives": [names[1], names[0], names[2]]}, "invalid_field"),        # order
            ({"archives": names, "confirm_archives": names[:2]}, "invalid_field"),
            ({"archives": names[:2] + [names[0]], "confirm_archives": names[:2] + [names[0]]}, "invalid_field"),
            ({"archives": [names[0], "ghost-20261219T120000Z"],
              "confirm_archives": [names[0], "ghost-20261219T120000Z"]}, "not_found"),
            ({"archives": [names[0], "file-20261219T120000Z"],
              "confirm_archives": [names[0], "file-20261219T120000Z"]}, "not_found"),
            ({"archives": [names[0], "../x-20261219T120000Z"],
              "confirm_archives": [names[0], "../x-20261219T120000Z"]}, "invalid_field"),
            ({"archives": [names[0], "canvas-20261219T120000Z"],
              "confirm_archives": [names[0], "canvas-20261219T120000Z"]}, "invalid_field"),
            ({"archives": [], "confirm_archives": []}, "invalid_field"),
            ({"archives": [f"p{i}-20261219T120000Z" for i in range(21)],
              "confirm_archives": [f"p{i}-20261219T120000Z" for i in range(21)]}, "invalid_field"),
            ({"archives": names}, "bad_request"),
            ({"confirm_archives": names}, "bad_request"),
            ({"archives": names, "confirm_archives": names, "mode": "plain"}, "bad_request"),
            ({"archives": names, "confirm_archives": names, "secure": True}, "bad_request"),
            ({"archives": names, "confirm_archives": names, "personas": ["one"], "confirms": ["one"]}, "bad_request"),
            ({"archives": names, "confirm_archives": names, "archive": names[0]}, "bad_request"),
            ({"archives": names, "confirm": "x"}, "bad_request"),
        ]
        for fields, code in cases:
            with self.subTest(fields=fields):
                response = self.call(op="delete_persona", **fields)
                self.assertEqual((response["ok"], response["error"]), (False, code))
        self.assertEqual(self.calls(), [])
        for name in names:
            self.assertTrue((self.root / "data/persona-archive" / name).is_dir())

    def test_bulk_delete_archives_partial_failure_keeps_going(self):
        names = self.bulk_archives()
        (self.scripts / "fail-persona-delete.sh").touch()  # every delete step fails; none stops the next
        job = self.wait_job(self.call(op="delete_persona", archives=names, confirm_archives=names)["result"]["job"])
        self.assertEqual(job["state"], "failed")
        self.assertEqual([r["state"] for r in job["results"]], ["failed"] * 3)
        self.assertEqual(self.calls(), [f"persona-delete.sh --archive {n}" for n in names])  # all three still ran

    def test_bulk_delete_archives_busy_runs_nothing(self):
        names = self.bulk_archives()
        held = os.open(self.cfg.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(held, fcntl.LOCK_EX)
            self.assertEqual(self.call(op="delete_persona", archives=names, confirm_archives=names)["error"], "busy")
        finally:
            os.close(held)
        self.assertEqual(self.calls(), [])

    def test_cli_archives_and_restore_requests(self):
        loader = importlib.machinery.SourceFileLoader("haven_admin_cli", str(HERE / "haven-admin"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        parse = module.build_parser().parse_args
        self.assertEqual(module.request_for(parse(["archives"])), {"op": "list_archives"})
        self.assertEqual(module.request_for(parse(["restore", self.ARCHIVE])),
                         {"op": "restore_persona", "archive": self.ARCHIVE})

    # app credentials (#352) ---------------------------------------------------
    OLD = "old-synthetic-password-0123456789"

    def credential_persona(self, record=OLD, apps="hermes,files", mode=0o600):
        """A declared persona, its root-only record, and a docker that finds a files container."""
        self.declare("test", f"PERSONA_ID=test\nPERSONA_APPS={apps}\nPERSONA_INTERNET=true\nPERSONA_OWNER={OWNER}\n",
                     mode=0o600)
        (self.root / "docker").write_text(FAKE_DOCKER_FILES)
        state = self.root / "data/test_data"
        state.mkdir(mode=0o700)
        state.chmod(0o700)
        if record is not None:
            secrets_dir = state / ".secrets"
            secrets_dir.mkdir(mode=0o700)
            secrets_dir.chmod(0o700)
            path = secrets_dir / "files-admin-password"
            path.write_text(record + "\n")
            path.chmod(mode)
        return state / ".secrets"

    def everything_written(self):
        """Every byte the agent could have logged or recorded, as one string."""
        text = ""
        for path in self.root.rglob("*"):
            if path.is_file() and path.name != "files-admin-password" and path.name != "exec.stdin":
                text += path.read_text(errors="replace")
        return text

    def test_reveal_returns_the_record_and_audits_without_it(self):
        self.credential_persona()
        response = self.call(op="app_credential_reveal", persona="test", app="files", client="192.0.2.9")
        self.assertEqual(response, {"ok": True, "result": {"password": self.OLD}})
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.docker_calls() if (self.root / "docker.log").exists() else [], [])
        lines = [l for l in self.audit_lines() if l["op"] == "app_credential_reveal"]
        self.assertEqual([l["result"] for l in lines], ["accepted", "ok"])
        self.assertEqual(lines[0]["args"], {"persona": "test", "app": "files"})
        self.assertEqual((lines[0]["interface"], lines[0]["client"]), ("web", "192.0.2.9"))
        self.assertNotIn(self.OLD, self.everything_written())

    def test_credential_ops_need_no_fresh_window(self):
        """#492: reveal works with no window and with a stale one; the schema checks still apply."""
        self.credential_persona()
        for extra in ({}, {"reauth_until": 1}):
            response = self.call(op="app_credential_reveal", persona="test", app="files", **extra)
            self.assertTrue(response["ok"], response)
        self.assertNotEqual(self.call(op="app_credential_reveal", persona="test", app="hermes").get("error"), None)
        self.assertEqual(self.call(op="app_credential_reveal", persona="Bad", app="files")["ok"], False)

    def test_credential_schema_refusals(self):
        self.credential_persona()
        cases = [
            {"persona": "test", "app": "hermes"}, {"persona": "test", "app": "../files"},
            {"persona": "test", "app": ["files"]}, {"persona": "test"}, {"app": "files"},
            {"persona": "test", "app": "files", "confirm": "test"}, {"persona": "test", "app": "files", "password": "x"},
            {"persona": "Bad", "app": "files"}, {"persona": "../test", "app": "files"},
            {"persona": "hermes", "app": "files"}, {"persona": "nobody", "app": "files"},
        ]
        for op in ("app_credential_reveal", "app_credential_reset"):
            for fields in cases:
                with self.subTest(op=op, fields=fields):
                    self.assertFalse(self.call(op=op, **fields)["ok"])
        self.assertFalse((self.root / "docker.log").exists())
        self.assertEqual(self.calls(), [])
        self.assertEqual((self.root / "data/test_data/.secrets/files-admin-password").read_text(), self.OLD + "\n")

    def test_reveal_refuses_an_unsafe_record(self):
        for label, change in (
            ("mode 0644", lambda d: (d / "files-admin-password").chmod(0o644)),
            ("mode 0640", lambda d: (d / "files-admin-password").chmod(0o640)),
            ("mode 0400", lambda d: (d / "files-admin-password").chmod(0o400)),
            ("hard link", lambda d: os.link(d / "files-admin-password", d / "other")),
            ("symlink", lambda d: (os.replace(d / "files-admin-password", d / "real"),
                                   os.symlink("real", d / "files-admin-password"))),
            ("directory mode", lambda d: d.chmod(0o755)),
            ("bad content", lambda d: (d / "files-admin-password").write_text("short\n")),
            ("long content", lambda d: (d / "files-admin-password").write_text("a" * 200 + "\n")),
            ("two lines", lambda d: (d / "files-admin-password").write_text(self.OLD + "\n" + self.OLD + "\n")),
        ):
            with self.subTest(label):
                self.tearDown_state()
                directory = self.credential_persona()
                change(directory)
                response = self.call(op="app_credential_reveal", persona="test", app="files")
                self.assertFalse(response["ok"], label)
                self.assertIn(response["error"], ("unsafe", "not_found"))
                self.assertNotIn("password", response.get("result") or {})
                self.assertNotIn("old-synthetic", json.dumps(response))
                directory.chmod(0o700)

    def test_reveal_refuses_a_linked_secrets_directory_or_missing_record(self):
        directory = self.credential_persona()
        real = directory.with_name("elsewhere")
        directory.rename(real)
        os.symlink(real, directory)
        self.assertEqual(self.call(op="app_credential_reveal", persona="test", app="files")["error"], "unsafe")
        directory.unlink()
        real.rename(directory)
        (directory / "files-admin-password").unlink()
        response = self.call(op="app_credential_reveal", persona="test", app="files")
        self.assertEqual(response["error"], "not_found")
        self.assertIn("Reset", response["message"])

    def tearDown_state(self):
        """Forget the persona a previous subtest built."""
        import shutil
        state = self.root / "data/test_data"
        if state.exists():
            shutil.rmtree(state)
        (self.decl / "test.env").unlink(missing_ok=True)

    def test_reset_runs_a_fixed_argv_with_the_password_on_stdin(self):
        directory = self.credential_persona()
        response = self.call(op="app_credential_reset", persona="test", app="files", client="192.0.2.9")
        self.assertTrue(response["ok"], response)
        new = response["result"]["password"]
        self.assertRegex(new, r"[A-Za-z0-9_-]{32}")
        self.assertNotEqual(new, self.OLD)
        self.assertTrue(response["result"]["config"])
        calls = self.docker_calls()
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].startswith("ps --no-trunc --filter label=com.docker.compose.project=haven-persona-test"))
        self.assertEqual(calls[1], f"exec -i {'0' * 63}7 /home/filebrowser/filebrowser user set admin --admin --password ")
        # Neither the new nor the old value is in any argument, the environment or any log.
        self.assertEqual((self.root / "exec.stdin").read_text(), new + "\n")
        for text in ("\n".join(calls), (self.root / "exec.env").read_text(), self.everything_written()):
            self.assertNotIn(new, text)
            self.assertNotIn(self.OLD, text)
        record = directory / "files-admin-password"
        self.assertEqual((record.read_text(), stat.S_IMODE(record.stat().st_mode), record.stat().st_nlink),
                         (new + "\n", 0o600, 1))
        self.assertEqual(sorted(p.name for p in directory.iterdir()), ["files-admin-password"])
        # The config is re-rendered by the provisioner from the new record.
        self.assertEqual(self.calls(), ["provision-persona.sh --declaration"])
        self.assertIn("PERSONA_ID=test", (self.scripts / "provision-persona.sh.stdin").read_text())
        lines = [l for l in self.audit_lines() if l["op"] == "app_credential_reset"]
        self.assertEqual([l["result"] for l in lines], ["accepted", "ok"])
        self.assertEqual(lines[0]["args"], {"persona": "test", "app": "files"})
        # The new password is revealable.
        self.assertEqual(self.call(op="app_credential_reveal", persona="test", app="files")["result"],
                         {"password": new})

    def test_reset_works_for_a_persona_without_a_record(self):
        """A persona created before #428: no .secrets directory at all."""
        self.credential_persona(record=None)
        response = self.call(op="app_credential_reset", persona="test", app="files")
        self.assertTrue(response["ok"], response)
        directory = self.root / "data/test_data/.secrets"
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        record = directory / "files-admin-password"
        self.assertEqual((record.read_text(), stat.S_IMODE(record.stat().st_mode)),
                         (response["result"]["password"] + "\n", 0o600))
        self.assertEqual(self.call(op="app_credential_reveal", persona="test", app="files")["result"],
                         {"password": response["result"]["password"]})

    def test_reset_failures_change_nothing(self):
        directory = self.credential_persona()
        record = directory / "files-admin-password"
        # FileBrowser rejects the change: the old record stays, no staged file is left.
        (self.root / "fail-exec").touch()
        response = self.call(op="app_credential_reset", persona="test", app="files")
        self.assertEqual(response["error"], "failed")
        self.assertEqual(record.read_text(), self.OLD + "\n")
        self.assertEqual([p.name for p in directory.iterdir()], ["files-admin-password"])
        self.assertEqual(self.calls(), [])
        self.assertNotIn(self.OLD, json.dumps(response))
        # No running container: nothing is executed.
        (self.root / "fail-exec").unlink()
        (self.root / "no-files").touch()
        execs = sum(c.startswith("exec") for c in self.docker_calls())
        self.assertEqual(self.call(op="app_credential_reset", persona="test", app="files")["error"], "conflict")
        self.assertEqual(sum(c.startswith("exec") for c in self.docker_calls()), execs)
        (self.root / "no-files").unlink()
        # Held apply lock.
        fd = os.open(self.cfg.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(self.call(op="app_credential_reset", persona="test", app="files")["error"], "busy")
        finally:
            os.close(fd)
        self.assertEqual(record.read_text(), self.OLD + "\n")
        # Reveal is still allowed while another change holds the lock, and a failure is audited.
        results = [l["result"] for l in self.audit_lines() if l["op"] == "app_credential_reset"]
        self.assertIn("failed", results)
        self.assertIn("conflict", results)
        self.assertIn("busy", results)
        self.assertNotIn(self.OLD, self.everything_written())

    TYPED = "Synthetic-typed-passphrase-0123456789"

    def test_set_uses_the_typed_value_on_stdin_and_never_returns_or_logs_it(self):
        directory = self.credential_persona(record=None)
        response = self.call(op="app_credential_set", persona="test", app="files", password=self.TYPED,
                             client="192.0.2.9")
        self.assertEqual(response, {"ok": True, "result": {"config": True}})
        self.assertEqual((self.root / "exec.stdin").read_text(), self.TYPED + "\n")
        calls = self.docker_calls()
        self.assertEqual(calls[1], f"exec -i {'0' * 63}7 /home/filebrowser/filebrowser user set admin --admin --password ")
        record = directory / "files-admin-password"
        self.assertEqual((record.read_text(), stat.S_IMODE(record.stat().st_mode)), (self.TYPED + "\n", 0o600))
        self.assertEqual(self.calls(), ["provision-persona.sh --declaration"])
        for text in ("\n".join(calls), (self.root / "exec.env").read_text(), self.everything_written()):
            self.assertNotIn(self.TYPED, text)
        lines = [l for l in self.audit_lines() if l["op"] == "app_credential_set"]
        self.assertEqual([l["result"] for l in lines], ["accepted", "ok"])
        self.assertEqual(lines[0]["args"], {"persona": "test", "app": "files"})
        # Reveal now returns the typed value, and reset still works afterwards.
        self.assertEqual(self.call(op="app_credential_reveal", persona="test", app="files")["result"],
                         {"password": self.TYPED})
        self.assertNotEqual(self.call(op="app_credential_reset", persona="test", app="files")["result"]["password"],
                            self.TYPED)

    def test_set_refuses_invalid_values_and_runs_nothing(self):
        directory = self.credential_persona()
        for bad in ("a" * 23, "a" * 65, "", "short", "has space in it " * 3, "a" * 24 + "\n", "a" * 23 + "!",
                    "a" * 23 + "\u00e9", "../" * 10, None, 7, ["a" * 30], {"a": 1}):
            with self.subTest(bad=bad):
                response = self.call(op="app_credential_set", persona="test", app="files", password=bad)
                self.assertEqual((response["ok"], response["error"]), (False, "invalid_field"))
                self.assertNotIn("aaaaaaaaaaaa", json.dumps(response))
        for fields in ({"persona": "test", "app": "files"}, {"persona": "test", "app": "hermes", "password": self.TYPED},
                       {"persona": "Bad", "app": "files", "password": self.TYPED}):
            self.assertFalse(self.call(op="app_credential_set", **fields)["ok"])
        self.assertFalse((self.root / "docker.log").exists())
        self.assertEqual(self.calls(), [])
        self.assertEqual((directory / "files-admin-password").read_text(), self.OLD + "\n")
        self.assertNotIn("aaaaaaaaaaaa", self.cfg.audit_log.read_text())

    def test_set_needs_no_fresh_window_and_audit(self):
        self.credential_persona()
        response = self.call(op="app_credential_set", persona="test", app="files", password=self.TYPED, reauth_until=1)
        self.assertTrue(response["ok"], response)
        self.assertNotIn(self.TYPED, json.dumps(response))
        self.assertNotIn(self.TYPED, self.cfg.audit_log.read_text())
        self.assertTrue(self.call(op="list")["ok"])

    def test_set_audit_failure_refuses_before_docker(self):
        self.credential_persona()
        self.assertTrue(self.call(op="list")["ok"])
        self.cfg.audit_log.chmod(0o644)
        self.assertEqual(self.call(op="app_credential_set", persona="test", app="files",
                                   password=self.TYPED)["error"], "audit")
        self.assertFalse(any(c.startswith("exec") for c in self.docker_calls()))

    def test_set_failure_keeps_the_old_record(self):
        directory = self.credential_persona()
        (self.root / "fail-exec").touch()
        response = self.call(op="app_credential_set", persona="test", app="files", password=self.TYPED)
        self.assertEqual(response["error"], "failed")
        self.assertNotIn(self.TYPED, json.dumps(response))
        self.assertEqual([p.name for p in directory.iterdir()], ["files-admin-password"])
        self.assertEqual((directory / "files-admin-password").read_text(), self.OLD + "\n")
        self.assertNotIn(self.TYPED, self.everything_written())

    def test_reset_refuses_a_persona_without_files(self):
        self.credential_persona(apps="hermes")
        self.assertEqual(self.call(op="app_credential_reset", persona="test", app="files")["error"], "conflict")
        self.assertFalse((self.root / "docker.log").exists())

    def test_reset_reports_a_failed_config_refresh_and_still_returns_the_password(self):
        directory = self.credential_persona()
        (self.scripts / "fail-provision-persona.sh").touch()
        response = self.call(op="app_credential_reset", persona="test", app="files")
        self.assertTrue(response["ok"], response)
        self.assertFalse(response["result"]["config"])
        self.assertEqual((directory / "files-admin-password").read_text(), response["result"]["password"] + "\n")

    def test_audit_failure_returns_no_password(self):
        directory = self.credential_persona()
        self.assertTrue(self.call(op="list")["ok"])  # creates the audit log
        self.cfg.audit_log.chmod(0o644)  # unsafe: the agent refuses to write to it
        response = self.call(op="app_credential_reveal", persona="test", app="files")
        self.assertEqual(response["error"], "audit")
        self.assertNotIn(self.OLD, json.dumps(response))
        response = self.call(op="app_credential_reset", persona="test", app="files")
        self.assertFalse(response["ok"])
        self.assertFalse(any(c.startswith("exec") for c in self.docker_calls()))
        self.assertEqual((directory / "files-admin-password").read_text(), self.OLD + "\n")

    def test_cli_archive_request(self):
        loader = importlib.machinery.SourceFileLoader("haven_admin_cli", str(HERE / "haven-admin"))
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        parse = module.build_parser().parse_args
        self.assertEqual(module.request_for(parse(["archive", "test", "--confirm", "test"])),
                         {"op": "archive_persona", "persona": "test", "confirm": "test"})
        with self.assertRaises(SystemExit), open(os.devnull, "w") as quiet:
            stderr, sys.stderr = sys.stderr, quiet
            try:
                parse(["archive", "test"])
            finally:
                sys.stderr = stderr

    def test_missing_persona_for_change(self):
        self.assertEqual(self.call(op="set_apps", persona="ghost", apps=["hermes"])["error"], "not_found")
        self.assertEqual(self.call(op="disable_persona", persona="ghost")["error"], "not_found")
        self.assertEqual(self.call(op="reapply_routes", persona="ghost")["error"], "not_found")
        self.assertEqual(self.calls(), [])

    def test_lock_contention_returns_busy(self):
        self.declare("assistant", "PERSONA_ID=assistant\nPERSONA_APPS=hermes\n")
        # Hold the lock the way persona-reconcile.sh would.
        fd = os.open(self.cfg.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            for request in ({"op": "set_internet", "persona": "assistant", "internet": False},
                            {"op": "reapply_routes"}):
                self.assertEqual(self.call(**request)["error"], "busy")
            # Reads take no lock.
            self.assertTrue(self.call(op="status", persona="assistant")["ok"])
        finally:
            os.close(fd)
        self.assertNotIn("persona-hermes.sh reconcile", self.calls())
        # A running agent job also holds it.
        (self.scripts / "slow-persona-routes.sh").touch()
        first = self.call(op="reapply_routes")
        self.assertTrue(first["ok"])
        self.assertEqual(self.call(op="reapply_routes")["error"], "busy")
        self.assertEqual(self.wait_job(first["result"]["job"])["state"], "succeeded")

    # doctor, deploy_status, backup_status ---------------------------------

    def test_doctor_runs_fixed_argv_and_groups_results(self):
        started = self.call(op="doctor")
        self.assertTrue(started["ok"], started)
        job = self.wait_job(started["result"]["job"])
        self.assertEqual((job["op"], job["state"], job["message"]), ("doctor", "succeeded", "Doctor found failures."))
        self.assertEqual(self.calls(), ["doctor.sh --no-cloud"])
        result = job["result"]
        self.assertEqual((result["exit"], result["overall"]), (2, "fail"))
        self.assertEqual(result["summary"], {"pass": 2, "warn": 1, "fail": 1})
        self.assertEqual([i["section"] for i in result["groups"]["pass"]], ["Host", "Containers", "Containers"])
        self.assertEqual(len(result["groups"]["warn"]), 1)
        self.assertEqual([i["section"] for i in result["groups"]["fail"]], ["Containers"])
        self.assertEqual([r["level"] for r in result["remedies"]], ["warn", "fail"])
        self.assertFalse(any("an info line" in i["text"] for g in result["groups"].values() for i in g))

    def test_doctor_summary_ignores_the_banner_bars_at_the_top(self):
        # Before the fix the banner was read as the summary block: counts came out
        # 0/0/0 and every result line was listed as a remedy.
        job = self.wait_job(self.call(op="doctor")["result"]["job"])
        result = job["result"]
        self.assertEqual(result["summary"], {"pass": 2, "warn": 1, "fail": 1})
        self.assertEqual(sum(len(g) for g in result["groups"].values()), 5)
        self.assertEqual(len(result["remedies"]), 2)
        self.assertFalse(any("Disk" in r["text"] or "accepted" in r["text"] for r in result["remedies"]))

    def test_parse_doctor_without_a_summary_line_counts_the_results(self):
        result = agent.parse_doctor("====\n  banner\n====\n\nHost\n  \u2713 Disk ok\n  ! slow\n".encode(), 1)
        self.assertEqual(result["summary"], {"pass": 1, "warn": 1, "fail": 0})
        self.assertEqual(result["remedies"], [])

    def test_doctor_environment_is_exactly_path_lc_all_and_home(self):
        self.wait_job(self.call(op="doctor")["result"]["job"])
        env = dict(l.split("=", 1) for l in (self.root / "app/doctor.env").read_text().splitlines() if "=" in l)
        env.pop("PWD", None)
        env.pop("_", None)
        env.pop("SHLVL", None)
        self.assertEqual(env, {"PATH": agent.CLEAN_PATH, "LC_ALL": "C", "HOME": "/root"})
        self.assertEqual(agent.DOCTOR_ENV, {"PATH": agent.CLEAN_PATH, "LC_ALL": "C", "HOME": "/root"})

    def test_doctor_output_is_redacted_but_markup_is_kept_for_the_web_to_escape(self):
        job = self.wait_job(self.call(op="doctor")["result"]["job"])
        text = json.dumps(job)
        for secret in ("supersecretvalue123", "abcdefghijklmnop0123", "hunter2"):
            self.assertNotIn(secret, text)
        self.assertIn("<script>alert(1)</script> is down", text)
        self.assertEqual(job["steps"][0]["output"], [])

    def test_doctor_output_never_reaches_the_audit_log(self):
        job = self.wait_job(self.call(op="doctor")["result"]["job"])
        audit = self.cfg.audit_log.read_text()
        for fragment in ("Disk 40%", "script", "Memory pressure", "supersecret", "hunter2", "Containers"):
            self.assertNotIn(fragment, audit)
        records = [(l["op"], l["args"], l["result"]) for l in self.audit_lines()]
        self.assertIn(("doctor", {}, f"accepted job={job['id']}"), records)
        self.assertIn(("doctor", {}, f"succeeded job={job['id']} exit=2"), records)

    def test_doctor_second_run_is_refused_while_one_runs(self):
        (self.root / "app/slow-doctor").touch()
        first = self.call(op="doctor")
        self.assertTrue(first["ok"])
        second = self.call(op="doctor")
        self.assertEqual((second["ok"], second["error"]), (False, "busy"))
        self.assertEqual(self.wait_job(first["result"]["job"])["state"], "succeeded")
        self.assertEqual(self.calls(), ["doctor.sh --no-cloud"])
        again = self.call(op="doctor")  # the lock is released
        self.assertTrue(again["ok"])
        self.wait_job(again["result"]["job"])
        results = [l["result"] for l in self.audit_lines() if l["op"] == "doctor"]
        self.assertIn("busy", results)

    def test_doctor_does_not_take_the_apply_lock(self):
        fd = os.open(self.cfg.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            started = self.call(op="doctor")
            self.assertTrue(started["ok"])
            self.assertEqual(self.wait_job(started["result"]["job"])["state"], "succeeded")
        finally:
            os.close(fd)

    def test_doctor_failure_to_run(self):
        (self.root / "app/doctor.sh").unlink()
        job = self.wait_job(self.call(op="doctor")["result"]["job"])
        self.assertEqual((job["state"], job["message"]), ("failed", "Doctor could not run to the end."))
        self.assertIsNone(job["result"])
        again = self.call(op="doctor")
        self.assertTrue(again["ok"])
        self.wait_job(again["result"]["job"])

    def test_doctor_rejects_extra_fields(self):
        for request in ({"op": "doctor", "args": ["--cloud"]}, {"op": "doctor", "persona": "x"},
                        {"op": "deploy_status", "sha": "a" * 40}, {"op": "backup_status", "run": True}):
            with self.subTest(request=request):
                self.assertEqual(self.call(**request)["error"], "bad_request")
        self.assertEqual(self.calls(), [])

    def test_deploy_status_reads_only_unit_job_results(self):
        old, new = "a" * 40, "b" * 40
        lines = [
            {"UNIT": f"haven-deploy@{old}.service", "JOB_RESULT": "done", "JOB_TYPE": "start",
             "__REALTIME_TIMESTAMP": "1700000000000000"},
            {"UNIT": f"haven-deploy@{new}.service", "JOB_RESULT": "failed", "JOB_TYPE": "start",
             "__REALTIME_TIMESTAMP": "1700003600000000"},
            # Ignored: a log line, a bad unit name, a bad result, a stop job.
            {"UNIT": f"haven-deploy@{new}.service", "__REALTIME_TIMESTAMP": "1700009999000000"},
            {"UNIT": "haven-deploy@../../x.service", "JOB_RESULT": "done", "JOB_TYPE": "start",
             "__REALTIME_TIMESTAMP": "1700009999000000"},
            {"UNIT": f"haven-deploy@{old}.service", "JOB_RESULT": "<b>", "JOB_TYPE": "start",
             "__REALTIME_TIMESTAMP": "1700009999000000"},
            {"UNIT": f"haven-deploy@{old}.service", "JOB_RESULT": "done", "JOB_TYPE": "stop",
             "__REALTIME_TIMESTAMP": "1700009999000000"},
        ]
        (self.root / "journal.out").write_text("\n".join(json.dumps(l) for l in lines) + "\nnot json\n")
        response = self.call(op="deploy_status")
        self.assertEqual(response["result"], {"state": "failed", "commit": new, "time": "2023-11-14T23:13:20Z",
                                              "result": "failed"})
        self.assertEqual(self.calls(self.root / "journalctl.log"), [
            "--no-pager --output=json --output-fields=UNIT,JOB_RESULT,JOB_TYPE --lines=500 "
            "--unit=haven-deploy@*.service "])
        self.assertEqual(self.audit_lines()[-1]["result"], "ok")

    # backup_run and deploy_log (#429) -------------------------------------

    def use_fake_systemctl(self):
        path = self.root / "systemctl"
        path.write_text(FAKE_SYSTEMCTL_BACKUP)
        path.chmod(0o755)
        self.cfg.systemctl = [str(path)]
        return self.root / "systemctl.log"

    def test_backup_run_starts_only_the_fixed_capture_unit(self):
        log = self.use_fake_systemctl()
        response = self.call(op="backup_run")
        self.assertEqual(response, {"ok": True, "result": {"started": True}})
        starts = [line for line in self.calls(log) if " start " in line]
        self.assertEqual(starts, ["--system start --no-block haven-backup-capture.service "])
        audit = self.audit_lines()
        self.assertEqual([(l["op"], l["args"], l["result"]) for l in audit], [("backup_run", {}, "accepted")])

    def test_backup_run_refuses_any_field(self):
        log = self.use_fake_systemctl()
        for extra in ({"unit": "x.service"}, {"argv": ["a"]}, {"persona": "assistant"}, {"sha": SHA}):
            self.assertEqual(self.call(op="backup_run", **extra)["error"], "bad_request")
        self.assertEqual(self.calls(log), [])

    def test_backup_run_refuses_while_a_backup_runs(self):
        log = self.use_fake_systemctl()
        for unit in agent.BACKUP_UNITS:
            for state in ("active", "activating", "deactivating"):
                (self.root / f"{unit}.active").write_text(state)
                self.assertEqual(self.call(op="backup_run")["error"], "busy", (unit, state))
            (self.root / f"{unit}.active").unlink()
        self.assertEqual([l for l in self.calls(log) if " start " in l], [])
        self.assertEqual({l["result"] for l in self.audit_lines()}, {"busy"})
        # A failed or finished unit does not block a new run.
        (self.root / f"{agent.BACKUP_UNITS[0]}.active").write_text("failed")
        self.assertTrue(self.call(op="backup_run")["ok"])

    def test_backup_run_refuses_while_a_second_start_or_a_persona_change_holds_a_lock(self):
        log = self.use_fake_systemctl()
        for path in (self.cfg.backup_lock_path, self.cfg.lock_path):
            held = agent.try_lock(path)
            try:
                self.assertEqual(self.call(op="backup_run")["error"], "busy")
            finally:
                os.close(held)
        self.assertEqual([l for l in self.calls(log) if " start " in l], [])
        self.assertTrue(self.call(op="backup_run")["ok"])
        # The locks were released: a persona change can run straight after.
        os.close(agent.try_lock(self.cfg.lock_path))

    def test_backup_run_refuses_when_system_units_are_not_installed(self):
        log = self.use_fake_systemctl()
        (self.root / "not-installed").touch()
        response = self.call(op="backup_run")
        self.assertEqual(response["error"], "unavailable")
        self.assertEqual([l for l in self.calls(log) if " start " in l], [])
        # Missing systemctl fails closed too.
        (self.root / "not-installed").unlink()
        self.cfg.systemctl = [str(self.root / "no-such-systemctl")]
        self.assertEqual(self.call(op="backup_run")["error"], "unavailable")

    def test_backup_run_reports_a_start_failure_without_details(self):
        self.use_fake_systemctl()
        (self.root / "start.fail").touch()
        response = self.call(op="backup_run")
        self.assertEqual((response["ok"], response["error"]), (False, "failed"))

    def test_backup_run_fails_closed_without_an_audit_log(self):
        log = self.use_fake_systemctl()
        self.cfg.audit_log.parent.mkdir(exist_ok=True)
        self.cfg.audit_log.parent.chmod(0o500)
        try:
            response = self.call(op="backup_run")
        finally:
            self.cfg.audit_log.parent.chmod(0o700)
        self.assertFalse(response["ok"])
        self.assertEqual([l for l in self.calls(log) if " start " in l], [])

    def test_backup_run_environment_is_cleared(self):
        self.use_fake_systemctl()
        (self.root / "systemctl").write_text(FAKE_SYSTEMCTL_BACKUP + 'env > "$here/systemctl.env"\n')
        self.call(op="backup_run")
        env = dict(l.split("=", 1) for l in (self.root / "systemctl.env").read_text().splitlines() if "=" in l)
        self.assertEqual(set(env) - {"PWD", "SHLVL", "_", "OLDPWD"}, {"PATH", "LC_ALL"})

    def deploy_log_dir(self, sha=SHA, text=b"hello\n", mode=0o640):
        base = self.root / "logs"
        (base / "deploy").mkdir(parents=True, exist_ok=True)
        base.chmod(0o755)
        (base / "deploy").chmod(0o750)
        self.cfg.deploy_log_dir = base / "deploy"
        path = base / "deploy" / f"{sha}.log"
        if text is not None:
            path.write_bytes(text)
            path.chmod(mode)
        return path

    def test_deploy_log_returns_the_redacted_tail(self):
        self.deploy_log_dir(text=b"step one\nAPI_TOKEN=supersecretvalue123\nfetch https://bot:hunter2@git.example/r\n"
                                 b"-----BEGIN OPENSSH PRIVATE KEY-----\nAuthorization: Bearer abcdefghijklmnop\n"
                                 b"key fedcba9876543210fedcba9876543210fedc\n<b>markup</b>\n")
        response = self.call(op="deploy_log", sha=SHA)
        self.assertTrue(response["ok"], response)
        text = json.dumps(response)
        for secret in ("supersecretvalue123", "hunter2", "abcdefghijklmnop", "fedcba9876543210fedcba9876543210fedc",
                       "BEGIN OPENSSH PRIVATE KEY"):
            self.assertNotIn(secret, text)
        self.assertEqual(response["result"]["lines"][0], "step one")
        self.assertIn("<b>markup</b>", response["result"]["lines"])
        self.assertEqual(response["result"]["sha"], SHA)

    def test_deploy_log_audit_line_has_the_sha_and_never_the_output(self):
        self.deploy_log_dir(text=b"UNIQUE-LOG-MARKER\n")
        self.call(op="deploy_log", sha=SHA)
        record = self.audit_lines()[-1]
        self.assertEqual((record["op"], record["args"], record["result"]), ("deploy_log", {"sha": SHA}, "ok"))
        self.assertNotIn("UNIQUE-LOG-MARKER", self.cfg.audit_log.read_text())

    def test_deploy_log_is_bounded_by_lines_and_bytes(self):
        self.deploy_log_dir(text=b"".join(b"line %d\n" % n for n in range(1000)))
        result = self.call(op="deploy_log", sha=SHA)["result"]
        self.assertEqual((len(result["lines"]), result["lines"][-1], result["truncated"]), (200, "line 999", True))
        self.deploy_log_dir(text=b"x" * 10 + b"\n" + b"y" * 200000 + b"\nlast\n")
        result = self.call(op="deploy_log", sha=SHA)["result"]
        self.assertLessEqual(sum(len(l) + 1 for l in result["lines"]), agent.MAX_OUTPUT_BYTES)
        self.assertEqual(result["lines"][-1], "last")
        self.assertTrue(result["truncated"])

    def test_deploy_log_refuses_bad_shas_without_touching_the_filesystem(self):
        path = self.deploy_log_dir()
        for sha in ("", "abc", SHA[:-1], SHA + "0", SHA.upper(), "../../etc/passwd", SHA[:-3] + "/..", f"{SHA}.log",
                    "g" * 40, 5, None, [SHA], {"sha": SHA}, " " + SHA):
            self.assertEqual(self.call(op="deploy_log", sha=sha)["error"], "invalid_field", sha)
        self.assertEqual(self.call(op="deploy_log")["error"], "bad_request")
        self.assertEqual(self.call(op="deploy_log", sha=SHA, path="x")["error"], "bad_request")
        self.assertEqual(self.call(op="deploy_log", sha="a" * 40)["error"], "not_found")
        self.assertEqual(path.read_text(), "hello\n")

    def test_deploy_log_refuses_symlinks_and_non_regular_files(self):
        path = self.deploy_log_dir(text=None)
        secret = self.root / "outside.txt"
        secret.write_text("OUTSIDE-SECRET\n")
        path.symlink_to(secret)
        response = self.call(op="deploy_log", sha=SHA)
        self.assertEqual(response["error"], "unsafe")
        self.assertNotIn("OUTSIDE-SECRET", json.dumps(response))
        path.unlink()
        path.mkdir()
        self.assertEqual(self.call(op="deploy_log", sha=SHA)["error"], "unsafe")
        path.rmdir()
        os.mkfifo(path)
        self.assertEqual(self.call(op="deploy_log", sha=SHA)["error"], "unsafe")

    def test_deploy_log_refuses_hard_links_and_unsafe_modes(self):
        path = self.deploy_log_dir()
        os.link(path, self.root / "logs/deploy/other.log")
        self.assertEqual(self.call(op="deploy_log", sha=SHA)["error"], "unsafe")
        (self.root / "logs/deploy/other.log").unlink()
        path.chmod(0o666)
        self.assertEqual(self.call(op="deploy_log", sha=SHA)["error"], "unsafe")
        path.chmod(0o640)
        self.assertTrue(self.call(op="deploy_log", sha=SHA)["ok"])

    def test_deploy_log_refuses_a_linked_or_writable_directory(self):
        path = self.deploy_log_dir()
        directory = self.root / "logs/deploy"
        directory.chmod(0o770)
        self.assertEqual(self.call(op="deploy_log", sha=SHA)["error"], "unsafe")
        directory.chmod(0o750)
        moved = self.root / "logs/real-deploy"
        directory.rename(moved)
        directory.symlink_to(moved)
        self.assertEqual(self.call(op="deploy_log", sha=SHA)["error"], "unsafe")
        directory.unlink()
        moved.rename(directory)
        self.assertTrue(self.call(op="deploy_log", sha=SHA)["ok"])

    def test_deploy_log_refuses_files_not_owned_by_the_owner(self):
        self.deploy_log_dir()
        # Called directly: changing owner_uid on the running agent would also make its audit log unsafe.
        self.assertEqual(len(agent.deploy_log(self.cfg, SHA)["lines"]), 1)
        self.cfg.owner_uid = os.getuid() + 1
        with self.assertRaises(agent.Refused) as refused:
            agent.deploy_log(self.cfg, SHA)
        self.assertEqual(refused.exception.args[0], "unsafe")

    def test_deploy_log_is_unavailable_without_a_directory(self):
        self.cfg.deploy_log_dir = None
        self.assertEqual(self.call(op="deploy_log", sha=SHA)["error"], "unavailable")

    def test_new_operations_refuse_other_callers(self):
        self.cfg.allowed_uids = {os.getuid() + 1}
        self.assertEqual(self.call(op="backup_run")["error"], "forbidden")
        self.assertEqual(self.call(op="deploy_log", sha=SHA)["error"], "forbidden")

    def test_resolver_returns_absolute_paths_for_the_deploy_log_directory(self):
        values = agent._resolve(Path(__file__).resolve().parents[2], ("HAVEN_DATA_DIR", "HAVEN_LOG_DIR"))
        self.assertTrue(all(v.startswith("/") for v in values))

    def test_deploy_status_unknown_when_nothing_is_recorded(self):
        self.assertEqual(self.call(op="deploy_status")["result"]["state"], "unknown")

    def test_backup_status_from_the_backup_log(self):
        now = time.time()
        stamp = lambda ago: time.strftime(agent.UTCNOW, time.gmtime(now - ago * 3600))
        log = self.cfg.backup_log
        self.assertEqual(self.call(op="backup_status")["result"]["state"], "unknown")
        log.write_text(f"EVENT ts={stamp(60)} event=backup_failed reason=x\n"
                       f"EVENT ts={stamp(50)} event=backup_success snapshot=abc\n"
                       f"EVENT ts={stamp(5)} event=backup_failed reason=y\n"
                       f"EVENT ts={stamp(5)} event=backup_failed reason=y\n"
                       f"EVENT ts={stamp(4)} event=backup_incomplete missing=z\n"
                       "EVENT ts=<b>x</b> event=backup_success\n")
        result = self.call(op="backup_status")["result"]
        self.assertEqual((result["state"], result["age_hours"], result["last_event"]), ("warn", 50, "backup_incomplete"))
        self.assertEqual((result["failures_since_success"], result["incomplete_since_success"]), (1, 1))
        self.assertEqual(result["last_success"], stamp(50))
        log.write_text(f"EVENT ts={stamp(2)} event=backup_success\n")
        self.assertEqual(self.call(op="backup_status")["result"]["state"], "ok")
        log.write_text(f"EVENT ts={stamp(300)} event=backup_success\n")
        self.assertEqual(self.call(op="backup_status")["result"]["state"], "fail")
        log.write_text(f"EVENT ts={stamp(1)} event=backup_failed secret=hunter2\n")
        text = json.dumps(self.call(op="backup_status"))
        self.assertNotIn("hunter2", text)
        self.assertEqual(json.loads(text)["result"]["state"], "warn")

    def test_audit_entry_per_call(self):
        self.call(op="catalog")
        self.call(op="status", persona="Bad!")
        self.call(op="nope")
        self.call(op="reapply_routes", persona="ghost")
        audit = self.audit_lines()
        self.assertEqual([l["op"] for l in audit], ["catalog", "invalid", "unknown", "reapply_routes"])
        self.assertEqual([l["result"] for l in audit], ["ok", "invalid_field", "unknown_op", "not_found"])
        self.assertTrue(all(l["interface"] == "web" and l["peer_uid"] == os.getuid() for l in audit))
        self.assertNotIn("Bad!", self.cfg.audit_log.read_text())
        self.assertEqual(stat.S_IMODE(self.cfg.audit_log.stat().st_mode), 0o600)

    def test_unwritable_audit_fails_closed(self):
        self.declare("assistant", "PERSONA_ID=assistant\nPERSONA_APPS=hermes\n")
        self.cfg.audit_log.parent.chmod(0o500)
        try:
            response = self.call(op="set_internet", persona="assistant", internet=False)
        finally:
            self.cfg.audit_log.parent.chmod(0o700)
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        self.assertFalse(response["ok"])
        self.assertEqual(self.calls(), [])
        # The lock is released after the refusal.
        self.assertTrue(self.call(op="reapply_routes")["ok"])

    def test_cli_lists_existing_persona(self):
        self.cfg.cli_uid = os.getuid()      # haven-admin runs as root
        self.declare("assistant", "PERSONA_ID=assistant\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n")
        result = subprocess.run(
            [sys.executable, "-IB", str(HERE / "haven-admin"), "--socket", str(self.cfg.socket_path), "list"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        personas = json.loads(result.stdout)["result"]["personas"]
        self.assertEqual([(p["persona"], p["apps"]) for p in personas], [("assistant", ["hermes"])])
        self.assertEqual(self.audit_lines()[-1]["op"], "list")


    # persona encryption (#490) -------------------------------------------

    def encryption(self, ready=True, marker=False):
        """Fake tools for the console's Encryption operations; a ready, unmarked host by default."""
        root = self.root
        for name, text in (("findmnt", FAKE_FINDMNT), ("dumpe2fs", FAKE_DUMPE2FS), ("systemctl", FAKE_OK),
                           ("crypto-check", FAKE_OK)):
            (root / name).write_text(text)
            (root / name).chmod(0o755)
        (root / "findmnt.out").write_text("/dev/mmcblk0p2 ext4\n")
        (root / "dumpe2fs.out").write_text("dumpe2fs 1.47\nFilesystem features:      has_journal ext_attr encrypt extent\n")
        (self.scripts / "persona-keys.py").write_text(FAKE_KEYS)
        (self.scripts / "persona-encrypt.sh").write_text(FAKE_ENCRYPT)
        (self.scripts / "persona-encrypt.sh").chmod(0o755)
        if ready:
            (self.scripts / "device-ok").touch()
        self.cfg.findmnt, self.cfg.dumpe2fs = [str(root / "findmnt")], [str(root / "dumpe2fs")]
        self.cfg.systemctl, self.cfg.crypto_check = [str(root / "systemctl")], [str(root / "crypto-check")]
        etc = root / "etc-haven"
        etc.mkdir(mode=0o755)
        self.cfg.marker = etc / "persona-encryption"
        self.cfg.install = ["install"]
        if marker:
            self.cfg.marker.touch(mode=0o644)
            self.cfg.marker.chmod(0o644)

    def enc_persona(self, name="test", state="unencrypted", leftover=False, data=True):
        self.declare(name, f"PERSONA_ID={name}\nPERSONA_APPS=hermes\n")
        if data:
            (self.root / f"data/{name}_data").mkdir(exist_ok=True)
        if leftover:
            (self.root / f"data/{name}_data.plaintext").mkdir(exist_ok=True)
        if state != "unencrypted":
            (self.scripts / f"keys-{name}").write_text(state)

    def test_encryption_status_reports_fixed_words_only(self):
        self.encryption()
        self.enc_persona("alpha", "encrypted", leftover=True)
        self.enc_persona("beta", "unencrypted")
        self.enc_persona("gamma", "locked")
        self.enc_persona("delta", "inconsistent")
        self.enc_persona("eps", data=False)
        response = self.call(op="encryption_status", client="192.0.2.9")
        self.assertTrue(response["ok"], response)
        result = response["result"]
        self.assertEqual(result["host"], {"cryptography": True, "boot_units": True, "filesystem": True,
                                          "device_key": True, "marker": "absent"})
        self.assertTrue(result["ready"])
        self.assertEqual({p["persona"]: (p["state"], p["plaintext"]) for p in result["personas"]},
                         {"alpha": ("encrypted", True), "beta": ("unencrypted", False), "gamma": ("locked", False),
                          "delta": ("inconsistent", False), "eps": ("none", False)})
        self.assertEqual(set(result), {"ready", "host", "personas"})
        text = json.dumps(result)
        for forbidden in (str(self.root), "/dev/", "mmcblk", "has_journal", "supersecret"):
            self.assertNotIn(forbidden, text)
        self.assertEqual(self.calls(), [])  # the read runs no persona script
        line = self.audit_lines()[-1]
        self.assertEqual((line["op"], line["result"], line["args"], line["client"]),
                         ("encryption_status", "ok", {}, "192.0.2.9"))

    def test_encryption_status_each_readiness_item(self):
        self.encryption()
        root = self.root

        def host():
            result = self.call(op="encryption_status")["result"]
            return result["ready"], result["host"]

        self.assertEqual(host()[0], True)
        (root / "crypto-check.fail").touch()
        ready, items = host()
        self.assertEqual((ready, items["cryptography"]), (False, False))
        (root / "crypto-check.fail").unlink()
        (root / "systemctl.fail").touch()
        ready, items = host()
        self.assertEqual((ready, items["boot_units"]), (False, False))
        (root / "systemctl.fail").unlink()
        (root / "dumpe2fs.out").write_text("Filesystem features:      has_journal extent\n")
        ready, items = host()
        self.assertEqual((ready, items["filesystem"]), (False, False))
        (root / "dumpe2fs.out").write_text("Filesystem features:      has_journal encrypted_thing extent\n")
        self.assertEqual(host()[1]["filesystem"], False)  # a whole word only
        (root / "dumpe2fs.out").write_text("Filesystem features:      has_journal encrypt\n")
        (root / "findmnt.out").write_text("/dev/sda1 xfs\n")
        self.assertEqual(host()[1]["filesystem"], False)
        (root / "findmnt.out").write_text("tmpfs tmpfs\n")
        self.assertEqual(host()[1]["filesystem"], False)
        (root / "findmnt.out").write_text("/dev/sda1 ext4\n")
        self.assertEqual(host()[1]["filesystem"], True)
        (self.scripts / "device-ok").unlink()
        ready, items = host()
        self.assertEqual((ready, items["device_key"]), (False, False))

    def test_encryption_marker_states(self):
        self.encryption(marker=True)
        marker = self.cfg.marker
        self.assertEqual(self.call(op="encryption_status")["result"]["host"]["marker"], "present")
        marker.chmod(0o666)
        self.assertEqual(self.call(op="encryption_status")["result"]["host"]["marker"], "invalid")
        marker.unlink(missing_ok=True)
        marker.symlink_to(self.root / "elsewhere")
        self.assertEqual(self.call(op="encryption_status")["result"]["host"]["marker"], "invalid")
        marker.unlink(missing_ok=True)
        self.assertEqual(self.call(op="encryption_status")["result"]["host"]["marker"], "absent")

    def test_encryption_ops_refuse_bad_requests_and_run_nothing(self):
        self.encryption()
        self.enc_persona("test")
        self.enc_persona("done", "encrypted", leftover=True)
        cases = [
            ({"op": "encryption_status", "persona": "test"}, "bad_request"),
            ({"op": "enable_persona_encryption"}, "bad_request"),
            ({"op": "enable_persona_encryption", "phrase": "encrypt new personas", "persona": "test"}, "bad_request"),
            ({"op": "enable_persona_encryption", "phrase": "Encrypt new personas"}, "invalid_field"),
            ({"op": "enable_persona_encryption", "phrase": "encrypt new personas "}, "invalid_field"),
            ({"op": "enable_persona_encryption", "phrase": ""}, "invalid_field"),
            ({"op": "enable_persona_encryption", "phrase": 1}, "invalid_field"),
        ]
        for op in ("encrypt_persona", "remove_persona_plaintext"):
            cases += [
                ({"op": op, "persona": "test"}, "bad_request"),
                ({"op": op, "confirm": "test"}, "bad_request"),
                ({"op": op, "persona": "test", "confirm": "other"}, "invalid_field"),
                ({"op": op, "persona": "test", "confirm": "Test"}, "invalid_field"),
                ({"op": op, "persona": "test", "confirm": "test "}, "invalid_field"),
                ({"op": op, "persona": "test", "confirm": ""}, "invalid_field"),
                ({"op": op, "persona": "test", "confirm": "test", "extra": 1}, "bad_request"),
                ({"op": op, "persona": "test", "confirm": "test", "apps": ["hermes"]}, "bad_request"),
                ({"op": op, "persona": "test", "confirm": "test", "argv": ["x"]}, "bad_request"),
                ({"op": op, "persona": "Bad", "confirm": "Bad"}, "invalid_field"),
                ({"op": op, "persona": "../test", "confirm": "../test"}, "invalid_field"),
                ({"op": op, "persona": "test\n", "confirm": "test\n"}, "invalid_field"),
                ({"op": op, "persona": 7, "confirm": 7}, "invalid_field"),
            ]
            for reserved in ("canvas", "hermes", "backup", "deploy", "ollama", "webui"):
                cases.append(({"op": op, "persona": reserved, "confirm": reserved}, "invalid_field"))
        for request, code in cases:
            with self.subTest(request=request):
                response = self.call(**request)
                self.assertEqual((response["ok"], response["error"]), (False, code))
        self.assertEqual(self.calls(), [])
        self.assertFalse(self.cfg.marker.exists())
        self.assertEqual(list((self.root / "data").glob("*_data.plaintext")), [self.root / "data/done_data.plaintext"])

    def test_no_operation_for_tune2fs_otp_or_turning_encryption_off(self):
        self.encryption()
        for op in ("tune2fs", "enable_encrypt_feature", "program_otp", "otp_key", "disable_persona_encryption",
                   "disable_encryption", "remove_marker", "decrypt_persona", "rm", "exec"):
            with self.subTest(op=op):
                self.assertEqual(self.call(op=op)["error"], "unknown_op")
        writes = {op for op, (kind, _, _) in agent.OPERATIONS.items() if kind == "write" and "encrypt" in op}
        self.assertEqual(writes, {"enable_persona_encryption", "encrypt_persona"})
        for word in ("tune2fs", "otp", "rpi-otp"):
            self.assertFalse([op for op in agent.OPERATIONS if word in op])
        self.assertEqual(self.calls(), [])

    def test_encryption_writes_need_no_reauth_window_by_decision(self):
        # Owner decision on #492: no password re-entry for these operations.
        for op in ("enable_persona_encryption", "encrypt_persona", "remove_persona_plaintext", "encryption_status"):
            self.assertNotIn(op, agent.FRESH_OPS)

    def test_enable_creates_only_the_marker(self):
        self.encryption()
        self.enc_persona("test")
        response = self.call(op="enable_persona_encryption", phrase="encrypt new personas", client="192.0.2.9")
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual((job["state"], job["op"], job["persona"]), ("succeeded", "enable_persona_encryption", None))
        self.assertEqual([(s["name"], s["state"]) for s in job["steps"]], [("marker", "succeeded")])
        st = self.cfg.marker.stat()
        self.assertEqual((stat.S_IMODE(st.st_mode), st.st_size, st.st_uid), (0o644, 0, os.getuid()))
        self.assertEqual(list(self.cfg.marker.parent.iterdir()), [self.cfg.marker])
        self.assertEqual(self.calls(), [])  # no persona script ran
        audit = [l for l in self.audit_lines() if l["op"] == "enable_persona_encryption"]
        self.assertEqual([l["result"] for l in audit], [f"accepted job={job['id']}", f"succeeded job={job['id']}"])
        self.assertEqual((audit[0]["args"], audit[0]["interface"], audit[0]["client"]),
                         ({"phrase": "encrypt new personas"}, "web", "192.0.2.9"))
        # Turned on already: a second request is refused and changes nothing.
        again = self.call(op="enable_persona_encryption", phrase="encrypt new personas")
        self.assertEqual((again["ok"], again["error"]), (False, "conflict"))

    def test_enable_refused_unless_every_readiness_item_passes(self):
        self.encryption()
        root = self.root
        breakers = {
            "cryptography": lambda: (root / "crypto-check.fail").touch(),
            "boot units": lambda: (root / "systemctl.fail").touch(),
            "filesystem": lambda: (root / "dumpe2fs.out").write_text("Filesystem features: has_journal\n"),
            "device key": lambda: (self.scripts / "device-ok").unlink(),
        }
        for name, breaker in breakers.items():
            with self.subTest(item=name):
                for fix in (root / "crypto-check.fail", root / "systemctl.fail"):
                    fix.unlink(missing_ok=True)
                (root / "dumpe2fs.out").write_text("Filesystem features: encrypt\n")
                (self.scripts / "device-ok").touch()
                breaker()
                response = self.call(op="enable_persona_encryption", phrase="encrypt new personas")
                self.assertEqual((response["ok"], response["error"]), (False, "conflict"))
                self.assertFalse(self.cfg.marker.exists())
        self.assertEqual(self.calls(), [])

    def test_enable_refused_for_an_unsafe_marker_or_directory(self):
        self.encryption(marker=True)
        self.cfg.marker.chmod(0o666)  # present but not a plain root-owned file
        self.assertEqual(self.call(op="enable_persona_encryption", phrase="encrypt new personas")["error"], "conflict")
        self.cfg.marker.unlink(missing_ok=True)
        self.cfg.marker.parent.chmod(0o777)
        self.assertEqual(self.call(op="enable_persona_encryption", phrase="encrypt new personas")["error"], "unsafe")
        self.assertFalse(self.cfg.marker.exists())

    def test_encrypt_runs_only_the_encrypt_script_with_the_persona_name(self):
        self.encryption(marker=True)
        self.enc_persona("test")
        response = self.call(op="encrypt_persona", persona="test", confirm="test", client="192.0.2.9")
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual((job["state"], job["op"], job["persona"]), ("succeeded", "encrypt_persona", "test"))
        self.assertEqual([(s["name"], s["state"]) for s in job["steps"]], [("encrypt", "succeeded")])
        self.assertEqual(self.calls(), ["persona-encrypt.sh test"])
        # The step lines come back masked, and the job page never needs more.
        self.assertIn("persona test: step line", job["steps"][0]["output"])
        self.assertNotIn("supersecretvalue123", json.dumps(job))
        # The script gets the apply lock as an inherited descriptor and no other HAVEN_ variable.
        info = (self.scripts / "encrypt.info").read_text().splitlines()
        self.assertRegex(info[0], r"^fd=\d+$")
        self.assertEqual(info[1], str(self.cfg.lock_path))
        self.assertEqual(info[2:], [f"HAVEN_APPLY_LOCK_FD={info[0][3:]}"])
        audit = [l for l in self.audit_lines() if l["op"] == "encrypt_persona"]
        self.assertEqual([l["result"] for l in audit], [f"accepted job={job['id']}", f"succeeded job={job['id']}"])
        self.assertEqual(audit[0]["args"], {"persona": "test", "confirm": "test"})
        self.assertNotIn("supersecretvalue123", json.dumps(audit))

    def test_encrypt_refusals_run_nothing(self):
        self.encryption(marker=True)
        for name, state in (("encd", "encrypted"), ("lockd", "locked"), ("bad", "inconsistent")):
            self.enc_persona(name, state)
        self.enc_persona("nodata", data=False)
        for name in ("encd", "lockd", "bad", "nodata"):
            with self.subTest(persona=name):
                response = self.call(op="encrypt_persona", persona=name, confirm=name)
                self.assertEqual((response["ok"], response["error"]), (False, "conflict"))
        self.assertEqual(self.call(op="encrypt_persona", persona="ghost", confirm="ghost")["error"], "not_found")
        self.enc_persona("test")
        self.cfg.marker.unlink()  # the host marker is missing
        self.assertEqual(self.call(op="encrypt_persona", persona="test", confirm="test")["error"], "conflict")
        self.cfg.marker.touch(mode=0o644)
        self.cfg.marker.chmod(0o666)  # present, but writable by others
        self.assertEqual(self.call(op="encrypt_persona", persona="test", confirm="test")["error"], "conflict")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.jobs_started(), 0)

    def jobs_started(self):
        return len([l for l in self.audit_lines() if str(l.get("result", "")).startswith("accepted")])

    def test_encrypt_failure_busy_and_lock(self):
        self.encryption(marker=True)
        self.enc_persona("test")
        (self.scripts / "fail-persona-encrypt.sh").touch()
        job = self.wait_job(self.call(op="encrypt_persona", persona="test", confirm="test")["result"]["job"])
        self.assertEqual((job["state"], job["steps"][0]["state"]), ("failed", "failed"))
        self.assertIn("boom", job["steps"][0]["output"])
        self.assertEqual([l["result"] for l in self.audit_lines() if l["op"] == "encrypt_persona"][-1],
                         f"failed job={job['id']}")
        (self.scripts / "fail-persona-encrypt.sh").unlink()
        # While one job runs the apply lock is held: a second write is busy.
        (self.scripts / "slow-persona-encrypt.sh").touch()
        first = self.call(op="encrypt_persona", persona="test", confirm="test")
        self.assertTrue(first["ok"], first)
        second = self.call(op="encrypt_persona", persona="test", confirm="test")
        self.assertEqual((second["ok"], second["error"]), (False, "busy"))
        self.assertEqual(self.call(op="enable_persona_encryption", phrase="encrypt new personas")["error"], "busy")
        self.wait_job(first["result"]["job"])
        # A lock held by someone else (deploy reconcile) refuses before anything runs.
        fd = os.open(self.cfg.lock_path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            (self.scripts / "calls.log").write_text("")
            self.assertEqual(self.call(op="encrypt_persona", persona="test", confirm="test")["error"], "busy")
        finally:
            os.close(fd)
        self.assertEqual(self.calls(), [])

    def test_remove_plaintext_runs_the_check_then_only_the_remove_command(self):
        self.encryption(marker=True)
        self.enc_persona("test", "encrypted", leftover=True)
        response = self.call(op="remove_persona_plaintext", persona="test", confirm="test", client="192.0.2.9")
        self.assertTrue(response["ok"], response)
        job = self.wait_job(response["result"]["job"])
        self.assertEqual((job["state"], job["op"], job["persona"]), ("succeeded", "remove_persona_plaintext", "test"))
        self.assertEqual([(s["name"], s["state"]) for s in job["steps"]], [("remove_plaintext", "succeeded")])
        self.assertEqual(self.calls(), ["provision-persona.sh test --check",
                                        "persona-encrypt.sh test --remove-plaintext"])
        info = (self.scripts / "encrypt.info").read_text().splitlines()
        self.assertEqual(info[1], str(self.cfg.lock_path))
        audit = [l for l in self.audit_lines() if l["op"] == "remove_persona_plaintext"]
        self.assertEqual([l["result"] for l in audit], [f"accepted job={job['id']}", f"succeeded job={job['id']}"])
        self.assertEqual(audit[0]["args"], {"persona": "test", "confirm": "test"})

    def test_remove_plaintext_refusals_run_no_delete(self):
        self.encryption(marker=True)
        self.enc_persona("plain", "unencrypted", leftover=True)
        self.enc_persona("lockd", "locked", leftover=True)
        self.enc_persona("bad", "inconsistent", leftover=True)
        self.enc_persona("nodata", leftover=True, data=False)
        self.enc_persona("nocopy", "encrypted", leftover=False)
        for name in ("plain", "lockd", "bad", "nodata"):
            with self.subTest(persona=name):
                response = self.call(op="remove_persona_plaintext", persona=name, confirm=name)
                self.assertEqual((response["ok"], response["error"]), (False, "conflict"))
        self.assertEqual(self.call(op="remove_persona_plaintext", persona="nocopy", confirm="nocopy")["error"], "not_found")
        self.assertEqual(self.call(op="remove_persona_plaintext", persona="ghost", confirm="ghost")["error"], "not_found")
        # An encrypted persona that fails its provisioning check keeps its leftover.
        self.enc_persona("test", "encrypted", leftover=True)
        (self.scripts / "fail-provision-persona.sh").touch()
        response = self.call(op="remove_persona_plaintext", persona="test", confirm="test")
        self.assertEqual((response["ok"], response["error"]), (False, "conflict"))
        self.assertNotIn("persona-encrypt.sh test --remove-plaintext", self.calls())
        self.assertFalse([c for c in self.calls() if c.startswith("persona-encrypt.sh")])
        self.assertEqual(self.jobs_started(), 0)
        self.assertTrue((self.root / "data/test_data.plaintext").exists())

    def test_remove_plaintext_works_without_the_marker(self):
        # The delete needs the encrypted state and a passing check, not the host marker.
        self.encryption(marker=False)
        self.enc_persona("test", "encrypted", leftover=True)
        response = self.call(op="remove_persona_plaintext", persona="test", confirm="test")
        self.assertTrue(response["ok"], response)
        self.assertEqual(self.wait_job(response["result"]["job"])["state"], "succeeded")

    def test_encryption_job_timeout_is_long_but_bounded(self):
        self.assertTrue(agent.STEP_TIMEOUT < agent.ENCRYPT_TIMEOUT <= 24 * 3600)


    # secret manager (ADR-0014, #571) -----------------------------------------

    CANARY = "sk-or-v1-PASTEDCANARY0123456789abcdef"

    def secret_tool(self, management=True, **listing):
        path = self.scripts / "haven-secrets.py"
        path.write_text(FAKE_TOOL)
        self.cfg.secrets_dir.mkdir(exist_ok=True)
        if management:
            (self.cfg.secrets_dir / "openrouter-management.secret").write_text("x")
        if listing:
            (self.scripts / "list.json").write_text(json.dumps(listing))

    def tool_calls(self):
        log = self.scripts / "tool.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_secret_requests_are_validated_and_never_carry_a_value_out(self):
        self.secret_tool()
        bad = [
            {"op": "secret_set", "secret": "openrouter-management"},
            {"op": "secret_set", "value": self.CANARY},
            {"op": "secret_set", "secret": "other", "value": self.CANARY},
            {"op": "secret_set", "secret": "openrouter-management", "value": "sk-or-short"},
            {"op": "secret_set", "secret": "openrouter-management", "value": "ghp_" + "a1" * 20},
            {"op": "secret_set", "secret": "openrouter-management", "value": self.CANARY + "\n; rm"},
            {"op": "secret_set", "secret": "openrouter-management", "value": 7},
            {"op": "secret_set", "secret": "openrouter-management", "value": self.CANARY, "path": "/etc"},
            {"op": "secret_rotate", "persona": "x"}, {"op": "secret_rotate", "persona": "x", "mode": "delete"},
            {"op": "secret_rotate", "persona": "x", "mode": "rotate", "take_over": "yes"},
            {"op": "secret_rotate", "persona": "hermes", "mode": "rotate"},
            {"op": "secret_rotate", "persona": "x", "mode": "rotate", "value": self.CANARY},
            {"op": "secret_rotate", "persona": "x", "mode": "rotate", "target": "files"},
            {"op": "secret_rotate", "persona": "x", "mode": "rotate", "target": ["canvas"]},
            {"op": "secret_policy_set", "persona": "x", "target": "canvas"},
            {"op": "secret_policy_set", "persona": "x"},
            {"op": "secret_policy_set", "persona": "x", "interval_days": 6}, {"op": "secret_policy_set", "persona": "x", "interval_days": 366},
            {"op": "secret_policy_set", "persona": "x", "hour": 24}, {"op": "secret_policy_set", "persona": "x", "hour": -1},
            {"op": "secret_policy_set", "persona": "x", "limit": 0}, {"op": "secret_policy_set", "persona": "x", "limit": 501},
            {"op": "secret_policy_set", "persona": "x", "limit": True}, {"op": "secret_policy_set", "persona": "x", "limit": "5"},
            {"op": "secret_policy_set", "persona": "x", "auto": "off"}, {"op": "secret_policy_set", "persona": "x", "provider": "cf"},
            {"op": "key_reminder_set"}, {"op": "key_reminder_set", "name": "Bad"}, {"op": "key_reminder_set", "name": "k", "use": "u"},
            {"op": "key_reminder_set", "name": "k", "date": "2027-02-01"},
            {"op": "key_reminder_set", "name": "k", "use": "u", "date": "2027-02-30"},
            {"op": "key_reminder_set", "name": "k", "use": "u", "date": "tomorrow"},
            {"op": "key_reminder_set", "name": "k", "use": self.CANARY, "date": "2027-02-01"},
            {"op": "key_reminder_set", "name": "k", "use": "token github_pat_11ABCDEFG0123456789_abcdefghij", "date": "2027-02-01"},
            {"op": "key_reminder_set", "name": "k", "use": "abc123DEF456ghi789JKL012mno", "date": "2027-02-01"},
            {"op": "key_reminder_set", "name": self.CANARY.lower(), "use": "u", "date": "2027-02-01"},
            {"op": "key_reminder_set", "name": "k", "use": "semi;colon", "date": "2027-02-01"},
            {"op": "secrets_list", "persona": "x"},
            # #622: one fixed word names the key, and nothing can widen or force a rotation.
            {"op": "cloudflare_rotate"}, {"op": "cloudflare_rotate", "key": "management"}, {"op": "cloudflare_rotate", "key": ["dns"]},
            {"op": "cloudflare_rotate", "key": "cloudflare-dns"}, {"op": "cloudflare_rotate", "key": "dns --take-over"},
            *({"op": "cloudflare_rotate", "key": "r2", field: value} for field, value in (
                ("take_over", True), ("bucket", "b"), ("zone", "z"), ("account", "a"), ("permission", "p"), ("persona", "x"))),
            {"op": "key_reminder_done"}, {"op": "key_reminder_done", "name": "Bad"}, {"op": "key_reminder_done", "name": "--every"},
            {"op": "key_reminder_done", "name": "k", "date": "2027-02-01"},
        ]
        for request in bad:
            with self.subTest(request=request):
                response = self.call(**request)
                self.assertFalse(response["ok"], response)
                self.assertIn(response["error"], ("bad_request", "invalid_field"))
                self.assertNotIn("CANARY", json.dumps(response))
        self.assertEqual(self.tool_calls(), [])
        # An accepted paste: the value reaches the tool on standard input only.
        response = self.call(op="secret_set", secret="openrouter-management", value=self.CANARY, client="192.0.2.10")
        self.assertEqual(response, {"ok": True, "result": {"stored": True}})
        (call,) = self.tool_calls()
        self.assertEqual((call["argv"], call["stdin"]), (["set-management", "openrouter"], self.CANARY + "\n"))
        self.assertFalse([name for name in call["env"] if "OPENROUTER" in name or "SECRET" in name or "VALUE" in name])
        self.assertFalse(any(self.CANARY in value for value in call["argv"] + call["env"]))
        # RunPod (#572): the fixed set-runpod command, and each form takes only its own provider's shape.
        runpod = "rpa_PASTEDCANARY0123456789ABCDEFGHIJKL"
        for secret, value in (("runpod-api", self.CANARY), ("openrouter-management", runpod)):
            self.assertEqual(self.call(op="secret_set", secret=secret, value=value)["error"], "invalid_field")
        response = self.call(op="secret_set", secret="runpod-api", value=runpod)
        self.assertEqual(response, {"ok": True, "result": {"stored": True}})
        call = self.tool_calls()[-1]
        self.assertEqual((call["argv"], call["stdin"]), (["set-runpod"], runpod + "\n"))
        self.assertFalse(any(runpod in value for value in call["argv"] + call["env"]))
        self.assertNotIn("CANARY", (self.cfg.audit_log).read_text())
        # GitHub (#572): the fixed set-github command; classic tokens never reach the tool.
        token = "github_pat_PASTEDCANARY_" + "a1" * 20
        ok = {"op": "github_token_set", "persona": "alpha", "preset": "read", "repos": ["o/r"], "value": token}
        for change in ({"value": "ghp_" + "a1" * 20}, {"preset": "admin"}, {"repos": []}, {"repos": ["o/r;x"]},
                       {"repos": ["--fd"]}, {"persona": "../x"}):
            self.assertFalse(self.call(**dict(ok, **change))["ok"], change)
        self.assertEqual(self.call(**ok), {"ok": True, "result": {"stored": True}})
        call = self.tool_calls()[-1]
        self.assertEqual((call["argv"], call["stdin"]),
                         (["set-github", "alpha", "--preset", "read", "--repo", "o/r"], token + "\n"))
        self.assertFalse(any(token in value for value in call["argv"] + call["env"]))
        self.assertNotIn("CANARY", (self.cfg.audit_log).read_text())
        # A refused paste is reported without the value or the tool's own words.
        (self.scripts / "rc-set-management").write_text("2")
        response = self.call(op="secret_set", secret="openrouter-management", value=self.CANARY)
        self.assertEqual((response["ok"], response["error"]), (False, "failed"))
        self.assertNotIn("CANARY", json.dumps(response))
        audit = (self.cfg.audit_log).read_text()
        self.assertNotIn("CANARY", audit)
        self.assertNotIn("PASTED", audit)
        lines = [json.loads(line) for line in audit.splitlines() if "secret_set" in line and "runpod" not in line]
        self.assertEqual([(l["args"], l["result"]) for l in lines],
                         [({"secret": "openrouter-management"}, "accepted"), ({"secret": "openrouter-management"}, "ok"),
                          ({"secret": "openrouter-management"}, "accepted"), ({"secret": "openrouter-management"}, "failed")])
        # Nothing the agent holds mentions it: not a job, not the job table.
        self.assertNotIn("CANARY", json.dumps(self.call(op="secrets_list")))

    def test_looked_up_expiry_refreshes_before_listing_and_orders_with_manual_dates(self):
        """#592: refresh-expiry --stale runs first; never, failed and dated management rows come out right."""
        now = int(time.time())
        management = {"kind": "management", "persona": None, "state": "stored", "stored": now, "value": "LEAKME-extra-field"}
        manual = {"name": "manual-key", "use": "Manual", "date": time.strftime("%Y-%m-%d", time.gmtime(now + 20 * 86400)), "set": now}
        self.secret_tool(secrets=[dict(management, expiry="never")], reminders=[manual])
        agent.read_secrets(self.cfg, now=now)
        self.call(op="secrets_list")
        self.assertEqual([c["argv"] for c in self.tool_calls()], [["list", "--json"], ["refresh-expiry", "--stale"], ["list", "--json"]])
        by_name = lambda: {r["name"]: r for r in agent.read_secrets(self.cfg, now=now)["keys_to_renew"]}
        row = by_name()["openrouter-management"]
        self.assertEqual((row["state"], row["days"], row["date"], row["note"]), ("ok", None, None, "never expires"))
        self.assertEqual([r["name"] for r in agent.read_secrets(self.cfg, now=now)["keys_to_renew"]], ["manual-key", "openrouter-management"])
        day = time.strftime("%Y-%m-%d", time.gmtime(now + 40 * 86400))
        reminder = {"name": "openrouter-management", "use": "OpenRouter management key", "date": day, "set": now,
                    "source": "provider", "refreshed": now}
        self.secret_tool(secrets=[dict(management, expiry="failed")], reminders=[reminder, manual])
        row = by_name()["openrouter-management"]
        self.assertEqual((row["state"], row["days"], row["date"], row["note"]), ("ok", 40, day, "date lookup failed"))
        self.secret_tool(secrets=[dict(management, expiry="never")], reminders=[reminder])
        self.assertEqual(by_name()["openrouter-management"]["note"], None)
        # The lookup is skipped when no management key is stored, and a failing refresh never blocks the list.
        self.secret_tool(management=False, secrets=[], reminders=[])
        (self.cfg.secrets_dir / "openrouter-management.secret").unlink()
        (self.scripts / "tool.log").unlink()
        self.call(op="secrets_list")
        self.assertEqual([c["argv"] for c in self.tool_calls()], [["list", "--json"]])
        self.secret_tool(secrets=[management], reminders=[])
        (self.scripts / "rc-refresh-expiry").write_text("2")
        self.assertTrue(self.call(op="secrets_list")["ok"])
        self.assertNotIn("LEAKME", json.dumps(agent.read_secrets(self.cfg, now=now)))

    def test_secret_policy_and_reminder_run_fixed_tool_commands(self):
        self.secret_tool()
        response = self.call(op="secret_policy_set", persona="alpha", interval_days=30, hour=4, limit=25, auto=False)
        self.assertEqual(response, {"ok": True, "result": {"done": True}})
        self.call(op="secret_policy_set", persona="alpha", auto=True)
        self.call(op="key_reminder_set", name="tailscale-key", use="Tailscale auth key (Pi)", date="2027-02-01")
        self.call(op="key_reminder_set", name="tailscale-key")
        self.assertEqual([c["argv"] for c in self.tool_calls()], [
            ["policy", "alpha", "--interval-days", "30", "--hour", "4", "--limit", "25", "--auto", "off"],
            ["policy", "alpha", "--auto", "on"],
            ["reminder-set", "tailscale-key", "Tailscale auth key (Pi)", "2027-02-01"],
            ["reminder-remove", "tailscale-key"]])
        (self.scripts / "rc-policy").write_text("75")
        self.assertEqual(self.call(op="secret_policy_set", persona="alpha", hour=1)["error"], "busy")
        (self.scripts / "rc-policy").write_text("1")
        self.assertEqual(self.call(op="secret_policy_set", persona="alpha", hour=1)["error"], "failed")
        self.assertEqual([l["result"] for l in self.audit_lines() if l["op"] == "key_reminder_set"], ["accepted", "ok", "accepted", "ok"])

    def test_secrets_list_shows_every_renew_state_from_fixture_dates_and_no_value(self):
        day = 86400
        now = 1798000000   # 2026-12-23
        today = time.strftime("%Y-%m-%d", time.gmtime(now))

        def at(days):
            return time.strftime("%Y-%m-%d", time.gmtime(now + days * day))

        persona = {"kind": "persona", "persona": "alpha", "state": "active", "limit": 10, "rotated": now - day,
                   "next": now + 89 * day, "interval_days": 90, "hour": 3, "auto": True, "result": "ok",
                   "pending": False, "value": "LEAKME-extra-field", "ident": "LEAKME-ident"}
        listing = {
            "secrets": [{"kind": "management", "persona": None, "state": "stored", "stored": now, "value": "LEAKME-extra-field"},
                        persona,
                        dict(persona, persona="beta", result="failed: the app did not come back"),
                        dict(persona, persona="gamma", next=now - 3 * day),
                        dict(persona, persona="epsilon", next=now - day),  # waiting for its quiet hour (#572)
                        dict(persona, persona="delta", auto=False, next=None)],
            "reminders": [{"name": "openrouter-management", "use": "Management", "date": at(40), "set": now, "source": "owner"},
                          {"name": "expired-key", "use": "Old", "date": at(-1), "set": now},
                          {"name": "seven-days", "use": "Soon", "date": at(7), "set": now},
                          {"name": "thirty-days", "use": "Later", "date": at(30), "set": now},
                          {"name": "thirty-one", "use": "Fine", "date": at(31), "set": now},
                          {"name": "stale-key", "use": "From provider", "date": at(90), "set": now - 4 * day, "source": "provider"},
                          {"name": "fresh-key", "use": "From provider", "date": at(90), "set": now, "source": "provider"},
                          {"name": "bad-date", "use": "x", "date": "2027-02-30", "set": now},
                          {"name": "key-like", "use": "sk-or-v1-0123456789abcdef0123", "date": at(5), "set": now}]}
        self.secret_tool(**listing)
        result = agent.read_secrets(self.cfg, now=now)
        states = {r["name"]: (r["state"], r["days"], r["stale"], r["reason"]) for r in result["keys_to_renew"]}
        self.assertEqual(states, {
            "expired-key": ("expired", -1, False, None), "seven-days": ("renew_now", 7, False, None),
            "thirty-days": ("renew_soon", 30, False, None), "thirty-one": ("ok", 31, False, None),
            "openrouter-management": ("ok", 40, False, None), "stale-key": ("ok", 90, True, None),
            "fresh-key": ("ok", 90, False, None),
            "openrouter-persona-beta": ("renew_now", None, False, "rotation failed"),
            "openrouter-persona-gamma": ("renew_now", None, False, "rotation overdue")})
        order = [r["name"] for r in result["keys_to_renew"]]
        self.assertEqual(order[:3], ["openrouter-persona-beta", "openrouter-persona-gamma", "expired-key"])
        self.assertEqual(order[3:6], ["seven-days", "thirty-days", "thirty-one"])
        # No date is shown as a warning state, never OK, and sorts last.
        (self.scripts / "list.json").write_text(
            '{"secrets": [{"kind": "management", "persona": null, "state": "stored"}], "reminders": []}')
        nodate = agent.read_secrets(self.cfg, now=now)["keys_to_renew"]
        self.assertEqual([(r["name"], r["state"], r["days"]) for r in nodate], [("openrouter-management", "no_date", None)])
        self.assertEqual(agent.renew_state(today, now), ("renew_now", 0))
        # Only fixed fields come back: the tool's extra fields, and any value, are dropped.
        self.assertNotIn("LEAKME", json.dumps(result))
        self.assertEqual(sorted(result["secrets"][1]), sorted(["name", "kind", "provider", "persona", "use", "state", "limit",
                                                               "rotated", "next", "interval_days", "hour", "auto", "result", "pending", "expiry"]))
        # Over the socket: a Hermes persona with no managed key is offered "Manage this key".
        (self.scripts / "list.json").write_text(json.dumps({"secrets": [persona], "reminders": []}))
        self.declare("alpha", "PERSONA_ID=alpha\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n")
        self.declare("omega", "PERSONA_ID=omega\nPERSONA_APPS=hermes,files\nPERSONA_INTERNET=true\n")
        self.declare("plain", "PERSONA_ID=plain\nPERSONA_APPS=files\nPERSONA_INTERNET=true\n")
        response = self.call(op="secrets_list")
        self.assertEqual(response["result"]["unmanaged"], ["omega"])
        # An unreadable or malformed tool answer is refused, not guessed at.
        for text in ("not json", "[]", '{"secrets": 1, "reminders": []}'):
            (self.scripts / "list.json").write_text(text)
            self.assertEqual(self.call(op="secrets_list")["error"], "failed")
        (self.scripts / "rc-list").write_text("2")
        self.assertEqual(self.call(op="secrets_list")["error"], "failed")

    def key(self, name="openrouter-management", **more):
        row = {"name": name, "credential": "OpenRouter management key", "provider": "OpenRouter",
               "used": "Creates each persona's key", "handling": "pasted", "link": "https://openrouter.ai/settings/keys",
               "persona": None, "required": True, "health": "works", "checked": 1798000000, "unreachable": False,
               "date": None, "reminder": None, "disabled": False}
        row.update(more)
        return row

    def test_the_key_list_is_rebuilt_strictly_and_a_rejected_key_leads(self):
        now = 1798000000
        rows = [self.key(value="LEAKME", error="LEAKME"),
                self.key("runpod-api", health="rejected", checked=now - 4 * 86400, link="https://console.runpod.io/user/settings"),
                self.key("cloudflare-dns", health="rejected", handling="rotated"),
                self.key("cloudflare-r2", checked=now - 4 * 86400),
                self.key("openrouter-persona-alpha", persona="alpha", health=None, checked=None),
                self.key("tailscale-auth-key", handling="reminder", health="cannot be checked", checked=None,
                         date="2027-03-01", reminder="pod-key")]
        reminders = [{"name": "pod-key", "use": "Pod", "date": "2026-12-01", "set": now}]
        self.secret_tool(secrets=[{"name": "cloudflare-dns", "kind": "cloudflare-dns", "state": "active"},
                                  {"name": "runpod-api", "kind": "pasted"}], reminders=reminders, keys=rows)
        result = agent.read_secrets(self.cfg, now=now)
        self.assertNotIn("LEAKME", json.dumps(result))
        self.assertEqual([(r["name"], r["health"], r["stale"]) for r in result["keys"]][:4], [
            ("openrouter-management", "works", False), ("runpod-api", "rejected", True),
            ("cloudflare-dns", "rejected", False), ("cloudflare-r2", "works", True)])
        renew = [(r["name"], r["reason"]) for r in result["keys_to_renew"]]
        rejected = "rejected by the provider"
        self.assertEqual(renew[:2], [("cloudflare-dns", rejected), ("runpod-api", rejected)])
        self.assertEqual(sorted(name for name, _ in renew), ["cloudflare-dns", "pod-key", "runpod-api"])  # one row each
        self.assertEqual(result["secrets"][0]["problem"], rejected)
        # A tool without the list, or with one odd row, gives no list at all, and the rest still works.
        good = self.key()
        bad = [self.key(health="fine"), self.key(health="works", checked=None), self.key(checked=True),
               self.key(name="unknown-key"), self.key("openrouter-persona-alpha", persona="beta"), self.key(persona="alpha"),
               self.key(handling="magic"), self.key(link="https://evil.example/x"), self.key(link=None),
               self.key(used="x" * 81), self.key(used="<b>"), self.key(credential="sk-or-v1-0123456789abcdef0123"),
               self.key(required="yes"), self.key(unreachable=None), self.key(date="2027-02-30"),
               self.key(reminder="Not A Name"), self.key(handling="reminder"), self.key(health=["works"]), "row", None]
        for row in bad:
            with self.subTest(row=row):
                self.secret_tool(secrets=[], reminders=reminders, keys=[good, row])
                result = agent.read_secrets(self.cfg, now=now)
                self.assertIsNone(result["keys"])
                self.assertEqual([r["name"] for r in result["keys_to_renew"]], ["pod-key"])
        for listing in ({}, {"keys": []}, {"keys": {}}, {"keys": [good, good]}):
            self.secret_tool(secrets=[], reminders=[], **listing)
            self.assertIsNone(agent.read_secrets(self.cfg, now=now)["keys"])

    def test_the_console_accepts_the_real_key_list_and_every_link_in_it(self):
        """#651: the agent and the web app take what the tool really builds, set up or not."""
        def load(path):
            path = Path(__file__).resolve().parents[2] / path
            found = importlib.util.spec_from_file_location(path.stem.replace("-", "_"), path)
            module = importlib.util.module_from_spec(found)
            found.loader.exec_module(module)
            return module

        hs, web = load("scripts/haven-secrets.py"), load("admin/web/haven_admin_web.py")
        self.assertEqual(agent.KEY_NAMES, {key[0] for key in hs.KEYS})
        links = {key[5] for key in hs.KEYS} | {key[-1] for key in hs.PERSONA_KEYS}
        self.assertEqual(links - agent.KEY_LINKS, set())
        sent = agent.KEY_LINKS | set(agent.RENEW_LINKS.values()) | {agent.GITHUB_NEW_TOKEN}
        self.assertEqual(sent - web.RENEW_LINKS, set())
        records = {("secret", "openrouter-persona-alpha"): {"value": "k", "state": "active"},
                   ("secret", "github-persona-alpha"): {"value": "k", "expires": "2027-03-01"},
                   ("secret", "cloudflare-dns"): {"value": "k", "state": "disabled"},
                   ("reminder", "tailscale-auth-key"): {"use": "Tailscale", "date": "2027-03-01"}}
        manager = mock.Mock()
        manager.store.names = lambda kind: [n for k, n in records if k == kind]
        manager.store.get = lambda kind, name: records.get((kind, name))
        manager.store.key.return_value = b"k" * 32
        manager.host.personas.return_value = ["alpha", "research-assistant"]
        manager.host.apps.return_value = ["hermes", "canvas"]
        manager.host.stack_env.return_value.read_value.return_value = None
        now = 1798000000
        for result, unreachable in ((None, False), ("works", False), ("rejected", False), ("works", True),
                                    ("provider unreachable", True), ("cannot be checked", False)):
            for name in ("openrouter-persona-alpha", "github-persona-alpha"):
                records.pop(("health", name), None)
                if result:
                    records["health", name] = {"result": result, "tried": now, "unreachable": unreachable,
                                               "checked": now if result in ("works", "rejected") else None,
                                               "mac": hs.key_mac(manager.store, "k")}
            listed = json.loads(json.dumps(hs.key_rows(manager)))
            rows = agent.key_list(listed, now)
            self.assertEqual([row["name"] for row in rows or []], [row["name"] for row in listed])
            self.assertIsNotNone(web.key_list({"keys": rows}))

    def test_testing_all_keys_is_one_fixed_job_with_no_output(self):
        self.secret_tool()
        for extra in ({"name": "runpod-api"}, {"value": "x"}, {"url": "https://evil.example"}):
            self.assertFalse(self.call(op="secrets_test", **extra)["ok"])
        self.assertEqual(self.tool_calls(), [])
        tool = self.scripts / "haven-secrets.py"
        tool.write_text("import os, sys, time\nhere = os.path.dirname(os.path.abspath(__file__))\n"
                        "open(os.path.join(here, 'argv'), 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
                        "print('LEAKME provider said no', flush=True)\n"
                        "while os.path.exists(os.path.join(here, 'hold')):\n    time.sleep(0.02)\n")
        (self.scripts / "hold").touch()
        apply_lock = agent.try_lock(self.cfg.lock_path)      # a rotation or persona change is running
        try:
            first = self.call(op="secrets_test")
            self.assertTrue(first["ok"], first)
            self.assertEqual(self.call(op="secrets_test")["error"], "busy")
        finally:
            os.close(apply_lock)
            (self.scripts / "hold").unlink()
        job = self.wait_job(first["result"]["job"])
        self.assertEqual((job["state"], job["steps"]), ("succeeded", [{"name": "test_keys", "state": "succeeded", "output": []}]))
        self.assertEqual((self.scripts / "argv").read_text(), "test-keys\n")
        self.assertNotIn("LEAKME", json.dumps(job) + self.cfg.audit_log.read_text())
        # A test that fails or runs out of time says so, and another one can start.
        for body, limit in (("import sys\nsys.exit(1)\n", 30), ("import time\ntime.sleep(30)\n", 0.5)):
            tool.write_text(body)
            with mock.patch.object(agent, "KEY_TEST_TIMEOUT", limit):
                job = self.wait_job(self.call(op="secrets_test")["result"]["job"])
            self.assertEqual(job["state"], "failed")
            self.assertIn("did not finish", job["message"])
        os.close(agent.try_lock(self.cfg.keys_lock_path))

    def test_cloudflare_rows_show_every_state_and_only_fixed_fields(self):
        day, now = 86400, 1798000000
        row = {"state": "active", "rotated": now - day, "next": now + 89 * day, "auto": True, "result": "ok", "pending": False,
               "renewal": None, "value": "LEAKME", "ident": "LEAKME", "bucket": "LEAKME", "account": "LEAKME", "zone": "LEAKME"}
        dns, r2 = dict(row, name="cloudflare-dns", kind="cloudflare-dns"), dict(row, name="cloudflare-r2", kind="cloudflare-r2")
        lease = dict(row, name="cloudflare-management", kind="cloudflare-management", state="stored", rotated=None, next=None, result=None)
        expiry = {"name": "cloudflare-management", "use": "Cloudflare management token", "date": "2027-04-26", "set": now}

        def read(secrets, reminders=(), **more):
            self.secret_tool(secrets=secrets, reminders=list(reminders), **more)
            result = agent.read_secrets(self.cfg, now=now)
            self.assertNotIn("LEAKME", json.dumps(result))
            return {r["name"]: r for r in result["secrets"]}, result["keys_to_renew"]

        rows, renew = read([dns, r2, lease], [expiry], waiting=[])
        self.assertEqual({n: (r["state"], r["problem"], r["pending"], r["expires"]) for n, r in rows.items()}, {
            "cloudflare-dns": ("active", None, False, None), "cloudflare-r2": ("active", None, False, None),
            "cloudflare-management": ("stored", None, False, "2027-04-26")})
        self.assertEqual([(r["name"], r["state"]) for r in renew], [("cloudflare-management", "ok")])
        # Failed, overdue and a failed renewal lead Keys to renew, one row per key.
        soon = {"name": "soon", "use": "Soon", "date": "2026-12-20", "set": now}
        rows, renew = read([dict(dns, result="stopped: value changed outside Haven"), dict(r2, next=now - 3 * day),
                            dict(lease, renewal="failed")], [expiry, soon])
        self.assertEqual([(r["name"], r["reason"], r["date"]) for r in renew], [
            ("cloudflare-dns", "rotation failed", None), ("cloudflare-management", "renewal failed", "2027-04-26"),
            ("cloudflare-r2", "rotation overdue", None), ("soon", None, "2026-12-20")])
        self.assertIsNone(read([dict(r2, next=now - 3 * day, auto=False)])[0]["cloudflare-r2"]["problem"])
        # A rotation that waits, and a first one, which the tool names only in "waiting". An unknown name is dropped.
        rows, _ = read([dict(dns, pending=True)], waiting=["cloudflare-r2", "LEAKME", 7])
        self.assertEqual({n: (r["pending"], r["first"]) for n, r in rows.items()},
                         {"cloudflare-dns": (True, False), "cloudflare-r2": (True, True)})
        # Not set up, an older tool with no "waiting", and values of the wrong type.
        self.assertEqual(read([]), ({}, []))
        rows, _ = read([dict(dns, result=["LEAKME"], rotated="LEAKME", next="LEAKME", state="LEAKME")], waiting="LEAKME")
        self.assertEqual([rows["cloudflare-dns"][k] for k in ("result", "rotated", "next", "state")], [None, None, None, "stored"])

    def test_the_key_check_passes_fixed_fields_and_never_hides_a_finding(self):
        self.secret_tool()

        def check(**data):
            (self.scripts / "check.json").write_text(json.dumps(data))
            answer = self.call(op="secrets_check")
            self.assertNotIn("LEAKME", json.dumps(answer))
            return answer

        good = {"code": "shared", "name": "TAVILY_API_KEY", "personas": ["alpha", "beta"]}
        answer = check(personas=2, keys=5, findings=[dict(good, value="LEAKME"), {"code": "unreadable", "name": "STACK_ENV", "personas": []}])
        self.assertEqual(answer["result"], {"personas": 2, "keys": 5, "findings": [
            good, {"code": "unreadable", "name": "STACK_ENV", "personas": []}]})
        self.assertEqual(self.tool_calls()[-1]["argv"], ["check"])
        for odd in (dict(good, code="LEAKME"), dict(good, name="LEAKME sk-or"), dict(good, personas=["../LEAKME"]), dict(good, personas="LEAKME"), "LEAKME"):
            self.assertEqual(check(personas=2, keys=5, findings=[good, odd])["error"], "failed", odd)
        self.assertEqual(check(personas=2, keys=5)["error"], "failed")
        self.assertEqual(check(personas="LEAKME", keys=5, findings=[])["error"], "failed")
        (self.scripts / "rc-check").write_text("4")
        self.assertEqual(check(personas=2, keys=5, findings=[])["error"], "failed")

    def everything(self):
        self.declare("alpha", "PERSONA_ID=alpha\nPERSONA_APPS=hermes,canvas\nPERSONA_INTERNET=true\n")
        self.declare("beta", "PERSONA_ID=beta\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n")
        row = {"state": "active", "result": "ok", "pending": False, "auto": True}
        names = [("openrouter-persona-alpha", "persona", "alpha"), ("openrouter-persona-beta", "persona", "beta"),
                 ("openrouter-persona-gone", "persona", "gone"), ("openrouter-canvas-alpha", "canvas", "alpha"),
                 ("cloudflare-dns", "cloudflare-dns", None), ("cloudflare-r2", "cloudflare-r2", None),
                 ("cloudflare-management", "cloudflare-management", None), ("runpod-api", "pasted", None),
                 ("github-persona-alpha", "github", "alpha"), ("openrouter-management", "management", None)]
        rows = [dict(row, name=n, kind=k, persona=p) for n, k, p in names]
        rows.append(dict(row, name="openrouter-persona-old", kind="persona", persona="old", state="disabled"))
        self.secret_tool(secrets=rows, reminders=[])
        for name, _, _ in names:
            (self.cfg.secrets_dir / f"{name}.secret").write_text("x")
        return self.use_fake_systemctl()

    def test_rotate_all_runs_every_key_goes_on_after_a_failure_and_starts_the_backup(self):
        log = self.everything()
        for request in ({}, {"rotate_phrase": "Rotate everything"}, {"rotate_phrase": True}, {"rotate_phrase": "rotate everything", "take_over": True},
                        {"rotate_phrase": "rotate everything", "key": "dns"}):
            self.assertFalse(self.call(op="rotate_all_keys", **request)["ok"], request)
        self.assertEqual(self.tool_calls(), [])
        (self.scripts / "rc-rotate-dns").write_text("4")
        job = self.wait_job(self.call(op="rotate_all_keys", rotate_phrase="rotate everything", client="192.0.2.9")["result"]["job"])
        calls = [c for c in self.tool_calls() if c["argv"][0] != "list"]
        self.assertEqual([c["argv"] for c in calls], [["rotate", "alpha", "--app", "canvas"], ["rotate", "alpha"], ["rotate", "beta"],
                                                      ["rotate-dns"], ["rotate-r2"]])
        self.assertEqual({c["lock"] for c in calls}, {str(self.cfg.lock_path)})
        # The archived persona's key is left out. One that should rotate but cannot start is listed, not hidden.
        self.assertEqual([(r["key"], r["state"]) for r in job["results"]], [
            ("openrouter-canvas-alpha", "succeeded"), ("openrouter-persona-alpha", "succeeded"), ("openrouter-persona-beta", "succeeded"),
            ("cloudflare-dns", "failed"), ("cloudflare-r2", "succeeded"), ("openrouter-persona-gone", "skipped")])
        self.assertEqual((job["state"], job["backup_started"]), ("failed", True))
        self.assertIn("may still be the old ones", job["message"])
        self.assertIn("start --no-block haven-backup-capture.service", log.read_text())
        lines = self.audit_lines()
        self.assertEqual(sum(l["op"] == "rotate_all_keys" and str(l["result"]).startswith("accepted") for l in lines), 5)
        self.assertEqual([l["client"] for l in lines if l["op"] == "backup_run"], ["192.0.2.9"])

    def test_rotate_all_says_when_the_backup_did_not_start_and_refuses_without_keys(self):
        self.everything()
        (self.root / "start.fail").write_text("")
        job = self.wait_job(self.call(op="rotate_all_keys", rotate_phrase="rotate everything")["result"]["job"])
        self.assertIs(job["backup_started"], False)
        (self.scripts / "rc-rotate-r2").write_text("75")       # not rotated: no backup is started for it
        before = self.audit_lines()
        job = self.wait_job(self.call(op="rotate_all_keys", rotate_phrase="rotate everything")["result"]["job"])
        self.assertNotIn("backup_started", job)
        self.assertNotIn("backup_run", [l["op"] for l in self.audit_lines()[len(before):]])
        lock = agent.try_lock(self.cfg.lock_path)
        try:
            self.assertEqual(self.call(op="rotate_all_keys", rotate_phrase="rotate everything")["error"], "busy")
        finally:
            os.close(lock)
        self.secret_tool(secrets=[], reminders=[])
        self.assertEqual(self.call(op="rotate_all_keys", rotate_phrase="rotate everything")["error"], "conflict")

    def test_cloudflare_rotate_runs_one_fixed_command_and_a_check_can_be_marked_done(self):
        self.secret_tool()
        for key in ("dns", "r2"):
            self.assertEqual(self.call(op="cloudflare_rotate", key=key)["error"], "conflict")      # first rotation: on the host
            (self.cfg.secrets_dir / f"cloudflare-{key}.secret").write_text("x")
            job = self.wait_job(self.call(op="cloudflare_rotate", key=key, client="192.0.2.9")["result"]["job"])
            self.assertEqual((job["state"], [s["name"] for s in job["steps"]]), ("succeeded", [f"cloudflare_{key}"]))
            call = self.tool_calls()[-1]
            self.assertEqual((call["argv"], call["stdin"], call["lock"]), ([f"rotate-{key}"], "", str(self.cfg.lock_path)))
        self.assertEqual({json.dumps(l["args"]) for l in self.audit_lines() if l["op"] == "cloudflare_rotate"},
                         {'{"key": "dns"}', '{"key": "r2"}'})
        # A backup job is running (75), or the tool refuses: the job fails and says so. Nothing is retried.
        (self.scripts / "rc-rotate-r2").write_text("75")
        self.assertEqual(self.wait_job(self.call(op="cloudflare_rotate", key="r2")["result"]["job"])["state"], "failed")
        before = len(self.tool_calls())
        (self.cfg.secrets_dir / "cloudflare-r2.pending").write_text("x")
        self.assertEqual(self.call(op="cloudflare_rotate", key="r2")["error"], "conflict")
        lock = agent.try_lock(self.cfg.lock_path)
        try:
            self.assertEqual(self.call(op="cloudflare_rotate", key="dns")["error"], "busy")
        finally:
            os.close(lock)
        self.assertEqual(len(self.tool_calls()), before)
        # Checked: only the name goes to the tool, which refuses a reminder that does not repeat.
        self.assertTrue(self.call(op="key_reminder_done", name="backup-password")["ok"])
        self.assertEqual(self.tool_calls()[-1]["argv"], ["reminder-done", "backup-password"])
        (self.scripts / "rc-reminder-done").write_text("2")
        self.assertEqual(self.call(op="key_reminder_done", name="once")["error"], "failed")
        reminders = [{"name": n, "use": "u", "date": "2027-03-27", "set": 1798000000, "every": every, "source": source}
                     for n, every, source in (("a", 90, "owner"), ("b", None, "owner"), ("c", "90", "owner"), ("d", 90, "provider"))]
        self.secret_tool(secrets=[], reminders=reminders)
        self.assertEqual([r["name"] for r in agent.read_secrets(self.cfg)["keys_to_renew"] if r["repeat"]], ["a"])

    def test_secret_rotate_is_one_job_that_hands_the_tool_the_apply_lock(self):
        self.secret_tool()
        self.declare("alpha", "PERSONA_ID=alpha\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\n", mode=0o600)
        self.declare("nohermes", "PERSONA_ID=nohermes\nPERSONA_APPS=files\nPERSONA_INTERNET=true\n")
        refused = [({"persona": "alpha", "mode": "rotate"}, "conflict"), ({"persona": "missing", "mode": "create"}, "not_found"),
                   ({"persona": "nohermes", "mode": "create"}, "conflict")]
        for request, code in refused:
            response = self.call(op="secret_rotate", **request)
            self.assertEqual(response.get("error"), code, (request, response))
        (self.cfg.secrets_dir / "openrouter-persona-alpha.secret").write_text("x")
        self.assertEqual(self.call(op="secret_rotate", persona="alpha", mode="create")["error"], "conflict")
        self.assertEqual(self.tool_calls(), [])
        job = self.wait_job(self.call(op="secret_rotate", persona="alpha", mode="rotate", client="192.0.2.9")["result"]["job"])
        self.assertEqual((job["state"], job["persona"], [s["name"] for s in job["steps"]]), ("succeeded", "alpha", ["rotate"]))
        (call,) = self.tool_calls()
        self.assertEqual(call["argv"], ["rotate", "alpha"])
        self.assertEqual(call["lock"], str(self.cfg.lock_path))
        # Manage this key: a new managed key that replaces the hand-entered one.
        (self.cfg.secrets_dir / "openrouter-persona-alpha.secret").unlink()
        job = self.wait_job(self.call(op="secret_rotate", persona="alpha", mode="create", take_over=True)["result"]["job"])
        self.assertEqual(self.tool_calls()[-1]["argv"], ["create", "alpha", "--take-over"])
        # A tool failure fails the job and the job page carries only the redacted output.
        (self.scripts / "rc-create").write_text("3")
        job = self.wait_job(self.call(op="secret_rotate", persona="alpha", mode="create")["result"]["job"])
        self.assertEqual(job["state"], "failed")
        # The job holds no value, and a held lock is refused before anything runs.
        self.assertNotIn("CANARY", json.dumps(job))
        lock = agent.try_lock(self.cfg.lock_path)
        try:
            before = len(self.tool_calls())
            self.assertEqual(self.call(op="secret_rotate", persona="alpha", mode="create")["error"], "busy")
            self.assertEqual(len(self.tool_calls()), before)
        finally:
            os.close(lock)
        # Without a stored management key nothing is planned.
        (self.cfg.secrets_dir / "openrouter-management.secret").unlink()
        self.assertEqual(self.call(op="secret_rotate", persona="alpha", mode="create")["error"], "conflict")

    def test_persona_lifecycle_runs_key_steps_that_never_block_the_change(self):
        self.secret_tool()
        tool = lambda: [c["argv"] for c in self.tool_calls()]   # noqa: E731
        # Create with Hermes and the Internet: a key is made last. Without Hermes or the Internet it is not.
        job = self.wait_job(self.call(op="create_persona", persona="newone", apps=["hermes", "files"], internet=True)["result"]["job"])
        self.assertEqual(([s["name"] for s in job["steps"]], job["state"], job["message"]),
                         (["provision", "reconcile", "routes", "key_create"], "succeeded", "Completed."))
        self.assertEqual(tool(), [["create", "newone"]])
        for apps, internet in ((["files"], True), (["hermes"], False), (["hermes"], "lan")):
            name = "no" + "".join(c for c in str(internet).lower() if c.isalpha()) + str(len(apps)) + apps[0][:2]
            job = self.wait_job(self.call(op="create_persona", persona=name, apps=apps, internet=internet)["result"]["job"])
            self.assertNotIn("key_create", [s["name"] for s in job["steps"]])
        self.assertEqual(len(tool()), 1)
        # A provider failure is reported on the step, and the persona is still created.
        (self.scripts / "rc-create").write_text("2")
        job = self.wait_job(self.call(op="create_persona", persona="failkey", apps=["hermes"], internet=True)["result"]["job"])
        self.assertEqual((job["state"], [s["state"] for s in job["steps"]]), ("succeeded", ["succeeded"] * 3 + ["failed"]))
        self.assertIn("a key step failed", job["message"])
        self.assertTrue((self.decl / "failkey.env").exists())
        (self.scripts / "rc-create").unlink()
        # Archive disables the key, restore enables it, a persona delete removes it. Only managed keys.
        for persona in ("newone", "failkey"):
            (self.cfg.secrets_dir / f"openrouter-persona-{persona}.secret").write_text("x")
        self.declare("plainone", "PERSONA_ID=plainone\nPERSONA_APPS=\nPERSONA_INTERNET=false\n", mode=0o600)
        self.declare("newone", "PERSONA_ID=newone\nPERSONA_APPS=\nPERSONA_INTERNET=false\n", mode=0o600)
        mark = len(tool())
        self.wait_job(self.call(op="archive_persona", persona="plainone", confirm="plainone")["result"]["job"])
        self.assertEqual(tool()[mark:], [])
        job = self.wait_job(self.call(op="archive_persona", persona="newone", confirm="newone")["result"]["job"])
        self.assertEqual(([s["name"] for s in job["steps"]], tool()[mark:]), (["archive", "key_disable"], [["disable", "newone"]]))
        (self.decl / "newone.env").unlink()
        (self.scripts / "list.out").write_text("")
        self.make_archive("newone-20261219T120000Z")
        job = self.wait_job(self.call(op="restore_persona", archive="newone-20261219T120000Z")["result"]["job"])
        self.assertEqual((job["state"], tool()[mark + 1:]), ("succeeded", [["enable", "newone"]]))
        self.declare("failkey", "PERSONA_ID=failkey\nPERSONA_APPS=\nPERSONA_INTERNET=false\n", mode=0o600)
        (self.scripts / "rc-delete").write_text("2")
        job = self.wait_job(self.call(op="delete_persona", persona="failkey", confirm="failkey")["result"]["job"])
        self.assertEqual((job["state"], [s["name"] for s in job["steps"]]), ("succeeded", ["delete", "key_delete"]))
        self.assertIn("a key step failed", job["message"])
        self.assertEqual(tool()[-1], ["delete", "failkey"])
        # Deleting an archive removes the key only for the last archive of a persona that is gone.
        self.make_archive("gone-20261219T120000Z")
        self.make_archive("gone-20261220T120000Z")
        (self.cfg.secrets_dir / "openrouter-persona-gone.secret").write_text("x")
        before = len(tool())
        self.wait_job(self.call(op="delete_persona", archive="gone-20261219T120000Z", confirm_archive="gone-20261219T120000Z")["result"]["job"])
        self.assertEqual(len(tool()), before)
        (self.root / "data/persona-archive/gone-20261219T120000Z").rmdir()   # the fake script removes nothing
        self.wait_job(self.call(op="delete_persona", archive="gone-20261220T120000Z", confirm_archive="gone-20261220T120000Z")["result"]["job"])
        self.assertEqual(tool()[before:], [["delete", "gone"]])
        # Without a stored management key none of these plans gains a key step.
        (self.cfg.secrets_dir / "openrouter-management.secret").unlink()
        job = self.wait_job(self.call(op="create_persona", persona="nomgmt", apps=["hermes"], internet=True)["result"]["job"])
        self.assertNotIn("key_create", [s["name"] for s in job["steps"]])


    def test_the_canvas_key_is_listed_and_changed_apart_from_the_hermes_key(self):
        """#600: a persona with both apps has two keys; each request names the one it is for."""
        now = int(time.time())
        row = {"persona": "alpha", "state": "active", "limit": 10, "rotated": now, "next": now + 86400, "interval_days": 90,
               "hour": 3, "auto": True, "result": "ok", "pending": False, "value": "LEAKME", "connection": "LEAKME"}
        self.secret_tool(secrets=[dict(row, kind="persona"), dict(row, kind="canvas", result="failed: rotation did not finish"),
                                  dict(row, kind="canvas", persona="../x"), dict(row, kind="canvas", persona=None)], reminders=[])
        for name, apps in (("alpha", "hermes,canvas"), ("dev", "canvas"), ("herm", "hermes"), ("plain", "files")):
            self.declare(name, f"PERSONA_ID={name}\nPERSONA_APPS={apps}\nPERSONA_INTERNET=true\n", mode=0o600)
        result = self.call(op="secrets_list")["result"]
        self.assertEqual([(r["name"], r["use"]) for r in result["secrets"]], [
            ("openrouter-persona-alpha", "alpha: Hermes (OPENROUTER_API_KEY)"),
            ("openrouter-canvas-alpha", "alpha: Canvas (Haven OpenRouter connection)")])
        self.assertEqual((result["unmanaged"], result["unmanaged_canvas"]), (["herm"], ["dev"]))
        self.assertEqual([(r["name"], r["reason"]) for r in result["keys_to_renew"]], [("openrouter-canvas-alpha", "rotation failed")])
        self.assertNotIn("LEAKME", json.dumps(result))
        tool = lambda: [c["argv"] for c in self.tool_calls() if c["argv"][0] not in ("list", "refresh-expiry")]   # noqa: E731
        for persona, mode, code in (("herm", "create", "conflict"), ("dev", "rotate", "conflict")):
            self.assertEqual(self.call(op="secret_rotate", persona=persona, mode=mode, target="canvas")["error"], code)
        self.assertEqual(tool(), [])
        job = self.wait_job(self.call(op="secret_rotate", persona="dev", mode="create", target="canvas")["result"]["job"])
        self.assertEqual((job["state"], [s["name"] for s in job["steps"]]), ("succeeded", ["canvas_create"]))
        self.assertEqual(self.tool_calls()[-1]["lock"], str(self.cfg.lock_path))
        (self.cfg.secrets_dir / "openrouter-canvas-alpha.secret").write_text("x")
        # Hermes has no record here, so a request without a target is not the Canvas key's.
        self.assertEqual(self.call(op="secret_rotate", persona="alpha", mode="rotate")["error"], "conflict")
        self.wait_job(self.call(op="secret_rotate", persona="alpha", mode="rotate", target="canvas", take_over=True)["result"]["job"])
        self.call(op="secret_policy_set", persona="alpha", target="canvas", hour=5)
        self.assertEqual(tool(), [["create", "dev", "--app", "canvas"], ["rotate", "alpha", "--app", "canvas", "--take-over"],
                                  ["policy", "alpha", "--app", "canvas", "--hour", "5"]])

    def test_the_canvas_key_follows_the_persona_and_the_app(self):
        self.secret_tool()
        tool = lambda: [c["argv"] for c in self.tool_calls()]   # noqa: E731

        def steps(**request):
            mark = len(tool())
            job = self.wait_job(self.call(**request)["result"]["job"])
            self.assertEqual(job["state"], "succeeded", job)
            return tool()[mark:]
        flag = ["--app", "canvas"]
        self.assertEqual(steps(op="create_persona", persona="both", apps=["hermes", "canvas"], internet=True),
                         [["create", "both"], ["create", "both"] + flag])
        self.assertEqual(steps(op="create_persona", persona="dev", apps=["canvas", "files"], internet=True), [["create", "dev"] + flag])
        self.assertEqual(steps(op="create_persona", persona="offline", apps=["canvas"], internet=False), [])
        # Adding Canvas to a persona that never had a key makes none: the Secrets page offers it.
        self.assertEqual(steps(op="create_persona", persona="later", apps=["files"], internet=True), [])
        self.assertEqual(steps(op="set_apps", persona="later", apps=["files", "canvas"]), [])
        (self.cfg.secrets_dir / "openrouter-canvas-dev.secret").write_text("x")
        self.assertEqual(steps(op="set_apps", persona="dev", apps=["canvas"]), [])
        self.assertEqual(steps(op="set_apps", persona="dev", apps=["files"]), [["disable", "dev"] + flag])
        self.assertEqual(steps(op="set_apps", persona="dev", apps=["files", "canvas"]), [["enable", "dev"] + flag])
        self.assertEqual(steps(op="disable_persona", persona="dev"), [])
        self.assertEqual(steps(op="enable_persona", persona="dev", apps=["files"]), [["disable", "dev"] + flag])
        self.assertEqual(steps(op="archive_persona", persona="dev", confirm="dev"), [["disable", "dev"] + flag])
        (self.decl / "dev.env").unlink()
        self.make_archive("dev-20261219T120000Z")
        (self.scripts / "list.out").write_text("")
        self.assertEqual(steps(op="restore_persona", archive="dev-20261219T120000Z"), [["enable", "dev"] + flag])
        # A first key Canvas never confirmed has only a pending record; deleting the persona still deletes it.
        (self.cfg.secrets_dir / "openrouter-canvas-later.pending").write_text("x")
        self.assertEqual(steps(op="delete_persona", persona="later", confirm="later"), [["delete", "later"] + flag])
        (self.cfg.secrets_dir / "openrouter-persona-both.secret").write_text("x")
        (self.cfg.secrets_dir / "openrouter-canvas-both.secret").write_text("x")
        self.assertEqual(steps(op="delete_persona", persona="both", confirm="both"), [["delete", "both"], ["delete", "both"] + flag])

    # Matrix accounts for Hermes profiles (#632) ---------------------------

    def matrix_setup(self):
        for tool in ("persona-matrix", "matrix-admin"):
            (self.scripts / f"{tool}.py").write_text(FAKE_MATRIX)
        self.declare("alpha", f"PERSONA_ID=alpha\nPERSONA_APPS=hermes\nPERSONA_INTERNET=true\nPERSONA_OWNER={OWNER}\n")

    def matrix_answer(self, output, **answer):
        (self.scripts / f"{output}.out").write_text(json.dumps(dict({"ok": True}, **answer)))

    def matrix_calls(self):
        return [json.loads(line) for line in self.calls(self.scripts / "matrix.log")]

    def matrix_job(self, **request):
        response = self.call(**request)
        self.assertTrue(response["ok"], response)
        return self.wait_job(response["result"]["job"])

    def test_matrix_operations_refuse_bad_requests_and_run_nothing(self):
        self.matrix_setup()
        base = {"persona": "alpha", "profile": "default", "account": "alpha", "confirm_account": "alpha"}
        ops = {"matrix_profile_connect": ("persona", "profile", "account"),
               "matrix_profile_disconnect": ("persona", "profile"),
               "matrix_profile_remove": ("persona", "profile", "confirm_account"),
               "matrix_profile_code": ("persona", "profile")}
        bad = {"persona": ("Alpha", "../x", "hermes", "canvas", 7, "-a", "alpha\n"),
               "profile": ("", "../x", "a/b", "A", "-x", "_x", "a" * 65, "a\n", 1, None, ["default"]),
               "account": ("", "@a:b", "A", "1a", "a b", "-a", "--restart", "a" * 33, "a\n", 1, None),
               "confirm_account": ("", "--restart", "A", True)}
        for op, fields in ops.items():
            good = dict({name: base[name] for name in fields}, op=op)
            for field in fields:
                self.assertEqual(self.call(**{k: v for k, v in good.items() if k != field})["error"], "bad_request")
                for value in bad[field]:
                    with self.subTest(op=op, field=field, value=value):
                        self.assertEqual(self.call(**dict(good, **{field: value}))["error"], "invalid_field")
            for extra in ({"display_name": "x"}, {"confirm": "alpha"}, {"json_code": False}, {"code": "x"}):
                self.assertEqual(self.call(**dict(good, **extra))["error"], "bad_request")
            if op != "matrix_profile_code":
                for value in ("true", 1, None):
                    self.assertEqual(self.call(**dict(good, restart=value))["error"], "invalid_field")
            else:
                self.assertEqual(self.call(**dict(good, restart=True))["error"], "bad_request")
        for request in ({"op": "matrix_cleanups", "persona": "alpha"}, {"op": "matrix_profiles", "profile": "x"}):
            self.assertEqual(self.call(**request)["error"], "bad_request")
        self.assertEqual(self.call(op="matrix_profiles", persona="../x")["error"], "invalid_field")
        self.assertEqual(self.call(op="matrix_profiles", persona="gone")["error"], "not_found")
        self.assertEqual(self.matrix_calls(), [])
        # No declaration, or no Hermes, or a held lock: the tool is never started.
        self.declare("plain", "PERSONA_ID=plain\nPERSONA_APPS=files\n")
        connect = {"op": "matrix_profile_connect", "profile": "default", "account": "plain"}
        self.assertEqual(self.call(persona="nobody", **connect)["error"], "not_found")
        self.assertEqual(self.call(persona="plain", **connect)["error"], "conflict")
        lock = agent.try_lock(self.cfg.lock_path)
        try:
            self.assertEqual(self.call(persona="alpha", **connect)["error"], "busy")
        finally:
            os.close(lock)
        self.assertEqual(self.matrix_calls(), [])

    def test_matrix_writes_run_one_fixed_command_with_the_lock_and_rebuild_the_result(self):
        self.matrix_setup()
        self.matrix_answer("persona-matrix-add", name="alpha", user_id="@alpha:x.test", chat="syncing")
        self.matrix_answer("persona-matrix-disconnect", name="alpha", local="left")
        self.matrix_answer("persona-matrix-remove", name="alpha", state="done", other_rooms=1, local="removed",
                           network="failed")
        cases = [
            (dict(op="matrix_profile_connect", account="alpha", restart=True),
             ["add", "alpha", "default", "alpha", "--restart"], "matrix_connect", "Connected."),
            (dict(op="matrix_profile_connect", account="alpha", restart=False),
             ["add", "alpha", "default", "alpha"], "matrix_connect", "Connected."),
            (dict(op="matrix_profile_disconnect", restart=True),
             ["disconnect", "alpha", "default", "--restart"], "matrix_disconnect", "files were left"),
            (dict(op="matrix_profile_remove", confirm_account="alpha", restart=True),
             ["remove", "alpha", "default", "--confirm", "alpha", "--restart"], "matrix_remove", "did not make"),
        ]
        for request, argv, step, words in cases:
            job = self.matrix_job(persona="alpha", profile="default", client="192.0.2.9", **request)
            self.assertEqual((job["state"], job["persona"], [s["name"] for s in job["steps"]]), ("succeeded", "alpha", [step]))
            self.assertIn(words, job["message"])
            self.assertEqual(job["matrix"]["profile"], "default")
            self.assertEqual(job["steps"][0]["output"], [])      # the tool's own output is never shown
            self.assertNotIn("BUILD-OUTPUT-CANARY", json.dumps(job))
            call = self.matrix_calls()[-1]
            self.assertEqual((call["argv"], call["lock"]), (argv, str(self.cfg.lock_path)))
            self.assertEqual([n for n in call["env"] if n.startswith("HAVEN_")], ["HAVEN_APPLY_LOCK_FD"])
        self.assertNotIn("BUILD-OUTPUT-CANARY", self.cfg.audit_log.read_text())
        self.assertIn('"account":"alpha"', self.cfg.audit_log.read_text())
        # The lock is released after each job.
        os.close(agent.try_lock(self.cfg.lock_path))

    def test_matrix_failures_are_mapped_and_a_pending_removal_is_never_done(self):
        self.matrix_setup()
        remove = dict(op="matrix_profile_remove", persona="alpha", profile="default", confirm_account="alpha", restart=True)
        self.matrix_answer("persona-matrix-remove", name="alpha", state="pending", error="not_answering",
                           local="removed", network="pending")
        job = self.matrix_job(**remove)
        self.assertEqual((job["state"], job["steps"][0]["state"]), ("unfinished", "unfinished"))
        self.assertIn("Not finished", job["message"])
        self.assertNotIn("Removed:", job["message"])
        self.assertTrue([l["result"] for l in self.audit_lines() if l["op"] == "matrix_profile_remove"][-1].startswith("unfinished job="))
        connect = dict(op="matrix_profile_connect", persona="alpha", profile="default", account="alpha", restart=True)
        for code, words in (("restart_needed", "Confirm the restart"), ("name_taken", "already used"),
                            ("<script>secret-canary", "The Matrix command failed.")):
            self.matrix_answer("persona-matrix-add", ok=False, error=code)
            job = self.matrix_job(**connect)
            self.assertEqual(job["state"], "failed", code)
            self.assertIn(words, job["message"])
            self.assertEqual(job["matrix"]["error"], code if code in agent.MATRIX_ERRORS else "failed")
            self.assertNotIn("canary", json.dumps(job))
        for output in ("", "not json", "[1]", '{"ok": "yes"}', "{" * 5000):
            (self.scripts / "persona-matrix-add.out").write_text(output)
            job = self.matrix_job(**connect)
            self.assertEqual((job["state"], job["matrix"]["error"]), ("failed", "failed"), output[:20])
        (self.scripts / "matrix-slow").write_text("")
        with mock.patch.object(agent, "MATRIX_JOB_TIMEOUT", 0.3):
            job = self.matrix_job(**connect)
        self.assertEqual((job["state"], job["matrix"]["error"]), ("failed", "timeout"))
        self.assertIn("Run it again", job["message"])

    def test_matrix_connect_says_what_happened_to_the_model_key(self):
        def message(**answer):
            return agent.matrix_report("matrix_profile_connect", 0, json.dumps(dict({"ok": True, "chat": "syncing"}, **answer)).encode())
        for word, text in agent.MATRIX_MODEL_DONE.items():
            self.assertEqual(message(model=word), ("succeeded", "Connected." + text, {}))
            self.assertTrue(message(model=word, chat="down")[1].endswith("at the Matrix page." + text))
        self.assertIn("monthly limit", agent.MATRIX_MODEL_DONE["shared"])
        for hostile in (None, "sk-or-canary", ["shared"], {"shared": 1}, 1):
            self.assertEqual(message(model=hostile), ("succeeded", "Connected.", {}))

    def test_matrix_profiles_rebuilds_rows_and_one_bad_persona_hides_nothing(self):
        self.matrix_setup()
        for name in ("beta", "gamma", "delta"):
            self.declare(name, f"PERSONA_ID={name}\nPERSONA_APPS=hermes\n")
        self.declare("plain", "PERSONA_ID=plain\nPERSONA_APPS=files\n")
        self.declare("broken", "nonsense\n")
        row = {"profile": "default", "account": None, "state": "none", "chat": None, "pinned": False, "suggested": "alpha",
               "model": "none"}
        hostile = [dict(row, profile=p) for p in ('<script>x</script>', "../x", "A", "x" * 65, 5, None)]
        self.matrix_answer("persona-matrix-list-alpha", truncated=False, token="canary", profiles=[
            dict(row, extra="canary"), row, "junk", *hostile,
            dict(row, profile="work", account="alpha-work", state="connected", chat="<b>", pinned="yes", suggested="B A D",
                 model="sk-or-canary"),
            dict(row, profile="bad-state", state="canary"), dict(row, profile="bad-account", account="X", state="connected"),
            dict(row, profile="none-with-account", account="a")])
        self.matrix_answer("persona-matrix-list-beta", ok=False, error="persona_locked")
        (self.scripts / "persona-matrix-list-gamma.out").write_text("Traceback canary")
        self.matrix_answer("persona-matrix-list-delta", profiles=[dict(row, profile=f"p{i}", suggested=None)
                                                                for i in range(80)])
        response = self.call(op="matrix_profiles")
        self.assertTrue(response["ok"], response)
        self.assertNotIn("canary", json.dumps(response))
        found = {p["persona"]: p for p in response["result"]["personas"]}
        self.assertEqual(sorted(found), ["alpha", "beta", "broken", "delta", "gamma"])  # "plain" holds no account
        self.assertEqual(found["alpha"]["profiles"], [row, {"profile": "work", "account": "alpha-work", "state": "connected",
                                                            "chat": None, "pinned": False, "suggested": None,
                                                            "model": "unknown"}])
        self.assertEqual([found[n]["state"] for n in ("alpha", "beta", "gamma", "broken")],
                         ["ok", "locked", "unavailable", "unavailable"])
        self.assertEqual((len(found["delta"]["profiles"]), found["delta"]["truncated"]), (agent.MATRIX_MAX_ROWS, True))
        self.assertEqual(sorted(c["argv"][1] for c in self.matrix_calls()), ["alpha", "beta", "delta", "gamma", "plain"])
        self.assertTrue(all(c["lock"] is None for c in self.matrix_calls()))
        only = self.call(op="matrix_profiles", persona="beta")["result"]["personas"]
        self.assertEqual([(p["persona"], p["state"]) for p in only], [("beta", "locked")])
        # A slow persona times out and the whole read is bounded: nothing starts after the budget.
        (self.scripts / "matrix-slow").write_text("")
        with mock.patch.object(agent, "MATRIX_LIST_BUDGET", 2):
            self.assertEqual(self.call(op="matrix_profiles", persona="alpha")["result"]["personas"][0]["state"], "timeout")

    def test_matrix_profiles_keeps_accounts_of_a_persona_with_hermes_off(self):
        self.matrix_setup()
        self.declare("plain", "PERSONA_ID=plain\nPERSONA_APPS=\n")
        row = {"profile": "default", "account": "plain", "state": "disconnected", "chat": None, "pinned": False,
               "suggested": None, "model": "unknown"}
        self.matrix_answer("persona-matrix-list-plain",
                           profiles=[row, dict(row, profile="work", account=None, state="none")])
        found = {p["persona"]: p for p in self.call(op="matrix_profiles")["result"]["personas"]}
        self.assertEqual((found["plain"]["hermes"], found["plain"]["profiles"]), (False, [row]))
        self.matrix_answer("persona-matrix-list-plain", ok=False, error="persona_locked")
        self.assertEqual([p["persona"] for p in self.call(op="matrix_profiles")["result"]["personas"]], ["alpha"])

    def test_matrix_script_lines_are_parsed_strictly(self):
        done = b"server cleanup: done (accounts=2 unread=1 refused_files=0 other_rooms=3)\n"
        self.assertEqual(agent.matrix_note(0, b"noise\n" + done),
                         {"state": "done", "accounts": 2, "unread": 1, "refused_files": 0, "other_rooms": 3})
        # The last complete line wins, in either order.
        self.assertEqual(agent.matrix_note(0, done + b"server cleanup: pending (accounts=2)\n")["state"], "pending")
        self.assertEqual(agent.matrix_note(0, b"server cleanup: pending (accounts=2)\n" + done)["state"], "done")
        self.assertEqual(agent.matrix_note(0, b"matrix accounts: lock pending, retried while Matrix is on (accounts=1 unread=0)\n"),
                         {"state": "lock_pending", "accounts": 1, "unread": 0})
        self.assertEqual(agent.matrix_note(0, b"matrix accounts: unlocked (accounts=0)\nmatrix accounts: connect again: a b-c\n"),
                         {"state": "unlocked", "accounts": 0, "unread": 0, "connect_again": ["a", "b-c"]})
        for bad in (done[:-1], done[:-9] + b"\n", b"server cleanup: done (accounts=1)\n", b" " + done,
                    b"server cleanup: done (accounts=9999999 unread=0 refused_files=0 other_rooms=0)\n",
                    b"matrix accounts: locked (accounts=-1)\n", b"matrix accounts: connect again: <b> a\n",
                    b"matrix accounts: connect again: " + b"a " * 70 + b"a\n", b""):
            self.assertIsNone(agent.matrix_note(0, bad), bad)
        cut = b"matrix accounts: connect again: assista\nhaven-admin-agent: step timed out.\n"
        self.assertIsNone(agent.matrix_note(124, cut))

    def test_matrix_persona_jobs_report_what_is_still_open(self):
        self.matrix_setup()
        for name in ("alpha", "beta", "gamma"):
            self.declare(name, f"PERSONA_ID={name}\nPERSONA_APPS=\n")
        lines = self.scripts / "persona-delete.sh.matrix."
        Path(f"{lines}alpha").write_text("server cleanup: pending (accounts=1)\n")
        Path(f"{lines}beta").write_text("server cleanup: done (accounts=1 unread=0 refused_files=0 other_rooms=0)\n")
        job = self.matrix_job(op="delete_persona", personas=["alpha", "beta", "gamma"],
                              confirms=["alpha", "beta", "gamma"])
        notes = {s["name"]: s.get("matrix", {}).get("state") for s in job["steps"] if s["name"].endswith("/delete")}
        self.assertEqual(notes, {"alpha/delete": "pending", "beta/delete": "done", "gamma/delete": None})
        self.assertEqual((job["state"], job["message"]),
                         ("succeeded", "Done, except the Matrix server part, which is still open."))
        # No line at all: the job is as before. A failed step keeps its own message.
        self.assertEqual(self.matrix_job(op="delete_persona", persona="gamma", confirm="gamma")["message"], "Completed.")
        (self.scripts / "fail-persona-delete.sh").touch()
        failed = self.matrix_job(op="delete_persona", persona="alpha", confirm="alpha")
        self.assertEqual((failed["state"], failed["message"]), ("failed", "A step failed."))

    def test_matrix_cleanups_are_rebuilt_and_a_failed_read_says_so(self):
        self.matrix_setup()
        (self.scripts / "matrix-cleanup.py").write_text(FAKE_MATRIX)
        read = lambda: self.call(op="matrix_cleanups")["result"]
        self.matrix_answer("matrix-cleanup-list", accounts=[])
        self.assertEqual(read(), {"state": "ok", "open": [], "truncated": False})
        self.assertEqual(self.matrix_calls()[-1]["argv"], ["list"])
        self.matrix_answer("matrix-cleanup-list", accounts=[{"name": "a", "error": None, "extra": "canary"},
                                                            {"name": "<b>", "error": "busy"}],
                           locks=[{"name": "b", "lock": "locked", "error": "not_answering"},
                                  {"name": "c", "lock": "unlocked", "error": "canary"}])
        self.assertEqual(read(), {"state": "ok", "truncated": True, "open": [
            {"name": "a", "what": "cleanup", "reason": "waiting"}, {"name": "b", "what": "lock", "reason": "not_answering"},
            {"name": "c", "what": "unlock", "reason": "other"}]})
        self.matrix_answer("matrix-cleanup-list", ok=False, error="record_unreadable")
        self.assertEqual(read()["state"], "record_unreadable")
        (self.scripts / "matrix-slow").write_text("")
        with mock.patch.object(agent, "MATRIX_CLEANUP_TIMEOUT", 1):
            self.assertEqual(read()["state"], "timeout")

    def test_matrix_code_for_a_paired_profile_needs_pair_again(self):
        self.matrix_setup()
        self.matrix_answer("persona-matrix-code", code="K7QM2PZXAB", expires_seconds=600)
        row = {"profile": "default", "account": "alpha", "state": "connected", "chat": "syncing", "pinned": True}
        self.matrix_answer("persona-matrix-list", profiles=[row])
        request = {"op": "matrix_profile_code", "persona": "alpha", "profile": "default"}
        for extra in ({}, {"pair_again": False}):
            self.assertEqual(self.call(**request, **extra)["error"], "already_paired")
        self.assertNotIn("code", [c["argv"][0] for c in self.matrix_calls()])
        self.assertEqual(self.call(**request, pair_again="yes")["error"], "invalid_field")
        before = len(self.matrix_calls())
        self.assertTrue(self.call(**request, pair_again=True)["ok"])
        self.assertEqual([c["argv"][0] for c in self.matrix_calls()[before:]], ["code"])
        # When the pairing cannot be read, no code is made.
        self.matrix_answer("persona-matrix-list", ok=False, error="persona_locked")
        before = len(self.matrix_calls())
        self.assertEqual(self.call(**request)["error"], "persona_locked")
        self.assertEqual([c["argv"][0] for c in self.matrix_calls()[before:]], ["list"])

    def test_matrix_code_is_in_that_response_and_nowhere_else(self):
        self.matrix_setup()
        code = "K7QM2PZXAB"
        self.matrix_answer("persona-matrix-code", code=code, expires_seconds=600)
        self.matrix_answer("persona-matrix-list", profiles=[])
        response = self.call(op="matrix_profile_code", persona="alpha", profile="default", client="192.0.2.9")
        self.assertEqual(response["result"], {"code": code, "expires_seconds": 600})
        call = self.matrix_calls()[-1]
        # #686: the code is made under the apply lock, so the persona cannot change owner in between.
        self.assertEqual((call["argv"], call["lock"]),
                         (["code", "alpha", "default", "--json-code"], str(self.cfg.lock_path)))
        self.assertEqual([(l["result"], l["args"]) for l in self.audit_lines()][-2:],
                         [("accepted", {"persona": "alpha", "profile": "default"}),
                          ("ok", {"persona": "alpha", "profile": "default"})])
        self.assertNotIn(code, self.cfg.audit_log.read_text())
        self.assertEqual(self.server.agent.jobs._jobs, {})
        for answer in ({"code": "short", "expires_seconds": 600}, {"code": "<canary>AB", "expires_seconds": 600},
                       {"code": code, "expires_seconds": True}, {"code": code},
                       {"ok": False, "error": "not_syncing", "code": code}):
            self.matrix_answer("persona-matrix-code", **answer)
            response = self.call(op="matrix_profile_code", persona="alpha", profile="default")
            self.assertFalse(response["ok"], answer)
            self.assertNotIn(code, json.dumps(response))
        self.assertEqual(response["error"], "not_syncing")
        self.assertNotIn(code, self.cfg.audit_log.read_text())
        # Fail closed: with no audit record the tool is never asked for a code.
        before = len(self.matrix_calls())
        with mock.patch.object(self.server.agent, "audit", side_effect=OSError):
            self.assertFalse(self.call(op="matrix_profile_code", persona="alpha", profile="default")["ok"])
        self.assertEqual(len(self.matrix_calls()), before)

    # Matrix Server and Accounts (#646) ------------------------------------

    MTYPED, MADE = "typed Passw0rd canary!", "Gen3rated_canary-Passw0r"

    def matrix_accounts_setup(self, **status):
        # Another person's password is reset: haven-users.py is asked to tell them (#687).
        (self.scripts / "haven-users.py").write_text('print(\'{"ok": true}\')')
        self.matrix_setup()
        rows = [{"name": name, "user_id": f"@{name}:x.test", "display_name": name, "state": state, "kind": kind,
                 "persona": None, "profile": None} for name, kind, state in
                (("sam", "owner", "active"), ("kim", "person", "active"), ("bot", "persona", "active"),
                 ("old", "person", "removed"))]
        self.matrix_answer("matrix-admin-accounts", accounts=rows, truncated=False)
        self.matrix_answer("matrix-admin-status", **dict(
            {"enabled": True, "server_name": "x.test", "directory": "encrypted", "container": "healthy",
             "version": "1.167.1", "storage": {"database_bytes": 1, "media_bytes": 2, "free_bytes": 3},
             "settings": {"max_upload": "50M", "media_expires_after": None, "federation": False, "registration": False,
                          "guests": False, "url_previews": False, "people_search": True}}, **status))
        (self.scripts / "matrix-server.sh").write_text('echo "server $*" >> "$(dirname "$0")/calls.log"\n')

    def matrix_changes(self):
        reads = ("status", "accounts", "account-devices")
        return [c["argv"] for c in self.matrix_calls() if c["argv"][0] not in reads]

    def test_matrix_server_reads_are_rebuilt_from_fixed_fields(self):
        self.matrix_accounts_setup(container="weird", directory="?", version="<b>", extra="canary",
                                   storage={"database_bytes": "1"})
        found = self.call(op="matrix_status")["result"]
        self.assertEqual((found["container"], found["directory"], found["version"], found["storage"]),
                         ("unknown", "unreadable", None, None))
        self.assertNotIn("canary", json.dumps(found))
        self.matrix_answer("matrix-admin-accounts", accounts=[
            {"name": "a\u202eb", "display_name": "x\x00\u2066y" + "z" * 200, "kind": "root", "state": "?",
             "password": "canary", "persona": "../x"}, "junk", {"name": 1}] + [{"name": "n"}] * 300)
        found = self.call(op="matrix_accounts")["result"]
        self.assertEqual(found["accounts"][0], {
            "name": "ab", "user_id": "", "display_name": ("xy" + "z" * 200)[:100], "kind": "persona",
            "state": "removed", "persona": None, "profile": None})
        self.assertTrue(found["truncated"] and len(found["accounts"]) <= 200)
        self.matrix_answer("matrix-admin-account-devices", name="kim", devices=[
            {"device": "A B", "name": "p\u202ehone", "last_seen": True, "ip": "canary"}, {"device": "\u00e9"}])
        self.assertEqual(self.call(op="matrix_devices", account="kim")["result"]["devices"],
                         [{"device": "A B", "name": "phone", "last_seen": None},
                          {"device": None, "name": "", "last_seen": None}])
        for code, state in (("matrix_off", "matrix_off"), ("not_set_up", "not_set_up"), ("busy", "busy"),
                            ("<canary>", "unavailable")):
            self.matrix_answer("matrix-admin-accounts", ok=False, error=code)
            self.assertEqual(self.call(op="matrix_accounts")["result"], {"state": state})
        self.assertEqual(self.matrix_changes(), [])

    def test_matrix_account_changes_send_exact_argv(self):
        self.matrix_accounts_setup()
        cases = [({"op": "matrix_account_update", "account": "kim", "display_name": "--all x"},
                  ["account-rename", "kim", "--", "--all x"]),
                 ({"op": "matrix_account_update", "account": "sam", "display_name": "Sam"},
                  ["account-rename", "sam", "--", "Sam"]),
                 ({"op": "matrix_account_update", "account": "kim", "enabled": False}, ["account-disable", "kim"]),
                 ({"op": "matrix_account_update", "account": "kim", "enabled": True}, ["account-enable", "kim"]),
                 ({"op": "matrix_account_update", "account": "kim", "owner": True}, ["owner", "kim"]),
                 ({"op": "matrix_device_remove", "account": "kim", "device": "-a b"},
                  ["device-remove", "kim", "--", "-a b"]),
                 ({"op": "matrix_device_remove", "account": "sam", "all": True}, ["device-remove", "sam", "--all"]),
                 ({"op": "matrix_account_remove", "account": "kim", "confirm": "kim"},
                  ["account-remove", "kim", "--confirm", "kim"])]
        for request, argv in cases:
            job = self.matrix_job(**request)
            self.assertEqual((job["state"], job["matrix"]["account"]), ("succeeded", request["account"]), job)
            self.assertEqual((self.matrix_changes()[-1], self.matrix_calls()[-1]["lock"]), (argv, None), request)
        self.assertNotIn("--all x", self.cfg.audit_log.read_text())

    def test_matrix_account_changes_are_refused_before_the_tool(self):
        self.matrix_accounts_setup()
        bad = []
        for account in ("bot", "old", "nobody", "haven-admin", "A", "-a", "kim\n", 1):
            bad += [{"op": "matrix_account_update", "account": account, "enabled": False},
                    {"op": "matrix_password_reset", "account": account},
                    {"op": "matrix_device_remove", "account": account, "all": True},
                    {"op": "matrix_account_remove", "account": account, "confirm": account}]
        bad += [{"op": "matrix_account_update", "account": "sam", "enabled": False},
                {"op": "matrix_account_remove", "account": "sam", "confirm": "sam"},
                {"op": "matrix_account_remove", "account": "kim", "confirm": "sam"},
                {"op": "matrix_account_remove", "account": "kim"},
                {"op": "matrix_account_update", "account": "kim"},
                {"op": "matrix_account_update", "account": "kim", "enabled": True, "owner": True},
                {"op": "matrix_account_update", "account": "kim", "owner": False},
                {"op": "matrix_account_update", "account": "kim", "enabled": "no"},
                {"op": "matrix_account_update", "account": "kim", "display_name": "a\u202eb"},
                {"op": "matrix_account_update", "account": "kim", "display_name": ""},
                {"op": "matrix_device_remove", "account": "kim"},
                {"op": "matrix_device_remove", "account": "kim", "all": False},
                {"op": "matrix_device_remove", "account": "kim", "device": "a", "all": True},
                {"op": "matrix_device_remove", "account": "kim", "device": "a\nb"},
                {"op": "matrix_account_create", "account": "new"},
                {"op": "matrix_account_create", "account": "new", "display_name": "N", "password": "short canary"},
                {"op": "matrix_password_reset", "account": "kim", "password": "x" * 129},
                {"op": "matrix_password_reset", "account": "kim", "extra": 1},
                {"op": "matrix_restart", "account": "kim"}]
        for request in bad:
            response = self.call(**request)
            self.assertFalse(response["ok"], request)
            self.assertNotIn("short canary", json.dumps(response))
        self.assertEqual(self.matrix_changes(), [])
        # Without a readable list nothing is changed.
        self.matrix_answer("matrix-admin-accounts", ok=False, error="not_answering")
        for request in ({"op": "matrix_account_update", "account": "kim", "enabled": False},
                        {"op": "matrix_password_reset", "account": "kim"}):
            self.assertIn("did not answer", self.call(**request)["message"])
        self.assertEqual(self.matrix_changes(), [])

    def test_matrix_password_is_in_that_response_and_nowhere_else(self):
        self.matrix_accounts_setup()
        self.matrix_answer("matrix-admin-account-add", name="new", password=self.MADE)
        self.matrix_answer("matrix-admin-password-reset", name="kim")
        response = self.call(op="matrix_account_create", account="new", display_name="-N n", client="192.0.2.9")
        self.assertEqual(response["result"], {"account": "new", "password": self.MADE})
        self.assertEqual((self.matrix_changes()[-1], self.matrix_calls()[-1]["stdin"]),
                         (["account-add", "new", "--display-name=-N n"], None))
        response = self.call(op="matrix_password_reset", account="kim", password=self.MTYPED)
        self.assertEqual(response["result"], {"account": "kim"})
        call = self.matrix_calls()[-1]
        self.assertEqual((call["argv"], call["stdin"], call["lock"]),
                         (["password-reset", "kim", "--password-stdin"], self.MTYPED + "\n", None))
        self.assertNotIn(self.MTYPED, json.dumps([call["argv"], call["env"]]))
        log = self.cfg.audit_log.read_text()
        for secret in (self.MADE, self.MTYPED, "-N n"):
            self.assertNotIn(secret, log)
        self.assertIn('"account":"kim"', log)
        self.assertEqual(self.server.agent.jobs._jobs, {})
        # No audit record, no change.
        before = len(self.matrix_calls())
        with mock.patch.object(self.server.agent, "audit", side_effect=OSError):
            self.assertFalse(self.call(op="matrix_password_reset", account="kim")["ok"])
        self.assertEqual(len(self.matrix_calls()), before)

    def test_matrix_account_failures_never_read_as_done(self):
        self.matrix_accounts_setup()
        may = agent.MATRIX_MAY_HAVE
        for code, unsure in (("name_taken", False), ("name_removed", False), ("server_error", True),
                             ("interrupted", True), ("<canary>", True)):
            self.matrix_answer("matrix-admin-account-add", ok=False, error=code, password=self.MADE)
            self.matrix_answer("matrix-admin-account-rename", ok=False, error=code)
            response = self.call(op="matrix_account_create", account="new", display_name="N")
            job = self.matrix_job(op="matrix_account_update", account="kim", display_name="K")
            self.assertFalse(response["ok"], code)
            self.assertEqual(job["state"], "unfinished" if unsure else "failed", code)
            for said in (response["message"], job["message"]):
                self.assertEqual(may in said, unsure, code)
                self.assertNotIn("canary", said)
            self.assertNotIn(self.MADE, json.dumps([response, job]))
        # An answer that says ok without a password, and a command that never ends.
        self.matrix_answer("matrix-admin-account-add", name="new")
        self.assertFalse(self.call(op="matrix_account_create", account="new", display_name="N")["ok"])
        (self.scripts / "matrix-slow").touch()
        with mock.patch.object(agent, "MATRIX_CHANGE_TIMEOUT", 1):
            self.assertIn(may, self.call(op="matrix_password_reset", account="kim")["message"])
            job = self.matrix_job(op="matrix_account_update", account="kim", enabled=False)
        self.assertEqual(job["state"], "unfinished")
        self.assertIn(may, job["message"])

    def test_matrix_restart(self):
        self.matrix_accounts_setup()
        job = self.matrix_job(op="matrix_restart")
        self.assertEqual((job["state"], self.calls()), ("succeeded", ["server start"]), job)
        # Owner decision of 2026-12-29: unhealthy, stopped and silent servers are restarted.
        healthy = {"state": "ok", "enabled": True, "directory": "encrypted", "container": "healthy"}
        for container in ("unhealthy", "starting", "none", "weird"):
            with mock.patch.object(agent, "matrix_server_read",
                                   side_effect=[dict(healthy, container=container), healthy]):
                self.assertEqual(self.matrix_job(op="matrix_restart")["state"], "succeeded", container)
        self.matrix_answer("matrix-admin-accounts", ok=False, error="not_answering")
        self.assertEqual(self.matrix_job(op="matrix_restart")["state"], "succeeded")
        started = len(self.calls())
        # Off, or a directory that is not unlocked: `start` would unlock it.
        for found in ({"enabled": False}, {"directory": "locked"}, {"directory": "unencrypted"}, {"directory": "absent"},
                      {"directory": "unreadable"}, {"directory": "?"}, {"ok": False, "error": "failed"}):
            self.matrix_answer("matrix-admin-status", **dict(
                {"enabled": True, "directory": "encrypted", "container": "healthy"}, **found))
            self.assertEqual(self.call(op="matrix_restart")["error"], "conflict", found)
        self.assertEqual(len(self.calls()), started)
        # Restarted but not healthy again is not done.
        with mock.patch.object(agent, "matrix_server_read", side_effect=[healthy] + [dict(healthy, container="starting")] * 2), \
                mock.patch.object(agent, "MATRIX_HEALTH_TRIES", 2), mock.patch.object(agent, "MATRIX_HEALTH_WAIT", 0):
            self.assertEqual(self.matrix_job(op="matrix_restart")["state"], "unfinished")

    # Matrix Groups (#646) -------------------------------------------------

    HAVEN, APP, BOTS = "!haven:x.test", "!app:x.test", "!bots:x.test"

    def matrix_groups_setup(self, **more):
        self.matrix_accounts_setup()
        rows = [{"name": name, "user_id": f"@{name}:x.test", "display_name": name, "state": state, "kind": kind}
                for name, kind, state in (("sam", "owner", "active"), ("kim", "person", "active"),
                                          ("bot", "persona", "active"), ("off", "person", "disabled"),
                                          ("old", "person", "removed"))] + [
                    {"name": f"p{n}", "kind": "person", "state": "active"} for n in range(25)]
        self.matrix_answer("matrix-admin-accounts", accounts=rows, truncated=False)
        room = {"name": "Family", "encrypted": True, "members": [{"name": "kim", "admin": True}], "member_count": 1}
        self.matrix_answer("matrix-admin-groups", groups=[
            dict(room, group=self.HAVEN, kind="haven"), dict(room, group=self.APP, kind="app"),
            dict(room, group=self.BOTS, kind="persona")], truncated=False, **more)

    def test_matrix_groups_read_is_rebuilt(self):
        self.matrix_groups_setup()
        self.matrix_answer("matrix-admin-groups", truncated=False, groups=[
            {"group": self.HAVEN, "name": "a\u202eb\x00" + "z" * 200, "kind": "root", "encrypted": "yes", "token": "canary",
             "members": [{"name": "k\u2066im", "user_id": "canary", "admin": 1}, "junk"], "member_count": "9"},
            {"group": "not a room"}, {"group": "!a b"}, "junk", {"name": "no id"}])
        found = self.call(op="matrix_groups")["result"]
        self.assertEqual(found["groups"], [{
            "group": self.HAVEN, "name": ("ab" + "z" * 200)[:100], "encrypted": False, "kind": "persona",
            "members": [{"name": "kim", "admin": False, "invited": False}], "member_count": 2,
            "deleting": False, "delete_failed": False}])
        self.assertNotIn("canary", json.dumps(found))
        self.matrix_answer("matrix-admin-groups", truncated=False,
                           groups=[{"group": f"!r{n}:x", "members": [{"name": "m"}] * 300} for n in range(300)])
        found = self.call(op="matrix_groups")["result"]
        self.assertEqual((found["truncated"], len(found["groups"]), len(found["groups"][0]["members"])), (True, 200, 100))
        for code, state in (("busy", "busy"), ("not_answering", "not_answering"), ("<x>", "unavailable")):
            self.matrix_answer("matrix-admin-groups", ok=False, error=code)
            self.assertEqual(self.call(op="matrix_groups")["result"], {"state": state})

        (self.scripts / "matrix-slow").touch()
        with mock.patch.object(agent, "READ_TIMEOUT", 1):
            self.assertEqual(self.call(op="matrix_accounts")["result"], {"state": "not_answering"})

    def test_matrix_group_changes_send_exact_argv(self):
        self.matrix_groups_setup()
        cases = [({"op": "matrix_group_create", "name": "--x y", "admin": "sam", "members": ["kim", "p1"]},
                  ["group-create", "--admin=sam", "--member=kim", "--member=p1", "--", "--x y"]),
                 ({"op": "matrix_group_create", "name": "Family", "admin": "kim", "members": []},
                  ["group-create", "--admin=kim", "--", "Family"]),
                 ({"op": "matrix_group_members", "group": self.HAVEN, "add": "sam"}, ["group-add", self.HAVEN, "sam"]),
                 # A disabled or removed person can still be taken out.
                 ({"op": "matrix_group_members", "group": self.HAVEN, "remove": "old"},
                  ["group-remove", self.HAVEN, "old"]),
                 ({"op": "matrix_group_members", "group": self.HAVEN, "remove": "off"},
                  ["group-remove", self.HAVEN, "off"])]
        for request, argv in cases:
            job = self.matrix_job(**request)
            self.assertEqual((job["state"], self.matrix_calls()[-1]["argv"]), ("succeeded", argv), job)
        for group, name in ((self.APP, "--all"), (self.HAVEN, "Fam\u00a0ily  2"), ("!gone:x", "!gone:x")):
            self.matrix_answer("matrix-admin-group-delete", group=group, state="deleted")
            job = self.matrix_job(op="matrix_group_delete", group=group, confirm=name)
            self.assertEqual((job["state"], job["matrix"]["group"]), ("succeeded", group), job)
            self.assertEqual(self.matrix_calls()[-1]["argv"], ["group-delete", f"--confirm={name}", "--", group])
        log = self.cfg.audit_log.read_text()
        for never in ("--x y", "Family", "--all", "Fam"):
            self.assertNotIn(never, log)
        self.assertIn(self.HAVEN, log)
        self.assertIn('"admin":"sam"', log)
        # Stale page: the person was already in the group.
        self.matrix_answer("matrix-admin-group-add", changed=False)
        job = self.matrix_job(op="matrix_group_members", group=self.HAVEN, add="kim")
        self.assertIn("Nothing changed", job["message"])

    def test_matrix_group_changes_are_refused_before_the_tool(self):
        self.matrix_groups_setup()
        create = {"op": "matrix_group_create", "name": "G", "admin": "sam", "members": ["kim"]}
        member = {"op": "matrix_group_members", "group": self.HAVEN}
        delete = {"op": "matrix_group_delete", "group": self.HAVEN, "confirm": "Family"}
        bad = []
        for who in ("bot", "old", "off", "nobody", "haven-admin", "A", "--all", 1, None):
            bad += [dict(create, admin=who), dict(create, members=["kim", who]), dict(member, add=who)]
        for who in ("bot", "nobody", "haven-admin", ""):
            bad.append(dict(member, remove=who))
        bad += [dict(create, name=name) for name in ("", "   ", "a\u202eb", "a\nb", "x" * 101, 1, None)]
        bad += [dict(create, members="kim"), dict(create, members=[f"p{n}" for n in range(20)]),
                dict(create, members=[f"p{n}" for n in range(25)]), dict(create, extra=1),
                {"op": "matrix_group_create", "name": "G", "admin": "sam"},
                member, dict(member, add="kim", remove="kim"),
                dict(member, group=self.APP, add="sam"), dict(member, group=self.APP, remove="kim"),
                dict(member, group=self.BOTS, add="sam"), dict(member, group=self.BOTS, remove="kim"),
                dict(member, group="x", add="sam"), dict(member, group="!a b", add="sam"),
                dict(delete, group=self.BOTS), dict(delete, group="--all"), dict(delete, confirm=""),
                dict(delete, confirm="a\x00"), dict(delete, confirm="x" * 256), {"op": "matrix_group_delete",
                                                                             "group": self.HAVEN},
                {"op": "matrix_groups", "group": self.HAVEN}]
        for request in bad:
            self.assertFalse(self.call(**request)["ok"], request)
        self.assertEqual([c for c in self.matrix_changes() if c != ["groups"]], [])
        self.assertIn("service account", self.call(**dict(create, members=["haven-admin"]))["message"])
        # Without readable accounts, or rooms, nothing is changed.
        self.matrix_answer("matrix-admin-groups", ok=False, error="busy")
        for request in (dict(member, add="sam"), delete):
            self.assertFalse(self.call(**request)["ok"])
        self.matrix_answer("matrix-admin-accounts", ok=False, error="not_answering")
        self.assertIn("did not answer", self.call(**create)["message"])
        self.assertEqual([c for c in self.matrix_changes() if c != ["groups"]], [])

    def test_matrix_group_outcomes_never_read_as_done(self):
        self.matrix_groups_setup()
        may = agent.MATRIX_MAY_HAVE
        delete = {"op": "matrix_group_delete", "group": self.HAVEN, "confirm": "Family"}
        for code, state, unsure in (("delete_unfinished", "unfinished", False), ("delete_failed", "unfinished", False),
                                    ("server_error", "unfinished", True), ("internal", "unfinished", True),
                                    ("not_confirmed", "failed", False), ("group_has_no_admin", "failed", False)):
            self.matrix_answer("matrix-admin-group-delete", ok=False, error=code)
            job = self.matrix_job(**delete)
            self.assertEqual((job["state"], may in job["message"]), (state, unsure), code)
            self.assertNotIn("account", job["message"], code)
        for answer in ({}, {"state": "deleting"}):      # ok, but the server has not confirmed it
            self.matrix_answer("matrix-admin-group-delete", **answer)
            self.assertNotEqual(self.matrix_job(**delete)["state"], "succeeded", answer)
        (self.scripts / "matrix-slow").touch()
        with mock.patch.object(agent, "MATRIX_CHANGE_TIMEOUT", 1):
            job = self.matrix_job(op="matrix_group_create", name="G", admin="sam", members=[])
        self.assertEqual((job["state"], may in job["message"]), ("unfinished", True), job)


class MappedPeerTests(unittest.TestCase):
    """ADR-0013 B (#532): the peer set is exact, and fails closed."""

    def cfg(self, **more):
        return agent.Config("/app", "/decl", "/s/sock", "/s/audit", "/s/lock", **more)

    def test_rootful_unchanged(self):
        self.assertEqual(self.cfg(admin_uid=1000).allowed_uids, {0, 1000})
        self.assertEqual(self.cfg(admin_uid=1000, userns_base=0).allowed_uids, {0, 1000})
        self.assertEqual(self.cfg().allowed_uids, {0})

    def test_mapped_exact_set(self):
        cfg = self.cfg(admin_uid=1000, admin_gid=1000, userns_base=165536)
        self.assertEqual(cfg.allowed_uids, {0, 1000, 166536})
        for other in (165536, 166535, 166537, 231072 + 1000, 999, 1001):
            self.assertNotIn(other, cfg.allowed_uids)

    def test_no_admin_uid_no_mapped_member(self):
        self.assertEqual(self.cfg(userns_base=165536).allowed_uids, {0})

    def test_invalid_offset_refused(self):
        for bad in ("12", "abc", "-1", "1.5", "0x10000", "4294901760", "99999999999", 12, 65535, 4294901760, -5, 1.5, True, None):
            with self.subTest(bad=bad):
                with self.assertRaises(RuntimeError):
                    self.cfg(admin_uid=1000, userns_base=bad)

    def test_ids_must_fit_the_range(self):
        for kw in ({"admin_uid": 65536}, {"admin_gid": 70000}):
            with self.assertRaises(RuntimeError):
                self.cfg(userns_base=165536, **kw)

    def test_environment_reader(self):
        self.assertEqual(agent.validated_userns_base(""), 0)
        self.assertEqual(agent.validated_userns_base("0"), 0)
        self.assertEqual(agent.validated_userns_base("165536"), 165536)
        with self.assertRaises(RuntimeError):
            agent.validated_userns_base("0165536")


class UnitTests(unittest.TestCase):
    def test_redaction(self):
        text = ("password=hunter2 token: abc Authorization: Bearer abcdefghijklmnop\n"
                "key=" + "A1" * 20 + "\nordinary words stay\x1b[31m")
        out = "\n".join(agent.redact(text.encode()))
        for secret in ("hunter2", " abc", "abcdefghijklmnop", "A1A1A1A1"):
            self.assertNotIn(secret, out)
        self.assertIn("ordinary words stay", out)
        self.assertNotIn("\x1b", out)

    def test_bounded_output(self):
        lines = agent.redact(b"line\n" * 100000)
        self.assertEqual(len(lines), agent.MAX_OUTPUT_LINES)

    def test_backup_coverage(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "backup.log"
            cfg = agent.Config(tmp, tmp, Path(tmp) / "s", Path(tmp) / "a", Path(tmp) / "l", backup_log=log)
            self.assertEqual(agent.backup_coverage(cfg, "a", 0), "unknown")
            log.write_text("ts=2026-12-01T00:00:00Z event=persona_capture status=complete personas=a,b\n")
            self.assertEqual(agent.backup_coverage(cfg, "a", 0), "covered")
            self.assertEqual(agent.backup_coverage(cfg, "c", 0), "missing")
            self.assertEqual(agent.backup_coverage(cfg, "a", 2e9), "pending")

    def test_socket_directory_must_be_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "admin-agent"
            directory.mkdir()
            directory.chmod(0o777)
            cfg = agent.Config(tmp, tmp, directory / "agent.sock", Path(tmp) / "audit/a", Path(tmp) / "l",
                               owner_uid=os.getuid())
            with self.assertRaises(RuntimeError):
                agent.prepare(cfg)
            directory.chmod(0o750)
            (directory / "agent.sock").write_text("not a socket")
            with self.assertRaises(RuntimeError):
                agent.prepare(cfg)


# haven-users.py and, in UsersTests, persona-owner.py (#687): record argv, the environment's names and the
# lock handed down, then answer with <tool>-<command>.out.
FAKE_USERS = """import json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
tool = os.path.basename(__file__)[:-3]
words = sys.argv[3:] if sys.argv[1] == "--by" else sys.argv[1:]
fd = os.environ.get("HAVEN_APPLY_LOCK_FD", "none")
with open(os.path.join(here, "users.log"), "a") as log:
    log.write(json.dumps({"tool": tool, "argv": sys.argv[1:], "env": dict(os.environ),
                          "lock": os.readlink("/proc/self/fd/" + fd) if fd != "none" else None}) + "\\n")
path = os.path.join(here, tool + "-" + words[0] + ".out")
answer = open(path).read() if os.path.exists(path) else '{"ok": true}'
if '"sample": true' in answer:      # a made-up setup link, built here so that no test writes one to a file
    answer = json.dumps(dict(json.loads(answer), link="https://id.example.test/ui/reset?token=" + "LINK-CANARY-123"))
print(answer)
sys.exit(1 if '"ok": false' in answer or answer.startswith("persona-owner: ") else 0)
"""

LINK = "https://id.example.test/ui/reset?token=LINK-CANARY-123"
SECRET_PASSWORD = "P" * 24


class UsersTests(AgentTests):
    """#687: the Users operations run the root tools with fixed argv, and keep what they show once."""

    vars().update({n: None for n in dir(AgentTests) if n.startswith("test_")})

    def setUp(self):
        super().setUp()
        for name in ("haven-users.py", "persona-owner.py"):
            (self.scripts / name).write_text(FAKE_USERS)
        (self.scripts / "matrix-admin.py").write_text(FAKE_MATRIX)
        self.answer("haven-users-invite", user=BOB, name="bob", sample=True, matrix=None)
        self.answer("haven-users-reset", user=BOB, name="bob", sample=True)
        self.answer("haven-users-list", people=[self.person(BOB, "bob", role="user")], assigned=True)
        self.answer("matrix-admin-accounts", accounts=[])
        self.answer("matrix-admin-account-add", name="bob", sample=True)

    def answer(self, what, ok=True, **more):
        (self.scripts / f"{what}.out").write_text(json.dumps(dict(more, ok=ok)))

    def person(self, user, name, **more):
        return dict({"user": user, "name": name, "role": "admin", "disabled": False, "ready": True,
                     "owner_of_haven": False, "owns": 0, "limit": 3, "matrix": None}, **more)

    def ran(self, log="users.log"):
        return [json.loads(line) for line in self.calls(self.scripts / log)]

    def commands(self):
        """haven-users.py commands, without `--by ID`."""
        return [call["argv"][2:] for call in self.ran() if call["tool"] == "haven-users"]

    def persona(self, name, owner, apps="hermes,files"):
        self.declare(name, f"PERSONA_ID={name}\nPERSONA_APPS={apps}\nPERSONA_INTERNET=true\nPERSONA_OWNER={owner}\n",
                     mode=0o600)

    def nothing_kept(self, *secrets_):
        """Not in the audit log, a job, an argument or the environment."""
        kept = "".join(self.calls(self.cfg.audit_log)) + json.dumps(list(self.server.agent.jobs._jobs.values()))
        kept += "".join(self.calls(self.scripts / "users.log"))
        kept += "".join(json.dumps(call["argv"] + call["env"]) for call in self.ran("matrix.log"))
        for secret in secrets_:
            self.assertNotIn(secret, kept)

    def test_standard_users_are_refused_every_operation_and_nothing_runs(self):
        requests = [{"op": "users"}, {"op": "user_invite", "person": "eve", "role": "admin"},
                    {"op": "user_reset", "user": BOB}, {"op": "user_role", "user": BOB, "role": "admin"},
                    {"op": "user_disable", "user": BOB}, {"op": "user_enable", "user": BOB},
                    {"op": "user_remove", "user": BOB, "typed": "bob"},
                    {"op": "user_link_matrix", "user": BOB, "account": "sam"},
                    {"op": "set_persona_limit", "user": BOB, "max_personas": 9}]
        for request in requests:
            with self.subTest(op=request["op"]):
                self.assertEqual(self.as_user(BOB, **request)["error"], "forbidden")
        self.assertEqual((self.calls(self.scripts / "users.log"), self.calls(self.scripts / "matrix.log")), ([], []))

    def test_bad_requests_run_nothing(self):
        for request in ({"op": "user_invite", "person": "admin", "role": "admin"},
                        {"op": "user_invite", "person": "haven_x", "role": "admin"},
                        {"op": "user_invite", "person": "Bob", "role": "admin"},
                        {"op": "user_invite", "person": "-x", "role": "admin"},
                        {"op": "user_invite", "person": "bob", "role": "root"},
                        {"op": "user_invite", "person": "bob", "role": "user", "matrix": "yes"},
                        {"op": "user_reset", "user": "bob"}, {"op": "user_disable", "user": "--by"},
                        {"op": "user_link_matrix", "user": BOB, "account": "@sam:x"}):
            with self.subTest(request=request):
                self.assertEqual(self.call(**request)["error"], "invalid_field")
        self.assertEqual(self.calls(self.scripts / "users.log"), [])

    def test_the_page_lists_people_and_only_unlinked_accounts_of_people(self):
        self.answer("haven-users-list", assigned=True, people=[
            self.person(OWNER, "ann", owner_of_haven=True), self.person(BOB, "b\u202eob", role="x", matrix="taken"),
            {"user": "not-an-id", "name": "junk"}])
        account = {"display_name": "", "user_id": "", "persona": None, "profile": None}
        self.answer("matrix-admin-accounts", accounts=[
            dict(account, name=name, kind=kind, state=state) for name, kind, state in (
                ("free", "person", "active"), ("taken", "person", "active"), ("mine", "owner", "active"),
                ("research", "persona", "active"), ("gone", "person", "removed"))])
        found = self.call(op="users")["result"]
        self.assertEqual([(p["name"], p["role"]) for p in found["people"]], [("ann", "admin"), ("bob", "none")])
        self.assertEqual(found["matrix"], {"on": True, "state": "ok", "accounts": ["free"]})
        self.assertEqual(self.ran()[0]["argv"], ["--by", OWNER, "list"])

    def test_nothing_can_be_changed_while_the_login_server_cannot_be_used(self):
        for code in ("password_login", "not_answering", "kanidm_off"):
            with self.subTest(code=code):
                for what in ("list", "ready", "invite", "reset", "disable"):
                    self.answer(f"haven-users-{what}", ok=False, error=code)
                found = self.call(op="users")["result"]
                self.assertEqual((found["state"], found["people"], found["message"]),
                                 ("unavailable", [], agent.USER_ERRORS[code]))
                for request in ({"op": "user_invite", "person": "bob", "role": "user", "matrix": True},
                                {"op": "user_reset", "user": BOB}, {"op": "user_disable", "user": BOB},
                                {"op": "set_persona_limit", "user": BOB, "max_personas": 5}):
                    response = self.call(**request)
                    self.assertEqual((response["ok"], response["message"]), (False, agent.USER_ERRORS[code]), request)
        self.assertEqual({call["tool"] for call in self.ran()}, {"haven-users"})
        self.assertNotIn("account-add", [call["argv"][0] for call in self.ran("matrix.log")])

    def test_invite_returns_the_link_once_and_keeps_it_nowhere(self):
        response = self.call(op="user_invite", person="bob", role="user")
        self.assertEqual(response["result"], {"name": "bob", "link": LINK})
        call = self.ran()[0]
        self.assertEqual((call["argv"], call["lock"]),
                         (["--by", OWNER, "invite", "bob", "user"], str(self.cfg.lock_path)))
        self.nothing_kept("LINK-CANARY")
        record = self.audit_lines()[-1]
        self.assertEqual((record["op"], record["result"], record["args"]),
                         ("user_invite", "ok", {"person": "bob", "role": "user"}))
        self.assertEqual(self.call(op="user_reset", user=BOB)["result"], {"name": "bob", "link": LINK})
        self.nothing_kept("LINK-CANARY")

    def test_a_reset_or_demotion_closes_their_live_connections(self):
        self.persona("bobs", BOB, apps="hermes")
        self.persona("theirs", OWNER, apps="files")
        now = int(time.time())
        self.write_record(grants={"theirs": {"by": OWNER, "from": now - 10, "until": now + 3600}})
        for op, more, was_admin, steps in (
                ("user_reset", {}, False, ["restart bobs hermes"]),
                ("user_reset", {}, True, ["restart bobs hermes", "restart theirs files", "restart open-webui"]),
                ("user_disable", {}, True, ["restart bobs hermes", "restart theirs files", "restart open-webui"]),
                ("user_role", {"role": "user"}, True, ["restart theirs files", "restart open-webui"]),
                ("user_remove", {"typed": "bob"}, True, ["restart theirs files", "restart open-webui"]),
                ("user_role", {"role": "admin"}, False, [])):
            with self.subTest(op=op, admin=was_admin):
                found = {"link": LINK, "name": "bob"} if op == "user_reset" else {}
                (self.scripts / f"haven-users-{op.removeprefix('user_')}.out").write_text(
                    json.dumps(dict(found, ok=True, admin=was_admin)))
                with mock.patch.object(agent, "run", wraps=agent.run) as ran:
                    result = self.call(op=op, user=BOB, **more)["result"]
                    self.assertEqual("job" in result, bool(steps))
                    if steps:
                        job = self.wait_job(result["job"])
                        self.assertEqual([step["name"] for step in job["steps"]], steps)
                    self.assertEqual(any(call.args[1] == ["docker", "restart", "open-webui"]
                                         for call in ran.call_args_list), "restart open-webui" in steps)

    def test_disabling_locks_their_matrix_account_and_stays_done_if_matrix_does_not_confirm(self):
        self.write_record(people={BOB: "bob-chat"})
        self.assertEqual(self.call(op="user_disable", user=BOB)["result"], {"done": True})
        last = self.ran()[-1]
        self.assertEqual((last["tool"], last["argv"], last["lock"]),
                         ("persona-owner", ["lock-matrix", BOB], str(self.cfg.lock_path)))
        self.call(op="user_enable", user=BOB)
        self.assertEqual(self.ran()[-1]["argv"], ["unlock-matrix", BOB])
        (self.scripts / "persona-owner-lock-matrix.out").write_text("persona-owner: Matrix did not confirm it: off")
        self.assertEqual(self.call(op="user_disable", user=BOB)["result"],
                         {"done": True, "matrix": "Matrix did not confirm it: off"})
        self.assertIn(["disable", BOB], self.commands())

    def test_a_matrix_password_reset_of_someone_else_is_noted_first_or_not_done(self):
        self.write_record(people={BOB: "bob-chat"})
        self.answer("matrix-admin-accounts", accounts=[
            {"name": "bob-chat", "display_name": "B", "kind": "person", "state": "active"}])
        self.answer("matrix-admin-password-reset", name="bob-chat", sample=True)
        self.assertTrue(self.call(op="matrix_password_reset", account="bob-chat")["ok"])
        self.assertIn(["note-matrix", "bob-chat"], self.commands())
        before = len(self.ran("matrix.log"))
        self.answer("haven-users-note-matrix", ok=False, error="not_answering")
        response = self.call(op="matrix_password_reset", account="bob-chat")
        self.assertFalse(response["ok"])
        self.assertIn("The password was not reset.", response["message"])
        self.assertNotIn("password-reset", json.dumps([c["argv"] for c in self.ran("matrix.log")[before:]]))
        self.answer("haven-users-note-matrix", ok=False, error="password_login")
        self.assertTrue(self.call(op="matrix_password_reset", account="bob-chat")["ok"])

    def test_a_matrix_password_is_not_reset_while_the_record_of_people_cannot_be_read(self):
        def damaged():
            raise ValueError("damaged")

        self.answer("matrix-admin-accounts", accounts=[
            {"name": "bob-chat", "display_name": "B", "kind": "person", "state": "active"}])
        self.answer("matrix-admin-password-reset", name="bob-chat", sample=True)
        before = len(self.ran("matrix.log"))
        with mock.patch.object(self.server.agent.owners, "_state", damaged):
            response = self.call(op="matrix_password_reset", account="bob-chat")
        self.assertFalse(response["ok"])
        self.assertNotIn("password-reset", json.dumps([c["argv"] for c in self.ran("matrix.log")[before:]]))

    def test_removing_someone_with_a_matrix_account_is_a_job_that_reports_what_was_not_confirmed(self):
        self.write_record(people={BOB: "bob-chat"})
        self.answer("haven-users-remove-start", changed=True, admin=False)
        for ok, state in ((False, "failed"), (True, "succeeded")):
            self.answer("haven-users-remove", ok=ok, error="matrix_not_erased", changed=True)
            job = self.wait_job(self.call(op="user_remove", user=BOB, typed="bob")["result"]["job"])
            self.assertEqual(job["state"], state)
            if not ok:
                self.assertIn("Finish removal", job["message"])
        argvs = [c["argv"] for c in self.ran()]
        self.assertEqual([a for a in argvs if "remove-start" in a or "remove" in a][-2:],
                         [["--by", OWNER, "remove-start", BOB, "bob"], ["--by", OWNER, "remove", BOB, "bob"]])

    def test_an_earlier_account_alone_still_makes_removal_a_job_and_untidy_records_are_said(self):
        self.write_record(people={})
        self.answer("haven-users-remove-start", changed=True, admin=False)
        self.answer("haven-users-remove", changed=True, untidy=True)
        with mock.patch.object(self.server.agent.owners, "_earlier", lambda: {BOB: ["bob-old"]}):
            job = self.wait_job(self.call(op="user_remove", user=BOB, typed="bob")["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertIn("could not be cleared yet", job["message"])

    def test_the_removal_plan_is_rebuilt_and_a_bad_one_is_refused(self):
        row = {"account": "bob-chat", "private": 1, "shared": 2, "files": 3}
        self.answer("haven-users-plan", accounts=[dict(row, exists=True, extra="x")], taken=None)
        self.assertEqual(self.call(op="user_remove_plan", user=BOB)["result"], {"accounts": [row], "taken": None})
        self.answer("haven-users-plan", accounts=[], taken="bob-old")
        self.assertEqual(self.call(op="user_remove_plan", user=BOB)["result"], {"accounts": [], "taken": "bob-old"})
        for broken in ({"accounts": [dict(row, private="many")]}, {"accounts": "bob-chat"}, {"taken": "<b>"}):
            self.answer("haven-users-plan", **broken)
            self.assertFalse(self.call(op="user_remove_plan", user=BOB)["ok"], broken)

    def test_the_matrix_page_does_not_unlock_a_disabled_persons_account(self):
        self.write_record(people={BOB: "bob-chat"})
        self.answer("matrix-admin-accounts", accounts=[
            {"name": "bob-chat", "display_name": "B", "kind": "person", "state": "disabled"}])
        with mock.patch.object(self.server.agent.owners, "_locks", lambda: {BOB: "bob-chat"}):
            response = self.call(op="matrix_account_update", account="bob-chat", enabled=True)
        self.assertFalse(response["ok"])
        self.assertIn("Users page", response["message"])

    def test_a_changed_matrix_link_is_read_and_answered_by_that_person_only(self):
        self.write_record(people={OWNER: "sam"})
        with mock.patch.object(self.server.agent.owners, "_relinks", lambda: {OWNER: "other", BOB: "bobs"}):
            self.assertEqual(self.call(op="matrix_link")["result"], {"account": "other", "current": "sam"})
        self.assertFalse(self.call(op="matrix_link_answer", accept=True)["ok"])      # which one did they see?
        job = self.wait_job(self.call(op="matrix_link_answer", accept=True, account="other")["result"]["job"])
        self.assertEqual(job["state"], "succeeded")
        self.assertEqual(self.ran()[-1]["argv"], ["answer-link", OWNER, "yes", "other", "--restart"])

    def test_invite_with_a_matrix_account_makes_it_and_links_it_to_that_person(self):
        result = self.call(op="user_invite", person="bob", role="user", matrix=True)["result"]
        self.assertEqual(result["matrix"], {"account": "bob", "made": True, "linked": True,
                                            "password": SECRET_PASSWORD})
        self.assertIn(["account-add", "bob", "--display-name=bob"], [c["argv"] for c in self.ran("matrix.log")])
        link = self.ran()[-1]
        self.assertEqual((link["tool"], link["argv"], link["lock"]),
                         ("persona-owner", ["link", "bob", "bob"], str(self.cfg.lock_path)))
        self.nothing_kept(SECRET_PASSWORD, "LINK-CANARY")

    def test_an_account_that_was_not_made_is_never_linked(self):
        for code, words in (("name_taken", "exists already, so nothing was linked"),
                            ("reserved_name", "was not made"), ("timeout", "may have been made")):
            with self.subTest(code=code):
                self.answer("matrix-admin-account-add", ok=False, error=code)
                result = self.call(op="user_invite", person="bob", role="user", matrix=True)["result"]
                self.assertEqual((result["link"], result["matrix"]["made"], result["matrix"]["linked"],
                                  result["matrix"]["account"]), (LINK, False, False, None))
                self.assertIn(words, result["matrix"]["message"])
        self.assertNotIn("persona-owner", [call["tool"] for call in self.ran()])

    def test_a_link_that_failed_still_shows_the_password_and_says_what_is_left(self):
        (self.scripts / "persona-owner-link.out").write_text("persona-owner: that account is another person's")
        result = self.call(op="user_invite", person="bob", role="user", matrix=True)["result"]["matrix"]
        self.assertEqual((result["made"], result["linked"], result["password"]), (True, False, SECRET_PASSWORD))
        self.assertIn("made but not linked: that account is another person's", result["message"])
        # Run again once the account is linked: nothing is made or linked a second time.
        self.answer("haven-users-invite", user=BOB, name="bob", sample=True, matrix="bob")
        before = len(self.calls(self.scripts / "matrix.log"))
        again = self.call(op="user_invite", person="bob", role="user", matrix=True)["result"]["matrix"]
        self.assertEqual((again["made"], again["linked"]), (False, True))
        self.assertEqual([c["argv"][0] for c in self.ran("matrix.log")[before:]], ["accounts"])

    def test_matrix_that_is_off_or_owners_not_assigned_stop_the_invite_before_anything(self):
        self.answer("matrix-admin-accounts", ok=False, error="matrix_off")
        self.assertIn("nothing was done", self.call(op="user_invite", person="bob", role="user",
                                                    matrix=True)["message"])
        self.answer("matrix-admin-accounts", accounts=[])
        self.cfg.owner_record.unlink()
        self.assertFalse(self.call(op="user_invite", person="bob", role="user", matrix=True)["ok"])
        self.assertEqual(self.calls(self.scripts / "users.log"), [])

    def test_changes_run_the_tool_under_the_lock_and_say_why_not(self):
        self.assertEqual(self.call(op="user_role", user=BOB, role="admin")["result"], {"done": True})
        self.assertEqual(self.call(op="user_enable", user=BOB)["result"], {"done": True})
        self.assertEqual(self.call(op="user_remove", user=BOB, typed="bob")["result"], {"done": True})
        self.assertEqual(self.commands(), [["role", BOB, "admin"], ["enable", BOB], ["remove", BOB, "bob"]])
        self.assertTrue(all(call["lock"] == str(self.cfg.lock_path) for call in self.ran()))
        for code in ("last_admin", "owns", "owner_of_haven", "not_admin"):
            self.answer("haven-users-remove", ok=False, error=code)
            response = self.call(op="user_remove", user=BOB, typed="bob")
            self.assertEqual((response["message"], self.audit_lines()[-1]["result"]),
                             (agent.USER_ERRORS[code], response["error"]))
        self.answer("haven-users-remove", ok=False, error="something else")
        self.assertEqual(self.call(op="user_remove", user=BOB, typed="bob")["message"], agent.USER_ERRORS["internal"])

    def test_disabling_restarts_the_apps_of_their_personas_only(self):
        self.persona("bobs", BOB)
        self.persona("idle", BOB, apps="")
        self.persona("theirs", OWNER)
        result = self.call(op="user_disable", user=BOB)["result"]
        job = self.wait_job(result["job"])
        self.assertEqual((job["state"], [step["name"] for step in job["steps"]]),
                         ("succeeded", ["restart bobs hermes", "restart bobs files"]))
        restarted = [line for line in self.calls() if line.startswith("persona-hermes.sh")]
        self.assertEqual(len(restarted), 2, restarted)
        self.assertIn(["disable", BOB], self.commands())

    def test_disabling_someone_without_running_apps_needs_no_job(self):
        self.persona("theirs", OWNER)
        self.assertEqual(self.call(op="user_disable", user=BOB)["result"], {"done": True})
        self.answer("haven-users-disable", ok=False, error="last_admin")
        self.persona("bobs", BOB)
        self.assertFalse(self.call(op="user_disable", user=BOB)["ok"])
        self.assertEqual(self.calls(), [])

    def test_linking_takes_the_name_from_the_login_server_and_shows_why_it_was_refused(self):
        self.assertEqual(self.call(op="user_link_matrix", user=BOB, account="sam")["result"], {"done": True})
        self.assertEqual(self.ran()[-1]["argv"], ["link", "bob", "sam"])
        (self.scripts / "persona-owner-link.out").write_text("persona-owner: that account is another person's")
        response = self.call(op="user_link_matrix", user=BOB, account="sam")
        self.assertEqual(response["message"], "Nothing was linked: that account is another person's.")
        self.assertEqual(self.call(op="user_link_matrix", user=CAROL, account="sam")["message"],
                         agent.USER_ERRORS["unknown_person"])

    def test_a_change_waits_for_no_other_change(self):
        lock = agent.try_lock(self.cfg.lock_path)
        try:
            for request in ({"op": "user_invite", "person": "bob", "role": "user"}, {"op": "user_disable", "user": BOB}):
                self.assertEqual(self.call(**request)["error"], "busy")
        finally:
            os.close(lock)
        self.assertEqual(self.calls(self.scripts / "users.log"), [])


class CapabilityTests(AgentTests):
    """#604: the agent serves the catalog, accepts only its ids and keeps a saved selection."""

    # Reuse the fixture only, not the parent's tests.
    vars().update({n: None for n in dir(AgentTests) if n.startswith("test_")})

    def setUp(self):
        super().setUp()
        for ident in ("finance-calc", "owl-retirement"):
            folder = self.cfg.app_dir / "hermes/capabilities" / ident
            folder.mkdir(parents=True)
            (folder / "capability.json").write_text(json.dumps(
                {"label": ident, "description": "d", "subject": "Finance", "network": "none", "command": ["x"]}))

    def test_catalog_ids_validation_and_keeping_the_selection(self):
        listed = agent.reviewed_capabilities(self.cfg)
        self.assertEqual(sorted(listed), ["finance-calc", "owl-retirement"])
        self.assertNotIn("command", listed["finance-calc"])
        check = agent.make_validators(self.cfg)["capabilities"]
        self.assertEqual(check(["finance-calc"]), ["finance-calc"])
        for bad in (["nope"], ["finance-calc", "finance-calc"], "finance-calc", ["../x"], [1]):
            with self.assertRaises(agent.Refused):
                check(bad)

    def test_other_changes_keep_the_selection_and_dropping_hermes_clears_it(self):
        saved = "PERSONA_CAPABILITIES=finance-calc\n"
        head = "PERSONA_ID=alpha\n"
        for request, expected in (
                ({"op": "set_internet", "internet": False}, "PERSONA_APPS=hermes,files\nPERSONA_INTERNET=false\n" + saved),
                ({"op": "set_apps", "apps": ["hermes"]}, "PERSONA_APPS=hermes\nPERSONA_INTERNET=true\n" + saved),
                ({"op": "disable_persona"}, "PERSONA_APPS=\nPERSONA_INTERNET=true\n" + saved),
                ({"op": "set_apps", "apps": ["files"]}, "PERSONA_APPS=files\nPERSONA_INTERNET=true\n"),
                ({"op": "set_apps", "apps": ["hermes"], "capabilities": []},
                 "PERSONA_APPS=hermes\nPERSONA_INTERNET=true\n")):
            with self.subTest(request=request):
                path = self.declare("alpha", head + "PERSONA_APPS=hermes,files\nPERSONA_INTERNET=true\n" + saved)
                response = self.call(persona="alpha", **request)
                self.assertTrue(response["ok"], response)
                self.wait_job(response["result"]["job"])
                self.assertEqual(path.read_text(), head + expected)
        response = self.call(op="set_apps", persona="alpha", apps=["files"], capabilities=["finance-calc"])
        self.assertEqual(response["error"], "invalid_field")


# persona-owner.py as the agent runs it, with the test's paths, lock, people and no Kanidm or Matrix.
OWNER_TOOL = """import importlib.util, os, sys
os.environ.update(HAVEN_OWNER_TEST="1", HAVEN_OWNER_STATE={state!r}, HAVEN_OWNER_MAP={map!r},
                  HAVEN_PERSONA_DECLARATIONS={declarations!r})
spec = importlib.util.spec_from_file_location("owner_tool", {real!r})
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)
load = tool._load_module
def patched(name, file):
    module = load(name, file)
    if file == "haven-secrets.py":
        module.APPLY_LOCK = {lock!r}
    return module
tool._load_module = patched
tool._settings = lambda: {{"data": {data!r}, "domain": "example.test", "base": "0"}}
tool._person = lambda name: ({people!r}[name], {{"haven_users"}})
tool._release_matrix = lambda persona, restart: None
sys.exit(tool._main(sys.argv[1:]))
"""

BOBS, OLD_BOB = "bobs", "oldbob-20270101T000000Z"
OWNERS_PERSONA, OLD_OWNER = "theirs", "oldowner-20270101T000000Z"


class RoleTests(AgentTests):
    """ADR-0016 (#686): a rule for every operation and role, and what a standard user can learn."""

    vars().update({n: None for n in dir(AgentTests) if n.startswith("test_")})

    def setUp(self):
        super().setUp()
        (self.scripts / "haven-users.py").write_text(FAKE_USERS)
        (self.scripts / "persona-owner.py").write_text(OWNER_TOOL.format(
            state=str(self.cfg.owner_record), map=str(self.root / "access/map.json"), declarations=str(self.decl),
            real=str(HERE.parents[1] / "scripts/persona-owner.py"), lock=str(self.cfg.lock_path),
            data=str(self.root / "data"), people={"bob": BOB, "carol": CAROL}))
        self.persona(BOBS, BOB)
        self.persona(OWNERS_PERSONA, OWNER)
        self.archive(OLD_BOB, BOB)
        self.archive(OLD_OWNER, OWNER)

    def persona(self, name, owner, apps="hermes,files", internet="true"):
        return self.declare(name, f"PERSONA_ID={name}\nPERSONA_APPS={apps}\nPERSONA_INTERNET={internet}\n"
                            + (f"PERSONA_OWNER={owner}\n" if owner else ""), mode=0o600)

    def archive(self, name, owner):
        persona = name.rsplit("-", 1)[0]
        folder = self.root / "data/persona-archive" / name
        folder.mkdir(parents=True, mode=0o700)
        path = folder / f"{persona}.env"
        path.write_text(f"PERSONA_ID={persona}\nPERSONA_APPS=\nPERSONA_OWNER={owner}\n")
        path.chmod(0o600)
        listed = self.scripts / "list.out"
        with listed.open("a") as out:
            out.write(f"{name}\t{persona}\t2027-01-01T00:00:00Z\t10\tno\n")

    def finish(self, response):
        self.assertTrue(response["ok"], response)
        return self.wait_job(response["result"]["job"])

    def outcome(self, caller, op, args):
        try:
            self.server.agent.authorize(caller, op, args)
        except agent.Refused as refused:
            return refused.args[0]
        return "ok"

    # One row per operation. The letters are, in order: root on the command line, an admin who does not own
    # the target, an admin who does, its owner as a standard user, another standard user.
    # o allowed, f "forbidden", n "not found".
    TABLE = {
        "list": ({}, "ooooo"), "list_names": ({}, "ooooo"), "catalog": ({}, "ooooo"), "status": ({"persona": BOBS}, "oooon"),
        "job": ({"id": None}, "oooon"), "list_archives": ({}, "ooooo"),
        "create_persona": ({"persona": "fresh", "apps": ["hermes"], "internet": True}, "ooooo"),
        "restore_persona": ({"archive": OLD_BOB}, "oooon"),
        "set_apps": ({"persona": BOBS, "apps": ["hermes"]}, "oooon"),
        "set_internet": ({"persona": BOBS, "internet": False}, "oooon"),
        "enable_persona": ({"persona": BOBS, "apps": ["hermes"]}, "oooon"),
        "disable_persona": ({"personas": [BOBS]}, "oooon"),
        "archive_persona": ({"persona": BOBS, "confirm": BOBS}, "oooon"),
        "delete_persona": ({"archives": [OLD_BOB], "confirm_archives": [OLD_BOB]}, "oooon"),
        "app_credential_reveal": ({"persona": BOBS, "app": "files"}, "ofoon"),
        "app_credential_set": ({"persona": BOBS, "app": "files", "password": "A" * 32}, "ofoon"),
        "app_credential_reset": ({"persona": BOBS, "app": "files"}, "ofoon"),
        "matrix_profiles": ({"persona": BOBS}, "oooon"), "matrix_cleanups": ({}, "ooooo"),
        "matrix_profile_connect": ({"persona": BOBS, "profile": "default", "account": "a"}, "oooon"),
        "matrix_profile_disconnect": ({"persona": BOBS, "profile": "default"}, "oooon"),
        "matrix_profile_remove": ({"persona": BOBS, "profile": "default", "confirm_account": "a"}, "oooon"),
        "matrix_profile_code": ({"persona": BOBS, "profile": "default"}, "ofoon"),
        "grant_access": ({"persona": BOBS, "hours": 1}, "ffoon"),
        "end_access": ({"persona": BOBS}, "ofoon"),
        "accept_move": ({"persona": BOBS, "confirm": BOBS}, "ffoon"),
        "matrix_link": ({}, "fooff"), "matrix_link_answer": ({"accept": False, "account": "sam"}, "fooff"),
    }
    ADMIN_ONLY = (
        "set_persona_limit", "doctor", "deploy_status", "deploy_log", "backup_status", "backup_run",
        "reapply_routes", "encryption_status", "enable_persona_encryption", "encrypt_persona",
        "remove_persona_plaintext", "secrets_list", "secrets_check", "secrets_test", "secret_set",
        "github_token_set", "secret_rotate", "secret_policy_set", "key_reminder_set", "key_reminder_done",
        "cloudflare_rotate", "rotate_all_keys", "matrix_status", "matrix_accounts", "matrix_devices",
        "matrix_account_create", "matrix_password_reset", "matrix_account_update", "matrix_device_remove",
        "matrix_account_remove", "matrix_restart", "matrix_groups", "matrix_group_create", "matrix_group_members",
        "matrix_group_delete", "users", "user_remove_plan", "user_invite", "user_reset", "user_role", "user_disable", "user_enable",
        "user_remove", "user_link_matrix")

    def table(self):
        return dict(self.TABLE, **{op: ({"persona": BOBS}, "oooff") for op in self.ADMIN_ONLY})

    def test_every_operation_has_a_rule_for_every_role(self):
        table = self.table()
        # A new operation fails here until it has a rule in the agent and a row in this test.
        self.assertEqual(set(agent.OPERATIONS), set(agent.RULES))
        self.assertEqual(set(agent.OPERATIONS), set(table))
        self.write_record(people={BOB: "bob-chat", CAROL: "carol-chat"})
        job = self.server.agent.jobs.create("set_apps", {"persona": BOBS}, [], by=ADMIN, owners=[(BOBS, BOB)])
        callers = (agent.Caller("cli", None), agent.Caller("admin", ADMIN), agent.Caller("admin", BOB),
                   agent.Caller("user", BOB), agent.Caller("user", CAROL))
        for op, (args, expected) in table.items():
            if op == "job":
                args = {"id": job["id"]}
            for caller, letter in zip(callers, expected):
                with self.subTest(op=op, caller=caller):
                    want = {"o": "ok", "f": "forbidden", "n": "not_found"}[letter]
                    self.assertEqual(self.outcome(caller, op, args), want)

    def test_an_operation_without_a_rule_is_refused_on_the_web_only(self):
        rules = dict(agent.RULES)
        del rules["catalog"]
        with mock.patch.object(agent, "RULES", rules):
            self.assertEqual(self.call(op="catalog")["error"], "forbidden")
            self.assertEqual(self.as_user(BOB, op="catalog")["error"], "forbidden")
            self.cfg.cli_uid = os.getuid()
            self.assertTrue(self.call(op="catalog")["ok"])

    def test_another_persons_persona_looks_like_one_that_does_not_exist(self):
        self.write_record(people={BOB: "bob-chat"})
        before = {p.name: p.read_text() for p in self.decl.iterdir()}
        ghost = {BOBS: "ghost", OWNERS_PERSONA: "ghost", OLD_BOB: "ghost-20270101T000000Z",
                 OLD_OWNER: "ghost-20270101T000000Z"}

        def swapped(value, names):
            if isinstance(value, list):
                return [swapped(item, names) for item in value]
            return names.get(value, value) if isinstance(value, str) else value

        for op, (args, _) in self.TABLE.items():
            if not {"persona", "personas", "archive", "archives"} & set(args) or op == "create_persona":
                continue
            theirs = {k: swapped(v, {BOBS: OWNERS_PERSONA, OLD_BOB: OLD_OWNER}) for k, v in args.items()}
            absent = {k: swapped(v, ghost) for k, v in theirs.items()}
            with self.subTest(op=op):
                first = self.as_user(BOB, op=op, **theirs)
                self.assertEqual(first, self.as_user(BOB, op=op, **absent))
                self.assertEqual(first["error"], "not_found")
        # A batch that names one of theirs does nothing at all, and an admin-only operation says so.
        self.assertEqual(self.as_user(BOB, op="disable_persona", personas=[BOBS, OWNERS_PERSONA])["error"], "not_found")
        self.assertEqual(self.as_user(BOB, op="doctor")["error"], "forbidden")
        self.assertEqual({p.name: p.read_text() for p in self.decl.iterdir()}, before)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.server.agent.jobs._jobs, {})

    def test_a_standard_user_sees_only_their_own(self):
        listed = self.as_user(BOB, op="list")["result"]["personas"]
        self.assertEqual([p["persona"] for p in listed], [BOBS])
        self.assertEqual([p["persona"] for p in self.call(op="list")["result"]["personas"]], [BOBS, OWNERS_PERSONA])
        self.assertEqual([a["archive"] for a in self.as_user(BOB, op="list_archives")["result"]["archives"]], [OLD_BOB])
        self.persona("unowned", None)
        self.assertEqual(self.as_user(BOB, op="status", persona="unowned")["error"], "not_found")
        self.assertEqual([p["persona"] for p in self.as_user(CAROL, op="list")["result"]["personas"]], [])
        # Nothing was read about the others for a standard user.
        self.assertNotIn(OWNERS_PERSONA, json.dumps(self.as_user(BOB, op="list")))

    def test_jobs_follow_the_owner_and_a_reused_name_shows_no_old_job(self):
        mine = self.call(op="set_internet", persona=BOBS, internet=False)      # an admin, on Bob's persona
        self.finish(mine)
        job = mine["result"]["job"]
        theirs = self.call(op="set_internet", persona=OWNERS_PERSONA, internet=False)
        self.finish(theirs)
        self.assertTrue(self.as_user(BOB, op="job", id=job)["ok"])
        self.assertEqual(self.as_user(CAROL, op="job", id=job)["error"], "not_found")
        unknown = self.as_user(BOB, op="job", id="0" * 32)
        self.assertEqual(self.as_user(BOB, op="job", id=theirs["result"]["job"]), unknown)
        self.assertEqual(self.as_user(BOB, op="status", persona=BOBS)["result"]["last_apply"]["id"], job)
        # The name passes to another person: neither the old job nor its output follows it.
        self.persona(BOBS, CAROL)
        self.assertEqual(self.as_user(BOB, op="job", id=job)["error"], "not_found")
        self.assertIsNone(self.as_user(CAROL, op="status", persona=BOBS)["result"]["last_apply"])
        self.assertEqual(self.as_user(CAROL, op="job", id=job)["error"], "not_found")
        # A batch over one name's archives of two people is nobody's alone.
        self.archive("oldbob-20270102T000000Z", CAROL)
        names = ["oldbob-20270102T000000Z", OLD_BOB]
        batch = self.call(op="delete_persona", archives=names, confirm_archives=names)["result"]["job"]
        self.wait_job(batch)
        for who in (BOB, CAROL):
            self.assertEqual(self.as_user(who, op="job", id=batch)["error"], "not_found")

    def test_a_standard_users_limits(self):
        def create(name, user=BOB, **more):
            request = dict({"op": "create_persona", "persona": name, "apps": ["hermes"], "internet": True}, **more)
            return self.as_user(user, **request)

        for internet in ("lan", "tailscale"):
            self.assertEqual(create("two", internet=internet)["error"], "forbidden")
            self.assertEqual(self.as_user(BOB, op="set_internet", persona=BOBS, internet=internet)["error"],
                             "forbidden")
        self.assertEqual(self.as_user(BOB, op="delete_persona", persona=BOBS, confirm=BOBS,
                                      remove_from_backups=True)["error"], "forbidden")
        self.finish(self.as_user(BOB, op="set_internet", persona=BOBS, internet=False))
        self.finish(create("two"))
        self.assertTrue((self.decl / "two.env").read_text().endswith(f"PERSONA_OWNER={BOB}\n"))
        self.finish(create("three"))
        self.finish(self.as_user(BOB, op="disable_persona", persona="three"))      # disabled still counts
        self.assertEqual(create("four")["error"], "limit")
        self.assertEqual(self.as_user(BOB, op="restore_persona", archive=OLD_BOB)["error"], "limit")
        self.assertFalse((self.decl / "four.env").exists())
        self.assertEqual(self.as_user(BOB, op="set_persona_limit", user=BOB, max_personas=9)["error"], "forbidden")
        self.assertEqual(self.call(op="set_persona_limit", user=BOB, max_personas=21)["error"], "invalid_field")
        self.assertTrue(self.call(op="set_persona_limit", user=BOB, max_personas=4)["ok"])
        self.finish(create("four"))
        self.assertEqual(create("five")["error"], "limit")
        # Admins have no limit.
        for name in ("a", "b", "c"):
            self.finish(self.call(op="create_persona", persona=name, apps=["hermes"], internet="lan"))
        (self.cfg.owner_record.parent / "limits.json").write_text("{damaged")
        self.assertEqual(create("five")["error"], "failed")

    def test_a_name_stays_with_the_owner_of_its_archives_and_stored_keys(self):
        request = {"op": "create_persona", "apps": ["hermes"], "internet": True}
        live = self.as_user(CAROL, persona=BOBS, **request)
        self.assertEqual(live["error"], "exists")
        # An archived name answers as a live one does, and an admin cannot take it over either.
        self.assertEqual(self.as_user(CAROL, persona="oldbob", **request), live)
        self.assertEqual(self.call(persona="oldbob", **request)["error"], "exists")
        self.cfg.secrets_dir.mkdir(mode=0o700)
        (self.cfg.secrets_dir / "github-persona-gone.secret").write_text("x")
        self.assertEqual(self.as_user(CAROL, persona="gone", **request), live)
        self.assertEqual(self.calls(), [])
        self.finish(self.call(persona="oldowner", **request))      # their own archive's name
        # Two people's archives of one name, as after a move: no restore may pick up the other's stored key.
        self.archive("oldowner-20270102T000000Z", BOB)
        (self.decl / "oldowner.env").unlink()
        (self.cfg.secrets_dir / "github-persona-oldowner.secret").write_text("x")
        self.assertEqual(self.call(op="restore_persona", archive=OLD_OWNER)["error"], "exists")
        self.assertEqual(self.as_user(BOB, op="restore_persona", archive="oldowner-20270102T000000Z")["error"], "exists")
        (self.cfg.secrets_dir / "github-persona-oldowner.secret").unlink()
        self.finish(self.call(op="restore_persona", archive=OLD_OWNER))

    def test_list_and_status_tell_the_console_whose_each_persona_is(self):
        def access(who, role, **request):
            result = self.as_user(who, role, **request)["result"]
            self.assertEqual(result.get("viewer"), {"role": role} if request["op"] == "list" else None)
            rows = result.get("personas", [result])
            return {row["persona"]: row["access"] for row in rows}

        self.assertEqual(access(ADMIN, "admin", op="list")[BOBS], {"yours": False})
        self.assertEqual(access(BOB, "user", op="list"), {BOBS: {"yours": True}})
        self.assertTrue(self.as_user(BOB, op="grant_access", persona=BOBS, hours=2)["ok"])
        self.assertEqual(self.as_user(ADMIN, "admin", op="catalog")["result"]["viewer"], {"role": "admin"})
        record = json.loads(self.cfg.owner_record.read_text())
        record["moves"][BOBS] = {"from": BOB, "to": CAROL, "name": "carol"}
        self.write_record(**record)
        until = record["grants"][BOBS]["until"]
        # The running grant is for every admin to see; the proposed move for the owner alone.
        self.assertEqual(access(ADMIN, "admin", op="status", persona=BOBS),
                         {BOBS: {"yours": False, "grant_until": until}})
        # This host has no folder for the auth service's record: that is "could not be read", not nobody.
        self.assertEqual(access(BOB, "user", op="status", persona=BOBS),
                         {BOBS: {"yours": True, "grant_until": until, "move_to": "carol", "opened": None}})
        # Root on the command line is nobody's viewer, and its answers are as before.
        self.cfg.cli_uid = os.getuid()
        listed = self.send({"op": "list"})["result"]
        self.assertNotIn("viewer", listed)
        self.assertFalse([row for row in listed["personas"] if "access" in row])

    def test_the_owner_alone_is_told_which_admins_opened_it_on_this_grant(self):
        self.assertTrue(self.as_user(BOB, op="grant_access", persona=BOBS, hours=2)["ok"])
        until = json.loads(self.cfg.owner_record.read_text())["grants"][BOBS]["until"]
        folder = self.cfg.data_dir / "events" / "auth"
        folder.mkdir(parents=True)
        log = agent.haven_log

        def opened(who=BOB, role="user"):
            result = self.as_user(who, role, op="status", persona=BOBS)["result"]
            return result["access"].get("opened", "absent")

        def write(account, when, persona=BOBS, grant=until, event="grant_opened", directory=folder):
            log._write(str(directory), event, "success", when=when, persona=persona, account=account,
                       grant_until=str(grant))

        self.assertEqual(opened(), [])
        now = int(time.time())
        write("ann", now - 60)
        write("ann", now - 30)
        write('<b>"x', now - 20)
        write("old", now - 90, grant=until - 1)                  # an earlier grant
        write("other", now - 90, persona=OWNERS_PERSONA)
        write("signin", now - 90, event="haven_sign_in")
        other = self.cfg.data_dir / "events" / "kanidm"
        other.mkdir()
        write("forged", now, directory=other)                    # only the auth service's folder counts
        stamp = lambda when: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))
        expected = [{"account": "unknown account", "time": stamp(now - 20)}, {"account": "ann", "time": stamp(now - 30)}]
        self.assertEqual(opened(), expected)
        self.assertEqual(opened(ADMIN, "admin"), "absent")
        os.replace(folder / "events.jsonl", folder / "events.jsonl.1")      # rotated during the grant
        write("cat", now - 10)
        self.assertEqual([row["account"] for row in opened()], ["cat", "unknown account", "ann"])
        # The mark survives the reader's own rotation, by size.
        with mock.patch.object(log, "_MAX_BYTES", 1):
            write("dee", now)
        self.assertEqual([row["account"] for row in opened()], ["dee", "cat"])
        for number in range(40):
            write("a%02d" % number, now + number)
        self.assertEqual(len(opened()), agent.MAX_OPENED)
        (folder / "events.jsonl.1").unlink()
        (folder / "events.jsonl.1").mkdir()                      # not a file: never "nobody"
        self.assertIsNone(opened())
        (folder / "events.jsonl.1").rmdir()
        (folder / "events.jsonl.1").symlink_to(folder / "events.jsonl")
        self.assertIsNone(opened())

    def test_only_the_owner_grants_and_the_grant_is_used_ended_and_never_renewed(self):
        directory = self.credential_persona()      # "test", owned by OWNER
        reveal = {"op": "app_credential_reveal", "persona": "test", "app": "files"}

        def admin(**request):
            return self.as_user(ADMIN, "admin", **request)

        self.assertEqual(admin(**reveal)["error"], "forbidden")
        self.assertEqual(admin(op="grant_access", persona="test", hours=1)["error"], "forbidden")
        for hours in (0, 25, 48, "24", True, 1.5):
            self.assertEqual(self.call(op="grant_access", persona="test", hours=hours)["error"], "invalid_field")
        self.cfg.cli_uid = os.getuid()
        self.assertEqual(self.call(op="grant_access", persona="test", hours=1)["error"], "forbidden")
        self.cfg.cli_uid = -1
        self.assertTrue(self.call(op="grant_access", persona="test", hours=24)["ok"])
        grant = json.loads(self.cfg.owner_record.read_text())["grants"]["test"]
        self.assertEqual((grant["by"], grant["until"] - grant["from"]), (OWNER, 86400))
        hosts = json.loads((self.root / "access/map.json").read_text())["hosts"]
        self.assertEqual(hosts["test-files.example.test"]["grant"], {"until": grant["until"]})
        self.assertEqual(admin(**reveal)["result"], {"password": self.OLD})
        self.assertTrue(self.audit_lines()[-1]["grant"])
        # Using it changes nothing about its end, and Matrix pairing is still the owner's.
        self.assertEqual(json.loads(self.cfg.owner_record.read_text())["grants"]["test"], grant)
        self.assertEqual(admin(op="matrix_profile_code", persona="test", profile="default")["error"], "forbidden")
        self.assertEqual(admin(op="grant_access", persona="test", hours=24)["error"], "forbidden")
        self.assertEqual(admin(op="end_access", persona="test")["error"], "forbidden")
        self.assertEqual(self.as_user(BOB, **reveal)["error"], "not_found")
        self.assertTrue(self.call(op="end_access", persona="test")["ok"])
        self.assertEqual(admin(**reveal)["error"], "forbidden")
        # A grant that has ended, or claims more than 24 hours, opens nothing.
        now = int(time.time())
        for row in ({"by": OWNER, "from": now - 90000, "until": now - 1},
                    {"by": OWNER, "from": now, "until": now + 86401}, {"by": ADMIN, "from": now, "until": now + 60}):
            self.write_record(grants={"test": row})
            self.assertEqual(admin(**reveal)["error"], "forbidden", row)
        self.assertEqual((directory / "files-admin-password").read_text(), self.OLD + "\n")

    def test_the_owner_accepts_a_move(self):
        accept = {"op": "accept_move", "persona": BOBS, "confirm": BOBS}
        self.assertEqual(self.as_user(BOB, **accept)["error"], "conflict")
        self.write_record(moves={BOBS: {"from": BOB, "to": CAROL, "name": "carol"}})
        self.assertEqual(self.call(**accept)["error"], "forbidden")
        self.assertEqual(self.as_user(CAROL, **accept)["error"], "not_found")
        response = self.as_user(BOB, **accept)
        self.assertTrue(response["ok"], response)
        for _ in range(100):      # the starter may follow it even once the persona is no longer theirs
            job = self.as_user(BOB, op="job", id=response["result"]["job"])["result"]
            if job["state"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual(job["state"], "succeeded", job)
        self.assertTrue((self.decl / f"{BOBS}.env").read_text().endswith(f"PERSONA_OWNER={CAROL}\n"))
        self.assertEqual(self.as_user(BOB, op="status", persona=BOBS)["error"], "not_found")
        self.assertTrue(self.as_user(CAROL, op="status", persona=BOBS)["ok"])

    def test_an_owner_that_changes_between_check_and_action_stops_it(self):
        real_lock = agent.try_lock

        def moved_first(path):
            self.persona(BOBS, CAROL)      # a move that finished just before this request got the lock
            return real_lock(path)

        for request in ({"op": "set_internet", "internet": False}, {"op": "app_credential_reset", "app": "files"},
                        {"op": "matrix_profile_code", "profile": "default"}, {"op": "end_access"}):
            with self.subTest(request=request):
                self.write_record(people={BOB: "bob-chat"})
                self.persona(BOBS, BOB)
                with mock.patch.object(agent, "try_lock", moved_first):
                    self.assertEqual(self.as_user(BOB, persona=BOBS, **request)["error"], "not_found")
                self.assertEqual(self.calls(), [])

        def moved_while_reading(cfg, persona):
            self.persona(BOBS, CAROL)
            return "S" * 32

        self.persona(BOBS, BOB)
        with mock.patch.object(agent, "read_password_record", moved_while_reading):
            response = self.as_user(BOB, op="app_credential_reveal", persona=BOBS, app="files")
        self.assertEqual(response["error"], "not_found")
        self.assertNotIn("S" * 32, json.dumps(response))

    def test_matrix_for_a_standard_user(self):
        self.matrix_setup()
        self.persona("alpha", BOB)
        listing = {"op": "matrix_profiles"}
        self.assertEqual(self.as_user(BOB, **listing)["error"], "forbidden")      # no linked account yet
        self.write_record(people={BOB: "bob-chat"})
        self.matrix_answer("persona-matrix-list", profiles=[{"profile": "default", "account": "alpha",
                                                             "state": "connected"}])
        self.assertEqual([p["persona"] for p in self.as_user(BOB, **listing)["result"]["personas"]], ["alpha", BOBS])
        def unfinished(cfg):
            return {"state": "ok", "truncated": False, "open": [
                {"name": "alpha", "what": "lock", "reason": "waiting"},
                {"name": "secretagent", "what": "cleanup", "reason": "waiting"}]}

        with mock.patch.object(agent, "matrix_cleanups", unfinished):
            self.assertEqual([r["name"] for r in self.as_user(BOB, op="matrix_cleanups")["result"]["open"]], ["alpha"])
            self.assertEqual(len(self.call(op="matrix_cleanups")["result"]["open"]), 2)

    def test_only_the_owner_of_haven_moves_their_matrix_mark(self):
        args = {"account": "someone", "owner": True}
        self.assertEqual(self.outcome(agent.Caller("admin", ADMIN), "matrix_account_update", args), "forbidden")
        self.assertEqual(self.outcome(agent.Caller("admin", OWNER), "matrix_account_update", args), "ok")
        self.assertEqual(self.outcome(agent.Caller("cli", None), "matrix_account_update", args), "ok")

    def test_the_command_line_client_sets_limits_and_ends_access(self):
        self.cfg.cli_uid = os.getuid()
        for argv in (["limit", BOB, "5"], ["end-access", BOBS]):
            result = subprocess.run(
                [sys.executable, "-IB", str(HERE / "haven-admin"), "--socket", str(self.cfg.socket_path), *argv],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads((self.cfg.owner_record.parent / "limits.json").read_text()), {BOB: 5})

    # the statement --------------------------------------------------------

    def test_the_web_needs_a_good_statement_and_the_command_line_none(self):
        other, _ = make_key(self.root, "other")
        good = self.statement()
        head, signature = good.split(".")
        forged = head + "." + signature[:10] + ("A" if signature[10] != "A" else "B") + signature[11:]
        bad = {"none": None, "empty": "", "not one": "x.y", "another key": sign(other, OWNER),
               "altered": forged, "expired": self.statement(issued=int(time.time()) - 61),
               "from the future": self.statement(issued=int(time.time()) + 30),
               "too long-lived": self.statement(seconds=3600), "another purpose": self.statement(purpose="files"),
               "another role": self.statement(role="root")}
        for label, identity in bad.items():
            with self.subTest(label):
                request = {"op": "set_internet", "persona": BOBS, "internet": False}
                if identity is not None:
                    request["identity"] = identity
                # No field says who the caller is: only the socket's peer credentials do.
                self.assertEqual(self.send(request)["error"], "sign_in")
                self.assertEqual(self.send(dict(request, interface="cli"))["error"], "bad_request")
        self.assertEqual(self.send({"op": "list", "identity": 7})["error"], "bad_request")
        self.assertEqual(self.send({"op": "list", "identity": "a" * 2000})["error"], "bad_request")
        self.assertEqual(self.calls(), [])
        # A clock a few seconds off is accepted.
        self.assertTrue(self.send({"op": "list", "identity": self.statement(issued=int(time.time()) + 3)})["ok"])
        self.cfg.cli_uid = os.getuid()
        self.assertTrue(self.send({"op": "list"})["ok"])
        self.assertEqual((self.audit_lines()[-1]["role"], self.audit_lines()[-1]["user"]), ("cli", None))

    def test_in_production_only_uid_0_is_the_command_line(self):
        cfg = agent.Config("/app", "/decl", "/s/sock", "/s/audit", "/s/lock", admin_uid=1000)
        self.assertEqual(cfg.cli_uid, 0)
        self.assertEqual((str(cfg.statement_key), str(cfg.owner_record)),
                         ("/etc/haven/statement/console.pub", "/etc/haven/owners/state.json"))

    def test_a_new_key_takes_over_at_once(self):
        old = self.statement()
        self.private, _ = make_key(self.root)      # the auth service restarted
        self.assertEqual(self.send({"op": "list", "identity": old})["error"], "sign_in")
        self.assertTrue(self.call(op="list")["ok"])

    def test_without_a_recorded_owner_the_message_names_the_command(self):
        self.cfg.owner_record.unlink()
        response = self.send({"op": "list"})
        self.assertEqual(response["error"], "sign_in")
        self.assertIn("persona-owner.py assign NAME", response["message"])

    def test_the_audit_log_names_the_user_and_never_the_statement(self):
        identity = self.statement(BOB, "user")
        self.assertTrue(self.send({"op": "list", "identity": identity})["ok"])
        self.finish(self.send({"op": "set_internet", "persona": BOBS, "internet": False, "identity": identity}))
        lines = [line for line in self.audit_lines() if line["op"] != "job"]      # the helper polls as the owner
        self.assertGreaterEqual(len(lines), 3)
        for line in lines:
            self.assertEqual((line["user"], line["role"]), (BOB, "user"), line)
        written = self.cfg.audit_log.read_text() + json.dumps(list(self.server.agent.jobs._jobs.values()))
        for part in (identity, identity.split(".")[0], identity.split(".")[1]):
            self.assertNotIn(part, written)


# One `docker ps` answers for every persona (#713). The fake knows both the old question, one persona's
# containers by service, and the new one with the project label, so `ListTests` states what `list` answered
# before as well as now.
LIST_CONTAINERS = [("haven-persona-alpha", "hermes", "running"), ("haven-persona-alpha", "files", "exited"),
                   ("haven-persona-alpha-b", "hermes", "paused"), ("haven-persona-beta", "hermes", "exited"),
                   ("haven-persona-broken", "hermes", "running"), ("haven-persona-slow", "files", "restarting"),
                   ("haven-persona-ghost", "hermes", "running"), ("elsewhere", "hermes", "running")]
LIST_DOCKER = """#!/usr/bin/env python3
import json, os, sys
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "docker.log"), "a") as log:
    log.write(" ".join(sys.argv[1:]).replace(chr(10), " ") + chr(10))
label = sys.argv[sys.argv.index("--filter") + 1].split("=", 2)
for project, service, state in %r:
    if len(label) == 3 and project != label[2]:
        continue
    if "json" in sys.argv[-1]:
        print(json.dumps(project), json.dumps(service), state, sep=chr(9))
    else:
        print(service, state, sep=chr(9))
""" % (LIST_CONTAINERS,)
LIST_PROVISION = """#!/bin/sh
here="$(dirname "$0")"
id="$(sed -n '1s/^PERSONA_ID=//p')"
echo "$id" >> "$here/checks.log"
[ "$id" = broken ] && exit 3
[ "$id" = slow ] && exec sleep 60
echo "persona=$id uid=901 gid=901 apps=hermes,files internet=true data_dir=/srv/haven"
"""


class ListTests(AgentTests):
    """#713: `list` answers as it did with one `docker ps` and checks side by side; `list_names` starts
    no program."""

    vars().update({n: None for n in dir(AgentTests) if n.startswith("test_")})

    # name: (owner, apps)
    PERSONAS = {"alpha": (BOB, "hermes,files"), "alpha-b": (CAROL, "hermes"), "bare": (BOB, "hermes"),
                "beta": (OWNER, ""), "broken": (BOB, "hermes"), "loose": (BOB, "hermes"),
                "slow": (OWNER, "hermes")}

    def setUp(self):
        super().setUp()
        for path, text in ((self.root / "docker", LIST_DOCKER),
                           (self.scripts / "provision-persona.sh", LIST_PROVISION)):
            path.write_text(text)
            path.chmod(0o755)
        for name, (owner, apps) in self.PERSONAS.items():
            self.declare(name, f"PERSONA_ID={name}\nPERSONA_APPS={apps}\nPERSONA_INTERNET=true\n"
                         f"PERSONA_OWNER={owner}\n", mode=0o600)
        (self.decl / "loose.env").chmod(0o666)       # not trusted: an error entry, and nobody's

    def entry(self, name, identity, containers):
        apps = [a for a in self.PERSONAS[name][1].split(",") if a]
        routes = [{"app": a, "host": f"{name}-{a}"} for a in ("hermes", "files")] if identity == "verified" else []
        return {"persona": name, "apps": apps, "internet": True, "network": "internet", "capabilities": [],
                "enabled": bool(apps), "identity": identity, "routes": routes, "containers": containers,
                "backup": "unknown", "last_apply": None}

    def expected(self):
        return [self.entry("alpha", "verified", {"hermes": "running", "files": "exited"}),
                self.entry("alpha-b", "verified", {"hermes": "paused"}),
                self.entry("bare", "verified", {}),
                self.entry("beta", "disabled", {"hermes": "exited"}),
                self.entry("broken", "failed", {"hermes": "running"}),
                {"persona": "loose", "error": "The declaration must be a root-controlled regular file."},
                self.entry("slow", "failed", {"files": "restarting"})]

    def callers(self):
        """(label, ask, role shown, names seen, owner ID) for root on the command line and each web role."""
        everyone = sorted(self.PERSONAS)

        def cli(**request):
            with mock.patch.object(self.cfg, "cli_uid", os.getuid()):
                return self.send(request)
        return [("cli", cli, None, everyone, None),
                ("admin", lambda **r: self.as_user(ADMIN, "admin", **r), "admin", everyone, ADMIN),
                ("owner", self.call, "admin", everyone, OWNER),
                ("user", lambda **r: self.as_user(BOB, **r), "user", ["alpha", "bare", "broken"], BOB),
                ("other user", lambda **r: self.as_user(CAROL, **r), "user", ["alpha-b"], CAROL)]

    def whose(self, name, user):
        return name != "loose" and self.PERSONAS[name][0] == user

    def test_the_full_list_answers_as_before_for_every_role(self):
        with mock.patch.object(agent, "READ_TIMEOUT", 3):
            for label, ask, role, names, user in self.callers():
                with self.subTest(caller=label):
                    want = [e for e in self.expected() if e["persona"] in names]
                    if role:
                        want = [e if "error" in e else dict(e, access={"yours": self.whose(e["persona"], user)})
                                for e in want]
                    result = ask(op="list")["result"]
                    self.assertEqual(result, dict({"viewer": {"role": role}} if role else {}, personas=want))

    def test_a_full_list_asks_docker_once(self):
        with mock.patch.object(agent, "READ_TIMEOUT", 3):
            self.assertTrue(self.call(op="list")["ok"])
        self.assertEqual(len(self.calls(self.root / "docker.log")), 1)
        # Each enabled, readable persona is still checked itself.
        self.assertEqual(sorted(self.calls(self.scripts / "checks.log")),
                         ["alpha", "alpha-b", "bare", "broken", "slow"])

    def test_a_failed_docker_ps_is_unknown_for_every_persona(self):
        (self.root / "docker").write_text("#!/bin/sh\nexit 1\n")
        with mock.patch.object(agent, "READ_TIMEOUT", 3):
            rows = self.call(op="list")["result"]["personas"]
        self.assertEqual({row["containers"] for row in rows if "error" not in row}, {None})

    def test_the_names_are_the_lists_names_and_start_no_program(self):
        asked = self.callers()
        identities = {user: self.statement(user, role) for _, _, role, _, user in asked if role}
        with mock.patch.object(agent, "run", side_effect=AssertionError("a program was started")):
            for label, ask, role, names, user in asked:
                with self.subTest(caller=label):
                    if role:
                        result = self.send({"op": "list_names", "identity": identities[user]})["result"]
                    else:
                        result = ask(op="list_names")["result"]
                    want = []
                    for name in names:
                        if name == "loose":
                            want.append({"persona": name,
                                         "error": "The declaration must be a root-controlled regular file."})
                        else:
                            want.append(dict({"persona": name},
                                             **({"access": {"yours": self.whose(name, user)}} if role else {})))
                    self.assertEqual(result, dict({"viewer": {"role": role}} if role else {}, personas=want))
        self.assertEqual(self.calls(self.root / "docker.log") + self.calls(self.scripts / "checks.log"), [])
        self.assertEqual(self.audit_lines()[-1]["op"], "list_names")

    def test_a_missing_declarations_folder_fails_and_is_not_empty(self):
        os.rename(self.decl, self.root / "away")
        for op in ("list", "list_names"):
            self.assertEqual(self.call(op=op)["error"], "not_found")

    def test_checks_run_side_by_side_and_no_more_than_the_limit(self):
        for number in range(agent.LIST_WORKERS * 2 + len(self.PERSONAS) % 2):     # an even count in all
            self.declare(f"more{number}", f"PERSONA_ID=more{number}\nPERSONA_APPS=\n")
        lock, met, running, most = threading.Lock(), threading.Barrier(2, timeout=10), [0], [0]

        def summary(cfg, name, containers=None):
            with lock:
                running[0] += 1
                most[0] = max(most[0], running[0])
            met.wait()          # returns only when a second persona is being checked at the same time
            with lock:
                running[0] -= 1
            return {"persona": name}
        with mock.patch.object(agent, "persona_summary", summary):
            names = [row["persona"] for row in agent.list_personas(self.cfg)]
        self.assertEqual(names, agent.persona_names(self.cfg))
        self.assertTrue(2 <= most[0] <= agent.LIST_WORKERS, most[0])

    def test_a_container_counts_only_for_the_persona_its_project_label_names(self):
        def line(project, service="hermes", state="running"):
            return f"{json.dumps(project)}\t{json.dumps(service)}\t{state}"
        odd = [line("haven-persona-a"), line("haven-persona-a-b", "files"), line("haven-persona-a ", "x1"),
               line("xhaven-persona-a", "x2"), line("", "x3"), line("haven-persona-a", ""),
               # A label cannot start a line, or a field, of its own.
               line("elsewhere", 'x\n"haven-persona-a"\t"forged"\trunning'),
               line("haven-persona-a-b\thermes", "x4"), line("haven-persona-a", "x\u0085y"),
               '"haven-persona-a"\t"x5"', 'null\t"x6"\trunning', '["haven-persona-a"]\t"x7"\trunning',
               "WARNING: something else on stderr", line("haven-persona-a", "x8", "Up 2 days")]
        with mock.patch.object(agent, "run", return_value=(0, "\n".join(odd).encode())):
            found = agent.container_states(self.cfg)
        self.assertEqual(found.get("a"), {"hermes": "running"})
        self.assertEqual(found.get("a-b"), {"files": "running"})
        self.assertNotIn("forged", json.dumps(found))



if __name__ == "__main__":
    unittest.main(verbosity=2)
