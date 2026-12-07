"""Telegram commands for classified retry rules."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telegram_bot import config as config_mod  # noqa: E402
from telegram_bot.commands import retry as retry_commands  # noqa: E402


class FakeEvent:
    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply(self, text: str, **_kwargs) -> None:
        self.replies.append(text)


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(config_mod, "CONFIG_FILE", str(path))
    config_mod.clear_config_cache()
    yield path
    config_mod.clear_config_cache()


def _run(parts: list[str], cfg: dict | None = None) -> tuple[FakeEvent, dict]:
    event = FakeEvent()
    active = cfg if cfg is not None else config_mod.load_config()
    asyncio.run(retry_commands.handle_retry_command(event, active, parts, parts[0]))
    return event, active


def test_legacy_retry_command_still_writes_globals(isolated_config) -> None:
    event, cfg = _run(["/retry", "4", "3"])
    assert cfg["retry_attempts"] == 4
    assert cfg["retry_interval_minutes"] == 3.0
    assert cfg["retry_by_class"] == {"live": {}, "prematch": {}}
    assert "updated" in event.replies[0].lower()
    assert json.loads(isolated_config.read_text(encoding="utf-8"))["retry_attempts"] == 4


def test_legacy_betretry_command_still_writes_globals(isolated_config) -> None:
    _run(["/betretry", "6", "2"])
    saved = json.loads(isolated_config.read_text(encoding="utf-8"))
    assert saved["place_result_retry_attempts"] == 6
    assert saved["place_result_retry_interval_minutes"] == 2.0


def test_classified_command_writes_only_supplied_keys(isolated_config) -> None:
    _run(["/retry", "live", "5", "2", "1", "3.5"])
    saved = json.loads(isolated_config.read_text(encoding="utf-8"))
    assert saved["retry_by_class"]["live"] == {
        "retry_attempts": 5,
        "retry_interval_minutes": 2.0,
        "quick_retry_attempts": 1,
        "quick_retry_delay_seconds": 3.5,
    }
    assert saved["retry_by_class"]["prematch"] == {}
    assert saved["retry_attempts"] == 3


def test_partial_classified_command_preserves_inheritance(isolated_config) -> None:
    _run(["/retry", "prematch", "7", "4"])
    saved = json.loads(isolated_config.read_text(encoding="utf-8"))
    assert saved["retry_by_class"]["prematch"] == {
        "retry_attempts": 7,
        "retry_interval_minutes": 4.0,
    }


def test_default_class_writes_globals_without_nested_bucket(isolated_config) -> None:
    _run(["/betretry", "default", "8", "9"])
    saved = json.loads(isolated_config.read_text(encoding="utf-8"))
    assert saved["place_result_retry_attempts"] == 8
    assert saved["place_result_retry_interval_minutes"] == 9.0
    assert saved["retry_by_class"] == {"live": {}, "prematch": {}}


@pytest.mark.parametrize(
    "parts",
    [
        ["/retry", "bogus", "1", "2"],
        ["/retry", "live", "-1", "2"],
        ["/retry", "live", "1", "nan"],
        ["/retry", "live", "1"],
        ["/retry", "1", "2", "3"],
        ["/betretry", "live", "1.5", "2"],
    ],
)
def test_invalid_commands_do_not_save(isolated_config, parts) -> None:
    before = isolated_config.read_text(encoding="utf-8") if isolated_config.exists() else None
    event, _cfg = _run(parts)
    assert event.replies
    assert "usage" in event.replies[0].lower()
    after = isolated_config.read_text(encoding="utf-8") if isolated_config.exists() else None
    assert after == before


def test_retryrules_shows_effective_values_and_sources(isolated_config) -> None:
    _run(["/retry", "live", "5", "2"])
    event, cfg = _run(["/retryrules", "live"])
    reply = event.replies[0]
    assert "[live]" in reply
    assert "resolve.retry_attempts = 5 (override)" in reply
    assert "resolve.retry_interval_minutes = 2.0 (override)" in reply
    assert "resolve.quick_retry_attempts = 2 (global)" in reply
    assert cfg["retry_attempts"] == 3


def test_dispatch_and_help_are_wired() -> None:
    src = (ROOT / "telegram_bot" / "telegram_bot.py").read_text(encoding="utf-8")
    assert "elif cmd in RETRY_COMMANDS:" in src
    assert "`/retryrules` [live|prematch|default]" in src
    assert 'cmd == "/retry" and len(parts) >= 3' not in src
