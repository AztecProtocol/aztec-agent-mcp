"""sync_keys.py seeds only the labels it is given, against a stub Parameter Store."""

import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
MARKER = "/aztec-agent-mcp/keys-initialized"


class NotFoundError(Exception):
    pass


class AlreadyExistsError(Exception):
    pass


class StubSSM:
    exceptions = SimpleNamespace(ParameterNotFound=NotFoundError, ParameterAlreadyExists=AlreadyExistsError)

    def __init__(self):
        self.written = []

    def get_parameter(self, Name, **_):
        raise NotFoundError(Name)

    def put_parameter(self, **parameter):
        self.written.append(parameter)

    def get_paginator(self, _):
        return SimpleNamespace(paginate=lambda **_: [{"Parameters": []}])


def run(monkeypatch, *argv):
    ssm = StubSSM()
    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=lambda *_, **__: ssm))
    monkeypatch.setattr(sys, "argv", ["sync_keys.py", *argv])
    # The script owns /etc/aztec-agent-mcp/keys on the host; keep the test off the filesystem.
    monkeypatch.setattr(Path, "mkdir", lambda *_, **__: None)
    monkeypatch.setattr(Path, "iterdir", lambda _: iter(()))
    runpy.run_path(str(ROOT / "sync_keys.py"), run_name="__main__")
    return ssm.written


def test_initial_seeds_exactly_the_given_labels(monkeypatch):
    assert run(monkeypatch, "initial") == []
    written = run(monkeypatch, "initial", "alpha", "beta")
    assert [w["Name"] for w in written] == [
        "/aztec-agent-mcp/client-keys/alpha",
        "/aztec-agent-mcp/client-keys/beta",
        MARKER,
    ]
    assert all(w["Value"].startswith(w["Name"].rsplit("/", 1)[1] + ".") for w in written[:2])
    assert not any(w["Overwrite"] for w in written[:2])


def test_invalid_label_writes_nothing(monkeypatch):
    with pytest.raises(SystemExit) as exit_info:
        run(monkeypatch, "initial", "alpha", "../Bad")
    assert exit_info.value.code == 2
    with pytest.raises(SystemExit):
        run(monkeypatch, "issue", "alpha", "beta")
