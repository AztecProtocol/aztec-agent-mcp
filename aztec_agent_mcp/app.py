"""The ASGI app: one endpoint, `/mcp`, open only to a POST bearing an issued agent key, and, when the config turns it
on, `POST /mcp?wake`, open only to watch tickets that `list_work` minted."""

import socket
import time
from collections.abc import Callable
from urllib.parse import urlsplit

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from aztec_agent_mcp import VERSION
from aztec_agent_mcp.config import Config
from aztec_agent_mcp.context import ToolContext
from aztec_agent_mcp.keys import authenticated_label
from aztec_agent_mcp.rules import INSTRUCTIONS
from aztec_agent_mcp.slack import Identity, Slack
from aztec_agent_mcp.tools import Tools, register_all
from aztec_agent_mcp.wake import Hub

NAME = "agents-azteczkvm"


def refusal(text: str, status: int, **headers: str) -> PlainTextResponse:
    """An answer given before the whole body is read. It closes the connection: uvicorn's h11 protocol otherwise keeps
    it while the client goes on sending, since each byte it receives cancels the keep-alive timer."""
    return PlainTextResponse(
        text, status_code=status, headers={"Connection": "close", "Cache-Control": "no-store", **headers}
    )


def create_app(
    config: Config, identity: Identity, slack: Slack, clock: Callable[[], float] = time.time, hub: Hub | None = None
) -> ASGIApp:
    """With the config's wake on, `hub` serves the waits, one of its own unless the caller brings one to close."""
    if hub is not None and not config.wake:
        raise ValueError("a hub serves waits only where the config turns wake on")
    if config.wake and hub is None:
        hub = Hub(config, identity, slack)
    mcp = Tools(NAME, instructions=INSTRUCTIONS, version=VERSION)
    register_all(mcp, ToolContext(config, identity, slack, clock, None if hub is None else hub.tickets))
    transport = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        max_request_body_size=32768,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[str(urlsplit(config.public_origin).hostname)],
            allowed_origins=[config.public_origin],
        ),
    )

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            if scope["path"] != "/mcp":
                return await PlainTextResponse("Not found", status_code=404)(scope, receive, send)
            # Exactly this query: any other, `?wake=1` included, is an MCP request and needs a key.
            if hub is not None and scope["query_string"] == b"wake":
                return await hub.serve(scope, receive, send)
            headers = Headers(scope=scope)
            authenticated = authenticated_label(headers.get("authorization", ""), config.keys_dir)
            if authenticated is None:
                denied = PlainTextResponse(
                    "Agent credential required",
                    status_code=401,
                    headers={"WWW-Authenticate": f'Bearer realm="{NAME}"', "Cache-Control": "no-store"},
                )
                return await denied(scope, receive, send)
            # Only a POST ends on its own: the SDK answers a GET with an event stream that stays open.
            if scope["method"] != "POST":
                return await refusal("Method not allowed", 405, Allow="POST")(scope, receive, send)
            state = scope.setdefault("state", {})
            state["agent_label"], state["agent_digest"] = authenticated
        elif scope["type"] == "lifespan" and hub is not None:
            receive = closing(hub, receive)
        await transport(scope, receive, send)

    return app


def closing(hub: Hub, receive: Receive) -> Receive:
    """Closes the hub as the lifespan shutdown arrives, before the app's own shutdown."""

    async def receiving() -> Message:
        message = await receive()
        if message["type"] == "lifespan.shutdown":
            await hub.close()
        return message

    return receiving


class Server(uvicorn.Server):
    """uvicorn waits for every open connection before it stops; this ends the open waits first, so they never delay
    a stop, while in-flight MCP calls drain as before."""

    def __init__(self, config: uvicorn.Config, hub: Hub | None) -> None:
        super().__init__(config)
        self._hub = hub

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        if self._hub is not None:
            await self._hub.close()
        await super().shutdown(sockets)
