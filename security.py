"""
security.py - Authentication, input sanitization, path-safety and rate limiting.
"""
import re
import time
import uuid
import hmac
import logging
from collections import defaultdict, deque
from pathlib import Path

from fastapi import Header, HTTPException, Request

from config import settings

logger = logging.getLogger("zeeflix.security")

# Only allow these extensions on input (defense-in-depth; real validation is via ffprobe).
ALLOWED_INPUT_EXTENSIONS = {
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".mpeg", ".mpg",
    ".mts", ".m2ts", ".ts", ".flv", ".wmv", ".3gp",
}

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_\-.]")


def generate_job_id() -> str:
    return uuid.uuid4().hex


def safe_temp_filename(original_filename: str) -> str:
    """
    Produce a randomized, collision-free filename that preserves only a safe
    extension from the original name. Never trust the original name for
    anything beyond its extension.
    """
    suffix = Path(original_filename or "").suffix.lower()
    suffix = _SAFE_NAME_RE.sub("", suffix)
    if suffix not in ALLOWED_INPUT_EXTENSIONS:
        # Keep a generic extension; real content type is validated via ffprobe later.
        suffix = ".bin"
    return f"{uuid.uuid4().hex}{suffix}"


def resolve_within(base_dir: str, candidate: str) -> Path:
    """
    Resolve `candidate` as a path inside `base_dir`, raising if it would
    escape the base directory (path traversal protection).
    """
    base = Path(base_dir).resolve()
    target = (base / candidate).resolve()
    if base not in target.parents and target != base:
        raise HTTPException(status_code=400, detail="Invalid path")
    return target


def validate_extension(filename: str) -> bool:
    suffix = Path(filename or "").suffix.lower()
    return suffix in ALLOWED_INPUT_EXTENSIONS


# ---------------------------------------------------------------------------
# API key authentication for clients calling OUR API (e.g. the Android app).
# ---------------------------------------------------------------------------
def require_api_key(x_api_key: str = Header(default=None)):
    """
    FastAPI dependency. If CONVERTER_API_KEY is configured, every request
    must present a matching X-API-Key header. If it's not configured, the
    service runs open (useful only for local development) and logs a warning
    once at startup — see main.py.
    """
    if not settings.CONVERTER_API_KEY:
        return True
    if not x_api_key or not hmac.compare_digest(x_api_key, settings.CONVERTER_API_KEY):
        raise HTTPException(status_code=401, detail="Invalid or missing API key")
    return True


# ---------------------------------------------------------------------------
# Simple in-memory sliding-window rate limiter (per client IP).
# Good enough for a single-instance Space; swap for Redis if you scale out.
# ---------------------------------------------------------------------------
class RateLimiter:
    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._hits: dict[str, deque] = defaultdict(deque)

    def check(self, key: str):
        now = time.time()
        window = self._hits[key]
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= self.per_minute:
            raise HTTPException(status_code=429, detail="Rate limit exceeded. Try again shortly.")
        window.append(now)


rate_limiter = RateLimiter(settings.RATE_LIMIT_PER_MINUTE)


def rate_limit_dependency(request: Request):
    client_ip = request.client.host if request.client else "unknown"
    rate_limiter.check(client_ip)
    return True


def redact_secrets(text: str) -> str:
    """Strip any accidental occurrence of configured secrets from a string before logging."""
    out = text
    for secret in (settings.DROPLINK_API_KEY, settings.CONVERTER_API_KEY):
        if secret:
            out = out.replace(secret, "***REDACTED***")
    return out
