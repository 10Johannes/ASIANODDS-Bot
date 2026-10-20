"""F20 -- the unfiltered league fallback is explicit, configurable, and loud.

`resolve_event_and_line` runs two search passes: a league-filtered one, then an
unfiltered fallback. The fallback resolves a tip whose tournament name matches no
feed league from the participants alone. That is deliberate -- tipsters misname
competitions -- but before F20 it was silent and unconfigurable, so a wrong-league
tip quietly placed the same bet as a correct one, and the `players_seen_wrong_league`
flag reached only the final failure message.

These tests pin the contract: `allow_league_mismatch_fallback` (default true)
switches the fallback off, and when it fires it logs loudly.

Run: python -m pytest tests/test_league_fallback.py -q
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telegram_bot import feed_mirror, resolver  # noqa: E402
from telegram_bot.config import DEFAULT_CONFIG  # noqa: E402


class _NoApi:
    """The seeded mirror must pre-empt every lookup; a call here is a harness bug."""

    async def get_feeds(self, **kwargs):
        raise AssertionError(f"get_feeds called despite the seeded mirror: {kwargs}")


def _game(home, away, match_id, game_id, league):
    return {
        "MatchId": match_id,
        "GameId": game_id,
        "LeagueId": 10,
        "LeagueName": league,
        "IsLive": 0,
        "HomeTeam": {"Name": home},
        "AwayTeam": {"Name": away},
    }


def _seed(games, sport_id=1):
    feed_mirror.clear()
    for mkt in (0, 1, 2):
        feed_mirror.merge_feeds(
            sport_id, mkt, {"Result": {"Sports": [{"MatchGames": list(games)}]}}
        )


def _run(bet, config, *, silent):
    return asyncio.run(
        resolver.resolve_event_and_line(_NoApi(), bet, config, silent=silent)
    )


def _cfg(**overrides):
    cfg = {"allow_live": True, "allow_prematch": True, "bettype_by_sport": {}}
    cfg.update(overrides)
    return cfg


# A tip whose title names the WRONG league, against a feed row that has the right
# participants in a different competition. Only the unfiltered fallback can resolve it.
_BET = {
    "home": "Inter",
    "away": "Juventus",
    "sportId": 1,
    "market_type": "ML Match",
    "title": "Serie A",
}
_GAMES = [_game("Inter Milan", "Juventus", 1, 101, "La Liga")]


def setup_function(_fn):
    feed_mirror.clear()


def teardown_function(_fn):
    feed_mirror.clear()


def test_fallback_disabled_makes_a_wrong_league_tip_skip():
    _seed(_GAMES)
    bet = dict(_BET)
    # silent=True also disables the 5s quick-retry ladder; the skip is immediate.
    _run(bet, _cfg(allow_league_mismatch_fallback=False), silent=True)
    assert bet.get("gameId") is None
    assert "did not match the tip title" in (bet.get("_skip_reason") or "")


def test_fallback_enabled_resolves_and_logs(monkeypatch):
    _seed(_GAMES)
    seen = []

    async def capture(msg):
        seen.append(msg)

    monkeypatch.setattr(resolver, "log_message", capture)
    bet = dict(_BET)
    _run(bet, _cfg(allow_league_mismatch_fallback=True), silent=False)
    assert bet.get("gameId") == 1
    assert any("League fallback" in m for m in seen), seen


def test_no_fallback_log_when_the_league_filtered_pass_succeeds(monkeypatch):
    # The first row matches the participants but sits in the wrong league (it sets
    # players_seen_wrong_league); the second is in the right league and is chosen by
    # the *filtered* pass. The warning must not fire -- the fallback did not.
    _seed([
        _game("Inter", "Juventus", 1, 101, "La Liga"),
        _game("Inter Milan", "Juventus", 2, 102, "Serie A"),
    ])
    seen = []

    async def capture(msg):
        seen.append(msg)

    monkeypatch.setattr(resolver, "log_message", capture)
    bet = dict(_BET)
    _run(bet, _cfg(allow_league_mismatch_fallback=True), silent=False)
    assert bet.get("gameId") == 2
    assert not any("League fallback" in m for m in seen), seen


def test_default_is_on():
    assert DEFAULT_CONFIG["allow_league_mismatch_fallback"] is True


def test_config_normalizes_the_key(tmp_path, monkeypatch):
    from telegram_bot import config as config_mod

    cfg_file = tmp_path / "config.json"
    cfg_file.write_text('{"allow_league_mismatch_fallback": "false"}', encoding="utf-8")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", str(cfg_file))
    assert config_mod.load_config()["allow_league_mismatch_fallback"] is False
