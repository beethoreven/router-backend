"""意見回饋。"""

from __future__ import annotations

import base64
import dataclasses
import gzip
import json
import uuid

import pytest

from apps.mama_fufood import config
from tests.mama_fufood.conftest import admin_headers, pass_headers



def _feedback(kind="suggestion", attachment=None, **extra):
    body = {
        "id": str(uuid.uuid4()),
        "kind": kind,
        "description": "月曆可以放大一點嗎",
        "device_time": "2026-10-23T16:30:00+08:00",
        "install_id": str(uuid.uuid4()),
        "app_version": "1.0.0",
        "build_number": "1000",
        "device_model": "SM-G991B",
        "os_version": "Android 14 (API 34)",
        "snapshot": {"babies": 1, "records": 12},
        "attachment": attachment,
    }
    body.update(extra)
    return body


def _attachment(data: dict) -> str:
    return base64.b64encode(gzip.compress(json.dumps(data).encode())).decode()


def test_submit_and_duplicate(client, db):
    body = _feedback()
    resp = client.post("/api/v1/feedback", json=body, headers=pass_headers())
    assert resp.status_code == 201, resp.get_json()
    assert resp.get_json()["status"] == "received"
    again = client.post("/api/v1/feedback", json=body, headers=pass_headers())
    assert again.status_code == 200 and again.get_json()["status"] == "duplicate"
    # 別人拿同一個編號送:不行。
    assert client.post("/api/v1/feedback", json=body, headers=pass_headers("x", "x@example.com")).status_code == 409


def test_three_per_day_and_duplicates_do_not_count(client, db):
    first = _feedback()
    client.post("/api/v1/feedback", json=first, headers=pass_headers())
    client.post("/api/v1/feedback", json=first, headers=pass_headers())
    for _ in range(config.get().feedback_daily_limit - 1):
        assert client.post("/api/v1/feedback", json=_feedback(), headers=pass_headers()).status_code == 201
    resp = client.post("/api/v1/feedback", json=_feedback(), headers=pass_headers())
    assert resp.status_code == 429


def test_needs_login(client, db):
    assert client.post("/api/v1/feedback", json=_feedback()).status_code == 401


def test_login_is_checked_before_the_body_is_read(client, db, monkeypatch):
    """沒有有效憑證的請求不讀內容(最多約 1.6 MB):回 401,不是「內容太大」。"""
    from apps.mama_fufood import routes as public

    def must_not_read(*_a, **_k):
        raise AssertionError("驗證登入憑證之前不應該讀內容")

    monkeypatch.setattr(public.payload, "read_json", must_not_read)
    resp = client.post("/api/v1/feedback", json=_feedback(), headers={"Authorization": "Bearer not-a-token"})
    assert resp.status_code == 401
    assert resp.get_json()["code"] == "invalid_token"


def test_oversized_body_without_login_is_refused_as_unauthorized(client, db):
    too_big = b"x" * 2_000_000
    resp = client.post("/api/v1/feedback", data=too_big, content_type="application/json",
                       headers={"Authorization": "Bearer not-a-token"})
    assert resp.status_code == 401
    # 登入了才看內容:太大照樣是 413。
    resp = client.post("/api/v1/feedback", data=too_big, content_type="application/json", headers=pass_headers())
    assert resp.status_code == 413


def _raw(body: dict) -> bytes:
    """用標準的 json.dumps(非 ASCII 寫成 \\uXXXX):落單的代理字元才送得出去。"""
    return json.dumps(body).encode("ascii")


@pytest.mark.parametrize("change", [
    {"description": "月曆\u0000放大"},
    {"device_model": "SM-G991B\u0000"},
    {"snapshot": {"babies": 1, "note": "a\u0000b"}},
    {"snapshot": {"a\u0000b": 1}},
    {"snapshot": {"list": [{"deep": ["x", "y\u0000"]}]}},
    {"description": "月曆\ud800放大"},
    {"snapshot": {"text": "\udfff"}},
])
def test_text_the_database_cannot_store_is_a_bad_request(client, db, change):
    """NUL 與落單的代理字元存不進 Postgres:回 400,不是 500,也不留下任何東西。"""
    resp = client.post("/api/v1/feedback", data=_raw(_feedback(**change)), content_type="application/json",
                       headers=pass_headers())
    assert resp.status_code == 400, resp.get_json()
    assert resp.get_json()["code"] == "bad_request"
    import psycopg
    with psycopg.connect(db) as conn:
        # 在碰資料庫之前就擋下:空的測試資料庫連表都還沒建。
        if conn.execute("SELECT to_regclass('public.feedback')").fetchone()[0] is not None:
            assert conn.execute("SELECT count(*) FROM feedback").fetchone()[0] == 0


def test_ordinary_text_with_emoji_and_symbols_is_still_accepted(client, db):
    body = _feedback(description="寶寶吃了🥕胡蘿蔔 😊 —「好吃」\t第二行\n第三行",
                     snapshot={"babies": 1, "emoji": "👶🏻", "quote": "\"'<>&"})
    resp = client.post("/api/v1/feedback", data=_raw(body), content_type="application/json", headers=pass_headers())
    assert resp.status_code == 201, resp.get_json()


def test_validation(client, db):
    assert client.post("/api/v1/feedback", json=_feedback(description=" "), headers=pass_headers()).status_code == 400
    assert client.post("/api/v1/feedback", json=_feedback(description="字" * 1001), headers=pass_headers()).status_code == 400
    assert client.post("/api/v1/feedback", json=_feedback(kind="other"), headers=pass_headers()).status_code == 400
    assert client.post("/api/v1/feedback", json=_feedback(id="1"), headers=pass_headers()).status_code == 400
    # 「提供建議」不附記錄檔。
    resp = client.post("/api/v1/feedback", json=_feedback(attachment=_attachment({"logs": []})), headers=pass_headers())
    assert resp.status_code == 400


def test_problem_with_logs_and_admin_can_read_them(client, admin_token):
    logs = {"logs": [{"t": "2026-10-23T08:00:00Z", "level": "error", "code": "sync.upload_failed"}]}
    body = _feedback(kind="problem", attachment=_attachment(logs))
    assert client.post("/api/v1/feedback", json=body, headers=pass_headers()).status_code == 201
    h = admin_headers(admin_token)
    listing = client.get("/api/admin/feedback?kind=problem", headers=h).get_json()
    assert listing["total"] == 1 and "email" not in listing["items"][0]
    detail = client.get(f"/api/admin/feedback/{body['id']}", headers=h).get_json()
    assert detail["logs"] == logs
    assert client.patch(f"/api/admin/feedback/{body['id']}", headers=h,
                        json={"status": "done", "admin_note": "已修正"}).status_code == 200


def test_decompression_bomb_is_rejected(client, db):
    bomb = base64.b64encode(gzip.compress(b"0" * (5 * 1024 * 1024))).decode()
    resp = client.post("/api/v1/feedback", json=_feedback(kind="problem", attachment=bomb), headers=pass_headers())
    assert resp.status_code == 413


def test_attachment_dropped_when_table_is_full(client, db, monkeypatch):
    client.get("/ready")  # 先讓 app 載入(設定在載入時才設好)
    monkeypatch.setattr(config, "_current", dataclasses.replace(config.get(), feedback_table_limit_mb=0))
    resp = client.post("/api/v1/feedback", json=_feedback(kind="problem", attachment=_attachment({"logs": []})),
                       headers=pass_headers())
    assert resp.status_code == 201
    assert resp.get_json()["attachment_dropped"] is True


def test_delete_by_email(client, admin_token):
    for _ in range(2):
        client.post("/api/v1/feedback", json=_feedback(), headers=pass_headers())
    client.post("/api/v1/feedback", json=_feedback(), headers=pass_headers("o", "other@example.com"))
    h = admin_headers(admin_token)
    resp = client.post("/api/admin/feedback/delete-by-email", headers=h, json={"email": "MOM@example.com"})
    assert resp.get_json()["deleted"] == 2
    assert client.get("/api/admin/feedback", headers=h).get_json()["total"] == 1


def test_a_page_past_the_end_is_empty_however_large(client, admin_token):
    assert client.post("/api/v1/feedback", json=_feedback(), headers=pass_headers()).status_code == 201
    for page in ("2", "9" * 22):
        resp = client.get(f"/api/admin/feedback?page={page}", headers=admin_headers(admin_token))
        assert resp.status_code == 200 and resp.get_json()["total"] == 1 and resp.get_json()["items"] == []


def test_attempts_are_capped_in_memory_before_the_database(client, db, monkeypatch):
    """登入了也不能無限次叫醒資料庫:超過嘗試次數就在記憶體擋下。"""
    from apps.mama_fufood import routes as public
    monkeypatch.setattr(public, "FEEDBACK_ATTEMPTS_PER_DAY", 2)
    public.feedback_attempts.clear()
    public.feedback_attempts._limit = lambda: public.FEEDBACK_ATTEMPTS_PER_DAY
    for _ in range(2):
        client.post("/api/v1/feedback", json=_feedback(), headers=pass_headers())
    from apps.mama_fufood import db as app_db

    def boom(*_a, **_k):
        raise AssertionError("超過嘗試次數後不應該碰資料庫")

    monkeypatch.setattr(app_db.database, "connection", boom)
    assert client.post("/api/v1/feedback", json=_feedback(), headers=pass_headers()).status_code == 429


# ── 記錄檔的形狀、巢狀深度、檢查的順序、資料量 ──

def _gz64(raw: bytes) -> str:
    return base64.b64encode(gzip.compress(raw)).decode()


# App 送的記錄檔(feedback_service.dart 的 _logBundle;第一版起就是這個形狀)。
APP_LOG_BUNDLE = (b'{"logs": [{"t": "2026-10-23T08:00:00", "lv": "info", "c": "auth.signed_in"}],'
                  b' "logcat": "", "exit_reasons": [], "native_crash": null}')


def _nested(depth: int):
    value: list = []
    for _ in range(depth - 1):
        value = [value]
    return value


@pytest.mark.parametrize("depth", [33, 10_000])
def test_snapshot_nested_too_deep_is_400(client, db, depth):
    """一萬層放得進 64 KB,以前會存下來,後台的 JSON.stringify 打不開;超過 json.dumps 的上限時送出本身就是 500。"""
    resp = client.post("/api/v1/feedback", json=_feedback(snapshot={"babies": 1, "x": _nested(depth - 1)}),
                       headers=pass_headers())
    assert resp.status_code == 400 and resp.get_json()["code"] == "bad_request"


def test_snapshot_nested_like_the_app_is_fine(client, db):
    snapshot = {"babies": 1, "records": 12, "state": {"battery": 80}, "cloud": {"last": {"ok": True}},
                "x": _nested(31)}
    assert client.post("/api/v1/feedback", json=_feedback(snapshot=snapshot), headers=pass_headers()).status_code == 201


def test_attachment_is_what_the_app_builds(client, db):
    resp = client.post("/api/v1/feedback", json=_feedback(kind="problem", attachment=_gz64(APP_LOG_BUNDLE)),
                       headers=pass_headers())
    assert resp.status_code == 201


@pytest.mark.parametrize("raw", [
    b'{"logs": [null]}',
    b'{"logs": "x"}',
    b'{"logs": [1, {"c": "a"}]}',
    b'{"lines": []}',
    b'[]',
    b'"logs"',
    b'not json',
    b'\xff\xfe',
    b"[" * 200_000 + b"]" * 200_000,  # 只會丟 RecursionError
    # 解析得了,但 json.dumps(後台的回應)比 json.loads 先放棄
    b'{"logs": [{"a": ' + b"[" * 60_000 + b"]" * 60_000 + b"}]}",
    b'{"logs": [], "exit_reasons": ' + b"[" * 40 + b"]" * 40 + b"}",
    # jsonify 寫出來的 NaN、Infinity 瀏覽器解析不了;Dart 也不會送。
    b'{"logs": [{"a": NaN}]}',
    b'{"logs": [{"a": -Infinity}]}',
    # 超過 Python 4300 位數的上限,json.loads 丟的是一般的 ValueError。
    b'{"logs": [{"a": ' + b"1" * 5000 + b"}]}",
])
def test_attachment_the_console_could_not_show_is_400(client, db, raw):
    resp = client.post("/api/v1/feedback", json=_feedback(kind="problem", attachment=_gz64(raw)),
                       headers=pass_headers("u-bad"))
    assert resp.status_code == 400 and resp.get_json()["code"] == "bad_request"


def _store_report(raw: bytes = b"", email="mom@example.com", attachment: bytes | None = None) -> str:
    from apps.mama_fufood import db as app_db

    fid = str(uuid.uuid4())
    data = attachment if attachment is not None else gzip.compress(raw)
    with app_db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO feedback (id, email, kind, description, device_time, install_id, app_version,"
                " build_number, device_model, os_version, snapshot, attachment, attachment_bytes)"
                " VALUES (%s, %s, 'problem', 'x', 'x', 'x', '1.0.0', '1', 'm', 'o', '{}', %s, %s)",
                (fid, email, data, len(data)))
    return fid


@pytest.mark.parametrize("raw, shown", [
    (b"[" * 200_000 + b"]" * 200_000, "text"),   # 以前是 500:json.loads 丟 RecursionError
    (b'{"logs": [{"a": ' + b"[" * 60_000 + b"]" * 60_000 + b"}]}", "text"),  # 也是 500:jsonify 放棄
    (b'[1, 2]', "text"),                          # 是 JSON 但不是物件
    (b'{"logs": [{"a": ' + b"1" * 5000 + b"}]}", "text"),  # 超過 4300 位數的 ValueError
    (b'{"logs": [{"a": NaN}]}', "text"),          # jsonify 會寫出 NaN,瀏覽器解析不了
    (b'{"logs": "x"}', "dict"),                   # 物件照原樣給,後台自己處理
])
def test_admin_can_open_a_report_stored_before_the_submit_check(client, admin_token, raw, shown):
    """資料表裡已經有的意見回饋從沒檢查過:每一則都要打得開,才刪得掉。"""
    fid = _store_report(raw)
    h = admin_headers(admin_token)
    resp = client.get(f"/api/admin/feedback/{fid}", headers=h)
    assert resp.status_code == 200
    # 跟瀏覽器一樣嚴格解析:不能有 NaN、Infinity。
    json.loads(resp.get_data(as_text=True), parse_constant=lambda name: pytest.fail(f"回應裡有 {name}"))
    logs = resp.get_json()["logs"]
    if shown == "text":
        assert set(logs) == {"text"} and logs["text"].startswith(raw[:5].decode())
    else:
        assert logs == {"logs": "x"}
    assert client.delete(f"/api/admin/feedback/{fid}", headers=h).status_code == 200


def test_limit_counts_the_data_so_deleting_frees_room(client, db, monkeypatch):
    """刪資料後表格檔案不會變小(要 VACUUM FULL),所以上限看的是資料本身:刪掉之後又收附件。"""
    import os

    from apps.mama_fufood import db as app_db
    from apps.mama_fufood import feedback

    client.get("/ready")  # 先讓 app 載入(設定在載入時才設好)
    monkeypatch.setattr(config, "_current", dataclasses.replace(config.get(), feedback_table_limit_mb=1))
    _store_report(email="old@example.com", attachment=os.urandom(1024 * 1024))  # 壓不小的 1 MiB
    with app_db.connection() as conn:
        with conn.cursor() as cur:
            assert feedback.over_limit(cur)
    log = _gz64(APP_LOG_BUNDLE)
    full = client.post("/api/v1/feedback", json=_feedback(kind="problem", attachment=log), headers=pass_headers("a"))
    assert full.status_code == 201 and full.get_json()["attachment_dropped"] is True

    with app_db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM feedback WHERE email = 'old@example.com'")
    resp = client.post("/api/v1/feedback", json=_feedback(kind="problem", attachment=log), headers=pass_headers("b"))
    assert resp.status_code == 201 and resp.get_json()["attachment_dropped"] is False


def test_snapshots_count_toward_the_limit(client, admin_token):
    from apps.mama_fufood import db as app_db
    from apps.mama_fufood import feedback

    with app_db.connection() as conn:
        with conn.cursor() as cur:
            empty = feedback.data_bytes(cur)
    big = {"babies": 1, "pad": "".join(uuid.uuid4().hex for _ in range(500))}  # 幾乎壓不小
    assert client.post("/api/v1/feedback", json=_feedback(snapshot=big), headers=pass_headers()).status_code == 201
    with app_db.connection() as conn:
        with conn.cursor() as cur:
            assert feedback.data_bytes(cur) - empty > 5000
    assert client.get("/api/admin/overview", headers=admin_headers(admin_token)).get_json()["feedback_table_mb"] >= 0


def test_attachment_is_checked_after_the_attempt_is_counted(client, db):
    """解壓、走過記錄檔是最花資源的部分:沒通過檢查的也算一次嘗試。"""
    from apps.mama_fufood import routes

    bad = _gz64(b'{"logs": [null]}')
    for _ in range(routes.FEEDBACK_ATTEMPTS_PER_DAY):
        resp = client.post("/api/v1/feedback", json=_feedback(kind="problem", attachment=bad),
                           headers=pass_headers("u-many"))
        assert resp.status_code == 400
    resp = client.post("/api/v1/feedback", json=_feedback(kind="problem", attachment=_gz64(APP_LOG_BUNDLE)),
                       headers=pass_headers("u-many"))
    assert resp.status_code == 429


def test_attachment_waits_its_turn_and_is_503_when_it_can_t(client, db, monkeypatch):
    """整個行程同時只解析一份,不論送到哪個 App(這裡是別的 App 佔著);回 503(不是 400),App 會留著重送。"""
    from shared import feedback_logs

    monkeypatch.setattr(feedback_logs, "WAIT_SECONDS", 0.05)
    assert feedback_logs._parsing.acquire(timeout=1)
    try:
        resp = client.post("/api/v1/feedback", json=_feedback(kind="problem", attachment=_gz64(APP_LOG_BUNDLE)),
                           headers=pass_headers("u-busy"))
    finally:
        feedback_logs._parsing.release()
    assert resp.status_code == 503 and resp.get_json()["code"] == "busy"
    resp = client.post("/api/v1/feedback", json=_feedback(kind="problem", attachment=_gz64(APP_LOG_BUNDLE)),
                       headers=pass_headers("u-busy"))
    assert resp.status_code == 201


@pytest.mark.parametrize("key", ["id", "install_id", "app_version"])
def test_a_trailing_line_break_is_not_part_of_an_id_or_version(client, db, key):
    body = _feedback()
    body[key] += "\n"
    assert client.post("/api/v1/feedback", json=body, headers=pass_headers()).status_code == 400


@pytest.mark.parametrize("version", ["1.0.0\n", "１.0.0", "1.0.٠"])
def test_a_version_is_ascii_digits_only(client, db, version):
    body = {"app_version": version, "platform": "android", "datasets": {"food_list": {"version": None, "formats": [1]}}}
    assert client.post("/api/v1/check", json=body, headers=pass_headers()).status_code == 400



def test_a_log_bundle_with_a_lone_surrogate_is_kept_and_opens_as_text(client, admin_token):
    """Dart 會把半個 emoji 寫成 "\\ude00"。擋下來(400)App 會刪掉回報;存下來,後台以前打開會 500
    (jsonify 轉不成 UTF-8)。"""
    from tests.shared.test_feedback_logs import BUNDLE_WITH_LONE_SURROGATE

    report = _feedback(kind="problem", attachment=_gz64(BUNDLE_WITH_LONE_SURROGATE))
    assert client.post("/api/v1/feedback", json=report, headers=pass_headers()).status_code == 201
    resp = client.get(f"/api/admin/feedback/{report['id']}", headers=admin_headers(admin_token))
    assert resp.status_code == 200 and "\\ude00" in resp.get_json()["logs"]["text"]


def test_a_report_someone_else_has_handled_meanwhile_keeps_their_status_and_note(client, admin_token):
    report = _feedback()
    assert client.post("/api/v1/feedback", json=report, headers=pass_headers()).status_code == 201
    admin = admin_headers(admin_token)

    def save(**body):
        return client.patch(f"/api/admin/feedback/{report['id']}", json=body, headers=admin)

    assert save(status="done", was={"status": "new"}).status_code == 200
    assert save(admin_note="回信了", was={"admin_note": ""}).status_code == 200
    refused = save(admin_note="再問一次", was={"admin_note": ""})
    assert refused.status_code == 409 and "「處理備註」" in refused.get_json()["error"]
    now = client.get(f"/api/admin/feedback/{report['id']}", headers=admin).get_json()
    assert (now["status"], now["admin_note"]) == ("done", "回信了")


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e400"])
def test_feedback_snapshot_with_a_number_json_cannot_hold_is_400(client, number):
    body = json.dumps(_feedback(snapshot={"free": "NUMBER"})).replace('"NUMBER"', number)
    resp = client.post("/api/v1/feedback", data=body, content_type="application/json", headers=pass_headers())
    assert resp.status_code == 400
