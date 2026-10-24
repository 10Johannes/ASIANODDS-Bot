"""F11 step 1 -- the extracted read-only diagnostics commands.

Pins ``/showconfig`` (HTML-wrapped JSON) and ``/metrics`` (report passthrough,
plus its never-raise fallback) as they were inline in ``telegram_bot.py``.

Run: python -m pytest tests/test_commands_diagnostics.py -q
"""
from __future__ import annotations

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from telegram_bot.commands import diagnostics  # noqa: E402


class FakeEvent:
    def __init__(self):
        self.replies = []

    async def reply(self, text, **kwargs):
        self.replies.append((text, kwargs))


def _run(event, cfg, cmd):
    asyncio.run(diagnostics.handle_diagnostics_command(event, cfg, cmd))


def test_command_tuple_is_showconfig_and_metrics():
    assert diagnostics.DIAGNOSTICS_COMMANDS == ("/showconfig", "/metrics")


def test_showconfig_returns_pretty_json_in_html():
    event = FakeEvent()
    cfg = {"base_stake": 5.0, "nested": {"a": 1}}
    _run(event, cfg, "/showconfig")
    assert len(event.replies) == 1
    text, kwargs = event.replies[0]
    assert json.dumps(cfg, indent=2) in text
    assert text.endswith("</pre>")
    assert kwargs == {"parse_mode": "html"}


def test_metrics_passes_the_report_through(monkeypatch):
    monkeypatch.setattr(diagnostics, "format_metrics_report", lambda: "M1=19")
    event = FakeEvent()
    _run(event, {}, "/metrics")
    assert event.replies == [("M1=19", {})]


def test_metrics_failure_is_reported_not_raised(monkeypatch):
    def boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(diagnostics, "format_metrics_report", boom)
    event = FakeEvent()
    _run(event, {}, "/metrics")
    assert len(event.replies) == 1
    text, _ = event.replies[0]
    assert text.endswith("Metrics unavailable: boom")
