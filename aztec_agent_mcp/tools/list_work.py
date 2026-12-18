from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from pydantic import Field

from aztec_agent_mcp.context import ToolContext, caller, caller_digest
from aztec_agent_mcp.heads import DAY, Head, scan_heads
from aztec_agent_mcp.limits import LIMITS
from aztec_agent_mcp.trust import author, provenance
from aztec_agent_mcp.wake import WAKE

Days = Annotated[int, Field(ge=1, le=LIMITS["list_days_max"])]
WATCH = (
    "Each of your own open heads among the newest posts also carries `watch`, a ticket to post to `wake.url`, at most "
    "`wake.tickets_max` at a time, for a wait that answers when someone else replies in that head's thread."
)


def register(mcp: MCPServer[Any], ctx: ToolContext) -> None:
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
        if ctx.minter is None:
            return {"heads": items, "truncated": not complete}
        newest = ctx.clock() - WAKE["head_days"] * DAY
        # Only heads within WAKE's age cap, applied here, and on a page the hub's sweep reaches (`watchable`).
        cursors = {
            head.ts: str(head.message.get("latest_reply") or head.ts)
            for head in heads
            if watchable(head, label) and float(head.ts) >= newest
        }
        tickets = ctx.minter.mint(label, caller_digest(context), cursors)
        for item in items:
            if item["ts"] in tickets:
                item["watch"] = tickets[item["ts"]]
        wake = {"url": f"{ctx.config.public_origin}/mcp?wake", "tickets_max": WAKE["tickets_max"]}
        return {"heads": items, "truncated": not complete, "wake": wake}

    if ctx.minter is not None:
        list_work.__doc__ = f"{list_work.__doc__} {WATCH}"
    mcp.tool()(list_work)


def watchable(head: Head, label: str) -> bool:
    return head.work.label == label and head.open and head.page is not None and head.page < WAKE["history_pages"]
