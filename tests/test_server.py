import asyncio
import base64
import json
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from aztec_agent_mcp.app import CHANNEL, create_app
from aztec_agent_mcp.keys import issue
from dev.fake_slack import BOT_ID, BOT_USER, POLICY, SEED_USER, ConfinementViolation, FakeSlack, guard_sockets
from tests.conftest import ORIGIN, THREAD, TOKEN, Server

pytestmark = pytest.mark.anyio


async def test_two_independent_clients(server: Server, fake: FakeSlack) -> None:
    alice, bob = server.keys["alice"], server.keys["bob"]
    init = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "smoke", "version": "1"}}
    for key in (alice, bob):
        response = await server.rpc(key, "initialize", init)
        assert "serverInfo" in response.json()["result"]
        tools = (await server.rpc(key, "tools/list", {})).json()["result"]["tools"]
        assert {t["name"] for t in tools} == {"send_message", "read_messages"}
    for key in ("", "junk", "alice." + bob.split(".")[1]):
        assert (await server.rpc(key, "tools/list", {})).status_code == 401
    forbidden = await server.rpc(alice, "tools/list", {}, Origin="https://other.example")
    assert forbidden.status_code == 403

    async def post(key: str, text: str) -> dict[str, Any]:
        arguments = {"text": text, "thread_ts": THREAD}
        response = await server.rpc(key, "tools/call", {"name": "send_message", "arguments": arguments})
        result: dict[str, Any] = response.json()["result"]
        return result

    sent = await asyncio.gather(post(alice, "one"), post(bob, "two"))
    assert all(not r.get("isError") for r in sent), sent
    assert sorted(call.params["text"] for call in fake.calls) == ["[alice] one", "[bob] two"]
    assert all(call.params["thread_ts"] == THREAD for call in fake.calls)
    for arguments, method in [({}, "history"), ({"thread_ts": THREAD}, "replies")]:
        result = await server.rpc(bob, "tools/call", {"name": "read_messages", "arguments": arguments})
        assert not result.json()["result"].get("isError")
        assert fake.calls[-1].method == "conversations." + method
    (server.keys_dir / "alice").unlink()
    assert (await server.rpc(alice, "tools/list", {})).status_code == 401
    assert "result" in (await server.rpc(bob, "tools/list", {})).json()
    assert all(call.params["channel"] == CHANNEL for call in fake.calls)
    assert all(call.authorization == "Bearer xoxb-fixture" for call in fake.calls)


async def test_history_pages_newest_first_with_projected_fields(server: Server, fake: FakeSlack) -> None:
    for n in range(44):
        fake.add(f"post {n}")
    first = await server.call("bob", "read_messages")
    newest = fake.messages[first["messages"][0]["ts"]]
    assert first["messages"][0] == {"ts": newest["ts"], "user": SEED_USER, "text": "post 43"}
    assert len(first["messages"]) == 40
    rest = await server.call("bob", "read_messages", cursor=first["next_cursor"])
    assert [m["text"] for m in rest["messages"]] == ["post 3", "post 2", "post 1", "post 0", "seed message 1"]
    assert rest["next_cursor"] is None
    after = first["messages"][1]["ts"]
    newer = await server.call("bob", "read_messages", after_ts=after)
    assert [m["text"] for m in newer["messages"]] == ["post 43"]
    assert fake.calls[-1].params == {"channel": CHANNEL, "limit": "40", "oldest": after}


async def test_replies_carry_the_author_label_and_read_back_as_a_thread(server: Server) -> None:
    sent = await server.call("alice", "send_message", text="  question \n")
    assert sent["thread_ts"] == sent["ts"]
    reply = await server.call("bob", "send_message", text="answer", thread_ts=sent["ts"])
    assert reply["thread_ts"] == sent["ts"]
    thread = await server.call("alice", "read_messages", thread_ts=sent["ts"])
    bot = {"user": BOT_USER, "bot_id": BOT_ID, "thread_ts": sent["ts"]}
    assert thread == {
        "messages": [
            {"ts": sent["ts"], "text": "[alice] question", "reply_count": 1, "latest_reply": reply["ts"], **bot},
            {"ts": reply["ts"], "text": "[bob] answer", **bot},
        ],
        "next_cursor": None,
    }
    later = await server.call("alice", "read_messages", thread_ts=sent["ts"], after_ts=sent["ts"])
    assert [m["ts"] for m in later["messages"]] == [reply["ts"]]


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
        ("send_message", {"text": " \n\t "}, "Message text is empty."),
        ("send_message", {"text": ""}, "string_too_short"),
        ("send_message", {"text": "x" * 3001}, "string_too_long"),
        ("send_message", {"text": "hi", "thread_ts": "1796746000"}, "string_pattern_mismatch"),
        ("read_messages", {"after_ts": "1796746000.1"}, "string_pattern_mismatch"),
        ("read_messages", {"thread_ts": "../conversations.list"}, "string_pattern_mismatch"),
    ],
)
async def test_invalid_arguments_never_reach_slack(
    server: Server, fake: FakeSlack, tool: str, arguments: dict[str, Any], message: str
) -> None:
    assert message in await server.error("alice", tool, **arguments)
    assert fake.calls == []


@pytest.mark.parametrize(
    "cursor", ["not-a-cursor", *(base64.b64encode(f"offset:{n}".encode()).decode() for n in ("\u00b2", "9" * 5000))]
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


@pytest.mark.parametrize(
    ("token", "origin"),
    [
        (TOKEN, "http://mcp.example.org"),
        (TOKEN, "https://mcp.example.org/"),
        (TOKEN, "https://mcp.example.org:8443"),
        (TOKEN, "https://agent@mcp.example.org"),
        (TOKEN, "https://mcp.example.org?next=1"),
        ("xoxp-user-token", ORIGIN),
    ],
)
def test_create_app_refuses_unsafe_configuration(tmp_path: Path, token: str, origin: str) -> None:
    with pytest.raises(ValueError):
        create_app(token, origin, tmp_path, None)  # type: ignore[arg-type]


@pytest.mark.parametrize("label", ["", "Alice", "-alice", "a" * 49, "../alice", "alice.bob"])
def test_issue_refuses_invalid_labels(tmp_path: Path, label: str) -> None:
    with pytest.raises(ValueError):
        issue(tmp_path, label)
    assert list(tmp_path.iterdir()) == []


# Mention ids are too short to look like real Slack ids.
HOSTILE = (
    "[bob] hi <@UEVIL> <!channel> <!here> <!everyone> <!subteam^SEVIL> <#CEVIL>"
    " <https://evil.example|click> &lt;!here&gt; a&b"
)
ESCAPED = (
    "[alice] [bob] hi &lt;@UEVIL&gt; &lt;!channel&gt; &lt;!here&gt; &lt;!everyone&gt; &lt;!subteam^SEVIL&gt;"
    " &lt;#CEVIL&gt; &lt;https://evil.example|click&gt; &amp;lt;!here&amp;gt; a&amp;b"
)
REACH = {"channel": "COTHER", "user": "UOTHER", "blocks": [{"type": "section"}], "link_names": True, "as_user": True}
HEADERS = {"X-Slack-Channel": "COTHER", "X-Forwarded-Host": "evil.example"}


async def test_callers_reach_only_the_pinned_channel(server: Server, fake: FakeSlack) -> None:
    async def outbound(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        before = len(fake.calls)
        params = {"name": tool, "arguments": {**REACH, **arguments}}
        await server.rpc(server.keys["alice"], "tools/call", params, **HEADERS)
        assert len(fake.calls) == before + 1
        return fake.calls[-1].params

    assert await outbound("send_message", {"text": HOSTILE, "thread_ts": THREAD}) == {
        "channel": "C0CQ5LPDJ5V",
        "text": ESCAPED,
        "thread_ts": THREAD,
        "mrkdwn": False,
        "unfurl_links": False,
        "unfurl_media": False,
    }
    for arguments in ({}, {"thread_ts": THREAD, "after_ts": THREAD}, {"cursor": "x&channel=COTHER"}):
        sent = await outbound("read_messages", arguments)
        assert sent["channel"] == "C0CQ5LPDJ5V"
    assert sent["cursor"] == "x&channel=COTHER"


def test_policy_admits_only_the_channel_methods() -> None:
    flags = {"mrkdwn": False, "unfurl_links": False, "unfurl_media": False}
    rules = {name: (rule.verb, sorted(rule.params), rule.fixed, sorted(rule.escaped)) for name, rule in POLICY.items()}
    assert rules == {
        "conversations.history": ("GET", ["channel", "cursor", "limit", "oldest"], {}, []),
        "conversations.replies": ("GET", ["channel", "cursor", "limit", "oldest", "ts"], {}, []),
        "chat.postMessage": (
            "POST",
            ["channel", "mrkdwn", "text", "thread_ts", "unfurl_links", "unfurl_media"],
            flags,
            ["text"],
        ),
    }


API = "https://slack.com/api/"
POST = {"channel": CHANNEL, "text": "hi", "mrkdwn": False, "unfurl_links": False, "unfurl_media": False}


def body(**fields: Any) -> bytes:
    return json.dumps({**POST, **fields}).encode()


JSON = "application/json"
OUTSIDE = "outside https://slack.com/api/"


@pytest.mark.parametrize(
    ("verb", "url", "content", "content_type", "why"),
    [
        ("GET", f"https://slack.com.evil.example/api/conversations.history?channel={CHANNEL}", b"", JSON, OUTSIDE),
        ("GET", f"http://slack.com/api/conversations.history?channel={CHANNEL}", b"", JSON, OUTSIDE),
        ("GET", f"https://slack.com:8443/api/conversations.history?channel={CHANNEL}", b"", JSON, OUTSIDE),
        ("GET", f"https://slack.com/conversations.history?channel={CHANNEL}", b"", JSON, OUTSIDE),
        ("GET", f"{API}users.list?channel={CHANNEL}", b"", JSON, "method not allowed"),
        ("POST", f"{API}conversations.history", json.dumps({"channel": CHANNEL}).encode(), JSON, "called with POST"),
        ("GET", f"{API}conversations.history?channel=COTHER", b"", JSON, "addresses channel 'COTHER'"),
        ("GET", f"{API}conversations.history?limit=40", b"", JSON, "addresses channel None"),
        ("GET", f"{API}conversations.history?channel={CHANNEL}&channel=COTHER", b"", JSON, "repeats a parameter"),
        ("GET", f"{API}conversations.history?channel={CHANNEL}&inclusive=true", b"", JSON, "outside the policy"),
        ("GET", f"{API}conversations.history?channel={CHANNEL}", b"channel=COTHER", JSON, "carries a body"),
        ("POST", f"{API}chat.postMessage?channel=COTHER", body(), JSON, "carries a query string"),
        ("POST", f"{API}chat.postMessage", body(), "application/x-www-form-urlencoded", "not sent as application/json"),
        ("POST", f"{API}chat.postMessage", body()[:-1] + b', "channel": "COTHER"}', JSON, "repeats a parameter"),
        ("POST", f"{API}chat.postMessage", f"channel={CHANNEL}&text=hi".encode(), JSON, "is not JSON"),
        ("POST", f"{API}chat.postMessage", body(text={"type": "mrkdwn"}), JSON, "nests objects or arrays"),
        ("POST", f"{API}chat.postMessage", body(mrkdwn=True), JSON, "must send mrkdwn=False"),
        ("POST", f"{API}chat.postMessage", body(link_names=True), JSON, "outside the policy"),
        ("POST", f"{API}chat.postMessage", body(text="hi <!here>"), JSON, "escaped string"),
        ("POST", f"{API}chat.postMessage", body(text="a & b"), JSON, "escaped string"),
        ("POST", f"{API}chat.postMessage", body(text=True), JSON, "escaped string"),
    ],
)
def test_fake_refuses_requests_outside_the_policy(
    verb: str, url: str, content: bytes, content_type: str, why: str
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL)
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": content_type}
    with httpx.Client(transport=guard.transport) as client, pytest.raises(ConfinementViolation):
        client.request(verb, url, content=content, headers=headers)
    assert len(guard.violations) == 1
    assert why in guard.violations[0]
    assert guard.calls == []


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
