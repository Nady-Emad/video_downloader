"""Identity for background analysis requests, so an old worker can never update the screen of a newer one."""
from __future__ import annotations

import itertools
import threading


class RequestGate:
    """Every analysis gets a fresh id. Only the latest id is "current"; `invalidate` makes all of them stale."""

    def __init__(self) -> None:
        self._counter = itertools.count(1)
        self._lock = threading.Lock()
        self._current = 0
        self._url = ""

    def begin(self, url: str) -> int:
        with self._lock:
            self._current = next(self._counter)
            self._url = url
            return self._current

    def invalidate(self) -> None:
        with self._lock:
            self._current = next(self._counter)       # nothing issued before this call is current any more
            self._url = ""

    def is_current(self, request_id: int, url: str = "") -> bool:
        with self._lock:
            return request_id == self._current and (not url or url == self._url)

    @property
    def current(self) -> int:
        with self._lock:
            return self._current

    @property
    def url(self) -> str:
        with self._lock:
            return self._url


class WorkerRegistry:
    """Owns the background analysis workers (QThreads) for their whole life.

    * Every worker is held by a strong reference from `track()` until its thread has finished (`release()`), so Python
      can never collect it while it runs.
    * `release()` forgets the worker FIRST and tells the caller whether it may still be touched; the caller then does
      `deleteLater()` as the very last action. Nothing is used after that.
    * At most one resolver is current. Starting another (or `stop_resolver()`) signals the old one to stop and
      detaches its signals; it keeps running only until it notices the flag.
    * `is_deleted` answers "has the C++ object behind this wrapper been destroyed?" (sip.isdeleted in the app)."""

    def __init__(self, is_deleted=lambda obj: False) -> None:
        self._is_deleted = is_deleted
        self._workers: list = []
        self._resolver = None

    # -- bookkeeping
    def track(self, worker, resolver: bool = False) -> None:
        self._workers.append(worker)
        if resolver:
            self._resolver = worker

    def release(self, worker) -> bool:
        """The worker's thread ended. Returns True when it is safe to call deleteLater() on it (and nothing else)."""
        if worker is None or self._is_deleted(worker):
            self._workers = [w for w in self._workers if not self._is_deleted(w)]
            return False
        if worker in self._workers:
            self._workers.remove(worker)
        if worker is self._resolver:
            self._resolver = None
        return True

    def _live(self) -> list:
        return [w for w in self._workers if not self._is_deleted(w)]

    def __bool__(self) -> bool:
        return bool(self._live())

    def running(self, url: str, kind: type) -> bool:
        return any(getattr(w, "url", None) == url and isinstance(w, kind) and w.isRunning() for w in self._live())

    # -- the resolver
    @property
    def resolver(self):
        return None if self._resolver is None or self._is_deleted(self._resolver) else self._resolver

    def stop_resolver(self) -> None:
        worker, self._resolver = self._resolver, None
        if worker is None or self._is_deleted(worker):
            return
        worker.stop()
        for name in ("entry_updated", "progress", "summary", "log_message"):
            try:
                getattr(worker, name).disconnect()
            except (TypeError, RuntimeError):
                pass                                      # nothing was connected

    def wait_all(self, timeout_ms: int = 3000) -> None:
        self.stop_resolver()
        for worker in self._live():
            worker.wait(timeout_ms)
