# Council Review Criteria

## Pay particular attention to

1. **Security** — secrets exposure, input validation, encryption,
   injection risks, authentication and authorization gaps, and
   privilege or sandbox boundary crossings.
2. **Performance** — hot-path or main-thread blocking work,
   unnecessary recomputation or I/O, missed batching/caching on
   unbounded inputs, and scaling cliffs.
3. **Error handling** — silent failures, swallowed exit codes or
   exceptions, partial-write/cleanup leaks, unhandled edge cases, and
   retries or fallbacks that mask underlying failures.
4. **Accessibility & platform conventions** — defer to the reviewed
   project's platform best practices (WCAG for web, Apple HIG for
   iOS/macOS, Material guidelines for Android, POSIX/portable shell
   for CLI scripts, etc.). Flag missing screen-reader, focus,
   contrast, or keyboard-navigation considerations where applicable.
5. **Behavioral regressions** — silent changes to user- or
   caller-observable behavior that the change doesn't call out:
   output format shifts, defaults that change for existing config,
   removed or renamed public API/CLI surface, timing or ordering
   shifts in refactors, error class/code/message changes downstream
   callers match on, and side-effect count changes. Flag whenever a
   "refactor" or "cleanup" alters anything callers can observe.

## Skip

- **Formatting, naming, and style nitpicks** — defer to project
  linters and formatters.
- **Unrelated refactors** — keep findings scoped to the reviewed
  change rather than expanding scope.
