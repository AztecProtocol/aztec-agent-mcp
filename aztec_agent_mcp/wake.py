"""Waits: a watcher's long poll on `POST /mcp?wake`, authorized by watch tickets alone.

A wait names up to WAKE["tickets_max"] heads of one label, each at the cursor its ticket carries, and is answered only
with which of them have news or are gone. While any wait is open, and only then, one poller reads Slack for all of
them: one history page a cycle, rotating back to the oldest watched head, and a few watched threads. What it learns
is kept per head (`Board`), so the reads do not grow with the waits.
"""

import asyncio
import json
import math
import sys
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from aztec_agent_mcp.config import Config
from aztec_agent_mcp.heads import as_head
from aztec_agent_mcp.limits import LIMITS
from aztec_agent_mcp.slack import Identity, Slack, SlackError
from aztec_agent_mcp.tickets import TS, Ticket, Tickets, Unavailable
from aztec_agent_mcp.trust import provenance

# Every number a wait, its tickets and its Slack reads go by; tests/test_server.py pins them as literals.
WAKE = MappingProxyType(
    {
        "tickets_max": 16,
        "body_max_bytes": 4096,
        "body_readers": 24,
        "body_seconds": 2,
        "hold_seconds": 25,
        "history_pages": 3,
        "head_days": 14,
        "ticket_seconds": 14_400,
        # Read by no code here: the window a waiting client spreads its ticket renewals over.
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
)
STOPPING: Literal["stopping"] = "stopping"


def stamp(value: object) -> Decimal | None:
    """A Slack ts as a number, or None for anything else."""
    return Decimal(value) if isinstance(value, str) and TS.fullmatch(value) else None


@dataclass
class Entry:
    """What the poller knows of one watched head. Replies in (start, end] were all returned by a read."""

    label: str
    used_at: float
    # Whether a history page showed the head since it was first watched; until then nothing about it is decided.
    seen: bool = False
    latest: Decimal | None = None
    start: Decimal | None = None
    end: Decimal | None = None
    # The newest reply by a person, or by an agent of another label, that a read returned.
    news: Decimal | None = None
    # Complete reads in a row that did not return `latest`: a lagging read, or a deleted last reply.
    missed: int = 0
    read_at: float = float("-inf")
    gone: bool = False


@dataclass
class Sweep:
    """History read from the newest page back to the oldest head watched when it began, which alone it judges."""

    oldest: Decimal
    heads: frozenset[str]
    cursor: str | None = None
    pages: int = 0
    # The oldest ts any page of the sweep held.
    floor: Decimal | None = None


@dataclass(frozen=True)
class Read:
    head: str
    after: Decimal
    # From a wait's cursor below the covered interval: the result replaces the interval unless it reaches it.
    replace: bool


@dataclass(eq=False)
class Wait:
    label: str
    tickets: tuple[Ticket, ...]
    future: asyncio.Future[tuple[list[str], list[str]] | Literal["stopping"]]

    @property
    def open(self) -> bool:
        return not self.future.done()


class Board:
    """The poller's decisions, from the pages Slack returned and the waits open; it reads no clock and makes no call."""

    def __init__(self, identity: Identity, numbers: Mapping[str, Any]) -> None:
        self.entries: dict[str, Entry] = {}
        self.sweep: Sweep | None = None
        self._identity = identity
        self._n = numbers
        # Labels, the one whose thread was read longest ago first.
        self._turns: dict[str, None] = {}

    def watch(self, wait: Wait, now: float) -> None:
        for ticket in wait.tickets:
            self.entries.setdefault(ticket.head, Entry(ticket.label, now)).used_at = now

    def page_request(self, waits: Iterable[Wait]) -> dict[str, Any] | None:
        """The next history page to read, starting a sweep over the heads watched now; None when none is."""
        heads = frozenset(
            ticket.head
            for wait in waits
            if wait.open
            for ticket in wait.tickets
            if ticket.head in self.entries and not self.entries[ticket.head].gone
        )
        if self.sweep is not None and not self.sweep.heads & heads:
            self.sweep = None
        if self.sweep is None:
            if not heads:
                return None
            # `oldest` is exclusive: a second before the oldest head keeps it on the pages.
            self.sweep = Sweep(min(Decimal(head) for head in heads) - 1, heads)
        cursor = {"cursor": self.sweep.cursor} if self.sweep.cursor else {}
        return {"oldest": str(self.sweep.oldest), "limit": LIMITS["page_size"], **cursor}

    def end_sweep(self) -> None:
        self.sweep = None

    def page(self, data: Mapping[str, Any]) -> None:
        sweep = self.sweep
        if sweep is None:
            return
        messages, meta = data.get("messages"), data.get("response_metadata") or {}
        # A row that cannot be placed could be a watched head: such a page proves nothing, and ends the sweep.
        if not (
            isinstance(messages, list)
            and isinstance(meta, dict)
            and all(isinstance(m, dict) and stamp(m.get("ts")) is not None for m in messages)
        ):
            self.sweep = None
            return
        first = sweep.pages == 0
        sweep.pages += 1
        shown = {m["ts"]: m for m in messages if m["ts"] in sweep.heads and m["ts"] in self.entries}
        for ts, message in shown.items():
            entry = self.entries[ts]
            head = as_head(message, self._identity)
            if head is None or head.work.label != entry.label or not head.open:
                entry.gone = True
                continue
            latest = stamp(message.get("latest_reply"))
            if latest != entry.latest:
                entry.latest, entry.missed = latest, 0
            entry.seen = True
        if messages:
            stamps = [Decimal(m["ts"]) for m in messages]
            # Page 1 is the newest: a head newer than all of it would be on it.
            low, high = min(stamps), Decimal("Infinity") if first else max(stamps)
            self._gone(head for head in sweep.heads if head not in shown and low <= Decimal(head) <= high)
            sweep.floor = low if sweep.floor is None else min(sweep.floor, low)
        cursor = meta.get("next_cursor") or None
        exhausted = cursor is None and not data.get("has_more")
        capped = sweep.pages >= self._n["history_pages"]
        reached = sweep.floor is not None and sweep.floor <= min(Decimal(head) for head in sweep.heads)
        if cursor is None or capped or reached:
            # An empty page after a cursor proves nothing below the last one: a deletion may have shifted the cursor
            # past a head, which then sits between pages, unresolved.
            if (exhausted or capped) and (messages or first):
                floor = sweep.floor
                self._gone(
                    head for head in sweep.heads if head not in shown and (floor is None or Decimal(head) < floor)
                )
            self.sweep = None
        else:
            sweep.cursor = str(cursor)

    def _gone(self, heads: Iterable[str]) -> None:
        for head in heads:
            if head in self.entries:
                self.entries[head].gone = True

    def _settled(self, entry: Entry, cursor: Decimal) -> bool:
        """Whether a wait at `cursor` has news, or is known to have none up to the head's latest reply."""
        if entry.news is not None and entry.news > cursor:
            return True
        if entry.latest is None or entry.latest <= cursor:
            return True
        return entry.start is not None and entry.end is not None and entry.start <= cursor and entry.end >= entry.latest

    def next_read(self, waits: Iterable[Wait], now: float) -> Read | None:
        """The thread to read next: labels in turn, and within one the head read longest ago."""
        lowest: dict[str, Decimal] = {}
        for wait in waits:
            if not wait.open:
                continue
            for ticket in wait.tickets:
                entry = self.entries.get(ticket.head)
                cursor = Decimal(ticket.cursor)
                if entry is None or entry.gone or not entry.seen or self._settled(entry, cursor):
                    continue
                if entry.missed >= self._n["missed_reads"] and now - entry.read_at < self._n["missed_gap_seconds"]:
                    continue
                lowest[ticket.head] = min(lowest.get(ticket.head, cursor), cursor)
        if not lowest:
            return None
        labels = {self.entries[head].label for head in lowest}
        fresh = labels - self._turns.keys()
        label = min(fresh) if fresh else next(label for label in self._turns if label in labels)
        head = min(
            (head for head in lowest if self.entries[head].label == label), key=lambda h: self.entries[h].read_at
        )
        entry, cursor = self.entries[head], lowest[head]
        if entry.start is None or entry.end is None or cursor < entry.start:
            return Read(head, cursor, replace=True)
        return Read(head, entry.end, replace=False)

    def read_failed(self, read: Read, now: float) -> None:
        if (entry := self.entries.get(read.head)) is not None:
            self._served(entry, now)

    def _served(self, entry: Entry, now: float) -> None:
        entry.read_at = now
        self._turns.pop(entry.label, None)
        self._turns[entry.label] = None

    def thread(self, read: Read, messages: list[dict[str, Any]], complete: bool, now: float) -> None:
        entry = self.entries.get(read.head)
        if entry is None:
            return
        self._served(entry, now)
        # A row that cannot be placed could be news: such a read covers nothing.
        if not all(isinstance(m, dict) and stamp(m.get("ts")) is not None for m in messages):
            return
        replies = [
            (ts, message)
            for message in messages
            if message.get("thread_ts") == read.head
            and (ts := stamp(message.get("ts"))) is not None
            and ts > read.after
            and message.get("ts") != read.head
        ]
        newest = max((ts for ts, _ in replies), default=None)
        for ts, message in replies:
            origin = provenance(message, self._identity)
            if origin.kind == "person" or (origin.kind == "agent" and origin.label != entry.label):
                entry.news = ts if entry.news is None else max(entry.news, ts)
        top = read.after if newest is None else newest
        if read.replace:
            # A read that stops short of the old interval says nothing of the gap, complete or not: Slack may lag.
            reached = entry.start is not None and entry.end is not None and top >= entry.start
            entry.end = max(top, entry.end) if reached and entry.end is not None else top
            entry.start = read.after
        else:
            entry.end = top if entry.end is None else max(entry.end, top)
        if entry.latest is not None and newest is not None and newest >= entry.latest:
            entry.missed = 0
        elif entry.latest is not None and complete:
            entry.missed += 1

    def answer(self, wait: Wait) -> tuple[list[str], list[str]] | None:
        news, gone = [], []
        for ticket in wait.tickets:
            entry = self.entries.get(ticket.head)
            if entry is None:
                continue
            if entry.gone:
                gone.append(ticket.head)
            elif entry.news is not None and entry.news > Decimal(ticket.cursor):
                news.append(ticket.head)
        return (news, gone) if news or gone else None

    def evict(self, waits: Iterable[Wait], now: float) -> None:
        used = {ticket.head for wait in waits if wait.open for ticket in wait.tickets}
        for head in used & self.entries.keys():
            self.entries[head].used_at = now
        for head, entry in list(self.entries.items()):
            if head not in used and (entry.gone or now - entry.used_at >= self._n["cache_idle_seconds"]):
                del self.entries[head]


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("a key repeats")
    return dict(pairs)


def whole(seconds: float) -> str:
    """A `Retry-After` value: whole seconds, rounded up and never negative, since the waiter reads digits only."""
    return str(max(0, math.ceil(seconds)))


def respond(status: int, content: Mapping[str, Any], **headers: str) -> JSONResponse:
    names = {key.replace("_", "-").title(): value for key, value in headers.items()}
    return JSONResponse(content, status, {"Cache-Control": "no-store", **names})


class Hub:
    """Admits waits, holds them, and runs the one poller that answers them."""

    def __init__(
        self,
        config: Config,
        identity: Identity,
        slack: Slack,
        *,
        numbers: Mapping[str, Any] = WAKE,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.tickets = Tickets(config.channel, config.keys_dir, int(numbers["ticket_seconds"]))
        self.board = Board(identity, numbers)
        self.waits: set[Wait] = set()
        self._host = urlsplit(config.public_origin).hostname
        self._slack = slack
        self._n = numbers
        # Slack.quiet_until is on this same clock.
        self._clock = clock
        self._sleep = sleep
        self._readers = 0
        self._closing = False
        self._closed = asyncio.Event()
        self._poller: asyncio.Task[None] | None = None
        # When each kind of read last started, kept across idle gaps so pacing holds whenever the poller restarts.
        self._last = {"history": float("-inf"), "replies": float("-inf")}

    async def serve(self, scope: Scope, receive: Receive, send: Send) -> None:
        refusal = self._refusal(scope)
        if refusal is not None:
            return await refusal(scope, receive, send)
        self._readers += 1
        try:
            body = await self._read(receive, int(Headers(scope=scope)["content-length"]))
        finally:
            self._readers -= 1
        if body is None:
            return None
        if isinstance(body, int):
            return await self._ended(body)(scope, receive, send)
        raw = self._parse(body)
        try:
            tickets = self._verified(raw or [])
            if raw is None:
                response = respond(400, {"error": "body"})
            elif tickets is None:
                response = respond(403, {"refused": True})
            elif len({t.label for t in tickets}) != 1 or len({t.head for t in tickets}) != len(tickets):
                response = respond(400, {"error": "tickets"})
            elif self._closing:
                response = self._ended(503)
            elif self._full(tickets[0].label):
                response = respond(429, {"error": "busy"}, retry_after=whole(self._n["hold_seconds"]))
            else:
                answer = await self._hold(tickets, receive)
                if answer is None:
                    return None
                if answer == STOPPING:
                    response = self._ended(503)
                elif self._verified(raw) is None:
                    response = respond(403, {"refused": True})
                else:
                    response = respond(200, {"news": answer[0], "gone": answer[1]})
        except Unavailable:
            # A refusal would end the waiter for good; a 503 sends it back after a pause.
            response = respond(503, {"error": "unavailable"}, retry_after=whole(self._n["stopping_retry_seconds"]))
        return await response(scope, receive, send)

    def _verified(self, raw: list[str]) -> tuple[Ticket, ...] | None:
        tickets = []
        for each in raw:
            if (ticket := self.tickets.verify(each)) is None:
                return None
            tickets.append(ticket)
        return tuple(tickets)

    def _ended(self, status: int) -> JSONResponse:
        if status == 503:
            return respond(503, {"error": "stopping"}, retry_after=whole(self._n["stopping_retry_seconds"]))
        return respond(status, {"error": "timeout" if status == 408 else "body"})

    def _full(self, label: str) -> bool:
        open_waits = [wait for wait in self.waits if wait.open]
        mine = sum(wait.label == label for wait in open_waits)
        return bool(len(open_waits) >= self._n["waits_max"] or mine >= self._n["waits_per_label"])

    def _refusal(self, scope: Scope) -> JSONResponse | None:
        """Every refusal decided before a byte of the body is read."""
        headers = Headers(scope=scope)
        if scope["method"] != "POST":
            return respond(405, {"error": "method"}, allow="POST")
        if headers.get("host") != self._host:
            return respond(421, {"error": "host"})
        if "origin" in headers:
            return respond(403, {"error": "origin"})
        # By raw name in any case, since a server need not lowercase it.
        if any(name.lower() == b"authorization" for name, _ in scope["headers"]):
            return respond(400, {"error": "authorization"})
        if headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
            return respond(415, {"error": "content-type"})
        lengths = headers.getlist("content-length")
        if len(lengths) != 1 or not (lengths[0].isascii() and lengths[0].isdigit()) or len(lengths[0]) > 9:
            return respond(400, {"error": "content-length"})
        if int(lengths[0]) > self._n["body_max_bytes"]:
            return respond(413, {"error": "content-length"})
        if self._closing:
            return self._ended(503)
        if self._readers >= self._n["body_readers"]:
            return respond(429, {"error": "busy"}, retry_after=whole(self._n["body_seconds"]))
        return None

    async def _unless_closed[T](self, step: Awaitable[T]) -> T | None:
        task = asyncio.ensure_future(step)
        closed = asyncio.ensure_future(self._closed.wait())
        try:
            await asyncio.wait({task, closed}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for pending in (task, closed):
                if not pending.done():
                    pending.cancel()
        return task.result() if task.done() and not task.cancelled() and not self._closed.is_set() else None

    async def _read(self, receive: Receive, length: int) -> bytes | int | None:
        """The body; else the status that ends the request, or None when the client left and needs no answer."""
        body = bytearray()
        try:
            async with asyncio.timeout(self._n["body_seconds"]):
                while True:
                    message = await self._unless_closed(receive())
                    if message is None:
                        return 503
                    if message["type"] == "http.disconnect":
                        return None
                    body += message.get("body", b"")
                    if len(body) > length:
                        return 400
                    if not message.get("more_body", False):
                        break
        except TimeoutError:
            return 408
        return bytes(body) if len(body) == length else 400

    def _parse(self, body: bytes) -> list[str] | None:
        try:
            data = json.loads(body, object_pairs_hook=_unique)
        except (ValueError, RecursionError):
            return None
        if not isinstance(data, dict) or set(data) != {"tickets"}:
            return None
        tickets = data["tickets"]
        if not isinstance(tickets, list) or not 1 <= len(tickets) <= self._n["tickets_max"]:
            return None
        return tickets if all(isinstance(ticket, str) for ticket in tickets) else None

    async def _hold(
        self, tickets: tuple[Ticket, ...], receive: Receive
    ) -> tuple[list[str], list[str]] | Literal["stopping"] | None:
        """Register a wait and hold it: its answer, STOPPING, or None when the client left."""
        wait = self.admit(tickets)
        if wait.future.done():
            self.waits.discard(wait)
            return wait.future.result()
        if self._poller is None or self._poller.done():
            self._poller = asyncio.create_task(self._poll())
        left = asyncio.ensure_future(receive())
        either: set[asyncio.Future[Any]] = {wait.future, left}
        try:
            await asyncio.wait(either, timeout=self._n["hold_seconds"], return_when=asyncio.FIRST_COMPLETED)
        finally:
            self.waits.discard(wait)
            if not left.done():
                left.cancel()
        if wait.future.done():
            return wait.future.result()
        wait.future.cancel()
        return None if left.done() and not left.cancelled() else ([], [])

    def admit(self, tickets: tuple[Ticket, ...]) -> Wait:
        """Register a wait, answered at once when what is known already settles it."""
        wait = Wait(tickets[0].label, tickets, asyncio.get_running_loop().create_future())
        # Evict first: what no wait used for the idle limit must not answer this one.
        self.board.evict(self.waits, self._clock())
        if not any(other.open for other in self.waits):
            # A cursor kept through a gap with no wait open is of any age: the first wait after one starts at page 1.
            self.board.end_sweep()
        self.waits.add(wait)
        self.board.watch(wait, self._clock())
        self._deliver()
        return wait

    def _deliver(self) -> None:
        for wait in self.waits:
            if wait.open and (answer := self.board.answer(wait)) is not None:
                wait.future.set_result(answer)
        self.board.evict(self.waits, self._clock())

    async def _pace(self, kind: str) -> bool:
        """Wait until a read of `kind` may start; False once no wait is open or the hub closes."""
        gap = self._n[f"{kind}_gap_seconds"]
        while not self._closing and any(wait.open for wait in self.waits):
            delay = max(self._last[kind] + gap, self._slack.quiet_until) - self._clock()
            if delay <= 0:
                return True
            await self._sleep(delay)
        return False

    async def _poll(self) -> None:
        while not self._closing and any(wait.open for wait in self.waits):
            try:
                await self.cycle()
            except Exception as error:  # a bug in one cycle must not end the waits' only reader
                print(f"wake: a poller cycle failed ({type(error).__name__})", file=sys.stderr, flush=True)
                await self._sleep(self._n["history_gap_seconds"])

    async def cycle(self) -> None:
        """One history page, then at most `replies_per_cycle` thread reads, each paced from its own kind's last."""
        if not await self._pace("history"):
            return
        request = self.board.page_request(self.waits)
        self._last["history"] = self._clock()
        if request is None:
            return
        try:
            data = await self._slack.history(**request)
        except Exception as error:  # an answer that is not JSON too: the next cycle starts at page 1
            self.board.end_sweep()
            if isinstance(error, SlackError):
                return
            raise
        self.board.page(data)
        self._deliver()
        for _ in range(self._n["replies_per_cycle"]):
            if self.board.next_read(self.waits, self._clock()) is None or not await self._pace("replies"):
                return
            read = self.board.next_read(self.waits, self._clock())
            if read is None:
                return
            self._last["replies"] = self._clock()
            try:
                scan = await self._slack.scan("conversations.replies", 1, ts=read.head, oldest=str(read.after))
            except Exception as error:  # the turn passes either way, so one bad thread holds back no other
                self.board.read_failed(read, self._clock())
                if isinstance(error, SlackError):
                    return
                raise
            self.board.thread(read, scan.messages, scan.complete, self._clock())
            self._deliver()

    async def close(self) -> None:
        """Stop admitting, answer every open wait 503, end every body being read, and stop the poller. Idempotent."""
        self._closing = True
        self._closed.set()
        for wait in self.waits:
            if wait.open:
                wait.future.set_result(STOPPING)
        if self._poller is not None:
            self._poller.cancel()
            await asyncio.gather(self._poller, return_exceptions=True)
        self.board.entries.clear()
        self.board.sweep = None
