from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import time
from collections import OrderedDict, deque
from threading import Lock


ALLOWED_ACCENTS = {"US", "UK", "IN", "MX", "CN", "Other"}
ALLOWED_GENDERS = {"M", "F", "X"}
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]")


def generate_upload_token() -> str:
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def verify_token_hash(token: str, expected_hash: str) -> bool:
    if not token or not expected_hash:
        return False
    provided_digest = hashlib.sha256(token.encode("utf-8")).hexdigest().encode("ascii")
    expected_bytes = expected_hash.encode("utf-8", errors="replace")
    return hmac.compare_digest(provided_digest, expected_bytes)


def verify_secret(provided: str, expected: str) -> bool:
    """Constant-time UTF-8 safe secret check without leaking secret length or crashing on non-ASCII."""
    if not provided or not expected:
        return False
    d1 = hashlib.sha256(provided.encode("utf-8")).digest()
    d2 = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(d1, d2)


def sanitize_speaker_name(raw: str | None) -> str:
    if not raw:
        return "anon"
    cleaned = SAFE_NAME_RE.sub("", raw.strip()).lstrip("-")[:24]
    return cleaned or "anon"


def sanitize_short_text(raw: str | None, max_len: int = 24) -> str | None:
    if not raw:
        return None
    cleaned = " ".join(raw.strip().split())[:max_len]
    return cleaned or None


def is_valid_session_id(session_id: str) -> bool:
    return bool(session_id and UUID_RE.fullmatch(session_id))


def extract_bearer_token(auth_header: str | None) -> str:
    if not auth_header:
        return ""
    parts = auth_header.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return ""


def extract_client_ip(
    xff_header: str | None,
    direct_host: str | None,
    trusted_proxy_hops: int = 0,
) -> str:
    """Extract client IP safely from the right side of X-Forwarded-For when behind a trusted proxy."""
    if trusted_proxy_hops > 0 and xff_header:
        parts = [p.strip() for p in xff_header.split(",") if p.strip()]
        if parts:
            idx = max(0, len(parts) - trusted_proxy_hops)
            return parts[idx]
    return direct_host or "unknown"


class SlidingWindowRateLimiter:
    """Thread-safe bounded-memory sliding window rate limiter with LRU & periodic expiry eviction."""

    def __init__(self, max_requests: int, window_seconds: int = 3600, max_keys: int = 4096) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.max_keys = max_keys
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = Lock()
        self._ops = 0

    def allow(self, key: str) -> bool:
        if self.max_requests <= 0:
            return True
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            self._ops += 1
            if self._ops % 256 == 0:
                self._sweep_expired(cutoff)

            q = self._hits.get(key)
            if q is not None:
                while q and q[0] <= cutoff:
                    q.popleft()
                self._hits.move_to_end(key)
            else:
                if len(self._hits) >= self.max_keys:
                    self._sweep_expired(cutoff)
                    while len(self._hits) >= self.max_keys:
                        self._hits.popitem(last=False)
                q = deque()
                self._hits[key] = q

            if len(q) >= self.max_requests:
                return False
            q.append(now)
            return True

    def _sweep_expired(self, cutoff: float) -> None:
        stale_keys = []
        for k, q in self._hits.items():
            while q and q[0] <= cutoff:
                q.popleft()
            if not q:
                stale_keys.append(k)
        for k in stale_keys:
            self._hits.pop(k, None)
