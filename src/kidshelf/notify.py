"""Optional phone notifications via ntfy (https://ntfy.sh or self-hosted)."""

from __future__ import annotations

import logging
import threading

import httpx

log = logging.getLogger(__name__)


class Notifier:
    def __init__(self, url: str | None) -> None:
        self.url = url

    def send(self, title: str, message: str, tags: str = "books") -> None:
        if not self.url:
            return

        def post() -> None:
            try:
                httpx.post(
                    self.url,  # type: ignore[arg-type]
                    content=message.encode(),
                    headers={"Title": title.encode("utf-8").decode("latin-1"), "Tags": tags},
                    timeout=10,
                )
            except Exception as e:  # never let a notification break a borrow
                log.warning("notify failed: %s", e)

        threading.Thread(target=post, daemon=True).start()
