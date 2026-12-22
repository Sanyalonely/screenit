"""REGRESSION + EDGE/ERROR.

Regression: idempotency of uploads/searches/comparisons — repeated calls must
not grow the DB and must not re-invoke DI/LLM (cache-first), verified with
call-counter spies around the real service functions.

Edge/error: malformed inputs, size limits, missing rows, stub-failure flags.
"""
from __future__ import annotations

import pytest

from conftest import SKILL_LINES, VACANCY_LINES, build_docx, build_pdf, build_zip_docx_malicious

pytestmark = pytest.mark.regression


def _upload_resume(api, user, lines=None, name="r.pdf", data=None):
    res = api(user).upload("/api/resumes/upload", name, data or build_pdf(lines or SKILL_LINES))
    assert res.status_code == 201, res.text
    return res.json()["candidate"]


# ------------------------------------------------------------- regression ----

def test_reupload_same_file_409_before_any_extraction(api, make_user, spies, db):
    user = make_user("re-up")
    data = build_pdf(SKILL_LINES)
    _upload_resume(api, user, data=data)
    di_before = spies["di_resume"]
    res = api(user).upload("/api/resumes/upload", "again.pdf", data)
    assert res.status_code == 409
    assert spies["di_resume"] == di_before  # dedup happens before document extraction
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1", user["id"]) == 1


def test_similar_search_repeat_is_idempotent_no_di_no_growth(api, make_user, spies, db):
    user = make_user("re-sim")
    source = _upload_resume(api, user)
    first = api(user).post(f"/api/resumes/{source['id']}/similar-search").json()
    assert len(first["created"]) == 5
    di_before, apify_before = spies["di_resume"], spies["apify"]
    total_before = db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1", user["id"])

    second = api(user).post(f"/api/resumes/{source['id']}/similar-search")
    body = second.json()
    assert second.status_code == 200
    assert body["created"] == [] and len(body["skipped"]) == 5
    assert all(s["detail"] == "Резюме вже було завантажено" for s in body["skipped"])
    assert body["message"] == "Усі знайдені резюме вже збережені"
    assert spies["di_resume"] == di_before          # existing hashes → no re-extraction
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1", user["id"]) == total_before
    assert spies["apify"] > apify_before            # search itself runs again (allowed)


def test_compare_repeat_uses_cache_no_llm_no_rows(api, make_user, spies, db):
    user = make_user("re-cmp")
    source = _upload_resume(api, user)
    target = api(user).post(f"/api/resumes/{source['id']}/similar-search", params={"max_results": 2}).json()["created"][0]
    first = api(user).post(f"/api/resumes/{source['id']}/compare/{target['id']}").json()
    assert first["reused"] is False
    llm_before = spies["llm"]
    second = api(user).post(f"/api/resumes/{source['id']}/compare/{target['id']}").json()
    assert second["reused"] is True and second["screening"]["id"] == first["screening"]["id"]
    assert spies["llm"] == llm_before               # cached pair → zero LLM calls
    assert db.fetchval("SELECT count(*) FROM screenings WHERE original_candidate_id=$1", source["id"]) == 1


def test_vacancy_resume_search_repeat_cached_and_stable(api, make_user, spies, db):
    user = make_user("re-vrs")
    vac = _upload_resume_vac(api, user)
    first = api(user).post(f"/api/vacancies/{vac['id']}/resume-search").json()
    di_before, llm_before = spies["di_resume"], spies["llm"]
    cand_total = db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1", user["id"])
    scr_total = db.fetchval(
        "SELECT count(*) FROM screenings s JOIN vacancies v ON v.id=s.vacancy_id WHERE v.user_id=$1", user["id"])

    second = api(user).post(f"/api/vacancies/{vac['id']}/resume-search").json()
    assert [e["candidate"]["id"] for e in second["queue"]] == [e["candidate"]["id"] for e in first["queue"]]
    assert [e["match_score"] for e in second["queue"]] == [e["match_score"] for e in first["queue"]]
    assert spies["di_resume"] == di_before          # candidates already persisted by hash
    assert spies["llm"] == llm_before               # all pairs cached
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1", user["id"]) == cand_total
    assert db.fetchval(
        "SELECT count(*) FROM screenings s JOIN vacancies v ON v.id=s.vacancy_id WHERE v.user_id=$1", user["id"]
    ) == scr_total


def _upload_resume_vac(api, user):
    res = api(user).upload("/api/vacancies/upload", "v.pdf", build_pdf(VACANCY_LINES))
    assert res.status_code == 201, res.text
    return res.json()["vacancy"]


def test_reverse_compare_is_a_separate_directed_pair(api, make_user, db):
    user = make_user("dir-cmp")
    source = _upload_resume(api, user)
    target = api(user).post(f"/api/resumes/{source['id']}/similar-search", params={"max_results": 1}).json()["created"][0]
    forward = api(user).post(f"/api/resumes/{source['id']}/compare/{target['id']}").json()["screening"]
    backward = api(user).post(f"/api/resumes/{target['id']}/compare/{source['id']}")
    assert backward.status_code == 200
    back = backward.json()["screening"]
    assert back["id"] != forward["id"]
    assert back["original_candidate_id"] == target["id"] and back["candidate_id"] == source["id"]


# ------------------------------------------------------------------- edge ----

@pytest.mark.parametrize(
    "filename, data, status, detail_part",
    [
        ("notes.txt", b"plain text resume", 400, "Неприпустимий тип файлу"),
        ("evil.pdf", b"%PDF-1.4\ncompletely corrupted body", 400, "не вдалося прочитати документ"),
        ("empty.pdf", b"%PDF-1.4\n" + b" " * 50, 400, "не вдалося прочитати документ"),
        ("zero.pdf", b"", 400, "Файл резюме порожній"),
    ],
)
def test_resume_upload_edge_cases(api, make_user, filename, data, status, detail_part):
    user = make_user(f"edge-{status}")
    res = api(user).upload("/api/resumes/upload", filename, data)
    assert res.status_code == status, res.text
    assert detail_part.lower() in res.json()["detail"].lower()


def test_resume_upload_over_10mib_rejected(api, make_user):
    user = make_user("big")
    res = api(user).upload("/api/resumes/upload", "big.pdf", b"%PDF-" + b"x" * (10 * 1024 * 1024 + 8))
    assert res.status_code == 413
    assert "10 МіБ" in res.json()["detail"]


def test_resume_pdf_extension_without_magic_rejected(api, make_user):
    user = make_user("nomagic")
    res = api(user).upload("/api/resumes/upload", "lie.pdf", b"MZnot-a-pdf")
    assert res.status_code == 400
    assert res.json() == {"detail": "Файл резюме не є PDF"}


def test_resume_docx_without_document_xml_rejected(api, make_user):
    user = make_user("baddocx")
    res = api(user).upload("/api/resumes/upload", "bad.docx", build_zip_docx_malicious(extra_name="word/other.xml"))
    assert res.status_code == 400
    assert "DOCX" in res.json()["detail"]


def test_resume_pdf_without_text_layer_400(api, make_user):
    user = make_user("notext")
    res = api(user).upload("/api/resumes/upload", "blank.pdf", build_pdf([]))
    assert res.status_code == 400
    assert "текст" in res.json()["detail"]


@pytest.mark.parametrize("path", [
    "/api/resumes/999999999/similar-search",
    "/api/resumes/999999999/compare/999999998",
    "/api/vacancies/999999999/resume-search",
])
def test_missing_rows_return_404(api, make_user, path):
    user = make_user("nf")
    res = api(user).post(path)
    assert res.status_code == 404


def test_status_patch_missing_candidate_404(api, make_user):
    user = make_user("nf2")
    res = api(user).patch("/api/candidates/999999999/status", json={"status": "accepted"})
    assert res.status_code == 404
    assert res.json() == {"detail": "Кандидата не знайдено"}


def test_source_candidate_without_skills_400(api, make_user):
    user = make_user("nosk")
    lines = ["Petro Bezskilliv", "Email: petrobez@example.com",
             "Pratsiuvav dvanaatsat lit u barisiti chornym po bilomu"]
    cand = _upload_resume(api, user, lines=lines)
    assert cand["skills"] == []
    res = api(user).post(f"/api/resumes/{cand['id']}/similar-search")
    assert res.status_code == 400
    assert res.json() == {"detail": "У вихідному резюме немає навичок для пошуку"}


def test_vacancy_search_without_skills_400(api, make_user):
    user = make_user("vacnosk")
    res = api(user).upload("/api/vacancies/upload", "v.pdf", build_pdf(
        ["Prozora vacancy", "Potribna odna osoby"],
    ))
    assert res.status_code == 201
    vac = res.json()["vacancy"]
    search = api(user).post(f"/api/vacancies/{vac['id']}/resume-search")
    assert search.status_code == 400
    assert search.json() == {"detail": "У вакансії немає навичок для пошуку"}


# ------------------------------------------------- stub failure simulation ---

def test_apify_failure_flag_gives_502(api, make_user, monkeypatch):
    monkeypatch.setenv("STUB_FAIL_APIFY", "1")
    user = make_user("fail-apify")
    cand = _upload_resume(api, user)
    res = api(user).post(f"/api/resumes/{cand['id']}/similar-search")
    assert res.status_code == 502
    assert res.json() == {"detail": "Не вдалося виконати пошук резюме через Apify"}


def test_llm_failure_flag_fails_each_queue_item(api, make_user, monkeypatch):
    monkeypatch.setenv("STUB_FAIL_LLM", "1")
    user = make_user("fail-llm")
    cand = _upload_resume(api, user)
    vac = _upload_resume_vac(api, user)
    res = api(user).post(f"/api/vacancies/{vac['id']}/resume-search")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["queue"] == []
    assert body["failed"] and len(body["failed"]) == 5
    assert all(f["detail"] == "Не вдалося порівняти резюме з вакансією через LLM" for f in body["failed"])
    assert len(body["failed_candidate_ids"]) == 5
    assert body["message"] == "Не вдалося обробити знайдені резюме"


def test_llm_failure_still_persists_found_candidates(api, make_user, monkeypatch, db):
    """Partial-failure policy: candidates are saved; only comparisons failed."""
    monkeypatch.setenv("STUB_FAIL_LLM", "1")
    user = make_user("fail-llm2")
    vac = _upload_resume_vac(api, user)
    api(user).post(f"/api/vacancies/{vac['id']}/resume-search")
    assert db.fetchval("SELECT count(*) FROM candidates WHERE user_id=$1 AND source='api'", user["id"]) == 5


def test_use_stubs_false_blocks_llm_routes_502(api, make_user, monkeypatch):
    import config

    monkeypatch.setattr(config.settings, "use_stubs", False)
    user = make_user("nostub")
    cand = _upload_resume(api, user)
    assert api(user).post(f"/api/resumes/{cand['id']}/similar-search").status_code == 502
    res = api(user).post(f"/api/resumes/{cand['id']}/compare/{cand['id']}")
    assert res.status_code == 502  # guard runs before the same-id check
    resv = api(user).post(f"/api/vacancies/{cand['id']}/resume-search")
    assert resv.status_code == 502  # stub guard runs before the DB lookup
