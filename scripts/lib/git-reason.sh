#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# FILE: scripts/lib/git-reason.sh
# PURPOSE (plain English):
#   Turns the stderr of a failed git command into ONE short, credential-free
#   line, so a refresh failure in the deploy log says which step failed and
#   why instead of just "failed". Source it; do not run it.
#
#   git_reason "<captured stderr>"
#     Prints git's first `fatal:` / `error:` line (or, failing that, the first
#     non-empty line that is not a `hint:`), with:
#       - any URL userinfo replaced by <redacted>  (https://user:tok@host -> https://<redacted>@host)
#       - GitHub-style tokens replaced by <redacted>
#       - control characters removed
#       - the result cut to 200 characters
#     Prints "no error output" when git said nothing.
#
# SECURITY:
#   The input can contain a remote URL. Git usually redacts credentials itself,
#   but not in every version or message, so this file redacts again. The
#   output is safe for install.log and the terminal; it is never written to a
#   file another component mounts.
# ---------------------------------------------------------------------------

git_reason() {
  local text="${1:-}" line pick="" first=""
  while IFS= read -r line; do
    line="${line%$'\r'}"
    [[ -n "${line//[[:space:]]/}" ]] || continue
    case "$line" in
      fatal:*|error:*) pick="$line"; break ;;
      hint:*) continue ;;
    esac
    [[ -n "$first" ]] || first="$line"
  done <<<"$text"
  pick="${pick:-$first}"
  if [[ -z "$pick" ]]; then
    printf 'no error output'
    return 0
  fi
  pick="$(printf '%s' "$pick" \
    | LC_ALL=C sed -E \
        -e 's#([A-Za-z][A-Za-z0-9+.-]*://)[^/@[:space:]]+@#\1<redacted>@#g' \
        -e 's#(gh[pousr]_|github_pat_)[A-Za-z0-9_]+#<redacted>#g' \
    | LC_ALL=C tr -d '\000-\037\177')"
  printf '%s' "${pick:0:200}"
}
