#!/usr/bin/env bash
#
# Install garmin-mcp-bridge and register it with Claude Desktop.
# macOS and Linux. For Windows use scripts/install.ps1.
#
#   ./scripts/install.sh
#
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CLIENT_NAME="Claude Desktop"

bold() { printf '\033[1m%s\033[0m\n' "$1"; }
ok()   { printf '  \033[32mok\033[0m    %s\n' "$1"; }
warn() { printf '  \033[33mwarn\033[0m  %s\n' "$1"; }
die()  { printf '  \033[31merror\033[0m %s\n' "$1" >&2; exit 1; }

case "$(uname -s)" in
    Darwin) CONFIG_PATH="$HOME/Library/Application Support/Claude/claude_desktop_config.json" ;;
    Linux)  CONFIG_PATH="$HOME/.config/Claude/claude_desktop_config.json" ;;
    *)      die "Unsupported OS: $(uname -s). Use scripts/install.ps1 on Windows." ;;
esac

bold "garmin-mcp-bridge installer"
echo

# --- 1. uv -------------------------------------------------------------------

bold "1/6  Checking for uv"
if ! command -v uv >/dev/null 2>&1; then
    warn "uv not found"
    read -r -p "  Install uv now via the official installer? [y/N] " reply
    if [[ "$reply" =~ ^[Yy]$ ]]; then
        curl -LsSf https://astral.sh/uv/install.sh | sh
        # The installer drops uv in one of these; pick up whichever exists.
        for candidate in "$HOME/.local/bin" "$HOME/.cargo/bin"; do
            [[ -x "$candidate/uv" ]] && export PATH="$candidate:$PATH"
        done
        command -v uv >/dev/null 2>&1 || die "uv installed but not on PATH. Open a new shell and re-run."
    else
        die "uv is required. See https://docs.astral.sh/uv/getting-started/installation/"
    fi
fi
ok "uv $(uv --version | awk '{print $2}')"

# --- 2. environment ----------------------------------------------------------

bold "2/6  Building the environment"
(cd "$REPO_DIR" && uv sync --quiet)
PYTHON_BIN="$REPO_DIR/.venv/bin/python"
[[ -x "$PYTHON_BIN" ]] || die "Expected interpreter missing at $PYTHON_BIN"
ok "$PYTHON_BIN"

# --- 3. API key --------------------------------------------------------------

bold "3/6  Intervals.icu API key"
echo "  Get it at https://intervals.icu/settings — bottom of the page, 'Developer Settings'."
API_KEY="${INTERVALS_API_KEY:-}"
if [[ -z "$API_KEY" ]]; then
    read -r -s -p "  Paste your API key: " API_KEY
    echo
fi
[[ -n "$API_KEY" ]] || die "No API key given."

# --- 4. Garmin key (optional) ------------------------------------------------

bold "4/6  Garmin Personal API key (optional)"
echo "  Adds stress, Body Battery and sleep stages. Everything else works without it."
echo "  Create one at https://connect.garmin.com/app/settings/personalApiToken"
GARMIN_KEY="${GARMIN_PERSONAL_API_KEY:-}"
if [[ -z "$GARMIN_KEY" ]]; then
    read -r -s -p "  Paste your Garmin key, or press Enter to skip: " GARMIN_KEY
    echo
fi
[[ -n "$GARMIN_KEY" ]] || ok "skipped, a key registered earlier is kept"

# --- 5. verify ---------------------------------------------------------------

bold "5/6  Verifying against the live API"
if ! INTERVALS_API_KEY="$API_KEY" GARMIN_PERSONAL_API_KEY="$GARMIN_KEY" \
    "$PYTHON_BIN" "$REPO_DIR/selftest.py"; then
    echo
    warn "Selftest reported failures."
    warn "If activities are missing, run the Garmin backfill: Intervals.icu >"
    warn "Settings > Connections > Garmin > 'Download old data'."
    read -r -p "  Register with $CLIENT_NAME anyway? [y/N] " reply
    [[ "$reply" =~ ^[Yy]$ ]] || die "Aborted."
fi

# --- 6. register -------------------------------------------------------------

bold "6/6  Registering with $CLIENT_NAME"
mkdir -p "$(dirname "$CONFIG_PATH")"
[[ -f "$CONFIG_PATH" ]] || echo '{}' > "$CONFIG_PATH"

CONFIG_PATH="$CONFIG_PATH" PYTHON_BIN="$PYTHON_BIN" API_KEY="$API_KEY" GARMIN_KEY="$GARMIN_KEY" \
"$PYTHON_BIN" - <<'PY'
import json, os, shutil, sys

path = os.environ["CONFIG_PATH"]
try:
    with open(path, encoding="utf-8") as fh:
        config = json.load(fh)
except json.JSONDecodeError as exc:
    sys.exit(f"  error {path} is not valid JSON ({exc}). Fix or remove it, then re-run.")

if not isinstance(config, dict):
    sys.exit(f"  error {path} does not contain a JSON object.")

# Merge instead of replace, so a re-run keeps settings made by hand and a
# Garmin key entered earlier. install.sh and install.ps1 share this block;
# tests/test_installers.py checks that both behave the same.
entry = config.setdefault("mcpServers", {}).setdefault("garmin", {})
keys = {"INTERVALS_API_KEY": os.environ["API_KEY"]}
if os.environ.get("GARMIN_KEY"):
    keys["GARMIN_PERSONAL_API_KEY"] = os.environ["GARMIN_KEY"]

args = ["-m", "garmin_mcp_bridge.server"]
custom_launcher = bool(entry) and entry.get("args") != args
launcher = " ".join(str(part) for part in [entry.get("command"), *(entry.get("args") or [])])
if custom_launcher and "garmin_mcp_bridge" not in launcher.replace("-", "_"):
    # Any other program can be registered under this name, and it would be
    # started with the keys. Better to stop than to guess.
    sys.exit(
        f"  error 'garmin' in {path} does not visibly start this server.\n"
        "        Nothing was changed there. If it is your own wrapper for this server, it\n"
        f"        keeps working and has to provide: {', '.join(keys)}\n"
        "        Otherwise rename that entry and run this installer again."
    )

if not custom_launcher:
    entry["command"] = os.environ["PYTHON_BIN"]
    entry["args"] = args
if custom_launcher and "INTERVALS_API_KEY" not in (entry.get("env") or {}):
    # The keys come from somewhere else, such as a .env file. Writing them here
    # in plain text would defeat its purpose.
    print("  warn  custom launch command kept, no keys written. It has to provide:")
    print(f"        {', '.join(keys)}")
else:
    entry["env"] = {**(entry.get("env") or {}), **keys}

# Encoded before the file is opened, so a failure cannot leave half a config.
data = json.dumps(config, indent=2, ensure_ascii=False).encode("utf-8")
# Both files hold keys in plain text. The copy inherits the permissions.
os.chmod(path, 0o600)
backup = path + ".bak"
shutil.copy(path, backup)
with open(path, "wb") as fh:
    fh.write(data)

print(f"  ok    servers now configured: {', '.join(config['mcpServers'])}")
print(f"  ok    backup written to {backup}")
PY

echo
bold "Done."
echo "  Quit $CLIENT_NAME completely (Cmd+Q, not just the window) and start it again."
echo "  Then ask it: \"Call check_connection.\""
echo
echo "  API keys in this file are stored in plain text:"
echo "    $CONFIG_PATH"
echo "  See the README section 'Keeping the key out of the config' for an alternative."
