"""AI crawler presets: the shipped crawler list and the managed block in robots.txt.

The list lives in ``seo_suite/data/ai_crawlers.json`` (shipped in the wheel). Each entry
names a robots.txt product token, its operator, what it is for (``training``,
``search`` or ``user``-triggered fetches), whether it is a real crawler or a product token
that only controls how another crawler's pages are used, a source URL and review dates.
The file changes only with a package release: nothing is fetched at runtime.

Ticking presets in the admin writes a *managed block* into the robots.txt content::

    # BEGIN seo_suite ai-crawlers (managed: edit in the admin presets; data 2026-12-15)
    User-agent: GPTBot
    Disallow: /
    # END seo_suite ai-crawlers

Text outside the markers is never changed. The block only blocks: a crawler without a
group of its own already follows ``User-agent: *``, and a group of its own makes it
ignore that group.
"""

from __future__ import annotations

import datetime
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from importlib import resources

from django.utils.translation import gettext

from . import robots_match

__all__ = [
    "BlockError",
    "Crawler",
    "CrawlerPresets",
    "KINDS",
    "ManagedBlock",
    "PURPOSES",
    "PresetsDataError",
    "block_warnings",
    "is_stale",
    "load_presets",
    "new_since",
    "parse_block",
    "presets",
    "render_block",
    "replace_block",
]

PURPOSES = ("training", "search", "user")
KINDS = ("crawler", "product-token")
SCHEMA = 1
#: The data file is "stale" (check ``seo_suite.I030``) when its review is older than this.
STALE_AFTER = datetime.timedelta(days=365)

#: A product token as the data file and the managed block accept it (use ``fullmatch``).
TOKEN_RE = re.compile(r"[A-Za-z0-9._-]+")
BEGIN = "# BEGIN seo_suite ai-crawlers"
END = "# END seo_suite ai-crawlers"
_BEGIN_RE = re.compile(
    r"^\s*#\s*BEGIN seo_suite ai-crawlers(?=\s|\(|$)(?:.*?\bdata (\d{4}-\d{2}-\d{2}))?", re.IGNORECASE
)
_END_RE = re.compile(r"^\s*#\s*END seo_suite ai-crawlers(?=\s|$)", re.IGNORECASE)
# Lines with their ending; RFC 9309 line endings are CR, LF and CRLF only.
_LINE_RE = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+$")
_EOL_RE = re.compile(r"\r\n|\r|\n")
_HONOURS = (True, "partly")
_UNVERIFIABLE = frozenset({"purpose", "kind", "honours_robots"})


class PresetsDataError(ValueError):
    """The crawler data file is malformed (a packaging bug, or a hand-edited install)."""


class BlockError(ValueError):
    """The managed block's markers are damaged: missing, doubled or out of order."""


@dataclass(frozen=True)
class Crawler:
    """One entry of the data file."""

    token: str
    operator: str
    purpose: str
    kind: str
    honours_robots: bool | str
    source: str
    added: datetime.date
    last_reviewed: datetime.date
    note: str = ""
    unverified: tuple[str, ...] = ()


@dataclass(frozen=True)
class CrawlerPresets:
    """The validated data file."""

    schema: int
    reviewed: datetime.date
    crawlers: tuple[Crawler, ...]

    def get(self, token: str) -> Crawler | None:
        """The entry for ``token`` (case-insensitive), or ``None``."""
        wanted = token.lower()
        return next((crawler for crawler in self.crawlers if crawler.token.lower() == wanted), None)

    def by_purpose(self, purpose: str) -> tuple[Crawler, ...]:
        return tuple(crawler for crawler in self.crawlers if crawler.purpose == purpose)

    @property
    def tokens(self) -> tuple[str, ...]:
        return tuple(crawler.token for crawler in self.crawlers)


@dataclass(frozen=True)
class ManagedBlock:
    """The managed block found in a robots.txt body.

    ``start``/``end`` delimit the block's lines (``content[start:end]``, the END line's
    line break included). ``hand_edited`` is true when the text differs from what
    :func:`render_block` writes for the same tokens.
    """

    tokens: tuple[str, ...]
    data_date: datetime.date | None
    start: int
    end: int
    hand_edited: bool
    newline: str = "\n"


# ---------------------------------------------------------------------- the data file


def _date(value, where: str) -> datetime.date:
    try:
        return datetime.date.fromisoformat(value)
    except (TypeError, ValueError):
        raise PresetsDataError(f"{where}: {value!r} is not an ISO date (YYYY-MM-DD)") from None


def _text(entry: dict, key: str, where: str, *, required: bool = True) -> str:
    value = entry.get(key, "" if not required else None)
    if not isinstance(value, str) or (required and not value.strip()):
        raise PresetsDataError(f"{where}: {key!r} must be a non-empty string")
    return value.strip()


def _choice(entry: dict, key: str, allowed: tuple, where: str):
    value = entry.get(key)
    # bool is an int: compare with the type, so 1 never passes for True.
    if not any(value == option and type(value) is type(option) for option in allowed):
        raise PresetsDataError(f"{where}: {key!r} must be one of {allowed!r}, not {value!r}")
    return value


def _crawler(entry, where: str) -> Crawler:
    if not isinstance(entry, dict):
        raise PresetsDataError(f"{where}: an entry must be an object")
    token = _text(entry, "token", where)
    if not TOKEN_RE.fullmatch(token):
        raise PresetsDataError(f"{where}: token {token!r} has characters outside A-Z, a-z, 0-9, '.', '_', '-'")
    source = _text(entry, "source", where)
    if not source.startswith("https://"):
        raise PresetsDataError(f"{where}: source {source!r} must be an https:// URL")
    unverified = entry.get("unverified", [])
    if not isinstance(unverified, list) or not all(
        isinstance(item, str) and item in _UNVERIFIABLE for item in unverified
    ):
        raise PresetsDataError(f"{where}: 'unverified' must be a list of {sorted(_UNVERIFIABLE)}")
    return Crawler(
        token=token,
        operator=_text(entry, "operator", where),
        purpose=_choice(entry, "purpose", PURPOSES, where),
        kind=_choice(entry, "kind", KINDS, where),
        honours_robots=_choice(entry, "honours_robots", _HONOURS, where),
        source=source,
        added=_date(entry.get("added"), f"{where} added"),
        last_reviewed=_date(entry.get("last_reviewed"), f"{where} last_reviewed"),
        note=_text(entry, "note", where, required=False),
        unverified=tuple(unverified),
    )


def load_presets(data) -> CrawlerPresets:
    """Validate the decoded data file and build :class:`CrawlerPresets`; raise :class:`PresetsDataError`."""
    if not isinstance(data, dict):
        raise PresetsDataError("the data file must hold a JSON object")
    if type(data.get("schema")) is not int or data["schema"] != SCHEMA:
        raise PresetsDataError(f"unsupported schema {data.get('schema')!r} (expected {SCHEMA})")
    entries = data.get("crawlers")
    if not isinstance(entries, list) or not entries:
        raise PresetsDataError("'crawlers' must be a non-empty list")
    crawlers = tuple(_crawler(entry, f"crawlers[{index}]") for index, entry in enumerate(entries))
    seen: set[str] = set()
    for crawler in crawlers:
        if crawler.token.lower() in seen:
            raise PresetsDataError(f"token {crawler.token!r} is listed twice")
        seen.add(crawler.token.lower())
    return CrawlerPresets(schema=SCHEMA, reviewed=_date(data.get("reviewed"), "reviewed"), crawlers=crawlers)


@cache
def presets() -> CrawlerPresets:
    """The shipped crawler list, read and validated once per process."""
    try:
        text = resources.files("seo_suite").joinpath("data", "ai_crawlers.json").read_text(encoding="utf-8")
        data = json.loads(text)
    except (OSError, ValueError) as exc:  # missing file, bad encoding, bad JSON
        raise PresetsDataError(f"the data file cannot be read: {exc}") from None
    return load_presets(data)


# ---------------------------------------------------------------------- the managed block


def _clean_tokens(tokens: Iterable[str]) -> tuple[str, ...]:
    """Validated tokens, first spelling kept, duplicates (any case) dropped."""
    result: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        token = str(token).strip()
        if not TOKEN_RE.fullmatch(token):
            raise ValueError(f"{token!r} is not a valid robots.txt product token")
        if token.lower() not in seen:
            seen.add(token.lower())
            result.append(token)
    return tuple(result)


def _newline(content: str) -> str:
    """The line ending a new block in ``content`` gets: that of its last line ending (LF by default)."""
    endings = _EOL_RE.findall(content)
    return endings[-1] if endings else "\n"


def _line_ending(line: str) -> str:
    return line[len(line.rstrip("\r\n")) :]


def render_block(tokens: Iterable[str], *, data_date: datetime.date | None = None, newline: str = "\n") -> str:
    """The managed block for ``tokens``, in the given order, ending with a line break.

    ``""`` when ``tokens`` is empty. ``data_date`` (default: the data file's review date)
    is written into the BEGIN line, so the admin can tell which entries are newer than the block.
    """
    tokens = _clean_tokens(tokens)
    if not tokens:
        return ""
    if data_date is None:
        data_date = presets().reviewed
    lines = [f"{BEGIN} (managed: edit in the admin presets; data {data_date.isoformat()})"]
    for index, token in enumerate(tokens):
        if index:
            lines.append("")
        lines += [f"User-agent: {token}", "Disallow: /"]
    lines.append(END)
    return newline.join(lines) + newline


def _marker_lines(content: str) -> tuple[list[tuple[int, int, re.Match]], list[tuple[int, int]]]:
    """Offsets ``(start, end)`` of every BEGIN line (with its match) and every END line."""
    begins: list[tuple[int, int, re.Match]] = []
    ends: list[tuple[int, int]] = []
    offset = 0
    for line in _LINE_RE.findall(content):
        match = _BEGIN_RE.match(line)
        if match:
            begins.append((offset, offset + len(line), match))
        elif _END_RE.match(line):
            ends.append((offset, offset + len(line)))
        offset += len(line)
    return begins, ends


def parse_block(content: str) -> ManagedBlock | None:
    """Find the managed block in ``content``; ``None`` when there is none.

    Raises :class:`BlockError` when the markers are damaged (one without the other,
    more than one block, END before BEGIN).
    """
    begins, ends = _marker_lines(content)
    if not begins and not ends:
        return None
    if len(begins) != 1 or len(ends) != 1 or ends[0][0] < begins[0][1]:
        raise BlockError(
            gettext(
                "The AI crawler block markers are damaged: there must be exactly one "
                "'%(begin)s' line followed by one '%(end)s' line."
            )
            % {"begin": BEGIN, "end": END}
        )
    start, inner_start, match = begins[0]
    inner_end, end = ends[0]
    tokens = tuple(
        record.value
        for record in robots_match.records(content[inner_start:inner_end])
        if record.key == "user-agent" and TOKEN_RE.fullmatch(record.value)
    )
    try:
        data_date = datetime.date.fromisoformat(match.group(1)) if match.group(1) else None
    except ValueError:  # a hand-edited, impossible date: the block counts as edited
        data_date = None
    expected = render_block(tokens, data_date=data_date) if tokens and data_date else ""
    # Compared with LF endings, so a block that only differs in line endings is not "edited".
    block = _EOL_RE.sub("\n", content[start:end])
    if not block.endswith("\n"):  # END on the last line, without a line break
        block += "\n"
    return ManagedBlock(
        tokens=tokens,
        data_date=data_date,
        start=start,
        end=end,
        hand_edited=block != expected,
        newline=_line_ending(content[start:inner_start]) or _newline(content),
    )


def replace_block(content: str, tokens: Iterable[str]) -> str:
    """``content`` with its managed block set to ``tokens``.

    Replaces the block in place, appends one at the end when there is none, and removes
    it when ``tokens`` is empty. Text outside the markers is byte-identical, with one
    exception: removing a block from the end of the content also drops one blank line
    before it (the separator that appending adds). Appending to content without a final
    line break adds one. The content's line endings (LF, CRLF or CR) are kept. Raises
    :class:`BlockError` for damaged markers and ``ValueError`` for an invalid token.
    """
    tokens = _clean_tokens(tokens)
    block = parse_block(content)
    newline = block.newline if block is not None else _newline(content)
    rendered = render_block(tokens, newline=newline)
    if block is not None:
        before, after = content[: block.start], content[block.end :]
        if not rendered and not after and before.endswith(newline * 2):
            before = before[: -len(newline)]
        return before + rendered + after
    if not rendered:
        return content
    if not content.strip():
        return rendered
    if not content.endswith(("\n", "\r")):
        content += newline
    if not content.endswith(newline * 2):
        content += newline
    return content + rendered


def _outside(content: str, block: ManagedBlock | None) -> tuple[str, str]:
    if block is None:
        return content, ""
    return content[: block.start], content[block.end :]


def block_warnings(content: str, tokens: Iterable[str]) -> list[str]:
    """Plain-text warnings about saving ``content`` with the block set to ``tokens``.

    - the block was edited by hand (saving rewrites it);
    - a hand-written group outside the block names a selected crawler (RFC 9309
      combines the groups, so an ``Allow`` there can beat the managed ``Disallow``);
    - a ``User-agent`` line with no rules right before the block (it joins the first
      managed group), or rules right after it with no ``User-agent`` line of their own
      (they join the last managed group).

    Damaged markers raise :class:`BlockError`, as in :func:`parse_block`.
    """
    tokens = _clean_tokens(tokens)
    block = parse_block(content)
    warnings: list[str] = []
    if block is not None and block.hand_edited:
        warnings.append(gettext("The managed AI crawler block was edited by hand; saving will rewrite it."))
    if not tokens:
        return warnings
    before, after = _outside(content, block)
    groups = robots_match.parse(before) + robots_match.parse(after)
    for token in tokens:
        if any(robots_match.user_agent_matches(ua, token) for group in groups for ua in group.user_agents):
            warnings.append(
                gettext(
                    "A hand-written group outside the managed block also names %(token)s. Crawlers combine "
                    "both groups, so an Allow rule there can override the managed Disallow."
                )
                % {"token": token}
            )
    before_records = list(robots_match.records(before))
    if before_records and before_records[-1].key == "user-agent":
        warnings.append(
            gettext(
                "The line 'User-agent: %(agent)s' right before the managed block has no rules, "
                "so it joins the first managed group and gets its Disallow: /."
            )
            % {"agent": before_records[-1].value}
        )
    first_after = next(iter(robots_match.records(after)), None)
    if first_after is not None and first_after.key in ("allow", "disallow"):
        warnings.append(
            gettext(
                "The rules right after the managed block have no User-agent line of their own, "
                "so they join the last managed group."
            )
        )
    return warnings


def new_since(presets_: CrawlerPresets, block: ManagedBlock | None) -> frozenset[str]:
    """Tokens added to the data after ``block`` was written and not in it (none without a dated block)."""
    if block is None or block.data_date is None:
        return frozenset()
    in_block = {token.lower() for token in block.tokens}
    return frozenset(
        crawler.token
        for crawler in presets_.crawlers
        if crawler.added > block.data_date and crawler.token.lower() not in in_block
    )


def _today() -> datetime.date:
    from django.utils import timezone

    return timezone.localdate() if timezone.is_aware(timezone.now()) else datetime.date.today()


def is_stale(presets_: CrawlerPresets | None = None, today: datetime.date | None = None) -> bool:
    """Whether the data file's review is older than :data:`STALE_AFTER`."""
    presets_ = presets_ or presets()
    return (today or _today()) - presets_.reviewed > STALE_AFTER
