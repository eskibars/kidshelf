"""In-memory stand-ins for Libby and OverDrive, so tests never touch real accounts."""

from __future__ import annotations

from typing import Any

from kidshelf.overdrive import Title

LIBS = {
    "uslibrary": {"preferredKey": "uslibrary", "websiteId": 877, "name": "USLib"},
    "northsidelib": {"preferredKey": "northsidelib", "websiteId": 320616, "name": "Northside Libraries"},
    "eastsidelibrary": {"preferredKey": "eastsidelibrary", "websiteId": 100203, "name": "Eastside Libraries"},
}


def card(card_id: str, website_id: int, loans: int = 0, loan_limit: int = 10,
         holds: int = 0, hold_limit: int = 10, name: str = "") -> dict[str, Any]:
    return {
        "cardId": card_id,
        "cardName": name or card_id,
        "library": {"websiteId": website_id},
        "limits": {"loan": loan_limit, "hold": hold_limit},
        "counts": {"loan": loans, "hold": holds},
        "lendingPeriods": {"book": {"preference": [14, "days"]}},
    }


def title(tid: str, name: str = "", available: bool = True, wait: int | None = None,
          formats: tuple[str, ...] = ("ebook-epub-adobe",), maturity: str = "juvenile") -> Title:
    return Title.from_api({
        "id": tid,
        "title": name or f"Book {tid}",
        "firstCreatorName": "Author",
        "formats": [{"id": f} for f in formats],
        "isAvailable": available,
        "availableCopies": 1 if available else 0,
        "ownedCopies": 1,
        "estimatedWaitDays": wait,
        "ratings": {"maturityLevel": {"id": maturity}},
        "subjects": [],
    })


class FakeLibby:
    def __init__(self) -> None:
        self.cards: list[dict[str, Any]] = []
        self.loans: list[dict[str, Any]] = []
        self.holds: list[dict[str, Any]] = []
        self.calls: list[tuple[Any, ...]] = []
        # card_number -> card dict to add when linked
        self.linkable: dict[str, dict[str, Any]] = {}
        self.forms: dict[int, list[str]] = {}

    def sync(self) -> dict[str, Any]:
        return {"cards": list(self.cards), "loans": list(self.loans), "holds": list(self.holds)}

    def auth_forms(self, website_id: int) -> dict[str, Any]:
        return {"forms": [{"type": "Local", "ilsName": n} for n in self.forms.get(int(website_id), ["default"])]}

    def link_card(self, website_id: int, ils: str, username: str, password: str | None) -> dict[str, Any]:
        self.calls.append(("link", website_id, ils, username))
        c = self.linkable[username]
        if c not in self.cards:
            self.cards.append(c)
        return {}

    def borrow(self, card_id: str, title_id: str, days: int = 14) -> dict[str, Any]:
        self.calls.append(("borrow", card_id, title_id, days))
        loan = {"id": title_id, "cardId": card_id, "title": f"Book {title_id}",
                "formats": [{"id": "ebook-epub-adobe"}], "expireDate": "2026-12-20T00:00:00Z"}
        self.loans.append(loan)
        return loan

    def download_acsm(self, card_id: str, title_id: str, format_id: str) -> bytes:
        self.calls.append(("acsm", card_id, title_id, format_id))
        return b"<fulfillmentToken/>"

    def return_loan(self, card_id: str, title_id: str) -> None:
        self.calls.append(("return", card_id, title_id))
        self.loans = [ln for ln in self.loans if not (ln["cardId"] == card_id and ln["id"] == title_id)]

    def place_hold(self, card_id: str, title_id: str) -> dict[str, Any]:
        self.calls.append(("hold", card_id, title_id))
        h = {"id": title_id, "cardId": card_id, "title": f"Book {title_id}", "holdListPosition": 3}
        self.holds.append(h)
        return h

    def cancel_hold(self, card_id: str, title_id: str) -> None:
        self.calls.append(("cancel", card_id, title_id))
        self.holds = [h for h in self.holds if not (h["cardId"] == card_id and h["id"] == title_id)]


class FakeOverDrive:
    def __init__(self) -> None:
        # (library_key, title_id) -> availability dict
        self.avail: dict[tuple[str, str], dict[str, Any]] = {}
        # library_key -> list of Titles returned by search
        self.results: dict[str, list[Title]] = {}
        self.search_calls: list[tuple[str, dict[str, Any]]] = []

    def library(self, key: str) -> dict[str, Any]:
        return LIBS[key]

    def availability(self, key: str, title_id: str) -> dict[str, Any] | None:
        return self.avail.get((key, title_id))

    def set_avail(self, key: str, title_id: str, available: bool, wait: int | None = None) -> None:
        self.avail[(key, title_id)] = {"isOwned": True, "isAvailable": available,
                                       "isHoldable": True, "estimatedWaitDays": wait}

    def media(self, key: str, title_id: str) -> Title | None:
        if (key, title_id) not in self.avail:
            return None
        return title(title_id, f"Book {title_id}")

    def search(self, key: str, query: str = "", **kw: Any):  # type: ignore[no-untyped-def]
        self.search_calls.append((key, {"query": query, **kw}))
        titles = self.results.get(key, [])
        return titles, {"totalItems": len(titles)}


# --- BorrowBox -----------------------------------------------------------------

def bb_product(pid: str, name: str = "", available: bool = True, age: str = "children",
               protection: str = "encryptedAcs", next_ms: int | None = None) -> dict[str, Any]:
    avail: dict[str, Any] = {"status": "AVAILABLE" if available else "ON_LOAN"}
    if next_ms:
        avail["nextAvailableDate"] = next_ms
    return {"productId": pid, "title": name or f"BB {pid}", "authors": [{"name": "BB Author"}],
            "ageCategory": age, "downloadProtection": protection, "format": "ePub",
            "formatSpecifics": {"loanFormat": "eBooks"}, "availability": avail,
            "coverUrl": f"https://covers.example/{pid}"}


class FakeBorrowBoxWorld:
    """Every BorrowBox site and account the tests know about."""

    def __init__(self) -> None:
        self.products: dict[str, dict[str, dict[str, Any]]] = {}  # library -> pid -> product
        self.accounts: dict[str, dict[str, Any]] = {}  # card number -> {"pin", "loans"}
        self.refuse: dict[tuple[str, str, str], str] = {}  # (card, pid, loanType) -> errorKey
        self.return_error: dict[str, str] = {}  # loan id -> errorKey
        self.calls: list[tuple[Any, ...]] = []
        self.next_id = 100

    def add_account(self, card_number: str, pin: str = "1") -> None:
        self.accounts[card_number] = {"pin": pin, "loans": []}

    def stock(self, library: str, *products: dict[str, Any]) -> None:
        for p in products:
            self.products.setdefault(library, {})[p["productId"]] = p

    def factory(self, library: str) -> "FakeBorrowBox":
        return FakeBorrowBox(self, library)


class FakeBorrowBox:
    def __init__(self, world: FakeBorrowBoxWorld, library: str) -> None:
        self.world = world
        self.library = library
        self.site_id = str(1000 + len(library))
        self.name = f"{library.title()} Libraries"
        self.user: str | None = None

    def _err(self, key: str, status: int = 400):  # type: ignore[no-untyped-def]
        from kidshelf.borrowbox import BorrowBoxError
        return BorrowBoxError(f"refused: {key}", status, {"errorKeys": [key]})

    def bootstrap(self) -> None:
        pass

    def search(self, query: str = "", *, filters=None, offset=0, limit=20, sort=None,  # type: ignore[no-untyped-def]
               available_only=False):
        self.world.calls.append(("search", self.library, query, filters, sort, available_only))
        products = list(self.world.products.get(self.library, {}).values())
        return products, {"eBooks": len(products)}

    def login(self, card_number: str, pin: str) -> None:
        self.world.calls.append(("login", self.library, card_number))
        acct = self.world.accounts.get(card_number)
        if not acct or acct["pin"] != pin:
            raise self._err("err.auth.invalidCredentials", 401)
        self.user = card_number

    def loans(self) -> list[dict[str, Any]]:
        return [dict(ln) for ln in self.world.accounts[self.user]["loans"]]  # type: ignore[index]

    def loan_status(self) -> dict[str, dict[str, Any]]:
        return {}

    def checkout(self, product_id: str, loan_type: str = "loan") -> dict[str, Any]:
        self.world.calls.append(("checkout", self.library, self.user, product_id, loan_type))
        key = self.world.refuse.get((self.user or "", product_id, loan_type))
        if key:
            raise self._err(key)
        product = self.world.products.get(self.library, {}).get(product_id)
        if not product:
            raise self._err("err.product.notFound", 404)
        self.world.next_id += 1
        loan = {"id": str(self.world.next_id), "loanType": "LOAN" if loan_type == "loan" else "RESERVE",
                "endDate": 4102444800000, "product": product}  # 2100: never overdue in tests
        self.world.accounts[self.user]["loans"].append(loan)  # type: ignore[index]
        return loan

    def return_loan(self, loan_id: str) -> None:
        self.world.calls.append(("return", self.library, self.user, loan_id))
        key = self.world.return_error.get(loan_id)
        if key:
            raise self._err(key)
        acct = self.world.accounts[self.user]  # type: ignore[index]
        acct["loans"] = [ln for ln in acct["loans"] if ln["id"] != loan_id]

    def download_acsm(self, loan_id: str) -> bytes:
        self.world.calls.append(("acsm", self.library, self.user, loan_id))
        return b"<fulfillmentToken>bb</fulfillmentToken>"
