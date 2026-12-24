"""The fixed actor delivery window and the "how many NEW results" budget of each search.

robota.ua always starts its listing with the same entries, so asking the actor for exactly
max_results items made every repeat search return rows the user already had. ACTOR_WINDOW
widens what the actor scrapes AND what is read back from the dataset, while the endpoints
walk that window in actor order and stop as soon as max_results NEW records exist.

Unit tests need no database. Integration tests run in-process against the local PostgreSQL
with the Apify and LLM transports mocked: no actor is started, no token is read, and no
request leaves the machine.
"""
from __future__ import annotations

import pytest

from config import settings
from services import scraper
from test_real_calls import apify_mock
from test_real_pipeline import upload
from test_review_fixes import real_transports
from test_search_counters import ALL_KNOWN, DUPLICATE_RESUME, QUEUE_READY, cv_item, vacancy_items

pytestmark = pytest.mark.integration

ALL_RESUMES_SAVED = "Усі знайдені резюме вже збережені"
ALL_VACANCIES_SAVED = "Усі знайдені вакансії вже збережені"
RESUME_READY = "Пошук завершено, знайдені резюме збережено"
VACANCY_READY = "Пошук завершено, знайдені вакансії збережено"


def api_resume_ids(db, user_id):
    return {row["external_id"] for row in db.fetch(
        "SELECT external_id FROM candidates WHERE user_id=$1 AND source='api'", user_id)}


def vacancy_ids(db, user_id):
    return sorted(row["external_id"] for row in db.fetch(
        "SELECT external_id FROM vacancies WHERE user_id=$1", user_id))


def cv_ids(indexes):
    return [str(cv_item(n)["resumeId"]) for n in indexes]


# ---------------------------------------------------------------- the window --

@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cv", "vacancy"])
@pytest.mark.parametrize("override, expected", [
    (None, scraper.ACTOR_WINDOW),                     # nothing set -> the full window
    ({"maxResults": 500}, scraper.ACTOR_WINDOW),      # an override cannot raise it
    ({"maxResults": 4}, 4),                           # an override may lower it
])
async def test_window_is_sent_and_read_back(monkeypatch, kind, override, expected):
    """The trap this pins: a window of 15 must not shrink to cap_results()=10 on the read.

    Both numbers come from one helper, so the widened listing cannot silently become the old
    five-or-ten-item behaviour again at the dataset layer.
    """
    client = apify_mock(monkeypatch, {"status": "SUCCEEDED", "defaultDatasetId": "test-dataset"})
    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "apify_cv_actor", "test-only-cv-actor")
    monkeypatch.setattr(settings, "apify_vacancy_actor", "test-only-vacancy-actor")
    monkeypatch.setattr(settings, "apify_cv_input", override or {})
    monkeypatch.setattr(settings, "apify_vacancy_input", override or {})

    if kind == "cv":
        await scraper.search_resumes(["python"], max_results=5)
    else:
        await scraper.search_vacancies("python", max_results=5)

    sent = client.actor.return_value.call.call_args.kwargs["run_input"]["maxResults"]
    read = client.dataset.return_value.list_items.call_args.kwargs["limit"]
    assert sent == expected and read == expected


# ------------------------------------------------------- repeat search (resumes) --

def test_repeat_similar_search_walks_past_saved_resumes(api, make_user, db, monkeypatch):
    user = make_user("win-similar")
    reference = upload(api, user)  # upload runs in stub mode: no LLM, no Apify
    first_five = [cv_item(n) for n in range(5)]
    window = [cv_item(n) for n in range(7)]
    actor, _llm = real_transports(monkeypatch, [first_five, window])

    first = api(user).post(f"/api/resumes/{reference['id']}/similar-search", params={"max_results": 5})
    assert first.status_code == 200, first.text
    run_one = first.json()
    assert run_one["found"] == 5 and len(run_one["created"]) == 5
    assert run_one["skipped"] == [] and run_one["failed"] == []

    again = api(user).post(f"/api/resumes/{reference['id']}/similar-search", params={"max_results": 5})
    assert again.status_code == 200, again.text
    run_two = again.json()
    # The five saved rows are stepped over (skipped, never re-created) and the window keeps
    # going, so the two profiles the old slice never reached are returned as new.
    assert [s["detail"] for s in run_two["skipped"]] == [DUPLICATE_RESUME] * 5
    assert [c["external_id"] for c in run_two["created"]] == cv_ids([5, 6])
    assert run_two["failed"] == []
    assert run_two["found"] == 7
    assert run_two["found"] == len(run_two["created"]) + len(run_two["skipped"]) + len(run_two["failed"])
    assert run_two["message"] == RESUME_READY
    # No duplicate rows: seven distinct external ids, one candidate each.
    assert api_resume_ids(db, user["id"]) == set(cv_ids(range(7)))
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND source='api'", user["id"]) == 7
    assert actor.call_count == 2


def test_all_known_window_creates_nothing(api, make_user, db, monkeypatch):
    user = make_user("win-allknown")
    reference = upload(api, user)
    items = [cv_item(n) for n in range(4)]
    real_transports(monkeypatch, [items, items])
    path = f"/api/resumes/{reference['id']}/similar-search"

    first = api(user).post(path, params={"max_results": 4}).json()
    assert len(first["created"]) == 4 and first["found"] == 4
    again = api(user).post(path, params={"max_results": 4}).json()
    assert again["created"] == [] and again["failed"] == []
    assert again["found"] == 4 and len(again["skipped"]) == 4
    assert again["message"] == ALL_RESUMES_SAVED
    assert api_resume_ids(db, user["id"]) == set(cv_ids(range(4)))


def test_run_stops_as_soon_as_the_new_budget_is_full(api, make_user, db, monkeypatch):
    user = make_user("win-stop")
    reference = upload(api, user)
    items = [cv_item(n) for n in range(7)]
    real_transports(monkeypatch, [items])

    body = api(user).post(f"/api/resumes/{reference['id']}/similar-search", params={"max_results": 3}).json()
    assert [c["external_id"] for c in body["created"]] == cv_ids([0, 1, 2])
    assert body["found"] == 3 and body["skipped"] == [] and body["failed"] == []
    # Items 4..7 of the window were never handled: not counted, not written.
    assert api_resume_ids(db, user["id"]) == set(cv_ids([0, 1, 2]))


@pytest.mark.parametrize("max_results", [1, 2, 5, 10])
def test_created_never_exceeds_max_results(api, make_user, db, monkeypatch, max_results):
    user = make_user(f"win-budget-{max_results}")
    reference = upload(api, user)
    real_transports(monkeypatch, [[cv_item(n) for n in range(12)]])

    body = api(user).post(f"/api/resumes/{reference['id']}/similar-search",
                          params={"max_results": max_results}).json()
    assert len(body["created"]) == max_results
    assert body["found"] == len(body["created"]) + len(body["skipped"]) + len(body["failed"])
    assert len(api_resume_ids(db, user["id"])) == max_results


# ---------------------------------------------------------------- vacancy side --

def test_all_known_vacancy_window_creates_nothing(api, make_user, db, monkeypatch):
    user = make_user("win-vacall")
    monkeypatch.setattr(scraper.settings, "apify_vacancy_actor", "test-only-vacancy-actor")
    items = vacancy_items(3)
    real_transports(monkeypatch, [items, items])

    first = api(user).post("/api/vacancies/search", params={"query": "java", "max_results": 3}).json()
    assert len(first["created"]) == 3 and first["found"] == 3
    again = api(user).post("/api/vacancies/search", params={"query": "java", "max_results": 3}).json()
    assert again["created"] == [] and again["failed"] == []
    assert again["found"] == 3 and len(again["skipped"]) == 3
    assert again["message"] == ALL_VACANCIES_SAVED
    assert vacancy_ids(db, user["id"]) == sorted(f"job-{n}" for n in range(3))


@pytest.mark.parametrize("max_results", [1, 3, 5])
def test_vacancy_search_budget_and_window_together(api, make_user, db, monkeypatch, max_results):
    user = make_user(f"win-vacbudget-{max_results}")
    monkeypatch.setattr(scraper.settings, "apify_vacancy_actor", "test-only-vacancy-actor")
    real_transports(monkeypatch, [vacancy_items(12)])

    body = api(user).post("/api/vacancies/search", params={"query": "java", "max_results": max_results}).json()
    assert len(body["created"]) == max_results  # the endpoint budget, not the window, decides
    assert body["found"] == max_results
    assert body["found"] == len(body["created"]) + len(body["skipped"]) + len(body["failed"])
    assert vacancy_ids(db, user["id"]) == sorted(f"job-{n}" for n in range(max_results))


def test_vacancy_search_walks_past_saved_vacancies(api, make_user, db, monkeypatch):
    user = make_user("win-vacwalk")
    monkeypatch.setattr(scraper.settings, "apify_vacancy_actor", "test-only-vacancy-actor")
    real_transports(monkeypatch, [vacancy_items(5), vacancy_items(9)])

    first = api(user).post("/api/vacancies/search", params={"query": "java", "max_results": 5}).json()
    assert first["found"] == 5 and len(first["created"]) == 5 and first["skipped"] == []
    again = api(user).post("/api/vacancies/search", params={"query": "java", "max_results": 5}).json()
    assert [s["external_id"] for s in again["skipped"]] == [f"job-{n}" for n in range(5)]
    assert [c["external_id"] for c in again["created"]] == [f"job-{n}" for n in range(5, 9)]
    assert again["found"] == 9
    assert again["found"] == len(again["created"]) + len(again["skipped"]) + len(again["failed"])
    assert again["message"] == VACANCY_READY
    assert vacancy_ids(db, user["id"]) == sorted(f"job-{n}" for n in range(9))


# -------------------------------------------------------------------- queue --

def test_resume_search_queue_leads_with_new_rows(api, make_user, db, monkeypatch):
    user = make_user("win-queue")
    vac = upload(api, user, vacancy=True)
    three = [cv_item(n) for n in range(3)]
    real_transports(monkeypatch, [three, three])
    path = f"/api/vacancies/{vac['id']}/resume-search"

    first = api(user).post(path, params={"max_results": 2})
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["found"] == 2 and body["known"] == 0
    assert [e["candidate"]["external_id"] for e in body["queue"]] == cv_ids([0, 1])
    assert [e["already_saved"] for e in body["queue"]] == [False, False]
    assert body["message"] == QUEUE_READY

    again = api(user).post(path, params={"max_results": 2}).json()
    # cv_item(2) is the only new candidate and must lead the queue. found counts all three
    # handled items, known counts the two that already existed - more than the single known
    # entry that fits the queue budget of 2.
    assert again["found"] == 3 and again["known"] == 2
    assert [e["candidate"]["external_id"] for e in again["queue"]] == cv_ids([2, 0])
    assert [e["already_saved"] for e in again["queue"]] == [False, True]
    assert len(again["queue"]) <= 2
    assert again["message"] == QUEUE_READY
    assert api_resume_ids(db, user["id"]) == set(cv_ids(range(3)))


def test_resume_search_processes_only_until_the_budget_is_full(api, make_user, db, monkeypatch):
    user = make_user("win-queue-cap")
    vac = upload(api, user, vacancy=True)
    real_transports(monkeypatch, [[cv_item(n) for n in range(8)]])

    body = api(user).post(f"/api/vacancies/{vac['id']}/resume-search", params={"max_results": 3}).json()
    # Three new candidates are enough: items 4..8 of the window are never handled.
    assert [e["candidate"]["external_id"] for e in body["queue"]] == cv_ids([0, 1, 2])
    assert [e["already_saved"] for e in body["queue"]] == [False, False, False]
    assert body["found"] == 3 and body["known"] == 0
    assert body["failed"] == [] and body["failed_candidate_ids"] == []
    assert api_resume_ids(db, user["id"]) == set(cv_ids([0, 1, 2]))


def test_resume_search_all_known_queue_message(api, make_user, monkeypatch):
    user = make_user("win-queue-known")
    vac = upload(api, user, vacancy=True)
    two = [cv_item(n) for n in range(2)]
    real_transports(monkeypatch, [two, two])
    path = f"/api/vacancies/{vac['id']}/resume-search"

    api(user).post(path)  # first run creates both candidates
    again = api(user).post(path).json()
    assert again["found"] == 2 and again["known"] == 2
    assert [e["already_saved"] for e in again["queue"]] == [True, True]
    assert again["message"] == ALL_KNOWN


# ------------------------------------------------- contracts that must not move --

@pytest.mark.parametrize("params", [
    {"max_results": 0}, {"max_results": 11},
])
def test_resume_endpoints_keep_their_query_bounds(api, make_user, monkeypatch, params):
    """The window does not widen the product limits of max_results."""
    user = make_user("win-bounds")
    reference = upload(api, user)
    vac = upload(api, user, vacancy=True)
    real_transports(monkeypatch, [[]])
    for path in (f"/api/resumes/{reference['id']}/similar-search",
                 f"/api/vacancies/{vac['id']}/resume-search"):
        res = api(user).post(path, params=params)
        assert res.status_code == 422, (path, params)


def test_anonymous_and_misconfigured_searches_are_unchanged(api, make_user, monkeypatch):
    user = make_user("win-errors")
    reference = upload(api, user)
    vac = upload(api, user, vacancy=True)
    real_transports(monkeypatch, [[]])

    for call in (lambda: api(None).post(f"/api/resumes/{reference['id']}/similar-search"),
                 lambda: api(None).post(f"/api/vacancies/{vac['id']}/resume-search"),
                 lambda: api(None).post("/api/vacancies/search", params={"query": "java"})):
        res = call()
        assert res.status_code == 401 and res.json() == {"error": "Не авторизовано"}, call

    # Real mode with no configured CV actor stays a 502 with our own text.
    monkeypatch.setattr(scraper.settings, "use_stubs", False)
    monkeypatch.setattr(scraper.settings, "apify_cv_actor", "")
    res = api(user).post(f"/api/resumes/{reference['id']}/similar-search")
    assert res.status_code == 502 and "APIFY_CV_ACTOR" in res.json()["detail"]
