"""deploy/verify.py against a fake MCP server on a Unix socket, with stub systemd, ss, /proc, SSM and Slack."""

import asyncio
import dataclasses
import http.server
import json
import shutil
import socketserver
import sys
import tempfile
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from http.client import HTTPMessage
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.request import Request

import pytest

from aztec_agent_mcp.config import Config
from aztec_agent_mcp.wake import WAKE
from deploy import verify
from dev.fake_slack import FakeSlack
from tests.conftest import serving
from tests.test_wake import Exchange, scope, until

KEY = "commission.fake-commission-secret-0001"
TOKEN = "xoxb-fake-token-secret-0002"
PID = 4321
HOSTNAME = "staging.example.org"
ROOT = "/srv/aztec-agent-mcp-staging"
SCOPES = "channels:history,chat:write"
ARGV = ["--env", "staging", "--other", "unix:/run/aztec-agent-mcp/app.sock", "--production-channel", "C0CQ5LPDJ5V"]
# ss can name one holder twice on a line; the second line is production's listener.
SS = (
    "u_str LISTEN 0 4096 /run/aztec-agent-mcp-staging/app.sock 1001 * 0 "
    f'users:(("python",pid={PID},fd=3),("systemd",pid=1,fd=61),("python",pid={PID},fd=3))\n'
    "u_str LISTEN 0 4096 /run/aztec-agent-mcp/app.sock 1002 * 0 "
    'users:(("python",pid=777,fd=3),("systemd",pid=1,fd=60))\n'
)
INET = 'tcp LISTEN 0 4096 127.0.0.53%lo:53 0.0.0.0:* users:(("systemd-resolve",pid=500,fd=14))\n'


class FakeMCP(socketserver.ThreadingUnixStreamServer):
    def __init__(self, path: Path, key: str, tools: set[str]) -> None:
        self.key, self.tools, self.warmup, self.wake = key, tools, 0, False
        self.troubles: list[int] = []  # what /mcp?wake answers first, one per request
        self.words, self.store = dict(verify.WORDS), "no-store"  # how the wait words its 400 and 429
        self.seen: list[tuple[dict[str, str], dict[str, Any]]] = []
        self.waits: list[tuple[dict[str, str], dict[str, Any]]] = []
        super().__init__(str(path), Handler)
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()

    def handle_error(self, request: Any, client_address: Any) -> None:  # a client may hang up once it has the headers
        if not isinstance(sys.exc_info()[1], (BrokenPipeError, ConnectionResetError)):
            super().handle_error(request, client_address)


class Handler(http.server.BaseHTTPRequestHandler):
    """503 while warming up, then 401 without the server's bearer; otherwise a stateless MCP server. With `wake` on,
    `/mcp?wake` refuses an empty ticket list from the public host with 400, as the app does, before any bearer;
    `troubles` come first. Its 400 and 429 carry `words` and `Cache-Control: <store>`."""

    server: FakeMCP

    def log_message(self, *_: Any) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/mcp?wake":
            self.server.waits.append((dict(self.headers), body))
            if self.server.troubles:
                return self.answer(self.server.troubles.pop(0))
            plain = self.headers["Host"] == HOSTNAME and self.headers["Content-Type"] == "application/json"
            if self.server.wake:
                return self.answer(400 if plain and "Origin" not in self.headers and body == {"tickets": []} else 418)
        else:
            self.server.seen.append((dict(self.headers), body))
        if self.server.warmup:
            self.server.warmup -= 1
            self.reply(503)
        elif self.headers["Authorization"] != "Bearer " + self.server.key:
            self.reply(401)
        elif "id" not in body:
            self.reply(202)
        else:
            result = {
                "initialize": {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "fake"}},
                "tools/list": {"tools": [{"name": name} for name in sorted(self.server.tools)]},
                "tools/call": {"content": [{"type": "text", "text": "{}"}], "isError": False},
            }[body["method"]]
            self.reply(200, {"jsonrpc": "2.0", "id": body["id"], "result": result}, body["method"] == "initialize")

    def answer(self, status: int) -> None:
        data = self.server.words.get(status, b"")
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        if self.server.store:
            self.send_header("Cache-Control", self.server.store)
        self.end_headers()
        self.wfile.write(data)

    def reply(self, status: int, payload: object = None, session: bool = False) -> None:
        data = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if session:
            self.send_header("Mcp-Session-Id", "session-1")
        self.end_headers()
        self.wfile.write(data)


class ReadTimeoutError(TimeoutError):
    """As botocore raises a read timeout: with a `response` attribute that is None."""

    response = None


class ClientError(Exception):
    """botocore's shape: the message may carry anything."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.response = {"Error": {"Code": "AccessDeniedException", "Message": message}}


@dataclass
class World:
    fs: Path
    staging: FakeMCP
    production: FakeMCP
    parameters: list[dict[str, str]]
    error: Exception | None = None
    ss: str = SS
    scopes: str | list[str] = SCOPES  # a list sends one header field per item
    history: dict[str, Any] = field(default_factory=lambda: {"ok": False, "error": "not_in_channel"})
    ssm_calls: list[dict[str, Any]] = field(default_factory=list)
    output: str = ""

    def host(self) -> verify.Host:
        return verify.Host(self.fs, self.run, self.client, self.urlopen)

    def run(self, argv: list[str]) -> str:
        return {
            "/usr/bin/systemctl is-active aztec-agent-mcp-staging.socket": "active\n",
            "/usr/bin/systemctl show -p MainPID --value aztec-agent-mcp-staging.service": f"{PID}\n",
            "/usr/bin/ss -Hlxp": self.ss,
            "/usr/bin/ss -Hltunp": INET,
        }[" ".join(argv)]

    def client(self, service: str, **config: str) -> "World":  # the world doubles as the SSM client
        assert (service, config) == ("ssm", {"region_name": "eu-west-2"})
        return self

    def get_paginator(self, name: str) -> "World":
        assert name == "get_parameters_by_path"
        return self

    def paginate(self, **kwargs: Any) -> Iterator[dict[str, Any]]:
        self.ssm_calls.append(kwargs)
        if self.error:
            raise self.error
        yield {"Parameters": self.parameters[:1]}
        yield {"Parameters": self.parameters[1:]}

    def urlopen(self, request: Request, timeout: float) -> SimpleNamespace:
        assert request.get_header("Authorization") == "Bearer " + TOKEN
        if request.full_url == "https://slack.com/api/auth.test":
            granted = HTTPMessage()
            for value in [self.scopes] if isinstance(self.scopes, str) else self.scopes:
                granted["x-oauth-scopes"] = value
            return SimpleNamespace(status=200, headers=granted, read=lambda _: b"{}")
        assert request.full_url == "https://slack.com/api/conversations.history?channel=C0CQ5LPDJ5V&limit=1"
        return SimpleNamespace(status=200, headers={}, read=lambda _: json.dumps(self.history).encode())


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    # AF_UNIX paths stop near 104 bytes, so verify reads tmp_path through a short link.
    short = Path(tempfile.mkdtemp(prefix="verify-", dir="/tmp"))
    (fs := short / "fs").symlink_to(tmp_path)
    cfg = tmp_path / "etc/aztec-agent-mcp-staging"
    (cfg / "keys").mkdir(parents=True)
    (cfg / "config.toml").write_text(f'public_origin = "https://{HOSTNAME}"\nchannel = "C0CRSD5JM3J"\n')
    (cfg / "keys/commission").write_text("a" * 64 + "\n")
    (cfg / "slack-bot-token").write_text(TOKEN + "\n")
    (tmp_path / "etc/aztec-agent-mcp/keys").mkdir(parents=True)
    (tmp_path / "etc/aztec-agent-mcp/keys/alice").write_text("b" * 64 + "\n")
    (tools := tmp_path / ROOT[1:] / "releases/0123abc/aztec_agent_mcp/tools").mkdir(parents=True)
    (tmp_path / ROOT[1:] / "current").symlink_to("releases/0123abc")
    for name in ("__init__", "read_messages", "send_message", "whoami"):
        (tools / f"{name}.py").touch()
    (proc := tmp_path / f"proc/{PID}").mkdir(parents=True)
    (proc / "exe").symlink_to("/usr/bin/python3.12")
    (proc / "cwd").symlink_to(f"{ROOT}/releases/0123abc")
    (proc / "cmdline").write_bytes(f"{ROOT}/current/venv/bin/python\0-m\0aztec_agent_mcp\0".encode())
    for unit in ("aztec-agent-mcp-staging", "aztec-agent-mcp"):
        (tmp_path / "run" / unit).mkdir(parents=True)
    staging = FakeMCP(fs / "run/aztec-agent-mcp-staging/app.sock", KEY, {"read_messages", "whoami"})
    production = FakeMCP(fs / "run/aztec-agent-mcp/app.sock", "commission.production-only", set())
    prefix = "/aztec-agent-mcp-staging/client-keys/"
    parameters = [{"Name": prefix + "alice", "Value": "alice.x"}, {"Name": prefix + "commission", "Value": KEY}]
    yield World(fs, staging, production, parameters)
    for server in (staging, production):
        server.shutdown()
        server.server_close()
    shutil.rmtree(short)


def commission(world: World, capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, list[dict[str, Any]]]:
    code = verify.main([*(argv or ["--phase", "local"]), *ARGV], world.host())
    out, err = capsys.readouterr()
    world.output += out + err
    assert out.splitlines()[-1].startswith("CHECKS ")
    checks: list[dict[str, Any]] = json.loads(out.splitlines()[-1].removeprefix("CHECKS "))
    return code, checks


def serve_waits(world: World) -> None:
    config = world.fs / "etc/aztec-agent-mcp-staging/config.toml"
    config.write_text(config.read_text() + "wake = true\n")
    world.staging.wake = True


def serves_no_waits(world: World) -> None:
    serve_waits(world)
    world.staging.wake = False


def gateway_words(world: World) -> None:
    serve_waits(world)
    world.staging.words = {}


def cacheable(world: World) -> None:
    serve_waits(world)
    world.staging.store = "max-age=60"


@pytest.mark.parametrize(
    ("scopes", "names", "wake"),
    [
        ("chat:write,channels:history", "off", 401),
        ("channels:history, chat:write", "off", 400),
        ("chat:write.customize,channels:history,chat:write", "on", 401),
        (["channels:history", "chat:write,\tchat:write.customize"], "on", 400),
    ],
)
def test_a_healthy_staging_release_passes_every_local_check(
    world: World, capsys: pytest.CaptureFixture[str], scopes: str | list[str], names: str, wake: int
) -> None:
    world.scopes = scopes
    if wake == 400:
        serve_waits(world)
    for env in ("aztec-agent-mcp", "aztec-agent-mcp-staging"):  # a mirror's temporary file is never a digest
        (world.fs / "etc" / env / "keys/.tmp0").write_text("")
    code, checks = commission(world, capsys)
    assert code == 0, checks
    assert [check["name"] for check in checks] == ["ready", "mcp", "separation", "token"]
    assert checks[0]["detail"].startswith(f"anonymous 401, wait {wake}; PID {PID} ")
    assert [(headers.get("Authorization"), body) for headers, body in world.staging.waits] == [(None, {"tickets": []})]
    assert "['channels:history', 'chat:write'" in checks[-1]["detail"]
    assert f"sender names {names};" in checks[-1]["detail"]
    path = "/aztec-agent-mcp-staging/client-keys"
    assert world.ssm_calls == [{"Path": path, "Recursive": False, "WithDecryption": True}]
    bearer = "Bearer " + KEY
    calls = [(headers.get("Authorization"), body["method"]) for headers, body in world.staging.seen]
    assert calls == [(None, "initialize")] + [
        (bearer, method) for method in ("initialize", "notifications/initialized", "tools/list", "tools/call")
    ]
    assert {headers["Host"] for headers, _ in world.staging.seen} == {HOSTNAME}
    session = {(headers["MCP-Protocol-Version"], headers["Mcp-Session-Id"]) for headers, _ in world.staging.seen[2:]}
    assert session == {("2025-11-25", "session-1")}
    assert [headers["Authorization"] for headers, _ in world.production.seen] == [bearer]
    assert KEY not in world.output and TOKEN not in world.output


def repoint(world: World) -> None:
    """`current` names another release than the one the process was started from."""
    (world.fs / ROOT[1:] / "current").unlink()
    (world.fs / ROOT[1:] / "current").symlink_to("releases/fedcba")


@pytest.mark.parametrize(
    ("breaks", "failed", "detail"),
    [
        pytest.param(
            lambda w: w.parameters.pop(), "mcp", "no /aztec-agent-mcp-staging/client-keys/commission", id="key"
        ),
        pytest.param(lambda w: w.staging.tools.add("send_message"), "mcp", "1 unexpected", id="send-message-while-off"),
        pytest.param(lambda w: w.staging.tools.remove("whoami"), "mcp", "lacks ['whoami']", id="tool-missing"),
        pytest.param(lambda w: setattr(w.production, "key", KEY), "separation", "HTTP 200", id="cross-key-accepted"),
        pytest.param(
            lambda w: (w.fs / "etc/aztec-agent-mcp/keys/copy").write_text("a" * 64), "separation", "1 key", id="shared"
        ),
        pytest.param(lambda w: setattr(w, "scopes", "chat:write"), "token", "['chat:write']", id="required-missing"),
        pytest.param(lambda w: setattr(w, "scopes", SCOPES + ",reactions:read"), "token", "1 unexpected", id="extra"),
        pytest.param(
            lambda w: setattr(w, "scopes", SCOPES + ",chat:write.customized"), "token", "1 unexpected", id="near-miss"
        ),
        pytest.param(
            lambda w: setattr(w, "scopes", SCOPES + ",\u00a0chat:write.customize"), "token", "1 unexpected", id="nbsp"
        ),
        pytest.param(lambda w: setattr(w, "scopes", [SCOPES, "reactions:read"]), "token", "1 unexpected", id="field-2"),
        pytest.param(lambda w: setattr(w, "history", {"ok": True}), "token", "answered ok", id="production-readable"),
        pytest.param(lambda w: setattr(w, "ss", SS.replace("pid=1,", "pid=2,", 1)), "ready", "PID 1", id="holders"),
        pytest.param(repoint, "ready", "does not run fedcba", id="current-moved-without-a-restart"),
        pytest.param(
            lambda w: setattr(w.staging, "wake", True), "ready", "HTTP 400, expected 401", id="waits-when-off"
        ),
        pytest.param(serves_no_waits, "ready", "HTTP 401, expected 400 or 429", id="no-waits-when-on"),
        pytest.param(lambda w: w.staging.troubles.append(429), "ready", "HTTP 429, expected 401", id="busy-when-off"),
        pytest.param(gateway_words, "ready", "HTTP 400 not in the wait's own words", id="gateway-400"),
        pytest.param(cacheable, "ready", "HTTP 400 not in the wait's own words", id="cacheable-400"),
    ],
)
def test_a_broken_invariant_fails_its_check_and_stops_the_run(
    world: World, capsys: pytest.CaptureFixture[str], breaks: Callable[[World], object], failed: str, detail: str
) -> None:
    breaks(world)
    code, checks = commission(world, capsys)
    assert code == 1
    assert [check["name"] for check in checks if not check["ok"]] == [checks[-1]["name"]] == [failed]
    assert detail in checks[-1]["detail"]


@pytest.mark.parametrize(("troubles", "got"), [([503, 502], 400), ([429], 429)])
def test_the_wait_probe_rides_out_passing_trouble_and_takes_full_body_readers_as_served(
    world: World, capsys: pytest.CaptureFixture[str], troubles: list[int], got: int
) -> None:
    serve_waits(world)
    world.staging.troubles = list(troubles)
    code, checks = commission(world, capsys)
    assert (code, checks[0]["detail"].split(";")[0]) == (0, f"anonymous 401, wait {got}")
    assert len(world.staging.waits) == len(troubles) + (got == 400)


def test_the_anonymous_probe_waits_out_a_restart(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    sock = world.fs / "run/aztec-agent-mcp-staging/app.sock"
    sock.rename(sock.with_suffix(".away"))  # the path is missing, then the app answers 503, then 401
    threading.Timer(0.3, sock.with_suffix(".away").rename, (sock,)).start()
    world.staging.warmup = 1
    code, checks = commission(world, capsys)
    assert (code, checks[0]["name"], checks[0]["ok"]) == (0, "ready", True)
    assert [(headers.get("Authorization"), body["method"]) for headers, body in world.staging.seen[:2]] == [
        (None, "initialize")
    ] * 2
    assert checks[0]["ms"] >= 300


def test_secrets_never_reach_the_output(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    world.error = ClientError(f"denied while reading {KEY}")
    code, checks = commission(world, capsys)
    assert (code, checks[-1]["name"], checks[-1]["detail"]) == (1, "mcp", "AccessDeniedException")
    world.error = ReadTimeoutError("Read timeout on endpoint URL")
    code, checks = commission(world, capsys)
    assert (code, checks[-1]["name"], checks[-1]["detail"]) == (1, "mcp", "ReadTimeoutError")
    world.error, world.history = None, {"ok": True, "messages": []}
    code, checks = commission(world, capsys)
    assert (code, checks[-1]["name"]) == (1, "token")
    assert KEY not in world.output and TOKEN not in world.output


@pytest.mark.parametrize(
    ("on", "answers", "shown"),
    [
        (False, [401], "and to /mcp?wake 401"),
        (True, [ConnectionResetError(), 502, 400], "and to /mcp?wake 400"),  # Caddy through its restart
        (True, [429], "and to /mcp?wake 429"),
        (False, [400], "HTTP 400, expected 401"),
        (False, [429], "HTTP 429, expected 401"),
        (True, [503, 401], "HTTP 401, expected 400 or 429"),
        (True, [(400, b"", "no-store")], "HTTP 400 not in the wait's own words"),  # a gateway's own 400
        (True, [(429, verify.WORDS[429] + b" ", "no-store")], "HTTP 429 not in the wait's own words"),
        (True, [(429, verify.WORDS[429], "")], "HTTP 429 not in the wait's own words"),
        (True, [(400, verify.WORDS[400], "no-store", "17")], "HTTP 400 not in the wait's own words"),  # cut short
        (True, [(400, verify.WORDS[400], "no-store", None)], "HTTP 400 not in the wait's own words"),  # re-framed
        (True, [(429, verify.WORDS[429], "no-store", None)], "HTTP 429 not in the wait's own words"),
    ],
)
def test_the_public_phase_wants_401_for_an_anonymous_post_and_the_wait_the_config_serves(
    world: World,
    capsys: pytest.CaptureFixture[str],
    on: bool,
    answers: list[int | Exception | tuple[int, bytes, str] | tuple[int, bytes, str, str | None]],
    shown: str,
) -> None:
    sent: list[Request] = []
    closed: list[int] = []

    def urlopen(request: Request, timeout: float) -> SimpleNamespace:
        sent.append(request)
        if request.full_url.endswith("?wake"):
            if isinstance(answer := answers.pop(0), Exception):
                raise answer
            status, words, store, *length = (
                answer if isinstance(answer, tuple) else (answer, verify.WORDS.get(answer, b""), "no-store")
            )

            def read(n: int) -> bytes:  # a body is read only where it can pass the check
                assert on and status in verify.WORDS, f"HTTP {status} read"
                return words[:n]

            declared = length[0] if length else str(len(words))
            headers = {"Cache-Control": store} | ({} if declared is None else {"Content-Length": declared})
            return SimpleNamespace(status=status, headers=headers, read=read, close=lambda: closed.append(status))
        return SimpleNamespace(status=401 if len(sent) > 1 else 502)  # Caddy before and after its certificate

    if on:
        serve_waits(world)
    tries, ok = len(answers), shown.startswith("and to")
    answered = sum(not isinstance(answer, Exception) for answer in answers)
    world.urlopen = urlopen  # type: ignore[method-assign]
    result, checks = commission(world, capsys, "--phase", "public")
    assert (result, [(check["name"], check["ok"]) for check in checks], answers) == (1 - ok, [("public", ok)], [])
    assert len(closed) == answered
    assert shown in checks[0]["detail"]
    assert [request.full_url for request in sent] == [f"https://{HOSTNAME}/mcp"] * 2 + [
        f"{sent[0].full_url}?wake"
    ] * tries
    assert (sent[-1].data, sent[-1].get_header("Content-type")) == (b'{"tickets": []}', "application/json")
    assert not any(request.has_header("Authorization") or request.has_header("Origin") for request in sent)


@pytest.mark.parametrize(("wake", "full", "status"), [(True, False, 400), (True, True, 429), (False, False, 401)])
async def test_the_real_app_answers_the_wait_probe_as_verify_takes_it(
    anyio_backend: str, fake: FakeSlack, config: Config, wake: bool, full: bool, status: int
) -> None:
    stalled = [Exchange(b'{"tick', stall=True) for _ in range(int(WAKE["body_readers"]) * full)]
    async with serving(fake, dataclasses.replace(config, wake=wake)) as server:
        hub = server.hub
        held = [asyncio.ensure_future(hub.serve(scope(content_length="40"), e.receive, e.send)) for e in stalled if hub]
        await until(lambda: hub is None or hub._readers == len(stalled))  # every body reader held, when full
        host = config.public_origin.removeprefix("https://")  # as verify sends it, from the config
        answer = await server.http.post("/mcp?wake", content=verify.TICKETLESS, headers={"Host": host, **verify.JSON})
        assert verify.wait_answer(answer.status_code, answer.headers, answer.content[:64]) == status
    await asyncio.gather(*held)  # the hub's close ended them
