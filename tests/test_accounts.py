import pytest
from fakes import card

from kidshelf.accounts import NoCardAvailable, adobe_format
from kidshelf.libby import LibbyError


def test_link_all_maps_each_label_to_its_own_card(world):
    world.link()
    assert world.state.libby_cards == {
        "Kid - Northside": "c-kid", "P1 - USLib": "c-m1", "P2 - USLib": "c-m2", "P1 - Eastside": "c-b1",
    }
    # ils: explicit for USLib, auto-resolved (single form) elsewhere
    links = {c[3]: c[2] for c in world.libby.calls if c[0] == "link"}
    assert links == {"K1": "default", "M1": "uslibrary", "M2": "uslibrary", "B1": "default"}


def test_link_is_idempotent(linked):
    linked.libby.calls.clear()
    results = linked.accounts.link_all()
    assert {r.status for r in results} == {"already linked"}
    assert not [c for c in linked.libby.calls if c[0] == "link"]


def test_ambiguous_ils_needs_config(world):
    world.libby.forms[100203] = ["a", "b"]
    results = {r.label: r for r in world.accounts.link_all()}
    assert results["P1 - Eastside"].status == "error"
    assert "set `ils`" in results["P1 - Eastside"].detail


def test_libraries_are_distinct_in_priority_order(linked):
    assert [lib.key for lib in linked.accounts.libraries()] == ["northsidelib", "eastsidelibrary", "uslibrary"]


def test_choose_prefers_kid_card(linked):
    linked.od.set_avail("northsidelib", "t1", True)
    linked.od.set_avail("uslibrary", "t1", True)
    c, _ = linked.accounts.choose_card("t1")
    assert c.config.label == "Kid - Northside"


def test_choose_skips_libraries_without_title_or_copies(linked):
    linked.od.set_avail("northsidelib", "t1", False)  # owned, all out
    linked.od.set_avail("uslibrary", "t1", True)
    c, _ = linked.accounts.choose_card("t1")
    assert c.config.label == "P1 - USLib"


def test_choose_skips_full_cards_then_uses_lower_priority(linked):
    m1 = next(c for c in linked.libby.cards if c["cardId"] == "c-m1")
    m1.update(card("c-m1", 877, loans=10, loan_limit=10))
    linked.accounts.invalidate()
    linked.od.set_avail("uslibrary", "t1", True)
    c, _ = linked.accounts.choose_card("t1")
    assert c.config.label == "P2 - USLib"


def test_choose_none_available(linked):
    linked.od.set_avail("uslibrary", "t1", False)
    with pytest.raises(NoCardAvailable):
        linked.accounts.choose_card("t1")


def test_hold_goes_to_shortest_wait(linked):
    linked.od.set_avail("northsidelib", "t1", False, wait=60)
    linked.od.set_avail("uslibrary", "t1", False, wait=7)
    c, _ = linked.accounts.choose_card("t1", "hold")
    assert c.config.label == "P1 - USLib"


def test_disabled_and_unlinked_cards_are_ignored(linked):
    linked.state.set_libby_card("Kid - Northside", None)
    linked.od.set_avail("northsidelib", "t1", True)
    linked.od.set_avail("eastsidelibrary", "t1", True)
    c, _ = linked.accounts.choose_card("t1")
    assert c.config.label == "P1 - Eastside"


def test_relink_existing_card_without_new_id(linked):
    # Simulate the card already present but the mapping lost.
    linked.state.set_libby_card("P1 - Eastside", None)
    r = linked.accounts.link_one(linked.config.card("P1 - Eastside"))
    assert r.status == "linked" and linked.state.libby_cards["P1 - Eastside"] == "c-b1"


def test_relink_ambiguous_two_unclaimed_cards_same_library(linked):
    linked.state.set_libby_card("P1 - USLib", None)
    linked.state.set_libby_card("P2 - USLib", None)
    with pytest.raises(LibbyError, match="can't tell"):
        linked.accounts.link_one(linked.config.card("P1 - USLib"))


def test_adobe_format_rules():
    assert adobe_format([{"id": "ebook-kindle"}, {"id": "ebook-pdf-adobe"}, {"id": "ebook-epub-adobe"}]) == "ebook-epub-adobe"
    assert adobe_format([{"id": "ebook-pdf-adobe", "isLockedIn": True}, {"id": "ebook-epub-adobe"}]) == "ebook-pdf-adobe"
    assert adobe_format([{"id": "ebook-kindle", "isLockedIn": True}, {"id": "ebook-epub-adobe"}]) is None
    assert adobe_format([{"id": "ebook-overdrive"}]) is None
