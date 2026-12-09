"""scripts/scan-commits.sh against scratch repositories.

Samples are assembled at run time, so this file never carries what the rules look for.
Tests that need gitleaks skip without it, unless REQUIRE_GITLEAKS=1 (set in CI).
"""

import base64
import hashlib
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

SCAN = Path(__file__).resolve().parent.parent / "scripts" / "scan-commits.sh"
needs_gitleaks = pytest.mark.skipif(
    shutil.which("gitleaks") is None and os.environ.get("REQUIRE_GITLEAKS") != "1", reason="gitleaks is not on PATH"
)

ACCOUNT = "1234" + "5678" + "9012"
SAMPLES = {
    "aws-arn-with-account": f"role = arn:aws:iam::{ACCOUNT}:role/deploy",
    "aws-account-id": f"account {ACCOUNT}",
    "aws-resource-id": "subnet " + "subnet-" + "0123456789abcdef" + "0",
    "aws-hosted-zone-id": "hosted_zone_id = " + "Z" + "0123456789ABCDEFGHIJ",
    "slack-id": "member " + "U" + "0" + "ABCDEFGH1",
    "slack-id-in-context": 'bot_id: "' + "B" + "ABCDEFGH1" + '"',
    # Shaped like agent_keys.issue(): 32 bytes, URL-safe base64.
    "mcp-agent-credential": "agent."
    + base64.urlsafe_b64encode(hashlib.sha256(b"sample").digest()).decode().rstrip("="),
    "home-directory-path": "/home/" + "someone" + "/project/notes.txt",
}


@pytest.fixture
def repo(tmp_path):
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }

    def run(*command: str) -> subprocess.CompletedProcess:
        return subprocess.run(command, cwd=tmp_path, env=env, capture_output=True, text=True, check=False)

    def git(*args: str) -> str:
        result = run("git", *args)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def commit(name: str, text: str) -> str:
        (tmp_path / name).write_text(text + "\n")
        git("add", name)
        git("commit", "-q", "-m", name)
        return git("rev-parse", "HEAD")

    git("init", "-q", "-b", "main")
    run.git, run.commit = git, commit
    return run


def scan(repo, scope: str) -> subprocess.CompletedProcess:
    return repo(str(SCAN), scope)


def findings(result: subprocess.CompletedProcess) -> set[tuple[str, str]]:
    """(file, rule) pairs from gitleaks' verbose output."""
    rules = re.findall(r"^RuleID:\s+(\S+)", result.stdout, re.M)
    files = re.findall(r"^File:\s+(\S+)", result.stdout, re.M)
    return set(zip(files, rules, strict=True))


@pytest.mark.parametrize(
    ("scope", "refusal"),
    [
        ("0000000..HEAD", "not a commit: '0000000'"),
        ("HEAD..nonexistent", "not a commit: 'nonexistent'"),
        ("HEAD..HEAD", "no commits in HEAD..HEAD"),
        ("HEAD", "usage:"),
    ],
)
def test_scan_refuses_a_range_it_cannot_resolve_or_that_is_empty(repo, scope, refusal):
    repo.commit("a.txt", "clean")
    result = scan(repo, scope)
    assert result.returncode != 0
    assert refusal in result.stderr


@needs_gitleaks
def test_each_rule_flags_its_sample(repo):
    base = repo.commit("README", "clean")
    for rule, sample in SAMPLES.items():
        repo.commit(f"{rule}.txt", sample)
    result = scan(repo, f"{base}..HEAD")
    assert result.returncode == 1, result.stdout + result.stderr
    assert {(f"{rule}.txt", rule) for rule in SAMPLES} <= findings(result)


@needs_gitleaks
def test_a_value_added_only_in_a_merge_is_flagged(repo):
    repo.commit("README", "clean")
    repo.git("checkout", "-q", "-b", "topic")
    repo.commit("topic.txt", "clean")
    repo.git("checkout", "-q", "main")
    before = repo.commit("main.txt", "clean")
    repo.git("merge", "-q", "--no-commit", "topic")
    Path(repo.git("rev-parse", "--show-toplevel"), "merged.txt").write_text(SAMPLES["home-directory-path"] + "\n")
    repo.git("add", "merged.txt")
    repo.git("commit", "-q", "-m", "merge topic")
    for scope in (f"{before}..HEAD", "--all"):
        result = scan(repo, scope)
        assert result.returncode == 1, scope
        assert findings(result) == {("merged.txt", "home-directory-path")}, scope
