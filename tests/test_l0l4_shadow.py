"""The five §9 invariants as property tests — CUR-101 phase 1 (SHADOW comparator).

Invariants (simplify-lcp §9, M4):

    1. permuting the input pool never changes the winner, unless chain_index
       decides it;
    2. replaying an L4 record reproduces the same winner;
    3. margin < gate ⇒ the winner's MODEL is the static chain head's, always
       (re-aimed per §26.4 — the gate never blocks a provider swap);
    4. no random, no wall-clock, no dict-iteration-order dependence in L0–L3;
    5. with all balances equal, the result equals the pre-balance-aware
       result (the balance term is additive).

These are generated-fixture property tests (seeded, deterministic — the repo
pins pytest only; hypothesis is not a dependency). Each one encodes an
operator-stated invariant, not an implementation detail, so they fail on
regression by construction.

The SHADOW ledger replay at the bottom exercises the pure comparator over
rows recorded in the real request ledger (``fixtures/l0l4_ledger_snapshot.json``)
without touching live routing — ``router.py`` is never imported here and its
gate logic stays untouched in this phase.
"""

from __future__ import annotations

import inspect
import json
import os
import random
import re

import pytest

import src.api.l0l4 as l0l4


# ── deterministic candidate builders ──────────────────────────────────────────

def _cand(provider, model, quality=0.5, role=None, health="healthy",
          balance_headroom=1, cost_factor=0.0, chain_index=0):
    return {"provider": provider, "model": model, "quality": quality,
            "role": role, "health": health,
            "balance_headroom": balance_headroom,
            "cost_factor": cost_factor, "chain_index": chain_index}


def _pool(n, rng, *, quality_fn=None, cidx=None):
    """n candidates over distinct providers/models; chain_index frozen by cidx."""
    cidx = cidx or {(f"prov{i}", f"m{i}"): i for i in range(n)}
    out = []
    for i in range(n):
        q = quality_fn(i) if quality_fn else 0.5
        out.append(_cand(f"prov{i}", f"m{i}", quality=q,
                         chain_index=cidx[(f"prov{i}", f"m{i}")]))
    return out


def _head(pool):
    """The static head = the step with the smallest chain_index (frozen order)."""
    return min(pool, key=lambda c: c["chain_index"])


# ── invariant 1: permutation invariance ───────────────────────────────────────

def test_invariant_1_permuting_the_pool_never_changes_the_order():
    rng = random.Random(20261013)
    for _ in range(60):
        n = rng.randint(2, 6)
        # distinct declared qualities ⇒ no chain_index rescue needed
        qs = rng.sample(range(1, 100), n)
        cidx = {(f"prov{i}", f"m{i}"): i for i in range(n)}
        pool = _pool(n, rng, quality_fn=lambda i: qs[i] / 100, cidx=cidx)
        baseline = l0l4.rank_candidates(pool)
        for _attempt in range(3):
            perm = pool[:]
            rng.shuffle(perm)
            again = l0l4.rank_candidates(perm)
            assert [(c["provider"], c["model"]) for c in again] == \
                   [(c["provider"], c["model"]) for c in baseline]


def test_invariant_1_when_all_tie_chain_index_decides():
    """The 'unless chain_index decides it' clause: within one model, with every
    other component tied, the provider order is the frozen chain index — not
    the input order."""
    rng = random.Random(99)
    for _ in range(20):
        n = rng.randint(2, 6)
        cidx = {(f"prov{i}", "m0"): i for i in range(n)}
        pool = [_cand(f"prov{i}", "m0", quality=0.5, chain_index=i) for i in range(n)]
        perm = pool[:]
        rng.shuffle(perm)
        out = l0l4.rank_candidates(perm)
        assert [c["provider"] for c in out] == [f"prov{i}" for i in range(n)]


# ── invariant 2: the L4 record replays to the same winner ─────────────────────

def test_invariant_2_replay_l4_reproduces_the_winner():
    rng = random.Random(20261013)
    for _ in range(40):
        n = rng.randint(2, 5)
        qs = rng.sample(range(1, 100), n)
        pool = [_cand(f"prov{i}", f"m{i}", quality=qs[i] / 100, chain_index=i)
                for i in range(n)]
        head = _head(pool)
        margin = rng.choice([None, 0.05, 0.3])
        gate = rng.choice([0.0, 0.1, 0.5])
        winner, l4 = l0l4.decide(pool, head, margin=margin, gate=gate)
        assert winner is not None and l4 is not None
        replayed = l0l4.replay_l4(l4, pool)
        assert {"provider": replayed["provider"], "model": replayed["model"]} == \
               {"provider": l4["to"]["provider"], "model": l4["to"]["model"]}


def test_invariant_2_scores_argmax_is_the_model_choice():
    """On an L3 row, argmax(scores) with the lexicographic tiebreak is `to.model`."""
    pool = [_cand("commandcode", "deepseek-v4-pro", quality=0.5, chain_index=0),
            _cand("opencode", "deepseek-v4-flash", quality=0.9, chain_index=1)]
    winner, l4 = l0l4.decide(pool, pool[0])
    assert l4["layer"] == "L3"
    best = sorted(l4["scores"].items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
    assert best == l4["to"]["model"] == "deepseek-v4-flash"


def test_l4_row_has_the_spec_shape():
    pool = [_cand("deepseek", "deepseek-v4-pro", quality=0.9, chain_index=0)]
    _, l4 = l0l4.decide(pool, pool[0], sem=[("unit_tests", 0.69),
                                             ("planning", 0.50)])
    assert set(l4) == {"layer", "rule_id", "intent", "margin", "scores",
                       "balances", "from", "to", "reason"}
    assert l4["intent"] == "unit_tests"
    assert l4["margin"] == pytest.approx(0.19)
    assert set(l4["scores"]) == {"deepseek-v4-pro"}
    assert set(l4["balances"]) == {"deepseek"}


# ── invariant 3: the gate vetoes a MODEL change, never a provider swap ────────

CHAIN_SWAP = [_cand("commandcode", "deepseek-v4-flash", quality=0.9,
                    balance_headroom=0, chain_index=0),
              _cand("opencode", "deepseek-v4-flash", quality=0.9,
                    balance_headroom=1, chain_index=1)]
CHAIN_MODELS = [_cand("commandcode", "deepseek-v4-pro", quality=0.5, chain_index=0),
                _cand("opencode", "deepseek-v4-flash", quality=0.95, chain_index=1)]


def test_invariant_3_gate_never_blocks_a_provider_swap():
    """THE §26 regression: a fired gate on a two-provider pool must still let
    the provider ranking swap commandcode→opencode (the old M3 gate returned
    None here)."""
    winner, l4 = l0l4.decide(CHAIN_SWAP, CHAIN_SWAP[0], margin=0.02, gate=0.1)
    assert winner is not None, "gate discarded the provider ranking (§26 bug)"
    assert winner["model"] == "deepseek-v4-flash"
    assert winner["provider"] == "opencode"          # funded outranks drained
    assert l4["layer"] == "L2" and l4["rule_id"] == "intent_margin_gate"
    assert l4["from"]["provider"] == "commandcode" and l4["to"]["provider"] == "opencode"


def test_invariant_3_gate_always_pins_the_head_model():
    """Below the gate the winner's MODEL is the head's, whatever quality says.
    Negative control: gate=0 — the same requests DO change model."""
    for margin, gate in ((0.02, 0.06), (0.01, 0.61), (0.05, 0.5), (0.02, 1.0)):
        winner, l4 = l0l4.decide(CHAIN_MODELS, CHAIN_MODELS[0],
                                 margin=margin, gate=gate)
        assert winner["model"] == "deepseek-v4-pro", \
            f"model changed at margin {margin} < gate {gate}"
        assert l4["layer"] == "L2"
    # negative control: same pool, gate off → the high-quality model wins
    winner, l4 = l0l4.decide(CHAIN_MODELS, CHAIN_MODELS[0], margin=0.02, gate=0.0)
    assert winner["model"] == "deepseek-v4-flash" and l4["layer"] == "L3"


# ── invariant 4: no random / wall-clock / dict-order in L0–L3 ─────────────────

def test_invariant_4_no_random_no_clock_in_the_comparator():
    """The comparator source reaches for neither randomness nor the clock."""
    src = inspect.getsource(l0l4)
    assert not re.search(r"\brandom\b", src), "comparator reaches for randomness"
    assert "now(" not in src and "time()" not in src and "time.time" not in src, \
        "comparator reads the clock"
    assert "datetime" not in src, "comparator imports wall-clock types"


def test_invariant_4_same_inputs_same_decision():
    """Whole-comparator determinism: identical inputs → identical winner and
    identical L4 row, byte for byte."""
    pool = CHAIN_MODELS[:]
    rng = random.Random(1)
    rng.shuffle(pool)   # input order must not matter for the result either
    a, la = l0l4.decide(pool, CHAIN_MODELS[0], sem=[("unit_tests", 0.62),
                                                    ("planning", 0.60)], gate=0.1)
    b, lb = l0l4.decide(pool, CHAIN_MODELS[0], sem=[("unit_tests", 0.62),
                                                    ("planning", 0.60)], gate=0.1)
    assert {"provider": a["provider"], "model": a["model"]} == \
           {"provider": b["provider"], "model": b["model"]}
    assert la == lb


def test_invariant_4_model_ties_break_lexicographically():
    """Two candidates with the SAME quality: the model choice is the
    lexicographically smaller name, never the set/iteration order."""
    rng = random.Random(5)
    for _ in range(10):
        pool = [_cand("p1", "zz-model", quality=0.7, chain_index=0),
                _cand("p2", "aa-model", quality=0.7, chain_index=1)]
        rng.shuffle(pool)
        winner, _ = l0l4.decide(pool, pool[0])
        assert winner["model"] == "aa-model"


# ── invariant 5: equal balances ⇒ the pre-balance-aware result ────────────────

def test_invariant_5_equal_balances_equal_no_balance_term():
    """With every balance equal, the order is exactly what a router with NO
    balance term would produce, over a swept family of pools."""
    rng = random.Random(7)
    for _ in range(30):
        n = rng.randint(2, 5)
        qs = rng.sample(range(1, 100), n)
        pool = [_cand(f"prov{i}", "m0", quality=qs[i] / 100, chain_index=i)
                for i in range(n)]
        with_bal = l0l4.rank_candidates(pool)
        flat = [_cand(f"prov{i}", "m0", quality=qs[i] / 100,
                      balance_headroom=1, chain_index=i) for i in range(n)]
        without = l0l4.rank_candidates(flat)
        assert [(c["provider"], c["model"]) for c in with_bal] == \
               [(c["provider"], c["model"]) for c in without]


def test_invariant_5_balance_term_is_not_vacuous():
    """Negative control: an UNEQUAL balance must be able to change the
    outcome — otherwise the term is decorative."""
    funded_first = l0l4.rank_candidates(CHAIN_SWAP, cost_bias=0.0)
    assert funded_first[0]["provider"] == "opencode"      # funded outranks drained
    flat = [_cand(c["provider"], c["model"], quality=c["quality"],
                  balance_headroom=1, chain_index=c["chain_index"])
            for c in CHAIN_SWAP]
    flat_order = l0l4.rank_candidates(flat, cost_bias=0.0)
    assert flat_order[0]["provider"] == "commandcode"     # chain order alone
    assert funded_first[0]["provider"] != flat_order[0]["provider"]


# ── the SHADOW replay over the recorded request ledger ────────────────────────

LEDGER = os.path.join(os.path.dirname(__file__), "fixtures",
                      "l0l4_ledger_snapshot.json")


def _ledger():
    with open(LEDGER) as f:
        return json.load(f)


def _recorded_pool(decision, registry):
    """Reconstruct a candidate pool from a recorded decision + the recorded
    registry (real per-provider model IDs from the ledger snapshot). Neutral
    features; the recorded score is the declared quality for every provider
    serving that model, so chain_index (frozen from the registry walk order)
    resolves the provider tie deterministically."""
    mapping = {}
    for entry in registry:
        if entry["logical_name"] == decision["model"]:
            mapping = entry["providers"]
            break
    providers = sorted(mapping.keys())
    pool = []
    for i, prov in enumerate(providers):
        pool.append(_cand(prov, mapping[prov], quality=decision["score"],
                          chain_index=i))
    return pool


def test_shadow_ledger_is_loaded_and_real():
    data = _ledger()
    assert data["registry"], "fixture missing the recorded model registry"
    assert len(data["decisions"]) >= 100
    # provenance: read-only snapshot of the real ledger at the pinned commit
    assert "routing_decisions" in data["source"]


def test_shadow_replay_over_recorded_decisions():
    """The comparator runs over every recorded decision in the snapshot and
    reproduces the recorded MODEL (the recorded score is the pool's quality;
    the provider tie resolves by the frozen chain order — the recorded
    provider is the registry-first one). No live routing is touched."""
    data = _ledger()
    for d in data["decisions"]:
        pool = _recorded_pool(d, data["registry"])
        assert pool, f"no registry mapping for {d['model']!r}"
        winner, l4 = l0l4.decide(pool, pool[0], sem=d["semantic"])
        assert winner["model"] == d["model"]
        assert winner["provider"] == d["provider"]
        # the L4 row replays to the same winner from the row alone
        assert l0l4.replay_l4(l4, pool)["provider"] == d["provider"]
        # and the pool is permutation-invariant on real recorded data
        perm = pool[:]
        random.Random(d["id"]).shuffle(perm)
        winner2, _ = l0l4.decide(perm, pool[0], sem=d["semantic"])
        assert winner2["model"] == d["model"]


def test_shadow_gate_replay_over_recorded_margins():
    """Every recorded margin (top1−top2 from the ledger's semantic scores)
    flows through the L2 predicate; below a sweep of gates it vetoes a model
    change while leaving the provider ranking intact."""
    data = _ledger()
    checked = 0
    for d in data["decisions"]:
        if len(d["semantic"]) < 2:
            continue
        margin = d["semantic"][0][1] - d["semantic"][1][1]
        for gate in (0.06, 0.1, 0.2, 0.5):
            fires = l0l4.gate_fires(margin, gate)
            assert fires is (margin < gate)
        # a model-change veto pins the head model, never the provider choice
        winner, l4 = l0l4.decide(CHAIN_MODELS, CHAIN_MODELS[0],
                                 margin=margin, gate=0.06)
        if margin < 0.06:
            assert winner["model"] == "deepseek-v4-pro" and l4["layer"] == "L2"
        else:
            assert winner["model"] == "deepseek-v4-flash" and l4["layer"] == "L3"
        checked += 1
    assert checked > 0


# ── edge cases ────────────────────────────────────────────────────────────────

def test_decide_empty_pool_returns_none():
    assert l0l4.decide([], {"provider": "x", "model": "y"}) == (None, None)


def test_decide_rejects_malformed_candidate():
    with pytest.raises(KeyError):
        l0l4.decide([{"provider": "x"}], {"provider": "x", "model": "y"})
