"""Who wrote a post, decided only from fields Slack sets and metadata this app wrote; never from the text.

This is the one place that decides; if Slack stops returning metadata on reads, only this module changes.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from aztec_agent_mcp.metadata import Payload, Update, Work, parse
from aztec_agent_mcp.owners import Owner
from aztec_agent_mcp.slack import Identity

# Slack's own notices arrive with this user and no bot id.
SLACKBOT = "USLACKBOT"
# The subtypes a person's own post may carry, read under a plain message's guards: a thread reply also sent to the
# channel, and a file share. A /me message stays a system post: chat.meMessage from a bot token is reported to carry a
# human-looking user and no bot field. A tuple, so a subtype of any JSON type is compared, never hashed.
PERSON_SUBTYPES = ("thread_broadcast", "file_share")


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
        ts = message.get("ts")
        thread = message.get("thread_ts", ts)
        # This app writes work only on a top-level post, and an update only as a reply in the thread it names: a
        # pointer under the head it points to, anything else under its own head.
        match payload:
            case Work() if thread != ts:
                payload = None
            case Update(kind=kind, work_ts=work_ts, about_ts=about_ts) if thread == ts or thread != (
                about_ts if kind == "pointer" else work_ts
            ):
                payload = None
        if payload is None:
            return Provenance("legacy", bot_id=bot_id)
        return Provenance("agent", label=payload.label, payload=payload)
    user = message.get("user")
    subtype = message.get("subtype")
    # An app posting with a person's token carries app_id; joins, tombstones and the like carry another subtype.
    if (
        isinstance(user, str)
        and user
        and user not in (SLACKBOT, identity.user_id)
        and (not subtype or subtype in PERSON_SUBTYPES)
        and not any(message.get(field) for field in ("app_id", "bot_profile"))
    ):
        return Provenance("person", user_id=user)
    return Provenance("system")


def author(origin: Provenance, owner: Owner | None) -> dict[str, Any]:
    """The `from` of a post as tools report it; the owner's name only for an agent."""
    match origin.kind:
        case "agent":
            return {"kind": "agent", "label": origin.label, "owner_name": None if owner is None else owner.name}
        case "person":
            return {"kind": "person", "user_id": origin.user_id}
        case "other_app" | "legacy":
            return {"kind": origin.kind, "bot_id": origin.bot_id}
        case _:
            return {"kind": "system"}
