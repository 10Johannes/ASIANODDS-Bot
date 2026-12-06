"""Per-tipster raise_to_bookie_minimum toggle."""
from __future__ import annotations

from telegram_bot import telegram_bot as tb


def _cfg(**overrides):
    cfg = {
        "base_stake": 5.0,
        "min_stake": 2.0,
        "max_stake": 50.0,
        "min_unit": 0.5,
        "max_unit": 10.0,
        "tipster_settings": {
            "tiger": {
                "base_stake": 15.0,
                "min_stake": 10.0,
                "max_stake": 20.0,
                "min_unit": 1,
                "max_unit": 2,
                "raise_to_bookie_minimum": False,
            }
        },
    }
    cfg.update(overrides)
    return cfg


def test_enable_existing_tipster_case_insensitive():
    cfg = _cfg()
    ok, message = tb._apply_tipster_raise_setting(cfg, "Tiger", "on")
    assert ok is True
    assert "True" in message
    assert cfg["tipster_settings"]["tiger"]["raise_to_bookie_minimum"] is True


def test_disable_existing_tipster():
    cfg = _cfg()
    cfg["tipster_settings"]["tiger"]["raise_to_bookie_minimum"] = True
    ok, _ = tb._apply_tipster_raise_setting(cfg, "tiger", "off")
    assert ok is True
    assert cfg["tipster_settings"]["tiger"]["raise_to_bookie_minimum"] is False


def test_create_missing_tipster_with_defaults():
    cfg = _cfg(tipster_settings={})
    ok, message = tb._apply_tipster_raise_setting(cfg, "newtip", "yes")
    assert ok is True
    assert "newtip" in message
    settings = cfg["tipster_settings"]["newtip"]
    assert settings["raise_to_bookie_minimum"] is True
    assert settings["base_stake"] == 5.0
    assert settings["max_stake"] == 50.0


def test_reject_invalid_value():
    cfg = _cfg()
    before = dict(cfg["tipster_settings"]["tiger"])
    ok, message = tb._apply_tipster_raise_setting(cfg, "tiger", "maybe")
    assert ok is False
    assert "Usage" in message
    assert cfg["tipster_settings"]["tiger"] == before
