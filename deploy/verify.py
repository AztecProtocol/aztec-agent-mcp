"""Commission one environment's running release, as root under `python3 -I`; the last line is `CHECKS <json>`."""

import argparse
import functools
import http.client
import importlib
import json
import signal
import socket
import subprocess
import time
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, NamedTuple
from urllib.request import HTTPSHandler, OpenerDirector, Request

REQUIRED = {"channels:history", "chat:write"}  # the staging token holds all of these, and nothing outside ALLOWED
ALLOWED = REQUIRED | {"chat:write.customize"}  # the last lets the service name each post's sender after its label
INIT = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "commissioning", "version": "1"}}
JSON = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


class Failed(Exception): ...


def need(ok: object, detail: str) -> None:  # a detail never holds a value that a process or a server chose
    if not ok:
        raise Failed(detail)


class Host(NamedTuple):
    fs: Path  # /etc, /srv, /run and /proc are read under this root
    run: Callable[[list[str]], str]  # argv to stdout; a non-zero exit raises
    client: Callable[..., Any]  # boto3.client
    urlopen: Callable[..., Any]  # an opener's open(request, timeout=): HTTPS only, following no redirect


class UnixHTTP(http.client.HTTPConnection):
    def connect(self) -> None:  # self.host holds the socket path
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.host)


def checks(args: argparse.Namespace, host: Host) -> Iterator[str]:
    yield "ready" if args.phase == "local" else "public"
    production = args.env == "production"
    stem, unit = "aztec-agent-mcp" + ("" if production else "-staging"), f"aztec-agent-mcp-{args.env}"
    cfg, root, sock, auth = host.fs / "etc" / stem, f"/srv/{stem}", f"/run/{stem}/app.sock", dict[str, str]()
    config = tomllib.loads((cfg / ("release.toml" if production else "config.toml")).read_text())  # legacy: config.toml
    end = time.monotonic() + 55  # CHECKS prints before 60 s
    hostname = config["public_origin"].removeprefix("https://")
    # A wait with no ticket: refused as malformed where the config serves waits, unauthenticated where it does not.
    wake, ticketless = (400 if config.get("wake") is True else 401), json.dumps({"tickets": []}).encode()

    def post(path: str, body: bytes, headers: dict[str, str], target: str = "", timeout: float = 20) -> Any:
        kind, _, where = (target or "unix:" + sock).partition(":")
        address = str(host.fs / where.lstrip("/")) if kind == "unix" else where
        conn = (UnixHTTP if kind == "unix" else http.client.HTTPConnection)(address, timeout=timeout)
        conn.request("POST", path, body, {"Host": hostname, **JSON, **headers})
        response = conn.getresponse()  # never follows a redirect
        return response.status, response.headers, response.read(2**20)

    def rpc(method: str, params: Any, headers: dict[str, str], target: str = "", timeout: float = 20) -> Any:
        body = {"jsonrpc": "2.0", "method": method} | ({} if params is None else {"id": 1, "params": params})
        return post("/mcp", json.dumps(body).encode(), headers, target, timeout)

    def call(method: str, params: Any = None) -> Any:
        status, headers, data = rpc(method, params, auth)
        need(status == (202 if params is None else 200), f"{method}: HTTP {status}")
        auth.update({"Mcp-Session-Id": headers["mcp-session-id"]} if "mcp-session-id" in headers else {})
        return None if params is None else json.loads(data)["result"]

    def until_401(attempt: Callable[[float], int], last: object = "none") -> None:  # through a restart or new cert
        while (left := end - time.monotonic()) > 0:
            try:
                if (last := attempt(left)) == 401:
                    return
            except (OSError, http.client.HTTPException) as exc:
                last = type(exc).__name__
            time.sleep(min(0.5, left))
        raise Failed(f"no anonymous 401 before the deadline; last answer {last}")

    if args.phase == "public":  # anonymous only: no key ever crosses Caddy
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT}).encode()
        until_401(lambda left: host.urlopen(Request(f"https://{hostname}/mcp", body, JSON), timeout=left).status)
        status = host.urlopen(Request(f"https://{hostname}/mcp?wake", ticketless, JSON), timeout=20).status
        need(status == wake, f"POST /mcp?wake: HTTP {status}, expected {wake}")
        yield f"anonymous POST to https://{hostname}/mcp got 401, and to /mcp?wake {wake}"
        return
    need(host.run(["/usr/bin/systemctl", "is-active", unit + ".socket"]).strip() == "active", f"{unit}.socket is down")
    until_401(lambda left: rpc("initialize", INIT, {}, timeout=left)[0])
    need((status := post("/mcp?wake", ticketless, {})[0]) == wake, f"POST /mcp?wake: HTTP {status}, expected {wake}")
    pid = int(host.run(["/usr/bin/systemctl", "show", "-p", "MainPID", "--value", unit + ".service"]) or 0)
    unix = [line for line in host.run(["/usr/bin/ss", "-Hlxp"]).splitlines() if "LISTEN" in line.split()[:2]]
    ours = [line for line in unix if sock in line.split()]  # ss may name one holder twice
    holders = {int(p.split(",")[0]) for p in ours[0].split("pid=")[1:]} if len(ours) == 1 else set()
    need(pid > 0 and holders == {1, pid}, f"{sock} is not held by PID 1 and main PID {pid} alone")
    inet = host.run(["/usr/bin/ss", "-Hltunp"]).splitlines()
    need(not any(f"pid={pid}," in x for x in unix + inet if x != ours[0]), f"main PID {pid} holds another listener")
    proc, venv = host.fs / f"proc/{pid}", f"{root}/current/venv/bin/python"
    need((proc / "exe").readlink() == Path("/usr/bin/python3.12"), f"PID {pid} does not run /usr/bin/python3.12")
    need((proc / "cmdline").read_bytes().split(b"\0")[0] == venv.encode(), f"PID {pid} was not started as {venv}")
    current = Path(root, "releases", (host.fs / root[1:] / "current").readlink().name)
    need((cwd := (proc / "cwd").readlink()) == current, f"PID {pid} does not run {current.name}, the current release")
    yield f"anonymous 401, wake {wake}; PID {pid} runs release {cwd.name} and shares {sock} with PID 1 alone"
    yield "mcp"
    paginator = host.client("ssm", region_name="eu-west-2").get_paginator("get_parameters_by_path")
    pages = paginator.paginate(Path=f"/{stem}/client-keys", Recursive=False, WithDecryption=True)
    keys = [p["Value"] for page in pages for p in page["Parameters"] if p["Name"].endswith("/commission")]
    need(keys, f"no /{stem}/client-keys/commission parameter")
    auth["Authorization"] = "Bearer " + keys[0]
    auth["MCP-Protocol-Version"] = str(call("initialize", INIT)["protocolVersion"])
    call("notifications/initialized")
    tools = (host.fs / root[1:] / "current/aztec_agent_mcp/tools").glob("[!_]*.py")
    want = {path.stem for path in tools} - (set() if config.get("send_message") is True else {"send_message"})
    names = {tool["name"] for tool in call("tools/list", {})["tools"]}
    need(names == want, f"tools/list lacks {sorted(want - names)} and has {len(names - want)} unexpected")
    need(
        not call("tools/call", {"name": "read_messages", "arguments": {"limit": 1}}).get("isError"),
        "read_messages failed",
    )
    yield f"initialize, the release's {len(names)} tools, and read_messages"
    yield "separation"
    other = (args.other if args.env == "staging" else None) or "none"  # production never sends its key
    peer = host.fs / "etc" / ("aztec-agent-mcp" if args.env == "staging" else "aztec-agent-mcp-staging")
    keys = [{p.read_text().strip() for p in (d / "keys").glob("[!.]*") if p.is_file()} for d in (cfg, peer)]
    need(not keys[0] & keys[1], f"{len(keys[0] & keys[1])} key digests are in both environments")
    status = 401 if other == "none" else rpc("initialize", INIT, auth, other)[0]
    need(status == 401, f"{other} answered staging's commission key with HTTP {status}")
    yield f"{len(keys[0])} digests, none shared; " + ("no key sent" if other == "none" else f"{other} refused ours")
    if args.env == "staging":
        yield "token"
        channel, token = args.production_channel, (cfg / "slack-bot-token").read_text().strip()
        bearer = {"Authorization": "Bearer " + token}
        granted = host.urlopen(Request("https://slack.com/api/auth.test", headers=bearer), timeout=20).headers
        scopes = sorted({s.strip(" \t") for s in ",".join(granted.get_all("x-oauth-scopes", [])).split(",")})
        shown = f"{sorted(set(scopes) & ALLOWED)} and {len(set(scopes) - ALLOWED)} unexpected"
        naming = "on" if "chat:write.customize" in scopes else "off"
        need(REQUIRED <= set(scopes) <= ALLOWED, f"token scopes {shown}")  # all of REQUIRED, nothing outside ALLOWED
        url = f"https://slack.com/api/conversations.history?channel={channel}&limit=1"
        error = json.loads(host.urlopen(Request(url, headers=bearer), timeout=20).read(65536)).get("error")
        refused = error in ("not_in_channel", "channel_not_found")
        need(channel and refused, f"{channel} answered {'ok' if error is None else 'another error'}")
        yield f"scopes {shown}, sender names {naming}; production's channel {channel}: {error}"


def main(argv: list[str] | None = None, host: Host | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env", choices=("production", "staging"), required=True)
    parser.add_argument("--phase", choices=("local", "public"), required=True)
    parser.add_argument("--other", choices=("none", "unix:/run/aztec-agent-mcp/app.sock", "tcp:127.0.0.1:8765"))
    parser.add_argument("--production-channel", default="")
    args = parser.parse_args(argv)
    if host is None:  # one wall-clock deadline over every call, retry and read
        signal.alarm(60)
        opener = OpenerDirector()  # HTTPS only, with no redirect, proxy or error handler: every answer comes back as is
        opener.add_handler(HTTPSHandler())
        run = functools.partial(subprocess.check_output, text=True, timeout=20)
        host = Host(Path("/"), run, importlib.import_module("boto3").client, opener.open)  # apt's boto3
    steps, results = checks(args, host), list[dict[str, Any]]()
    for name in steps:  # each check yields its name as it starts, then its detail once it passes
        start = time.monotonic()
        try:
            detail, ok = next(steps), True
        except Exception as exc:  # botocore's ClientError gives its code, never its message
            code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code") or type(exc).__name__
            detail, ok = str(exc) if isinstance(exc, Failed | subprocess.CalledProcessError) else str(code), False
        results.append({"name": name, "ok": ok, "ms": round(1000 * (time.monotonic() - start)), "detail": detail[:200]})
    print("CHECKS " + json.dumps(results, separators=(",", ":")))
    return 0 if all(result["ok"] for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
