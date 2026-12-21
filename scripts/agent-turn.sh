#!/bin/sh
# One OpenClaw agent turn for one customer.
#
#   agent-turn.sh start TENANT [MODEL] [MESSAGE]   run in the background, print the session id
#   agent-turn.sh wait  TENANT [SECONDS]           wait for that turn, print the agent's report
#   agent-turn.sh run   TENANT [MODEL] [MESSAGE]   start, then wait
#
# MODEL is "scripted" (default, the offline stand-in) or a hosted model id such
# as vendor/model-name, which goes through the local model relay. The agent
# waits a little for the owner's answer and otherwise leaves the bill for its
# next run, so sign on the customer page (or with "countersign sign TENANT")
# while it runs or later. When this customer's OpenClaw gateway is running the
# turn goes through it; otherwise OpenClaw runs the turn on its own.
set -eu
. "$(dirname "$0")/common.sh"

DEFAULT_MESSAGE="Do today's billing."
TURN_TIMEOUT="${COUNTERSIGN_TURN_TIMEOUT:-600}"

usage() {
  sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//' >&2
  exit 2
}

model_ref() {
  case "$1" in
    scripted | "") echo "scripted/scripted-1" ;;
    relay/* | scripted/*) echo "$1" ;;
    *) echo "relay/$1" ;;
  esac
}

start_turn() {
  tenant="$1"
  model="$(model_ref "${2:-scripted}")"
  message="${3:-$DEFAULT_MESSAGE}"
  cs show "$tenant" >/dev/null # fails for an unknown customer
  command -v openclaw >/dev/null 2>&1 || {
    log "openclaw is not on PATH"
    exit 1
  }
  mkdir -p "$RUNS_DIR" "$RUN_DIR"
  session="$tenant-$(date +%Y%m%d-%H%M%S)"
  LOCAL="--local"
  [ "$("$ROOT/scripts/services.sh" status openclaw | grep -c "openclaw-$tenant running")" = 1 ] && LOCAL=""
  # TZ=UTC keeps the local time zone out of the prompt.
  # shellcheck disable=SC2086  # LOCAL is empty or one word
  (TZ=UTC exec nohup openclaw --profile "$tenant" agent $LOCAL --agent main \
    --session-id "$session" --model "$model" --timeout "$TURN_TIMEOUT" --json \
    --message "$message") >"$RUNS_DIR/$session.json" 2>"$RUNS_DIR/$session.err" </dev/null &
  echo $! >"$RUN_DIR/agent-$tenant.pid"
  echo "$session" >"$RUN_DIR/agent-$tenant.session"
  log "$tenant: turn $session started with $model"
  echo "$session"
}

wait_turn() {
  tenant="$1"
  limit="${2:-$TURN_TIMEOUT}"
  [ -f "$RUN_DIR/agent-$tenant.session" ] || {
    log "no turn was started for $tenant"
    exit 1
  }
  session="$(cat "$RUN_DIR/agent-$tenant.session")"
  pid="$(cat "$RUN_DIR/agent-$tenant.pid")"
  waited=0
  while kill -0 "$pid" 2>/dev/null; do
    if [ "$waited" -ge "$limit" ]; then
      log "$tenant: turn $session still running after ${limit}s"
      exit 3
    fi
    sleep 1
    waited=$((waited + 1))
  done
  "$PY" "$ROOT/scripts/turn_report.py" "$RUNS_DIR/$session.json" "$RUNS_DIR/$session.err"
}

[ $# -ge 2 ] || usage
action="$1"
shift
case "$action" in
  start) start_turn "$@" >/dev/null && cat "$RUN_DIR/agent-$1.session" ;;
  wait) wait_turn "$@" ;;
  run)
    start_turn "$@" >/dev/null
    wait_turn "$1"
    ;;
  *) usage ;;
esac
