"""Work heads: the top-level posts `declare_work` writes, which the other work tools read, edit and reply under."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from aztec_agent_mcp import links
from aztec_agent_mcp.compose import Emoji, EmojiName, Line, Link, Quote, Text, byline, line
from aztec_agent_mcp.context import ToolContext
from aztec_agent_mcp.metadata import OPEN, Work
from aztec_agent_mcp.slack import Identity, SlackError
from aztec_agent_mcp.trust import provenance

DAY = 86_400
STATUS: dict[str, tuple[EmojiName, str]] = {
    "working": ("arrow_forward", "Working"),
    "pr_open": ("twisted_rightwards_arrows", "PR open"),
    "needs_person": ("raised_hand", "Needs a person"),
    "merged": ("white_check_mark", "Merged"),
    "done": ("checkered_flag", "Done"),
    "cancelled": ("x", "Cancelled"),
}
NOT_A_HEAD = "not_a_head: ts is not a work head of this app in this channel."


@dataclass(frozen=True)
class Head:
    ts: str
    work: Work
    # As Slack returned it: reply_count and latest_reply come from here.
    message: Mapping[str, Any]
    # The history page, from 0, a scan read it on; None for a head loaded by its ts.
    page: int | None = None

    @property
    def open(self) -> bool:
        return self.work.status in OPEN


def as_head(message: Mapping[str, Any], identity: Identity, page: int | None = None) -> Head | None:
    payload = provenance(message, identity).payload
    return Head(str(message["ts"]), payload, message, page) if isinstance(payload, Work) else None


async def load_head(ctx: ToolContext, ts: str) -> Head:
    """The head posted at `ts`, or `not_a_head`. Slack answers a reply's ts with its thread or the reply itself;
    either way the first message is not a top-level post with that ts, so both are refused."""
    try:
        data = await ctx.slack.replies(ts, limit=1)
    except SlackError as error:
        if error.error in ("thread_not_found", "message_not_found"):
            raise ToolError(NOT_A_HEAD) from None
        raise
    messages = data.get("messages") or [{}]
    first = messages[0]
    head = as_head(first, ctx.identity) if first.get("ts") == ts else None
    if head is None:
        raise ToolError(NOT_A_HEAD)
    return head


async def scan_heads(
    ctx: ToolContext, days: int, pages: int, stop: Callable[[Head], bool] | None = None
) -> tuple[list[Head], bool]:
    """The heads posted in the last `days` days, newest first, each with its page counted from the channel's newest, as
    the wake's sweep counts them, and whether the whole window was read."""
    start = ctx.clock() - days * DAY

    def before(message: Mapping[str, Any]) -> bool:
        return float(message["ts"]) <= start

    def stop_message(message: Mapping[str, Any]) -> bool:
        if before(message) or stop is None:
            return before(message)
        head = as_head(message, ctx.identity)
        return head is not None and stop(head)

    # The window is cut here, not by `oldest`: given one, Slack pages forward from it, and the cap drops the newest.
    scan = await ctx.slack.scan("conversations.history", pages, stop_message)
    found = [(message, page) for message, page in zip(scan.messages, scan.page_of, strict=True) if not before(message)]
    heads = [head for message, page in found if (head := as_head(message, ctx.identity, page)) is not None]
    return heads, scan.complete or len(found) < len(scan.messages)


def field(name: str, value: str | Link) -> Line:
    """A head's line: a bold field label of the server's own, then the value, never styled."""
    return line(Text(name, bold=True), *((f" {value}",) if isinstance(value, str) else (" ", value)))


def render_head(work: Work, repo: str) -> list[Line | Quote]:
    emoji, name = STATUS[work.status]
    body = [
        # The one caller text ever styled: the head's own title, which the fence holds to its metadata.
        line(*byline(work.label), " ", Text(work.title, bold=True)),
        field("PR:", "none yet" if work.pr is None else Link(links.pull(repo, work.pr), f"#{work.pr}")),
        line(Text("Status:", bold=True), " ", Emoji(emoji), f" · {name}"),
        field("Goal:", work.goal),
        field("Reason:", work.reason),
    ]
    if work.part_of is not None:
        body.append(field("Part of:", work.part_of))
    return list(body)
