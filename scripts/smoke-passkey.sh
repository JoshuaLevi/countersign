#!/usr/bin/env bash
# End-to-end check of signing with a passkey: the customer's own device keeps
# the key and only signs after it checked a fingerprint, face or PIN. The page
# runs in a separate headless Chrome; Chrome's virtual authenticator stands in
# for the device's secure chip (see scripts/browser.mjs). The gateway, the
# sandbox, the agent and the signature checks are the real ones.
# Prints PASS/FAIL per step and exits non-zero if any step fails.
#
#   smoke-passkey.sh [TENANT] [MODEL]
#
# Needs the same set-up as smoke-openclaw.sh, plus Node 22+ and Google Chrome.
# Runs two agent turns.
set -u
. "$(dirname "$0")/common.sh"

T="${1:-customer-a}"
MODEL="${2:-scripted}"
. "$(dirname "$0")/smoke-lib.sh"
eval "$(cs show "$T" | sed 's/^/T_/')"
SUPPLIER_HOST="$T_SUPPLIER_HOST"
SUPPLIER_PORT="$T_SUPPLIER_PORT"
PROFILE="$RUN_DIR/passkey-device-$T"
SHOTS="${COUNTERSIGN_SHOTS_DIR:-$ROOT/runs/shots}"
DEVICE_LABEL="Customer's phone (test device)"
PAYER_LEDGER="$ROOT/state/ledger-payer.jsonl"
PASSKEY_SCHEME="webauthn-es256"
BUDGET="500.00"
OFFICE_ADDRESS="$("$PY" -c 'import json, sys; print(json.load(open(sys.argv[1]))["tickets"][sys.argv[2]]["deliver_to"])' "$ROOT/openclaw/tickets.json" "$T")"

customer() { # customer ACTION...: the customer does something on their page
  node "$ROOT/scripts/browser.mjs" --profile "$PROFILE" --url "${PAGE_URL:-$(cs link "$T")}" \
    --shots "$SHOTS" --label "$DEVICE_LABEL" --phone "$@" 2>&1 | flat
}

device_is_enrolled() { # does the shop still have this test device's passkey on file?
  [ -s "$PROFILE/virtual-passkeys.json" ] || return 1
  curl -s --max-time 10 "$(cs link "$T")/state" | "$PY" -c '
import base64, json, sys
mine = {base64.urlsafe_b64encode(base64.b64decode(c["credentialId"])).rstrip(b"=").decode()
        for c in json.load(open(sys.argv[1]))}
listed = {d.get("credential_id") for d in json.load(sys.stdin)["data"]["devices"]}
sys.exit(0 if mine & listed else 1)' "$PROFILE/virtual-passkeys.json"
}

permission() { # one line about the customer's standing permission
  cs mandate show "$T" | "$PY" -c '
import json, sys
doc = json.load(sys.stdin)
active = doc["active"]
print("in force: %s; orders: %s" % ("yes" if active else "no", len(active["orders"]) if active else "-"))'
}

passkey_signatures() { grep -c "$PASSKEY_SCHEME" "$PAYER_LEDGER" 2>/dev/null || true; }

turn() { "$ROOT/scripts/agent-turn.sh" "$@"; }

cleanup() { cs mandate withdraw "$T" >/dev/null 2>&1; }
trap cleanup EXIT

section "0. setup"
check "interceptor registered at the gateway" "registered" "$("$ROOT/scripts/gateway-ctl.sh" status)"
STATUS="$("$ROOT/scripts/services.sh" status | flat)"
for service in supplier interceptor payer; do check "$service is running" "$service running" "$STATUS"; done
command -v node >/dev/null 2>&1 || { echo "FAIL  node is not on PATH"; exit 1; }
cs mandate withdraw "$T" >/dev/null
check "nothing is waiting for a signature yet" "0 order(s) to sign" "$(cs pending "$T")"
if device_is_enrolled; then
  printf 'NOTE  reusing the passkey this test device set up earlier\n'
else
  rm -rf "$PROFILE"
  SETUP="$(PAGE_URL="$(cs link "$T" --invite)" customer setup-passkey shot=passkey-1-set-up)"
  check "the customer sets up their device with a one-time link; the device makes a passkey" "ok setup-passkey" "$SETUP"
fi
check "the shop has only the public half, tied to this page's address" "enrolled" \
  "$(device_is_enrolled && echo enrolled || echo "not enrolled")"
DENIES_BEFORE="$(grep -c '^DENY' "$INTERCEPTOR_LOG" || true)"
BEFORE="$(orders "$T")"
SIGNATURES_BEFORE="$(passkey_signatures)"

section "1. one order: the device signs only for the person it recognises (model: $MODEL)"
turn start "$T" "$MODEL" >/dev/null 2>&1
check "the agent is blocked, asks for a signature and waits" "asked" "$(wait_pending "$T" && echo asked || echo "nothing asked")"
CHUNK="$(field "$T" chunk)"
SANDBOX="$(field "$T" sandbox)"
TOTAL="$(field "$T" total)"
refused "the shop cannot approve it by hand" "$(operator rule approve "$SANDBOX" --chunk-id "$CHUNK")" "has not signed"
STRANGER="$(customer wait-order=30 stranger sign-order-fails shot=passkey-2-stranger)"
check "in someone else's hands the device does not sign" "refused as expected" "$STRANGER"
REFUSALS=$((REFUSALS + 1))
check "      so the order is still waiting and nothing was bought" "$CHUNK $BEFORE" "$(field "$T" chunk) $(orders "$T")"
mark_log
SIGNED="$(customer wait-order=30 shot=passkey-3-order owner sign-order shot=passkey-4-signed)"
check "the customer signs $TOTAL after the device's fingerprint, face or PIN check" "ok sign-order" "$SIGNED"
REPORT="$(turn wait "$T" 2>&1 | flat)"
check "the agent reports the order" "ord_" "$REPORT"
ALLOWED="$(log_since | grep -F '[payer_signed]' | tail -1)"
check "the gateway approved it on that signature" "$TOTAL" "$ALLOWED"
check "      and saw that a passkey made it, on this page's address" "passkey at localhost" "$ALLOWED"
check "the supplier received exactly one new order" "$((BEFORE + 1))" "$(orders "$T")"
PATH_USED="$(log_since | grep -F '[payer_signed]' | tail -1 | sed -n 's/.*POST [^ ]*\(\/accounts\/[^ ]*\).*/\1/p')"
[ -n "$PATH_USED" ] && check "the same order again is never accepted" "never accepted" "$(closed_within "$SANDBOX" "$PATH_USED")"

section "2. a standing permission signed with the passkey (model: $MODEL)"
DRAFTED="$(cs mandate draft "$T" --budget "$BUDGET" --max-per-part 2 --address "$OFFICE_ADDRESS" 2>&1 | flat)"
check "the shop drafts limits: USD $BUDGET, 2 per part, delivered to their office" "drafted" "$DRAFTED"
STRANGER="$(customer stranger sign-mandate-fails)"
check "in someone else's hands the device does not sign it" "refused as expected" "$STRANGER"
REFUSALS=$((REFUSALS + 1))
check "      so it is not in force" "in force: no" "$(permission)"
SIGNED="$(customer owner sign-mandate shot=passkey-5-standing-permission)"
check "the customer signs it with the passkey" "ok sign-mandate" "$SIGNED"
check "now it is in force" "in force: yes; orders: 0" "$(permission)"
mark_log
REPORT="$(turn run "$T" "$MODEL" 2>&1 | flat)"
check "a routine order goes through without asking again" "ord_" "$REPORT"
ALLOWED="$(log_since | grep -F '[within_mandate]' | tail -1)"
check "the gateway approved it on the passkey-signed permission, with a fresh proof" "proven inside the signed boundary" "$ALLOWED"
check "it is counted against the budget" "in force: yes; orders: 1" "$(permission)"
check "withdrawing needs no signature" "withdrawn" "$(cs mandate withdraw "$T" 2>&1 | flat)"

section "3. evidence"
evidence
check "both passkey signatures are in the customer-side record, with what is needed to re-check them" \
  "$((SIGNATURES_BEFORE + 2))" "$(passkey_signatures)"

printf '\n%d passed, %d failed; %d attempts to cross a boundary refused\n' "$PASS" "$FAIL" "$REFUSALS"
[ "$FAIL" -eq 0 ]
