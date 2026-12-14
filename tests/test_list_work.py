"""list_work: the trusted heads of a bounded window, filtered by owner and status, and never a silent partial list."""

from typing import Any

import pytest

from dev.fake_slack import APP_ID, BOT_ID, BOT_USER, EPOCH, WORKSPACE, FakeSlack
from tests.conftest import CHANNEL, Server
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
    assert answer["truncated"] is False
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
    assert pages[0]["oldest"] == f"{fake.now() - 14 * DAY:.6f}"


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
