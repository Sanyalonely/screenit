"""File helpers: SHA-256 hashing, validation and safe storage.

The hash is computed on the backend BEFORE document extraction (plan rule) and
is used for duplicate blocking. Files are stored outside the source tree in
settings.upload_dir (UPLOAD_DIR env var).
"""

from __future__ import annotations

import hashlib
import re
import uuid
from pathlib import Path

from config import settings

ALLOWED_RESUME_EXT = {".pdf", ".docx"}
ALLOWED_VACANCY_EXT = {".pdf", ".docx"}


def sha256_hex(data: bytes) -> str:
    """SHA-256 of raw file bytes, lowercase hex."""
    return hashlib.sha256(data).hexdigest()


def file_extension(filename: str | None) -> str:
    return Path(filename or "").suffix.lower()


def validate_extension(filename: str | None, allowed: set[str]) -> str:
    """Return the lowercase extension or raise ValueError with a clear message."""
    ext = file_extension(filename)
    if ext not in allowed:
        allowed_list = ", ".join(sorted(e.lstrip(".") for e in allowed))
        raise ValueError(f"Неприпустимий тип файлу. Дозволені формати: {allowed_list}")
    return ext


def save_upload(data: bytes, original_name: str, file_hash: str) -> str:
    """Persist bytes to UPLOAD_DIR with a collision-proof name.

    Returns the absolute path as a string (stored in *_file_url columns).
    """
    settings.upload_dir.mkdir(parents=True, exist_ok=True)
    ext = file_extension(original_name) or ".bin"
    safe_stem = re.sub(r"[^A-Za-z0-9_-]", "_", Path(original_name or "file").stem)[:40]
    name = f"{file_hash[:16]}_{uuid.uuid4().hex}_{safe_stem}{ext}"
    dest = settings.upload_dir.resolve() / name
    file = dest.open("xb")
    try:
        with file:
            file.write(data)
    except OSError:
        dest.unlink(missing_ok=True)
        raise
    return str(dest)
