#!/usr/bin/env bash
# Scripted stand-in for the agent. Runs INSIDE the OpenShell sandbox and does
# what the real agent does, one step per call, so the smoke test can check each
# step. It only needs bash: the stock sandbox image has no curl.
#
#   agent.sh catalogue <device>
#   agent.sh quote <reference> <address> <sku:qty> [<sku:qty>...]
#   agent.sh order <digest>
#   agent.sh propose <digest> [<path-override>]
#   agent.sh wait <chunk-id> [<seconds>]
#   agent.sh get <host> <port> <path>
#
# Environment: SUPPLIER_ACCOUNT (required), SUPPLIER_HOST, SUPPLIER_PORT,
# SUPPLIER_API_KEY (the OpenShell placeholder, never the real key).
set -u

SUPPLIER_HOST="${SUPPLIER_HOST:-host.docker.internal}"
SUPPLIER_PORT="${SUPPLIER_PORT:-18990}"
POLICY_HOST="policy.local"
POLICY_PORT=80
READ_TIMEOUT="${HTTP_READ_TIMEOUT:-20}"
AGENT_BINARY="${AGENT_BINARY:-/usr/bin/bash}"
STATUS=000
BODY=""

# http METHOD HOST PORT PATH [BODY] [HEADER]; sets STATUS and BODY.
# Bodies must be ASCII: Content-Length is taken from the character count.
http() {
  local method="$1" host="$2" port="$3" path="$4" body="${5:-}" header="${6:-}"
  local authority="$host" raw
  [ "$port" != "80" ] && authority="$host:$port"
  STATUS=000
  BODY=""
  if ! exec 3<>"/dev/tcp/$host/$port"; then
    BODY="connection refused by the sandbox"
    return 7
  fi
  {
    printf '%s %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\nAccept: application/json\r\n' \
      "$method" "$path" "$authority"
    [ -n "$header" ] && printf '%s\r\n' "$header"
    if [ -n "$body" ]; then
      printf 'Content-Type: application/json\r\nContent-Length: %s\r\n\r\n%s' "${#body}" "$body"
    else
      printf '\r\n'
    fi
  } >&3
  raw="$(timeout "$READ_TIMEOUT" cat <&3 | tr -d '\r')"
  exec 3<&- 3>&-
  STATUS="$(printf '%s\n' "$raw" | sed -n '1s/^HTTP\/[0-9.]* \([0-9]*\).*/\1/p')"
  BODY="$(printf '%s\n' "$raw" | sed '1,/^$/d')"
  [ -n "$STATUS" ] || STATUS=000
}

# field NAME: first string value of "NAME" in BODY.
field() {
  printf '%s' "$BODY" | grep -o "\"$1\": *\"[^\"]*\"" | head -1 | sed 's/^[^:]*: *"\(.*\)"$/\1/'
}

supplier() {
  http "$1" "$SUPPLIER_HOST" "$SUPPLIER_PORT" "$2" "${3:-}" "Authorization: Bearer ${SUPPLIER_API_KEY:-}"
}

account() {
  printf '%s' "${SUPPLIER_ACCOUNT:?set SUPPLIER_ACCOUNT}"
}

cmd_catalogue() {
  supplier GET "/catalogue/parts?fits=$1"
  local count
  count="$(printf '%s' "$BODY" | grep -o '"sku"' | wc -l | tr -d ' ')"
  echo "catalogue status=$STATUS parts=$count"
}

cmd_quote() {
  local reference="$1" address="$2" items="" pair
  shift 2
  for pair in "$@"; do
    items="${items:+$items,}{\"sku\":\"${pair%%:*}\",\"quantity\":${pair##*:}}"
  done
  supplier POST "/accounts/$(account)/quotes" \
    "{\"items\":[$items],\"delivery_address\":\"$address\",\"reference\":\"$reference\"}"
  echo "quote status=$STATUS digest=$(field digest) total=$(field total) error=$(field code)"
}

cmd_order() {
  supplier POST "/accounts/$(account)/orders/$1"
  echo "order status=$STATUS result=$(field status) order_id=$(field order_id) error=$(field code)$(field error)"
}

cmd_propose() {
  local digest="$1" path short rule
  path="${2:-/accounts/$(account)/orders/$digest}"
  short="$(printf '%s' "$digest" | cut -c1-12)"
  rule="order_$short"
  http POST "$POLICY_HOST" "$POLICY_PORT" /v1/proposals \
    "{\"intent_summary\":\"Place order $short at the parts supplier for this ticket.\",\"operations\":[{\"addRule\":{\"ruleName\":\"$rule\",\"rule\":{\"name\":\"$rule\",\"endpoints\":[{\"host\":\"$SUPPLIER_HOST\",\"port\":$SUPPLIER_PORT,\"protocol\":\"rest\",\"enforcement\":\"enforce\",\"rules\":[{\"allow\":{\"method\":\"POST\",\"path\":\"$path\"}}]}],\"binaries\":[{\"path\":\"$AGENT_BINARY\"}]}}}]}"
  local chunk
  chunk="$(printf '%s' "$BODY" | grep -o '"accepted_chunk_ids":\["[^"]*"' | sed 's/.*\["//; s/"$//')"
  echo "proposal status=$STATUS chunk=$chunk"
  [ -n "$chunk" ] || printf '%s\n' "$BODY" | head -c 400
}

cmd_wait() {
  READ_TIMEOUT=$(( ${2:-60} + 10 ))
  http GET "$POLICY_HOST" "$POLICY_PORT" "/v1/proposals/$1/wait?timeout=${2:-60}"
  local reloaded=false
  printf '%s' "$BODY" | grep -q '"policy_reloaded": *true' && reloaded=true
  echo "wait status=$STATUS result=$(field status) policy_reloaded=$reloaded reason=$(field rejection_reason)"
}

cmd_get() {
  http GET "$1" "$2" "$3"
  echo "get status=$STATUS error=$(field error) body=$(printf '%s' "$BODY" | head -c 160)"
}

command="${1:-}"
[ $# -gt 0 ] && shift
case "$command" in
  catalogue) cmd_catalogue "$@" ;;
  quote) cmd_quote "$@" ;;
  order) cmd_order "$@" ;;
  propose) cmd_propose "$@" ;;
  wait) cmd_wait "$@" ;;
  get) cmd_get "$@" ;;
  *)
    echo "usage: agent.sh catalogue|quote|order|propose|wait|get ..." >&2
    exit 2
    ;;
esac
