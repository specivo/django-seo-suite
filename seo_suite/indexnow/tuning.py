"""Batch size and pacing of IndexNow requests: admin preferences over ``SEO_SUITE["INDEXNOW"]``.

Official guidance, read 2026-12-16 (indexnow.org documentation and FAQ, Bing's
IndexNow page, Yandex's IndexNow reference): at most 10,000 URLs per POST; no
published request rate (engines keep their own per-site thresholds, Yandex counts
requests per IP); on 429 pause and honour ``Retry-After``; do not resubmit an
unchanged URL. Hence the defaults: 10,000 URLs per POST, a 1 s pause between POSTs,
no cap on requests per run (``--max-seconds`` bounds a run; a 429 stops it).
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from .config import MAX_URLS_PER_REQUEST

#: Preference keys (registered in :mod:`seo_suite.preferences.builtin`).
BATCH_SIZE_KEY = "INDEXNOW_BATCH_SIZE"
PAUSE_KEY = "INDEXNOW_REQUEST_PAUSE"
MAX_REQUESTS_KEY = "INDEXNOW_MAX_REQUESTS"


@dataclass(frozen=True)
class Tuning:
    """``batch_size`` URLs per POST; ``pause`` seconds between POSTs; ``max_requests`` per run (0: no limit)."""

    batch_size: int = MAX_URLS_PER_REQUEST
    pause: float = 1.0
    max_requests: int = 0


def tuning() -> Tuning:
    """The effective values: a value saved on the preferences page, else the ``INDEXNOW`` setting."""
    from ..preferences import get

    batch = get(BATCH_SIZE_KEY)
    return Tuning(
        batch_size=max(1, min(int(batch), MAX_URLS_PER_REQUEST)),
        pause=max(0.0, float(get(PAUSE_KEY))),
        max_requests=max(0, int(get(MAX_REQUESTS_KEY))),
    )


class Pacer:
    """Counts the POSTs of one run and keeps :attr:`Tuning.pause` between them.

    ``sleep`` and ``clock`` are injectable for tests.
    """

    def __init__(self, settings: Tuning, *, sleep=None, clock=None):
        self.settings = settings
        self.requests = 0
        self._sleep = sleep or (lambda seconds: time.sleep(seconds))
        self._clock = clock or (lambda: time.monotonic())
        self._last: float | None = None
        #: ``clock()`` value no pause may run past (the end of ``--max-seconds``).
        self.deadline: float | None = None

    @property
    def exhausted(self) -> bool:
        """The run has made ``max_requests`` POSTs (never with 0 = no limit)."""
        return bool(self.settings.max_requests) and self.requests >= self.settings.max_requests

    def before_request(self, *, deadline: float | None = None) -> bool:
        """Wait until ``pause`` seconds have passed since the previous POST; ``False``: do not post.

        The pause is never shortened: when it would run past ``deadline`` or :attr:`deadline`
        (the end of ``--max-seconds``) nothing is waited and ``False`` is returned, so the
        caller stops with work left instead of posting back to back.
        """
        if self._last is None or self.settings.pause <= 0:
            return True
        now = self._clock()
        wait = self._last + self.settings.pause - now
        if wait <= 0:
            return True
        if any(limit is not None and now + wait > limit for limit in (deadline, self.deadline)):
            return False
        self._sleep(wait)
        return True

    def after_request(self) -> None:
        self.requests += 1
        self._last = self._clock()
