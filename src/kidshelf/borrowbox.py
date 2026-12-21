"""BorrowBox (Bolinda) web API, as used by <library>.borrowbox.com.

Undocumented: mapped from the web app's own JavaScript (2026-12).

- Every request carries `app-siteId` / `app-language` headers. Requests that
  change something echo the XSRF-TOKEN cookie as X-XSRF-TOKEN, as the web
  app's HTTP client does. The site id comes from the library's home page.
- Search is public (no login).
- Account calls use the `session` cookie set by
  POST /api/v1/auth/login {username: card number, password: PIN}.
- Loans and reservations both live under /api/v3/loans (moved from /api/v1/loans,
  which started answering 404, some time between 2026-12-06 and 2026-12-21):
      GET    /api/v3/loans/buckets?size=200    both, {"slots": [{"items": [{product, loan}]}]}
      POST   /api/v3/loans?productId=X&loanType=loan|reserve
      DELETE /api/v3/loans/{id}                return early / cancel reservation
  Download info (`downloadInfo.acsUrl`, the .acsm link) is on the loan's
  access page /home/my-loans/access/{id}.
"""

from __future__ import annotations

import html
import json
import logging
import math
import re
import threading
import time
from datetime import datetime
from typing import Any
from urllib.parse import urljoin

import httpx

from .errors import LibraryError
from .overdrive import Title

log = logging.getLogger(__name__)

# A current browser: older ones are redirected to /outdated.html.
USER_AGENT = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 "
              "(KHTML, like Gecko) Version/17.0 Safari/605.1.15")
SEARCH_TIMEOUT = 10.0  # seconds; KOReader has given up by then anyway
LOANS_PAGE = 200
SEARCH_FIELDS = ("TITLE", "SERIES", "AUTHOR", "NARRATOR", "GENRE", "ISBN")
COMICS_GENRE = "1330"  # "Comics & Graphic Novels"
# kidshelf maturity levels -> BorrowBox ageCategory filter values
AGE_CATEGORY = {"juvenile": "Children", "youngadult": "Young Adult",
                "generalcontent": "Adult", "adultonly": "Adult"}
# product.ageCategory -> kidshelf maturity level
MATURITY = {"children": "juvenile", "youngAdult": "youngadult", "adult": "generalcontent"}

# errorKeys worth reacting to
ERR_ALREADY_ON_LOAN = "err.loan.request.invalid.alreadyOnLoan"
ERR_ALREADY_ON_RESERVE = "err.loan.request.invalid.alreadyOnReserve"
ERR_ALREADY_RETURNED = "err.loan.request.invalid.alreadyReturnedOrCancelled"
ERR_ONLY_FOR_LOAN = "err.loan.request.invalid.availableOnlyForLoan"
ERR_ONLY_FOR_RESERVE = "err.loan.request.invalid.availableOnlyForReserve"
ERR_NO_CREDITS = "err.loan.request.invalid.notEnoughCredits"
ERR_AGE = "err.loan.request.invalid.ageRestriction"
ERR_RETURN_ADE = "err.loan.return.failed.fulfilled_by_ade"
ERR_RETURN_LIMITS = ("err.loan.return.daily_limit_exceeded",
                     "err.loan.return.weekly_limit_exceeded",
                     "err.loan.return.monthly_limit_exceeded")


class BorrowBoxError(LibraryError):
    @property
    def keys(self) -> list[str]:
        body = self.body if isinstance(self.body, dict) else {}
        return [str(k) for k in body.get("errorKeys") or []]


def host_for(library: str) -> str:
    """"yourlibrary" -> "yourlibrary.borrowbox.com" (a full host name is kept as is)."""
    return library if "." in library else f"{library}.borrowbox.com"


def _error(method: str, path: str, r: httpx.Response) -> BorrowBoxError:
    try:
        body: Any = r.json()
    except ValueError:
        body = r.text[:300]
    detail = ""
    if isinstance(body, dict):
        detail = "; ".join(str(m) for m in body.get("localizedMessages") or body.get("messages") or [])
        keys = body.get("errorKeys")
        if keys:
            detail = f"{detail} {keys}".strip()
    return BorrowBoxError(f"{method} {path} -> {r.status_code}: {detail or body}", r.status_code, body)


def find_dict_with(obj: Any, key: str) -> dict[str, Any] | None:
    """First dict (depth-first) that has `key`."""
    if isinstance(obj, dict):
        if key in obj:
            return obj
        children = obj.values()
    elif isinstance(obj, list):
        children = obj
    else:
        return None
    for child in children:
        found = find_dict_with(child, key)
        if found is not None:
            return found
    return None


def _epoch_seconds(value: float) -> float:
    """BorrowBox mixes epoch seconds and milliseconds; its web app tells them apart like this."""
    return value if abs(value) < 1e11 else value / 1000


def days_until(epoch: Any, now: float | None = None) -> int | None:
    if not isinstance(epoch, (int, float)):
        return None
    return max(0, math.ceil((_epoch_seconds(epoch) - (now or time.time())) / 86400))


def iso_date(value: Any) -> str:
    """BorrowBox dates come as epoch seconds, epoch milliseconds or ISO strings."""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(_epoch_seconds(value)).date().isoformat()
    return str(value or "")[:10]


def koreader_formats(product: dict[str, Any]) -> list[str]:
    """Map to kidshelf's format ids. Only Adobe-protected EPUB/PDF for now
    (DRM-free BorrowBox downloads are a plain file, not an .acsm)."""
    loan_format = product.get("loanFormat") or (product.get("formatSpecifics") or {}).get("loanFormat")
    if loan_format not in (None, "eBooks"):
        return []
    if product.get("downloadProtection") != "encryptedAcs":
        return []
    return ["ebook-pdf-adobe"] if str(product.get("format", "")).lower() == "pdf" else ["ebook-epub-adobe"]


def first_author(product: dict[str, Any]) -> str:
    for a in product.get("authors") or []:
        if a.get("name"):
            return str(a["name"])
    return ""


def bucket_loans(data: Any) -> list[dict[str, Any]]:
    """Flatten GET /api/v3/loans/buckets into one dict per loan or reservation:
    {"id", "loanType": "active" | "reserve", "endDate", ..., "product": {...}}.

    Magazines nest their loans under `issues`; an entry without a loan is only a heading.
    """
    out = []
    for slot in data.get("slots") or []:
        for item in slot.get("items") or []:
            for entry in (item, *(item.get("issues") or [])):
                loan = entry.get("loan") or {}
                if loan.get("loanType") not in ("active", "reserve"):
                    continue
                out.append({**loan, "id": str(loan.get("loanId") or ""),
                            "product": entry.get("product") or {}})
    return out


def product_to_title(p: dict[str, Any]) -> Title:
    avail = p.get("availability") or {}
    status = avail.get("status") or avail.get("availabilityStatus")
    available = status == "AVAILABLE"
    return Title(
        id=f"bb-{p['productId']}",
        title=p.get("title") or "",
        author=first_author(p),
        series=p.get("seriesName") or "",
        formats=koreader_formats(p),
        available=available,
        available_copies=None,
        owned_copies=None,
        wait_days=None if available else days_until(avail.get("nextAvailableDate")),
        maturity=MATURITY.get(str(p.get("ageCategory")), ""),
        subjects=[g.get("name", "") for g in p.get("genres") or []],
        cover_url=p.get("coverUrl"),
        description=p.get("summary") or p.get("description") or p.get("synopsis") or "",
        raw=p,
    )


class BorrowBox:
    """One library's BorrowBox site. Unauthenticated until login()."""

    def __init__(self, library: str, *, language: str = "en", timeout: float = 30.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        self.host = host_for(library)
        self.base = f"https://{self.host}"
        self.language = language
        self.http = httpx.Client(base_url=self.base, timeout=timeout, transport=transport,
                                 headers={"User-Agent": USER_AGENT}, follow_redirects=True)
        self.site_id: str | None = None
        self.name: str = self.host
        self._credentials: tuple[str, str] | None = None
        self._lock = threading.RLock()

    # --- plumbing ---------------------------------------------------------------

    def bootstrap(self) -> None:
        """Read the site id and library name from the home page (also sets XSRF-TOKEN)."""
        with self._lock:
            if self.site_id:
                return
            r = self.http.get("/", headers={"Accept": "text/html"})
            if r.status_code >= 400:
                raise _error("GET", "/", r)
            if "outdated" in r.url.path:
                raise BorrowBoxError(f"{self.host} rejected our browser as outdated; update USER_AGENT")
            m = re.search(r'"siteId"\s*:\s*"?(\d+)', r.text)
            if not m:
                raise BorrowBoxError(f"{self.host}: no BorrowBox site id on the home page")
            self.site_id = m.group(1)
            t = re.search(r"<title[^>]*>([^<]+)", r.text)
            if t:
                self.name = html.unescape(t.group(1)).split(" - ")[0].strip() or self.host

    def _xsrf(self) -> str:
        for c in self.http.cookies.jar:
            if c.name == "XSRF-TOKEN":
                return c.value or ""
        return ""

    def _headers(self, accept: str = "application/json") -> dict[str, str]:
        return {
            "app-siteId": self.site_id or "",
            "app-language": self.language,
            "app-name": "ppui",
            "Accept": accept,
            "Origin": self.base,
            "Referer": self.base + "/",
            "X-XSRF-TOKEN": self._xsrf(),
        }

    def _request(self, method: str, path: str, *, accept: str = "application/json",
                 relogin: bool = True, **kw: Any) -> httpx.Response:
        self.bootstrap()
        r = self.http.request(method, path, headers=self._headers(accept), **kw)
        if r.status_code in (401, 403) and relogin and self._credentials:
            log.info("%s: session expired, signing in again", self.host)
            self.login(*self._credentials)
            r = self.http.request(method, path, headers=self._headers(accept), **kw)
        if r.status_code >= 400:
            raise _error(method, path, r)
        return r

    def _json(self, method: str, path: str, **kw: Any) -> Any:
        r = self._request(method, path, **kw)
        if not r.content:
            return {}
        try:
            return r.json()
        except ValueError:
            raise BorrowBoxError(f"{method} {path}: expected JSON, got {r.text[:120]!r}", r.status_code)

    # --- public -----------------------------------------------------------------

    def search(self, query: str = "", *, filters: dict[str, list[str]] | None = None,
               offset: int = 0, limit: int = 20, sort: str | None = None,
               available_only: bool = False) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Returns (products, totalCount by format). An empty query browses."""
        self.bootstrap()
        params: dict[str, Any] = {"siteId": self.site_id, "language": self.language,
                                  "offset": offset, "limit": limit}
        if sort:
            params["sortBy"] = sort  # "RELEVANCE" (default) or "MOST_POPULAR"
        if available_only:
            params["availableOnly"] = "true"
        body = {
            "searchOperation": "DISJUNCTION",
            "searchTerm": {f: query for f in SEARCH_FIELDS} if query else {},
            "fuzzy": False,
            "filters": filters or {},
        }
        d = self._json("POST", "/api/v1/search/products", params=params, json=body,
                       timeout=SEARCH_TIMEOUT)
        return d.get("products") or [], d.get("totalCount") or {}

    # --- account ----------------------------------------------------------------

    def login(self, card_number: str, pin: str) -> None:
        self._credentials = (card_number, pin)
        self._request("POST", "/api/v1/auth/login", relogin=False,
                      json={"username": card_number, "password": pin})

    def loans(self) -> list[dict[str, Any]]:
        """Active loans *and* reservations."""
        d = self._json("GET", "/api/v3/loans/buckets", params={"size": LOANS_PAGE})
        if not isinstance(d, dict) or "slots" not in d:
            # Fail loudly: reading a changed answer as "no loans" would lift his loan limit.
            raise BorrowBoxError("GET /api/v3/loans/buckets: no `slots` in the answer")
        return bucket_loans(d)

    def loan_status(self) -> dict[str, dict[str, Any]]:
        """productId -> {active, reserved, inLoanHistory, productOpened}"""
        d = self._json("GET", "/api/v1/loan-status")
        return dict(d.get("loans") or {}) if isinstance(d, dict) else {}

    def checkout(self, product_id: str, loan_type: str = "loan") -> dict[str, Any]:
        d = self._json("POST", "/api/v3/loans",
                       params={"productId": product_id, "loanType": loan_type})
        return d if isinstance(d, dict) else {}

    def return_loan(self, loan_id: str) -> None:
        """Return a loan early, or cancel a reservation."""
        self._request("DELETE", f"/api/v3/loans/{loan_id}")

    def access_info(self, loan_id: str) -> dict[str, Any]:
        """{product, downloadInfo: {acsUrl, unprotectedUrl, ...}} for a loan."""
        # The web app renders this page server-side; its data is in __NEXT_DATA__.
        r = self._request("GET", f"/home/my-loans/access/{loan_id}", accept="text/html")
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', r.text, re.S)
        found = find_dict_with(json.loads(m.group(1)), "downloadInfo") if m else None
        if not found:
            raise BorrowBoxError(f"no download info for loan {loan_id}")
        return found

    def download_acsm(self, loan_id: str) -> bytes:
        info = self.access_info(loan_id)
        url = (info.get("downloadInfo") or {}).get("acsUrl")
        if not url:
            raise BorrowBoxError(f"loan {loan_id} has no Adobe (.acsm) download")
        r = self.http.get(urljoin(self.base + "/", url))
        if r.status_code >= 400:
            raise _error("GET", "acsUrl", r)
        if b"fulfillmentToken" not in r.content[:4096]:
            raise BorrowBoxError(f"loan {loan_id}: download wasn't an .acsm ({r.content[:80]!r})")
        return r.content
