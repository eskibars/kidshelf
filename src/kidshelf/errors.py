"""Errors shared by every library provider."""

from __future__ import annotations

from typing import Any


class LibraryError(RuntimeError):
    """A library service refused or failed a request."""

    def __init__(self, message: str, status: int | None = None, body: Any = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class NoCardAvailable(Exception):
    """No configured card can do what was asked (borrow now / join a waiting list)."""


class Refused(Exception):
    """The library said no for a reason worth telling the kid, in plain words."""
