"""Memanto MCP Server.

Exposes Memanto's persistent semantic memory as Model Context Protocol tools
so any MCP-compatible agent (Claude Desktop, Cursor, Windsurf, Cline, etc.)
can store and retrieve long-term memory.
"""

from __future__ import annotations

import os
from importlib.metadata import PackageNotFoundError, version

# Snapshot caller-provided credentials before importing `memanto_mcp.server`,
# which transitively imports `memanto.app.config` (calling
# `load_dotenv(~/.memanto/.env, override=True)` on memanto 0.3.x). Restoring
# explicit env vars ensures MCP client `env` config beats a stale ~/.memanto/.env.
_CALLER_ENV = {
    _var: os.environ.get(_var)
    for _var in ("MEMANTO_API_KEY", "MOORCHEH_API_KEY", "MEMANTO_API_URL")
}

from memanto_mcp.config import MCPServerSettings  # noqa: E402
from memanto_mcp.server import build_server, run_server  # noqa: E402

for _var, _val in _CALLER_ENV.items():
    if _val is not None:
        os.environ[_var] = _val

__all__ = ["MCPServerSettings", "build_server", "run_server", "__version__"]

try:
    # Read the installed distribution rather than restating the version here:
    # a hardcoded literal silently reports a stale number when pyproject is
    # bumped for a release (0.1.1 shipped announcing itself as 0.1.0).
    __version__ = version("memanto-mcp")
except PackageNotFoundError:  # pragma: no cover - running from a source tree
    __version__ = "0.0.0.dev0"
