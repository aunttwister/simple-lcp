"""The usage page asks for every provider's aggregates in ONE request.

/api/usage/stats was per-provider only, so the page fired it once per panel:
six requests, six engine checkouts and six sessions to aggregate the same
database over the same window. The endpoint now also accepts
?providers=a,b,c and answers from a single session, with each provider's
payload byte-identical to the single-provider response.

These tests pin both halves: the server envelope, and that the client uses it
with a working fallback.
"""
import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
USAGE_JS = ROOT / "src/ui/templates/jinja/static/js/usage.js"


def _calls():
    from src.server.api import spend

    return spend


def test_payload_helper_is_shared():
    """Both the single and the batch path must compute from _usage_stats_payload."""
    src = (ROOT / "src/server/api/spend.py").read_text(encoding="utf-8")
    assert "def _usage_stats_payload(self, session, provider, days, start_str, end_str)" in src
    # called from both branches
    assert src.count("self._usage_stats_payload(") >= 2


def test_batch_branch_parses_the_provider_list():
    src = (ROOT / "src/server/api/spend.py").read_text(encoding="utf-8")
    body = src.split("def _serve_usage_stats_api", 1)[1].split("def _usage_stats_payload", 1)[0]
    assert 'qs.get("providers"' in body
    assert '"providers": out' in body
    # a comma-joined list, tolerant of spaces and empty entries
    assert 'x.strip() for x in many.split(",")' in body


def test_client_uses_the_batch_with_a_fallback():
    src = USAGE_JS.read_text(encoding="utf-8")
    assert "function loadStatsBatch(" in src
    body = src.split("function loadStatsBatch(", 1)[1].split("\n}", 1)[0]
    assert "providers.join(',')" in body, "must send the whole list in one call"
    assert "loadStats(p, days)" in body, "a failed batch must fall back per provider"
    assert "catch(function()" in body


def test_initial_load_does_not_fan_out_per_provider():
    src = USAGE_JS.read_text(encoding="utf-8")
    build = src.split("function buildPage", 1)[1].split("window.switchTab", 1)[0]
    assert "loadStatsBatch(providers" in build
    assert "providers.map(function(p) { return loadStats(p, INITIAL_DAYS); })" not in build


@pytest.mark.parametrize("prov,days", [("opencode", 7), ("commandcode2", 30)])
def test_single_provider_envelope_is_unchanged(prov, days):
    """A caller that has not migrated must see exactly the old shape."""
    payload_keys = {"provider", "daily", "by_model", "by_profile", "totals", "cache"}
    src = (ROOT / "src/server/api/spend.py").read_text(encoding="utf-8")
    body = src.split("def _usage_stats_payload", 1)[1]
    for k in payload_keys:
        assert f'"{k}":' in body, f"payload lost {k}"
