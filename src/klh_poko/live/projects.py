"""Choose a Gemini project at wake and reconcile its UTC monthly Poko token usage.

A turn belongs to the month in which it starts. A known request total replaces
that turn's reservation. Without a total a connected turn settles at the fixed
reservation size. A failed initial handshake costs zero. Only aliases enter
this module; the Live factory owns the alias-to-credential mapping.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import IO
from uuid import uuid4

from klh_poko.live.base import UsageEvent


class NoHealthyProject(RuntimeError):
    """No configured project is eligible for a new session."""


@dataclass(frozen=True, slots=True)
class ProjectReservation:
    id: str
    alias: str


@dataclass(frozen=True, slots=True)
class ProjectUsage:
    actual: int
    estimated: int
    reserved: int


def _now() -> datetime:
    return datetime.now(UTC)


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS monthly (
        month TEXT, alias TEXT, actual INTEGER NOT NULL DEFAULT 0,
        estimated INTEGER NOT NULL DEFAULT 0, selections INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (month, alias))""",
    """CREATE TABLE IF NOT EXISTS reservations (
        id TEXT PRIMARY KEY, owner TEXT NOT NULL, alias TEXT NOT NULL, month TEXT NOT NULL,
        estimate INTEGER NOT NULL, connected INTEGER NOT NULL DEFAULT 0, sample INTEGER,
        turn INTEGER, complete INTEGER NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS health (
        alias TEXT PRIMARY KEY, cooldown_until REAL NOT NULL, invalid INTEGER NOT NULL)""",
)


class ProjectLedger:
    """One shared instance per server process, on a local POSIX filesystem.

    BEGIN IMMEDIATE serializes selection with the reservation write, including
    other workers using the same file. A per-instance OS lock identifies dead
    workers at startup without expiring a live conversation or trusting a PID.
    """

    def __init__(
        self,
        path: Path,
        aliases: Sequence[str],
        *,
        reservation_tokens: int = 1024,
        cooldown_seconds: float = 60,
        now: Callable[[], datetime] = _now,
    ) -> None:
        import fcntl  # File locks are only required for dual-project routing.

        self._aliases = tuple(aliases)
        if (
            isinstance(aliases, str)
            or not self._aliases
            or len(set(aliases)) != len(aliases)
            or not all(re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", alias) for alias in aliases)
        ):
            raise ValueError("expected unique, stable project aliases")
        if reservation_tokens <= 0 or cooldown_seconds <= 0:
            raise ValueError("reservation and cooldown must be positive")
        self._estimate = reservation_tokens
        self._cooldown = cooldown_seconds
        self._now = now
        self._mutex = RLock()
        self._owner = uuid4().hex
        lock_dir = path.with_name(path.name + ".owners")
        lock_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock_path = lock_dir / self._owner
        self._owner_file: IO[bytes] | None = None
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        try:
            with self._transaction() as db:
                for statement in _SCHEMA:
                    db.execute(statement)
                self._owner_file = self._lock_path.open("xb")
                fcntl.flock(self._owner_file, fcntl.LOCK_EX)
                # Acquire inside the DB transaction so a concurrent starter cannot
                # discover the file between creation and the lock acquisition.
                stale: list[Path] = []
                live_owners: set[str] = set()
                for other in lock_dir.iterdir():
                    if other == self._lock_path:
                        continue
                    try:
                        owner_file = other.open("rb")
                    except FileNotFoundError:
                        # A committed shutdown/recovery can finish unlinking concurrently.
                        continue
                    with owner_file:
                        try:
                            fcntl.flock(owner_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            live_owners.add(other.name)
                            continue
                    stale.append(other)
                # Restoring just the SQLite file also leaves leases with no OS owner.
                owners = db.execute("SELECT DISTINCT owner FROM reservations").fetchall()
                for (owner,) in owners:
                    if owner not in live_owners:
                        self._settle_owner(db, owner)
                if not live_owners:
                    # A service restart can pick up a rotated key under its existing alias.
                    db.execute("UPDATE health SET invalid = 0")
            # Orphan reconciliation committed. Never delete its recovery marker
            # before commit: a failed transaction must be recoverable on retry.
            for other in stale:
                other.unlink(missing_ok=True)
        except BaseException:
            self._db.close()
            if self._owner_file is not None:
                self._owner_file.close()
                self._lock_path.unlink(missing_ok=True)
            raise

    @contextmanager
    def _transaction(self, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
        with self._mutex:
            self._db.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.commit()
            except BaseException:
                self._db.rollback()
                raise

    def _time(self) -> datetime:
        now = self._now()
        if now.utcoffset() is None:
            raise ValueError("ledger clock must be timezone-aware")
        return now.astimezone(UTC)

    @staticmethod
    def _usage(db: sqlite3.Connection, month: str, alias: str) -> tuple[ProjectUsage, int]:
        settled = db.execute(
            "SELECT actual, estimated, selections FROM monthly WHERE month = ? AND alias = ?",
            (month, alias),
        ).fetchone()
        actual, estimated, selections = settled or (0, 0, 0)
        active_actual, reserved = db.execute(
            """SELECT COALESCE(SUM(sample), 0),
                      COALESCE(SUM(CASE WHEN sample IS NULL THEN estimate ELSE 0 END), 0)
               FROM reservations WHERE month = ? AND alias = ?""",
            (month, alias),
        ).fetchone()
        return ProjectUsage(actual + active_actual, estimated, reserved), selections

    def snapshot(self, month: str | None = None) -> dict[str, ProjectUsage]:
        """Settled and active actual tokens, settled estimates, and outstanding estimates."""
        with self._transaction(read_only=True) as db:
            period = month or self._time().strftime("%Y-%m")
            return {alias: self._usage(db, period, alias)[0] for alias in self._aliases}

    def reserve(self, *, exclude: Collection[str] = ()) -> ProjectReservation:
        """Select the least-used healthy alias and immediately reserve one turn."""
        with self._transaction() as db:
            now = self._time()
            month = now.strftime("%Y-%m")
            unhealthy = {
                row[0]
                for row in db.execute(
                    "SELECT alias FROM health WHERE invalid OR cooldown_until > ?",
                    (now.timestamp(),),
                )
            }
            scores: dict[str, tuple[int, int]] = {}
            for alias in self._aliases:
                if alias in exclude or alias in unhealthy:
                    continue
                usage, selections = self._usage(db, month, alias)
                scores[alias] = (usage.actual + usage.estimated + usage.reserved, selections)
            if not scores:
                raise NoHealthyProject("No healthy Gemini project is available")
            alias = min(scores, key=scores.__getitem__)
            lease = ProjectReservation(uuid4().hex, alias)
            db.execute(
                """INSERT INTO monthly(month, alias, selections) VALUES (?, ?, 1)
                   ON CONFLICT(month, alias) DO UPDATE SET selections = selections + 1""",
                (month, alias),
            )
            db.execute(
                """INSERT INTO reservations(id, owner, alias, month, estimate)
                   VALUES (?, ?, ?, ?, ?)""",
                (lease.id, self._owner, alias, month, self._estimate),
            )
            return lease

    def _row(self, db: sqlite3.Connection, lease: ProjectReservation) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM reservations WHERE id = ? AND alias = ? AND owner = ?",
            (lease.id, lease.alias, self._owner),
        ).fetchone()

    @staticmethod
    def _book_turn(db: sqlite3.Connection, row: sqlite3.Row) -> None:
        if row["connected"]:
            sample = row["sample"]
            db.execute(
                """INSERT INTO monthly(month, alias, actual, estimated) VALUES (?, ?, ?, ?)
                   ON CONFLICT(month, alias) DO UPDATE SET actual = actual + excluded.actual,
                                                   estimated = estimated + excluded.estimated""",
                (row["month"], row["alias"], sample or 0, row["estimate"] if sample is None else 0),
            )

    def connected(self, lease: ProjectReservation, *, resumed: bool = False) -> None:
        """Call once per successful handshake, before consuming its stream.

        A resumed transport starts its own ordinals but retains the last
        provider turn and its high-water mark. A fresh provider session on the
        same key closes the previous turn and acquires its own reservation.
        """
        with self._transaction() as db:
            row = self._row(db, lease)
            if row is None:
                raise ValueError("unknown project reservation")
            if resumed:
                if not row["connected"]:
                    raise ValueError("cannot resume before connecting")
                db.execute("UPDATE reservations SET turn = NULL WHERE id = ?", (lease.id,))
                return
            self._book_turn(db, row)
            db.execute(
                """UPDATE reservations SET month = ?, connected = 1,
                   turn = NULL, sample = NULL, complete = 0 WHERE id = ?""",
                (self._time().strftime("%Y-%m"), lease.id),
            )

    def record_usage(self, lease: ProjectReservation, event: UsageEvent) -> None:
        """Apply a turn snapshot or boundary from the currently connected adapter.

        Duplicate or decreasing snapshots cannot inflate a request. An ordinal
        arrives with first model content; a metadata-only suffix may still
        revise a completed turn, even on a resumed transport.
        """
        with self._transaction() as db:
            row = self._row(db, lease)
            if row is None or not row["connected"]:
                return
            previous = row["turn"]
            turn = event.turn
            if previous is not None and turn is not None and turn < previous:
                return
            if turn is not None and turn != previous and (previous is not None or row["complete"]):
                self._book_turn(db, row)
                sample = None
                complete = False
                month = self._time().strftime("%Y-%m")
            else:
                sample = row["sample"]
                complete = bool(row["complete"])
                month = row["month"]
            if event.total_tokens is not None:
                if event.total_tokens < 0:
                    raise ValueError("negative provider token count")
                sample = max(sample or 0, event.total_tokens)
            db.execute(
                """UPDATE reservations SET month = ?, turn = ?, sample = ?, complete = ?
                   WHERE id = ?""",
                (
                    month,
                    previous if turn is None else turn,
                    sample,
                    complete or event.turn_complete,
                    lease.id,
                ),
            )

    def mark_unhealthy(self, alias: str, *, invalid_key: bool = False) -> None:
        """Cool down new routing, or disable a rejected credential until service restart."""
        if alias not in self._aliases:
            raise ValueError("unknown project alias")
        with self._transaction() as db:
            until = 0 if invalid_key else self._time().timestamp() + self._cooldown
            db.execute(
                """INSERT INTO health(alias, cooldown_until, invalid) VALUES (?, ?, ?)
                   ON CONFLICT(alias) DO UPDATE SET
                       cooldown_until = MAX(cooldown_until, excluded.cooldown_until),
                       invalid = MAX(invalid, excluded.invalid)""",
                (alias, until, invalid_key),
            )

    def settle(self, lease: ProjectReservation) -> None:
        """Release exactly once, including failed connects and cancellations."""
        with self._transaction() as db:
            row = self._row(db, lease)
            if row is not None:
                self._book_turn(db, row)
                db.execute("DELETE FROM reservations WHERE id = ?", (lease.id,))

    def _settle_owner(self, db: sqlite3.Connection, owner: str) -> None:
        for row in db.execute("SELECT * FROM reservations WHERE owner = ?", (owner,)):
            self._book_turn(db, row)
        db.execute("DELETE FROM reservations WHERE owner = ?", (owner,))

    def close(self) -> None:
        """Settle this instance's remaining leases and release its OS ownership lock."""
        with self._mutex:
            if self._owner_file is None:
                return
            with self._transaction() as db:
                self._settle_owner(db, self._owner)
            self._db.close()
            self._owner_file.close()
            self._owner_file = None
            self._lock_path.unlink(missing_ok=True)
