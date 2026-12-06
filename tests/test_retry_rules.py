"""Retry classification and effective-value resolution."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telegram_bot import config as config_mod  # noqa: E402
from telegram_bot import retry_rules  # noqa: E402


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(config_mod, "CONFIG_FILE", str(path))
    config_mod.clear_config_cache()
    yield path
    config_mod.clear_config_cache()


def test_authoritative_is_live_wins_over_intent() -> None:
    cfg = {"allow_live": False, "allow_prematch": True, "bettype_by_sport": {}}
    assert retry_rules.classify_retry({"is_live": True, "sport": "tennis"}, cfg) == "live"
    assert retry_rules.classify_retry({"is_live": False, "sport": "tennis"}, cfg) == "prematch"
    assert retry_rules.classify_retry({"is_live": 1}, cfg) == "live"
    assert retry_rules.classify_retry({"is_live": "false"}, cfg) == "prematch"


def test_per_sport_intent_uses_same_aliases() -> None:
    cfg = {
        "allow_live": True,
        "allow_prematch": True,
        "bettype_by_sport": {"soccer": "live", "rugby_union": "prematch"},
    }
    assert retry_rules.classify_retry({}, cfg, sport="soccer") == "live"
    assert retry_rules.classify_retry({}, cfg, sport="football") == "live"
    assert retry_rules.classify_retry({}, cfg, sport="rugby union") == "prematch"
    assert retry_rules.classify_retry({}, cfg, sport="tennis") == "default"


def test_global_intent_and_qualifying_exception() -> None:
    live_only = {"allow_live": True, "allow_prematch": False}
    prematch_only = {"allow_live": False, "allow_prematch": True}
    both = {"allow_live": True, "allow_prematch": True}
    assert retry_rules.classify_retry({}, live_only) == "live"
    assert retry_rules.classify_retry({}, prematch_only) == "prematch"
    assert retry_rules.classify_retry({}, both) == "default"
    qualifying = dict(prematch_only, allow_live_qualifying=True)
    assert retry_rules.classify_retry({"is_qualifying": True}, qualifying) == "prematch"


def test_missing_is_live_falls_back_to_bet_info() -> None:
    cfg = {"allow_live": True, "allow_prematch": False}
    resolved = {"eventId": 1}
    bet_info = {"sport": "tennis"}
    assert retry_rules.classify_retry(resolved, cfg, sport=bet_info["sport"]) == "live"


def test_effective_values_partial_override_and_default() -> None:
    cfg = dict(config_mod.DEFAULT_CONFIG)
    cfg["retry_by_class"] = {
        "live": {"retry_attempts": 1, "quick_place_retry_delay_seconds": 2.0},
        "prematch": {"retry_interval_minutes": 7.0},
    }

    resolve = retry_rules.effective_retry_values(cfg, "resolve", "live")
    assert resolve["retry_attempts"] == 1
    assert resolve["retry_interval_minutes"] == 2.0
    assert resolve["quick_retry_attempts"] == 2

    placement = retry_rules.effective_retry_values(cfg, "placement", "live")
    assert placement["place_result_retry_attempts"] == 3
    assert placement["quick_place_retry_delay_seconds"] == 2.0

    prematch = retry_rules.effective_retry_values(cfg, "resolve", "prematch")
    assert prematch["retry_interval_minutes"] == 7.0
    assert prematch["retry_attempts"] == 3

    default = retry_rules.effective_retry_values(cfg, "resolve", "default")
    assert default["retry_attempts"] == 3
    assert default["retry_interval_minutes"] == 2.0


def test_retry_settings_returns_class_and_values() -> None:
    cfg = dict(config_mod.DEFAULT_CONFIG)
    cfg["bettype_by_sport"] = {"tennis": "live"}
    cfg["retry_by_class"] = {
        "live": {"retry_attempts": 0},
        "prematch": {},
    }
    retry_class, values = retry_rules.retry_settings(
        cfg, {"sport": "tennis"}, "resolve"
    )
    assert retry_class == "live"
    assert values["retry_attempts"] == 0


def test_normalize_retry_overrides_rebuilds_both_classes() -> None:
    warnings: list[str] = []
    normalized = retry_rules.normalize_retry_overrides(
        {
            "live": {
                "retry_attempts": 4,
                "quick_retry_delay_seconds": "nan",
                "bogus": 1,
                "place_result_retry_attempts": -2,
            }
        },
        config_mod.DEFAULT_CONFIG,
        warn=warnings.append,
    )
    assert set(normalized) == {"live", "prematch"}
    assert normalized["live"] == {
        "retry_attempts": 4,
        "place_result_retry_attempts": 0,
    }
    assert normalized["prematch"] == {}
    assert any("nan" in message for message in warnings)
    assert any("bogus" in message for message in warnings)


def test_load_config_normalizes_partial_overrides(isolated_config) -> None:
    isolated_config.write_text(
        json.dumps(
            {
                "retry_by_class": {
                    "live": {"retry_attempts": 9},
                    "default": {"retry_attempts": 99},
                }
            }
        ),
        encoding="utf-8",
    )
    cfg = config_mod.load_config()
    assert cfg["retry_by_class"] == {
        "live": {"retry_attempts": 9},
        "prematch": {},
    }
    assert cfg["retry_attempts"] == 3


def test_defaults_match_example_and_helper_constants() -> None:
    payload = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    assert payload == config_mod.DEFAULT_CONFIG
    for key in retry_rules.ALL_RETRY_KEYS:
        assert retry_rules.RETRY_DEFAULTS[key] == config_mod.DEFAULT_CONFIG[key]
