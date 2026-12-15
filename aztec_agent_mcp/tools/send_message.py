from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context

from aztec_agent_mcp.compose import render, said
from aztec_agent_mcp.context import ToolContext, caller
from aztec_agent_mcp.fields import MessageText, Ts
from aztec_agent_mcp.metadata import Message
from aztec_agent_mcp.rules import writes
from aztec_agent_mcp.since import people_since


def register(mcp: MCPServer[Any], ctx: ToolContext) -> None:
    if not ctx.config.send_message:
        return

    @mcp.tool()
    @writes
    async def send_message(
        context: Context[Any, Any], text: MessageText, thread_ts: Ts | None = None
    ) -> dict[str, Any]:
        """Post plain text, or reply by passing the parent ts. Returns the Slack ts. Shown literally: no mentions,
        links or formatting.

        A reply also returns `people_since`: people's replies in its thread after your previous post or update there
        (any kind but a pointer), or after its parent, the one `after_ts` names, as read_messages shows them; `count`
        of them, by when each was posted, so an older reply edited since is not among them, and the newest five in
        `replies`. Read them before you go on; when `count` is above the replies shown, read the whole thread, since
        a read that starts at a timestamp misses a reply edited later. `checked: false` means they could not be read,
        never that nobody wrote: read the thread yourself."""
        label = caller(context)
        blocks, fallback = render(said(label, text))
        thread = {} if thread_ts is None else {"thread_ts": thread_ts}
        result = await ctx.slack.post(text=fallback, blocks=blocks, metadata=Message(label=label).metadata(), **thread)
        answer = {"ts": result["ts"], "thread_ts": thread_ts or result["ts"]}
        if thread_ts is not None:
            # Slack's own answer names the thread the reply joined, which a reply's ts as thread_ts does not.
            message = result.get("message")
            root = message.get("thread_ts") if isinstance(message, dict) else None
            answer["people_since"] = await people_since(ctx, label, str(root or thread_ts), str(result["ts"]))
        return answer
