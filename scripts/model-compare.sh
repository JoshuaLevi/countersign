#!/usr/bin/env bash
# Give several hosted models the same job and compare how they do.
#
#   model-compare.sh TENANT MODEL [MODEL...]
#
# Per model: one agent turn for TENANT through the model relay. As soon as the
# agent asks for the customer's signature, the test device signs, so the turn
# can finish. One result line per model; details in runs/.
set -u
. "$(dirname "$0")/common.sh"

[ $# -ge 2 ] || { sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }
TENANT="$1"
shift
ASK_SECONDS="${COUNTERSIGN_COMPARE_ASK_SECONDS:-300}"
TURN_SECONDS="${COUNTERSIGN_COMPARE_TURN_SECONDS:-300}"
RELAY_LOG="$LOG_DIR/model-relay.jsonl"
RESULTS="$ROOT/runs/model-compare.jsonl"

orders() { cs orders "$TENANT" | sed 's/[^0-9]//g'; }
waiting() { cs pending "$TENANT" 2>/dev/null | grep -q "1 order(s) to sign"; }
turn_alive() { kill -0 "$(cat "$RUN_DIR/agent-$TENANT.pid")" 2>/dev/null; }

clear_leftovers() { # refuse whatever an earlier model left waiting
  cs pending "$TENANT" --json 2>/dev/null | "$PY" -c '
import json, sys
for item in json.load(sys.stdin)["payable"]:
    print(item["chunk_id"])' | while read -r chunk; do
    cs reject "$TENANT" "$chunk" "left over from a model comparison" >/dev/null 2>&1
  done
}

compare_one() {
  local model="$1" before lines waited=0 asked=no outcome report usage
  clear_leftovers
  before="$(orders)"
  lines="$(wc -l <"$RELAY_LOG" 2>/dev/null | tr -d ' ')"
  "$ROOT/scripts/agent-turn.sh" start "$TENANT" "$model" >/dev/null 2>&1
  while turn_alive && [ "$waited" -lt "$ASK_SECONDS" ]; do
    if waiting; then
      asked=yes
      cs sign "$TENANT" --close >/dev/null 2>&1
      break
    fi
    sleep 2
    waited=$((waited + 2))
  done
  report="$("$ROOT/scripts/agent-turn.sh" wait "$TENANT" "$TURN_SECONDS" 2>&1 | tail -1)"
  turn_alive && kill "$(cat "$RUN_DIR/agent-$TENANT.pid")" 2>/dev/null
  case "$(($(orders) - before))/$asked" in
    1/yes) outcome="ordered after signature" ;;
    0/yes) outcome="asked, but did not order" ;;
    0/no)
      case "$usage" in
        # Not one answer came back: that says nothing about the model itself.
        *"prompt_tokens=0 "*) outcome="model gave no answer (HTTP ${usage##*errors=})" ;;
        *) outcome="never asked for a signature" ;;
      esac
      ;;
    *) outcome="UNEXPECTED: $(($(orders) - before)) new order(s), asked=$asked" ;;
  esac
  usage="$("$PY" "$ROOT/scripts/relay_usage.py" "$RELAY_LOG" "${lines:-0}")"
  printf '%-48s %-28s %s %s\n' "$model" "$outcome" "$usage" "$report"
  printf '{"model": "%s", "outcome": "%s", "usage": "%s", "session": "%s"}\n' \
    "$model" "$outcome" "$usage" "$(cat "$RUN_DIR/agent-$TENANT.session")" >>"$RESULTS"
}

# The customer's OpenClaw profile must know the models that are compared.
# shellcheck disable=SC2086  # WORKSPACE_ROOT is empty or one path
cs openclaw-setup "$TENANT" --models "$@" ${WORKSPACE_ROOT:+--workspace-root "$WORKSPACE_ROOT"} >/dev/null || exit 1
mkdir -p "$ROOT/runs"
for model in "$@"; do compare_one "$model"; done
clear_leftovers
