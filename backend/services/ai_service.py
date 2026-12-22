"""LLM comparison service (OpenAI-compatible chat completions: Qwen/Kimi/GLM).

Builds the prompt, obtains a chat.completion response, parses the JSON payload
and returns match_score (0-100) + ai_summary + structured matched/missing
requirement lists. The deterministic match percentage is computed by the
backend in compute_match, never taken from the model. Transport: stub under
USE_STUBS (see _call_llm) or the real API; prompt building and response
parsing are shared between them.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
from typing import Any

from config import settings
from services.document_extraction import ServiceError


def _fail_simulated(env_name: str) -> bool:
    return os.getenv(env_name, "").strip().lower() in ("1", "true", "yes", "on")


async def compare_profiles(
    candidate: dict[str, Any],
    requirements: dict[str, Any],
    relation: str,
) -> dict[str, Any]:
    """Compare the evaluated candidate's resume against the requirements side.

    candidate: the profile being evaluated
      {resume_text: str|None, skills: [str], experience_years: int|None, name/title...}
    requirements: the reference profile or vacancy supplying the required items
      (same shape; skills / required_skills are the requirement list).
    relation: human-readable kind, e.g. "кандидат vs вакансія".
    Returns {"match_score", "ai_summary", "matched", "missing"}; match_score
    and ai_summary keep the old contract, matched/missing are sanitized lists
    (empty when the model omits them).
    """
    messages = build_messages(candidate, requirements, relation)
    payload = await _call_llm(messages)
    return parse_completion(payload)


# --------------------------------------------------------------------------
# Prompt building (shared)
# --------------------------------------------------------------------------

def build_messages(candidate: dict[str, Any], requirements: dict[str, Any], relation: str) -> list[dict]:
    system = (
        "Ти — помічник рекрутера. Порівняй резюме кандидата з вимогами: "
        f"({relation}). Поверни СУВОРО JSON без пояснень, наприклад "
        '{"match_score": 80, "ai_summary": "Стислий огляд порівняння", '
        '"matched": ["навичка з вимог, яка є в кандидата"], '
        '"missing": ["навичка з вимог, якої в кандидата немає"]}. '
        "match_score — ціле число від 0 до 100, ai_summary — непорожній огляд, "
        "matched та missing — списки пунктів вимог, які кандидат має та яких бракує."
    )
    user = json.dumps(
        {"candidate": _compact(candidate), "requirements": _compact(requirements)},
        ensure_ascii=False,
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


def _compact(profile: dict[str, Any]) -> dict[str, Any]:
    skills = profile.get("skills") or profile.get("required_skills") or []
    return {
        "name": profile.get("name") or profile.get("full_name") or profile.get("title"),
        "skills": [s.lower() for s in (skills if isinstance(skills, list) else []) if isinstance(s, str)],
        "experience_years": profile.get("experience_years"),
        "resume_text": profile.get("resume_text"),
    }


# --------------------------------------------------------------------------
# Transport: STUB or real chat completions call
# --------------------------------------------------------------------------

async def _call_llm(messages: list[dict]) -> dict[str, Any]:
    # Both transports share the prompt and response contract; real I/O stays off the event loop.
    if settings.use_stubs:
        if _fail_simulated("STUB_FAIL_LLM"):
            raise ServiceError("LLM API недоступний (імітація збою STUB_FAIL_LLM)")
        return _stub_chat_completion(messages)
    return await asyncio.to_thread(_real_chat_completion, messages)


def _real_chat_completion(messages: list[dict]) -> dict[str, Any]:
    """Real POST to an OpenAI-compatible /chat/completions endpoint."""
    if not settings.llm_api_key:
        raise ServiceError("Не налаштовано LLM_API_KEY для реального виклику")
    try:
        import requests

        resp = requests.post(
            f"{settings.llm_base_url.rstrip('/')}/chat/completions",
            headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            json={"model": settings.llm_model, "messages": messages, "temperature": 0},
            timeout=60,
        )
        resp.raise_for_status()
        return resp.json()
    except requests.Timeout as exc:
        raise ServiceError("Час очікування відповіді LLM вичерпано") from exc
    except Exception as exc:
        raise ServiceError("Не вдалося виконати запит до LLM API") from exc


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)

MATCHED_ITEM_MAX_CHARS = 120


def _normalize_item(text: str) -> str:
    """Casefolded, whitespace-collapsed form used for de-duplication and set joins."""
    return " ".join(text.casefold().split())


def _sanitize_items(value: Any) -> list[str]:
    """Keep only clean requirement strings: drop junk, dedupe case-insensitively.

    Non-list payloads, non-strings, blank/NUL and over-long items are dropped
    (never fatal); the first spelling of a duplicate wins.
    """
    if not isinstance(value, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if not text or "\x00" in text or len(text) > MATCHED_ITEM_MAX_CHARS:
            continue
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            continue
        key = _normalize_item(text)
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def compute_match(
    candidate_skills: Any,
    required_skills: Any,
    llm_matched: Any = None,
) -> dict[str, Any]:
    """Deterministic backend scoring of required items against a candidate.

    matched/missing are subsets of required_skills (normalized, deduped);
    percent = round(100 * len(matched) / len(required)) or None when no
    requirements exist. A requirement counts as matched when its normalized
    form is in the candidate's own skills or in the sanitized LLM matched list.
    """
    required = _sanitize_items(required_skills)
    candidate_norm = {_normalize_item(s) for s in _sanitize_items(candidate_skills)}
    llm_norm = {_normalize_item(s) for s in _sanitize_items(llm_matched)}
    matched: list[str] = []
    missing: list[str] = []
    for item in required:
        (matched if _normalize_item(item) in candidate_norm or _normalize_item(item) in llm_norm else missing).append(item)
    percent = round(100 * len(matched) / len(required)) if required else None
    return {"matched": matched, "missing": missing, "percent": percent, "required_total": len(required)}


def parse_completion(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract {"match_score", "ai_summary", "matched", "missing"} from a chat.completion payload.

    Tolerates ```json fenced content and clamps the score into 0..100.
    Responses without matched/missing keys stay valid (backward compatibility)
    and yield empty sanitized lists; junk items inside them are dropped.
    """
    choices = payload.get("choices") if isinstance(payload, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise ServiceError("Некоректна відповідь LLM")
    if choices[0].get("finish_reason") not in (None, "stop"):
        raise ServiceError("LLM повернула незавершену відповідь")
    message = choices[0].get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str):
        raise ServiceError("Некоректна відповідь LLM")

    raw = content.strip()
    fenced = _FENCE_RE.search(raw)
    if fenced:
        raw = fenced.group(1).strip()

    try:
        data = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if match is None:
            raise ServiceError("LLM повернула некоректний JSON") from exc
        try:
            data = json.loads(match.group(0))
        except (ValueError, RecursionError) as exc:
            raise ServiceError("LLM повернула некоректний JSON") from exc
    if not isinstance(data, dict):
        raise ServiceError("LLM повернула некоректний JSON")

    value = data.get("match_score")
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ServiceError("LLM повернула некоректну оцінку")
    try:
        numeric = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ServiceError("LLM повернула некоректну оцінку") from exc
    if not math.isfinite(numeric):
        raise ServiceError("LLM повернула некоректну оцінку")
    summary = data.get("ai_summary")
    if not isinstance(summary, str) or not summary.strip() or "\x00" in summary:
        raise ServiceError("LLM не повернула коректного огляду")
    try:
        summary.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ServiceError("LLM не повернула коректного огляду") from exc

    return {
        "match_score": round(max(0, min(100, numeric))),
        "ai_summary": summary.strip(),
        "matched": _sanitize_items(data.get("matched")),
        # Kept for API-shape compatibility only: the storage path ignores this
        # list and recomputes missing deterministically from required minus matched (compute_match).
        "missing": _sanitize_items(data.get("missing")),
    }


# --------------------------------------------------------------------------
# STUB: deterministic, meaningful scoring
# --------------------------------------------------------------------------

def _stub_chat_completion(messages: list[dict]) -> dict[str, Any]:
    """Wrap deterministic text/skill overlap and experience in chat.completion.
    Half of responses are fenced with ```json to exercise the parser."""
    user = messages[-1]["content"]
    data = json.loads(user)
    left, right = data["candidate"], data["requirements"]

    a = {str(s).strip().lower() for s in (left.get("skills") or []) if str(s).strip()}
    b = {str(s).strip().lower() for s in (right.get("skills") or []) if str(s).strip()}
    union = a | b
    jaccard = len(a & b) / len(union) if union else 0.0
    shared = sorted(a & b)
    missing = sorted(b - a)

    ya, yb = left.get("experience_years"), right.get("experience_years")
    if isinstance(ya, int) and isinstance(yb, int) and max(ya, yb) > 0:
        exp_score = max(0.0, 1.0 - abs(ya - yb) / max(ya, yb))
    else:
        exp_score = 0.5  # unknown experience: neutral
    profile_score = 0.75 * jaccard + 0.25 * exp_score
    text_detail = None
    ta, tb = left.get("resume_text"), right.get("resume_text")
    if isinstance(ta, str) and ta.strip() and isinstance(tb, str) and tb.strip():
        # STUB shortcut: 50% Unicode token Jaccard + 50% profile score, not semantic LLM; upgrade with real API.
        tokens_a = set(re.findall(r"\w+", ta.casefold()))
        tokens_b = set(re.findall(r"\w+", tb.casefold()))
        text_union = tokens_a | tokens_b
        text_shared = len(tokens_a & tokens_b)
        text_jaccard = text_shared / len(text_union) if text_union else 0.0
        profile_score = 0.5 * profile_score + 0.5 * text_jaccard
        text_detail = f"Збіг тексту: {text_shared} із {len(text_union)} ({round(100 * text_jaccard)}%)"
    score = max(0, min(100, round(100 * profile_score)))

    parts = [f"Збіг навичок: {len(shared)} із {len(union)}"]
    if text_detail is not None:
        parts.append(text_detail)
    if shared:
        parts.append(f"спільні: {', '.join(shared)}")
    if missing:
        parts.append(f"бракує: {', '.join(missing)}")
    if isinstance(ya, int) or isinstance(yb, int):
        parts.append(f"досвід {ya if ya is not None else '?'} vs {yb if yb is not None else '?'} р.")
    summary = "; ".join(parts) + f". Підсумкова оцінка: {score}/100."

    body = {"match_score": score, "ai_summary": summary, "matched": shared, "missing": missing}
    body_json = json.dumps(body, ensure_ascii=False)
    if int(hashlib.sha256(user.encode()).hexdigest(), 16) % 2 == 0:
        body_json = f"```json\n{body_json}\n```"

    return {
        "id": f"chatcmpl-stub-{hashlib.sha256(user.encode()).hexdigest()[:12]}",
        "object": "chat.completion",
        "created": 0,
        "model": settings.llm_model or "stub-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": body_json},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": len(user) // 4, "completion_tokens": 32, "total_tokens": len(user) // 4 + 32},
    }
