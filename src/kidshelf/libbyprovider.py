"""Libby as a kidshelf provider: LibbyAccounts + Libby behind the Provider interface,
and OverDrive's public search as a catalog source."""

from __future__ import annotations

from typing import Any, Callable

from .accounts import LibbyAccounts, LinkedCard, adobe_format
from .config import Rules
from .libby import Libby, lending_days
from .model import Hold, Library, Loan
from .overdrive import COMICS_SUBJECT, KOREADER_FORMATS, OverDrive, Title

SHELVES: dict[str, dict[str, Any]] = {
    "comics-popular": {"subject": COMICS_SUBJECT, "sort": "mostpopular"},
    "comics-new": {"subject": COMICS_SUBJECT, "sort": "newlyadded"},
    "all-popular": {"sort": "mostpopular"},
}


def _cover(item: dict[str, Any]) -> str | None:
    covers = item.get("covers") or {}
    for key in ("cover300Wide", "cover150Wide", "cover510Wide"):
        if (covers.get(key) or {}).get("href"):
            return covers[key]["href"]
    return None


class LibbyProvider:
    name = "libby"

    def __init__(self, accounts: LibbyAccounts, libby: Libby) -> None:
        self.accounts = accounts
        self.libby = libby

    def owns(self, title_id: str) -> bool:
        return not title_id.startswith("bb-")

    def _loan(self, ln: dict[str, Any], card: LinkedCard | None) -> Loan:
        return Loan(
            card_id=str(ln["cardId"]),
            title_id=str(ln["id"]),
            title=ln.get("title", ""),
            author=ln.get("firstCreatorName", ""),
            cover_url=_cover(ln),
            due=(ln.get("expireDate") or "")[:10],
            card_label=card.config.label if card else f"card {ln['cardId']}",
            readable=adobe_format(ln.get("formats", [])) is not None,
            kid_card=bool(card and card.config.owner == "kid"),
            library=card.library.name if card else "",
            ref=ln,
        )

    def _hold(self, h: dict[str, Any], card: LinkedCard | None) -> Hold:
        return Hold(
            card_id=str(h["cardId"]),
            title_id=str(h["id"]),
            title=h.get("title", ""),
            author=h.get("firstCreatorName", ""),
            cover_url=_cover(h),
            card_label=card.config.label if card else f"card {h['cardId']}",
            position=h.get("holdListPosition"),
            wait_days=h.get("estimatedWaitDays"),
            ready=bool(h.get("isAvailable")),
            kid_card=bool(card and card.config.owner == "kid"),
            library=card.library.name if card else "",
            ref=h,
        )

    def all_loans(self) -> list[Loan]:
        return [self._loan(ln, self.accounts.card_by_id(str(ln.get("cardId"))))
                for ln in self.accounts.sync().get("loans", [])]

    def all_holds(self) -> list[Hold]:
        return [self._hold(h, self.accounts.card_by_id(str(h.get("cardId"))))
                for h in self.accounts.sync().get("holds", [])]

    def find_loan(self, title_id: str) -> Loan | None:
        found = self.accounts.find_loan(title_id)
        return self._loan(found[1], found[0]) if found else None

    def find_hold(self, title_id: str) -> Hold | None:
        found = self.accounts.find_hold(title_id)
        return self._hold(found[1], found[0]) if found else None

    def borrow(self, title_id: str) -> Loan:
        card, _avail = self.accounts.choose_card(title_id, "loan")  # raises NoCardAvailable
        ln = self.libby.borrow(card.card_id, title_id, days=lending_days(card.card))
        return self._loan({"cardId": card.card_id, "id": title_id, **ln}, card)

    def acsm(self, loan: Loan) -> bytes:
        fmt = adobe_format(loan.ref.get("formats", []))
        if not fmt:
            raise ValueError("no Adobe format")
        return self.libby.download_acsm(loan.card_id, loan.title_id, fmt)

    def place_hold(self, title_id: str) -> tuple[Hold, int | None]:
        card, avail = self.accounts.choose_card(title_id, "hold")
        h = self.libby.place_hold(card.card_id, title_id)
        hold = self._hold({"cardId": card.card_id, "id": title_id, **h}, card)
        return hold, avail.get("estimatedWaitDays")

    def return_loan(self, loan: Loan) -> None:
        self.libby.return_loan(loan.card_id, loan.title_id)

    def cancel_hold(self, hold: Hold) -> None:
        self.libby.cancel_hold(hold.card_id, hold.title_id)

    def invalidate(self) -> None:
        self.accounts.invalidate()


class OverDriveSource:
    """Catalog source: OverDrive's public search at every Libby library we have a card for."""

    name = "libby"

    def __init__(self, overdrive: OverDrive, libraries: Callable[[], list[Library]],
                 rules: Rules) -> None:
        self.od = overdrive
        self._libraries = libraries
        self.rules = rules

    def libraries(self) -> list[Library]:
        return self._libraries()

    def search(self, lib: Library, *, query: str = "", shelf: str | None = None,
               page: int = 1, per_page: int = 20) -> tuple[list[Title], int]:
        kwargs: dict[str, Any] = dict(SHELVES[shelf], only_available=True) if shelf else {"query": query}
        titles, data = self.od.search(
            lib.key, maturity=self.rules.maturity, formats=list(KOREADER_FORMATS),
            per_page=per_page, page=page, **kwargs,
        )
        return titles, int(data.get("totalItems") or 0)
