"""The rollout engine: carries an operator's rollout out in the background.

A rollout brings a set of freezers to one software version. Each freezer moves
`pending` -> `sent` -> `downloading` -> `installing` -> `installed` (docs/features/
remote-software-installation.md). The engine never sleeps and makes no store call of
its own: it works from the freezer states the caller read this pass.
"""
from storecloud.db import Database, Rollout, RolloutFreezer
from storecloud.storeapi import FreezerState, StoreApi, StoreApiError

# The install states the store API reports, mapped to the state stored for a freezer.
INSTALL_STATES = {"downloading": "downloading", "installing": "installing",
                  "installed": "installed", "failed": "pending"}


def default_freezers(db: Database, version: str) -> list[str]:
    """Ids, in id order, of stored freezers whose software_version != version."""
    return [freezer.id for freezer in db.freezers() if freezer.software_version != version]


def run_once(api: StoreApi, db: Database, now: float, states: list[FreezerState]) -> None:
    """One background pass: advance every running rollout, then finish it when done.

    `states` is what `sync_freezers` read this pass, so no extra store calls are needed.
    A running rollout is unique; the API enforces it.
    """
    rollout = db.running_rollout()
    if rollout is None:
        return
    by_id = {state.id: state for state in states}
    for item in db.rollout_freezers(rollout.id):
        if item.state == "installed":
            continue
        if item.state == "pending":
            _send(api, db, rollout, item)
        else:
            _follow(db, rollout, item, by_id)
    if all(item.state == "installed" for item in db.rollout_freezers(rollout.id)):
        db.finish_rollout(rollout.id, now)


def _send(api: StoreApi, db: Database, rollout: Rollout, item: RolloutFreezer) -> None:
    """Tell a pending freezer to install. Keeps `pending` on anything that is not a clean send."""
    try:
        install = api.install(item.freezer_id, rollout.version)
    except StoreApiError as error:
        if error.code == "already_installed":
            db.set_rollout_freezer_state(rollout.id, item.freezer_id, "installed")
        # install_in_progress: leave it; the next pass adopts the freezer's current install.
        # Any other error: leave it pending so the next pass sends again.
        return
    db.set_rollout_freezer_state(rollout.id, item.freezer_id, "sent", install.id)


def _follow(db: Database, rollout: Rollout, item: RolloutFreezer, by_id: dict[str, FreezerState]) -> None:
    """Move a sent/downloading/installing freezer on, from the freezer state read this pass."""
    state = by_id.get(item.freezer_id)
    if state is None:
        return
    if state.install is not None and state.install.id == item.install_id:
        db.set_rollout_freezer_state(rollout.id, item.freezer_id, INSTALL_STATES[state.install.state])
    elif state.software_version == rollout.version:
        db.set_rollout_freezer_state(rollout.id, item.freezer_id, "installed")
