#!/usr/bin/env python3
"""Wait for news on the cards an agent voices, then end, so the agent's harness wakes it.

    python3 wait_news.py --url <wake url> --session <id> [--codex-thread <uuid>] [--delay <s>] [--log <file>] < tickets

Reads watch tickets on stdin, one a line, at most 16 (the rest stay on the agent's slow timer), and holds them at the
server's wake URL until a card has news, every card is gone, or the waiter must end. Standard library only, Python
3.9 or later, Linux or macOS. It never reads a key or a config file, follows no redirect, and prints only fixed words
and the head ts values its tickets carry. With --delay (0 to 300 seconds) it takes its cards, then waits that long
before its first request, or ends for renewal if that is due first, so news that lands meanwhile can be found
together, in one wake.

Exit codes:
  0  news: a `news <ts>` line for each card with news
  1  error: bad arguments, tickets, lock directory or log, or an answer it will not trust
  2  every card is gone
  3  another waiter of this session already watches every card
  4  refused: a ticket the server no longer takes, or wake turned off; after a random wait of up to 10 minutes, or
     of up to 3 minutes for a 403 after the server had answered this waiter, as a restart's new ticket key gives: after
     a restart a session that was being answered arms again within about three minutes, and others within ten
  5  outage: no answer for 10 minutes
  6  renew: the earliest ticket expires within 1 to 11 minutes
With --codex-thread (the session's own Codex thread id) it lets go of its cards and runs `codex queue` before 0, 4, 5
and 6, so a Codex agent hears of the end.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import random
import re
import signal
import ssl
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any, NoReturn
from urllib.parse import urlsplit

TICKETS_MAX = 16
STDIN_MAX_BYTES = 65536
# A harness that leaves stdin open would otherwise hold the waiter before it ever waits.
STDIN_SECONDS = 10.0
ANSWER_MAX_BYTES = 4096
# A whole request, connect to last byte, ends this long after it starts, whatever the server sends: above its hold.
REQUEST_SECONDS = 35.0
REQUEST_GAP_SECONDS = 1.0
REFUSED_SPREAD_SECONDS = 600.0
# A 403 after a 200 is most likely a restart. Its re-mints come at sessions x history pages over this spread, beside the
# server's own 12 history reads a minute, against Slack's budget of about 50 a minute.
RESTART_SPREAD_SECONDS = 180.0
RENEW_MARGIN_SECONDS = 60.0
RENEW_SPREAD_SECONDS = 600.0
# The server's ticket lifetime: renewal comes no later than this after start, whatever expiry a ticket claims.
TICKET_SECONDS = 14400
OUTAGE_SECONDS = 600.0
BACKOFF_MIN_SECONDS = 2.0
BACKOFF_MAX_SECONDS = 60.0
RETRY_AFTER_MAX_SECONDS = 60.0
STOPPING_SECONDS = 5.0
JITTER_SECONDS = 5.0
QUEUE_SECONDS = 15.0
QUEUE_MESSAGE = (
    "Your news waiter ended: a card you voice may have news, or the waiter stopped. "
    "Call list_work now and follow the wake rule."
)
WORDS = {0: "news", 1: "error", 2: "gone", 3: "watched", 4: "refused", 5: "outage", 6: "renew"}
QUEUED = frozenset({0, 4, 5, 6})
DELAY_MAX_SECONDS = 300
# Statuses logged as themselves; any other is logged by its class only, so the log holds no number the server chose.
STATUSES = frozenset({200, 401, 403, 408, 429, 503})
LOOPBACK = frozenset({"127.0.0.1", "::1"})
# The shape the server mints: w1:<label>:<head ts>:<cursor ts>:<expiry>:<mac>.
TICKET = re.compile(
    r"w1:([a-z0-9][a-z0-9_-]{0,47}):([0-9]{10,}\.[0-9]{6}):[0-9]{10,}\.[0-9]{6}:([0-9]{1,12}):[A-Za-z0-9_-]{22}"
)
SESSION = re.compile(r"[\x21-\x7e]{1,256}")
DECIMAL = re.compile("[0-9]+")
UUID = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")

uniform = random.SystemRandom().uniform


class Failure(Exception):
    """Ends the waiter with exit 1 and `error <word>`; the word is fixed, never input or answer text."""

    def __init__(self, word: str) -> None:
        super().__init__(word)
        self.word = word


class Transport(Exception):
    def __init__(self, word: str) -> None:
        super().__init__(word)
        self.word = word


class Late(Exception):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise Failure("arguments")


class Card:
    def __init__(self, ticket: str, label: str, head: str, expiry: int) -> None:
        self.ticket, self.label, self.head, self.expiry = ticket, label, head, expiry
        self.lock: int | None = None


def say(*words: object) -> None:
    with contextlib.suppress(OSError):
        os.write(1, (" ".join(map(str, words)) + "\n").encode())


def late(signum: int, frame: Any) -> None:
    raise Late


@contextlib.contextmanager
def deadline(seconds: float) -> Iterator[None]:
    """Raises Late in the block once `seconds` pass, interrupting any read or connect (a socket timeout bounds one read
    only); a name lookup in progress ends when the resolver gives up."""
    # Zero would disarm the timer instead of firing it.
    signal.setitimer(signal.ITIMER_REAL, max(seconds, 0.001))
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)


def renew_at(expiries: list[int]) -> float:
    """When to end for renewal, by the wall clock, spread so a cohort armed together does not renew together."""
    earliest = min(min(expiries), time.time() + TICKET_SECONDS)
    return earliest - RENEW_MARGIN_SECONDS - uniform(0, RENEW_SPREAD_SECONDS)


def read_tickets(data: bytes) -> list[Card]:
    if len(data) > STDIN_MAX_BYTES:
        raise Failure("tickets")
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        raise Failure("tickets") from None
    cards: dict[str, Card] = {}
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        match = TICKET.fullmatch(line)
        if match is None:
            raise Failure("tickets")
        label, head, expiry = match.groups()
        if head in cards:
            if cards[head].ticket != line:
                raise Failure("tickets")
            continue
        cards[head] = Card(line, label, head, int(expiry))
    if not cards or len({card.label for card in cards.values()}) != 1:
        raise Failure("tickets")
    return list(cards.values())[:TICKETS_MAX]


def delay_seconds(value: str) -> int:
    """Decimal digits only, leading zeros allowed; at most 3 significant digits reach int(), which has a digit limit."""
    significant = value.lstrip("0") or "0"
    if not DECIMAL.fullmatch(value) or len(significant) > 3 or int(significant) > DELAY_MAX_SECONDS:
        raise Failure("arguments")
    return int(significant)


def target(url: str) -> tuple[bool, str, int]:
    """Whether the URL is https, its host and port; only `/mcp?wake`, and plain http only on loopback."""
    if not (url.isascii() and url.isprintable()) or " " in url or "#" in url:
        raise Failure("url")
    try:
        parts = urlsplit(url)
        port = parts.port
        host = parts.hostname or ""
        host.encode("idna")
    except ValueError:
        raise Failure("url") from None
    secure = parts.scheme == "https"
    if not host or port == 0 or parts.username is not None or parts.password is not None:
        raise Failure("url")
    if parts.path != "/mcp" or parts.query != "wake" or not (secure or (parts.scheme == "http" and host in LOOPBACK)):
        raise Failure("url")
    # Always explicit: given no port, http.client splits an IPv6 host at its last colon.
    return secure, host, port or (443 if secure else 80)


def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("a key repeats")
    return dict(pairs)


def answer(data: bytes, sent: set[str]) -> tuple[set[str], set[str]]:
    """The heads with news and the heads gone; any other shape, or a head this waiter did not send, is refused."""
    try:
        value = json.loads(data.decode("ascii"), object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise Failure("answer") from None
    if not isinstance(value, dict) or set(value) != {"news", "gone"}:
        raise Failure("answer")
    found: list[set[str]] = []
    for key in ("news", "gone"):
        items = value[key]
        if not isinstance(items, list) or not all(isinstance(item, str) and item in sent for item in items):
            raise Failure("answer")
        if len(set(items)) != len(items):
            raise Failure("answer")
        found.append(set(items))
    news, gone = found
    if news & gone:
        raise Failure("answer")
    return news, gone


def read_answer(response: http.client.HTTPResponse) -> bytes:
    """A 200's body, framed by exactly one decimal Content-Length within the cap: http.client reads a chunked body
    without bound (a negative chunk size reads to the end of the stream) and takes a length int() accepts, as +2."""
    lengths = response.headers.get_all("Content-Length") or []
    length = response.length
    if response.getheader("Transfer-Encoding") is not None or len(lengths) != 1 or length is None:
        raise Failure("answer")
    if not DECIMAL.fullmatch(lengths[0].strip(" \t")) or length > ANSWER_MAX_BYTES:
        raise Failure("answer")
    data = response.read(length)
    if len(data) != length:
        raise Transport("connection")
    return data


def seconds(value: str | None, ceiling: float, missing: float) -> float:
    return min(float(value), ceiling) if value is not None and value.isascii() and value.isdigit() else missing


class Log:
    """Times and codes only: never a ticket, a ts or anything the server sent."""

    def __init__(self, path: str | None) -> None:
        self.fd: int | None = None
        if path is None:
            return
        try:
            # O_NONBLOCK: a FIFO with no reader would block this open before fstat can refuse it.
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        except OSError:
            raise Failure("log") from None
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            os.close(fd)
            raise Failure("log")
        self.fd = fd

    def __call__(self, *codes: object) -> None:
        if self.fd is None:
            return
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        with contextlib.suppress(OSError):
            os.write(self.fd, (" ".join((now, *map(str, codes))) + "\n").encode())


def lock_directory() -> int:
    """Our own 0700 directory in the temp dir, opened without following a link and checked through that descriptor.
    Another uid that takes the name first in a shared temp dir makes every waiter of ours refuse to start."""
    try:
        path = os.path.join(tempfile.gettempdir(), f"aztec-agents-wake-{os.getuid()}")
        with contextlib.suppress(FileExistsError):
            os.mkdir(path, 0o700)
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise Failure("locks") from None
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(fd)
        raise Failure("locks")
    return fd


def lock(directory: int, name: str) -> int | None:
    """The held lock's fd, or None when another waiter holds it. Lock files are never unlinked: that breaks flock."""
    try:
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    except OSError:
        raise Failure("locks") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:
        os.close(fd)
        raise Failure("locks") from None
    return fd


def queue(thread: str) -> bool:
    try:
        done = subprocess.run(
            ["codex", "queue", "--thread", thread, "--message", QUEUE_MESSAGE],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=QUEUE_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


class Waiter:
    def __init__(self, argv: list[str] | None) -> None:
        parser = Parser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
        parser.add_argument("--url", required=True)
        parser.add_argument("--session", required=True)
        parser.add_argument("--codex-thread")
        parser.add_argument("--delay", type=delay_seconds, default=0)
        parser.add_argument("--log")
        args = parser.parse_args(argv)
        if not SESSION.fullmatch(args.session):
            raise Failure("arguments")
        if args.codex_thread is not None and not (
            UUID.fullmatch(args.codex_thread) and args.codex_thread == args.session
        ):
            raise Failure("arguments")
        self.url: str = args.url
        self.session: str = args.session
        self.thread: str | None = args.codex_thread
        self.delay: int = args.delay
        self.secure, self.host, self.port = target(self.url)
        self.log = Log(args.log)
        self.cards: list[Card] = []
        self.directory = -1
        # Not create_default_context: it writes TLS session secrets wherever SSLKEYLOGFILE points.
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self.context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.context.load_default_certs()
        self.end = 0.0
        self.answered = 0.0

    def run(self) -> int:
        if sys.stdin is None or sys.stdin.isatty():
            raise Failure("tickets")
        try:
            with deadline(STDIN_SECONDS):
                data = sys.stdin.buffer.read(STDIN_MAX_BYTES + 1)
        except Late:
            raise Failure("tickets") from None
        cards = read_tickets(data)
        self.directory = lock_directory()
        for card in cards:
            card.lock = lock(self.directory, self.name(card))
            if card.lock is None:
                say("watched", card.head)
            else:
                self.cards.append(card)
        self.log("start", len(self.cards), len(cards))
        if not self.cards:
            return 3
        self.end = renew_at([card.expiry for card in self.cards])
        if self.delay:
            # After the locks: a waiter of this session started meanwhile skips these cards.
            self.log("delay", self.delay)
            time.sleep(max(0.0, min(self.delay, self.end - time.time())))
        return self.wait()

    def name(self, card: Card) -> str:
        key = "\0".join((self.url, self.session, card.label, card.head))
        return hashlib.sha256(key.encode()).hexdigest() + ".lock"

    def release(self, cards: list[Card]) -> None:
        for card in cards:
            if card.lock is not None:
                os.close(card.lock)
                card.lock = None

    def wait(self) -> int:
        self.answered = time.monotonic()
        started = float("-inf")
        failures = 0
        served = False
        while True:
            if self.end <= time.time():
                return 6
            if self.answered + OUTAGE_SECONDS <= time.monotonic():
                return 5
            if started + REQUEST_GAP_SECONDS > time.monotonic():
                self.pause(started + REQUEST_GAP_SECONDS - time.monotonic())
                continue
            started = time.monotonic()
            try:
                status, retry_after, data = self.post(min(REQUEST_SECONDS, self.left()))
            except Transport as error:
                self.log("transport", error.word)
                self.pause(uniform(BACKOFF_MIN_SECONDS, self.backoff(failures)))
                failures += 1
                continue
            self.log("status", status if status in STATUSES else f"{status // 100}xx")
            if status == 200:
                news, gone = answer(data, {card.head for card in self.cards})
                self.answered, failures, served = time.monotonic(), 0, True
                self.log("answer", len(news), len(gone))
                for card in self.cards:
                    if card.head in news:
                        say("news", card.head)
                for card in [card for card in self.cards if card.head in gone]:
                    say("gone", card.head)
                    self.release([card])
                    self.cards.remove(card)
                if news:
                    return 0
                if not self.cards:
                    return 2
            elif status in (401, 403):
                return self.refused(RESTART_SPREAD_SECONDS if status == 403 and served else REFUSED_SPREAD_SECONDS)
            elif status == 429:
                # A server holding its caps is up: this counts as an answer, so the waiter retries until renewal.
                self.answered, failures = time.monotonic(), 0
                self.pause(
                    seconds(retry_after, RETRY_AFTER_MAX_SECONDS, RETRY_AFTER_MAX_SECONDS) + uniform(0, JITTER_SECONDS)
                )
            elif status == 503:
                # Stopping, or unable to check a ticket now: nothing but 503s for the outage limit is an outage.
                self.pause(seconds(retry_after, RETRY_AFTER_MAX_SECONDS, STOPPING_SECONDS) + uniform(0, JITTER_SECONDS))
            elif status == 408 or 500 <= status < 600:
                self.pause(uniform(BACKOFF_MIN_SECONDS, self.backoff(failures)))
                failures += 1
            elif 300 <= status < 400:
                raise Failure("redirect")
            else:
                raise Failure("status")

    def left(self) -> float:
        """Seconds until the waiter must end, for renewal or for an outage."""
        return min(self.end - time.time(), self.answered + OUTAGE_SECONDS - time.monotonic())

    def pause(self, delay: float) -> None:
        time.sleep(max(0.0, min(delay, self.left())))

    @staticmethod
    def backoff(failures: int) -> float:
        return float(min(BACKOFF_MAX_SECONDS, BACKOFF_MIN_SECONDS * 2 ** min(failures, 16)))

    def post(self, budget: float) -> tuple[int, str | None, bytes]:
        """Status, Retry-After and, for a 200 only, the body: no other answer's body is read."""
        body = json.dumps({"tickets": [card.ticket for card in self.cards]}).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json", "Connection": "close"}
        connection: http.client.HTTPConnection | None = None
        try:
            with deadline(budget):
                if self.secure:
                    connection = http.client.HTTPSConnection(
                        self.host, self.port, timeout=REQUEST_SECONDS, context=self.context
                    )
                else:
                    connection = http.client.HTTPConnection(self.host, self.port, timeout=REQUEST_SECONDS)
                connection.request("POST", "/mcp?wake", body, headers)
                response = connection.getresponse()
                try:
                    data = read_answer(response) if response.status == 200 else b""
                    return response.status, response.getheader("Retry-After"), data
                finally:
                    response.close()
        except Late:
            raise Transport("timeout") from None
        except ssl.SSLError:
            raise Transport("tls") from None
        except (OSError, http.client.HTTPException):
            raise Transport("connection") from None
        finally:
            if connection is not None:
                connection.close()

    def refused(self, spread: float) -> int:
        """Let go, wait out a random spread, then exit 3 if a waiter of this session took every card meanwhile."""
        held = list(self.cards)
        self.release(held)
        time.sleep(uniform(0, spread))
        for card in held:
            fd = lock(self.directory, self.name(card))
            if fd is not None:
                os.close(fd)
                return 4
        return 3

    def finish(self, code: int) -> int:
        self.release(self.cards)
        if self.thread is not None and code in QUEUED:
            done = queue(self.thread)
            self.log("queue", "ok" if done else "failed")
            if not done:
                say("queue-failed")
        self.log("exit", code)
        say("exit", code, WORDS[code])
        return code


def main(argv: list[str] | None = None) -> int:
    signal.signal(signal.SIGALRM, late)
    waiter = None
    try:
        waiter = Waiter(argv)
        return waiter.finish(waiter.run())
    except Failure as failure:
        word = failure.word
    except KeyboardInterrupt:
        word = "interrupted"
    except Exception:
        word = "unexpected"
    say("error", word)
    if waiter is not None:
        waiter.log("exit", 1)
    say("exit", 1, WORDS[1])
    return 1


if __name__ == "__main__":
    sys.exit(main())
