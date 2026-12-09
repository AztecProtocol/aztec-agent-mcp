"""scripts/pr_title.py, the pull request title check."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.pr_title import problem

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "pr_title.py"


@pytest.mark.parametrize(
    "title",
    [
        "fix: quote the flags in the scan's local rerun hint",
        "ci(audit): check the lockfile weekly",
        "feat(dev/serve)!: drop the --port flag",
        "revert: build: type-check with strict mypy",
        "docs: " + "x" * 94,
    ],
)
def test_conventional_titles_pass(title: str) -> None:
    assert problem(title) is None


@pytest.mark.parametrize(
    "title",
    [
        "",
        "Add a check",
        "fix:no space",
        "fix: ",
        "fix:  leading space",
        "Fix: capitalised type",
        "feature: unknown type",
        "fix(): empty scope",
        "fix(Scope): upper-case scope",
        "fix(a b): spaced scope",
        "fix !: bang apart",
        'Revert "fix: something"',
        "fix: first line\nsecond line",
        "fix: carriage\rreturn",
        "fix: \x1b[31mred",
        "fix: line\u2028separator",
        "docs: " + "x" * 95,
    ],
)
def test_other_titles_fail(title: str) -> None:
    assert problem(title) is not None


@pytest.mark.parametrize(("title", "status"), [("ci: check titles", 0), ("::warning::not a header", 1)])
def test_the_script_reads_the_title_from_the_environment_and_never_echoes_it(title: str, status: int) -> None:
    env = {"PATH": os.environ["PATH"], "PR_TITLE": title}
    result = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True, check=False)
    assert result.returncode == status
    assert title not in result.stdout + result.stderr
