#!/usr/bin/env bash
# help.sh — print a fast, context-aware `/review-council` Quick Reference.
# Accepts: help.sh [help|--help|-h|?]
set -u

HERE=$(cd "$(dirname "$0")" && pwd)
SETTINGS="$HERE/settings.sh"

# 1. Single-pass CLI detection across PATH (uses lstat + EPERM fallback only when
# `command -v` misses, so sandbox-protected symlink targets like ~/.local/bin/claude
# under macOS Seatbelt still register while broken symlinks (ENOENT) do not).
detected=()
need_perl_probe=()
for entry in "codex:codex" "claude:claude" "copilot:copilot" "agy:antigravity (agy)"; do
  bin=${entry%%:*}
  if command -v "$bin" >/dev/null 2>&1; then
    detected+=("ok:$entry")
  else
    need_perl_probe+=("$bin")
  fi
done

perl_found=""
if [ "${#need_perl_probe[@]}" -gt 0 ]; then
  perl_found=$(perl -MErrno=EPERM -e '
    my @dirs = grep { length } split /:/, ($ENV{PATH} // "");
    BIN: for my $b (@ARGV) {
      for my $d (@dirs) {
        my $p = "$d/$b";
        next unless lstat($p);
        if (-x $p || (!stat($p) && $! == EPERM)) { print "$b\n"; next BIN }
      }
    }
  ' "${need_perl_probe[@]}" 2>/dev/null || true)
fi

present_labels=()
missing_labels=()
for entry in "codex:codex" "claude:claude" "copilot:copilot" "agy:antigravity (agy)"; do
  bin=${entry%%:*}
  label=${entry#*:}
  is_present=0
  for d in ${detected[@]+"${detected[@]}"}; do
    [ "$d" = "ok:$entry" ] && { is_present=1; break; }
  done
  if [ "$is_present" = 0 ] && [ -n "$perl_found" ]; then
    printf '%s\n' "$perl_found" | grep -qxF "$bin" && is_present=1
  fi
  if [ "$is_present" = 1 ]; then
    present_labels+=("$label")
  else
    missing_labels+=("$label")
  fi
done

join_by_comma() {
  local out="" item
  for item in "$@"; do out="${out:+$out, }$item"; done
  printf '%s' "$out"
}

if [ "${#present_labels[@]}" -gt 0 ]; then
  cli_line=$(join_by_comma "${present_labels[@]}")
  if [ "${#missing_labels[@]}" -gt 0 ]; then
    cli_line="$cli_line (not on PATH: $(join_by_comma "${missing_labels[@]}"))"
  fi
else
  cli_line="none detected on PATH (expected: codex, claude, copilot, agy)"
fi

# 2. Single-pass git context + focus hint (1 `git status --porcelain=v2 --branch` call).
branch=""
default_br="main"
dirty_count=0
unpushed_count=0
branch_count=0
open_pr=""
repo_line=""
focus_hint="concurrency, trust boundaries, and error handling"

git_porcelain=$(git status --porcelain=v2 --branch --untracked-files=all 2>/dev/null || true)
if [ -n "$git_porcelain" ]; then
  def_ref=$(git symbolic-ref -q --short refs/remotes/origin/HEAD 2>/dev/null || true)
  def_ref=${def_ref#origin/}
  [ -n "$def_ref" ] && default_br=$def_ref

  parsed_git=$(printf '%s\n' "$git_porcelain" | perl -e '
    my ($head, $ahead, $dirty) = ("", 0, 0);
    my (@topics, %seen);
    while (<STDIN>) {
      chomp;
      if (/^# branch\.head (.+)$/) { $head = $1 eq "(detached)" ? "" : $1; next }
      if (/^# branch\.ab \+(\d+) /) { $ahead = $1 + 0; next }
      next if /^#/;
      $dirty++;
      my $p = "";
      if (/^\? (.+)$/) { $p = $1 }
      elsif (/^2 \S+ \S+ \S+ \S+ \S+ \S+ \S+ \S+ ([^\t]+)/) { $p = $1 }
      elsif (/^[1u] .* (\S+)$/) { $p = $1 }
      next unless length $p;
      my ($base) = $p =~ m{([^/]+)$};
      next if !$base || $base =~ /^(README|SKILL|CHANGELOG|LICENSE|index|mod)\./i;
      $base =~ s/\.[A-Za-z0-9]+$// if $base !~ /\.(sh|env)$/;
      if (length($base) >= 3 && !$seen{lc $base}++ && @topics < 2) {
        push @topics, $base;
      }
    }
    print join("\t", $head, $ahead, $dirty, join(" and ", @topics));
  ')
  branch=${parsed_git%%$'\t'*}; rest=${parsed_git#*$'\t'}
  unpushed_count=${rest%%$'\t'*}; rest=${rest#*$'\t'}
  dirty_count=${rest%%$'\t'*}; dirty_topics=${rest#*$'\t'}

  if [ -n "$dirty_topics" ]; then
    focus_hint="$dirty_topics edge cases and error handling"
  elif [ -n "$branch" ] && [ "$branch" != "$default_br" ]; then
    slug=${branch##*/}
    slug=${slug//-/ }
    focus_hint="$slug edge cases and regressions"
  fi

  if [ -n "$branch" ] && [ "$branch" != "$default_br" ]; then
    if git rev-parse --verify "origin/$default_br" >/dev/null 2>&1; then
      branch_count=$(git rev-list --count "origin/$default_br..HEAD" 2>/dev/null || echo 0)
    fi
    # Cap optional gh lookup at 1s; silently skipped when offline or sandboxed.
    # Must fork + kill the child process group from the Perl parent (`alarm 1; exec`
    # does not work on `gh` because Go's runtime catches and ignores SIGALRM).
    if command -v gh >/dev/null 2>&1; then
      pr_json=$(perl -e '
        my $pid = fork // exit 1;
        if ($pid == 0) { setpgrp(0, 0); exec {$ARGV[0]} @ARGV or exit 127 }
        $SIG{ALRM} = sub {
          kill TERM => -$pid;
          select(undef, undef, undef, 0.05);
          kill KILL => -$pid;
          waitpid($pid, 0);
          exit 142;
        };
        alarm 1;
        waitpid($pid, 0);
        exit(($? & 127) ? 128 + ($? & 127) : $? >> 8);
      ' gh pr view --json number,state < /dev/null 2>/dev/null || true)
      if [ -n "$pr_json" ]; then
        open_pr=$(printf '%s' "$pr_json" | perl -MJSON::PP -e '
          local $/; my $d = eval { decode_json(<STDIN>) };
          print $d->{number} if ref $d eq "HASH" && ($d->{state} // "") eq "OPEN" && ($d->{number} // "") =~ /^\d+$/;
        ' 2>/dev/null || true)
      fi
    fi
  fi

  parts=()
  [ -n "$open_pr" ] && parts+=("open PR #$open_pr")
  [ "${dirty_count:-0}" -gt 0 ] && parts+=("$dirty_count uncommitted path(s)")
  [ "${unpushed_count:-0}" -gt 0 ] && parts+=("$unpushed_count unpushed commit(s)")
  if [ -n "$branch" ] && [ "$branch" != "$default_br" ] && [ "${branch_count:-0}" -gt 0 ]; then
    parts+=("$branch_count commit(s) ahead of origin/$default_br")
  fi
  if [ "${#parts[@]}" -gt 0 ]; then
    repo_line="${branch:-detached HEAD} ($(join_by_comma "${parts[@]}"))"
  else
    repo_line="${branch:-detached HEAD} (clean working tree)"
  fi
fi

# 3. Settings summary (0 subprocesses when default; 1 subprocess when overrides exist).
SETTING_KEYS="MEMBERS RUN_MODE REVIEW_TIMEOUT CLAUDE_MODEL CLAUDE_EFFORT CODEX_MODEL CODEX_EFFORT COPILOT_MODEL COPILOT_AUTO_TIER COPILOT_EFFORT AGY_MODEL AGY_MODEL_ORDER AGY_EFFORT"
repo_root=$(git rev-parse --show-toplevel 2>/dev/null || pwd)
home_file=${REVIEW_COUNCIL_HOME_FILE:-"$HOME/.council/review-council.env"}
repo_file="$repo_root/.council/review-council.env"
need_settings_scan=0
{ [ -f "$home_file" ] || [ -f "$repo_file" ]; } && need_settings_scan=1
if [ "$need_settings_scan" = 0 ]; then
  for k in $SETTING_KEYS; do
    if [ -n "${!k+set}" ]; then need_settings_scan=1; break; fi
  done
fi

settings_note="all currently at built-in defaults"
if [ "$need_settings_scan" = 1 ] && [ -f "$SETTINGS" ]; then
  ovr=$(bash "$SETTINGS" overrides 2>/dev/null || true)
  [ -n "$ovr" ] && settings_note="active overrides: $ovr"
fi

pr_example=${open_pr:-"<N>"}

cat <<EOF
## \`/review-council\` Quick Reference

Packages a diff + intent and fans it out in parallel to every installed agent CLI as a fresh, read-only process (no memory of this chat), then verifies every finding against the code (\`Confirmed\` / \`Disproved\` → \`Fix\` / \`Won't fix\` / \`Your call\`). Strictly read-only: never edits files, changes git state, or posts to GitHub.

- **Detected CLIs on this machine:** $cli_line
EOF

# shellcheck disable=SC2016  # literal Markdown code spans in single quotes
if [ -n "$repo_line" ]; then
  printf -- '- **Current checkout:** `%s`\n' "$repo_line"
fi

cat <<EOF

### Targets *(omit to pick interactively from non-empty targets)*
- \`/review-council uncommitted\` — staged + unstaged + untracked changes vs. \`HEAD\`
- \`/review-council unpushed\` *(alias \`local\`)* — commits ahead of upstream \`@{u}\`
- \`/review-council branch\` *(optional \`--base <ref>\`)* — whole branch vs. \`origin/$default_br\`
- \`/review-council pr $pr_example\` *(or \`#$pr_example\` / PR URL)* — reviews \`gh pr diff\` + PR description against its base branch
- \`/review-council --help\` *(or \`help\`, \`-h\`, \`?\`)* — print this Quick Reference immediately

### Flags & Modifiers *(opt-in per run; combinable in flags or plain language)*
- \`--adversarial\` — pressure-tests assumptions, races, partial failures, and trust boundaries with concrete break scenarios at higher reasoning effort (\`high\` / \`intelligence\` / \`xhigh\`)
- \`--criteria [<path>]\` — opt-in review ruleset (merges built-in defaults + project \`review-rules.md\`, or uses a custom \`<path>\`)
- \`--background\` / \`--wait\` — skip the foreground-vs-background prompt
- **Filter members:** \`just codex and claude\`
- **Add focus:** \`focus on <topic>\`
- **One-run overrides:** \`copilot at intelligence\`, \`pin copilot to gpt-5.6-sol\`, \`timeout 20 minutes\`

### Persistent Settings (\`~/.council/review-council.env\` or \`--repo\`)
- \`/review-council settings\` — view or edit defaults (\`MEMBERS\`, \`RUN_MODE\`, \`REVIEW_TIMEOUT\`, \`CLAUDE_MODEL\`/\`CLAUDE_EFFORT\`, \`CODEX_MODEL\`/\`CODEX_EFFORT\`, \`COPILOT_MODEL\`/\`COPILOT_AUTO_TIER\`/\`COPILOT_EFFORT\`, \`AGY_MODEL\`/\`AGY_MODEL_ORDER\`/\`AGY_EFFORT\`; $settings_note)

### Examples right now
EOF

# shellcheck disable=SC2016  # literal Markdown code spans in single quotes
if [ -n "$open_pr" ]; then
  if [ "${dirty_count:-0}" -gt 0 ]; then
    printf -- '- `/review-council uncommitted --wait`\n'
  else
    printf -- '- `/review-council pr %s --background`\n' "$open_pr"
  fi
  printf -- '- `/review-council pr %s --criteria --adversarial --background focus on %s`\n' "$open_pr" "$focus_hint"
elif [ -n "$branch" ] && [ "$branch" != "$default_br" ] && [ "${branch_count:-0}" -gt 0 ]; then
  if [ "${dirty_count:-0}" -gt 0 ]; then
    printf -- '- `/review-council uncommitted --wait`\n'
  else
    printf -- '- `/review-council branch --background`\n'
  fi
  printf -- '- `/review-council branch --criteria --adversarial --background focus on %s`\n' "$focus_hint"
elif [ "${dirty_count:-0}" -gt 0 ]; then
  printf -- '- `/review-council uncommitted --wait`\n'
  printf -- '- `/review-council uncommitted --criteria --adversarial --background focus on %s`\n' "$focus_hint"
elif [ "${unpushed_count:-0}" -gt 0 ]; then
  printf -- '- `/review-council unpushed --background`\n'
  printf -- '- `/review-council unpushed --criteria --adversarial --background focus on %s`\n' "$focus_hint"
else
  printf -- '- `/review-council pr <N> --background`\n'
  printf -- '- `/review-council branch --criteria --adversarial --background focus on %s`\n' "$focus_hint"
fi
