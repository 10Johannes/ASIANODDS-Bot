"""FIX-01/02/03 — boolean coercion at config load and dry-run boundaries.

``bool("false")`` is True. Two operator-facing paths used exactly that: the
force flags in ``config.load_config`` and the dry-run gate. Separately, the
``allow_pregame`` migration tested the already-defaulted ``merged`` dict (which
always has ``allow_prematch``), so a legacy setting could never take effect.

Run: python -m pytest tests/test_config_bool_coercion.py -q
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telegram_bot import config as config_mod  # noqa: E402
from telegram_bot import dry_run  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Never let these tests read or write the repository's config.json."""
    path = tmp_path / "config.json"
    monkeypatch.setattr(config_mod, "CONFIG_FILE", str(path))
    config_mod.clear_config_cache()
    yield path
    config_mod.clear_config_cache()


BOOL_CASES = [
    (True, True),
    (False, False),
    ("true", True),
    ("TRUE", True),
    ("yes", True),
    ("on", True),
    ("1", True),
    (" false ", False),
    ("FALSE", False),
    ("no", False),
    ("off", False),
    ("0", False),
    ("", False),
    ("   ", False),
    ("maybe", False),  # unrecognised: fall back to the default, not True
    (1, True),
    (2, True),
    (0, False),
    (0.0, False),
    (None, False),
]


@pytest.mark.parametrize("value,expected", BOOL_CASES)
def test_force_flags_use_string_aware_coercion(isolated_config, value: Any, expected: bool) -> None:
    """A hand-edited "false" must not silently force a betting direction."""
    isolated_config.write_text(
        json.dumps({"force_outgoing": value, "force_incoming": value}), encoding="utf-8"
    )
    cfg = config_mod.load_config()
    assert cfg["force_outgoing"] is expected
    assert cfg["force_incoming"] is expected


def test_force_flags_are_coerced_independently(isolated_config) -> None:
    isolated_config.write_text(
        json.dumps({"force_outgoing": "false", "force_incoming": "yes"}), encoding="utf-8"
    )
    cfg = config_mod.load_config()
    assert cfg["force_outgoing"] is False
    assert cfg["force_incoming"] is True


@pytest.mark.parametrize(
    "legacy,expected",
    [
        (False, False),
        (True, True),
        ("false", False),
        ("yes", True),
        (0, False),
        (1, True),
    ],
)
def test_legacy_allow_pregame_migrates_from_raw_data(
    isolated_config, legacy: Any, expected: bool
) -> None:
    """The migration must inspect the raw data, not the defaulted merge."""
    isolated_config.write_text(json.dumps({"allow_pregame": legacy}), encoding="utf-8")
    cfg = config_mod.load_config()
    assert cfg["allow_prematch"] is expected
    assert "allow_pregame" not in cfg


@pytest.mark.parametrize(
    "legacy,modern,expected",
    [
        (True, False, False),
        (False, True, True),
    ],
)
def test_explicit_allow_prematch_wins_when_both_keys_present(
    isolated_config, legacy: Any, modern: Any, expected: bool
) -> None:
    isolated_config.write_text(
        json.dumps({"allow_pregame": legacy, "allow_prematch": modern}), encoding="utf-8"
    )
    cfg = config_mod.load_config()
    assert cfg["allow_prematch"] is expected
    assert "allow_pregame" not in cfg


def test_absent_legacy_key_keeps_the_default(isolated_config) -> None:
    isolated_config.write_text(json.dumps({"base_stake": 7}), encoding="utf-8")
    cfg = config_mod.load_config()
    assert cfg["allow_prematch"] is config_mod.DEFAULT_CONFIG["allow_prematch"]


@pytest.mark.parametrize("value,expected", BOOL_CASES)
def test_dry_run_enabled_parses_strings_strictly(value: Any, expected: bool) -> None:
    """Same vocabulary as config._coerce_bool; "false" must mean live betting."""
    assert dry_run.dry_run_enabled({"placement_dry_run": value}) is expected


@pytest.mark.parametrize(
    "value", [True, False, "false", "yes", "off", "on", "2", "", "maybe", 0, 1, None]
)
def test_dry_run_enabled_matches_config_coercion(value: Any) -> None:
    assert dry_run.dry_run_enabled({"placement_dry_run": value}) is config_mod._coerce_bool(
        value, False
    )


def test_non_dict_config_is_never_dry_run() -> None:
    assert dry_run.dry_run_enabled(None) is False
    assert dry_run.dry_run_enabled([]) is False


def test_corrupt_config_fallback_still_forces_dry_run(isolated_config) -> None:
    """The fail-closed fallback lives in config; the gate must honour it."""
    isolated_config.write_text("{", encoding="utf-8")
    cfg = config_mod.load_config()
    assert cfg["placement_dry_run"] is True
    assert dry_run.dry_run_enabled(cfg) is True


def test_example_config_still_matches_defaults() -> None:
    payload = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    assert payload == config_mod.DEFAULT_CONFIG


def test_shutdown_grace_is_part_of_the_schema() -> None:
    """The auto-restart docs reference this key, so it must not be implicit."""
    assert "bet_queue_shutdown_grace_seconds" in config_mod.DEFAULT_CONFIG
    assert config_mod.DEFAULT_CONFIG["bet_queue_shutdown_grace_seconds"] == 30.0


def test_match_date_timezone_defaults_to_utc() -> None:
    assert config_mod.DEFAULT_CONFIG["match_date_timezone"] == "UTC"


def test_telegram_reaction_defaults() -> None:
    assert config_mod.DEFAULT_CONFIG["telegram_reactions_enabled"] is True
    assert config_mod.DEFAULT_CONFIG["telegram_reactions_catch_up"] is True
    assert config_mod.DEFAULT_CONFIG["retake_enabled"] is True
    assert config_mod.DEFAULT_CONFIG["retake_max_attempts"] == 3
    assert config_mod.DEFAULT_CONFIG["retake_interval_minutes"] == 30.0
    assert config_mod.DEFAULT_CONFIG["retake_deadline_minutes_before_kickoff"] == 5.0
    assert config_mod.DEFAULT_CONFIG["retake_catch_up"] is False


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("retake_max_attempts", "5", 5),
        ("retake_max_attempts", -2, 0),
        ("retake_max_attempts", "oops", 3),
        ("retake_interval_minutes", "2.5", 2.5),
        ("retake_interval_minutes", -1, 30.0),
        ("retake_interval_minutes", float("nan"), 30.0),
        ("retake_deadline_minutes_before_kickoff", "0", 0.0),
        ("retake_deadline_minutes_before_kickoff", "oops", 5.0),
    ],
)
def test_retake_settings_are_normalized(key: str, value: Any, expected: Any) -> None:
    cfg = config_mod._normalize_config({key: value}, trusted=True)
    assert cfg[key] == expected


@pytest.mark.parametrize(
    "key", ["telegram_reactions_enabled", "telegram_reactions_catch_up"]
)
def test_telegram_reaction_booleans_are_normalized(key: str) -> None:
    cfg = config_mod._normalize_config({key: "false"}, trusted=True)
    assert cfg[key] is False


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("UTC", "UTC"),
        ("utc", "UTC"),
        ("Asia/Manila", "Asia/Manila"),
        ("America/New_York", "America/New_York"),
        ("Not/AZone", "UTC"),
        ("", "UTC"),
        (None, "UTC"),
    ],
)
def test_match_date_timezone_is_normalized(value: Any, expected: str) -> None:
    cfg = config_mod._normalize_config(
        {"match_date_timezone": value}, trusted=True
    )
    assert cfg["match_date_timezone"] == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Asia/Manila", "Asia/Manila"),
        ("Not/AZone", "UTC"),
    ],
)
def test_save_config_normalizes_match_date_timezone(
    isolated_config, value: str, expected: str
) -> None:
    cfg = config_mod.load_config()
    cfg["match_date_timezone"] = value
    config_mod.save_config(cfg)
    saved = json.loads(isolated_config.read_text(encoding="utf-8"))
    assert saved["match_date_timezone"] == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("oops", 30.0),      # non-numeric -> default
        (float("nan"), 30.0),  # non-finite -> default
        (0, 3.0),            # cannot abandon an in-flight placement
        (-5, 3.0),
        (12, 12.0),
    ],
)
def test_shutdown_grace_is_normalized(value: Any, expected: float) -> None:
    cfg = config_mod._normalize_config(
        {"bet_queue_shutdown_grace_seconds": value}, trusted=True
    )
    assert cfg["bet_queue_shutdown_grace_seconds"] == expected
