"""Text helpers more than one app needs: characters as people count them, and how deep free-form JSON may nest.

Version-number rules (how many digits each part may have) stay in each app: they are part of that
app's spec, and they differ between apps.
"""

from __future__ import annotations

import json

import regex


# Two regional indicators make one flag. To pair them up, \X looks back to the start of their run for every
# single one, so a long run costs time that grows with the square of its length (64,000 of them: 15 seconds).
_FLAG = regex.compile("[\U0001F1E6-\U0001F1FF]{2}")

# Combining marks stack on one character without end, so a limit in characters alone doesn't limit the size
# of a text. The longest emoji in use take about 10 code points.
CODE_POINTS_PER_CHARACTER = 20


def graphemes(text: str) -> int:
    """Characters as people count them: an emoji, even 👨‍👩‍👧, is one.

    ★ Not len(): len() counts code points, and a family emoji is five. The Flutter apps count with
      Dart's characters package; both follow Unicode grapheme clusters, so limits agree.
    ★ Each pair of regional indicators is replaced by one ordinary letter first (see _FLAG). The count stays
      the same, and the time grows only with the length of the text.
    """
    return len(regex.findall(r"\X", _FLAG.sub("x", text)))


def longer_than(text: str, limit: int) -> bool:
    """Whether `text` has more than `limit` characters, or more code points than that many characters ever
    need. For text from outside: what passes has a limited size too, and the cheap check comes first."""
    return len(text) > limit * CODE_POINTS_PER_CHARACTER or graphemes(text) > limit


# Free-form JSON from a phone (a feedback snapshot, the log bundle) nests 3–4 levels. Much deeper parses
# fine yet breaks later: Python's json.dumps gives up at a shallower depth than json.loads (a 500 when an
# admin console opens the report), and the browser's JSON.stringify at a few thousand levels.
MAX_JSON_DEPTH = 32


def too_deep(value, limit: int = MAX_JSON_DEPTH) -> bool:
    """Whether dicts and lists in `value` nest more than `limit` levels.

    Depth-first with one iterator per open level, so the memory it uses depends only on the depth (at
    most `limit` iterators), not on how many items there are, and it stops at the first level too deep.
    """
    def children(item):
        return iter(item.values() if isinstance(item, dict) else item)

    if not isinstance(value, (dict, list)):
        return False
    stack = [children(value)]
    while stack:
        for child in stack[-1]:
            if isinstance(child, (dict, list)):
                if len(stack) >= limit:
                    return True
                stack.append(children(child))
                break
        else:
            stack.pop()
    return False


def storable_json(value, max_bytes: int) -> bool:
    """Whether Postgres takes `value` as JSON of at most `max_bytes`: not nested too deep, and no NaN or
    Infinity. Python reads those (and turns a number like 1e400 into one), but they aren't JSON, so the
    insert would fail."""
    # The depth first: json.dumps itself fails on nesting deep enough.
    if too_deep(value):
        return False
    try:
        return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode()) <= max_bytes
    except ValueError:  # NaN and Infinity, and half of a surrogate pair
        return False
