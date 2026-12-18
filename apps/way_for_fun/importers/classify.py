"""用 Claude 離線分類觀光署和文化部的地點（Message Batches API，價格是即時 API 的一半）。

只在本機跑，會花錢。在 router-backend 資料夾裡執行：

    .venv/bin/python -m apps.way_for_fun.importers.cli classify --dry-run    # 要送幾筆、粗估費用，不呼叫 API
    .venv/bin/python -m apps.way_for_fun.importers.cli classify --limit 50   # 試跑 50 筆（各類別輪流挑）
    .venv/bin/python -m apps.way_for_fun.importers.cli classify              # 其餘全部

憑證：router-backend/.env 的 WAY_FOR_FUN__ANTHROPIC_API_KEY；沒設時交給 SDK 自己找（`ant auth login`
的登入，或 shell 的 ANTHROPIC_API_KEY）。網址一律用 WAY_FOR_FUN__ANTHROPIC_BASE_URL（預設
https://api.anthropic.com），不吃 shell 的 ANTHROPIC_BASE_URL：開發工具常常會設它。

送什麼、怎麼驗證、怎麼套用，見 classification.py。

★ batch 一送出，就把 batch id 記進 import_runs（status='running'）。CLI 中途被關掉或等太久，下次執行
  會先接著收那一批，不會重送（重送就是再付一次錢）。收的途中出錯也一樣保留，下次再收。
★ 只有 errored、expired、canceled 的請求下次會重送。模型拒答（refusal）或輸出被截斷（max_tokens）
  的記成「不知道」，不再重送：同樣的內容重送，多半得到同樣的結果。
★ 送出之後、收回之前地點的原文變了（重新匯入過），那一筆的結果丟掉，下次照新的原文重送。
★ places.content_sha256 跟現在的文件算出來的不一樣時（匯入器是舊版程式跑的），分類結果存了也
  套不上去，所以先擋下來，請先重新匯入。
★ 送出 batch 的那一個請求不讓 SDK 自動重試：API 沒有冪等鍵，連線如果斷在 Anthropic 已經收下之後，
  重試就會多建一批、付兩次錢。送出時中斷（連線斷掉、逾時、5xx、Ctrl+C）、不確定有沒有送到的，下次
  執行先到 Anthropic 列出最近的 batch 對一對：有就接著收那一批，確定沒有才重送。
★ 同一時間只能有一個 classify 在送（資料庫的 advisory lock）：兩個終端機同時執行，也不會各送一批。
★ 送出前會印出用的是哪一個憑證，費用記在它的帳號上。.env 沒設金鑰時，shell 的 ANTHROPIC_API_KEY
  比 `ant auth login` 的登入優先（SDK 的順序）。
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from psycopg.types.json import Jsonb

from .. import age_rules, classification, config, db

SOURCES = ("tourism", "museum")
RUN_SOURCE = "classify"
MAX_TOKENS = 4000          # 包含模型思考用掉的 token
POLL_SECONDS = 30
REPORT_EVERY_SECONDS = 600
UPLOAD_TIMEOUT_SECONDS = 600
# 送出中斷、還沒記下 batch id 的紀錄：開始送出之後過了這麼久，就確定不是別的 classify 還在上傳。
UPLOAD_GRACE_SECONDS = UPLOAD_TIMEOUT_SECONDS + 120
# Anthropic 保留 batch 結果的天數，過了就收不回來。
RESULTS_KEPT_DAYS = 29
LOCK_KEY = "way-for-fun:classify"
# 試跑時「其他」類（規則分不出來的）至少占幾成：LLM 分類最有用的就是這一群。
PILOT_OTHER_SHARE = 0.4
# Claude Haiku 5.5 的 Batch 價格，美元／百萬 token（提示在 100K token 以內的費率，即時 API 的一半）。
# 只用來在畫面上估計與回報；實際費用以 Console 的帳單為準。
PRICES = {"input": 0.05, "output": 0.25, "cache_read": 0.005, "cache_write": 0.0625}
# 粗估用：系統提示加輸出格式約多少 token、原文每個字約多少 token、每筆輸出（含思考）約多少 token。
ESTIMATE = {"system": 2500, "per_char": 1.3, "output": 600}

_CUSTOM_ID = re.compile(r"place-(\d+)-([0-9a-f]{16})")


@dataclass(frozen=True)
class Candidate:
    id: int
    source: str
    name: str
    category: str
    document: str
    sha: str             # 現在的原文算出來的
    stored_sha: str      # places.content_sha256（匯入時算的）

    @property
    def custom_id(self) -> str:
        return f"place-{self.id}-{self.sha[:16]}"


def _candidate(row) -> Candidate:
    place_id, source, name, description, facts, category, stored_sha = row
    doc = classification.document(name, description, facts or {})
    return Candidate(place_id, source, name, category, doc, classification.document_sha256(doc), stored_sha)


_COLUMNS = "p.id, p.source, p.name, p.description, p.facts, p.category, p.content_sha256"


def candidates(conn) -> list[Candidate]:
    """還沒用目前的提示版本分類過、或分類之後原文變了的地點。

    規則已經確定不是出遊地點的（family_place=false）不送：模型怎麼說都不會放回推薦裡（cache.py），
    送了只是花錢。
    """
    rows = conn.execute(
        f"""SELECT {_COLUMNS} FROM places p
             WHERE p.active AND p.source = ANY(%s) AND p.family_place IS DISTINCT FROM false
               AND NOT EXISTS (SELECT 1 FROM place_classifications c
                                WHERE c.place_id = p.id AND c.prompt_version = %s
                                  AND c.content_sha256 = p.content_sha256)
             ORDER BY p.id""", (list(SOURCES), classification.PROMPT_VERSION)).fetchall()
    return [_candidate(r) for r in rows]


def spread(cands: list[Candidate], limit: int) -> list[Candidate]:
    """試跑用：「其他」類先挑一部分，剩下的名額各類別輪流挑，少少幾筆也看得到各種類別。"""
    groups: dict[str, list[Candidate]] = defaultdict(list)
    for c in cands:
        groups[c.category].append(c)
    picked = groups.pop("other", [])[: int(limit * PILOT_OTHER_SHARE)]
    order = sorted(groups, key=lambda k: (-len(groups[k]), k))
    while len(picked) < limit and any(groups.values()):
        for key in order:
            if groups[key] and len(picked) < limit:
                picked.append(groups[key].pop(0))
    return sorted(picked, key=lambda c: c.id)


def request_for(c: Candidate) -> dict:
    """一筆 batch 請求。不傳 temperature 這類取樣參數、不預填回覆（Haiku 5.5 會回 400）；
    思考用預設的 adaptive，深度用 effort 控制。"""
    return {
        "custom_id": c.custom_id,
        "params": {
            "model": classification.MODEL,
            "max_tokens": MAX_TOKENS,
            "system": [{"type": "text", "text": classification.SYSTEM_PROMPT,
                        "cache_control": {"type": "ephemeral"}}],
            "output_config": {"effort": "low",
                              "format": {"type": "json_schema", "schema": classification.SCHEMA}},
            "messages": [{"role": "user", "content": c.document}],
        },
    }


def make_client(cfg: config.WayForFunConfig, *, max_retries: int = 3):
    # 只有本機的開發環境裝了 anthropic（requirements-dev.txt）；服務本身從不 import 這個模組。
    import anthropic

    kwargs = {"base_url": cfg.anthropic_base_url, "max_retries": max_retries, "timeout": 120.0}
    if cfg.anthropic_api_key:
        kwargs["api_key"] = cfg.anthropic_api_key
    missing = ("找不到 Anthropic 的憑證：在終端機跑 `ant auth login`，"
               "或在 router-backend/.env 設 WAY_FOR_FUN__ANTHROPIC_API_KEY")
    try:
        client = anthropic.Anthropic(**kwargs)
    except anthropic.CredentialsError as exc:   # 指定的設定檔不存在時，SDK 在這裡就丟出來
        raise RuntimeError(missing) from exc
    # 什麼都沒設時 SDK 照樣建得出來，到送請求才失敗；在動資料庫、查 batch 之前就停下來。
    if not (client.api_key or client.auth_token or client.credentials is not None):
        raise RuntimeError(missing)
    return client


_NO_DOTENV_KEY = "（.env 沒有設 WAY_FOR_FUN__ANTHROPIC_API_KEY）"


def credential_source(cfg: config.WayForFunConfig, client=None) -> str:
    """這次會用哪一個憑證（費用記在它的帳號上）。

    有 client 時照 SDK 實際選到的回答，不自己讀環境變數（apps 只能經由 AppSettings 讀設定，
    test_isolation 會檢查）。SDK 的順序：明確給的金鑰、ANTHROPIC_API_KEY、ANTHROPIC_AUTH_TOKEN，
    最後才是 `ant auth login` 的登入（ANTHROPIC_PROFILE 或預設的設定檔）。
    """
    if cfg.anthropic_api_key:
        return "router-backend/.env 的 WAY_FOR_FUN__ANTHROPIC_API_KEY"
    if client is None:
        return ("交給 SDK 找" + _NO_DOTENV_KEY + "：shell 的 ANTHROPIC_API_KEY、ANTHROPIC_AUTH_TOKEN，"
                "或 `ant auth login` 的登入；正式執行時，送出前會印出實際用的是哪一個")
    if getattr(client, "api_key", None):
        return "shell 的環境變數 ANTHROPIC_API_KEY" + _NO_DOTENV_KEY
    if getattr(client, "auth_token", None):
        return "shell 的環境變數 ANTHROPIC_AUTH_TOKEN" + _NO_DOTENV_KEY
    if getattr(client, "credentials", None) is not None:
        return "`ant auth login` 的登入" + _NO_DOTENV_KEY
    return "找不到任何憑證" + _NO_DOTENV_KEY + "，送出會被 Anthropic 擋下。請先 `ant auth login`，或在 .env 設金鑰"


# ---------------------------------------------------------------- import_runs

def _pending(conn) -> tuple[int, str, dict] | None:
    row = conn.execute(
        """SELECT id, detail FROM import_runs
            WHERE source = %s AND status = 'running' AND detail ? 'batch_id'
            ORDER BY started_at DESC, id DESC LIMIT 1""", (RUN_SOURCE,)).fetchone()
    return (row[0], row[1]["batch_id"], row[1]) if row else None


def _start_run(detail: dict) -> int | None:
    """登記這次送出，回傳 import_runs 的 id；另一個 classify 正在送、或還有沒收完的 batch 時回 None。

    先拿 advisory lock，檢查和登記在同一個交易裡：兩個 classify 同時執行，後面那個一定看得到前面那個
    的紀錄（status='running'）。
    """
    with db.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s::text))", (LOCK_KEY,))
        if conn.execute("SELECT 1 FROM import_runs WHERE source = %s AND status = 'running' LIMIT 1",
                        (RUN_SOURCE,)).fetchone():
            return None
        return conn.execute("INSERT INTO import_runs (source, detail) VALUES (%s, %s) RETURNING id",
                            (RUN_SOURCE, Jsonb(detail))).fetchone()[0]


def _update_run(run_id: int, *, status: str | None = None, error_type: str | None = None,
                rows_in: int | None = None, rows_upserted: int | None = None, detail: dict | None = None) -> None:
    """沒給的欄位維持原值；給了 status 就同時記下結束時間（改回 running 時清掉）。"""
    with db.connection() as conn:
        conn.execute(
            """UPDATE import_runs
                  SET status = COALESCE(%s::text, status),
                      finished_at = CASE WHEN %s::text IS NULL THEN finished_at
                                         WHEN %s::text = 'running' THEN NULL ELSE now() END,
                      error_type = COALESCE(%s::text, error_type),
                      rows_in = COALESCE(%s::integer, rows_in), rows_upserted = COALESCE(%s::integer, rows_upserted),
                      detail = detail || %s
                WHERE id = %s""",
            (status, status, status, error_type, rows_in, rows_upserted, Jsonb(detail or {}), run_id))


def _results_gone(batch) -> bool:
    """batch 建立超過保存期限：結果已經被 Anthropic 刪掉了。"""
    created = getattr(batch, "created_at", None)
    return created is not None and datetime.now(created.tzinfo) - created > timedelta(days=RESULTS_KEPT_DAYS)


def _results_unavailable(exc: BaseException) -> bool:
    """下載結果時發現結果已經不在了（404、410，或跑完的 batch 沒有 results_url）。"""
    if getattr(exc, "status_code", None) in (404, 410):
        return True
    return type(exc).__name__ == "AnthropicError" and "results_url" in str(exc)


def _rejected(exc: BaseException) -> bool:
    """送出 batch 時 Anthropic 回了 4xx：請求被擋下，確定沒有建立 batch。其他失敗都不確定。"""
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and 400 <= status < 500


@dataclass(frozen=True)
class Unsettled:
    """一次送出中斷、不知道 Anthropic 有沒有收到的紀錄。"""
    id: int
    started_at: datetime
    status: str
    age_seconds: float
    detail: dict

    @property
    def requests(self) -> int:
        return int(self.detail.get("requests") or 0)


def _unsettled(conn) -> list[Unsettled]:
    """還沒記下 batch id、又不是確定被擋下的送出：執行到一半被結束的（status 還是 running），
    或送出時連線斷掉、逾時、5xx、被 Ctrl+C 的（failed，detail.upload = unknown）。"""
    rows = conn.execute(
        """SELECT id, started_at, status, extract(epoch FROM now() - started_at)::float8, detail
             FROM import_runs
            WHERE source = %s AND NOT (detail ? 'batch_id')
              AND (status = 'running' OR (status = 'failed' AND detail ->> 'upload' = 'unknown'))
            ORDER BY started_at, id""", (RUN_SOURCE,)).fetchall()
    return [Unsettled(*r) for r in rows]


def _total(counts) -> int:
    return sum(getattr(counts, k, 0) or 0 for k in ("processing", "succeeded", "errored", "canceled", "expired"))


def _adopt(row: Unsettled, batch_ids: list[str]) -> None:
    """那次送出其實有送到：記下 batch id，改回 running，讓這次和之後的執行去收。

    對到不只一批時（照理不會發生：送出不重試），每一批各記一筆，全部都收：結果是同樣的地點，
    重複收只是把同樣的分類再寫一次，不會多花錢；不收的話那幾批的錢就白付了。
    """
    with db.connection() as conn:
        conn.execute("""UPDATE import_runs SET status = 'running', finished_at = NULL, detail = detail || %s
                         WHERE id = %s""", (Jsonb({"batch_id": batch_ids[0], "upload": "found"}), row.id))
        for batch_id in batch_ids[1:]:
            conn.execute("""INSERT INTO import_runs (source, started_at, error_type, detail)
                            VALUES (%s, %s, %s, %s)""",
                         (RUN_SOURCE, row.started_at, "duplicate_batch",
                          Jsonb({**row.detail, "batch_id": batch_id, "upload": "found"})))


def _settle(client, rows: list[Unsettled], out) -> str:
    """到 Anthropic 查送出中斷的那幾次，回傳：

    "adopted"   其實有送到：接回那一批，這次先收它，不重送。
    "clear"     都確定沒送到（記下來），這次照常送。
    "wait"      可能還有別的 classify 正在上傳，這次不送。

    對法：開始送出的時間前後、筆數一樣、還沒記在 import_runs 裡的 batch。
    """
    live = []
    for row in rows:
        interrupted = "interrupted" if row.status == "running" else None
        if row.age_seconds > RESULTS_KEPT_DAYS * 86400:
            # 就算有送到，結果也已經收不回來了。
            _update_run(row.id, status="failed", error_type=interrupted, detail={"upload": "expired"})
        else:
            live.append(row)
    if not live:
        return "clear"
    with db.connection() as conn:
        known = {r[0] for r in conn.execute(
            "SELECT detail ->> 'batch_id' FROM import_runs WHERE source = %s AND detail ? 'batch_id'",
            (RUN_SOURCE,)).fetchall()}
    margin = timedelta(minutes=5)
    oldest = min(r.started_at for r in live) - margin
    seen = []
    for batch in client.messages.batches.list(limit=100):      # 新的在前，SDK 會一頁一頁往回翻
        if batch.created_at < oldest:
            break
        if batch.id not in known:
            seen.append(batch)
    for row in live:
        start, end = row.started_at - margin, row.started_at + timedelta(seconds=UPLOAD_GRACE_SECONDS)
        matches = [b.id for b in seen if start <= b.created_at <= end and _total(b.request_counts) == row.requests]
        if matches:
            _adopt(row, matches)
            out(f"上次送出時中斷了，不過 Anthropic 有收到（batch {'、'.join(matches)}），接著收，不重送。")
            return "adopted"
        if row.age_seconds < UPLOAD_GRACE_SECONDS:
            minutes = max(1, int(row.age_seconds // 60))
            if row.status == "running":
                out(f"✗ 另一個 classify 在 {minutes} 分鐘前開始送出，可能還在上傳，"
                    f"這次不送。等它結束（最多 {UPLOAD_GRACE_SECONDS // 60} 分鐘）再執行。")
            else:
                # 逾時或 5xx 時，Anthropic 可能還在建立那一批；太早查會查不到，結果重送、付兩次錢。
                out(f"✗ 上次送出在 {minutes} 分鐘前中斷了，Anthropic 那邊可能還在建立那一批，這次不送。"
                    f"等送出後滿 {UPLOAD_GRACE_SECONDS // 60} 分鐘再執行，到時查得到就接著收，查不到才重送。")
            return "wait"
        _update_run(row.id, status="failed", error_type="interrupted" if row.status == "running" else None,
                    detail={"upload": "none"})
    return "clear"


# ---------------------------------------------------------------- 收結果

@dataclass
class Stats:
    results: int = 0
    saved: int = 0
    stale: int = 0
    not_done: Counter = field(default_factory=Counter)      # errored / expired / canceled
    unknown: Counter = field(default_factory=Counter)       # refusal / max_tokens / no_text / invalid_json
    tokens: Counter = field(default_factory=Counter)
    adopted: Counter = field(default_factory=Counter)       # 每個欄位採用了幾筆
    changed_category: int = 0
    rejected_quotes: int = 0
    rows: list = field(default_factory=list)               # 試跑時逐筆列出

    def add_usage(self, usage) -> None:
        if usage is None:
            return
        self.tokens["input"] += getattr(usage, "input_tokens", 0) or 0
        self.tokens["output"] += getattr(usage, "output_tokens", 0) or 0
        self.tokens["cache_read"] += getattr(usage, "cache_read_input_tokens", 0) or 0
        self.tokens["cache_write"] += getattr(usage, "cache_creation_input_tokens", 0) or 0

    @property
    def cost_usd(self) -> float:
        return sum(self.tokens[k] * PRICES[k] for k in PRICES) / 1_000_000

    def public(self) -> dict:
        return {"results": self.results, "saved": self.saved, "stale": self.stale,
                "not_done": dict(self.not_done), "unknown": dict(self.unknown), "tokens": dict(self.tokens),
                "cost_usd": round(self.cost_usd, 4), "adopted": dict(self.adopted),
                "changed_category": self.changed_category, "rejected_quotes": self.rejected_quotes}


_SAVE = """
INSERT INTO place_classifications (place_id, prompt_version, model, content_sha256, output, verified)
VALUES (%s, %s, %s, %s, %s, %s)
ON CONFLICT (place_id, prompt_version) DO UPDATE SET
    model = EXCLUDED.model, content_sha256 = EXCLUDED.content_sha256, output = EXCLUDED.output,
    verified = EXCLUDED.verified, created_at = now()
"""


def collect(client, batch_id: str, *, prompt_version: str, model: str) -> Stats:
    """收一個已經跑完的 batch，驗證引文後寫進 place_classifications。可以重複執行（upsert）。"""
    results = list(client.messages.batches.results(batch_id))
    ids = sorted({int(m[1]) for r in results if (m := _CUSTOM_ID.fullmatch(r.custom_id or ""))})
    with db.connection() as conn:
        rows = conn.execute(f"SELECT {_COLUMNS} FROM places p WHERE p.id = ANY(%s)", (ids,)).fetchall()
    current = {r[0]: _candidate(r) for r in rows}

    stats = Stats(results=len(results))
    to_save = []
    for item in results:
        m = _CUSTOM_ID.fullmatch(item.custom_id or "")
        cand = current.get(int(m[1])) if m else None
        if cand is None or cand.sha[:16] != m[2]:
            stats.stale += 1
            continue
        kind = item.result.type
        if kind != "succeeded":
            stats.not_done[kind] += 1
            continue
        msg = item.result.message
        stats.add_usage(msg.usage)
        text = next((b.text for b in msg.content if b.type == "text"), None)
        output: dict | None = None
        reason = msg.stop_reason if msg.stop_reason in ("refusal", "max_tokens") else ""
        if not reason and text is None:
            reason = "no_text"
        if not reason:
            try:
                output = json.loads(text)
            except json.JSONDecodeError:
                reason = "invalid_json"
        if reason or not isinstance(output, dict):
            reason = reason or "invalid_json"
            stats.unknown[reason] += 1
            to_save.append((cand, {"stop_reason": msg.stop_reason}, {"unknown_reason": reason}))
            continue
        verified = classification.verify(output, cand.document)
        to_save.append((cand, output, verified))
        for key in ("category", "family_place", "setting", "facilities", "ages"):
            if key in verified:
                stats.adopted[key] += 1
        if verified.get("category") not in (None, cand.category):
            stats.changed_category += 1
        stats.rejected_quotes += len(verified.get("rejected", ()))
        stats.rows.append((cand, verified))

    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.executemany(_SAVE, [(c.id, prompt_version, model, c.sha, Jsonb(out), Jsonb(ver))
                                    for c, out, ver in to_save])
    stats.saved = len(to_save)
    return stats


def _wait(client, batch_id: str, *, wait_minutes: float, poll_seconds: float, out) -> object | None:
    """等 batch 跑完；超過 wait_minutes 就回 None（batch 照樣在跑，下次再收）。"""
    started = time.monotonic()
    deadline = started + wait_minutes * 60
    next_report = started + REPORT_EVERY_SECONDS
    while True:
        batch = client.messages.batches.retrieve(batch_id)
        if batch.processing_status == "ended":
            return batch
        now = time.monotonic()
        if now >= deadline:
            return None
        if now >= next_report:
            out(f"…還在跑（已經等了 {int((now - started) // 60)} 分鐘）")
            next_report = now + REPORT_EVERY_SECONDS
        time.sleep(poll_seconds)


NAME_SHOWN_CHARS = 30


def _display_name(name: str) -> str:
    """印在報表上的地點名稱。★ 名稱來自開放資料，誰都能寫進去；報表會被人和 agent 讀到，所以拿掉
    控制、格式和私用區字元（改游標、隱藏文字用的），並截短，讓藏在名稱裡的長篇指令印不出來。"""
    cleaned = "".join(" " if ch.isspace() else ch for ch in name
                      if ch.isspace() or unicodedata.category(ch)[0] != "C")
    cleaned = " ".join(cleaned.split())
    return cleaned if len(cleaned) <= NAME_SHOWN_CHARS else cleaned[:NAME_SHOWN_CHARS] + "…"


def _labels(cand: Candidate, verified: dict) -> str:
    parts = [cand.category + (f" → {verified['category']}" if verified.get("category") not in (None, cand.category)
                              else "")]
    if "family_place" in verified:
        parts.append("出遊地點" if verified["family_place"] else "不是出遊地點")
    if "setting" in verified:
        parts.append(verified["setting"])
    if verified.get("facilities"):
        parts.append("設施 " + ",".join(verified["facilities"]))
    if verified.get("ages"):
        a = verified["ages"]
        parts.append(f"年齡 {a['min_months']} 個月以上" if a["max_months"] >= age_rules.VENUE_AGE_NO_MAX
                     else f"年齡 {a['min_months']}–{a['max_months']} 個月")
    if verified.get("rejected"):
        parts.append(f"丟掉 {len(verified['rejected'])} 個對不上的引文")
    return "｜".join(parts)


def report(stats: Stats, out) -> None:
    out(f"收到 {stats.results} 筆，寫入 {stats.saved} 筆。")
    if stats.not_done:
        out("沒做完（下次會重送）：" + "、".join(f"{k} {v}" for k, v in stats.not_done.items()))
    if stats.unknown:
        out("記成不知道（不重送）：" + "、".join(f"{k} {v}" for k, v in stats.unknown.items()))
    if stats.stale:
        out(f"原文在送出後變了，丟掉 {stats.stale} 筆（下次照新的原文重送）")
    out("採用：" + "、".join(f"{k} {v}" for k, v in stats.adopted.items()) +
        f"；換了類別 {stats.changed_category} 筆；對不上原文而丟掉的引文 {stats.rejected_quotes} 個")
    t = stats.tokens
    out(f"用量：輸入 {t['input']:,}、快取讀取 {t['cache_read']:,}、快取寫入 {t['cache_write']:,}、"
        f"輸出 {t['output']:,} token，約 US${stats.cost_usd:.4f}（Batch 價格估計，以帳單為準）")
    if 0 < len(stats.rows) <= 100:
        for cand, verified in stats.rows:
            out(f"  {cand.id} {_display_name(cand.name)}：{_labels(cand, verified)}")


# ---------------------------------------------------------------- 進入點

def _estimate(cands: list[Candidate], out) -> None:
    chars = sum(len(c.document) for c in cands)
    tokens_in = len(cands) * ESTIMATE["system"] + chars * ESTIMATE["per_char"]
    tokens_out = len(cands) * ESTIMATE["output"]
    cost = (tokens_in * PRICES["input"] + tokens_out * PRICES["output"]) / 1_000_000
    by_source = Counter(c.source for c in cands)
    out(f"要分類 {len(cands)} 筆（" + "、".join(f"{k} {v}" for k, v in sorted(by_source.items())) +
        f"），原文共 {chars:,} 字。")
    out(f"粗估：輸入約 {tokens_in / 1e6:.1f}M token、輸出約 {tokens_out / 1e6:.1f}M token，"
        f"約 US${cost:.2f}（Batch 價格）。試跑之後以實際用量為準。")


def run(*, limit: int | None = None, dry_run: bool = False, wait_minutes: float = 120,
        poll_seconds: float = POLL_SECONDS, client=None, out: Callable[[str], None] = print) -> int:
    """回傳值：0 完成（或沒事可做）、1 沒送出、2 送出了但還沒跑完（下次再收）。"""
    with db.connection() as conn:
        pending = _pending(conn)
        unsettled = _unsettled(conn) if pending is None else []
        cands = candidates(conn) if pending is None or dry_run else []
    cfg = config.get()

    if dry_run:
        if pending:
            out(f"有一批還沒收的 batch（{pending[1]}），下次執行會先收它。")
        if unsettled:
            out(f"有 {len(unsettled)} 次送出時中斷、不確定 Anthropic 有沒有收到：正式執行時會先到 Anthropic 查，"
                "有收到就接著收，不會重送。")
        chosen = spread(cands, limit) if limit else cands
        _estimate(chosen, out)
        mismatched = sum(1 for c in cands if c.sha != c.stored_sha)
        if mismatched:
            out(f"注意：{mismatched} 筆的 content_sha256 跟原文對不上，要先重新匯入（cli all --force）。")
        out(f"憑證：{credential_source(cfg)}。")
        return 0

    client = client or make_client(cfg)
    adopted = False
    if pending is None and unsettled:
        settled = _settle(client, unsettled, out)
        if settled == "wait":
            return 1
        if settled == "adopted":
            adopted = True
            with db.connection() as conn:
                pending = _pending(conn)
    if pending:
        run_id, batch_id, detail = pending
        if not adopted:
            out(f"上次送出的 batch {batch_id} 還沒收，先接著收這一批。")
    else:
        mismatched = [c for c in cands if c.sha != c.stored_sha]
        if mismatched:
            out(f"✗ {len(mismatched)} 筆地點的 content_sha256 跟現在的原文對不上：分類結果存了也套不上去。"
                "請先重新匯入（cli all --force）再分類。")
            return 1
        chosen = spread(cands, limit) if limit else cands
        if not chosen:
            out("沒有要分類的地點：全部都用目前的提示版本分類過，而且原文沒變。")
            return 0
        detail = {"prompt_version": classification.PROMPT_VERSION, "model": classification.MODEL,
                  "requests": len(chosen), "pilot": bool(limit)}
        run_id = _start_run(detail)
        if run_id is None:
            out("✗ 另一個 classify 正在送出、或還有沒收完的 batch，這次不送（同樣的地點不付兩次錢）。"
                "等它結束再執行。")
            return 1
        out(f"憑證：{credential_source(cfg, client)}。費用記在這個憑證的帳號上。")
        try:
            # 不讓 SDK 自動重試（見檔案開頭）：重試可能多建一批、付兩次錢。
            batch = client.with_options(timeout=UPLOAD_TIMEOUT_SECONDS, max_retries=0).messages.batches.create(
                requests=[request_for(c) for c in chosen])
        except BaseException as exc:  # 連 Ctrl+C 也要記下來，下次才知道要先去查
            upload = "rejected" if _rejected(exc) else "unknown"
            _update_run(run_id, status="failed", error_type=type(exc).__name__, rows_in=len(chosen),
                        detail={"upload": upload})
            if upload == "unknown":
                out("送出時中斷了，不確定 Anthropic 有沒有收到。下次執行會先到 Anthropic 查：有收到就接著收，"
                    "不會重送。")
            raise
        batch_id = batch.id
        # 上傳太久時，別的 classify 可能已經把這筆標成失敗；有了 batch_id 就改回 running，下次才收得到。
        _update_run(run_id, status="running", rows_in=len(chosen), detail={"batch_id": batch_id})
        out(f"已送出 {len(chosen)} 筆（batch {batch_id}）。通常一小時內跑完，最多 24 小時。")

    try:
        batch = _wait(client, batch_id, wait_minutes=wait_minutes, poll_seconds=poll_seconds, out=out)
    except Exception as exc:
        if type(exc).__name__ == "NotFoundError":
            # 換了帳號或 workspace，這批永遠收不到了：標成失敗，下次重新送。
            _update_run(run_id, status="failed", error_type="NotFoundError")
        raise
    if batch is None:
        out(f"batch {batch_id} 在 {wait_minutes:g} 分鐘內還沒跑完。之後再執行同一個指令，會接著收這一批。")
        return 2
    try:
        if _results_gone(batch):
            raise LookupError("results expired")
        stats = collect(client, batch_id,
                        prompt_version=detail.get("prompt_version", classification.PROMPT_VERSION),
                        model=detail.get("model", classification.MODEL))
    except Exception as exc:
        if isinstance(exc, LookupError) or _results_unavailable(exc):
            # 結果過了保存期限：這一批永遠收不到了。標成失敗，不然它一直是 running，之後每次都卡在這裡。
            _update_run(run_id, status="failed", error_type="expired", detail={"upload": "expired"})
            out(f"✗ batch {batch_id} 的結果已經過了 Anthropic 的保存期限（{RESULTS_KEPT_DAYS} 天），收不回來了。"
                "已經標成失敗，再執行一次會重新送出。")
            return 1
        raise
    _update_run(run_id, status="ok", rows_in=stats.results, rows_upserted=stats.saved, detail=stats.public())
    report(stats, out)
    return 0
