from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context

from aztec_agent_mcp import VERSION
from aztec_agent_mcp.context import ToolContext, caller
from aztec_agent_mcp.limits import LIMITS


def register(mcp: MCPServer[Any], ctx: ToolContext) -> None:
    @mcp.tool()
    async def whoami(context: Context[Any, Any]) -> dict[str, Any]:
        """Your label, its owner (null when none is on record), the linked repository, and every limit the tools
        enforce. Calls nothing."""
        label = caller(context)
        owner = ctx.owner(label)
        return {
            "label": label,
            "owner": None if owner is None else {"name": owner.name, "user_id": owner.user_id},
            "repo": ctx.config.repo,
            "server_version": VERSION,
            "limits": dict(LIMITS),
        }
