"""Keeps the repository in step with what the production host installs."""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_requirements_txt_matches_project_dependencies() -> None:
    pinned = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    lines = (ROOT / "requirements.txt").read_text().splitlines()
    required = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    assert sorted(required) == sorted(pinned)


# Host scripts on the system Python, not yet typed. This set may shrink, never grow.
UNTYPED = {"deploy.sync_keys", "deploy.verify"}


def test_strict_typing_exempts_only_the_untyped_host_scripts() -> None:
    mypy = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mypy"]
    # A new global option must be added here on purpose: some (ignore_errors, exclude, follow_imports) weaken strict.
    allowed = {"files", "python_version", "strict", "explicit_package_bases", "enable_error_code", "overrides"}
    assert mypy.keys() <= allowed
    assert mypy["strict"] is True
    assert mypy["files"] == ["."]
    assert "ignore-without-code" in mypy["enable_error_code"]
    for override in mypy.get("overrides", []):
        assert override.keys() == {"module", "ignore_errors"}
        assert set(override["module"]) <= UNTYPED
