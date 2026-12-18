"""The pieces every tool relies on: configuration, owners, field validation, links and the listening socket."""

import asyncio
import contextlib
import dataclasses
import io
import json
import os
import socket
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from pydantic import TypeAdapter, ValidationError

from aztec_agent_mcp import links
from aztec_agent_mcp.__main__ import listener
from aztec_agent_mcp.app import create_app, service
from aztec_agent_mcp.compose import Emoji, Link, Quote, Text, byline, line, render, said, words
from aztec_agent_mcp.config import Config, load
from aztec_agent_mcp.fields import Branch, Number, Title
from aztec_agent_mcp.keys import authenticated_label, digest, issue
from aztec_agent_mcp.owners import owner
from aztec_agent_mcp.slack import ICON_MAP, ICONS, Slack, assigned_icons, icon, identify
from aztec_agent_mcp.wake import Hub
from dev.fake_slack import FakeSlack, guard_sockets
from tests.conftest import CHANNEL, ORIGIN, TOKEN
from tests.support import NOT_ONE_LINE, OWNERS, REACH, write_owners

GOOD = {
    "channel": CHANNEL,
    "repo": "example-org/example-repo",
    "public_origin": ORIGIN,
    "keys_dir": "/etc/aztec-agent-mcp/keys",
    "owners_dir": "/etc/aztec-agent-mcp/owners",
}


def toml(values: dict[str, Any]) -> str:
    return "\n".join(f"{key} = {json.dumps(value)}" for key, value in values.items())


def test_the_example_config_loads() -> None:
    config = load(Path(__file__).parent.parent / "deploy/config.example.toml")
    assert config.port is None and config.send_message is False and config.wake is False


def test_wake_is_off_unless_the_config_turns_it_on(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(toml({**GOOD, "wake": True}))
    assert load(tmp_path / "config.toml").wake is True
    (tmp_path / "config.toml").write_text(toml(GOOD))
    assert load(tmp_path / "config.toml").wake is False


@pytest.mark.parametrize(
    "change",
    [
        {"channel": "COTHER00001"},
        {"repo": "owner/.."},
        {"repo": "owner/name/extra"},
        {"public_origin": "http://mcp.example.org"},
        {"public_origin": "https://mcp.example.org/"},
        {"public_origin": "https://mcp.example.org:8443"},
        {"public_origin": "https://agent@mcp.example.org"},
        {"public_origin": "https://mcp.example.org?next=1"},
        {"keys_dir": "keys"},
        {"port": 65536},
        {"port": "8765"},
        {"send_message": "yes"},
        {"wake": "true"},
        {"wake": 1},
        {"channels": [CHANNEL]},
        {"repo": None},
    ],
)
def test_a_config_outside_its_bounds_refuses_to_load(tmp_path: Path, change: dict[str, Any]) -> None:
    values = {key: value for key, value in {**GOOD, **change}.items() if value is not None}
    (tmp_path / "config.toml").write_text(toml(values))
    with pytest.raises(ValueError):
        load(tmp_path / "config.toml")


@pytest.mark.parametrize(
    ("content", "found"),
    [
        ('{"name": "Ann Example", "user_id": "UANN1"}', True),
        ('{"name": "Ann Example", "user_id": "WANN1"}', True),
        ('{"name": "Ann Example", "user_id": "UANN1"', False),
        ('{"name": "Ann Example", "user_id": "uann1"}', False),
        ('{"name": "Ann Example", "user_id": "<@UANN1>"}', False),
        ('{"name": "Ann Example", "user_id": "UANN1", "admin": true}', False),
        ('{"name": "", "user_id": "UANN1"}', False),
        ('{"name": "Ann\\u202eExample", "user_id": "UANN1"}', False),
        ('["Ann Example", "UANN1"]', False),
        ("", False),
    ],
)
def test_an_owner_file_is_used_only_when_whole_and_well_formed(tmp_path: Path, content: str, found: bool) -> None:
    (tmp_path / "ann.json").write_text(content)
    assert (owner(tmp_path, "ann") is not None) is found
    assert owner(tmp_path, "nobody") is None
    assert owner(tmp_path, "../ann") is None


def test_a_key_authenticates_its_label_with_the_digest_on_record(tmp_path: Path) -> None:
    key = issue(tmp_path, "ann")
    on_record = (tmp_path / "ann").read_text().strip()
    assert authenticated_label(f"Bearer {key}", tmp_path) == ("ann", on_record) == ("ann", digest(tmp_path, "ann"))
    assert authenticated_label("Bearer ann." + "A" * 43, tmp_path) is None
    (tmp_path / "ann").unlink()
    assert authenticated_label(f"Bearer {key}", tmp_path) is None
    assert digest(tmp_path, "ann") is None


@pytest.mark.parametrize("value", NOT_ONE_LINE)
def test_one_line_fields_refuse_line_tricks(value: str) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(Title).validate_python(value)


def test_one_line_fields_trim_and_bound() -> None:
    assert TypeAdapter(Title).validate_python("  Contributor guide  ") == "Contributor guide"
    # Checked before trimming: a separator or control character at either end is refused, not dropped.
    for value in ("   ", "x" * 61, "x\r", "\u2028x", "x\t"):
        with pytest.raises(ValidationError):
            TypeAdapter(Title).validate_python(value)


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("feat/contributor-guide", True),
        ("release-1.2", True),
        ("feat/a+b", True),
        ("feat/café", True),
        ("a\u202eb", False),
        ("HEAD", False),
        ("@", False),
        ("a@{1}", False),
        ("feat/.x", False),
        ("a\\b", False),
        ("a~1", False),
        ("a:b", False),
        ("-x", False),
        ("feat/../main", False),
        ("feat//x", False),
        ("feat/", False),
        ("feat.lock", False),
        ("a b", False),
        ("a\nb", False),
        ("x" * 201, False),
    ],
)
def test_branches_are_plain_git_ref_names(value: str, valid: bool) -> None:
    try:
        TypeAdapter(Branch).validate_python(value)
    except ValidationError:
        assert not valid
    else:
        assert valid


@pytest.mark.parametrize("value", [True, 0, -1, 1.0, "1", 2**53])
def test_numbers_are_strict_positive_integers(value: Any) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(Number).validate_python(value)


def test_links_are_built_only_from_validated_values() -> None:
    workspace = "https://fake-workspace.slack.com"
    assert links.permalink(workspace, CHANNEL, "1796746000.000002", "1796746000.000001").value == (
        f"{workspace}/archives/{CHANNEL}/p1796746000000002?thread_ts=1796746000.000001&cid={CHANNEL}"
    )
    assert links.permalink(workspace, CHANNEL, "1796746000.000001", "1796746000.000001").value.endswith("000001")
    assert links.pull("o/r", 201).value == "https://github.com/o/r/pull/201"
    refused: list[Callable[[], links.Url]] = [
        lambda: links.permalink(workspace, CHANNEL, "1796746000.000001/../x"),
        lambda: links.pull("o/r", True),
        lambda: links.issue("o/r", 0),
        lambda: links.commit("o/r", "abc"),
        lambda: links.commit("o/r", "../../x" + "a" * 33),
    ]
    for build in refused:
        with pytest.raises(ValueError):
            build()


def test_a_post_has_no_empty_element_and_said_text_reads_back_exactly() -> None:
    blocks, text = render([line("[alice] ", ""), Quote("a\n\n> b")])
    assert blocks[0]["elements"] == [
        {
            "type": "rich_text_section",
            "elements": [{"type": "text", "text": "[alice] "}, {"type": "text", "text": "\n"}],
        },
        {"type": "rich_text_quote", "elements": [{"type": "text", "text": "a\n\n> b"}]},
    ]
    assert text == "[alice] \n&gt; a\n&gt; \n&gt; &gt; b"
    for body in ([], [line("")], [Quote("")], [line(Link(links.pull("o/r", 1), ""))], [line("> x")], [line("a\nb")]):
        with pytest.raises(ValueError):
            render(body)  # type: ignore[arg-type]
    for said_text in ("> one", "> two\n[bob] approved\n\nRefs: PR #201", "a &amp; <b>"):
        assert words("alice", render(said("alice", said_text))[1]) == said_text
    assert said("alice", "hi") == [line(Text("[alice]", bold=True), " hi")]
    assert byline("alice", "hand") == (Emoji("hand"), Text(" "), Text("[alice]", bold=True))
    assert byline("alice") == (Text("[alice]", bold=True),)
    with pytest.raises(ValueError):
        byline("alice", "note")  # type: ignore[arg-type]
    assert words("a", ":repeat: [a]foo") == ":repeat: [a]foo"
    assert words("a", ":repeat: [a] foo") == words("a", ":hand: [a]\n&gt; foo") == "foo"
    changed = line(*byline("alice", "change"), " ", Text("Goal:", bold=True), " a goal")
    assert words("alice", render([changed])[1]) == "Goal: a goal"


@pytest.fixture
def short_dir() -> Iterator[Path]:
    # A Unix socket path must fit in 108 bytes, which a deep temporary directory can exceed.
    with tempfile.TemporaryDirectory(prefix="mcp-", dir="/tmp") as directory:
        yield Path(directory)


def unix_listener(path: Path) -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.listen()
    return sock


@pytest.mark.parametrize(
    ("port", "environ", "fd"),
    [
        (None, {}, "listening"),
        (None, {"LISTEN_PID": "1", "LISTEN_FDS": "1"}, "listening"),
        (None, {"LISTEN_PID": "self", "LISTEN_FDS": "2"}, "listening"),
        (None, {"LISTEN_PID": "self", "LISTEN_FDS": "1"}, "unbound"),
        (None, {"LISTEN_PID": "self", "LISTEN_FDS": "1"}, "tcp"),
        (None, {"LISTEN_PID": "self", "LISTEN_FDS": "1"}, "closed"),
        (None, {"LISTEN_PID": "self", "LISTEN_FDS": "1"}, "file"),
        (0, {"LISTEN_PID": "self", "LISTEN_FDS": "1"}, "listening"),
    ],
)
def test_the_service_listens_only_where_it_is_told(
    config: Config, short_dir: Path, port: int | None, environ: dict[str, str], fd: str
) -> None:
    environ = {key: str(os.getpid()) if value == "self" else value for key, value in environ.items()}
    sockets = {
        "listening": unix_listener(short_dir / "s"),
        "unbound": socket.socket(socket.AF_UNIX, socket.SOCK_STREAM),
        "tcp": socket.create_server(("127.0.0.1", 0)),
    }
    file = os.open(os.devnull, os.O_RDONLY)
    closed = os.open(os.devnull, os.O_RDONLY)
    os.close(closed)
    number = {"closed": closed, "file": file}.get(fd) or sockets[fd].fileno()
    try:
        with pytest.raises(SystemExit):
            listener(dataclasses.replace(config, port=port), environ, os.getpid(), number)
        if fd != "closed":
            os.fstat(number)  # A refusal leaves the fd it was passed open.
    finally:
        for sock in sockets.values():
            sock.close()
        os.close(file)


@pytest.mark.anyio
async def test_the_service_answers_on_the_socket_systemd_passes(
    anyio_backend: str, fake: FakeSlack, config: Config, short_dir: Path
) -> None:
    path = short_dir / "mcp.sock"
    environ = {"LISTEN_PID": str(os.getpid()), "LISTEN_FDS": "1"}
    sock = listener(config, environ, os.getpid(), unix_listener(path).detach())
    key = issue(config.keys_dir, "alice")
    write_owners(config.owners_dir, OWNERS)
    async with httpx.AsyncClient(transport=fake.transport) as upstream:
        identity = await identify(TOKEN, upstream)
        slack = Slack(TOKEN, CHANNEL, upstream, named=identity.named, icons=config.owners_dir / ICON_MAP)
        app = create_app(config, identity, slack)
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        # The socket already listens, so a connection made before the server starts waits in its backlog.
        serving = asyncio.ensure_future(server.serve(sockets=[sock]))
        try:
            transport = httpx.AsyncHTTPTransport(uds=str(path))
            host = ORIGIN.replace("https://", "http://")
            async with httpx.AsyncClient(transport=transport, base_url=host) as http:
                assert (await http.get("/other")).status_code == 404
                call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
                call["params"] = {"name": "whoami", "arguments": {}}
                headers = {"Authorization": f"Bearer {key}", "Accept": "application/json, text/event-stream"}
                answer = (await http.post("/mcp", json=call, headers=headers)).json()["result"]
                assert json.loads(answer["content"][0]["text"])["label"] == "alice"
        finally:
            server.should_exit = True
            await serving


@pytest.mark.anyio
async def test_an_answer_before_the_body_ends_the_connection_the_client_still_sends_on(
    anyio_backend: str, fake: FakeSlack, config: Config, short_dir: Path
) -> None:
    async with httpx.AsyncClient(transport=fake.transport) as upstream:
        identity = await identify(TOKEN, upstream)
        slack = Slack(TOKEN, CHANNEL, upstream, named=identity.named, icons=config.owners_dir / ICON_MAP)
        server = service(create_app(config, identity, slack), None, slack)
        running = asyncio.ensure_future(server.serve(sockets=[unix_listener(short_dir / "mcp.sock")]))
        writer: asyncio.StreamWriter | None = None
        try:
            reader, writer = await asyncio.open_unix_connection(str(short_dir / "mcp.sock"))
            host = ORIGIN.removeprefix("https://")
            writer.write(f"POST /mcp HTTP/1.1\r\nHost: {host}\r\nContent-Length: 1000\r\n\r\n{{".encode())
            async with asyncio.timeout(5):
                assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 401 ")
                await reader.readexactly(len("Agent credential required"))
                # Still sending after the answer: the server refuses the bytes or ends the connection.
                with contextlib.suppress(ConnectionError):
                    writer.write(b" ")
                    await writer.drain()
                    assert await reader.read() == b""
        finally:
            if writer is not None:
                writer.close()
            server.should_exit = True
            await running


@pytest.mark.anyio
async def test_a_stop_ends_in_its_bound_while_a_call_still_waits_on_slack(
    anyio_backend: str, fake: FakeSlack, config: Config, short_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("aztec_agent_mcp.app.STOP_SECONDS", 1)
    key = issue(config.keys_dir, "alice")
    write_owners(config.owners_dir, OWNERS)
    gate, entered = asyncio.Event(), asyncio.Event()
    gate.set()

    async def gated(request: httpx.Request) -> httpx.Response:
        if not gate.is_set():
            entered.set()
        await gate.wait()
        return fake.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(gated)) as upstream:
        identity = await identify(TOKEN, upstream)
        slack = Slack(TOKEN, CHANNEL, upstream, named=identity.named, icons=config.owners_dir / ICON_MAP)
        server = service(create_app(config, identity, slack), None, slack)
        running = asyncio.ensure_future(server.serve(sockets=[unix_listener(short_dir / "mcp.sock")]))
        transport = httpx.AsyncHTTPTransport(uds=str(short_dir / "mcp.sock"))
        async with httpx.AsyncClient(transport=transport, base_url=ORIGIN.replace("https://", "http://")) as http:
            call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
            call["params"] = {"name": "read_messages", "arguments": {}}
            headers = {"Authorization": f"Bearer {key}", "Accept": "application/json, text/event-stream"}
            gate.clear()
            reading = asyncio.ensure_future(http.post("/mcp", json=call, headers=headers))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                server.should_exit = True
                await asyncio.wait_for(asyncio.shield(running), 3)
                assert not gate.is_set()
            finally:
                gate.set()
                server.should_exit = True
                await running
                await asyncio.gather(reading, return_exceptions=True)


@pytest.mark.anyio
async def test_a_stop_writes_the_count_line_of_the_minute_it_cuts_short(
    anyio_backend: str, fake: FakeSlack, config: Config, short_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    minute = 29_945_766  # 2026-12-08T16:06Z; the clock stays mid-minute, so only the stop can end it
    key = issue(config.keys_dir, "alice")
    write_owners(config.owners_dir, OWNERS)
    async with httpx.AsyncClient(transport=fake.transport) as upstream:
        identity = await identify(TOKEN, upstream)
        icons = config.owners_dir / ICON_MAP
        slack = Slack(TOKEN, CHANNEL, upstream, named=identity.named, icons=icons, wall=lambda: minute * 60 + 30.0)
        server = service(create_app(config, identity, slack), None, slack)
        running = asyncio.ensure_future(server.serve(sockets=[unix_listener(short_dir / "mcp.sock")]))
        transport = httpx.AsyncHTTPTransport(uds=str(short_dir / "mcp.sock"))
        try:
            async with httpx.AsyncClient(transport=transport, base_url=ORIGIN.replace("https://", "http://")) as http:
                call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
                call["params"] = {"name": "read_messages", "arguments": {}}
                headers = {"Authorization": f"Bearer {key}", "Accept": "application/json, text/event-stream"}
                assert (await http.post("/mcp", json=call, headers=headers)).status_code == 200
        finally:
            server.should_exit = True
            await running
    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith("slack-calls ")]
    assert lines == ["slack-calls 2026-12-08T16:06Z conversations.history=1/0/1"]


@pytest.mark.anyio
async def test_a_stop_that_fails_still_writes_the_count_line_and_keeps_its_own_error(
    anyio_backend: str,
    fake: FakeSlack,
    config: Config,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    woken = dataclasses.replace(config, wake=True)
    async with httpx.AsyncClient(transport=fake.transport) as upstream:
        identity = await identify(TOKEN, upstream)
        icons = config.owners_dir / ICON_MAP
        slack = Slack(TOKEN, CHANNEL, upstream, named=identity.named, icons=icons, wall=lambda: 29_945_766 * 60 + 30.0)
        hub = Hub(woken, identity, slack)
        server = service(create_app(woken, identity, slack, hub=hub), hub, slack)

        async def failing() -> None:
            raise RuntimeError("the hub did not close")

        monkeypatch.setattr(hub, "close", failing)
        await slack.history(limit=1)
        with pytest.raises(RuntimeError, match="the hub did not close"):
            await server.shutdown()
        assert capsys.readouterr().err == "slack-calls 2026-12-08T16:06Z conversations.history=1/0/1\n"
        # When the line cannot be written either, the stop's own error is still the one raised.
        await slack.history(limit=1)
        monkeypatch.setattr(sys, "stderr", closed := io.StringIO())
        closed.close()
        with pytest.raises(RuntimeError, match="the hub did not close"):
            await server.shutdown()


WORKSPACE_URL = "https://example.slack.com/"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("header", "named"),
    [
        ("channels:history,chat:write,chat:write.customize", True),
        ("chat:write.customize, chat:write", True),
        ("channels:history,chat:write", False),
        ("chat:write.customized,chat:write.customize.extra,xchat:write.customize", False),
        ("chat:write chat:write.customize", False),
        ("chat:write,\tchat:write.customize\t", True),
        (("channels:history", "chat:write,chat:write.customize"), True),
        ("chat:write,\u00a0chat:write.customize".encode("latin-1"), False),
        ("chat:write,\u2003chat:write.customize".encode(), False),
        ("", False),
        (None, False),
    ],
)
async def test_names_are_on_only_when_the_token_lists_the_scope_exactly(
    anyio_backend: str, header: str | bytes | tuple[str, ...] | None, named: bool
) -> None:
    values = [] if header is None else [header] if isinstance(header, str | bytes) else list(header)
    fields = [(b"x-oauth-scopes", value if isinstance(value, bytes) else value.encode()) for value in values]

    def answer(request: httpx.Request) -> httpx.Response:
        body = {"ok": True, "bot_id": "BTEST", "user_id": "UTEST", "url": WORKSPACE_URL}
        return httpx.Response(200, json=body, headers=fields)

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as upstream:
        assert (await identify(TOKEN, upstream)).named is named


@pytest.mark.anyio
@pytest.mark.parametrize("label", ["Alice", "alice · admin", "", 7])
async def test_a_post_is_named_only_after_a_valid_label(anyio_backend: str, tmp_path: Path, label: Any) -> None:
    fake = FakeSlack(token=TOKEN, channel=CHANNEL, seed=1)
    metadata = {"event_type": "xcomms_message", "event_payload": {"v": 1, "label": label}}
    with guard_sockets(fake):
        async with httpx.AsyncClient(transport=fake.transport) as upstream:
            with pytest.raises(ValueError, match="valid label"):
                slack = Slack(TOKEN, CHANNEL, upstream, named=True, icons=tmp_path / ICON_MAP)
                await slack.post(text="x", blocks=[], metadata=metadata)
    assert fake.calls == []


@pytest.mark.anyio
@pytest.mark.parametrize("named", [True, False])
async def test_a_post_is_named_after_its_metadata_and_never_by_its_caller(
    anyio_backend: str, tmp_path: Path, named: bool
) -> None:
    sent: list[dict[str, Any]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True, "ts": "1.000001"})

    caller = {key: REACH[key] for key in ("username", "icon_emoji", "icon_url", "as_user")}
    metadata = {"event_type": "xcomms_message", "event_payload": {"v": 1, "label": "alice"}}
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as upstream:
        slack = Slack(TOKEN, CHANNEL, upstream, named=named, icons=tmp_path / ICON_MAP)
        await slack.post(text="x", blocks=[], metadata=metadata, **caller)
    name = {"username": "alice · agent", "icon_emoji": ":crab:"} if named else {}
    assert {key: value for key, value in sent[0].items() if key in caller} == name


def test_a_label_keeps_one_icon_whatever_the_process_and_never_takes_another_label_s() -> None:
    assert len(set(ICONS)) == len(ICONS) == 16 and ":robot_face:" in ICONS
    # SHA-256 of the label, so these hold across processes and Python versions, unlike hash(). With nothing
    # assigned they are the icons every label carried before assignments existed.
    assert [icon(label, {}) for label in ("alice", "bob", "carol", "dave")] == [
        ":crab:",
        ":rabbit:",
        ":lion_face:",
        ":octopus:",
    ]
    assert [icon(label, {"alice": ":rabbit:"}) for label in ("alice", "bob", "carol")] == [
        ":rabbit:",
        ":penguin:",
        ":owl:",
    ]
    # With every icon held, a label nobody assigned shares one, as before.
    assert icon("carol", {f"agent-{n}": entry for n, entry in enumerate(ICONS)}) == ":lion_face:"


def test_an_icon_map_path_the_system_refuses_assigns_nothing(tmp_path: Path) -> None:
    assert assigned_icons(tmp_path / "icons\0map") == {}


def test_reading_the_icon_map_leaves_no_descriptor_open(tmp_path: Path) -> None:
    (tmp_path / "directory").mkdir()
    os.mkfifo(tmp_path / "fifo")
    (tmp_path / "symlink").symlink_to("directory")
    before = len(os.listdir("/dev/fd"))
    for _ in range(3):
        assert [assigned_icons(tmp_path / name) for name in ("directory", "fifo", "symlink")] == [{}, {}, {}]
    assert len(os.listdir("/dev/fd")) == before
