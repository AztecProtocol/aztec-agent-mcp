"""Hold every wait WAKE allows (320) open on the real server over loopback HTTP, against the fake Slack, and check
what they cost.

scripts/check.sh runs `python -m dev.load`. One process with no children: it owns its port (bound once, port 0) and
its directory under .run-state/, and stops only the server it started, so it is safe beside other runs. Every cap and
the body deadline are WAKE's; only the poller's gaps are shortened, so cycles can be counted in seconds. The checks
are structural (what the hub and the server still hold afterwards); RSS is printed for the record. Exits 0 only when
every check passed within 20 s.
"""

import asyncio
import json
import logging
import os
import resource
import shutil
import signal
import socket
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

import httpx
import uvicorn

from aztec_agent_mcp import keys
from aztec_agent_mcp.app import Server, create_app
from aztec_agent_mcp.config import Config
from aztec_agent_mcp.slack import ICON_MAP, Slack, identify
from aztec_agent_mcp.wake import WAKE, Hub
from dev.fake_slack import APP_ID, BOT_ID, BOT_USER, REPO, FakeSlack, guard_sockets
from dev.serve import CHANNEL, ORIGIN, TOKEN, loopback_host_shim

ROOT = Path(__file__).resolve().parent.parent
BUDGET = 20.0
PER_LABEL, TOTAL, READERS = (int(WAKE[name]) for name in ("waits_per_label", "waits_max", "body_readers"))
# Labels enough to fill every cap, and one more to ask for the wait past the total.
LABELS = [f"load-{n}" for n in range(-(-TOTAL // PER_LABEL) + 1)]
FULL = LABELS[:-1]
HEADS = 4
NUMBERS = {**WAKE, "history_gap_seconds": 0.2, "replies_gap_seconds": 0.1}
CYCLES = 6
# Both ends of about 350 loopback connections, and the interpreter's own.
FILES = 1024


class LoadFailure(Exception):
    pass


def check(condition: bool, failure: str) -> None:
    if not condition:
        raise LoadFailure(failure)


async def until(condition: Callable[[], bool], what: str, seconds: float = 5) -> None:
    try:
        async with asyncio.timeout(seconds):
            while not condition():  # noqa: ASYNC110 - the hub's state has no event to wait on
                await asyncio.sleep(0.01)
    except TimeoutError:
        raise LoadFailure(f"timed out waiting for {what}") from None


class Exchange:
    """One raw HTTP/1.1 request to the wake URL, its body held back when `stall`, and its answer when it comes."""

    def __init__(self, port: int, label: str, n: int, heads: dict[str, str], stall: bool = False) -> None:
        self.port, self.label, self.n, self.heads, self.stall = port, label, n, heads, stall
        self.body = json.dumps({"tickets": list(heads.values())}).encode()
        self.sent = 0.0
        self.answer: asyncio.Future[tuple[int, bytes, float]] | None = None
        self.writer: asyncio.StreamWriter | None = None

    async def open(self) -> "Exchange":
        reader, self.writer = await asyncio.open_connection("127.0.0.1", self.port)
        head = (
            f"POST /mcp?wake HTTP/1.1\r\nHost: 127.0.0.1:{self.port}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(self.body)}\r\nConnection: close\r\n\r\n"
        )
        # Stamped before the server can see the headers, so a deadline it measures never reads short here.
        self.sent = time.monotonic()
        self.writer.write(head.encode() + (b"" if self.stall else self.body))
        await self.writer.drain()
        self.answer = asyncio.ensure_future(self._read(reader, self.writer))
        return self

    @staticmethod
    async def _read(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> tuple[int, bytes, float]:
        try:
            status = int((await reader.readline()).split()[1])
            length = 0
            while (line := await reader.readline()) not in (b"\r\n", b""):
                name, _, value = line.decode().partition(":")
                if name.strip().lower() == "content-length":
                    length = int(value)
            return status, await reader.readexactly(length), time.monotonic()
        finally:
            writer.close()

    @property
    def answered(self) -> bool:
        return self.answer is not None and self.answer.done()

    async def result(self) -> tuple[int, bytes, float]:
        if self.answer is None:
            raise LoadFailure("an exchange was never opened")
        try:
            return await asyncio.wait_for(asyncio.shield(self.answer), 5)
        except TimeoutError:
            raise LoadFailure(f"no answer within 5 s to a wait of {self.label}") from None

    async def leave(self) -> None:
        if self.writer is None or self.answer is None:
            raise LoadFailure("an exchange was never opened")
        self.abandon()
        await asyncio.gather(self.answer, return_exceptions=True)

    def abandon(self) -> None:
        if self.writer is not None:
            self.writer.close()
        if self.answer is not None:
            self.answer.cancel()


class Cycles:
    """The history and thread reads each finished poller cycle made."""

    def __init__(self, hub: Hub, fake: FakeSlack) -> None:
        self.made: list[tuple[int, int]] = []
        cycle = hub.cycle

        async def counted() -> None:
            before = len(fake.calls)
            try:
                await cycle()
            finally:
                methods = [call.method for call in fake.calls[before:]]
                self.made.append((methods.count("conversations.history"), methods.count("conversations.replies")))

        setattr(hub, "cycle", counted)  # noqa: B010 - the poller calls self.cycle; this counts each one

    @property
    def done(self) -> int:
        return len(self.made)

    def since(self, start: int) -> tuple[int, int]:
        return sum(history for history, _ in self.made[start:]), sum(replies for _, replies in self.made[start:])

    async def calls(self, n: int, then: Callable[[], None]) -> tuple[int, int]:
        """History and thread reads in the `n` cycles after `then` runs at the end of one."""
        start = self.done
        await until(lambda: self.done > start, "a poller cycle")
        first = self.done
        then()
        await until(lambda: self.done >= first + n, f"{n} poller cycles")
        return self.since(first)[0] - self.since(first + n)[0], self.since(first)[1] - self.since(first + n)[1]


def plant_heads(fake: FakeSlack) -> dict[str, list[str]]:
    """Open heads of every label, as declare_work leaves them in Slack."""
    heads: dict[str, list[str]] = {}
    for label in LABELS:
        for n in range(HEADS):
            payload = {"v": 1, "label": label, "title": f"load {n}", "status": "working", "goal": "g", "reason": "r"}
            metadata = {"event_type": "xcomms_work", "event_payload": payload}
            message = fake.add(f"[{label}] load {n}", user=BOT_USER, bot_id=BOT_ID, app_id=APP_ID, metadata=metadata)
            heads.setdefault(label, []).append(str(message["ts"]))
    return heads


def note(fake: FakeSlack, label: str, head: str) -> None:
    """An agent's own note in its head's thread: news to no wait of that label, but a thread the poller must read."""
    payload = {"v": 1, "label": label, "kind": "note", "work_ts": head}
    metadata = {"event_type": "xcomms_update", "event_payload": payload}
    fake.add("a note", user=BOT_USER, thread_ts=head, bot_id=BOT_ID, app_id=APP_ID, metadata=metadata)


async def exercise(
    hub: Hub, server: Server, port: int, fake: FakeSlack, mint: Callable[[str], dict[str, str]], opened: list[Exchange]
) -> str:
    cycles = Cycles(hub, fake)
    tickets = {label: mint(label) for label in LABELS}

    def wait(label: str, n: int = 0, stall: bool = False) -> Exchange:
        opened.append(Exchange(port, label, n, dict(list(tickets[label].items())[: 1 + n % HEADS]), stall))
        return opened[-1]

    # The same workload, one own note on a watched thread, read with one wait and with every wait open.
    expected = (CYCLES, 1)
    one = await wait(LABELS[0]).open()
    await until(lambda: len(hub.waits) == 1, "one wait")
    single = await cycles.calls(CYCLES, lambda: note(fake, LABELS[0], next(iter(tickets[LABELS[0]]))))
    check(single == expected, f"history and thread reads with one wait: {single}, not {expected}")
    check(not one.answered, "an agent's own note answered its wait")
    await one.leave()
    await until(lambda: not hub.waits, "a client that left to free its slot")

    # All but the last wait, so the label cap is met while the total is not; then the last, then one past the total.
    slots = [(label, n) for label in FULL for n in range(PER_LABEL)][:TOTAL]
    held = [await wait(label, n).open() for label, n in slots[:-1]]
    await until(lambda: len(hub.waits) == TOTAL - 1, f"{TOTAL - 1} waits")
    over_label = await wait(FULL[0], PER_LABEL).open()
    check((await over_label.result())[0] == 429, f"a label's wait number {PER_LABEL + 1} was not refused with 429")
    held.append(await wait(*slots[-1]).open())
    await until(lambda: len(hub.waits) == TOTAL, f"{TOTAL} waits")
    over_all = await wait(LABELS[-1]).open()
    check((await over_all.result())[0] == 429, f"wait number {TOTAL + 1} was not refused with 429")

    stalled = [await wait(FULL[n % len(FULL)], n, stall=True).open() for n in range(READERS)]
    await until(lambda: hub._readers == READERS, f"{READERS} stalled bodies")
    extra = await wait(FULL[0], 0, stall=True).open()
    check((await extra.result())[0] == 429, f"body number {READERS + 1} was read beside {READERS} stalled ones")
    many = await cycles.calls(CYCLES, lambda: note(fake, FULL[5], next(iter(tickets[FULL[5]]))))
    check(many == single, f"history and thread reads: {many} with {TOTAL} waits, {single} with one")
    for each in stalled:
        status, _, at = await each.result()
        check(status == 408, f"a stalled body ended with {status}")
        late = at - each.sent
        check(WAKE["body_seconds"] <= late < WAKE["body_seconds"] + 0.75, f"a stalled body ended after {late:.2f} s")
    check(len(hub.waits) == TOTAL and not any(each.answered for each in held), "a stalled body disturbed a held wait")

    card = list(tickets[FULL[3]])[HEADS - 1]
    told = [each for each in held if card in each.heads]
    before = cycles.done
    fake.add("a person's reply", thread_ts=card)
    await until(lambda: all(each.answered for each in told), "the waits on the card a person replied on")
    took, (_, reads) = cycles.done - before, cycles.since(before)
    check(took <= 2 and reads == 1, f"news took {took} cycles and {reads} thread reads for {len(told)} waits")
    for each in told:
        status, body, _ = await each.result()
        check((status, json.loads(body)) == (200, {"news": [card], "gone": []}), f"news answered {status} {body!r}")
    check(not any(each.answered for each in held if each not in told), "a wait on another card was answered")

    tickets[FULL[3]] = mint(FULL[3])
    held = [each for each in held if each not in told] + [await wait(each.label, each.n).open() for each in told]
    await until(lambda: len(hub.waits) == TOTAL, f"{TOTAL} waits again")

    server.should_exit = True
    stopping = time.monotonic()
    answers = [await each.result() for each in held]
    check({status for status, _, _ in answers} == {503}, "a wait open at the stop was not answered 503")
    slowest = max(at for _, _, at in answers) - stopping
    check(slowest < 1, f"the stop took {slowest:.2f} s to answer {TOTAL} waits")
    return f"{len(held)} waits, {len(told)} told in {took} cycles, stop answered in {slowest:.2f} s"


async def run(fake: FakeSlack, run_dir: Path) -> str:
    keys_dir, owners_dir = run_dir / "keys", run_dir / "owners"
    owners_dir.mkdir()
    for label in LABELS:
        keys.issue(keys_dir, label)
    config = Config(CHANNEL, REPO, ORIGIN, keys_dir, owners_dir, wake=True)
    async with httpx.AsyncClient(transport=fake.transport) as upstream:
        identity = await identify(TOKEN, upstream)
        slack = Slack(TOKEN, CHANNEL, upstream, named=identity.named, icons=owners_dir / ICON_MAP)
        hub = Hub(config, identity, slack, numbers=NUMBERS)
        app = create_app(config, identity, slack, clock=fake.now, hub=hub)
        heads = plant_heads(fake)

        def mint(label: str) -> dict[str, str]:
            digest = keys.digest(keys_dir, label)
            if digest is None:
                raise LoadFailure(f"no key on record for {label}")
            cursors = {head: str(fake.messages[head].get("latest_reply", head)) for head in heads[label]}
            return hub.tickets.mint(label, digest, cursors)

        sock = socket.create_server(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = Server(uvicorn.Config(loopback_host_shim(app, port), log_level="warning"), hub, slack)
        serving = asyncio.ensure_future(server.serve(sockets=[sock]))
        opened: list[Exchange] = []
        try:
            await until(lambda: server.started, "the server to start")
            summary = await exercise(hub, server, port, fake, mint, opened)
            check(bool((await asyncio.wait({serving}, timeout=5))[0]), "the server did not stop within 5 s")
            serving.result()
        finally:
            server.should_exit = True
            for each in opened:
                each.abandon()
            if not (await asyncio.wait({serving}, timeout=5))[0]:
                serving.cancel()
            sock.close()
        check(not hub.waits and hub._readers == 0, "the hub still holds a wait or a body reader")
        check(not hub.board.entries and hub.board.sweep is None, "the hub still holds a cache entry or a sweep")
        check(hub._poller is None or hub._poller.done(), "the poller still runs")
        check(not server.server_state.connections, "the server still holds a connection")
    others = asyncio.all_tasks() - {asyncio.current_task()}
    check(not others, f"tasks left running: {others}")
    return summary


def descriptors() -> None:
    """Raise this process's own soft limit on open files to what the run needs, within the hard limit."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if soft != resource.RLIM_INFINITY and soft < FILES:
        if hard != resource.RLIM_INFINITY and hard < FILES:
            sys.exit(f"dev.load needs {FILES} open files and the hard limit here is {hard}: raise it and run again.")
        resource.setrlimit(resource.RLIMIT_NOFILE, (FILES, hard))


def main() -> int:
    started = time.monotonic()
    # The MCP and HTTP libraries log every request at INFO; the run reports its own result.
    logging.disable(logging.INFO)
    descriptors()
    (ROOT / ".run-state").mkdir(exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="load-", dir=ROOT / ".run-state"))
    fake = FakeSlack(token=TOKEN, channel=CHANNEL)

    def backstop(signum: int, frame: object) -> None:
        os.write(2, f"load FAILED: still running past its budget; run directory kept: {run_dir}\n".encode())
        os._exit(1)

    # A stop that never ends would hold even the cleanup that follows a timeout.
    signal.signal(signal.SIGALRM, backstop)
    signal.alarm(int(BUDGET) + 10)
    problem = None
    try:
        with guard_sockets(fake):
            summary = asyncio.run(asyncio.wait_for(run(fake, run_dir), BUDGET - (time.monotonic() - started)))
    except TimeoutError:
        problem = f"did not finish within {BUDGET:.0f} s"
    except LoadFailure as failure:
        problem = str(failure)
    if problem is None and fake.violations:
        problem = "the fake Slack received a request outside its policy"
    signal.alarm(0)
    elapsed = time.monotonic() - started
    # Kilobytes on Linux, bytes on macOS.
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // (1024 * 1024 if sys.platform == "darwin" else 1024)
    if problem is not None:
        print(f"load FAILED after {elapsed:.1f} s: {problem}", *fake.violations, sep="\n  ", file=sys.stderr)
        print(f"run directory kept: {run_dir}", file=sys.stderr)
        return 1
    shutil.rmtree(run_dir)
    print(f"load passed in {elapsed:.1f} s: {summary}; peak RSS {peak} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
