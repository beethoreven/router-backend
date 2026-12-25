"""Export formats: field checks and step-by-step conversion (no database needed)."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from apps.all_mo_diary import export_formats
from tests.all_mo_diary.conftest import load_sample

CUR = export_formats.CURRENT

SAMPLES = sorted((Path(export_formats.__file__).parent / "samples").glob("v*.json"))


def _diary(sample: dict, i: int = 0) -> dict:
    return sample["diaries"][i]


def test_every_format_version_has_a_sample_and_a_converter():
    versions = {int(p.stem[1:]) for p in SAMPLES}
    assert versions == set(export_formats.DEFINITIONS), "each format version keeps a sample"
    assert set(export_formats.CONVERTERS) == set(range(min(versions), CUR)), "each step up has a converter"


@pytest.mark.parametrize("path", SAMPLES, ids=lambda p: p.stem)
def test_every_sample_converts_to_latest_and_passes(path):
    version = int(path.stem[1:])
    sample = load_sample(version)
    assert export_formats.validate(sample, version) == []
    if version < CUR:
        sample, missing = export_formats.convert(sample)
        assert missing == []
    assert sample["format_version"] == CUR
    assert export_formats.validate(sample) == []


@pytest.mark.parametrize(("mutate", "message"), [
    (lambda d: _diary(d).update(id="6F1C2A9E-3B4D-4E8F-9A1B-2C3D4E5F6A71"), "小寫的 UUID"),
    (lambda d: _diary(d).update(id="6f1c2a9e-3b4d-1e8f-9a1b-2c3d4e5f6a71"), "UUID 第 4 版"),
    (lambda d: _diary(d).update(day="2026/11/10"), "YYYY-MM-DD"),
    (lambda d: _diary(d).update(day="2026-02-30"), "不是存在的日期"),
    (lambda d: _diary(d).update(day="2019-12-31"), "年份要在"),
    (lambda d: _diary(d).update(title=""), "至少 1 個字"),
    (lambda d: _diary(d).update(title="字" * 21), "最多 20 個字"),
    (lambda d: _diary(d).update(body="not json"), "內文不是正確的格式"),
    (lambda d: _diary(d).update(body='{"insert": "x"}'), "內文不是正確的格式"),
    (lambda d: _diary(d).update(body=None), "不能是 null"),
    (lambda d: _diary(d).update(mood="sleepy"), "只能是"),
    (lambda d: _diary(d).pop("mood"), "缺少這個欄位"),
    (lambda d: _diary(d).update(updated_at=-1), "不能小於 0"),
    (lambda d: _diary(d).update(created_at="1"), "必須是整數"),
    (lambda d: _diary(d).update(color="blue"), "不認得的欄位"),
    (lambda d: _diary(d, 1).update(day=_diary(d)["day"]), "day 不能重複"),
    (lambda d: d["diaries"].append(copy.deepcopy(_diary(d))), "在檔案裡重複出現"),
    (lambda d: d.update(user_name="一二三四五六七八九"), "最多 8 個字"),
    (lambda d: d.update(user_name=""), "至少 1 個字"),
    (lambda d: d.update(format_version=CUR + 1), f"必須是 {CUR}"),
])
def test_invalid_files_are_rejected(mutate, message):
    sample = load_sample(CUR)
    mutate(sample)
    errors = export_formats.validate(sample, CUR)
    assert any(message in e for e in errors), errors


def test_titles_count_what_the_user_sees():
    """An emoji, even a combined family emoji, is one character."""
    sample = load_sample(CUR)
    _diary(sample)["title"] = "👨‍👩‍👧" * 20
    assert export_formats.validate(sample, CUR) == []
    _diary(sample)["title"] = "👨‍👩‍👧" * 21
    assert any("最多 20 個字" in e for e in export_formats.validate(sample, CUR))


def test_no_name_no_mood_and_no_diaries_are_fine():
    sample = load_sample(CUR)
    sample["user_name"] = None
    for d in sample["diaries"]:
        d["mood"] = None
    assert export_formats.validate(sample, CUR) == []
    sample["diaries"] = []
    assert export_formats.validate(sample, CUR) == []


def test_convert_runs_every_step_in_order(monkeypatch):
    """One version at a time (1→2→3); every step needs its converter."""
    calls = []

    def one_up(data):
        calls.append(1)
        return data, []

    def two_up(data):
        calls.append(2)
        return data, [{"path": "diaries[0].consent", "field": "consent"}]

    monkeypatch.setattr(export_formats, "CURRENT", CUR + 2)
    monkeypatch.setitem(export_formats.CONVERTERS, CUR, one_up)
    monkeypatch.setitem(export_formats.CONVERTERS, CUR + 1, two_up)
    data, missing = export_formats.convert(load_sample(CUR))
    assert calls == [1, 2]
    assert data["format_version"] == CUR + 2
    assert missing == [{"path": "diaries[0].consent", "field": "consent"}]


def test_convert_without_a_converter_fails_loudly(monkeypatch):
    monkeypatch.setattr(export_formats, "CURRENT", CUR + 1)
    with pytest.raises(ValueError, match=f"缺少第 {CUR} 版轉第 {CUR + 1} 版"):
        export_formats.convert(load_sample(CUR))


def test_v1_to_v2_changes_nothing_in_data_json():
    old = load_sample(1)
    new, missing = export_formats.CONVERTERS[1](copy.deepcopy(old))
    assert missing == [] and new == old
    new["format_version"] = 2
    assert export_formats.validate(new, 2) == []


def test_v2_to_v3_gives_every_diary_no_mood():
    """Format 2 has no mood: each diary gets null (none), right after the body; nothing else changes."""
    old = load_sample(2)
    new, missing = export_formats.convert(copy.deepcopy(old))
    assert missing == [] and new["format_version"] == 3
    assert new["user_name"] == old["user_name"]
    for before, after in zip(old["diaries"], new["diaries"]):
        assert after["mood"] is None
        assert {k: v for k, v in after.items() if k != "mood"} == before
        assert list(after).index("mood") == list(after).index("body") + 1
    assert export_formats.validate(new, 3) == []


def test_a_format_1_file_reaches_the_latest_format():
    new, missing = export_formats.convert(load_sample(1))
    assert missing == [] and new["format_version"] == CUR
    assert all(d["mood"] is None for d in new["diaries"])
    assert export_formats.validate(new) == []


def test_checking_stops_when_the_list_of_errors_is_full():
    data = load_sample(CUR) | {f"{i}" + "x" * 1000: 1 for i in range(1000)}
    errors = export_formats.validate(data)
    assert len(errors) == 50 and all(len(e) < 60 for e in errors), "and a name from the file is cut short"


def test_a_body_nested_too_deep_is_an_error():
    data = load_sample(CUR)
    _diary(data)["body"] = "[" * 200_000
    assert any("內文不是正確的格式" in e for e in export_formats.validate(data))
