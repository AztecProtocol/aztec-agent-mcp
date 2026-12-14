from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from pydantic import Field

from aztec_agent_mcp.context import ToolContext, caller
from aztec_agent_mcp.heads import scan_heads
from aztec_agent_mcp.limits import LIMITS
from aztec_agent_mcp.trust import author, provenance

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
        (working, pr_open, needs_person) or all, closed ones (merged, done, cancelled) included. `truncated` is true
        when the read cap left older posts of the window unread, so heads may be missing."""
        label = caller(context)
        heads, complete = await scan_heads(ctx, days, LIMITS["list_pages_max"])
        heads = [
            head for head in heads if (scope == "all" or head.work.label == label) and (status == "all" or head.open)
        ]
        owners = {name: ctx.owner(name) for name in {head.work.label for head in heads}}
        items = [
            {
                "ts": head.ts,
                "permalink": ctx.permalink(head.ts),
                "from": author(provenance(head.message, ctx.identity), owners[head.work.label]),
                **head.work.model_dump(exclude={"v", "label"}),
                "reply_count": head.message.get("reply_count", 0),
                "latest_reply": head.message.get("latest_reply"),
            }
            for head in heads
        ]
        return {"heads": items, "truncated": not complete}
