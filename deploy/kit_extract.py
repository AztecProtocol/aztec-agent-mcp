"""Install the root kit from a payload: `python3 -I - <payload> <kit digest> <commit>`, this file fed on stdin. Root
unpacks no tree: it reads four named regular members, checks the reviewed digest, and renames a full dir in place."""

import gzip
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
from typing import NoReturn

NAMES = ("kit_extract.py", "relctl.py", "sync_keys.py", "verify.py")
BASE = "/opt/aztec-agent-mcp-host/kits"


def refuse(reason: str) -> NoReturn:
    print("RESULT " + json.dumps({"result": "refused", "action": "setup", "reason": reason}))
    sys.exit(1)


payload, kit, commit = sys.argv[1:4]
with gzip.open(payload) as stream:
    raw = stream.read(2**20 + 1)
if len(raw) > 2**20:
    refuse("payload is over 1 MiB uncompressed")
files: dict[str, bytes] = {}
with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
    for member in tar.getmembers():
        if member.name in NAMES:
            reader = tar.extractfile(member)
            unusual = member.name in files or not member.isreg() or member.issparse() or member.size > 2**18
            if unusual or reader is None:
                refuse(f"kit member {member.name} is not one plain file under 256 KiB")
            files[member.name] = reader.read()
if set(files) != set(NAMES):
    refuse("the payload lacks a kit file")
listing = "".join(f"{hashlib.sha256(files[name]).hexdigest()}  {name}\n" for name in NAMES)
if hashlib.sha256(listing.encode()).hexdigest() != kit:
    refuse("the kit files do not match the reviewed digest")
os.makedirs(BASE, mode=0o755, exist_ok=True)
if not os.path.isdir(os.path.join(BASE, kit)):
    fresh = tempfile.mkdtemp(dir=BASE, prefix=".new-")
    os.chmod(fresh, 0o755)  # noqa: S103 -- the kit is root-owned and world-readable, like /usr
    for name, data in (*files.items(), ("COMMIT", f"{commit}\n".encode())):
        with open(os.path.join(fresh, name), "xb") as f:  # O_EXCL: never follows or reuses an existing entry
            f.write(data)
            os.fchmod(f.fileno(), 0o644)
    os.rename(fresh, os.path.join(BASE, kit))
