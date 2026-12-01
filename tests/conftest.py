"""Shared test isolation: no test reads or writes the real session or reaches the vault broker."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import impots_cli as ic  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_session(monkeypatch, tmp_path):
    """Point the working copy at a temp dir and the broker at a path that does not exist."""
    monkeypatch.setattr(ic, "CONFIG_PATH", tmp_path / "impots-cli" / "config.json")
    monkeypatch.setattr(ic, "broker_helper", lambda: str(tmp_path / "no-broker"))
    return tmp_path
