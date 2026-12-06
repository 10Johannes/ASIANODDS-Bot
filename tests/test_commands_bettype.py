"""The extracted /bettype handler owns the real mutation logic."""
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
from telegram_bot.commands.oddsinfo import handle_odds_info_command  # noqa: E402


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


def _dispatch(parts: list[str], cfg: dict | None = None) -> tuple[FakeEvent, dict]:
    event = FakeEvent()
    active = cfg if cfg is not None else config_mod.load_config()
    asyncio.run(handle_odds_info_command(event, active, parts, parts[0]))
    return event, active


def test_bettype_live_writes_global_intent(isolated_config) -> None:
    event, cfg = _dispatch(["/bettype", "live"])
    saved = json.loads(isolated_config.read_text(encoding="utf-8"))
    assert cfg["allow_live"] is True
    assert cfg["allow_prematch"] is False
    assert saved["allow_live"] is True
    assert saved["allow_prematch"] is False
    assert "updated" in event.replies[0].lower()


def test_bettype_per_sport_writes_override(isolated_config) -> None:
    _dispatch(["/bettype", "football", "prematch"])
    saved = json.loads(isolated_config.read_text(encoding="utf-8"))
    assert saved["bettype_by_sport"]["soccer"] == "prematch"


def test_bettype_list_is_read_only(isolated_config) -> None:
    before = isolated_config.read_text(encoding="utf-8") if isolated_config.exists() else None
    event, _cfg = _dispatch(["/bettype", "list"])
    after = isolated_config.read_text(encoding="utf-8") if isolated_config.exists() else None
    assert after == before
    assert any("Global bettype" in line for line in event.replies)


def test_unreachable_inline_bettype_block_is_deleted() -> None:
    src = (ROOT / "telegram_bot" / "telegram_bot.py").read_text(encoding="utf-8")
    assert src.count("elif cmd in ODDS_INFO_COMMANDS:") == 1
    assert '"Global bettype: Pre-match=' not in src
