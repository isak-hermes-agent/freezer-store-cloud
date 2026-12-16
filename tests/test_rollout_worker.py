"""The rollout under the real background worker, over wall-clock time.

The other rollout tests drive `Worker.run_once` by hand on a clock they move, so they
never exercise the worker thread and the request threads sharing one database. This
test starts the service with `background=True` on a file-backed SQLite database, as
`acceptance/` does, and fails if a pass stalls long enough to starve the rollout.
"""
import time

from fastapi.testclient import TestClient

from storecloud.app import create_app
from storecloud.config import Settings
from storecloud.fakestore.app import in_process_api
from storecloud.fakestore.world import FakeStore, Timings

# The timings of the acceptance tests: an install takes about half a second.
FAST = dict(download=0.3, install=0.2, reading_interval=0.1, request_ttl=10.0)
ALL = [f"frys-{n:02d}" for n in range(1, 11)]
NEW = "2.0.0"

# The same idea as `acceptance/conftest.py`: with these timings nothing stands still for
# long, so a pass that takes this long has starved the rollout.
STALL_SECONDS = 3.0
TIMEOUT = 30.0


def _wait(client: TestClient, deadline: float) -> float:
    """Start a rollout and poll it to `completed`; returns the longest no-change gap seen."""
    started = time.monotonic()
    while len(client.get("/freezers").json()) != 10:
        assert time.monotonic() < deadline, "the first read of the store did not finish"
        time.sleep(0.02)

    response = client.post("/rollouts", json={"version": NEW})
    assert response.status_code == 201, response.text
    rollout_id = response.json()["id"]

    last = None
    changed_at = time.monotonic()
    worst = 0.0
    while True:
        rollout = client.get(f"/rollouts/{rollout_id}").json()
        if rollout["state"] == "completed":
            return worst
        now = time.monotonic()
        snapshot = (rollout["state"], tuple(f["state"] for f in rollout["freezers"]))
        if snapshot != last:
            last, changed_at = snapshot, now
        else:
            worst = max(worst, now - changed_at)
        assert now - started < TIMEOUT, f"the rollout did not complete: {snapshot}"


def test_the_rollout_completes_under_the_real_background_worker(tmp_path):
    store = FakeStore(timings=Timings(**FAST))
    settings = Settings(_env_file=None, database_url=f"sqlite:///{tmp_path / 'service.db'}",
                        poll_interval_seconds=0.05, offline_after_seconds=5)
    app = create_app(settings, store_api=in_process_api(store))
    with TestClient(app) as client:
        worst = _wait(client, time.monotonic() + TIMEOUT)
    assert worst < STALL_SECONDS, f"a pass starved the rollout for {worst:.1f}s"
