"""寶寶走走的 app 本身：缺設定時的行為、CORS、/ready、/api/meta、設定的檢查。"""

from __future__ import annotations

import pytest

from router.settings import ConfigError, load_all
from tests.way_for_fun.conftest import ENV, ORIGIN, PREFIX


def test_loads_with_no_settings_and_every_request_answers_not_configured(make_service):
    service = make_service({})
    client = service.test_client()
    resp = client.get(f"{PREFIX}/api/meta")
    assert resp.status_code == 503 and resp.get_json()["code"] == "not_configured"
    # 整個 router 仍然是準備好的：只有這個 app 缺設定。
    ready = client.get("/ready")
    assert ready.status_code == 200
    assert ready.get_json()["apps"]["way-for-fun"] == {"loaded": True, "error": None}


def test_ready_names_the_missing_settings_and_never_their_values(make_service):
    env = {"WAY_FOR_FUN__GOOGLE_MAPS_API_KEY": "secret-value-123"}
    resp = make_service(env).test_client().get(f"{PREFIX}/ready")
    body = resp.get_json()
    assert resp.status_code == 503
    assert body["missing"] == ["WAY_FOR_FUN__DATABASE_URL", "WAY_FOR_FUN__ALLOWED_ORIGINS", "WAY_FOR_FUN__FAMILY_KEY"]
    assert "secret-value-123" not in resp.get_data(as_text=True)


def test_ready_is_503_until_the_cache_is_loaded(client):
    resp = client.get("/ready")
    body = resp.get_json()
    assert resp.status_code == 503
    assert body["missing"] == [] and body["cache"]["loaded"] is False


def test_meta_works_before_any_data_is_loaded(client):
    resp = client.get("/api/meta")
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["data_loaded"] is False
    keys = [s["key"] for s in body["sources"]]
    assert keys == ["tourism", "museum", "parent_child", "holidays"]
    assert all(s["license"]["url"] == "https://data.gov.tw/license" for s in body["sources"])
    assert all(s["imported_at"] is None for s in body["sources"])


def test_cors_allows_only_the_configured_origin(client):
    ok = client.get("/api/meta", headers={"Origin": ORIGIN})
    assert ok.headers.get("Access-Control-Allow-Origin") == ORIGIN
    other = client.get("/api/meta", headers={"Origin": "https://evil.example"})
    assert "Access-Control-Allow-Origin" not in other.headers


def test_preflight_is_answered_even_when_settings_are_missing(make_service):
    env = {"WAY_FOR_FUN__ALLOWED_ORIGINS": ORIGIN}
    resp = make_service(env).test_client().options(
        f"{PREFIX}/api/meta", headers={"Origin": ORIGIN, "Access-Control-Request-Method": "GET"})
    assert resp.status_code == 200
    assert resp.headers.get("Access-Control-Allow-Origin") == ORIGIN


def test_unknown_paths_answer_json_404(client):
    resp = client.get("/api/nothing-here")
    assert resp.status_code == 404 and resp.get_json()["code"] == "http_404"


def test_an_unprefixed_google_key_stops_the_service():
    with pytest.raises(ConfigError, match="GOOGLE_MAPS_API_KEY is set without an app prefix"):
        load_all(["way-for-fun"], {"GOOGLE_MAPS_API_KEY": "x"})


def test_an_unprefixed_anthropic_key_does_not_stop_the_service():
    """很多人的 shell 本來就有 ANTHROPIC_API_KEY；它不在 PER_APP_KEYS，不能讓服務起不來。"""
    settings = load_all(["way-for-fun"], dict(ENV, ANTHROPIC_API_KEY="sk-from-shell"))
    assert settings["way-for-fun"].text("ANTHROPIC_API_KEY") == ""


def test_secrets_stay_out_of_repr():
    from apps.way_for_fun.config import WayForFunConfig

    settings = load_all(["way-for-fun"], dict(ENV, WAY_FOR_FUN__ANTHROPIC_API_KEY="sk-local-only"))
    cfg = WayForFunConfig.from_settings(settings["way-for-fun"])
    text = repr(cfg)
    assert "test-maps-key" not in text and "sk-local-only" not in text and "nobody@" not in text
    assert ENV["WAY_FOR_FUN__FAMILY_KEY"] not in text
    assert cfg.anthropic_api_key == "sk-local-only"


def test_a_non_number_limit_is_a_config_error():
    from apps.way_for_fun.config import WayForFunConfig

    settings = load_all(["way-for-fun"], dict(ENV, WAY_FOR_FUN__PLAN_DAILY_LIMIT="lots"))
    with pytest.raises(ConfigError, match="WAY_FOR_FUN__PLAN_DAILY_LIMIT"):
        WayForFunConfig.from_settings(settings["way-for-fun"])
