#!/bin/sh
# Start command for the Render live demo (see render.yaml in dotmarket-server).
# Free Render services can't use the private network, so the MCP server is
# reached through its public URL, built from the host name Render passes in MCP_HOST_NAME.
if [ -n "$MCP_HOST_NAME" ]; then
  export MCP_SERVER_URL="https://${MCP_HOST_NAME}.onrender.com/mcp"
fi
exec uvicorn src.api:app --host 0.0.0.0 --port "${PORT:-8100}"
