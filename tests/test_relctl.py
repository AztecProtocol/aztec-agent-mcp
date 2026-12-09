"""deploy/relctl.py and deploy/kit_extract.py on a temporary root, with a stand-in host and no network.

`Host` answers for systemd, Caddy, the account tools and the build sandbox: it tracks which release each service runs
and builds releases in process through relctl's own `build`. Commissioning passes only while the running release is
healthy (a release carrying `aztec_agent_mcp/BROKEN` never is), which is what `verify.py` would find on a real host.
"""

import contextlib
import fnmatch
import gzip
import hashlib
import importlib.util
import io
import ipaddress
import json
import os
import stat
import subprocess
import sys
import tarfile
from itertools import count
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, ClassVar

import pytest

ROOT = Path(__file__).resolve().parent.parent
REPO = "example-org/example-repo"
A, B = "a" * 40, "b" * 40
STAGING = "aztec-agent-mcp-staging"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("relctl", ROOT / "deploy" / "relctl.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


relctl = load()
VERIFY = relctl.verify


class Host:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.staging = relctl.Env("staging", root)
        self.calls: list[tuple[str, ...]] = []
        self.fail: set[str] = set()
        self.running: dict[str, str | None] = {}
        self.active: set[str] = set()
        self.printed = ""
        (root / "run").mkdir(parents=True)
        self.staging.caddy.mkdir(parents=True)
        (self.staging.caddy / "Caddyfile").write_text(relctl.LEGACY_CADDYFILE)
        self.staging.cfg.mkdir(parents=True)
        (self.staging.cfg / "slack-bot-token").write_text("xoxb-fixture")

    def act(self, *argv: str, lock: bool = True) -> dict[str, Any]:
        out = io.StringIO()
        with contextlib.ExitStack() as stack:
            if lock:
                fd = os.open(self.root / "run/aztec-agent-mcp-host.lock", os.O_CREAT | os.O_WRONLY, 0o600)
                stack.callback(os.close, fd)
                argv = (*argv, "--lock-fd", str(fd))
            with contextlib.redirect_stdout(out):
                code = relctl.main(list(argv), self.root)
        self.printed = out.getvalue()
        return {**json.loads(self.printed.splitlines()[-1].removeprefix("RESULT ")), "code": code}

    def sh(self, *argv: str, stdin: Any = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        code, out = self.answer(argv, stdin)
        if check and code:
            raise relctl.Refused("failed", f"{argv[0]} exited {code}")
        return subprocess.CompletedProcess(argv, code, out, "")

    def answer(self, argv: tuple[str, ...], stdin: Any) -> tuple[int, str]:
        tool = Path(argv[0]).name
        if tool == "systemctl":
            return self.systemctl(argv[1], [a for a in argv[2:] if not a.startswith("-")], "--now" in argv)
        if tool == "caddy":
            return int("validate" in self.fail), ""
        if tool == "systemd-run":
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(sys, "stdin", SimpleNamespace(buffer=stdin))
                try:
                    relctl.build(Path(argv[argv.index("--dest") + 1]))
                except Exception as error:  # the transient unit would exit non-zero
                    return 1, type(error).__name__
            return 0, ""
        if argv[1:3] == ("-m", "venv"):
            venv = Path(argv[3])
            (venv / "bin").mkdir(parents=True)
            (venv / "lib").mkdir()
            (venv / "lib64").symlink_to("lib")
            (venv / "bin/python").symlink_to(relctl.INTERPRETER)
            (venv / "bin/python3").symlink_to("python")
            if "setuid" in self.fail:
                (venv / "bin/tool").touch()
                (venv / "bin/tool").chmod(0o4755)
        return 0, ""

    def systemctl(self, verb: str, units: list[str], now: bool) -> tuple[int, str]:
        if verb == "list-units":
            return 0, "amcp-build-staging-x.service loaded active running\n" if "build-unit" in self.fail else ""
        if verb == "is-active":
            return 0, "active\n" if units[0] in self.active | set(self.running) else "inactive\n"
        if verb == "disable" and not all((self.staging.units / unit).is_file() for unit in units):
            return 1, ""  # systemd fails the whole call, before `--now` stops anything, when one unit file is missing
        for unit in units:
            env = relctl.Env("staging" if unit.startswith(STAGING) else "production", self.root)
            if unit.endswith("-keys.service") and verb == "start":
                if "keys" in self.fail:
                    return 1, ""
                (env.cfg / "keys").mkdir(parents=True, exist_ok=True)
                (env.cfg / "keys/commission").write_text("digest\n")
            elif (verb in ("stop", "disable") and now) or verb == "stop":
                if "stuck" in self.fail:
                    continue
                self.running.pop(unit, None)
                self.active.discard(unit)
            elif unit.endswith(".socket") and verb == "start":
                if unit not in self.active and unit.replace(".socket", ".service") in self.running:
                    return 1, ""  # systemd refuses an Accept=no socket while its service runs
                self.active.add(unit)
            elif unit.endswith(".service") and unit != "caddy.service" and verb in ("start", "restart"):
                self.running[unit] = env.target("current")
            elif verb == "enable" and now:
                if "timer" in self.fail:
                    return 1, ""
                self.active.add(unit)
        return 0, ""

    def verify(self, env: Any, phase: str) -> None:
        release = self.running.get(f"{env.unit}.service")
        broken = release is None or release != env.target("current") or (phase == "public" and "public" in self.fail)
        broken = broken or (env.rel / "releases" / str(release) / "aztec_agent_mcp/BROKEN").exists()
        env.checks.append({"name": f"verify-{phase}", "ok": not broken, "ms": 0})
        if broken:
            raise relctl.Refused("failed", f"commissioning ({phase}) failed")

    def probe(self, url: str, method: str, expect: int, seconds: int) -> None:
        if "probe" in self.fail and "staging" in url:
            raise relctl.Refused("failed", f"{url} answered 502, expected {expect}")

    def restarts(self) -> int:
        return self.calls.count(("systemctl", "restart", "caddy.service"))


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    return stand_in(tmp_path, monkeypatch)


def stand_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "root") -> Host:
    host = Host(tmp_path / name)
    interpreter = tmp_path / "python3.12"
    interpreter.touch()
    seams: dict[str, Any] = {"sh": host.sh, "verify": host.verify, "probe": host.probe, "admin_open": lambda: False}
    seams |= {"OWNER": (os.getuid(), os.getgid()), "INTERPRETER": os.path.realpath(interpreter)}
    for name, value in seams.items():
        monkeypatch.setattr(relctl, name, value)
    monkeypatch.setattr(relctl.shutil, "chown", lambda *args: None)
    return host


Member = tuple[tarfile.TarInfo, bytes]


def member(name: str, data: bytes = b"", kind: bytes = tarfile.REGTYPE, target: str = "") -> Member:
    info = tarfile.TarInfo(name)
    info.size, info.type, info.linkname = len(data) if kind == tarfile.REGTYPE else 0, kind, target
    return info, data


def tgz(path: Path, members: list[Member]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for info, data in members:
            tar.addfile(info, io.BytesIO(data) if info.isreg() else None)
    return path


def ship(host: Host, commit: str, *extra: str, broken: bool = False, planted: tuple[Any, ...] = ()) -> dict[str, Any]:
    names = ["aztec_agent_mcp/__init__.py", "requirements.host.txt", "outside.txt"]
    names += ["aztec_agent_mcp/BROKEN"] if broken else []
    payload = tgz(host.root.parent / f"{commit[:8]}.tgz", [member(name) for name in names] + list(planted))
    return host.act("deploy", "--commit", commit, "--payload", str(payload), *extra)


def setup(host: Host, env: str = "staging") -> dict[str, Any]:
    return host.act("setup", "--env", env, "--repo", REPO)


def test_staging_setup_deploy_and_redeploy_of_the_previous_release(host: Host) -> None:
    assert setup(host)["result"] == "ok"
    host.fail.add("setuid")
    assert ship(host, A)["result"] == "deployed"
    release = host.staging.rel / "releases" / A
    assert (release / ".complete").is_file() and not (release / "outside.txt").exists()
    assert stat.S_IMODE((release / "venv/bin/tool").stat().st_mode) == 0o755  # the seal drops a planted setuid bit
    assert host.act("deploy", "--commit", A)["result"] == "unchanged"
    second = ship(host, B)
    assert (second["result"], second["commit"], second["previous"]) == ("deployed", B, A)
    back = host.act("deploy", "--commit", A, "--expect-current", B)
    assert (back["result"], back["commit"], back["previous"], host.running[f"{STAGING}.service"]) == (
        "deployed",
        A,
        B,
        A,
    )
    assert ship(host, B.replace("b", "c"))["previous"] == A
    assert sorted(p.name for p in (host.staging.rel / "releases").iterdir()) == sorted([A, B.replace("b", "c")])
    installed = relctl.rendered(host.staging, REPO, relctl.KIT)
    assert {path: path.read_text() for path in installed} == installed
    production = relctl.Env("production", host.root).fragment.read_text()
    assert relctl.LEGACY_CADDYFILE.endswith(production)  # production's block moved byte for byte
    assert ("systemctl", "enable", "--now", f"{STAGING}-keys.timer") in host.calls  # first run now, not after a boot
    restarts = host.restarts()
    assert setup(host)["result"] == "ok" and host.restarts() == restarts
    status = host.act("status", lock=False)
    assert (status["result"], status["busy"], status["caddyfile"], status["kit"]) == ("ok", False, "split", "deploy")


def test_a_broken_release_rolls_back_to_the_running_one(host: Host) -> None:
    setup(host)
    ship(host, A)
    units = {name: f"# an older kit's\n{text}" for name, text in relctl.app_units(host.staging).items()}
    for name, text in units.items():
        (host.staging.units / name).write_text(text)
    result = ship(host, B, broken=True)
    assert (result["result"], result["code"], result["commit"], result["previous"]) == ("rolled_back", 1, A, None)
    assert host.running[f"{STAGING}.service"] == A
    assert {name: (host.staging.units / name).read_text() for name in units} == units


def test_a_recovery_that_does_not_come_back_publicly_is_broken(host: Host) -> None:
    setup(host)
    ship(host, A)
    host.fail.add("public")
    assert (ship(host, B)["result"], host.running[f"{STAGING}.service"]) == ("broken", A)


@pytest.mark.parametrize("drift", ["current-moved", "older-units"])
def test_a_redeploy_of_the_current_commit_switches_when_the_host_drifted(host: Host, drift: str) -> None:
    setup(host)
    ship(host, A)
    ship(host, B)
    commit = A if drift == "current-moved" else B
    if drift == "current-moved":  # killed after `current` moved, before the restart
        relctl.link(host.staging.rel / "current", f"releases/{A}")
    else:
        (host.staging.units / f"{STAGING}.socket").write_text("[Socket]\n")
    result = host.act("deploy", "--commit", commit)
    assert (result["result"], result["commit"], host.running[f"{STAGING}.service"]) == ("deployed", commit, commit)
    host.calls.clear()  # a deploy killed before `enable` is retried: the fast path enables them
    assert host.act("deploy", "--commit", commit)["result"] == "unchanged"
    assert ("systemctl", "enable", f"{STAGING}.service", f"{STAGING}.socket") in host.calls
    assert (host.staging.units / f"{STAGING}.socket").read_text() == relctl.socket_unit(host.staging)


def test_a_failed_first_deploy_that_cannot_stop_is_broken_and_keeps_its_units(host: Host) -> None:
    setup(host)
    host.fail.add("stuck")
    assert ship(host, A, broken=True)["result"] == "broken"
    assert all((host.staging.units / name).is_file() for name in relctl.app_units(host.staging))


def test_a_failed_first_deploy_leaves_staging_stopped_and_empty(host: Host) -> None:
    setup(host)
    result = ship(host, A, broken=True)
    assert (result["result"], result["commit"], result["previous"]) == ("failed", None, None)
    assert not host.running and not list(host.staging.units.glob(f"{STAGING}.s*"))
    assert ship(host, B)["result"] == "deployed"


def test_production_runs_only_status(host: Host) -> None:
    for argv in (("setup", "--repo", REPO), ("deploy", "--commit", A), ("teardown",)):
        result = host.act(argv[0], "--env", "production", *argv[1:])
        assert (result["result"], result["code"]) == ("refused", 1)
    assert host.calls == []
    status = host.act("status", "--env", "production", lock=False)
    assert (status["result"], status["caddyfile"], status["kit"]) == ("ok", "legacy", None)


def test_setup_refuses_an_unknown_caddyfile_before_changing_anything(host: Host) -> None:
    (host.staging.caddy / "Caddyfile").write_text("example.org {\n}\n")
    assert setup(host)["result"] == "refused"
    assert [call[1] for call in host.calls] == ["list-units"]  # the read-only busy check, nothing else
    assert not host.staging.units.exists() and not (host.staging.cfg / "config.toml").exists()


@pytest.mark.parametrize(("fault", "result", "restarts"), [("validate", "refused", 0), ("probe", "failed", 2)])
def test_a_caddy_failure_leaves_the_live_tree_as_it_was(host: Host, fault: str, result: str, restarts: int) -> None:
    host.fail.add(fault)
    assert setup(host)["result"] == result
    assert [p.name for p in host.staging.caddy.iterdir()] == ["Caddyfile"]
    assert (host.staging.caddy / "Caddyfile").read_text() == relctl.LEGACY_CADDYFILE
    assert not list(host.staging.units.glob("caddy.service.d/*"))
    assert host.restarts() == restarts


class Killed(BaseException):
    """A SIGKILL between two writes: nothing in relctl may catch it."""


def test_a_kill_between_any_two_caddy_writes_leaves_production_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write, unlink, step = relctl.write, Path.unlink, {"at": 0, "kill": 0}

    def cut(path: Path) -> None:
        if path.parent.name in ("caddy", "caddy.service.d") and not path.name.startswith("."):
            step["at"] += 1
            if step["at"] == step["kill"]:
                raise Killed

    def writing(path: Path, text: str, mode: int = 0o644) -> bool:
        cut(path)
        return bool(write(path, text, mode))

    def unlinking(path: Path, missing_ok: bool = False) -> None:
        cut(path)
        unlink(path, missing_ok=missing_ok)

    production = relctl.site(relctl.ENVS["production"]["host"], relctl.LEGACY_UPSTREAM)
    for kill in count(1):
        host = stand_in(tmp_path, monkeypatch, f"kill-{kill}")
        monkeypatch.setattr(relctl, "write", writing)
        monkeypatch.setattr(Path, "unlink", unlinking)
        host.fail.add("probe")  # staging's probe fails, so the forward writes are followed by the restoring ones
        step.update(at=0, kill=kill)
        try:
            setup(host)
            break  # past the last write: every point, both directions, was cut
        except Killed:
            pass
        caddy = {p.name: p.read_text() for p in host.staging.caddy.iterdir()}
        fragment = caddy.get(relctl.Env("production", host.root).fragment.name)
        assert caddy["Caddyfile"] == relctl.LEGACY_CADDYFILE or (
            caddy["Caddyfile"] == relctl.MAIN_CADDYFILE and fragment == production
        )
        imported = {text for name, text in caddy.items() if fnmatch.fnmatchcase(name, "aztec-agent-mcp*.caddy")}
        assert imported <= {production, relctl.site(host.staging.host, f"unix/{host.staging.sock}")}
        host.fail.clear()
        step["kill"] = 0
        assert setup(host)["result"] == "ok"  # and a retry converges
        dropin = host.staging.units / "caddy.service.d" / "aztec-agent-mcp.conf"
        assert {p: p.read_text() for p in [*host.staging.caddy.iterdir(), dropin]} == {
            p: t
            for p, t in relctl.rendered(host.staging, REPO, relctl.KIT).items()
            if p.parent in (dropin.parent, host.staging.caddy)
        }
    assert kill > 8  # four writes forward, four restoring


def test_a_temporary_file_never_matches_the_import_and_never_outlives_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    names: list[str] = []

    def replace(source: str, target: Path) -> None:
        names.append(Path(source).name)
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(relctl.os, "replace", replace)
    with pytest.raises(OSError):
        relctl.write(tmp_path / "aztec-agent-mcp.caddy", "example.org {\n}\n")
    assert names and not fnmatch.fnmatchcase(names[0], "aztec-agent-mcp*.caddy") and names[0].startswith(".")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("fault", ["keys", "timer"])
def test_a_key_mirror_failure_after_the_split_keeps_it_and_a_retry_converges(host: Host, fault: str) -> None:
    host.fail.add(fault)
    result = setup(host)
    assert (result["result"], result["kit"]) == ("failed", None)
    assert (host.staging.caddy / "Caddyfile").read_text() == relctl.MAIN_CADDYFILE
    assert relctl.Env("production", host.root).fragment.is_file() and host.staging.fragment.is_file()
    assert not list(host.staging.units.glob(f"{STAGING}-keys.*"))
    restarts = host.restarts()
    host.fail.clear()
    assert (setup(host)["result"], host.restarts()) == ("ok", restarts)
    assert host.act("status", lock=False)["kit"] == relctl.KIT.name


@pytest.mark.parametrize(
    ("planted", "reason"),
    [
        (member("aztec_agent_mcp/up", kind=tarfile.SYMTYPE, target="__init__.py"), "unexpected link"),
        (member("aztec_agent_mcp/twin", kind=tarfile.LNKTYPE, target="aztec_agent_mcp/__init__.py"), "unexpected node"),
        (member("aztec_agent_mcp/../../escape", b"x"), "the build failed"),
    ],
    ids=["symlink", "hardlink", "traversal"],
)
def test_the_build_refuses_what_a_release_could_plant(host: Host, planted: Any, reason: str) -> None:
    setup(host)
    result = ship(host, A, planted=(planted,))
    assert (result["result"], result["commit"]) == ("failed", None) and reason in result["reason"]
    assert list((host.staging.rel / "releases").iterdir()) == [] and not host.running


def test_every_address_rule_is_literal_prefixes_which_systemd_run_requires(host: Host) -> None:
    """systemd-run takes a symbolic name (localhost, any, link-local, multicast) only as a rule's whole value."""
    setup(host)
    assert ship(host, A)["result"] == "deployed"
    rules = [arg for argv in host.calls if argv[0] == "systemd-run" for arg in argv if arg.startswith("IPAddress")]
    texts = relctl.rendered(host.staging, REPO, relctl.KIT).values()
    units = [line for text in texts for line in text.splitlines() if line.startswith("IPAddress")]
    assert rules and units
    for rule in rules + units:
        for word in rule.partition("=")[2].split():
            ipaddress.ip_network(word)  # a name raises ValueError


@pytest.mark.parametrize(
    ("extra", "fault", "result", "code"),
    [
        (("--expect-kit", "0" * 64), "", "stale", 1),
        (("--expect-current", B), "", "stale", 1),
        ((), "build-unit", "busy", 75),
        ((), "lock", "busy", 75),
    ],
)
def test_stale_or_busy_refuses_before_acting(
    host: Host, extra: tuple[str, ...], fault: str, result: str, code: int
) -> None:
    setup(host)
    ship(host, A)
    host.fail.add(fault)
    with open(host.root / "run/aztec-agent-mcp-host.lock") as held:
        if fault == "lock":
            relctl.fcntl.flock(held, relctl.fcntl.LOCK_EX)
            payload = tgz(host.root.parent / "b.tgz", [member("requirements.host.txt")])
            outcome = host.act("deploy", "--commit", B, "--payload", str(payload), lock=False)
        else:
            outcome = ship(host, B, *extra)
        busy = host.act("status", lock=False)["busy"]
    assert (outcome["result"], outcome["code"], outcome["commit"]) == (result, code, A)
    assert busy == (result == "busy")
    assert not (host.staging.rel / "releases" / B).exists()


@pytest.mark.parametrize("deployed", [True, False])
def test_teardown_removes_staging_and_keeps_production_and_data(host: Host, deployed: bool) -> None:
    setup(host)
    if deployed:
        ship(host, A)
    result = host.act("teardown")
    assert (result["result"], result["commit"], result["kit"]) == ("ok", None, None)
    assert not list(host.staging.units.glob(f"{STAGING}*")) and not host.staging.fragment.exists()
    assert relctl.Env("production", host.root).fragment.is_file() and not host.running and not host.active
    if deployed:
        assert (host.staging.rel / "releases" / A / ".complete").is_file()
        setup(host)
        assert host.act("deploy", "--commit", A)["result"] == "deployed"  # the kept release, without a payload


def test_a_teardown_that_fails_at_caddy_keeps_the_kit_for_its_retry(host: Host) -> None:
    setup(host)
    host.fail.add("validate")
    assert (failed := host.act("teardown"))["result"] == "refused" and failed["kit"] == relctl.KIT.name
    host.fail.clear()
    assert (host.act("teardown")["result"], host.staging.fragment.exists()) == ("ok", False)


def test_teardown_keeps_every_file_when_a_unit_does_not_stop(host: Host) -> None:
    setup(host)
    ship(host, A)
    host.fail.add("stuck")
    result = host.act("teardown")
    assert (result["result"], result["commit"], result["kit"]) == ("broken", A, relctl.KIT.name)
    assert (host.staging.units / f"{STAGING}.service").is_file() and host.staging.fragment.is_file()


def test_the_result_line_stays_whole_json_however_many_checks_ran(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    def status(env: Any) -> dict[str, Any]:
        env.checks += [{"name": "verify-local", "ok": False, "ms": 0, "detail": "d" * 200}] * 40
        return {}

    monkeypatch.setattr(relctl, "status", status)
    assert len(host.act("status", lock=False)["checks"]) == 16


@pytest.mark.parametrize("fault", ["denied", "user-token"])
def test_token_failures_print_no_secret(host: Host, monkeypatch: pytest.MonkeyPatch, fault: str) -> None:
    secret = "xox" + "b-" + "4" * 12  # assembled, so the secret scanner sees no token here

    class Denied(Exception):
        response: ClassVar = {"Error": {"Code": "AccessDeniedException", "Message": f"not authorized: {secret}"}}

    def get_parameter(**_: Any) -> dict[str, Any]:
        if fault == "denied":
            raise Denied(f"not authorized: {secret}")
        return {"Parameter": {"Value": "xoxp-" + secret}}

    boto3 = SimpleNamespace(client=lambda *_, **__: SimpleNamespace(get_parameter=get_parameter))
    monkeypatch.setattr(relctl, "importlib", SimpleNamespace(import_module=lambda _: boto3))
    (host.staging.cfg / "slack-bot-token").unlink()
    result = setup(host)
    assert result["result"] == "refused" and secret not in host.printed
    assert ("AccessDeniedException" in result["reason"]) == (fault == "denied")
    assert not (host.staging.cfg / "slack-bot-token").exists()


def test_verify_runs_the_kit_checker_for_staging(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[tuple[str, ...]] = []
    code = 0

    def sh(*argv: str, stdin: Any = None, check: bool = True) -> subprocess.CompletedProcess[str]:
        seen.append(argv)
        return subprocess.CompletedProcess(argv, code, 'noise\nCHECKS [{"name": "tools", "ok": true}]\n', "")

    monkeypatch.setattr(relctl, "sh", sh)
    env = relctl.Env("staging", host.root)
    VERIFY(env, "local")
    other = ("--other", "tcp:127.0.0.1:8765", "--production-channel", relctl.ENVS["production"]["channel"])
    checker = ("/usr/bin/python3", "-IB", str(relctl.KIT / "verify.py"))
    assert seen == [(*checker, "--env", "staging", "--phase", "local", *other)]
    assert env.checks == [{"name": "tools", "ok": True}]
    code = 1
    with pytest.raises(relctl.Refused):
        VERIFY(env, "public")


KIT_FILES = {name: f"# {name}\n".encode() for name in ("kit_extract.py", "relctl.py", "sync_keys.py", "verify.py")}


def kit_digest(files: dict[str, bytes]) -> str:
    listing = "".join(f"{hashlib.sha256(data).hexdigest()}  {name}\n" for name, data in sorted(files.items()))
    return hashlib.sha256(listing.encode()).hexdigest()


def extract(tmp_path: Path, members: list[Member], kit: str, raw: bytes = b"") -> subprocess.CompletedProcess[str]:
    source = (ROOT / "deploy/kit_extract.py").read_text()
    local = source.replace('BASE = "/opt/aztec-agent-mcp-host/kits"', f"BASE = {str(tmp_path / 'kits')!r}")
    assert local != source
    payload = tgz(tmp_path / "kit.tgz", members)
    if raw:
        payload.write_bytes(raw)
    argv = [sys.executable, "-I", "-", str(payload), kit, A]
    return subprocess.run(argv, input=local, capture_output=True, text=True, check=False)


def test_kit_extract_installs_the_four_files_once(tmp_path: Path) -> None:
    members = [member(name, data) for name, data in KIT_FILES.items()] + [member("README", b"ignored")]
    kit = kit_digest(KIT_FILES)
    for _ in range(2):
        assert extract(tmp_path, members, kit).returncode == 0
    assert os.listdir(tmp_path / "kits") == [kit]
    installed = list((tmp_path / "kits" / kit).iterdir())
    assert {p.name: p.read_bytes() for p in installed} == {**KIT_FILES, "COMMIT": f"{A}\n".encode()}
    assert {stat.S_IMODE(p.stat().st_mode) for p in installed} == {0o644}
    listing = subprocess.run(
        ["sha256sum", *sorted(KIT_FILES)], cwd=tmp_path / "kits" / kit, capture_output=True, text=True, check=True
    )
    assert hashlib.sha256(listing.stdout.encode()).hexdigest() == kit  # a frame can check K with sha256sum alone


@pytest.mark.parametrize("case", ["tampered", "link", "empty"])
def test_kit_extract_uses_a_kit_already_there_only_when_it_is_the_reviewed_one(tmp_path: Path, case: str) -> None:
    members, kit = [member(name, data) for name, data in KIT_FILES.items()], kit_digest(KIT_FILES)
    installed = tmp_path / "kits" / kit
    if case == "tampered":
        assert extract(tmp_path, members, kit).returncode == 0
        (installed / "relctl.py").write_bytes(b"# other\n")
    elif case == "link":  # the right bytes, but not a directory of root's own
        (tmp_path / "elsewhere").mkdir()
        for name, data in KIT_FILES.items():
            (tmp_path / "elsewhere" / name).write_bytes(data)
        (tmp_path / "kits").mkdir()
        installed.symlink_to(tmp_path / "elsewhere")
    else:
        installed.mkdir(parents=True)
    done = extract(tmp_path, members, kit)
    assert done.returncode == 1 and "is not the reviewed kit" in done.stdout
    assert not list((tmp_path / "kits").glob(".new-*"))


@pytest.mark.parametrize("case", ["symlink", "dangling", "duplicate", "missing", "digest", "unreadable", "corrupt"])
def test_kit_extract_refuses_anything_but_the_reviewed_files(tmp_path: Path, case: str) -> None:
    members = [
        member(name, data) for name, data in KIT_FILES.items() if not (case == "missing" and name == "verify.py")
    ]
    if case == "symlink":
        members[1] = member("relctl.py", kind=tarfile.SYMTYPE, target="verify.py")
    if case == "dangling":
        members[1] = member("relctl.py", kind=tarfile.SYMTYPE, target="/etc/passwd")
    if case == "duplicate":
        members.append(member("relctl.py", b"# other\n"))
    kit = kit_digest({**KIT_FILES, "verify.py": b""}) if case == "digest" else kit_digest(KIT_FILES)
    raw = {"unreadable": b"\x1f\x8b not a gzip stream", "corrupt": gzip.compress(b"x" * 4096)[:12] + b"\xff" * 40}
    done = extract(tmp_path, members, kit, raw.get(case, b""))
    assert done.returncode == 1 and json.loads(done.stdout.removeprefix("RESULT "))["result"] == "refused"
    assert not (tmp_path / "kits").exists()  # refused before anything is written
