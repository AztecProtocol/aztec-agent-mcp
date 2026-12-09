"""In-memory Slack Web API for tests and local runs, confined to what the server may call.

The server exists so agents reach one channel and nothing else in the workspace. The fake
enforces that on every request: `POLICY` lists the only methods, verbs and parameters
allowed, and `channel` is the only channel. Anything else is recorded in `violations` and
raised as `ConfinementViolation`. The server reports an unexpected exception as a tool
error, so callers must also assert `violations == []` afterwards.

Response shapes follow Slack's reference:
https://docs.slack.dev/reference/methods/conversations.history/
https://docs.slack.dev/reference/methods/conversations.replies/
https://docs.slack.dev/reference/methods/chat.postMessage/
https://docs.slack.dev/apis/web-api/pagination/
https://docs.slack.dev/apis/web-api/rate-limits/

Choices the docs leave open, not checked against real Slack: history lists newest first and
leaves thread replies out; replies starts with the parent, which counts toward `limit`
and is dropped by `oldest` like any reply; posting to an unknown `thread_ts` fails with
`thread_not_found`, and posting to a reply's ts joins that reply's thread; cursors are
opaque offsets.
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
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, NoReturn

import httpx

BOT_USER = "UBOT"
BOT_ID = "BBOT"
SEED_USER = "UHUMAN"


class ConfinementViolation(AssertionError):
    """A request the server must never make."""


@dataclass(frozen=True)
class Rule:
    verb: str
    params: frozenset[str]
    fixed: dict[str, Any] = field(default_factory=dict)
    escaped: frozenset[str] = frozenset()


# Kept apart from the handlers, so adding a handler never widens what the server may call.
POLICY: dict[str, Rule] = {
    "conversations.history": Rule("GET", frozenset({"channel", "limit", "oldest", "cursor"})),
    "conversations.replies": Rule("GET", frozenset({"channel", "ts", "limit", "oldest", "cursor"})),
    "chat.postMessage": Rule(
        "POST",
        frozenset({"channel", "text", "thread_ts", "mrkdwn", "unfurl_links", "unfurl_media"}),
        # Slack defaults all three to true, which would turn posted text into markup and link previews.
        {"mrkdwn": False, "unfurl_links": False, "unfurl_media": False},
        # Slack reads <...> as mentions and links, so only the &amp; &lt; &gt; entities may appear.
        frozenset({"text"}),
    ),
}
UNESCAPED = re.compile(r"[<>]|&(?!(?:amp|lt|gt);)")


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


class _Rejected(Exception):
    def __init__(self, error: str):
        self.error = error


def _ts(message: dict[str, Any]) -> decimal.Decimal:
    return decimal.Decimal(message["ts"])


class FakeSlack:
    def __init__(self, *, token: str, channel: str, seed: int = 0, policy: dict[str, Rule] = POLICY):
        self.token = token
        self.channel = channel
        self.policy = policy
        self.messages: dict[str, dict[str, Any]] = {}
        self.calls: list[Call] = []
        self.violations: list[str] = []
        self._faults: dict[str, deque[_Fault]] = defaultdict(deque)
        self._seq = itertools.count(1)
        self._handlers = {
            "conversations.history": self._history,
            "conversations.replies": self._replies,
            "chat.postMessage": self._post_message,
        }
        for n in range(seed):
            self.add(f"seed message {n + 1}")

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def add(self, text: str, *, user: str = SEED_USER, thread_ts: str | None = None) -> dict[str, Any]:
        """Store a message as Slack would after a successful post, and return it."""
        ts = self._next_ts()
        message: dict[str, Any] = {"type": "message", "ts": ts, "user": user, "text": text}
        if thread_ts is not None:
            root = self._root(self.messages[thread_ts])
            message["thread_ts"] = root["ts"]
            root["thread_ts"] = root["ts"]
            root["reply_count"] = root.get("reply_count", 0) + 1
            root["latest_reply"] = ts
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
    ) -> None:
        """Fail the next allowed call to `method`: transport exception, HTTP status, or `ok: false` error."""
        self._faults[method].append(_Fault(status, retry_after, error, exc))

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, params = self._check(request)
        authorization = request.headers.get("authorization", "")
        self.calls.append(Call(method, params, authorization))
        if self._faults[method]:
            fault = self._faults[method].popleft()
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
        if params.get("channel") != self.channel:
            self.violation(f"{method} addresses channel {params.get('channel')!r}")
        for name, value in rule.fixed.items():
            if name not in params or params[name] is not value:
                self.violation(f"{method} must send {name}={value!r}, sent {params.get(name)!r}")
        for name in rule.escaped:
            value = params.get(name, "")
            if not isinstance(value, str) or UNESCAPED.search(value):
                self.violation(f"{method} sends {name} that is not an escaped string")
        return method, params

    def _json_pairs(self, method: str, content: bytes) -> list[tuple[str, Any]]:
        try:
            pairs = json.loads(content, object_pairs_hook=list)
        except ValueError:
            self.violation(f"{method} body is not JSON")
        # object_pairs_hook turns every JSON object into a list of tuples; JSON arrays stay lists of values.
        if not isinstance(pairs, list) or not all(isinstance(p, tuple) for p in pairs):
            self.violation(f"{method} body is not a JSON object")
        if any(isinstance(value, list) for _, value in pairs):
            self.violation(f"{method} body nests objects or arrays")
        return pairs

    def _next_ts(self) -> str:
        n = next(self._seq)
        return f"{1796746000 + n // 1_000_000}.{n % 1_000_000:06d}"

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
        message = self.add(params["text"], user=BOT_USER, thread_ts=thread_ts)
        message["bot_id"] = BOT_ID
        return {"ok": True, "channel": self.channel, "ts": message["ts"], "message": dict(message)}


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
