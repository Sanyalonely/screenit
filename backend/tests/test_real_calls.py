"""Real-call contracts verified with synthetic credentials and mocked transports."""
from contextlib import asynccontextmanager
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
import json
import threading

import pytest

from config import Settings, settings
from services import ai_service, scraper

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def mocked_content_hash_lookup(monkeypatch):
    # Unit persistence uses fake connections; real hash dedup has integration coverage.
    import database
    monkeypatch.setattr(database, "content_hash_exists", AsyncMock(return_value=False))


def actor_item():
    # Relevant fields of the supplied Robota.ua example; no external files needed.
    return {
        "resumeId": 22714760, "firstName": "Роман", "cityName": "Ужгород",
        "speciality": "Водій з авто,будь яка", "salaryExpected": 20000,
        "salaryCurrency": "грн.", "sourceUrl": "https://robota.ua/candidates/22714760",
        "photoUrl": "https://robota.ua/photos/22714760.jpg", "birthDate": "1978-05-28T00:00:00",
        "age": 47,
        "contentHash": "4d41e16ec19549d8319d90be40d2023ea5c64e0922ec6dd61d6f380ac5271c09",
        "hasFile": False, "isHasTextSection": False,
        "experienceSummary": [{"position": "Оператор, верстатів з ЧПУ", "company": "ТОВ Конвектор",
                               "startDate": "лют 2016", "endDate": "лют 2023", "datesDiff": "7 років"}],
        "educations": [{"name": "Фінансово-економічний інститут", "speciality": "правознавство",
                        "location": "Ірпінь", "yearOfGraduation": 1999}],
        "additionals": [{"name": "Водійське посвідчення", "description": "Наявність авто",
                         "descriptionHtml": "DO NOT USE HTML", "descriptionMarkdown": "DO NOT USE MARKDOWN"}],
    }


@pytest.mark.parametrize("canonical, alias, attribute", [
    ("DATABASE_URL", "DB-URL", "database_url"),
    ("LLM_API_KEY", "LLM-API", "llm_api_key"),
    ("APIFY_TOKEN", "Apify-API", "apify_token"),
    ("APIFY_CV_ACTOR", "SCRAPER-ID", "apify_cv_actor"),
])
def test_cloud_aliases_canonical_priority_including_empty(monkeypatch, canonical, alias, attribute):
    monkeypatch.delenv(canonical, raising=False)
    monkeypatch.setenv(alias, "test-only-alias")
    assert getattr(Settings(), attribute) == "test-only-alias"
    monkeypatch.setenv(canonical, "test-only-canonical")
    assert getattr(Settings(), attribute) == "test-only-canonical"
    monkeypatch.setenv(canonical, "")
    assert getattr(Settings(), attribute) == ""


def test_real_defaults_and_stub_default(monkeypatch):
    for key in ("LLM_BASE_URL", "LLM_MODEL", "APIFY_CV_ACTOR", "APIFY_VACANCY_ACTOR", "SCRAPER-ID", "USE_STUBS"):
        monkeypatch.delenv(key, raising=False)
    configured = Settings()
    assert configured.llm_base_url == "https://api.bazaarlink.ai/v1"
    assert configured.llm_model == "auto:free"
    assert configured.apify_cv_actor == configured.apify_vacancy_actor == ""
    assert configured.use_stubs is True


def test_supplied_real_actor_metadata():
    item = actor_item()
    assert scraper.normalize_resume_metadata(item) == {
        "external_id": "22714760", "content_hash": item["contentHash"],
        "city_name": "Ужгород", "source_url": item["sourceUrl"],
        "salary_expected": 20000, "salary_currency": "UAH",
        "photo_url": item["photoUrl"], "birth_date": date(1978, 5, 28),
    }


@pytest.mark.parametrize("photo, expected", [
    ("https://robota.ua/photos/a.jpg", "https://robota.ua/photos/a.jpg"),
    ("  http://example.test/x.png  ", "http://example.test/x.png"),
    ("HTTPS://EXAMPLE.TEST/X", "HTTPS://EXAMPLE.TEST/X"),
    ("ftp://example.test/x", None),
    ("robota.ua/photos/a.jpg", None),
    ("https://" + "a" * 500, None),
    ("https://ex.test/a\x00b", None),
    ("\ud800https://ex.test/a", None),
    (42, None), (True, None), (None, None),
])
def test_resume_metadata_photo_url_only_http_https(photo, expected):
    assert scraper.normalize_resume_metadata({"photoUrl": photo})["photo_url"] == expected


@pytest.mark.parametrize("source, expected", [
    ("https://robota.ua/v/1", "https://robota.ua/v/1"),
    ("  http://example.test/x  ", "http://example.test/x"),
    ("HTTPS://EXAMPLE.TEST/X", "HTTPS://EXAMPLE.TEST/X"),
    ("javascript:alert(1)", None),
    ("data:text/html,<script>alert(1)</script>", None),
    ("file:///etc/passwd", None),
    ("", None),
    ("https://" + "a" * 500, None),
    ("https://ex.test/a\x00b", None),
    (42, None), (True, None), (None, None),
])
def test_resume_metadata_source_url_only_http_https(source, expected):
    assert scraper.normalize_resume_metadata({"sourceUrl": source})["source_url"] == expected


def test_resume_metadata_source_url_falls_back_to_resume_url():
    item = {"sourceUrl": "javascript:alert(1)", "resume_url": "https://robota.ua/v/2"}
    assert scraper.normalize_resume_metadata(item)["source_url"] == "https://robota.ua/v/2"


@pytest.mark.parametrize("birth, expected", [
    ("1978-05-28T00:00:00", date(1978, 5, 28)),
    ("1978-05-28", date(1978, 5, 28)),
    (" 1978-05-28T12:34:56 ", date(1978, 5, 28)),
    ("1978-02-30T00:00:00", None),      # invalid calendar date
    ("2024-02-29", date(2024, 2, 29)),  # leap day is valid
    ("28-05-1978", None),
    ("1978/05/28", None),
    ("1978-13-01", None),
    ("1978-05-28 whatever", None),   # arbitrary tail is not an ISO time suffix
    ("1978-05-28T12:34:56Z", date(1978, 5, 28)),
    ("1978-05-28 12:34", date(1978, 5, 28)),
    (19780528, None), (None, None),
])
def test_resume_metadata_birth_date_is_iso_calendar_date(birth, expected):
    assert scraper.normalize_resume_metadata({"birthDate": birth})["birth_date"] == expected


def test_structured_resume_text_and_profile():
    item = actor_item()
    text = scraper.build_resume_text(item)
    for fragment in (item["speciality"], "Оператор", "ТОВ Конвектор", "лют 2016", "лют 2023",
                     "7 років", "правознавство", "Ірпінь", "1999", "Наявність авто"):
        assert fragment in text
    assert "DO NOT USE" not in text
    profile = scraper.fileless_resume_profile(item)
    assert profile["full_name"] == "Роман" and profile["experience_years"] == 7
    assert profile["text"] == text
    item.pop("contentHash")
    first = scraper.normalize_resume_metadata(item)["content_hash"]
    assert first and len(first) == 64
    item["additionals"][0]["description"] = "Python Docker"
    assert scraper.normalize_resume_metadata(item)["content_hash"] != first
    assert scraper.fileless_resume_profile(item)["skills"] == ["docker", "python"]


@pytest.mark.parametrize("item", [None, [], {}, {"speciality": "\x00", "experienceSummary": "bad"},
                                            {"educations": [None, 1, {}], "additionals": [{"description": "\ud800"}]}])
def test_structured_resume_ignores_invalid_data(item):
    assert scraper.build_resume_text(item) == ""


@pytest.mark.parametrize("value, expected", [(False, True), (True, False), (None, False), ("false", False), (0, False)])
def test_fileless_requires_explicit_boolean(value, expected):
    assert scraper.is_fileless_resume({"hasFile": value}) is expected


def test_fileless_empty_and_oversized_profiles_rejected(monkeypatch):
    with pytest.raises(scraper.ServiceError, match="немає тексту"):
        scraper.fileless_resume_profile({})
    monkeypatch.setattr(scraper, "MAX_PDF_TEXT_BYTES", 4)
    with pytest.raises(scraper.ServiceError, match="ліміт"):
        scraper.fileless_resume_profile(actor_item())


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_fileless_persistence_bypasses_file_operations(monkeypatch, duplicate):
    import main
    connection = object()

    @asynccontextmanager
    async def acquire():
        yield connection

    @asynccontextmanager
    async def transaction(conn, key, user_id):
        assert conn is connection and key == "api:22714760" and user_id == 42
        yield

    monkeypatch.setattr(main.database, "candidate_connection", acquire)
    monkeypatch.setattr(main.database, "resume_upload_transaction", transaction)
    monkeypatch.setattr(main.database, "external_id_exists", AsyncMock(return_value=duplicate))
    hash_lookup = AsyncMock(side_effect=AssertionError("NULL file hash must not be queried"))
    monkeypatch.setattr(main.database, "resume_hash_exists", hash_lookup)
    insert = AsyncMock(return_value={"id": 42, "source": "api", "status": "pending"})
    monkeypatch.setattr(main.database, "insert_candidate", insert)
    extract = AsyncMock(side_effect=AssertionError("File-less item must not extract a file"))
    save = MagicMock(side_effect=AssertionError("File-less item must not save a file"))
    monkeypatch.setattr(main.document_extraction, "analyze_resume", extract)
    monkeypatch.setattr(main.file_utils, "save_upload", save)
    result = await main._persist_found_resume(None, "unused.pdf", 42, item=actor_item())
    if duplicate:
        assert result is None
        insert.assert_not_called()
    else:
        assert result.id == 42
        kwargs = insert.call_args.kwargs
        assert kwargs["resume_file_url"] is kwargs["resume_file_hash"] is None
        assert kwargs["content_hash"] == actor_item()["contentHash"]
        assert "Наявність авто" in kwargs["resume_text"]
    hash_lookup.assert_not_called()
    extract.assert_not_called()
    save.assert_not_called()


def apify_mock(monkeypatch, run):
    import apify_client
    client = MagicMock()
    client.actor.return_value.call.return_value = run
    client.dataset.return_value.list_items.return_value = SimpleNamespace(items=[actor_item()])
    constructor = MagicMock(return_value=client)
    monkeypatch.setattr(apify_client, "ApifyClient", constructor)
    monkeypatch.setattr(settings, "apify_token", "test-only-token")
    return client


@pytest.mark.parametrize("model_result", [False, True])
def test_apify_call_timeout_dataset_limit_and_sdk_result(monkeypatch, model_result):
    from apify_client._models import Run
    run = (Run.model_construct(status="SUCCEEDED", default_dataset_id="test-dataset") if model_result
           else {"status": "SUCCEEDED", "defaultDatasetId": "test-dataset"})
    client = apify_mock(monkeypatch, run)
    assert scraper._real_run_actor("test-only-actor", {"keywords": "python", "maxResults": 2}) == [actor_item()]
    kwargs = client.actor.return_value.call.call_args.kwargs
    assert kwargs["run_timeout"] == kwargs["wait_duration"] == kwargs["timeout"] == timedelta(seconds=300)
    assert kwargs["logger"] is None
    client.dataset.assert_called_once_with("test-dataset")
    assert client.dataset.return_value.list_items.call_args.kwargs == {"limit": 2, "timeout": timedelta(seconds=60)}


@pytest.mark.parametrize("status", [None, "TIMED_OUT", "RUNNING", "FAILED"])
def test_apify_non_success_does_not_read_dataset(monkeypatch, status):
    client = apify_mock(monkeypatch, {"status": status})
    with pytest.raises(scraper.ServiceError):
        scraper._real_run_actor("test-only-actor", {"limit": 5})
    client.dataset.assert_not_called()


@pytest.mark.parametrize("error", [TimeoutError("private provider detail"), RuntimeError("private provider detail")])
def test_apify_errors_are_sanitized(monkeypatch, error):
    client = apify_mock(monkeypatch, None)
    client.actor.return_value.call.side_effect = error
    with pytest.raises(scraper.ServiceError) as raised:
        scraper._real_run_actor("test-only-actor", {})
    assert "private provider detail" not in str(raised.value)
    assert "Apify" in str(raised.value)


@pytest.mark.asyncio
async def test_resume_search_requires_configured_actor(monkeypatch):
    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "apify_cv_actor", "")
    with pytest.raises(scraper.ServiceError, match="APIFY_CV_ACTOR"):
        await scraper.search_resumes(["python"])


@pytest.mark.asyncio
async def test_vacancy_search_without_actor_is_an_error_not_a_stub(monkeypatch):
    """Real mode must fail honestly: demo vacancies are never passed off as results."""
    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "apify_vacancy_actor", "")
    monkeypatch.setattr(settings, "apify_token", "test-only-token")
    transport = MagicMock(return_value=[{"title": "mock vacancy"}])
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    with pytest.raises(scraper.ServiceError, match="APIFY_VACANCY_ACTOR"):
        await scraper.search_vacancies("python", max_results=2)
    transport.assert_not_called()


@pytest.mark.asyncio
async def test_vacancy_search_without_token_is_an_error(monkeypatch):
    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "apify_vacancy_actor", "test-only-vacancy-actor")
    monkeypatch.setattr(settings, "apify_token", "")
    transport = MagicMock(return_value=[{"title": "mock vacancy"}])
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    with pytest.raises(scraper.ServiceError, match="APIFY_TOKEN"):
        await scraper.search_vacancies("python", max_results=2)
    transport.assert_not_called()


@pytest.mark.asyncio
async def test_vacancy_search_real_mode_uses_the_actor(monkeypatch):
    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "apify_vacancy_actor", "test-only-vacancy-actor")
    monkeypatch.setattr(settings, "apify_token", "test-only-token")
    transport = MagicMock(return_value=[{"title": "mock vacancy"}])
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    items = await scraper.search_vacancies("python", max_results=2)
    assert items == [{"title": "mock vacancy"}]
    # The asked max_results (2) bounds new rows in the endpoint; the actor gets the window.
    transport.assert_called_once_with(
        "test-only-vacancy-actor",
        {"query": "python", "maxResults": scraper.ACTOR_WINDOW, "includeDetails": True},
    )


@pytest.mark.asyncio
async def test_stub_mode_vacancy_search_still_uses_the_pool(monkeypatch):
    """Local development keeps the offline pool; only real mode lost that shortcut."""
    monkeypatch.setattr(settings, "use_stubs", True)
    transport = MagicMock(side_effect=AssertionError("Stub cannot run actor"))
    monkeypatch.setattr(scraper, "_real_run_actor", transport)
    items = await scraper.search_vacancies("python", max_results=2)
    assert len(items) == 2
    transport.assert_not_called()


@pytest.mark.asyncio
async def test_real_llm_contract_runs_off_event_loop(monkeypatch):
    import requests
    current_thread = threading.get_ident()
    observed_threads = []
    response = MagicMock()
    response.json.return_value = {"choices": [{"message": {"content": '{"match_score":73,"ai_summary":"Коректний огляд"}'},
                                               "finish_reason": "stop"}]}

    def post(*args, **kwargs):
        observed_threads.append(threading.get_ident())
        assert args == ("https://api.bazaarlink.ai/v1/chat/completions",)
        assert kwargs["timeout"] == 60 and kwargs["json"]["temperature"] == 0
        assert kwargs["json"]["model"] == "auto:free"
        assert kwargs["headers"] == {"Authorization": "Bearer test-only-token"}
        return response

    transport = MagicMock(side_effect=post)
    monkeypatch.setattr(requests, "post", transport)
    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "llm_api_key", "test-only-token")
    monkeypatch.setattr(settings, "llm_base_url", "https://api.bazaarlink.ai/v1/")
    monkeypatch.setattr(settings, "llm_model", "auto:free")
    result = await ai_service.compare_profiles({"resume_text": "python"}, {"skills": ["python"]}, "резюме vs резюме")
    assert result == {"match_score": 73, "ai_summary": "Коректний огляд", "matched": [], "missing": []}
    assert len(observed_threads) == 1 and observed_threads[0] != current_thread
    response.raise_for_status.assert_called_once()


@pytest.mark.parametrize("error_type", ["Timeout", "HTTPError", "JSONDecodeError"])
def test_llm_transport_errors_are_sanitized(monkeypatch, error_type):
    import requests
    error = (requests.Timeout("private provider detail") if error_type == "Timeout"
             else requests.HTTPError("private provider detail") if error_type == "HTTPError"
             else ValueError("private provider detail"))
    monkeypatch.setattr(settings, "llm_api_key", "test-only-token")
    monkeypatch.setattr(requests, "post", MagicMock(side_effect=error))
    with pytest.raises(ai_service.ServiceError) as raised:
        ai_service._real_chat_completion([])
    assert "private provider detail" not in str(raised.value)
    assert "LLM" in str(raised.value)


@pytest.mark.parametrize("reason", ["length", "content_filter"])
def test_llm_incomplete_completion_rejected(reason):
    with pytest.raises(ai_service.ServiceError, match="незавершену"):
        ai_service.parse_completion({"choices": [{"finish_reason": reason,
            "message": {"content": '{"match_score":42,"ai_summary":"Огляд"}'}}]})


@pytest.mark.parametrize("summary", ["bad\x00text", "\ud800"])
def test_llm_summary_invalid_postgres_text_rejected(summary):
    with pytest.raises(ai_service.ServiceError, match="коректного огляду"):
        ai_service.parse_completion({"choices": [{"message": {"content": json.dumps({"match_score": 42, "ai_summary": summary})}}]})
