"""What people wrote in a thread since a label last posted there, read once right after that label posts."""

import asyncio
import decimal
import logging
from typing import Any

from aztec_agent_mcp.context import ToolContext
from aztec_agent_mcp.limits import LIMITS
from aztec_agent_mcp.metadata import Update
from aztec_agent_mcp.slack import SlackError
from aztec_agent_mcp.trust import provenance
from aztec_agent_mcp.views import viewer


async def people_since(ctx: ToolContext, label: str, thread_ts: str, posted_ts: str) -> dict[str, Any]:
    """People's replies in `thread_ts` after `label`'s last post there before `posted_ts` other than a pointer, or
    after the head when it has none: how many, and the newest few as reads show them. Never raises: the post already
    stands, so a read that fails, stops short or cannot be trusted says `checked: false` and gives no count."""
    try:
        # Bounded in pages and in time: the caller is waiting on a post that is already made.
        async with asyncio.timeout(LIMITS["people_since_seconds"]):
            return await _read(ctx, label, thread_ts, posted_ts)
    except TimeoutError:
        return {"checked": False, "why": "read_timed_out: Slack did not return the thread in time."}
    except SlackError as error:
        return {"checked": False, "why": f"read_failed: {error}"}
    except Exception:  # hardening: after a post, any error would read as a failed post and invite a duplicate
        logging.getLogger(__name__).exception("people_since: reading thread %s failed after a post", thread_ts)
        return {"checked": False, "why": "read_failed: the thread could not be read."}


async def _read(ctx: ToolContext, label: str, thread_ts: str, posted_ts: str) -> dict[str, Any]:
    # Pages run from the newest replies back, each oldest first: only a whole read is sure to hold the last own post.
    scan = await ctx.slack.scan("conversations.replies", LIMITS["people_since_pages"], ts=thread_ts)
    if not scan.complete:
        return {"checked": False, "why": "thread_too_long: the thread is longer than one read reaches."}
    messages = list({str(message["ts"]): message for message in scan.messages}.values())
    # Only a thread read from its first post, holding the post just made, shows everything before that post: Slack
    # may answer a reply's ts with that reply alone, and a new post may not be readable yet.
    first = messages[0] if messages else {}
    if first.get("ts") != thread_ts or first.get("thread_ts", thread_ts) != thread_ts:
        return {
            "checked": False,
            "why": "not_a_thread: Slack did not return a thread from its first post for this reply.",
        }
    if all(str(message["ts"]) != posted_ts for message in messages):
        return {"checked": False, "why": "not_visible_yet: the thread Slack returned does not hold this post yet."}
    posted = decimal.Decimal(posted_ts)
    after = (decimal.Decimal(thread_ts), thread_ts)
    people: list[tuple[decimal.Decimal, dict[str, Any]]] = []
    for message in messages:
        ts, origin = decimal.Decimal(str(message["ts"])), provenance(message, ctx.identity)
        # A pointer is written without its writer reading that thread, so it shows nothing was seen there.
        pointer = isinstance(origin.payload, Update) and origin.payload.kind == "pointer"
        if origin.kind == "agent" and origin.label == label and not pointer and after[0] < ts < posted:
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
