"""Daily check, feedback and the admin console, against a real (local) Postgres."""

from __future__ import annotations

import base64
import gzip
import json
import time
import uuid

import pytest

from tests.all_mo_diary.conftest import admin_headers, pass_for

CHECK = "/all-mo-diary/api/v1/check"
FEEDBACK = "/all-mo-diary/api/v1/feedback"
ADMIN = "/all-mo-diary/api/admin"


def _check(client, headers=None, **body):
    data = {"app_version": "0.1.0", "platform": "android", "fonts_version": None, **body}
    return client.post(CHECK, json=data, headers=headers if headers is not None else pass_for())


def _feedback(fid=None, **extra):
    return {"id": fid or str(uuid.uuid4()), "kind": "suggestion", "description": "很好用",
            "device_time": "2026-11-11T12:00:00+08:00", "install_id": str(uuid.uuid4()), "app_version": "0.1.0",
            "build_number": "10", "device_model": "Pixel", "os_version": "Android 15", "snapshot": {"diaries": 3},
            **extra}


# ── Daily check ───────────────────────────────────────────────

def test_check_needs_our_pass(diary):
    assert _check(diary, headers={}).status_code == 401
    assert _check(diary, headers={"Authorization": "Bearer tok:u1:me@example.com"}).status_code == 401


def test_check_reports_versions_fonts_and_forced_update(diary):
    body = _check(diary).get_json()
    assert body["force_update"] is False and body["fonts"] == {"status": "none"}
    admin = admin_headers(diary)
    assert diary.put(f"{ADMIN}/app-config", json={"min_app_version": "0.2.0", "force_reason": "修正嚴重問題"},
                     headers=admin).status_code == 200
    body = _check(diary).get_json()
    assert body["force_update"] is True and body["force_reason"] == "修正嚴重問題"
    assert _check(diary, app_version="0.2.0").get_json()["force_update"] is False


def test_check_bad_body_is_400(diary):
    assert _check(diary, platform="windows").status_code == 400
    assert _check(diary, app_version="1.0").status_code == 400


def test_check_daily_limit(diary):
    for _ in range(10):
        assert _check(diary).status_code == 200
    resp = _check(diary)
    assert resp.status_code == 429 and resp.get_json()["code"] == "daily_limit"
    assert _check(diary, headers=pass_for("other")).status_code == 200


def test_old_pass_is_renewed(diary):
    old = pass_for(now=time.time() - 40 * 86400)
    body = _check(diary, headers=old).get_json()
    assert body["session_token"].startswith("amd1.") and body["session_expires_at"] > time.time()
    assert "session_token" not in _check(diary).get_json()


def test_check_tells_the_server_time(diary):
    """Every daily check answers with the server's clock, the same as the other apps on this service."""
    from datetime import datetime, timedelta

    body = _check(diary).get_json()
    sent = datetime.fromisoformat(body["server_time"])
    assert sent.tzinfo is not None and abs(datetime.now(sent.tzinfo) - sent) < timedelta(minutes=1)


# ── Fonts (admin) → check ─────────────────────────────────────

def _font_file_info(name="font-1-abcd.otf.gz"):
    return {"file_name": name, "download_url": f"https://github.com/owner/fonts/releases/download/fonts/{name}",
            "download_bytes": 100, "download_sha256": "a" * 64, "font_bytes": 200, "font_sha256": "b" * 64}


def test_fonts_publish_flow_and_check(diary, monkeypatch):
    from apps.all_mo_diary import github_release

    admin = admin_headers(diary)
    font_id = diary.post(f"{ADMIN}/fonts", json={"name": "霞鶩文楷 TC", "sort": 1, "licensed": True},
                         headers=admin).get_json()["id"]
    resp = diary.post(f"{ADMIN}/fonts/publish", headers=admin)
    assert resp.status_code == 400  # nothing uploaded yet
    monkeypatch.setattr(github_release, "upload", lambda stream, length, fid, repo, token: _font_file_info())
    resp = diary.post(f"{ADMIN}/fonts/{font_id}/file", data=b"x" * 10, headers={**admin, "Content-Type": "application/gzip"})
    assert resp.status_code == 200, resp.get_json()
    published = diary.post(f"{ADMIN}/fonts/publish", headers=admin).get_json()
    assert published["count"] == 1 and published["cache_reloaded"] is True

    body = _check(diary).get_json()
    assert body["fonts"]["status"] == "updated"
    font = body["fonts"]["content"]["fonts"][0]
    assert font["name"] == "霞鶩文楷 TC" and font["licensed"] is True and font["font_sha256"] == "b" * 64
    again = _check(diary, fonts_version=body["fonts"]["version"]).get_json()
    assert again["fonts"] == {"status": "up_to_date", "version": body["fonts"]["version"]}

    # Published fonts can't be deleted, only disabled.
    assert diary.delete(f"{ADMIN}/fonts/{font_id}", headers=admin).status_code == 400
    assert diary.patch(f"{ADMIN}/fonts/{font_id}", json={"disabled": True}, headers=admin).status_code == 200


def test_font_name_validation(diary):
    admin = admin_headers(diary)
    assert diary.post(f"{ADMIN}/fonts", json={"name": "  "}, headers=admin).status_code == 400
    assert diary.post(f"{ADMIN}/fonts", json={"name": "字" * 41}, headers=admin).status_code == 400


def test_font_sort_is_a_whole_number_of_at_most_nine_digits(diary):
    admin = admin_headers(diary)
    font_id = diary.post(f"{ADMIN}/fonts", json={"name": "字體", "sort": -999_999_999}, headers=admin).get_json()["id"]
    for bad in (1_000_000_000, 99_999_999_999, "5", 1.5, True, None):
        for resp in (diary.patch(f"{ADMIN}/fonts/{font_id}", json={"sort": bad}, headers=admin),
                     diary.post(f"{ADMIN}/fonts", json={"name": "字體", "sort": bad}, headers=admin)):
            assert resp.status_code == 400 and resp.get_json()["code"] == "invalid", bad
    assert [f["sort"] for f in diary.get(f"{ADMIN}/fonts", headers=admin).get_json()["fonts"]] == [-999_999_999]


# The statement the CNS11643 font site asks products to show for its fonts.
KAI_SOURCE = "來源：數位發展部，CNS11643中文標準交換碼全字庫網站，https://www.cns11643.gov.tw"
# What app versions from before the attribution key read from each published font.
KEYS_OLDER_APPS_READ = {"id", "name", "sort", "disabled", "licensed", "download_url", "download_bytes",
                        "download_sha256", "font_bytes", "font_sha256"}


def test_font_attribution_is_kept_as_written_and_published(diary, monkeypatch):
    from apps.all_mo_diary import github_release

    admin = admin_headers(diary)
    monkeypatch.setattr(github_release, "upload", lambda stream, length, fid, repo, token: _font_file_info())
    kai = diary.post(f"{ADMIN}/fonts", headers=admin,
                     json={"name": "全字庫正楷體", "sort": 1, "licensed": True, "attribution": f"  {KAI_SOURCE}\n"}
                     ).get_json()["id"]
    plain = diary.post(f"{ADMIN}/fonts", json={"name": "沒有說明的字體", "sort": 2}, headers=admin).get_json()["id"]
    drafts = {f["id"]: f for f in diary.get(f"{ADMIN}/fonts", headers=admin).get_json()["fonts"]}
    assert drafts[kai]["attribution"] == KAI_SOURCE, "kept as written; only the surrounding blank space goes"
    assert drafts[plain]["attribution"] == "", "optional: a font that needs no statement has none"

    notice = "Copyright 2021 The Example Project Authors\nSIL Open Font License 1.1"
    assert diary.patch(f"{ADMIN}/fonts/{plain}", json={"attribution": notice}, headers=admin).status_code == 200
    for font_id in (kai, plain):
        assert diary.post(f"{ADMIN}/fonts/{font_id}/file", data=b"x" * 10,
                          headers={**admin, "Content-Type": "application/gzip"}).status_code == 200
    assert diary.post(f"{ADMIN}/fonts/publish", headers=admin).get_json()["count"] == 2

    published = {f["id"]: f for f in _check(diary).get_json()["fonts"]["content"]["fonts"]}
    assert published[kai]["attribution"] == KAI_SOURCE
    assert published[plain]["attribution"] == notice, "line breaks inside the statement stay"
    assert KEYS_OLDER_APPS_READ <= set(published[kai]), "the new key is added; none that older apps read is gone"
    assert published[kai]["licensed"] is True and published[kai]["name"] == "全字庫正楷體"

    # Clearing it is an edit like any other, and the next publish carries the empty value.
    assert diary.patch(f"{ADMIN}/fonts/{plain}", json={"attribution": ""}, headers=admin).status_code == 200
    diary.post(f"{ADMIN}/fonts/publish", headers=admin)
    published = {f["id"]: f for f in _check(diary).get_json()["fonts"]["content"]["fonts"]}
    assert published[plain]["attribution"] == "" and published[kai]["attribution"] == KAI_SOURCE


def test_font_attribution_validation(diary):
    admin = admin_headers(diary)
    assert diary.post(f"{ADMIN}/fonts", json={"name": "字體", "attribution": "字" * 501}, headers=admin).status_code == 400
    assert diary.post(f"{ADMIN}/fonts", json={"name": "字體", "attribution": 5}, headers=admin).status_code == 400
    font_id = diary.post(f"{ADMIN}/fonts", json={"name": "字體", "attribution": "字" * 500}, headers=admin).get_json()["id"]
    for bad in ("字" * 501, None, ["來源"], True):
        resp = diary.patch(f"{ADMIN}/fonts/{font_id}", json={"attribution": bad}, headers=admin)
        assert resp.status_code == 400 and resp.get_json()["code"] == "invalid", bad
    saved = diary.get(f"{ADMIN}/fonts", headers=admin).get_json()["fonts"][0]
    assert saved["attribution"] == "字" * 500, "a rejected edit leaves the saved text alone"


def test_fonts_table_created_without_attribution_gains_the_column(diary):
    """A database whose fonts table already exists: CREATE TABLE IF NOT EXISTS won't add the column."""
    import psycopg

    from tests.conftest import TEST_DATABASE_URL

    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        conn.execute("""
            CREATE TABLE fonts (
                id              INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                name            TEXT NOT NULL,
                sort            INTEGER NOT NULL DEFAULT 0,
                disabled        BOOLEAN NOT NULL DEFAULT false,
                licensed        BOOLEAN NOT NULL DEFAULT false,
                file_name       TEXT NOT NULL DEFAULT '',
                download_url    TEXT NOT NULL DEFAULT '',
                download_bytes  BIGINT NOT NULL DEFAULT 0,
                download_sha256 TEXT NOT NULL DEFAULT '',
                font_bytes      BIGINT NOT NULL DEFAULT 0,
                font_sha256     TEXT NOT NULL DEFAULT '',
                published       BOOLEAN NOT NULL DEFAULT false,
                updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
            )""")
        conn.execute("INSERT INTO fonts (name, licensed, download_url, published) VALUES"
                     " ('全字庫正楷體', true, 'https://github.com/owner/fonts/releases/download/fonts/font-1-abcd.otf.gz', true)")

    admin = admin_headers(diary)
    font = diary.get(f"{ADMIN}/fonts", headers=admin).get_json()["fonts"][0]
    assert font["name"] == "全字庫正楷體" and font["licensed"] is True and font["published"] is True
    assert font["attribution"] == "", "existing fonts start without a statement"
    assert diary.patch(f"{ADMIN}/fonts/{font['id']}", json={"attribution": KAI_SOURCE}, headers=admin).status_code == 200
    assert diary.post(f"{ADMIN}/fonts/publish", headers=admin).status_code == 200
    assert _check(diary).get_json()["fonts"]["content"]["fonts"][0]["attribution"] == KAI_SOURCE


# ── Feedback ──────────────────────────────────────────────────

def test_feedback_received_duplicate_and_limit(diary):
    fb = _feedback()
    assert diary.post(FEEDBACK, json=fb, headers=pass_for()).status_code == 201
    dup = diary.post(FEEDBACK, json=fb, headers=pass_for())
    assert dup.status_code == 200 and dup.get_json()["status"] == "duplicate"
    assert diary.post(FEEDBACK, json=fb, headers=pass_for("x", "x@example.com")).status_code == 409
    assert diary.post(FEEDBACK, json=_feedback(), headers=pass_for()).status_code == 201
    assert diary.post(FEEDBACK, json=_feedback(), headers=pass_for()).status_code == 201
    assert diary.post(FEEDBACK, json=_feedback(), headers=pass_for()).status_code == 429


@pytest.mark.parametrize("change", [
    {"description": "搜尋\u0000很好用"},
    {"description": "搜尋\ud800很好用"},
    {"snapshot": {"list": [{"deep": ["x", "y\u0000"]}]}},
])
def test_feedback_the_database_cannot_store_is_400(diary, change):
    """Plain json.dumps writes non-ASCII as \\uXXXX: the only way a lone surrogate can be sent."""
    body = json.dumps(_feedback(**change)).encode("ascii")
    resp = diary.post(FEEDBACK, data=body, content_type="application/json", headers=pass_for())
    assert resp.status_code == 400 and resp.get_json()["code"] == "bad_request"
    assert diary.post(FEEDBACK, json=_feedback(description="很好用 😊\n第二行"), headers=pass_for()).status_code == 201


def test_feedback_without_a_pass_is_refused_before_its_body_is_read(diary, monkeypatch):
    from shared import payload

    monkeypatch.setattr(payload, "read_json", lambda *a, **k: pytest.fail("read the body"))
    assert diary.post(FEEDBACK, data=b"not json", headers={"Authorization": "Bearer no"}).status_code == 401


def _gz64(raw: bytes) -> str:
    return base64.b64encode(gzip.compress(raw)).decode()


# What the app sends (feedback_service.dart _logBundle; the same shape since the first version with
# feedback).
APP_LOG_BUNDLE = (b'{"logs": [{"t": "2026-11-11T12:00:00", "lv": "info", "c": "auth.signed_in"}],'
                  b' "logcat": "", "exit_reasons": [], "native_crash": null}')


def test_feedback_attachment_rules(diary):
    log = _gz64(b'{"logs": []}')
    assert diary.post(FEEDBACK, json=_feedback(attachment=log), headers=pass_for()).status_code == 400  # suggestion
    resp = diary.post(FEEDBACK, json=_feedback(kind="problem", attachment=log), headers=pass_for())
    assert resp.status_code == 201
    bomb = base64.b64encode(gzip.compress(b"0" * (5 * 1024 * 1024))).decode()
    assert diary.post(FEEDBACK, json=_feedback(kind="problem", attachment=bomb), headers=pass_for()).status_code == 413


def test_admin_feedback_management(diary):
    log = _gz64(APP_LOG_BUNDLE)
    fid = _feedback(kind="problem", attachment=log)["id"]
    diary.post(FEEDBACK, json=_feedback(fid, kind="problem", attachment=log), headers=pass_for())
    admin = admin_headers(diary)
    listing = diary.get(f"{ADMIN}/feedback", headers=admin).get_json()
    assert listing["total"] == 1 and "email" not in listing["items"][0]
    item = diary.get(f"{ADMIN}/feedback/{fid}", headers=admin).get_json()
    assert item["logs"]["logs"] == [{"t": "2026-11-11T12:00:00", "lv": "info", "c": "auth.signed_in"}]
    assert diary.patch(f"{ADMIN}/feedback/{fid}", json={"status": "done"}, headers=admin).status_code == 200
    assert diary.patch(f"{ADMIN}/feedback/{fid}", json={"status": "??"}, headers=admin).status_code == 400
    assert diary.post(f"{ADMIN}/feedback/delete-by-email", json={"email": "me@example.com"},
                      headers=admin).get_json() == {"deleted": 1}


def test_a_page_past_the_end_is_empty_however_large(diary):
    assert diary.post(FEEDBACK, json=_feedback(), headers=pass_for()).status_code == 201
    admin = admin_headers(diary)
    for page in ("2", "9" * 22):
        resp = diary.get(f"{ADMIN}/feedback?page={page}", headers=admin)
        assert resp.status_code == 200 and resp.get_json()["total"] == 1 and resp.get_json()["items"] == []


# ── Admin sign-in and admins ──────────────────────────────────

def test_admin_routes_need_an_admin_session(diary):
    assert diary.get(f"{ADMIN}/overview").status_code == 401
    assert diary.get(f"{ADMIN}/overview", headers={"Authorization": "Bearer " + "0" * 64}).status_code == 401
    resp = diary.post(f"{ADMIN}/login", json={"credential": "tok:u9:someone@example.com"})
    assert resp.status_code == 403


def test_admins_add_remove_and_revocation(diary):
    admin = admin_headers(diary)
    assert diary.post(f"{ADMIN}/admins", json={"email": "Second@Example.com", "note": "第二位管理員"},
                      headers=admin).status_code == 201
    second = admin_headers(diary, "second@example.com")
    assert diary.get(f"{ADMIN}/me", headers=second).get_json() == {"email": "second@example.com"}
    assert diary.delete(f"{ADMIN}/admins/second@example.com", headers=admin).status_code == 200
    assert diary.get(f"{ADMIN}/me", headers=second).status_code == 401
    assert diary.delete(f"{ADMIN}/admins/admin@example.com", headers=admin).status_code == 400


def test_the_first_admin_is_not_added_again_and_never_offered_for_removal(diary):
    from apps.all_mo_diary import db

    admin = admin_headers(diary)
    resp = diary.post(f"{ADMIN}/admins", json={"email": "Admin@example.com"}, headers=admin)
    assert resp.status_code == 400 and "已經是" in resp.get_json()["error"]
    # Already in the table when the settings came to name them the first admin.
    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("INSERT INTO admins (email) VALUES ('admin@example.com')")
    listed = diary.get(f"{ADMIN}/admins", headers=admin).get_json()["admins"]
    assert [(a["email"], a["fixed"]) for a in listed] == [("admin@example.com", True)]


def test_app_config_validation(diary):
    admin = admin_headers(diary)
    assert diary.put(f"{ADMIN}/app-config", json={"min_app_version": "1"}, headers=admin).status_code == 400
    assert diary.put(f"{ADMIN}/app-config", json={"update_url": "http://x"}, headers=admin).status_code == 400
    ok = diary.put(f"{ADMIN}/app-config", json={"announcement": "週末維護"}, headers=admin)
    assert ok.status_code == 200 and ok.get_json()["announcement"] == "週末維護"


@pytest.mark.parametrize("key, name, limit", [("force_reason", "強制更新的原因", 300), ("update_url", "更新連結", 500),
                                              ("announcement", "公告", 300)])
def test_app_config_text_that_is_too_long_is_refused_by_its_name_on_the_page(diary, key, name, limit):
    resp = diary.put(f"{ADMIN}/app-config", json={key: "字" * (limit + 1)}, headers=admin_headers(diary))
    assert resp.status_code == 400 and resp.get_json()["error"] == f"「{name}」要是 {limit} 字以內的文字"


def test_cors_only_for_the_admin_console(diary):
    resp = diary.options(f"{ADMIN}/overview", headers={"Origin": "http://localhost:8010",
                                                       "Access-Control-Request-Method": "GET"})
    assert resp.headers.get("Access-Control-Allow-Origin") == "http://localhost:8010"
    resp = diary.options(f"{ADMIN}/overview", headers={"Origin": "https://evil.example",
                                                       "Access-Control-Request-Method": "GET"})
    assert "Access-Control-Allow-Origin" not in resp.headers


@pytest.mark.parametrize("path", ["/all-mo-diary/api/v1/check", "/all-mo-diary/api/v1/feedback"])
def test_forged_pass_never_touches_the_database(path, monkeypatch, diary_env, db_clean):
    """A well-formed but forged pass is rejected before any database connection."""
    from apps.all_mo_diary import db
    from router.root import build

    monkeypatch.setattr(db, "connection", lambda: pytest.fail("touched the database"))
    monkeypatch.setattr(db.database, "connection", lambda: pytest.fail("touched the database"))
    client = build(environ=diary_env).test_client()
    resp = client.post(path, json={}, headers={"Authorization": "Bearer amd1.eyJ2IjoxfQ.forged"})
    assert resp.status_code in (400, 401)


# ── Fonts: delete and publish can't cross; a font deleted during its upload ──

def _font_with_file(client, admin, name):
    from apps.all_mo_diary import db, fonts

    font_id = client.post(f"{ADMIN}/fonts", json={"name": name}, headers=admin).get_json()["id"]
    with db.connection() as conn:
        with conn.cursor() as cur:
            fonts.set_file(cur, font_id, _font_file_info(f"font-{font_id}-abcd.otf.gz"))
    return font_id


def _in_thread(fn):
    """Runs fn in a thread; returns a function that waits for it and gives back its result or exception."""
    import threading

    out = {}

    def run():
        try:
            out["value"] = fn()
        except Exception as exc:  # noqa: BLE001
            out["error"] = exc

    t = threading.Thread(target=run)
    t.start()
    time.sleep(0.5)  # long enough to reach the row lock the other transaction holds
    assert t.is_alive(), "should be waiting for the other transaction's row lock"

    def wait():
        t.join(10)
        return out

    return wait


def test_deleting_a_font_while_it_is_being_published_deletes_nothing(diary):
    """Two admins: one publishes, the other deletes the same (until then unpublished) font."""
    import psycopg

    from apps.all_mo_diary import fonts
    from tests.conftest import TEST_DATABASE_URL

    admin = admin_headers(diary)
    font_id = _font_with_file(diary, admin, "字體")
    with psycopg.connect(TEST_DATABASE_URL) as publisher, publisher.cursor() as cur:
        fonts.publish(cur, "admin@example.com")          # not committed yet

        def delete():
            with psycopg.connect(TEST_DATABASE_URL) as deleter, deleter.cursor() as dcur:
                fonts.delete(dcur, font_id)

        wait = _in_thread(delete)
        publisher.commit()
    out = wait()
    assert isinstance(out.get("error"), fonts.FontError), "the font was published first: it can't be deleted"
    drafts = diary.get(f"{ADMIN}/fonts", headers=admin).get_json()["fonts"]
    assert [f["id"] for f in drafts] == [font_id]


def test_publishing_while_a_font_is_being_deleted_leaves_it_out(diary):
    import psycopg

    from apps.all_mo_diary import fonts
    from tests.conftest import TEST_DATABASE_URL

    admin = admin_headers(diary)
    kept = _font_with_file(diary, admin, "留下")
    gone = _font_with_file(diary, admin, "刪掉")
    with psycopg.connect(TEST_DATABASE_URL) as deleter, deleter.cursor() as cur:
        fonts.delete(cur, gone)                          # not committed yet

        def publish():
            with psycopg.connect(TEST_DATABASE_URL) as publisher, publisher.cursor() as pcur:
                return fonts.publish(pcur, "admin@example.com")

        wait = _in_thread(publish)
        deleter.commit()
    out = wait()
    assert "error" not in out and out["value"]["count"] == 1
    release = diary.get(f"{ADMIN}/fonts", headers=admin).get_json()["release"]
    assert [f["id"] for f in release["content"]["fonts"]] == [kept], "the release never lists a deleted font"


def test_the_console_gets_the_time_of_publishing_and_the_app_does_not(diary):
    """The version is a UTC time stamp; the console shows the time in Taipei next to it."""
    from datetime import datetime, timedelta

    admin = admin_headers(diary)
    _font_with_file(diary, admin, "字體")
    assert diary.post(f"{ADMIN}/fonts/publish", headers=admin).status_code == 200
    at = datetime.fromisoformat(diary.get(f"{ADMIN}/fonts", headers=admin).get_json()["release"]["published_at"])
    assert at.tzinfo is not None and abs(datetime.now(at.tzinfo) - at) < timedelta(minutes=1)
    assert set(_check(diary).get_json()["fonts"]) == {"status", "version", "content"}, "the app gets what it always has"


def test_a_font_deleted_during_its_upload_leaves_no_file_behind(diary, monkeypatch):
    from apps.all_mo_diary import db, github_release

    admin = admin_headers(diary)
    font_id = diary.post(f"{ADMIN}/fonts", json={"name": "字體"}, headers=admin).get_json()["id"]
    deleted_assets = []

    def upload(stream, length, fid, repo, token):
        # Another admin deletes the font while the file is on its way to GitHub.
        with db.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM fonts WHERE id = %s", (fid,))
        return {**_font_file_info(), "asset_id": 4242}

    monkeypatch.setattr(github_release, "upload", upload)
    monkeypatch.setattr(github_release, "delete_asset", lambda asset_id, repo, token: deleted_assets.append(asset_id))
    resp = diary.post(f"{ADMIN}/fonts/{font_id}/file", data=b"x" * 10,
                      headers={**admin, "Content-Type": "application/gzip"})
    assert resp.status_code == 404 and resp.get_json()["code"] == "not_found"
    assert deleted_assets == [4242]


def test_the_upload_response_does_not_carry_the_asset_id(diary, monkeypatch):
    from apps.all_mo_diary import github_release

    admin = admin_headers(diary)
    font_id = diary.post(f"{ADMIN}/fonts", json={"name": "字體"}, headers=admin).get_json()["id"]
    monkeypatch.setattr(github_release, "upload",
                        lambda stream, length, fid, repo, token: {**_font_file_info(), "asset_id": 1})
    resp = diary.post(f"{ADMIN}/fonts/{font_id}/file", data=b"x" * 10,
                      headers={**admin, "Content-Type": "application/gzip"})
    assert resp.status_code == 200 and "asset_id" not in resp.get_json()


def test_deleting_a_missing_or_published_font_says_why(diary):
    admin = admin_headers(diary)
    resp = diary.delete(f"{ADMIN}/fonts/999", headers=admin)
    assert resp.status_code == 400 and "找不到" in resp.get_json()["error"]
    font_id = _font_with_file(diary, admin, "字體")
    diary.post(f"{ADMIN}/fonts/publish", headers=admin)
    resp = diary.delete(f"{ADMIN}/fonts/{font_id}", headers=admin)
    assert resp.status_code == 400 and "發布過" in resp.get_json()["error"]
    unpublished = diary.post(f"{ADMIN}/fonts", json={"name": "草稿"}, headers=admin).get_json()["id"]
    assert diary.delete(f"{ADMIN}/fonts/{unpublished}", headers=admin).status_code == 200


# ── Feedback: shapes, depth, the order of the checks, capacity ──

def _nested(depth: int):
    value: list = []
    for _ in range(depth - 1):
        value = [value]
    return value


@pytest.mark.parametrize("depth", [33, 10_000])
def test_feedback_snapshot_nested_too_deep_is_400(diary, depth):
    """10 000 levels fit in 64 KB and used to be stored; the admin console's JSON.stringify then
    failed on it, and past json.dumps's own limit the submit itself was a 500."""
    resp = diary.post(FEEDBACK, json=_feedback(snapshot={"diaries": 3, "x": _nested(depth - 1)}), headers=pass_for())
    assert resp.status_code == 400 and resp.get_json()["code"] == "bad_request"


def test_feedback_snapshot_nested_like_the_app_is_fine(diary):
    snapshot = {"settings": {"diaries": 3}, "state": {"battery": 80}, "cloud": {"last": {"ok": True}},
                "x": _nested(31)}
    assert diary.post(FEEDBACK, json=_feedback(snapshot=snapshot), headers=pass_for()).status_code == 201


def test_feedback_attachment_is_what_the_app_builds(diary):
    resp = diary.post(FEEDBACK, json=_feedback(kind="problem", attachment=_gz64(APP_LOG_BUNDLE)),
                      headers=pass_for())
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
    b"[" * 200_000 + b"]" * 200_000,  # parses only with a RecursionError
    # parses, but json.dumps (the admin console's response) gives up sooner than json.loads
    b'{"logs": [{"a": ' + b"[" * 60_000 + b"]" * 60_000 + b"}]}",
    b'{"logs": [], "exit_reasons": ' + b"[" * 40 + b"]" * 40 + b"}",
    # The console's browser can't parse what jsonify writes for these; Dart never sends them.
    b'{"logs": [{"a": NaN}]}',
    b'{"logs": [{"a": -Infinity}]}',
    # Past Python's 4300-digit limit json.loads raises a plain ValueError.
    b'{"logs": [{"a": ' + b"1" * 5000 + b"}]}",
])
def test_feedback_attachment_that_the_console_could_not_show_is_400(diary, raw):
    resp = diary.post(FEEDBACK, json=_feedback(kind="problem", attachment=_gz64(raw)), headers=pass_for("u-bad"))
    assert resp.status_code == 400 and resp.get_json()["code"] == "bad_request"


def _store_report(raw: bytes, email="me@example.com", filler: bytes | None = None) -> str:
    from apps.all_mo_diary import db

    fid = str(uuid.uuid4())
    attachment = filler if filler is not None else gzip.compress(raw)
    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO feedback (id, email, kind, description, device_time, install_id, app_version,"
                " build_number, device_model, os_version, snapshot, attachment, attachment_bytes)"
                " VALUES (%s, %s, 'problem', 'x', 'x', 'x', '0.1.0', '1', 'm', 'o', '{}', %s, %s)",
                (fid, email, attachment, len(attachment)))
    return fid


@pytest.mark.parametrize("raw, shown", [
    (b"[" * 200_000 + b"]" * 200_000, "text"),   # used to be a 500: json.loads raised RecursionError
    (b'{"logs": [{"a": ' + b"[" * 60_000 + b"]" * 60_000 + b"}]}", "text"),  # 500 too: jsonify gave up
    (b'[1, 2]', "text"),                          # valid JSON that isn't an object
    (b'{"logs": [{"a": ' + b"1" * 5000 + b"}]}", "text"),  # a ValueError past the 4300-digit limit
    (b'{"logs": [{"a": NaN}]}', "text"),          # jsonify would write NaN, which the browser can't parse
    (b'{"logs": "x"}', "dict"),                   # an object is passed on as is; the console copes
])
def test_admin_can_open_a_report_stored_before_the_submit_check(diary, raw, shown):
    """Reports already in the table were never checked: each must still open, so it can be deleted."""
    fid = _store_report(raw)
    admin = admin_headers(diary)
    resp = diary.get(f"{ADMIN}/feedback/{fid}", headers=admin)
    assert resp.status_code == 200
    # Strict JSON, as the browser parses it: no NaN or Infinity.
    json.loads(resp.get_data(as_text=True), parse_constant=lambda name: pytest.fail(f"{name} in the answer"))
    logs = resp.get_json()["logs"]
    if shown == "text":
        assert set(logs) == {"text"} and logs["text"].startswith(raw[:5].decode())
    else:
        assert logs == {"logs": "x"}
    assert diary.delete(f"{ADMIN}/feedback/{fid}", headers=admin).status_code == 200


def test_feedback_limit_counts_the_data_so_deleting_frees_room(monkeypatch, diary_env, db_clean):
    """The table file doesn't shrink after a DELETE (only VACUUM FULL does that), so the limit counts the
    data itself: once the reports are deleted, attachments are taken again."""
    import os

    from apps.all_mo_diary import db, feedback
    from router.root import build
    from shared import google_auth
    from tests.all_mo_diary.conftest import fake_verify

    monkeypatch.setattr(google_auth, "verify", fake_verify)
    client = build(environ={**diary_env, "ALL_MO_DIARY__FEEDBACK_TABLE_LIMIT_MB": "1"}).test_client()
    client.get(f"{ADMIN}/me")  # loads the app, and with it the 1 MB limit
    _store_report(b"", email="old@example.com", filler=os.urandom(1024 * 1024))  # incompressible 1 MiB
    with db.connection() as conn:
        with conn.cursor() as cur:
            assert feedback.over_limit(cur)
    log = _gz64(APP_LOG_BUNDLE)
    full = client.post(FEEDBACK, json=_feedback(kind="problem", attachment=log), headers=pass_for("a"))
    assert full.status_code == 201 and full.get_json()["attachment_dropped"] is True

    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM feedback WHERE email = 'old@example.com'")
    resp = client.post(FEEDBACK, json=_feedback(kind="problem", attachment=log), headers=pass_for("b"))
    assert resp.status_code == 201 and resp.get_json()["attachment_dropped"] is False


def test_feedback_snapshots_count_toward_the_limit(diary):
    from apps.all_mo_diary import db, feedback

    with db.connection() as conn:
        with conn.cursor() as cur:
            empty = feedback.data_bytes(cur)
    big = {"diaries": 3, "pad": "".join(uuid.uuid4().hex for _ in range(500))}  # hardly compressible
    assert diary.post(FEEDBACK, json=_feedback(snapshot=big), headers=pass_for()).status_code == 201
    with db.connection() as conn:
        with conn.cursor() as cur:
            assert feedback.data_bytes(cur) - empty > 5000
    admin = admin_headers(diary)
    assert diary.get(f"{ADMIN}/overview", headers=admin).get_json()["feedback_table_mb"] >= 0


def test_feedback_attachment_is_checked_after_the_attempt_is_counted(diary):
    """Unpacking and walking a bundle is the costly part: one that fails the check still uses an attempt."""
    from apps.all_mo_diary import routes

    bad = _gz64(b'{"logs": [null]}')
    for _ in range(routes.FEEDBACK_ATTEMPTS_PER_DAY):
        resp = diary.post(FEEDBACK, json=_feedback(kind="problem", attachment=bad), headers=pass_for("u-many"))
        assert resp.status_code == 400
    resp = diary.post(FEEDBACK, json=_feedback(kind="problem", attachment=_gz64(APP_LOG_BUNDLE)),
                      headers=pass_for("u-many"))
    assert resp.status_code == 429


def test_feedback_attachment_waits_its_turn_and_is_503_when_it_can_t(diary, monkeypatch):
    """One bundle is unpacked at a time in the whole process, whichever app it came to (here: another
    app holds the slot); 503 (not 400) keeps the report queued in the app."""
    from shared import feedback_logs

    monkeypatch.setattr(feedback_logs, "WAIT_SECONDS", 0.05)
    assert feedback_logs._parsing.acquire(timeout=1)
    try:
        resp = diary.post(FEEDBACK, json=_feedback(kind="problem", attachment=_gz64(APP_LOG_BUNDLE)),
                          headers=pass_for("u-busy"))
    finally:
        feedback_logs._parsing.release()
    assert resp.status_code == 503 and resp.get_json()["code"] == "busy"
    resp = diary.post(FEEDBACK, json=_feedback(kind="problem", attachment=_gz64(APP_LOG_BUNDLE)),
                      headers=pass_for("u-busy"))
    assert resp.status_code == 201


# ── Admin session limit; the system page sees a stale app config ──

def test_admin_session_ends_180_days_after_sign_in_even_when_in_use(diary):
    from apps.all_mo_diary import auth, config, db

    assert config.get().session_max_days == 180
    admin = admin_headers(diary)
    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE admin_sessions SET created_at = now() - interval '179 days', last_seen_at = now()")
    auth.admin.forget_all()
    assert diary.get(f"{ADMIN}/me", headers=admin).status_code == 200
    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE admin_sessions SET created_at = now() - interval '181 days', last_seen_at = now()")
    auth.admin.forget_all()
    assert diary.get(f"{ADMIN}/me", headers=admin).status_code == 401


def test_system_page_sees_a_stale_app_config_in_the_cache(diary, monkeypatch):
    from apps.all_mo_diary import cache

    admin = admin_headers(diary)
    assert diary.put(f"{ADMIN}/app-config", json={"announcement": "一"}, headers=admin).status_code == 200
    assert diary.get(f"{ADMIN}/overview", headers=admin).get_json()["cache_consistent"] is True
    reload = cache.public.reload

    def down():
        raise RuntimeError("down")

    monkeypatch.setattr(cache.public, "reload", down)
    assert diary.put(f"{ADMIN}/app-config", json={"announcement": "二"}, headers=admin).status_code == 200
    overview = diary.get(f"{ADMIN}/overview", headers=admin).get_json()
    assert overview["cache_consistent"] is False, "the font versions agree, but the app config doesn't"
    assert overview["cache"]["app_config_updated_at"] != overview["app_config_updated_at"]
    monkeypatch.setattr(cache.public, "reload", reload)
    assert diary.post(f"{ADMIN}/cache/reload", headers=admin).status_code == 200
    assert diary.get(f"{ADMIN}/overview", headers=admin).get_json()["cache_consistent"] is True


def test_a_failed_cache_reload_is_reported_not_taken_for_a_failed_save(diary, monkeypatch):
    from apps.all_mo_diary import cache

    admin = admin_headers(diary)
    assert diary.put(f"{ADMIN}/app-config", json={"announcement": "一"}, headers=admin).get_json()["cache_reloaded"] is True
    reload = cache.public.reload

    def down():
        raise RuntimeError("down")

    monkeypatch.setattr(cache.public, "reload", down)
    saved = diary.put(f"{ADMIN}/app-config", json={"announcement": "二"}, headers=admin)
    assert saved.status_code == 200
    assert saved.get_json()["announcement"] == "二" and saved.get_json()["cache_reloaded"] is False
    assert _check(diary).get_json()["announcement"] == "一", "the old copy is still served"
    monkeypatch.setattr(cache.public, "reload", reload)
    assert diary.post(f"{ADMIN}/cache/reload", headers=admin).status_code == 200
    assert _check(diary).get_json()["announcement"] == "二"



def test_a_log_bundle_with_a_lone_surrogate_is_kept_and_opens_as_text(diary):
    """Dart writes half an emoji as "\\ude00". Refused, the app would delete the report (400); stored,
    the console used to get a 500 opening it (jsonify can't encode it)."""
    from tests.shared.test_feedback_logs import BUNDLE_WITH_LONE_SURROGATE

    report = _feedback(kind="problem", attachment=_gz64(BUNDLE_WITH_LONE_SURROGATE))
    assert diary.post(FEEDBACK, json=report, headers=pass_for()).status_code == 201
    resp = diary.get(f"{ADMIN}/feedback/{report['id']}", headers=admin_headers(diary))
    assert resp.status_code == 200 and "\\ude00" in resp.get_json()["logs"]["text"]


# ── Two people changing the same thing ──

def test_a_save_leaves_what_someone_else_changed_since_the_page_was_drawn(diary):
    admin = admin_headers(diary)
    before = diary.get(f"{ADMIN}/app-config", headers=admin).get_json()

    def save(**body):
        return diary.put(f"{ADMIN}/app-config", json=body, headers=admin)

    assert save(min_app_version="2.0.0", was={"min_app_version": before["min_app_version"]}).status_code == 200
    # Another page, drawn before that: it changes the announcement only.
    other = save(announcement="週末維護", was={"announcement": ""})
    assert other.status_code == 200 and other.get_json()["min_app_version"] == "2.0.0"
    # A third one has changed the same field.
    refused = save(announcement="不維護了", force_reason="原因", was={"announcement": "", "force_reason": ""})
    assert refused.status_code == 409 and refused.get_json()["code"] == "conflict"
    assert "「公告」" in refused.get_json()["error"]
    now = diary.get(f"{ADMIN}/app-config", headers=admin).get_json()
    assert (now["announcement"], now["force_reason"]) == ("週末維護", ""), "nothing of a refused save is kept"
    assert save(announcement="週末維護", was={"announcement": ""}).status_code == 200, "the same save sent again"
    assert save(announcement="沒有附上原本的內容").status_code == 200
    assert save(announcement="x", was="y").status_code == 400


def test_a_report_someone_else_has_handled_meanwhile_keeps_their_status_and_note(diary):
    report = _feedback()
    assert diary.post(FEEDBACK, json=report, headers=pass_for()).status_code == 201
    admin = admin_headers(diary)

    def save(**body):
        return diary.patch(f"{ADMIN}/feedback/{report['id']}", json=body, headers=admin)

    assert save(status="done", was={"status": "new"}).status_code == 200
    assert save(admin_note="回信了", was={"admin_note": ""}).status_code == 200
    refused = save(admin_note="再問一次", was={"admin_note": ""})
    assert refused.status_code == 409 and "「處理備註」" in refused.get_json()["error"]
    now = diary.get(f"{ADMIN}/feedback/{report['id']}", headers=admin).get_json()
    assert (now["status"], now["admin_note"]) == ("done", "回信了")
    missing = diary.patch(f"{ADMIN}/feedback/{uuid.uuid4()}", json={"status": "done", "was": {"status": "new"}}, headers=admin)
    assert missing.status_code == 404


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e400"])
def test_feedback_snapshot_with_a_number_json_cannot_hold_is_400(diary, number):
    body = json.dumps(_feedback(snapshot={"free": "NUMBER"})).replace('"NUMBER"', number)
    resp = diary.post(FEEDBACK, data=body, content_type="application/json", headers=pass_for())
    assert resp.status_code == 400 and resp.get_json()["code"] == "bad_request"
