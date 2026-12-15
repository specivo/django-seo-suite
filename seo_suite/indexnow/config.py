"""``SEO_SUITE["INDEXNOW"]``: parsed once per settings load into :class:`IndexNowConfig`.

::

    SEO_SUITE = {
        "INDEXNOW": {
            "KEY": "4f0c1e2d9a8b7c6d5e4f3a2b1c0d9e8f",  # 8-128 of A-Z a-z 0-9 '-'; None: IndexNow off
            "ENDPOINT": "indexnow",     # a name from ENDPOINTS, never a URL
            "KEY_LOCATION": None,       # path of the key file when it is not /<KEY>.txt
            "ENQUEUE_ON_SAVE": True,    # seo_suite.contrib.indexnow: queue saves and deletes
            "TIMEOUT": 10,              # seconds per request, 1 to 30
            "MAX_AGE_DAYS": 7,          # queued rows older than this are dropped
        },
    }

Every key is optional; missing keys take the defaults above. A malformed value
(check ``seo_suite.E043`` / ``E044``) turns IndexNow off: nothing is served or
sent until it is fixed. Problem messages never contain the key.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from ..conf import get_settings

#: Submission endpoints by name. The endpoint is chosen from this table only: no
#: setting, request or row can make the package post anywhere else. One endpoint is
#: enough: participating engines share every submission (indexnow.org documentation).
ENDPOINTS: Mapping[str, str] = MappingProxyType(
    {
        "indexnow": "https://api.indexnow.org/indexnow",
        "bing": "https://www.bing.com/indexnow",
        "yandex": "https://yandex.com/indexnow",
        "seznam": "https://search.seznam.cz/indexnow",
        "yep": "https://indexnow.yep.com/indexnow",
    }
)

#: The key: 8 to 128 characters of ``a-z``, ``A-Z``, ``0-9`` and ``-`` (indexnow.org FAQ).
KEY_RE = re.compile(r"^[A-Za-z0-9-]{8,128}$")

#: ``KEY_LOCATION``: a root-relative path of safe segments ending in ``.txt``.
_KEY_LOCATION_RE = re.compile(r"^(/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)+\.txt$")

DEFAULTS: dict[str, Any] = {
    "KEY": None,
    "ENDPOINT": "indexnow",
    "KEY_LOCATION": None,
    "ENQUEUE_ON_SAVE": True,
    "TIMEOUT": 10,
    "MAX_AGE_DAYS": 7,
}

MIN_TIMEOUT, MAX_TIMEOUT = 1, 30
MAX_AGE_LIMIT = 365


@dataclass(frozen=True)
class IndexNowConfig:
    """The parsed setting. ``enabled``: a valid key and no problem, so IndexNow may serve and send."""

    key: str | None = None
    endpoint: str = "indexnow"
    key_location: str | None = None
    enqueue_on_save: bool = True
    timeout: float = 10
    max_age_days: int = 7
    #: Messages for ``E043`` (the key); never contain the key itself.
    key_problems: tuple[str, ...] = ()
    #: Messages for ``E044`` (every other key of the dict).
    problems: tuple[str, ...] = ()

    def __repr__(self) -> str:  # the key never reaches a log line through repr()
        return f"IndexNowConfig(enabled={self.enabled}, endpoint={self.endpoint!r})"

    @property
    def enabled(self) -> bool:
        return self.key is not None and not self.key_problems and not self.problems

    @property
    def endpoint_url(self) -> str:
        return ENDPOINTS[self.endpoint]


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _key_problems(key: Any) -> tuple[str, ...]:
    if key is None:
        return ()
    if not isinstance(key, str) or not KEY_RE.match(key):
        return ("KEY must be 8 to 128 characters of A-Z, a-z, 0-9 and '-'",)
    return ()


def _problems(merged: dict) -> list[str]:
    problems = []
    endpoint = merged["ENDPOINT"]
    if not isinstance(endpoint, str) or endpoint not in ENDPOINTS:
        problems.append(f"ENDPOINT must be one of {', '.join(sorted(ENDPOINTS))} (a name, not a URL)")
    location = merged["KEY_LOCATION"]
    if location is not None and (not isinstance(location, str) or not _KEY_LOCATION_RE.match(location)):
        problems.append("KEY_LOCATION must be None or a root-relative path ending in .txt ('/keys/<file>.txt')")
    if not isinstance(merged["ENQUEUE_ON_SAVE"], bool):
        problems.append("ENQUEUE_ON_SAVE must be True or False")
    timeout = merged["TIMEOUT"]
    if not _is_number(timeout) or not MIN_TIMEOUT <= timeout <= MAX_TIMEOUT:
        problems.append(f"TIMEOUT must be a number of seconds from {MIN_TIMEOUT} to {MAX_TIMEOUT}")
    days = merged["MAX_AGE_DAYS"]
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= MAX_AGE_LIMIT:
        problems.append(f"MAX_AGE_DAYS must be a whole number of days from 1 to {MAX_AGE_LIMIT}")
    return problems


def parse(raw: Any) -> IndexNowConfig:
    """Parse the value of ``SEO_SUITE["INDEXNOW"]`` (``None`` and ``{}``: IndexNow off)."""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return IndexNowConfig(problems=("INDEXNOW must be a dict",))
    unknown = sorted(str(name) for name in raw if name not in DEFAULTS)
    merged = {**DEFAULTS, **{name: value for name, value in raw.items() if name in DEFAULTS}}
    problems = _problems(merged)
    if unknown:
        problems.append(f"unknown key(s) {', '.join(unknown)} (known: {', '.join(DEFAULTS)})")
    key_problems = _key_problems(merged["KEY"])
    valid = not problems
    return IndexNowConfig(
        key=merged["KEY"] if not key_problems else None,
        endpoint=merged["ENDPOINT"] if valid else "indexnow",
        key_location=merged["KEY_LOCATION"] if valid else None,
        enqueue_on_save=merged["ENQUEUE_ON_SAVE"] if valid else False,
        timeout=float(merged["TIMEOUT"]) if valid else 10.0,
        max_age_days=merged["MAX_AGE_DAYS"] if valid else 7,
        key_problems=key_problems,
        problems=tuple(problems),
    )


#: ``(merged settings dict, parsed config)``. The dict itself is kept (not its ``id``), so a
#: reload that frees it can never be mistaken for the same settings.
_memo: tuple = (None, None)


def indexnow_config() -> IndexNowConfig:
    """The current setting, parsed once per settings load (``override_settings`` reloads it)."""
    global _memo
    merged = get_settings()._merged
    seen, config = _memo  # one read of the pair: thread-safe without a lock
    if seen is not merged:
        config = parse(merged.get("INDEXNOW"))
        _memo = (merged, config)
    return config
