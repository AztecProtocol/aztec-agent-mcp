"""Runs the real server in process, against the fake Slack, with no network reachable."""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.types import ASGIApp, Message

from aztec_agent_mcp.app import create_app
from aztec_agent_mcp.config import Config
from aztec_agent_mcp.context import ToolContext
from aztec_agent_mcp.keys import issue
from aztec_agent_mcp.slack import ICON_MAP, Slack, identify
from aztec_agent_mcp.wake import WAKE, Hub
from dev.fake_slack import REPO, SCOPES, FakeSlack, guard_sockets
from tests.support import OWNERS, write_owners

TOKEN = "xoxb-fixture"
ORIGIN = "https://mcp.example.org"
CHANNEL = "C0CQ5LPDJ5V"
# carol authenticates but has no owner on record.
LABELS = ("alice", "bob", "carol")
# The ts of the fake's first seeded message.
THREAD = "1796746000.000001"


@dataclass
class Server:
    http: httpx.AsyncClient
    keys_dir: Path
    keys: dict[str, str]
    hub: Hub | None = None

    async def rpc(self, key: str, method: str, params: dict[str, Any], **headers: str) -> httpx.Response:
        return await self.http.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={"Accept": "application/json, text/event-stream", "Authorization": "Bearer " + key, **headers},
        )

    async def call(self, label: str, tool: str, **arguments: Any) -> dict[str, Any]:
        result = await self._tool(label, tool, arguments)
        assert not result["isError"], result
        data: dict[str, Any] = json.loads(result["content"][0]["text"])
        return data

    async def error(self, label: str, tool: str, **arguments: Any) -> str:
        result = await self._tool(label, tool, arguments)
        assert result["isError"], result
        text: str = result["content"][0]["text"]
        return text.removeprefix(f"Error executing tool {tool}: ")

    async def _tool(self, label: str, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        response = await self.rpc(self.keys[label], "tools/call", {"name": tool, "arguments": arguments})
        assert response.status_code == 200, response.text
        result: dict[str, Any] = response.json()["result"]
        return result


@asynccontextmanager
async def app_lifespan(app: ASGIApp) -> AsyncIterator[None]:
    incoming: asyncio.Queue[Message] = asyncio.Queue()
    outgoing: asyncio.Queue[Message] = asyncio.Queue()
    task = asyncio.ensure_future(
        app({"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}, incoming.get, outgoing.put)
    )
    await incoming.put({"type": "lifespan.startup"})
    assert (await asyncio.wait_for(outgoing.get(), 5))["type"] == "lifespan.startup.complete"
    try:
        yield
    finally:
        await incoming.put({"type": "lifespan.shutdown"})
        assert (await asyncio.wait_for(outgoing.get(), 5))["type"] == "lifespan.shutdown.complete"
        await task


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def fake(request: pytest.FixtureRequest) -> FakeSlack:
    """The fake Slack; `indirect` parametrization gives its token other scopes."""
    owners = {label: o.user_id for label, o in OWNERS.items()}
    return FakeSlack(token=TOKEN, channel=CHANNEL, seed=1, owners=owners, scopes=getattr(request, "param", SCOPES))


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        channel=CHANNEL,
        repo=REPO,
        public_origin=ORIGIN,
        keys_dir=tmp_path / "keys",
        owners_dir=tmp_path / "owners",
        send_message=True,
    )


@pytest.fixture(autouse=True)
def confined(fake: FakeSlack) -> Iterator[None]:
    # The server reports an exception from its Slack client as a tool error, so a violation
    # it swallowed is caught here.
    with guard_sockets(fake):
        yield
    assert fake.violations == []


@asynccontextmanager
async def serving(fake: FakeSlack, config: Config, **numbers: float) -> AsyncIterator[Server]:
    """The app, with a hub under WAKE changed by `numbers` when the config turns wake on."""
    keys = {label: issue(config.keys_dir, label) for label in LABELS}
    write_owners(config.owners_dir, OWNERS)
    async with httpx.AsyncClient(transport=fake.transport) as upstream:
        identity = await identify(TOKEN, upstream)
        fake.calls.clear()
        slack = Slack(TOKEN, config.channel, upstream, named=identity.named, icons=config.owners_dir / ICON_MAP)
        hub = Hub(config, identity, slack, numbers={**WAKE, **numbers}) if config.wake else None
        app = create_app(config, identity, slack, clock=fake.now, hub=hub)
        async with (
            app_lifespan(app),
            httpx.AsyncClient(base_url=ORIGIN, transport=httpx.ASGITransport(app=app)) as http,
        ):
            yield Server(http, config.keys_dir, keys, hub)


@pytest.fixture
async def server(anyio_backend: str, fake: FakeSlack, config: Config) -> AsyncIterator[Server]:
    async with serving(fake, config) as running:
        yield running


@pytest.fixture
async def context(anyio_backend: str, fake: FakeSlack, config: Config) -> AsyncIterator[ToolContext]:
    """What a tool sees, for testing the shared pieces without going through MCP."""
    write_owners(config.owners_dir, OWNERS)
    async with httpx.AsyncClient(transport=fake.transport) as upstream:
        identity = await identify(TOKEN, upstream)
        fake.calls.clear()
        slack = Slack(TOKEN, config.channel, upstream, named=identity.named, icons=config.owners_dir / ICON_MAP)
        yield ToolContext(config, identity, slack, clock=fake.now)
