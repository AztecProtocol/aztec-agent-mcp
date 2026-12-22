"""In-memory Slack Web API for tests and local runs, confined to what the server may call.

The server exists so agents reach one channel and nothing else in the workspace. The fake enforces that on every
request: `POLICY` lists the only methods, verbs and parameters allowed, and `channel` is the only channel. Every
write is checked in full: one `rich_text` block of the four element types the server builds, printable text as
written; a head exactly as the fake builds it from its metadata alone; any other post exactly in a shape its tool
builds for its kind: a change's rows as its head now reads, a hand's lead and whom it asks about what, a pointer's
link to its hand, a refs line only on a note, notice or answer and as post_update writes it, and bold only on the
labels the server writes; links only to this channel or the configured repository; metadata of this app's three
event types in exactly their shapes; and a fallback `text` that says what the blocks say, entity-escaped. Work is
posted only at the top level and an update only in the thread of a head: a change, hand or note under its own
label's head, a notice under another label's, a pointer under the other head of a hand its label raised, linking to
that hand. `user` elements appear only in a hand raised in the thread of its label's head waiting for a person, about
at most one head of another label, once per pair, and mention exactly its label's owner and that head's owner, if
that label has one. An edit must keep a head a whole head of the same label. Anything else is recorded in
`violations` and raised as `ConfinementViolation`. The server reports an unexpected exception as a tool error, so
callers must also assert `violations == []` afterwards.

The fake checks its own rules independently of the server's models, so a mistake in one is not repeated in the other.

Response shapes follow Slack's reference:
https://docs.slack.dev/reference/methods/auth.test/
https://docs.slack.dev/reference/methods/conversations.history/
https://docs.slack.dev/reference/methods/conversations.replies/
https://docs.slack.dev/reference/methods/chat.postMessage/
https://docs.slack.dev/reference/methods/chat.update/
https://docs.slack.dev/reference/scopes/chat.write.customize/
https://docs.slack.dev/reference/events/message/bot_message/
https://docs.slack.dev/reference/events/message/thread_broadcast/
https://docs.slack.dev/reference/events/message/file_share/
https://docs.slack.dev/reference/objects/file-object/
https://docs.slack.dev/legacy/legacy-authentication/legacy-oauth-scopes/ (the `x-oauth-scopes` header)
https://docs.slack.dev/messaging/message-metadata/
https://docs.slack.dev/reference/block-kit/blocks/rich-text-block/
https://docs.slack.dev/apis/web-api/pagination/
https://docs.slack.dev/apis/web-api/rate-limits/

Choices the docs leave open, not checked against real Slack: history leaves thread replies out; every page of a thread
repeats the parent, `limit=1` included; a page starts at its cursor's row whatever was posted or deleted since, or at
the row after it when that one is gone; a cursor sent without the `oldest` it came with, or with one it came without,
pages the way the new request says; a reply's ts reads its whole thread; posting to an unknown `thread_ts` fails with
`thread_not_found`, and posting to a reply's ts joins that reply's thread; metadata comes back exactly as sent, and a
write answered with a metadata warning is stored without it. How either method pages with `latest` was not observed, and
`POLICY` refuses it. A post that names its sender reads back with `subtype: bot_message`, `username` and `icons:
{"emoji": ...}` beside `bot_id`, and without `user`: chat.postMessage's example shows the subtype, the username and no
user, and is the only shape the docs give; the icons shape, and that an edit keeps the name and icon, are guesses.
Without `chat:write.customize`, Slack is reported to accept the two fields and ignore them, without an error, and the
fake stores such a post unnamed; the fence refuses sending them at all from a token without the scope, and requires them
on every post from a token with it. A named post's icon is one of the fake's own `ICONS`, the one its own reading of the
host's icon map (`icon_map`, the text a test wrote there) gives the post's label: the label's own entry, else a digest
pick among the icons nobody holds.

Observed on Slack: `oldest` turns the paging round. Without it, page 1 holds the newest posts of the channel, or
replies of the thread, and `next_cursor` leads to older ones; with it, and no `latest`, page 1 holds the ones closest to
`oldest` and `next_cursor` leads to newer ones. Inside a page history lists newest first and replies oldest first either
way. A thread's page 1 starts with the parent, on top of `limit` and even when it is older than `oldest`. A cursor
decodes to `next_ts:` and the microseconds of the next page's first row, not to an offset.

Also observed: a post's `text` comes back with emoji characters as shortcodes (U+1F501, U+270B and U+1F449 as
`:repeat:`, `:hand:` and `:point_right:`). The fake rewrites only those three, so any other emoji a caller writes reads
back from Slack as a shortcode but from the fake as the character.

Also not checked against real Slack: a thread reply also sent to the channel (`thread_broadcast`) is listed by history
as well as by its thread. The server reads a file share as a person's post under a plain message's guards; an upload
another app makes through the API is reported to arrive with a human-looking `user` and no bot or app field, and would
read the same way. Slack documents none of the file share's other fields (`display_as_bot`, `upload`, a null `bot_id`)
as marking a bot's upload. A /me message is stored as planted and read as Slack's own post: chat.meMessage from a bot
token is reported to carry a human-looking `user` and no bot field.
"""

import base64
import contextlib
import decimal
import hashlib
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
CUSTOMIZE = "chat:write.customize"
# The scopes the fake's token holds by default; auth.test reports them in `x-oauth-scopes`.
SCOPES = frozenset({"channels:history", "chat:write", CUSTOMIZE})
WORKSPACE = "https://fake-workspace.slack.com"
REPO = "example-org/example-repo"
EPOCH = 1796746000
# Each event's payload keys, required then optional.
EVENTS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "xcomms_work": (
        frozenset({"v", "label", "title", "status", "goal", "reason"}),
        frozenset({"part_of", "branch", "pr"}),
    ),
    "xcomms_update": (frozenset({"v", "label", "kind", "work_ts"}), frozenset({"about_ts"})),
    "xcomms_message": (frozenset({"v", "label"}), frozenset()),
}
# The longest each text field of work may be.
WORDS = {"title": 60, "goal": 140, "reason": 200, "part_of": 80, "branch": 200}
STATUS = frozenset({"working", "pr_open", "needs_person", "merged", "done", "cancelled"})
# How a head shows each status: kept apart from the composer's table, so each checks the other.
SHOWN = {
    "working": ("arrow_forward", "Working"),
    "pr_open": ("twisted_rightwards_arrows", "PR open"),
    "needs_person": ("raised_hand", "Needs a person"),
    "merged": ("white_check_mark", "Merged"),
    "done": ("checkered_flag", "Done"),
    "cancelled": ("x", "Cancelled"),
}
KINDS = frozenset({"note", "notice", "answer", "change", "hand", "pointer"})
EMOJI = frozenset(
    {"arrow_forward", "twisted_rightwards_arrows", "raised_hand", "white_check_mark", "checkered_flag", "x"}
)
# The only thing before a post's label: the emoji marker of a reply the server writes for a caller, by its kind, and
# nowhere else in any post.
MARKERS = {"change": "repeat", "hand": "hand", "pointer": "point_right"}
# Every emoji element the composer builds; `_check_shape` holds each to its place.
ALL_EMOJI = EMOJI | frozenset(MARKERS.values())
BREAK = {"type": "text", "text": "\n"}
# A thread reply also sent to the channel: history lists it as well as its thread.
BROADCAST = "thread_broadcast"
# Slack hands a post's `text` back with emoji characters as shortcodes; these are the ones observed.
SHORTCODES = {"\U0001f501": ":repeat:", "\u270b": ":hand:", "\U0001f449": ":point_right:"}
# What may name the quoted note of a change or a hand, on its own line right before the quote.
LEADS = {"change": "Note:", "hand": "Question:"}
# post_update's kinds: the only posts that may end with a refs line, of at most this many links.
REFERRING = frozenset({"note", "notice", "answer"})
REFS_MAX = 3
LABEL = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
TS = r"[0-9]{10,}\.[0-9]{6}"
STAMP = re.compile(TS)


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
    # Sent together on every call from a token holding `chat:write.customize`, never from one without: each as its
    # template filled with the label in the call's own metadata and the icon `icon_for` gives that label.
    sender: dict[str, str] = field(default_factory=dict)


READ = {"include_all_metadata": "true"}
WRITE = frozenset({"blocks", "metadata"})
SENDER = {"username": "{label} · agent", "icon_emoji": "{icon}"}
# The fake's own copy of the server's icons, so each checks the other.
ICONS = (
    ":robot_face:",
    ":fox_face:",
    ":owl:",
    ":octopus:",
    ":turtle:",
    ":penguin:",
    ":frog:",
    ":tiger:",
    ":whale:",
    ":bee:",
    ":rabbit:",
    ":koala:",
    ":panda_face:",
    ":unicorn_face:",
    ":lion_face:",
    ":crab:",
)


def held_icons(icon_map: str | bytes | None) -> dict[str, str]:
    """The host's icon map, from the text of the regular file at its path (None when there is none): a JSON object of
    at most 4096 bytes from labels to distinct entries of ICONS, or else nothing assigned."""
    try:
        raw = icon_map.encode() if isinstance(icon_map, str) else icon_map or b""
        table = json.loads(raw) if 0 < len(raw) <= 4096 else None
    except (ValueError, RecursionError):  # text with a lone surrogate, like bytes that are not UTF-8, is no map
        return {}
    if not isinstance(table, dict) or not all(LABEL.fullmatch(label) for label in table):
        return {}
    icons = list(table.values())
    return table if all(icon in ICONS for icon in icons) and len(set(icons)) == len(icons) else {}


def icon_for(label: str, icon_map: str | bytes | None = None) -> str:
    """The one icon a label's posts may carry under the host's icon map: its own entry, else the one a SHA-256 digest
    of the label picks among the icons nobody holds, in order, or among all of them when every one is held."""
    held = held_icons(icon_map)
    if label in held:
        return held[label]
    free = [icon for icon in ICONS if icon not in held.values()] or list(ICONS)
    return free[int.from_bytes(hashlib.sha256(label.encode()).digest()[:8], "big") % len(free)]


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
        frozenset({"channel", "text", "thread_ts", "mrkdwn", "parse", "unfurl_links", "unfurl_media", *WRITE, *SENDER}),
        # Slack's defaults would turn posted text into markup, links and previews.
        {"mrkdwn": False, "parse": "none", "unfurl_links": False, "unfurl_media": False},
        # Slack reads <...> as mentions and links, so only the &amp; &lt; &gt; entities may appear.
        frozenset({"text"}),
        WRITE,
        sender=SENDER,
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


def _bold(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text, "style": {"bold": True}}


def _plain(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _emoji(name: str) -> dict[str, Any]:
    return {"type": "emoji", "name": name}


def _lines(leaves: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """`leaves` split at each line break."""
    lines: list[list[dict[str, Any]]] = [[]]
    for leaf in leaves:
        if leaf == BREAK:
            lines.append([])
        else:
            lines[-1].append(leaf)
    return lines


def _spaced(leaves: list[Any], n: int) -> bool:
    """Whether leaves[n] is plain text set apart from what precedes it by a leading space."""
    leaf = leaves[n] if n < len(leaves) else None
    if not isinstance(leaf, dict) or leaf.keys() != {"type", "text"}:
        return False
    return leaf["type"] == "text" and str(leaf["text"]).startswith(" ")


def _as_stored(text: str) -> str:
    for character, shortcode in SHORTCODES.items():
        text = text.replace(character, shortcode)
    return text


def _printable(text: Any) -> bool:
    return isinstance(text, str) and bool(text) and all(line.isprintable() for line in text.split("\n"))


def _entities(text: str) -> str:
    """Block text as the fallback must carry it: Slack parses `<...>` there, though never in a block's text."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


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
    cursorless: bool


class _Rejected(Exception):
    def __init__(self, error: str):
        self.error = error


class _Object(list[tuple[str, Any]]):
    """A JSON object as parsed, keys in order and duplicates kept, so a repeated key can be refused."""


def _branch(name: str) -> bool:
    """git's branch name rules, restated per component."""
    return (
        not any(c.isspace() or c in "~^:?*[\\" for c in name)
        and ".." not in name
        and "@{" not in name
        and name not in ("HEAD", "@")
        and not name.startswith("-")
        and not name.endswith(".")
        and all(part and not part.startswith(".") and not part.endswith(".lock") for part in name.split("/"))
    )


def _payload_ok(event: str, payload: Any) -> bool:
    """Whether `payload` is exactly what this app writes for `event`."""
    required, optional = EVENTS[event]
    if (
        not isinstance(payload, dict)
        or not required <= payload.keys() <= required | optional
        or any(isinstance(value, dict | list) for value in payload.values())
        or type(payload["v"]) is not int
        or payload["v"] != 1
        or not (isinstance(payload["label"], str) and LABEL.fullmatch(payload["label"]))
    ):
        return False
    for key in payload.keys() & WORDS.keys():
        value = payload[key]
        if not (isinstance(value, str) and value.strip() == value and value.isprintable()):
            return False
        if not 0 < len(value) <= WORDS[key] or (key == "branch" and not _branch(value)):
            return False
    if event == "xcomms_work":
        pr = payload.get("pr", 1)
        # Done ends work without a pull request; work with one ends merged or cancelled.
        done_with_pr = payload["status"] == "done" and "pr" in payload
        return payload["status"] in STATUS and type(pr) is int and 0 < pr < 2**53 and not done_with_pr
    if event == "xcomms_update":
        kind, work, about = payload["kind"], payload["work_ts"], payload.get("about_ts")
        stamps = all(isinstance(ts, str) and STAMP.fullmatch(ts) for ts in (work, work if about is None else about))
        pair = kind in ("hand", "pointer") if about is not None else kind != "pointer"
        return stamps and kind in KINDS and pair and about != work
    return True


def _stored(message: Mapping[str, Any], event: str) -> dict[str, Any] | None:
    """The payload of `event` this app's bot stored with `message`, if it is exactly what this app writes."""
    metadata = message.get("metadata")
    if (
        message.get("bot_id") != BOT_ID
        or not isinstance(metadata, dict)
        or metadata.keys() != {"event_type", "event_payload"}
        or metadata["event_type"] != event
        or not _payload_ok(event, metadata["event_payload"])
    ):
        return None
    payload: dict[str, Any] = metadata["event_payload"]
    return payload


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
        scopes: frozenset[str] = SCOPES,
        icon_map: str | bytes | None = None,
    ):
        self.token = token
        self.channel = channel
        self.policy = policy
        self.scopes = scopes
        self.repo = repo
        # Label to member id, as the host's owner files say: the only people a raised hand may mention.
        self.owners = dict(owners or {})
        # The text a test wrote as the host's icon map; None when the path holds no regular file the service can read.
        self.icon_map = icon_map
        self.messages: dict[str, dict[str, Any]] = {}
        self.calls: list[Call] = []
        self.violations: list[str] = []
        self._faults: dict[str, deque[_Fault | None]] = defaultdict(deque)
        self._seq = itertools.count(1)
        self._permalink = re.compile(
            rf"{re.escape(WORKSPACE)}/archives/{channel}/p([0-9]{{10,}})([0-9]{{6}})(?:\?thread_ts={TS}&cid={channel})?"
        )
        pages = r"(?:pull|issues|actions/runs)/[1-9][0-9]*|commit/[0-9a-f]{40}"
        self._repo_page = re.compile(rf"https://github\.com/{re.escape(repo)}/(?:{pages})")
        # What post_update writes on a link to each target it may name, read back from the link's own URL.
        page = rf"https://github\.com/{re.escape(repo)}/"
        self._ref_texts = (
            (re.compile(rf"{page}pull/([1-9][0-9]*)"), "PR #{}"),
            (re.compile(rf"{page}issues/([1-9][0-9]*)"), "issue #{}"),
            (re.compile(rf"{page}actions/runs/([1-9][0-9]*)"), "run {}"),
            (re.compile(rf"{page}commit/([0-9a-f]{{12}})[0-9a-f]{{28}}"), "commit {}"),
            (self._permalink, "post {}.{}"),
        )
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
        message: dict[str, Any] = {"type": "message", "ts": ts, "text": _as_stored(text)}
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
        cursorless: bool = False,
        after: int = 0,
    ) -> None:
        """Fail the allowed call to `method` that follows `after` more successful ones: transport exception, HTTP
        status, `ok: false` error, or an answer that is otherwise a success but carries a `warning`, or (`cursorless`)
        `has_more` with no cursor."""
        self._faults[method].extend([None] * after + [_Fault(status, retry_after, error, exc, warning, cursorless)])

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, params = self._check(request)
        authorization = request.headers.get("authorization", "")
        self.calls.append(Call(method, params, authorization))
        fault = self._faults[method].popleft() if self._faults[method] else None
        if fault is not None and fault.warning is None and not fault.cursorless:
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
        if fault is not None and fault.cursorless:
            body.update(has_more=True, response_metadata={"next_cursor": ""})
        elif fault is not None and fault.warning is not None:
            body["warning"] = fault.warning
            if body["ok"] and method in ("chat.postMessage", "chat.update") and "metadata" in fault.warning:
                self.messages[body["ts"]].pop("metadata", None)
                body["message"].pop("metadata", None)
        granted = {"x-oauth-scopes": ",".join(sorted(self.scopes))} if method == "auth.test" else {}
        return httpx.Response(200, json=body, headers=granted)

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
            if not self._escaped(params.get(name)):
                self.violation(f"{method} sends {name} that is not an escaped string of printable lines")
        if missing := rule.composed - set(params):
            self.violation(f"{method} must send {sorted(missing)}")
        named = {name for name in rule.sender if name in params}
        if rule.sender and named != (set(rule.sender) if CUSTOMIZE in self.scopes else set()):
            self.violation(
                f"{method} names its sender with {sorted(named)} from a token with scopes {sorted(self.scopes)}"
            )
        limit = params.get("limit")
        if limit is not None and not (isinstance(limit, str) and limit.isdecimal() and 0 < int(limit) <= READ_MAX):
            self.violation(f"{method} asks for limit {limit!r}")
        for name in rule.composed:
            params[name] = self._plain(method, params[name])
        if rule.composed:
            try:
                self._check_write(method, params)
            except (AttributeError, IndexError, KeyError, TypeError) as error:
                self.violation(f"{method} sends a write the composer never builds ({error!r})")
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
        self._check_sender(method, params, payload)
        expected: set[str] = set()
        backlink = None
        if method == "chat.postMessage":
            expected, backlink = self._check_post(params.get("thread_ts"), event, payload)
        if len(users) != len(set(users)) or set(users) != expected:
            self.violation(f"{method} mentions {users}, where only {sorted(expected)} may be, once each")
        for url in urls:
            if not (self._permalink.fullmatch(url) or self._repo_page.fullmatch(url)):
                self.violation(f"{method} links to {url!r}")
        if backlink is not None and urls != [backlink]:
            self.violation(f"{method} posts a pointer that does not link to its hand, {backlink}")
        if method == "chat.update":
            self._check_edit(params)
        self._check_fallback(method, params["blocks"][0]["elements"], params["text"])
        if event == "xcomms_work":
            if params["blocks"][0]["elements"] != [{"type": "rich_text_section", "elements": self._drawn(payload)}]:
                self.violation(f"{method} does not show a head exactly as its metadata says: {params['blocks']!r}")
        else:
            self._check_shape(method, params["blocks"][0]["elements"], event, payload, backlink)

    def _drawn(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """A head as its metadata alone says it reads, row by row, from the fake's own tables: its label and its title
        in bold, the one caller text ever styled, then its PR, status, goal, reason and part of, each after its bold
        label."""
        pr, emoji, name = payload.get("pr"), *SHOWN[payload["status"]]
        rows = [
            [_bold(f"[{payload['label']}]"), _plain(" "), _bold(payload["title"])],
            [_bold("PR:"), *([_plain(" none yet")] if pr is None else [_plain(" "), self._pull(pr)])],
            [_bold("Status:"), _plain(" "), _emoji(emoji), _plain(f" · {name}")],
            [_bold("Goal:"), _plain(f" {payload['goal']}")],
            [_bold("Reason:"), _plain(f" {payload['reason']}")],
        ]
        if payload.get("part_of") is not None:
            rows.append([_bold("Part of:"), _plain(f" {payload['part_of']}")])
        return [leaf for n, row in enumerate(rows) for leaf in [*([BREAK] if n else []), *row]]

    def _pull(self, pr: int) -> dict[str, Any]:
        return {"type": "link", "url": f"https://github.com/{self.repo}/pull/{pr}", "text": f"#{pr}"}

    def _check_shape(
        self, method: str, sections: list[dict[str, Any]], event: str, payload: dict[str, Any], backlink: str | None
    ) -> None:
        """A post other than a head is exactly a shape its tool builds for its kind, with nothing before, between or
        after. A message, note, notice or answer is its bold label and the caller's one line, or its label's line and
        the caller's lines quoted; only a note, notice or answer may end with a refs line, inside its one section or
        after its quote. A change or a hand is as `_changed` holds it. A pointer is its marker, its label and a plain
        sentence, then the link to its hand, on one line."""
        kind = payload["kind"] if event == "xcomms_update" else "message"
        quotes = [section["type"] == "rich_text_quote" for section in sections]
        first = sections[0]["elements"]
        label = _bold(f"[{payload['label']}]")
        if kind in LEADS:
            shaped = self._changed(kind, first, quotes, payload)
        elif kind == "pointer":
            link = {"type": "link", "url": backlink, "text": "the question"}
            line = [_emoji(MARKERS[kind]), _plain(" "), label, _plain(" raised a hand about this work: "), link]
            shaped = sections == [{"type": "rich_text_section", "elements": line}]
        else:
            refers = kind in REFERRING
            if quotes == [False]:
                cut = first.index(BREAK) if BREAK in first else len(first)
                said, refs = first[:cut], first[cut + 1 :]
                shaped = (
                    len(said) == 2
                    and said[0] == label
                    and _spaced(said, 1)
                    and (not refs or (refers and self._refs(refs)))
                )
            else:
                ending = quotes == [False, True] or (
                    refers and quotes == [False, True, False] and self._refs(sections[2]["elements"])
                )
                lines = "\n" in sections[1]["elements"][0]["text"]
                shaped = ending and first == [label, BREAK] and lines
        if not shaped:
            self.violation(f"{method} is not a {kind} as its tool builds one: {sections!r}")

    def _changed(self, kind: str, first: list[dict[str, Any]], quotes: list[bool], payload: dict[str, Any]) -> bool:
        """Whether a change's or hand's first section is as update_work writes it, quoted as `quotes` say. A change
        starts with its marker and label, then the first row it changed, on one line; a hand with its marker, label,
        bold lead and whom it asks about what, its rows below. The rows are the head's, in its order, each exactly as
        the head now reads, a status row free only in the status it left. A note follows its bold lead's line, alone
        in a quote: a change may come without one, a hand never does."""
        quoted = quotes == [False, True]
        lines = _lines(first)
        if quoted and lines[-2:] == [[_bold(LEADS[kind])], []]:
            lines = lines[:-2]
        elif quoted or kind == "hand" or quotes != [False]:
            return False
        start = [_emoji(MARKERS[kind]), _plain(" "), _bold(f"[{payload['label']}]"), _plain(" ")]
        head = self._head(payload["work_ts"])
        if not lines or head is None:
            return False
        if kind == "hand":
            rows = lines[1:] if lines[0] == [*start, *self._asked(payload)] else None
        else:
            rows = [lines[0][len(start) :], *lines[1:]] if lines[0][: len(start)] == start else None
        if rows is None:
            return False
        shown = self._rows(head, kind)
        places = [next((n for n, admitted in enumerate(shown) if row in admitted), -1) for row in rows]
        return -1 not in places and places == sorted(set(places))

    def _rows(self, head: dict[str, Any], kind: str) -> list[list[list[dict[str, Any]]]]:
        """Every line each row of a change may read, in the head's order, given the head as the change left it: its
        pull request, its status reached from any other, its goal."""
        pr, (emoji, name) = head.get("pr"), SHOWN[head["status"]]
        # Only a hand reaches needs person, and its lead says so, not a row.
        moved = [
            [_bold("Status:"), _plain(" "), _emoji(was), _plain(" → "), _emoji(emoji), _plain(f" {name}")]
            for was, _ in SHOWN.values()
            if was != emoji and kind != "hand" and head["status"] != "needs_person"
        ]
        return [
            [] if pr is None else [[_bold("PR:"), _plain(" "), self._pull(pr)]],
            moved,
            [[_bold("Goal:"), _plain(f" {head['goal']}")]],
        ]

    def _asked(self, payload: dict[str, Any]) -> list[dict[str, Any]]:
        """A hand's bold lead, then its label's owner, then the owner of the head it is about when that label has
        another one, then that head's link under its label and title."""
        own = self.owners.get(payload["label"])
        asked = [_bold("Needs a person:"), _plain(" "), {"type": "user", "user_id": own}]
        about = payload.get("about_ts")
        other = self._head(about) if about is not None else None
        if about is not None and other is not None:
            theirs = self.owners.get(str(other["label"]))
            if theirs is not None and theirs != own:
                asked += [_plain(" and "), {"type": "user", "user_id": theirs}]
            url = f"{WORKSPACE}/archives/{self.channel}/p{about.replace('.', '')}"
            asked += [_plain(", about "), {"type": "link", "url": url, "text": f"[{other['label']}] {other['title']}"}]
        return asked

    def _refs(self, leaves: list[dict[str, Any]]) -> bool:
        """Whether `leaves` are a refs line as post_update writes it: "Refs:" in bold and a space, then one to REFS_MAX
        links, each with the text the tool writes for its target, one plain " · " between each two."""
        links = leaves[2::2]
        return (
            0 < len(links) <= REFS_MAX
            and leaves[:2] == [_bold("Refs:"), _plain(" ")]
            and leaves[3::2] == [_plain(" · ")] * (len(links) - 1)
            and all(link["type"] == "link" and link["text"] == self._ref_text(link["url"]) for link in links)
        )

    def _ref_text(self, url: str) -> str | None:
        """The text post_update writes on a link to `url`, or None for a target it never names."""
        for pattern, text in self._ref_texts:
            if match := pattern.fullmatch(url):
                return text.format(*match.groups())
        return None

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
                or (quote and len(leaves) != 1)
            ):
                self.violation(f"{method} sends a rich_text element the composer never builds: {section!r}")
            for leaf in leaves:
                kind = leaf.get("type") if isinstance(leaf, dict) else None
                keys = leaf.keys() if isinstance(leaf, dict) else set()
                if kind == "text" and keys <= {"type", "text", "style"} and _printable(leaf.get("text")):
                    style = leaf.get("style")
                    bold = isinstance(style, dict) and style.keys() == {"bold"} and style["bold"] is True
                    if "style" not in leaf or (not quote and bold):
                        continue
                elif quote:
                    pass
                elif kind == "emoji" and keys == {"type", "name"} and str(leaf["name"]) in ALL_EMOJI:
                    continue
                elif kind == "user" and keys == {"type", "user_id"} and isinstance(leaf["user_id"], str):
                    users.append(leaf["user_id"])
                    continue
                elif kind == "link" and keys == {"type", "url", "text"} and _printable(leaf["text"]):
                    urls.append(str(leaf["url"]))
                    continue
                self.violation(f"{method} sends an element the composer never builds: {leaf!r}")
        return users, urls

    @staticmethod
    def _escaped(text: Any) -> bool:
        return _printable(text) and not UNESCAPED.search(text)

    def _check_fallback(self, method: str, sections: list[dict[str, Any]], text: str) -> None:
        """The fallback says what the blocks say: each built line as its parts read, a mention as `@` and a name, and
        each quoted line marked with `&gt; `, which no built line may start with."""
        lines: list[str] = []
        for n, section in enumerate(sections):
            if section["type"] == "rich_text_quote":
                quoted = "".join(leaf["text"] for leaf in section["elements"]).split("\n")
                lines += [re.escape("&gt; " + _entities(line)) for line in quoted]
                continue
            # Slack runs a section into a quote that follows it, so such a section, and only such, ends its line.
            ends = sections[n + 1]["type"] == "rich_text_quote" if n + 1 < len(sections) else False
            if ends != (section["elements"][-1] == BREAK) or section["elements"] == [BREAK]:
                self.violation(f"{method} breaks a line at the end of a section only before a quote: {section!r}")
            built = [""]
            for leaf in section["elements"][:-1] if ends else section["elements"]:
                if leaf["type"] == "text" and "\n" in leaf["text"]:
                    if leaf["text"] != "\n":
                        self.violation(f"{method} builds a line holding a line break: {leaf['text']!r}")
                    if not built[-1]:
                        self.violation(f"{method} builds an empty line: {section!r}")
                    built.append("")
                    continue
                if leaf["type"] == "text" and not built[-1] and _entities(leaf["text"]).startswith("&gt; "):
                    self.violation(f"{method} builds a line that starts like a quoted one: {leaf['text']!r}")
                shown = {"emoji": f":{leaf.get('name')}:", "user": "@"}.get(
                    leaf["type"], _entities(leaf.get("text", ""))
                )
                built[-1] += re.escape(shown) + ("[^\n]+?" if leaf["type"] == "user" else "")
            if not built[-1]:
                self.violation(f"{method} builds an empty line: {section!r}")
            lines += built
        if not re.fullmatch("\n".join(lines), text):
            self.violation(f"{method} text does not say what its blocks say: {text!r}")

    def _check_metadata(self, method: str, metadata: Any) -> tuple[str, dict[str, Any]]:
        event = metadata.get("event_type") if isinstance(metadata, dict) else None
        if not isinstance(event, str) or event not in EVENTS or metadata.keys() != {"event_type", "event_payload"}:
            self.violation(f"{method} metadata is not one of this app's events: {metadata!r}")
        if not _payload_ok(event, metadata["event_payload"]):
            self.violation(f"{method} metadata payload is malformed: {metadata['event_payload']!r}")
        return event, metadata["event_payload"]

    def _check_sender(self, method: str, params: dict[str, Any], payload: dict[str, Any]) -> None:
        """A named post is named after the label in its own metadata, under the icon the fake's own reading of the
        host's icon map gives that label, and nothing else."""
        label = payload["label"]
        for name, template in self.policy[method].sender.items():
            if name in params and params[name] != template.format(label=label, icon=icon_for(label, self.icon_map)):
                self.violation(f"{method} sends {name} {params[name]!r} on a post of {label!r}")

    def _owner_id(self, method: str, label: str) -> str:
        return self.owners.get(label) or self.violation(f"{method} raises a hand for {label!r}, who has no owner")

    def _head(self, ts: str) -> dict[str, Any] | None:
        """The work payload of the head at `ts`, if this app wrote one there in full."""
        message = self.messages.get(ts)
        if message is None or message.get("thread_ts", ts) != ts:
            return None
        return _stored(message, "xcomms_work")

    def _hands(self, label: str, about: str) -> list[dict[str, Any]]:
        """Every whole hand `label` raised about `about`, each in the thread of the head it names."""
        hands = []
        for message in self.messages.values():
            hand = _stored(message, "xcomms_update")
            if (
                hand is not None
                and (hand["label"], hand["kind"], hand.get("about_ts")) == (label, "hand", about)
                and message.get("thread_ts") == hand["work_ts"] != message["ts"]
            ):
                hands.append(message)
        return hands

    def _check_post(self, thread_ts: Any, event: str, payload: dict[str, Any]) -> tuple[set[str], str | None]:
        """Refuses a post outside where its event belongs; returns the members a hand must mention, and the one link
        a pointer must carry. Whether a head is open is the tools' check before they write: a head may close between
        that check and the write, so only ownership and placement are checked here."""
        method = "chat.postMessage"
        if event == "xcomms_work" and thread_ts is not None:
            self.violation(f"{method} posts work as a reply in {thread_ts!r}")
        if event != "xcomms_update":
            return set(), None
        kind, label, work_ts, about = payload["kind"], payload["label"], payload["work_ts"], payload.get("about_ts")
        if thread_ts != (about if kind == "pointer" else work_ts):
            self.violation(f"{method} posts a {kind} outside the thread it names, in {thread_ts!r}")
        source = self._head(work_ts)
        if source is None:
            self.violation(f"{method} posts a {kind} about {work_ts}, which is not a head")
        own = source["label"] == label
        if kind in ("change", "hand", "pointer", "note") and not own:
            self.violation(f"{method} posts a {kind} for {label} in the thread of another label's head")
        if kind == "notice" and own:
            self.violation(f"{method} posts a notice for {label} in the thread of its own head")
        other = self._head(about) if about is not None else None
        if about is not None and (other is None or other["label"] == label):
            self.violation(f"{method} posts a {kind} about {about}, which is not another label's head")
        if kind == "pointer" and isinstance(about, str):
            hands = [hand for hand in self._hands(label, about) if hand["thread_ts"] == work_ts]
            if not hands:
                self.violation(f"{method} posts a pointer about {about} beside no hand about it")
            thread = f"?thread_ts={work_ts}&cid={self.channel}"
            return set(), f"{WORKSPACE}/archives/{self.channel}/p{hands[0]['ts'].replace('.', '')}{thread}"
        if kind != "hand":
            return set(), None
        if source["status"] != "needs_person":
            self.violation(f"{method} posts a hand for {work_ts}, not {label}'s head waiting for a person")
        owners = {self._owner_id(method, label)}
        if other is not None and isinstance(about, str):
            if self._hands(label, about):
                self.violation(f"{method} raises a second hand for {label} about {about}")
            # A head whose label has no owner may still be asked about; only an owner it has is mentioned.
            if other_owner := self.owners.get(str(other["label"])):
                owners.add(other_owner)
        return owners, None

    def _check_edit(self, params: dict[str, Any]) -> None:
        if not isinstance(params.get("ts"), str) or params["metadata"]["event_type"] != "xcomms_work":
            self.violation(f"chat.update rewrites {params.get('ts')!r} as something other than a head")
        target = self.messages.get(params["ts"])
        if target is None or target.get("bot_id") != BOT_ID:
            return  # Slack's own answer, from the handler.
        old = self._head(params["ts"])
        if old is None or old["label"] != params["metadata"]["event_payload"]["label"]:
            self.violation(f"chat.update rewrites {params['ts']}, which must stay a head of the same label")

    def _next_ts(self) -> str:
        n = next(self._seq)
        return f"{EPOCH + n // 1_000_000}.{n % 1_000_000:06d}"

    def _root(self, message: dict[str, Any]) -> dict[str, Any]:
        return self.messages[message.get("thread_ts", message["ts"])]

    @staticmethod
    def _page(rows: list[dict[str, Any]], params: dict[str, Any], default_limit: int) -> dict[str, Any]:
        """The newest `limit` of `rows`, and a cursor to older ones; with `oldest`, the `limit` closest after it, and a
        cursor to newer ones. The rows come in that order, which each method then lists its own way."""
        forward = "oldest" in params
        if forward:
            try:
                oldest = decimal.Decimal(params["oldest"])
            except decimal.InvalidOperation:
                raise _Rejected("invalid_ts_oldest") from None
            rows = [m for m in rows if _ts(m) > oldest]
        rows = sorted(rows, key=_ts, reverse=not forward)
        if cursor := params.get("cursor"):
            try:
                prefix, _, digits = base64.b64decode(cursor, validate=True).decode().partition(":")
                if prefix != "next_ts" or not (digits.isascii() and digits.isdigit()):
                    raise ValueError(cursor)
            except ValueError:
                raise _Rejected("invalid_cursor") from None
            start = decimal.Decimal(digits).scaleb(-6)
            rows = [m for m in rows if (_ts(m) >= start if forward else _ts(m) <= start)]
        limit = int(params.get("limit", default_limit))
        page, rest = rows[:limit], rows[limit:]
        follow = base64.b64encode(f"next_ts:{int(_ts(rest[0]).scaleb(6))}".encode()).decode() if rest else ""
        return {
            "ok": True,
            "messages": [dict(m) for m in page],
            "has_more": bool(rest),
            "response_metadata": {"next_cursor": follow},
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
        top = [
            m for m in self.messages.values() if m.get("thread_ts", m["ts"]) == m["ts"] or m.get("subtype") == BROADCAST
        ]
        body = self._page(top, params, 100)
        body["messages"].sort(key=_ts, reverse=True)
        return body

    def _replies(self, params: dict[str, Any]) -> dict[str, Any]:
        message = self.messages.get(params.get("ts", ""))
        if message is None:
            raise _Rejected("thread_not_found")
        root = self._root(message)
        replies = [m for m in self.messages.values() if m.get("thread_ts") == root["ts"] and m is not root]
        body = self._page(replies, params, 1000)
        body["messages"] = [dict(root), *sorted(body["messages"], key=_ts)]
        return body

    def _post_message(self, params: dict[str, Any]) -> dict[str, Any]:
        if not params.get("text"):
            raise _Rejected("no_text")
        thread_ts = params.get("thread_ts")
        if thread_ts is not None and thread_ts not in self.messages:
            raise _Rejected("thread_not_found")
        sender = {}
        if CUSTOMIZE in self.scopes and "username" in params:  # without the scope, Slack ignores both
            sender = {
                "subtype": "bot_message",
                "username": params["username"],
                "icons": {"emoji": params["icon_emoji"]},
            }
        message = self.add(
            params["text"],
            user=None if sender else BOT_USER,
            thread_ts=thread_ts,
            bot_id=BOT_ID,
            app_id=APP_ID,
            blocks=params["blocks"],
            metadata=params["metadata"],
            **sender,
        )
        return {"ok": True, "channel": self.channel, "ts": message["ts"], "message": dict(message)}

    def _update(self, params: dict[str, Any]) -> dict[str, Any]:
        target = self.messages.get(params["ts"])
        if target is None:
            raise _Rejected("message_not_found")
        if target.get("bot_id") != BOT_ID:
            raise _Rejected("cant_update_message")
        target.update(
            text=_as_stored(params.get("text", target["text"])), blocks=params["blocks"], metadata=params["metadata"]
        )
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
    """Refuse, and record on `fake`, any IP traffic or name lookup that leaves loopback."""
    sends = {name: getattr(socket.socket, name) for name in ("connect", "connect_ex", "sendto", "sendmsg")}
    lookups = {
        name: getattr(socket, name)
        for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "getnameinfo")
    }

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
            fake.violation(f"network traffic to {address!r}")

    def guarded_send(name: str) -> Any:
        def send(sock: socket.SocketType, *args: Any) -> Any:
            # connect takes only an address, sendto takes it last, sendmsg fourth and only if given.
            address = (args[3] if len(args) > 3 else None) if name == "sendmsg" else args[-1]
            if address is not None:
                check(sock, address)
            return sends[name](sock, *args)

        return send

    def guarded_lookup(name: str) -> Any:
        def lookup(host: Any, *args: Any, **kwargs: Any) -> Any:
            # getnameinfo takes a socket address, the others a host.
            if not local(host[0] if name == "getnameinfo" else host):
                fake.violation(f"name lookup of {host!r}")
            return lookups[name](host, *args, **kwargs)

        return lookup

    for name in sends:
        setattr(socket.socket, name, guarded_send(name))
    for name in lookups:
        setattr(socket, name, guarded_lookup(name))
    try:
        yield
    finally:
        for name, real in sends.items():
            setattr(socket.socket, name, real)
        for name, real in lookups.items():
            setattr(socket, name, real)
