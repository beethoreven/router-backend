"""本機的資料匯入 CLI。在 router-backend 資料夾裡執行：

    .venv/bin/python -m apps.way_for_fun.importers.cli all            # 全部來源
    .venv/bin/python -m apps.way_for_fun.importers.cli tourism        # 觀光署景點（沒更新就跳過）
    .venv/bin/python -m apps.way_for_fun.importers.cli tourism --force  # 不管 Last-Modified，重新匯入
    .venv/bin/python -m apps.way_for_fun.importers.cli museum         # 文化部博物館
    .venv/bin/python -m apps.way_for_fun.importers.cli parent-child   # 四個縣市的親子館
    .venv/bin/python -m apps.way_for_fun.importers.cli holidays       # 今年與明年的辦公日曆表

設定讀 router-backend/.env（經由 router.settings，跟服務本身一樣）：WAY_FOR_FUN__DATABASE_URL 指向
要更新的資料庫。要更新正式資料，就暫時把它換成 Neon 的連線字串，跑完再換回來。
正式環境不用重啟：後端每天第一個請求會在背景重新載入地點快取。
"""

from __future__ import annotations

import argparse
import logging
import sys

from router.root import MOUNTS
from router.settings import load_all

from .. import config
from . import holidays, museum, parent_child, tourism

IMPORTERS = {
    "tourism": tourism.run,
    "museum": museum.run,
    "parent-child": parent_child.run,
    "holidays": holidays.run,
}


def configure() -> None:
    settings = load_all([m.name for m in MOUNTS])
    cfg = config.WayForFunConfig.from_settings(settings[config.APP_NAME])
    if not cfg.database_url:
        raise SystemExit("WAY_FOR_FUN__DATABASE_URL 沒有設定（router-backend/.env）。")
    config.set_current(cfg)


def _utf8_output() -> None:
    """輸出有中文和 ✓ ✗，編碼固定成 UTF-8，不跟著環境走；每印一行就送出去。

    重新導向到檔案、或 Windows 主控台的預設編碼（cp950）時，沿用環境的編碼會在第一個表示不了的字
    直接中斷，只印出一半。重新導向時 stdout 也會整塊緩衝，匯入跑到一半被中斷時，前面的結果會看不到。
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
        except (AttributeError, ValueError):  # 被換成不是 TextIOWrapper 的物件（例如測試擷取輸出時）
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_output()
    parser = argparse.ArgumentParser(description="寶寶走走的開放資料匯入")
    parser.add_argument("source", choices=[*IMPORTERS, "all"])
    parser.add_argument("--force", action="store_true", help="不管來源有沒有更新，都重新匯入")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    configure()

    names = list(IMPORTERS) if args.source == "all" else [args.source]
    failed = False
    for name in names:
        try:
            rec = IMPORTERS[name](force=args.force)
        except Exception as exc:  # noqa: BLE001 — 一個來源失敗不擋其他來源
            failed = True
            print(f"✗ {name}: 失敗（{type(exc).__name__}: {str(exc)[:200]}）。舊資料保留不動。")
            continue
        print(f"✓ {name}: {rec.status}，讀到 {rec.rows_in} 筆，寫入 {rec.rows_upserted} 筆，"
              f"停用 {rec.rows_deactivated} 筆")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
