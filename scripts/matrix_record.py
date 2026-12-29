"""The root-only record of connected Matrix accounts (#631).

Used by persona-firewall.py, which opens a persona's route from it, and by
persona-matrix-hermes.py, which picks the persona's image from it.
"""
import json
import os
import re
import stat

# The format that matrix-admin.py (#645) reads. HAVEN_MATRIX_TEST moves it, for tests only.
STATE = (os.environ.get("HAVEN_MATRIX_TEST") == "1"
         and os.environ.get("HAVEN_MATRIX_STATE")) or "/etc/haven/matrix"
OWNER_UID = 0


def connected(persona):
    """Whether the record names an account of this live persona. An archived
    persona's account ("archive") is not one of a new persona with its name.

    No file means no account. A file that cannot be read, is not root's alone or
    is malformed raises ValueError or OSError: the record then says nothing.
    """
    try:
        fd = os.open(os.path.join(STATE, "profiles.json"),
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != OWNER_UID
                or info.st_mode & 0o022 or info.st_size > 64 * 1024):
            raise ValueError("not a root-controlled file")
        text = handle.read(64 * 1024)
    try:
        data = json.loads(text)
        if set(data) != {"version", "accounts"} or data["version"] != 1:
            raise ValueError("unknown record")
        for name, row in data["accounts"].items():
            if not (re.fullmatch(r"[a-z][a-z0-9._-]{0,31}", name)
                    and {"persona", "profile"} <= set(row) <= {"persona", "profile", "room", "state", "archive"}
                    and row.get("state", "connected") in ("adding", "connected", "disconnected")
                    and re.fullmatch(r"[a-z][a-z0-9-]{0,25}", row["persona"])
                    and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", row["profile"])
                    and ("room" not in row or re.fullmatch(r"![!-~]{1,254}", row["room"]))
                    and ("archive" not in row
                         or re.fullmatch(r"[a-z][a-z0-9-]{0,25}-[0-9]{8}T[0-9]{6}Z", row["archive"]))):
                raise ValueError("unknown record")
        return any(row["persona"] == persona and "archive" not in row for row in data["accounts"].values())
    except (TypeError, KeyError, AttributeError, RecursionError):
        raise ValueError("unknown record") from None
