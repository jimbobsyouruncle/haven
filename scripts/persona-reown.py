#!/usr/bin/env python3
"""Ledger-based re-ownership and restore mapping for Docker userns-remap
(ADR-0013 option B, stage 3, #533). DORMANT: nothing installs, schedules or
calls this; it changes no host data until the owner runs it at the cutover
(#534) or on the rehearsal tree.

  apply   ROOT... --base N --ledger FILE [--direction to-mapped|to-unmapped] [--dry-run]
  apply-root ROOT... --data-dir DIR --base N --ledger FILE [--direction ...] [--dry-run]
  reverse --ledger FILE [--dry-run]

apply-root (#543) is for images that run as container root: id 0 moves too, to N,
and any other id shifts like in apply, so the container sees the same owners as
before. Only the exact paths DIR/<name>, name in ROOT_OWNED_DIRS, are accepted.

to-mapped shifts container ids 1..65535 up by N (rootful-era data, or a
rootful-era snapshot restored into a remapped system). to-unmapped is the
inverse (a snapshot from the mapped period restored on an unmapped system, or a
cutover rolled back after containers ran: it reads the tree as it is now, while
`reverse` needs every file unchanged since the ledger). It leaves ids that are
already unmapped alone, so it also finishes a part-applied run.
In apply, id 0 is host root and never moves. The restore mapping is this same step run
on the restored tree; snapshots themselves are never rewritten.

Fail closed, before any chown: not root; any container running or the daemon
unreadable; root not an absolute real directory, or ledger inside a root or
already present; a symlinked path component, mount point, setuid/setgid file,
pipe or device; a file with a hard link outside the given trees; an id outside
the expected range (already mapped). Symlinks and leftover sockets inside a tree are re-owned themselves, never followed.
The ledger (0600, O_EXCL) is written and synced before the first chown;
reverse refuses a path outside the ledger's roots, a replaced inode or an owner
that is neither the recorded old nor new one, and tolerates a part-applied run.
"""
import argparse
import os
import stat
import subprocess
import sys

MAX_ID = 65535
HEADER = "# haven-reown v1"


# Compose bind sources under HAVEN_DATA_DIR written by images that run as
# container root (ADR-0013 item 5). The only names apply-root accepts. Every
# other first path component of a compose bind source must be in
# OTHER_DATA_DIRS (a test checks both against the compose files).
ROOT_OWNED_DIRS = ("caddy", "hermes_data", "ollama_data", "webui_data")
OTHER_DATA_DIRS = ("admin-agent", "canvas_data", "docker-proxy", "status-verifier")


class Refused(Exception):
    pass


def _safe_dir(path):
    if not os.path.isabs(path) or os.path.realpath(path) != os.path.normpath(path):
        raise Refused(f"not an absolute path with no symlink component: {path}")
    if not stat.S_ISDIR(os.lstat(path).st_mode):
        raise Refused(f"not a directory: {path}")


def _stack_stopped():
    try:
        out = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refused(f"cannot confirm the stack is stopped: {exc}")
    if out.returncode != 0 or out.stdout.strip():
        raise Refused("a container is running or the daemon is unreadable; stop the stack first")


def _check_root_owned(roots, data_dir, base):
    _safe_dir(data_dir)
    for r in roots:
        parent, name = os.path.split(os.path.normpath(r))
        if parent != data_dir or name not in ROOT_OWNED_DIRS:
            raise Refused(f"not an allowlisted root-owned directory under the data dir: {r}")
        _safe_dir(r)
        if os.path.ismount(r):
            raise Refused(f"mount point: {r}")
        if name == "hermes_data" and os.lstat(r).st_uid not in (0, base):
            raise Refused(f"Hermes does not run as container root here; use apply: {r}")


def _map_id(value, base, direction, move_root):
    if direction == "to-mapped":
        if not 0 <= value <= MAX_ID:
            raise Refused(f"id {value} outside 0..{MAX_ID} (already mapped?)")
        return value if value == 0 and not move_root else value + base
    if 0 <= value <= MAX_ID:
        return value
    if not base + (0 if move_root else 1) <= value <= base + MAX_ID:
        raise Refused(f"id {value} outside the mapped range")
    return value - base


def _scan(roots, base, direction, move_root=False):
    entries, seen, links = [], set(), {}
    for root in roots:
        _safe_dir(root)
        dev = os.lstat(root).st_dev
        todo = [root]
        while todo:
            path = todo.pop()
            st = os.lstat(path)
            mode = st.st_mode
            if st.st_dev != dev:
                raise Refused(f"mount point or other filesystem inside the tree: {path}")
            if stat.S_ISDIR(mode):
                todo += [os.path.join(path, n) for n in sorted(os.listdir(path))]
            elif stat.S_ISREG(mode):
                if mode & (stat.S_ISUID | stat.S_ISGID):
                    raise Refused(f"setuid/setgid file: {path}")
            elif not (stat.S_ISLNK(mode) or stat.S_ISSOCK(mode)):
                raise Refused(f"special file: {path}")
            if not stat.S_ISDIR(mode) and st.st_nlink > 1:
                # One owner for every name, so all the names must be in the trees.
                left = links.setdefault((st.st_dev, st.st_ino), [st.st_nlink, path])
                left[0] -= 1
                if left[0] < st.st_nlink - 1:
                    continue
            if (st.st_dev, st.st_ino) in seen:
                raise Refused(f"path seen twice: {path}")
            seen.add((st.st_dev, st.st_ino))
            try:
                new = tuple(_map_id(i, base, direction, move_root) for i in (st.st_uid, st.st_gid))
            except Refused as exc:
                raise Refused(f"{exc}: {path}")
            if new != (st.st_uid, st.st_gid):
                entries.append((path, st, new))
    for left, path in links.values():
        if left:
            raise Refused(f"file with a hard link outside the given trees: {path}")
    return entries


def apply(roots, base, ledger, direction, dry_run, data_dir=None):
    if base < MAX_ID + 1:
        raise Refused("base must be at least 65536 (the first id above the container range)")
    roots = [os.path.normpath(r) for r in roots]
    for a in roots:
        for b in roots:
            if a != b and (b + os.sep).startswith(a + os.sep):
                raise Refused("roots overlap")
    if data_dir is not None:
        _check_root_owned(roots, os.path.normpath(data_dir), base)
    entries = _scan(roots, base, direction, data_dir is not None)
    if not dry_run:
        if os.geteuid() != 0:
            raise Refused("must run as root")
        _stack_stopped()
    if any((ledger + os.sep).startswith(r + os.sep) for r in roots) or os.path.lexists(ledger):
        raise Refused("ledger must be a new file outside every root")
    if dry_run:
        return len(entries)
    parent = os.path.dirname(os.path.abspath(ledger))
    if os.lstat(parent).st_uid != 0 or os.lstat(parent).st_mode & 0o022:
        raise Refused("ledger directory must be root-owned and not group/world-writable")
    fd = os.open(ledger, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(f"{HEADER} base={base} direction={direction}\n")
        for r in roots:
            fh.write(f"# root\t{r}\n")
        for path, st, new in entries:
            fh.write(f"{path}\t{st.st_ino}\t{st.st_uid}:{st.st_gid}\t{new[0]}:{new[1]}\n")
        fh.flush()
        os.fsync(fh.fileno())
    for path, _, new in entries:
        os.lchown(path, new[0], new[1])
    return len(entries)


def _read_ledger(ledger):
    st = os.lstat(ledger)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o077:
        raise Refused("ledger must be a root-owned regular file with mode 0600")
    with open(ledger) as fh:
        lines = fh.read().splitlines()
    if not lines or not lines[0].startswith(HEADER + " "):
        raise Refused("not a haven-reown ledger")
    roots = [ln.split("\t", 1)[1] for ln in lines[1:] if ln.startswith("# root\t")]
    rows = []
    for ln in lines[1:]:
        if ln.startswith("#"):
            continue
        try:
            path, ino, old, new = ln.split("\t")
            rows.append((path, int(ino), *(tuple(int(x) for x in v.split(":")) for v in (old, new))))
        except ValueError:
            raise Refused("malformed ledger row")
    if not roots:
        raise Refused("ledger has no roots")
    return roots, rows


def reverse(ledger, dry_run):
    roots, rows = _read_ledger(ledger)
    todo = []
    for path, ino, old, new in rows:
        if not any(path == r or path.startswith(r + os.sep) for r in roots) or ".." in path.split(os.sep):
            raise Refused(f"path outside the ledger roots: {path}")
        if os.path.realpath(os.path.dirname(path)) != os.path.dirname(path):
            raise Refused(f"symlinked path component: {path}")
        st = os.lstat(path)
        if st.st_ino != ino:
            raise Refused(f"inode changed since the ledger was written: {path}")
        now = (st.st_uid, st.st_gid)
        if now == new:
            todo.append((path, old))
        elif now != old:
            raise Refused(f"owner is neither the recorded old nor new one: {path}")
    if not dry_run:
        if os.geteuid() != 0:
            raise Refused("must run as root")
        _stack_stopped()
        for path, old in todo:
            os.lchown(path, old[0], old[1])
    return len(todo)


def main(argv=None):
    p = argparse.ArgumentParser(description="ADR-0013 stage 3 re-ownership (dormant until #534)")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("apply")
    a.add_argument("roots", nargs="+")
    a.add_argument("--base", type=int, required=True)
    ar = sub.add_parser("apply-root")
    ar.add_argument("roots", nargs="+")
    ar.add_argument("--data-dir", required=True)
    ar.add_argument("--base", type=int, required=True)
    r = sub.add_parser("reverse")
    for s in (a, ar):
        s.add_argument("--direction", choices=("to-mapped", "to-unmapped"), default="to-mapped")
    for s in (a, ar, r):
        s.add_argument("--ledger", required=True)
        s.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)
    try:
        if args.cmd == "apply":
            n = apply(args.roots, args.base, args.ledger, args.direction, args.dry_run)
        elif args.cmd == "apply-root":
            n = apply(args.roots, args.base, args.ledger, args.direction, args.dry_run, args.data_dir)
        else:
            n = reverse(args.ledger, args.dry_run)
    except (Refused, OSError) as exc:
        print(f"persona-reown: REFUSED: {exc}", file=sys.stderr)
        return 2
    print(f"persona-reown: {args.cmd} {'dry run: would change' if args.dry_run else 'changed'} {n} entries")
    return 0


if __name__ == "__main__":
    sys.exit(main())
