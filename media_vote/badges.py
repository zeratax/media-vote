"""Leaving-soon badges for jellyfin-web, pure (no I/O).

jellyfin-web (and the apps that wrap it: Jellyfin for Android and iOS, webOS, Jellyfin Media
Player) loads the server's Branding custom CSS for every user. Two things in its markup name the
item, which is all CSS needs:

- every poster card is `<div class="card" data-id="<item id>">` (cardBuilder), and
- the poster on an item's page is a `.cardImageContainer` inside `.detailImageContainer` whose
  lazy image URL (`data-src`, then `style="background-image: url(…/Items/<id>/Images/Primary…)"`)
  contains the id; the page's favourite button carries `data-id` too.

So media-vote keeps one block of rules, between two marker comments, in that CSS: a label on
the posters of the titles in Leaving soon and a notice at the top of their page's details column
(`.detailSection`, above the track selection; the title box beside the buttons is too narrow on
phones). The rest of
the CSS is the owner's and is never changed. Native apps (Android TV, Swiftfin, Moonfin, …) don't
load this CSS; they see the collection.

Item ids are Jellyfin's 32-hex ids; anything else is dropped. Texts come from the configuration and
are escaped as CSS strings."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

BEGIN = "/* media-vote:leaving-soon:begin (managed by media-vote; changes inside are overwritten) */"
END = "/* media-vote:leaving-soon:end */"
ITEM_ID = re.compile(r"^[0-9a-f]{32}$")

LABEL_STYLE = (
    "position: absolute; top: 0.5em; left: 0.5em; z-index: 3; max-width: calc(100% - 1em);"
    " padding: 0.2em 0.55em; border-radius: 0.3em; background: #c62828; color: #fff;"
    " font-size: 0.8em; font-weight: 600; line-height: 1.3; white-space: normal; overflow-wrap: anywhere;"
    " box-shadow: 0 1px 3px rgba(0, 0, 0, 0.5); pointer-events: none;"
)
DETAIL_STYLE = (
    "display: block; width: fit-content; max-width: 100%; box-sizing: border-box; margin: 0 0 0.8em;"
    " padding: 0.45em 0.8em;"
    " border-radius: 0.3em; background: #c62828; color: #fff; font-size: 0.95rem;"
    " font-weight: 600; line-height: 1.4; white-space: normal;"
)


class BlockError(ValueError):
    """The custom CSS holds a damaged media-vote block (a marker without its partner, or twice)."""


@dataclass(frozen=True)
class Leaving:
    item_ids: tuple[str, ...]
    deletes_on: date | None  # None: no date to show (the deletion is held past its date)


@dataclass(frozen=True)
class Texts:
    label: str = "Leaving {date}"
    label_undated: str = "Leaving soon"
    detail: str = "Leaving on {date}. Play it or mark it as a favourite to keep it, or vote on {site}."
    detail_undated: str = "Leaving soon. Play it or mark it as a favourite to keep it, or vote on {site}."
    date_format: str = "%b %d"


def css_string(text: str) -> str:
    """A double-quoted CSS string: backslash, quote, control characters, `<` and `/` escaped (no
    text can close the style element or spell a comment, i.e. one of the block's markers)."""
    out = []
    for ch in text:
        if ch in '\\"</' or ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\{ord(ch):x} ")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _fmt(template: str, day: date | None, fmt: str, site: str) -> str:
    return template.replace("{date}", day.strftime(fmt) if day else "").replace("{site}", site)


def build_block(titles: list[Leaving], texts: Texts, site: str) -> str:
    """The whole block, markers included, or "" when there is nothing to mark. Deterministic:
    the same titles give the same text, so an unchanged block is never written again."""
    groups: dict[tuple[str, str], set[str]] = {}
    for t in titles:
        ids = {i for i in t.item_ids if ITEM_ID.fullmatch(i)}
        if not ids:
            continue
        if t.deletes_on is None:
            key = (_fmt(texts.label_undated, None, texts.date_format, site),
                   _fmt(texts.detail_undated, None, texts.date_format, site))
        else:
            key = (_fmt(texts.label, t.deletes_on, texts.date_format, site),
                   _fmt(texts.detail, t.deletes_on, texts.date_format, site))
        groups.setdefault(key, set()).update(ids)
    if not groups:
        return ""

    def poster(i: str) -> list[str]:
        return [f'.card[data-id="{i}"] .cardScalable::after',
                f'.detailImageContainer .cardImageContainer[style*="{i}"]::after',
                f'.detailImageContainer .cardImageContainer[data-src*="{i}"]::after']

    lines = [BEGIN]
    every = sorted(i for ids in groups.values() for i in ids)
    lines.append(",\n".join(s for i in every for s in poster(i)) + " { " + LABEL_STYLE + " }")
    for (label, detail), ids in sorted(groups.items()):
        ids_sorted = sorted(ids)
        lines.append(",\n".join(s for i in ids_sorted for s in poster(i)) + f" {{ content: {css_string(label)}; }}")
        # :has() rules stand alone: a browser without :has() drops only these, not the labels.
        for i in ids_sorted:
            lines.append(f'.itemDetailPage:has(.btnUserRating[data-id="{i}"]) .detailSection::before '
                         f"{{ content: {css_string(detail)}; {DETAIL_STYLE} }}")
    lines.append(END)
    return "\n".join(lines)


def splice(css: str | None, block: str) -> str:
    """`css` with media-vote's block replaced by `block` (appended on a line of its own, or removed
    with its line break when `block` is ""). Everything outside the markers stays byte for byte,
    apart from the line break put before an appended block. A damaged block raises BlockError
    instead of guessing where it ends."""
    css = css or ""
    nb, ne = css.count(BEGIN), css.count(END)
    if nb == 0 and ne == 0:
        if not block:
            return css
        return css + ("\n" if css and not css.endswith("\n") else "") + block + "\n"
    if nb != 1 or ne != 1 or css.index(BEGIN) > css.index(END):
        raise BlockError(f"custom CSS has {nb} begin and {ne} end markers of media-vote's block")
    start, end = css.index(BEGIN), css.index(END) + len(END)
    head, tail = css[:start], css[end:]
    if block:
        return head + block + tail
    return head + (tail.removeprefix("\n"))
