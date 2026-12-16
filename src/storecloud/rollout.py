"""Rollouts: bringing a set of freezers to one software version (docs/features/remote-software-installation.md).

An operator starts a rollout; this engine carries it out in the background, one step per
pass, following each freezer `pending → sent → downloading → installing → installed`.
"""
import logging
import threading
from collections.abc import Callable

from storecloud.db import Database, Rollout
from storecloud.storeapi import StoreApi, StoreApiError

log = logging.getLogger(__name__)

# What the store API reports about an install, mapped to the state of a freezer in a rollout.
INSTALL_STATES = {"downloading": "downloading", "installing": "installing", "installed": "installed"}


class RolloutError(Exception):
    """A rollout cannot be started as asked."""


class UnknownVersion(RolloutError):
    """The version is not installable (it is not in the store API's software list)."""


class UnknownFreezer(RolloutError):
    """A chosen freezer id is not a freezer of this store."""


class DuplicateFreezer(RolloutError):
    """A freezer id is named more than once in the rollout."""


class RolloutRunning(RolloutError):
    """Another rollout is still running; only one runs at a time."""


class RolloutEngine:
    """Starts rollouts and advances them one step per pass."""

    def __init__(self, api: StoreApi, db: Database, clock: Callable[[], float]) -> None:
        self.api, self.db, self.clock = api, db, clock
        # The service is one process (docs/architecture.md) but FastAPI serves requests on a
        # thread pool, so the check-then-create below must not interleave between two callers.
        self._start_lock = threading.Lock()

    def start(self, version: str, freezer_ids: list[str] | None = None) -> Rollout:
        """Starts a rollout of `version`; `freezer_ids` defaults to the freezers not on it yet."""
        installable = {software.version for software in self.api.software()}
        if version not in installable:
            raise UnknownVersion(f"software {version} cannot be installed")
        # Only one rollout runs at a time, and every read that decides that (and which freezers
        # take part) shares the critical section with the insert. FastAPI serves requests on a
        # thread pool, so without this two callers both see "no running rollout" and both create
        # one; the single shared session would also read concurrently. The service is one
        # process (docs/architecture.md), so a lock is enough.
        with self._start_lock:
            if freezer_ids is None:
                freezer_ids = [f.id for f in self.db.freezers() if f.software_version != version]
            else:
                known = {f.id for f in self.db.freezers()}
                unknown = [freezer_id for freezer_id in freezer_ids if freezer_id not in known]
                if unknown:
                    raise UnknownFreezer(f"no freezer {unknown[0]} in this store")
                if len(set(freezer_ids)) != len(freezer_ids):
                    raise DuplicateFreezer("a freezer is named more than once")
            if self.db.running_rollout() is not None:
                raise RolloutRunning("another rollout is already running")
            return self.db.create_rollout(version, freezer_ids, self.clock())

    def run_once(self) -> int:
        """Advances every running rollout one step. Returns how many freezers advanced."""
        advanced = 0
        for rollout in self.db.rollouts():
            if rollout.state == "running":
                advanced += self._advance(rollout)
        return advanced

    def _advance(self, rollout: Rollout) -> int:
        advanced = 0
        for row in self.db.rollout_freezers(rollout.id):
            if row.state == "installed":
                continue
            new_state = (self._send(rollout, row.freezer_id) if row.state == "pending"
                         else self._follow(row.freezer_id))
            if new_state != row.state:
                self.db.set_rollout_freezer_state(row.id, new_state)
                if new_state == "installed":
                    # Keep the database ahead of the next sync: a default rollout started right
                    # after this one must already exclude the freezer (the store may lag a pass).
                    self.db.update_freezer_software_version(row.freezer_id, rollout.version)
                advanced += 1
        if all(r.state == "installed" for r in self.db.rollout_freezers(rollout.id)):
            self.db.finish_rollout(rollout.id, self.clock())
            log.info("rollout %s of %s completed", rollout.id, rollout.version)
        return advanced

    def _send(self, rollout: Rollout, freezer_id: str) -> str:
        """Tells a freezer to install the rollout version. Keeps `pending` on a transient error."""
        try:
            self.api.install(freezer_id, rollout.version)
            return "sent"
        except StoreApiError as error:
            if error.code == "already_installed":
                return "installed"
            log.warning("install of %s on %s failed: %s", rollout.version, freezer_id, error)
            return "pending"   # retry on the next pass; one bad freezer must not stop the rollout

    def _follow(self, freezer_id: str) -> str:
        """The state the store reports for a freezer that was already told to install."""
        install = self.api.freezer(freezer_id).install
        if install is None:
            return "sent"
        # `failed` (and anything unexpected) keeps `sent`, the states of a rollout are only
        # pending, sent, downloading, installing and installed.
        return INSTALL_STATES.get(install.state, "sent")
