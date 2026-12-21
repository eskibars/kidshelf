"""What the kid can do: borrow (-> .acsm), hold, return, cancel, list.

Rules are enforced here, server-side, across every provider (Libby, BorrowBox),
so nothing on the Kindle can bypass them. Providers only talk to libraries.
"""

from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, timezone
from typing import Any, Protocol

from .config import Rules
from .errors import LibraryError, NoCardAvailable, Refused
from .model import Hold, Loan
from .notify import Notifier

log = logging.getLogger(__name__)

__all__ = ["Hold", "Loan", "Provider", "Shelf", "ShelfError", "safe_filename"]


class ShelfError(Exception):
    """Something to show the kid in plain words."""


class Provider(Protocol):
    """One lending service (Libby, BorrowBox) across all its configured cards.

    A provider with `manual = True` (manual.py) can't borrow by itself: "holds" are
    requests to a grown-up, and loans are .acsm files a grown-up sent.
    """

    name: str

    def owns(self, title_id: str) -> bool: ...
    def all_loans(self) -> list[Loan]: ...  # every loan on every configured card
    def all_holds(self) -> list[Hold]: ...
    def find_loan(self, title_id: str) -> Loan | None: ...
    def find_hold(self, title_id: str) -> Hold | None: ...
    def borrow(self, title_id: str) -> Loan: ...  # raises NoCardAvailable
    def acsm(self, loan: Loan) -> bytes: ...
    def place_hold(self, title_id: str) -> tuple[Hold, int | None]: ...  # (hold, est. wait days)
    def return_loan(self, loan: Loan) -> None: ...  # may raise Refused
    def cancel_hold(self, hold: Hold) -> None: ...
    def invalidate(self) -> None: ...


def safe_filename(text: str) -> str:
    return re.sub(r"[^\w\-. ]+", "", text).strip()[:80] or "book"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Shelf:
    def __init__(self, providers: list[Provider], rules: Rules, notifier: Notifier,
                 state: Any) -> None:
        self.providers = providers
        self.rules = rules
        self.notifier = notifier
        self.state = state
        self._lock = threading.Lock()  # one borrow/hold/return at a time

    def is_manual(self, title_id: str) -> bool:
        try:
            return bool(getattr(self.provider_for(title_id), "manual", False))
        except ShelfError:
            return False

    @property
    def manual(self):  # type: ignore[no-untyped-def]
        """The manual-delivery provider, if any cards use it."""
        return next((p for p in self.providers if getattr(p, "manual", False)), None)

    def provider_for(self, title_id: str) -> Provider:
        for p in self.providers:
            if p.owns(title_id):
                return p
        raise ShelfError("I don't know that book.")

    # --- views ----------------------------------------------------------------

    def _his(self, kind: str, item: Loan | Hold) -> bool:
        """His = kidshelf borrowed/held it, or it's on one of his own cards."""
        return f"{item.card_id}:{item.title_id}" in self.state.tracked(kind) or item.kid_card

    def _gather(self, kind: str) -> list[Any]:
        out = []
        for p in self.providers:
            try:
                items = p.all_loans() if kind == "loans" else p.all_holds()
            except (LibraryError, OSError) as e:  # one service down shouldn't hide the rest
                log.warning("%s %s unavailable: %s", p.name, kind, e)
                continue
            out.extend(i for i in items if self._his(kind, i))
        return out

    def loans(self) -> list[Loan]:
        """His loans: anything kidshelf borrowed, plus everything on kid cards."""
        return sorted(self._gather("loans"), key=lambda x: x.due)

    def known_loans(self) -> list[Loan]:
        """His loans as last seen, without waiting for a slow library.

        Only for labelling search results: every action checks the real loans itself.
        """
        out = []
        for p in self.providers:
            try:
                items = getattr(p, "known_loans", p.all_loans)()
            except (LibraryError, OSError) as e:
                log.warning("%s loans unavailable: %s", p.name, e)
                continue
            out.extend(i for i in items if self._his("loans", i))
        return out

    def holds(self) -> list[Hold]:
        return self._gather("holds")

    def loans_left(self) -> int:
        """Counts every book on his shelf, including ones on kid cards borrowed elsewhere."""
        return max(0, self.rules.max_loans - len(self.loans()))

    def holds_left(self) -> int:
        return max(0, self.rules.max_holds - len(self.holds()))

    # --- actions ----------------------------------------------------------------

    def get_acsm(self, title_id: str) -> tuple[str, bytes]:
        """Borrow if needed, then return (filename, .acsm bytes)."""
        p = self.provider_for(title_id)
        with self._lock:
            loan = p.find_loan(title_id)
            newly_borrowed = False
            if loan:
                if not self._his("loans", loan):
                    raise ShelfError("A grown-up already has this one borrowed.")
            else:
                if getattr(p, "manual", False):
                    if p.find_hold(title_id):
                        raise ShelfError("You've asked a grown-up for this one. "
                                         "It'll show up in My books when they send it.")
                    raise ShelfError(
                        'A grown-up gets this one for you. Tap the book and choose "Ask a grown-up".')
                if self.loans_left() <= 0:
                    raise ShelfError(
                        f"You already have {self.rules.max_loans} books. Return one to borrow another."
                    )
                try:
                    loan = p.borrow(title_id)
                except NoCardAvailable:
                    raise ShelfError("This book isn't available right now. Try the waiting list.")
                except Refused as e:
                    raise ShelfError(str(e))
                self.state.record("loans", loan.card_id, title_id,
                                  {"title": loan.title, "card": loan.card_label, "at": _now()})
                p.invalidate()
                newly_borrowed = True

            if not loan.readable:
                raise ShelfError("This book can't be read on your Kindle.")
            try:
                acsm = p.acsm(loan)
            except Refused as e:
                raise ShelfError(str(e))
            except LibraryError as e:
                log.error("fulfil failed for %s on %s: %s", title_id, loan.card_label, e)
                raise ShelfError("The library didn't send the book. Try again in a minute.")

        if newly_borrowed:
            self.notifier.send(
                f"Borrowed: {loan.title}",
                f"On {loan.card_label} ({loan.library}). "
                f"{self.loans_left()} of {self.rules.max_loans} loans left.",
            )
        return f"{safe_filename(loan.title)}.acsm", acsm

    def place_hold(self, title_id: str) -> str:
        p = self.provider_for(title_id)
        with self._lock:
            if p.find_hold(title_id):
                return "You're already on the waiting list for this one."
            if p.find_loan(title_id):
                return "You already have this book!"
            if self.holds_left() <= 0:
                raise ShelfError(f"You're already waiting for {self.rules.max_holds} books.")
            try:
                hold, wait = p.place_hold(title_id)
            except NoCardAvailable:
                raise ShelfError("Can't join the waiting list for this one.")
            except Refused as e:
                raise ShelfError(str(e))
            self.state.record("holds", hold.card_id, title_id,
                              {"title": hold.title, "card": hold.card_label, "at": _now()})
            p.invalidate()
        if hasattr(p, "hold_message"):  # manual: the grown-up already got the request
            return p.hold_message(hold, wait)  # type: ignore[attr-defined]
        self.notifier.send(f"Hold: {hold.title}",
                           f"On {hold.card_label}. Estimated wait {wait} days.")
        return f"You're on the waiting list for {hold.title}." + (
            f" It should be ready in about {wait} days." if wait else ""
        )

    def return_loan(self, card_id: str, title_id: str) -> str:
        p = self.provider_for(title_id)
        with self._lock:
            loan = p.find_loan(title_id)
            if not loan or loan.card_id != card_id or not self._his("loans", loan):
                raise ShelfError("That book isn't on your shelf.")
            try:
                p.return_loan(loan)
            except Refused as e:
                raise ShelfError(str(e))
            self.state.forget("loans", card_id, title_id)
            p.invalidate()
        if not getattr(p, "manual", False):  # manual already asked a grown-up to return it
            self.notifier.send(f"Returned: {loan.title}", f"From {loan.card_label}.")
        return f"{loan.title} is returned."

    def cancel_hold(self, card_id: str, title_id: str) -> str:
        p = self.provider_for(title_id)
        with self._lock:
            hold = p.find_hold(title_id)
            if not hold or hold.card_id != card_id or not self._his("holds", hold):
                raise ShelfError("You're not waiting for that book.")
            try:
                p.cancel_hold(hold)
            except Refused as e:
                raise ShelfError(str(e))
            self.state.forget("holds", card_id, title_id)
            p.invalidate()
        return f"You've left the waiting list for {hold.title}."
