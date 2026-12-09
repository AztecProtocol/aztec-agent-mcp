"""One module per tool, each defining `register(mcp, ctx)`; adding a tool is adding a module here."""

import importlib
import pkgutil
from typing import Any

from mcp.server import MCPServer

from aztec_agent_mcp.context import ToolContext


def register_all(mcp: MCPServer[Any], ctx: ToolContext) -> None:
    for module in pkgutil.iter_modules(__path__):
        importlib.import_module(f"{__name__}.{module.name}").register(mcp, ctx)
