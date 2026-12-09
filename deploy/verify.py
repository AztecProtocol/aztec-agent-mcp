"""Check two independent clients through public DNS and TLS without posting to Slack."""

import json
import os
import socket
import sys
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

import boto3

# The deployment's own config: its public origin, and whether send_message is served.
CONFIG = tomllib.loads(Path(sys.argv[1] if len(sys.argv) > 1 else "/etc/aztec-agent-mcp/config.toml").read_text())
URL = CONFIG["public_origin"] + "/mcp"
HOST = URL.split("/")[2]
TOOLS = {path.stem for path in (Path(__file__).parent / "aztec_agent_mcp/tools").glob("[!_]*.py")}
if not CONFIG.get("send_message", False):
    TOOLS.discard("send_message")
ssm = boto3.client("ssm", region_name="eu-west-2")
PARAMETERS = "/aztec-agent-mcp/client-keys"

if os.environ.get("MCP_CHECK_LOOPBACK") == "1":
    resolve = socket.getaddrinfo

    def local_server(host, *args, **kwargs):
        address = "127.0.0.1" if host == HOST else host
        return resolve(address, *args, **kwargs)

    socket.getaddrinfo = local_server


def call(key, method, params):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if key:
        headers["Authorization"] = "Bearer " + key
    request = urllib.request.Request(URL, data=json.dumps(payload).encode(), headers=headers)
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)["result"]


try:
    call(None, "tools/list", {})
except urllib.error.HTTPError as exc:
    if exc.code != 401:
        raise
else:
    raise RuntimeError("Anonymous request succeeded")

# Choose existing keys so routine revocation does not break a replacement host.
agents = []
for page in ssm.get_paginator("get_parameters_by_path").paginate(Path=PARAMETERS, WithDecryption=True):
    agents.extend(p["Value"] for p in page["Parameters"])
if len(agents) < 2:
    raise RuntimeError("Two client keys are required for commissioning")
for key in agents[:2]:
    result = call(
        key,
        "initialize",
        {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "commissioning", "version": "1"}},
    )
    if result["serverInfo"]["name"] != "agents-azteczkvm":
        raise RuntimeError("Unexpected server identity")
    if {tool["name"] for tool in call(key, "tools/list", {})["tools"]} != TOOLS:
        raise RuntimeError("Unexpected tools")
    read = call(key, "tools/call", {"name": "read_messages", "arguments": {}})
    if read.get("isError"):
        raise RuntimeError("Live Slack history read failed")
    result = read.get("structuredContent") or json.loads(read["content"][0]["text"])
    if not isinstance(result.get("messages"), list):
        raise RuntimeError("Live Slack history read failed")
print("Public TLS, anonymous denial, two MCP identities, tools and live Slack reads verified")
