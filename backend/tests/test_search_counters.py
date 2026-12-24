"""Per-run "found vs new" reporting and the candidates source filter.

The UI wants three honest numbers: how many actor items a search actually processed
(`found`), how many of them are new (`created` / `already_saved=False`), and which of
the user's candidates were uploaded by hand (`GET /api/candidates?source=upload`).
Integration tests run in-process against the local PostgreSQL with the Apify and LLM
transports mocked, so no actor is ever started and no credential is read.
"""
from __future__ import annotations

import copy
import hashlib

import pytest

from conftest import VACANCY_LINES, build_pdf
from test_real_calls import actor_item
from test_real_pipeline import upload
from test_review_fixes import real_transports
from test_vacancy_search import actor_vacancy

pytestmark = pytest.mark.integration

QUEUE_READY = "Пошук завершено, чергу кандидатів сформовано"
ALL_KNOWN = "Нових кандидатів не знайдено — усі знайдені вже збережені"
NO_RESUMES = "Схожих резюме не знайдено"
NO_VACANCIES = "Вакансій не знайдено"
DUPLICATE_RESUME = "Резюме вже було завантажено"


def cv_item(index: int) -> dict:
    """A fileless actor resume with its own external id and its own content hash."""
    item = copy.deepcopy(actor_item())
    item["resumeId"] = 22714760 + index
    item["contentHash"] = hashlib.sha256(f"counters-{index}".encode("utf-8")).hexdigest()
    return item


def vacancy_items(count: int) -> list[dict]:
    return [actor_vacancy(jobId=f"job-{n}", title=f"Вакансія {n}",
                          portalUrl=f"https://robota.ua/v/{n}") for n in range(count)]


# ------------------------------------------------------------------ defaults --

@pytest.mark.unit
def test_new_result_fields_are_optional_with_defaults():
    """Old clients keep working: every added field has a safe default."""
    from pydantic import ValidationError

    from models import (
        Candidate, QueuedCandidate, SearchResumesResult, SearchVacanciesResult,
        Vacancy, VacancyResumeSearchResult, VacancyUploadResult,
    )

    assert SearchResumesResult(source_candidate_id=1).found == 0
    assert SearchVacanciesResult().found == 0
    vacancy = Vacancy(id=1, title="Тест", source="upload")
    assert VacancyResumeSearchResult(vacancy=vacancy).found == 0
    assert VacancyResumeSearchResult(vacancy=vacancy).known == 0
    # The plain upload answer has nothing per-run to report, so it must stay as it was.
    assert "found" not in VacancyUploadResult.model_fields
    assert "known" not in VacancyUploadResult.model_fields
    assert QueuedCandidate(
        candidate=Candidate(id=1, source="api", status="pending"), required_total=0,
    ).already_saved is False
    for bad in (-1, "abc"):
        with pytest.raises(ValidationError):
            SearchResumesResult(source_candidate_id=1, found=bad)
        with pytest.raises(ValidationError):
            VacancyResumeSearchResult(vacancy=vacancy, known=bad)
    with pytest.raises(ValidationError):
        QueuedCandidate(candidate=Candidate(id=1, source="api", status="pending"),
                        required_total=0, already_saved="not-a-bool")


# ------------------------------------------------------------- resume search --

def test_similar_search_steps_over_saved_rows(api, make_user, monkeypatch):
    user = make_user("cnt-similar")
    reference = upload(api, user)  # upload runs in stub mode: no LLM, no Apify
    # The transport returns more items than max_results, so the run stops at the budget and
    # the next run walks past the rows it already saved instead of returning the same page.
    items = [cv_item(n) for n in range(3)]
    actor, _llm = real_transports(monkeypatch, [items, items, items])

    first = api(user).post(f"/api/resumes/{reference['id']}/similar-search", params={"max_results": 2})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["found"] == 2 == len(body["created"])  # stopped right after the 2nd new resume
    assert [c["external_id"] for c in body["created"]] == [str(items[0]["resumeId"]), str(items[1]["resumeId"])]
    assert body["skipped"] == [] and body["failed"] == []
    assert body["found"] == len(body["created"]) + len(body["skipped"]) + len(body["failed"])
    assert body["message"] == "Пошук завершено, знайдені резюме збережено"

    again = api(user).post(f"/api/resumes/{reference['id']}/similar-search", params={"max_results": 2})
    assert again.status_code == 200, again.text
    second = again.json()
    # The old slice would have stopped after the two saved rows and reported nothing new;
    # the window keeps going and finds the third one.
    assert second["found"] == 3 == len(items)
    assert [c["external_id"] for c in second["created"]] == [str(items[2]["resumeId"])]
    assert [s["detail"] for s in second["skipped"]] == [DUPLICATE_RESUME] * 2
    assert second["failed"] == []
    assert second["found"] == len(second["created"]) + len(second["skipped"]) + len(second["failed"])
    assert second["message"] == "Пошук завершено, знайдені резюме збережено"

    third = api(user).post(f"/api/resumes/{reference['id']}/similar-search", params={"max_results": 2})
    assert third.status_code == 200, third.text
    done = third.json()
    assert done["created"] == [] and done["failed"] == []
    assert done["found"] == 3 and len(done["skipped"]) == 3
    assert done["found"] == len(done["created"]) + len(done["skipped"]) + len(done["failed"])
    assert done["message"] == "Усі знайдені резюме вже збережені"
    assert actor.call_count == 3


def test_vacancy_resume_search_reports_found_and_new_vs_known(api, make_user, db, monkeypatch):
    user = make_user("cnt-queue")
    vac = upload(api, user, vacancy=True)
    fresh = [cv_item(0), cv_item(1)]
    # run 1: both new, run 2: the very same items, run 3: one known + one new
    real_transports(monkeypatch, [fresh, fresh, [cv_item(1), cv_item(2)]])
    api_path = f"/api/vacancies/{vac['id']}/resume-search"

    first = api(user).post(api_path)
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["found"] == 2 and body["known"] == 0 and len(body["queue"]) == 2
    assert [e["already_saved"] for e in body["queue"]] == [False, False]
    assert {e["candidate"]["external_id"] for e in body["queue"]} == {str(fresh[0]["resumeId"]), str(fresh[1]["resumeId"])}
    assert body["message"] == QUEUE_READY
    first_ids = [e["candidate"]["id"] for e in body["queue"]]

    second = api(user).post(api_path)
    assert second.status_code == 200, second.text
    repeat = second.json()
    assert repeat["found"] == 2 and repeat["known"] == 2
    assert [e["already_saved"] for e in repeat["queue"]] == [True, True]
    assert [e["candidate"]["id"] for e in repeat["queue"]] == first_ids  # same rows, nothing new
    assert repeat["message"] == ALL_KNOWN
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND source='api'", user["id"]) == 2

    third = api(user).post(api_path)
    assert third.status_code == 200, third.text
    mixed = third.json()
    # The queue holds only this run's items, NEW first: one candidate created now (cv_item(2))
    # and one re-queued from run 1 (cv_item(1)); both scored 73, so this order is the actor
    # order, not a score sort.
    assert mixed["found"] == 2 and mixed["known"] == 1
    assert [(e["candidate"]["external_id"], e["already_saved"]) for e in mixed["queue"]] == [
        (str(cv_item(2)["resumeId"]), False), (str(cv_item(1)["resumeId"]), True),
    ]
    assert mixed["message"] == QUEUE_READY  # at least one new candidate keeps the old text
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND source='api'", user["id"]) == 3


def test_found_is_zero_when_the_actor_returns_no_items(api, make_user, db, monkeypatch):
    from services import scraper

    user = make_user("cnt-empty")
    reference = upload(api, user)
    vac = upload(api, user, vacancy=True)
    real_transports(monkeypatch, [[], [], []])
    monkeypatch.setattr(scraper.settings, "apify_vacancy_actor", "test-only-vacancy-actor")

    similar = api(user).post(f"/api/resumes/{reference['id']}/similar-search").json()
    queue = api(user).post(f"/api/vacancies/{vac['id']}/resume-search").json()
    vacancies = api(user).post("/api/vacancies/search", params={"query": "java"}).json()
    assert [similar["found"], queue["found"], vacancies["found"]] == [0, 0, 0]
    assert similar["created"] == similar["skipped"] == similar["failed"] == []
    assert queue["queue"] == [] and vacancies["created"] == []
    assert similar["message"] == NO_RESUMES
    assert queue["message"] == "Резюме не знайдено"
    assert vacancies["message"] == NO_VACANCIES
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND source='api'", user["id"]) == 0
    assert db.fetchval("SELECT count(*) FROM vacancies WHERE user_id=$1 AND source='api'", user["id"]) == 0


# ---------------------------------------------------------------------------
# Vacancy search.
# ---------------------------------------------------------------------------

def test_vacancy_search_steps_over_saved_rows(api, make_user, db, monkeypatch):
    from services import scraper

    user = make_user("cnt-vacsearch")
    items = vacancy_items(3)  # more than max_results asks for
    actor, _llm = real_transports(monkeypatch, [items, items, items])
    monkeypatch.setattr(scraper.settings, "apify_vacancy_actor", "test-only-vacancy-actor")

    first = api(user).post("/api/vacancies/search", params={"query": "java", "max_results": 2})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["found"] == 2 == len(body["created"])  # stopped on the budget, job-2 untouched
    assert body["skipped"] == [] and body["failed"] == []
    assert body["found"] == len(body["created"]) + len(body["skipped"]) + len(body["failed"])
    assert body["created"][0]["external_id"] == "job-0"
    assert body["message"] == "Пошук завершено, знайдені вакансії збережено"
    assert db.fetchval("SELECT count(*) FROM vacancies WHERE user_id=$1", user["id"]) == 2

    again = api(user).post("/api/vacancies/search", params={"query": "java", "max_results": 2})
    assert again.status_code == 200, again.text
    second = again.json()
    assert second["found"] == 3 and len(second["created"]) == 1 and len(second["skipped"]) == 2
    assert second["created"][0]["external_id"] == "job-2"
    assert second["failed"] == []
    assert second["found"] == len(second["created"]) + len(second["skipped"]) + len(second["failed"])
    assert second["message"] == "Пошук завершено, знайдені вакансії збережено"
    assert db.fetchval("SELECT count(*) FROM vacancies WHERE user_id=$1", user["id"]) == 3

    third = api(user).post("/api/vacancies/search", params={"query": "java", "max_results": 2}).json()
    assert third["created"] == [] and len(third["skipped"]) == 3 and third["found"] == 3
    assert third["message"] == "Усі знайдені вакансії вже збережені"
    assert db.fetchval("SELECT count(*) FROM vacancies WHERE user_id=$1", user["id"]) == 3
    assert actor.call_count == 3


def test_vacancy_upload_answer_keeps_its_old_shape(api, make_user):
    """`found` belongs to the search endpoints only, never to a plain upload."""
    user = make_user("cnt-upload-shape")
    res = api(user).upload("/api/vacancies/upload", "v.pdf", build_pdf(VACANCY_LINES))
    assert res.status_code == 201, res.text
    body = res.json()
    assert set(body) == {"vacancy", "queue", "failed_candidate_ids", "message"}
    assert body["queue"] == [] and body["failed_candidate_ids"] == []
    assert body["message"] == "Вакансію успішно завантажено"


# ------------------------------------------------------------ source filter --

def test_candidates_source_filter_splits_upload_and_api(api, make_user, db):
    user = make_user("src-filter")
    uploaded = upload(api, user)
    search = api(user).post(f"/api/resumes/{uploaded['id']}/similar-search", params={"max_results": 2})
    assert search.status_code == 200, search.text
    api_ids = [c["id"] for c in search.json()["created"]]
    assert len(api_ids) == 2

    only_uploads = api(user).get("/api/candidates", params={"source": "upload"}).json()["candidates"]
    assert [c["id"] for c in only_uploads] == [uploaded["id"]]
    only_api = api(user).get("/api/candidates", params={"source": "api"}).json()["candidates"]
    assert {c["id"] for c in only_api} == set(api_ids)
    assert {c["source"] for c in only_api} == {"api"}

    # Without the parameter the endpoint behaves exactly as before: all rows, newest first.
    plain = api(user).get("/api/candidates").json()["candidates"]
    assert {c["id"] for c in plain} == set(api_ids) | {uploaded["id"]}
    assert len(plain) == len(only_uploads) + len(only_api)
    stamps = [c["created_at"] for c in plain]
    assert stamps == sorted(stamps, reverse=True)
    assert [r["id"] for r in db.fetch(
        "SELECT id FROM candidates WHERE user_id=$1 ORDER BY created_at DESC", user["id"])] == [c["id"] for c in plain]

    # An unknown source is a validation error, never a silent "everything" filter.
    assert api(user).get("/api/candidates", params={"source": "bogus"}).status_code == 422
    # The new parameter does not weaken authentication.
    anon = api(None).get("/api/candidates", params={"source": "upload"})
    assert anon.status_code == 401 and anon.json() == {"error": "Не авторизовано"}


def test_candidates_source_and_status_filters_combine(api, make_user):
    user = make_user("src-status")
    uploaded = upload(api, user)
    created = api(user).post(f"/api/resumes/{uploaded['id']}/similar-search",
                             params={"max_results": 2}).json()["created"]
    assert len(created) == 2
    api_ids = [c["id"] for c in created]
    patch = api(user).patch(f"/api/candidates/{api_ids[0]}/status", json={"status": "accepted"})
    assert patch.status_code == 200, patch.text

    def ids(**params):
        return [c["id"] for c in api(user).get("/api/candidates", params=params).json()["candidates"]]

    assert ids(source="api", status="accepted") == [api_ids[0]]
    assert ids(source="upload", status="accepted") == []
    assert ids(source="upload", status="pending") == [uploaded["id"]]
    assert ids(source="api", status="pending") == [api_ids[1]]
    # each filter on its own still works as before
    assert set(ids(status="pending")) == {uploaded["id"], api_ids[1]}
    assert set(ids(source="api")) == set(api_ids)
