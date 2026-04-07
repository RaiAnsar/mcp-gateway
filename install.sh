#!/bin/bash
set -e

DIR="$(cd "$(dirname "$0")" && pwd)"
echo "Installing MCP Gateway..."

# Create venv and install deps
python3 -m venv "$DIR/.venv"
"$DIR/.venv/bin/pip" install -q -r "$DIR/requirements.txt"

# Create config from example if it doesn't exist
if [ ! -f "$DIR/config.json" ]; then
  cp "$DIR/config.example.json" "$DIR/config.json"
  echo "Created config.json from example. Edit it to add your MCP servers."
fi

echo ""
echo "Done! Now:"
echo "  1. Edit config.json to add your MCP servers"
echo "  2. Add to Claude Code:"
echo ""
echo "     claude mcp add gateway -- $DIR/run.sh"
echo ""
