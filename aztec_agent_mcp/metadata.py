"""Slack message metadata this app writes, and the only shapes it trusts when reading it back.

Slack stores `{event_type, event_payload}` with a post. Payloads are written without null fields and validated
strictly on reads: an unknown key or value means the post is not one of ours.
"""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError, model_validator

from aztec_agent_mcp.fields import Branch, Goal, Label, Number, PartOf, Reason, Title, Ts

Status = Literal["working", "pr_open", "needs_person", "merged", "done", "cancelled"]
OPEN: frozenset[str] = frozenset({"working", "pr_open", "needs_person"})
# The kinds a caller may choose; `change`, `hand` and `pointer` are written only by the server.
CallerKind = Literal["note", "notice", "answer"]
Kind = Literal["note", "notice", "answer", "change", "hand", "pointer"]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    v: Literal[1] = 1
    label: Label

    def metadata(self) -> dict[str, Any]:
        return {"event_type": EVENT_TYPES[type(self)], "event_payload": self.model_dump(exclude_none=True)}


class Work(Payload):
    title: Title
    status: Status
    goal: Goal
    reason: Reason
    part_of: PartOf | None = None
    branch: Branch | None = None
    pr: Number | None = None


class Update(Payload):
    """A reply. `work_ts` is the head the reply is about: its own thread's, or for a pointer the head that raised the
    hand. `about_ts` is the other head of a hand about a pair, and the thread a pointer lives in."""

    kind: Kind
    work_ts: Ts
    about_ts: Ts | None = None

    @model_validator(mode="after")
    def _about_only_on_hands(self) -> "Update":
        if self.kind == "pointer" and self.about_ts is None:
            raise ValueError("a pointer names the head it points from and the one it lives under")
        if self.about_ts is not None and self.kind not in ("hand", "pointer"):
            raise ValueError("only a hand or a pointer is about another head")
        if self.about_ts == self.work_ts:
            raise ValueError("a hand or a pointer is about another head than its own")
        return self


class Message(Payload):
    pass


EVENTS: dict[str, type[Payload]] = {"xcomms_work": Work, "xcomms_update": Update, "xcomms_message": Message}
EVENT_TYPES: dict[type[Payload], str] = {model: name for name, model in EVENTS.items()}


def parse(metadata: object) -> Payload | None:
    """The payload of a post's `metadata`, or None when it is absent or not exactly one of ours."""
    if not isinstance(metadata, dict) or set(metadata) - {"event_type", "event_payload"}:
        return None
    event_type = metadata.get("event_type")
    model = EVENTS.get(event_type) if isinstance(event_type, str) else None
    if model is None:
        return None
    payload = metadata.get("event_payload")
    # Pydantic reads a missing, true or 1.0 `v` as 1; this app writes only the integer.
    if not isinstance(payload, dict) or type(payload.get("v")) is not int or payload["v"] != 1:
        return None
    try:
        return model.model_validate(payload)
    except ValidationError:
        return None
