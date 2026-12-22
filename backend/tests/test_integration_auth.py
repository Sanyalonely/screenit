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
        ("patch", "/api/candidates/1/status"),
    ):
        res = a.req(method, url, token=token,
                    **( {"json": {"status": "accepted"}} if method == "patch" else {}))
        assert res.status_code == 401, (method, url, res.status_code)
        assert res.json() == {"error": "Не авторизовано"}
        assert res.headers.get("cache-control") == "no-store"


def test_session_cookie_flags(api, make_user, client):
    user = make_user("cookie")
    res = client.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
    client.cookies.clear()
    assert res.status_code == 200
    cookie = res.headers.get("set-cookie", "")
    assert "session=" in cookie and "HttpOnly" in cookie
    assert "SameSite=lax" in cookie and "Path=/" in cookie and "Max-Age=604800" in cookie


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
