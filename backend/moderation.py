"""AI-based content moderation for Flush or Pass reviews (Sprint 5, Task #59)."""

from __future__ import annotations

import json
import os
import re
import socket
import time
import urllib.error
import urllib.request
from typing import Any

ALLOWED_STATUSES = ("approved", "pending", "rejected")
DEFAULT_PROVIDER = "gemini"
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_GROQ_MODEL = "llama-3.1-8b-instant"
DEFAULT_TIMEOUT_SECONDS = 30.0

_SENSITIVE_USER_KEYS = frozenset({
    "email",
    "password",
    "token",
    "access_token",
    "refresh_token",
    "secret",
    "phone",
    "ip",
    "ip_address",
})


def _elapsed_ms(start_time: float) -> int:
    return max(0, int((time.monotonic() - start_time) * 1000))


def _get_timeout_seconds() -> float:
    raw = os.environ.get("MODERATION_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = float(raw)
        return value if value > 0 else DEFAULT_TIMEOUT_SECONDS
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS


def _normalize_status(raw_status: Any) -> tuple[str, bool]:
    """Normalize any model status into ('approved' | 'pending' | 'rejected', is_valid)."""
    if isinstance(raw_status, str):
        cleaned = raw_status.strip().lower()
        if cleaned in ALLOWED_STATUSES:
            return cleaned, True
    return "pending", False


def _sanitize_user_context(user_context: Any) -> Any:
    """Strip potentially sensitive fields from user_context before sending to external AI."""
    if not isinstance(user_context, dict):
        return user_context
    return {
        k: v
        for k, v in user_context.items()
        if str(k).strip().lower() not in _SENSITIVE_USER_KEYS
    }


def _build_moderation_context(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract and normalize the full review context for moderation."""
    raw_text = payload.get("text")
    text = raw_text.strip() if isinstance(raw_text, str) else ""

    return {
        "text": text or None,
        "rating": payload.get("rating"),
        "flush_or_pass": payload.get("flush_or_pass"),
        "topics": payload.get("topics"),
        "restroom_context": payload.get("restroom_context"),
        "user_context": _sanitize_user_context(payload.get("user_context")),
    }


def _build_prompt(context: dict[str, Any]) -> str:
    """Build a structured JSON-only moderation prompt for the AI provider."""
    context_json = json.dumps(context, ensure_ascii=False)
    return (
        "You are a content moderator for 'Flush or Pass', a public restroom map and review app "
        "(reviews may be in Hebrew or English).\n"
        "Evaluate the following review submission context and decide one status:\n"
        "- 'approved': legitimate restroom review (including reviews with no text, or negative feedback "
        "about cleanliness/supplies without abuse).\n"
        "- 'rejected': hate speech, harassment, slurs, profanity, spam/ads/links, gibberish/trolling, "
        "personal info/doxxing, or clearly malicious content.\n"
        "- 'pending': borderline or ambiguous content requiring human review.\n\n"
        f"Review context JSON:\n{context_json}\n\n"
        "Respond ONLY with a valid JSON object matching this exact schema:\n"
        '{"status": "approved" | "pending" | "rejected", "reason": "<short_reason_code_or_summary>"}'
    )


def _extract_json_object(raw_text: str) -> dict[str, Any] | None:
    """Parse JSON directly or extract the first JSON object from wrapped model output."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        return None

    cleaned = raw_text.strip()
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass

    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not match:
        return None
    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _post_json(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float) -> dict[str, Any]:
    """Send an HTTP POST JSON request using urllib and return parsed JSON."""
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url=url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw_response = resp.read().decode("utf-8")
    parsed = json.loads(raw_response)
    if not isinstance(parsed, dict):
        raise ValueError("Unexpected non-object JSON response")
    return parsed


def _call_gemini(prompt: str, api_key: str, timeout: float) -> dict[str, Any] | None:
    model = (
        os.environ.get("MODERATION_MODEL")
        or os.environ.get("GEMINI_MODEL")
        or DEFAULT_GEMINI_MODEL
    ).strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.0,
            "responseMimeType": "application/json",
        },
    }
    response_json = _post_json(url, headers, body, timeout)
    candidates = response_json.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return None
    content = candidates[0].get("content", {})
    parts = content.get("parts", [])
    if not isinstance(parts, list) or not parts:
        return None
    text = parts[0].get("text", "")
    return _extract_json_object(text)


def _call_groq(prompt: str, api_key: str, timeout: float) -> dict[str, Any] | None:
    model = (
        os.environ.get("MODERATION_MODEL")
        or os.environ.get("GROQ_MODEL")
        or DEFAULT_GROQ_MODEL
    ).strip()
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "FlushOrPass-Moderation/1.0",
    }
    body = {
        "model": model,
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": "Return only valid JSON with keys: status, reason."},
            {"role": "user", "content": prompt},
        ],
    }
    response_json = _post_json(url, headers, body, timeout)
    choices = response_json.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    message = choices[0].get("message", {})
    content = message.get("content", "")
    return _extract_json_object(content)


def _fallback_result(reason: str, provider: str, start_time: float) -> dict[str, Any]:
    return {
        "status": "pending",
        "reason": reason,
        "provider": provider,
        "latency_ms": _elapsed_ms(start_time),
    }


def moderate_review(payload: dict[str, Any]) -> dict[str, Any]:
    """Moderate a review submission using the configured free AI provider.

    Always returns a dict with:
    - status: 'approved' | 'pending' | 'rejected'
    - reason: str
    - provider: str
    - latency_ms: int
    """
    start_time = time.monotonic()
    provider = os.environ.get("MODERATION_PROVIDER", DEFAULT_PROVIDER).strip().lower() or DEFAULT_PROVIDER

    if provider not in ("gemini", "groq"):
        return _fallback_result("unsupported_provider", provider, start_time)

    api_key_env = "GEMINI_API_KEY" if provider == "gemini" else "GROQ_API_KEY"
    api_key = os.environ.get(api_key_env, "").strip()
    if not api_key:
        return _fallback_result("missing_api_key", provider, start_time)

    safe_payload = payload if isinstance(payload, dict) else {}
    context = _build_moderation_context(safe_payload)
    prompt = _build_prompt(context)
    timeout = _get_timeout_seconds()

    try:
        raw_result = (
            _call_gemini(prompt, api_key, timeout)
            if provider == "gemini"
            else _call_groq(prompt, api_key, timeout)
        )
    except (TimeoutError, socket.timeout):
        return _fallback_result("moderation_timeout_fallback", provider, start_time)
    except urllib.error.HTTPError:
        return _fallback_result("moderation_http_fallback", provider, start_time)
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (TimeoutError, socket.timeout)):
            return _fallback_result("moderation_timeout_fallback", provider, start_time)
        return _fallback_result("moderation_network_fallback", provider, start_time)
    except (ValueError, KeyError, IndexError, TypeError):
        return _fallback_result("moderation_parse_fallback", provider, start_time)
    except Exception:
        return _fallback_result("moderation_unexpected_fallback", provider, start_time)

    if not isinstance(raw_result, dict):
        return _fallback_result("moderation_parse_fallback", provider, start_time)

    status, is_valid = _normalize_status(raw_result.get("status"))
    raw_reason = raw_result.get("reason")
    reason = str(raw_reason).strip() if raw_reason else ""

    if not is_valid:
        reason = reason or "moderation_invalid_status_fallback"
    elif not reason:
        reason = f"ai_{status}"

    return {
        "status": status,
        "reason": reason,
        "provider": provider,
        "latency_ms": _elapsed_ms(start_time),
    }
