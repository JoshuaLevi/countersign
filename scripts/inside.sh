#!/bin/bash
# One request from inside an agent's sandbox, with everything that agent has. To try a way around
# the owner's yes by hand.
#
#   scripts/inside.sh CUSTOMER METHOD PATH [NAME=VALUE ...]
#
#   scripts/inside.sh dock-street-14 POST /v1/payment_intents confirm=true
#
# A new payment starts as an honest bill for the customer's own card; what you type goes over it.
# Needs a set-up that works (scripts/setup.sh). Prints the answer as it came.
set -euo pipefail
. "$(dirname "$0")/common.sh"
cd "$ROOT"
exec "$PY" -m tests.live.by_hand --config "$CONFIG" "$@"
