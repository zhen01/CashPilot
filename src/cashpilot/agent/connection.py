"""OpenAI connection checks and error classification (BYOK support).

Nothing here ever includes an API key in a message: messages are fixed strings
chosen by error class, never the provider's own error text.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SUPPORTED_MODELS = ("gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1")

CONNECT_TIMEOUT_SECONDS = 10.0
REDACTED = "[redacted]"


@dataclass(frozen=True)
class ConnectionResult:
    ok: bool
    code: str  # ok | empty_key | invalid_key | permission_denied | model_not_found | rate_limited | timeout | network | unknown
    message: str


def scrub(text: str, secrets: Any = ()) -> str:
    """Remove every secret string from `text`."""
    for secret in secrets or ():
        if isinstance(secret, str) and len(secret) >= 4:
            text = text.replace(secret, REDACTED)
    return text


def _status(exc: BaseException) -> int | None:
    status = getattr(exc, "status_code", None)
    return status if isinstance(status, int) else None


def _is_quota(exc: BaseException) -> bool:
    body = getattr(exc, "body", None)
    error = body.get("error", body) if isinstance(body, dict) else {}
    code = getattr(exc, "code", None) or (error.get("code") if isinstance(error, dict) else None)
    return code == "insufficient_quota" or "insufficient_quota" in str(exc).lower() or "exceeded your current quota" in str(exc).lower()


def classify_error(exc: BaseException) -> tuple[str, str]:
    """Map any exception from the OpenAI SDK (or the network) to (code, friendly message)."""
    names = {cls.__name__ for cls in type(exc).__mro__}
    status = _status(exc)
    if "APITimeoutError" in names or isinstance(exc, TimeoutError):
        return "timeout", "OpenAI did not answer in time. Try again."
    if "AuthenticationError" in names or status == 401:
        return "invalid_key", "OpenAI rejected this API key. Check that it is correct and has not been revoked."
    if "PermissionDeniedError" in names or status == 403:
        return "permission_denied", "This key is not allowed to use that model or API. Check the key's project permissions."
    if "NotFoundError" in names or status == 404:
        return "model_not_found", "That model was not found or is not available to this key. Choose another model."
    if "RateLimitError" in names or status == 429:
        if _is_quota(exc):
            return "rate_limited", "OpenAI quota exceeded for this key. Check the plan, billing, or usage limits."
        return "rate_limited", "OpenAI rate limit reached. Wait a moment and try again."
    if "APIConnectionError" in names or isinstance(exc, (ConnectionError, OSError)):
        return "network", "Could not reach OpenAI. Check the network connection."
    if isinstance(exc, ImportError):
        return "unknown", "The OpenAI client library is not installed, so the LLM is unavailable."
    if status is not None:
        return "unknown", f"OpenAI returned an error (HTTP {status})."
    return "unknown", f"Unexpected error talking to OpenAI ({type(exc).__name__})."


def make_client(api_key: str, timeout: float = 30.0, max_retries: int = 1) -> Any:
    """Build an OpenAI client from exactly this key. Raises ImportError if the SDK is missing."""
    from openai import OpenAI  # lazy: the SDK is optional

    return OpenAI(api_key=api_key, timeout=timeout, max_retries=max_retries)


def test_connection(api_key: str, model: str, client: Any | None = None) -> ConnectionResult:
    """Check a key/model pair with one 1-token chat completion. Never raises."""
    try:
        key = api_key.strip() if isinstance(api_key, str) else ""
        if not key:
            return ConnectionResult(False, "empty_key", "Enter an OpenAI API key.")
        if client is None:
            client = make_client(key, timeout=CONNECT_TIMEOUT_SECONDS, max_retries=0)
        client.chat.completions.create(model=model, messages=[{"role": "user", "content": "ping"}], max_tokens=1)
        return ConnectionResult(True, "ok", f"Connected. This key works with {model}.")
    except Exception as exc:  # contract: never raise
        try:
            code, message = classify_error(exc)
            return ConnectionResult(False, code, scrub(message, [api_key]))
        except Exception:
            return ConnectionResult(False, "unknown", "Unexpected error talking to OpenAI.")


test_connection.__test__ = False  # not a pytest test, despite the name
