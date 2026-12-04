"""Exp-R7: Component separation, pooled-ratio ablation, and planner scalability audit.

Pure standard-library script that SHA-256 verifies the frozen ``dev_calibration.json``
and ``track2_heldout_results.json`` ledgers without modifying any existing artifact,
then runs paired virtual evaluations isolating:
  1. Nominal cost (``B-RIG``)
  2. Single-trial recovery penalty only (``ABL-REC-ONLY-IG`` / ``ABL-REC-ONLY``: ``c_t + e*r_u``, ``s=1``)
  3. Ambiguity/retry pricing only (``ABL-AMB-ONLY-IG`` / ``ABL-AMB-ONLY``: ``c_t / s``, ``r_u=0``)
  4. Pooled-denominator approximation (``ABL-POOLED-IG`` / ``ABL-POOLED``: ``E[c + e*r_u] / E[s]``)
  5. Full branch-conditioned resolved cost (``CL-TAV-UR-IG`` / ``CL-TAV-UR``)

Evaluates both:
  - ``pooled_track2``: exact 1,920-episode Track-2 paired suite (16 held-out faults x 3 profiles x 40 reps)
  - ``jitter_u_matched``: 640-episode ``P_HELD_JITTER`` suite under U=18 ms matched Dev calibration
and logs planner memoization footprint (``|M|``) and CPU time per episode.

Writes SHA-256--sealed output to ``artifacts/evidence/cltav_stage3/ress_component_ablation.json``.
"""

from __future__ import annotations

import hashlib
import json
import math
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from a615a_sim.arinc615a.catalog import (  # noqa: E402
    HELD_OUT_FAULT_IDS,
    IMPAIRMENT_PROFILES,
    PROBE_DEFINITIONS,
    ImpairmentProfile,
    ProbeDefinition,
)
from a615a_sim.arinc615a.oracle import IndependentOracle  # noqa: E402
from a615a_sim.arinc615a.proxy import ImpairmentChannel  # noqa: E402
from a615a_sim.arinc615a.target import Arinc615aTargetCore  # noqa: E402
from cltav.rollout import (  # noqa: E402
    CalibratedProbe,
    RolloutCatalog,
    SessionMode,
    binary_entropy,
    branch_probabilities,
    distinguishing_probes,
    exact_step_cost,
    iter_hypotheses,
    split_mask,
)
from run_cltav_experiments import (  # noqa: E402
    _virtual_execute_probe,
    _write_json_with_hash,
)
from run_cltav_ress_extensions import (  # noqa: E402
    calibrate_dev_for_condition_with_meta,
    summarize_costs,
    verify_and_load_calibration,
    verify_and_load_json,
)

PROBE_BY_TID: dict[str, ProbeDefinition] = {p.tid: p for p in PROBE_DEFINITIONS}
EPISODE_STEP_CAP: int = 180
StepCostFn = Callable[[RolloutCatalog, int, SessionMode, CalibratedProbe], float]


def step_cost_nominal(
    catalog: RolloutCatalog, h_mask: int, mode: SessionMode, probe: CalibratedProbe
) -> float:
    return catalog.switch_cost_ms[int(mode)][int(probe.mode)] + probe.cost_ms


def step_cost_rec_only(
    catalog: RolloutCatalog, h_mask: int, mode: SessionMode, probe: CalibratedProbe
) -> float:
    """Single-trial expected recovery penalty without 1/s ambiguity/retry inflation."""
    hyps = iter_hypotheses(h_mask)
    total = sum(catalog.priors[h] for h in hyps)
    k = int(probe.mode)
    r_lk = catalog.switch_cost_ms[int(mode)][k]
    r_unk_k = catalog.switch_cost_ms[int(SessionMode.UNKNOWN)][k]
    exp_step = 0.0
    for h in hyps:
        triggered = bool((probe.detect_mask >> h) & 1)
        pe = probe.p_err(triggered)
        exp_step += (catalog.priors[h] / total) * (probe.cost_ms + pe * r_unk_k)
    return r_lk + exp_step


def step_cost_amb_only(
    catalog: RolloutCatalog, h_mask: int, mode: SessionMode, probe: CalibratedProbe
) -> float:
    """Ambiguity/retry inflation 1/s without recovery penalty r_{u,k}."""
    hyps = iter_hypotheses(h_mask)
    total = sum(catalog.priors[h] for h in hyps)
    k = int(probe.mode)
    r_lk = catalog.switch_cost_ms[int(mode)][k]
    exp_retry = 0.0
    for h in hyps:
        triggered = bool((probe.detect_mask >> h) & 1)
        pe = probe.p_err(triggered)
        pi = (1.0 - pe) * probe.p_inc(triggered)
        p_res = max(1e-6, 1.0 - pe - pi)
        exp_retry += (catalog.priors[h] / total) * (probe.cost_ms / p_res)
    return r_lk + exp_retry


def step_cost_pooled_ratio(
    catalog: RolloutCatalog, h_mask: int, mode: SessionMode, probe: CalibratedProbe
) -> float:
    """Pooled-denominator approximation E[c + e*r_u] / E[s] (subject to pooled-ratio bias)."""
    hyps = iter_hypotheses(h_mask)
    total = sum(catalog.priors[h] for h in hyps)
    k = int(probe.mode)
    r_lk = catalog.switch_cost_ms[int(mode)][k]
    r_unk_k = catalog.switch_cost_ms[int(SessionMode.UNKNOWN)][k]
    exp_num = 0.0
    exp_s = 0.0
    for h in hyps:
        w = catalog.priors[h] / total
        triggered = bool((probe.detect_mask >> h) & 1)
        pe = probe.p_err(triggered)
        pi = (1.0 - pe) * probe.p_inc(triggered)
        s = max(1e-6, 1.0 - pe - pi)
        exp_num += w * (probe.cost_ms + pe * r_unk_k)
        exp_s += w * s
    return r_lk + exp_num / max(1e-6, exp_s)


class GenericCostPlanner:
    """Memoized greedy IG or 1-step rollout planner parameterized by a step-cost function."""

    def __init__(self, catalog: RolloutCatalog, cost_fn: StepCostFn, use_rollout: bool) -> None:
        self.catalog = catalog
        self.cost_fn = cost_fn
        self.use_rollout = use_rollout
        self.value_memo: dict[tuple[int, int], float] = {}
        self.base_memo: dict[tuple[int, int], CalibratedProbe] = {}
        self.select_memo: dict[tuple[int, int], CalibratedProbe] = {}
        self.decision_calls: int = 0

    def _base_action(self, h_mask: int, mode: SessionMode) -> CalibratedProbe:
        key = (h_mask, int(mode))
        cached = self.base_memo.get(key)
        if cached is not None:
            return cached
        candidates = distinguishing_probes(self.catalog, h_mask)
        best_p = candidates[0]
        best_score = -1.0
        for p in candidates:
            _, p_fail = branch_probabilities(self.catalog, h_mask, p)
            c = self.cost_fn(self.catalog, h_mask, mode, p)
            score = round(binary_entropy(p_fail) / max(1e-9, c), 12)
            if score > best_score or (score == best_score and p.tid < best_p.tid):
                best_score, best_p = score, p
        self.base_memo[key] = best_p
        return best_p

    def _base_value(self, h_mask: int, mode: SessionMode) -> float:
        if h_mask.bit_count() <= 1:
            return 0.0
        key = (h_mask, int(mode))
        cached = self.value_memo.get(key)
        if cached is not None:
            return cached
        p = self._base_action(h_mask, mode)
        hp, hf = split_mask(h_mask, p)
        pp, pf = branch_probabilities(self.catalog, h_mask, p)
        val = (
            self.cost_fn(self.catalog, h_mask, mode, p)
            + pp * self._base_value(hp, p.mode)
            + pf * self._base_value(hf, p.mode)
        )
        self.value_memo[key] = val
        return val

    def select(self, h_mask: int, mode: SessionMode) -> CalibratedProbe:
        self.decision_calls += 1
        key = (h_mask, int(mode))
        cached = self.select_memo.get(key)
        if cached is not None:
            return cached
        if not self.use_rollout:
            p = self._base_action(h_mask, mode)
            self.select_memo[key] = p
            return p
        candidates = distinguishing_probes(self.catalog, h_mask)
        base_choice = self._base_action(h_mask, mode)
        best_p: CalibratedProbe | None = None
        best_q = float("inf")
        for p in candidates:
            hp, hf = split_mask(h_mask, p)
            pp, pf = branch_probabilities(self.catalog, h_mask, p)
            q = round(
                self.cost_fn(self.catalog, h_mask, mode, p)
                + pp * self._base_value(hp, p.mode)
                + pf * self._base_value(hf, p.mode),
                12,
            )
            if best_p is None or q < best_q:
                best_q, best_p = q, p
            elif q == best_q and (
                p.tid == base_choice.tid or (best_p.tid != base_choice.tid and p.tid < best_p.tid)
            ):
                best_p = p
        assert best_p is not None
        self.select_memo[key] = best_p
        return best_p


def run_ablation_suite(
    catalog: RolloutCatalog,
    profiles: tuple[str, ...],
    episodes_per_fault: int = 40,
    seed_offsets: dict[str, int] | None = None,
) -> dict[str, Any]:
    variants: tuple[tuple[str, StepCostFn, bool], ...] = (
        ("B-RIG", step_cost_nominal, True),
        ("ABL-REC-ONLY-IG", step_cost_rec_only, False),
        ("ABL-REC-ONLY", step_cost_rec_only, True),
        ("ABL-AMB-ONLY-IG", step_cost_amb_only, False),
        ("ABL-AMB-ONLY", step_cost_amb_only, True),
        ("ABL-POOLED-IG", step_cost_pooled_ratio, False),
        ("ABL-POOLED", step_cost_pooled_ratio, True),
        ("CL-TAV-UR-IG", exact_step_cost, False),
        ("CL-TAV-UR", exact_step_cost, True),
    )

    results: dict[str, Any] = {}
    for name, cost_fn, use_rollout in variants:
        planner = GenericCostPlanner(catalog, cost_fn, use_rollout=use_rollout)
        costs: list[float] = []
        steps_l: list[int] = []
        inc_l: list[int] = []
        err_l: list[int] = []
        rec_l: list[int] = []
        by_fault: dict[str, list[float]] = {fid: [] for fid in HELD_OUT_FAULT_IDS}
        per_profile_means: dict[str, float] = {}
        retained = 0
        isolated = 0
        unresolved_cap = 0
        planner_cpu_s = 0.0

        for p_idx, pid in enumerate(profiles):
            prof: ImpairmentProfile = IMPAIRMENT_PROFILES[pid]
            base_seed = (seed_offsets[pid] if seed_offsets else 20000 + p_idx * 5000)
            p_costs: list[float] = []
            for f_idx, fid in enumerate(HELD_OUT_FAULT_IDS):
                for ep in range(episodes_per_fault):
                    s = base_seed + f_idx * 1009 + ep * 17
                    core = Arinc615aTargetCore(fid, seed=s)
                    chan = ImpairmentChannel(prof, seed=s + 33331)
                    hm = catalog.full_mask
                    mode = SessionMode.IDLE
                    active_probe: CalibratedProbe | None = None
                    ep_ms = 0.0
                    steps = 0
                    inc_c = 0
                    err_c = 0
                    rec_c = 0

                    while hm.bit_count() > 1 and steps < EPISODE_STEP_CAP:
                        if active_probe is None:
                            if not distinguishing_probes(catalog, hm):
                                break
                            t0 = time.perf_counter()
                            active_probe = planner.select(hm, mode)
                            planner_cpu_s += time.perf_counter() - t0
                        pdef = PROBE_BY_TID[active_probe.tid]
                        verdict, mode, step_ms, did_rec = _virtual_execute_probe(
                            core, chan, mode, pdef, prof.declared_u_ms
                        )
                        ep_ms += step_ms
                        steps += 1
                        if did_rec:
                            rec_c += 1
                        if verdict == "PASS":
                            hm &= ~active_probe.detect_mask
                            active_probe = None
                        elif verdict == "FAIL":
                            hm &= active_probe.detect_mask
                            active_probe = None
                        elif verdict == "INCONCLUSIVE":
                            inc_c += 1
                        else:
                            err_c += 1

                    final_cands = tuple(
                        catalog.hypothesis_ids[i]
                        for i in range(catalog.n_hypotheses)
                        if (hm >> i) & 1
                    )
                    ov = IndependentOracle.evaluate_episode(fid, final_cands, ep_ms)
                    costs.append(ep_ms)
                    p_costs.append(ep_ms)
                    by_fault[fid].append(ep_ms)
                    steps_l.append(steps)
                    inc_l.append(inc_c)
                    err_l.append(err_c)
                    rec_l.append(rec_c)
                    if ov.true_fault_retained:
                        retained += 1
                    if ov.exact_isolated:
                        isolated += 1
                    if len(final_cands) > 1:
                        unresolved_cap += 1
            per_profile_means[pid] = round(statistics.mean(p_costs), 2)

        summary = summarize_costs(
            costs,
            steps_l,
            inc_l,
            err_l,
            rec_l,
            retained,
            isolated,
            unresolved_cap=unresolved_cap,
            by_fault=by_fault,
            seed=901,
        )
        summary["per_profile_mean_ms"] = per_profile_means
        summary["memo_value_states"] = len(planner.value_memo)
        summary["memo_select_states"] = len(planner.select_memo)
        summary["decision_calls"] = planner.decision_calls
        summary["planner_cpu_total_ms"] = round(planner_cpu_s * 1000.0, 2)
        summary["planner_cpu_per_episode_ms"] = round((planner_cpu_s * 1000.0) / len(costs), 4)
        results[name] = summary

    # Add relative gains vs B-RIG
    rig_mean = results["B-RIG"]["mean_ms"]
    ur_mean = results["CL-TAV-UR"]["mean_ms"]
    for name, s in results.items():
        s["gain_vs_brig_pct"] = round(100.0 * (rig_mean - s["mean_ms"]) / rig_mean, 2)
        s["delta_vs_ur_ms"] = round(s["mean_ms"] - ur_mean, 2)

    return results


def main() -> None:
    evidence_dir = ROOT / "artifacts/evidence/cltav_stage3"
    dev_path = evidence_dir / "dev_calibration.json"
    t2_path = evidence_dir / "track2_heldout_results.json"
    base_catalog, _, dev_sha = verify_and_load_calibration(dev_path)
    t2_data, t2_sha = verify_and_load_json(t2_path)

    # 1. Exact Track-2 paired pooled ablation (1,920 episodes, pooled Dev calibration)
    pooled_results = run_ablation_suite(
        base_catalog,
        profiles=("P_HELD_JITTER", "P_HELD_BURST", "P_HELD_HEAVY"),
        episodes_per_fault=40,
    )

    # Exact cross-check against frozen Track-2 pooled means
    for arm in ("B-RIG", "CL-TAV-UR-IG", "CL-TAV-UR"):
        frozen_m = float(t2_data["pooled_held_out"]["summary"][arm]["mean_ms"])
        repro_m = float(pooled_results[arm]["mean_ms"])
        assert abs(frozen_m - repro_m) <= 0.01, f"Track-2 mismatch for {arm}: {frozen_m} vs {repro_m}"

    # 2. Margin-matched U=18 ms Dev calibration on P_HELD_JITTER (640 episodes)
    matched_catalog, matched_meta = calibrate_dev_for_condition_with_meta(
        base_catalog, declared_u_ms=18.0, disrupt_scale=1.0, trials_per_pair=40, seed=101
    )
    jitter_matched_results = run_ablation_suite(
        matched_catalog,
        profiles=("P_HELD_JITTER",),
        episodes_per_fault=40,
        seed_offsets={"P_HELD_JITTER": 20000},
    )

    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "experiment": "Exp-R7_component_and_pooled_ratio_ablation",
        "source_ledgers": {
            "dev_calibration_sha256_body": dev_sha,
            "track2_heldout_sha256_body": t2_sha,
        },
        "pooled_track2_1920": pooled_results,
        "jitter_u18_matched_640": jitter_matched_results,
        "jitter_u18_calibration_meta": matched_meta,
    }

    out_path = evidence_dir / "ress_component_ablation.json"
    _write_json_with_hash(out_path, payload)
    print(f"Wrote {out_path.relative_to(ROOT)}")
    print("\n=== Pooled Track-2 (1,920 episodes, pooled Dev calibration) ===")
    for k, v in pooled_results.items():
        print(
            f"  {k:16s}: mean={v['mean_ms']:7.2f} ms  cvar95={v['cvar95_ms']:7.2f}  "
            f"gain={v['gain_vs_brig_pct']:6.2f}%  lost={v['misdiagnosis_count']:2d}  "
            f"|M|={v['memo_value_states']:3d}  cpu={v['planner_cpu_per_episode_ms']:.4f} ms/ep"
        )
    print("\n=== P_HELD_JITTER (640 episodes, U=18 ms matched Dev calibration) ===")
    for k, v in jitter_matched_results.items():
        print(
            f"  {k:16s}: mean={v['mean_ms']:7.2f} ms  cvar95={v['cvar95_ms']:7.2f}  "
            f"gain={v['gain_vs_brig_pct']:6.2f}%  lost={v['misdiagnosis_count']:2d}  "
            f"|M|={v['memo_value_states']:3d}  cpu={v['planner_cpu_per_episode_ms']:.4f} ms/ep"
        )


if __name__ == "__main__":
    main()
