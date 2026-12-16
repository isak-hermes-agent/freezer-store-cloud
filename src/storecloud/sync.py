"""Copies the state of the freezers and their new readings from the store API into the database."""
from datetime import UTC, datetime

from storecloud.db import Database
from storecloud.storeapi import FreezerState, StoreApi, StoreReading


def sync_freezers(api: StoreApi, db: Database) -> list[FreezerState]:
    """One pass over all freezers. Returns the freezer states read, in store order.

    Every store read happens before the single write: a pass makes one database
    transaction, not one per freezer, so the background pass stays short (see
    `Database.save_sync`).
    """
    freezers = api.freezers()
    readings: dict[str, list[StoreReading]] = {}
    for state in freezers:
        newest = db.newest_reading_ts(state.id)
        since = datetime.fromtimestamp(newest, UTC) if newest is not None else None
        readings[state.id] = api.readings(state.id, since=since, limit=1000)
    db.save_sync(freezers, readings)
    return freezers
