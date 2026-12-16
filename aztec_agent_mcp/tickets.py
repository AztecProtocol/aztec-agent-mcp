"""Watch tickets, the only thing that authorizes a wait: `w1:<label>:<head ts>:<cursor ts>:<expiry>:<mac>`.

The MAC is HMAC-SHA256, truncated to 128 bits, under a key drawn when the process starts and never stored, over the
channel, the five fields before it and the label's key digest on record. A restart, the label's key rotated or
revoked, and the expiry each refuse every ticket minted before them.
"""

import base64
import hmac
import re
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from aztec_agent_mcp import keys

VERSION = "w1"
# [0-9], never \d: a digit of another script must not read as one.
TS = re.compile(r"[0-9]{10,}\.[0-9]{6}")
EXPIRY = re.compile(r"[0-9]{1,12}")
# 16 bytes as unpadded base64url; compared as text, so only the one encoding the minter wrote passes.
MAC = re.compile(r"[A-Za-z0-9_-]{22}")


@dataclass(frozen=True)
class Ticket:
    label: str
    head: str
    # The head's latest_reply in the read that minted the ticket, or the head's ts when it had none.
    cursor: str
    expiry: int


class Unavailable(Exception):
    """A key file could not be read now, so whether a ticket still holds is not known."""


class Tickets:
    def __init__(self, channel: str, keys_dir: Path, lifetime: int, wall: Callable[[], float] = time.time) -> None:
        self._key = secrets.token_bytes(32)
        self._channel = channel
        self._keys_dir = keys_dir
        self._lifetime = lifetime
        self._wall = wall

    def _mac(self, fields: tuple[str, ...], digest: str) -> str:
        message = "\0".join(("wake-v1", self._channel, *fields, digest)).encode()
        return base64.urlsafe_b64encode(hmac.digest(self._key, message, "sha256")[:16]).rstrip(b"=").decode()

    def mint(self, label: str, digest: str, cursors: Mapping[str, str]) -> dict[str, str]:
        """A ticket for each head ts in `cursors`, keyed by it, at the cursor it maps to; none at all unless the
        label's key file still holds `digest`, the one that authenticated the request."""
        try:
            if keys.digest(self._keys_dir, label) != digest:
                return {}
        except (OSError, ValueError):
            return {}
        expiry = str(int(self._wall()) + self._lifetime)
        tickets = {}
        for head, cursor in cursors.items():
            if TS.fullmatch(head) and TS.fullmatch(cursor):
                fields = (VERSION, label, head, cursor, expiry)
                tickets[head] = ":".join((*fields, self._mac(fields, digest)))
        return tickets

    def verify(self, ticket: object) -> Ticket | None:
        """The ticket's fields when this process minted it, it has not expired, and its label's key file still holds
        the digest it was minted under; None for anything else. Raises Unavailable when the key file cannot be read
        now, which says nothing about the ticket."""
        if not isinstance(ticket, str):
            return None
        parts = ticket.split(":")
        if len(parts) != 6:
            return None
        version, label, head, cursor, expiry, mac = parts
        shaped = (
            version == VERSION
            and keys.LABEL.fullmatch(label)
            and TS.fullmatch(head)
            and TS.fullmatch(cursor)
            and EXPIRY.fullmatch(expiry)
            and MAC.fullmatch(mac)
        )
        if not shaped or int(expiry) <= self._wall():
            return None
        try:
            digest = keys.digest(self._keys_dir, label)
        except (IsADirectoryError, NotADirectoryError, ValueError):
            # No usable key on record: the path is not a key file, or the file does not decode.
            return None
        except OSError as error:
            raise Unavailable from error
        if digest is None or not hmac.compare_digest(self._mac(tuple(parts[:5]), digest), mac):
            return None
        return Ticket(label, head, cursor, int(expiry))
