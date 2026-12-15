"""Read snapshots and crawl exports as records, streaming and with size caps.

Three input formats, chosen by ``input_format`` or detected from the first line:

- ``snapshot``: a file written by ``seo_snapshot`` (JSON Lines, a header line first);
- ``screaming-frog``: Screaming Frog SEO Spider's "Internal" tab exported as CSV
  (filter HTML). Columns are matched by name with case, spaces, hyphens and dashes
  ignored, so ``H1-1``, ``h1 – 1`` and ``H1 1`` are the same column; companion columns
  (``Title 1 Length``, ``Title 1 Pixel Width``...) never match a value column. Map in
  :data:`SCREAMING_FROG_COLUMNS`;
- ``csv``: a generic CSV whose columns are named like the record keys (``url``,
  ``status``, ``title``... see :data:`GENERIC_FIELDS`), or mapped to them with
  ``columns={"title": "Page Title", ...}`` (``--columns``), for any other crawler.

Exports are untrusted input. A line longer than ``max_line_bytes`` is skipped in a
snapshot and stops a CSV (a CSV row can span lines, so skipping could misread the
rest); a CSV field over ``max_field_chars`` or a row with more than
:data:`MAX_COLUMNS` columns stops the read with :class:`InputError`. Bytes that are
not UTF-8 are replaced; a UTF-8 byte order mark is ignored.
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Iterator
from pathlib import Path

__all__ = [
    "GENERIC_FIELDS",
    "MAX_COLUMNS",
    "SCREAMING_FROG_COLUMNS",
    "InputError",
    "RecordReader",
    "capped_lines",
    "open_records",
    "parse_columns",
]

MAX_LINE_BYTES = 4 * 1024 * 1024
MAX_FIELD_CHARS = 1024 * 1024
MAX_COLUMNS = 2000
#: ``kind`` of the last line of a finished snapshot.
END_KIND = "seo_snapshot_end"
FORMATS = ("auto", "snapshot", "screaming-frog", "csv")

#: Record key -> Screaming Frog header names (normalised: lower case, no spaces, hyphens,
#: dashes, underscores or quotes). Verified against the SEO Spider user guide, "Tabs"
#: section "Internal" (screamingfrog.co.uk/seo-spider/user-guide/tabs/), 2026-12-15.
#: Spellings the guide gives two ways are both listed.
SCREAMING_FROG_COLUMNS = {
    "url": ("address",),
    "status": ("statuscode",),
    "content_type": ("contenttype", "content"),
    "location": ("redirecturl", "redirecturi"),
    "title": ("title1",),
    "description": ("metadescription1",),
    "keywords": ("metakeywords1", "metakeyword1"),
    "h1": ("h11",),
    "canonical": ("canonicallinkelement1", "canonicallinkelement"),
}
#: Numbered columns read as lists: ``Meta Robots 1``, ``Meta Robots 2``...
SCREAMING_FROG_LISTS = {
    "robots": re.compile(r"^metarobots\d+$"),
    "x_robots_tag": re.compile(r"^xrobotstag\d+$"),
}
_SF_COUNTS = {"titles": re.compile(r"^title\d+$"), "canonicals": re.compile(r"^canonicallinkelement\d*$")}

#: Record keys a generic CSV may have (plus ``og:<property>`` and ``twitter:<name>`` columns).
GENERIC_FIELDS = (
    "url", "status", "location", "title", "description", "h1", "keywords", "robots", "x_robots_tag",
    "canonical", "hreflang", "in_sitemap", "content_type",
)  # fmt: skip
_TRUE = frozenset({"1", "true", "yes", "y"})
_FALSE = frozenset({"0", "false", "no", "n"})  # a blank cell is unknown
_HEADER_NOISE = re.compile(r"[\s\-‐‑‒–—_\"“”']+")


class InputError(ValueError):
    """The input cannot be read: wrong format, missing URL column, a line or field over its cap."""


def normalise_header(name: str) -> str:
    return _HEADER_NOISE.sub("", name.lower())


def _drain(handle, max_bytes: int) -> None:
    """Read past the rest of an over-long line without keeping it."""
    while True:
        more = handle.readline(max_bytes + 1)
        if not more or more.endswith(b"\n"):
            return


def capped_lines(handle, max_bytes: int = MAX_LINE_BYTES, on_oversize=None) -> Iterator[bytes]:
    """The lines of a binary file; a line over ``max_bytes`` is passed to ``on_oversize(number)`` instead."""
    number = 0
    while line := handle.readline(max_bytes + 1):
        number += 1
        if len(line) <= max_bytes or line.endswith(b"\n"):
            yield line
            continue
        _drain(handle, max_bytes)
        if on_oversize is not None:
            on_oversize(number)


def _column_pairs(spec: str) -> dict:
    mapping = {}
    for part in spec.split(","):
        field, sep, header = part.partition("=")
        if not sep:
            raise InputError(f"--columns entry {part!r} is not field=Header")
        mapping[field.strip()] = header.strip()
    return mapping


def _column_mapping(spec) -> object:
    """The ``--columns`` value as written: a dict, JSON text, a JSON file or ``field=Header`` pairs."""
    if isinstance(spec, dict):
        return spec
    text = str(spec)
    if not text.lstrip().startswith("{") and Path(text).suffix.lower() != ".json":
        return _column_pairs(text)
    if not text.lstrip().startswith("{"):
        text = Path(text).read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except ValueError as exc:
        raise InputError(f"--columns is not valid JSON: {exc}") from exc


def parse_columns(spec) -> dict[str, str]:
    """``--columns``: ``"title=Page Title,url=Link"`` or the path of a JSON object file."""
    if not spec:
        return {}
    mapping = _column_mapping(spec)
    if not isinstance(mapping, dict) or not all(isinstance(v, str) for v in mapping.values()):
        raise InputError("--columns must map record fields to column names")
    unknown = [k for k in mapping if k not in GENERIC_FIELDS and not k.startswith(("og:", "twitter:"))]
    if unknown:
        raise InputError(f"--columns names unknown fields: {', '.join(sorted(unknown))}")
    return dict(mapping)


class RecordReader:
    """Iterate the records of one input. ``header`` is the snapshot header (``None`` for exports).

    ``skipped`` counts lines that could not be read (snapshots only). Use as a context manager.
    """

    def __init__(self, path, *, input_format="auto", columns=None, max_line_bytes=MAX_LINE_BYTES,
                 max_field_chars=MAX_FIELD_CHARS):  # fmt: skip
        if input_format not in FORMATS:
            raise InputError(f"unknown input format {input_format!r}")
        self.path = Path(path)
        self.columns = parse_columns(columns)
        self.max_line_bytes = max_line_bytes
        self.max_field_chars = max_field_chars
        self.handle = open(self.path, "rb")  # noqa: SIM115 - closed by __exit__/close
        self.header: dict | None = None
        self.skipped = 0
        #: Snapshots: whether the end line of a finished run was read (``None`` for other formats).
        self.complete: bool | None = None
        self._row_bytes = 0
        self.format = self._detect(input_format)
        self._pending: dict | None = None
        if self.format == "snapshot":
            self._read_header()

    # -- context manager -----------------------------------------------------------
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        self.handle.close()

    # -- detection -----------------------------------------------------------------
    def _detect(self, input_format: str) -> str:
        if input_format != "auto":
            return input_format
        start = self.handle.read(4096).lstrip(b"\xef\xbb\xbf \t\r\n")
        self.handle.seek(0)
        if start.startswith(b"{"):
            return "snapshot"
        first = start.split(b"\n", 2)
        names = {normalise_header(n) for line in first[:2] for n in line.decode("utf-8", "replace").split(",")}
        return "screaming-frog" if "address" in names else "csv"  # --columns applies to csv sides only

    # -- snapshot ------------------------------------------------------------------
    def _snapshot_lines(self) -> Iterator[dict]:
        for line in capped_lines(self.handle, self.max_line_bytes, self._oversize):
            text = line.decode("utf-8", "replace").strip().lstrip("﻿")
            if not text:
                continue
            try:
                data = json.loads(text)
            except (ValueError, RecursionError):
                self.skipped += 1
                continue
            if not isinstance(data, dict):
                self.skipped += 1
            elif data.get("kind") == "seo_snapshot":
                if self.header is None:
                    self.header = data
            elif data.get("kind") == END_KIND:
                self.complete = True
            elif isinstance(data.get("url"), str):
                yield data
            else:
                self.skipped += 1

    def _oversize(self, number: int) -> None:
        if self.format != "snapshot":
            raise InputError(f"{self.path.name}: line {number} is longer than {self.max_line_bytes} bytes")
        self.skipped += 1

    def _read_header(self) -> None:
        self.complete = False
        self._lines = self._snapshot_lines()
        self._pending = next(self._lines, None)

    # -- CSV -------------------------------------------------------------------------
    def _text_lines(self) -> Iterator[str]:
        for number, line in enumerate(capped_lines(self.handle, self.max_line_bytes, self._oversize), 1):
            self._row_bytes += len(line)
            if self._row_bytes > 2 * self.max_line_bytes:  # one CSV row over many quoted lines
                raise InputError(f"{self.path.name}: a row near line {number} is over {2 * self.max_line_bytes} bytes")
            text = line.decode("utf-8", "replace")
            yield text.lstrip("﻿") if number == 1 else text

    def _csv_rows(self) -> Iterator[list[str]]:
        previous = csv.field_size_limit()
        csv.field_size_limit(self.max_field_chars)
        try:
            reader = csv.reader(self._text_lines())
            while True:
                self._row_bytes = 0
                try:
                    row = next(reader)
                except StopIteration:
                    return
                except csv.Error as exc:
                    raise InputError(f"{self.path.name}: line {reader.line_num}: {exc}") from exc
                if len(row) > MAX_COLUMNS:
                    raise InputError(f"{self.path.name}: line {reader.line_num} has more than {MAX_COLUMNS} columns")
                yield row
        finally:
            csv.field_size_limit(previous)

    def _csv_records(self) -> Iterator[dict]:
        rows = self._csv_rows()
        header = next(rows, None)
        if header is not None and len(header) == 1 and normalise_header(header[0]) != "address":
            header = next(rows, None)  # a title line ("Internal - HTML") above the header
        if header is None:
            return
        build = _screaming_frog_builder(header) if self.format == "screaming-frog" else self._generic_builder(header)
        for row in rows:
            if any(cell.strip() for cell in row):
                record = build(row)
                if record.get("url"):
                    yield record

    def _generic_builder(self, header: list[str]):
        by_name = {name.strip().lower(): index for index, name in enumerate(header)}
        wanted = {field: field for field in GENERIC_FIELDS}
        wanted.update({name.strip().lower(): name.strip().lower() for name in header if ":" in name})
        wanted.update(self.columns)
        positions = {}
        for field, column in wanted.items():
            index = by_name.get(column.strip().lower())
            if index is not None:
                positions[field] = index
        if "url" not in positions:
            raise InputError(f"{self.path.name}: no URL column (name it 'url' or map it with --columns url=...)")
        return lambda row: _generic_record(row, positions)

    def __iter__(self) -> Iterator[dict]:
        if self.format == "snapshot":
            if self._pending is not None:
                yield self._pending
                self._pending = None
            yield from self._lines
        else:
            yield from self._csv_records()


def _cell(row: list[str], index: int) -> str:
    return row[index].strip() if index < len(row) else ""


def _status(value: str):
    return int(value) if value.isdigit() and len(value) <= 3 else None


def _in_sitemap(value: str):
    lowered = value.lower()
    return True if lowered in _TRUE else (False if lowered in _FALSE else None)


def _hreflang_pairs(value: str) -> list:
    pairs = [part.split(None, 1) for part in value.split(";") if part.strip()]
    return [pair for pair in pairs if len(pair) == 2]


#: Generic CSV fields that are not plain text -> how a cell becomes the record value.
_GENERIC_CONVERTERS = {
    "status": _status,
    "robots": lambda value: [value] if value else [],
    "x_robots_tag": lambda value: [value] if value else [],
    "in_sitemap": _in_sitemap,
    "hreflang": _hreflang_pairs,
}


def _generic_record(row: list[str], positions: dict[str, int]) -> dict:
    record: dict = {}
    for field, index in positions.items():
        value = _cell(row, index)
        if field.startswith(("og:", "twitter:")):
            record.setdefault(field.split(":", 1)[0], {})[field] = [value] if value else []
        else:
            convert = _GENERIC_CONVERTERS.get(field)
            record[field] = convert(value) if convert else value
    return record


def _matching(names: list[str], patterns: dict) -> dict[str, list[int]]:
    """Per field, the positions of the columns whose normalised name matches its pattern."""
    return {field: [i for i, n in enumerate(names) if pattern.match(n)] for field, pattern in patterns.items()}


def _single_columns(names: list[str]) -> dict[str, int]:
    single = {}
    for field, aliases in SCREAMING_FROG_COLUMNS.items():
        index = next((names.index(alias) for alias in aliases if alias in names), None)
        if index is not None:
            single[field] = index
    if "url" not in single:
        raise InputError("the Screaming Frog export has no 'Address' column")
    return single


def _screaming_frog_builder(header: list[str]):
    names = [normalise_header(name) for name in header]
    single = _single_columns(names)
    lists = {field: indexes for field, indexes in _matching(names, SCREAMING_FROG_LISTS).items() if indexes}
    counts = {field: indexes for field, indexes in _matching(names, _SF_COUNTS).items() if indexes}

    def build(row: list[str]) -> dict:
        record: dict = {field: _cell(row, index) for field, index in single.items()}
        if "status" in record:
            record["status"] = _status(record["status"])
        for field, indexes in lists.items():
            record[field] = [v for v in (_cell(row, i) for i in indexes) if v]
        for field, indexes in counts.items():
            record[field] = sum(1 for i in indexes if _cell(row, i))
        if not (record.get("status") and 300 <= record["status"] < 400):
            record.pop("location", None)
        return record

    return build


def open_records(path, **options) -> RecordReader:
    """A :class:`RecordReader` for ``path`` (see the module docstring for ``options``)."""
    return RecordReader(path, **options)
