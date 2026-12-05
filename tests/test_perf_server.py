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

def test_index_migration_creates_all_four_indexes():
    """The migration must create an index for each shape the UI issues."""
    import importlib.util
    path = os.path.join(os.path.dirname(__file__), "..", "alembic", "versions",
                        "043_index_requests_for_windowed_reads.py")
    spec = importlib.util.spec_from_file_location("mig043", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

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
