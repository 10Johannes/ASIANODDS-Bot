"""Daily auto-restart scheduler and the shared clean-exit path.

Everything is faked: no Telegram, no sleep, no network. The scheduler is driven
with a scripted clock/sleeper so a daily timer can be tested in milliseconds.
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telegram_bot import config as config_mod  # noqa: E402
from telegram_bot.commands import restart  # noqa: E402


class _StopScheduler(Exception):
    """Break out of the otherwise infinite scheduler loop in tests."""


class FakeClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self, _tz: Any) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += timedelta(seconds=seconds)


class ScriptedSleeper:
    def __init__(
        self,
        clock: FakeClock,
        *,
        max_calls: int = 10,
        on_sleep: Optional[Callable[[int, FakeClock], None]] = None,
    ) -> None:
        self.clock = clock
        self.max_calls = max_calls
        self.on_sleep = on_sleep
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(float(delay))
        if self.on_sleep is not None:
            self.on_sleep(len(self.delays), self.clock)
        self.clock.advance(float(delay))
        if len(self.delays) >= self.max_calls:
            raise _StopScheduler


class FakeClient:
    def __init__(self, *, fail: bool = False) -> None:
        self.disconnects = 0
        self.flag_at_disconnect: Optional[bool] = None
        self.fail = fail

    async def disconnect(self) -> None:
        self.disconnects += 1
        self.flag_at_disconnect = restart.restart_pending()
        if self.fail:
            raise RuntimeError("disconnect failed")


class RecordingNotifier:
    def __init__(self) -> None:
        self.messages: list[str] = []

    async def __call__(self, text: str) -> None:
        self.messages.append(text)


class FakeEvent:
    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply(self, text: str) -> None:
        self.replies.append(text)


def _cfg(**overrides: Any) -> dict:
    base = {
        "auto_restart_enabled": True,
        "auto_restart_at": "03:00",
        "auto_restart_timezone": None,
    }
    base.update(overrides)
    return base


def _run_scheduler(
    cfg: dict,
    clock: FakeClock,
    *,
    client: Optional[FakeClient] = None,
    notifier: Optional[RecordingNotifier] = None,
    zone_factory: Callable[[str], Any] = ZoneInfo,
    recheck: float = 1.0,
    max_calls: int = 10,
    on_sleep: Optional[Callable[[int, FakeClock], None]] = None,
) -> list[float]:
    sleeper = ScriptedSleeper(clock, max_calls=max_calls, on_sleep=on_sleep)
    try:
        asyncio.run(
            restart.run_auto_restart_scheduler(
                client or FakeClient(),
                config_loader=lambda: cfg,
                now=clock,
                sleeper=sleeper,
                notifier=notifier,
                zone_factory=zone_factory,
                recheck_seconds=recheck,
            )
        )
    except _StopScheduler:
        pass
    return sleeper.delays


@pytest.fixture(autouse=True)
def _clear_restart_flag():
    restart.reset_restart_request()
    yield
    restart.reset_restart_request()


@pytest.fixture
def isolated_config(tmp_path, monkeypatch):
    path = tmp_path / "config.json"
    monkeypatch.setattr(config_mod, "CONFIG_FILE", str(path))
    config_mod.clear_config_cache()
    yield path
    config_mod.clear_config_cache()


def test_disabled_config_never_requests_restart() -> None:
    client = FakeClient()
    clock = FakeClock(datetime(2026, 1, 1, 2, 59, 0))
    delays = _run_scheduler(_cfg(auto_restart_enabled=False), clock, client=client, max_calls=4)
    assert delays == [1.0, 1.0, 1.0, 1.0]
    assert restart.restart_pending() is False
    assert client.disconnects == 0


def test_valid_schedule_triggers_once_and_notifies_before_disconnect() -> None:
    client = FakeClient()
    notifier = RecordingNotifier()
    clock = FakeClock(datetime(2026, 1, 1, 2, 59, 30))
    delays = _run_scheduler(_cfg(), clock, client=client, notifier=notifier)
    assert delays == [30.0]
    assert notifier.messages and "auto-restart" in notifier.messages[0].lower()
    assert restart.restart_pending() is True
    assert client.disconnects == 1
    assert client.flag_at_disconnect is True


def test_time_already_passed_schedules_tomorrow() -> None:
    client = FakeClient()
    clock = FakeClock(datetime(2026, 1, 1, 3, 0, 1))
    delays = _run_scheduler(_cfg(), clock, client=client)
    assert len(delays) == 1
    assert 86_000 < delays[0] <= 86_400
    assert client.disconnects == 1


@pytest.mark.parametrize(
    "key,value",
    [
        ("auto_restart_at", "3:00"),
        ("auto_restart_at", ""),
        ("auto_restart_at", 3),
        ("auto_restart_timezone", "Not/AZone"),
        ("auto_restart_timezone", 123),
    ],
)
def test_invalid_settings_disable_with_warning(monkeypatch, key: str, value: Any) -> None:
    warnings: list[tuple[str, tuple]] = []
    monkeypatch.setattr(
        restart.logger,
        "warning",
        lambda msg, *args: warnings.append((msg, args)),
    )
    client = FakeClient()
    clock = FakeClock(datetime(2026, 1, 1, 2, 59, 0))
    _run_scheduler(_cfg(**{key: value}), clock, client=client, max_calls=3)
    assert restart.restart_pending() is False
    assert client.disconnects == 0
    assert warnings


def test_iana_timezone_conversion() -> None:
    madrid = ZoneInfo("Europe/Madrid")
    clock = FakeClock(datetime(2026, 1, 10, 1, 59, tzinfo=ZoneInfo("UTC")))
    client = FakeClient()
    delays = _run_scheduler(
        _cfg(auto_restart_timezone="Europe/Madrid"),
        clock,
        client=client,
        zone_factory=lambda name: madrid if name == "Europe/Madrid" else ZoneInfo(name),
    )
    assert delays == [60.0]
    assert client.disconnects == 1


def test_dst_gap_skips_to_next_day() -> None:
    madrid = ZoneInfo("Europe/Madrid")
    # 2026-03-29 02:30 does not exist in Madrid (spring-forward at 03:00).
    clock = FakeClock(datetime(2026, 3, 28, 2, 59, tzinfo=madrid))
    delays = _run_scheduler(
        _cfg(auto_restart_at="02:30", auto_restart_timezone="Europe/Madrid"),
        clock,
        zone_factory=lambda name: madrid if name == "Europe/Madrid" else ZoneInfo(name),
    )
    # Real elapsed time, not the wall-clock difference (which is 1h longer here).
    assert 46 * 3600 < delays[0] < 47 * 3600


def test_ambiguous_dst_time_uses_first_occurrence() -> None:
    madrid = ZoneInfo("Europe/Madrid")
    # 2026-10-25 01:30 happens twice; fold=0 is 1800s away, fold=1 is 5400s away.
    clock = FakeClock(datetime(2026, 10, 24, 1, 0, tzinfo=madrid))
    delays = _run_scheduler(
        _cfg(auto_restart_at="01:30", auto_restart_timezone="Europe/Madrid"),
        clock,
        zone_factory=lambda name: madrid if name == "Europe/Madrid" else ZoneInfo(name),
    )
    assert delays == [1800.0]


def test_config_change_while_waiting_recomputes_instead_of_restarting() -> None:
    cfg = _cfg()
    clock = FakeClock(datetime(2026, 1, 1, 2, 59, 30))

    def change_schedule(count: int, _clock: FakeClock) -> None:
        if count == 1:
            cfg["auto_restart_at"] = "04:00"

    client = FakeClient()
    delays = _run_scheduler(
        cfg, clock, client=client, on_sleep=change_schedule
    )
    assert delays == [30.0, 3600.0]
    assert client.disconnects == 1
    assert restart.restart_pending() is True


def test_request_restart_is_idempotent_and_flags_before_disconnect() -> None:
    client = FakeClient()
    asyncio.run(restart.request_restart(client, "test"))
    asyncio.run(restart.request_restart(client, "duplicate"))
    assert client.disconnects == 1
    assert client.flag_at_disconnect is True
    assert restart.restart_pending() is True


def test_disconnect_failure_does_not_undo_restart_flag() -> None:
    client = FakeClient(fail=True)
    asyncio.run(restart.request_restart(client))
    assert restart.restart_pending() is True


def test_restart_command_uses_clean_path_without_missing_names() -> None:
    event = FakeEvent()
    client = FakeClient()
    asyncio.run(restart.handle_restart_command(event, client))
    assert len(event.replies) == 1
    assert "restart" in event.replies[0].lower()
    assert client.disconnects == 1
    assert restart.restart_pending() is True


def test_exit_only_when_flagged() -> None:
    restart.maybe_exit_for_restart()
    asyncio.run(restart.request_restart(FakeClient()))
    with pytest.raises(SystemExit) as exc:
        restart.maybe_exit_for_restart()
    assert exc.value.code == restart.RESTART_EXIT_CODE


def test_run_wires_scheduler_and_exits_after_flush() -> None:
    src = (ROOT / "telegram_bot" / "telegram_bot.py").read_text(encoding="utf-8")
    start = src.index("restart_task = client.loop.create_task(")
    run = src.index("client.run_until_disconnected()", start)
    tail = src[run:]
    assert tail.index("restart_task.cancel()") < tail.index("flush_state()")
    assert tail.index("flush_state()") < tail.index("maybe_exit_for_restart()")


def test_auto_restart_enabled_string_false_loads_as_false(isolated_config) -> None:
    isolated_config.write_text(
        json.dumps({"auto_restart_enabled": "false"}), encoding="utf-8"
    )
    cfg = config_mod.load_config()
    assert cfg["auto_restart_enabled"] is False
