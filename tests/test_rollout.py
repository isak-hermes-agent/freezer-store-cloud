"""The rollout engine: order, state transitions and a full run on the fake store."""
import pytest

from storecloud.db import Database
from storecloud.fakestore.world import FakeStore, Timings
from storecloud.rollout import default_freezers, run_once
from storecloud.sync import sync_freezers

NEW = "2.0.0"
ALL = [f"frys-{n:02d}" for n in range(1, 11)]
# Short install timings, as the acceptance tests use, so a few clock steps finish an install.
FAST = Timings(download=0.3, install=0.2, reading_interval=0.1)


@pytest.fixture
def db() -> Database:
    return Database("sqlite://")


@pytest.fixture
def store(clock) -> FakeStore:
    return FakeStore(clock=clock, timings=FAST)


def a_pass(api, db, clock) -> None:
    """One background pass: read the freezers, then advance the rollout with those states."""
    states = sync_freezers(api, db)
    run_once(api, db, clock(), states)


def run_to_end(api, db, clock, limit: int = 200) -> None:
    """Move the clock and run passes until the running rollout is completed."""
    for _ in range(limit):
        if db.running_rollout() is None:
            return
        a_pass(api, db, clock)
        clock.advance(0.1)
    raise AssertionError("the rollout did not complete")


# -- default_freezers --------------------------------------------------------------------


def test_default_freezers_is_every_freezer_not_on_the_version(api, db):
    sync_freezers(api, db)
    assert default_freezers(db, NEW) == ALL
    assert default_freezers(db, "1.4.2") == []


def test_default_freezers_skips_freezers_already_on_the_version_and_keeps_id_order(api, db, store):
    sync_freezers(api, db)
    store.freezers["frys-05"].software_version = NEW
    store.freezers["frys-02"].software_version = NEW
    sync_freezers(api, db)
    assert default_freezers(db, NEW) == [fid for fid in ALL if fid not in ("frys-02", "frys-05")]


# -- create_rollout ----------------------------------------------------------------------


def test_create_rollout_stores_the_order_and_every_freezer_pending(db, clock):
    rollout = db.create_rollout(NEW, ["frys-04", "frys-02", "frys-09"], clock())
    assert (rollout.version, rollout.state, rollout.finished_at) == (NEW, "running", None)
    freezers = db.rollout_freezers(rollout.id)
    assert [f.freezer_id for f in freezers] == ["frys-04", "frys-02", "frys-09"]
    assert [f.position for f in freezers] == [0, 1, 2]
    assert {f.state for f in freezers} == {"pending"}
    assert {f.install_id for f in freezers} == {None}


def test_rollout_accessors(db, clock):
    assert db.rollout(999) is None and db.running_rollout() is None and db.rollouts() == []
    first = db.create_rollout(NEW, [], clock())
    second = db.create_rollout(NEW, [], clock())
    assert db.running_rollout().id == second.id
    assert [r.id for r in db.rollouts()] == [second.id, first.id]   # newest first
    assert db.rollout(first.id).version == NEW


def test_a_state_transition_keeps_the_stored_install_id(db, clock):
    rollout = db.create_rollout(NEW, ["frys-01"], clock())
    db.set_rollout_freezer_state(rollout.id, "frys-01", "sent", "inst-0001")
    db.set_rollout_freezer_state(rollout.id, "frys-01", "downloading")   # no install id given
    (row,) = db.rollout_freezers(rollout.id)
    assert (row.state, row.install_id) == ("downloading", "inst-0001")


# -- a full run --------------------------------------------------------------------------


def test_a_rollout_runs_its_freezers_to_installed_and_completes(api, db, clock, store):
    sync_freezers(api, db)
    rollout = db.create_rollout(NEW, ["frys-01", "frys-02", "frys-03"], clock())
    run_to_end(api, db, clock)
    done = db.rollout(rollout.id)
    assert done.state == "completed" and done.finished_at is not None
    assert {f.state for f in db.rollout_freezers(rollout.id)} == {"installed"}
    assert {store.freezers[fid].software_version for fid in ("frys-01", "frys-02", "frys-03")} == {NEW}


def test_a_pending_freezer_is_sent_once(api, db, clock, store):
    sync_freezers(api, db)
    rollout = db.create_rollout(NEW, ["frys-01"], clock())
    a_pass(api, db, clock)
    (row,) = db.rollout_freezers(rollout.id)
    assert row.state == "sent" and row.install_id is not None
    # Nothing else is sent while the freezer installs: one install command in the store.
    a_pass(api, db, clock)
    assert len(store.installs) == 1


def test_follow_maps_the_freezer_install_state(api, db, clock):
    sync_freezers(api, db)
    rollout = db.create_rollout(NEW, ["frys-01"], clock())
    a_pass(api, db, clock)
    assert db.rollout_freezers(rollout.id)[0].state == "sent"
    # The store reports downloading, then installing, then installed (download 0.3s, install 0.2s).
    for advance, expected in [(0.1, "downloading"), (0.25, "installing"), (0.3, "installed")]:
        clock.advance(advance)
        a_pass(api, db, clock)
        assert db.rollout_freezers(rollout.id)[0].state == expected


def test_a_rollout_over_no_freezers_does_not_crash(api, db, clock):
    sync_freezers(api, db)
    rollout = db.create_rollout(NEW, [], clock())
    a_pass(api, db, clock)
    assert db.rollout(rollout.id).state == "completed"


# -- refusals from the store -------------------------------------------------------------


def test_already_installed_freezer_is_marked_installed(api, db, clock, store):
    store.freezers["frys-03"].software_version = NEW
    sync_freezers(api, db)
    rollout = db.create_rollout(NEW, ["frys-03"], clock())
    a_pass(api, db, clock)
    assert db.rollout_freezers(rollout.id)[0].state == "installed"
    assert db.rollout(rollout.id).state == "completed"


def test_install_in_progress_stays_pending_then_resolves(api, db, clock, store):
    sync_freezers(api, db)
    api.install("frys-01", NEW)                       # the freezer is already installing
    rollout = db.create_rollout(NEW, ["frys-01"], clock())
    a_pass(api, db, clock)
    assert db.rollout_freezers(rollout.id)[0].state == "pending"   # left for the next pass
    clock.advance(1.0)                               # that install finishes
    a_pass(api, db, clock)
    assert db.rollout_freezers(rollout.id)[0].state == "installed"
    assert db.rollout(rollout.id).state == "completed"


def test_a_failed_install_returns_to_pending_and_is_retried(api, db, clock, store):
    sync_freezers(api, db)
    rollout = db.create_rollout(NEW, ["frys-01"], clock())
    a_pass(api, db, clock)
    first = db.rollout_freezers(rollout.id)[0]
    assert first.state == "sent"
    store.freezers["frys-01"].install.state = "failed"   # the freezer reports a failure
    clock.advance(0.1)
    a_pass(api, db, clock)
    assert db.rollout_freezers(rollout.id)[0].state == "pending"
    clock.advance(0.1)
    a_pass(api, db, clock)
    retried = db.rollout_freezers(rollout.id)[0]
    assert retried.state == "sent"
    assert retried.install_id != first.install_id        # a fresh install command


def test_a_failed_command_leaves_the_freezer_pending(api, db, clock, store):
    states = sync_freezers(api, db)
    rollout = db.create_rollout(NEW, ["frys-01"], clock())
    store.token = "wrong"                                # the store API now refuses the install
    run_once(api, db, clock(), states)                   # must not raise
    assert db.rollout_freezers(rollout.id)[0].state == "pending"
    assert db.rollout(rollout.id).state == "running"     # the pass did not finish it either
