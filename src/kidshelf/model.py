"""Provider-neutral shapes: a library, a loan, a hold."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class Library:
    key: str  # Libby: Thunder preferredKey; BorrowBox: the subdomain ("yourlibrary")
    website_id: int  # Libby websiteId; BorrowBox siteId
    name: str
    provider: str = "libby"


@dataclass
class Loan:
    card_id: str
    title_id: str
    title: str
    author: str
    cover_url: str | None
    due: str  # ISO date
    card_label: str
    readable: bool  # can be opened in KOReader (Adobe or DRM-free)
    kid_card: bool = False  # always counts as his (on a kid card, or delivered for him)
    library: str = ""
    ref: Any = None  # provider's own handle (e.g. BorrowBox loan id)


@dataclass
class Hold:
    card_id: str
    title_id: str
    title: str
    author: str
    cover_url: str | None
    card_label: str
    position: int | None
    wait_days: int | None
    ready: bool
    kid_card: bool = False
    library: str = ""
    ref: Any = None
    note: str | None = None  # status in plain words, when position/wait don't say it
