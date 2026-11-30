"""Overview numbering (D-041): each notebook's overviews numbered in the order NotebookLM made them.

Numbers are given once and stored (ledger table overview_numbers); this module only decides the
order of overviews seen for the first time. NotebookLM's creation time has whole seconds, so
overviews made in one batch can share a second (a tie group). Inside a tie group the order comes
from a part number in each overview's generation prompt, but only when every member has one;
otherwise from NotebookLM's own listing order, and the group is marked as guessed.

The prompt text itself is never stored or logged: parse_part keeps only the number.
"""

from __future__ import annotations

import re

# Kept simple on purpose (Chat ruling B): "Part 3", "Episode 3", then "Chapter 3" only if neither
# appears (a prompt for "Episode 2 (Chapters 8 to 13)" is episode 2, not chapter 8).
_PART = re.compile(r"\b(?:part|episode)\s*#?\s*(\d{1,3})\b", re.IGNORECASE)
_CHAPTER = re.compile(r"\bchapter\s*#?\s*(\d{1,3})\b", re.IGNORECASE)


def parse_part(prompt: str | None) -> int | None:
    """The part, episode or chapter number named in a generation prompt, or None."""
    if not prompt:
        return None
    m = _PART.search(prompt) or _CHAPTER.search(prompt)
    return int(m.group(1)) if m else None


def width(number: int) -> str:
    """Two digits, three from 100 (D-041, condition C)."""
    return f"{number:02d}" if number < 100 else str(number)


def newest_first(ovs) -> bool:
    """Whether NotebookLM listed this notebook newest first, judged from overviews whose creation
    times differ. Used so a tie group read "in listing order" follows the same direction."""
    seq = sorted((o for o in ovs if o.created_at), key=lambda o: o.list_index)
    down = up = 0
    for a, b in zip(seq, seq[1:], strict=False):
        if a.created_at > b.created_at:
            down += 1
        elif a.created_at < b.created_at:
            up += 1
    return down > up


def order_new(ovs, listed_newest_first: bool = False) -> list[tuple[object, bool]]:
    """Order overviews seen for the first time, oldest first. Returns (overview, guessed) pairs:
    guessed is True for every member of a tie group whose order came from the listing."""
    dated = [o for o in ovs if o.created_at]
    undated = sorted((o for o in ovs if not o.created_at), key=lambda o: o.list_index)
    groups: dict[str, list] = {}
    for o in dated:
        groups.setdefault(o.created_at, []).append(o)
    out: list[tuple[object, bool]] = []
    for created in sorted(groups):
        group = groups[created]
        if len(group) == 1:
            out.append((group[0], False))
            continue
        parts = [o.part for o in group]
        if all(p is not None for p in parts) and len(set(parts)) == len(parts):
            out.extend((o, False) for o in sorted(group, key=lambda o: o.part))
        else:
            ordered = sorted(group, key=lambda o: o.list_index, reverse=listed_newest_first)
            out.extend((o, True) for o in ordered)
    # No creation time at all (not seen in practice): after the rest, in listing order, as guessed.
    out.extend((o, True) for o in undated)
    return out
