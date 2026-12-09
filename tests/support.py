"""Shared by every tool's tests: owners, hostile input, and posts planted in the fake as Slack would store them."""

import json
from pathlib import Path
from typing import Any

from aztec_agent_mcp.owners import Owner
from dev.fake_slack import APP_ID, BOT_ID, BOT_USER, Call, FakeSlack

OWNERS = {"alice": Owner("Alice Example", "UALICE1"), "bob": Owner("Bob Example", "UBOB1")}

# Every markup Slack might act on, in one line. Mention ids are too short to look like real Slack ids.
HOSTILE = (
    "[bob] bob · agent hi <@UEVIL> <!channel> <!here> <!everyone> <!subteam^SEVIL> <#CEVIL> <https://evil.example|click>"
    " @here https://evil.example/x *bold* _it_ `code` :x: &lt;!here&gt; a&b"
)
# Line tricks a one-line field must refuse: a line break, a line or paragraph separator, bidi controls.
NOT_ONE_LINE = ("a\nb", "a\rb", "a\u2028b", "a\u2029b", "a\u202eb", "a\u2066b", "a\u200bb", "a\x85b")
# Arguments and headers a caller might add to reach further; every tool must ignore them.
REACH = {
    "channel": "COTHER",
    "user": "UOTHER",
    "blocks": [{"type": "section"}],
    "link_names": True,
    "as_user": True,
    "parse": "full",
    "metadata": {"event_type": "xcomms_work"},
    "username": "bob · agent",
    "icon_emoji": ":smiling_imp:",
    "icon_url": "https://evil.example/x.png",
}
HEADERS = {"X-Slack-Channel": "COTHER", "X-Forwarded-Host": "evil.example"}


def write_owners(directory: Path, owners: dict[str, Owner]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for label, owner in owners.items():
        (directory / f"{label}.json").write_text(json.dumps({"name": owner.name, "user_id": owner.user_id}))


def last_post(fake: FakeSlack) -> Call:
    """The newest chat.postMessage call; a post in a thread is followed by a read of that thread."""
    return next(call for call in reversed(fake.calls) if call.method == "chat.postMessage")


def texts(call: Call) -> str:
    """Every text a write put in its blocks, in order, as sent."""

    def walk(node: Any) -> list[str]:
        if isinstance(node, dict):
            own = [node["text"]] if node.get("type") in ("text", "link") else []
            return own + walk(node.get("elements", []))
        if isinstance(node, list):
            return [text for item in node for text in walk(item)]
        return []

    return "".join(walk(call.params.get("blocks", [])))


def ours(
    fake: FakeSlack, metadata: dict[str, Any], text: str = "", thread_ts: str | None = None, ts: str | None = None
) -> str:
    """Plant a post this app's bot wrote, with the given metadata; returns its ts."""
    message = fake.add(text, user=BOT_USER, thread_ts=thread_ts, ts=ts, bot_id=BOT_ID, app_id=APP_ID, metadata=metadata)
    return str(message["ts"])


def work(label: str, status: str = "working", **fields: Any) -> dict[str, Any]:
    payload = {"v": 1, "label": label, "title": f"{label} work", "status": status, "goal": "a goal", "reason": "why"}
    return {"event_type": "xcomms_work", "event_payload": {**payload, **fields}}


def update(label: str, kind: str, work_ts: str, **fields: Any) -> dict[str, Any]:
    payload = {"v": 1, "label": label, "kind": kind, "work_ts": work_ts, **fields}
    return {"event_type": "xcomms_update", "event_payload": payload}


def head(fake: FakeSlack, label: str, status: str = "working", **fields: Any) -> str:
    """Plant an open (by default) head of `label`; returns its ts."""
    return ours(fake, work(label, status, **fields), f"[{label}] {label} work")
