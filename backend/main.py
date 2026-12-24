import hashlib
import hmac
import io
import logging
import secrets
import lzma
import re
import sys
import zipfile
import zlib
from xml.parsers import expat
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

import asyncpg
from fastapi import Cookie, Depends, FastAPI, HTTPException, Path as PathParam, Query, Request, Response, UploadFile
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BeforeValidator, ValidationError
from starlette.concurrency import run_in_threadpool

import database
from config import settings
from models import (
    AuthLogin, AuthRegister, Candidate, CandidateFavoriteUpdate, CandidatesResult, CandidateStatusUpdate, QueuedCandidate, ResumeUploadResult,
    ScreeningPairResult, ScreeningVacancyPairResult, SearchResumeIssue, SearchResumesResult,
    SearchVacanciesResult, StatsResult, UserOut,
    VacanciesResult, Vacancy, VacancyResumeSearchResult, VacancyUploadResult,
)
from services import ai_service, document_extraction, file_utils, scraper

logger = logging.getLogger(__name__)
MAX_RESUME_BYTES = 10 * 1024 * 1024
DUPLICATE_RESUME = "Резюме вже було завантажено"
DUPLICATE_VACANCY = "Вакансію вже було завантажено"
NO_FILE_NO_TEXT = "У знайденому резюме немає файлу і немає тексту"


def _log_search_failure(
    reason: str, reasons: dict[str, int], *, exc_info: bool = False, kind: str = "resume",
) -> None:
    reasons[reason] = reasons.get(reason, 0) + 1
    error_info = None
    if exc_info:
        error_type, _, traceback = sys.exc_info()
        if error_type is not None:
            # Preserve the failure location/type, never provider messages or chained secrets.
            error_info = (RuntimeError, RuntimeError(error_type.__name__), traceback)
    logger.warning("%s search reason=%s", kind, reason, exc_info=error_info)


def _log_stub_mode_warning() -> None:
    """Startup banner when USE_STUBS is on, so demo data is never mistaken for real output.

    Variable names only: no key values, actor ids, tokens or DSNs are logged.
    """
    if not settings.use_stubs:
        return
    logger.warning("USE_STUBS is enabled: Apify and LLM calls are served by local stubs, so "
                   "search results and comparisons are demo data, not real provider output")
    logger.warning("Production needs USE_STUBS=false plus APIFY_TOKEN, APIFY_CV_ACTOR, "
                   "APIFY_VACANCY_ACTOR and LLM_API_KEY (names are logged, values never)")
    logger.warning("stub mode affects /api/resumes/{id}/similar-search, /api/vacancies/search "
                   "and every comparison endpoint")


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        await database.init_pool()
        await database.init_tables()
        await database.ensure_user(settings.demo_user_email)
        _log_stub_mode_warning()
        yield
    finally:
        await database.close_pool()


app = FastAPI(lifespan=lifespan)
# Split hosting (cloud frontend and backend on different origins) needs CORS for
# the configured origins only; credentials are on, so no wildcard is allowed.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH"],
    allow_headers=["Accept", "Content-Type"],
)


@app.exception_handler(HTTPException)
async def data_http_error(request: Request, exc: HTTPException) -> Response:
    if exc.status_code == 401 and exc.detail == "Не авторизовано":
        return JSONResponse({"error": "Не авторизовано"}, status_code=401, headers={"Cache-Control": "no-store"})
    return await http_exception_handler(request, exc)


async def require_user(session: Annotated[str | None, Cookie()] = None) -> UserOut:
    try:
        token_hash = _session_hash(session)
        row = await database.get_session_user(token_hash) if token_hash is not None else None
        if row is None:
            raise HTTPException(401, "Не авторизовано")
        return UserOut.model_validate(row)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError) as exc:
        raise HTTPException(500, "Не вдалося отримати дані користувача") from exc


AuthenticatedUser = Annotated[UserOut, Depends(require_user)]


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/resumes/upload", status_code=201, response_model=ResumeUploadResult)
async def upload_resume(file: UploadFile, user: AuthenticatedUser) -> ResumeUploadResult:
    user_id = user.id
    filename = file.filename or ""
    try:
        extension = file_utils.validate_extension(filename, file_utils.ALLOWED_RESUME_EXT)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    try:
        content = await file.read(MAX_RESUME_BYTES + 1)
    except OSError as exc:
        raise HTTPException(500, "Не вдалося прочитати файл резюме") from exc
    if len(content) > MAX_RESUME_BYTES:
        raise HTTPException(413, "Розмір резюме перевищує 10 МіБ")
    if not content:
        raise HTTPException(400, "Файл резюме порожній")
    if extension == ".pdf" and not content.startswith(b"%PDF-"):
        raise HTTPException(400, "Файл резюме не є PDF")
    if extension == ".docx":
        try:
            await run_in_threadpool(_validate_docx, content)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    file_hash = file_utils.sha256_hex(content)
    saved_path: str | None = None
    committed = False
    try:
        async with database.candidate_connection() as conn:
            async with database.resume_upload_transaction(conn, file_hash, user_id):
                if await database.resume_hash_exists(file_hash, user_id, connection=conn):
                    raise HTTPException(409, DUPLICATE_RESUME)
                try:
                    extracted = await document_extraction.analyze_resume(content, filename)
                except document_extraction.ServiceError as exc:
                    raise HTTPException(400, str(exc)) from exc
                text = extracted.get("text")
                if not isinstance(text, str) or not text.strip():
                    raise HTTPException(400, "У резюме немає тексту, придатного для читання")

                saved_path = await run_in_threadpool(file_utils.save_upload, content, filename, file_hash)
                candidate = await database.insert_candidate(
                    user_id=user_id,
                    full_name=extracted.get("full_name"),
                    email=extracted.get("email"),
                    phone=extracted.get("phone"),
                    skills=extracted.get("skills", []),
                    experience_years=extracted.get("experience_years"),
                    resume_file_url=saved_path,
                    resume_file_hash=file_hash,
                    resume_text=text,
                    connection=conn,
                )
                if candidate is None:
                    raise HTTPException(409, DUPLICATE_RESUME)
                result = ResumeUploadResult(candidate=candidate)
            committed = True
        return result
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValidationError) as exc:
        raise HTTPException(500, "Не вдалося зберегти резюме") from exc
    finally:
        if not committed and saved_path is not None:
            try:
                await run_in_threadpool(Path(saved_path).unlink, missing_ok=True)
            except OSError:
                logger.error("Could not remove the file from a failed resume upload")


async def _persist_found_resume(
    content: bytes | None, filename: str, user_id: int, *, item: dict | None = None,
) -> Candidate | None:
    metadata = scraper.normalize_resume_metadata(item)
    if content is None and (not scraper.can_save_without_file(item) or metadata["external_id"] is None):
        raise document_extraction.ServiceError("Некоректні дані резюме без файлу")
    file_hash = file_utils.sha256_hex(content) if content is not None else None
    saved_path: str | None = None
    committed = False
    result: Candidate | None = None
    try:
        async with database.candidate_connection() as conn:
            async with database.resume_upload_transaction(conn, file_hash or f"api:{metadata['external_id']}", user_id):
                if (metadata["external_id"] is not None and await database.external_id_exists(
                    user_id, "api", metadata["external_id"], connection=conn,
                )):
                    return None
                if file_hash is not None and await database.resume_hash_exists(file_hash, user_id, connection=conn):
                    return None
                # shortcut: different external ids can race; strict parallel dedup needs a unique content-hash index.
                if content is None and await database.content_hash_exists(user_id, metadata["content_hash"], connection=conn):
                    return None
                extracted = (scraper.fileless_resume_profile(item) if content is None
                             else await document_extraction.analyze_resume(content, filename))
                if not isinstance(extracted, dict):
                    raise document_extraction.ServiceError("Некоректний результат видобування тексту")
                text = extracted.get("text")
                if not isinstance(text, str) or not text.strip():
                    raise document_extraction.ServiceError("У резюме немає тексту, придатного для читання")
                if content is not None:
                    saved_path = await run_in_threadpool(file_utils.save_upload, content, filename, file_hash)
                candidate = await database.insert_candidate(
                    user_id=user_id,
                    full_name=extracted.get("full_name"),
                    email=extracted.get("email"),
                    phone=extracted.get("phone"),
                    skills=extracted.get("skills", []),
                    experience_years=extracted.get("experience_years"),
                    resume_file_url=saved_path,
                    resume_file_hash=file_hash,
                    resume_text=text,
                    source="api",
                    **metadata,
                    connection=conn,
                )
                if candidate is None:
                    return None
                result = Candidate.model_validate(candidate)
            committed = True
        return result
    except asyncpg.UniqueViolationError as exc:
        # Catch outside the transaction: rollback completes before duplicate handling.
        if exc.constraint_name == "idx_candidates_user_source_external":
            return None
        raise
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
        if committed:
            # A pool-release error cannot undo an already committed candidate.
            logger.error("Connection release failed after saving a found resume")
            return result
        raise
    finally:
        if not committed and saved_path is not None:
            try:
                await run_in_threadpool(Path(saved_path).unlink, missing_ok=True)
            except OSError:
                logger.error("Could not remove the file from a failed resume search")


def _require_resume_actor() -> None:
    if not settings.use_stubs:
        if not settings.apify_cv_actor.strip():
            raise HTTPException(502, "Не налаштовано APIFY_CV_ACTOR (SCRAPER-ID) для пошуку резюме")
        if not settings.apify_token.strip():
            raise HTTPException(502, "Не налаштовано APIFY_TOKEN (Apify-API) для пошуку резюме")


@app.post("/api/resumes/{candidate_id}/similar-search", response_model=SearchResumesResult)
async def search_similar_resumes(
    candidate_id: Annotated[int, PathParam(gt=0)],
    user: AuthenticatedUser,
    max_results: Annotated[int, Query(ge=1, le=10)] = 5,
) -> SearchResumesResult:
    _require_resume_actor()
    try:
        source = await database.get_candidate(candidate_id, user.id)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError) as exc:
        raise HTTPException(500, "Не вдалося отримати вихідне резюме") from exc
    if source is None:
        raise HTTPException(404, "Вихідне резюме не знайдено")
    stored_skills = source.get("skills")
    skills = list(dict.fromkeys(
        skill.strip().lower() for skill in (stored_skills if isinstance(stored_skills, list) else [])
        if isinstance(skill, str) and skill.strip()
    ))
    if not skills:
        text = source.get("resume_text")
        skills = document_extraction.extract_skills(text if isinstance(text, str) else "")
    if not skills:
        raise HTTPException(400, "У вихідному резюме немає навичок для пошуку")
    try:
        items = await scraper.search_resumes(skills, max_results=max_results, title=source.get("resume_text"))
    except (document_extraction.ServiceError, OSError, TimeoutError, TypeError, ValueError) as exc:
        raise HTTPException(502, "Не вдалося виконати пошук резюме через Apify") from exc
    if not isinstance(items, list):
        raise HTTPException(502, "Apify повернув некоректний результат пошуку")

    # The actor answers with a delivery window, not a result page: every item is handled in
    # actor order until max_results NEW resumes exist, so already-saved rows are stepped
    # over instead of ending the run. Items past the stop point are neither handled nor counted.
    result = SearchResumesResult(source_candidate_id=candidate_id)
    reasons: dict[str, int] = {}
    for item in items:
        if len(result.created) >= max_results:
            break
        external_id = scraper.resume_external_id(item)
        if not settings.use_stubs and external_id is None:
            _log_search_failure("bad_item", reasons)
            result.failed.append(SearchResumeIssue(detail="Некоректні дані знайденого резюме"))
            continue
        if not settings.use_stubs and not scraper.build_resume_text(item):
            _log_search_failure("no_file_no_text", reasons)
            result.failed.append(SearchResumeIssue(external_id=external_id, detail=NO_FILE_NO_TEXT))
            continue
        file_id = external_id if external_id and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", external_id) else "resume"
        content = None
        if not scraper.can_save_without_file(item):
            try:
                content = await scraper.get_resume_file(item)
            except (document_extraction.ServiceError, OSError, TimeoutError, TypeError, ValueError):
                _log_search_failure("file_unavailable", reasons, exc_info=True)
                result.failed.append(SearchResumeIssue(external_id=external_id, detail="Не вдалося отримати файл резюме"))
                continue
            if not isinstance(content, bytes) or not content or len(content) > MAX_RESUME_BYTES or not content.startswith(b"%PDF-"):
                _log_search_failure("bad_pdf", reasons)
                result.failed.append(SearchResumeIssue(external_id=external_id, detail="Некоректний PDF або розмір файлу перевищує 10 МіБ"))
                continue
        try:
            candidate = await _persist_found_resume(content, f"found-{file_id}.pdf", user.id, item=item)
        except document_extraction.ServiceError:
            _log_search_failure("extract_failed", reasons, exc_info=True)
            result.failed.append(SearchResumeIssue(external_id=external_id, detail="Не вдалося видобути текст резюме"))
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError):
            _log_search_failure("save_failed", reasons, exc_info=True)
            result.failed.append(SearchResumeIssue(external_id=external_id, detail="Не вдалося зберегти знайдене резюме"))
        else:
            if candidate is None:
                result.skipped.append(SearchResumeIssue(external_id=external_id, detail=DUPLICATE_RESUME))
            else:
                result.created.append(candidate)

    # Every handled item lands in exactly one bucket, so this sum is the number of items the
    # run really processed - never the size of the actor window it was given.
    result.found = len(result.created) + len(result.skipped) + len(result.failed)

    if not items:
        result.message = "Схожих резюме не знайдено"
    elif result.failed:
        result.message = ("Пошук завершено частково: деякі резюме не вдалося обробити"
                          if result.created or result.skipped else "Не вдалося обробити знайдені резюме")
    elif not result.created:
        result.message = "Усі знайдені резюме вже збережені"
    else:
        result.message = "Пошук завершено, знайдені резюме збережено"
    logger.info("resume search saved=%d dup=%d failed=%d reasons=%s",
                len(result.created), len(result.skipped), len(result.failed), reasons)
    return result


def _comparison_details(candidate_skills, required_skills, llm_matched=None) -> dict:
    """Backend-computed structured result; the model score is never a percentage source."""
    det = ai_service.compute_match(candidate_skills, required_skills, llm_matched)
    return {
        "matched": det["matched"],
        "missing": det["missing"],
        "match_percent": det["percent"],
        "required_total": det["required_total"],
    }


def _with_structured_details(screening: dict, candidate_skills, required_skills) -> dict:
    """Return the screening with matched/missing/match_percent/required_total filled in.

    Rows saved before the structured-result columns existed (both lists NULL)
    are computed in this API layer only: no LLM call and no DB rewrite.
    """
    if (isinstance(screening.get("matched"), list) and isinstance(screening.get("missing"), list)
            and type(screening.get("required_total")) is int):
        return screening
    llm_matched = screening.get("matched") if isinstance(screening.get("matched"), list) else None
    return {**screening, **_comparison_details(candidate_skills, required_skills, llm_matched)}


@app.post("/api/resumes/{source_id}/compare/{target_id}", response_model=ScreeningPairResult)
async def compare_resumes(
    source_id: Annotated[int, PathParam(gt=0)],
    target_id: Annotated[int, PathParam(gt=0)],
    user: AuthenticatedUser,
) -> ScreeningPairResult:
    if not settings.use_stubs and not settings.llm_api_key.strip():
        raise HTTPException(502, "Не налаштовано LLM_API_KEY (LLM-API) для порівняння")
    try:
        source = await database.get_candidate(source_id, user.id)
        target = await database.get_candidate(target_id, user.id)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError) as exc:
        raise HTTPException(500, "Не вдалося отримати резюме для порівняння") from exc
    if source is None or target is None:
        raise HTTPException(404, "Резюме для порівняння не знайдено")
    if source_id == target_id:
        raise HTTPException(400, "Для порівняння потрібні два різні резюме")
    if any(not isinstance(row.get("resume_text"), str) or not row["resume_text"].strip() for row in (source, target)):
        raise HTTPException(400, "Для обох резюме має бути збережено непорожній текст")
    try:
        existing = await database.get_screening_pair(source_id, target_id, user.id)
        if existing is not None:
            screening = _with_structured_details(existing, target.get("skills"), source.get("skills"))
            return ScreeningPairResult(screening=screening, reused=True)
        cached = (await database.get_screening_pair_by_content_hash(source_id, target_id, user.id)
                  if source.get("content_hash") or target.get("content_hash") else None)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError) as exc:
        raise HTTPException(500, "Не вдалося отримати збережене порівняння") from exc

    try:
        # source is the uploaded reference resume: its skills are the REQUIREMENTS,
        # target is the evaluated candidate (compare_profiles candidate-first order).
        comparison = cached if cached is not None else await ai_service.compare_profiles(target, source, "резюме vs резюме")
        if not isinstance(comparison, dict):
            raise document_extraction.ServiceError("Некоректний результат порівняння")
        score, summary = comparison.get("match_score"), comparison.get("ai_summary")
        if (type(score) is not int or not 0 <= score <= 100
                or not isinstance(summary, str) or not summary.strip()):
            raise document_extraction.ServiceError("Некоректний результат порівняння")
        details = _comparison_details(target.get("skills"), source.get("skills"), comparison.get("matched"))
    except document_extraction.ServiceError as exc:
        raise HTTPException(502, "Не вдалося порівняти резюме через LLM") from exc

    try:
        # LLM runs outside this short transaction; validate the returned row before commit.
        async with database.candidate_connection() as conn:
            async with conn.transaction(isolation="read_committed"):
                screening, reused = await database.insert_screening_pair(
                    source_id, target_id, score, summary, user.id,
                    matched=details["matched"], missing=details["missing"],
                    match_percent=details["match_percent"], required_total=details["required_total"],
                    connection=conn,
                )
                screening = _with_structured_details(screening, target.get("skills"), source.get("skills"))
                result = ScreeningPairResult(screening=screening, reused=reused or cached is not None)
        return result
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError) as exc:
        raise HTTPException(500, "Не вдалося зберегти порівняння резюме") from exc


@app.post("/api/resumes/{candidate_id}/compare-vacancy/{vacancy_id}", response_model=ScreeningVacancyPairResult)
async def compare_resume_vacancy(
    candidate_id: Annotated[int, PathParam(gt=0)],
    vacancy_id: Annotated[int, PathParam(gt=0)],
    user: AuthenticatedUser,
) -> ScreeningVacancyPairResult:
    if not settings.use_stubs and not settings.llm_api_key.strip():
        raise HTTPException(502, "Не налаштовано LLM_API_KEY (LLM-API) для порівняння")
    try:
        candidate = await database.get_candidate(candidate_id, user.id)
        vacancy = await database.get_vacancy(vacancy_id, user.id)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError) as exc:
        raise HTTPException(500, "Не вдалося отримати резюме та вакансію для порівняння") from exc
    if candidate is None or vacancy is None:
        raise HTTPException(404, "Резюме або вакансію для порівняння не знайдено")
    return await _compare_saved_resume_vacancy(candidate, vacancy, user.id)


async def _compare_saved_resume_vacancy(candidate: dict, vacancy: dict, user_id: int) -> ScreeningVacancyPairResult:
    if not settings.use_stubs and not settings.llm_api_key.strip():
        raise HTTPException(502, "Не налаштовано LLM_API_KEY (LLM-API) для порівняння")
    candidate_id, vacancy_id = candidate["id"], vacancy["id"]
    if (not isinstance(candidate.get("resume_text"), str) or not candidate["resume_text"].strip()
            or not isinstance(vacancy.get("description"), str) or not vacancy["description"].strip()):
        raise HTTPException(400, "Для резюме та вакансії має бути збережено непорожній текст")
    required_skills = vacancy.get("required_skills")
    try:
        existing = await database.get_screening_vacancy_pair(candidate_id, vacancy_id, user_id)
        if existing is not None:
            screening = _with_structured_details(existing, candidate.get("skills"), required_skills)
            return ScreeningVacancyPairResult(screening=screening, reused=True)
        cached = (await database.get_screening_vacancy_by_content_hash(candidate_id, vacancy_id, user_id)
                  if candidate.get("content_hash") else None)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError) as exc:
        raise HTTPException(500, "Не вдалося отримати збережене порівняння") from exc

    try:
        vacancy_profile = {**vacancy, "resume_text": vacancy["description"]}
        comparison = cached if cached is not None else await ai_service.compare_profiles(candidate, vacancy_profile, "резюме vs вакансія")
        if not isinstance(comparison, dict):
            raise document_extraction.ServiceError("Некоректний результат порівняння")
        score, summary = comparison.get("match_score"), comparison.get("ai_summary")
        if (type(score) is not int or not 0 <= score <= 100
                or not isinstance(summary, str) or not summary.strip()):
            raise document_extraction.ServiceError("Некоректний результат порівняння")
        details = _comparison_details(candidate.get("skills"), required_skills, comparison.get("matched"))
    except document_extraction.ServiceError as exc:
        raise HTTPException(502, "Не вдалося порівняти резюме з вакансією через LLM") from exc

    try:
        # Compute outside the transaction; validate the stored result before commit.
        async with database.candidate_connection() as conn:
            async with conn.transaction(isolation="read_committed"):
                screening, reused = await database.insert_screening_vacancy_pair(
                    candidate_id, vacancy_id, score, summary, user_id,
                    matched=details["matched"], missing=details["missing"],
                    match_percent=details["match_percent"], required_total=details["required_total"],
                    connection=conn,
                )
                screening = _with_structured_details(screening, candidate.get("skills"), required_skills)
                result = ScreeningVacancyPairResult(screening=screening, reused=reused or cached is not None)
        return result
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError) as exc:
        raise HTTPException(500, "Не вдалося зберегти порівняння резюме з вакансією") from exc


@app.post("/api/vacancies/{vacancy_id}/resume-search", response_model=VacancyResumeSearchResult)
async def search_resumes_for_vacancy(
    vacancy_id: Annotated[int, PathParam(gt=0)],
    user: AuthenticatedUser,
    max_results: Annotated[int, Query(ge=1, le=10)] = 5,
) -> VacancyResumeSearchResult:
    _require_resume_actor()
    if not settings.use_stubs and not settings.llm_api_key.strip():
        raise HTTPException(502, "Не налаштовано LLM_API_KEY (LLM-API) для порівняння")
    try:
        vacancy = await database.get_vacancy(vacancy_id, user.id)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError) as exc:
        raise HTTPException(500, "Не вдалося отримати вакансію для пошуку") from exc
    if vacancy is None:
        raise HTTPException(404, "Вакансію не знайдено")
    text = vacancy.get("description")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(400, "Для вакансії має бути збережено непорожній текст")
    stored_skills = vacancy.get("required_skills")
    skills = list(dict.fromkeys(
        skill.strip().lower() for skill in (stored_skills if isinstance(stored_skills, list) else [])
        if isinstance(skill, str) and skill.strip()
    ))
    if not skills:
        skills = document_extraction.extract_skills(text)
    if not skills:
        raise HTTPException(400, "У вакансії немає навичок для пошуку")
    try:
        result = VacancyResumeSearchResult(vacancy=vacancy)
    except (ValueError, TypeError) as exc:
        raise HTTPException(500, "Не вдалося отримати вакансію для пошуку") from exc
    try:
        items = await scraper.search_resumes(skills, max_results=max_results, title=vacancy.get("title"))
    except (document_extraction.ServiceError, OSError, TimeoutError, TypeError, ValueError) as exc:
        raise HTTPException(502, "Не вдалося виконати пошук резюме через Apify") from exc
    if not isinstance(items, list):
        raise HTTPException(502, "Apify повернув некоректний результат пошуку")

    # The whole delivery window is walked in actor order and the run stops as soon as
    # max_results NEW candidates are queued, so a repeat search keeps looking past the rows
    # this user already saved. found counts only the items handled before that stop point.
    seen_candidates: set[int] = set()
    reasons: dict[str, int] = {}
    saved_count = duplicate_count = 0
    processed_count = known_items = new_queued = 0
    for item in items:
        if new_queued >= max_results:
            break
        processed_count += 1
        external_id = scraper.resume_external_id(item)
        if external_id is None:
            _log_search_failure("bad_item", reasons)
            result.failed.append(SearchResumeIssue(detail="Некоректні дані знайденого резюме"))
            continue
        if not settings.use_stubs and not scraper.build_resume_text(item):
            _log_search_failure("no_file_no_text", reasons)
            result.failed.append(SearchResumeIssue(external_id=external_id, detail=NO_FILE_NO_TEXT))
            continue
        file_id = external_id if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", external_id) else "resume"
        filename = f"found-{file_id}.pdf"
        content = None
        if not scraper.can_save_without_file(item):
            try:
                content = await scraper.get_resume_file(item)
            except (document_extraction.ServiceError, OSError, TimeoutError, TypeError, ValueError):
                _log_search_failure("file_unavailable", reasons, exc_info=True)
                result.failed.append(SearchResumeIssue(external_id=external_id, detail="Не вдалося отримати файл резюме"))
                continue
            if not isinstance(content, bytes) or not content or len(content) > MAX_RESUME_BYTES or not content.startswith(b"%PDF-"):
                _log_search_failure("bad_pdf", reasons)
                result.failed.append(SearchResumeIssue(external_id=external_id, detail="Некоректний PDF або розмір файлу перевищує 10 МіБ"))
                continue
        candidate_id: int | None = None
        try:
            file_hash = file_utils.sha256_hex(content) if content is not None else None
            row = await database.get_candidate_by_external_id(user.id, "api", external_id)
            if row is None and file_hash is not None:
                row = await database.get_candidate_by_hash(file_hash, user.id)
            known = row is not None
            if row is None:
                saved = await _persist_found_resume(content, filename, user.id, item=item)
                saved_count += int(saved is not None)
                duplicate_count += int(saved is None)
                # No row from this call means the transaction hit a duplicate: that
                # candidate was already saved before this run.
                known = saved is None
                row = saved.model_dump() if saved is not None else await database.get_candidate_by_external_id(user.id, "api", external_id)
                if row is None and file_hash is not None:
                    row = await database.get_candidate_by_hash(file_hash, user.id)
            else:
                duplicate_count += 1
            if known:
                # Counted before the queue filters below: an already-saved row can be pending,
                # decided, or hidden behind another external id and still have been known.
                known_items += 1
            if row is None and content is None and await database.content_hash_exists(
                user.id, scraper.normalize_resume_metadata(item)["content_hash"],
            ):
                continue  # A file-less hash duplicate may have a different external id.
            if row is None:
                raise ValueError("Candidate disappeared after duplicate detection")
            if type(row.get("id")) is int and row["id"] > 0:
                candidate_id = row["id"]
                if candidate_id in seen_candidates:
                    continue
                seen_candidates.add(candidate_id)
            candidate = Candidate.model_validate(row)
            if candidate.status != "pending":
                continue
            comparison = await _compare_saved_resume_vacancy(candidate.model_dump(), vacancy, user.id)
            screening = comparison.screening
            result.queue.append(QueuedCandidate(
                candidate=candidate, match_score=screening.match_score,
                ai_summary=screening.ai_summary,
                matched=screening.matched or [], missing=screening.missing or [],
                match_percent=screening.match_percent, required_total=screening.required_total,
                already_saved=known,
            ))
            if not known:
                new_queued += 1
            continue
        except HTTPException as exc:
            # Only the shared comparison helper raises these sanitized API errors.
            _log_search_failure("save_failed" if exc.status_code == 500 else "extract_failed", reasons, exc_info=True)
            detail = exc.detail
        except document_extraction.ServiceError:
            _log_search_failure("extract_failed", reasons, exc_info=True)
            detail = "Не вдалося видобути текст знайденого резюме"
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError):
            _log_search_failure("save_failed", reasons, exc_info=True)
            detail = "Не вдалося зберегти або прочитати знайдене резюме"
        result.failed.append(SearchResumeIssue(external_id=external_id, detail=detail))
        if candidate_id is not None and candidate_id not in result.failed_candidate_ids:
            result.failed_candidate_ids.append(candidate_id)

    # Queue contract: NEW candidates first in actor order (every one of them is inside the
    # budget by construction), then the already-known pending ones in actor order while there
    # is room, and never more than max_results entries.
    fresh = [entry for entry in result.queue if not entry.already_saved]
    result.queue[:] = (fresh + [entry for entry in result.queue if entry.already_saved])[:max_results]
    result.found = processed_count
    result.known = known_items
    new_count = sum(1 for entry in result.queue if not entry.already_saved)
    known_count = len(result.queue) - new_count
    if result.failed:
        result.message = ("Пошук завершено частково: деякі резюме не вдалося обробити"
                          if result.queue else "Не вдалося обробити знайдені резюме")
    elif result.queue:
        result.message = ("Нових кандидатів не знайдено — усі знайдені вже збережені"
                          if not new_count else "Пошук завершено, чергу кандидатів сформовано")
    else:
        result.message = "Резюме не знайдено" if not items else "Немає кандидатів, які очікують на розгляд"
    logger.info("vacancy resume search saved=%d dup=%d failed=%d new=%d known=%d reasons=%s",
                saved_count, duplicate_count, len(result.failed), new_count, known_count, reasons)
    return result


@app.exception_handler(RequestValidationError)
async def auth_validation_error(request: Request, exc: RequestValidationError) -> Response:
    if request.url.path in {"/api/auth/register", "/api/auth/login"}:
        # FastAPI's default validation response includes input, which may contain a password.
        errors = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
        return JSONResponse({"detail": errors}, status_code=422)
    return await request_validation_exception_handler(request, exc)


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${digest.hex()}"


def _verify_password(password: str, encoded: str | None) -> bool:
    salt, expected, valid = bytes(16), bytes(32), False
    if isinstance(encoded, str):
        parts = encoded.split("$")
        if (len(parts) == 6 and parts[:4] == ["scrypt", "16384", "8", "1"]
                and re.fullmatch(r"[0-9a-f]{32}", parts[4])
                and re.fullmatch(r"[0-9a-f]{64}", parts[5])):
            salt, expected, valid = bytes.fromhex(parts[4]), bytes.fromhex(parts[5]), True
    # Unknown email / NULL or invalid hash still pays the same scrypt cost.
    actual = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return hmac.compare_digest(actual, expected) and valid


def _session_hash(token: str | None) -> str | None:
    if token is None or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        return None
    return hashlib.sha256(token.encode()).hexdigest()


def _session_cookie_flags(request: Request) -> tuple[str, bool]:
    """SameSite/Secure for the session cookie, shared by set and delete.

    A cookie is only removed when the deletion attributes match the stored
    cookie, so logout must reuse the exact flags used at login. SameSite=none is
    what makes the session survive split hosting (Vercel frontend + Render
    backend); browsers reject it without Secure, so Secure is forced here.
    """
    samesite = settings.session_cookie_samesite
    return samesite, request.url.scheme == "https" or samesite == "none"


def _set_session_cookie(response: Response, token: str, request: Request) -> None:
    samesite, secure = _session_cookie_flags(request)
    response.set_cookie(
        "session", token, max_age=7 * 24 * 60 * 60, httponly=True,
        samesite=samesite, path="/", secure=secure,
    )
    response.headers["Cache-Control"] = "no-store"


@app.post("/api/auth/register", status_code=201, response_model=UserOut)
async def register_user(change: AuthRegister, request: Request, response: Response) -> UserOut | JSONResponse:
    try:
        password_hash = await run_in_threadpool(_hash_password, change.password)
        token = secrets.token_urlsafe(32)
        async with database.candidate_connection() as conn:
            async with conn.transaction():
                row = await database.create_auth_user(change.email, password_hash, connection=conn)
                if row is None:
                    return JSONResponse({"error": "Користувач із такою електронною адресою вже існує"}, status_code=409)
                result = UserOut.model_validate(row)
                await database.create_session(result.id, _session_hash(token), connection=conn)
        _set_session_cookie(response, token, request)
        return result
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError):
        return JSONResponse({"error": "Не вдалося зареєструвати користувача"}, status_code=500)


@app.post("/api/auth/login", response_model=UserOut)
async def login_user(change: AuthLogin, request: Request, response: Response) -> UserOut | JSONResponse:
    try:
        row = await database.get_login_user(change.email)
        verified = await run_in_threadpool(_verify_password, change.password, row.get("password_hash") if row else None)
        if not verified or row is None:
            return JSONResponse({"error": "Неправильна електронна адреса або пароль"}, status_code=401)
        result = UserOut.model_validate(row)
        token = secrets.token_urlsafe(32)
        async with database.candidate_connection() as conn:
            async with conn.transaction():
                await database.create_session(result.id, _session_hash(token), connection=conn)
        _set_session_cookie(response, token, request)
        return result
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError):
        return JSONResponse({"error": "Не вдалося увійти"}, status_code=500)


@app.post("/api/auth/logout")
async def logout_user(request: Request, session: Annotated[str | None, Cookie()] = None) -> JSONResponse:
    try:
        token_hash = _session_hash(session)
        if token_hash is not None:
            await database.delete_session(token_hash)
        response = JSONResponse({"message": "Ви вийшли з акаунта"}, headers={"Cache-Control": "no-store"})
        samesite, secure = _session_cookie_flags(request)
        response.delete_cookie(
            "session", path="/", httponly=True, secure=secure, samesite=samesite
        )
        return response
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError):
        return JSONResponse({"error": "Не вдалося вийти з акаунта"}, status_code=500)


@app.get("/api/me", response_model=UserOut)
async def current_user(response: Response, session: Annotated[str | None, Cookie()] = None) -> UserOut | JSONResponse:
    response.headers["Cache-Control"] = "no-store"
    try:
        token_hash = _session_hash(session)
        row = await database.get_session_user(token_hash) if token_hash is not None else None
        if row is None:
            return JSONResponse({"error": "Не авторизовано"}, status_code=401, headers={"Cache-Control": "no-store"})
        return UserOut.model_validate(row)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError):
        return JSONResponse({"error": "Не вдалося отримати дані користувача"}, status_code=500)


@app.get("/api/stats", response_model=StatsResult)
async def stats(user: AuthenticatedUser) -> StatsResult:
    try:
        return StatsResult.model_validate(await database.get_stats(user.id))
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError) as exc:
        raise HTTPException(500, "Не вдалося отримати статистику") from exc


@app.get("/api/candidates", response_model=CandidatesResult)
async def candidates_list(
    user: AuthenticatedUser,
    status: Annotated[Literal["pending", "accepted", "rejected"] | None, Query()] = None,
    source: Annotated[Literal["upload", "api"] | None, Query()] = None,
) -> CandidatesResult:
    """Candidates newest first; `source` lets the UI list only uploaded resumes."""
    try:
        return CandidatesResult(candidates=await database.list_candidates(user.id, status, source))
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError) as exc:
        raise HTTPException(500, "Не вдалося отримати список кандидатів") from exc


@app.patch("/api/candidates/{candidate_id}/status", response_model=Candidate)
async def update_candidate_status(
    candidate_id: Annotated[int, PathParam(gt=0)],
    change: CandidateStatusUpdate,
    user: AuthenticatedUser,
) -> Candidate:
    try:
        async with database.candidate_connection() as conn:
            async with conn.transaction():
                row = await database.set_candidate_status(candidate_id, change.status, user.id, connection=conn)
                if row is None:
                    raise HTTPException(404, "Кандидата не знайдено")
                result = Candidate.model_validate(row)
        return result
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError) as exc:
        raise HTTPException(500, "Не вдалося змінити статус кандидата") from exc


@app.patch("/api/candidates/{candidate_id}/favorite", response_model=Candidate)
async def update_candidate_favorite(
    candidate_id: Annotated[int, PathParam(gt=0)],
    change: CandidateFavoriteUpdate,
    user: AuthenticatedUser,
) -> Candidate:
    try:
        async with database.candidate_connection() as conn:
            async with conn.transaction():
                row = await database.set_candidate_favorite(candidate_id, change.is_favorite, user.id, connection=conn)
                if row is None:
                    raise HTTPException(404, "Кандидата не знайдено")
                result = Candidate.model_validate(row)
        return result
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError) as exc:
        raise HTTPException(500, "Не вдалося змінити позначку кандидата в обраному") from exc


def _validate_docx(content: bytes) -> None:
    """Validate bounded document XML without extracting files or resolving entities."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            entries = archive.infolist()
            if any(info.flag_bits & 1 for info in entries):
                raise ValueError("Зашифрований DOCX не підтримується")
            if sum(info.filename == "word/document.xml" for info in entries) != 1:
                raise ValueError("У DOCX має бути рівно один файл word/document.xml")
            info = archive.getinfo("word/document.xml")
            if info.file_size > MAX_RESUME_BYTES:
                raise ValueError("XML документа DOCX перевищує 10 МіБ")
            with archive.open(info) as document:
                xml = document.read(MAX_RESUME_BYTES + 1)
            if len(xml) > MAX_RESUME_BYTES:
                raise ValueError("XML документа DOCX перевищує 10 МіБ")
    except (zipfile.BadZipFile, KeyError, RuntimeError, NotImplementedError,
            OSError, EOFError, UnicodeError, zlib.error, lzma.LZMAError) as exc:
        raise ValueError("Некоректний DOCX") from exc

    parser = expat.ParserCreate(namespace_separator="}")
    root_seen = False
    def start_element(name, attributes):
        nonlocal root_seen
        if not root_seen:
            root_seen = True
            if name not in {
                "http://schemas.openxmlformats.org/wordprocessingml/2006/main}document",
                "http://purl.oclc.org/ooxml/wordprocessingml/main}document",
            }:
                raise ValueError("XML не є документом DOCX")
    def reject_entities(*args):
        raise ValueError("DTD та сутності в DOCX не підтримуються")
    parser.StartElementHandler = start_element
    parser.StartDoctypeDeclHandler = reject_entities
    parser.EntityDeclHandler = reject_entities
    parser.ExternalEntityRefHandler = reject_entities
    try:
        parser.Parse(xml, True)
    except (expat.ExpatError, LookupError) as exc:
        raise ValueError("Некоректний XML у DOCX") from exc


@app.post("/api/vacancies/upload", status_code=201, response_model=VacancyUploadResult)
async def upload_vacancy(file: UploadFile, user: AuthenticatedUser) -> VacancyUploadResult:
    user_id = user.id
    filename = file.filename or ""
    try:
        extension = file_utils.validate_extension(filename, file_utils.ALLOWED_VACANCY_EXT)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    try:
        content = await file.read(MAX_RESUME_BYTES + 1)
    except OSError as exc:
        raise HTTPException(500, "Не вдалося прочитати файл вакансії") from exc
    if len(content) > MAX_RESUME_BYTES:
        raise HTTPException(413, "Розмір вакансії перевищує 10 МіБ")
    if not content:
        raise HTTPException(400, "Файл вакансії порожній")
    if extension == ".pdf" and not content.startswith(b"%PDF-"):
        raise HTTPException(400, "Файл вакансії не є PDF")
    if extension == ".docx":
        try:
            await run_in_threadpool(_validate_docx, content)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    file_hash = file_utils.sha256_hex(content)
    saved_path: str | None = None
    committed = False
    result: VacancyUploadResult | None = None
    try:
        async with database.candidate_connection() as conn:
            async with database.resume_upload_transaction(conn, file_hash, user_id):
                if await database.vacancy_hash_exists(file_hash, user_id, connection=conn):
                    raise HTTPException(409, DUPLICATE_VACANCY)
                try:
                    extracted = await document_extraction.analyze_vacancy(content, filename)
                except document_extraction.ServiceError as exc:
                    raise HTTPException(400, str(exc)) from exc
                if (not isinstance(extracted, dict)
                        or not isinstance(extracted.get("title"), str) or not extracted["title"].strip()
                        or not isinstance(extracted.get("description"), str) or not extracted["description"].strip()
                        or not isinstance(extracted.get("required_skills"), list)
                        or any(not isinstance(skill, str) or not skill.strip() for skill in extracted["required_skills"])):
                    raise HTTPException(400, "У вакансії немає даних, придатних для читання")
                saved_path = await run_in_threadpool(file_utils.save_upload, content, filename, file_hash)
                vacancy = await database.insert_vacancy(
                    user_id=user_id,
                    title=extracted["title"], description=extracted["description"],
                    required_skills=extracted["required_skills"], vacancy_file_url=saved_path,
                    vacancy_file_hash=file_hash, connection=conn,
                )
                if vacancy is None:
                    raise HTTPException(409, DUPLICATE_VACANCY)
                # Queue building is a separate explicit step via /api/vacancies/{id}/resume-search.
                result = VacancyUploadResult(vacancy=vacancy)
            committed = True
        return result
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError) as exc:
        if committed and result is not None:
            logger.error("Connection release failed after saving a vacancy")
            return result
        raise HTTPException(500, "Не вдалося зберегти вакансію") from exc
    finally:
        if not committed and saved_path is not None:
            try:
                await run_in_threadpool(Path(saved_path).unlink, missing_ok=True)
            except OSError:
                logger.error("Could not remove the file from a failed vacancy upload")


@app.get("/api/vacancies", response_model=VacanciesResult)
async def vacancies_list(user: AuthenticatedUser) -> VacanciesResult:
    try:
        return VacanciesResult(vacancies=await database.list_vacancies(user.id))
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError) as exc:
        raise HTTPException(500, "Не вдалося отримати список вакансій") from exc


def _trimmed_query(value: object) -> object:
    """Normalize a search query before FastAPI validates its length.

    Query(min_length=2) sees the raw string, so "  a  " used to pass and the actor
    received a one-letter query. Stripping first makes both the bounds check and the
    value handed to scraper.search_vacancies work on the trimmed query; the 422 body
    for a too-short query stays FastAPI's own (string_too_short)."""
    return value.strip() if isinstance(value, str) else value


@app.post("/api/vacancies/search", response_model=SearchVacanciesResult)
async def search_vacancies_endpoint(
    user: AuthenticatedUser,
    query: Annotated[str, Query(min_length=2, max_length=200), BeforeValidator(_trimmed_query)],
    max_results: Annotated[int, Query(ge=1, le=5)] = 5,
) -> SearchVacanciesResult:
    """Search vacancies through APIFY_VACANCY_ACTOR and store them as source='api'.

    A misconfigured or unreachable provider is a 502 with our own message, never a
    silent fall back to demo vacancies. Repeated results dedup on
    (user_id, source, external_id) and count as skipped. At most
    min(max_results, scraper.VACANCY_MAX_RESULTS) (5) NEW vacancies are created and returned;
    the actor itself is asked for scraper.ACTOR_WINDOW (15) items and every one of them is
    processed in actor order until that many new rows exist, so a repeat search does not keep
    returning the same saved vacancies.
    """
    try:
        items = await scraper.search_vacancies(query, max_results=max_results)
    except document_extraction.ServiceError as exc:
        # ServiceError texts are ours and provider-detail free (see _real_run_actor).
        raise HTTPException(502, str(exc)) from exc
    except (OSError, TimeoutError, TypeError, ValueError) as exc:
        raise HTTPException(502, "Не вдалося виконати пошук вакансій через Apify") from exc
    if not isinstance(items, list):
        raise HTTPException(502, "Apify повернув некоректний результат пошуку")

    # Same window rule as the resume searches: the actor window is walked in actor order and
    # the run stops as soon as min(max_results, VACANCY_MAX_RESULTS) NEW vacancies exist, so
    # rows this user already saved do not use up the budget.
    new_budget = min(max_results, scraper.VACANCY_MAX_RESULTS)
    result = SearchVacanciesResult()
    reasons: dict[str, int] = {}
    for item in items:
        if len(result.created) >= new_budget:
            break
        vacancy_data = scraper.normalize_vacancy(item)
        external_id = vacancy_data["external_id"]
        if not settings.use_stubs and external_id is None:
            _log_search_failure("bad_item", reasons, kind="vacancy")
            result.failed.append(SearchResumeIssue(detail="Некоректні дані знайденої вакансії"))
            continue
        if not vacancy_data["title"]:
            _log_search_failure("no_title", reasons, kind="vacancy")
            result.failed.append(SearchResumeIssue(external_id=external_id,
                                                   detail="У вакансії немає назви, не вдалося її зберегти"))
            continue
        try:
            vacancy = await database.insert_api_vacancy(
                user_id=user.id,
                title=vacancy_data["title"],
                description=vacancy_data["description"],
                required_skills=vacancy_data["required_skills"],
                external_id=external_id,
                source_url=vacancy_data["source_url"],
                company=vacancy_data["company"],
                city_name=vacancy_data["city_name"],
            )
        except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError, ValueError, TypeError):
            _log_search_failure("save_failed", reasons, exc_info=True, kind="vacancy")
            result.failed.append(SearchResumeIssue(external_id=external_id, detail="Не вдалося зберегти вакансію"))
        else:
            if vacancy is None:
                result.skipped.append(SearchResumeIssue(external_id=external_id, detail=DUPLICATE_VACANCY))
            else:
                result.created.append(Vacancy.model_validate(vacancy))

    # One bucket per handled item, so the sum is exactly what this run processed.
    result.found = len(result.created) + len(result.skipped) + len(result.failed)

    if not items:
        result.message = "Вакансій не знайдено"
    elif result.failed:
        result.message = ("Пошук завершено частково: деякі вакансії не вдалося обробити"
                          if result.created or result.skipped else "Не вдалося обробити знайдені вакансії")
    elif not result.created:
        result.message = "Усі знайдені вакансії вже збережені"
    else:
        result.message = "Пошук завершено, знайдені вакансії збережено"
    logger.info("vacancy search saved=%d dup=%d failed=%d reasons=%s",
                len(result.created), len(result.skipped), len(result.failed), reasons)
    return result
