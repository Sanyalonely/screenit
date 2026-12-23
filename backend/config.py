"""Application configuration.

All values are read from environment variables (os.getenv). In Azure Container
Apps these are filled from Key Vault References; locally python-dotenv loads a
developer .env file. No secrets are hardcoded.
"""

import json
import os
from pathlib import Path

try:
    from dotenv import load_dotenv

    # Local development only; harmless when no .env file exists.
    load_dotenv()
except ImportError:  # pragma: no cover - dotenv is in requirements.txt
    pass


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _json_object(value: str) -> dict:
    try:
        parsed = json.loads(value)
    except (ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


# asyncpg >= 0.26 accepts these ssl mode strings directly.
_DB_SSL_MODES = ("disable", "allow", "prefer", "require", "verify-ca", "verify-full")


class Settings:
    """Runtime settings resolved once at import time from the environment."""

    def __init__(self) -> None:
        # --- Database -----------------------------------------------------
        # Default targets the local PostgreSQL used for development
        # (binary: C:\project-env\pgsql, data dir: C:\project-env\pgdata-step2).
        self.database_url: str = os.getenv(
            "DATABASE_URL", os.getenv("DB-URL", "postgresql://postgres:postgres@localhost:5433/screening")
        )
        # SSL mode for the DB pool (Supabase cloud expects TLS). The local portable
        # PostgreSQL runs without TLS, so the default is "prefer" (tries SSL, then
        # falls back); the cloud sets DB_SSL/DB-SSL to "require" (or verify-full).
        db_ssl_raw = (os.getenv("DB_SSL", os.getenv("DB-SSL", "")) or "").strip().lower()
        self.db_ssl: str = db_ssl_raw if db_ssl_raw in _DB_SSL_MODES else "prefer"

        # --- Uploads / files ----------------------------------------------
        # Never inside the source tree: defaults to C:\project-env\uploads for
        # local runs. On Azure, mount a volume or set UPLOAD_DIR.
        self.upload_dir: Path = Path(os.getenv("UPLOAD_DIR", "C:/project-env/uploads"))

        # --- LLM (OpenAI-compatible; defaults: bazaarlink / auto:free) ---
        self.llm_api_key: str = os.getenv("LLM_API_KEY", os.getenv("LLM-API", ""))
        self.llm_base_url: str = os.getenv("LLM_BASE_URL", "https://api.bazaarlink.ai/v1")
        self.llm_model: str = os.getenv("LLM_MODEL", "auto:free")

        # --- Apify ----------------------------------------------------------
        self.apify_token: str = os.getenv("APIFY_TOKEN", os.getenv("Apify-API", ""))
        # Only user-provided actor ids are trusted; vacancy search falls back to a stub.
        self.apify_cv_actor: str = os.getenv("APIFY_CV_ACTOR", os.getenv("SCRAPER-ID", ""))
        self.apify_vacancy_actor: str = os.getenv("APIFY_VACANCY_ACTOR", "")
        self.apify_cv_input: dict = _json_object(os.getenv("APIFY_CV_INPUT", ""))
        self.apify_vacancy_input: dict = _json_object(os.getenv("APIFY_VACANCY_INPUT", ""))

        # --- Scraper limits ---------------------------------------------------
        # HARD limit from the project plan: never request more than 5 results
        # by default, absolute cap 10.
        self.scraper_default_limit: int = 5
        self.scraper_max_limit: int = 10

        # --- Users / demo -------------------------------------------------------
        self.demo_user_email: str = os.getenv("DEMO_USER_EMAIL", "demo@screening.local")

        # --- CORS -----------------------------------------------------------------
        # Explicit origins only (credentials are enabled, so "*" is invalid).
        # The cloud settings also carry the frontend origin under "FRONTEND-URL".
        cors_raw = os.getenv("CORS_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
        frontend_url = os.getenv("FRONTEND-URL", os.getenv("FRONTEND_URL", "")).strip().rstrip("/")
        self.cors_origins: list[str] = list(dict.fromkeys(
            o.strip().rstrip("/") for o in (cors_raw + ("," + frontend_url if frontend_url else "")).split(",")
            if o.strip()
        ))

        # --- Session cookie ---------------------------------------------------------
        # "none" is for split hosting (frontend and backend on different origins);
        # browsers reject SameSite=None without Secure, so the app forces secure.
        samesite = os.getenv("SESSION_COOKIE_SAMESITE", "lax").strip().lower()
        self.session_cookie_samesite: str = samesite if samesite in ("lax", "strict", "none") else "lax"

        # --- Stub switches ---------------------------------------------------------
        # USE_STUBS keeps local dev and tests offline; real transports are used
        # when it is off (Azure cloud settings). Document text extraction is
        # always local and independent of this flag.
        self.use_stubs: bool = _as_bool(os.getenv("USE_STUBS"), True)


settings = Settings()
