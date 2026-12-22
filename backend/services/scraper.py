"""Apify scraper integration (Robota.ua CV / vacancy search).

Returns dataset items in the real Apify output shape. Real transport runs the
configured actor; USE_STUBS selects the offline stub pool (search_resumes /
search_vacancies). The caller-side normalization below is shared by both."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from datetime import date, timedelta
from typing import Any

from config import settings
from services.document_extraction import MAX_PDF_TEXT_BYTES, ServiceError, map_resume_result


def _fail_simulated(env_name: str) -> bool:
    return os.getenv(env_name, "").strip().lower() in ("1", "true", "yes", "on")


def cap_results(max_results: int | None) -> int:
    """Enforce the plan's hard limit: default 5, never above 10."""
    if max_results is None or max_results <= 0:
        return settings.scraper_default_limit
    return min(max_results, settings.scraper_max_limit)


async def search_resumes(skills: list[str], max_results: int | None = 5) -> list[dict[str, Any]]:
    """Search CVs by key skills. Returns Apify dataset items (see _CV_POOL
    for the item shape, which mirrors real Robota.ua scraper output)."""
    limit = cap_results(max_results)
    if settings.use_stubs:
        if _fail_simulated("STUB_FAIL_APIFY"):
            raise ServiceError("Apify недоступний (імітація збою STUB_FAIL_APIFY)")
        return await asyncio.to_thread(_stub_search, skills, limit)
    if not settings.apify_cv_actor.strip():
        raise ServiceError("Не налаштовано APIFY_CV_ACTOR (SCRAPER-ID) для пошуку резюме")
    # shortcut: actor input schema is unverified; confirm search/limit in Azure before live use.
    run_input = {"search": " ".join(skills or []), "limit": limit}
    run_input.update(settings.apify_cv_input)
    return await asyncio.to_thread(_real_run_actor, settings.apify_cv_actor, run_input)


def _optional_text(value: Any) -> str | None:
    if isinstance(value, str) and "\x00" not in value:
        value = value.strip()
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return None
        return value or None
    return None


def _http_url(value: Any) -> str | None:
    """Only absolute http(s) URLs, stripped, NUL-free and at most 500 chars.
    Guards photo_url and source_url against javascript:/data: payloads."""
    text = _optional_text(value)
    if text is None or len(text) > 500:
        return None
    if not re.match(r"https?://\S", text, re.IGNORECASE):
        return None
    return text


_DATE_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
)


def _birth_date(value: Any) -> date | None:
    """Accept an ISO date with an optional ISO time suffix, and nothing else.

    Only real calendar dates pass; anything else becomes None.
    """
    text = _optional_text(value)
    if text is None:
        return None
    match = _DATE_RE.fullmatch(text)
    if match is None:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def resume_external_id(item: Any) -> str | None:
    if not isinstance(item, dict):
        return None
    for key in ("resumeId", "externalId"):
        value = item.get(key)
        if type(value) is int and value >= 0:
            try:
                return str(value)
            except ValueError:
                continue
        text = _optional_text(value)
        if text is not None:
            return text
    return None


def resume_content_hash(item: dict[str, Any]) -> str | None:
    """SHA-256 of title, experience_years, education and sorted skills.

    Fallback v1: lowercase and collapse whitespace within each field/skill,
    then join fields and sorted skills with newlines (UTF-8). No file bytes,
    identity or location fields; no hash when all content fields are absent.
    """
    title = _optional_text(item.get("title")) or ""
    years = item.get("experience_years")
    experience = str(years) if type(years) is int and 0 <= years <= 2_147_483_647 else _optional_text(years) or ""
    education = _optional_text(item.get("education")) or ""
    skills = item.get("skills")
    skills = skills if isinstance(skills, list) else []

    def normalize(text: str) -> str:
        return " ".join(text.lower().split())

    fields = [normalize(title), normalize(experience), normalize(education)]
    fields.extend(sorted(normalize(text) for skill in skills if (text := _optional_text(skill))))
    if not any(fields):
        return None
    return hashlib.sha256("\n".join(fields).encode("utf-8")).hexdigest()


def _salary_amount(value: Any) -> int | None:
    # PostgreSQL INTEGER: reject booleans, fractions, negatives and overflow.
    return value if type(value) is int and 0 <= value <= 2_147_483_647 else None


def normalize_resume_metadata(item: Any) -> dict[str, Any]:
    """Map actor fields, falling back to the legacy stub without coercing junk."""
    item = item if isinstance(item, dict) else {}
    salary = _optional_text(item.get("salary"))
    match = re.fullmatch(
        r"(?:(?P<prefix>[$€])\s*)?(?P<amount>[0-9]+(?:[ \u00a0\u202f][0-9]{3})*)\s*(?P<currency>[^\d\s]+)?",
        salary or "",
    )
    fallback_amount = None
    fallback_currency = None
    if match:
        try:
            fallback_amount = _salary_amount(int("".join(match["amount"].split())))
        except ValueError:
            pass
        fallback_currency = match["currency"] or match["prefix"]
    amount = _salary_amount(item.get("salaryExpected"))
    currency = _optional_text(item.get("salaryCurrency")) or fallback_currency
    if currency is not None:
        currency = {"ГРН.": "UAH", "ГРН": "UAH", "UAH": "UAH", "USD": "USD",
                    "$": "USD", "EUR": "EUR", "€": "EUR"}.get(currency.upper(), currency)
    content_hash = _optional_text(item.get("contentHash"))
    if content_hash is None or re.fullmatch(r"[0-9a-fA-F]{64}", content_hash) is None:
        content_hash = resume_content_hash(item)
        if content_hash is None and (text := build_resume_text(item)):
            content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {
        "external_id": resume_external_id(item),
        "content_hash": content_hash,
        "source_url": _http_url(item.get("sourceUrl")) or _http_url(item.get("resume_url")),
        "city_name": _optional_text(item.get("cityName")) or _optional_text(item.get("city")),
        "salary_expected": amount if amount is not None else fallback_amount,
        "salary_currency": currency,
        "photo_url": _http_url(item.get("photoUrl")),
        "birth_date": _birth_date(item.get("birthDate")),
    }


def is_fileless_resume(item: Any) -> bool:
    return isinstance(item, dict) and item.get("hasFile") is False


def can_save_without_file(item: Any) -> bool:
    return is_fileless_resume(item) or (not settings.use_stubs and bool(build_resume_text(item)))


def build_resume_text(item: Any) -> str:
    """Use plain structured actor fields, never HTML or an unverified file URL."""
    if not isinstance(item, dict):
        return ""
    lines = []
    speciality = _optional_text(item.get("speciality"))
    if speciality:
        lines.append(f"Спеціалізація: {speciality}")
    sections = (
        ("experienceSummary", "Досвід", ("position", "company", "startDate", "endDate", "datesDiff")),
        ("educations", "Освіта", ("name", "speciality", "location", "yearOfGraduation")),
        ("additionals", "Додатково", ("name", "description")),
    )
    for key, label, fields in sections:
        records = item.get(key)
        for record in records if isinstance(records, list) else []:
            if not isinstance(record, dict):
                continue
            values = []
            for field in fields:
                value = record.get(field)
                if field == "yearOfGraduation" and type(value) is int and 0 <= value <= 9999:
                    value = str(value)
                text = _optional_text(value)
                if text:
                    values.append(text)
            if values:
                lines.append(f"{label}: {' — '.join(values)}")
    return "\n".join(lines)


def fileless_resume_profile(item: dict[str, Any]) -> dict[str, Any]:
    text = build_resume_text(item)
    if not text:
        raise ServiceError("У знайденому резюме немає тексту або структурованого досвіду")
    if len(text.encode("utf-8")) > MAX_PDF_TEXT_BYTES:
        raise ServiceError("Текст знайденого резюме перевищує допустимий ліміт 5 МіБ")
    profile = map_resume_result({"content": text})
    profile["full_name"] = _optional_text(item.get("firstName")) or _optional_text(item.get("name")) or profile["full_name"]
    return profile


async def get_resume_file(item: dict[str, Any]) -> bytes:
    """# STUB: return a stable PDF for a known dataset item, without network I/O.

    shortcut: synthetic ASCII PDF, replace with bounded download when real APIs are approved.
    """
    if not settings.use_stubs:
        raise ServiceError("Отримання файлів доступне лише через заглушку")
    external_id = item.get("externalId") if isinstance(item, dict) else None
    if not isinstance(external_id, str):
        raise ServiceError("Некоректний результат пошуку резюме")
    record = next((cv for cv in _CV_POOL if cv["externalId"] == external_id), None)
    if record is None:
        raise ServiceError("Файл резюме недоступний у заглушці")

    # Use canonical fixture content, never an item URL, local path or query.
    lines = [
        record["externalId"], record["title"],
        f"Email: {record['email']}", f"Phone: {record['phone']}",
        f"Skills: {', '.join(record['skills'])}",
        f"Experience: {record['experience_years']} years", record["resume"],
    ]
    stream = bytearray(b"BT /F1 10 Tf 14 TL 20 780 Td\n")
    for line in lines:
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        escaped = escaped.replace("\r", " ").replace("\n", " ")
        stream.extend(f"({escaped}) Tj T*\n".encode("ascii", "replace"))
    stream.extend(b"ET\n")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream",
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(b"%d 0 obj\n" % number + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(b"xref\n0 %d\n0000000000 65535 f \n" % len(offsets))
    for offset in offsets[1:]:
        pdf.extend(b"%010d 00000 n \n" % offset)
    pdf.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"
               % (len(offsets), xref))
    return bytes(pdf)


async def search_vacancies(query: str, max_results: int | None = 5) -> list[dict[str, Any]]:
    """Search vacancies (Robota.ua / Adzuna style items)."""
    limit = cap_results(max_results)
    # No vacancy actor has been supplied: keep this search stubbed even in real mode.
    if settings.use_stubs or not settings.apify_vacancy_actor.strip():
        if _fail_simulated("STUB_FAIL_APIFY"):
            raise ServiceError("Apify недоступний (імітація збою STUB_FAIL_APIFY)")
        return await asyncio.to_thread(_stub_search_vacancies, query, limit)
    # shortcut: actor input schema is unverified; confirm query/limit in Azure before live use.
    run_input = {"query": query, "limit": limit}
    run_input.update(settings.apify_vacancy_input)
    return await asyncio.to_thread(_real_run_actor, settings.apify_vacancy_actor, run_input)


# --------------------------------------------------------------------------
# Real API skeleton (used when USE_STUBS=false)
# --------------------------------------------------------------------------

def _real_run_actor(actor_id: str, run_input: dict[str, Any]) -> list[dict[str, Any]]:
    """Run an Apify actor and return its dataset items."""
    if not actor_id.strip():
        raise ServiceError("Не налаштовано ідентифікатор актора Apify")
    if not settings.apify_token.strip():
        raise ServiceError("Не налаштовано APIFY_TOKEN (Apify-API) для реального виклику")
    try:
        from apify_client import ApifyClient

        client = ApifyClient(settings.apify_token)
        budget = timedelta(seconds=300)
        run = client.actor(actor_id).call(
            run_input=run_input, run_timeout=budget, wait_duration=budget,
            timeout=budget, logger=None,
        )
        # apify-client 3 returns a Run model; older clients returned a mapping.
        status = run.get("status") if isinstance(run, dict) else getattr(run, "status", None)
        if status != "SUCCEEDED":
            if status in (None, "TIMED-OUT", "TIMED_OUT", "RUNNING", "READY"):
                raise ServiceError("Час очікування завершення актора Apify вичерпано")
            raise ServiceError("Актор Apify не завершив роботу успішно")
        dataset_id = run.get("defaultDatasetId") if isinstance(run, dict) else getattr(run, "default_dataset_id", None)
        if not isinstance(dataset_id, str) or not dataset_id:
            raise ServiceError("Apify не повернув ідентифікатор набору даних")
        return list(client.dataset(dataset_id).list_items(
            limit=cap_results(run_input.get("limit")), timeout=timedelta(seconds=60),
        ).items)
    except ServiceError:
        raise
    except TimeoutError as exc:
        raise ServiceError("Час очікування відповіді Apify вичерпано") from exc
    except Exception as exc:
        raise ServiceError("Не вдалося виконати запит до Apify") from exc


# --------------------------------------------------------------------------
# STUB data + transport
# --------------------------------------------------------------------------
# Item shape mirrors a real Robota.ua CV dataset item.

_CV_POOL: list[dict[str, Any]] = [
    {
        "externalId": "rb-1001", "name": "Віктор Гаврилюк", "title": "Python Developer",
        "resumeId": "rb-1001", "cityName": "Київ", "salaryExpected": 2800, "salaryCurrency": "USD",
        "sourceUrl": "https://robota.ua/test/1001",
        "contentHash": "a505b1d0ffa7956f4c666bd1c115c4cfabfead972906b2516fa1380814e9bc47",
        "city": "Київ", "salary": "2800 USD", "email": "v.havryliuk@cv.test",
        "phone": "+380 67 200 10 01", "experience_years": 4,
        "skills": ["python", "fastapi", "postgresql", "docker"],
        "resume_url": "https://robota.ua/test/1001",
        "resume": "Досвід: 4+ years. Python, FastAPI, PostgreSQL, Docker. Розробка REST API.",
    },
    {
        "externalId": "rb-1002", "name": "Юлія Романюк", "title": "React Developer",
        "resumeId": "rb-1002", "cityName": "Львів", "salaryExpected": 2400, "salaryCurrency": "USD",
        "sourceUrl": "https://robota.ua/test/1002",
        "contentHash": "95cf0c90e012a54ddcefc3c7357690c5e9c3edc2ac24ea16883ed56715a9cc27",
        "city": "Львів", "salary": "2400 USD", "email": "y.romanyuk@cv.test",
        "phone": "+380 50 200 10 02", "experience_years": 3,
        "skills": ["javascript", "react", "typescript", "css"],
        "resume_url": "https://robota.ua/test/1002",
        "resume": "Досвід: 3 years. JavaScript, React, TypeScript, CSS. SPA застосунки.",
    },
    {
        "externalId": "rb-1003", "name": "Максим Дідух", "title": "Fullstack Developer",
        "resumeId": "rb-1003", "cityName": "Тернопіль", "salaryExpected": 3200, "salaryCurrency": "USD",
        "sourceUrl": "https://robota.ua/test/1003",
        "contentHash": "d323e153322c804589b116ebd23fa9d1d55bea6c3bc61386f27d186458ad54a5",
        "city": "Тернопіль", "salary": "3200 USD", "email": "m.diduh@cv.test",
        "phone": "+380 63 200 10 03", "experience_years": 6,
        "skills": ["python", "django", "javascript", "vue", "postgresql", "redis"],
        "resume_url": "https://robota.ua/test/1003",
        "resume": "Досвід: 6+ years. Python, Django, JavaScript, Vue, PostgreSQL, Redis.",
    },
    {
        "externalId": "rb-1004", "name": "Тарас Мельник", "title": "DevOps Engineer",
        "resumeId": "rb-1004", "cityName": "Київ", "salaryExpected": 3800, "salaryCurrency": "USD",
        "sourceUrl": "https://robota.ua/test/1004",
        "contentHash": "1cc98355fc28d30b9207fd6a4b5487092ebb8867da17c1f28ff89097bf8dc641",
        "city": "Київ", "salary": "3800 USD", "email": "t.melnyk@cv.test",
        "phone": "+380 95 200 10 04", "experience_years": 5,
        "skills": ["docker", "kubernetes", "aws", "ci/cd", "linux"],
        "resume_url": "https://robota.ua/test/1004",
        "resume": "Досвід: 5 years. Docker, Kubernetes, AWS, CI/CD, Linux.",
    },
    {
        "externalId": "rb-1005", "name": "Оксана Левченко", "title": "QA Engineer",
        "resumeId": "rb-1005", "cityName": "Одеса", "salaryExpected": 1900, "salaryCurrency": "USD",
        "sourceUrl": "https://robota.ua/test/1005",
        "contentHash": "64e9b864869083edcf331425bf33ed3b8ba29b021782085dc4c5e578c9fb0b97",
        "city": "Одеса", "salary": "1900 USD", "email": "o.levchenko@cv.test",
        "phone": "+380 68 200 10 05", "experience_years": 2,
        "skills": ["qa", "testing", "selenium", "playwright"],
        "resume_url": "https://robota.ua/test/1005",
        "resume": "Досвід: 2 years. QA, manual and automation testing, Selenium, Playwright.",
    },
    {
        "externalId": "rb-1006", "name": "Дмитро Савчук", "title": "Data Analyst",
        "resumeId": "rb-1006", "cityName": "Дніпро", "salaryExpected": 2100, "salaryCurrency": "USD",
        "sourceUrl": "https://robota.ua/test/1006",
        "contentHash": "efee8cd1c5ff4390ccabc14d89bf635c8274e51bf0fb0056485e8217ca52b29b",
        "city": "Дніпро", "salary": "2100 USD", "email": "d.savchuk@cv.test",
        "phone": "+380 93 200 10 06", "experience_years": 3,
        "skills": ["excel", "sql", "python", "pandas"],
        "resume_url": "https://robota.ua/test/1006",
        "resume": "Досвід: 3+ years. Excel, SQL, Python, pandas. Звітність та аналітика.",
    },
    {
        "externalId": "rb-1007", "name": "Ірина Кравець", "title": "ML Engineer",
        "resumeId": "rb-1007", "cityName": "Харків", "salaryExpected": 3500, "salaryCurrency": "USD",
        "sourceUrl": "https://robota.ua/test/1007",
        "contentHash": "244257900f8e9a148f89d713a844ccc427742fdd14b49dc9557ad333219d59be",
        "city": "Харків", "salary": "3500 USD", "email": "i.kravets@cv.test",
        "phone": "+380 91 200 10 07", "experience_years": 4,
        "skills": ["machine learning", "python", "numpy", "pandas"],
        "resume_url": "https://robota.ua/test/1007",
        "resume": "Досвід: 4 years. Machine learning, Python, NumPy, pandas, NLP.",
    },
    {
        "externalId": "rb-1008", "name": "Богдан Іванюк", "title": ".NET Developer",
        "resumeId": "rb-1008", "cityName": "Луцьк", "salaryExpected": 2700, "salaryCurrency": "USD",
        "sourceUrl": "https://robota.ua/test/1008",
        "contentHash": "7b75d46550c4b13ddc77f1089093911048394a493d35bbd9121068f1af7f960b",
        "city": "Луцьк", "salary": "2700 USD", "email": "b.ivaniuk@cv.test",
        "phone": "+380 66 200 10 08", "experience_years": 5,
        "skills": ["c#", ".net", "sql", "azure"],
        "resume_url": "https://robota.ua/test/1008",
        "resume": "Досвід: 5 years. C#, .NET, SQL, Azure.",
    },
    {
        "externalId": "rb-1009", "name": "Анна Тищик", "title": "Frontend Developer",
        "resumeId": "rb-1009", "cityName": "Ужгород", "salaryExpected": 2200, "salaryCurrency": "USD",
        "sourceUrl": "https://robota.ua/test/1009",
        "contentHash": "09a4d5059703e097576482bf08d53016ed9da0542db2adc6dd06e907c7140afb",
        "city": "Ужгород", "salary": "2200 USD", "email": "a.tyshchyk@cv.test",
        "phone": "+380 97 200 10 09", "experience_years": 2,
        "skills": ["javascript", "vue", "css", "figma"],
        "resume_url": "https://robota.ua/test/1009",
        "resume": "Досвід: 2 years. JavaScript, Vue, CSS, Figma.",
    },
    {
        "externalId": "rb-1010", "name": "Роман Пилипчук", "title": "Backend Developer",
        "resumeId": "rb-1010", "cityName": "Івано-Франківськ", "salaryExpected": 2600, "salaryCurrency": "USD",
        "sourceUrl": "https://robota.ua/test/1010",
        "contentHash": "edbf4431044fb64c5d163f59538c34be2394af941d7b7f6f5ea13f4e853c7d69",
        "city": "Івано-Франківськ", "salary": "2600 USD", "email": "r.pylypchuk@cv.test",
        "phone": "+380 99 200 10 10", "experience_years": 3,
        "skills": ["java", "sql", "rest api", "docker"],
        "resume_url": "https://robota.ua/test/1010",
        "resume": "Досвід: 3 years. Java, SQL, REST API, Docker.",
    },
]

_VACANCY_POOL: list[dict[str, Any]] = [
    {
        "externalId": "vb-2001", "title": "Python Backend Developer",
        "company": "SoftLead", "city": "Київ (remote)", "salary": "2500-3500 USD",
        "required_skills": ["python", "fastapi", "postgresql", "docker"],
        "description": "Розробка REST API на FastAPI, PostgreSQL, Docker.",
        "url": "https://robota.ua/vacancy/2001",
    },
    {
        "externalId": "vb-2002", "title": "Frontend Developer (React)",
        "company": "WebCraft", "city": "Львів", "salary": "2000-3000 USD",
        "required_skills": ["javascript", "react", "typescript", "css"],
        "description": "Розробка SPA на React/TypeScript.",
        "url": "https://robota.ua/vacancy/2002",
    },
    {
        "externalId": "vb-2003", "title": "DevOps Engineer",
        "company": "CloudNine", "city": "Remote", "salary": "3000-4200 USD",
        "required_skills": ["docker", "kubernetes", "aws", "ci/cd", "linux"],
        "description": "Інфраструктура, CI/CD, Kubernetes.",
        "url": "https://robota.ua/vacancy/2003",
    },
    {
        "externalId": "vb-2004", "title": "QA Automation Engineer",
        "company": "TestLab", "city": "Одеса", "salary": "1800-2700 USD",
        "required_skills": ["qa", "testing", "selenium", "python", "playwright"],
        "description": "Автоматизація тестування Selenium/Playwright.",
        "url": "https://robota.ua/vacancy/2004",
    },
    {
        "externalId": "vb-2005", "title": "Data Analyst",
        "company": "InsightHub", "city": "Дніпро", "salary": "1500-2300 USD",
        "required_skills": ["excel", "sql", "python", "pandas"],
        "description": "Аналітика даних, звіти, SQL.",
        "url": "https://robota.ua/vacancy/2005",
    },
    {
        "externalId": "vb-2006", "title": "ML Engineer",
        "company": "Brainly Labs", "city": "Remote", "salary": "3000-4500 USD",
        "required_skills": ["machine learning", "python", "numpy", "pandas"],
        "description": "Моделі машинного навчання, NLP.",
        "url": "https://robota.ua/vacancy/2006",
    },
    {
        "externalId": "vb-2007", "title": "Fullstack Python Developer",
        "company": "AppForge", "city": "Київ", "salary": "2800-3800 USD",
        "required_skills": ["python", "django", "javascript", "vue", "postgresql"],
        "description": "Python Django + Vue fullstack.",
        "url": "https://robota.ua/vacancy/2007",
    },
    {
        "externalId": "vb-2008", "title": "Java Developer",
        "company": "FinCore", "city": "Харків", "salary": "2600-3600 USD",
        "required_skills": ["java", "sql", "rest api", "docker"],
        "description": "Banking backend на Java.",
        "url": "https://robota.ua/vacancy/2008",
    },
]


def _overlap(query: list[str], skills: list[str]) -> int:
    q = {s.strip().lower() for s in query if s.strip()}
    s = {x.strip().lower() for x in skills}
    return len(q & s)


def _stub_search(skills: list[str], limit: int) -> list[dict[str, Any]]:
    """Results vary with the requested skills: items are ranked by skill
    overlap; only matching items are returned (plus filler below the limit)."""
    query = [s.strip().lower() for s in skills if s and s.strip()]
    ranked = sorted(
        _CV_POOL,
        key=lambda c: (-_overlap(query, c["skills"]), c["externalId"]),
    )
    hits = [c for c in ranked if _overlap(query, c["skills"]) > 0]
    results = hits[:limit]
    if len(results) < limit:
        # Deterministic filler so the pool size also varies with the query.
        seed = int(hashlib.sha256("|".join(query).encode()).hexdigest(), 16)
        rest = [c for c in ranked if c not in results]
        if rest:
            start = seed % len(rest)
            results.extend([rest[(start + i) % len(rest)] for i in range(min(limit - len(results), 2))])
    return [dict(c) for c in results]


def _stub_search_vacancies(query: str, limit: int) -> list[dict[str, Any]]:
    words = [w for w in query.lower().split() if w]
    ranked = sorted(
        _VACANCY_POOL,
        key=lambda v: (
            -sum(1 for w in words if w in (v["title"] + " " + v["description"]).lower()
                 or any(w in s for s in v["required_skills"])),
            v["externalId"],
        ),
    )
    return [dict(v) for v in ranked[:limit]]
