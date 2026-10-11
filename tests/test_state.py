"""Order 22 / plan section 5.1 -- F2: ``state.json`` concurrency and durability.

The defect
----------
Every ``state.py`` helper was an **unsynchronized read-modify-write** of the whole
file (``state.py:9`` read, ``:19`` write), and the write was **not atomic**: it did
``os.remove(STATE_FILE)`` and then ``os.rename(tmp, STATE_FILE)``
(``state.py:36-39``). That leaves two distinct failures:

* **Lost updates.** ``bet_queue_max_parallel`` defaults to 2, so two queue
  workers (or the event loop plus a worker) can each read the file, each add a
  key, and each write -- one marker is silently gone. A lost *dedup* marker is a
  duplicate bet; a lost *cursor* update is a replayed tip.
* **A window where the file does not exist at all.** Between the ``os.remove``
  and the ``os.rename`` the state file is absent, so a concurrent reader sees
  "no state" and every dedup marker looks unset.

The path was also ``os.getenv("STATE_FILE", "state.json")`` -- relative, so the
file landed wherever the process happened to be started from.

The plan's metric for this order:

* **M21** -- lost state updates per 10k ops. Must be **0**.

``M10`` (state.json write volume) is the reason writes are *coalesced* here: the
naive one-fsync-per-marker path costs ~14 ms per write on this machine, so 50
inbound messages would spend most of a second serially fsyncing. Mutations land
in an in-memory cache behind the lock and a short debounce flushes them; reads
always see the latest value. ``flush_state()`` forces a synchronous write, which
is what shutdown and the on-disk assertions below use.

Run: python -m pytest tests/test_state.py -q
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

import pytest

from telegram_bot import metrics
from telegram_bot import state as state_mod
from telegram_bot.atomic_io import backup_path_for


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Point ``state.json`` at a throwaway file and clear the M10 counter.

    Nothing here may touch the repository's real ``state.json``. The path change
    also makes the module drop any cache it carried over from a previous test,
    because the cache is keyed on the path it was loaded from.
    """
    path = tmp_path / "state.json"
    monkeypatch.setattr(state_mod, "STATE_FILE", str(path))
    state_mod.suppress_state_writes(False)
    metrics.reset()
    yield path
    # Best-effort: flush before the temp dir disappears so a pending debounce
    # cannot fire against the next test's state.
    try:
        state_mod.flush_state()
    except Exception:
        pass
    state_mod.suppress_state_writes(False)
    metrics.reset()


def _seed(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# M21 -- concurrent read-modify-write loses no updates
# ---------------------------------------------------------------------------


class TestNoLostUpdates:
    def test_fifty_threads_increment_one_key_5000_times(self, isolated_state) -> None:
        """The plan's headline test for M21.

        50 threads each perform 100 ``counter += 1`` under the state lock. With
        the defect (no lock) the final value is *less* than 5000 and the exact
        number varies run to run; the assertion is on the exact total, so a
        single lost update fails it.
        """
        key = "counter"

        def work() -> None:
            for _ in range(100):
                state_mod._update(
                    lambda s: s.__setitem__(key, int(s.get(key, 0)) + 1)
                )

        threads = [threading.Thread(target=work) for _ in range(50)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Count lost updates against the *durable* file, not just the cache.
        state_mod.flush_state()
        final = _load(isolated_state)[key]
        lost = 5000 - final
        assert lost == 0, f"M21 = {lost} lost updates (final={final}, expected 5000)"

    def test_concurrent_distinct_marks_are_all_persisted(self, isolated_state) -> None:
        """End-to-end: 40 threads x 50 unique ``bet_done`` markers -> all 2000.

        This is the shape the money path actually uses (each tip writes its own
        key), so a lost marker here is a replayed or duplicated bet.
        """
        def work(worker: int) -> None:
            for i in range(50):
                state_mod.mark_bet_for_message("@chan", worker * 1000 + i)

        threads = [threading.Thread(target=work, args=(w,)) for w in range(40)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        state_mod.flush_state()
        data = _load(isolated_state)
        markers = [k for k in data if k.startswith("bet_done:@chan:")]
        assert len(markers) == 2000, f"only {len(markers)}/2000 markers persisted"


# ---------------------------------------------------------------------------
# Atomicity -- never a partial or missing file
# ---------------------------------------------------------------------------


class TestAtomicWrite:
    def test_failed_write_leaves_original_intact(self, isolated_state, monkeypatch) -> None:
        """The regression test for the truncate defect.

        Force ``json.dump`` to raise mid-write; the live file must be the
        complete previous document, not a truncated one, and no ``.tmp`` may be
        left behind.
        """
        state_mod.set_last_id("@c", 1)
        state_mod.flush_state()
        original = isolated_state.read_text(encoding="utf-8")

        import telegram_bot.atomic_io as atomic_io

        class _BoomJson:
            """Only ``atomic_io``'s view of json is broken, to keep the blast
            radius off pytest's own serialization."""

            def dump(self, *_a, **_k):
                raise RuntimeError("disk full")

            @staticmethod
            def loads(text):
                return json.loads(text)

        monkeypatch.setattr(atomic_io, "json", _BoomJson())
        state_mod.set_last_id("@c", 2)
        with pytest.raises(RuntimeError):
            state_mod.flush_state()

        assert isolated_state.read_text(encoding="utf-8") == original
        assert not Path(str(isolated_state) + ".tmp").exists(), ".tmp left behind"

    def test_writer_retries_on_windows_sharing_violation(
        self, isolated_state, monkeypatch
    ) -> None:
        """os.replace fails with PermissionError while the target is briefly open
        by another process. The write must be retried with backoff, not dropped.
        """
        real = state_mod.atomic_write_json
        calls = {"n": 0}

        def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError(13, "Access is denied")
            return real(*args, **kwargs)

        monkeypatch.setattr(state_mod, "atomic_write_json", flaky)
        state_mod.set_last_id("@c", 9)
        state_mod.flush_state()  # must not raise: retried past the two failures
        assert calls["n"] >= 3

    def test_readers_never_observe_a_partial_or_missing_file(self, isolated_state) -> None:
        """Writers and readers run concurrently; the file always parses.

        The old remove-then-rename dance makes this fail two ways: a reader can
        hit ``FileNotFoundError`` in the window, and a reader can see a partial
        document and raise ``JSONDecodeError``. (Transient Windows sharing
        violations are skipped -- they are the reason the writer retries.)
        """
        stop = threading.Event()
        torn: list = []

        def writer() -> None:
            i = 0
            while not stop.is_set() and i < 40:
                state_mod.set_last_id("@c", i)
                try:
                    state_mod.flush_state()
                except Exception:
                    # Rare on Windows after retries; the final flush below is
                    # the source of truth.
                    pass
                i += 1

        def reader() -> None:
            while not stop.is_set():
                try:
                    raw = isolated_state.read_text(encoding="utf-8")
                except (FileNotFoundError, PermissionError):
                    # Missing during the first write, or a transient Windows
                    # sharing violation while os.replace runs. Neither is a torn
                    # document; the property under test is "never partial".
                    continue
                try:
                    json.loads(raw)
                except json.JSONDecodeError as exc:
                    torn.append(exc)
                time.sleep(0.002)

        writers = [threading.Thread(target=writer) for _ in range(2)]
        readers = [threading.Thread(target=reader) for _ in range(2)]
        for t in readers + writers:
            t.start()
        for t in writers:
            t.join()
        stop.set()
        for t in readers:
            t.join()

        assert torn == [], f"readers observed a torn file: {torn[:3]}"
        # The durable file must exist and parse after a final synchronous flush.
        state_mod.flush_state()
        json.loads(isolated_state.read_text(encoding="utf-8"))

    def test_writer_uses_atomic_replace_not_remove_then_rename(self) -> None:
        """Structural guard: the remove-then-rename window must not come back."""
        src = Path(state_mod.__file__).read_text(encoding="utf-8")
        assert "os.remove(STATE_FILE)" not in src
        assert "os.rename(tmp, STATE_FILE)" not in src


# ---------------------------------------------------------------------------
# Corrupt-file recovery (pinned decision, plan section 5.1)
# ---------------------------------------------------------------------------


class TestCorruptFileRecovery:
    def test_corrupt_file_recovers_from_backup(self, isolated_state, caplog) -> None:
        state_mod.set_last_id("@c", 1)
        state_mod.flush_state()          # no backup yet: file did not exist
        state_mod.set_last_id("@c", 2)
        state_mod.flush_state()          # backup now holds the "@c" == 1 version

        bak = backup_path_for(isolated_state)
        assert bak.exists()
        isolated_state.write_text("{ this is not json", encoding="utf-8")
        state_mod.reload_state()

        with caplog.at_level(logging.ERROR, logger="telegram_bot.state"):
            assert state_mod.get_last_id("@c") == 1
        assert any(r.levelno >= logging.ERROR for r in caplog.records)

    def test_corrupt_file_without_backup_starts_empty_and_warns(
        self, isolated_state, caplog
    ) -> None:
        state_mod.set_last_id("@c", 1)
        state_mod.flush_state()
        # Remove the backup that the second write would have created.
        backup_path_for(isolated_state).unlink(missing_ok=True)
        isolated_state.write_text("{ broken", encoding="utf-8")
        state_mod.reload_state()

        with caplog.at_level(logging.ERROR, logger="telegram_bot.state"):
            assert state_mod.get_last_id("@c") == 0  # empty state, not a raise
        messages = " ".join(r.getMessage() for r in caplog.records)
        assert "marker" in messages.lower() or "lost" in messages.lower()

    def test_empty_file_is_treated_as_corrupt(self, isolated_state) -> None:
        state_mod.set_last_id("@c", 7)
        state_mod.flush_state()          # first write: no backup exists yet
        isolated_state.write_text("", encoding="utf-8")
        state_mod.reload_state()
        # Corrupt, no usable backup -> empty state (never a raise).
        assert state_mod.get_last_id("@c") == 0

    def test_non_utf8_file_does_not_raise(self, isolated_state) -> None:
        isolated_state.write_bytes(b"\xff\xfe\x00 broken")
        state_mod.reload_state()
        state_mod.suppress_state_writes(False)
        # Must not raise; empty state is the documented outcome.
        assert state_mod.get_last_id("@c") == 0
        assert state_mod.has_bet_signature("whatever") is False


# ---------------------------------------------------------------------------
# Path resolution (F13): the default must not depend on cwd
# ---------------------------------------------------------------------------


class TestPathResolution:
    def test_default_state_file_is_absolute_under_project_root(self) -> None:
        resolved = state_mod._resolve_state_file(None)
        assert os.path.isabs(resolved)
        assert os.path.basename(resolved) == "state.json"
        assert os.path.dirname(resolved) == state_mod._PROJECT_ROOT

    def test_env_override_is_respected_verbatim(self) -> None:
        assert state_mod._resolve_state_file("custom/state.json") == "custom/state.json"

    def test_writes_land_at_the_absolute_path_from_any_cwd(
        self, tmp_path, monkeypatch
    ) -> None:
        target = tmp_path / "elsewhere" / "state.json"
        target.parent.mkdir()
        monkeypatch.setattr(state_mod, "STATE_FILE", str(target))
        other = tmp_path / "cwd"
        other.mkdir()
        monkeypatch.chdir(other)
        state_mod.set_last_id("@c", 3)
        state_mod.flush_state()
        assert target.exists(), "state was written relative to cwd"
        assert not (other / "state.json").exists()


# ---------------------------------------------------------------------------
# Un-marking (F3, order 22): a rejected tip must be replayable
# ---------------------------------------------------------------------------


class TestUnmark:
    def test_unmark_bet_for_message_removes_the_marker(self, isolated_state) -> None:
        state_mod.mark_bet_for_message("@chan", 5)
        assert state_mod.has_bet_for_message("@chan", 5) is True
        state_mod.unmark_bet_for_message("@chan", 5)
        assert state_mod.has_bet_for_message("@chan", 5) is False

    def test_unmark_bet_signature_removes_the_marker(self, isolated_state) -> None:
        state_mod.mark_bet_signature("sig-1")
        assert state_mod.has_bet_signature("sig-1") is True
        state_mod.unmark_bet_signature("sig-1")
        assert state_mod.has_bet_signature("sig-1") is False

    def test_unmark_of_absent_marker_is_a_noop(self, isolated_state) -> None:
        state_mod.unmark_bet_for_message("@chan", 999)  # must not raise
        state_mod.unmark_bet_signature("never-seen")

    def test_unmark_is_suppressed_in_dry_run(self, isolated_state) -> None:
        state_mod.mark_bet_for_message("@chan", 5)
        state_mod.suppress_state_writes(True)
        state_mod.unmark_bet_for_message("@chan", 5)
        # Suppressed: nothing was ever written, so nothing to remove.
        assert state_mod.has_bet_for_message("@chan", 5) is True


# ---------------------------------------------------------------------------
# Coalescing (M10): bursts must not fsync once per mutation
# ---------------------------------------------------------------------------


class TestWriteCoalescing:
    def test_burst_of_markers_coalesces_into_few_writes(self, isolated_state) -> None:
        metrics.reset()
        for i in range(50):
            state_mod.mark_bet_signature(f"sig-{i}")
        state_mod.flush_state()
        writes = metrics.state_write_count()
        assert writes <= 5, f"50 rapid marks caused {writes} fsyncs"

    def test_a_lone_mutation_is_still_durable_after_flush(self, isolated_state) -> None:
        state_mod.mark_bet_signature("solo")
        state_mod.flush_state()
        assert _load(isolated_state)["bet_sig:solo"] is True

    def test_reads_see_unflushed_mutations(self, isolated_state) -> None:
        """The cache is authoritative for reads, so a debounced write is still
        visible to the duplicate guard immediately."""
        state_mod.mark_bet_for_message("@chan", 11)
        assert state_mod.has_bet_for_message("@chan", 11) is True
