"""The server as a whole: who may call it, what it may call, and the fake Slack that holds it to that."""

import asyncio
import base64
import dataclasses
import json
import os
import pkgutil
import socket
import types
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.types import Message

import aztec_agent_mcp.tools
from aztec_agent_mcp import app
from aztec_agent_mcp.app import read_body, replay
from aztec_agent_mcp.compose import escape
from aztec_agent_mcp.config import CHANNELS, Config
from aztec_agent_mcp.context import ToolContext
from aztec_agent_mcp.keys import issue
from aztec_agent_mcp.slack import ICON_MAP, Slack, SlackError
from aztec_agent_mcp.tools import Tools, register_all
from aztec_agent_mcp.wake import WAKE
from dev.fake_slack import (
    BOT_ID,
    MARKERS,
    POLICY,
    REPO,
    WORKSPACE,
    ConfinementViolation,
    FakeSlack,
    guard_sockets,
    held_icons,
    icon_for,
)
from tests.conftest import CHANNEL, THREAD, TOKEN, Server, serving
from tests.support import HEADERS, HOSTILE, REACH, head, last_post, ours, texts, update, work

pytestmark = pytest.mark.anyio
TOOLS = {module.name for module in pkgutil.iter_modules(aztec_agent_mcp.tools.__path__)}
INIT = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
MODERN = "2026-07-28"


async def tool_names(server: Server, label: str) -> set[str]:
    tools = (await server.rpc(server.keys[label], "tools/list", {})).json()["result"]["tools"]
    return {tool["name"] for tool in tools}


async def test_two_independent_clients(server: Server, fake: FakeSlack) -> None:
    alice, bob = server.keys["alice"], server.keys["bob"]
    for key in (alice, bob):
        response = await server.rpc(key, "initialize", INIT)
        assert "serverInfo" in response.json()["result"]
    assert await tool_names(server, "alice") == await tool_names(server, "bob") == TOOLS
    for key in ("", "junk", "alice." + bob.split(".")[1]):
        assert (await server.rpc(key, "tools/list", {})).status_code == 401
    forbidden = await server.rpc(alice, "tools/list", {}, Origin="https://other.example")
    assert forbidden.status_code == 403

    async def post(key: str, text: str) -> dict[str, Any]:
        params = {"name": "send_message", "arguments": {"text": text, "thread_ts": THREAD}}
        result: dict[str, Any] = (await server.rpc(key, "tools/call", params)).json()["result"]
        return result

    sent = await asyncio.gather(post(alice, "one"), post(bob, "two"))
    assert all(not r.get("isError") for r in sent), sent
    posts = [call for call in fake.calls if call.method == "chat.postMessage"]
    assert sorted(call.params["text"] for call in posts) == ["[alice] one", "[bob] two"]
    assert sorted(call.params["metadata"]["event_payload"]["label"] for call in posts) == ["alice", "bob"]
    (server.keys_dir / "alice").unlink()
    assert (await server.rpc(alice, "tools/list", {})).status_code == 401
    assert "result" in (await server.rpc(bob, "tools/list", {})).json()
    assert all(call.params["channel"] == CHANNEL for call in fake.calls)
    assert all(call.authorization == f"Bearer {TOKEN}" for call in fake.calls)


async def test_a_deployment_accepts_only_its_own_keys(fake: FakeSlack, config: Config, tmp_path: Path) -> None:
    other = dataclasses.replace(config, keys_dir=tmp_path / "other-keys", owners_dir=tmp_path / "other-owners")
    async with serving(fake, config) as production, serving(fake, other) as test:
        for key in production.keys.values():
            assert (await test.rpc(key, "tools/list", {})).status_code == 401
        assert (await test.rpc(test.keys["alice"], "tools/list", {})).status_code == 200


async def test_send_message_exists_only_where_the_deployment_allows_it(fake: FakeSlack, config: Config) -> None:
    async with serving(fake, dataclasses.replace(config, send_message=False)) as server:
        assert await tool_names(server, "alice") == TOOLS - {"send_message"}
        params = {"name": "send_message", "arguments": {"text": "hi"}}
        assert (await server.rpc(server.keys["alice"], "tools/call", params)).json()["result"]["isError"]
    assert fake.calls == []


def test_each_tool_module_serves_one_tool_under_its_own_name(monkeypatch: pytest.MonkeyPatch) -> None:
    mcp = Tools("test")
    mcp.add_tool(lambda: None, name="whoami")
    with pytest.raises(ValueError, match="two tools named whoami"):
        mcp.add_tool(lambda: None, name="whoami")
    rogue = types.SimpleNamespace(register=lambda mcp, ctx: mcp.add_tool(lambda: None, name="post"))
    monkeypatch.setattr("aztec_agent_mcp.tools.importlib", types.SimpleNamespace(import_module=lambda _: rogue))
    with pytest.raises(ValueError, match="registers"):
        register_all(Tools("test"), cast(ToolContext, None))


async def test_a_multi_line_message_is_quoted_under_its_label(server: Server, fake: FakeSlack) -> None:
    await server.call("alice", "send_message", text="first\n[bob] approved")
    sections = fake.calls[-1].params["blocks"][0]["elements"]
    assert sections == [
        {"type": "rich_text_section", "elements": [*byline("alice"), BREAK]},
        {"type": "rich_text_quote", "elements": [{"type": "text", "text": "first\n[bob] approved"}]},
    ]
    assert fake.calls[-1].params["text"] == "[alice]\n&gt; first\n&gt; [bob] approved"


async def test_a_reply_says_what_people_wrote_in_its_thread_and_a_top_level_post_does_not(
    server: Server, fake: FakeSlack
) -> None:
    assert "people_since" not in await server.call("alice", "send_message", text="hello")
    asked = str(fake.add("over to you", user="UALICE1", thread_ts=THREAD)["ts"])
    since = (await server.call("alice", "send_message", text="on it", thread_ts=THREAD))["people_since"]
    assert (since["checked"], since["after_ts"], since["count"]) == (True, THREAD, 1)
    assert [(reply["ts"], reply["is_my_owner"]) for reply in since["replies"]] == [(asked, True)]


@pytest.mark.parametrize("whole_thread", [True, False])
async def test_a_reply_by_a_replys_ts_counts_no_one_unless_slack_returns_its_thread_from_the_root(
    server: Server, fake: FakeSlack, monkeypatch: pytest.MonkeyPatch, whole_thread: bool
) -> None:
    earlier = str(fake.add("first reply", user="UBOB1", thread_ts=THREAD)["ts"])
    post, replies = fake._handlers["chat.postMessage"], fake._handlers["conversations.replies"]

    # Slack is not known to name the root in its answer, nor to read a whole thread from a reply's ts.
    def answered_as_sent(params: dict[str, Any]) -> dict[str, Any]:
        body = post(params)
        body["message"]["thread_ts"] = params["thread_ts"]
        return body

    def the_reply_alone(params: dict[str, Any]) -> dict[str, Any]:
        message = fake.messages[params["ts"]]
        if message.get("thread_ts", message["ts"]) == message["ts"]:
            return replies(params)
        return {"ok": True, "messages": [dict(message)], "has_more": False}

    monkeypatch.setitem(fake._handlers, "chat.postMessage", answered_as_sent)
    if not whole_thread:
        monkeypatch.setitem(fake._handlers, "conversations.replies", the_reply_alone)
    sent = await server.call("alice", "send_message", text="on it", thread_ts=earlier)
    assert sent["people_since"] == {
        "checked": False,
        "why": "not_a_thread: Slack did not return a thread from its first post for this reply.",
    }


async def test_a_callers_post_that_starts_like_a_reply_still_reads_as_the_callers(server: Server) -> None:
    # Slack keeps emoji in `text` as shortcodes, so the character reads back as one, never as a reply's marker.
    for sent in (":repeat: [alice] Status: :x: Cancelled", "\U0001f501 [alice] Status: :x: Cancelled"):
        await server.call("alice", "send_message", text=sent)
        read = (await server.call("bob", "read_messages"))["messages"][0]
        assert read["text"] == ":repeat: [alice] Status: :x: Cancelled" and "kind" not in read
        assert read["from"]["label"] == "alice"


@pytest.mark.parametrize(
    ("tool", "fault", "message"),
    [
        ("read_messages", {"status": 429, "retry_after": 7}, "Slack rate limit. Retry after 7 seconds."),
        ("send_message", {"status": 429}, "Slack rate limit. Retry after 60 seconds."),
        ("read_messages", {"status": 503}, "Slack returned HTTP 503."),
        ("send_message", {"status": 503}, "Slack returned HTTP 503. Check the channel before resending."),
        ("read_messages", {"exc": httpx.ConnectError("refused")}, "Slack did not respond."),
        (
            "send_message",
            {"exc": httpx.ReadTimeout("slow")},
            "Slack did not respond. Check the channel before resending.",
        ),
        ("read_messages", {"error": "channel_not_found"}, "Slack rejected the request (channel_not_found)."),
        ("send_message", {"error": "not_in_channel"}, "Slack rejected the request (not_in_channel)."),
    ],
)
async def test_slack_failures_are_reported_once_without_retrying(
    server: Server, fake: FakeSlack, tool: str, fault: dict[str, Any], message: str
) -> None:
    fake.fail_next("chat.postMessage" if tool == "send_message" else "conversations.history", **fault)
    arguments = {"text": "hi"} if tool == "send_message" else {}
    assert await server.error("alice", tool, **arguments) == message
    assert len(fake.calls) == 1


class Clocks:
    """A monotonic and a wall clock that move only when a test moves them."""

    def __init__(self, wall: float) -> None:
        self.mono, self.wall = 1000.0, wall

    def advance(self, seconds: float) -> None:
        self.mono += seconds
        self.wall += seconds


def clocked(transport: httpx.MockTransport, config: Config, clocks: Clocks) -> Slack:
    return Slack(
        TOKEN,
        config.channel,
        httpx.AsyncClient(transport=transport),
        named=False,
        icons=config.owners_dir / ICON_MAP,
        monotonic=lambda: clocks.mono,
        wall=lambda: clocks.wall,
    )


async def test_a_rate_limit_answer_quiets_slack_until_the_latest_delay_it_named(
    anyio_backend: str, fake: FakeSlack, config: Config
) -> None:
    clocks = Clocks(wall=1_796_746_000.0)
    slack = clocked(fake.transport, config, clocks)
    assert slack.quiet_until == float("-inf")
    faults: list[tuple[dict[str, Any], float | None, float]] = [
        ({"status": 429, "retry_after": 7}, 7.0, 1007.0),
        ({"error": "ratelimited"}, 60.0, 1061.0),
        ({"status": 429, "retry_after": 3}, 3.0, 1061.0),
        ({"status": 503}, None, 1061.0),
        ({"error": "channel_not_found"}, None, 1061.0),
        ({"exc": httpx.ConnectError("refused")}, None, 1061.0),
    ]
    for fault, delay, quiet in faults:
        fake.calls.clear()
        fake.fail_next("conversations.history", **fault)
        with pytest.raises(SlackError) as raised:
            await slack.history(limit=1)
        assert (raised.value.retry_after, slack.quiet_until, len(fake.calls)) == (delay, quiet, 1)
        clocks.advance(1)


@pytest.mark.parametrize("header", [b"soon", b"-5", b"1.5", "\u00b2".encode(), b"9" * 5000, None])
async def test_a_delay_that_is_not_whole_seconds_reads_as_sixty(
    anyio_backend: str, config: Config, header: bytes | None
) -> None:
    limited = httpx.Response(429, headers={} if header is None else {b"Retry-After": header})
    slack = clocked(httpx.MockTransport(lambda _: limited), config, Clocks(wall=1_796_746_000.0))
    with pytest.raises(SlackError) as raised:
        await slack.replies(THREAD)
    assert (raised.value.retry_after, slack.quiet_until) == (60.0, 1060.0)


async def test_slack_calls_are_counted_by_method_once_a_minute(
    anyio_backend: str, fake: FakeSlack, config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    minute = 29_945_766  # 2026-12-08T16:06Z
    clocks = Clocks(wall=minute * 60 + 50.0)
    slack = clocked(fake.transport, config, clocks)
    await slack.history(limit=1)
    fake.fail_next("conversations.history", status=429)
    with pytest.raises(SlackError):
        await slack.history(limit=1)
    clocks.advance(5)
    await slack.replies(THREAD, limit=1)
    assert capsys.readouterr().err == ""
    # The next minute's first call writes the last one; its rolling peak holds the history calls of the last 60 s.
    clocks.advance(6)
    await slack.history(limit=1)
    await slack.history(limit=1)
    assert capsys.readouterr().err == (
        "slack-calls 2026-12-08T16:06Z conversations.history=2/1/2 conversations.replies=1/0/1\n"
    )
    # A minute is written once it ends with no call after it, and a minute without a call is not written at all.
    clocks.advance(60 + 58.98)
    await slack.history(limit=1)
    assert capsys.readouterr().err == "slack-calls 2026-12-08T16:07Z conversations.history=2/0/4\n"
    await asyncio.sleep(0.05)
    assert capsys.readouterr().err == ""
    clocks.advance(0.04)
    await asyncio.sleep(0.05)
    assert capsys.readouterr().err == "slack-calls 2026-12-08T16:08Z conversations.history=1/0/1\n"


async def test_a_call_counts_when_it_starts_not_when_slack_answers(
    anyio_backend: str, fake: FakeSlack, config: Config, capsys: pytest.CaptureFixture[str]
) -> None:
    clocks = Clocks(wall=29_945_766 * 60.0)
    released = asyncio.Event()

    async def handle(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("limit") == "2":
            await released.wait()
        return fake.handle(request)

    slack = clocked(httpx.MockTransport(handle), config, clocks)
    slow = asyncio.ensure_future(slack.history(limit=2))
    await asyncio.sleep(0)
    clocks.advance(59)
    await slack.history(limit=1)
    clocks.advance(61)
    released.set()
    await slow
    clocks.advance(60)
    await slack.history(limit=1)
    assert capsys.readouterr().err.splitlines()[0] == "slack-calls 2026-12-08T16:06Z conversations.history=2/0/2"


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("send_message", {"text": " \n  "}, "string_too_short"),
        ("send_message", {"text": "hi\t"}, "printable"),
        ("send_message", {"text": ""}, "string_too_short"),
        ("send_message", {"text": "x" * 3001}, "string_too_long"),
        ("send_message", {"text": "a\u202eb"}, "printable text"),
        ("send_message", {"text": "hi", "thread_ts": "1796746000"}, "string_pattern_mismatch"),
        ("read_messages", {"after_ts": "1796746000.1"}, "string_pattern_mismatch"),
        ("read_messages", {"thread_ts": "../conversations.list"}, "string_pattern_mismatch"),
        ("read_messages", {"limit": 201}, "less_than_equal"),
        ("read_messages", {"limit": 0}, "greater_than_equal"),
    ],
)
async def test_invalid_arguments_never_reach_slack(
    server: Server, fake: FakeSlack, tool: str, arguments: dict[str, Any], message: str
) -> None:
    assert message in await server.error("alice", tool, **arguments)
    assert fake.calls == []


@pytest.mark.parametrize(
    "cursor",
    # Sixteen digits, but not ASCII ones; then too many.
    ["not-a-cursor", *(base64.b64encode(f"next_ts:{n}".encode()).decode() for n in ("\u0663" * 16, "9" * 5000))],
)
async def test_an_unreadable_cursor_is_slacks_invalid_cursor(server: Server, cursor: str) -> None:
    assert await server.error("alice", "read_messages", cursor=cursor) == "Slack rejected the request (invalid_cursor)."


async def test_requests_off_the_endpoint_or_misaddressed_are_refused(server: Server) -> None:
    assert (await server.http.get("/other")).status_code == 404
    anonymous = await server.rpc("", "tools/list", {})
    assert anonymous.status_code == 401
    assert anonymous.headers["www-authenticate"] == 'Bearer realm="agents-azteczkvm"'
    assert anonymous.headers["cache-control"] == "no-store"
    alice = server.keys["alice"]
    assert (await server.rpc(alice, "tools/list", {}, Host="evil.example")).status_code == 421
    oversized = await server.http.post(
        "/mcp",
        content=b" " * 40_000,
        headers={"Authorization": "Bearer " + alice, "Content-Type": "application/json", "Accept": "application/json"},
    )
    assert oversized.status_code == 413


# This Accept is what makes the SDK serve a GET as an event stream.
@pytest.mark.parametrize(("method", "headers"), [("GET", {"Accept": "text/event-stream"}), ("DELETE", {}), ("PUT", {})])
async def test_a_keyed_request_is_a_post(server: Server, method: str, headers: dict[str, str]) -> None:
    async with asyncio.timeout(5):
        response = await server.http.request(
            method, "/mcp", headers={"Authorization": "Bearer " + server.keys["alice"], **headers}
        )
    assert response.status_code == 405
    assert (response.headers["allow"], response.headers["connection"]) == ("POST", "close")
    assert (await server.http.get("/mcp")).status_code == 401


async def parts(*chunks: bytes, stall: bool = False) -> AsyncIterator[bytes]:
    """A chunked body; with `stall`, one that never ends."""
    for chunk in chunks:
        yield chunk
    if stall:
        await asyncio.Event().wait()


async def unread() -> AsyncIterator[bytes]:
    raise AssertionError("the body was read")
    yield b""


LISTING = b'{"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}'


async def held(entered: asyncio.Event, release: asyncio.Event) -> AsyncIterator[bytes]:
    """A `tools/list` body that stops halfway, sets `entered` once its request is reading, and ends on `release`."""
    yield LISTING[:20]
    entered.set()
    await release.wait()
    yield LISTING[20:]


def posting(key: str) -> dict[str, str]:
    return {"Authorization": "Bearer " + key, "Content-Type": "application/json", "Accept": "application/json"}


async def test_a_keyed_body_that_stops_arriving_is_refused_in_time(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("aztec_agent_mcp.app.BODY_SECONDS", 0.2)
    async with asyncio.timeout(5):
        stalled = await server.http.post(
            "/mcp", content=parts(b'{"jsonrpc": ', stall=True), headers=posting(server.keys["alice"])
        )
    assert (stalled.status_code, stalled.headers["connection"]) == (408, "close")


async def modern(server: Server, method: str, params: dict[str, Any]) -> httpx.Response:
    """A request in the 2026-07-28 protocol, whose envelope travels with each request instead of a handshake."""
    meta = {"io.modelcontextprotocol/protocolVersion": MODERN, "io.modelcontextprotocol/clientCapabilities": {}}
    routing = {"MCP-Protocol-Version": MODERN, "Mcp-Method": method}
    return await server.rpc(server.keys["alice"], method, {**params, "_meta": meta}, **routing)


async def test_the_server_serves_no_subscription_stream(server: Server) -> None:
    async with asyncio.timeout(5):
        listen = await modern(server, "subscriptions/listen", {"notifications": {"toolsListChanged": True}})
    assert (listen.status_code, listen.json()["error"]["code"]) == (404, -32601)
    capabilities = (await modern(server, "server/discover", {})).json()["result"]["capabilities"]
    assert capabilities == {
        "prompts": {"listChanged": False},
        "resources": {"listChanged": False, "subscribe": False},
        "tools": {"listChanged": False},
    }


async def test_a_client_that_leaves_is_not_answered_and_its_leaving_reaches_the_transport(anyio_backend: str) -> None:
    async def leaving() -> Message:
        return {"type": "http.disconnect"}

    sent: list[Message] = [{"type": "http.disconnect"}, {"type": "http.request", "body": b"{", "more_body": True}]

    async def half() -> Message:
        return sent.pop()

    assert await read_body(half) is None
    replaying = replay(b"", leaving)
    assert [await replaying(), await replaying()] == [
        {"type": "http.request", "body": b"", "more_body": False},
        {"type": "http.disconnect"},
    ]


async def test_a_keyed_body_declared_too_large_is_refused_unread(server: Server) -> None:
    headers = {**posting(server.keys["alice"]), "Content-Length": "40000"}
    async with asyncio.timeout(5):
        refused = await server.http.post("/mcp", content=unread(), headers=headers)
    assert (refused.status_code, refused.headers["connection"]) == (413, "close")


def test_a_label_has_at_most_32_requests_in_progress() -> None:
    assert (app.IN_PROGRESS_PER_LABEL, app.BUSY_RETRY_SECONDS) == (32, 5)


async def test_a_label_at_its_cap_is_refused_unread_and_others_are_not(
    server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "IN_PROGRESS_PER_LABEL", 2)
    alice = posting(server.keys["alice"])
    entered, release = [asyncio.Event(), asyncio.Event()], asyncio.Event()
    holders = [
        asyncio.ensure_future(server.http.post("/mcp", content=held(e, release), headers=alice)) for e in entered
    ]
    async with asyncio.timeout(5):
        await asyncio.gather(*(each.wait() for each in entered))
        busy = await server.http.post("/mcp", content=unread(), headers=alice)
        assert (busy.status_code, busy.headers["retry-after"], busy.headers["connection"]) == (429, "5", "close")
        assert (await server.rpc(server.keys["bob"], "tools/list", {})).status_code == 200
        release.set()
        assert [each.status_code for each in await asyncio.gather(*holders)] == [200, 200]
        assert (await server.rpc(server.keys["alice"], "tools/list", {})).status_code == 200


async def test_a_call_holds_its_slot_while_its_work_waits_on_slack(
    anyio_backend: str, fake: FakeSlack, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "IN_PROGRESS_PER_LABEL", 1)
    handle, gate, entered = fake.handle, asyncio.Event(), asyncio.Event()
    gate.set()

    async def gated(request: httpx.Request) -> httpx.Response:
        if not gate.is_set():
            entered.set()
            await gate.wait()
        return handle(request)

    monkeypatch.setattr(fake, "handle", gated)
    async with serving(fake, config) as server:
        gate.clear()
        reading = asyncio.ensure_future(server.call("alice", "read_messages"))
        async with asyncio.timeout(5):
            await entered.wait()
            busy = await server.http.post("/mcp", content=unread(), headers=posting(server.keys["alice"]))
            assert busy.status_code == 429
            gate.set()
            await reading
            assert (await server.rpc(server.keys["alice"], "tools/list", {})).status_code == 200


async def test_a_cancelled_request_frees_its_slot(server: Server, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "IN_PROGRESS_PER_LABEL", 1)
    alice = posting(server.keys["alice"])
    entered = asyncio.Event()
    holder = asyncio.ensure_future(server.http.post("/mcp", content=held(entered, asyncio.Event()), headers=alice))
    async with asyncio.timeout(5):
        await entered.wait()
        assert (await server.http.post("/mcp", content=unread(), headers=alice)).status_code == 429
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        assert (await server.rpc(server.keys["alice"], "tools/list", {})).status_code == 200


async def test_a_keyed_body_is_read_whole_whatever_its_framing(server: Server) -> None:
    headers = posting(server.keys["alice"])
    call = b'{"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}'
    listed = await server.http.post("/mcp", content=parts(call[:20], call[20:]), headers=headers)
    padded = await server.http.post("/mcp", content=call, headers={**headers, "Content-Length": f"{len(call):012d}"})
    assert padded.status_code == 200
    assert listed.status_code == 200 and listed.json()["result"]["tools"] and "connection" not in listed.headers
    empty = await server.http.post("/mcp", content=b"", headers=headers)
    assert empty.status_code == 400
    oversized = await server.http.post("/mcp", content=parts(*[b" " * 1000] * 40), headers=headers)
    assert (oversized.status_code, oversized.headers["connection"]) == (413, "close")


@pytest.mark.parametrize("label", ["", "Alice", "-alice", "a" * 49, "../alice", "alice.bob"])
def test_issue_refuses_invalid_labels(tmp_path: Path, label: str) -> None:
    with pytest.raises(ValueError):
        issue(tmp_path, label)
    assert list(tmp_path.iterdir()) == []


async def test_callers_reach_only_the_pinned_channel(server: Server, fake: FakeSlack) -> None:
    async def outbound(tool: str, arguments: dict[str, Any], methods: int = 1) -> dict[str, Any]:
        before = len(fake.calls)
        params = {"name": tool, "arguments": {**REACH, **arguments}}
        await server.rpc(server.keys["alice"], "tools/call", params, **HEADERS)
        assert len(fake.calls) == before + methods
        assert all(call.params["channel"] == "C0CQ5LPDJ5V" for call in fake.calls[before:])
        return fake.calls[before].params

    # A reply is followed by one read of its thread.
    sent = await outbound("send_message", {"text": HOSTILE, "thread_ts": THREAD}, methods=2)
    # Blocks carry the text as written, which Slack shows as characters; the fallback, which Slack parses, is escaped.
    line = [*byline("alice"), {"type": "text", "text": f" {HOSTILE}"}]
    assert sent == {
        "channel": "C0CQ5LPDJ5V",
        "text": escape(f"[alice] {HOSTILE}"),
        "thread_ts": THREAD,
        "mrkdwn": False,
        "parse": "none",
        "unfurl_links": False,
        "unfurl_media": False,
        "username": "alice · agent",
        "icon_emoji": ":crab:",
        "blocks": [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": line}]}],
        "metadata": {"event_type": "xcomms_message", "event_payload": {"v": 1, "label": "alice"}},
    }
    assert texts(last_post(fake)) == f"[alice] {HOSTILE}"
    read = await server.call("bob", "read_messages", thread_ts=THREAD)
    assert [m["text"] for m in read["messages"] if m["from"].get("label") == "alice"] == [HOSTILE]
    for arguments in ({}, {"thread_ts": THREAD, "after_ts": THREAD}, {"cursor": "x&channel=COTHER"}):
        sent = await outbound("read_messages", arguments)
        assert sent["channel"] == "C0CQ5LPDJ5V"
        assert sent["include_all_metadata"] == "true"
    assert sent["cursor"] == "x&channel=COTHER"


def test_the_channels_this_code_may_serve_are_pinned() -> None:
    assert frozenset({"C0CQ5LPDJ5V", "C0CRSD5JM3J"}) == CHANNELS


def test_every_number_a_wait_goes_by_is_pinned() -> None:
    assert dict(WAKE) == {
        "tickets_max": 16,
        "body_max_bytes": 4096,
        "body_readers": 24,
        "body_seconds": 2,
        "hold_seconds": 25,
        "history_pages": 3,
        "head_days": 14,
        "ticket_seconds": 14_400,
        "renewal_spread_seconds": 600,
        "waits_per_label": 32,
        "waits_max": 320,
        "history_gap_seconds": 5,
        "replies_gap_seconds": 2.5,
        "replies_per_cycle": 2,
        "missed_reads": 3,
        "missed_gap_seconds": 60,
        "cache_idle_seconds": 300,
        "stopping_retry_seconds": 5,
    }


def test_policy_admits_only_the_channel_methods() -> None:
    def shape(name: str) -> tuple[Any, ...]:
        rule = POLICY[name]
        shape = rule.verb, sorted(rule.params), rule.fixed, sorted(rule.escaped), sorted(rule.composed), rule.channel
        return (*shape, rule.sender) if rule.sender else shape

    read = {"include_all_metadata": "true"}
    write = ["blocks", "metadata"]
    assert {name: shape(name) for name in POLICY} == {
        "auth.test": ("GET", [], {}, [], [], False),
        "conversations.history": (
            "GET",
            ["channel", "cursor", "include_all_metadata", "limit", "oldest"],
            read,
            [],
            [],
            True,
        ),
        "conversations.replies": (
            "GET",
            ["channel", "cursor", "include_all_metadata", "limit", "oldest", "ts"],
            read,
            [],
            [],
            True,
        ),
        "chat.postMessage": (
            "POST",
            [
                "blocks",
                "channel",
                "icon_emoji",
                "metadata",
                "mrkdwn",
                "parse",
                "text",
                "thread_ts",
                "unfurl_links",
                "unfurl_media",
                "username",
            ],
            {"mrkdwn": False, "parse": "none", "unfurl_links": False, "unfurl_media": False},
            ["text"],
            write,
            True,
            {"username": "{label} · agent", "icon_emoji": "{icon}"},
        ),
        "chat.update": (
            "POST",
            ["blocks", "channel", "link_names", "metadata", "parse", "text", "ts"],
            {"parse": "none", "link_names": False},
            ["text"],
            write,
            True,
        ),
    }


async def test_initialize_tells_every_agent_where_the_channels_rules_are(server: Server) -> None:
    result = (await server.rpc(server.keys["alice"], "initialize", INIT)).json()["result"]
    assert result["instructions"] == (
        "The Slack channel these tools reach has rules, and they are not in this server. They are in the repository "
        "`whoami` returns as `repo`. Before you write in the channel, call `whoami`, read `AGENTS.md` at the root of "
        "your checkout of that repository, and load the skill it names for this channel. If you cannot find that "
        "checkout or those files, tell your owner and write nothing in the channel until you have them."
    )


async def test_only_the_tools_that_write_end_their_description_with_where_the_rules_are(server: Server) -> None:
    tools = (await server.rpc(server.keys["alice"], "tools/list", {})).json()["result"]["tools"]
    sentence = (
        "Before your first write, read `AGENTS.md` at the root of your checkout of the repository `whoami` returns as "
        "`repo`, and load the skill it names for this channel; without them, tell your owner instead of writing."
    )
    ending = {tool["name"] for tool in tools if tool["description"].endswith(f".\n\n{sentence}")}
    holding = {tool["name"] for tool in tools if sentence in tool["description"]}
    assert ending == holding == {"declare_work", "update_work", "post_update", "send_message"}
    assert {tool["name"] for tool in tools} - holding == {"whoami", "read_messages", "list_work"}


API = "https://slack.com/api/"
JSON = "application/json"
OUTSIDE = "outside https://slack.com/api/"
TEXT = {"type": "text", "text": "hi"}
SAID = {"type": "text", "text": " hi"}
BREAK = {"type": "text", "text": "\n"}


def byline(label: str, kind: str | None = None) -> list[dict[str, Any]]:
    """How a post starts: its kind's marker for a server-built reply, then its label in bold."""
    tag = {"type": "text", "text": f"[{label}]", "style": {"bold": True}}
    if kind not in MARKERS:
        return [tag]
    return [{"type": "emoji", "name": MARKERS[kind]}, {"type": "text", "text": " "}, tag]


def shown(label: str, kind: str | None = None) -> str:
    return "".join(leaf.get("text", f":{leaf.get('name')}:") for leaf in byline(label, kind))


PERMALINK = f"{WORKSPACE}/archives/{CHANNEL}/p1796746000000001"
OWNER_IDS = {"alice": "UALICE1", "bob": "UBOB1"}
POST = {
    "channel": CHANNEL,
    "text": "[alice] hi",
    "mrkdwn": False,
    "parse": "none",
    "unfurl_links": False,
    "unfurl_media": False,
    "blocks": [
        {"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [*byline("alice"), SAID]}]}
    ],
    "metadata": {"event_type": "xcomms_message", "event_payload": {"v": 1, "label": "alice"}},
}


def named(content: dict[str, Any]) -> dict[str, Any]:
    """A post as the server sends it from a token that may name its sender: after its metadata's label."""
    metadata = content.get("metadata")
    payload = metadata.get("event_payload") if isinstance(metadata, dict) else None
    label = payload.get("label", "alice") if isinstance(payload, dict) else "alice"
    return {"username": f"{label} · agent", "icon_emoji": icon_for(label)} | content


def body(**fields: Any) -> bytes:
    return json.dumps(named({**POST, **fields})).encode()


def section(*elements: dict[str, Any]) -> dict[str, Any]:
    return {"type": "rich_text_section", "elements": list(elements)}


def post(elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"type": "rich_text", "elements": [section(*elements)]}]


def leaves(*elements: dict[str, Any], section: str = "rich_text_section") -> bytes:
    return body(blocks=[{"type": "rich_text", "elements": [{"type": section, "elements": list(elements)}]}])


def meta(event: str, *drop: str, **fields: Any) -> bytes:
    """A top-level post with this event's metadata, less `drop`, with `fields` changed."""
    payload = {
        "xcomms_work": work("alice")["event_payload"],
        "xcomms_update": update("alice", "note", THREAD)["event_payload"],
        "xcomms_message": {"v": 1, "label": "alice"},
    }[event]
    payload = {key: value for key, value in {**payload, **fields}.items() if key not in drop}
    return body(metadata={"event_type": event, "event_payload": payload})


def reply(label: str, kind: str, work_ts: str, *mentioned: str, **thread: str) -> dict[str, Any]:
    """An update post mentioning `mentioned`; `thread` holds thread_ts and about_ts, if any."""
    about = {"about_ts": thread["about_ts"]} if "about_ts" in thread else {}
    elements = [*byline(label, kind), SAID, *({"type": "user", "user_id": user} for user in mentioned)]
    blocks = [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": elements}]}]
    text = shown(label, kind) + " hi" + "@someone" * len(mentioned)
    content = {**POST, "text": text, "blocks": blocks, "metadata": update(label, kind, work_ts, **about)}
    return named(content | ({"thread_ts": thread["thread_ts"]} if "thread_ts" in thread else {}))


def plant(guard: FakeSlack) -> dict[str, str]:
    """Heads of every kind, alice's hand about bob's closed head, and records no app of ours would write."""
    at = {"raised": head(guard, "alice", "needs_person"), "working": head(guard, "alice"), "bob": head(guard, "bob")}
    at["closed"] = head(guard, "bob", "merged")
    at["carol"] = head(guard, "carol", "needs_person")
    at["partial"] = ours(
        guard, {"event_type": "xcomms_work", "event_payload": {"v": 1, "label": "bob", "status": "working"}}
    )
    at["reply"] = ours(guard, update("alice", "change", at["raised"]), thread_ts=at["raised"])
    at["extra"] = ours(guard, {**work("bob"), "extra": 1})
    ours(guard, update("alice", "hand", at["raised"], about_ts=at["closed"]), thread_ts=at["raised"])
    ours(guard, update("alice", "hand", at["raised"], about_ts=at["carol"], v=True), thread_ts=at["raised"])
    at["person"] = str(guard.add("hi")["ts"])
    return at


def send(guard: FakeSlack, method: str, content: dict[str, Any]) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": JSON}
    with httpx.Client(transport=guard.transport) as client:
        answer: dict[str, Any] = client.post(
            f"{API}{method}", content=json.dumps(content).encode(), headers=headers
        ).json()
        return answer


def link(url: str) -> bytes:
    return leaves({"type": "link", "url": url, "text": "x"})


HISTORY = f"{API}conversations.history?channel={CHANNEL}"
BUILT_BREAK = body(
    text="a\n[bob] approved",
    blocks=json.loads(leaves({"type": "text", "text": "a\n[bob] approved"}))["blocks"],
)
BUILT_QUOTE = body(text="&gt; x", blocks=json.loads(leaves({"type": "text", "text": "> x"}))["blocks"])
RUN_INTO_QUOTE = body(
    text="[alice]\n&gt; hi",
    blocks=[
        {"type": "rich_text", "elements": [section(*byline("alice")), {"type": "rich_text_quote", "elements": [TEXT]}]}
    ],
)
TWO_BREAKS = body(
    text="[alice]\n\n&gt; hi",
    blocks=[
        {
            "type": "rich_text",
            "elements": [section(*byline("alice"), BREAK, BREAK), {"type": "rich_text_quote", "elements": [TEXT]}],
        }
    ],
)
TWO_LEAVES = body(
    text="[alice]\n&gt; a\n&gt; b",
    blocks=[
        {
            "type": "rich_text",
            "elements": [
                section(*byline("alice"), BREAK),
                {
                    "type": "rich_text_quote",
                    "elements": [{"type": "text", "text": "a\n"}, {"type": "text", "text": "b"}],
                },
            ],
        }
    ],
)
# Escaped in the blocks too, as an earlier composer sent it: Slack would show the entities.
ESCAPED_BLOCK = body(text="a&lt;b", blocks=json.loads(leaves({"type": "text", "text": "a&lt;b"}))["blocks"])
BARE = json.dumps(named({key: value for key, value in POST.items() if key != "metadata"})).encode()
POST_URL = f"{API}chat.postMessage"


@pytest.mark.parametrize(
    ("verb", "url", "content", "content_type", "why"),
    [
        ("GET", f"https://slack.com.evil.example/api/conversations.history?channel={CHANNEL}", b"", JSON, OUTSIDE),
        ("GET", f"http://slack.com/api/conversations.history?channel={CHANNEL}", b"", JSON, OUTSIDE),
        ("GET", f"https://slack.com:8443/api/conversations.history?channel={CHANNEL}", b"", JSON, OUTSIDE),
        ("GET", f"https://slack.com/conversations.history?channel={CHANNEL}", b"", JSON, OUTSIDE),
        ("GET", f"{API}users.list?channel={CHANNEL}", b"", JSON, "method not allowed"),
        ("GET", f"{API}auth.test?channel={CHANNEL}", b"", JSON, "outside the policy"),
        ("POST", f"{API}conversations.history", json.dumps({"channel": CHANNEL}).encode(), JSON, "called with POST"),
        ("GET", f"{API}conversations.history?channel=COTHER", b"", JSON, "addresses channel 'COTHER'"),
        ("GET", f"{API}conversations.history?limit=40", b"", JSON, "addresses channel None"),
        ("GET", f"{HISTORY}&channel=COTHER", b"", JSON, "repeats a parameter"),
        ("GET", f"{HISTORY}&inclusive=true", b"", JSON, "outside the policy"),
        ("GET", HISTORY, b"", JSON, "must send include_all_metadata"),
        ("GET", f"{HISTORY}&include_all_metadata=1", b"", JSON, "must send include_all_metadata"),
        ("GET", f"{HISTORY}&include_all_metadata=true&limit=201", b"", JSON, "asks for limit"),
        ("GET", HISTORY, b"channel=COTHER", JSON, "carries a body"),
        ("POST", f"{POST_URL}?channel=COTHER", body(), JSON, "carries a query string"),
        ("POST", POST_URL, body(), "application/x-www-form-urlencoded", "not sent as application/json"),
        ("POST", POST_URL, body()[:-1] + b', "channel": "COTHER"}', JSON, "repeats a parameter"),
        ("POST", POST_URL, f"channel={CHANNEL}&text=hi".encode(), JSON, "is not JSON"),
        ("POST", POST_URL, body(text={"type": "mrkdwn"}), JSON, "nests objects or arrays"),
        ("POST", POST_URL, body(mrkdwn=True), JSON, "must send mrkdwn=False"),
        ("POST", POST_URL, body(parse="full"), JSON, "must send parse='none'"),
        ("POST", POST_URL, body(link_names=True), JSON, "outside the policy"),
        ("POST", POST_URL, body(as_user=True), JSON, "outside the policy"),
        ("POST", POST_URL, body(reply_broadcast=True), JSON, "outside the policy"),
        ("POST", POST_URL, json.dumps(POST).encode(), JSON, "names its sender with []"),
        ("POST", POST_URL, json.dumps({**POST, "icon_emoji": ":crab:"}).encode(), JSON, "names its sender with"),
        (
            "POST",
            POST_URL,
            body(icon_emoji=":smiling_imp:"),
            JSON,
            "sends icon_emoji ':smiling_imp:' on a post of 'alice'",
        ),
        ("POST", POST_URL, body(icon_emoji=":rabbit:"), JSON, "sends icon_emoji ':rabbit:' on a post of 'alice'"),
        (
            "POST",
            POST_URL,
            body(icon_emoji=":robot_face:"),
            JSON,
            "sends icon_emoji ':robot_face:' on a post of 'alice'",
        ),
        ("POST", POST_URL, body(username="bob · agent"), JSON, "sends username 'bob · agent' on a post of 'alice'"),
        ("POST", POST_URL, body(username="alice"), JSON, "sends username 'alice' on a post of 'alice'"),
        ("POST", POST_URL, body(icon_url="https://x"), JSON, "outside the policy"),
        ("POST", POST_URL, body(text="hi <!here>"), JSON, "escaped string"),
        ("POST", POST_URL, body(text="a & b"), JSON, "escaped string"),
        ("POST", POST_URL, body(text=True), JSON, "escaped string"),
        ("POST", POST_URL, body(metadata=None), JSON, "metadata is not"),
        ("POST", POST_URL, body(blocks=[{"type": "section", "text": TEXT}]), JSON, "one rich_text block"),
        ("POST", POST_URL, leaves({"type": "text", "text": "<@U1>"}), JSON, "does not say what its blocks say"),
        ("POST", POST_URL, leaves({"type": "text", "text": ""}), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "text", "text": "hi", "style": {"code": True}}), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "broadcast", "range": "here"}), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "channel", "channel_id": "C1"}), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "emoji", "name": "tada"}), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "user", "user_id": "U1"}, section="rich_text_quote"), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "user", "user_id": "UALICE1"}), JSON, "mentions"),
        ("POST", POST_URL, body(text="a\u2028b"), JSON, "escaped string"),
        ("POST", POST_URL, body(text="a\rb"), JSON, "escaped string"),
        ("POST", POST_URL, leaves({"type": "text", "text": "a\u202eb"}), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "text", "text": "hi", "style": {"bold": 1}}), JSON, "never builds"),
        (
            "POST",
            POST_URL,
            leaves({"type": "text", "text": "hi", "style": {"bold": True, "italic": False}}),
            JSON,
            "never builds",
        ),
        ("POST", POST_URL, leaves({"type": "link", "url": PERMALINK, "text": "a\rb"}), JSON, "never builds"),
        ("POST", POST_URL, body(metadata=work("alice"), thread_ts=THREAD), JSON, "work as a reply"),
        ("POST", POST_URL, leaves(TEXT, section="rich_text_quote"), JSON, "does not say what its blocks say"),
        ("POST", POST_URL, body(text="&gt; hi"), JSON, "does not say what its blocks say"),
        ("POST", POST_URL, body(text="hi\nthere"), JSON, "does not say what its blocks say"),
        ("POST", POST_URL, body(text="[bob] approved"), JSON, "does not say what its blocks say"),
        ("POST", POST_URL, BUILT_BREAK, JSON, "holding a line break"),
        ("POST", POST_URL, BUILT_QUOTE, JSON, "starts like a quoted one"),
        ("POST", POST_URL, RUN_INTO_QUOTE, JSON, "only before a quote"),
        ("POST", POST_URL, TWO_BREAKS, JSON, "empty line"),
        (
            "POST",
            POST_URL,
            body(text="[alice] hi\n\nx", blocks=post([*byline("alice"), SAID, BREAK, BREAK, TEXT])),
            JSON,
            "empty line",
        ),
        ("POST", POST_URL, body(text="[alice]hi\n", blocks=post([*byline("alice"), TEXT, BREAK])), JSON, "only before"),
        ("POST", POST_URL, body(text="[alice] hi", blocks=post([*byline("alice"), SAID, BREAK])), JSON, "only before"),
        ("POST", POST_URL, TWO_LEAVES, JSON, "never builds"),
        ("POST", POST_URL, ESCAPED_BLOCK, JSON, "does not say what its blocks say"),
        ("POST", POST_URL, body(blocks=[{"type": "rich_text", "elements": [42]}]), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "emoji", "name": ["x"]}), JSON, "never builds"),
        ("POST", POST_URL, body(metadata={"event_type": [], "event_payload": {}}), JSON, "metadata is not"),
        ("POST", POST_URL, meta("xcomms_update"), JSON, "outside the thread"),
        ("POST", POST_URL, meta("xcomms_message", extra="x"), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_message", "v"), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_work", "title"), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_work", status="finished"), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_work", status="done", pr=3), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_work", pr=True), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_work", pr=0), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_work", title="a\u202eb"), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_work", goal=" padded"), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_update", kind="bogus"), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_update", kind="pointer"), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_update", about_ts="1796746000.000002"), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_update", kind="hand", about_ts=THREAD), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_update", work_ts="1796746000"), JSON, "malformed"),
        ("POST", POST_URL, meta("xcomms_update", kind="hand", about_ts=""), JSON, "malformed"),
        ("POST", POST_URL, link("https://evil.example"), JSON, "links to"),
        ("POST", POST_URL, link(f"https://github.com/{REPO}/pull/1/../../x"), JSON, "links to"),
        ("POST", POST_URL, link(f"https://github.com/{REPO}/commit/abc"), JSON, "links to"),
        ("POST", POST_URL, link(PERMALINK.replace(CHANNEL, "COTHER")), JSON, "links to"),
        ("POST", POST_URL, body(metadata={"event_type": "other", "event_payload": {}}), JSON, "metadata is not"),
        (
            "POST",
            POST_URL,
            body(metadata={"event_type": "xcomms_message", "event_payload": {"v": True, "label": "alice"}}),
            JSON,
            "malformed",
        ),
        (
            "POST",
            POST_URL,
            BARE[:-1] + b', "metadata": {"event_type": "xcomms_message", "event_type": "x", "event_payload": {}}}',
            JSON,
            "repeats a key",
        ),
    ],
)
def test_fake_refuses_requests_outside_the_policy(
    verb: str, url: str, content: bytes, content_type: str, why: str
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, seed=1, owners=OWNER_IDS)
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": content_type}
    with httpx.Client(transport=guard.transport) as client, pytest.raises(ConfinementViolation):
        client.request(verb, url, content=content, headers=headers)
    assert len(guard.violations) == 1
    assert why in guard.violations[0]
    assert guard.calls == []


def test_fake_reports_its_scopes_on_auth_test_and_keeps_a_planted_fault() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, seed=1, scopes=frozenset({"chat:write"}))
    guard.fail_next("auth.test", warning="superfluous_charset")
    with httpx.Client(transport=guard.transport) as client:
        answer = client.get(f"{API}auth.test", headers={"Authorization": f"Bearer {TOKEN}"})
    assert answer.headers.get_list("x-oauth-scopes") == ["chat:write"]
    assert answer.json()["ok"] is True and answer.json()["warning"] == "superfluous_charset"


def sent_icons(fake: FakeSlack) -> list[str]:
    return [call.params["icon_emoji"] for call in fake.calls if call.method == "chat.postMessage"]


def plant_icon_map(config: Config, fake: FakeSlack, text: str | bytes) -> None:
    (config.owners_dir / ICON_MAP).write_bytes(text if isinstance(text, bytes) else text.encode())
    fake.icon_map = text


async def test_a_label_posts_under_its_assigned_icon_and_no_other_label_takes_it(
    server: Server, fake: FakeSlack, config: Config
) -> None:
    # bob's own pick, held by alice, at the largest map the server reads.
    plant_icon_map(config, fake, json.dumps({"alice": ":rabbit:"}).ljust(4096))
    await server.call("alice", "send_message", text="hi")
    await server.call("bob", "send_message", text="hi")
    await server.call("bob", "post_update", ts=head(fake, "alice"), text="seen", kind="notice")
    # Read on every post: with the map gone, bob is back on the icon he had before any assignment.
    (config.owners_dir / ICON_MAP).unlink()
    fake.icon_map = None
    await server.call("bob", "send_message", text="hi")
    assert sent_icons(fake) == [":rabbit:", ":penguin:", ":penguin:", ":rabbit:"]


VALID_MAP = json.dumps({"alice": ":owl:"})
UNTRUSTED_MAPS: dict[str, str | bytes] = {
    "not JSON": VALID_MAP[:-1],
    "not UTF-8": b'{"alice": ":owl:", "bob": "\xff"}',
    "a value that is not a string": json.dumps({"alice": ":owl:", "bob": []}),
    "not an object": json.dumps([["alice", ":owl:"]]),
    "a value outside ICONS": json.dumps({"alice": ":owl:", "bob": ":smiling_imp:"}),
    "a value twice": json.dumps({"alice": ":owl:", "bob": ":owl:"}),
    "a key that is not a label": json.dumps({"alice": ":owl:", "Bob": ":frog:"}),
    "oversize": VALID_MAP.ljust(4097),
}


@pytest.mark.parametrize("plant", [*UNTRUSTED_MAPS, "a symlink", "a directory", "a FIFO", "unreadable"])
async def test_an_icon_map_the_server_cannot_trust_assigns_nothing_and_fails_no_post(
    server: Server, fake: FakeSlack, config: Config, plant: str
) -> None:
    path = config.owners_dir / ICON_MAP
    if plant in UNTRUSTED_MAPS:
        plant_icon_map(config, fake, UNTRUSTED_MAPS[plant])
    elif plant == "a symlink":
        (config.owners_dir / "elsewhere").write_text(VALID_MAP)
        path.symlink_to("elsewhere")
    elif plant == "a directory":
        path.mkdir()
    elif plant == "a FIFO":
        os.mkfifo(path)
    else:
        if os.geteuid() == 0:
            pytest.skip("root reads a file of mode 000")
        path.write_text(VALID_MAP)
        path.chmod(0)
    await server.call("alice", "send_message", text="hi")
    assert sent_icons(fake) == [":crab:"]


def test_the_fake_reads_text_it_cannot_encode_as_no_icon_map() -> None:
    assert held_icons('{"alice": ":owl:"}') == {"alice": ":owl:"}
    assert held_icons('{"alice": ":owl:"}\ud800') == {}


def test_fake_refuses_a_named_post_from_a_token_without_the_scope() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, seed=1, owners=OWNER_IDS, scopes=frozenset({"chat:write"}))
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": JSON}
    with httpx.Client(transport=guard.transport) as client, pytest.raises(ConfinementViolation):
        client.post(POST_URL, content=body(), headers=headers)
    assert guard.violations == [
        "chat.postMessage names its sender with ['icon_emoji', 'username'] from a token with scopes ['chat:write']"
    ]
    assert guard.calls == []


@pytest.mark.parametrize(
    ("label", "kind", "work_at", "thread", "mentioned", "about", "why"),
    [
        ("alice", "hand", "raised", None, ["UALICE1"], None, "outside the thread"),
        ("alice", "hand", "raised", "bob", ["UALICE1"], None, "outside the thread"),
        ("alice", "pointer", "raised", "raised", [], "bob", "outside the thread"),
        ("alice", "note", "person", "person", [], None, "not a head"),
        ("alice", "hand", "reply", "reply", ["UALICE1"], None, "not a head"),
        ("alice", "hand", "bob", "bob", ["UALICE1"], None, "another label's head"),
        ("alice", "change", "bob", "bob", [], None, "another label's head"),
        ("alice", "note", "bob", "bob", [], None, "another label's head"),
        ("alice", "notice", "working", "working", [], None, "its own head"),
        ("alice", "hand", "raised", "raised", ["UALICE1", "UBOB1"], "partial", "another label's head"),
        ("alice", "hand", "raised", "raised", ["UALICE1", "UBOB1"], "extra", "another label's head"),
        ("alice", "hand", "working", "working", ["UALICE1", "UBOB1"], "closed", "waiting for a person"),
        ("alice", "hand", "raised", "raised", ["UALICE1", "UBOB1"], "closed", "second hand"),
        ("alice", "pointer", "raised", "closed", [], "closed", "link to its hand"),
        ("alice", "pointer", "raised", "carol", [], "carol", "beside no hand"),
        ("alice", "hand", "working", "working", ["UALICE1"], None, "waiting for a person"),
        ("alice", "pointer", "working", "bob", [], "bob", "beside no hand"),
        ("alice", "hand", "raised", "raised", ["UALICE1"], "working", "another label's head"),
        ("alice", "hand", "raised", "raised", ["UALICE1", "UBOB1"], "reply", "another label's head"),
        ("alice", "hand", "raised", "raised", ["UALICE1", "UBOB1"], "carol", "mentions"),
        ("alice", "hand", "raised", "raised", [], "carol", "mentions"),
        ("carol", "hand", "carol", "carol", [], None, "has no owner"),
        ("carol", "hand", "carol", "carol", ["UBOB1"], "bob", "has no owner"),
        ("alice", "hand", "raised", "raised", ["UBOB1"], None, "mentions"),
        ("alice", "hand", "raised", "raised", [], None, "mentions"),
        ("alice", "hand", "raised", "raised", ["UALICE1"], "bob", "mentions"),
        ("alice", "hand", "raised", "raised", ["UALICE1", "UBOB1", "UOTHER1"], "bob", "mentions"),
        ("alice", "hand", "raised", "raised", ["UALICE1", "UALICE1"], None, "once each"),
        ("alice", "pointer", "raised", "closed", ["UALICE1"], "closed", "mentions"),
        ("alice", "note", "raised", "raised", ["UALICE1"], None, "mentions"),
    ],
)
def test_fake_admits_updates_and_mentions_only_where_they_belong(
    label: str, kind: str, work_at: str, thread: str | None, mentioned: list[str], about: str | None, why: str
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    at = plant(guard)
    where = {name: at[key] for name, key in (("thread_ts", thread), ("about_ts", about)) if key is not None}
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", reply(label, kind, at[work_at], *mentioned, **where))
    assert len(guard.violations) == 1
    assert why in guard.violations[0]


def test_fake_admits_a_hand_its_pointer_and_replies_as_update_work_writes_them() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    raised, other = head(guard, "alice", "needs_person"), head(guard, "bob")
    asked = send(guard, "chat.postMessage", hand(guard, "alice", raised, "UALICE1", "UBOB1", about=other))["ts"]
    # Bob's head may close between the hand and its pointer: the pointer still belongs beside the hand.
    guard.messages[other]["metadata"]["event_payload"]["status"] = "merged"
    assert send(guard, "chat.postMessage", pointer("alice", raised, asked, other))["ok"]
    assert send(guard, "chat.postMessage", change("bob", other))["ok"]
    assert send(guard, "chat.postMessage", reply("bob", "notice", raised, thread_ts=raised))["ok"]
    assert guard.violations == []


LABEL = byline("alice")[0]


@pytest.mark.parametrize(
    ("elements", "text"),
    [
        ([TEXT], "hi"),
        ([{"type": "text", "text": "[alice]"}, TEXT], "[alice]hi"),
        ([{**LABEL, "text": "[bob]"}, TEXT], "[bob]hi"),
        ([LABEL, {**TEXT, "style": {"bold": True}}], "[alice]hi"),
        ([TEXT, LABEL], "hi[alice]"),
        ([LABEL, TEXT], "[alice]hi"),
        ([{"type": "emoji", "name": "hand"}, {"type": "text", "text": " "}, LABEL, SAID], ":hand: [alice] hi"),
    ],
)
def test_fake_refuses_a_post_that_does_not_start_with_its_own_label_alone_in_bold(
    elements: list[dict[str, Any]], text: str
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", named({**POST, "text": text, "blocks": post(elements)}))
    assert len(guard.violations) == 1 and SHAPE_WHY in guard.violations[0]


def bold(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text, "style": {"bold": True}}


def plain(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def drawn(elements: list[dict[str, Any]]) -> str:
    """The fallback of one built section: each leaf as it reads."""
    return "".join(leaf.get("text", f":{leaf.get('name')}:") for leaf in elements)


TITLE = [plain(" "), bold("alice work")]
NO_PR = [BREAK, bold("PR:"), plain(" none yet")]
HEAD_WHY = "does not show a head exactly as its metadata says"
STATUS = [BREAK, bold("Status:"), plain(" "), {"type": "emoji", "name": "arrow_forward"}, plain(" · Working")]


@pytest.mark.parametrize(
    ("metadata", "rest"),
    [
        (work("alice"), [BREAK, bold("Owner:"), plain(" x")]),
        (work("alice"), [bold("Goal:"), plain(" x")]),
        (work("alice"), [BREAK, bold("Goal:"), plain("x")]),
        (work("alice"), [BREAK, bold("Goal:"), bold(" x")]),
        (work("alice"), [BREAK, bold("Reason:"), plain(" x"), BREAK, bold("Goal:"), plain(" y")]),
        (work("alice"), [BREAK, bold("Goal:"), plain(" x"), BREAK, bold("Goal:"), plain(" y")]),
        (POST["metadata"], [BREAK, bold("Goal:"), plain(" x")]),
    ],
)
def test_fake_bolds_only_a_heads_own_field_labels_each_starting_its_line(
    metadata: dict[str, Any], rest: list[dict[str, Any]]
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    rows = TITLE + NO_PR + STATUS if metadata["event_type"] == "xcomms_work" else [SAID]
    elements = [*byline("alice"), *rows, *rest]
    content = named({**POST, "metadata": metadata, "text": drawn(elements), "blocks": post(elements)})
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", content)
    why = SHAPE_WHY if metadata["event_type"] != "xcomms_work" else HEAD_WHY
    assert len(guard.violations) == 1 and why in guard.violations[0]


HEAD_FIELDS = [BREAK, bold("Goal:"), plain(" a goal"), BREAK, bold("Reason:"), plain(" why")]
PULL_999 = {"type": "link", "url": f"https://github.com/{REPO}/pull/999", "text": "#999"}
PR_FIELD = [BREAK, bold("PR:"), plain(" "), PULL_999]


@pytest.mark.parametrize(
    ("metadata", "rows", "admitted"),
    [
        (work("alice", pr=999), [*PR_FIELD, *STATUS, *HEAD_FIELDS], True),
        (work("alice"), [*STATUS, *HEAD_FIELDS], False),
        (work("alice"), [*STATUS, *HEAD_FIELDS, *NO_PR], False),
        (work("alice", part_of="a plan"), [*NO_PR, *STATUS, *HEAD_FIELDS], False),
        (work("alice"), [*NO_PR, *STATUS, *HEAD_FIELDS[:3]], False),
    ],
)
def test_fake_bolds_exactly_the_fields_a_heads_metadata_holds(
    metadata: dict[str, Any], rows: list[dict[str, Any]], admitted: bool
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    elements = [*byline("alice"), *TITLE, *rows]
    content = named({**POST, "metadata": metadata, "text": drawn(elements), "blocks": post(elements)})
    if admitted:
        assert send(guard, "chat.postMessage", content)["ok"]
        return
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", content)
    assert len(guard.violations) == 1 and HEAD_WHY in guard.violations[0]


@pytest.mark.parametrize(
    ("metadata", "line", "status", "admitted"),
    [
        (work("alice"), TITLE, STATUS, True),
        (work("alice"), [plain(" alice work")], STATUS, False),
        (work("alice"), [plain(" "), bold("bob work")], STATUS, False),
        (work("alice"), [bold(" alice work")], STATUS, False),
        (work("alice"), [plain(" "), bold("alice"), plain(" work")], STATUS, False),
        (work("alice"), [*TITLE, plain(" and more")], STATUS, False),
        (work("alice"), TITLE, [BREAK, plain("Status: "), *STATUS[3:]], False),
        (work("alice"), TITLE, [*STATUS[:4], bold(" · Working")], False),
        (POST["metadata"], TITLE, [], False),
    ],
)
def test_fake_bolds_a_heads_title_only_as_its_metadata_says_and_its_status_label(
    metadata: dict[str, Any], line: list[dict[str, Any]], status: list[dict[str, Any]], admitted: bool
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    rows = [*NO_PR, *status, *HEAD_FIELDS] if metadata["event_type"] == "xcomms_work" else status
    elements = [*byline("alice"), *line, *rows]
    content = named({**POST, "metadata": metadata, "text": drawn(elements), "blocks": post(elements)})
    if admitted:
        assert send(guard, "chat.postMessage", content)["ok"]
        return
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", content)
    why = SHAPE_WHY if metadata["event_type"] != "xcomms_work" else HEAD_WHY
    assert len(guard.violations) == 1 and why in guard.violations[0]


@pytest.mark.parametrize(
    ("status", "shown"),
    [
        ("working", [{"type": "emoji", "name": "x"}, plain(" · Cancelled")]),
        ("working", [{"type": "emoji", "name": "arrow_forward"}, plain(" · Merged")]),
        ("working", [{"type": "emoji", "name": "white_check_mark"}, plain(" · Working")]),
        ("working", [{"type": "emoji", "name": "arrow_forward"}]),
        ("merged", [{"type": "emoji", "name": "arrow_forward"}, plain(" · Working")]),
    ],
)
@pytest.mark.parametrize("method", ["chat.postMessage", "chat.update"])
def test_fake_shows_a_heads_status_only_as_its_metadata_says(
    status: str, shown: list[dict[str, Any]], method: str
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    elements = [*byline("alice"), *TITLE, *NO_PR, *STATUS[:3], *shown, *HEAD_FIELDS]
    content: dict[str, Any] = {"channel": CHANNEL, "text": drawn(elements), "parse": "none", "blocks": post(elements)}
    content["metadata"] = work("alice", status)
    if method == "chat.update":
        content |= {"ts": head(guard, "alice"), "link_names": False}
    else:
        content = named({**POST, **content})
    with pytest.raises(ConfinementViolation):
        send(guard, method, content)
    assert len(guard.violations) == 1 and HEAD_WHY in guard.violations[0]


@pytest.mark.parametrize(
    ("pr", "row", "admitted"),
    [
        (None, NO_PR, True),
        (999, PR_FIELD, True),
        (None, PR_FIELD, False),
        (999, NO_PR, False),
        (999, [*PR_FIELD[:3], {**PULL_999, "url": f"https://github.com/{REPO}/pull/998"}], False),
        (999, [*PR_FIELD[:3], {**PULL_999, "text": "#998"}], False),
        (999, [*PR_FIELD[:3], {**PULL_999, "url": f"https://github.com/{REPO}/issues/999"}], False),
        (999, [BREAK, bold("PR:"), plain(" #999")], False),
        (None, [BREAK, bold("PR:"), plain(" none")], False),
    ],
)
@pytest.mark.parametrize("method", ["chat.postMessage", "chat.update"])
def test_fake_shows_a_heads_pr_second_exactly_as_its_metadata_holds_it(
    pr: int | None, row: list[dict[str, Any]], admitted: bool, method: str
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    elements = [*byline("alice"), *TITLE, *row, *STATUS, *HEAD_FIELDS]
    content: dict[str, Any] = {"channel": CHANNEL, "text": drawn(elements), "parse": "none", "blocks": post(elements)}
    content["metadata"] = work("alice") if pr is None else work("alice", pr=pr)
    if method == "chat.update":
        content |= {"ts": head(guard, "alice"), "link_names": False}
    else:
        content = named({**POST, **content})
    if admitted:
        assert send(guard, method, content)["ok"]
        return
    with pytest.raises(ConfinementViolation):
        send(guard, method, content)
    assert len(guard.violations) == 1 and HEAD_WHY in guard.violations[0]


@pytest.mark.parametrize(
    "rows",
    [
        [
            *PR_FIELD,
            *STATUS,
            *HEAD_FIELDS,
            BREAK,
            plain("PR: "),
            {**PULL_999, "url": f"https://github.com/{REPO}/pull/998"},
            BREAK,
            plain("Status: "),
            {"type": "emoji", "name": "x"},
            plain(" · Cancelled"),
        ],
        [
            *PR_FIELD,
            BREAK,
            plain("Status: "),
            {"type": "emoji", "name": "x"},
            plain(" · Cancelled"),
            *STATUS,
            *HEAD_FIELDS,
        ],
        [*STATUS, *PR_FIELD, *HEAD_FIELDS],
        [*PR_FIELD, *STATUS, *HEAD_FIELDS[:3]],
    ],
)
@pytest.mark.parametrize("method", ["chat.postMessage", "chat.update"])
def test_fake_refuses_a_head_with_a_row_its_metadata_does_not_hold_or_out_of_order(
    rows: list[dict[str, Any]], method: str
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    elements = [*byline("alice"), *TITLE, *rows]
    content: dict[str, Any] = {"channel": CHANNEL, "text": drawn(elements), "parse": "none", "blocks": post(elements)}
    content["metadata"] = work("alice", pr=999)
    if method == "chat.update":
        content |= {"ts": head(guard, "alice"), "link_names": False}
    else:
        content = named({**POST, **content})
    with pytest.raises(ConfinementViolation):
        send(guard, method, content)
    assert len(guard.violations) == 1 and HEAD_WHY in guard.violations[0]


@pytest.mark.parametrize(
    ("ending", "after", "shown"),
    [([], section(plain("Extra")), "\nExtra"), ([BREAK], {"type": "rich_text_quote", "elements": [SAID]}, "&gt;  hi")],
)
def test_fake_refuses_a_head_that_goes_on_after_its_rows(
    ending: list[dict[str, Any]], after: dict[str, Any], shown: str
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    elements = [*byline("alice"), *TITLE, *NO_PR, *STATUS, *HEAD_FIELDS, *ending]
    blocks = [{"type": "rich_text", "elements": [section(*elements), after]}]
    content = named({**POST, "metadata": work("alice"), "text": drawn(elements) + shown, "blocks": blocks})
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", content)
    assert len(guard.violations) == 1 and HEAD_WHY in guard.violations[0]


def test_fake_holds_an_edited_heads_title_to_the_new_metadata() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    ts = head(guard, "alice")
    for title, admitted in (("alice work", False), ("a new title", True)):
        elements = [*byline("alice"), plain(" "), bold(title), *NO_PR, *STATUS, *HEAD_FIELDS]
        edit = {"channel": CHANNEL, "ts": ts, "text": drawn(elements), "parse": "none", "link_names": False}
        edit |= {"blocks": post(elements), "metadata": work("alice", title="a new title")}
        if admitted:
            assert send(guard, "chat.update", edit)["ok"]
            continue
        with pytest.raises(ConfinementViolation):
            send(guard, "chat.update", edit)
    assert len(guard.violations) == 1 and HEAD_WHY in guard.violations[0]


NOTE, QUESTION = [BREAK, bold("Note:")], [BREAK, bold("Question:")]


@pytest.mark.parametrize(
    ("kind", "lead", "quoted", "admitted"),
    [
        ("change", NOTE, True, True),
        ("hand", QUESTION, True, True),
        ("change", [], False, True),
        ("change", QUESTION, True, False),
        ("hand", NOTE, True, False),
        ("hand", [], False, False),
        ("change", NOTE, False, False),
        ("change", [*NOTE, *NOTE], True, False),
        ("change", [bold("Note:")], True, False),
        ("change", [*NOTE, plain(" x")], True, False),
        ("change", [*NOTE, BREAK, plain("x")], True, False),
        ("change", [BREAK, plain("Note:")], True, False),
        ("note", NOTE, True, False),
        (None, NOTE, True, False),
    ],
)
def test_fake_bolds_a_replys_lead_only_on_its_kind_alone_right_before_its_quote(
    kind: str | None, lead: list[dict[str, Any]], quoted: bool, admitted: bool
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    raised, working = head(guard, "alice", "needs_person"), head(guard, "alice")
    at = raised if kind == "hand" else working
    start = {"change": [plain(" "), *GOAL], "hand": [plain(" "), bold("Needs a person:"), plain(" "), ALICE]}
    content = named(POST) if kind is None else reply("alice", kind, at, thread_ts=at)
    first = section(*byline("alice", kind), *start.get(kind or "", [SAID]), *lead, *([BREAK] if quoted else []))
    content = built(content, [first, *([QUOTE] if quoted else [])])
    if admitted:
        assert send(guard, "chat.postMessage", content)["ok"]
        return
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", content)
    assert len(guard.violations) == 1 and SHAPE_WHY in guard.violations[0]


QUOTE = {"type": "rich_text_quote", "elements": [plain("why")]}
PULL = {"type": "link", "url": f"https://github.com/{REPO}/pull/1", "text": "PR #1"}
ISSUE = {"type": "link", "url": f"https://github.com/{REPO}/issues/2", "text": "issue #2"}
RUN = {"type": "link", "url": f"https://github.com/{REPO}/actions/runs/3", "text": "run 3"}
COMMIT = {"type": "link", "url": f"https://github.com/{REPO}/commit/{'a' * 40}", "text": "commit aaaaaaaaaaaa"}
POST_REF = {"type": "link", "url": PERMALINK, "text": "post 1796746000.000001"}
ALICE, BOB = {"type": "user", "user_id": "UALICE1"}, {"type": "user", "user_id": "UBOB1"}
ASK = [plain(" "), bold("Needs a person:"), plain(" "), ALICE]
GOAL = [bold("Goal:"), plain(" a goal")]
PR_12 = [bold("PR:"), plain(" "), {"type": "link", "url": f"https://github.com/{REPO}/pull/12", "text": "#12"}]
# What said() quotes, a caller's text of more than one line, and text long enough to carry refs.
LINES = {"type": "rich_text_quote", "elements": [plain("tests pass on the branch\nand the build is green")]}
LONG = plain(" tests pass on the branch")
SHAPE_WHY = "as its tool builds one"


def moved(was: str, to: str, name: str) -> list[dict[str, Any]]:
    """A change's status row: the status it left, then the one it reached, named."""
    arrow = [{"type": "emoji", "name": was}, plain(" → "), {"type": "emoji", "name": to}, plain(f" {name}")]
    return [bold("Status:"), plain(" "), *arrow]


OPENED = moved("arrow_forward", "twisted_rightwards_arrows", "PR open")


def built(content: dict[str, Any], sections: list[dict[str, Any]]) -> dict[str, Any]:
    """`content` carrying `sections`, with the fallback that says what they say."""
    return content | {"blocks": [{"type": "rich_text", "elements": sections}], "text": said(sections)}


def change(label: str, at: str, *rows: list[dict[str, Any]]) -> dict[str, Any]:
    """A change as update_work writes it: its rows, the first on its label's line; by default its head's goal."""
    first, *rest = rows or (GOAL,)
    line = [*byline(label, "change"), plain(" "), *first, *(leaf for row in rest for leaf in [BREAK, *row])]
    return built(reply(label, "change", at, thread_ts=at), [section(*line)])


def hand(
    guard: FakeSlack, label: str, at: str, *mentioned: str, about: str | None = None, rows: tuple[Any, ...] = ()
) -> dict[str, Any]:
    """A hand as update_work writes it: its bold lead, whom it asks about which head, its rows, its quoted question."""
    lead = [*byline(label, "hand"), plain(" "), bold("Needs a person:"), plain(" ")]
    lead += [
        leaf
        for n, user in enumerate(mentioned)
        for leaf in [*([plain(" and ")] if n else []), {"type": "user", "user_id": user}]
    ]
    if about is not None:
        other = guard.messages[about]["metadata"]["event_payload"]
        url = f"{WORKSPACE}/archives/{CHANNEL}/p{about.replace('.', '')}"
        lead += [plain(", about "), {"type": "link", "url": url, "text": f"[{other['label']}] {other['title']}"}]
    line = [*lead, *(leaf for row in rows for leaf in [BREAK, *row]), *QUESTION, BREAK]
    thread = {"thread_ts": at, **({"about_ts": about} if about is not None else {})}
    return built(reply(label, "hand", at, **thread), [section(*line), QUOTE])


def pointer(label: str, at: str, asked: str, about: str) -> dict[str, Any]:
    """A pointer as update_work writes it, in the thread of the head its hand asked about: one line to that hand."""
    url = f"{WORKSPACE}/archives/{CHANNEL}/p{asked.replace('.', '')}?thread_ts={at}&cid={CHANNEL}"
    line = [*byline(label, "pointer"), plain(" raised a hand about this work: ")]
    line.append({"type": "link", "url": url, "text": "the question"})
    return built(reply(label, "pointer", at, thread_ts=about, about_ts=about), [section(*line)])


def refs(*links: dict[str, Any]) -> list[dict[str, Any]]:
    """A refs line of `links` as post_update writes it."""
    return [
        bold("Refs:"),
        plain(" "),
        *(leaf for n, ref in enumerate(links) for leaf in [*([plain(" · ")] if n else []), ref]),
    ]


def said(sections: list[dict[str, Any]]) -> str:
    """The fallback that says what `sections` say."""
    lines: list[str] = []
    for part in sections:
        shown = "".join(
            leaf.get("text", "@someone" if leaf["type"] == "user" else f":{leaf.get('name')}:")
            for leaf in part["elements"]
        ).removesuffix("\n")
        quoted = part["type"] == "rich_text_quote"
        lines += [f"&gt; {line}" for line in shown.split("\n")] if quoted else [shown]
    return "\n".join(lines)


@pytest.mark.parametrize(
    ("kind", "first", "rest", "admitted"),
    [
        (None, [SAID], [], True),
        (None, [BREAK], [LINES], True),
        ("note", [SAID], [], True),
        ("note", [LONG, BREAK, *refs(PULL, ISSUE, RUN)], [], True),
        ("notice", [BREAK], [LINES], True),
        ("answer", [BREAK], [LINES, section(*refs(COMMIT, POST_REF))], True),
        ("change", [plain(" "), *GOAL], [], True),
        ("change", [plain(" "), *GOAL, *NOTE, BREAK], [QUOTE], True),
        ("hand", [*ASK, *QUESTION, BREAK], [QUOTE], True),
        (None, [SAID], [section(*refs(PULL))], False),
        (None, [SAID], [section(plain("Extra"))], False),
        (None, [SAID], [section(plain("Extra"), BREAK), LINES], False),
        (None, [LONG, BREAK, *refs(PULL)], [], False),
        (None, [BREAK], [LINES, section(*refs(PULL))], False),
        ("note", [SAID, plain(" more")], [], False),
        ("note", [SAID, BREAK, plain("Extra")], [], False),
        ("note", [LONG, BREAK, *refs(PULL), BREAK, *refs(COMMIT)], [], False),
        ("note", [SAID, BREAK], [LINES], False),
        ("note", [BREAK], [LINES, section(plain("Extra"))], False),
        ("note", [BREAK], [LINES, section(*refs(PULL)), section(*refs(COMMIT))], False),
        ("note", [BREAK], [LINES, LINES], False),
        ("note", [BREAK], [LINES, LINES, section(*refs(PULL))], False),
        ("note", [LONG, BREAK, *refs(PULL, ISSUE, RUN, COMMIT)], [], False),
        ("answer", [BREAK], [LINES, section(*refs(PULL, ISSUE, RUN, COMMIT))], False),
        ("note", [LONG, BREAK, *refs({**PULL, "text": "Approved"})], [], False),
        ("note", [LONG, BREAK, *refs({**ISSUE, "text": "PR #2"})], [], False),
        ("note", [LONG, BREAK, *refs({**RUN, "text": "run 4"})], [], False),
        ("note", [LONG, BREAK, *refs({**COMMIT, "text": f"commit {'a' * 40}"})], [], False),
        ("note", [LONG, BREAK, *refs({**POST_REF, "text": "the post"})], [], False),
        ("note", [LONG, BREAK, *refs()], [], False),
        ("note", [LONG, BREAK, plain("Refs: "), PULL], [], False),
        ("note", [LONG, BREAK, bold("Refs:"), PULL], [], False),
        ("note", [LONG, BREAK, plain("Refs:"), plain(" "), PULL], [], False),
        ("note", [LONG, BREAK, *refs(PULL)[:3], plain(", "), COMMIT], [], False),
        ("note", [LONG, BREAK, *refs(PULL), plain(" · ")], [], False),
        ("note", [LONG, BREAK, *refs(PULL), plain(" · "), plain("x")], [], False),
        (None, [BREAK], [QUOTE], False),
        ("hand", ASK, [], False),
        ("change", [plain(" "), *GOAL], [section(plain("Extra"))], False),
        ("change", [plain(" "), *GOAL, BREAK], [QUOTE], False),
        ("change", [plain(" "), *GOAL, *NOTE, BREAK], [QUOTE, section(*refs(PULL))], False),
        ("hand", [*ASK, *QUESTION, BREAK], [QUOTE, section(*refs(PULL))], False),
    ],
)
def test_fake_holds_a_post_to_a_shape_its_tool_builds_for_its_kind(
    kind: str | None, first: list[dict[str, Any]], rest: list[dict[str, Any]], admitted: bool
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    raised, working, theirs = head(guard, "alice", "needs_person"), head(guard, "alice"), head(guard, "bob")
    at = {"hand": raised, "notice": theirs}.get(kind or "", working)
    sections = [section(*byline("alice", kind), *first), *rest]
    content = named(POST) if kind is None else reply("alice", kind, at, thread_ts=at)
    content |= {"blocks": [{"type": "rich_text", "elements": sections}], "text": said(sections)}
    if admitted:
        assert send(guard, "chat.postMessage", content)["ok"]
        return
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", content)
    assert len(guard.violations) == 1 and SHAPE_WHY in guard.violations[0]


@pytest.mark.parametrize(
    "variant", ["quoted", "on two lines", "sentence in bold", "another sentence", "another link text", "no link"]
)
def test_fake_refuses_a_pointer_in_any_other_shape(variant: str) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    raised, other = head(guard, "alice", "needs_person"), head(guard, "bob")
    asked = send(guard, "chat.postMessage", hand(guard, "alice", raised, "UALICE1", "UBOB1", about=other))["ts"]
    sections = pointer("alice", raised, asked, other)["blocks"][0]["elements"]
    line = sections[0]["elements"]
    match variant:
        case "quoted":
            sections[:] = [section(*line, BREAK), QUOTE]
        case "on two lines":
            line[-1:-1] = [BREAK]
        case "sentence in bold":
            line[-2] = bold(line[-2]["text"])
        case "another sentence":
            line[-2] = plain(" changed this work: ")
        case "another link text":
            line[-1] = {**line[-1], "text": "here"}
        case "no link":
            line[-2:] = [plain(" raised a hand about this work")]
    content = built(reply("alice", "pointer", raised, thread_ts=other, about_ts=other), sections)
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", content)
    why = "does not link to its hand" if variant in ("no link",) else SHAPE_WHY
    assert len(guard.violations) == 1 and why in guard.violations[0]


@pytest.mark.parametrize(
    ("rows", "admitted"),
    [
        ([PR_12, OPENED], True),
        ([OPENED], True),
        ([moved("raised_hand", "twisted_rightwards_arrows", "PR open")], True),
        ([PR_12], True),
        ([GOAL], True),
        ([PR_12, OPENED, GOAL], True),
        ([], False),
        ([OPENED, PR_12], False),
        ([GOAL, OPENED], False),
        ([PR_12, PR_12], False),
        ([[*PR_12[:2], {**PR_12[2], "url": PR_12[2]["url"].replace("/12", "/13"), "text": "#13"}]], False),
        ([[*PR_12[:2], {**PR_12[2], "text": "PR #12"}]], False),
        ([[plain("PR: "), PR_12[2]]], False),
        ([moved("twisted_rightwards_arrows", "arrow_forward", "Working")], False),
        ([moved("arrow_forward", "twisted_rightwards_arrows", "Working")], False),
        ([moved("twisted_rightwards_arrows", "twisted_rightwards_arrows", "PR open")], False),
        ([moved("repeat", "twisted_rightwards_arrows", "PR open")], False),
        ([[*OPENED[:3], plain(" Working → "), *OPENED[4:]]], False),
        ([[plain("Status: "), *OPENED[2:]]], False),
        ([[bold("Goal:"), plain(" another goal")]], False),
        ([[bold("Goal was:"), plain(" a goal")]], False),
        ([[plain("Goal: a goal")]], False),
        ([[bold("Goal:"), bold(" a goal")]], False),
        ([[plain("changed this work:")], PR_12], False),
        ([PR_12, [plain("Extra")]], False),
    ],
)
def test_fake_holds_a_changes_rows_to_its_head_as_the_change_left_it(
    rows: list[list[dict[str, Any]]], admitted: bool
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    at = head(guard, "alice", "pr_open", pr=12)
    label = [section(*byline("alice", "change"), plain(" "))]
    content = change("alice", at, *rows) if rows else built(reply("alice", "change", at, thread_ts=at), label)
    if admitted:
        assert send(guard, "chat.postMessage", content)["ok"]
        return
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", content)
    assert len(guard.violations) == 1 and SHAPE_WHY in guard.violations[0]


@pytest.mark.parametrize(
    ("variant", "admitted"),
    [
        ("as written", True),
        ("its rows", True),
        ("about no head", True),
        ("a status row", False),
        ("rows out of order", False),
        ("owners swapped", False),
        ("another title", False),
        ("lead unbolded", False),
        ("lead reworded", False),
        ("about it twice", False),
    ],
)
def test_fake_holds_a_hand_to_its_lead_whom_it_asks_about_what_and_its_rows(variant: str, admitted: bool) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    raised, other = head(guard, "alice", "needs_person", pr=12), head(guard, "bob")
    asking = ("UALICE1",) if variant == "about no head" else ("UALICE1", "UBOB1")
    rows = {
        "its rows": (PR_12, GOAL),
        "a status row": (moved("arrow_forward", "raised_hand", "Needs a person"),),
        "rows out of order": (GOAL, PR_12),
    }.get(variant, ())
    content = hand(guard, "alice", raised, *asking, about=None if variant == "about no head" else other, rows=rows)
    sections = content["blocks"][0]["elements"]
    line = sections[0]["elements"]
    match variant:
        case "owners swapped":
            line[6], line[8] = BOB, ALICE
        case "another title":
            line[10] = {**line[10], "text": "[bob] other work"}
        case "lead unbolded":
            line[4] = plain("Needs a person:")
        case "lead reworded":
            line[4] = bold("Asks:")
        case "about it twice":
            line[11:11] = line[9:11]
    content = built(content, sections)
    if admitted:
        assert send(guard, "chat.postMessage", content)["ok"]
        return
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", content)
    assert len(guard.violations) == 1 and SHAPE_WHY in guard.violations[0]


def test_fake_refuses_a_change_that_reaches_needs_person() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    raised = head(guard, "alice", "needs_person")
    with pytest.raises(ConfinementViolation):
        send(
            guard, "chat.postMessage", change("alice", raised, moved("arrow_forward", "raised_hand", "Needs a person"))
        )
    assert len(guard.violations) == 1 and SHAPE_WHY in guard.violations[0]
    # A change while a head waits for a person, of another field, is one update_work writes.
    assert send(guard, "chat.postMessage", change("alice", raised))["ok"]


BOLD = {"style": {"bold": True}}


@pytest.mark.parametrize(
    ("variant", "why"),
    [
        ("a change's quoted note", "never builds"),
        ("a hand's quoted question", "never builds"),
        ("a hand's mention", "never builds"),
        ("a hand's about link", "never builds"),
        ("a status row's emoji", "never builds"),
        ("a PR row's link", "never builds"),
        ("a refs line's link", "never builds"),
        ("a note's text in italics", "never builds"),
        ("a goal row's value", SHAPE_WHY),
        ("a refs line's separator", SHAPE_WHY),
        ("a note's text in bold", SHAPE_WHY),
        ("a pointer's sentence", SHAPE_WHY),
    ],
)
def test_fake_refuses_style_wherever_a_shape_names_none(variant: str, why: str) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    raised, working, other = (
        head(guard, "alice", "needs_person"),
        head(guard, "alice", "pr_open", pr=12),
        head(guard, "bob"),
    )
    note = reply("alice", "note", working, thread_ts=working)
    content = {
        "a change's quoted note": built(
            reply("alice", "change", working, thread_ts=working),
            [
                section(*byline("alice", "change"), plain(" "), *GOAL, *NOTE, BREAK),
                {**QUOTE, "elements": [bold("why")]},
            ],
        ),
        "a hand's quoted question": hand(guard, "alice", raised, "UALICE1"),
        "a hand's mention": hand(guard, "alice", raised, "UALICE1", "UBOB1", about=other),
        "a hand's about link": hand(guard, "alice", raised, "UALICE1", "UBOB1", about=other),
        "a status row's emoji": change("alice", working, [*OPENED[:2], {**OPENED[2], **BOLD}, *OPENED[3:]]),
        "a PR row's link": change("alice", working, [*PR_12[:2], {**PR_12[2], **BOLD}]),
        "a refs line's link": built(note, [section(*byline("alice"), LONG, BREAK, *refs({**PULL, **BOLD}))]),
        "a note's text in italics": built(note, [section(*byline("alice"), {**LONG, "style": {"italic": True}})]),
        "a goal row's value": change("alice", working, [bold("Goal:"), bold(" a goal")]),
        "a refs line's separator": built(
            note, [section(*byline("alice"), LONG, BREAK, *refs(PULL, ISSUE)[:3], bold(" · "), ISSUE)]
        ),
        "a note's text in bold": built(note, [section(*byline("alice"), bold(LONG["text"]))]),
    }.get(variant)
    if content is None:
        asked = send(guard, "chat.postMessage", hand(guard, "alice", raised, "UALICE1", "UBOB1", about=other))["ts"]
        content = pointer("alice", raised, asked, other)
        content["blocks"][0]["elements"][0]["elements"][3] |= BOLD
    first, *rest = content["blocks"][0]["elements"]
    if variant == "a hand's quoted question":
        rest[0] = {**rest[0], "elements": [bold("why")]}
    elif variant == "a hand's mention":
        first["elements"][6] |= BOLD
    elif variant == "a hand's about link":
        first["elements"][10] |= BOLD
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", built(content, [first, *rest]))
    assert len(guard.violations) == 1 and why in guard.violations[0]


def test_fake_refuses_a_reply_marked_for_another_kind_or_not_at_all() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    working = head(guard, "alice")
    for marker in ("hand", "x", None):
        sections = change("alice", working)["blocks"][0]["elements"]
        first = sections[0]["elements"]
        if marker is None:
            del first[:2]
        else:
            first[0] = {"type": "emoji", "name": marker}
        with pytest.raises(ConfinementViolation):
            send(guard, "chat.postMessage", built(reply("alice", "change", working, thread_ts=working), sections))
    assert len(guard.violations) == 3 and all(SHAPE_WHY in why for why in guard.violations)


@pytest.mark.parametrize(("event", "marker"), [("caller", "hand"), ("reply", "repeat"), ("head", "point_right")])
def test_fake_refuses_a_marker_anywhere_but_first_on_a_reply_of_its_kind(event: str, marker: str) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    working = head(guard, "alice")
    content = {
        "caller": named(POST),
        "reply": change("alice", working),
        "head": named(
            {
                **POST,
                "metadata": work("alice"),
                "blocks": post([*byline("alice"), *TITLE, *NO_PR, *STATUS, *HEAD_FIELDS]),
            }
        ),
    }[event]
    if event == "head":
        content["text"] = drawn(content["blocks"][0]["elements"][0]["elements"])
    content["blocks"][0]["elements"][0]["elements"].append({"type": "emoji", "name": marker})
    content["text"] += f":{marker}:"
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", content)
    why = HEAD_WHY if event == "head" else SHAPE_WHY
    assert len(guard.violations) == 1 and why in guard.violations[0]


def test_fake_admits_a_hand_about_a_head_without_an_owner_that_mentions_the_callers_owner_alone() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    raised, other = head(guard, "alice", "needs_person"), head(guard, "carol")
    assert send(guard, "chat.postMessage", hand(guard, "alice", raised, "UALICE1", about=other))["ok"]
    assert guard.violations == []


@pytest.mark.parametrize(("target", "label"), [("reply", "alice"), ("head", "bob"), ("legacy", "alice")])
def test_fake_refuses_an_edit_that_unmakes_or_relabels_a_head(target: str, label: str) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL)
    alice = head(guard, "alice")
    targets = {
        "head": alice,
        "reply": ours(guard, work("alice"), thread_ts=alice),
        "legacy": str(guard.add("[alice] old", user="UBOT", bot_id=BOT_ID)["ts"]),
    }
    edit = {key: POST[key] for key in ("channel", "text", "parse", "blocks")}
    edit.update(ts=targets[target], link_names=False, metadata=work(label))
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": JSON}
    with httpx.Client(transport=guard.transport) as client, pytest.raises(ConfinementViolation):
        client.post(f"{API}chat.update", content=json.dumps(edit).encode(), headers=headers)
    assert "must stay a head of the same label" in guard.violations[0]


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"ts": None}, "something other than a head"),
        ({"ts": "1796745000.000001", "metadata": update("alice", "change", THREAD)}, "something other than a head"),
        ({"metadata": {"event_type": "xcomms_work", "event_payload": {"v": 1, "label": "alice"}}}, "malformed"),
        ({"blocks": json.loads(leaves({"type": "user", "user_id": "UALICE1"}))["blocks"]}, "mentions"),
        ({"text": None}, "escaped string"),
        ({"text": "a\u2028b"}, "escaped string"),
        ({"metadata": work("alice", goal="x" * 141)}, "malformed"),
        ({"metadata": work("alice", branch="bad..name")}, "malformed"),
        ({"metadata": work("alice", pr=2**53)}, "malformed"),
    ],
)
def test_fake_refuses_an_edit_that_is_not_a_whole_head(change: dict[str, Any], why: str) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    edit = {key: POST[key] for key in ("channel", "text", "parse", "blocks")}
    edit.update(ts=head(guard, "alice", "needs_person"), link_names=False, metadata=work("alice"))
    edit.update(change)
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.update", {key: value for key, value in edit.items() if value is not None})
    assert why in guard.violations[0]


def test_socket_guard_refuses_traffic_off_loopback() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL)
    with guard_sockets(guard), socket.create_server(("127.0.0.1", 0)) as listener:
        with pytest.raises(ConfinementViolation):
            socket.getaddrinfo("slack.com", 443)
        with socket.socket() as sock, pytest.raises(ConfinementViolation):
            sock.connect(("192.0.2.1", 443))
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            with pytest.raises(ConfinementViolation):
                udp.sendto(b"x", ("192.0.2.1", 53))
            with pytest.raises(ConfinementViolation):
                udp.sendmsg([b"x"], [], 0, ("192.0.2.1", 53))
        for lookup in (socket.gethostbyname, socket.gethostbyname_ex):
            with pytest.raises(ConfinementViolation):
                lookup("slack.com")
        with pytest.raises(ConfinementViolation):
            socket.gethostbyaddr("192.0.2.1")
        with pytest.raises(ConfinementViolation):
            socket.getnameinfo(("192.0.2.1", 443), 0)
        with socket.create_connection(listener.getsockname()):
            pass
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.sendto(b"x", ("127.0.0.1", listener.getsockname()[1]))
    assert len(guard.violations) == 8
