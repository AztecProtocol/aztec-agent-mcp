"""Who wrote a post, decided only from fields Slack sets and metadata this app wrote; never from the text.

This is the one place that decides; if Slack stops returning metadata on reads, only this module changes.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from aztec_agent_mcp.metadata import Payload, Work, parse
from aztec_agent_mcp.slack import Identity

# Slack's own notices arrive with this user and no bot id.
SLACKBOT = "USLACKBOT"


@dataclass(frozen=True)
class Provenance:
    kind: Literal["agent", "person", "system", "other_app", "legacy"]
    label: str | None = None
    user_id: str | None = None
    bot_id: str | None = None
    payload: Payload | None = None


def provenance(message: Mapping[str, Any], identity: Identity) -> Provenance:
    bot_id = message.get("bot_id")
    if bot_id is not None:
        if bot_id != identity.bot_id:
            return Provenance("other_app", bot_id=str(bot_id))
        payload = parse(message.get("metadata"))
        # A head is a top-level post; work metadata on a reply was never written by this app.
        if isinstance(payload, Work) and message.get("thread_ts", message.get("ts")) != message.get("ts"):
            payload = None
        if payload is None:
            return Provenance("legacy", bot_id=bot_id)
        return Provenance("agent", label=payload.label, payload=payload)
    user = message.get("user")
    # An app posting with a person's token carries app_id; joins, tombstones and the like carry a subtype.
    if (
        isinstance(user, str)
        and user not in (SLACKBOT, identity.user_id)
        and not any(message.get(field) for field in ("app_id", "subtype", "bot_profile"))
    ):
        return Provenance("person", user_id=user)
    return Provenance("system")
