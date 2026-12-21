#!/bin/sh
# Start / stop the host processes: the mock supplier, the gateway interceptor,
# the payer page and the two local model endpoints OpenClaw talks to (the
# scripted stand-in, and the relay to a hosted model provider).
#
#   services.sh start|stop|status [supplier|interceptor|payer|scripted|relay]
#
# The relay reads the model key from a file outside the repository
# (COUNTERSIGN_MODEL_KEY_FILE, default ../.env.openrouter, line OPENROUTER=...)
# and hands it to the relay process through its environment only.
set -eu
. "$(dirname "$0")/common.sh"

pid_of() { [ -f "$RUN_DIR/$1.pid" ] && cat "$RUN_DIR/$1.pid" || true; }

running() {
  pid="$(pid_of "$1")"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

start_one() {
  name="$1"
  shift
  mkdir -p "$RUN_DIR" "$LOG_DIR"
  if running "$name"; then
    log "$name already running (pid $(pid_of "$name"))"
    return 0
  fi
  # exec keeps the recorded pid equal to the Python process, so stop really stops it.
  (cd "$ROOT" && exec nohup "$PY" -u "$@") >>"$LOG_DIR/$name.log" 2>&1 </dev/null &
  echo $! >"$RUN_DIR/$name.pid"
  sleep 1
  if running "$name"; then
    log "$name started (pid $(pid_of "$name")), log: logs/$name.log"
  else
    log "$name FAILED to start:"
    tail -5 "$LOG_DIR/$name.log" >&2
    return 1
  fi
}

stop_one() {
  if running "$1"; then
    kill "$(pid_of "$1")" 2>/dev/null || true
    i=0
    while running "$1" && [ $i -lt 25 ]; do
      sleep 0.2
      i=$((i + 1))
    done
    log "$1 stopped"
  fi
  rm -f "$RUN_DIR/$1.pid"
}

start_supplier() { start_one supplier -m countersign.supplier --config "$CONFIG"; }

start_interceptor() {
  rm -f "$SOCKET"
  # shellcheck disable=SC2086  # TRACE is empty or two words
  start_one interceptor -m countersign.interceptor --config "$CONFIG" --listen "unix://$SOCKET" \
    ${COUNTERSIGN_TRACE:+--trace-payloads "$LOG_DIR/payloads.jsonl"}
  i=0
  while [ ! -S "$SOCKET" ] && [ $i -lt 25 ]; do
    sleep 0.2
    i=$((i + 1))
  done
  [ -S "$SOCKET" ] || { log "interceptor did not create its socket"; return 1; }
}

start_payer() { start_one payer -m countersign.payer --config "$CONFIG"; }

start_scripted() {
  start_one scripted -m countersign.scripted_model --port "$SCRIPTED_PORT" --tickets "$ROOT/openclaw/tickets.json"
}

start_relay() {
  if [ ! -f "$MODEL_KEY_FILE" ]; then
    log "relay not started: no model key file at $MODEL_KEY_FILE (the scripted stand-in still works)"
    return 0
  fi
  (
    # Never echoed and never on a command line: only in the relay's environment.
    OPENROUTER_API_KEY="$(sed -n 's/^OPENROUTER=//p' "$MODEL_KEY_FILE")"
    export OPENROUTER_API_KEY
    start_one relay -m countersign.model_relay --port "$RELAY_PORT" \
      --max-requests "$RELAY_MAX_REQUESTS" --log "$LOG_DIR/model-relay.jsonl"
  )
}

action="${1:-status}"
which="${2:-all}"
for name in supplier interceptor payer scripted relay; do
  [ "$which" = all ] || [ "$which" = "$name" ] || continue
  case "$action" in
    start) "start_$name" ;;
    stop) stop_one "$name" ;;
    status) if running "$name"; then echo "$name running"; else echo "$name stopped"; fi ;;
    *)
      echo "usage: $0 start|stop|status [supplier|interceptor|payer|scripted|relay]" >&2
      exit 2
      ;;
  esac
done
