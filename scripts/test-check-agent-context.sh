#!/usr/bin/env bash
# Fixture test for scripts/check-agent-context.sh.
#
# Builds a throwaway git repository under a temp dir and asserts the exit
# codes of the check script. Needs no network. The real repository is never
# modified; a copy of the check script is placed inside the temp repo.
#
# Usage:
#   bash scripts/test-check-agent-context.sh <path-to-generate.py>
#
# Exit 0 when every case passes, non-zero otherwise. Exit 2 on usage error.
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "usage: bash scripts/test-check-agent-context.sh <path-to-generate.py>" >&2
  exit 2
fi

GENERATOR="$1"
if [ ! -f "$GENERATOR" ]; then
  echo "error: generator not found: $GENERATOR" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CHECK_SCRIPT="$SCRIPT_DIR/check-agent-context.sh"
if [ ! -f "$CHECK_SCRIPT" ]; then
  echo "error: check script not found: $CHECK_SCRIPT" >&2
  exit 2
fi

TMP_DIR=""
trap 'rm -rf "${TMP_DIR:-}"' EXIT

TMP_DIR="$(mktemp -d)"
TMP_REPO="$TMP_DIR/repo"
mkdir -p "$TMP_REPO/scripts" "$TMP_REPO/.github/workflows"

cat > "$TMP_REPO/DOCS.md" <<'EOF'
# Fixture documentation

A small markdown file used by the fixture test.
EOF

cat > "$TMP_REPO/tool.sh" <<'EOF'
#!/usr/bin/env bash
# Fixture shell tool.
set -euo pipefail

greet() {
  echo "hello"
}
EOF

cat > "$TMP_REPO/module.py" <<'EOF'
"""Fixture Python module."""


def add(a, b):
    """Return the sum of a and b."""
    return a + b
EOF

cat > "$TMP_REPO/.github/workflows/ci.yml" <<'EOF'
name: Fixture CI
on: push
jobs:
  build:
    runs-on: ubuntu-latest
EOF

cp "$CHECK_SCRIPT" "$TMP_REPO/scripts/check-agent-context.sh"

cp "$SCRIPT_DIR/generate-agent-context.py" "$TMP_REPO/scripts/"
cat > "$TMP_REPO/Dockerfile" <<'EOF'
FROM --platform=$BUILDPLATFORM registry.example:5000/library/python:3.12.16-slim@sha256:aaaa AS builder
FROM builder AS final
EOF

cat > "$TMP_REPO/scripts/test-fixture.sh" <<'EOF'
#!/usr/bin/env bash
fixture_helper() {
  true
}
check() {
  fixture_helper
}
check
EOF

cat > "$TMP_REPO/test_module.py" <<'EOF'
"""Fixture Python test file."""
from unittest import TestCase


class FakeThing:
    pass


class ModuleTests(TestCase):
    def fixture_setup(self):
        return 1

    def test_add(self):
        self.assertEqual(self.fixture_setup(), 1)
EOF

cat >> "$TMP_REPO/module.py" <<'EOF'


def test_shape(value):
    """A production helper whose name starts with test_."""
    return bool(value)
EOF

# Test-file helpers are dropped (#549); similarly named production files are not.
mkdir -p "$TMP_REPO/sub/test_support" "$TMP_REPO/lib"
printf '#!/usr/bin/env bash\nnested_helper() {\n  true\n}\n' > "$TMP_REPO/sub/test-nested.sh"
printf 'class NestedTests:\n    def nested_py_helper(self):\n        pass\n\ndef module_py_helper():\n    pass\n' > "$TMP_REPO/sub/test_nested.py"
printf '#!/usr/bin/env bash\nattest_helper() {\n  true\n}\n' > "$TMP_REPO/lib/attest-tool.sh"
printf 'def support_helper():\n    pass\n' > "$TMP_REPO/sub/test_support/util.py"
printf 'def contest_helper():\n    pass\n\nclass Contest:\n    def __init__(self, x):\n        pass\n\n    def enter(self, x):\n        pass\n' > "$TMP_REPO/lib/contest.py"
printf 'def only_a_helper():\n    pass\n' > "$TMP_REPO/sub/test_bare.py"

git -C "$TMP_REPO" init -q
git -C "$TMP_REPO" config user.name "fixture"
git -C "$TMP_REPO" config user.email "fixture@example.com"
python3 "$SCRIPT_DIR/generate-agent-context.py" "$GENERATOR" --root "$TMP_REPO" --output-dir "$TMP_REPO" >/dev/null
git -C "$TMP_REPO" add -A
git -C "$TMP_REPO" commit -q -m "fixture: init"

regen_into_repo() {
  python3 "$SCRIPT_DIR/generate-agent-context.py" "$GENERATOR" --root "$TMP_REPO" --output-dir "$TMP_REPO" >/dev/null
}

commit_if_staged() {
  if ! git -C "$TMP_REPO" diff --cached --quiet; then
    git -C "$TMP_REPO" commit -q -m "fixture: update"
  fi
}

restore_fresh() {
  git -C "$TMP_REPO" reset -q --hard HEAD
  git -C "$TMP_REPO" clean -qfd
  regen_into_repo
  git -C "$TMP_REPO" add -A
  commit_if_staged
}

run_check() {
  local rc=0
  bash "$TMP_REPO/scripts/check-agent-context.sh" "$1" >"$TMP_DIR/out.txt" 2>&1 || rc=$?
  echo "$rc"
}

FAILURES=0
check_case() {
  local name="$1" expected="$2" actual="$3"
  if [ "$actual" -eq "$expected" ]; then
    echo "PASS: $name (exit $actual)"
  else
    echo "FAIL: $name (expected $expected, got $actual)"
    sed 's/^/      /' "$TMP_DIR/out.txt" || true
    FAILURES=$((FAILURES + 1))
  fi
}

# Initial fresh state.
restore_fresh

# Case 1: fresh -> 0
check_case "fresh maps" 0 "$(run_check "$GENERATOR")"

# Case 2: docs-only change -> 1
sed -i 's/^# Fixture documentation$/# Fixture documentation (edited)/' "$TMP_REPO/DOCS.md"
check_case "docs-only change" 1 "$(run_check "$GENERATOR")"
restore_fresh

# Case 3: code-only change -> 1
cat >> "$TMP_REPO/tool.sh" <<'EOF'

extra_fn() {
  echo "extra"
}
EOF
check_case "code-only change" 1 "$(run_check "$GENERATOR")"
restore_fresh

# Case 4: new workflow file -> 1
cat > "$TMP_REPO/.github/workflows/extra.yml" <<'EOF'
name: Fixture Extra
on: push
jobs:
  extra:
    runs-on: ubuntu-latest
EOF
git -C "$TMP_REPO" add .github/workflows/extra.yml
check_case "new workflow file" 1 "$(run_check "$GENERATOR")"
restore_fresh

# Case 5: missing map -> 1
rm -f "$TMP_REPO/REPO_MAP.md"
check_case "missing map" 1 "$(run_check "$GENERATOR")"
restore_fresh

# Case 6: tracked CONSOLIDATED_DOCS.md -> 1
printf '# Consolidated\n' > "$TMP_REPO/CONSOLIDATED_DOCS.md"
git -C "$TMP_REPO" add CONSOLIDATED_DOCS.md
git -C "$TMP_REPO" commit -q -m "fixture: add consolidated dump"
check_case "tracked CONSOLIDATED dump" 1 "$(run_check "$GENERATOR")"
git -C "$TMP_REPO" rm -q -f CONSOLIDATED_DOCS.md
git -C "$TMP_REPO" commit -q -m "fixture: remove consolidated dump"
restore_fresh

# Keep structural details while removing the mutable image reference parts.
if ! grep -Fxq -- "- FROM --platform=\$BUILDPLATFORM registry.example:5000/library/python AS builder" "$TMP_REPO/CODE_INDEX.md"; then
  echo "FAIL: Dockerfile image name, platform and stage missing"
  exit 1
fi

if grep -Fxq '## scripts/test-fixture.sh' "$TMP_REPO/CODE_INDEX.md" ||
   ! grep -Fq -- 'test-fixture.sh' "$TMP_REPO/REPO_MAP.md" ||
   grep -Fxq -- '- fixture_helper()' "$TMP_REPO/CODE_INDEX.md" ||
   grep -Fxq -- '- check()' "$TMP_REPO/CODE_INDEX.md" ||
   ! grep -Fxq -- '- greet()' "$TMP_REPO/CODE_INDEX.md"; then
  echo "FAIL: shell test helpers must be dropped and production symbols kept"
  exit 1
fi

# Nested test paths are normalized too; production lookalikes are not.
if grep -Fxq '## sub/test-nested.sh' "$TMP_REPO/CODE_INDEX.md" ||
   grep -Fxq '## sub/test_nested.py' "$TMP_REPO/CODE_INDEX.md" ||
   grep -Fq -- '- class NestedTests' "$TMP_REPO/CODE_INDEX.md" ||
   grep -Fq -- 'nested_helper' "$TMP_REPO/CODE_INDEX.md" ||
   grep -Fq -- 'nested_py_helper' "$TMP_REPO/CODE_INDEX.md" ||
   grep -Fq -- 'module_py_helper' "$TMP_REPO/CODE_INDEX.md" ||
   grep -Fq -- '__init__' "$TMP_REPO/CODE_INDEX.md" ||
   ! grep -Fxq -- '  - def enter(x)' "$TMP_REPO/CODE_INDEX.md" ||
   ! grep -Fxq -- '- attest_helper()' "$TMP_REPO/CODE_INDEX.md" ||
   ! grep -Fq -- 'def support_helper(' "$TMP_REPO/CODE_INDEX.md" ||
   ! grep -Fq -- 'def contest_helper(' "$TMP_REPO/CODE_INDEX.md"; then
  echo "FAIL: nested test files must drop helpers; production lookalikes stay indexed"
  exit 1
fi

# A Python test file with no class leaves no bare heading; REPO_MAP keeps it.
if grep -Fxq '## sub/test_bare.py' "$TMP_REPO/CODE_INDEX.md" ||
   ! grep -Fq -- 'test_bare.py' "$TMP_REPO/REPO_MAP.md"; then
  echo "FAIL: a bare Python test heading must be dropped from CODE_INDEX.md only"
  exit 1
fi

# Output is deterministic: a second generation is byte-identical.
mkdir -p "$TMP_DIR/again"
python3 "$SCRIPT_DIR/generate-agent-context.py" "$GENERATOR" --root "$TMP_REPO" --output-dir "$TMP_DIR/again" >/dev/null
if ! cmp -s "$TMP_DIR/again/CODE_INDEX.md" "$TMP_REPO/CODE_INDEX.md" ||
   ! cmp -s "$TMP_DIR/again/REPO_MAP.md" "$TMP_REPO/REPO_MAP.md"; then
  echo "FAIL: regeneration is not deterministic"
  exit 1
fi

# Python test files are left to REPO_MAP, classes and all (#629). Non-test
# modules keep every symbol.
if grep -Fxq '## test_module.py' "$TMP_REPO/CODE_INDEX.md" ||
   ! grep -Fq -- 'test_module.py' "$TMP_REPO/REPO_MAP.md" ||
   grep -Fq -- '- class ModuleTests(TestCase)' "$TMP_REPO/CODE_INDEX.md" ||
   grep -Fq -- '- class FakeThing' "$TMP_REPO/CODE_INDEX.md" ||
   grep -Fq -- 'fixture_setup' "$TMP_REPO/CODE_INDEX.md" ||
   grep -Fq -- '- def test_add(' "$TMP_REPO/CODE_INDEX.md" ||
   ! grep -Fq -- '- def test_shape(value)' "$TMP_REPO/CODE_INDEX.md"; then
  echo "FAIL: Python test files must drop every symbol, and modules keep theirs"
  exit 1
fi

# One size limit: the wrapper's MAX_BYTES is published in both map headers
# and is the limit that local regeneration and the check enforce.
LIMIT="$(sed -n 's/^MAX_BYTES = \([0-9][0-9]*\)$/\1/p' "$SCRIPT_DIR/generate-agent-context.py")"
if [ -z "$LIMIT" ]; then
  echo "FAIL: MAX_BYTES not found in generate-agent-context.py"
  exit 1
fi
for name in REPO_MAP.md CODE_INDEX.md; do
  if ! grep -Fq "Size limit: $LIMIT bytes per file" "$TMP_REPO/$name"; then
    echo "FAIL: $name does not publish the $LIMIT-byte limit"
    exit 1
  fi
done
run_check "$GENERATOR" >/dev/null
if ! grep -Eq "^CODE_INDEX\.md: [0-9]+ of $LIMIT bytes \([0-9]+ bytes headroom\)$" "$TMP_DIR/out.txt"; then
  echo "FAIL: the check does not report map headroom against $LIMIT bytes"
  exit 1
fi

# Normalization, not the upstream generator, decides. A raw map well over the
# published limit that fits once test case names are omitted must pass (#372).
UPSTREAM="$(sed -n 's/^UPSTREAM_MAX_BYTES = \(.*\)$/\1/p' "$SCRIPT_DIR/generate-agent-context.py")"
if [ "$UPSTREAM" != "4 * MAX_BYTES" ]; then
  echo "FAIL: UPSTREAM_MAX_BYTES must stay a wide bound (4 * MAX_BYTES), got '$UPSTREAM'"
  exit 1
fi
padding="$(printf '%085d' 0)"
count=$(( (LIMIT + 4096) / 100 + 1 ))
{
  echo 'from unittest import TestCase'
  echo 'class BulkTests(TestCase):'
  for i in $(seq -w 1 "$count"); do
    printf '    def test_case_%s_%s(self):\n        pass\n' "$i" "$padding"
  done
} > "$TMP_REPO/test_bulk.py"
git -C "$TMP_REPO" add test_bulk.py
mkdir -p "$TMP_DIR/raw"
python3 "$GENERATOR" --root "$TMP_REPO" --output-dir "$TMP_DIR/raw" --max-bytes 1000000 >/dev/null
raw="$(wc -c < "$TMP_DIR/raw/CODE_INDEX.md")"
if [ "$raw" -le $((LIMIT + 4096)) ] || [ "$raw" -gt $((2 * LIMIT)) ]; then
  echo "FAIL: test-case fixture is $raw bytes, outside ($((LIMIT + 4096)), $((2 * LIMIT))]"
  exit 1
fi
regen_rc=0
regen_into_repo 2>"$TMP_DIR/out.txt" || regen_rc=$?
if [ "$regen_rc" -ne 0 ] || grep -Fq -- 'test_case_' "$TMP_REPO/CODE_INDEX.md"; then
  echo "FAIL: a $raw-byte raw map that fits after normalization was rejected"
  sed 's/^/      /' "$TMP_DIR/out.txt" || true
  exit 1
fi
echo "PASS: a $raw-byte raw map that fits after normalization is accepted"
check_case "raw map over the limit, fits after normalization" 0 "$(run_check "$GENERATOR")"
restore_fresh

# A map just over the published limit, but within the upstream generator's
# bound, must fail both a local regeneration and the check.
base="$(wc -c < "$TMP_REPO/CODE_INDEX.md")"
# Each "- fn_NNN_<85 digits>()" index line is 97 bytes.
count=$(( (LIMIT + 1024 - base) / 97 + 1 ))
{
  echo '#!/usr/bin/env bash'
  for i in $(seq -w 1 "$count"); do
    printf 'fn_%s_%s() {\n  true\n}\n' "$i" "$padding"
  done
} > "$TMP_REPO/big.sh"
git -C "$TMP_REPO" add big.sh
python3 "$GENERATOR" --root "$TMP_REPO" --output-dir "$TMP_DIR/raw" --max-bytes 1000000 >/dev/null
raw="$(wc -c < "$TMP_DIR/raw/CODE_INDEX.md")"
if [ "$raw" -le "$LIMIT" ] || [ "$raw" -gt $((LIMIT + 2048)) ]; then
  echo "FAIL: overflow fixture is $raw bytes, outside ($LIMIT, $((LIMIT + 2048))]"
  exit 1
fi
regen_rc=0
regen_into_repo 2>"$TMP_DIR/out.txt" || regen_rc=$?
if [ "$regen_rc" -eq 0 ] || ! grep -Fq "over the $LIMIT-byte agent context limit" "$TMP_DIR/out.txt"; then
  echo "FAIL: local regeneration accepted a $raw-byte map over the $LIMIT-byte limit"
  exit 1
fi
echo "PASS: local regeneration rejects a $raw-byte map"
check_case "map over the shared limit" 2 "$(run_check "$GENERATOR")"
restore_fresh

# Image tag and digest bumps keep the structure fresh.
sed -i 's/3.12.16-slim@sha256:aaaa/3.12.17-slim@sha256:bbbb/' "$TMP_REPO/Dockerfile"
check_case "Dockerfile pin changes" 0 "$(run_check "$GENERATOR")"
sed -i 's/AS final/AS release/' "$TMP_REPO/Dockerfile"
check_case "Dockerfile stage change" 1 "$(run_check "$GENERATOR")"
restore_fresh
sed -i 's|library/python|library/ruby|' "$TMP_REPO/Dockerfile"
check_case "Dockerfile image repository change" 1 "$(run_check "$GENERATOR")"
restore_fresh

# A bad generator path is a usage error.
check_case "bad generator path" 2 "$(run_check "$TMP_DIR/does-not-exist.py")"

if [ "$FAILURES" -ne 0 ]; then
  echo "FAILURES: $FAILURES" >&2
  exit 1
fi
echo "All fixture cases passed."
exit 0
