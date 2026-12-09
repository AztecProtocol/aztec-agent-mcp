"""Install the root kit: `python3 -IB - <payload> <kit> <commit>`, this file on stdin. Root unpacks no tree: it reads
four named regular members, checks the reviewed digest, and renames a full dir in place."""

import gzip
import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
import tempfile
from typing import NoReturn

NAMES = ("kit_extract.py", "relctl.py", "sync_keys.py", "verify.py")
BASE = "/opt/aztec-agent-mcp-host/kits"


def refuse(reason: str) -> NoReturn:
    print("RESULT " + json.dumps({"result": "refused", "action": "setup", "reason": reason}))
    sys.exit(1)


def digest(files: dict[str, bytes]) -> str:  # equals `sha256sum <NAMES> | sha256sum`, so a frame can check it too
    listing = "".join(f"{hashlib.sha256(files[name]).hexdigest()}  {name}\n" for name in NAMES)
    return hashlib.sha256(listing.encode()).hexdigest()


def plain(path: str) -> bytes:
    with open(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
        return f.read()


payload, kit, commit = sys.argv[1:4]
files: dict[str, bytes] = {}
try:
    with gzip.open(payload) as stream:
        raw = stream.read(2**20 + 1)
    if len(raw) > 2**20:
        refuse("payload is over 1 MiB uncompressed")
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:  # "r:": nothing nested decompresses past the cap
        for member in tar.getmembers():
            if member.name in NAMES:
                unusual = member.name in files or not member.isreg() or member.issparse() or member.size > 2**18
                if unusual or (reader := tar.extractfile(member)) is None:  # checked first: a link is never followed
                    refuse(f"kit member {member.name} is not one plain file under 256 KiB")
                files[member.name] = reader.read()
except Exception:  # gzip, zlib and tar errors alike; refuse() exits through SystemExit
    refuse("the payload is not a readable gzip tar")
if set(files) != set(NAMES) or digest(files) != kit:
    refuse("the payload's kit files are not the reviewed ones")
os.makedirs(BASE, mode=0o755, exist_ok=True)
if not os.path.lexists(target := os.path.join(BASE, kit)):
    fresh = tempfile.mkdtemp(dir=BASE, prefix=".new-")
    try:
        os.chmod(fresh, 0o755)  # noqa: S103 -- the kit is root-owned and world-readable, like /usr
        for name, data in (*files.items(), ("COMMIT", f"{commit}\n".encode())):  # COMMIT is provenance, outside K
            with open(os.path.join(fresh, name), "xb") as f:  # O_EXCL: never follows or reuses an existing entry
                f.write(data)
                os.fchmod(f.fileno(), 0o644)
        os.rename(fresh, target)
    except OSError:
        shutil.rmtree(fresh, ignore_errors=True)  # a lost rename race is judged below, like any kit already there
try:  # a real directory whose four files, none a link, hash to the reviewed digest; anything else is refused
    ours = not os.path.islink(target) and digest({n: plain(os.path.join(target, n)) for n in NAMES}) == kit
except OSError:
    ours = False
if not ours:
    refuse(f"kits/{kit} is not the reviewed kit")
