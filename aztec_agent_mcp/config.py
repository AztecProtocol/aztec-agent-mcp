"""Per-deployment settings, read once at start-up from a TOML file on the host."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# Every channel this code may ever serve; a deployment picks exactly one. Adding an id widens the server's reach, so
# tests pin this set as literals.
CHANNELS = frozenset({"C0CQ5LPDJ5V", "C0CRSD5JM3J"})
# GitHub owner and repository names; "." and ".." are refused separately.
REPO = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}")


@dataclass(frozen=True)
class Config:
    channel: str
    repo: str
    public_origin: str
    keys_dir: Path
    owners_dir: Path
    send_message: bool = False
    # Development only: without it the service serves the Unix socket systemd hands it, and nothing else.
    port: int | None = None
    # Serves POST /mcp?wake and mints the watch tickets it takes; off, both are absent and every answer is as before.
    wake: bool = False

    def __post_init__(self) -> None:
        if self.channel not in CHANNELS:
            raise ValueError(f"channel must be one of {sorted(CHANNELS)}")
        if not REPO.fullmatch(self.repo) or self.repo.split("/")[1] in {".", ".."}:
            raise ValueError("repo must be a GitHub owner/name")
        url = urlsplit(self.public_origin)
        if url.scheme != "https" or not url.hostname or self.public_origin != f"https://{url.hostname}":
            raise ValueError("public_origin must be the exact external HTTPS origin, without a trailing slash")
        if not (self.keys_dir.is_absolute() and self.owners_dir.is_absolute()):
            raise ValueError("keys_dir and owners_dir must be absolute paths")
        if self.port is not None and not 0 <= self.port < 65536:
            raise ValueError("port must be between 0 and 65535")


TYPES: dict[str, type] = {
    "channel": str,
    "repo": str,
    "public_origin": str,
    "keys_dir": str,
    "owners_dir": str,
    "send_message": bool,
    "port": int,
    "wake": bool,
}


def load(path: Path) -> Config:
    """Read a config file; an unknown key, a missing required key or a wrong type is an error, not a default."""
    data: dict[str, Any] = tomllib.loads(path.read_text())
    if unknown := set(data) - set(TYPES):
        raise ValueError(f"unknown config keys: {sorted(unknown)}")
    for key, value in data.items():
        if type(value) is not TYPES[key]:
            raise ValueError(f"config key {key} must be a {TYPES[key].__name__}")
    try:
        return Config(**{**data, "keys_dir": Path(data["keys_dir"]), "owners_dir": Path(data["owners_dir"])})
    except (KeyError, TypeError) as missing:
        raise ValueError(f"config is missing a required key: {missing}") from None
