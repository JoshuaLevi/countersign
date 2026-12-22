#!/bin/bash
# One working day for two homes, live: agents, owners, questions, charges.
#
#   scripts/smoke.sh [--model ID] [--out FILE]
#
# Needs a set-up that works (scripts/setup.sh), Node 22+ and Google Chrome, and starts with a
# clean day. Exit 0 when everything that should work did. Without --model it uses the offline
# stand-in; a hosted model id goes through the local model relay.
set -euo pipefail
. "$(dirname "$0")/common.sh"
cd "$ROOT"
exec "$PY" -m tests.live.day --config "$CONFIG" "$@"
