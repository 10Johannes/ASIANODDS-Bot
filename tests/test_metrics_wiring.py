"""M1/M2/M9 measured through the REAL transport path (plan §1.3).

``test_metrics.py`` exercises the registry in isolation. These tests prove the
wiring: that ``api._request`` -- the single choke point for ~25 endpoints -- and the
one-shot ``get_placement_info`` post both record, and that dry-run records nothing.

The distinction matters because ``test_metrics.py`` would keep passing if the
recording calls were deleted from ``api.py`` entirely. Only these would notice.

Run: python -m pytest tests/test_metrics_wiring.py -q
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.fakes import FakeResponse, FakeSession
from telegram_bot import metrics
from telegram_bot.api import AsianOddsClient
from telegram_bot.betting import place_bet
from telegram_bot.dry_run import is_synthetic_result


@pytest.fixture(autouse=True)
def clean_registry():
    metrics.reset()
    yield
    metrics.reset()


@pytest.fixture
def client() -> AsianOddsClient:
    session = FakeSession()
    c = AsianOddsClient(
        username="metrics",
        password="metrics",
        session=session,
        one_shot_session=session,
    )
    c._ao_token = "t"
    c._ao_key = "k"
    c._service_url = "https://fake.local/api"
    c._is_registered = True
    c._last_activity = float("inf")
    return c


@pytest.fixture
def bet() -> dict:
    return {
        "uuid": "uuid-m",
        "gameId": 42,
        "eventId": 42,
        "gameType": "H",
        "marketTypeId": 1,
        "sportId": 1,
        "odds_name": "HomeOdds",
        "bookie_odds": "ISN:-0.84",
        "stake": 5.0,
        "ao_home": "Arsenal",
        "ao_away": "Chelsea",
        "bet_signature": "sig-m",
    }


class TestSharedSessionIsCounted:
    def test_one_call_is_one_request(self, client) -> None:
        """The baseline claim. If a single API call could register as two, every
        M1 measurement taken from here on would be inflated."""
        client.session.route("GetRunningBets", FakeResponse({"Code": 0, "Result": {"Bets": []}}))

        assert client.get_running_bets() is not None

        snap = metrics.snapshot()
        assert snap["totals"]["requests"] == 1
        assert "GetRunningBets" in snap["endpoints"]

    def test_endpoint_name_is_derived_from_the_url(self, client) -> None:
        client.session.route("GetSports", FakeResponse({"Code": 0, "Result": []}))
        client.get_sports()
        assert "GetSports" in metrics.snapshot()["endpoints"]

    def test_bytes_are_recorded_from_the_response(self, client) -> None:
        """Content-Length is the primary source, so a server-declared size is
        what M2 must report -- not the materialised body, which a streamed
        response may not have."""
        client.session.route(
            "GetRunningBets",
            FakeResponse(
                {"Code": 0, "Result": {"Bets": []}},
                headers={"Content-Length": "2048"},
            ),
        )
        client.get_running_bets()
        stats = metrics.snapshot()["endpoints"]["GetRunningBets"]
        assert stats["bytes_in"] == 2048

    def test_outbound_bytes_are_recorded_for_a_body_request(self, client) -> None:
        """M2's outbound half, measured where bytes actually flow."""
        client.session.route(
            "GetPlacementInfo", FakeResponse({"Code": 0, "Result": {"OddsPlacementData": []}})
        )
        client.get_placement_info(
            game_id=1,
            game_type="H",
            is_full_time=1,
            bookies="ISN",
            market_type_id=0,
            odds_name="HomeOdds",
            sports_type=1,
        )
        assert metrics.snapshot()["totals"]["bytes_out"] > 0

    def test_a_bare_get_records_zero_outbound_bytes(self, client) -> None:
        """``GetRunningBets`` sends no body and no query string.

        Zero is the *correct* number here, and the test exists to say so: an
        all-zero outbound column would otherwise look like broken instrumentation
        rather than an accurate observation about a payload-free GET.
        """
        client.session.route("GetRunningBets", FakeResponse({"Code": 0, "Result": {"Bets": []}}))
        client.get_running_bets()
        assert metrics.snapshot()["endpoints"]["GetRunningBets"]["bytes_out"] == 0
        assert metrics.snapshot()["endpoints"]["GetRunningBets"]["bytes_in"] > 0

    def test_query_parameters_count_as_outbound_bytes(self) -> None:
        """Query strings are the whole payload for a filtered GET.

        Counting only ``json=`` bodies would report every filtered GET as free,
        which is the wrong conclusion when sizing F30's request volume.
        """
        from telegram_bot.api import _estimate_body_bytes

        assert _estimate_body_bytes({"params": {"sport": 1, "market": 2}}) > 0
        assert _estimate_body_bytes({"params": "a=1&b=2"}) == 7
        assert _estimate_body_bytes({"json": {"GameId": 1}}) > 0
        assert _estimate_body_bytes({"data": b"abc"}) == 3
        assert _estimate_body_bytes({}) == 0

    def test_a_failing_request_is_counted_as_an_error(self, client) -> None:
        """A throttle-induced 5xx is exactly the F30 feedback loop. If errors were
        not recorded, the retry storm would be invisible."""
        client.session.route(
            "GetRunningBets", FakeResponse({"Code": -1, "Result": {}}, status_code=503)
        )

        with pytest.raises(Exception):
            client.get_running_bets()

        stats = metrics.snapshot()["endpoints"]["GetRunningBets"]
        assert stats["requests"] == 1
        assert stats["errors"] == 1

    def test_the_401_relogin_retry_is_counted_separately(self, client, monkeypatch) -> None:
        """Each attempt is a real request the server served. Collapsing the retry
        into one count would hide the cost of a de-authorized session -- and F39's
        extra logins are measured in requests."""
        client.session.route(
            "GetRunningBets",
            [
                FakeResponse({"Code": -1, "Result": {}}, status_code=401),
                FakeResponse({"Code": 0, "Result": {"Bets": []}}, status_code=200),
            ],
        )
        monkeypatch.setattr(client, "relogin", lambda: None)

        client.get_running_bets()

        assert len(client.session.calls_to("GetRunningBets")) == 2
        assert metrics.snapshot()["endpoints"]["GetRunningBets"]["requests"] == 2


class TestOneShotPathIsCounted:
    def test_get_placement_info_is_recorded(self, client) -> None:
        """This path deliberately bypasses ``_request`` (bounded timeout, no Retry
        adapter). Without its own hook the single most expensive call in the
        pipeline would not appear in /metrics at all."""
        client.session.route(
            "GetPlacementInfo",
            FakeResponse({"Code": 0, "Result": {"OddsPlacementData": []}}),
        )

        client.get_placement_info(
            game_id=1,
            game_type="H",
            is_full_time=1,
            bookies="ISN",
            market_type_id=0,
            odds_name="HomeOdds",
            sports_type=1,
        )

        stats = metrics.snapshot()["endpoints"]["GetPlacementInfo"]
        assert stats["requests"] == 1
        assert stats["bytes_out"] > 0

    def test_get_placement_info_error_is_counted(self, client) -> None:
        client.session.route(
            "GetPlacementInfo", FakeResponse({"Code": -1, "Result": {}}, status_code=502)
        )

        with pytest.raises(Exception):
            client.get_placement_info(
                game_id=1,
                game_type="H",
                is_full_time=1,
                bookies="ISN",
                market_type_id=0,
                odds_name="HomeOdds",
                sports_type=1,
            )

        assert metrics.snapshot()["endpoints"]["GetPlacementInfo"]["errors"] == 1


class TestPlacementLatencyWiring:
    def test_a_real_placement_records_latency(self, client, bet) -> None:
        from tests.test_api_seam import accepted_bet

        client.session.route("PlaceBet", accepted_bet())

        place_bet(client, bet)

        placement = metrics.snapshot()["placement_latency_ms"]
        assert placement["count"] == 1
        assert placement["max"] >= 0.0

    def test_dryrun_records_no_placement_latency(self, client, bet) -> None:
        """A dry run never reaches the bookmaker. Recording the cost of building a
        dict would drag M9's p50 toward zero and hide the real figure."""
        client.session.route("PlaceBet", FakeResponse({"Code": 0, "Result": {}}))
        bet["_dry_run"] = True

        result = place_bet(client, bet)

        assert is_synthetic_result(result) is True
        assert metrics.snapshot()["placement_latency_ms"]["count"] == 0

    def test_a_failed_placement_still_records_latency(self, client, bet) -> None:
        """A slow failure is exactly the signal M9 exists to surface; recording
        only successes would hide the worst cases."""
        client.session.route(
            "PlaceBet", FakeResponse({"Code": -1, "Result": {"Err": "no"}}, status_code=500)
        )

        with pytest.raises(Exception):
            place_bet(client, bet)

        assert metrics.snapshot()["placement_latency_ms"]["count"] == 1


class TestDryRunRecordsNoRequests:
    def test_no_api_traffic_is_recorded(self, client, bet) -> None:
        """Dry-run's promise is that nothing goes out. Counting zero requests is
        the machine-checkable form of that promise."""
        from tests.test_api_seam import accepted_bet

        client.session.route("PlaceBet", accepted_bet())
        bet["_dry_run"] = True

        place_bet(client, bet)

        assert metrics.snapshot()["totals"]["requests"] == 0


class TestF30BecomesObservable:
    """The reason this module exists: F30's cost was previously unmeasurable.

    Replicates the Phase 0 finding -- N poll iterations x 4 bet-list fetches -- using
    the real client, so the arithmetic is confirmed against the instrumented code
    rather than against a test double's counter.
    """

    def test_poll_loop_request_count_matches_the_audit(self, client) -> None:
        rows = FakeResponse(
            {"Code": 0, "Result": {"Bets": [], "NonRunningBets": [], "Data": {"Bets": []}}}
        )
        client.session.route("GetRunningBets", rows)
        client.session.route("GetNonRunningBets", rows)
        client.session.route("GetBets", rows)

        # 18 iterations x 4 fetches, per the audit's 5s/90s defaults.
        iterations = 18
        for _ in range(iterations):
            client.get_running_bets()
            client.get_non_running_bets()
            client.get_bets()
            client.get_running_bets()

        snap = metrics.snapshot()
        assert snap["totals"]["requests"] == iterations * 4
        assert snap["totals"]["requests"] == 72

        # The dominant endpoint is visible without reading the code, which is the
        # whole point of the per-endpoint breakdown.
        top = max(snap["endpoints"].items(), key=lambda kv: kv[1]["requests"])
        assert top[0] == "GetRunningBets"
        assert top[1]["requests"] == iterations * 2


class TestStallMonitorIsArmedBeforeStartupWork:
    """M3 must measure the stalls that happen during startup, not just the runtime.

    ``EventLoopStallMonitor.start()`` accepts an explicit ``loop=`` for exactly
    this reason: ``run()`` owns telethon's loop and needs to arm the ticker while
    the loop is not yet running, because ``asyncio.get_running_loop()`` would raise
    there. That parameter exists for one purpose -- to measure the work that
    happens before the long-running steady state.

    ``run_until_complete(send_startup_help())`` is exactly that work:
    ``catch_up_if_needed()`` makes API calls and
    ``_hydrate_channel_rules_aliases()`` reads config, either of which can block the
    loop for seconds.

    Arming the monitor *after* that call -- which is what the first version did --
    left every startup stall unmeasured, while the comment beside it claimed the
    opposite. A metric whose stated coverage is wrong is worse than no metric,
    because it reads as evidence that startup was clean.
    """

    @staticmethod
    def _run_body() -> ast.FunctionDef:
        import telegram_bot.telegram_bot as tb

        tree = ast.parse(Path(tb.__file__).read_text(encoding="utf-8"))
        return next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "run"
        )

    def test_start_precedes_the_first_run_until_complete(self) -> None:
        run_fn = self._run_body()

        start_line: int | None = None
        first_run_until_complete: int | None = None
        for node in ast.walk(run_fn):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            func = node.func
            if (
                func.attr == "start"
                and isinstance(func.value, ast.Name)
                and func.value.id == "_stall_monitor"
            ):
                start_line = node.lineno
            elif func.attr == "run_until_complete":
                # The cleanup call near the end of run() is also a
                # run_until_complete; only the FIRST one is startup work.
                if first_run_until_complete is None:
                    first_run_until_complete = node.lineno

        assert start_line is not None, "run() never arms the stall monitor"
        assert first_run_until_complete is not None, "run() never drives the loop"
        assert start_line < first_run_until_complete, (
            f"the stall monitor is armed at line {start_line}, after startup work "
            f"begins at line {first_run_until_complete}: every startup stall goes "
            f"unmeasured while the code reads as though it is covered"
        )

    def test_start_is_given_the_explicit_loop(self) -> None:
        """Without ``loop=``, arming before the loop runs raises RuntimeError.

        That failure would be loud, so it is not the risk being guarded here --
        but the keyword is the whole reason startup coverage is possible, so losing
        it (e.g. "simplifying" to ``start()``) would break the test above's
        premise by making it unpassable rather than by removing coverage.
        """
        run_fn = self._run_body()
        for node in ast.walk(run_fn):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            func = node.func
            if (
                func.attr == "start"
                and isinstance(func.value, ast.Name)
                and func.value.id == "_stall_monitor"
            ):
                assert [kw.arg for kw in node.keywords] == ["loop"], (
                    "the stall monitor must be armed with an explicit loop=; a bare "
                    "start() before the loop runs raises RuntimeError"
                )
                return
        raise AssertionError("no _stall_monitor.start() call found in run()")

    def test_monitor_is_stopped_after_the_loop_stops(self) -> None:
        """A ticker left pending on a stopped loop leaks a warning and, on restart,
        double-counts. The stop must be reachable."""
        run_fn = self._run_body()
        stop_line: int | None = None
        disconnect_line: int | None = None
        for node in ast.walk(run_fn):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            func = node.func
            if (
                func.attr == "stop_sync"
                and isinstance(func.value, ast.Name)
                and func.value.id == "_stall_monitor"
            ):
                stop_line = node.lineno
            elif func.attr == "run_until_disconnected":
                disconnect_line = node.lineno

        assert stop_line is not None, "run() never stops the stall monitor"
        assert disconnect_line is not None
        assert stop_line > disconnect_line, (
            "the monitor must be stopped after run_until_disconnected() returns, "
            "otherwise the ticker is cancelled against a running loop and its "
            "final sample is lost"
        )
