#!/usr/bin/env python3
"""Fail the image build unless the Matrix lock files agree with the pinned Hermes.

usage: verify_lock.py <hermes install dir> <lock dir>

The optional layer installs from these files, not from Hermes' own lock, so a
Hermes pin bump must not leave them behind (ADR-0015, #630).
"""
import importlib.metadata
import re
import sys
import tomllib
from pathlib import Path

LOCKS = ("requirements.lock", "build-requirements.lock")


class Mismatch(Exception):
    pass


def entries(text):
    """{name: (version, {hashes})} from a hashed requirements file."""
    found = {}
    for line in text.replace("\\\n", " ").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        pin, *hashes = line.split()
        name, sep, version = pin.partition("==")
        if not sep or not hashes or not all(
                re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", h) for h in hashes):
            raise Mismatch(f"not an exact pin with sha256 hashes: {pin}")
        found[name] = (version, {h.removeprefix("--hash=") for h in hashes})
    return found


def header(text, key):
    match = re.search(rf"^# {key}: (.+)$", text, re.MULTILINE)
    if not match:
        raise Mismatch(f"requirements.lock has no '# {key}:' line")
    return match[1].split()


def verify(install_dir, lock_dir, installed_version=importlib.metadata.version):
    upstream = {p["name"]: p for p in tomllib.loads((install_dir / "uv.lock").read_text())["package"]}
    project = tomllib.loads((install_dir / "pyproject.toml").read_text())["project"]
    extra = [r.split(";")[0].strip() for r in project["optional-dependencies"]["matrix"]]
    text = (lock_dir / LOCKS[0]).read_text()
    if header(text, "matrix-extra") != extra:
        raise Mismatch(f"Hermes' matrix extra is now {extra}")
    for lock in LOCKS:
        for name, (version, hashes) in entries((lock_dir / lock).read_text()).items():
            package = upstream.get(name, {})
            known = {w["hash"] for w in package.get("wheels", [])}
            if package.get("version") != version or not hashes <= known:
                raise Mismatch(f"{lock}: {name}=={version} or a hash is not in Hermes' uv.lock")
    url, digest = (lock_dir / "python-olm.lock").read_text().split()[-2:]
    sdist = upstream.get("python-olm", {}).get("sdist", {})
    if (sdist.get("url"), sdist.get("hash")) != (url, f"sha256:{digest}"):
        raise Mismatch("python-olm.lock is not Hermes' python-olm source archive")
    # A direct pin the lock leaves out (aiohttp) must already be in the payload.
    locked = entries(text)
    for requirement in extra:
        name, version = re.fullmatch(r"([A-Za-z0-9_-]+)(?:\[[^\]]*\])?==(.+)", requirement).groups()
        if name == "python-olm" or name in locked and locked[name][0] == version:
            continue
        if name in locked or installed_version(name) != version:
            raise Mismatch(f"{requirement} is neither locked nor installed at that version")


def main(argv):
    try:
        verify(Path(argv[0]), Path(argv[1]))
    except (Mismatch, OSError, KeyError, ValueError, AttributeError,
            importlib.metadata.PackageNotFoundError) as exc:
        print(f"matrix lock check failed: {exc}", file=sys.stderr)
        return 1
    print("matrix lock agrees with the pinned Hermes uv.lock")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
