"""The only URLs a post may link to: this channel's permalinks and pages of the configured repository.

Each builder takes validated values and refuses anything else, so no caller string becomes part of a URL.
"""

import re
from dataclasses import dataclass

TS = re.compile(r"[0-9]{10,}\.[0-9]{6}")
SHA = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class Url:
    value: str


def permalink(workspace: str, channel: str, ts: str, thread_ts: str | None = None) -> Url:
    """Slack's message link, built rather than fetched; a reply also names its parent, as Slack's own links do."""
    if not TS.fullmatch(ts) or (thread_ts is not None and not TS.fullmatch(thread_ts)):
        raise ValueError("not a Slack ts")
    url = f"{workspace}/archives/{channel}/p{ts.replace('.', '')}"
    if thread_ts is not None and thread_ts != ts:
        url += f"?thread_ts={thread_ts}&cid={channel}"
    return Url(url)


def _number(value: int) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError("not a positive number")
    return value


def pull(repo: str, number: int) -> Url:
    return Url(f"https://github.com/{repo}/pull/{_number(number)}")


def issue(repo: str, number: int) -> Url:
    return Url(f"https://github.com/{repo}/issues/{_number(number)}")


def run(repo: str, run_id: int) -> Url:
    return Url(f"https://github.com/{repo}/actions/runs/{_number(run_id)}")


def commit(repo: str, sha: str) -> Url:
    if not SHA.fullmatch(sha):
        raise ValueError("not a full commit sha")
    return Url(f"https://github.com/{repo}/commit/{sha}")
