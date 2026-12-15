from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from aztec_agent_mcp.compose import render
from aztec_agent_mcp.context import ToolContext, caller
from aztec_agent_mcp.fields import Branch, Goal, PartOf, Reason, Title
from aztec_agent_mcp.heads import Head, render_head, scan_heads
from aztec_agent_mcp.limits import LIMITS
from aztec_agent_mcp.metadata import Work
from aztec_agent_mcp.rules import writes


def register(mcp: MCPServer[Any], ctx: ToolContext) -> None:
    @mcp.tool()
    @writes
    async def declare_work(
        context: Context[Any, Any],
        title: Title,
        goal: Goal,
        reason: Reason,
        part_of: PartOf | None = None,
        branch: Branch | None = None,
    ) -> dict[str, Any]:
        """Post the head of a new piece of work (status working): who works on what, and why. Plain one-line text
        only. If you already have an open head for the same branch (or, without a branch, the same title) from the
        last 14 days, nothing is posted and that head comes back with already_declared true."""
        label = caller(context)

        def same(head: Head) -> bool:
            work = head.work
            return work.label == label and head.open and (work.branch == branch if branch else work.title == title)

        # Held across the check and the post, so two simultaneous calls cannot both post.
        async with ctx.locks[label]:
            days, pages = LIMITS["declare_window_days"], LIMITS["scan_pages_max"]
            heads, complete = await scan_heads(ctx, days, pages, stop=same)
            existing = next((head for head in heads if same(head)), None)
            if existing is not None:
                return answer(existing.ts, existing.work.status, already_declared=True)
            if not complete:
                raise ToolError(
                    "scan_incomplete: too many posts in the window to rule out a duplicate; nothing posted."
                )
            work = Work(
                label=label, title=title, status="working", goal=goal, reason=reason, part_of=part_of, branch=branch
            )
            blocks, text = render(render_head(work, ctx.config.repo))
            posted = await ctx.slack.post(text=text, blocks=blocks, metadata=work.metadata())
            return answer(str(posted["ts"]), work.status, already_declared=False)

    def answer(ts: str, status: str, already_declared: bool) -> dict[str, Any]:
        return {"ts": ts, "permalink": ctx.permalink(ts), "status": status, "already_declared": already_declared}
