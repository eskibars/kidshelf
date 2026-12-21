"""Public OverDrive catalog API ("Thunder"), the same one libbyapp.com uses.

No login is needed: search, title details and availability are public.
Endpoints are undocumented; this follows the reverse engineering in
https://github.com/ping/libby-calibre-plugin (overdrive/client.py).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

THUNDER = "https://thunder.api.overdrive.com/v2/"
LOCATE = "https://locate.libbyapp.com/"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 11_1) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/14.0.2 Safari/605.1.15"
)

# Formats a KOReader Kindle with acsm.koplugin can use.
ADOBE_FORMATS = ("ebook-epub-adobe", "ebook-pdf-adobe")
# DRM-free formats (rare: mostly public-domain classics).
OPEN_FORMATS = ("ebook-epub-open", "ebook-pdf-open")
KOREADER_FORMATS = ADOBE_FORMATS + OPEN_FORMATS

SEARCH_TIMEOUT = 10.0  # seconds; KOReader has given up by then anyway

COMICS_SUBJECT = "12"  # "Comic and Graphic Books"


@dataclass
class Title:
    id: str
    title: str
    author: str
    series: str
    formats: list[str]
    available: bool
    available_copies: int | None
    owned_copies: int | None
    wait_days: int | None
    maturity: str
    subjects: list[str]
    cover_url: str | None
    description: str = ""
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def koreader_formats(self) -> list[str]:
        return [f for f in self.formats if f in KOREADER_FORMATS]

    @property
    def koreader_ok(self) -> bool:
        return bool(self.koreader_formats)

    @classmethod
    def from_api(cls, m: dict[str, Any]) -> "Title":
        covers = m.get("covers") or {}
        cover = (covers.get("cover300Wide") or covers.get("cover150Wide") or {}).get("href")
        return cls(
            id=str(m["id"]),
            title=m.get("title", ""),
            author=m.get("firstCreatorName", ""),
            series=m.get("series") or "",
            formats=[f["id"] for f in m.get("formats", [])],
            available=bool(m.get("isAvailable")),
            available_copies=m.get("availableCopies"),
            owned_copies=m.get("ownedCopies"),
            wait_days=m.get("estimatedWaitDays"),
            maturity=((m.get("ratings") or {}).get("maturityLevel") or {}).get("id", ""),
            subjects=[s.get("name", "") for s in m.get("subjects", [])],
            cover_url=cover,
            description=m.get("description") or m.get("fullDescription") or m.get("shortDescription") or "",
            raw=m,
        )


class OverDrive:
    def __init__(self, timeout: float = 30.0, transport: httpx.BaseTransport | None = None) -> None:
        self.http = httpx.Client(
            timeout=timeout,
            transport=transport,
            headers={
                "User-Agent": USER_AGENT,
                "Referer": "https://libbyapp.com/",
                "Origin": "https://libbyapp.com",
            },
            follow_redirects=True,
        )

    def _get(self, url: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        r = self.http.get(url, params={"x-client-id": "dewey", **(params or {})}, **kw)
        r.raise_for_status()
        return r.json()

    def locate(self, query: str) -> list[dict[str, Any]]:
        """Find library systems by branch/suburb name (Libby's "find your library")."""
        r = self.http.get(LOCATE + "autocomplete/" + quote(query))
        r.raise_for_status()
        seen: dict[str, dict[str, Any]] = {}
        for branch in r.json().get("branches", []):
            for s in branch.get("systems", []):
                seen.setdefault(s["fulfillmentId"], {**s, "branch": branch.get("name")})
        return list(seen.values())

    def library(self, key: str) -> dict[str, Any]:
        """Library details. Note `preferredKey` is the key search wants."""
        return self._get(THUNDER + f"libraries/{key}")

    def search(
        self,
        library_key: str,
        query: str = "",
        *,
        subject: str | None = None,
        maturity: str | list[str] | tuple[str, ...] | None = None,
        formats: list[str] | None = None,
        only_available: bool = False,
        sort: str = "relevance",
        per_page: int = 24,
        page: int = 1,
    ) -> tuple[list[Title], dict[str, Any]]:
        """Search a library's ebooks. Returns (titles, raw response incl. facets)."""
        params: dict[str, Any] = {
            "mediaTypes": "ebook",
            "perPage": per_page,
            "page": page,
            "sortBy": sort,
        }
        if query:
            params["query"] = query
        if subject:
            params["subject"] = subject
        if maturity:
            # Several levels = repeat the param (a comma list is rejected).
            params["maturityLevel"] = [maturity] if isinstance(maturity, str) else list(maturity)
        if formats:
            params["format"] = ",".join(formats)
        if only_available:
            params["showOnlyAvailable"] = "true"
        data = self._get(THUNDER + f"libraries/{library_key}/media", params, timeout=SEARCH_TIMEOUT)
        return [Title.from_api(m) for m in data.get("items", [])], data

    def availability(self, library_key: str, title_id: str) -> dict[str, Any] | None:
        """Live availability of one title at one library; None if not owned there."""
        r = self.http.get(
            THUNDER + f"libraries/{library_key}/media/{title_id}/availability",
            params={"x-client-id": "dewey"},
        )
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()

    def media(self, library_key: str, title_id: str) -> Title | None:
        """One title's details as seen by a library; None if not owned there."""
        r = self.http.get(
            THUNDER + f"libraries/{library_key}/media/{title_id}",
            params={"x-client-id": "dewey"},
        )
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return Title.from_api(r.json())

    def format_counts(self, library_key: str, **search_kwargs: Any) -> tuple[int, dict[str, int]]:
        """Total matches and per-format counts, from the search facets."""
        _, data = self.search(library_key, per_page=1, **search_kwargs)
        items = (data.get("facets") or {}).get("formats", {}).get("items", [])
        return data.get("totalItems", 0), {i["id"]: i.get("totalItems") or 0 for i in items}
