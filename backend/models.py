"""Pydantic schemas for API request/response validation."""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator


class Candidate(BaseModel):
    id: int
    full_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    skills: list[str] = Field(default_factory=list)
    experience_years: Optional[int] = None
    resume_file_url: Optional[str] = None
    resume_file_hash: Optional[str] = None
    resume_text: Optional[str] = None
    external_id: Optional[str] = None
    content_hash: Optional[str] = None
    source_url: Optional[str] = None
    city_name: Optional[str] = None
    salary_expected: Optional[int] = None
    salary_currency: Optional[str] = None
    photo_url: Optional[str] = None
    birth_date: Optional[date] = None
    source: str
    status: str
    is_favorite: bool = False
    rejected_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


class StatsResult(BaseModel):
    found: int = Field(ge=0)
    accepted: int = Field(ge=0)
    rejected: int = Field(ge=0)
    favorites: int = Field(ge=0)


class CandidatesResult(BaseModel):
    candidates: list[Candidate] = Field(default_factory=list)


class CandidateStatusUpdate(BaseModel):
    status: Literal["accepted", "rejected"]


class CandidateFavoriteUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    is_favorite: StrictBool


class Vacancy(BaseModel):
    id: int
    title: str
    description: Optional[str] = None
    required_skills: list[str] = Field(default_factory=list)
    vacancy_file_url: Optional[str] = None
    vacancy_file_hash: Optional[str] = None
    source: str
    created_at: Optional[datetime] = None
    # Search results (source="api") only; uploads leave these NULL.
    external_id: Optional[str] = None
    source_url: Optional[str] = None
    company: Optional[str] = None
    city_name: Optional[str] = None


class VacanciesResult(BaseModel):
    vacancies: list[Vacancy] = Field(default_factory=list)


class Screening(BaseModel):
    id: int
    candidate_id: int
    original_candidate_id: Optional[int] = None
    vacancy_id: Optional[int] = None
    match_score: Optional[int] = None
    ai_summary: Optional[str] = None
    matched: Optional[list[str]] = None
    missing: Optional[list[str]] = None
    match_percent: Optional[int] = Field(None, ge=0, le=100)
    required_total: Optional[int] = Field(None, ge=0)
    created_at: Optional[datetime] = None


class ScreeningPairResult(BaseModel):
    screening: Screening
    reused: bool

    @field_validator("screening")
    @classmethod
    def valid_resume_pair(cls, screening: Screening) -> Screening:
        if (screening.original_candidate_id is None or screening.vacancy_id is not None
                or screening.match_score is None or not 0 <= screening.match_score <= 100
                or not isinstance(screening.ai_summary, str) or not screening.ai_summary.strip()
                or not isinstance(screening.matched, list) or not isinstance(screening.missing, list)
                or not isinstance(screening.required_total, int)):
            raise ValueError("Некоректний результат порівняння резюме")
        return screening


class ScreeningVacancyPairResult(BaseModel):
    screening: Screening
    reused: bool

    @field_validator("screening")
    @classmethod
    def valid_vacancy_pair(cls, screening: Screening) -> Screening:
        if (screening.vacancy_id is None or screening.original_candidate_id is not None
                or screening.match_score is None or not 0 <= screening.match_score <= 100
                or not isinstance(screening.ai_summary, str) or not screening.ai_summary.strip()
                or not isinstance(screening.matched, list) or not isinstance(screening.missing, list)
                or not isinstance(screening.required_total, int)):
            raise ValueError("Некоректний результат порівняння резюме з вакансією")
        return screening


class QueuedCandidate(BaseModel):
    """Candidate card for the accept/reject queue."""

    candidate: Candidate
    match_score: Optional[int] = None
    ai_summary: Optional[str] = None
    matched: list[str] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    match_percent: Optional[int] = Field(None, ge=0, le=100)
    required_total: int = Field(ge=0)
    # True when this row already existed before the search run (it was re-queued,
    # not created), so the UI can tell "found again" apart from "new candidate".
    already_saved: bool = False


class ResumeUploadResult(BaseModel):
    candidate: Candidate
    message: str = "Резюме успішно завантажено"


class SearchResumeIssue(BaseModel):
    external_id: str | None = None
    detail: str


class SearchResumesResult(BaseModel):
    source_candidate_id: int
    # How many actor items this run actually processed: it walks the delivery window in
    # actor order and stops once max_results NEW ones exist. Always exactly
    # created + skipped + failed, so "Знайдено N · нових M" stays honest.
    found: int = Field(default=0, ge=0)
    created: list[Candidate] = Field(default_factory=list)
    skipped: list[SearchResumeIssue] = Field(default_factory=list)
    failed: list[SearchResumeIssue] = Field(default_factory=list)
    message: str = "Пошук резюме завершено"


class VacancyUploadResult(BaseModel):
    vacancy: Vacancy
    queue: list[QueuedCandidate] = Field(default_factory=list)
    # Candidate ids where the LLM comparison failed (partial-failure policy).
    failed_candidate_ids: list[int] = Field(default_factory=list)
    message: str = "Вакансію успішно завантажено"


class VacancyResumeSearchResult(VacancyUploadResult):
    failed: list[SearchResumeIssue] = Field(default_factory=list)
    # Actor items processed by this run; queue entries say separately whether they
    # are new. VacancyUploadResult (plain upload) intentionally has no such field.
    found: int = Field(default=0, ge=0)
    # How many processed items already existed in the database before this run. The queue
    # only carries pending, non-duplicate rows, so this can be larger than the number of
    # already_saved=True entries.
    known: int = Field(default=0, ge=0)


class SearchVacanciesResult(BaseModel):
    found: int = Field(default=0, ge=0)
    created: list[Vacancy] = Field(default_factory=list)
    skipped: list[SearchResumeIssue] = Field(default_factory=list)
    failed: list[SearchResumeIssue] = Field(default_factory=list)
    message: str = "Пошук вакансій завершено"


class UserOut(BaseModel):
    id: int
    email: str
    role: str
    avatar_url: Optional[str] = None


class AuthLogin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254, strict=True)
    password: str = Field(min_length=1, max_length=1024, strict=True, repr=False)

    @field_validator("email")
    @classmethod
    def valid_email(cls, value: str) -> str:
        value = value.strip().lower()
        if not re.fullmatch(r"[^\s@]+@[^\s@.]+(?:\.[^\s@.]+)+", value):
            raise ValueError("Некоректна електронна адреса")
        return value


class AuthRegister(AuthLogin):
    password: str = Field(min_length=8, max_length=1024, strict=True, repr=False)


class ErrorResponse(BaseModel):
    error: str
    detail: Optional[str] = None
