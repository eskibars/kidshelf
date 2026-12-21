import httpx
import pytest
from fakes import FakeBorrowBox, bb_product, title
from fastapi.testclient import TestClient

from kidshelf.bbprovider import card_id_for, classify
from kidshelf.borrowbox import ERR_NO_CREDITS, ERR_ONLY_FOR_LOAN, ERR_RETURN_ADE, BorrowBoxError
from kidshelf.server import create_app
from kidshelf.service import ShelfError

KID, WYN, BAY = "bb-kid-northside-bb", "bb-p1-westside", "bb-p1-eastside-bb"


def checkouts(w):
    return [c for c in w.bb.calls if c[0] == "checkout"]


# --- catalog ---------------------------------------------------------------------

def test_search_hits_each_borrowbox_library_with_kid_filters(bbworld):
    bbworld.catalog.search("dog man")
    searches = [c for c in bbworld.bb.calls if c[0] == "search"]
    assert sorted(c[1] for c in searches) == ["eastside", "northside", "westside"]
    for _, _, query, filters, sort, available in searches:
        assert query == "dog man" and sort is None and not available
        assert filters == {"ageCategory": ["Children"], "loanFormat": ["eBooks"]}


def test_shelves_are_available_only_and_comics_filtered(bbworld):
    bbworld.catalog.browse("comics-new")
    _, _, query, filters, sort, available = next(c for c in bbworld.bb.calls if c[0] == "search")
    assert query == "" and sort == "MOST_POPULAR" and available
    assert filters["genre"] == ["1330"] and filters["newlyAdded"] == ["[-6M,0]"]


def test_catalog_merges_same_product_and_drops_unreadable_or_older(bbworld):
    bbworld.bb.stock("westside", bb_product("A", available=False, next_ms=None), bb_product("NOACS", protection="encryptedLcp"))
    bbworld.bb.stock("eastside", bb_product("A"), bb_product("YA", age="youngAdult"))
    page = bbworld.catalog.search("x")
    assert [b.id for b in page.books] == ["bb-A"]
    assert page.books[0].available and page.books[0].available_at == ["Eastside Libraries"]


def test_mixed_catalog_has_both_providers(mixed):
    mixed.od.results = {"uslibrary": [title("111", "Big Nate")]}
    mixed.bb.stock("westside", bb_product("B1", "Bluey"))
    ids = [b.id for b in mixed.catalog.search("x").books]
    assert "111" in ids and "bb-B1" in ids


# --- borrowing ---------------------------------------------------------------------

def test_borrow_uses_kid_card_where_available(bbworld):
    bbworld.seen("northside", bb_product("P"))
    bbworld.seen("westside", bb_product("P"))
    name, data = bbworld.shelf.get_acsm("bb-P")
    assert data.startswith(b"<fulfillmentToken") and name == "BB P.acsm"
    assert checkouts(bbworld) == [("checkout", "northside", "K9", "P", "loan")]
    [loan] = bbworld.shelf.loans()
    assert (loan.card_id, loan.title_id, loan.library) == (KID, "bb-P", "Northside Libraries")


def test_borrow_skips_libraries_where_its_on_loan(bbworld):
    bbworld.seen("northside", bb_product("P", available=False))
    bbworld.seen("westside", bb_product("P"))
    bbworld.shelf.get_acsm("bb-P")
    assert [c[1] for c in checkouts(bbworld)] == ["westside"]


def test_borrow_falls_through_to_next_card_when_refused(bbworld):
    bbworld.seen("westside", bb_product("P"))
    bbworld.seen("eastside", bb_product("P"))
    bbworld.bb.refuse[("W1", "P", "loan")] = ERR_NO_CREDITS
    bbworld.shelf.get_acsm("bb-P")
    assert [c[2] for c in checkouts(bbworld)] == ["W1", "B9"]
    assert bbworld.shelf.loans()[0].card_id == BAY


def test_out_of_credits_everywhere_says_so(bbworld):
    bbworld.seen("westside", bb_product("P"))
    bbworld.bb.refuse[("W1", "P", "loan")] = ERR_NO_CREDITS
    with pytest.raises(ShelfError, match="won't lend any more"):
        bbworld.shelf.get_acsm("bb-P")


UNCLEAR = [BorrowBoxError("expected JSON, got '<html>'", 200), BorrowBoxError("bad gateway", 502),
           httpx.ReadTimeout("timed out")]


def unclear_checkout(monkeypatch, error, *, goes_through, card="W1"):
    real = FakeBorrowBox.checkout

    def checkout(self, *args):
        if self.user != card:
            return real(self, *args)
        if goes_through:
            real(self, *args)
        raise error

    monkeypatch.setattr(FakeBorrowBox, "checkout", checkout)


def holding(w):
    return [n for n, acct in w.bb.accounts.items() if acct["loans"]]


@pytest.mark.parametrize("error", UNCLEAR)
def test_unclear_answer_never_borrows_twice(bbworld, monkeypatch, error):
    bbworld.seen("westside", bb_product("P"))
    bbworld.seen("eastside", bb_product("P"))
    unclear_checkout(monkeypatch, error, goes_through=True)
    bbworld.shelf.get_acsm("bb-P")
    assert holding(bbworld) == ["W1"]
    assert f"{WYN}:bb-P" in bbworld.state.tracked("loans")


@pytest.mark.parametrize("error", UNCLEAR)
def test_unclear_answer_that_didnt_borrow_tries_the_next_card(bbworld, monkeypatch, error):
    bbworld.seen("westside", bb_product("P"))
    bbworld.seen("eastside", bb_product("P"))
    unclear_checkout(monkeypatch, error, goes_through=False)
    bbworld.shelf.get_acsm("bb-P")
    assert [ln.title_id for ln in bbworld.shelf.loans()] == ["bb-P"]
    assert "W1" not in holding(bbworld) and len(holding(bbworld)) == 1


def test_unclear_answer_that_cant_be_checked_stops(bbworld, monkeypatch):
    bbworld.seen("westside", bb_product("P"))
    bbworld.seen("eastside", bb_product("P"))
    unclear_checkout(monkeypatch, UNCLEAR[1], goes_through=True)
    real = FakeBorrowBox.loans

    def loans(self):
        if self.user == "W1" and self.world.accounts["W1"]["loans"]:
            raise BorrowBoxError("bad gateway", 502)
        return real(self)

    monkeypatch.setattr(FakeBorrowBox, "loans", loans)
    with pytest.raises(ShelfError, match="grown-up to check"):
        bbworld.shelf.get_acsm("bb-P")
    assert holding(bbworld) == ["W1"]


def test_unclear_answer_never_reserves_twice(bbworld, monkeypatch):
    bbworld.seen("westside", bb_product("R", available=False))
    bbworld.seen("eastside", bb_product("R", available=False))
    unclear_checkout(monkeypatch, UNCLEAR[0], goes_through=True)
    assert "waiting list" in bbworld.shelf.place_hold("bb-R")
    assert holding(bbworld) == ["W1"]


def test_second_download_reuses_loan(bbworld):
    bbworld.seen("westside", bb_product("P"))
    bbworld.shelf.get_acsm("bb-P")
    bbworld.shelf.get_acsm("bb-P")
    assert len(checkouts(bbworld)) == 1
    assert len([c for c in bbworld.bb.calls if c[0] == "acsm"]) == 2


def test_parents_own_borrowbox_loans_are_not_his(bbworld):
    bbworld.bb.accounts["W1"]["loans"].append(
        {"id": "9", "loanType": "LOAN", "endDate": 1798000000000, "product": bb_product("ADULT", "Grown-up book")})
    assert bbworld.shelf.loans() == []
    with pytest.raises(ShelfError, match="grown-up"):
        bbworld.shelf.get_acsm("bb-ADULT")
    with pytest.raises(ShelfError):
        bbworld.shelf.return_loan(WYN, "bb-ADULT")


def test_loan_cap_counts_libby_and_borrowbox_together(mixed):
    for t in ("a", "b"):
        mixed.od.set_avail("uslibrary", t, True)
        mixed.shelf.get_acsm(t)
    mixed.seen("westside", bb_product("P"), bb_product("Q"))
    mixed.shelf.get_acsm("bb-P")  # 3rd book: at the cap now
    with pytest.raises(ShelfError, match="already have 3"):
        mixed.shelf.get_acsm("bb-Q")
    assert {ln.title_id for ln in mixed.shelf.loans()} == {"a", "b", "bb-P"}


def test_libby_sync_never_drops_borrowbox_tracking(mixed):
    mixed.seen("westside", bb_product("P"))
    mixed.shelf.get_acsm("bb-P")
    mixed.accounts.sync(force=True)  # Libby reconciles its own keys only
    assert f"{WYN}:bb-P" in mixed.state.tracked("loans")


# --- returning ---------------------------------------------------------------------

def test_return_early(bbworld):
    bbworld.seen("westside", bb_product("P"))
    bbworld.shelf.get_acsm("bb-P")
    assert "returned" in bbworld.shelf.return_loan(WYN, "bb-P")
    assert bbworld.shelf.loans() == []
    assert bbworld.state.tracked("loans") == {}


def test_return_refused_after_adobe_fulfilment_explains(bbworld):
    bbworld.seen("westside", bb_product("P"))
    bbworld.shelf.get_acsm("bb-P")
    loan_id = bbworld.shelf.loans()[0].ref
    bbworld.bb.return_error[loan_id] = ERR_RETURN_ADE
    with pytest.raises(ShelfError, match=r"goes back by itself on \d{4}-"):
        bbworld.shelf.return_loan(WYN, "bb-P")
    assert [ln.title_id for ln in bbworld.shelf.loans()] == ["bb-P"]


# --- reservations ----------------------------------------------------------------

def test_reserve_then_auto_borrow_becomes_his_loan(bbworld):
    bbworld.seen("westside", bb_product("R", available=False))
    msg = bbworld.shelf.place_hold("bb-R")
    assert "waiting list" in msg
    [hold] = bbworld.shelf.holds()
    assert (hold.card_id, hold.title_id) == (WYN, "bb-R")
    # BorrowBox issues the reservation when it's his turn:
    loan = bbworld.bb.accounts["W1"]["loans"][0]
    loan["loanType"] = "LOAN"
    bbworld.cards.invalidate()
    assert [ln.title_id for ln in bbworld.shelf.loans()] == ["bb-R"]
    assert bbworld.shelf.holds() == []


def test_reserve_when_available_tells_him_to_borrow(bbworld):
    bbworld.seen("westside", bb_product("R", available=False))
    bbworld.bb.refuse[("W1", "R", "reserve")] = ERR_ONLY_FOR_LOAN
    with pytest.raises(ShelfError, match="ready to borrow now"):
        bbworld.shelf.place_hold("bb-R")


def test_cancel_reservation(bbworld):
    bbworld.seen("westside", bb_product("R", available=False))
    bbworld.shelf.place_hold("bb-R")
    assert "left the waiting list" in bbworld.shelf.cancel_hold(WYN, "bb-R")
    assert bbworld.shelf.holds() == []


# --- sign-in problems --------------------------------------------------------------

def test_bad_pin_on_one_card_doesnt_break_the_others(bbworld):
    bbworld.bb.accounts["W1"]["pin"] = "other"
    bbworld.seen("eastside", bb_product("P"))
    bbworld.shelf.get_acsm("bb-P")
    assert bbworld.shelf.loans()[0].card_id == BAY
    assert WYN in bbworld.cards.errors


# --- parsing -------------------------------------------------------------------------

def test_classify_loans_and_reservations():
    assert classify({"loanType": "RESERVE"}, None) == "reserve"
    assert classify({"status": "ACTIVE"}, None) == "loan"
    assert classify({"product": {"productId": "X"}}, None) is None
    status = {"X": {"active": False, "reserved": True}, "Y": {"active": True, "reserved": False}}
    assert classify({"product": {"productId": "X"}}, status) == "reserve"
    assert classify({"product": {"productId": "Y"}}, status) == "loan"


def test_card_ids_are_url_safe_and_namespaced(bbworld):
    assert [card_id_for(c) for c in bbworld.cards.cards] == [KID, WYN, BAY]


# --- server ------------------------------------------------------------------------

def test_server_borrow_and_return_borrowbox_book(bbworld):
    bbworld.seen("westside", bb_product("P", "Bluey: Zoo"))
    c = TestClient(create_app(bbworld.config, bbworld.shelf, bbworld.catalog))
    r = c.get("/opds/book/bb-P.acsm")
    assert r.status_code == 200 and r.headers["content-type"] == "application/vnd.adobe.adept+xml"
    assert f"/opds/return/{WYN}/bb-P" in c.get("/opds/return").text
    assert "is returned" in c.get(f"/opds/return/{WYN}/bb-P/yes").text
