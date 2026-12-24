#!/usr/bin/env python3
"""Offline tests for scripts/persona-reown.py (ADR-0013 stage 3, #533).

Ownership is simulated: os.lstat reports owners from a dict and os.lchown
writes to it, so no root, chown, Docker or host path is involved. Run by CI.
"""
import importlib.util
import os
import socket
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from unittest import mock

spec = importlib.util.spec_from_file_location("reown", Path(__file__).with_name("persona-reown.py"))
reown = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reown)
failures = 0
BASE = 100000
owners = {}
chowns = []
real_lstat = os.lstat


def check(label, condition):
    global failures
    print(("PASS: " if condition else "FAIL: ") + label)
    failures += not condition


def fake_lstat(path, *a, **k):
    st = real_lstat(path, *a, **k)
    uid, gid = owners.get(str(path), (st.st_uid, st.st_gid))
    return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, uid, gid, st.st_size,
                           int(st.st_atime), int(st.st_mtime), int(st.st_ctime)))


def fake_lchown(path, uid, gid):
    chowns.append(str(path))
    owners[str(path)] = (uid, gid)


def run(fn, *args, root=True, docker="", rc=0):
    """Return (result, refusal) with simulated owners, root and a stub docker."""
    ps = subprocess.CompletedProcess([], rc, stdout=docker, stderr="")
    with mock.patch.object(os, "lstat", fake_lstat), mock.patch.object(os, "lchown", fake_lchown), \
            mock.patch.object(os, "geteuid", lambda: 0 if root else 1000), \
            mock.patch.object(subprocess, "run", lambda *a, **k: ps):
        try:
            return fn(*args), None
        except reown.Refused as exc:
            return None, str(exc)


def tree(tmp, name):
    top = Path(tmp) / name
    (top / "a" / "b").mkdir(parents=True)
    (top / "a" / "b" / "f").write_text("x")
    (top / "a" / "g").write_text("y")
    os.symlink("b/f", top / "a" / "link")
    for p in [top / "a", top / "a" / "b", top / "a" / "b" / "f", top / "a" / "g", top / "a" / "link"]:
        owners[str(p)] = (998, 998)
    owners[str(top / "a" / "g")] = (997, 997)
    return str(top / "a")


with tempfile.TemporaryDirectory() as tmp:
    tmp = os.path.realpath(tmp)
    owners[tmp] = (0, 0)
    root = tree(tmp, "t1")
    snap = dict(owners)
    led = os.path.join(tmp, "ledger")

    n, err = run(reown.apply, [root], BASE, led, "to-mapped", True)
    check("dry run counts entries and writes nothing", n == 5 and not os.path.exists(led) and not chowns and owners == snap)
    n, err = run(reown.apply, [root], BASE, led, "to-mapped", True, root=False)
    check("dry run needs no root", err is None and n == 5)
    n, err = run(reown.apply, [root], BASE, led, "to-mapped", False)
    check("apply shifts every entry, the symlink itself included", err is None and n == 5
          and owners[root + "/b/f"] == (BASE + 998,) * 2 and owners[root + "/link"] == (BASE + 998,) * 2
          and owners[root + "/g"] == (BASE + 997,) * 2 and owners[root] == (BASE + 998,) * 2)
    check("the ledger is 0600 and was written", oct(os.stat(led).st_mode & 0o777) == "0o600")
    n, err = run(reown.apply, [root], BASE, led, "to-mapped", False)
    check("a second apply refuses (ledger exists, ids already mapped)", err is not None)
    n, err = run(reown.apply, [root], BASE, led + "2", "to-mapped", False)
    check("applying to an already-mapped tree is refused", err is not None and "already mapped" in err)
    owners[led] = (0, 0)  # the test runs unprivileged: fake the root-owned ledger
    n, err = run(reown.reverse, led, True)
    check("reverse dry run counts entries", err is None and n == 5)
    n, err = run(reown.reverse, led, False, root=False)
    check("reverse refuses without root", err is not None and "root" in err)
    n, err = run(reown.reverse, led, False, docker="abc123\n")
    check("reverse refuses while a container runs", err is not None and "running" in err)
    n, err = run(reown.reverse, led, False)
    check("reverse restores the original owners exactly", err is None and n == 5 and all(owners[k] == v for k, v in snap.items()))
    n, err = run(reown.reverse, led, False)
    check("a repeated reverse is a no-op", err is None and n == 0)

    # --- negatives on apply ---
    root = tree(tmp, "t2")
    for label, kwargs in (("a running container", dict(docker="abc\n")), ("an unreadable daemon", dict(rc=1)),
                          ("a non-root caller", dict(root=False))):
        n, err = run(reown.apply, [root], BASE, os.path.join(tmp, "l-neg"), "to-mapped", False, **kwargs)
        check(f"apply refuses {label}", err is not None and not os.path.exists(os.path.join(tmp, "l-neg")))
    n, err = run(reown.apply, [root], 1000, os.path.join(tmp, "l-neg"), "to-mapped", False)
    check("apply refuses a base inside the container id range", err is not None)
    n, err = run(reown.apply, [root], BASE, root + "/ledger", "to-mapped", True)
    check("a ledger inside a root is refused", err is not None)
    link = os.path.join(tmp, "t2", "alias")
    os.symlink(root, link)
    n, err = run(reown.apply, [link], BASE, os.path.join(tmp, "l-neg"), "to-mapped", True)
    check("a symlinked root is refused", err is not None)
    n, err = run(reown.apply, ["relative/dir"], BASE, os.path.join(tmp, "l-neg"), "to-mapped", True)
    check("a relative root is refused", err is not None)
    n, err = run(reown.apply, [root, root + "/b"], BASE, os.path.join(tmp, "l-neg"), "to-mapped", True)
    check("overlapping roots are refused", err is not None)
    outside = os.path.join(tmp, "t2", "outside")
    os.link(root + "/g", outside)
    seen = len(chowns)
    n, err = run(reown.apply, [root], BASE, os.path.join(tmp, "l-neg"), "to-mapped", False)
    check("a hard link outside the trees is refused and nothing changed", err is not None and "hard" in err and len(chowns) == seen)
    os.link(root + "/g", root + "/b/hard")
    n, err = run(reown.apply, [root], BASE, os.path.join(tmp, "l-neg"), "to-mapped", False)
    check("one outside name is enough to refuse", err is not None and "hard" in err and len(chowns) == seen)
    os.unlink(outside)
    owners[root + "/b/hard"] = owners[root + "/g"]
    n, err = run(reown.apply, [root], BASE, os.path.join(tmp, "l-neg"), "to-mapped", True)
    check("a hard link with every name inside counts once", err is None and n == 5)
    os.unlink(root + "/b/hard")
    with socket.socket(socket.AF_UNIX) as sock:
        here = os.getcwd()
        os.chdir(root)  # the path may be longer than a socket address allows
        sock.bind("s.sock")
        os.chdir(here)
    owners[root + "/s.sock"] = (998, 998)
    n, err = run(reown.apply, [root], BASE, os.path.join(tmp, "l-neg"), "to-mapped", True)
    check("a leftover socket is re-owned like a file", err is None and n == 6)
    os.unlink(root + "/s.sock")
    os.mkfifo(root + "/fifo")
    n, err = run(reown.apply, [root], BASE, os.path.join(tmp, "l-neg"), "to-mapped", True)
    check("a special file is refused", err is not None and "special" in err)
    os.unlink(root + "/fifo")
    os.chmod(root + "/g", stat.S_ISUID | stat.S_IRUSR | stat.S_IWUSR)
    n, err = run(reown.apply, [root], BASE, os.path.join(tmp, "l-neg"), "to-mapped", True)
    check("a setuid file is refused", err is not None and "setuid" in err)
    os.chmod(root + "/g", 0o600)
    owners[root + "/g"] = (70000, 70000)
    n, err = run(reown.apply, [root], BASE, os.path.join(tmp, "l-neg"), "to-mapped", True)
    check("an id outside the container range is refused", err is not None)
    owners[root + "/g"] = (997, 997)

    # --- restore mapping: both directions on a restored tree ---
    root = tree(tmp, "t3")
    before = {k: v for k, v in owners.items() if k.startswith(root)}
    n, err = run(reown.apply, [root], BASE, os.path.join(tmp, "l3"), "to-mapped", False)
    mapped = err is None and owners[root + "/b/f"] == (BASE + 998,) * 2
    n, err = run(reown.apply, [root], BASE, os.path.join(tmp, "l3b"), "to-unmapped", False)
    check("restore mapping to mapped then inverse gives the original owners",
          mapped and err is None and {k: v for k, v in owners.items() if k.startswith(root)} == before)
    n, err = run(reown.apply, [root], BASE, os.path.join(tmp, "l3c"), "to-unmapped", True)
    check("the inverse on an unmapped tree changes nothing", err is None and n == 0)
    owners[root + "/g"] = (BASE + 997, BASE + 997)
    n, err = run(reown.apply, [root], BASE, os.path.join(tmp, "l3d"), "to-unmapped", False)
    check("the inverse finishes a part-mapped tree", err is None and n == 1 and owners[root + "/g"] == (997, 997))
    for bad in (BASE, BASE + 65536, 70000):
        owners[root + "/g"] = (bad, bad)
        n, err = run(reown.apply, [root], BASE, os.path.join(tmp, "l3e"), "to-unmapped", False)
        check(f"the inverse refuses id {bad} outside the mapped range", err is not None)
    owners[root + "/g"] = (997, 997)
    root0 = tree(tmp, "t4")
    owners[root0 + "/g"] = (0, 0)
    n, err = run(reown.apply, [root0], BASE, os.path.join(tmp, "l4"), "to-mapped", False)
    check("root-owned entries stay root", err is None and owners[root0 + "/g"] == (0, 0) and n == 4)

    # --- reverse negatives ---
    root = tree(tmp, "t5")
    led5 = os.path.join(tmp, "l5")
    run(reown.apply, [root], BASE, led5, "to-mapped", False)
    for label, mutate in (("an owner that is neither old nor new", lambda: owners.update({root + "/g": (5, 5)})),
                          ("a replaced inode", lambda: (os.unlink(root + "/g"), Path(root + "/g").write_text("z")))):
        mutate()
        n, err = run(reown.reverse, led5, False)
        check(f"reverse refuses {label}, changing nothing", err is not None)
    text = open(led5).read()
    for label, bad in (("a path outside the ledger roots", text + "/etc/passwd\t1\t0:0\t1:1\n"),
                       ("a dot-dot path", text + root + "/../x\t1\t0:0\t1:1\n"),
                       ("a malformed row", text + "garbage\n")):
        evil = os.path.join(tmp, "evil")
        if os.path.exists(evil):
            os.unlink(evil)
        Path(evil).write_text(bad)
        os.chmod(evil, 0o600)
        owners[evil] = (0, 0)
        n, err = run(reown.reverse, evil, False)
        check(f"reverse refuses {label}", err is not None)
    os.chmod(led5, 0o644)
    n, err = run(reown.reverse, led5, False)
    check("reverse refuses a group/world-readable ledger", err is not None)

# --- apply-root: host-root-owned directories (#543) ---
import re
with tempfile.TemporaryDirectory() as tmp:
    tmp = os.path.realpath(tmp)
    data = os.path.join(tmp, "data")
    owners[tmp] = owners[data] = (0, 0)
    for name in ("ollama_data", "caddy", "alice_data", "keys", "archives", "other", "ledgers"):
        os.makedirs(os.path.join(data, name, "sub"))
        Path(data, name, "sub", "f").write_text("x")
        for p in (Path(data, name), Path(data, name, "sub"), Path(data, name, "sub", "f")):
            owners[str(p)] = (0, 0)
    oll, cad = os.path.join(data, "ollama_data"), os.path.join(data, "caddy")
    snap = dict(owners)
    led = os.path.join(tmp, "ledger-root")
    root_apply = lambda roots, dry, l=led, d=data, **kw: run(reown.apply, roots, BASE, l, "to-mapped", dry, d, **kw)

    seen = len(chowns)
    n, err = root_apply([oll], True)
    check("apply-root dry run counts and changes nothing", err is None and n == 3 and len(chowns) == seen and owners == snap and not os.path.exists(led))
    n, err = root_apply([oll, cad], False)
    check("apply-root moves 0:0 to base:base for the named directories only",
          err is None and n == 6 and owners[oll + "/sub/f"] == (BASE, BASE) and owners[cad] == (BASE, BASE)
          and owners[data] == (0, 0) and owners[data + "/alice_data"] == (0, 0) and owners[data + "/keys"] == (0, 0))
    owners[led] = (0, 0)
    n, err = run(reown.reverse, led, False)
    check("reverse restores 0:0 exactly", err is None and n == 6 and owners == {**snap, led: (0, 0)})

    for label, roots in (("a persona parent", [data + "/alice_data"]), ("the key store", [data + "/keys"]),
                         ("the archives directory", [data + "/archives"]), ("the ledger directory", [data + "/ledgers"]),
                         ("a path outside the allowlist", [data + "/other"]),
                         ("the data dir itself", [data]), ("a nested subdirectory", [oll + "/sub"]),
                         ("a path outside the data dir", [tmp])):
        n, err = root_apply(roots, False, l=os.path.join(tmp, "l-neg"))
        check(f"apply-root refuses {label}", err is not None and not os.path.exists(os.path.join(tmp, "l-neg")))
    os.symlink(oll, data + "/webui_data")
    n, err = root_apply([data + "/webui_data"], True)
    check("apply-root refuses a symlinked root", err is not None)
    n, err = root_apply([oll], True, d=os.path.join(data, "..", "data"))
    check("apply-root refuses a non-normal data dir", err is not None)
    with mock.patch.object(os.path, "ismount", lambda p: p == oll):
        n, err = root_apply([oll], True)
    check("apply-root refuses a mount point", err is not None and "mount" in err)
    # Mixed owners, as on a host that was once installed by a non-root account.
    owners[oll] = owners[oll + "/sub"] = (999, 983)
    mixed = dict(owners)
    n, err = root_apply([oll], False, l=os.path.join(tmp, "l-mix"))
    check("apply-root keeps the owners the container sees", err is None and n == 3
          and owners[oll] == (BASE + 999, BASE + 983) and owners[oll + "/sub/f"] == (BASE, BASE))
    # The container then replaces one file and adds another: the ledger no longer fits.
    os.unlink(oll + "/sub/f")
    for name in ("f", "new"):
        Path(oll, "sub", name).write_text("later")
        owners[oll + "/sub/" + name] = (BASE, BASE)
    n, err = run(reown.apply, [oll], BASE, os.path.join(tmp, "l-back"), "to-unmapped", False, data)
    check("apply-root to-unmapped rolls back files written after the switch", err is None and n == 4
          and all(owners[k] == v for k, v in mixed.items() if k.startswith(oll)) and owners[oll + "/sub/new"] == (0, 0))
    os.unlink(oll + "/sub/new")
    for bad in (70000, BASE):
        owners[oll + "/sub/f"] = (bad, bad)
        n, err = root_apply([oll], False, l=os.path.join(tmp, "l-neg"))
        check(f"apply-root refuses id {bad} before any chown", err is not None and not os.path.exists(os.path.join(tmp, "l-neg")))
    owners[oll] = owners[oll + "/sub"] = owners[oll + "/sub/f"] = (0, 0)
    her = os.path.join(data, "hermes_data")
    os.mkdir(her)
    owners[her] = (999, 983)
    n, err = root_apply([her], True)
    check("apply-root refuses a Hermes that runs as a non-root id", err is not None and "use apply" in err)
    for label, kwargs in (("a running container", dict(docker="abc\n")), ("a non-root caller", dict(root=False))):
        n, err = root_apply([oll], False, l=os.path.join(tmp, "l-neg"), **kwargs)
        check(f"apply-root refuses {label}", err is not None and not os.path.exists(os.path.join(tmp, "l-neg")))
    n, err = root_apply([oll], False, l=os.path.join(oll, "ledger"))
    check("apply-root refuses a ledger inside a root", err is not None)
    n, err = run(reown.apply, [oll], BASE, os.path.join(tmp, "l-neg"), "to-mapped", True)
    check("plain apply still never accepts 0:0 data as a root-owned move", err is None and n == 0)

    # The allowlist and its documentation match the compose bind sources, so a new
    # root-written directory cannot be forgotten.
    repo = Path(__file__).parent.parent
    src = set()
    for f in ("docker-compose.yml", "docker-compose.yml.tmpl", "admin/docker-compose.admin.yml"):
        src |= set(re.findall(r"source:\s*\$\{HAVEN_DATA_DIR[^}]*\}/([^/\s]+)", (repo / f).read_text()))
    known = set(reown.ROOT_OWNED_DIRS) | set(reown.OTHER_DATA_DIRS)
    check("every HAVEN_DATA_DIR bind source is classified as root-owned or not", src <= known and bool(src))
    # hermes_data is retained data of the retired shared Hermes (#565): no bind, still re-ownable.
    check("every allowlisted directory is a compose bind source or retained data",
          set(reown.ROOT_OWNED_DIRS) - {"hermes_data"} <= src)
    doc = (repo / "docs/haven/rehearsal-userns.md").read_text()
    check("the runbook lists every allowlisted directory", all(f"`{n}`" in doc for n in reown.ROOT_OWNED_DIRS))

# The command line: refusal exits 2 and names nothing it did not do.
proc = subprocess.run([sys.executable, "-I", str(Path(__file__).with_name("persona-reown.py")), "apply",
                       "/nonexistent-haven-root", "--base", "100000", "--ledger", "/tmp/never", "--dry-run"],
                      capture_output=True, text=True)
check("the CLI refuses a missing root with exit 2", proc.returncode == 2 and "REFUSED" in proc.stderr)
check("nothing in the deploy path installs or calls the tool",
      not any("persona-reown" in Path(__file__).parent.parent.joinpath(f).read_text()
              for f in ("install.sh", "docker-compose.yml", "doctor.sh")))
sys.exit(1 if failures else 0)
