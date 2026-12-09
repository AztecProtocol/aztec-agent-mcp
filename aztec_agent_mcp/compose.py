"""Builds every post as one Block Kit `rich_text` block, plus the plain fallback Slack shows in notifications.

Caller strings enter only as `Text` or `Quote`, which render as literal text. Mentions, emoji and links are separate
element types that only take an `Owner`, a fixed emoji name or a `links.Url`, so no string a caller writes can become
one. Text is entity-escaped as well, so `<...>` sequences stay inert wherever Slack might parse them.
"""

from dataclasses import dataclass
from typing import Any, Literal, assert_never

from aztec_agent_mcp.links import Url
from aztec_agent_mcp.owners import Owner

EmojiName = Literal["arrow_forward", "twisted_rightwards_arrows", "raised_hand", "white_check_mark", "x"]


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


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


def _element(part: Inline) -> dict[str, Any]:
    match part:
        case Text(text, bold):
            return {"type": "text", "text": escape(text), **({"style": {"bold": True}} if bold else {})}
        case Emoji(name):
            return {"type": "emoji", "name": name}
        case Mention(owner):
            return {"type": "user", "user_id": owner.user_id}
        case Link(url, text):
            return {"type": "link", "url": url.value, "text": escape(text)}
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
    """The `blocks` and the fallback `text` for one post."""
    elements: list[dict[str, Any]] = []
    fallback: list[str] = []
    section: list[dict[str, Any]] = []
    for item in body:
        if isinstance(item, Line):
            if section:
                section.append({"type": "text", "text": "\n"})
            section.extend(_element(part) for part in item.parts)
            fallback.append("".join(_fallback(part) for part in item.parts))
            continue
        if section:
            elements.append({"type": "rich_text_section", "elements": section})
            section = []
        elements.append({"type": "rich_text_quote", "elements": [{"type": "text", "text": escape(item.text)}]})
        # The fallback keeps the words as written, so a read returns them exactly; people see the quoted block.
        fallback.append(escape(item.text))
    if section:
        elements.append({"type": "rich_text_section", "elements": section})
    return [{"type": "rich_text", "elements": elements}], "\n".join(fallback)
