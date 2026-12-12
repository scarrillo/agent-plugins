#!/usr/bin/env bash
# pr-watch.sh tests — verify budget validation and check behavior on UNKNOWN vs settled states.
# usage: bash tests/pr-watch.sh
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
WATCH="$HERE/../scripts/pr-watch.sh"
TMP=$(mktemp -d) || exit 2
OWNER="test-owner"
REPO="test-repo"
PR="987654"
LOCK="/tmp/pr-watch-${OWNER}-${REPO}-${PR}.pid"
WATCH_PID=""

cleanup() {
  [ -n "$WATCH_PID" ] && kill -9 "$WATCH_PID" 2>/dev/null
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
  [ "$STATE" = "FAIL" ] && exit 1
  printf '%s\n' "$STATE"
  exit 0
fi
if [ "${1:-}" = api ]; then
  case "${2:-}" in
    user) printf 'stub-self\n'; exit 0 ;;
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

fails=0
ok()   { echo "ok    $1"; }
fail() { echo "FAIL  $1: $2"; fails=$((fails + 1)); }

export GH_STUB_STATE_FILE="$TMP/state"
echo "OPEN" > "$GH_STUB_STATE_FILE"

# 1. Invalid budgets fail fast with exit 2.
for bad in 0 060 30m -5 foo; do
  PATH="$BIN:$PATH" bash "$WATCH" start "$OWNER" "$REPO" "$PR" "$bad" >/dev/null 2>&1
  rc=$?
  if [ "$rc" = 2 ]; then ok "rejects invalid budget '$bad'"
  else fail "rejects invalid budget '$bad'" "got rc=$rc, expected 2"; fi
done

# 2. Unknown state with no lockfile.
echo "FAIL" > "$GH_STUB_STATE_FILE"
out=$(PATH="$BIN:$PATH" bash "$WATCH" check "$OWNER" "$REPO" "$PR")
if [ "$out" = "PR#$PR state=UNKNOWN, no active watch" ]; then ok "UNKNOWN with no lockfile"
else fail "UNKNOWN with no lockfile" "got '$out'"; fi

# 3. Unknown state cleans up a dead/stale lockfile.
echo 999999 > "$LOCK"
out=$(PATH="$BIN:$PATH" bash "$WATCH" check "$OWNER" "$REPO" "$PR")
if [ "$out" = "PR#$PR state=UNKNOWN, stale lockfile removed" ] && [ ! -f "$LOCK" ]; then
  ok "UNKNOWN removes dead lockfile"
else
  fail "UNKNOWN removes dead lockfile" "got '$out' lock_exists=$([ -f "$LOCK" ] && echo yes || echo no)"
fi

# 4. Start a real background watcher and verify:
#    (a) invalid budget on a second `start` does NOT kill the running watcher
#    (b) `check` on transient UNKNOWN preserves the running watcher
#    (c) `check` on MERGED stops the running watcher
echo "OPEN" > "$GH_STUB_STATE_FILE"
PATH="$BIN:$PATH" bash "$WATCH" start "$OWNER" "$REPO" "$PR" 120 >"$TMP/watch.log" 2>&1 &
WATCH_PID=$!
[ "$USE_PS_SHIM" = 1 ] && printf 'bash %s start %s %s %s 120\n' "$WATCH" "$OWNER" "$REPO" "$PR" > "$TMP/cmd-$WATCH_PID"
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
  [ -f "$LOCK" ] && break
  sleep 0.1
done

if [ -f "$LOCK" ] && kill -0 "$WATCH_PID" 2>/dev/null; then
  ok "watcher started (pid=$WATCH_PID)"
else
  fail "watcher started" "lockfile or process missing"
fi

PATH="$BIN:$PATH" bash "$WATCH" start "$OWNER" "$REPO" "$PR" 30m >/dev/null 2>&1
if kill -0 "$WATCH_PID" 2>/dev/null && [ "$(cat "$LOCK" 2>/dev/null)" = "$WATCH_PID" ]; then
  ok "invalid budget start leaves running watcher alive"
else
  fail "invalid budget start leaves running watcher alive" "watcher died or lockfile changed"
fi

echo "FAIL" > "$GH_STUB_STATE_FILE"
out=$(PATH="$BIN:$PATH" bash "$WATCH" check "$OWNER" "$REPO" "$PR")
if [ "$out" = "PR#$PR state=UNKNOWN, active watch preserved (pid=$WATCH_PID)" ] && kill -0 "$WATCH_PID" 2>/dev/null && [ -f "$LOCK" ]; then
  ok "UNKNOWN check preserves active watcher"
else
  fail "UNKNOWN check preserves active watcher" "got '$out'"
fi

echo "MERGED" > "$GH_STUB_STATE_FILE"
out=$(PATH="$BIN:$PATH" bash "$WATCH" check "$OWNER" "$REPO" "$PR")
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

[ "$fails" = 0 ] && echo "all pr-watch checks passed" || { echo "$fails pr-watch check(s) failed"; exit 1; }
