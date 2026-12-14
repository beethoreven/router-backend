"""每日檢查回報的最新 App 版本(GitHub 是假的,不會真的連出去)。"""

from __future__ import annotations

import dataclasses

import pytest
import requests

from apps.mama_fufood import config, latest_release
from tests.mama_fufood.conftest import pass_headers

PAGE = "https://github.com/owner/app/releases"


class _Resp:
    def __init__(self, status, location=""):
        self.status_code = status
        self.headers = {"Location": location} if location else {}


@pytest.fixture
def github(monkeypatch):
    class Fake:
        latest = _Resp(302, f"{PAGE}/tag/v3.5.0")
        apk = _Resp(302, "https://files.example/x")
        calls: list = []

        def head(self, url, allow_redirects=True, timeout=None):
            assert allow_redirects is False and timeout
            self.calls.append(url)
            answer = self.latest if url.endswith("/latest") else self.apk
            if isinstance(answer, Exception):
                raise answer
            return answer

    fake = Fake()
    fake.calls = []
    monkeypatch.setattr(latest_release.requests, "head", fake.head)
    return fake


@pytest.fixture(autouse=True)
def _settings():
    before = config.get()
    latest_release.reset()
    config.set_current(dataclasses.replace(before, app_repo="owner/app", start_cache_loader=True))
    yield
    config.set_current(before)
    latest_release.reset()


def test_the_first_question_already_gets_the_answer(github):
    assert latest_release.current() == "3.5.0"
    assert github.calls == [f"{PAGE}/latest", f"{PAGE}/download/v3.5.0/mama-fufood-3.5.0.apk"]
    latest_release.current()
    assert len(github.calls) == 2, "還新的,不再查"


@pytest.mark.parametrize("latest, apk", [
    (_Resp(404), None),
    (_Resp(302, "https://github.com/owner/app/releases"), None),
    (_Resp(302, f"{PAGE}/tag/nightly"), None),
    (_Resp(302, f"{PAGE}/tag/v3.5"), None),
    (_Resp(429), None),
    (requests.Timeout(), None),
    (None, _Resp(404)),
    (None, requests.ConnectionError()),
], ids=["missing", "no-release", "tag-not-a-version", "short-tag", "too-many", "timeout", "no-apk", "offline"])
def test_anything_unexpected_is_not_known(github, latest, apk):
    if latest is not None:
        github.latest = latest
    if apk is not None:
        github.apk = apk
    assert latest_release.current() is None


def test_a_failed_refresh_keeps_the_last_good_version(github, monkeypatch):
    assert latest_release.current() == "3.5.0"
    monkeypatch.setattr(latest_release, "_fetched_at", -10**9)
    github.latest = requests.Timeout()
    latest_release.refresh_now()
    assert len(github.calls) == 3
    assert latest_release.current() == "3.5.0"


def test_the_check_reports_it(client, db, github, monkeypatch):
    body = {"app_version": "3.4.0", "datasets": {}}
    resp = client.post("/api/v1/check", json=body, headers=pass_headers())
    assert resp.status_code == 200, resp.get_json()
    assert resp.get_json()["latest_version"] is None, "測試設定關掉背景載入,不會自己連出去"
    assert github.calls == []
    monkeypatch.setattr(latest_release, "_version", "3.5.0")
    assert client.post("/api/v1/check", json=body, headers=pass_headers()).get_json()["latest_version"] == "3.5.0"
