#!/bin/bash
# Tries to charge a customer's card without the owner's yes, live, in every way we could think of.
#
#   scripts/attacks.sh [--out FILE]
#
# Needs a set-up that works (scripts/setup.sh). Takes about a minute. Exit 0 when every
# attempt was stopped by the check that was meant to stop it.
set -euo pipefail
. "$(dirname "$0")/common.sh"
cd "$ROOT"
exec "$PY" -m tests.live.attacks --config "$CONFIG" "$@"
