"""The app's text rules: the version-number format and characters the database can't store.

Character counts, how deep free-form JSON may nest (too_deep) and time live in shared.textutil /
shared.timeutil.
"""

from __future__ import annotations

import re

_VERSION = re.compile(r"([0-9]{1,2})\.([0-9]{1,2})\.([0-9]{1,2})")

# Text Postgres can't store: NUL (neither text nor jsonb takes it) and lone surrogates. JSON allows
# "\ud800", which parses but isn't valid UTF-8.
UNSTORABLE = re.compile("[\x00\ud800-\udfff]")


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
