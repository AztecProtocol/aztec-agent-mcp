"""The only path to Slack: five methods, always on the configured channel, with markup and previews pinned off."""

import asyncio
import hashlib
import json
import os
import re
import stat
import sys
import time
from collections import defaultdict, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from mcp.server.mcpserver.exceptions import ToolError

from aztec_agent_mcp.keys import LABEL
from aztec_agent_mcp.limits import LIMITS

API = "https://slack.com/api/"
WORKSPACE = re.compile(r"https://[a-z0-9][a-z0-9-]*(?:\.enterprise)?\.slack\.com/")
WRITES = frozenset({"chat.postMessage", "chat.update"})
# Pinned on every write, after the caller's values, so nothing a tool passes can turn markup, previews or name
# linking back on. chat.update takes no mrkdwn or unfurl flags.
PINNED = {
    "chat.postMessage": {"mrkdwn": False, "parse": "none", "unfurl_links": False, "unfurl_media": False},
    "chat.update": {"parse": "none", "link_names": False},
}
# A token holding this scope names every post's sender after the label in the post's own metadata, under that
# label's icon; without it Slack is reported to ignore both fields, so they are never sent.
CUSTOMIZE = "chat:write.customize"
SUFFIX = " · agent"
# Standard Slack emoji that read well as small avatars. A label gets the one a maintainer assigned it on the host, or
# else one no label was assigned, picked by a digest of the label; never by anything a caller sends.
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
# The host's assignments, in the owners directory: the name holds a dot, so no label's owner file can take it.
ICON_MAP = "icons.map"
ICON_MAP_MAX = 4096


def icon_table(data: object) -> dict[str, str] | None:
    """`data` as a map of labels to icons if it is a JSON object of labels to distinct entries of ICONS, else None."""
    if not isinstance(data, dict) or not all(isinstance(label, str) and LABEL.fullmatch(label) for label in data):
        return None
    shown = [entry for entry in data.values() if isinstance(entry, str) and entry in ICONS]
    return data if len(set(shown)) == len(data) else None


def assigned_icons(path: Path) -> dict[str, str]:
    """The map at `path`, read on every call; anything but a regular file of at most ICON_MAP_MAX bytes holding a
    valid map, a symlink, a FIFO or an unreadable file included, counts as no assignments and never raises."""
    try:  # a NUL in the path is a ValueError; a directory opens too, so fstat decides before any read
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            data = b""
            if stat.S_ISREG(os.fstat(fd).st_mode):
                while len(data) <= ICON_MAP_MAX and (chunk := os.read(fd, ICON_MAP_MAX + 1 - len(data))):
                    data += chunk
        finally:
            os.close(fd)
        table = icon_table(json.loads(data)) if 0 < len(data) <= ICON_MAP_MAX else None
    except (OSError, ValueError, RecursionError):
        return {}
    return table or {}


def icon(label: str, assigned: Mapping[str, str]) -> str:
    """The icon a label's posts carry: its own assignment, else a SHA-256 pick, the same in every process unlike
    hash(), among the icons assigned to nobody, in ICONS order (among all of them when none is left)."""
    if label in assigned:
        return assigned[label]
    free = [entry for entry in ICONS if entry not in assigned.values()] or list(ICONS)
    return free[int.from_bytes(hashlib.sha256(label.encode()).digest()[:8], "big") % len(free)]


class SlackError(ToolError):
    """A failed Slack call; `error` is Slack's error code when it answered with one, and `retry_after` the seconds a
    rate-limit answer names (60 when it names none that reads as whole seconds), None on any other failure."""

    def __init__(self, message: str, error: str | None = None, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.error = error
        self.retry_after = retry_after


def _retry_after(headers: httpx.Headers) -> float:
    value = headers.get("Retry-After", "")
    try:
        return float(int(value)) if value.isascii() and value.isdigit() else 60.0
    except (ValueError, OverflowError):  # past int's digit limit, or past a float
        return 60.0


@dataclass(frozen=True)
class Scan:
    messages: list[dict[str, Any]]
    # False when the page cap or `stop` ended the scan before Slack ran out of messages.
    complete: bool
    # Beside each message, the page Slack returned it on, from 0: Slack may cut a page short and still have more.
    page_of: list[int]


@dataclass(frozen=True)
class Identity:
    """This app as Slack knows it: `bot_id` decides which posts are ours; `workspace` roots every permalink;
    `named` is whether its token may name a post's sender."""

    bot_id: str
    user_id: str
    workspace: str
    named: bool


async def _send(
    client: httpx.AsyncClient, token: str, method: str, params: dict[str, Any]
) -> tuple[dict[str, Any], httpx.Headers]:
    url = API + method
    headers = {"Authorization": f"Bearer {token}"}
    writing = method in WRITES
    detail = " Check the channel before resending." if writing else ""
    try:
        if writing:
            response = await client.post(url, headers=headers, json=params)
        else:
            response = await client.get(url, headers=headers, params=params)
    except httpx.RequestError:
        raise SlackError(f"Slack did not respond.{detail}") from None
    if response.status_code == 429:
        delay = response.headers.get("Retry-After", "60")
        raise SlackError(
            f"Slack rate limit. Retry after {delay} seconds.", "ratelimited", _retry_after(response.headers)
        )
    if not response.is_success:
        raise SlackError(f"Slack returned HTTP {response.status_code}.{detail}")
    data: dict[str, Any] = response.json()
    if not data.get("ok"):
        error = str(data.get("error", "unknown_error"))
        delay = _retry_after(response.headers) if error == "ratelimited" else None
        raise SlackError(f"Slack rejected the request ({error}).", error, delay)
    return data, response.headers


async def identify(token: str, client: httpx.AsyncClient) -> Identity:
    """Ask Slack who this token is, once at start-up; a token that is not a bot's cannot serve."""
    if not token.startswith("xoxb-"):
        raise ValueError("A dedicated Slack bot token is required.")
    data, headers = await _send(client, token, "auth.test", {})
    bot_id, user_id, url = data.get("bot_id"), data.get("user_id"), data.get("url")
    if not (isinstance(bot_id, str) and bot_id and isinstance(user_id, str) and user_id):
        raise ValueError("auth.test did not name a bot")
    if not isinstance(url, str) or not WORKSPACE.fullmatch(url):
        raise ValueError("auth.test returned an unexpected workspace address")
    # No header, or one without the scope, means unnamed posts; a scope removed later is seen only at a restart.
    scopes = {scope.strip(" \t") for scope in headers.get("x-oauth-scopes", "").split(",")}
    return Identity(bot_id, user_id, url.rstrip("/"), CUSTOMIZE in scopes)


class Tally:
    """Slack calls, counted as they start, and rate-limit answers, as they arrive, by method. Once a minute in which
    either happened, one line to stderr: per method that minute's calls, its rate-limit answers and the most calls any
    60 s ending in it started. Counts only. A restart's minute gets a line from each process, and the new process's
    rolling peak starts empty."""

    def __init__(self, monotonic: Callable[[], float], wall: Callable[[], float]) -> None:
        self._monotonic = monotonic
        self._wall = wall
        self._recent: defaultdict[str, deque[float]] = defaultdict(deque)
        self._minute: int | None = None
        # method -> [calls, rate-limited, rolling peak]
        self._counts: dict[str, list[int]] = {}
        self._timer: asyncio.TimerHandle | None = None

    def started(self, method: str) -> None:
        now, counts = self._monotonic(), self._now(method)
        recent = self._recent[method]
        recent.append(now)
        while recent[0] <= now - 60:
            recent.popleft()
        counts[0] += 1
        counts[2] = max(counts[2], len(recent))

    def limited(self, method: str) -> None:
        self._now(method)[1] += 1

    def _now(self, method: str) -> list[int]:
        """The current minute's counts for `method`, writing the last minute's line first when it has ended."""
        minute = int(self._wall() // 60)
        if minute != self._minute:
            self.flush()
            self._minute = minute
            self._arm(minute)
        return self._counts.setdefault(method, [0, 0, 0])

    def _arm(self, minute: int) -> None:
        delay = max(0.0, (minute + 1) * 60 - self._wall())
        self._timer = asyncio.get_running_loop().call_later(delay, self._end_minute)

    def _end_minute(self) -> None:
        # The loop's clock and the wall clock may disagree by a hair: a minute ends only once the wall says so.
        if self._minute is not None and int(self._wall() // 60) <= self._minute:
            self._arm(self._minute)
        else:
            self.flush()

    def flush(self) -> None:
        """Writes the minute in progress now: its timer dies with the process, so a stop must ask."""
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._minute is not None and self._counts:
            stamp = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(self._minute * 60))
            counts = " ".join(f"{method}={'/'.join(map(str, n))}" for method, n in sorted(self._counts.items()))
            print(f"slack-calls {stamp} {counts}", file=sys.stderr, flush=True)
        self._minute = None
        self._counts = {}


class Slack:
    def __init__(
        self,
        token: str,
        channel: str,
        client: httpx.AsyncClient,
        *,
        named: bool,
        icons: Path,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        if not token.startswith("xoxb-"):
            raise ValueError("A dedicated Slack bot token is required.")
        self._token = token
        self._channel = channel
        self._client = client
        self._named = named
        # The host's icon map, read on every named post like owners and keys, so a change needs no restart.
        self._icons = icons
        self._monotonic = monotonic
        # On `monotonic`: the end of the latest delay a rate-limit answer to any call named. Only the hub waits for it.
        self.quiet_until = float("-inf")
        self._tally = Tally(monotonic, wall)

    async def _call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        params = {**params, **PINNED.get(method, {}), "channel": self._channel}
        if method not in WRITES:
            params["include_all_metadata"] = "true"
        self._tally.started(method)
        try:
            data, _ = await _send(self._client, self._token, method, params)
        except SlackError as error:
            if error.retry_after is not None:
                self._tally.limited(method)
                self.quiet_until = max(self.quiet_until, self._monotonic() + error.retry_after)
            raise
        # Slack accepts a post whose metadata it refuses, answers ok, and says so only in a warning; such a post
        # reads as legacy and can never be edited as work.
        warnings = [str(data.get("warning", "")), *data.get("response_metadata", {}).get("warnings", [])]
        if method in WRITES and any("metadata" in warning for warning in warnings):
            raise SlackError(f"Slack saved the post without its metadata ({', '.join(filter(None, warnings))}).")
        return data

    def write_counts(self) -> None:
        """The count line of the minute in progress, written now: a stop calls it after its drain."""
        self._tally.flush()

    async def history(self, **params: Any) -> dict[str, Any]:
        return await self._call("conversations.history", params)

    async def replies(self, ts: str, **params: Any) -> dict[str, Any]:
        return await self._call("conversations.replies", {**params, "ts": ts})

    async def post(self, **params: Any) -> dict[str, Any]:
        # The sender is set here alone; Slack ignores a name and icon beside as_user=true.
        params = {
            key: value for key, value in params.items() if key not in ("username", "icon_emoji", "icon_url", "as_user")
        }
        if self._named:  # every post carries its label's metadata; the name comes from there and nowhere else
            label = params["metadata"]["event_payload"]["label"]
            if not (isinstance(label, str) and LABEL.fullmatch(label)):
                raise ValueError("a post is named only after a valid label")
            params |= {"username": f"{label}{SUFFIX}", "icon_emoji": icon(label, assigned_icons(self._icons))}
        return await self._call("chat.postMessage", params)

    async def update(self, ts: str, **params: Any) -> dict[str, Any]:
        return await self._call("chat.update", {**params, "ts": ts})

    async def scan(
        self, method: str, pages: int, stop: Callable[[dict[str, Any]], bool] | None = None, **params: Any
    ) -> Scan:
        """History or a thread, read page by page until Slack has no more, a message satisfies `stop`, or `pages` pages
        were read. The pages run from the newest messages back or, with `oldest` in `params`, from it forward."""
        messages: list[dict[str, Any]] = []
        page_of: list[int] = []
        cursor: str | None = None
        for number in range(pages):
            request = {**params, "limit": LIMITS["page_size"], **({"cursor": cursor} if cursor else {})}
            data = await self._call(method, request)
            page = list(data.get("messages", []))
            messages.extend(page)
            page_of.extend([number] * len(page))
            cursor = data.get("response_metadata", {}).get("next_cursor") or None
            if cursor is None:
                # `has_more` with no cursor leaves the rest out of reach, so the window was not all seen.
                return Scan(messages, not data.get("has_more"), page_of)
            if stop is not None and any(stop(message) for message in page):
                break
        return Scan(messages, False, page_of)
