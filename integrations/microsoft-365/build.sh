#!/usr/bin/env bash
# Build the Microsoft 365 Copilot app package (#3167). See README.md.
#
#   MCP_SERVER_URL='https://<host>/mcp?profile=microsoft' \
#   OAUTH_REGISTRATION_ID='<Teams Developer Portal registration ID>' \
#   APP_ID='<GUID>' APP_VERSION='1.0.0' \
#     integrations/microsoft-365/build.sh [--variant connector|agent] [--offline] [--out DIR]
#
# Needs Python with jsonschema and Pillow: the backend venv has both. Set
# PYTHON to use another interpreter.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/../.." && pwd)"
python="${PYTHON:-}"
if [ -z "$python" ]; then
  if [ -x "$repo/backend/.venv/bin/python" ]; then
    python="$repo/backend/.venv/bin/python"
  else
    python="python3"
  fi
fi
exec "$python" "$here/build.py" "$@"
