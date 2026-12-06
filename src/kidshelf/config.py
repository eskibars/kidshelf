"""Configuration: server settings, kid rules, and arrays of cards per provider."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .notify import CHANNELS, SmtpSettings

PROVIDERS = ("libby", "borrowbox")
MODES = ("auto", "manual")
DEFAULT_MODE = {"libby": "manual", "borrowbox": "auto"}  # Libby's account API is closed to us
MANUAL_PROVIDERS = ("libby",)
MATURITY_LEVELS = ("juvenile", "youngadult", "generalcontent", "adultonly")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class CardConfig:
    provider: str
    label: str
    library: str
    card_number: str | None = None  # only for PIN sign-in; paired cards don't need it
    pin: str | None = None
    card_name: str | None = None  # the card's name in Libby, to tell two cards at one library apart
    ils: str | None = None
    owner: str = "parent"  # "kid" | "parent"
    priority: int = 10
    enabled: bool = True
    # "auto": kidshelf borrows itself. "manual": kidshelf asks `contact` to borrow in the
    # real app and send the .acsm back (see manual.py).
    mode: str = "auto"
    contact: str | None = None  # who to ask; defaults to [rules] notify
    lending_days: int = 14  # manual: how long a delivered book stays on his shelf

    @property
    def can_sign_in(self) -> bool:
        """Has what PIN sign-in needs (otherwise it must come from pairing)."""
        return bool(self.card_number)

    @property
    def sort_key(self) -> tuple[int, int, str]:
        """Order cards are tried in when borrowing: kid cards first, then priority."""
        return (0 if self.owner == "kid" else 1, self.priority, self.label)


@dataclass(frozen=True)
class ServerConfig:
    host: str = "0.0.0.0"
    port: int = 8765
    username: str | None = None
    password: str | None = None
    # How a phone on your network reaches kidshelf, for links in notifications
    # (e.g. "http://192.168.1.20:8765"). If unset, learned from the Kindle's requests.
    public_url: str | None = None


@dataclass(frozen=True)
class ContactConfig:
    name: str
    channels: tuple[tuple[str, str], ...]  # (kind, value), e.g. ("ntfy", "https://ntfy.sh/x")


@dataclass(frozen=True)
class DeliveryConfig:
    folder: str | None = None  # watched for .acsm files a grown-up drops in
    poll_seconds: int = 15


@dataclass(frozen=True)
class Rules:
    maturity: tuple[str, ...] = ("juvenile",)
    max_loans: int = 5
    max_holds: int = 5
    notify_url: str | None = None  # shorthand for a contact "default" with this ntfy topic
    notify: str | None = None  # contact told about every borrow/hold/return


@dataclass(frozen=True)
class Config:
    server: ServerConfig = field(default_factory=ServerConfig)
    rules: Rules = field(default_factory=Rules)
    cards: tuple[CardConfig, ...] = ()
    contacts: dict[str, ContactConfig] = field(default_factory=dict)
    smtp: SmtpSettings | None = None
    delivery: DeliveryConfig = field(default_factory=DeliveryConfig)

    def manual_cards(self) -> list[CardConfig]:
        return sorted((c for c in self.cards if c.enabled and c.mode == "manual"),
                      key=lambda c: c.sort_key)

    def auto_cards(self, provider: str) -> list[CardConfig]:
        return [c for c in self.cards_for(provider) if c.mode == "auto"]

    def contact_for(self, card: CardConfig) -> str | None:
        return card.contact or self.rules.notify

    def cards_for(self, provider: str, *, enabled_only: bool = True) -> list[CardConfig]:
        return sorted(
            (c for c in self.cards if c.provider == provider and (c.enabled or not enabled_only)),
            key=lambda c: c.sort_key,
        )

    def card(self, label: str) -> CardConfig:
        for c in self.cards:
            if c.label == label:
                return c
        raise KeyError(label)


def _card(provider: str, i: int, raw: dict[str, Any]) -> CardConfig:
    where = f"[[{provider}.cards]] #{i + 1}"
    manual = raw.get("mode", DEFAULT_MODE[provider]) == "manual"
    required = ("label", "library") + (("card_number",) if provider == "borrowbox" and not manual else ())
    for key in required:
        if not str(raw.get(key, "")).strip():
            raise ConfigError(f"{where}: missing `{key}`")
    # BorrowBox calls it a password, Libby a PIN: accept either name.
    for alias, key in (("password", "pin"), ("password_env", "pin_env")):
        if alias in raw:
            if key in raw:
                raise ConfigError(f"{where} ({raw['label']}): set `{key}` or `{alias}`, not both")
            raw = {**raw, key: raw[alias]}
            del raw[alias]
    for key in ("card_number", "pin"):
        if str(raw.get(key, "")).strip() == "REPLACE_ME":
            raise ConfigError(f"{where} ({raw['label']}): fill in `{key}` (still REPLACE_ME)"
                              " or comment the block out")
    pin = raw.get("pin")
    if pin is None and raw.get("pin_env"):
        pin = os.environ.get(raw["pin_env"])
        if pin is None:
            raise ConfigError(f"{where} ({raw['label']}): env var {raw['pin_env']} is not set")
    owner = raw.get("owner", "parent")
    if owner not in ("kid", "parent"):
        raise ConfigError(f"{where}: owner must be 'kid' or 'parent', not {owner!r}")
    mode = raw.get("mode", DEFAULT_MODE[provider])
    if mode not in MODES:
        raise ConfigError(f"{where}: mode must be one of {MODES}, not {mode!r}")
    if mode == "manual" and provider not in MANUAL_PROVIDERS:
        raise ConfigError(f"{where}: mode = \"manual\" isn't supported for {provider} yet")
    unknown = set(raw) - {
        "label", "library", "card_number", "pin", "pin_env", "card_name", "ils", "owner",
        "priority", "enabled", "mode", "contact", "lending_days",
    }
    if unknown:
        raise ConfigError(f"{where}: unknown keys {sorted(unknown)}")
    return CardConfig(
        provider=provider,
        label=str(raw["label"]).strip(),
        library=str(raw["library"]).strip(),
        card_number=str(raw["card_number"]).strip() if raw.get("card_number") else None,
        pin=None if pin is None else str(pin),
        card_name=str(raw["card_name"]).strip() if raw.get("card_name") else None,
        ils=raw.get("ils"),
        owner=owner,
        priority=int(raw.get("priority", 10)),
        enabled=bool(raw.get("enabled", True)),
        mode=mode,
        contact=str(raw["contact"]) if raw.get("contact") else None,
        lending_days=int(raw.get("lending_days", 14)),
    )


def _contacts(raw: dict[str, Any], notify_url: str | None) -> dict[str, ContactConfig]:
    out: dict[str, ContactConfig] = {}
    if not isinstance(raw, dict):
        raise ConfigError("[contacts] should be tables: [contacts.parent1] ntfy = \"...\"")
    for name, chans in raw.items():
        if not isinstance(chans, dict):
            raise ConfigError(f"[contacts.{name}] should be a table of channels, e.g. ntfy = \"...\"")
        unknown = set(chans) - set(CHANNELS)
        if unknown:
            raise ConfigError(f"[contacts.{name}]: unknown channels {sorted(unknown)}; use {CHANNELS}")
        pairs: list[tuple[str, str]] = []
        for kind, value in chans.items():
            for v in value if isinstance(value, list) else [value]:
                if not str(v).strip() or str(v).strip() == "REPLACE_ME":
                    raise ConfigError(f"[contacts.{name}] {kind}: fill it in or remove it")
                pairs.append((kind, str(v).strip()))
        if not pairs:
            raise ConfigError(f"[contacts.{name}] has no channels")
        out[name] = ContactConfig(name, tuple(pairs))
    if notify_url and "default" not in out:
        out["default"] = ContactConfig("default", (("ntfy", notify_url),))
    return out


def _smtp(raw: dict[str, Any] | None) -> SmtpSettings | None:
    if not raw:
        return None
    if not raw.get("host"):
        raise ConfigError("[smtp]: missing `host`")
    password = raw.get("password")
    if password is None and raw.get("password_env"):
        password = os.environ.get(raw["password_env"])
        if password is None:
            raise ConfigError(f"[smtp]: env var {raw['password_env']} is not set")
    return SmtpSettings(
        host=str(raw["host"]), port=int(raw.get("port", 587)),
        username=raw.get("username"), password=password,
        sender=str(raw.get("from") or raw.get("username") or "kidshelf@localhost"),
        starttls=bool(raw.get("starttls", True)),
    )


def parse(data: dict[str, Any]) -> Config:
    srv = data.get("server", {})
    rules = data.get("rules", {})
    maturity = tuple(rules.get("maturity", ["juvenile"]))
    bad = [m for m in maturity if m not in MATURITY_LEVELS]
    if bad:
        raise ConfigError(f"[rules] maturity: unknown levels {bad}; use {MATURITY_LEVELS}")

    cards: list[CardConfig] = []
    for provider in PROVIDERS:
        section = data.get(provider, {})
        raw_cards = section.get("cards", [])
        if not isinstance(raw_cards, list):
            raise ConfigError(f"`{provider}.cards` must be an array: use [[{provider}.cards]] blocks")
        cards.extend(_card(provider, i, raw) for i, raw in enumerate(raw_cards))

    labels = [c.label for c in cards]
    dupes = {lbl for lbl in labels if labels.count(lbl) > 1}
    if dupes:
        raise ConfigError(f"card labels must be unique; duplicated: {sorted(dupes)}")
    numbers = [(c.provider, c.library, c.card_number) for c in cards if c.card_number]
    dupe_numbers = {n for n in numbers if numbers.count(n) > 1}
    if dupe_numbers:
        raise ConfigError(f"same card configured twice: {sorted(dupe_numbers)}")
    names = [(c.provider, c.library, c.card_name.lower()) for c in cards if c.card_name]
    dupe_names = {n for n in names if names.count(n) > 1}
    if dupe_names:
        raise ConfigError(f"card_name must be unique within a library: {sorted(dupe_names)}")

    for provider in PROVIDERS:
        modes = {c.mode for c in cards if c.provider == provider and c.enabled}
        if len(modes) > 1:
            raise ConfigError(f"{provider} cards must all use the same mode (found {sorted(modes)})")

    notify_url = rules.get("notify_url")
    contacts = _contacts(data.get("contacts", {}), notify_url)
    smtp = _smtp(data.get("smtp"))
    if any(kind == "email" for c in contacts.values() for kind, _ in c.channels) and not smtp:
        raise ConfigError("an email contact needs an [smtp] section")
    notify = rules.get("notify") or ("default" if notify_url else None)
    if notify and notify not in contacts:
        raise ConfigError(f"[rules] notify = {notify!r}: no [contacts.{notify}]")
    for c in cards:
        if c.enabled and c.contact and c.contact not in contacts:
            raise ConfigError(f"card {c.label!r}: contact {c.contact!r} has no [contacts.{c.contact}]")
        if c.enabled and c.mode == "manual" and not (c.contact or notify):
            raise ConfigError(f"card {c.label!r} is manual: set `contact` (or [rules] notify) "
                              "so kidshelf knows who to ask")

    dl = data.get("delivery", {})
    public_url = srv.get("public_url")
    return Config(
        server=ServerConfig(
            host=srv.get("host", "0.0.0.0"),
            port=int(srv.get("port", 8765)),
            username=srv.get("username"),
            password=srv.get("password"),
            public_url=str(public_url).rstrip("/") if public_url else None,
        ),
        rules=Rules(
            maturity=maturity,
            max_loans=int(rules.get("max_loans", 5)),
            max_holds=int(rules.get("max_holds", 5)),
            notify_url=notify_url,
            notify=notify,
        ),
        cards=tuple(cards),
        contacts=contacts,
        smtp=smtp,
        delivery=DeliveryConfig(folder=dl.get("folder"), poll_seconds=int(dl.get("poll_seconds", 15))),
    )


def load(path: Path) -> Config:
    if not path.exists():
        raise ConfigError(f"{path} not found: copy config.example.toml to {path.name} and fill it in")
    with path.open("rb") as f:
        return parse(tomllib.load(f))
