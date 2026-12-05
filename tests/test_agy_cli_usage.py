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


# ── parser: the REAL 1.5.24 payload shape (fixture captured live) ──────────

_LIVE = __import__("json").loads(
    (__import__("pathlib").Path(__file__).parent
     / "fixtures" / "agy_usage_live.json").read_text()
)


def test_parse_real_payload_extracts_gemini_5h_and_weekly():
    """The real shape nests buckets under command.data.groups[].buckets[]."""
    import json as _json
    parsed = agy_cli._parse_usage_text(_json.dumps(_LIVE))
    assert parsed is not None
    assert parsed["group"] == "Gemini Models"
    # Derive expectations from the fixture itself (quota values drift with use),
    # so this pins the PARSE, not a moment in time.
    buckets = {b["window"]: b for b in _LIVE["command"]["data"]["groups"][0]["buckets"]}
    exp_weekly = round((1 - buckets["weekly"]["remaining_fraction"]) * 100, 1)
    exp_5h = round((1 - buckets["5h"]["remaining_fraction"]) * 100, 1)
    assert parsed["weekly_pct"] == exp_weekly
    assert parsed["five_hour_pct"] == exp_5h
    assert parsed["weekly_reset_at"] == buckets["weekly"]["reset_time"]
    assert parsed["five_hour_reset_at"] == buckets["5h"]["reset_time"]
    assert parsed["source"] == "agy usage"
    # sanity: the capture really was a partially-used Gemini quota
    assert 0 < parsed["weekly_pct"] < 100


def test_parse_real_payload_ignores_third_party_group_for_primary_pcts():
    """Claude/GPT buckets are 100% remaining; the Gemini group is what we show."""
    import json as _json
    parsed = agy_cli._parse_usage_text(_json.dumps(_LIVE))
    names = [g["name"] for g in parsed["groups"]]
    assert "Gemini Models" in names
    assert "Claude and GPT models" in names
    # the primary percentages are the Gemini group's, not the 100% pools
    assert parsed["weekly_pct"] != 0.0


def test_parse_1970_reset_is_none():
    """A 100%-remaining bucket reports 1970 epoch; that must not reach the card."""
    payload = {"status": "SUCCESS", "command": {"data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"window": "weekly", "remaining_fraction": 1.0,
             "reset_time": "1970-01-01T00:00:00Z"},
        ]},
    ]}}}
    import json as _json
    parsed = agy_cli._parse_usage_text(_json.dumps(payload))
    assert parsed["weekly_pct"] == 0.0
    assert parsed["weekly_reset_at"] is None


def test_parse_groups_list_is_not_mistaken_for_buckets():
    """Regression: a naive walker returned the group dicts instead of buckets."""
    groups = agy_cli._extract_groups(_LIVE)
    assert len(groups) == 2
    assert all("buckets" in g and g["buckets"] for g in groups)
    assert groups[0]["buckets"][0].get("window") in {"weekly", "5h"}


def test_parse_failed_status_returns_none():
    import json as _json
    assert agy_cli._parse_usage_text(_json.dumps({"status": "ERROR"})) is None


def test_parse_non_json_returns_none():
    assert agy_cli._parse_usage_text("not json at all") is None
    assert agy_cli._parse_usage_text("") is None


def test_parse_no_groups_returns_none():
    import json as _json
    assert agy_cli._parse_usage_text(_json.dumps({"status": "SUCCESS"})) is None


def test_bucket_used_pct_helper_clamps():
    assert agy_cli._bucket_used_pct({"remainingFraction": 0.7}) == 30.0
    assert agy_cli._bucket_used_pct({"remaining_fraction": 0.05}) == 95.0
    assert agy_cli._bucket_used_pct({"remainingFraction": 1.3}) == 0.0
    assert agy_cli._bucket_used_pct({"remainingFraction": "n/a"}) is None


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
    payload = {"status": "SUCCESS", "command": {"data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"window": "5h", "remaining_fraction": 0.8,
             "reset_time": "2026-12-05T01:00:00Z"}]}]}}}
    mock_run.return_value = mock.Mock(
        returncode=0, stdout=__import__("json").dumps(payload), stderr="")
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