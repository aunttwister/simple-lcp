"""Request accounting must survive transient SQLite write-lock contention."""

import sqlite3
import threading
import time

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import OperationalError

from src.api.models import Base
from src.api.request_pipeline import record_cost


def _locked_engine(path):
    engine = create_engine(f"sqlite:///{path}")

    @event.listens_for(engine, "connect")
    def _fast_busy_timeout(dbapi_connection, _record):
        dbapi_connection.execute("PRAGMA journal_mode=WAL")
        dbapi_connection.execute("PRAGMA busy_timeout=50")

    Base.metadata.create_all(engine)
    return engine


def _cost():
    return {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "cache_hit_tokens": 0,
        "cache_miss_tokens": 10,
        "cost": 0.001,
        "latency_ms": 12,
    }


def test_record_cost_retries_until_locked_database_is_released(tmp_path, monkeypatch):
    monkeypatch.setenv("LCP_DB_WRITE_RETRIES", "5")
    monkeypatch.setenv("LCP_DB_WRITE_BACKOFF_MS", "20")
    path = tmp_path / "costs.db"
    engine = _locked_engine(path)

    locker = sqlite3.connect(str(path), timeout=0, isolation_level=None,
                             check_same_thread=False)
    locker.execute("BEGIN IMMEDIATE")

    def release():
        time.sleep(0.35)
        locker.commit()

    t = threading.Thread(target=release)
    t.start()
    try:
        record_cost(engine, "l2", "m", "provider", _cost(), True, None, [])
    finally:
        t.join()
        locker.close()

    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM requests")).scalar() == 1


def test_record_cost_gives_up_after_bounded_retries(tmp_path, monkeypatch):
    monkeypatch.setenv("LCP_DB_WRITE_RETRIES", "3")
    monkeypatch.setenv("LCP_DB_WRITE_BACKOFF_MS", "10")
    path = tmp_path / "costs.db"
    engine = _locked_engine(path)

    locker = sqlite3.connect(str(path), timeout=0, isolation_level=None,
                             check_same_thread=False)
    locker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(OperationalError):
            record_cost(engine, "l2", "m", "provider", _cost(), True, None, [])
    finally:
        locker.rollback()
        locker.close()

    with engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM requests")).scalar() == 0
