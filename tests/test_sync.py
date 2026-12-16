"""Syncing freezer state and readings from the store API into the database in one pass."""
from sqlalchemy import event, text

from storecloud.db import Database
from storecloud.sync import sync_freezers

ALL = [f"frys-{n:02d}" for n in range(1, 11)]


def file_db(tmp_path) -> Database:
    # A file-backed database, so the SQLite pragmas under test actually apply (they do not to
    # the in-memory database the other tests use).
    return Database(f"sqlite:///{tmp_path / 'service.db'}")


def test_a_pass_stores_every_freezer_and_its_readings(store, api, tmp_path):
    db = file_db(tmp_path)
    assert sync_freezers(api, db) == 10
    assert [f.id for f in db.freezers()] == ALL
    assert db.freezer("frys-01").software_version == "1.4.2"
    assert len(db.readings("frys-01", 1000)) == 1   # the store makes the first reading at once


def test_a_pass_updates_freezers_instead_of_duplicating_them(store, api, clock, tmp_path):
    db = file_db(tmp_path)
    sync_freezers(api, db)
    store.start_install("frys-01", "2.0.0")
    clock.advance(21)                                    # the install finishes
    sync_freezers(api, db)
    assert [f.id for f in db.freezers()] == ALL          # still ten rows
    assert db.freezer("frys-01").software_version == "2.0.0"


def test_a_second_pass_adds_no_duplicate_readings(store, api, tmp_path):
    db = file_db(tmp_path)
    sync_freezers(api, db)
    before = len(db.readings("frys-01", 1000))
    sync_freezers(api, db)
    assert len(db.readings("frys-01", 1000)) == before


def test_a_pass_writes_in_one_transaction(store, api, tmp_path):
    """One commit for a whole pass, not one per freezer and another per readings batch. The
    per-row commits were what made a pass seconds long and the rollout stall (the acceptance
    stall guard)."""
    db = file_db(tmp_path)
    sync_freezers(api, db)                     # create the rows first
    commits = []
    event.listen(db.engine, "commit", lambda connection: commits.append(1))
    sync_freezers(api, db)
    assert len(commits) == 1


def test_sqlite_uses_wal_and_normal_sync(tmp_path):
    """A committed pass survives a process crash without an fsync per commit, which is what the
    worker's many small writes used to pay for."""
    db = file_db(tmp_path)
    with db.engine.connect() as connection:
        assert connection.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert connection.execute(text("PRAGMA synchronous")).scalar() == 1   # NORMAL
