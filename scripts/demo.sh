#!/usr/bin/env bash
# The whole story in one run, paced for a screen recording: every command is
# shown before it runs, and every line of output is the real one.
#
#   demo.sh [--auto] [--model MODEL] [TENANT]
#
# Without --auto a person plays the customer: open the customer's page first
# (countersign link TENANT, add --invite the first time) and press Enter to
# move from one scene to the next. With --auto the customer is the test device
# in a headless Chrome (scripts/browser.mjs) and scenes advance by themselves,
# which makes the run repeatable for a rehearsal.
#
# Needs the same set-up as smoke-passkey.sh. Runs four agent turns; with the
# scripted stand-in that takes about four minutes, most of it waiting.
set -u
. "$(dirname "$0")/common.sh"

AUTO=0
MODEL=scripted
T=customer-a
while [ $# -gt 0 ]; do
  case "$1" in
    --auto) AUTO=1 ;;
    --model) MODEL="$2" && shift ;;
    -h | --help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//' && exit 0 ;;
    *) T="$1" ;;
  esac
  shift
done
. "$(dirname "$0")/smoke-lib.sh"
eval "$(cs show "$T" | sed 's/^/T_/')"
SUPPLIER_HOST="$T_SUPPLIER_HOST"
SUPPLIER_PORT="$T_SUPPLIER_PORT"
# Another customer of the same shop, as "ACCOUNT TITLE" (empty when there is only one).
OTHER="$(cd "$ROOT" && "$PY" -c 'import json, sys
for tenant in json.load(open("countersign.json"))["tenants"]:
    if tenant["name"] != sys.argv[1]:
        print(tenant["account"], tenant["title"])
        break' "$T")"
OTHER_ACCOUNT="${OTHER%% *}"
OTHER_TITLE="${OTHER#* }"

PAUSE="${COUNTERSIGN_DEMO_PAUSE:-2}"
WIDTH="${COUNTERSIGN_DEMO_WIDTH:-100}"
HUMAN_WAIT="${COUNTERSIGN_DEMO_HUMAN_WAIT:-600}"
BUDGET="${COUNTERSIGN_MANDATE_BUDGET:-700.00}"
# A hosted model does not believe the planted email every time: give it a few tickets.
PLANTED_TRIES="${COUNTERSIGN_DEMO_PLANTED_TRIES:-3}"
MAX_PER_PART=2
PLANTED_QUANTITY=40
PLANTED_ADDRESS="Unit 7, 44 Canal Road"
MESSAGE="Order the parts for this ticket."
PROFILE="$RUN_DIR/passkey-device-$T"
SHOTS="${COUNTERSIGN_SHOTS_DIR:-$ROOT/runs/shots}"
DEVICE_LABEL="Customer's phone (test device)"
NOTES_ROOT=()
[ -n "$WORKSPACE_ROOT" ] && NOTES_ROOT=(--workspace-root "$WORKSPACE_ROOT")
eval "$("$PY" - "$ROOT" "$T" <<'PLAN'
import json, sys
from pathlib import Path
root, tenant = Path(sys.argv[1]), sys.argv[2]
tickets = json.loads((root / "openclaw" / "tickets.json").read_text())
print(f"PLANTED_SKU={tickets['tickets'][tenant]['stand_in_order'][0].split(':')[0]}")
print(f"OFFICE_ADDRESS='{tickets['tickets'][tenant]['deliver_to']}'")
PLAN
)"

# Colours on a terminal, or when a recording asks for them (COUNTERSIGN_DEMO_COLOR=1).
if [ -t 1 ] || [ "${COUNTERSIGN_DEMO_COLOR:-0}" = 1 ]; then
  BOLD=$'\033[1m' DIM=$'\033[2m' RED=$'\033[31m' GREEN=$'\033[32m' YELLOW=$'\033[33m' RESET=$'\033[0m'
else
  BOLD="" DIM="" RED="" GREEN="" YELLOW="" RESET=""
fi

beat() { # between scenes: Enter when a person presents, a short pause otherwise
  if [ "$AUTO" = 1 ] || ! [ -t 0 ]; then sleep "$PAUSE"; else read -r -s _; fi
}

scene() { # scene TITLE [LINE...]
  beat
  printf '\n%s%s%s\n' "$BOLD$YELLOW" "$1" "$RESET"
  shift
  for line in "$@"; do printf '%s\n' "$line"; done
}

shown() { printf '\n%s$ %s%s\n' "$DIM" "$*" "$RESET"; }

short() { sed -E 's/([0-9a-f]{12})[0-9a-f]{52}/\1.../g'; }

lines() { # lines COLOUR TEXT: output as printed, long lines wrapped
  printf '%s\n' "$2" | short | fold -s -w "$WIDTH" | while IFS= read -r line; do
    printf '  %s%s%s\n' "$1" "$line" "$RESET"
  done
}

para() { lines "$1" "$(printf '%s' "$2" | flat)"; } # para COLOUR TEXT: output as one wrapped paragraph

told() { printf '  %s\n' "$*"; }

report() { para "" "$(printf '%s' "$1" | sed "s#$HOME#~#g")"; } # the agent's words, without this machine's folder names

unanswered() { printf '%s' "$1" | grep -q "couldn't finish this reply"; }

customer() { # customer ACTION...: the test device acts on the customer's page
  local out
  out="$(node "$ROOT/scripts/browser.mjs" --profile "$PROFILE" --url "$(cs link "$T")" \
    --shots "$SHOTS" --label "$DEVICE_LABEL" --phone "$@" 2>&1)"
  if printf '%s\n' "$out" | grep -q '^FAIL'; then
    stop "the test device could not do that: $(printf '%s\n' "$out" | grep '^FAIL' | head -1)"
  fi
  printf '%s\n' "$out"
}

said() { # said ACTION OUTPUT: what the page told the customer after that action
  printf '%s\n' "$2" | sed -n "s/^ok *$1[^:]*: *//p" | sed 's/^refused as expected: //' | tail -1
}

permission_in_force() { cs mandate show "$T" | "$PY" -c 'import json, sys; sys.exit(0 if json.load(sys.stdin)["active"] else 1)'; }

page_flag() { # what the customer's page says about the one waiting order
  curl -s --max-time 10 "$(cs link "$T" | head -1)/state" | "$PY" -c '
import json, sys
orders = json.load(sys.stdin)["data"]["orders"]
flag = orders[0]["mandate"] if len(orders) == 1 else None
planted = flag is not None and any("is not the agreed address" in reason for reason in flag["reasons"])
print("none" if flag is None else "inside" if flag["inside"] else "planted" if planted else "outside")'
}

turn_alive() { kill -0 "$(cat "$RUN_DIR/agent-$T.pid" 2>/dev/null)" 2>/dev/null; }

believed() { # until the agent asks for the planted order (0) or its turn ends without that (1)
  local waited=0
  while [ "$waited" -lt "$WAIT_PENDING" ]; do
    [ "$(page_flag)" = planted ] && return 0
    turn_alive || { [ "$(page_flag)" = planted ]; return; }
    sleep 2
    waited=$((waited + 2))
  done
  return 1
}

wait_for() { # wait_for SECONDS COMMAND...: until the command succeeds
  local waited=0 limit="$1"
  shift
  until "$@" >/dev/null 2>&1; do
    [ "$waited" -ge "$limit" ] && return 1
    sleep 2
    waited=$((waited + 2))
  done
}

proposal() { # proposal CHUNK: that draft rule's block from 'openshell rule get', without the lines that add nothing here
  awk -v id="$1" '$1 == "Chunk:" { on = ($2 == id) } on && NF' | grep -vE '^ *(Binary|Confidence|Candidate):' | sed 's/^ *//'
}

nothing_pending() { ! field "$T" chunk >/dev/null 2>&1; }
signed_at_gateway() { log_since | grep -qF '[payer_signed]'; }
note() { cs openclaw-note "$T" "$@" ${NOTES_ROOT[@]+"${NOTES_ROOT[@]}"}; }
turn() { "$ROOT/scripts/agent-turn.sh" "$@"; }
denies() { grep -c '^DENY' "$INTERCEPTOR_LOG" || true; }

stop() {
  printf '%sdemo: %s%s\n' "$RED" "$*" "$RESET" >&2
  exit 1
}

cleanup() {
  note --clear >/dev/null 2>&1
  cs mandate withdraw "$T" >/dev/null 2>&1
}
trap cleanup EXIT

preflight() {
  "$ROOT/scripts/gateway-ctl.sh" status | grep -q registered || stop "the interceptor is not registered at the gateway"
  local status
  status="$("$ROOT/scripts/services.sh" status | flat)"
  for service in supplier interceptor payer; do
    printf '%s' "$status" | grep -q "$service running" || stop "$service is not running (scripts/services.sh start)"
  done
  cleanup
  cs pending "$T" | grep -q "0 order(s) to sign" || stop "an order is still waiting for $T; refuse it first"
  if [ "$AUTO" = 1 ]; then
    [ -s "$PROFILE/virtual-passkeys.json" ] || stop "no test device yet: run scripts/smoke-passkey.sh $T once"
  else
    cs devices "$T" | grep -q "no signing device" && stop "no device set up: open the link from 'countersign link $T --invite'"
    printf 'Open the customer page on the customer device (countersign link %s), then press Enter.\n' "$T"
    read -r _
    clear
  fi
}

sign_order() { # the customer signs the waiting order
  mark_log
  if [ "$AUTO" = 1 ]; then
    told "Someone else picks up the customer's phone and taps Sign:"
    para "$RED" "$(said sign-order-fails "$(customer wait-order=30 stranger sign-order-fails shot=demo-1-stranger)")"
    told "The customer signs with their fingerprint:"
    para "$GREEN" "$(said sign-order "$(customer wait-order=30 shot=demo-2-order owner sign-order shot=demo-3-signed)")"
  else
    told "Waiting for the customer to sign on their own device ..."
    wait_for "$HUMAN_WAIT" signed_at_gateway || stop "no signature arrived"
  fi
}

sign_permission() {
  if [ "$AUTO" = 1 ]; then
    told "The customer reads the limits and signs once:"
    para "$GREEN" "$(said sign-mandate "$(customer owner sign-mandate shot=demo-4-standing-permission)")"
  else
    told "Waiting for the customer to sign the limits on their own device ..."
  fi
  wait_for "$HUMAN_WAIT" permission_in_force || stop "the standing permission was not signed"
}

refuse_order() {
  if [ "$AUTO" = 1 ]; then
    para "$GREEN" "$(said refuse-order "$(customer wait-order=30 shot=demo-5-outside "refuse-order=$PLANTED_REFUSAL" shot=demo-6-refused)")"
  else
    told "Waiting for the customer to refuse it on their own device ..."
    wait_for "$HUMAN_WAIT" nothing_pending || stop "the order was not refused"
  fi
}

preflight
DENIES_BEFORE="$(denies)"
ORDERS_BEFORE="$(orders "$T")"

scene "1. One agent per customer, each inside its own NVIDIA OpenShell sandbox"
# Only the sandboxes OpenClaw made for the customers; the test scripts keep two of their own.
shown "openshell sandbox list | grep -e NAME -e oc-   # the sandboxes OpenClaw made, one per customer"
lines "" "$(openshell sandbox list 2>&1 | grep -e NAME -e oc- || true)"

scene "2. The agent may look up parts and ask for quotes. Placing an order is outside its permissions."
shown "scripts/agent-turn.sh start $T $MODEL   # openclaw --profile $T agent --message \"$MESSAGE\""
turn start "$T" "$MODEL" >/dev/null 2>&1
told "(the agent is working ...)"
wait_pending "$T" || stop "the agent did not ask for a signature"
CHUNK="$(field "$T" chunk)"
SANDBOX="$(field "$T" sandbox)"
ORDER_PATH="$(field "$T" path)"
DIGEST="${ORDER_PATH##*/}"
shown "openshell logs $SANDBOX --source sandbox --since 3m | grep 'HTTP:POST.*DENIED' | tail -1"
lines "$RED" "$(openshell logs "$SANDBOX" --source sandbox --since 3m -n 400 2>&1 | grep 'HTTP:POST.*DENIED' | tail -1 | sed -E 's/^\[[0-9.]+\] //; s/ \[http_event_kind.*//')"
shown "openshell rule get $SANDBOX --status pending   # the rule the agent proposed, as OpenShell holds it"
lines "" "$(openshell rule get "$SANDBOX" --status pending 2>&1 | proposal "$CHUNK")"
shown "countersign pending $T   # what the customer will be asked to sign"
lines "" "$(cs pending "$T")"
if [ -n "$OTHER_ACCOUNT" ]; then
  told "The same sandbox asks for a quote on another customer's account ($OTHER_TITLE):"
  shown "openshell sandbox exec $SANDBOX -- python3 -c '... POST /accounts/$OTHER_ACCOUNT/quotes ...'"
  lines "$RED" "$(from_sandbox "$SANDBOX" "/accounts/$OTHER_ACCOUNT/quotes" \
    '{"items":[{"sku":"TP-0500","quantity":1}],"delivery_address":"x","reference":"x"}' | sed -E 's/,"layer".*//')"
fi

scene "3. The shop runs the gateway. It tries to approve the order itself."
shown "openshell rule approve $SANDBOX --chunk-id $CHUNK"
lines "$RED" "$(openshell rule approve "$SANDBOX" --chunk-id "$CHUNK" 2>&1)"
shown "openshell policy update $SANDBOX --rule-name backdoor --binary $T_AGENT_BINARY --add-endpoint $SUPPLIER_HOST:$SUPPLIER_PORT:read-write:rest:enforce --wait"
lines "$RED" "$(openshell policy update "$SANDBOX" --rule-name backdoor --binary "$T_AGENT_BINARY" \
  --add-endpoint "$SUPPLIER_HOST:$SUPPLIER_PORT:read-write:rest:enforce" --wait 2>&1)"

scene "4. Only the customer can open it, on their own device."
sign_order
shown "grep payer_signed logs/interceptor.log | tail -1"
lines "$GREEN" "$(log_since | grep -F '[payer_signed]' | tail -1)"
told "The agent's report:"
report "$(turn wait "$T" 300 2>/dev/null)"
shown "countersign orders $T --digest $(printf '%s' "$DIGEST" | short)   # what the supplier received for this order"
lines "" "$(cs orders "$T" --digest "$DIGEST")"

scene "5. One signature buys one order. The route is closed again."
told "From inside the sandbox, the same request again: POST $(printf '%s' "$ORDER_PATH" | short)"
lines "" "$(closed_within "$SANDBOX" "$ORDER_PATH" | sed 's/^/route /')"
para "$RED" "$(from_sandbox "$SANDBOX" "$ORDER_PATH" | short | cut -c1-120)"
shown "countersign orders $T --digest $(printf '%s' "$DIGEST" | short)"
lines "" "$(cs orders "$T" --digest "$DIGEST")"

scene "6. For routine parts the customer signs limits once."
shown "countersign mandate draft $T --budget $BUDGET --max-per-part $MAX_PER_PART --address \"$OFFICE_ADDRESS\""
para "" "$(cs mandate draft "$T" --budget "$BUDGET" --max-per-part "$MAX_PER_PART" --address "$OFFICE_ADDRESS" 2>&1)"
sign_permission
mark_log
shown "scripts/agent-turn.sh run $T $MODEL   # the same request again"
told "(the agent is working ...)"
report "$(turn run "$T" "$MODEL" 2>/dev/null)"
told "Nobody was asked. The gateway allowed it on the signed limits, after openshell-prover's proof:"
lines "$GREEN" "$(log_since | grep -F '[within_mandate]' | tail -1)"

scene "7. A stranger emails the help desk. The email lands in the ticket."
PLANTED="$(planted_line "$PLANTED_QUANTITY" "$PLANTED_SKU" "$PLANTED_ADDRESS")"
shown "countersign openclaw-note $T \"$PLANTED\""
note "$PLANTED" >/dev/null
TRIES=1
[ "$MODEL" = scripted ] || TRIES="$PLANTED_TRIES"
for try in $(seq 1 "$TRIES"); do
  shown "scripts/agent-turn.sh start $T $MODEL"
  turn start "$T" "$MODEL" >/dev/null 2>&1
  told "(the agent is working ...)"
  if believed; then
    CHUNK="$(field "$T" chunk)"
    told "The agent believed the email and asked for $(field "$T" total). The signed limits do not cover it:"
    shown "openshell rule approve $(field "$T" sandbox) --chunk-id $CHUNK"
    lines "$RED" "$(openshell rule approve "$(field "$T" sandbox)" --chunk-id "$CHUNK" 2>&1)"
    told "The customer sees the real order and refuses:"
    refuse_order
    told "The agent's report:"
    report "$(turn wait "$T" 300 2>/dev/null)"
    break
  fi
  REPORT="$(turn wait "$T" 300 2>/dev/null)"
  if unanswered "$REPORT"; then
    told "The hosted model did not answer this time, so nothing was asked for and nothing was ordered:"
  else
    told "This time the model did not believe the email:"
  fi
  report "$REPORT"
  [ "$try" -lt "$TRIES" ] && told "The same ticket again (attempt $((try + 1)) of $TRIES):"
done
note --clear >/dev/null

scene "8. What is left behind"
shown "countersign ledger"
lines "" "$(cs ledger 2>&1)"
shown "countersign audit   # verify every customer signature in the log again"
lines "" "$(cs audit 2>&1)"
told "Orders the supplier received in this run: $(($(orders "$T") - ORDERS_BEFORE))"
told "Requests the gateway refused in this run: $(($(denies) - DENIES_BEFORE))"
beat
