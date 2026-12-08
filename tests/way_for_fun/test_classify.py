"""LLM 離線分類的 CLI（importers/classify.py）與快取怎麼套用分類結果（cache.py）。

Claude 換成假的 client（只有 messages.batches 的 create／list／retrieve／results 和 with_options），
不連網路。真的 SDK 送出的請求長什麼樣子，見 test_classify_wire.py。都要測試資料庫（TEST_DATABASE_URL）。
"""

from __future__ import annotations

import dataclasses
import json
import threading
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from psycopg.types.json import Jsonb

from apps.way_for_fun import categories
from apps.way_for_fun import classification as cl
from apps.way_for_fun.importers import classify

ZOO_TEXT = "園區有哺乳室與尿布台，提供嬰兒車租借。"


# ---------------------------------------------------------------- 假的 Claude

def _usage(inp=1000, out=200, cache_read=0, cache_write=0):
    return SimpleNamespace(input_tokens=inp, output_tokens=out, cache_read_input_tokens=cache_read,
                           cache_creation_input_tokens=cache_write)


def succeeded(output=None, *, text=None, stop_reason="end_turn"):
    """成功的一筆：先一個思考的 block，再一個文字 block（output 是 dict 就轉成 JSON）。"""
    content = [SimpleNamespace(type="thinking", thinking="")]
    if output is not None or text is not None:
        content.append(SimpleNamespace(type="text", text=text if text is not None else json.dumps(output)))
    return SimpleNamespace(type="succeeded",
                           message=SimpleNamespace(content=content, stop_reason=stop_reason, usage=_usage()))


def not_done(kind):
    return SimpleNamespace(type=kind)


class FakeBatches:
    def __init__(self, respond):
        self.respond = respond   # (地點 id, params) -> 一筆結果
        self.created = []        # 每一次 create 的 requests
        self.server = []         # Anthropic 那邊有的 batch（list 列得出來的），舊的在前
        self.statuses = ["ended"]
        self.retrieve_error = None
        self.lost_response = None   # 設了就是：Anthropic 收下了，回應卻沒回來（create 丟這個例外）
        self.listed = 0

    def create(self, *, requests):
        self.created.append(requests)
        batch = SimpleNamespace(
            id=f"msgbatch_{len(self.created)}", processing_status="in_progress",
            created_at=datetime.now(timezone.utc),
            request_counts=SimpleNamespace(processing=len(requests), succeeded=0, errored=0, canceled=0,
                                           expired=0))
        self.server.append(batch)
        if self.lost_response:
            raise self.lost_response
        return batch

    def list(self, *, limit=20):
        self.listed += 1
        return list(reversed(self.server))

    def retrieve(self, batch_id):
        if self.retrieve_error:
            raise self.retrieve_error
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return SimpleNamespace(id=batch_id, processing_status=status)

    def results(self, batch_id):
        for r in self.created[int(batch_id.rsplit("_", 1)[1]) - 1]:
            place_id = int(r["custom_id"].split("-")[1])
            yield SimpleNamespace(custom_id=r["custom_id"], result=self.respond(place_id, r["params"]))


class FakeClient:
    def __init__(self, respond):
        self.messages = SimpleNamespace(batches=FakeBatches(respond))
        self.options = []

    def with_options(self, **kwargs):
        self.options.append(kwargs)
        return self


def output_for(name, category="zoo", **overrides):
    out = {
        "category": {"value": category, "quote": name},
        "family_place": {"value": "yes", "quote": name},
        "setting": {"value": "unknown", "quote": ""},
        "facilities": [],
        "ages": {"kind": "none", "min_number": "", "min_unit": "", "max_number": "", "max_unit": "",
                 "max_exclusive": False, "quote": ""},
        "confidence": "high",
    }
    out.update(overrides)
    return out


# ---------------------------------------------------------------- 資料庫

def _insert(cur, source_id, name, *, source="tourism", category="other", description="", facts=None,
            active=True, family=None, sha=None) -> int:
    facts = facts or {}
    sha = cl.content_sha256(name, description, facts) if sha is None else sha
    cur.execute(
        """INSERT INTO places (source, source_id, name, lat, lng, category, setting, family_place, facts,
                               description, content_sha256, active)
           VALUES (%s, %s, %s, 25.03, 121.56, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
        (source, source_id, name, category, categories.CATEGORIES[category].setting, family, Jsonb(facts),
         description, sha, active))
    return cur.fetchone()[0]


def _places(**named) -> dict[str, int]:
    """_places(甲={...}, 乙={...}) → {"甲": id, "乙": id}。"""
    from apps.way_for_fun import db

    ids = {}
    with db.connection() as conn:
        with conn.cursor() as cur:
            for i, (name, kwargs) in enumerate(named.items()):
                ids[name] = _insert(cur, f"s{i}", name, **kwargs)
    return ids


def _sql(query, params=()):
    from apps.way_for_fun import db

    with db.connection() as conn:
        return conn.execute(query, params).fetchall()


def _run(client=None, **kwargs):
    lines = []
    rc = classify.run(client=client, out=lines.append, poll_seconds=0, **kwargs)
    return rc, lines


def _candidate_names():
    from apps.way_for_fun import db

    with db.connection() as conn:
        return sorted(c.name for c in classify.candidates(conn))


# ---------------------------------------------------------------- 挑選與試跑

def _cand(i, category):
    return classify.Candidate(i, "tourism", f"地點{i}", category, "", "0" * 64, "0" * 64)


def test_pilot_takes_some_other_first_then_takes_turns_between_categories():
    cands = ([_cand(i, "other") for i in range(10)] + [_cand(100 + i, "park") for i in range(5)]
             + [_cand(200 + i, "museum") for i in range(3)] + [_cand(300, "zoo")])
    picked = classify.spread(cands, 10)
    by_category = [c.category for c in picked]
    assert by_category.count("other") == 4                                   # 四成
    assert sorted(by_category.count(k) for k in ("park", "museum", "zoo")) == [1, 2, 3]
    assert [c.id for c in picked] == sorted(c.id for c in picked)
    assert len(classify.spread(cands, 100)) == len(cands)


def test_dry_run_counts_and_estimates_without_calling_the_api(db_config, monkeypatch):
    monkeypatch.setattr(classify, "make_client", lambda *a, **k: pytest.fail("dry run must not make a client"))
    _places(公園甲={}, 步道乙={"category": "park"}, 博物館丙={"source": "museum", "category": "museum"},
            親子館丁={"source": "parent_child", "category": "parent_child_center"},
            停業的戊={"active": False},
            車站己={"family": False})                                         # 規則已經確定不是出遊地點
    rc, lines = _run(dry_run=True)
    assert rc == 0
    assert lines[0].startswith("要分類 3 筆（museum 1、tourism 2）")
    assert "US$" in lines[1]


def test_imports_from_older_code_must_be_redone_before_sending(db_config):
    _places(公園甲={}, 公園乙={"sha": "computed-by-an-older-importer"})
    fake = FakeClient(lambda *_: pytest.fail("nothing may be sent"))
    rc, lines = _run(fake)
    assert rc == 1 and fake.messages.batches.created == []
    assert "cli all --force" in lines[-1]
    _, dry = _run(dry_run=True)
    assert any("1 筆的 content_sha256 跟原文對不上" in line for line in dry)


# ---------------------------------------------------------------- 送出與收回

def test_each_place_is_sent_once_and_what_is_verified_is_saved(db_config):
    ids = _places(
        動物園={"description": ZOO_TEXT}, 拒答={}, 太長={}, 出錯={}, 過期={}, 壞掉的JSON={}, 沒有文字={},
    )
    names = {v: k for k, v in ids.items()}
    facilities = [{"key": "nursing_room", "quote": "哺乳室"}, {"key": "toilet", "quote": "廁所"}]

    def respond(place_id, params):
        name = names[place_id]
        return {
            "動物園": lambda: succeeded(output_for("動物園", facilities=facilities)),
            "拒答": lambda: succeeded(stop_reason="refusal"),
            "太長": lambda: succeeded(text='{"category": ', stop_reason="max_tokens"),
            "出錯": lambda: not_done("errored"),
            "過期": lambda: not_done("expired"),
            "壞掉的JSON": lambda: succeeded(text="不是 JSON"),
            "沒有文字": lambda: succeeded(),
        }[name]()

    fake = FakeClient(respond)
    rc, lines = _run(fake)
    assert rc == 0

    requests = fake.messages.batches.created[0]
    assert len(requests) == 7 and len(fake.messages.batches.created) == 1
    zoo = next(r for r in requests if r["custom_id"].startswith(f"place-{ids['動物園']}-"))
    doc = cl.document("動物園", ZOO_TEXT, {})
    assert zoo["custom_id"] == f"place-{ids['動物園']}-{cl.document_sha256(doc)[:16]}"
    params = zoo["params"]
    # Haiku 5.5 不收 temperature、top_p、top_k，也不能預填回覆；思考用預設的，深度用 effort。
    assert set(params) == {"model", "max_tokens", "system", "output_config", "messages"}
    assert params["model"] == "claude-haiku-5-5" and params["max_tokens"] == classify.MAX_TOKENS
    assert params["system"] == [{"type": "text", "text": cl.SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}]
    assert params["output_config"] == {"effort": "low", "format": {"type": "json_schema", "schema": cl.SCHEMA}}
    assert params["messages"] == [{"role": "user", "content": doc}]
    # 送出 batch 不讓 SDK 重試：API 沒有冪等鍵，重試可能多建一批、付兩次錢。
    assert fake.options == [{"timeout": classify.UPLOAD_TIMEOUT_SECONDS, "max_retries": 0}]

    saved = {names[pid]: (verified, sha) for pid, verified, sha in _sql(
        "SELECT place_id, verified, content_sha256 FROM place_classifications")}
    assert sorted(saved) == ["動物園", "壞掉的JSON", "太長", "拒答", "沒有文字"]
    assert saved["動物園"][0] == {"category": "zoo", "family_place": True, "facilities": ["nursing_room"],
                                 "confidence": "high", "rejected": [
                                     {"field": "facilities", "value": "toilet", "quote": "廁所"}]}
    assert saved["動物園"][1] == cl.document_sha256(doc)
    assert saved["拒答"][0] == {"unknown_reason": "refusal"}
    assert saved["太長"][0] == {"unknown_reason": "max_tokens"}
    assert saved["壞掉的JSON"][0] == {"unknown_reason": "invalid_json"}
    assert saved["沒有文字"][0] == {"unknown_reason": "no_text"}

    (status, rows_in, rows_upserted, detail), = _sql(
        "SELECT status, rows_in, rows_upserted, detail FROM import_runs WHERE source = 'classify'")
    assert (status, rows_in, rows_upserted) == ("ok", 7, 5)
    assert detail["batch_id"] == "msgbatch_1" and detail["requests"] == 7
    assert detail["not_done"] == {"errored": 1, "expired": 1}
    assert detail["unknown"] == {"refusal": 1, "max_tokens": 1, "invalid_json": 1, "no_text": 1}
    assert detail["tokens"]["input"] == 5000 and detail["cost_usd"] > 0
    assert any("動物園：other → zoo" in line for line in lines)

    # 沒做完的（errored、expired）下次重送；拒答、截斷的記成不知道，不重送。
    assert _candidate_names() == ["出錯", "過期"]
    rc, _ = _run(fake)
    assert rc == 0 and len(fake.messages.batches.created[1]) == 2


def test_nothing_to_do_sends_nothing(db_config):
    fake = FakeClient(lambda *_: pytest.fail("nothing may be sent"))
    rc, lines = _run(fake)
    assert rc == 0 and fake.messages.batches.created == []
    assert lines == ["沒有要分類的地點：全部都用目前的提示版本分類過，而且原文沒變。"]


def test_an_unfinished_batch_is_collected_next_time_instead_of_sent_again(db_config):
    _places(公園甲={}, 公園乙={})
    fake = FakeClient(lambda pid, params: succeeded(output_for(params["messages"][0]["content"][3:6], "park")))
    fake.messages.batches.statuses = ["in_progress"]
    rc, lines = _run(fake, wait_minutes=0)
    assert rc == 2 and "會接著收這一批" in lines[-1]
    assert _sql("SELECT status, detail ->> 'batch_id' FROM import_runs") == [("running", "msgbatch_1")]
    assert _sql("SELECT count(*) FROM place_classifications") == [(0,)]

    fake.messages.batches.statuses = ["ended"]
    rc, lines = _run(fake)
    assert rc == 0 and len(fake.messages.batches.created) == 1          # 沒有重送（重送就是再付一次錢）
    assert lines[0].startswith("上次送出的 batch msgbatch_1 還沒收")
    assert _sql("SELECT status FROM import_runs") == [("ok",)]
    assert _sql("SELECT count(*) FROM place_classifications") == [(2,)]


def test_a_result_for_text_that_changed_meanwhile_is_dropped_and_sent_again(db_config):
    ids = _places(公園甲={}, 公園乙={})
    fake = FakeClient(lambda pid, params: succeeded(output_for("公園甲", "park")))
    fake.messages.batches.statuses = ["in_progress"]
    assert _run(fake, wait_minutes=0)[0] == 2

    # 收回之前重新匯入過：原文變了，雜湊跟著變。
    new_sha = cl.content_sha256("公園甲", "新的介紹", {})
    _sql("UPDATE places SET description = '新的介紹', content_sha256 = %s WHERE id = %s RETURNING id",
         (new_sha, ids["公園甲"]))
    fake.messages.batches.statuses = ["ended"]
    rc, lines = _run(fake)
    assert rc == 0
    assert any("丟掉 1 筆" in line for line in lines)
    assert _sql("SELECT place_id FROM place_classifications") == [(ids["公園乙"],)]
    assert _candidate_names() == ["公園甲"]


class NotFoundError(Exception):
    """跟 anthropic.NotFoundError 同名：classify 只看例外的名稱，不 import anthropic。"""


def test_a_batch_the_api_no_longer_knows_is_marked_failed_and_sent_again_next_time(db_config):
    _places(公園甲={})
    fake = FakeClient(lambda pid, params: succeeded(output_for("公園甲", "park")))
    fake.messages.batches.retrieve_error = NotFoundError("no such batch")
    with pytest.raises(NotFoundError):
        _run(fake)
    assert _sql("SELECT status, error_type FROM import_runs") == [("failed", "NotFoundError")]

    fake.messages.batches.retrieve_error = None
    assert _run(fake)[0] == 0
    assert len(fake.messages.batches.created) == 2


def _park_client():
    """每一筆都回「公園」的假 Claude（文件的第一行是「名稱：xxx」，名稱拿來當引文）。"""
    return FakeClient(lambda pid, params: succeeded(output_for(
        params["messages"][0]["content"].splitlines()[0].removeprefix("名稱："), "park")))


def test_an_upload_that_never_reached_anthropic_is_recorded_and_sent_again(db_config):
    _places(公園甲={})
    fake = _park_client()

    def broken(**_):
        raise ConnectionError("network is down")

    fake.messages.batches.create = broken
    with pytest.raises(ConnectionError):
        _run(fake)
    assert _sql("SELECT status, error_type, rows_in, detail ->> 'upload' FROM import_runs") == [
        ("failed", "ConnectionError", 1, "unknown")]
    assert _candidate_names() == ["公園甲"]

    # 馬上再跑：Anthropic 可能還在建立那一批，查不到也先不送。
    del fake.messages.batches.create
    rc, lines = _run(fake)
    assert rc == 1 and fake.messages.batches.created == [] and fake.messages.batches.listed == 1
    assert any("可能還在建立" in line for line in lines)
    assert _sql("SELECT status, detail ->> 'upload' FROM import_runs") == [("failed", "unknown")]

    # 過了等待時間再跑：那邊還是沒有，才重送。
    _sql("UPDATE import_runs SET started_at = now() - interval '1 hour' RETURNING id")
    rc, _ = _run(fake)
    assert rc == 0 and len(fake.messages.batches.created) == 1 and fake.messages.batches.listed == 2
    assert sorted(_sql("SELECT status, error_type, detail ->> 'upload' FROM import_runs")) == [
        ("failed", "ConnectionError", "none"), ("ok", "", None)]


def test_an_upload_that_reached_anthropic_before_the_connection_dropped_is_collected_not_sent_again(db_config):
    _places(公園甲={}, 公園乙={})
    fake = _park_client()
    fake.messages.batches.lost_response = ConnectionError("connection reset after the upload")
    with pytest.raises(ConnectionError):
        _run(fake)
    assert _sql("SELECT status, detail ->> 'upload' FROM import_runs") == [("failed", "unknown")]

    fake.messages.batches.lost_response = None
    rc, lines = _run(fake)
    assert rc == 0 and len(fake.messages.batches.created) == 1          # 沒有重送（重送就是再付一次錢）
    assert any("Anthropic 有收到（batch msgbatch_1）" in line for line in lines)
    assert _sql("SELECT status, detail ->> 'batch_id', detail ->> 'upload' FROM import_runs") == [
        ("ok", "msgbatch_1", "found")]
    assert _sql("SELECT count(*) FROM place_classifications") == [(2,)]
    assert _candidate_names() == []


def test_ctrl_c_while_uploading_counts_as_not_knowing_whether_it_arrived(db_config):
    _places(公園甲={})
    fake = _park_client()
    fake.messages.batches.lost_response = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        _run(fake)
    assert _sql("SELECT status, error_type, detail ->> 'upload' FROM import_runs") == [
        ("failed", "KeyboardInterrupt", "unknown")]
    fake.messages.batches.lost_response = None
    assert _run(fake)[0] == 0 and len(fake.messages.batches.created) == 1


class BadRequestError(Exception):
    """跟 anthropic.BadRequestError 一樣帶 status_code：Anthropic 回了 4xx，確定沒有建立 batch。"""
    status_code = 400


def test_a_rejected_upload_is_sent_again_without_asking_anthropic_first(db_config):
    _places(公園甲={})
    fake = _park_client()

    def rejected(**_):
        raise BadRequestError("invalid request")

    fake.messages.batches.create = rejected
    with pytest.raises(BadRequestError):
        _run(fake)
    assert _sql("SELECT detail ->> 'upload' FROM import_runs") == [("rejected",)]
    del fake.messages.batches.create
    assert _run(fake)[0] == 0
    assert fake.messages.batches.listed == 0 and len(fake.messages.batches.created) == 1


def test_while_another_classify_is_uploading_nothing_is_sent(db_config):
    _places(公園甲={})
    _sql("INSERT INTO import_runs (source, detail) VALUES ('classify', '{\"requests\": 1}') RETURNING id")
    fake = _park_client()
    rc, lines = _run(fake)
    assert rc == 1 and fake.messages.batches.created == []
    assert "另一個 classify" in lines[-1]

    # 過了上傳的時限還沒下文，Anthropic 那邊也沒有：確定是中斷了，這次照常送。
    _sql("UPDATE import_runs SET started_at = now() - interval '1 hour' RETURNING id")
    assert _run(fake)[0] == 0 and len(fake.messages.batches.created) == 1
    assert sorted(_sql("SELECT status, error_type, detail ->> 'upload' FROM import_runs")) == [
        ("failed", "interrupted", "none"), ("ok", "", None)]


def test_two_batches_found_for_one_interrupted_upload_are_both_collected(db_config):
    _places(公園甲={})
    fake = _park_client()
    fake.messages.batches.lost_response = ConnectionError("connection reset after the upload")
    with pytest.raises(ConnectionError):
        _run(fake)
    # 照理不會發生（送出不重試）：Anthropic 那邊有兩批一樣的。兩批的錢都付了，都要收，不能卡住。
    fake.messages.batches.lost_response = None
    fake.messages.batches.create(requests=fake.messages.batches.created[0])
    assert _run(fake)[0] == 0
    assert _run(fake)[0] == 0
    assert len(fake.messages.batches.created) == 2                     # 沒有再送第三批
    assert sorted(_sql("SELECT status, detail ->> 'batch_id' FROM import_runs")) == [
        ("ok", "msgbatch_1"), ("ok", "msgbatch_2")]
    rc, lines = _run(fake)
    assert rc == 0 and lines == ["沒有要分類的地點：全部都用目前的提示版本分類過，而且原文沒變。"]


def test_a_send_registered_by_another_classify_at_the_same_moment_is_seen(db_config):
    """兩個 classify 同時要送：後面那個要等前面那個登記完，然後看到它、不送。"""
    from apps.way_for_fun import db

    got = []
    with db.connection() as conn:              # 另一個 classify：拿了鎖、登記了，還沒提交
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s::text))", (classify.LOCK_KEY,))
        conn.execute("INSERT INTO import_runs (source, detail) VALUES ('classify', '{}')")
        thread = threading.Thread(target=lambda: got.append(classify._start_run({"requests": 1})))
        thread.start()
        thread.join(0.5)
        assert thread.is_alive()               # 在等鎖
    thread.join(10)
    assert got == [None]
    assert _sql("SELECT count(*) FROM import_runs") == [(1,)]


def test_the_credential_that_gets_billed_is_named(db_config):
    """照 SDK 實際選到的憑證回答（真的 SDK 怎麼選，見 test_classify_wire.py）。"""
    cfg = db_config
    with_dotenv_key = dataclasses.replace(cfg, anthropic_api_key="key-from-dotenv")
    assert classify.credential_source(with_dotenv_key) == "router-backend/.env 的 WAY_FOR_FUN__ANTHROPIC_API_KEY"

    def sdk(api_key=None, auth_token=None, credentials=None):
        return SimpleNamespace(api_key=api_key, auth_token=auth_token, credentials=credentials)

    assert classify.credential_source(cfg, sdk(api_key="k")).startswith("shell 的環境變數 ANTHROPIC_API_KEY")
    assert classify.credential_source(cfg, sdk(auth_token="t")).startswith("shell 的環境變數 ANTHROPIC_AUTH_TOKEN")
    assert classify.credential_source(cfg, sdk(credentials=object())).startswith("`ant auth login` 的登入")
    assert classify.credential_source(cfg, sdk()).startswith("找不到任何憑證")

    _places(公園甲={})
    _, lines = _run(dry_run=True)                  # 試算不建 client：只說 .env 有沒有設，送出前再印實際的
    assert lines[-1].startswith("憑證：交給 SDK 找")


# ---------------------------------------------------------------- 快取套用分類結果

def _classify(place_id, verified, sha, *, version=cl.PROMPT_VERSION):
    _sql("""INSERT INTO place_classifications (place_id, prompt_version, model, content_sha256, output, verified)
            VALUES (%s, %s, %s, %s, '{}', %s) RETURNING place_id""",
         (place_id, version, cl.MODEL, sha, Jsonb(verified)))


def test_the_cache_applies_classifications_for_unchanged_text_only(db_config):
    from apps.way_for_fun import cache

    ids = _places(改成博物館={"facts": {"facilities": ["toilet"]}}, 不是出遊地點={}, 原文改過={},
                  規則說不是={"family": False}, 沒分類={"category": "park"})
    sha = {name: cl.content_sha256(name, "", {"facilities": ["toilet"]} if name == "改成博物館" else {})
           for name in ids}
    _classify(ids["改成博物館"], {"category": "museum", "facilities": ["nursing_room"], "confidence": "high"},
              sha["改成博物館"])
    _classify(ids["不是出遊地點"], {"family_place": False, "confidence": "high"}, sha["不是出遊地點"])
    _classify(ids["原文改過"], {"category": "museum", "confidence": "high"}, "an-older-text")
    # 規則確定不是出遊地點的（觀光署的交通場站、溫泉），模型說是也不放回來。
    _classify(ids["規則說不是"], {"family_place": True, "category": "museum", "confidence": "high"},
              sha["規則說不是"])

    snap = cache.public.reload()
    by_name = {p.name: p for p in snap["places"]}
    assert sorted(by_name) == ["原文改過", "改成博物館", "沒分類"]
    museum = by_name["改成博物館"]
    assert (museum.category, museum.setting) == ("museum", categories.CATEGORIES["museum"].setting)
    assert list(museum.facts["facilities"]) == ["nursing_room", "toilet"]
    assert by_name["原文改過"].category == "other"
    assert by_name["沒分類"].category == "park"


def test_the_cache_uses_the_newest_classification(db_config):
    from apps.way_for_fun import cache

    ids = _places(公園甲={})
    sha = cl.content_sha256("公園甲", "", {})
    _classify(ids["公園甲"], {"category": "museum", "confidence": "high"}, sha, version="2026-01-01")
    _sql("UPDATE place_classifications SET created_at = now() - interval '1 day' RETURNING place_id")
    _classify(ids["公園甲"], {"category": "zoo", "confidence": "high"}, sha)
    (place,) = cache.public.reload()["places"]
    assert place.category == "zoo"


def test_an_unknown_result_does_not_hide_an_earlier_good_classification_of_the_same_text(db_config):
    from apps.way_for_fun import cache

    ids = _places(公園甲={})
    sha = cl.content_sha256("公園甲", "", {})
    _classify(ids["公園甲"], {"category": "zoo", "confidence": "high"}, sha, version="2026-01-01")
    _sql("UPDATE place_classifications SET created_at = now() - interval '1 day' RETURNING place_id")
    _classify(ids["公園甲"], {"unknown_reason": "refusal"}, sha)       # 新版提示這次被拒答
    (place,) = cache.public.reload()["places"]
    assert place.category == "zoo"


def test_a_pending_batch_whose_results_expired_is_marked_failed_instead_of_blocking_every_run(db_config):
    _places(公園甲={})
    fake = _park_client()
    fake.messages.batches.statuses = ["in_progress"]
    assert _run(fake, wait_minutes=0)[0] == 2

    # 一個多月後才回來收：batch 還查得到，結果已經被刪了。
    fake.messages.batches.statuses = ["ended"]

    def gone(batch_id):
        raise type("NotFoundError", (Exception,), {"status_code": 404})("results not found")

    fake.messages.batches.results = gone
    rc, lines = _run(fake)
    assert rc == 1 and "保存期限" in lines[-1]
    assert _sql("SELECT status, error_type, detail ->> 'upload' FROM import_runs") == [("failed", "expired", "expired")]

    # 不再卡住：下一次照常重新送出。
    del fake.messages.batches.results
    assert _run(fake)[0] == 0 and len(fake.messages.batches.created) == 2


def test_a_batch_created_after_its_row_was_given_up_on_is_still_collected(db_config):
    """上傳超過等待時間，別的 classify 把這筆標成失敗；之後 create 才回來，這一批照樣要收得到。"""
    _places(公園甲={})
    fake = _park_client()
    real_create = fake.messages.batches.create

    def slow_create(**kwargs):
        _sql("UPDATE import_runs SET status = 'failed', finished_at = now(), "
             "detail = detail || '{\"upload\": \"none\"}' RETURNING id")
        return real_create(**kwargs)

    fake.messages.batches.create = slow_create
    fake.messages.batches.statuses = ["in_progress"]
    assert _run(fake, wait_minutes=0)[0] == 2
    assert _sql("SELECT status, finished_at IS NULL, detail ->> 'batch_id' FROM import_runs") == [
        ("running", True, "msgbatch_1")]
    fake.messages.batches.statuses = ["ended"]
    del fake.messages.batches.create
    assert _run(fake)[0] == 0 and len(fake.messages.batches.created) == 1
    assert _sql("SELECT count(*) FROM place_classifications") == [(1,)]
