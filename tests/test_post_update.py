"""post_update: a literal reply under an open head of this app, with links built only from validated references."""

from collections.abc import Callable
from typing import Any

import pytest

from aztec_agent_mcp.compose import QUOTED, escape
from dev.fake_slack import BOT_ID, BOT_USER, REPO, WORKSPACE, FakeSlack
from tests.conftest import CHANNEL, THREAD, Server
from tests.support import HOSTILE, REACH, head, ours, update, work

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
    }
    refs_line = f"Refs: PR #201 · post {reply} · post {THREAD}"
    assert fake.calls[-1].params == {
        "channel": CHANNEL,
        "text": "\n".join(["[alice]", *(QUOTED + part for part in escape(body).split("\n")), refs_line]),
        "thread_ts": theirs,
        "mrkdwn": False,
        "parse": "none",
        "unfurl_links": False,
        "unfurl_media": False,
        "username": "alice · agent",
        "icon_emoji": ":robot_face:",
        "blocks": [
            {
                "type": "rich_text",
                "elements": [
                    section(bold("[alice]"), text("\n")),
                    {"type": "rich_text_quote", "elements": [text(body)]},
                    section(
                        text("Refs: "),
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
    assert fake.calls[-1].params["blocks"][0]["elements"] == [
        section(
            bold("[alice]"),
            text(f" {note}"),
            text("\n"),
            text("Refs: "),
            link(f"https://github.com/{REPO}/issues/5", "issue #5"),
            text(" · "),
            link(f"https://github.com/{REPO}/actions/runs/9", "run 9"),
            text(" · "),
            link(f"https://github.com/{REPO}/commit/{SHA}", f"commit {SHA[:12]}"),
        )
    ]
    assert fake.calls[-1].params["metadata"]["event_payload"]["kind"] == "note"

    await server.call("alice", "post_update", ts=mine, text="yes, ready", kind="answer")
    assert fake.calls[-1].params["blocks"][0]["elements"] == [section(bold("[alice]"), text(" yes, ready"))]
    assert fake.calls[-1].params["metadata"]["event_payload"]["kind"] == "answer"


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
    ],
    ids=["person", "other-app", "legacy", "reply", "work-on-a-reply", "absent", "merged", "cancelled"],
)
async def test_only_an_open_head_of_this_app_takes_an_update(
    server: Server, fake: FakeSlack, target: Callable[[FakeSlack], str], error: str
) -> None:
    ts = target(fake)
    assert error in await server.error("alice", "post_update", ts=ts, text="still on it")
    assert {call.method for call in fake.calls} == {"conversations.replies"}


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
