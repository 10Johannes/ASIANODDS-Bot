from __future__ import annotations

from datetime import date, datetime, timezone

from telegram_bot import history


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

SETTLED_DUP = {
    **SETTLED,
    "Pnl": -22,
    "InternalReferenceNumber": "T-DUP",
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

PENDING = {
    "Status": "Pending",
    "HomeName": "Entella",
    "AwayName": "Sturm",
    "BetType": "1",
    "Bookie": "PIN",
    "Stake": 10,
    "Odds": 2.1,
    "BetPlacementReference": "WA-PEND",
    "InternalReferenceNumber": "T-PEND",
}


def _result():
    return {
        "running": [RUNNING],
        "pending": [PENDING],
        "summaries": {date(2026, 12, 7): [SETTLED, SETTLED_DUP, REJECTED]},
        "errors": {},
        "running_error": None,
        "balance": {"credit": 975.71, "outstanding": 44.0},
    }


def test_parse_history_range_today_yesterday_7d_and_formats():
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    cfg = {"history_timezone": "UTC"}

    assert history.parse_history_range([], cfg, now=now) == (
        date(2026, 12, 7),
        date(2026, 12, 7),
        None,
    )
    assert history.parse_history_range(["yesterday"], cfg, now=now) == (
        date(2026, 12, 6),
        date(2026, 12, 6),
        None,
    )
    assert history.parse_history_range(["7d"], cfg, now=now) == (
        date(2026, 12, 1),
        date(2026, 12, 7),
        None,
    )
    assert history.parse_history_range(
        ["12/01/2026", "12/07/2026"], cfg, now=now
    ) == (date(2026, 12, 1), date(2026, 12, 7), None)
    assert history.parse_history_range(
        ["2026-12-01", "2026-12-07"], cfg, now=now
    ) == (date(2026, 12, 1), date(2026, 12, 7), None)


def test_parse_history_range_rejects_future_and_over_30_days():
    now = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    cfg = {"history_timezone": "UTC"}

    _, _, error = history.parse_history_range(["2026-12-08"], cfg, now=now)
    assert error and "future" in error.lower()

    _, _, error = history.parse_history_range(
        ["2026-11-07", "2026-12-07"], cfg, now=now
    )
    assert error and "30" in error

    _, _, error = history.parse_history_range(
        ["2026-12-07", "2026-12-01"], cfg, now=now
    )
    assert error is not None


def test_history_timezone_can_shift_today():
    now = datetime(2026, 12, 7, 16, 30, tzinfo=timezone.utc)
    cfg = {"history_timezone": "Asia/Manila"}
    from_date, to_date, error = history.parse_history_range([], cfg, now=now)
    assert error is None
    assert from_date == date(2026, 12, 8)
    assert to_date == date(2026, 12, 8)


def test_normalize_history_statuses_duplicates_and_filters():
    rows = history.normalize_bet_history(_result(), {"history_timezone": "UTC"})
    assert len(rows) == 5

    by_kind = {row["Kind"]: row for row in rows if row["Kind"] != "settled"}
    assert by_kind["running"]["Status"] == "Running"
    assert by_kind["pending"]["Status"] == "Pending"
    assert by_kind["rejected"]["Status"] == "Rejected"
    assert by_kind["rejected"]["Message"] == "Odd changed to lower price."

    settled = [row for row in rows if row["Kind"] == "settled"]
    assert {row["Status"] for row in settled} == {"Won", "Lost"}
    assert all(row["DuplicateRef"] for row in settled)

    assert len(
        history.normalize_bet_history(
            _result(), {"history_timezone": "UTC"}, status_filter="running"
        )
    ) == 1
    assert len(
        history.normalize_bet_history(
            _result(), {"history_timezone": "UTC"}, status_filter="pending"
        )
    ) == 1
    assert len(
        history.normalize_bet_history(
            _result(), {"history_timezone": "UTC"}, status_filter="settled"
        )
    ) == 2
    assert len(
        history.normalize_bet_history(
            _result(), {"history_timezone": "UTC"}, status_filter="rejected"
        )
    ) == 1


def test_history_totals_and_formatting():
    result = _result()
    rows = history.normalize_bet_history(result, {"history_timezone": "UTC"})
    totals = history.history_totals(rows, result)
    assert totals["settled_pnl"] == 27.72
    assert totals["running_exposure"] == 22
    assert totals["pending_exposure"] == 10
    assert totals["pending_count"] == 1
    assert totals["rejected_count"] == 1
    assert totals["credit"] == 975.71

    chunks = history.format_bet_history(
        rows,
        result,
        from_date=date(2026, 12, 7),
        to_date=date(2026, 12, 7),
        status_filter="all",
        cfg={"history_timezone": "UTC"},
    )
    text = "\n".join(chunks)
    assert "Bet history" in text
    assert "Running (current)" in text
    assert "Pending (current)" in text
    assert "Won" in text
    assert "Rejected" in text
    assert "dup ref" in text
    assert "Daily settled P&L" in text


def test_chunk_lines_respects_limit():
    lines = ["x" * 100 for _ in range(100)]
    chunks = history._chunk_lines(lines, limit=500)
    assert len(chunks) > 1
    assert all(len(chunk) <= 500 for chunk in chunks)
    assert sum(chunk.count("x") for chunk in chunks) > 0


def test_statement_export_rows_and_formatting():
    parsed = {
        "items": [
            {
                "date_day": "12/1/2026",
                "date_day_name": "Tuesday",
                "remark": "Transaction - Deposit",
                "turnover": 0,
                "win_loss": 1000,
                "commission": 0,
                "balance": 1002.3,
            }
        ],
        "total_turnover": 0,
        "total_win_loss": 1000,
        "total_commission": 0,
    }
    rows = history.statement_export_rows(parsed)
    assert rows[0]["Remark"] == "Transaction - Deposit"
    assert rows[0]["WinLoss"] == 1000
    chunks = history.format_statement(
        parsed,
        from_date=date(2026, 12, 1),
        to_date=date(2026, 12, 7),
        bookies="ALL",
        cfg={"history_timezone": "UTC"},
    )
    text = "\n".join(chunks)
    assert "Account statement" in text
    assert "includes transactions" in text
    assert "Transaction - Deposit" in text
