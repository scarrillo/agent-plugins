#!/usr/bin/env bash
# criteria.sh — resolve the active review criteria ruleset for `review-council --criteria`.
#
# usage:
#   criteria.sh [--base <ref> | --pr <N|url> [--repo <owner/repo>]]
#       bundled defaults + optional repo review-rules.md (or review-cycle-rules.md)
#   criteria.sh [--base <ref> | --pr <N|url> [--repo <owner/repo>]] <file>
#       explicit criteria file (standalone unless frontmatter sets `mode: append`)
#
# Trust model when no explicit <file> is passed:
#   --base <ref>   reads `<ref>:review-rules.md` (else `review-cycle-rules.md`) from
#                  local git so untrusted working-tree/branch diffs cannot rewrite criteria.
#   --pr <N|url>   queries `gh pr view` for the PR's actual base repository (`url`) and
#                  immutable `baseRefOid`, reading from local git if that commit object
#                  is present locally and otherwise from GitHub's `git/trees` + `git/blobs`
#                  API on the base repository (never fork `origin/<baseRefName>`).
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

# Validate frontmatter closure (if line 1 is `---`), print top-level frontmatter
# `mode` on line 1 (or empty), followed by the stripped body. Strips `\r` for
# CRLF files, ignores indented nested `mode:` keys, unquotes single/double-quoted
# scalars, and reads from stdin so `=` filenames are safe.
parse_criteria_stream() {  # label ; stdin = file contents
  local label=$1
  awk -v label="$label" '
    { sub(/\r$/, "") }
    NR == 1 && /^---[[:space:]]*$/ { fm = 1; closed = 0; next }
    fm && /^---[[:space:]]*$/ { fm = 0; closed = 1; skip_blank = 1; next }
    fm {
      if (!got_mode && /^mode:[[:space:]]*/) {
        line = $0
        sub(/^mode:[[:space:]]*/, "", line)
        if (line ~ /^"[^"\\]*"[[:space:]]*(#.*)?$/) {
          sub(/^"/, "", line)
          sub(/"[[:space:]]*(#.*)?$/, "", line)
        } else if (line ~ /^'\''[^'\'']*'\''[[:space:]]*(#.*)?$/) {
          sub(/^'\''/, "", line)
          sub(/'\''[[:space:]]*(#.*)?$/, "", line)
        } else {
          sub(/^#.*$/, "", line)
          sub(/[[:space:]]+#.*$/, "", line)
          sub(/[[:space:]]+$/, "", line)
        }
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

# Normalize a symlink target relative to `cur_path` inside the repo root.
# Rejects absolute paths, NUL/newlines, empty targets, or `..` escaping root.
resolve_rel_target() {  # cur_path target_rel -> prints normalized repo-relative path
  perl -e '
    my ($cur, $rel) = @ARGV;
    exit 1 if !defined($rel) || $rel eq "" || $rel =~ m{^/} || $rel =~ /[\r\n\0]/;
    my @base = split(m{/+}, $cur);
    pop @base;
    for my $seg (split(m{/+}, $rel)) {
      next if $seg eq "" || $seg eq ".";
      if ($seg eq "..") {
        exit 1 unless @base;
        pop @base;
      } else {
        push @base, $seg;
      }
    }
    exit 1 unless @base;
    print join("/", @base);
  ' "$1" "$2"
}

# Resolve `review-rules.md` (else `review-cycle-rules.md`) from a verified local
# git commit, skipping 0-byte primary files and dereferencing safe in-repo symlinks.
resolve_from_git_commit() {  # commit label_prefix
  local commit=$1 prefix=$2 cand cur hop line emode etype esha target size
  for cand in review-rules.md review-cycle-rules.md; do
    cur=$cand
    hop=0
    while :; do
      line=$(git ls-tree --full-tree "$commit" -- "$cur" 2>/dev/null | head -1)
      [ -n "$line" ] || {
        if [ "$hop" -gt 0 ]; then
          echo "criteria.sh: broken symlink ${prefix}:${cand} -> ${cur}" >&2
          exit 2
        fi
        break
      }
      emode=${line%% *}
      line=${line#* }
      etype=${line%% *}
      line=${line#* }
      esha=${line%%$'\t'*}
      case "$emode:$etype" in
        100644:blob|100755:blob)
          size=$(git cat-file -s "$esha" 2>/dev/null || echo 0)
          if [ "$size" -gt 0 ]; then
            TMP_BLOB=$(mktemp) || exit 2
            git cat-file blob "$esha" > "$TMP_BLOB" || { echo "criteria.sh: could not read ${prefix}:${cur}" >&2; exit 2; }
            emit_merged "$TMP_BLOB" "${prefix}:${cand}" append
            return 0
          fi
          break ;;
        120000:blob)
          hop=$((hop + 1))
          if [ "$hop" -gt 4 ]; then
            echo "criteria.sh: symlink loop resolving ${prefix}:${cand}" >&2
            exit 2
          fi
          target=$(git cat-file blob "$esha" 2>/dev/null) || exit 2
          cur=$(resolve_rel_target "$cur" "$target") || {
            echo "criteria.sh: unsafe symlink target '$target' in ${prefix}:${cand}" >&2
            exit 2
          } ;;
        *)
          echo "criteria.sh: unsupported git entry mode $emode for ${prefix}:${cur}" >&2
          exit 2 ;;
      esac
    done
  done
  cat "$DEFAULTS"
}

# Look up one path segment inside a GitHub `git/trees/<sha>` JSON payload.
# Prints "<mode>\t<type>\t<size>\t<sha>" if found, nothing if absent, or exits 2 on invalid JSON.
tree_entry_from_json() {  # name ; stdin = tree JSON
  perl -MJSON::PP -e '
    my ($want) = @ARGV;
    local $/;
    my $d = eval { decode_json(<STDIN>) };
    exit 2 unless ref $d eq "HASH" && ref $d->{tree} eq "ARRAY";
    for my $e (@{ $d->{tree} }) {
      next unless ref $e eq "HASH" && ($e->{path} // "") eq $want;
      my $sz = defined($e->{size}) ? $e->{size} : 0;
      print join("\t", ($e->{mode} // ""), ($e->{type} // ""), $sz, ($e->{sha} // ""));
      exit 0;
    }
  ' "$1"
}

# Walk slash-separated repo-relative path segments from `root_tree_json` via GitHub's
# non-recursive `git/trees` API. Prints "<mode>\t<type>\t<size>\t<sha>" or empty if absent.
lookup_github_path() {  # host owner_repo root_tree_json path
  local host=$1 owner_repo=$2 cur_tree=$3 rel_path=$4
  # Always pass the PR's own host: `gh api` otherwise follows GH_HOST, so a github.com PR
  # would be looked up on an Enterprise server when that is configured.
  local gh_args=(--hostname "$host")
  local rest=$rel_path seg entry emode etype esize esha
  while :; do
    if [[ "$rest" == */* ]]; then
      seg=${rest%%/*}
      rest=${rest#*/}
      entry=$(printf '%s' "$cur_tree" | tree_entry_from_json "$seg") || exit 2
      [ -n "$entry" ] || return 0
      emode=${entry%%$'\t'*}; entry=${entry#*$'\t'}
      etype=${entry%%$'\t'*}; entry=${entry#*$'\t'}
      esize=${entry%%$'\t'*}; esha=${entry#*$'\t'}
      [ "$emode" = "040000" ] && [ "$etype" = "tree" ] || return 0
      cur_tree=$(gh api ${gh_args[@]+"${gh_args[@]}"} "repos/${owner_repo}/git/trees/${esha}") \
        || { echo "criteria.sh: failed fetching tree ${owner_repo}@${esha}" >&2; exit 2; }
    else
      entry=$(printf '%s' "$cur_tree" | tree_entry_from_json "$rest") || exit 2
      [ -n "$entry" ] && printf '%s\n' "$entry"
      return 0
    fi
  done
}

# Resolve PR base criteria from GitHub's git/trees + git/blobs API when `base_sha`
# is not present in the local git object database (e.g. fork or single-branch clone).
resolve_from_github_pr() {  # pr_ref [repo_override]
  local pr_ref=$1 pr_repo=${2:-} pr_json meta gh_host owner_repo base_sha root_tree
  local rargs=()
  [ -n "$pr_repo" ] && rargs=(--repo "$pr_repo")
  pr_json=$(gh pr view "$pr_ref" ${rargs[@]+"${rargs[@]}"} --json baseRefOid,url) \
    || { echo "criteria.sh: failed to query PR '$pr_ref' via gh" >&2; exit 2; }
  meta=$(printf '%s' "$pr_json" | perl -MJSON::PP -e '
    local $/;
    my $d = eval { decode_json(<STDIN>) };
    exit 2 unless ref $d eq "HASH";
    my $sha = $d->{baseRefOid} // "";
    my $url = $d->{url} // "";
    exit 2 unless $sha =~ /\A[0-9a-fA-F]{40,64}\z/;
    exit 2 unless $url =~ m{\Ahttps?://([^/]+)/([^/]+/[^/]+)/pull/[0-9]+};
    print "$1\t$2\t$sha";
  ') || { echo "criteria.sh: could not parse baseRefOid/url for PR '$pr_ref'" >&2; exit 2; }
  gh_host=${meta%%$'\t'*}; meta=${meta#*$'\t'}
  owner_repo=${meta%%$'\t'*}; base_sha=${meta#*$'\t'}

  # Content-addressed fast path: if this exact immutable base commit exists locally,
  # its tree is identical to upstream's (never a diverged fork branch).
  if git rev-parse --verify "${base_sha}^{commit}" >/dev/null 2>&1; then
    resolve_from_git_commit "$base_sha" "${owner_repo}@${base_sha}"
    return 0
  fi

  local gh_args=(--hostname "$gh_host")  # see lookup_github_path: never defer to GH_HOST
  root_tree=$(gh api ${gh_args[@]+"${gh_args[@]}"} "repos/${owner_repo}/git/trees/${base_sha}") \
    || { echo "criteria.sh: failed fetching base tree ${owner_repo}@${base_sha}" >&2; exit 2; }

  local cand cur hop entry emode etype esize esha target
  for cand in review-rules.md review-cycle-rules.md; do
    cur=$cand
    hop=0
    while :; do
      entry=$(lookup_github_path "$gh_host" "$owner_repo" "$root_tree" "$cur") || exit 2
      if [ -z "$entry" ]; then
        if [ "$hop" -gt 0 ]; then
          echo "criteria.sh: broken symlink ${owner_repo}@${base_sha}:${cand} -> ${cur}" >&2
          exit 2
        fi
        break
      fi
      emode=${entry%%$'\t'*}; entry=${entry#*$'\t'}
      etype=${entry%%$'\t'*}; entry=${entry#*$'\t'}
      esize=${entry%%$'\t'*}; esha=${entry#*$'\t'}
      case "$emode:$etype" in
        100644:blob|100755:blob)
          if [ "${esize:-0}" -gt 0 ]; then
            TMP_BLOB=$(mktemp) || exit 2
            gh api ${gh_args[@]+"${gh_args[@]}"} -H "Accept: application/vnd.github.raw" \
              "repos/${owner_repo}/git/blobs/${esha}" > "$TMP_BLOB" \
              || { echo "criteria.sh: failed fetching blob ${owner_repo}@${esha}" >&2; exit 2; }
            emit_merged "$TMP_BLOB" "${owner_repo}@${base_sha}:${cand}" append
            return 0
          fi
          break ;;
        120000:blob)
          hop=$((hop + 1))
          if [ "$hop" -gt 4 ]; then
            echo "criteria.sh: symlink loop resolving ${owner_repo}@${base_sha}:${cand}" >&2
            exit 2
          fi
          target=$(gh api ${gh_args[@]+"${gh_args[@]}"} -H "Accept: application/vnd.github.raw" \
            "repos/${owner_repo}/git/blobs/${esha}") \
            || { echo "criteria.sh: failed fetching symlink blob ${owner_repo}@${esha}" >&2; exit 2; }
          cur=$(resolve_rel_target "$cur" "$target") || {
            echo "criteria.sh: unsafe symlink target '$target' in ${owner_repo}@${base_sha}:${cand}" >&2
            exit 2
          } ;;
        *)
          echo "criteria.sh: unsupported git entry mode $emode for ${owner_repo}@${base_sha}:${cur}" >&2
          exit 2 ;;
      esac
    done
  done
  cat "$DEFAULTS"
}

usage_err() {
  echo "usage: criteria.sh [--base <ref> | --pr <N|url> [--repo <owner/repo>]] [path]" >&2
  exit 2
}

base_ref=""
pr_ref=""
pr_repo=""
while [ $# -gt 0 ]; do
  case "$1" in
    --base)
      [ $# -ge 2 ] || usage_err
      base_ref=$2
      case "$base_ref" in
        ""|-*|*[\$\`\;\|\&\<\>\(\)]*)
          echo "criteria.sh: invalid --base ref '$base_ref'" >&2; exit 2 ;;
      esac
      shift 2 ;;
    --pr)
      [ $# -ge 2 ] || usage_err
      pr_ref=${2#\#}
      case "$pr_ref" in
        *[!0-9]*)
          case "$pr_ref" in
            https://*/pull/[0-9]*|http://*/pull/[0-9]*) ;;
            *) echo "criteria.sh: invalid --pr identifier '$pr_ref' (expected PR number or URL)" >&2; exit 2 ;;
          esac ;;
        "")
          echo "criteria.sh: invalid --pr identifier '$pr_ref'" >&2; exit 2 ;;
      esac
      shift 2 ;;
    --repo)
      [ $# -ge 2 ] || usage_err
      pr_repo=$2
      case "$pr_repo" in
        *[!A-Za-z0-9._/-]*|""|*/*/*)
          echo "criteria.sh: invalid --repo '$pr_repo' (expected owner/repo)" >&2; exit 2 ;;
        */*) ;;
        *)
          echo "criteria.sh: invalid --repo '$pr_repo' (expected owner/repo)" >&2; exit 2 ;;
      esac
      shift 2 ;;
    --help|-h)
      echo "usage: criteria.sh [--base <ref> | --pr <N|url> [--repo <owner/repo>]] [path]"
      exit 0 ;;
    --*)
      usage_err ;;
    *)
      break ;;
  esac
done

if [ -n "$base_ref" ] && [ -n "$pr_ref" ]; then
  echo "criteria.sh: --base and --pr are mutually exclusive" >&2
  exit 2
fi
if [ -n "$pr_repo" ] && [ -z "$pr_ref" ]; then
  echo "criteria.sh: --repo requires --pr" >&2
  exit 2
fi

if [ $# -gt 1 ]; then
  usage_err
elif [ $# -eq 1 ]; then
  case "$1" in ""|-*) usage_err ;; esac
  [ -f "$1" ] || { echo "criteria.sh: criteria file not found: $1" >&2; exit 2; }
  emit_merged "$1" "$1" replace
elif [ -n "$pr_ref" ]; then
  resolve_from_github_pr "$pr_ref" "$pr_repo"
elif [ -n "$base_ref" ]; then
  git rev-parse --verify "${base_ref}^{commit}" >/dev/null 2>&1 \
    || { echo "criteria.sh: unknown --base commit '$base_ref'" >&2; exit 2; }
  resolve_from_git_commit "$base_ref" "$base_ref"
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
