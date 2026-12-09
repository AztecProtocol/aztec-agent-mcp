"""Keeps the repository in step with what the production host installs."""

import importlib.util
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_requirements_txt_matches_project_dependencies() -> None:
    pinned = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    lines = (ROOT / "requirements.txt").read_text().splitlines()
    required = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    assert sorted(required) == sorted(pinned)


def test_strict_typing_covers_everything() -> None:
    mypy = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mypy"]
    # A new global option must be added here on purpose: some (ignore_errors, exclude, follow_imports) weaken strict.
    allowed = {"files", "python_version", "strict", "explicit_package_bases", "enable_error_code"}
    assert mypy.keys() <= allowed
    assert mypy["strict"] is True
    assert mypy["files"] == ["."]
    assert "ignore-without-code" in mypy["enable_error_code"]


# The host kit runs as root on a host that also serves production; growth past a budget is agreed before it is written.
KIT_BUDGETS = {"relctl.py": 680, "kit_extract.py": 70, "verify.py": 165, "sync_keys.py": 100}


def test_host_kit_stays_within_its_line_budgets() -> None:
    sizes = {name: len((ROOT / "deploy" / name).read_text().splitlines()) for name in KIT_BUDGETS}
    assert {name: size for name, size in sizes.items() if size > KIT_BUDGETS[name]} == {}


def test_environment_table_names_no_repository() -> None:
    # The repository is private: it reaches the host only as `setup --repo`, never from this public table.
    spec = importlib.util.spec_from_file_location("relctl", ROOT / "deploy" / "relctl.py")
    assert spec is not None and spec.loader is not None
    relctl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relctl)
    assert all(entry.keys() == {"host", "channel", "send"} for entry in relctl.ENVS.values())
