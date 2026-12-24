"""INTEGRATION: resume/vacancy pipelines, queue, stats and comparisons
against the real PostgreSQL via in-process TestClient (stubs for LLM/Apify).
"""
from __future__ import annotations

import pytest

from conftest import NONCE, SKILL_LINES, VACANCY_LINES, build_docx, build_pdf

pytestmark = pytest.mark.integration


def _upload_resume(api, user, name="r.pdf", lines=None):
    res = api(user).upload("/api/resumes/upload", name, build_pdf(lines or SKILL_LINES))
    assert res.status_code == 201, res.text
    return res.json()["candidate"]


def _upload_vacancy(api, user, name="v.pdf", lines=None):
    res = api(user).upload("/api/vacancies/upload", name, build_pdf(lines or VACANCY_LINES))
    assert res.status_code == 201, res.text
    return res.json()["vacancy"]


# ------------------------------------------------------------- resume upload --

def test_resume_pdf_upload_extracts_text_locally(api, make_user):
    from services.file_utils import sha256_hex

    user = make_user("rup")
    data = build_pdf(SKILL_LINES)  # PyMuPDF output is not byte-stable; upload these exact bytes
    res = api(user).upload("/api/resumes/upload", "r.pdf", data)
    assert res.status_code == 201, res.text
    cand = res.json()["candidate"]
    assert cand["status"] == "pending" and cand["source"] == "upload"
    assert all(cand[field] is None for field in (
        "external_id", "content_hash", "source_url", "city_name", "salary_expected", "salary_currency",
    ))
    assert cand["resume_file_hash"] == sha256_hex(data)
    assert cand["resume_text"] and "FastAPI" in cand["resume_text"]
    assert cand["full_name"] == "Oleksandr Testov"
    assert "python" in cand["skills"] and "docker" in cand["skills"]


def test_resume_docx_upload_extracts_text(api, make_user):
    from conftest import build_docx

    user = make_user("ruox")
    data = build_docx([
        "Ihor Testov",
        "Email: ihor.testov@example.com",
        "Skills: Python, Docker",
        "Досвід: 4 років",
    ])
    res = api(user).upload("/api/resumes/upload", "ihor.docx", data, mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    assert res.status_code == 201, res.text
    cand = res.json()["candidate"]
    assert cand["resume_text"] and "Python" in cand["resume_text"]
    assert cand["experience_years"] == 4
    assert "python" in cand["skills"]


def test_resume_duplicate_upload_409_without_new_row(api, make_user, db):
    user = make_user("rdup")
    data = build_pdf(SKILL_LINES)
    first = api(user).upload("/api/resumes/upload", "a.pdf", data)
    second = api(user).upload("/api/resumes/upload", "b.pdf", data)
    assert first.status_code == 201
    assert second.status_code == 409
    assert second.json() == {"detail": "Резюме вже було завантажено"}
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1", user["id"]) == 1


# ------------------------------------------------------------- vacancy upload --

def test_vacancy_upload_lists_without_auto_queue(api, make_user):
    user = make_user("vup")
    vac = _upload_vacancy(api, user)
    assert vac["title"].startswith("Senior Python")
    assert "python" in vac["required_skills"]
    body = api(user).get("/api/vacancies").json()
    assert [v["id"] for v in body["vacancies"]] == [vac["id"]]


def test_vacancy_upload_returns_empty_queue_field(api, make_user):
    user = make_user("vq")
    res = api(user).upload("/api/vacancies/upload", "v.pdf", build_pdf(VACANCY_LINES))
    body = res.json()
    assert res.status_code == 201
    assert body["queue"] == [] and body["failed_candidate_ids"] == []
    assert body["message"] == "Вакансію успішно завантажено"


def test_vacancy_duplicate_upload_409(api, make_user):
    user = make_user("vdup")
    data = build_pdf(VACANCY_LINES)
    assert api(user).upload("/api/vacancies/upload", "v1.pdf", data).status_code == 201
    res = api(user).upload("/api/vacancies/upload", "v2.pdf", data)
    assert res.status_code == 409
    assert res.json() == {"detail": "Вакансію вже було завантажено"}


# ------------------------------------------------------------ similar search --

def test_similar_search_creates_api_candidates(api, make_user, db):
    user = make_user("sim")
    source = _upload_resume(api, user)
    res = api(user).post(f"/api/resumes/{source['id']}/similar-search", params={"max_results": 5})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["source_candidate_id"] == source["id"]
    assert len(body["created"]) == 5 and not body["failed"]
    assert body["message"] == "Пошук завершено, знайдені резюме збережено"
    emails = {c["email"] for c in body["created"]}
    assert "v.havryliuk@cv.test" in emails  # strongest python/fastapi match found
    from services import scraper
    records = {record["resumeId"]: record for record in scraper._CV_POOL}
    for c in body["created"]:
        assert c["source"] == "api" and c["status"] == "pending"
        assert all(c[field] == value for field, value in scraper.normalize_resume_metadata(records[c["external_id"]]).items())
        stored = db.fetch("SELECT * FROM candidates WHERE id=$1 AND user_id=$2", c["id"], user["id"])[0]
        assert all(stored[field] == c[field] for field in (
            "external_id", "content_hash", "source_url", "city_name", "salary_expected", "salary_currency",
        ))
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND source='api'", user["id"]) == 5


def test_similar_search_max_results_bounds_created(api, make_user):
    user = make_user("sim2")
    source = _upload_resume(api, user)
    body = api(user).post(f"/api/resumes/{source['id']}/similar-search", params={"max_results": 2}).json()
    assert len(body["created"]) == 2


# ------------------------------------------------ candidate import identity --


@pytest.mark.parametrize("search_kind", ["similar", "vacancy"])
@pytest.mark.parametrize("force_index_conflict", [False, True])
def test_search_same_external_id_changed_pdf_reuses_candidate(
    api, make_user, db, monkeypatch, spies, search_kind, force_index_conflict,
):
    import database
    from services import file_utils, scraper
    from services.file_utils import sha256_hex

    user = make_user(f"external-{search_kind}-{force_index_conflict}")
    if search_kind == "similar":
        source = _upload_resume(api, user)
        url = f"/api/resumes/{source['id']}/similar-search"
    else:
        vacancy = _upload_vacancy(api, user)
        url = f"/api/vacancies/{vacancy['id']}/resume-search"
    item = {"resumeId": f"pytest-{NONCE}-actor", "title": "Python Developer",
            "skills": ["python"], "cityName": "Київ", "salaryExpected": 42000,
            "salaryCurrency": "грн.", "sourceUrl": "https://example.test/resume"}
    first_pdf = build_pdf(SKILL_LINES + ["First actor revision"])
    second_pdf = build_pdf(SKILL_LINES + ["Changed actor revision"])
    assert sha256_hex(first_pdf) != sha256_hex(second_pdf)
    payload = [first_pdf]

    async def search(skills, max_results=5, **kwargs):
        return [dict(item)]

    async def get_file(record):
        return payload[0]

    monkeypatch.setattr(scraper, "search_resumes", search)
    monkeypatch.setattr(scraper, "get_resume_file", get_file)
    first = api(user).post(url)
    assert first.status_code == 200, first.text
    first_body = first.json()
    assert not first_body["failed"]
    candidate = first_body["created"][0] if search_kind == "similar" else first_body["queue"][0]["candidate"]
    assert candidate["external_id"] == item["resumeId"]
    assert candidate["salary_expected"] == 42000 and candidate["salary_currency"] == "UAH"
    before = db.fetch("SELECT * FROM candidates WHERE id=$1 AND user_id=$2", candidate["id"], user["id"])[0]
    count_before = db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1", user["id"])
    di_before, llm_before = spies["di_resume"], spies["llm"]
    payload[0] = second_pdf
    item["cityName"] = "Must not overwrite existing card"

    saved_paths = []
    original_save = file_utils.save_upload

    def save_probe(*args):
        path = original_save(*args)
        saved_paths.append(path)
        return path

    if force_index_conflict:
        # Simulate another worker winning after the prechecks, using the real index.
        async def missed_identity(*args, **kwargs):
            return False

        original_lookup = database.get_candidate_by_external_id
        lookups = 0

        async def missed_first_lookup(*args):
            nonlocal lookups
            lookups += 1
            return None if lookups == 1 else await original_lookup(*args)

        monkeypatch.setattr(database, "external_id_exists", missed_identity)
        monkeypatch.setattr(database, "get_candidate_by_external_id", missed_first_lookup)
        monkeypatch.setattr(file_utils, "save_upload", save_probe)

    second = api(user).post(url)
    assert second.status_code == 200, second.text
    body = second.json()
    assert not body["failed"]
    if search_kind == "similar":
        assert not body["created"] and len(body["skipped"]) == 1
        assert body["skipped"][0] == {"external_id": item["resumeId"], "detail": "Резюме вже було завантажено"}
    else:
        assert [entry["candidate"]["id"] for entry in body["queue"]] == [candidate["id"]]
        assert body["failed_candidate_ids"] == []
        assert spies["llm"] == llm_before
    assert spies["di_resume"] == di_before + int(force_index_conflict)
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1", user["id"]) == count_before
    assert db.fetch("SELECT * FROM candidates WHERE id=$1 AND user_id=$2", candidate["id"], user["id"])[0] == before
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND resume_file_hash=$2",
                       user["id"], sha256_hex(second_pdf)) == 0
    if force_index_conflict:
        from pathlib import Path
        assert len(saved_paths) == 1 and not Path(saved_paths[0]).exists()


def test_multiple_manual_uploads_with_null_external_id_coexist(api, make_user, db):
    user = make_user("manual-null-ids")
    pdf = api(user).upload("/api/resumes/upload", "one.pdf", build_pdf(SKILL_LINES))
    docx = api(user).upload("/api/resumes/upload", "two.docx", build_docx(SKILL_LINES),
                            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    assert pdf.status_code == docx.status_code == 201
    assert pdf.json()["candidate"]["id"] != docx.json()["candidate"]["id"]
    for response in (pdf, docx):
        assert all(response.json()["candidate"][field] is None for field in (
            "external_id", "content_hash", "source_url", "city_name", "salary_expected", "salary_currency",
        ))
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND external_id IS NULL", user["id"]) == 2


def test_same_external_id_is_independent_between_users(api, make_user, db, monkeypatch):
    from services import scraper

    item = {"resumeId": f"pytest-{NONCE}-shared", "title": "Developer", "skills": ["python"]}
    payload = build_pdf(SKILL_LINES + ["Shared actor file"])

    async def search(skills, max_results=5, **kwargs):
        return [dict(item)]

    async def get_file(record):
        return payload

    monkeypatch.setattr(scraper, "search_resumes", search)
    monkeypatch.setattr(scraper, "get_resume_file", get_file)
    candidates = []
    for tag in ("external-user-a", "external-user-b"):
        user = make_user(tag)
        source = _upload_resume(api, user)
        response = api(user).post(f"/api/resumes/{source['id']}/similar-search")
        assert response.status_code == 200, response.text
        body = response.json()
        assert not body["failed"] and not body["skipped"]
        assert len(body["created"]) == 1 and body["created"][0]["external_id"] == item["resumeId"]
        candidates.append(body["created"][0]["id"])
        assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND source='api' AND external_id=$2",
                           user["id"], item["resumeId"]) == 1
    assert len(set(candidates)) == 2


# ------------------------------------------------------------------ compare --

def _make_pair(api, user):
    source = _upload_resume(api, user)
    found = api(user).post(f"/api/resumes/{source['id']}/similar-search", params={"max_results": 3}).json()["created"]
    return source, found[0]


def test_compare_resumes_scores_and_summary(api, make_user):
    user = make_user("cmp")
    source, target = _make_pair(api, user)
    res = api(user).post(f"/api/resumes/{source['id']}/compare/{target['id']}")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["reused"] is False
    sc = body["screening"]
    assert sc["original_candidate_id"] == source["id"] and sc["candidate_id"] == target["id"]
    assert sc["vacancy_id"] is None
    assert isinstance(sc["match_score"], int) and 0 <= sc["match_score"] <= 100
    assert sc["ai_summary"].strip()
    assert isinstance(sc["matched"], list) and isinstance(sc["missing"], list)
    assert sc["required_total"] == len(set(s.lower() for s in source["skills"]))
    assert sc["match_percent"] == round(100 * len(sc["matched"]) / sc["required_total"])
    assert set(sc["matched"]) | set(sc["missing"]) == {s.lower() for s in source["skills"]}


def test_compare_resumes_second_call_reuses_saved(api, make_user, db):
    user = make_user("cmp2")
    source, target = _make_pair(api, user)
    first = api(user).post(f"/api/resumes/{source['id']}/compare/{target['id']}").json()
    second = api(user).post(f"/api/resumes/{source['id']}/compare/{target['id']}")
    body = second.json()
    assert second.status_code == 200 and body["reused"] is True
    assert body["screening"]["id"] == first["screening"]["id"]
    assert body["screening"]["matched"] == first["screening"]["matched"]
    assert body["screening"]["match_percent"] == first["screening"]["match_percent"]
    assert db.fetchval("SELECT count(*) FROM screenings WHERE original_candidate_id=$1", source["id"]) == 1


def test_compare_same_id_rejected(api, make_user):
    user = make_user("cmpself")
    source = _upload_resume(api, user)
    res = api(user).post(f"/api/resumes/{source['id']}/compare/{source['id']}")
    assert res.status_code == 400
    assert res.json() == {"detail": "Для порівняння потрібні два різні резюме"}


def test_compare_vacancy_and_reuse(api, make_user, db):
    user = make_user("cmpv")
    source = _upload_resume(api, user)
    vac = _upload_vacancy(api, user)
    res = api(user).post(f"/api/resumes/{source['id']}/compare-vacancy/{vac['id']}")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["reused"] is False
    sc = body["screening"]
    assert sc["candidate_id"] == source["id"] and sc["vacancy_id"] == vac["id"]
    assert sc["original_candidate_id"] is None
    assert 0 <= sc["match_score"] <= 100 and sc["ai_summary"].strip()
    assert isinstance(sc["matched"], list) and isinstance(sc["missing"], list)
    assert sc["required_total"] == len(set(vac["required_skills"])) >= 1
    assert sc["match_percent"] == round(100 * len(sc["matched"]) / sc["required_total"])
    again = api(user).post(f"/api/resumes/{source['id']}/compare-vacancy/{vac['id']}").json()
    assert again["reused"] is True and again["screening"]["id"] == sc["id"]
    assert again["screening"]["matched"] == sc["matched"] and again["screening"]["missing"] == sc["missing"]
    assert db.fetchval("SELECT count(*) FROM screenings WHERE vacancy_id=$1", vac["id"]) == 1


# ------------------------------------------------------- vacancy resume-search --

def test_vacancy_resume_search_builds_pending_queue_in_actor_order(api, make_user, spies):
    user = make_user("vrs")
    vac = _upload_vacancy(api, user)
    res = api(user).post(f"/api/vacancies/{vac['id']}/resume-search", params={"max_results": 5})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["queue"] and len(body["queue"]) == 5
    assert not body["failed"] and not body["failed_candidate_ids"]
    # Queue contract: NEW candidates first in listing order (no score sort), so the ids written
    # by this run appear in increasing order and none of them is marked already_saved.
    ids = [e["candidate"]["id"] for e in body["queue"]]
    assert ids == sorted(ids) and len(set(ids)) == len(ids)
    assert [e["already_saved"] for e in body["queue"]] == [False] * 5
    assert body["found"] == 5 and body["known"] == 0
    for e in body["queue"]:
        assert 0 <= e["match_score"] <= 100 and e["ai_summary"].strip()
        assert e["candidate"]["source"] == "api" and e["candidate"]["status"] == "pending"
    assert body["message"] == "Пошук завершено, чергу кандидатів сформовано"
    assert spies["llm"] == 5  # one LLM comparison per queued candidate


def test_vacancy_resume_search_skips_decided_candidates(api, make_user):
    user = make_user("vrs2")
    vac = _upload_vacancy(api, user)
    queue = api(user).post(f"/api/vacancies/{vac['id']}/resume-search").json()["queue"]
    api(user).patch(f"/api/candidates/{queue[0]['candidate']['id']}/status", json={"status": "accepted"})
    again = api(user).post(f"/api/vacancies/{vac['id']}/resume-search").json()
    ids = [e["candidate"]["id"] for e in again["queue"]]
    assert queue[0]["candidate"]["id"] not in ids
    assert len(ids) == len(queue) - 1


# ------------------------------------------------------------------ actions ---

def test_status_and_favorite_flows_with_rejected_at(api, make_user):
    user = make_user("acts")
    cand = _upload_resume(api, user)
    acc = api(user).patch(f"/api/candidates/{cand['id']}/status", json={"status": "accepted"}).json()
    assert acc["status"] == "accepted" and acc["rejected_at"] is None
    rej = api(user).patch(f"/api/candidates/{cand['id']}/status", json={"status": "rejected"}).json()
    assert rej["status"] == "rejected" and rej["rejected_at"]
    again = api(user).patch(f"/api/candidates/{cand['id']}/status", json={"status": "rejected"}).json()
    assert again["rejected_at"] == rej["rejected_at"]  # first rejection time preserved
    fav = api(user).patch(f"/api/candidates/{cand['id']}/favorite", json={"is_favorite": True}).json()
    assert fav["is_favorite"] is True
    unfav = api(user).patch(f"/api/candidates/{cand['id']}/favorite", json={"is_favorite": False}).json()
    assert unfav["is_favorite"] is False


def test_candidate_lists_filter_by_status(api, make_user):
    user = make_user("lists")
    c1 = _upload_resume(api, user, name="c1.pdf", lines=SKILL_LINES)
    c2 = _upload_resume(api, user, name="c2.pdf",
                        lines=["Maria Other", "Email: maria.other@example.com",
                               "Skills: React, TypeScript", "Experience: 2 years", f"pytest-{user['email']}"])
    api(user).patch(f"/api/candidates/{c1['id']}/status", json={"status": "accepted"})
    api(user).patch(f"/api/candidates/{c2['id']}/status", json={"status": "rejected"})
    pending = {c["id"] for c in api(user).get("/api/candidates", params={"status": "pending"}).json()["candidates"]}
    accepted = {c["id"] for c in api(user).get("/api/candidates", params={"status": "accepted"}).json()["candidates"]}
    rejected = {c["id"] for c in api(user).get("/api/candidates", params={"status": "rejected"}).json()["candidates"]}
    assert accepted == {c1["id"]} and rejected == {c2["id"]} and pending == set()


def test_stats_accuracy_per_user(api, make_user):
    user = make_user("stats")
    assert api(user).get("/api/stats").json() == {"found": 0, "accepted": 0, "rejected": 0, "favorites": 0}
    source = _upload_resume(api, user)
    created = api(user).post(f"/api/resumes/{source['id']}/similar-search", params={"max_results": 5}).json()["created"]
    api(user).patch(f"/api/candidates/{created[0]['id']}/status", json={"status": "accepted"})
    api(user).patch(f"/api/candidates/{created[1]['id']}/status", json={"status": "rejected"})
    api(user).patch(f"/api/candidates/{created[2]['id']}/favorite", json={"is_favorite": True})
    stats = api(user).get("/api/stats").json()
    assert stats == {"found": 5, "accepted": 1, "rejected": 1, "favorites": 1}
