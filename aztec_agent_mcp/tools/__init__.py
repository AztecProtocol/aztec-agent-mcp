"""One module per tool, each defining `register(mcp, ctx)`; adding a tool is adding a module here."""

import importlib
import pkgutil
from collections.abc import Callable
from typing import Any

from mcp.server import MCPServer

from aztec_agent_mcp.context import ToolContext


class Tools(MCPServer[Any]):
    """Refuses a second tool under a name already taken, where the SDK would keep the first and only warn."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.names: list[str] = []
        super().__init__(*args, **kwargs)

    def add_tool(self, fn: Callable[..., Any], name: str | None = None, *args: Any, **kwargs: Any) -> None:
        tool = name or fn.__name__
        if tool in self.names:
            raise ValueError(f"two tools named {tool}")
        self.names.append(tool)
        super().add_tool(fn, name, *args, **kwargs)


def register_all(mcp: Tools, ctx: ToolContext) -> None:
    """Each module registers at most one tool, named as the module, so the served list is the module list."""
    for module in pkgutil.iter_modules(__path__):
        before = len(mcp.names)
        importlib.import_module(f"{__name__}.{module.name}").register(mcp, ctx)
        if mcp.names[before:] not in ([], [module.name]):
            raise ValueError(f"tools/{module.name}.py registers {mcp.names[before:]}")
