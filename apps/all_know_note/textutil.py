"""The app's text rules: the version-number format, characters the database can't store, and how deep
free-form JSON may nest.

Character counts and time live in shared.textutil / shared.timeutil.
"""

from __future__ import annotations

import re

_VERSION = re.compile(r"([0-9]{1,2})\.([0-9]{1,2})\.([0-9]{1,2})")

# Text Postgres can't store: NUL (neither text nor jsonb takes it) and lone surrogates. JSON allows
# "\ud800", which parses but isn't valid UTF-8.
UNSTORABLE = re.compile("[\x00\ud800-\udfff]")

# Free-form JSON from the phone (a feedback snapshot, the log bundle) nests 3–4 levels. Much deeper
# parses fine yet breaks later: Python's json.dumps gives up at a shallower depth than json.loads (a 500
# when the admin console opens the report), and the browser's JSON.stringify at a few thousand levels.
MAX_JSON_DEPTH = 32


def parse_version(text: object) -> tuple[int, int, int] | None:
    """App version x.y.z → (x, y, z); None when malformed."""
    if not isinstance(text, str):
        return None
    m = _VERSION.fullmatch(text)  # not "^…$": that also accepts a trailing line break
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def contains(value, pattern: re.Pattern) -> bool:
    """Whether any dict key or value, or list item, in `value` has a match for `pattern`.

    Walks with its own stack, not recursion: deeply nested JSON can't exhaust Python's recursion limit.
    """
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            if pattern.search(item):
                return True
        elif isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False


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
