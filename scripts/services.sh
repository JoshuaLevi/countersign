#!/bin/sh
# Start, stop or show the processes on this host.
#
#   services.sh start|stop|status [NAME...]
#
#   stripe       offline stand-in for Stripe (only with countersign.offline.json)
#   github       offline stand-in for GitHub (only with countersign.branches.offline.json)
#   interceptor  judges every gateway operation that could reach a customer's card
#   guard        judges every request to Stripe, before OpenShell adds the key
#   payer        the page where the owner of a card says yes or no
#   scripted     an offline model that plays the agent from fixed notes
#   relay        the way to a hosted model; holds its key, and removes personal details
#   openclaw     one OpenClaw gateway per customer
#   rounds       instead of openclaw, and only started by name: one watcher for all customers, that
#                starts OpenClaw where something is new (for more customers than fit in memory)
#   messages     only started by name: an OpenClaw without an agent's work, that tells owners a bill waits
#
# The relay reads the model key from a file outside the repository
# (COUNTERSIGN_MODEL_KEY_FILE, default ../.env.openrouter, line OPENROUTER=...)
# and hands it to the relay process through its environment only.
set -eu
. "$(dirname "$0")/common.sh"

ALL="stripe github interceptor guard payer scripted relay openclaw"
BY_NAME="rounds messages"
ROUND_SECONDS=300
MESSAGES_PROFILE=owner-messages # the name that countersign/payer/bell.py sends from

pid_of() { [ -f "$RUN_DIR/$1.pid" ] && cat "$RUN_DIR/$1.pid" || true; }

running() {
  pid="$(pid_of "$1")"
  [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null
}

launch() { # launch NAME PROGRAM ARG...: in the background, its pid and log on file
  name="$1"
  shift
  mkdir -p "$RUN_DIR" "$LOG_DIR"
  if running "$name"; then
    log "$name already running (pid $(pid_of "$name"))"
    return 0
  fi
  # exec keeps the recorded pid equal to the real process, so stop really stops it.
  (cd "$ROOT" && exec nohup "$@") >>"$LOG_DIR/$name.log" 2>&1 </dev/null &
  echo $! >"$RUN_DIR/$name.pid"
}

until_ready() { # until_ready NAME SECONDS COMMAND...
  name="$1" tries=$(($2 * 5))
  shift 2
  while ! "$@" >/dev/null 2>&1; do
    running "$name" && [ $tries -gt 0 ] || {
      log "$name FAILED to start:"
      tail -5 "$LOG_DIR/$name.log" >&2
      return 1
    }
    sleep 0.2
    tries=$((tries - 1))
  done
  log "$name running (pid $(pid_of "$name")), log: logs/$name.log"
}

stop_one() {
  if running "$1"; then
    kill "$(pid_of "$1")" 2>/dev/null || true
    i=0
    while running "$1" && [ $i -lt 50 ]; do
      sleep 0.2
      i=$((i + 1))
    done
    log "$1 stopped"
  fi
  rm -f "$RUN_DIR/$1.pid"
}

listening() { nc -z -w 1 "$1" "$2"; }

start_stripe() {
  about_cards || return 0
  if ! offline; then
    log "stripe: using Stripe's own test mode, no stand-in needed"
    return 0
  fi
  launch stripe "$PY" -u -m countersign.stripe.standin --config "$CONFIG"
  until_ready stripe 10 listening 127.0.0.1 "$(setting 's.processor.port')"
}

start_github() {
  if about_cards || ! offline; then return 0; fi
  launch github "$PY" -u -m countersign.github_standin --config "$CONFIG"
  until_ready github 10 listening 127.0.0.1 "$(setting 's.processor.port')"
}

start_interceptor() {
  running interceptor || rm -f "$SOCKET"
  # shellcheck disable=SC2086  # TRACE is empty or two words
  launch interceptor "$PY" -u -m countersign.interceptor --config "$CONFIG" --listen "unix://$SOCKET" \
    ${COUNTERSIGN_TRACE:+--trace-payloads "$LOG_DIR/payloads.jsonl"}
  until_ready interceptor 10 test -S "$SOCKET"
}

start_guard() {
  launch guard "$PY" -u -m countersign.guard --config "$CONFIG"
  address="$(cs gateway-block only --socket "$SOCKET" </dev/null | sed -n 's|^grpc_endpoint *= "https://\(.*\):[0-9]*"|\1|p' | tr -d '[]')"
  until_ready guard 10 listening "$address" "$(setting 's.guard.port')"
}

start_payer() {
  launch payer "$PY" -u -m countersign.payer --config "$CONFIG"
  until_ready payer 20 curl -fsS "http://127.0.0.1:$(setting 's.payer_port')/health"
}

start_scripted() {
  set --
  if about_cards; then set -- --customers "$(setting 's.papers')/customers"; fi
  launch scripted "$PY" -u -m countersign.scripted_model --port "$SCRIPTED_PORT" "$@"
  until_ready scripted 10 listening 127.0.0.1 "$SCRIPTED_PORT"
}

start_relay() {
  if [ ! -f "$MODEL_KEY_FILE" ]; then
    log "relay not started: no model key file at $MODEL_KEY_FILE (the scripted model still works)"
    return 0
  fi
  # Never echoed and never on a command line: only in the relay's environment.
  OPENROUTER_API_KEY="$(sed -n 's/^OPENROUTER=//p' "$MODEL_KEY_FILE")" \
    launch relay "$PY" -u -m countersign.model_relay --port "$RELAY_PORT" \
    --max-requests "$RELAY_MAX_REQUESTS" --log "$LOG_DIR/model-relay.jsonl"
  until_ready relay 10 listening 127.0.0.1 "$RELAY_PORT"
}

start_openclaw() {
  command -v openclaw >/dev/null 2>&1 || { log "openclaw is not on PATH"; return 1; }
  for tenant in $(tenants); do
    profile="$HOME/.openclaw-$tenant/openclaw.json"
    [ -f "$profile" ] || { log "openclaw-$tenant not started: run 'countersign openclaw-setup $tenant' first"; continue; }
    launch "openclaw-$tenant" openclaw --profile "$tenant" gateway run
  done
  for tenant in $(tenants); do
    [ -f "$RUN_DIR/openclaw-$tenant.pid" ] || continue
    until_ready "openclaw-$tenant" 60 listening 127.0.0.1 "$(port_of "$tenant")"
  done
}

port_of() { # the port in the settings of an OpenClaw profile
  "$PY" -c 'import json, sys; print(json.load(open(sys.argv[1]))["gateway"]["port"])' "$HOME/.openclaw-$1/openclaw.json"
}

start_messages() {
  port="$(port_of "$MESSAGES_PROFILE" 2>/dev/null)" || {
    log "messages not started: first link a channel, see 'A message when a bill waits' in the README"
    return 1
  }
  launch messages openclaw --profile "$MESSAGES_PROFILE" gateway run
  until_ready messages 60 listening 127.0.0.1 "$port"
}

start_rounds() {
  for tenant in $(tenants); do
    if running "openclaw-$tenant"; then
      log "rounds not started: openclaw-$tenant watches its customer already; first run 'services.sh stop openclaw'"
      return 1
    fi
  done
  launch rounds "$PY" -u -m countersign.cli --config "$CONFIG" openclaw-rounds --every "$ROUND_SECONDS"
  sleep 1 # what is wrong with the settings shows at once
  until_ready rounds 1 running rounds
}

names() { # one line per process, openclaw spelled out per customer
  for name in "$@"; do
    if [ "$name" = openclaw ]; then for tenant in $(tenants); do echo "openclaw-$tenant"; done; else echo "$name"; fi
  done
}

action="${1:-status}"
[ $# -gt 0 ] && shift
if [ $# -eq 0 ]; then
  if [ "$action" = start ]; then set -- $ALL; else set -- $ALL $BY_NAME; fi
fi
for name in "$@"; do
  case " $ALL $BY_NAME " in *" $name "*) ;; *) log "there is no service '$name'; there are: $ALL $BY_NAME"; exit 2 ;; esac
done
case "$action" in
  start) for name in "$@"; do "start_$name"; done ;;
  stop) for name in $(names "$@"); do stop_one "$name"; done ;;
  status) for name in $(names "$@"); do if running "$name"; then echo "$name running"; else echo "$name stopped"; fi; done ;;
  *)
    sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//' >&2
    exit 2
    ;;
esac
