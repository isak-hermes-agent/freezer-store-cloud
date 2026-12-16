"""Persistence (SQLAlchemy; SQLite by default). Timestamps are Unix seconds (UTC)."""
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Float,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    create_engine,
    event,
    func,
    select,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.pool import StaticPool

from storecloud.storeapi import FreezerState, StoreReading


class Base(DeclarativeBase):
    pass


class Freezer(Base):
    """Latest known state of a freezer, as last read from the store API."""

    __tablename__ = "freezers"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    online: Mapped[bool] = mapped_column(Boolean)      # what the store API reported
    last_seen: Mapped[float] = mapped_column(Float)    # when the store last heard from the freezer
    software_version: Mapped[str] = mapped_column(String(32))
    temperature_c: Mapped[float] = mapped_column(Float)
    setpoint_c: Mapped[float] = mapped_column(Float)
    door_open: Mapped[bool] = mapped_column(Boolean)
    defrosting: Mapped[bool] = mapped_column(Boolean)


class Reading(Base):
    __tablename__ = "readings"
    __table_args__ = (UniqueConstraint("freezer_id", "ts"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    freezer_id: Mapped[str] = mapped_column(ForeignKey("freezers.id"), index=True)
    ts: Mapped[float] = mapped_column(Float)
    temperature_c: Mapped[float] = mapped_column(Float)
    setpoint_c: Mapped[float] = mapped_column(Float)
    door_open: Mapped[bool] = mapped_column(Boolean)
    defrosting: Mapped[bool] = mapped_column(Boolean)


class MaintenanceDecision(Base):
    """A maintenance request this service approved or rejected."""

    __tablename__ = "maintenance_decisions"

    request_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    freezer_id: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(32))
    params: Mapped[dict[str, Any]] = mapped_column(JSON)
    technician: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decision: Mapped[str] = mapped_column(String(16))   # approve | reject
    reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    decided_at: Mapped[float] = mapped_column(Float)


class Rollout(Base):
    """One decision to bring a set of freezers to one software version."""

    __tablename__ = "rollouts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(16))            # running | completed
    created_at: Mapped[float] = mapped_column(Float)          # Unix seconds (UTC)
    finished_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class RolloutFreezer(Base):
    """One freezer of one rollout, and how its install is going."""

    __tablename__ = "rollout_freezers"
    __table_args__ = (UniqueConstraint("rollout_id", "freezer_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rollout_id: Mapped[int] = mapped_column(ForeignKey("rollouts.id"), index=True)
    freezer_id: Mapped[str] = mapped_column(String(64))
    position: Mapped[int] = mapped_column(Integer)            # order the operator gave
    state: Mapped[str] = mapped_column(String(16))            # pending|sent|downloading|installing|installed
    install_id: Mapped[str | None] = mapped_column(String(64), nullable=True)  # store API install id


class Database:
    def __init__(self, url: str):
        options: dict[str, Any] = {"connect_args": {"check_same_thread": False}} if url.startswith("sqlite") else {}
        if url in ("sqlite://", "sqlite:///:memory:"):
            options["poolclass"] = StaticPool  # one shared in-memory database
        self.engine = create_engine(url, **options)
        if url.startswith("sqlite"):
            self._make_sqlite_concurrent()
        Base.metadata.create_all(self.engine)

    def _make_sqlite_concurrent(self) -> None:
        """Let the background worker and the request threads use SQLite at the same time.

        The service writes from a background thread while request threads read and write.
        In the default rollback-journal mode a reader and a writer exclude each other, so
        each has to wait out the other's whole transaction; a busy writer then holds the
        rollout back for seconds. Write-ahead logging removes that exclusion (readers never
        block the writer and the writer never blocks readers), and a busy timeout absorbs
        the brief moment two writers meet. In-memory databases have a single connection and
        are unaffected; the pragmas are harmless there.
        """
        @event.listens_for(self.engine, "connect")
        def _set_pragmas(connection, _record) -> None:
            cursor = connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=30000")
            cursor.close()

    def session(self) -> Session:
        return Session(self.engine, expire_on_commit=False)

    def newest_reading_ts(self, freezer_id: str) -> float | None:
        with self.session() as session:
            return session.scalar(select(func.max(Reading.ts)).where(Reading.freezer_id == freezer_id))

    def save_sync(self, freezers: list[FreezerState], readings: dict[str, list[StoreReading]]) -> None:
        """Save every freezer state and the new readings of every freezer in one transaction.

        A pass reads ten freezers. Saving each one in its own transaction means thirty
        commits a pass; on SQLite every commit is a durability barrier that also has to
        wait for the lock the request threads hold, so a pass could outlast the poll
        interval and starve the rollout. The store reads are done before this call, so
        the one write transaction covers the inserts alone and holds the lock briefly.
        """
        with self.session() as session, session.begin():
            for state in freezers:
                self._save_freezer(session, state)
            for freezer_id, items in readings.items():
                newest = session.scalar(select(func.max(Reading.ts)).where(Reading.freezer_id == freezer_id))
                for reading in items:
                    if newest is None or reading.ts.timestamp() > newest:
                        session.add(Reading(
                            freezer_id=freezer_id, ts=reading.ts.timestamp(),
                            temperature_c=reading.temperature_c, setpoint_c=reading.setpoint_c,
                            door_open=reading.door_open, defrosting=reading.defrosting,
                        ))

    @staticmethod
    def _save_freezer(session: Session, state: FreezerState) -> None:
        freezer = session.get(Freezer, state.id)
        if freezer is None:
            freezer = Freezer(id=state.id)
            session.add(freezer)
        freezer.name = state.name
        freezer.online = state.online
        freezer.last_seen = state.last_seen.timestamp()
        freezer.software_version = state.software_version
        freezer.temperature_c = state.temperature_c
        freezer.setpoint_c = state.setpoint_c
        freezer.door_open = state.door_open
        freezer.defrosting = state.defrosting

    def freezers(self) -> list[Freezer]:
        with self.session() as session:
            return list(session.scalars(select(Freezer).order_by(Freezer.id)))

    def freezer(self, freezer_id: str) -> Freezer | None:
        with self.session() as session:
            return session.get(Freezer, freezer_id)

    def readings(self, freezer_id: str, limit: int) -> list[Reading]:
        """Newest first."""
        with self.session() as session:
            query = (select(Reading).where(Reading.freezer_id == freezer_id)
                     .order_by(Reading.ts.desc()).limit(limit))
            return list(session.scalars(query))

    def save_decision(self, decision: MaintenanceDecision) -> None:
        with self.session() as session, session.begin():
            session.merge(decision)

    def decisions(self, limit: int) -> list[MaintenanceDecision]:
        """Newest first."""
        with self.session() as session:
            query = (select(MaintenanceDecision)
                     .order_by(MaintenanceDecision.decided_at.desc(), MaintenanceDecision.request_id.desc())
                     .limit(limit))
            return list(session.scalars(query))

    def create_rollout(self, version: str, freezer_ids: list[str], now: float) -> Rollout:
        """New rollout in state 'running' over freezer_ids, in that order (position 0..n),
        every freezer starting in state 'pending'. Returns the stored Rollout."""
        with self.session() as session, session.begin():
            rollout = Rollout(version=version, state="running", created_at=now, finished_at=None)
            session.add(rollout)
            session.flush()   # assigns the id the freezers reference
            for position, freezer_id in enumerate(freezer_ids):
                session.add(RolloutFreezer(rollout_id=rollout.id, freezer_id=freezer_id,
                                           position=position, state="pending", install_id=None))
        return rollout

    def rollout(self, rollout_id: int) -> Rollout | None:
        with self.session() as session:
            return session.get(Rollout, rollout_id)

    def rollouts(self) -> list[Rollout]:
        """Newest first (id desc)."""
        with self.session() as session:
            return list(session.scalars(select(Rollout).order_by(Rollout.id.desc())))

    def running_rollout(self) -> Rollout | None:
        """The rollout in state 'running', or None."""
        with self.session() as session:
            return session.scalar(select(Rollout).where(Rollout.state == "running").order_by(Rollout.id.desc()))

    def rollout_freezers(self, rollout_id: int) -> list[RolloutFreezer]:
        """By position asc."""
        with self.session() as session:
            query = (select(RolloutFreezer).where(RolloutFreezer.rollout_id == rollout_id)
                     .order_by(RolloutFreezer.position))
            return list(session.scalars(query))

    def set_rollout_freezer_state(self, rollout_id: int, freezer_id: str, state: str,
                                  install_id: str | None = None) -> None:
        """Sets `state`; sets `install_id` only when a value is given."""
        with self.session() as session, session.begin():
            row = session.scalar(select(RolloutFreezer).where(RolloutFreezer.rollout_id == rollout_id,
                                                              RolloutFreezer.freezer_id == freezer_id))
            if row is None:
                return
            row.state = state
            if install_id is not None:
                row.install_id = install_id

    def finish_rollout(self, rollout_id: int, now: float) -> None:
        """state='completed', finished_at=now."""
        with self.session() as session, session.begin():
            rollout = session.get(Rollout, rollout_id)
            if rollout is None:
                return
            rollout.state = "completed"
            rollout.finished_at = now
