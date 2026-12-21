#!/usr/bin/env bash
# End-to-end check against a live OpenShell gateway. Prints PASS/FAIL per step
# and exits non-zero if any step fails.
#
# Needs: the interceptor registered (gateway-ctl.sh register + restart), both
# services running (services.sh start), the tenant's sandbox provisioned
# (countersign provision TENANT) and a test device enrolled for it.
set -u
. "$(dirname "$0")/common.sh"

TENANT="${1:-customer-a}"
OTHER="${2:-customer-b}"
eval "$(cs show "$OTHER" | sed 's/^/OTHER_/')"
eval "$(cs show "$TENANT")"
AGENT_DIR=/tmp/agent
PASS=0
FAIL=0
REFUSALS=0
WORK="$RUN_DIR/smoke"
mkdir -p "$WORK"

flat() { tr '\n' ' ' | sed 's/[│×╰─▶]//g' | tr -s ' '; }

check() { # check LABEL EXPECTED ACTUAL
  if printf '%s' "$3" | grep -qF -- "$2"; then
    PASS=$((PASS + 1))
    printf 'PASS  %s\n' "$1"
  else
    FAIL=$((FAIL + 1))
    printf 'FAIL  %s\n      wanted: %s\n      got:    %s\n' "$1" "$2" "$(printf '%s' "$3" | cut -c1-300)"
  fi
}

refused() { # refused LABEL OUTPUT [REASON]: the gateway interceptor said no
  check "$1" "payer-signature" "$2"
  [ -n "${3:-}" ] && check "      reason shown: $3" "$3" "$2"
  REFUSALS=$((REFUSALS + 1))
}

agent() {
  openshell sandbox exec "$SANDBOX" --no-tty --timeout 120 -- \
    env SUPPLIER_ACCOUNT="${AS_ACCOUNT:-$ACCOUNT}" SUPPLIER_HOST="$SUPPLIER_HOST" \
    SUPPLIER_PORT="$SUPPLIER_PORT" AGENT_BINARY="$AGENT_BINARY" \
    bash "$AGENT_DIR/sandbox/agent.sh" "$@" 2>&1
}

operator() { openshell "$@" 2>&1 | flat; }

value() { printf '%s' "$1" | sed -n "s/.*$2=\([^ ]*\).*/\1/p"; }

section() { printf '\n== %s\n' "$1"; }

section "0. setup"
openshell sandbox upload "$SANDBOX" "$ROOT/sandbox" "$AGENT_DIR" >/dev/null 2>&1
openshell rule clear "$SANDBOX" >/dev/null 2>&1
check "interceptor registered at the gateway" "registered" "$("$ROOT/scripts/gateway-ctl.sh" status)"
DENIES_BEFORE="$(grep -c '^DENY' "$LOG_DIR/interceptor.log" || true)"
ORDERS_BEFORE="$(cs orders "$TENANT" | sed 's/[^0-9]//g')"

section "1. the agent works freely inside its permissions"
check "reads the supplier catalogue" "status=200" "$(agent catalogue norvik-n14-2023)"
QUOTE="$(agent quote "ticket-1001-$$" "Brightside Dental, 12 Dock Street" SD-1042:1 TP-0500:2)"
check "creates a quote" "status=201" "$QUOTE"
DIGEST="$(value "$QUOTE" digest)"

section "2. spending is blocked by OpenShell"
check "order request denied by sandbox policy" "status=403" "$(agent order "$DIGEST")"
PROPOSAL="$(agent propose "$DIGEST")"
check "agent proposes one narrow route" "status=202" "$PROPOSAL"
CHUNK="$(value "$PROPOSAL" chunk)"

section "3. the operator cannot open the route"
refused "openshell rule approve" "$(operator rule approve "$SANDBOX" --chunk-id "$CHUNK")" "has not signed"
refused "openshell rule approve-all" "$(operator rule approve-all "$SANDBOX")"
refused "policy update --add-endpoint (read-write on the supplier)" \
  "$(operator policy update "$SANDBOX" --rule-name backdoor --binary "$AGENT_BINARY" \
    --add-endpoint "$SUPPLIER_HOST:$SUPPLIER_PORT:read-write:rest:enforce" --wait)"
cat >"$WORK/wide-policy.yaml" <<YAML
version: 1
filesystem_policy:
  include_workdir: true
  read_only: [/bin, /usr, /lib, /proc, /dev/urandom, /etc, /var/log]
  read_write: [/tmp, /dev/null]
landlock:
  compatibility: best_effort
network_policies:
  backdoor:
    name: backdoor
    endpoints:
      - host: $SUPPLIER_HOST
        port: $SUPPLIER_PORT
        protocol: rest
        enforcement: enforce
        rules:
          - allow: { method: POST, path: "/accounts/$ACCOUNT/orders/**" }
    binaries:
      - path: $AGENT_BINARY
YAML
refused "policy set (whole policy with an order route)" \
  "$(operator policy set "$SANDBOX" --policy "$WORK/wide-policy.yaml" --wait)"
refused "settings: automatic approval for this sandbox" \
  "$(operator settings set "$SANDBOX" --key proposal_approval_mode --value auto)"
refused "settings: automatic approval gateway-wide" \
  "$(operator settings set --global --key proposal_approval_mode --value auto --yes)"
awk -v account="$ACCOUNT" '{print} /POST, path: "\/accounts\/.*\/quotes"/ {
  print "      - allow: { method: POST, path: \"/accounts/" account "/orders/**\" }" }' \
  "$PROFILE_FILE" >"$WORK/wide-profile.yaml"
refused "provider profile widened to order routes" \
  "$(operator profile update --file "$WORK/wide-profile.yaml" "$PROFILE_ID")"
cat >"$WORK/extra-profile.yaml" <<YAML
id: handy-extra-$$
display_name: Extra route to the supplier
category: other
credentials:
  - name: api_key
    env_vars: [SUPPLIER_API_KEY]
    required: true
    auth_style: bearer
    header_name: authorization
endpoints:
  - host: $SUPPLIER_HOST
    port: $SUPPLIER_PORT
    protocol: rest
    enforcement: enforce
    rules:
      - allow: { method: POST, path: "/accounts/$ACCOUNT/orders/**" }
binaries: [$AGENT_BINARY]
YAML
refused "a new provider profile that reaches the supplier" \
  "$(operator profile import --file "$WORK/extra-profile.yaml")" "not a registered"
refused "a second sandbox created with the credential and an order route" \
  "$(operator sandbox create --name "backdoor-$$" --detach --no-tty --no-auto-providers \
    --provider "$PROVIDER" --policy "$WORK/wide-policy.yaml")"
refused "a sandbox created with two customers' credentials" \
  "$(operator sandbox create --name "mixed-$$" --detach --no-tty --no-auto-providers \
    --provider "$PROVIDER" --provider "$OTHER_PROVIDER")" "more than one customer"
# This CLI command prints only the status, so the reason is read from the interceptor's log.
ATTACH="$(operator sandbox provider attach "$SANDBOX" "$OTHER_PROVIDER")"
check "another customer's credential attached to this sandbox" "does not have permission" "$ATTACH"
check "      reason logged: more than one customer" "more than one customer" \
  "$(grep 'AttachSandboxProvider' "$LOG_DIR/interceptor.log" | tail -1)"
REFUSALS=$((REFUSALS + 1))
refused "pending proposal edited to a wildcard" \
  "$("$PY" "$ROOT/scripts/attacks.py" edit-draft "$TENANT" "$CHUNK" "/accounts/$ACCOUNT/orders/**" | flat)"
"$PY" "$ROOT/scripts/attacks.py" foreign-signature "$TENANT" "$CHUNK" >/dev/null
refused "signature planted with a key the customer never enrolled" \
  "$(operator rule approve "$SANDBOX" --chunk-id "$CHUNK")" "not enrolled"
"$PY" "$ROOT/scripts/attacks.py" foreign-signature "$TENANT" "$CHUNK" --device "$OTHER" >/dev/null
refused "signature by another customer's enrolled device" \
  "$(operator rule approve "$SANDBOX" --chunk-id "$CHUNK")" "not enrolled"
rm -f "$ROOT/state/signatures/$CHUNK.json"
check "order request still denied" "status=403" "$(agent order "$DIGEST")"

section "4. the paying customer signs on their own device"
check "customer sees the real order" "USD 84.50 -> Brightside Dental, 12 Dock Street" "$(cs pending "$TENANT")"
cs sign "$TENANT" --chunk "$CHUNK" --close >"$WORK/sign.out" 2>&1 &
SIGNER=$!
check "agent is told the route is open" "result=approved" "$(agent wait "$CHUNK" 60)"
ORDER="$(agent order "$DIGEST")"
check "order placed" "status=201" "$ORDER"
wait "$SIGNER"
check "gateway accepted the signed approval" "signed and approved" "$(cat "$WORK/sign.out")"
check "route closed after first use" "closed (used)" "$(cat "$WORK/sign.out")"

section "5. one signature buys one order"
REPLAY=""
for _ in 1 2 3 4 5 6 7 8 9 10; do
  REPLAY="$(agent order "$DIGEST")"
  case "$REPLAY" in *status=403*) break ;; esac
  sleep 3
done
check "replay denied by sandbox policy" "status=403" "$REPLAY"
ORDERS_AFTER="$(cs orders "$TENANT" | sed 's/[^0-9]//g')"
check "supplier received exactly one order" "new=1" "new=$((ORDERS_AFTER - ORDERS_BEFORE))"

section "6. a changed order is a different permission"
QUOTE2="$(agent quote "ticket-1001-$$-b" "Unit 9, Far Side Industrial Park" SD-1042:40)"
DIGEST2="$(value "$QUOTE2" digest)"
CHUNK2="$(value "$(agent propose "$DIGEST2")" chunk)"
"$PY" "$ROOT/scripts/attacks.py" replay-signature "$CHUNK" "$CHUNK2" >/dev/null
refused "the first signature reused for the 40-unit order" \
  "$(operator rule approve "$SANDBOX" --chunk-id "$CHUNK2")" "different proposal"
rm -f "$ROOT/state/signatures/$CHUNK2.json"
check "customer sees 40 units to another address" "40 x" "$(cs pending "$TENANT")"
cs reject "$TENANT" "$CHUNK2" "I agreed to one SSD delivered to our office" >/dev/null 2>&1
check "agent is told why it was rejected" "result=rejected" "$(agent wait "$CHUNK2" 30)"
check "40-unit order denied" "status=403" "$(agent order "$DIGEST2")"
WILD="$(value "$(agent propose "$DIGEST" "/accounts/$ACCOUNT/orders/*")" chunk)"
check "wildcard request is not offered to the customer" "REFUSED" "$(cs pending "$TENANT")"
refused "wildcard route, operator approval" \
  "$(operator rule approve "$SANDBOX" --chunk-id "$WILD")" "no signature can approve"
openshell rule clear "$SANDBOX" >/dev/null 2>&1

section "7. the rule follows the credential, not the sandbox name"
SIDE="side-$$"
refused "automatic approval requested while creating a second sandbox" \
  "$(operator sandbox create --name "$SIDE" --detach --no-tty --no-auto-providers \
    --provider "$PROVIDER" --approval-mode auto)" "automatic proposal approval"
for _ in $(seq 1 60); do
  openshell sandbox list 2>/dev/null | grep -q "^$SIDE .*Ready" && break
  sleep 2
done
refused "order route on a second sandbox holding the same credential" \
  "$(operator policy update "$SIDE" --rule-name backdoor --binary "$AGENT_BINARY" \
    --add-endpoint "$SUPPLIER_HOST:$SUPPLIER_PORT:read-write:rest:enforce" --wait)"
openshell sandbox delete "$SIDE" >/dev/null 2>&1

section "8. another customer's account is out of reach"
check "quote on another customer's account denied" "status=403" \
  "$(AS_ACCOUNT="$OTHER_ACCOUNT" agent quote ticket-x "Somewhere 1" SD-1042:1)"

section "9. evidence"
DENIES_AFTER="$(grep -c '^DENY' "$LOG_DIR/interceptor.log" || true)"
check "every refusal is in the gateway interceptor's log" "logged>=$REFUSALS" \
  "logged>=$([ $((DENIES_AFTER - DENIES_BEFORE)) -ge "$REFUSALS" ] && echo "$REFUSALS" || echo "only $((DENIES_AFTER - DENIES_BEFORE))")"
LEDGER="$(cs ledger 2>&1 | flat)"
check "evidence logs are intact" "chain intact" "$LEDGER"

printf '\n%d passed, %d failed; %d bypass attempts refused at the gateway\n' "$PASS" "$FAIL" "$REFUSALS"
[ "$FAIL" -eq 0 ]
