"""RESS reliability-engineering evaluation extensions (CR-2026-037, rev 3).

Pure standard library script reusing ``cltav`` and ``a615a_sim.arinc615a``.
Loads and SHA-256-verifies the four frozen CR-2026-036 artifacts without modifying
any of them, executes the comprehensive RESS evaluation & audit suite:
  - Calibration, probe-cost range, empty-bucket fallback, 0.995-cap & hub-additivity audit
  - Track 1 full-denominator, INCONCLUSIVE step-share & paired cluster-CI audit
  - Dev U-stratification ambiguity audit
  - Exp-R1: Tail-risk quantiles, per-fault cluster means, online-stop vs correct-singleton
            accounting, trajectory-equivalence & post-error hub-margin audit, and 8-subset DP gap
  - Exp-R2: U-conditioned Dev-calibrated frontier across kappa_U in [0.5, 3.5]
  - Exp-R3: Full 25-hypothesis unmasked heterogeneous/misspecified priors + 17-hypothesis reference
  - Exp-R4: +/-30% calibration noise, cooldown scaling, disruption-rate sweep & 3-factor attribution
  - Exp-R5: Initial-state / mid-session divergence with post-error mode-transition matrix & paired CIs
  - Exp-R6: High-power randomized-block 3-process UDP loopback benchmark (16 Held-Out faults x 5 reps)

Writes all results with a top-level ``sha256_body`` digest to
``artifacts/evidence/cltav_stage3/ress_extension_results.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import statistics
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from a615a_sim.arinc615a.catalog import (  # noqa: E402
    ALL_HYPOTHESES,
    DEV_FAULT_IDS,
    FAULT_CATALOG,
    HELD_OUT_FAULT_IDS,
    IMPAIRMENT_PROFILES,
    PROBE_DEFINITIONS,
    ImpairmentProfile,
    ProbeDefinition,
)
from a615a_sim.arinc615a.oracle import IndependentOracle  # noqa: E402
from a615a_sim.arinc615a.proxy import ImpairmentChannel  # noqa: E402
from a615a_sim.arinc615a.target import (  # noqa: E402
    OP_FIND_REQ,
    OP_FIND_RSP,
    OP_TFTP_ERROR,
    OP_TFTP_RRQ,
    Arinc615aTargetCore,
    TargetReply,
    compute_ideal_detect_masks,
)
from cltav.adapter import classify_rtt_verdict  # noqa: E402
from cltav.rollout import (  # noqa: E402
    CalibratedProbe,
    PolicyKind,
    RolloutCatalog,
    RolloutPlanner,
    SessionMode,
    branch_probabilities,
    distinguishing_probes,
    exact_policy_expected_cost,
    exact_step_cost,
    rollout_value_ur,
    select_cltav_ur_probe,
    select_ig_probe,
    select_rig_probe,
    solve_exact_bellman_dp,
    split_mask,
)
from run_cltav_experiments import (  # noqa: E402
    RECOVER_COOLDOWN_MS,
    _bootstrap_ci95,
    _holm_bonferroni,
    _percentile,
    _vargha_delaney_a12,
    _virtual_exchange,
    _wilcoxon_signed_rank_p,
    _write_json_with_hash,
    run_track1_episode_real_udp,
)

PROBE_BY_TID: dict[str, ProbeDefinition] = {p.tid: p for p in PROBE_DEFINITIONS}
FAULT_FAMILY_BY_ID: dict[str, str] = {f.fid: f.family for f in FAULT_CATALOG}
DETECT_MASKS: dict[str, int] = compute_ideal_detect_masks()
EPISODE_STEP_CAP: int = 180

MODE_SHORT_NAME: dict[SessionMode, str] = {
    SessionMode.IDLE: "IDLE",
    SessionMode.INFO_READY: "INFO",
    SessionMode.UPLOAD_ACTIVE: "UPL",
    SessionMode.UNKNOWN: "UNK",
}

# 10x relative prevalence span across the 5 protocol fault families (parametric sensitivity weights)
SKEWED_FAMILY_WEIGHTS: dict[str, float] = {
    "NORMAL": 10.0,
    "F1_FIND": 1.0,
    "F2_INFO": 2.0,
    "F3_UPL_INIT": 4.0,
    "F4_TFTP": 7.0,
    "F5_STATUS_ABORT": 10.0,
}
# Alias preserved for unit-test backward compatibility
ZIPF_FAMILY_WEIGHTS = SKEWED_FAMILY_WEIGHTS

_SESSION_DISRUPTING_FAULTS = frozenset(
    {"H08", "H09", "H12", "H13", "H14", "H18", "H19", "H22", "H23", "H24"}
)


# ---------- Hash Verification & Statistical Primitives ----------

def verify_and_load_json(path: Path) -> tuple[dict[str, Any], str]:
    """Load any SHA-256-sealed Stage 3 JSON artifact and verify ``sha256_body``."""
    raw_obj = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw_obj, dict) or "sha256_body" not in raw_obj:
        raise ValueError(f"Artifact missing sha256_body: {path}")
    declared_hash = str(raw_obj["sha256_body"])
    body = {k: v for k, v in raw_obj.items() if k != "sha256_body"}
    actual_hash = hashlib.sha256(
        json.dumps(body, indent=2, sort_keys=True).encode("utf-8")
    ).hexdigest()
    if actual_hash != declared_hash:
        raise ValueError(
            f"{path.name} sha256_body mismatch: expected {declared_hash}, got {actual_hash}"
        )
    return body, declared_hash


def verify_and_load_calibration(
    calibration_path: Path,
) -> tuple[RolloutCatalog, dict[str, Any], str]:
    """Load frozen Dev calibration JSON, strictly verify ``sha256_body`` and Held-Out exclusion."""
    body, declared_hash = verify_and_load_json(calibration_path)

    cal_faults = set(body.get("calibration_faults", []))
    held_out = set(HELD_OUT_FAULT_IDS)
    if not cal_faults.isdisjoint(held_out):
        raise ValueError(f"Held-Out leakage detected in calibration_faults: {cal_faults & held_out}")
    expected_cal = {"H00_NORMAL"} | set(DEV_FAULT_IDS)
    if cal_faults != expected_cal:
        raise ValueError(f"Unexpected calibration_faults: {sorted(cal_faults)}")

    probes: list[CalibratedProbe] = []
    for row in body["probes"]:
        tid = str(row["tid"])
        probes.append(
            CalibratedProbe(
                tid=tid,
                mode=SessionMode[str(row["mode"])],
                detect_mask=DETECT_MASKS[tid],
                cost_ms=float(row["cost_ms"]),
                p_inc_pass=float(row["p_inc_pass"]),
                p_inc_fail=float(row["p_inc_fail"]),
                p_err_pass=float(row["p_err_pass"]),
                p_err_fail=float(row["p_err_fail"]),
            )
        )
    switch_mat = tuple(tuple(float(x) for x in r) for r in body["switch_cost_ms"])
    uniform_priors = tuple(1.0 / len(ALL_HYPOTHESES) for _ in ALL_HYPOTHESES)
    catalog = RolloutCatalog(ALL_HYPOTHESES, uniform_priors, tuple(probes), switch_mat)
    return catalog, body, declared_hash


def exact_two_sided_sign_test_p(wins: int, losses: int) -> float:
    """Exact two-sided binomial sign-test p-value (excluding exact ties)."""
    n = wins + losses
    if n <= 0:
        return 1.0
    k = min(wins, losses)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return round(min(1.0, 2.0 * tail), 6)


def empirical_quantile(values: list[float], q: float) -> float:
    """Linearly interpolated empirical quantile for ``q in [0, 1]``."""
    if not values:
        return 0.0
    return _percentile(sorted(values), q)


def empirical_cvar(values: list[float], alpha: float = 0.95) -> float:
    """Empirical upper-tail Conditional Value-at-Risk (mean of worst ``ceil((1-alpha)*N)`` samples)."""
    if not values:
        return 0.0
    if not (0.0 < alpha < 1.0):
        raise ValueError("alpha must lie strictly in (0, 1)")
    s = sorted(values)
    k = max(1, int(math.ceil(round((1.0 - alpha) * len(s), 9))))
    return statistics.mean(s[-k:])


def fault_cluster_bootstrap_ci95(
    by_fault: dict[str, list[float]],
    n_boot: int = 1000,
    seed: int = 777,
) -> tuple[float, float]:
    """Cluster bootstrap 95% CI resampling whole fault clusters with replacement."""
    fids = sorted(by_fault.keys())
    if not fids:
        return 0.0, 0.0
    fault_means = [statistics.mean(by_fault[f]) for f in fids]
    m = len(fault_means)
    rng = random.Random(seed)
    boot_means: list[float] = []
    for _ in range(n_boot):
        s = sum(fault_means[rng.randrange(m)] for _ in range(m)) / m
        boot_means.append(s)
    boot_means.sort()
    return round(_percentile(boot_means, 0.025), 2), round(_percentile(boot_means, 0.975), 2)


def paired_fault_diff_bootstrap_ci95(
    other_by_fault: dict[str, list[float]],
    ur_by_fault: dict[str, list[float]],
    n_boot: int = 1000,
    seed: int = 888,
) -> tuple[float, float]:
    """Cluster bootstrap 95% CI on paired fault-mean savings (other - reference, in ms)."""
    fids = sorted(set(other_by_fault.keys()) & set(ur_by_fault.keys()))
    if not fids:
        return 0.0, 0.0
    diffs = [statistics.mean(other_by_fault[f]) - statistics.mean(ur_by_fault[f]) for f in fids]
    m = len(diffs)
    rng = random.Random(seed)
    boot: list[float] = []
    for _ in range(n_boot):
        boot.append(sum(diffs[rng.randrange(m)] for _ in range(m)) / m)
    boot.sort()
    return round(_percentile(boot, 0.025), 2), round(_percentile(boot, 0.975), 2)


def summarize_costs(
    costs: list[float],
    steps_l: list[int],
    inc_l: list[int],
    err_l: list[int],
    rec_l: list[int],
    retained: int,
    isolated: int,
    unresolved_cap: int = 0,
    online_singleton_stop: int | None = None,
    by_fault: dict[str, list[float]] | None = None,
    seed: int = 777,
) -> dict[str, Any]:
    """Compute full-denominator cost, tail-risk, stop/isolation, and cluster-CI summary."""
    sc = sorted(costs)
    n = len(costs)
    ci_lo, ci_hi = _bootstrap_ci95(costs, n_boot=500, seed=seed)
    tot_steps = sum(steps_l)
    tot_inc = sum(inc_l)
    out: dict[str, Any] = {
        "n_episodes": n,
        "mean_ms": round(statistics.mean(costs), 2),
        "median_ms": round(statistics.median(costs), 2),
        "iqr_ms": round(_percentile(sc, 0.75) - _percentile(sc, 0.25), 2),
        "p95_ms": round(_percentile(sc, 0.95), 2),
        "p99_ms": round(_percentile(sc, 0.99), 2),
        "cvar95_ms": round(empirical_cvar(sc, 0.95), 2),
        "max_ms": round(sc[-1], 2) if sc else 0.0,
        "ci95_ms": [ci_lo, ci_hi],
        "mean_steps": round(statistics.mean(steps_l), 2),
        "mean_inc": round(statistics.mean(inc_l), 2),
        "inc_step_pct": round(100.0 * tot_inc / max(1, tot_steps), 2),
        "mean_err": round(statistics.mean(err_l), 2),
        "mean_recovers": round(statistics.mean(rec_l), 2),
        "retained_count": retained,
        "retention_rate": round(retained / n, 6),
        "isolated_count": isolated,
        "isolation_rate": round(isolated / n, 6),
        "unresolved_cap_count": unresolved_cap,
        "unresolved_cap_rate": round(unresolved_cap / n, 6),
        "misdiagnosis_count": n - retained,
        "misdiagnosis_rate": round((n - retained) / n, 6),
    }
    if online_singleton_stop is not None:
        out["online_singleton_stop_count"] = online_singleton_stop
        out["online_singleton_stop_rate"] = round(online_singleton_stop / n, 6)
    if by_fault:
        clo, chi = fault_cluster_bootstrap_ci95(by_fault, n_boot=1000, seed=seed)
        out["fault_cluster_ci95_ms"] = [clo, chi]
    return out


# ---------- Priors, Perturbation & Margin-Matched Dev Recalibration ----------

def build_skewed_family_priors(
    hypothesis_ids: tuple[str, ...] = ALL_HYPOTHESES,
    active_ids: set[str] | None = None,
) -> tuple[float, ...]:
    """Build normalized skewed fault-family priors (10x span across F1..F5).

    When ``active_ids`` is ``None`` (default), priors span all 25 catalog hypotheses
    without masking development faults. If ``active_ids`` is provided, hypotheses outside
    ``active_ids`` receive ``1e-12`` before normalization (support-aligned upper bound).
    """
    raw = [
        SKEWED_FAMILY_WEIGHTS[FAULT_FAMILY_BY_ID[h]]
        if (active_ids is None or h in active_ids)
        else 1e-12
        for h in hypothesis_ids
    ]
    total = sum(raw)
    return tuple(w / total for w in raw)


# Backward-compatible alias
build_zipf_priors = build_skewed_family_priors


def build_high_normal_priors(
    hypothesis_ids: tuple[str, ...] = ALL_HYPOTHESES,
    normal_prob: float = 0.60,
    active_ids: set[str] | None = None,
) -> tuple[float, ...]:
    """Build normalized priors with ``p(H00_NORMAL) = normal_prob`` and uniform fault split."""
    if not (0.0 < normal_prob < 1.0):
        raise ValueError("normal_prob must lie in (0, 1)")
    active_faults = [
        h for h in hypothesis_ids
        if h != "H00_NORMAL" and (active_ids is None or h in active_ids)
    ]
    fault_p = (1.0 - normal_prob) / len(active_faults)
    raw = [
        normal_prob
        if h == "H00_NORMAL"
        else (fault_p if (active_ids is None or h in active_ids) else 1e-12)
        for h in hypothesis_ids
    ]
    total = sum(raw)
    return tuple(w / total for w in raw)


def build_hub_additive_catalog(base_catalog: RolloutCatalog) -> RolloutCatalog:
    """Construct exact hub-reset additive counterpart ``r_{u,k} := r_{u,IDLE} + r_{IDLE,k}``."""
    rows = [list(r) for r in base_catalog.switch_cost_ms]
    unk = int(SessionMode.UNKNOWN)
    idle = int(SessionMode.IDLE)
    r_unk_idle = rows[unk][idle]
    for k in (int(SessionMode.IDLE), int(SessionMode.INFO_READY), int(SessionMode.UPLOAD_ACTIVE)):
        rows[unk][k] = round(r_unk_idle + rows[idle][k], 6)
    return RolloutCatalog(
        base_catalog.hypothesis_ids,
        base_catalog.priors,
        base_catalog.probes,
        tuple(tuple(r) for r in rows),
    )


def perturb_catalog(
    base_catalog: RolloutCatalog,
    noise_fraction: float,
    seed: int,
) -> RolloutCatalog:
    """Inject +/-``noise_fraction`` uniform relative noise into planner calibration only."""
    rng = random.Random(seed)
    perturbed: list[CalibratedProbe] = []
    for p in base_catalog.probes:
        lo, hi = 1.0 - noise_fraction, 1.0 + noise_fraction
        perturbed.append(
            CalibratedProbe(
                tid=p.tid,
                mode=p.mode,
                detect_mask=p.detect_mask,
                cost_ms=max(1.0, round(p.cost_ms * rng.uniform(lo, hi), 3)),
                p_inc_pass=min(0.95, max(0.0, round(p.p_inc_pass * rng.uniform(lo, hi), 4))),
                p_inc_fail=min(0.95, max(0.0, round(p.p_inc_fail * rng.uniform(lo, hi), 4))),
                p_err_pass=min(0.80, max(0.0, round(p.p_err_pass * rng.uniform(lo, hi), 4))),
                p_err_fail=min(0.80, max(0.0, round(p.p_err_fail * rng.uniform(lo, hi), 4))),
            )
        )
    return RolloutCatalog(
        base_catalog.hypothesis_ids,
        base_catalog.priors,
        tuple(perturbed),
        base_catalog.switch_cost_ms,
    )


def scale_recovery_catalog(
    base_catalog: RolloutCatalog,
    kappa_rec: float,
) -> RolloutCatalog:
    """Adjust planner's UNKNOWN->mode switch row by physical cooldown delta."""
    delta_ms = (kappa_rec - 1.0) * RECOVER_COOLDOWN_MS
    rows = [list(r) for r in base_catalog.switch_cost_ms]
    unk = int(SessionMode.UNKNOWN)
    for j in range(3):
        rows[unk][j] = max(10.0, round(rows[unk][j] + delta_ms, 3))
    return RolloutCatalog(
        base_catalog.hypothesis_ids,
        base_catalog.priors,
        base_catalog.probes,
        tuple(tuple(r) for r in rows),
    )


# ---------- Parameterized Virtual Protocol Execution ----------

def _handle_request_scaled_disruption(
    core: Arinc615aTargetCore,
    opcode: int,
    req: dict[str, Any],
    disrupt_scale: float = 1.0,
) -> TargetReply:
    """Execute ``Arinc615aTargetCore.handle_request`` with scalable session-abort rate."""
    if abs(disrupt_scale - 1.0) <= 1e-12:
        return core.handle_request(opcode, req, stochastic=True)

    seq = req.get("seq", 0)
    op = str(req.get("op", ""))
    if opcode == 9 or op in {"ABORT_RESET", "RESET_IDLE"}:
        core.state = "IDLE"
        proc_ms = 12.0 if op == "ABORT_RESET" else 8.0
        return TargetReply(10, {"seq": seq, "state": "IDLE", "ok": True}, proc_ms)
    if op == "FIND_PING":
        return TargetReply(OP_FIND_RSP, {"seq": seq, "state": core.state, "protocol_ok": True}, 6.0)
    if op == "PREP_INFO":
        core.state = "INFO_READY"
        return TargetReply(OP_FIND_RSP, {"seq": seq, "state": "INFO_READY", "protocol_ok": True}, 18.0)
    if op == "PREP_UPLOAD":
        core.state = "UPLOAD_ACTIVE"
        return TargetReply(OP_FIND_RSP, {"seq": seq, "state": "UPLOAD_ACTIVE", "protocol_ok": True}, 28.0)

    pdef = next((p for p in PROBE_DEFINITIONS if p.operation == op), None)
    if pdef is None:
        return TargetReply(OP_TFTP_ERROR, {"seq": seq, "reason": f"unknown:{op}", "session_disrupted": False}, 5.0)

    violated, extra_delay_ms, reason = core._triggers_fault(op)
    proc_ms = pdef.nominal_proc_ms + extra_delay_ms

    base_prob = 0.0
    if pdef.style == "COMPOSITE_TIGHT":
        if pdef.mode == 2:
            base_prob = 0.30 if (violated and core.fault_id in _SESSION_DISRUPTING_FAULTS) else (
                0.22 if violated else 0.10
            )
        elif pdef.mode == 1:
            base_prob = 0.18 if violated else 0.06
        else:
            base_prob = 0.08 if violated else 0.02
    elif pdef.mode == 2 and violated and core.fault_id in {"H23", "H24"}:
        base_prob = 0.04

    disrupt_prob = min(0.95, max(0.0, base_prob * disrupt_scale))
    if disrupt_prob > 0.0 and core._rng.random() < disrupt_prob:
        core.state = "UNKNOWN"
        return TargetReply(
            OP_TFTP_ERROR,
            {
                "seq": seq,
                "state": "UNKNOWN",
                "post_state": "UNKNOWN",
                "session_disrupted": True,
                "reason": f"target_session_abort:{op}",
            },
            pdef.nominal_proc_ms,
        )

    is_timing_only = violated and extra_delay_ms > 0.0
    protocol_ok = True if (not violated or is_timing_only) else False
    rsp_op = OP_FIND_RSP if pdef.mode == 0 else OP_TFTP_RRQ
    return TargetReply(
        rsp_op,
        {"seq": seq, "state": core.state, "post_state": core.state, "protocol_ok": protocol_ok, "reason": reason},
        proc_ms,
    )


def _virtual_exchange_param(
    core: Arinc615aTargetCore,
    channel: ImpairmentChannel,
    opcode: int,
    payload: dict[str, Any],
    timeout_ms: float,
    disrupt_scale: float = 1.0,
) -> tuple[int | None, dict[str, Any] | None, float]:
    drop_up, d_up = channel.sample_one_way()
    if drop_up:
        return None, None, timeout_ms
    reply = _handle_request_scaled_disruption(core, opcode, payload, disrupt_scale=disrupt_scale)
    drop_dn, d_dn = channel.sample_one_way()
    if drop_dn:
        return None, None, timeout_ms
    rtt_ms = d_up + reply.proc_delay_ms + d_dn
    if rtt_ms > timeout_ms:
        return None, None, timeout_ms
    return reply.opcode, reply.payload, rtt_ms


def _virtual_transition_scaled(
    core: Arinc615aTargetCore,
    channel: ImpairmentChannel,
    cur_mode: SessionMode,
    target_mode: SessionMode,
    recover_cooldown_ms: float = RECOVER_COOLDOWN_MS,
) -> tuple[SessionMode, float, bool]:
    if cur_mode == target_mode:
        return cur_mode, 0.0, False
    cost = 0.0
    did_recover = False
    mode = cur_mode
    if mode == SessionMode.UNKNOWN:
        did_recover = True
        _, _, r1 = _virtual_exchange(core, channel, 9, {"op": "ABORT_RESET"}, 300.0)
        cost += r1 + recover_cooldown_ms
        _, _, r2 = _virtual_exchange(core, channel, OP_FIND_REQ, {"op": "FIND_PING"}, 300.0)
        cost += r2
        core.state = "IDLE"
        mode = SessionMode.IDLE
    if target_mode == SessionMode.IDLE:
        if mode != SessionMode.IDLE:
            _, _, r = _virtual_exchange(core, channel, 9, {"op": "RESET_IDLE"}, 300.0)
            cost += r
            core.state = "IDLE"
            mode = SessionMode.IDLE
    elif target_mode == SessionMode.INFO_READY:
        if mode == SessionMode.UPLOAD_ACTIVE:
            _, _, r = _virtual_exchange(core, channel, 9, {"op": "RESET_IDLE"}, 300.0)
            cost += r
        _, _, r = _virtual_exchange(core, channel, OP_TFTP_RRQ, {"op": "PREP_INFO"}, 300.0)
        cost += r
        core.state = "INFO_READY"
        mode = SessionMode.INFO_READY
    elif target_mode == SessionMode.UPLOAD_ACTIVE:
        if mode == SessionMode.IDLE:
            _, _, r1 = _virtual_exchange(core, channel, OP_TFTP_RRQ, {"op": "PREP_INFO"}, 300.0)
            cost += r1
        _, _, r2 = _virtual_exchange(core, channel, OP_TFTP_RRQ, {"op": "PREP_UPLOAD"}, 300.0)
        cost += r2
        core.state = "UPLOAD_ACTIVE"
        mode = SessionMode.UPLOAD_ACTIVE
    return mode, cost, did_recover


def _virtual_execute_probe_param(
    core: Arinc615aTargetCore,
    channel: ImpairmentChannel,
    cur_mode: SessionMode,
    pdef: ProbeDefinition,
    declared_u_ms: float,
    recover_cooldown_ms: float = RECOVER_COOLDOWN_MS,
    disrupt_scale: float = 1.0,
) -> tuple[str, SessionMode, float, bool]:
    mode, trans_ms, did_recover = _virtual_transition_scaled(
        core, channel, cur_mode, SessionMode(pdef.mode), recover_cooldown_ms=recover_cooldown_ms
    )
    req_op = OP_FIND_REQ if pdef.mode == 0 else OP_TFTP_RRQ
    rsp_op, rsp_body, rtt_ms = _virtual_exchange_param(
        core, channel, req_op, {"op": pdef.operation}, pdef.timeout_ms, disrupt_scale=disrupt_scale
    )
    total_ms = trans_ms + rtt_ms
    if rsp_op is None or rsp_body is None:
        if pdef.mode == 2:
            core.state = "UNKNOWN"
            return "ERROR", SessionMode.UNKNOWN, total_ms, did_recover
        return "INCONCLUSIVE", mode, total_ms, did_recover
    if rsp_op == OP_TFTP_ERROR and rsp_body.get("session_disrupted"):
        core.state = "UNKNOWN"
        return "ERROR", SessionMode.UNKNOWN, total_ms, did_recover
    content_ok = bool(rsp_body.get("protocol_ok", True))
    verdict = classify_rtt_verdict(rtt_ms, pdef.deadline_ms, declared_u_ms, content_ok)
    if rsp_body.get("post_state") == "UNKNOWN":
        core.state = "UNKNOWN"
        return "ERROR", SessionMode.UNKNOWN, total_ms, did_recover
    return verdict, mode, total_ms, did_recover


def calibrate_dev_for_condition_with_meta(
    base_catalog: RolloutCatalog,
    declared_u_ms: float,
    disrupt_scale: float = 1.0,
    trials_per_pair: int = 40,
    seed: int = 101,
) -> tuple[RolloutCatalog, dict[str, Any]]:
    """Empirical calibration strictly on ``H00_NORMAL + 8 Dev faults`` under ``P_DEV_MID``.

    Explicitly records empty-bucket opposite-branch fallbacks, ``0.995`` cap bindings,
    and the resulting resolution probability distribution ``s_{t,b}``.
    """
    dev_hyps = ("H00_NORMAL",) + DEV_FAULT_IDS
    dev_prof = IMPAIRMENT_PROFILES["P_DEV_MID"]
    probes: list[CalibratedProbe] = []
    empty_fallbacks = 0
    cap_err_bindings = 0
    cap_inc_bindings = 0
    s_values: list[float] = []
    min_s = 1.0
    min_s_tid = ""
    min_s_branch = ""

    for p_idx, pdef in enumerate(PROBE_DEFINITIONS):
        mask = DETECT_MASKS[pdef.tid]
        stats: dict[bool, list[float]] = {False: [0.0, 0.0, 0.0, 0.0], True: [0.0, 0.0, 0.0, 0.0]}
        for fid in dev_hyps:
            h_idx = ALL_HYPOTHESES.index(fid)
            triggered = bool((mask >> h_idx) & 1)
            core = Arinc615aTargetCore(fid, seed=seed + p_idx * 31 + h_idx)
            chan = ImpairmentChannel(dev_prof, seed=seed + p_idx * 97 + h_idx)
            for _ in range(trials_per_pair):
                core.state = SessionMode(pdef.mode).name
                v, _, total_ms, _ = _virtual_execute_probe_param(
                    core,
                    chan,
                    SessionMode(pdef.mode),
                    pdef,
                    declared_u_ms=declared_u_ms,
                    disrupt_scale=disrupt_scale,
                )
                b = stats[triggered]
                b[0] += 1.0
                b[1] += total_ms
                if v == "INCONCLUSIVE":
                    b[2] += 1.0
                elif v == "ERROR":
                    b[3] += 1.0

        def _rates(bucket: list[float], fallback: list[float]) -> tuple[float, float]:
            nonlocal empty_fallbacks, cap_err_bindings, cap_inc_bindings
            if bucket[0] <= 0:
                empty_fallbacks += 1
                src = fallback
            else:
                src = bucket
            n = max(1.0, src[0])
            raw_err = src[3] / n
            if raw_err > 0.995:
                cap_err_bindings += 1
            p_err = min(0.995, raw_err)
            non_err = max(1.0, n - src[3])
            raw_inc = 1.0 if (n - src[3]) <= 0 else (src[2] / non_err)
            if raw_inc > 0.995:
                cap_inc_bindings += 1
            p_inc = min(0.995, raw_inc)
            return p_err, p_inc

        pe_pass, pi_pass = _rates(stats[False], stats[True])
        pe_fail, pi_fail = _rates(stats[True], stats[False])
        total_n = stats[False][0] + stats[True][0]
        cost_ms = round((stats[False][1] + stats[True][1]) / max(1.0, total_n), 3)
        cp = CalibratedProbe(
            tid=pdef.tid,
            mode=SessionMode(pdef.mode),
            detect_mask=mask,
            cost_ms=cost_ms,
            p_inc_pass=round(pi_pass, 4),
            p_inc_fail=round(pi_fail, 4),
            p_err_pass=round(pe_pass, 4),
            p_err_fail=round(pe_fail, 4),
        )
        probes.append(cp)
        for b_flag, b_label in ((False, "PASS"), (True, "FAIL")):
            s_val = (1.0 - cp.p_err(b_flag)) * (1.0 - cp.p_inc(b_flag))
            s_values.append(s_val)
            if s_val < min_s:
                min_s = s_val
                min_s_tid = cp.tid
                min_s_branch = b_label

    cat = RolloutCatalog(
        base_catalog.hypothesis_ids,
        base_catalog.priors,
        tuple(probes),
        base_catalog.switch_cost_ms,
    )
    meta = {
        "declared_u_ms": declared_u_ms,
        "disrupt_scale": disrupt_scale,
        "total_probe_branches": len(s_values),
        "empty_bucket_fallback_count": empty_fallbacks,
        "cap_0995_err_binding_count": cap_err_bindings,
        "cap_0995_inc_binding_count": cap_inc_bindings,
        "min_s_prob": round(min_s, 6),
        "min_s_probe": min_s_tid,
        "min_s_branch": min_s_branch,
        "median_s_prob": round(statistics.median(s_values), 6),
    }
    return cat, meta


def calibrate_dev_for_condition(
    base_catalog: RolloutCatalog,
    declared_u_ms: float,
    disrupt_scale: float = 1.0,
    trials_per_pair: int = 40,
    seed: int = 101,
) -> RolloutCatalog:
    return calibrate_dev_for_condition_with_meta(
        base_catalog,
        declared_u_ms=declared_u_ms,
        disrupt_scale=disrupt_scale,
        trials_per_pair=trials_per_pair,
        seed=seed,
    )[0]


def calibrate_dev_for_declared_u(
    base_catalog: RolloutCatalog,
    declared_u_ms: float,
    trials_per_pair: int = 40,
    seed: int = 101,
) -> RolloutCatalog:
    return calibrate_dev_for_condition(
        base_catalog, declared_u_ms=declared_u_ms, disrupt_scale=1.0, trials_per_pair=trials_per_pair, seed=seed
    )


def run_episodes(
    planner_catalog: RolloutCatalog,
    kind: PolicyKind,
    episode_specs: list[tuple[str, int]],
    profile: ImpairmentProfile,
    declared_u_ms: float | None = None,
    recover_cooldown_ms: float = RECOVER_COOLDOWN_MS,
    disrupt_scale: float = 1.0,
    planner_seed: int = 2026,
    dp_policy: dict[tuple[int, int], CalibratedProbe] | None = None,
    include_fault_outcomes: bool = False,
) -> tuple[list[float], dict[str, Any], dict[str, list[float]]]:
    """Run an explicit list of ``(true_fault_id, episode_seed)`` episodes."""
    u_ms = profile.declared_u_ms if declared_u_ms is None else declared_u_ms
    planner = RolloutPlanner(planner_catalog, kind, seed=planner_seed, dp_policy=dp_policy)
    costs: list[float] = []
    by_fault: dict[str, list[float]] = {}
    fault_outcomes: dict[str, dict[str, int]] = {}
    steps_l: list[int] = []
    inc_l: list[int] = []
    err_l: list[int] = []
    rec_l: list[int] = []
    retained = 0
    isolated = 0
    unresolved_cap = 0
    online_singleton_stop = 0

    for fid, ep_seed in episode_specs:
        core = Arinc615aTargetCore(fid, seed=ep_seed)
        chan = ImpairmentChannel(profile, seed=ep_seed + 33331)
        hm = planner_catalog.full_mask
        mode = SessionMode.IDLE
        fixed_cursor = 0
        active_probe: CalibratedProbe | None = None
        ep_ms = 0.0
        steps = inc_c = err_c = rec_c = 0

        for _ in range(EPISODE_STEP_CAP):
            if hm.bit_count() <= 1:
                break
            if active_probe is None:
                active_probe, fixed_cursor = planner.select(hm, mode, fixed_cursor)
            pdef = PROBE_BY_TID[active_probe.tid]
            v, mode, step_ms, did_rec = _virtual_execute_probe_param(
                core,
                chan,
                mode,
                pdef,
                declared_u_ms=u_ms,
                recover_cooldown_ms=recover_cooldown_ms,
                disrupt_scale=disrupt_scale,
            )
            ep_ms += step_ms
            steps += 1
            if did_rec:
                rec_c += 1
            if v == "ERROR":
                err_c += 1
                if not planner.repeat_on_error:
                    active_probe = None
            elif v == "INCONCLUSIVE":
                inc_c += 1
            else:
                hm = (hm & active_probe.detect_mask) if v == "FAIL" else (hm & ~active_probe.detect_mask)
                active_probe = None
                if kind == PolicyKind.B_FIXED_EARLY:
                    fixed_cursor += 1

        fo = fault_outcomes.setdefault(fid, {"ret": 0, "iso": 0, "cap": 0, "sstop": 0})
        if hm.bit_count() > 1:
            unresolved_cap += 1
            fo["cap"] += 1
        elif hm.bit_count() == 1:
            online_singleton_stop += 1
            fo["sstop"] += 1

        final_cands = tuple(
            planner_catalog.hypothesis_ids[i]
            for i in range(planner_catalog.n_hypotheses)
            if (hm >> i) & 1
        )
        ov = IndependentOracle.evaluate_episode(fid, final_cands, ep_ms)
        costs.append(ep_ms)
        by_fault.setdefault(fid, []).append(ep_ms)
        steps_l.append(steps)
        inc_l.append(inc_c)
        err_l.append(err_c)
        rec_l.append(rec_c)
        if ov.true_fault_retained:
            retained += 1
            fo["ret"] += 1
        if ov.exact_isolated:
            isolated += 1
            fo["iso"] += 1

    summary = summarize_costs(
        costs,
        steps_l,
        inc_l,
        err_l,
        rec_l,
        retained,
        isolated,
        unresolved_cap=unresolved_cap,
        online_singleton_stop=online_singleton_stop,
        by_fault=by_fault,
        seed=planner_seed,
    )
    if include_fault_outcomes:
        summary["per_fault_outcomes"] = fault_outcomes
    return costs, summary, by_fault


def _uniform_specs(fault_ids: tuple[str, ...], episodes_per_fault: int, base_seed: int) -> list[tuple[str, int]]:
    return [
        (fid, base_seed + f_idx * 1009 + ep * 17)
        for f_idx, fid in enumerate(fault_ids)
        for ep in range(episodes_per_fault)
    ]


# ---------- Calibration, Probe Cost, Track 1 & Dev Stratification Audits ----------

def audit_calibration_and_probes(
    frozen_cal: RolloutCatalog,
    kappa_values: tuple[float, ...] = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 3.5),
) -> dict[str, Any]:
    """Audit frozen s_{t,b} floor, probe cost intervals, hub-additivity gaps, and U-cal caps."""
    s_frozen: list[tuple[float, str, str]] = []
    tight_costs: list[float] = []
    cons_costs: list[float] = []
    for cp in frozen_cal.probes:
        pdef = PROBE_BY_TID[cp.tid]
        if pdef.style == "COMPOSITE_TIGHT":
            tight_costs.append(cp.cost_ms)
        else:
            cons_costs.append(cp.cost_ms)
        for b_flag, b_name in ((False, "PASS"), (True, "FAIL")):
            s_val = (1.0 - cp.p_err(b_flag)) * (1.0 - cp.p_inc(b_flag))
            s_frozen.append((s_val, cp.tid, b_name))
    s_frozen.sort(key=lambda x: x[0])

    sw = frozen_cal.switch_cost_ms
    r_unk_idle = sw[int(SessionMode.UNKNOWN)][int(SessionMode.IDLE)]
    r_idle_info = sw[int(SessionMode.IDLE)][int(SessionMode.INFO_READY)]
    r_unk_info = sw[int(SessionMode.UNKNOWN)][int(SessionMode.INFO_READY)]
    r_idle_upl = sw[int(SessionMode.IDLE)][int(SessionMode.UPLOAD_ACTIVE)]
    r_unk_upl = sw[int(SessionMode.UNKNOWN)][int(SessionMode.UPLOAD_ACTIVE)]

    u_ref = IMPAIRMENT_PROFILES["P_HELD_HEAVY"].declared_u_ms
    u_cal_meta: list[dict[str, Any]] = []
    for kappa in kappa_values:
        u_ms = round(u_ref * kappa, 3)
        _, meta = calibrate_dev_for_condition_with_meta(
            frozen_cal, declared_u_ms=u_ms, disrupt_scale=1.0, trials_per_pair=40, seed=101
        )
        meta["kappa_u"] = kappa
        u_cal_meta.append(meta)

    return {
        "frozen_dev_calibration": {
            "total_probe_branches": len(s_frozen),
            "min_s_prob": round(s_frozen[0][0], 6),
            "min_s_probe": s_frozen[0][1],
            "min_s_branch": s_frozen[0][2],
            "max_s_prob": round(s_frozen[-1][0], 6),
            "tight_composite_cost_ms_min": round(min(tight_costs), 2),
            "tight_composite_cost_ms_max": round(max(tight_costs), 2),
            "tight_composite_cost_ms_mean": round(statistics.mean(tight_costs), 2),
            "conservative_cost_ms_min": round(min(cons_costs), 2),
            "conservative_cost_ms_max": round(max(cons_costs), 2),
            "conservative_cost_ms_mean": round(statistics.mean(cons_costs), 2),
        },
        "hub_reset_additivity_audit": {
            "r_unk_idle_ms": round(r_unk_idle, 3),
            "r_idle_info_ms": round(r_idle_info, 3),
            "r_unk_info_ms": round(r_unk_info, 3),
            "gap_info_ms": round(r_unk_info - (r_unk_idle + r_idle_info), 2),
            "r_idle_upl_ms": round(r_idle_upl, 3),
            "r_unk_upl_ms": round(r_unk_upl, 3),
            "gap_upl_ms": round(r_unk_upl - (r_unk_idle + r_idle_upl), 2),
        },
        "u_conditioned_dev_calibration_by_kappa": u_cal_meta,
    }


def audit_track1_ledgers(t1_path: Path, netem_path: Path) -> dict[str, Any]:
    """Extract full-denominator isolation, INC step-share, and paired cluster-CI metrics."""
    t1_body, t1_hash = verify_and_load_json(t1_path)
    net_body, net_hash = verify_and_load_json(netem_path)

    def _summarize_track1(body: dict[str, Any], step_cap: int, time_scale: float) -> dict[str, Any]:
        arms = ("B-FIXED-EARLY", "B-RIG", "CL-TAV-UR")
        by_arm: dict[str, list[dict[str, Any]]] = {a: [] for a in arms}
        for ep in body["episodes"]:
            by_arm[str(ep["policy"])].append(ep)

        out: dict[str, Any] = {}
        arm_by_fault: dict[str, dict[str, list[float]]] = {}
        for a in arms:
            rows = by_arm[a]
            n = len(rows)
            walls = [float(r["wall_clock_ms"]) for r in rows]
            by_f: dict[str, list[float]] = {}
            for r in rows:
                by_f.setdefault(str(r["fault_id"]), []).append(float(r["wall_clock_ms"]))
            arm_by_fault[a] = by_f
            clo, chi = fault_cluster_bootstrap_ci95(by_f, n_boot=1000, seed=505)
            iso_cnt = sum(1 for r in rows if r["isolated"])
            ret_cnt = sum(1 for r in rows if r["retained"])
            cap_cnt = sum(1 for r in rows if not r["isolated"] and int(r["steps"]) >= step_cap)
            tot_steps = sum(int(r["steps"]) for r in rows)
            tot_inc = sum(int(r["inconclusive"]) for r in rows)
            tot_rec = sum(int(r["recovers"]) for r in rows)
            out[a] = {
                "n_episodes": n,
                "n_faults": len(by_f),
                "mean_wall_clock_ms": round(statistics.mean(walls), 2),
                "scaled_nominal_equiv_mean_ms": round(statistics.mean(walls) / max(1e-6, time_scale), 2),
                "median_wall_clock_ms": round(statistics.median(walls), 2),
                "iqr_wall_clock_ms": round(
                    _percentile(sorted(walls), 0.75) - _percentile(sorted(walls), 0.25), 2
                ),
                "fault_cluster_ci95_ms": [clo, chi],
                "retained_count": ret_cnt,
                "retention_rate": round(ret_cnt / n, 6),
                "isolated_count": iso_cnt,
                "isolation_rate": round(iso_cnt / n, 6),
                "cap_unresolved_count": cap_cnt,
                "total_steps": tot_steps,
                "total_inc": tot_inc,
                "inc_step_pct": round(100.0 * tot_inc / max(1, tot_steps), 2),
                "total_recovers": tot_rec,
                "mean_steps": round(tot_steps / n, 2),
                "mean_inc": round(tot_inc / n, 2),
                "mean_errors": round(statistics.mean(float(r["errors"]) for r in rows), 2),
                "mean_recovers": round(tot_rec / n, 2),
            }
        wins = sum(
            1
            for r_ur, r_rg in zip(by_arm["CL-TAV-UR"], by_arm["B-RIG"])
            if float(r_ur["wall_clock_ms"]) < float(r_rg["wall_clock_ms"])
        )
        losses = sum(
            1
            for r_ur, r_rg in zip(by_arm["CL-TAV-UR"], by_arm["B-RIG"])
            if float(r_ur["wall_clock_ms"]) > float(r_rg["wall_clock_ms"])
        )
        fids = sorted(arm_by_fault["CL-TAV-UR"].keys())
        ur_fmeans = [statistics.mean(arm_by_fault["CL-TAV-UR"][f]) for f in fids]
        rg_fmeans = [statistics.mean(arm_by_fault["B-RIG"][f]) for f in fids]
        d_lo, d_hi = paired_fault_diff_bootstrap_ci95(
            arm_by_fault["B-RIG"], arm_by_fault["CL-TAV-UR"], n_boot=1000, seed=505
        )
        out["ur_faster_than_rig_count"] = wins
        out["ur_slower_than_rig_count"] = losses
        out["ur_faster_than_rig_total"] = len(by_arm["CL-TAV-UR"])
        out["paired_sign_test_p"] = exact_two_sided_sign_test_p(wins, losses)
        out["paired_cluster_ci95_saving_ms"] = [d_lo, d_hi]
        out["fault_wilcoxon_p"] = round(_wilcoxon_signed_rank_p(ur_fmeans, rg_fmeans), 6)
        return out

    t1_scale = float(t1_body.get("time_scale", 0.5))
    net_scale = float(net_body.get("time_scale", 0.5))
    return {
        "proxy_sha256_body": t1_hash,
        "netem_sha256_body": net_hash,
        "step_cap": 120,
        "execution_order_note": "Fixed deterministic policy order (B-FIXED-EARLY, B-RIG, CL-TAV-UR) per (repeat, fault)",
        "proxy_loopback": _summarize_track1(t1_body, step_cap=120, time_scale=t1_scale),
        "kernel_netem": _summarize_track1(net_body, step_cap=120, time_scale=net_scale),
    }


def audit_dev_u_stratification(frozen_cal: RolloutCatalog) -> dict[str, Any]:
    """Measure tight-probe nominal ambiguity rate across P_DEV_LOW, P_DEV_MID, P_HELD_JITTER."""
    tight_tids = [p.tid for p in PROBE_DEFINITIONS if p.style == "COMPOSITE_TIGHT"]
    pooled_vals = [p.p_inc_pass for p in frozen_cal.probes if p.tid in tight_tids]
    per_prof: dict[str, Any] = {}
    for pid in ("P_DEV_LOW", "P_DEV_MID", "P_HELD_JITTER"):
        prof = IMPAIRMENT_PROFILES[pid]
        inc_rates: list[float] = []
        for p_idx, pdef in enumerate(PROBE_DEFINITIONS):
            if pdef.style != "COMPOSITE_TIGHT":
                continue
            core = Arinc615aTargetCore("H00_NORMAL", seed=401 + p_idx)
            chan = ImpairmentChannel(prof, seed=901 + p_idx)
            n_inc = n_non_err = 0
            for _ in range(200):
                core.state = SessionMode(pdef.mode).name
                v, _, _, _ = _virtual_execute_probe_param(
                    core, chan, SessionMode(pdef.mode), pdef, declared_u_ms=prof.declared_u_ms
                )
                if v != "ERROR":
                    n_non_err += 1
                    if v == "INCONCLUSIVE":
                        n_inc += 1
            inc_rates.append(n_inc / max(1, n_non_err))
        per_prof[pid] = {
            "declared_u_ms": prof.declared_u_ms,
            "tight_probe_inc_min": round(min(inc_rates), 4),
            "tight_probe_inc_mean": round(statistics.mean(inc_rates), 4),
            "tight_probe_inc_max": round(max(inc_rates), 4),
        }
    return {
        "pooled_dev_calibration_tight_inc_mean": round(statistics.mean(pooled_vals), 4),
        "pooled_dev_calibration_tight_inc_range": [round(min(pooled_vals), 4), round(max(pooled_vals), 4)],
        "profile_empirical_tight_inc": per_prof,
    }


def _audit_pooled_trajectories_and_hub_margins(
    catalog: RolloutCatalog,
    episodes_per_fault: int,
) -> dict[str, Any]:
    """Audit exact Track 2 step-by-step equivalence and post-error switching margins."""
    held_profiles = ("P_HELD_JITTER", "P_HELD_BURST", "P_HELD_HEAVY")
    ur_memo: dict[tuple[int, int], float] = {}

    def _q_ur(cat: RolloutCatalog, hm: int, mode: SessionMode, p: CalibratedProbe) -> float:
        hp, hf = split_mask(hm, p)
        pp, pf = branch_probabilities(cat, hm, p)
        return (
            exact_step_cost(cat, hm, mode, p)
            + pp * rollout_value_ur(cat, hp, p.mode, ur_memo)
            + pf * rollout_value_ur(cat, hf, p.mode, ur_memo)
        )

    total_eps = 0
    big_decisions = 0
    big_vs_brig_ident_eps = 0
    big_vs_brig_step_mismatches = 0

    ur_decisions = 0
    ur_error_events = 0
    ur_vs_switch_ident_eps = 0
    ur_post_error_switches = 0
    min_keep_margin_unk_ms = float("inf")

    for p_idx, pid in enumerate(held_profiles):
        prof = IMPAIRMENT_PROFILES[pid]
        base_seed = 20000 + p_idx * 5000
        specs = _uniform_specs(HELD_OUT_FAULT_IDS, episodes_per_fault, base_seed)
        pl_ig = RolloutPlanner(catalog, PolicyKind.B_IG, seed=base_seed)
        pl_rig = RolloutPlanner(catalog, PolicyKind.B_RIG, seed=base_seed)
        pl_ur = RolloutPlanner(catalog, PolicyKind.CL_TAV_UR, seed=base_seed)
        pl_sw = RolloutPlanner(catalog, PolicyKind.CL_TAV_UR_SWITCH, seed=base_seed)

        for fid, ep_seed in specs:
            total_eps += 1
            # 1. Compare B-IG vs B-RIG step by step
            c1, ch1 = Arinc615aTargetCore(fid, seed=ep_seed), ImpairmentChannel(prof, seed=ep_seed + 33331)
            c2, ch2 = Arinc615aTargetCore(fid, seed=ep_seed), ImpairmentChannel(prof, seed=ep_seed + 33331)
            hm1 = hm2 = catalog.full_mask
            m1 = m2 = SessionMode.IDLE
            ap1 = ap2 = None
            ep_match_ig = True
            for _ in range(EPISODE_STEP_CAP):
                if hm1.bit_count() <= 1 and hm2.bit_count() <= 1:
                    break
                if ap1 is None and hm1.bit_count() > 1:
                    ap1, _ = pl_ig.select(hm1, m1, 0)
                    big_decisions += 1
                if ap2 is None and hm2.bit_count() > 1:
                    ap2, _ = pl_rig.select(hm2, m2, 0)
                if (ap1 is None) != (ap2 is None) or (ap1 is not None and ap2 is not None and ap1.tid != ap2.tid):
                    ep_match_ig = False
                    big_vs_brig_step_mismatches += 1
                if ap1 is not None and hm1.bit_count() > 1:
                    v1, m1, _, _ = _virtual_execute_probe_param(c1, ch1, m1, PROBE_BY_TID[ap1.tid], prof.declared_u_ms)
                    if v1 in ("PASS", "FAIL"):
                        hm1 = (hm1 & ap1.detect_mask) if v1 == "FAIL" else (hm1 & ~ap1.detect_mask)
                        ap1 = None
                if ap2 is not None and hm2.bit_count() > 1:
                    v2, m2, _, _ = _virtual_execute_probe_param(c2, ch2, m2, PROBE_BY_TID[ap2.tid], prof.declared_u_ms)
                    if v2 in ("PASS", "FAIL"):
                        hm2 = (hm2 & ap2.detect_mask) if v2 == "FAIL" else (hm2 & ~ap2.detect_mask)
                        ap2 = None
            if ep_match_ig:
                big_vs_brig_ident_eps += 1

            # 2. Compare CL-TAV-UR vs CL-TAV-UR-SWITCH and measure Q-gap at UNKNOWN on every ERROR
            cu1, chu1 = Arinc615aTargetCore(fid, seed=ep_seed), ImpairmentChannel(prof, seed=ep_seed + 33331)
            cu2, chu2 = Arinc615aTargetCore(fid, seed=ep_seed), ImpairmentChannel(prof, seed=ep_seed + 33331)
            hmu1 = hmu2 = catalog.full_mask
            mu1 = mu2 = SessionMode.IDLE
            apu1 = apu2 = None
            prev_err_tid: str | None = None
            ep_match_ur = True
            for _ in range(EPISODE_STEP_CAP):
                if hmu1.bit_count() <= 1 and hmu2.bit_count() <= 1:
                    break
                if apu1 is None and hmu1.bit_count() > 1:
                    apu1, _ = pl_ur.select(hmu1, mu1, 0)
                    ur_decisions += 1
                if apu2 is None and hmu2.bit_count() > 1:
                    apu2, _ = pl_sw.select(hmu2, mu2, 0)
                    if prev_err_tid is not None and apu2.tid != prev_err_tid:
                        ur_post_error_switches += 1
                    prev_err_tid = None
                if (apu1 is None) != (apu2 is None) or (apu1 is not None and apu2 is not None and apu1.tid != apu2.tid):
                    ep_match_ur = False
                if apu1 is not None and hmu1.bit_count() > 1:
                    vu1, mu1, _, _ = _virtual_execute_probe_param(
                        cu1, chu1, mu1, PROBE_BY_TID[apu1.tid], prof.declared_u_ms
                    )
                    if vu1 == "ERROR":
                        ur_error_events += 1
                        cands = distinguishing_probes(catalog, hmu1)
                        q_star = _q_ur(catalog, hmu1, SessionMode.UNKNOWN, apu1)
                        alt_qs = [_q_ur(catalog, hmu1, SessionMode.UNKNOWN, p) for p in cands if p.tid != apu1.tid]
                        if alt_qs:
                            min_keep_margin_unk_ms = min(min_keep_margin_unk_ms, min(alt_qs) - q_star)
                    elif vu1 in ("PASS", "FAIL"):
                        hmu1 = (hmu1 & apu1.detect_mask) if vu1 == "FAIL" else (hmu1 & ~apu1.detect_mask)
                        apu1 = None
                if apu2 is not None and hmu2.bit_count() > 1:
                    vu2, mu2, _, _ = _virtual_execute_probe_param(
                        cu2, chu2, mu2, PROBE_BY_TID[apu2.tid], prof.declared_u_ms
                    )
                    if vu2 == "ERROR":
                        prev_err_tid = apu2.tid
                        apu2 = None
                    elif vu2 in ("PASS", "FAIL"):
                        hmu2 = (hmu2 & apu2.detect_mask) if vu2 == "FAIL" else (hmu2 & ~apu2.detect_mask)
                        apu2 = None
            if ep_match_ur:
                ur_vs_switch_ident_eps += 1

    # 3. Exact hub-additive ablation across all 1,920 episodes
    add_cat = build_hub_additive_catalog(catalog)
    add_ur_costs: list[float] = []
    add_sw_costs: list[float] = []
    for p_idx, pid in enumerate(held_profiles):
        prof = IMPAIRMENT_PROFILES[pid]
        base_seed = 20000 + p_idx * 5000
        specs = _uniform_specs(HELD_OUT_FAULT_IDS, episodes_per_fault, base_seed)
        c_u, _, _ = run_episodes(add_cat, PolicyKind.CL_TAV_UR, specs, prof, planner_seed=base_seed)
        c_s, _, _ = run_episodes(add_cat, PolicyKind.CL_TAV_UR_SWITCH, specs, prof, planner_seed=base_seed)
        add_ur_costs.extend(c_u)
        add_sw_costs.extend(c_s)

    return {
        "total_pooled_episodes": total_eps,
        "b_ig_total_decisions": big_decisions,
        "b_ig_vs_b_rig_identical_episodes": big_vs_brig_ident_eps,
        "b_ig_vs_b_rig_step_mismatches": big_vs_brig_step_mismatches,
        "ur_total_decisions": ur_decisions,
        "ur_total_error_events": ur_error_events,
        "ur_vs_switch_identical_episodes": ur_vs_switch_ident_eps,
        "ur_post_error_switches": ur_post_error_switches,
        "min_post_error_keep_margin_ms": round(min_keep_margin_unk_ms, 2) if math.isfinite(min_keep_margin_unk_ms) else 0.0,
        "exact_hub_additive_ablation": {
            "ur_mean_ms": round(statistics.mean(add_ur_costs), 2),
            "ur_switch_mean_ms": round(statistics.mean(add_sw_costs), 2),
            "identical_trajectories": add_ur_costs == add_sw_costs,
        },
    }


# ---------- Exp-R1: Tail-Risk Quantiles, Cluster CIs, 2x2 Attribution & DP Analytical Gap ----------

def run_exp_r1_tail_risk(catalog: RolloutCatalog, episodes_per_fault: int = 40) -> dict[str, Any]:
    arms = (
        PolicyKind.B_FIXED_EARLY,
        PolicyKind.B_RANDOM,
        PolicyKind.B_IG,
        PolicyKind.B_RIG,
        PolicyKind.CL_TAV_MINIMAX,
        PolicyKind.CL_TAV_UR_IG,
        PolicyKind.CL_TAV_UR,
        PolicyKind.CL_TAV_UR_SWITCH,
    )
    held_profiles = ("P_HELD_JITTER", "P_HELD_BURST", "P_HELD_HEAVY")
    per_profile: dict[str, Any] = {}
    pooled: dict[str, dict[str, Any]] = {
        a.value: {
            "costs": [],
            "by_fault": {f: [] for f in HELD_OUT_FAULT_IDS},
            "fault_ret": {f: 0 for f in HELD_OUT_FAULT_IDS},
            "fault_iso": {f: 0 for f in HELD_OUT_FAULT_IDS},
            "fault_cap": {f: 0 for f in HELD_OUT_FAULT_IDS},
            "steps": [],
            "inc": [],
            "err": [],
            "rec": [],
            "ret": 0,
            "iso": 0,
            "cap": 0,
            "sstop": 0,
        }
        for a in arms
    }

    for p_idx, pid in enumerate(held_profiles):
        prof = IMPAIRMENT_PROFILES[pid]
        base_seed = 20000 + p_idx * 5000
        specs = _uniform_specs(HELD_OUT_FAULT_IDS, episodes_per_fault, base_seed)
        arm_metrics: dict[str, Any] = {}
        for arm in arms:
            c_list, m, by_f = run_episodes(
                catalog, arm, specs, prof, planner_seed=base_seed, include_fault_outcomes=True
            )
            fo_map = m.pop("per_fault_outcomes")
            arm_metrics[arm.value] = m
            b = pooled[arm.value]
            b["costs"].extend(c_list)
            for f, flist in by_f.items():
                b["by_fault"][f].extend(flist)
            b["steps"].append(m["mean_steps"] * m["n_episodes"])
            b["inc"].append(m["mean_inc"] * m["n_episodes"])
            b["err"].append(m["mean_err"] * m["n_episodes"])
            b["rec"].append(m["mean_recovers"] * m["n_episodes"])
            b["ret"] += m["retained_count"]
            b["iso"] += m["isolated_count"]
            b["cap"] += m["unresolved_cap_count"]
            b["sstop"] += m.get("online_singleton_stop_count", 0)
            for fid, f_counts in fo_map.items():
                b["fault_ret"][fid] += f_counts["ret"]
                b["fault_iso"][fid] += f_counts["iso"]
                b["fault_cap"][fid] += f_counts["cap"]
        per_profile[pid] = arm_metrics

    pooled_summary: dict[str, Any] = {}
    per_fault_summary: dict[str, dict[str, Any]] = {}
    fault_cluster_means_ms: dict[str, dict[str, float]] = {}
    for arm_name, b in pooled.items():
        vals = b["costs"]
        sc = sorted(vals)
        n = len(vals)
        ci_lo, ci_hi = _bootstrap_ci95(vals, n_boot=500, seed=777)
        clo, chi = fault_cluster_bootstrap_ci95(b["by_fault"], n_boot=1000, seed=777)
        tot_steps = sum(b["steps"])
        tot_inc = sum(b["inc"])
        pooled_summary[arm_name] = {
            "n_episodes": n,
            "n_fault_clusters": len(HELD_OUT_FAULT_IDS),
            "mean_ms": round(statistics.mean(vals), 2),
            "median_ms": round(statistics.median(vals), 2),
            "iqr_ms": round(_percentile(sc, 0.75) - _percentile(sc, 0.25), 2),
            "p95_ms": round(_percentile(sc, 0.95), 2),
            "p99_ms": round(_percentile(sc, 0.99), 2),
            "cvar95_ms": round(empirical_cvar(sc, 0.95), 2),
            "max_ms": round(sc[-1], 2),
            "ci95_ms": [ci_lo, ci_hi],
            "fault_cluster_ci95_ms": [clo, chi],
            "mean_steps": round(tot_steps / n, 2),
            "mean_inc": round(tot_inc / n, 2),
            "inc_step_pct": round(100.0 * tot_inc / max(1.0, tot_steps), 2),
            "mean_err": round(sum(b["err"]) / n, 2),
            "mean_recovers": round(sum(b["rec"]) / n, 2),
            "online_singleton_stop_count": b["sstop"],
            "online_singleton_stop_rate": round(b["sstop"] / n, 6),
            "retained_count": b["ret"],
            "retention_rate": round(b["ret"] / n, 6),
            "isolated_count": b["iso"],
            "isolation_rate": round(b["iso"] / n, 6),
            "unresolved_cap_count": b["cap"],
            "misdiagnosis_count": n - b["ret"],
        }
        fault_cluster_means_ms[arm_name] = {
            f: round(statistics.mean(b["by_fault"][f]), 4) for f in HELD_OUT_FAULT_IDS
        }
        per_fault_summary[arm_name] = {
            f: {
                "n_episodes": len(b["by_fault"][f]),
                "mean_ms": round(statistics.mean(b["by_fault"][f]), 2),
                "cvar95_ms": round(empirical_cvar(b["by_fault"][f], 0.95), 2),
                "retained_count": b["fault_ret"][f],
                "isolated_count": b["fault_iso"][f],
                "unresolved_cap_count": b["fault_cap"][f],
                "misdiagnosis_count": len(b["by_fault"][f]) - b["fault_ret"][f],
            }
            for f in HELD_OUT_FAULT_IDS
        }

    # Fault-cluster paired inference (n = 16 fault means, eliminating episode pseudoreplication)
    ur_fault_means = [statistics.mean(pooled["CL-TAV-UR"]["by_fault"][f]) for f in HELD_OUT_FAULT_IDS]
    ur_ep_costs = pooled["CL-TAV-UR"]["costs"]
    comp_arms = ("B-FIXED-EARLY", "B-RANDOM", "B-IG", "B-RIG", "CL-TAV-MINIMAX", "CL-TAV-UR-IG", "CL-TAV-UR-SWITCH")
    raw_fault_p: dict[str, float] = {}
    paired_cluster_diffs: dict[str, Any] = {}
    for other in comp_arms:
        o_fault_means = [statistics.mean(pooled[other]["by_fault"][f]) for f in HELD_OUT_FAULT_IDS]
        raw_fault_p[other] = _wilcoxon_signed_rank_p(ur_fault_means, o_fault_means)
        d_lo, d_hi = paired_fault_diff_bootstrap_ci95(
            pooled[other]["by_fault"], pooled["CL-TAV-UR"]["by_fault"], n_boot=1000, seed=888
        )
        wins_fault = sum(1 for u_m, o_m in zip(ur_fault_means, o_fault_means) if u_m < o_m)
        ties_fault = sum(1 for u_m, o_m in zip(ur_fault_means, o_fault_means) if abs(u_m - o_m) <= 1e-9)
        paired_cluster_diffs[other] = {
            "mean_saving_ms": round(pooled_summary[other]["mean_ms"] - pooled_summary["CL-TAV-UR"]["mean_ms"], 2),
            "cluster_ci95_saving_ms": [d_lo, d_hi],
            "faults_ur_faster": wins_fault,
            "faults_tied": ties_fault,
            "episode_a12": _vargha_delaney_a12(ur_ep_costs, pooled[other]["costs"]),
        }
    adj_fault_p = _holm_bonferroni(raw_fault_p)
    for other, p_adj in adj_fault_p.items():
        paired_cluster_diffs[other]["fault_wilcoxon_holm_p"] = round(p_adj, 6)

    ur = pooled_summary["CL-TAV-UR"]
    tail_gains = {}
    for other in ("B-FIXED-EARLY", "B-IG", "B-RIG", "CL-TAV-MINIMAX", "CL-TAV-UR-IG", "CL-TAV-UR-SWITCH"):
        om = pooled_summary[other]
        tail_gains[other] = {
            "mean_pct": round(100.0 * (om["mean_ms"] - ur["mean_ms"]) / om["mean_ms"], 2),
            "p95_pct": round(100.0 * (om["p95_ms"] - ur["p95_ms"]) / om["p95_ms"], 2),
            "p99_pct": round(100.0 * (om["p99_ms"] - ur["p99_ms"]) / om["p99_ms"], 2),
            "cvar95_pct": round(100.0 * (om["cvar95_ms"] - ur["cvar95_ms"]) / om["cvar95_ms"], 2),
        }

    traj_audit = _audit_pooled_trajectories_and_hub_margins(catalog, episodes_per_fault=episodes_per_fault)

    # 8-hypothesis exact Bellman DP subset with BOTH analytical model values & empirical costs
    sub_hyps = ("H00_NORMAL", "H02", "H06", "H11", "H14", "H16", "H21", "H24")
    sub_indices = [ALL_HYPOTHESES.index(h) for h in sub_hyps]
    sub_probes = []
    for cp in catalog.probes:
        smask = 0
        for new_i, old_i in enumerate(sub_indices):
            if (cp.detect_mask >> old_i) & 1:
                smask |= 1 << new_i
        if smask != 0 and smask != (1 << len(sub_hyps)) - 1:
            sub_probes.append(
                CalibratedProbe(
                    cp.tid, cp.mode, smask, cp.cost_ms,
                    cp.p_inc_pass, cp.p_inc_fail, cp.p_err_pass, cp.p_err_fail,
                )
            )
    sub_cat = RolloutCatalog(
        sub_hyps, tuple(1.0 / len(sub_hyps) for _ in sub_hyps), tuple(sub_probes), catalog.switch_cost_ms
    )
    v_opt, pi_opt = solve_exact_bellman_dp(sub_cat)
    dp_prof = IMPAIRMENT_PROFILES["P_HELD_JITTER"]
    dp_specs = _uniform_specs(sub_hyps, 40, base_seed=99000)
    dp_metrics: dict[str, Any] = {}
    for arm in (
        PolicyKind.B_FIXED_EARLY,
        PolicyKind.B_RIG,
        PolicyKind.CL_TAV_MINIMAX,
        PolicyKind.CL_TAV_UR_IG,
        PolicyKind.CL_TAV_UR,
        PolicyKind.B_OPTIMAL,
    ):
        _, m, _ = run_episodes(
            sub_cat, arm, dp_specs, dp_prof, planner_seed=99000,
            dp_policy=pi_opt if arm == PolicyKind.B_OPTIMAL else None,
        )
        anal_ms = exact_policy_expected_cost(
            sub_cat, arm, dp_policy=pi_opt if arm == PolicyKind.B_OPTIMAL else None
        )
        m["analytical_model_ms"] = round(anal_ms, 2)
        m["empirical_to_analytical_ratio"] = round(m["mean_ms"] / max(1e-9, anal_ms), 2)
        dp_metrics[arm.value] = m

    return {
        "episodes_per_fault_per_profile": episodes_per_fault,
        "episode_step_cap": EPISODE_STEP_CAP,
        "per_profile": per_profile,
        "pooled_held_out": pooled_summary,
        "fault_cluster_means_ms": fault_cluster_means_ms,
        "per_fault_summary": per_fault_summary,
        "paired_fault_cluster_inference": paired_cluster_diffs,
        "cltav_ur_tail_gains_pct": tail_gains,
        "trajectory_and_hub_audit": traj_audit,
        "exact_dp_8_subset": {
            "hypotheses": list(sub_hyps),
            "profile": dp_prof.pid,
            "calibrated_bellman_lb_ms": round(v_opt[(sub_cat.full_mask, int(SessionMode.IDLE))], 2),
            "metrics": dp_metrics,
        },
    }


# ---------- Exp-R2: U-Conditioned Dev-Calibrated Safety-Efficiency Frontier ----------

def run_exp_r2_pareto(
    catalog: RolloutCatalog,
    kappa_values: tuple[float, ...] = (0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 2.5, 3.0, 3.5),
    episodes_per_fault: int = 30,
) -> dict[str, Any]:
    """Sweep declared timing margin U = kappa_U * U_ref on P_HELD_HEAVY (delay-spike stress)."""
    prof = IMPAIRMENT_PROFILES["P_HELD_HEAVY"]
    specs = _uniform_specs(HELD_OUT_FAULT_IDS, episodes_per_fault, base_seed=40000)
    frontier: list[dict[str, Any]] = []

    for kappa in kappa_values:
        u_ms = round(prof.declared_u_ms * kappa, 3)
        dev_u_cat, cal_meta = calibrate_dev_for_condition_with_meta(
            catalog, declared_u_ms=u_ms, disrupt_scale=1.0, trials_per_pair=40, seed=101
        )
        arm_configs = (
            ("B-FIXED-EARLY", PolicyKind.B_FIXED_EARLY, catalog),
            ("B-IG", PolicyKind.B_IG, catalog),
            ("B-RIG", PolicyKind.B_RIG, catalog),
            ("CL-TAV-MINIMAX", PolicyKind.CL_TAV_MINIMAX, catalog),
            ("CL-TAV-UR-FROZEN", PolicyKind.CL_TAV_UR, catalog),
            ("CL-TAV-UR-IG", PolicyKind.CL_TAV_UR_IG, dev_u_cat),
            ("CL-TAV-UR", PolicyKind.CL_TAV_UR, dev_u_cat),
        )
        arm_rows: dict[str, Any] = {}
        for label, kind, use_cat in arm_configs:
            _, m, _ = run_episodes(use_cat, kind, specs, prof, declared_u_ms=u_ms, planner_seed=40000)
            arm_rows[label] = {
                "mean_ms": m["mean_ms"],
                "median_ms": m["median_ms"],
                "p95_ms": m["p95_ms"],
                "p99_ms": m["p99_ms"],
                "cvar95_ms": m["cvar95_ms"],
                "fault_cluster_ci95_ms": m["fault_cluster_ci95_ms"],
                "online_singleton_stop_count": m.get("online_singleton_stop_count", 0),
                "retained_count": m["retained_count"],
                "retention_rate": m["retention_rate"],
                "isolated_count": m["isolated_count"],
                "isolation_rate": m["isolation_rate"],
                "unresolved_cap_count": m["unresolved_cap_count"],
                "misdiagnosis_count": m["misdiagnosis_count"],
                "misdiagnosis_rate": m["misdiagnosis_rate"],
                "mean_inc": m["mean_inc"],
                "mean_recovers": m["mean_recovers"],
            }
        frontier.append(
            {
                "kappa_u": kappa,
                "declared_u_ms": u_ms,
                "dev_calibration_min_s": cal_meta["min_s_prob"],
                "dev_cap_0995_inc_bindings": cal_meta["cap_0995_inc_binding_count"],
                "arms": arm_rows,
            }
        )

    return {
        "profile": prof.pid,
        "profile_description": "Clamped Gaussian jitter + 0.18-probability Uniform(8,16 ms) delay spike",
        "calibration_method": "Empirical Dev calibration on H00_NORMAL + 8 Dev faults under P_DEV_MID at declared_u_ms",
        "base_u_ms": prof.declared_u_ms,
        "episodes_per_fault": episodes_per_fault,
        "kappa_values": list(kappa_values),
        "frontier": frontier,
    }


# ---------- Exp-R3: Full 25-Hypothesis Unmasked Priors + Aligned 17-Hypothesis Reference ----------

def _sample_prior_specs(
    eval_hyps: tuple[str, ...],
    eval_weights: list[float],
    n_episodes: int,
    seed: int,
) -> list[tuple[str, int]]:
    rng = random.Random(seed)
    total = sum(eval_weights)
    probs = [w / total for w in eval_weights]
    cdf: list[float] = []
    acc = 0.0
    for p in probs:
        acc += p
        cdf.append(acc)
    cdf[-1] = 1.0
    specs: list[tuple[str, int]] = []
    for idx in range(n_episodes):
        u = rng.random()
        chosen = eval_hyps[-1]
        for h, edge in zip(eval_hyps, cdf):
            if u <= edge:
                chosen = h
                break
        specs.append((chosen, seed * 100 + idx * 13 + 7))
    return specs


def run_exp_r3_priors(catalog: RolloutCatalog, n_episodes: int = 800) -> dict[str, Any]:
    prof = IMPAIRMENT_PROFILES["P_HELD_JITTER"]
    eval_hyps = ("H00_NORMAL",) + HELD_OUT_FAULT_IDS
    active_set = set(eval_hyps)
    arms = (
        PolicyKind.B_FIXED_EARLY,
        PolicyKind.B_IG,
        PolicyKind.B_RIG,
        PolicyKind.CL_TAV_MINIMAX,
        PolicyKind.CL_TAV_UR_IG,
        PolicyKind.CL_TAV_UR,
    )

    # 1. Primary fair full 25-hypothesis priors (NO masking of the 8 Dev faults!)
    uniform_25 = tuple(1.0 / len(ALL_HYPOTHESES) for _ in ALL_HYPOTHESES)
    high_norm_25 = build_high_normal_priors(ALL_HYPOTHESES, normal_prob=0.60, active_ids=None)
    skewed_25 = build_skewed_family_priors(ALL_HYPOTHESES, active_ids=None)

    # 2. Optimistic support-aligned 17-hypothesis priors (Dev faults given 1e-12 floor)
    skewed_aligned = build_skewed_family_priors(ALL_HYPOTHESES, active_ids=active_set)
    high_norm_aligned = build_high_normal_priors(ALL_HYPOTHESES, normal_prob=0.60, active_ids=active_set)
    uniform_aligned = tuple(
        (1.0 / len(eval_hyps)) if h in active_set else 1e-12 for h in ALL_HYPOTHESES
    )
    u_sum = sum(uniform_aligned)
    uniform_aligned = tuple(x / u_sum for x in uniform_aligned)

    skewed_eval_w = [SKEWED_FAMILY_WEIGHTS[FAULT_FAMILY_BY_ID[h]] for h in eval_hyps]
    high_norm_eval_w = [0.60 if h == "H00_NORMAL" else 0.40 / len(HELD_OUT_FAULT_IDS) for h in eval_hyps]
    uniform_eval_w = [1.0 for _ in eval_hyps]

    # Identical sampled episode seeds between 25-hypothesis unmasked and 17-hypothesis aligned pairs!
    regimes = (
        ("uniform_25_unmasked", uniform_25, uniform_eval_w, 60000, 25),
        ("high_normal_25_unmasked", high_norm_25, high_norm_eval_w, 62002, 25),
        ("skewed_25_matched", skewed_25, skewed_eval_w, 61001, 25),
        ("skewed_25_misspecified", uniform_25, skewed_eval_w, 61001, 25),
        ("uniform_17_matched", uniform_aligned, uniform_eval_w, 60000, 17),
        ("high_normal_matched", high_norm_aligned, high_norm_eval_w, 62002, 17),
        ("zipf_matched", skewed_aligned, skewed_eval_w, 61001, 17),
        ("zipf_misspecified", uniform_aligned, skewed_eval_w, 61001, 17),
    )

    out_regimes: dict[str, Any] = {}
    for name, planner_priors, true_eval_w, rseed, sup_size in regimes:
        p_cat = RolloutCatalog(
            catalog.hypothesis_ids, planner_priors, catalog.probes, catalog.switch_cost_ms
        )
        specs = _sample_prior_specs(eval_hyps, true_eval_w, n_episodes=n_episodes, seed=rseed)
        arm_costs: dict[str, list[float]] = {}
        arm_metrics: dict[str, Any] = {}
        arm_by_f: dict[str, dict[str, list[float]]] = {}
        for arm in arms:
            c_list, m, by_f = run_episodes(p_cat, arm, specs, prof, planner_seed=rseed)
            arm_costs[arm.value] = c_list
            arm_metrics[arm.value] = m
            arm_by_f[arm.value] = by_f
        ur_c = arm_costs["CL-TAV-UR"]
        ur_m = arm_metrics["CL-TAV-UR"]["mean_ms"]
        gains = {
            k: round(100.0 * (arm_metrics[k]["mean_ms"] - ur_m) / arm_metrics[k]["mean_ms"], 2)
            for k in ("B-FIXED-EARLY", "B-IG", "B-RIG", "CL-TAV-MINIMAX", "CL-TAV-UR-IG")
        }
        a12 = {
            k: _vargha_delaney_a12(ur_c, arm_costs[k])
            for k in ("B-FIXED-EARLY", "B-IG", "B-RIG", "CL-TAV-MINIMAX", "CL-TAV-UR-IG")
        }
        save_lo, save_hi = paired_fault_diff_bootstrap_ci95(
            arm_by_f["B-RIG"], arm_by_f["CL-TAV-UR"], n_boot=1000, seed=rseed
        )
        out_regimes[name] = {
            "n_episodes": n_episodes,
            "planner_support_size": sup_size,
            "support_size": sup_size,
            "dev_faults_masked": sup_size == 17,
            "planner_prior_h0": round(planner_priors[0], 4),
            "metrics": arm_metrics,
            "cltav_ur_gain_pct": gains,
            "paired_saving_vs_brig_ci95_ms": [save_lo, save_hi],
            "vargha_delaney_a12": a12,
        }

    return {
        "profile": prof.pid,
        "eval_hypotheses": list(eval_hyps),
        "skewed_family_weights": dict(SKEWED_FAMILY_WEIGHTS),
        "regimes": out_regimes,
    }


# ---------- Exp-R4: Calibration Noise, Cooldown Scaling, Disruption Sweep & 3-Factor Attribution ----------

def run_exp_r4_sensitivity(
    catalog: RolloutCatalog,
    n_noise_seeds: int = 10,
    noise_fraction: float = 0.30,
    kappa_rec_values: tuple[float, ...] = (0.5, 1.0, 1.5, 2.0),
    kappa_err_values: tuple[float, ...] = (0.0, 0.25, 0.5, 1.0, 1.5),
    episodes_per_fault: int = 25,
) -> dict[str, Any]:
    prof = IMPAIRMENT_PROFILES["P_HELD_JITTER"]
    specs = _uniform_specs(HELD_OUT_FAULT_IDS, episodes_per_fault, base_seed=75000)

    # (a) +/-30% epistemic calibration mismatch across 10 perturbation seeds
    ref_arms = (
        PolicyKind.B_FIXED_EARLY,
        PolicyKind.B_RIG,
        PolicyKind.CL_TAV_MINIMAX,
        PolicyKind.CL_TAV_UR_IG,
        PolicyKind.CL_TAV_UR,
    )
    ref_metrics = {
        arm.value: run_episodes(catalog, arm, specs, prof, planner_seed=75000)[1]
        for arm in ref_arms
    }

    seed_rows: list[dict[str, Any]] = []
    for idx in range(n_noise_seeds):
        nseed = 8100 + idx
        noisy_cat = perturb_catalog(catalog, noise_fraction=noise_fraction, seed=nseed)
        _, m_ur, _ = run_episodes(noisy_cat, PolicyKind.CL_TAV_UR, specs, prof, planner_seed=75000)
        _, m_urig, _ = run_episodes(noisy_cat, PolicyKind.CL_TAV_UR_IG, specs, prof, planner_seed=75000)
        gain_rig = round(
            100.0 * (ref_metrics["B-RIG"]["mean_ms"] - m_ur["mean_ms"]) / ref_metrics["B-RIG"]["mean_ms"], 2
        )
        seed_rows.append(
            {
                "noise_seed": nseed,
                "cltav_ur_mean_ms": m_ur["mean_ms"],
                "cltav_ur_p95_ms": m_ur["p95_ms"],
                "cltav_ur_cvar95_ms": m_ur["cvar95_ms"],
                "cltav_ur_retention": m_ur["retention_rate"],
                "cltav_urig_mean_ms": m_urig["mean_ms"],
                "gain_vs_brig_pct": gain_rig,
            }
        )

    ur_means = [r["cltav_ur_mean_ms"] for r in seed_rows]
    ur_gains = [r["gain_vs_brig_pct"] for r in seed_rows]
    mismatch_summary = {
        "noise_fraction": noise_fraction,
        "n_noise_seeds": n_noise_seeds,
        "episodes_per_fault": episodes_per_fault,
        "reference_unperturbed": ref_metrics,
        "perturbed_cltav_ur_mean_of_means_ms": round(statistics.mean(ur_means), 2),
        "perturbed_cltav_ur_best_ms": round(min(ur_means), 2),
        "perturbed_cltav_ur_worst_ms": round(max(ur_means), 2),
        "degradation_mean_ms": round(statistics.mean(ur_means) - ref_metrics["CL-TAV-UR"]["mean_ms"], 2),
        "degradation_worst_ms": round(max(ur_means) - ref_metrics["CL-TAV-UR"]["mean_ms"], 2),
        "gain_vs_brig_mean_pct": round(statistics.mean(ur_gains), 2),
        "gain_vs_brig_worst_pct": round(min(ur_gains), 2),
        "min_retention": min(r["cltav_ur_retention"] for r in seed_rows),
        "per_seed": seed_rows,
    }

    # (b) Recovery cooldown scaling sweep kappa_rec in {0.5, 1.0, 1.5, 2.0}
    rec_arms = (
        PolicyKind.B_FIXED_EARLY,
        PolicyKind.B_IG,
        PolicyKind.B_RIG,
        PolicyKind.CL_TAV_MINIMAX,
        PolicyKind.CL_TAV_UR_IG,
        PolicyKind.CL_TAV_UR,
    )
    c_bar = statistics.mean(p.cost_ms for p in catalog.probes)
    rec_sweep: list[dict[str, Any]] = []
    for kappa_rec in kappa_rec_values:
        cooldown_ms = round(RECOVER_COOLDOWN_MS * kappa_rec, 2)
        scaled_cat = scale_recovery_catalog(catalog, kappa_rec)
        r_uk_avg = statistics.mean(scaled_cat.switch_cost_ms[int(SessionMode.UNKNOWN)][:3])
        arm_rows: dict[str, Any] = {}
        for arm in rec_arms:
            _, m, _ = run_episodes(
                scaled_cat, arm, specs, prof, recover_cooldown_ms=cooldown_ms, planner_seed=75000
            )
            arm_rows[arm.value] = m
        m_ur = arm_rows["CL-TAV-UR"]["mean_ms"]
        m_rig = arm_rows["B-RIG"]["mean_ms"]
        m_fix = arm_rows["B-FIXED-EARLY"]["mean_ms"]
        m_mm = arm_rows["CL-TAV-MINIMAX"]["mean_ms"]
        rec_sweep.append(
            {
                "kappa_rec": kappa_rec,
                "recover_cooldown_ms": cooldown_ms,
                "cooldown_to_cbar_ratio": round(cooldown_ms / c_bar, 2),
                "reentry_to_cbar_ratio": round(r_uk_avg / c_bar, 2),
                "r_rec_to_cbar_ratio": round(r_uk_avg / c_bar, 2),
                "arms": arm_rows,
                "gain_vs_fixed_pct": round(100.0 * (m_fix - m_ur) / m_fix, 2),
                "gain_vs_rig_pct": round(100.0 * (m_rig - m_ur) / m_rig, 2),
                "gain_vs_minimax_pct": round(100.0 * (m_mm - m_ur) / m_mm, 2),
            }
        )

    # (c) Target session-disruption probability multiplier sweep kappa_err in {0.0, 0.25, 0.5, 1.0, 1.5}
    err_sweep: list[dict[str, Any]] = []
    u18_cat = calibrate_dev_for_condition(
        catalog, declared_u_ms=prof.declared_u_ms, disrupt_scale=1.0, trials_per_pair=40, seed=101
    )
    for kappa_err in kappa_err_values:
        dev_err_cat = (
            u18_cat
            if abs(kappa_err - 1.0) <= 1e-12
            else calibrate_dev_for_condition(
                catalog, declared_u_ms=prof.declared_u_ms, disrupt_scale=kappa_err, trials_per_pair=40, seed=101
            )
        )
        arm_rows_e: dict[str, Any] = {}
        for label, kind, use_cat in (
            ("B-FIXED-EARLY", PolicyKind.B_FIXED_EARLY, catalog),
            ("B-RIG", PolicyKind.B_RIG, catalog),
            ("CL-TAV-MINIMAX", PolicyKind.CL_TAV_MINIMAX, catalog),
            ("CL-TAV-UR-IG-FROZEN", PolicyKind.CL_TAV_UR_IG, catalog),
            ("CL-TAV-UR-FROZEN", PolicyKind.CL_TAV_UR, catalog),
            ("CL-TAV-UR-IG", PolicyKind.CL_TAV_UR_IG, dev_err_cat),
            ("CL-TAV-UR", PolicyKind.CL_TAV_UR, dev_err_cat),
        ):
            _, m, _ = run_episodes(
                use_cat, kind, specs, prof, disrupt_scale=kappa_err, planner_seed=75000
            )
            arm_rows_e[label] = {
                "mean_ms": m["mean_ms"],
                "cvar95_ms": m["cvar95_ms"],
                "fault_cluster_ci95_ms": m["fault_cluster_ci95_ms"],
                "mean_recovers": m["mean_recovers"],
                "retention_rate": m["retention_rate"],
                "isolation_rate": m["isolation_rate"],
            }
        m_ur_e = arm_rows_e["CL-TAV-UR"]["mean_ms"]
        m_frz_e = arm_rows_e["CL-TAV-UR-FROZEN"]["mean_ms"]
        m_rig_e = arm_rows_e["B-RIG"]["mean_ms"]
        err_sweep.append(
            {
                "kappa_err": kappa_err,
                "arms": arm_rows_e,
                "gain_vs_rig_pct": round(100.0 * (m_rig_e - m_ur_e) / m_rig_e, 2),
                "frozen_gain_vs_rig_pct": round(100.0 * (m_rig_e - m_frz_e) / m_rig_e, 2),
                "u_matching_incremental_gain_pct": round(100.0 * (m_frz_e - m_ur_e) / m_frz_e, 2),
            }
        )

    # (d) Explicit 3-factor attribution on P_HELD_JITTER (Cost Model x Rollout x U-Matched Calibration)
    nom_row = next(r for r in err_sweep if abs(r["kappa_err"] - 1.0) <= 1e-12)
    three_factor = {
        "n_episodes": len(specs),
        "profile": prof.pid,
        "b_rig_nominal_ms": nom_row["arms"]["B-RIG"]["mean_ms"],
        "urig_frozen_ms": nom_row["arms"]["CL-TAV-UR-IG-FROZEN"]["mean_ms"],
        "ur_frozen_ms": nom_row["arms"]["CL-TAV-UR-FROZEN"]["mean_ms"],
        "urig_u_matched_ms": nom_row["arms"]["CL-TAV-UR-IG"]["mean_ms"],
        "ur_u_matched_ms": nom_row["arms"]["CL-TAV-UR"]["mean_ms"],
        "resolved_cost_gain_pct": round(
            100.0 * (nom_row["arms"]["B-RIG"]["mean_ms"] - nom_row["arms"]["CL-TAV-UR-IG-FROZEN"]["mean_ms"])
            / nom_row["arms"]["B-RIG"]["mean_ms"], 2
        ),
        "rollout_frozen_incremental_gain_pct": round(
            100.0 * (nom_row["arms"]["CL-TAV-UR-IG-FROZEN"]["mean_ms"] - nom_row["arms"]["CL-TAV-UR-FROZEN"]["mean_ms"])
            / nom_row["arms"]["CL-TAV-UR-IG-FROZEN"]["mean_ms"], 2
        ),
        "u_matched_calibration_incremental_gain_pct": nom_row["u_matching_incremental_gain_pct"],
        "total_gain_vs_brig_pct": nom_row["gain_vs_rig_pct"],
    }

    return {
        "profile": prof.pid,
        "mean_nominal_probe_cost_ms": round(c_bar, 3),
        "calibration_mismatch_pm30": mismatch_summary,
        "recovery_cost_sensitivity": rec_sweep,
        "disruption_rate_sensitivity": err_sweep,
        "three_factor_attribution_jitter": three_factor,
    }


# ---------- Exp-R5: Initial-State & Mid-Session Divergence with Mode-Transition Matrix ----------

def run_exp_r5_initial_state_divergence(
    catalog: RolloutCatalog,
    episodes_per_fault: int = 30,
) -> dict[str, Any]:
    """Test mechanism vs. initial-state boundary of B-IG vs B-RIG and UR vs UR-SWITCH."""
    prof = IMPAIRMENT_PROFILES["P_HELD_JITTER"]

    # 1. Static state-space divergence audit across 500 random subsets x 3 modes = 1500 states
    rng_audit = random.Random(42)
    n_subsets = 0
    n_states = 0
    ig_rig_diff = 0
    ur_switch_diff = 0
    ig_memo: dict[tuple[int, int], float] = {}
    ur_memo: dict[tuple[int, int], float] = {}
    for _ in range(500):
        k = rng_audit.randint(2, 15)
        bits = rng_audit.sample(range(catalog.n_hypotheses), k)
        hm = sum(1 << b for b in bits)
        if not distinguishing_probes(catalog, hm):
            continue
        n_subsets += 1
        for m_int in range(3):
            m = SessionMode(m_int)
            n_states += 1
            if select_ig_probe(catalog, hm, m).tid != select_rig_probe(catalog, hm, m, ig_memo).tid:
                ig_rig_diff += 1
            p_m = select_cltav_ur_probe(catalog, hm, m, ur_memo)
            p_u = select_cltav_ur_probe(catalog, hm, SessionMode.UNKNOWN, ur_memo)
            if p_m.tid != p_u.tid:
                ur_switch_diff += 1

    # 2. Trajectory simulation across 3 initial-condition regimes
    arms = (
        PolicyKind.B_IG,
        PolicyKind.B_RIG,
        PolicyKind.CL_TAV_UR_IG,
        PolicyKind.CL_TAV_UR,
        PolicyKind.CL_TAV_UR_SWITCH,
    )
    held_indices = [catalog.hypothesis_ids.index(f) for f in HELD_OUT_FAULT_IDS]

    def _sim_regime(init_modes: tuple[SessionMode, ...], subset_size: int | None, rseed: int) -> dict[str, Any]:
        rng = random.Random(rseed)
        cases: list[tuple[str, int, SessionMode, int]] = []
        for f_idx, h_idx in enumerate(held_indices):
            fid = catalog.hypothesis_ids[h_idx]
            for ep in range(episodes_per_fault):
                l0 = init_modes[(f_idx + ep) % len(init_modes)]
                if subset_size is None:
                    h0 = catalog.full_mask
                else:
                    others = rng.sample(
                        [j for j in range(catalog.n_hypotheses) if j != h_idx], subset_size - 1
                    )
                    h0 = (1 << h_idx) | sum(1 << j for j in others)
                cases.append((fid, h0, l0, rseed + f_idx * 1009 + ep * 19))

        out_arms: dict[str, Any] = {}
        arm_by_fault: dict[str, dict[str, list[float]]] = {}
        for arm in arms:
            planner = RolloutPlanner(catalog, arm, seed=rseed)
            costs: list[float] = []
            by_f: dict[str, list[float]] = {}
            steps_l, inc_l, err_l, rec_l = [], [], [], []
            retained = isolated = cap_c = sstop_c = post_err_switches = 0
            episodes_with_switch = 0
            mode_transitions: dict[str, int] = {}
            to_conservative = 0
            to_tight = 0

            for fid, h0, l0, s in cases:
                core = Arinc615aTargetCore(fid, seed=s)
                core.state = l0.name
                chan = ImpairmentChannel(prof, seed=s + 33331)
                hm, mode = h0, l0
                active_p: CalibratedProbe | None = None
                fcur = 0
                prev_err_p: CalibratedProbe | None = None
                ep_ms = 0.0
                st_c = in_c = er_c = rc_c = ep_sw = 0

                for _ in range(EPISODE_STEP_CAP):
                    if hm.bit_count() <= 1:
                        break
                    if active_p is None:
                        active_p, fcur = planner.select(hm, mode, fcur)
                        if prev_err_p is not None and active_p.tid != prev_err_p.tid:
                            post_err_switches += 1
                            ep_sw += 1
                            t_key = f"{MODE_SHORT_NAME[prev_err_p.mode]}->{MODE_SHORT_NAME[active_p.mode]}"
                            mode_transitions[t_key] = mode_transitions.get(t_key, 0) + 1
                            if PROBE_BY_TID[active_p.tid].style == "CONSERVATIVE":
                                to_conservative += 1
                            else:
                                to_tight += 1
                        prev_err_p = None
                    pdef = PROBE_BY_TID[active_p.tid]
                    v, mode, step_ms, did_rec = _virtual_execute_probe_param(
                        core, chan, mode, pdef, declared_u_ms=prof.declared_u_ms
                    )
                    ep_ms += step_ms
                    st_c += 1
                    if did_rec:
                        rc_c += 1
                    if v == "ERROR":
                        er_c += 1
                        if not planner.repeat_on_error:
                            prev_err_p = active_p
                            active_p = None
                    elif v == "INCONCLUSIVE":
                        in_c += 1
                    else:
                        hm = (hm & active_p.detect_mask) if v == "FAIL" else (hm & ~active_p.detect_mask)
                        active_p = None

                if ep_sw > 0:
                    episodes_with_switch += 1
                if hm.bit_count() > 1:
                    cap_c += 1
                elif hm.bit_count() == 1:
                    sstop_c += 1
                final_cands = tuple(
                    catalog.hypothesis_ids[i] for i in range(catalog.n_hypotheses) if (hm >> i) & 1
                )
                ov = IndependentOracle.evaluate_episode(fid, final_cands, ep_ms)
                costs.append(ep_ms)
                by_f.setdefault(fid, []).append(ep_ms)
                steps_l.append(st_c)
                inc_l.append(in_c)
                err_l.append(er_c)
                rec_l.append(rc_c)
                if ov.true_fault_retained:
                    retained += 1
                if ov.exact_isolated:
                    isolated += 1

            m = summarize_costs(
                costs, steps_l, inc_l, err_l, rec_l, retained, isolated,
                unresolved_cap=cap_c, online_singleton_stop=sstop_c, by_fault=by_f, seed=rseed,
            )
            m["post_error_probe_switches"] = post_err_switches
            m["episodes_with_post_error_switch"] = episodes_with_switch
            if arm == PolicyKind.CL_TAV_UR_SWITCH:
                m["switch_mode_transitions"] = dict(sorted(mode_transitions.items()))
                m["switch_to_conservative_count"] = to_conservative
                m["switch_to_tight_count"] = to_tight
            out_arms[arm.value] = m
            arm_by_fault[arm.value] = by_f

        def _pair_stat(other_name: str, ref_name: str) -> dict[str, Any]:
            fids = sorted(arm_by_fault[ref_name].keys())
            r_means = [statistics.mean(arm_by_fault[ref_name][f]) for f in fids]
            o_means = [statistics.mean(arm_by_fault[other_name][f]) for f in fids]
            lo, hi = paired_fault_diff_bootstrap_ci95(
                arm_by_fault[other_name], arm_by_fault[ref_name], n_boot=1000, seed=rseed + 3
            )
            return {
                "mean_diff_ms": round(out_arms[other_name]["mean_ms"] - out_arms[ref_name]["mean_ms"], 2),
                "cluster_ci95_diff_ms": [lo, hi],
                "fault_wilcoxon_p": round(_wilcoxon_signed_rank_p(r_means, o_means), 6),
                "faults_ref_faster": sum(1 for rm, om in zip(r_means, o_means) if rm < om),
                "faults_tied": sum(1 for rm, om in zip(r_means, o_means) if abs(rm - om) <= 1e-9),
            }

        out_arms["paired_comparisons"] = {
            "ur_minus_switch": _pair_stat("CL-TAV-UR", "CL-TAV-UR-SWITCH"),
            "big_minus_brig": _pair_stat("B-IG", "B-RIG"),
        }
        return out_arms

    cold = _sim_regime((SessionMode.IDLE,), None, 91000)
    mid = _sim_regime((SessionMode.INFO_READY, SessionMode.UPLOAD_ACTIVE), None, 92000)
    alarm8 = _sim_regime(
        (SessionMode.IDLE, SessionMode.INFO_READY, SessionMode.UPLOAD_ACTIVE), 8, 93000
    )

    return {
        "profile": prof.pid,
        "episodes_per_regime": len(HELD_OUT_FAULT_IDS) * episodes_per_fault,
        "passive_alarm_note": "Constructive 8-candidate ambiguity group containing true fault plus 7 random distractors",
        "state_space_audit": {
            "n_subsets_sampled": n_subsets,
            "n_states_evaluated": n_states,
            "b_ig_vs_b_rig_diff_count": ig_rig_diff,
            "b_ig_vs_b_rig_diff_pct": round(100.0 * ig_rig_diff / max(1, n_states), 2),
            "ur_mode_vs_unknown_diff_count": ur_switch_diff,
            "ur_mode_vs_unknown_diff_pct": round(100.0 * ur_switch_diff / max(1, n_states), 2),
        },
        "regimes": {
            "cold_idle_full": cold,
            "mid_session_full": mid,
            "passive_alarm_k8": alarm8,
        },
    }


# ---------- Exp-R6: High-Power Randomized-Block 3-Process Physical UDP Loopback ----------

def run_exp_r6_randomized_loopback(
    catalog: RolloutCatalog,
    repeats: int = 5,
    time_scale: float = 0.5,
) -> dict[str, Any]:
    """Run randomized-block 3-process UDP loopback over all 16 unseen Held-Out faults.

    Within each ``(repeat_block, fault_id)`` block, policy execution order is randomly
    permuted using a deterministic seed to eliminate order confounding while preserving
    exact per-block seed pairing across ``B-FIXED-EARLY``, ``B-RIG``, and ``CL-TAV-UR``.
    """
    profile = IMPAIRMENT_PROFILES["P_HELD_JITTER"]
    arms = (PolicyKind.B_FIXED_EARLY, PolicyKind.B_RIG, PolicyKind.CL_TAV_UR)
    step_cap = 120
    episodes: list[dict[str, Any]] = []
    by_arm: dict[str, list[dict[str, Any]]] = {a.value: [] for a in arms}
    slot_walls: dict[int, list[float]] = {0: [], 1: [], 2: []}
    slot_counts: dict[str, list[int]] = {a.value: [0, 0, 0] for a in arms}

    for r in range(repeats):
        for idx, fid in enumerate(HELD_OUT_FAULT_IDS):
            base_seed = 88000 + r * 200 + idx
            block_rng = random.Random(base_seed + 77)
            perm = list(arms)
            block_rng.shuffle(perm)
            block_rows: dict[str, dict[str, Any]] = {}
            for slot_idx, arm in enumerate(perm):
                ep = run_track1_episode_real_udp(
                    catalog, arm, fid, profile, seed=base_seed, time_scale=time_scale
                )
                ep["repeat_block"] = r
                ep["execution_slot"] = slot_idx
                episodes.append(ep)
                block_rows[arm.value] = ep
                slot_walls[slot_idx].append(float(ep["wall_clock_ms"]))
                slot_counts[arm.value][slot_idx] += 1
            # Store in canonical block alignment across arms for exact paired comparison
            for arm in arms:
                by_arm[arm.value].append(block_rows[arm.value])

    summary: dict[str, Any] = {}
    arm_by_fault: dict[str, dict[str, list[float]]] = {}
    for arm in arms:
        a = arm.value
        rows = by_arm[a]
        n = len(rows)
        walls = [float(x["wall_clock_ms"]) for x in rows]
        by_f: dict[str, list[float]] = {}
        for x in rows:
            by_f.setdefault(str(x["fault_id"]), []).append(float(x["wall_clock_ms"]))
        arm_by_fault[a] = by_f
        clo, chi = fault_cluster_bootstrap_ci95(by_f, n_boot=1000, seed=606)
        iso_cnt = sum(1 for x in rows if x["isolated"])
        ret_cnt = sum(1 for x in rows if x["retained"])
        cap_cnt = sum(1 for x in rows if not x["isolated"] and int(x["steps"]) >= step_cap)
        sstop_cnt = n - cap_cnt
        tot_steps = sum(int(x["steps"]) for x in rows)
        tot_inc = sum(int(x["inconclusive"]) for x in rows)
        tot_rec = sum(int(x["recovers"]) for x in rows)
        summary[a] = {
            "n_episodes": n,
            "n_faults": len(by_f),
            "mean_wall_clock_ms": round(statistics.mean(walls), 2),
            "scaled_nominal_equiv_mean_ms": round(statistics.mean(walls) / max(1e-6, time_scale), 2),
            "median_wall_clock_ms": round(statistics.median(walls), 2),
            "cvar95_wall_clock_ms": round(empirical_cvar(walls, 0.95), 2),
            "iqr_wall_clock_ms": round(
                _percentile(sorted(walls), 0.75) - _percentile(sorted(walls), 0.25), 2
            ),
            "fault_cluster_ci95_ms": [clo, chi],
            "online_singleton_stop_count": sstop_cnt,
            "retained_count": ret_cnt,
            "retention_rate": round(ret_cnt / n, 6),
            "isolated_count": iso_cnt,
            "isolation_rate": round(iso_cnt / n, 6),
            "cap_unresolved_count": cap_cnt,
            "misdiagnosis_count": sum(1 for x in rows if x["misdiagnosed"]),
            "total_steps": tot_steps,
            "total_inc": tot_inc,
            "inc_step_pct": round(100.0 * tot_inc / max(1, tot_steps), 2),
            "total_recovers": tot_rec,
            "mean_steps": round(tot_steps / n, 2),
            "mean_inc": round(tot_inc / n, 2),
            "mean_errors": round(statistics.mean(float(x["errors"]) for x in rows), 2),
            "mean_recovers": round(tot_rec / n, 2),
            "mean_wire_packets": round(statistics.mean(float(x["wire_packets"]) for x in rows), 2),
            "execution_slot_counts": slot_counts[a],
        }

    def _paired_loopback(other_name: str) -> dict[str, Any]:
        o_rows = by_arm[other_name]
        u_rows = by_arm["CL-TAV-UR"]
        ep_wins = sum(1 for u, o in zip(u_rows, o_rows) if float(u["wall_clock_ms"]) < float(o["wall_clock_ms"]))
        ep_losses = sum(1 for u, o in zip(u_rows, o_rows) if float(u["wall_clock_ms"]) > float(o["wall_clock_ms"]))
        fids = list(HELD_OUT_FAULT_IDS)
        u_fmeans = [statistics.mean(arm_by_fault["CL-TAV-UR"][f]) for f in fids]
        o_fmeans = [statistics.mean(arm_by_fault[other_name][f]) for f in fids]
        f_wins = sum(1 for um, om in zip(u_fmeans, o_fmeans) if um < om)
        f_ties = sum(1 for um, om in zip(u_fmeans, o_fmeans) if abs(um - om) <= 1e-9)
        lo, hi = paired_fault_diff_bootstrap_ci95(
            arm_by_fault[other_name], arm_by_fault["CL-TAV-UR"], n_boot=1000, seed=606
        )
        m_o = summary[other_name]["mean_wall_clock_ms"]
        m_u = summary["CL-TAV-UR"]["mean_wall_clock_ms"]
        return {
            "mean_saving_ms": round(m_o - m_u, 2),
            "gain_pct": round(100.0 * (m_o - m_u) / m_o, 2),
            "cluster_ci95_saving_ms": [lo, hi],
            "fault_wilcoxon_p": round(_wilcoxon_signed_rank_p(u_fmeans, o_fmeans), 6),
            "faults_ur_faster": f_wins,
            "faults_tied": f_ties,
            "episode_ur_faster": ep_wins,
            "episode_ur_slower": ep_losses,
            "episode_sign_test_p": exact_two_sided_sign_test_p(ep_wins, ep_losses),
        }

    paired_rig = _paired_loopback("B-RIG")
    paired_fix = _paired_loopback("B-FIXED-EARLY")
    raw_p = {"B-RIG": paired_rig["fault_wilcoxon_p"], "B-FIXED-EARLY": paired_fix["fault_wilcoxon_p"]}
    holm_p = _holm_bonferroni(raw_p)
    paired_rig["fault_wilcoxon_holm_p"] = round(holm_p["B-RIG"], 6)
    paired_fix["fault_wilcoxon_holm_p"] = round(holm_p["B-FIXED-EARLY"], 6)

    fault_cluster_means = {
        a: {f: round(statistics.mean(arm_by_fault[a][f]), 2) for f in HELD_OUT_FAULT_IDS}
        for a in ("B-FIXED-EARLY", "B-RIG", "CL-TAV-UR")
    }

    return {
        "profile": profile.pid,
        "faults": list(HELD_OUT_FAULT_IDS),
        "n_faults": len(HELD_OUT_FAULT_IDS),
        "repeats": repeats,
        "time_scale": time_scale,
        "step_cap": step_cap,
        "design": "Randomized-block permuted arm order within each (repeat, fault) block over 3 OS processes",
        "summary": summary,
        "paired_inference": {
            "B-RIG": paired_rig,
            "B-FIXED-EARLY": paired_fix,
        },
        "slot_order_audit_mean_ms": {
            f"slot_{k}": round(statistics.mean(v), 2) if v else 0.0 for k, v in slot_walls.items()
        },
        "fault_cluster_means_ms": fault_cluster_means,
        "episodes": episodes,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run CR-2026-037 (rev 3) RESS evaluation & audit suite")
    parser.add_argument(
        "--calibration",
        default="artifacts/evidence/cltav_stage3/dev_calibration.json",
    )
    parser.add_argument(
        "--track1-proxy",
        default="artifacts/evidence/cltav_stage3/track1_wallclock_results.json",
    )
    parser.add_argument(
        "--track1-netem",
        default="artifacts/evidence/cltav_stage3/track1_netem_crosscheck.json",
    )
    parser.add_argument(
        "--output",
        default="artifacts/evidence/cltav_stage3/ress_extension_results.json",
    )
    parser.add_argument("--r1-episodes", type=int, default=40)
    parser.add_argument("--r2-episodes", type=int, default=30)
    parser.add_argument("--r3-episodes", type=int, default=800)
    parser.add_argument("--r4-episodes", type=int, default=25)
    parser.add_argument("--r5-episodes", type=int, default=30)
    parser.add_argument("--r6-repeats", type=int, default=5)
    parser.add_argument("--r6-time-scale", type=float, default=0.5)
    args = parser.parse_args()

    cal_path = ROOT / args.calibration
    out_path = ROOT / args.output
    catalog, _, cal_hash = verify_and_load_calibration(cal_path)
    print(f"[Verified] Loaded frozen Dev calibration -> sha256_body={cal_hash[:16]}...")

    cal_audit = audit_calibration_and_probes(catalog)
    t1_audit = audit_track1_ledgers(ROOT / args.track1_proxy, ROOT / args.track1_netem)
    dev_audit = audit_dev_u_stratification(catalog)
    print(
        f"[Audit] Frozen min_s={cal_audit['frozen_dev_calibration']['min_s_prob']:.4f} "
        f"({cal_audit['frozen_dev_calibration']['min_s_probe']}); "
        f"hub gaps: INFO={cal_audit['hub_reset_additivity_audit']['gap_info_ms']}ms, "
        f"UPL={cal_audit['hub_reset_additivity_audit']['gap_upl_ms']}ms"
    )
    print(
        f"[Audit] Track 1 Proxy isolated: FIXED={t1_audit['proxy_loopback']['B-FIXED-EARLY']['isolated_count']}/20, "
        f"B-RIG={t1_audit['proxy_loopback']['B-RIG']['isolated_count']}/20, "
        f"UR={t1_audit['proxy_loopback']['CL-TAV-UR']['isolated_count']}/20; "
        f"Netem INC share: UR={t1_audit['kernel_netem']['CL-TAV-UR']['inc_step_pct']:.1f}%"
    )

    exp_r1 = run_exp_r1_tail_risk(catalog, episodes_per_fault=args.r1_episodes)
    ta = exp_r1["trajectory_and_hub_audit"]
    print(
        f"[Exp-R1] Complete | B-IG==B-RIG: {ta['b_ig_vs_b_rig_identical_episodes']}/{ta['total_pooled_episodes']} "
        f"({ta['b_ig_total_decisions']} decs) | UR==SWITCH: {ta['ur_vs_switch_identical_episodes']}/{ta['total_pooled_episodes']} "
        f"({ta['ur_total_error_events']} errs, min_keep_margin={ta['min_post_error_keep_margin_ms']}ms)"
    )

    exp_r2 = run_exp_r2_pareto(catalog, episodes_per_fault=args.r2_episodes)
    print("[Exp-R2] U-conditioned Dev-calibrated frontier complete")
    for row in exp_r2["frontier"]:
        u_arm = row["arms"]["CL-TAV-UR"]
        r_arm = row["arms"]["B-RIG"]
        print(
            f"         kappa={row['kappa_u']:>4.2f} (U={row['declared_u_ms']:>4.1f}ms, min_s={row['dev_calibration_min_s']:.4f}) | "
            f"UR: mean={u_arm['mean_ms']:>6.1f}, iso={u_arm['isolated_count']}/480, mis={u_arm['misdiagnosis_count']:>2d} | "
            f"B-RIG: iso={r_arm['isolated_count']}/480, mis={r_arm['misdiagnosis_count']:>2d}"
        )

    exp_r3 = run_exp_r3_priors(catalog, n_episodes=args.r3_episodes)
    print("[Exp-R3] Full 25-hypothesis unmasked & 17-hypothesis reference priors complete")
    for rname, block in exp_r3["regimes"].items():
        mu = block["metrics"]["CL-TAV-UR"]["mean_ms"]
        mr = block["metrics"]["B-RIG"]["mean_ms"]
        print(
            f"         {rname:<24} (sup={block['planner_support_size']}): "
            f"UR={mu:>6.1f} vs B-RIG={mr:>6.1f} ({block['cltav_ur_gain_pct']['B-RIG']:+.2f}%)"
        )

    exp_r4 = run_exp_r4_sensitivity(catalog, episodes_per_fault=args.r4_episodes)
    tf = exp_r4["three_factor_attribution_jitter"]
    print(
        f"[Exp-R4] 3-Factor on Jitter: B-RIG={tf['b_rig_nominal_ms']} -> UR-IG(Frz)={tf['urig_frozen_ms']} "
        f"-> UR(Frz)={tf['ur_frozen_ms']} -> UR(U-match)={tf['ur_u_matched_ms']}"
    )

    exp_r5 = run_exp_r5_initial_state_divergence(catalog, episodes_per_fault=args.r5_episodes)
    mid_sw = exp_r5["regimes"]["mid_session_full"]["CL-TAV-UR-SWITCH"]
    print(
        f"[Exp-R5] Mid-session switches={mid_sw['post_error_probe_switches']} "
        f"(eps={mid_sw['episodes_with_post_error_switch']}), modes={mid_sw['switch_mode_transitions']}"
    )

    exp_r6 = run_exp_r6_randomized_loopback(
        catalog, repeats=args.r6_repeats, time_scale=args.r6_time_scale
    )
    s6_ur = exp_r6["summary"]["CL-TAV-UR"]
    s6_rg = exp_r6["summary"]["B-RIG"]
    s6_fx = exp_r6["summary"]["B-FIXED-EARLY"]
    p6_rg = exp_r6["paired_inference"]["B-RIG"]
    print(
        f"[Exp-R6] Randomized 3-Process UDP Loopback (n={s6_ur['n_episodes']}/arm): "
        f"UR={s6_ur['mean_wall_clock_ms']}ms ({s6_ur['isolated_count']}/{s6_ur['n_episodes']}) vs "
        f"B-RIG={s6_rg['mean_wall_clock_ms']}ms ({s6_rg['isolated_count']}/{s6_rg['n_episodes']}) vs "
        f"FIXED={s6_fx['mean_wall_clock_ms']}ms ({s6_fx['isolated_count']}/{s6_fx['n_episodes']}) | "
        f"gain={p6_rg['gain_pct']:+.2f}%, Holm p={p6_rg['fault_wilcoxon_holm_p']:.6f}, "
        f"ep wins={p6_rg['episode_ur_faster']}/{s6_ur['n_episodes']} (sign p={p6_rg['episode_sign_test_p']:.6f})"
    )

    payload: dict[str, Any] = {
        "schema_version": "3.0",
        "change_request": "CR-2026-037",
        "calibration_path": args.calibration,
        "calibration_sha256_body": cal_hash,
        "calibration_and_probe_audit": cal_audit,
        "track1_full_denominator_audit": t1_audit,
        "dev_u_stratification_audit": dev_audit,
        "exp_r1_tail_risk": exp_r1,
        "exp_r2_pareto_frontier": exp_r2,
        "exp_r3_heterogeneous_priors": exp_r3,
        "exp_r4_sensitivity": exp_r4,
        "exp_r5_initial_state_divergence": exp_r5,
        "exp_r6_randomized_loopback": exp_r6,
    }
    digest = _write_json_with_hash(out_path, payload)
    print(f"[Saved] {args.output} -> sha256_body={digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
