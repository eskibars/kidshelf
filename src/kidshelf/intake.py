"""Ways a grown-up sends kidshelf an .acsm. Every intake hands the bytes to one
`deliver(data, request_id=..., source=...)` call (ManualProvider.deliver).

  upload  the /deliver/<token> page (server.py), linked from every request message
  folder  a watched folder: drop .acsm files in (Syncthing, a network share, scp)

To add one (email, a chat bot...), write a class with start()/stop() that calls
deliver(), and add it in `from_config`.
"""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path
from typing import Callable, Protocol

from .config import Config
from .manual import Delivered, DeliveryError

log = logging.getLogger(__name__)

Deliver = Callable[..., Delivered]
REQUEST_ID = re.compile(r"\b(r-[0-9a-f]{8})\b")


class Intake(Protocol):
    name: str

    def start(self) -> None: ...
    def stop(self) -> None: ...


class FolderIntake:
    """Polls a folder for *.acsm. Delivered files move to done/, unusable ones to
    failed/ with a .txt saying why. A request id in the file name (r-1a2b3c4d)
    picks the request; otherwise the book's title is matched."""

    name = "folder"

    def __init__(self, folder: Path, deliver: Deliver, poll_seconds: float = 15,
                 on_failure: Callable[[str, str], None] | None = None) -> None:
        self.folder = folder
        self.deliver = deliver
        self.poll_seconds = poll_seconds
        self.on_failure = on_failure
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def scan(self) -> list[Delivered]:
        """Process what's in the folder now (the poll loop calls this)."""
        out = []
        for path in sorted(self.folder.iterdir()):
            if not path.is_file() or path.suffix.lower() != ".acsm":
                continue
            m = REQUEST_ID.search(path.name)
            try:
                d = self.deliver(path.read_bytes(), request_id=m.group(1) if m else None,
                                 source="folder", filename=path.name)
            except DeliveryError as e:
                self._move(path, "failed")
                (self.folder / "failed" / f"{path.name}.txt").write_text(f"{e}\n")
                log.warning("folder intake: %s: %s", path.name, e)
                if self.on_failure:
                    self.on_failure(path.name, str(e))
                continue
            self._move(path, "done")
            out.append(d)
            log.info("folder intake: %s -> %s", path.name, d.item["title"])
        return out

    def _move(self, path: Path, sub: str) -> None:
        dest = self.folder / sub
        dest.mkdir(exist_ok=True)
        target = dest / path.name
        n = 1
        while target.exists():
            target = dest / f"{path.stem}-{n}{path.suffix}"
            n += 1
        path.replace(target)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.scan()
            except Exception:  # keep watching whatever happens
                log.exception("folder intake scan failed")
            self._stop.wait(self.poll_seconds)

    def start(self) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        self._thread = threading.Thread(target=self._loop, name="folder-intake", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


def from_config(config: Config, deliver: Deliver,
                on_failure: Callable[[str, str], None] | None = None) -> list[Intake]:
    """The background intakes config asks for (the upload page is always on)."""
    intakes: list[Intake] = []
    if config.delivery.folder:
        intakes.append(FolderIntake(Path(config.delivery.folder), deliver,
                                    config.delivery.poll_seconds, on_failure))
    return intakes
