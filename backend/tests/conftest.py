"""Shared pytest setup for backend tests (stage S3).

Rules enforced here:
- Real PostgreSQL from C:/project-env/.env (never TestClient-over-sqlite, never the
  engineer's backend on :8000). HTTP is in-process via fastapi.testclient.
- All runtime artifacts (uploads, caches) live OUTSIDE C:\\project.
- Every test user is registered with a run-nonce email and torn down by exact ids;
  the demo user and any foreign rows are never touched.
"""
from __future__ import annotations

import asyncio
import io
import os
import sys
import uuid
import zipfile
from pathlib import Path

import pytest

RUN_DIR = Path("C:/project-env/pytest-run")
ENV_FILE = Path("C:/project-env/.env")
UPLOADS_DIR = RUN_DIR / "uploads"

# --- environment: configure BEFORE importing any backend module -------------
RUN_DIR.mkdir(parents=True, exist_ok=True)
UPLOADS_DIR.mkdir(parents=True, exist_ok=True)

from dotenv import load_dotenv  # noqa: E402

if ENV_FILE.exists():
    load_dotenv(ENV_FILE, override=False)
if "DATABASE_URL" not in os.environ:
    raise RuntimeError("DATABASE_URL is not set (expected C:/project-env/.env)")
os.environ["USE_STUBS"] = "true"
os.environ["UPLOAD_DIR"] = str(UPLOADS_DIR)
for _flag in ("STUB_FAIL_LLM", "STUB_FAIL_APIFY"):
    os.environ.pop(_flag, None)
# No test may reach a paid provider. config.py loads backend/.env, which carries the
# developer's real APIFY_/LLM_ credentials; clearing them here (before any backend
# import) makes every real-mode path stop at its "not configured" guard instead of
# starting an actor run or an LLM request. Tests that exercise real-mode logic set
# test-only values and replace the transport themselves.
for _cred in ("APIFY_TOKEN", "Apify-API", "APIFY_CV_ACTOR", "APIFY_VACANCY_ACTOR",
              "SCRAPER-ID", "LLM_API_KEY", "LLM-API"):
    os.environ[_cred] = ""

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

NONCE = uuid.uuid4().hex[:8]
PASSWORD = "Pytest-Pass-123"

import asyncpg  # noqa: E402


def run_async(coro):
    """Run a coroutine to completion on a fresh event loop."""
    return asyncio.run(coro)


class SyncDB:
    """Direct asyncpg access on throwaway connections (independent of the app pool)."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

    def _call(self, fn):
        async def go():
            conn = await asyncpg.connect(self.dsn)
            try:
                return await fn(conn)
            finally:
                await conn.close()
        return asyncio.run(go())

    def fetch(self, sql, *args):
        async def go(conn):
            rows = await conn.fetch(sql, *args)
            return [dict(r) for r in rows]
        return self._call(go)

    def fetchval(self, sql, *args):
        async def go(conn):
            return await conn.fetchval(sql, *args)
        return self._call(go)

    def execute(self, sql, *args):
        async def go(conn):
            return await conn.execute(sql, *args)
        return self._call(go)


# ------------------------------------------------------------------ clients --

@pytest.fixture(scope="session")
def client():
    """One in-process TestClient for the session: runs lifespan (real PG pool)
    and keeps a single event loop for the app's asyncpg pool."""
    from fastapi.testclient import TestClient

    import main

    with TestClient(main.app) as c:
        yield c


@pytest.fixture(scope="session")
def db():
    return SyncDB(os.environ["DATABASE_URL"])


@pytest.fixture
def make_user(client):
    """Register throwaway users; delete their rows/sessions/files by exact ids."""
    created_ids: list[int] = []

    def _make(tag: str = "u") -> dict:
        email = f"pytest-{NONCE}-{tag}-{len(created_ids)}@pytest.local"
        res = client.post("/api/auth/register", json={"email": email, "password": PASSWORD})
        assert res.status_code == 201, res.text
        token = res.cookies.get("session")
        assert token, "register must set a session cookie"
        client.cookies.clear()
        user = {"id": res.json()["id"], "email": email, "token": token, "password": PASSWORD}
        created_ids.append(user["id"])
        return user

    yield _make

    for uid in created_ids:
        row = db_fetch_user(uid)
        if row is None or not row["email"].startswith(f"pytest-{NONCE}-"):
            continue  # never touch foreign or demo rows
        paths = db_fetch_files(uid)
        for sql in (
            "DELETE FROM candidates WHERE user_id=$1",  # cascades screenings
            "DELETE FROM vacancies WHERE user_id=$1",   # cascades screenings
            "DELETE FROM sessions WHERE user_id=$1",
            "DELETE FROM users WHERE id=$1",
        ):
            _db.execute(sql, uid)
        for path in paths:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass


def db_fetch_user(uid):
    rows = _db.fetch("SELECT id, email FROM users WHERE id=$1", uid)
    return rows[0] if rows else None


def db_fetch_files(uid):
    paths = []
    for r in _db.fetch("SELECT resume_file_url FROM candidates WHERE user_id=$1", uid):
        if r["resume_file_url"]:
            paths.append(r["resume_file_url"])
    for r in _db.fetch("SELECT vacancy_file_url FROM vacancies WHERE user_id=$1", uid):
        if r["vacancy_file_url"]:
            paths.append(r["vacancy_file_url"])
    return paths


_db: SyncDB | None = None


@pytest.fixture(scope="session", autouse=True)
def _register_db(db):
    global _db
    _db = db
    yield
    _db = None


class Api:
    """Requests with an explicit session cookie (jar stays empty → anonymous tests are honest)."""

    def __init__(self, client, user: dict | None = None) -> None:
        self._client = client
        self.user = user

    def req(self, method: str, url: str, token: str | None = None, **kw):
        if token is None:
            token = self.user["token"] if self.user else None
        self._client.cookies.clear()
        if token:
            self._client.cookies.set("session", token)
        return getattr(self._client, method)(url, **kw)

    def get(self, url, **kw):
        return self.req("get", url, **kw)

    def post(self, url, **kw):
        return self.req("post", url, **kw)

    def patch(self, url, **kw):
        return self.req("patch", url, **kw)

    def upload(self, url, filename: str, data: bytes, mime: str = "application/pdf", token: str | None = None):
        return self.req("post", url, token=token, files={"file": (filename, data, mime)})


@pytest.fixture
def api(client):
    """Factory: Api(make_user(...)) or Api(None) for anonymous."""
    return lambda user=None: Api(client, user)


# ---------------------------------------------------------------- fixtures --

def build_pdf(lines: list[str]) -> bytes:
    """A genuine PDF with a real text layer, written by PyMuPDF itself."""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    y = 60
    for line in lines:
        page.insert_text((40, y), line, fontname="helv", fontsize=11)
        y += 18
    data = doc.tobytes()
    doc.close()
    return data


def build_docx(paragraphs: list[str], table: list[list[str]] | None = None) -> bytes:
    import docx

    document = docx.Document()
    for text in paragraphs:
        document.add_paragraph(text)
    if table:
        t = document.add_table(rows=len(table), cols=len(table[0]))
        for r, row in enumerate(table):
            for c, cell in enumerate(row):
                t.cell(r, c).text = cell
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def build_zip_docx_malicious(extra_name: str = "word/document.xml", payload: bytes = b"<x/>") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        if extra_name:
            z.writestr(extra_name, payload)
    return buf.getvalue()


SKILL_LINES = [
    "Oleksandr Testov",
    "Email: oleksandr.testov@example.com",
    "Phone: +380 67 123 45 67",
    "Experience: 7 years",
    "Skills: Python, FastAPI, PostgreSQL, Docker",
    f"Marker: pytest-{NONCE}",
]

VACANCY_LINES = [
    "Senior Python Backend Developer",
    "We need Python, FastAPI, PostgreSQL and Docker for our team.",
    f"Reference pytest-{NONCE} vacancy",
]

NO_SKILL_LINES = [
    "Ivan Beznavych",
    "Email: ivan.bez@example.com",
    "Zhyttiavykaz bez anykh navychok, prosto tekst dlia testa",
]


# ------------------------------------------------------------------- spies --

@pytest.fixture
def spies(monkeypatch, client):
    """Count REAL service calls made through main's module references.

    Wrappers delegate to the originals, so behaviour is unchanged; only the
    counters are extra.
    """
    from services import ai_service, document_extraction, scraper

    counts = {"di_resume": 0, "di_vacancy": 0, "llm": 0, "apify": 0}

    orig_di_resume = document_extraction.analyze_resume
    orig_di_vac = document_extraction.analyze_vacancy
    orig_llm = ai_service.compare_profiles
    orig_apify = scraper.search_resumes

    async def di_resume(content, filename):
        counts["di_resume"] += 1
        return await orig_di_resume(content, filename)

    async def di_vac(content, filename):
        counts["di_vacancy"] += 1
        return await orig_di_vac(content, filename)

    async def llm(left, right, relation):
        counts["llm"] += 1
        return await orig_llm(left, right, relation)

    async def apify(skills, max_results=5, **kwargs):
        # **kwargs keeps the counter in sync with search_resumes' signature
        # (it now also accepts title); behaviour is still the original call.
        counts["apify"] += 1
        return await orig_apify(skills, max_results=max_results, **kwargs)

    monkeypatch.setattr(document_extraction, "analyze_resume", di_resume)
    monkeypatch.setattr(document_extraction, "analyze_vacancy", di_vac)
    monkeypatch.setattr(ai_service, "compare_profiles", llm)
    monkeypatch.setattr(scraper, "search_resumes", apify)
    return counts
