import asyncio
import json
from pathlib import Path
import tempfile
import unittest

import httpx

from agent_keys import issue
from server import CHANNEL, create_app


class RemoteAccessTest(unittest.IsolatedAsyncioTestCase):
    async def test_two_independent_clients(self):
        calls = []

        def slack(request):
            args = json.loads(request.content) if request.method == "POST" else dict(request.url.params)
            self.assertEqual(args["channel"], CHANNEL)
            self.assertEqual(request.headers["authorization"], "Bearer xoxb-fixture")
            calls.append((request.url.path, args))
            return httpx.Response(200, json={"ok": True, "ts": "1796746000.000001", "messages": []})

        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            alice, bob = (issue(directory, name) for name in ("alice", "bob"))
            origin = "https://mcp.example.org"
            async with httpx.AsyncClient(transport=httpx.MockTransport(slack)) as upstream:
                app = create_app("xoxb-fixture", origin, directory, upstream)
                async with app_lifespan(app), httpx.AsyncClient(
                    base_url=origin, transport=httpx.ASGITransport(app=app)
                ) as http:
                    async def rpc(key, method, params, **extra):
                        return await http.post("/mcp", json={
                            "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
                        }, headers={"Accept": "application/json, text/event-stream",
                                    "Authorization": "Bearer " + key, **extra})

                    init = {"protocolVersion": "2025-11-25", "capabilities": {},
                            "clientInfo": {"name": "smoke", "version": "1"}}
                    for key in (alice, bob):
                        response = await rpc(key, "initialize", init)
                        self.assertIn("serverInfo", response.json()["result"])
                        tools = (await rpc(key, "tools/list", {})).json()["result"]["tools"]
                        self.assertEqual({t["name"] for t in tools}, {"send_message", "read_messages"})
                    for key in ("", "junk", "alice."+bob.split(".")[1]):
                        self.assertEqual((await rpc(key, "tools/list", {})).status_code, 401)
                    forbidden = await rpc(alice, "tools/list", {}, Origin="https://other.example")
                    self.assertEqual(forbidden.status_code, 403)

                    async def post(key, text):
                        return (await rpc(key, "tools/call", {
                            "name": "send_message", "arguments": {"text": text, "thread_ts": "1796746000.000001"}
                        })).json()["result"]
                    sent = await asyncio.gather(post(alice, "one"), post(bob, "two"))
                    self.assertTrue(all(not r.get("isError") for r in sent), sent)
                    self.assertCountEqual([args["text"] for _, args in calls], ["[alice] one", "[bob] two"])
                    self.assertTrue(all(a["thread_ts"]=="1796746000.000001" for _,a in calls))
                    for args, path in [({}, "history"), ({"thread_ts":"1796746000.000001"}, "replies")]:
                        result = await rpc(bob, "tools/call", {"name": "read_messages", "arguments": args})
                        self.assertFalse(result.json()["result"].get("isError"))
                        self.assertTrue(calls[-1][0].endswith("conversations."+path))
                    (directory / "alice").unlink()
                    self.assertEqual((await rpc(alice, "tools/list", {})).status_code, 401)
                    self.assertIn("result", (await rpc(bob, "tools/list", {})).json())


from contextlib import asynccontextmanager


@asynccontextmanager
async def app_lifespan(app):
    incoming, outgoing = asyncio.Queue(), asyncio.Queue()
    task = asyncio.create_task(app({"type":"lifespan","asgi":{"version":"3.0"},
                                    "state":{}}, incoming.get, outgoing.put))
    await incoming.put({"type":"lifespan.startup"})
    assert (await asyncio.wait_for(outgoing.get(),5))["type"] == "lifespan.startup.complete"
    try:
        yield
    finally:
        await incoming.put({"type":"lifespan.shutdown"})
        assert (await asyncio.wait_for(outgoing.get(),5))["type"] == "lifespan.shutdown.complete"
        await task

if __name__ == "__main__":
    unittest.main()
