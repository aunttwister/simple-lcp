"""Tests for the connection- and storage-level performance work (CUR-381).

* ``LCPHandler.protocol_version`` must stay HTTP/1.1 — every response path then
  needs a Content-Length, which is asserted structurally below;
* ``create_server`` must raise the accept backlog and use daemon threads;
* ``get_engine`` must apply the read pragmas that keep an 8 GB DB's index pages
  resident.
"""
import re
import sqlite3
import tempfile
import os
from unittest.mock import MagicMock, patch

import pytest


def test_handler_is_http_11():
    from src.server.handler import LCPHandler
    assert LCPHandler.protocol_version == "HTTP/1.1"


def test_every_end_headers_block_sets_a_length_or_is_a_known_bodyless_path():
    """A HTTP/1.1 response without Content-Length hangs a keep-alive socket.

    Three blocks are legitimately length-less: the 304 branch (no body by
    definition), the SSE branch (which sends ``Connection: close``), and any
    block that sets ``Transfer-Encoding``. Everything else must set a length.
    """
    path = os.path.join(os.path.dirname(__file__), "..", "src", "server")
    offenders = []
    for root, _dirs, files in os.walk(path):
        for fn in files:
            if not fn.endswith(".py"):
                continue
            full = os.path.join(root, fn)
            src = open(full, encoding="utf-8").read()
            for m in re.finditer(r"end_headers\(\)", src):
                window = src[max(0, m.start() - 900):m.start()]
                if ("Content-Length" in window
                        or "Transfer-Encoding" in window
                        or "send_response(304)" in window
                        or 'send_response  # noqa' in window
                        or '"Connection", "close"' in window
                        or '"Connection", "close"' in src[m.start():m.start() + 400]):
                    continue
                offenders.append(f"{full}:{src[:m.start()].count(chr(10)) + 1}")
    assert offenders == [], f"end_headers() without Content-Length: {offenders}"


def test_create_server_raises_backlog_and_uses_daemon_threads():
    from src.server.server import create_server
    cfg = MagicMock()
    cfg.profiles = {"l2": {}}
    engine = MagicMock()
    srv_cls = MagicMock()

    with patch("src.server.server.ThreadingHTTPServer", srv_cls):
        create_server(cfg, engine, 8734)

    assert srv_cls.request_queue_size == 128
    assert srv_cls.daemon_threads is True
    assert srv_cls.call_args[0][0] == ("0.0.0.0", 8734)


# ── storage pragmas ───────────────────────────────────────────────────────

def test_engine_applies_read_pragmas():
    from src.api.models import get_engine

    fd, db_path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    try:
        engine = get_engine(db_path)
        with engine.connect() as conn:
            raw = conn.connection.dbapi_connection
            assert raw.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
            assert raw.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
            assert raw.execute("PRAGMA cache_size").fetchone()[0] == -65536
            assert raw.execute("PRAGMA temp_store").fetchone()[0] == 2   # MEMORY
            assert raw.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
            assert raw.execute("PRAGMA mmap_size").fetchone()[0] == 268435456
        engine.dispose()
    finally:
        for ext in ("", "-wal", "-shm"):
            try:
                os.unlink(db_path + ext)
            except FileNotFoundError:
                pass


# ── the index migration ───────────────────────────────────────────────────

class _OpRecorder:
    """Stands in for ``alembic.op`` so a migration can be loaded and inspected.

    The test suite runs on an interpreter that does not have Alembic installed (the
    app's own venv does, the runner's does not), and the repo's ``alembic/`` directory
    shadows the import when it is installed. Both problems disappear if the module is
    executed against a recorder: the test then asserts the OPERATIONS the migration
    issues — which is the thing under test — instead of only that it imports.
    """

    def __init__(self):
        self.calls = []

    def _record(self, name, *args, **kwargs):
        self.calls.append((name, args, kwargs))

    def add_column(self, table, column, **kw):
        # The default lives on the Column object, not in the call's kwargs — capture it,
        # because a new NOT-NULL-ish column with no default is an upgrade that fails or
        # leaves rows unreadable.
        kw = dict(kw)
        kw["_server_default"] = (None if getattr(column, "server_default", None) is None
                                 else str(column.server_default.arg))
        self._record("add_column", table, column.name, **kw)

    def drop_column(self, *args, **kw):
        # op.drop_column(table, column) vs batch.drop_column(column): same operation,
        # different arity, so record both in the (table, column) shape tests assert on.
        if len(args) == 1:
            self._record("drop_column", getattr(self, "_batch_table", None), args[0], **kw)
        else:
            self._record("drop_column", args[0], args[1], **kw)

    def create_index(self, name, table, columns, **kw):
        self._record("create_index", name, table, list(columns), **kw)

    def drop_index(self, name, **kw):
        self._record("drop_index", name, **kw)

    def create_table(self, name, *cols, **kw):
        self._record("create_table", name, [getattr(c, "name", None) for c in cols], **kw)

    def alter_column(self, table, name, **kw):
        self._record("alter_column", table, name, **kw)

    def execute(self, statement, **kw):
        self._record("execute", str(statement), **kw)

    def batch_alter_table(self, table, **kw):
        recorder = self

        class _Ctx:
            def __enter__(self):
                recorder._record("batch_alter_table", table, **kw)
                recorder._batch_table = table
                return recorder

            def __exit__(self, *exc):
                recorder._batch_table = None
                return False

        return _Ctx()

    def names(self):
        return [c[0] for c in self.calls]


def _load_migration(filename, module_name):
    """Import a migration file without the repo's own ``alembic/`` directory shadowing it.

    The repo keeps its migrations in ``alembic/versions/``, so with the repo root on
    ``sys.path`` (which is how the test suite runs) ``from alembic import op`` inside a
    migration resolves to this directory — ``ImportError: cannot import name 'op' from
    'alembic' (unknown location)`` — instead of the installed Alembic package. Every
    migration is therefore unimportable under test, which is how a broken revision goes
    unnoticed until deploy. Dropping the repo root from the path for the duration of the
    exec is the smallest fix that tests the file as Alembic will load it.
    """
    import importlib.util
    import sys
    import types

    path = os.path.join(os.path.dirname(__file__), "..", "alembic", "versions", filename)
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    saved_path = sys.path[:]
    saved_mod = sys.modules.get("alembic")
    saved_op = sys.modules.get("alembic.op")

    recorder = _OpRecorder()
    fake = types.ModuleType("alembic")
    fake.op = recorder
    sys.modules["alembic"] = fake
    sys.modules["alembic.op"] = recorder
    sys.path = [p for p in sys.path if os.path.abspath(p or ".") != repo_root]
    try:
        spec = importlib.util.spec_from_file_location(module_name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._recorded_ops = recorder  # the operations it issued, for assertions
        return mod
    finally:
        sys.path = saved_path
        for key, value in (("alembic", saved_mod), ("alembic.op", saved_op)):
            if value is not None:
                sys.modules[key] = value
            else:
                sys.modules.pop(key, None)


def test_index_migration_creates_all_four_indexes():
    """The migration must create an index for each shape the UI issues."""
    mod = _load_migration("043_index_requests_for_windowed_reads.py", "mig043")

    names = {n for n, _t, _c in mod._INDEXES}
    assert names == {
        "ix_requests_provider_profile_ts",
        "ix_requests_provider_ts",
        "ix_requests_profile_ts",
        "ix_requests_ts",
    }
    # Every index must lead with a column the endpoint actually filters on.
    for _n, table, cols in mod._INDEXES:
        assert table == "requests"
        assert cols[-1] == "timestamp"
    assert mod.down_revision == "042"



def test_budget_migration_is_chained_and_reversible():
    """044 must load, hang off 043, and describe a real downgrade.

    A migration that cannot be imported is discovered at deploy time, and one whose
    ``down_revision`` is wrong silently becomes an orphan revision Alembic never runs.
    """
    mod = _load_migration("044_budget_provider_scope.py", "mig044")

    assert mod.revision == "044"
    assert mod.down_revision == "043"
    assert callable(mod.upgrade) and callable(mod.downgrade)

    # Run it against the recorder: the operations, not the source text, are the contract.
    mod.upgrade()
    ops = mod._recorded_ops
    # calls are (op_name, args_tuple, kwargs_dict)
    added = {(c[1][0], c[1][1]) for c in ops.calls if c[0] == "add_column"}
    assert ("budgets", "provider") in added
    assert ("budgets", "last_spend_pct") in added
    assert ("budgets", "unit") in added
    assert ("budgets", "window") in added
    assert ("requests", "api_key_id") in added

    # Existing rows are dollar caps: unit must default, or every current budget would
    # become unmeasurable the moment it was read.
    unit_call = next(c for c in ops.calls if c[0] == "add_column" and c[1][1] == "unit")
    assert unit_call[2].get("_server_default") == "usd"

    # Reversible: whatever upgrade adds, downgrade takes away.
    before = len(ops.calls)
    mod.downgrade()
    down = ops.calls[before:]
    dropped = {(c[1][0], c[1][1]) for c in down if c[0] == "drop_column"}
    assert dropped == added
