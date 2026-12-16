#!/bin/sh
# Builds Firefox Claude and registers it with Firefox (native messaging host) and Claude Code
# (user-scope MCP server). Safe to re-run; it overwrites only its own two registrations.
set -eu

REPO="$(cd "$(dirname "$0")" && pwd)"
NODE="$(command -v node)"
HOST_NAME="firefox_claude"
EXT_ID="firefox-claude@local"
NM_DIR="$HOME/.mozilla/native-messaging-hosts"
LAUNCHER="$REPO/mcp-server/bin/firefox-claude-host"

echo "Building..."
(cd "$REPO/mcp-server" && npm ci --ignore-scripts --silent && npx tsc -p .)
(cd "$REPO/firefox-extension" && npm ci --ignore-scripts --silent && node node_modules/esbuild/install.js && npm run --silent build)

# Firefox starts the host with a minimal environment, so the launcher pins node's absolute path.
mkdir -p "$REPO/mcp-server/bin"
cat > "$LAUNCHER" <<SH
#!/bin/sh
exec "$NODE" "$REPO/mcp-server/dist/native-host.js"
SH
chmod 755 "$LAUNCHER"

mkdir -p "$NM_DIR"
cat > "$NM_DIR/$HOST_NAME.json" <<JSON
{
  "name": "$HOST_NAME",
  "description": "Firefox Claude bridge",
  "path": "$LAUNCHER",
  "type": "stdio",
  "allowed_extensions": ["$EXT_ID"]
}
JSON
echo "Native messaging host registered: $NM_DIR/$HOST_NAME.json"

if [ "${SKIP_CLAUDE:-}" = 1 ]; then
  echo "Skipping Claude Code registration (SKIP_CLAUDE=1)."
elif command -v claude >/dev/null 2>&1; then
  claude mcp remove --scope user firefox-claude >/dev/null 2>&1 || true  # only our own entry
  claude mcp add --scope user firefox-claude -- "$NODE" "$REPO/mcp-server/dist/server.js"
  echo "Claude Code MCP server "firefox-claude" registered (user scope). Restart Claude Code sessions to pick it up."
else
  echo "claude CLI not found; register manually: claude mcp add --scope user firefox-claude -- $NODE $REPO/mcp-server/dist/server.js"
fi

echo
echo "Load the extension: about:debugging#/runtime/this-firefox -> Load Temporary Add-on -> $REPO/firefox-extension/manifest.json"
