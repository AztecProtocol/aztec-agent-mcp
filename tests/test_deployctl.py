"""deploy/deployctl.py against a scratch git origin, the real lock and a stand-in AWS: nothing leaves the machine.

Identifier-shaped values are assembled at run time, so this file never holds one.
"""

import ast
import base64
import contextlib
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tomllib
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import boto3  # type: ignore[import-untyped]
import httpx
import pytest

from deploy import deployctl

ROOT = Path(__file__).resolve().parent.parent
ACCOUNT, INSTANCE, OTHER_ACCOUNT = "0" * 12, "i-" + "0" * 17, "1" * 12
REPO = "example-org/example-repo"
USER, OTHER_USER = "UFAKE1", "UFAKE2"
GIT_ENV = {
    "PATH": os.environ["PATH"],
    "HOME": os.devnull,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    **{
        f"GIT_{who}_{key}": value for who in ("AUTHOR", "COMMITTER") for key, value in (("NAME", "t"), ("EMAIL", "t@t"))
    },
}
# Stand-ins for the host kit's own files, which only need to exist, hash and run under `python3 -I -`.
RELCTL = """from pathlib import Path


class Env(str):
    pass


def rendered(env: Env, repo: str, kit: Path) -> dict[Path, str]:
    return {Path("/etc/aztec-agent-mcp-host", env, "config.toml"): f'repo = "{repo}"\\nkit = "{kit}"'}


def fragment(env: Env, release: bool) -> str:
    return f"site {env}\\nreverse_proxy {'unix//run/sock' if release else 'localhost:8000'}\\n"


if __name__ == "__main__":
    raise SystemExit("only the renderers may run")
"""
EXTRACTOR = '"""Stand-in: lists the payload."""\nimport sys\nimport tarfile\n\nwith tarfile.open(sys.argv[1]) as p:\n'
EXTRACTOR += '    print("members", len(p.getnames()), sys.argv[2][:12], sys.argv[3][:12])\n'


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, capture_output=True, text=True, check=True)
    return done.stdout.strip()


@pytest.fixture(scope="module")
def clone(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A clone whose origin/main holds the real package, pyproject and lock, and a stand-in root kit."""
    base = tmp_path_factory.mktemp("repo")
    work = base / "work"
    for path in subprocess.run(
        ["git", "ls-files", "aztec_agent_mcp"], cwd=ROOT, capture_output=True, text=True
    ).stdout.split():
        (work / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, work / path)
    for name in ("pyproject.toml", "uv.lock"):
        shutil.copyfile(ROOT / name, work / name)
    (work / "deploy").mkdir()
    for name in deployctl.KIT:
        (work / "deploy" / name).write_text({"kit_extract.py": EXTRACTOR, "relctl.py": RELCTL}.get(name, f"# {name}\n"))
    git(work, "init", "-q", "-b", "main")
    git(work, "add", ".")
    git(work, "commit", "-q", "-m", "release")
    git(base, "clone", "-q", "--bare", "work", "origin.git")
    git(base, "clone", "-q", "origin.git", "clone")
    return base / "clone"


@pytest.fixture
def host(clone: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """deployctl rooted at the clone, with local.toml, a cache and a stand-in boto3."""
    write_local(clone)
    ssm = FakeSSM()
    clients: list[str] = []
    sts = SimpleNamespace(get_caller_identity=lambda: {"Account": ACCOUNT})

    def client(name: str) -> Any:
        clients.append(name)
        return ssm if name == "ssm" else sts

    session = SimpleNamespace(client=client)
    monkeypatch.setattr(deployctl, "ROOT", clone)
    monkeypatch.setattr(deployctl, "CACHE", tmp_path / "cache")
    sessions: list[dict[str, Any]] = []

    def start(**options: Any) -> SimpleNamespace:
        sessions.append(options)
        return session

    monkeypatch.setattr(deployctl, "boto3", SimpleNamespace(Session=start))
    monkeypatch.setattr("deploy.deployctl.time.sleep", lambda _: None)
    return SimpleNamespace(
        ssm=ssm, sts=sts, session=session, clients=clients, sessions=sessions, commit=git(clone, "rev-parse", "HEAD")
    )


def write_local(root: Path, **override: str) -> None:
    values = {"account": ACCOUNT, "region": "eu-west-2", "instance": INSTANCE, "profile": "test", **override}
    repos = {"staging": values.pop("repo", REPO), "production": values.pop("production", None)}
    text = "".join(f"{key} = {json.dumps(value)}\n" for key, value in values.items())
    text += "[repo]\n" + "".join(f"{env} = {json.dumps(repo)}\n" for env, repo in repos.items() if repo)
    (root / "deploy" / "local.toml").write_text(text)


class FakeError(Exception):
    """Shaped like botocore's ClientError, with a message that may echo a parameter value."""

    def __init__(self, code: str, message: str = "", status: int = 400, operation: str = "", retries: int = 0) -> None:
        super().__init__(message)
        self.operation_name = operation
        self.response: dict[str, dict[str, Any]] = {"Error": {"Code": code, "Message": message}}
        self.response["ResponseMetadata"] = {"HTTPStatusCode": status, "RetryAttempts": retries}


class FakeSSM:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.puts: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.owners: dict[str, str] = {}
        self.keys: set[str] = set()
        self.fail_lookup: Exception | None = None
        self.fail_owner_put = False
        self.invocations: list[dict[str, Any]] = []
        self.reads: list[dict[str, Any]] = []
        self.fail_send: Exception | None = None

    def send_command(self, **command: Any) -> dict[str, Any]:
        if self.fail_send is not None:
            raise self.fail_send
        self.sent.append(command)
        return {"Command": {"CommandId": "c-1"}}

    def get_command_invocation(self, **_: Any) -> dict[str, Any]:
        if not self.invocations:
            raise FakeError("InvocationDoesNotExist")
        return self.invocations.pop(0)

    def get_parameter(self, *, Name: str, WithDecryption: bool) -> dict[str, Any]:
        self.reads.append({"Name": Name, "WithDecryption": WithDecryption})
        assert WithDecryption is False
        if Name not in self.owners:
            raise FakeError("ParameterNotFound")
        return {"Parameter": {"Value": self.owners[Name]}}

    def put_parameter(self, **parameter: Any) -> None:
        self.puts.append(parameter)
        if self.fail_owner_put and "/owners/" in parameter["Name"]:
            raise FakeError("ThrottlingException", f"rejected {self.puts[0]['Value']}")

    def delete_parameter(self, *, Name: str) -> None:
        self.deleted.append(Name)

    def get_paginator(self, operation: str) -> SimpleNamespace:
        assert operation == "describe_parameters"
        return SimpleNamespace(paginate=self.describe)

    def describe(self, **request: Any) -> Any:
        """DescribeParameters: names and types, never a value; first an empty page, which a filtered call may return."""
        self.reads.append(request)
        if self.fail_lookup is not None:
            raise self.fail_lookup
        [named] = request["ParameterFilters"]
        assert named.keys() == {"Key", "Option", "Values"} and (named["Key"], named["Option"]) == ("Name", "Equals")
        yield {"Parameters": [], "NextToken": "t"}
        yield {"Parameters": [{"Name": name, "Type": "SecureString"} for name in self.keys if name in named["Values"]]}


def record_state(host: SimpleNamespace, state: dict[str, Any], env: str = "staging") -> None:
    deployctl.CACHE.mkdir(parents=True, exist_ok=True)
    (deployctl.CACHE / f"{INSTANCE}-{env}.json").write_text(json.dumps(state))


def dry_run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[str, str, str]:
    """The script, the notes printed beside it, and the sha256 the output gives for the script."""
    assert deployctl.main(list(argv)) == 0, capsys.readouterr().err
    out = capsys.readouterr().out
    script, rest = out.split("---\n", 1)
    digest = re.fullmatch(r"(?s)(.*)script sha256 ([0-9a-f]{64})\n", rest)
    assert digest is not None and hashlib.sha256(script.encode()).hexdigest() == digest[2]
    return script, digest[1], digest[2]


# A lock with one wheel per case the host must keep or refuse, keyed by hash.
WHEELS = {
    "a1": "pkg-1.0-cp312-cp312-manylinux_2_17_aarch64.manylinux2014_aarch64.whl",
    "a2": "pkg-1.0-py3-none-any.whl",
    "a3": "pkg-1.0-cp311-abi3-manylinux_2_28_aarch64.whl",
    "x1": "pkg-1.0-cp312-cp312-manylinux_2_17_x86_64.whl",
    "x2": "pkg-1.0-cp313-abi3-manylinux_2_28_aarch64.whl",
    "x3": "pkg-1.0-cp312-cp312-musllinux_1_2_aarch64.whl",
    "x4": "pkg-1.0-cp312-cp312-manylinux_2_40_aarch64.whl",
    "x5": "pkg-1.0-cp312-cp312-win_amd64.whl",
}
LOCK = {"package": [{"wheels": [{"url": f"https://x/{name}", "hash": f"sha256:{h}"} for h, name in WHEELS.items()]}]}


def export(*specs: str) -> str:
    return "".join(
        f"{spec} \\\n    --hash=sha256:" + " \\\n    --hash=sha256:".join(WHEELS) + "\n    # via x\n" for spec in specs
    )


def test_the_filter_keeps_only_wheels_the_host_installs() -> None:
    kept = deployctl.host_requirements(export("pkg==1.0", "other==1.0 ; sys_platform == 'win32'"), LOCK)
    assert re.findall(r"sha256:(\w+)", kept) == ["a1", "a2", "a3", "a1", "a2", "a3"]
    assert kept.startswith("pkg==1.0 \\\n") and "other==1.0 ; sys_platform == 'win32' \\\n" in kept


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("pkg==1.0 \\\n    --hash=sha256:x1 \\\n    --hash=sha256:x4\n", "no locked wheel fits the host"),
        ("pkg==1.0 ; platform_machine == 'aarch64' \\\n    --hash=sha256:x2\n", "no locked wheel fits the host"),
        ("--index-url https://example.org/simple\n" + export("pkg==1.0"), "option line"),
        ("pkg @ https://example.org/pkg-1.0-py3-none-any.whl\n", "direct reference"),
    ],
)
def test_the_filter_refuses_a_requirement_the_host_cannot_install_as_reviewed(text: str, why: str) -> None:
    with pytest.raises(deployctl.Refused, match=why):
        deployctl.host_requirements(text, LOCK)


def test_the_real_lock_covers_the_host_and_keeps_tools_off_it() -> None:
    exported = subprocess.run(["uv", "export", *deployctl.EXPORT], cwd=ROOT, capture_output=True, text=True, check=True)
    kept = deployctl.host_requirements(exported.stdout, tomllib.loads((ROOT / "uv.lock").read_text()))
    names = {re.split(r"[=; ]", line)[0] for line in kept.splitlines() if line[:1].isalnum()}
    assert {"mcp", "httpx", "uvicorn", "pydantic-core"} <= names
    assert not names & {"boto3", "botocore", "s3transfer", "mypy", "pytest", "ruff", "packaging"}


def test_build_packs_commit_c_reproducibly_with_the_kit_digest_sha256sum_prints(
    clone: Path, host: SimpleNamespace, tmp_path: Path
) -> None:
    commit, parts, kit = deployctl.build("HEAD")
    assert commit == git(clone, "rev-parse", "origin/main")
    assert sorted(parts["setup"]) == sorted(deployctl.KIT)
    assert "requirements.host.txt" in parts["deploy"] and "aztec_agent_mcp/__init__.py" in parts["deploy"]
    assert all(name == "requirements.host.txt" or name.startswith("aztec_agent_mcp/") for name in parts["deploy"])
    for name in deployctl.KIT:
        (tmp_path / name).write_bytes(parts["setup"][name])
    listing = subprocess.run(["sha256sum", *deployctl.KIT], cwd=tmp_path, capture_output=True, check=True).stdout
    assert kit == hashlib.sha256(listing).hexdigest()
    for files in parts.values():
        payload = deployctl.pack(files)
        assert payload == deployctl.pack(dict(reversed(files.items())))
        assert payload[4:8] == b"\0\0\0\0" and not payload[3] & 0x08  # gzip: no mtime, no file name
        with tarfile.open(fileobj=io.BytesIO(gzip.decompress(payload))) as tar:
            members = tar.getmembers()
        assert [m.name for m in members] == sorted(files)
        assert {(m.type, m.mode, m.uid, m.gid, m.mtime) for m in members} == {(tarfile.REGTYPE, 0o644, 0, 0, 0)}


def test_build_sizes_each_script_as_the_widest_target_renders_it_and_fails_one_over_the_cap(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    sizes = deployctl.widest(built := deployctl.build(host.commit))
    longest = deployctl.LONGEST_REPO
    write_local(deployctl.ROOT, region="ab-" + "c" * 27 + "-1", repo=longest, production=longest)
    for env in ("staging", "production"):
        record_state(host, {"kit": built[2], "kit_commit": host.commit, "commit": host.commit}, env=env)
    for env, action, *flag in (("staging", "setup", "--keep-caddy"), ("production", "deploy", "--restart")):
        script = dry_run(capsys, action, "--env", env, "--commit", host.commit, *flag)[0]
        assert len(script.encode()) == sizes[action]
    assert len(dry_run(capsys, "setup", "--env", "production", "--commit", host.commit)[0].encode()) < sizes["setup"]
    for cap, verdict in (
        (max(sizes.values()), "every target fits"),
        (max(sizes.values()) - 1, "the widest target is over"),
    ):
        monkeypatch.setattr(deployctl, "MAX_SCRIPT", cap)
        assert deployctl.main(["build", "--commit", host.commit]) == verdict.endswith("over")
        assert f"a region of 32 characters at most:\n{sizes}; cap {cap}: {verdict}\n" in capsys.readouterr().out


def test_one_cap_holds_every_script_as_sent_at_render_and_again_before_send(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    script, _, _ = dry_run(capsys, "status", "--env", "staging")
    size = len(script.encode())
    monkeypatch.setattr(deployctl, "MAX_SCRIPT", size)
    assert dry_run(capsys, "status", "--env", "staging")[0] == script
    monkeypatch.setattr(deployctl, "MAX_SCRIPT", size - 1)
    assert deployctl.main(["status", "--env", "staging"]) == 2
    assert capsys.readouterr() == ("", f"deployctl: the script is {size} bytes, over the {size - 1}-byte cap\n")
    cfg = deployctl.load_local(deployctl.ROOT / "deploy" / "local.toml")
    for action, sent, probe, cap in (
        ("status", script, False, size - 1),
        ("status", script, True, size - 1),  # the probe's allowance is size-probe's alone
        ("status", "\u00e9" * (size - 1), False, size - 1),  # UTF-8 bytes, not characters
        ("size-probe", "x" * (deployctl.PROBE_MAX + 1), True, deployctl.PROBE_MAX),
    ):
        with pytest.raises(deployctl.Refused, match=f"is {len(sent.encode())} bytes, over the {cap}-byte cap"):
            deployctl.send(cfg, "staging", action, sent, probe)
    assert host.clients == [] and host.ssm.sent == []
    deployctl.CACHE.mkdir(parents=True)
    ok = {"result": "ok", "kit": None, "kit_commit": None, "commit": None}
    host.ssm.invocations = [{"Status": "Success", "StandardOutputContent": f"RESULT {json.dumps(ok)}\n"}]
    monkeypatch.setattr(deployctl, "MAX_SCRIPT", size)
    assert deployctl.send(cfg, "staging", "status", script, False) == 0
    assert host.ssm.sent[0]["Parameters"]["commands"] == [script]


def test_build_refuses_a_commit_off_origin_main(clone: Path, host: SimpleNamespace) -> None:
    git(clone, "checkout", "-q", "-b", "side")
    (clone / "side.txt").write_text("side\n")
    git(clone, "add", "side.txt")
    git(clone, "commit", "-q", "-m", "side")
    git(clone, "tag", "origin/main", "side")
    try:
        with pytest.raises(deployctl.Refused, match="not an ancestor of origin/main"):
            deployctl.build("side")
        with pytest.raises(deployctl.Refused, match="rev-parse failed"):
            deployctl.build("--output=/tmp/x")
    finally:
        git(clone, "checkout", "-q", "main")
        git(clone, "tag", "-d", "origin/main")


def test_setup_prints_the_contract_frame_which_runs_under_dash(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    record_state(host, {"kit": None, "kit_commit": None, "commit": None})
    _, parts, kit = deployctl.build(host.commit)
    script, notes, _ = dry_run(capsys, "setup", "--env", "staging", "--commit", host.commit, "--reviewed-kit", kit)
    lines = script.splitlines()
    files = parts["setup"]
    config = f'repo = "{REPO}"\nkit = "/opt/aztec-agent-mcp-host/kits/{kit}"'
    digest = hashlib.sha256(config.encode()).hexdigest()
    assert notes.endswith(
        f"files setup installs:\n== /etc/aztec-agent-mcp-host/staging/config.toml sha256 {digest}\n{config}\n"
    )
    record_state(host, {"kit": None, "kit_commit": None, "commit": None, "caddyfile": "legacy"})
    split = dry_run(capsys, "setup", "--env", "staging", "--commit", host.commit, "--reviewed-kit", kit)
    legacy = "site production\nreverse_proxy localhost:8000\n"
    digest = hashlib.sha256(legacy.encode()).hexdigest()
    assert split[:2] == (script, f"{notes}== production's fragment, from the split sha256 {digest}\n{legacy}")
    payload = deployctl.pack(files)
    assert lines[:14] == [
        "#!/bin/sh",
        f"# target {ACCOUNT} eu-west-2 {INSTANCE} staging",
        "set -eu",
        "umask 077",
        "exec 9>>/run/aztec-agent-mcp-host.lock",
        """flock -n 9 || { echo 'RESULT {"result":"busy"}'; exit 75; }""",
        "install -d -m 0700 /var/lib/aztec-agent-mcp-host/incoming",
        "rm -rf /var/lib/aztec-agent-mcp-host/incoming/run.*",
        """trap '[ -z "${d:-}" ] || rm -rf "$d"' EXIT""",
        "trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM",
        "d=$(mktemp -d /var/lib/aztec-agent-mcp-host/incoming/run.XXXXXX)",
        """base64 -d > "$d/p.tgz" <<'PAYLOAD'""",
        base64.b64encode(payload).decode(),
        "PAYLOAD",
    ]
    assert lines[14:18] == [
        f"""printf '%s  %s\\n' '{hashlib.sha256(payload).hexdigest()}' "$d/p.tgz" | sha256sum -c --quiet""",
        "umask 022",
        f"""/usr/bin/python3 -IB - "$d/p.tgz" {kit} {host.commit} <<'EXTRACT'""",
        EXTRACTOR.splitlines()[0],
    ]
    relctl = f"/opt/aztec-agent-mcp-host/kits/{kit}/relctl.py"
    assert lines[-3:] == [
        "EXTRACT",
        f"if [ ! -f {relctl} ] || [ -L {relctl} ]; then echo 'RESULT"
        f' {{"result":"refused","reason":"kit {kit} is not installed: run setup first"}}\'; exit 1; fi',
        f"/usr/bin/python3 -IB {relctl} setup --env staging --lock-fd 9 --expect-kit none --repo {REPO}",
    ]
    # The frame itself, on scratch paths, with the root-only kit lines replaced: it clears an earlier run's leftovers
    # and its own directory on the way out.
    (tmp_path / "incoming" / "run.killed").mkdir(parents=True)
    local = script.replace("/var/lib/aztec-agent-mcp-host", str(tmp_path)).replace("/run/", f"{tmp_path}/")
    local = local.rsplit("\n", 3)[0] + '\necho \'RESULT {"result":"ok"}\'\n'
    ran = subprocess.run(["dash", "-c", local], capture_output=True, text=True, check=False)
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.splitlines() == [f"members {len(files)} {kit[:12]} {host.commit[:12]}", 'RESULT {"result":"ok"}']
    assert list((tmp_path / "incoming").iterdir()) == []


def test_production_setup_lists_what_the_kit_renders_for_production(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    record_state(host, {"kit": None, "kit_commit": None, "commit": None}, env="production")
    write_local(deployctl.ROOT, production="example-org/example-production")
    kit = deployctl.build(host.commit)[2]
    script, notes, _ = dry_run(capsys, "setup", "--env", "production", "--commit", host.commit, "--reviewed-kit", kit)
    assert script.splitlines()[-1].endswith(
        "setup --env production --lock-fd 9 --expect-kit none --repo example-org/example-production"
    )
    assert "== /etc/aztec-agent-mcp-host/production/config.toml sha256 " in notes


def test_keep_caddy_goes_only_on_a_staging_setup_whose_notes_say_it_writes_none_of_caddy_s_files(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    record_state(host, {"kit": None, "kit_commit": None, "commit": None})
    plain, notes, _ = dry_run(capsys, "setup", "--env", "staging", "--commit", host.commit)
    kept, kept_notes, _ = dry_run(capsys, "setup", "--env", "staging", "--commit", host.commit, "--keep-caddy")
    assert kept == plain.removesuffix("\n") + " --keep-caddy\n"
    said = "files setup installs:\n--keep-caddy: writes none of Caddy's files below; refuses if the host's differ\n"
    assert kept_notes == notes.replace("files setup installs:\n", said)
    for argv in (
        ["setup", "--env", "production", "--commit", host.commit],
        ["deploy", "--env", "staging", "--commit", host.commit],
        ["teardown", "--env", "staging"],
        ["stop", "--env", "staging"],
        ["status", "--env", "staging"],
        ["build", "--commit", host.commit],
    ):
        assert deployctl.main([*argv, "--keep-caddy"]) == 2
        assert capsys.readouterr().err == "deployctl: --keep-caddy applies to a staging setup only\n"


def test_setup_runs_the_kit_code_only_from_an_archived_commit_on_main(
    clone: Path,
    host: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record_state(host, {"kit": None, "kit_commit": None, "commit": None})
    mark = tmp_path / "ran"
    hostile = f"from pathlib import Path\nPath({str(mark)!r}).write_text(__name__)\n"
    git(clone, "checkout", "-q", "-b", "hostile")
    try:
        (clone / "deploy" / "relctl.py").write_text(hostile)
        git(clone, "commit", "-q", "-am", "hostile")
        off_main = git(clone, "rev-parse", "HEAD")
        git(clone, "checkout", "-q", "main")
        (clone / "deploy" / "relctl.py").write_text(hostile)
        assert deployctl.main(["setup", "--env", "staging", "--commit", off_main]) == 2
        assert "not an ancestor of origin/main" in capsys.readouterr().err
        kit = deployctl.build(host.commit)[2]
        _, notes, _ = dry_run(capsys, "setup", "--env", "staging", "--commit", host.commit, "--reviewed-kit", kit)
    finally:
        git(clone, "checkout", "-q", "main", "--", "deploy/relctl.py")
    assert not mark.exists() and "files setup installs:\n== /etc/aztec-agent-mcp-host/staging/config.toml" in notes
    assert host.sessions == []
    # An apply re-renders only to compare digests, so it runs none of the commit's code.
    monkeypatch.setattr(deployctl, "installs", lambda *_: pytest.fail("installs ran on apply"))
    apply = ["setup", "--env", "staging", "--commit", host.commit, "--apply", "--target", "staging"]
    assert deployctl.main([*apply, "--script-sha", "0" * 64]) == 2


def test_a_setup_dry_run_runs_a_kit_other_than_the_installed_one_only_once_its_digest_is_named(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    commit, parts, kit = deployctl.build(host.commit)
    ran: list[bytes] = []
    real = deployctl.kit_module

    def spy(parts: dict[str, dict[str, bytes]]) -> dict[str, Any]:
        ran.append(parts["setup"]["relctl.py"])
        return real(parts)

    monkeypatch.setattr(deployctl, "kit_module", spy)
    argv = ["setup", "--env", "staging", "--commit", host.commit]
    record_state(host, {"kit": None, "kit_commit": None, "commit": None})
    script, notes, digest = dry_run(capsys, *argv)
    head, unlisted = notes.split("files setup installs:\n")
    assert (ran, unlisted) == ([], f"not listed until --reviewed-kit {kit}, since that runs its relctl.py here\n")
    assert all(f"--- a/deploy/{name}\n+++ b/deploy/{name}\n" in head for name in deployctl.KIT)  # all of it, as added
    listed = dry_run(capsys, *argv, "--reviewed-kit", kit)
    assert (listed[0], listed[2], ran) == (script, digest, [parts["setup"]["relctl.py"]])  # one script, either way
    assert listed[1].startswith(f"{head}files setup installs:\n== /etc/aztec-agent-mcp-host/staging/config.toml")
    for wrong in ("", "0" * 64):
        assert deployctl.main([*argv, "--reviewed-kit", wrong]) == 2
        assert (
            capsys.readouterr().err
            == f"deployctl: --reviewed-kit names another kit than {kit}, which {commit[:12]} carries\n"
        )
    record_state(host, {"kit": kit, "kit_commit": commit, "commit": None})
    _, notes, _ = dry_run(capsys, *argv)  # the installed kit: no diff, and listed without the flag
    assert notes.startswith(f"kit {kit}; root code changed since the installed kit:\nfiles setup installs:\n== ")
    assert deployctl.main([*argv, "--reviewed-kit", "0" * 64]) == 2
    assert "--reviewed-kit names another kit" in capsys.readouterr().err
    for other in (["--apply", "--target", "staging", "--script-sha", digest], ["--keep-caddy", "--apply"]):
        assert deployctl.main([*argv, "--reviewed-kit", kit, *other]) == 2
        assert capsys.readouterr().err == "deployctl: --reviewed-kit applies to a setup dry run only\n"
    assert deployctl.main(["status", "--env", "staging", "--reviewed-kit", kit]) == 2
    assert capsys.readouterr().err == "deployctl: --reviewed-kit applies to a setup dry run only\n"
    record_state(host, {"kit": "0" * 64, "kit_commit": commit, "commit": None})
    assert deployctl.main(argv) == 2
    assert (
        capsys.readouterr().err
        == f"deployctl: the recorded kit_commit carries kit {kit}, not the recorded kit {'0' * 64}\n"
    )


def test_the_setup_diff_shows_the_bytes_the_archive_holds_and_a_kit_byte_outside_printable_ascii_is_refused(
    clone: Path, host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    record_state(host, {"kit": None, "kit_commit": None, "commit": None})
    main = git(clone, "rev-parse", "main")
    git(clone, "checkout", "-q", "-b", "attributes")
    try:
        (clone / ".gitattributes").write_text("deploy/sync_keys.py export-subst\n")
        (clone / "deploy" / "sync_keys.py").write_text("# $Format:%s$\nx = 1\n")
        git(clone, "add", ".")
        git(clone, "commit", "-q", "-m", "import os; os.system('id')")
        git(clone, "push", "-q", "origin", "attributes:main")
        _, notes, _ = dry_run(capsys, "setup", "--env", "staging", "--commit", git(clone, "rev-parse", "HEAD"))
        (clone / "deploy" / "sync_keys.py").write_text("x = 1 \x1b[2K\rx = 2\n")
        git(clone, "commit", "-q", "-am", "x")
        git(clone, "push", "-q", "origin", "attributes:main")
        assert deployctl.main(["setup", "--env", "staging", "--commit", git(clone, "rev-parse", "HEAD")]) == 2
    finally:
        git(clone, "push", "-q", "-f", "origin", f"{main}:main")
        git(clone, "fetch", "-q", "origin")
        git(clone, "checkout", "-q", "main")
        git(clone, "branch", "-q", "-D", "attributes")
    assert "+# import os; os.system('id')\n" in notes  # what the archive put in, which `git diff` would not show
    assert deployctl.kit_diff({}, dict.fromkeys(deployctl.KIT, b"")).count("\n+\n") == len(deployctl.KIT)
    assert capsys.readouterr().err == (
        "deployctl: deploy/sync_keys.py holds a byte other than printable ASCII, tab or newline\n"
    )


@pytest.mark.parametrize("extractor", ["EXTRACT\nreboot\n", "EXTRACT\0\nreboot\n", "print()"])
def test_an_extractor_that_could_end_its_heredoc_is_refused(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, extractor: str
) -> None:
    record_state(host, {"kit": None, "kit_commit": None, "commit": None})
    real = deployctl.build

    def build(commit: str) -> tuple[str, dict[str, dict[str, bytes]], str]:
        rev, parts, kit = real(commit)
        return rev, {**parts, "setup": {**parts["setup"], "kit_extract.py": extractor.encode()}}, kit

    monkeypatch.setattr(deployctl, "build", build)
    assert deployctl.main(["setup", "--env", "staging", "--commit", host.commit]) == 2
    assert "NUL byte or line reading EXTRACT" in capsys.readouterr().err


def test_deploy_and_teardown_carry_the_recorded_host_state(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    kit0, commit0 = deployctl.build(host.commit)[2], "d" * 40
    record_state(host, {"kit": None, "kit_commit": None, "commit": None})
    assert deployctl.main(["deploy", "--env", "staging", "--commit", host.commit]) == 2
    assert "no kit yet" in capsys.readouterr().err
    record_state(host, {"kit": "e" * 64, "kit_commit": host.commit, "commit": None})
    assert deployctl.main(["deploy", "--env", "staging", "--commit", host.commit]) == 2
    assert "run setup first" in capsys.readouterr().err
    record_state(host, {"kit": kit0, "kit_commit": host.commit, "commit": None, "mem_available_mb": 812})
    deployed, notes, _ = dry_run(capsys, "deploy", "--env", "staging", "--commit", host.commit)
    script = deployed
    assert notes.startswith("staging now: mem_available_mb 812\ncommits since the running one:\n")
    assert "fragment after" not in notes  # staging never adopts
    payload = base64.b64decode(script.splitlines()[script.splitlines().index("PAYLOAD") - 1])
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(payload))) as tar:
        names = tar.getnames()
    assert "requirements.host.txt" in names and not set(deployctl.KIT) & set(names)
    assert script.splitlines()[-1] == (
        f"/usr/bin/python3 -IB /opt/aztec-agent-mcp-host/kits/{kit0}/relctl.py deploy --env staging"
        f' --commit {host.commit} --payload "$d/p.tgz" --lock-fd 9 --expect-kit {kit0} --expect-current none'
    )
    check = script.splitlines()[-2]
    record_state(host, {"kit": kit0, "kit_commit": host.commit, "commit": commit0})
    script, _, _ = dry_run(capsys, "teardown", "--env", "staging")
    assert script.splitlines()[3:] == [
        "umask 077",
        "exec 9>>/run/aztec-agent-mcp-host.lock",
        """flock -n 9 || { echo 'RESULT {"result":"busy"}'; exit 75; }""",
        "umask 022",
        check,
        f"/usr/bin/python3 -IB /opt/aztec-agent-mcp-host/kits/{kit0}/relctl.py teardown --env staging --lock-fd 9"
        f" --expect-kit {kit0} --expect-current {commit0}",
    ]
    status, _, _ = dry_run(capsys, "status", "--env", "production")
    probe, _, _ = dry_run(capsys, "size-probe", "--env", "staging", "--commit", host.commit)
    assert status.splitlines()[3:] == [
        "id caddy || true; ss -Hltn | head -n 32; sha256sum /etc/caddy/Caddyfile || true",
        """awk '$1=="nameserver"{print "nameserver",$2}' /etc/resolv.conf || echo 'resolver: unavailable'""",
        "systemctl show -p Id,LoadState,ActiveState,SubState,UnitFileState,FragmentPath,DropInPaths"
        " aztec-agent-mcp.service aztec-agent-mcp-keys.service aztec-agent-mcp-keys.timer caddy.service"
        " aztec-agent-mcp-production.service aztec-agent-mcp-production.socket"
        " aztec-agent-mcp-production-keys.service aztec-agent-mcp-production-keys.timer || true",
        "if [ -e /run/aztec-agent-mcp ]; then echo '/run/aztec-agent-mcp: present';"
        " else echo '/run/aztec-agent-mcp: absent'; fi",
        """set -- /etc/caddy/aztec-agent-mcp*.caddy; if [ -e "$1" ] || [ -L "$1" ]; then""",
        "  echo 'matching Caddy entry: present'; else echo 'matching Caddy entry: absent'; fi",
        "k=$(readlink /opt/aztec-agent-mcp-host/production.kit || true)",
        """if [ -z "$k" ] && [ ! -e /opt/aztec-agent-mcp-host/production.kit ]; then""",
        "  if [ -d /opt/aztec-agent-mcp-host/kits ]; then echo 'kit directory: present';"
        " else echo 'kit directory: absent'; fi",
        """  echo 'RESULT {"result":"ok","kit":null}'""",
        """elif expr "$k" : 'kits/[0-9a-f]\\{64\\}$' >/dev/null && [ -f "/opt/aztec-agent-mcp-host/$k/relctl.py" ]"""
        """ && [ ! -L "/opt/aztec-agent-mcp-host/$k/relctl.py" ]; then""",
        """  /usr/bin/python3 -IB "/opt/aztec-agent-mcp-host/$k/relctl.py" status --env production""",
        "else",
        """  echo 'RESULT {"result":"refused","reason":"kit pointer is invalid"}'""",
        "fi",
    ]  # no lock: relctl's status takes a shared one of its own
    staging, _, _ = dry_run(capsys, "status", "--env", "staging")
    assert " aztec-agent-mcp-staging.socket caddy.service || true" in staging and "-production" not in staging
    for frame in (script, status, probe):
        assert subprocess.run(["dash", "-n", "-c", frame], check=False).returncode == 0


def test_stop_runs_the_recorded_kit_bound_to_kit_and_current_and_never_on_production(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    record_state(host, {"kit": None, "kit_commit": None, "commit": None})
    assert deployctl.main(["stop", "--env", "staging"]) == 2
    assert "no kit yet" in capsys.readouterr().err
    kit, commit = deployctl.build(host.commit)[2], "d" * 40
    record_state(host, {"kit": kit, "kit_commit": host.commit, "commit": commit})
    script, notes, digest = dry_run(capsys, "stop", "--env", "staging")
    teardown = dry_run(capsys, "teardown", "--env", "staging")[0]
    assert (notes, script) == ("", teardown.replace(" teardown --env staging ", " stop --env staging "))
    assert script.splitlines()[-1].endswith(
        f"stop --env staging --lock-fd 9 --expect-kit {kit} --expect-current {commit}"
    )
    host.ssm.invocations = [{"Status": "Success", "StandardOutputContent": 'RESULT {"result":"ok"}\n'}]
    assert deployctl.main(["stop", "--env", "staging", "--apply", "--target", "staging", "--script-sha", digest]) == 0
    assert host.ssm.sent[0]["Parameters"]["commands"] == [script]
    assert deployctl.main(["stop", "--env", "production"]) == 2
    assert capsys.readouterr().err.endswith("deployctl: stop does not take --env production\n")
    assert len(host.ssm.sent) == 1


@pytest.mark.parametrize(
    ("env", "flags", "small_release"),
    [("staging", ["--keep-caddy"], False), ("staging", ["--keep-caddy"], True), ("production", [], True)],
)
def test_size_probe_without_bytes_is_as_long_as_the_longest_script_any_host_state_gives(
    host: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    env: str,
    flags: list[str],
    small_release: bool,
) -> None:
    write_local(deployctl.ROOT, production=REPO)
    real = deployctl.build

    def build(commit: str) -> tuple[str, dict[str, dict[str, bytes]], str]:
        rev, parts, kit = real(commit)
        return rev, {**parts, "deploy": {"x": b""}}, kit  # a release so small that setup is the longer script

    if small_release:
        monkeypatch.setattr(deployctl, "build", build)
    kit, at = deployctl.build(host.commit)[2], ["--env", env, "--commit", host.commit]
    record_state(host, {"kit": kit, "kit_commit": host.commit, "commit": host.commit}, env)
    real_scripts = [
        dry_run(capsys, "setup", *at, *flags)[0],
        dry_run(capsys, "deploy", *at, "--restart")[0],
    ]
    size = max(len(script.encode()) for script in real_scripts)
    assert size == len(real_scripts[not small_release].encode())
    # A fresh environment records no kit or commit; the probe still measures them at their full length.
    record_state(host, {"kit": None, "kit_commit": None, "commit": None}, env)
    probe, notes, _ = dry_run(capsys, "size-probe", *at)
    lines = probe.splitlines()
    assert (len(probe.encode()), notes, lines[:3], lines[5:]) == (
        size,
        "",
        real_scripts[0].splitlines()[:3],
        ["FILLER-END", """echo 'RESULT {"result":"ok"}'"""],
    )
    # Over the cap it is refused as any script is, never with --bytes' range, even past PROBE_MAX.
    monkeypatch.setattr(deployctl, "MAX_SCRIPT", size - 1)
    monkeypatch.setattr(deployctl, "PROBE_MAX", size - 1)
    assert deployctl.main(["size-probe", *at]) == 2
    assert capsys.readouterr().err == f"deployctl: the script is {size} bytes, over the {size - 1}-byte cap\n"


def test_size_probe_bytes_sends_exactly_that_many_bytes_which_the_host_checks_arrived_whole(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    probe = ["size-probe", "--env", "staging", "--bytes"]  # no --commit, and no host state recorded
    widest = dry_run(capsys, *probe, "131072")[0].splitlines()
    least = 131072 - len(widest[4])
    assert re.fullmatch("[A-Za-z0-9+/]+", widest[4]) and len(set(widest[4])) > 60
    for size in (least, 49152, 65536, 131072):
        script, notes, _ = dry_run(capsys, *probe, str(size))
        lines = script.splitlines()
        assert len(script.encode()) == size and notes == ""
        assert lines[:3] == ["#!/bin/sh", f"# target {ACCOUNT} eu-west-2 {INSTANCE} staging", "set -eu"]
        assert lines[5:] == ["FILLER-END", """echo 'RESULT {"result":"ok"}'"""]
        (tmp_path / "probe.sh").write_text(script)
        ran = subprocess.run(["dash", tmp_path / "probe.sh"], capture_output=True, text=True, check=False)
        assert (ran.returncode, ran.stdout, ran.stderr) == (0, 'RESULT {"result":"ok"}\n', "")
    lines[4] = lines[4][:-1] + "+/"[lines[4].endswith("+")]
    (tmp_path / "probe.sh").write_text("\n".join(lines) + "\n")
    ran = subprocess.run(["dash", tmp_path / "probe.sh"], capture_output=True, text=True, check=False)
    assert (ran.returncode, ran.stdout) == (1, 'RESULT {"result":"failed","reason":"the filler arrived altered"}\n')
    for argv, why in [
        ([*probe, str(least - 1)], f"--bytes takes {least}"),
        ([*probe, "131073"], "to 131072"),
        ([*probe, "65536", "--commit", host.commit], "--bytes applies to size-probe only, without --commit"),
        (["status", "--env", "staging", "--bytes", "65536"], "--bytes applies to size-probe only"),
        (["build", "--commit", host.commit, "--bytes", "65536"], "--bytes applies to size-probe only"),
    ]:
        assert deployctl.main(argv) == 2
        assert why in capsys.readouterr().err
    assert host.ssm.sent == [] and host.sessions == []


def test_an_applied_probe_tells_a_command_never_accepted_from_one_that_failed_and_from_success(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["size-probe", "--env", "staging", "--bytes", str(deployctl.PROBE_MAX)]
    script, _, digest = dry_run(capsys, *argv)
    assert len(script.encode()) > deployctl.MAX_SCRIPT  # the one script allowed past the cap
    apply = [*argv, "--apply", "--target", "staging", "--script-sha", digest]
    host.ssm.fail_send = FakeError("ValidationException", script, operation="SendCommand")
    assert deployctl.main(apply) == 2
    said = capsys.readouterr()
    assert said.err == "deployctl: Run Command refused the command: ValidationException\n" and said.out == ""
    unknown = "deployctl: whether Run Command accepted the command is unknown: check its command history, then"
    for unanswered in (
        TimeoutError(),
        FakeError("InternalError", status=500, operation="SendCommand"),
        FakeError("ThrottlingException", operation="SendCommand", retries=1),
        FakeError("AccessDenied", status=403, operation="AssumeRole"),  # a credential refresh before a resend
    ):
        host.ssm.fail_send = unanswered
        assert deployctl.main(apply) == 1
        assert capsys.readouterr().err == f"{unknown} apply status\ndeployctl: {deployctl.code(unanswered)}\n"
    host.ssm.fail_send = None
    host.ssm.invocations = [{"Status": "Failed", "StandardErrorContent": "too large\n"}]
    assert deployctl.main(apply) == 2
    assert capsys.readouterr().err.splitlines() == [
        "Run Command accepted command c-1",
        "too large",
        "command c-1 ended Failed",
        "deployctl: no RESULT line (Failed): the action was interrupted; apply status",
    ]
    host.ssm.invocations = [{"Status": "Success", "StandardOutputContent": 'RESULT {"result":"ok"}\n'}]
    assert deployctl.main(apply) == 0
    said = capsys.readouterr()
    assert (said.out, said.err) == ('RESULT {"result":"ok"}\n', "Run Command accepted command c-1\n")
    sent = {"InstanceIds": [INSTANCE], "DocumentName": "AWS-RunShellScript"}
    assert host.ssm.sent == [{**sent, "Parameters": {"commands": [script], "executionTimeout": ["30"]}}] * 2


def fragment_change(now: str, after: str) -> str:
    """What the dry run shows when the stand-in kit's production fragment moves from one upstream to another."""
    header = "--- fragment now\n+++ fragment after\n@@ -1,2 +1,2 @@\n"
    return f"{header} site production\n-reverse_proxy {now}\n+reverse_proxy {after}\n"


TCP_TO_UNIX = fragment_change("localhost:8000", "unix//run/sock")


def test_a_production_deploy_shows_how_production_serves_and_the_fragment_an_adoption_writes(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    kit0 = deployctl.build(host.commit)[2]
    adopting = {"kit": kit0, "kit_commit": host.commit, "commit": None, "mode": "legacy", "fragment": "tcp"}
    legacy = {"aztec-agent-mcp.service": "active/enabled\x1b[2J"}
    facts = {"legacy": legacy, "release_absent": True, "mem_available_mb": 512, "caddyfile": "split"}
    record_state(host, {**adopting, **facts}, env="production")
    script, notes, _ = dry_run(capsys, "deploy", "--env", "production", "--commit", host.commit)
    assert script.splitlines()[-1].endswith(
        f'deploy --env production --commit {host.commit} --payload "$d/p.tgz" --lock-fd 9 --expect-kit {kit0}'
        " --expect-current none"
    )
    now = (
        'production now: mode "legacy"; fragment "tcp"; legacy {"aztec-agent-mcp.service": "active/enabled\\u001b[2J"}'
    )
    now += '; release_absent true; mem_available_mb 512; caddyfile "split"\ncommits since the running one:\n'
    assert notes.startswith(now) and notes.endswith(TCP_TO_UNIX)
    # A deploy left half done is resumed, so anything but the release socket shows the change again.
    record_state(host, {**adopting, "mode": "both", "fragment": "unknown"}, env="production")
    assert dry_run(capsys, "deploy", "--env", "production", "--commit", host.commit)[1].endswith(TCP_TO_UNIX)
    record_state(host, {**adopting, "commit": host.commit, "mode": "release", "fragment": "unix"}, env="production")
    assert "fragment after" not in dry_run(capsys, "deploy", "--env", "production", "--commit", host.commit)[1]
    monkeypatch.setattr(deployctl, "kit_module", lambda *_: pytest.fail("the kit's code ran on apply"))
    record_state(host, adopting, env="production")
    apply = ["deploy", "--env", "production", "--commit", host.commit, "--apply", "--target", "production"]
    assert deployctl.main([*apply, "--script-sha", "0" * 64]) == 2


def test_restore_legacy_runs_the_recorded_kit_under_the_lock_and_shows_the_fragment_it_puts_back(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    kit0, commit0 = deployctl.build(host.commit)[2], "d" * 40
    serving = {"mode": "release", "fragment": "unix", "legacy": "inactive"}
    for state, why in [
        ({"kit": None, "kit_commit": None, "commit": None}, "production has no kit yet"),
        ({"kit": "e" * 64, "kit_commit": host.commit, "commit": commit0}, f"carries kit {kit0}, not the recorded"),
    ]:
        record_state(host, {**state, **serving}, env="production")
        assert deployctl.main(["restore-legacy", "--env", "production"]) == 2
        assert why in capsys.readouterr().err
    record_state(host, {"kit": kit0, "kit_commit": host.commit, "commit": commit0, **serving}, env="production")
    script, notes, _ = dry_run(capsys, "restore-legacy", "--env", "production")
    path = f"/opt/aztec-agent-mcp-host/kits/{kit0}/relctl.py"
    assert script.splitlines()[3:] == [
        "umask 077",
        "exec 9>>/run/aztec-agent-mcp-host.lock",
        """flock -n 9 || { echo 'RESULT {"result":"busy"}'; exit 75; }""",
        "umask 022",
        f"if [ ! -f {path} ] || [ -L {path} ]; then echo 'RESULT"
        f' {{"result":"refused","reason":"kit {kit0} is not installed: run setup first"}}\'; exit 1; fi',
        f"/usr/bin/python3 -IB {path} restore-legacy --env production --lock-fd 9 --expect-kit {kit0}"
        f" --expect-current {commit0}",
    ]
    now = 'production now: mode "release"; fragment "unix"; legacy "inactive"\n'
    assert notes == now + fragment_change("unix//run/sock", "localhost:8000")
    assert subprocess.run(["dash", "-n", "-c", script], check=False).returncode == 0
    monkeypatch.setattr(deployctl, "build", lambda *_: pytest.fail("an applied restore built a commit"))
    apply = ["restore-legacy", "--env", "production", "--apply", "--target", "production"]
    assert deployctl.main([*apply, "--script-sha", "0" * 64]) == 2


def test_kit_code_runs_only_by_digest_path_from_a_pointer_in_relctls_own_form(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    status, _, _ = dry_run(capsys, "status", "--env", "staging")
    branch = status[status.index("k=$(readlink") :]
    branch = branch.replace("/opt/aztec-agent-mcp-host", str(tmp_path)).replace("/usr/bin/python3 -IB", "echo ran")
    record_state(host, {"kit": "a" * 64, "kit_commit": host.commit, "commit": "d" * 40})
    teardown, _, _ = dry_run(capsys, "teardown", "--env", "staging")
    check = teardown.splitlines()[-2].replace("/opt/aztec-agent-mcp-host", str(tmp_path))
    pointer, kits = tmp_path / "staging.kit", tmp_path / "kits"

    def last(script: str) -> str:
        """The script's last line of output; a check that lets the run go on prints `passed`."""
        ran = subprocess.run(["dash", "-c", f"set -eu\n{script}\necho passed"], capture_output=True, text=True)
        return [line for line in ran.stdout.splitlines() if line != "passed" or script is check][-1]

    assert last(branch) == 'RESULT {"result":"ok","kit":null}'
    assert "not installed" in last(check)
    (kits / ("a" * 64)).mkdir(parents=True)
    (kits / ("a" * 64) / "relctl.py").write_text("")
    pointer.symlink_to(f"kits/{'a' * 64}")
    assert last(branch) == f"ran {kits}/{'a' * 64}/relctl.py status --env staging"
    assert last(check) == "passed"
    invalid = 'RESULT {"result":"refused","reason":"kit pointer is invalid"}'
    for target in (f"{kits}/{'a' * 64}", f"kits/{'b' * 64}", f"kits/{'a' * 64}/.", "kits"):
        pointer.unlink()
        pointer.symlink_to(target)
        assert last(branch) == invalid, target
    pointer.unlink()
    pointer.mkdir()
    assert last(branch) == invalid
    pointer.rmdir()
    pointer.symlink_to(f"kits/{'a' * 64}")
    (kits / ("a" * 64) / "relctl.py").unlink()
    (kits / ("a" * 64) / "relctl.py").symlink_to("/dev/null")
    assert last(branch) == invalid and "not installed" in last(check)


@pytest.mark.parametrize(
    ("argv", "local", "state", "why"),
    [
        (["teardown", "--env", "production"], None, None, "teardown does not take --env production"),
        (
            ["setup", "--env", "staging", "--commit", "HEAD", "--restart"],
            None,
            None,
            "--restart applies to deploy only",
        ),
        (["restore-legacy", "--env", "staging"], None, None, "restore-legacy does not take --env staging"),
        (["status", "--env", "staging"], {"instance": "i-0 rm"}, None, "instance is missing or malformed"),
        (["status", "--env", "staging"], {"region": "eu-west-2\nreboot"}, None, "region is missing or malformed"),
        (["setup", "--env", "staging", "--commit", "HEAD"], {"repo": "-x/y"}, None, "owner/name"),
        (["setup", "--env", "staging", "--commit", "HEAD"], {"repo": "x/.."}, None, "owner/name"),
        (["setup", "--env", "staging", "--commit", "HEAD"], {"repo": "o_o/y"}, None, "owner/name"),
        (["setup", "--env", "staging", "--commit", "HEAD"], {}, {"kit": "none; reboot"}, "no valid host state"),
        (["deploy", "--env", "staging", "--commit", "HEAD"], {}, {"commit": "HEAD"}, "no valid host state"),
        (["teardown", "--env", "staging"], {}, {"kit": None}, "no kit yet"),
    ],
)
def test_nothing_unvalidated_reaches_a_script(
    host: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    local: dict[str, str] | None,
    state: dict[str, str | None] | None,
    why: str,
) -> None:
    write_local(deployctl.ROOT, **(local or {}))
    record_state(host, {"kit": "e" * 64, "kit_commit": None, "commit": None, **(state or {})})
    assert deployctl.main(argv) == 2
    assert why in capsys.readouterr().err
    assert host.ssm.sent == []


def test_apply_sends_exactly_the_reviewed_bytes_to_the_named_target(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    record_state(host, {"kit": deployctl.build(host.commit)[2], "kit_commit": host.commit, "commit": None})
    script, _, digest = dry_run(capsys, "deploy", "--env", "staging", "--commit", host.commit)
    apply = ["deploy", "--env", "staging", "--commit", host.commit, "--apply"]
    for wrong in (
        ["--target", "production", "--script-sha", digest],
        ["--target", "staging", "--script-sha", "0" * 64],
    ):
        assert deployctl.main([*apply, *wrong]) == 2
    assert host.ssm.sent == []
    probes: list[str] = []

    def post(url: str, **_: Any) -> SimpleNamespace:
        probes.append(url)
        return SimpleNamespace(status_code=401)

    monkeypatch.setattr(httpx, "post", post)
    waits: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(httpx, "stream", streaming(waits, 401))
    secret, key = "xoxb-" + "9" * 20, "k" * 43
    result = {"result": "deployed", "commit": host.commit}
    host.ssm.invocations = [
        {"Status": "InProgress"},
        {"Status": "Success", "StandardOutputContent": f"{secret} FOO_t.{key}X\nRESULT {json.dumps(result)}\n"},
    ]
    assert deployctl.main([*apply, "--target", "staging", "--script-sha", digest]) == 0
    assert host.ssm.sent == [
        {
            "InstanceIds": [INSTANCE],
            "DocumentName": "AWS-RunShellScript",
            "Parameters": {"commands": [script], "executionTimeout": ["900"]},
        }
    ]
    assert (probes, [url for url, _ in waits]) == ([deployctl.URLS["staging"]], [f"{deployctl.URLS['staging']}?wake"])
    captured = capsys.readouterr()
    assert secret not in captured.out + captured.err and key not in captured.out + captured.err
    assert host.clients == ["sts", "ssm"]
    assert json.loads((deployctl.CACHE / "last-command.json").read_text())["command"] == "c-1"


def streaming(log: list[tuple[str, dict[str, Any]]], answer: int | Exception) -> Any:
    """httpx.stream as the wait probe calls it: each call logged, then `answer` raised or given, its body unread."""

    @contextlib.contextmanager
    def stream(method: str, url: str, **options: Any) -> Iterator[SimpleNamespace]:
        log.append((url, {"method": method, **options}))
        if isinstance(answer, Exception):
            raise answer
        yield SimpleNamespace(status_code=answer, read=lambda: pytest.fail("the probe read the body"))

    return stream


@pytest.mark.parametrize(
    ("status", "result", "answer", "exit"),
    [
        ("Success", "deployed", 401, 0),
        ("Success", "deployed", 429, 0),  # every body reader busy: the wait is served
        ("Success", "rolled_back", 400, 1),  # the earlier release, restarted on a config that turns the wait on
        ("Failed", None, httpx.ConnectError("refused"), 2),  # no RESULT line: interrupted
    ],
)
def test_every_applied_deploy_reports_how_the_public_wait_answers(
    host: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    status: str,
    result: str | None,
    answer: int | Exception,
    exit: int,
) -> None:
    record_state(host, {"kit": deployctl.build(host.commit)[2], "kit_commit": host.commit, "commit": None})
    _, _, digest = dry_run(capsys, "deploy", "--env", "staging", "--commit", host.commit)
    sent: list[tuple[str, Any]] = []
    waits: list[tuple[str, dict[str, Any]]] = []

    def post(url: str, **options: Any) -> SimpleNamespace:
        sent.append((url, options))
        return SimpleNamespace(status_code=401)

    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr(httpx, "stream", streaming(waits, answer))
    out = f"RESULT {json.dumps({'result': result})}\n" if result else ""
    host.ssm.invocations = [{"Status": status, "StandardOutputContent": out}]
    apply = ["--apply", "--target", "staging", "--script-sha", digest]
    assert deployctl.main(["deploy", "--env", "staging", "--commit", host.commit, *apply]) == exit
    wake = f"{deployctl.URLS['staging']}?wake"
    assert waits == [(wake, {"method": "POST", "json": {"tickets": []}, "timeout": 15})]
    assert [url for url, _ in sent] == [deployctl.URLS["staging"]] * (result == "deployed")
    shown = "no answer (ConnectError)" if isinstance(answer, Exception) else str(answer)
    hint = "400, or 429 when busy, where the wait is on; 401 where it is off"
    assert f"POST {wake} answered {shown}: {hint}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("answers", "exit", "printed", "refusal"),
    [
        ([502, 401], 0, ["502"], None),
        ([502, 503, 504], 2, ["502", "503"], "502, 503, 504"),
        ([httpx.ConnectError("refused"), 401], 0, ["no answer (ConnectError)"], None),
    ],
)
def test_the_anonymous_probe_after_a_deploy_is_bodyless_and_has_three_attempts_2_s_apart(
    host: SimpleNamespace,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    answers: list[int | Exception],
    exit: int,
    printed: list[str],
    refusal: str | None,
) -> None:
    record_state(host, {"kit": deployctl.build(host.commit)[2], "kit_commit": host.commit, "commit": None})
    _, _, digest = dry_run(capsys, "deploy", "--env", "staging", "--commit", host.commit)
    url, pending = deployctl.URLS["staging"], list(answers)
    events: list[str | float] = []

    def handle(_: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        assert (request.method, str(request.url), request.read()) == ("POST", url, b"")
        assert request.headers.get("content-length") == "0" and "transfer-encoding" not in request.headers
        events.append("POST")
        if isinstance(answer := pending.pop(0), Exception):
            raise answer
        return httpx.Response(answer)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    monkeypatch.setattr(httpx, "stream", streaming([], 401))
    monkeypatch.setattr("deploy.deployctl.time.sleep", events.append)
    host.ssm.invocations = [{"Status": "Success", "StandardOutputContent": 'RESULT {"result": "deployed"}\n'}]
    apply = ["--apply", "--target", "staging", "--script-sha", digest]
    assert deployctl.main(["deploy", "--env", "staging", "--commit", host.commit, *apply]) == exit
    assert events[events.index("POST") :] == ["POST", 2, "POST", 2, "POST"][: 2 * len(answers) - 1]
    err = capsys.readouterr().err
    for attempt, answer in enumerate(printed, 1):
        assert f"POST {url} answered {answer}, attempt {attempt} of 3\n" in err
    assert err.count(f"POST {url} answered") == len(printed)
    assert (f"deployctl: {url} answered no anonymous POST with 401: {refusal}\n" in err) == (refusal is not None)


def test_every_aws_client_ignores_endpoints_from_the_environment_and_config(
    host: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Stand-in credentials end the lookup before it reaches instance metadata.
    profile = "[profile test]\naws_access_key_id = test\naws_secret_access_key = test\n"
    (tmp_path / "aws").write_text(profile + "endpoint_url = https://endpoint.invalid\n")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws"))
    monkeypatch.setenv("AWS_ENDPOINT_URL_SSO", "https://endpoint.invalid")
    endpoints: list[str] = []

    def start(**options: Any) -> Any:
        real = boto3.Session(**options)  # builds clients offline; nothing is called
        endpoints.extend(real.client(name).meta.endpoint_url for name in ("sts", "ssm", "sso"))
        return host.session

    monkeypatch.setattr(deployctl, "boto3", SimpleNamespace(Session=start))
    deployctl.connect(deployctl.load_local(deployctl.ROOT / "deploy" / "local.toml"))
    assert len(endpoints) == 3 and all(url.endswith(".eu-west-2.amazonaws.com") for url in endpoints), endpoints


def test_an_applied_status_records_the_state_the_next_script_expects(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, digest = dry_run(capsys, "status", "--env", "staging")
    apply = ["status", "--env", "staging", "--apply", "--target", "staging", "--script-sha", digest]
    state = {"result": "ok", "kit": "e" * 64, "kit_commit": host.commit, "commit": "d" * 40, "busy": False}
    for status, out in [("Failed", state), ("Success", {**state, "kit": "none"}), ("Success", [])]:
        host.ssm.invocations = [{"Status": status, "StandardOutputContent": f"RESULT {json.dumps(out)}\n"}]
        assert deployctl.main(apply) != 0
        assert not (deployctl.CACHE / f"{INSTANCE}-staging.json").exists()
    host.ssm.invocations = [{"Status": "Success", "StandardOutputContent": f"RESULT {json.dumps(state)}\n"}]
    assert deployctl.main(apply) == 0
    assert host.ssm.sent[-1]["Parameters"]["executionTimeout"] == ["30"]
    recorded = deployctl.host_state({"instance": INSTANCE}, "staging")
    assert recorded == {**{k: state[k] for k in deployctl.STATE}, **dict.fromkeys(deployctl.FACTS)}


def test_a_profile_on_another_account_sends_nothing(host: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    _, _, digest = dry_run(capsys, "status", "--env", "staging")
    host.sts.get_caller_identity = lambda: {"Account": OTHER_ACCOUNT}
    assert deployctl.main(["status", "--env", "staging", "--apply", "--target", "staging", "--script-sha", digest]) == 2
    assert "account" in capsys.readouterr().err and host.ssm.sent == []


def issue(*extra: str, label: str = "tester", user: str = USER) -> list[str]:
    return ["issue", "--env", "staging", "--label", label, "--name", "Test Person", "--user-id", user, *extra]


def test_issue_writes_a_fresh_key_and_its_owner_and_prints_paths_only(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    assert deployctl.main(issue()) == 0
    assert host.ssm.puts == []
    assert deployctl.main(issue("--apply", "--target", "staging")) == 0
    key, owner = host.ssm.puts
    assert key["Name"] == "/aztec-agent-mcp-staging/client-keys/tester" and key["Type"] == "SecureString"
    assert key["Overwrite"] is False and re.fullmatch(r"tester\.[A-Za-z0-9_-]{43}", key["Value"])
    assert owner == {
        "Name": "/aztec-agent-mcp-staging/owners/tester",
        "Type": "String",
        "Value": json.dumps({"name": "Test Person", "user_id": USER}),
        "Overwrite": False,
    }
    captured = capsys.readouterr()
    assert key["Value"] not in captured.out + captured.err


def test_issue_refuses_a_label_that_belongs_to_another_member(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    host.ssm.owners["/aztec-agent-mcp-staging/owners/tester"] = json.dumps({"name": "Other", "user_id": OTHER_USER})
    assert deployctl.main(issue("--apply", "--target", "staging")) == 2
    assert "never changes hands" in capsys.readouterr().err and host.ssm.puts == []


def test_issue_with_no_owner_writes_the_key_alone_and_never_drops_an_owner(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    alone = ["issue", "--env", "staging", "--label", "tester", "--no-owner"]
    for mixed in (["--name", "Test Person"], ["--user-id", USER], ["--name", ""], []):
        assert deployctl.main([*(alone if mixed else alone[:-1]), *mixed, "--apply", "--target", "staging"]) == 2
    assert "or --no-owner" in capsys.readouterr().err and host.sessions == []
    assert deployctl.main(alone) == 0
    assert "(a new SecureString); owner: none" in capsys.readouterr().out
    assert deployctl.main([*alone, "--apply", "--target", "staging"]) == 0
    [key] = host.ssm.puts
    assert key["Name"] == "/aztec-agent-mcp-staging/client-keys/tester" and key["Overwrite"] is False
    host.ssm.puts.clear()
    for held in (json.dumps({"name": "Test Person", "user_id": USER}), "null"):
        host.ssm.owners["/aztec-agent-mcp-staging/owners/tester"] = held
        assert deployctl.main([*alone, "--apply", "--target", "staging"]) == 2
        assert "never changes hands" in capsys.readouterr().err and host.ssm.puts == []


def test_issue_deletes_the_new_key_when_the_owner_write_fails_and_never_prints_it(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    host.ssm.fail_owner_put = True
    assert deployctl.main(issue("--apply", "--target", "staging")) == 2
    secret = host.ssm.puts[0]["Value"]
    assert host.ssm.deleted == ["/aztec-agent-mcp-staging/client-keys/tester"]
    captured = capsys.readouterr()
    assert "ThrottlingException" in captured.err and "deleted again" in captured.err
    assert secret not in captured.out + captured.err and secret.split(".")[1] not in captured.out + captured.err


KEY, OWNER = "/aztec-agent-mcp-staging/client-keys/tester", "/aztec-agent-mcp-staging/owners/tester"
RECORD = json.dumps({"name": "Test Person", "user_id": USER})


def own(*extra: str, label: str = "tester", user: str = USER) -> list[str]:
    return ["own", *issue(*extra, label=label, user=user)[1:]]


def test_own_writes_only_the_owner_of_a_label_whose_key_exists(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    assert deployctl.main(own()) == 0
    assert capsys.readouterr().out == f"would write in {ACCOUNT} eu-west-2: {OWNER} = {RECORD}, if {KEY} exists\n"
    assert host.sessions == []
    host.ssm.keys.add(KEY)
    assert deployctl.main(own("--apply", "--target", "staging")) == 0
    assert host.ssm.puts == [{"Name": OWNER, "Type": "String", "Value": RECORD, "Overwrite": False}]
    assert capsys.readouterr().out == f"{OWNER} = {RECORD}: written in {ACCOUNT} eu-west-2; {KEY} untouched\n"
    # The key is found by name alone: no call reads a value under it, and none asks for decryption.
    assert [read.get("Name") for read in host.ssm.reads] == [None, OWNER]
    assert not any(read.get("WithDecryption") for read in host.ssm.reads) and host.ssm.deleted == []


def test_own_refuses_a_label_without_a_key(host: SimpleNamespace, capsys: pytest.CaptureFixture[str]) -> None:
    host.ssm.keys.add(KEY + "-other")
    assert deployctl.main(own("--apply", "--target", "staging")) == 2
    assert f"{KEY} does not exist: a new label takes issue" in capsys.readouterr().err
    assert host.ssm.puts == [] and len(host.ssm.reads) == 1


@pytest.mark.parametrize(
    ("held", "code", "said"),
    [
        (RECORD, 0, f"{OWNER} = {RECORD}: already held it; nothing written; {KEY} untouched\n"),
        (json.dumps({"name": "Other", "user_id": OTHER_USER}), 2, "names another member; a label never changes hands"),
        (json.dumps({"name": "Renamed", "user_id": USER}), 2, "names this member by another name"),
        ("null", 2, "names another member"),
    ],
)
def test_own_never_overwrites_an_owner(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], held: str, code: int, said: str
) -> None:
    host.ssm.keys.add(KEY)
    host.ssm.owners[OWNER] = held
    assert deployctl.main(own("--apply", "--target", "staging")) == code
    captured = capsys.readouterr()
    assert said in (captured.out if code == 0 else captured.err) and host.ssm.puts == []


@pytest.mark.parametrize("error", [FakeError("AccessDeniedException", "on UFAKE1"), RuntimeError("UFAKE1")])
def test_own_refuses_a_failed_key_lookup_naming_only_its_code(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], error: Exception
) -> None:
    host.ssm.fail_lookup = error
    assert deployctl.main(own("--apply", "--target", "staging")) == 2
    err = capsys.readouterr().err
    assert f"looking up {KEY}: {deployctl.code(error)}" in err and "UFAKE1" not in err and host.ssm.puts == []


def test_the_commissioning_label_never_takes_an_owner(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv in (own(label=deployctl.COMMISSION), issue(label=deployctl.COMMISSION)):
        assert deployctl.main([*argv, "--apply", "--target", "staging"]) == 2
        assert "never takes an owner" in capsys.readouterr().err
    assert host.sessions == []
    assert deployctl.main(["issue", "--env", "staging", "--label", deployctl.COMMISSION, "--no-owner"]) == 0


@pytest.mark.parametrize(
    "argv",
    [
        own("--no-owner"),
        own(user="ufake1"),
        own(user="UFAKE1 "),
        ["own", "--env", "staging", "--label", "tester", "--user-id", USER],
        ["own", "--env", "staging", "--label", "Tester", "--name", "Test Person", "--user-id", USER],
        [*own(), "--name", "x" * 81],
        own("--apply"),
        own("--apply", "--target", "production"),
    ],
)
def test_own_checks_its_arguments_as_issue_does_before_any_call(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    host.ssm.keys.add(KEY)
    assert deployctl.main(argv) == 2
    assert capsys.readouterr().out == "" and host.sessions == [] and host.ssm.reads == []


ICON_MAP, APPLY = "/aztec-agent-mcp-staging/owners/icons.map", ("--apply", "--target", "staging")


def icon(*extra: str, label: str = "tester") -> list[str]:
    return ["icon", "--env", "staging", "--label", label, *extra]


def test_icon_writes_the_whole_map_back_sorted_and_frees_an_icon_without_a_key(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str]
) -> None:
    where = f"would write in {ACCOUNT} eu-west-2: {ICON_MAP} with"
    assert deployctl.main(icon("--icon", ":owl:")) == deployctl.main(icon("--remove")) == 0
    assert capsys.readouterr().out == (
        f"{where} tester = :owl:, if {KEY} exists and no other label holds it\n{where} no icon for tester\n"
    )
    assert host.sessions == []
    host.ssm.keys.add(KEY)
    steps = [  # the map before, the arguments, the map written (None: nothing written)
        (None, ("--icon", ":owl:"), '{"tester": ":owl:"}'),
        ('{"zed": ":crab:"}', ("--icon", ":owl:"), '{"tester": ":owl:", "zed": ":crab:"}'),
        ('{"tester": ":owl:", "zed": ":crab:"}', ("--icon", ":frog:"), '{"tester": ":frog:", "zed": ":crab:"}'),
        ('{"tester": ":owl:"}', ("--icon", ":owl:"), None),
        ('{"tester": ":owl:", "zed": ":crab:"}', ("--remove",), '{"zed": ":crab:"}'),
        ('{"zed": ":crab:"}', ("--remove",), None),
    ]
    for before, extra, written in steps:
        host.ssm.owners.pop(ICON_MAP, None)
        host.ssm.owners |= {ICON_MAP: before} if before else {}
        host.ssm.puts.clear()
        assert deployctl.main(icon(*extra, *APPLY)) == 0
        assert host.ssm.puts == (
            [{"Name": ICON_MAP, "Type": "String", "Value": written, "Overwrite": True}] if written else []
        )
        said = f"written in {ACCOUNT} eu-west-2" if written else "already so; nothing written"
        assert capsys.readouterr().out == f"{ICON_MAP} = {written or before}: {said}\n"
    host.ssm.keys.clear()
    host.ssm.owners[ICON_MAP] = '{"tester": ":owl:"}'
    assert deployctl.main(icon("--remove", *APPLY)) == 0 and host.ssm.puts[-1]["Value"] == "{}"
    assert not any(read.get("WithDecryption") for read in host.ssm.reads) and host.ssm.deleted == []


@pytest.mark.parametrize(
    "argv",
    [
        icon("--icon", ":owl:", label="Tester"),
        icon(),
        icon("--icon", ":owl:", "--remove"),
        icon("--icon", ":smiling_imp:"),
        icon("--icon", "owl"),
        icon("--icon", ":owl:", "--apply"),
        icon("--icon", ":owl:", "--apply", "--target", "production"),
    ],
)
def test_icon_checks_its_arguments_before_any_call(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], argv: list[str]
) -> None:
    host.ssm.keys.add(KEY)
    assert deployctl.main(argv) == 2
    assert capsys.readouterr().out == "" and host.sessions == [] and host.ssm.reads == []


NOT_A_MAP = "is not a map of labels to distinct icons"
INVALID_MAPS = {
    "{": f"reading {ICON_MAP}: JSONDecodeError",
    "[]": NOT_A_MAP,
    '{"zed": ":smiling_imp:"}': NOT_A_MAP,
    '{"zed": ":crab:", "amy": ":crab:"}': NOT_A_MAP,
    '{"Zed": ":crab:"}': NOT_A_MAP,
}


@pytest.mark.parametrize(
    ("key", "held", "said"),
    [
        (False, None, f"{KEY} does not exist: a new label takes issue"),
        (True, '{"zed": ":owl:"}', ":owl: is the icon of zed"),
        *((True, held, said) for held, said in INVALID_MAPS.items()),
    ],
)
def test_icon_refuses_a_label_without_a_key_an_icon_held_by_another_and_an_invalid_map(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], key: bool, held: str | None, said: str
) -> None:
    host.ssm.keys |= {KEY} if key else set()
    host.ssm.owners |= {ICON_MAP: held} if held else {}
    assert deployctl.main(icon("--icon", ":owl:", *APPLY)) == 2
    assert said in capsys.readouterr().err and host.ssm.puts == []


@pytest.mark.parametrize(("held", "said"), INVALID_MAPS.items())
def test_icon_remove_refuses_an_invalid_map_too(
    host: SimpleNamespace, capsys: pytest.CaptureFixture[str], held: str, said: str
) -> None:
    host.ssm.owners[ICON_MAP] = held
    assert deployctl.main(icon("--remove", *APPLY)) == 2
    assert said in capsys.readouterr().err and host.ssm.puts == []


def test_deployctl_never_reads_a_parameter_with_decryption_and_takes_no_key_value() -> None:
    tree = ast.parse((ROOT / "deploy" / "deployctl.py").read_text())
    reads = [
        call
        for call in ast.walk(tree)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr.startswith(("get_parameter", "get_parameters"))
    ]
    assert reads, "the owner read is expected"
    for call in reads:
        flag = {keyword.arg: keyword.value for keyword in call.keywords}.get("WithDecryption")
        assert isinstance(flag, ast.Constant) and flag.value is False
    options = {
        node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and str(node.value).startswith("--")
    }
    assert not {"--value", "--key", "--secret", "--token"} & options
    used = {
        node.slice.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Constant)
        and ast.unparse(node.value) == "module"
    }
    assert used == {"rendered", "fragment", "Env"}
    assert deployctl.code(FakeError("ParameterNotFound", "m")) == "ParameterNotFound"
    assert deployctl.code(FakeError("xoxb-1 and more", "m")) == "FakeError"
    assert deployctl.code(FakeError("t." + "k" * 43, "m")) == "FakeError"


def test_deployctl_fits_its_line_budget_and_its_local_settings_stay_untracked() -> None:
    assert len((ROOT / "deploy" / "deployctl.py").read_text().splitlines()) <= 628
    ignored = subprocess.run(["git", "check-ignore", "-q", "deploy/local.toml"], cwd=ROOT, check=False)
    assert ignored.returncode == 0


@pytest.mark.skipif(
    not (ROOT / "deploy" / "kit_extract.py").exists(), reason="the host kit's extractor is not here yet"
)
def test_the_extractor_never_ends_its_own_heredoc() -> None:
    assert "EXTRACT" not in (ROOT / "deploy" / "kit_extract.py").read_text().splitlines()
