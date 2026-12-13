#!/usr/bin/env bash
# parsers.sh — check the member reply parsers in review-fanout.sh against saved
# output shapes, so a CLI format change fails here instead of losing a member.
# usage: bash tests/parsers.sh
set -u
HERE=$(cd "$(dirname "$0")" && pwd); FIX="$HERE/fixtures"
TMP=$(mktemp -d) || exit 2
trap 'rm -rf "$TMP"' EXIT
eval "$(sed -n '/^claude_reply()/,/^}/p;/^copilot_reply()/,/^}/p;/^agy_reply()/,/^}/p;/^agy_pick()/,/^}/p' "$HERE/../scripts/review-fanout.sh")"
fails=0
check() {  # label parser fixture expected-stdout expected-reply expected-problem
  local out reply problem rc
  rm -f "$TMP/reply" "$TMP/problem"
  out=$("$2" "$FIX/$3" "$TMP/reply" "$TMP/problem" 2> "$TMP/err"); rc=$?
  reply=$(cat "$TMP/reply" 2>/dev/null); problem=$(cat "$TMP/problem" 2>/dev/null)
  if [ "$rc" = 0 ] && [ "$out" = "$4" ] && [ "$reply" = "$5" ] && [ "$problem" = "$6" ]; then
    echo "ok    $1"
  else
    echo "FAIL  $1: rc=$rc out='$out' reply='$reply' problem='$problem' err='$(head -c 120 "$TMP/err")'"; fails=$((fails + 1))
  fi
}
V="Verdict: APPROVE"
check "claude single object" claude_reply claude-object.json model-a "$V" ""
check "claude event list"    claude_reply claude-events.json model-a "$V" ""
check "claude error result"  claude_reply claude-error.json model-a "" "claude error: error_max_turns"
check "claude no result"     claude_reply claude-no-result.json unknown "" "claude unparsed-json (see log)"
check "claude garbage"       claude_reply garbage.json unknown "" "claude unparsed-json (see log)"
check "copilot events"       copilot_reply copilot-ok.jsonl "model-b (Fusion/balance picked model-b)" "$V" ""
check "copilot quota"        copilot_reply copilot-quota.jsonl unknown "" "copilot quota exceeded"
check "copilot untrusted"    copilot_reply copilot-untrusted.jsonl unknown "" "copilot folder not trusted (add it to trustedFolders in ~/.copilot/config.json)"
check "copilot garbage"      copilot_reply garbage.json unknown "" "copilot unparsed-json (see log)"
check "agy object"           agy_reply agy-ok.json SUCCESS "$V" ""
check "agy array"            agy_reply agy-array.json "unparsed-json (see log)" "" ""
check "agy garbage"          agy_reply garbage.json "unparsed-json (see log)" "" ""
# agy_pick: first AGY_MODEL_ORDER family offered at the effort (fixture has no neon).
pick() {  # label expected effort family...
  local label=$1 want=$2 got; shift 2
  got=$(agy_pick "$@" < "$FIX/agy-models.txt")
  if [ "$got" = "$want" ]; then echo "ok    $label"; else echo "FAIL  $label: got '$got' want '$want'"; fails=$((fails + 1)); fi
}
pick "agy pick skips missing neon" gemini-4-carbon high gemini-4-neon gemini-4-carbon gemini-3.8-flash
pick "agy pick needs the effort"   gemini-3.8-flash low gemini-4-neon gemini-4-carbon gemini-3.8-flash
pick "agy pick none available"     "" xhigh gemini-4-neon gemini-4-carbon gemini-3.8-flash
pick "agy pick no prefix match"    "" high gemini-4
# settings.sh: AGY_MODEL_ORDER holds families only.
S="$HERE/../scripts/settings.sh"
setchk() {  # label expect(ok|bad) value
  if AGY_MODEL_ORDER=$3 bash "$S" get AGY_MODEL_ORDER 2>/dev/null | grep -qxF -- "$3"; then r=ok; else r=bad; fi
  if [ "$r" = "$2" ]; then echo "ok    $1"; else echo "FAIL  $1: got $r"; fails=$((fails + 1)); fi
}
setchk "order accepts families"       ok  "gemini-4-neon, gemini-3.8-flash"
setchk "order rejects effort suffix"  bad "gemini-4-neon-high, gemini-3.8-flash"

# settings.sh source: distinguishes default from explicit env/file pins.
src_def=$( (cd "$TMP" && unset COPILOT_AUTO_TIER && REVIEW_COUNCIL_HOME_FILE="$TMP/empty.env" bash "$S" source COPILOT_AUTO_TIER) )
src_env=$( (cd "$TMP" && COPILOT_AUTO_TIER=balance REVIEW_COUNCIL_HOME_FILE="$TMP/empty.env" bash "$S" source COPILOT_AUTO_TIER) )
if [ "$src_def" = default ] && [ "$src_env" = env ]; then
  echo "ok    settings.sh source tracks default vs env"
else
  echo "FAIL  settings.sh source: def='$src_def' env='$src_env'"; fails=$((fails + 1))
fi

# criteria.sh: bundled defaults, repo append/replace, explicit path, and error handling.
CRIT="$HERE/../scripts/criteria.sh"
CREPO="$TMP/crepo"; mkdir -p "$CREPO"
c_out=$(cd "$CREPO" && bash "$CRIT")
if printf '%s\n' "$c_out" | grep -q "Behavioral regressions"; then
  echo "ok    criteria.sh loads bundled defaults"
else
  echo "FAIL  criteria.sh bundled defaults"; fails=$((fails + 1))
fi

printf '## Extra\n- Check tenant filter\n' > "$CREPO/review-cycle-rules.md"
c_out=$(cd "$CREPO" && bash "$CRIT")
if printf '%s\n' "$c_out" | grep -q "Behavioral regressions" && printf '%s\n' "$c_out" | grep -q "Check tenant filter"; then
  echo "ok    criteria.sh appends repo review-cycle-rules.md by default"
else
  echo "FAIL  criteria.sh repo append"; fails=$((fails + 1))
fi

printf -- '---\nmode: replace\n---\n\n## Custom\n- Only this rule\n' > "$CREPO/review-rules.md"
c_out=$(cd "$CREPO" && bash "$CRIT")
if ! printf '%s\n' "$c_out" | grep -q "Behavioral regressions" && printf '%s\n' "$c_out" | grep -q "Only this rule"; then
  echo "ok    criteria.sh prefers review-rules.md and honors mode: replace"
else
  echo "FAIL  criteria.sh repo replace"; fails=$((fails + 1))
fi

printf '## Standalone\n- Explicit file rule\n' > "$TMP/custom-crit.md"
c_out=$(bash "$CRIT" "$TMP/custom-crit.md")
if ! printf '%s\n' "$c_out" | grep -q "Behavioral regressions" && printf '%s\n' "$c_out" | grep -q "Explicit file rule"; then
  echo "ok    criteria.sh uses explicit file standalone by default"
else
  echo "FAIL  criteria.sh explicit standalone"; fails=$((fails + 1))
fi

printf -- '---\nmode: append\n---\n## Added\n- Explicit append rule\n' > "$TMP/append-crit.md"
c_out=$(bash "$CRIT" "$TMP/append-crit.md")
if printf '%s\n' "$c_out" | grep -q "Behavioral regressions" && printf '%s\n' "$c_out" | grep -q "Explicit append rule"; then
  echo "ok    criteria.sh honors mode: append on explicit file"
else
  echo "FAIL  criteria.sh explicit append"; fails=$((fails + 1))
fi

if bash "$CRIT" "$TMP/does-not-exist.md" >/dev/null 2>&1; then
  echo "FAIL  criteria.sh missing file should fail"; fails=$((fails + 1))
else
  echo "ok    criteria.sh rejects missing file"
fi

# review-fanout.sh: focus.md, criteria.md, and --adversarial behavior across all 4 member CLIs.
BIN="$TMP/bin"; mkdir -p "$BIN"
cat > "$BIN/codex" <<'EOF'
#!/usr/bin/env bash
echo "model: stub-codex" >&2
if [ "${1:-}" = review ]; then
  echo "PATH=native $*"
elif [ "${1:-}" = exec ]; then
  out=""; args="$*"
  while [ $# -gt 0 ]; do
    if [ "$1" = "-o" ]; then out=$2; shift 2; else shift; fi
  done
  printf 'PATH=packet args=[%s] stdin=%s\n' "$args" "$(cat)" > "$out"
fi
EOF
cat > "$BIN/claude" <<'EOF'
#!/usr/bin/env bash
perl -MJSON::PP -e 'print encode_json({type=>"result",subtype=>"success",is_error=>JSON::PP::false,result=>"CLAUDE_ARGS=" . join(" ", @ARGV),modelUsage=>{"stub-claude"=>{}}}) . "\n"' -- "$@"
EOF
cat > "$BIN/copilot" <<'EOF'
#!/usr/bin/env bash
perl -MJSON::PP -e 'print encode_json({type=>"assistant.message",data=>{phase=>"final_answer",model=>"stub-cop",content=>"COPILOT_ARGS=" . join(" ", @ARGV)}}) . "\n"' -- "$@"
EOF
cat > "$BIN/agy" <<'EOF'
#!/usr/bin/env bash
if [ "${1:-}" = models ]; then
  if [ "${AGY_STUB_XHIGH:-1}" = 1 ]; then
    printf 'gemini-4-neon-xhigh\tNeon XHigh\ngemini-4-neon-high\tNeon High\ngemini-4-carbon-high\tCarbon High\n'
  else
    printf 'gemini-4-carbon-high\tCarbon High\n'
  fi
  exit 0
fi
perl -MJSON::PP -e 'print encode_json({status=>"SUCCESS",response=>"AGY_ARGS=" . join(" ", @ARGV)}) . "\n"' -- "$@"
EOF
chmod +x "$BIN/codex" "$BIN/claude" "$BIN/copilot" "$BIN/agy"

fanout_codex() {  # label focus-content criteria-content extra-flag expected-substr [expected-log-substring]
  local label=$1 focus=$2 crit=$3 flag=$4 want=$5 want_log=${6:-} sess="$TMP/sess-$RANDOM" got log
  (umask 077 && mkdir -p "$sess/prompts")
  printf 'MODE=uncommitted\nCODEX_NATIVE=1\n' > "$sess/target.env"
  printf 'FOCUS_MARKER' > "$sess/prompts/codex.md"
  [ -n "$focus" ] && printf '%s\n' "$focus" > "$sess/focus.md"
  [ -n "$crit" ] && printf '%s\n' "$crit" > "$sess/criteria.md"
  local fargs=()
  [ -n "$flag" ] && fargs=("$flag")
  ( cd "$TMP" && PATH="$BIN:$PATH" REVIEW_COUNCIL_HOME_FILE="$TMP/empty.env" CODEX_MODEL="" REVIEW_TIMEOUT=60 \
      bash "$HERE/../scripts/review-fanout.sh" ${fargs[@]+"${fargs[@]}"} "$sess" codex >/dev/null 2>&1 )
  got=$(cat "$sess/replies/codex.md" 2>/dev/null)
  log=$(cat "$sess/logs/codex.log" 2>/dev/null)
  if printf '%s\n' "$got" | grep -qF -- "$want"; then
    if [ -n "$want_log" ] && ! printf '%s\n' "$log" | grep -qF -- "$want_log"; then
      echo "FAIL  $label: missing '$want_log' in log '$log'"; fails=$((fails + 1))
    else
      echo "ok    $label"
    fi
  else
    echo "FAIL  $label: got '$got' want '$want'"; fails=$((fails + 1))
  fi
}
CODEX_MODEL=ambient-model fanout_codex "codex native without focus/criteria" "" "" "" "PATH=native review --uncommitted"
CODEX_MODEL=ambient-model fanout_codex "codex packet when focus.md set" "check race safety" "" "" "stdin=FOCUS_MARKER" "CODEX_NATIVE=1 overridden to 0 (focus.md is non-empty)"
CODEX_MODEL=ambient-model fanout_codex "codex packet when criteria.md set" "" "check regressions" "" "stdin=FOCUS_MARKER" "criteria.md is non-empty"
CODEX_MODEL=ambient-model fanout_codex "codex adversarial escalates effort" "" "" "--adversarial" 'model_reasoning_effort="high"' "ADVERSARIAL=1"

# Verify --adversarial escalation across claude, copilot (default vs pinned override), and antigravity (xhigh vs fallback).
SESS_ADV="$TMP/sess-adv"
(umask 077 && mkdir -p "$SESS_ADV/prompts")
printf 'MODE=uncommitted\nCODEX_NATIVE=0\nADVERSARIAL=1\n' > "$SESS_ADV/target.env"
for m in claude copilot antigravity; do printf 'PROMPT' > "$SESS_ADV/prompts/$m.md"; done
( cd "$TMP" && unset CLAUDE_MODEL COPILOT_MODEL COPILOT_AUTO_TIER COPILOT_EFFORT AGY_MODEL AGY_MODEL_ORDER AGY_EFFORT && \
  AGY_STUB_XHIGH=1 PATH="$BIN:$PATH" REVIEW_COUNCIL_HOME_FILE="$TMP/empty.env" REVIEW_TIMEOUT=60 \
  bash "$HERE/../scripts/review-fanout.sh" "$SESS_ADV" claude copilot antigravity >/dev/null 2>&1 )

if grep -qF -- "--effort high" "$SESS_ADV/replies/claude.md"; then
  echo "ok    claude adversarial adds --effort high"
else
  echo "FAIL  claude adversarial: $(cat "$SESS_ADV/replies/claude.md")"; fails=$((fails + 1))
fi
if grep -qF -- "--auto-tier intelligence" "$SESS_ADV/replies/copilot.md"; then
  echo "ok    copilot adversarial escalates default Fusion tier to intelligence"
else
  echo "FAIL  copilot adversarial: $(cat "$SESS_ADV/replies/copilot.md")"; fails=$((fails + 1))
fi
if grep -qF -- "--model gemini-4-neon --effort xhigh" "$SESS_ADV/replies/antigravity.md" \
   && grep -qF -- "gemini-4-neon/xhigh" "$SESS_ADV/status.md"; then
  echo "ok    antigravity adversarial picks xhigh when available"
else
  echo "FAIL  antigravity adversarial xhigh: reply='$(cat "$SESS_ADV/replies/antigravity.md")' status='$(cat "$SESS_ADV/status.md")'"; fails=$((fails + 1))
fi

# Verify explicit user overrides are preserved under --adversarial, and agy falls back to high when xhigh is unavailable.
SESS_OVR="$TMP/sess-ovr"
(umask 077 && mkdir -p "$SESS_OVR/prompts")
printf 'MODE=uncommitted\nCODEX_NATIVE=0\n' > "$SESS_OVR/target.env"
for m in copilot antigravity; do printf 'PROMPT' > "$SESS_OVR/prompts/$m.md"; done
( cd "$TMP" && unset AGY_EFFORT && \
  AGY_STUB_XHIGH=0 COPILOT_AUTO_TIER=balance PATH="$BIN:$PATH" REVIEW_COUNCIL_HOME_FILE="$TMP/empty.env" REVIEW_TIMEOUT=60 \
  bash "$HERE/../scripts/review-fanout.sh" --adversarial "$SESS_OVR" copilot antigravity >/dev/null 2>&1 )

if grep -qF -- "--auto-tier balance" "$SESS_OVR/replies/copilot.md"; then
  echo "ok    copilot adversarial respects explicit COPILOT_AUTO_TIER=balance"
else
  echo "FAIL  copilot explicit override: $(cat "$SESS_OVR/replies/copilot.md")"; fails=$((fails + 1))
fi
if grep -qF -- "--model gemini-4-carbon --effort high" "$SESS_OVR/replies/antigravity.md"; then
  echo "ok    antigravity adversarial falls back to high when xhigh unavailable"
else
  echo "FAIL  antigravity fallback to high: $(cat "$SESS_OVR/replies/antigravity.md")"; fails=$((fails + 1))
fi

[ "$fails" = 0 ] && echo "all parser checks passed" || { echo "$fails parser check(s) failed"; exit 1; }
