#!/usr/bin/env bash
# pr-watch.sh tests — verify budget validation and check behavior on UNKNOWN vs settled states.
# usage: bash tests/pr-watch.sh
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
PY=${PYTHON3_BIN:-$(command -v python3 2>/dev/null || echo /usr/bin/python3)}
WATCH="$HERE/../scripts/pr_watch.py"
TMP=$(mktemp -d) || exit 2
OWNER="test-owner"
REPO="test-repo"
PR="987654$$"
LOCK="/tmp/pr-watch-${OWNER}-${REPO}-${PR}.pid"
WATCH_PID=""
OTHER_PID=""

cleanup() {
  [ -n "$WATCH_PID" ] && kill -9 "$WATCH_PID" 2>/dev/null
  [ -n "$OTHER_PID" ] && kill -9 "$OTHER_PID" 2>/dev/null
  rm -f "$LOCK"
  rm -rf "$TMP"
}
trap cleanup EXIT
rm -f "$LOCK"

BIN="$TMP/bin"; mkdir -p "$BIN"
cat > "$BIN/gh" <<'EOF'
#!/usr/bin/env bash
STATE=$(cat "$GH_STUB_STATE_FILE" 2>/dev/null || echo "OPEN")
if [ "${1:-}" = pr ] && [ "${2:-}" = view ]; then
  [ -n "${GH_STUB_POLL_MARKER:-}" ] && : > "$GH_STUB_POLL_MARKER"
  [ "$STATE" = "FAIL" ] && exit 1
  printf '%s\n' "$STATE"
  exit 0
fi
if [ "${1:-}" = api ]; then
  # With --paginate, endpoint is $3; without, $2.
  ep=${2:-}; [ "$ep" = "--paginate" ] && ep=${3:-}
  case "$ep" in
    user) printf 'stub-self\n'; exit 0 ;;
    */issues/*/comments)
      if [ -n "${GH_STUB_ISS_FILE:-}" ] && [ -f "$GH_STUB_ISS_FILE" ]; then
        cat "$GH_STUB_ISS_FILE"
      else
        printf '[]\n'
      fi
      exit 0 ;;
    *) printf '[]\n'; exit 0 ;;
  esac
fi
exit 1
EOF
chmod +x "$BIN/gh"

# Sandboxed runners (e.g. macOS Seatbelt) cannot exec setuid /bin/ps; fall back
# to a PATH shim backed by kill -0 + recorded argv when real ps is blocked.
USE_PS_SHIM=0
if ! ps -ww -p $$ -o command= >/dev/null 2>&1; then
  USE_PS_SHIM=1
  cat > "$BIN/ps" <<EOF
#!/usr/bin/env bash
[ "\${PS_SHIM_BLOCK:-0}" = 1 ] && exit 1
pid=""
while [ \$# -gt 0 ]; do
  if [ "\$1" = "-p" ]; then pid=\$2; shift 2; else shift; fi
done
if [ -n "\$pid" ] && kill -0 "\$pid" 2>/dev/null && [ -f "$TMP/cmd-\$pid" ]; then
  cat "$TMP/cmd-\$pid"
  exit 0
fi
exit 1
EOF
  chmod +x "$BIN/ps"
fi

# Dedicated blocked-ps dir so we can also test ps failure on unsandboxed hosts.
NOBIN="$TMP/nobin"; mkdir -p "$NOBIN"
cat > "$NOBIN/ps" <<'EOF'
#!/usr/bin/env bash
exit 1
EOF
chmod +x "$NOBIN/ps"

fails=0
ok()   { echo "ok    $1"; }
fail() { echo "FAIL  $1: $2"; fails=$((fails + 1)); }

export GH_STUB_STATE_FILE="$TMP/state"
export GH_STUB_POLL_MARKER=""
echo "OPEN" > "$GH_STUB_STATE_FILE"

# 1. Invalid budgets and unknown/extra args fail fast with exit 2.
for bad in "" 0 060 30m -5 foo; do
  PATH="$BIN:$PATH" "$PY" -B "$WATCH" start "$OWNER" "$REPO" "$PR" "$bad" >/dev/null 2>&1
  rc=$?
  if [ "$rc" = 2 ]; then ok "rejects invalid budget '$bad'"
  else fail "rejects invalid budget '$bad'" "got rc=$rc, expected 2"; fi
done
for bad_args in "--bogus" "120 extra"; do
  # shellcheck disable=SC2086
  PATH="$BIN:$PATH" "$PY" -B "$WATCH" start "$OWNER" "$REPO" "$PR" $bad_args >/dev/null 2>&1
  rc=$?
  if [ "$rc" = 2 ]; then ok "rejects invalid args '$bad_args'"
  else fail "rejects invalid args '$bad_args'" "got rc=$rc, expected 2"; fi
done

# 2. Unknown state with no lockfile.
echo "FAIL" > "$GH_STUB_STATE_FILE"
out=$(PATH="$BIN:$PATH" "$PY" -B "$WATCH" check "$OWNER" "$REPO" "$PR")
if [ "$out" = "PR#$PR state=UNKNOWN, no active watch" ]; then ok "UNKNOWN with no lockfile"
else fail "UNKNOWN with no lockfile" "got '$out'"; fi

# 3. Unknown state cleans up dead and recycled-PID lockfiles.
echo 999999 > "$LOCK"
out=$(PATH="$BIN:$PATH" "$PY" -B "$WATCH" check "$OWNER" "$REPO" "$PR")
if [ "$out" = "PR#$PR state=UNKNOWN, stale lockfile removed" ] && [ ! -f "$LOCK" ]; then
  ok "UNKNOWN removes dead lockfile"
else
  fail "UNKNOWN removes dead lockfile" "got '$out' lock_exists=$([ -f "$LOCK" ] && echo yes || echo no)"
fi

sleep 30 &
OTHER_PID=$!
[ "$USE_PS_SHIM" = 1 ] && printf 'sleep 30\n' > "$TMP/cmd-$OTHER_PID"
echo "$OTHER_PID" > "$LOCK"
out=$(PATH="$BIN:$PATH" "$PY" -B "$WATCH" check "$OWNER" "$REPO" "$PR")
kill -9 "$OTHER_PID" 2>/dev/null; wait "$OTHER_PID" 2>/dev/null; OTHER_PID=""
if [ "$out" = "PR#$PR state=UNKNOWN, stale lockfile removed" ] && [ ! -f "$LOCK" ]; then
  ok "UNKNOWN removes recycled-PID lockfile"
else
  fail "UNKNOWN removes recycled-PID lockfile" "got '$out' lock_exists=$([ -f "$LOCK" ] && echo yes || echo no)"
fi

# 4. Start a real background watcher and wait until its initial `gh pr view`
#    poll completes (so it has consumed OPEN and won't re-poll state for 120s):
#    (a) invalid budget on a second `start` does NOT kill the running watcher
#    (b) `check` on transient UNKNOWN preserves the running watcher
#    (c) `check` on transient UNKNOWN still preserves lockfile when `ps` is blocked
#    (d) `check` on MERGED stops the running watcher
echo "OPEN" > "$GH_STUB_STATE_FILE"
export GH_STUB_POLL_MARKER="$TMP/polled"
rm -f "$GH_STUB_POLL_MARKER"
PATH="$BIN:$PATH" "$PY" -B "$WATCH" start "$OWNER" "$REPO" "$PR" 120 >"$TMP/watch.log" 2>&1 &
WATCH_PID=$!
[ "$USE_PS_SHIM" = 1 ] && printf '%s -B %s start %s %s %s 120\n' "$PY" "$WATCH" "$OWNER" "$REPO" "$PR" > "$TMP/cmd-$WATCH_PID"
for _ in $(seq 1 50); do
  [ -f "$LOCK" ] && [ -f "$GH_STUB_POLL_MARKER" ] && break
  sleep 0.1
done
export GH_STUB_POLL_MARKER=""

if [ -f "$LOCK" ] && [ -f "$TMP/polled" ] && kill -0 "$WATCH_PID" 2>/dev/null; then
  ok "watcher started and completed initial poll (pid=$WATCH_PID)"
else
  fail "watcher started and completed initial poll" "lock=$([ -f "$LOCK" ] && echo y || echo n) polled=$([ -f "$TMP/polled" ] && echo y || echo n)"
fi

PATH="$BIN:$PATH" "$PY" -B "$WATCH" start "$OWNER" "$REPO" "$PR" 30m >/dev/null 2>&1
if kill -0 "$WATCH_PID" 2>/dev/null && [ "$(cat "$LOCK" 2>/dev/null)" = "$WATCH_PID" ]; then
  ok "invalid budget start leaves running watcher alive"
else
  fail "invalid budget start leaves running watcher alive" "watcher died or lockfile changed"
fi

echo "FAIL" > "$GH_STUB_STATE_FILE"
out=$(PATH="$BIN:$PATH" "$PY" -B "$WATCH" check "$OWNER" "$REPO" "$PR")
if [ "$out" = "PR#$PR state=UNKNOWN, active watch preserved (pid=$WATCH_PID)" ] && kill -0 "$WATCH_PID" 2>/dev/null && [ -f "$LOCK" ]; then
  ok "UNKNOWN check preserves active watcher"
else
  fail "UNKNOWN check preserves active watcher" "got '$out'"
fi

out=$(PS_SHIM_BLOCK=1 PATH="$NOBIN:$BIN:$PATH" "$PY" -B "$WATCH" check "$OWNER" "$REPO" "$PR")
if [ "$out" = "PR#$PR state=UNKNOWN, active watch preserved (pid=$WATCH_PID)" ] && kill -0 "$WATCH_PID" 2>/dev/null && [ -f "$LOCK" ]; then
  ok "UNKNOWN check preserves active watcher when ps is blocked"
else
  fail "UNKNOWN check preserves active watcher when ps is blocked" "got '$out' lock_exists=$([ -f "$LOCK" ] && echo yes || echo no)"
fi

echo "MERGED" > "$GH_STUB_STATE_FILE"
out=$(PATH="$BIN:$PATH" "$PY" -B "$WATCH" check "$OWNER" "$REPO" "$PR")
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
  kill -0 "$WATCH_PID" 2>/dev/null || break
  sleep 0.1
done
if [[ "$out" == "PR#$PR state=MERGED, stopped active watch (pid="* ]] && ! kill -0 "$WATCH_PID" 2>/dev/null; then
  ok "MERGED check stops active watcher"
  WATCH_PID=""
else
  fail "MERGED check stops active watcher" "got '$out' alive=$(kill -0 "$WATCH_PID" 2>/dev/null && echo yes || echo no)"
fi

# 5. Persistent `start` (Claude Monitor mode) stays alive across multiple delta waves.
export GH_STUB_ISS_FILE="$TMP/iss.json"
printf '[]\n' > "$GH_STUB_ISS_FILE"
echo "OPEN" > "$GH_STUB_STATE_FILE"
export GH_STUB_POLL_MARKER="$TMP/polled-persist"
rm -f "$GH_STUB_POLL_MARKER"
PR_WATCH_INTERVAL=1 PATH="$BIN:$PATH" "$PY" -B "$WATCH" start "$OWNER" "$REPO" "$PR" 30 >"$TMP/persist.log" 2>&1 &
WATCH_PID=$!
[ "$USE_PS_SHIM" = 1 ] && printf '%s -B %s start %s %s %s 30\n' "$PY" "$WATCH" "$OWNER" "$REPO" "$PR" > "$TMP/cmd-$WATCH_PID"
for _ in $(seq 1 50); do [ -f "$LOCK" ] && [ -f "$GH_STUB_POLL_MARKER" ] && break; sleep 0.1; done
export GH_STUB_POLL_MARKER=""

printf '[{"user":{"login":"alice"}}]\n' > "$GH_STUB_ISS_FILE"
for _ in $(seq 1 30); do grep -q "recent: alice$" "$TMP/persist.log" 2>/dev/null && break; sleep 0.1; done
printf '[{"user":{"login":"alice"}},{"user":{"login":"bob"}}]\n' > "$GH_STUB_ISS_FILE"
for _ in $(seq 1 30); do grep -q "recent: alice,bob$" "$TMP/persist.log" 2>/dev/null && break; sleep 0.1; done

if kill -0 "$WATCH_PID" 2>/dev/null \
   && grep -q "recent: alice$" "$TMP/persist.log" \
   && grep -q "recent: alice,bob$" "$TMP/persist.log"; then
  ok "persistent start stays alive across multiple emits (Claude mode)"
else
  fail "persistent start stays alive across multiple emits (Claude mode)" "alive=$(kill -0 "$WATCH_PID" 2>/dev/null && echo y || echo n) log=$(tr '\n' '|' < "$TMP/persist.log")"
fi
PATH="$BIN:$PATH" "$PY" -B "$WATCH" stop "$OWNER" "$REPO" "$PR" >/dev/null 2>&1
for _ in $(seq 1 20); do kill -0 "$WATCH_PID" 2>/dev/null || break; sleep 0.1; done
WATCH_PID=""

# 6. `start --exit-on-change` (Antigravity mode) survives baseline, matches
#    is_our_watcher, and exits 0 immediately after the first delta emit.
printf '[{"user":{"login":"bot"}}]\n' > "$GH_STUB_ISS_FILE"
echo "OPEN" > "$GH_STUB_STATE_FILE"
export GH_STUB_POLL_MARKER="$TMP/polled-once"
rm -f "$GH_STUB_POLL_MARKER"
PR_WATCH_INTERVAL=1 PATH="$BIN:$PATH" "$PY" -B "$WATCH" start --exit-on-change "$OWNER" "$REPO" "$PR" 30 >"$TMP/once.log" 2>&1 &
WATCH_PID=$!
[ "$USE_PS_SHIM" = 1 ] && printf '%s -B %s start --exit-on-change %s %s %s 30\n' "$PY" "$WATCH" "$OWNER" "$REPO" "$PR" > "$TMP/cmd-$WATCH_PID"
for _ in $(seq 1 50); do [ -f "$LOCK" ] && [ -f "$GH_STUB_POLL_MARKER" ] && break; sleep 0.1; done
export GH_STUB_POLL_MARKER=""

if kill -0 "$WATCH_PID" 2>/dev/null && grep -q "^PR#$PR baseline: 1 existing event(s)" "$TMP/once.log"; then
  ok "--exit-on-change stays alive after baseline emit"
else
  fail "--exit-on-change stays alive after baseline emit" "alive=$(kill -0 "$WATCH_PID" 2>/dev/null && echo y || echo n) log=$(cat "$TMP/once.log")"
fi

echo "FAIL" > "$GH_STUB_STATE_FILE"
out=$(PATH="$BIN:$PATH" "$PY" -B "$WATCH" check "$OWNER" "$REPO" "$PR")
echo "OPEN" > "$GH_STUB_STATE_FILE"
if [ "$out" = "PR#$PR state=UNKNOWN, active watch preserved (pid=$WATCH_PID)" ]; then
  ok "is_our_watcher recognizes start --exit-on-change"
else
  fail "is_our_watcher recognizes start --exit-on-change" "got '$out'"
fi

printf '[{"user":{"login":"bot"}},{"user":{"login":"reviewer"}}]\n' > "$GH_STUB_ISS_FILE"
for _ in $(seq 1 35); do kill -0 "$WATCH_PID" 2>/dev/null || break; sleep 0.1; done
if kill -0 "$WATCH_PID" 2>/dev/null; then
  once_rc="still-alive"
else
  wait "$WATCH_PID" 2>/dev/null; once_rc=$?
fi
if [ "$once_rc" = 0 ] && [ ! -f "$LOCK" ] \
   && grep -q "^PR#$PR: 1 new event(s).*reviewer" "$TMP/once.log" \
   && ! grep -q "watch elapsed" "$TMP/once.log"; then
  ok "--exit-on-change exits 0 and cleans lockfile on first delta"
  WATCH_PID=""
else
  fail "--exit-on-change exits 0 and cleans lockfile on first delta" "rc=$once_rc lock=$([ -f "$LOCK" ] && echo y || echo n) log=$(tr '\n' '|' < "$TMP/once.log")"
fi

# 7. Multi-page `--paginate` concatenation + `self_login` filtering + budget elapse terminal line.
printf '[{"user":{"login":"stub-self"}},{"user":{"login":"page1"}}]\n[{"user":{"login":"page2"}}]\n' > "$GH_STUB_ISS_FILE"
echo "OPEN" > "$GH_STUB_STATE_FILE"
PR_WATCH_INTERVAL=1 PATH="$BIN:$PATH" "$PY" -B "$WATCH" start "$OWNER" "$REPO" "$PR" 1 >"$TMP/budget.log" 2>&1
budget_rc=$?
if [ "$budget_rc" = 0 ] && [ ! -f "$LOCK" ] \
   && grep -q "^PR#$PR baseline: 2 existing event(s) at arm time — reviews=0 rev_comments=0 iss_comments=2 — recent: page1,page2$" "$TMP/budget.log" \
   && grep -q "^PR#$PR 1s watch elapsed without merge — stopping (re-arm to continue)$" "$TMP/budget.log"; then
  ok "filters self_login across multi-page streams and emits budget-elapsed line"
else
  fail "filters self_login across multi-page streams and emits budget-elapsed line" "rc=$budget_rc log=$(tr '\n' '|' < "$TMP/budget.log")"
fi

if [ -d "$HERE/../../review-council/rules" ]; then
  if cmp -s "$HERE/../rules/default-review-rules.md" "$HERE/../../review-council/rules/default-review-rules.md" \
     && cmp -s "$HERE/../rules/example-review-rules.md" "$HERE/../../review-council/rules/example-review-rules.md"; then
    ok "shared default and example review rules match review-council"
  else
    fail "shared review rules drifted between pr-review-cycle and review-council" "files differ"
  fi
fi

# 8. Symlinked or FIFO /tmp lockfile is refused without hanging or overwriting target, and SKILL.md body stays <24,000 bytes.
SYM_TARGET="$TMP/do-not-clobber.txt"
printf 'SAFE\n' > "$SYM_TARGET"
ln -s "$SYM_TARGET" "$LOCK"
PATH="$BIN:$PATH" "$PY" -B "$WATCH" start "$OWNER" "$REPO" "$PR" 1 >/dev/null 2>&1
sym_rc=$?
rm -f "$LOCK"
mkfifo "$LOCK"
PATH="$BIN:$PATH" "$PY" -B "$WATCH" stop "$OWNER" "$REPO" "$PR" >/dev/null 2>&1
fifo_rc=$?
rm -f "$LOCK"
if [ "$sym_rc" = 2 ] && [ "$fifo_rc" = 2 ] && [ "$(cat "$SYM_TARGET" 2>/dev/null)" = "SAFE" ]; then
  ok "refuses symlinked and FIFO lockfiles without hanging or overwriting target"
else
  fail "refuses symlinked/FIFO lockfile" "sym_rc=$sym_rc fifo_rc=$fifo_rc target='$(cat "$SYM_TARGET" 2>/dev/null)'"
fi

PR_BODY_BYTES=$(awk 'NR==1 && /^---$/{f=1;next} f && /^---$/{f=0;next} !f' "$HERE/../SKILL.md" | wc -c | tr -d ' ')
if [ "$PR_BODY_BYTES" -lt 24000 ]; then
  ok "pr-review-cycle/SKILL.md body under 24,000-byte preloaded budget (${PR_BODY_BYTES}B)"
else
  fail "pr-review-cycle/SKILL.md body exceeds 24,000 bytes" "${PR_BODY_BYTES}B"
fi

[ "$fails" = 0 ] && echo "all pr-watch checks passed" || { echo "$fails pr-watch check(s) failed"; exit 1; }
