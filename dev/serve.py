"""Serve the real server over loopback HTTP, backed by the fake Slack. Never deployed.

Run by hand, `uv run python -m dev.serve [--port N]` issues two agent keys and prints the
URL and a client config. dev.smoke passes an already listening socket with --fd instead.
Exits 3 when the fake saw a request outside its policy, whatever the server answered.
"""

import argparse
import asyncio
import json
import os
import shutil
import signal
import socket
import sys
import tempfile
from pathlib import Path

import httpx
import uvicorn
from starlette.types import ASGIApp, Receive, Scope, Send

from aztec_agent_mcp.app import Server, create_app
from aztec_agent_mcp.config import Config
from aztec_agent_mcp.keys import issue
from aztec_agent_mcp.slack import ICON_MAP, Slack, identify
from dev.fake_slack import REPO, FakeSlack, guard_sockets

ORIGIN = "https://mcp.invalid"
TOKEN = "xoxb-local"
CHANNEL = "C0CQ5LPDJ5V"
OWNERS = {"alice": ("Alice Example", "UALICE1"), "bob": ("Bob Example", "UBOB1")}
VIOLATION_EXIT = 3
ROOT = Path(__file__).resolve().parent.parent


def loopback_host_shim(app: ASGIApp, port: int) -> ASGIApp:
    """Present this server's own loopback address as the public host, as the host's proxy does.

    Any other Host header passes through unchanged, so the server still answers it with 421.
    """
    loopback = {f"127.0.0.1:{port}".encode(), f"localhost:{port}".encode()}
    public = ORIGIN.removeprefix("https://").encode()

    async def shim(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            headers = [(k, public if k == b"host" and v in loopback else v) for k, v in scope["headers"]]
            scope = {**scope, "headers": headers}
        await app(scope, receive, send)

    return shim


async def serve(sock: socket.socket, app: ASGIApp, slack: Slack, parent_pid: int | None) -> None:
    config = uvicorn.Config(
        app, proxy_headers=False, access_log=False, log_level="warning", timeout_graceful_shutdown=1
    )
    server = Server(config, None, slack)

    # uvicorn re-raises a captured SIGTERM or SIGINT once shut down; these handlers absorb it so the
    # process can report its own status, and they also stop a server that has not started yet.
    def stop(*_: object) -> None:
        server.should_exit = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    async def watch_parent() -> None:
        while not server.should_exit:
            if os.getppid() != parent_pid:
                server.should_exit = True
            await asyncio.sleep(0.2)

    watcher = asyncio.create_task(watch_parent()) if parent_pid is not None else None
    try:
        await server.serve(sockets=[sock])
    finally:
        if watcher is not None:
            watcher.cancel()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=0, help="loopback port for a manual run (default: any free one)")
    parser.add_argument("--seed", type=int, default=0, help="channel posts to preload")
    parser.add_argument("--fd", type=int, help="inherited listening socket")
    parser.add_argument("--keys-dir", type=Path, help="agent keys, with --fd; owner files go beside it")
    parser.add_argument("--parent-pid", type=int, help="exit when this process is no longer the parent, with --fd")
    args = parser.parse_args()
    if args.fd is not None and (args.keys_dir is None or args.parent_pid is None):
        parser.error("--fd needs --keys-dir and --parent-pid")

    fake = FakeSlack(token=TOKEN, channel=CHANNEL, seed=args.seed, owners={k: v[1] for k, v in OWNERS.items()})
    run_dir = None
    try:
        with guard_sockets(fake):
            if args.fd is not None:
                sock = socket.socket(fileno=args.fd)
                keys_dir = args.keys_dir
            else:
                sock = socket.create_server(("127.0.0.1", args.port))
                (ROOT / ".run-state").mkdir(exist_ok=True)
                run_dir = Path(tempfile.mkdtemp(prefix="serve-", dir=ROOT / ".run-state"))
                keys_dir = run_dir / "keys"
                announce(sock.getsockname()[1], {label: issue(keys_dir, label) for label in ("alice", "bob")})
            owners_dir = keys_dir.parent / "owners"
            owners_dir.mkdir(exist_ok=True)
            for label, (name, user_id) in OWNERS.items():
                (owners_dir / f"{label}.json").write_text(json.dumps({"name": name, "user_id": user_id}))
            config = Config(CHANNEL, REPO, ORIGIN, keys_dir, owners_dir, send_message=True)
            client = httpx.AsyncClient(transport=fake.transport)
            identity = asyncio.run(identify(TOKEN, client))
            slack = Slack(TOKEN, CHANNEL, client, named=identity.named, icons=owners_dir / ICON_MAP)
            app = create_app(config, identity, slack, clock=fake.now)
            if args.fd is None:
                app = loopback_host_shim(app, sock.getsockname()[1])
            asyncio.run(serve(sock, app, slack, args.parent_pid))
    finally:
        if run_dir is not None:
            shutil.rmtree(run_dir)
    if fake.violations:
        print("Requests outside the fake Slack's policy:", *fake.violations, sep="\n  ", file=sys.stderr)
        return VIOLATION_EXIT
    return 0


def announce(port: int, keys: dict[str, str]) -> None:
    url = f"http://127.0.0.1:{port}/mcp"
    config = {"type": "http", "url": url, "headers": {"Authorization": f"Bearer {keys['alice']}"}}
    print(f"Serving {url} against a fake Slack; Ctrl-C stops it and deletes the keys.")
    for label, key in keys.items():
        print(f"  {label}: {key}")
    print("Client config:", json.dumps({"mcpServers": {"aztec-agents-local": config}}, indent=2), sep="\n", flush=True)


if __name__ == "__main__":
    sys.exit(main())
