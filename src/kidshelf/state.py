"""Small JSON state file: Libby identity, card label -> card id, and the
loans/holds kidshelf made (so rules and "My books" only count his).

Tracked keys are "cardId:titleId". BorrowBox card and title ids start with
"bb-", so the two providers never collide."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Callable


class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.RLock()
        self.data: dict[str, Any] = {}
        if path.exists():
            self.data = json.loads(path.read_text())
        self.data.setdefault("libby", {})
        self.data["libby"].setdefault("cards", {})
        self.data.setdefault("loans", {})
        self.data.setdefault("holds", {})
        self.data.setdefault("manual", {"items": {}})

    def save(self) -> None:
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True))
            os.chmod(tmp, 0o600)
            tmp.replace(self.path)

    # Libby identity and card mapping ------------------------------------

    @property
    def libby_identity(self) -> str | None:
        return self.data["libby"].get("identity")

    @libby_identity.setter
    def libby_identity(self, value: str | None) -> None:
        with self.lock:
            self.data["libby"]["identity"] = value
            self.save()

    @property
    def libby_cards(self) -> dict[str, str]:
        """card label -> Libby cardId"""
        return dict(self.data["libby"]["cards"])

    def set_libby_card(self, label: str, card_id: str | None) -> None:
        with self.lock:
            if card_id is None:
                self.data["libby"]["cards"].pop(label, None)
            else:
                self.data["libby"]["cards"][label] = card_id
            self.save()

    # Manual requests and deliveries (manual.py) --------------------------

    @property
    def manual(self) -> dict[str, Any]:
        """{"token": upload-page secret, "items": {item_id: {...}}}. Mutate under
        `lock`, then save()."""
        return self.data["manual"]

    # Loans/holds kidshelf made -------------------------------------------

    def record(self, kind: str, card_id: str, title_id: str, info: dict[str, Any]) -> None:
        with self.lock:
            self.data[kind][f"{card_id}:{title_id}"] = info
            self.save()

    def forget(self, kind: str, card_id: str, title_id: str) -> None:
        with self.lock:
            if self.data[kind].pop(f"{card_id}:{title_id}", None) is not None:
                self.save()

    def tracked(self, kind: str) -> dict[str, dict[str, Any]]:
        return dict(self.data[kind])

    def prune(self, kind: str, live_keys: set[str],
              owns: Callable[[str], bool] = lambda key: True) -> None:
        """Drop tracked loans/holds that are no longer on the account.

        `owns` limits this to one provider's keys, so a Libby sync never drops
        BorrowBox entries and vice versa.
        """
        with self.lock:
            gone = [k for k in self.data[kind] if owns(k) and k not in live_keys]
            for k in gone:
                del self.data[kind][k]
            if gone:
                self.save()

    def move_hold_to_loan(self, key: str) -> None:
        """A hold that auto-checked-out is now one of his loans."""
        with self.lock:
            info = self.data["holds"].pop(key, None)
            if info is not None:
                self.data["loans"][key] = info
                self.save()
