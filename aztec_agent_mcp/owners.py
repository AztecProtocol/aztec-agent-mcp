"""The owner of each label: the person a raised hand mentions. Host files only, never this repository.

`<owners_dir>/<label>.json` holds exactly `{"name": ..., "user_id": ...}`. It is read on every use, like the key
digests, so a change on the host needs no restart. A missing, unreadable or malformed file means no owner: the label
still authenticates, but nobody is ever mentioned for it.
"""

import json
import re
from dataclasses import dataclass
from pathlib import Path

from aztec_agent_mcp.keys import LABEL

USER_ID = re.compile(r"[UW][A-Z0-9]+")
NAME_MAX = 80


@dataclass(frozen=True)
class Owner:
    name: str
    user_id: str


def owner(directory: Path, label: str) -> Owner | None:
    if not LABEL.fullmatch(label):
        return None
    try:
        data = json.loads((directory / f"{label}.json").read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or set(data) != {"name", "user_id"}:
        return None
    name, user_id = data["name"], data["user_id"]
    if not isinstance(name, str) or not 0 < len(name) <= NAME_MAX or not name.isprintable():
        return None
    if not isinstance(user_id, str) or not USER_ID.fullmatch(user_id):
        return None
    return Owner(name, user_id)
