"""Legacy database migration must keep real rows and avoid overwriting data."""

import sqlite3
from pathlib import Path

import pytest

from gradebot.runtime import AlreadyRunningError, database_run_lock, migrate_legacy_database


def test_migrates_legacy_database_after_checkpoint(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    with sqlite3.connect("grades.sqlite3") as connection:
        connection.execute("CREATE TABLE sample (value TEXT)")
        connection.execute("INSERT INTO sample VALUES ('kept')")
        connection.execute("PRAGMA journal_mode=WAL")
    migrate_legacy_database("instance/grades.sqlite3")
    assert not Path("grades.sqlite3").exists()
    with sqlite3.connect("instance/grades.sqlite3") as connection:
        assert connection.execute("SELECT value FROM sample").fetchone()[0] == "kept"
    migrate_legacy_database("instance/grades.sqlite3")


def test_migration_respects_destination_lock(tmp_path: Path, monkeypatch) -> None:
    """A process owning the new location also excludes migration."""
    monkeypatch.chdir(tmp_path)
    destination = Path("instance/grades.sqlite3")
    destination.parent.mkdir()
    with sqlite3.connect("grades.sqlite3") as connection:
        connection.execute("CREATE TABLE fixture(id INTEGER)")
    with database_run_lock(destination), pytest.raises(AlreadyRunningError):
        migrate_legacy_database(str(destination))
    assert Path("grades.sqlite3").exists()
    assert not destination.exists()
