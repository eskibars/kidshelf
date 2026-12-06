"""Notification channels, contacts, and their config."""

from __future__ import annotations

import httpx
import pytest

from kidshelf.config import ConfigError, parse
from kidshelf.notify import (
    Contact,
    EmailChannel,
    Link,
    Message,
    Notifier,
    NtfyChannel,
    SmtpSettings,
    WebhookChannel,
)

MSG = Message("Book request: Ü", "Available now.", (Link("Open", "https://a.example"),
                                                    Link("Send", "https://b.example")))


class Poster:
    def __init__(self, status: int = 200) -> None:
        self.calls: list = []
        self.status = status

    def __call__(self, url, **kw):  # type: ignore[no-untyped-def]
        self.calls.append((url, kw))
        return httpx.Response(self.status, request=httpx.Request("POST", url))


def test_ntfy_publishes_json_with_buttons():
    post = Poster()
    NtfyChannel("https://ntfy.example/my-topic", post=post).send(MSG)
    [(url, kw)] = post.calls
    assert url == "https://ntfy.example"
    body = kw["json"]
    assert body["topic"] == "my-topic" and body["title"] == "Book request: Ü"
    assert body["click"] == "https://a.example"
    assert [a["label"] for a in body["actions"]] == ["Open", "Send"]


def test_ntfy_url_must_have_topic():
    with pytest.raises(ValueError):
        NtfyChannel("ntfy")


def test_webhook_posts_json():
    post = Poster()
    WebhookChannel("https://hooks.example/x", post=post).send(MSG)
    [(url, kw)] = post.calls
    assert url == "https://hooks.example/x"
    assert kw["json"]["links"][1] == {"label": "Send", "url": "https://b.example"}


def test_email_sends_text_with_links():
    sent = []

    class FakeSMTP:
        def __init__(self, host, port):  # type: ignore[no-untyped-def]
            self.host, self.port = host, port

        def __enter__(self):  # type: ignore[no-untyped-def]
            return self

        def __exit__(self, *a):  # type: ignore[no-untyped-def]
            return False

        def starttls(self):  # type: ignore[no-untyped-def]
            sent.append("tls")

        def login(self, u, p):  # type: ignore[no-untyped-def]
            sent.append(("login", u))

        def send_message(self, m):  # type: ignore[no-untyped-def]
            sent.append(m)

    smtp = SmtpSettings("smtp.example", 587, "me", "pw", "me@example.com")
    EmailChannel("parent@example.com", smtp, connect=FakeSMTP).send(MSG)  # type: ignore[arg-type]
    mail = sent[-1]
    assert sent[:2] == ["tls", ("login", "me")]
    assert mail["To"] == "parent@example.com" and "Send: https://b.example" in mail.get_content()
    with pytest.raises(ValueError, match="smtp"):
        EmailChannel("x@example.com", None)


def test_notifier_never_raises_and_reports_unknown_contacts():
    class Boom:
        kind = "boom"

        def send(self, msg):  # type: ignore[no-untyped-def]
            raise RuntimeError("down")

    n = Notifier({"p": Contact("p", [Boom()])}, activity="p", background=False)
    assert n.tell("p", MSG) is True
    assert n.tell("nobody", MSG) is False and n.tell(None, MSG) is False
    n.send("t", "m")  # activity: also swallowed


# --- config ------------------------------------------------------------------------

def test_contacts_parse_with_lists_and_notify_url_shorthand():
    cfg = parse({"rules": {"notify_url": "https://ntfy.sh/abc"},
                 "contacts": {"p1": {"ntfy": "https://ntfy.sh/p1", "webhook": ["https://a", "https://b"]}}})
    assert cfg.contacts["p1"].channels == (("ntfy", "https://ntfy.sh/p1"), ("webhook", "https://a"),
                                           ("webhook", "https://b"))
    assert cfg.contacts["default"].channels == (("ntfy", "https://ntfy.sh/abc"),)
    assert cfg.rules.notify == "default"


def test_contact_config_errors():
    with pytest.raises(ConfigError, match="unknown channels"):
        parse({"contacts": {"p": {"sms": "123"}}})
    with pytest.raises(ConfigError, match="smtp"):
        parse({"contacts": {"p": {"email": "a@example.com"}}})
    with pytest.raises(ConfigError, match="no \\[contacts.x\\]"):
        parse({"rules": {"notify": "x"}})
    with pytest.raises(ConfigError, match="contact 'x'"):
        parse({"libby": {"cards": [{"label": "A", "library": "l", "contact": "x"}]}})


def test_manual_cards_need_someone_to_ask():
    with pytest.raises(ConfigError, match="who to ask"):
        parse({"libby": {"cards": [{"label": "A", "library": "l"}]}})  # manual by default
    cfg = parse({"rules": {"notify_url": "https://ntfy.sh/t"},
                 "libby": {"cards": [{"label": "A", "library": "l"}]}})
    assert cfg.cards[0].mode == "manual" and cfg.contact_for(cfg.cards[0]) == "default"
    assert cfg.manual_cards() == [cfg.cards[0]] and cfg.auto_cards("libby") == []


def test_modes_per_provider():
    with pytest.raises(ConfigError, match="same mode"):
        parse({"rules": {"notify_url": "https://ntfy.sh/t"}, "libby": {"cards": [
            {"label": "A", "library": "l"}, {"label": "B", "library": "l", "mode": "auto"}]}})
    with pytest.raises(ConfigError, match="isn't supported for borrowbox"):
        parse({"borrowbox": {"cards": [{"label": "A", "library": "l", "mode": "manual"}]}})
    with pytest.raises(ConfigError, match="mode must be"):
        parse({"libby": {"cards": [{"label": "A", "library": "l", "mode": "robot"}]}})


def test_smtp_and_delivery_and_public_url(monkeypatch):
    monkeypatch.setenv("SMTP_PW", "secret")
    cfg = parse({"smtp": {"host": "smtp.example", "username": "me@example.com", "password_env": "SMTP_PW"},
                 "contacts": {"p": {"email": "p@example.com"}},
                 "delivery": {"folder": "/inbox", "poll_seconds": 5},
                 "server": {"public_url": "http://192.168.1.20:8765/"}})
    assert cfg.smtp and cfg.smtp.password == "secret" and cfg.smtp.sender == "me@example.com"
    assert cfg.delivery.folder == "/inbox" and cfg.delivery.poll_seconds == 5
    assert cfg.server.public_url == "http://192.168.1.20:8765"
