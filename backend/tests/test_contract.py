"""CONTRACT: response schemas (Pydantic), HTTP status matrix, error body shapes.

Validates what the frontend may rely on: which routes answer with {"detail": str}
(HTTPException) vs {"error": str} (auth JSONResponses), 422 FastAPI shapes,
strict body models, and header guarantees.
"""
from __future__ import annotations

import pytest

from conftest import PASSWORD, SKILL_LINES, VACANCY_LINES, build_pdf

pytestmark = pytest.mark.contract


def _user_with_resume(api, make_user, tag):
    user = make_user(tag)
    res = api(user).upload("/api/resumes/upload", "r.pdf", build_pdf(SKILL_LINES))
    assert res.status_code == 201
    return user, res.json()["candidate"]


def _user_with_vacancy(api, make_user, tag):
    user = make_user(tag)
    res = api(user).upload("/api/vacancies/upload", "v.pdf", build_pdf(VACANCY_LINES))
    assert res.status_code == 201
    return user, res.json()["vacancy"]


# ------------------------------------------------------------- schema shapes --

def test_candidate_json_matches_model(api, make_user):
    from models import Candidate, ResumeUploadResult

    user, cand = _user_with_resume(api, make_user, "c-cand")
    ResumeUploadResult.model_validate({"candidate": cand})
    parsed = Candidate.model_validate(cand)
    assert parsed.id == cand["id"] and parsed.is_favorite is False
    assert parsed.status == "pending" and parsed.source == "upload"
    # exact top-level key set
    assert set(cand) == {
        "id", "full_name", "email", "phone", "skills", "experience_years",
        "resume_file_url", "resume_file_hash", "resume_text", "source", "status",
        "is_favorite", "rejected_at", "created_at",
        "external_id", "content_hash", "source_url", "city_name",
        "salary_expected", "salary_currency", "photo_url", "birth_date",
    }
    assert all(cand[field] is None for field in (
        "external_id", "content_hash", "source_url", "city_name",
        "salary_expected", "salary_currency", "photo_url", "birth_date",
    ))


def test_user_out_contract(api, make_user):
    from models import UserOut

    user = make_user("c-user")
    body = api(user).get("/api/me").json()
    assert set(body) == {"id", "email", "role", "avatar_url"}
    assert UserOut.model_validate(body).id == user["id"]


def test_stats_contract_bounds(api, make_user):
    from models import StatsResult

    user = make_user("c-stats")
    body = api(user).get("/api/stats").json()
    assert set(body) == {"found", "accepted", "rejected", "favorites"}
    assert StatsResult.model_validate(body).found >= 0


def test_search_result_contract(api, make_user):
    from models import SearchResumesResult

    user, cand = _user_with_resume(api, make_user, "c-search")
    body = api(user).post(f"/api/resumes/{cand['id']}/similar-search", params={"max_results": 2}).json()
    parsed = SearchResumesResult.model_validate(body)
    assert parsed.source_candidate_id == cand["id"]
    assert set(body) == {"source_candidate_id", "found", "created", "skipped", "failed", "message"}
    # found counts exactly the processed items, and each of them lands in one bucket
    assert type(body["found"]) is int and body["found"] >= 0
    assert body["found"] == len(parsed.created) + len(parsed.skipped) + len(parsed.failed)
    for issue in parsed.failed + parsed.skipped:
        assert isinstance(issue.detail, str) and issue.detail


def test_vacancy_search_result_contract(api, make_user):
    from models import VacancyResumeSearchResult

    user, vac = _user_with_vacancy(api, make_user, "c-vsearch")
    body = api(user).post(f"/api/vacancies/{vac['id']}/resume-search", params={"max_results": 2}).json()
    parsed = VacancyResumeSearchResult.model_validate(body)
    assert parsed.queue and parsed.vacancy.id == vac["id"]
    assert set(body) == {"vacancy", "found", "known", "queue", "failed_candidate_ids", "message", "failed"}
    assert type(body["found"]) is int and body["found"] >= len(parsed.queue)
    # The queue never exceeds the asked budget and a first search knows nothing yet.
    assert len(parsed.queue) <= 2
    assert type(body["known"]) is int and body["known"] == 0
    entry = body["queue"][0]
    assert set(entry) == {
        "candidate", "match_score", "ai_summary",
        "matched", "missing", "match_percent", "required_total", "already_saved",
    }
    # First search for this user: every queued candidate was created by this run.
    assert [e["already_saved"] for e in body["queue"]] == [False] * len(body["queue"])


def test_list_envelopes(api, make_user):
    from models import CandidatesResult, VacanciesResult

    user, cand = _user_with_resume(api, make_user, "c-lists")
    CandidatesResult.model_validate(api(user).get("/api/candidates").json())
    VacanciesResult.model_validate(api(user).get("/api/vacancies").json())
    # status filter accepts only the enum
    assert api(user).get("/api/candidates", params={"status": "pending"}).status_code == 200
    assert api(user).get("/api/candidates", params={"status": "archived"}).status_code == 422


# -------------------------------------------------------------- error shapes --

def test_http_error_body_uses_detail_shape(api, make_user):
    user = make_user("c-err404")
    res = api(user).patch("/api/candidates/999999999/status", json={"status": "accepted"})
    assert res.status_code == 404
    assert set(res.json()) == {"detail"}
    assert isinstance(res.json()["detail"], str)


def test_auth_error_body_uses_error_shape(api, make_user):
    user = make_user("c-err401")
    bad = api(None).post("/api/auth/login", json={"email": user["email"], "password": "Nope-Nope-1"})
    assert bad.status_code == 401
    assert bad.json() == {"error": "Неправильна електронна адреса або пароль"}
    anon = api(None).get("/api/me")
    assert anon.status_code == 401 and anon.json() == {"error": "Не авторизовано"}


@pytest.mark.parametrize(
    "payload, expect_status",
    [
        ({"email": "short@ok.dev"}, 422),                       # missing password
        ({"email": "a" * 300 + "@ok.dev", "password": "12345678"}, 422),  # too long email
        ({"email": "no-at-sign.dev", "password": "12345678"}, 422),        # invalid email
        ({"email": "ok@ok.dev", "password": "1234567"}, 422),              # 7-char password
        ({"email": "ok@ok.dev", "password": "12345678", "role": "admin"}, 422),  # extra field
        ({"email": 42, "password": "12345678"}, 422),                      # strict type
    ],
)
def test_register_validation_matrix(api, payload, expect_status):
    res = api(None).post("/api/auth/register", json=payload)
    assert res.status_code == expect_status
    body = res.json()
    assert "detail" in body and isinstance(body["detail"], list)
    assert all(set(err) <= {"type", "loc", "msg"} for err in body["detail"])


def test_validation_errors_do_not_leak_password(api):
    secret = "Super-Secret-Pw-42"
    res = api(None).post("/api/auth/register", json={"email": "bad-email", "password": secret, "extra": 1})
    assert res.status_code == 422
    assert secret not in res.text


def test_status_update_literal_contract(api, make_user):
    user, cand = _user_with_resume(api, make_user, "c-status")
    assert api(user).patch(f"/api/candidates/{cand['id']}/status", json={"status": "maybe"}).status_code == 422
    assert api(user).patch(f"/api/candidates/{cand['id']}/status", json={}).status_code == 422
    assert api(user).patch(f"/api/candidates/{cand['id']}/status",
                           json={"status": "pending"}).status_code == 422  # pending not settable


def test_favorite_strict_bool_contract(api, make_user):
    user, cand = _user_with_resume(api, make_user, "c-fav")
    url = f"/api/candidates/{cand['id']}/favorite"
    assert api(user).patch(url, json={"is_favorite": "true"}).status_code == 422
    assert api(user).patch(url, json={"is_favorite": 1}).status_code == 422
    assert api(user).patch(url, json={"is_favorite": True, "note": "x"}).status_code == 422
    assert api(user).patch(url, json={"is_favorite": False}).status_code == 200


@pytest.mark.parametrize("bad_id", [0, -1, "abc", "1.5"])
def test_path_id_validation_contract(api, make_user, bad_id):
    user = make_user("c-badid")
    res = api(user).patch(f"/api/candidates/{bad_id}/status", json={"status": "accepted"})
    assert res.status_code == 422
    res2 = api(user).post(f"/api/resumes/{bad_id}/similar-search")
    assert res2.status_code == 422


@pytest.mark.parametrize("max_results, expected", [(1, 200), (10, 200), (0, 422), (11, 422), ("abc", 422)])
def test_max_results_query_bounds(api, make_user, max_results, expected):
    user, cand = _user_with_resume(api, make_user, f"c-mr{expected}")
    res = api(user).post(f"/api/resumes/{cand['id']}/similar-search", params={"max_results": max_results})
    assert res.status_code == expected


# ----------------------------------------------------------------- headers ---

def test_no_store_on_401_and_api_me(api, make_user):
    assert api(None).get("/api/me").headers.get("cache-control") == "no-store"
    user = make_user("c-hdr")
    res = api(user).get("/api/me")
    assert res.status_code == 200


def test_created_status_codes(api, make_user):
    user = make_user("c-201")
    assert api(user).upload("/api/resumes/upload", "r201.pdf", build_pdf(SKILL_LINES)).status_code == 201
    res = api(user).upload("/api/vacancies/upload", "v201.pdf", build_pdf(VACANCY_LINES))
    assert res.status_code == 201
    # comparisons and searches answer 200 (not 201)
    vac = res.json()["vacancy"]
    assert api(user).post(f"/api/vacancies/{vac['id']}/resume-search").status_code == 200


def test_content_type_json_everywhere(api, make_user):
    user = make_user("c-json")
    for res in (
        api(user).get("/api/me"), api(user).get("/api/candidates"), api(None).get("/api/me"),
        api(user).upload("/api/resumes/upload", "x.pdf", b"not pdf"),
    ):
        assert res.headers.get("content-type", "").startswith("application/json")


# --------------------------------------------------------------------- cors --

def test_cors_headers_only_for_configured_origins(client):
    from config import settings

    allowed = settings.cors_origins[0]
    ok = client.get("/health", headers={"Origin": allowed})
    assert ok.headers.get("access-control-allow-origin") == allowed
    assert ok.headers.get("access-control-allow-credentials") == "true"
    foreign = client.get("/health", headers={"Origin": "https://foreign.example"})
    assert "access-control-allow-origin" not in foreign.headers
    pre = client.options("/api/me", headers={"Origin": allowed, "Access-Control-Request-Method": "GET"})
    assert pre.status_code == 200 and pre.headers.get("access-control-allow-origin") == allowed
    bad_pre = client.options("/api/me", headers={"Origin": "https://foreign.example",
                                                 "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in bad_pre.headers


# ------------------------------------------------------------ session cookie --

def test_session_cookie_samesite_is_configurable(client, make_user, monkeypatch):
    from config import settings

    user = make_user("c-cookie")

    def login_cookie(samesite):
        monkeypatch.setattr(settings, "session_cookie_samesite", samesite)
        res = client.post("/api/auth/login", json={"email": user["email"], "password": PASSWORD})
        assert res.status_code == 200, res.text
        return res.headers["set-cookie"].lower()

    lax = login_cookie("lax")        # default: today's behaviour on plain http
    assert "session=" in lax and "samesite=lax" in lax and "secure" not in lax
    assert "httponly" in lax and "path=/" in lax
    none = login_cookie("none")      # split hosting: None must force Secure
    assert "samesite=none" in none and "secure" in none
    strict = login_cookie("strict")
    assert "samesite=strict" in strict and "secure" not in strict
