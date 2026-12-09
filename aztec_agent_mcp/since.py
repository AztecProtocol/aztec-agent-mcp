"""What people wrote in a thread since a label last posted there, read once right after that label posts."""

import decimal
import logging
from typing import Any

from aztec_agent_mcp.context import ToolContext
from aztec_agent_mcp.limits import LIMITS
from aztec_agent_mcp.slack import SlackError
from aztec_agent_mcp.trust import provenance
from aztec_agent_mcp.views import viewer


async def people_since(ctx: ToolContext, label: str, thread_ts: str, posted_ts: str) -> dict[str, Any]:
    """People's replies in `thread_ts` after `label`'s last post there before `posted_ts`, or after the head when it
    has none: how many, and the newest few as reads show them. Never raises: the post already stands, so a read that
    fails or stops short says `checked: false` and gives no count."""
    try:
        return await _read(ctx, label, thread_ts, posted_ts)
    except SlackError as error:
        return {"checked": False, "why": f"read_failed: {error}"}
    except Exception:  # hardening: after a post, any error would read as a failed post and invite a duplicate
        logging.getLogger(__name__).exception("people_since: reading thread %s failed after a post", thread_ts)
        return {"checked": False, "why": "read_failed: the thread could not be read."}


async def _read(ctx: ToolContext, label: str, thread_ts: str, posted_ts: str) -> dict[str, Any]:
    # Replies come oldest first and no read starts at the newest, so the last own post takes the whole thread.
    scan = await ctx.slack.scan("conversations.replies", LIMITS["scan_pages_max"], ts=thread_ts)
    if not scan.complete:
        return {"checked": False, "why": "thread_too_long: the thread is longer than one read reaches."}
    posted = decimal.Decimal(posted_ts)
    after = (decimal.Decimal(thread_ts), thread_ts)
    people: list[tuple[decimal.Decimal, dict[str, Any]]] = []
    for message in scan.messages:
        ts, origin = decimal.Decimal(str(message["ts"])), provenance(message, ctx.identity)
        if origin.kind == "agent" and origin.label == label and after[0] < ts < posted:
            after = (ts, str(message["ts"]))
        elif origin.kind == "person":
            people.append((ts, message))
    since = [message for ts, message in sorted(people, key=lambda pair: pair[0]) if ts > after[0]]
    view = viewer(ctx, label)
    return {
        "checked": True,
        "after_ts": after[1],
        "count": len(since),
        "replies": [view(message) for message in since[-LIMITS["people_since_max"] :]],
    }
