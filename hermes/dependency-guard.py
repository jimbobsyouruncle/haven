#!/usr/bin/env python3
"""Flag (or refuse) a Hermes dependency selection that loads code from the data volume.

Hermes' package manager (pm) keeps per-install dependency state under
$HERMES_HOME/installs/<install key>/. HERMES_HOME is the hermes_data volume
(/root/.hermes), so a dependency generation committed there is writable by the
runtime uid and survives image rebuilds. At WebUI boot, hermes_bootstrap calls
pm.environments.activate_dependencies(), which puts the COMMITTED generation's
site-packages first on sys.path. A generation committed on the volume (for
example by an earlier on-demand install of an optional extra) therefore makes
PID 1 run Python from the data volume instead of the pinned /opt install.

This check uses pm's own resolver, read-only, and reports where the committed
selection points. It prints container paths only, never file contents.

Modes (HAVEN_HERMES_DEPENDENCY_GUARD):
  warn     (default) print a warning and exit 0, so an existing deployment
           keeps starting while the owner quarantines the stale state;
  enforce  exit 1, so the container does not start on that code.
Any other value is treated as enforce.

Usage: dependency-guard.py [INSTALL_DIR]   (default /opt/hermes-agent)
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

DEFAULT_INSTALL_DIR = "/opt/hermes-agent"
PREFIX = "haven dependency guard"


def _inside(path: Path, root: Path) -> bool:
    return path.resolve().is_relative_to(root.resolve())


def find_problem(install_dir: Path) -> str | None:
    """Return a one-line problem description, or None when the selection is pinned."""
    sys.path.insert(0, str(install_dir))
    try:
        from pm.environments import committed_venv
        venv = committed_venv(install_dir)
    except Exception as exc:  # any resolver failure is reported, never ignored
        return f"cannot resolve the committed dependency environment ({type(exc).__name__})"
    if venv is None or _inside(Path(venv), install_dir):
        return None
    return (f"the committed dependency environment {venv} is outside the pinned "
            f"install {install_dir}, so Hermes would load Python from it")


def main(argv: list[str]) -> int:
    install_dir = Path(argv[1] if len(argv) > 1 else DEFAULT_INSTALL_DIR)
    mode = os.environ.get("HAVEN_HERMES_DEPENDENCY_GUARD", "").strip() or "warn"
    problem = find_problem(install_dir)
    if problem is None:
        return 0
    if mode == "warn":
        print(f"{PREFIX}: WARNING: {problem}. Quarantine it with the reviewed "
              "procedure in hermes/README.md.", file=sys.stderr)
        return 0
    print(f"{PREFIX}: refusing to start: {problem}. Quarantine it with the "
          "reviewed procedure in hermes/README.md.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
