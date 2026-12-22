#!/usr/bin/env bash
# A clean working day: new test customers without charges, empty desks, no old requests.
#
#   new-day.sh [--models ID...]
#
# Phones and test devices stay on file. Standing permissions end, because each
# is for one card. The automations of OpenClaw are removed; switch them on
# again with "countersign openclaw-jobs", or with "services.sh start rounds".
set -euo pipefail
. "$(dirname "$0")/common.sh"

MODELS=() KIND=() PLACE=()
case "${1:-}" in
  "") ;;
  --models) shift; MODELS=(--models "$@") ;;
  *) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2 ;;
esac
offline && KIND=(--offline)
[ -n "$WORKSPACE_ROOT" ] && PLACE=(--workspace-root "$WORKSPACE_ROOT")

old_requests() { # refuse what still waits, sandbox by sandbox
  for tenant in $(tenants); do
    for sandbox in $(cs sandboxes "$tenant"); do openshell rule clear "$sandbox" >/dev/null 2>&1 </dev/null || true; done
  done
}

"$ROOT/scripts/services.sh" stop rounds
for tenant in $(tenants); do cs openclaw-jobs "$tenant" --off >/dev/null & done
wait
old_requests
cs stripe-setup ${KIND[@]+"${KIND[@]}"} --fresh
if offline; then # the stand-in learns its customers when it starts, and forgets the old charges
  "$ROOT/scripts/services.sh" stop stripe
  "$ROOT/scripts/services.sh" start stripe
fi
for tenant in $(tenants); do
  cs openclaw-setup "$tenant" --fresh ${MODELS[@]+"${MODELS[@]}"} ${PLACE[@]+"${PLACE[@]}"} >/dev/null
done
log "a clean day for: $(tenants)"
