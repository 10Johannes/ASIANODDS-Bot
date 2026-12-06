"""Retry wiring uses classified values and re-reads config for background tasks."""
from __future__ import annotations

import asyncio
import copy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telegram_bot import config as config_mod  # noqa: E402
from telegram_bot import resolver as resolver_mod  # noqa: E402
from telegram_bot import telegram_bot as bot  # noqa: E402


class SleepRecorder:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(float(delay))


class LogRecorder:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def __call__(self, text: str, **_kwargs) -> None:
        self.messages.append(str(text))


def _cfg(**overrides) -> dict:
    cfg = copy.deepcopy(config_mod.DEFAULT_CONFIG)
    cfg["retry_by_class"] = {"live": {}, "prematch": {}}
    cfg.update(overrides)
    return cfg


def test_resolve_retry_rereads_config_and_uses_class_interval(monkeypatch) -> None:
    cfg = _cfg(
        bettype_by_sport={"soccer": "live"},
        retry_attempts=2,
        retry_interval_minutes=99.0,
        retry_by_class={"live": {"retry_attempts": 2, "retry_interval_minutes": 3.0}, "prematch": {}},
    )
    sleeper = SleepRecorder()
    logs = LogRecorder()
    monkeypatch.setattr(bot, "load_config", lambda: cfg)
    monkeypatch.setattr(bot, "log_message", logs)
    monkeypatch.setattr(bot.asyncio, "sleep", sleeper)

    async def fake_resolve(*_args, **_kwargs):
        return None

    monkeypatch.setattr(bot, "resolve_event_and_line", fake_resolve)

    asyncio.run(
        bot._retry_resolve_event(
            None,
            {"bet_signature": "resolve-sig", "sport": "soccer"},
            {},
            None,
            None,
        )
    )
    assert sleeper.delays == [180.0, 180.0]
    progress = [msg for msg in logs.messages if "[live] Retrying to resolve" in msg]
    assert len(progress) == 1, progress


def test_odds_retry_uses_authoritative_is_live(monkeypatch) -> None:
    cfg = _cfg(
        retry_attempts=9,
        retry_interval_minutes=99.0,
        retry_by_class={
            "live": {"retry_attempts": 1, "retry_interval_minutes": 4.0},
            "prematch": {},
        },
    )
    sleeper = SleepRecorder()
    logs = LogRecorder()
    monkeypatch.setattr(bot, "load_config", lambda: cfg)
    monkeypatch.setattr(bot, "log_message", logs)
    monkeypatch.setattr(bot.asyncio, "sleep", sleeper)

    async def fake_enrich(*_args, **_kwargs):
        return False

    monkeypatch.setattr(bot, "enrich_from_odds", fake_enrich)

    asyncio.run(
        bot._retry_enrich_odds(
            None,
            {"eventId": 1, "is_live": True},
            {"bet_signature": "odds-sig"},
            {},
            None,
            None,
        )
    )
    assert sleeper.delays == [240.0]
    progress = [msg for msg in logs.messages if "[live] Retrying to fetch odds" in msg]
    assert len(progress) == 1, progress


def test_refresh_line_passes_classified_resolver_timing(monkeypatch) -> None:
    captured: dict = {}

    async def fake_resolve(*_args, **kwargs):
        captured.update(kwargs)
        return {"eventId": 1}

    async def fake_enrich(*_args, **_kwargs):
        return True

    monkeypatch.setattr(bot, "resolve_event_and_line", fake_resolve)
    monkeypatch.setattr(bot, "enrich_from_odds", fake_enrich)

    result = asyncio.run(
        bot._refresh_line_before_retry(
            None,
            {},
            {},
            quick_attempts=7,
            quick_delay_seconds=1.5,
        )
    )
    assert result is True
    assert captured["quick_attempts"] == 7
    assert captured["quick_delay_seconds"] == 1.5


def test_placement_retry_rereads_config_and_uses_class_interval(monkeypatch) -> None:
    cfg = _cfg(
        place_result_retry_attempts=99,
        place_result_retry_interval_minutes=99.0,
        retry_by_class={
            "live": {},
            "prematch": {
                "place_result_retry_attempts": 2,
                "place_result_retry_interval_minutes": 6.0,
            },
        },
    )
    sleeper = SleepRecorder()
    logs = LogRecorder()
    monkeypatch.setattr(bot, "load_config", lambda: cfg)
    monkeypatch.setattr(bot, "log_message", logs)
    monkeypatch.setattr(bot.asyncio, "sleep", sleeper)

    async def fake_stop(*_args, **_kwargs):
        return False

    async def fake_refresh(*_args, **_kwargs):
        return False

    monkeypatch.setattr(bot, "_stop_if_already_placed", fake_stop)
    monkeypatch.setattr(bot, "_refresh_line_before_retry", fake_refresh)

    asyncio.run(
        bot._retry_bet_placement(
            None,
            {"bet_signature": "place-sig", "sport": "tennis", "is_live": False},
            {},
            None,
            None,
        )
    )
    assert sleeper.delays == [360.0, 360.0]
    progress = [msg for msg in logs.messages if "[prematch] Retrying in 6.0 minute(s)" in msg]
    assert len(progress) == 1, progress


def test_resolver_quick_retry_uses_injected_delay(monkeypatch) -> None:
    resolver_mod.feed_mirror.clear()
    sleeper = SleepRecorder()
    monkeypatch.setattr(resolver_mod, "log_message", LogRecorder())
    monkeypatch.setattr(resolver_mod.asyncio, "sleep", sleeper)

    class FakeClient:
        async def get_feeds(self, **_kwargs):
            return {"Result": {"Sports": []}}

    bet_info = {
        "sport": "tennis",
        "home": "Player A",
        "away": "Player B",
        "title": "Some League",
        "market_type": "moneyline",
    }
    result = asyncio.run(
        resolver_mod.resolve_event_and_line(
            FakeClient(),
            bet_info,
            {},
            quick_attempts=2,
            quick_delay_seconds=1.25,
        )
    )
    assert result is None
    assert sleeper.delays == [1.25, 1.25]
    resolver_mod.feed_mirror.clear()


def test_direct_legacy_retry_reads_are_gone() -> None:
    src = (ROOT / "telegram_bot" / "telegram_bot.py").read_text(encoding="utf-8")
    for key in (
        "retry_attempts",
        "retry_interval_minutes",
        "quick_retry_attempts",
        "quick_retry_delay_seconds",
        "place_result_retry_attempts",
        "place_result_retry_interval_minutes",
        "quick_place_retry_attempts",
    ):
        assert f'cfg.get("{key}"' not in src
    # Only the acceptance-poll fallback still reads this key globally.
    assert src.count('cfg.get("quick_place_retry_delay_seconds"') == 1
