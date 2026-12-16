"""Checking external link targets politely: robots.txt, one request at a time per host, a delay between them.

:class:`ExternalChecker` answers one URL at a time with :meth:`~ExternalChecker.check`, which
is safe to call from several threads (the command runs ``--external-workers`` of them):

- every request goes through :meth:`~.netguard.Client.request` (the SSRF guard);
- per host (scheme, host and port): ``/robots.txt`` is read once (redirects followed, each
  hop guarded) and matched with :mod:`seo_suite.robots_match` for the checker's product
  token; a 4xx robots.txt allows everything, a 5xx or 429 disallows everything (RFC 9309),
  and a host that cannot be reached at all is reported once, not per link;
- at most one request in flight per host, and at least ``delay`` seconds (or the host's
  ``Crawl-delay``, capped at :data:`MAX_CRAWL_DELAY`) between the end of one request and
  the start of the next;
- ``HEAD`` first; on a status of 400 or more, or a failed ``HEAD``, one ``GET`` that reads at
  most :data:`GET_BYTES`; a timeout is retried once;
- redirects are followed by hand, at most :data:`MAX_HOPS`, each hop checked again (scheme,
  port, address, robots.txt, ``EXTERNAL_HOSTS``).
"""

from __future__ import annotations

import contextlib
import re
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urljoin, urlsplit

from ..robots_match import is_allowed, parse, records, user_agent_matches
from .netguard import ALLOWED_PORTS, AddressGuard, Answer, Client, url_problem

__all__ = [
    "GET_BYTES", "MAX_CRAWL_DELAY", "MAX_HOPS", "ExternalChecker", "ExternalOptions", "ExternalResult", "host_allowed",
]  # fmt: skip

MAX_HOPS = 5
GET_BYTES = 65_536
ROBOTS_BYTES = 512_000
MAX_CRAWL_DELAY = 10.0
#: Answers that say "not for robots" rather than "gone": reported as unverified, not broken.
UNVERIFIED = frozenset({401, 403, 429, 451, 999})
_PRODUCT = re.compile(r"[A-Za-z0-9._-]+")


@dataclass(frozen=True)
class ExternalResult:
    """The outcome of one external URL: a finding id (``None``: fine), the final URL and the hops."""

    outcome: str | None
    status: int | None = None
    final: str | None = None
    hops: tuple[str, ...] = ()
    message: str = ""
    host_level: bool = False


@dataclass(frozen=True)
class ExternalOptions:
    """``agent`` (``User-Agent``), seconds per request, seconds between requests to one host,
    ``EXTERNAL_HOSTS`` (``None``: any) and the ``time.monotonic()`` deadline (``None``: none)."""

    agent: str
    timeout: float = 10.0
    delay: float = 1.0
    allowed_hosts: tuple | None = None
    deadline: float | None = None


@dataclass
class _Host:
    lock: threading.Lock = field(default_factory=threading.Lock)
    next_start: float = 0.0
    delay: float = 1.0
    groups: tuple | None = None
    disallow_all: bool = False
    unreachable: str | None = None
    ready: bool = False


def host_allowed(host: str, allowed) -> bool:
    """Whether ``EXTERNAL_HOSTS`` (``None``: any host) lets ``host`` be checked; ``.example.com`` covers subdomains."""
    if allowed is None:
        return True
    host = host.lower().rstrip(".")
    for entry in allowed:
        entry = entry.lower().rstrip(".")
        if entry.startswith(".") and (host == entry[1:] or host.endswith(entry)):
            return True
        if host == entry:
            return True
    return False


def _delays(text: str) -> list[tuple[list[str], float]]:
    """``(user-agent values, Crawl-delay)`` of each group that sets one (groups as RFC 9309 forms them)."""
    found: list[tuple[list[str], float]] = []
    agents: list[str] = []
    in_rules = False
    for record in records(text):
        if record.key == "user-agent":
            agents = [] if in_rules else agents
            in_rules = False
            agents.append(record.value)
            continue
        in_rules = True
        if record.key == "crawl-delay":
            with contextlib.suppress(ValueError):
                found.append((agents, float(record.value)))
    return found


def crawl_delay(text: str, token: str) -> float | None:
    """The ``Crawl-delay`` of the group that applies to ``token`` (named, else ``*``), in seconds."""
    delays = _delays(text)
    named = [value for agents, value in delays if any(user_agent_matches(agent, token) for agent in agents)]
    star = [value for agents, value in delays if any(agent.strip() == "*" for agent in agents)]
    chosen = named or star
    return max(chosen) if chosen else None


def product_token(agent: str) -> str:
    match = _PRODUCT.match(agent.strip())
    return match.group(0) if match else "*"


class ExternalChecker:
    """Checks external URLs (see the module docstring). ``_guard`` and ``_ports`` exist for tests only."""

    def __init__(self, options: ExternalOptions, *, _guard: AddressGuard | None = None, _ports=ALLOWED_PORTS):
        self.token = product_token(options.agent)
        self.delay = options.delay
        self.allowed_hosts = options.allowed_hosts
        self.deadline = options.deadline
        self.ports = frozenset(_ports)
        self.client = Client(_guard or AddressGuard(), options.agent, options.timeout, self.ports)
        self._hosts: dict[str, _Host] = {}
        self._hosts_lock = threading.Lock()
        self.requests = 0

    # -- per host ---------------------------------------------------------------------------
    def _host(self, origin: str) -> _Host:
        with self._hosts_lock:
            state = self._hosts.get(origin)
            if state is None:
                state = self._hosts[origin] = _Host(delay=self.delay)
            return state

    def out_of_time(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def _request(self, url: str, method: str, max_bytes: int = 0) -> Answer:
        """One request, after the host's delay; at most one in flight per host."""
        if self.out_of_time():
            raise OutOfTime
        state = self._host(_origin(url))
        with state.lock:
            wait = state.next_start - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            try:
                self.requests += 1
                return self.client.request(url, method, max_bytes)
            finally:
                state.next_start = time.monotonic() + state.delay

    def _robots(self, url: str) -> _Host:
        origin = _origin(url)
        state = self._host(origin)
        if state.ready:
            return state
        answer, current = None, origin + "/robots.txt"
        for _hop in range(MAX_HOPS + 1):
            answer = self._request(current, "GET", ROBOTS_BYTES)
            if answer.status is None or not (300 <= answer.status < 400 and answer.location):
                break
            current = _follow(current, answer.location)
            if not host_allowed(urlsplit(current).hostname or "", self.allowed_hosts):
                answer = Answer(404)  # a robots.txt redirect outside EXTERNAL_HOSTS: as if there were none
                break
        _apply_robots(state, answer, self.token)
        state.next_start = time.monotonic() + state.delay  # the Crawl-delay counts from the robots.txt request
        state.ready = True
        return state

    # -- one URL ----------------------------------------------------------------------------
    def _fetch(self, url: str) -> Answer:
        answer = self._request(url, "HEAD")
        if answer.timed_out:
            answer = self._request(url, "HEAD")
        if answer.refused or answer.dns_failed:
            return answer
        if answer.status is None or answer.status >= 400:
            answer = self._request(url, "GET", GET_BYTES)
            if answer.timed_out:
                answer = self._request(url, "GET", GET_BYTES)
        return answer

    def _gate(self, url: str, hop: int) -> ExternalResult | None:
        """A refusal before any request to ``url`` (``hop`` 0 is the link itself)."""
        problem = url_problem(url, self.ports)
        where = "redirects to a URL that" if hop else "the link"
        if problem is not None:
            return ExternalResult("links.external_refused", final=url, message=f"{where} is not checked: {problem}")
        host = urlsplit(url).hostname or ""
        if not host_allowed(host, self.allowed_hosts):
            if hop == 0:
                return ExternalResult("skip:not_allowed", final=url)
            message = "redirects to a host outside CHECKS['EXTERNAL_HOSTS'] (not followed)"
            return ExternalResult("links.external_refused", final=url, message=message)
        state = self._robots(url)
        if state.unreachable is not None:  # the link's own host: one finding per host
            outcome = "host:unreachable" if hop == 0 else "links.external_broken"
            return ExternalResult(outcome, final=url, message=state.unreachable, host_level=hop == 0)
        path = _path(url)
        if state.disallow_all or (state.groups and not _robots_allows(state.groups, self.token, path)):
            outcome = "host:robots" if hop == 0 else "links.external_refused"
            return ExternalResult(outcome, final=url, message=f"robots.txt of {host} disallows checking it",
                                  host_level=hop == 0)  # fmt: skip
        return None

    def check(self, url: str) -> ExternalResult:
        """Where ``url`` ends up (see the module docstring)."""
        hops: list[str] = []
        current, permanent = url, False
        for hop in range(MAX_HOPS + 1):
            refused = self._gate(current, hop)
            if refused is not None:
                return _with_hops(refused, hops)
            answer = self._fetch(current)
            stop = _stopped(answer, current, hops)
            if stop is not None:
                return stop
            if not (300 <= answer.status < 400 and answer.location):
                return _final(answer.status, current, tuple(hops), permanent)
            permanent = permanent or (hop == 0 and answer.status in (301, 308))
            current = _follow(current, answer.location)
            if current in hops or current == url:
                return ExternalResult("links.external_broken", answer.status, current, tuple(hops), "redirect loop")
            hops.append(current)
        return ExternalResult("links.external_broken", None, current, tuple(hops), f"more than {MAX_HOPS} redirects")


class OutOfTime(Exception):
    """``--max-seconds`` ran out before a request: the URL is left for the next run."""


def _follow(url: str, location: str) -> str:
    """The URL a ``Location`` names, read the way browsers do (whitespace stripped, ``\\`` as ``/``)."""
    return urljoin(url, location.strip().replace("\\", "/"))


def _stopped(answer: Answer, url: str, hops: list[str]) -> ExternalResult | None:
    """The result when a request was refused or got no answer."""
    if answer.refused:
        return ExternalResult("links.external_refused", None, url, tuple(hops), f"not checked: {answer.error}")
    if answer.status is None:
        return ExternalResult("links.external_broken", None, url, tuple(hops), answer.error or "no answer")
    return None


def _with_hops(result: ExternalResult, hops: list[str]) -> ExternalResult:
    if not hops:
        return result
    return ExternalResult(result.outcome, result.status, result.final, tuple(hops), result.message, False)


def _final(status: int, url: str, hops: tuple, permanent: bool) -> ExternalResult:
    if status in UNVERIFIED:
        return ExternalResult("links.unverified", status, url, hops, f"answers {status} to the checker")
    if status >= 400:
        return ExternalResult("links.external_broken", status, url, hops, f"answers {status}")
    if permanent:
        return ExternalResult("links.external_redirect", status, url, hops, f"moved permanently to {url}")
    return ExternalResult(None, status, url, hops)


def _no_robots(state: _Host, answer: Answer | None) -> None:
    if answer is not None and answer.refused:
        state.groups = ()  # the links themselves are refused, with the reason
    else:
        state.unreachable = f"host unreachable ({(answer.error if answer else '') or 'no answer'})"


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2].lower()}"


def _path(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.path or '/'}?{parts.query}" if parts.query else (parts.path or "/")


def _robots_allows(groups, token: str, path: str) -> bool:
    try:
        return is_allowed(groups, token, path)
    except ValueError:
        return True


def _apply_robots(state: _Host, answer: Answer | None, token: str) -> None:
    """What robots.txt says for the host (RFC 9309, section 2.3.1)."""
    if answer is None or answer.status is None:
        _no_robots(state, answer)
        return
    if answer.status == 200:
        text = answer.body.decode("utf-8", "replace")
        state.groups = parse(text)
        delay = crawl_delay(text, token)
        if delay is not None:  # a Crawl-delay can lengthen the operator's delay (up to 10 s), never shorten it
            state.delay = max(state.delay, min(delay, MAX_CRAWL_DELAY))
    elif answer.status >= 500 or answer.status == 429:
        state.disallow_all = True
    else:  # 4xx (and an unfollowed 3xx): no rules, everything allowed
        state.groups = ()
