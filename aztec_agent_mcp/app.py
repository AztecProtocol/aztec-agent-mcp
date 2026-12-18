"""The ASGI app: one endpoint, `/mcp`, open only to a POST bearing an issued agent key, and, when the config turns it
on, `POST /mcp?wake`, open only to watch tickets that `list_work` minted."""

import asyncio
import contextlib
import socket
import time
from collections import Counter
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
BODY_MAX = 32768
BODY_SECONDS = 10
STOP_SECONDS = 30
IN_PROGRESS_PER_LABEL = 32
BUSY_RETRY_SECONDS = 5


def refusal(text: str, status: int, **headers: str) -> PlainTextResponse:
    return PlainTextResponse(text, status_code=status, headers={"Cache-Control": "no-store", **headers})


def create_app(
    config: Config, identity: Identity, slack: Slack, clock: Callable[[], float] = time.time, hub: Hub | None = None
) -> ASGIApp:
    """With the config's wake on, `hub` serves the waits, one of its own unless the caller brings one to close."""
    if hub is not None and not config.wake:
        raise ValueError("a hub serves waits only where the config turns wake on")
    if config.wake and hub is None:
        hub = Hub(config, identity, slack)
    mcp = Tools(NAME, instructions=INSTRUCTIONS, version=VERSION, subscriptions=False)
    register_all(mcp, ToolContext(config, identity, slack, clock, None if hub is None else hub.tickets))
    transport = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        max_request_body_size=BODY_MAX,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[str(urlsplit(config.public_origin).hostname)],
            allowed_origins=[config.public_origin],
        ),
    )

    in_progress: Counter[str] = Counter()

    async def keyed(scope: Scope, receive: Receive, send: Send, authenticated: tuple[str, str]) -> None:
        body = await read_body(receive)
        if body is None:
            return
        if isinstance(body, PlainTextResponse):
            return await body(scope, receive, send)
        state = scope.setdefault("state", {})
        state["agent_label"], state["agent_digest"] = authenticated
        await transport(scope, replay(body, receive), send)

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            receive, send = ending_unread(receive, send)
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
            # Single answers only: the SDK would serve a GET as an event stream.
            if scope["method"] != "POST":
                return await refusal("Method not allowed", 405, Allow="POST")(scope, receive, send)
            try:
                declared = int(headers.get("content-length", "0"))
            except ValueError:  # Unreadable as a number: the bytes read decide.
                declared = 0
            if declared > BODY_MAX:
                return await refusal("Request body too large", 413)(scope, receive, send)
            label = authenticated[0]
            if in_progress[label] >= IN_PROGRESS_PER_LABEL:
                busy = refusal("Too many requests in progress", 429, **{"Retry-After": str(BUSY_RETRY_SECONDS)})
                return await busy(scope, receive, send)
            # Held until the call returns: a client that leaves does not cancel its call's work.
            in_progress[label] += 1
            try:
                return await keyed(scope, receive, send, authenticated)
            finally:
                in_progress[label] -= 1
                if not in_progress[label]:
                    del in_progress[label]
        if scope["type"] == "lifespan" and hub is not None:
            receive = closing(hub, receive)
        await transport(scope, receive, send)

    return app


def ending_unread(receive: Receive, send: Send) -> tuple[Receive, Send]:
    """Adds `Connection: close` to an answer started before the whole body has arrived: uvicorn's h11 protocol ends
    such a connection only when told to."""
    whole = False

    async def receiving() -> Message:
        nonlocal whole
        message = await receive()
        whole = message["type"] != "http.request" or not message.get("more_body", False)
        return message

    async def sending(message: Message) -> None:
        if message["type"] == "http.response.start" and not whole:
            message = {**message, "headers": [*message.get("headers", ()), (b"connection", b"close")]}
        await send(message)

    return receiving, sending


async def read_body(receive: Receive) -> bytes | PlainTextResponse | None:
    """The whole body, a refusal when it grows past `BODY_MAX` or takes longer than `BODY_SECONDS`, or None when the
    client left. The SDK reads a body with no time limit."""
    body = bytearray()
    try:
        async with asyncio.timeout(BODY_SECONDS):
            while True:
                message = await receive()
                if message["type"] != "http.request":
                    return None
                chunk = message.get("body", b"")
                if len(body) + len(chunk) > BODY_MAX:
                    return refusal("Request body too large", 413)
                body += chunk
                if not message.get("more_body", False):
                    return bytes(body)
    except TimeoutError:
        return refusal("Request body not received in time", 408)


def replay(body: bytes, receive: Receive) -> Receive:
    """Hands on the body already read, then the client's own messages, so its disconnect still arrives."""
    pending: list[Message] = [{"type": "http.request", "body": body, "more_body": False}]

    async def replaying() -> Message:
        return pending.pop() if pending else await receive()

    return replaying


def closing(hub: Hub, receive: Receive) -> Receive:
    """Closes the hub as the lifespan shutdown arrives, before the app's own shutdown."""

    async def receiving() -> Message:
        message = await receive()
        if message["type"] == "lifespan.shutdown":
            await hub.close()
        return message

    return receiving


def service(app: ASGIApp, hub: Hub | None, slack: Slack) -> "Server":
    """The server as production runs it: a stop waits at most `STOP_SECONDS` for open requests, then cancels them."""
    config = uvicorn.Config(
        app, proxy_headers=False, access_log=False, workers=1, timeout_graceful_shutdown=STOP_SECONDS
    )
    return Server(config, hub, slack)


class Server(uvicorn.Server):
    """A stop ends the open waits first, so they never hold it up; in-flight MCP calls then get the configured grace
    (`STOP_SECONDS` in production) before uvicorn cancels them; last, the Slack count line of the minute the stop cuts
    short is written. A forced exit, a SIGINT during the stop, skips the drain, so a call still running then may go
    uncounted."""

    def __init__(self, config: uvicorn.Config, hub: Hub | None, slack: Slack) -> None:
        super().__init__(config)
        self._hub = hub
        self._slack = slack

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        try:
            if self._hub is not None:
                await self._hub.close()
            await super().shutdown(sockets)
        finally:
            # A closed stderr raises ValueError, a broken one OSError: neither may replace the stop's own error.
            with contextlib.suppress(OSError, ValueError):
                self._slack.write_counts()
