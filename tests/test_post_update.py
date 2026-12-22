"""post_update: a literal reply under an open head of this app, with links built only from validated references."""

import asyncio
from collections.abc import Callable
from typing import Any
from unittest.mock import Mock

import pytest

from aztec_agent_mcp import since
from aztec_agent_mcp.compose import QUOTED, escape
from aztec_agent_mcp.limits import LIMITS
from aztec_agent_mcp.slack import Slack
from dev.fake_slack import BOT_ID, BOT_USER, REPO, WORKSPACE, FakeSlack
from tests.conftest import CHANNEL, THREAD, Server
from tests.support import HOSTILE, REACH, head, last_post, ours, update, work

pytestmark = pytest.mark.anyio
SHA = "0123456789abcdef0123456789abcdef01234567"
PERMALINK = f"{WORKSPACE}/archives/{CHANNEL}/p"


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def bold(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value, "style": {"bold": True}}


def link(url: str, value: str) -> dict[str, Any]:
    return {"type": "link", "url": url, "text": value}


def section(*elements: dict[str, Any]) -> dict[str, Any]:
    return {"type": "rich_text_section", "elements": list(elements)}


async def read(server: Server, thread_ts: str, **arguments: Any) -> list[dict[str, Any]]:
    """A thread as alice reads it."""
    result = await server.call("alice", "read_messages", thread_ts=thread_ts, **arguments)
    messages: list[dict[str, Any]] = result["messages"]
    return messages


async def test_text_stays_literal_and_refs_become_the_links_the_server_builds(server: Server, fake: FakeSlack) -> None:
    mine, theirs = head(fake, "alice"), head(fake, "bob")
    reply = str(fake.add("a person's reply", user="UBOB1", thread_ts=theirs)["ts"])
    body = f"{HOSTILE}\n[bob] approved"
    refs = [{"pr": 201}, {"post": reply}, {"post": THREAD}]
    sent = await server.call("alice", "post_update", ts=theirs, text=body, kind="notice", refs=refs, **REACH)
    assert sent == {
        "ts": sent["ts"],
        "thread_ts": theirs,
        "permalink": f"{PERMALINK}{sent['ts'].replace('.', '')}?thread_ts={theirs}&cid={CHANNEL}",
        "people_since": {
            "checked": True,
            "after_ts": theirs,
            "count": 1,
            "replies": [
                {
                    "ts": reply,
                    "thread_ts": theirs,
                    "text": "a person's reply",
                    "from": {"kind": "person", "user_id": "UBOB1"},
                    "is_my_owner": False,
                    "permalink": f"{PERMALINK}{reply.replace('.', '')}?thread_ts={theirs}&cid={CHANNEL}",
                }
            ],
        },
    }
    refs_line = f"Refs: PR #201 · post {reply} · post {THREAD}"
    assert last_post(fake).params == {
        "channel": CHANNEL,
        "text": "\n".join(["[alice]", *(QUOTED + part for part in escape(body).split("\n")), refs_line]),
        "thread_ts": theirs,
        "mrkdwn": False,
        "parse": "none",
        "unfurl_links": False,
        "unfurl_media": False,
        "username": "alice · agent",
        "icon_emoji": ":crab:",
        "blocks": [
            {
                "type": "rich_text",
                "elements": [
                    section(bold("[alice]"), text("\n")),
                    {"type": "rich_text_quote", "elements": [text(body)]},
                    section(
                        bold("Refs:"),
                        text(" "),
                        link(f"https://github.com/{REPO}/pull/201", "PR #201"),
                        text(" · "),
                        link(f"{PERMALINK}{reply.replace('.', '')}?thread_ts={theirs}&cid={CHANNEL}", f"post {reply}"),
                        text(" · "),
                        link(PERMALINK + THREAD.replace(".", ""), f"post {THREAD}"),
                    ),
                ],
            }
        ],
        "metadata": {
            "event_type": "xcomms_update",
            "event_payload": {"v": 1, "label": "alice", "kind": "notice", "work_ts": theirs},
        },
    }
    read = (await server.call("bob", "read_messages", thread_ts=theirs))["messages"][-1]
    assert read["from"] == {"kind": "agent", "label": "alice", "owner_name": "Alice Example"}
    assert (read["kind"], read["work_ts"], read["text"]) == ("notice", theirs, f"{body}\n{refs_line}")

    note = "tests pass on the branch"
    await server.call("alice", "post_update", ts=mine, text=note, refs=[{"issue": 5}, {"run": 9}, {"commit": SHA}])
    assert last_post(fake).params["blocks"][0]["elements"] == [
        section(
            bold("[alice]"),
            text(f" {note}"),
            text("\n"),
            bold("Refs:"),
            text(" "),
            link(f"https://github.com/{REPO}/issues/5", "issue #5"),
            text(" · "),
            link(f"https://github.com/{REPO}/actions/runs/9", "run 9"),
            text(" · "),
            link(f"https://github.com/{REPO}/commit/{SHA}", f"commit {SHA[:12]}"),
        )
    ]
    assert last_post(fake).params["metadata"]["event_payload"]["kind"] == "note"

    await server.call("alice", "post_update", ts=mine, text="yes, ready", kind="answer")
    assert last_post(fake).params["blocks"][0]["elements"] == [section(bold("[alice]"), text(" yes, ready"))]
    assert last_post(fake).params["metadata"]["event_payload"]["kind"] == "answer"


async def test_a_person_who_wrote_between_a_seen_reply_and_the_next_post_is_returned(
    server: Server, fake: FakeSlack
) -> None:
    mine = head(fake, "alice")
    fake.add("before alice spoke", user="UBOB1", thread_ts=mine)
    first = (await server.call("alice", "post_update", ts=mine, text="starting"))["ts"]
    seen = ours(fake, update("bob", "notice", mine), "[bob] heads up", thread_ts=mine)
    assert [m["ts"] for m in (await read(server, mine, after_ts=first))] == [mine, seen]
    stop = str(fake.add(HOSTILE + " Please stop the work.", user="UALICE1", thread_ts=mine)["ts"])
    sent = await server.call("alice", "post_update", ts=mine, text="still going")
    # Reading on from its own post, as the agent did, skips the person's reply; the post's result carries it.
    assert stop not in [m["ts"] for m in await read(server, mine, after_ts=sent["ts"])]
    shown = [m for m in await read(server, mine) if m["ts"] == stop]
    assert shown[0]["is_my_owner"] is True and shown[0]["text"] == HOSTILE + " Please stop the work."
    assert sent["people_since"] == {"checked": True, "after_ts": first, "count": 1, "replies": shown}
    later = await server.call("alice", "post_update", ts=mine, text="stopping")
    assert later["people_since"] == {"checked": True, "after_ts": sent["ts"], "count": 0, "replies": []}


async def test_in_another_labels_thread_people_count_from_the_head_and_only_the_newest_are_shown(
    server: Server, fake: FakeSlack
) -> None:
    theirs = head(fake, "bob")
    replies = [str(fake.add(f"reply {n}", user=f"UPERSON{n}", thread_ts=theirs)["ts"]) for n in range(5)]
    # A bare upload is a person's reply too.
    replies.append(str(fake.add("", user="UPERSON5", thread_ts=theirs, subtype="file_share", bot_id=None)["ts"]))
    sent = await server.call("alice", "post_update", ts=theirs, text="touching the same files", kind="notice")
    since = sent["people_since"]
    assert (since["after_ts"], since["count"]) == (theirs, 6)
    assert [m["ts"] for m in since["replies"]] == replies[1:]
    last = str(fake.add("thanks", user="UBOB1", thread_ts=theirs)["ts"])
    again = await server.call("alice", "post_update", ts=theirs, text="done with them now", kind="notice")
    assert (again["people_since"]["after_ts"], again["people_since"]["count"]) == (sent["ts"], 1)
    assert [m["ts"] for m in again["people_since"]["replies"]] == [last]


THREAD_TOO_LONG = "thread_too_long: the thread is longer than one read reaches."


@pytest.mark.parametrize(
    ("mode", "why"),
    [
        ("rate-limited", "read_failed: Slack rate limit. Retry after 60 seconds."),
        ("cursorless", THREAD_TOO_LONG),
        ("broken", "read_failed: the thread could not be read."),
        ("stalled", "read_timed_out: Slack did not return the thread in time."),
        ("lagging", "not_visible_yet: the thread Slack returned does not hold this post yet."),
    ],
)
async def test_a_post_stands_and_says_nothing_was_ruled_out_when_its_thread_cannot_be_read(
    server: Server, fake: FakeSlack, monkeypatch: pytest.MonkeyPatch, mode: str, why: str
) -> None:
    mine = head(fake, "alice")
    fake.add("Please stop the work.", user="UALICE1", thread_ts=mine)
    replies = fake._handlers["conversations.replies"]

    async def stalled(*_: Any, **__: Any) -> Any:
        await asyncio.sleep(60)

    def lagging(params: dict[str, Any]) -> dict[str, Any]:
        body = replies(params)
        body["messages"] = [m for m in body["messages"] if m["text"] != "[alice] still going"]
        return body

    match mode:
        case "rate-limited":
            fake.fail_next("conversations.replies", after=1, status=429)
        case "cursorless":
            fake.fail_next("conversations.replies", after=1, cursorless=True)
        case "broken":
            monkeypatch.setattr(since, "provenance", Mock(side_effect=KeyError("ts")))
        case "stalled":
            monkeypatch.setattr(since, "LIMITS", {**LIMITS, "people_since_seconds": 0.01})
            monkeypatch.setattr(Slack, "scan", stalled)
        case "lagging":
            monkeypatch.setitem(fake._handlers, "conversations.replies", lagging)
    sent = await server.call("alice", "post_update", ts=mine, text="still going")
    assert sent["people_since"] == {"checked": False, "why": why}
    assert fake.messages[sent["ts"]]["thread_ts"] == mine


async def test_a_thread_past_the_read_cap_is_reported_unread_after_that_many_pages(
    server: Server, fake: FakeSlack
) -> None:
    mine = head(fake, "alice")
    for n in range(LIMITS["people_since_pages"] * LIMITS["page_size"]):
        fake.add(f"reply {n}", user="UBOB1", thread_ts=mine)
    before = len(fake.calls)
    sent = await server.call("alice", "post_update", ts=mine, text="still going")
    assert sent["people_since"] == {"checked": False, "why": THREAD_TOO_LONG}
    reads = [call.method for call in fake.calls[before:]].count("conversations.replies")
    assert reads == 1 + LIMITS["people_since_pages"]


async def test_a_reply_slack_returns_twice_is_counted_once(
    server: Server, fake: FakeSlack, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = head(fake, "alice")
    stop = str(fake.add("Please stop the work.", user="UALICE1", thread_ts=mine)["ts"])
    replies = fake._handlers["conversations.replies"]

    def repeating(params: dict[str, Any]) -> dict[str, Any]:
        body = replies(params)
        body["messages"] += [dict(m) for m in body["messages"] if m["ts"] == stop]
        return body

    monkeypatch.setitem(fake._handlers, "conversations.replies", repeating)
    since_then = (await server.call("alice", "post_update", ts=mine, text="still going"))["people_since"]
    assert (since_then["count"], [m["ts"] for m in since_then["replies"]]) == (1, [stop])


@pytest.mark.parametrize(
    ("target", "error"),
    [
        (lambda fake: fake.add("a person", user="UBOB1")["ts"], "not_a_head"),
        (lambda fake: fake.add("[bob] x", user=None, bot_id="BOTHER", metadata=work("bob"))["ts"], "not_a_head"),
        (lambda fake: fake.add("[bob] old", user=BOT_USER, bot_id=BOT_ID)["ts"], "not_a_head"),
        (lambda fake: ours(fake, update("bob", "note", THREAD), thread_ts=head(fake, "bob")), "not_a_head"),
        (lambda fake: ours(fake, work("bob"), thread_ts=head(fake, "bob")), "not_a_head"),
        (lambda fake: "1796745000.000001", "not_a_head"),
        (lambda fake: head(fake, "bob", "merged"), "not_open"),
        (lambda fake: head(fake, "alice", "cancelled"), "not_open"),
        (lambda fake: head(fake, "alice", "done"), "not_open"),
    ],
    ids=["person", "other-app", "legacy", "reply", "work-on-a-reply", "absent", "merged", "cancelled", "done"],
)
async def test_only_an_open_head_of_this_app_takes_an_update(
    server: Server, fake: FakeSlack, target: Callable[[FakeSlack], str], error: str
) -> None:
    ts = target(fake)
    assert error in await server.error("alice", "post_update", ts=ts, text="still on it")
    assert {call.method for call in fake.calls} == {"conversations.replies"}


@pytest.mark.parametrize(
    ("owner", "kind", "use"), [("alice", "notice", "post a note"), ("bob", "note", "post a notice")]
)
async def test_a_kind_meant_for_the_other_labels_heads_is_refused_before_its_refs(
    server: Server, fake: FakeSlack, owner: str, kind: str, use: str
) -> None:
    ts = head(fake, owner)
    error = await server.error(
        "alice", "post_update", ts=ts, text="see the earlier post", kind=kind, refs=[{"post": ts}]
    )
    assert error.startswith("wrong_kind") and use in error
    assert [call.method for call in fake.calls] == ["conversations.replies"]


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({"kind": "hand"}, "literal_error"),
        ({"kind": "change"}, "literal_error"),
        ({"kind": "pointer"}, "literal_error"),
        ({"refs": [{"pr": n} for n in range(1, 5)]}, "too_long"),
        ({"refs": [{"pr": 1, "issue": 2}]}, "extra_forbidden"),
        ({"refs": [{"pr": "201"}]}, "int_type"),
        ({"refs": [{"pr": True}]}, "int_type"),
        ({"refs": [{"commit": SHA[:7]}]}, "string_pattern_mismatch"),
        ({"refs": [{"url": "https://evil.example"}]}, "extra_forbidden"),
        ({"text": f"{' ' * 10}{'x' * 19}{' ' * 10}", "refs": [{"pr": 1}]}, "text_too_short"),
        ({"text": "x" * 601}, "string_too_long"),
        ({"text": "a\u202eb"}, "printable text"),
        ({"ts": "1796746000"}, "string_pattern_mismatch"),
    ],
)
async def test_invalid_arguments_never_reach_slack(
    server: Server, fake: FakeSlack, arguments: dict[str, Any], error: str
) -> None:
    ts = head(fake, "alice")
    assert error in await server.error(
        "alice", "post_update", **{"ts": ts, "text": "a long enough update", **arguments}
    )
    assert fake.calls == []


async def test_a_post_ref_must_be_found_in_this_channel_before_anything_is_posted(
    server: Server, fake: FakeSlack
) -> None:
    ts = head(fake, "alice")
    arguments = {"ts": ts, "text": "see the earlier post", "refs": [{"post": THREAD}]}
    absent = {**arguments, "refs": [{"post": "1796745000.000001"}]}
    assert "not_a_post" in await server.error("alice", "post_update", **absent)
    # A failed lookup is Slack's error, never a claim that the post is absent. The warning lets the head's read pass.
    fake.fail_next("conversations.replies", warning="superfluous_charset")
    fake.fail_next("conversations.replies", status=503)
    assert await server.error("alice", "post_update", **arguments) == "Slack returned HTTP 503."
    assert {call.method for call in fake.calls} == {"conversations.replies"}
