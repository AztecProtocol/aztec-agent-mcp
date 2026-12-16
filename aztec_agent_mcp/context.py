"""What every tool shares: the deployment's settings, this app's identity, the Slack client and per-label locks."""

import asyncio
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from aztec_agent_mcp import links
from aztec_agent_mcp.config import Config
from aztec_agent_mcp.owners import Owner, owner
from aztec_agent_mcp.slack import Identity, Slack
from aztec_agent_mcp.tickets import Tickets


@dataclass
class ToolContext:
    config: Config
    identity: Identity
    slack: Slack
    clock: Callable[[], float] = time.time
    # Present only when the config turns wake on.
    minter: Tickets | None = None
    # One writer per label at a time, so a check-then-post (a duplicate head, a second hand) cannot race itself.
    # Enough because one process serves the channel.
    locks: defaultdict[str, asyncio.Lock] = field(default_factory=lambda: defaultdict(asyncio.Lock))

    def owner(self, label: str) -> Owner | None:
        return owner(self.config.owners_dir, label)

    def permalink(self, ts: str, thread_ts: str | None = None) -> str:
        return links.permalink(self.identity.workspace, self.config.channel, ts, thread_ts).value


def caller(context: Context[Any, Any]) -> str:
    """The label of the key that authenticated this request."""
    request = context.request_context.request
    if request is None:
        raise ToolError("Tools are served over HTTP only.")
    label: str = request.state.agent_label
    return label


def caller_digest(context: Context[Any, Any]) -> str:
    """The digest on record that the key of this request matched when it arrived."""
    request = context.request_context.request
    if request is None:
        raise ToolError("Tools are served over HTTP only.")
    digest: str = request.state.agent_digest
    return digest
