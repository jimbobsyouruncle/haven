#!/usr/bin/env python3
"""Generate Haven's architectural maps with the pinned shared generator."""

import argparse
from pathlib import Path
import re
import subprocess
import sys

# The published per-map budget, enforced here after normalization. It is the
# only binding limit: scripts/check-agent-context.sh runs this wrapper.
# 56 KiB: 40 KiB ran out of headroom as the admin console grew (#372, PR #465)
# and 48 KiB as sign-in through Kanidm did (#690); the budget is a ceiling, so agents only read what the maps actually contain.
MAX_BYTES = 57344
# Normalization removes test case names, shell boilerplate and image pins, so
# the raw upstream output can be much larger than the result. Give upstream a
# wide sanity bound so it never fails a map that fits after normalization.
# 4x since #682: the raw index had reached 3x to within 3 bytes.
UPSTREAM_MAX_BYTES = 4 * MAX_BYTES


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("generator", type=Path)
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument("--output-dir", type=Path, default=Path("."))
    args = parser.parse_args()

    subprocess.run(
        [sys.executable, str(args.generator), "--root", str(args.root),
         "--output-dir", str(args.output_dir),
         "--max-bytes", str(UPSTREAM_MAX_BYTES)],
        check=True, stdout=subprocess.DEVNULL,
    )

    index = args.output_dir / "CODE_INDEX.md"
    # Dockerfile entries start with "- FROM". Keep the image name (including
    # any registry port), platform flag, stage alias and remainder of the line.
    reference = re.compile(
        r"^(- FROM\s+(?:--platform=\S+\s+)?)([^\s@]+)(?:@[^\s]+)?",
        re.IGNORECASE | re.MULTILINE,
    )

    def strip_pin(match):
        prefix, image = match.groups()
        if "$" in image:
            return match[0]
        repository, slash, name = image.rpartition("/")
        return prefix + repository + slash + name.split(":", 1)[0]

    original = index.read_text(encoding="utf-8")
    content = reference.sub(strip_pin, original)
    # Test files drop every symbol: helpers, cases (#549) and, since #629,
    # class names too. They are easy to find in the file and crowd the budget.
    # Production files are never touched; only paths whose basename is
    # test-*.sh, test-*.py or test_*.py are normalized.
    shell_test = re.compile(
        r"^## (?:[^\n]*/)?test-[^/\n]*\.sh\n(?:- [^\n]*\n)+", re.MULTILINE)
    content = shell_test.sub(lambda match: match[0].partition("\n")[0] + "\n", content)
    python_test = re.compile(
        r"^## (?:[^\n]*/)?(?:test_[^/\n]*|test-[^/\n]*)\.py\n(?:[ ]*- [^\n]*\n)+",
        re.MULTILINE,
    )
    content = python_test.sub(lambda match: match[0].partition("\n")[0] + "\n", content)
    # A test heading with nothing under it says only that the file exists,
    # which REPO_MAP.md already does (#630).
    bare_test = re.compile(
        r"^## (?:[^\n]*/)?(?:test-[^/\n]*\.sh|(?:test_|test-)[^/\n]*\.py)\n\n*(?=## |\Z)",
        re.MULTILINE)
    content = bare_test.sub("", content)
    # Drop the implicit self/cls parameter from method signatures. The class
    # heading above each method already says what it belongs to.
    method = re.compile(r"^([ ]*- (?:async )?def [^\s(]+\()(?:self|cls)(?:, |(?=\)))", re.MULTILINE)
    content = method.sub(r"\1", content)
    # Special methods such as __init__ say nothing that the class does not, and
    # a leading underscore marks a function as internal to its file (#631).
    special = re.compile(r"^[ ]*- (?:async )?def _\w*\([^\n]*\n", re.MULTILINE)
    content = special.sub("", content)
    # The same rule for shell functions.
    content = re.sub(r"^- _\w*\(\)\n", "", content, flags=re.MULTILINE)
    index.write_text(content, encoding="utf-8")
    # Enforce the published budget after normalization and report headroom.
    for path in (args.output_dir / "REPO_MAP.md", index):
        content = path.read_text(encoding="utf-8").replace(
            f"Size limit: {UPSTREAM_MAX_BYTES} bytes per file",
            f"Size limit: {MAX_BYTES} bytes per file", 1,
        )
        size = len(content.encode("utf-8"))
        if size > MAX_BYTES:
            sys.exit(f"{path.name} is {size} bytes, over the {MAX_BYTES}-byte "
                     "agent context limit in scripts/generate-agent-context.py")
        path.write_text(content, encoding="utf-8")
        print(f"{path.name}: {size} of {MAX_BYTES} bytes "
              f"({MAX_BYTES - size} bytes headroom)")


if __name__ == "__main__":
    main()
