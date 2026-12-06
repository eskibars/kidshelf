"""Manual delivery, for services kidshelf can't borrow from itself (Libby).

  1. He taps "Ask a grown-up" on a book. That's a request. The card's contact gets a
     message (notify.py) with a link to the book at the library, and a link to send it.
  2. The grown-up borrows it in the real app, downloads the .acsm (Libby: Read With...
     > Other Options > EPUB) and sends it to kidshelf through any intake: the upload
     page, a watched folder (intake.py)... All intakes call ManualProvider.deliver().
  3. It's on his shelf in "My books" for the card's lending_days.

Returning a book asks the grown-up to return it in the app; leaving the list tells
them never mind. To support another service, write a Service like LibbyService.
"""

from __future__ import annotations

import logging
import re
import secrets
import threading
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from .config import CardConfig, Config
from .errors import NoCardAvailable, Refused
from .model import Hold, Library, Loan
from .notify import Link, Message, Notifier
from .overdrive import Title

log = logging.getLogger(__name__)

DELIVERED_PREFIX = "dl-"  # title ids for books a grown-up sent without a request
SENT_CARD_ID = "m-sent"
MAX_ACSM_BYTES = 256 * 1024
OPEN_STATES = ("requested", "delivered")


class DeliveryError(ValueError):
    """An upload kidshelf can't use, said plainly for the grown-up."""


# --- .acsm files -----------------------------------------------------------------

@dataclass
class AcsmInfo:
    title: str
    author: str
    expires: datetime | None  # fulfil before this; Libby's are good for a few hours
    resource: str


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_acsm(data: bytes) -> AcsmInfo:
    if len(data) > MAX_ACSM_BYTES:
        raise DeliveryError("That file is too big to be an .acsm.")
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        raise DeliveryError("That isn't an .acsm file (it isn't XML).")
    if _local(root.tag) != "fulfillmentToken":
        raise DeliveryError("That isn't an .acsm file (no fulfillmentToken).")
    found: dict[str, str] = {}
    for el in root.iter():
        name = _local(el.tag)
        if name in ("title", "creator", "expiration", "resource") and name not in found:
            found[name] = (el.text or "").strip()
    expires = None
    if found.get("expiration"):
        try:
            expires = datetime.fromisoformat(found["expiration"].replace("Z", "+00:00"))
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return AcsmInfo(found.get("title", ""), found.get("creator", ""), expires,
                    found.get("resource", ""))


LIBBY_FILENAME = re.compile(r"_(\d+)(?:\s*\(\d+\))?\.acsm$", re.I)  # "GameOn_1113161.acsm"


def title_id_from_filename(name: str | None) -> str | None:
    m = LIBBY_FILENAME.search(name or "")
    return m.group(1) if m else None


def _words(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def same_title(a: str, b: str) -> bool:
    """'Game On!' matches 'Big Nate: Game On!'; empty never matches."""
    a, b = _words(a), _words(b)
    return bool(a and b) and (a in b or b in a)


# --- services ----------------------------------------------------------------------

@dataclass
class Availability:
    owned: bool
    available: bool
    wait_days: int | None = None
    holdable: bool = True


class Service(Protocol):
    """What manual delivery needs to know about one lending service."""

    name: str  # provider name in config ("libby")
    app: str  # what the grown-up opens ("Libby")
    how_to: str  # how to get the .acsm out of the app

    def owns(self, title_id: str) -> bool: ...
    def library(self, key: str) -> Library: ...
    def availability(self, lib: Library, title_id: str) -> Availability | None: ...
    def title_info(self, lib: Library, title_id: str) -> Title | None: ...
    def title_links(self, lib: Library, title_id: str) -> list[Link]: ...
    def return_links(self, lib: Library) -> list[Link]: ...


class LibbyService:
    """Libby via OverDrive's public catalog API (no account calls)."""

    name = "libby"
    app = "Libby"
    how_to = ("Borrow it in Libby (or place a hold), then: Shelf > Manage Loan > Read With... "
              "> Other Options > EPUB. That downloads an .acsm file. Send it with the link below.")

    def __init__(self, overdrive: Any) -> None:
        self.od = overdrive
        self._libs: dict[str, Library] = {}
        self._lock = threading.Lock()

    def owns(self, title_id: str) -> bool:
        return not title_id.startswith("bb-")

    def library(self, key: str) -> Library:
        with self._lock:
            if key not in self._libs:
                info = self.od.library(key)
                self._libs[key] = Library(key=info.get("preferredKey") or key,
                                          website_id=int(info["websiteId"]),
                                          name=info.get("name") or key, provider="libby")
            return self._libs[key]

    def availability(self, lib: Library, title_id: str) -> Availability | None:
        a = self.od.availability(lib.key, title_id)
        if not a:
            return None
        return Availability(owned=bool(a.get("isOwned", True)), available=bool(a.get("isAvailable")),
                            wait_days=a.get("estimatedWaitDays"),
                            holdable=bool(a.get("isHoldable", True)))

    def title_info(self, lib: Library, title_id: str) -> Title | None:
        return self.od.media(lib.key, title_id)

    def title_links(self, lib: Library, title_id: str) -> list[Link]:
        return [Link(f"Open at {lib.name}", f"https://{lib.key}.overdrive.com/media/{title_id}")]

    def return_links(self, lib: Library) -> list[Link]:
        return [Link("Libby shelf", "https://libbyapp.com/shelf/loans/default")]


# --- links back to kidshelf -------------------------------------------------------

class Links:
    """Absolute URLs for notifications. Uses [server] public_url, or else whatever
    address the Kindle reached kidshelf at (a phone on the same network can too)."""

    def __init__(self, public_url: str | None) -> None:
        self.fixed = bool(public_url)
        self.base = (public_url or "").rstrip("/") or None

    def learn(self, base_url: str) -> None:
        if not self.fixed:
            self.base = base_url.rstrip("/")

    def url(self, path: str) -> str | None:
        return f"{self.base}{path}" if self.base else None


# --- the provider -------------------------------------------------------------------

def card_id_for(card: CardConfig) -> str:
    return "m-" + (re.sub(r"[^a-z0-9]+", "-", card.label.lower()).strip("-") or "card")


def _now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class Delivered:
    item: dict[str, Any]
    requested: bool  # matched a request (False: a grown-up sent it unasked)


class ManualProvider:
    """Every manual card, on every service, behind the Provider interface."""

    name = "manual"
    manual = True

    def __init__(self, config: Config, state: Any, notifier: Notifier,
                 services: dict[str, Service], links: Links, files: Path,
                 now: Callable[[], datetime] = _now) -> None:
        self.config = config
        self.state = state
        self.notifier = notifier
        self.services = services
        self.links = links
        self.files = files
        self.now = now
        self.cards = [c for c in config.manual_cards() if c.provider in services]
        self.by_id = {card_id_for(c): c for c in self.cards}
        with state.lock:
            if not state.manual.get("token"):
                state.manual["token"] = secrets.token_urlsafe(18)
                state.save()

    # --- store -------------------------------------------------------------------

    @property
    def token(self) -> str:
        return str(self.state.manual["token"])

    @property
    def items(self) -> dict[str, dict[str, Any]]:
        return self.state.manual["items"]

    def _save(self) -> None:
        self.state.save()

    def _file(self, item_id: str) -> Path:
        return self.files / f"{item_id}.acsm"

    def _card(self, item: dict[str, Any]) -> CardConfig | None:
        return self.by_id.get(item.get("card_id", ""))

    def _service(self, item: dict[str, Any]) -> Service | None:
        return self.services.get(item.get("service", ""))

    def _expire_old(self) -> None:
        today = self.now().date().isoformat()
        with self.state.lock:
            changed = False
            for item in self.items.values():
                if item["status"] == "delivered" and item.get("due") and item["due"] < today:
                    item["status"] = "ended"
                    self._file(item["id"]).unlink(missing_ok=True)
                    changed = True
            if changed:
                self._save()

    def pending(self) -> list[dict[str, Any]]:
        """Requests waiting for a grown-up, oldest first."""
        return sorted((i for i in self.items.values() if i["status"] == "requested"),
                      key=lambda i: i["requested_at"])

    def _open_item(self, title_id: str, status: str) -> dict[str, Any] | None:
        for item in self.items.values():
            if item["title_id"] == title_id and item["status"] == status:
                return item
        return None

    # --- Provider: views -----------------------------------------------------------

    def owns(self, title_id: str) -> bool:
        return title_id.startswith(DELIVERED_PREFIX) or any(
            s.owns(title_id) for s in self.services.values())

    def _loan(self, item: dict[str, Any]) -> Loan:
        return Loan(card_id=item["card_id"], title_id=item["title_id"], title=item["title"],
                    author=item.get("author", ""), cover_url=item.get("cover_url"),
                    due=item.get("due", ""), card_label=item.get("card_label", ""),
                    readable=True, kid_card=True, library=item.get("library", ""),
                    ref=item["id"])

    def _hold(self, item: dict[str, Any]) -> Hold:
        if item.get("resend"):
            note = "A grown-up needs to send it again. It'll be back in My books soon."
        elif item.get("available"):
            note = "Asked a grown-up. It'll show up in My books when they send it."
        else:
            wait = f" (about {item['wait_days']} days)" if item.get("wait_days") else ""
            note = f"Asked a grown-up to get on the waiting list{wait}."
        return Hold(card_id=item["card_id"], title_id=item["title_id"], title=item["title"],
                    author=item.get("author", ""), cover_url=item.get("cover_url"),
                    card_label=item.get("card_label", ""), position=None,
                    wait_days=item.get("wait_days"), ready=False, kid_card=True,
                    library=item.get("library", ""), ref=item["id"], note=note)

    def all_loans(self) -> list[Loan]:
        self._expire_old()
        return [self._loan(i) for i in self.items.values() if i["status"] == "delivered"]

    def all_holds(self) -> list[Hold]:
        holds = [self._hold(i) for i in self.pending()]
        live = {f"{h.card_id}:{h.title_id}" for h in holds}
        self.state.prune("holds", live, owns=lambda k: k.startswith("m-"))
        return holds

    def find_loan(self, title_id: str) -> Loan | None:
        self._expire_old()
        item = self._open_item(title_id, "delivered")
        return self._loan(item) if item else None

    def find_hold(self, title_id: str) -> Hold | None:
        item = self._open_item(title_id, "requested")
        return self._hold(item) if item else None

    # --- Provider: actions -----------------------------------------------------------

    def borrow(self, title_id: str) -> Loan:
        raise Refused('A grown-up gets this one for you. Tap the book and choose "Ask a grown-up".')

    def acsm(self, loan: Loan) -> bytes:
        item = self.items.get(str(loan.ref))
        path = self._file(str(loan.ref))
        if not item or not path.exists():
            raise Refused("This book's file is missing. Ask a grown-up to send it again.")
        expires = item.get("expires")
        if expires and datetime.fromisoformat(expires) < self.now():
            self._ask_resend(item)
            raise Refused("This copy ran out before you opened it. "
                          "I've asked a grown-up to send it again.")
        with self.state.lock:
            item.setdefault("opened_at", self.now().isoformat(timespec="seconds"))
            self._save()
        return path.read_bytes()

    def _choose(self, title_id: str) -> tuple[CardConfig, Service, Library, Availability]:
        best: tuple[CardConfig, Service, Library, Availability] | None = None
        checked: dict[tuple[str, str], Availability | None] = {}
        for card in self.cards:
            svc = self.services[card.provider]
            if not svc.owns(title_id):
                continue
            lib = svc.library(card.library)
            key = (svc.name, lib.key)
            if key not in checked:
                checked[key] = svc.availability(lib, title_id)
            a = checked[key]
            if not a or not a.owned:
                continue
            if a.available:
                return card, svc, lib, a  # cards are in kid-first, priority order
            if a.holdable and (best is None or (a.wait_days or 9999) < (best[3].wait_days or 9999)):
                best = (card, svc, lib, a)
        if best is None:
            raise NoCardAvailable(f"no manual card's library has {title_id}")
        return best

    def place_hold(self, title_id: str) -> tuple[Hold, int | None]:
        card, svc, lib, avail = self._choose(title_id)
        info = svc.title_info(lib, title_id)
        item_id = "r-" + secrets.token_hex(4)
        item = {
            "id": item_id, "status": "requested", "service": svc.name,
            "card_id": card_id_for(card), "card_label": card.label, "title_id": title_id,
            "title": info.title if info else f"Book {title_id}",
            "author": info.author if info else "", "cover_url": info.cover_url if info else None,
            "library_key": lib.key, "library": lib.name, "available": avail.available,
            "wait_days": None if avail.available else avail.wait_days,
            "requested_at": self.now().isoformat(timespec="seconds"),
        }
        with self.state.lock:
            self.items[item_id] = item
            self._save()
        where = (f"Available now at {lib.name}" if avail.available else
                 f"On the waiting list at {lib.name}"
                 + (f" (about {avail.wait_days} days)" if avail.wait_days else ""))
        self._tell(card, Message(
            f"Book request: {item['title']}",
            f"{where}, on {card.label}.\n{svc.how_to}",
            tuple(svc.title_links(lib, title_id)) + self._send_link(item_id),
        ))
        return self._hold(item), item["wait_days"]

    def hold_message(self, hold: Hold, wait: int | None) -> str:
        return (f"I've asked a grown-up for {hold.title}. "
                "It'll show up in My books when they send it.")

    def return_loan(self, loan: Loan) -> None:
        item = self.items.get(str(loan.ref))
        if not item:
            raise Refused("That book isn't on your shelf.")
        with self.state.lock:
            item["status"] = "returned"
            item["returned_at"] = self.now().isoformat(timespec="seconds")
            self._file(item["id"]).unlink(missing_ok=True)
            self._save()
        svc, card = self._service(item), self._card(item)
        links = tuple(svc.return_links(svc.library(item["library_key"]))) \
            if svc and item.get("library_key") else ()
        app = svc.app if svc else "the library app"
        self._tell(card, Message(f"Please return: {item['title']}",
                                 f"He's finished with it. Return it in {app} so it stops "
                                 "using up a loan.", links))

    def cancel_hold(self, hold: Hold) -> None:
        item = self.items.get(str(hold.ref))
        if not item:
            raise Refused("You're not waiting for that book.")
        with self.state.lock:
            item["status"] = "cancelled"
            self._save()
        self._tell(self._card(item), Message(
            f"Never mind: {item['title']}",
            "He doesn't want this one any more. If you already borrowed or held it, "
            "you can return or cancel it."))

    def invalidate(self) -> None:
        pass

    # --- delivery (every intake ends up here) -------------------------------------------

    def deliver(self, data: bytes, *, request_id: str | None = None, due: str | None = None,
                source: str = "upload", filename: str | None = None) -> Delivered:
        """Put an .acsm on his shelf: for `request_id`, else the request whose title id
        is in the file name (Libby: "GameOn_1113161.acsm"), else one with the same
        title, else as a new book."""
        info = parse_acsm(data)
        if due:
            try:
                date.fromisoformat(due)
            except ValueError:
                raise DeliveryError(f"{due!r} isn't a date (use YYYY-MM-DD).")
        with self.state.lock:
            item, requested = self._match(info, request_id, title_id_from_filename(filename))
            card = self._card(item)
            now = self.now()
            item.update(
                status="delivered", resend=False, source=source,
                delivered_at=now.isoformat(timespec="seconds"),
                expires=info.expires.isoformat() if info.expires else None,
            )
            item.pop("opened_at", None)
            if due:
                item["due"] = date.fromisoformat(due).isoformat()
            elif not item.get("due") or item["due"] < now.date().isoformat():
                days = card.lending_days if card else 14
                item["due"] = (now.date() + timedelta(days=days)).isoformat()
            self.files.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = self._file(item["id"])
            path.write_bytes(data)
            path.chmod(0o600)
            self.state.data["holds"].pop(f"{item['card_id']}:{item['title_id']}", None)
            self._save()
        self.notifier.send(f"On his shelf: {item['title']}",
                           f"Delivered ({source}). Due back {item['due']}.")
        return Delivered(item, requested)

    def _match(self, info: AcsmInfo, request_id: str | None,
               title_id: str | None) -> tuple[dict[str, Any], bool]:
        if request_id:
            item = self.items.get(request_id)
            if not item or item["status"] not in OPEN_STATES:
                raise DeliveryError("That request isn't open any more.")
            return item, True
        waiting = [i for i in self.pending() if title_id and i["title_id"] == title_id] or \
                  [i for i in self.pending() if same_title(i["title"], info.title)]
        if waiting:
            return waiting[0], True
        # Sent without a request (or a title we couldn't match): still his.
        item_id = "r-" + secrets.token_hex(4)
        item = {
            "id": item_id, "status": "requested", "service": "", "card_id": SENT_CARD_ID,
            "card_label": "Sent by a grown-up", "title_id": DELIVERED_PREFIX + item_id[2:],
            "title": info.title or "A book from a grown-up", "author": info.author,
            "cover_url": None, "library": "", "available": True,
            "requested_at": self.now().isoformat(timespec="seconds"),
        }
        self.items[item_id] = item
        return item, False

    def _ask_resend(self, item: dict[str, Any]) -> None:
        with self.state.lock:
            if item.get("resend"):
                return  # already asked
            item["status"], item["resend"] = "requested", True
            self._file(item["id"]).unlink(missing_ok=True)
            self._save()
        svc = self._service(item)
        how = svc.how_to if svc else "Download the .acsm again and send it."
        self._tell(self._card(item), Message(
            f"Send again: {item['title']}",
            ".acsm files expire a few hours after download, and this one ran out "
            f"before he opened it. {how}",
            self._send_link(item["id"]),
        ))

    # --- helpers ---------------------------------------------------------------------

    def deliver_path(self, item_id: str | None = None) -> str:
        return f"/deliver/{self.token}" + (f"?r={item_id}" if item_id else "")

    def _send_link(self, item_id: str) -> tuple[Link, ...]:
        url = self.links.url(self.deliver_path(item_id))
        return (Link("Send it to his Kindle", url),) if url else ()

    def _tell(self, card: CardConfig | None, msg: Message) -> None:
        name = self.config.contact_for(card) if card else self.config.rules.notify
        if not self.notifier.tell(name, msg):
            log.warning("nobody to tell: %s", msg.title)
