"""Offline monthly accounting, including actual process death and concurrent workers."""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import pytest

from klh_poko.live.base import UsageEvent
from klh_poko.live.projects import NoHealthyProject, ProjectLedger, ProjectUsage


class Clock:
    def __init__(self) -> None:
        self.current = datetime(2026, 1, 15, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.current


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def ledger(tmp_path: Path, clock: Clock) -> Iterator[ProjectLedger]:
    with closing(
        ProjectLedger(tmp_path / "usage.db", ["east", "west"], reservation_tokens=50, now=clock)
    ) as result:
        yield result


def test_parallel_wakes_across_workers_choose_and_reserve_atomically(
    ledger: ProjectLedger, tmp_path: Path, clock: Clock
) -> None:
    with closing(
        ProjectLedger(tmp_path / "usage.db", ["east", "west"], reservation_tokens=50, now=clock)
    ) as second:
        launch = Barrier(2)

        def wake(worker: ProjectLedger) -> list[str]:
            launch.wait(timeout=5)
            return [worker.reserve().alias for _ in range(10)]

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(wake, [ledger, second]))
        assert Counter(results[0] + results[1]) == {"east": 10, "west": 10}
        assert ledger.snapshot() == dict.fromkeys(["east", "west"], ProjectUsage(0, 0, 500))
    assert sum(v.reserved for v in ledger.snapshot().values()) == 500


def test_usage_page_can_read_while_another_worker_is_accounting(tmp_path: Path) -> None:
    path = tmp_path / "usage.db"
    with closing(ProjectLedger(path, ["east", "west"])) as ledger:
        lease = ledger.reserve()
        committed = ledger.snapshot()
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("DELETE FROM reservations WHERE id = ?", (lease.id,))
            assert ledger.snapshot() == committed
            writer.rollback()
        assert ledger.snapshot() == committed


def test_long_and_short_turns_and_ties_choose_using_tokens(ledger: ProjectLedger) -> None:
    long = ledger.reserve()
    assert long.alias == "east"
    ledger.connected(long)
    ledger.record_usage(long, UsageEvent(131, 0))
    assert ledger.snapshot()["east"] == ProjectUsage(131, 0, 0)
    for total in [40, 40, 40, 11]:
        short = ledger.reserve()
        assert short.alias == "west"
        ledger.connected(short)
        ledger.record_usage(short, UsageEvent(total, 0, True))
        ledger.settle(short)
    assert ledger.snapshot()["west"] == ProjectUsage(131, 0, 0)
    ledger.settle(long)
    assert ledger.reserve().alias == "east"  # equal tokens, fewer previous selections


def test_actual_replaces_estimate_and_equal_totals_on_distinct_turns_count(
    ledger: ProjectLedger,
) -> None:
    lease = ledger.reserve()
    ledger.connected(lease)
    for report in (
        UsageEvent(turn=0),
        UsageEvent(11, 0),
        UsageEvent(20, 0, True),
        UsageEvent(20, 0, True),
        UsageEvent(11, 0),
        UsageEvent(20, 1, True),
        UsageEvent(300, 0),  # stale
    ):
        ledger.record_usage(lease, report)
    assert ledger.snapshot()[lease.alias] == ProjectUsage(40, 0, 0)
    ledger.record_usage(lease, UsageEvent(turn=2, turn_complete=True))
    assert ledger.snapshot()[lease.alias] == ProjectUsage(40, 0, 50)
    ledger.record_usage(lease, UsageEvent(0, 3, True))
    assert ledger.snapshot()[lease.alias] == ProjectUsage(40, 50, 0)
    ledger.settle(lease)
    ledger.settle(lease)
    ledger.record_usage(lease, UsageEvent(100, 4))
    assert ledger.snapshot()[lease.alias] == ProjectUsage(40, 50, 0)


def test_resumed_transport_and_fresh_provider_session_account_separately(
    ledger: ProjectLedger,
) -> None:
    lease = ledger.reserve()
    ledger.connected(lease)
    ledger.record_usage(lease, UsageEvent(9, 0))
    ledger.connected(lease, resumed=True)
    ledger.record_usage(lease, UsageEvent(9))  # standalone replay before any new content
    ledger.record_usage(lease, UsageEvent(13, 0, True))  # same unfinished turn
    ledger.connected(lease, resumed=True)
    ledger.record_usage(lease, UsageEvent(13, turn_complete=True))
    ledger.record_usage(lease, UsageEvent(13, 0, True))  # next turn after completion
    assert ledger.snapshot()[lease.alias] == ProjectUsage(26, 0, 0)
    ledger.connected(lease)  # failed resumption led to a fresh session on the same alias
    assert ledger.snapshot()[lease.alias] == ProjectUsage(26, 0, 50)
    ledger.record_usage(lease, UsageEvent(13, 0))
    ledger.settle(lease)
    assert ledger.snapshot()[lease.alias] == ProjectUsage(39, 0, 0)


def test_utc_rollover_preserves_affinity_and_month_of_each_generation(
    ledger: ProjectLedger,
    clock: Clock,
) -> None:
    taipei = timezone(timedelta(hours=8))
    clock.current = datetime(2026, 2, 1, 7, 59, tzinfo=taipei)
    lease = ledger.reserve()
    ledger.connected(lease)
    ledger.record_usage(lease, UsageEvent(15, 0))
    clock.current += timedelta(minutes=2)
    ledger.record_usage(lease, UsageEvent(20, 0, True))
    assert ledger.snapshot("2026-01")[lease.alias] == ProjectUsage(20, 0, 0)
    assert ledger.snapshot()[lease.alias] == ProjectUsage(0, 0, 0)
    ledger.record_usage(lease, UsageEvent(7, 1))
    assert ledger.reserve().alias != lease.alias
    ledger.settle(lease)
    assert ledger.snapshot()[lease.alias] == ProjectUsage(7, 0, 0)


def test_health_cooldown_expiry_exclusion_and_key_rotation(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "usage.db"
    with closing(ProjectLedger(path, ["only"], now=clock)) as one:
        pending = one.reserve()
        one.mark_unhealthy("only")
        one.settle(pending)
        assert one.snapshot()["only"] == ProjectUsage(0, 0, 0)
        with pytest.raises(NoHealthyProject):
            one.reserve()
        clock.current += timedelta(seconds=60)
        with pytest.raises(NoHealthyProject):
            one.reserve(exclude=["only"])
        assert one.reserve().alias == "only"
        one.mark_unhealthy("only", invalid_key=True)
        clock.current += timedelta(days=2)
        with (
            closing(ProjectLedger(path, ["only"], now=clock)) as worker,
            pytest.raises(NoHealthyProject),
        ):
            worker.reserve()  # another live worker cannot re-enable a rejected key
    with closing(ProjectLedger(path, ["only"], now=clock)) as restarted:
        assert restarted.reserve().alias == "only"


def test_abandon_before_handshake_and_failed_failover_do_not_charge(
    ledger: ProjectLedger,
) -> None:
    first = ledger.reserve()
    ledger.settle(first)
    ledger.settle(first)
    second = ledger.reserve(exclude=[first.alias])
    ledger.settle(second)
    assert ledger.snapshot() == dict.fromkeys(["east", "west"], ProjectUsage(0, 0, 0))
    connected = ledger.reserve()
    ledger.connected(connected)
    ledger.settle(connected)
    assert ledger.snapshot()[connected.alias] == ProjectUsage(0, 50, 0)


def test_recover_crashed_process_without_reaping_live_workers(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "usage.db"
    with closing(ProjectLedger(path, ["alpha"], now=clock)) as live:
        live.reserve()
        subprocess.run(
            [
                sys.executable,
                "-c",
                """from datetime import UTC, datetime
from pathlib import Path
import os, sys
from klh_poko.live.base import UsageEvent
from klh_poko.live.projects import ProjectLedger
ledger = ProjectLedger(Path(sys.argv[1]), ["alpha"], reservation_tokens=25,
                       now=lambda: datetime(2026, 1, 15, tzinfo=UTC))
ledger.reserve()
ledger.connected(ledger.reserve())
measured = ledger.reserve()
ledger.connected(measured)
ledger.record_usage(measured, UsageEvent(11, 0, True))
os._exit(0)
""",
                str(path),
            ],
            check=True,
            timeout=10,
        )
        for _ in range(2):
            with closing(ProjectLedger(path, ["alpha"], now=clock)) as restarted:
                assert restarted.snapshot()["alpha"] == ProjectUsage(11, 25, 1024)


def test_failed_settlement_rolls_back_and_can_retry(tmp_path: Path, ledger: ProjectLedger) -> None:
    lease = ledger.reserve()
    ledger.connected(lease)
    with closing(sqlite3.connect(tmp_path / "usage.db", isolation_level=None)) as db:
        db.execute("""CREATE TRIGGER simulated_io_failure BEFORE DELETE ON reservations
                      BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
            ledger.settle(lease)
        assert ledger.snapshot()[lease.alias] == ProjectUsage(0, 0, 50)
        db.execute("DROP TRIGGER simulated_io_failure")
    ledger.settle(lease)
    assert ledger.snapshot()[lease.alias] == ProjectUsage(0, 50, 0)


def test_startup_reconciliation_can_retry_after_rollback_on_restored_database(
    tmp_path: Path,
    ledger: ProjectLedger,
    clock: Clock,
) -> None:
    lease = ledger.reserve()
    ledger.connected(lease)
    # Only the SQLite file is restored; the original process owns a different path.
    restored = tmp_path / "restored.db"
    with (
        closing(sqlite3.connect(tmp_path / "usage.db")) as source,
        closing(sqlite3.connect(restored, isolation_level=None)) as copy,
    ):
        source.backup(copy)
        copy.execute("""CREATE TRIGGER simulated_full BEFORE DELETE ON reservations
                        BEGIN SELECT RAISE(ABORT, 'simulated full'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="simulated full"):
            ProjectLedger(restored, ["east"], now=clock)
        assert copy.execute("SELECT estimated FROM monthly").fetchone() == (0,)
        assert copy.execute("SELECT COUNT(*) FROM reservations").fetchone() == (1,)
        copy.execute("DROP TRIGGER simulated_full")
    with closing(ProjectLedger(restored, ["east"], now=clock)) as retry:
        assert retry.snapshot()["east"] == ProjectUsage(0, 50, 0)
    assert ledger.snapshot()["east"] == ProjectUsage(0, 0, 50)
