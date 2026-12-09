"""Keeps the repository in step with what the production host installs and runs."""

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_requirements_txt_matches_project_dependencies():
    # The host runs `pip install --only-binary=:all: -r requirements.txt`; uv reads pyproject.toml.
    pinned = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    lines = (ROOT / "requirements.txt").read_text().splitlines()
    required = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    assert sorted(required) == sorted(pinned)
