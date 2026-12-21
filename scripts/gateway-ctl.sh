#!/bin/sh
# Register / unregister the payer-signature interceptor in the local OpenShell
# gateway configuration and restart the gateway.
#
#   gateway-ctl.sh register|unregister|restart|wait-healthy [seconds]|status
#
# The block sits between marker lines, so unregister removes exactly what
# register added. A backup of the configuration is taken before the first
# change. Restarting the gateway puts running sandboxes into phase Error:
# register first, create sandboxes afterwards.
set -eu
. "$(dirname "$0")/common.sh"

BACKUP="$GATEWAY_TOML.bak-countersign"

is_registered() { cs gateway-block check <"$GATEWAY_TOML"; }

preflight() {
  # The gateway's preflight rejects files that select the Docker driver, so
  # check the interceptor block on its own under a minimal header.
  mkdir -p "$RUN_DIR" "$LOG_DIR"
  { printf '[openshell]\nversion = 2\n\n[openshell.gateway]\n\n'; cs gateway-block only --socket "$SOCKET" </dev/null; } \
    >"$RUN_DIR/preflight.toml"
  if ! openshell-gateway config preflight --config "$RUN_DIR/preflight.toml" --config-dir "" \
    >"$LOG_DIR/preflight.log" 2>&1; then
    log "preflight of the interceptor block FAILED:"
    cat "$LOG_DIR/preflight.log" >&2
    return 1
  fi
}

register() {
  [ -f "$BACKUP" ] || { cp -p "$GATEWAY_TOML" "$BACKUP"; log "backup written to $BACKUP"; }
  preflight
  cs gateway-block add --socket "$SOCKET" <"$GATEWAY_TOML" >"$RUN_DIR/gateway.toml.new"
  cat "$RUN_DIR/gateway.toml.new" >"$GATEWAY_TOML"
  rm -f "$RUN_DIR/gateway.toml.new"
  log "registered (block preflight ok); restart the gateway to load it"
}

unregister() {
  cs gateway-block remove <"$GATEWAY_TOML" >"$RUN_DIR/gateway.toml.new"
  cat "$RUN_DIR/gateway.toml.new" >"$GATEWAY_TOML"
  rm -f "$RUN_DIR/gateway.toml.new"
  if [ -f "$BACKUP" ] && cmp -s "$GATEWAY_TOML" "$BACKUP"; then
    log "block removed; configuration identical to the backup"
  else
    log "block removed; WARNING: configuration differs from the backup"
  fi
}

wait_healthy() {
  limit="${1:-90}"
  start=$(date +%s)
  while ! openshell sandbox list >/dev/null 2>&1; do
    if [ $(($(date +%s) - start)) -ge "$limit" ]; then
      log "gateway NOT healthy after ${limit}s"
      return 1
    fi
    sleep 1
  done
  log "gateway healthy after $(($(date +%s) - start))s"
}

case "${1:-status}" in
  register) register ;;
  unregister) unregister ;;
  restart)
    log "restarting $GATEWAY_LABEL"
    launchctl kickstart -k "$GATEWAY_LABEL"
    ;;
  wait-healthy) wait_healthy "${2:-90}" ;;
  status) if is_registered; then echo registered; else echo not-registered; fi ;;
  *)
    echo "usage: $0 register|unregister|restart|wait-healthy|status" >&2
    exit 2
    ;;
esac
