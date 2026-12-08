"""Channel-scoped Slack tools served over MCP Streamable HTTP."""

import os
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

import httpx
import uvicorn
from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import Field
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse

from agent_keys import authenticated_label

CHANNEL = "C0CQ5LPDJ5V"
Timestamp = Annotated[str, Field(pattern=r"^[0-9]{10,}\.[0-9]{6}$")]


def create_app(token: str, origin: str, keys_dir: Path, client: httpx.AsyncClient):
    url = urlsplit(origin)
    if url.scheme != "https" or not url.hostname or url.netloc != url.hostname or url.path or url.query or url.fragment:
        raise ValueError("Set PUBLIC_ORIGIN to the exact external HTTPS origin without a trailing slash.")
    if not token.startswith("xoxb-"):
        raise ValueError("A dedicated Slack bot token is required.")
    mcp = MCPServer("agents-azteczkvm")

    async def slack(method: str, **params) -> dict:
        url = f"https://slack.com/api/{method}"
        headers = {"Authorization": f"Bearer {token}"}
        params["channel"] = CHANNEL
        writing = method == "chat.postMessage"
        try:
            if writing:
                response = await client.post(url, headers=headers, json=params)
            else:
                response = await client.get(url, headers=headers, params=params)
        except httpx.RequestError:
            detail = " Check the channel before resending." if writing else ""
            raise ToolError(f"Slack did not respond.{detail}") from None
        if response.status_code == 429:
            delay = response.headers.get("Retry-After", "60")
            raise ToolError(f"Slack rate limit. Retry after {delay} seconds.")
        if not response.is_success:
            detail = " Check the channel before resending." if writing else ""
            raise ToolError(f"Slack returned HTTP {response.status_code}.{detail}")
        data = response.json()
        if not data.get("ok"):
            raise ToolError(f"Slack rejected the request ({data.get('error', 'unknown_error')}).")
        return data

    @mcp.tool()
    async def read_messages(
        thread_ts: Timestamp | None = None,
        after_ts: Timestamp | None = None,
        cursor: str | None = None,
    ) -> dict:
        """Read recent channel posts, or a thread by its parent ts. Pass next_cursor for more."""
        params = {"limit": 40}
        if after_ts:
            params["oldest"] = after_ts
        if cursor:
            params["cursor"] = cursor
        if thread_ts:
            data = await slack("conversations.replies", ts=thread_ts, **params)
        else:
            data = await slack("conversations.history", **params)
        fields = ("ts", "thread_ts", "user", "bot_id", "text", "reply_count", "latest_reply")
        return {
            "messages": [{k: m[k] for k in fields if k in m} for m in data["messages"]],
            "next_cursor": data.get("response_metadata", {}).get("next_cursor") or None,
        }

    @mcp.tool()
    async def send_message(
        ctx: Context,
        text: Annotated[str, Field(min_length=1, max_length=3000)],
        thread_ts: Timestamp | None = None,
    ) -> dict:
        """Post a plain-text message, or reply by passing the parent ts. Returns the Slack ts."""
        label = ctx.request_context.request.state.agent_label
        if not text.strip():
            raise ToolError("Message text is empty.")
        # Slack interprets angle brackets as mentions and other control sequences.
        literal = text.strip().replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        body = {
            "text": f"[{label}] {literal}", "mrkdwn": False,
            "unfurl_links": False, "unfurl_media": False,
        }
        if thread_ts:
            body["thread_ts"] = thread_ts
        result = await slack("chat.postMessage", **body)
        return {"ts": result["ts"], "thread_ts": thread_ts or result["ts"]}


    transport = mcp.streamable_http_app(
        stateless_http=True, json_response=True, max_request_body_size=32768,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[url.hostname], allowed_origins=[origin],
        ),
    )

    async def app(scope, receive, send):
        if scope["type"] == "http":
            if scope["path"] != "/mcp":
                return await PlainTextResponse("Not found", status_code=404)(scope, receive, send)
            headers = Headers(scope=scope)
            label = authenticated_label(headers.get("authorization", ""), keys_dir)
            if label is None:
                denied = PlainTextResponse(
                    "Agent credential required", status_code=401,
                    headers={"WWW-Authenticate": 'Bearer realm="agents-azteczkvm"', "Cache-Control": "no-store"},
                )
                return await denied(scope, receive, send)
            scope.setdefault("state", {})["agent_label"] = label
        await transport(scope, receive, send)

    return app


if __name__ == "__main__":
    config_dir = Path("/etc/aztec-agent-mcp")
    credential = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "slack-bot-token"
    app = create_app(credential.read_text().strip(), os.environ["PUBLIC_ORIGIN"],
                     config_dir / "keys", httpx.AsyncClient(timeout=15, trust_env=False))
    uvicorn.run(app, host="127.0.0.1", port=8765, proxy_headers=False, access_log=False)
