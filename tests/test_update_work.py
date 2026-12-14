from typing import Any

import pytest

from dev.fake_slack import BOT_ID, BOT_USER, EPOCH, REPO, FakeSlack
from tests.conftest import Server
from tests.support import HEADERS, HOSTILE, REACH, head, last_post, ours, texts, update, work

pytestmark = pytest.mark.anyio


def writes(fake: FakeSlack) -> list[str]:
    return [call.method for call in fake.calls if call.method.startswith("chat.")]


def users(fake: FakeSlack) -> list[str]:
    elements = last_post(fake).params["blocks"][0]["elements"]
    return [leaf["user_id"] for section in elements for leaf in section["elements"] if leaf["type"] == "user"]


async def thread(server: Server, ts: str) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = (await server.call("bob", "read_messages", thread_ts=ts))["messages"]
    return messages


async def test_a_pr_number_sets_pr_open_links_it_and_records_the_change(server: Server, fake: FakeSlack) -> None:
    ts = head(fake, "alice")
    answer = await server.call("alice", "update_work", ts=ts, pr=201)
    assert answer["status"] == "pr_open" and answer["ts"] == ts
    edit = next(call for call in fake.calls if call.method == "chat.update")
    assert "Status: :twisted_rightwards_arrows: · PR open" in edit.params["text"].splitlines()
    assert {"type": "link", "url": f"https://github.com/{REPO}/pull/201", "text": "#201"} in (
        edit.params["blocks"][0]["elements"][0]["elements"]
    )
    head_read, record = await thread(server, ts)
    assert head_read["from"]["label"] == "alice"
    assert head_read["work"]["status"] == "pr_open" and head_read["work"]["pr"] == 201
    assert head_read["work"]["title"] == "alice work"
    assert record["ts"] == answer["reply_ts"] and record["kind"] == "change" and record["work_ts"] == ts
    posted = next(call for call in fake.calls if call.method == "chat.postMessage").params
    pull = {"type": "link", "url": f"https://github.com/{REPO}/pull/201", "text": "#201"}
    arrow = [{"type": "emoji", "name": "arrow_forward"}, {"type": "text", "text": " → "}]
    reached = [{"type": "emoji", "name": "twisted_rightwards_arrows"}, {"type": "text", "text": " PR open"}]
    # The rows it changed, as the head shows them and in its order; only the server's labels are bold.
    assert posted["blocks"][0]["elements"] == [
        {
            "type": "rich_text_section",
            "elements": [
                {"type": "emoji", "name": "repeat"},
                {"type": "text", "text": " "},
                {"type": "text", "text": "[alice]", "style": {"bold": True}},
                {"type": "text", "text": " "},
                {"type": "text", "text": "PR:", "style": {"bold": True}},
                {"type": "text", "text": " "},
                pull,
                {"type": "text", "text": "\n"},
                {"type": "text", "text": "Status:", "style": {"bold": True}},
                {"type": "text", "text": " "},
                *arrow,
                *reached,
            ],
        }
    ]
    assert await server.error("bob", "update_work", ts=ts, status="merged") == (
        "not_your_work: only the label that declared this head may change it."
    )


async def test_each_reply_starts_with_its_kind_and_label_and_a_note_starts_its_own_line(
    server: Server, fake: FakeSlack
) -> None:
    mine, theirs = head(fake, "alice"), head(fake, "bob")
    await server.call("alice", "update_work", ts=mine, status="needs_person", note="Same file?", about=theirs)
    await server.call("alice", "update_work", ts=mine, status="cancelled", note="Cancelled to test")
    hand, pointer, change = (call.params for call in fake.calls if call.method == "chat.postMessage")
    label = {"type": "text", "text": "[alice]", "style": {"bold": True}}
    for params, marker in ((hand, "hand"), (pointer, "point_right"), (change, "repeat")):
        start = [{"type": "emoji", "name": marker}, {"type": "text", "text": " "}, label]
        assert params["blocks"][0]["elements"][0]["elements"][:3] == start
        assert params["text"].startswith(f":{marker}: [alice] ")
    for params, lead, said in ((change, "Note:", "Cancelled to test"), (hand, "Question:", "Same file?")):
        status, note = params["blocks"][0]["elements"]
        lead_line = [{"type": "text", "text": "\n"}, {"type": "text", "text": lead, "style": {"bold": True}}]
        assert status["elements"][-3:] == [*lead_line, {"type": "text", "text": "\n"}]
        assert note == {"type": "rich_text_quote", "elements": [{"type": "text", "text": said}]}
        assert params["text"].splitlines()[-2:] == [lead, f"&gt; {said}"]
    # Reads drop the marker with the label; `kind` says what each reply is.
    hand_read = (await thread(server, mine))[1]
    assert hand_read["kind"] == "hand"
    lines = hand_read["text"].splitlines()
    assert lines[0] == "Needs a person: @Alice Example and @Bob Example, about [bob] bob work"
    assert lines[-2:] == ["Question:", "Same file?"]
    pointer_read = (await thread(server, theirs))[-1]
    assert (pointer_read["kind"], pointer_read["text"]) == ("pointer", "raised a hand about this work: the question")


async def test_each_reply_reads_as_the_rows_it_changed_or_whom_it_asks(server: Server, fake: FakeSlack) -> None:
    mine, theirs = head(fake, "alice"), head(fake, "bob")
    await server.call("alice", "update_work", ts=mine, pr=201)
    await server.call("alice", "update_work", ts=mine, status="needs_person", note="Same file?", about=theirs)
    await server.call("alice", "update_work", ts=mine, status="working")
    # A note that starts like a label is still only the caller's quoted text.
    await server.call("alice", "update_work", ts=mine, goal="A sharper goal", note="Note: scope cut after review")
    await server.call("alice", "update_work", ts=mine, status="cancelled")
    assert [reply["text"] for reply in (await thread(server, mine))[1:]] == [
        "PR: #201\nStatus: :arrow_forward: → :twisted_rightwards_arrows: PR open",
        "Needs a person: @Alice Example and @Bob Example, about [bob] bob work\nQuestion:\nSame file?",
        "Status: :raised_hand: → :arrow_forward: Working",
        "Goal: A sharper goal\nNote:\nNote: scope cut after review",
        "Status: :arrow_forward: → :x: Cancelled",
    ]
    noted = [call for call in fake.calls if call.method == "chat.postMessage" and call.params.get("thread_ts") == mine]
    quote = noted[3].params["blocks"][0]["elements"][-1]
    assert quote == {"type": "rich_text_quote", "elements": [{"type": "text", "text": "Note: scope cut after review"}]}


async def test_a_hand_about_another_head_pages_both_owners_once_and_leaves_a_pointer(
    server: Server, fake: FakeSlack
) -> None:
    mine, theirs = head(fake, "alice"), head(fake, "bob")
    answer = await server.call("alice", "update_work", ts=mine, status="needs_person", note="Same file?", about=theirs)
    assert answer["status"] == "needs_person"
    hand = next(call for call in fake.calls if call.params.get("thread_ts") == mine)
    assert [
        leaf["user_id"] for leaf in hand.params["blocks"][0]["elements"][0]["elements"] if leaf["type"] == "user"
    ] == [
        "UALICE1",
        "UBOB1",
    ]
    assert users(fake) == []
    for ts in (mine, theirs):
        reply = (await thread(server, ts))[-1]
        assert (reply["work_ts"], reply["about_ts"]) == (mine, theirs)
        assert reply["kind"] == ("hand" if ts == mine else "pointer")
    before = len(writes(fake))
    # One hand per label about a head, from whichever of the label's heads it is raised.
    for ts in (mine, head(fake, "alice", title="other work")):
        error = await server.error("alice", "update_work", ts=ts, status="needs_person", note="Again?", about=theirs)
        assert error.startswith("already_raised")
    assert len(writes(fake)) == before


async def test_people_since_reads_the_callers_own_thread_from_its_last_post_or_its_head(
    server: Server, fake: FakeSlack
) -> None:
    mine, theirs = head(fake, "alice"), head(fake, "bob")
    asked = str(fake.add("why this way?", user="UBOB1", thread_ts=mine)["ts"])
    fake.add("a question for bob", user="UBOB1", thread_ts=theirs)
    changed = await server.call("alice", "update_work", ts=mine, pr=201)
    since = changed["people_since"]
    assert (since["checked"], since["after_ts"], since["count"]) == (True, mine, 1)
    assert [reply["ts"] for reply in since["replies"]] == [asked]
    # The pointer's thread is the other label's: what people wrote there is not this caller's to answer.
    raised = await server.call("alice", "update_work", ts=mine, status="needs_person", note="Same file?", about=theirs)
    assert raised["people_since"] == {"checked": True, "after_ts": changed["reply_ts"], "count": 0, "replies": []}


async def test_a_pointer_never_moves_the_window_in_the_thread_it_was_left_in(server: Server, fake: FakeSlack) -> None:
    mine, theirs = head(fake, "alice"), head(fake, "bob")
    stop = str(fake.add("Please stop", user="UBOB1", thread_ts=theirs)["ts"])
    await server.call("alice", "update_work", ts=mine, status="needs_person", note="Same file?", about=theirs)
    notice = await server.call("alice", "post_update", ts=theirs, text="waiting on the answer", kind="notice")
    since = notice["people_since"]
    assert (since["after_ts"], [reply["ts"] for reply in since["replies"]]) == (theirs, [stop])


async def test_every_post_or_update_of_the_caller_starts_the_next_window(server: Server, fake: FakeSlack) -> None:
    mine = (await server.call("alice", "declare_work", title="alice work", goal="a goal", reason="why"))["ts"]
    changed = await server.call("alice", "update_work", ts=mine, goal="a new goal")
    asked = str(fake.add("why the new goal?", user="UBOB1", thread_ts=mine)["ts"])
    note = (await server.call("alice", "post_update", ts=mine, text="because of the review"))["people_since"]
    assert (note["after_ts"], [reply["ts"] for reply in note["replies"]]) == (changed["reply_ts"], [asked])
    updated = await server.call("alice", "update_work", ts=mine, pr=201)
    again = str(fake.add("is it ready?", user="UBOB1", thread_ts=mine)["ts"])
    since = (await server.call("alice", "update_work", ts=mine, status="working"))["people_since"]
    assert (since["after_ts"], [reply["ts"] for reply in since["replies"]]) == (updated["reply_ts"], [again])


async def test_a_hand_about_a_head_whose_label_has_no_owner_pages_the_callers_owner_and_leaves_a_pointer(
    server: Server, fake: FakeSlack
) -> None:
    mine, theirs = head(fake, "alice"), head(fake, "carol")
    await server.call("alice", "update_work", ts=mine, status="needs_person", note=HOSTILE, about=theirs)
    hand = next(call for call in fake.calls if call.params.get("thread_ts") == mine)
    assert [
        leaf["user_id"] for leaf in hand.params["blocks"][0]["elements"][0]["elements"] if leaf["type"] == "user"
    ] == ["UALICE1"]
    assert HOSTILE in texts(hand)
    assert hand.params["blocks"][0]["elements"][1] == {
        "type": "rich_text_quote",
        "elements": [{"type": "text", "text": HOSTILE}],
    }
    assert users(fake) == []
    target, *_, pointer = await thread(server, theirs)
    leaves = [leaf for section in hand.params["blocks"][0]["elements"] for leaf in section["elements"]]
    assert target["permalink"] in [leaf["url"] for leaf in leaves if leaf["type"] == "link"]
    assert (pointer["kind"], pointer["work_ts"], pointer["about_ts"]) == ("pointer", mine, theirs)


async def test_a_waiting_head_raises_a_new_hand_about_another_head(server: Server, fake: FakeSlack) -> None:
    mine, theirs = head(fake, "alice", "needs_person"), head(fake, "bob")
    answer = await server.call("alice", "update_work", ts=mine, status="needs_person", note="Also yours?", about=theirs)
    assert answer["status"] == "needs_person"
    assert writes(fake) == ["chat.postMessage", "chat.postMessage"]
    error = await server.error("alice", "update_work", ts=mine, status="needs_person", note="Again?", about=theirs)
    assert error.startswith("already_raised")
    assert len(writes(fake)) == 2


async def test_work_without_a_pr_ends_done_and_shows_it(server: Server, fake: FakeSlack) -> None:
    ts = head(fake, "alice")
    answer = await server.call("alice", "update_work", ts=ts, status="done", note="Report delivered")
    assert answer["status"] == "done"
    edit = next(call for call in fake.calls if call.method == "chat.update")
    assert "Status: :checkered_flag: · Done" in edit.params["text"].splitlines()
    head_read, record = await thread(server, ts)
    assert (head_read["work"]["status"], head_read["work"]["pr"]) == ("done", None)
    assert record["kind"] == "change"
    assert record["text"].splitlines() == [
        "Status: :arrow_forward: → :checkered_flag: Done",
        "Note:",
        "Report delivered",
    ]


@pytest.mark.parametrize("closed", ["cancelled", "done"])
async def test_a_closed_head_other_than_merged_reopens_with_a_note_and_a_new_goal(
    server: Server, fake: FakeSlack, closed: str
) -> None:
    ts = head(fake, "alice", closed)
    answer = await server.call("alice", "update_work", ts=ts, status="working", goal="Narrower", note="Back on it")
    assert answer["status"] == "working"
    head_read, record = await thread(server, ts)
    assert (head_read["work"]["status"], head_read["work"]["goal"]) == ("working", "Narrower")
    assert record["kind"] == "change" and record["text"].splitlines()[-1] == "Back on it"


async def test_a_head_past_the_listing_window_still_updates(server: Server, fake: FakeSlack) -> None:
    old = ours(fake, work("alice"), "[alice] alice work", ts=f"{EPOCH - 40 * 86_400}.000000")
    new = head(fake, "alice")
    answer = await server.call("alice", "update_work", ts=old, status="cancelled", note=f"Declared again as {new}")
    assert answer["status"] == "cancelled"
    assert all("oldest" not in call.params for call in fake.calls if call.method == "conversations.replies")


async def test_a_hand_without_about_pages_only_the_callers_owner_and_not_twice(server: Server, fake: FakeSlack) -> None:
    ts = head(fake, "alice")
    await server.call("alice", "update_work", ts=ts, status="needs_person", note="Which API?")
    assert users(fake) == ["UALICE1"]
    error = await server.error("alice", "update_work", ts=ts, status="needs_person", note="Again?")
    assert error.startswith("already_raised")


async def test_a_hand_slack_did_not_confirm_can_be_raised_again_once(server: Server, fake: FakeSlack) -> None:
    ts = head(fake, "alice")
    fake.fail_next("chat.postMessage", status=503)
    error = await server.error("alice", "update_work", ts=ts, status="needs_person", note="Which API?")
    assert error.endswith("check its thread before raising it again.")
    await server.call("alice", "update_work", ts=ts, status="needs_person", note="Which API?")
    assert users(fake) == ["UALICE1"]
    assert (await server.error("alice", "update_work", ts=ts, status="needs_person", note="?")).startswith(
        "already_raised"
    )


async def test_two_heads_of_one_owner_are_mentioned_once(server: Server, fake: FakeSlack, config: Any) -> None:
    (config.owners_dir / "carol.json").write_text('{"name": "Robert Example", "user_id": "UBOB1"}')
    fake.owners["carol"] = "UBOB1"
    mine, theirs = head(fake, "carol"), head(fake, "bob")
    await server.call("carol", "update_work", ts=mine, status="needs_person", note="Ours?", about=theirs)
    hand = next(call for call in fake.calls if call.params.get("thread_ts") == mine)
    assert [
        leaf["user_id"] for leaf in hand.params["blocks"][0]["elements"][0]["elements"] if leaf["type"] == "user"
    ] == ["UBOB1"]


@pytest.mark.parametrize(
    ("caller", "target", "arguments", "error"),
    [
        ("alice", "reply", {"status": "merged"}, "not_a_head"),
        ("alice", "work-reply", {"status": "merged"}, "not_a_head"),
        ("alice", "legacy", {"status": "merged"}, "not_a_head"),
        ("alice", "person", {"status": "merged"}, "not_a_head"),
        ("alice", "other-app", {"status": "merged"}, "not_a_head"),
        ("alice", "missing", {"status": "merged"}, "not_a_head"),
        ("bob", "mine", {"status": "merged"}, "not_your_work"),
        ("alice", "mine", {}, "nothing_to_change"),
        (
            "alice",
            "mine",
            {"note": "only a note"},
            "nothing_to_change: pass a status, a pr or a goal; use post_update for a note.",
        ),
        ("alice", "mine", {"status": "needs_person"}, "note_required"),
        ("alice", "mine", {"status": "working"}, "nothing_to_change: the head already says that"),
        ("alice", "mine", {"status": "working", "note": "n"}, "nothing_to_change: the head already says that"),
        ("alice", "mine", {"goal": "a goal"}, "nothing_to_change: the head already says that"),
        ("alice", "my-merged", {"status": "needs_person"}, "closed: a merged head is final"),
        ("alice", "my-merged", {"status": "working", "about": "theirs"}, "closed: a merged head is final"),
        ("alice", "mine", {"status": "working", "about": "theirs"}, "about_needs_a_hand"),
        ("alice", "mine", {"status": "needs_person", "note": "q", "about": "mine"}, "about_not_open"),
        ("alice", "mine", {"status": "needs_person", "note": "q", "about": "merged"}, "about_not_open"),
        ("alice", "mine", {"status": "needs_person", "note": "q", "about": "person"}, "about_not_open"),
        ("carol", "carols", {"status": "needs_person", "note": "q"}, "no_owner"),
        ("carol", "carols", {"status": "needs_person", "note": "q", "about": "mine"}, "no_owner"),
        ("alice", "my-merged", {"status": "working"}, "closed: a merged head is final"),
        ("alice", "my-merged", {"goal": "Later"}, "closed: a merged head is final"),
        ("alice", "my-merged", {"status": "needs_person", "note": "q"}, "closed: a merged head is final"),
        ("alice", "my-cancelled", {"status": "needs_person", "note": "q"}, "closed: a cancelled head"),
        ("alice", "my-cancelled", {"pr": 7}, "closed: a cancelled head"),
        ("alice", "my-cancelled", {"goal": "Later"}, "closed: a cancelled head"),
        ("alice", "my-cancelled", {"status": "working", "pr": 7}, "closed: a cancelled head"),
        ("alice", "my-cancelled", {"status": "merged"}, "closed: a cancelled head"),
        ("bob", "my-cancelled", {"status": "working"}, "not_your_work"),
        ("alice", "my-pr", {"status": "done"}, "done_with_pr"),
        ("alice", "mine", {"status": "done", "pr": 7}, "done_with_pr"),
        ("alice", "my-done", {"goal": "Later"}, "closed: a done head"),
        ("alice", "my-done", {"status": "working", "pr": 7}, "closed: a done head"),
        ("alice", "my-done", {"status": "needs_person", "note": "q"}, "closed: a done head"),
    ],
)
async def test_refused_updates_write_nothing(
    server: Server, fake: FakeSlack, caller: str, target: str, arguments: dict[str, Any], error: str
) -> None:
    mine = head(fake, "alice")
    targets = {
        "mine": mine,
        "theirs": head(fake, "bob"),
        "carols": head(fake, "carol"),
        "merged": head(fake, "bob", "merged"),
        "my-merged": head(fake, "alice", "merged"),
        "my-cancelled": head(fake, "alice", "cancelled"),
        "my-done": head(fake, "alice", "done"),
        "my-pr": head(fake, "alice", "pr_open", pr=7),
        "reply": ours(fake, update("alice", "change", mine), thread_ts=mine),
        "work-reply": ours(fake, work("alice"), thread_ts=mine),
        "legacy": str(fake.add("[alice] old", user=BOT_USER, bot_id=BOT_ID)["ts"]),
        "person": str(fake.add("a person", user="UBOB1")["ts"]),
        "other-app": str(fake.add("[alice] x", user=None, bot_id="BOTHER", metadata=work("alice"))["ts"]),
        "missing": "1796745000.000001",
    }
    if "about" in arguments:
        arguments = {**arguments, "about": targets[arguments["about"]]}
    assert (await server.error(caller, "update_work", ts=targets[target], **arguments)).startswith(error)
    assert writes(fake) == []


@pytest.mark.parametrize(
    ("failing", "message"),
    [
        ("chat.update", "Slack rate limit. Retry after 60 seconds."),
        (
            "chat.postMessage",
            "The head now needs a person, but Slack did not confirm the hand: "
            "check its thread before raising it again.",
        ),
        (
            "pointer",
            "The hand was raised, but Slack did not confirm the pointer in the other thread. Do not raise it again.",
        ),
    ],
)
async def test_a_failure_part_way_says_what_was_written(
    server: Server, fake: FakeSlack, failing: str, message: str
) -> None:
    mine, theirs = head(fake, "alice"), head(fake, "bob")
    if failing == "pointer":
        post = fake._handlers["chat.postMessage"]

        def refuse_the_pointer(params: dict[str, Any]) -> dict[str, Any]:
            return {"ok": False, "error": "fatal_error"} if params.get("thread_ts") == theirs else post(params)

        fake._handlers["chat.postMessage"] = refuse_the_pointer
    else:
        fake.fail_next(failing, status=429)
    arguments = {"ts": mine, "status": "needs_person", "note": "q", "about": theirs}
    assert (await server.error("alice", "update_work", **arguments)).endswith(message)
    if failing == "pointer":
        assert (await server.error("alice", "update_work", **arguments)).startswith("already_raised")
    else:
        # Nothing was posted, so the same call raises the hand now, once.
        assert (await server.call("alice", "update_work", **arguments))["status"] == "needs_person"
        assert [kind for kind in (r.get("kind") for r in await thread(server, mine)) if kind] == ["hand"]


async def test_a_slack_failure_reading_about_is_reported_as_one(
    server: Server, fake: FakeSlack, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine, theirs = head(fake, "alice"), head(fake, "bob")
    replies = fake._handlers["conversations.replies"]

    def limited(params: dict[str, Any]) -> dict[str, Any]:
        return {"ok": False, "error": "ratelimited"} if params["ts"] == theirs else replies(params)

    monkeypatch.setitem(fake._handlers, "conversations.replies", limited)
    error = await server.error("alice", "update_work", ts=mine, status="needs_person", note="q", about=theirs)
    assert error == "Slack rejected the request (ratelimited)."
    assert writes(fake) == []


async def test_hostile_text_stays_literal(server: Server, fake: FakeSlack) -> None:
    ts = head(fake, "alice")
    arguments = {**REACH, "ts": ts, "goal": HOSTILE[:140], "note": HOSTILE, "status": "needs_person"}
    await server.rpc(server.keys["alice"], "tools/call", {"name": "update_work", "arguments": arguments}, **HEADERS)
    assert HOSTILE in texts(last_post(fake))
    assert users(fake) == ["UALICE1"]
