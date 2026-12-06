"""Spike: can a real browser running libbyapp.com do kidshelf's Libby account work?

Libby signs its account requests with obfuscated code that kidshelf won't
reverse-engineer. This drives the official web app instead: Chromium runs
Libby's own, unmodified code. Actions are clicks; data is read from the JSON the
app itself fetches. No stealth tricks: if Libby refuses an automated browser,
that's the answer.

  uv run --group browser scripts/libby_browser_spike.py signin       # visible browser, you sign in
  uv run --group browser scripts/libby_browser_spike.py loans        # headless: list loans
  uv run --group browser scripts/libby_browser_spike.py acsm TITLE   # headless: fetch an .acsm

TITLE is a loan's title id (from `loans`) or part of its name. Add --headed to
watch, --slow MS to slow each step. The signed-in session is saved to
.state/libby-browser.json (mode 600): treat it like a password.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from playwright.sync_api import Browser, BrowserContext, Download, Page, Response, sync_playwright

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / ".state" / "libby-browser.json"
OUT = ROOT / "downloads"
APP = "https://libbyapp.com"
SHELF = f"{APP}/shelf/loans/default"
ADEPT = "application/vnd.adobe.adept+xml"


class Recorder:
    """Keeps what the app fetches from Libby's API, and any .acsm it receives."""

    def __init__(self, context: BrowserContext) -> None:
        self.api: list[Response] = []
        self.acsm: bytes | None = None
        self.downloads: list[Download] = []
        context.on("response", self._response)
        context.on("page", self._watch_page)
        for p in context.pages:
            self._watch_page(p)

    def _watch_page(self, page: Page) -> None:
        page.on("download", lambda d: self.downloads.append(d))

    def _response(self, r: Response) -> None:
        host = urlsplit(r.url).hostname or ""
        if host.endswith("libbyapp.com") and host != "libbyapp.com":
            self.api.append(r)
        if ADEPT in r.headers.get("content-type", ""):
            try:
                self.acsm = r.body()
            except Exception:  # body unavailable for some downloads: the download event has it
                pass

    def paths(self) -> list[str]:
        """API calls seen, without query strings (they can carry tokens)."""
        seen: list[str] = []
        for r in self.api:
            u = urlsplit(r.url)
            line = f"{r.request.method:<6} {r.status} {u.hostname}{u.path}"
            if r.status >= 400:
                try:
                    line += "\n          " + " ".join(r.text().split())[:400]
                except Exception:
                    pass
            if line not in seen:
                seen.append(line)
        return seen

    def sync(self) -> dict[str, Any] | None:
        """The newest account sync the app received (cards, loans, holds)."""
        for r in reversed(self.api):
            if urlsplit(r.url).path.rstrip("/").endswith("chip/sync") and r.ok:
                try:
                    return r.json()
                except Exception:
                    continue
        return None

    def take_acsm(self) -> bytes | None:
        if self.acsm:
            return self.acsm
        for d in self.downloads:
            data = Path(d.path()).read_bytes()
            if b"fulfillmentToken" in data:
                return data
        return None


def open_context(browser: Browser) -> BrowserContext:
    kw: dict[str, Any] = {"accept_downloads": True, "viewport": {"width": 1100, "height": 900}}
    if STATE.exists():
        kw["storage_state"] = str(STATE)
    return browser.new_context(**kw)


def save_state(context: BrowserContext) -> None:
    STATE.parent.mkdir(mode=0o700, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    context.storage_state(path=str(tmp), indexed_db=True)
    os.chmod(tmp, 0o600)
    tmp.replace(STATE)


def snap(page: Page, step: str) -> None:
    """Screenshot and list the visible buttons, to see why a step failed."""
    OUT.mkdir(exist_ok=True)
    shot = OUT / f"libby-spike-{step}.png"
    page.screenshot(path=str(shot), full_page=True)
    names = page.locator("button:visible, a[role=button]:visible").all_inner_texts()
    names = [" ".join(n.split()) for n in names if n.strip()]
    print(f"   screenshot: {shot}\n   visible buttons: {names[:40]}", file=sys.stderr)


def click(page: Page, pattern: str, step: str, timeout: float = 10_000, required: bool = True) -> bool:
    rx = re.compile(pattern, re.I)
    for loc in (page.get_by_role("button", name=rx), page.get_by_role("link", name=rx),
                page.get_by_role("menuitem", name=rx), page.get_by_text(rx)):
        try:
            loc.first.wait_for(state="visible", timeout=timeout if required else 1500)
            loc.first.click()
            print(f"   clicked {step}")
            return True
        except Exception:
            timeout = 1500  # only wait the full time for the first kind
    if required:
        snap(page, step)
        raise SystemExit(f"couldn't find '{pattern}' for step '{step}'")
    return False


def load_shelf(page: Page, rec: Recorder, wait_s: float = 25) -> dict[str, Any] | None:
    page.goto(SHELF, wait_until="domcontentloaded")
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline and rec.sync() is None:
        page.wait_for_timeout(500)
    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        pass
    return rec.sync()


def describe(sync: dict[str, Any]) -> None:
    cards = sync.get("cards") or []
    print(f"cards: {len(cards)}")
    for c in cards:
        lib = (c.get("library") or {}).get("name") or c.get("advantageKey")
        name = str(c.get("cardName") or "")
        if re.fullmatch(r"[\d\s-]{6,}", name):  # Libby names a card by its number by default
            name = "…" + name[-2:]
        print(f"   card {c.get('cardId')}  {name!r}  at {lib}")
    loans = sync.get("loans") or []
    print(f"loans: {len(loans)}")
    for ln in loans:
        fmts = ",".join(f.get("id", "?").replace("ebook-", "") for f in ln.get("formats") or [])
        lock = " (locked in)" if any(f.get("isLockedIn") for f in ln.get("formats") or []) else ""
        print(f"   {ln.get('id'):<10} card {ln.get('cardId'):<10} due {str(ln.get('expireDate'))[:10]}  "
              f"{ln.get('title')!r}  [{fmts}]{lock}")
    holds = sync.get("holds") or []
    print(f"holds: {len(holds)}")
    for h in holds:
        print(f"   {h.get('id'):<10} card {h.get('cardId'):<10} #{h.get('holdListPosition')}  {h.get('title')!r}")


# --- commands --------------------------------------------------------------------

def cmd_signin(browser: Browser, args: argparse.Namespace) -> None:
    context = open_context(browser)
    page = context.new_page()
    page.goto(APP)
    print("A browser window is open on libbyapp.com.\n"
          "Sign in there (add your library card, or use 'Copy from another device').\n"
          "When your shelf shows your loans, come back here and press Enter.")
    input()
    save_state(context)
    print(f"Saved the session to {STATE.relative_to(ROOT)} (mode 600).")
    context.close()


def cmd_loans(browser: Browser, args: argparse.Namespace) -> None:
    context = open_context(browser)
    rec = Recorder(context)
    page = context.new_page()
    started = time.monotonic()
    sync = load_shelf(page, rec)
    print(f"shelf loaded in {time.monotonic() - started:.1f}s; url now {urlsplit(page.url).path}")
    print("API calls the app made:\n   " + "\n   ".join(rec.paths() or ["(none)"]))
    if sync is None:
        snap(page, "loans")
        raise SystemExit("no account sync seen: not signed in, or Libby refused this browser")
    describe(sync)
    if not sync.get("cards"):
        print("No cards: the saved session isn't signed in. Run `signin` first.")
    save_state(context)  # Libby may refresh its token; keep the newest
    context.close()


def cmd_acsm(browser: Browser, args: argparse.Namespace) -> None:
    context = open_context(browser)
    rec = Recorder(context)
    page = context.new_page()
    sync = load_shelf(page, rec)
    if not sync:
        snap(page, "acsm-shelf")
        raise SystemExit("no account sync seen")
    want = args.title.lower()
    loans = [ln for ln in sync.get("loans") or []
             if str(ln.get("id")) == args.title or want in str(ln.get("title", "")).lower()]
    if len(loans) != 1:
        describe(sync)
        raise SystemExit(f"'{args.title}' matches {len(loans)} loans; give a title id from the list")
    loan = loans[0]
    title = str(loan.get("title"))
    print(f"loan {loan.get('id')} {title!r}")

    # Shelf -> Manage Loan -> Read With... -> Other Options -> EPUB, as a person would.
    manage = page.get_by_role("button", name=re.compile(r"manage loan", re.I))
    tiles = page.locator("li, article, section, div").filter(has_text=title).filter(has=manage)
    if tiles.count() == 0:
        snap(page, "acsm-tile")
        raise SystemExit(f"couldn't find the shelf tile for {title!r}")
    tiles.last.get_by_role("button", name=re.compile(r"manage loan", re.I)).first.click()
    print("   clicked Manage Loan")
    click(page, r"read with", "read-with")
    click(page, r"other options", "other-options", required=False)
    click(page, r"\bepub\b", "epub")

    deadline = time.monotonic() + 30
    asked: set[str] = set()
    while time.monotonic() < deadline and rec.take_acsm() is None:
        # Libby may ask to confirm before locking the loan to EPUB.
        for word in (r"^\s*download", r"continue", r"lock.?in", r"^\s*(yes|ok)\b"):
            if word not in asked and click(page, word, f"confirm-{len(asked)}", required=False):
                asked.add(word)
        page.wait_for_timeout(1000)
    data = rec.take_acsm()
    if not data:
        snap(page, "acsm-wait")
        print("API calls the app made:\n   " + "\n   ".join(rec.paths()), file=sys.stderr)
        raise SystemExit("no .acsm arrived within 30s")
    OUT.mkdir(exist_ok=True)
    path = OUT / (re.sub(r"[^\w .-]+", "", title).strip() + ".acsm")
    path.write_bytes(data)
    ok = b"fulfillmentToken" in data
    print(f"saved {path.relative_to(ROOT)} ({len(data)} bytes){'' if ok else '  -- not an .acsm?'}")
    save_state(context)
    context.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--headed", action="store_true", help="show the browser window")
    ap.add_argument("--slow", type=int, default=0, metavar="MS", help="pause between browser steps")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("signin", help="open a visible browser and save your signed-in session")
    sub.add_parser("loans", help="list loans and holds as the web app sees them")
    p = sub.add_parser("acsm", help="download the .acsm for one loan (locks it to EPUB)")
    p.add_argument("title", help="loan title id, or part of its name")
    args = ap.parse_args()
    if args.cmd != "signin" and not STATE.exists():
        raise SystemExit("no saved session yet: run `signin` first")
    with sync_playwright() as pw:
        headless = not (args.headed or args.cmd == "signin")
        browser = pw.chromium.launch(headless=headless, slow_mo=args.slow)
        try:
            {"signin": cmd_signin, "loans": cmd_loans, "acsm": cmd_acsm}[args.cmd](browser, args)
        finally:
            browser.close()


if __name__ == "__main__":
    main()
