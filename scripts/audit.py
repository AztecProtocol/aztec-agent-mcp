#!/usr/bin/env python3
"""Audit every package uv.lock pins, all groups and platforms, against OSV.

Fails on any known vulnerability not excepted in audit-exceptions.toml, and on a malformed
exceptions file. Needs only uv and Python 3.11+, and the network.
"""

import datetime
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
EXCEPTIONS = ROOT / "audit-exceptions.toml"
MAX_DAYS = 90
# Also keeps an id from being read as another uv option.
VULN_ID = re.compile(r"[A-Z][A-Z0-9]*(?:-[A-Za-z0-9]+)+")


def ignore_flags(text: str, today: datetime.date) -> list[str]:
    """`uv audit` flags for the exceptions in `text` still in force on `today`.

    Raises ValueError unless every entry has exactly an id, a non-empty reason and an
    expiry date no more than MAX_DAYS after `today`.
    """
    document: dict[str, Any] = tomllib.loads(text)
    entries = document.pop("exception", [])
    if document or not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
        raise ValueError("expected only [[exception]] tables")
    flags = []
    for entry in entries:
        if entry.keys() != {"id", "reason", "expires"}:
            raise ValueError(f"an exception needs exactly id, reason and expires, got {sorted(entry)}")
        vuln, reason, expires = entry["id"], entry["reason"], entry["expires"]
        if not isinstance(vuln, str) or not VULN_ID.fullmatch(vuln):
            raise ValueError(f"not a vulnerability id: {vuln!r}")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"{vuln}: the reason is empty")
        # tomllib returns a datetime, a subclass of date, for a date-time.
        if type(expires) is not datetime.date:
            raise ValueError(f"{vuln}: expires must be a date such as 2027-03-31")
        if expires > today + datetime.timedelta(days=MAX_DAYS):
            raise ValueError(f"{vuln}: expires {expires} is more than {MAX_DAYS} days ahead")
        if expires < today:
            print(f"{vuln}: the exception expired on {expires} and no longer applies", file=sys.stderr)
            continue
        flags.append(f"--ignore={vuln}")
    return flags


def main() -> int:
    try:
        flags = ignore_flags(EXCEPTIONS.read_text(), datetime.datetime.now(datetime.UTC).date())
    except ValueError as error:
        print(f"{EXCEPTIONS.name}: {error}", file=sys.stderr)
        return 2
    # uv 0.13 marks the audit command as a preview; the uv version is pinned, so its behaviour is too.
    command = ["uv", "audit", "--locked", "--preview-features", "audit-command", *flags]
    return subprocess.run(command, cwd=ROOT, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
