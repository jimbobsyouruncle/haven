#!/usr/bin/env python3
"""Start a persona's Hermes with Matrix (ADR-0015, #631). Run as root, under the persona apply lock.

persona-matrix-hermes.py layer PERSONA           'on' when the record names an account, else nothing
persona-matrix-hermes.py check PERSONA PROFILE   one word about that profile's account, see PROBE
persona-matrix-hermes.py plan  PERSONA PROFILE   what apply would do: restart, rescan, parked or missing
persona-matrix-hermes.py apply PERSONA PROFILE   start a newly written account, then print check's word

It reads no token, message or key, and prints only fixed words.
"""
import json
import os
import re
import stat
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TEST = os.environ.get("HAVEN_MATRIX_TEST") == "1"
DOCKER = ("docker", "--host", "unix:///var/run/docker.sock")
WORDS = ("syncing", "not-syncing", "not-connected", "unserved", "down", "stopped", "parked", "missing")
# Runs inside the persona's container as the persona user, so root never walks
# the persona's files. The persona can change everything it reads here: the
# answer is the persona's own report, not proof from the server.
PROBE = r"""
import json, os, stat, sys, time
mode, profile = sys.argv[1], sys.argv[2]
root = "/root/.hermes"
home = root if profile == "default" else root + "/profiles/" + profile
marker = home + "/platforms/matrix/haven/synced"
def say(word):
    print(word)
    sys.exit()
if os.path.realpath(home) != home or not os.path.isdir(home):
    say("missing")
if mode == "forget":  # so an old marker cannot vouch for the restart that follows
    if os.path.realpath(marker) == marker and os.path.lexists(marker):
        os.unlink(marker)
    say("ok")
if profile != "default" and os.path.lexists(home + "/gateway.parked"):
    say("parked")
try:
    fd = os.open(root + "/gateway_state.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError
        data = json.loads(handle.read(1 << 20))
    with open("/proc/%d/cmdline" % int(data["pid"]), "rb") as handle:
        if b"gateway" not in handle.read().split(b"\0"):
            raise ValueError
    # A gateway serving one profile lists none or default; a named one is served only multiplexed.
    if profile != "default" and profile not in list(data.get("served_profiles") or [])[:64]:
        say("unserved")
    key = "matrix" if profile == "default" else profile + ":matrix"
    if ((data.get("platforms") or {}).get(key) or {}).get("state") != "connected":
        say("not-connected")
except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
    say("down")
try:
    info = os.lstat(marker)
    fresh = os.path.realpath(marker) == marker and stat.S_ISREG(info.st_mode) and abs(time.time() - info.st_mtime) < 90
except OSError:
    fresh = False
say("syncing" if fresh else "not-syncing")
"""


def connected(persona):
    """Whether the record names an account of this persona; ValueError or OSError if it cannot be trusted.

    The same rules as persona-firewall.py, which opens the persona's route from this file.
    """
    state = (TEST and os.environ.get("HAVEN_MATRIX_STATE")) or "/etc/haven/matrix"
    try:
        fd = os.open(os.path.join(state, "profiles.json"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                or info.st_mode & 0o022 or info.st_size > 64 * 1024):
            raise ValueError("not a root-controlled file")
        text = handle.read(64 * 1024)
    try:
        data = json.loads(text)
        if set(data) != {"version", "accounts"} or data["version"] != 1:
            raise ValueError("unknown record")
        for name, row in data["accounts"].items():
            if not (re.fullmatch(r"[a-z][a-z0-9._-]{0,31}", name)
                    and {"persona", "profile"} <= set(row) <= {"persona", "profile", "room"}
                    and re.fullmatch(r"[a-z][a-z0-9-]{0,25}", row["persona"])
                    and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", row["profile"])
                    and ("room" not in row or re.fullmatch(r"![!-~]{1,254}", row["room"]))):
                raise ValueError("unknown record")
        return any(row["persona"] == persona for row in data["accounts"].values())
    except (TypeError, KeyError, AttributeError, RecursionError):
        raise ValueError("unknown record") from None


def run(args, stdin=None, timeout=60):
    """Output of a command, or None if it failed. What it prints on error is dropped."""
    try:
        done = subprocess.run(args, input=stdin, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


class Hermes:
    """One profile of one persona's running Hermes."""

    def __init__(self, persona, profile):
        # Both reach command lines as single arguments; a profile name comes from the persona.
        if not (re.fullmatch(r"[a-z][a-z0-9-]{0,25}", persona)
                and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", profile)):
            raise SystemExit("invalid persona or profile name")
        self.persona, self.profile = persona, profile

    def container(self):
        out = run([*DOCKER, "ps", "--quiet", "--filter", f"label=com.docker.compose.project=haven-persona-{self.persona}",
                   "--filter", "label=com.docker.compose.service=hermes"])
        if out is None:
            raise SystemExit("cannot ask Docker for the persona's containers")
        return out.split()[0] if out else None

    def probe(self, mode="check"):
        cid = self.container()
        if cid is None:
            return "stopped"
        out = run([*DOCKER, "exec", "-i", cid, "/usr/local/bin/python3", "-I", "-B", "-", mode, self.profile], PROBE)
        return out if out in WORDS or (mode, out) == ("forget", "ok") else "unknown"

    def plan(self, word):
        """The restart rules (ADR-0015): default, or a profile the gateway is not serving, needs the container."""
        if word in ("parked", "missing"):
            return word
        if self.profile == "default" or word in ("unserved", "down", "stopped"):
            return "restart"
        return "rescan"

    def wait(self):
        for _ in range(30):
            time.sleep(float(TEST and os.environ.get("HAVEN_MATRIX_WAIT") or 4))
            word = self.probe()
            if word in ("syncing", "parked", "missing"):
                break
        return word

    def restart_container(self):
        folder = os.environ.get("HAVEN_PERSONA_DECLARATIONS", "/etc/haven/personas")
        try:
            fd = os.open(os.path.join(folder, self.persona + ".env"), os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "r") as handle:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
                    raise OSError
                declaration = handle.read(4096)
        except OSError:
            raise SystemExit("no root-controlled declaration for this persona") from None
        # The launcher checks the firewall, which opens the Matrix route, before it starts.
        if run(["bash", os.path.join(HERE, "persona-hermes.sh"), "restart", "hermes"], declaration, 600) is None:
            raise SystemExit("the persona's Hermes could not be restarted")

    def apply(self):
        word = self.probe()
        action = self.plan(word)
        if action in ("parked", "missing"):
            return action
        self.probe("forget")
        if action == "restart":
            print("Restarting this persona's Hermes; running chats and tasks are interrupted.", file=sys.stderr)
            self.restart_container()
            return self.wait()
        word = self.wait()  # the gateway rescans a changed profile about every 30 seconds
        if word not in ("syncing", "parked", "missing"):
            print("Restarting this profile's gateway connection.", file=sys.stderr)
            cid = self.container()
            if cid:
                run([*DOCKER, "exec", cid, "hermes", "-p", self.profile, "gateway", "restart"], timeout=120)
            word = self.wait()
        return word


def main(argv):
    if len(argv) == 2 and argv[0] == "layer":
        try:
            print("on" if connected(argv[1]) else "")
        except (OSError, ValueError):
            return 1
        return 0
    if len(argv) != 3 or argv[0] not in ("check", "plan", "apply"):
        print(__doc__, file=sys.stderr)
        return 2
    hermes = Hermes(argv[1], argv[2])
    if argv[0] == "apply":
        word = hermes.apply()
    else:
        word = hermes.probe()
        if argv[0] == "plan":
            word = hermes.plan(word)
    print(word)
    return 0 if argv[0] == "plan" or word == "syncing" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
