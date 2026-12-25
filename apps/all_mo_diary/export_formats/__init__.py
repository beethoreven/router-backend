"""Export formats: the field rules of each version's data.json, checking, and step-by-step conversion.

- One definition per format version (`v{N}.json`), shipped with this code. The format version is
  counted apart from the app version (`min_app_version` in each file says which app wrote it first).
- Old files are converted **one version at a time** (1→2→3): each format change adds one function
  "previous version → this version" to CONVERTERS, and nothing else changes.
- Each version keeps a sample (`samples/v{N}.json`); the tests take every sample all the way to the
  latest version and check it there (tests/all_mo_diary/test_formats.py).

★ Converting stays here, not in the app: the app would grow with every version of the format.

Raising the format version means, together: the app's `ExportService.formatVersion` and what its
export writes, a new `v{N}.json`, a converter "N-1 → N" in CONVERTERS, and a new `samples/v{N}.json`
(the app's test fixture is the same file).
"""

from __future__ import annotations

import copy
import json
import re
from datetime import date
from pathlib import Path
from typing import Callable

from shared.textutil import graphemes, longer_than

_DIR = Path(__file__).resolve().parent

DEFINITIONS: dict[int, dict] = {
    int(p.stem[1:]): json.loads(p.read_text(encoding="utf-8"))
    for p in sorted(_DIR.glob("v*.json"))
}
CURRENT = max(DEFINITIONS)


def _v1_to_v2(data: dict) -> tuple[dict, list[dict]]:
    """Format 1 (app 1.0.0) → 2 (app 1.1.0): the same data.json; format 2 only added videos/ to the zip."""
    return copy.deepcopy(data), []


def _v2_to_v3(data: dict) -> tuple[dict, list[dict]]:
    """Format 2 → 3 (app 2.0.0): every diary gets a mood. Older diaries have none, so it is null."""
    data = copy.deepcopy(data)
    diaries = []
    for diary in data.get("diaries", []):
        converted = {}
        for key, value in diary.items():
            converted[key] = value
            if key == "body":
                converted["mood"] = None
        diaries.append(converted)
    data["diaries"] = diaries
    return data, []


# from_version → the function that turns that version's data.json into the next version's.
# Each returns (converted data, required fields the file has no value for).
CONVERTERS: dict[int, Callable[[dict], tuple[dict, list[dict]]]] = {1: _v1_to_v2, 2: _v2_to_v3}

_UUID4 = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_DAY = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
# The years the app offers (Limits.yearMin / yearMax).
_YEAR_MIN, _YEAR_MAX = 2020, 2080
_MAX_ERRORS = 50
# A name the format doesn't know can be as long as the file.
_MAX_NAME = 40


class _EnoughErrors(Exception):
    """The list is full: the rest of the file isn't looked at."""


class _Checker:
    def __init__(self):
        self.errors: list[str] = []
        self.seen: dict[str, set] = {}

    def fail(self, path: str, message: str) -> None:
        self.errors.append(f"{path or '（最上層）'}：{message}")
        if len(self.errors) >= _MAX_ERRORS:
            raise _EnoughErrors

    def check(self, spec: dict, value, path: str, key: str) -> None:
        if value is None:
            if not spec.get("nullable"):
                self.fail(path, "不能是 null")
            return
        handler = getattr(self, f"_{spec['type']}")
        handler(spec, value, path)
        if spec.get("unique_in_file") and isinstance(value, str):
            bucket = self.seen.setdefault(key, set())
            if value in bucket:
                self.fail(path, "在檔案裡重複出現")
            bucket.add(value)

    def _object(self, spec, value, path):
        if not isinstance(value, dict):
            self.fail(path, "必須是物件")
            return
        fields = spec["fields"]
        for name in value:
            if name not in fields:
                self.fail(f"{path}.{name[:_MAX_NAME]}".lstrip("."), "不認得的欄位")
        for name, sub in fields.items():
            sub_path = f"{path}.{name}".lstrip(".")
            if name not in value:
                if sub.get("required", True):
                    self.fail(sub_path, "缺少這個欄位")
                continue
            self.check(sub, value[name], sub_path, name)

    def _array(self, spec, value, path):
        if not isinstance(value, list):
            self.fail(path, "必須是陣列")
            return
        if len(value) < spec.get("min", 0):
            self.fail(path, f"至少要有 {spec['min']} 個")
        if "max" in spec and len(value) > spec["max"]:
            self.fail(path, f"最多 {spec['max']} 個")
        for i, item in enumerate(value):
            self.check(spec["items"], item, f"{path}[{i}]", path.rsplit(".", 1)[-1])
        for key in spec.get("unique", []):
            values = [str(item.get(key)) for item in value if isinstance(item, dict)]
            if len(values) != len(set(values)):
                self.fail(path, f"{key} 不能重複")

    def _int(self, spec, value, path):
        if isinstance(value, bool) or not isinstance(value, int):
            self.fail(path, "必須是整數")
            return
        if "const" in spec and value != spec["const"]:
            self.fail(path, f"必須是 {spec['const']}")
        if "min" in spec and value < spec["min"]:
            self.fail(path, f"不能小於 {spec['min']}")

    def _string(self, spec, value, path):
        if not isinstance(value, str):
            self.fail(path, "必須是字串")
            return
        if longer_than(value, spec["max_chars"]):
            self.fail(path, f"最多 {spec['max_chars']} 個字")
        elif spec.get("min_chars") and graphemes(value) < spec["min_chars"]:
            self.fail(path, f"至少 {spec['min_chars']} 個字")

    def _enum(self, spec, value, path):
        if value not in spec["values"]:
            self.fail(path, f"只能是 {'、'.join(spec['values'])}")

    def _uuid4(self, spec, value, path):
        if not isinstance(value, str) or not _UUID4.match(value):
            self.fail(path, "必須是小寫的 UUID 第 4 版")

    def _day(self, spec, value, path):
        m = _DAY.match(value) if isinstance(value, str) else None
        if not m:
            self.fail(path, "日期格式要是 YYYY-MM-DD")
            return
        try:
            date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            self.fail(path, "不是存在的日期")
            return
        if not _YEAR_MIN <= int(m.group(1)) <= _YEAR_MAX:
            self.fail(path, f"年份要在 {_YEAR_MIN}～{_YEAR_MAX} 之間")

    def _quill_delta(self, spec, value, path):
        """The body: a Quill Delta stored as JSON text, a list of operations."""
        if not isinstance(value, str):
            self.fail(path, "必須是字串")
            return
        try:
            ops = json.loads(value)
        except (ValueError, RecursionError):  # RecursionError: nested too deep to read
            self.fail(path, "內文不是正確的格式")
            return
        if not isinstance(ops, list) or not all(isinstance(op, dict) and "insert" in op for op in ops):
            self.fail(path, "內文不是正確的格式")


def validate(data: dict, version: int | None = None) -> list[str]:
    """Checks data.json against version `version` (the latest when not given). Returns the errors; empty passes.

    ★ The default can't be `version=CURRENT`: that would be fixed when the function is defined, and a
      later version (or a test that swaps CURRENT) would still check the old one.
    """
    if version is None:
        version = CURRENT
    if version not in DEFINITIONS:
        return [f"沒有第 {version} 版的格式定義"]
    checker = _Checker()
    try:
        checker.check(DEFINITIONS[version]["root"], data, "", "")
    except _EnoughErrors:
        pass
    return checker.errors


def convert(data: dict) -> tuple[dict, list[dict]]:
    """Converts an old format to the latest, one version at a time. Returns (latest data, missing fields).

    The caller makes sure `data` is a dict whose format_version is a known version below CURRENT.
    Missing required fields (a future field the user must fill in) would be asked for by the app;
    there are none yet.
    """
    missing: list[dict] = []
    version = data["format_version"]
    while version < CURRENT:
        step = CONVERTERS.get(version)
        if step is None:
            raise ValueError(f"缺少第 {version} 版轉第 {version + 1} 版的轉換程式")
        data, step_missing = step(data)
        missing.extend(step_missing)
        version += 1
        data["format_version"] = version
    return data, missing
