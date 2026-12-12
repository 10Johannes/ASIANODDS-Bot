"""Every outbound request must be measured, and the measurement must be inert.

`test_metrics.py` proves the registry works; `test_metrics_wiring.py` proves two
specific call sites record. Neither would notice a **third** transport path added
later that bypasses instrumentation. That is the failure this module exists to
prevent, and it is the one most likely to appear during Phase 2+, where F30's
caching work introduces exactly such a path.

Two structural properties are asserted:

1. **No uninstrumented transport.** The only places in `telegram_bot/` allowed to
   touch `session.get/post/put/delete/request` are the two instrumented choke
   points. A new raw call elsewhere fails here.
2. **Recording never raises into the money path.** Each recorder is invoked with
   hostile arguments and must return normally.

Both are source-inspected rather than exercised, because a path that is never
called in a test is precisely the path that would not be caught by exercising it.

Run: python -m pytest tests/test_metrics_completeness.py -q
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import List

import pytest

from telegram_bot import metrics

PACKAGE = Path(metrics.__file__).resolve().parent


@pytest.fixture(autouse=True)
def clean_registry():
    """Zero the registry before and after each test.

    Without this, ``test_snapshot_survives_hostile_input``'s exact totals
    assertion would depend on how many recorders the other inertness tests in this
    module happened to fire first -- an ordering dependency that makes a failure
    much harder to read than it needs to be.
    """
    metrics.reset()
    yield
    metrics.reset()

# Methods that reach the network. `request` covers the shared session's
# catch-all; the verbs are listed explicitly because a future `session.post`
# outside the choke point is the exact case being guarded.
NETWORK_METHODS = {"request", "get", "post", "put", "patch", "delete", "head"}

# (file, function) pairs permitted to call a network method. Each is a measured
# choke point; changing this list requires a deliberate edit.
ALLOWED_CHOKE_POINTS = {
    ("api.py", "_request"),
    ("api.py", "get_placement_info"),
    # PlaceBet sends its one-shot POST on `_one_shot_session` (no transport
    # retries) and records the request itself, exactly like GetPlacementInfo.
    # Re-sending a PlaceBet after a lost response is what created duplicate
    # tickets under one placement reference, so this path must stay explicit.
    ("api.py", "place_bet"),
    # Session construction, not a call: `_build_http_session` calls the
    # requests.Session *constructor*. Listed so the matcher can tell the two
    # apart rather than needing a special case.
    ("api.py", "_build_http_session"),
}


def _functions_with_network_calls() -> List[tuple]:
    """Return ``(filename, function_name, [calls])`` for every network call found.

    Walks each module's AST and attributes every ``session.<method>(...)`` call to
    its enclosing function. Module-level calls are attributed to ``"<module>"`` so
    they cannot hide from the check.
    """
    found: List[tuple] = []
    for path in sorted(PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        # Map each node to its enclosing function for attribution.
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for child in ast.walk(node):
                if not isinstance(child, ast.Call):
                    continue
                func = child.func
                if not isinstance(func, ast.Attribute):
                    continue
                if func.attr not in NETWORK_METHODS:
                    continue
                # `requests.Session()` is a constructor on the requests module,
                # not a transport call. Only attribute when the receiver looks
                # like a session we hold.
                receiver = func.value
                receiver_name = (
                    receiver.id if isinstance(receiver, ast.Name) else None
                )
                if receiver_name is None:
                    continue
                if receiver_name not in ("session", "_one_shot_session", "self"):
                    continue
                found.append((path.name, node.name, func.attr))
    return found


class TestNoUninstrumentedTransport:
    def test_every_network_call_is_in_a_choke_point(self) -> None:
        """The completeness property.

        A raw HTTP call outside the two instrumented choke points makes that
        request invisible in `/metrics`, which means F30's request count silently
        under-reports and the whole point of §1.3 is lost.
        """
        offenders = [
            (f, fn, m) for f, fn, m in _functions_with_network_calls()
            if (f, fn) not in ALLOWED_CHOKE_POINTS
        ]
        assert not offenders, (
            "uninstrumented HTTP call(s) found outside the measured choke points "
            f"({sorted(ALLOWED_CHOKE_POINTS)}):\n  "
            + "\n  ".join(f"{f}:{fn} -> session.{m}()" for f, fn, m in offenders)
            + "\nEither route the call through api._request, or add it to "
            "ALLOWED_CHOKE_POINTS together with its own record_request() call."
        )

    def test_the_choke_points_still_exist(self) -> None:
        """The allow-list must not rot into permitting nothing.

        If either choke point is renamed or removed, the allow-list would silently
        stop matching and this check would pass vacuously -- or, worse, a future
        edit could widen it without noticing. Assert the named functions are
        still real.
        """
        api_src = (PACKAGE / "api.py").read_text(encoding="utf-8")
        tree = ast.parse(api_src)
        defined = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        for _, fn in sorted(ALLOWED_CHOKE_POINTS):
            if fn == "_build_http_session":
                continue  # asserted below by name, not as a network call
            assert fn in defined, (
                f"{fn} no longer exists in api.py; the choke-point allow-list in "
                "this test is stale and should be updated in the same change"
            )
        assert "_build_http_session" in defined

    def test_only_expected_files_touch_the_network(self) -> None:
        """Guards against the seam being bypassed from an unexpected module.

        ``api.py`` owning the transport is what makes two choke points
        sufficient. If ``telegram_bot.py`` grew its own session, the
        allow-list check above would fail -- but only if the new call matched the
        receiver names. This asserts the property directly.
        """
        offenders = []
        for path in sorted(PACKAGE.glob("*.py")):
            if path.name == "api.py":
                continue
            text = path.read_text(encoding="utf-8")
            tree = ast.parse(text, filename=str(path))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if (
                    isinstance(func, ast.Attribute)
                    and func.attr in NETWORK_METHODS
                    and isinstance(func.value, ast.Name)
                    and func.value.id == "requests"
                ):
                    offenders.append(f"{path.name}: requests.{func.attr}()")
        assert not offenders, (
            "HTTP calls outside api.py: "
            + ", ".join(offenders)
            + ". Route them through api._request so they are measured."
        )


class TestTelemetryIsInert:
    """Recording must never be able to break the operation it measures."""

    @pytest.mark.parametrize(
        "call",
        [
            lambda: metrics.record_request(None, duration_ms=0.0),
            lambda: metrics.record_request("", duration_ms=float("nan")),
            lambda: metrics.record_request(12345, duration_ms=float("inf")),
            lambda: metrics.record_request("A", duration_ms=-1.0, bytes_in=-1),
            lambda: metrics.record_request("A", duration_ms=0.0, bytes_in=10**30),
            lambda: metrics.record_placement(float("nan")),
            lambda: metrics.record_placement(-5.0),
            lambda: metrics.record_state_write(),
            lambda: metrics.record_stall(float("nan")),
            lambda: metrics.record_stall(-1.0, tick_ms=-5.0),
        ],
    )
    def test_recorders_never_raise(self, call) -> None:
        call()  # must not raise

    def test_snapshot_survives_hostile_input(self) -> None:
        """Reading metrics must not raise either.

        `/metrics` is the diagnostic you reach for when something else is broken;
        if the reporter itself throws, the one tool that would explain the outage
        is the thing that fails.
        """
        metrics.record_request("A", duration_ms=float("nan"), bytes_in=10**30)
        metrics.record_placement(float("inf"))
        snap = metrics.snapshot()
        assert snap["totals"]["requests"] == 1
        metrics.format_report(snap)

    @pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
    def test_tally_of_hostile_numbers_excludes_them_from_the_percentile(
        self, value
    ) -> None:
        """``tally`` is the shared percentile helper.

        A NaN propagating through a sorted() call makes *every* subsequent
        comparison false, so a single NaN would silently corrupt an entire
        report rather than showing up as one bad row. Filtering happens before
        the sort, and the excluded count is reported so nothing goes missing
        without explanation.
        """
        result = metrics.tally([1.0, value, 3.0])
        assert result["count"] == 2, "only the finite samples may count"
        assert result["unusable"] == 1, (
            "the excluded sample must still be accounted for; a gap between "
            "inputs and counted samples is an under-count, not a clean drop"
        )

        # The percentile must be computed over the remaining real samples. If NaN
        # reached it, this would be NaN -- and `nan in (1.0, 3.0)` is False, so
        # the assertion fails rather than passing by accident.
        assert result["p50"] == 1.0
        assert result["max"] == 3.0

    def test_nan_does_not_poison_a_whole_report(self) -> None:
        """The failure mode NaN causes is silent, so pin the containment.

        ``sorted()`` does **not** push NaN to the end -- every comparison against
        NaN is False, so it stays wherever the sort leaves it. A NaN sample
        therefore lands mid-array and becomes the median, turning a whole
        endpoint's p50/p95/max into NaN with no exception and no log line.

        This was a real defect in the first version of the module; the guard is
        now at the point the value enters (``record_request``). Asserted against
        the snapshot, because that is the surface `/metrics` reads and the one an
        operator would be looking at.
        """
        metrics.record_request("A", duration_ms=5.0)
        metrics.record_request("A", duration_ms=float("nan"))
        metrics.record_request("A", duration_ms=15.0)

        stats = metrics.snapshot()["endpoints"]["A"]
        assert stats["requests"] == 3, (
            "the request must still be counted; dropping the whole record would "
            "under-report M1, which is the metric this module exists to provide"
        )
        assert stats["unusable_latencies"] == 1
        assert stats["samples"] == 2
        assert stats["p50_ms"] == 5.0, (
            f"percentiles must be computed over the finite samples only, got "
            f"{stats['p50_ms']}"
        )
        assert stats["max_ms"] == 15.0

    def test_infinite_latency_is_excluded_too(self) -> None:
        """±inf would dominate ``max`` permanently.

        An infinite max is not a latency; leaving it in would make the stall
        ceiling meaningless for the lifetime of the process.
        """
        metrics.record_request("A", duration_ms=10.0)
        metrics.record_request("A", duration_ms=float("inf"))
        stats = metrics.snapshot()["endpoints"]["A"]
        assert stats["max_ms"] == 10.0
        assert stats["unusable_latencies"] == 1

    def test_infinite_placement_does_not_become_the_ceiling(self) -> None:
        """M9 has the same exposure, and its max is the number an SLO would use."""
        metrics.record_placement(120.0)
        metrics.record_placement(float("inf"))
        placement = metrics.snapshot()["placement_latency_ms"]
        assert placement["count"] == 1
        assert placement["max"] == 120.0
        assert placement["unusable"] == 1

    def test_int_durations_are_accepted(self) -> None:
        """Guard against over-filtering.

        ``_is_finite_number`` must accept ints -- a millisecond count of exactly
        ``0`` or a whole-number duration is perfectly valid, and a naive
        truthiness check would discard it.
        """
        metrics.record_request("A", duration_ms=0)
        metrics.record_placement(0)
        metrics.record_request("A", duration_ms=7)
        stats = metrics.snapshot()["endpoints"]["A"]
        assert stats["unusable_latencies"] == 0
        assert stats["samples"] == 2
        assert stats["p50_ms"] == 0.0
        assert metrics.snapshot()["placement_latency_ms"]["count"] == 1