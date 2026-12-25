"""A made-up export format for test_old_export.py: version 2 adds "mood", and says which process added it.

"act" in a file asks for what no real converter does, so the tests can see what comes of it.
"""

from __future__ import annotations

import os
import signal
import time

CURRENT = 2
DEFINITIONS = {1: {}, 2: {}}
_KNOWN = ("format_version", "text", "act", "mood", "process")


def validate(data: dict, version: int | None = None) -> list[str]:
    return [f"{name}：不認得的欄位" for name in data if name not in _KNOWN]


def convert(data: dict) -> tuple[dict, list[dict]]:
    act = data.get("act")
    if act == "a lot of memory":
        return {"text": [bytearray(1024 * 1024) for _ in range(400)]}, []
    if act == "stopped":
        os.kill(os.getpid(), signal.SIGKILL)
    if act == "endless":
        time.sleep(60)
    if act == "mistake":
        raise KeyError("小明今天很開心")
    return {**data, "format_version": 2, "mood": None, "process": os.getpid()}, []
