# Rollouts

A **rollout** is one decision by an operator to bring a set of freezers to one software
version. The service carries it out in the background: it tells each freezer to install
the version and then follows that freezer until it is done. This is the backend of
`docs/features/remote-software-installation.md`; the dashboard is a separate piece.

## States

A rollout is either:

| `state` | Meaning |
| --- | --- |
| `running` | At least one freezer is not `installed` yet. |
| `completed` | Every freezer of the rollout is `installed`. |

Every freezer in a rollout has a state that follows the store API's install:

```
pending → sent → downloading → installing → installed
```

- `pending`: the freezer has not been told to install yet.
- `sent`: the install command went out; the freezer has not reported anything yet.
- `downloading`, `installing`, `installed`: what the freezer's `install` reports.

Only one rollout runs at a time.

## HTTP API

### `POST /rollouts`

```json
{"version": "2.0.0", "freezer_ids": ["frys-01", "frys-02"]}
```

- Only `version` is required.
- `freezer_ids` defaults to every known freezer that does not already run `version`,
  in store order (`frys-01` … `frys-10`). Freezers are only ever excluded by default
  when the service knows they are on the version, so a freezer that finished a rollout
  is left out of the next default rollout even before the next sync catches up.
- Answers `201` with the rollout (below).
- `404` when the version is not installable (it is not in `GET /software`).
- `422` when a freezer id is unknown or repeated in `freezer_ids`, or `version` is missing.
- `409` when another rollout is `running`.

Validation order matters: the version (`404`) is checked before the freezer ids (`422`).
The running check and the insert share one critical section, so two concurrent `POST`s
leave exactly one `running` rollout (one `201`, the rest `409`).

### `GET /rollouts` and `GET /rollouts/{id}`

`GET /rollouts` returns every rollout, newest first. `GET /rollouts/{id}` returns one;
an unknown id answers `404`. Both use this shape and no other fields:

```json
{
  "id": 1,
  "version": "2.0.0",
  "state": "running",
  "created_at": "2026-11-20T09:16:00Z",
  "finished_at": null,
  "freezers": [
    {"freezer_id": "frys-01", "state": "installed"},
    {"freezer_id": "frys-03", "state": "pending"}
  ]
}
```

`created_at` is when the rollout started; `finished_at` is set when it becomes
`completed` and is `null` while it runs. Times are Unix seconds in the database and
ISO 8601 UTC in the API.

## The background engine

`rollout.py` holds `RolloutEngine`. `Worker.run_once` calls `rollouts.run_once()` on
every poll interval, after `sync_freezers` and the maintenance approver, so a rollout
advances once per pass. The engine is reachable from the endpoints as
`worker.rollouts`.

`RolloutEngine.start(version, freezer_ids=None)` does the checks and persists the
rollout (`running`, `created_at=clock()`, `finished_at=None`) with one ordered
`pending` freezer row per id. It raises `UnknownVersion`, `UnknownFreezer`,
`DuplicateFreezer` or `RolloutRunning`; `app.py` maps those to `404`, `422`, `422`
and `409`.

`RolloutEngine.run_once()` advances every running rollout one step and returns how
many freezers changed state. For each freezer not yet `installed`:

- `pending`: send `api.install(freezer_id, version)`. On success the freezer becomes
  `sent`. If the store refuses with `already_installed` it becomes `installed`.
  Any other error leaves it `pending` so the next pass retries — one bad freezer does
  not stop the rollout or crash the loop.
- otherwise: read the freezer (`api.freezer(freezer_id)`) and map its `install` —
  `downloading`, `installing` and `installed` keep their name; no install yet (or a
  `failed` install) keeps `sent`.

When a freezer becomes `installed`, its stored `software_version` is updated to the
rollout version at once. This keeps the database ahead of the next sync, so a default
rollout started right after a completed one excludes the freezer it just installed.
When every freezer is `installed`, the rollout becomes `completed` with
`finished_at=clock()`.

All `pending` freezers of a rollout are sent in one pass; there is no canary ordering.

## Persistence

`db.py` holds the two tables:

- `rollouts`: `id`, `version`, `state`, `created_at`, `finished_at`.
- `rollout_freezers`: `id`, `rollout_id`, `freezer_id`, `position`, `state`, with a
  unique constraint on `(rollout_id, freezer_id)`.

`Database` has the methods the engine and endpoints use: create a rollout with its
ordered freezers, fetch one or all rollouts (newest first), fetch a rollout's freezers
by position, find the running rollout, set a freezer's state, finish a rollout and
update a freezer's `software_version`.

## Design notes

- The engine takes its `StoreApi` and clock as parameters, so tests use the fake store
  and a controlled clock with no network and no waiting.
- Only `storeapi.py` knows the store API's HTTP details; only `db.py` opens sessions.
- State lives in the database, so a rollout survives a restart and picks up on the
  next pass.
