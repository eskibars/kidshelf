import pytest

from kidshelf.config import ConfigError, parse


def base(**libby_card):
    return {"label": "A", "library": "uslibrary", "card_number": "1", "pin": "p", "mode": "auto", **libby_card}


def test_many_cards_per_provider_sorted_kid_first():
    cfg = parse({
        "libby": {"cards": [
            base(label="P2", card_number="2", priority=20),
            base(label="P1", card_number="1"),
            base(label="K", card_number="3", library="northsidelib", owner="kid", priority=99),
            base(label="Off", card_number="4", enabled=False),
        ]},
        "borrowbox": {"cards": [base(label="BB1", library="westside"), base(label="BB2", card_number="9")]},
    })
    assert [c.label for c in cfg.cards_for("libby")] == ["K", "P1", "P2"]
    assert [c.label for c in cfg.cards_for("libby", enabled_only=False)] == ["K", "Off", "P1", "P2"]
    assert [c.label for c in cfg.cards_for("borrowbox")] == ["BB1", "BB2"]


def test_cards_must_be_an_array():
    with pytest.raises(ConfigError, match="array"):
        parse({"libby": {"cards": base()}})


def test_duplicate_labels_rejected():
    with pytest.raises(ConfigError, match="unique"):
        parse({"libby": {"cards": [base(), base(card_number="2")]}})


def test_same_card_twice_rejected():
    with pytest.raises(ConfigError, match="twice"):
        parse({"libby": {"cards": [base(), base(label="B")]}})


def test_pin_from_env(monkeypatch):
    monkeypatch.setenv("MY_PIN", "4321")
    cfg = parse({"libby": {"cards": [{"label": "A", "library": "x", "card_number": "1", "pin_env": "MY_PIN", "mode": "auto"}]}})
    assert cfg.cards[0].pin == "4321"


def test_missing_pin_env(monkeypatch):
    monkeypatch.delenv("NOPE", raising=False)
    with pytest.raises(ConfigError, match="NOPE"):
        parse({"libby": {"cards": [{"label": "A", "library": "x", "card_number": "1", "pin_env": "NOPE"}]}})


def test_unknown_key_and_bad_owner():
    with pytest.raises(ConfigError, match="unknown keys"):
        parse({"libby": {"cards": [base(pinn="x")]}})
    with pytest.raises(ConfigError, match="owner"):
        parse({"libby": {"cards": [base(owner="sibling")]}})


def test_bad_maturity():
    with pytest.raises(ConfigError, match="maturity"):
        parse({"rules": {"maturity": ["kids"]}})


def test_example_config_parses():
    import tomllib
    from pathlib import Path

    path = Path(__file__).parents[1] / "config.example.toml"
    data = tomllib.loads(path.read_text())
    with pytest.raises(ConfigError, match="REPLACE_ME"):  # must be filled in first
        parse(data)
    for c in data["borrowbox"]["cards"]:
        c["card_number"], c["pin"] = c["label"], "1"
    cfg = parse(data)
    assert [c.label for c in cfg.cards_for("borrowbox")] == ["Main library", "Second library"]
    assert cfg.cards_for("libby") == []  # off until you add a contact and enable it
    libby = data["libby"]["cards"][0]
    assert libby.get("mode", "manual") == "manual" and libby["contact"] == "parent1"


def test_paired_cards_need_no_number_but_borrowbox_does():
    cfg = parse({"libby": {"cards": [{"label": "A", "library": "uslibrary", "mode": "auto"}]}})
    assert cfg.cards[0].card_number is None and not cfg.cards[0].can_sign_in
    with pytest.raises(ConfigError, match="card_number"):
        parse({"borrowbox": {"cards": [{"label": "B", "library": "westside"}]}})


def test_placeholder_rejected():
    with pytest.raises(ConfigError, match="REPLACE_ME"):
        parse({"libby": {"cards": [base(card_number="REPLACE_ME")]}})


def test_duplicate_card_name_in_library_rejected():
    with pytest.raises(ConfigError, match="card_name"):
        parse({"libby": {"cards": [
            {"label": "A", "library": "uslibrary", "card_name": "Mine"},
            {"label": "B", "library": "uslibrary", "card_name": "mine"},
        ]}})


def test_password_is_an_alias_for_pin():
    cfg = parse({"borrowbox": {"cards": [
        {"label": "W", "library": "westside", "card_number": "1", "password": "secret"}]}})
    assert cfg.cards[0].pin == "secret"
    with pytest.raises(ConfigError, match="not both"):
        parse({"borrowbox": {"cards": [
            {"label": "W", "library": "westside", "card_number": "1", "pin": "a", "password": "b"}]}})
