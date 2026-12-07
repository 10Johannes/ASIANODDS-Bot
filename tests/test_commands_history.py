from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from telegram_bot import history
from telegram_bot.commands.accountstatement import handle_accountstatement_command
from telegram_bot.commands.bethistory import handle_bethistory_command
from telegram_bot.commands.exportwagers import handle_exportwagers_command


RUNNING = {
    "Status": "Running",
    "HomeName": "Alverca",
    "AwayName": "Moreirense",
    "BetType": "X",
    "Bookie": "PIN",
    "Stake": 22,
    "Odds": 3.46,
    "BetPlacementReference": "WA-RUN",
    "InternalReferenceNumber": "T-RUN",
}

SETTLED = {
    "Status": "2",
    "HomeName": "Prachuap",
    "AwayName": "BG Pathum United",
    "BetType": "X",
    "Bookie": "PIN",
    "Stake": 22,
    "Odds": 3.26,
    "Pnl": 49.72,
    "BetPlacementReference": "WA-SET",
    "InternalReferenceNumber": "T-SET",
}

REJECTED = {
    "Status": "8",
    "HomeName": "Fiorentina",
    "AwayName": "Cagliari",
    "BetType": "X",
    "Bookie": "POL",
    "Stake": 22,
    "Odds": 5.0,
    "Pnl": 0,
    "BetPlacementMessage": "Odd changed to lower price.",
    "BetPlacementReference": "WA-REJ",
    "InternalReferenceNumber": "T-REJ",
}

STATEMENT = {
    "Code": 0,
    "Result": {
        "BetHistoryStatementItems": [
            {
                "DateDay": "12/1/2026",
                "DateDayName": "Tuesday",
                "Remark": "Transaction - Deposit",
                "TurnOver": "0",
                "WinLoss": "1000",
                "Commission": "0",
                "Balance": "1002.3",
            }
        ],
        "TotalTurnover": "0",
        "TotalWinLoss": "1000",
        "TotalCommission": "0",
    },
}


@pytest.fixture(autouse=True)
def _clear_history_cache():
    history.SUMMARY_CACHE.clear()
    yield
    history.SUMMARY_CACHE.clear()


class FakeMessage:
    def __init__(self) -> None:
        self.edits: list[str] = []

    async def edit(self, text: str, **_kwargs) -> None:
        self.edits.append(str(text))


class FakeEvent:
    chat_id = 1
    id = 2

    def __init__(self) -> None:
        self.replies: list[str] = []
        self.messages: list[FakeMessage] = []

    async def reply(self, text: str, **_kwargs) -> FakeMessage:
        self.replies.append(str(text))
        message = FakeMessage()
        self.messages.append(message)
        return message

    def text(self) -> str:
        return "\n".join(
            self.replies + ["\n".join(message.edits) for message in self.messages]
        )


class FakeClient:
    default_bookies = "ALL"

    def __init__(self) -> None:
        self.summary_dates: list[str] = []
        self.statement_calls: list[dict] = []
        self.get_bets_calls = 0
        self.sent: list[dict] = []

    def get_bets(self):
        self.get_bets_calls += 1
        return {"Code": 0, "Data": [RUNNING, REJECTED]}

    def parse_running_bets(self, data):
        return list((data or {}).get("Data") or [])

    def get_balance(self):
        return {"Result": {"Credit": 975.71, "Outstanding": 44.0}}

    def get_bet_history_summary(self, date: str):
        self.summary_dates.append(date)
        return {"Code": 0, "Result": {"BetSummaries": [SETTLED, REJECTED]}}

    def get_history_statement(self, **kwargs):
        self.statement_calls.append(kwargs)
        return STATEMENT

    async def send_file(self, chat_id, path, caption=None, reply_to=None):
        self.sent.append(
            {
                "chat_id": chat_id,
                "path": path,
                "caption": caption,
                "reply_to": reply_to,
                "data": Path(path).read_bytes(),
            }
        )
        return True


def test_bethistory_today_display():
    event = FakeEvent()
    asyncio.run(
        handle_bethistory_command(
            event,
            {"history_timezone": "UTC"},
            FakeClient(),
            None,
            ["today"],
        )
    )

    text = event.text()
    assert "Bet history" in text
    assert "Alverca" in text
    assert "Prachuap" in text
    assert "Won" in text
    assert "Rejected" in text


def test_bethistory_rejected_filter_excludes_running():
    event = FakeEvent()
    asyncio.run(
        handle_bethistory_command(
            event,
            {"history_timezone": "UTC"},
            FakeClient(),
            None,
            ["today", "rejected"],
        )
    )

    text = event.text()
    assert "Rejected" in text
    assert "Running (current)" not in text
    assert "Filter: rejected" in text


def test_bethistory_export_excel():
    event = FakeEvent()
    client = FakeClient()
    asyncio.run(
        handle_bethistory_command(
            event,
            {"history_timezone": "UTC"},
            client,
            client,
            ["export", "excel", "today"],
        )
    )

    assert len(client.sent) == 1
    assert client.sent[0]["data"].startswith(b"PK")
    assert "ready" in event.text().lower()


def test_bethistory_export_json():
    event = FakeEvent()
    client = FakeClient()
    asyncio.run(
        handle_bethistory_command(
            event,
            {"history_timezone": "UTC"},
            client,
            client,
            ["export", "json", "today"],
        )
    )

    assert len(client.sent) == 1
    data = client.sent[0]["data"]
    assert b'"rows"' in data
    assert b"Prachuap" in data


def test_accountstatement_display():
    event = FakeEvent()
    client = FakeClient()
    asyncio.run(
        handle_accountstatement_command(
            event,
            {"history_timezone": "UTC"},
            client,
            None,
            ["today"],
        )
    )

    text = event.text()
    assert "Account statement" in text
    assert "Transaction - Deposit" in text
    assert "includes transactions" in text
    assert client.statement_calls
    assert "from_date" in client.statement_calls[0]


def test_accountstatement_export_json():
    event = FakeEvent()
    client = FakeClient()
    asyncio.run(
        handle_accountstatement_command(
            event,
            {"history_timezone": "UTC"},
            client,
            client,
            ["export", "json", "today"],
        )
    )

    assert len(client.sent) == 1
    assert b"Transaction - Deposit" in client.sent[0]["data"]
    assert "ready" in event.text().lower()


def test_exportwagers_repair_uses_bet_history_service():
    event = FakeEvent()
    client = FakeClient()
    asyncio.run(
        handle_exportwagers_command(
            event,
            {"history_timezone": "UTC"},
            client,
            client,
            ["today", "settled", "excel"],
        )
    )

    # The old implementation passed betlist/from_date/to_date to get_bets(),
    # which has no such parameters. The fake get_bets() takes no arguments.
    assert client.get_bets_calls == 1
    assert client.summary_dates
    assert len(client.sent) == 1
    assert client.sent[0]["data"].startswith(b"PK")
    assert "Failed" not in event.text()
    assert "ready" in event.text().lower()


def test_exportwagers_running_filter_skips_summaries():
    event = FakeEvent()
    client = FakeClient()
    asyncio.run(
        handle_exportwagers_command(
            event,
            {"history_timezone": "UTC"},
            client,
            client,
            ["today", "running", "json"],
        )
    )

    assert client.get_bets_calls == 1
    assert client.summary_dates == []
    assert len(client.sent) == 1
    assert b'"Status": "Running"' in client.sent[0]["data"]
    assert b"Prachuap" not in client.sent[0]["data"]
    assert b"Alverca" in client.sent[0]["data"]
