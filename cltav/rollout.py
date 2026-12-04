"""Uncertainty- and recovery-aware multimode test sequencing (CL-TAV-UR).

Pure standard library implementation of CR-2026-036:
- Exact Jensen-free step cost under the explicit Repeat-Until-Resolve (A-RUR)
  assumption, using zero-leakage test-level calibration keyed strictly by
  ``(tid, triggered)`` rather than per-fault-ID empirical values.
- Sequential-improvement Rollout policy ``CL-TAV-UR`` over ``CL-TAV-UR-IG``
  satisfying ``J(B-OPTIMAL) <= J(CL-TAV-UR) <= J(CL-TAV-UR-IG)``.
- Ablation and baseline policies: ``B-FIXED-EARLY``, ``B-RANDOM``, ``B-IG``,
  ``B-RIG``, ``CL-TAV-MINIMAX``, ``CL-TAV-UR-IG``, ``CL-TAV-UR``,
  ``CL-TAV-UR-SWITCH``, and ``B-OPTIMAL`` (exact Bellman DP).
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from enum import Enum


class SessionMode(int, Enum):
    IDLE = 0
    INFO_READY = 1
    UPLOAD_ACTIVE = 2
    UNKNOWN = 3


class PolicyKind(str, Enum):
    B_FIXED_EARLY = "B-FIXED-EARLY"
    B_RANDOM = "B-RANDOM"
    B_IG = "B-IG"
    B_RIG = "B-RIG"
    CL_TAV_MINIMAX = "CL-TAV-MINIMAX"
    CL_TAV_UR_IG = "CL-TAV-UR-IG"
    CL_TAV_UR = "CL-TAV-UR"
    CL_TAV_UR_SWITCH = "CL-TAV-UR-SWITCH"
    B_OPTIMAL = "B-OPTIMAL"


@dataclass(frozen=True)
class CalibratedProbe:
    """Zero-leakage test-level probe specification calibrated strictly on Dev data.

    Parameters are keyed strictly by ``(tid, triggered: bool)`` — never by
    private per-fault-ID measurements — so unseen Held-Out faults are evaluated
    without information leakage.
    """

    tid: str
    mode: SessionMode
    detect_mask: int          # bit i == 1 iff hypothesis i fails probe under ideal conditions
    cost_ms: float            # Dev-calibrated nominal execution cost (ms)
    p_inc_pass: float         # Dev-calibrated INCONCLUSIVE rate when triggered=False
    p_inc_fail: float         # Dev-calibrated INCONCLUSIVE rate when triggered=True
    p_err_pass: float         # Dev-calibrated ERROR->UNKNOWN rate when triggered=False
    p_err_fail: float         # Dev-calibrated ERROR->UNKNOWN rate when triggered=True

    def p_inc(self, triggered: bool) -> float:
        return self.p_inc_fail if triggered else self.p_inc_pass

    def p_err(self, triggered: bool) -> float:
        return self.p_err_fail if triggered else self.p_err_pass


@dataclass(frozen=True)
class RolloutCatalog:
    """Immutable multimode planning catalog for CL-TAV-UR and baselines."""

    hypothesis_ids: tuple[str, ...]
    priors: tuple[float, ...]
    probes: tuple[CalibratedProbe, ...]
    switch_cost_ms: tuple[tuple[float, ...], ...]  # 4x4 mode-switch / Prep / Recover matrix (ms)

    def __post_init__(self) -> None:
        n = len(self.hypothesis_ids)
        if n == 0 or len(self.priors) != n:
            raise ValueError("hypothesis_ids and priors must be non-empty and aligned")
        if len(self.switch_cost_ms) != 4 or any(len(row) != 4 for row in self.switch_cost_ms):
            raise ValueError("switch_cost_ms must be a 4x4 matrix")

    @property
    def n_hypotheses(self) -> int:
        return len(self.hypothesis_ids)

    @property
    def full_mask(self) -> int:
        return (1 << self.n_hypotheses) - 1


def iter_hypotheses(h_mask: int) -> tuple[int, ...]:
    out: list[int] = []
    m = h_mask
    while m:
        lsb = m & -m
        out.append(lsb.bit_length() - 1)
        m ^= lsb
    return tuple(out)


def split_mask(h_mask: int, probe: CalibratedProbe) -> tuple[int, int]:
    """Return ``(pass_mask, fail_mask)`` for *probe* on *h_mask*."""
    return h_mask & ~probe.detect_mask, h_mask & probe.detect_mask


def distinguishing_probes(catalog: RolloutCatalog, h_mask: int) -> tuple[CalibratedProbe, ...]:
    """Return probes that strictly split *h_mask* into non-empty pass and fail sets."""
    return tuple(
        p for p in catalog.probes if (h_mask & p.detect_mask) and (h_mask & ~p.detect_mask)
    )


def binary_entropy(p: float) -> float:
    if p <= 1e-12 or p >= 1.0 - 1e-12:
        return 0.0
    return -(p * math.log2(p) + (1.0 - p) * math.log2(1.0 - p))


def branch_probabilities(
    catalog: RolloutCatalog, h_mask: int, probe: CalibratedProbe
) -> tuple[float, float]:
    """Exact conditional resolution probabilities ``(p_pass, p_fail)`` on *h_mask*."""
    hyps = iter_hypotheses(h_mask)
    total = sum(catalog.priors[h] for h in hyps)
    p_fail = sum(catalog.priors[h] for h in hyps if (probe.detect_mask >> h) & 1) / total
    return 1.0 - p_fail, p_fail


def exact_step_cost(
    catalog: RolloutCatalog,
    h_mask: int,
    mode: SessionMode,
    probe: CalibratedProbe,
) -> float:
    """Exact Jensen-free expected resolution cost (ms) under assumption A-RUR.

    For each ``h in H``, letting ``triggered = ((probe.detect_mask >> h) & 1) == 1``:
        ``p_err = probe.p_err(triggered)``
        ``p_inc = (1 - p_err) * probe.p_inc(triggered)``
        ``p_res = max(1e-6, 1 - p_err - p_inc)``
        ``E[cost | h] = r_{mode, k} + (c_t + p_err * r_{UNK, k}) / p_res``
    Averaging over normalized priors ``w(h)`` avoids strict Jensen underestimation.
    """
    hyps = iter_hypotheses(h_mask)
    total = sum(catalog.priors[h] for h in hyps)
    k = int(probe.mode)
    r_lk = catalog.switch_cost_ms[int(mode)][k]
    r_unk_k = catalog.switch_cost_ms[int(SessionMode.UNKNOWN)][k]
    exp_retry = 0.0
    for h in hyps:
        triggered = bool((probe.detect_mask >> h) & 1)
        pe = probe.p_err(triggered)
        pi = (1.0 - pe) * probe.p_inc(triggered)
        p_res = max(1e-6, 1.0 - pe - pi)
        exp_retry += (catalog.priors[h] / total) * (probe.cost_ms + pe * r_unk_k) / p_res
    return r_lk + exp_retry


def _nominal_step_cost(catalog: RolloutCatalog, mode: SessionMode, probe: CalibratedProbe) -> float:
    return catalog.switch_cost_ms[int(mode)][int(probe.mode)] + probe.cost_ms


def select_minimax_probe(
    catalog: RolloutCatalog, h_mask: int, mode: SessionMode
) -> CalibratedProbe:
    """Stage 0 minimax rule: minimize (worst_remaining_count, nominal_cost, tid)."""
    candidates = distinguishing_probes(catalog, h_mask)
    if not candidates:
        raise ValueError("No distinguishing probes available")
    return min(
        candidates,
        key=lambda p: (
            max((h_mask & ~p.detect_mask).bit_count(), (h_mask & p.detect_mask).bit_count()),
            round(_nominal_step_cost(catalog, mode, p), 9),
            p.tid,
        ),
    )


def select_ig_probe(
    catalog: RolloutCatalog, h_mask: int, mode: SessionMode
) -> CalibratedProbe:
    """B-IG (Ruan et al. 2004 Eq. 6-7): unaware of INCONCLUSIVE and Recover risk."""
    candidates = distinguishing_probes(catalog, h_mask)
    if not candidates:
        raise ValueError("No distinguishing probes available")
    best_p = candidates[0]
    best_score = -1.0
    for p in candidates:
        _, p_fail = branch_probabilities(catalog, h_mask, p)
        score = round(binary_entropy(p_fail) / max(1e-9, _nominal_step_cost(catalog, mode, p)), 12)
        if score > best_score or (score == best_score and p.tid < best_p.tid):
            best_score, best_p = score, p
    return best_p


def rollout_value_ig(
    catalog: RolloutCatalog,
    h_mask: int,
    mode: SessionMode,
    memo: dict[tuple[int, int], float],
) -> float:
    if h_mask.bit_count() <= 1:
        return 0.0
    key = (h_mask, int(mode))
    if key in memo:
        return memo[key]
    p = select_ig_probe(catalog, h_mask, mode)
    hp, hf = split_mask(h_mask, p)
    pp, pf = branch_probabilities(catalog, h_mask, p)
    val = (
        _nominal_step_cost(catalog, mode, p)
        + pp * rollout_value_ig(catalog, hp, p.mode, memo)
        + pf * rollout_value_ig(catalog, hf, p.mode, memo)
    )
    memo[key] = val
    return val


def select_rig_probe(
    catalog: RolloutCatalog,
    h_mask: int,
    mode: SessionMode,
    memo: dict[tuple[int, int], float] | None = None,
) -> CalibratedProbe:
    """B-RIG (Ruan et al. 2004 Eq. 24-25): multimode Rollout IG without uncertainty model."""
    cache = {} if memo is None else memo
    candidates = distinguishing_probes(catalog, h_mask)
    if not candidates:
        raise ValueError("No distinguishing probes available")
    base_choice = select_ig_probe(catalog, h_mask, mode)
    best_p: CalibratedProbe | None = None
    best_q = float("inf")
    for p in candidates:
        hp, hf = split_mask(h_mask, p)
        pp, pf = branch_probabilities(catalog, h_mask, p)
        q = round(
            _nominal_step_cost(catalog, mode, p)
            + pp * rollout_value_ig(catalog, hp, p.mode, cache)
            + pf * rollout_value_ig(catalog, hf, p.mode, cache),
            12,
        )
        if best_p is None or q < best_q:
            best_q, best_p = q, p
        elif q == best_q and (p.tid == base_choice.tid or (best_p.tid != base_choice.tid and p.tid < best_p.tid)):
            best_p = p
    assert best_p is not None
    return best_p


def select_ur_ig_probe(
    catalog: RolloutCatalog, h_mask: int, mode: SessionMode
) -> CalibratedProbe:
    """CL-TAV-UR-IG (1-step ablation): IG per exact uncertainty- & recovery-adjusted cost."""
    candidates = distinguishing_probes(catalog, h_mask)
    if not candidates:
        raise ValueError("No distinguishing probes available")
    best_p = candidates[0]
    best_score = -1.0
    for p in candidates:
        _, p_fail = branch_probabilities(catalog, h_mask, p)
        score = round(binary_entropy(p_fail) / max(1e-9, exact_step_cost(catalog, h_mask, mode, p)), 12)
        if score > best_score or (score == best_score and p.tid < best_p.tid):
            best_score, best_p = score, p
    return best_p


def rollout_value_ur(
    catalog: RolloutCatalog,
    h_mask: int,
    mode: SessionMode,
    memo: dict[tuple[int, int], float],
) -> float:
    if h_mask.bit_count() <= 1:
        return 0.0
    key = (h_mask, int(mode))
    if key in memo:
        return memo[key]
    p = select_ur_ig_probe(catalog, h_mask, mode)
    hp, hf = split_mask(h_mask, p)
    pp, pf = branch_probabilities(catalog, h_mask, p)
    val = (
        exact_step_cost(catalog, h_mask, mode, p)
        + pp * rollout_value_ur(catalog, hp, p.mode, memo)
        + pf * rollout_value_ur(catalog, hf, p.mode, memo)
    )
    memo[key] = val
    return val


def select_cltav_ur_probe(
    catalog: RolloutCatalog,
    h_mask: int,
    mode: SessionMode,
    memo: dict[tuple[int, int], float] | None = None,
) -> CalibratedProbe:
    """CL-TAV-UR (proposed): exact uncertainty- & recovery-aware multimode Rollout.

    Tie-breaking follows Tu & Pattipati (2003) Property 3 (preferring the base
    heuristic choice on exact ties, then lexicographic ``tid``) to guarantee
    sequential consistency, finite termination, and strict sequential improvement.
    """
    cache = {} if memo is None else memo
    candidates = distinguishing_probes(catalog, h_mask)
    if not candidates:
        raise ValueError("No distinguishing probes available")
    base_choice = select_ur_ig_probe(catalog, h_mask, mode)
    best_p: CalibratedProbe | None = None
    best_q = float("inf")
    for p in candidates:
        hp, hf = split_mask(h_mask, p)
        pp, pf = branch_probabilities(catalog, h_mask, p)
        q = round(
            exact_step_cost(catalog, h_mask, mode, p)
            + pp * rollout_value_ur(catalog, hp, p.mode, cache)
            + pf * rollout_value_ur(catalog, hf, p.mode, cache),
            12,
        )
        if best_p is None or q < best_q:
            best_q, best_p = q, p
        elif q == best_q and (p.tid == base_choice.tid or (best_p.tid != base_choice.tid and p.tid < best_p.tid)):
            best_p = p
    assert best_p is not None
    return best_p


def solve_exact_bellman_dp(
    catalog: RolloutCatalog,
) -> tuple[dict[tuple[int, int], float], dict[tuple[int, int], CalibratedProbe]]:
    """B-OPTIMAL: single-pass exact Bellman DP over A-RUR set-based policies."""
    full = catalog.full_mask
    reachable: set[int] = set()
    stack = [full]
    while stack:
        hm = stack.pop()
        if hm in reachable:
            continue
        reachable.add(hm)
        if hm.bit_count() <= 1:
            continue
        for p in distinguishing_probes(catalog, hm):
            hp, hf = split_mask(hm, p)
            if hp not in reachable:
                stack.append(hp)
            if hf not in reachable:
                stack.append(hf)

    v_opt: dict[tuple[int, int], float] = {}
    pi_opt: dict[tuple[int, int], CalibratedProbe] = {}
    for hm in sorted(reachable, key=lambda x: x.bit_count()):
        if hm.bit_count() <= 1:
            for m in range(4):
                v_opt[(hm, m)] = 0.0
            continue
        cands = distinguishing_probes(catalog, hm)
        for m in range(4):
            mode = SessionMode(m)
            best_val = float("inf")
            best_p = cands[0]
            for p in cands:
                hp, hf = split_mask(hm, p)
                pp, pf = branch_probabilities(catalog, hm, p)
                q = exact_step_cost(catalog, hm, mode, p) + pp * v_opt[(hp, int(p.mode))] + pf * v_opt[(hf, int(p.mode))]
                if q < best_val or (q == best_val and p.tid < best_p.tid):
                    best_val, best_p = q, p
            v_opt[(hm, m)] = best_val
            pi_opt[(hm, m)] = best_p
    return v_opt, pi_opt


class RolloutPlanner:
    """Stateful online selector supporting all 8 comparison/ablation arms + B-OPTIMAL."""

    def __init__(
        self,
        catalog: RolloutCatalog,
        kind: PolicyKind,
        seed: int = 2026,
        dp_policy: dict[tuple[int, int], CalibratedProbe] | None = None,
    ) -> None:
        self.catalog = catalog
        self.kind = kind
        self._rng = random.Random(seed)
        self._dp_policy = dp_policy
        self._fixed_order = tuple(sorted(catalog.probes, key=lambda p: (int(p.mode), p.cost_ms, p.tid)))
        self._ig_memo: dict[tuple[int, int], float] = {}
        self._ur_memo: dict[tuple[int, int], float] = {}
        self._cache: dict[tuple[int, int], CalibratedProbe] = {}

    @property
    def repeat_on_error(self) -> bool:
        """True under A-RUR; False for CL-TAV-UR-SWITCH (allows switching after ERROR->UNKNOWN)."""
        return self.kind != PolicyKind.CL_TAV_UR_SWITCH

    def select(self, h_mask: int, mode: SessionMode, fixed_cursor: int = 0) -> tuple[CalibratedProbe, int]:
        if self.kind == PolicyKind.B_FIXED_EARLY:
            idx = fixed_cursor
            while idx < len(self._fixed_order):
                cand = self._fixed_order[idx]
                if (h_mask & cand.detect_mask) and (h_mask & ~cand.detect_mask):
                    return cand, idx
                idx += 1
            return distinguishing_probes(self.catalog, h_mask)[0], idx

        if self.kind == PolicyKind.B_RANDOM:
            return self._rng.choice(distinguishing_probes(self.catalog, h_mask)), fixed_cursor

        if self.kind == PolicyKind.B_OPTIMAL:
            if self._dp_policy is None:
                raise ValueError("B-OPTIMAL requires a precomputed dp_policy")
            return self._dp_policy[(h_mask, int(mode))], fixed_cursor

        key = (h_mask, int(mode))
        if key not in self._cache:
            if self.kind == PolicyKind.B_IG:
                self._cache[key] = select_ig_probe(self.catalog, h_mask, mode)
            elif self.kind == PolicyKind.B_RIG:
                self._cache[key] = select_rig_probe(self.catalog, h_mask, mode, self._ig_memo)
            elif self.kind == PolicyKind.CL_TAV_MINIMAX:
                self._cache[key] = select_minimax_probe(self.catalog, h_mask, mode)
            elif self.kind == PolicyKind.CL_TAV_UR_IG:
                self._cache[key] = select_ur_ig_probe(self.catalog, h_mask, mode)
            elif self.kind in (PolicyKind.CL_TAV_UR, PolicyKind.CL_TAV_UR_SWITCH):
                self._cache[key] = select_cltav_ur_probe(self.catalog, h_mask, mode, self._ur_memo)
            else:
                raise ValueError(f"Unsupported policy kind: {self.kind}")
        return self._cache[key], fixed_cursor


def exact_policy_expected_cost(
    catalog: RolloutCatalog,
    kind: PolicyKind,
    dp_policy: dict[tuple[int, int], CalibratedProbe] | None = None,
) -> float:
    """Compute exact analytical expected cost under A-RUR for any deterministic policy."""
    if kind == PolicyKind.B_RANDOM:
        raise ValueError("B-RANDOM is stochastic; use Monte Carlo evaluation")
    planner = RolloutPlanner(catalog, kind, dp_policy=dp_policy)
    total = 0.0
    for h_idx in range(catalog.n_hypotheses):
        hm = catalog.full_mask
        mode = SessionMode.IDLE
        fidx = 0
        c_h = 0.0
        while hm.bit_count() > 1:
            p, fidx = planner.select(hm, mode, fidx)
            triggered = bool((p.detect_mask >> h_idx) & 1)
            pe = p.p_err(triggered)
            pi = (1.0 - pe) * p.p_inc(triggered)
            p_res = max(1e-6, 1.0 - pe - pi)
            c_h += (
                catalog.switch_cost_ms[int(mode)][int(p.mode)]
                + (p.cost_ms + pe * catalog.switch_cost_ms[int(SessionMode.UNKNOWN)][int(p.mode)]) / p_res
            )
            mode = p.mode
            hm = (hm & p.detect_mask) if triggered else (hm & ~p.detect_mask)
            if kind == PolicyKind.B_FIXED_EARLY:
                fidx += 1
        total += catalog.priors[h_idx] * c_h
    return total
