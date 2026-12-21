"""kidshelf command line.

  kidshelf find-library "sandringham"   find a library's key for config.toml
  kidshelf pair                         shows a code to enter in your Libby
                                        (Menu > Copy To Another Device); copies
                                        the account, matches its cards to config
                                        labels, PIN-sign-in the rest
  kidshelf link                         re-run Libby matching / PIN sign-in, and
                                        sign in to every BorrowBox card
  kidshelf status                       cards, loans, holds
  kidshelf bb-fields                    BorrowBox: show the field names (not
                                        values) of your loans, to check parsing
  kidshelf serve                        run the OPDS server for KOReader
  kidshelf deliver-link                 the page where grown-ups send .acsm files
                                        (for manual cards; also linked from requests)
  kidshelf notify-test [contact]        send a test message to a contact
  kidshelf map "<label>" <card_id>      tie a label to a Libby card id by hand
"""

from __future__ import annotations

import argparse
import logging
import socket
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from .accounts import LibbyAccounts
from .bbprovider import BorrowBoxCards, BorrowBoxSource
from .catalog import Catalog, Source
from .config import Config, ConfigError, load
from .errors import LibraryError
from .libby import Libby, LibbyError
from .libbyprovider import LibbyProvider, OverDriveSource
from .manual import LibbyService, Links, ManualProvider
from .notify import Contact, Message, Notifier, make_channel
from .overdrive import OverDrive
from .service import Provider, Shelf
from .state import State

ROOT = Path(__file__).resolve().parents[2]


@dataclass
class App:
    config: Config
    state: State
    catalog: Catalog
    shelf: Shelf
    # Only set when config has cards for that provider:
    libby: Libby | None = None
    od: OverDrive | None = None
    accounts: LibbyAccounts | None = None
    borrowbox: BorrowBoxCards | None = None
    manual: ManualProvider | None = None

    def need_libby(self) -> tuple[Libby, LibbyAccounts]:
        if not (self.libby and self.accounts):
            sys.exit("No enabled [[libby.cards]] in config.")
        return self.libby, self.accounts


def make_notifier(config: Config) -> Notifier:
    contacts = {
        name: Contact(name, [make_channel(kind, value, config.smtp) for kind, value in c.channels])
        for name, c in config.contacts.items()
    }
    return Notifier(contacts, activity=config.rules.notify)


def build(config_path: Path, state_path: Path) -> App:
    config = load(config_path)
    state = State(state_path)
    notifier = make_notifier(config)
    providers: list[Provider] = []
    sources: list[Source] = []
    libby = od = accounts = borrowbox = manual = None

    if config.auto_cards("libby"):
        def save_identity(identity: str | None) -> None:
            state.libby_identity = identity

        libby = Libby(state.libby_identity, on_identity=save_identity)
        od = OverDrive()
        accounts = LibbyAccounts(config, libby, od, state)
        providers.append(LibbyProvider(accounts, libby))
        sources.append(OverDriveSource(od, accounts.libraries, config.rules))

    if config.auto_cards("borrowbox"):
        bb_source = BorrowBoxSource(config, config.rules)
        borrowbox = BorrowBoxCards(config, state, bb_source)
        providers.append(borrowbox)
        sources.append(bb_source)

    manual_cards = config.manual_cards()
    if manual_cards:
        od = od or OverDrive()
        libby_service = LibbyService(od)
        manual = ManualProvider(config, state, notifier, {"libby": libby_service},
                                Links(config.server.public_url), state_path.parent / "acsm")

        def manual_libraries() -> list:
            seen = {}
            for c in manual.cards:  # type: ignore[union-attr]
                lib = libby_service.library(c.library)
                seen.setdefault(lib.website_id, lib)
            return list(seen.values())

        providers.append(manual)
        sources.append(OverDriveSource(od, manual_libraries, config.rules))

    catalog = Catalog(sources, config.rules)
    shelf = Shelf(providers, config.rules, notifier, state)
    return App(config, state, catalog, shelf, libby, od, accounts, borrowbox, manual)


def cmd_find_library(args: argparse.Namespace) -> None:
    od = OverDrive()
    systems = od.locate(args.query)
    if not systems:
        print("Nothing found. Try a suburb or branch name.")
    for s in systems:
        try:
            lib = od.library(s["fulfillmentId"])
            key, status = lib.get("preferredKey"), lib.get("status")
        except Exception:  # noqa: BLE001
            key, status = s["fulfillmentId"], "?"
        print(f"{s['name']:<40} library = \"{key}\"   (branch: {s.get('branch')}, {status})")


def print_link_results(app: App, relink: bool = False) -> None:
    if app.accounts:
        for r in app.accounts.link_all(relink=relink):
            print(f"  {r.label:<32} {r.status:<15} {r.detail}")
            if r.status == "captcha":
                print("     Libby wants a CAPTCHA for this card. kidshelf won't try to get around it:")
                print("     add the card in your Libby app, then `kidshelf pair` with a new code.")
    if app.borrowbox:
        print_borrowbox_cards(app.borrowbox)
    if app.manual:
        print(f"  {len(app.manual.cards)} manual card(s): nothing to sign in to "
              "(try `kidshelf notify-test`).")
    if not app.accounts and not app.borrowbox and not app.manual:
        sys.exit("No enabled cards in config.")


def print_borrowbox_cards(bb: BorrowBoxCards) -> None:
    sync = bb.sync(force=True)
    for cid, cfg in bb.by_id.items():
        if cid in sync:
            kinds = [k for k, _ in sync[cid]]
            lib = bb.library_name(cfg)
            print(f"  {cfg.label:<32} signed in       {lib}: {kinds.count('loan')} loans, "
                  f"{kinds.count('reserve')} reservations  [{cfg.owner}]")
        else:
            print(f"  {cfg.label:<32} FAILED          {bb.errors.get(cid, '?')}")


def print_account_cards(app: App) -> None:
    _, accounts = app.need_libby()
    mapping = {v: k for k, v in app.state.libby_cards.items()}
    for c in accounts.sync(force=True).get("cards", []):
        cid = str(c["cardId"])
        lib = (c.get("library") or {}).get("name") or c.get("advantageKey")
        used = f"-> {mapping[cid]}" if cid in mapping else "(not used)"
        print(f"  card_id={cid:<10} name={c.get('cardName')!r:<28} {lib!s:<28} {used}")


def cmd_link(app: App, args: argparse.Namespace) -> None:
    print_link_results(app, relink=args.relink)


def cmd_status(app: App, _: argparse.Namespace) -> None:
    if app.manual:
        print("Manual cards (a grown-up borrows; kidshelf delivers):")
        for c in app.manual.cards:
            who = app.config.contact_for(c) or "nobody!"
            print(f"  {c.label:<32} {c.provider:<9} asks {who}")
    if app.accounts:
        sync = app.accounts.sync(force=True)
        by_id = {str(c["cardId"]): c for c in sync.get("cards", [])}
        mapping = app.state.libby_cards
        print("Libby cards:")
        for c in app.config.cards_for("libby", enabled_only=False):
            cid = mapping.get(c.label)
            card = by_id.get(cid or "")
            if not c.enabled:
                state = "disabled"
            elif card:
                lim, cnt = card.get("limits") or {}, card.get("counts") or {}
                state = (f"linked card_id={cid} loans {cnt.get('loan', 0)}/{lim.get('loan', '?')} "
                         f"holds {cnt.get('hold', 0)}/{lim.get('hold', '?')}")
            else:
                state = "NOT LINKED (run `kidshelf link`)"
            print(f"  {c.label:<32} {c.owner:<6} {state}")
        print("Cards on the Libby account:")
        print_account_cards(app)
    if app.borrowbox:
        print("BorrowBox cards:")
        print_borrowbox_cards(app.borrowbox)
    print(f"\nHis loans ({app.shelf.loans_left()} more allowed):")
    for ln in app.shelf.loans():
        print(f"  {ln.title[:44]:<44} due {ln.due}  [{ln.card_label}]")
    print("His holds:")
    for h in app.shelf.holds():
        pos = f"#{h.position} " if h.position else ""
        wait = f"~{h.wait_days}d" if h.wait_days is not None else ""
        print(f"  {h.title[:44]:<44} {pos}{wait}  [{h.card_label}]")


def _shape(value: object, depth: int = 0) -> object:
    """Field names and value types only: never the values (they're personal)."""
    if isinstance(value, dict) and depth < 3:
        return {k: _shape(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list) and value and depth < 3:
        return [_shape(value[0], depth + 1)]
    return type(value).__name__


def cmd_bb_fields(app: App, _: argparse.Namespace) -> None:
    import json

    if not app.borrowbox:
        sys.exit("No enabled [[borrowbox.cards]] in config.")
    bb = app.borrowbox
    for cid, cfg in bb.by_id.items():
        try:
            raws = bb.session(cid).loans()
        except LibraryError as e:
            print(f"{cfg.label}: sign-in failed: {e}")
            continue
        print(f"{cfg.label}: {len(raws)} loans and reservations")
        if raws:
            print(json.dumps(_shape(raws[0]), indent=2))
            loan_id = str(raws[0].get("id") or "")
            if loan_id:
                try:
                    info = bb.session(cid).access_info(loan_id)
                    print("access info:", json.dumps(_shape(info), indent=2))
                except LibraryError as e:
                    print(f"access info: {e}")


def cmd_pair(app: App, args: argparse.Namespace) -> None:
    import time

    libby, accounts = app.need_libby()
    started = time.monotonic()
    res = libby.clone_start()
    code = str(res.get("code") or "")
    if not code:
        sys.exit(f"Libby didn't give a code: {res}")

    def show(c: str, expiry: float | None) -> None:
        # Libby sends `expiry` as a Unix timestamp; codes rotate about every minute.
        left = int(float(expiry) - time.time()) if expiry else 0
        hint = f"  (changes in ~{left}s; a new one will appear)" if 0 < left < 3600 else ""
        print(f"\n  CODE: {c[:4]} {c[4:]}{hint}", flush=True)

    print("In your Libby: Menu > Copy To Another Device, choose to enter a code,")
    print("and type the newest code shown below. Waiting...", flush=True)
    show(code, res.get("expiry"))
    blessing = None
    while time.monotonic() - started < args.timeout:
        time.sleep(3)
        res = libby.clone_poll(code)
        if res.get("result") == "fulfilled":
            blessing = res.get("blessing")
            break
        if res.get("code") and str(res["code"]) != code:
            code = str(res["code"])
            show(code, res.get("expiry"))
    if not blessing or blessing == "failure":
        sys.exit("No code entered in time (or Libby refused). Run `kidshelf pair` again.")
    libby.clone_finish(blessing)
    accounts.invalidate()
    print("Paired with your Libby account. Matching cards to config:")
    print_link_results(app)
    print("\nCards on the Libby account:")
    print_account_cards(app)
    print("\nTwo cards at one library? Set card_name in config.toml to the name shown above,")
    print("then run `kidshelf link` (no new code needed).")


def cmd_map(app: App, args: argparse.Namespace) -> None:
    try:
        app.config.card(args.label)
    except KeyError:
        sys.exit(f"No card labelled {args.label!r} in config.")
    app.state.set_libby_card(args.label, args.card_id)
    print(f"{args.label} -> card {args.card_id}")


def local_ip() -> str:
    """This computer's LAN address. (gethostbyname(hostname) often gives 127.0.0.1.)
    Connecting a UDP socket sends nothing; it just picks the outgoing interface."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 80))  # TEST-NET-1, never routed
            return s.getsockname()[0]
    except OSError:
        return "<this computer's IP>"


def cmd_serve(app: App, args: argparse.Namespace) -> None:
    import uvicorn

    from .server import create_app

    host, port = args.host or app.config.server.host, args.port or app.config.server.port
    lan_ip = local_ip()
    print(f"kidshelf serving on {host}:{port}")
    print(f"In KOReader: Search > OPDS catalog > + > URL  http://{lan_ip}:{port}/opds")

    def warm() -> None:  # so his first search doesn't wait for sign-ins
        app.catalog.warm()
        app.shelf.known_loans()

    threading.Thread(target=warm, name="warm-up", daemon=True).start()
    intakes = []
    if app.manual:
        from . import intake

        def failed(name: str, why: str) -> None:
            app.shelf.notifier.send("Couldn't deliver a book", f"{name}: {why}")

        intakes = intake.from_config(app.config, app.manual.deliver, failed)
        for i in intakes:
            i.start()
            print(f"Watching for .acsm files: {i.name}")
        print("Grown-ups send books at: kidshelf deliver-link")
    try:
        uvicorn.run(create_app(app.config, app.shelf, app.catalog), host=host, port=port,
                    log_level="info")
    finally:
        for i in intakes:
            i.stop()


def cmd_deliver_link(app: App, _: argparse.Namespace) -> None:
    if not app.manual:
        sys.exit("No manual cards in config: nothing to deliver.")
    path = app.manual.deliver_path()
    base = app.config.server.public_url or f"http://{local_ip()}:{app.config.server.port}"
    print(f"{base}{path}")
    if not app.config.server.public_url:
        print("(Guessing the address. In Docker, use the host's address, or set "
              "[server] public_url.)")
    print("Anyone with this link can put books on his shelf: keep it to grown-ups.")


def cmd_notify_test(app: App, args: argparse.Namespace) -> None:
    names = [args.contact] if args.contact else list(app.config.contacts)
    if not names:
        sys.exit("No [contacts] in config.")
    notifier = app.shelf.notifier
    notifier.background = False
    for name in names:
        if name not in app.config.contacts:
            sys.exit(f"No [contacts.{name}] in config.")
        kinds = ", ".join(k for k, _ in app.config.contacts[name].channels)
        notifier.tell(name, Message("kidshelf test", f"Test message for {name} via {kinds}."))
        print(f"sent to {name} ({kinds}); failures show above as warnings")


def main() -> None:
    p = argparse.ArgumentParser(prog="kidshelf", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--config", type=Path, default=ROOT / "config.toml")
    p.add_argument("--state", type=Path, default=ROOT / ".state" / "kidshelf.json")
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("find-library")
    f.add_argument("query")
    ln = sub.add_parser("link")
    ln.add_argument("--relink", action="store_true", help="sign in again even if linked")
    sub.add_parser("status")
    pr = sub.add_parser("pair", help="copy your Libby account onto the server")
    pr.add_argument("--timeout", type=int, default=600, help="seconds to wait for the code")
    m = sub.add_parser("map")
    m.add_argument("label")
    m.add_argument("card_id")
    sub.add_parser("bb-fields", help="BorrowBox loan field names, to check parsing")
    sub.add_parser("deliver-link", help="the page where grown-ups send .acsm files")
    nt = sub.add_parser("notify-test", help="send a test message")
    nt.add_argument("contact", nargs="?")
    s = sub.add_parser("serve")
    s.add_argument("--host")
    s.add_argument("--port", type=int)
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not args.verbose:
        logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.cmd == "find-library":
        return cmd_find_library(args)
    try:
        app = build(args.config, args.state)
        {"link": cmd_link, "status": cmd_status, "pair": cmd_pair, "map": cmd_map,
         "serve": cmd_serve, "bb-fields": cmd_bb_fields, "deliver-link": cmd_deliver_link,
         "notify-test": cmd_notify_test}[args.cmd](app, args)
    except ConfigError as e:
        sys.exit(f"Config problem: {e}")
    except LibbyError as e:
        sys.exit(f"Libby error: {e}")
    except LibraryError as e:
        sys.exit(f"Library error: {e}")


if __name__ == "__main__":
    main()
