from pathlib import Path

from werkzeug.security import generate_password_hash

from assetcore.db import connect, now_text
from conftest import ADMIN_PASS, ADMIN_USER, csrf, login, setup_admin


def test_first_run_setup_login_logout_csrf_and_headers(client, app):
    r = client.get("/")
    assert r.status_code == 302 and r.headers["Location"].endswith("/login")
    r = client.get("/login")
    assert r.status_code == 302 and r.headers["Location"].endswith("/setup")
    assert client.get("/healthz").get_json() == {"status": "ok", "database": "ok"}

    r = client.get("/setup")
    assert r.status_code == 200 and "初始化".encode() in r.data
    # State-changing calls without a valid CSRF token are rejected.
    assert client.post("/setup", data={"username": "admin", "password": "StrongPass1!", "confirm": "StrongPass1!"}).status_code == 400
    assert client.post("/setup", data={"csrf_token": "wrong", "username": "admin"}).status_code == 400
    # Validation failure keeps the uninitialised state.
    r = client.post("/setup", data={"csrf_token": csrf(client), "username": "a", "password": "short", "confirm": "short"})
    assert r.status_code == 400
    assert client.get("/login").headers["Location"].endswith("/setup")

    setup_admin(client)
    r = client.get("/")
    assert r.status_code == 200
    assert "资产总数".encode() in r.data and "数据概览".encode() in r.data
    assert r.headers["X-Frame-Options"] == "DENY"
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]
    assert r.headers["Cache-Control"] == "no-store"
    # Initialisation is closed after the first account exists.
    assert client.get("/setup").headers["Location"].endswith("/login")

    assert client.post("/logout").status_code == 400  # CSRF
    assert client.post("/logout", data={"csrf_token": csrf(client)}).status_code == 302
    assert client.get("/assets").status_code == 302
    r = login(client, password="wrong-password")
    assert r.status_code == 401
    assert "不正确".encode() in r.data
    r = login(client)
    assert r.status_code == 302 and r.headers["Location"].endswith("/")


def test_protected_routes_require_login_and_bad_ids_are_404(client):
    for path in ("/assets", "/assets/new", "/assets/999", "/import", "/rename", "/batches",
                 "/batches/not-a-batch", "/assets/export.csv", "/account/password"):
        r = client.get(path)
        assert r.status_code == 302, path
        assert "/login" in r.headers["Location"]
    assert client.get("/static/css/style.css").status_code == 200


def test_password_change_and_admin_reset_revoke_existing_sessions(app):
    one = app.test_client()
    two = app.test_client()
    setup_admin(one)
    assert login(two).status_code == 302
    assert two.get("/assets").status_code == 200

    # Wrong current password or mismatched confirmation is rejected.
    r = one.post("/account/password", data={
        "csrf_token": csrf(one), "current_password": "bad-current",
        "new_password": "AnotherPass2!", "confirm_password": "AnotherPass2!",
    })
    assert r.status_code == 200 and "当前密码不正确".encode() in r.data
    assert one.get("/assets").status_code == 200
    r = one.post("/account/password", data={
        "csrf_token": csrf(one), "current_password": ADMIN_PASS,
        "new_password": "AnotherPass2!", "confirm_password": "mismatch",
    })
    assert r.status_code == 200
    r = one.post("/account/password", data={
        "csrf_token": csrf(one), "current_password": ADMIN_PASS,
        "new_password": ADMIN_PASS, "confirm_password": ADMIN_PASS,
    })
    assert r.status_code == 200

    r = one.post("/account/password", data={
        "csrf_token": csrf(one), "current_password": ADMIN_PASS,
        "new_password": "AnotherPass2!", "confirm_password": "AnotherPass2!",
    })
    assert r.status_code == 302 and r.headers["Location"].endswith("/login")
    # The other browser lost its session because auth_sig no longer matches.
    assert two.get("/assets").status_code == 302
    assert login(two, password=ADMIN_PASS).status_code == 401
    assert login(one, password="AnotherPass2!").status_code == 302

    # A password hash reset outside Flask (manage.py reset-password) does the same.
    conn = connect(app.config["DB_PATH"])
    with conn:
        conn.execute("UPDATE users SET password_hash=? WHERE username=?", (generate_password_hash("ResetPass9!"), ADMIN_USER))
    conn.close()
    assert one.get("/assets").status_code == 302
    assert login(one, password="ResetPass9!").status_code == 302
    assert one.get("/assets").status_code == 200


def test_duplicate_initialisation_is_blocked_in_database(client):
    setup_admin(client)
    conn = connect(client.application.config["DB_PATH"])
    assert conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"] == 1
    assert conn.execute("SELECT username FROM users").fetchone()["username"] == ADMIN_USER
    conn.close()
