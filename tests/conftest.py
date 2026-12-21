from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from fakes import LIBS, FakeBorrowBoxWorld, FakeLibby, FakeOverDrive, card  # noqa: E402

from kidshelf.bbprovider import BorrowBoxCards, BorrowBoxSource  # noqa: E402

from kidshelf.accounts import LibbyAccounts  # noqa: E402
from kidshelf.catalog import Catalog  # noqa: E402
from kidshelf.config import parse  # noqa: E402
from kidshelf.libbyprovider import LibbyProvider, OverDriveSource  # noqa: E402
from kidshelf.notify import Notifier  # noqa: E402
from kidshelf.service import Shelf  # noqa: E402
from kidshelf.state import State  # noqa: E402

CONFIG = {
    "rules": {"maturity": ["juvenile"], "max_loans": 3, "max_holds": 2},
    "libby": {
        "cards": [
            {"label": "Kid - Northside", "library": "northsidelib", "card_number": "K1", "pin": "1", "owner": "kid", "mode": "auto"},
            {"label": "P1 - USLib", "library": "uslibrary", "card_number": "M1", "pin": "1", "ils": "uslibrary", "mode": "auto"},
            {"label": "P2 - USLib", "library": "uslibrary", "card_number": "M2", "pin": "1", "ils": "uslibrary",
             "priority": 20, "mode": "auto"},
            {"label": "P1 - Eastside", "library": "eastsidelibrary", "card_number": "B1", "pin": "1", "mode": "auto"},
        ]
    },
}


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.config = parse(CONFIG)
        self.state = State(tmp_path / "state.json")
        self.libby = FakeLibby()
        self.od = FakeOverDrive()
        self.cards = {
            "K1": card("c-kid", LIBS["northsidelib"]["websiteId"]),
            "M1": card("c-m1", LIBS["uslibrary"]["websiteId"]),
            "M2": card("c-m2", LIBS["uslibrary"]["websiteId"]),
            "B1": card("c-b1", LIBS["eastsidelibrary"]["websiteId"]),
        }
        self.libby.linkable = dict(self.cards)
        self.libby.forms = {877: ["alpinecounty", "uslibrary"]}
        self.accounts = LibbyAccounts(self.config, self.libby, self.od, self.state)  # type: ignore[arg-type]
        self.catalog = Catalog([OverDriveSource(self.od, self.accounts.libraries, self.config.rules)],  # type: ignore[arg-type]
                               self.config.rules)
        self.provider = LibbyProvider(self.accounts, self.libby)  # type: ignore[arg-type]
        self.shelf = Shelf([self.provider], self.config.rules, Notifier(None), self.state)

    def link(self) -> None:
        results = self.accounts.link_all()
        assert all(r.status == "linked" for r in results), results


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


@pytest.fixture
def linked(world: World) -> World:
    world.link()
    return world


BB_CARDS = [
    {"label": "Kid - Northside BB", "library": "northside", "card_number": "K9", "pin": "1", "owner": "kid"},
    {"label": "P1 - Westside", "library": "westside", "card_number": "W1", "pin": "1"},
    {"label": "P1 - Eastside BB", "library": "eastside", "card_number": "B9", "pin": "1", "priority": 20},
]


class BBWorld:
    """BorrowBox cards (optionally alongside the Libby ones) behind one Shelf."""

    def __init__(self, tmp_path: Path, with_libby: bool = False) -> None:
        raw = {"rules": CONFIG["rules"], "borrowbox": {"cards": BB_CARDS}}
        if with_libby:
            raw["libby"] = CONFIG["libby"]
        self.config = parse(raw)
        self.state = State(tmp_path / "state.json")
        self.bb = FakeBorrowBoxWorld()
        for n in ("K9", "W1", "B9"):
            self.bb.add_account(n)
        self.source = BorrowBoxSource(self.config, self.config.rules, factory=self.bb.factory)
        self.cards = BorrowBoxCards(self.config, self.state, self.source, factory=self.bb.factory)
        sources: list = [self.source]
        providers: list = [self.cards]
        if with_libby:
            self.libby = FakeLibby()
            self.od = FakeOverDrive()
            self.libby.linkable = {"K1": card("c-kid", LIBS["northsidelib"]["websiteId"]),
                                   "M1": card("c-m1", LIBS["uslibrary"]["websiteId"]),
                                   "M2": card("c-m2", LIBS["uslibrary"]["websiteId"]),
                                   "B1": card("c-b1", LIBS["eastsidelibrary"]["websiteId"])}
            self.libby.forms = {877: ["uslibrary"]}
            self.accounts = LibbyAccounts(self.config, self.libby, self.od, self.state)  # type: ignore[arg-type]
            self.accounts.link_all()
            sources.insert(0, OverDriveSource(self.od, self.accounts.libraries, self.config.rules))  # type: ignore[arg-type]
            providers.insert(0, LibbyProvider(self.accounts, self.libby))  # type: ignore[arg-type]
        self.catalog = Catalog(sources, self.config.rules)
        self.shelf = Shelf(providers, self.config.rules, Notifier(None), self.state)

    def seen(self, library: str, *products) -> None:  # type: ignore[no-untyped-def]
        """Stock a library and let the catalog see it, as a search would."""
        self.bb.stock(library, *products)
        self._searches = getattr(self, "_searches", 0) + 1
        self.catalog.search(f"anything {self._searches}")  # a repeated search is answered from memory


@pytest.fixture
def bbworld(tmp_path: Path) -> BBWorld:
    return BBWorld(tmp_path)


@pytest.fixture
def mixed(tmp_path: Path) -> BBWorld:
    return BBWorld(tmp_path, with_libby=True)
