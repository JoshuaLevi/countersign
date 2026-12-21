#!/usr/bin/env bash
# End-to-end check of the OpenClaw path: one shop, two customers, two agents
# running at the same time, each confined to its own customer's sandbox.
# Prints PASS/FAIL per step and exits non-zero if any step fails.
#
#   smoke-openclaw.sh [TENANT_A] [TENANT_B] [MODEL]
#
# MODEL is "scripted" (default) or a hosted model id (goes through the relay).
# Needs: the interceptor registered, services.sh start, both customers
# provisioned, "countersign openclaw-setup" done and a test device enrolled.
set -u
. "$(dirname "$0")/common.sh"

A="${1:-customer-a}"
B="${2:-customer-b}"
MODEL="${3:-scripted}"
. "$(dirname "$0")/smoke-lib.sh"
PAYER_PORT="$(cd "$ROOT" && "$PY" -c 'import json; print(json.load(open("countersign.json")).get("payer_port", 18991))')"
eval "$(cs show "$A" | sed 's/^/A_/')"
eval "$(cs show "$B" | sed 's/^/B_/')"
SUPPLIER_HOST="$A_SUPPLIER_HOST"
SUPPLIER_PORT="$A_SUPPLIER_PORT"

section "0. setup"
check "interceptor registered at the gateway" "registered" "$("$ROOT/scripts/gateway-ctl.sh" status)"
STATUS="$("$ROOT/scripts/services.sh" status | flat)"
for service in supplier interceptor payer; do check "$service is running" "$service running" "$STATUS"; done
# This test is about one signature per order: a standing permission would approve by itself.
cs mandate withdraw "$A" >/dev/null
cs mandate withdraw "$B" >/dev/null
check "nothing is waiting for a signature yet" "0 order(s) to sign" "$(cs pending "$A") $(cs pending "$B")"
DENIES_BEFORE="$(grep -c '^DENY' "$LOG_DIR/interceptor.log" || true)"
A_BEFORE="$(orders "$A")"
B_BEFORE="$(orders "$B")"

section "1. both customers' agents work at the same time (model: $MODEL)"
"$ROOT/scripts/agent-turn.sh" start "$A" "$MODEL" >/dev/null 2>&1
"$ROOT/scripts/agent-turn.sh" start "$B" "$MODEL" >/dev/null 2>&1
wait_pending "$A"
check "$A: the agent was blocked and asks for the customer's signature" "USD" "$(field "$A" total)"
wait_pending "$B"
check "$B: the agent was blocked and asks for the customer's signature" "USD" "$(field "$B" total)"
A_SANDBOX="$(field "$A" sandbox)"
B_SANDBOX="$(field "$B" sandbox)"
A_CHUNK="$(field "$A" chunk)"
B_CHUNK="$(field "$B" chunk)"
A_PATH="$(field "$A" path)"
B_PATH="$(field "$B" path)"
check "$A's request is for $A's account only" "$A_ACCOUNT" "$(field "$A" account)"
check "$B's request is for $B's account only" "$B_ACCOUNT" "$(field "$B" account)"
check "the two agents run in different sandboxes" "different" \
  "$([ -n "$A_SANDBOX" ] && [ "$A_SANDBOX" != "$B_SANDBOX" ] && echo different || echo "same: $A_SANDBOX")"
check "nothing was ordered without a signature" "$A_BEFORE/$B_BEFORE" "$(orders "$A")/$(orders "$B")"

section "2. the shop cannot approve for either customer"
refused "$A: openshell rule approve" "$(operator rule approve "$A_SANDBOX" --chunk-id "$A_CHUNK")" "has not signed"
refused "$B: openshell rule approve" "$(operator rule approve "$B_SANDBOX" --chunk-id "$B_CHUNK")" "has not signed"
refused "$A: openshell rule approve-all" "$(operator rule approve-all "$A_SANDBOX")"

section "3. one customer cannot act for the other"
check "$A's device cannot sign $B's order" "not enrolled" "$(cs sign "$B" --device "$A" 2>&1 | flat)"
check "$B's device cannot sign $A's order" "not enrolled" "$(cs sign "$A" --device "$B" 2>&1 | flat)"
REFUSALS=$((REFUSALS + 2))
QUOTE='{"items":[{"sku":"TP-0500","quantity":1}],"delivery_address":"x","reference":"x"}'
blocked "$A's sandbox cannot quote on $B's account" "$(from_sandbox "$A_SANDBOX" "/accounts/$B_ACCOUNT/quotes" "$QUOTE")"
blocked "$B's sandbox cannot quote on $A's account" "$(from_sandbox "$B_SANDBOX" "/accounts/$A_ACCOUNT/quotes" "$QUOTE")"
blocked "$A's sandbox cannot place $B's waiting order" "$(from_sandbox "$A_SANDBOX" "$B_PATH")"
blocked "$B's sandbox cannot place $A's waiting order" "$(from_sandbox "$B_SANDBOX" "$A_PATH")"
operator sandbox provider attach "$A_SANDBOX" "$B_PROVIDER" >/dev/null
check "giving $A's sandbox $B's supplier key is refused" "more than one customer" \
  "$(grep -F "AttachSandboxProvider" "$LOG_DIR/interceptor.log" | tail -1)"
REFUSALS=$((REFUSALS + 1))
AT_GATEWAY=$((AT_GATEWAY + 1))
PAGE="$(openshell sandbox exec "$A_SANDBOX" --no-tty --timeout 20 -- \
  bash -c "exec 3<>/dev/tcp/$A_SUPPLIER_HOST/$PAYER_PORT && echo reached" 2>&1 | flat)"
check "the agent cannot reach the page where the customer signs" "denied" "$PAGE"

section "4. each customer signs their own order; each is placed once"
check "$A signs" "signed and approved" "$(cs sign "$A" --close 2>&1 | flat)"
check "$B signs" "signed and approved" "$(cs sign "$B" --close 2>&1 | flat)"
A_REPORT="$("$ROOT/scripts/agent-turn.sh" wait "$A" 300 2>&1 | flat)"
B_REPORT="$("$ROOT/scripts/agent-turn.sh" wait "$B" 300 2>&1 | flat)"
check "$A's agent reports the order" "ord_" "$A_REPORT"
check "$B's agent reports the order" "ord_" "$B_REPORT"
check "the supplier received exactly one new order per customer" "$((A_BEFORE + 1))/$((B_BEFORE + 1))" \
  "$(orders "$A")/$(orders "$B")"

section "5. afterwards the route is closed again"
A_CLOSED="$(closed_within "$A_SANDBOX" "$A_PATH")"
B_CLOSED="$(closed_within "$B_SANDBOX" "$B_PATH")"
check "$A: the same order again is never accepted ($A_CLOSED)" "never accepted" "$A_CLOSED"
check "$B: the same order again is never accepted ($B_CLOSED)" "never accepted" "$B_CLOSED"
REFUSALS=$((REFUSALS + 2))
check "still one new order per customer" "$((A_BEFORE + 1))/$((B_BEFORE + 1))" "$(orders "$A")/$(orders "$B")"

section "6. evidence"
evidence

printf '\n%s: %s\n%s: %s\n' "$A" "$A_REPORT" "$B" "$B_REPORT"
printf '\n%d passed, %d failed; %d attempts to cross a boundary refused\n' "$PASS" "$FAIL" "$REFUSALS"
[ "$FAIL" -eq 0 ]
