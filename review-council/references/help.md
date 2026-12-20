## `/review-council` Quick Reference

Packages a diff + intent and fans it out in parallel to every installed agent CLI (`codex`, `claude`, `copilot`, `antigravity`) as a fresh, read-only process with no memory of this chat, then verifies every finding against the code (`Confirmed` / `Disproved` → `Fix` / `Won't fix` / `Your call`). Strictly read-only: never edits files, changes git state, or posts to GitHub.

### Targets *(omit to pick interactively from non-empty targets)*
- `/review-council uncommitted` — staged + unstaged + untracked changes vs. `HEAD`
- `/review-council unpushed` *(alias `local`)* — commits ahead of upstream `@{u}`
- `/review-council branch` *(optional `--base <ref>`)* — whole branch vs. `origin/main`
- `/review-council pr <N>` *(or `#<N>` / PR URL)* — reviews `gh pr diff` + PR description against its base branch
- `/review-council --help` *(or `help`, `-h`, `?`)* — show this Quick Reference and stop

### Flags & Modifiers *(opt-in per run; combinable in flags or plain language)*
- `--adversarial` — pressure-tests assumptions, races, partial failures, and trust boundaries with concrete break scenarios at higher reasoning effort (`high` / `intelligence` / `xhigh`)
- `--criteria [<path>]` — opt-in review ruleset (merges built-in defaults + project `review-rules.md`, or uses a custom `<path>`)
- `--background` / `--wait` — skip the foreground-vs-background prompt
- **Filter members:** `just codex and claude`
- **Add focus:** `focus on <topic>`
- **One-run overrides:** `copilot at intelligence`, `pin copilot to gpt-5.6-sol`, `timeout 20 minutes`

### Persistent Settings (`~/.council/review-council.env` or `--repo`)
- `/review-council settings` — view or edit defaults (`COUNCIL_MEMBERS`, `COUNCIL_RUN_MODE`, `COUNCIL_REVIEW_TIMEOUT`, `COUNCIL_CLAUDE_MODEL`/`COUNCIL_CLAUDE_EFFORT`, `COUNCIL_CODEX_MODEL`/`COUNCIL_CODEX_EFFORT`, `COUNCIL_COPILOT_MODEL`/`COUNCIL_COPILOT_AUTO_TIER`/`COUNCIL_COPILOT_EFFORT`, `COUNCIL_AGY_MODEL`/`COUNCIL_AGY_MODEL_ORDER`/`COUNCIL_AGY_EFFORT`)

### Examples
- `/review-council uncommitted --wait`
- `/review-council pr 42 --background`
- `/review-council branch --criteria --adversarial --background focus on concurrency and error handling`
