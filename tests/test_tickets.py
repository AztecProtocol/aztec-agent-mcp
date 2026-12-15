"""Watch tickets: minted only under the digest that authenticated the request, refused once anything they bind moves."""

import secrets
from pathlib import Path

import pytest

from aztec_agent_mcp.keys import digest, issue
from aztec_agent_mcp.tickets import Ticket, Tickets
from tests.conftest import CHANNEL
from tests.support import HOSTILE, NOT_ONE_LINE

HEAD = "1796746000.000001"
REPLY = "1796746100.000002"
NOW = 1_796_746_200.0
LIFETIME = 4 * 3600


class Wall:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def keys_dir(tmp_path: Path) -> Path:
    for label in ("alice", "bob"):
        issue(tmp_path, label)
    return tmp_path


def minted(tickets: Tickets, keys_dir: Path, label: str = "alice", cursor: str = REPLY) -> str:
    on_record = digest(keys_dir, label)
    assert on_record is not None
    return tickets.mint(label, on_record, {HEAD: cursor})[HEAD]


def test_a_ticket_carries_its_fields_and_a_128_bit_mac(keys_dir: Path) -> None:
    tickets = Tickets(CHANNEL, keys_dir, LIFETIME, Wall())
    ticket = minted(tickets, keys_dir)
    assert ticket.startswith(f"w1:alice:{HEAD}:{REPLY}:{int(NOW) + LIFETIME}:")
    assert len(ticket.rpartition(":")[2]) == 22 and ticket.isascii()
    assert tickets.verify(ticket) == Ticket("alice", HEAD, REPLY, int(NOW) + LIFETIME)


def test_no_ticket_unless_the_key_file_still_holds_the_digest_that_authenticated(keys_dir: Path) -> None:
    tickets = Tickets(CHANNEL, keys_dir, LIFETIME, Wall())
    assert tickets.mint("alice", "0" * 64, {HEAD: REPLY}) == {}
    assert tickets.mint("carol", "0" * 64, {HEAD: REPLY}) == {}
    on_record = digest(keys_dir, "alice")
    assert on_record is not None
    assert tickets.mint("alice", on_record, {HEAD: "not-a-ts", "1796746000.1": REPLY}) == {}
    (keys_dir / "alice").unlink()
    (keys_dir / "alice").mkdir()
    assert tickets.mint("alice", on_record, {HEAD: REPLY}) == {}


def test_a_ticket_expires_after_four_hours(keys_dir: Path) -> None:
    wall = Wall()
    tickets = Tickets(CHANNEL, keys_dir, LIFETIME, wall)
    ticket = minted(tickets, keys_dir)
    wall.now += LIFETIME - 1
    assert tickets.verify(ticket) is not None
    wall.now += 1
    assert tickets.verify(ticket) is None


def test_a_rotated_or_removed_key_refuses_its_labels_tickets_and_no_other(keys_dir: Path) -> None:
    tickets = Tickets(CHANNEL, keys_dir, LIFETIME, Wall())
    alice, bob = minted(tickets, keys_dir), minted(tickets, keys_dir, "bob")
    (keys_dir / "alice").unlink()
    assert tickets.verify(alice) is None
    issue(keys_dir, "alice")
    assert tickets.verify(alice) is None
    assert tickets.verify(bob) is not None
    (keys_dir / "bob").unlink()
    (keys_dir / "bob").mkdir()
    assert tickets.verify(bob) is None


def test_a_ticket_binds_its_process_and_channel(keys_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ticket = minted(Tickets(CHANNEL, keys_dir, LIFETIME, Wall()), keys_dir)
    assert Tickets(CHANNEL, keys_dir, LIFETIME, Wall()).verify(ticket) is None
    monkeypatch.setattr(secrets, "token_bytes", lambda n: b"k" * n)
    shared = minted(Tickets(CHANNEL, keys_dir, LIFETIME, Wall()), keys_dir)
    assert Tickets(CHANNEL, keys_dir, LIFETIME, Wall()).verify(shared) is not None
    assert Tickets("C0CRSD5JM3J", keys_dir, LIFETIME, Wall()).verify(shared) is None


def altered(ticket: str) -> list[str]:
    version, label, head, cursor, expiry, mac = ticket.split(":")
    # The last base64url character of 16 bytes carries 2 bits, so the next one decodes to the same bytes.
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    last = alphabet[alphabet.index(mac[-1]) + 1]
    return [
        ":".join(fields)
        for fields in [
            ("w2", label, head, cursor, expiry, mac),
            (version, "bob", head, cursor, expiry, mac),
            (version, label, "1796746000.000002", cursor, expiry, mac),
            (version, label, head, "1796746300.000001", expiry, mac),
            (version, label, head, cursor, str(int(expiry) + 1), mac),
            (version, label, head, cursor, "0" + expiry, mac),
            (version, label, head, cursor, expiry, mac[:-1] + last),
            (version, label, head, cursor, expiry, "A" * 22),
            (version, label, head, cursor, expiry, mac + "A"),
            (version, label, head, cursor, expiry, mac + "=="),
            (version, label, head.replace("1", "\u0661"), cursor, expiry, mac),
            (version, label, head, cursor.replace("1", "\uff11"), expiry, mac),
            (version, label, head, cursor, expiry.replace("1", "\u00b9"), mac),
            (version, label.upper(), head, cursor, expiry, mac),
            (version, label, head, cursor, expiry, mac, ""),
            (version, label, head, cursor, expiry),
        ]
    ]


def test_a_forged_or_altered_ticket_is_refused(keys_dir: Path) -> None:
    tickets = Tickets(CHANNEL, keys_dir, LIFETIME, Wall())
    ticket = minted(tickets, keys_dir)
    for forged in [*altered(ticket), ticket + "\n", " " + ticket, ticket.replace(":", "\u2236")]:
        assert tickets.verify(forged) is None, forged


@pytest.mark.parametrize("value", [HOSTILE, *NOT_ONE_LINE, "", None, 1, ["w1"], {"w1": 1}, b"w1:alice", 1.5, True])
def test_anything_but_a_minted_ticket_is_refused(keys_dir: Path, value: object) -> None:
    assert Tickets(CHANNEL, keys_dir, LIFETIME, Wall()).verify(value) is None
