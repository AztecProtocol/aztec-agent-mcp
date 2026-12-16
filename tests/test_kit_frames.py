"""deployctl's frames with the real host kit: under dash on scratch paths, short of anything that needs root.

The setup frame installs the real kit through the real extractor; the extracted relctl then parses each frame's own
command line with its action stubbed, so a flag one side renames fails here rather than on the host.
"""

import contextlib
import hashlib
import importlib.util
import io
import shlex
import shutil
import subprocess
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from deploy import deployctl
from tests.test_deployctl import REPO, git, record_state, write_local
from tests.test_deployctl import dry_run as dry

ROOT = Path(__file__).resolve().parent.parent
LIST = (
    '/usr/bin/python3 -I -c "import sys, tarfile; print(*sorted(tarfile.open(sys.argv[1]).getnames()), sep=chr(10))"'
    ' "$d/p.tgz"'
)
HOST_PATHS = {"/var/lib/aztec-agent-mcp-host": "var", "/opt/aztec-agent-mcp-host": "opt", "/run/": "run/"}
PRODUCTION = "example-org/example-production"


@pytest.fixture(scope="module")
def clone(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A clone whose origin/main holds the real package, lock and host kit."""
    base = tmp_path_factory.mktemp("real")
    tracked = subprocess.run(["git", "ls-files", "aztec_agent_mcp", "deploy"], cwd=ROOT, capture_output=True, text=True)
    for path in [*tracked.stdout.split(), "pyproject.toml", "uv.lock"]:
        (base / "work" / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, base / "work" / path)
    git(base / "work", "init", "-q", "-b", "main")
    git(base / "work", "add", ".")
    git(base / "work", "commit", "-q", "-m", "release")
    git(base, "clone", "-q", "--bare", "work", "origin.git")
    git(base, "clone", "-q", "origin.git", "clone")
    return base / "clone"


@pytest.fixture
def host(clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    write_local(clone)
    monkeypatch.setattr(deployctl, "ROOT", clone)
    monkeypatch.setattr(deployctl, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(deployctl, "boto3", SimpleNamespace(Session=None))  # a dry run never opens a session
    (tmp_path / "run").mkdir()
    commit = git(clone, "rev-parse", "HEAD")
    return SimpleNamespace(commit=commit, kit=deployctl.build(commit)[2])


def here() -> ModuleType:
    """The kit's relctl as committed here, for what it renders."""
    spec = importlib.util.spec_from_file_location("relctl_here", ROOT / "deploy" / "relctl.py")
    assert spec is not None and spec.loader is not None
    relctl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relctl)
    return relctl


def install(tmp: Path, kit: str) -> Path:
    """Kit K's files where the frames look for them on scratch paths."""
    installed = tmp / "opt" / "kits" / kit
    installed.mkdir(parents=True)
    for name in deployctl.KIT:
        shutil.copyfile(ROOT / "deploy" / name, installed / name)
    return installed / "relctl.py"


def relctl_line(script: str) -> str:
    return script.rstrip("\n").split("\n")[-1]


def run(script: str, tmp: Path, last: str) -> subprocess.CompletedProcess[str]:
    """The frame on scratch paths, its root-only relctl line replaced by `last`; the payload line is left as is."""
    lines, payload = script.rstrip("\n").split("\n"), False
    for i, line in enumerate(lines):
        if not payload:
            for real, local in HOST_PATHS.items():
                line = line.replace(real, f"{tmp}/{local}")
        payload, lines[i] = line.endswith("<<'PAYLOAD'"), line
    return subprocess.run(["dash", "-c", "\n".join([*lines[:-1], last]) + "\n"], capture_output=True, text=True)


def accepted(relctl: Path, line: str, tmp: Path) -> list[tuple[Any, ...]]:
    """What the extracted relctl's own main hands its action for the frame's line, with every action stubbed."""
    spec = importlib.util.spec_from_file_location("kit_relctl", relctl)
    assert spec is not None and spec.loader is not None
    module: ModuleType = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    seen: list[tuple[Any, ...]] = []

    def stub(name: str) -> Any:
        def record(*args: Any) -> str:
            seen.append((name, *args))
            return "ok"

        return record

    for name in ("setup", "deploy", "teardown", "stop", "restore_legacy", "expect"):
        setattr(module, name, stub(name))
    argv = shlex.split(line)
    assert argv[:2] == ["/usr/bin/python3", "-IB"]
    with open(tmp / "lock", "w") as lock, contextlib.redirect_stdout(io.StringIO()):  # keep RESULT off the capture
        argv[argv.index("--lock-fd") + 1] = str(lock.fileno())
        assert module.main(argv[3:], tmp / "host") == 0
    return [(name, *(a.name if isinstance(a, module.Env) else a for a in args)) for name, *args in seen]


def test_the_setup_frame_installs_the_real_kit_and_relctl_accepts_its_line(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    record_state(host, {"kit": None, "kit_commit": None, "commit": None})
    script, notes, _ = dry(capsys, "setup", "--env", "staging", "--commit", host.commit, "--reviewed-kit", host.kit)
    relctl = here()
    for path, text in relctl.rendered(
        relctl.Env("staging"), REPO, Path("/opt/aztec-agent-mcp-host/kits", host.kit)
    ).items():
        assert f"== {path} sha256 {hashlib.sha256(text.encode()).hexdigest()}\n{text}" in notes
    ran = run(script, tmp_path, LIST)  # setup's payload is exactly the four kit files, never the package
    assert (ran.returncode, ran.stdout.split()) == (0, sorted(deployctl.KIT)), ran.stderr
    installed = tmp_path / "opt" / "kits" / host.kit
    expected = {name: (ROOT / "deploy" / name).read_bytes() for name in deployctl.KIT}
    assert {p.name: p.read_bytes() for p in installed.iterdir()} == {**expected, "COMMIT": f"{host.commit}\n".encode()}
    assert list((tmp_path / "var" / "incoming").iterdir()) == []  # the frame's trap removed its run dir
    assert accepted(installed / "relctl.py", relctl_line(script), tmp_path) == [
        ("expect", "staging", "none", None),
        ("setup", "staging", REPO, False),
    ]
    script, _, _ = dry(capsys, "setup", "--env", "staging", "--commit", host.commit, "--keep-caddy")
    assert accepted(installed / "relctl.py", relctl_line(script), tmp_path)[-1] == ("setup", "staging", REPO, True)


def test_the_deploy_frame_delivers_the_release_and_relctl_accepts_deploy_teardown_and_stop(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    record_state(host, {"kit": host.kit, "kit_commit": host.commit, "commit": None})
    script, _, _ = dry(capsys, "deploy", "--env", "staging", "--commit", host.commit)
    missing = run(script, tmp_path, LIST)  # kit K is not installed: the frame refuses before running anything
    assert (missing.returncode, missing.stdout.splitlines()) == (
        1,
        [f'RESULT {{"result":"refused","reason":"kit {host.kit} is not installed: run setup first"}}'],
    )
    assert list((tmp_path / "var" / "incoming").iterdir()) == []  # and its trap removed the run dir
    kit = install(tmp_path, host.kit)
    ran = run(script, tmp_path, LIST)  # deploy's payload is exactly the package and its requirements, never the kit
    package = git(deployctl.ROOT, "ls-files", "aztec_agent_mcp").split()
    assert (ran.returncode, ran.stdout.split()) == (0, sorted([*package, "requirements.host.txt"])), ran.stderr
    assert accepted(kit, relctl_line(script), tmp_path) == [
        ("expect", "staging", host.kit, "none"),
        ("deploy", "staging", host.commit, Path("$d/p.tgz"), False),
    ]
    record_state(host, {"kit": host.kit, "kit_commit": host.commit, "commit": host.commit})
    script, _, _ = dry(capsys, "deploy", "--env", "staging", "--commit", host.commit, "--restart")
    assert accepted(kit, relctl_line(script), tmp_path)[-1] == (
        "deploy",
        "staging",
        host.commit,
        Path("$d/p.tgz"),
        True,
    )
    script, _, _ = dry(capsys, "teardown", "--env", "staging")
    assert accepted(kit, relctl_line(script), tmp_path) == [
        ("expect", "staging", host.kit, host.commit),  # bound to the commit status recorded
        ("teardown", "staging"),
    ]
    script, _, _ = dry(capsys, "stop", "--env", "staging")
    assert accepted(kit, relctl_line(script), tmp_path) == [
        ("expect", "staging", host.kit, host.commit),
        ("stop", ["aztec-agent-mcp-staging.socket", "aztec-agent-mcp-staging.service"]),
    ]


def test_production_setup_installs_the_real_kit_and_lists_what_it_renders_and_the_first_split_writes(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    write_local(deployctl.ROOT, production=PRODUCTION)
    record_state(host, {"kit": None, "kit_commit": None, "commit": None, "caddyfile": "legacy"}, env="production")
    script, notes, _ = dry(capsys, "setup", "--env", "production", "--commit", host.commit, "--reviewed-kit", host.kit)
    relctl = here()
    env = relctl.Env("production")
    files = relctl.rendered(env, PRODUCTION, Path("/opt/aztec-agent-mcp-host/kits", host.kit))
    files["production's fragment, from the split"] = relctl.fragment(env, False)
    for path, text in files.items():
        assert f"== {path} sha256 {hashlib.sha256(text.encode()).hexdigest()}\n{text}" in notes
    ran = run(script, tmp_path, LIST)
    assert (ran.returncode, ran.stdout.split()) == (0, sorted(deployctl.KIT)), ran.stderr
    installed = tmp_path / "opt" / "kits" / host.kit
    assert (installed / "COMMIT").read_text() == f"{host.commit}\n"
    assert accepted(installed / "relctl.py", relctl_line(script), tmp_path) == [
        ("expect", "production", "none", None),
        ("setup", "production", PRODUCTION, False),
    ]


def test_the_adoption_and_restore_legacy_frames_reach_relctl_and_show_the_kits_own_fragment_change(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    relctl, adopting = here(), {"kit": host.kit, "kit_commit": host.commit, "commit": None, "fragment": "tcp"}
    tcp = f"        reverse_proxy {relctl.LEGACY_UPSTREAM}\n"
    unix = f"        reverse_proxy unix/{relctl.Env('production').sock} {{\n"
    record_state(host, adopting, env="production")
    script, notes, _ = dry(capsys, "deploy", "--env", "production", "--commit", host.commit)
    assert f"\n-{tcp}" in notes and f"\n+{unix}" in notes
    kit = install(tmp_path, host.kit)
    ran = run(script, tmp_path, LIST)
    package = git(deployctl.ROOT, "ls-files", "aztec_agent_mcp").split()
    assert (ran.returncode, ran.stdout.split()) == (0, sorted([*package, "requirements.host.txt"])), ran.stderr
    assert accepted(kit, relctl_line(script), tmp_path) == [
        ("expect", "production", host.kit, "none"),
        ("deploy", "production", host.commit, Path("$d/p.tgz"), False),
    ]
    record_state(host, {**adopting, "commit": host.commit, "fragment": "unix"}, env="production")
    script, notes, _ = dry(capsys, "restore-legacy", "--env", "production")
    assert f"\n-{unix}" in notes and f"\n+{tcp}" in notes
    ran = run(script, tmp_path, "echo reached")  # the lock and the kit check pass, with no payload to deliver
    assert (ran.returncode, ran.stdout) == (0, "reached\n"), ran.stderr
    assert accepted(kit, relctl_line(script), tmp_path) == [
        ("expect", "production", host.kit, host.commit),
        ("restore_legacy", "production"),
    ]
