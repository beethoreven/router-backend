"""The admin console's audit log (shared.audit_log wired into the admin blueprint)."""

from __future__ import annotations

from tests.all_know_note.conftest import admin_headers

ADMIN = "/all-know-note/api/admin"


def _rows(client, headers):
    resp = client.get(f"{ADMIN}/audit", headers=headers)
    assert resp.status_code == 200
    return resp.get_json()["items"]


def _sql(sql, params=()):
    from apps.all_know_note import db

    with db.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)


def test_writes_and_logins_are_recorded_newest_first(client):
    admin = admin_headers(client)
    assert client.put(f"{ADMIN}/app-config", json={"announcement": "週末維護"}, headers=admin).status_code == 200
    assert client.put(f"{ADMIN}/app-config", json={"update_url": "http://x"}, headers=admin).status_code == 400
    assert client.post(f"{ADMIN}/admins", json={"email": "second@example.com"}, headers=admin).status_code == 201
    assert client.delete(f"{ADMIN}/admins/second@example.com", headers=admin).status_code == 200
    client.get(f"{ADMIN}/overview", headers=admin)  # a read: not recorded

    rows = _rows(client, admin)
    got = [(r["actor"], r["action"], r["target"], r["result"]) for r in rows]
    assert got == [
        ("admin@example.com", "note_admin.remove_admin", "email=second@example.com", "ok"),
        ("admin@example.com", "note_admin.add_admin", "second@example.com", "ok"),
        ("admin@example.com", "note_admin.put_app_config", "", "failed"),
        ("admin@example.com", "note_admin.put_app_config", "", "ok"),
        ("admin@example.com", "note_admin.login", "", "ok"),
    ]
    # nothing from the request body is kept
    assert all("週末維護" not in str(r) for r in rows)


def test_denied_requests_name_who_was_turned_away(client):
    admin = admin_headers(client)
    # a non-admin's sign-in is refused and leaves no row: their email isn't kept (privacy policy)
    assert client.post(f"{ADMIN}/login", json={"credential": "tok:u9:someone@example.com"}).status_code == 403
    # a session whose account stopped being an admin (removed from the list, session left behind)
    assert client.post(f"{ADMIN}/admins", json={"email": "second@example.com"}, headers=admin).status_code == 201
    second = admin_headers(client, "second@example.com")
    _sql("DELETE FROM admins WHERE email = 'second@example.com'")
    from apps.all_know_note import auth
    auth.admin.forget_all()
    assert client.get(f"{ADMIN}/overview", headers=second).status_code == 403
    # no identity at all: not recorded (rejections.py counts it)
    assert client.delete(f"{ADMIN}/fonts/1").status_code == 401

    rows = _rows(client, admin)
    denied = [(r["actor"], r["action"]) for r in rows if r["result"] == "denied"]
    assert denied == [("second@example.com", "note_admin.overview")]
    assert "someone@example.com" not in str(rows)


def test_requests_without_an_identity_are_never_recorded(client):
    admin = admin_headers(client)
    before = len(_rows(client, admin))
    assert client.post(f"{ADMIN}/logout").status_code == 200           # no token, still 200
    assert client.post(f"{ADMIN}/login", json={"x": 1}).status_code in (400, 401)
    assert client.post(f"{ADMIN}/login", data="not json",
                      headers={"Content-Type": "application/json"}).status_code >= 400
    assert len(_rows(client, admin)) == before


def test_signing_out_is_recorded_once_and_only_for_a_live_session(client):
    admin = admin_headers(client)
    leaving = admin_headers(client)
    assert client.post(f"{ADMIN}/logout", headers=leaving).status_code == 200
    assert client.post(f"{ADMIN}/logout", headers=leaving).status_code == 200  # that session has ended
    got = [(r["actor"], r["action"], r["result"]) for r in _rows(client, admin)]
    assert got.count(("admin@example.com", "note_admin.logout", "ok")) == 1


def test_only_admins_can_read_it_and_pages_go_back_in_time(client):
    admin = admin_headers(client)
    assert client.get(f"{ADMIN}/audit").status_code == 401
    for i in range(55):
        _sql("INSERT INTO admin_audit_log (actor, action, result) VALUES ('a', %s, 'ok')", (f"x{i}",))
    first = _rows(client, admin)
    assert len(first) == 50
    older = client.get(f"{ADMIN}/audit?before={first[-1]['id']}", headers=admin).get_json()["items"]
    assert len(older) == 6  # the other 5 inserts plus the login row
    assert older[0]["id"] < first[-1]["id"]


def test_deletion_requests_do_not_keep_the_address(client):
    admin = admin_headers(client)
    assert client.post(f"{ADMIN}/feedback/delete-by-email", json={"email": "user@example.com"},
                      headers=admin).status_code == 200
    row = _rows(client, admin)[0]
    assert row["action"] == "note_admin.delete_feedback_by_email" and row["target"] == ""
    assert "user@example.com" not in str(_rows(client, admin))


def test_opening_a_feedback_report_is_recorded_without_the_address(client):
    import uuid

    from tests.all_know_note.conftest import pass_for

    fid = str(uuid.uuid4())
    report = {"id": fid, "kind": "suggestion", "description": "很好用", "device_time": "2026-11-11T12:00:00+08:00",
              "install_id": str(uuid.uuid4()), "app_version": "0.1.0", "build_number": "10",
              "device_model": "Pixel", "os_version": "Android 15", "snapshot": {"notes": 3}}
    assert client.post("/all-know-note/api/v1/feedback", json=report,
                       headers=pass_for("u1", "user@example.com")).status_code == 201
    admin = admin_headers(client)
    assert client.get(f"{ADMIN}/feedback", headers=admin).status_code == 200
    assert client.get(f"{ADMIN}/feedback/{fid}", headers=admin).status_code == 200
    missing = str(uuid.uuid4())
    assert client.get(f"{ADMIN}/feedback/{missing}", headers=admin).status_code == 404

    rows = _rows(client, admin)
    got = [(r["actor"], r["action"], r["target"], r["result"]) for r in rows[:2]]
    assert got == [
        ("admin@example.com", "note_admin.get_feedback", f"feedback_id={missing}", "failed"),
        ("admin@example.com", "note_admin.get_feedback", f"feedback_id={fid}", "ok"),
    ]
    assert (rows[2]["action"], rows[2]["target"]) == ("note_admin.list_feedback", "page=1")
    assert rows[3]["action"] == "note_admin.login"
    assert "user@example.com" not in str(rows) and "很好用" not in str(rows)
    # Without a session nothing is read and nothing is recorded.
    assert client.get(f"{ADMIN}/feedback/{fid}").status_code == 401
    assert len(_rows(client, admin)) == len(rows)


def test_rows_past_180_days_are_dropped_on_the_next_write(client):
    admin = admin_headers(client)
    _sql("INSERT INTO admin_audit_log (at, actor, action, result) "
         "VALUES (now() - interval '181 days', 'old', 'x', 'ok'), (now() - interval '179 days', 'kept', 'x', 'ok')")
    client.post(f"{ADMIN}/cache/reload", headers=admin)
    actors = [r["actor"] for r in _rows(client, admin)]
    assert "old" not in actors and "kept" in actors


def test_a_failed_audit_write_does_not_fail_the_request(client, monkeypatch):
    from apps.all_know_note import auth

    admin = admin_headers(client)

    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(auth.audit, "record", boom)
    assert client.put(f"{ADMIN}/app-config", json={"announcement": "x"}, headers=admin).status_code == 200
