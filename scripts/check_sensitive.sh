#!/usr/bin/env bash
# Fail if the staged diff (default) or the whole tracked tree (--tree) matches .sensitive-patterns.
# .sensitive-patterns is gitignored: one extended regex per line, case-insensitive.
set -u
root=$(git rev-parse --show-toplevel); cd "$root"
pat=.sensitive-patterns
[ -f "$pat" ] || { echo "check_sensitive: $pat missing (see CLAUDE.md)"; exit 2; }
if [ "${1:-}" = "--tree" ]; then
  out=$(git ls-files -z | xargs -0 grep -I -n -i -E -f "$pat" -- 2>/dev/null)
else
  out=$(git diff --cached -U0 --no-color | grep -E '^\+' | grep -v '^+++' | grep -i -E -f "$pat")
fi
if [ -n "$out" ]; then echo "check_sensitive: sensitive pattern found:"; echo "$out" | head -40; exit 1; fi
echo "check_sensitive: clean"
