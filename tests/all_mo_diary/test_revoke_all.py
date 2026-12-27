"""POST /all-mo-diary/api/v1/session/revoke-all: sign this account out of every device."""

from __future__ import annotations

import time

import pytest

from shared import pass_revocations
from tests.all_mo_diary.conftest import pass_for

P = "/all-mo-diary/api/v1"


def _sign_in(diary, sub="u1", email="me@example.com") -> dict:
    resp = diary.post(f"{P}/session", headers={"Authorization": f"Bearer tok:{sub}:{email}"})
    assert resp.status_code == 200, resp.get_json()
    return {"Authorization": f"Bearer {resp.get_json()['token']}"}


def _check(diary, headers):
    return diary.post(f"{P}/check", json={"app_version": "0.1.0", "platform": "android", "fonts_version": None},
                       headers=headers)


def test_every_earlier_pass_of_the_account_is_refused_and_a_new_sign_in_works(diary):
    asking = _sign_in(diary)
    older = pass_for("u1", now=time.time() - 3600)  # signed in an hour ago
    other = pass_for("u2", "other@example.com")
    assert _check(diary, asking).status_code == 200 and _check(diary, older).status_code == 200

    resp = diary.post(f"{P}/session/revoke-all", headers=asking)
    assert resp.status_code == 200 and resp.get_json() == {"status": "ok"}

    for headers in (asking, older):
        assert _check(diary, headers).status_code == 401
        assert diary.post(f"{P}/feedback", json={}, headers=headers).status_code == 401
        assert diary.post(f"{P}/convert", data=b"{}", headers=headers).status_code == 401
    assert diary.post(f"{P}/session/revoke-all", headers=asking).status_code == 401
    assert _check(diary, other).status_code == 200, "another account is not affected"
    fresh = _sign_in(diary)
    assert _check(diary, fresh).status_code == 200


def test_a_sign_in_in_the_same_second_as_the_revoke_works(diary, monkeypatch):
    second = int(time.time()) + 0.5   # sign-in, revoke and sign-in again all in this one second
    monkeypatch.setattr(pass_revocations, "_now", lambda: second)
    asking = _sign_in(diary)
    assert diary.post(f"{P}/session/revoke-all", headers=asking).status_code == 200
    fresh = _sign_in(diary)
    assert _check(diary, asking).status_code == 401
    assert _check(diary, fresh).status_code == 200


def test_the_revoke_outlives_a_restart(diary):
    from apps.all_mo_diary import auth

    asking = _sign_in(diary)
    assert diary.post(f"{P}/session/revoke-all", headers=asking).status_code == 200
    auth.passes.reset_for_tests()   # memory gone, as after a deploy
    assert _check(diary, asking).status_code == 401


def test_an_old_pass_renewed_before_the_revoke_is_refused_after_it(diary):
    old = pass_for("u1", now=time.time() - 40 * 86400)
    renewed = _check(diary, old).get_json()["session_token"]
    assert diary.post(f"{P}/session/revoke-all", headers=old).status_code == 200
    assert _check(diary, {"Authorization": f"Bearer {renewed}"}).status_code == 401


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer tok:u1:me@example.com"},
                                     {"Authorization": "Bearer amd1.eyJ2IjoxfQ.forged"}])
def test_it_needs_our_pass(diary, headers):
    resp = diary.post(f"{P}/session/revoke-all", headers=headers)
    assert resp.status_code == 401 and resp.get_json()["code"] == "invalid_token"


def test_a_database_that_cannot_be_read_is_503_not_401(diary, monkeypatch):
    """Before the revocations are read, an unreachable database keeps the user signed in (503)."""
    from apps.all_mo_diary import auth, db

    headers = pass_for()
    auth.passes.reset_for_tests()

    def down(*_a, **_k):
        import psycopg
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(db.database, "connection", down)
    resp = _check(diary, headers)
    assert resp.status_code == 503 and resp.get_json()["code"] in ("auth_unavailable", "db_unavailable")


def test_revoking_is_capped_per_account_per_day(diary):
    from apps.all_mo_diary import routes

    for _ in range(routes.REVOKE_ATTEMPTS_PER_DAY):
        assert diary.post(f"{P}/session/revoke-all", headers=_sign_in(diary)).status_code == 200
    resp = diary.post(f"{P}/session/revoke-all", headers=_sign_in(diary))
    assert resp.status_code == 429 and resp.get_json()["code"] == "daily_limit"
    assert diary.post(f"{P}/session/revoke-all", headers=_sign_in(diary, "u2")).status_code == 200


def test_a_revoke_the_database_did_not_take_uses_no_attempt(diary, monkeypatch):
    from apps.all_mo_diary import db, routes

    asking = _sign_in(diary)
    assert _check(diary, asking).status_code == 200

    def down(*_a, **_k):
        import psycopg
        raise psycopg.OperationalError("down")

    with monkeypatch.context() as m:
        m.setattr(db.database, "connection", down)
        for _ in range(routes.REVOKE_ATTEMPTS_PER_DAY):
            assert diary.post(f"{P}/session/revoke-all", headers=asking).status_code == 503
    assert diary.post(f"{P}/session/revoke-all", headers=asking).status_code == 200


def test_a_google_token_from_before_the_revoke_can_not_sign_back_in(diary, monkeypatch):
    """A Google ID token still in another phone's memory (issued before the revoke) gets no pass; signing
    in again for real (Google issues a new token) works."""
    from shared import google_auth

    def fake_verify(token, client_id):
        # "gtok:<sub>:<iat>"
        if not isinstance(token, str) or not token.startswith("gtok:"):
            return None
        _, sub, iat = token.split(":")
        return {"sub": sub, "email": "me@example.com", "iat": int(iat)}

    monkeypatch.setattr(google_auth, "verify", fake_verify)

    def sign_in(sub, iat):
        return diary.post(f"{P}/session", headers={"Authorization": f"Bearer gtok:{sub}:{iat}"})

    now = int(time.time())
    kept_elsewhere = f"{now - 600}"                     # another phone signed in ten minutes ago
    first = sign_in("u9", kept_elsewhere)
    assert first.status_code == 200
    asking = {"Authorization": f"Bearer {first.get_json()['token']}"}
    assert diary.post(f"{P}/session/revoke-all", headers=asking).status_code == 200

    again = sign_in("u9", kept_elsewhere)
    assert again.status_code == 401 and again.get_json()["code"] == "signed_out_everywhere"
    assert sign_in("u9", now + 2).status_code == 200, "a new Google token after the revoke works"
    assert sign_in("u10", kept_elsewhere).status_code == 200, "another account is not affected"
