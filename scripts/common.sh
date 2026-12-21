# Shared settings for the scripts in this folder. Source it; do not run it.
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
export PATH="$HOME/.local/bin:$PATH"
PY="$ROOT/.venv/bin/python"
CS="$ROOT/.venv/bin/countersign"
CONFIG="$ROOT/countersign.json"
RUN_DIR="$ROOT/run"
LOG_DIR="$ROOT/logs"
SOCKET="$RUN_DIR/interceptor.sock"
GATEWAY_TOML="${OPENSHELL_GATEWAY_TOML:-$HOME/.local/state/openshell/manual/gateway.toml}"
GATEWAY_LABEL="${OPENSHELL_GATEWAY_LABEL:-gui/$(id -u)/ai.openshell.gateway.manual}"

log() { printf '%s: %s\n' "$(basename "$0" .sh)" "$*" >&2; }

cs() { (cd "$ROOT" && "$CS" --config "$CONFIG" "$@"); }

# The two local model endpoints OpenClaw is configured with (see openclaw-setup).
SCRIPTED_PORT="${COUNTERSIGN_SCRIPTED_PORT:-18998}"
RELAY_PORT="${COUNTERSIGN_RELAY_PORT:-18997}"
RELAY_MAX_REQUESTS="${COUNTERSIGN_RELAY_MAX_REQUESTS:-80}"
MODEL_KEY_FILE="${COUNTERSIGN_MODEL_KEY_FILE:-$ROOT/../.env.openrouter}"
# Where the per-customer OpenClaw workspaces live (empty: the project's state folder).
WORKSPACE_ROOT="${COUNTERSIGN_WORKSPACE_ROOT:-}"
