"""Actor/LLM variation contracts, real PostgreSQL, and fully mocked external I/O."""
from copy import deepcopy
import json
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from config import Settings, settings
from services import ai_service, scraper
from test_real_calls import actor_item
from test_real_pipeline import upload
from test_review_fixes import real_transports, search, compare_similar


@pytest.mark.unit
@pytest.mark.parametrize("has_file", [False, None, True])
@pytest.mark.parametrize("text", [False, True])
@pytest.mark.parametrize("stubs", [False, True])
def test_can_save_without_file_decision_table(monkeypatch, has_file, text, stubs):
    item = {"speciality": "Python"} if text else {}
    if has_file is not None:
        item["hasFile"] = has_file
    monkeypatch.setattr(settings, "use_stubs", stubs)
    assert scraper.can_save_without_file(item) is (has_file is False or (not stubs and text))


@pytest.mark.unit
@pytest.mark.parametrize("item", [None, [], 1, {}])
def test_can_save_without_file_invalid_items(monkeypatch, item):
    monkeypatch.setattr(settings, "use_stubs", False)
    assert scraper.can_save_without_file(item) is False


@pytest.mark.unit
@pytest.mark.parametrize("value, expected", [
    ("none", "none"), ("NONE", "none"), ("Strict", "strict"), ("bogus", "lax"), ("", "lax"),
])
def test_settings_session_cookie_samesite_falls_back_to_lax(monkeypatch, value, expected):
    monkeypatch.setenv("SESSION_COOKIE_SAMESITE", value)
    assert Settings().session_cookie_samesite == expected


@pytest.mark.unit
def test_settings_cors_origins_merge_frontend_url_alias(monkeypatch):
    monkeypatch.setenv("CORS_ORIGINS", "http://localhost:5173,")
    monkeypatch.delenv("FRONTEND-URL", raising=False)
    monkeypatch.delenv("FRONTEND_URL", raising=False)
    assert Settings().cors_origins == ["http://localhost:5173"]
    monkeypatch.setenv("FRONTEND-URL", "https://app.example.test/")
    assert Settings().cors_origins == ["http://localhost:5173", "https://app.example.test"]
    monkeypatch.setenv("FRONTEND-URL", "http://localhost:5173")   # duplicate collapses
    assert Settings().cors_origins == ["http://localhost:5173"]
    monkeypatch.delenv("FRONTEND-URL")
    monkeypatch.setenv("FRONTEND_URL", "https://alt.example.test")  # underscore alias also works
    assert Settings().cors_origins == ["http://localhost:5173", "https://alt.example.test"]


@pytest.mark.unit
@pytest.mark.parametrize("value, expected", [
    ("require", "require"), ("  Require  ", "require"), ("VERIFY-FULL", "verify-full"),
    ("disable", "disable"), ("bogus", "prefer"), ("", "prefer"), ("none", "prefer"),
])
def test_settings_db_ssl_modes(monkeypatch, value, expected):
    monkeypatch.setenv("DB_SSL", value)
    monkeypatch.delenv("DB-SSL", raising=False)
    assert Settings().db_ssl == expected


def test_settings_db_ssl_default_alias_and_priority(monkeypatch):
    monkeypatch.delenv("DB_SSL", raising=False)
    monkeypatch.delenv("DB-SSL", raising=False)
    assert Settings().db_ssl == "prefer"    # local portable PG has no TLS (proved by probe)
    monkeypatch.setenv("DB-SSL", "require")
    assert Settings().db_ssl == "require"   # cloud alias
    monkeypatch.setenv("DB_SSL", "disable")
    assert Settings().db_ssl == "disable"   # canonical beats alias


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["disable", "prefer", "require"])
async def test_init_pool_forwards_ssl_mode(monkeypatch, mode):
    import database

    calls = {}

    async def fake_create_pool(**kwargs):
        calls.update(kwargs)
        return object()

    monkeypatch.setattr(database, "_pool", None)
    monkeypatch.setattr(database.asyncpg, "create_pool", fake_create_pool)
    monkeypatch.setattr(database.settings, "db_ssl", mode)
    try:
        await database.init_pool()
    finally:
        monkeypatch.setattr(database, "_pool", None)
    assert calls["ssl"] == mode
    assert calls["min_size"] == 1 and calls["max_size"] == 10
    assert "dsn" in calls


@pytest.mark.unit
@pytest.mark.parametrize("name, attribute", [("APIFY_CV_INPUT", "apify_cv_input"),
                                             ("APIFY_VACANCY_INPUT", "apify_vacancy_input")])
@pytest.mark.parametrize("value", ["", "{", "[]", "null", "42", "true"])
def test_actor_input_invalid_overrides_are_empty(monkeypatch, name, attribute, value):
    monkeypatch.setenv(name, value)
    assert getattr(Settings(), attribute) == {}


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cv", "vacancy"])
async def test_actor_input_shallow_override(monkeypatch, kind):
    name = "APIFY_CV_INPUT" if kind == "cv" else "APIFY_VACANCY_INPUT"
    attribute = "apify_cv_input" if kind == "cv" else "apify_vacancy_input"
    # maxResults above the plan limit must be clamped, every other key passes through.
    override = {"maxResults": 99, "maxItems": 4, "options": {"city": "Київ"}}
    monkeypatch.setenv(name, json.dumps(override))
    monkeypatch.setattr(settings, attribute, getattr(Settings(), attribute))
    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "apify_token", "test-only-token")
    monkeypatch.setattr(settings, "apify_cv_actor" if kind == "cv" else "apify_vacancy_actor", "test-only-actor")
    transport = MagicMock(return_value=[])
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    if kind == "cv":
        await scraper.search_resumes(["python", "docker"], max_results=2)
        # Only the single ranked term ("python") is sent, never the whole skill list.
        expected = {"keywords": "python", "period": "All", "fetchDetail": True, **override}
        # Both kinds get the same fixed delivery window: maxResults no longer follows
        # max_results, it is the listing the actor has to walk to find NEW rows.
        expected["maxResults"] = scraper.ACTOR_WINDOW
    else:
        await scraper.search_vacancies("python", max_results=2)
        expected = {"query": "python", "includeDetails": True, **override}
        # The vacancy ceiling (5) now bounds created rows in the endpoint, not the actor input.
        expected["maxResults"] = scraper.ACTOR_WINDOW
    transport.assert_called_once_with("test-only-actor", expected)
    assert getattr(settings, attribute) == override


def cv_transport(monkeypatch):
    """Real CV mode with the actor transport replaced: no network, no actor run."""
    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "apify_token", "test-only-token")
    monkeypatch.setattr(settings, "apify_cv_actor", "test-only-actor")
    monkeypatch.setattr(settings, "apify_cv_input", {})
    transport = MagicMock(return_value=[])
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    return transport


@pytest.mark.unit
@pytest.mark.asyncio
async def test_resume_keywords_is_one_term_not_the_skill_list(monkeypatch):
    """Robota.ua reads the free-text keywords as "all terms at once", so ten skills (and
    even four, e.g. "ci/cd docker fastapi git") return zero public CVs. One term goes out."""
    transport = cv_transport(monkeypatch)
    skills = ["ci/cd", "docker", "fastapi", "git", "javascript", "linux",
              "postgresql", "python", "rest api", "sql"]
    await scraper.search_resumes(skills, max_results=5)
    keywords = transport.call_args.args[1]["keywords"]
    assert keywords == "python"
    assert " " not in keywords, "keywords must stay a single term"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_resume_title_steers_the_single_keyword(monkeypatch):
    transport = cv_transport(monkeypatch)
    await scraper.search_resumes(["javascript", "react"], max_results=5, title="Python Developer")
    assert transport.call_args.args[1]["keywords"] == "python"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_search_resumes_still_accepts_two_positional_arguments(monkeypatch):
    """Old call style search_resumes(skills, max_results) must keep working."""
    transport = cv_transport(monkeypatch)
    await scraper.search_resumes(["java", "spring"], 3)
    assert transport.call_args.args[1] == {"keywords": "java", "period": "All",
                                           "maxResults": scraper.ACTOR_WINDOW, "fetchDetail": True}


@pytest.mark.unit
@pytest.mark.asyncio
async def test_stub_mode_still_receives_the_full_skill_list(monkeypatch):
    """Offline development keeps its behaviour: full skills, title ignored."""
    monkeypatch.setattr(settings, "use_stubs", True)
    stub = MagicMock(return_value=[])
    monkeypatch.setattr(scraper, "_stub_search", stub)
    skills = ["python", "docker", "react", "sql"]
    await scraper.search_resumes(skills, max_results=3, title="Go Developer")
    assert stub.call_args.args == (skills, 3)


@pytest.mark.unit
@pytest.mark.parametrize("skills, title, expected", [
    # 1. known word in the title (languages before frameworks) beats the skills list.
    (["javascript", "react"], "Python Developer", "python"),
    (["python", "django"], "Senior FastAPI Engineer", "fastapi"),
    (["python"], "C++/C# Developer", "c#"),          # c# is ranked before c++
    (["python"], ".NET Team Lead", ".net"),
    (["python"], "Розробник Python", "python"),      # cyrillic around a latin term
    # 2. no usable title -> language by RANK, not by the order inside skills.
    (["javascript", "python"], None, "python"),
    (["typescript", "java"], None, "java"),
    (["java", "javascript"], "Team Lead", "java"),
    (["sql", "excel"], "", "sql"),
    (["php", "laravel"], "   \n  ", "php"),          # blank/multiline title = no title
    # 3. no language -> framework by rank.
    (["fastapi", "django"], "Dev", "django"),
    (["vue", "angular"], None, "angular"),
    (["node.js", "express"], None, "express"),
    (["react native", "xamarin"], None, "react"),    # shorter ranked term shadows it
    # 4. nothing known -> first non-empty skill.
    (["docker", "excel"], "Analyst", "docker"),
    (["mysql", "excel"], None, "mysql"),             # "sql" must not fire inside "mysql"
    (["logo design", "go"], None, "go"),             # "go" must not fire inside "logo"
    (["objective-c", "ios"], None, "objective-c"),
    (["1С:Предприятие", "excel"], None, "1с"),       # cyrillic variant of the term
    # junk is ignored, never invented from
    (["", None, 7, "   ", "python"], 42, "python"),
    (["python"], ["Swift Developer"], "python"),     # non-string title = no title
    ([], None, ""),
    (["", "  "], "Manager", ""),
    (None, "Python Developer", "python"),
])
def test_pick_cv_keyword_priority(skills, title, expected):
    assert scraper._pick_cv_keyword(skills, title) == expected


@pytest.mark.unit
@pytest.mark.asyncio
async def test_resume_search_widens_the_actor_period(monkeypatch):
    """The actor defaults to ThreeMonths; we ask for the whole archive instead."""
    transport = cv_transport(monkeypatch)
    await scraper.search_resumes(["python"], max_results=5)
    payload = transport.call_args.args[1]
    assert payload["period"] == scraper.CV_SEARCH_PERIOD == "All"
    assert payload["maxResults"] == scraper.ACTOR_WINDOW and payload["fetchDetail"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_cv_input_override_wins_over_period_and_keywords(monkeypatch):
    """APIFY_CV_INPUT is merged after these defaults, so an operator can re-point both."""
    monkeypatch.setenv("APIFY_CV_INPUT", json.dumps({"period": "Week", "keywords": "fastapi", "maxResults": 99}))
    monkeypatch.setattr(settings, "apify_cv_input", getattr(Settings(), "apify_cv_input"))
    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "apify_token", "test-only-token")
    monkeypatch.setattr(settings, "apify_cv_actor", "test-only-actor")
    transport = MagicMock(return_value=[])
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    await scraper.search_resumes(["python", "docker", "redis", "kafka", "sql"], max_results=3)
    sent = transport.call_args.args[1]
    assert sent["keywords"] == "fastapi" and sent["period"] == "Week"
    # The window is the ceiling even when the override asks for more than the window.
    assert sent["maxResults"] == scraper.ACTOR_WINDOW


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cv", "vacancy"])
@pytest.mark.parametrize("junk", ["100", None, 0, -5, True, 1.5])
async def test_actor_max_results_override_is_always_capped(monkeypatch, kind, junk):
    """An override can lower maxResults, never raise it above the window or blank it out.

    A junk value falls back to the full window on purpose: silently shrinking the listing
    is exactly the repeat-search bug this window exists to fix.
    """
    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "apify_token", "test-only-token")
    monkeypatch.setattr(settings, "apify_cv_actor" if kind == "cv" else "apify_vacancy_actor", "test-only-actor")
    monkeypatch.setattr(settings, "apify_cv_input" if kind == "cv" else "apify_vacancy_input", {"maxResults": junk})
    transport = MagicMock(return_value=[])
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    if kind == "cv":
        await scraper.search_resumes(["python"], max_results=2)
    else:
        await scraper.search_vacancies("python", max_results=2)
    sent = transport.call_args.args[1]
    assert sent["maxResults"] == scraper.ACTOR_WINDOW


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind, asked", [("cv", 2), ("vacancy", 5)])
@pytest.mark.parametrize("override", [1, 3, scraper.ACTOR_WINDOW, 99])
async def test_actor_window_is_the_only_ceiling_of_max_results(monkeypatch, kind, asked, override):
    """Exactly two values can appear: the operator's smaller override, or the window."""
    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "apify_token", "test-only-token")
    monkeypatch.setattr(settings, "apify_cv_actor" if kind == "cv" else "apify_vacancy_actor", "test-only-actor")
    monkeypatch.setattr(settings, "apify_cv_input" if kind == "cv" else "apify_vacancy_input",
                        {"maxResults": override})
    transport = MagicMock(return_value=[])
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    if kind == "cv":
        await scraper.search_resumes(["python"], max_results=asked)
    else:
        await scraper.search_vacancies("python", max_results=asked)
    assert transport.call_args.args[1]["maxResults"] == min(override, scraper.ACTOR_WINDOW)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["cv", "vacancy"])
async def test_actor_overrides_do_not_change_stubs(monkeypatch, kind):
    monkeypatch.setattr(settings, "use_stubs", True)
    monkeypatch.setattr(settings, "apify_cv_input", {"limit": 1})
    monkeypatch.setattr(settings, "apify_vacancy_input", {"limit": 1})
    transport = MagicMock(side_effect=AssertionError("Stub cannot run actor"))
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    items = (await scraper.search_resumes(["python"], max_results=2) if kind == "cv"
             else await scraper.search_vacancies("python", max_results=2))
    assert len(items) == 2
    transport.assert_not_called()


def completion(content, reason="stop"):
    return {"choices": [{"finish_reason": reason, "message": {"content": content}}]}


@pytest.mark.unit
@pytest.mark.parametrize("wrapper", ["%s", "```json\n%s\n```", "Ось результат:\n%s\nДякую.",
                                     "Пояснення перед відповіддю\n```json\n%s\n```\nКінець"])
def test_llm_wrapped_json_success(wrapper):
    raw = json.dumps({"match_score": "120", "ai_summary": " Огляд {Python} "})
    assert ai_service.parse_completion(completion(wrapper % raw)) == {
        "match_score": 100, "ai_summary": "Огляд {Python}", "matched": [], "missing": [],
    }


@pytest.mark.unit
@pytest.mark.parametrize("raw, message", [
    ("garbage", "некоректний JSON"),
    ("prefix {not json} suffix", "некоректний JSON"),
    ('prefix {"match_score":1} {"match_score":2}', "некоректний JSON"),
    ('prefix {"match_score":true,"ai_summary":"Огляд"}', "некоректну оцінку"),
    ('prefix {"match_score":42,"ai_summary":null}', "коректного огляду"),
])
def test_llm_wrapped_json_keeps_validation(raw, message):
    with pytest.raises(ai_service.ServiceError, match=message):
        ai_service.parse_completion(completion(raw))


@pytest.mark.unit
@pytest.mark.parametrize("reason", ["length", "content_filter"])
def test_llm_wrapped_json_still_rejects_incomplete(reason):
    with pytest.raises(ai_service.ServiceError, match="незавершену"):
        ai_service.parse_completion(completion('prefix {"match_score":42,"ai_summary":"Огляд"}', reason))


def search_log(kind, saved, dup, failed, reasons, new=None, known=None):
    """Exact counter part of a search run's logger.info line.

    Only the vacancy resume-search reports the new/known split of its queue, so the
    expected text depends on which endpoint ran.
    """
    counters = f" new={new} known={known}" if kind == "vacancy" else ""
    return f"saved={saved} dup={dup} failed={failed}{counters} reasons={reasons}"


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["similar", "vacancy"])
@pytest.mark.parametrize("has_file", [None, True])
@pytest.mark.parametrize("hash_source", ["actor", "fallback"])
def test_real_actor_degrades_to_text_and_dedups(api, make_user, db, monkeypatch, caplog, kind, has_file, hash_source):
    user = make_user(f"degrade-{kind}-{has_file}-{hash_source}")
    reference = upload(api, user, vacancy=kind == "vacancy")
    item = actor_item()
    if has_file is None:
        item.pop("hasFile")
    else:
        item["hasFile"] = has_file
    if hash_source == "fallback":
        item.pop("contentHash")
    duplicate = deepcopy(item)
    duplicate["resumeId"] += 1
    _, llm = real_transports(monkeypatch, [[item], [duplicate]])
    download = AsyncMock(side_effect=AssertionError("Structured real items cannot download"))
    monkeypatch.setattr(scraper, "get_resume_file", download)
    caplog.set_level(logging.INFO, logger="main")

    first = search(api, user, reference, kind)
    result = first["created"][0] if kind == "similar" else first["queue"][0]["candidate"]
    assert result["resume_file_hash"] is result["resume_file_url"] is None
    assert "Наявність авто" in result["resume_text"]
    compare_similar(api, user, reference, result, kind)
    second = search(api, user, reference, kind)
    if kind == "similar":
        assert not second["created"] and len(second["skipped"]) == 1
    else:
        assert not second["queue"]
    assert llm.call_count == 1
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND source='api'", user["id"]) == 1
    download.assert_not_called()
    assert search_log(kind, 1, 0, 0, "{}", new=1, known=0) in caplog.text
    assert search_log(kind, 0, 1, 0, "{}", new=0, known=0) in caplog.text


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["similar", "vacancy"])
@pytest.mark.parametrize("has_file", [None, False, True])
def test_real_actor_without_file_or_text_is_explicit_failure(api, make_user, db, monkeypatch, caplog, kind, has_file):
    user = make_user(f"no-text-{kind}-{has_file}")
    reference = upload(api, user, vacancy=kind == "vacancy")
    item = {"resumeId": 22714760}
    if has_file is not None:
        item["hasFile"] = has_file
    _, llm = real_transports(monkeypatch, [[item]])
    download = AsyncMock(side_effect=AssertionError("No verified real file contract"))
    monkeypatch.setattr(scraper, "get_resume_file", download)
    caplog.set_level(logging.INFO, logger="main")
    path = (f"/api/resumes/{reference['id']}/similar-search" if kind == "similar"
            else f"/api/vacancies/{reference['id']}/resume-search")
    response = api(user).post(path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body["failed"]) == 1 and "немає файлу і немає тексту" in body["failed"][0]["detail"]
    assert "reason=no_file_no_text" in caplog.text
    assert search_log(kind, 0, 0, 1, "{'no_file_no_text': 1}", new=0, known=0) in caplog.text
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND source='api'", user["id"]) == 0
    download.assert_not_called()
    llm.assert_not_called()


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["similar", "vacancy"])
@pytest.mark.parametrize("item", [None, {}])
def test_bad_real_actor_items_are_logged(api, make_user, monkeypatch, caplog, kind, item):
    user = make_user(f"bad-item-{kind}")
    reference = upload(api, user, vacancy=kind == "vacancy")
    real_transports(monkeypatch, [[item]])
    caplog.set_level(logging.INFO, logger="main")
    path = (f"/api/resumes/{reference['id']}/similar-search" if kind == "similar"
            else f"/api/vacancies/{reference['id']}/resume-search")
    response = api(user).post(path)
    assert response.status_code == 200 and len(response.json()["failed"]) == 1
    assert "reason=bad_item" in caplog.text
    assert search_log(kind, 0, 0, 1, "{'bad_item': 1}", new=0, known=0) in caplog.text


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["similar", "vacancy"])
@pytest.mark.parametrize("reason", ["file_unavailable", "bad_pdf", "extract_failed", "save_failed"])
def test_search_failure_diagnostics_hide_exception_details(api, make_user, monkeypatch, caplog, kind, reason):
    import main
    user = make_user(f"logs-{kind}-{reason}")
    reference = upload(api, user, vacancy=kind == "vacancy")
    monkeypatch.setattr(settings, "use_stubs", True)
    monkeypatch.setattr(scraper, "search_resumes", AsyncMock(return_value=[scraper._CV_POOL[0]]))
    marker = "TEST-ONLY-PRIVATE-DETAIL"
    if reason == "file_unavailable":
        monkeypatch.setattr(scraper, "get_resume_file", AsyncMock(side_effect=OSError(marker)))
    elif reason == "bad_pdf":
        monkeypatch.setattr(scraper, "get_resume_file", AsyncMock(return_value=b"not PDF"))
    else:
        error = scraper.ServiceError(marker) if reason == "extract_failed" else ValueError(marker)
        error.__cause__ = RuntimeError("TEST-ONLY-CHAIN-DETAIL")
        monkeypatch.setattr(main, "_persist_found_resume", AsyncMock(side_effect=error))
    caplog.set_level(logging.INFO, logger="main")
    path = (f"/api/resumes/{reference['id']}/similar-search" if kind == "similar"
            else f"/api/vacancies/{reference['id']}/resume-search")
    response = api(user).post(path)
    assert response.status_code == 200 and len(response.json()["failed"]) == 1
    warnings = [record for record in caplog.records if record.name == "main" and record.levelno == logging.WARNING]
    assert len(warnings) == 1 and warnings[0].getMessage() == f"resume search reason={reason}"
    assert bool(warnings[0].exc_info) is (reason != "bad_pdf")
    assert marker not in caplog.text and "TEST-ONLY-CHAIN-DETAIL" not in caplog.text
    assert search_log(kind, 0, 0, 1, f"{{'{reason}': 1}}", new=0, known=0) in caplog.text


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["pair", "vacancy"])
def test_legacy_screening_row_returns_computed_details_without_llm(api, make_user, db, spies, kind):
    user = make_user(f"legacy-{kind}")
    reference = upload(api, user, vacancy=kind == "vacancy")
    cand = db.fetch(
        """INSERT INTO candidates (user_id, skills, resume_text, source, status)
           VALUES ($1, '["python", "selenium"]'::jsonb, 'Python resume text pytest-legacy', 'api', 'pending')
           RETURNING id""",
        user["id"],
    )[0]
    if kind == "vacancy":
        db.execute("INSERT INTO screenings (candidate_id, vacancy_id, match_score, ai_summary) VALUES ($1,$2,55,'Старий огляд')",
                   cand["id"], reference["id"])
        path = f"/api/resumes/{cand['id']}/compare-vacancy/{reference['id']}"
    else:
        db.execute("INSERT INTO screenings (candidate_id, original_candidate_id, match_score, ai_summary) VALUES ($1,$2,55,'Старий огляд')",
                   cand["id"], reference["id"])
        path = f"/api/resumes/{reference['id']}/compare/{cand['id']}"

    llm_before = spies["llm"]
    response = api(user).post(path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["reused"] is True
    assert spies["llm"] == llm_before              # legacy row: no LLM call
    sc = body["screening"]
    assert sc["ai_summary"] == "Старий огляд" and sc["match_score"] == 55
    # Requirements come from the reference side; the candidate has only python and selenium.
    assert sorted(sc["matched"]) == ["python"]
    assert set(sc["missing"]) == {"docker", "fastapi", "postgresql"}
    assert sc["required_total"] == 4 and sc["match_percent"] == 25
    required = {s.lower() for s in (reference["required_skills"] if kind == "vacancy" else reference["skills"])}
    assert set(sc["matched"]) | set(sc["missing"]) == required  # union is the reference requirement list
    row = db.fetch("SELECT matched, missing, match_percent, required_total FROM screenings WHERE id=$1", sc["id"])[0]
    assert row["matched"] is row["missing"] is row["match_percent"] is row["required_total"] is None


@pytest.mark.integration
def test_new_comparison_rows_store_structured_result(api, make_user, db):
    user = make_user("cmp-struct")
    reference = upload(api, user)
    required = reference["skills"]
    found = api(user).post(f"/api/resumes/{reference['id']}/similar-search", params={"max_results": 1}).json()["created"][0]
    response = api(user).post(f"/api/resumes/{reference['id']}/compare/{found['id']}")
    assert response.status_code == 200, response.text
    sc = response.json()["screening"]
    assert isinstance(sc["matched"], list) and isinstance(sc["missing"], list)
    assert set(sc["matched"]) | set(sc["missing"]) == {s.lower() for s in required}
    assert not set(sc["matched"]) & set(sc["missing"])
    assert sc["required_total"] == len(set(required))
    assert sc["match_percent"] == round(100 * len(sc["matched"]) / len(required))
    stored = db.fetch("SELECT matched, missing, match_percent, required_total FROM screenings WHERE id=$1", sc["id"])[0]
    assert stored["matched"] == sc["matched"] and stored["missing"] == sc["missing"]
    assert stored["match_percent"] == sc["match_percent"] and stored["required_total"] == sc["required_total"]


@pytest.mark.integration
def test_vacancy_queue_entries_carry_structured_result(api, make_user):
    user = make_user("queue-struct")
    vac = upload(api, user, vacancy=True)
    body = api(user).post(f"/api/vacancies/{vac['id']}/resume-search", params={"max_results": 2}).json()
    assert body["queue"]
    for entry in body["queue"]:
        assert isinstance(entry["matched"], list) and isinstance(entry["missing"], list)
        assert type(entry["required_total"]) is int and entry["required_total"] >= 0
        assert entry["match_percent"] is None or 0 <= entry["match_percent"] <= 100
        assert set(entry["matched"]) | set(entry["missing"]) == {s.lower() for s in vac["required_skills"]}


@pytest.mark.integration
def test_candidate_photo_and_birth_roundtrip_api_and_db(api, make_user, db, monkeypatch):
    from datetime import date
    from services import scraper

    user = make_user("photo-birth")
    reference = upload(api, user)
    item = actor_item()
    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "apify_cv_actor", "test-only-actor")
    monkeypatch.setattr(settings, "apify_token", "test-only-token")
    monkeypatch.setattr(scraper, "_real_run_actor", MagicMock(return_value=[item]))
    created = api(user).post(f"/api/resumes/{reference['id']}/similar-search").json()["created"]
    assert created and created[0]["photo_url"] == item["photoUrl"]
    assert created[0]["birth_date"] == "1978-05-28"
    stored = db.fetch("SELECT photo_url, birth_date FROM candidates WHERE id=$1", created[0]["id"])[0]
    assert stored["photo_url"] == item["photoUrl"] and stored["birth_date"] == date(1978, 5, 28)


@pytest.mark.integration
@pytest.mark.parametrize("kind", ["similar", "vacancy"])
def test_endpoints_hand_the_actor_one_ranked_keyword(api, make_user, monkeypatch, kind):
    """Real mode with a mocked transport: both search endpoints must send exactly one
    ranked term plus the widened period, not the skill list of the reference document."""
    from services import scraper

    user = make_user(f"kw-{kind}")
    reference = upload(api, user, vacancy=kind == "vacancy")
    actor, _llm = real_transports(monkeypatch, [[actor_item()]])
    search(api, user, reference, kind)
    payload = actor.call_args.args[1]
    assert payload["period"] == scraper.CV_SEARCH_PERIOD == "All"
    assert payload["keywords"] == "python"
    assert " " not in payload["keywords"]
