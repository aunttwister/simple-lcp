"""Tests for the ``agy usage`` quota snapshot (CUR-378).

The consumer Gemini subscription has no vendor numeric cap, so the honest
denominators come from ``agy usage`` (CLI 1.5.22+): remaining-quota buckets per
model group, each sharing a 5-hour and weekly window. These tests pin the
defensive parser (camelCase/snake_case field spellings, missing fields → None,
never raises), and confirm the plugin's subscription card carries the real
5h/weekly percentages when available and omits them when not.
"""

from __future__ import annotations

from unittest import mock

import pytest

from src.api import tools
from src.api.tools import agy_cli, agy_identity
from src.api.cost_plugins.gemini_sub import GeminiSubCostPlugin


# ── parser helpers ─────────────────────────────────────────────────────────


def test_bucket_used_pct_camelcase_and_snake():
    assert agy_cli._bucket_used_pct({"remainingFraction": 0.7}) == 30.0
    assert agy_cli._bucket_used_pct({"remaining_fraction": 0.05}) == 95.0


def test_bucket_used_pct_clamps_and_non_numeric():
    assert agy_cli._bucket_used_pct({"remainingFraction": 1.3}) == 0.0
    assert agy_cli._bucket_used_pct({"remainingFraction": -0.2}) == 100.0
    assert agy_cli._bucket_used_pct({"remainingFraction": "n/a"}) is None
    assert agy_cli._bucket_used_pct({}) is None


def test_bucket_window_normalisation():
    assert agy_cli._bucket_window({"window": "5h"}) == "5h"
    assert agy_cli._bucket_window({"pool": "weekly"}) == "weekly"
    assert agy_cli._bucket_window({"id": "gemini-weekly"}) == "weekly"
    assert agy_cli._bucket_window({"display_name": "Five Hour Limit Remaining"}) == "5h"
    assert agy_cli._bucket_window({"id": "unknown"}) is None


def test_parse_json_shape():
    raw = """{
      "buckets": [
        {"pool": "gemini-5h", "remainingFraction": 0.9, "resetTime": "2026-12-03T01:19:00Z"},
        {"pool": "gemini-weekly", "remainingFraction": 0.65, "resetTime": "2026-12-08T14:02:00Z"}
      ]
    }"""
    parsed = agy_cli._parse_usage_text(raw)
    assert parsed is not None
    assert parsed["five_hour_pct"] == 10.0
    assert parsed["weekly_pct"] == 35.0
    assert parsed["five_hour_reset_at"] == "2026-12-03T01:19:00Z"
    assert parsed["weekly_reset_at"] == "2026-12-08T14:02:00Z"
    assert parsed["source"] == "agy usage"


def test_parse_missing_bucket_field_is_none_not_crash():
    raw = '{"buckets": [{"pool": "gemini-weekly", "remainingFraction": 0.42}]}'
    parsed = agy_cli._parse_usage_text(raw)
    assert parsed["weekly_pct"] == 58.0
    assert parsed["five_hour_pct"] is None  # absent → honest None
    assert parsed["five_hour_reset_at"] is None


def test_parse_non_json_returns_none():
    assert agy_cli._parse_usage_text("not json at all") is None
    assert agy_cli._parse_usage_text("") is None


def test_parse_empty_buckets_returns_none():
    assert agy_cli._parse_usage_text('{"buckets": []}') is None


def test_extract_buckets_nested():
    data = {"result": {"quota": {"buckets": [
        {"id": "gemini-5h", "remainingFraction": 0.5},
        {"id": "gemini-weekly", "remainingFraction": 0.5},
    ]}}}
    buckets = agy_cli._extract_buckets(data)
    assert len(buckets) == 2


# ── usage_snapshot subprocess behaviour ────────────────────────────────────


def _tmp_binary(tmp_path):
    """A fake agy binary path that EXISTS, so usage_snapshot proceeds to _run."""
    p = tmp_path / "agy"
    p.write_text("#!/bin/sh\n")
    return p


@mock.patch.object(agy_cli, "binary_path")
@mock.patch.object(agy_cli, "_run")
def test_usage_snapshot_unknown_subcommand_returns_none(mock_run, mock_bin, tmp_path):
    """A binary that rejects ``usage`` (e.g. 1.5.21) must degrade to None, not raise."""
    mock_bin.return_value = _tmp_binary(tmp_path)
    mock_run.return_value = mock.Mock(
        returncode=1, stdout="", stderr='Error: unexpected argument "usage".')
    assert agy_cli.usage_snapshot() is None
    mock_run.assert_called_once()


@mock.patch.object(agy_cli, "binary_path")
@mock.patch.object(agy_cli, "_run")
def test_usage_snapshot_ok_parses(mock_run, mock_bin, tmp_path):
    mock_bin.return_value = _tmp_binary(tmp_path)
    ok_json = '{"buckets": [{"pool": "gemini-5h", "remainingFraction": 0.8}]}'
    mock_run.return_value = mock.Mock(returncode=0, stdout=ok_json, stderr="")
    snap = agy_cli.usage_snapshot()
    assert snap is not None
    assert snap["five_hour_pct"] == 20.0


@mock.patch.object(agy_cli, "binary_path")
@mock.patch.object(agy_cli, "_run")
def test_usage_snapshot_raises_timeout_becomes_none(mock_run, mock_bin, tmp_path):
    import subprocess
    mock_bin.return_value = _tmp_binary(tmp_path)
    mock_run.side_effect = subprocess.TimeoutExpired(cmd=["agy"], timeout=30)
    assert agy_cli.usage_snapshot() is None


# ── plugin integration: subscription carries real quota when available ──────


def _engine_with_rows():
    from src.api.models import Base, get_engine
    engine = get_engine(":memory:")
    Base.metadata.create_all(engine, tables=[Base.metadata.tables["requests"]])
    return engine


def _bound_plugin(provider="gemini-sub"):
    return GeminiSubCostPlugin(engine=_engine_with_rows()).bind_provider(provider)


@mock.patch.object(agy_cli, "usage_snapshot", return_value={
    "source": "agy usage",
    "five_hour_pct": 10.0, "weekly_pct": 35.0,
    "five_hour_reset_at": "2026-12-03T01:19:00Z",
    "weekly_reset_at": "2026-12-08T14:02:00Z",
    "groups": [], "fetched_at": "2026-12-02T20:00:00Z",
})
def test_fetch_subscription_includes_quota_when_available(mock_snap):
    sub = _bound_plugin().fetch_subscription()
    assert sub is not None
    assert sub["billing"] == "flat"
    assert sub["five_hour_pct"] == 10.0
    assert sub["weekly_pct"] == 35.0
    assert sub["five_hour_reset_at"] == "2026-12-03T01:19:00Z"


@mock.patch.object(agy_cli, "usage_snapshot", return_value=None)
def test_fetch_subscription_omits_quota_when_unavailable(mock_snap):
    """Older CLI / signed-out → quota fields absent, ledger-only card remains."""
    sub = _bound_plugin().fetch_subscription()
    assert sub is not None
    assert sub["billing"] == "flat"
    assert "five_hour_pct" not in sub
    assert "weekly_pct" not in sub
    assert sub["note"]


@mock.patch.object(agy_cli, "usage_snapshot", return_value={
    "source": "agy usage", "five_hour_pct": None, "weekly_pct": None,
})
def test_fetch_subscription_handles_null_quota_values(mock_snap):
    sub = _bound_plugin().fetch_subscription()
    assert sub is not None
    # None percentages carried as None (so UI can differentiate "unknown" from absent)
    assert "five_hour_pct" in sub
    assert sub["five_hour_pct"] is None