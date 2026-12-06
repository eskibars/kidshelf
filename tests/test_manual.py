"""Manual delivery: he asks, a grown-up borrows in the real app and sends the .acsm."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fakes import LIBS, FakeOverDrive, title
from fastapi.testclient import TestClient

from kidshelf.catalog import Catalog
from kidshelf.config import parse
from kidshelf.intake import FolderIntake
from kidshelf.libbyprovider import OverDriveSource
from kidshelf.manual import (
    DeliveryError,
    LibbyService,
    Links,
    ManualProvider,
    parse_acsm,
    same_title,
    title_id_from_filename,
)
from kidshelf.notify import Contact, Notifier
from kidshelf.server import create_app
from kidshelf.service import Shelf, ShelfError
from kidshelf.state import State

T0 = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
KID, P1 = "m-kid-northside-libby", "m-p1-uslib-libby"


def acsm(name: str = "Book t1", expires: datetime | None = T0 + timedelta(hours=6)) -> bytes:
    exp = f"<expiration>{expires.isoformat()}</expiration>" if expires else ""
    return (f'<fulfillmentToken fulfillmentType="loan" xmlns="http://ns.adobe.com/adept">{exp}'
            "<resourceItemInfo><resource>urn:uuid:1234</resource><metadata>"
            f'<dc:title xmlns:dc="http://purl.org/dc/elements/1.1/">{name}</dc:title>'
            '<dc:creator xmlns:dc="http://purl.org/dc/elements/1.1/">Someone</dc:creator>'
            "</metadata></resourceItemInfo></fulfillmentToken>").encode()


class Rec:
    kind = "rec"

    def __init__(self) -> None:
        self.sent: list = []

    def send(self, msg) -> None:  # type: ignore[no-untyped-def]
        self.sent.append(msg)

    @property
    def titles(self) -> list[str]:
        return [m.title for m in self.sent]


CONFIG = {
    "rules": {"max_loans": 3, "max_holds": 2, "notify": "home"},
    "contacts": {"parent1": {"webhook": "https://hooks.example/p1"},
                 "home": {"ntfy": "https://ntfy.example/kidshelf"}},
    "libby": {"cards": [
        {"label": "Kid - Northside Libby", "library": "northsidelib", "owner": "kid",
         "contact": "parent1"},
        {"label": "P1 - USLib Libby", "library": "uslibrary", "contact": "parent1",
         "lending_days": 21},
    ]},
}


class ManualWorld:
    def __init__(self, tmp_path: Path) -> None:
        self.t = T0
        self.config = parse(CONFIG)
        self.state = State(tmp_path / "state.json")
        self.od = FakeOverDrive()
        self.parent, self.home = Rec(), Rec()
        self.notifier = Notifier({"parent1": Contact("parent1", [self.parent]),
                                  "home": Contact("home", [self.home])},
                                 activity="home", background=False)
        self.service = LibbyService(self.od)
        self.manual = ManualProvider(self.config, self.state, self.notifier,
                                     {"libby": self.service}, Links("http://kidshelf.test:8765"),
                                     tmp_path / "acsm", now=lambda: self.t)
        libs = lambda: [self.service.library(k) for k in ("northsidelib", "uslibrary")]  # noqa: E731
        self.catalog = Catalog([OverDriveSource(self.od, libs, self.config.rules)], self.config.rules)  # type: ignore[arg-type]
        self.shelf = Shelf([self.manual], self.config.rules, self.notifier, self.state)

    def ask(self, tid: str, *, at: str = "uslibrary", available: bool = True,
            wait: int | None = None) -> str:
        self.od.set_avail(at, tid, available, wait)
        return self.shelf.place_hold(tid)

    def request_id(self, tid: str) -> str:
        return next(i["id"] for i in self.manual.items.values() if i["title_id"] == tid)


@pytest.fixture
def mw(tmp_path: Path) -> ManualWorld:
    return ManualWorld(tmp_path)


# --- asking -------------------------------------------------------------------------

def test_asking_messages_the_cards_contact_with_links(mw):
    msg = mw.ask("t1")
    assert "asked a grown-up" in msg
    [m] = mw.parent.sent
    assert m.title == "Book request: Book t1"
    assert "Available now at USLib, on P1 - USLib Libby" in m.body and "Read With" in m.body
    urls = [link.url for link in m.links]
    assert urls[0] == "https://uslibrary.overdrive.com/media/t1"
    assert urls[1] == f"http://kidshelf.test:8765/deliver/{mw.manual.token}?r={mw.request_id('t1')}"
    assert mw.home.sent == []  # no duplicate "Hold:" notice
    [hold] = mw.shelf.holds()
    assert hold.note and "Asked a grown-up" in hold.note and hold.card_id == P1


def test_kid_card_library_preferred_when_it_has_the_book(mw):
    mw.od.set_avail("uslibrary", "t1", True)
    mw.ask("t1", at="northsidelib")
    assert mw.shelf.holds()[0].card_id == KID


def test_waiting_list_request_picks_shortest_wait(mw):
    mw.od.set_avail("northsidelib", "t2", False, 40)
    mw.ask("t2", at="uslibrary", available=False, wait=9)
    [m] = mw.parent.sent
    assert "waiting list at USLib (about 9 days)" in m.body
    assert "waiting list (about 9 days)" in mw.shelf.holds()[0].note


def test_asking_twice_and_cap(mw):
    mw.ask("t1")
    assert "already" in mw.ask("t1")
    mw.ask("t2")
    with pytest.raises(ShelfError, match="2 books"):
        mw.ask("t3")
    assert len(mw.parent.sent) == 2


def test_not_at_any_library(mw):
    with pytest.raises(ShelfError, match="waiting list"):
        mw.shelf.place_hold("nowhere")


def test_borrow_link_on_manual_title_says_ask(mw):
    mw.od.set_avail("uslibrary", "t1", True)
    with pytest.raises(ShelfError, match="Ask a grown-up"):
        mw.shelf.get_acsm("t1")


# --- delivery -------------------------------------------------------------------------

def test_deliver_for_request_puts_it_on_his_shelf(mw):
    mw.ask("t1")
    d = mw.manual.deliver(acsm("Something else entirely"), request_id=mw.request_id("t1"))
    assert d.requested
    [loan] = mw.shelf.loans()
    assert (loan.title_id, loan.card_id, loan.due) == ("t1", P1, "2026-12-27")  # 21 lending days
    assert mw.shelf.holds() == [] and mw.state.tracked("holds") == {}
    name, data = mw.shelf.get_acsm("t1")
    assert name == "Book t1.acsm" and data.startswith(b"<fulfillmentToken")
    assert mw.home.titles == ["On his shelf: Book t1"]
    assert mw.shelf.loans_left() == 2


def test_deliver_matches_libby_filename_then_title(mw):
    mw.ask("1113161")
    mw.ask("t2")
    mw.manual.deliver(acsm("No match"), filename="GameOn_1113161.acsm")
    mw.manual.deliver(acsm("Series: Book t2"))
    assert {ln.title_id for ln in mw.shelf.loans()} == {"1113161", "t2"}


def test_unrequested_delivery_is_a_new_book(mw):
    d = mw.manual.deliver(acsm("Surprise!"), due="2026-12-20")
    assert not d.requested
    [loan] = mw.shelf.loans()
    assert loan.title == "Surprise!" and loan.title_id.startswith("dl-") and loan.due == "2026-12-20"
    assert mw.shelf.get_acsm(loan.title_id)[1].startswith(b"<fulfillmentToken")


def test_bad_uploads(mw):
    with pytest.raises(DeliveryError, match="isn't an .acsm"):
        mw.manual.deliver(b"<html>nope</html>")
    with pytest.raises(DeliveryError, match="isn't an .acsm"):
        mw.manual.deliver(b"\x89PNG not xml")
    with pytest.raises(DeliveryError, match="isn't open"):
        mw.manual.deliver(acsm(), request_id="r-00000000")
    with pytest.raises(DeliveryError, match="isn't a date"):
        mw.manual.deliver(acsm(), due="next week")


def test_expired_copy_asks_for_a_resend_once(mw):
    mw.ask("t1")
    mw.manual.deliver(acsm(expires=T0 + timedelta(hours=6)), request_id=mw.request_id("t1"))
    mw.t = T0 + timedelta(hours=7)
    with pytest.raises(ShelfError, match="ran out"):
        mw.shelf.get_acsm("t1")
    with pytest.raises(ShelfError, match="asked a grown-up"):
        mw.shelf.get_acsm("t1")  # tapping again doesn't nag twice
    assert mw.parent.titles == ["Book request: Book t1", "Send again: Book t1"]
    assert "send it again" in mw.shelf.holds()[0].note
    mw.manual.deliver(acsm(expires=mw.t + timedelta(hours=6)), request_id=mw.request_id("t1"))
    assert mw.shelf.get_acsm("t1")
    assert mw.shelf.loans()[0].due == "2026-12-27"  # resending keeps the due date


def test_past_due_books_leave_the_shelf(mw):
    mw.manual.deliver(acsm(), due="2026-12-10")
    mw.t = T0 + timedelta(days=5)
    assert mw.shelf.loans() == []


# --- returning and cancelling ----------------------------------------------------------

def test_return_asks_grown_up_to_return_in_libby(mw):
    mw.ask("t1")
    mw.manual.deliver(acsm(), request_id=mw.request_id("t1"))
    assert "returned" in mw.shelf.return_loan(P1, "t1")
    assert mw.shelf.loans() == []
    m = mw.parent.sent[-1]
    assert m.title == "Please return: Book t1" and "Libby" in m.body
    assert "Returned: Book t1" not in mw.home.titles


def test_cancel_request_tells_grown_up_never_mind(mw):
    mw.ask("t1")
    assert "left the waiting list" in mw.shelf.cancel_hold(P1, "t1")
    assert mw.shelf.holds() == [] and mw.parent.titles[-1] == "Never mind: Book t1"
    with pytest.raises(DeliveryError):
        mw.manual.deliver(acsm(), request_id=mw.request_id("t1"))


def test_state_survives_restart(mw, tmp_path):
    mw.ask("t1")
    token = mw.manual.token
    again = ManualProvider(mw.config, State(tmp_path / "state.json"), mw.notifier,
                           {"libby": mw.service}, Links(None), tmp_path / "acsm")
    assert again.token == token and [i["title_id"] for i in again.pending()] == ["t1"]


# --- folder intake ------------------------------------------------------------------------

def test_folder_intake(mw, tmp_path):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    mw.ask("t1")
    rid = mw.request_id("t1")
    (inbox / f"book {rid}.acsm").write_bytes(acsm("whatever"))
    (inbox / "junk.acsm").write_bytes(b"not xml")
    (inbox / "notes.txt").write_text("ignored")
    failures = []
    intake = FolderIntake(inbox, mw.manual.deliver, on_failure=lambda n, why: failures.append(n))
    [d] = intake.scan()
    assert d.item["title_id"] == "t1" and d.item["source"] == "folder"
    assert (inbox / "done" / f"book {rid}.acsm").exists()
    assert "isn't an .acsm" in (inbox / "failed" / "junk.acsm.txt").read_text()
    assert failures == ["junk.acsm"] and (inbox / "notes.txt").exists()
    assert intake.scan() == []


# --- parsing --------------------------------------------------------------------------

def test_parse_acsm_and_matching_helpers():
    info = parse_acsm(acsm("Big Nate: Game On!"))
    assert info.title == "Big Nate: Game On!" and info.author == "Someone"
    assert info.expires == T0 + timedelta(hours=6) and info.resource == "urn:uuid:1234"
    assert same_title("Game On!", "Big Nate: Game On!") and not same_title("", "x")
    assert not same_title("Big Shot", "Hard Luck")
    assert title_id_from_filename("GameOn_1113161.acsm") == "1113161"
    assert title_id_from_filename("GameOn_1113161 (1).acsm") == "1113161"
    assert title_id_from_filename("Big Shot.acsm") is None


# --- server ---------------------------------------------------------------------------------

def test_server_ask_deliver_and_read(mw):
    mw.od.set_avail("uslibrary", "t1", True)
    mw.od.results = {"uslibrary": [title("t1")]}
    c = TestClient(create_app(mw.config, mw.shelf, mw.catalog), base_url="http://10.0.0.5:8765")
    search = c.get("/opds/search?q=x").text
    assert "/opds/ask/t1" in search and ".acsm" not in search
    assert "Ask a grown-up" in c.get("/opds/ask/t1").text
    assert "asked a grown-up" in c.get("/opds/ask/t1/yes").text
    assert "You asked a grown-up" in c.get("/opds/search?q=x").text
    assert "Asked a grown-up" in c.get("/opds/mine").text
    # The link in the request uses the address the Kindle used (no public_url set here):
    assert any("/deliver/" in (link.url or "") for link in mw.parent.sent[0].links)

    token = mw.manual.token
    assert c.get("/deliver/wrong").status_code == 404
    page = c.get(f"/deliver/{token}").text
    assert "Book t1" in page and mw.request_id("t1") in page
    bad = c.post(f"/deliver/{token}", files={"file": ("x.acsm", b"nope")}, data={"r": ""})
    assert bad.status_code == 400 and "isn&#x27;t an .acsm" in bad.text
    ok = c.post(f"/deliver/{token}", files={"file": ("GameOn_t1.acsm", acsm())},
                data={"r": mw.request_id("t1"), "due": ""})
    assert ok.status_code == 200 and "is on his shelf" in ok.text
    r = c.get("/opds/book/t1.acsm")
    assert r.status_code == 200 and r.content.startswith(b"<fulfillmentToken")


def test_deliver_page_skips_basic_auth_but_opds_needs_it(mw):
    cfg = parse({**CONFIG, "server": {"username": "kid", "password": "pw"}})
    c = TestClient(create_app(cfg, mw.shelf, mw.catalog))
    assert c.get("/opds").status_code == 401
    assert c.get(f"/deliver/{mw.manual.token}").status_code == 200


def test_links_learn_only_without_public_url():
    links = Links(None)
    assert links.url("/x") is None
    links.learn("http://192.168.1.20:8765/")
    assert links.url("/x") == "http://192.168.1.20:8765/x"
    fixed = Links("https://books.example")
    fixed.learn("http://10.0.0.1/")
    assert fixed.url("/x") == "https://books.example/x"


def test_libby_service_resolves_library_names():
    svc = LibbyService(FakeOverDrive())
    lib = svc.library("uslibrary")
    assert (lib.name, lib.website_id, lib.provider) == ("USLib", LIBS["uslibrary"]["websiteId"], "libby")
