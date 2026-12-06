"""§3.6 F37/F38 — the balance gate misdiagnoses a failed lookup as a zero balance.

**F37.** A raised/timed-out ``GetAccountSummary`` was caught and coerced to
``available = 0.0``, which the very next line reports as *"Insufficient
balance"* -- abandoning a retry that a healthy account would have passed. A
lookup that fails is **unknown**, not zero. Fix: retry a few times with
backoff; if it still fails, skip with *"balance could not be determined"*
(never *"Insufficient"*) and count it as **M19**.

**F38.** The "leave a reserve" floor reused ``min_stake`` (the minimum *bet*
size), so raising ``min_stake`` silently changed how much balance had to
remain. Fix: a dedicated ``min_remaining_balance`` key, default ``0.0``
(disabled) -- behaviour-preserving until an operator opts in.

Run:  python -m pytest tests/test_balance_gate.py
"""
from __future__ import annotations
import copy

import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import telegram_bot.metrics as metrics_mod  # noqa: E402
import telegram_bot.state as state_mod  # noqa: E402
import telegram_bot.telegram_bot as tb  # noqa: E402
from telegram_bot.config import DEFAULT_CONFIG  # noqa: E402
from telegram_bot.validation import GuardResult  # noqa: E402

CHAT = "@balance-channel"
MSG_ID = 6100

SUBMITTED_SHAPE = {
    "Code": 0,
    "Result": {
        "PlacementData": [
            {"PlacedSuccessfully": True, "ReturnCode": 0, "BetPlacementReference": "B1"}
        ]
    },
}


class _ScriptedBalanceClient:
    """``get_account_summary`` returns/raises the scripted values in order.

    A value that is an ``Exception`` is raised; anything else is returned as
    the account ``Credit``. When the script is exhausted a large credit is
    returned so an accidental extra call cannot mask a placement.
    """

    def __init__(self, script: List[Any]) -> None:
        self.script = list(script)
        self.calls = 0

    def get_account_summary(self) -> Dict[str, Any]:
        self.calls += 1
        if self.script:
            item = self.script.pop(0)
            if isinstance(item, BaseException):
                raise item
            return {"Result": {"Credit": item, "Outstanding": 0.0, "Currency": "EUR"}}
        return {"Result": {"Credit": 1_000_000.0, "Outstanding": 0.0, "Currency": "EUR"}}


def _cfg(**overrides: Any) -> Dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg.update(overrides)
    return cfg


def _resolved(**overrides: Any) -> Dict[str, Any]:
    r = {
        "uuid": "uuid-balance",
        "gameId": 321,
        "eventId": 321,
        "gameType": "H",
        "marketTypeId": 1,
        "sportId": 1,
        "odds_name": "HomeOdds",
        "bookie_odds": "ISN:-0.84",
        "stake": 5.0,
        "ao_home": "Arsenal",
        "ao_away": "Chelsea",
        "selection": "Arsenal",
        "selection_type": "home",
        "market_type": "handicap",
        "odds": 1.91,
        "api_odds": 1.91,
        "title": "Test League",
        "sport": "Soccer",
        "bet_signature": "sig-balance-1",
    }
    r.update(overrides)
    return r


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state_mod, "STATE_FILE", str(tmp_path / "state.json"))
    state_mod.suppress_state_writes(False)
    metrics_mod.reset()
    yield
    state_mod.suppress_state_writes(False)


class BalanceRun:
    """Drive ``_place_bet_immediately`` with stubbed leaves (balance path)."""

    def __init__(self, patch, *, script: List[Any]) -> None:
        self.sink: List[str] = []
        self.place_calls: List[Dict[str, Any]] = []
        self.client = _ScriptedBalanceClient(script)

        async def fake_log(message: str) -> None:
            self.sink.append(str(message))

        patch.setattr(tb, "log_message", fake_log)
        patch.setattr(
            tb, "is_duplicate_running_bet", lambda client, resolved: GuardResult.CLEAR
        )
        patch.setattr(
            tb, "_last_attempt_already_placed", lambda client, r: GuardResult.CLEAR
        )
        patch.setattr(tb, "_bet_already_placed", lambda client, resolved: GuardResult.CLEAR)
        patch.setattr(tb, "verify_resolved_players", lambda resolved: None)
        patch.setattr(tb, "_store_placement_reference", lambda resolved, result: None)
        # Keep retries instant in tests (the attribute is introduced by F37).
        patch.setattr(tb, "_BALANCE_CHECK_BACKOFF_SECONDS", 0.0, raising=False)

        def fake_place(client, bet_info):
            self.place_calls.append(dict(bet_info))
            return dict(SUBMITTED_SHAPE)

        patch.setattr(tb, "place_bet", fake_place)

        async def fake_confirm(client_api, result, resolved, cfg, chat, message_id) -> bool:
            return True

        patch.setattr(tb, "_confirm_and_finalize_placement", fake_confirm)

    def run(self, resolved: Optional[Dict[str, Any]] = None, cfg: Optional[Dict[str, Any]] = None) -> None:
        return asyncio.run(
            tb._place_bet_immediately(
                self.client,
                resolved if resolved is not None else _resolved(),
                cfg if cfg is not None else _cfg(),
                CHAT,
                MSG_ID,
            )
        )


class TestBalanceUnknownIsNotInsufficient:
    def test_transient_failure_is_retried_then_places(self, monkeypatch):
        """F37: one flaky lookup must not abandon the bet."""
        run = BalanceRun(monkeypatch, script=[RuntimeError("gateway timeout"), 1000.0])
        run.run(_resolved(stake=5.0), _cfg())
        assert run.client.calls == 2  # retried
        assert len(run.place_calls) == 1
        text = "\n".join(run.sink)
        assert "Insufficient" not in text

    def test_persistent_failure_skips_as_undetermined(self, monkeypatch):
        """F37: a balance that cannot be read is unknown, never 'Insufficient'."""
        run = BalanceRun(monkeypatch, script=[RuntimeError("boom")] * 6)
        run.run(_resolved(stake=5.0), _cfg())
        text = "\n".join(run.sink)
        assert "balance could not be determined" in text
        assert "Insufficient" not in text
        assert run.place_calls == []
        assert state_mod.has_bet_for_message(CHAT, MSG_ID) is False
        assert state_mod.has_bet_skipped(CHAT, MSG_ID) is not None
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "skipped_balance_unknown"
        assert metrics_mod.snapshot()["totals"]["balance_undetermined"] == 1

    def test_genuine_zero_balance_is_still_insufficient(self, monkeypatch):
        """A real 0.00 credit keeps the honest 'Insufficient balance' message."""
        run = BalanceRun(monkeypatch, script=[0.0])
        run.run(_resolved(stake=5.0), _cfg())
        text = "\n".join(run.sink)
        assert "Insufficient balance" in text
        assert run.place_calls == []
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "skipped_insufficient_balance"
        assert metrics_mod.snapshot()["totals"]["balance_undetermined"] == 0


class TestReserveFloor:
    def test_min_remaining_balance_unset_has_no_floor(self, monkeypatch):
        cfg = _cfg()
        cfg.pop("min_remaining_balance", None)
        run = BalanceRun(monkeypatch, script=[10.0])
        run.run(_resolved(stake=8.0), cfg)
        assert len(run.place_calls) == 1

    def test_min_stake_alone_does_not_create_a_reserve_floor(self, monkeypatch):
        """F38 regression: the floor used to be ``min_stake``."""
        cfg = _cfg(min_stake=50.0)
        cfg.pop("min_remaining_balance", None)
        run = BalanceRun(monkeypatch, script=[10.0])
        run.run(_resolved(stake=8.0), cfg)
        assert len(run.place_calls) == 1
        assert "min_remaining_balance" not in "\n".join(run.sink)

    def test_min_remaining_balance_is_enforced(self, monkeypatch):
        """F38: a dedicated floor, independent of ``min_stake``."""
        run = BalanceRun(monkeypatch, script=[10.0])
        run.run(_resolved(stake=8.0), _cfg(min_stake=1.0, min_remaining_balance=5.0))
        text = "\n".join(run.sink)
        assert "min_remaining_balance" in text
        assert run.place_calls == []
        assert state_mod.get_placement_outcome(CHAT, MSG_ID) == "skipped_insufficient_balance"


# ---------------------------------------------------------------------------
# M19 metric — balance-undetermined skips under fault injection (§3.6)
# ---------------------------------------------------------------------------

_MISSING = object()


class _ManualPatch:
    """monkeypatch-compatible shim so ``_measure_m19()`` works outside pytest."""

    def __init__(self) -> None:
        self._stack: List[tuple] = []

    def setattr(self, target: Any, name: str, value: Any, raising: bool = True) -> None:
        self._stack.append((target, name, getattr(target, name, _MISSING)))
        setattr(target, name, value)

    def restore(self) -> None:
        for target, name, orig in reversed(self._stack):
            if orig is _MISSING:
                try:
                    delattr(target, name)
                except AttributeError:
                    pass
            else:
                setattr(target, name, orig)
        self._stack.clear()


def _measure_m19(patch) -> Dict[str, int]:
    """Fault-injected M19: an unreadable balance must skip as *undetermined*.

    Two scenarios:
      * the account endpoint always raises -> one M19 skip, zero false
        "Insufficient" messages;
      * a genuine ``0.00`` credit -> zero M19, one honest "Insufficient".
    """
    patch.setattr(tb, "record_placement_outcome", lambda *a, **k: None)
    metrics_mod.reset()

    unknown = BalanceRun(patch, script=[RuntimeError("boom")] * 6)
    unknown.run(_resolved(stake=5.0), _cfg())
    unknown_text = "\n".join(unknown.sink)

    zero = BalanceRun(patch, script=[0.0])
    zero.run(_resolved(stake=5.0), _cfg())
    zero_text = "\n".join(zero.sink)

    return {
        "scenarios": 2,
        "M19_balance_undetermined": metrics_mod.snapshot()["totals"]["balance_undetermined"],
        "undetermined_message_present": 1
        if "balance could not be determined" in unknown_text
        else 0,
        "undetermined_says_insufficient": 1 if "Insufficient" in unknown_text else 0,
        "zero_says_insufficient": 1 if "Insufficient balance" in zero_text else 0,
    }


class TestM19:
    def test_measure(self, monkeypatch):
        report = _measure_m19(monkeypatch)
        assert report["scenarios"] == 2
        assert report["M19_balance_undetermined"] == 1
        assert report["undetermined_message_present"] == 1
        assert report["undetermined_says_insufficient"] == 0
        assert report["zero_says_insufficient"] == 1


if __name__ == "__main__":
    import json

    patch = _ManualPatch()
    try:
        print(json.dumps(_measure_m19(patch), indent=2))
    finally:
        patch.restore()

