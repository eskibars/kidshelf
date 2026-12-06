from dataclasses import replace
from xml.etree import ElementTree as ET

from fakes import title
from fastapi.testclient import TestClient

from kidshelf.config import ServerConfig
from kidshelf.server import create_app

A = "{http://www.w3.org/2005/Atom}"


def client(world, **server):
    cfg = replace(world.config, server=ServerConfig(**server)) if server else world.config
    return TestClient(create_app(cfg, world.shelf, world.catalog))


def entries(resp):
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/atom+xml")
    feed = ET.fromstring(resp.content)
    out = []
    for e in feed.findall(f"{A}entry"):
        links = [ln.attrib for ln in e.findall(f"{A}link")]
        out.append({"title": e.findtext(f"{A}title"), "content": e.findtext(f"{A}content") or "",
                    "links": links})
    return feed, out


def test_home_has_search_and_shelves(linked):
    feed, items = entries(client(linked).get("/opds"))
    search = [ln.attrib for ln in feed.findall(f"{A}link") if ln.attrib["rel"] == "search"]
    assert search and search[0]["type"] == "application/opensearchdescription+xml"
    assert "My books" in [i["title"] for i in items]
    assert all(i["links"][0]["rel"] == "subsection" for i in items)


def test_opensearch_template(linked):
    r = client(linked).get("/opds/opensearch.xml")
    assert "/opds/search?q={searchTerms}" in r.text


def test_search_entries_have_koreader_acsm_links(linked):
    linked.od.results = {"uslibrary": [title("1", "Game On!"), title("2", "Waiting", available=False, wait=9)]}
    _, items = entries(client(linked).get("/opds/search", params={"q": "nate"}))
    game, waiting = items
    acq = [ln for ln in game["links"] if ln["rel"] == "http://opds-spec.org/acquisition"]
    assert acq == [{"rel": "http://opds-spec.org/acquisition", "href": "/opds/book/1.acsm",
                    "type": "application/vnd.adobe.adept+xml", "title": "Borrow"}]
    assert "Ready to borrow" in game["content"]
    # never the borrow rel: KOReader renders it as a disabled button
    assert not [ln for i in items for ln in i["links"] if ln["rel"].endswith("/borrow")]
    assert waiting["title"].endswith("(waiting list)")
    assert [ln["href"] for ln in waiting["links"] if ln["rel"] == "subsection"] == ["/opds/hold/2"]


def test_borrow_download(linked):
    linked.od.set_avail("uslibrary", "1", True)
    r = client(linked).get("/opds/book/1.acsm")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/vnd.adobe.adept+xml"
    assert 'filename="Book 1.acsm"' in r.headers["content-disposition"]


def test_borrow_refused_is_409_with_message(linked):
    linked.od.set_avail("uslibrary", "1", False)
    r = client(linked).get("/opds/book/1.acsm")
    assert r.status_code == 409 and "available" in r.text


def test_cap_hides_borrow_button(linked):
    for t in ("a", "b", "c"):
        linked.od.set_avail("uslibrary", t, True)
        linked.shelf.get_acsm(t)
    linked.od.results = {"uslibrary": [title("z")]}
    _, items = entries(client(linked).get("/opds/search", params={"q": "z"}))
    assert not [ln for ln in items[0]["links"] if ln["rel"] == "http://opds-spec.org/acquisition"]
    assert "Return one" in items[0]["content"]


def test_hold_confirm_then_yes(linked):
    linked.od.set_avail("uslibrary", "2", False, wait=9)
    c = client(linked)
    _, items = entries(c.get("/opds/hold/2"))
    assert [ln["href"] for i in items for ln in i["links"]][0] == "/opds/hold/2/yes"
    assert not [x for x in linked.libby.calls if x[0] == "hold"]  # confirm page does nothing
    _, items = entries(c.get("/opds/hold/2/yes"))
    assert "waiting list" in items[0]["title"]
    assert ("hold", "c-m1", "2") in linked.libby.calls


def test_my_books_and_return_flow(linked):
    linked.od.set_avail("uslibrary", "1", True)
    linked.shelf.get_acsm("1")
    c = client(linked)
    feed, items = entries(c.get("/opds/mine"))
    assert "2 more allowed" in feed.findtext(f"{A}title")
    assert items[0]["title"] == "Book 1"
    assert [ln["href"] for ln in items[0]["links"] if ln["type"] == "application/vnd.adobe.adept+xml"] == ["/opds/book/1.acsm"]
    _, items = entries(c.get("/opds/return"))
    assert items[0]["links"][0]["href"] == "/opds/return/c-m1/1"
    entries(c.get("/opds/return/c-m1/1"))
    assert not [x for x in linked.libby.calls if x[0] == "return"]
    _, items = entries(c.get("/opds/return/c-m1/1/yes"))
    assert "returned" in items[0]["title"]
    assert ("return", "c-m1", "1") in linked.libby.calls


def test_basic_auth(linked):
    c = client(linked, username="kid", password="pw")
    assert c.get("/opds").status_code == 401
    assert c.get("/healthz").status_code == 200
    assert c.get("/opds", auth=("kid", "pw")).status_code == 200


def test_head_answered_for_pages_but_never_for_actions(linked):
    c = client(linked)
    r = c.head("/opds")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/atom+xml")
    assert r.content == b""
    linked.od.set_avail("uslibrary", "1", True)
    assert c.head("/opds/book/1.acsm").status_code == 405
    assert c.head("/opds/hold/1/yes").status_code == 405
    assert not [x for x in linked.libby.calls if x[0] in ("borrow", "hold")]
