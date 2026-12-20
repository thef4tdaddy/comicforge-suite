from fastapi.testclient import TestClient

from comicforge.api.app import create_app

ACTION = {"X-ComicForge-Request": "1"}
PASSWORD = "new long passphrase"


def enroll(client, state, **overrides):
    bootstrap = (state / "admin-token").read_text()
    body = {"username": "ed", "password": PASSWORD, "bootstrap": bootstrap, **overrides}
    return client.post("/api/auth/enroll", headers=ACTION, json=body)


def test_claim_existing_instance_then_disable_its_old_bearer(tmp_path):
    app = create_app(state_directory=tmp_path)
    client = TestClient(app)
    assert client.get("/api/auth/session").json()["enrolled"] is False
    bootstrap = (tmp_path / "admin-token").read_text()
    legacy = {"Authorization": f"Bearer {bootstrap}"}
    before = client.get("/api/settings", headers=legacy).json()
    assert enroll(client, tmp_path, bootstrap="wrong").status_code == 401
    assert (
        client.post(
            "/api/auth/enroll",
            json={
                "username": "ed",
                "password": PASSWORD,
                "bootstrap": bootstrap,
            },
        ).status_code
        == 403
    )
    response = enroll(client, tmp_path)
    assert response.status_code == 200
    assert "HttpOnly" in response.headers["set-cookie"]
    assert "SameSite=strict" in response.headers["set-cookie"]
    assert "Max-Age" not in response.headers["set-cookie"]
    assert client.get("/api/settings").json() == before
    assert client.post("/api/ops/reconcile").status_code == 403
    assert client.post("/api/ops/reconcile", headers=ACTION).status_code == 200
    assert enroll(client, tmp_path).status_code == 409
    with app.state.get_admin_auth().jobs._connect() as db:
        encoded = db.execute("SELECT password_hash FROM admin_account").fetchone()[0]
        assert encoded.startswith("$argon2id$") and PASSWORD not in encoded

    anonymous = TestClient(app)
    assert anonymous.get("/api/settings", headers=legacy).status_code == 401
    assert anonymous.get("/api/ops/dashboard", headers=legacy).status_code == 401
    assert anonymous.get("/api/health/live").status_code == 200


def test_cookie_persistence_logout_expiry_and_automation_keys(tmp_path):
    now = [1000.0]
    app = create_app(state_directory=tmp_path, clock=lambda: now[0])
    client = TestClient(app, base_url="https://comicforge.test")
    client.get("/api/auth/session")
    response = enroll(client, tmp_path, remember=True)
    assert "Secure" in response.headers["set-cookie"]
    assert "Max-Age=2592000" in response.headers["set-cookie"]
    key = client.post("/api/auth/keys", headers=ACTION, json={"label": "test"}).json()["key"]
    keys = client.get("/api/auth/keys").json()["keys"]
    assert key not in str(keys)
    bearer = {"Authorization": f"Bearer {key}"}
    anonymous = TestClient(app)
    assert anonymous.get("/api/settings", headers=bearer).status_code == 200
    assert anonymous.get("/api/auth/keys", headers=bearer).status_code == 401
    assert client.delete(f"/api/auth/keys/{keys[0]['id']}", headers=ACTION).status_code == 200
    assert anonymous.get("/api/settings", headers=bearer).status_code == 401

    cookie = client.cookies.get("comicforge_session")
    reopened = TestClient(create_app(state_directory=tmp_path, clock=lambda: now[0]))
    cookie_header = {"Cookie": f"comicforge_session={cookie}"}
    assert reopened.get("/api/settings", headers=cookie_header).status_code == 200
    assert client.post("/api/auth/logout", headers=ACTION).status_code == 200
    assert reopened.get("/api/settings", headers=cookie_header).status_code == 401
    assert (
        client.post(
            "/api/auth/login",
            headers=ACTION,
            json={
                "username": "ed",
                "password": PASSWORD,
            },
        ).status_code
        == 200
    )
    now[0] += 13 * 3600
    assert client.get("/api/settings").status_code == 401


def test_password_change_recovery_and_rate_limit(tmp_path):
    now = [1000.0]
    app = create_app(state_directory=tmp_path, clock=lambda: now[0])
    client = TestClient(app)
    client.get("/api/auth/session")
    assert enroll(client, tmp_path).status_code == 200
    other = TestClient(app)
    assert (
        other.post(
            "/api/auth/login",
            headers=ACTION,
            json={
                "username": "ed",
                "password": PASSWORD,
            },
        ).status_code
        == 200
    )
    new = "changed passphrase"
    assert (
        client.post(
            "/api/auth/password",
            headers=ACTION,
            json={
                "current_password": PASSWORD,
                "new_password": new,
            },
        ).status_code
        == 200
    )
    assert client.get("/api/settings").status_code == 200
    assert other.get("/api/settings").status_code == 401
    for _ in range(10):
        assert (
            other.post(
                "/api/auth/login",
                headers=ACTION,
                json={
                    "username": "ed",
                    "password": PASSWORD,
                },
            ).status_code
            == 401
        )
    assert (
        other.post(
            "/api/auth/login",
            headers=ACTION,
            json={
                "username": "ed",
                "password": new,
            },
        ).status_code
        == 429
    )
    app.state.get_admin_auth().recover_password("recovered passphrase")
    assert client.get("/api/settings").status_code == 401
    assert (
        other.post(
            "/api/auth/login",
            headers=ACTION,
            json={
                "username": "ed",
                "password": "recovered passphrase",
            },
        ).status_code
        == 200
    )


def test_rate_limit_isolates_callers_and_password_changes_and_binds_key_mutations(tmp_path):
    now = [1000.0]
    app = create_app(state_directory=tmp_path, clock=lambda: now[0])
    auth = app.state.get_admin_auth()
    bootstrap = (tmp_path / "admin-token").read_text(encoding="utf-8").strip()

    # Enrollment atomically creates the session in one transaction.
    session_id = auth.enroll("ed", PASSWORD, bootstrap, remembered=False, bucket="ip:10.0.0.1")
    assert auth.session(session_id)

    # An untrusted caller exhausting its own login budget does not block another caller
    # or an authenticated password change.
    for _ in range(10):
        try:
            auth.login("ed", "wrong passphrase", False, bucket="ip:198.51.100.9")
        except PermissionError:
            pass
    try:
        auth.login("ed", PASSWORD, False, bucket="ip:198.51.100.9")
        raise AssertionError("Expected RateLimited for exhausted untrusted caller")
    except Exception as exc:
        assert type(exc).__name__ == "RateLimited"

    other_session = auth.login("ed", PASSWORD, False, bucket="ip:10.0.0.2")
    assert auth.session(other_session)
    new_session, _ = auth.change_password(session_id, PASSWORD, "updated passphrase")
    assert auth.session(new_session)

    # Revoked session cannot commit API key creation or revocation.
    key = auth.create_key("Automation", session_id=new_session)
    assert auth.bearer(key)
    key_id = auth.keys()[0]["id"]
    auth.logout(new_session)
    try:
        auth.create_key("Should fail", session_id=new_session)
        raise AssertionError("Expected PermissionError for revoked session")
    except PermissionError:
        pass
    try:
        auth.revoke_key(key_id, session_id=new_session)
        raise AssertionError("Expected PermissionError for revoked session")
    except PermissionError:
        pass
    assert auth.bearer(key)
