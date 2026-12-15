"""Mirror agent key digests, owners and the icon map from Parameter Store into the config dir. Runs as root under -I."""

import argparse
import hashlib
import importlib
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path
from typing import Any

# Copies of aztec_agent_mcp.keys, so root never imports release code; a test pins them equal.
LABEL = re.compile(r"[a-z0-9][a-z0-9_-]{0,47}")
SECRET = re.compile(r"[A-Za-z0-9_-]{43}")
USER_ID = re.compile(r"[UW][A-Z0-9]+")
# Shape and the service's size cap, never the release's icons, which the kit cannot see; the dot is in no label.
MAP, ICON, MAP_MAX = "icons.map", re.compile(r":[a-z0-9_+-]{1,32}:"), 4096


def fetch(ssm: Any, path: str, decrypt: bool) -> dict[str, str]:
    """Every parameter directly under path, by label. Raises on any failed page, before anything is written."""
    pages = ssm.get_paginator("get_parameters_by_path").paginate(Path=path, Recursive=False, WithDecryption=decrypt)
    return {p["Name"].rsplit("/", 1)[1]: p["Value"] for page in pages for p in page["Parameters"]}


def write(path: Path, text: str) -> None:
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=".", delete=False) as f:
        try:
            f.write(text)
            os.fchmod(f.fileno(), 0o644)
            f.close()
            os.replace(f.name, path)
        except BaseException:
            os.unlink(f.name)
            raise


def owner(text: str | bytes) -> dict[str, str] | None:
    """The record if text is exactly {name: 1-80 printable characters, user_id: [UW][A-Z0-9]+}, else None."""
    try:
        record = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or record.keys() != {"name", "user_id"}:
        return None
    name, user_id = record["name"], record["user_id"]
    ok = isinstance(name, str) and 0 < len(name) <= 80 and name.isprintable() and isinstance(user_id, str)
    return record if ok and USER_ID.fullmatch(user_id) else None


def icon_map(text: str) -> str | None:
    """The canonical text of a map of at most 64 labels each to its own shortcode, within MAP_MAX, else None."""
    try:
        table = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(table, dict) or len(table) > 64 or not all(LABEL.fullmatch(label) for label in table):
        return None
    if len({icon for icon in table.values() if isinstance(icon, str) and ICON.fullmatch(icon)}) != len(table):
        return None
    canonical = json.dumps(table, sort_keys=True) + "\n"  # from checked values only: nothing nested reaches it
    return canonical if len(canonical) <= MAP_MAX else None


def refresh(ssm: Any, prefix: str, keys_dir: Path, owners_dir: Path) -> int:
    """Mirror both trees; on a failed read, return 1 with every file untouched."""
    try:
        keys = fetch(ssm, f"{prefix}/client-keys", decrypt=True)
        owners = fetch(ssm, f"{prefix}/owners", decrypt=False)
    except Exception as error:  # a message can quote request data; a code or a class cannot
        code = (getattr(error, "response", None) or {}).get("Error", {}).get("Code") or type(error).__name__
        print(f"sync_keys: read failed: {code}", file=sys.stderr)
        return 1
    # Owners settle before keys, and their files are never deleted: a retired label's file records whom it belonged to.
    accepted: set[str] = set()
    fresh = {label: hashlib.sha256(v.partition(".")[2].encode()).hexdigest() + "\n" for label, v in keys.items()}
    for label, value in (item for item in owners.items() if item[0] != MAP):
        record = owner(value)
        if record is None or not LABEL.fullmatch(label):
            print(f"sync_keys: skipped invalid owner {label!r}", file=sys.stderr)
            continue
        path, text = owners_dir / f"{label}.json", json.dumps(record, sort_keys=True) + "\n"
        current = path.read_bytes() if path.exists() else b""
        if (held := owner(current)) and held["user_id"] != record["user_id"]:
            print(f"sync_keys: refused to reassign owner of {label}; the old owner file is kept", file=sys.stderr)
            continue
        old = keys_dir / label
        if held is None and old.is_file() and old.read_text() != fresh.get(label):
            old.unlink()  # issued before this owner: never theirs, even if its replacement fails to land
        if current != text.encode():
            write(path, text)
        accepted.add(label)
    published: set[str] = set()
    for label, value in keys.items():
        name, _, secret = value.partition(".")
        if name != label or not LABEL.fullmatch(label) or not SECRET.fullmatch(secret):
            print(f"sync_keys: skipped invalid key {label!r}", file=sys.stderr)
        elif label not in accepted and (owners_dir / f"{label}.json").exists():
            print(f"sync_keys: withheld key {label}: its kept owner is not Parameter Store's", file=sys.stderr)
        else:
            write(keys_dir / label, hashlib.sha256(secret.encode()).hexdigest() + "\n")
            published.add(label)
    # A skipped or withheld entry no longer proves its label's holder, so an old digest for it goes too.
    for path in keys_dir.iterdir():
        if LABEL.fullmatch(path.name) and path.name not in published:
            path.unlink(missing_ok=True)
    try:  # last, and on its own: nothing here may change what was settled above, or the exit code
        path, stored = owners_dir / MAP, owners.get(MAP)
        if stored is None:
            path.unlink(missing_ok=True)
        elif (canonical := icon_map(stored)) is None:
            print(f"sync_keys: skipped invalid {MAP}", file=sys.stderr)
        else:  # only a regular file of the same size is read: a FIFO blocks, a symlink is not what the service reads
            found, data = path.lstat() if os.path.lexists(path) else None, canonical.encode()
            if not (found and stat.S_ISREG(found.st_mode) and found.st_size == len(data) and path.read_bytes() == data):
                write(path, canonical)
    except Exception as error:
        print(f"sync_keys: {MAP} not mirrored: {type(error).__name__}", file=sys.stderr)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["refresh"])
    parser.add_argument("--env", required=True, choices=["production", "staging"])
    env = parser.parse_args(argv).env
    suffix = "" if env == "production" else f"-{env}"
    cfg = Path(f"/etc/aztec-agent-mcp{suffix}")
    ssm = importlib.import_module("boto3").client("ssm", region_name="eu-west-2")
    return refresh(ssm, f"/aztec-agent-mcp{suffix}", cfg / "keys", cfg / "owners")


if __name__ == "__main__":
    sys.exit(main())
