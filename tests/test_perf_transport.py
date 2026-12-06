"""Tests for the transport-level performance work (CUR-381).

Three things are load-bearing and easy to regress:

1. compression — ``_encode_body`` must gzip compressible payloads only when the
   client asked, must never emit a body bigger than the original, and must send
   ``Vary: Accept-Encoding`` either way;
2. static caching — a repeat request must answer ``304`` with no body, and a
   ``?v=`` URL must be cacheable for a year;
3. cost-plugin fan-out — ``_fetch_all`` must run vendors concurrently and must
   isolate a raising plugin instead of blanking the whole payload.
"""
import json
import os
import tempfile
from unittest.mock import MagicMock

import pytest

from src.server import LCPHandler


class _TestHandler(LCPHandler):
    """In-process handler that skips socketserver auto-handle."""

    def __init__(self, path="/", method="GET", engine=None, headers=None):
        self.path = path
        self.command = method
        self.headers = headers or {}
        self.request_version = "HTTP/1.1"
        self.requestline = f"{method} {path} HTTP/1.1"
        self.raw_requestline = f"{method} {path} HTTP/1.1".encode()
        self.client_address = ("127.0.0.1", 0)
        self.send_response = MagicMock()
        self.send_header = MagicMock()
        self.end_headers = MagicMock()
        self.wfile = MagicMock()
        self.wfile.write = MagicMock()
        self.rfile = MagicMock()
        self.rfile.read = MagicMock(return_value=b"{}")
        self._write_chunk = MagicMock()
        self.engine = engine
        self.log_error = MagicMock()

    def header_names(self):
        return [c.args[0] for c in self.send_header.call_args_list]

    def header_map(self):
        return {c.args[0]: c.args[1] for c in self.send_header.call_args_list}

    def status(self):
        return self.send_response.call_args.args[0]


# ── 1. compression ────────────────────────────────────────────────────────

class TestCompression:
    def test_compressible_body_is_gzipped_when_client_asks(self):
        h = _TestHandler(headers={"Accept-Encoding": "gzip, deflate"})
        body = b"x" * 5000
        out, hdrs = h._encode_body(body, "application/json")
        assert len(out) < len(body)
        assert hdrs["Content-Encoding"] == "gzip"
        assert hdrs["Vary"] == "Accept-Encoding"

    def test_no_compression_without_accept_encoding(self):
        h = _TestHandler(headers={})
        body = b"x" * 5000
        out, hdrs = h._encode_body(body, "text/html")
        assert out == body
        assert "Content-Encoding" not in hdrs
        assert hdrs.get("Vary") == "Accept-Encoding"

    def test_gzip_q0_is_treated_as_refusal(self):
        h = _TestHandler(headers={"Accept-Encoding": "gzip;q=0, identity"})
        out, hdrs = h._encode_body(b"y" * 5000, "text/css")
        assert "Content-Encoding" not in hdrs

    def test_small_bodies_are_not_compressed(self):
        h = _TestHandler(headers={"Accept-Encoding": "gzip"})
        out, hdrs = h._encode_body(b"{}", "application/json")
        assert out == b"{}"
        assert "Content-Encoding" not in hdrs

    def test_already_compressed_types_are_not_compressed(self):
        h = _TestHandler(headers={"Accept-Encoding": "gzip"})
        body = b"\x00" * 5000
        out, hdrs = h._encode_body(body, "font/woff2")
        assert out == body
        assert "Content-Encoding" not in hdrs

    def test_send_json_honours_compression(self):
        h = _TestHandler(headers={"Accept-Encoding": "gzip"})
        h._send_json({"blob": "a" * 4000})
        hdrs = h.header_map()
        assert hdrs.get("Content-Encoding") == "gzip"
        written = h.wfile.write.call_args.args[0]
        # The body on the wire is the compressed one, and Content-Length matches.
        assert int(hdrs["Content-Length"]) == len(written)
        assert len(written) < 4000


# ── 2. static caching ─────────────────────────────────────────────────────

class TestStaticCaching:
    def test_serves_etag_and_immutable_for_versioned_url(self):
        h = _TestHandler(path="/static/dashboard.css?v=123")
        h._serve_static()
        assert h.status() == 200
        hdrs = h.header_map()
        assert "ETag" in hdrs
        assert "immutable" in hdrs["Cache-Control"]
        assert hdrs.get("X-Content-Type-Options") == "nosniff"

    def test_repeat_request_with_matching_etag_is_304(self):
        first = _TestHandler(path="/static/theme.css?v=123")
        first._serve_static()
        etag = first.header_map()["ETag"]

        second = _TestHandler(path="/static/theme.css?v=123",
                              headers={"If-None-Match": etag})
        second._serve_static()
        assert second.status() == 304
        second.wfile.write.assert_not_called()

    def test_unversioned_url_is_revalidated_not_pinned(self):
        h = _TestHandler(path="/static/theme.css")
        h._serve_static()
        assert h.header_map()["Cache-Control"] == "no-cache"

    def test_missing_file_is_404(self):
        h = _TestHandler(path="/static/nope-does-not-exist.css")
        h._serve_static()
        assert h.status() == 404


# ── 3. cost-plugin fan-out ────────────────────────────────────────────────

class TestPluginFanOut:
    def _registry(self, plugins):
        from src.api.cost_plugins.base import PluginRegistry
        reg = PluginRegistry.__new__(PluginRegistry)
        reg._plugins = plugins
        return reg

    def test_fetch_all_is_concurrent_not_serial(self):
        import time
        from src.api.cost_plugins.base import PluginRegistry

        class Slow:
            def __init__(self, delay):
                self.delay = delay

            def fetch_summary(self):
                time.sleep(self.delay)
                return {"ok": True}

        reg = self._registry({f"p{i}": Slow(0.2) for i in range(4)})
        t0 = time.perf_counter()
        out = reg.fetch_all_summaries()
        elapsed = time.perf_counter() - t0
        assert len(out) == 4
        # Serial would be ~0.8 s; concurrent is ~0.2 s.
        assert elapsed < 0.5

    def test_one_failing_plugin_does_not_blank_the_payload(self):
        class Good:
            def fetch_summary(self):
                return {"ok": True}

        class Bad:
            def fetch_summary(self):
                raise RuntimeError("vendor exploded")

        reg = self._registry({"good": Good(), "bad": Bad()})
        out = reg.fetch_all_summaries()
        assert out["good"] == {"ok": True}
        assert out["bad"] is None

    def test_single_plugin_failure_is_also_isolated(self):
        class Bad:
            def fetch_balance(self):
                raise RuntimeError("nope")

        reg = self._registry({"bad": Bad()})
        assert reg.fetch_all_balances() == {"bad": None}
