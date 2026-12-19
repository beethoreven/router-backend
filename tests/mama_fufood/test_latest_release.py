"""每日檢查回報的最新 App 版本(GitHub 是假的,不會真的連出去)。做法和 all-know-note、all-mo-diary 一樣:
API、背景更新、請求永遠不等 GitHub、Release 附有安裝檔才算數。"""

from __future__ import annotations

import dataclasses
import threading

import pytest
import requests

from apps.mama_fufood import config, latest_release
from tests.mama_fufood.conftest import pass_headers

BODY = {"app_version": "3.4.0", "platform": "android", "datasets": {}}


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _release(tag="v3.5.0", assets=("mama-fufood-3.5.0.apk",)):
    return {"tag_name": tag, "assets": [{"name": n} for n in assets]}


@pytest.fixture
def github(monkeypatch):
    """回 `github.answer`,並記下每一次呼叫。網頁轉址(HEAD)不該再用到。"""
    class Fake:
        answer = _Resp(200, _release())
        calls: list = []

        def get(self, url, headers=None, timeout=None):
            self.calls.append((url, headers, timeout))
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    fake = Fake()
    fake.calls = []
    monkeypatch.setattr(latest_release.requests, "get", fake.get)
    monkeypatch.setattr(latest_release.requests, "head", lambda *a, **k: pytest.fail("不該再查網頁的轉址"))
    return fake


@pytest.fixture(autouse=True)
def _settings(client, db):
    client.post("/api/v1/check", json=BODY, headers=pass_headers())  # 先讓 app 載入(設定在載入時才設好)
    before = config.get()
    latest_release.reset()
    config.set_current(dataclasses.replace(before, app_repo="owner/app", github_token=""))
    yield
    config.set_current(before)
    latest_release.reset()


def _check(client):
    resp = client.post("/api/v1/check", json=BODY, headers=pass_headers())
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def test_the_check_reports_the_newest_release_with_an_apk(client, github):
    latest_release.refresh_now()
    assert _check(client)["latest_version"] == "3.5.0"
    url, headers, timeout = github.calls[0]
    assert url == "https://api.github.com/repos/owner/app/releases/latest"
    assert "Authorization" not in headers and timeout == 10


def test_a_token_is_sent_when_set(client, github):
    config.set_current(dataclasses.replace(config.get(), github_token="gh-test-token"))
    latest_release.refresh_now()
    assert github.calls[0][1]["Authorization"] == "Bearer gh-test-token"
    assert "gh-test-token" not in repr(config.get())


def test_not_known_yet_is_null_and_costs_nothing_extra(client, github):
    """測試關掉背景更新:檢查本身從不連 GitHub。"""
    assert _check(client)["latest_version"] is None
    assert github.calls == []


@pytest.mark.parametrize("answer", [
    _Resp(403, {"message": "rate limit"}),
    _Resp(404, {"message": "Not Found"}),
    _Resp(200, ValueError("not json")),
    _Resp(200, _release(tag="nightly")),
    _Resp(200, _release(tag="v3.5")),
    _Resp(200, _release(assets=())),
    _Resp(200, _release(assets=("mama-fufood-3.4.0.apk",))),
    _Resp(200, ["not", "a", "release"]),
    requests.Timeout(),
    requests.ConnectionError(),
], ids=["rate-limited", "missing", "not-json", "tag-not-a-version", "short-tag", "no-apk", "other-apk",
        "not-an-object", "timeout", "offline"])
def test_anything_unexpected_reports_nothing(client, github, answer):
    github.answer = answer
    latest_release.refresh_now()
    assert _check(client)["latest_version"] is None


def test_a_failed_refresh_keeps_the_last_good_version(client, github, monkeypatch):
    latest_release.refresh_now()
    monkeypatch.setattr(latest_release, "_fetched_at", -10**9)  # 太舊
    github.answer = requests.Timeout()
    latest_release.refresh_now()
    assert len(github.calls) == 2
    assert _check(client)["latest_version"] == "3.5.0"


def test_a_fresh_value_is_not_fetched_again(client, github):
    latest_release.refresh_now()
    latest_release.refresh_now()
    assert len(github.calls) == 1


def test_no_repo_set_means_no_call(client, github):
    config.set_current(dataclasses.replace(config.get(), app_repo="", start_cache_loader=True))
    assert latest_release.current() is None
    assert github.calls == []


def test_a_stale_value_refreshes_in_the_background_without_waiting(client, github, monkeypatch):
    """剛啟動也不等:第一個檢查馬上拿到「不知道」,背景查完之後才有。"""
    config.set_current(dataclasses.replace(config.get(), start_cache_loader=True))
    release_github = threading.Event()
    started = threading.Event()
    real = github.get

    def slow_get(url, headers=None, timeout=None):
        started.set()
        release_github.wait(5)
        return real(url, headers=headers, timeout=timeout)

    monkeypatch.setattr(latest_release.requests, "get", slow_get)
    assert latest_release.current() is None, "馬上回答目前知道的"
    assert started.wait(5)
    assert latest_release.current() is None, "第二個請求也不等,也不再開一次查詢"
    release_github.set()
    for _ in range(100):
        if latest_release.current() == "3.5.0":
            break
        threading.Event().wait(0.02)
    assert latest_release.current() == "3.5.0"
    assert len(github.calls) == 1


def test_the_app_repo_comes_from_the_environment_only():
    """No repository written into the code: like the other apps, MAMA_FUFOOD__APP_REPO says where the
    releases are, and without it no newest version is reported."""
    from apps.mama_fufood.config import MamaFufoodConfig

    assert MamaFufoodConfig().app_repo == ""
