#!/bin/sh
# Installs tg-readonly-mcp and opens the setup wizard. macOS and Linux.
set -e
SOURCE="${TG_READONLY_MCP_SOURCE:-https://github.com/belousovsn/telegram-readonly-mcp/archive/refs/heads/main.zip}"

if ! command -v uv >/dev/null 2>&1; then
    echo "Installing uv, the tool that brings Python and the dependencies..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    PATH="$HOME/.local/bin:$PATH"
fi

echo "Installing tg-readonly-mcp..."
uv tool install --force --python 3.12 "$SOURCE"
uv tool update-shell >/dev/null 2>&1 || true  # so that `tg-readonly-mcp` works in new terminal windows
"$(uv tool dir --bin)/tg-readonly-mcp" setup
