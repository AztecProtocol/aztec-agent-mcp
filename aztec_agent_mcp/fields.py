"""Validated value types shared by tool parameters and message metadata."""

import re
from typing import Annotated

from pydantic import AfterValidator, BeforeValidator, Field, Strict, StringConstraints

from aztec_agent_mcp.keys import LABEL
from aztec_agent_mcp.limits import LIMITS

Ts = Annotated[str, StringConstraints(pattern=r"^[0-9]{10,}\.[0-9]{6}$")]
Label = Annotated[str, StringConstraints(pattern=f"^{LABEL.pattern}$")]
# Strict, so a JSON true is not read as 1.
Number = Annotated[int, Strict(), Field(gt=0, lt=2**53)]
Sha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]

# `git check-ref-format --branch`, at most 200 characters; `@` alone is git's shorthand for the current branch.
REF = re.compile(r"(?![-/.])(?!HEAD$|@$)(?!.*(?:\.\.|//|/\.|@\{|\.lock/))[^\s~^:?*\[\\]{1,200}(?<![./])(?<!\.lock)")


# These run before trimming, so a separator or control character at either end is refused, not silently dropped.
def _one_line(value: object) -> object:
    # isprintable() is False for control and format characters (bidi overrides and isolates, zero-width marks) and
    # for line and paragraph separators, so none can fake a line break or reorder what people see.
    if isinstance(value, str) and not value.isprintable():
        raise ValueError("must be one line of printable text")
    return value


def _lines(value: object) -> object:
    if isinstance(value, str) and not all(line.isprintable() for line in value.split("\n")):
        raise ValueError("must be printable text; line breaks are the only control characters allowed")
    return value


def _ref(value: str) -> str:
    if not (value.isprintable() and REF.fullmatch(value)):
        raise ValueError("must be a git branch name")
    return value


def _trimmed(max_length: int) -> StringConstraints:
    return StringConstraints(strip_whitespace=True, min_length=1, max_length=max_length)


Title = Annotated[str, _trimmed(LIMITS["title_max"]), BeforeValidator(_one_line)]
Goal = Annotated[str, _trimmed(LIMITS["goal_max"]), BeforeValidator(_one_line)]
Reason = Annotated[str, _trimmed(LIMITS["reason_max"]), BeforeValidator(_one_line)]
PartOf = Annotated[str, _trimmed(LIMITS["part_of_max"]), BeforeValidator(_one_line)]
Note = Annotated[str, _trimmed(LIMITS["note_max"]), BeforeValidator(_lines)]
UpdateText = Annotated[str, _trimmed(LIMITS["text_max"]), BeforeValidator(_lines)]
MessageText = Annotated[str, _trimmed(LIMITS["message_max"]), BeforeValidator(_lines)]
Branch = Annotated[str, AfterValidator(_ref)]
