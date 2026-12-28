"""App 版本:強制更新與新版本提醒。"""

from __future__ import annotations

import psycopg
import pytest

from apps.find_my_family import versions


REPO = "beethoreven/find-my-family-app"
RELEASES = f"https://github.com/{REPO}/releases"


@pytest.fixture
def app_repo(client, monkeypatch):
    """設定 App 的 repo;不連 GitHub 查最新版本。"""
    from apps.find_my_family import config

    client.get("/ready")  # 先載入 app,設定才不會被蓋掉
    monkeypatch.setattr(config, "_current", config.FindMyFamilyConfig(**{**config.get().__dict__, "app_repo": REPO}))
    monkeypatch.setattr("apps.find_my_family.latest_release.current", lambda: None)


def _me(client, headers, version="0.2.0", platform="android"):
    return client.get(f"/api/v1/me?platform={platform}&app_version={version}", headers=headers).get_json()


def _set(client, admin, **body):
    return client.put("/api/v1/admin/app-versions/android", headers=admin,
                      json={"min_version": "0.0.0", "force_reason": "", "update_url": "", **body})


def test_parse_version():
    assert versions.parse_version("0.2.0") == (0, 2, 0)
    assert versions.parse_version("10.20.3") == (10, 20, 3)
    for bad in ("1.2", "01.2.3", "1.2.3.4", "a.b.c", "", None, 3, "1000.0.0"):
        assert versions.parse_version(bad) is None, bad


def test_no_force_by_default(client, mom):
    _, h = mom
    app = _me(client, h)["app"]
    assert app["force"] is False and app["min_version"] == "0.0.0" and app["latest_version"] is None


def test_website_gets_no_app_block(client, mom):
    _, h = mom
    assert "app" not in client.get("/api/v1/me", headers=h).get_json()
    assert "app" not in _me(client, h, version="garbage")
    assert "app" not in _me(client, h, platform="windows")


def test_force_update_and_reason(client, admin, mom, app_repo):
    _, h = mom
    assert _set(client, admin, min_version="0.3.0", force_reason="修正背景回報會停止的問題",
                update_url=f"{RELEASES}/tag/v0.3.0").status_code == 200
    app = _me(client, h, version="0.2.0")["app"]
    assert app["force"] is True and app["force_reason"] == "修正背景回報會停止的問題"
    assert app["update_url"] == f"{RELEASES}/tag/v0.3.0"
    assert _me(client, h, version="0.3.0")["app"]["force"] is False
    assert _me(client, h, version="0.10.0")["app"]["force"] is False, "比數字,不是比字串"
    # 只擋 App 的畫面,API 照常:被擋的人背景回報不受影響。
    assert client.post("/api/v1/heartbeat", headers=h, json={"source": "android"}).status_code == 200


def test_force_is_per_platform(client, admin, mom):
    _, h = mom
    _set(client, admin, min_version="9.0.0")
    assert _me(client, h, platform="ios")["app"]["force"] is False


def test_default_update_url_points_at_the_release_page(client, admin, mom, app_repo):
    _, h = mom
    assert _me(client, h)["app"]["update_url"] == f"{RELEASES}/latest"


NOT_OUR_RELEASE = [
    f"https://github.com/{REPO}/../../someone-else/repo/releases/latest",
    f"https://github.com/{REPO}/%2e%2e/%2e%2e/someone-else/repo/releases/latest",
    f"https://github.com/{REPO}/issues/1",
    f"https://github.com.evil.example/{REPO}/releases/latest",
    f"https://user:pass@github.com/{REPO}/releases/latest",
    f"https://github.com@evil.example/{REPO}/releases/latest",
    f"https://github.com:444/{REPO}/releases/latest",
    f"http://github.com/{REPO}/releases/latest",
    f"{RELEASES}/latest?x=1",
    f"{RELEASES}/latest#x",
    f"{RELEASES}/latest/",
    f"{RELEASES}/latest\nx",
    f"{RELEASES}/tag/v1.2",
    f"{RELEASES}/download/v0.3.0/find-my-family-0.3.0.apk",
]


@pytest.mark.parametrize("url", NOT_OUR_RELEASE)
def test_only_our_own_release_page_is_accepted(client, admin, app_repo, url):
    resp = _set(client, admin, update_url=url)
    assert resp.status_code == 400 and resp.get_json()["code"] == "bad_url"


def test_a_bad_link_already_in_the_database_is_not_handed_to_the_app(client, admin, mom, app_repo, db):
    from apps.find_my_family.state import family

    _, h = mom
    with psycopg.connect(db) as conn:
        conn.execute("UPDATE app_versions SET update_url = %s WHERE platform = 'android'", (NOT_OUR_RELEASE[0],))
    family.reload()
    assert _me(client, h)["app"]["update_url"] == f"{RELEASES}/latest"


def test_latest_version_only_when_newer(client, mom, monkeypatch):
    _, h = mom
    monkeypatch.setattr("apps.find_my_family.latest_release.current", lambda: "0.3.0")
    assert _me(client, h, version="0.2.0")["app"]["latest_version"] == "0.3.0"
    assert _me(client, h, version="0.3.0")["app"]["latest_version"] is None


@pytest.mark.parametrize("body", [
    {"min_version": "1.2"},
    {"min_version": "0.2.0", "update_url": "http://example.com"},
    {"min_version": "0.2.0", "force_reason": "長" * 301},
    {"min_version": "0.2.0", "force_reason": 3},
])
def test_admin_validation(client, admin, body):
    assert client.put("/api/v1/admin/app-versions/android", headers=admin, json=body).status_code == 400


def test_admin_lists_platforms_and_records_audit(client, admin):
    _set(client, admin, min_version="0.2.0", force_reason="測試")
    data = client.get("/api/v1/admin/app-versions", headers=admin).get_json()
    android = [p for p in data["platforms"] if p["platform"] == "android"][0]
    assert android["min_version"] == "0.2.0" and android["updated_by"] == "admin@example.com"
    assert {p["platform"] for p in data["platforms"]} == {"android", "ios"}
    assert client.put("/api/v1/admin/app-versions/windows", headers=admin, json={"min_version": "1.0.0"}).status_code == 404
    rows = client.get("/api/v1/admin/audit", headers=admin).get_json()["rows"]
    assert any(r["action"].endswith("update_app_version") and r["target"] == "android" for r in rows)


def test_me_with_versions_does_not_touch_the_database(client, mom, monkeypatch):
    from apps.find_my_family import db as app_db

    _, h = mom
    client.get("/api/v1/family", headers=h)  # 確保已載入

    def boom():
        raise AssertionError("must not touch the database")

    monkeypatch.setattr(app_db, "connection", boom)
    assert _me(client, h)["app"]["force"] is False


def test_latest_release_reads_the_redirect(monkeypatch):
    from apps.find_my_family import latest_release

    class Resp:
        def __init__(self, status, location=""):
            self.status_code, self.headers = status, {"Location": location}

    calls = []

    def head(url, **kw):
        calls.append(url)
        if url.endswith("/latest"):
            return Resp(302, "https://github.com/beethoreven/find-my-family-app/releases/tag/v0.3.0")
        return Resp(302)

    monkeypatch.setattr(latest_release.requests, "head", head)
    assert latest_release._fetch("beethoreven/find-my-family-app") == "0.3.0"
    assert calls[1].endswith("/download/v0.3.0/find-my-family-0.3.0.apk")


def test_a_save_changes_only_the_fields_it_sends(client, admin):
    was = {"min_version": "0.0.0", "force_reason": "", "update_url": ""}
    path = "/api/v1/admin/app-versions/android"
    assert client.put(path, headers=admin, json={"min_version": "0.3.0", "was": was}).status_code == 200
    assert client.put(path, headers=admin, json={"force_reason": "重大問題\n請更新", "was": was}).status_code == 200
    resp = client.put(path, headers=admin, json={"min_version": "0.4.0", "was": was})
    assert resp.status_code == 409 and "「最低可用版本」" in resp.get_json()["error"]
    data = client.get("/api/v1/admin/app-versions", headers=admin).get_json()
    android = [p for p in data["platforms"] if p["platform"] == "android"][0]
    assert (android["min_version"], android["force_reason"]) == ("0.3.0", "重大問題\n請更新")
    assert client.put(path, headers=admin, json={"was": was}).status_code == 400
