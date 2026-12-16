"""Copies the state of the freezers and their new readings from the store API into the database."""
from datetime import UTC, datetime

from storecloud.db import Database
from storecloud.storeapi import StoreApi, StoreReading


def sync_freezers(api: StoreApi, db: Database) -> int:
    """One pass over all freezers. Returns the number of freezers read."""
    freezers = api.freezers()
    # Read everything from the store API first, then write it in one transaction. The writes were
    # once one commit per freezer and another per readings batch; on a slow filesystem that pushed
    # a pass past the acceptance stall window (see `db.Database.save_sync`).
    readings: dict[str, list[StoreReading]] = {}
    for state in freezers:
        newest = db.newest_reading_ts(state.id)
        since = datetime.fromtimestamp(newest, UTC) if newest is not None else None
        readings[state.id] = api.readings(state.id, since=since, limit=1000)
    db.save_sync(freezers, readings)
    return len(freezers)
