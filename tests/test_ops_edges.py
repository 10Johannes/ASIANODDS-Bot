"""Focused regressions for the ops/reporting half of the remediation plan.

Covers empty feed payloads, workbook totals/atomic saves, honest metrics
reporting (trust state + rolling window), and logger delivery guarantees.
"""
from __future__ import annotations

import ast
import asyncio
import logging
from pathlib import Path

import pytest
from openpyxl import load_workbook

from telegram_bot import export, feed_mirror, logger as logger_mod, metrics


@pytest.fixture(autouse=True)
def clean_metrics():
    metrics.reset()
    yield
    metrics.reset()


class _FeedClient:
    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    async def get_feeds(self, **_kwargs):
        self.calls += 1
        return self.payload


def _run_one_maintenance_cycle(client):
    """Run exactly one poll cycle then stop without a real 240s sleep."""

    async def stop_after_one(_seconds):
        raise asyncio.CancelledError

    from telegram_bot import feed_mirror as fm

    original_sleep = fm.asyncio.sleep
    fm.asyncio.sleep = stop_after_one
    try:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(
                fm.run_feed_maintenance(
                    client, sports=[1], market_types=[0], interval=0
                )
            )
    finally:
        fm.asyncio.sleep = original_sleep


# --- feed mirror -------------------------------------------------------------


def test_empty_feed_payload_does_not_mark_mirror_fresh() -> None:
    feed_mirror.clear()
    client = _FeedClient({"Result": {"Sports": []}})

    _run_one_maintenance_cycle(client)

    health = feed_mirror.mirror_health()
    assert client.calls == 1
    assert health["entries"] == 0
    assert health["age_seconds"] is None
    assert health["stale"] is True


def test_non_empty_feed_payload_marks_mirror_fresh() -> None:
    feed_mirror.clear()
    payload = {
        "Result": {
            "Sports": [
                {
                    "MatchGames": [
                        {"MatchId": 10, "GameId": 20, "IsActive": "true"}
                    ]
                }
            ]
        }
    }
    client = _FeedClient(payload)

    _run_one_maintenance_cycle(client)

    health = feed_mirror.mirror_health()
    assert health["entries"] >= 1
    assert health["age_seconds"] is not None
    assert health["stale"] is False


# --- export ------------------------------------------------------------------


def test_export_totals_recognize_raw_and_normalized_winloss(tmp_path) -> None:
    path = tmp_path / "bets.xlsx"
    bets = [
        {"betId": 1, "WinLoss": -2.5},
        {"betId": 2, "win_loss": 3.0},
        {"betId": 3, "winLoss": 0.5},
    ]

    assert export.export_bets_to_excel(bets, str(path)) == str(path)

    worksheet = load_workbook(path, data_only=True).active
    rows = list(worksheet.iter_rows(values_only=True))
    headers = rows[0]
    summaries = {
        row[0]: row
        for row in rows
        if row and isinstance(row[0], str) and row[0].startswith("Total")
    }
    column = headers.index("WinLoss")

    assert round(summaries["Total Loss"][column], 2) == -2.5
    assert round(summaries["Total Win"][column], 2) == 3.5
    assert round(summaries["Total Sum"][column], 2) == 1.0


def test_export_replace_failure_leaves_previous_workbook_intact(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / "bets.xlsx"
    path.write_bytes(b"previous-good-workbook")
    real_replace = export.os.replace

    def locked(_src, _dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(export.os, "replace", locked)

    with pytest.raises(OSError):
        export.export_bets_to_excel([{"betId": 1}], str(path))

    assert path.read_bytes() == b"previous-good-workbook"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".bets.xlsx.")]


# --- metrics reporting -------------------------------------------------------


def test_report_states_trust_age_and_rolling_window() -> None:
    metrics.record_request("A", duration_ms=1.0)
    snap = metrics.snapshot()
    snap["totals"].update(
        config_load_failures=2,
        last_config_failure_age_seconds=4.5,
        config_trusted=False,
    )
    snap["endpoints"]["A"]["window_truncated"] = True

    report = metrics.format_report(snap)

    assert "rolling window" in report.lower()
    assert "4.5s ago" in report
    assert "STILL unreadable" in report

    snap["totals"]["config_trusted"] = True
    recovered = metrics.format_report(snap)
    assert "readable again" in recovered
    assert "STILL unreadable" not in recovered


def test_snapshot_tracks_current_config_trust_and_failure_age(
    tmp_path, monkeypatch
) -> None:
    from telegram_bot import config as config_mod

    config_file = tmp_path / "config.json"
    config_file.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(config_mod, "CONFIG_FILE", str(config_file))

    metrics.record_config_load_failure()
    snap = metrics.snapshot()
    assert snap["totals"]["config_load_failures"] == 1
    assert snap["totals"]["config_trusted"] is True
    assert snap["totals"]["last_config_failure_age_seconds"] is not None

    config_file.write_text("{ broken", encoding="utf-8")
    assert metrics.snapshot()["totals"]["config_trusted"] is False


# --- logger ------------------------------------------------------------------


def test_logger_uses_module_logger_not_bare_print() -> None:
    source = Path(logger_mod.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    prints = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "print"
    ]
    assert prints == []


def test_coalesced_flush_is_registered_with_task_registry(monkeypatch) -> None:
    import telegram_bot.telegram_bot as tb

    spawned = []

    def fake_spawn(coro):
        spawned.append(coro)
        coro.close()  # the spy never runs it; avoid an unawaited-coroutine warning
        return object()

    async def sink(_message):
        pass

    old_sink = logger_mod.async_log_sink
    monkeypatch.setattr(tb, "spawn_background", fake_spawn)
    logger_mod.async_log_sink = sink
    try:
        asyncio.run(logger_mod.log_message("registry-check"))
    finally:
        logger_mod.async_log_sink = old_sink

    assert len(spawned) == 1


def test_flush_pending_logs_delivers_without_dropping() -> None:
    received = []

    async def sink(message):
        received.append(message)

    old_sink = logger_mod.async_log_sink
    logger_mod.async_log_sink = sink
    logger_mod._pending.clear()
    logger_mod._pending["shutdown"] = {
        "count": 2,
        "message": "pending-check",
        "attempts": 0,
    }
    try:
        logger_mod.flush_pending_logs()
    finally:
        logger_mod.async_log_sink = old_sink
        logger_mod._pending.clear()

    assert received == ["pending-check\n\n(Repeated 2 times)"]


def test_undeliverable_log_is_reported_not_silently_dropped(caplog) -> None:
    async def sink(_message):
        raise RuntimeError("sink down")

    old_sink = logger_mod.async_log_sink
    logger_mod.async_log_sink = sink
    try:
        with caplog.at_level(logging.ERROR, logger="telegram_bot.logger"):
            logger_mod._send_now({"count": 1, "message": "lost-check", "attempts": 3})
    finally:
        logger_mod.async_log_sink = old_sink

    assert "lost-check" in caplog.text
