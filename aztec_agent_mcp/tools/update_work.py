from collections.abc import Mapping
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError

from aztec_agent_mcp import links
from aztec_agent_mcp.compose import Emoji, Inline, Line, Link, Mention, Quote, Text, byline, line, render
from aztec_agent_mcp.context import ToolContext, caller
from aztec_agent_mcp.fields import Goal, Note, Number, Ts
from aztec_agent_mcp.heads import STATUS, Head, load_head, render_head
from aztec_agent_mcp.limits import LIMITS
from aztec_agent_mcp.metadata import Kind, Status, Update, Work
from aztec_agent_mcp.owners import Owner
from aztec_agent_mcp.since import people_since
from aztec_agent_mcp.slack import SlackError
from aztec_agent_mcp.trust import provenance


def shown(value: str) -> tuple[Inline, ...]:
    emoji, name = STATUS[value]
    return Emoji(emoji), Text(f" {name}")


def register(mcp: MCPServer[Any], ctx: ToolContext) -> None:
    async def raised(thread_ts: str, matches: Mapping[str, str]) -> bool:
        """Whether a reply in `thread_ts` that this app wrote has a payload holding all of `matches`."""

        def match(message: Mapping[str, Any]) -> bool:
            payload = provenance(message, ctx.identity).payload
            dumped = payload.model_dump() if isinstance(payload, Update) else {}
            return all(dumped.get(key) == value for key, value in matches.items())

        scan = await ctx.slack.scan("conversations.replies", LIMITS["scan_pages_max"], match, ts=thread_ts)
        if any(match(message) for message in scan.messages):
            return True
        if not scan.complete:
            raise ToolError("scan_incomplete: the thread is too long to rule out an earlier hand; nothing changed.")
        return False

    async def other_head(about: str, label: str) -> Head:
        try:
            other = await load_head(ctx, about)
        except SlackError:
            raise
        except ToolError:
            other = None
        if other is None or not other.open or other.work.label == label:
            raise ToolError("about_not_open: about must be the ts of another label's open head; nothing changed.")
        return other

    @mcp.tool()
    async def update_work(
        context: Context[Any, Any],
        ts: Ts,
        status: Status | None = None,
        pr: Number | None = None,
        goal: Goal | None = None,
        note: Note | None = None,
        about: Ts | None = None,
    ) -> dict[str, Any]:
        """Change your own head (ts) and record the change in its thread: a status, a pull request number of the
        linked repository (alone it sets pr_open), or a new goal. status needs_person raises a hand: it needs a note
        (the question) and mentions your owner; with about (another label's open head) it also mentions that
        head's owner, if its label has one, and leaves a pointer in its thread, once per head. A merged head is
        final; a cancelled one only reopens, with status working (a note and a new goal may come with it).

        Also returns `people_since`: people's replies in your head's thread after your previous post or update there
        (any kind but a pointer), or after the head, as read_messages shows them; `count` of them, the newest five in
        `replies`, the rest readable from `after_ts`. Read them before you go on. `checked: false` means they could
        not be read, never that nobody wrote: read the thread yourself."""
        label = caller(context)
        hand = status == "needs_person"
        if status is None and pr is None and goal is None:
            raise ToolError("nothing_to_change: pass a status, a pr or a goal; use post_update for a note.")
        async with ctx.locks[label]:
            head = await load_head(ctx, ts)
            if head.work.label != label:
                raise ToolError("not_your_work: only the label that declared this head may change it.")
            if not head.open and not (head.work.status == "cancelled" and status == "working" and pr is None):
                raise ToolError(CLOSED[head.work.status])
            if hand and note is None:
                raise ToolError("note_required: a raised hand needs the question in note.")
            if about is not None and not hand:
                raise ToolError("about_needs_a_hand: about is only for status needs_person.")
            new_status = status or ("pr_open" if pr is not None else head.work.status)
            work = head.work.model_copy(
                update={"status": new_status, "pr": pr or head.work.pr, "goal": goal or head.work.goal}
            )
            updated = work != head.work
            if not updated and not hand:
                raise ToolError("nothing_to_change: the head already says that; use post_update for a note.")
            mentioned: list[Owner] = []
            other = None
            if hand:
                mentioned.append(ctx.owner(label) or no_owner(label))
                if about is not None:
                    other = await other_head(about, label)
                    # Only the caller needs an owner: another label's head without one is still asked about.
                    other_owner = ctx.owner(other.work.label)
                    if other_owner is not None and all(owner.user_id != other_owner.user_id for owner in mentioned):
                        mentioned.append(other_owner)
                    pointer = await raised(about, {"kind": "pointer", "label": label})
                    if pointer or await raised(ts, {"kind": "hand", "label": label, "about_ts": about}):
                        raise ToolError("already_raised: this label has raised a hand about that head before.")
                elif head.work.status == "needs_person" and await raised(ts, {"kind": "hand", "label": label}):
                    raise ToolError("already_raised: this head already needs a person; nothing changed.")
            if updated:
                blocks, text = render(render_head(work, ctx.config.repo))
                await ctx.slack.update(ts, text=text, blocks=blocks, metadata=work.metadata())
            body = [*header(label, hand, mentioned, other), *changes(head.work, work)]
            if note is not None:
                body += [line(Text("Question:" if hand else "Note:", bold=True)), Quote(note)]
            kind: Kind = "hand" if hand else "change"
            record = Update(label=label, kind=kind, work_ts=ts, about_ts=about)
            failed = ""
            if updated:
                failed = (
                    "The head now needs a person, but Slack did not confirm the hand: "
                    "check its thread before raising it again."
                    if hand
                    else "The head was updated, but Slack did not confirm the record of the change."
                )
            reply_ts = await reply(ts, body, record, failed)
            if other is not None:
                pointer_body: list[Line | Quote] = [
                    line(*byline(label, "pointer"), " raised a hand about this work:"),
                    line(Link(links.Url(ctx.permalink(reply_ts, ts)), "the question")),
                ]
                record = Update(label=label, kind="pointer", work_ts=ts, about_ts=other.ts)
                failed = (
                    "The hand was raised, but Slack did not confirm the pointer in the other thread. "
                    "Do not raise it again."
                )
                await reply(other.ts, pointer_body, record, failed)
            return {
                "ts": ts,
                "permalink": ctx.permalink(ts),
                "status": work.status,
                "reply_ts": reply_ts,
                "people_since": await people_since(ctx, label, ts, reply_ts),
            }

    async def reply(thread_ts: str, body: list[Line | Quote], record: Update, failed: str) -> str:
        blocks, text = render(body)
        try:
            posted = await ctx.slack.post(text=text, blocks=blocks, metadata=record.metadata(), thread_ts=thread_ts)
        except SlackError as error:
            raise ToolError(f"{error} {failed}".strip()) from None
        return str(posted["ts"])

    def header(label: str, hand: bool, mentioned: list[Owner], other: Head | None) -> list[Line | Quote]:
        if not hand:
            return [line(*byline(label, "change"), " changed this work:")]
        parts: list[Inline | str] = [*byline(label, "hand"), " Needs a person: "]
        for n, owner in enumerate(mentioned):
            parts += [*([" and "] if n else []), Mention(owner)]
        if other is not None:
            title = f"[{other.work.label}] {other.work.title}"
            parts += [", about ", Link(links.Url(ctx.permalink(other.ts)), title)]
        return [line(*parts)]

    def changes(old: Work, new: Work) -> list[Line | Quote]:
        body: list[Line | Quote] = []
        if new.status != old.status:
            body.append(line("Status: ", *shown(old.status), " → ", *shown(new.status)))
        if new.pr != old.pr and new.pr is not None:
            body.append(line("PR: ", Link(links.pull(ctx.config.repo, new.pr), f"#{new.pr}")))
        if new.goal != old.goal:
            body += [line(f"Goal was: {old.goal}"), line(f"Goal now: {new.goal}")]
        return body


CLOSED = {
    "merged": "closed: a merged head is final; declare new work for what follows. Nothing changed.",
    "cancelled": "closed: a cancelled head only reopens, with status working. Nothing changed.",
}


def no_owner(label: str) -> Owner:
    raise ToolError(f"no_owner: {label} has no owner on record, so nobody can be asked; nothing changed.")
