from __future__ import annotations


def test_too_deep_stops_at_the_first_level_too_deep_and_walks_wide_values():
    from apps.all_know_note.textutil import too_deep

    wide = {"logs": [{"a": [1, {"b": 2}]} for _ in range(200_000)]}
    assert not too_deep(wide, 5)  # dict, list, dict, list, dict
    assert too_deep(wide, 4)
    deep: list = []
    for _ in range(100_000):
        deep = [deep]
    assert too_deep([wide, deep], 32)
    assert not too_deep("text", 1) and not too_deep([], 1) and too_deep([[]], 1)
