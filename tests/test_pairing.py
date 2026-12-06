"""Cards that come from pairing (a copied Libby account) rather than PIN sign-in."""

from pathlib import Path

from fakes import LIBS, FakeLibby, FakeOverDrive, card

from kidshelf.accounts import LibbyAccounts
from kidshelf.config import parse
from kidshelf.state import State

MAR, BAY = LIBS["uslibrary"]["websiteId"], LIBS["eastsidelibrary"]["websiteId"]


def setup(tmp_path: Path, cards_cfg, account_cards):
    cfg = parse({"libby": {"cards": [{**c, "mode": "auto"} for c in cards_cfg]}})
    libby = FakeLibby()
    libby.cards = account_cards  # as if `kidshelf pair` copied the account
    state = State(tmp_path / "s.json")
    acc = LibbyAccounts(cfg, libby, FakeOverDrive(), state)  # type: ignore[arg-type]
    return acc, libby, state


def by_label(results):
    return {r.label: r for r in results}


def test_one_card_per_library_matches_by_library(tmp_path):
    acc, libby, state = setup(
        tmp_path,
        [{"label": "SR", "library": "uslibrary"}, {"label": "Bay", "library": "eastsidelibrary"}],
        [card("m1", MAR, name="USLib"), card("b1", BAY, name="Eastside")],
    )
    r = by_label(acc.link_all())
    assert {k: v.status for k, v in r.items()} == {"SR": "matched", "Bay": "matched"}
    assert state.libby_cards == {"SR": "m1", "Bay": "b1"}
    assert not [c for c in libby.calls if c[0] == "link"]  # no PIN sign-in happened


def test_two_cards_at_one_library_matched_by_name(tmp_path):
    acc, _, state = setup(
        tmp_path,
        [{"label": "Mum", "library": "uslibrary", "card_name": "mum's card"},
         {"label": "Dad", "library": "uslibrary", "card_name": "Dad's card"}],
        [card("m1", MAR, name="Dad's card"), card("m2", MAR, name="Mum's Card")],
    )
    acc.link_all()
    assert state.libby_cards == {"Mum": "m2", "Dad": "m1"}


def test_two_cards_without_names_is_ambiguous_not_guessed(tmp_path):
    acc, _, state = setup(
        tmp_path,
        [{"label": "SR", "library": "uslibrary"}],
        [card("m1", MAR, name="A"), card("m2", MAR, name="B")],
    )
    r = by_label(acc.link_all())
    assert r["SR"].status == "ambiguous" and "card_name" in r["SR"].detail
    assert "'A'" in r["SR"].detail and "'B'" in r["SR"].detail
    assert state.libby_cards == {}


def test_named_one_plus_unnamed_one_gets_the_leftover(tmp_path):
    acc, _, state = setup(
        tmp_path,
        [{"label": "Named", "library": "uslibrary", "card_name": "B"},
         {"label": "Other", "library": "uslibrary"}],
        [card("m1", MAR, name="A"), card("m2", MAR, name="B")],
    )
    acc.link_all()
    assert state.libby_cards == {"Named": "m2", "Other": "m1"}


def test_card_not_on_account_is_missing_with_hint(tmp_path):
    acc, _, _ = setup(tmp_path, [{"label": "Bay", "library": "eastsidelibrary"}], [card("m1", MAR)])
    r = by_label(acc.link_all())
    assert r["Bay"].status == "missing" and "Libby app" in r["Bay"].detail


def test_wrong_card_name_reports_available_names(tmp_path):
    acc, _, _ = setup(tmp_path, [{"label": "SR", "library": "uslibrary", "card_name": "Nope"}],
                      [card("m1", MAR, name="USLib")])
    r = by_label(acc.link_all())
    assert r["SR"].status == "ambiguous" and "USLib" in r["SR"].detail


def test_mixed_paired_and_pin_cards(tmp_path):
    kid = card("k1", BAY, name="Kid")
    acc, libby, state = setup(
        tmp_path,
        [{"label": "SR", "library": "uslibrary"},
         {"label": "Kid", "library": "eastsidelibrary", "card_number": "K1", "pin": "1", "owner": "kid"}],
        [card("m1", MAR, name="USLib")],
    )
    libby.linkable = {"K1": kid}
    r = by_label(acc.link_all())
    assert r["SR"].status == "matched" and r["Kid"].status == "linked"
    assert state.libby_cards == {"SR": "m1", "Kid": "k1"}
    # A card with card_number is never guessed from the paired account:
    assert [c[3] for c in libby.calls if c[0] == "link"] == ["K1"]


def test_rerun_is_idempotent(tmp_path):
    acc, _, state = setup(tmp_path, [{"label": "SR", "library": "uslibrary"}], [card("m1", MAR)])
    acc.link_all()
    r = by_label(acc.link_all())
    assert r["SR"].status == "already linked" and state.libby_cards == {"SR": "m1"}


def test_matched_cards_are_used_for_borrowing(tmp_path):
    acc, _, _ = setup(tmp_path, [{"label": "SR", "library": "uslibrary"}], [card("m1", MAR)])
    acc.link_all()
    acc.od.set_avail("uslibrary", "t1", True)
    c, _ = acc.choose_card("t1")
    assert c.config.label == "SR" and c.card_id == "m1"
