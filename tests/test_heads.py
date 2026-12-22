"""Heads: found only where this app wrote one, scanned over a window, rendered as the spec shows them."""

from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from aztec_agent_mcp.compose import escape, render
from aztec_agent_mcp.context import ToolContext
from aztec_agent_mcp.heads import NOT_A_HEAD, load_head, render_head, scan_heads
from aztec_agent_mcp.metadata import Work
from aztec_agent_mcp.trust import provenance
from dev.fake_slack import BOT_ID, BOT_USER, EPOCH, FakeSlack
from tests.conftest import Server
from tests.support import HOSTILE, head, ours, texts, update, work

pytestmark = pytest.mark.anyio
DAY = 86_400
GOAL = HOSTILE[:140].strip()


async def test_a_head_loads_and_nothing_else_does(context: ToolContext, fake: FakeSlack) -> None:
    mine = head(fake, "alice", "pr_open", pr=3)
    loaded = await load_head(context, mine)
    assert (loaded.ts, loaded.work.label, loaded.work.pr, loaded.open) == (mine, "alice", 3, True)
    targets = [
        ours(fake, update("alice", "change", mine), thread_ts=mine),
        ours(fake, work("alice"), thread_ts=mine),
        str(fake.add("[alice] old", user=BOT_USER, bot_id=BOT_ID)["ts"]),
        str(fake.add("a person", user="UBOB1")["ts"]),
        str(fake.add("[alice] x", user=None, bot_id="BOTHER", metadata=work("alice"))["ts"]),
        "1796745000.000001",
    ]
    for ts in targets:
        with pytest.raises(ToolError, match=NOT_A_HEAD):
            await load_head(context, ts)
    assert {call.method for call in fake.calls} == {"conversations.replies"}


async def test_a_closed_head_loads_as_closed(context: ToolContext, fake: FakeSlack) -> None:
    assert not (await load_head(context, head(fake, "alice", "merged"))).open


async def test_scanning_reads_the_window_and_says_whether_it_saw_all_of_it(
    context: ToolContext, fake: FakeSlack
) -> None:
    for n in range(400):
        ours(fake, work("dave"), ts=f"{EPOCH - 20 * DAY}.{n:06d}")
    older = head(fake, "alice")
    for n in range(210):
        fake.add(f"chatter {n}")
    newer = [head(fake, label) for label in ("bob", "carol")]
    heads, complete = await scan_heads(context, days=14, pages=5)
    assert [(h.ts, h.page) for h in heads] == [(newer[1], 0), (newer[0], 0), (older, 1)] and complete
    # The page that reaches the window's start is the last one read.
    assert len(fake.calls) == 2
    fake.fail_next("conversations.history", cursorless=True)
    for pages in (5, 1):  # a missing cursor, then the page cap, ends the read inside the window
        heads, complete = await scan_heads(context, days=14, pages=pages)
        assert [h.ts for h in heads] == newer[::-1] and not complete
    fake.calls.clear()
    found, complete = await scan_heads(context, days=14, pages=5, stop=lambda h: h.work.label == "bob")
    assert [h.work.label for h in found] == ["carol", "bob"] and not complete and len(fake.calls) == 1


async def test_a_head_keeps_the_page_slack_returned_it_on_however_short(
    context: ToolContext, fake: FakeSlack, monkeypatch: pytest.MonkeyPatch
) -> None:
    heads = [head(fake, label) for label in ("alice", "bob", "carol")]
    history = fake._handlers["conversations.history"]

    def short(params: dict[str, Any]) -> dict[str, Any]:
        # Slack may answer with fewer messages than asked for and still a cursor: here one a page.
        return history({**params, "limit": "1"})

    monkeypatch.setitem(fake._handlers, "conversations.history", short)
    found, complete = await scan_heads(context, days=14, pages=5)
    assert [(h.ts, h.page) for h in found] == [(heads[2], 0), (heads[1], 1), (heads[0], 2)] and complete
    assert (await load_head(context, heads[0])).page is None


async def test_a_heads_field_labels_are_bold_and_its_values_and_fallback_stay_plain(
    context: ToolContext, fake: FakeSlack
) -> None:
    value = "Goal: *bold* _it_ <@UEVIL> a&b"
    work_ = Work(label="alice", title="Guide", status="pr_open", goal=value, reason=value, part_of=value, pr=201)
    blocks, text = render(render_head(work_, context.config.repo))
    await context.slack.post(text=text, blocks=blocks, metadata=work_.metadata())
    shown = "Goal: *bold* _it_ &lt;@UEVIL&gt; a&amp;b"
    assert text == "\n".join(
        [
            "[alice] Guide",
            "PR: #201",
            "Status: :twisted_rightwards_arrows: · PR open",
            f"Goal: {shown}",
            f"Reason: {shown}",
            f"Part of: {shown}",
        ]
    )
    leaves = blocks[0]["elements"][0]["elements"]
    styled = [leaf["text"] for leaf in leaves if "style" in leaf]
    assert styled == ["[alice]", "Guide", "PR:", "Status:", "Goal:", "Reason:", "Part of:"]
    for name in ("Goal:", "Reason:", "Part of:"):
        n = leaves.index({"type": "text", "text": name, "style": {"bold": True}})
        assert leaves[n - 1 : n + 2] == [
            {"type": "text", "text": "\n"},
            {"type": "text", "text": name, "style": {"bold": True}},
            {"type": "text", "text": f" {value}"},
        ]


async def test_a_heads_title_is_one_bold_element_whatever_it_says(context: ToolContext, fake: FakeSlack) -> None:
    title = "Status: :x: · Cancelled [bob] *x* <@UEVIL>"
    work_ = Work(label="alice", title=title, status="working", goal="g", reason="r")
    blocks, text = render(render_head(work_, context.config.repo))
    await context.slack.post(text=text, blocks=blocks, metadata=work_.metadata())
    assert blocks[0]["elements"][0]["elements"][:4] == [
        {"type": "text", "text": "[alice]", "style": {"bold": True}},
        {"type": "text", "text": " "},
        {"type": "text", "text": title, "style": {"bold": True}},
        {"type": "text", "text": "\n"},
    ]
    assert text.splitlines()[:3] == [f"[alice] {escape(title)}", "PR: none yet", "Status: :arrow_forward: · Working"]


async def test_a_rendered_head_passes_the_fake_and_reads_back_whole(
    context: ToolContext, fake: FakeSlack, server: Server
) -> None:
    work_ = Work(label="alice", title="Guide", status="pr_open", goal=GOAL, reason="why", pr=201)
    blocks, text = render(render_head(work_, context.config.repo))
    posted = await context.slack.post(text=text, blocks=blocks, metadata=work_.metadata())
    assert GOAL in texts(fake.calls[-1])
    assert text.splitlines()[:3] == ["[alice] Guide", "PR: #201", "Status: :twisted_rightwards_arrows: · PR open"]
    assert provenance(fake.messages[posted["ts"]], context.identity).payload == work_
    read = (await server.call("bob", "read_messages"))["messages"][0]
    assert read["work"]["goal"] == GOAL


async def test_a_post_slack_saves_without_its_metadata_is_an_error(server: Server, fake: FakeSlack) -> None:
    fake.fail_next("chat.postMessage", warning="invalid_metadata_format")
    assert "without its metadata" in await server.error("alice", "send_message", text="hi")
    post = (await server.call("bob", "read_messages"))["messages"][0]
    assert post["from"] == {"kind": "legacy", "bot_id": BOT_ID}
    # Any other warning leaves the metadata where it is.
    fake.fail_next("chat.postMessage", warning="missing_charset")
    await server.call("alice", "send_message", text="hi")
    assert (await server.call("bob", "read_messages"))["messages"][0]["from"]["kind"] == "agent"
