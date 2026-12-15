"""External merge sort of text lines, so comparing two sides never holds every URL in memory.

Lines are ``<sort key>\\t<payload>``; neither part may hold a newline, and the key no tab.
:meth:`ExternalSorter.add` collects lines until they take ``chunk_bytes`` of memory
(``sys.getsizeof``: a line of Cyrillic text takes twice the bytes of an ASCII one, emoji
four times), then sorts them and writes the chunk to a temporary file. :meth:`ExternalSorter.lines`
merges the chunk files with :func:`heapq.merge` (stable: of two lines with the same key,
the one added first comes first). More than ``fan_in`` chunk files are first merged in
groups, so the number of open files stays bounded.

Peak memory is a little over ``chunk_bytes`` (the lines, the list and their keys during
the sort), whatever the number of lines; :meth:`ExternalSorter.finish` writes the last
chunk, so a finished side holds nothing while the next one is read. Disk use is about
the size of the input, twice while a merge pass runs. Files are written to
``directory`` (default: the system's temporary directory) and removed by
:meth:`ExternalSorter.close`.
"""

from __future__ import annotations

import heapq
import os
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

__all__ = ["ExternalSorter", "line_key"]

#: Bytes of lines held in memory before a chunk is sorted and written (1,000,000 records of
#: about 1.2 KB fit in under 64 chunks: one merge level).
DEFAULT_CHUNK_BYTES = 32 * 1024 * 1024
#: Chunk files merged at once.
DEFAULT_FAN_IN = 64


def line_key(line: str) -> str:
    """The sort key of a line: the text before the first tab."""
    return line[: line.find("\t")]


class ExternalSorter:
    """Sort lines larger than memory. Use as a context manager, or call :meth:`close`."""

    def __init__(self, directory=None, *, chunk_bytes: int = DEFAULT_CHUNK_BYTES, fan_in: int = DEFAULT_FAN_IN):
        self._tmp = tempfile.TemporaryDirectory(prefix="seo-suite-sort-", dir=directory)
        self.directory = Path(self._tmp.name)
        self.chunk_bytes = max(1024, chunk_bytes)
        self.fan_in = max(2, fan_in)
        self._buffer: list[str] = []
        self._held = 0
        self._chunks: list[Path] = []
        self._counter = 0
        self.count = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        self._buffer = []
        self._tmp.cleanup()

    # -- writing -----------------------------------------------------------------
    def add(self, key: str, payload: str) -> None:
        line = f"{key}\t{payload}\n"
        self._buffer.append(line)
        self._held += sys.getsizeof(line)
        self.count += 1
        if self._held >= self.chunk_bytes:
            self._spill()

    def finish(self) -> None:
        """Write the lines still held to a chunk file (no more :meth:`add` is expected)."""
        self._spill()

    def _new_path(self) -> Path:
        self._counter += 1
        return self.directory / f"chunk-{self._counter:06d}.txt"

    def _spill(self) -> None:
        if not self._buffer:
            return
        self._buffer.sort(key=line_key)
        path = self._new_path()
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.writelines(self._buffer)
        self._chunks.append(path)
        self._buffer = []
        self._held = 0

    # -- reading ------------------------------------------------------------------
    @staticmethod
    def _read(path: Path) -> Iterator[str]:
        with open(path, encoding="utf-8", newline="\n") as handle:
            yield from handle

    def _merge_group(self, paths: list[Path]) -> Path:
        out = self._new_path()
        with open(out, "w", encoding="utf-8", newline="\n") as handle:
            handle.writelines(heapq.merge(*(self._read(p) for p in paths), key=line_key))
        for path in paths:
            os.remove(path)
        return out

    def _final_chunks(self) -> list[Path]:
        self._spill()
        chunks = self._chunks
        while len(chunks) > self.fan_in:
            chunks = [self._merge_group(chunks[i : i + self.fan_in]) for i in range(0, len(chunks), self.fan_in)]
        self._chunks = chunks
        return chunks

    def lines(self) -> Iterator[str]:
        """Every line added, sorted by key, each ending with ``\\n``. Call once, after the last :meth:`add`."""
        chunks = self._final_chunks()
        return heapq.merge(*(self._read(p) for p in chunks), key=line_key)

    def to_file(self) -> Path:
        """Merge into one sorted file (kept until :meth:`close`) that can be read several times."""
        chunks = self._final_chunks()
        if len(chunks) == 1:
            return chunks[0]
        path = self._merge_group(chunks)
        self._chunks = [path]
        return path

    @classmethod
    def read_file(cls, path: Path) -> Iterator[str]:
        return cls._read(path)
