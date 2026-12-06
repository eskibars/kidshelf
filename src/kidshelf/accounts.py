"""All configured Libby cards behind one interface.

Every [[libby.cards]] entry ends up on a single Libby identity, either by
pairing (`kidshelf pair <setup code>` copies your Libby account, cards and
all) or by PIN sign-in for cards with `card_number`. This module maps config
labels <-> Libby card ids, and decides which card to use for a borrow or a hold:

  - only cards at a library that owns the title,
  - for a borrow: the title must be available there and the card must have
    loan capacity; for a hold: the card must have hold capacity,
  - kid cards first, then `priority`, then label (CardConfig.sort_key);
    for holds, the shortest estimated wait wins.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

from .config import CardConfig, Config
from .errors import NoCardAvailable
from .libby import Libby, LibbyError, card_website_id, has_capacity
from .model import Library
from .overdrive import ADOBE_FORMATS, OverDrive

log = logging.getLogger(__name__)

SYNC_TTL = 30.0  # seconds to reuse a chip/sync result


@dataclass
class LinkedCard:
    config: CardConfig
    library: Library
    card: dict[str, Any]  # from chip/sync

    @property
    def card_id(self) -> str:
        return str(self.card["cardId"])


@dataclass
class LinkResult:
    label: str
    status: str  # "already linked" | "matched" | "linked" | "ambiguous" | "missing" | "error" | "captcha"
    detail: str = ""


class LibbyAccounts:
    def __init__(self, config: Config, libby: Libby, overdrive: OverDrive, state: Any) -> None:
        self.config = config
        self.libby = libby
        self.od = overdrive
        self.state = state
        self._libraries: dict[str, Library] = {}
        self._sync: dict[str, Any] | None = None
        self._sync_at = 0.0
        self._lock = threading.RLock()

    # --- libraries --------------------------------------------------------

    def library(self, key: str) -> Library:
        with self._lock:
            if key not in self._libraries:
                info = self.od.library(key)
                lib = Library(
                    key=info.get("preferredKey") or key,
                    website_id=int(info["websiteId"]),
                    name=info.get("name") or key,
                )
                self._libraries[key] = lib
            return self._libraries[key]

    def libraries(self) -> list[Library]:
        """Distinct libraries we hold an enabled card for, in card-priority order."""
        seen: dict[int, Library] = {}
        for c in self.config.cards_for("libby"):
            lib = self.library(c.library)
            seen.setdefault(lib.website_id, lib)
        return list(seen.values())

    # --- sync ---------------------------------------------------------------

    def sync(self, force: bool = False) -> dict[str, Any]:
        with self._lock:
            if force or self._sync is None or time.monotonic() - self._sync_at > SYNC_TTL:
                self._sync = self.libby.sync()
                self._sync_at = time.monotonic()
                self._reconcile_tracked(self._sync)
            return self._sync

    def invalidate(self) -> None:
        with self._lock:
            self._sync = None

    def _reconcile_tracked(self, sync: dict[str, Any]) -> None:
        loan_keys = {f"{ln['cardId']}:{ln['id']}" for ln in sync.get("loans", [])}
        hold_keys = {f"{h['cardId']}:{h['id']}" for h in sync.get("holds", [])}
        # Holds that turned into loans (Libby auto-borrow) become his loans.
        for key in list(self.state.tracked("holds")):
            if key in loan_keys:
                self.state.move_hold_to_loan(key)
        self.state.prune("loans", loan_keys, owns=is_libby_key)
        self.state.prune("holds", hold_keys, owns=is_libby_key)

    # --- linking ------------------------------------------------------------

    def resolve_ils(self, card: CardConfig, library: Library) -> str:
        if card.ils:
            return card.ils
        forms = [f for f in self.libby.auth_forms(library.website_id).get("forms", [])
                 if f.get("type") == "Local"]
        names = sorted({f["ilsName"] for f in forms})
        if len(names) == 1:
            return names[0]
        for candidate in (card.library, library.key):
            if candidate in names:
                return candidate
        raise LibbyError(
            f"{card.label}: {library.name} has several sign-in forms; set `ils` to one of {names}"
        )

    def link_all(self, relink: bool = False) -> list[LinkResult]:
        """Make sure every enabled Libby card in the config is on our identity.

        1. Match cards already on the identity (from pairing) to config labels.
        2. PIN sign-in for the rest that have a `card_number`.
        """
        results: dict[str, LinkResult] = {}
        if not relink:
            for r in self.match_existing():
                results[r.label] = r
        for card in self.config.cards_for("libby"):
            done = results.get(card.label)
            if done and done.status in ("already linked", "matched"):
                continue
            if not card.can_sign_in:
                if not done:
                    lib = self.library(card.library)
                    results[card.label] = LinkResult(
                        card.label, "missing",
                        f"no {lib.name} card on the Libby account. Add the card in your Libby app "
                        "and pair again, or give it card_number + pin.",
                    )
                continue
            try:
                results[card.label] = self.link_one(card, relink=relink)
            except LibbyError as e:
                status = "captcha" if type(e).__name__ == "CaptchaRequired" else "error"
                results[card.label] = LinkResult(card.label, status, str(e))
        self.invalidate()
        order = [c.label for c in self.config.cards_for("libby")]
        return sorted(results.values(), key=lambda r: order.index(r.label))

    def match_existing(self) -> list[LinkResult]:
        """Map config cards to cards already on the identity (e.g. after pairing).

        Matching is by library; where there are several cards at one library,
        by `card_name` (the card's name in Libby). Cards with a `card_number`
        and no `card_name` are left for PIN sign-in, so they're never guessed.
        """
        on_account = {str(c["cardId"]): c for c in self.sync(force=True).get("cards", [])}
        configured = self.config.cards_for("libby")
        mapping = self.state.libby_cards
        labels = {c.label for c in configured}
        claimed = {cid for lbl, cid in mapping.items() if lbl in labels and cid in on_account}
        results: list[LinkResult] = []

        pending: dict[int, list[CardConfig]] = {}
        for card in configured:
            cid = mapping.get(card.label)
            if cid in on_account:
                results.append(LinkResult(card.label, "already linked", f"card id {cid}"))
            elif card.card_name or not card.can_sign_in:
                pending.setdefault(self.library(card.library).website_id, []).append(card)

        def name(cid: str) -> str:
            return str(on_account[cid].get("cardName") or "").strip()

        def take(card: CardConfig, cid: str) -> None:
            self.state.set_libby_card(card.label, cid)
            claimed.add(cid)
            results.append(LinkResult(card.label, "matched", f"card id {cid} ({name(cid)!r})"))

        for wid, cards in pending.items():
            lib_name = self.library(cards[0].library).name
            free = [cid for cid, c in on_account.items()
                    if card_website_id(c) == wid and cid not in claimed]
            unnamed = []
            for card in cards:
                if not card.card_name:
                    unnamed.append(card)
                    continue
                hits = [cid for cid in free if name(cid).lower() == card.card_name.lower()]
                if len(hits) == 1:
                    take(card, hits[0])
                    free.remove(hits[0])
                elif not card.can_sign_in:
                    names = [name(cid) for cid in free]
                    results.append(LinkResult(
                        card.label, "missing" if not names else "ambiguous",
                        f"no {lib_name} card named {card.card_name!r} on the Libby account"
                        + (f"; cards there: {names}" if names else ""),
                    ))
            if len(unnamed) == 1 and len(free) == 1:
                take(unnamed[0], free[0])
            elif unnamed and len(free) > 1:
                names = [name(cid) for cid in free]
                for card in unnamed:
                    results.append(LinkResult(
                        card.label, "ambiguous",
                        f"{len(free)} {lib_name} cards on the Libby account {names}: "
                        "set card_name to say which",
                    ))
            elif len(unnamed) > 1:
                for card in unnamed:
                    results.append(LinkResult(
                        card.label, "ambiguous",
                        f"several config cards at {lib_name} without card_name: set card_name on each",
                    ))
        return results

    def link_one(self, card: CardConfig, relink: bool = False) -> LinkResult:
        lib = self.library(card.library)
        before = {str(c["cardId"]): c for c in self.sync(force=True).get("cards", [])}
        mapped = self.state.libby_cards.get(card.label)
        if mapped in before and not relink:
            return LinkResult(card.label, "already linked", f"card id {mapped}")

        ils = self.resolve_ils(card, lib)
        self.libby.link_card(lib.website_id, ils, card.card_number, card.pin)
        after = {str(c["cardId"]): c for c in self.sync(force=True).get("cards", [])}

        new_ids = [cid for cid in after if cid not in before]
        if len(new_ids) == 1:
            card_id = new_ids[0]
        else:
            # Already on the identity (e.g. re-verified): find an unclaimed card
            # at this library.
            claimed = {v for k, v in self.state.libby_cards.items() if k != card.label}
            same_lib = [cid for cid, c in after.items()
                        if card_website_id(c) == lib.website_id and cid not in claimed]
            if mapped in same_lib:
                card_id = mapped
            elif len(same_lib) == 1:
                card_id = same_lib[0]
            else:
                raise LibbyError(
                    f"{card.label}: signed in, but can't tell which Libby card it is "
                    f"(candidates {same_lib}). Remove extra cards in .state or relink one at a time."
                )
        self.state.set_libby_card(card.label, card_id)
        return LinkResult(card.label, "linked", f"card id {card_id} at {lib.name} (ils {ils})")

    # --- cards ---------------------------------------------------------------

    def linked_cards(self) -> list[LinkedCard]:
        """Enabled, configured cards that are present on the account, best first."""
        cards = {str(c["cardId"]): c for c in self.sync().get("cards", [])}
        mapping = self.state.libby_cards
        out = []
        for cfg in self.config.cards_for("libby"):
            cid = mapping.get(cfg.label)
            if cid and cid in cards:
                out.append(LinkedCard(cfg, self.library(cfg.library), cards[cid]))
        return out

    def card_by_id(self, card_id: str) -> LinkedCard | None:
        return next((c for c in self.linked_cards() if c.card_id == str(card_id)), None)

    def label_for(self, card_id: str) -> str:
        c = self.card_by_id(card_id)
        return c.config.label if c else f"card {card_id}"

    def find_loan(self, title_id: str) -> tuple[LinkedCard, dict[str, Any]] | None:
        mine = {c.card_id: c for c in self.linked_cards()}
        for loan in self.sync().get("loans", []):
            if str(loan.get("id")) == str(title_id) and str(loan.get("cardId")) in mine:
                return mine[str(loan["cardId"])], loan
        return None

    def find_hold(self, title_id: str) -> tuple[LinkedCard, dict[str, Any]] | None:
        mine = {c.card_id: c for c in self.linked_cards()}
        for hold in self.sync().get("holds", []):
            if str(hold.get("id")) == str(title_id) and str(hold.get("cardId")) in mine:
                return mine[str(hold["cardId"])], hold
        return None

    def choose_card(self, title_id: str, kind: str = "loan") -> tuple[LinkedCard, dict[str, Any]]:
        """Pick the card to borrow (kind="loan") or hold (kind="hold") a title on.

        Returns (card, availability at that card's library).
        """
        avail_cache: dict[int, dict[str, Any] | None] = {}
        candidates: list[tuple[LinkedCard, dict[str, Any]]] = []
        for card in self.linked_cards():
            wid = card.library.website_id
            if wid not in avail_cache:
                avail_cache[wid] = self.od.availability(card.library.key, title_id)
            avail = avail_cache[wid]
            if not avail or not avail.get("isOwned", True):
                continue
            if not has_capacity(card.card, kind):
                continue
            if kind == "loan" and not avail.get("isAvailable"):
                continue
            if kind == "hold" and (avail.get("isAvailable") or not avail.get("isHoldable", True)):
                continue
            candidates.append((card, avail))
        if not candidates:
            what = "borrow it now" if kind == "loan" else "place a hold"
            raise NoCardAvailable(f"No card can {what} for title {title_id}")
        if kind == "hold":
            candidates.sort(key=lambda ca: (ca[1].get("estimatedWaitDays") or 9999,
                                            ca[0].config.sort_key))
        return candidates[0]


def is_libby_key(key: str) -> bool:
    """Tracked "cardId:titleId" keys that belong to Libby (BorrowBox's start "bb-")."""
    return not key.startswith("bb-")


def adobe_format(formats: list[dict[str, Any]] | list[str]) -> str | None:
    """Pick the Adobe format to fulfill: a format already locked in, else EPUB, else PDF."""
    ids = [f if isinstance(f, str) else f.get("id") for f in formats]
    locked = [f.get("id") for f in formats if isinstance(f, dict) and f.get("isLockedIn")]
    if locked:
        return locked[0] if locked[0] in ADOBE_FORMATS else None
    return next((f for f in ADOBE_FORMATS if f in ids), None)
