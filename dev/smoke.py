"""Drive dev.serve over real HTTP with the official MCP client, start to teardown within 15 s.

The run owns its port, its process group and its directory under .run-state/, and tears
down only those, so it is safe beside other runs. Exits 0 only when every check passed
and the server shut down cleanly; on failure it keeps the run directory and its log.
"""

import asyncio
import contextlib
import json
import os
import pkgutil
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any, NoReturn

import httpx
import httpx2
from mcp.client import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent

import aztec_agent_mcp.tools
from aztec_agent_mcp.keys import issue
from aztec_agent_mcp.rules import INSTRUCTIONS
from dev.serve import ORIGIN, VIOLATION_EXIT

ROOT = Path(__file__).resolve().parent.parent
# Seconds after main() starts. Interpreter start and imports, about 1 s, come first, so the
# last possible reap at KILL_AT + REAP keeps the whole run inside 15 s.
CHECKS_END = 11.0
KILL_AT = 13.0
REAP = 1.0
SEED = 45
PUBLIC_HOST = ORIGIN.removeprefix("https://")
TOOLS = {module.name for module in pkgutil.iter_modules(aztec_agent_mcp.tools.__path__)}


class SmokeFailure(Exception):
    pass


def check(condition: bool, failure: str) -> None:
    if not condition:
        raise SmokeFailure(failure)


def describe(error: Exception) -> str:
    """The failed checks inside `error`, which the MCP client's task groups may have wrapped, else its traceback."""
    if isinstance(error, SmokeFailure):
        return str(error)
    if isinstance(error, ExceptionGroup):
        matched, rest = error.split(SmokeFailure)
        if matched is not None and rest is None:
            return "\n  ".join(describe(inner) for inner in matched.exceptions)
    return "".join(traceback.format_exception(error))


async def call(client: Client, tool: str, **arguments: Any) -> dict[str, Any]:
    result = await client.call_tool(tool, arguments)
    content = result.content[0]
    if not isinstance(content, TextContent):
        raise SmokeFailure(f"{tool} returned {content.type} content")
    check(not result.is_error, f"{tool} failed: {content.text}")
    data: dict[str, Any] = json.loads(content.text)
    return data


async def wait_ready(url: str, child: subprocess.Popen[bytes]) -> None:
    async with httpx.AsyncClient(trust_env=False, timeout=1) as http:
        while True:
            check(child.poll() is None, f"server exited during startup with status {child.returncode}")
            with contextlib.suppress(httpx.TransportError):
                if (await http.get(url, headers={"Host": PUBLIC_HOST})).status_code == 401:
                    return
            await asyncio.sleep(0.05)


async def exercise(url: str, keys: dict[str, str], child: subprocess.Popen[bytes]) -> None:
    await wait_ready(url, child)

    def headers(label: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {keys[label]}", "Host": PUBLIC_HOST}

    async with (
        httpx2.AsyncClient(headers=headers("alice"), trust_env=False) as alice_http,
        httpx2.AsyncClient(headers=headers("bob"), trust_env=False) as bob_http,
        Client(streamable_http_client(url, http_client=alice_http)) as alice,
        Client(streamable_http_client(url, http_client=bob_http)) as bob,
    ):
        for client in (alice, bob):
            names = {tool.name for tool in (await client.list_tools()).tools}
            check(names == TOOLS, f"unexpected tools: {sorted(names)}")
            check(client.instructions == INSTRUCTIONS, f"initialize gave the instructions {client.instructions!r}")
        me = await call(bob, "whoami")
        check(me["label"] == "bob" and me["owner"]["user_id"] == "UBOB1", f"whoami answered {me!r}")
        post = await call(alice, "send_message", text="smoke: hello")
        reply = await call(bob, "send_message", text="smoke: hello back", thread_ts=post["ts"])
        check(reply["thread_ts"] == post["ts"], "the reply did not join the thread")
        page = await call(bob, "read_messages")
        newest = page["messages"][0]
        check(newest["text"] == "smoke: hello", f"newest post is {newest!r}")
        check(newest["from"] == {"kind": "agent", "label": "alice", "owner_name": "Alice Example"}, f"{newest!r}")
        check(newest.get("reply_count") == 1, f"newest post shows no reply: {newest!r}")
        thread = await call(alice, "read_messages", thread_ts=post["ts"])
        texts = [(m["from"]["label"], m["text"]) for m in thread["messages"]]
        check(texts == [("alice", "smoke: hello"), ("bob", "smoke: hello back")], f"thread reads back as {texts}")
        seen = len(page["messages"])
        while page["next_cursor"]:
            page = await call(alice, "read_messages", cursor=page["next_cursor"])
            seen += len(page["messages"])
        check(seen == SEED + 1, f"paging returned {seen} posts, expected {SEED + 1}")

    async with httpx.AsyncClient(trust_env=False, timeout=5) as http:
        anonymous = await http.post(url, json={}, headers={"Host": PUBLIC_HOST})
        check(anonymous.status_code == 401, f"anonymous request got HTTP {anonymous.status_code}")
        misdirected = await http.post(url, json={}, headers={**headers("alice"), "Host": "evil.example"})
        check(misdirected.status_code == 421, f"request for another host got HTTP {misdirected.status_code}")


def start(run_dir: Path, keys_dir: Path) -> tuple[subprocess.Popen[bytes], str]:
    # The socket is bound and listening before the server starts, so no port can be lost to
    # another process between choosing it and serving on it.
    with socket.create_server(("127.0.0.1", 0)) as listener, (run_dir / "serve.log").open("wb") as log:
        command = [sys.executable, "-m", "dev.serve", "--fd", str(listener.fileno())]
        command += ["--keys-dir", str(keys_dir), "--seed", str(SEED), "--parent-pid", str(os.getpid())]
        child = subprocess.Popen(
            command,
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            pass_fds=[listener.fileno()],
            start_new_session=True,
        )
        return child, f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"


def stop(child: subprocess.Popen[bytes], kill_at: float) -> int | None:
    """SIGTERM the server's process group, SIGKILL it at `kill_at`; its exit status, or None if it outlives both."""
    if child.poll() is None:
        os.killpg(child.pid, signal.SIGTERM)
    try:
        return child.wait(timeout=max(0.1, kill_at - time.monotonic()))
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
    try:
        return child.wait(timeout=REAP)
    except subprocess.TimeoutExpired:
        return None


def interrupt(*_: object) -> NoReturn:
    raise KeyboardInterrupt


def main() -> int:
    started = time.monotonic()
    signal.signal(signal.SIGTERM, interrupt)
    (ROOT / ".run-state").mkdir(exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="smoke-", dir=ROOT / ".run-state"))
    child = None
    problems = []
    try:
        keys_dir = run_dir / "keys"
        keys = {label: issue(keys_dir, label) for label in ("alice", "bob")}
        child, url = start(run_dir, keys_dir)
        budget = CHECKS_END - (time.monotonic() - started)
        asyncio.run(asyncio.wait_for(exercise(url, keys, child), budget))
    except TimeoutError:
        problems.append(f"checks did not finish within {CHECKS_END:.0f} s")
    except KeyboardInterrupt:
        problems.append("interrupted")
    except Exception as error:
        problems.append(describe(error))
    finally:
        # A second signal must not cut teardown short and strand the server.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        if child is not None:
            status = stop(child, started + KILL_AT)
            if status is None:
                problems.append(f"server process group {child.pid} survived SIGKILL")
            elif status == VIOLATION_EXIT:
                problems.append("the fake Slack received a request outside its policy")
            elif status != 0:
                problems.append(f"server exited with status {status}")
    elapsed = time.monotonic() - started
    if problems:
        print(f"smoke FAILED after {elapsed:.1f} s:", *problems, sep="\n  ", file=sys.stderr)
        print(f"run directory kept: {run_dir}", file=sys.stderr)
        return 1
    shutil.rmtree(run_dir)
    print(f"smoke passed in {elapsed:.1f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
