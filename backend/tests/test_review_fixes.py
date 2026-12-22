"""File-less content dedup with real PostgreSQL and mocked external transports."""
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock

import pytest

from conftest import SKILL_LINES, build_pdf
from test_real_calls import actor_item
from test_real_pipeline import upload

pytestmark = pytest.mark.integration


def real_transports(monkeypatch, items):
    from config import settings
    from services import ai_service, scraper

    monkeypatch.setattr(settings, "use_stubs", False)
    monkeypatch.setattr(settings, "apify_cv_actor", "test-only-actor")
    monkeypatch.setattr(settings, "apify_token", "test-only-token")
    monkeypatch.setattr(settings, "llm_api_key", "test-only-token")
    actor = MagicMock(side_effect=items)
    llm = MagicMock(return_value={"choices": [{"finish_reason": "stop", "message": {
        "content": '{"match_score":73,"ai_summary":"Огляд тестового резюме"}'}}]})
    monkeypatch.setattr(scraper, "_real_run_actor", actor)
    monkeypatch.setattr(ai_service, "_real_chat_completion", llm)
    return actor, llm


def search(api, user, reference, kind):
    path = (f"/api/resumes/{reference['id']}/similar-search" if kind == "similar"
            else f"/api/vacancies/{reference['id']}/resume-search")
    response = api(user).post(path)
    assert response.status_code == 200, response.text
    body = response.json()
    assert not body["failed"]
    return body


def compare_similar(api, user, reference, result, kind):
    if kind == "similar":
        response = api(user).post(f"/api/resumes/{reference['id']}/compare/{result['id']}")
        assert response.status_code == 200, response.text


@pytest.mark.parametrize("kind", ["similar", "vacancy"])
@pytest.mark.parametrize("hash_source", ["actor", "fallback"])
def test_fileless_new_external_id_same_content_is_skipped(api, make_user, db, monkeypatch, kind, hash_source):
    from services import scraper

    user = make_user(f"dedup-{kind}-{hash_source}")
    reference = upload(api, user, vacancy=kind == "vacancy")
    first_item = actor_item()
    if hash_source == "fallback":
        first_item.pop("contentHash")
    second_item = deepcopy(first_item)
    second_item["resumeId"] += 1
    actor, llm = real_transports(monkeypatch, [[first_item], [second_item]])
    download = AsyncMock(side_effect=AssertionError("File-less dedup must not download"))
    monkeypatch.setattr(scraper, "get_resume_file", download)

    first = search(api, user, reference, kind)
    result = first["created"][0] if kind == "similar" else first["queue"][0]["candidate"]
    compare_similar(api, user, reference, result, kind)
    assert llm.call_count == 1
    before = db.fetch("SELECT * FROM candidates WHERE id=$1", result["id"])[0]

    second = search(api, user, reference, kind)
    if kind == "similar":
        assert not second["created"] and len(second["skipped"]) == 1
        assert second["skipped"][0]["external_id"] == str(second_item["resumeId"])
    else:
        assert not second["queue"] and not second["failed_candidate_ids"]
    assert llm.call_count == 1 and actor.call_count == 2
    download.assert_not_called()
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND source='api'", user["id"]) == 1
    assert db.fetch("SELECT * FROM candidates WHERE id=$1", result["id"])[0] == before
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND external_id=$2",
                       user["id"], str(second_item["resumeId"])) == 0


@pytest.mark.parametrize("kind", ["similar", "vacancy"])
def test_fileless_content_hash_dedup_is_user_scoped(api, make_user, db, monkeypatch, kind):
    first_user = make_user(f"dedup-foreign-{kind}")
    owner = make_user(f"dedup-owner-{kind}")
    first_reference = upload(api, first_user, vacancy=kind == "vacancy")
    own_reference = upload(api, owner, vacancy=kind == "vacancy")
    first_item = actor_item()
    own_item = deepcopy(first_item)
    own_item["resumeId"] += 1
    _, llm = real_transports(monkeypatch, [[first_item], [own_item]])

    first = search(api, first_user, first_reference, kind)
    foreign = first["created"][0] if kind == "similar" else first["queue"][0]["candidate"]
    compare_similar(api, first_user, first_reference, foreign, kind)
    second = search(api, owner, own_reference, kind)
    own = second["created"][0] if kind == "similar" else second["queue"][0]["candidate"]
    compare_similar(api, owner, own_reference, own, kind)
    assert foreign["id"] != own["id"] and foreign["content_hash"] == own["content_hash"]
    assert llm.call_count == 2
    if kind == "similar":
        assert not second["skipped"]
    for user in (first_user, owner):
        assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND source='api'", user["id"]) == 1


def test_file_based_import_ignores_content_hash_dedup(api, make_user, db, monkeypatch):
    import database
    from services import scraper

    user = make_user("dedup-file-based")
    reference = upload(api, user)
    first_item = actor_item()
    first_item["hasFile"] = True
    second_item = deepcopy(first_item)
    second_item["resumeId"] += 1
    real_transports(monkeypatch, [[first_item], [second_item]])
    monkeypatch.setattr(scraper, "can_save_without_file", MagicMock(return_value=False))
    lookup = AsyncMock(side_effect=AssertionError("File-based import must not query content dedup"))
    monkeypatch.setattr(database, "content_hash_exists", lookup)
    download = AsyncMock(side_effect=[build_pdf(SKILL_LINES + ["file one"]),
                                     build_pdf(SKILL_LINES + ["file two"])])
    monkeypatch.setattr(scraper, "get_resume_file", download)

    first = search(api, user, reference, "similar")
    second = search(api, user, reference, "similar")
    assert len(first["created"]) == len(second["created"]) == 1
    assert not first["skipped"] and not second["skipped"]
    left, right = first["created"][0], second["created"][0]
    assert left["content_hash"] == right["content_hash"]
    assert left["resume_file_hash"] != right["resume_file_hash"]
    assert left["resume_file_url"] and right["resume_file_url"]
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND source='api'", user["id"]) == 2
    assert download.await_count == 2
    lookup.assert_not_called()
