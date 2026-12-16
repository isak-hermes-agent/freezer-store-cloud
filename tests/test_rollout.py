"""The rollout engine and its persistence, on the fake store and a controlled clock."""
import threading

import pytest

from storecloud.rollout import DuplicateFreezer, RolloutRunning, UnknownFreezer, UnknownVersion

NEW = "2.0.0"
ALL = [f"frys-{n:02d}" for n in range(1, 11)]


def state(worker, rollout_id: int, freezer_id: str) -> str:
    return next(r.state for r in worker.db.rollout_freezers(rollout_id) if r.freezer_id == freezer_id)


def states(worker, rollout_id: int) -> list[str]:
    return [r.state for r in worker.db.rollout_freezers(rollout_id)]


def run_to_completion(worker, clock, steps: int = 8, seconds: float = 21) -> None:
    for _ in range(steps):
        worker.run_once()
        clock.advance(seconds)


# -- starting a rollout ------------------------------------------------------------------


def test_start_defaults_to_every_freezer_in_id_order(worker):
    worker.run_once()   # reads the freezers into the database
    rollout = worker.rollouts.start(NEW)
    assert (rollout.state, rollout.finished_at) == ("running", None)
    rows = worker.db.rollout_freezers(rollout.id)
    assert [r.freezer_id for r in rows] == ALL
    assert [r.position for r in rows] == list(range(10))
    assert {r.state for r in rows} == {"pending"}
    assert worker.db.running_rollout().id == rollout.id


def test_start_with_chosen_freezers_keeps_the_order_given(worker):
    worker.run_once()
    rollout = worker.rollouts.start(NEW, ["frys-04", "frys-02"])
    assert [r.freezer_id for r in worker.db.rollout_freezers(rollout.id)] == ["frys-04", "frys-02"]


def test_start_defaults_exclude_freezers_already_on_the_version(worker, clock):
    worker.run_once()
    first = worker.rollouts.start(NEW, ["frys-01"])
    run_to_completion(worker, clock)
    assert worker.db.rollout(first.id).state == "completed"
    second = worker.rollouts.start(NEW)
    assert "frys-01" not in [r.freezer_id for r in worker.db.rollout_freezers(second.id)]
    assert len(worker.db.rollout_freezers(second.id)) == 9


# -- the three refusals ------------------------------------------------------------------


def test_unknown_version_is_refused(worker):
    worker.run_once()
    with pytest.raises(UnknownVersion):
        worker.rollouts.start("9.9.9")


def test_unknown_freezer_is_refused(worker):
    worker.run_once()
    with pytest.raises(UnknownFreezer):
        worker.rollouts.start(NEW, ["frys-99"])


def test_a_second_rollout_while_one_runs_is_refused(worker):
    worker.run_once()
    worker.rollouts.start(NEW, ["frys-01"])
    with pytest.raises(RolloutRunning):
        worker.rollouts.start(NEW, ["frys-02"])


def test_a_duplicate_freezer_is_refused(worker):
    worker.run_once()
    with pytest.raises(DuplicateFreezer):
        worker.rollouts.start(NEW, ["frys-01", "frys-01"])


def test_version_is_checked_before_freezer_ids(worker):
    worker.run_once()
    with pytest.raises(UnknownVersion):
        worker.rollouts.start("9.9.9", ["frys-99"])


def test_concurrent_starts_leave_exactly_one_running_rollout(worker):
    worker.run_once()
    results: list[object] = []
    barrier = threading.Barrier(8)

    def start(freezer_id: str) -> None:
        barrier.wait()
        try:
            results.append(worker.rollouts.start(NEW, [freezer_id]))
        except RolloutRunning as refused:
            results.append(refused)

    threads = [threading.Thread(target=start, args=(f"frys-{n:02d}",)) for n in range(1, 9)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    started = [r for r in results if not isinstance(r, RolloutRunning)]
    refused = [r for r in results if isinstance(r, RolloutRunning)]
    assert len(started) == 1 and len(refused) == 7
    assert len(worker.db.rollouts()) == 1


# -- the engine advances a rollout -------------------------------------------------------


def test_freezer_moves_through_its_states(worker, clock):
    worker.run_once()
    rollout = worker.rollouts.start(NEW, ["frys-01"])

    worker.run_once()                     # pending -> send -> sent
    assert state(worker, rollout.id, "frys-01") == "sent"

    clock.advance(1)                      # the freezer is still fetching the software
    worker.run_once()
    assert state(worker, rollout.id, "frys-01") == "downloading"

    clock.advance(12)                     # download done, installing
    worker.run_once()
    assert state(worker, rollout.id, "frys-01") == "installing"

    clock.advance(8)                      # installed
    worker.run_once()
    assert state(worker, rollout.id, "frys-01") == "installed"


def test_rollout_completes_when_every_freezer_is_installed(worker, clock):
    worker.run_once()
    rollout = worker.rollouts.start(NEW, ["frys-01", "frys-02"])
    run_to_completion(worker, clock)
    finished = worker.db.rollout(rollout.id)
    assert finished.state == "completed"
    assert finished.finished_at is not None
    assert states(worker, rollout.id) == ["installed", "installed"]
    assert worker.db.running_rollout() is None


def test_installed_freezer_updates_its_stored_software_version(worker, clock):
    worker.run_once()
    rollout = worker.rollouts.start(NEW, ["frys-01"])
    run_to_completion(worker, clock)
    assert worker.db.freezer("frys-01").software_version == NEW
    assert worker.db.rollout(rollout.id).state == "completed"


def test_run_once_returns_how_many_freezers_advanced(worker, clock):
    worker.run_once()
    worker.rollouts.start(NEW, ["frys-01", "frys-02"])
    assert worker.rollouts.run_once() == 2   # both go pending -> sent
    assert worker.rollouts.run_once() == 2   # both go sent -> downloading
    assert worker.rollouts.run_once() == 0   # still downloading, nothing changes
    clock.advance(21)
    assert worker.rollouts.run_once() == 2   # both reach installed


def test_freezer_already_on_the_version_counts_as_installed(worker, clock, store):
    worker.run_once()
    store.start_install("frys-01", NEW)
    clock.advance(21)
    worker.run_once()                       # the store now reports frys-01 on NEW
    assert worker.db.freezer("frys-01").software_version == NEW
    rollout = worker.rollouts.start(NEW, ["frys-01"])
    worker.rollouts.run_once()              # the store refuses: already_installed
    assert state(worker, rollout.id, "frys-01") == "installed"
    assert worker.db.rollout(rollout.id).state == "completed"


def test_a_busy_freezer_stays_pending_and_is_retried(worker, clock, store):
    worker.run_once()
    # frys-01 is already installing something else, so the store refuses with install_in_progress.
    store.start_install("frys-01", NEW)
    worker.run_once()
    rollout = worker.rollouts.start(NEW, ["frys-01"])
    worker.rollouts.run_once()
    assert state(worker, rollout.id, "frys-01") == "pending"   # retried on a later pass

    clock.advance(21)   # the other install finishes; frys-01 now runs NEW
    worker.run_once()
    worker.rollouts.run_once()   # already_installed -> installed
    assert worker.db.rollout(rollout.id).state == "completed"
