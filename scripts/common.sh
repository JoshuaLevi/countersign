# Shared settings for the scripts in this folder. Source it; do not run it.
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="$HOME/.local/bin:$PATH"
PY="$ROOT/.venv/bin/python"
CS="$ROOT/.venv/bin/countersign"
# countersign.json talks to Stripe's test mode, countersign.offline.json to a local stand-in. Only
# one of them can be set up at a time; setup.sh writes down which.
IN_USE="$ROOT/run/settings"
CONFIG="${COUNTERSIGN_CONFIG:-$(cat "$IN_USE" 2>/dev/null || echo "$ROOT/countersign.json")}"
case "$CONFIG" in /*) ;; *) CONFIG="$ROOT/$CONFIG" ;; esac
RUN_DIR="$ROOT/run"
LOG_DIR="$ROOT/logs"
RUNS_DIR="$ROOT/runs"
SOCKET="$RUN_DIR/interceptor.sock"
GATEWAY_TOML="${OPENSHELL_GATEWAY_TOML:-$HOME/.local/state/openshell/manual/gateway.toml}"
GATEWAY_LABEL="${OPENSHELL_GATEWAY_LABEL:-gui/$(id -u)/ai.openshell.gateway.manual}"

log() { printf '%s: %s\n' "$(basename "$0" .sh)" "$*" >&2; }

cs() { (cd "$ROOT" && "$CS" --config "$CONFIG" "$@"); }

setting() { # setting EXPRESSION: something from the settings, as Python sees them
  (cd "$ROOT" && "$PY" -c '
import sys
from pathlib import Path
from countersign.config import Settings
s = Settings.load(Path(sys.argv[1]))
print(eval(sys.argv[2]))' "$CONFIG" "$1")
}

tenants() { setting '" ".join(t.name for t in s.tenants)'; }
offline() { [ -n "$(setting 's.processor.local_url')" ]; }

# The two local model endpoints OpenClaw is configured with (see openclaw-setup).
SCRIPTED_PORT="${COUNTERSIGN_SCRIPTED_PORT:-18998}"
RELAY_PORT="${COUNTERSIGN_RELAY_PORT:-18997}"
RELAY_MAX_REQUESTS="${COUNTERSIGN_RELAY_MAX_REQUESTS:-400}"
MODEL_KEY_FILE="${COUNTERSIGN_MODEL_KEY_FILE:-$ROOT/../.env.openrouter}"
# Where the per-customer OpenClaw workspaces live (empty: the project's state folder).
WORKSPACE_ROOT="${COUNTERSIGN_WORKSPACE_ROOT:-}"
