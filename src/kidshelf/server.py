"""HTTP server: the OPDS catalog KOReader browses.

  /opds                      home
  /opds/search?q=            search (also via OpenSearch)
  /opds/shelf/<name>         ready-to-borrow shelves
  /opds/mine                 his books and waiting list
  /opds/book/<id>.acsm       borrow (if needed) and download
  /opds/hold/<id>[/yes]      join the waiting list (confirm step)
  /opds/return/<card>/<id>[/yes]
  /opds/cancel/<card>/<id>[/yes]
  /opds/ask/<id>[/yes]       ask a grown-up for a manual-delivery book (manual.py)
  /deliver/<token>           grown-ups: send an .acsm (the token is the password)
"""

from __future__ import annotations

import base64
import html
import logging
import secrets
from urllib.parse import quote

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse, Response

from .catalog import Book, Catalog, Page
from .config import Config
from .errors import LibraryError
from .manual import DeliveryError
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


def book_entry(book: Book, *, have: set[str], loans_left: int, manual: bool = False,
               asked: frozenset[str] = frozenset()) -> Entry:
    t = book.title
    lines = []
    if t.id in have:
        lines.append("You have this book.")
    elif manual:
        if t.id in asked:
            lines.append("You asked a grown-up for this one.")
        elif book.available:
            lines.append("A grown-up can get this for you. Tap to ask.")
        else:
            wait = f" (about {book.wait_days} days)" if book.wait_days else ""
            lines.append(f"Waiting list{wait}. Tap to ask a grown-up.")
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
    elif manual:
        if t.id not in asked:
            e.nav(f"/opds/ask/{t.id}")
    elif book.available:
        if loans_left > 0:
            e.acsm(f"/opds/book/{t.id}.acsm", "Borrow")
    else:
        e.nav(f"/opds/hold/{t.id}")
    return e


def create_app(config: Config, shelf: Shelf, catalog: Catalog) -> FastAPI:
    app = FastAPI(title="kidshelf", docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def head_without_work(request: Request, call_next):  # type: ignore[no-untyped-def]
        """KOReader sends HEAD before every GET, only to look for Last-Modified (we never
        send it). Answer straight away: building the page would mean searching every
        library twice. Links that act (borrow, confirm) stay 405."""
        path = request.url.path
        if (request.method != "HEAD" or not path.startswith("/opds")
                or path.startswith("/opds/book/") or path.endswith("/yes")):
            return await call_next(request)
        return Response(b"", media_type=ATOM_XML, headers={"Cache-Control": "no-store"})

    if config.server.username and config.server.password:
        expected = "Basic " + base64.b64encode(
            f"{config.server.username}:{config.server.password}".encode()
        ).decode()

        @app.middleware("http")
        async def basic_auth(request: Request, call_next):  # type: ignore[no-untyped-def]
            # /deliver pages carry their own secret, so parents' phones need no password.
            path = request.url.path
            if path == "/healthz" or path.startswith("/deliver/") or secrets.compare_digest(
                request.headers.get("authorization", ""), expected
            ):
                return await call_next(request)
            return Response(status_code=401, headers={"WWW-Authenticate": 'Basic realm="kidshelf"'})

    manual = shelf.manual

    if manual:
        @app.middleware("http")
        async def learn_address(request: Request, call_next):  # type: ignore[no-untyped-def]
            """Links in notifications use the address the Kindle reached us at."""
            if request.url.path.startswith("/opds"):
                manual.links.learn(str(request.base_url))
            return await call_next(request)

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

    def book_feed(self_href: str, title: str, result: Page, next_href: str | None,
                  empty: str) -> Response:
        books = result.books
        feed = Feed(f"urn:kidshelf:{self_href}", title, self_href, kind="acquisition",
                    next_href=next_href)
        # Last known loans: a page of results must never wait for a library sign-in.
        loans = shelf.known_loans()
        have, left = {ln.title_id for ln in loans}, max(0, shelf.rules.max_loans - len(loans))
        asked = frozenset(h.title_id for h in manual.all_holds()) if manual else frozenset()
        for b in books:
            feed.add(book_entry(b, have=have, loans_left=left, manual=shelf.is_manual(b.id),
                                asked=asked))
        if result.missed:
            feed.add(Entry("urn:kidshelf:retry",
                           "Some books are still coming. Tap to look again." if books else
                           "The library is slow today. Tap to try again.").nav(self_href))
        elif not books:
            feed.add(Entry("urn:kidshelf:empty", empty).nav("/opds"))
        return atom(feed)

    @app.get("/opds/search")
    def search(q: str = "", page: int = 1) -> Response:
        q = q.strip()
        if not q:
            return atom(message_feed("/opds/search", "Search", "Type something to search for.", HOME_BACK))
        shelf.known_loans()  # starts a refresh, so it runs alongside the search
        result = catalog.search(q, page)
        nxt = f"/opds/search?q={quote(q)}&page={page + 1}" if result.has_more else None
        return book_feed(f"/opds/search?q={quote(q)}&page={page}", f"Search: {q}",
                         result, nxt, f'Nothing found for "{q}". Tap to go back.')

    @app.get("/opds/shelf/{name}")
    def browse(name: str, page: int = 1) -> Response:
        if name not in SHELVES:
            return PlainTextResponse("No such shelf", status_code=404)
        shelf.known_loans()  # starts a refresh, so it runs alongside the search
        result = catalog.browse(name, page)
        nxt = f"/opds/shelf/{name}?page={page + 1}" if result.has_more else None
        return book_feed(f"/opds/shelf/{name}?page={page}", SHELVES[name], result, nxt,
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
            if h.note:
                status = h.note
            elif h.ready:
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

    @app.get("/opds/ask/{title_id}")
    def ask_confirm(title_id: str) -> Response:
        return atom(message_feed(
            f"/opds/ask/{title_id}", "Ask a grown-up",
            "A grown-up gets this book for you. Send them a message asking for it? "
            "It'll show up in My books when they send it.",
            [("Yes, ask for it", f"/opds/ask/{title_id}/yes"), ("No, go back", "/opds")],
        ))

    @app.get("/opds/ask/{title_id}/yes")
    def ask_yes(title_id: str) -> Response:
        return act(f"/opds/ask/{title_id}/yes", "Asked a grown-up",
                   lambda: shelf.place_hold(title_id))

    # --- grown-ups: send an .acsm --------------------------------------------------

    def check_token(token: str) -> None:
        if not manual or not secrets.compare_digest(token.encode(), manual.token.encode()):
            raise _NotFound()

    @app.exception_handler(_NotFound)
    def not_found(request: Request, exc: _NotFound) -> Response:
        return PlainTextResponse("Not found", status_code=404)

    @app.get("/deliver/{token}")
    def deliver_page(token: str, r: str | None = None) -> Response:
        check_token(token)
        assert manual
        return HTMLResponse(deliver_html(manual, token, highlight=r),
                            headers={"Cache-Control": "no-store"})

    @app.post("/deliver/{token}")
    async def deliver_upload(token: str, file: UploadFile = File(...), r: str = Form(""),
                             due: str = Form("")) -> Response:
        check_token(token)
        assert manual
        data = await file.read(MAX_UPLOAD + 1)
        try:
            if len(data) > MAX_UPLOAD:
                raise DeliveryError("That file is too big to be an .acsm.")
            d = manual.deliver(data, request_id=r or None, due=due or None, source="upload",
                               filename=file.filename)
        except (DeliveryError, ValueError) as e:
            body = f"<p class=err>{html.escape(str(e))}</p>"
            return HTMLResponse(page("Couldn't send that", body, back=f"/deliver/{token}"),
                                status_code=400)
        extra = "" if d.requested else " (it didn't match a request, so it's added as a new book)"
        body = (f"<p><b>{html.escape(d.item['title'])}</b> is on his shelf{extra}. "
                f"Due back {html.escape(d.item['due'])}.</p>"
                "<p>He'll find it in <i>My books</i> on the Kindle. Open it within a few hours: "
                ".acsm files expire.</p>")
        return HTMLResponse(page("Sent!", body, back=f"/deliver/{token}"))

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


# --- the grown-ups' upload page (plain HTML, for phones) -------------------------------

MAX_UPLOAD = 256 * 1024


class _NotFound(Exception):
    pass


STYLE = """
body{font:16px/1.4 system-ui,sans-serif;max-width:34em;margin:1em auto;padding:0 1em;color:#222}
h1{font-size:1.4em} .req{border:1px solid #ccc;border-radius:8px;padding:.8em;margin:.8em 0}
.hl{border-color:#c33;border-width:2px} .muted{color:#666;font-size:.9em} .err{color:#b00}
button{font-size:1em;padding:.4em 1em;margin-top:.4em} input[type=file]{margin:.4em 0;max-width:100%}
"""


def page(title: str, body: str, back: str | None = None) -> str:
    link = f'<p><a href="{html.escape(back)}">Back</a></p>' if back else ""
    return (f"<!doctype html><html><head><meta charset=utf-8>"
            f'<meta name=viewport content="width=device-width,initial-scale=1">'
            f"<title>{html.escape(title)}</title><style>{STYLE}</style></head>"
            f"<body><h1>{html.escape(title)}</h1>{body}{link}</body></html>")


def _upload_form(token: str, request_id: str = "", label: str = "Send") -> str:
    return (f'<form method=post action="/deliver/{html.escape(token)}" enctype="multipart/form-data">'
            f'<input type=hidden name=r value="{html.escape(request_id)}">'
            f'<input type=file name=file accept=".acsm,application/vnd.adobe.adept+xml" required><br>'
            f'<span class=muted>Due back (optional):</span> <input type=date name=due><br>'
            f"<button>{html.escape(label)}</button></form>")


def deliver_html(manual, token: str, highlight: str | None = None) -> str:  # type: ignore[no-untyped-def]
    parts = ["<p>Borrow the book in the library app, download its <b>.acsm</b> file, "
             "and send it here. It goes straight to his shelf.</p>"]
    pending = manual.pending()
    if pending:
        parts.append("<h2>He's asked for</h2>")
    for item in pending:
        svc = manual.services.get(item.get("service", ""))
        links = ""
        if svc and item.get("library_key"):
            lib = svc.library(item["library_key"])
            links = " ".join(f'<a href="{html.escape(link.url)}">{html.escape(link.label)}</a>'
                             for link in svc.title_links(lib, item["title_id"]))
        status = ("Needs sending again (the last copy expired)" if item.get("resend") else
                  "Available now" if item.get("available") else "Waiting list")
        hl = " hl" if item["id"] == highlight else ""
        parts.append(
            f'<div class="req{hl}"><b>{html.escape(item["title"])}</b>'
            f'<div class=muted>{html.escape(status)} at {html.escape(item.get("library", ""))}, '
            f'on {html.escape(item.get("card_label", ""))}. {links}</div>'
            + (f"<p class=muted>{html.escape(svc.how_to)}</p>" if svc else "")
            + _upload_form(token, item["id"]) + "</div>")
    parts.append("<h2>Send another book</h2><div class=req>"
                 "<p class=muted>Matched to a request by title, or added as a new book.</p>"
                 + _upload_form(token) + "</div>")
    return page("Send a book to the Kindle", "".join(parts))
