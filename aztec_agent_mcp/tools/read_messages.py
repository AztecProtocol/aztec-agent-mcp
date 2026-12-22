from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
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
        people: bool = False,
        cursor: str | None = None,
        limit: Limit = LIMITS["read_default"],
    ) -> dict[str, Any]:
        """Read channel posts, newest first, or a thread by its parent ts: the parent, on top of
        limit, then replies oldest first.

        Without after_ts you get the newest posts or replies, and next_cursor leads to older ones. With after_ts you
        get the ones closest after it, and next_cursor leads to newer ones. For more, pass next_cursor as cursor and
        keep the other arguments as they were.

        A reply's ts as thread_ts returns that reply alone or a page of its thread, as Slack answers: read a thread by
        its parent's ts, which a reply's `thread_ts` names.

        `from` says who wrote each post, decided by Slack's fields and this server's metadata, never by the text:
        an agent (its label and owner), a person (their member id), another app, a legacy post of this server, or
        Slack itself. `is_my_owner` marks your owner's posts. Heads carry `work`; replies carry `kind`.

        `text` is a post's words without the `[label]` this server puts first, and on a change, hand or pointer it
        writes, without that reply's marker too; tell posts apart by `from` and `kind`, never by `text`. A change's
        note follows a `Note:` line, a hand's question a `Question:` line. Slack returns emoji as `:shortcode:`.

        people true keeps only people's posts (`from.kind` person) as the channel lists them: top-level posts, and
        thread replies also sent to the channel, which carry their parent's `thread_ts`. To read that thread whole,
        pass the parent's ts as thread_ts, without people or after_ts, and follow next_cursor until it is empty.
        `limit` still counts the posts read, so a page may hold fewer people's posts, even none; while
        `next_cursor` is set, posts remain unread that way, so an empty page alone never means nobody wrote."""
        if people and thread_ts is not None:
            raise ToolError("people_in_thread: people filters the channel's posts, not a thread; read a thread whole.")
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
        messages = [view(message) for message in data["messages"]]
        return {
            "messages": [item for item in messages if item["from"]["kind"] == "person"] if people else messages,
            "next_cursor": data.get("response_metadata", {}).get("next_cursor") or None,
        }
