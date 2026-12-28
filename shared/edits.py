"""Saving a form that someone else may have saved meanwhile.

The console sends only the fields that were changed and, as "was", what each of them held when the page was
drawn. A field that holds something else by now was changed by another admin, or in another tab: nothing is
saved, and the answer says which one. The fields that weren't changed aren't sent, so a page that has been open
for a long time can't put their old values back.

"was" is optional: without it a save goes through as it always did.
"""

from __future__ import annotations

from shared.payload import PayloadError


class Conflict(Exception):
    """A field being saved was changed by someone else since the page was drawn. Answered with a 409."""


def check(current: dict, changes: dict, was: object, names: dict[str, str]) -> None:
    """Raises Conflict unless every changed field still holds what the page showed.

    current: the row as it is now, read with FOR UPDATE, so nobody can change it between this and the write.
    A field that already holds the new value is fine: the same save sent again after its answer got lost.
    """
    if was is None:
        return
    if not isinstance(was, dict):
        raise PayloadError("內容格式不對")
    for key, value in changes.items():
        if key in was and current[key] not in (was[key], value):
            raise Conflict(f"「{names[key]}」在你打開之後已經被改成別的內容，這次沒有儲存。請重新打開，看過再改一次")
