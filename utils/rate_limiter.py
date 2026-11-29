"""Shared request throttling for sites with strict API limits (SoundCloud allows roughly 600 requests / 10 min).

* `HostRateLimiter` – one instance per site, shared by every worker: limits how many requests run at once, keeps a
  minimum gap between request starts and lets ONE worker's 429 pause ALL workers (no retry storms).
* `retry_after_from_exception` – honours the server's `Retry-After` header when the error carries one.
* `backoff_with_jitter` – exponential back-off with randomisation so workers do not retry in lock-step.
Qt-free and clock-injectable, so it is fully unit-testable.
"""
from __future__ import annotations

import random
import re
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, Iterator, Optional

MAX_BACKOFF = 120.0


def backoff_with_jitter(attempt: int, base: float = 2.0, cap: float = MAX_BACKOFF,
                        rng: Callable[[], float] = random.random) -> float:
    """base * 2^(attempt-1) capped at `cap`, then randomised to 50-100 % of that value."""
    raw = min(base * (2 ** max(0, attempt - 1)), cap)
    return raw * (0.5 + rng() / 2.0)


def parse_retry_after(value: Any, now: Optional[datetime] = None) -> Optional[float]:
    """`Retry-After` is either a number of seconds or an HTTP date. Returns seconds (>= 0) or None."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(\.\d+)?", text):
        return min(float(text), 3600.0)
    try:
        moment = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    seconds = (moment - (now or datetime.now(timezone.utc))).total_seconds()
    return min(max(seconds, 0.0), 3600.0)


def _headers_of(obj: Any) -> Optional[Any]:
    for holder in (obj, getattr(obj, "response", None)):
        headers = getattr(holder, "headers", None)
        if headers is not None:
            return headers
    return None


def retry_after_from_exception(error: BaseException) -> Optional[float]:
    """Look for a Retry-After header anywhere in the exception chain (yt-dlp wraps the HTTP error)."""
    seen = set()
    stack = [error]
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        headers = _headers_of(current)
        if headers is not None:
            try:
                value = headers.get("Retry-After") or headers.get("retry-after")
            except Exception:
                value = None
            seconds = parse_retry_after(value)
            if seconds is not None:
                return seconds
        exc_info = getattr(current, "exc_info", None)
        if exc_info and len(exc_info) > 1:
            stack.append(exc_info[1])
        stack.extend([current.__cause__, current.__context__])
    match = re.search(r"retry[- ]after[:= ]+(\d+)", str(error), re.IGNORECASE)
    return min(float(match.group(1)), 3600.0) if match else None


class HostRateLimiter:
    def __init__(self, min_interval: float = 0.5, max_concurrent: int = 2,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self.max_concurrent = max(1, int(max_concurrent))
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._slots = threading.Semaphore(self.max_concurrent)
        self._next_start = 0.0
        self._blocked_until = 0.0

    def configure(self, min_interval: Optional[float] = None, max_concurrent: Optional[int] = None) -> None:
        with self._lock:
            if min_interval is not None:
                self.min_interval = max(0.0, float(min_interval))
            if max_concurrent is not None and int(max_concurrent) != self.max_concurrent:
                self.max_concurrent = max(1, int(max_concurrent))
                self._slots = threading.Semaphore(self.max_concurrent)

    def penalize(self, seconds: float) -> None:
        """A request was rate limited: nobody starts a new request for `seconds` (the longest pause wins)."""
        with self._lock:
            self._blocked_until = max(self._blocked_until, self._clock() + max(0.0, seconds))

    @property
    def blocked_for(self) -> float:
        with self._lock:
            return max(0.0, self._blocked_until - self._clock())

    def _reserve(self) -> float:
        """Seconds the caller must wait before starting; reserves the next start slot."""
        with self._lock:
            now = self._clock()
            start = max(now, self._next_start, self._blocked_until)
            self._next_start = start + self.min_interval
            return start - now

    @contextmanager
    def acquire(self, should_stop: Optional[Callable[[], bool]] = None) -> Iterator[bool]:
        """`with limiter.acquire() as ok:` – ok is False when `should_stop()` became true while waiting."""
        self._slots.acquire()
        try:
            remaining = self._reserve()
            while remaining > 0:
                if should_stop is not None and should_stop():
                    yield False
                    return
                step = min(remaining, 0.25)
                self._sleep(step)
                remaining -= step
                remaining = max(remaining, self._blocked_until - self._clock(), 0.0) if remaining > 0 else 0.0
            yield not (should_stop is not None and should_stop())
        finally:
            self._slots.release()


_registry: Dict[str, HostRateLimiter] = {}
_registry_lock = threading.Lock()

# Defaults per site: (minimum seconds between request starts, simultaneous requests)
_DEFAULTS = {"soundcloud": (0.5, 2)}
_FALLBACK = (0.1, 4)


def limiter_for(key: str, min_interval: Optional[float] = None, max_concurrent: Optional[int] = None) -> HostRateLimiter:
    """The one shared limiter of a site (e.g. 'soundcloud'). Settings may override its defaults."""
    key = key.lower()
    with _registry_lock:
        limiter = _registry.get(key)
        if limiter is None:
            interval, workers = _DEFAULTS.get(key, _FALLBACK)
            limiter = _registry[key] = HostRateLimiter(interval, workers)
    if min_interval is not None or max_concurrent is not None:
        limiter.configure(min_interval, max_concurrent)
    return limiter
