"""Authentication and rate limiting for the WoW Forever AH server.

MIT License. Framework-agnostic (no FastAPI import): callers translate
`AuthError` / `RateLimitExceeded` into HTTP responses via their `status_code`,
`detail` and `headers` attributes.

Environment:
  INGEST_API_KEY            single ingest key (legacy, still supported)
  INGEST_API_KEYS           comma-separated extra keys, optionally labelled:
                            "guildA=secret1, uploader2:secret2, plainsecret3"
  RATE_LIMIT_PER_MIN        ingest/write limit per client (default 120)
  RATE_LIMIT_READ_PER_MIN   read limit per client (default 300)
  RATE_LIMIT_DISABLED       "1"/"true" disables limiting
  TRUST_PROXY_HEADERS       "1"/"true" to use X-Forwarded-For / CF-Connecting-IP
                            (enable only when running behind cloudflared/a proxy)
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import math
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Mapping, Optional

log = logging.getLogger("wow_forever_ah.auth")

OPEN_MODE_WARNING = (
    "INGEST_API_KEY / INGEST_API_KEYS are not set: ingest and watchlist writes are OPEN to anyone. "
    "Set a key before exposing this server beyond localhost/LAN."
)


class AuthError(Exception):
    status_code = 401

    def __init__(self, detail: str = "invalid or missing ingest token"):
        super().__init__(detail)
        self.detail = detail
        self.headers = {"WWW-Authenticate": "Bearer"}


class RateLimitExceeded(Exception):
    status_code = 429

    def __init__(self, retry_after: float, limit: int, scope: str):
        super().__init__(f"rate limit exceeded ({limit}/min for {scope})")
        self.detail = f"rate limit exceeded ({limit}/min for {scope})"
        self.retry_after = max(1, int(math.ceil(retry_after)))
        self.limit = limit
        self.scope = scope
        self.headers = {"Retry-After": str(self.retry_after)}


def _truthy(v: Optional[str]) -> bool:
    return str(v or "").strip().lower() in {"1", "true", "yes", "on"}


def _fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


@dataclass
class KeyRegistry:
    """Maps configured API keys to labels. Lookups are constant-time."""
    keys: dict[str, str] = field(default_factory=dict)  # key -> label
    enrolled: dict[str, str] = field(default_factory=dict)  # sha256 hex -> contributor label

    @property
    def open_mode(self) -> bool:
        return not self.keys

    @property
    def labels(self) -> list[str]:
        return sorted(set(self.keys.values()))

    def match(self, token: Optional[str]) -> Optional[str]:
        if not token:
            return None
        raw = token.encode("utf-8")
        found = None
        for k, label in self.keys.items():
            if hmac.compare_digest(k.encode("utf-8"), raw):
                found = label
        if found is None:
            found = self.enrolled.get(hashlib.sha256(raw).hexdigest())
        return found


def load_keys(env: Optional[Mapping[str, str]] = None) -> KeyRegistry:
    env = os.environ if env is None else env
    reg = KeyRegistry()
    single = (env.get("INGEST_API_KEY") or "").strip()
    if single:
        reg.keys[single] = "default"
    raw = env.get("INGEST_API_KEYS") or ""
    for i, part in enumerate(p.strip() for p in raw.split(",")):
        if not part:
            continue
        label, key = None, part
        for sep in ("=", ":"):
            if sep in part:
                left, right = part.split(sep, 1)
                left, right = left.strip(), right.strip()
                if left and right and len(left) <= 64:
                    label, key = left, right
                break
        if key:
            reg.keys[key] = label or f"key{i + 1}-{_fingerprint(key)[:6]}"
    return reg


def extract_token(authorization: Optional[str] = None, x_api_key: Optional[str] = None) -> Optional[str]:
    if authorization:
        a = authorization.strip()
        if a.lower().startswith("bearer "):
            tok = a[7:].strip()
            if tok:
                return tok
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    return None


@dataclass
class AuthResult:
    ok: bool
    open_mode: bool
    label: Optional[str] = None          # which configured key matched (never the key itself)
    key_fingerprint: Optional[str] = None
    warning: Optional[str] = None


class Authenticator:
    """Validates Bearer / X-API-Key credentials against configured ingest keys."""

    def __init__(self, registry: Optional[KeyRegistry] = None, env: Optional[Mapping[str, str]] = None):
        self.registry = registry if registry is not None else load_keys(env)
        self._warned = False
        if self.registry.open_mode:
            log.warning(OPEN_MODE_WARNING)

    def reload(self, env: Optional[Mapping[str, str]] = None) -> None:
        self.registry = load_keys(env)

    @property
    def open_mode(self) -> bool:
        return self.registry.open_mode

    @property
    def warning(self) -> Optional[str]:
        return OPEN_MODE_WARNING if self.open_mode else None

    def status(self) -> dict:
        labels = list(self.registry.labels)
        for label in self.registry.enrolled.values():
            if label not in labels:
                labels.append(label)
        return {"ingest_auth": not self.open_mode, "open_mode": self.open_mode,
                "configured_keys": len(self.registry.keys), "enrolled_keys": len(self.registry.enrolled),
                "key_labels": labels, "warning": self.warning}

    def identify(self, authorization: Optional[str] = None, x_api_key: Optional[str] = None) -> AuthResult:
        """Return who is calling without raising. In open mode ok=True."""
        tok = extract_token(authorization, x_api_key)
        if self.open_mode:
            return AuthResult(True, True, label=None,
                              key_fingerprint=_fingerprint(tok) if tok else None, warning=OPEN_MODE_WARNING)
        label = self.registry.match(tok)
        if label is None:
            return AuthResult(False, False)
        return AuthResult(True, False, label=label, key_fingerprint=_fingerprint(tok or ""))

    def require(self, authorization: Optional[str] = None, x_api_key: Optional[str] = None) -> AuthResult:
        """Like identify(), but raises AuthError (401) when a key is configured and not matched."""
        res = self.identify(authorization, x_api_key)
        if not res.ok:
            raise AuthError()
        return res

    def check(self, authorization: Optional[str] = None, x_api_key: Optional[str] = None) -> None:
        """Drop-in replacement for the legacy check_auth(authorization, x_api_key)."""
        self.require(authorization, x_api_key)


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window (log) limiter, keyed per client."""

    def __init__(self, window_sec: float = 60.0, max_clients: int = 50_000):
        self.window = float(window_sec)
        self.max_clients = max_clients
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()
        self._last_gc = time.monotonic()

    def _gc(self, now: float) -> None:
        if now - self._last_gc < self.window and len(self._hits) < self.max_clients:
            return
        self._last_gc = now
        cutoff = now - self.window
        for k in [k for k, q in self._hits.items() if not q or q[-1] <= cutoff]:
            del self._hits[k]
        if len(self._hits) > self.max_clients:  # shed oldest clients under abuse
            for k in sorted(self._hits, key=lambda k: self._hits[k][-1])[: len(self._hits) - self.max_clients]:
                del self._hits[k]

    def hit(self, client: str, limit: int, now: Optional[float] = None) -> tuple[bool, int, float]:
        """Record a request. Returns (allowed, remaining, retry_after_seconds)."""
        if limit <= 0:
            return True, 0, 0.0
        now = time.monotonic() if now is None else now
        cutoff = now - self.window
        with self._lock:
            self._gc(now)
            q = self._hits.setdefault(client, deque())
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= limit:
                return False, 0, max(0.0, q[0] + self.window - now)
            q.append(now)
            return True, limit - len(q), 0.0

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


def _int_env(env: Mapping[str, str], name: str, default: int) -> int:
    try:
        return int(str(env.get(name, default)).strip())
    except (TypeError, ValueError):
        return default


def client_ip(client_host: Optional[str], headers: Optional[Mapping[str, str]] = None,
              trust_proxy: Optional[bool] = None) -> str:
    if trust_proxy is None:
        trust_proxy = _truthy(os.environ.get("TRUST_PROXY_HEADERS"))
    if trust_proxy and headers:
        h = {k.lower(): v for k, v in headers.items()}
        for name in ("cf-connecting-ip", "x-real-ip", "x-forwarded-for"):
            v = h.get(name)
            if v:
                return v.split(",")[0].strip()
    return client_host or "unknown"


class RateLimiter:
    """Per-client limiter with separate ingest/write and read budgets.

    Client identity = API key label/fingerprint when a valid key was presented, else client IP.
    """

    def __init__(self, env: Optional[Mapping[str, str]] = None, window_sec: float = 60.0):
        env = os.environ if env is None else env
        self.ingest_per_min = _int_env(env, "RATE_LIMIT_PER_MIN", 120)
        self.read_per_min = _int_env(env, "RATE_LIMIT_READ_PER_MIN", 300)
        self.enroll_per_min = _int_env(env, "ENROLL_PER_MIN", 6)
        self.disabled = _truthy(env.get("RATE_LIMIT_DISABLED"))
        self.limiter = SlidingWindowRateLimiter(window_sec)

    @staticmethod
    def identity(ip: Optional[str], auth: Optional[AuthResult] = None) -> str:
        if auth is not None and auth.ok and not auth.open_mode and auth.key_fingerprint:
            return f"key:{auth.label}:{auth.key_fingerprint}"
        return f"ip:{ip or 'unknown'}"

    def limit_for(self, scope: str) -> int:
        if scope == "enroll":
            return self.enroll_per_min
        return self.ingest_per_min if scope in ("ingest", "write") else self.read_per_min

    def check(self, client: str, scope: str = "read") -> dict:
        """Raise RateLimitExceeded (429) if over budget; else return limit info."""
        limit = self.limit_for(scope)
        if self.disabled:
            return {"limit": limit, "remaining": limit, "scope": scope, "disabled": True}
        ok, remaining, retry = self.limiter.hit(f"{scope}:{client}", limit)
        if not ok:
            raise RateLimitExceeded(retry, limit, scope)
        return {"limit": limit, "remaining": remaining, "scope": scope, "disabled": False}


_default_auth: Optional[Authenticator] = None
_default_limiter: Optional[RateLimiter] = None


def get_authenticator() -> Authenticator:
    global _default_auth
    if _default_auth is None:
        _default_auth = Authenticator()
    return _default_auth


def get_rate_limiter() -> RateLimiter:
    global _default_limiter
    if _default_limiter is None:
        _default_limiter = RateLimiter()
    return _default_limiter


def check_auth(authorization: Optional[str] = None, x_api_key: Optional[str] = None) -> AuthResult:
    """Module-level convenience: raises AuthError on failure."""
    return get_authenticator().require(authorization, x_api_key)


__all__ = [
    "AuthError", "RateLimitExceeded", "AuthResult", "KeyRegistry", "Authenticator",
    "SlidingWindowRateLimiter", "RateLimiter", "load_keys", "extract_token", "client_ip",
    "get_authenticator", "get_rate_limiter", "check_auth", "OPEN_MODE_WARNING",
]
