"""The service: what it reads from the store and what its own API returns."""
import threading


def test_freezers_after_a_pass(worker, client):
    assert client.get("/freezers").json() == []
    worker.run_once()
    freezers = client.get("/freezers").json()
    assert len(freezers) == 10
    first = freezers[0]
    assert (first["id"], first["name"], first["status"], first["software_version"]) == (
        "frys-01", "Frys 1", "online", "1.4.2")
    assert first["alarm"] is False
    assert client.get("/freezers", params={"status": "offline"}).json() == []
    assert client.get("/freezers/nope").status_code == 404


def test_freezer_not_seen_for_long_counts_as_offline(worker, client, clock):
    worker.run_once()
    clock.advance(31)   # no pass since
    assert client.get("/freezers/frys-01").json()["status"] == "offline"


def test_readings_are_collected_once_each(worker, client, clock):
    worker.run_once()
    clock.advance(10)
    worker.run_once()
    worker.run_once()
    readings = client.get("/freezers/frys-01/readings").json()
    assert len(readings) == 3
    assert readings[0]["ts"] > readings[1]["ts"]   # newest first
    assert client.get("/freezers/frys-01/readings", params={"limit": 1}).json() == readings[:1]
    assert client.get("/freezers/nope/readings").status_code == 404


def test_warm_freezer_raises_an_alarm(worker, client, store):
    store.freezers["frys-02"].setpoint_c = store.freezers["frys-02"].temperature_c = -10.0
    worker.run_once()
    assert client.get("/freezers/frys-02").json()["alarm"] is True
    assert client.get("/summary").json()["alarms"] == 1


def test_defrost_warms_a_freezer_a_little_without_alarm_but_not_a_lot(worker, client, store):
    # The real store warms a freezer gradually; start them where defrosting takes them.
    store.freezers["frys-03"].defrost_until = float("inf")
    store.freezers["frys-03"].temperature_c = -10.0
    store.freezers["frys-04"].defrost_until = float("inf")
    store.freezers["frys-04"].setpoint_c = 20.0
    store.freezers["frys-04"].temperature_c = 28.0
    worker.run_once()
    mild = client.get("/freezers/frys-03").json()
    assert (mild["defrosting"], mild["alarm"]) == (True, False)
    assert client.get("/freezers/frys-04").json()["alarm"] is True


def test_summary(worker, client):
    assert client.get("/summary").json()["last_sync"] is None
    worker.run_once()
    summary = client.get("/summary").json()
    assert (summary["store"], summary["freezers"], summary["online"], summary["offline"]) == ("Ica Teststad", 10, 10, 0)
    assert summary["software"] == {"1.4.2": 10}
    assert summary["last_sync"] is not None and summary["sync_error"] is None


def test_failed_pass_is_reported(worker, client, store):
    store.token = "changed"
    worker.run_once()
    assert "401" in client.get("/summary").json()["sync_error"]


def test_software_is_passed_through(client):
    assert [s["version"] for s in client.get("/software").json()] == ["1.4.2", "2.0.0"]


def test_health_and_dashboard(client):
    assert client.get("/health").json() == {"status": "ok"}
    assert "<html" in client.get("/").text


# -- rollouts over the HTTP API ----------------------------------------------------------


def test_start_rollout_answers_201_with_the_rollout(worker, client):
    worker.run_once()
    response = client.post("/rollouts", json={"version": "2.0.0"})
    assert response.status_code == 201
    rollout = response.json()
    assert (rollout["version"], rollout["state"], rollout["finished_at"]) == ("2.0.0", "running", None)
    assert [f["freezer_id"] for f in rollout["freezers"]] == [f"frys-{n:02d}" for n in range(1, 11)]
    assert {f["state"] for f in rollout["freezers"]} == {"pending"}
    assert client.get(f"/rollouts/{rollout['id']}").json() == rollout


def test_start_rollout_with_chosen_freezers(worker, client):
    worker.run_once()
    rollout = client.post("/rollouts", json={"version": "2.0.0",
                                             "freezer_ids": ["frys-04", "frys-02"]}).json()
    assert [f["freezer_id"] for f in rollout["freezers"]] == ["frys-04", "frys-02"]


def test_rollout_refusals(worker, client):
    worker.run_once()
    assert client.post("/rollouts", json={"version": "9.9.9"}).status_code == 404
    assert client.post("/rollouts", json={"version": "2.0.0", "freezer_ids": ["frys-99"]}).status_code == 422
    assert client.post("/rollouts", json={}).status_code == 422
    assert client.get("/rollouts/999").status_code == 404
    assert client.get("/rollouts").json() == []


def test_only_one_rollout_runs_at_a_time(worker, client):
    worker.run_once()
    assert client.post("/rollouts", json={"version": "2.0.0"}).status_code == 201
    assert client.post("/rollouts", json={"version": "2.0.0", "freezer_ids": ["frys-01"]}).status_code == 409


def test_duplicate_freezer_ids_are_refused_not_a_server_error(worker, client):
    worker.run_once()
    response = client.post("/rollouts", json={"version": "2.0.0", "freezer_ids": ["frys-01", "frys-01"]})
    assert response.status_code == 422, response.text
    assert client.get("/rollouts").json() == []   # nothing was created


def test_concurrent_starts_yield_one_201_and_the_rest_409(worker, client):
    worker.run_once()
    results: list[int] = []
    barrier = threading.Barrier(8)

    def start(n: int) -> None:
        barrier.wait()
        response = client.post("/rollouts", json={"version": "2.0.0", "freezer_ids": [f"frys-{n:02d}"]})
        results.append(response.status_code)

    threads = [threading.Thread(target=start, args=(n,)) for n in range(1, 9)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results.count(201) == 1, sorted(results)
    assert results.count(409) == 7, sorted(results)


def test_rollouts_are_listed_newest_first(worker, client, clock):
    worker.run_once()
    first = client.post("/rollouts", json={"version": "2.0.0", "freezer_ids": ["frys-01"]}).json()
    for _ in range(8):   # run the first rollout to completion
        worker.run_once()
        clock.advance(21)
    second = client.post("/rollouts", json={"version": "2.0.0", "freezer_ids": ["frys-02"]}).json()
    assert [r["id"] for r in client.get("/rollouts").json()] == [second["id"], first["id"]]


def test_rollout_freezer_states_move_over_passes(worker, client, clock):
    worker.run_once()
    rollout = client.post("/rollouts", json={"version": "2.0.0", "freezer_ids": ["frys-01"]}).json()
    seen = []
    for _ in range(6):
        worker.run_once()
        seen.append(client.get(f"/rollouts/{rollout['id']}").json()["freezers"][0]["state"])
        clock.advance(6)
    assert seen[0] == "sent"
    assert "downloading" in seen and "installing" in seen
    assert seen[-1] == "installed"
    assert client.get(f"/rollouts/{rollout['id']}").json()["state"] == "completed"
