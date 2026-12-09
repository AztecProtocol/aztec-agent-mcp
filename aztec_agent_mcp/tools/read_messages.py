from collections.abc import Mapping
from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from pydantic import Field

from aztec_agent_mcp.context import ToolContext, caller
from aztec_agent_mcp.fields import Ts
from aztec_agent_mcp.limits import LIMITS
from aztec_agent_mcp.metadata import Update, Work
from aztec_agent_mcp.owners import Owner
from aztec_agent_mcp.trust import Provenance, provenance

Limit = Annotated[int, Field(ge=1, le=LIMITS["read_max"])]
PASSED_THROUGH = ("ts", "thread_ts", "reply_count", "latest_reply")


def author(origin: Provenance, owner: Owner | None) -> dict[str, Any]:
    match origin.kind:
        case "agent":
            return {"kind": "agent", "label": origin.label, "owner_name": None if owner is None else owner.name}
        case "person":
            return {"kind": "person", "user_id": origin.user_id}
        case "other_app" | "legacy":
            return {"kind": origin.kind, "bot_id": origin.bot_id}
        case _:
            return {"kind": "system"}


def text_of(message: Mapping[str, Any], origin: Provenance) -> str:
    """An agent's own words: this app wrote the `[label]` prefix and the escaping, so both come off. Anything else
    is returned as Slack stored it."""
    text = str(message.get("text", ""))
    if origin.kind != "agent":
        return text
    prefix = f"[{origin.label}]"
    if text.startswith(prefix) and text[len(prefix) : len(prefix) + 1] in (" ", "\n"):
        text = text[len(prefix) + 1 :]
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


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

        `from` says who wrote each post, decided by Slack's fields and this server's metadata, never by the text:
        an agent (its label and owner), a person (their member id), another app, a legacy post of this server, or
        Slack itself. `is_my_owner` marks your owner's posts. Heads carry `work`; replies carry `kind`."""
        mine = ctx.owner(caller(context))
        params: dict[str, Any] = {"limit": limit}
        if after_ts:
            params["oldest"] = after_ts
        if cursor:
            params["cursor"] = cursor
        if thread_ts:
            data = await ctx.slack.replies(thread_ts, **params)
        else:
            data = await ctx.slack.history(**params)
        owners: dict[str, Owner | None] = {}

        def view(message: Mapping[str, Any]) -> dict[str, Any]:
            origin = provenance(message, ctx.identity)
            owner = None
            if origin.label is not None:
                owner = owners.setdefault(origin.label, ctx.owner(origin.label))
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

        return {
            "messages": [view(message) for message in data["messages"]],
            "next_cursor": data.get("response_metadata", {}).get("next_cursor") or None,
        }
