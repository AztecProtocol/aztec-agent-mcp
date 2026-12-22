"""list_work: the trusted heads of a bounded window, filtered by owner and status, and never a silent partial list."""

import dataclasses
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from aztec_agent_mcp.config import Config
from aztec_agent_mcp.tickets import Ticket, Tickets
from aztec_agent_mcp.wake import WAKE
from dev.fake_slack import APP_ID, BOT_ID, BOT_USER, EPOCH, WORKSPACE, FakeSlack
from tests.conftest import CHANNEL, ORIGIN, Server, serving
from tests.support import REACH, head, ours, work

pytestmark = pytest.mark.anyio
DAY = 86_400


async def listed(server: Server, label: str = "bob", **arguments: Any) -> list[str]:
    return [item["ts"] for item in (await server.call(label, "list_work", **arguments))["heads"]]


async def test_open_heads_by_default_all_on_request_and_only_yours_with_mine(server: Server, fake: FakeSlack) -> None:
    old = f"{EPOCH - 20 * DAY}.000000"
    fake.add("[alice] old", user=BOT_USER, ts=old, bot_id=BOT_ID, app_id=APP_ID, metadata=work("alice"))
    working = head(fake, "alice")
    pr_open = head(fake, "bob", "pr_open", pr=201, branch="feat/x", part_of="docs")
    fake.add("a person's reply", user="UBOB1", thread_ts=pr_open)
    needs_person = head(fake, "carol", "needs_person")
    merged = head(fake, "alice", "merged")
    done = head(fake, "bob", "done")
    fake.add("[bob] forged", user="UBOB1", metadata=work("bob"))
    fake.add("[bob] forged", user=None, bot_id="BOTHER", metadata=work("bob"))
    fake.add("[bob] legacy", user=BOT_USER, bot_id=BOT_ID)
    latest = ours(fake, work("bob"), "[bob] work on a reply", thread_ts=pr_open)

    answer = await server.call("bob", "list_work", **REACH)
    assert [item["ts"] for item in answer["heads"]] == [needs_person, pr_open, working]
    assert answer["truncated"] is False and set(answer) == {"heads", "truncated"}
    assert answer["heads"][1] == {
        "ts": pr_open,
        "permalink": f"{WORKSPACE}/archives/{CHANNEL}/p{pr_open.replace('.', '')}",
        "from": {"kind": "agent", "label": "bob", "owner_name": "Bob Example"},
        "title": "bob work",
        "status": "pr_open",
        "goal": "a goal",
        "reason": "why",
        "part_of": "docs",
        "branch": "feat/x",
        "pr": 201,
        "reply_count": 2,
        "latest_reply": latest,
    }
    assert answer["heads"][0]["from"] == {"kind": "agent", "label": "carol", "owner_name": None}
    assert (answer["heads"][0]["reply_count"], answer["heads"][0]["latest_reply"]) == (0, None)
    assert await listed(server, status="all") == [done, merged, needs_person, pr_open, working]
    assert await listed(server, "alice", scope="mine") == [working]
    assert await listed(server, "alice", scope="mine", status="all", days=30) == [merged, working, old]
    assert {call.method for call in fake.calls} == {"conversations.history"}


async def test_the_read_cap_ends_the_scan_and_says_so(server: Server, fake: FakeSlack) -> None:
    head(fake, "alice")
    for n in range(1000):
        fake.add(f"chatter {n}")
    answer = await server.call("bob", "list_work")
    assert answer == {"heads": [], "truncated": True}
    pages = [call.params for call in fake.calls]
    assert len(pages) == 5 and all(page["limit"] == "200" for page in pages)
    assert all("oldest" not in page for page in pages)


async def test_more_without_a_cursor_is_a_truncated_list(server: Server, fake: FakeSlack) -> None:
    head(fake, "alice")
    for n in range(250):
        fake.add(f"chatter {n}")
    fake.fail_next("conversations.history", cursorless=True)
    assert await server.call("bob", "list_work") == {"heads": [], "truncated": True}
    assert len(fake.calls) == 1


async def test_a_failed_page_is_an_error_not_a_shorter_list(server: Server, fake: FakeSlack) -> None:
    head(fake, "alice")
    for n in range(250):
        fake.add(f"chatter {n}")
    # A warning on an answer that succeeds changes nothing for a read: only the second page fails.
    fake.fail_next("conversations.history", warning="superfluous_charset")
    fake.fail_next("conversations.history", status=503)
    assert await server.error("bob", "list_work") == "Slack returned HTTP 503."
    assert [call.method for call in fake.calls] == ["conversations.history"] * 2


@pytest.mark.parametrize(
    ("arguments", "error"),
    [
        ({"days": 31}, "less_than_equal"),
        ({"days": 0}, "greater_than_equal"),
        ({"scope": "others"}, "literal_error"),
        ({"status": "closed"}, "literal_error"),
    ],
)
async def test_invalid_arguments_never_reach_slack(
    server: Server, fake: FakeSlack, arguments: dict[str, Any], error: str
) -> None:
    assert error in await server.error("bob", "list_work", **arguments)
    assert fake.calls == []


DESCRIBED = (
    "The channel's work heads from the last `days` days, newest first: everyone's or only yours, open ones\n        "
    "(working, pr_open, needs_person) or all, closed ones (merged, done, cancelled) included. `truncated` is true\n"
    "        when the read cap left older posts of the window unread, so heads may be missing."
)
WATCH = (
    " Each of your own open heads among the newest posts also carries `watch`, a ticket to post to `wake.url`, at most "
    "`wake.tickets_max` at a time, for a wait that answers when someone else replies in that head's thread."
)


async def description(server: Server) -> str:
    tools = (await server.rpc(server.keys["alice"], "tools/list", {})).json()["result"]["tools"]
    text: str = next(tool["description"] for tool in tools if tool["name"] == "list_work")
    return text


async def test_without_wake_the_description_is_as_it_was(server: Server) -> None:
    assert await description(server) == DESCRIBED


@asynccontextmanager
async def waking(fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Server]:
    """The server with wake on, under a ticket key a test can rebuild to read back what it minted."""
    monkeypatch.setattr(secrets, "token_bytes", lambda n: b"k" * n)
    async with serving(fake, dataclasses.replace(config, wake=True)) as server:
        yield server


def read(config: Config, watch: str) -> Ticket | None:
    return Tickets(CHANNEL, config.keys_dir, int(WAKE["ticket_seconds"])).verify(watch)


async def test_with_wake_each_own_open_head_carries_a_ticket_at_its_latest_reply(
    fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = ours(fake, work("alice"), "[alice] old", ts=f"{EPOCH - 20 * DAY}.000000")
    quiet = head(fake, "alice")
    answered = head(fake, "alice", "needs_person")
    reply = str(fake.add("a person's reply", user="UBOB1", thread_ts=answered)["ts"])
    merged = head(fake, "alice", "merged")
    bobs = head(fake, "bob")
    async with waking(fake, config, monkeypatch) as server:
        assert await description(server) == DESCRIBED + WATCH
        answer = await server.call("alice", "list_work", status="all", days=30, **REACH)
        assert answer["wake"] == {"url": f"{ORIGIN}/mcp?wake", "tickets_max": 16}
        watches = {item["ts"]: item.get("watch") for item in answer["heads"]}
        assert {ts for ts, watch in watches.items() if watch} == {quiet, answered}
        assert [watches[ts] for ts in (old, merged, bobs)] == [None, None, None]
        quiet_ticket, answered_ticket = (read(config, watches[ts]) for ts in (quiet, answered))
        assert quiet_ticket is not None and answered_ticket is not None
        assert (quiet_ticket.label, quiet_ticket.head, quiet_ticket.cursor) == ("alice", quiet, quiet)
        assert (answered_ticket.label, answered_ticket.head, answered_ticket.cursor) == ("alice", answered, reply)
        mine = await server.call("alice", "list_work", scope="mine")
        assert [item["ts"] for item in mine["heads"] if "watch" in item] == [answered, quiet]
        bob = (await server.call("bob", "list_work"))["heads"]
        assert [(item["ts"], "watch" in item) for item in bob] == [(bobs, True), (answered, False), (quiet, False)]


async def test_tickets_go_only_to_heads_on_the_first_three_pages_slack_returned(
    fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    heads = [head(fake, "alice") for _ in range(5)]
    history = fake._handlers["conversations.history"]
    # Slack may cut a page short and still have more: here one message a page.
    monkeypatch.setitem(fake._handlers, "conversations.history", lambda params: history({**params, "limit": "1"}))
    async with waking(fake, config, monkeypatch) as server:
        answer = await server.call("alice", "list_work")
    assert [("watch" in item, item["ts"]) for item in answer["heads"]] == [
        (True, heads[4]),
        (True, heads[3]),
        (True, heads[2]),
        (False, heads[1]),
        (False, heads[0]),
    ]


async def test_past_one_page_heads_stay_newest_first_and_the_cap_drops_the_oldest(
    fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    heads = []
    for after in (250, 250, 150, 0):
        heads.append(head(fake, "alice"))
        for n in range(after):
            fake.add(f"chatter {n}")
    oldest, older, newer, newest = heads

    async def shown(server: Server) -> tuple[list[tuple[str, bool]], bool]:
        answer = await server.call("alice", "list_work")
        return [(item["ts"], "watch" in item) for item in answer["heads"]], answer["truncated"]

    async with waking(fake, config, monkeypatch) as server:
        # On pages 1, 1, 3 and 4 from the newest: the wake's sweep reads three.
        assert await shown(server) == ([(newest, True), (newer, True), (older, True), (oldest, False)], False)
        for n in range(350):
            fake.add(f"more chatter {n}")
        assert await shown(server) == ([(newest, True), (newer, True), (older, False)], True)


@pytest.mark.parametrize("rotate", [True, False])
async def test_a_key_rotated_or_removed_during_the_read_gets_no_ticket(
    fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch, rotate: bool
) -> None:
    mine = head(fake, "alice")
    history = fake._handlers["conversations.history"]

    def rotating(params: dict[str, Any]) -> dict[str, Any]:
        (config.keys_dir / "alice").unlink(missing_ok=True)
        if rotate:  # as the host's key mirror writes a new digest
            (config.keys_dir / "alice").write_text("0" * 64 + "\n")
        return history(params)

    async with waking(fake, config, monkeypatch) as server:
        monkeypatch.setitem(fake._handlers, "conversations.history", rotating)
        answer = await server.call("alice", "list_work")
    assert [item["ts"] for item in answer["heads"]] == [mine] and "watch" not in answer["heads"][0]
    assert answer["wake"] == {"url": f"{ORIGIN}/mcp?wake", "tickets_max": 16}
