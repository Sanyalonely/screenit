"""In-process API and real PostgreSQL verification; every external transport is mocked."""
from unittest.mock import AsyncMock, MagicMock

import pytest

from conftest import SKILL_LINES, VACANCY_LINES, build_pdf
from test_real_calls import actor_item

pytestmark = pytest.mark.integration


def upload(api, user, vacancy=False, marker=""):
    path = "/api/vacancies/upload" if vacancy else "/api/resumes/upload"
    lines = VACANCY_LINES if vacancy else SKILL_LINES
    response = api(user).upload(path, "reference.pdf", build_pdf(lines + [marker]))
    assert response.status_code == 201, response.text
    return response.json()["vacancy" if vacancy else "candidate"]


def candidate(db, user, content_hash, text="Python Docker experience"):
    return db.fetch(
        """INSERT INTO candidates (user_id, skills, resume_text, source, status, content_hash)
           VALUES ($1, '["python", "docker"]'::jsonb, $2, 'api', 'pending', $3) RETURNING *""",
        user["id"], text, content_hash,
    )[0]


@pytest.mark.parametrize("kind", ["similar", "vacancy"])
def test_real_mode_fileless_pipeline_and_repeat(api, make_user, db, monkeypatch, kind):
    from config import settings
    from services import ai_service, scraper

    user = make_user(f"fileless-{kind}")
    reference = upload(api, user, vacancy=kind == "vacancy")
    item = actor_item()
    actor = MagicMock(return_value=[item])
    llm = MagicMock(return_value={"choices": [{"finish_reason": "stop", "message": {
        "content": '{"match_score":73,"ai_summary":"Огляд структурованого резюме"}'}}]})
    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "apify_cv_actor", "test-only-actor")
    monkeypatch.setattr(settings, "apify_token", "test-only-token")
    monkeypatch.setattr(settings, "llm_api_key", "test-only-token")
    monkeypatch.setattr(scraper, "_real_run_actor", actor)
    monkeypatch.setattr(ai_service, "_real_chat_completion", llm)
    download = AsyncMock(side_effect=AssertionError("File-less items cannot download files"))
    monkeypatch.setattr(scraper, "get_resume_file", download)
    path = (f"/api/resumes/{reference['id']}/similar-search" if kind == "similar"
            else f"/api/vacancies/{reference['id']}/resume-search")
    first = api(user).post(path)
    assert first.status_code == 200, first.text
    body = first.json()
    assert not body["failed"]
    result = body["created"][0] if kind == "similar" else body["queue"][0]["candidate"]
    assert result["resume_file_hash"] is result["resume_file_url"] is None
    assert result["full_name"] == "Роман" and result["salary_currency"] == "UAH"
    assert result["content_hash"] == item["contentHash"]
    assert result["photo_url"] == item["photoUrl"] and result["birth_date"] == "1978-05-28"
    assert "Наявність авто" in result["resume_text"]
    if kind == "similar":
        comparison = api(user).post(f"/api/resumes/{reference['id']}/compare/{result['id']}")
        assert comparison.status_code == 200, comparison.text
    assert llm.call_count == 1
    second = api(user).post(path)
    assert second.status_code == 200, second.text
    again = second.json()
    assert not again["failed"]
    if kind == "similar":
        assert not again["created"] and len(again["skipped"]) == 1
    else:
        assert again["queue"][0]["candidate"]["id"] == result["id"]
        assert again["queue"][0]["match_score"] == 73
    assert llm.call_count == 1 and actor.call_count == 2
    download.assert_not_called()
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND source='api'", user["id"]) == 1


@pytest.mark.parametrize("kind", ["pair", "source", "vacancy"])
@pytest.mark.parametrize("hash_kind", ["same", "different", "none"])
def test_content_hash_reuse_keeps_current_pair_and_no_repeat_llm(api, make_user, db, spies, kind, hash_kind):
    user = make_user(f"hash-{kind}-{hash_kind}")
    reference = upload(api, user, vacancy=kind == "vacancy")
    original = candidate(db, user, "a" * 64)
    next_hash = "a" * 64 if hash_kind == "same" else "b" * 64 if hash_kind == "different" else None
    next_candidate = candidate(db, user, next_hash)

    def url(row):
        if kind == "vacancy":
            return f"/api/resumes/{row['id']}/compare-vacancy/{reference['id']}"
        if kind == "source":
            return f"/api/resumes/{row['id']}/compare/{reference['id']}"
        return f"/api/resumes/{reference['id']}/compare/{row['id']}"

    first = api(user).post(url(original))
    assert first.status_code == 200, first.text
    calls = spies["llm"]
    second = api(user).post(url(next_candidate))
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["reused"] is (hash_kind == "same")
    assert spies["llm"] == calls + (0 if hash_kind == "same" else 1)
    screening = body["screening"]
    assert screening["id"] != first.json()["screening"]["id"]
    assert screening["candidate_id"] == (reference["id"] if kind == "source" else next_candidate["id"])
    if kind == "vacancy":
        assert screening["vacancy_id"] == reference["id"] and screening["original_candidate_id"] is None
    else:
        assert screening["original_candidate_id"] == (next_candidate["id"] if kind == "source" else reference["id"])
        assert screening["vacancy_id"] is None
    calls = spies["llm"]
    repeated = api(user).post(url(next_candidate)).json()
    assert repeated["reused"] is True and repeated["screening"]["id"] == screening["id"]
    assert spies["llm"] == calls


@pytest.mark.parametrize("kind", ["pair", "vacancy"])
def test_content_hash_does_not_cross_reference(api, make_user, db, spies, kind):
    user = make_user(f"hash-ref-{kind}")
    first_reference = upload(api, user, vacancy=kind == "vacancy", marker="first reference")
    second_reference = upload(api, user, vacancy=kind == "vacancy", marker="second reference")
    original = candidate(db, user, "a" * 64)
    duplicate = candidate(db, user, "a" * 64)

    def url(row, reference):
        return (f"/api/resumes/{row['id']}/compare-vacancy/{reference['id']}" if kind == "vacancy"
                else f"/api/resumes/{reference['id']}/compare/{row['id']}")

    assert api(user).post(url(original, first_reference)).status_code == 200
    calls = spies["llm"]
    response = api(user).post(url(duplicate, second_reference))
    assert response.status_code == 200 and response.json()["reused"] is False
    assert spies["llm"] == calls + 1


@pytest.mark.parametrize("kind", ["pair", "vacancy"])
def test_content_hash_cache_excludes_foreign_candidate(api, make_user, db, spies, kind):
    foreign_user = make_user(f"hash-foreign-{kind}")
    owner = make_user(f"hash-owner-{kind}")
    reference = upload(api, owner, vacancy=kind == "vacancy")
    foreign = candidate(db, foreign_user, "a" * 64)
    own = candidate(db, owner, "a" * 64)
    # Deliberately inconsistent cross-owner pair, confined to these disposable fixture users.
    if kind == "vacancy":
        db.execute("INSERT INTO screenings (candidate_id, vacancy_id, match_score, ai_summary) VALUES ($1,$2,99,'foreign result')",
                   foreign["id"], reference["id"])
        path = f"/api/resumes/{own['id']}/compare-vacancy/{reference['id']}"
    else:
        db.execute("INSERT INTO screenings (candidate_id, original_candidate_id, match_score, ai_summary) VALUES ($1,$2,99,'foreign result')",
                   foreign["id"], reference["id"])
        path = f"/api/resumes/{reference['id']}/compare/{own['id']}"
    calls = spies["llm"]
    response = api(owner).post(path)
    assert response.status_code == 200, response.text
    assert response.json()["reused"] is False
    assert response.json()["screening"]["ai_summary"] != "foreign result"
    assert spies["llm"] == calls + 1


def test_content_hash_does_not_reverse_directed_pair(api, make_user, db, spies):
    user = make_user("hash-direction")
    left = candidate(db, user, "a" * 64)
    right = candidate(db, user, "a" * 64)
    first = api(user).post(f"/api/resumes/{left['id']}/compare/{right['id']}")
    assert first.status_code == 200
    calls = spies["llm"]
    reversed_pair = api(user).post(f"/api/resumes/{right['id']}/compare/{left['id']}")
    assert reversed_pair.status_code == 200
    assert reversed_pair.json()["reused"] is False
    assert spies["llm"] == calls + 1
