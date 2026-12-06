"""Private Libby API (the account side: cards, loans, holds, ACSM download).

Undocumented. Follows the reverse engineering in
https://github.com/ping/libby-calibre-plugin (libby/client.py), which credits
https://github.com/lullius/pylibby. The API host moved from
sentry-read.svc.overdrive.com to sentry.libbyapp.com (seen 2026-12).

One Libby identity ("chip") holds any number of cards, across libraries.
Two ways to get cards onto it:
  - clone_start/poll/finish: copy an existing Libby account ("Copy To
    Another Device"); we show a code, you enter it in your Libby.
  - link_card(): sign in with card number + PIN (what the Libby app does
    when you add a card).
"""

from __future__ import annotations

from typing import Any, Callable

import httpx

from .errors import LibraryError
from .overdrive import USER_AGENT

SENTRY = "https://sentry.libbyapp.com/"
# Mirrors the web app's chip acquisition: POST chip?c=d:<dewey version>&s=0
DEWEY_VERSION = "22.3.0"


class LibbyError(LibraryError):
    pass


class CaptchaRequired(LibbyError):
    """Libby wants a CAPTCHA for this sign-in. We never try to get around it."""


class Libby:
    def __init__(
        self,
        identity: str | None = None,
        on_identity: Callable[[str | None], None] | None = None,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.identity = identity
        self.chip: str | None = None
        self.on_identity = on_identity or (lambda _: None)
        self.http = httpx.Client(
            base_url=SENTRY,
            timeout=timeout,
            transport=transport,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json",
                "Referer": "https://libbyapp.com/",
                "Origin": "https://libbyapp.com",
            },
        )

    # --- plumbing -------------------------------------------------------

    def _request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        headers = kw.pop("headers", {})
        if self.identity:
            headers["Authorization"] = f"Bearer {self.identity}"
        r = self.http.request(method, path, headers=headers, **kw)
        if r.status_code >= 400:
            try:
                body = r.json()
            except ValueError:
                body = r.text[:500]
            text = str(body).lower()
            cls = CaptchaRequired if "captcha" in text else LibbyError
            raise cls(f"{method} {path} -> {r.status_code}: {body}", r.status_code, body)
        return r

    def _acquire_chip(self) -> None:
        """POST chip like the web app (with our identity, if we have one)."""
        params = {"c": f"d:{DEWEY_VERSION}", "s": "0"}
        if self.chip:
            params["v"] = self.chip.split("-")[0]
        chip = self._request("POST", "chip", params=params).json()
        if chip.get("identity"):
            self.identity = chip["identity"]
            self.on_identity(self.identity)
        if chip.get("chip"):
            self.chip = chip["chip"]

    def ensure_identity(self) -> None:
        """Get an (anonymous) identity if we don't have one yet."""
        if not self.identity:
            self._acquire_chip()

    def refresh_identity(self) -> None:
        """Re-issue the identity token so it carries newly linked cards."""
        self._acquire_chip()

    def _with_chip_retry(self, method: str, path: str, **kw: Any) -> httpx.Response:
        """The web app treats `missing_chip` as recoverable: re-acquire, retry once."""
        try:
            return self._request(method, path, **kw)
        except LibbyError as e:
            if not (isinstance(e.body, dict) and e.body.get("result") == "missing_chip"):
                raise
            self._acquire_chip()
            return self._request(method, path, **kw)

    # --- auth -----------------------------------------------------------

    # Copying an existing Libby account ("Copy To Another Device"), as the
    # Libby web app does it (dewey 22.x): the NEW device shows a code, the
    # existing device enters it, the new device polls until it receives a
    # one-time "blessing", then exchanges the blessing for the account.

    def clone_start(self) -> dict[str, Any]:
        """Start a fresh identity and get a code to enter on the existing device.

        Returns {"code": "12345678", "expiry": seconds, ...}.
        """
        self.identity = None
        self.chip = None
        self.ensure_identity()
        return self._request("GET", "chip/clone/code", params={"role": "pointer"}).json()

    def clone_poll(self, code: str) -> dict[str, Any]:
        """{"result": "fulfilled", "blessing": ...} once entered; otherwise the
        current code (which changes when the old one expires)."""
        return self._request("GET", "chip/clone/code", params={"code": code, "role": "pointer"}).json()

    def clone_finish(self, blessing: str) -> dict[str, Any]:
        """Exchange the blessing for the account, then re-issue our identity."""
        res = self._with_chip_retry("POST", "chip/clone", json={"blessing": blessing}).json()
        self.refresh_identity()
        return res

    def auth_forms(self, website_id: int | str) -> dict[str, Any]:
        self.ensure_identity()
        return self._request("GET", f"auth/forms/{website_id}").json()

    def link_card(
        self, website_id: int | str, ils: str, username: str, password: str | None
    ) -> dict[str, Any]:
        """Sign a library card in (adds it to this identity, or re-verifies it)."""
        self.ensure_identity()
        body: dict[str, Any] = {"ils": ils, "username": username}
        if password:
            body["password"] = password
        res = self._request("POST", f"auth/link/{website_id}", json=body).json()
        self.refresh_identity()
        return res

    def sync(self) -> dict[str, Any]:
        """Account state: cards, loans, holds."""
        self.ensure_identity()
        return self._request("GET", "chip/sync").json()

    # --- loans and holds --------------------------------------------------

    def borrow(self, card_id: str, title_id: str, days: int = 14) -> dict[str, Any]:
        """Borrow a title. The file format is chosen later, at download."""
        body = {"period": days, "units": "days", "title_format": "ebook"}
        return self._request("POST", f"card/{card_id}/loan/{title_id}", json=body).json()

    def download_acsm(self, card_id: str, title_id: str, format_id: str) -> bytes:
        """Fetch the .acsm for a loan. Locks the loan to `format_id`."""
        r = self._request(
            "GET",
            f"card/{card_id}/loan/{title_id}/fulfill/{format_id}",
            headers={"Accept": "*/*"},
            follow_redirects=True,
        )
        return r.content

    def return_loan(self, card_id: str, title_id: str) -> None:
        self._request("DELETE", f"card/{card_id}/loan/{title_id}")

    def place_hold(self, card_id: str, title_id: str) -> dict[str, Any]:
        body = {"days_to_suspend": 0, "email_address": ""}
        return self._request("POST", f"card/{card_id}/hold/{title_id}", json=body).json()

    def cancel_hold(self, card_id: str, title_id: str) -> None:
        self._request("DELETE", f"card/{card_id}/hold/{title_id}")


def lending_days(card: dict[str, Any], default: int = 14) -> int:
    """The card's preferred ebook lending period."""
    period = (card.get("lendingPeriods") or {}).get("book") or {}
    pref = period.get("preference") or []
    if pref and pref[0]:
        return int(pref[0])
    options = period.get("options") or []
    if options and options[-1] and options[-1][0]:
        return int(options[-1][0])
    return default


def card_website_id(card: dict[str, Any]) -> int | None:
    lib = card.get("library") or {}
    wid = lib.get("websiteId") or card.get("websiteId")
    return int(wid) if wid else None


def has_capacity(card: dict[str, Any], kind: str = "loan") -> bool:
    limit = (card.get("limits") or {}).get(kind, 0)
    count = (card.get("counts") or {}).get(kind, 0)
    return limit > count
