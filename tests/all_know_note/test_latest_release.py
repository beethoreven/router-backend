"""The newest app release offered by the daily check (GitHub is faked; nothing goes out)."""

from __future__ import annotations

import dataclasses
import threading

import pytest
import requests

from apps.all_know_note import config, latest_release
from tests.all_know_note.conftest import pass_for

CHECK = "/all-know-note/api/v1/check"


class _Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


def _release(tag="v2.0.1", assets=("all-know-note-2.0.1.apk",)):
    return {"tag_name": tag, "assets": [{"name": n} for n in assets]}


@pytest.fixture
def github(monkeypatch):
    """Answers with `github.answer` and records each call."""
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
    return fake


@pytest.fixture(autouse=True)
def _loaded(client):
    """The app (and its settings) loads on the first request to it."""
    _check(client)


def _check(client):
    return client.post(CHECK, json={"app_version": "2.0.0", "platform": "android", "fonts_version": None},
                       headers=pass_for())


def test_the_check_reports_the_newest_release_with_an_apk(client, github):
    latest_release.refresh_now()
    body = _check(client).get_json()
    assert body["latest_version"] == "2.0.1"
    url, headers, timeout = github.calls[0]
    assert url == "https://api.github.com/repos/owner/app/releases/latest"
    assert headers["Authorization"] == "Bearer gh-test-token" and timeout == 10


def test_not_known_yet_is_null_and_costs_nothing_extra(client, github):
    """With the background refresh off (tests), the check never calls GitHub itself."""
    body = _check(client).get_json()
    assert body["latest_version"] is None
    assert github.calls == []


@pytest.mark.parametrize("answer", [
    _Resp(403, {"message": "rate limit"}),
    _Resp(404, {"message": "Not Found"}),
    _Resp(200, ValueError("not json")),
    _Resp(200, _release(tag="nightly")),
    _Resp(200, _release(tag="v2.0")),
    _Resp(200, _release(assets=())),
    _Resp(200, _release(assets=("all-know-note-2.0.0.apk",))),
    _Resp(200, ["not", "a", "release"]),
    requests.Timeout(),
    requests.ConnectionError(),
], ids=["rate-limited", "missing", "not-json", "tag-not-a-version", "short-tag", "no-apk", "other-apk",
        "not-an-object", "timeout", "offline"])
def test_anything_unexpected_reports_nothing(client, github, answer):
    github.answer = answer
    latest_release.refresh_now()
    resp = _check(client)
    assert resp.status_code == 200
    assert resp.get_json()["latest_version"] is None


def test_a_failed_refresh_keeps_the_last_good_version(client, github, monkeypatch):
    latest_release.refresh_now()
    monkeypatch.setattr(latest_release, "_fetched_at", -10**9)  # stale
    github.answer = requests.Timeout()
    latest_release.refresh_now()
    assert len(github.calls) == 2
    assert _check(client).get_json()["latest_version"] == "2.0.1"


def test_a_fresh_value_is_not_fetched_again(client, github):
    latest_release.refresh_now()
    latest_release.refresh_now()
    assert len(github.calls) == 1


def test_no_repo_set_means_no_call(client, github, monkeypatch):
    monkeypatch.setattr(config, "_current", dataclasses.replace(config.get(), app_repo="", start_cache_loader=True))
    assert latest_release.current() is None
    assert _check(client).get_json()["latest_version"] is None
    assert github.calls == []


def test_a_stale_value_refreshes_in_the_background_without_waiting(client, github, monkeypatch):
    monkeypatch.setattr(config, "_current", dataclasses.replace(config.get(), start_cache_loader=True))
    release_github = threading.Event()
    started = threading.Event()
    real = github.get

    def slow_get(url, headers=None, timeout=None):
        started.set()
        release_github.wait(5)
        return real(url, headers=headers, timeout=timeout)

    monkeypatch.setattr(latest_release.requests, "get", slow_get)
    assert latest_release.current() is None, "answers at once with what it knows"
    assert started.wait(5)
    assert latest_release.current() is None, "a second request doesn't wait either, nor start another fetch"
    release_github.set()
    for _ in range(100):
        if latest_release.current() == "2.0.1":
            break
        threading.Event().wait(0.02)
    assert latest_release.current() == "2.0.1"
    assert len(github.calls) == 1
