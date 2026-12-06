"""F43 - ``config.json`` durability: atomic writes, guarded loads, fail-closed.

The defect
----------
``save_config`` did ``open(CONFIG_FILE, "w")`` and then ``json.dump``. The ``"w"``
truncates to zero bytes *before* any content is written, so any interruption
between those two statements left a partial file. And ``load_config`` did an
unguarded ``json.load`` on that file, called as the first statement of the
Telegram message handler -- so a corrupt config raised on every inbound message
and the bot went permanently silent with its stakes and force flags destroyed.

Two tests here are the ones that matter most, and neither was in the plan's
original spec:

- ``test_corrupt_config_forces_dry_run`` -- a corrupt config must force
  ``placement_dry_run`` on. Falling back to ``DEFAULT_CONFIG`` looks like the
  obvious repair and is itself a money risk, because ``DEFAULT_CONFIG`` has
  ``placement_dry_run: False``. A torn file would therefore not merely lose
  settings, it would resume live-money betting that a human had deliberately
  suspended. Defaults must never be able to grant permission to bet.
- ``test_config_load_never_raises_into_the_handler`` -- the property that turns
  "silently bricked" into "degraded but diagnosable".

Run: python -m pytest tests/test_config_durability.py -q
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from telegram_bot import config as config_mod
from telegram_bot.atomic_io import atomic_write_json, backup_path_for, read_json_or

# Every test redirects CONFIG_FILE into tmp_path. Nothing here may touch the
# repository's real config.json -- the CI job asserts the suite leaves it
# byte-identical, and a test that wrote to it would be the F43 defect reproduced
# inside the harness.


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Point the module at a throwaway config path and clear M23."""
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(config_mod, "CONFIG_FILE", str(cfg_path))
    config_mod.get_metrics().reset() if hasattr(config_mod, "get_metrics") else None
    yield cfg_path


@pytest.fixture(autouse=True)
def clean_metrics():
    from telegram_bot import metrics

    metrics.reset()
    yield
    metrics.reset()


def _m23() -> int:
    from telegram_bot import metrics

    return metrics.get_metrics().snapshot()["totals"]["config_load_failures"]


# ---------------------------------------------------------------------------
# The regression test for the actual defect
# ---------------------------------------------------------------------------


class TestAtomicWriteLeavesNoPartialFile:
    def test_dump_failure_leaves_original_intact(self, tmp_path) -> None:
        """A ``json.dump`` that raises mid-write must not damage the live file.

        This is the defect. The naive version loses the original because the
        truncate already happened.
        """
        target = tmp_path / "config.json"
        original = {"base_stake": 7, "min_stake": 50, "channel_settings": {"a": 1}}
        target.write_text(json.dumps(original), encoding="utf-8")

        class Unserializable:
            pass

        payload = dict(original)
        payload["broken"] = Unserializable()  # json.dump raises TypeError on this

        with pytest.raises(TypeError):
            atomic_write_json(target, payload)

        # The original must be intact and parseable -- not zero-length, not partial.
        assert json.loads(target.read_text(encoding="utf-8")) == original

    def test_no_tmp_file_is_left_behind(self, tmp_path) -> None:
        target = tmp_path / "config.json"
        target.write_text("{}", encoding="utf-8")

        class Unserializable:
            pass

        with pytest.raises(TypeError):
            atomic_write_json(target, {"broken": Unserializable()})

        assert not (tmp_path / "config.json.tmp").exists()

    def test_destination_survives_a_write_that_raises_after_staging(self, tmp_path) -> None:
        """A failure during the replace step must also leave the destination alone.

        Covers the second half of the operation, not just the dump. If the backup
        copy or the replace raises, the caller sees the exception and the file on
        disk is unchanged.
        """
        target = tmp_path / "config.json"
        original = {"base_stake": 3}
        target.write_text(json.dumps(original), encoding="utf-8")

        real_replace = __import__("os").replace

        def exploding_replace(src, dst):
            raise OSError("simulated replace failure")

        import telegram_bot.atomic_io as atomic_io

        saved = atomic_io.os.replace
        atomic_io.os.replace = exploding_replace
        try:
            with pytest.raises(OSError):
                atomic_write_json(target, {"base_stake": 999})
        finally:
            atomic_io.os.replace = saved

        assert real_replace is not None
        assert json.loads(target.read_text(encoding="utf-8")) == original

    def test_backup_holds_the_previous_content_not_the_new(self, tmp_path) -> None:
        """The backup must be captured *before* the swap.

        Copying after the replace would make ``.bak`` a duplicate of the new
        file, so it would provide no independent recovery value -- which is the
        entire reason to keep one.
        """
        target = tmp_path / "config.json"
        target.write_text(json.dumps({"generation": 1}), encoding="utf-8")

        atomic_write_json(target, {"generation": 2})

        assert json.loads(target.read_text(encoding="utf-8")) == {"generation": 2}
        assert json.loads(backup_path_for(target).read_text(encoding="utf-8")) == {
            "generation": 1
        }

    def test_backup_is_not_created_when_absent(self, tmp_path) -> None:
        """A first-ever write must not fabricate a backup of nothing."""
        target = tmp_path / "config.json"
        atomic_write_json(target, {"a": 1})
        assert not backup_path_for(target).exists()

    def test_backup_can_be_disabled(self, tmp_path) -> None:
        """``backup=False`` exists for state.json, whose markers are derivable."""
        target = tmp_path / "state.json"
        target.write_text(json.dumps({"a": 1}), encoding="utf-8")
        atomic_write_json(target, {"a": 2}, backup=False)
        assert not backup_path_for(target).exists()


# ---------------------------------------------------------------------------
# read_json_or
# ---------------------------------------------------------------------------


class TestReadJsonOr:
    def test_missing_file_is_not_reported_as_a_fault(self, tmp_path) -> None:
        """First run has no config.json. That is normal, not an error.

        This matters because ``load_config`` runs per message: alerting on a
        missing file would make M23 meaningless and spam stdout forever on a
        fresh install.
        """
        errors: list[str] = []
        result = read_json_or(tmp_path / "nope.json", {"fallback": 1}, on_error=errors.append)
        assert result == {"fallback": 1}
        assert errors == []

    def test_corrupt_file_reports_and_falls_back(self, tmp_path) -> None:
        target = tmp_path / "config.json"
        target.write_text("{", encoding="utf-8")
        errors: list[str] = []
        result = read_json_or(target, {"fallback": 1}, on_error=errors.append)
        assert result == {"fallback": 1}
        assert len(errors) == 1
        assert "config.json" in errors[0]

    @pytest.mark.parametrize("payload", ["[1, 2, 3]", "null", "42", '"a string"'])
    def test_valid_json_that_is_not_an_object_is_refused(self, tmp_path, payload) -> None:
        """Parses fine, but every caller treats the result as a mapping.

        Accepting a list would defer the failure into an ``AttributeError``
        somewhere unrelated, or worse, silently ignore every setting.
        """
        target = tmp_path / "config.json"
        target.write_text(payload, encoding="utf-8")
        errors: list[str] = []
        result = read_json_or(target, {"fallback": 1}, on_error=errors.append)
        assert result == {"fallback": 1}
        assert len(errors) == 1

    def test_callback_failure_does_not_mask_the_fallback(self, tmp_path) -> None:
        """A raising ``on_error`` must not become the exception the caller sees."""

        def bad_callback(_message: str) -> None:
            raise RuntimeError("the logger is down too")

        target = tmp_path / "config.json"
        target.write_text("{", encoding="utf-8")
        assert read_json_or(target, {"safe": True}, on_error=bad_callback) == {"safe": True}

    def test_fallback_is_copied_not_shared(self, tmp_path) -> None:
        """A caller mutating the returned top level must not corrupt the default.

        Scoped to the top level deliberately. ``read_json_or`` copies one level,
        because promising deep isolation would mean a deepcopy on a path called
        once per inbound message. Deep safety is bought where it is actually
        needed -- ``load_config`` deepcopies DEFAULT_CONFIG -- and pinned by
        ``test_save_does_not_mutate_default_config``.
        """
        default = {"a": 1}
        result = read_json_or(tmp_path / "nope.json", default)
        assert result is not None
        result["a"] = 999
        result["added"] = True
        assert default == {"a": 1}

    def test_returns_none_for_corrupt_so_callers_can_distinguish(self, tmp_path) -> None:
        """The three-way contract: dict = trustworthy, None = untrustworthy.

        ``{}`` must mean "missing file, no overrides" and never "corrupt". A
        caller that cannot tell those apart cannot fail closed on corruption,
        which is precisely the bug this signature was corrected for.
        """
        target = tmp_path / "config.json"

        assert read_json_or(target) == {}  # missing -> trustworthy empty

        target.write_text("{", encoding="utf-8")
        assert read_json_or(target) is None  # corrupt -> untrustworthy

        target.write_text("[1,2]", encoding="utf-8")
        assert read_json_or(target) is None  # not an object -> untrustworthy

        target.write_text('{"a": 1}', encoding="utf-8")
        assert read_json_or(target) == {"a": 1}


# ---------------------------------------------------------------------------
# load_config: guarded, and failing closed
# ---------------------------------------------------------------------------


class TestLoadConfigNeverRaises:
    def test_missing_config_is_fine(self, isolated_config) -> None:
        cfg = config_mod.load_config()
        assert cfg["base_stake"] == config_mod.DEFAULT_CONFIG["base_stake"]

    def test_corrupt_config_does_not_raise(self, isolated_config) -> None:
        """The property that turns "bricked" into "degraded but diagnosable"."""
        isolated_config.write_text("{ this is not json", encoding="utf-8")
        cfg = config_mod.load_config()  # must not raise
        assert cfg["base_stake"] == config_mod.DEFAULT_CONFIG["base_stake"]

    def test_empty_file_does_not_raise(self, isolated_config) -> None:
        """A torn write can leave zero bytes, which is the most likely shape."""
        isolated_config.write_text("", encoding="utf-8")
        assert config_mod.load_config()["min_stake"] == config_mod.DEFAULT_CONFIG["min_stake"]

    @pytest.mark.parametrize(
        "payload", ["[1,2]", "null", "0", '{"min_stake": }', "\x00\x00binary junk"]
    )
    def test_hostile_payloads_never_raise(self, isolated_config, payload) -> None:
        isolated_config.write_text(payload, encoding="utf-8")
        assert isinstance(config_mod.load_config(), dict)

    def test_corrupt_config_increments_m23(self, isolated_config) -> None:
        """A config fault must be observable, not just survived."""
        assert _m23() == 0
        isolated_config.write_text("{", encoding="utf-8")
        config_mod.load_config()
        assert _m23() > 0

    def test_missing_config_does_not_increment_m23(self, isolated_config) -> None:
        config_mod.load_config()
        assert _m23() == 0


class TestCorruptConfigFailsClosed:
    """The test that matters most, and the one the plan did not specify.

    ``DEFAULT_CONFIG`` is not a safe fallback. It contains
    ``"placement_dry_run": False``, so "repair the corrupt file by using the
    defaults" quietly resumes live-money betting that an operator had suspended,
    and resets a deliberate ``min_stake`` floor back to 5.

    The rule: **defaults may grant permission to parse and log, never permission
    to bet.**
    """

    def test_corrupt_config_forces_dry_run(self, isolated_config) -> None:
        assert config_mod.DEFAULT_CONFIG["placement_dry_run"] is False
        isolated_config.write_text("{", encoding="utf-8")
        assert config_mod.load_config()["placement_dry_run"] is True

    def test_empty_config_forces_dry_run(self, isolated_config) -> None:
        isolated_config.write_text("", encoding="utf-8")
        assert config_mod.load_config()["placement_dry_run"] is True

    def test_non_object_config_forces_dry_run(self, isolated_config) -> None:
        isolated_config.write_text("[1, 2, 3]", encoding="utf-8")
        assert config_mod.load_config()["placement_dry_run"] is True

    def test_backup_recovery_also_fails_closed(self, isolated_config) -> None:
        """Recovering the operator's real stakes is good; still do not bet on them.

        The file was corrupt, so *something* wrote garbage and it is unknown what
        was lost. Resuming automatically would assume the corruption was
        cosmetic. The bot runs and reports; a human decides when it bets again.
        """
        backup_path_for(isolated_config).write_text(
            json.dumps({"base_stake": 42}), encoding="utf-8"
        )
        isolated_config.write_text("{", encoding="utf-8")

        cfg = config_mod.load_config()
        # The operator's values are recovered...
        assert cfg["base_stake"] == 42
        # ...but betting stays suspended.
        assert cfg["placement_dry_run"] is True

    def test_a_healthy_config_is_not_forced_into_dry_run(self, isolated_config) -> None:
        """The guard must not misfire on the normal path.

        If this failed, F43's fix would quietly stop the bot placing every bet.
        That is the regression that matters most here: a durability fix that
        disables betting is worse than the bug it prevents.
        """
        isolated_config.write_text(
            json.dumps({"base_stake": 9, "placement_dry_run": False}), encoding="utf-8"
        )
        assert config_mod.load_config()["placement_dry_run"] is False

    def test_operator_can_still_choose_dry_run_when_healthy(self, isolated_config) -> None:
        isolated_config.write_text(
            json.dumps({"placement_dry_run": True}), encoding="utf-8"
        )
        assert config_mod.load_config()["placement_dry_run"] is True

    def test_corrupt_config_cannot_grant_live_betting_via_defaults(self, isolated_config) -> None:
        """Belt and braces: assert the dangerous default is what we are avoiding.

        If someone ever "fixes" DEFAULT_CONFIG by setting placement_dry_run to
        True as a safety default, this test fails and forces a conversation about
        whether a first run should be able to bet at all.
        """
        assert config_mod.DEFAULT_CONFIG["placement_dry_run"] is False


# ---------------------------------------------------------------------------
# save_config
# ---------------------------------------------------------------------------


class TestSaveConfig:
    def test_round_trips(self, isolated_config) -> None:
        cfg = config_mod.load_config()
        cfg["base_stake"] = 11
        config_mod.save_config(cfg)
        assert config_mod.load_config()["base_stake"] == 11

    def test_creates_the_backup_on_first_save(self, isolated_config) -> None:
        config_mod.save_config(config_mod.load_config())
        config_mod.save_config(config_mod.load_config())
        assert backup_path_for(isolated_config).exists()

    def test_is_idempotent(self, isolated_config) -> None:
        cfg = config_mod.load_config()
        config_mod.save_config(cfg)
        first = isolated_config.read_bytes()
        config_mod.save_config(config_mod.load_config())
        assert isolated_config.read_bytes() == first

    def test_preserves_unrelated_keys(self, isolated_config) -> None:
        """A handler that changes one setting must not drop the others.

        Every command handler rewrites the whole document, so this is the
        property that keeps ~30 handlers from being able to erase each other.
        """
        cfg = config_mod.load_config()
        cfg["channel_settings"] = {"@alpha": {"base_stake": 8}}
        cfg["custom_tipster_key"] = "keep me"
        config_mod.save_config(cfg)

        cfg["base_stake"] = 12  # as a /stake handler would
        config_mod.save_config(cfg)

        reloaded = config_mod.load_config()
        assert reloaded["channel_settings"] == {"@alpha": {"base_stake": 8}}
        assert reloaded["custom_tipster_key"] == "keep me"
        assert reloaded["base_stake"] == 12

    def test_normalizes_football_alias_to_soccer(self, isolated_config) -> None:
        """Round-trip with only the legacy key set must mirror it (F51).

        The pre-fix branch tested ``"allow_soccer" in merged``, which can never be
        false because ``merged`` starts as a copy of DEFAULT_CONFIG, which sets
        ``allow_soccer``. So the legacy branch was unreachable and
        ``allow_football`` was silently ignored -- soccer betting stayed enabled
        when the operator had disabled it via the older key name. That is wrong
        bets placed, not merely a stale setting.
        """
        isolated_config.write_text(json.dumps({"allow_football": False}), encoding="utf-8")
        cfg = config_mod.load_config()
        assert cfg["allow_soccer"] is False
        assert cfg["allow_football"] is False

        config_mod.save_config(cfg)
        reloaded = config_mod.load_config()
        assert reloaded["allow_soccer"] is False
        assert reloaded["allow_football"] is False

    def test_modern_key_wins_when_both_are_present(self, isolated_config) -> None:
        """``allow_soccer`` is the key ``save_config`` writes, so it decides."""
        isolated_config.write_text(
            json.dumps({"allow_football": False, "allow_soccer": True}), encoding="utf-8"
        )
        assert config_mod.load_config()["allow_soccer"] is True

    def test_legacy_key_can_enable_soccer_too(self, isolated_config) -> None:
        """The alias must work in both directions, not only for disabling.

        Otherwise the fix would be half-done: an operator migrating from the old
        key who had *enabled* soccer via ``allow_football`` would still get it
        enabled by default, so the alias would look functional while being
        untested in one direction.
        """
        isolated_config.write_text(json.dumps({"allow_football": True}), encoding="utf-8")
        assert config_mod.load_config()["allow_soccer"] is True

    def test_absent_both_keys_falls_back_to_default(self, isolated_config) -> None:
        """Neither key present must not be mistaken for a legacy override."""
        isolated_config.write_text(json.dumps({"base_stake": 3}), encoding="utf-8")
        cfg = config_mod.load_config()
        assert cfg["allow_soccer"] == config_mod.DEFAULT_CONFIG["allow_soccer"]

    def test_save_leaves_no_tmp_file(self, isolated_config) -> None:
        config_mod.save_config(config_mod.load_config())
        assert not isolated_config.with_name("config.json.tmp").exists()

    def test_written_file_is_always_parseable_under_concurrent_saves(self, isolated_config) -> None:
        """What the lock actually guarantees.

        Scope note: this asserts **atomicity**, not lost-update freedom. Each
        thread does its own ``load_config()`` outside the lock, so two handlers
        can still each save a stale snapshot and one set of keys can be lost.
        Closing that needs a transactional ``update_config(mutator)`` that holds
        the lock across the read-modify-write -- which requires migrating all ~30
        call sites, so it belongs to F44 (5.3), not here.

        What must hold regardless is that no reader ever observes a partial
        document, which is the difference between "a setting was lost" and
        "config.json is destroyed and the bot is dead".
        """
        errors: list[BaseException] = []

        def writer(index: int) -> None:
            try:
                for _ in range(12):
                    cfg = config_mod.load_config()
                    cfg[f"writer_{index}"] = index
                    config_mod.save_config(cfg)
                    # A concurrent reader must always see valid JSON.
                    json.loads(isolated_config.read_text(encoding="utf-8"))
            except BaseException as exc:  # noqa: BLE001 - recorded and asserted below
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        assert not errors, f"concurrent save/load raised: {errors[:3]}"
        assert json.loads(isolated_config.read_text(encoding="utf-8"))["base_stake"] > 0

    def test_save_does_not_mutate_default_config(self, isolated_config) -> None:
        """``load_config`` must not hand out references into DEFAULT_CONFIG.

        ``dict.copy()`` is shallow, so a mutable default -- ``channel_settings``,
        ``feed_mirror_sports``, ``tipster_settings`` -- stays **aliased** to the
        module-level object. Anything that then mutates a loaded config in place
        corrupts the default for every later load in the process, and the
        corruption is invisible because the value still looks correct.

        The first draft of this test used ``bettype_by_sport``, which is the one
        mutable default that happens to be safe: a normalizer rebinds it to a
        fresh dict. Pinning a key that is protected by coincidence rather than by
        the deepcopy is how this test passed against a mutation it was supposed
        to catch.
        """
        before = json.dumps(config_mod.DEFAULT_CONFIG, sort_keys=True)

        cfg = config_mod.load_config()
        for key in ("channel_settings", "feed_mirror_sports", "tipster_settings", "retry_by_class"):
            assert cfg[key] is not config_mod.DEFAULT_CONFIG[key], (
                f"{key} is aliased to DEFAULT_CONFIG; a shallow copy leaked it"
            )

        # In-place mutation, the dangerous form, on each mutable default.
        cfg = config_mod.load_config()
        cfg["channel_settings"]["@injected"] = {"base_stake": 999}
        cfg["feed_mirror_sports"].append(99)
        cfg["tipster_settings"]["injected"] = {"base_stake": 999}

        after = json.dumps(config_mod.DEFAULT_CONFIG, sort_keys=True)
        assert before == after, (
            "loading a config and mutating it in place changed DEFAULT_CONFIG; "
            "every later load in this process now starts from corrupted defaults"
        )


class TestRealConfigIsUntouched:
    """Guard the guard: these tests must never write the repository config."""

    def test_isolated_config_is_not_the_repository_one(self, isolated_config) -> None:
        repo_config = Path(config_mod.__file__).parent.parent / "config.json"
        assert Path(isolated_config).resolve() != repo_config.resolve()

    def test_repository_config_is_unmodified_by_importing_config(self) -> None:
        repo_config = Path(config_mod.__file__).parent.parent / "config.json"
        if not repo_config.exists():
            # F44: config.json is local operator runtime state. On a fresh
            # checkout it does not exist at all, and importing must not
            # fabricate one.
            config_mod.load_config()
            assert not repo_config.exists(), "importing created the repository config.json"
            return
        # Importing and loading must be read-only. mtime is the cheap signal that
        # nothing rewrote it; content is checked against a fresh read so the
        # assertion holds even on filesystems with coarse timestamps.
        before = repo_config.read_bytes()
        config_mod.load_config()
        assert repo_config.read_bytes() == before


# ---------------------------------------------------------------------------
# F44 (plan 5.3, Option A): config.json is runtime state, not configuration
# ---------------------------------------------------------------------------


class TestConfigOwnershipModel:
    """F44 — ``config.json`` is operator runtime state, not configuration.

    ~30 command handlers rewrite the whole file on every change, so a committed
    ``config.json`` makes the working tree permanently dirty and mixes operator
    intent with ``json.dump`` artifacts (key reordering, stripped trailing
    newline). The ownership model is plan §5.3 **Option A**: the repository
    ships a versioned reference (``config.example.json``), ``config.json`` is
    gitignored local state, and deployed values live outside version control.

    The plan's test for Option A is ``test_example_config_is_valid``: the
    shipped example parses and survives ``load_config`` normalization. The
    example is a dump of the runtime's *normalized* defaults (``load_config()``
    on a missing file), which is the right content precisely because it
    round-trips trivially — the reference cannot drift from what the runtime
    actually runs with.
    """

    def test_example_config_is_valid(self, isolated_config) -> None:
        """The shipped example parses and survives ``load_config`` normalization.

        The two claims together pin the ownership model:

        1. The example matches the runtime's defaults — a full, authoritative
           reference. A truncated example would be documentation of a config
           that can never exist.
        2. Pointing the runtime at the example loads it back unchanged:
           normalization is idempotent on the (already-normalized) example, so a
           copied example never surprises the operator with values the merge
           silently rewrites.
        """
        example_path = Path(config_mod.__file__).parent.parent / "config.example.json"
        payload = json.loads(example_path.read_text(encoding="utf-8"))

        assert payload == config_mod.DEFAULT_CONFIG

        isolated_config.write_text(json.dumps(payload), encoding="utf-8")
        loaded = config_mod.load_config()
        assert json.dumps(loaded, sort_keys=True) == json.dumps(payload, sort_keys=True)
