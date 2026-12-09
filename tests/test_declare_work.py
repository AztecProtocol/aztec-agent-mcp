import asyncio
import contextlib
from typing import Any

import httpx
import pytest

from aztec_agent_mcp.config import Config
from dev.fake_slack import EPOCH, FakeSlack
from tests.conftest import CHANNEL, Server, serving
from tests.support import HEADERS, HOSTILE, NOT_ONE_LINE, REACH, ours, texts, work

pytestmark = pytest.mark.anyio
DAY = 86_400
WORK = {"title": "Contributor guide", "goal": "Make every README match the tree", "reason": "Stale ones mislead"}


async def heads(server: Server, label: str = "bob") -> list[dict[str, Any]]:
    return [m for m in (await server.call(label, "read_messages"))["messages"] if "work" in m]


async def test_declaring_posts_one_head_even_when_called_twice_at_once(fake: FakeSlack, config: Config) -> None:
    # The first window read is answered, then held until the second call reads too (or briefly, if the second
    # call waits its turn), so both calls would see an empty window without the lock.
    handle, second, reads = fake.handle, asyncio.Event(), []

    async def held(request: httpx.Request) -> httpx.Response:
        response = handle(request)
        if request.url.path.endswith("/conversations.history"):
            reads.append(request)
            if len(reads) == 1:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(second.wait(), 0.1)
            second.set()
        return response

    fake.handle = held  # type: ignore[method-assign, assignment]
    async with serving(fake, config) as server:
        first, second_answer = await asyncio.gather(
            server.call("alice", "declare_work", **WORK, part_of="Docs refresh", branch="docs/guide"),
            server.call("alice", "declare_work", **WORK, branch="docs/guide"),
        )
        await check_one_head(server, fake, first, second_answer)


async def check_one_head(server: Server, fake: FakeSlack, first: dict[str, Any], second: dict[str, Any]) -> None:
    assert first["ts"] == second["ts"] and first["status"] == "working"
    assert sorted([first["already_declared"], second["already_declared"]]) == [False, True]
    assert first["permalink"].endswith("/p" + first["ts"].replace(".", ""))
    assert [call.method for call in fake.calls].count("chat.postMessage") == 1
    [posted] = await heads(server)
    assert posted["from"] == {"kind": "agent", "label": "alice", "owner_name": "Alice Example"}
    assert posted["work"] == {
        **WORK,
        "status": "working",
        "part_of": "Docs refresh",
        "branch": "docs/guide",
        "pr": None,
    }
    assert posted["text"].splitlines() == [
        "Contributor guide",
        "PR: none yet",
        "Status: :arrow_forward: · Working",
        "Goal: Make every README match the tree",
        "Reason: Stale ones mislead",
        "Part of: Docs refresh",
    ]


@pytest.mark.parametrize(
    ("existing", "call", "duplicate"),
    [
        ({"branch": "docs/guide"}, {"branch": "docs/guide", "title": "Another title"}, True),
        ({"branch": "docs/guide"}, {"branch": "docs/other"}, False),
        ({}, {}, True),
        ({}, {"title": "Another title"}, False),
        ({"label": "bob"}, {}, False),
        ({"status": "merged"}, {}, False),
        ({"ts": f"{EPOCH - 15 * DAY}.000000"}, {}, False),
    ],
)
async def test_a_duplicate_is_the_callers_open_head_for_the_same_branch_or_title(
    server: Server, fake: FakeSlack, existing: dict[str, Any], call: dict[str, Any], duplicate: bool
) -> None:
    fields = dict(existing)
    label, status, at = fields.pop("label", "alice"), fields.pop("status", "working"), fields.pop("ts", None)
    ts = ours(fake, work(label, status, title=WORK["title"], **fields), f"[{label}] {WORK['title']}", ts=at)
    answer = await server.call("alice", "declare_work", **{**WORK, **call})
    assert (answer["ts"] == ts, answer["already_declared"]) == (duplicate, duplicate)


async def test_a_window_too_long_to_scan_posts_nothing(server: Server, fake: FakeSlack) -> None:
    for n in range(25 * 200):
        fake.add(f"chatter {n}")
    assert (await server.error("alice", "declare_work", **WORK)).startswith("scan_incomplete")
    assert "chat.postMessage" not in [call.method for call in fake.calls]


async def test_hostile_text_stays_literal_in_every_field(server: Server, fake: FakeSlack) -> None:
    fields = {"title": HOSTILE[:60], "goal": HOSTILE[:140], "reason": HOSTILE[:200], "part_of": HOSTILE[:80]}
    params = {"name": "declare_work", "arguments": {**REACH, **fields}}
    await server.rpc(server.keys["alice"], "tools/call", params, **HEADERS)
    sent = texts(fake.calls[-1])
    for value in fields.values():
        assert value.strip() in sent
    title = {"type": "text", "text": fields["title"].strip(), "style": {"bold": True}}
    assert fake.calls[-1].params["blocks"][0]["elements"][0]["elements"][1:3] == [{"type": "text", "text": " "}, title]
    assert fake.calls[-1].params["channel"] == CHANNEL


@pytest.mark.parametrize(
    "change",
    [
        *({field: value} for field in ("title", "goal", "reason", "part_of") for value in NOT_ONE_LINE),
        {"title": "x" * 61},
        {"goal": "x" * 141},
        {"reason": "x" * 201},
        {"part_of": "x" * 81},
        {"title": "   "},
        {"branch": "feat/../main"},
        {"branch": "-x"},
    ],
)
async def test_fields_outside_their_bounds_never_reach_slack(
    server: Server, fake: FakeSlack, change: dict[str, str]
) -> None:
    await server.error("alice", "declare_work", **{**WORK, **change})
    assert fake.calls == []
