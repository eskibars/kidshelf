import pytest
from fakes import title

from kidshelf.service import ShelfError


def test_search_fans_out_to_each_library_once(linked):
    linked.catalog.search("big nate")
    keys = [k for k, _ in linked.od.search_calls]
    assert sorted(keys) == ["eastsidelibrary", "northsidelib", "uslibrary"]
    for _, kw in linked.od.search_calls:
        assert kw["maturity"] == ("juvenile",)
        assert "ebook-epub-adobe" in kw["formats"]


def test_search_keeps_relevance_order(linked):
    linked.od.results = {"uslibrary": [title("best-match", available=False, wait=5), title("other")]}
    assert [b.id for b in linked.catalog.search("x").books] == ["best-match", "other"]


def test_merge_dedupes_across_libraries(linked):
    linked.od.results = {
        "northsidelib": [title("1", available=False, wait=30), title("2")],
        "uslibrary": [title("1", available=True), title("3", available=False, wait=5)],
    }
    page = linked.catalog.search("x")
    assert [b.id for b in page.books] == ["1", "2", "3"]
    one = page.books[0]
    assert one.available and one.available_at == ["USLib"]
    assert [w.library.key for w in one.where] == ["northsidelib", "uslibrary"]


def test_merge_drops_unreadable_and_wrong_audience(linked):
    linked.od.results = {"uslibrary": [
        title("ok"),
        title("kindle-only", formats=("ebook-kindle", "ebook-overdrive")),
        title("adult", maturity="generalcontent"),
    ]}
    assert [b.id for b in linked.catalog.search("x").books] == ["ok"]


def test_borrow_uses_kid_card_and_tracks_loan(linked):
    linked.od.set_avail("northsidelib", "t1", True)
    linked.od.set_avail("uslibrary", "t1", True)
    name, data = linked.shelf.get_acsm("t1")
    assert data == b"<fulfillmentToken/>" and name == "Book t1.acsm"
    assert ("borrow", "c-kid", "t1", 14) in linked.libby.calls
    assert ("acsm", "c-kid", "t1", "ebook-epub-adobe") in linked.libby.calls
    assert [ln.title_id for ln in linked.shelf.loans()] == ["t1"]


def test_second_download_does_not_borrow_again(linked):
    linked.od.set_avail("uslibrary", "t1", True)
    linked.shelf.get_acsm("t1")
    linked.shelf.get_acsm("t1")
    assert len([c for c in linked.libby.calls if c[0] == "borrow"]) == 1
    assert len([c for c in linked.libby.calls if c[0] == "acsm"]) == 2


def test_loan_cap(linked):
    for t in ("a", "b", "c", "d"):
        linked.od.set_avail("uslibrary", t, True)
    for t in ("a", "b", "c"):
        linked.shelf.get_acsm(t)
    with pytest.raises(ShelfError, match="already have 3"):
        linked.shelf.get_acsm("d")
    linked.shelf.return_loan("c-m1", "a")
    linked.shelf.get_acsm("d")


def test_parents_own_loans_are_not_his(linked):
    linked.libby.loans.append({"id": "p1", "cardId": "c-m1", "title": "Grown-up book",
                               "formats": [{"id": "ebook-kindle", "isLockedIn": True}]})
    linked.accounts.invalidate()
    assert linked.shelf.loans() == []
    with pytest.raises(ShelfError, match="grown-up"):
        linked.shelf.get_acsm("p1")
    with pytest.raises(ShelfError):
        linked.shelf.return_loan("c-m1", "p1")
    assert not [c for c in linked.libby.calls if c[0] == "return"]


def test_kid_card_loans_count_even_if_borrowed_elsewhere(linked):
    linked.libby.loans.append({"id": "k1", "cardId": "c-kid", "title": "From the Libby app",
                               "formats": [{"id": "ebook-epub-adobe"}]})
    linked.accounts.invalidate()
    assert [ln.title_id for ln in linked.shelf.loans()] == ["k1"]
    assert linked.shelf.loans_left() == 2


def test_hold_then_auto_borrow_becomes_his_loan(linked):
    linked.od.set_avail("uslibrary", "h1", False, wait=7)
    msg = linked.shelf.place_hold("h1")
    assert "waiting list" in msg and "7 days" in msg
    assert [h.title_id for h in linked.shelf.holds()] == ["h1"]
    # Libby auto-borrows when it's his turn:
    linked.libby.holds.clear()
    linked.libby.loans.append({"id": "h1", "cardId": "c-m1", "title": "Book h1",
                               "formats": [{"id": "ebook-epub-adobe"}]})
    linked.accounts.invalidate()
    assert [ln.title_id for ln in linked.shelf.loans()] == ["h1"]
    assert linked.shelf.holds() == []


def test_hold_cap_and_duplicate(linked):
    for t in ("h1", "h2", "h3"):
        linked.od.set_avail("uslibrary", t, False, wait=3)
    linked.shelf.place_hold("h1")
    assert "already" in linked.shelf.place_hold("h1")
    linked.shelf.place_hold("h2")
    with pytest.raises(ShelfError, match="2 books"):
        linked.shelf.place_hold("h3")


def test_not_available_anywhere(linked):
    linked.od.set_avail("uslibrary", "t9", False)
    with pytest.raises(ShelfError, match="isn't available"):
        linked.shelf.get_acsm("t9")
