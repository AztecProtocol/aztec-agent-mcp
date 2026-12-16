"""Keeps the repository in step with what the production host installs."""

import importlib.util
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from deploy import deployctl

ROOT = Path(__file__).resolve().parent.parent


def test_requirements_txt_is_the_hashed_export_a_release_is_built_from() -> None:
    exported = subprocess.run(["uv", "export", *deployctl.EXPORT], cwd=ROOT, capture_output=True, text=True, check=True)

    def entries(text: str) -> list[str]:  # the header names the command that wrote the file
        return [line for line in text.splitlines() if not line.startswith("#")]

    assert entries((ROOT / "requirements.txt").read_text()) == entries(exported.stdout)


def test_strict_typing_covers_everything() -> None:
    mypy = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["mypy"]
    # A new global option must be added here on purpose: some (ignore_errors, exclude, follow_imports) weaken strict.
    allowed = {"files", "python_version", "strict", "explicit_package_bases", "enable_error_code"}
    assert mypy.keys() <= allowed
    assert mypy["strict"] is True
    assert mypy["files"] == ["."]
    assert "ignore-without-code" in mypy["enable_error_code"]


# The host kit runs as root on a host that also serves production; growth past a budget is agreed before it is written.
KIT_BUDGETS = {"relctl.py": 866, "kit_extract.py": 70, "verify.py": 205, "sync_keys.py": 137}


def test_host_kit_stays_within_its_line_budgets() -> None:
    sizes = {name: len((ROOT / "deploy" / name).read_text().splitlines()) for name in KIT_BUDGETS}
    assert {name: size for name, size in sizes.items() if size > KIT_BUDGETS[name]} == {}


def envs() -> dict[str, dict[str, Any]]:
    spec = importlib.util.spec_from_file_location("relctl", ROOT / "deploy" / "relctl.py")
    assert spec is not None and spec.loader is not None
    relctl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relctl)
    table: dict[str, dict[str, Any]] = relctl.ENVS
    return table


def test_environment_table_names_no_repository() -> None:
    # The repository is private: it reaches the host only as `setup --repo`, never from this public table.
    assert all(entry.keys() == {"host", "channel", "send", "wake"} for entry in envs().values())


def test_no_environment_serves_send_message() -> None:
    # Free text in a deployed channel is a design change, made visible here.
    assert {name: entry["send"] for name, entry in envs().items()} == {"production": False, "staging": False}


def test_which_environments_serve_the_wait() -> None:
    # Turning the wait on is a commit of its own, made visible here; for production it is a design change.
    assert {name: entry["wake"] for name, entry in envs().items()} == {"production": False, "staging": True}
