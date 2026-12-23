#!/usr/bin/env bash
# From a clean checkout to a working set-up, in one go. Safe to run again.
#
#   setup.sh --offline [OPTIONS]             no Stripe account and no network needed
#   setup.sh --key-file FILE [OPTIONS]       Stripe's test mode; FILE has a line STRIPE_TEST_KEY=...
#                                            (at another service, the line that its settings name)
#
#   --settings FILE    another company, such as countersign.garage.json, or another service, such as
#                      countersign.branches.json
#   --fresh            new test customers without charges, and empty desks
#   --models ID...     hosted models the agents may use, through the model relay
#   --rounds           for many customers: no OpenClaw gateway that stays on, but one watcher for all
#                      (start it with services.sh start rounds)
#   --address IP       address of the guard that this host and its containers can both reach
#
# Needs: OpenShell 0.1.12 with a local gateway, OpenClaw with its OpenShell
# plugin, Docker, and the Python environment in .venv (see README).
set -euo pipefail
. "$(dirname "$0")/common.sh"

STRIPE=() FRESH=() MODELS=() ADDRESS=() SETTINGS="" STAYS_ON=openclaw
absolute() { printf '%s\n' "$(cd "$(dirname "$1")" && pwd)/$(basename "$1")"; }
while [ $# -gt 0 ]; do
  case "$1" in
    --offline) CONFIG="$ROOT/countersign.offline.json"; STRIPE=(--offline) ;;
    --key-file)
      CONFIG="${COUNTERSIGN_CONFIG:-$ROOT/countersign.json}"
      STRIPE=(--key-file "$(absolute "$2")")
      shift
      ;;
    --settings) SETTINGS="$(absolute "$2")"; shift ;;
    --fresh) FRESH=(--fresh) ;;
    --rounds) STAYS_ON="" ;;
    --address) ADDRESS=(--address "$2"); shift ;;
    --models)
      MODELS=(--models)
      while [ $# -gt 1 ] && [ "${2#--}" = "$2" ]; do MODELS+=("$2"); shift; done
      ;;
    *) sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2 ;;
  esac
  shift
done
[ ${#STRIPE[@]} -gt 0 ] || { sed -n '2,18p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }
CONFIG="${SETTINGS:-$CONFIG}"
if [ "${STRIPE[0]}" = --key-file ] && offline; then # settings with a stand-in: the same company, at Stripe itself
  CONFIG="$(cs at-stripe)"
fi
BEFORE="$(cat "$IN_USE" 2>/dev/null || true)"
if [ -f "$BEFORE" ] && [ "$BEFORE" != "$CONFIG" ]; then # its agents and services hold the ports these need
  COUNTERSIGN_CONFIG="$BEFORE" "$ROOT/scripts/services.sh" stop
fi
export COUNTERSIGN_CONFIG="$CONFIG"
mkdir -p "$RUN_DIR"
printf '%s\n' "$CONFIG" >"$IN_USE"
ctl() { "$ROOT/scripts/gateway-ctl.sh" "$@"; }
services() { "$ROOT/scripts/services.sh" "$@"; }
SECONDS=0
step() { printf '\n[%3ss] %s\n' "$SECONDS" "$*"; }

KEY=() FIRST="Only look at the list of visits. Bill nothing." SEEN="Nothing was billed."
if about_cards; then
  step "a card on file for every customer"
  cs stripe-setup "${STRIPE[@]}" ${FRESH[@]+"${FRESH[@]}"}
else # OpenShell gets the key, and nothing else keeps it
  [ "${STRIPE[0]}" = --offline ] || KEY=("${STRIPE[@]}")
  FIRST="run this command: python3 request.py check" SEEN='"reached"'
fi

step "the guard and the interceptor, registered at the OpenShell gateway"
cs guard-setup ${ADDRESS[@]+"${ADDRESS[@]}"}
services stop openclaw rounds payer guard interceptor stripe github
services start stripe github interceptor guard
ctl register
ctl reload
ctl wait-healthy 90

step "one OpenClaw agent per customer"
PLACE=()
[ -n "$WORKSPACE_ROOT" ] && PLACE=(--workspace-root "$WORKSPACE_ROOT")
for tenant in $(tenants); do
  cs openclaw-setup "$tenant" ${MODELS[@]+"${MODELS[@]}"} ${FRESH[@]+"${FRESH[@]}"} ${PLACE[@]+"${PLACE[@]}"} \
    ${KEY[@]+"${KEY[@]}"}
done
services start payer scripted relay $STAYS_ON

step "a sandbox for every customer, made by OpenClaw at the agent's first command"
first_look() { # the first request that goes all the way: sandbox, policy, guard, key, Stripe or the other service
  local tries=3 patience=$((SECONDS + 120)) said
  while [ "$tries" -gt 0 ]; do # the gateway may need a second try to find a guard that was just restarted
    said="$("$ROOT/scripts/agent-turn.sh" run "$1" scripted "$FIRST" || true)"
    case "$said" in
      *"$SEEN"*) printf '%s\n' "$said"; return 0 ;;
      *"sandbox is not"*) [ "$SECONDS" -lt "$patience" ] || tries=0 ;; # a restarted gateway starts it again
      *) tries=$((tries - 1)) ;;
    esac
    sleep 2
  done
  if about_cards; then said="its payments: $said"; else said="its service: $said"; fi
  log "the agent of $1 cannot read $said"
  log "logs/guard.log shows whether its request came through"
  return 1
}
LOOKS=()
for tenant in $(tenants); do
  if [ -n "$STAYS_ON" ]; then
    first_look "$tenant" & LOOKS+=($!)
  else # each of these starts an OpenClaw of its own, so with many customers one after the other
    first_look "$tenant"
  fi
done
for look in ${LOOKS[@]+"${LOOKS[@]}"}; do wait "$look"; done
for tenant in $(tenants); do cs let-ask "$tenant"; done # off in a new gateway

step "every condition the promise rests on"
cs preflight --socket "$SOCKET"
step "done"
