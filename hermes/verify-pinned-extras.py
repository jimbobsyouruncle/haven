#!/usr/bin/env python3
"""Fail the image build unless a Hermes extra is fully installed in the pinned payload.

The image runs with HERMES_DISABLE_LAZY_INSTALLS=1 (issue #331), so an extra
that is not in the image can never be installed later. This check proves that
EXTRA (default "all") ships in the image:

  * the build's dependency record (INSTALL_DIR/installs/*/facts.json) lists
    EXTRA among the venv extras;
  * every requirement of EXTRA, expanded through nested hermes-agent[...]
    references in INSTALL_DIR/pyproject.toml, is installed, from a location
    inside INSTALL_DIR, and at the exact version wherever pyproject pins `==`.
    Transitive versions come from the upstream uv.lock, which the installer
    hash-verifies.

Run it with the payload's own interpreter (-I -B) so the search path is that
venv. Prints package names and versions only.

Usage: verify-pinned-extras.py [INSTALL_DIR] [EXTRA]
"""

from __future__ import annotations

import importlib.metadata
import json
import re
import sys
import tomllib
from pathlib import Path

NORM = re.compile(r"[-_.]+")
SELF = re.compile(r"^hermes-agent\[([^\]]+)\]$")
REQ = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?\s*([^;]*?)\s*(?:;\s*(.+))?$")


def _marker_applies(marker: str | None) -> bool:
    if not marker:
        return True
    try:
        from packaging.markers import Marker
    except ImportError:
        return True  # no evaluator: require the package (the safe direction)
    return bool(Marker(marker).evaluate())


def requirements(pyproject: dict, extra: str) -> list[str]:
    """The non-self requirements of EXTRA, nested hermes-agent[...] expanded."""
    declared = pyproject.get("project", {}).get("optional-dependencies", {})
    if extra not in declared:
        raise ValueError(f"extra {extra!r} is not declared in pyproject.toml")
    seen, pending, out = set(), [extra], []
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        for req in declared.get(name, ()):
            nested = SELF.match(req.strip())
            if nested:
                pending.extend(part.strip() for part in nested.group(1).split(","))
            else:
                out.append(req)
    return out


def recorded_extras(install_dir: Path) -> set[str]:
    found: set[str] = set()
    for facts in sorted((install_dir / "installs").glob("*/facts.json")):
        data = json.loads(facts.read_text(encoding="utf-8-sig"))
        found.update(data.get("packages", {}).get("venv", {}).get("extras", []) or [])
    return found


def verify(install_dir: Path, extra: str, search_path: list[str] | None = None) -> list[str]:
    """Return problems; empty when EXTRA is fully present inside INSTALL_DIR."""
    problems: list[str] = []
    root = install_dir.resolve()
    if extra not in recorded_extras(install_dir):
        problems.append(f"the build's dependency record does not list extra {extra!r}")
    with (install_dir / "pyproject.toml").open("rb") as f:
        reqs = requirements(tomllib.load(f), extra)
    locked: dict[str, set[str]] = {}
    lock_path = install_dir / "uv.lock"
    if lock_path.is_file():  # exact versions the installer hash-verified
        with lock_path.open("rb") as f:
            for package in tomllib.load(f).get("package", []):
                locked.setdefault(NORM.sub("-", package["name"]).lower(), set()).add(package["version"])
    else:
        problems.append(f"{lock_path} is missing")
    installed = {}
    for dist in importlib.metadata.distributions(path=search_path if search_path is not None else sys.path):
        installed.setdefault(NORM.sub("-", dist.metadata["Name"] or "").lower(), dist)
    for req in reqs:
        match = REQ.match(req)
        if not match:
            problems.append(f"cannot parse requirement {req!r}")
            continue
        name, _extras, spec, marker = match.groups()
        if not _marker_applies(marker):
            continue
        dist = installed.get(NORM.sub("-", name).lower())
        if dist is None:
            problems.append(f"{name} is not installed")
            continue
        location = Path(dist.locate_file("")).resolve()
        if not location.is_relative_to(root):
            problems.append(f"{name} is installed outside {install_dir}")
        pin = re.fullmatch(r"==\s*([^\s,]+)", spec or "")
        if pin and dist.version != pin.group(1):
            problems.append(f"{name} is {dist.version}, expected {pin.group(1)}")
        lock_versions = locked.get(NORM.sub("-", name).lower())
        if locked and lock_versions is None:
            problems.append(f"{name} is not in uv.lock")
        elif lock_versions and dist.version not in lock_versions:
            problems.append(f"{name} is {dist.version}, uv.lock has {', '.join(sorted(lock_versions))}")
    return problems


def main(argv: list[str]) -> int:
    install_dir = Path(argv[1] if len(argv) > 1 else "/opt/hermes-agent")
    extra = argv[2] if len(argv) > 2 else "all"
    try:
        problems = verify(install_dir, extra)
    except (OSError, ValueError) as exc:
        problems = [f"cannot verify extra {extra!r}: {exc}"]
    if problems:
        for problem in problems:
            print(f"pinned extra [{extra}]: {problem}", file=sys.stderr)
        return 1
    print(f"pinned extra [{extra}] is installed in {install_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
