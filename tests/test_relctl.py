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
import re
import stat
import subprocess
import sys
import tarfile
import time
import tomllib
from http.client import HTTPMessage
from itertools import count
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, ClassVar

import pytest

from aztec_agent_mcp.config import load as load_config
from aztec_agent_mcp.slack import Tally
from deploy import verify as checker

ROOT = Path(__file__).resolve().parent.parent
REPO = "example-org/example-repo"
A, B = "a" * 40, "b" * 40
STAGING, PRODUCTION = "aztec-agent-mcp-staging", "aztec-agent-mcp-production"
LEGACY_UNITS = ("aztec-agent-mcp.service", "aztec-agent-mcp-keys.service", "aztec-agent-mcp-keys.timer")
MUTATING = ("start", "restart", "stop", "enable", "disable", "daemon-reload")


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("relctl", ROOT / "deploy" / "relctl.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


relctl = load()
VERIFY = relctl.verify
SLACK = relctl.slack


class ReadTimeoutError(TimeoutError):
    """As botocore raises a read timeout: with a `response` attribute that is None."""

    response = None


class Host:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.staging = relctl.Env("staging", root)
        self.calls: list[tuple[str, ...]] = []
        self.fail: set[str] = set()
        self.running: dict[str, str | None] = {}
        self.active: set[str] = set()
        self.printed = ""
        self.memory = 2048
        self.readings: list[int] = []  # what `available` reads before `memory`, one per read
        self.clock = 0.0  # relctl's monotonic clock, moved only by its sleeps
        self.production = relctl.Env("production", root)
        self.enabled: set[str] = set()
        self.loaded: str | None = None  # production's upstream as Caddy last loaded it
        self.legacy_host, self.at, self.kill = False, 0, 0
        self.token = "xoxb-fixture"  # Parameter Store's value
        self.reads = 0
        self.answers: dict[str, str | None] = {}  # what `slack` answers per token: None, taken, by default
        self.asked: list[str] = []  # every token `slack` was asked about
        self.shown: dict[str, str] = {}  # `systemctl show` per unit
        self.journal = ""  # what journalctl prints
        (root / "run").mkdir(parents=True)
        self.staging.caddy.mkdir(parents=True)
        (self.staging.caddy / "Caddyfile").write_text(relctl.LEGACY_CADDYFILE)
        self.staging.cfg.mkdir(parents=True)
        (self.staging.cfg / "slack-bot-token").write_text("xoxb-fixture")

    def get_parameter(self, **_: Any) -> dict[str, Any]:
        self.reads += 1
        if "ssm" in self.fail:
            raise ReadTimeoutError
        return {"Parameter": {"Value": self.token}}

    def seed_legacy(self) -> None:
        """Production as it runs before releases: the legacy service on its port, its key mirror on a timer."""
        self.legacy_host, self.loaded = True, "tcp"
        self.production.units.mkdir(parents=True, exist_ok=True)
        for name in LEGACY_UNITS:
            (self.production.units / name).write_text("# legacy\n")
        self.enabled |= {LEGACY_UNITS[0], LEGACY_UNITS[2]}
        self.active |= {LEGACY_UNITS[0], LEGACY_UNITS[2]}
        (self.production.cfg / "keys").mkdir(parents=True)
        (self.production.cfg / "keys/agent-a").write_text("a" * 64 + "\n")
        (self.production.cfg / "slack-bot-token").write_text("xoxb-fixture")

    def route(self) -> str | None:
        """Production's upstream as Caddy would load it from disk now."""
        main = (self.staging.caddy / "Caddyfile").read_text()
        return "tcp" if main == relctl.LEGACY_CADDYFILE else relctl.upstream(self.production)

    def served(self, after_reboot: bool = False) -> bool:
        """Whether production answers: as Caddy runs now, or as the files on disk would start after a reboot."""
        if not self.legacy_host:
            return True
        route, up = (self.route(), self.enabled) if after_reboot else (self.loaded, self.active | set(self.running))
        if route == "tcp":
            return LEGACY_UNITS[0] in up
        release = self.production.target("current")
        units = {f"{PRODUCTION}.service", f"{PRODUCTION}.socket"}
        healthy = (
            release is not None and not (self.production.rel / "releases" / release / "aztec_agent_mcp/BROKEN").exists()
        )
        running = units <= self.enabled if after_reboot else self.running.get(f"{PRODUCTION}.service") == release
        return route == "unix" and healthy and running

    def cut(self, path: Path | None = None) -> None:
        if path is None or (self.root in path.parents and not path.name.startswith(".")):
            self.at += 1
            if self.at == self.kill:
                raise Killed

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
        if Path(argv[0]).name == "systemctl" and argv[1] in MUTATING:
            self.cut()
        code, out = self.answer(argv, stdin)
        if check and code:
            raise relctl.Refused("failed", f"{argv[0]} exited {code}")
        return subprocess.CompletedProcess(argv, code, out, "")

    def answer(self, argv: tuple[str, ...], stdin: Any) -> tuple[int, str]:
        argv = argv[2:] if argv[0] == "timeout" else argv
        tool = Path(argv[0]).name
        if tool == "systemctl":
            return self.systemctl(argv[1], [a for a in argv[2:] if not a.startswith("-")], "--now" in argv)
        if tool == "caddy":
            return int("validate" in self.fail), ""
        if tool == "journalctl":
            return 0, self.journal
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
        if verb == "show":
            return 0, self.shown.get(units[-1], "")
        if verb == "list-units":
            return 0, "amcp-build-staging-x.service loaded active running\n" if "build-unit" in self.fail else ""
        odd = {  # what systemd can answer in passing: a transitional state, or nothing at all
            ("is-active", LEGACY_UNITS[0], "legacy-activating"): "activating\n",
            ("is-active", LEGACY_UNITS[2], "legacy-timer-deactivating"): "deactivating\n",
            ("is-enabled", LEGACY_UNITS[2], "legacy-timer-empty"): "",
            ("is-enabled", f"{STAGING}.service", "service-enabled"): "enabled\n",
            ("is-enabled", f"{STAGING}.socket", "socket-empty"): "",
        }
        for (asked, unit, fault), answer in odd.items():
            if (verb, units[:1]) == (asked, [unit]) and fault in self.fail:
                return 0, answer
        if verb == "is-active":
            return 0, "active\n" if units[0] in self.active | set(self.running) else "inactive\n"
        if verb == "is-enabled" and units[0].startswith(STAGING) and not (self.staging.units / units[0]).exists():
            return 1, ""  # no unit file: systemd says so on stderr alone
        if verb == "is-enabled":
            return 0, "enabled\n" if units[0] in self.enabled else "disabled\n"
        if verb == "disable" and not all((self.staging.units / unit).is_file() for unit in units):
            return 1, ""  # systemd fails the whole call, before `--now` stops anything, when one unit file is missing
        for unit in units:
            env = relctl.Env("staging" if unit.startswith(STAGING) else "production", self.root)
            if unit == LEGACY_UNITS[2] and verb == "disable" and "legacy-disable" in self.fail:
                return 1, ""
            if unit == LEGACY_UNITS[1] and verb == "start":  # the earlier mirror republishes what it holds
                (env.cfg / "keys/agent-a").write_text("a" * 64 + "\n")
            elif unit.endswith("-keys.service") and verb == "start":
                if "keys" in self.fail:
                    return 1, ""
                (env.cfg / "keys").mkdir(parents=True, exist_ok=True)
                (env.cfg / "keys/commission").write_text("digest\n")
                if "digest" in self.fail:
                    (env.cfg / "keys/agent-a").write_text("b" * 64 + "\n")
            elif verb == "disable" or verb == "stop":
                self.enabled -= {unit} if verb == "disable" else set()
                stuck = "stuck" in self.fail or ("kit-stuck" in self.fail and unit == f"{PRODUCTION}-keys.timer")
                if (now or verb == "stop") and not stuck:
                    self.running.pop(unit, None)
                    self.active.discard(unit)
            elif unit == "caddy.service" and verb == "restart":
                self.loaded = self.route()
            elif unit.endswith(".socket") and verb == "start":
                if unit not in self.active and unit.replace(".socket", ".service") in self.running:
                    return 1, ""  # systemd refuses an Accept=no socket while its service runs
                self.active.add(unit)
            elif unit.endswith(".service") and unit != "caddy.service" and verb in ("start", "restart"):
                self.running[unit] = env.target("current")
            elif verb == "enable":
                if "timer" in self.fail and now and unit != LEGACY_UNITS[2]:
                    return 1, ""
                if "legacy-enable" in self.fail and unit == LEGACY_UNITS[0]:
                    return 1, ""
                if "timer-half" in self.fail and now and unit == f"{PRODUCTION}-keys.timer":
                    self.enabled.add(unit)
                    self.active.add(unit)
                    return 1, ""  # started, then reported failed
                self.enabled.add(unit)
                if now and not (unit == LEGACY_UNITS[0] and "legacy-down" in self.fail):
                    self.active.add(unit)
        return 0, ""

    def verify(self, env: Any, phase: str) -> None:
        release = self.running.get(f"{env.unit}.service")
        broken = release is None or release != env.target("current") or (phase == "public" and "public" in self.fail)
        broken = broken or (env.name == "production" and phase == "public" and not self.served())
        broken = broken or (env.rel / "releases" / str(release) / "aztec_agent_mcp/BROKEN").exists()
        env.checks.append({"name": f"verify-{phase}", "ok": not broken, "ms": 0})
        if broken:
            raise relctl.Refused("failed", f"commissioning ({phase}) failed")

    def probe(self, url: str, method: str, expect: int, seconds: int) -> None:
        if "probe" in self.fail and "staging" in url:
            raise relctl.Refused("failed", f"{url} answered 502, expected {expect}")
        legacy = LEGACY_UNITS[0] in self.active
        legacy = legacy and "legacy-probe" not in self.fail
        if (url == relctl.PROBE[0] and not self.served()) or (relctl.LEGACY_UPSTREAM in url and not legacy):
            raise relctl.Refused("failed", f"{url} answered nothing, expected {expect}")

    def slack(self, env: Any, token: str | None = None) -> str | None:
        self.asked.append(Path(env.cfg, "slack-bot-token").read_text().strip() if token is None else token)
        return "invalid_auth" if "slack" in self.fail else self.answers.get(self.asked[-1])

    def available(self) -> int:
        return self.readings.pop(0) if self.readings else self.memory

    def sleep(self, seconds: float) -> None:
        self.clock += seconds

    def restarts(self) -> int:
        return self.calls.count(("systemctl", "restart", "caddy.service"))


class Closed:
    """A socket to Caddy's admin port, which never answers."""

    def __enter__(self) -> "Closed":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def connect_ex(self, _: object) -> int:
        return 111


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Host:
    return stand_in(tmp_path, monkeypatch)


def stand_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str = "root") -> Host:
    host = Host(tmp_path / name)
    interpreter = tmp_path / "python3.12"
    interpreter.touch()
    seams: dict[str, Any] = {"sh": host.sh, "verify": host.verify, "probe": host.probe, "slack": host.slack}
    seams |= {"socket": SimpleNamespace(socket=Closed), "available": host.available}
    seams |= {"time": SimpleNamespace(monotonic=lambda: host.clock, sleep=host.sleep)}
    ssm = SimpleNamespace(client=lambda *_, **__: SimpleNamespace(get_parameter=host.get_parameter))
    seams |= {"importlib": SimpleNamespace(import_module=lambda _: ssm)}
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


def ship(
    host: Host, commit: str, *extra: str, broken: bool = False, planted: tuple[Any, ...] = (), env: str = "staging"
) -> dict[str, Any]:
    names = ["aztec_agent_mcp/__init__.py", "requirements.host.txt", "outside.txt"]
    names += ["aztec_agent_mcp/BROKEN"] if broken else []
    payload = tgz(host.root.parent / f"{host.root.name}-{commit[:8]}.tgz", [member(n) for n in names] + list(planted))
    return host.act("deploy", "--env", env, "--commit", commit, "--payload", str(payload), *extra)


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


def test_teardown_is_staging_s_and_restore_legacy_production_s(host: Host) -> None:
    for argv in (("teardown", "--env", "production"), ("restore-legacy", "--env", "staging")):
        assert (host.act(*argv)["result"], host.calls) == ("refused", [])
    host.seed_legacy()
    status = host.act("status", "--env", "production", lock=False)
    assert (status["caddyfile"], status["kit"], status["mode"], status["release_absent"]) == (
        "legacy",
        None,
        "unknown",
        True,
    )
    assert status["legacy"] == {
        LEGACY_UNITS[0]: "active/enabled",
        LEGACY_UNITS[1]: "inactive/disabled",
        LEGACY_UNITS[2]: "active/enabled",
    }
    assert status["mem_available_mb"] == host.memory


def test_production_adopts_releases_beside_legacy_and_can_return_to_it(host: Host) -> None:
    host.seed_legacy()
    assert setup(host, "production")["result"] == "ok"
    assert {name: (host.production.units / name).read_text() for name in LEGACY_UNITS} == dict.fromkeys(
        LEGACY_UNITS, "# legacy\n"
    )
    assert (host.production.cfg / "release.toml").is_file() and not (host.production.cfg / "config.toml").exists()
    assert (
        LEGACY_UNITS[2] not in host.enabled | host.active and f"{PRODUCTION}-keys.timer" in host.enabled & host.active
    )
    assert (
        host.production.cfg / "keys/agent-a"
    ).read_text() == "a" * 64 + "\n"  # the kit's mirror kept legacy's digest
    status = host.act("status", "--env", "production", lock=False)
    assert (status["mode"], status["fragment"], status["release_absent"]) == ("legacy", "tcp", True)
    assert (ship(host, A, env="production")["result"], host.served(), host.served(after_reboot=True)) == (
        "deployed",
        True,
        True,
    )
    status = host.act("status", "--env", "production", lock=False)
    assert (status["mode"], status["fragment"], status["legacy"][LEGACY_UNITS[0]]) == (
        "release",
        "unix",
        "inactive/disabled",
    )
    assert host.act("deploy", "--env", "production", "--commit", A)["result"] == "unchanged"
    unit = (host.production.units / f"{PRODUCTION}.service").read_text()
    assert f"Requires={PRODUCTION}.socket\nAfter={PRODUCTION}.socket network-online.target\n" in unit
    assert f"LoadCredential=slack-bot-token:{host.production.cfg}/slack-bot-token\n" in unit
    for _ in range(2):  # the second finds `current` already gone and converges all the same
        assert host.act("restore-legacy", "--env", "production")["result"] == "ok"
        status = host.act("status", "--env", "production", lock=False)
        assert (status["mode"], status["fragment"], status["release_absent"], status["commit"]) == (
            "legacy",
            "tcp",
            True,
            None,
        )
    assert (host.production.rel / "releases" / A / ".complete").is_file()
    assert host.act("deploy", "--env", "production", "--commit", A)["result"] == "deployed"  # the kept release, again


def test_restore_legacy_waits_for_the_host_lock_and_the_reviewed_release(host: Host) -> None:
    host.seed_legacy()
    setup(host, "production")
    ship(host, A, env="production")
    with open(host.root / "run/aztec-agent-mcp-host.lock") as held:
        relctl.fcntl.flock(held, relctl.fcntl.LOCK_EX)
        assert host.act("restore-legacy", "--env", "production", lock=False)["result"] == "busy"
    assert host.act("restore-legacy", "--env", "production", "--expect-current", B)["result"] == "stale"
    assert host.act("status", "--env", "production", lock=False)["mode"] == "release"


@pytest.mark.parametrize("action", ["setup", "deploy", "restore-legacy"])
def test_a_kill_at_any_step_of_a_production_action_leaves_it_served_and_a_retry_converges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    write, link, unlink, current = relctl.write, relctl.link, Path.unlink, list[Host]()

    def cut(path: Path) -> None:
        for each in current:
            each.cut(path)

    def writing(path: Path, text: str, mode: int = 0o644) -> bool:
        cut(path)
        return bool(write(path, text, mode))

    def linking(path: Path, target: str) -> None:
        cut(path)
        link(path, target)

    def unlinking(path: Path, missing_ok: bool = False) -> None:
        cut(path)
        unlink(path, missing_ok=missing_ok)

    def run(host: Host) -> dict[str, Any]:
        if action == "setup":
            return setup(host, "production")
        if action == "deploy":
            return ship(host, A, env="production")
        return host.act("restore-legacy", "--env", "production")

    for kill in count(1):
        host = stand_in(tmp_path, monkeypatch, f"{action}-{kill}")
        current.clear()
        host.seed_legacy()
        if action != "setup":
            setup(host, "production")
        if action == "restore-legacy":
            ship(host, A, env="production")
        monkeypatch.setattr(relctl, "write", writing)
        monkeypatch.setattr(relctl, "link", linking)
        monkeypatch.setattr(Path, "unlink", unlinking)
        current[:], host.at, host.kill = [host], 0, kill
        try:
            run(host)
            break  # past the last step: every point was cut
        except Killed:
            pass
        assert host.served() and host.served(after_reboot=True), (action, kill)
        assert not {LEGACY_UNITS[2], f"{PRODUCTION}-keys.timer"} <= host.active  # never two key mirrors
        host.kill = 0
        if action == "setup":  # a legacy timer that does not stop is never joined by the kit's
            host.fail.add("legacy-disable")
            setup(host, "production")
            assert not {LEGACY_UNITS[2], f"{PRODUCTION}-keys.timer"} <= host.active, (action, kill)
            host.fail.discard("legacy-disable")
        if action == "deploy":  # a restore that cannot reach legacy leaves the route as it found it
            host.fail.add("legacy-probe")
            assert host.act("restore-legacy", "--env", "production")["result"] == "broken", (action, kill)
            assert host.served() and host.served(after_reboot=True), (action, kill)
            host.fail.discard("legacy-probe")
        assert run(host)["result"] in ("ok", "deployed", "unchanged"), (action, kill)
        assert host.served() and host.served(after_reboot=True)
        assert host.act("status", "--env", "production", lock=False)["mode"] == (
            "release" if action == "deploy" else "legacy"
        )
    assert kill > 6


@pytest.mark.parametrize("fault", ["digest", "timer-half", "unreadable"])
def test_a_failed_first_hand_over_gives_the_mirror_back_to_legacy_at_once(
    host: Host, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    host.seed_legacy()
    host.fail.add(fault)
    if fault == "unreadable":

        def unreadable(env: Any) -> dict[str, bytes]:
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(relctl, "digests", unreadable)
    assert setup(host, "production")["result"] == "failed"
    assert LEGACY_UNITS[2] in host.enabled & host.active
    assert f"{PRODUCTION}-keys.timer" not in host.enabled | host.active
    assert not list(host.production.units.glob(f"{PRODUCTION}-keys.*"))
    assert (host.production.cfg / "keys/agent-a").read_text() == "a" * 64 + "\n"  # now, not at the next tick


@pytest.mark.parametrize("fault", ["legacy-disable", "legacy-timer-empty", "legacy-timer-deactivating"])
def test_a_legacy_key_timer_not_plainly_stopped_and_disabled_refuses_the_hand_over(host: Host, fault: str) -> None:
    host.seed_legacy()
    host.fail.add(fault)
    assert setup(host, "production")["result"] == "failed"
    assert LEGACY_UNITS[2] in host.enabled & host.active
    assert f"{PRODUCTION}-keys.timer" not in host.enabled | host.active
    assert not list(host.production.units.glob(f"{PRODUCTION}-keys.*"))


def test_a_failed_retry_after_a_cut_that_left_the_kit_s_units_gives_the_mirror_back_to_legacy(host: Host) -> None:
    host.seed_legacy()
    host.production.units.mkdir(parents=True, exist_ok=True)
    for name, text in relctl.keys_units(host.production, relctl.KIT).items():  # a first setup cut after writing them
        (host.production.units / name).write_text(text)
    host.enabled.discard(LEGACY_UNITS[2])  # and after stopping legacy's timer
    host.active.discard(LEGACY_UNITS[2])
    host.fail.add("keys")
    assert setup(host, "production")["result"] == "failed"
    assert LEGACY_UNITS[2] in host.enabled & host.active and f"{PRODUCTION}-keys.timer" not in host.active


def test_a_key_unit_that_cannot_be_written_leaves_none_of_the_kit_s(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.seed_legacy()
    write = relctl.write

    def full(path: Path, text: str, mode: int = 0o644) -> bool:
        if path.name == f"{PRODUCTION}-keys.timer":
            raise OSError(28, "No space left on device")
        return bool(write(path, text, mode))

    monkeypatch.setattr(relctl, "write", full)
    assert setup(host, "production")["result"] == "failed"
    assert not list(host.production.units.glob(f"{PRODUCTION}-keys.*")) and LEGACY_UNITS[2] in host.active


def test_a_kit_key_timer_that_does_not_stop_keeps_legacy_s_off_and_is_broken(host: Host) -> None:
    host.seed_legacy()
    host.fail |= {"timer-half", "kit-stuck"}
    result = setup(host, "production")
    assert result["result"] == "broken" and "mirror" in result["reason"]
    assert LEGACY_UNITS[2] not in host.enabled | host.active and f"{PRODUCTION}-keys.timer" in host.active


def test_a_restore_that_cannot_reach_legacy_keeps_the_legacy_caddy_still_routes_to(host: Host) -> None:
    host.seed_legacy()
    setup(host, "production")
    ship(host, A, env="production")
    host.loaded = "tcp"  # an adoption killed between the fragment's rename and Caddy's restart
    host.enabled.add(LEGACY_UNITS[0])
    host.active.add(LEGACY_UNITS[0])
    host.fail.add("legacy-probe")
    assert host.act("restore-legacy", "--env", "production")["result"] == "broken"
    assert host.served() and host.served(after_reboot=True) and LEGACY_UNITS[0] in host.enabled & host.active


@pytest.mark.parametrize("fault", ["another-commit", "slack", "memory"])
def test_a_production_deploy_refuses_before_writing_anything(host: Host, fault: str) -> None:
    host.seed_legacy()
    setup(host, "production")
    if fault == "another-commit":  # an adoption of B was cut short
        relctl.link(host.production.rel / "current", f"releases/{B}")
    host.fail.add(fault)
    host.memory = 100 if fault == "memory" else host.memory
    result = ship(host, A, env="production")
    assert (result["result"], result["mem_available_mb"]) == ("refused", host.memory)
    assert not (host.production.rel / "releases" / A).exists() and not list(
        host.production.units.glob(f"{PRODUCTION}.*")
    )
    assert host.served() and host.loaded == "tcp"


def test_a_build_waits_out_a_dip_in_memory_and_refuses_a_shortage_that_lasts_10_s(host: Host) -> None:
    setup(host)
    host.readings = [392, 395]  # both key mirrors running, as in the same second each minute
    assert (ship(host, A)["result"], host.clock) == ("deployed", 2)
    host.readings, host.memory = [380, 391], 385
    refused = ship(host, B)
    assert (refused["result"], refused["commit"], host.clock) == ("refused", A, 12)
    assert refused["reason"].startswith("391 MB") and not (host.staging.rel / "releases" / B).exists()


def test_a_deploy_adopts_while_caddy_routes_elsewhere_even_with_legacy_down(host: Host) -> None:
    host.seed_legacy()
    setup(host, "production")
    host.enabled.discard(LEGACY_UNITS[0])
    host.active.discard(LEGACY_UNITS[0])
    assert ship(host, A, env="production")["result"] == "deployed"
    assert host.act("status", "--env", "production", lock=False)["mode"] == "release" and host.served()


def test_a_failed_adoption_returns_production_to_legacy(host: Host) -> None:
    host.seed_legacy()
    setup(host, "production")
    assert ship(host, A, broken=True, env="production")["result"] == "rolled_back"
    status = host.act("status", "--env", "production", lock=False)
    assert (status["mode"], status["release_absent"], host.served(after_reboot=True)) == ("legacy", True, True)


@pytest.mark.parametrize("fault", ["legacy-down", "legacy-enable"])
def test_restore_legacy_that_cannot_start_legacy_leaves_the_release_serving(host: Host, fault: str) -> None:
    host.seed_legacy()
    setup(host, "production")
    ship(host, A, env="production")
    if fault == "legacy-enable":  # started by hand, so its port answers, but it would not start at boot
        host.active.add(LEGACY_UNITS[0])
    host.fail.add(fault)
    assert host.act("restore-legacy", "--env", "production")["result"] == "broken"
    assert relctl.upstream(host.production) == "unix" and host.served() and host.served(after_reboot=True)


def test_a_restore_that_cannot_reach_legacy_leaves_it_enabled_for_a_retry(host: Host) -> None:
    host.seed_legacy()
    setup(host, "production")
    ship(host, A, env="production")
    host.fail |= {"legacy-activating", "legacy-probe"}
    assert host.act("restore-legacy", "--env", "production")["result"] == "broken"
    assert LEGACY_UNITS[0] in host.enabled and relctl.upstream(host.production) == "unix"
    assert host.served() and host.served(after_reboot=True)


@pytest.mark.parametrize("env", ["staging", "production"])
def test_a_build_masks_both_configs_and_the_other_tree_but_never_its_own_candidate(host: Host, env: str) -> None:
    host.seed_legacy()
    setup(host, env)
    assert ship(host, A, env=env)["result"] == "deployed"
    props = [arg for argv in host.calls if argv[0] == "systemd-run" for arg in argv]
    candidate = Path(next(p for p in props if p.startswith("ReadWritePaths=")).partition("=")[2])
    masked = [p.partition("=")[2].split() for p in props if p.startswith("InaccessiblePaths=")]
    hidden = {Path(word.removeprefix("-")) for words in masked for word in words}
    assert not hidden & {candidate, *candidate.parents}  # systemd allows no writable path below a masked one
    other = host.staging if env == "production" else host.production
    assert {host.staging.cfg, host.production.cfg, other.rel} <= hidden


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


def test_only_production_restarts_caddy_onto_unchanged_files_and_keep_caddy_never_changes_them(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    host.seed_legacy()
    assert setup(host)["result"] == "ok"
    probed: list[str] = []
    stale = {"until": host.restarts()}

    def serving_old_bytes(url: str, *_: object) -> None:  # until Caddy restarts, as after a run cut before its restart
        probed.append(url)
        if host.restarts() == stale["until"]:
            raise relctl.Refused("failed", f"{url} answered 502")

    monkeypatch.setattr(relctl, "probe", serving_old_bytes)
    assert (setup(host)["result"], probed, host.restarts()) == ("ok", [], stale["until"])
    assert (setup(host, "production")["result"], probed, host.restarts()) == (
        "ok",
        [relctl.PROBE[0]] * 2,
        1 + stale["until"],
    )
    dropin = host.staging.units / "caddy.service.d" / "aztec-agent-mcp.conf"
    dropin.write_text("[Service]\nOOMScoreAdjust=-400\n")
    files = {p: p.read_bytes() for p in host.root.rglob("*") if p.is_file()}
    calls = len(host.calls)
    refused = host.act("setup", "--env", "staging", "--repo", REPO, "--keep-caddy")
    assert (refused["result"], refused["kit"]) == ("refused", relctl.KIT.name) and "--keep-caddy" in refused["reason"]
    assert [call[1] for call in host.calls[calls:]] == ["list-units"]  # the read-only busy check, nothing else
    assert {p: p.read_bytes() for p in host.root.rglob("*") if p.is_file()} == files
    dropin.write_text(relctl.DROPIN)
    assert host.act("setup", "--env", "staging", "--repo", REPO, "--keep-caddy")["result"] == "ok"
    assert host.act("teardown")["result"] == "ok"  # drops staging's site, so the next teardown changes nothing
    probed.clear()
    stale["until"] = host.restarts()
    assert (host.act("teardown")["result"], probed, host.restarts()) == ("ok", [], stale["until"])
    for argv in (("teardown",), ("setup", "--env", "production", "--repo", REPO)):
        with pytest.raises(SystemExit):
            host.act(*argv, "--keep-caddy")


class Killed(BaseException):
    """A SIGKILL between two writes: nothing in relctl may catch it."""


@pytest.mark.parametrize("had", [None, "[Service]\nOOMScoreAdjust=-400\n"])
def test_a_kill_between_any_two_caddy_writes_leaves_production_served(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, had: str | None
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
        dropin = host.staging.units / "caddy.service.d" / "aztec-agent-mcp.conf"
        if had is not None:
            dropin.parent.mkdir(parents=True)
            dropin.write_text(had)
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
        assert dropin.read_text() in (had, relctl.DROPIN) if had else True  # never removed when it was there
        imported = {text for name, text in caddy.items() if fnmatch.fnmatchcase(name, "aztec-agent-mcp*.caddy")}
        assert imported <= {production, relctl.site(host.staging.host, f"unix/{host.staging.sock}")}
        host.fail.clear()
        step["kill"] = 0
        assert setup(host)["result"] == "ok"  # and a retry converges
        rendered = relctl.rendered(host.staging, REPO, relctl.KIT)
        assert {p: p.read_text() for p in [*host.staging.caddy.iterdir(), dropin]} == {
            p: t for p, t in rendered.items() if p.parent in (dropin.parent, host.staging.caddy)
        } | {relctl.Env("production", host.root).fragment: production}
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


def test_address_rules_are_exactly_these_literal_prefixes_which_systemd_run_requires(host: Host) -> None:
    """systemd-run takes a symbolic name (localhost, any, link-local, multicast) only as a rule's whole value."""
    deny = {"127.0.0.0/8", "::1/128", "10.0.0.0/8", "100.64.0.0/10", "172.16.0.0/12", "192.168.0.0/16"}
    deny |= {"169.254.0.0/16", "fc00::/7", "fe80::/10"}
    metadata = {"169.254.169.254/32", "fd00:ec2::254/128"}

    def addresses(lines: Any) -> dict[str, set[str]]:
        rules: dict[str, set[str]] = {"IPAddressDeny": set(), "IPAddressAllow": set()}
        for key, _, value in (line.partition("=") for line in lines if line.startswith("IPAddress")):
            assert all(ipaddress.ip_network(word) for word in value.split())  # a name raises ValueError
            rules[key] |= set(value.split())
        return rules

    setup(host)
    assert ship(host, A)["result"] == "deployed"
    build = [arg for argv in host.calls if argv[0] == "systemd-run" for arg in argv]
    assert addresses(build) == {"IPAddressDeny": deny, "IPAddressAllow": {"127.0.0.53"}}
    service = relctl.service_unit(host.staging).splitlines()
    assert addresses(service) == {"IPAddressDeny": deny | metadata, "IPAddressAllow": {"127.0.0.53"}}
    service = relctl.service_unit(host.production).splitlines()
    assert addresses(service) == {"IPAddressDeny": metadata, "IPAddressAllow": set()}


def adopted(host: Host) -> Path:
    """Production on releases, its legacy service stopped and disabled, staging's token its own; production's file."""
    (host.staging.cfg / "slack-bot-token").write_text("xoxb-staging\n")
    host.seed_legacy()
    assert setup(host, "production")["result"] == "ok" and ship(host, A, env="production")["result"] == "deployed"
    assert LEGACY_UNITS[0] not in host.enabled | host.active
    return Path(host.production.cfg, "slack-bot-token")


@pytest.mark.parametrize("legacy", ["installed", "active", "enabled", "routed"])
def test_production_s_token_keeps_legacy_s_value_while_it_may_serve_and_is_closed_before_its_directory_opens(
    host: Host, monkeypatch: pytest.MonkeyPatch, legacy: str
) -> None:
    if legacy == "installed":
        host.seed_legacy()
    else:  # after an adoption, legacy brought back one way: started, enabled, or routed to by Caddy
        adopted(host)
        {"active": host.active, "enabled": host.enabled}.get(legacy, set()).add(LEGACY_UNITS[0])
        if legacy == "routed":
            host.production.fragment.write_text(relctl.fragment(host.production, False))
    host.token, host.reads, host.asked = "xoxb-rotated", 0, []
    token = host.production.cfg / "slack-bot-token"
    token.chmod(0o644)
    host.production.cfg.chmod(0o700)
    order: list[Path] = []
    chmod = os.chmod

    def recorded(path: Path, mode: int) -> None:
        order.append(Path(path))
        chmod(path, mode)

    monkeypatch.setattr(relctl.os, "chmod", recorded)
    assert setup(host, "production")["result"] == "ok"
    assert (token.read_text(), token.stat().st_mode & 0o777, host.reads, host.asked) == ("xoxb-fixture", 0o600, 0, [])
    assert order.index(token) < order.index(host.production.cfg)


WRITTEN = {"name": "slack-token", "ok": True, "ms": 0, "detail": "written; the service loads it when it next starts"}


@pytest.mark.parametrize("held", [b"xoxb-fixture", b"\xff not text"])
def test_production_s_token_is_replaced_once_legacy_neither_runs_nor_starts(host: Host, held: bytes) -> None:
    token = adopted(host)
    token.write_bytes(held)
    token.chmod(0o644)
    inode, host.asked = token.stat().st_ino, []
    host.token = "xoxb-rotated\n"  # stored with a newline: written as the service reads it
    result = setup(host, "production")
    assert result["result"] == "ok" and host.asked == ["xoxb-rotated"]
    assert [check for check in result["checks"] if check["name"] == "slack-token"] == [WRITTEN]
    assert (token.read_text(), token.stat().st_mode & 0o777) == ("xoxb-rotated", 0o600)
    assert token.stat().st_ino != inode and "xoxb-" not in host.printed  # replaced whole, never printed


@pytest.mark.parametrize("refused", ["scopes", "not_in_channel"])
def test_a_restart_switches_to_the_release_that_runs_once_slack_takes_its_token(
    host: Host, monkeypatch: pytest.MonkeyPatch, refused: str
) -> None:
    adopted(host)
    assert ship(host, B, env="production")["result"] == "deployed"
    monkeypatch.setattr(relctl.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))  # a sealed release needs none
    restart = ("systemctl", "restart", f"{PRODUCTION}.service")
    calls = len(host.calls)
    assert ship(host, B, env="production")["result"] == "unchanged" and restart not in host.calls[calls:]
    calls = len(host.calls)
    result = ship(host, B, "--restart", env="production")
    assert (result["result"], result["commit"], result["previous"]) == ("deployed", B, A)
    assert host.calls[calls:].count(restart) == 1 and host.served()
    assert [check["name"] for check in result["checks"]] == ["verify-local", "verify-public"]
    host.answers["xoxb-fixture"] = refused  # the file's token: the gate stops before the service that runs is touched
    calls = len(host.calls)
    result = ship(host, B, "--restart", env="production")
    assert (result["result"], result["reason"]) == ("refused", f"slack: {refused}; nothing changed")
    assert restart not in host.calls[calls:] and host.served()


KEPT = {  # the stored value, what `slack` answers for it, and why it is refused; Slack is asked only when it answers
    "unreadable": ("xoxb-rotated", None, "ReadTimeoutError"),
    "refused": ("xoxb-rotated", "invalid_auth", "refused the stored value: invalid_auth"),
    "out of scope": ("xoxb-rotated", "scopes", "refused the stored value: scopes"),
    "not in the channel": ("xoxb-rotated", "not_in_channel", "refused the stored value: not_in_channel"),
    "not a bot token": ("xoxp-rotated", None, "refused the stored value: not a bot token"),
    "staging's": ("xoxb-staging", None, "refused the stored value: the other environment's token"),
    "production's, on staging": ("xoxb-fixture", None, "refused the stored value: the other environment's token"),
}


@pytest.mark.parametrize("case", list(KEPT))
def test_the_token_here_is_kept_and_the_check_says_why_when_the_stored_value_may_not_replace_it(
    host: Host, case: str
) -> None:
    adopted(host)
    env = host.staging if case.endswith("on staging") else host.production
    token = Path(env.cfg, "slack-bot-token")
    inode, held, host.asked = token.stat().st_ino, token.read_text(), []
    host.token, answer, why = KEPT[case]
    host.answers[host.token] = answer
    host.fail |= {"ssm"} if case == "unreadable" else set()
    result = setup(host, env.name)
    assert result["result"] == "ok" and (token.read_text(), token.stat().st_ino) == (held, inode)
    kept = {"name": "slack-token", "ok": False, "ms": 0, "detail": f"{why}; kept the token here"}
    assert [check for check in result["checks"] if check["name"] == "slack-token"] == [kept]
    assert host.asked == ([host.token] if answer else [])


def test_a_first_token_is_written_only_once_slack_takes_it(host: Host) -> None:
    token = host.staging.cfg / "slack-bot-token"
    token.unlink()
    host.answers["xoxb-fixture"] = "not_in_channel"
    result = setup(host)
    assert (result["result"], token.exists()) == ("refused", False)
    assert result["reason"] == "could not mirror the Slack token: refused the stored value: not_in_channel"


def test_staging_writes_no_token_that_reads_production_s_channel(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the real `slack`, whose every history read answers with a message."""

    class Opener:
        def add_handler(self, handler: object) -> None:
            pass

        def open(self, request: Any, timeout: float) -> Answer:
            return Answer(*((200, BOT, FIT) if request.full_url.endswith("/auth.test") else READS))

    monkeypatch.setattr(relctl, "slack", SLACK)
    monkeypatch.setattr(relctl.urllib.request, "OpenerDirector", Opener)
    token, why = host.staging.cfg / "slack-bot-token", "refused the stored value: reads production's channel"
    held, host.token = token.read_text(), "xoxb-rotated"
    result = setup(host)
    assert (result["result"], token.read_text()) == ("ok", held)
    kept = {"name": "slack-token", "ok": False, "ms": 0, "detail": f"{why}; kept the token here"}
    assert [check for check in result["checks"] if check["name"] == "slack-token"] == [kept]
    token.unlink()
    result = setup(host)
    assert (result["result"], token.exists()) == ("refused", False)
    assert result["reason"] == f"could not mirror the Slack token: {why}"


class Answer:
    """What OpenerDirector.open returns: a status, a JSON body and the x-oauth-scopes headers."""

    def __init__(self, status: int, body: Any, scopes: list[str]) -> None:
        self.status, self.body, self.headers = status, json.dumps(body).encode(), HTTPMessage()
        for value in scopes:
            self.headers["x-oauth-scopes"] = value

    def __enter__(self) -> "Answer":
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def read(self, size: int) -> bytes:
        return self.body[:size]


BOT = {"ok": True, "bot_id": "B0"}
FIT = ["channels:history,chat:write"]
READS: tuple[int, Any, list[str]] = (200, {"ok": True, "messages": [{"text": "never kept"}]}, [])
BARRED: tuple[int, Any, list[str]] = (200, {"ok": False, "error": "not_in_channel"}, [])


@pytest.mark.parametrize(
    ("answers", "code"),
    [
        ([(200, BOT, FIT), READS, BARRED], None),
        (
            [
                (200, BOT, FIT),
                (200, {"ok": True, "messages": [{"text": "x" * 40000, "blocks": ["x" * 40000]}]}, []),
                BARRED,
            ],
            None,
        ),
        ([(200, BOT, ["channels:history, chat:write, chat:write.customize"]), READS, BARRED], None),
        ([(200, BOT, FIT), READS, (200, {"ok": False, "error": "channel_not_found"}, [])], None),
        ([(200, BOT, FIT), READS, READS], "reads production's channel"),
        ([(200, BOT, FIT), READS, (200, {"ok": True, "error": "not_in_channel"}, [])], "reads production's channel"),
        ([(200, BOT, FIT), READS, (500, {"ok": False, "error": "not_in_channel"}, [])], "not_in_channel"),
        ([(200, BOT, FIT), READS, (200, {"error": "not_in_channel"}, [])], "not_in_channel"),  # no `ok`
        ([(200, BOT, FIT), READS, (200, {"ok": False, "error": ["unhashable"]}, [])], "another error"),
        ([(200, BOT, FIT), READS, (200, {"ok": False, "error": "ratelimited"}, [])], "ratelimited"),
        ([(200, BOT, FIT), READS, None], "unreachable"),
        ([(200, BOT, ["chat:write"])], "scopes"),
        ([(200, BOT, [*FIT, "users:read"])], "scopes"),  # every header counts
        ([(200, BOT, [])], "scopes"),
        ([(200, {"ok": True}, FIT)], "another error"),  # names no bot
        ([(200, {"ok": True, "bot_id": ""}, FIT)], "another error"),
        ([(500, BOT, FIT)], "another error"),
        ([(200, {"ok": False, "error": "token_revoked"}, [])], "token_revoked"),
        ([(200, {"ok": False, "error": ["unhashable"]}, [])], "another error"),
        ([(200, {"ok": False, "error": "<a value Slack never sends>"}, [])], "another error"),
        ([(200, ["not", "an", "object"], [])], "another error"),
        ([(200, BOT, FIT), (200, {"ok": False, "error": "not_in_channel"}, [])], "not_in_channel"),
        ([None], "unreachable"),
    ],
)
def test_slack_takes_a_token_only_as_a_bot_s_in_scope_that_reads_the_env_s_channel_and_not_production_s_on_staging(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answers: list[tuple[int, Any, list[str]] | None], code: str | None
) -> None:
    assert (relctl.REQUIRED, relctl.ALLOWED) == (checker.REQUIRED, checker.ALLOWED)  # one fence, held in two files
    env = relctl.Env("staging", tmp_path)
    env.cfg.mkdir(parents=True)
    (env.cfg / "slack-bot-token").write_text("xoxb-fixture\n")
    seen: list[tuple[str, str | None]] = []

    class Opener:
        def add_handler(self, handler: object) -> None:
            assert isinstance(handler, relctl.urllib.request.HTTPSHandler)

        def open(self, request: Any, timeout: float) -> Answer:
            seen.append((request.full_url, request.get_header("Authorization")))
            if (answer := answers[len(seen) - 1]) is None:
                raise OSError("connection reset")
            return Answer(*answer)

    monkeypatch.setattr(relctl.urllib.request, "OpenerDirector", Opener)
    reads = [f"conversations.history?channel={relctl.ENVS[e]['channel']}&limit=1" for e in ("staging", "production")]
    urls = [f"https://slack.com/api/{call}" for call in ("auth.test", *reads)][: len(answers)]
    for token, bearer in ((None, "Bearer xoxb-fixture"), ("xoxb-stored", "Bearer xoxb-stored")):  # the file, or a value
        seen.clear()
        assert relctl.slack(env, token) == code
        assert seen == [(url, bearer) for url in urls]
    if code is None:  # production's own token never asks about staging's channel
        seen.clear()
        assert relctl.slack(relctl.Env("production", tmp_path), "xoxb-stored") is None
        assert [url for url, _ in seen] == [urls[0], urls[2]]


def test_a_failed_kit_upgrade_keeps_one_key_mirror(host: Host) -> None:
    host.seed_legacy()
    assert setup(host, "production")["result"] == "ok"
    host.fail.add("keys")
    assert setup(host, "production")["result"] == "failed"
    assert LEGACY_UNITS[2] not in host.active and f"{PRODUCTION}-keys.timer" in host.active
    assert len(list(host.production.units.glob(f"{PRODUCTION}-keys.*"))) == 2  # the earlier text, put back


@pytest.mark.parametrize("case", ["unchanged", "rotated", "unreadable"])
def test_setup_mirrors_the_slack_token_and_keeps_it_when_the_read_fails(host: Host, case: str) -> None:
    token = host.staging.cfg / "slack-bot-token"
    setup(host)
    token.write_text("xoxb-fixture\n")  # as a hand may leave it: the service strips it, so it is the same token
    token.chmod(0o644)
    inode, host.asked = token.stat().st_ino, []
    host.token = "xoxb-rotated" if case == "rotated" else host.token
    host.fail |= {"ssm"} if case == "unreadable" else set()
    result = setup(host)
    assert result["result"] == "ok" and "xoxb-" not in host.printed
    rotated = case == "rotated"
    assert (token.read_text(), token.stat().st_mode & 0o777) == ("xoxb-rotated" if rotated else "xoxb-fixture\n", 0o600)
    assert (token.stat().st_ino != inode, host.asked) == ((True, ["xoxb-rotated"]) if rotated else (False, []))
    kept = {"name": "slack-token", "ok": False, "ms": 0, "detail": "ReadTimeoutError; kept the token here"}
    checks = {"unchanged": [], "rotated": [WRITTEN], "unreadable": [kept]}[case]
    assert [check for check in result["checks"] if check["name"] == "slack-token"] == checks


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


def test_stop_takes_staging_down_and_off_at_boot_with_systemd_alone_and_never_touches_production(host: Host) -> None:
    setup(host)
    calls = len(host.calls)
    assert (host.act("stop", "--env", "production")["result"], host.calls[calls:]) == ("refused", [])
    assert host.act("stop")["result"] == "ok"  # no unit files yet: nothing is left to start
    ship(host, A)
    config, units = host.staging.config.read_bytes(), [f"{STAGING}.socket", f"{STAGING}.service"]
    calls = len(host.calls)
    stopped = host.act("stop")
    assert (stopped["result"], stopped["commit"], stopped["kit"]) == ("ok", A, relctl.KIT.name)
    assert [call[1:] for call in host.calls[calls:] if call[1] in MUTATING] == [("disable", "--now", u) for u in units]
    assert not ({*units} & (host.enabled | host.active | set(host.running)))
    for fault in ("service-enabled", "socket-empty"):
        host.fail = {fault}
        assert host.act("stop")["result"] == "broken"
    host.fail.clear()
    assert host.act("deploy", "--commit", A, "--restart")["result"] == "deployed"
    assert {*units} <= host.enabled & (host.active | set(host.running)) and host.running[units[1]] == A
    assert host.act("stop")["result"] == "ok"
    assert ship(host, B, broken=True)["result"] == "rolled_back"  # the earlier release again, on the config left
    assert host.running[units[1]] == A and host.staging.config.read_bytes() == config


def test_the_result_line_stays_whole_json_however_many_checks_ran(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    def status(env: Any) -> dict[str, Any]:
        env.checks += [{"name": "verify-local", "ok": False, "ms": 0, "detail": "d" * 200}] * 40
        return {}

    monkeypatch.setattr(relctl, "status", status)
    assert len(host.act("status", lock=False)["checks"]) == 16


# sha256 of each file the kit rendered before the wait existed.
BEFORE = {
    "production": {
        "/etc/aztec-agent-mcp/release.toml": "18a053094b8cbd0658740e9b69ad1431633b0d79d498f50a38c7b284ee60a07d",
        "/etc/systemd/system/aztec-agent-mcp-production-keys.service": (
            "6820e82dfcdf4bba8bba875a555252272ee9e0ffc5a4bc67bcd06b177774428a"
        ),
        "/etc/systemd/system/aztec-agent-mcp-production-keys.timer": (
            "d64c146463def32fe9012ac08bee1a8bf2689205b1f3fe36849465868ff1c683"
        ),
        "/etc/systemd/system/aztec-agent-mcp-production.service": (
            "d3b67ac7a71dbd3bcd6f6bb83da4407e14d4edfe9734c4d08160c57e0f12bef8"
        ),
        "/etc/systemd/system/aztec-agent-mcp-production.socket": (
            "280128b17a5fd1f0b1d880b84bc00e12f30eb3df2aee216b56f9a4217e82dff7"
        ),
        "/etc/caddy/Caddyfile": "184a9fe29c760defd5a4cecec0718b021d7fa8a47b417d5cf904de98cd75e23f",
        "/etc/caddy/aztec-agent-mcp.caddy": "f877330ea7637b8c1cd30980c197eed8056ff2e8eca7a23d1093b8015b8f07d0",
        "/etc/systemd/system/caddy.service.d/aztec-agent-mcp.conf": (
            "68c69b7e82a9cf46719f3e6d50443c7bf823139da5339fd22b9c3d97b59e77a7"
        ),
    },
    "staging": {
        "/etc/aztec-agent-mcp-staging/config.toml": "d3cf5d7ae67e2fc0c56564df11c6c1845e9a2efffdc0721395169b068d3a69d9",
        "/etc/systemd/system/aztec-agent-mcp-staging-keys.service": (
            "f31c1aca12e69c7f431b58dae4fb61f157ab4d0954edfaa03c9dd7787ab06127"
        ),
        "/etc/systemd/system/aztec-agent-mcp-staging-keys.timer": (
            "d64c146463def32fe9012ac08bee1a8bf2689205b1f3fe36849465868ff1c683"
        ),
        "/etc/systemd/system/aztec-agent-mcp-staging.service": (
            "cf8bb1659950926106dd1e3dd8b6858c593eb4c7a0ee7c2ba20fac1af3b1298d"
        ),
        "/etc/systemd/system/aztec-agent-mcp-staging.socket": (
            "d0447de7a8b912fb004eb8cdcca7a62ca6da286e5d1238ce1f7677d481d84feb"
        ),
        "/etc/caddy/Caddyfile": "184a9fe29c760defd5a4cecec0718b021d7fa8a47b417d5cf904de98cd75e23f",
        "/etc/caddy/aztec-agent-mcp-staging.caddy": "51483c2ffe850e3d69ae033ec21b59519516a490645b45db12f4ccd1a4046648",
        "/etc/systemd/system/caddy.service.d/aztec-agent-mcp.conf": (
            "68c69b7e82a9cf46719f3e6d50443c7bf823139da5339fd22b9c3d97b59e77a7"
        ),
    },
}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def test_each_environment_gains_only_the_wait_and_staging_also_its_descriptors() -> None:
    kit = Path("/opt/aztec-agent-mcp-host/kits") / ("0" * 64)
    for name, before in BEFORE.items():
        env = relctl.Env(name)
        files = {str(path): text for path, text in relctl.rendered(env, REPO, kit).items()}
        config = str(env.config)
        assert files[config].endswith("send_message = false\nwake = true\n")
        files[config] = files[config].removesuffix("wake = true\n")
        if name == "staging":
            unit = f"/etc/systemd/system/{STAGING}.service"
            assert files[unit].count("\nLimitNOFILE=512\n") == 1
            files[unit] = files[unit].replace("\nLimitNOFILE=512\n", "\nLimitNOFILE=256\n")
        assert {path: sha(text) for path, text in files.items()} == before
    legacy = relctl.LEGACY_CADDYFILE + relctl.fragment(relctl.Env("production"), False)
    assert sha(legacy) == "a4c482bdbdc03216506695bb3e2958a8c80736586f14fc87af409112547dfe95"


@pytest.mark.parametrize(("env", "wake"), [("staging", True), ("staging", False), ("production", True)])
def test_the_config_the_kit_writes_is_one_the_service_loads_with_its_wait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: str, wake: bool
) -> None:
    monkeypatch.setitem(relctl.ENVS[env], "wake", wake)
    (path := tmp_path / "config.toml").write_text(relctl.config_toml(relctl.Env(env), REPO))
    # Off means no key at all: a release from before the wait refuses `wake = false` too.
    assert load_config(path).wake is wake and ("wake" in tomllib.loads(path.read_text())) is wake


async def test_the_count_line_the_service_writes_is_one_status_shows(
    anyio_backend: str, capsys: pytest.CaptureFixture[str]
) -> None:
    wall = [29_945_766 * 60.0]
    tally = Tally(time.monotonic, lambda: wall[0])
    for method in ("auth.test", "chat.postMessage", "chat.update", "conversations.history", "conversations.replies"):
        tally.started(method)
        tally.limited(method)
    wall[0] += 60
    tally.started("conversations.history")  # the next minute's first call writes the last one's line
    line = capsys.readouterr().err.removesuffix("\n")
    assert re.fullmatch(relctl.SLACK_CALLS, line) and line.count("=") == 5


def count_line(minute: int, calls: int) -> str:
    methods = ("chat.postMessage", "chat.update", "conversations.history", "conversations.replies")
    return f"slack-calls 2026-12-15T{minute // 60:02d}:{minute % 60:02d}Z " + " ".join(
        f"{method}={calls}/{calls // 1000}/{calls}" for method in methods
    )


@pytest.mark.parametrize("env", ["staging", "production"])
def test_status_shows_the_service_s_and_caddy_s_numbers_and_the_last_70_count_lines_cut_to_200_characters(
    host: Host, env: str
) -> None:
    unit = f"aztec-agent-mcp-{env}.service"
    shown = "MainPID=4242\nMemoryCurrent=52428800\nNRestarts=2\nLimitNOFILESoft=512\n"
    host.shown = {unit: shown, "caddy.service": "LimitNOFILESoft=infinity\nMainPID=99\n"}
    for pid, held in ((4242, 7), (99, 3)):
        (fds := host.root / f"proc/{pid}/fd").mkdir(parents=True)
        for fd in range(held):
            (fds / str(fd)).touch()
    lines = [count_line(minute, 123456789 if minute % 2 else minute) for minute in range(100)]  # odd ones past 200
    noise = ["Started the service.", f"{lines[-1]} and text", "slack-calls 2026-12-15T01:40Z text=1/0/1"]
    noise += [lines[-1].replace("2026-", "202\u0666-"), lines[-1].replace("chat.update", "chat.delete")]
    host.journal = "\n".join([*noise, *lines[::-1]]) + "\n"  # newest first, as -n with --grep prints
    result = host.act("status", "--env", env, lock=False)
    grep = ("-n", "70", "--grep", f"^{relctl.SLACK_CALLS}$", "-o", "cat")
    assert ("timeout", "5", "journalctl", "-u", unit, "--since", "-70min", *grep) in host.calls
    assert ("timeout", "5", "systemctl", "show", "-p", "LimitNOFILESoft,MainPID", "caddy.service") in host.calls
    assert result["service"] == {"MemoryCurrent": 52428800, "NRestarts": 2, "LimitNOFILESoft": 512, "open_fds": 7}
    assert result["caddy"] == {"LimitNOFILESoft": None, "open_fds": 3}
    assert len(lines[-1]) > 200 > len(lines[-2])
    assert result["slack_calls"] == [line[:200] for line in lines[30:]]
    # Run Command keeps 24,000 characters of output: the rest is for the facts the script prints before RESULT.
    assert len(host.printed.splitlines()[-1]) < 16_000
    host.journal = f"{lines[1]}\n{lines[0].rsplit(' ', 1)[0]}"  # its timeout cut the read after a whole group
    assert host.act("status", "--env", env, lock=False)["slack_calls"] == [lines[1][:200]]
    host.shown, host.journal = {"caddy.service": "MainPID=77\n"}, ""  # one unknown unit, one whose process ended
    again = host.act("status", "--env", env, lock=False)
    assert (again["service"], again["caddy"]) == (dict.fromkeys(result["service"]), dict.fromkeys(result["caddy"]))


def test_output_that_is_not_utf_8_never_stops_an_action() -> None:
    assert relctl.sh(sys.executable, "-c", "import os; os.write(1, b'ok\\xff')").stdout == "ok\ufffd"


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
    production = relctl.Env("production", host.root)
    production.fragment.parent.mkdir(parents=True, exist_ok=True)
    production.fragment.write_text(relctl.fragment(production, True))
    VERIFY(env, "local")  # once production runs releases, legacy's port is closed and its socket answers
    checker = ("/usr/bin/python3", "-IB", str(relctl.KIT / "verify.py"), "--env", "staging", "--phase", "local")
    tail = ("--production-channel", relctl.ENVS["production"]["channel"])
    others = ("tcp:127.0.0.1:8765", "unix:/run/aztec-agent-mcp/app.sock")  # both are verify.py's choices
    assert seen == [(*checker, "--other", other, *tail) for other in others]
    assert env.checks == [{"name": "tools", "ok": True}] * 2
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
