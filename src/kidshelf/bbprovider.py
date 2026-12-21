"""BorrowBox as a kidshelf provider (cards, loans, reservations) and catalog source.

Every [[borrowbox.cards]] entry signs in with its own card number + PIN (BorrowBox
has no pairing). Card choice mirrors Libby: kid cards first, then priority. Only
libraries the catalog just saw the book available at are tried; each card is
tried in turn, since a refusal at one (no credits left, already borrowed)
doesn't apply to the others.

Ids: title ids are "bb-<productId>" and card ids "bb-<label slug>", so they
never collide with Libby's in URLs or in the state file.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any, Callable

import httpx

from .borrowbox import (
    AGE_CATEGORY, COMICS_GENRE, ERR_AGE, ERR_ALREADY_ON_LOAN, ERR_ALREADY_ON_RESERVE,
    ERR_ALREADY_RETURNED, ERR_NO_CREDITS, ERR_ONLY_FOR_LOAN, ERR_RETURN_ADE, ERR_RETURN_LIMITS,
    BorrowBox, BorrowBoxError, days_until, first_author, iso_date, koreader_formats,
    product_to_title,
)
from .config import CardConfig, Config, Rules
from .errors import LibraryError, NoCardAvailable, Refused
from .model import Hold, Library, Loan
from .overdrive import Title

log = logging.getLogger(__name__)

SYNC_TTL = 30.0
SIGN_IN_AGAIN = 600.0  # seconds between fresh sign-ins for a card that keeps failing oddly
SEEN_MAX = 2000  # titles whose per-library availability we remember from searches

Factory = Callable[[str], BorrowBox]


def card_id_for(card: CardConfig) -> str:
    return "bb-" + (re.sub(r"[^a-z0-9]+", "-", card.label.lower()).strip("-") or "card")


def title_id_for(product_id: str) -> str:
    return f"bb-{product_id}"


def product_id_of(title_id: str) -> str:
    return title_id[3:] if title_id.startswith("bb-") else title_id


def _is_bb_key(key: str) -> bool:
    return key.startswith("bb-")


class BorrowBoxSource:
    """Catalog source: public search at every BorrowBox library we have a card for."""

    name = "borrowbox"

    def __init__(self, config: Config, rules: Rules, factory: Factory = BorrowBox) -> None:
        self.rules = rules
        self.sites: dict[str, BorrowBox] = {}
        for c in config.cards_for("borrowbox"):
            if c.library not in self.sites:
                self.sites[c.library] = factory(c.library)
        self._seen: OrderedDict[str, dict[str, tuple[bool, int | None]]] = OrderedDict()
        self._lock = threading.Lock()

    def libraries(self) -> list[Library]:
        def one(item: tuple[str, BorrowBox]) -> Library | None:
            key, bb = item
            try:
                bb.bootstrap()
            except (LibraryError, httpx.HTTPError) as e:
                log.warning("BorrowBox %s unreachable: %s", key, e)
                return None
            return Library(key, int(bb.site_id or 0), bb.name, provider="borrowbox")

        if not self.sites:
            return []
        with ThreadPoolExecutor(max_workers=min(8, len(self.sites))) as pool:
            return [lib for lib in pool.map(one, self.sites.items()) if lib]

    def library_name(self, key: str) -> str:
        bb = self.sites.get(key)
        return bb.name if bb and bb.site_id else key

    def filters(self, shelf: str | None = None) -> dict[str, list[str]]:
        f = {"ageCategory": sorted({AGE_CATEGORY[m] for m in self.rules.maturity}),
             "loanFormat": ["eBooks"]}
        if shelf in ("comics-popular", "comics-new"):
            f["genre"] = [COMICS_GENRE]
        if shelf == "comics-new":
            f["newlyAdded"] = ["[-6M,0]"]  # added in the last 6 months
        return f

    def search(self, lib: Library, *, query: str = "", shelf: str | None = None,
               page: int = 1, per_page: int = 20) -> tuple[list[Title], int]:
        products, totals = self.sites[lib.key].search(
            "" if shelf else query,
            filters=self.filters(shelf),
            offset=(page - 1) * per_page,
            limit=per_page,
            sort="MOST_POPULAR" if shelf else None,
            available_only=bool(shelf),
        )
        titles = [product_to_title(p) for p in products if p.get("productId")]
        self._remember(lib.key, titles)
        return titles, int(totals.get("eBooks") or 0)

    def _remember(self, library: str, titles: list[Title]) -> None:
        with self._lock:
            for t in titles:
                self._seen.setdefault(t.id, {})[library] = (t.available, t.wait_days)
                self._seen.move_to_end(t.id)
            while len(self._seen) > SEEN_MAX:
                self._seen.popitem(last=False)

    def where(self, title_id: str) -> dict[str, tuple[bool, int | None]]:
        """library key -> (available, wait days), from recent searches."""
        with self._lock:
            return dict(self._seen.get(title_id, {}))


def classify(raw: dict[str, Any], status: dict[str, dict[str, Any]] | None) -> str | None:
    """"loan" or "reserve" for an entry of BorrowBox.loans(); None if it can't tell
    without /api/v1/loan-status."""
    for key in ("loanType", "type", "kind", "state", "status", "loanStatus"):
        v = raw.get(key)
        if isinstance(v, str):
            low = v.lower()
            if "reserv" in low or "hold" in low:
                return "reserve"
            if low in ("loan", "active", "on_loan", "onloan", "borrowed", "current"):
                return "loan"
    for key in ("reserved", "isReserve", "isReserved"):
        if isinstance(raw.get(key), bool):
            return "reserve" if raw[key] else "loan"
    if status is not None:
        pid = str((raw.get("product") or {}).get("productId") or raw.get("productId") or "")
        st = status.get(pid) or {}
        return "reserve" if st.get("reserved") and not st.get("active") else "loan"
    return None


class BorrowBoxCards:
    name = "borrowbox"

    def __init__(self, config: Config, state: Any, source: BorrowBoxSource | None = None,
                 factory: Factory = BorrowBox) -> None:
        self.cards = config.cards_for("borrowbox")
        self.by_id: dict[str, CardConfig] = {card_id_for(c): c for c in self.cards}
        self.state = state
        self.source = source
        self.factory = factory
        self.errors: dict[str, str] = {}  # card id -> last sign-in/sync error
        self._sessions: dict[str, BorrowBox] = {}
        self._dropped_at: dict[str, float] = {}  # when an odd failure last dropped a session
        self._session_locks = {cid: threading.Lock() for cid in self.by_id}
        self._sync: dict[str, list[tuple[str, dict[str, Any]]]] | None = None
        self._sync_at = 0.0
        self._known: dict[str, list[tuple[str, dict[str, Any]]]] = {}  # last answer per card
        self._lock = threading.RLock()  # one sync at a time
        self._refreshing = threading.Lock()  # held while a background sync runs

    def owns(self, title_id: str) -> bool:
        return title_id.startswith("bb-")

    # --- sessions and sync ------------------------------------------------------

    def session(self, card_id: str) -> BorrowBox:
        with self._session_locks[card_id]:
            s = self._sessions.get(card_id)
            if s is None:
                cfg = self.by_id[card_id]
                s = self.factory(cfg.library)
                s.login(cfg.card_number or "", cfg.pin or "")
                self._sessions[card_id] = s
            return s

    def sync(self, force: bool = False) -> dict[str, list[tuple[str, dict[str, Any]]]]:
        """card id -> [(kind, raw loan)], all cards at once. A card that doesn't answer
        keeps its last known loans, so a blip can't hide his books or lift his limit."""
        with self._lock:
            if not force and self._fresh():
                return self._sync  # type: ignore[return-value]
            out: dict[str, list[tuple[str, dict[str, Any]]]] = {}
            errors: dict[str, str] = {}

            def one(cid: str) -> None:
                try:
                    out[cid] = self._fetch(cid)
                except (LibraryError, httpx.HTTPError) as e:
                    errors[cid] = str(e)
                    log.warning("BorrowBox %s: %s", self.by_id[cid].label, e)
                    self._maybe_drop_session(cid, e)

            if self.by_id:
                with ThreadPoolExecutor(max_workers=min(8, len(self.by_id))) as pool:
                    list(pool.map(one, self.by_id))
            self._reconcile(out)
            self._known = {**self._known, **out}
            self._sync, self._sync_at, self.errors = self._known, time.monotonic(), errors
            return self._sync

    def _maybe_drop_session(self, cid: str, e: Exception) -> None:
        """Sign in afresh next time if the session might be the problem.

        An expired session needn't answer 401/403 (it could be a login page, say), so other
        errors count too, but only now and then: signing in for every one makes pages slow.
        Outages (5xx, no connection) say nothing about the session.
        """
        if not isinstance(e, LibraryError) or (e.status or 0) >= 500:
            return
        now = time.monotonic()
        if e.status not in (401, 403):
            if now - self._dropped_at.get(cid, -SIGN_IN_AGAIN) < SIGN_IN_AGAIN:
                return
            self._dropped_at[cid] = now
        self._sessions.pop(cid, None)

    def _fresh(self) -> bool:
        return self._sync is not None and time.monotonic() - self._sync_at < SYNC_TTL

    def _fetch(self, cid: str) -> list[tuple[str, dict[str, Any]]]:
        s = self.session(cid)
        raws = s.loans()
        kinds = [classify(r, None) for r in raws]
        if None in kinds:
            status = s.loan_status()
            kinds = [classify(r, status) for r in raws]
        return [(k or "loan", r) for k, r in zip(kinds, raws)]

    def refresh_soon(self) -> None:
        """Start a sync in the background if the last one is old. Never waits."""
        if self._fresh() or not self._refreshing.acquire(blocking=False):
            return

        def run() -> None:
            try:
                self.sync()
            except Exception:
                log.exception("BorrowBox background sync failed")
            finally:
                self._refreshing.release()

        threading.Thread(target=run, name="borrowbox-sync", daemon=True).start()

    def invalidate(self) -> None:
        with self._lock:
            self._sync = None

    def _reconcile(self, sync: dict[str, list[tuple[str, dict[str, Any]]]]) -> None:
        """Keep the state file's "his loans/holds" in step, for the cards that answered."""
        loan_keys, hold_keys = set(), set()
        for cid, items in sync.items():
            for kind, raw in items:
                pid = self._pid(raw)
                (hold_keys if kind == "reserve" else loan_keys).add(f"{cid}:{title_id_for(pid)}")
        for key in list(self.state.tracked("holds")):
            if key in loan_keys:  # a reservation was auto-borrowed when his turn came
                self.state.move_hold_to_loan(key)

        def answered(key: str) -> bool:
            return _is_bb_key(key) and key.split(":", 1)[0] in sync

        self.state.prune("loans", loan_keys, owns=answered)
        self.state.prune("holds", hold_keys, owns=answered)

    # --- shaping ----------------------------------------------------------------

    @staticmethod
    def _pid(raw: dict[str, Any]) -> str:
        return str((raw.get("product") or {}).get("productId") or raw.get("productId") or "")

    def library_name(self, cfg: CardConfig) -> str:
        """The library's own name, from whichever client has read its home page."""
        if self.source and self.source.library_name(cfg.library) != cfg.library:
            return self.source.library_name(cfg.library)
        s = self._sessions.get(card_id_for(cfg))
        return s.name if s and s.site_id else cfg.library

    def _loan(self, cid: str, raw: dict[str, Any]) -> Loan:
        cfg = self.by_id[cid]
        product = raw.get("product") or {}
        readable = bool(koreader_formats(product)) if "downloadProtection" in product else True
        return Loan(
            card_id=cid,
            title_id=title_id_for(self._pid(raw)),
            title=product.get("title") or raw.get("title") or "",
            author=first_author(product),
            cover_url=product.get("coverUrl"),
            due=iso_date(raw.get("endDate")),
            card_label=cfg.label,
            readable=readable,
            kid_card=cfg.owner == "kid",
            library=self.library_name(cfg),
            ref=str(raw.get("id") or raw.get("loanId") or ""),
        )

    def _hold(self, cid: str, raw: dict[str, Any]) -> Hold:
        cfg = self.by_id[cid]
        product = raw.get("product") or {}
        avail = raw.get("availability") or product.get("availability") or {}
        position = raw.get("queuePosition") or raw.get("position") or raw.get("reservePosition")
        return Hold(
            card_id=cid,
            title_id=title_id_for(self._pid(raw)),
            title=product.get("title") or raw.get("title") or "",
            author=first_author(product),
            cover_url=product.get("coverUrl"),
            card_label=cfg.label,
            position=position if isinstance(position, int) else None,
            wait_days=days_until(avail.get("nextAvailableDate")),
            ready=False,  # BorrowBox borrows a reservation by itself when it's his turn
            kid_card=cfg.owner == "kid",
            library=self.library_name(cfg),
            ref=str(raw.get("id") or raw.get("loanId") or ""),
        )

    # --- Provider interface -----------------------------------------------------

    def all_loans(self) -> list[Loan]:
        return [self._loan(cid, raw) for cid, items in self.sync().items()
                for kind, raw in items if kind == "loan"]

    def known_loans(self) -> list[Loan]:
        """Loans as of the last sync, without waiting for BorrowBox. That can be days ago,
        so books past their due date are left out: BorrowBox takes those back by itself."""
        self.refresh_soon()
        today = date.today().isoformat()
        loans = [self._loan(cid, raw) for cid, items in self._known.items()
                 for kind, raw in items if kind == "loan"]
        return [ln for ln in loans if not ln.due or ln.due >= today]

    def all_holds(self) -> list[Hold]:
        return [self._hold(cid, raw) for cid, items in self.sync().items()
                for kind, raw in items if kind == "reserve"]

    def find_loan(self, title_id: str) -> Loan | None:
        return next((ln for ln in self.all_loans() if ln.title_id == title_id), None)

    def find_hold(self, title_id: str) -> Hold | None:
        return next((h for h in self.all_holds() if h.title_id == title_id), None)

    def _candidates(self, title_id: str, *, available: bool) -> list[CardConfig]:
        """Cards to try, best first, using what the last search saw at each library."""
        where = self.source.where(title_id) if self.source else {}
        if not where:
            return list(self.cards)
        unknown = [c for c in self.cards if c.library not in where]
        if available:
            return [c for c in self.cards if where.get(c.library, (False, None))[0]] + unknown
        known = [c for c in self.cards if c.library in where and not where[c.library][0]]
        known.sort(key=lambda c: (where[c.library][1] or 9999, c.sort_key))
        return known + unknown

    def _checkout(self, cfg: CardConfig, title_id: str, loan_type: str) -> dict[str, Any] | None:
        """Borrow or reserve on one card. None if the card can't be signed in.

        Raises BorrowBoxError only when it's certain nothing was borrowed, so the caller can
        safely try the next card. BorrowBox explains its refusals with errorKeys. After any
        other failure (a timeout, a gateway error, an answer we can't read) it may have
        worked anyway, so look at the card before giving up on it.
        """
        cid = card_id_for(cfg)
        try:
            session = self.session(cid)
        except (LibraryError, httpx.HTTPError) as e:
            log.warning("BorrowBox %s: couldn't sign in: %s", cfg.label, e)
            return None
        try:
            return session.checkout(product_id_of(title_id), loan_type)
        except (BorrowBoxError, httpx.HTTPError) as e:
            if isinstance(e, BorrowBoxError) and e.keys:
                raise
            log.warning("BorrowBox %s: unclear answer for %s, checking the card: %s",
                        cfg.label, title_id, e)
            items = self.sync(force=True).get(cid, [])
            if any(kind == loan_type and title_id_for(self._pid(raw)) == title_id
                   for kind, raw in items):
                return {}
            if cid in self.errors:
                raise Refused("The library didn't answer properly, so the book might be borrowed "
                              "already. Ask a grown-up to check.")
            raise e if isinstance(e, BorrowBoxError) else BorrowBoxError(str(e))

    def borrow(self, title_id: str) -> Loan:
        pid = product_id_of(title_id)
        refusals: set[str] = set()
        for cfg in self._candidates(title_id, available=True):
            cid = card_id_for(cfg)
            try:
                raw = self._checkout(cfg, title_id, "loan")
            except BorrowBoxError as e:
                if ERR_ALREADY_ON_LOAN in e.keys:
                    self.invalidate()
                    found = self.find_loan(title_id)
                    if found:
                        return found
                log.info("BorrowBox %s wouldn't lend %s: %s", cfg.label, pid, e)
                refusals.update(e.keys)
                continue
            if raw is None:
                continue
            log.info("BorrowBox: borrowed %s on %s", pid, cfg.label)
            self.invalidate()
            found = next((ln for ln in self.all_loans()
                          if ln.title_id == title_id and ln.card_id == cid), None)
            if found:
                return found
            return self._loan(cid, {"product": {"productId": pid}, **raw})
        if ERR_AGE in refusals:
            raise Refused("The library says this book is for older readers.")
        if ERR_NO_CREDITS in refusals:
            raise Refused("The library won't lend any more books right now. Try again next month.")
        raise NoCardAvailable(title_id)

    def acsm(self, loan: Loan) -> bytes:
        if not loan.ref:
            raise BorrowBoxError(f"no loan id for {loan.title_id}")
        return self.session(loan.card_id).download_acsm(loan.ref)

    def place_hold(self, title_id: str) -> tuple[Hold, int | None]:
        pid = product_id_of(title_id)
        where = self.source.where(title_id) if self.source else {}
        for cfg in self._candidates(title_id, available=False):
            cid = card_id_for(cfg)
            try:
                raw = self._checkout(cfg, title_id, "reserve")
            except BorrowBoxError as e:
                if ERR_ONLY_FOR_LOAN in e.keys:
                    raise Refused("Good news: this book is ready to borrow now! Go back and tap Borrow.")
                if ERR_ALREADY_ON_RESERVE in e.keys:
                    self.invalidate()
                    found = self.find_hold(title_id)
                    if found:
                        return found, found.wait_days
                log.info("BorrowBox %s wouldn't reserve %s: %s", cfg.label, pid, e)
                continue
            if raw is None:
                continue
            self.invalidate()
            wait = where.get(cfg.library, (False, None))[1]
            found = next((h for h in self.all_holds()
                          if h.title_id == title_id and h.card_id == cid), None)
            hold = found or self._hold(cid, {"product": {"productId": pid}})
            return hold, wait if wait is not None else hold.wait_days
        raise NoCardAvailable(title_id)

    def return_loan(self, loan: Loan) -> None:
        try:
            self.session(loan.card_id).return_loan(loan.ref)
        except BorrowBoxError as e:
            if ERR_ALREADY_RETURNED in e.keys:
                return
            if ERR_RETURN_ADE in e.keys:
                raise Refused(f"The library won't take {loan.title} back early. "
                              f"It goes back by itself on {loan.due}.")
            if any(k in e.keys for k in ERR_RETURN_LIMITS):
                raise Refused("The library says you've returned lots of books early lately. "
                              "Try again in a few days.")
            raise

    def cancel_hold(self, hold: Hold) -> None:
        try:
            self.session(hold.card_id).return_loan(hold.ref)  # same call cancels a reservation
        except BorrowBoxError as e:
            if ERR_ALREADY_RETURNED not in e.keys:
                raise
