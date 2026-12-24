"""INTEGRATION: auth lifecycle and per-user isolation against the real PostgreSQL.

In-process FastAPI TestClient (own event loop + pool; the engineer's backend on
:8000 is never used). Every user here is created by make_user and torn down by
exact id.
"""
from __future__ import annotations

import pytest

from conftest import PASSWORD, SKILL_LINES, build_pdf

pytestmark = pytest.mark.integration


def test_health_open_without_auth(api, client):
    res = api(None).get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "ok"}


def test_register_sets_session_and_me_returns_user(api, make_user, db):
    user = make_user("me")
    res = api(user).get("/api/me")
    assert res.status_code == 200
    body = res.json()
    assert body["id"] == user["id"] and body["email"] == user["email"]
    assert body["role"] == "recruiter"
    assert "password_hash" not in body and "password" not in body
    row = db.fetch("SELECT password_hash FROM users WHERE id=$1", user["id"])[0]
    assert row["password_hash"] and row["password_hash"].startswith("scrypt$")


def test_register_duplicate_email_conflicts(api, make_user):
    user = make_user("dup")
    res = api(None).post("/api/auth/register", json={"email": user["email"].upper(), "password": PASSWORD})
    assert res.status_code == 409
    assert res.json() == {"error": "Користувач із такою електронною адресою вже існує"}


def test_login_success_issues_new_session(api, make_user, db):
    user = make_user("login")
    old_token = user["token"]
    res = api(None).post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    assert res.status_code == 200
    new_token = res.cookies.get("session")
    assert new_token and new_token != old_token
    assert api(None).get("/api/me", token=new_token).status_code == 200
    assert db.fetchval("SELECT count(*) FROM sessions WHERE user_id=$1", user["id"]) == 2


@pytest.mark.parametrize(
    "email, password",
    [
        ("pytest-no-such-user@pytest.local", PASSWORD),        # unknown email
        (None, None),                                          # filled below
    ],
)
def test_login_wrong_credentials_401(api, make_user, email, password):
    user = make_user("bad")
    email = email or user["email"]
    password = password or "Wrong-Passwd-9"
    res = api(None).post("/api/auth/login", json={"email": email, "password": password})
    assert res.status_code == 401
    assert res.json() == {"error": "Неправильна електронна адреса або пароль"}


def test_logout_clears_session(api, make_user, db):
    user = make_user("logout")
    res = api(user).post("/api/auth/logout")
    assert res.status_code == 200
    assert res.json() == {"message": "Ви вийшли з акаунта"}
    assert db.fetchval("SELECT count(*) FROM sessions WHERE token_hash is not null and user_id=$1", user["id"]) == 0
    assert api(user).get("/api/me").status_code == 401


@pytest.mark.parametrize("token", [None, "x" * 43, "totally-invalid", "A" * 42 + "_"])
def test_protected_routes_reject_anonymous_or_garbage_tokens(api, token):
    a = api(None)
    for method, url in (
        ("get", "/api/me"), ("get", "/api/candidates"), ("get", "/api/vacancies"), ("get", "/api/stats"),
        ("post", "/api/resumes/upload"), ("post", "/api/resumes/1/similar-search"),
        ("post", "/api/resumes/1/compare/2"), ("post", "/api/vacancies/1/resume-search"),
        ("post", "/api/vacancies/search?query=python"),
        ("patch", "/api/candidates/1/status"),
    ):
        res = a.req(method, url, token=token,
                    **( {"json": {"status": "accepted"}} if method == "patch" else {}))
        assert res.status_code == 401, (method, url, res.status_code)
        assert res.json() == {"error": "Не авторизовано"}
        assert res.headers.get("cache-control") == "no-store"


def test_logout_then_login_again_restores_session(api, make_user, client):
    """Full cycle: register -> me -> logout -> me 401 -> login -> me 200.

    The logout response must actually clear the cookie in a cookie jar (matching
    attributes), otherwise a browser keeps the old session token and the second
    login looks like it did nothing.
    """
    user = make_user("cycle")
    assert api(user).get("/api/me").status_code == 200

    res = client.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    assert res.status_code == 200
    token = res.cookies.get("session")
    client.cookies.clear()
    assert token and token != user["token"]

    a = api(None)
    assert a.get("/api/me", token=token).status_code == 200
    res = a.post("/api/auth/logout", token=token)
    assert res.status_code == 200
    # The clearing Set-Cookie is the browser-visible contract; its attributes are
    # asserted in test_logout_deletes_cookie_with_matching_attributes (httpx's own
    # cookie jar ignores deletions for every SameSite mode, so the jar is no proof).
    assert 'session=""' in res.headers.get("set-cookie", "") and "Max-Age=0" in res.headers["set-cookie"]
    client.cookies.clear()  # emulate the browser dropping the cookie
    assert a.get("/api/me", token=token).status_code == 401
    assert a.get("/api/me").status_code == 401

    res = client.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    assert res.status_code == 200
    fresh = res.cookies.get("session")
    client.cookies.clear()
    assert fresh and fresh != token
    assert a.get("/api/me", token=fresh).status_code == 200


@pytest.mark.parametrize("mode, expect_secure", [("lax", False), ("strict", False), ("none", True)])
def test_session_cookie_flags(api, make_user, client, monkeypatch, mode, expect_secure):
    """Set-Cookie on login carries the configured SameSite (+ Secure for "none").

    SameSite=none is the only mode a browser sends for cross-site XHR
    (Vercel frontend -> Render backend); Secure is mandatory together with it.
    """
    import main

    user = make_user("cookie")
    monkeypatch.setattr(main.settings, "session_cookie_samesite", mode)
    res = client.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    client.cookies.clear()
    assert res.status_code == 200
    cookie = res.headers.get("set-cookie", "")
    assert "session=" in cookie and "HttpOnly" in cookie
    assert f"SameSite={mode}" in cookie and "Path=/" in cookie and "Max-Age=604800" in cookie
    assert ("Secure" in cookie) is expect_secure


@pytest.mark.parametrize("mode", ["lax", "strict", "none"])
def test_logout_deletes_cookie_with_matching_attributes(api, make_user, client, monkeypatch, mode):
    """The clearing Set-Cookie must repeat the login attributes, not "lax" always."""
    import main

    user = make_user("logout-attr")
    monkeypatch.setattr(main.settings, "session_cookie_samesite", mode)
    login = client.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    token = login.cookies.get("session")
    set_flags = login.headers.get("set-cookie", "")
    client.cookies.clear()

    res = api(None).post("/api/auth/logout", token=token)
    assert res.status_code == 200
    delete = res.headers.get("set-cookie", "")
    assert 'session=""' in delete and "Max-Age=0" in delete
    assert f"SameSite={mode}" in delete, (set_flags, delete)
    assert "Path=/" in delete and "HttpOnly" in delete
    assert ("Secure" in delete) == ("Secure" in set_flags)
    assert api(None).get("/api/me", token=token).status_code == 401


def test_register_sets_cookie_with_configured_samesite(client, db, monkeypatch):
    """Register must use the same cookie flags as login (both start a session)."""
    import main
    from conftest import NONCE

    email = f"pytest-{NONCE}-reg-none@pytest.local"
    monkeypatch.setattr(main.settings, "session_cookie_samesite", "none")
    res = client.post("/api/auth/register", json={"email": email, "password": PASSWORD})
    user_id = res.json().get("id") if res.status_code == 201 else None
    try:
        assert res.status_code == 201, res.text
        cookie = res.headers.get("set-cookie", "")
        assert "SameSite=none" in cookie and "Secure" in cookie and "HttpOnly" in cookie
    finally:
        client.cookies.clear()
        if user_id is not None:
            db.execute("DELETE FROM sessions WHERE user_id=$1", user_id)
            db.execute("DELETE FROM users WHERE id=$1", user_id)


def test_cors_preflight_allows_credentials_for_configured_origin(client):
    """Cross-site login is only possible if preflight permits the origin + cookies."""
    res = client.request(
        "OPTIONS", "/api/auth/login",
        headers={"Origin": "http://localhost:5173",
                 "Access-Control-Request-Method": "POST",
                 "Access-Control-Request-Headers": "content-type"},
    )
    assert res.status_code == 200
    assert res.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert res.headers.get("access-control-allow-credentials") == "true"
    assert "post" in (res.headers.get("access-control-allow-methods") or "").lower()
    assert "content-type" in (res.headers.get("access-control-allow-headers") or "").lower()


def test_cors_rejects_unconfigured_origin(client):
    """A foreign origin gets no CORS grant (protected endpoints stay non-public)."""
    res = client.request(
        "OPTIONS", "/api/me",
        headers={"Origin": "http://not-configured.example",
                 "Access-Control-Request-Method": "GET"},
    )
    assert res.status_code == 400
    assert "access-control-allow-origin" not in res.headers


def test_cors_headers_present_on_401_response(client):
    """The frontend must be able to read the 401 (else it reports a connection error)."""
    res = client.get("/api/me", headers={"Origin": "http://localhost:5173"})
    assert res.status_code == 401
    assert res.headers.get("access-control-allow-origin") == "http://localhost:5173"
    assert res.headers.get("access-control-allow-credentials") == "true"


def test_candidate_created_by_user_not_visible_to_other_user(api, make_user):
    owner, stranger = make_user("owner"), make_user("stranger")
    res = api(owner).upload("/api/resumes/upload", "owner.pdf", build_pdf(SKILL_LINES))
    assert res.status_code == 201
    cand_id = res.json()["candidate"]["id"]

    lst = api(stranger).get("/api/candidates").json()["candidates"]
    assert cand_id not in {c["id"] for c in lst}
    assert api(stranger).patch(f"/api/candidates/{cand_id}/status",
                               json={"status": "accepted"}).status_code == 404
    assert api(stranger).patch(f"/api/candidates/{cand_id}/favorite",
                               json={"is_favorite": True}).status_code == 404
    assert api(stranger).post(f"/api/resumes/{cand_id}/similar-search").status_code == 404
    assert api(stranger).post(f"/api/resumes/{cand_id}/compare/{cand_id}").status_code == 404


def test_vacancy_isolation_between_users(api, make_user):
    from conftest import VACANCY_LINES

    owner, stranger = make_user("voc-o"), make_user("voc-s")
    res = api(owner).upload("/api/vacancies/upload", "vac.pdf", build_pdf(VACANCY_LINES))
    assert res.status_code == 201
    vac_id = res.json()["vacancy"]["id"]

    assert vac_id not in {v["id"] for v in api(stranger).get("/api/vacancies").json()["vacancies"]}
    assert api(stranger).post(f"/api/vacancies/{vac_id}/resume-search").status_code == 404
    assert api(stranger).post(f"/api/resumes/1/compare-vacancy/{vac_id}").status_code == 404


def test_same_file_hash_allowed_for_different_users(api, make_user):
    data = build_pdf(SKILL_LINES)
    u1, u2 = make_user("h1"), make_user("h2")
    r1 = api(u1).upload("/api/resumes/upload", "a.pdf", data)
    r2 = api(u2).upload("/api/resumes/upload", "a.pdf", data)
    assert r1.status_code == 201 and r2.status_code == 201
    assert r1.json()["candidate"]["id"] != r2.json()["candidate"]["id"]
    assert r1.json()["candidate"]["resume_file_hash"] == r2.json()["candidate"]["resume_file_hash"]
