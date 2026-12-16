"""Persistence (SQLAlchemy; SQLite by default). Timestamps are Unix seconds (UTC)."""
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Engine,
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
    state: Mapped[str] = mapped_column(String(16))          # running | completed
    created_at: Mapped[float] = mapped_column(Float)
    finished_at: Mapped[float | None] = mapped_column(Float, nullable=True)


class RolloutFreezer(Base):
    """One freezer of a rollout, with its position in the rollout and its state."""

    __tablename__ = "rollout_freezers"
    __table_args__ = (UniqueConstraint("rollout_id", "freezer_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rollout_id: Mapped[int] = mapped_column(ForeignKey("rollouts.id"), index=True)
    freezer_id: Mapped[str] = mapped_column(String(64))
    position: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16))          # pending | sent | downloading | installing | installed


def tune_sqlite(engine: Engine) -> None:
    """SQLite: WAL journal and NORMAL sync, applied to every connection.

    SQLite's defaults (`journal_mode=delete`, `synchronous=FULL`) fsync once per commit. The
    worker commits many rows per pass (ten freezer states, their readings, each rollout freezer),
    so on a slow filesystem a pass costs seconds and no rollout step lands inside the acceptance
    stall window. WAL keeps a commit durable across a process crash — only an OS crash can lose
    the last commits — at a fraction of the cost, which is what this single-process service wants.
    A no-op for in-memory databases, where WAL does not apply.
    """
    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection: Any, connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.close()


class Database:
    def __init__(self, url: str):
        options: dict[str, Any] = {"connect_args": {"check_same_thread": False}} if url.startswith("sqlite") else {}
        if url in ("sqlite://", "sqlite:///:memory:"):
            options["poolclass"] = StaticPool  # one shared in-memory database
        self.engine = create_engine(url, **options)
        if url.startswith("sqlite"):
            tune_sqlite(self.engine)   # before the first connection, so create_all sees it too
        Base.metadata.create_all(self.engine)

    def session(self) -> Session:
        return Session(self.engine, expire_on_commit=False)

    @staticmethod
    def _upsert_freezer(session: Session, state: FreezerState) -> None:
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

    @staticmethod
    def _add_readings(session: Session, freezer_id: str, readings: list[StoreReading]) -> None:
        """Adds the readings newer than the newest one already stored for this freezer."""
        newest = session.scalar(select(func.max(Reading.ts)).where(Reading.freezer_id == freezer_id))
        for reading in readings:
            if newest is None or reading.ts.timestamp() > newest:
                session.add(Reading(
                    freezer_id=freezer_id, ts=reading.ts.timestamp(), temperature_c=reading.temperature_c,
                    setpoint_c=reading.setpoint_c, door_open=reading.door_open, defrosting=reading.defrosting,
                ))

    def save_sync(self, states: list[FreezerState], readings: dict[str, list[StoreReading]]) -> None:
        """One transaction for a whole sync pass: every freezer state and its new readings.

        A pass used to commit once per freezer and once more for its readings — twenty fsyncs on
        an overlay filesystem, seconds of the poll interval, and so long between two rollout steps
        that the acceptance stall guard fired (see `docs/architecture.md`). One commit keeps the
        pass cheap and the database consistent: a reader never sees a freezer without its readings.
        """
        with self.session() as session, session.begin():
            for state in states:
                self._upsert_freezer(session, state)
                self._add_readings(session, state.id, readings.get(state.id, []))

    def newest_reading_ts(self, freezer_id: str) -> float | None:
        with self.session() as session:
            return session.scalar(select(func.max(Reading.ts)).where(Reading.freezer_id == freezer_id))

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

    def create_rollout(self, version: str, freezer_ids: list[str], created_at: float) -> Rollout:
        """A `running` rollout with one `pending` row per freezer, in the order given."""
        with self.session() as session, session.begin():
            rollout = Rollout(version=version, state="running", created_at=created_at, finished_at=None)
            session.add(rollout)
            session.flush()   # assign rollout.id before the rows that reference it
            for position, freezer_id in enumerate(freezer_ids):
                session.add(RolloutFreezer(rollout_id=rollout.id, freezer_id=freezer_id,
                                           position=position, state="pending"))
        return rollout

    def rollout(self, rollout_id: int) -> Rollout | None:
        with self.session() as session:
            return session.get(Rollout, rollout_id)

    def rollouts(self) -> list[Rollout]:
        """Newest first."""
        with self.session() as session:
            return list(session.scalars(select(Rollout).order_by(Rollout.id.desc())))

    def running_rollout(self) -> Rollout | None:
        with self.session() as session:
            return session.scalar(select(Rollout).where(Rollout.state == "running").order_by(Rollout.id))

    def rollout_freezers(self, rollout_id: int) -> list[RolloutFreezer]:
        """In the order the rollout listed them."""
        with self.session() as session:
            query = (select(RolloutFreezer).where(RolloutFreezer.rollout_id == rollout_id)
                     .order_by(RolloutFreezer.position))
            return list(session.scalars(query))

    def set_rollout_freezer_state(self, rollout_freezer_id: int, state: str) -> None:
        with self.session() as session, session.begin():
            row = session.get(RolloutFreezer, rollout_freezer_id)
            row.state = state

    def finish_rollout(self, rollout_id: int, finished_at: float) -> None:
        with self.session() as session, session.begin():
            rollout = session.get(Rollout, rollout_id)
            rollout.state, rollout.finished_at = "completed", finished_at

    def update_freezer_software_version(self, freezer_id: str, version: str) -> None:
        with self.session() as session, session.begin():
            freezer = session.get(Freezer, freezer_id)
            if freezer is not None:
                freezer.software_version = version
