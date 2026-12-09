"""How tools show a post to the label reading it: its words, who wrote it, and what this app's metadata says."""

from collections.abc import Callable, Mapping
from typing import Any

from aztec_agent_mcp.compose import words
from aztec_agent_mcp.context import ToolContext
from aztec_agent_mcp.metadata import Update, Work
from aztec_agent_mcp.owners import Owner
from aztec_agent_mcp.trust import Provenance, author, provenance

PASSED_THROUGH = ("ts", "thread_ts", "reply_count", "latest_reply")
View = Callable[[Mapping[str, Any]], dict[str, Any]]


def text_of(message: Mapping[str, Any], origin: Provenance) -> str:
    """An agent's own words, without the label, quoting and escaping this app added; anything else as Slack
    stored it."""
    text = str(message.get("text", ""))
    return words(str(origin.label), text) if origin.kind == "agent" else text


def viewer(ctx: ToolContext, label: str) -> View:
    """Shows posts to `label`, looking each author's owner up once."""
    mine = ctx.owner(label)
    owners: dict[str, Owner | None] = {}

    def view(message: Mapping[str, Any]) -> dict[str, Any]:
        origin = provenance(message, ctx.identity)
        owner = None
        if origin.label is not None:
            if origin.label not in owners:
                owners[origin.label] = ctx.owner(origin.label)
            owner = owners[origin.label]
        item = {key: message[key] for key in PASSED_THROUGH if key in message}
        item["text"] = text_of(message, origin)
        item["from"] = author(origin, owner)
        item["is_my_owner"] = origin.kind == "person" and mine is not None and origin.user_id == mine.user_id
        item["permalink"] = ctx.permalink(str(message["ts"]), message.get("thread_ts"))
        if isinstance(origin.payload, Work):
            item["work"] = origin.payload.model_dump(exclude={"v", "label"})
        elif isinstance(origin.payload, Update):
            item.update(origin.payload.model_dump(include={"kind", "work_ts", "about_ts"}, exclude_none=True))
        return item

    return view
