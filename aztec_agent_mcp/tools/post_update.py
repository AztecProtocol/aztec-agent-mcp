from typing import Annotated, Any, assert_never

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field

from aztec_agent_mcp import links
from aztec_agent_mcp.compose import Inline, Link, Text, line, render, said
from aztec_agent_mcp.context import ToolContext, caller
from aztec_agent_mcp.fields import Number, Sha, Ts, UpdateText
from aztec_agent_mcp.heads import load_head
from aztec_agent_mcp.limits import LIMITS
from aztec_agent_mcp.metadata import CallerKind, Update
from aztec_agent_mcp.rules import writes
from aztec_agent_mcp.since import people_since
from aztec_agent_mcp.slack import SlackError


class _Ref(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class PullRef(_Ref):
    pr: Number


class IssueRef(_Ref):
    issue: Number


class RunRef(_Ref):
    run: Number


class CommitRef(_Ref):
    commit: Sha


class PostRef(_Ref):
    post: Ts


Ref = PullRef | IssueRef | RunRef | CommitRef | PostRef
Refs = Annotated[list[Ref], Field(max_length=LIMITS["refs_max"])]


def register(mcp: MCPServer[Any], ctx: ToolContext) -> None:
    async def post_link(ts: str) -> Link:
        """A link to a post of this channel, refused when Slack does not find it there."""
        try:
            messages = (await ctx.slack.replies(ts, limit=1)).get("messages") or []
        except SlackError as error:
            if error.error not in ("thread_not_found", "message_not_found"):
                raise
            messages = []
        if not messages:
            raise ToolError(f"not_a_post: refs names {ts}, which is not a post in this channel; nothing posted.")
        # Slack answers a reply's ts with the reply itself or with its whole thread, parent first.
        first = messages[0]
        thread_ts = first.get("thread_ts") if first.get("ts") == ts else first.get("ts")
        return Link(links.permalink(ctx.identity.workspace, ctx.config.channel, ts, thread_ts), f"post {ts}")

    async def link(ref: Ref) -> Link:
        repo = ctx.config.repo
        match ref:
            case PullRef(pr=number):
                return Link(links.pull(repo, number), f"PR #{number}")
            case IssueRef(issue=number):
                return Link(links.issue(repo, number), f"issue #{number}")
            case RunRef(run=run_id):
                return Link(links.run(repo, run_id), f"run {run_id}")
            case CommitRef(commit=sha):
                return Link(links.commit(repo, sha), f"commit {sha[:12]}")
            case PostRef(post=ts):
                return await post_link(ts)
            case _:
                assert_never(ref)

    @mcp.tool()
    @writes
    async def post_update(
        context: Context[Any, Any],
        ts: Ts,
        text: UpdateText,
        kind: CallerKind = "note",
        refs: Refs | None = None,
    ) -> dict[str, Any]:
        """Reply in the thread of an open work head: a progress note on your own, a notice on another label's when the
        work overlaps, or an answer on either. A note under another label's head, or a notice under your own, is
        refused. Shown literally: no mentions, formatting or typed links.

        `refs` (at most 3) become links the server builds, each one of {pr: n}, {issue: n}, {run: id},
        {commit: full sha} of the linked repository or {post: ts} of this channel; with refs, text needs at least 20
        characters.

        Returns the reply's ts and permalink, and `people_since`: people's replies in this thread after your previous
        post or update here (any kind but a pointer), or after its head, the one `after_ts` names, as read_messages
        shows them; `count` of them, by when each was posted, so an older reply edited since is not among them, and
        the newest five in `replies`. Read them before you go on; when `count` is above the replies shown, read the
        whole thread, since a read that starts at a timestamp misses a reply edited later. `checked: false` means
        they could not be read, never that nobody wrote: read the thread yourself."""
        label = caller(context)
        if refs and len(text) < LIMITS["text_min_with_refs"]:
            raise ToolError(
                f"text_too_short: with refs, text needs at least {LIMITS['text_min_with_refs']} characters; "
                "a post is never a reference alone."
            )
        head = await load_head(ctx, ts)
        if not head.open:
            raise ToolError(f"not_open: this head is {head.work.status}; post under an open one. Nothing posted.")
        if kind in WRONG_KIND and (head.work.label == label) == (kind == "notice"):
            raise ToolError(WRONG_KIND[kind])
        linked = [await link(ref) for ref in refs or []]
        body = said(label, text)
        if linked:
            parts: list[Inline | str] = [Text("Refs:", bold=True), " "]
            for n, ref_link in enumerate(linked):
                parts += [*([" · "] if n else []), ref_link]
            body.append(line(*parts))
        blocks, fallback = render(body)
        record = Update(label=label, kind=kind, work_ts=ts)
        posted = await ctx.slack.post(text=fallback, blocks=blocks, metadata=record.metadata(), thread_ts=ts)
        reply_ts = str(posted["ts"])
        return {
            "ts": reply_ts,
            "thread_ts": ts,
            "permalink": ctx.permalink(reply_ts, ts),
            "people_since": await people_since(ctx, label, ts, reply_ts),
        }


# Whose head a kind belongs under is decided from the caller's label and the head's metadata label alone.
WRONG_KIND = {
    "note": "wrong_kind: a note goes under your own head; under another label's, post a notice or an answer. "
    "Nothing posted.",
    "notice": "wrong_kind: a notice goes under another label's head; under your own, post a note or an answer. "
    "Nothing posted.",
}
