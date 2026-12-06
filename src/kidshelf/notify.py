"""Telling people things: pluggable channels grouped into named contacts.

A contact (`[contacts.<name>]` in config) is a person, with one or more
channels to reach them. Channels:

  ntfy     phone push via ntfy.sh or a self-hosted ntfy (links become buttons)
  webhook  JSON POST to any URL (Home Assistant, Slack-style relays, scripts)
  email    plain-text email through [smtp]

Add a channel by writing a class with `send(msg)` and registering it in CHANNELS.
Sending never raises: a failed notification must not break a borrow.
"""

from __future__ import annotations

import logging
import smtplib
import threading
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any, Callable, Protocol

import httpx

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Link:
    label: str
    url: str


@dataclass(frozen=True)
class Message:
    title: str
    body: str
    links: tuple[Link, ...] = ()
    tags: str = "books"

    def as_text(self) -> str:
        lines = [self.body]
        if self.links:
            lines.append("")
            lines.extend(f"{link.label}: {link.url}" for link in self.links)
        return "\n".join(lines)


class Channel(Protocol):
    kind: str

    def send(self, msg: Message) -> None: ...


Post = Callable[..., Any]  # httpx.post-compatible; swapped out in tests


class NtfyChannel:
    """Publishes as JSON to the server root, so titles can be any text and links are buttons."""

    kind = "ntfy"

    def __init__(self, url: str, post: Post = httpx.post) -> None:
        server, _, topic = url.rstrip("/").rpartition("/")
        if not server or not topic:
            raise ValueError(f"ntfy url should look like https://ntfy.sh/your-topic, not {url!r}")
        self.server, self.topic, self.post = server, topic, post

    def send(self, msg: Message) -> None:
        body: dict[str, Any] = {"topic": self.topic, "title": msg.title, "message": msg.body,
                                "tags": [t for t in msg.tags.split(",") if t]}
        if msg.links:
            body["click"] = msg.links[0].url
            body["actions"] = [{"action": "view", "label": link.label, "url": link.url}
                               for link in msg.links[:3]]  # ntfy shows at most 3 buttons
        self.post(self.server, json=body, timeout=10).raise_for_status()


class WebhookChannel:
    kind = "webhook"

    def __init__(self, url: str, post: Post = httpx.post) -> None:
        self.url, self.post = url, post

    def send(self, msg: Message) -> None:
        self.post(self.url, timeout=10, json={
            "title": msg.title, "body": msg.body, "tags": msg.tags,
            "links": [{"label": link.label, "url": link.url} for link in msg.links],
        }).raise_for_status()


@dataclass(frozen=True)
class SmtpSettings:
    host: str
    port: int = 587
    username: str | None = None
    password: str | None = None
    sender: str = "kidshelf@localhost"
    starttls: bool = True


class EmailChannel:
    kind = "email"

    def __init__(self, to: str, smtp: SmtpSettings | None,
                 connect: Callable[[str, int], smtplib.SMTP] = smtplib.SMTP) -> None:
        if smtp is None:
            raise ValueError("an email contact needs an [smtp] section")
        self.to, self.smtp, self.connect = to, smtp, connect

    def send(self, msg: Message) -> None:
        mail = EmailMessage()
        mail["Subject"], mail["From"], mail["To"] = msg.title, self.smtp.sender, self.to
        mail.set_content(msg.as_text())
        with self.connect(self.smtp.host, self.smtp.port) as s:
            if self.smtp.starttls:
                s.starttls()
            if self.smtp.username:
                s.login(self.smtp.username, self.smtp.password or "")
            s.send_message(mail)


def make_channel(kind: str, value: str, smtp: SmtpSettings | None) -> Channel:
    if kind == "ntfy":
        return NtfyChannel(value)
    if kind == "webhook":
        return WebhookChannel(value)
    if kind == "email":
        return EmailChannel(value, smtp)
    raise ValueError(f"unknown notification channel {kind!r}; use one of {CHANNELS}")


CHANNELS = ("ntfy", "webhook", "email")


@dataclass
class Contact:
    name: str
    channels: list[Channel] = field(default_factory=list)


class Notifier:
    """Sends to named contacts. `activity` is who hears about every borrow and return."""

    def __init__(self, contacts: dict[str, Contact] | None = None, activity: str | None = None,
                 background: bool = True) -> None:
        self.contacts = contacts or {}
        self.activity = activity
        self.background = background

    def has(self, name: str | None) -> bool:
        return bool(name and self.contacts.get(name) and self.contacts[name].channels)

    def tell(self, name: str | None, msg: Message) -> bool:
        """Send `msg` to a contact. False if there's no such contact (nothing sent)."""
        contact = self.contacts.get(name or "")
        if not contact or not contact.channels:
            return False

        def run() -> None:
            for ch in contact.channels:
                try:
                    ch.send(msg)
                except Exception as e:  # never let a notification break a borrow
                    log.warning("notify %s via %s failed: %s", contact.name, ch.kind, e)

        if self.background:
            threading.Thread(target=run, daemon=True).start()
        else:
            run()
        return True

    def send(self, title: str, message: str, tags: str = "books") -> None:
        """Activity notice (borrowed, returned...) to the activity contact, if any."""
        self.tell(self.activity, Message(title, message, tags=tags))
