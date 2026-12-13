#!/usr/bin/env bash
# criteria.sh — resolve the active review criteria ruleset for `review-council --criteria`.
#
# usage:
#   criteria.sh              bundled defaults + optional <repo>/review-rules.md (or review-cycle-rules.md)
#   criteria.sh <file>       explicit criteria file (standalone unless frontmatter sets `mode: append`)
#
# Frontmatter `mode` in an override/custom file:
#   mode: append   — default for repo auto-discovery; appends file body after bundled defaults
#   mode: replace  — default for an explicit <file>; ignores bundled defaults and uses file body alone
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
DEFAULTS="$HERE/../rules/default-review-rules.md"
[ -f "$DEFAULTS" ] || { echo "criteria.sh: missing bundled defaults at $DEFAULTS" >&2; exit 2; }

# Extract `mode` value from leading YAML frontmatter (`---` ... `---`), if present.
frontmatter_mode() {
  awk '
    NR == 1 && /^---[[:space:]]*$/ { fm = 1; next }
    fm && /^---[[:space:]]*$/ { exit }
    fm && /^[[:space:]]*mode:[[:space:]]*/ {
      sub(/^[[:space:]]*mode:[[:space:]]*/, "")
      sub(/[[:space:]]*(#.*)?$/, "")
      print
      exit
    }
    !fm { exit }
  ' "$1"
}

# Print file contents with leading YAML frontmatter stripped.
strip_frontmatter() {
  awk '
    NR == 1 && /^---[[:space:]]*$/ { fm = 1; next }
    fm && /^---[[:space:]]*$/ { fm = 0; skip_blank = 1; next }
    fm { next }
    skip_blank && /^[[:space:]]*$/ { next }
    { skip_blank = 0; print }
  ' "$1"
}

emit_merged() {  # file default-mode
  local file=$1 def_mode=$2 mode
  mode=$(frontmatter_mode "$file")
  mode=${mode:-$def_mode}
  case "$mode" in
    append)
      cat "$DEFAULTS"
      printf '\n'
      strip_frontmatter "$file" ;;
    replace)
      strip_frontmatter "$file" ;;
    *)
      echo "criteria.sh: invalid frontmatter mode '$mode' in $file (expected append or replace)" >&2
      exit 2 ;;
  esac
}

if [ $# -gt 1 ]; then
  echo "usage: criteria.sh [path]" >&2
  exit 2
elif [ $# -eq 1 ]; then
  case "$1" in
    ""|-*)
      echo "usage: criteria.sh [path]" >&2
      exit 2 ;;
  esac
  [ -f "$1" ] || { echo "criteria.sh: criteria file not found: $1" >&2; exit 2; }
  [ -s "$1" ] || { echo "criteria.sh: criteria file is empty: $1" >&2; exit 2; }
  emit_merged "$1" replace
else
  repo_root=$(git rev-parse --show-toplevel 2>/dev/null || pwd)
  if [ -s "$repo_root/review-rules.md" ]; then
    emit_merged "$repo_root/review-rules.md" append
  elif [ -s "$repo_root/review-cycle-rules.md" ]; then
    emit_merged "$repo_root/review-cycle-rules.md" append
  else
    cat "$DEFAULTS"
  fi
fi
