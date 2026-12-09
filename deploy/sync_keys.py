"""Publish digests to the MCP process. Only the root helper can use Parameter Store."""

import argparse
import hashlib
import os
import secrets
import tempfile
from pathlib import Path

import boto3

from aztec_agent_mcp.keys import LABEL, SECRET

SSM = boto3.client("ssm", region_name="eu-west-2")
ROOT = "/aztec-agent-mcp/client-keys"
DIRECTORY = Path("/etc/aztec-agent-mcp/keys")


def publish(label, credential):
    name, _, secret = credential.partition(".")
    if label != name or not LABEL.fullmatch(label) or not SECRET.fullmatch(secret):
        raise ValueError("Invalid agent credential in Parameter Store")
    with tempfile.NamedTemporaryFile(dir=DIRECTORY, prefix=".", mode="w", delete=False) as f:
        f.write(hashlib.sha256(secret.encode()).hexdigest() + "\n")
        os.fchmod(f.fileno(), 0o644)
    os.replace(f.name, DIRECTORY / label)


def issue(label):
    if not LABEL.fullmatch(label):
        raise ValueError("Invalid agent label")
    credential = f"{label}.{secrets.token_urlsafe(32)}"
    SSM.put_parameter(Name=f"{ROOT}/{label}", Type="SecureString", Value=credential, Overwrite=False)


def refresh():
    seen = set()
    for page in SSM.get_paginator("get_parameters_by_path").paginate(Path=ROOT, Recursive=False, WithDecryption=True):
        for parameter in page["Parameters"]:
            label = parameter["Name"].rsplit("/", 1)[1]
            publish(label, parameter["Value"])
            seen.add(label)
    for path in DIRECTORY.iterdir():
        if LABEL.fullmatch(path.name) and path.name not in seen:
            path.unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("initial", "refresh", "issue"))
    parser.add_argument("labels", nargs="*", help="initial: the labels to seed; issue: one label")
    args = parser.parse_args()
    if invalid := [label for label in args.labels if not LABEL.fullmatch(label)]:
        parser.error(f"Invalid label: {invalid[0]}")
    DIRECTORY.mkdir(mode=0o755, parents=True, exist_ok=True)
    # Without labels nothing is seeded and the marker stays unset, so a later run can still seed.
    if args.action == "initial" and args.labels:
        # A persistent marker prevents a replacement host from reinstating revoked access.
        try:
            SSM.get_parameter(Name="/aztec-agent-mcp/keys-initialized")
        except SSM.exceptions.ParameterNotFound:
            for label in args.labels:
                try:
                    issue(label)
                except SSM.exceptions.ParameterAlreadyExists:
                    pass
            SSM.put_parameter(Name="/aztec-agent-mcp/keys-initialized", Type="String", Value="1", Overwrite=True)
    elif args.action == "issue":
        if len(args.labels) != 1:
            parser.error("issue requires one label")
        issue(args.labels[0])
    refresh()
