"""Verification that dry-run interception holds in the REAL pipeline.

``test_dryrun_parity.py`` drives ``betting.place_bet`` directly. This file checks
the wiring: that ``_place_bet_immediately`` and ``_enqueue_or_place`` actually set
the flag, because a correct interception at the wrong layer would still place real
money.

The full coroutine is not driven here -- it needs a Telegram client, the queue,
and sleep-based retry ladders. What is verified is the flag-setting contract at
each entry point, by source inspection plus a live check of the pieces that
matter.

Run: python -m pytest tests/test_dryrun_wiring.py -q
"""
from __future__ import annotations

import ast
import inspect
from pathlib import Path

import pytest

import telegram_bot.telegram_bot as tb
from telegram_bot import state as state_mod
from telegram_bot.config import DEFAULT_CONFIG

SOURCE = Path(tb.__file__)


@pytest.fixture(autouse=True)
def reset_suppression():
    state_mod.suppress_state_writes(False)
    yield
    state_mod.suppress_state_writes(False)


class TestConfigWiring:
    def test_default_config_declares_the_flag(self) -> None:
        assert "placement_dry_run" in DEFAULT_CONFIG

    def test_flag_defaults_to_false(self) -> None:
        """A diagnostic mode must never be the default."""
        assert DEFAULT_CONFIG["placement_dry_run"] is False


class TestEntryPointsSetTheFlag:
    def test_enqueue_bet_placement_exists_and_is_a_coroutine(self) -> None:
        assert inspect.iscoroutinefunction(tb.enqueue_bet_placement)

    def test_place_bet_immediately_exists_and_is_a_coroutine(self) -> None:
        assert inspect.iscoroutinefunction(tb._place_bet_immediately)

    def test_every_placement_entry_point_checks_dry_run(self) -> None:
        """Both reachable entry points must consult the flag.

        ``_place_bet_immediately`` is handed to the queue worker as ``place_fn``
        (telegram_bot.py:688), so the queued path reaches it WITHOUT passing
        through ``enqueue_bet_placement``. If it did not check the flag itself,
        queued bets would place real money during a dry run.
        """
        src = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(src)
        for fn_name in ("enqueue_bet_placement", "_place_bet_immediately"):
            fn = next(
                node
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == fn_name
            )
            calls = [
                n.func.id
                for n in ast.walk(fn)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            ]
            assert "dry_run_enabled" in calls, (
                f"{fn_name} does not consult dry_run_enabled; a path through this "
                f"function would place real money in dry-run"
            )

    def test_startup_arms_suppression(self) -> None:
        """``run()`` must arm suppression too.

        Otherwise a startup-time or catch-up marker write could land before the
        first placement call arms it.
        """
        src = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "run"
        )
        calls = [
            n.func.id
            for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        ]
        assert "suppress_state_writes" in calls
        assert "dry_run_enabled" in calls

    def test_flag_assignment_is_unconditional_in_place_bet_immediately(self) -> None:
        """The stale-flag hazard: a queued job outlives a config toggle.

        ``_place_bet_immediately`` is the queue worker's ``place_fn``, so a job
        enqueued while dry-run was off can execute after the operator turns it
        on. If the flag were only assigned *inside* a conditional branch, that
        job would keep its stale ``False`` and place real money while suppression
        silently swallows the markers -- no trace anywhere.

        Asserted structurally as well as at runtime: exactly one assignment, at
        the top level of the function body. The earlier version of this check
        looked for an enclosing ``if dry_run_enabled(...)``, which a mutation
        evaded simply by binding the condition to a local first.
        """
        src = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_place_bet_immediately"
        )

        def is_dry_flag_assignment(node: ast.AST) -> bool:
            if not isinstance(node, ast.Assign):
                return False
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "resolved"
                    and isinstance(target.slice, ast.Constant)
                    and target.slice.value == "_dry_run"
                ):
                    return True
            return False

        top_level = [stmt for stmt in fn.body if is_dry_flag_assignment(stmt)]
        assert len(top_level) == 1, (
            "expected exactly one top-level resolved['_dry_run'] assignment in "
            f"_place_bet_immediately, found {len(top_level)}"
        )

        nested = [
            node
            for node in ast.walk(fn)
            if is_dry_flag_assignment(node) and node not in top_level
        ]
        assert not nested, (
            "resolved['_dry_run'] is assigned inside a conditional or loop, so a "
            "queued job can carry a stale flag across a config toggle and place "
            "real money during a dry run"
        )

    def test_suppression_call_is_also_top_level(self) -> None:
        """Same requirement for the suppression toggle.

        If only the flag became conditional, the two could diverge: real money
        moves while the markers are discarded, leaving no evidence at all.
        """
        src = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "_place_bet_immediately"
        )
        top_level = [
            stmt
            for stmt in fn.body
            if isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Name)
            and stmt.value.func.id == "suppress_state_writes"
        ]
        assert len(top_level) == 1, (
            "expected exactly one top-level suppress_state_writes(...) call in "
            f"_place_bet_immediately, found {len(top_level)}"
        )

    def test_suppression_and_flag_agree_by_construction(self) -> None:
        """Both are derived from one local, so they cannot disagree.

        Asserted on source: a single ``dry = dry_run_enabled(cfg)`` binding feeds
        both ``resolved["_dry_run"]`` and ``suppress_state_writes``.
        """
        src = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(src)
        for fn_name in ("enqueue_bet_placement", "_place_bet_immediately"):
            fn = next(
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.AsyncFunctionDef) and node.name == fn_name
            )
            enabled_calls = [
                n
                for n in ast.walk(fn)
                if isinstance(n, ast.Call)
                and isinstance(n.func, ast.Name)
                and n.func.id == "dry_run_enabled"
            ]
            assert len(enabled_calls) == 1, (
                f"{fn_name} calls dry_run_enabled {len(enabled_calls)} times; "
                f"bind it once to a local so the flag and the suppression "
                f"toggle cannot be derived from different reads"
            )

    def test_suppression_is_armed_before_markers_are_written(self) -> None:
        """The ordering bug this mode is most likely to ship with.

        ``_mark_bet_processed`` writes the ingress dedup markers. If the
        dry-run setup sat below it, those markers would be persisted during a dry
        run and the next real run would skip the tip -- a bet silently lost to a
        diagnostic mode. Asserted on source order, since the failure is invisible
        at runtime.
        """
        src = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
            and node.name == "enqueue_bet_placement"
        )
        called = [
            n.func.id
            for n in ast.walk(fn)
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        ]
        assert "suppress_state_writes" in called
        assert "_mark_bet_processed" in called, (
            "expected the ingress marker write to still be present; if it was "
            "removed or renamed this test needs revisiting"
        )
        assert called.index("suppress_state_writes") < called.index(
            "_mark_bet_processed"
        ), (
            "suppress_state_writes() is called AFTER _mark_bet_processed(); "
            "ingress dedup markers would be persisted during a dry run and the "
            "next real run would skip the tip"
        )

    def test_betting_place_bet_consults_the_flag(self) -> None:
        """The interception itself must still be in place.

        Asserted on the ``bet_info["_dry_run"]`` literal rather than a call name,
        because the interception is a dict read, not a function call.
        """
        import telegram_bot.betting as betting

        src = Path(betting.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        fn = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "place_bet"
        )
        constants = {
            node.value
            for node in ast.walk(fn)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        }
        assert "_dry_run" in constants, (
            "place_bet no longer checks bet_info['_dry_run']; a real PlaceBet "
            "would go out during a dry run"
        )


class TestStateSuppressionIsCentralised:
    def test_state_module_owns_the_suppression_flag(self) -> None:
        assert hasattr(state_mod, "suppress_state_writes")
        assert hasattr(state_mod, "state_writes_suppressed")

    def test_every_marker_writer_checks_suppression(self) -> None:
        """All three write paths must guard. A missed one silently records a
        marker for a bet that was never placed.
        """
        src = Path(state_mod.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        writers = ("set_last_id", "mark_bet_for_message", "mark_bet_signature")
        for fn_name in writers:
            fn = next(
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef) and node.name == fn_name
            )
            calls = [
                n.func.id
                for n in ast.walk(fn)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            ]
            assert "_writes_suppressed" in calls, (
                f"{fn_name} writes state without checking suppression"
            )

    def test_readers_are_not_suppressed(self) -> None:
        """Guards must still see existing markers while dry-run is on."""
        src = Path(state_mod.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        for fn_name in ("has_bet_for_message", "has_bet_signature", "get_last_id"):
            fn = next(
                node
                for node in ast.walk(tree)
                if isinstance(node, ast.FunctionDef) and node.name == fn_name
            )
            calls = [
                n.func.id
                for n in ast.walk(fn)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            ]
            assert "_writes_suppressed" not in calls, (
                f"{fn_name} is a reader and must keep working in dry-run"
            )

    def test_suppression_is_idempotent(self) -> None:
        for _ in range(3):
            state_mod.suppress_state_writes(True)
        assert state_mod.state_writes_suppressed() is True
        state_mod.suppress_state_writes(False)
        assert state_mod.state_writes_suppressed() is False

    def test_suppression_turning_off_restores_writes(self) -> None:
        """The realistic operator flow: enable, inspect, disable. If suppression
        could not be turned off, the bot would silently stop placing bets
        forever.
        """
        state_mod.suppress_state_writes(True)
        state_mod.mark_bet_signature("dry")
        assert state_mod.has_bet_signature("dry") is False

        state_mod.suppress_state_writes(False)
        state_mod.mark_bet_signature("live")
        assert state_mod.has_bet_signature("live") is True


class TestNoProductionModuleDependsOnTestHelpers:
    def test_dry_run_does_not_import_from_tests(self) -> None:
        from telegram_bot import dry_run

        src = Path(dry_run.__file__).read_text(encoding="utf-8")
        assert "import fakes" not in src
        assert "from tests" not in src

    def test_state_does_not_import_from_tests(self) -> None:
        src = Path(state_mod.__file__).read_text(encoding="utf-8")
        assert "from tests" not in src
        assert "import fakes" not in src

    def test_http_seam_is_not_imported_by_production_modules(self) -> None:
        """The network guard is test infrastructure. If a production module
        imported it, the bot would refuse to place real bets.
        """
        for module in (
            "telegram_bot.telegram_bot",
            "telegram_bot.betting",
            "telegram_bot.api",
            "telegram_bot.state",
            "telegram_bot.dry_run",
            "telegram_bot.config",
        ):
            mod = __import__(module, fromlist=["*"])
            src = Path(mod.__file__).read_text(encoding="utf-8")
            assert "http_seam" not in src, f"{module} imports the test network guard"


class TestDryRunDoesNotBreakLivePlumbing:
    def test_dry_run_module_is_importable_without_telethon_running(self) -> None:
        """No import-time side effects that require a live bot."""
        import importlib

        from telegram_bot import dry_run

        importlib.reload(dry_run)
        assert dry_run.dry_run_enabled({"placement_dry_run": True}) is True

    def test_suppress_state_writes_defaults_to_off(self) -> None:
        """Importing the module must not enable suppression as a side effect --
        that would disable deduplication on the very next real run."""
        assert state_mod.state_writes_suppressed() is False


#: Callables that legitimately consume a coroutine without awaiting it.
_TASK_SCHEDULERS = {"create_task", "ensure_future", "run_coroutine_threadsafe"}


def _module_level_async_functions(path: Path) -> set[str]:
    """Names of module-level ``async def`` functions defined in *path*.

    Read from the source rather than hard-coded so that adding an async helper to
    ``logger.py`` extends this check automatically instead of silently opting out
    of it.
    """
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        node.name for node in tree.body if isinstance(node, ast.AsyncFunctionDef)
    }


def _parent_map(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {
        child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)
    }


class TestCoroutineCallDiscipline:
    """Every call to a coroutine function must be awaited.

    Motivated by a real defect: the dry-run startup banner called ``log_message``
    bare from ``run()``, which is synchronous. That builds a coroutine object and
    throws it away -- no banner is delivered, the operator never learns which mode
    the bot booted in, and the only evidence is a ``RuntimeWarning: coroutine
    'log_message' was never awaited`` line that scrolls past before anyone looks.

    The failure mode is silent, which is what makes it worth a static check: there
    is no exception, no failed test, and no log entry on the channel. It was
    invisible to the 284-test suite precisely because ``run()`` is never executed.

    The allow-list covers the one legitimate shape -- handing a coroutine to a task
    scheduler. Everything else must be awaited.
    """

    def test_logger_exports_at_least_one_async_function(self) -> None:
        """Guard the guard: if this file's premise stops holding, the scan below
        would pass vacuously by finding no names to check."""
        logger_source = Path(tb.__file__).parent / "logger.py"
        assert "log_message" in _module_level_async_functions(logger_source)

    def test_no_unawaited_coroutine_calls(self) -> None:
        logger_source = Path(tb.__file__).parent / "logger.py"
        async_names = _module_level_async_functions(logger_source)
        assert async_names, "logger.py exports no module-level async functions"

        tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
        parents = _parent_map(tree)

        offenders: list[tuple[int, str]] = []
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
                continue
            if node.func.id not in async_names:
                continue
            parent = parents.get(node)
            if isinstance(parent, ast.Await):
                continue  # awaited: correct
            if isinstance(parent, ast.Call) and isinstance(parent.func, ast.Attribute):
                if parent.func.attr in _TASK_SCHEDULERS:
                    continue  # scheduled: intentional, the scheduler awaits it
            offenders.append((node.lineno, node.func.id))

        assert not offenders, (
            "coroutine function(s) called without await at: "
            + ", ".join(f"{name} (line {line})" for line, name in sorted(offenders))
            + ". The call silently does nothing."
        )

    def test_dry_run_banner_reaches_the_operator_on_both_paths(self) -> None:
        """The banner is a safety announcement, so it must survive supervision.

        ``run()`` announces it before the client connects (F25: via the module
        logger's stream handler, previously a bare ``print()``), which is
        invisible if the bot runs under a supervisor or service manager unless
        ``log_to_file`` is on. ``send_startup_help()`` awaits it into the channel
        log, which does not fire at all if startup fails first. Both are needed;
        either alone can lose the only record of which mode the bot booted in.
        """
        src = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(src)
        parents = _parent_map(tree)

        announced_pre_loop = False
        awaited = False
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            if "DRY RUN active" not in ast.dump(node):
                continue
            func = node.func
            if isinstance(func, ast.Name) and func.id == "print":
                announced_pre_loop = True
            elif isinstance(func, ast.Attribute) and func.attr == "warning":
                # F25: the pre-loop banner moved from print() to logger.warning;
                # setup_logging routes it to the console and the rotating log.
                announced_pre_loop = True
            elif isinstance(func, ast.Name) and func.id == "log_message":
                if isinstance(parents.get(node), ast.Await):
                    awaited = True

        assert announced_pre_loop, "no pre-loop log/print announces dry-run mode"
        assert awaited, "no awaited log_message announces dry-run mode to the channel"