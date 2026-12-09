#!/usr/bin/env python3
"""Check that PR_TITLE is a conventional commit header: squash merges make it main's commit subject."""

import os
import re
import sys

TYPES = ("build", "chore", "ci", "docs", "feat", "fix", "perf", "refactor", "revert", "style", "test")
# One line, without control characters, so it is safe as a commit subject and in a terminal.
SUMMARY = r"[^\s\x00-\x1f\x7f][^\x00-\x1f\x7f\x85\u2028\u2029]*"
HEADER = re.compile(rf"(?:{'|'.join(TYPES)})(?:\([a-z0-9][a-z0-9._/-]*\))?!?: {SUMMARY}")
MAX_LENGTH = 100


def problem(title: str) -> str | None:
    """Why `title` is not a conventional commit header, or None when it is one."""
    if len(title) > MAX_LENGTH:
        return f"has {len(title)} characters, more than {MAX_LENGTH}"
    if not HEADER.fullmatch(title):
        return f"must read `type(optional scope): summary`, the type one of {', '.join(TYPES)}"
    return None


def main() -> int:
    why = problem(os.environ.get("PR_TITLE", ""))
    if why is None:
        return 0
    # Never echo the title: a log line starting with :: is a workflow command.
    print(f"The pull request title {why}.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
