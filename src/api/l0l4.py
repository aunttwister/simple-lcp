"""The L0–L4 deterministic comparator for model choice — CUR-101 phase 1, SHADOW.

Layer order (simplify-lcp §9), documented, fixed, no ties past L3:

    L0  HARD FILTER    eligibility (breaker availability, block rules, context
                       gate). In shadow mode the CALLER materializes it: the
                       comparator only sees candidates that already passed.
    L1  EXPLICIT RULES prefer / block — first match wins. The caller folds a
                       prefer into ``preferred_provider``; the comparator
                       ranks a prefer-matched provider ahead within L3.
    L2  INTENT GATE    ``margin < gate`` vetoes a MODEL change — never a
                       provider swap (§26.4). Below the gate the winner's
                       MODEL is the static chain head's; the provider serving
                       that model is still chosen by L3.
    L3  RANK           the total order in :func:`l3_sort_key`:
                           (role_rank, -declared_quality, -balance_headroom,
                            cost_bias * cost_factor, chain_index)
                       ``role_rank`` folds the prefer match, the declared pool
                       role and the breaker health rank into one rank. The
                       chain index — the candidate's position in the STATIC
                       chain, frozen before any filtering — is the FINAL
                       tiebreak, so the order within a model's candidate set
                       is total: no ties, no RNG, no dict/set iteration order.
                       Across models, the model choice layer
                       (:func:`choose_model`) decides: best declared quality,
                       lexicographically smaller logical name on ties.
    L4  RECORD         :func:`decide` emits {layer, rule_id, intent, margin,
                       scores, balances, from, to, reason} — the one
                       replayable row (:func:`replay_l4`).

NO probability margin in the ranking path: the intent margin exists only in
the L2 gate, after ranking. Provider ranking stays deterministic off
role / health / balance / cost / chain order.

SHADOW: this module is a pure function of its arguments. Nothing here reads
the config, the DB, the clock, the environment or a RNG, and nothing in the
live routing path calls it yet — ``router.py``'s gate logic is untouched in
phase 1. The tests replay it over rows recorded in the request ledger
(``tests/fixtures/l0l4_ledger_snapshot.json``) and over generated pools;
wiring it into ``CapabilityRouter`` / re-aiming the gate onto
``_choose_target_model`` is phase 2.
"""

from __future__ import annotations

from typing import Any, Optional

# Declared pool roles: a candidate may carry a ``role`` tag. The L3 role rank
# prefers a workhorse, then an escalation, then a free-local; untagged
# candidates rank with escalation.
ROLE_RANK: dict[str, int] = {"workhorse": 0, "escalation": 1, "free-local": 2}
ROLE_RANK_UNTAGGED = 1

# Breaker health ranks (L0 survives into L3 as an intra-model rank): lower is
# healthier. An unknown state ranks as healthy — the caller had the chance to
# filter at L0; the comparator never guesses worse than healthy.
HEALTH_RANK: dict[str, int] = {"healthy": 0, "degraded": 1, "dead": 2}
HEALTH_RANK_UNKNOWN = 0

# Balance headroom (§9 L3): 1 funded/unknown, 0 drained. Coarse by design —
# M5 (CUR-102) replaces it with the real remaining balance once a source
# exists; invariant 5 pins the coarse term as additive.
BALANCE_FUNDED = 1
BALANCE_DRAINED = 0

DEFAULT_COST_BIAS = 0.15

# The L2 gate's rule id in the L4 record.
GATE_RULE_ID = "intent_margin_gate"
PREFER_RULE_ID = "prefer"

# Candidate keys, in the order the L3 key consumes them.
CANDIDATE_KEYS = ("provider", "model", "quality", "health", "balance_headroom",
                  "cost_factor", "chain_index")


def _validate_candidate(cand: Any) -> dict:
    """Structural check — a typo'd candidate must fail loudly, not route oddly."""
    if not isinstance(cand, dict):
        raise TypeError(f"candidate must be a dict, got {type(cand).__name__}")
    for key in ("provider", "model", "chain_index"):
        if key not in cand:
            raise KeyError(f"candidate missing {key!r}: {cand!r}")
    return cand


def _health_rank(cand: dict) -> int:
    health = cand.get("health", "healthy")
    return HEALTH_RANK.get(health, HEALTH_RANK_UNKNOWN)


def _role_rank(cand: dict) -> int:
    return ROLE_RANK.get(cand.get("role"), ROLE_RANK_UNTAGGED)


def _quality(cand: dict) -> float:
    return float(cand.get("quality") or 0.0)


def _balance_headroom(cand: dict) -> int:
    return BALANCE_DRAINED if int(cand.get("balance_headroom", BALANCE_FUNDED)) == 0 \
        else BALANCE_FUNDED


def l3_sort_key(cand: dict, preferred_provider: Optional[str] = None,
                cost_bias: float = DEFAULT_COST_BIAS) -> tuple:
    """The §9 L3 total order over the candidates serving ONE logical model.

        (role_rank, -declared_quality, -balance_headroom,
         cost_bias * cost_factor, chain_index)

    ``role_rank`` = (prefer-match, declared role, breaker health). The cost
    term is ``cost_bias * cost_factor`` ascending — a positive bias prefers
    the cheaper candidate, and with bias 0 the cost term vanishes entirely
    (the pre-cost ranking). ``chain_index`` — the position in the STATIC
    chain, frozen before any filtering — is the FINAL tiebreak: within a
    model's candidate set the order is total, so no dict/set iteration order
    and no randomness can ever decide a winner.

    The intent margin appears NOWHERE in this key — the L2 gate consumes it
    after ranking, never inside it.
    """
    _validate_candidate(cand)
    prefer = 0 if (preferred_provider and cand["provider"] == preferred_provider) else 1
    return (
        (prefer, _role_rank(cand), _health_rank(cand)),
        -_quality(cand),
        -_balance_headroom(cand),
        float(cost_bias) * float(cand.get("cost_factor") or 0.0),
        int(cand["chain_index"]),
        str(cand["model"]),   # cross-model stability only; never decides within a model
    )


def rank_candidates(candidates: list, preferred_provider: Optional[str] = None,
                    cost_bias: float = DEFAULT_COST_BIAS) -> list:
    """Sort *candidates* by the L3 total order (stable, no hidden state)."""
    return sorted(
        candidates,
        key=lambda c: l3_sort_key(c, preferred_provider, cost_bias),
    )


def choose_model(candidates: list) -> Optional[str]:
    """The model-choice layer: best declared quality, lexicographic tiebreak.

    Deterministic by construction — the tiebreak is the logical model NAME,
    never a set's iteration order (invariant 4).
    """
    best: Optional[tuple] = None
    for cand in candidates:
        key = (-_quality(cand), str(cand["model"]))
        if best is None or key < best:
            best = key
            chosen = cand["model"]
    return None if best is None else chosen


def _best_serving(candidates: list, model: str,
                  preferred_provider: Optional[str],
                  cost_bias: float) -> Optional[dict]:
    serving = [c for c in candidates if str(c["model"]) == str(model)]
    if not serving:
        return None
    return rank_candidates(serving, preferred_provider, cost_bias)[0]


def gate_fires(margin: Optional[float], gate: float) -> bool:
    """The L2 predicate: a margin below the gate vetoes a model change."""
    return bool(margin is not None and gate and float(margin) < float(gate))


def decide(candidates: list, static_head: dict,
           sem: Optional[list] = None, margin: Optional[float] = None,
           gate: float = 0.0, preferred_provider: Optional[str] = None,
           cost_bias: float = DEFAULT_COST_BIAS) -> tuple:
    """Run L1→L2→L3 over the pool and return ``(winner, l4_record)``.

    ``candidates``  — the pool AFTER the L0 hard filter (the caller owns L0).
    ``static_head`` — the FIRST step of the static chain, untouched by any
                      filtering; the L2 veto pins the model to it and the L4
                      record's ``from`` is it.
    ``sem``         — the classifier's [(task, score), ...] pairs; intent and
                      margin derive from them (margin = top1 − top2). A
                      explicit ``margin`` overrides the derived one.
    ``gate``        — the profile's intent margin gate (0 disables L2).

    Returns ``(None, None)`` for an empty pool. NEVER raises on empty
    head-model matches: if the veto pins the head model but no candidate
    serves it, the L3 winner stands (documented fallback).
    """
    pool = [_validate_candidate(c) for c in (candidates or [])]
    if not pool:
        return None, None

    intent: Optional[str] = None
    if sem:
        ranked = sorted(sem, key=lambda pair: (-float(pair[1]), str(pair[0])))
        intent = str(ranked[0][0])
        if margin is None and len(ranked) > 1:
            margin = float(ranked[0][1]) - float(ranked[1][1])

    best_model = choose_model(pool)
    winner = _best_serving(pool, best_model, preferred_provider, cost_bias)
    layer, rule_id = "L3", ""

    if preferred_provider:
        layer, rule_id = "L1", PREFER_RULE_ID

    head_model = static_head.get("model") if isinstance(static_head, dict) else None
    if gate_fires(margin, gate):
        # L2 — the margin is too thin to trust the classifier. When the ranked
        # model is NOT the head's, veto the MODEL change and pin the head's
        # model; the PROVIDER still comes from L3 (§26.4: the gate never
        # blocks a provider swap). The layer is L2 whenever the gate fires —
        # even when nothing needed vetoing — so a same-model provider swap is
        # recorded under intent_margin_gate, exactly as the ledger shows.
        layer, rule_id = "L2", GATE_RULE_ID
        if best_model != head_model:
            pinned = _best_serving(pool, head_model, preferred_provider, cost_bias)
            if pinned is not None:
                winner = pinned

    scores: dict[str, float] = {}
    balances: dict[str, int] = {}
    for cand in pool:
        scores[str(cand["model"])] = _quality(cand)
        balances[str(cand["provider"])] = _balance_headroom(cand)

    l4 = {
        "layer": layer,
        "rule_id": rule_id,
        "intent": intent,
        "margin": margin,
        "scores": dict(sorted(scores.items())),
        "balances": dict(sorted(balances.items())),
        "from": {"provider": static_head["provider"], "model": static_head["model"]},
        "to": {"provider": winner["provider"], "model": winner["model"]},
        "reason": _reason(layer, winner, margin, gate),
    }
    return dict(winner), l4


def _reason(layer: str, winner: dict, margin: Optional[float], gate: float) -> str:
    why = {
        "L1": "prefer-ranked provider won the L3 order",
        "L2": f"margin {margin} below gate {gate}: head model pinned, L3 chose the provider",
        "L3": "best model by declared quality; L3 order chose the provider",
    }[layer]
    return (f"{why} (quality={_quality(winner)}, "
            f"role={winner.get('role', 'untagged')}, "
            f"health={winner.get('health', 'healthy')}, "
            f"balance_headroom={_balance_headroom(winner)}, "
            f"chain_index={int(winner['chain_index'])})")


def replay_l4(l4: dict, candidates: list, cost_bias: float = DEFAULT_COST_BIAS) -> dict:
    """Re-derive the winner from a recorded L4 row + the same pool.

    The MODEL comes from the row alone: on an L2 row the veto pinned the
    head's model (``from``), otherwise the argmax of ``scores`` with the
    lexicographic tiebreak. The PROVIDER comes from re-running the L3 order
    over the candidates serving that model. Invariant 2 in the test suite
    pins ``replay_l4(l4, pool)["to"] == l4["to"]``.
    """
    pool = [_validate_candidate(c) for c in (candidates or [])]
    if l4["layer"] == "L2":
        model = l4["from"]["model"]
    else:
        model = None
        best = None
        for name, q in l4["scores"].items():
            key = (-float(q), str(name))
            if best is None or key < best:
                best, model = key, name
    winner = _best_serving(pool, model, None, cost_bias)
    if winner is None:
        return None
    return dict(winner)
