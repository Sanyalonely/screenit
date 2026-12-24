"""Vacancy search: actor payload, item normalization and POST /api/vacancies/search.

Unit part needs no database. Integration part runs in-process against the local
PostgreSQL with a monkeypatched Apify transport, so no actor is ever started.
"""
from __future__ import annotations

import copy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from services import scraper

# Shape taken from a real APIFY_VACANCY_ACTOR dataset item (robota.ua).
ACTOR_VACANCY = {
    "jobId": "3d7734eabf8fcf72f07d61df89b23eb5b6fc031af366464d8ba9bcc4fb7fd691",
    "jobKey": "11046596",
    "title": "Middle Fullstack (Java + Angular) developer",
    "company": "Агропросперіс",
    "companyId": 2451400,
    "companyUrl": "http://www.agroprosperis.com/",
    "companyVerified": True,
    "isAgency": False,
    "location": "Киев",
    "cityId": 1,
    "cityName": "Киев",
    "latitude": 50.4500351,
    "longitude": 30.5241356,
    "salaryCurrency": "UAH",
    "description": "Група компаній фінансує виробництво та експорт агропродукції.",
    "descriptionHtml": " <head></head><p style=\"font-weight: 400\">текст</p>",
    "descriptionLength": 2108,
    "shortDescription": "Група компаній фінансує виробництво.",
    "employmentType": "full-time",
    "experienceLevel": "5+ years",
    "industry": "АПК",
    "isRemote": False,
    "isHot": True,
    "skills": ["Full Stack Developer", "Java", "Angular.JS", "... 2 more items"],
    "applyUrl": "https://robota.ua/company2451400/vacancy11046596",
    "postedDate": "2026-03-27T12:01:00.347",
    "portalUrl": "https://robota.ua/company2451400/vacancy11046596",
    "source": "robota.ua",
    "scrapedAt": "2026-03-28T09:04:32.662Z",
    "searchQuery": "developer",
    "detailFetched": True,
    "contentQuality": "full",
}


def actor_vacancy(**overrides):
    item = copy.deepcopy(ACTOR_VACANCY)
    item.update(overrides)
    return item


# --------------------------------------------------------------------- unit --

@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("asked", [1, 3, 5, 6, 10, 99])
async def test_both_actors_are_asked_for_the_delivery_window(monkeypatch, asked):
    """Layer 1: maxResults is the fixed window for both kinds, never the asked max_results.

    The asked value now bounds NEW rows in the endpoint, so the actor has to be told to walk
    the listing: min(asked, 5)/min(asked, 10) would silently keep the repeat-search bug.
    """
    monkeypatch.setattr(scraper.settings, "use_stubs", False)
    monkeypatch.setattr(scraper.settings, "apify_token", "test-only-token")
    monkeypatch.setattr(scraper.settings, "apify_cv_actor", "test-only-cv-actor")
    monkeypatch.setattr(scraper.settings, "apify_vacancy_actor", "test-only-vacancy-actor")
    monkeypatch.setattr(scraper.settings, "apify_vacancy_input", {})
    monkeypatch.setattr(scraper.settings, "apify_cv_input", {})
    transport = MagicMock(return_value=[])
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    await scraper.search_vacancies("java", max_results=asked)
    assert transport.call_args.args[1]["maxResults"] == scraper.ACTOR_WINDOW
    await scraper.search_resumes(["java"], max_results=asked)
    assert transport.call_args.args[1]["maxResults"] == scraper.ACTOR_WINDOW


@pytest.mark.unit
@pytest.mark.asyncio
async def test_vacancy_override_above_the_window_is_clamped_before_the_run(monkeypatch):
    monkeypatch.setattr(scraper.settings, "use_stubs", False)
    monkeypatch.setattr(scraper.settings, "apify_token", "test-only-token")
    monkeypatch.setattr(scraper.settings, "apify_vacancy_actor", "test-only-vacancy-actor")
    monkeypatch.setattr(scraper.settings, "apify_vacancy_input", {"maxResults": 500})
    transport = MagicMock(return_value=[])
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    await scraper.search_vacancies("java", max_results=None)
    assert transport.call_args.args[1]["maxResults"] == scraper.ACTOR_WINDOW


@pytest.mark.unit
@pytest.mark.asyncio
async def test_vacancy_dataset_read_matches_the_window(monkeypatch):
    """Layer 3 end-to-end: the dataset read limit is the window that was sent, not 5 or 10."""
    import apify_client

    client = MagicMock()
    client.actor.return_value.call.return_value = {"status": "SUCCEEDED", "defaultDatasetId": "test-dataset"}
    client.dataset.return_value.list_items.return_value = SimpleNamespace(items=[])
    monkeypatch.setattr(apify_client, "ApifyClient", MagicMock(return_value=client))
    monkeypatch.setattr(scraper.settings, "use_stubs", False)
    monkeypatch.setattr(scraper.settings, "apify_token", "test-only-token")
    monkeypatch.setattr(scraper.settings, "apify_vacancy_actor", "test-only-vacancy-actor")
    monkeypatch.setattr(scraper.settings, "apify_vacancy_input", {})
    items = await scraper.search_vacancies("java", max_results=10)
    assert items == []
    read = client.dataset.return_value.list_items.call_args.kwargs
    assert read["limit"] == scraper.ACTOR_WINDOW and read["timeout"] == timedelta(seconds=60)
    # The read limit and the actor input are the same value: the widened listing cannot shrink.
    assert client.actor.return_value.call.call_args.kwargs["run_input"]["maxResults"] == read["limit"]


@pytest.mark.unit
def test_vacancy_ceiling_is_five_and_resume_ceiling_is_ten():
    assert scraper.VACANCY_MAX_RESULTS == 5
    assert scraper.settings.scraper_max_limit == 10
    assert scraper.cap_results(10) == 10  # stub pool sizing stays on the old plan
    # The approved delivery window is wider than both plan limits, on purpose: cap_results and
    # scraper_max_limit no longer sit in the real request path (only in the offline stub).
    assert scraper.ACTOR_WINDOW == 15 > scraper.settings.scraper_max_limit >= scraper.VACANCY_MAX_RESULTS
    assert scraper.actor_window({"maxResults": 99}) == scraper.actor_window({}) == scraper.ACTOR_WINDOW
    assert scraper.actor_window({"maxResults": 4}) == 4  # an override may still lower it


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cv", "vacancy"])
async def test_actor_payloads_use_schema_fields(monkeypatch, kind):
    """ keywords/period/maxResults/fetchDetail for CVs, query/maxResults/includeDetails
    for vacancies; the old search/limit keys are gone (verified against each
    actor's public input schema)."""
    monkeypatch.setattr(scraper.settings, "use_stubs", False)
    monkeypatch.setattr(scraper.settings, "apify_token", "test-only-token")
    monkeypatch.setattr(scraper.settings, "apify_cv_actor", "test-only-cv-actor")
    monkeypatch.setattr(scraper.settings, "apify_vacancy_actor", "test-only-vacancy-actor")
    monkeypatch.setattr(scraper.settings, "apify_cv_input", {})
    monkeypatch.setattr(scraper.settings, "apify_vacancy_input", {})
    transport = MagicMock(return_value=[])
    monkeypatch.setattr(scraper, "_real_run_actor", transport)

    if kind == "cv":
        await scraper.search_resumes(["python", "docker"], max_results=3)
        payload = transport.call_args.args[1]
        # Exactly one ranked term ("python"), never the joined skill list; the asked
        # max_results (3) bounds new rows, the payload carries the window.
        assert payload == {"keywords": "python", "period": "All",
                           "maxResults": scraper.ACTOR_WINDOW, "fetchDetail": True}
    else:
        await scraper.search_vacancies("java developer", max_results=3)
        payload = transport.call_args.args[1]
        assert payload == {"query": "java developer", "maxResults": scraper.ACTOR_WINDOW,
                           "includeDetails": True}
    assert "search" not in payload and "limit" not in payload
    # The CV-side period widening must not leak into the vacancy actor input.
    assert ("period" in payload) == (kind == "cv")


@pytest.mark.unit
def test_normalize_vacancy_keeps_only_stored_columns():
    data = scraper.normalize_vacancy(ACTOR_VACANCY)
    assert set(data) == {"external_id", "title", "description", "required_skills",
                         "source_url", "company", "city_name"}
    assert data["external_id"] == ACTOR_VACANCY["jobId"]
    assert data["title"] == "Middle Fullstack (Java + Angular) developer"
    assert data["description"] == ACTOR_VACANCY["description"]
    assert data["required_skills"] == ["Full Stack Developer", "Java", "Angular.JS"]
    assert data["source_url"] == ACTOR_VACANCY["portalUrl"]
    assert data["company"] == "Агропросперіс"
    assert data["city_name"] == "Киев"
    # Salary, coordinates, HTML body, dates and flags never reach the payload.
    assert "descriptionHtml" not in repr(data) and "latitude" not in repr(data)
    assert "salaryCurrency" not in repr(data) and "postedDate" not in repr(data)


@pytest.mark.unit
def test_normalize_vacancy_prefers_description_then_short():
    assert scraper.normalize_vacancy(actor_vacancy(description=None))["description"] == "Група компаній фінансує виробництво."
    assert scraper.normalize_vacancy(actor_vacancy(description="  ", shortDescription="  "))["description"] is None


@pytest.mark.unit
def test_normalize_vacancy_source_url_is_apply_url_or_rejected():
    assert scraper.normalize_vacancy(actor_vacancy(portalUrl=None))["source_url"] == ACTOR_VACANCY["applyUrl"]
    for bad in ("javascript:alert(1)", "robota.ua/vacancy/1", "//robota.ua/x", "data:text/html,x",
                "x" * 600, "has\x00nul", 42, None):
        assert scraper.normalize_vacancy(actor_vacancy(portalUrl=bad, applyUrl=bad))["source_url"] is None, bad


@pytest.mark.unit
def test_normalize_vacancy_drops_pseudo_skills_and_duplicates():
    data = scraper.normalize_vacancy(actor_vacancy(skills=[
        "Java", "java", "... 5 more items", "… ще 3", "  ', ' ".join([""]) + "Docker",
        "", None, 7, "and 2 more items",
    ]))
    assert data["required_skills"] == ["Java", "java", "Docker"]


@pytest.mark.unit
@pytest.mark.parametrize("junk", [None, "text", 42, [], {}])
def test_normalize_vacancy_tolerates_junk_items(junk):
    data = scraper.normalize_vacancy(junk)
    assert data == {"external_id": None, "title": None, "description": None,
                    "required_skills": [], "source_url": None, "company": None, "city_name": None}


@pytest.mark.unit
def test_normalize_vacancy_accepts_stub_pool_shape():
    """Local stub items stay normalizable so development mode keeps working."""
    data = scraper.normalize_vacancy(scraper._VACANCY_POOL[0])
    assert data["external_id"] == "vb-2001"
    assert data["source_url"] == "https://robota.ua/vacancy/2001"
    assert data["required_skills"][:1] == ["python"]
    assert data["city_name"] == "Київ (remote)"


@pytest.mark.unit
def test_external_id_falls_back_to_job_key():
    assert scraper.normalize_vacancy(actor_vacancy(jobId=None))["external_id"] == "11046596"
    assert scraper.normalize_vacancy(actor_vacancy(jobId=None, jobKey=None))["external_id"] is None


@pytest.mark.unit
def test_real_defaults_and_stub_default_keep_the_suite_offline():
    """The suite must never inherit the developer's provider credentials.

    conftest clears them before backend imports; if this fails, a test could start
    a paid Apify run or LLM request instead of stopping at a configuration guard.
    """
    from config import settings

    assert settings.use_stubs is True
    assert settings.apify_token == "" and settings.apify_cv_actor == ""
    assert settings.apify_vacancy_actor == "" and settings.llm_api_key == ""


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cv", "vacancy"])
async def test_real_mode_never_builds_an_apify_client_without_a_token(monkeypatch, kind):
    """Proves the guard runs before any network object is created."""
    import apify_client

    constructor = MagicMock(side_effect=AssertionError("ApifyClient must not be constructed"))
    monkeypatch.setattr(apify_client, "ApifyClient", constructor)
    monkeypatch.setattr(scraper.settings, "use_stubs", False)
    monkeypatch.setattr(scraper.settings, "apify_token", "")
    monkeypatch.setattr(scraper.settings, "apify_cv_actor", "test-only-cv-actor")
    monkeypatch.setattr(scraper.settings, "apify_vacancy_actor", "test-only-vacancy-actor")
    call = (scraper.search_resumes(["python"]) if kind == "cv" else scraper.search_vacancies("python"))
    with pytest.raises(scraper.ServiceError, match="APIFY_TOKEN"):
        await call
    constructor.assert_not_called()


# ------------------------------------------------------------- integration --

@pytest.fixture
def real_mode(monkeypatch, client):
    """USE_STUBS off with a fake transport: no network, no actor run, no secrets."""
    monkeypatch.setattr(scraper.settings, "use_stubs", False)
    monkeypatch.setattr(scraper.settings, "apify_token", "test-only-token")
    monkeypatch.setattr(scraper.settings, "apify_vacancy_actor", "test-only-vacancy-actor")
    transport = MagicMock(return_value=[])
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    return transport


@pytest.mark.integration
def test_vacancy_search_creates_api_rows(api, make_user, db, client, real_mode):
    user = make_user("vsearch")
    real_mode.return_value = [actor_vacancy()]
    res = api(user).post("/api/vacancies/search", params={"query": "java developer"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert len(body["created"]) == 1 and body["skipped"] == [] and body["failed"] == []
    vacancy = body["created"][0]
    assert vacancy["source"] == "api"
    assert vacancy["external_id"] == ACTOR_VACANCY["jobId"]
    assert vacancy["source_url"] == ACTOR_VACANCY["portalUrl"]
    assert vacancy["company"] == "Агропросперіс"
    assert vacancy["city_name"] == "Киев"
    assert vacancy["required_skills"] == ["Full Stack Developer", "Java", "Angular.JS"]
    assert vacancy["vacancy_file_url"] is None and vacancy["vacancy_file_hash"] is None
    assert "descriptionHtml" not in vacancy and "latitude" not in vacancy

    rows = db.fetch("SELECT * FROM vacancies WHERE user_id=$1", user["id"])
    assert len(rows) == 1 and rows[0]["source"] == "api"
    listing = api(user).get("/api/vacancies").json()["vacancies"]
    assert [v["source_url"] for v in listing if v["id"] == vacancy["id"]] == [ACTOR_VACANCY["portalUrl"]]

    # The actor is asked for the delivery window, not for max_results (5).
    assert real_mode.call_args.args[1]["maxResults"] == scraper.ACTOR_WINDOW


@pytest.mark.integration
def test_vacancy_search_second_run_dedups_as_skipped(api, make_user, db, real_mode):
    user = make_user("vdedup")
    real_mode.return_value = [actor_vacancy(), actor_vacancy(jobId="other-42", title="Other",
                                                             portalUrl="https://robota.ua/v/2")]
    first = api(user).post("/api/vacancies/search", params={"query": "java"})
    assert first.status_code == 200 and len(first.json()["created"]) == 2
    second = api(user).post("/api/vacancies/search", params={"query": "java"})
    body = second.json()
    assert body["created"] == [] and len(body["skipped"]) == 2
    assert {s["external_id"] for s in body["skipped"]} == {ACTOR_VACANCY["jobId"], "other-42"}
    assert body["message"] == "Усі знайдені вакансії вже збережені"
    assert db.fetchval("SELECT count(*) FROM vacancies WHERE user_id=$1", user["id"]) == 2


@pytest.mark.integration
def test_vacancy_search_dedup_is_per_user(api, make_user, db, real_mode):
    owner, other = make_user("vowner"), make_user("vothers")
    real_mode.return_value = [actor_vacancy()]
    assert len(api(owner).post("/api/vacancies/search", params={"query": "java"}).json()["created"]) == 1
    res = api(other).post("/api/vacancies/search", params={"query": "java"})
    assert res.status_code == 200 and len(res.json()["created"]) == 1
    assert db.fetchval("SELECT count(*) FROM vacancies WHERE user_id=$1", owner["id"]) == 1
    assert db.fetchval("SELECT count(*) FROM vacancies WHERE user_id=$1", other["id"]) == 1


@pytest.mark.integration
def test_vacancy_search_reports_bad_and_unsaved_items(api, make_user, db, real_mode):
    user = make_user("vbad")
    real_mode.return_value = [
        actor_vacancy(jobId=None, jobKey=None),          # no dedup key in real mode
        actor_vacancy(jobId="no-title", title="   "),    # title is NOT NULL
        actor_vacancy(jobId="ok-urlless", portalUrl=None, applyUrl=None),
    ]
    res = api(user).post("/api/vacancies/search", params={"query": "java"})
    assert res.status_code == 200
    body = res.json()
    assert [f["detail"] for f in body["failed"]] == [
        "Некоректні дані знайденої вакансії", "У вакансії немає назви, не вдалося її зберегти",
    ]
    assert len(body["created"]) == 1 and body["created"][0]["source_url"] is None
    assert body["message"] == "Пошук завершено частково: деякі вакансії не вдалося обробити"
    assert db.fetchval("SELECT count(*) FROM vacancies WHERE user_id=$1", user["id"]) == 1


@pytest.mark.integration
@pytest.mark.parametrize("actor, token, expected", [
    ("", "test-only-token", "APIFY_VACANCY_ACTOR"),
    ("test-only-vacancy-actor", "", "APIFY_TOKEN"),
])
def test_vacancy_search_misconfiguration_is_502(api, make_user, db, monkeypatch, actor, token, expected):
    """Honest error instead of demo vacancies, and nothing written to the DB."""
    user = make_user("vcfg")
    monkeypatch.setattr(scraper.settings, "use_stubs", False)
    monkeypatch.setattr(scraper.settings, "apify_vacancy_actor", actor)
    monkeypatch.setattr(scraper.settings, "apify_token", token)
    transport = MagicMock(side_effect=AssertionError("no actor may run"))
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    res = api(user).post("/api/vacancies/search", params={"query": "java"})
    assert res.status_code == 502
    assert expected in res.json()["detail"]
    assert "test-only-token" not in res.text
    transport.assert_not_called()
    assert db.fetchval("SELECT count(*) FROM vacancies WHERE user_id=$1", user["id"]) == 0


@pytest.mark.integration
def test_vacancy_search_provider_failure_is_502(api, make_user, real_mode):
    user = make_user("vfail")
    real_mode.side_effect = scraper.ServiceError("Актор Apify не завершив роботу успішно")
    res = api(user).post("/api/vacancies/search", params={"query": "java"})
    assert res.status_code == 502
    assert res.json()["detail"] == "Актор Apify не завершив роботу успішно"


@pytest.mark.integration
def test_vacancy_search_empty_result_is_honest(api, make_user, db, real_mode):
    user = make_user("vempty")
    real_mode.return_value = []
    res = api(user).post("/api/vacancies/search", params={"query": "obscure"})
    assert res.status_code == 200
    body = res.json()
    assert body == {"found": 0, "created": [], "skipped": [], "failed": [], "message": "Вакансій не знайдено"}
    assert db.fetchval("SELECT count(*) FROM vacancies WHERE user_id=$1", user["id"]) == 0


@pytest.mark.integration
def test_vacancy_search_rejects_anonymous(api, real_mode):
    res = api(None).post("/api/vacancies/search", params={"query": "java"})
    assert res.status_code == 401
    assert res.json() == {"error": "Не авторизовано"}
    real_mode.assert_not_called()


@pytest.mark.integration
@pytest.mark.parametrize("params", [
    {"query": "java", "max_results": 0}, {"query": "java", "max_results": 6},
    {"query": "java", "max_results": 11}, {"query": "j"}, {},
    # Length is checked on the trimmed value: padding cannot smuggle a 1-letter search in.
    {"query": "  a  "}, {"query": "   "}, {"query": " "},
])
def test_vacancy_search_validates_params(api, make_user, real_mode, params):
    user = make_user("vparam")
    res = api(user).post("/api/vacancies/search", params=params)
    assert res.status_code == 422
    real_mode.assert_not_called()


@pytest.mark.integration
def test_vacancy_search_query_reaches_the_actor_trimmed(api, make_user, real_mode):
    user = make_user("vtrim")
    res = api(user).post("/api/vacancies/search", params={"query": "  java developer  "})
    assert res.status_code == 200, res.text
    assert real_mode.call_args.args[1]["query"] == "java developer"


@pytest.mark.integration
def test_vacancy_search_never_returns_more_than_five(api, make_user, db, real_mode):
    """Even an over-eager transport cannot push more than 5 vacancies into the answer."""
    user = make_user("vmax")
    real_mode.return_value = [actor_vacancy(jobId=f"job-{n}", title=f"Vacancy {n}",
                                            portalUrl=f"https://robota.ua/v/{n}") for n in range(9)]
    res = api(user).post("/api/vacancies/search", params={"query": "java", "max_results": 5})
    assert res.status_code == 200
    body = res.json()
    assert len(body["created"]) == 5
    assert len(body["created"]) + len(body["skipped"]) + len(body["failed"]) == 5
    assert db.fetchval("SELECT count(*) FROM vacancies WHERE user_id=$1", user["id"]) == 5
    # The window (15) is what goes out to the actor - that is the whole point of the change -
    # but the run stops at the 5th NEW vacancy: items job-5..job-8 are never handled, so they
    # are absent from found and from the database.
    assert real_mode.call_args.args[1]["maxResults"] == scraper.ACTOR_WINDOW
    assert body["found"] == 5
    assert db.fetchval("SELECT count(*) FROM vacancies WHERE user_id=$1 AND external_id "
                       "IN ('job-5','job-6','job-7','job-8')", user["id"]) == 0


@pytest.mark.integration
def test_vacancy_search_stub_mode_still_works(api, make_user, db, client, monkeypatch):
    """USE_STUBS=true (the default in tests) keeps serving the offline pool."""
    user = make_user("vstub")
    monkeypatch.setattr(scraper.settings, "use_stubs", True)
    transport = MagicMock(side_effect=AssertionError("stub mode must not run an actor"))
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    res = api(user).post("/api/vacancies/search", params={"query": "python", "max_results": 2})
    assert res.status_code == 200, res.text
    body = res.json()
    assert len(body["created"]) == 2 and body["failed"] == []
    transport.assert_not_called()
    assert {v["source"] for v in body["created"]} == {"api"}
    assert all(v["external_id"] for v in body["created"])


@pytest.mark.integration
def test_vacancy_search_does_not_touch_resume_paths(api, make_user, db, real_mode, spies):
    """A vacancy search stores no candidate rows and calls no LLM."""
    user = make_user("visolate")
    real_mode.return_value = [actor_vacancy()]
    res = api(user).post("/api/vacancies/search", params={"query": "java"})
    assert res.status_code == 200
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1", user["id"]) == 0
    assert spies["llm"] == 0 and spies["apify"] == 0
