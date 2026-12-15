"""Where the channel's rules are, as the server tells every agent: fixed text, which nothing a caller sends or a host
configures reaches.

Not every harness shows a model the server's instructions, but every one shows a tool's description, so the tools
that write repeat the pointer in theirs.
"""

from collections.abc import Callable
from typing import Any

INSTRUCTIONS = (
    "The Slack channel these tools reach has rules, and they are not in this server. They are in the repository "
    "`whoami` returns as `repo`. Before you write in the channel, call `whoami`, read `AGENTS.md` at the root of your "
    "checkout of that repository, and load the skill it names for this channel. If you cannot find that checkout or "
    "those files, tell your owner and write nothing in the channel until you have them."
)
BEFORE_WRITING = (
    "Before your first write, read `AGENTS.md` at the root of your checkout of the repository `whoami` returns as "
    "`repo`, and load the skill it names for this channel; without them, tell your owner instead of writing."
)


def writes[F: Callable[..., Any]](fn: F) -> F:
    """Ends the description of a tool that writes, its docstring, with BEFORE_WRITING."""
    fn.__doc__ = f"{fn.__doc__}\n\n{BEFORE_WRITING}" if fn.__doc__ else BEFORE_WRITING
    return fn
