"""Issue or revoke a dedicated bearer credential for one developer or agent."""

import argparse
import hashlib
import hmac
import os
import re
import secrets
import sys
from pathlib import Path

LABEL = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
SECRET = re.compile(r"[A-Za-z0-9_-]{43}")


def digest(directory: Path, label: str) -> str | None:
    """The key digest on record for a label that already matched LABEL, read now; None when it has none."""
    try:
        return (directory / label).read_text().strip()
    except FileNotFoundError:
        return None


def authenticated_label(header: str, directory: Path) -> tuple[str, str] | None:
    """The label of a valid bearer key, and the digest on record it matched."""
    scheme, _, token = header.partition(" ")
    label, _, secret = token.partition(".")
    if scheme.lower() != "bearer" or not LABEL.fullmatch(label) or not SECRET.fullmatch(secret):
        return None
    expected = digest(directory, label)
    if expected is None:
        return None
    return (label, expected) if hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest(), expected) else None


def issue(directory: Path, label: str) -> str:
    if not LABEL.fullmatch(label):
        raise ValueError("Invalid label")
    secret = secrets.token_urlsafe(32)
    directory.mkdir(mode=0o755, parents=True, exist_ok=True)
    with (directory / label).open("x") as record:
        record.write(hashlib.sha256(secret.encode()).hexdigest() + "\n")
        os.fchmod(record.fileno(), 0o644)
    return f"{label}.{secret}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("issue", "revoke"))
    parser.add_argument("label", help="e.g. ci-agent")
    args = parser.parse_args()
    if not LABEL.fullmatch(args.label):
        parser.error("Use 1 to 48 lowercase letters, digits, underscores or hyphens, starting with a letter or digit.")
    directory = Path("/etc/aztec-agent-mcp/keys")
    try:
        if args.action == "issue":
            print(issue(directory, args.label))
        else:
            (directory / args.label).unlink()
    except FileExistsError:
        sys.exit("Label already exists. Use a fresh label, or revoke the old credential first.")
    except FileNotFoundError:
        sys.exit("No such credential.")
