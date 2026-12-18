"""The waiter, run as its own process the way an owner's machine runs it: against the real app on loopback, or a
scripted server, with a fake `codex` on PATH and the interpreter `WAITER_PYTHON` names (CI runs this file on 3.9)."""

import asyncio
import contextlib
import dataclasses
import fcntl
import hashlib
import itertools
import json
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from aztec_agent_mcp.app import Server as Uvicorn
from aztec_agent_mcp.app import create_app
from aztec_agent_mcp.config import Config
from aztec_agent_mcp.keys import issue
from aztec_agent_mcp.slack import ICON_MAP, Slack, identify
from aztec_agent_mcp.wake import WAKE, Hub
from dev import serve
from dev.fake_slack import FakeSlack
from tests.conftest import CHANNEL, TOKEN, Server
from tests.support import HOSTILE, NOT_ONE_LINE, OWNERS, head, write_owners

pytestmark = pytest.mark.anyio
ROOT = Path(__file__).resolve().parent.parent
WAITER = ROOT / "waiter"
PYTHON = os.environ.get("WAITER_PYTHON", sys.executable)
SESSION = "3f2b8c1e-5d4a-4e6f-9a7b-1c2d3e4f5a6b"
OTHER_SESSION = "9e8d7c6b-5a49-4382-a1b0-c9d8e7f6a5b4"
QUEUE = [
    "queue",
    "--thread",
    SESSION,
    "--message",
    "Your news waiter ended: a card you voice may have news, or the waiter stopped. "
    "Call list_work now and follow the wake rule.",
]
# The waiter's own numbers, which the program's description states; the server's are WAKE.
PINNED = {
    "TICKETS_MAX": 16,
    "ANSWER_MAX_BYTES": 4096,
    "REQUEST_SECONDS": 35.0,
    "REFUSED_SPREAD_SECONDS": 600.0,
    "RESTART_SPREAD_SECONDS": 180.0,
    "RENEW_MARGIN_SECONDS": 60.0,
    "RENEW_SPREAD_SECONDS": 600.0,
    "OUTAGE_SECONDS": 600.0,
    "BACKOFF_MIN_SECONDS": 2.0,
    "BACKOFF_MAX_SECONDS": 60.0,
    "RETRY_AFTER_MAX_SECONDS": 60.0,
    "STOPPING_SECONDS": 5.0,
    "QUEUE_SECONDS": 15.0,
    "TICKET_SECONDS": 14400,
    "DELAY_MAX_SECONDS": 300,
}
# The same rules on a clock tests can wait out.
FAST = {
    "REQUEST_GAP_SECONDS": 0.05,
    "BACKOFF_MIN_SECONDS": 0.05,
    "BACKOFF_MAX_SECONDS": 0.2,
    "JITTER_SECONDS": 0.05,
    "STOPPING_SECONDS": 0.1,
    "RETRY_AFTER_MAX_SECONDS": 0.5,
    "REFUSED_SPREAD_SECONDS": 0.3,
    "RESTART_SPREAD_SECONDS": 0.3,
    "OUTAGE_SECONDS": 5.0,
    "QUEUE_SECONDS": 5.0,
}
QUICK = {"hold_seconds": 0.5, "history_gap_seconds": 0.05, "replies_gap_seconds": 0.05}
# Runs the waiter with module constants replaced; "fraction" fixes where every random draw lands in its range.
SHIM = """
import ipaddress, json, os, socket, sys

# Nothing a waiter does in a test leaves loopback; an attempt shows on stderr, which every test requires empty.
def local(host):
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False

def refuse(what):
    os.write(2, ("blocked " + what + "\\n").encode())
    raise OSError("blocked")

lookup, connect = socket.getaddrinfo, socket.socket.connect
socket.getaddrinfo = lambda host, *rest, **named: lookup(host, *rest, **named) if local(host) else refuse("lookup")
socket.socket.connect = lambda sock, address: (
    connect(sock, address) if sock.family not in (socket.AF_INET, socket.AF_INET6) or local(address[0])
    else refuse("connect")
)
sys.path.insert(0, sys.argv.pop(1))
import wait_news
changes = json.loads(sys.argv.pop(1))
fraction = changes.pop("fraction", None)
if fraction is not None:
    wait_news.uniform = lambda low, high: low + (high - low) * fraction
# "delay": the run must first sleep this long, for real unless "gate" holds it until the test creates that file.
delay, gate = changes.pop("delay", None), changes.pop("gate", None)
if delay is not None:
    import time
    pause = time.sleep
    def first(seconds):
        time.sleep = pause
        assert seconds == delay, seconds
        if gate is None:
            return pause(seconds)
        while not os.path.exists(gate):
            pause(0.01)
    time.sleep = first
for name, value in changes.items():
    assert hasattr(wait_news, name), name
    setattr(wait_news, name, value)
code = wait_news.main()
assert delay is None or time.sleep is pause, "no delay"
sys.exit(code)
"""
CODEX = """#!{python} -I
import json, os, pathlib, sys, time
home = pathlib.Path(os.environ["FAKE_CODEX"])
with open(home / "calls", "a") as calls:
    calls.write(json.dumps(sys.argv[1:]) + "\\n")
(home / "started").touch()
while not (home / "release").exists():
    time.sleep(0.01)
sys.exit(int((home / "status").read_text()))
"""
LOG_LINE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]{12}\+00:00 [a-z]+( [a-z0-9]+)*")


async def until(condition: Callable[[], bool], seconds: float = 5) -> None:
    async with asyncio.timeout(seconds):
        while not condition():  # noqa: ASYNC110 - a process and a lock file have no event to wait on
            await asyncio.sleep(0.01)


@dataclass
class Run:
    process: asyncio.subprocess.Process

    @property
    def running(self) -> bool:
        return self.process.returncode is None

    async def done(self, seconds: float = 10) -> tuple[int | None, list[str]]:
        """Its exit and output; stdin stays as the test left it."""
        assert self.process.stdout is not None and self.process.stderr is not None
        reading = asyncio.gather(self.process.stdout.read(), self.process.stderr.read(), self.process.wait())
        out, err, _ = await asyncio.wait_for(reading, seconds)
        assert err == b""
        return self.process.returncode, out.decode().splitlines()


@dataclass
class Machine:
    """An owner's machine: its own temp dir, a fake `codex` on PATH, and every waiter it started."""

    root: Path
    processes: list[asyncio.subprocess.Process] = field(default_factory=list)

    @property
    def temp(self) -> Path:
        return self.root / "tmp"

    @property
    def codex(self) -> Path:
        return self.root / "codex"

    @property
    def locks(self) -> Path:
        return self.temp / f"aztec-agents-wake-{os.getuid()}"

    def calls(self) -> list[list[str]]:
        calls = self.codex / "calls"
        return [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []

    async def spawn(
        self,
        url: str,
        tickets: Iterable[str],
        *,
        session: str = SESSION,
        codex: bool = False,
        args: Iterable[str] = (),
        stdin: bytes | None = None,
        keep_stdin: bool = False,
        **changes: float | str,
    ) -> Run:
        command = [PYTHON, "-I", str(self.root / "shim.py"), str(WAITER), json.dumps({**FAST, **changes})]
        command += ["--url", url, "--session", session, *(["--codex-thread", session] if codex else []), *args]
        env = {"PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "TMPDIR": str(self.temp)}
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env={**env, "FAKE_CODEX": str(self.codex)},
            start_new_session=True,
        )
        self.processes.append(process)
        assert process.stdin is not None
        process.stdin.write(stdin if stdin is not None else "".join(f"{t}\n" for t in tickets).encode())
        await process.stdin.drain()
        if not keep_stdin:
            process.stdin.close()
        return Run(process)

    def lock_file(self, url: str, ts: str, label: str = "alice", session: str = SESSION) -> Path:
        key = "\0".join((url, session, label, ts))
        return self.locks / (hashlib.sha256(key.encode()).hexdigest() + ".lock")

    def held(self, url: str, ts: str) -> bool:
        """Whether a waiter holds that card's lock: taking it ourselves fails."""
        path = self.lock_file(url, ts)
        if not path.exists():
            return False
        with self.holding(url, ts, wait=False) as taken:
            return not taken

    def released(self, url: str, ts: str) -> bool:
        """Whether a waiter took that card's lock, which alone creates its file, and has let it go."""
        return self.lock_file(url, ts).exists() and not self.held(url, ts)

    @contextlib.contextmanager
    def holding(self, url: str, ts: str, wait: bool = True) -> Iterator[bool]:
        fd = os.open(self.lock_file(url, ts), os.O_RDWR)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            yield True
        finally:
            os.close(fd)


@pytest.fixture
async def machine(anyio_backend: str, tmp_path: Path) -> AsyncIterator[Machine]:
    machine = Machine(tmp_path)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "codex").write_text(CODEX.format(python=sys.executable))
    (tmp_path / "bin" / "codex").chmod(0o755)
    machine.codex.mkdir()
    (machine.codex / "status").write_text("0")
    (machine.codex / "release").touch()
    machine.temp.mkdir(mode=0o700)
    (tmp_path / "shim.py").write_text(SHIM)
    try:
        yield machine
    finally:
        for process in machine.processes:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()


@dataclass
class Live:
    server: Server
    hub: Hub | None
    url: str


@asynccontextmanager
async def live(
    fake: FakeSlack,
    config: Config,
    wake: bool = True,
    listener: socket.socket | None = None,
    issue_keys: bool = True,
    **numbers: float,
) -> AsyncIterator[Live]:
    """The real app on a loopback port of its own, presenting that port's Host as the public one, as Caddy does.
    Given a listener, it serves a duplicate, so the port stays bound after it stops, for a server that follows."""
    config = dataclasses.replace(config, wake=wake, public_origin=serve.ORIGIN)
    keys = {label: issue(config.keys_dir, label) for label in ("alice", "bob")} if issue_keys else {}
    write_owners(config.owners_dir, OWNERS)
    async with httpx.AsyncClient(transport=fake.transport) as upstream:
        identity = await identify(TOKEN, upstream)
        slack = Slack(TOKEN, CHANNEL, upstream, named=identity.named, icons=config.owners_dir / ICON_MAP)
        hub = Hub(config, identity, slack, numbers={**WAKE, **QUICK, **numbers}) if wake else None
        app = create_app(config, identity, slack, clock=fake.now, hub=hub)
        with listener.dup() if listener is not None else socket.create_server(("127.0.0.1", 0)) as sock:
            port = sock.getsockname()[1]
            shimmed = serve.loopback_host_shim(app, port)
            server = Uvicorn(uvicorn.Config(shimmed, log_level="warning", timeout_graceful_shutdown=1), hub, slack)
            serving = asyncio.ensure_future(server.serve(sockets=[sock]))
            try:
                await until(lambda: server.started)
                async with httpx.AsyncClient(base_url=serve.ORIGIN, transport=httpx.ASGITransport(app=app)) as http:
                    yield Live(Server(http, config.keys_dir, keys, hub), hub, f"http://127.0.0.1:{port}/mcp?wake")
            finally:
                server.should_exit = True
                await asyncio.wait_for(serving, 5)


def waits(running: Live) -> int:
    assert running.hub is not None
    return len(running.hub.waits)


async def watch(running: Live) -> list[str]:
    """The tickets list_work gives alice now."""
    heads = (await running.server.call("alice", "list_work"))["heads"]
    return [item["watch"] for item in heads if "watch" in item]


def person(fake: FakeSlack, thread: str) -> None:
    fake.add("a person's reply", user="UBOB1", thread_ts=thread)


def close(fake: FakeSlack, ts: str) -> None:
    fake.messages[ts]["metadata"]["event_payload"]["status"] = "cancelled"


def forged(ts: str, label: str = "alice", expiry: int = 4_102_444_800) -> str:
    """Shaped like a ticket, which is all the waiter can check; no server takes it."""
    return f"w1:{label}:{ts}:{ts}:{expiry}:{'A' * 22}"


TICKET = forged("1796746001.000001")


async def snippet(code: str, isolated: bool = True, env: dict[str, str] | None = None) -> Any:
    """What `code` prints as JSON, run on the waiter's interpreter with `json` imported and the waiter as `w`."""
    prelude = "import json, sys; sys.path.insert(0, sys.argv[1]); import wait_news as w\n"
    flags = ["-I"] if isolated else ["-s"]
    process = await asyncio.create_subprocess_exec(
        PYTHON, *flags, "-c", prelude + code, str(WAITER), stdout=subprocess.PIPE, env=env
    )
    out, _ = await asyncio.wait_for(process.communicate(), 30)
    assert process.returncode == 0
    return json.loads(out)


async def outcomes(runs: dict[str, Run]) -> dict[str, tuple[int | None, list[str]]]:
    return dict(zip(runs, await asyncio.gather(*(run.done() for run in runs.values())), strict=True))


Reply = bytes | Callable[[asyncio.StreamWriter], Awaitable[None]]


def response(status: int, body: bytes = b"", reason: str = "OK", **headers: str) -> bytes:
    lines = [f"HTTP/1.1 {status} {reason}", f"Content-Length: {len(body)}", "Connection: close"]
    lines += [f"{name.replace('_', '-')}: {value}" for name, value in headers.items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


def answer(news: list[str], gone: tuple[str, ...] = ()) -> bytes:
    return response(200, json.dumps({"news": news, "gone": list(gone)}).encode())


async def hang(writer: asyncio.StreamWriter) -> None:
    await asyncio.sleep(3600)


async def dribble(writer: asyncio.StreamWriter) -> None:
    writer.write(b"HTTP/1.1 200 OK\r\n")
    while True:
        writer.write(b"X")
        await writer.drain()
        await asyncio.sleep(0.05)


async def hang_up(writer: asyncio.StreamWriter) -> None:
    return None


def holding(head: bytes) -> Callable[[asyncio.StreamWriter], Awaitable[None]]:
    """Sends a status and headers, then never the body they announce."""

    async def reply(writer: asyncio.StreamWriter) -> None:
        writer.write(head)
        await writer.drain()
        await asyncio.sleep(3600)

    return reply


@asynccontextmanager
async def scripted(*replies: Reply, host: str = "127.0.0.1") -> AsyncIterator[tuple[str, list[tuple[float, bytes]]]]:
    """A server that answers each request with the next reply, the last one repeating; its URL and what it got."""
    script = list(replies)
    got: list[tuple[float, bytes]] = []
    tasks: set[asyncio.Task[Any]] = set()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        tasks.add(task)
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            length = re.search(rb"(?i)\r\ncontent-length: *([0-9]+)", head)
            body = await reader.readexactly(int(length.group(1))) if length else b""
            got.append((time.monotonic(), body))
            reply = script.pop(0) if len(script) > 1 else script[0]
            if isinstance(reply, bytes):
                writer.write(reply)
                await writer.drain()
            else:
                await reply(writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, host, 0)
    netloc = f"[{host}]" if ":" in host else host
    try:
        yield f"http://{netloc}:{server.sockets[0].getsockname()[1]}/mcp?wake", got
    finally:
        server.close()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


# Against the real app.


async def test_news_after_an_empty_hold_ends_it_with_only_the_news_lines_and_its_log_holds_times_and_codes(
    machine: Machine, fake: FakeSlack, config: Config
) -> None:
    mine = head(fake, "alice")
    head(fake, "alice")
    log = machine.root / "wake.log"
    async with live(fake, config) as running:
        run = await machine.spawn(running.url, await watch(running), args=["--delay", "0", "--log", str(log)])
        await until(lambda: log.exists() and "answer 0 0" in log.read_text())
        await until(lambda: waits(running) == 1)
        person(fake, mine)
        assert await run.done() == (0, [f"news {mine}", "exit 0 news"])
    assert machine.calls() == []
    lines = log.read_text().splitlines()
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert all(LOG_LINE.fullmatch(line) for line in lines) and mine.split(".")[0] not in log.read_text()
    events = [line.split(" ", 1)[1] for line in lines]
    assert events[:3] == ["start 2 2", "status 200", "answer 0 0"]
    assert events[-3:] == ["status 200", "answer 1 0", "exit 0"]


async def test_with_a_codex_thread_it_lets_go_of_its_cards_then_queues_once(
    machine: Machine, fake: FakeSlack, config: Config
) -> None:
    mine = head(fake, "alice")
    (machine.codex / "release").unlink()
    async with live(fake, config) as running:
        first = await machine.spawn(running.url, await watch(running), codex=True)
        await until(lambda: waits(running) == 1)
        person(fake, mine)
        await until((machine.codex / "started").exists)
        # A replacement of the same session, armed while the queue call runs, takes the card and waits.
        replacement = await machine.spawn(running.url, await watch(running), codex=True)
        await until(lambda: waits(running) == 1)
        assert first.running and machine.held(running.url, mine)
        (machine.codex / "release").touch()
        assert await first.done() == (0, [f"news {mine}", "exit 0 news"])
        assert replacement.running and machine.calls() == [QUEUE]


async def test_a_delayed_waiter_holds_its_card_asks_nothing_then_finds_what_landed_meanwhile(
    machine: Machine, fake: FakeSlack, config: Config
) -> None:
    mine = head(fake, "alice")
    log = machine.root / "wake.log"
    async with live(fake, config) as running:
        tickets = await watch(running)
        gate = machine.root / "gate"
        run = await machine.spawn(
            running.url, tickets, args=["--delay", "2", "--log", str(log)], delay=2, gate=str(gate)
        )
        await until(lambda: log.exists() and "delay 2" in log.read_text())
        second = await machine.spawn(running.url, tickets)
        assert await second.done() == (3, [f"watched {mine}", "exit 3 watched"])
        assert run.running and waits(running) == 0
        person(fake, mine)
        gate.touch()
        assert await run.done() == (0, [f"news {mine}", "exit 0 news"])
    events = [line.split(" ", 1)[1] for line in log.read_text().splitlines()]
    assert events == ["start 1 1", "delay 2", "status 200", "answer 1 0", "exit 0"]


async def test_a_gone_card_is_dropped_and_let_go_and_every_card_gone_ends_it_without_a_queue(
    machine: Machine, fake: FakeSlack, config: Config
) -> None:
    first, second = head(fake, "alice"), head(fake, "alice")
    async with live(fake, config) as running:
        run = await machine.spawn(running.url, await watch(running), codex=True)
        await until(lambda: waits(running) == 1)
        close(fake, first)
        await until(lambda: machine.released(running.url, first))
        assert run.running and machine.held(running.url, second)
        close(fake, second)
        assert await run.done() == (2, [f"gone {first}", f"gone {second}", "exit 2 gone"])
    assert machine.calls() == []


async def test_a_second_waiter_of_the_session_exits_3_while_another_sessions_waits_too(
    machine: Machine, fake: FakeSlack, config: Config
) -> None:
    mine = head(fake, "alice")
    async with live(fake, config) as running:
        tickets = await watch(running)
        await machine.spawn(running.url, tickets, codex=True)
        await until(lambda: waits(running) == 1)
        second = await machine.spawn(running.url, tickets, codex=True)
        assert await second.done() == (3, [f"watched {mine}", "exit 3 watched"])
        await machine.spawn(running.url, tickets, session=OTHER_SESSION)
        await until(lambda: waits(running) == 2)
    assert machine.calls() == []


@pytest.mark.parametrize("cause", ["rotated key", "wake off"])
async def test_a_refused_waiter_lets_go_before_its_spread_then_exits_4_and_queues(
    machine: Machine, fake: FakeSlack, config: Config, cause: str
) -> None:
    mine = head(fake, "alice")
    async with live(fake, config, wake=cause != "wake off") as running:
        tickets = await watch(running) if running.hub is not None else [forged(mine)]
        # A rotation after the first hold ends is a 403 after a 200: either spread leaves the same window.
        run = await machine.spawn(
            running.url, tickets, codex=True, REFUSED_SPREAD_SECONDS=0.5, RESTART_SPREAD_SECONDS=0.5, fraction=1.0
        )
        if running.hub is not None:
            await until(lambda: waits(running) == 1)
            (running.server.keys_dir / "alice").write_text("0" * 64 + "\n")
        await until(lambda: machine.released(running.url, mine))
        assert run.running
        assert await run.done() == (4, ["exit 4 refused"])
    assert machine.calls() == [QUEUE]


async def test_a_stop_then_a_server_with_a_new_ticket_key_on_the_port_ends_it_refused(
    machine: Machine, fake: FakeSlack, config: Config
) -> None:
    head(fake, "alice")
    log = machine.root / "wake.log"
    with socket.create_server(("127.0.0.1", 0)) as listener:
        # A hold longer than the stop takes, so only the stop can end it.
        async with live(fake, config, listener=listener, hold_seconds=10) as running:
            args = ["--log", str(log)]
            run = await machine.spawn(running.url, await watch(running), codex=True, args=args, fraction=1.0)
            await until(lambda: waits(running) == 1)
        async with live(fake, config, listener=listener, issue_keys=False):
            assert await run.done() == (4, ["exit 4 refused"])
    assert machine.calls() == [QUEUE]
    events = [line.split(" ", 1)[1] for line in log.read_text().splitlines()]
    assert events[:2] == ["start 1 1", "status 503"] and events[-3:] == ["status 403", "queue ok", "exit 4"]
    assert set(events[2:-3]) <= {"status 503"}


async def test_a_refused_waiter_whose_session_took_every_card_meanwhile_exits_3_without_a_queue(
    machine: Machine, fake: FakeSlack, config: Config
) -> None:
    mine = head(fake, "alice")
    async with live(fake, config, wake=False) as running:
        run = await machine.spawn(running.url, [forged(mine)], codex=True, REFUSED_SPREAD_SECONDS=0.5, fraction=1.0)
        await until(lambda: machine.released(running.url, mine))
        assert run.running
        with machine.holding(running.url, mine):
            assert await run.done() == (3, ["exit 3 watched"])
    assert machine.calls() == []


async def test_it_ends_for_renewal_before_its_earliest_ticket_expires(
    machine: Machine, fake: FakeSlack, config: Config
) -> None:
    head(fake, "alice")
    (machine.codex / "status").write_text("1")
    async with live(fake, config, ticket_seconds=3, hold_seconds=10) as running:
        tickets = await watch(running)
        run = await machine.spawn(running.url, tickets, codex=True, RENEW_MARGIN_SECONDS=1.0, RENEW_SPREAD_SECONDS=1.0)
        # The hold outlasts the renewal: the request in flight is cut short.
        assert await run.done() == (6, ["queue-failed", "exit 6 renew"])
        ended = time.time()
    expiry = int(tickets[0].split(":")[4])
    assert expiry - 2.1 <= ended <= expiry - 0.5
    assert machine.calls() == [QUEUE]


# Against a scripted server.


async def test_rate_limits_restarts_and_failures_are_retried_after_their_delay_and_jitter(machine: Machine) -> None:
    ts = "1796746001.000001"
    replies: list[Reply] = [
        response(429, retry_after="99999"),
        response(503, retry_after="0"),
        response(503, retry_after="99999"),
        response(503),
        response(429),
        response(503, retry_after="0.1"),
        response(502),
        hang_up,
        answer([ts]),
    ]
    async with scripted(*replies) as (url, got):
        tickets = [forged(f"17967460{n:02}.000001") for n in range(1, 18)]
        # Zero, the cap and the stopping delay each land clear of the previous one's window; no outage ends the run.
        run = await machine.spawn(
            url,
            tickets,
            RETRY_AFTER_MAX_SECONDS=0.7,
            STOPPING_SECONDS=1.4,
            JITTER_SECONDS=0.2,
            OUTAGE_SECONDS=30.0,
            fraction=1.0,
        )
        assert await run.done(20) == (0, [f"news {ts}", "exit 0 news"])
    gaps = [later - earlier for (earlier, _), (later, _) in itertools.pairwise(got)]
    # Retry-After, capped, plus jitter, on a 429 and on a 503; without a valid one, the cap after a 429 and the stopping
    # delay after a 503; then a backoff that grows.
    expected = [0.7 + 0.2, 0 + 0.2, 0.7 + 0.2, 1.4 + 0.2, 0.7 + 0.2, 1.4 + 0.2, 0.05, 0.1]
    assert all(want <= gap < want + 0.5 for gap, want in zip(gaps, expected, strict=True)), gaps
    # At most sixteen tickets go out; the rest stay on the agent's slow timer.
    assert {len(json.loads(body)["tickets"]) for _, body in got} == {16}


# A restart answers 503 while the server stops, then 403; a 429 alone does not earn the short spread.
@pytest.mark.parametrize(
    ("before", "status", "spread"),
    [((200,), 403, 0.3), ((200, 503), 403, 0.3), ((), 403, 1.5), ((429,), 403, 1.5), ((200,), 401, 1.5)],
)
async def test_a_403_after_an_answer_waits_out_the_restart_spread_and_every_other_refusal_the_longer_one(
    machine: Machine, before: tuple[int, ...], status: int, spread: float
) -> None:
    log = machine.root / "wake.log"
    replies = [answer([]) if code == 200 else response(code) for code in before]
    async with scripted(*replies, response(status)) as (url, _):
        args = ["--log", str(log)]
        run = await machine.spawn(
            url, [TICKET], args=args, RESTART_SPREAD_SECONDS=0.3, REFUSED_SPREAD_SECONDS=1.5, fraction=1.0
        )
        assert await run.done() == (4, ["exit 4 refused"])
    at = {
        event: datetime.fromisoformat(when)
        for when, event in (line.split(" ", 1) for line in log.read_text().splitlines())
    }
    waited = (at["exit 4"] - at[f"status {status}"]).total_seconds()
    assert spread <= waited < spread + 1.0, waited


SILENT: dict[str, Reply] = {
    "hangs up": hang_up,
    "never answers": hang,
    "dribbles": dribble,
    "cuts its answer short": answer([])[:-3],
    "only says it is stopping": response(503, retry_after="0"),
    "a gateway in front of it fails": response(504),
    "a proxy that times every request out": response(408),
}


async def test_with_a_delay_its_first_request_comes_that_long_after_it_starts(machine: Machine) -> None:
    async with scripted(answer(["1796746001.000001"])) as (url, got):
        # An outage clock started before the delay would end it first.
        run = await machine.spawn(url, [TICKET], args=["--delay", "1"], delay=1, OUTAGE_SECONDS=0.5)
        assert await run.done() == (0, ["news 1796746001.000001", "exit 0 news"])
    assert len(got) == 1


async def test_a_renewal_due_during_the_delay_ends_it_then_with_no_request(machine: Machine) -> None:
    expiry = int(time.time()) + 6
    async with scripted(answer([])) as (url, got):
        run = await machine.spawn(
            url,
            [forged("1796746001.000001", expiry=expiry)],
            args=["--delay", "60"],
            RENEW_MARGIN_SECONDS=4.0,
            fraction=0,
        )
        assert await run.done() == (6, ["exit 6 renew"])
        ended = time.time()
    # Renewal is due at expiry - 4, one to two seconds in: not at once, and not after the delay.
    assert got == [] and expiry - 4.0 <= ended < expiry


async def test_a_signal_during_the_delay_ends_it_as_during_a_wait(machine: Machine) -> None:
    heads = {signal.SIGINT: "1796746001.000001", signal.SIGTERM: "1796746002.000001"}
    logs = {sig: machine.root / f"{sig.name}.log" for sig in heads}
    async with scripted(hang) as (url, got):
        # Far past until()'s limit, so every signal comes before the first request.
        runs = {
            sig: await machine.spawn(url, [forged(ts)], args=["--delay", "60", "--log", str(logs[sig])])
            for sig, ts in heads.items()
        }
        await until(lambda: all(log.exists() and "delay 60" in log.read_text() for log in logs.values()))
        for sig, run in runs.items():
            run.process.send_signal(sig)
        assert await runs[signal.SIGINT].done() == (1, ["error interrupted", "exit 1 error"])
        assert await runs[signal.SIGTERM].done() == (-signal.SIGTERM, [])
        assert got == [] and all(machine.released(url, ts) for ts in heads.values())


async def test_a_server_holding_its_caps_past_the_outage_limit_is_up(machine: Machine) -> None:
    ts = "1796746001.000001"
    async with scripted(*[response(429, retry_after="0")] * 12, answer([ts])) as (url, got):
        run = await machine.spawn(url, [TICKET], OUTAGE_SECONDS=0.3)
        assert await run.done() == (0, [f"news {ts}", "exit 0 news"])
    assert got[-1][0] - got[0][0] > 0.3


async def test_no_useful_answer_for_its_outage_limit_ends_it_with_a_queue(machine: Machine) -> None:
    async with contextlib.AsyncExitStack() as stack:
        started = time.monotonic()
        servers = {why: await stack.enter_async_context(scripted(reply)) for why, reply in SILENT.items()}
        runs = {
            why: await machine.spawn(url, [TICKET], codex=True, OUTAGE_SECONDS=1.0, REQUEST_SECONDS=0.3)
            for why, (url, _) in servers.items()
        }
        assert await outcomes(runs) == dict.fromkeys(SILENT, (5, ["exit 5 outage"]))
        assert time.monotonic() - started < 2.5 and all(len(got) >= 2 for _, got in servers.values())
    assert machine.calls() == [QUEUE] * len(SILENT)


async def test_a_refusal_is_acted_on_without_waiting_for_the_body_it_announces(machine: Machine) -> None:
    async with scripted(holding(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 100\r\n\r\n")) as (url, got):
        run = await machine.spawn(url, [TICKET], codex=True, REQUEST_SECONDS=5.0)
        assert await asyncio.wait_for(run.done(), 2) == (4, ["exit 4 refused"])
    assert len(got) == 1 and machine.calls() == [QUEUE]


def untrusted(elsewhere: str) -> dict[str, tuple[Reply, str]]:
    ts = "1796746001.000001"
    redirect = f"HTTP/1.1 307 Temporary Redirect\r\nLocation: {elsewhere}\r\nContent-Length: 9\r\n\r\n".encode()
    chunked = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n-1\r\n" + b"x" * 65536
    signed = answer([ts]).replace(b"Content-Length: ", b"Content-Length: +")
    return {
        "a redirect": (response(302, location=elsewhere), "redirect"),
        "a hostile redirect": (response(301, reason=HOSTILE, location="https://evil.example/"), "redirect"),
        "a redirect that holds its body": (holding(redirect), "redirect"),
        "news of a head it did not send": (answer(["1796746999.000001"]), "answer"),
        "a head twice": (answer([], (ts, ts)), "answer"),
        "news and gone at once": (answer([ts], (ts,)), "answer"),
        "another key": (response(200, b'{"news": [], "gone": [], "text": "x"}'), "answer"),
        "a key twice": (response(200, f'{{"news": [], "news": ["{ts}"], "gone": []}}'.encode()), "answer"),
        "text": (response(200, HOSTILE.encode()), "answer"),
        "deep nesting": (response(200, b"[" * 4000), "answer"),
        "too long": (response(200, json.dumps({"news": [], "gone": [" " * 4096]}).encode()), "answer"),
        "chunked, with a negative size": (chunked, "answer"),
        "two lengths": (b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{}", "answer"),
        "no length": (b'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{"news": [], "gone": []}', "answer"),
        "a signed length": (signed, "answer"),
        "another status": (response(418, HOSTILE.encode(), reason=HOSTILE), "status"),
    }


async def test_an_answer_it_will_not_trust_ends_it_with_fixed_words(machine: Machine) -> None:
    async with contextlib.AsyncExitStack() as stack:
        elsewhere, followed = await stack.enter_async_context(scripted(answer([])))
        cases = untrusted(elsewhere)
        servers = {why: await stack.enter_async_context(scripted(reply)) for why, (reply, _) in cases.items()}
        logs = {why: machine.root / f"{n}.log" for n, why in enumerate(cases)}
        runs = {
            why: await machine.spawn(url, [TICKET], codex=True, args=["--log", str(logs[why])])
            for why, (url, _) in servers.items()
        }
        assert await outcomes(runs) == {why: (1, [f"error {word}", "exit 1 error"]) for why, (_, word) in cases.items()}
        assert {why: len(got) for why, (_, got) in servers.items()} == dict.fromkeys(cases, 1) and followed == []
    assert machine.calls() == []
    lines = [line for log in logs.values() for line in log.read_text().splitlines()]
    assert all(LOG_LINE.fullmatch(line) for line in lines)
    events = "".join(line.split(" ", 1)[1] for line in lines)
    assert "status 4xx" in logs["another status"].read_text() and "418" not in events


async def test_an_ipv6_url_keeps_its_host_whole_and_its_default_port(machine: Machine) -> None:
    urls = {
        "https://[::1]/mcp?wake": [True, "::1", 443],
        "http://[::1]/mcp?wake": [False, "::1", 80],
        "https://[2001:db8::abcd]/mcp?wake": [True, "2001:db8::abcd", 443],
        "https://mcp.invalid/mcp?wake": [True, "mcp.invalid", 443],
        "https://mcp.invalid:0/mcp?wake": "url",
        "http://127.0.0.1:0/mcp?wake": "url",
    }
    code = (
        "def parsed(url):\n"
        "    try:\n"
        "        return list(w.target(url))\n"
        "    except w.Failure as failure:\n"
        "        return failure.word\n"
        f"print(json.dumps({{url: parsed(url) for url in {sorted(urls)!r}}}))"
    )
    assert await snippet(code) == urls
    try:
        server = scripted(answer(["1796746001.000001"]), host="::1")
        url, _ = await server.__aenter__()
    except OSError:
        pytest.skip("no IPv6 loopback here")
    try:
        run = await machine.spawn(url, [TICKET])
        assert await run.done() == (0, ["news 1796746001.000001", "exit 0 news"])
    finally:
        await server.__aexit__(None, None, None)


# Before any request.


async def test_a_url_it_must_not_post_to_ends_it_at_once(machine: Machine) -> None:
    urls = [
        "http://mcp.invalid/mcp?wake",
        "http://10.0.0.1/mcp?wake",
        "https://mcp.invalid/other?wake",
        "https://mcp.invalid/mcp?wake=1",
        "https://mcp.invalid/mcp",
        "https://user:secret@mcp.invalid/mcp?wake",
        "https://mcp.invalid/mcp?wake#x",
        "https://mcp.invalid:99999/mcp?wake",
        "ftp://mcp.invalid/mcp?wake",
        HOSTILE,
        *NOT_ONE_LINE,
    ]
    runs = {url: await machine.spawn(url, [TICKET]) for url in urls}
    assert await outcomes(runs) == dict.fromkeys(urls, (1, ["error url", "exit 1 error"]))


async def test_bad_tickets_or_arguments_end_it_with_fixed_words(machine: Machine) -> None:
    tickets = [
        b"",
        TICKET[:-1].encode(),
        f"{TICKET}\n{forged('1796746002.000001', 'bob')}".encode(),
        f"{TICKET}\n{TICKET[:-1]}B".encode(),
        TICKET.replace("17967", "\u0661\u0667967").encode(),
        HOSTILE.encode(),
        *(TICKET.replace("alice", f"al{bad}ice").encode() for bad in NOT_ONE_LINE),
    ]
    arguments = [
        ["--session", HOSTILE],
        *(["--session", bad] for bad in NOT_ONE_LINE),
        ["--codex-thread", "not-a-uuid"],
        ["--codex-thread", OTHER_SESSION],
        ["--max-hours", "4"],
        ["--delay"],
        # Every occurrence counts, and none leaves a file behind.
        ["--log", str(machine.root / "never.log"), "--delay", "301", "--delay", "0"],
        *(["--delay", bad] for bad in ("301", "-1", "1.5", "+5", "0x10", " 5", "5\n", "", "\u0663", "9" * 5000)),
        ["--url"],
    ]
    async with scripted(hang) as (url, got):
        runs = {repr(stdin): await machine.spawn(url, [], stdin=stdin) for stdin in tickets}
        runs |= {repr(args): await machine.spawn(url, [TICKET], args=args) for args in arguments}
        runs["stdin left open"] = await machine.spawn(url, [TICKET], keep_stdin=True, STDIN_SECONDS=0.3)
        expected = {repr(stdin): (1, ["error tickets", "exit 1 error"]) for stdin in tickets}
        expected["stdin left open"] = (1, ["error tickets", "exit 1 error"])
        expected |= {repr(args): (1, ["error arguments", "exit 1 error"]) for args in arguments}
        assert await outcomes(runs) == expected
        assert got == []
    assert not (machine.root / "never.log").exists() and not machine.locks.exists()


@pytest.mark.parametrize(
    "unsafe", ["a link", "open to others", "a link to the log", "a pipe for the log", "a log others can read"]
)
async def test_an_unsafe_lock_directory_or_log_ends_it(machine: Machine, unsafe: str) -> None:
    log = machine.root / "wake.log"
    if unsafe == "a link":
        (machine.root / "elsewhere").mkdir(mode=0o700)
        machine.locks.symlink_to(machine.root / "elsewhere")
    elif unsafe == "open to others":
        machine.locks.mkdir()
        machine.locks.chmod(0o755)
    elif unsafe == "a link to the log":
        log.symlink_to(machine.root / "elsewhere.log")
    elif unsafe == "a pipe for the log":
        os.mkfifo(log)
    else:
        log.write_text("")
        log.chmod(0o644)
    async with scripted(hang) as (url, got):
        run = await machine.spawn(url, [TICKET], args=["--log", str(log)])
        word = "locks" if unsafe in ("a link", "open to others") else "log"
        assert await run.done() == (1, [f"error {word}", "exit 1 error"])
        assert got == []


async def test_its_numbers_and_a_cohorts_renewals_between_660_and_60_s_before_the_earliest_expiry(
    tmp_path: Path,
) -> None:
    code = (
        "import time; now = int(time.time())\n"
        "print(json.dumps({'now': now, 'cohort': [w.renew_at([now + 3700, now + 3600]) for _ in range(500)], "
        f"'forged': w.renew_at([now + 10**9]), 'numbers': {{name: getattr(w, name) for name in {sorted(PINNED)!r}}}}}))"
    )
    result = await snippet(code)
    assert result["numbers"] == PINNED
    expiry, cohort = result["now"] + 3600, result["cohort"]
    assert all(expiry - 660 <= at <= expiry - 60 for at in cohort)
    assert max(cohort) - min(cohort) > 400 and len(set(cohort)) == len(cohort)
    # An expiry later than the server ever mints ends it no later than a real ticket would.
    assert result["forged"] <= result["now"] + 1 + PINNED["TICKET_SECONDS"] - 60
    assert PINNED["TICKETS_MAX"] == WAKE["tickets_max"] and PINNED["TICKET_SECONDS"] == WAKE["ticket_seconds"]
    assert PINNED["REQUEST_SECONDS"] > WAKE["hold_seconds"]
    assert PINNED["REFUSED_SPREAD_SECONDS"] == PINNED["RENEW_SPREAD_SECONDS"] == WAKE["renewal_spread_seconds"]
    assert PINNED["STOPPING_SECONDS"] == WAKE["stopping_retry_seconds"]
    base = ["--url", "https://mcp.invalid/mcp?wake", "--session", "s"]
    delays = [[], ["--delay", "0"], ["--delay", "000"], ["--delay", "300"], ["--delay", "0300"]]
    code = f"print(json.dumps([w.Waiter({base!r} + a).delay for a in {delays!r}]))"
    assert await snippet(code) == [0, 0, 0, 300, 300]
    # Its TLS context never writes session secrets where SSLKEYLOGFILE points.
    env = {"SSLKEYLOGFILE": str(tmp_path / "secrets.log"), "PATH": os.environ["PATH"]}
    waiter = "w.Waiter(['--url', 'https://mcp.invalid/mcp?wake', '--session', 's'])"
    code = f"print(json.dumps({waiter}.context.keylog_filename))"
    assert await snippet(code, isolated=False, env=env) is None


# The retry delays as the waiter computes them, exactly, on its interpreter: the timed runs above see them only within
# their windows, with every draw at its maximum.

# Runs wait() through `steps`, each an answer (status, Retry-After, body) or a Transport to raise, with every draw a
# quarter into its range, and prints what it slept once the steps run out; nothing else in that path sleeps.
DRIVE = """
w.REQUEST_GAP_SECONDS = 0
w.uniform = lambda low, high: low + (high - low) * 0.25
waiter = w.Waiter(['--url', 'https://mcp.invalid/mcp?wake', '--session', 's'])
waiter.end, slept = float('inf'), []
w.time.sleep = slept.append
def post(budget):
    step = next(steps)
    if isinstance(step, Exception):
        raise step
    return step
waiter.post = post
try:
    waiter.wait()
except StopIteration:
    print(json.dumps(slept))
"""


async def test_a_retry_after_counts_as_sent_up_to_its_cap_and_anything_but_ascii_digits_as_missing() -> None:
    # Rules out the cap for every positive value, and a digit that is not ASCII reaching float().
    values = [None, "1", "60", "99999", "0.1", "\u00b2"]
    code = f"print(json.dumps([w.seconds(value, 60.0, 5.0) for value in {values!a}]))"
    assert await snippet(code) == [5.0, 1.0, 60.0, 60.0, 5.0, 5.0]


async def test_failures_and_transport_errors_wait_a_draw_above_the_floor_of_a_backoff_that_doubles_to_its_cap() -> None:
    # Rules out, in either branch, a wait that does not grow, a draw at its maximum, doubled or without its floor, and a
    # transport error left uncounted.
    code = (
        "steps = iter([(502, None, b''), w.Transport('connection'), (408, None, b''), (504, None, b''),\n"
        "              w.Transport('timeout'), (500, None, b''), (500, None, b'')])\n" + DRIVE
    )
    assert await snippet(code) == [2 + (backoff - 2) * 0.25 for backoff in (2, 4, 8, 16, 32, 60, 60)]


async def test_a_rate_limit_or_a_stop_waits_its_retry_after_plus_a_drawn_jitter() -> None:
    # A jitter apart from the stopping delay rules out one always at its maximum, twice the draw, or of the wrong range.
    code = f"w.JITTER_SECONDS = 3.0\nsteps = iter([(429, '1', b''), (503, '2', b'')])\n{DRIVE}"
    assert await snippet(code) == [1 + 0.75, 2 + 0.75]
