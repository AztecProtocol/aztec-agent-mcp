"""sync_keys.py seeds only the labels it is given, against a stub Parameter Store."""

import runpy
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn

import pytest

ROOT = Path(__file__).resolve().parent.parent
MARKER = "/aztec-agent-mcp/keys-initialized"


class NotFoundError(Exception):
    pass


class AlreadyExistsError(Exception):
    pass


class StubSSM:
    exceptions = SimpleNamespace(ParameterNotFound=NotFoundError, ParameterAlreadyExists=AlreadyExistsError)

    def __init__(self) -> None:
        self.written: list[dict[str, Any]] = []

    def get_parameter(self, Name: str, **_: object) -> NoReturn:
        raise NotFoundError(Name)

    def put_parameter(self, **parameter: Any) -> None:
        self.written.append(parameter)

    def get_paginator(self, _: str) -> SimpleNamespace:
        return SimpleNamespace(paginate=lambda **_: [{"Parameters": []}])


@pytest.fixture
def ssm(monkeypatch: pytest.MonkeyPatch) -> StubSSM:
    stub = StubSSM()
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=lambda *_, **__: stub))
    # The script owns /etc/aztec-agent-mcp/keys on the host; keep the test off the filesystem.
    monkeypatch.setattr(Path, "mkdir", lambda *_, **__: None)
    monkeypatch.setattr(Path, "iterdir", lambda _: iter(()))
    return stub


def run(monkeypatch: pytest.MonkeyPatch, *argv: str) -> None:
    monkeypatch.setattr(sys, "argv", ["sync_keys.py", *argv])
    runpy.run_path(str(ROOT / "deploy/sync_keys.py"), run_name="__main__")


def test_initial_seeds_exactly_the_given_labels(monkeypatch: pytest.MonkeyPatch, ssm: StubSSM) -> None:
    run(monkeypatch, "initial")
    assert ssm.written == []
    run(monkeypatch, "initial", "alpha", "beta")
    assert [w["Name"] for w in ssm.written] == [
        "/aztec-agent-mcp/client-keys/alpha",
        "/aztec-agent-mcp/client-keys/beta",
        MARKER,
    ]
    assert all(w["Value"].startswith(w["Name"].rsplit("/", 1)[1] + ".") for w in ssm.written[:2])
    assert not any(w["Overwrite"] for w in ssm.written[:2])


@pytest.mark.parametrize("argv", [("initial", "alpha", "../Bad"), ("issue", "alpha", "beta")])
def test_invalid_label_writes_nothing(monkeypatch: pytest.MonkeyPatch, ssm: StubSSM, argv: tuple[str, ...]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        run(monkeypatch, *argv)
    assert exit_info.value.code == 2
    assert ssm.written == []
