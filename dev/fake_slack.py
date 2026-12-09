"""In-memory Slack Web API for tests and local runs, confined to what the server may call.

The server exists so agents reach one channel and nothing else in the workspace. The fake enforces that on every
request: `POLICY` lists the only methods, verbs and parameters allowed, and `channel` is the only channel. Every
write is checked in full: one `rich_text` block of the four element types the server builds, every string escaped,
`user` elements only in a raised hand and exactly for the owners that hand concerns, links only to this channel or the
configured repository, and metadata of this app's three event types. An edit must keep a head a head of the same
label. Anything else is recorded in `violations` and raised as `ConfinementViolation`. The server reports an
unexpected exception as a tool error, so callers must also assert `violations == []` afterwards.

The fake checks its own rules independently of the server's models, so a mistake in one is not repeated in the other.

Response shapes follow Slack's reference:
https://docs.slack.dev/reference/methods/auth.test/
https://docs.slack.dev/reference/methods/conversations.history/
https://docs.slack.dev/reference/methods/conversations.replies/
https://docs.slack.dev/reference/methods/chat.postMessage/
https://docs.slack.dev/reference/methods/chat.update/
https://docs.slack.dev/messaging/message-metadata/
https://docs.slack.dev/reference/block-kit/blocks/rich-text-block/
https://docs.slack.dev/apis/web-api/pagination/
https://docs.slack.dev/apis/web-api/rate-limits/

Choices the docs leave open, not checked against real Slack: history lists newest first and leaves thread replies
out; replies starts with the parent, which counts toward `limit` and is dropped by `oldest` like any reply, and a
reply's ts reads its whole thread; posting to an unknown `thread_ts` fails with `thread_not_found`, and posting to a
reply's ts joins that reply's thread; metadata comes back exactly as sent; cursors are opaque offsets.
"""

import base64
import contextlib
import decimal
import ipaddress
import itertools
import json
import re
import socket
from collections import defaultdict, deque
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, NoReturn

import httpx

BOT_USER = "UBOT"
BOT_ID = "BBOT"
APP_ID = "ABOT"
SEED_USER = "UHUMAN"
WORKSPACE = "https://fake-workspace.slack.com"
REPO = "example-org/example-repo"
EPOCH = 1796746000
EVENTS = frozenset({"xcomms_work", "xcomms_update", "xcomms_message"})
EMOJI = frozenset({"arrow_forward", "twisted_rightwards_arrows", "raised_hand", "white_check_mark", "x"})
LABEL = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
TS = r"[0-9]{10,}\.[0-9]{6}"


class ConfinementViolation(AssertionError):
    """A request the server must never make."""


@dataclass(frozen=True)
class Rule:
    verb: str
    params: frozenset[str]
    # Must be sent, with exactly this type and value.
    fixed: dict[str, Any] = field(default_factory=dict)
    escaped: frozenset[str] = frozenset()
    # Required on every call, the only parameters that may hold objects or arrays, and checked in full.
    composed: frozenset[str] = frozenset()
    channel: bool = True


READ = {"include_all_metadata": "true"}
WRITE = frozenset({"blocks", "metadata"})
# Kept apart from the handlers, so adding a handler never widens what the server may call.
POLICY: dict[str, Rule] = {
    "auth.test": Rule("GET", frozenset(), channel=False),
    "conversations.history": Rule(
        "GET", frozenset({"channel", "limit", "oldest", "cursor", "include_all_metadata"}), READ
    ),
    "conversations.replies": Rule(
        "GET", frozenset({"channel", "ts", "limit", "oldest", "cursor", "include_all_metadata"}), READ
    ),
    "chat.postMessage": Rule(
        "POST",
        frozenset({"channel", "text", "thread_ts", "mrkdwn", "parse", "unfurl_links", "unfurl_media", *WRITE}),
        # Slack's defaults would turn posted text into markup, links and previews.
        {"mrkdwn": False, "parse": "none", "unfurl_links": False, "unfurl_media": False},
        # Slack reads <...> as mentions and links, so only the &amp; &lt; &gt; entities may appear.
        frozenset({"text"}),
        WRITE,
    ),
    "chat.update": Rule(
        "POST",
        frozenset({"channel", "ts", "text", "parse", "link_names", *WRITE}),
        # chat.update parses as a client would unless told otherwise.
        {"parse": "none", "link_names": False},
        frozenset({"text"}),
        WRITE,
    ),
}
UNESCAPED = re.compile(r"[<>]|&(?!(?:amp|lt|gt);)")
READ_MAX = 200


@dataclass(frozen=True)
class Call:
    method: str
    params: dict[str, Any]
    authorization: str


@dataclass(frozen=True)
class _Fault:
    status: int | None
    retry_after: int | None
    error: str | None
    exc: Exception | None
    warning: str | None


class _Rejected(Exception):
    def __init__(self, error: str):
        self.error = error


class _Object(list[tuple[str, Any]]):
    """A JSON object as parsed, keys in order and duplicates kept, so a repeated key can be refused."""


def _ts(message: Mapping[str, Any]) -> decimal.Decimal:
    return decimal.Decimal(message["ts"])


class FakeSlack:
    def __init__(
        self,
        *,
        token: str,
        channel: str,
        seed: int = 0,
        policy: dict[str, Rule] = POLICY,
        repo: str = REPO,
        owners: Mapping[str, str] | None = None,
    ):
        self.token = token
        self.channel = channel
        self.policy = policy
        # Label to member id, as the host's owner files say: the only people a raised hand may mention.
        self.owners = dict(owners or {})
        self.messages: dict[str, dict[str, Any]] = {}
        self.calls: list[Call] = []
        self.violations: list[str] = []
        self._faults: dict[str, deque[_Fault]] = defaultdict(deque)
        self._seq = itertools.count(1)
        self._permalink = re.compile(
            rf"{re.escape(WORKSPACE)}/archives/{channel}/p[0-9]{{16,}}(?:\?thread_ts={TS}&cid={channel})?"
        )
        pages = r"(?:pull|issues|actions/runs)/[1-9][0-9]*|commit/[0-9a-f]{40}"
        self._repo_page = re.compile(rf"https://github\.com/{re.escape(repo)}/(?:{pages})")
        self._handlers = {
            "auth.test": self._auth_test,
            "conversations.history": self._history,
            "conversations.replies": self._replies,
            "chat.postMessage": self._post_message,
            "chat.update": self._update,
        }
        for n in range(seed):
            self.add(f"seed message {n + 1}")

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def now(self) -> float:
        """A moment after the newest message: a server clock that agrees with the fake's timestamps."""
        return float(max((_ts(m) for m in self.messages.values()), default=decimal.Decimal(EPOCH))) + 1

    def add(
        self,
        text: str,
        *,
        user: str | None = SEED_USER,
        thread_ts: str | None = None,
        ts: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        """Store a message as Slack would after a successful post, and return it. `fields` sets anything else Slack
        stores (bot_id, app_id, subtype, metadata, blocks), so tests can plant posts no server would write."""
        ts = ts or self._next_ts()
        message: dict[str, Any] = {"type": "message", "ts": ts, "text": text}
        if user is not None:
            message["user"] = user
        message.update(fields)
        if thread_ts is not None:
            root = self._root(self.messages[thread_ts])
            message["thread_ts"] = root["ts"]
            root["thread_ts"] = root["ts"]
            root["reply_count"] = root.get("reply_count", 0) + 1
            root["latest_reply"] = max(ts, root.get("latest_reply", ts), key=decimal.Decimal)
        self.messages[ts] = message
        return message

    def fail_next(
        self,
        method: str,
        *,
        status: int | None = None,
        retry_after: int | None = None,
        error: str | None = None,
        exc: Exception | None = None,
        warning: str | None = None,
    ) -> None:
        """Fail the next allowed call to `method`: transport exception, HTTP status, `ok: false` error, or a
        `warning` on an answer that is otherwise a success."""
        self._faults[method].append(_Fault(status, retry_after, error, exc, warning))

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, params = self._check(request)
        authorization = request.headers.get("authorization", "")
        self.calls.append(Call(method, params, authorization))
        fault = self._faults[method].popleft() if self._faults[method] else None
        if fault is not None and fault.warning is None:
            if fault.exc is not None:
                raise fault.exc
            if fault.status is not None:
                headers = {} if fault.retry_after is None else {"Retry-After": str(fault.retry_after)}
                return httpx.Response(fault.status, headers=headers)
            return httpx.Response(200, json={"ok": False, "error": fault.error})
        try:
            if authorization != f"Bearer {self.token}":
                raise _Rejected("invalid_auth")
            body = self._handlers[method](params)
        except _Rejected as rejected:
            body = {"ok": False, "error": rejected.error}
        if fault is not None:
            body["warning"] = fault.warning
        return httpx.Response(200, json=body)

    def violation(self, why: str) -> NoReturn:
        self.violations.append(why)
        raise ConfinementViolation(why)

    def _check(self, request: httpx.Request) -> tuple[str, dict[str, Any]]:
        url = request.url
        if (url.scheme, url.host, url.port) != ("https", "slack.com", None) or not url.path.startswith("/api/"):
            self.violation(f"request outside https://slack.com/api/: {url}")
        method = url.path.removeprefix("/api/")
        rule = self.policy.get(method) or self.violation(f"method not allowed: {method}")
        if request.method != rule.verb:
            self.violation(f"{method} called with {request.method}")
        items: list[tuple[str, Any]]
        if rule.verb == "GET":
            if request.content:
                self.violation(f"{method} carries a body")
            items = url.params.multi_items()
        else:
            if url.query:
                self.violation(f"{method} carries a query string")
            if request.headers.get("content-type", "").partition(";")[0].strip() != "application/json":
                self.violation(f"{method} body is not sent as application/json")
            items = self._json_pairs(method, request.content)
        names = [name for name, _ in items]
        if len(names) != len(set(names)):
            self.violation(f"{method} repeats a parameter: {names}")
        params = dict(items)
        if extra := set(params) - rule.params:
            self.violation(f"{method} sends parameters outside the policy: {sorted(extra)}")
        if rule.channel and params.get("channel") != self.channel:
            self.violation(f"{method} addresses channel {params.get('channel')!r}")
        for name, value in rule.fixed.items():
            sent = params.get(name)
            if name not in params or type(sent) is not type(value) or sent != value:
                self.violation(f"{method} must send {name}={value!r}, sent {sent!r}")
        for name, value in params.items():
            if isinstance(value, list) and name not in rule.composed:
                self.violation(f"{method} body nests objects or arrays in {name}")
        for name in rule.escaped:
            value = params.get(name, "")
            if not isinstance(value, str) or UNESCAPED.search(value):
                self.violation(f"{method} sends {name} that is not an escaped string")
        if missing := rule.composed - set(params):
            self.violation(f"{method} must send {sorted(missing)}")
        limit = params.get("limit")
        if limit is not None and not (isinstance(limit, str) and limit.isdecimal() and 0 < int(limit) <= READ_MAX):
            self.violation(f"{method} asks for limit {limit!r}")
        for name in rule.composed:
            params[name] = self._plain(method, params[name])
        if rule.composed:
            self._check_write(method, params)
        return method, params

    def _json_pairs(self, method: str, content: bytes) -> list[tuple[str, Any]]:
        try:
            pairs = json.loads(content, object_pairs_hook=_Object)
        except ValueError:
            self.violation(f"{method} body is not JSON")
        if not isinstance(pairs, _Object):
            self.violation(f"{method} body is not a JSON object")
        return list(pairs)

    def _plain(self, method: str, value: Any) -> Any:
        if isinstance(value, _Object):
            keys = [key for key, _ in value]
            if len(keys) != len(set(keys)):
                self.violation(f"{method} repeats a key: {keys}")
            return {key: self._plain(method, inner) for key, inner in value}
        if isinstance(value, list):
            return [self._plain(method, inner) for inner in value]
        return value

    def _check_write(self, method: str, params: dict[str, Any]) -> None:
        users, urls = self._check_blocks(method, params["blocks"])
        event, payload = self._check_metadata(method, params["metadata"])
        expected: set[str] = set()
        if event == "xcomms_update" and payload.get("kind") == "hand":
            expected.add(self._owner_id(method, payload["label"]))
            if "about_ts" in payload:
                expected.add(self._owner_id(method, self._head_label(method, payload["about_ts"])))
        if len(users) != len(set(users)) or set(users) != expected:
            self.violation(f"{method} mentions {users}, where only {sorted(expected)} may be, once each")
        for url in urls:
            if not (self._permalink.fullmatch(url) or self._repo_page.fullmatch(url)):
                self.violation(f"{method} links to {url!r}")
        if method == "chat.update":
            self._check_edit(params)

    def _check_blocks(self, method: str, blocks: Any) -> tuple[list[str], list[str]]:
        """The users mentioned and the URLs linked; anything the composer never builds is a violation."""
        users: list[str] = []
        urls: list[str] = []
        block = blocks[0] if isinstance(blocks, list) and len(blocks) == 1 else None
        sections = block.get("elements") if isinstance(block, dict) and block.keys() == {"type", "elements"} else None
        if block is None or block.get("type") != "rich_text" or not isinstance(sections, list) or not sections:
            self.violation(f"{method} blocks are not one rich_text block")
        for section in sections:
            quote = isinstance(section, dict) and section.get("type") == "rich_text_quote"
            leaves = section.get("elements") if isinstance(section, dict) else None
            if (
                not (quote or section.get("type") == "rich_text_section")
                or section.keys() != {"type", "elements"}
                or not isinstance(leaves, list)
                or not leaves
            ):
                self.violation(f"{method} sends a rich_text element the composer never builds: {section!r}")
            for leaf in leaves:
                kind = leaf.get("type") if isinstance(leaf, dict) else None
                keys = leaf.keys() if isinstance(leaf, dict) else set()
                if kind == "text" and keys <= {"type", "text", "style"} and self._escaped(leaf.get("text")):
                    if "style" not in leaf or (not quote and leaf["style"] == {"bold": True}):
                        continue
                elif quote:
                    pass
                elif kind == "emoji" and keys == {"type", "name"} and leaf["name"] in EMOJI:
                    continue
                elif kind == "user" and keys == {"type", "user_id"} and isinstance(leaf["user_id"], str):
                    users.append(leaf["user_id"])
                    continue
                elif kind == "link" and keys == {"type", "url", "text"} and self._escaped(leaf["text"]):
                    urls.append(str(leaf["url"]))
                    continue
                self.violation(f"{method} sends an element the composer never builds: {leaf!r}")
        return users, urls

    @staticmethod
    def _escaped(text: Any) -> bool:
        return isinstance(text, str) and bool(text) and not UNESCAPED.search(text)

    def _check_metadata(self, method: str, metadata: Any) -> tuple[str, dict[str, Any]]:
        if (
            not isinstance(metadata, dict)
            or metadata.keys() != {"event_type", "event_payload"}
            or metadata["event_type"] not in EVENTS
            or not isinstance(metadata["event_payload"], dict)
        ):
            self.violation(f"{method} metadata is not one of this app's events: {metadata!r}")
        payload: dict[str, Any] = metadata["event_payload"]
        version, label = payload.get("v"), payload.get("label")
        if (
            any(isinstance(value, dict | list) for value in payload.values())
            or type(version) is not int
            or version != 1
            or not (isinstance(label, str) and LABEL.fullmatch(label))
        ):
            self.violation(f"{method} metadata payload is malformed: {payload!r}")
        return str(metadata["event_type"]), payload

    def _owner_id(self, method: str, label: str) -> str:
        return self.owners.get(label) or self.violation(f"{method} raises a hand for {label!r}, who has no owner")

    def _head_label(self, method: str, ts: str) -> str:
        message = self.messages.get(ts, {})
        metadata = message.get("metadata") or {}
        if message.get("bot_id") != BOT_ID or metadata.get("event_type") != "xcomms_work":
            self.violation(f"{method} raises a hand about {ts}, which is not a head")
        return str(metadata["event_payload"]["label"])

    def _check_edit(self, params: dict[str, Any]) -> None:
        target = self.messages.get(params["ts"])
        if target is None or target.get("bot_id") != BOT_ID:
            return  # Slack's own answer, from the handler.
        old = target.get("metadata") or {}
        new = params["metadata"]
        if (
            target.get("thread_ts", target["ts"]) != target["ts"]
            or old.get("event_type") != "xcomms_work"
            or new["event_type"] != "xcomms_work"
            or old["event_payload"].get("label") != new["event_payload"].get("label")
        ):
            self.violation(f"chat.update rewrites {params['ts']}, which must stay a head of the same label")

    def _next_ts(self) -> str:
        n = next(self._seq)
        return f"{EPOCH + n // 1_000_000}.{n % 1_000_000:06d}"

    def _root(self, message: dict[str, Any]) -> dict[str, Any]:
        return self.messages[message.get("thread_ts", message["ts"])]

    @staticmethod
    def _after(messages: list[dict[str, Any]], params: dict[str, Any]) -> list[dict[str, Any]]:
        if "oldest" not in params:
            return messages
        try:
            oldest = decimal.Decimal(params["oldest"])
        except decimal.InvalidOperation:
            raise _Rejected("invalid_ts_oldest") from None
        return [m for m in messages if _ts(m) > oldest]

    @staticmethod
    def _page(messages: list[dict[str, Any]], params: dict[str, Any], default_limit: int) -> dict[str, Any]:
        start = 0
        if cursor := params.get("cursor"):
            try:
                prefix, _, offset = base64.b64decode(cursor, validate=True).decode().partition(":")
                if prefix != "offset" or not (offset.isascii() and offset.isdigit()):
                    raise ValueError(cursor)
                start = int(offset)
            except ValueError:
                raise _Rejected("invalid_cursor") from None
        end = start + int(params.get("limit", default_limit))
        more = end < len(messages)
        return {
            "ok": True,
            "messages": [dict(m) for m in messages[start:end]],
            "has_more": more,
            "response_metadata": {"next_cursor": base64.b64encode(f"offset:{end}".encode()).decode() if more else ""},
        }

    def _auth_test(self, params: dict[str, Any]) -> dict[str, Any]:
        return {
            "ok": True,
            "url": WORKSPACE + "/",
            "team": "Fake workspace",
            "user": "agents",
            "team_id": "TFAKE",
            "user_id": BOT_USER,
            "bot_id": BOT_ID,
        }

    def _history(self, params: dict[str, Any]) -> dict[str, Any]:
        top = [m for m in self.messages.values() if m.get("thread_ts", m["ts"]) == m["ts"]]
        return self._page(sorted(self._after(top, params), key=_ts, reverse=True), params, 100)

    def _replies(self, params: dict[str, Any]) -> dict[str, Any]:
        message = self.messages.get(params.get("ts", ""))
        if message is None:
            raise _Rejected("thread_not_found")
        root = self._root(message)
        replies = [m for m in self.messages.values() if m.get("thread_ts") == root["ts"] and m is not root]
        return self._page(self._after([root, *sorted(replies, key=_ts)], params), params, 1000)

    def _post_message(self, params: dict[str, Any]) -> dict[str, Any]:
        if not params.get("text"):
            raise _Rejected("no_text")
        thread_ts = params.get("thread_ts")
        if thread_ts is not None and thread_ts not in self.messages:
            raise _Rejected("thread_not_found")
        message = self.add(
            params["text"],
            user=BOT_USER,
            thread_ts=thread_ts,
            bot_id=BOT_ID,
            app_id=APP_ID,
            blocks=params["blocks"],
            metadata=params["metadata"],
        )
        return {"ok": True, "channel": self.channel, "ts": message["ts"], "message": dict(message)}

    def _update(self, params: dict[str, Any]) -> dict[str, Any]:
        target = self.messages.get(params["ts"])
        if target is None:
            raise _Rejected("message_not_found")
        if target.get("bot_id") != BOT_ID:
            raise _Rejected("cant_update_message")
        target.update(text=params.get("text", target["text"]), blocks=params["blocks"], metadata=params["metadata"])
        target["edited"] = {"user": BOT_USER, "ts": self._next_ts()}
        return {
            "ok": True,
            "channel": self.channel,
            "ts": target["ts"],
            "text": target["text"],
            "message": dict(target),
        }


@contextlib.contextmanager
def guard_sockets(fake: FakeSlack) -> Iterator[None]:
    """Refuse, and record on `fake`, any IP connection or name lookup that leaves loopback."""
    real = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo

    def local(host: Any) -> bool:
        if isinstance(host, bytes):
            host = host.decode()
        if host is None or host == "localhost":
            return True
        try:
            return ipaddress.ip_address(str(host).split("%", 1)[0]).is_loopback
        except ValueError:
            return False

    def check(sock: socket.SocketType, address: Any) -> None:
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not local(address[0]):
            fake.violation(f"network connection to {address!r}")

    def connect(sock: socket.SocketType, address: Any) -> None:
        check(sock, address)
        return real[0](sock, address)

    def connect_ex(sock: socket.SocketType, address: Any) -> int:
        check(sock, address)
        return real[1](sock, address)

    def getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> Any:
        if not local(host):
            fake.violation(f"name lookup of {host!r}")
        return real[2](host, *args, **kwargs)

    socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo = connect, connect_ex, getaddrinfo  # type: ignore[method-assign]
    try:
        yield
    finally:
        socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo = real  # type: ignore[method-assign]
