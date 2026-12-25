"""The process shared.old_export starts to convert one file, and what it does there.

    python -m shared.old_export_worker apps.all_mo_diary.export_formats gzip < upload > outcome

stdin is the request body as it came. stdout is one line of JSON, the outcome, followed by the converted
file (JSON, gzipped) when the outcome's status is 200. The app names its own formats package in the first
argument; this module knows no app.

★ The size of a file says little about the memory and time it takes to read: a few megabytes can turn into
  hundreds. So this process first puts limits on itself, and doesn't touch a file unless they are in force.
  Past them it stops, and the server that started it only sees an outcome, whatever the file held.
★ The file stays in memory: no temporary files, no core dump, and nothing about it on stderr.
"""

from __future__ import annotations

import gzip
import importlib
import json
import mmap
import os
import resource
import sys
import traceback
from pathlib import Path

from shared import payload

# On top of what the process takes empty, counted as address space, which is more than what is in use. The free
# plan has 512 MB for everything, and the server itself takes up to 130. Ten years of long diaries are 20 MB:
# they don't fit in 192.
MEMORY = 256 * 1024 * 1024
# The apps wait 3 minutes for an answer, upload included. The free plan gives a tenth of a processor: ten years
# of diaries take about one second of a whole one.
SECONDS = 90
MAX_DECOMPRESSED = 32 * 1024 * 1024
# The list of what is wrong with a file, as it is sent back. A field name can be as long as the file.
MAX_ERRORS, MAX_ERROR_BYTES = 20, 3000


def refusal(status: int, code: str, message: str) -> dict:
    return {"status": status, "code": code, "error": message}


TOO_LARGE = refusal(413, "too_large", "檔案太大或太複雜，無法轉換")


def _invalid(errors: list[str]) -> dict:
    kept, room = [], MAX_ERROR_BYTES
    for error in errors[:MAX_ERRORS]:
        # "replace": a name from the file may hold what UTF-8 can't write.
        text = error[:200].encode("utf-8", "replace").decode("utf-8")
        room -= len(json.dumps(text, ensure_ascii=False).encode("utf-8"))
        if room < 0:
            break
        kept.append(text)
    return {**refusal(422, "invalid_file", "檔案內容不符合格式"), "errors": kept}


def work(formats, raw: bytes, gzipped: bool) -> tuple[dict, bytes]:
    """The outcome and, with status 200, the converted file. `formats` is an app's export_formats package:
    CURRENT, DEFINITIONS, validate(data, version=None) → errors, convert(data) → (data, missing fields)."""
    try:
        return _convert(formats, raw, gzipped)
    except MemoryError:
        return TOO_LARGE, b""
    except Exception as exc:  # noqa: BLE001 - a mistake in a converter
        # Only the type and where it happened: the message could quote the file.
        where = traceback.extract_tb(exc.__traceback__)[-1]
        return {"status": 500, "failed": f"{type(exc).__name__} at {Path(where.filename).name}:{where.lineno}"}, b""


def _convert(formats, raw: bytes, gzipped: bool) -> tuple[dict, bytes]:
    try:
        data = payload.decode_json(raw, gzipped, MAX_DECOMPRESSED)
    except payload.PayloadError as exc:
        return refusal(exc.status, exc.code, str(exc)), b""
    version = data.get("format_version") if isinstance(data, dict) else None
    if isinstance(version, bool) or not isinstance(version, int):
        return refusal(400, "bad_request", "內容格式不對"), b""
    if version == formats.CURRENT:
        return refusal(409, "already_current", "這個檔案已經是最新格式，不需要轉換"), b""
    if version not in formats.DEFINITIONS or version > formats.CURRENT:
        return refusal(400, "unsupported_format", "不支援這個格式版本"), b""
    errors = formats.validate(data, version)
    if errors:
        return _invalid(errors), b""
    converted, missing = formats.convert(data)
    if not missing and formats.validate(converted):
        raise ValueError("the converted data fails the latest format")
    del data  # its memory is needed for writing the answer
    answer = {"format_version": formats.CURRENT, "data": converted, "missing": missing}
    try:
        text = json.dumps(answer, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except UnicodeEncodeError:
        # A lone surrogate: JSON may spell one out ("\ud800"), and UTF-8 can't write it.
        return _invalid(["檔案裡有無法處理的字元"]), b""
    # Level 1: a fifth larger than level 6, in a fifth of the time, and compressing was half of the work.
    return {"status": 200}, gzip.compress(text, compresslevel=1)


def _address_space() -> int:
    """Bytes of address space in use. The memory limit counts from here: empty, it is 34 GB on macOS already."""
    if sys.platform == "linux":
        return int(Path("/proc/self/statm").read_text().split()[0]) * mmap.PAGESIZE
    import subprocess
    ps = subprocess.run(["ps", "-o", "vsz=", "-p", str(os.getpid())], capture_output=True, check=True)
    return int(ps.stdout) * 1024


def limit_this_process() -> None:
    # Every other request comes first: they share the processor with this.
    os.nice(19)
    for what, most in ((resource.RLIMIT_CORE, 0), (resource.RLIMIT_CPU, SECONDS),
                       (resource.RLIMIT_AS, _address_space() + MEMORY)):
        hard = resource.getrlimit(what)[1]
        most = most if hard == resource.RLIM_INFINITY else min(most, hard)
        resource.setrlimit(what, (most, most))
    # Not every system enforces what it accepts. Asking for too much must fail (nothing is written to it).
    try:
        mmap.mmap(-1, MEMORY + 1)
    except OSError:
        return
    raise RuntimeError("the memory limit is not in force")


def main(formats: str, encoding: str) -> None:
    limit_this_process()
    package = importlib.import_module(formats)
    outcome, body = work(package, sys.stdin.buffer.read(), encoding == "gzip")
    sys.stdout.buffer.write(json.dumps(outcome).encode("ascii") + b"\n" + body)


if __name__ == "__main__":
    main(*sys.argv[1:])
