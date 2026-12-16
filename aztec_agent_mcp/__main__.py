"""python -m aztec_agent_mcp <config.toml>: the service as systemd runs it.

On the host it serves only the Unix socket its socket unit passes it (sd_listen_fds: LISTEN_PID, LISTEN_FDS, fd 3), so
no other service on the machine can take its address during a restart. A config `port` is for development and binds
127.0.0.1 instead; the two together, or neither, refuse to start.
"""

import argparse
import asyncio
import os
import socket
import sys
from collections.abc import Mapping
from pathlib import Path

import httpx
import uvicorn

from aztec_agent_mcp.app import Server, create_app
from aztec_agent_mcp.config import Config, load
from aztec_agent_mcp.slack import CUSTOMIZE, ICON_MAP, Identity, Slack, identify
from aztec_agent_mcp.wake import Hub

SYSTEMD_FD = 3


def listener(config: Config, environ: Mapping[str, str], pid: int, fd: int = SYSTEMD_FD) -> socket.socket:
    inherited = "LISTEN_PID" in environ or "LISTEN_FDS" in environ
    if config.port is not None:
        if inherited:
            raise SystemExit("The config sets a port and systemd passed a socket: remove one of them.")
        return socket.create_server(("127.0.0.1", config.port))
    if environ.get("LISTEN_PID") != str(pid) or environ.get("LISTEN_FDS") != "1":
        raise SystemExit("No socket from systemd for this process, and no port in the config: refusing to start.")
    refusal = f"fd {fd} from systemd is not a listening Unix stream socket: refusing to start."
    try:
        sock = socket.socket(fileno=fd)
    except OSError:
        raise SystemExit(refusal) from None
    try:
        listening = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
    except OSError:
        listening = 0
    if sock.family != socket.AF_UNIX or sock.type != socket.SOCK_STREAM or not listening:
        # The fd is not ours to close: refuse and leave it as it was passed.
        sock.detach()
        raise SystemExit(refusal)
    return sock


def client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=15, trust_env=False)


async def who_am_i(token: str) -> Identity:
    async with client() as http:
        return await identify(token, http)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    config = load(parser.parse_args().config)
    sock = listener(config, os.environ, os.getpid())
    for name in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
        os.environ.pop(name, None)
    print(f"Listening on {sock.getsockname() or 'the socket from systemd'}", file=sys.stderr, flush=True)
    token = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "slack-bot-token").read_text().strip()
    # Read once: which bot this is, and the workspace address every permalink starts with. A token Slack does not
    # accept stops the service here, before it serves anything.
    identity = asyncio.run(who_am_i(token))
    names = "on" if identity.named else f"off (the token lacks {CUSTOMIZE})"
    print(f"Sender names {names}", file=sys.stderr, flush=True)
    slack = Slack(token, config.channel, client(), named=identity.named, icons=config.owners_dir / ICON_MAP)
    hub = Hub(config, identity, slack) if config.wake else None
    app = create_app(config, identity, slack, hub=hub)
    server = Server(uvicorn.Config(app, proxy_headers=False, access_log=False, workers=1), hub)
    server.run(sockets=[sock])


if __name__ == "__main__":
    main()
