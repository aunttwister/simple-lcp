"""Key-level spend_limit is enforced: create/rotate write and move a key-scoped Budget.

The defect: api_keys.spend_limit was stored, shown and copied on rotate, but the request
path only evaluates Budget rows (_check_budget_block), and key creation never wrote one.
"""

import importlib.util
import os
import sys
import types

import pytest
from sqlalchemy import create_engine

from src.api.key_manager import KeyManager
import src.api.key_manager as key_manager_mod
from src.api.models import ApiKey, Base, Budget, get_session


@pytest.fixture
def km(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'keys.db'}")
    Base.metadata.create_all(engine)
    return KeyManager(engine, str(tmp_path)), engine


class TestCreateKeyBudget:
    def test_spend_limit_creates_blocking_key_budget(self, km):
        manager, engine = km
        result = manager.create_key(name="Capped", spend_limit=50.0)
        with get_session(engine) as s:
            rows = s.query(Budget).all()
            assert len(rows) == 1
            b = rows[0]
            assert b.key_id == result["id"]
            assert b.amount == 50.0
            assert b.period == "total"
            assert b.unit == "usd"
            assert b.action == "block"
            assert b.status == "active"
            assert b.profile is None and b.provider is None

    def test_zero_spend_limit_creates_no_budget(self, km):
        manager, engine = km
        manager.create_key(name="Unlimited")
        with get_session(engine) as s:
            assert s.query(Budget).count() == 0

    def test_key_and_budget_are_one_transaction(self, km, monkeypatch):
        """If the budget insert fails, the key must not be committed on its own."""
        manager, engine = km
        real_commit = None
        from src.api import key_manager as km_mod
        orig_budget = km_mod.Budget

        def boom(*a, **k):
            raise RuntimeError("budget insert failed")

        monkeypatch.setattr(km_mod, "Budget", boom)
        with pytest.raises(RuntimeError):
            manager.create_key(name="Atomic", spend_limit=5.0)
        monkeypatch.setattr(km_mod, "Budget", orig_budget)
        with get_session(engine) as s:
            assert s.query(ApiKey).count() == 0


class TestRotateKeyBudget:
    def test_rotate_repoints_key_budget(self, km):
        manager, engine = km
        created = manager.create_key(name="Capped", spend_limit=50.0)
        rotated = manager.rotate_key(created["id"])
        with get_session(engine) as s:
            rows = s.query(Budget).all()
            assert len(rows) == 1
            assert rows[0].key_id == rotated["id"]
            assert rows[0].amount == 50.0
            assert s.query(Budget).filter(Budget.key_id == created["id"]).count() == 0

    def test_rotate_without_cap_leaves_no_budget(self, km):
        manager, engine = km
        created = manager.create_key(name="Unlimited")
        manager.rotate_key(created["id"])
        with get_session(engine) as s:
            assert s.query(Budget).count() == 0


def _load_045(connection):
    """Load alembic 045 with a fake alembic.op bound to a live SQLite connection."""
    here = os.path.dirname(__file__)
    path = os.path.join(here, "..", "alembic", "versions", "045_key_spend_limit_budget.py")
    saved_mod, saved_op = sys.modules.get("alembic"), sys.modules.get("alembic.op")
    fake = types.ModuleType("alembic")
    op_mod = types.ModuleType("alembic.op")
    setattr(op_mod, "get_bind", lambda: connection)
    setattr(fake, "op", op_mod)
    sys.modules["alembic"] = fake
    sys.modules["alembic.op"] = op_mod
    saved_path = sys.path[:]
    sys.path = [p for p in sys.path if os.path.abspath(p or ".") != os.path.abspath(os.path.join(here, ".."))]
    try:
        spec = importlib.util.spec_from_file_location("mig045_test", path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path = saved_path
        for key, value in (("alembic", saved_mod), ("alembic.op", saved_op)):
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value


def test_migration_045_backfills_only_capped_keys(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'm.db'}")
    Base.metadata.create_all(engine)
    with get_session(engine) as s:
        s.add(ApiKey(key_hash="h1", key_prefix="lcp_aaaa", name="capped", spend_limit=25.0, status="active"))
        s.add(ApiKey(key_hash="h2", key_prefix="lcp_bbbb", name="open", spend_limit=0.0, status="active"))
        s.commit()
    with engine.connect() as conn:
        mod = _load_045(conn)
        with conn.begin():
            mod.upgrade()
            mod.upgrade()  # idempotent
    with get_session(engine) as s:
        rows = s.query(Budget).all()
        assert len(rows) == 1
        assert rows[0].amount == 25.0
        assert rows[0].period == "total"
        assert rows[0].action == "block"
    with engine.connect() as conn:
        mod = _load_045(conn)
        with conn.begin():
            mod.downgrade()
    with get_session(engine) as s:
        assert s.query(Budget).count() == 0
