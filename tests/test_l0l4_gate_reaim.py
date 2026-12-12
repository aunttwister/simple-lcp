"""Phase-2 CUR-101: gate re-aim (§26.4) + L0-L4 comparator wiring (flag-gated).

Covers the two changes this branch makes:

1. the §26.4 re-aim contract — a low intent margin vetoes only a MODEL change
   and never cancels a pure provider swap (locked at the comparator level);
2. the ``dynamic_routing.l0l4_arbiter`` flag — OFF keeps the pre-existing
   deterministic provider sort, ON hands ranking to the L0-L4 comparator.

Nothing here touches prod, and no test enables the flag on the deployed line.
"""

from types import SimpleNamespace

from src.api.config import SEED_CONFIG
from src.api.l0l4 import decide
from src.api.router import CapabilityRouter


def _cfg(l0l4_arbiter: bool) -> SimpleNamespace:
    return SimpleNamespace(
        dynamic_routing={"l0l4_arbiter": l0l4_arbiter},
        get_pricing=lambda p, m: {"cache_miss": 0.5, "output": 1.0},
    )


def test_l0l4_arbiter_defaults_off_in_seed_config():
    # Prod seeds a fresh DB from SEED_CONFIG — the flag must be OFF there.
    assert SEED_CONFIG["dynamic_routing"].get("l0l4_arbiter") is False


def test_build_chain_flag_off_keeps_legacy_sort():
    router = CapabilityRouter(enabled=False)
    chain = [
        {"provider": "escal", "model": "m1", "role": "escalation"},
        {"provider": "work", "model": "m1", "role": "workhorse"},
        {"provider": "other", "model": "m2"},
    ]
    out = router._build_chain_for_model(chain, "m1", None, "p", _cfg(False))
    # Legacy sort ignores the declared role; the static order stands.
    assert [s["provider"] for s in out] == ["escal", "work", "other"]


def test_build_chain_flag_on_ranks_via_l0l4():
    router = CapabilityRouter(enabled=False)
    chain = [
        {"provider": "escal", "model": "m1", "role": "escalation"},
        {"provider": "work", "model": "m1", "role": "workhorse"},
        {"provider": "other", "model": "m2"},
    ]
    out = router._build_chain_for_model(chain, "m1", None, "p", _cfg(True))
    # L3 role_rank prefers a workhorse over an escalation within the model.
    assert [s["provider"] for s in out] == ["work", "escal", "other"]


def test_reaim_gate_vetoes_model_change_not_provider_swap():
    """§26.4: below the gate the MODEL is pinned to the head, but the L3
    provider ranking still runs, so a cheaper provider swap survives."""
    head = {"provider": "deepseek", "model": "head-model"}
    pool = [
        {"provider": "deepseek", "model": "head-model", "quality": 0.8,
         "health": "healthy", "balance_headroom": 1, "cost_factor": 2.0,
         "chain_index": 0},
        {"provider": "opencode", "model": "head-model", "quality": 0.8,
         "health": "healthy", "balance_headroom": 1, "cost_factor": 1.0,
         "chain_index": 1},
        {"provider": "deepseek", "model": "rival-model", "quality": 0.95,
         "health": "healthy", "balance_headroom": 1, "cost_factor": 3.0,
         "chain_index": 2},
    ]
    winner, l4 = decide(pool, head, sem=[["a", 0.60], ["b", 0.50]], gate=0.20)
    assert l4["layer"] == "L2"
    assert winner["model"] == "head-model"    # model change vetoed
    assert winner["provider"] == "opencode"   # provider swap survives (cheaper)
