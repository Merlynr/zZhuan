from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from zzhuan.db import Database


def test_ai_budget_reservations_persist_across_database_restart(tmp_path: Path) -> None:
    path = tmp_path / "budgets.db"
    db = Database(path)
    db.init_schema()
    assert db.reserve_ai_request_budget("app", "local", "task-a", 2, 1)
    assert not db.reserve_ai_request_budget("app", "local", "task-a", 2, 1)
    db.close()

    db = Database(path)
    db.init_schema()
    try:
        assert db.reserve_ai_request_budget("app", "local", "task-b", 2, 1)
        assert not db.reserve_ai_request_budget("app", "local", "task-c", 2, 1)
    finally:
        db.close()


def test_ai_budget_reservation_is_atomic_across_connections(tmp_path: Path) -> None:
    path = tmp_path / "budget-race.db"
    first = Database(path)
    first.init_schema()
    second = Database(path)
    second.init_schema()
    try:
        def reserve(db: Database) -> bool:
            return db.reserve_ai_request_budget("app", "cloud", None, 1, None)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reserve, (first, second)))
        assert sorted(results) == [False, True]
    finally:
        first.close()
        second.close()


def test_ai_request_budget_resets_at_utc_day_boundary(tmp_path: Path) -> None:
    db = Database(tmp_path / "daily-budget.db")
    db.init_schema()
    try:
        first_day = datetime(2026, 12, 15, 23, 59, tzinfo=timezone.utc)
        next_day = datetime(2026, 12, 16, 0, 1, tzinfo=timezone.utc)
        assert db.reserve_ai_request_budget("app", "cloud", None, 1, None, now=first_day)
        assert not db.reserve_ai_request_budget("app", "cloud", None, 1, None, now=first_day)
        assert db.reserve_ai_request_budget("app", "cloud", None, 1, None, now=next_day)
    finally:
        db.close()
