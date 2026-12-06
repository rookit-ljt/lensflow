"""Thread-safe in-memory sliding-window rate limiter for API endpoints."""

from __future__ import annotations

import math
import threading
import time
from collections import defaultdict, deque
from collections.abc import Callable

from fastapi import Depends, HTTPException, Request, status

from .auth import CurrentUser
from .config import Settings, get_settings


class SlidingWindowRateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._checks = 0

    def check(self, key: str, *, limit: int, window_seconds: int) -> int | None:
        """Record a request if under limit; return retry_after seconds when blocked."""
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            self._checks += 1
            if self._checks % 512 == 0:
                self._prune(cutoff)
            bucket = self._hits[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, math.ceil(bucket[0] + window_seconds - now))
                return retry_after
            bucket.append(now)
            return None

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
            self._checks = 0

    def _prune(self, oldest_cutoff: float) -> None:
        stale = [key for key, bucket in self._hits.items() if not bucket or bucket[-1] <= oldest_cutoff]
        for key in stale:
            del self._hits[key]


_RATE_LIMITER = SlidingWindowRateLimiter()


def reset_rate_limiter() -> None:
    _RATE_LIMITER.reset()


def extract_client_ip(request: Request, settings: Settings) -> str:
    remote = request.client.host if request.client else ""
    if settings.trust_proxy_headers and remote in {"", "127.0.0.1", "::1", "localhost"}:
        forwarded_for = request.headers.get("x-forwarded-for", "").strip()
        if forwarded_for:
            first = forwarded_for.split(",", 1)[0].strip()
            if first:
                return first
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip
    return remote or "unknown"


def rate_limit_by_ip(
    scope: str,
    *,
    limit: int,
    window_seconds: int,
    detail: str = "请求过于频繁，请稍后再试",
) -> Callable[[Request], None]:
    def dependency(request: Request) -> None:
        settings = get_settings()
        if not settings.rate_limit_enabled:
            return
        ip = extract_client_ip(request, settings)
        retry_after = _RATE_LIMITER.check(
            f"{scope}:ip:{ip}",
            limit=limit,
            window_seconds=window_seconds,
        )
        if retry_after is not None:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=detail,
                headers={"Retry-After": str(retry_after)},
            )

    return Depends(dependency)


def rate_limit_by_user(
    scope: str,
    *,
    limit: int,
    window_seconds: int,
    detail: str = "操作过于频繁，请稍后再试",
) -> Callable[[Request, CurrentUser], None]:
    def dependency(request: Request, user: CurrentUser) -> None:
        settings = get_settings()
        if not settings.rate_limit_enabled:
            return
        retry_after = _RATE_LIMITER.check(
            f"{scope}:user:{user.id}",
            limit=limit,
            window_seconds=window_seconds,
        )
        if retry_after is not None:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=detail,
                headers={"Retry-After": str(retry_after)},
            )

    return Depends(dependency)
