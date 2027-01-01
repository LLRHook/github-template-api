"""One process-local, owner-scoped portfolio snapshot per upstream resource."""

from collections import deque
from concurrent.futures import Future, TimeoutError as WaitTimeout
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
import threading
import time


class GitHubAPIError(Exception):
    """An upstream request failed or could not yield a complete snapshot."""


class GitHubTimeoutError(GitHubAPIError):
    """A request or refresh exceeded its time budget."""


class IncompletePagination(GitHubAPIError):
    def __init__(self, message, rows):
        super().__init__(message)
        self.rows = rows


@dataclass(frozen=True)
class Snapshot:
    data: list
    last_updated: datetime | None
    cached: bool = False
    stale: bool = False
    partial: bool = False

    # replace() shares these indexes only within the same published generation.
    # Only fixed orderings and one name index are stored. Never cache user filters.
    _views: dict = field(default_factory=dict, repr=False, compare=False)
    _view_lock: object = field(default_factory=threading.Lock, repr=False, compare=False)

    def _view(self, name, build):
        with self._view_lock:
            if name not in self._views:
                self._views[name] = build()
            return self._views[name]

    def ordered(self, name, key, reverse=True):
        return self._view((name, reverse), lambda: tuple(sorted(self.data, key=key, reverse=reverse)))

    def find_project(self, name):
        index = self._view('name', lambda: {row['name'].lower(): row for row in self.data})
        return index.get(name.lower())

    def as_tuple(self):
        if self.partial:
            raise GitHubAPIError('Incomplete repository list')
        return self.data, self.cached, self.last_updated

    def metadata(self):
        return {
            'cached': self.cached,
            'last_updated': self.last_updated.isoformat() if self.last_updated else None,
            'stale': self.stale,
            'partial': self.partial,
        }


def _utc_now():
    return datetime.now(timezone.utc)


class TTLCache:
    """Coalesce concurrent requests. Only a complete refresh moves the expiry."""

    FORCE_LIMIT = 2
    FORCE_WINDOW = 30
    RETRY_DELAY = 10

    def __init__(self, ttl_seconds=1800, clock=time.monotonic, *, stale_seconds=120,
                 refresh_seconds=20, wall_clock=_utc_now):
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._wall_clock = wall_clock
        self._stale_seconds = stale_seconds
        self._refresh_seconds = refresh_seconds
        self._lock = threading.Lock()
        self._reset(None)

    def _reset(self, owner):
        self._owner = owner
        self._snapshot = None
        self._expires_at = 0
        self._flight = None
        self._failure = None
        self._retry_at = 0
        self._forces = deque()

    @property
    def cache_duration(self):
        return timedelta(seconds=self.ttl_seconds)

    @property
    def last_updated(self):
        with self._lock:
            return self._snapshot.last_updated if self._snapshot else None

    def is_valid(self):
        return self.get()[0] is not None

    def get(self):
        with self._lock:
            if self._snapshot and self._clock() < self._expires_at:
                return self._snapshot.data, self._snapshot.last_updated
            return None, None

    def _publish(self, data):
        self._snapshot = Snapshot(data, self._wall_clock())
        self._expires_at = self._clock() + self.ttl_seconds
        self._failure = None
        return self._snapshot

    def set(self, data):
        with self._lock:
            self._flight = None
            return self._publish(data).last_updated

    def clear(self):
        with self._lock:
            self._reset(None)

    def get_or_fetch(self, fetcher, force_refresh=False):
        """Keep the original three-value interface for Python consumers."""
        return self.read(fetcher, force_refresh).as_tuple()

    def _fallback(self, error, now):
        if self._snapshot and now < self._expires_at + self._stale_seconds:
            return replace(self._snapshot, cached=True, stale=True)
        if isinstance(error, IncompletePagination) and self._snapshot is None:
            # Legacy cold page-limit/loop responses remain usable, never reusable.
            return Snapshot(error.rows, None, partial=True)
        raise error

    def read(self, fetcher, force_refresh=False, *, owner=None):
        with self._lock:
            if owner != self._owner:
                self._reset(owner)
            now = self._clock()
            if self._failure and now < self._retry_at:
                return self._fallback(self._failure('Snapshot refresh failed recently'), now)

            fresh = self._snapshot and now < self._expires_at and not self._failure
            while self._forces and self._forces[0] <= now - self.FORCE_WINDOW:
                self._forces.popleft()
            if fresh and not force_refresh:
                return replace(self._snapshot, cached=True)

            flight = self._flight
            leader = flight is None
            if leader:
                if fresh and len(self._forces) >= self.FORCE_LIMIT:
                    return replace(self._snapshot, cached=True)
                if force_refresh and fresh:
                    self._forces.append(now)
                flight = self._flight = Future()
                self._deadline = now + self._refresh_seconds
            deadline = self._deadline

        # Neither upstream I/O nor waiting on another request holds the state lock.
        if not leader:
            try:
                result = flight.result(timeout=max(0, deadline - self._clock()))
            except WaitTimeout:
                with self._lock:
                    error = GitHubTimeoutError('Snapshot refresh wait expired')
                    if owner != self._owner:
                        raise error
                    return self._fallback(error, self._clock())
            return result if result.partial else replace(result, cached=True)

        try:
            result = self._refresh(fetcher, flight, deadline)
            flight.set_result(result)
            return result
        except BaseException as error:
            flight.set_exception(error)
            raise
        finally:
            with self._lock:
                if flight is self._flight:
                    self._flight = None

    def _refresh(self, fetcher, flight, deadline):
        try:
            data = fetcher()
            if self._clock() >= deadline:
                raise GitHubTimeoutError('Snapshot refresh deadline exceeded')
        except GitHubAPIError as error:
            with self._lock:
                if flight is not self._flight:
                    raise
                failed_at = self._clock()
                # Never retain partial rows, response objects or exception tracebacks.
                self._failure = (GitHubTimeoutError if isinstance(error, GitHubTimeoutError)
                                 else GitHubAPIError)
                self._retry_at = failed_at + self.RETRY_DELAY
                return self._fallback(error, failed_at)

        with self._lock:
            if flight is not self._flight:
                raise GitHubAPIError('Snapshot invalidated during refresh')
            return self._publish(data)
