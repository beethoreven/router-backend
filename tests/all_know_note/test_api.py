"""Daily check, fonts, feedback and the admin console, against a real (local) Postgres."""

from __future__ import annotations

import base64
import gzip
import time
import uuid

import pytest

from tests.all_know_note.conftest import admin_headers, pass_for

CHECK = "/all-know-note/api/v1/check"
FEEDBACK = "/all-know-note/api/v1/feedback"
ADMIN = "/all-know-note/api/admin"


def _check(client, headers=None, **body):
    data = {"app_version": "0.1.0", "platform": "android", "fonts_version": None, **body}
    return client.post(CHECK, json=data, headers=headers if headers is not None else pass_for())


def _feedback(fid=None, **extra):
    return {"id": fid or str(uuid.uuid4()), "kind": "suggestion", "description": "很好用",
            "device_time": "2026-11-11T12:00:00+08:00", "install_id": str(uuid.uuid4()), "app_version": "0.1.0",
            "build_number": "10", "device_model": "Pixel", "os_version": "Android 15", "snapshot": {"notes": 3},
            **extra}


# ── Daily check ───────────────────────────────────────────────

def test_check_needs_our_pass(client):
    assert _check(client, headers={}).status_code == 401
    assert _check(client, headers={"Authorization": "Bearer tok:u1:me@example.com"}).status_code == 401


def test_check_reports_versions_fonts_and_forced_update(client):
    body = _check(client).get_json()
    assert body["force_update"] is False and body["fonts"] == {"status": "none"}
    admin = admin_headers(client)
    assert client.put(f"{ADMIN}/app-config", json={"min_app_version": "0.2.0", "force_reason": "修正嚴重問題"},
                     headers=admin).status_code == 200
    body = _check(client).get_json()
    assert body["force_update"] is True and body["force_reason"] == "修正嚴重問題"
    assert _check(client, app_version="0.2.0").get_json()["force_update"] is False


def test_check_bad_body_is_400(client):
    assert _check(client, platform="windows").status_code == 400
    assert _check(client, app_version="1.0").status_code == 400


def test_check_daily_limit(client):
    for _ in range(10):
        assert _check(client).status_code == 200
    resp = _check(client)
    assert resp.status_code == 429 and resp.get_json()["code"] == "daily_limit"
    assert _check(client, headers=pass_for("other")).status_code == 200


def test_old_pass_is_renewed(client):
    old = pass_for(now=time.time() - 40 * 86400)
    body = _check(client, headers=old).get_json()
    assert body["session_token"].startswith("akn1.") and body["session_expires_at"] > time.time()
    assert "session_token" not in _check(client).get_json()


# ── Fonts (admin) → check ─────────────────────────────────────

def _font_file_info(name="font-1-abcd.otf.gz"):
    return {"file_name": name, "download_url": f"https://github.com/owner/fonts/releases/download/fonts/{name}",
            "download_bytes": 100, "download_sha256": "a" * 64, "font_bytes": 200, "font_sha256": "b" * 64}


def test_fonts_publish_flow_and_check(client, monkeypatch):
    from apps.all_know_note import github_release

    admin = admin_headers(client)
    font_id = client.post(f"{ADMIN}/fonts", json={"name": "霞鶩文楷 TC", "sort": 1, "licensed": True},
                         headers=admin).get_json()["id"]
    resp = client.post(f"{ADMIN}/fonts/publish", headers=admin)
    assert resp.status_code == 400  # nothing uploaded yet
    monkeypatch.setattr(github_release, "upload", lambda stream, length, fid, repo, token: _font_file_info())
    resp = client.post(f"{ADMIN}/fonts/{font_id}/file", data=b"x" * 10, headers={**admin, "Content-Type": "application/gzip"})
    assert resp.status_code == 200, resp.get_json()
    published = client.post(f"{ADMIN}/fonts/publish", headers=admin).get_json()
    assert published["count"] == 1 and published["cache_reloaded"] is True

    body = _check(client).get_json()
    assert body["fonts"]["status"] == "updated"
    font = body["fonts"]["content"]["fonts"][0]
    assert font["name"] == "霞鶩文楷 TC" and font["licensed"] is True and font["font_sha256"] == "b" * 64
    again = _check(client, fonts_version=body["fonts"]["version"]).get_json()
    assert again["fonts"] == {"status": "up_to_date", "version": body["fonts"]["version"]}

    # Published fonts can't be deleted, only disabled.
    assert client.delete(f"{ADMIN}/fonts/{font_id}", headers=admin).status_code == 400
    assert client.patch(f"{ADMIN}/fonts/{font_id}", json={"disabled": True}, headers=admin).status_code == 200


def test_font_name_validation(client):
    admin = admin_headers(client)
    assert client.post(f"{ADMIN}/fonts", json={"name": "  "}, headers=admin).status_code == 400
    assert client.post(f"{ADMIN}/fonts", json={"name": "字" * 41}, headers=admin).status_code == 400


# The statement the CNS11643 font site asks products to show for its fonts.
KAI_SOURCE = "來源：數位發展部，CNS11643中文標準交換碼全字庫網站，https://www.cns11643.gov.tw"
# What app versions from before the attribution key read from each published font.
KEYS_OLDER_APPS_READ = {"id", "name", "sort", "disabled", "licensed", "download_url", "download_bytes",
                        "download_sha256", "font_bytes", "font_sha256"}


def test_font_attribution_is_kept_as_written_and_published(client, monkeypatch):
    from apps.all_know_note import github_release

    admin = admin_headers(client)
    monkeypatch.setattr(github_release, "upload", lambda stream, length, fid, repo, token: _font_file_info())
    kai = client.post(f"{ADMIN}/fonts", headers=admin,
                     json={"name": "全字庫正楷體", "sort": 1, "licensed": True, "attribution": f"  {KAI_SOURCE}\n"}
                     ).get_json()["id"]
    plain = client.post(f"{ADMIN}/fonts", json={"name": "沒有說明的字體", "sort": 2}, headers=admin).get_json()["id"]
    drafts = {f["id"]: f for f in client.get(f"{ADMIN}/fonts", headers=admin).get_json()["fonts"]}
    assert drafts[kai]["attribution"] == KAI_SOURCE, "kept as written; only the surrounding blank space goes"
    assert drafts[plain]["attribution"] == "", "optional: a font that needs no statement has none"

    notice = "Copyright 2021 The Example Project Authors\nSIL Open Font License 1.1"
    assert client.patch(f"{ADMIN}/fonts/{plain}", json={"attribution": notice}, headers=admin).status_code == 200
    for font_id in (kai, plain):
        assert client.post(f"{ADMIN}/fonts/{font_id}/file", data=b"x" * 10,
                          headers={**admin, "Content-Type": "application/gzip"}).status_code == 200
    assert client.post(f"{ADMIN}/fonts/publish", headers=admin).get_json()["count"] == 2

    published = {f["id"]: f for f in _check(client).get_json()["fonts"]["content"]["fonts"]}
    assert published[kai]["attribution"] == KAI_SOURCE
    assert published[plain]["attribution"] == notice, "line breaks inside the statement stay"
    assert KEYS_OLDER_APPS_READ <= set(published[kai]), "the new key is added; none that older apps read is gone"
    assert published[kai]["licensed"] is True and published[kai]["name"] == "全字庫正楷體"

    # Clearing it is an edit like any other, and the next publish carries the empty value.
    assert client.patch(f"{ADMIN}/fonts/{plain}", json={"attribution": ""}, headers=admin).status_code == 200
    client.post(f"{ADMIN}/fonts/publish", headers=admin)
    published = {f["id"]: f for f in _check(client).get_json()["fonts"]["content"]["fonts"]}
    assert published[plain]["attribution"] == "" and published[kai]["attribution"] == KAI_SOURCE


def test_font_attribution_validation(client):
    admin = admin_headers(client)
    assert client.post(f"{ADMIN}/fonts", json={"name": "字體", "attribution": "字" * 501}, headers=admin).status_code == 400
    assert client.post(f"{ADMIN}/fonts", json={"name": "字體", "attribution": 5}, headers=admin).status_code == 400
    font_id = client.post(f"{ADMIN}/fonts", json={"name": "字體", "attribution": "字" * 500}, headers=admin).get_json()["id"]
    for bad in ("字" * 501, None, ["來源"], True):
        resp = client.patch(f"{ADMIN}/fonts/{font_id}", json={"attribution": bad}, headers=admin)
        assert resp.status_code == 400 and resp.get_json()["code"] == "invalid", bad
    saved = client.get(f"{ADMIN}/fonts", headers=admin).get_json()["fonts"][0]
    assert saved["attribution"] == "字" * 500, "a rejected edit leaves the saved text alone"


# ── Feedback ──────────────────────────────────────────────────

def test_feedback_received_duplicate_and_limit(client):
    fb = _feedback()
    assert client.post(FEEDBACK, json=fb, headers=pass_for()).status_code == 201
    dup = client.post(FEEDBACK, json=fb, headers=pass_for())
    assert dup.status_code == 200 and dup.get_json()["status"] == "duplicate"
    assert client.post(FEEDBACK, json=fb, headers=pass_for("x", "x@example.com")).status_code == 409
    assert client.post(FEEDBACK, json=_feedback(), headers=pass_for()).status_code == 201
    assert client.post(FEEDBACK, json=_feedback(), headers=pass_for()).status_code == 201
    assert client.post(FEEDBACK, json=_feedback(), headers=pass_for()).status_code == 429


def test_feedback_attachment_rules(client):
    log = base64.b64encode(gzip.compress(b'{"lines": []}')).decode()
    assert client.post(FEEDBACK, json=_feedback(attachment=log), headers=pass_for()).status_code == 400  # suggestion
    resp = client.post(FEEDBACK, json=_feedback(kind="problem", attachment=log), headers=pass_for())
    assert resp.status_code == 201
    bomb = base64.b64encode(gzip.compress(b"0" * (5 * 1024 * 1024))).decode()
    assert client.post(FEEDBACK, json=_feedback(kind="problem", attachment=bomb), headers=pass_for()).status_code == 413


def test_admin_feedback_management(client):
    log = base64.b64encode(gzip.compress(b'{"lines": ["auth.signed_in"]}')).decode()
    fid = _feedback(kind="problem", attachment=log)["id"]
    client.post(FEEDBACK, json=_feedback(fid, kind="problem", attachment=log), headers=pass_for())
    admin = admin_headers(client)
    listing = client.get(f"{ADMIN}/feedback", headers=admin).get_json()
    assert listing["total"] == 1 and listing["items"][0]["email"] == "me@example.com"
    item = client.get(f"{ADMIN}/feedback/{fid}", headers=admin).get_json()
    assert item["logs"] == {"lines": ["auth.signed_in"]}
    assert client.patch(f"{ADMIN}/feedback/{fid}", json={"status": "done"}, headers=admin).status_code == 200
    assert client.patch(f"{ADMIN}/feedback/{fid}", json={"status": "??"}, headers=admin).status_code == 400
    assert client.post(f"{ADMIN}/feedback/delete-by-email", json={"email": "me@example.com"},
                      headers=admin).get_json() == {"deleted": 1}


# ── Admin sign-in and admins ──────────────────────────────────

def test_admin_routes_need_an_admin_session(client):
    assert client.get(f"{ADMIN}/overview").status_code == 401
    assert client.get(f"{ADMIN}/overview", headers={"Authorization": "Bearer " + "0" * 64}).status_code == 401
    resp = client.post(f"{ADMIN}/login", json={"credential": "tok:u9:someone@example.com"})
    assert resp.status_code == 403


def test_admins_add_remove_and_revocation(client):
    admin = admin_headers(client)
    assert client.post(f"{ADMIN}/admins", json={"email": "Second@Example.com", "note": "第二位管理員"},
                      headers=admin).status_code == 201
    second = admin_headers(client, "second@example.com")
    assert client.get(f"{ADMIN}/me", headers=second).get_json() == {"email": "second@example.com"}
    assert client.delete(f"{ADMIN}/admins/second@example.com", headers=admin).status_code == 200
    assert client.get(f"{ADMIN}/me", headers=second).status_code == 401
    assert client.delete(f"{ADMIN}/admins/admin@example.com", headers=admin).status_code == 400


def test_app_config_validation(client):
    admin = admin_headers(client)
    assert client.put(f"{ADMIN}/app-config", json={"min_app_version": "1"}, headers=admin).status_code == 400
    assert client.put(f"{ADMIN}/app-config", json={"update_url": "http://x"}, headers=admin).status_code == 400
    ok = client.put(f"{ADMIN}/app-config", json={"announcement": "週末維護"}, headers=admin)
    assert ok.status_code == 200 and ok.get_json()["announcement"] == "週末維護"


def test_a_failed_cache_reload_is_reported_not_taken_for_a_failed_save(client, monkeypatch):
    from apps.all_know_note import cache

    admin = admin_headers(client)
    assert client.put(f"{ADMIN}/app-config", json={"announcement": "一"}, headers=admin).get_json()["cache_reloaded"] is True
    reload = cache.public.reload

    def down():
        raise RuntimeError("down")

    monkeypatch.setattr(cache.public, "reload", down)
    saved = client.put(f"{ADMIN}/app-config", json={"announcement": "二"}, headers=admin)
    assert saved.status_code == 200
    assert saved.get_json()["announcement"] == "二" and saved.get_json()["cache_reloaded"] is False
    assert _check(client).get_json()["announcement"] == "一", "the old copy is still served"
    monkeypatch.setattr(cache.public, "reload", reload)
    assert client.post(f"{ADMIN}/cache/reload", headers=admin).status_code == 200
    assert _check(client).get_json()["announcement"] == "二"


def test_cors_only_for_the_admin_console(client):
    resp = client.options(f"{ADMIN}/overview", headers={"Origin": "http://localhost:8011",
                                                       "Access-Control-Request-Method": "GET"})
    assert resp.headers.get("Access-Control-Allow-Origin") == "http://localhost:8011"
    resp = client.options(f"{ADMIN}/overview", headers={"Origin": "https://evil.example",
                                                       "Access-Control-Request-Method": "GET"})
    assert "Access-Control-Allow-Origin" not in resp.headers


@pytest.mark.parametrize("path", ["/all-know-note/api/v1/check", "/all-know-note/api/v1/feedback"])
def test_forged_pass_never_touches_the_database(path, monkeypatch, note_env, db_clean):
    """A well-formed but forged pass is rejected before any database connection."""
    from apps.all_know_note import db
    from router.root import build

    monkeypatch.setattr(db, "connection", lambda: pytest.fail("touched the database"))
    monkeypatch.setattr(db.database, "connection", lambda: pytest.fail("touched the database"))
    client = build(environ=note_env).test_client()
    resp = client.post(path, json={}, headers={"Authorization": "Bearer akn1.eyJ2IjoxfQ.forged"})
    assert resp.status_code in (400, 401)
