"""The redirect file formats (F09): CSV and JSON Lines, read and written as streams.

Both formats identify a rule by its natural key (site, language, match type and
normalised source), never by a database id.

- **CSV**, UTF-8 with or without a byte order mark. The header row names the
  columns: ``source``, ``target`` and ``status`` are required, the others in
  :data:`CSV_OPTIONAL` are optional, any other column is an error.
- **JSON Lines**: a header line ``{"format": "django-seo-suite", "version": 1,
  "kind": "redirects"}``, then one JSON object per rule. Lossless: it also
  carries ``source_object``, the hit counts and the timestamps (the counts and
  times are ignored on import).

Formula injection: a CSV cell that a spreadsheet would run as a formula (it
starts with ``=``, ``+``, ``-``, ``@``, a tab or a carriage return) is written
with a leading ``'``. A cell that already starts with ``'`` followed by such a
character gets one more, so :func:`unescape_cell` restores every value exactly.

Readers never load the whole file: rows are parsed one at a time from a binary
stream. Nothing in a file is executed, evaluated or imported as a dotted path.
"""

from __future__ import annotations

import codecs
import csv
import hashlib
import io
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass

FORMAT_NAME = "django-seo-suite"
FORMAT_VERSION = 1
KIND = "redirects"
CSV = "csv"
JSONL = "jsonl"
FORMATS = (CSV, JSONL)

CSV_REQUIRED = ("source", "target", "status")
CSV_OPTIONAL = ("match_type", "site_id", "language", "keep_query", "enabled", "auto_created", "note")
CSV_COLUMNS = CSV_REQUIRED + CSV_OPTIONAL
#: Read from JSON Lines on top of the CSV columns.
JSONL_IMPORTED = ("source_object",)
#: Written to JSON Lines and ignored on import.
JSONL_EXPORT_ONLY = ("hits", "last_hit_at", "created_at", "updated_at")
JSONL_KEYS = CSV_COLUMNS + JSONL_IMPORTED + JSONL_EXPORT_ONLY

#: Longest JSON line, in characters: two 2000-character paths with escapes fit easily.
MAX_LINE = 16_384
#: Most characters in one CSV cell (the csv module's own limit is far higher).
MAX_CELL = 4_096
#: Bytes read per step when a file is checked and hashed.
CHUNK = 1 << 16

# formula characters, plus their full-width forms, which some spreadsheets also evaluate
_FORMULA_START = frozenset("=+-@\t\r\n\uff1d\uff0b\uff0d\uff20")
#: Most characters in one CSV record: every column at its longest, quoted.
MAX_RECORD = 12 * (MAX_CELL + 3)


class FileError(ValueError):
    """The file cannot be imported at all (encoding, header, size): nothing is written."""


class RowError(ValueError):
    """One row cannot be read; the other rows can."""

    def __init__(self, number: int, line: int, message: str):
        super().__init__(message)
        self.number = number
        self.line = line
        self.message = message


@dataclass(frozen=True)
class Row:
    """One data row: its number (1 = the first row after the header), its line, its values."""

    number: int
    line: int
    values: dict


# --- formula escaping ------------------------------------------------------------------


def escape_cell(value: str) -> str:
    """``value`` made safe to open in a spreadsheet; :func:`unescape_cell` reverses it."""
    if value and _risky(value):
        return "'" + value
    return value


def _risky(value: str) -> bool:
    """Whether ``value``, without leading quotes, starts a formula (also after leading spaces)."""
    rest = value.lstrip("'")
    return rest[:1] in _FORMULA_START or rest.lstrip()[:1] in _FORMULA_START


def unescape_cell(value: str) -> str:
    """Remove the ``'`` that :func:`escape_cell` added (only before a formula character)."""
    if value.startswith("'") and _risky(value):
        return value[1:]
    return value


# --- checking a file ------------------------------------------------------------------


@dataclass(frozen=True)
class FileInfo:
    size: int
    sha256: str


def inspect_file(stream, *, max_bytes: int | None = None) -> FileInfo:
    """Read ``stream`` (binary) once: refuse bytes that are not UTF-8 or a file over ``max_bytes``.

    Returns the size and SHA-256. It runs before any row is imported, so a file
    whose end is broken does not leave the first half imported.
    """
    decoder = codecs.getincrementaldecoder("utf-8")()
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(CHUNK):
        size += len(chunk)
        if max_bytes is not None and size > max_bytes:
            raise FileError(f"The file is larger than {max_bytes:,} bytes.")
        digest.update(chunk)
        try:
            decoder.decode(chunk)
        except UnicodeDecodeError as exc:
            raise FileError(
                f"The file is not UTF-8 (invalid byte near byte {size - len(chunk) + exc.start:,})."
            ) from None
    try:
        decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        raise FileError("The file is not UTF-8 (it ends in the middle of a character).") from None
    if size == 0:
        raise FileError("The file is empty.")
    return FileInfo(size=size, sha256=digest.hexdigest())


def guess_format(name: str) -> str | None:
    lowered = name.lower()
    if lowered.endswith(".csv"):
        return CSV
    if lowered.endswith((".jsonl", ".ndjson", ".json")):
        return JSONL
    return None


# --- reading --------------------------------------------------------------------------


def read_rows(stream, fmt: str) -> Iterator[Row | RowError]:
    """Yield each data row of ``stream`` (binary), or a :class:`RowError` for a row that cannot be read.

    The header is checked first: :class:`FileError` for a missing or unknown
    column, a repeated column, or a JSON Lines header of another format, version
    or kind.
    """
    text = io.TextIOWrapper(stream, encoding="utf-8-sig", newline="" if fmt == CSV else None)
    try:
        if fmt == CSV:
            yield from _read_csv(text)
        elif fmt == JSONL:
            yield from _read_jsonl(text)
        else:
            raise FileError(f"Unknown format {fmt!r}: use csv or jsonl.")
    finally:
        text.detach()  # leave the caller's stream open


def check_structure(stream, fmt: str) -> int:
    """Read the whole file once and count its rows; :class:`FileError` if it cannot be read to the end.

    Run before the first batch is written, so that a broken file (a bad header, an
    unterminated quote, an overlong line) imports nothing. Row errors are left to
    the import, which reports each one.
    """
    rows = 0
    for _item in read_rows(stream, fmt):
        rows += 1
    return rows


class _BoundedLines:
    """Physical lines of ``text``, refusing one longer than :data:`MAX_LINE` (no unbounded read).

    ``since_record`` counts the characters handed out since :meth:`record_done`; a
    CSV record (which may span lines inside quotes) longer than :data:`MAX_RECORD`
    is refused, so an unclosed quote cannot pull the rest of the file into memory.
    """

    def __init__(self, text, *, per_line: bool = False):
        self.text = text
        self.per_line = per_line  # JSON Lines: every line is a record
        self.number = 0
        self.since_record = 0

    def __iter__(self):
        return self

    def __next__(self) -> str:
        line = self.text.readline(MAX_LINE + 1)
        if not line:
            raise StopIteration
        self.number += 1
        if len(line) > MAX_LINE and not line.endswith("\n"):
            raise FileError(f"Line {self.number:,} is longer than {MAX_LINE:,} characters.")
        self.since_record = len(line) if self.per_line else self.since_record + len(line)
        if self.since_record > MAX_RECORD:
            raise FileError(
                f"The record ending at line {self.number:,} is longer than {MAX_RECORD:,} characters "
                "(is a quote left open?)."
            )
        return line

    def record_done(self) -> None:
        self.since_record = 0


def _bounded_lines(text) -> Iterator[str]:
    """Physical lines of ``text``, each its own record; see :class:`_BoundedLines`."""
    return _BoundedLines(text, per_line=True)


def _csv_header(reader) -> list[str]:
    try:
        header = next(reader)
    except StopIteration:
        raise FileError("The file has no header row.") from None
    except csv.Error as exc:
        raise FileError(f"The header row cannot be read: {exc}.") from None
    header = [name.strip().lower() for name in header]
    unknown = [name for name in header if name not in CSV_COLUMNS]
    if unknown:
        shown = ", ".join(name[:40] for name in sorted(set(unknown))[:5])
        raise FileError(f"Unknown column(s): {shown}. Columns: {', '.join(CSV_COLUMNS)}.")
    if len(set(header)) != len(header):
        raise FileError("A column is named twice in the header row.")
    missing = [name for name in CSV_REQUIRED if name not in header]
    if missing:
        raise FileError(f"Missing required column(s): {', '.join(missing)}.")
    return header


def _read_csv(text) -> Iterator[Row | RowError]:
    lines = _BoundedLines(text)
    reader = csv.reader(lines, strict=True)
    header = _csv_header(reader)
    number = 0
    while True:
        lines.record_done()
        try:
            cells = next(reader)
        except StopIteration:
            return
        except csv.Error as exc:
            # The csv module cannot resynchronise reliably after a malformed record.
            raise FileError(f"Line {reader.line_num:,} cannot be read as CSV: {exc}.") from None
        if not cells or cells == [""]:
            continue  # blank line
        number += 1
        yield _csv_row(number, reader.line_num, header, cells)


def _csv_row(number: int, line: int, header: list[str], cells: list[str]) -> Row | RowError:
    if len(cells) != len(header):
        return RowError(number, line, f"row {number} (line {line}): {len(cells)} cells, the header has {len(header)}")
    if any(len(cell) > MAX_CELL for cell in cells):
        return RowError(number, line, f"row {number} (line {line}): a cell is longer than {MAX_CELL:,} characters")
    return Row(number, line, {name: unescape_cell(cell) for name, cell in zip(header, cells, strict=True)})


def _jsonl_header(lines: Iterator[str]) -> int:
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            header = json.loads(line)
        except ValueError:
            raise FileError("The first line is not a JSON Lines header.") from None
        if not isinstance(header, dict) or header.get("format") != FORMAT_NAME:
            raise FileError(f'The first line must be {{"format": "{FORMAT_NAME}", "version": 1, "kind": "{KIND}"}}.')
        if header.get("kind") != KIND:
            raise FileError(f"The file holds {header.get('kind')!r}, not {KIND!r}.")
        version = header.get("version")
        if not isinstance(version, int) or isinstance(version, bool) or version != FORMAT_VERSION:
            raise FileError(f"Format version {version!r} is not supported (this version reads {FORMAT_VERSION}).")
        return line_number
    raise FileError("The file has no header line.")


def _read_jsonl(text) -> Iterator[Row | RowError]:
    lines = _bounded_lines(text)
    line_number = _jsonl_header(lines)
    number = 0
    for line in lines:
        line_number += 1
        if not line.strip():
            continue
        number += 1
        yield _jsonl_row(number, line_number, line)


def _jsonl_row(number: int, line_number: int, line: str) -> Row | RowError:
    where = f"row {number} (line {line_number})"
    try:
        values = json.loads(line, parse_constant=_refuse_constant)
    except ValueError as exc:
        return RowError(number, line_number, f"{where}: not valid JSON ({exc})")
    if not isinstance(values, dict):
        return RowError(number, line_number, f"{where}: not a JSON object")
    unknown = sorted(set(values) - set(JSONL_KEYS))
    if unknown:
        return RowError(number, line_number, f"{where}: unknown key(s) {', '.join(map(str, unknown))}")
    return Row(number, line_number, values)


def _refuse_constant(name: str):
    raise ValueError(f"{name} is not allowed")


# --- writing --------------------------------------------------------------------------


class _Echo:
    """A file-like object whose ``write`` returns what it was given (for ``csv.writer``)."""

    def write(self, value: str) -> str:
        return value


def csv_lines(rows: Iterable[dict]) -> Iterator[str]:
    """CSV text, one line per rule, header first; formula cells escaped."""
    writer = csv.writer(_Echo())
    yield writer.writerow(CSV_COLUMNS)
    for row in rows:
        yield writer.writerow([escape_cell(_csv_text(row.get(name))) for name in CSV_COLUMNS])


def _csv_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def jsonl_lines(rows: Iterable[dict]) -> Iterator[str]:
    """JSON Lines text: the header line, then one object per rule."""
    yield json.dumps({"format": FORMAT_NAME, "version": FORMAT_VERSION, "kind": KIND}) + "\n"
    for row in rows:
        yield json.dumps(row, ensure_ascii=False, default=str) + "\n"


def lines(rows: Iterable[dict], fmt: str) -> Iterator[str]:
    return csv_lines(rows) if fmt == CSV else jsonl_lines(rows)
