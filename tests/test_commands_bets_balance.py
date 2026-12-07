"""Regression tests for the extracted bet/balance command handlers.

These handlers were moved out of ``telegram_bot.py`` and lost the module globals
they used implicitly. A missing ``asyncio``/``client_api`` import must fail at
test time, not as a live "Failed to get bets" reply.
"""
from __future__ import annotations

import asyncio

from telegram_bot.commands.balance import handle_balance_command
from telegram_bot.commands.bets import handle_bets_command


BET = {
    "HomeName": "Hellas Verona",
    "AwayName": "Palermo",
    "BetType": "X",
    "Bookie": "SBT",
    "Stake": 5,
    "Odds": 3.397,
    "Status": "Rejected",
    "LeagueName": "ITALY SERIE B",
    "ReferenceNumber": "REF-1",
}


class FakeEvent:
    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply(self, text: str, **_kwargs) -> None:
        self.replies.append(str(text))


class FakeClient:
    def __init__(self, *, running=None, all_bets=None) -> None:
        self.running = list(running or [])
        self.all_bets = list(all_bets or [])

    def get_running_bets(self):
        return {"Code": 0, "Data": self.running}

    def get_bets(self):
        return {"Code": 0, "Data": self.all_bets}

    def parse_running_bets(self, data):
        return list((data or {}).get("Data") or [])

    def get_account_summary(self):
        return {
            "Result": {
                "Credit": 1000.0,
                "Outstanding": 0.0,
                "TodayPnL": 0.0,
                "YesterdayPnL": 0.0,
                "Currency": "EUR",
            }
        }


def test_balance_command_uses_client_api():
    event = FakeEvent()
    asyncio.run(handle_balance_command(event, {}, FakeClient()))

    assert len(event.replies) == 1
    assert "Account Summary" in event.replies[0]
    assert "1000.0" in event.replies[0]
    assert "Failed" not in event.replies[0]


def test_bets_command_running_bets():
    event = FakeEvent()
    asyncio.run(handle_bets_command(event, {}, FakeClient(running=[BET])))

    assert len(event.replies) == 1
    assert "Running Bets" in event.replies[0]
    assert "Hellas Verona" in event.replies[0]
    assert "Failed" not in event.replies[0]


def test_bets_command_recent_when_no_running():
    event = FakeEvent()
    asyncio.run(handle_bets_command(event, {}, FakeClient(all_bets=[BET])))

    assert len(event.replies) == 1
    assert "Recent Bets" in event.replies[0]
    assert "Failed" not in event.replies[0]
