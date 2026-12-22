"""Waits: what admits one, what answers it, and the one poller that reads Slack for all of them."""

import asyncio
import dataclasses
import errno
import itertools
import json
import socket
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from starlette.types import Message

from aztec_agent_mcp import keys
from aztec_agent_mcp.app import Server as Uvicorn
from aztec_agent_mcp.app import create_app
from aztec_agent_mcp.config import Config
from aztec_agent_mcp.keys import issue
from aztec_agent_mcp.slack import ICON_MAP, Slack, SlackError, identify
from aztec_agent_mcp.tickets import Ticket
from aztec_agent_mcp.wake import WAKE, Hub, Wait, whole
from dev.fake_slack import FakeSlack
from tests.conftest import CHANNEL, ORIGIN, TOKEN, Server, serving
from tests.support import HOSTILE, NOT_ONE_LINE, OWNERS, head, ours, update, work, write_owners

pytestmark = pytest.mark.anyio
EXPIRY = 4_102_444_800
HOST = ORIGIN.removeprefix("https://")


class Virtual:
    """A monotonic clock that only sleeping moves, and the moment of each Slack call on it."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.calls: list[tuple[float, str, dict[str, str]]] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 0.0)
        await asyncio.sleep(0)

    def at(self, method: str) -> list[float]:
        return [when for when, called, _ in self.calls if called == method]

    def params(self, method: str) -> list[dict[str, str]]:
        return [params for _, called, params in self.calls if called == method]


@asynccontextmanager
async def polling(fake: FakeSlack, config: Config, **numbers: float) -> AsyncIterator[tuple[Hub, Virtual]]:
    """A hub driven one cycle at a time on a virtual clock, Slack's quiet deadline on the same clock."""
    virtual = Virtual()

    def handle(request: httpx.Request) -> httpx.Response:
        response = fake.handle(request)
        virtual.calls.append((virtual.now, request.url.path.removeprefix("/api/"), dict(request.url.params)))
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as upstream:
        identity = await identify(TOKEN, upstream)
        virtual.calls.clear()
        fake.calls.clear()
        icons = config.owners_dir / ICON_MAP
        slack = Slack(TOKEN, CHANNEL, upstream, named=identity.named, icons=icons, monotonic=virtual)
        woken = dataclasses.replace(config, wake=True)
        hub = Hub(woken, identity, slack, numbers={**WAKE, **numbers}, clock=virtual, sleep=virtual.sleep)
        try:
            yield hub, virtual
        finally:
            await hub.close()


def ticket(fake: FakeSlack, ts: str, label: str = "alice", cursor: str | None = None) -> Ticket:
    """A ticket as list_work would mint it now: at the head's latest reply, or its ts."""
    return Ticket(label, ts, cursor or str(fake.messages[ts].get("latest_reply", ts)), EXPIRY)


def answer(wait: Wait) -> object:
    return wait.future.result() if wait.future.done() else None


def person(fake: FakeSlack, thread: str, user: str = "UBOB1") -> str:
    return str(fake.add("a person's reply", user=user, thread_ts=thread)["ts"])


def chatter(fake: FakeSlack, n: int) -> None:
    for i in range(n):
        fake.add(f"chatter {i}")


def delete(fake: FakeSlack, ts: str) -> None:
    """As Slack deletes a post: its thread's count and latest reply follow."""
    message = fake.messages.pop(ts)
    root = fake.messages.get(message.get("thread_ts", ts))
    if root is not None and root is not message:
        replies = [m["ts"] for m in fake.messages.values() if m.get("thread_ts") == root["ts"] and m is not root]
        root["reply_count"] = len(replies)
        if replies:
            root["latest_reply"] = max(replies, key=Decimal)
        else:
            root.pop("latest_reply", None)


async def cycles(hub: Hub, n: int) -> None:
    for _ in range(n):
        await hub.cycle()


async def test_news_is_a_reply_by_a_person_or_another_label_and_nothing_else(fake: FakeSlack, config: Config) -> None:
    quiet = head(fake, "alice")
    early = person(fake, quiet)
    told, noticed, pointed = (head(fake, "alice") for _ in range(3))
    bobs = head(fake, "bob", "needs_person")
    async with polling(fake, config) as (hub, _):
        waits = {ts: hub.admit((ticket(fake, ts),)) for ts in (quiet, told, noticed, pointed)}
        ours(fake, update("alice", "note", quiet), thread_ts=quiet)
        fake.messages[early].update(text="edited", edited={"user": "UBOB1", "ts": "1796746999.000001"})
        delete(fake, person(fake, quiet))
        said = person(fake, told)
        ours(fake, update("bob", "notice", noticed), thread_ts=noticed)
        ours(fake, update("bob", "pointer", bobs, about_ts=pointed), thread_ts=pointed)
        await cycles(hub, 3)
        assert {ts: answer(wait) for ts, wait in waits.items()} == {
            quiet: None,
            told: ([told], []),
            noticed: ([noticed], []),
            pointed: ([pointed], []),
        }
        assert said in fake.messages
        # Known news answers a wait at its admission, with no read.
        before = len(fake.calls)
        assert answer(hub.admit((ticket(fake, told, cursor=told),))) == ([told], [])
        assert len(fake.calls) == before


async def test_an_older_cursor_after_an_own_post_read_still_finds_the_news(fake: FakeSlack, config: Config) -> None:
    mine = head(fake, "alice")
    asked = person(fake, mine)
    async with polling(fake, config) as (hub, virtual):
        current = hub.admit((ticket(fake, mine),))
        ours(fake, update("alice", "answer", mine), thread_ts=mine)
        await cycles(hub, 2)
        assert answer(current) is None
        late = hub.admit((ticket(fake, mine, cursor=mine),))
        await cycles(hub, 1)
        assert answer(late) == ([mine], []) and answer(current) is None
        assert [p["oldest"] for p in virtual.params("conversations.replies")] == [asked, mine]


async def test_a_lagging_read_is_read_again_never_taken_as_silence(
    fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = head(fake, "alice")
    async with polling(fake, config) as (hub, virtual):
        wait = hub.admit((ticket(fake, mine),))
        lagging = person(fake, mine)
        replies = fake._handlers["conversations.replies"]

        def behind(params: dict[str, Any]) -> dict[str, Any]:
            monkeypatch.setitem(fake._handlers, "conversations.replies", replies)
            data = replies(params)
            return {**data, "messages": [m for m in data["messages"] if m["ts"] != lagging]}

        monkeypatch.setitem(fake._handlers, "conversations.replies", behind)
        await hub.cycle()
        assert answer(wait) == ([mine], [])
        assert [p["oldest"] for p in virtual.params("conversations.replies")] == [mine, mine]


async def test_a_deleted_last_reply_is_read_once_a_minute_after_three_misses(
    fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = head(fake, "alice")
    async with polling(fake, config) as (hub, virtual):
        wait = hub.admit((ticket(fake, mine),))
        hidden = person(fake, mine)
        replies = fake._handlers["conversations.replies"]

        def without(params: dict[str, Any]) -> dict[str, Any]:
            data = replies(params)
            return {**data, "messages": [m for m in data["messages"] if m["ts"] != hidden]}

        monkeypatch.setitem(fake._handlers, "conversations.replies", without)
        await cycles(hub, 20)
        reads = virtual.at("conversations.replies")
        assert answer(wait) is None and len(reads) == 4
        assert reads[1] - reads[0] < 60 and reads[2] - reads[1] < 60 and reads[3] - reads[2] >= 60
        # The reply shows up with no change in history: the next read finds it.
        monkeypatch.setitem(fake._handlers, "conversations.replies", replies)
        await cycles(hub, 13)
        assert answer(wait) == ([mine], [])


async def test_a_closed_or_deleted_head_is_gone(fake: FakeSlack, config: Config) -> None:
    closed, deleted, kept = (head(fake, "alice") for _ in range(3))
    chatter(fake, 2)
    async with polling(fake, config) as (hub, _):
        wait = hub.admit(tuple(ticket(fake, ts) for ts in (closed, deleted, kept)))
        fake.messages[closed]["metadata"] = work("alice", "merged")
        delete(fake, deleted)
        await cycles(hub, 1)
        assert answer(wait) == ([], [closed, deleted])
        assert closed not in hub.board.entries and kept in hub.board.entries


async def test_reads_are_paced_by_kind_across_cycles_and_idle_gaps(fake: FakeSlack, config: Config) -> None:
    heads = [head(fake, "alice") for _ in range(5)]
    async with polling(fake, config) as (hub, virtual):
        wait = hub.admit(tuple(ticket(fake, ts) for ts in heads))
        for _ in range(30):
            for ts in heads:
                ours(fake, update("alice", "note", ts), thread_ts=ts)
            calls = len(virtual.calls)
            await hub.cycle()
            made = [method for _, method, _ in virtual.calls[calls:]]
            assert made.count("conversations.history") <= 1 and made.count("conversations.replies") <= 2
        wait.future.cancel()
        hub.waits.clear()
        await hub.cycle()
        virtual.now += 1
        rearmed = len(virtual.calls)
        hub.admit(tuple(ticket(fake, ts) for ts in heads))
        for ts in heads:
            ours(fake, update("alice", "note", ts), thread_ts=ts)
        await cycles(hub, 3)
        after = {method for _, method, _ in virtual.calls[rearmed:]}
        assert after == {"conversations.history", "conversations.replies"}
    for method, gap, most in (("conversations.history", 5, 12), ("conversations.replies", 2.5, 24)):
        times = virtual.at(method)
        assert min(b - a for a, b in itertools.pairwise(times)) >= gap
        assert max(sum(t - 60 < u <= t for u in times) for t in times) <= most
        assert len(times) > most


async def test_a_rate_limit_answer_to_a_tool_holds_every_poller_read(fake: FakeSlack, config: Config) -> None:
    mine = head(fake, "alice")
    async with polling(fake, config) as (hub, virtual):
        fake.fail_next("conversations.history", status=429, retry_after=30)
        with pytest.raises(SlackError):
            await hub._slack.history(limit=1)
        wait = hub.admit((ticket(fake, mine),))
        person(fake, mine)
        await hub.cycle()
        assert virtual.at("conversations.history")[1:] == [1030.0]
        assert virtual.at("conversations.replies") == [1030.0] and answer(wait) == ([mine], [])


async def test_sweeps_rotate_back_to_a_head_on_page_three_and_restart_at_page_one(
    fake: FakeSlack, config: Config
) -> None:
    deep = head(fake, "alice")
    chatter(fake, 450)
    async with polling(fake, config) as (hub, virtual):
        silent = hub.admit((ticket(fake, deep),))
        person(fake, deep)
        moved = hub.admit((ticket(fake, deep, cursor=deep),))
        await cycles(hub, 2)
        assert answer(moved) is None
        await hub.cycle()
        assert answer(moved) == ([deep], []) and answer(silent) == ([deep], [])
        later = hub.admit((ticket(fake, deep),))
        await hub.cycle()
        assert answer(later) is None
    pages = virtual.params("conversations.history")
    assert ["cursor" in page for page in pages] == [False, True, True, False]
    assert all("oldest" not in page for page in pages)


@pytest.mark.parametrize(("posts", "reached"), [(200, True), (400, True), (650, False)])
async def test_an_old_card_watched_too_never_makes_a_new_one_gone(
    fake: FakeSlack, config: Config, posts: int, reached: bool
) -> None:
    old, bobs = head(fake, "alice"), head(fake, "bob")
    chatter(fake, posts)
    new = head(fake, "alice")
    async with polling(fake, config) as (hub, _):
        both = hub.admit((ticket(fake, old), ticket(fake, new)))
        others = hub.admit((ticket(fake, bobs, "bob"),))
        alone = hub.admit((ticket(fake, new),))
        await cycles(hub, 3)
        assert answer(alone) is None
        assert (answer(both), answer(others)) == ((None, None) if reached else (([], [old]), ([], [bobs])))
        person(fake, new)
        person(fake, bobs, "UALICE1")
        await cycles(hub, 3)
        assert answer(alone) == ([new], [])
        if reached:
            assert (answer(both), answer(others)) == (([new], []), ([bobs], []))


async def test_a_head_not_yet_reached_is_not_gone_and_one_pushed_past_page_three_is(
    fake: FakeSlack, config: Config
) -> None:
    deep = head(fake, "alice")
    chatter(fake, 450)
    async with polling(fake, config) as (hub, _):
        wait = hub.admit((ticket(fake, deep),))
        await cycles(hub, 2)
        assert answer(wait) is None
        chatter(fake, 200)
        await hub.cycle()
        # A cursor holds its place, so this sweep still finds the head; the next one starts 200 posts further up.
        assert answer(wait) is None and hub.board.entries[deep].seen
        await cycles(hub, 3)
        assert answer(wait) == ([], [deep])


async def test_a_failed_page_resolves_nothing_and_restarts_the_sweep(fake: FakeSlack, config: Config) -> None:
    deep = head(fake, "alice")
    chatter(fake, 250)
    async with polling(fake, config) as (hub, virtual):
        wait = hub.admit((ticket(fake, deep),))
        person(fake, deep)
        await hub.cycle()
        fake.fail_next("conversations.history", status=503)
        await hub.cycle()
        fake.fail_next("conversations.replies", error="internal_error")
        await cycles(hub, 2)
        assert answer(wait) is None
        await hub.cycle()
        assert answer(wait) == ([deep], [])
    assert ["cursor" in page for page in virtual.params("conversations.history")] == [False, True, False, True, False]


@pytest.mark.parametrize("empty", [False, True])
async def test_a_head_missing_between_two_pages_is_left_unresolved(
    fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch, empty: bool
) -> None:
    chatter(fake, 10)
    missing = head(fake, "alice")
    chatter(fake, 200)
    history = fake._handlers["conversations.history"]

    def lagging(params: dict[str, Any]) -> dict[str, Any]:
        data = history(params)
        if "cursor" in params:  # page 2, which the head starts, comes without it, or with nothing at all
            data["messages"] = [] if empty else [m for m in data["messages"] if m["ts"] != missing]
        return data

    async with polling(fake, config) as (hub, _):
        wait = hub.admit((ticket(fake, missing),))
        monkeypatch.setitem(fake._handlers, "conversations.history", lagging)
        await cycles(hub, 2)
        assert answer(wait) is None and hub.board.sweep is None and not hub.board.entries[missing].seen
        monkeypatch.setitem(fake._handlers, "conversations.history", history)
        await cycles(hub, 2)
        assert answer(wait) is None and hub.board.entries[missing].seen


async def test_a_head_older_than_a_sweep_it_joined_late_is_not_judged_by_it(fake: FakeSlack, config: Config) -> None:
    older = head(fake, "alice")
    chatter(fake, 150)
    newer = head(fake, "alice")
    chatter(fake, 250)
    async with polling(fake, config) as (hub, _):
        first = hub.admit((ticket(fake, newer),))
        await hub.cycle()
        late = hub.admit((ticket(fake, older),))
        await hub.cycle()
        assert hub.board.sweep is None and answer(first) is None and answer(late) is None
        await cycles(hub, 3)
        assert answer(late) is None and hub.board.entries[older].seen


async def test_a_long_thread_is_read_forward_page_by_page(fake: FakeSlack, config: Config) -> None:
    mine = head(fake, "alice")
    async with polling(fake, config) as (hub, virtual):
        wait = hub.admit((ticket(fake, mine),))
        own = [ours(fake, update("alice", "note", mine), thread_ts=mine) for _ in range(250)]
        person(fake, mine)
        await hub.cycle()
        assert answer(wait) == ([mine], [])
    assert [p["oldest"] for p in virtual.params("conversations.replies")] == [mine, own[199]]


async def test_one_labels_many_threads_do_not_hold_back_anothers_news(fake: FakeSlack, config: Config) -> None:
    alices = [head(fake, "alice") for _ in range(8)]
    bobs = head(fake, "bob")
    async with polling(fake, config) as (hub, _):
        busy = hub.admit(tuple(ticket(fake, ts) for ts in alices))
        hub.board._turns["bob"] = None  # bob's thread was read last: alice's turn comes first
        waiting = hub.admit((ticket(fake, bobs, "bob"),))
        for ts in alices:
            ours(fake, update("alice", "note", ts), thread_ts=ts)
        person(fake, bobs, "UALICE1")
        await cycles(hub, 2)
        assert answer(waiting) == ([bobs], []) and answer(busy) is None


async def test_a_failing_cycle_is_reported_and_the_poller_goes_on(
    fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    mine = head(fake, "alice")
    async with polling(fake, config) as (hub, _):
        wait = hub.admit((ticket(fake, mine),))
        person(fake, mine)
        page = hub.board.page

        def broken(data: dict[str, Any]) -> None:
            monkeypatch.setattr(hub.board, "page", page)
            raise RuntimeError("secret channel text")

        monkeypatch.setattr(hub.board, "page", broken)
        await asyncio.wait_for(hub._poll(), 5)
        assert answer(wait) == ([mine], [])
    assert capsys.readouterr().err.splitlines()[-1] == "wake: a poller cycle failed (RuntimeError)"


# Over HTTP.


@pytest.fixture
async def woken(anyio_backend: str, fake: FakeSlack, config: Config) -> AsyncIterator[Server]:
    numbers = {"hold_seconds": 1, "body_seconds": 0.3, "history_gap_seconds": 0.01, "replies_gap_seconds": 0.01}
    async with serving(fake, dataclasses.replace(config, wake=True), **numbers) as running:
        yield running


def hub_of(server: Server) -> Hub:
    assert server.hub is not None
    return server.hub


async def watch(server: Server, label: str = "alice") -> dict[str, str]:
    """The tickets list_work gives `label` now, by head."""
    heads = (await server.call(label, "list_work"))["heads"]
    return {item["ts"]: item["watch"] for item in heads if "watch" in item}


async def wake(server: Server, tickets: list[Any], **headers: str) -> httpx.Response:
    return await server.http.post("/mcp?wake", json={"tickets": tickets}, headers=headers)


async def until(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110 - the hub's state has no event to wait on
            await asyncio.sleep(0.01)


async def test_a_wait_answers_which_cards_have_news(woken: Server, fake: FakeSlack) -> None:
    mine, other = head(fake, "alice"), head(fake, "alice")
    tickets = await watch(woken)
    held = asyncio.ensure_future(wake(woken, list(tickets.values())))
    await until(lambda: bool(hub_of(woken).waits))
    person(fake, mine)
    response = await held
    assert (response.status_code, response.json()) == (200, {"news": [mine], "gone": []})
    assert response.headers["cache-control"] == "no-store"
    quiet = await wake(woken, [tickets[other]])
    assert (quiet.status_code, quiet.json(), quiet.headers["cache-control"]) == (
        200,
        {"news": [], "gone": []},
        "no-store",
    )


async def test_without_wake_a_wait_is_an_mcp_request_without_a_key(server: Server) -> None:
    refused = await server.http.post("/mcp?wake", json={"tickets": []})
    assert (refused.status_code, refused.headers["cache-control"]) == (401, "no-store")
    assert refused.headers["www-authenticate"] == 'Bearer realm="agents-azteczkvm"'


@pytest.mark.parametrize("url", ["/mcp?wake=1", "/mcp?wake&x", "/mcp?WAKE", "/mcp"])
async def test_only_the_exact_query_reaches_a_wait(woken: Server, url: str) -> None:
    refused = await woken.http.post(url, json={"tickets": []})
    assert (refused.status_code, refused.headers["cache-control"]) == (401, "no-store")


def scope(method: str = "POST", **headers: str | None) -> dict[str, Any]:
    sent: dict[str, str | None] = {"host": HOST, "content-type": "application/json", "content-length": "2"}
    sent |= {name.replace("_", "-"): value for name, value in headers.items()}
    pairs = [(name.encode(), value.encode()) for name, value in sent.items() if value is not None]
    return {"type": "http", "method": method, "path": "/mcp", "query_string": b"wake", "headers": pairs}


class Exchange:
    """One request driven straight through the hub: what it sent back, and whether it read the body."""

    def __init__(self, *parts: bytes, stall: bool = False) -> None:
        self.parts = list(parts)
        # Leaves the body unfinished after the parts, then sends nothing more.
        self.stall = stall
        self.read = 0
        self.sent: list[Message] = []

    async def receive(self) -> Message:
        self.read += 1
        if self.parts:
            part = self.parts.pop(0)
            return {"type": "http.request", "body": part, "more_body": bool(self.parts) or self.stall}
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def send(self, message: Message) -> None:
        self.sent.append(message)

    @property
    def status(self) -> int | None:
        return next((m["status"] for m in self.sent if m["type"] == "http.response.start"), None)

    @property
    def headers(self) -> dict[str, str]:
        start = next(m for m in self.sent if m["type"] == "http.response.start")
        return {name.decode(): value.decode() for name, value in start["headers"]}


@pytest.mark.parametrize(
    ("method", "headers", "status"),
    [
        ("GET", {}, 405),
        ("PUT", {}, 405),
        ("POST", {"host": "evil.example"}, 421),
        ("POST", {"host": f"{HOST}:443"}, 421),
        ("POST", {"host": None}, 421),
        ("POST", {"origin": ORIGIN}, 403),
        ("POST", {"origin": "null"}, 403),
        ("POST", {"content_type": "text/plain"}, 415),
        ("POST", {"content_type": None}, 415),
        ("POST", {"content_type": "application/jsonp"}, 415),
        ("POST", {"content_length": None}, 400),
        ("POST", {"content_length": "12a"}, 400),
        ("POST", {"content_length": "-1"}, 400),
        ("POST", {"content_length": "١٢"}, 400),
        ("POST", {"content_length": "1" * 10}, 400),
        ("POST", {"content_length": "4097"}, 413),
    ],
)
async def test_a_wait_is_refused_before_its_body_is_read(
    woken: Server, method: str, headers: dict[str, str | None], status: int
) -> None:
    exchange = Exchange(b"{}")
    await hub_of(woken).serve(scope(method, **headers), exchange.receive, exchange.send)
    assert (exchange.status, exchange.read, exchange.headers["cache-control"]) == (status, 0, "no-store")
    if status == 405:
        assert exchange.headers["allow"] == "POST"


@pytest.mark.parametrize("name", [b"authorization", b"Authorization"])
async def test_a_wait_that_carries_an_agent_key_is_refused_before_its_body_is_read(
    woken: Server, fake: FakeSlack, name: bytes
) -> None:
    head(fake, "alice")
    body = json.dumps({"tickets": list((await watch(woken)).values())}).encode()
    exchange = Exchange(body)
    request = scope(content_length=str(len(body)))
    request["headers"].append((name, b"Bearer an-agent-key"))
    await hub_of(woken).serve(request, exchange.receive, exchange.send)
    assert (exchange.status, exchange.read, hub_of(woken).waits) == (400, 0, set())


async def test_a_repeated_content_length_is_refused(woken: Server) -> None:
    exchange = Exchange(b"{}")
    request = scope()
    request["headers"].append((b"content-length", b"2"))
    await hub_of(woken).serve(request, exchange.receive, exchange.send)
    assert (exchange.status, exchange.read) == (400, 0)


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'{"tickets": []}',
        b'{"tickets": "w1"}',
        b'{"tickets": [1]}',
        b'{"tickets": [null]}',
        b'{"tickets": ["a"], "label": "bob"}',
        b'{"tickets": ["a"], "tickets": ["b"]}',
        json.dumps({"tickets": ["a"] * 17}).encode(),
        json.dumps({HOSTILE: ["a"]}).encode(),
        b"[" * 2000 + b"]" * 2000,
        b'{"tickets": [' + b"[" * 1500 + b"]" * 1500 + b"]}",
        b"\xff\xfe{}",
    ],
)
async def test_a_body_other_than_one_to_sixteen_tickets_is_refused(woken: Server, body: bytes) -> None:
    exchange = Exchange(body)
    await hub_of(woken).serve(scope(content_length=str(len(body))), exchange.receive, exchange.send)
    assert exchange.status == 400


async def test_a_body_unlike_its_length_is_refused(woken: Server) -> None:
    for parts, length in (((b'{"ti', b'ckets": ["a"]}'), "10"), ((b"{}",), "3")):
        exchange = Exchange(*parts)
        await hub_of(woken).serve(scope(content_length=length), exchange.receive, exchange.send)
        assert exchange.status == 400


async def test_a_stalled_body_ends_at_its_deadline(woken: Server) -> None:
    exchange = Exchange(b'{"tick', stall=True)
    await hub_of(woken).serve(scope(content_length="40"), exchange.receive, exchange.send)
    assert exchange.status == 408 and hub_of(woken)._readers == 0


async def test_a_wait_answered_before_its_whole_body_closes_its_connection(woken: Server) -> None:
    async def stalled() -> AsyncIterator[bytes]:
        yield b'{"tick'
        await asyncio.Event().wait()

    json_body = {"Content-Type": "application/json"}
    refused = await woken.http.post("/mcp?wake", content=b"{}", headers={"Content-Type": "text/plain"})
    async with asyncio.timeout(5):
        timed_out = await woken.http.post("/mcp?wake", content=stalled(), headers={**json_body, "Content-Length": "40"})
    assert [(each.status_code, each.headers["connection"]) for each in (refused, timed_out)] == [
        (415, "close"),
        (408, "close"),
    ]
    whole = await woken.http.post("/mcp?wake", content=b"not json", headers=json_body)
    assert whole.status_code == 400 and "connection" not in whole.headers


@pytest.mark.parametrize(
    "forged", [HOSTILE, *NOT_ONE_LINE, "w1:alice:1796746000.000001:1796746000.000001:9:" + "A" * 22]
)
async def test_a_ticket_not_minted_here_is_refused(woken: Server, fake: FakeSlack, forged: str) -> None:
    head(fake, "alice")
    good = list((await watch(woken)).values())
    response = await wake(woken, [*good, forged])
    assert (response.status_code, response.json(), response.headers["cache-control"]) == (
        403,
        {"refused": True},
        "no-store",
    )
    assert not hub_of(woken).waits and not fake.calls[-1].method.startswith("conversations.replies")


async def test_tickets_of_two_labels_or_a_head_twice_are_refused(woken: Server, fake: FakeSlack) -> None:
    head(fake, "alice")
    head(fake, "bob")
    alices, bobs = list((await watch(woken)).values()), list((await watch(woken, "bob")).values())
    for tickets in ([*alices, *bobs], [alices[0], alices[0]]):
        assert (await wake(woken, tickets)).status_code == 400


async def test_a_key_rotated_during_a_hold_refuses_its_answer(woken: Server, fake: FakeSlack) -> None:
    head(fake, "alice")
    tickets = list((await watch(woken)).values())
    held = asyncio.ensure_future(wake(woken, tickets))
    await until(lambda: bool(hub_of(woken).waits))
    (woken.keys_dir / "alice").write_text("0" * 64 + "\n")
    response = await held
    assert (response.status_code, response.json()) == (403, {"refused": True})


async def test_a_key_file_that_cannot_be_read_now_asks_the_waiter_to_come_back(
    woken: Server, fake: FakeSlack, monkeypatch: pytest.MonkeyPatch
) -> None:
    head(fake, "alice")
    tickets = list((await watch(woken)).values())
    readable = keys.digest

    def exhausted(directory: Path, label: str) -> str | None:
        raise OSError(errno.EMFILE, "Too many open files")

    monkeypatch.setattr(keys, "digest", exhausted)
    admitted = await wake(woken, tickets)
    monkeypatch.setattr(keys, "digest", readable)
    held = asyncio.ensure_future(wake(woken, tickets))
    await until(lambda: bool(hub_of(woken).waits))
    monkeypatch.setattr(keys, "digest", exhausted)
    answered = await held
    for response in (admitted, answered):
        assert (response.status_code, response.json(), response.headers["retry-after"]) == (
            503,
            {"error": "unavailable"},
            "5",
        )


async def test_waits_take_none_of_their_labels_request_slots(
    anyio_backend: str, fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("aztec_agent_mcp.app.IN_PROGRESS_PER_LABEL", 1)
    numbers = {"hold_seconds": 10, "history_gap_seconds": 0.01, "replies_gap_seconds": 0.01}
    async with serving(fake, dataclasses.replace(config, wake=True), **numbers) as woken:
        mine = head(fake, "alice")
        tickets = list((await watch(woken)).values())
        entered, release = asyncio.Event(), asyncio.Event()

        async def holding() -> AsyncIterator[bytes]:
            yield b'{"jsonrpc": "2.0", '
            entered.set()
            await release.wait()
            yield b'"id": 1, "method": "tools/list", "params": {}}'

        key = {"Authorization": "Bearer " + woken.keys["alice"], "Content-Type": "application/json"}
        holder = asyncio.ensure_future(woken.http.post("/mcp", content=holding(), headers=key))
        async with asyncio.timeout(10):
            await entered.wait()
            assert (await woken.rpc(woken.keys["alice"], "tools/list", {})).status_code == 429
            waiting = asyncio.ensure_future(wake(woken, tickets))
            await until(lambda: bool(hub_of(woken).waits))
            release.set()
            assert (await holder).status_code == 200
            assert (await woken.rpc(woken.keys["alice"], "tools/list", {})).status_code == 200
            person(fake, mine)
            answered = await waiting
        assert (answered.status_code, answered.json()) == (200, {"news": [mine], "gone": []})


async def test_open_waits_are_capped_by_label_and_in_all(fake: FakeSlack, config: Config) -> None:
    head(fake, "alice")
    head(fake, "bob")
    caps = {"waits_per_label": 2, "waits_max": 3, "hold_seconds": 5, "history_gap_seconds": 0.01}
    async with serving(fake, dataclasses.replace(config, wake=True), **caps) as running:
        hub = hub_of(running)
        alices, bobs = list((await watch(running)).values()), list((await watch(running, "bob")).values())
        held = [asyncio.ensure_future(wake(running, alices)) for _ in range(2)]
        await until(lambda: len(hub.waits) == 2)
        refused = await wake(running, alices)
        assert (refused.status_code, refused.headers["retry-after"], refused.headers["cache-control"]) == (
            429,
            "5",
            "no-store",
        )
        held.append(asyncio.ensure_future(wake(running, bobs)))
        await until(lambda: len(hub.waits) == 3)
        assert (await wake(running, bobs)).status_code == 429
        await hub.close()
        assert [(await response).status_code for response in held] == [503, 503, 503]


async def test_a_client_that_leaves_frees_its_slot_at_once(woken: Server, fake: FakeSlack) -> None:
    head(fake, "alice")
    body = json.dumps({"tickets": list((await watch(woken)).values())}).encode()
    hub = hub_of(woken)
    gone: asyncio.Event = asyncio.Event()
    exchange = Exchange(body)

    async def leaving() -> Message:
        if exchange.parts:
            return await exchange.receive()
        await gone.wait()
        return {"type": "http.disconnect"}

    serving_task = asyncio.ensure_future(hub.serve(scope(content_length=str(len(body))), leaving, exchange.send))
    await until(lambda: len(hub.waits) == 1)
    gone.set()
    await asyncio.wait_for(serving_task, 1)
    assert not hub.waits and exchange.sent == []


async def test_a_poller_that_died_is_started_again(woken: Server, fake: FakeSlack) -> None:
    mine = head(fake, "alice")
    tickets = list((await watch(woken)).values())
    hub = hub_of(woken)
    first = asyncio.ensure_future(wake(woken, tickets))
    await until(lambda: hub._poller is not None)
    dead = hub._poller
    assert dead is not None
    dead.cancel()
    await asyncio.gather(dead, return_exceptions=True)
    second = asyncio.ensure_future(wake(woken, tickets))
    await until(lambda: hub._poller is not dead)
    person(fake, mine)
    assert [(await held).json() for held in (first, second)] == [{"news": [mine], "gone": []}] * 2


def test_retry_after_is_whole_seconds_rounded_up_and_never_negative() -> None:
    assert [whole(seconds) for seconds in (-1.5, 0, 0.2, 5, 59.5)] == ["0", "0", "1", "5", "60"]


async def test_stalled_bodies_take_their_own_pool_and_end_when_the_hub_closes(woken: Server) -> None:
    hub = hub_of(woken)
    stalled = [Exchange(b'{"tick', stall=True) for _ in range(int(WAKE["body_readers"]))]
    hub._n = {**hub._n, "body_seconds": 59.5}  # its Retry-After is whole seconds, rounded up
    tasks = [asyncio.ensure_future(hub.serve(scope(content_length="40"), each.receive, each.send)) for each in stalled]
    await until(lambda: hub._readers == WAKE["body_readers"])
    one_more = Exchange(b"{}")
    await hub.serve(scope(), one_more.receive, one_more.send)
    assert (one_more.status, one_more.read, one_more.headers["retry-after"]) == (429, 0, "60")
    assert (await woken.call("alice", "whoami"))["label"] == "alice"
    await hub.close()
    await asyncio.wait_for(asyncio.gather(*tasks), 1)
    assert {each.status for each in stalled} == {503} and {each.headers["retry-after"] for each in stalled} == {"5"}
    closed = Exchange(b"{}")
    await hub.serve(scope(), closed.receive, closed.send)
    assert (closed.status, closed.read) == (503, 0)


@pytest.fixture
def short_dir() -> Iterator[Path]:
    # A Unix socket path must fit in 108 bytes, which a deep temporary directory can exceed.
    with tempfile.TemporaryDirectory(prefix="mcp-", dir="/tmp") as directory:
        yield Path(directory)


async def test_a_stop_answers_open_waits_at_once_and_lets_mcp_calls_finish(
    anyio_backend: str, fake: FakeSlack, config: Config, short_dir: Path
) -> None:
    head(fake, "alice")
    config = dataclasses.replace(config, wake=True)
    key = issue(config.keys_dir, "alice")
    write_owners(config.owners_dir, OWNERS)
    gate = asyncio.Event()
    gate.set()

    async def gated(request: httpx.Request) -> httpx.Response:
        await gate.wait()
        return fake.handle(request)

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(short_dir / "mcp.sock"))
    sock.listen()
    async with httpx.AsyncClient(transport=httpx.MockTransport(gated)) as upstream:
        identity = await identify(TOKEN, upstream)
        slack = Slack(TOKEN, CHANNEL, upstream, named=identity.named, icons=config.owners_dir / ICON_MAP)
        hub = Hub(config, identity, slack)
        app = create_app(config, identity, slack, hub=hub)
        server = Uvicorn(uvicorn.Config(app, log_level="warning"), hub, slack)
        running = asyncio.ensure_future(server.serve(sockets=[sock]))
        transport = httpx.AsyncHTTPTransport(uds=str(short_dir / "mcp.sock"))
        headers = {"Authorization": f"Bearer {key}", "Accept": "application/json, text/event-stream"}

        async def call(tool: str) -> httpx.Response:
            body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": {}}}
            return await http.post("/mcp", json=body, headers=headers)

        async with httpx.AsyncClient(transport=transport, base_url=f"http://{HOST}", timeout=10) as http:
            listed = json.loads((await call("list_work")).json()["result"]["content"][0]["text"])
            gate.clear()
            reading = asyncio.ensure_future(call("read_messages"))
            held = asyncio.ensure_future(http.post("/mcp?wake", json={"tickets": [listed["heads"][0]["watch"]]}))
            await until(lambda: bool(hub.waits))
            server.should_exit = True
            stopped = await asyncio.wait_for(held, 2)
            assert (stopped.status_code, stopped.headers["retry-after"]) == (503, "5") and not reading.done()
            gate.set()
            assert (await reading).status_code == 200
        await asyncio.wait_for(running, 5)


async def test_an_empty_backfill_never_joins_a_newer_interval_it_did_not_reach(
    fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = head(fake, "alice")
    async with polling(fake, config) as (hub, _):
        missed = person(fake, mine)
        newer = hub.admit((ticket(fake, mine),))
        ours(fake, update("alice", "answer", mine), thread_ts=mine)
        await hub.cycle()
        assert answer(newer) is None
        replies = fake._handlers["conversations.replies"]

        def lagging(params: dict[str, Any]) -> dict[str, Any]:
            return {**replies(params), "messages": [], "has_more": False}

        monkeypatch.setitem(fake._handlers, "conversations.replies", lagging)
        older = hub.admit((ticket(fake, mine, cursor=mine),))
        await hub.cycle()
        assert answer(older) is None
        monkeypatch.setitem(fake._handlers, "conversations.replies", replies)
        await cycles(hub, 14)
        assert answer(older) == ([mine], []) and missed in fake.messages


async def test_news_kept_past_the_idle_limit_is_dropped_before_a_new_wait_sees_it(
    fake: FakeSlack, config: Config
) -> None:
    mine = head(fake, "alice")
    async with polling(fake, config) as (hub, virtual):
        first = hub.admit((ticket(fake, mine),))
        said = person(fake, mine)
        await hub.cycle()
        assert answer(first) == ([mine], [])
        delete(fake, said)
        virtual.now += WAKE["cache_idle_seconds"]
        later = hub.admit((ticket(fake, mine, cursor=mine),))
        assert answer(later) is None


async def test_a_page_slack_answered_unreadably_resolves_nothing_and_restarts_the_sweep(
    fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    deep = head(fake, "alice")
    chatter(fake, 450)
    handle = fake.handle
    faults = iter([None, b"not json", b'{"ok": true, "has_more": false}'])

    def unreadable(request: httpx.Request) -> httpx.Response:
        fault = next(faults, None) if request.url.path.endswith("conversations.history") else None
        response = handle(request)
        return response if fault is None else httpx.Response(200, content=fault)

    monkeypatch.setattr(fake, "handle", unreadable)
    async with polling(fake, config) as (hub, virtual):
        wait = hub.admit((ticket(fake, deep),))
        person(fake, deep)
        await asyncio.wait_for(hub._poll(), 5)
        assert answer(wait) == ([deep], [])
    # A page that is not JSON, then one with no messages: each ends its sweep and resolves nothing.
    assert ["cursor" in page for page in virtual.params("conversations.history")] == [
        False,
        True,
        False,
        False,
        True,
        True,
    ]
    assert capsys.readouterr().err.count("wake: a poller cycle failed (JSONDecodeError)") == 1


async def test_a_head_that_joins_a_sweep_late_is_judged_only_by_the_next(fake: FakeSlack, config: Config) -> None:
    deep = head(fake, "alice")
    chatter(fake, 150)
    late = head(fake, "alice")
    chatter(fake, 300)
    async with polling(fake, config) as (hub, _):
        hub.admit((ticket(fake, deep),))
        await hub.cycle()
        joined = hub.admit((ticket(fake, late),))
        fake.messages[late]["metadata"] = work("alice", "merged")
        await cycles(hub, 2)
        assert answer(joined) is None and hub.board.sweep is None
        await cycles(hub, 2)
        assert answer(joined) == ([], [late])


async def test_a_wait_stops_checking_tickets_at_the_first_refused(
    woken: Server, fake: FakeSlack, monkeypatch: pytest.MonkeyPatch
) -> None:
    head(fake, "alice")
    good = list((await watch(woken)).values())
    read: list[str] = []
    digest = keys.digest

    def counted(directory: Path, label: str) -> str | None:
        read.append(label)
        return digest(directory, label)

    monkeypatch.setattr(keys, "digest", counted)
    forged = good[0].rpartition(":")[0] + ":" + "A" * 22
    response = await wake(woken, [forged, *good])
    assert (response.status_code, read) == (403, ["alice"])


async def test_a_close_wins_over_a_body_that_ends_with_it(woken: Server) -> None:
    hub = hub_of(woken)
    exchange = Exchange(b"not json")

    async def closing() -> Message:
        hub._closing = True
        hub._closed.set()
        return await exchange.receive()

    await hub.serve(scope(content_length="8"), closing, exchange.send)
    assert exchange.status == 503


async def test_a_sweep_ends_once_no_head_it_was_for_is_watched(fake: FakeSlack, config: Config) -> None:
    deep = head(fake, "alice")
    chatter(fake, 450)
    near = head(fake, "alice")
    async with polling(fake, config) as (hub, virtual):
        gone_away = hub.admit((ticket(fake, deep),))
        await hub.cycle()
        gone_away.future.cancel()
        hub.waits.clear()
        hub.admit((ticket(fake, near),))
        await hub.cycle()
    assert ["cursor" in page for page in virtual.params("conversations.history")] == [False, False]


async def test_a_sweep_ends_with_its_last_wait_though_the_poller_sleeps_on(fake: FakeSlack, config: Config) -> None:
    deep = head(fake, "alice")
    chatter(fake, 450)
    async with polling(fake, config) as (hub, virtual):
        left = hub.admit((ticket(fake, deep),))
        await hub.cycle()
        left.future.cancel()
        hub.waits.clear()
        virtual.now += 110
        hub.admit((ticket(fake, deep),))
        await hub.cycle()
    assert ["cursor" in page for page in virtual.params("conversations.history")] == [False, False]


async def test_a_page_with_a_malformed_row_changes_nothing(
    fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = head(fake, "alice")
    chatter(fake, 1)
    history = fake._handlers["conversations.history"]

    def malformed(params: dict[str, Any]) -> dict[str, Any]:
        data = history(params)
        return {
            **data,
            "messages": [{k: v for k, v in m.items() if m["ts"] != mine or k != "ts"} for m in data["messages"]],
        }

    monkeypatch.setitem(fake._handlers, "conversations.history", malformed)
    async with polling(fake, config) as (hub, _):
        wait = hub.admit((ticket(fake, mine),))
        await hub.cycle()
        assert answer(wait) is None and hub.board.sweep is None and not hub.board.entries[mine].seen


async def test_an_unreadable_thread_holds_back_neither_the_sweep_nor_other_threads(
    fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    deep = head(fake, "alice")
    chatter(fake, 450)
    near = head(fake, "alice")
    handle = fake.handle

    def unreadable(request: httpx.Request) -> httpx.Response:
        response = handle(request)
        if request.url.path.endswith("conversations.replies") and request.url.params["ts"] == near:
            return httpx.Response(200, content=b"not json")
        return response

    monkeypatch.setattr(fake, "handle", unreadable)
    async with polling(fake, config) as (hub, _):
        stuck = hub.admit((ticket(fake, near),))
        ours(fake, update("alice", "note", near), thread_ts=near)
        heard = hub.admit((ticket(fake, deep),))
        person(fake, deep)
        polling_task = asyncio.ensure_future(hub._poll())
        try:
            await asyncio.wait_for(asyncio.shield(heard.future), 5)
        finally:
            polling_task.cancel()
            await asyncio.gather(polling_task, return_exceptions=True)
        assert answer(heard) == ([deep], []) and answer(stuck) is None


async def test_a_thread_read_with_a_malformed_row_covers_nothing(
    fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = head(fake, "alice")
    asked = person(fake, mine)
    ours(fake, update("alice", "answer", mine), thread_ts=mine)
    replies = fake._handlers["conversations.replies"]

    def malformed(params: dict[str, Any]) -> dict[str, Any]:
        data = replies(params)
        return {
            **data,
            "messages": [{k: v for k, v in m.items() if m["ts"] != asked or k != "ts"} for m in data["messages"]],
        }

    async with polling(fake, config) as (hub, _):
        wait = hub.admit((ticket(fake, mine, cursor=mine),))
        monkeypatch.setitem(fake._handlers, "conversations.replies", malformed)
        await cycles(hub, 1)
        assert answer(wait) is None
        monkeypatch.setitem(fake._handlers, "conversations.replies", replies)
        await cycles(hub, 1)
        assert answer(wait) == ([mine], [])
