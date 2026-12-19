"""Text helpers more than one app needs: characters as people count them, and how deep free-form JSON may nest.

Version-number rules (how many digits each part may have) stay in each app: they are part of that
app's spec, and they differ between apps.
"""

from __future__ import annotations

import regex


def graphemes(text: str) -> int:
    """Characters as people count them: an emoji, even 👨‍👩‍👧, is one.

    ★ Not len(): len() counts code points, and a family emoji is five. The Flutter apps count with
      Dart's characters package; both follow Unicode grapheme clusters, so limits agree.
    """
    return len(regex.findall(r"\X", text))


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
