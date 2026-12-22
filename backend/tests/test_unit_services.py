"""UNIT: pure functions of services + auth helpers. No network, no DB.

Covers: real local document extraction (PyMuPDF / python-docx), skill
vocabulary matching, hashing/validation/storage helpers, LLM scoring/parsing,
Apify stub limiting and failure simulation, password hashing round-trip.
"""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from unittest.mock import AsyncMock, MagicMock

import pytest

from conftest import SKILL_LINES, build_docx, build_pdf, build_zip_docx_malicious, run_async

pytestmark = pytest.mark.unit


# ------------------------------------------------------------ extract_text --

def test_extract_text_pdf_reads_text_layer():
    from services import document_extraction

    text = document_extraction.extract_text(build_pdf(SKILL_LINES), "resume.pdf")
    assert "Python" in text and "FastAPI" in text
    assert "Oleksandr Testov" in text
    assert len(text.encode("utf-8")) < document_extraction.MAX_PDF_TEXT_BYTES


def test_extract_text_rejects_compressed_pdf_over_text_limit():
    import pymupdf
    from services import document_extraction

    with pymupdf.open(stream=build_pdf([]), filetype="pdf") as source:
        page = source[0]
        page.insert_text((40, 60), ("A" * 200 + "\n") * 100, fontname="helv", fontsize=4)
        page_bytes = len(page.get_text("text", sort=True).encode("utf-8"))
        assert page_bytes > 0
        pages = document_extraction.MAX_PDF_TEXT_BYTES // (page_bytes + 1) + 1
        assert pages * page_bytes + pages - 1 > document_extraction.MAX_PDF_TEXT_BYTES
        with pymupdf.open() as document:
            for _ in range(pages):
                document.insert_pdf(source)
            content = document.tobytes(deflate=True)
    assert len(content) < 10 * 1024 * 1024
    with pytest.raises(document_extraction.ServiceError, match="Видобутий текст PDF перевищує допустимий ліміт"):
        document_extraction.extract_text(content, "compressed.pdf")


@pytest.mark.parametrize(
    "chunks, limit, rejected",
    [(["é"], 2, False), (["é"], 1, True), (["a", "b"], 3, False), (["a", "b"], 2, True)],
)
def test_extract_text_pdf_limit_counts_utf8_and_page_separators(monkeypatch, chunks, limit, rejected):
    from services import document_extraction

    pages = [MagicMock() for _ in chunks]
    for page, chunk in zip(pages, chunks):
        page.get_text.return_value = chunk
    document = MagicMock(needs_pass=False)
    document.__iter__.return_value = iter(pages)
    document.__enter__.return_value = document
    monkeypatch.setattr(document_extraction.pymupdf, "open", lambda **kwargs: document)
    monkeypatch.setattr(document_extraction, "MAX_PDF_TEXT_BYTES", limit)
    if rejected:
        with pytest.raises(document_extraction.ServiceError, match="Видобутий текст PDF перевищує"):
            document_extraction.extract_text(b"%PDF-1.4", "boundary.pdf")
    else:
        assert document_extraction.extract_text(b"%PDF-1.4", "boundary.pdf") == "\n".join(chunks)


def test_extract_text_pdf_limit_stops_before_reading_remaining_pages(monkeypatch):
    from services import document_extraction

    pages = [MagicMock() for _ in range(3)]
    pages[0].get_text.return_value = "abc"
    pages[1].get_text.return_value = "def"
    document = MagicMock(needs_pass=False)
    document.__iter__.return_value = iter(pages)
    document.__enter__.return_value = document
    monkeypatch.setattr(document_extraction.pymupdf, "open", lambda **kwargs: document)
    monkeypatch.setattr(document_extraction, "MAX_PDF_TEXT_BYTES", 5)
    with pytest.raises(document_extraction.ServiceError, match="Видобутий текст PDF перевищує"):
        document_extraction.extract_text(b"%PDF-1.4", "too-many-pages.pdf")
    pages[0].get_text.assert_called_once_with("text", sort=True)
    pages[1].get_text.assert_called_once_with("text", sort=True)
    pages[2].get_text.assert_not_called()
    document.__exit__.assert_called_once()


def test_extract_text_docx_reads_paragraphs_and_table():
    from services import document_extraction

    data = build_docx(
        ["Olena Pytestova", "Skills: Python, Docker", "Досвід: 5 років"],
        table=[["Компанія", "Роль"], ["SoftLead", "Backend"]],
    )
    text = document_extraction.extract_text(data, "resume.docx")
    assert "Olena Pytestova" in text and "Python" in text
    assert "SoftLead" in text  # table cells are included
    assert "Досвід" in text    # Unicode preserved


@pytest.mark.parametrize(
    "content, filename, expect",
    [
        (b"%PDF-1.4\nnot really a pdf at all", "broken.pdf", "пошкоджено"),
        (b"just text", "notes.txt", "Непідтримуваний формат"),
        (b"PK\x03\x04garbagezipbytes", "fake.docx", ""),   # zip header but broken
    ],
)
def test_extract_text_rejects_bad_documents(content, filename, expect):
    from services import document_extraction

    with pytest.raises(document_extraction.ServiceError) as err:
        document_extraction.extract_text(content, filename)
    if expect:
        assert expect in str(err.value)


def test_extract_text_rejects_pdf_without_text_layer():
    from services import document_extraction

    with pytest.raises(document_extraction.ServiceError, match="немає тексту, придатного для читання"):
        document_extraction.extract_text(build_pdf([]), "scan.pdf")


def test_extract_text_rejects_docx_without_body_text():
    from services import document_extraction

    with pytest.raises(document_extraction.ServiceError, match="немає тексту, придатного для читання"):
        document_extraction.extract_text(build_docx(["", "  "]), "empty.docx")


# -------------------------------------------------- async analyze wrappers --

@pytest.mark.asyncio
async def test_analyze_resume_maps_fields_from_file():
    from services import document_extraction

    result = await document_extraction.analyze_resume(build_pdf(SKILL_LINES), "resume.pdf")
    assert result["full_name"] == "Oleksandr Testov"
    assert result["email"] == "oleksandr.testov@example.com"
    assert result["phone"] == "+380 67 123 45 67"
    assert result["experience_years"] == 7
    assert {"python", "fastapi", "postgresql", "docker"} <= set(result["skills"])
    assert result["text"].strip()


@pytest.mark.asyncio
async def test_analyze_vacancy_maps_title_and_skills():
    from services import document_extraction
    from conftest import VACANCY_LINES

    result = await document_extraction.analyze_vacancy(build_pdf(VACANCY_LINES), "vac.pdf")
    assert result["title"].startswith("Senior Python")
    assert "FastAPI" in result["description"]
    assert "python" in result["required_skills"] and "docker" in result["required_skills"]


# ---------------------------------------------------------- extract_skills --

@pytest.mark.parametrize(
    "text, expected",
    [
        ("I know Python and python. Also FASTAPI.", ["fastapi", "python"]),
        ("No skills here at all, just prose.", []),
        ("pythonic behaviour of pythonista", []),          # substring must NOT match
        ("Docker, CI/CD and PostgreSQL on AWS", ["aws", "ci/cd", "docker", "postgresql"]),
        ("", []),
    ],
)
def test_extract_skills_word_boundaries_and_dedup(text, expected):
    from services.document_extraction import extract_skills

    assert extract_skills(text) == expected


def test_extract_skills_cplus_hash_boundaries():
    from services.document_extraction import extract_skills

    assert "c++" in extract_skills("we use C++ daily")
    assert "c++" not in extract_skills("no plus here")


# ------------------------------------------------------- map_* fallbacks -----

def test_map_resume_result_regex_fallback_without_fields():
    from services.document_extraction import map_resume_result

    text = "Anna Test\nEmail: anna@test.io\nPhone: +380 50 111 22 33\nSkills: React, Node.js\nExperience: 3 years"
    mapped = map_resume_result({"content": text, "documents": []})
    assert mapped["full_name"] == "Anna Test"
    assert mapped["email"] == "anna@test.io"
    assert mapped["phone"] == "+380 50 111 22 33"
    assert mapped["experience_years"] == 3
    assert "react" in mapped["skills"] and "node.js" in mapped["skills"]


def test_map_resume_result_prefers_azure_fields():
    from services.document_extraction import map_resume_result

    payload = {
        "content": "irrelevant body text",
        "documents": [{
            "docType": "resume.document",
            "fields": {
                "FirstName": {"content": "Taras"},
                "LastName": {"content": "Melnyk"},
                "EmailAddress": {"valueString": "t.m@cv.io"},
                "Skill": {"valueArray": [{"valueString": "Kubernetes"}, {"valueString": "Linux"}]},
                "WorkExperience": {"valueArray": [
                    {"valueGroup": {"fields": {"TotalYears": {"valueInteger": 9}}}}]},
            },
        }],
    }
    mapped = map_resume_result(payload)
    assert mapped["full_name"] == "Taras Melnyk"
    assert mapped["email"] == "t.m@cv.io"
    assert mapped["skills"] == ["kubernetes", "linux"]
    assert mapped["experience_years"] == 9


def test_map_vacancy_result_title_from_paragraph_role():
    from services.document_extraction import map_vacancy_result

    mapped = map_vacancy_result({
        "content": "body line one\nPython needed",
        "paragraphs": [{"role": "title", "content": " QA Lead "}, {"role": "other", "content": "x"}],
    })
    assert mapped["title"] == "QA Lead"
    assert mapped["required_skills"] == ["python"]


def test_map_vacancy_result_first_line_fallback_and_limit():
    from services.document_extraction import map_vacancy_result

    long_line = "Д" * 300
    mapped = map_vacancy_result({"content": f"\n\n{long_line}\nrest", "paragraphs": []})
    assert mapped["title"] == long_line[:200]


def test_experience_years_phrase_support_documents_gap():
    """Current production regex (document_extraction._PHONE-style fallback) recognizes
    'років/лет/years/y/o' but NOT the common nominative 'роки'/'года'.
    Pinned as a finding for the engineer; do not treat silently as fixed."""
    from services.document_extraction import map_resume_result

    def years(text):
        return map_resume_result({"content": text, "documents": []})["experience_years"]

    assert years("Опыт: 5 років роботи") == 5
    assert years("Experience: 5 years") == 5
    assert years("Стаж 7 лет") == 7
    assert years("Досвід: 4 роки") is None   # KNOWN GAP (report S3): nominative 'роки' unsupported
    assert years("Досвід: 12 років") == 12   # 2-digit OK
    assert years("Досвід: 99+ років") is None  # >60 sanity bound


# ------------------------------------------------------------- file_utils ---

def test_sha256_hex_known_vector():
    from services import file_utils

    assert file_utils.sha256_hex(b"abc") == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")


def test_validate_extension_rules():
    from services.file_utils import ALLOWED_RESUME_EXT, validate_extension

    assert validate_extension("a.PDF", ALLOWED_RESUME_EXT) == ".pdf"
    assert validate_extension("a.docx", ALLOWED_RESUME_EXT) == ".docx"
    with pytest.raises(ValueError, match="Дозволені формати"):
        validate_extension("a.txt", ALLOWED_RESUME_EXT)
    with pytest.raises(ValueError):
        validate_extension("noextension", ALLOWED_RESUME_EXT)
    with pytest.raises(ValueError):
        validate_extension(None, ALLOWED_RESUME_EXT)


def test_save_upload_stores_bytes_outside_project():
    from pathlib import Path

    from config import settings
    from services import file_utils

    data = build_pdf(["save upload probe"])
    digest = file_utils.sha256_hex(data)
    path = Path(file_utils.save_upload(data, "probe resume.pdf", digest))
    try:
        assert path.read_bytes() == data
        assert str(settings.upload_dir) in str(path)
        assert not str(path).lower().startswith("c:\\project\\backend")  # never in sources
        assert path.name.startswith(digest[:16])
    finally:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------- ai_service --

def _completion(content: str) -> dict:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}


@pytest.mark.parametrize(
    "content, expected_score",
    [
        ('{"match_score": 42, "ai_summary": "ok"}', 42),
        ('```json\n{"match_score": 42, "ai_summary": "ok"}\n```', 42),
        ('{"match_score": 150, "ai_summary": "ok"}', 100),
        ('{"match_score": -20, "ai_summary": "ok"}', 0),
        ('{"match_score": "55.5", "ai_summary": "ok"}', 56),  # string numeric + rounding
    ],
)
def test_parse_completion_accepts(content, expected_score):
    from services.ai_service import parse_completion

    parsed = parse_completion(_completion(content))
    assert parsed["match_score"] == expected_score
    assert parsed["ai_summary"] == "ok"


@pytest.mark.parametrize(
    "content",
    [
        "not json at all",
        '{"match_score": true, "ai_summary": "ok"}',      # bool rejected
        '{"match_score": 50}',                            # missing summary
        '{"match_score": 50, "ai_summary": "   "}',       # blank summary
        '{"match_score": "nan", "ai_summary": "ok"}',     # non-finite
        '["list", "not", "object"]',
    ],
)
def test_parse_completion_rejects(content):
    from services import ai_service

    with pytest.raises(ai_service.ServiceError):
        ai_service.parse_completion(_completion(content))


def test_parse_completion_rejects_malformed_payloads():
    from services import ai_service

    for payload in ({}, {"choices": []}, {"choices": [{}]}, {"choices": [{"message": {}}]}):
        with pytest.raises(ai_service.ServiceError):
            ai_service.parse_completion(payload)


@pytest.mark.asyncio
async def test_compare_profiles_stub_is_deterministic_and_bounded():
    from services import ai_service

    left = {"skills": ["python", "docker"], "experience_years": 5, "resume_text": "python docker work"}
    right_same = {"skills": ["python", "docker"], "experience_years": 5, "resume_text": "python docker work"}
    right_other = {"skills": ["selenium", "qa"], "experience_years": 1, "resume_text": "manual testing qa"}

    first = await ai_service.compare_profiles(left, right_same, "резюме vs резюме")
    again = await ai_service.compare_profiles(left, right_same, "резюме vs резюме")
    other = await ai_service.compare_profiles(left, right_other, "резюме vs резюме")

    assert first == again
    assert 0 <= first["match_score"] <= 100 and first["match_score"] > other["match_score"]
    assert "Підсумкова оцінка" in first["ai_summary"]
    # Stub transport must keep the structured contract end-to-end.
    assert isinstance(first["matched"], list) and isinstance(first["missing"], list)
    right_required = [s.lower() for s in right_same["skills"]]
    assert sorted(first["matched"]) == ["docker", "python"]
    assert all(s in right_required for s in first["matched"] + first["missing"])


@pytest.mark.asyncio
async def test_compare_profiles_respects_llm_failure_flag(monkeypatch):
    from services import ai_service

    monkeypatch.setenv("STUB_FAIL_LLM", "1")
    with pytest.raises(ai_service.ServiceError):
        await ai_service.compare_profiles({"skills": []}, {"skills": []}, "x vs y")


def test_build_messages_shape():
    from services.ai_service import build_messages

    messages = build_messages({"skills": ["A"]}, {"skills": ["B"]}, "р vs в")
    assert messages[0]["role"] == "system" and "JSON" in messages[0]["content"]
    assert "matched" in messages[0]["content"] and "missing" in messages[0]["content"]
    assert messages[1]["role"] == "user"
    import json

    payload = json.loads(messages[1]["content"])
    assert payload["candidate"]["skills"] == ["a"] and payload["requirements"]["skills"] == ["b"]


# ------------------------------------------------- compute_match (deterministic) --

def test_compute_match_normalization_and_union():
    from services.ai_service import compute_match

    det = compute_match(["  Python ", "Docker"], ["PYTHON", "python ", "fastapi", "Docker"])
    assert det["matched"] == ["PYTHON", "Docker"]       # required display form, first spelling kept
    assert det["missing"] == ["fastapi"]                # "python " deduped against "PYTHON"
    assert det["required_total"] == 3
    assert det["percent"] == 67
    assert set(det["matched"]) | set(det["missing"]) == {"PYTHON", "Docker", "fastapi"}  # every required item lands in exactly one list


def test_compute_match_uses_llm_matched_as_union():
    from services.ai_service import compute_match

    det = compute_match(["python"], ["python", "docker", "redis"], ["Docker"])
    assert det["matched"] == ["python", "docker"]
    assert det["missing"] == ["redis"]
    assert det["percent"] == 67 and det["required_total"] == 3


def test_compute_match_empty_requirements_yield_none_percent():
    from services.ai_service import compute_match

    for required in ([], None, "junk", [" ", ""]):
        det = compute_match(["python"], required)
        assert det["percent"] is None and det["required_total"] == 0
        assert det["matched"] == [] and det["missing"] == []


def test_compute_match_drops_invalid_items_and_is_deterministic():
    from services.ai_service import compute_match

    required = ["python", 42, None, "x" * 121, "docker\x00junk", "docker"]
    first = compute_match(["python"], required)
    assert first["required_total"] == 2 and first["matched"] == ["python"]
    assert first["missing"] == ["docker"] and first["percent"] == 50
    assert first == compute_match(["Python"], required)   # candidate case-insensitive


@pytest.mark.parametrize("candidate_skills, matched, missing, percent", [
    ([], [], ["python", "docker"], 0),
    (["python", "docker"], ["python", "docker"], [], 100),
    (["python"], ["python"], ["docker"], 50),
])
def test_compute_match_matched_plus_missing_always_equals_required(candidate_skills, matched, missing, percent):
    from services.ai_service import compute_match

    det = compute_match(candidate_skills, ["python", "docker"])
    assert det["matched"] == matched and det["missing"] == missing
    assert det["percent"] == percent


# ------------------------------------------------- parse_completion sanitizing --

def _completion_obj(body):
    return {"choices": [{"message": {"role": "assistant", "content": json.dumps(body)}}]}


def test_parse_completion_backward_compatible_without_lists():
    from services.ai_service import parse_completion

    parsed = parse_completion(_completion_obj({"match_score": 60, "ai_summary": "ok"}))
    assert parsed == {"match_score": 60, "ai_summary": "ok", "matched": [], "missing": []}


def test_parse_completion_sanitizes_list_items():
    from services.ai_service import parse_completion

    parsed = parse_completion(_completion_obj({
        "match_score": 60, "ai_summary": "ok",
        "matched": ["Python", 42, "", "  ", "python ", "x" * 121, "nul\x00", None, ["nested"]],
        "missing": "not-a-list",
    }))
    assert parsed["matched"] == ["Python"]              # junk dropped, first spelling kept, dedup
    assert parsed["missing"] == []                      # non-list is dropped, not fatal


def test_parse_completion_non_dict_lists_do_not_raise():
    from services.ai_service import parse_completion

    parsed = parse_completion(_completion_obj({"match_score": 5, "ai_summary": "ok", "matched": {}}))
    assert parsed["matched"] == []


# ---------------------------------------------------------------- scraper ----

def test_cap_results_limits():
    from services.scraper import cap_results

    assert cap_results(None) == 5
    assert cap_results(0) == 5
    assert cap_results(-3) == 5
    assert cap_results(3) == 3
    assert cap_results(10) == 10
    assert cap_results(10_000) == 10


@pytest.mark.asyncio
async def test_stub_search_resumes_only_matching_and_capped():
    from services import scraper

    items = await scraper.search_resumes(["python", "fastapi"], max_results=2)
    assert len(items) <= 2
    assert all(isinstance(i.get("externalId"), str) for i in items)
    assert all(i["resumeId"] == i["externalId"] and i["contentHash"] for i in items)
    ids = {i["externalId"] for i in items}
    assert "rb-1001" in ids  # the strongest python/fastapi match ranks first


@pytest.mark.asyncio
async def test_stub_search_resumes_failure_flag(monkeypatch):
    from services import scraper

    monkeypatch.setenv("STUB_FAIL_APIFY", "true")
    with pytest.raises(scraper.ServiceError):
        await scraper.search_resumes(["python"])


@pytest.mark.asyncio
async def test_get_resume_file_builds_real_pdf_for_known_item():
    from services import scraper

    item = {"externalId": "rb-1001"}
    content = await scraper.get_resume_file(item)
    assert content.startswith(b"%PDF-")

    from services.document_extraction import extract_text

    text = extract_text(content, "found.pdf")
    assert "rb-1001" in text and "v.havryliuk@cv.test" in text


@pytest.mark.asyncio
async def test_get_resume_file_rejects_unknown_item():
    from services import scraper

    with pytest.raises(scraper.ServiceError):
        await scraper.get_resume_file({"externalId": "rb-9999"})
    with pytest.raises(scraper.ServiceError):
        await scraper.get_resume_file({})


# ------------------------------------------------ candidate actor metadata ---


def test_resume_metadata_prefers_actor_fields():
    from services.scraper import normalize_resume_metadata

    mapped = normalize_resume_metadata({
        "resumeId": "actor-42", "externalId": "legacy-42",
        "contentHash": "a" * 64, "title": "Ignored for supplied hash",
        "sourceUrl": "https://example.test/actor", "resume_url": "https://example.test/legacy",
        "cityName": "Київ", "city": "Львів", "salaryExpected": 42000,
        "salaryCurrency": "грн.", "salary": "2800 USD",
    })
    assert mapped == {
        "external_id": "actor-42", "content_hash": "a" * 64,
        "source_url": "https://example.test/actor", "city_name": "Київ",
        "salary_expected": 42000, "salary_currency": "UAH",
        "photo_url": None, "birth_date": None,
    }


def test_resume_metadata_legacy_fallbacks():
    from services.scraper import normalize_resume_metadata

    mapped = normalize_resume_metadata({
        "resumeId": [], "externalId": "rb-42", "cityName": "  ", "city": "Одеса",
        "sourceUrl": False, "resume_url": "https://example.test/42",
        "salaryExpected": True, "salaryCurrency": [], "salary": "2800 USD",
        "title": "Developer", "contentHash": "not-a-sha256",
    })
    assert mapped["external_id"] == "rb-42" and mapped["city_name"] == "Одеса"
    assert mapped["source_url"] == "https://example.test/42"
    assert mapped["salary_expected"] == 2800 and mapped["salary_currency"] == "USD"
    assert len(mapped["content_hash"]) == 64


@pytest.mark.parametrize("value", [None, [], "junk", {}, {
    "resumeId": True, "externalId": [], "cityName": 1, "city": {},
    "sourceUrl": [], "resume_url": False, "salaryExpected": -1,
    "salaryCurrency": {}, "salary": "negotiable", "contentHash": 123,
    "title": False, "experience_years": [], "education": {}, "skills": [None, {}, 3],
}])
def test_resume_metadata_missing_or_invalid_values_are_none(value):
    from services.scraper import normalize_resume_metadata

    assert normalize_resume_metadata(value) == dict.fromkeys((
        "external_id", "content_hash", "source_url", "city_name", "salary_expected", "salary_currency",
        "photo_url", "birth_date",
    ))


@pytest.mark.parametrize("bad_text", ["\x00", "\ud800"])
def test_resume_metadata_invalid_text_cannot_reach_postgres(bad_text):
    from services.scraper import normalize_resume_metadata

    item = dict.fromkeys(("resumeId", "externalId", "contentHash", "sourceUrl", "resume_url",
                          "cityName", "city", "salaryCurrency", "salary", "title", "education"), bad_text)
    item["skills"] = [bad_text]
    assert all(value is None for value in normalize_resume_metadata(item).values())


@pytest.mark.parametrize("currency, expected", [
    ("грн.", "UAH"), ("грн", "UAH"), ("UAH", "UAH"), ("uah", "UAH"),
    ("USD", "USD"), ("$", "USD"), ("EUR", "EUR"), ("€", "EUR"), ("PLN", "PLN"),
])
def test_resume_metadata_currency_normalization(currency, expected):
    from services.scraper import normalize_resume_metadata

    assert normalize_resume_metadata({"salaryCurrency": currency})["salary_currency"] == expected
    parsed = normalize_resume_metadata({"salary": f"2800 {currency}"})
    assert parsed["salary_expected"] == 2800 and parsed["salary_currency"] == expected


@pytest.mark.parametrize("salary, amount, currency", [
    ("28 000 грн.", 28000, "UAH"), ("$2800", 2800, "USD"), ("€ 900", 900, "EUR"),
    ("0 USD", 0, "USD"), ("2800", 2800, None), ("-200 USD", None, None),
    ("100.5 USD", None, None), ("1000-2000 USD", None, None), ([], None, None),
    ("999999999999 USD", None, "USD"), ("9" * 5000, None, None),
])
def test_resume_metadata_salary_fallback(salary, amount, currency):
    from services.scraper import normalize_resume_metadata

    parsed = normalize_resume_metadata({"salary": salary})
    assert parsed["salary_expected"] == amount and parsed["salary_currency"] == currency


@pytest.mark.parametrize("amount, expected", [(0, 0), (2800, 2800), (True, None),
                                               (-1, None), (1.5, None), (2_147_483_648, None)])
def test_resume_metadata_actor_salary_is_postgres_integer(amount, expected):
    from services.scraper import normalize_resume_metadata

    assert normalize_resume_metadata({"salaryExpected": amount})["salary_expected"] == expected


def test_resume_external_id_accepts_numeric_actor_id_not_boolean():
    from services.scraper import resume_external_id

    assert resume_external_id({"resumeId": 42, "externalId": "legacy"}) == "42"
    assert resume_external_id({"resumeId": False}) is None


def test_resume_content_hash_is_normalized_and_deterministic():
    from services.scraper import normalize_resume_metadata

    original = {"title": " Python   Developer ", "experience_years": 4,
                "education": " BSc\n Computer Science ", "skills": [" Python ", "DOCKER"]}
    equivalent = {"title": "python developer", "experience_years": 4,
                  "education": "bsc computer science", "skills": ["docker", "python"],
                  "resumeId": "other", "cityName": "Another city", "salaryExpected": 1}
    expected = hashlib.sha256(b"python developer\n4\nbsc computer science\ndocker\npython").hexdigest()
    assert normalize_resume_metadata(original)["content_hash"] == expected
    assert normalize_resume_metadata(equivalent)["content_hash"] == expected
    for field, changed in (("title", "QA"), ("experience_years", 5),
                           ("education", "MSc"), ("skills", ["java"])):
        assert normalize_resume_metadata({**original, field: changed})["content_hash"] != expected


def test_all_stub_records_preserve_legacy_and_precomputed_actor_metadata():
    from services import scraper

    for record in scraper._CV_POOL:
        assert record["resumeId"] == record["externalId"]
        assert record["sourceUrl"] == record["resume_url"]
        assert record["cityName"] == record["city"]
        assert record["salaryExpected"] == int(record["salary"].split()[0])
        assert record["salaryCurrency"] == "USD"
        assert record["contentHash"] == scraper.resume_content_hash(record)
        assert scraper.normalize_resume_metadata(record)["content_hash"] == record["contentHash"]


@pytest.mark.asyncio
async def test_insert_candidate_metadata_parameters_keep_file_hash_arbiter():
    import database

    connection = MagicMock()
    connection.fetchrow = AsyncMock(return_value=None)
    result = await database.insert_candidate(
        user_id=42, full_name=None, email=None, phone=None, skills=[], experience_years=None,
        external_id="actor-42", content_hash="a" * 64, source_url="https://example.test/42",
        city_name="Київ", salary_expected=2800, salary_currency="USD", connection=connection,
    )
    assert result is None
    sql, *arguments = connection.fetchrow.call_args.args
    assert sql.count("ON CONFLICT") == 1
    assert "ON CONFLICT (user_id, resume_file_hash) DO NOTHING" in sql
    assert len(arguments) == 18
    assert arguments[9:] == [42, "actor-42", "a" * 64, "https://example.test/42", "Київ", 2800, "USD", None, None]


@pytest.mark.asyncio
async def test_external_id_exists_is_user_and_source_scoped():
    import database

    connection = MagicMock()
    connection.fetchval = AsyncMock(return_value=1)
    assert await database.external_id_exists(42, "api", "actor-42", connection=connection)
    sql, *arguments = connection.fetchval.call_args.args
    assert "user_id = $1 AND source = $2 AND external_id = $3" in sql
    assert arguments == [42, "api", "actor-42"]
    connection.fetchval.return_value = None
    assert not await database.external_id_exists(42, "api", "actor-42", connection=connection)


@pytest.mark.asyncio
@pytest.mark.parametrize("index, is_duplicate", [
    ("idx_candidates_user_source_external", True), ("unrelated_unique_index", False),
])
async def test_found_resume_unique_conflict_rolls_back_before_cleanup(monkeypatch, index, is_duplicate):
    from contextlib import asynccontextmanager
    from pathlib import Path
    import asyncpg
    import main

    events = []
    connection = object()
    saved_path = "C:/project-env/pytest-run/mock-only-never-created.pdf"

    @asynccontextmanager
    async def acquire():
        yield connection

    @asynccontextmanager
    async def transaction(*args):
        try:
            yield
        finally:
            events.append("transaction-exited")

    async def threadpool(function, *args, **kwargs):
        if function is main.file_utils.save_upload:
            events.append("save")
            return saved_path
        assert function.__self__ == Path(saved_path) and kwargs == {"missing_ok": True}
        events.append("cleanup")

    error = asyncpg.UniqueViolationError("simulated race")
    error.constraint_name = index
    monkeypatch.setattr(main.database, "candidate_connection", acquire)
    monkeypatch.setattr(main.database, "resume_upload_transaction", transaction)
    monkeypatch.setattr(main.database, "external_id_exists", AsyncMock(return_value=False))
    monkeypatch.setattr(main.database, "resume_hash_exists", AsyncMock(return_value=False))
    monkeypatch.setattr(main.database, "insert_candidate", AsyncMock(side_effect=error))
    monkeypatch.setattr(main.document_extraction, "analyze_resume", AsyncMock(return_value={"text": "Python", "skills": ["python"]}))
    monkeypatch.setattr(main, "run_in_threadpool", threadpool)
    if is_duplicate:
        assert await main._persist_found_resume(b"different bytes", "found.pdf", 42, item={"resumeId": "actor-42"}) is None
    else:
        with pytest.raises(asyncpg.UniqueViolationError) as raised:
            await main._persist_found_resume(b"different bytes", "found.pdf", 42, item={"resumeId": "actor-42"})
        assert raised.value is error
    assert events == ["save", "transaction-exited", "cleanup"]


# ------------------------------------------------------- auth primitives -----

def test_password_hash_roundtrip():
    import main

    encoded = main._hash_password("S3cret-Pass!")
    assert encoded.startswith("scrypt$16384$8$1$")
    assert main._verify_password("S3cret-Pass!", encoded) is True
    assert main._verify_password("wrong-pass", encoded) is False
    assert main._verify_password("S3cret-Pass!", None) is False   # unknown user path
    assert main._verify_password("S3cret-Pass!", "garbage$hash") is False
    tampered = encoded[:-4] + ("0000" if encoded[-4:] != "0000" else "1111")
    assert main._verify_password("S3cret-Pass!", tampered) is False


def test_session_hash_format():
    import re

    import main

    assert main._session_hash(None) is None
    assert main._session_hash("short") is None
    assert main._session_hash("x" * 43 + "!") is None
    token = "Ab0-_9" * 7 + "A"
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
    assert main._session_hash(token) == hashlib.sha256(token.encode()).hexdigest()


def test_validate_docx_accepts_real_and_rejects_fakes():
    import main

    main._validate_docx(build_docx(["fine"]))  # must not raise

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("only.txt", "hello")
    with pytest.raises(ValueError, match="DOCX"):
        main._validate_docx(buf.getvalue())

    with pytest.raises(ValueError, match="DOCX"):
        main._validate_docx(b"%PDF-1.4 fake docx")

    # zip without word/document.xml (only other parts) → ValueError
    with pytest.raises(ValueError, match="word/document.xml|DOCX"):
        main._validate_docx(build_zip_docx_malicious(extra_name="word/other.xml"))
