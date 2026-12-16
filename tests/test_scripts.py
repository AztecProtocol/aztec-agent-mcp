"""The gitleaks rules, and scripts/scan-commits.sh against scratch repositories.

Samples are assembled at run time, so this file never carries what the rules look for.
Tests that need gitleaks skip without it, unless REQUIRE_GITLEAKS=1 (set in CI).
"""

import base64
import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCAN = ROOT / "scripts" / "scan-commits.sh"
needs_gitleaks = pytest.mark.skipif(
    shutil.which("gitleaks") is None and os.environ.get("REQUIRE_GITLEAKS") != "1", reason="gitleaks is not on PATH"
)

ACCOUNT = "1234" + "5678" + "9012"
ZONE = "Z" + "0123456789ABCDEFGHIJ"
HOME_PATH = "/home/" + "someone" + "/project/notes.txt"
SAMPLES = [
    ("aws-arn-with-account", f"role = arn:aws:iam::{ACCOUNT}:role/deploy"),
    ("aws-account-id", f"account {ACCOUNT}"),
    ("aws-resource-id", "subnet " + "subnet-" + "0123456789abcdef" + "0"),
    ("aws-hosted-zone-id", "hosted_zone_id = " + ZONE),
    ("aws-hosted-zone-id", "hosted-zone-id: " + ZONE),
    ("aws-hosted-zone-id", '"Id": "/hostedzone/' + ZONE + '"'),
    ("slack-id", "member " + "U" + "0" + "ABCDEFGH1"),
    ("slack-id-in-context", 'bot_id: "' + "B" + "ABCDEFGH1" + '"'),
    # Shaped like agent_keys.issue(): 32 bytes, URL-safe base64.
    ("mcp-agent-credential", "agent." + base64.urlsafe_b64encode(hashlib.sha256(b"sample").digest()).decode()[:43]),
    ("home-directory-path", HOME_PATH),
    ("home-directory-path", "HOME=/Users/" + "someone"),
]


@needs_gitleaks
def test_each_rule_flags_its_samples(tmp_path: Path) -> None:
    samples, report = tmp_path / "samples", tmp_path / "report.json"
    samples.mkdir()
    for n, (_, sample) in enumerate(SAMPLES):
        (samples / f"{n}.txt").write_text(sample + "\n")
    command = ["gitleaks", "dir", str(samples), "--no-banner", "--redact", "--config", str(ROOT / ".gitleaks.toml")]
    subprocess.run(
        [*command, "--report-format", "json", "--report-path", str(report)], capture_output=True, check=False
    )
    found = {(Path(f["File"]).name, f["RuleID"]) for f in json.loads(report.read_text())}
    assert {(f"{n}.txt", rule) for n, (rule, _) in enumerate(SAMPLES)} <= found


@dataclass(frozen=True)
class Repo:
    path: Path
    env: dict[str, str]

    def __call__(self, *command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(command, cwd=self.path, env=self.env, capture_output=True, text=True, check=False)

    def git(self, *args: str) -> str:
        result = self("git", *args)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def commit(self, name: str, text: str, message: str = "change") -> str:
        (self.path / name).write_text(text + "\n")
        self.git("add", name)
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
        # A user's forced colour must not empty a pass.
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "color.ui",
        "GIT_CONFIG_VALUE_0": "always",
    }
    repo = Repo(tmp_path, env)
    repo.git("init", "-q", "-b", "main")
    return repo


def scan(repo: Repo, scope: str) -> subprocess.CompletedProcess[str]:
    return repo(str(SCAN), scope)


def flagged(result: subprocess.CompletedProcess[str]) -> None:
    # Exit 1 alone could be gitleaks failing; its summary line proves it found something.
    assert result.returncode == 1, result.stderr
    assert "leaks found: 1" in result.stderr


@pytest.mark.parametrize(
    ("scope", "refusal"),
    [
        ("0000000..HEAD", "not a commit: '0000000'"),
        ("HEAD..nonexistent", "not a commit: 'nonexistent'"),
        ("HEAD..HEAD", "no commits in HEAD..HEAD"),
        ("HEAD", "usage:"),
    ],
)
def test_scan_refuses_a_range_it_cannot_resolve_or_that_is_empty(repo: Repo, scope: str, refusal: str) -> None:
    repo.commit("a.txt", "clean")
    result = scan(repo, scope)
    assert result.returncode != 0
    assert refusal in result.stderr


def test_scan_refuses_a_repository_without_commits(repo: Repo) -> None:
    result = scan(repo, "--all")
    assert result.returncode != 0
    assert "no commits in --all" in result.stderr


@needs_gitleaks
def test_a_value_added_only_in_a_merge_is_flagged(repo: Repo) -> None:
    repo.commit("README", "clean")
    repo.git("checkout", "-q", "-b", "topic")
    repo.commit("topic.txt", "clean")
    repo.git("checkout", "-q", "main")
    before = repo.commit("main.txt", "clean")
    repo.git("merge", "-q", "--no-commit", "topic")
    Path(repo.git("rev-parse", "--show-toplevel"), "merged.txt").write_text(HOME_PATH + "\n")
    repo.git("add", "merged.txt")
    repo.git("commit", "-q", "-m", "merge topic")
    for scope in (f"{before}..HEAD", "--all"):
        flagged(scan(repo, scope))


@needs_gitleaks
def test_a_value_in_a_path_or_file_gitleaks_git_skips_is_flagged(repo: Repo) -> None:
    # Paths in the default path allowlist that extending the default rules brings in, then files git deems binary.
    files = {name: HOME_PATH for name in ["x.png", "x.pdf", "go.sum", "node_modules/a.txt", ".gitleaks.toml"]}
    files |= {".venv/lib/python3.12/x.py": HOME_PATH, "blob.txt": "\0\n" + HOME_PATH, "attr.txt": HOME_PATH}
    files[".gitattributes"] = "attr.txt -diff"
    base = repo.commit("README", "clean")
    for name, text in files.items():
        path = repo.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n")
    repo.git("add", ".")
    repo.git("commit", "-q", "-m", "change")
    result = scan(repo, f"{base}..HEAD")
    assert result.returncode == 1, result.stderr
    assert f"leaks found: {len(files) - 1}" in result.stderr


@needs_gitleaks
def test_no_match_spans_two_hunks(repo: Repo) -> None:
    base = repo.commit("README", "clean")
    (repo.path / "a.txt").write_text("user\n")
    (repo.path / "b.txt").write_text("=B" + "ABCDEFGH1\n")
    repo.git("add", ".")
    repo.git("commit", "-q", "-m", "change")
    assert scan(repo, f"{base}..HEAD").returncode == 0


@needs_gitleaks
def test_a_value_only_in_a_commit_message_is_flagged(repo: Repo) -> None:
    base = repo.commit("README", "clean")
    repo.commit("notes.txt", "clean", message=f"fix the path {HOME_PATH}")
    flagged(scan(repo, f"{base}..HEAD"))
