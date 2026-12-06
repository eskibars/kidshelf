"""One merged catalog over every library we hold a card for, on every provider.

Each library is searched in parallel with the kid filters (audience +
KOReader-readable formats), then results are interleaved and de-duplicated.
Title ids are global within a provider (OverDrive ids; BorrowBox product ids,
prefixed "bb-"), so the same book at two libraries merges into one entry that
remembers where it can be borrowed.
"""

from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Protocol

from .config import Rules
from .model import Library
from .overdrive import Title

log = logging.getLogger(__name__)

PER_LIBRARY_PAGE = 20
SHELF_NAMES = ("comics-popular", "comics-new", "all-popular")


class Source(Protocol):
    """Public search for one provider's libraries."""

    name: str

    def libraries(self) -> list[Library]: ...

    def search(self, lib: Library, *, query: str = "", shelf: str | None = None,
               page: int = 1, per_page: int = PER_LIBRARY_PAGE) -> tuple[list[Title], int]: ...


@dataclass
class Where:
    library: Library
    available: bool
    available_copies: int | None
    wait_days: int | None


@dataclass
class Book:
    title: Title
    where: list[Where] = field(default_factory=list)

    @property
    def id(self) -> str:
        return self.title.id

    @property
    def available(self) -> bool:
        return any(w.available for w in self.where)

    @property
    def wait_days(self) -> int | None:
        waits = [w.wait_days for w in self.where if w.wait_days is not None]
        return min(waits) if waits else None

    @property
    def available_at(self) -> list[str]:
        return [w.library.name for w in self.where if w.available]


@dataclass
class Page:
    books: list[Book]
    has_more: bool
    total: int  # sum over libraries, before de-duplication


class Catalog:
    def __init__(self, sources: list[Source], rules: Rules) -> None:
        self.sources = sources
        self.rules = rules

    def _fan_out(self, *, query: str = "", shelf: str | None = None,
                 page: int = 1) -> list[tuple[Library, list[Title], int]]:
        jobs = [(src, lib) for src in self.sources for lib in src.libraries()]
        if not jobs:
            return []

        def one(job: tuple[Source, Library]) -> tuple[Library, list[Title], int]:
            src, lib = job
            try:
                titles, total = src.search(lib, query=query, shelf=shelf, page=page,
                                           per_page=PER_LIBRARY_PAGE)
                return lib, titles, total
            except Exception as e:  # one library down shouldn't break the shelf
                log.warning("search at %s (%s) failed: %s", lib.key, src.name, e)
                return lib, [], 0

        with ThreadPoolExecutor(max_workers=min(8, len(jobs))) as pool:
            return list(pool.map(one, jobs))

    def _merge(self, results: list[tuple[Library, list[Title], int]], page: int,
               available_first: bool) -> Page:
        books: dict[str, Book] = {}
        order: list[str] = []
        # Round-robin so each library's best matches surface near the top.
        longest = max((len(t) for _, t, _ in results), default=0)
        for i in range(longest):
            for lib, titles, _ in results:
                if i >= len(titles):
                    continue
                t = titles[i]
                if not t.koreader_ok or (t.maturity and t.maturity not in self.rules.maturity):
                    continue
                if t.id not in books:
                    books[t.id] = Book(t)
                    order.append(t.id)
                books[t.id].where.append(
                    Where(lib, t.available, t.available_copies, t.wait_days)
                )
        merged = [books[i] for i in order]
        if available_first:
            merged.sort(key=lambda b: not b.available)  # stable: keeps relevance order
        has_more = any(page * PER_LIBRARY_PAGE < total for _, _, total in results)
        return Page(merged, has_more, sum(total for _, _, total in results))

    def search(self, query: str, page: int = 1) -> Page:
        """Free-text search over everything he's allowed to see, in relevance order.

        (Sorting available-first pushed unrelated books above the series he asked for.)
        """
        return self._merge(self._fan_out(query=query, page=page), page, available_first=False)

    def browse(self, shelf: str, page: int = 1) -> Page:
        """Pre-built shelves. All only show what can be borrowed right now."""
        if shelf not in SHELF_NAMES:
            raise KeyError(shelf)
        return self._merge(self._fan_out(shelf=shelf, page=page), page, available_first=False)
