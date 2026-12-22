"""Local PDF/DOCX text extraction with the existing document mapping contract.

PDF text layers and DOCX content are read locally using PyMuPDF and python-docx,
without Azure services or OCR. Field mapping remains regex-based.
"""

from __future__ import annotations

import asyncio
import io
import re
import zipfile
from typing import Any

import pymupdf
from docx import Document

MAX_PDF_TEXT_BYTES = 5 * 1024 * 1024


class ServiceError(Exception):
    """Readable, catchable error for document or external-service failures."""


# Skill vocabulary used by the text mapper and by all stubs, so that stub
# data, DB records and LLM comparisons stay mutually consistent.
SKILL_VOCAB = [
    "python", "django", "fastapi", "flask", "java", "kotlin", "javascript",
    "typescript", "react", "vue", "angular", "node.js", "sql", "postgresql",
    "mysql", "mongodb", "redis", "docker", "kubernetes", "aws", "azure", "gcp",
    "git", "linux", "ci/cd", "rest api", "graphql", "excel", "vba", "1c",
    "qa", "testing", "selenium", "playwright", "figma", "ux", "seo",
    "machine learning", "pandas", "numpy", "c++", "c#", ".net", "php", "laravel",
]

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"\+?380\s?\d{2}[\s?-]?\d{3}[\s?-]?\d{2}[\s?-]?\d{2}|\+?\d{2}[\s-]?\(?\d{3}\)?[\s-]?\d{3}[\s-]?\d{4}")


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------

async def analyze_resume(content: bytes, filename: str) -> dict[str, Any]:
    """Extract candidate fields from a resume file (PDF or CV text source).

    Returns: {full_name, email, phone, skills: [str], experience_years: int|None, text}
    """
    result = await analyze_document(content, kind="resume", filename=filename)
    return map_resume_result(result)


async def analyze_vacancy(content: bytes, filename: str) -> dict[str, Any]:
    """Extract vacancy fields from a job-description file (PDF/DOCX).

    Returns: {title, description, required_skills: [str], text}
    """
    result = await analyze_document(content, kind="vacancy", filename=filename)
    return map_vacancy_result(result)


async def analyze_document(content: bytes, kind: str, filename: str) -> dict[str, Any]:
    """Return real local text in the existing AnalyzeResult-compatible shape."""
    text = await asyncio.to_thread(extract_text, content, filename)
    return {"content": text, "documents": []}


def extract_text(content: bytes, filename: str) -> str:
    """Read a PDF text layer or DOCX paragraphs/tables without external calls."""
    lower = (filename or "").lower()
    try:
        if content.startswith(b"%PDF-") or lower.endswith(".pdf"):
            if not content.startswith(b"%PDF-"):
                raise ServiceError("Файл не є PDF")
            with pymupdf.open(stream=content, filetype="pdf") as document:
                if document.needs_pass:
                    raise ServiceError("PDF захищено паролем, його неможливо прочитати")
                parts = []
                text_bytes = 0
                for page in document:
                    chunk = page.get_text("text", sort=True)
                    text_bytes += len(chunk.encode("utf-8")) + (1 if parts else 0)
                    if text_bytes > MAX_PDF_TEXT_BYTES:
                        raise ServiceError("Видобутий текст PDF перевищує допустимий ліміт 5 МіБ")
                    parts.append(chunk)
                text = "\n".join(parts)
        elif content.startswith(b"PK") or lower.endswith(".docx"):
            with zipfile.ZipFile(io.BytesIO(content)) as archive:
                entries = archive.infolist()
                if sum(info.filename == "word/document.xml" for info in entries) != 1:
                    raise ServiceError("У DOCX має бути рівно один файл word/document.xml")
                # python-docx loads package parts: bound expansion before opening it.
                if sum(info.file_size for info in entries) > 50 * 1024 * 1024:
                    raise ServiceError("Розпакований DOCX перевищує 50 МіБ")
                if any(info.flag_bits & 1 for info in entries):
                    raise ServiceError("Зашифрований DOCX не підтримується")
            document = Document(io.BytesIO(content))
            parts = [paragraph.text for paragraph in document.paragraphs]
            parts.extend("\t".join(cell.text for cell in row.cells)
                         for table in document.tables for row in table.rows)
            text = "\n".join(parts)
        else:
            raise ServiceError("Непідтримуваний формат документа. Дозволено PDF і DOCX")
    except ServiceError:
        raise
    except Exception as exc:
        raise ServiceError("Не вдалося прочитати документ: файл пошкоджено або він має неправильний формат") from exc
    text = text.strip()
    if not text:
        raise ServiceError("У документі немає тексту, придатного для читання. Для PDF потрібен текстовий шар; скани без OCR не підтримуються")
    return text


# --------------------------------------------------------------------------
# Mappers (shared by stub and real API responses)
# --------------------------------------------------------------------------

def map_resume_result(result: dict[str, Any]) -> dict[str, Any]:
    """AnalyzeResult -> candidate fields. Works for real and stub payloads."""
    text = result.get("content") or ""
    fields = {}
    for doc in result.get("documents") or []:
        if doc.get("docType") == "resume.document" or doc.get("fields"):
            fields = doc.get("fields") or {}
            break

    first = _str_field(fields.get("FirstName"))
    last = _str_field(fields.get("LastName"))
    full_name = " ".join(p for p in (first, last) if p) or _guess_name_from_text(text)

    skill_field = fields.get("Skill") or {}
    skills: list[str] = []
    for item in skill_field.get("valueArray") or []:
        s = (item.get("valueString") or item.get("content") or "").strip().lower()
        if s:
            skills.append(s)
    if not skills:
        skills = extract_skills(skill_field.get("content") or text)

    years: int | None = None
    work = fields.get("WorkExperience") or {}
    for group in work.get("valueArray") or []:
        f = ((group.get("valueGroup") or {}).get("fields") or {}).get("TotalYears") or {}
        if isinstance(f.get("valueInteger"), int):
            years = f["valueInteger"]
            break
    if years is None:
        years = _guess_experience_years(text)

    return {
        "full_name": full_name or None,
        "email": _str_field(fields.get("EmailAddress")) or _first_match(_EMAIL_RE, text),
        "phone": _str_field(fields.get("PhoneNumber")) or _first_match(_PHONE_RE, text),
        "skills": skills,
        "experience_years": years,
        "text": text,
    }


def map_vacancy_result(result: dict[str, Any]) -> dict[str, Any]:
    """AnalyzeResult (prebuilt-layout) -> vacancy fields."""
    text = result.get("content") or ""
    paragraphs = result.get("paragraphs") or []
    title = None
    for p in paragraphs:
        if p.get("role") == "title" and p.get("content"):
            title = p["content"].strip()
            break
    if not title:
        first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "Вакансія")
        title = first_line[:200]
    return {
        "title": title,
        "description": text.strip() or None,
        "required_skills": extract_skills(text),
    }


def extract_skills(text: str) -> list[str]:
    """Find known skills in free text (case-insensitive, word-ish match)."""
    if not text:
        return []
    low = text.lower()
    found = []
    for skill in SKILL_VOCAB:
        if re.search(rf"(?<![a-z0-9+#.]){re.escape(skill)}(?![a-z0-9+#])", low):
            found.append(skill)
    return sorted(set(found))


def _str_field(field: Any) -> str:
    if isinstance(field, dict):
        return (field.get("valueString") or field.get("content") or "").strip()
    return str(field or "").strip()


def _first_match(pattern: re.Pattern, text: str) -> str | None:
    m = pattern.search(text or "")
    return m.group(0).strip() if m else None


def _guess_name_from_text(text: str) -> str | None:
    """First non-empty short line that looks like a personal name."""
    for line in (text or "").splitlines():
        line = line.strip()
        if not line or len(line) > 60:
            continue
        if re.fullmatch(r"[А-Яа-яЁёA-Za-z'’\-\. ]{3,60}", line) and not line.lower().startswith(
            ("email", "phone", "skills", "http")
        ):
            # Prefer 2-3 capitalized words (name + surname pattern).
            words = line.split()
            if 2 <= len(words) <= 3 and all(w[0].isupper() for w in words if w):
                return line
    return None


def _guess_experience_years(text: str) -> int | None:
    m = re.search(r"(\d{1,2})\+?\s*(?:years|років|лет|y/o)", (text or ""), re.IGNORECASE)
    if m:
        value = int(m.group(1))
        if 0 <= value <= 60:
            return value
    return None
