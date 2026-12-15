"""The ASGI app: one endpoint, `/mcp`, open only to a request bearing an issued agent key."""

import time
from collections.abc import Callable
from urllib.parse import urlsplit

from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from aztec_agent_mcp import VERSION
from aztec_agent_mcp.config import Config
from aztec_agent_mcp.context import ToolContext
from aztec_agent_mcp.keys import authenticated_label
from aztec_agent_mcp.rules import INSTRUCTIONS
from aztec_agent_mcp.slack import Identity, Slack
from aztec_agent_mcp.tickets import Tickets
from aztec_agent_mcp.tools import Tools, register_all

NAME = "agents-azteczkvm"


def create_app(config: Config, identity: Identity, slack: Slack, clock: Callable[[], float] = time.time) -> ASGIApp:
    mcp = Tools(NAME, instructions=INSTRUCTIONS, version=VERSION)
    minter = Tickets(config.channel, config.keys_dir) if config.wake else None
    register_all(mcp, ToolContext(config, identity, slack, clock, minter))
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
            headers = Headers(scope=scope)
            authenticated = authenticated_label(headers.get("authorization", ""), config.keys_dir)
            if authenticated is None:
                denied = PlainTextResponse(
                    "Agent credential required",
                    status_code=401,
                    headers={"WWW-Authenticate": f'Bearer realm="{NAME}"', "Cache-Control": "no-store"},
                )
                return await denied(scope, receive, send)
            state = scope.setdefault("state", {})
            state["agent_label"], state["agent_digest"] = authenticated
        await transport(scope, receive, send)

    return app
