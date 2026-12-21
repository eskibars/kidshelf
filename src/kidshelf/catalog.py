"""One merged catalog over every library we hold a card for, on every provider.

Each library is searched in parallel with the kid filters (audience +
KOReader-readable formats), then results are interleaved and de-duplicated.
Title ids are global within a provider (OverDrive ids; BorrowBox product ids,
prefixed "bb-"), so the same book at two libraries merges into one entry that
remembers where it can be borrowed.

KOReader gives up on a page after 10 seconds of silence, so a page is built from
whichever libraries answered within DEADLINE. Slower ones keep going in the
background and their answer is kept for a few minutes, ready for a retry.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Protocol

from .config import Rules
from .model import Library
from .overdrive import Title

log = logging.getLogger(__name__)

PER_LIBRARY_PAGE = 20
DEADLINE = 6.0  # seconds; KOReader's own limit is 10 (socketutil.LARGE_BLOCK_TIMEOUT)
KEEP = 180.0  # seconds a library's answer is reused (going back, retrying)
KEEP_MAX = 200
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
    missed: list[str] = field(default_factory=list)  # libraries that failed or were too slow


class Catalog:
    def __init__(self, sources: list[Source], rules: Rules, deadline: float = DEADLINE) -> None:
        self.sources = sources
        self.rules = rules
        self.deadline = deadline
        self._pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="catalog")
        self._answers: dict[tuple, tuple[float, Future]] = {}
        self._lock = threading.Lock()

    def warm(self) -> None:
        """Look up every library's details, so the first search doesn't have to."""
        for src in self.sources:
            try:
                src.libraries()
            except Exception as e:
                log.warning("couldn't look up %s libraries: %s", src.name, e)

    def _ask(self, src: Source, lib: Library, query: str, shelf: str | None,
             page: int) -> Future:
        """One library's answer: a recent one, one already on its way, or a new request."""
        key = (src.name, lib.key, query.lower(), shelf, page)
        now = time.monotonic()
        with self._lock:
            for k in [k for k, (at, f) in self._answers.items()
                      if f.done() and (now - at > KEEP or f.exception())]:
                del self._answers[k]
            while len(self._answers) >= KEEP_MAX:
                del self._answers[next(iter(self._answers))]
            if key in self._answers:
                return self._answers[key][1]
            fut = self._pool.submit(src.search, lib, query=query, shelf=shelf, page=page,
                                    per_page=PER_LIBRARY_PAGE)
            self._answers[key] = (now, fut)
            return fut

    def _fan_out(self, *, query: str = "", shelf: str | None = None, page: int = 1,
                 ) -> tuple[list[tuple[Library, list[Title], int]], list[str]]:
        """(answers in library order, names of libraries that failed or were too slow)"""
        start = time.monotonic()
        missed: list[str] = []

        def collect(jobs: list[tuple[str, Future]]) -> list:
            """Each job's result in order; None (and noted in `missed`) without one in time."""
            left = max(0.0, self.deadline - (time.monotonic() - start))
            done, _ = wait([f for _, f in jobs], timeout=left)
            out = []
            for name, f in jobs:
                if f not in done:
                    log.warning("%s hasn't answered after %.1fs; leaving it out", name, self.deadline)
                elif f.exception():  # one library down shouldn't break the shelf
                    log.warning("search at %s failed: %s", name, f.exception())
                else:
                    out.append(f.result())
                    continue
                out.append(None)
                missed.append(name)
            return out

        def tagged(src: Source) -> list[tuple[Source, Library]]:
            return [(src, lib) for lib in src.libraries()]

        found = collect([(src.name, self._pool.submit(tagged, src)) for src in self.sources])
        pairs = [pair for group in found if group for pair in group]
        answers = collect([(lib.name, self._ask(src, lib, query, shelf, page)) for src, lib in pairs])
        results = [(lib, *answer) for (_, lib), answer in zip(pairs, answers) if answer is not None]
        log.info("%s page %d: %d of %d libraries in %.1fs", shelf or "search", page,
                 len(results), len(pairs), time.monotonic() - start)
        return results, missed

    def _merge(self, answers: tuple[list[tuple[Library, list[Title], int]], list[str]],
               page: int, available_first: bool) -> Page:
        results, missed = answers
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
        return Page(merged, has_more, sum(total for _, _, total in results), missed)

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
