"""How often, and how many at once, fireless-war's endpoints may act.

What this protects is shared: Google's quota (60 Sheets reads a minute per service account), the Google
accounts the Apps Scripts run as, and the router's 16 threads, which every app uses.

★ A request is counted after its sign-in is checked and before any work starts, in one step under a
  lock. Counting it only once its answer is ready would let requests that arrive together all pass on
  the same remaining count. A request without a valid sign-in never gets this far, so it uses no count.
- Windows slide: a limit holds over any minute or hour, so a burst can't straddle a reset.
- A request's limits are all or nothing: one refused by the site-wide limit doesn't use up the
  account's own.
- Only MAX_OUTSIDE_CALLS requests may wait on Google at once, and only MAX_DEMO_OUTSIDE_CALLS of those
  may be the demo's. One more is refused right away (429) instead of holding another shared thread.

Counts live in memory (the service runs one gunicorn worker) and start from zero after a restart.
An account is only a key in memory: never logged, never stored.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from contextlib import contextmanager
from functools import wraps
from typing import Iterator

from flask import g
from werkzeug.exceptions import TooManyRequests

MINUTE = 60
HOUR = 3600

MAX_OUTSIDE_CALLS = 6
MAX_DEMO_OUTSIDE_CALLS = 2
# Above this many counters, the ones whose window has passed are dropped.
SWEEP_ABOVE = 500

Rule = tuple[int, int]  # at most this many requests, in this many seconds


class RateLimits:
    """One app's counters. A refusal is a 429, answered in the service's usual error shape."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # (endpoint, account or "" for everyone together, seconds) -> when each counted request came
        self._hits: dict[tuple[str, str, int], deque[float]] = {}
        self._outside = 0
        self._demo_outside = 0

    def count(self, endpoint: str, email: str, *, site: tuple[Rule, ...] = (),
              account: tuple[Rule, ...] = ()) -> None:
        """Count one request against every rule, or count nothing and raise TooManyRequests."""
        rules = [("", rule) for rule in site] + [(email, rule) for rule in account]
        now = time.monotonic()
        with self._lock:
            if len(self._hits) > SWEEP_ABOVE:
                self._hits = {key: hits for key, hits in self._hits.items()
                              if hits and now - hits[-1] < key[2]}
            counted = []
            for who, (at_most, seconds) in rules:
                key = (endpoint, who, seconds)
                hits = self._hits.get(key, deque())
                while hits and now - hits[0] >= seconds:
                    hits.popleft()
                if len(hits) >= at_most:
                    raise TooManyRequests()
                counted.append((key, hits))
            for key, hits in counted:
                hits.append(now)
                self._hits[key] = hits

    @contextmanager
    def outside_call(self, *, demo: bool) -> Iterator[None]:
        with self._lock:
            if self._outside >= MAX_OUTSIDE_CALLS or (demo and self._demo_outside >= MAX_DEMO_OUTSIDE_CALLS):
                raise TooManyRequests()
            self._outside += 1
            self._demo_outside += demo
        try:
            yield
        finally:
            with self._lock:
                self._outside -= 1
                self._demo_outside -= demo

    def limited(self, endpoint: str, *, site: tuple[Rule, ...] = (), account: tuple[Rule, ...] = (),
                demo: bool = False):
        """For a view that waits on Google. Goes below the sign-in check, which sets g.email.

        The place is taken before the count, so a request refused because too many are waiting uses none.
        """
        def decorator(view):
            @wraps(view)
            def wrapper(*args, **kwargs):
                with self.outside_call(demo=demo):
                    self.count(endpoint, g.email, site=site, account=account)
                    return view(*args, **kwargs)

            return wrapper

        return decorator
