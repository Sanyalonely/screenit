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


# Product rule: a search never CREATES more than 5 vacancies, while resumes keep the
# 5/10 default-and-max plan. This is the per-run budget of new rows, enforced in the
# endpoints (main.py) - it no longer bounds what the actor is asked to scrape.
VACANCY_MAX_RESULTS = 5

# Product rule for the delivery window (2026-12-24): robota.ua always starts the listing
# at the same first entries, so asking the actor for exactly max_results items makes every
# repeat search return the same already-saved rows. A paid experiment proved a window of 15
# yields fresh entries on both actors, so one fixed window is sent as maxResults and read
# back from the dataset, while max_results keeps its meaning of "how many NEW results to
# return". The window is a hard ceiling: an APIFY_CV_INPUT / APIFY_VACANCY_INPUT override
# may lower maxResults, never raise it above the window.
ACTOR_WINDOW = 15


def actor_window(run_input: Any) -> int:
    """The single value shared by the actor payload maxResults and the dataset read limit.

    Anything non-integer, non-positive or missing falls back to the full window: a broken
    override must not silently shrink the run back to the old five-item behaviour.
    """
    value = run_input.get("maxResults") if isinstance(run_input, dict) else None
    return min(value, ACTOR_WINDOW) if type(value) is int and value > 0 else ACTOR_WINDOW


def _clamp_actor_limit(run_input: dict[str, Any]) -> int:
    """Force the actor-side delivery window after APIFY_*_INPUT overrides are merged.

    maxResults is the field that bounds how many pages the actor scrapes, so the same
    clamped value is what _real_run_actor later reads back from the dataset - one window
    covers both the run and the read, and cap_results/scraper_max_limit stay out of the
    real request path (they still size the offline stub pool).
    """
    limit = actor_window(run_input)
    run_input["maxResults"] = limit
    return limit


# Product rule for the real CV search: Robota.ua reads the actor's free-text keywords as
# "all terms at once", so even four skills - let alone the whole resume list - return zero
# publicly visible CVs. Exactly ONE term goes out, picked by _pick_cv_keyword, and the
# actor's default ThreeMonths posting window is widened to the whole archive.
# APIFY_CV_INPUT is merged after these defaults, so an operator can still override both;
# maxResults is the fixed delivery window (ACTOR_WINDOW) via _clamp_actor_limit.
CV_SEARCH_PERIOD = "All"

# Ranked vocabularies for picking that one term: the earlier an entry sits, the more it
# counts as the candidate's main stack (rank order wins over the order in the skills list).
# Lowercase, matched as whole tokens.
CV_LANGUAGES = ("python", "java", "javascript", "typescript", "php", "c#", "c++", "go", "ruby",
                "swift", "kotlin", "rust", "scala", "perl", "dart", "lua", "groovy", "objective-c",
                "delphi", "pascal", "1c", "1с", "sql")
CV_FRAMEWORKS = ("django", "fastapi", "flask", "react", "angular", "vue", "svelte", "next.js", "nuxt",
                 "nestjs", "express", "spring", "laravel", "symfony", "yii", "rails", ".net", "asp.net",
                 "hibernate", "flutter", "react native", "xamarin", "pytorch", "tensorflow")


def _cv_token(term: str) -> re.Pattern:
    """Whole-token pattern for a ranked term: no letter or digit may touch it, so "java"
    never fires inside "javascript" and "go" never inside "logo". re.escape keeps the
    punctuation of c++, c#, .net and next.js literal."""
    return re.compile(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])")


CV_LANGUAGE_TERMS = tuple((term, _cv_token(term)) for term in CV_LANGUAGES)
CV_FRAMEWORK_TERMS = tuple((term, _cv_token(term)) for term in CV_FRAMEWORKS)


def _cv_texts(values: Any) -> list[str]:
    """Clean a skills list: lowercase, stripped, non-strings and blanks dropped, order kept."""
    if not isinstance(values, (list, tuple, set, frozenset)):
        return []
    return [text for text in (
        value.strip().lower() for value in values if isinstance(value, str)) if text]


def _cv_title_text(title: Any) -> str:
    """First non-empty line of a profession name / resume heading, lowercase, up to 200
    characters. A missing, non-string or blank title means "no title" (empty string)."""
    if not isinstance(title, str):
        return ""
    for line in title.splitlines():
        text = line.strip()
        if text:
            return text.lower()[:200]
    return ""


def _first_ranked_term(ranked: tuple, text: str) -> str | None:
    for term, pattern in ranked:
        if pattern.search(text):
            return term
    return None


def _pick_cv_keyword(skills: Any, title: Any = None) -> str:
    """The single search term sent to the CV actor, by strict priority:

    1. a known word inside the job title (languages before frameworks);
    2. else the highest-ranked language among the skills (rank order, not list order);
    3. else the highest-ranked framework among the skills;
    4. else the first non-empty skill.

    Empty string when there is nothing to search by; both search endpoints refuse an
    empty skill list with a 400 before this is ever reached.
    """
    texts = _cv_texts(skills)
    heading = _cv_title_text(title)
    joined = " ".join(texts)
    for ranked, haystack in ((CV_LANGUAGE_TERMS, heading), (CV_FRAMEWORK_TERMS, heading),
                             (CV_LANGUAGE_TERMS, joined), (CV_FRAMEWORK_TERMS, joined)):
        if haystack:
            found = _first_ranked_term(ranked, haystack)
            if found:
                return found
    return texts[0] if texts else ""


async def search_resumes(skills: list[str], max_results: int | None = 5,
                         title: str | None = None) -> list[dict[str, Any]]:
    """Search CVs by one key skill. Returns Apify dataset items (see _CV_POOL
    for the item shape, which mirrors real Robota.ua scraper output).

    `title` (a vacancy title or the source resume heading) only steers which single term
    is sent in real mode; the offline stub keeps matching on the full skill list.
    Real mode asks the actor for ACTOR_WINDOW items, never for max_results: the caller
    stops as soon as it has max_results NEW candidates and needs the rest to look past
    rows this user already saved."""
    if settings.use_stubs:
        if _fail_simulated("STUB_FAIL_APIFY"):
            raise ServiceError("Apify недоступний (імітація збою STUB_FAIL_APIFY)")
        # The offline pool has no listing to look past, so it keeps the old plan sizing.
        return await asyncio.to_thread(_stub_search, skills, cap_results(max_results))
    if not settings.apify_cv_actor.strip():
        raise ServiceError("Не налаштовано APIFY_CV_ACTOR (SCRAPER-ID) для пошуку резюме")
    # Field names follow the actor's published input schema (APIFY_CV_ACTOR):
    # keywords:string, period:enum, maxResults:integer, fetchDetail:boolean.
    # keywords carries exactly one ranked term, never a list of skills.
    run_input = {"keywords": _pick_cv_keyword(skills, title), "period": CV_SEARCH_PERIOD,
                 "maxResults": ACTOR_WINDOW, "fetchDetail": True}
    run_input.update(settings.apify_cv_input)
    # The window is the ceiling: an override may lower maxResults but never raise it.
    _clamp_actor_limit(run_input)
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


_PSEUDO_SKILL_RE = re.compile(r"^(?:\.{3}|…)|\bmore items?\b", re.IGNORECASE)


def _vacancy_skills(item: dict[str, Any]) -> list[str]:
    """Deduplicated clean skill names from the actor's skills/required_skills list.

    The vacancy actor truncates long lists with placeholder entries such as
    "... 2 more items"; those are scraped UI artefacts, not skills.
    """
    raw = item.get("skills")
    if not isinstance(raw, list):
        raw = item.get("required_skills")
    skills: list[str] = []
    for entry in raw if isinstance(raw, list) else []:
        text = _optional_text(entry)
        if text is None or len(skills) >= 50 or _PSEUDO_SKILL_RE.search(text):
            continue
        if text not in skills:
            skills.append(text)
    return skills


def normalize_vacancy(item: Any) -> dict[str, Any]:
    """Map a vacancy dataset item onto the vacancies columns, nothing else.

    Only fields the schema stores are read: jobId/title/description(or
    shortDescription)/skills/portalUrl(or applyUrl)/company/cityName. Salary,
    coordinates, HTML bodies, dates and boolean flags are deliberately ignored.
    Stub items use externalId/required_skills/url/city, which are accepted as
    fallbacks so local development keeps working.
    """
    item = item if isinstance(item, dict) else {}
    external_id = (_optional_text(item.get("jobId")) or _optional_text(item.get("externalId"))
                   or _optional_text(item.get("jobKey")))
    description = _optional_text(item.get("description")) or _optional_text(item.get("shortDescription"))
    source_url = (_http_url(item.get("portalUrl")) or _http_url(item.get("applyUrl"))
                  or _http_url(item.get("url")))
    return {
        "external_id": external_id,
        "title": _optional_text(item.get("title")),
        "description": description,
        "required_skills": _vacancy_skills(item),
        "source_url": source_url,
        "company": _optional_text(item.get("company")),
        "city_name": _optional_text(item.get("cityName")) or _optional_text(item.get("city")),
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
    """Search vacancies through the configured APIFY_VACANCY_ACTOR.

    Real mode never falls back to the stub pool: an unconfigured vacancy actor is
    a configuration error, not a licence to show demo vacancies as search results.
    Real mode scrapes and reads back the fixed ACTOR_WINDOW (15), because VACANCY_MAX_RESULTS
    (5) is now the budget of NEW vacancies the endpoint may create, not the size of the
    listing the actor walks - a repeat search has to look past the rows already saved.
    The offline pool keeps the old min(max_results, 5) sizing.
    """
    limit = min(cap_results(max_results), VACANCY_MAX_RESULTS)
    if settings.use_stubs:
        if _fail_simulated("STUB_FAIL_APIFY"):
            raise ServiceError("Apify недоступний (імітація збою STUB_FAIL_APIFY)")
        return await asyncio.to_thread(_stub_search_vacancies, query, limit)
    if not settings.apify_vacancy_actor.strip():
        raise ServiceError("Не налаштовано APIFY_VACANCY_ACTOR для пошуку вакансій")
    if not settings.apify_token.strip():
        raise ServiceError("Не налаштовано APIFY_TOKEN (Apify-API) для пошуку вакансій")
    # Field names follow the vacancy actor's published input schema:
    # query:string, maxResults:integer, includeDetails:boolean.
    run_input = {"query": query, "maxResults": ACTOR_WINDOW, "includeDetails": True}
    run_input.update(settings.apify_vacancy_input)
    _clamp_actor_limit(run_input)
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
            # Read back exactly the window that was sent, so the dataset limit can never
            # become the place where a widened listing silently shrinks again.
            limit=actor_window(run_input),
            timeout=timedelta(seconds=60),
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
