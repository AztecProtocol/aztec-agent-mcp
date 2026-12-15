"""deploy/sync_keys.py against a stub Parameter Store, on temporary dirs, with no boto3 and no network.

Credentials are assembled at run time, so this file never carries what the secret scanner looks for.
"""

import base64
import hashlib
import importlib.util
import json
import os
import stat
import sys
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from aztec_agent_mcp import keys as package
from aztec_agent_mcp import owners as package_owners
from aztec_agent_mcp import slack

ROOT = Path(__file__).resolve().parent.parent
PREFIX = "/aztec-agent-mcp-staging"


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sync_keys", ROOT / "deploy" / "sync_keys.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sync_keys = load()


def secret(label: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(label.encode()).digest()).decode()[:43]


def key(label: str) -> str:
    return f"{label}.{secret(label)}"


def digest(label: str) -> str:
    return hashlib.sha256(secret(label).encode()).hexdigest() + "\n"


def owner(name: str, user_id: str) -> str:
    return json.dumps({"user_id": user_id, "name": name})


def owner_file(name: str, user_id: str) -> str:
    return json.dumps({"name": name, "user_id": user_id}, sort_keys=True) + "\n"


class ClientError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.response = {"Error": {"Code": code, "Message": message}}


Page = dict[str, str] | Exception


class StubSSM:
    """GetParametersByPath over fixed pages per tree; an Exception page raises when the paginator reaches it."""

    exceptions = SimpleNamespace(ClientError=ClientError)

    def __init__(self, keys: list[Page] | None = None, owners: list[Page] | None = None) -> None:
        self.trees = {f"{PREFIX}/client-keys": keys or [{}], f"{PREFIX}/owners": owners or [{}]}
        self.decrypted: dict[str, bool] = {}

    def get_paginator(self, operation: str) -> SimpleNamespace:
        assert operation == "get_parameters_by_path"
        return SimpleNamespace(paginate=self.paginate)

    def paginate(self, **request: Any) -> Iterator[dict[str, Any]]:
        path = request["Path"]
        self.decrypted[path] = bool(request.get("WithDecryption"))
        for page in self.trees[path]:
            if isinstance(page, Exception):
                raise page
            yield {"Parameters": [{"Name": f"{path}/{label}", "Value": value} for label, value in page.items()]}


@dataclass(frozen=True)
class Host:
    keys: Path
    owners: Path

    def refresh(self, ssm: StubSSM) -> int:
        code: int = sync_keys.refresh(ssm, PREFIX, self.keys, self.owners)
        return code

    def files(self) -> dict[str, str]:
        return {f"{d.name}/{p.name}": p.read_text() for d in (self.keys, self.owners) for p in sorted(d.iterdir())}


@pytest.fixture
def host(tmp_path: Path) -> Host:
    host = Host(tmp_path / "keys", tmp_path / "owners")
    host.keys.mkdir()
    host.owners.mkdir()
    return host


def test_a_fresh_host_settles_owners_before_keys_and_mirrors_ownerless_labels(
    host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    order: list[str] = []
    write = sync_keys.write

    def recorded(path: Path, text: str) -> None:
        order.append(f"{path.parent.name}/{path.name}")
        write(path, text)

    monkeypatch.setattr(sync_keys, "write", recorded)
    labels = ("agent-a", "agent-b", "commission", "test-noowner")
    owned = {label: owner("Owner", "UOWNER") for label in labels[:2]}
    ssm = StubSSM(keys=[{label: key(label) for label in labels}], owners=[owned])
    for _ in range(2):  # the second sync rewrites no owner and refuses nothing
        assert host.refresh(ssm) == 0
    assert order == ["owners/agent-a.json", "owners/agent-b.json", *[f"keys/{label}" for label in labels] * 2]
    assert sorted(p.name for p in host.owners.iterdir()) == ["agent-a.json", "agent-b.json"]
    assert capsys.readouterr().err == ""


def test_a_label_s_first_owner_never_inherits_a_digest_issued_before_it(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    (host.keys / "agent-b").write_text(digest("earlier"))
    write = sync_keys.write

    def full(path: Path, text: str) -> None:
        if path.parent == host.keys:
            raise OSError(28, "No space left on device")
        write(path, text)

    monkeypatch.setattr(sync_keys, "write", full)
    with pytest.raises(OSError):
        host.refresh(StubSSM(keys=[{"agent-b": key("agent-b")}], owners=[{"agent-b": owner("Owner", "UOWNER")}]))
    assert host.files() == {"owners/agent-b.json": owner_file("Owner", "UOWNER")}


def test_an_owner_given_later_keeps_the_label_s_key(host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    assert host.refresh(StubSSM(keys=[{"alpha": key("alpha")}])) == 0
    assert host.refresh(StubSSM(keys=[{"alpha": key("alpha")}], owners=[{"alpha": owner("Alpha", "UALPHA")}])) == 0
    assert host.files() == {"keys/alpha": digest("alpha"), "owners/alpha.json": owner_file("Alpha", "UALPHA")}
    assert capsys.readouterr().err == ""


def test_a_label_never_changes_hands(host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    (host.keys / "alpha").write_text(digest("alpha"))
    kept = {"alpha.json": owner_file("Alpha", "UALPHA"), "retired.json": owner_file("Retired", "URETIRED")}
    for name, text in kept.items():
        (host.owners / name).write_text(text)
    keys = {label: key(label) for label in ("alpha", "retired", "commission")}
    assert host.refresh(StubSSM(keys=[keys], owners=[{"alpha": owner("Other", "UOTHER")}])) == 0
    assert host.files() == {"keys/commission": digest("commission"), **{f"owners/{n}": t for n, t in kept.items()}}
    err = capsys.readouterr().err
    assert "refused to reassign owner of alpha" in err and "withheld key alpha" in err and "withheld key retired" in err


def test_keys_publish_with_or_without_an_owner_and_stale_ones_go(host: Host) -> None:
    (host.keys / "gone").write_text(digest("gone"))
    (host.keys / "NOTES").write_text("not a label\n")
    ssm = StubSSM(keys=[{"alpha": key("alpha")}, {"beta": key("beta")}], owners=[{"alpha": owner("Alpha", "UALPHA")}])
    assert host.refresh(ssm) == 0
    assert host.files() == {
        "keys/NOTES": "not a label\n",
        "keys/alpha": digest("alpha"),
        "keys/beta": digest("beta"),
        "owners/alpha.json": owner_file("Alpha", "UALPHA"),
    }
    assert (host.keys / "beta").stat().st_mode & 0o777 == 0o644
    assert ssm.decrypted == {f"{PREFIX}/client-keys": True, f"{PREFIX}/owners": False}


class ReadTimeoutError(ConnectionError):
    """As botocore raises a read timeout: with a `response` attribute that is None."""

    response = None


@pytest.mark.parametrize("tree", ["keys", "owners"])
def test_a_failed_page_touches_no_file_and_names_only_the_class(
    host: Host, capsys: pytest.CaptureFixture[str], tree: str
) -> None:
    (host.keys / "alpha").write_text(digest("alpha"))
    (host.owners / "alpha.json").write_text(owner_file("Alpha", "UALPHA"))
    before = host.files()
    pages: dict[str, list[Page]] = {"keys": [{"beta": key("beta")}], "owners": [{"beta": owner("Beta", "UBETA")}]}
    failure = {"keys": ConnectionError, "owners": ReadTimeoutError}[tree]  # no `response`, or one that is None
    pages[tree].append(failure(key("leak")))
    assert host.refresh(StubSSM(**pages)) == 1
    assert host.files() == before
    assert capsys.readouterr() == ("", f"sync_keys: read failed: {failure.__name__}\n")


def test_a_client_error_prints_only_its_code(host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    ssm = StubSSM(keys=[ClientError("AccessDeniedException", f"not authorized to read {key('leak')}")])
    assert host.refresh(ssm) == 1
    out, err = capsys.readouterr()
    assert secret("leak") not in out + err
    assert (out, err) == ("", "sync_keys: read failed: AccessDeniedException\n")


def test_an_invalid_key_is_skipped_and_its_old_digest_removed(host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    (host.keys / "short").write_text(digest("short"))
    entries = {"alpha": key("alpha"), "short": key("short")[:-1], "swapped": key("other"), "Upper": key("Upper")}
    assert host.refresh(StubSSM(keys=[entries])) == 0
    assert host.files() == {"keys/alpha": digest("alpha")}
    err = capsys.readouterr().err
    assert err.count("skipped invalid key") == 3
    assert not any(value.partition(".")[2] in err for value in entries.values())


def test_an_owner_is_written_in_the_exact_shape(host: Host) -> None:
    assert host.refresh(StubSSM(owners=[{"alpha": owner("Alpha Tester", "UALPHA")}])) == 0
    path = host.owners / "alpha.json"
    assert path.read_text() == '{"name": "Alpha Tester", "user_id": "UALPHA"}\n'
    assert path.stat().st_mode & 0o777 == 0o644


def test_an_invalid_owner_entry_is_skipped(host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    invalid = {
        "garbled": "{",
        "listed": "[]",
        "extra": json.dumps({"name": "A", "user_id": "UA", "admin": True}),
        "missing": json.dumps({"name": "A"}),
        "typed": json.dumps({"name": 1, "user_id": "UA"}),
        "unnamed": owner("", "UA"),
        "long": owner("A" * 81, "UA"),
        "newline": owner("A\nB", "UA"),
        "lower": owner("A", "ua"),
        "trailing": owner("A", "UA\n"),
        "Upper": owner("A", "UA"),
    }
    assert host.refresh(StubSSM(owners=[{**invalid, "edge": owner("A" * 80, "WA")}])) == 0
    assert host.files() == {"owners/edge.json": owner_file("A" * 80, "WA")}
    assert capsys.readouterr().err.count("skipped invalid owner") == len(invalid)


def test_an_owner_reassignment_is_refused_and_a_rename_applied(host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    (host.owners / "alpha.json").write_text(owner_file("Alpha", "UALPHA"))
    (host.owners / "beta.json").write_text(owner_file("Beta", "UBETA"))
    ssm = StubSSM(owners=[{"alpha": owner("Mallory", "UMALLORY"), "beta": owner("Beta Renamed", "UBETA")}])
    assert host.refresh(ssm) == 0
    assert host.files() == {
        "owners/alpha.json": owner_file("Alpha", "UALPHA"),
        "owners/beta.json": owner_file("Beta Renamed", "UBETA"),
    }
    assert capsys.readouterr().err == "sync_keys: refused to reassign owner of alpha; the old owner file is kept\n"


def test_a_retired_label_keeps_its_owner_file(host: Host) -> None:
    assert host.refresh(StubSSM(keys=[{"alpha": key("alpha")}], owners=[{"alpha": owner("Alpha", "UALPHA")}])) == 0
    assert host.refresh(StubSSM()) == 0
    assert host.files() == {"owners/alpha.json": owner_file("Alpha", "UALPHA")}


ICON_MAP = json.dumps({"bob": ":owl:", "alpha": ":crab:"}, indent=1)
ICON_FILE = '{"alpha": ":crab:", "bob": ":owl:"}\n'
# 64 labels, and a map whose canonical text is exactly the service's cap: the largest of each the kit mirrors.
WIDEST = json.dumps({f"agent-{n}": f":i{n}:" for n in range(64)})
LONGEST = json.dumps({f"{n:048d}": f":{n:032d}:" for n in range(45)} | {"zzz": f":{45:032d}:"})


def refresh_at_once(host: Host, ssm: StubSSM) -> int:
    done: list[int] = []
    worker = threading.Thread(target=lambda: done.append(host.refresh(ssm)), daemon=True)
    worker.start()
    worker.join(5)
    assert done, "refresh blocked"
    return done[0]


def test_the_icon_map_is_mirrored_in_canonical_form_only_when_it_changes_and_removed_when_gone(
    host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    written: list[str] = []
    write = sync_keys.write

    def recorded(path: Path, text: str) -> None:
        written.append(path.name)
        write(path, text)

    monkeypatch.setattr(sync_keys, "write", recorded)
    for _ in range(2):
        assert host.refresh(StubSSM(owners=[{"icons.map": ICON_MAP}])) == 0
    assert host.files() == {"owners/icons.map": ICON_FILE} and written == ["icons.map"]
    assert (host.owners / "icons.map").stat().st_mode & 0o777 == 0o644
    assert host.refresh(StubSSM()) == 0
    assert host.files() == {} and capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "text",
    [
        "{",
        "[]",
        json.dumps({f"agent-{n}": f":i{n}:" for n in range(65)}),
        LONGEST.replace('"zzz"', '"zzzz"'),
        json.dumps({"Alpha": ":crab:"}),
        json.dumps({"alpha": "crab"}),
        json.dumps({"alpha": ":Crab:"}),
        json.dumps({"alpha": 1}),
        '{"alpha": ' + "[" * 2000 + "]" * 2000 + "}",
        json.dumps({"alpha": ":crab:", "bob": ":crab:"}),
    ],
)
def test_an_invalid_icon_map_keeps_the_mirrored_one(host: Host, capsys: pytest.CaptureFixture[str], text: str) -> None:
    (host.owners / "icons.map").write_text(ICON_FILE)
    assert host.refresh(StubSSM(owners=[{"icons.map": text}])) == 0
    assert host.files() == {"owners/icons.map": ICON_FILE}
    assert capsys.readouterr().err == "sync_keys: skipped invalid icons.map\n"


@pytest.mark.parametrize("largest", [WIDEST, LONGEST])
def test_the_icon_map_is_never_an_owner_or_a_key(host: Host, capsys: pytest.CaptureFixture[str], largest: str) -> None:
    keys: list[Page] = [{"alpha": key("alpha"), "commission": key("commission")}]
    owners = {"alpha": owner("Alpha", "UALPHA")}
    assert host.refresh(StubSSM(keys=keys, owners=[owners])) == 0
    without = host.files()
    assert host.refresh(StubSSM(keys=keys, owners=[{**owners, "icons.map": largest}])) == 0
    mirrored = json.dumps(json.loads(largest), sort_keys=True) + "\n"
    assert host.files() == {**without, "owners/icons.map": mirrored} and len(mirrored) <= 4096
    assert capsys.readouterr().err == ""


def test_an_unowned_key_named_like_the_map_is_still_published(host: Host) -> None:
    ssm = StubSSM(keys=[{"icons": key("icons")}], owners=[{"icons.map": ICON_MAP}])
    for _ in range(2):  # the second finds the map on disk, which is no owner file of the label icons
        assert host.refresh(ssm) == 0
    assert host.files() == {"keys/icons": digest("icons"), "owners/icons.map": ICON_FILE}


@pytest.mark.parametrize("planted", ["a FIFO", "a symlink"])
def test_whatever_else_holds_the_icon_map_s_path_is_replaced_unread(host: Host, tmp_path: Path, planted: str) -> None:
    path, target = host.owners / "icons.map", tmp_path / "target"
    target.write_text(ICON_FILE)  # what the mirror would write: a symlink to it must still go
    if planted == "a FIFO":
        os.mkfifo(path)
    else:
        path.symlink_to(target)
    assert refresh_at_once(host, StubSSM(owners=[{"icons.map": ICON_MAP}])) == 0
    assert stat.S_ISREG(path.lstat().st_mode) and path.read_text() == ICON_FILE
    assert stat.S_ISREG(target.lstat().st_mode) and target.read_text() == ICON_FILE


def test_a_regular_file_at_the_icon_map_s_path_is_read_only_at_the_canonical_size(
    host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path, ssm = host.owners / "icons.map", StubSSM(owners=[{"icons.map": ICON_MAP}])
    path.write_text(ICON_FILE.replace("owl", "cat"))
    assert host.refresh(ssm) == 0 and path.read_text() == ICON_FILE
    path.write_text(ICON_FILE * 4096)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", lambda self: pytest.fail(f"read {self.name} whole"))
        assert host.refresh(ssm) == 0
    assert path.read_text() == ICON_FILE and capsys.readouterr().err == ""


def test_a_directory_at_the_icon_map_s_path_leaves_no_temporary_file(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    (host.owners / "icons.map").mkdir()
    ssm = StubSSM(keys=[{"alpha": key("alpha")}], owners=[{"alpha": owner("Alpha", "UALPHA"), "icons.map": ICON_MAP}])
    for _ in range(2):
        assert host.refresh(ssm) == 0
    assert sorted(p.name for p in host.owners.iterdir()) == ["alpha.json", "icons.map"]
    assert (host.keys / "alpha").read_text() == digest("alpha")
    assert capsys.readouterr().err == "sync_keys: icons.map not mirrored: IsADirectoryError\n" * 2


def test_a_failed_icon_map_step_changes_no_key_owner_or_exit_code(
    host: Host, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write = sync_keys.write

    def full(path: Path, text: str) -> None:
        if path.name == "icons.map":
            raise OSError(28, "No space left on device")
        write(path, text)

    monkeypatch.setattr(sync_keys, "write", full)
    ssm = StubSSM(keys=[{"alpha": key("alpha")}], owners=[{"alpha": owner("Alpha", "UALPHA"), "icons.map": ICON_MAP}])
    assert host.refresh(ssm) == 0
    assert host.files() == {"keys/alpha": digest("alpha"), "owners/alpha.json": owner_file("Alpha", "UALPHA")}
    assert capsys.readouterr().err == "sync_keys: icons.map not mirrored: OSError\n"


def test_patterns_match_the_package() -> None:
    assert sync_keys.LABEL.pattern == package.LABEL.pattern
    assert sync_keys.SECRET.pattern == package.SECRET.pattern
    assert sync_keys.USER_ID.pattern == package_owners.USER_ID.pattern and package_owners.NAME_MAX == 80
    assert sync_keys.MAP == slack.ICON_MAP and all(sync_keys.ICON.fullmatch(icon) for icon in slack.ICONS)
    assert sync_keys.MAP_MAX == slack.ICON_MAP_MAX


@pytest.mark.parametrize(("env", "suffix"), [("production", ""), ("staging", "-staging")])
def test_main_derives_every_path_from_the_env(monkeypatch: pytest.MonkeyPatch, env: str, suffix: str) -> None:
    client, calls = object(), list[tuple[Any, ...]]()

    def boto3_client(*args: str, **kwargs: str) -> object:
        calls.append((args, kwargs))
        return client

    def refresh(*args: object) -> int:
        calls.append(args)
        return 0

    monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(client=boto3_client))
    monkeypatch.setattr(sync_keys, "refresh", refresh)
    assert sync_keys.main(["refresh", "--env", env]) == 0
    cfg = Path(f"/etc/aztec-agent-mcp{suffix}")
    assert calls == [
        (("ssm",), {"region_name": "eu-west-2"}),
        (client, f"/aztec-agent-mcp{suffix}", cfg / "keys", cfg / "owners"),
    ]


@pytest.mark.parametrize("argv", [["refresh", "--env", "prod"], ["issue", "--env", "staging"], ["refresh"]])
def test_cli_accepts_only_refresh_on_a_known_env(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        sync_keys.main(argv)
    assert exit_info.value.code == 2
