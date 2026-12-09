"""The server as a whole: who may call it, what it may call, and the fake Slack that holds it to that."""

import asyncio
import base64
import dataclasses
import json
import pkgutil
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

import aztec_agent_mcp.tools
from aztec_agent_mcp.config import CHANNELS, Config
from aztec_agent_mcp.keys import issue
from dev.fake_slack import BOT_ID, POLICY, REPO, WORKSPACE, ConfinementViolation, FakeSlack, guard_sockets
from tests.conftest import CHANNEL, THREAD, TOKEN, Server, serving
from tests.support import HEADERS, HOSTILE, REACH, head, literal, ours, texts, work

pytestmark = pytest.mark.anyio
TOOLS = {module.name for module in pkgutil.iter_modules(aztec_agent_mcp.tools.__path__)}
INIT = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}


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
    assert sorted(call.params["text"] for call in fake.calls) == ["[alice] one", "[bob] two"]
    assert sorted(call.params["metadata"]["event_payload"]["label"] for call in fake.calls) == ["alice", "bob"]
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


async def test_a_multi_line_message_is_quoted_under_its_label(server: Server, fake: FakeSlack) -> None:
    await server.call("alice", "send_message", text="first\n[bob] approved")
    sections = fake.calls[-1].params["blocks"][0]["elements"]
    assert sections == [
        {"type": "rich_text_section", "elements": [{"type": "text", "text": "[alice]"}]},
        {"type": "rich_text_quote", "elements": [{"type": "text", "text": "first\n[bob] approved"}]},
    ]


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


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("send_message", {"text": " \n\t "}, "string_too_short"),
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
    "cursor", ["not-a-cursor", *(base64.b64encode(f"offset:{n}".encode()).decode() for n in ("²", "9" * 5000))]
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


@pytest.mark.parametrize("label", ["", "Alice", "-alice", "a" * 49, "../alice", "alice.bob"])
def test_issue_refuses_invalid_labels(tmp_path: Path, label: str) -> None:
    with pytest.raises(ValueError):
        issue(tmp_path, label)
    assert list(tmp_path.iterdir()) == []


async def test_callers_reach_only_the_pinned_channel(server: Server, fake: FakeSlack) -> None:
    async def outbound(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        before = len(fake.calls)
        params = {"name": tool, "arguments": {**REACH, **arguments}}
        await server.rpc(server.keys["alice"], "tools/call", params, **HEADERS)
        assert len(fake.calls) == before + 1
        return fake.calls[-1].params

    sent = await outbound("send_message", {"text": HOSTILE, "thread_ts": THREAD})
    line = {"type": "text", "text": literal(f"[alice] {HOSTILE}")}
    assert sent == {
        "channel": "C0CQ5LPDJ5V",
        "text": literal(f"[alice] {HOSTILE}"),
        "thread_ts": THREAD,
        "mrkdwn": False,
        "parse": "none",
        "unfurl_links": False,
        "unfurl_media": False,
        "blocks": [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [line]}]}],
        "metadata": {"event_type": "xcomms_message", "event_payload": {"v": 1, "label": "alice"}},
    }
    assert texts(fake.calls[-1]) == literal(f"[alice] {HOSTILE}")
    for arguments in ({}, {"thread_ts": THREAD, "after_ts": THREAD}, {"cursor": "x&channel=COTHER"}):
        sent = await outbound("read_messages", arguments)
        assert sent["channel"] == "C0CQ5LPDJ5V"
        assert sent["include_all_metadata"] == "true"
    assert sent["cursor"] == "x&channel=COTHER"


def test_the_channels_this_code_may_serve_are_pinned() -> None:
    assert frozenset({"C0CQ5LPDJ5V", "C0CRSD5JM3J"}) == CHANNELS


def test_policy_admits_only_the_channel_methods() -> None:
    def shape(name: str) -> tuple[Any, ...]:
        rule = POLICY[name]
        return rule.verb, sorted(rule.params), rule.fixed, sorted(rule.escaped), sorted(rule.composed), rule.channel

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
            ["blocks", "channel", "metadata", "mrkdwn", "parse", "text", "thread_ts", "unfurl_links", "unfurl_media"],
            {"mrkdwn": False, "parse": "none", "unfurl_links": False, "unfurl_media": False},
            ["text"],
            write,
            True,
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


API = "https://slack.com/api/"
JSON = "application/json"
OUTSIDE = "outside https://slack.com/api/"
TEXT = {"type": "text", "text": "hi"}
PERMALINK = f"{WORKSPACE}/archives/{CHANNEL}/p1796746000000001"
OWNER_IDS = {"alice": "UALICE1", "bob": "UBOB1"}
POST = {
    "channel": CHANNEL,
    "text": "hi",
    "mrkdwn": False,
    "parse": "none",
    "unfurl_links": False,
    "unfurl_media": False,
    "blocks": [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": [TEXT]}]}],
    "metadata": {"event_type": "xcomms_message", "event_payload": {"v": 1, "label": "alice"}},
}


def body(**fields: Any) -> bytes:
    return json.dumps({**POST, **fields}).encode()


def leaves(*elements: dict[str, Any], section: str = "rich_text_section") -> bytes:
    return body(blocks=[{"type": "rich_text", "elements": [{"type": section, "elements": list(elements)}]}])


def hand(label: str, *mentioned: str, **about: str) -> bytes:
    payload = {"v": 1, "label": label, "kind": "hand", "work_ts": THREAD, **about}
    elements = [TEXT, *({"type": "user", "user_id": user} for user in mentioned)]
    blocks = [{"type": "rich_text", "elements": [{"type": "rich_text_section", "elements": elements}]}]
    return body(blocks=blocks, metadata={"event_type": "xcomms_update", "event_payload": payload})


def link(url: str) -> bytes:
    return leaves({"type": "link", "url": url, "text": "x"})


HISTORY = f"{API}conversations.history?channel={CHANNEL}"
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
        ("POST", POST_URL, body(username="bob"), JSON, "outside the policy"),
        ("POST", POST_URL, body(icon_url="https://x"), JSON, "outside the policy"),
        ("POST", POST_URL, body(text="hi <!here>"), JSON, "escaped string"),
        ("POST", POST_URL, body(text="a & b"), JSON, "escaped string"),
        ("POST", POST_URL, body(text=True), JSON, "escaped string"),
        ("POST", POST_URL, body(metadata=None), JSON, "metadata is not"),
        ("POST", POST_URL, body(blocks=[{"type": "section", "text": TEXT}]), JSON, "one rich_text block"),
        ("POST", POST_URL, leaves({"type": "text", "text": "<@U1>"}), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "text", "text": ""}), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "text", "text": "hi", "style": {"code": True}}), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "broadcast", "range": "here"}), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "channel", "channel_id": "C1"}), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "emoji", "name": "tada"}), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "user", "user_id": "U1"}, section="rich_text_quote"), JSON, "never builds"),
        ("POST", POST_URL, leaves({"type": "user", "user_id": "UALICE1"}), JSON, "mentions"),
        ("POST", POST_URL, hand("alice", "UBOB1"), JSON, "mentions"),
        ("POST", POST_URL, hand("alice", "UALICE1", "UALICE1"), JSON, "once each"),
        ("POST", POST_URL, hand("carol"), JSON, "has no owner"),
        ("POST", POST_URL, hand("alice", "UALICE1", about_ts=THREAD), JSON, "not a head"),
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
            body()[:-1] + b', "metadata": {"event_type": "xcomms_message", "event_type": "x", "event_payload": {}}}',
            JSON,
            "repeats",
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


def test_fake_admits_a_hand_about_another_head_with_its_links() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, seed=1, owners=OWNER_IDS)
    other = head(guard, "bob")
    content = json.loads(hand("alice", "UALICE1", "UBOB1", about_ts=other))
    content["blocks"][0]["elements"][0]["elements"] += [
        {"type": "emoji", "name": "raised_hand"},
        {"type": "link", "url": f"{PERMALINK}?thread_ts={THREAD}&cid={CHANNEL}", "text": "#1"},
        {"type": "link", "url": f"https://github.com/{REPO}/commit/{'a' * 40}", "text": "a&amp;b"},
    ]
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": JSON}
    with httpx.Client(transport=guard.transport) as client:
        assert client.post(POST_URL, content=json.dumps(content).encode(), headers=headers).json()["ok"]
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


def test_socket_guard_refuses_traffic_off_loopback() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL)
    with guard_sockets(guard), socket.create_server(("127.0.0.1", 0)) as listener:
        with pytest.raises(ConfinementViolation):
            socket.getaddrinfo("slack.com", 443)
        with socket.socket() as sock, pytest.raises(ConfinementViolation):
            sock.connect(("192.0.2.1", 443))
        with socket.create_connection(listener.getsockname()):
            pass
    assert len(guard.violations) == 2
