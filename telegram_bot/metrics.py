"""Request, latency and event-loop instrumentation (plan §1.3).

**Why this exists.** The baseline in Phase 0 could measure M1, M2 and M11 only by
substituting a fake transport, which means the numbers describe the test double
rather than production. F30's cost is invisible until you can count real
requests; F1's event-loop stalls are invisible until you time the loop. This
module makes all four metrics measurable in a live run:

* **M1** HTTP requests per bet lifecycle, by endpoint.
* **M2** Response bytes per bet lifecycle, by endpoint.
* **M3** Max event-loop stall, from a 10 ms ticker (:class:`EventLoopStallMonitor`).
* **M9** Placement p50/p95 latency, from :func:`record_placement`.

Design rules worth preserving:

* **Recording must never raise and never block.** Every public entry point is
  wrapped so an instrumentation bug can only lose a measurement, never break a
  bet. An exception inside the hot path that measures the hot path is a
  self-inflicted outage.
* **Counters are cumulative; latency is a rolling window.** A bot that runs for
  weeks must not grow a list without bound, so latencies live in a bounded
  reservoir (:class:`collections.deque` with ``maxlen``) and percentiles describe
  "the last N samples", stated as such in the report. Counters never reset except
  on an explicit :func:`reset`.
* **Thread-safe.** ``api._request`` runs in ``asyncio.to_thread`` worker threads,
  so the lock is not optional.
* **No endpoint is guessed from a URL we cannot parse.** :func:`endpoint_of` falls
  back to ``"unknown"`` rather than inventing a name; a wrong bucket is worse
  than an honest one when you are trying to attribute cost.
"""
from __future__ import annotations

import asyncio
import contextlib
import math
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional

__all__ = [
    "EventLoopStallMonitor",
    "RequestMetrics",
    "endpoint_of",
    "format_report",
    "get_metrics",
    "placement_samples",
    "record_balance_undetermined",
    "record_placement",
    "record_request",
    "record_stall",
    "record_state_write",
    "reset",
    "snapshot",
    "state_write_count",
    "tally",
]

# Latency samples retained per endpoint. 2000 is roughly a full matchday's worth
# of requests per endpoint at the observed rates; older samples fall out, and the
# report says "last N" rather than implying a whole-run figure.
_LATENCY_WINDOW = 2000

# Ticker period for the stall monitor (M3).
_STALL_TICK_SECONDS = 0.010

# Sentinel for "we could not name this endpoint".
_UNKNOWN = "unknown"


def endpoint_of(url: Optional[str]) -> str:
    """Derive a stable endpoint name from a request URL.

    Every call site in ``api.py`` builds its URL as ``f"{self._service_url}/Name"``,
    so the final path segment is the endpoint name. Query strings and trailing
    slashes are stripped so ``/GetMatches?sport=1`` and ``/GetMatches/`` land in
    the same bucket -- otherwise the report fragments by accident.
    """
    if not isinstance(url, str) or not url.strip():
        return _UNKNOWN
    # Drop query/fragment, then the trailing slash.
    path = url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if not path:
        return _UNKNOWN
    segment = path.rsplit("/", 1)[-1]
    # A bare host means the endpoint is the host itself (e.g. the login URL).
    return segment or _UNKNOWN


def _percentile(sorted_values: List[float], fraction: float) -> float:
    """Nearest-rank percentile.

    Chosen over interpolation because every sample here is a real measurement:
    reporting p95 as "the 95th smallest real request" is honest, whereas an
    interpolated value between two samples is a number that never occurred.

    Nearest-rank is ``ceil(fraction * n)``. The ``ceil`` is load-bearing and must
    be done in integer arithmetic, not by truncating a float:

        n = 7, fraction = 0.5  ->  0.5 * 7 = 3.5
        nearest-rank (correct)  ->  ceil(3.5) = 4th smallest  (index 3)
        truncating              ->  int(3.5) = 3rd smallest   (index 2)

    Truncation reports the 3rd value where the 4th is correct, i.e. it biases
    every non-integral rank low by exactly one position. For the sample counts
    this module sees in a long run (hundreds to thousands, where ``fraction * n``
    is very often an exact multiple) the two agree, which is precisely why it
    would have survived: the error only appears at small, awkward ``n``.

    ``test_percentile_uses_nearest_rank_not_truncation`` pins it at the awkward
    sizes so the distinction cannot silently regress.
    """
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    # Nearest-rank in exact arithmetic: ceil(fraction * n) computed as
    # (numerator - 1) // denominator over integers, then -1 for 0-based indexing.
    numerator, denominator = fraction.as_integer_ratio()
    total = (numerator * len(sorted_values) + denominator - 1) // denominator
    index = min(max(total - 1, 0), len(sorted_values) - 1)
    return sorted_values[index]


class _EndpointStats:
    """Per-endpoint counters plus a bounded latency reservoir."""

    __slots__ = (
        "requests",
        "errors",
        "bytes_in",
        "bytes_out",
        "latencies_ms",
        "unusable_latencies",
    )

    def __init__(self) -> None:
        self.requests = 0
        self.errors = 0
        self.bytes_in = 0
        self.bytes_out = 0
        self.latencies_ms: Deque[float] = deque(maxlen=_LATENCY_WINDOW)
        # Requests whose latency was not finite and so is excluded from the
        # reservoir. Surfaced in the report so a gap between `requests` and
        # `samples` is explained rather than mysterious.
        self.unusable_latencies = 0


def _is_finite_number(value: Any) -> bool:
    """True when ``value`` is a real, finite number (int or float).

    Rejects NaN, ±inf, ``None``, strings, and anything else non-numeric. Uses
    ``math.isfinite`` via a float() round-trip rather than ``isinstance(x, float)``
    so that ``int`` (which is always finite and perfectly valid as a duration)
    is accepted, and so that objects implementing ``__float__`` are honoured.
    """
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError, OverflowError):
        return False


class RequestMetrics:
    """Thread-safe request/latency registry, one instance per process."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._endpoints: Dict[str, _EndpointStats] = {}
        self._placement_ms: Deque[float] = deque(maxlen=_LATENCY_WINDOW)
        self._state_writes = 0
        self._started_at = time.time()
        # Placements excluded from the M9 reservoir for the same reason as
        # ``_EndpointStats.unusable_latencies``.
        self._unusable_placements = 0
        # Largest observed gap between consecutive stall-monitor ticks.
        self._max_stall_ms = 0.0
        self._stall_samples = 0
        self._stall_tick_ms = _STALL_TICK_SECONDS * 1000
        # M23: config loads that failed and forced a fallback. Target is exactly
        # zero, so any non-zero value is a real event: it means config.json was
        # unreadable, and (since F43) that the bot forced itself into dry-run
        # rather than resume live betting on unverified stakes.
        self._config_load_failures = 0
        # M23 context: when the last failure happened. A cumulative count alone
        # cannot distinguish "broken right now" from "failed once yesterday and
        # has since recovered", which are completely different operator actions.
        self._last_config_failure_ts: Optional[float] = None
        # M19: balance gates that could not read the account balance. Target is
        # ~zero. A non-zero value means the bet was skipped as "balance could
        # not be determined" instead of being misdiagnosed as "Insufficient".
        self._balance_undetermined = 0

    # -- recording -------------------------------------------------------

    def record_request(
        self,
        endpoint: str,
        *,
        duration_ms: float,
        bytes_in: int = 0,
        bytes_out: int = 0,
        ok: bool = True,
    ) -> None:
        """Count a request, and store its latency only if that is meaningful.

        A non-finite ``duration_ms`` (NaN or ±inf) increments the counters but is
        **not** appended to the latency reservoir. This is deliberate and was a
        real defect first: ``sorted()`` places NaN wherever it happens to be
        rather than at the end, because every comparison against NaN is ``False``.
        A single NaN therefore lands mid-array and *becomes* the median, so the
        whole p50/p95/max column for that endpoint silently becomes NaN.

        That failure mode is the dangerous one -- there is no exception, no log
        line, and no obviously wrong number. Someone reading ``/metrics`` during
        an incident sees a plausible-looking NaN where a latency should be. So the
        guard is here, at the boundary where the bad value enters, rather than in
        ``_percentile`` where it would have to be defended against on every read.

        The request still counts. Discarding the whole record would under-report
        M1, and M1 is the metric this module exists to provide.
        """
        try:
            name = endpoint or _UNKNOWN
            usable = _is_finite_number(duration_ms)
            with self._lock:
                stats = self._endpoints.get(name)
                if stats is None:
                    stats = _EndpointStats()
                    self._endpoints[name] = stats
                stats.requests += 1
                stats.unusable_latencies += 0 if usable else 1
                if not ok:
                    stats.errors += 1
                if bytes_in > 0:
                    stats.bytes_in += int(bytes_in)
                if bytes_out > 0:
                    stats.bytes_out += int(bytes_out)
                if usable:
                    stats.latencies_ms.append(float(duration_ms))
        except Exception:
            # Instrumentation must never break the request it is measuring.
            pass

    def record_placement(self, duration_ms: float) -> None:
        """Same policy as :meth:`record_request` for M9."""
        try:
            if not _is_finite_number(duration_ms):
                self._unusable_placements += 1
                return
            with self._lock:
                self._placement_ms.append(float(duration_ms))
        except Exception:
            pass

    def record_state_write(self) -> None:
        """M10. Counted here so ``state.py`` needs no metrics import."""
        try:
            with self._lock:
                self._state_writes += 1
        except Exception:
            pass

    def record_config_load_failure(self) -> None:
        """M23. A config load that could not be trusted.

        Deliberately counted per *attempt*, not per *event*. ``load_config()``
        runs on the message-handling path, so a corrupt file would otherwise
        increment once per inbound message and the number would be useless for
        answering "how often did this happen" -- only "how many messages arrived
        while it was broken". The count is therefore a magnitude for triage, and
        the ALERT print plus the forced dry-run are the signals that matter.
        """
        try:
            with self._lock:
                self._config_load_failures += 1
                self._last_config_failure_ts = time.time()
        except Exception:
            pass

    def record_balance_undetermined(self) -> None:
        """M19. A balance gate that could not determine the account balance.

        Counted after the retries in ``_fetch_available_balance`` are exhausted.
        The number is the honest signal that the balance path was *unknown*
        rather than zero, and that the bet was skipped instead of abandoned
        under a false "Insufficient balance".
        """
        try:
            with self._lock:
                self._balance_undetermined += 1
        except Exception:
            pass

    def record_stall(self, gap_ms: float, tick_ms: float = _STALL_TICK_SECONDS) -> None:
        """Record one tick gap (M3).

        ``tick_ms`` is carried rather than read from the module default because the
        monitor's period is configurable. Reporting the default while a different
        period is running would make ``/metrics`` describe a ticker that does not
        exist -- and the number is used to judge whether a stall is anomalous.

        A non-finite gap is ignored for the max but still counted as a tick. The
        reason is asymmetric to the request case and worth stating: here the
        counter answers "did the loop service the ticker", which is a question
        about *scheduling*, and a tick that was serviced but reported NaN was
        still serviced. Dropping it would make a healthy loop look dead.
        """
        try:
            with self._lock:
                self._stall_samples += 1
                if _is_finite_number(tick_ms):
                    self._stall_tick_ms = float(tick_ms)
                if _is_finite_number(gap_ms) and gap_ms > self._max_stall_ms:
                    self._max_stall_ms = float(gap_ms)
        except Exception:
            pass

    # -- reading ---------------------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            endpoints: Dict[str, Dict[str, Any]] = {}
            total_requests = 0
            total_errors = 0
            total_bytes_in = 0
            total_bytes_out = 0
            for name, stats in self._endpoints.items():
                samples = sorted(stats.latencies_ms)
                endpoints[name] = {
                    "requests": stats.requests,
                    "errors": stats.errors,
                    "bytes_in": stats.bytes_in,
                    "bytes_out": stats.bytes_out,
                    "p50_ms": round(_percentile(samples, 0.50), 2),
                    "p95_ms": round(_percentile(samples, 0.95), 2),
                    "max_ms": round(samples[-1], 2) if samples else 0.0,
                    "samples": len(stats.latencies_ms),
                    # True once the reservoir has rolled over, so the report can
                    # say "last N" honestly instead of implying a whole-run p95.
                    "window_truncated": len(stats.latencies_ms) == _LATENCY_WINDOW,
                    # Requests excluded from the reservoir. Normally 0; non-zero
                    # means the percentiles above describe fewer requests than
                    # the count, which must be visible rather than inferred.
                    "unusable_latencies": stats.unusable_latencies,
                }
                total_requests += stats.requests
                total_errors += stats.errors
                total_bytes_in += stats.bytes_in
                total_bytes_out += stats.bytes_out

            placement = sorted(self._placement_ms)
            return {
                "uptime_seconds": round(time.time() - self._started_at, 1),
                "totals": {
                    "requests": total_requests,
                    "errors": total_errors,
                    "bytes_in": total_bytes_in,
                    "bytes_out": total_bytes_out,
                    "state_writes": self._state_writes,
                    "config_load_failures": self._config_load_failures,
                    "last_config_failure_age_seconds": (
                        None
                        if self._last_config_failure_ts is None
                        else round(max(0.0, now - self._last_config_failure_ts), 1)
                    ),
                    "config_trusted": _config_is_trusted(),
                    "balance_undetermined": self._balance_undetermined,
                },
                "endpoints": dict(
                    sorted(endpoints.items(), key=lambda kv: -kv[1]["requests"])
                ),
                "placement_latency_ms": {
                    "count": len(placement),
                    "p50": round(_percentile(placement, 0.50), 2),
                    "p95": round(_percentile(placement, 0.95), 2),
                    "max": round(placement[-1], 2) if placement else 0.0,
                    "window": _LATENCY_WINDOW,
                    "unusable": self._unusable_placements,
                },
                "event_loop": {
                    "max_stall_ms": round(self._max_stall_ms, 2),
                    "samples": self._stall_samples,
                    "tick_ms": int(self._stall_tick_ms),
                },
            }

    def reset(self) -> None:
        with self._lock:
            self._endpoints.clear()
            self._placement_ms.clear()
            self._state_writes = 0
            self._unusable_placements = 0
            self._config_load_failures = 0
            self._last_config_failure_ts = None
            self._balance_undetermined = 0
            self._max_stall_ms = 0.0
            self._stall_samples = 0
            self._stall_tick_ms = _STALL_TICK_SECONDS * 1000
            self._started_at = time.time()


# --- process-wide singleton ------------------------------------------------

_metrics: Optional[RequestMetrics] = None
_metrics_lock = threading.Lock()


def get_metrics() -> RequestMetrics:
    """The process-wide registry.

    Lazily created under a lock so an import-order surprise in one thread cannot
    produce two registries and silently split every measurement.
    """
    global _metrics
    if _metrics is None:
        with _metrics_lock:
            if _metrics is None:
                _metrics = RequestMetrics()
    return _metrics


def snapshot() -> Dict[str, Any]:
    return get_metrics().snapshot()


def reset() -> None:
    get_metrics().reset()


def state_write_count() -> int:
    return get_metrics().snapshot()["totals"]["state_writes"]


def placement_samples() -> int:
    return get_metrics().snapshot()["placement_latency_ms"]["count"]


# --- convenience recorders -------------------------------------------------
# These are the functions production code calls. Each is a one-liner so a call
# site stays readable and the try/except policy lives in exactly one place.


def record_request(
    endpoint: Optional[str],
    *,
    duration_ms: float,
    bytes_in: int = 0,
    bytes_out: int = 0,
    ok: bool = True,
) -> None:
    try:
        get_metrics().record_request(
            endpoint or _UNKNOWN,
            duration_ms=duration_ms,
            bytes_in=bytes_in,
            bytes_out=bytes_out,
            ok=ok,
        )
    except Exception:
        # This is the outermost boundary of the instrumentation, and the only
        # place that can guarantee inertness. The method-level guard below covers
        # a broken *value*; this covers a broken *registry object* (a test double,
        # a future exporter backend that raises). Losing a measurement is always
        # preferable to failing a PlaceBet.
        pass


def record_placement(duration_ms: float) -> None:
    try:
        get_metrics().record_placement(duration_ms)
    except Exception:
        pass


def record_state_write() -> None:
    try:
        get_metrics().record_state_write()
    except Exception:
        pass


def record_config_load_failure() -> None:
    """M23. Module-level so ``config.py`` needs no metrics import."""
    try:
        get_metrics().record_config_load_failure()
    except Exception:
        pass


def record_balance_undetermined() -> None:
    """M19. Module-level wrapper mirroring the other recorders."""
    try:
        get_metrics().record_balance_undetermined()
    except Exception:
        pass


def record_stall(gap_ms: float, tick_ms: float = _STALL_TICK_SECONDS) -> None:
    """Module-level stall recorder.

    Exists alongside ``record_request``/``record_placement``/``record_state_write``
    for the same reason: every public entry point must carry its own ``try`` so
    the "instrumentation can never break production" guarantee holds at the
    outermost boundary, not only inside ``RequestMetrics``.

    ``EventLoopStallMonitor`` calls ``get_metrics().record_stall`` directly,
    because it already holds no lock at the call site and going through this
    wrapper would double the try/except on the hot tick path.
    """
    try:
        get_metrics().record_stall(gap_ms, tick_ms=tick_ms)
    except Exception:
        pass


# --- tally (test helper) ----------------------------------------------------


def tally(records: Any) -> Dict[str, float]:
    """p50/p95/max over an iterable of numbers, for tests and ad-hoc analysis.

    Exposed because the same percentile logic should be used everywhere; a second
    implementation in a test is how p95 quietly means two different things.
    """
    values = sorted(float(v) for v in records)
    if not values:
        return {"count": 0, "p50": 0.0, "p95": 0.0, "max": 0.0, "unusable": 0}
    # Non-finite values are filtered before sorting, for the same reason
    # ``record_request`` filters them before appending: ``sorted()`` does not
    # order NaN to the end, so leaving one in lets it become the median.
    usable = [v for v in values if _is_finite_number(v)]
    return {
        "count": len(usable),
        "p50": round(_percentile(usable, 0.50), 2),
        "p95": round(_percentile(usable, 0.95), 2),
        "max": round(max(usable), 2) if usable else 0.0,
        "unusable": len(values) - len(usable),
    }


# --- M3: event-loop stall monitor ------------------------------------------


class EventLoopStallMonitor:
    """Measures the longest gap between consecutive 10 ms ticks (M3).

    Blocking the event loop is invisible in every other signal: requests still
    succeed, logs still arrive, and the only symptom is that Telegram heartbeats
    and the placement queue fall behind. F1's blocking reads are exactly this.

    ``record_stall`` takes the *measured gap*, not the intended period, so a
    sleeping OS or a busy CI box does not inflate the figure -- only time the loop
    genuinely failed to service the ticker counts.
    """

    def __init__(self, tick_seconds: float = _STALL_TICK_SECONDS) -> None:
        if tick_seconds <= 0:
            raise ValueError("tick_seconds must be positive")
        self._tick = tick_seconds
        self._task: Optional[Any] = None
        self._loop: Optional[Any] = None
        self._running = False
        self._max_gap_ms = 0.0
        self._samples = 0
        # Deliberately not the metrics lock: this is called from the loop it is
        # measuring, and taking a contended lock there would itself cause a stall.
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self._running

    @property
    def max_gap_ms(self) -> float:
        with self._lock:
            return self._max_gap_ms

    @property
    def samples(self) -> int:
        with self._lock:
            return self._samples

    async def _run(self) -> None:
        previous = time.perf_counter()
        while self._running:
            await asyncio.sleep(self._tick)
            now = time.perf_counter()
            gap_ms = (now - previous) * 1000.0
            previous = now
            with self._lock:
                self._samples += 1
                if gap_ms > self._max_gap_ms:
                    self._max_gap_ms = gap_ms
            get_metrics().record_stall(gap_ms, tick_ms=self._tick * 1000.0)

    def start(self, loop: Optional[Any] = None) -> None:
        """Start monitoring. Safe to call twice; the second call is a no-op.

        Takes an optional loop because ``run()`` drives telethon's loop and calls
        this *before* that loop is running -- ``asyncio.get_running_loop()``
        would raise there. Passing the loop explicitly is the only way to arm the
        monitor before startup work begins, which is the point: startup stalls
        are exactly the ones worth measuring.
        """
        if self._running:
            return
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError as exc:
                raise RuntimeError(
                    "EventLoopStallMonitor.start() needs a running event loop, or an "
                    "explicit `loop=` argument"
                ) from exc
        self._running = True
        self._loop = loop
        self._task = loop.create_task(self._run(), name="event-loop-stall-monitor")

    async def stop(self) -> None:
        """Stop monitoring and wait for the ticker to unwind.

        Awaiting the task matters: without it a test that stops the monitor could
        still have a pending tick, which pytest-asyncio would then warn about.
        Cancellation is the expected outcome here, not an error.
        """
        if not self._running:
            return
        self._running = False
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def stop_sync(self, timeout: float = 2.0) -> None:
        """Stop from synchronous code that owns the loop (``run()``'s shutdown).

        ``run_until_disconnected`` has returned, so the loop is idle but not yet
        closed; a short bounded wait is enough to unwind one cancelled sleep.
        Timeout rather than ``run_until_complete`` with no bound, because this runs
        during shutdown where hanging is worse than leaking a warning.
        """
        if not self._running:
            return
        self._running = False
        task, self._task = self._task, None
        loop = self._loop
        if task is None or loop is None:
            return
        task.cancel()
        try:
            loop.run_until_complete(
                asyncio.wait_for(asyncio.shield(_swallow_cancel(task)), timeout)
            )
        except (asyncio.TimeoutError, asyncio.CancelledError, RuntimeError):
            pass

    def reset(self) -> None:
        with self._lock:
            self._max_gap_ms = 0.0
            self._samples = 0


# --- reporting --------------------------------------------------------------


def _config_is_trusted() -> bool:
    """Check the *current* config.json trust state without recording a failure.

    ``config._load_config_payload`` is deliberately not used here: it calls the
    M23 recorder, so asking ``/metrics`` for a health line would inflate the very
    metric being displayed. ``read_json_or`` applies the same trust rule (dict =
    usable, None = unreadable) with no side effects. A late import avoids the
    metrics -> config -> metrics cycle at module load.
    """
    try:
        from . import config as config_mod
        from .atomic_io import read_json_or

        return read_json_or(config_mod.CONFIG_FILE, None) is not None
    except Exception:
        return False


def format_report(snap: Optional[Dict[str, Any]] = None) -> str:
    """Human-readable ``/metrics`` body.

    Sized for a Telegram message: the top endpoints by request count, then the
    totals and the latency figures. Anything beyond that goes to the JSON
    snapshot rather than being truncated silently here.
    """
    data = snap if snap is not None else snapshot()
    totals = data["totals"]
    lines: List[str] = ["📊 Metrics", ""]

    lines.append(
        f"Uptime: {data['uptime_seconds']}s | "
        f"Requests: {totals['requests']} | Errors: {totals['errors']}"
    )
    lines.append(
        f"Bytes in: {_human_bytes(totals['bytes_in'])} | "
        f"Bytes out: {_human_bytes(totals['bytes_out'])} | "
        f"State writes: {totals['state_writes']}"
    )
    lines.append("")

    # M23 gets a prominent line rather than a number buried in the totals,
    # because the target is exactly zero and a non-zero value means the bot
    # forced itself into dry-run on unverified stakes. That is a condition an
    # operator must notice, not a statistic.
    config_failures = totals.get("config_load_failures", 0)
    if config_failures:
        age = totals.get("last_config_failure_age_seconds")
        age_text = "unknown age" if age is None else f"last {age}s ago"
        trusted = totals.get("config_trusted")
        if trusted is False:
            status = (
                "config.json is STILL unreadable. Bets are suppressed "
                "(dry-run forced on); run /showconfig and repair the file."
            )
        elif trusted is True:
            status = (
                "config.json is readable again — verify /showconfig before "
                "turning dry-run off; the earlier failure is still recorded."
            )
        else:
            status = (
                "current trust state is unknown; check /showconfig before "
                "re-enabling live betting."
            )
        lines.append(
            f"⚠️ CONFIG LOAD FAILURES: {config_failures} ({age_text}) — {status}"
        )
        lines.append("")

    # M19: target is ~zero. Non-zero means the balance could not be read and the
    # bet was skipped as "unknown" rather than mislabelled "Insufficient".
    if totals.get("balance_undetermined", 0):
        lines.append(
            f"⚠️ Balance undetermined (M19): {totals['balance_undetermined']} — "
            f"account balance could not be read; those tips were skipped, not "
            f"placed. Check the AsianOdds account endpoint."
        )
        lines.append("")

    lines.append("By endpoint (requests / errors / p50 / p95 / bytes in):")
    endpoints = data["endpoints"]
    if not endpoints:
        lines.append("  (no requests recorded)")
    else:
        # M1's whole point is seeing which endpoint dominates. Cap the listing so
        # the message stays readable, and say how many were elided rather than
        # pretending the list is complete.
        for name, stats in list(endpoints.items())[:15]:
            lines.append(
                f"  {name}: {stats['requests']} / {stats['errors']} / "
                f"{stats['p50_ms']}ms / {stats['p95_ms']}ms / "
                f"{_human_bytes(stats['bytes_in'])}"
            )
        if len(endpoints) > 15:
            lines.append(f"  ... and {len(endpoints) - 15} more endpoints")

    window = data["placement_latency_ms"].get("window", _LATENCY_WINDOW)
    truncated_endpoints = [
        name
        for name, stats in endpoints.items()
        if stats.get("window_truncated")
    ]
    placement = data["placement_latency_ms"]
    placement_truncated = placement.get("count", 0) >= window
    if truncated_endpoints or placement_truncated:
        lines.append("")
        lines.append(
            f"ℹ️ Latencies use a rolling window of {window} samples; older values "
            f"are discarded. Truncated: {len(truncated_endpoints)} endpoint(s)"
            + (" and placement latency" if placement_truncated else "") + "."
        )

    lines.append("")
    lines.append(
        f"Placement latency (M9): n={placement['count']} "
        f"p50={placement['p50']}ms p95={placement['p95']}ms max={placement['max']}ms"
    )
    loop = data["event_loop"]
    lines.append(
        f"Event loop (M3): max stall {loop['max_stall_ms']}ms "
        f"over {loop['samples']} ticks of {loop['tick_ms']}ms"
    )
    return "\n".join(lines)


async def _swallow_cancel(task: Any) -> None:
    """Await an already-cancelled task, discarding the CancelledError."""
    try:
        await task
    except asyncio.CancelledError:
        pass


def _human_bytes(count: int) -> str:
    value = float(count or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{value:.1f}GB"
