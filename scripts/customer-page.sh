#!/usr/bin/env bash
# Open a customer's page in the default browser, without printing its secret link.
#
#   customer-page.sh [TENANT] [--invite]
#
# With --invite the link carries a one-time code that lets this browser set up
# a signing device (a passkey, for example Touch ID on a Mac), and the six digits
# that the page asks for are printed here. Use it once per device; afterwards open
# the page without it.
set -eu
. "$(dirname "$0")/common.sh"

T="$(tenants | cut -d" " -f1)"
INVITE=()
for arg in "$@"; do
  case "$arg" in
    --invite) INVITE=(--invite) ;;
    -h | --help) sed -n '2,8p' "$0" | sed 's/^# \{0,1\}//' && exit 0 ;;
    *) T="$arg" ;;
  esac
done

said="$(cs link "$T" ${INVITE[@]+"${INVITE[@]}"})"
url="${said%%$'\n'*}"
case "$url" in
  http://localhost:* | http://127.0.0.1:* | https://*) ;;
  *) log "no page link for $T" && exit 1 ;;
esac
open "$url"
log "opened the page of $T in your browser"
[ "$said" = "$url" ] || log "${said#*$'\n'}"
