#!/usr/bin/env bash
# criteria.sh — resolve the active review criteria ruleset for `review-council --criteria`.
#
# usage:
#   criteria.sh [--base <ref>]          bundled defaults + optional repo review-rules.md (or review-cycle-rules.md)
#   criteria.sh [--base <ref>] <file>   explicit criteria file (standalone unless frontmatter sets `mode: append`)
#
# When `--base <ref>` is given and no explicit <file> was passed, repo rules are
# read from `<ref>:review-rules.md` (or `<ref>:review-cycle-rules.md`) via git
# rather than the live working tree, so untrusted changes under review cannot
# rewrite or replace their own review criteria.
#
# Frontmatter `mode` in an override/custom file:
#   mode: append   — default for repo auto-discovery; appends file body after bundled defaults
#   mode: replace  — default for an explicit <file>; ignores bundled defaults and uses file body alone
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
DEFAULTS="$HERE/../rules/default-review-rules.md"
[ -f "$DEFAULTS" ] && [ -r "$DEFAULTS" ] || { echo "criteria.sh: missing bundled defaults at $DEFAULTS" >&2; exit 2; }

TMP_BLOB=""
cleanup() { [ -n "$TMP_BLOB" ] && rm -f "$TMP_BLOB"; }
trap cleanup EXIT

# Validate frontmatter closure (if line 1 is `---`), print frontmatter `mode` on
# line 1 (or empty), followed by the stripped body. Exits 2 on unclosed
# frontmatter. Always reads from stdin so filenames containing `=` are never
# treated as awk variable assignments.
parse_criteria_stream() {  # label ; stdin = file contents
  local label=$1
  awk -v label="$label" '
    NR == 1 && /^---[[:space:]]*$/ { fm = 1; closed = 0; next }
    fm && /^---[[:space:]]*$/ { fm = 0; closed = 1; skip_blank = 1; next }
    fm {
      if (!got_mode && /^[[:space:]]*mode:[[:space:]]*/) {
        line = $0
        sub(/^[[:space:]]*mode:[[:space:]]*/, "", line)
        sub(/[[:space:]]*(#.*)?$/, "", line)
        mode = line
        got_mode = 1
      }
      next
    }
    skip_blank && /^[[:space:]]*$/ { next }
    { skip_blank = 0; body = body $0 "\n" }
    END {
      if (fm && !closed) {
        printf "criteria.sh: unclosed YAML frontmatter in %s\n", label > "/dev/stderr"
        exit 2
      }
      printf "%s\n%s", mode, body
    }
  '
}

emit_merged() {  # file label default-mode
  local file=$1 label=$2 def_mode=$3 parsed mode body
  [ -f "$file" ] && [ -r "$file" ] || { echo "criteria.sh: cannot read criteria file: $label" >&2; exit 2; }
  [ -s "$file" ] || { echo "criteria.sh: criteria file is empty: $label" >&2; exit 2; }
  parsed=$(parse_criteria_stream "$label" < "$file") || exit 2
  mode=${parsed%%$'\n'*}
  if [[ "$parsed" == *$'\n'* ]]; then body=${parsed#*$'\n'}; else body=""; fi
  if ! printf '%s' "$body" | grep -q '[^[:space:]]'; then
    echo "criteria.sh: criteria body is empty in $label" >&2
    exit 2
  fi
  mode=${mode:-$def_mode}
  case "$mode" in
    append)
      cat "$DEFAULTS"
      printf '\n%s\n' "$body" ;;
    replace)
      printf '%s\n' "$body" ;;
    *)
      echo "criteria.sh: invalid frontmatter mode '$mode' in $label (expected append or replace)" >&2
      exit 2 ;;
  esac
}

base_ref=""
if [ "${1:-}" = "--base" ]; then
  [ $# -ge 2 ] || { echo "usage: criteria.sh [--base <ref>] [path]" >&2; exit 2; }
  base_ref=$2
  case "$base_ref" in
    ""|-*|*[\$\`\;\|\&\<\>\(\)]*)
      echo "criteria.sh: invalid --base ref '$base_ref'" >&2
      exit 2 ;;
  esac
  shift 2
fi

if [ $# -gt 1 ]; then
  echo "usage: criteria.sh [--base <ref>] [path]" >&2
  exit 2
elif [ $# -eq 1 ]; then
  case "$1" in
    ""|-*)
      echo "usage: criteria.sh [--base <ref>] [path]" >&2
      exit 2 ;;
  esac
  [ -f "$1" ] || { echo "criteria.sh: criteria file not found: $1" >&2; exit 2; }
  emit_merged "$1" "$1" replace
elif [ -n "$base_ref" ]; then
  git rev-parse --verify "${base_ref}^{commit}" >/dev/null 2>&1 \
    || { echo "criteria.sh: unknown --base commit '$base_ref'" >&2; exit 2; }
  chosen=""
  for cand in review-rules.md review-cycle-rules.md; do
    if [ "$(git cat-file -t "${base_ref}:${cand}" 2>/dev/null || true)" = blob ]; then
      chosen=$cand
      break
    fi
  done
  if [ -n "$chosen" ]; then
    TMP_BLOB=$(mktemp) || exit 2
    git show "${base_ref}:${chosen}" > "$TMP_BLOB" || { echo "criteria.sh: could not read ${base_ref}:${chosen}" >&2; exit 2; }
    if [ -s "$TMP_BLOB" ]; then
      emit_merged "$TMP_BLOB" "${base_ref}:${chosen}" append
    else
      cat "$DEFAULTS"
    fi
  else
    cat "$DEFAULTS"
  fi
else
  repo_root=$(git rev-parse --show-toplevel 2>/dev/null || pwd)
  if [ -f "$repo_root/review-rules.md" ] && [ -s "$repo_root/review-rules.md" ]; then
    emit_merged "$repo_root/review-rules.md" "$repo_root/review-rules.md" append
  elif [ -f "$repo_root/review-cycle-rules.md" ] && [ -s "$repo_root/review-cycle-rules.md" ]; then
    emit_merged "$repo_root/review-cycle-rules.md" "$repo_root/review-cycle-rules.md" append
  else
    cat "$DEFAULTS"
  fi
fi
