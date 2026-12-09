"""Keeps the repository in step with what the production host installs and runs."""

import hashlib
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOST_PREFIXES = {"/opt/aztec-agent-mcp/": "", "/etc/systemd/system/": "systemd/"}
HOST_FILES = {
    "/opt/aztec-agent-mcp/agent_keys.py",
    "/opt/aztec-agent-mcp/bootstrap.sh",
    "/opt/aztec-agent-mcp/requirements.txt",
    "/opt/aztec-agent-mcp/server.py",
    "/opt/aztec-agent-mcp/verify.py",
    "/etc/systemd/system/aztec-agent-mcp-keys.service",
    "/etc/systemd/system/aztec-agent-mcp-keys.timer",
    "/etc/systemd/system/aztec-agent-mcp.service",
}
# The repository's sync_keys.py deliberately differs from the host copy (deploy/README.md);
# pinning it makes every further change a deliberate one.
SYNC_SCRIPT_SHA256 = "bfbcc3111455e8213ca1d0a16d7296d0a53451feee3ad7e5dade5c7efb92ef69"


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def repo_path(host_path: str) -> Path:
    for prefix, local in HOST_PREFIXES.items():
        if host_path.startswith(prefix):
            return ROOT / (local + host_path.removeprefix(prefix))
    raise AssertionError(f"unmapped host path {host_path}")


def test_requirements_txt_matches_project_dependencies() -> None:
    pinned = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    lines = (ROOT / "requirements.txt").read_text().splitlines()
    required = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    assert sorted(required) == sorted(pinned)


def test_repository_copies_match_host_manifest() -> None:
    entries = [line.split("  ", 1) for line in (ROOT / "deploy/host.sha256").read_text().splitlines()]
    manifest = {path: digest for digest, path in entries}
    assert set(manifest) == HOST_FILES
    assert {path: sha256(repo_path(path)) for path in manifest} == manifest
    assert sha256(ROOT / "sync_keys.py") == SYNC_SCRIPT_SHA256


def test_strict_typing_exempts_only_pinned_python_files() -> None:
    mypy = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mypy"]
    pinned = {Path(path).stem for path in HOST_FILES if path.endswith(".py")} | {"sync_keys"}
    # A new global option must be added here on purpose: some (ignore_errors, exclude, follow_imports) weaken strict.
    allowed = {"files", "python_version", "strict", "explicit_package_bases", "enable_error_code", "overrides"}
    assert mypy.keys() <= allowed
    assert mypy["strict"] is True
    assert mypy["files"] == ["."]
    assert "ignore-without-code" in mypy["enable_error_code"]
    for override in mypy.get("overrides", []):
        assert override.keys() == {"module", "ignore_errors"}
        assert set(override["module"]) <= pinned
