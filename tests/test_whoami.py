import pytest

from aztec_agent_mcp import VERSION
from aztec_agent_mcp.limits import LIMITS
from dev.fake_slack import REPO, FakeSlack
from tests.conftest import Server

pytestmark = pytest.mark.anyio


async def test_whoami_names_the_caller_its_owner_and_the_limits_without_calling_slack(
    server: Server, fake: FakeSlack
) -> None:
    assert await server.call("bob", "whoami") == {
        "label": "bob",
        "owner": {"name": "Bob Example", "user_id": "UBOB1"},
        "repo": REPO,
        "server_version": VERSION,
        "limits": dict(LIMITS),
    }
    assert (await server.call("carol", "whoami"))["owner"] is None
    assert fake.calls == []


async def test_an_owner_file_that_changes_is_read_on_the_next_call(server: Server, fake: FakeSlack) -> None:
    owners = server.keys_dir.parent / "owners"
    (owners / "bob.json").write_text('{"name": "Bob Example", "user_id": "UBOB1"')
    assert (await server.call("bob", "whoami"))["owner"] is None
    (owners / "carol.json").write_text('{"name": "Carol Example", "user_id": "WCAROL1"}')
    assert (await server.call("carol", "whoami"))["owner"] == {"name": "Carol Example", "user_id": "WCAROL1"}
