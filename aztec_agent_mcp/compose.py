"""Builds every post as one Block Kit `rich_text` block, plus the plain fallback Slack shows in notifications.

Caller strings enter only as `Text` or `Quote`, which render as literal text. Mentions, emoji and links are separate
element types that only take an `Owner`, a fixed emoji name or a `links.Url`, so no string a caller writes can become
one. The blocks carry text as written, which Slack shows as characters; the fallback, which Slack parses for `<...>`
sequences, carries it entity-escaped.
"""

from dataclasses import dataclass
from typing import Any, Literal, assert_never

from aztec_agent_mcp.links import Url
from aztec_agent_mcp.owners import Owner

# Starts every quoted line of a fallback and no other, so a line a caller typed never reads as one the server built.
QUOTED = "&gt; "
EmojiName = Literal[
    "arrow_forward",
    "twisted_rightwards_arrows",
    "raised_hand",
    "white_check_mark",
    "checkered_flag",
    "x",
    "repeat",
    "hand",
    "point_right",
]
# Starts each reply the server writes for a caller, by kind; a caller's own post has none. An emoji element, so the
# fallback carries the shortcode, which is the form Slack keeps in `text`: it rewrites emoji characters as shortcodes.
ReplyKind = Literal["change", "hand", "pointer"]
MARKERS: dict[str, EmojiName] = {"change": "repeat", "hand": "hand", "pointer": "point_right"}


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def unescape(text: str) -> str:
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


@dataclass(frozen=True)
class Text:
    text: str
    bold: bool = False


@dataclass(frozen=True)
class Emoji:
    name: EmojiName


@dataclass(frozen=True)
class Mention:
    owner: Owner


@dataclass(frozen=True)
class Link:
    url: Url
    text: str


Inline = Text | Emoji | Mention | Link


@dataclass(frozen=True)
class Line:
    parts: tuple[Inline, ...]


@dataclass(frozen=True)
class Quote:
    """A caller's free text, set apart so a line inside it cannot pass for a line the server wrote."""

    text: str


def line(*parts: Inline | str) -> Line:
    return Line(tuple(Text(part) if isinstance(part, str) else part for part in parts))


def byline(label: str, kind: ReplyKind | None = None) -> tuple[Inline, ...]:
    """What starts every post: the label in bold, after its kind's marker when the server wrote the reply. The only
    caller text ever styled is a head's own title, after its label."""
    tag = Text(f"[{label}]", bold=True)
    if kind is None:
        return (tag,)
    if kind not in MARKERS:
        raise ValueError(f"no marker for {kind!r}")
    return Emoji(MARKERS[kind]), Text(" "), tag


def said(label: str, text: str) -> list[Line | Quote]:
    """A caller's text under its label: inline when it is one line, otherwise quoted, so none of its lines can pass
    for a post of its own."""
    if "\n" in text:
        return [line(*byline(label)), Quote(text)]
    return [line(*byline(label), f" {text}")]


def words(label: str, fallback: str) -> str:
    """A post's fallback as plain text, without the quote markers and the leading `[label]` the server added: for a
    body from `said`, the caller's text exactly."""
    text = "\n".join(part.removeprefix(QUOTED) for part in fallback.split("\n"))
    marked = next((f":{m}: " for m in MARKERS.values() if text.startswith(f":{m}: [{label}]")), "") + f"[{label}]"
    if text.startswith(marked) and text[len(marked) : len(marked) + 1] in (" ", "\n"):
        text = text[len(marked) + 1 :]
    return unescape(text)


def _element(part: Inline) -> dict[str, Any]:
    match part:
        case Text(text, bold):
            return {"type": "text", "text": text, **({"style": {"bold": True}} if bold else {})}
        case Emoji(name):
            return {"type": "emoji", "name": name}
        case Mention(owner):
            return {"type": "user", "user_id": owner.user_id}
        case Link(url, text):
            if not text:
                raise ValueError("a link needs text")
            return {"type": "link", "url": url.value, "text": text}
        case _:
            assert_never(part)


def _fallback(part: Inline) -> str:
    match part:
        case Text(text, _):
            return escape(text)
        case Emoji(name):
            return f":{name}:"
        case Mention(owner):
            return "@" + escape(owner.name)
        case Link(_, text):
            return escape(text)
        case _:
            assert_never(part)


def render(body: list[Line | Quote]) -> tuple[list[dict[str, Any]], str]:
    """The `blocks` and the fallback `text` for one post. Slack refuses an empty element, so empty text is
    dropped and an empty line, quote or body is refused."""
    if not body:
        raise ValueError("a post needs a body")
    elements: list[dict[str, Any]] = []
    fallback: list[str] = []
    section: list[dict[str, Any]] = []
    for item in body:
        if isinstance(item, Line):
            parts = [part for part in item.parts if not (isinstance(part, Text) and not part.text)]
            if not parts:
                raise ValueError("a line needs content")
            if section:
                section.append({"type": "text", "text": "\n"})
            section.extend(_element(part) for part in parts)
            fallback.append("".join(_fallback(part) for part in parts))
            if fallback[-1].startswith(QUOTED) or "\n" in fallback[-1]:
                raise ValueError("a line is one line, and must not start like a quoted one")
            continue
        if not item.text:
            raise ValueError("a quote needs text")
        if section:
            # Slack runs a section into the quote after it unless the section ends its own line.
            section.append({"type": "text", "text": "\n"})
            elements.append({"type": "rich_text_section", "elements": section})
            section = []
        elements.append({"type": "rich_text_quote", "elements": [{"type": "text", "text": item.text}]})
        fallback.extend(QUOTED + part for part in escape(item.text).split("\n"))
    if section:
        elements.append({"type": "rich_text_section", "elements": section})
    return [{"type": "rich_text", "elements": elements}], "\n".join(fallback)
