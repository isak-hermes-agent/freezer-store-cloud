"""The rollout HTTP API and its wiring into the worker loop.

The service runs with `background=False`; every test drives it with `worker.run_once()`
and moves the clock by hand, so nothing waits on real time.
"""
NEW = "2.0.0"
ALL = [f"frys-{n:02d}" for n in range(1, 11)]


def run_to_end(worker, clock, limit: int = 400) -> None:
    """Run passes, moving the clock a second each time, until no rollout is running."""
    for _ in range(limit):
        if worker.db.running_rollout() is None:
            return
        worker.run_once()
        clock.advance(1.0)
    raise AssertionError("the rollout did not complete")


def start(client, **body) -> dict:
    response = client.post("/rollouts", json={"version": NEW} | body)
    assert response.status_code == 201, response.text
    return response.json()


# -- starting: the shape of a rollout --------------------------------------------------


def test_start_rollout_covers_every_freezer_in_id_order(worker, client):
    worker.run_once()   # read the freezers first
    rollout = start(client)
    assert rollout["version"] == NEW
    assert rollout["state"] == "running"
    assert rollout["finished_at"] is None
    assert [f["freezer_id"] for f in rollout["freezers"]] == ALL
    assert {f["state"] for f in rollout["freezers"]} == {"pending"}
    assert client.get(f"/rollouts/{rollout['id']}").json()["id"] == rollout["id"]


def test_chosen_freezers_in_the_order_given(worker, client):
    worker.run_once()
    rollout = start(client, freezer_ids=["frys-04", "frys-02"])
    assert [f["freezer_id"] for f in rollout["freezers"]] == ["frys-04", "frys-02"]


def test_default_freezers_exclude_the_ones_already_on_the_version(worker, client, clock):
    worker.run_once()
    start(client, freezer_ids=["frys-01"])
    run_to_end(worker, clock)
    second = start(client)
    ids = [f["freezer_id"] for f in second["freezers"]]
    assert "frys-01" not in ids
    assert len(ids) == 9


# -- refusals, in the order the acceptance tests check ---------------------------------


def test_refusals_in_order(worker, client):
    worker.run_once()
    assert client.post("/rollouts", json={"version": "9.9.9"}).status_code == 404
    assert client.post("/rollouts", json={"version": NEW, "freezer_ids": ["frys-99"]}).status_code == 422
    assert client.post("/rollouts", json={}).status_code == 422
    assert client.post("/rollouts", json={"version": NEW, "freezer_ids": []}).status_code == 422
    assert client.get("/rollouts/999").status_code == 404
    assert client.get("/rollouts").json() == []


def test_one_rollout_at_a_time(worker, client):
    worker.run_once()
    start(client, freezer_ids=["frys-01"])
    assert client.post("/rollouts", json={"version": NEW}).status_code == 409


def test_a_running_rollout_rejects_an_unknown_version_before_the_conflict(worker, client):
    """Version is checked before the running rollout, as the acceptance tests order them."""
    worker.run_once()
    start(client, freezer_ids=["frys-01"])
    assert client.post("/rollouts", json={"version": "9.9.9"}).status_code == 404


# -- the rollout runs to completion ----------------------------------------------------


def test_a_rollout_completes_as_the_worker_runs(worker, client, clock):
    worker.run_once()
    rollout = start(client, freezer_ids=["frys-01", "frys-02"])
    run_to_end(worker, clock)
    done = client.get(f"/rollouts/{rollout['id']}").json()
    assert done["state"] == "completed"
    assert done["finished_at"] is not None
    assert {f["state"] for f in done["freezers"]} == {"installed"}


def test_rollouts_are_newest_first(worker, client, clock):
    worker.run_once()
    first = start(client, freezer_ids=["frys-01"])
    run_to_end(worker, clock)
    second = start(client, freezer_ids=["frys-02"])
    assert [r["id"] for r in client.get("/rollouts").json()] == [second["id"], first["id"]]


# -- the freezer views still carry the software version --------------------------------


def test_freezers_show_the_software_version(worker, client, clock):
    worker.run_once()
    start(client, freezer_ids=["frys-01"])
    run_to_end(worker, clock)
    listed = {f["id"]: f["software_version"] for f in client.get("/freezers").json()}
    assert listed["frys-01"] == NEW
    assert client.get("/freezers/frys-01").json()["software_version"] == NEW
