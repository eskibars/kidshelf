"""HTTP server: the OPDS catalog KOReader browses.

  /opds                      home
  /opds/search?q=            search (also via OpenSearch)
  /opds/shelf/<name>         ready-to-borrow shelves
  /opds/mine                 his books and waiting list
  /opds/book/<id>.acsm       borrow (if needed) and download
  /opds/hold/<id>[/yes]      join the waiting list (confirm step)
  /opds/return/<card>/<id>[/yes]
  /opds/cancel/<card>/<id>[/yes]
"""

from __future__ import annotations

import base64
import logging
import secrets
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse, Response

from .catalog import Book, Catalog
from .config import Config
from .errors import LibraryError
from .opds import OPENSEARCH, Entry, Feed, message_feed, plain
from .service import Shelf, ShelfError

log = logging.getLogger(__name__)

ATOM_XML = "application/atom+xml;charset=utf-8"
SHELVES = {
    "comics-popular": "Popular comics you can borrow now",
    "comics-new": "New comics you can borrow now",
    "all-popular": "Popular books you can borrow now",
}
HOME_BACK = [("Back to the start", "/opds")]


def atom(feed: Feed) -> Response:
    return Response(feed.render(), media_type=ATOM_XML, headers={"Cache-Control": "no-store"})


def book_entry(book: Book, *, have: set[str], loans_left: int) -> Entry:
    t = book.title
    lines = []
    if t.id in have:
        lines.append("You have this book.")
    elif book.available:
        lines.append("Ready to borrow!")
        if loans_left <= 0:
            lines.append("You have the most books you can. Return one to borrow this.")
    else:
        wait = f" (about {book.wait_days} days)" if book.wait_days else ""
        lines.append(f"Waiting list{wait}. Tap to join.")
    if t.series:
        lines.append(f"Series: {t.series}")
    if t.description:
        lines.append("")
        lines.append(plain(t.description))

    title = t.title if (book.available or t.id in have) else f"{t.title} (waiting list)"
    e = Entry(f"urn:kidshelf:title:{t.id}", title, "\n".join(lines), t.author or None).cover(t.cover_url)
    if t.id in have:
        e.acsm(f"/opds/book/{t.id}.acsm", "Open")
    elif book.available:
        if loans_left > 0:
            e.acsm(f"/opds/book/{t.id}.acsm", "Borrow")
    else:
        e.nav(f"/opds/hold/{t.id}")
    return e


def create_app(config: Config, shelf: Shelf, catalog: Catalog) -> FastAPI:
    app = FastAPI(title="kidshelf", docs_url=None, redoc_url=None)

    if config.server.username and config.server.password:
        expected = "Basic " + base64.b64encode(
            f"{config.server.username}:{config.server.password}".encode()
        ).decode()

        @app.middleware("http")
        async def basic_auth(request: Request, call_next):  # type: ignore[no-untyped-def]
            if request.url.path == "/healthz" or secrets.compare_digest(
                request.headers.get("authorization", ""), expected
            ):
                return await call_next(request)
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="kidshelf"'})

    @app.middleware("http")
    async def head_as_get(request: Request, call_next):  # type: ignore[no-untyped-def]
        """KOReader sends HEAD before every GET. Answer it for read-only pages, saving a
        round trip, but never for links that act (borrow, confirm): those stay 405."""
        path = request.url.path
        if request.method != "HEAD" or path.startswith("/opds/book/") or path.endswith("/yes"):
            return await call_next(request)
        request.scope["method"] = "GET"
        r = await call_next(request)
        return Response(b"", status_code=r.status_code, headers=dict(r.headers))

    def have_ids() -> set[str]:
        return {ln.title_id for ln in shelf.loans()}

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"ok": "yes"}

    @app.get("/opds")
    def home() -> Response:
        feed = Feed("urn:kidshelf:root", "Library", "/opds")
        feed.add(Entry("urn:kidshelf:mine", "My books",
                       "Books you've borrowed, and your waiting list.").nav("/opds/mine"))
        for key, label in SHELVES.items():
            feed.add(Entry(f"urn:kidshelf:shelf:{key}", label).nav(f"/opds/shelf/{key}"))
        feed.add(Entry("urn:kidshelf:help", "How to search",
                       "Tap the magnifying glass at the top to search for a book or author."
                       ).nav("/opds/help"))
        return atom(feed)

    @app.get("/opds/help")
    def help_page() -> Response:
        return atom(message_feed(
            "/opds/help", "How to search",
            "Tap the magnifying glass at the top, type a title, series or author, and tap Search.",
            HOME_BACK,
        ))

    @app.get("/opds/opensearch.xml")
    def opensearch() -> Response:
        return Response(OPENSEARCH, media_type="application/opensearchdescription+xml")

    def book_feed(self_href: str, title: str, books: list[Book], next_href: str | None,
                  empty: str) -> Response:
        feed = Feed(f"urn:kidshelf:{self_href}", title, self_href, kind="acquisition",
                    next_href=next_href)
        have, left = have_ids(), shelf.loans_left()
        for b in books:
            feed.add(book_entry(b, have=have, loans_left=left))
        if not books:
            feed.add(Entry("urn:kidshelf:empty", empty).nav("/opds"))
        return atom(feed)

    @app.get("/opds/search")
    def search(q: str = "", page: int = 1) -> Response:
        q = q.strip()
        if not q:
            return atom(message_feed("/opds/search", "Search", "Type something to search for.", HOME_BACK))
        result = catalog.search(q, page)
        nxt = f"/opds/search?q={quote(q)}&page={page + 1}" if result.has_more else None
        return book_feed(f"/opds/search?q={quote(q)}&page={page}", f"Search: {q}",
                         result.books, nxt, f'Nothing found for "{q}". Tap to go back.')

    @app.get("/opds/shelf/{name}")
    def browse(name: str, page: int = 1) -> Response:
        if name not in SHELVES:
            return PlainTextResponse("No such shelf", status_code=404)
        result = catalog.browse(name, page)
        nxt = f"/opds/shelf/{name}?page={page + 1}" if result.has_more else None
        return book_feed(f"/opds/shelf/{name}?page={page}", SHELVES[name], result.books, nxt,
                         "Nothing here right now. Tap to go back.")

    @app.get("/opds/mine")
    def mine() -> Response:
        feed = Feed("urn:kidshelf:mine", "My books", "/opds/mine", kind="acquisition")
        loans, holds = shelf.loans(), shelf.holds()
        for ln in loans:
            content = f"Due back {ln.due}." + ("" if ln.readable else " (Can't be opened on this Kindle.)")
            e = Entry(f"urn:kidshelf:loan:{ln.card_id}:{ln.title_id}", ln.title, content,
                      ln.author or None).cover(ln.cover_url)
            if ln.readable:
                e.acsm(f"/opds/book/{ln.title_id}.acsm", "Open")
            feed.add(e)
        for h in holds:
            if h.ready:
                status = "Ready! It will appear in your books soon."
            elif h.position:
                status = f"Waiting list: number {h.position}" + (
                    f", about {h.wait_days} days." if h.wait_days else ".")
            elif h.wait_days:
                status = f"On the waiting list, about {h.wait_days} days."
            else:
                status = "On the waiting list."
            feed.add(Entry(f"urn:kidshelf:hold:{h.card_id}:{h.title_id}", f"{h.title} (waiting)",
                           status, h.author or None).cover(h.cover_url))
        if loans:
            feed.add(Entry("urn:kidshelf:return", "Return a book").nav("/opds/return"))
        if holds:
            feed.add(Entry("urn:kidshelf:cancel", "Leave a waiting list").nav("/opds/cancel"))
        if not loans and not holds:
            feed.add(Entry("urn:kidshelf:none", "No books yet. Tap to find some!").nav("/opds"))
        left = shelf.loans_left()
        feed.title = f"My books ({left} more allowed)"
        return atom(feed)

    @app.get("/opds/book/{title_id}.acsm")
    def get_book(title_id: str) -> Response:
        try:
            filename, data = shelf.get_acsm(title_id)
        except ShelfError as e:
            return PlainTextResponse(str(e), status_code=409)
        except LibraryError as e:
            log.exception("borrow failed")
            return PlainTextResponse(f"The library said no: {e}", status_code=502)
        return Response(
            data,
            media_type="application/vnd.adobe.adept+xml",
            headers={"Content-Disposition": f'attachment; filename="{filename}"',
                     "Cache-Control": "no-store"},
        )

    # --- confirm-step actions ---------------------------------------------------

    def act(self_href: str, title: str, fn, back=None) -> Response:  # type: ignore[no-untyped-def]
        try:
            msg = fn()
        except ShelfError as e:
            msg = str(e)
        except LibraryError as e:
            log.exception("action failed")
            msg = f"Something went wrong at the library. ({e.status})"
        return atom(message_feed(self_href, title, msg,
                                 back or [("My books", "/opds/mine")] + HOME_BACK))

    @app.get("/opds/hold/{title_id}")
    def hold_confirm(title_id: str) -> Response:
        return atom(message_feed(
            f"/opds/hold/{title_id}", "Waiting list",
            "This book is borrowed by someone else right now. "
            "Join the waiting list? It'll show up in My books when it's your turn.",
            [("Yes, join the waiting list", f"/opds/hold/{title_id}/yes"), ("No, go back", "/opds")],
        ))

    @app.get("/opds/hold/{title_id}/yes")
    def hold_yes(title_id: str) -> Response:
        return act(f"/opds/hold/{title_id}/yes", "Waiting list", lambda: shelf.place_hold(title_id))

    @app.get("/opds/return")
    def return_list() -> Response:
        feed = Feed("urn:kidshelf:return", "Return which book?", "/opds/return")
        for ln in shelf.loans():
            feed.add(Entry(f"urn:kidshelf:ret:{ln.card_id}:{ln.title_id}", ln.title,
                           f"Due back {ln.due}.").nav(f"/opds/return/{ln.card_id}/{ln.title_id}"))
        feed.add(Entry("urn:kidshelf:back", "Never mind").nav("/opds/mine"))
        return atom(feed)

    @app.get("/opds/return/{card_id}/{title_id}")
    def return_confirm(card_id: str, title_id: str) -> Response:
        title = next((ln.title for ln in shelf.loans() if ln.title_id == title_id), "this book")
        return atom(message_feed(
            f"/opds/return/{card_id}/{title_id}", "Return a book",
            f"Return {title}? You won't be able to read it any more.",
            [("Yes, return it", f"/opds/return/{card_id}/{title_id}/yes"), ("No, keep it", "/opds/mine")],
        ))

    @app.get("/opds/return/{card_id}/{title_id}/yes")
    def return_yes(card_id: str, title_id: str) -> Response:
        return act(f"/opds/return/{card_id}/{title_id}/yes", "Returned",
                   lambda: shelf.return_loan(card_id, title_id))

    @app.get("/opds/cancel")
    def cancel_list() -> Response:
        feed = Feed("urn:kidshelf:cancel", "Leave which waiting list?", "/opds/cancel")
        for h in shelf.holds():
            feed.add(Entry(f"urn:kidshelf:can:{h.card_id}:{h.title_id}", h.title)
                     .nav(f"/opds/cancel/{h.card_id}/{h.title_id}"))
        feed.add(Entry("urn:kidshelf:back", "Never mind").nav("/opds/mine"))
        return atom(feed)

    @app.get("/opds/cancel/{card_id}/{title_id}")
    def cancel_confirm(card_id: str, title_id: str) -> Response:
        title = next((h.title for h in shelf.holds() if h.title_id == title_id), "this book")
        return atom(message_feed(
            f"/opds/cancel/{card_id}/{title_id}", "Leave waiting list",
            f"Stop waiting for {title}?",
            [("Yes, stop waiting", f"/opds/cancel/{card_id}/{title_id}/yes"), ("No, keep waiting", "/opds/mine")],
        ))

    @app.get("/opds/cancel/{card_id}/{title_id}/yes")
    def cancel_yes(card_id: str, title_id: str) -> Response:
        return act(f"/opds/cancel/{card_id}/{title_id}/yes", "Waiting list",
                   lambda: shelf.cancel_hold(card_id, title_id))

    return app
