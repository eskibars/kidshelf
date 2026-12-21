"""KOReader gives up after 10 s of silence, so no page may wait on a slow library."""

import threading
import time

import pytest
from fakes import FakeBorrowBox, bb_product, title
from fastapi.testclient import TestClient

from kidshelf.borrowbox import BorrowBoxError
from kidshelf.catalog import Catalog
from kidshelf.config import Rules
from kidshelf.model import Library
from kidshelf.server import create_app

WYN = "bb-p1-westside"


class SlowSource:
    """Two libraries with the same name; "slow" only answers once `gate` is set."""

    name = "fake"

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.calls: list[tuple[str, str]] = []
        self.fail = False

    def libraries(self):
        return [Library("fast", 1, "City"), Library("slow", 2, "City")]

    def search(self, lib, *, query="", shelf=None, page=1, per_page=20):
        self.calls.append((lib.key, query))
        if lib.key == "slow":
            self.gate.wait(5)
            if self.fail:
                raise OSError("down")
        return [title(f"{lib.key}-book")], 1


@pytest.fixture
def slow():
    src = SlowSource()
    yield src
    src.gate.set()


def test_slow_library_is_left_out_then_ready_for_the_retry(slow):
    catalog = Catalog([slow], Rules(), deadline=0.1)
    start = time.monotonic()
    page = catalog.search("x")
    assert time.monotonic() - start < 1
    assert [b.id for b in page.books] == ["fast-book"] and page.missed == ["City"]
    slow.gate.set()
    time.sleep(0.05)
    page = catalog.search("X")  # same words: picks up the late answer, asks nobody again
    assert [b.id for b in page.books] == ["fast-book", "slow-book"] and not page.missed
    assert len(slow.calls) == 2


def test_failed_library_is_asked_again(slow):
    slow.gate.set()
    slow.fail = True
    catalog = Catalog([slow], Rules())
    assert catalog.search("x").missed == ["City"]
    slow.fail = False
    assert not catalog.search("x").missed
    assert [k for k, _ in slow.calls].count("slow") == 2


def test_slow_page_offers_a_retry(bbworld, slow):
    app = create_app(bbworld.config, bbworld.shelf, Catalog([slow], Rules(), deadline=0.1))
    text = TestClient(app).get("/opds/search?q=dog man").text
    assert "Tap to look again" in text and "/opds/search?q=dog%20man&amp;page=1" in text


def test_head_searches_nothing(bbworld):
    c = TestClient(create_app(bbworld.config, bbworld.shelf, bbworld.catalog))
    r = c.head("/opds/search?q=bluey")
    assert r.status_code == 200 and r.content == b"" and "last-modified" not in r.headers
    assert bbworld.bb.calls == []


def test_search_page_never_waits_for_sign_in(bbworld, monkeypatch):
    bbworld.bb.stock("westside", bb_product("P"))
    gate = threading.Event()
    monkeypatch.setattr(bbworld.cards, "_fetch", lambda cid: gate.wait(5) and [])
    c = TestClient(create_app(bbworld.config, bbworld.shelf, bbworld.catalog))
    start = time.monotonic()
    assert "BB P" in c.get("/opds/search?q=x").text
    assert time.monotonic() - start < 2
    gate.set()


def test_known_loans_label_results_after_a_sync(bbworld):
    bbworld.seen("westside", bb_product("P"))
    bbworld.shelf.get_acsm("bb-P")
    c = TestClient(create_app(bbworld.config, bbworld.shelf, bbworld.catalog))
    assert "You have this book." in c.get("/opds/search?q=x").text


def test_expired_loans_dont_hide_borrow_buttons(bbworld):
    for pid in ("A", "B", "C"):  # at his limit of 3
        bbworld.seen("westside", bb_product(pid))
        bbworld.shelf.get_acsm(f"bb-{pid}")
    bbworld.bb.stock("westside", bb_product("NEW"))
    for ln in bbworld.bb.accounts["W1"]["loans"]:
        ln["endDate"] = 1_500_000_000
    bbworld.cards.sync(force=True)
    c = TestClient(create_app(bbworld.config, bbworld.shelf, bbworld.catalog))
    assert "/opds/book/bb-NEW.acsm" in c.get("/opds/search?q=x").text


def test_card_that_stops_answering_keeps_its_loans(bbworld, monkeypatch):
    bbworld.seen("westside", bb_product("P"))
    bbworld.shelf.get_acsm("bb-P")

    def broken(self):
        raise BorrowBoxError("gone", 404)

    monkeypatch.setattr(FakeBorrowBox, "loans", broken)
    bbworld.bb.calls.clear()
    for _ in range(4):
        bbworld.cards.sync(force=True)
    assert [ln.title_id for ln in bbworld.shelf.loans()] == ["bb-P"]
    assert bbworld.shelf.loans_left() == 2
    assert WYN in bbworld.cards.errors
    # Signs in afresh once, in case the session was the problem, but not for every failure.
    assert bbworld.bb.calls.count(("login", "westside", "W1")) == 1


def test_dead_session_recovers_without_a_401(bbworld, monkeypatch):
    bbworld.cards.sync(force=True)

    def login_page():
        raise BorrowBoxError("GET /api/v3/loans/buckets: no `slots` in the answer")

    monkeypatch.setattr(bbworld.cards.session(WYN), "loans", login_page)  # this session only
    bbworld.cards.sync(force=True)
    assert WYN in bbworld.cards.errors
    bbworld.cards.sync(force=True)
    assert bbworld.cards.errors == {}


def test_outage_keeps_the_session(bbworld, monkeypatch):
    bbworld.cards.sync(force=True)
    session = bbworld.cards.session(WYN)

    def outage():
        raise BorrowBoxError("bad gateway", 502)

    monkeypatch.setattr(session, "loans", outage)
    bbworld.cards.sync(force=True)
    assert bbworld.cards.session(WYN) is session
