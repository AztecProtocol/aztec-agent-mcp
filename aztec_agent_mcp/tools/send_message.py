from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context

from aztec_agent_mcp.compose import Line, Quote, line, render
from aztec_agent_mcp.context import ToolContext, caller
from aztec_agent_mcp.fields import MessageText, Ts
from aztec_agent_mcp.metadata import Message


def register(mcp: MCPServer[Any], ctx: ToolContext) -> None:
    if not ctx.config.send_message:
        return

    @mcp.tool()
    async def send_message(
        context: Context[Any, Any], text: MessageText, thread_ts: Ts | None = None
    ) -> dict[str, Any]:
        """Post plain text, or reply by passing the parent ts. Returns the Slack ts. Shown literally: no mentions,
        links or formatting."""
        label = caller(context)
        # A body of several lines is quoted, so none of its lines can pass for a post of its own.
        body: list[Line | Quote] = [line(f"[{label}] {text}")]
        if "\n" in text:
            body = [line(f"[{label}]"), Quote(text)]
        blocks, fallback = render(body)
        thread = {} if thread_ts is None else {"thread_ts": thread_ts}
        result = await ctx.slack.post(text=fallback, blocks=blocks, metadata=Message(label=label).metadata(), **thread)
        return {"ts": result["ts"], "thread_ts": thread_ts or result["ts"]}
