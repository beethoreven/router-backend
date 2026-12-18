"""寶寶走走的資料庫：只存政府開放資料整理出來的地點、假日與匯入紀錄，不存任何使用者資料。

    places                  每個來源的每一筆地點。以 (source, source_id) 為準 upsert；這次匯入沒有的
                            地點標成 active=false，不硬刪（之前的分類結果還用得到）。
    place_classifications   LLM 離線分類的結果（importers/classify.py），以 content_sha256 判斷原文
                            有沒有變。verified 是引文驗證過後真正採用的值。
    holidays                行政院人事行政總處的辦公日曆表：哪天放假、哪天補班。
    import_runs             每次匯入的紀錄（筆數、狀態、例外型別，以及下次比對用的 Last-Modified）。
    google_usage            每個月每個 Google 計費項目用了多少（google_budget.py；正式環境唯一會寫的表）。

★ 不存 Google 的任何內容（名稱、地址、營業時間、路線時間）：Google 條款只允許永久存 place_id，
  而這一版連 place_id 都不需要存（比對在請求當下做）。
★ 建表語句可以重複執行；第一次連線時在 advisory lock 裡跑（shared/database.py）。
"""

from __future__ import annotations

from shared.database import Database

from . import config

_DDL = """
CREATE TABLE IF NOT EXISTS places (
    id                 bigserial PRIMARY KEY,
    source             text NOT NULL,
    source_id          text NOT NULL,
    name               text NOT NULL,
    address            text NOT NULL DEFAULT '',
    county             text NOT NULL DEFAULT '',
    district           text NOT NULL DEFAULT '',
    lat                double precision,
    lng                double precision,
    category           text NOT NULL DEFAULT 'other',
    setting            text NOT NULL DEFAULT 'unknown',
    family_place       boolean,
    facts              jsonb NOT NULL DEFAULT '{}'::jsonb,
    description        text NOT NULL DEFAULT '',
    website            text NOT NULL DEFAULT '',
    phone              text NOT NULL DEFAULT '',
    license            text NOT NULL DEFAULT '',
    content_sha256     text NOT NULL DEFAULT '',
    active             boolean NOT NULL DEFAULT true,
    source_updated_at  timestamptz,
    imported_at        timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, source_id),
    CHECK (lat IS NULL OR lat BETWEEN -90 AND 90),
    CHECK (lng IS NULL OR lng BETWEEN -180 AND 180)
);

CREATE TABLE IF NOT EXISTS place_classifications (
    place_id        bigint NOT NULL REFERENCES places(id) ON DELETE CASCADE,
    prompt_version  text NOT NULL,
    model           text NOT NULL,
    content_sha256  text NOT NULL,
    output          jsonb NOT NULL,
    verified        jsonb NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (place_id, prompt_version)
);

CREATE TABLE IF NOT EXISTS holidays (
    date        date PRIMARY KEY,
    is_holiday  boolean NOT NULL,
    note        text NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS import_runs (
    id                bigserial PRIMARY KEY,
    source            text NOT NULL,
    started_at        timestamptz NOT NULL DEFAULT now(),
    finished_at       timestamptz,
    rows_in           integer NOT NULL DEFAULT 0,
    rows_upserted     integer NOT NULL DEFAULT 0,
    rows_deactivated  integer NOT NULL DEFAULT 0,
    status            text NOT NULL DEFAULT 'running',
    error_type        text NOT NULL DEFAULT '',
    detail            jsonb NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS import_runs_source_idx ON import_runs (source, started_at DESC);

-- 每個月每個計費項目用了多少 Google 額度（google_budget.py）。只存數字，不存任何 Google 的內容。
CREATE TABLE IF NOT EXISTS google_usage (
    month  date NOT NULL,
    sku    text NOT NULL,
    units  integer NOT NULL DEFAULT 0,
    PRIMARY KEY (month, sku)
);

-- status 只能是這幾種（classify 的找回流程、last_ok_detail 都靠它）。NOT VALID：只檢查之後寫入的列，
-- 已經在資料庫裡的舊列不檢查，加上這條限制不會因為舊資料而讓程序起不來。
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'import_runs_status_check') THEN
        ALTER TABLE import_runs ADD CONSTRAINT import_runs_status_check
            CHECK (status IN ('running', 'ok', 'unchanged', 'failed')) NOT VALID;
    END IF;
END $$;
"""


def _create_tables(cur) -> None:
    cur.execute(_DDL)


# ★ schema_lock 不能改：連同一個資料庫的其他行程（重疊的部署、本機的匯入 CLI）要排同一把鎖。
database = Database(
    config.APP_NAME,
    url=lambda: config.get().database_url,
    schema=_create_tables,
    schema_lock="way-for-fun:schema",
    max_connections=5,
    timeout_seconds=lambda: config.get().db_timeout_seconds,
)


def connection():
    """`with db.connection() as conn:` — 測試會換掉這支，證明某條路徑完全不碰資料庫。"""
    return database.connection()
