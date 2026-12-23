#!/bin/sh
# Put our two services into the local OpenShell gateway's configuration, and restart it.
#
#   gateway-ctl.sh register|unregister|restart|reload|wait-healthy [seconds]|status
#
# "reload" restarts the gateway only when it does not run with this configuration yet.
#
# The block sits between marker lines, so unregister removes exactly what
# register added. A backup of the configuration is taken before the first
# change. The gateway only starts when both services answer, and restarting it
# puts running sandboxes into phase Error: register first, create sandboxes
# afterwards.
set -eu
. "$(dirname "$0")/common.sh"

# The configuration this computer's gateway reads, and the command that restarts it.
{ read -r GATEWAY_TOML; read -r RESTART; } <<PLACE
$(cs gateway-block where)
PLACE
BACKUP="$GATEWAY_TOML.bak-countersign"
LOADED="$GATEWAY_TOML.loaded-countersign" # next to it: other checkouts here use the same gateway
mkdir -p "$RUN_DIR" "$LOG_DIR"

is_registered() { cs gateway-block check <"$GATEWAY_TOML"; }

preflight() {
  # The gateway's preflight rejects files that select the Docker driver, so
  # check our block on its own under a minimal header.
  { printf '[openshell]\nversion = 2\n\n[openshell.gateway]\n\n'; cs gateway-block only --socket "$SOCKET" </dev/null; } \
    >"$RUN_DIR/preflight.toml"
  if ! openshell-gateway config preflight --config "$RUN_DIR/preflight.toml" --config-dir "" \
    >"$LOG_DIR/preflight.log" 2>&1; then
    log "OpenShell does not accept our configuration block:"
    cat "$LOG_DIR/preflight.log" >&2
    return 1
  fi
}

replace() { # replace FILE: keeps the configuration's own permissions
  cat "$1" >"$GATEWAY_TOML"
  rm -f "$1"
}

register() {
  if [ ! -f "$GATEWAY_TOML" ]; then # the gateway runs on its defaults, and still will with this file
    mkdir -p "$(dirname "$GATEWAY_TOML")"
    printf '[openshell]\nversion = 2\n\n[openshell.gateway]\n' >"$GATEWAY_TOML"
    log "made $GATEWAY_TOML"
  fi
  [ -f "$BACKUP" ] || { cp -p "$GATEWAY_TOML" "$BACKUP"; log "backup written to $BACKUP"; }
  preflight
  cs gateway-block add --socket "$SOCKET" <"$GATEWAY_TOML" >"$RUN_DIR/gateway.toml.new"
  replace "$RUN_DIR/gateway.toml.new"
  log "registered; restart the gateway to load it"
}

unregister() {
  cs gateway-block remove <"$GATEWAY_TOML" >"$RUN_DIR/gateway.toml.new"
  replace "$RUN_DIR/gateway.toml.new"
  if [ -f "$BACKUP" ] && cmp -s "$GATEWAY_TOML" "$BACKUP"; then
    log "block removed; configuration identical to the backup"
  else
    log "block removed; WARNING: configuration differs from the backup"
  fi
}

fingerprint() { # of what the gateway reads once, when it starts: its configuration and the guard's authority
  {
    cat "$GATEWAY_TOML"
    sed -n 's/^tls_ca_cert_path *= *"\(.*\)"$/\1/p' "$GATEWAY_TOML" | while read -r ca; do cat "$ca"; done
  } | shasum
}

restart() {
  log "restarting the gateway: $RESTART"
  sh -c "$RESTART"
  fingerprint >"$LOADED"
  sleep 1 # the old process can still answer for a moment
}

reload() {
  if [ "$(fingerprint)" = "$(cat "$LOADED" 2>/dev/null)" ] && openshell sandbox list >/dev/null 2>&1 </dev/null; then
    log "the gateway already runs with this configuration"
  else
    restart
  fi
}

wait_healthy() {
  limit="${1:-90}"
  start=$(date +%s)
  while ! openshell sandbox list >/dev/null 2>&1 </dev/null; do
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
  restart) restart ;;
  reload) reload ;;
  wait-healthy) wait_healthy "${2:-90}" ;;
  status) if is_registered; then echo registered; else echo not-registered; fi ;;
  *)
    echo "usage: $0 register|unregister|restart|reload|wait-healthy|status" >&2
    exit 2
    ;;
esac
