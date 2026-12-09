"""The server as a whole: who may call it, what it may call, and the fake Slack that holds it to that."""

import asyncio
import base64
import dataclasses
import json
import pkgutil
import socket
import types
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

import aztec_agent_mcp.tools
from aztec_agent_mcp.compose import escape
from aztec_agent_mcp.config import CHANNELS, Config
from aztec_agent_mcp.context import ToolContext
from aztec_agent_mcp.keys import issue
from aztec_agent_mcp.tools import Tools, register_all
from dev.fake_slack import (
    BOT_ID,
    MARKERS,
    POLICY,
    REPO,
    WORKSPACE,
    ConfinementViolation,
    FakeSlack,
    guard_sockets,
    icon_for,
)
from tests.conftest import CHANNEL, THREAD, TOKEN, Server, serving
from tests.support import HEADERS, HOSTILE, REACH, head, last_post, ours, texts, update, work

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
    for sent in (":repeat: [alice] changed this work:", "\U0001f501 [alice] changed this work:"):
        await server.call("alice", "send_message", text=sent)
        read = (await server.call("bob", "read_messages"))["messages"][0]
        assert read["text"] == ":repeat: [alice] changed this work:" and "kind" not in read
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
        ("POST", POST_URL, meta("xcomms_work", status="done"), JSON, "malformed"),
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


def test_fake_admits_a_hand_about_another_head_with_its_links() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    raised, other = head(guard, "alice", "needs_person"), head(guard, "bob")
    content = reply("alice", "hand", raised, "UALICE1", "UBOB1", thread_ts=raised, about_ts=other)
    content["blocks"][0]["elements"][0]["elements"] += [
        {"type": "emoji", "name": "raised_hand"},
        {"type": "link", "url": f"{PERMALINK}?thread_ts={THREAD}&cid={CHANNEL}", "text": "#1"},
        {"type": "link", "url": f"https://github.com/{REPO}/commit/{'a' * 40}", "text": "a&b <@U1>"},
    ]
    content["text"] = shown("alice", "hand") + " hi@Alice Example@Bob Example:raised_hand:#1a&amp;b &lt;@U1&gt;"
    hand = send(guard, "chat.postMessage", asked(content))["ts"]
    # Bob's head may close between the hand and its pointer: the pointer still belongs beside the hand.
    guard.messages[other]["metadata"]["event_payload"]["status"] = "merged"
    pointer = reply("alice", "pointer", raised, thread_ts=other, about_ts=other)
    backlink = f"{WORKSPACE}/archives/{CHANNEL}/p{hand.replace('.', '')}?thread_ts={raised}&cid={CHANNEL}"
    pointer["blocks"][0]["elements"][0]["elements"].append({"type": "link", "url": backlink, "text": "the question"})
    assert send(guard, "chat.postMessage", pointer | {"text": shown("alice", "pointer") + " hithe question"})["ok"]
    assert send(guard, "chat.postMessage", reply("bob", "change", other, thread_ts=other))["ok"]
    assert send(guard, "chat.postMessage", reply("bob", "note", raised, thread_ts=raised))["ok"]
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
    assert len(guard.violations) == 1 and "alone in bold" in guard.violations[0]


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
    why = "alone in bold" if metadata["event_type"] != "xcomms_work" else HEAD_WHY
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
    why = "alone in bold" if metadata["event_type"] != "xcomms_work" else HEAD_WHY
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
        ("change", NOTE, False, False),
        ("change", [*NOTE, *NOTE], True, False),
        ("change", [bold("Note:")], True, False),
        ("change", [*NOTE, plain(" x")], True, False),
        ("change", [*NOTE, BREAK, plain("x")], True, False),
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
    content = (
        named({**POST, "blocks": post([*byline("alice"), SAID])})
        if kind is None
        else reply("alice", kind, at, *(["UALICE1"] if kind == "hand" else []), thread_ts=at)
    )
    sections = content["blocks"][0]["elements"]
    sections[0]["elements"] += [*lead, *([BREAK] if quoted else [])]
    content["text"] += "".join(leaf["text"] for leaf in lead) + ("\n&gt; why" if quoted else "")
    if quoted:
        sections.append({"type": "rich_text_quote", "elements": [plain("why")]})
    if admitted:
        assert send(guard, "chat.postMessage", content)["ok"]
        return
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", content)
    assert len(guard.violations) == 1 and "alone in bold" in guard.violations[0]


QUOTE = {"type": "rich_text_quote", "elements": [plain("why")]}
PULL = {"type": "link", "url": f"https://github.com/{REPO}/pull/1", "text": "PR #1"}
ISSUE = {"type": "link", "url": f"https://github.com/{REPO}/issues/2", "text": "issue #2"}
RUN = {"type": "link", "url": f"https://github.com/{REPO}/actions/runs/3", "text": "run 3"}
COMMIT = {"type": "link", "url": f"https://github.com/{REPO}/commit/{'a' * 40}", "text": "commit aaaaaaaaaaaa"}
POST_REF = {"type": "link", "url": PERMALINK, "text": "post 1796746000.000001"}
HAND = [SAID, {"type": "user", "user_id": "UALICE1"}]
# What said() quotes, a caller's text of more than one line, and text long enough to carry refs.
LINES = {"type": "rich_text_quote", "elements": [plain("tests pass on the branch\nand the build is green")]}
LONG = plain(" tests pass on the branch")
SHAPE_WHY = "as its tool builds one"


def asked(content: dict[str, Any]) -> dict[str, Any]:
    """A hand as update_work always posts it: its question quoted after its lead."""
    sections = content["blocks"][0]["elements"]
    sections[0]["elements"] += [*QUESTION, BREAK]
    sections.append(QUOTE)
    content["text"] += "\nQuestion:\n&gt; why"
    return content


def refs(*links: dict[str, Any]) -> list[dict[str, Any]]:
    """A refs line of `links` as post_update writes it."""
    return [plain("Refs: "), *(leaf for n, ref in enumerate(links) for leaf in [*([plain(" · ")] if n else []), ref])]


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
        ("change", [SAID], [], True),
        ("change", [SAID, *NOTE, BREAK], [QUOTE], True),
        ("hand", [*HAND, *QUESTION, BREAK], [QUOTE], True),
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
        ("note", [LONG, BREAK, plain("Refs: ")], [], False),
        ("note", [LONG, BREAK, plain("Refs:"), PULL], [], False),
        ("note", [LONG, BREAK, plain("Refs: "), PULL, plain(", "), COMMIT], [], False),
        ("note", [LONG, BREAK, *refs(PULL), plain(" · ")], [], False),
        ("note", [LONG, BREAK, *refs(PULL), plain(" · "), plain("x")], [], False),
        (None, [BREAK], [QUOTE], False),
        ("hand", HAND, [], False),
        ("change", [SAID], [section(plain("Extra"))], False),
        ("change", [SAID, BREAK], [QUOTE], False),
        ("change", [SAID, *NOTE, BREAK], [QUOTE, section(*refs(PULL))], False),
        ("hand", [*HAND, *QUESTION, BREAK], [QUOTE, section(*refs(PULL))], False),
    ],
)
def test_fake_holds_a_post_to_a_shape_its_tool_builds_for_its_kind(
    kind: str | None, first: list[dict[str, Any]], rest: list[dict[str, Any]], admitted: bool
) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    raised, working = head(guard, "alice", "needs_person"), head(guard, "alice")
    at = raised if kind == "hand" else working
    sections = [section(*byline("alice", kind), *first), *rest]
    content = named(POST) if kind is None else reply("alice", kind, at, thread_ts=at)
    content |= {"blocks": [{"type": "rich_text", "elements": sections}], "text": said(sections)}
    if admitted:
        assert send(guard, "chat.postMessage", content)["ok"]
        return
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", content)
    assert len(guard.violations) == 1 and SHAPE_WHY in guard.violations[0]


def test_fake_refuses_a_pointer_with_a_quote() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    raised, other = head(guard, "alice", "needs_person"), head(guard, "bob")
    hand = reply("alice", "hand", raised, "UALICE1", "UBOB1", thread_ts=raised, about_ts=other)
    at = send(guard, "chat.postMessage", asked(hand))["ts"]
    backlink = f"{WORKSPACE}/archives/{CHANNEL}/p{at.replace('.', '')}?thread_ts={raised}&cid={CHANNEL}"
    question = {"type": "link", "url": backlink, "text": "the question"}
    sections = [section(*byline("alice", "pointer"), SAID, BREAK, question, BREAK), QUOTE]
    pointer = reply("alice", "pointer", raised, thread_ts=other, about_ts=other)
    pointer |= {"blocks": [{"type": "rich_text", "elements": sections}], "text": said(sections)}
    with pytest.raises(ConfinementViolation):
        send(guard, "chat.postMessage", pointer)
    assert len(guard.violations) == 1 and SHAPE_WHY in guard.violations[0]


def test_fake_refuses_a_reply_marked_for_another_kind_or_not_at_all() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    working = head(guard, "alice")
    for marker in ("hand", "x", None):
        content = reply("alice", "change", working, thread_ts=working)
        first = content["blocks"][0]["elements"][0]["elements"]
        if marker is None:
            del first[:2]
        else:
            first[0] = {"type": "emoji", "name": marker}
        content["text"] = content["text"].replace(":repeat: ", f":{marker}: " if marker else "")
        with pytest.raises(ConfinementViolation):
            send(guard, "chat.postMessage", content)
    assert len(guard.violations) == 3 and all("alone in bold" in why for why in guard.violations)


@pytest.mark.parametrize(("event", "marker"), [("caller", "hand"), ("reply", "repeat"), ("head", "point_right")])
def test_fake_refuses_a_marker_anywhere_but_first_on_a_reply_of_its_kind(event: str, marker: str) -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    working = head(guard, "alice")
    content = {
        "caller": named(POST),
        "reply": reply("alice", "change", working, thread_ts=working),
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
    why = HEAD_WHY if event == "head" else "carries a marker"
    assert len(guard.violations) == 1 and why in guard.violations[0]


def test_fake_admits_a_hand_about_a_head_without_an_owner_that_mentions_the_callers_owner_alone() -> None:
    guard = FakeSlack(token=TOKEN, channel=CHANNEL, owners=OWNER_IDS)
    raised, other = head(guard, "alice", "needs_person"), head(guard, "carol")
    content = reply("alice", "hand", raised, "UALICE1", thread_ts=raised, about_ts=other)
    assert send(guard, "chat.postMessage", asked(content | {"text": shown("alice", "hand") + " hi@Alice Example"}))[
        "ok"
    ]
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
