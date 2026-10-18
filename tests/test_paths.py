"""Phase 6 §7.2 (F13) — paths must not depend on the process working directory.

``config.py`` resolved from the project root, but ``state.py`` and ``env.py``
resolved relative to ``os.getcwd()``. Under the Docker setup (``WORKDIR /bot2bet``
with a bind mount) that happens to agree, but launched from anywhere else the bot
raises ``FileNotFoundError: .env file not found`` or silently starts with an
empty state — losing duplicate detection and, for ``.env``, forgetting which
channels it listens to. Both now resolve from the package root; ``state.py`` was
fixed in order 22, this is the ``.env`` half plus the writer that mirrors it.

Run: python -m pytest tests/test_paths.py -q
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir)))

from telegram_bot import env as env_mod  # noqa: E402


@pytest.fixture
def clean_environ():
    """``load_dotenv`` writes straight to ``os.environ``; restore it afterwards."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


# ---------------------------------------------------------------------------
# .env resolution (F13)
# ---------------------------------------------------------------------------


def test_default_env_path_is_absolute_under_project_root():
    resolved = env_mod._resolve_env_path(None)
    assert os.path.isabs(resolved)
    assert os.path.basename(resolved) == ".env"
    assert os.path.dirname(resolved) == env_mod._PROJECT_ROOT


def test_env_override_is_respected_verbatim():
    assert env_mod._resolve_env_path("/custom/.env") == "/custom/.env"


def test_env_path_is_independent_of_cwd(tmp_path, monkeypatch):
    expected = env_mod._resolve_env_path(None)
    other = tmp_path / "somewhere"
    other.mkdir()
    monkeypatch.chdir(other)
    assert env_mod._resolve_env_path(None) == expected


def test_missing_dotenv_reports_the_resolved_path(tmp_path, monkeypatch):
    """The error must name the project-root path, not ``$CWD/.env``."""
    missing = tmp_path / "root" / ".env"
    monkeypatch.setattr(env_mod, "ENV_FILE", str(missing))
    other = tmp_path / "cwd"
    other.mkdir()
    monkeypatch.chdir(other)
    with pytest.raises(FileNotFoundError) as excinfo:
        env_mod.load_env()
    assert str(missing) in str(excinfo.value)


def test_load_env_reads_the_resolved_path_from_any_cwd(
    tmp_path, monkeypatch, clean_environ
):
    root = tmp_path / "root"
    root.mkdir()
    env_file = root / ".env"
    env_file.write_text(
        "API_ID=12345\n"
        "API_HASH=deadbeef\n"
        "TELEGRAM_CHANNEL=@chan\n"
        "ASIANODDS_USERNAME=user\n"
        "ASIANODDS_PASSWORD=pass\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(env_mod, "ENV_FILE", str(env_file))
    for key in ("API_ID", "API_HASH", "ASIANODDS_USERNAME", "ASIANODDS_PASSWORD"):
        monkeypatch.delenv(key, raising=False)

    other = tmp_path / "cwd"
    other.mkdir()
    monkeypatch.chdir(other)

    app = env_mod.load_env()
    assert app.telegram.api_id == 12345
    assert app.asianodds.username == "user"


def test_update_env_file_writes_the_resolved_path(tmp_path, monkeypatch):
    """The writer must target the same file the reader resolves (F13)."""
    from telegram_bot import telegram_bot as bot_mod

    target = tmp_path / "root" / ".env"
    target.parent.mkdir()
    target.write_text("API_ID=1\n", encoding="utf-8")
    monkeypatch.setattr(env_mod, "ENV_FILE", str(target))

    other = tmp_path / "cwd"
    other.mkdir()
    monkeypatch.chdir(other)

    assert bot_mod._update_env_file("API_ID", "999") is True
    assert "API_ID=999" in target.read_text(encoding="utf-8")
    assert not (other / ".env").exists(), "wrote .env relative to cwd"


# ---------------------------------------------------------------------------
# state.json resolution (F13, fixed in order 22; kept here as one path contract)
# ---------------------------------------------------------------------------


def test_default_state_path_is_absolute_under_project_root():
    from telegram_bot import state as state_mod

    resolved = state_mod._resolve_state_file(None)
    assert os.path.isabs(resolved)
    assert os.path.dirname(resolved) == state_mod._PROJECT_ROOT


def test_state_path_is_independent_of_cwd(tmp_path, monkeypatch):
    from telegram_bot import state as state_mod

    expected = state_mod._resolve_state_file(None)
    other = tmp_path / "somewhere"
    other.mkdir()
    monkeypatch.chdir(other)
    assert state_mod._resolve_state_file(None) == expected
