"""PostgreSQL access layer (asyncpg, raw SQL, no ORM).

A single connection pool is created at FastAPI startup (lifespan) and closed
on shutdown. Every DB function is `async def` per the project plan.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import asynccontextmanager
from datetime import date
from typing import Any, AsyncIterator

import asyncpg

from config import settings

_pool: asyncpg.Pool | None = None

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            SERIAL PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,
    password_hash TEXT,
    role          TEXT NOT NULL DEFAULT 'recruiter',
    avatar_url    TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS sessions (
    id         BIGSERIAL PRIMARY KEY,
    user_id    INT NOT NULL REFERENCES users(id),
    token_hash TEXT NOT NULL UNIQUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS vacancies (
    id               SERIAL PRIMARY KEY,
    title            TEXT NOT NULL,
    description      TEXT,
    required_skills  JSONB NOT NULL DEFAULT '[]'::jsonb,
    vacancy_file_url TEXT,
    vacancy_file_hash TEXT,
    source           TEXT NOT NULL DEFAULT 'upload',  -- upload | api
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS candidates (
    id               SERIAL PRIMARY KEY,
    full_name        TEXT,
    email            TEXT,
    phone            TEXT,
    skills           JSONB NOT NULL DEFAULT '[]'::jsonb,
    experience_years INTEGER,
    resume_file_url  TEXT,
    resume_file_hash TEXT,
    resume_text      TEXT,
    source           TEXT NOT NULL DEFAULT 'upload',  -- upload | api
    status           TEXT NOT NULL DEFAULT 'pending', -- pending | accepted | rejected
    rejected_at      TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE candidates ADD COLUMN IF NOT EXISTS resume_text TEXT;
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS is_favorite BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS external_id TEXT;
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS content_hash TEXT;
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS source_url TEXT;
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS city_name TEXT;
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS salary_expected INTEGER;
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS salary_currency TEXT;
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS photo_url TEXT;
ALTER TABLE candidates ADD COLUMN IF NOT EXISTS birth_date DATE;

ALTER TABLE candidates ADD COLUMN IF NOT EXISTS user_id INT REFERENCES users(id);
ALTER TABLE vacancies ADD COLUMN IF NOT EXISTS user_id INT REFERENCES users(id);
-- Vacancy search results (APIFY_VACANCY_ACTOR) carry no file: identify them by the
-- source page instead. NULL for uploads, so the upload path is untouched.
ALTER TABLE vacancies ADD COLUMN IF NOT EXISTS external_id TEXT;
ALTER TABLE vacancies ADD COLUMN IF NOT EXISTS source_url TEXT;
ALTER TABLE vacancies ADD COLUMN IF NOT EXISTS company TEXT;
ALTER TABLE vacancies ADD COLUMN IF NOT EXISTS city_name TEXT;
INSERT INTO users (email, role)
    VALUES (current_setting('app.demo_user_email'), 'recruiter')
    ON CONFLICT (email) DO NOTHING;
UPDATE candidates SET user_id = (SELECT id FROM users WHERE email = current_setting('app.demo_user_email'))
    WHERE user_id IS NULL;
UPDATE vacancies SET user_id = (SELECT id FROM users WHERE email = current_setting('app.demo_user_email'))
    WHERE user_id IS NULL;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'candidates'::regclass
               AND attname = 'user_id' AND NOT attnotnull) THEN
        ALTER TABLE candidates ALTER COLUMN user_id SET NOT NULL;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'vacancies'::regclass
               AND attname = 'user_id' AND NOT attnotnull) THEN
        ALTER TABLE vacancies ALTER COLUMN user_id SET NOT NULL;
    END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS idx_candidates_user_resume_hash ON candidates(user_id, resume_file_hash);
CREATE UNIQUE INDEX IF NOT EXISTS idx_candidates_user_source_external ON candidates(user_id, source, external_id) WHERE external_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_vacancies_user_file_hash ON vacancies(user_id, vacancy_file_hash);
CREATE UNIQUE INDEX IF NOT EXISTS idx_vacancies_user_source_external ON vacancies(user_id, source, external_id) WHERE external_id IS NOT NULL;
ALTER TABLE candidates DROP CONSTRAINT IF EXISTS candidates_resume_file_hash_key;
ALTER TABLE vacancies DROP CONSTRAINT IF EXISTS vacancies_vacancy_file_hash_key;

CREATE TABLE IF NOT EXISTS screenings (
    id          SERIAL PRIMARY KEY,
    candidate_id INTEGER NOT NULL REFERENCES candidates(id) ON DELETE CASCADE,
    original_candidate_id INTEGER REFERENCES candidates(id) ON DELETE CASCADE,
    vacancy_id  INTEGER REFERENCES vacancies(id) ON DELETE CASCADE,
    match_score INTEGER,
    ai_summary  TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

ALTER TABLE screenings ADD COLUMN IF NOT EXISTS original_candidate_id
    INTEGER REFERENCES candidates(id) ON DELETE CASCADE;
ALTER TABLE screenings ADD COLUMN IF NOT EXISTS matched TEXT[];
ALTER TABLE screenings ADD COLUMN IF NOT EXISTS missing TEXT[];
ALTER TABLE screenings ADD COLUMN IF NOT EXISTS match_percent INTEGER;
ALTER TABLE screenings ADD COLUMN IF NOT EXISTS required_total INTEGER;
CREATE UNIQUE INDEX IF NOT EXISTS idx_screenings_resume_pair
    ON screenings(original_candidate_id, candidate_id)
    WHERE original_candidate_id IS NOT NULL AND vacancy_id IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS idx_screenings_vacancy_pair
    ON screenings(candidate_id, vacancy_id)
    WHERE vacancy_id IS NOT NULL AND original_candidate_id IS NULL;

CREATE INDEX IF NOT EXISTS idx_candidates_status ON candidates(status);
CREATE INDEX IF NOT EXISTS idx_screenings_candidate ON screenings(candidate_id);
CREATE INDEX IF NOT EXISTS idx_screenings_vacancy ON screenings(vacancy_id);
"""


async def init_pool() -> asyncpg.Pool:
    global _pool
    if _pool is None:
        # TLS mode comes from DB_SSL/DB-SSL: the local portable PostgreSQL runs
        # without TLS (default "prefer"), Supabase sets "require"/"verify-full".
        # Hardcoding a mode here breaks startup for whichever environment is
        # not TLS-enabled, so settings.db_ssl is the single source of truth.
        _pool = await asyncpg.create_pool(
            dsn=settings.database_url,
            ssl=settings.db_ssl,
            min_size=1,
            max_size=10
        )
    return _pool


def get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("Database pool is not initialised")
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def init_tables() -> None:
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '30s'")
            await conn.execute("SELECT set_config('app.demo_user_email', $1, true)", settings.demo_user_email)
            await conn.execute(_SCHEMA)


# ---------------------------------------------------------------- users ----

async def ensure_user(email: str) -> dict[str, Any]:
    """Insert the demo user if missing; return the row."""
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO users (email, role)
            VALUES ($1, 'recruiter')
            ON CONFLICT (email) DO UPDATE SET email = EXCLUDED.email
            RETURNING id, email, role, avatar_url, created_at
            """,
            email,
        )
    return dict(row)


async def create_auth_user(
    email: str, password_hash: str, *, connection: asyncpg.Connection,
) -> dict[str, Any] | None:
    row = await connection.fetchrow(
        """INSERT INTO users (email, password_hash) VALUES ($1, $2)
           ON CONFLICT (email) DO NOTHING
           RETURNING id, email, role, avatar_url""",
        email, password_hash,
    )
    return dict(row) if row else None


async def get_login_user(email: str) -> dict[str, Any] | None:
    async with candidate_connection() as conn:
        row = await conn.fetchrow(
            "SELECT id, email, role, avatar_url, password_hash FROM users WHERE email = $1", email,
        )
    return dict(row) if row else None


async def create_session(user_id: int, token_hash: str, *, connection: asyncpg.Connection) -> None:
    await connection.execute(
        """INSERT INTO sessions (user_id, token_hash, expires_at)
           VALUES ($1, $2, now() + interval '7 days')""",
        user_id, token_hash,
    )


async def get_session_user(token_hash: str) -> dict[str, Any] | None:
    async with candidate_connection() as conn:
        row = await conn.fetchrow(
            """SELECT u.id, u.email, u.role, u.avatar_url
               FROM sessions s JOIN users u ON u.id = s.user_id
               WHERE s.token_hash = $1 AND s.expires_at > now()""",
            token_hash,
        )
    return dict(row) if row else None


async def delete_session(token_hash: str) -> None:
    async with candidate_connection() as conn:
        await conn.execute("DELETE FROM sessions WHERE token_hash = $1", token_hash)


async def get_stats(user_id: int) -> dict[str, Any]:
    async with candidate_connection() as conn:
        row = await conn.fetchrow(
            """SELECT COUNT(*) FILTER (WHERE source = 'api') AS found,
                      COUNT(*) FILTER (WHERE status = 'accepted') AS accepted,
                      COUNT(*) FILTER (WHERE status = 'rejected') AS rejected,
                      COUNT(*) FILTER (WHERE is_favorite) AS favorites
               FROM candidates WHERE user_id = $1""",
            user_id,
        )
    return dict(row)


# ------------------------------------------------------------ duplicates ----

@asynccontextmanager
async def candidate_connection(
    connection: asyncpg.Connection | None = None,
) -> AsyncIterator[asyncpg.Connection]:
    """Reuse the upload transaction's connection; other callers use the pool."""
    if connection is not None:
        yield connection
    else:
        async with get_pool().acquire(timeout=10) as conn:
            yield conn


@asynccontextmanager
async def resume_upload_transaction(conn: asyncpg.Connection, file_hash: str, user_id: int) -> AsyncIterator[None]:
    """Serialize identical uploads for one user across workers before DI.

    A lock-key collision only serializes unrelated uploads; deduplication
    still uses the full SHA-256. PostgreSQL releases the lock on commit/rollback.
    """
    lock_key = int.from_bytes(hashlib.sha256(f"{user_id}:{file_hash}".encode()).digest()[:8], "big", signed=True)
    async with conn.transaction(isolation="read_committed"):
        await conn.execute("SET LOCAL lock_timeout = '30s'")
        await conn.execute("SELECT pg_advisory_xact_lock($1::bigint)", lock_key)
        yield


async def resume_hash_exists(
    file_hash: str, user_id: int, *, connection: asyncpg.Connection | None = None,
) -> bool:
    async with candidate_connection(connection) as conn:
        return await conn.fetchval(
            "SELECT 1 FROM candidates WHERE resume_file_hash = $1 AND user_id = $2", file_hash, user_id
        ) is not None


async def content_hash_exists(
    user_id: int, content_hash: str | None, *, connection: asyncpg.Connection | None = None,
) -> bool:
    if content_hash is None:
        return False
    async with candidate_connection(connection) as conn:
        return await conn.fetchval(
            "SELECT 1 FROM candidates WHERE user_id = $1 AND lower(content_hash) = lower($2) LIMIT 1",
            user_id, content_hash,
        ) is not None


async def external_id_exists(
    user_id: int, source: str, external_id: str, *,
    connection: asyncpg.Connection | None = None,
) -> bool:
    async with candidate_connection(connection) as conn:
        return await conn.fetchval(
            "SELECT 1 FROM candidates WHERE user_id = $1 AND source = $2 AND external_id = $3",
            user_id, source, external_id,
        ) is not None


async def vacancy_hash_exists(
    file_hash: str, user_id: int, *, connection: asyncpg.Connection | None = None,
) -> bool:
    async with candidate_connection(connection) as conn:
        return await conn.fetchval(
            "SELECT 1 FROM vacancies WHERE vacancy_file_hash = $1 AND user_id = $2", file_hash, user_id
        ) is not None


# ------------------------------------------------------------- candidates ----

async def insert_candidate(
    *,
    user_id: int,
    full_name: str | None,
    email: str | None,
    phone: str | None,
    skills: list[str],
    experience_years: int | None,
    resume_file_url: str | None = None,
    resume_file_hash: str | None = None,
    source: str = "upload",
    resume_text: str | None = None,
    external_id: str | None = None,
    content_hash: str | None = None,
    source_url: str | None = None,
    city_name: str | None = None,
    salary_expected: int | None = None,
    salary_currency: str | None = None,
    photo_url: str | None = None,
    birth_date: date | None = None,
    connection: asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Insert a candidate. API-sourced rows may have NULL hash (documented).

    Returns None on a file-hash conflict. External-id races raise
    UniqueViolationError so the search caller can roll back and discard its file.
    """
    async with candidate_connection(connection) as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO candidates
                (full_name, email, phone, skills, experience_years,
                 resume_file_url, resume_file_hash, source, resume_text, user_id, status,
                 external_id, content_hash, source_url, city_name, salary_expected, salary_currency,
                 photo_url, birth_date)
            VALUES ($1, $2, $3, $4::jsonb, $5, $6, $7, $8, $9, $10, 'pending',
                    $11, $12, $13, $14, $15, $16, $17, $18)
            ON CONFLICT (user_id, resume_file_hash) DO NOTHING
            RETURNING *
            """,
            full_name,
            email,
            phone,
            json.dumps(skills or [], ensure_ascii=False),
            experience_years,
            resume_file_url,
            resume_file_hash,
            source,
            resume_text,
            user_id,
            external_id,
            content_hash,
            source_url,
            city_name,
            salary_expected,
            salary_currency,
            photo_url,
            birth_date,
        )
    return _candidate_row(row) if row else None


def _candidate_row(row: asyncpg.Record | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    if isinstance(d.get("skills"), str):
        d["skills"] = json.loads(d["skills"])
    return d


async def get_candidate(candidate_id: int, user_id: int) -> dict[str, Any] | None:
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM candidates WHERE id = $1 AND user_id = $2", candidate_id, user_id)
    return _candidate_row(row)


async def get_candidate_by_hash(file_hash: str, user_id: int) -> dict[str, Any] | None:
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM candidates WHERE resume_file_hash = $1 AND user_id = $2", file_hash, user_id
        )
    return _candidate_row(row)


async def get_candidate_by_external_id(
    user_id: int, source: str, external_id: str,
) -> dict[str, Any] | None:
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM candidates WHERE user_id = $1 AND source = $2 AND external_id = $3",
            user_id, source, external_id,
        )
    return _candidate_row(row)


async def list_candidates(
    user_id: int, status: str | None = None, source: str | None = None,
) -> list[dict[str, Any]]:
    """The user's candidates, newest first, with optional status and source filters.

    Both filters combine when given; omitted filters keep the old unfiltered behaviour.
    """
    conditions = ["user_id = $1"]
    args: list[Any] = [user_id]
    for column, value in (("status", status), ("source", source)):
        if value is not None:
            args.append(value)
            conditions.append(f"{column} = ${len(args)}")
    sql = f"SELECT * FROM candidates WHERE {' AND '.join(conditions)} ORDER BY created_at DESC"
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(sql, *args)
    return [_candidate_row(r) for r in rows]


async def set_candidate_status(
    candidate_id: int, status: str, user_id: int, *, connection: asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Preserve the first rejection time on retries; acceptance clears it."""
    async with candidate_connection(connection) as conn:
        row = await conn.fetchrow(
            """
            UPDATE candidates
               SET status = $2,
                   rejected_at = CASE
                       WHEN $2 = 'rejected' AND status = 'rejected' THEN COALESCE(rejected_at, now())
                       WHEN $2 = 'rejected' THEN now()
                       ELSE NULL
                   END
             WHERE id = $1 AND user_id = $3
             RETURNING *
            """,
            candidate_id,
            status,
            user_id,
        )
    return _candidate_row(row)


async def set_candidate_favorite(
    candidate_id: int, is_favorite: bool, user_id: int, *, connection: asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    async with candidate_connection(connection) as conn:
        row = await conn.fetchrow(
            "UPDATE candidates SET is_favorite = $2 WHERE id = $1 AND user_id = $3 RETURNING *",
            candidate_id, is_favorite, user_id,
        )
    return _candidate_row(row)


# ------------------------------------------------------------- vacancies ----

async def insert_vacancy(
    *,
    user_id: int,
    title: str,
    description: str | None,
    required_skills: list[str],
    vacancy_file_url: str | None = None,
    vacancy_file_hash: str | None = None,
    source: str = "upload",
    connection: asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    async with candidate_connection(connection) as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO vacancies
                (title, description, required_skills, vacancy_file_url,
                 vacancy_file_hash, source, user_id)
            VALUES ($1, $2, $3::jsonb, $4, $5, $6, $7)
            ON CONFLICT (user_id, vacancy_file_hash) DO NOTHING
            RETURNING *
            """,
            title,
            description,
            json.dumps(required_skills or [], ensure_ascii=False),
            vacancy_file_url,
            vacancy_file_hash,
            source,
            user_id,
        )
    return _vacancy_row(row) if row else None


async def insert_api_vacancy(
    *,
    user_id: int,
    title: str,
    description: str | None,
    required_skills: list[str],
    external_id: str | None = None,
    source_url: str | None = None,
    company: str | None = None,
    city_name: str | None = None,
    connection: asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    """Save one searched vacancy as source='api'; None means it was already stored.

    Dedup is the partial unique index on (user_id, source, external_id), so a
    repeated search cannot create a second row and the caller counts it as skipped.
    File columns stay NULL: the vacancy actor returns JSON items only.
    """
    async with candidate_connection(connection) as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO vacancies
                (title, description, required_skills, source, user_id,
                 external_id, source_url, company, city_name)
            VALUES ($1, $2, $3::jsonb, 'api', $4, $5, $6, $7, $8)
            ON CONFLICT (user_id, source, external_id)
                WHERE external_id IS NOT NULL DO NOTHING
            RETURNING *
            """,
            title,
            description,
            json.dumps(required_skills or [], ensure_ascii=False),
            user_id,
            external_id,
            source_url,
            company,
            city_name,
        )
    return _vacancy_row(row) if row else None


def _vacancy_row(row: asyncpg.Record | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    if isinstance(d.get("required_skills"), str):
        d["required_skills"] = json.loads(d["required_skills"])
    return d


async def get_vacancy(vacancy_id: int, user_id: int) -> dict[str, Any] | None:
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow("SELECT * FROM vacancies WHERE id = $1 AND user_id = $2", vacancy_id, user_id)
    return _vacancy_row(row)


async def list_vacancies(user_id: int) -> list[dict[str, Any]]:
    async with get_pool().acquire() as conn:
        rows = await conn.fetch("SELECT * FROM vacancies WHERE user_id = $1 ORDER BY created_at DESC", user_id)
    return [_vacancy_row(r) for r in rows]


# ------------------------------------------------------------ screenings ----

def _structured_screening_values(
    matched: Any, missing: Any, match_percent: Any, required_total: Any, error_message: str,
) -> tuple[list[str] | None, list[str] | None, int | None, int | None]:
    """Validate structured comparison details with the same strictness as scores.

    None keeps the column NULL (legacy callers); lists must be clean strings.
    """
    def clean_list(value: Any) -> list[str] | None:
        if value is None:
            return None
        if not isinstance(value, list) or any(
                not isinstance(item, str) or not item.strip() or "\x00" in item or len(item) > 120
                for item in value):
            raise ValueError(error_message)
        try:
            "".join(value).encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(error_message) from exc
        return [item.strip() for item in value]

    def clean_int(value: Any, maximum: int) -> int | None:
        if value is None:
            return None
        if type(value) is not int or not 0 <= value <= maximum:
            raise ValueError(error_message)
        return value

    return (
        clean_list(matched),
        clean_list(missing),
        clean_int(match_percent, 100),
        clean_int(required_total, 2_147_483_647),
    )


async def get_screening_pair(
    original_candidate_id: int, candidate_id: int, user_id: int, *,
    connection: asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    async with candidate_connection(connection) as conn:
        row = await conn.fetchrow(
            """SELECT s.* FROM screenings s
               JOIN candidates c ON c.id = s.candidate_id
               JOIN candidates original ON original.id = s.original_candidate_id
               WHERE s.original_candidate_id = $1 AND s.candidate_id = $2 AND s.vacancy_id IS NULL
                 AND c.user_id = $3 AND original.user_id = $3""",
            original_candidate_id, candidate_id, user_id,
        )
    return dict(row) if row else None


async def get_screening_pair_by_content_hash(
    original_candidate_id: int, candidate_id: int, user_id: int,
) -> dict[str, Any] | None:
    """Reuse one identical resume only against the same directed counterpart."""
    async with candidate_connection() as conn:
        row = await conn.fetchrow(
            """SELECT s.* FROM screenings s
               JOIN candidates c ON c.id = s.candidate_id
               JOIN candidates original ON original.id = s.original_candidate_id
               JOIN candidates requested_original ON requested_original.id = $1
               JOIN candidates requested ON requested.id = $2
               WHERE s.vacancy_id IS NULL
                 AND c.user_id = $3 AND original.user_id = $3
                 AND requested.user_id = $3 AND requested_original.user_id = $3
                 AND s.match_score BETWEEN 0 AND 100 AND btrim(s.ai_summary) <> ''
                 AND (
                     (original.id = $1 AND requested.content_hash ~ '^[0-9a-fA-F]{64}$'
                      AND lower(c.content_hash) = lower(requested.content_hash))
                     OR (c.id = $2 AND requested_original.content_hash ~ '^[0-9a-fA-F]{64}$'
                         AND lower(original.content_hash) = lower(requested_original.content_hash))
                 )
               ORDER BY s.id LIMIT 1""",
            original_candidate_id, candidate_id, user_id,
        )
    return dict(row) if row else None


async def insert_screening_pair(
    original_candidate_id: int, candidate_id: int, match_score: int, ai_summary: str, user_id: int, *,
    matched: list[str] | None = None, missing: list[str] | None = None,
    match_percent: int | None = None, required_total: int | None = None,
    connection: asyncpg.Connection | None = None,
) -> tuple[dict[str, Any], bool]:
    """Create a directed resume pair, or return the concurrent winner unchanged."""
    if (type(match_score) is not int or not 0 <= match_score <= 100
            or not isinstance(ai_summary, str) or not ai_summary.strip()):
        raise ValueError("Некоректний результат порівняння резюме")
    details = _structured_screening_values(
        matched, missing, match_percent, required_total, "Некоректний результат порівняння резюме",
    )
    async with candidate_connection(connection) as conn:
        row = await conn.fetchrow(
            """INSERT INTO screenings
                   (original_candidate_id, candidate_id, vacancy_id, match_score, ai_summary,
                    matched, missing, match_percent, required_total)
               SELECT $1, $2, NULL, $3, $4, $5, $6, $7, $8
               WHERE EXISTS (SELECT 1 FROM candidates WHERE id = $1 AND user_id = $9)
                 AND EXISTS (SELECT 1 FROM candidates WHERE id = $2 AND user_id = $9)
               ON CONFLICT (original_candidate_id, candidate_id)
                   WHERE original_candidate_id IS NOT NULL AND vacancy_id IS NULL
               DO NOTHING
               RETURNING *""",
            original_candidate_id, candidate_id, match_score, ai_summary.strip(),
            *details, user_id,
        )
        if row is not None:
            return dict(row), False
        existing = await get_screening_pair(original_candidate_id, candidate_id, user_id, connection=conn)
        if existing is None:
            raise asyncpg.InterfaceError("Screening pair disappeared after insert conflict")
        return existing, True


async def get_screening_vacancy_pair(
    candidate_id: int, vacancy_id: int, user_id: int, *,
    connection: asyncpg.Connection | None = None,
) -> dict[str, Any] | None:
    async with candidate_connection(connection) as conn:
        row = await conn.fetchrow(
            """SELECT s.* FROM screenings s
               JOIN candidates c ON c.id = s.candidate_id
               JOIN vacancies v ON v.id = s.vacancy_id
               WHERE s.candidate_id = $1 AND s.vacancy_id = $2 AND s.original_candidate_id IS NULL
                 AND c.user_id = $3 AND v.user_id = $3""",
            candidate_id, vacancy_id, user_id,
        )
    return dict(row) if row else None


async def get_screening_vacancy_by_content_hash(
    candidate_id: int, vacancy_id: int, user_id: int,
) -> dict[str, Any] | None:
    """Only the same user's identical resume and exact vacancy share a score."""
    async with candidate_connection() as conn:
        row = await conn.fetchrow(
            """SELECT s.* FROM screenings s
               JOIN candidates c ON c.id = s.candidate_id
               JOIN candidates requested ON requested.id = $1
               JOIN vacancies v ON v.id = s.vacancy_id
               WHERE s.vacancy_id = $2 AND s.original_candidate_id IS NULL
                 AND c.user_id = $3 AND requested.user_id = $3 AND v.user_id = $3
                 AND requested.content_hash ~ '^[0-9a-fA-F]{64}$'
                 AND lower(c.content_hash) = lower(requested.content_hash)
                 AND s.match_score BETWEEN 0 AND 100 AND btrim(s.ai_summary) <> ''
               ORDER BY s.id LIMIT 1""",
            candidate_id, vacancy_id, user_id,
        )
    return dict(row) if row else None


async def insert_screening_vacancy_pair(
    candidate_id: int, vacancy_id: int, match_score: int, ai_summary: str, user_id: int, *,
    matched: list[str] | None = None, missing: list[str] | None = None,
    match_percent: int | None = None, required_total: int | None = None,
    connection: asyncpg.Connection | None = None,
) -> tuple[dict[str, Any], bool]:
    """Create a resume-vacancy pair, or reuse the concurrent winner unchanged."""
    if (type(match_score) is not int or not 0 <= match_score <= 100
            or not isinstance(ai_summary, str) or not ai_summary.strip()):
        raise ValueError("Некоректний результат порівняння резюме з вакансією")
    details = _structured_screening_values(
        matched, missing, match_percent, required_total, "Некоректний результат порівняння резюме з вакансією",
    )
    async with candidate_connection(connection) as conn:
        row = await conn.fetchrow(
            """INSERT INTO screenings
                   (candidate_id, vacancy_id, original_candidate_id, match_score, ai_summary,
                    matched, missing, match_percent, required_total)
               SELECT $1, $2, NULL, $3, $4, $5, $6, $7, $8
               WHERE EXISTS (SELECT 1 FROM candidates WHERE id = $1 AND user_id = $9)
                 AND EXISTS (SELECT 1 FROM vacancies WHERE id = $2 AND user_id = $9)
               ON CONFLICT (candidate_id, vacancy_id)
                   WHERE vacancy_id IS NOT NULL AND original_candidate_id IS NULL
               DO NOTHING
               RETURNING *""",
            candidate_id, vacancy_id, match_score, ai_summary.strip(),
            *details, user_id,
        )
        if row is not None:
            return dict(row), False
        existing = await get_screening_vacancy_pair(candidate_id, vacancy_id, user_id, connection=conn)
        if existing is None:
            raise asyncpg.InterfaceError("Screening vacancy pair disappeared after insert conflict")
        return existing, True
