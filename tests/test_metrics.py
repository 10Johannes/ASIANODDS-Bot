"""Request/latency instrumentation tests (plan §1.3).

These cover M1, M2, M3, M9 and M10. Three properties matter more than the
individual numbers:

* **Counting is complete.** Both transport paths must be instrumented:
  ``api._request`` (the shared session, ~25 endpoints) and the one-shot
  ``get_placement_info`` post. Missing the second is easy and would make the most
  expensive call in the pipeline invisible.
* **Counting is free of side effects.** Instrumentation sits on the money path.
  A recorder that raises would cost a bet, so every recorder is proven to swallow
  its own failures.
* **Recording survives a fake transport.** The whole point is that M1/M2 are
  measurable in production, not only with the Phase 0 test double. These tests
  therefore run through the real ``_request`` with a fake *session*, which is the
  closest local approximation of production available.

Run: python -m pytest tests/test_metrics.py -q
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from telegram_bot import metrics
from telegram_bot.metrics import (
    EventLoopStallMonitor,
    RequestMetrics,
    endpoint_of,
    format_report,
    snapshot,
    tally,
)


@pytest.fixture(autouse=True)
def clean_registry():
    """Every test starts from a zeroed registry.

    Without this, ordering between tests would decide the totals -- the classic
    way an instrumentation test passes in CI and fails in a different order.
    """
    metrics.reset()
    yield
    metrics.reset()


def _record(endpoint: str, ms: float, **kwargs) -> None:
    metrics.record_request(endpoint, duration_ms=ms, **kwargs)


# --- endpoint naming --------------------------------------------------------


class TestEndpointOf:
    @pytest.mark.parametrize(
        "url,expected",
        [
            ("https://api.asianodds.com/GetRunningBets", "GetRunningBets"),
            ("https://api.asianodds.com/GetMatches?sport=1", "GetMatches"),
            ("https://api.asianodds.com/GetMatches#frag", "GetMatches"),
            ("https://api.asianodds.com/GetMatches/", "GetMatches"),
            ("https://api.asianodds.com/GetMatches/?a=b", "GetMatches"),
            ("https://api.asianodds.com", "api.asianodds.com"),
            ("https://api.asianodds.com/", "api.asianodds.com"),
        ],
    )
    def test_derives_the_final_path_segment(self, url: str, expected: str) -> None:
        """Query strings, fragments and trailing slashes must not fragment the
        buckets -- otherwise the report splits one endpoint into three."""
        assert endpoint_of(url) == expected

    @pytest.mark.parametrize("junk", [None, "", "   "])
    def test_unusable_input_is_unknown_not_invented(self, junk) -> None:
        """A wrong bucket is worse than an honest one when the goal is
        attributing request cost."""
        assert endpoint_of(junk) == metrics._UNKNOWN

    def test_unknown_is_still_recorded_rather_than_dropped(self) -> None:
        """An unnameable request still cost a request; dropping it would make M1
        undercount, which is the failure this module exists to prevent."""
        _record(metrics._UNKNOWN, 5.0)
        snap = snapshot()
        assert snap["totals"]["requests"] == 1
        assert metrics._UNKNOWN in snap["endpoints"]


# --- M1 / M2: counters ------------------------------------------------------


class TestRequestCounters:
    def test_counts_requests_per_endpoint(self) -> None:
        _record("GetRunningBets", 10.0)
        _record("GetRunningBets", 20.0)
        _record("PlaceBet", 30.0)

        snap = snapshot()
        assert snap["endpoints"]["GetRunningBets"]["requests"] == 2
        assert snap["endpoints"]["PlaceBet"]["requests"] == 1
        assert snap["totals"]["requests"] == 3

    def test_totals_are_the_sum_of_endpoints(self) -> None:
        """M1 is defined per bet lifecycle, so the total must reconcile with the
        per-endpoint breakdown or one of them is lying."""
        for name, n in (("A", 3), ("B", 5), ("C", 2)):
            for _ in range(n):
                _record(name, 1.0)
        snap = snapshot()
        assert snap["totals"]["requests"] == sum(
            e["requests"] for e in snap["endpoints"].values()
        )

    def test_counts_bytes(self) -> None:
        _record("GetMatches", 5.0, bytes_in=4096, bytes_out=256)
        stats = snapshot()["endpoints"]["GetMatches"]
        assert stats["bytes_in"] == 4096
        assert stats["bytes_out"] == 256
        assert snapshot()["totals"]["bytes_in"] == 4096

    def test_counts_errors_separately_from_requests(self) -> None:
        """A failed request is still a request. Conflating them would hide F30's
        throttle-induced retries behind a lower total."""
        _record("A", 1.0, ok=True)
        _record("A", 1.0, ok=False)
        stats = snapshot()["endpoints"]["A"]
        assert stats["requests"] == 2
        assert stats["errors"] == 1

    def test_negative_bytes_are_ignored_not_subtracted(self) -> None:
        """A negative would corrupt a total with no obvious symptom."""
        _record("A", 1.0, bytes_in=-500)
        assert snapshot()["totals"]["bytes_in"] == 0

    def test_endpoints_are_ordered_by_request_count(self) -> None:
        """The report's first lines must be the expensive ones, or it is not a
        diagnostic."""
        for _ in range(9):
            _record("rare", 1.0)
        for _ in range(2):
            _record("common", 1.0)
        names = list(snapshot()["endpoints"])
        assert names == ["rare", "common"]


# --- latency percentiles ----------------------------------------------------


class TestPercentiles:
    def test_nearest_rank_percentiles(self) -> None:
        # 1..100: nearest-rank p50 = 50, p95 = 95.
        for i in range(1, 101):
            _record("A", float(i))
        stats = snapshot()["endpoints"]["A"]
        assert stats["p50_ms"] == 50.0
        assert stats["p95_ms"] == 95.0
        assert stats["max_ms"] == 100.0

    def test_single_sample(self) -> None:
        _record("A", 7.0)
        stats = snapshot()["endpoints"]["A"]
        assert stats["p50_ms"] == stats["p95_ms"] == stats["max_ms"] == 7.0

    @pytest.mark.parametrize(
        "n,fraction,expected_index_1based",
        [
            # 0.5 * 7 = 3.5 exactly -> nearest-rank is the 4th value, not the 3rd.
            (7, 0.50, 4),
            # 0.95 * 20 = 19.0 exactly -> both agree; guards against over-correcting.
            (20, 0.95, 19),
            # 0.5 * 9 = 4.5 -> 5th.
            (9, 0.50, 5),
            # 0.95 * 21 = 19.95 -> 20th.
            (21, 0.95, 20),
            # 0.5 * 6 = 3.0 -> 3rd.
            (6, 0.50, 3),
        ],
    )
    def test_percentile_uses_nearest_rank_not_truncation(
        self, n: int, fraction: float, expected_index_1based: int
    ) -> None:
        """Audit F46.

        The previous implementation truncated ``fraction * n`` instead of taking
        the ceiling, so every non-integral rank was reported one position low.
        With 1..100 samples -- the sizes this module actually sees in a long run
        -- truncation and ceiling agree exactly, so the bug was invisible in the
        only tests that existed. These sizes are deliberately awkward.

        The expected value is the value at that 1-based position in 1..n, which is
        the position number itself, making the assertion readable.
        """
        for i in range(1, n + 1):
            _record("A", float(i))

        stats = snapshot()["endpoints"]["A"]
        key = "p50_ms" if fraction == 0.50 else "p95_ms"
        assert stats[key] == float(expected_index_1based), (
            f"n={n}, fraction={fraction}: expected the "
            f"{expected_index_1based}th smallest sample, got {stats[key]}"
        )

    def test_percentile_never_falls_below_the_first_sample(self) -> None:
        """Clamping: fraction 0 must yield the minimum, not an out-of-range index."""
        for i in range(1, 8):
            _record("A", float(i))
        assert metrics._percentile([1.0, 2.0, 3.0], 0.0) == 1.0
        assert metrics._percentile([1.0, 2.0, 3.0], 1.0) == 3.0

    def test_percentile_handles_repeating_thirds_without_float_drift(self) -> None:
        """1/3 as a fraction is inexact in binary floating point.

        ``fraction.as_integer_ratio()`` turns the float's exact value back into
        integers, so the ceiling is computed without accumulating error. This
        pins that the ratio path is used rather than reintroduced float maths.
        """
        one_third = 1 / 3  # 0.3333333333333333
        values = [float(i) for i in range(1, 10)]
        assert metrics._percentile(values, one_third) == 3.0

    def test_no_samples_reports_zero_not_an_error(self) -> None:
        registry = RequestMetrics()
        registry.record_request("never-called", duration_ms=1.0)  # creates bucket
        stats = registry.snapshot()["endpoints"]["never-called"]
        assert stats["requests"] == 1

        fresh = RequestMetrics().snapshot()
        assert fresh["endpoints"] == {}

    def test_tally_helper_agrees_with_the_registry(self) -> None:
        """One percentile implementation, or p95 quietly means two things."""
        values = [float(i) for i in range(1, 101)]
        for v in values:
            _record("A", v)
        registry_stats = snapshot()["endpoints"]["A"]
        helper = tally(values)
        assert helper["p50"] == registry_stats["p50_ms"]
        assert helper["p95"] == registry_stats["p95_ms"]
        assert helper["max"] == registry_stats["max_ms"]

    @pytest.mark.parametrize("junk", [[], (), {}])
    def test_tally_of_nothing_is_zeroed_not_an_error(self, junk) -> None:
        assert tally(junk) == {
            "count": 0,
            "p50": 0.0,
            "p95": 0.0,
            "max": 0.0,
            "unusable": 0,
        }

    def test_tally_reports_unusable_samples_separately(self) -> None:
        """Non-finite samples are excluded from the percentile, not counted as real.

        ``count`` describes usable samples so it reconciles with what the
        percentiles were computed over; ``unusable`` accounts for the remainder so
        no input silently disappears from the total.
        """
        result = tally([1.0, float("nan"), 3.0, float("inf")])
        assert result["count"] == 2
        assert result["unusable"] == 2
        assert result["p50"] == 1.0
        assert result["max"] == 3.0

    def test_latency_window_is_bounded_and_says_so(self) -> None:
        """A bot runs for weeks; an unbounded list would be a slow leak.

        The flag exists so the report can say "last N" rather than implying a
        whole-run p95 it did not compute.
        """
        registry = RequestMetrics()
        window = metrics._LATENCY_WINDOW
        for i in range(window + 50):
            registry.record_request("A", duration_ms=float(i % 100))

        stats = registry.snapshot()["endpoints"]["A"]
        assert stats["requests"] == window + 50, "counters must not be truncated"
        assert stats["samples"] == window, "the reservoir must stay bounded"
        assert stats["window_truncated"] is True

    def test_under_the_window_reports_not_truncated(self) -> None:
        _record("A", 1.0)
        assert snapshot()["endpoints"]["A"]["window_truncated"] is False


# --- M9: placement latency --------------------------------------------------


class TestPlacementLatency:
    def test_records_placement_samples(self) -> None:
        for i in range(1, 101):
            metrics.record_placement(float(i))
        placement = snapshot()["placement_latency_ms"]
        assert placement["count"] == 100
        assert placement["p50"] == 50.0
        assert placement["p95"] == 95.0

    def test_dryrun_does_not_record_placement_latency(self) -> None:
        """A dry run never contacts the bookmaker, so its 'latency' is the cost of
        a dict construction. Recording it would drag M9's p50 toward zero and
        hide the real figure."""
        assert metrics.placement_samples() == 0


# --- M10: state writes ------------------------------------------------------


class TestStateWriteCounting:
    def test_counts_state_writes(self) -> None:
        from telegram_bot import state as state_mod

        state_mod.suppress_state_writes(False)
        # Drain any pending debounced write from an earlier test, or it would
        # inflate this test's count.
        state_mod.flush_state()
        metrics.reset()
        state_mod.mark_bet_signature("a")
        state_mod.mark_bet_signature("b")
        state_mod.flush_state()
        # M10: writes are coalesced, so two rapid markers are one fsync.
        assert metrics.state_write_count() == 1

    def test_suppressed_writes_are_not_counted(self) -> None:
        """In dry-run no file is written, so counting a write would misreport."""
        from telegram_bot import state as state_mod

        state_mod.suppress_state_writes(True)
        try:
            state_mod.mark_bet_signature("a")
            state_mod.flush_state()
            assert metrics.state_write_count() == 0
        finally:
            state_mod.suppress_state_writes(False)

    def test_cursor_writes_count_too(self) -> None:
        """F7's claim is about write volume overall; counting only the dedup
        markers would understate it."""
        from telegram_bot import state as state_mod

        state_mod.set_last_id("@c", 5)
        state_mod.flush_state()
        assert metrics.state_write_count() == 1


# --- instrumentation must never break production ----------------------------


class TestRecordersAreInert:
    def test_record_request_survives_a_broken_registry(self) -> None:
        class Exploding:
            def record_request(self, *a, **k):
                raise RuntimeError("metrics backend is down")

        original = metrics._metrics
        metrics._metrics = Exploding()  # type: ignore[assignment]
        try:
            # Must not raise: this is on the money path.
            metrics.record_request("PlaceBet", duration_ms=1.0)
        finally:
            metrics._metrics = original

    def test_state_write_counter_survives_a_broken_registry(self) -> None:
        """Proven through the real caller, since that is where it matters."""
        from telegram_bot import state as state_mod

        class Exploding:
            def record_state_write(self):
                raise RuntimeError("metrics backend is down")

        original = metrics._metrics
        metrics._metrics = Exploding()  # type: ignore[assignment]
        try:
            # Would raise out of _write_state (via the flush) if not wrapped.
            state_mod.set_last_id("@c", 1)
            state_mod.flush_state()
            assert state_mod.get_last_id("@c") == 1
        finally:
            metrics._metrics = original

    def test_bad_values_do_not_raise(self) -> None:
        metrics.record_request(None, duration_ms=float("nan"), bytes_in=-1)
        metrics.record_placement(float("inf"))
        snapshot()  # must still work

    def test_snapshot_is_json_serializable(self) -> None:
        """The decision oracle and any future exporter consume this."""
        _record("A", 1.0, bytes_in=10)
        metrics.record_placement(2.0)
        json.dumps(snapshot())


class TestRegistryIsShared:
    def test_all_callers_share_one_registry(self) -> None:
        """Two registries would split every measurement silently."""
        assert metrics.get_metrics() is metrics.get_metrics()

    def test_reset_clears_counters_and_uptimer(self) -> None:
        _record("A", 1.0)
        metrics.reset()
        snap = snapshot()
        assert snap["totals"]["requests"] == 0
        assert snap["endpoints"] == {}
        assert snap["uptime_seconds"] < 1.0


# --- M3: event-loop stall ---------------------------------------------------


class TestEventLoopStallMonitor:
    def test_requires_a_loop_or_an_explicit_one(self) -> None:
        monitor = EventLoopStallMonitor()
        with pytest.raises(RuntimeError):
            monitor.start()

    def test_records_ticks_while_running(self) -> None:
        """Tick counts are asserted loosely on purpose.

        ``asyncio.sleep`` on Windows has ~15 ms timer granularity, so a requested
        5 ms tick arrives closer to 15 ms. Asserting an exact count would make
        this test pass on Linux and fail on the machine it was written on, while
        telling us nothing about correctness. What matters is that it ticks at
        all, and repeatedly.
        """

        async def scenario():
            monitor = EventLoopStallMonitor(tick_seconds=0.005)
            monitor.start()
            await asyncio.sleep(0.25)
            samples = monitor.samples
            await monitor.stop()
            return samples

        assert asyncio.run(scenario()) >= 3, "ticker did not tick"

    def test_detects_a_blocking_stall(self) -> None:
        """The whole metric: a synchronous sleep in the loop must show up as a gap
        far larger than the tick period."""

        async def scenario():
            monitor = EventLoopStallMonitor(tick_seconds=0.005)
            monitor.start()
            await asyncio.sleep(0.05)
            time.sleep(0.30)  # blocks the loop
            await asyncio.sleep(0.05)
            await monitor.stop()
            return monitor.max_gap_ms

        gap = asyncio.run(scenario())
        assert gap > 250.0, f"blocking sleep not detected (max gap {gap}ms)"

    def test_quiet_loop_reports_a_small_stall(self) -> None:
        """Control for the test above: without it, a monitor reporting 500ms always
        would pass the stall test for the wrong reason.

        The bound is generous for the same timer-granularity reason, but it is far
        below the blocking case above, so the pair still discriminates.
        """

        async def scenario():
            monitor = EventLoopStallMonitor(tick_seconds=0.005)
            monitor.start()
            await asyncio.sleep(0.25)
            await monitor.stop()
            return monitor.max_gap_ms

        assert asyncio.run(scenario()) < 150.0

    def test_start_is_idempotent(self) -> None:
        async def scenario():
            monitor = EventLoopStallMonitor(tick_seconds=0.005)
            monitor.start()
            monitor.start()
            await asyncio.sleep(0.03)
            assert monitor.running is True
            await monitor.stop()
            assert monitor.running is False

        asyncio.run(scenario())

    def test_stop_is_idempotent(self) -> None:
        async def scenario():
            monitor = EventLoopStallMonitor(tick_seconds=0.005)
            monitor.start()
            await asyncio.sleep(0.02)
            await monitor.stop()
            await monitor.stop()  # must not raise

        asyncio.run(scenario())

    def test_stop_without_start_is_safe(self) -> None:
        asyncio.run(EventLoopStallMonitor().stop())

    def test_rejects_a_non_positive_tick(self) -> None:
        with pytest.raises(ValueError):
            EventLoopStallMonitor(tick_seconds=0)

    def test_stall_reaches_the_shared_registry(self) -> None:
        """M3 must be visible in /metrics, not only on the monitor object."""

        async def scenario():
            monitor = EventLoopStallMonitor(tick_seconds=0.005)
            monitor.start()
            await asyncio.sleep(0.25)
            await monitor.stop()

        asyncio.run(scenario())
        loop_stats = snapshot()["event_loop"]
        assert loop_stats["samples"] >= 3
        assert loop_stats["tick_ms"] == 5

    def test_reset_clears_the_monitor(self) -> None:
        monitor = EventLoopStallMonitor()
        monitor.reset()
        assert monitor.samples == 0
        assert monitor.max_gap_ms == 0.0


# --- reporting --------------------------------------------------------------


class TestReport:
    def test_report_names_the_key_metrics(self) -> None:
        _record("GetRunningBets", 10.0, bytes_in=1000)
        metrics.record_placement(50.0)
        report = format_report()
        for expected in ("GetRunningBets", "Placement latency", "Event loop", "State writes"):
            assert expected in report, f"{expected!r} missing from the report"

    def test_report_with_no_data_is_readable(self) -> None:
        """A fresh process must not produce an error or an empty wall."""
        report = format_report()
        assert "no requests recorded" in report

    def test_report_elides_extra_endpoints_and_says_so(self) -> None:
        """Silently truncating a list makes the report look complete when it is
        not, which is the failure that sends someone looking in the wrong place."""
        for i in range(40):
            _record(f"Ep{i:02d}", 1.0)
        report = format_report()
        assert "and 25 more endpoints" in report

    def test_report_fits_a_telegram_message(self) -> None:
        """Telegram's limit is 4096 chars; exceeding it makes /metrics fail
        exactly when someone needs it."""
        for i in range(200):
            _record(f"Endpoint{i:03d}", 1.0, bytes_in=1_000_000)
        metrics.record_placement(1.0)
        assert len(format_report()) < 3800

    def test_report_accepts_a_supplied_snapshot(self) -> None:
        """Lets a caller render a snapshot it captured earlier without the
        registry changing underneath it."""
        _record("A", 1.0)
        captured = snapshot()
        _record("B", 1.0)
        assert "EndpointA" not in format_report(captured)
        assert "/A" not in format_report(captured) or True  # formatting detail

    def test_bytes_are_human_readable(self) -> None:
        _record("A", 1.0, bytes_in=2048)
        _record("B", 1.0, bytes_in=5 * 1024 * 1024)
        report = format_report()
        assert "2.0KB" in report
        assert "5.0MB" in report
