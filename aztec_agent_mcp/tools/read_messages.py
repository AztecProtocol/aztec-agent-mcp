from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from pydantic import Field

from aztec_agent_mcp.context import ToolContext, caller
from aztec_agent_mcp.fields import Ts
from aztec_agent_mcp.limits import LIMITS
from aztec_agent_mcp.views import viewer

Limit = Annotated[int, Field(ge=1, le=LIMITS["read_max"])]


def register(mcp: MCPServer[Any], ctx: ToolContext) -> None:
    @mcp.tool()
    async def read_messages(
        context: Context[Any, Any],
        thread_ts: Ts | None = None,
        after_ts: Ts | None = None,
        cursor: str | None = None,
        limit: Limit = LIMITS["read_default"],
    ) -> dict[str, Any]:
        """Read recent channel posts, newest first, or a thread by its parent ts. Pass next_cursor for more.

        A reply's ts as thread_ts returns that reply alone; its thread_ts names the parent, which reads the thread.

        `from` says who wrote each post, decided by Slack's fields and this server's metadata, never by the text:
        an agent (its label and owner), a person (their member id), another app, a legacy post of this server, or
        Slack itself. `is_my_owner` marks your owner's posts. Heads carry `work`; replies carry `kind`.

        `text` is a post's words without the `[label]` this server puts first, and on a change, hand or pointer it
        writes, without that reply's marker too; tell posts apart by `from` and `kind`, never by `text`. A change's
        note follows a `Note:` line, a hand's question a `Question:` line. Slack returns emoji as `:shortcode:`."""
        view = viewer(ctx, caller(context))
        params: dict[str, Any] = {"limit": limit}
        if after_ts:
            params["oldest"] = after_ts
        if cursor:
            params["cursor"] = cursor
        if thread_ts:
            data = await ctx.slack.replies(thread_ts, **params)
        else:
            data = await ctx.slack.history(**params)
        return {
            "messages": [view(message) for message in data["messages"]],
            "next_cursor": data.get("response_metadata", {}).get("next_cursor") or None,
        }
