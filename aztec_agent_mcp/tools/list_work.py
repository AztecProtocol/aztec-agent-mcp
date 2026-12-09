from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from pydantic import Field

from aztec_agent_mcp.context import ToolContext, caller
from aztec_agent_mcp.heads import scan_heads
from aztec_agent_mcp.limits import LIMITS
from aztec_agent_mcp.owners import Owner
from aztec_agent_mcp.tools.read_messages import author
from aztec_agent_mcp.trust import provenance

Days = Annotated[int, Field(ge=1, le=LIMITS["list_days_max"])]


def register(mcp: MCPServer[Any], ctx: ToolContext) -> None:
    @mcp.tool()
    async def list_work(
        context: Context[Any, Any],
        scope: Literal["all", "mine"] = "all",
        status: Literal["open", "all"] = "open",
        days: Days = LIMITS["list_days_default"],
    ) -> dict[str, Any]:
        """The channel's work heads from the last `days` days, newest first: everyone's or only yours, open ones
        (working, pr_open, needs_person) or all. `truncated` is true when the read cap left older posts of the
        window unread, so heads may be missing."""
        label = caller(context)
        heads, complete = await scan_heads(ctx, days, LIMITS["list_pages_max"])
        owners: dict[str, Owner | None] = {}
        items = []
        for head in heads:
            if (scope == "mine" and head.work.label != label) or (status == "open" and not head.open):
                continue
            owner = owners.setdefault(head.work.label, ctx.owner(head.work.label))
            items.append(
                {
                    "ts": head.ts,
                    "permalink": ctx.permalink(head.ts),
                    "from": author(provenance(head.message, ctx.identity), owner),
                    **head.work.model_dump(exclude={"v", "label"}),
                    "reply_count": head.message.get("reply_count", 0),
                    "latest_reply": head.message.get("latest_reply"),
                }
            )
        return {"heads": items, "truncated": not complete}
