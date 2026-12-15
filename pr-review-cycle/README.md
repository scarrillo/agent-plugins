# pr-review-cycle

A cross-agent skill built to the [agentskills.io](https://agentskills.io)
spec: drive the full GitHub PR review → resolve → watch loop. It
preflights context, summarizes changes, surfaces review conversations,
prioritizes open feedback, commits and replies to resolve threads, then
watches for new reviewer activity and automatically summarizes incoming
feedback for your decision.

## Install

Install with [skills.sh](https://skills.sh), the same way in every agent
(Claude Code, Codex, Cursor and others):

```bash
npx skills add scarrillo/agent-plugins --skill pr-review-cycle -g
```

Choose the agents to install it for when prompted. `-g` installs it for
your user (in a shared folder such as `~/.agents/skills/`, linked into
each agent); without it, the install is project-local (e.g.
`.agents/skills/`, `.claude/skills/`). See the [skills CLI
docs](https://github.com/vercel-labs/skills#readme) for agent
targeting and source formats.

## Invoking it

It triggers on its own when you ask about a PR ("review PR #12",
"respond to the review comments"). To call it by name:

| Agent | Call it with |
| --- | --- |
| Claude Code | `/pr-review-cycle` |
| Codex | `$pr-review-cycle` in your prompt |

## Prerequisites

The `pr-review-cycle` skill shells out to:

- [`gh`](https://cli.github.com/) — authenticated to the repo whose
  PRs you'll review.
- `python3` (`3.9+`, stdlib only — zero `pip` packages; preinstalled
  with Xcode Command Line Tools on macOS and standard Linux distros).

The bundled `pr_watch.py` fails fast (exit code 2) with a clear
message if `gh` is missing.

**Platform support:** macOS and Linux are the tested baseline.
Windows works under WSL2 or Git Bash with Python 3.9+ and `gh`; a
native Windows lockfile/process-inspection port is not provided.

## Compatibility

`pr-review-cycle` uses only the portable subset of the skills spec
(`name`, `description`, `allowed-tools`). It should work on any
agent listed in the [skills.sh compatibility
table](https://github.com/vercel-labs/skills#compatibility) that
supports basic skills.

Step 5 (the background PR watch) needs the host agent to run a
backgrounded bash process **and wake the agent in real time when
activity changes** (not just write to a log file the agent reads
later — that defeats the "ping me on new activity" UX the script is
designed for). Per-agent wakeup primitives:

| Host agent | Wakeup primitive |
| --- | --- |
| Claude Code | `Monitor` tool (`persistent: true`, `timeout_ms: 3600000`, persistent `start`) |
| Antigravity | `run_command` background task (`WaitMsBeforeAsync: 4000`, `start --exit-on-change`) |
| Codex | None — use the persistent capture-only `nohup` fallback below |
| Cursor / Windsurf / OpenCode / others | Persistent `start` if line-streaming, `start --exit-on-change` if completion-wakeup, else capture-only |

Hosts that wake the agent when a background command finishes (rather
than per stdout line), such as Antigravity, pass `--exit-on-change`
to `pr_watch.py start` so the watcher exits `0` immediately after
emitting the first delta line (and Step 5 re-arms a fresh watch
after the cycle). Hosts that lack both line-streaming and completion
wakeups can fall back to persistent
`nohup … > /tmp/pr-watch-….log 2>&1 &` plus log tailing on demand,
which preserves the operations contract at the cost of passive
recording. See SKILL.md's "Arming the watch" section for the full
operations contract.

## Design notes

- **Three comment streams.** PRs expose reviews, inline comments,
  and issue comments on separate endpoints, and reviewers (human or
  bot) may land in any of them. The watcher sums all three.
- **Detector, not fetcher.** The watcher only counts events and
  reports *that* something changed (a delta count plus who acted) —
  it never pulls diffs or comment bodies during polling. On a change
  it wakes the agent, which immediately runs Steps 1–3 (read-only) to
  fetch, verify, and summarize the new feedback before asking how to
  act in Step 5. This is why the poll can stay a cheap 120s count
  loop instead of re-pulling the PR every cycle.
- **120s poll, selective emit.** Bots file 1–5 min after a push; the
  watcher polls every 120s and emits only when the cumulative count
  changes, so silence is meaningful.
- **Read-only auto-triage, gated actions.** Each emit automatically
  fetches and summarizes incoming feedback so you wake up directly to
  the verified summary and Step 5 menu (no extra "want me to
  re-review?" round-trip), while never editing, committing, pushing,
  replying, or resolving without your approval.

## Customizing `pr-review-cycle`

Review priorities are layered, so each project keeps its own
guardrails without forking the skill:

1. **Built-in defaults** (always loaded) —
   [`rules/default-review-rules.md`](rules/default-review-rules.md). Ships
   with the skill (shared identically with `review-council --criteria`):
   Security, Performance, Error handling, Accessibility & platform
   conventions, Behavioral regressions.
2. **Project override** (optional) —
   `<your-project>/review-rules.md` at the target repo's root
   (resolved via `git rev-parse --show-toplevel` from the worktree
   being reviewed; legacy `review-cycle-rules.md` is still recognized
   if `review-rules.md` is absent). One `review-rules.md` file in
   your project works for both `/pr-review-cycle` and
   `/review-council --criteria`. Frontmatter `mode` controls how it
   combines with the defaults:
   - `mode: append` (default if frontmatter is absent or `mode` is
     unset) — your rules apply **after** the defaults; both sets
     are active.
   - `mode: replace` — the defaults are ignored entirely; only
     your override is active.

The example below is illustrative — substitute your team's real
priorities (a database team's list looks nothing like a frontend
team's):

```markdown
---
mode: append    # default (combines with built-in defaults); use `replace` to ignore defaults
---

## Project-specific rules

- **Multi-tenant isolation** — flag queries on shared tables without
  an explicit tenant filter or verified RLS policy.
- **Migration safety** — flag schema changes on tables >1M rows
  without a backfill and locking plan.
```

Whether to commit `review-rules.md` is a team decision: commit when
the rule set reflects shared engineering standards; gitignore when
it's a personal customization for one reviewer.

A copy-and-edit reference lives at
[`rules/example-review-rules.md`](rules/example-review-rules.md).

## Layout

```
pr-review-cycle/
├── SKILL.md
├── README.md
├── rules/
│   ├── default-review-rules.md
│   └── example-review-rules.md
├── scripts/
│   └── pr_watch.py
└── tests/
    └── pr-watch.sh
```

The skill is a self-contained directory; the bundled script and
rule files live alongside `SKILL.md` and are referenced relative
to it, so they travel with every install. In the Claude Code
marketplace it's packaged as a plugin by its entry in
[`../.claude-plugin/marketplace.json`](../.claude-plugin/marketplace.json);
the folder itself has nothing Claude-specific.
