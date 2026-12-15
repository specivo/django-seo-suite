"""Sort the two sides of a comparison on disk and walk them as pairs.

Both ``seo_compare`` and ``seo_pin`` use :class:`SortedSides`: each input is read
streaming (:mod:`.readers`), every record normalised (:func:`.records.comparable`) and
added to an external sort keyed by ``<key>\\0<exact key>``. :meth:`SortedSides.pairs`
then merges the two sorted streams (:func:`.compare.join_sorted`). With ``reusable=True``
each side is merged into one sorted file, so the pairs can be walked more than once
(``seo_pin`` walks them twice).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field

from .compare import CompareContext, join_sorted
from .extsort import DEFAULT_CHUNK_BYTES, ExternalSorter
from .readers import InputError, open_records
from .records import comparable

__all__ = ["SideInfo", "SortOptions", "SortedSides"]


@dataclass
class SortOptions:
    """How :class:`SortedSides` reads and sorts: reader options per side, host matching, temp files."""

    before: dict = field(default_factory=dict)
    after: dict = field(default_factory=dict)
    match_host: bool = False
    tmp_dir: str | None = None
    chunk_bytes: int = DEFAULT_CHUNK_BYTES
    reusable: bool = False


@dataclass
class SideInfo:
    """What was read from one side."""

    path: str
    format: str = ""
    records: int = 0
    skipped: int = 0
    header: dict | None = None
    extra: dict = field(default_factory=dict)
    #: Snapshots: the file ends with the line of a finished run; ``None`` for crawl exports.
    complete: bool | None = None

    @property
    def robots_txt(self) -> str | None:
        value = (self.header or {}).get("robots_txt")
        return value if isinstance(value, str) else None


class SortedSides:
    """The before and after inputs, normalised and sorted. Use as a context manager."""

    def __init__(self, before, after, options: SortOptions | None = None):
        options = options or SortOptions()
        self.match_host = options.match_host
        self._sorters = [ExternalSorter(options.tmp_dir, chunk_bytes=options.chunk_bytes) for _ in range(2)]
        try:
            self.before = self._sort(before, self._sorters[0], options.before)
            self.after = self._sort(after, self._sorters[1], options.after)
            self._files = [sorter.to_file() for sorter in self._sorters] if options.reusable else None
        except BaseException:
            self.close()
            raise
        self._used = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        for sorter in self._sorters:
            sorter.close()

    def _sort(self, path, sorter: ExternalSorter, options: dict) -> SideInfo:
        info = SideInfo(str(path))
        with open_records(path, **options) as reader:
            info.format = reader.format
            for raw in reader:
                record = comparable(raw, match_host=self.match_host)
                payload = json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str)
                sorter.add(f"{record['key']}\0{record['exact']}", payload)
                info.records += 1
            info.skipped = reader.skipped
            info.header = reader.header
            info.complete = reader.complete
        sorter.finish()  # this side's last lines go to disk before the other side is read
        return info

    def check_comparable(self, *, allow_incomplete: bool = False) -> None:
        """Raise :class:`.readers.InputError` when a side cannot stand for the site: no records, or a
        snapshot that was stopped before the end (unless ``allow_incomplete``)."""
        for info in (self.before, self.after):
            if not info.records:
                raise InputError(f"{info.path} has no records: nothing to compare")
            if info.complete is False and not allow_incomplete:
                raise InputError(
                    f"{info.path} is an unfinished snapshot: run seo_snapshot again until it completes, "
                    "or pass --allow-incomplete"
                )

    def context(self, pattern_of=None) -> CompareContext:
        return CompareContext(self.before.robots_txt, self.after.robots_txt, pattern_of)

    def pairs(self) -> Iterator[tuple[dict | None, dict | None]]:
        """``(before, after)`` records per URL in key order. Once, unless ``reusable``."""
        if self._files is not None:
            return join_sorted(ExternalSorter.read_file(self._files[0]), ExternalSorter.read_file(self._files[1]))
        if self._used:
            raise RuntimeError("the sorted sides were already read; pass reusable=True to read them again")
        self._used = True
        return join_sorted(self._sorters[0].lines(), self._sorters[1].lines())
