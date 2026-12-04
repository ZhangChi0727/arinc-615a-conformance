"""Unit tests for CL-TAV-UR uncertainty- and recovery-aware rollout (CR-2026-036)."""

from __future__ import annotations

import pytest

from cltav.rollout import (
    CalibratedProbe,
    PolicyKind,
    RolloutCatalog,
    RolloutPlanner,
    SessionMode,
    exact_policy_expected_cost,
    exact_step_cost,
    select_cltav_ur_probe,
    select_rig_probe,
    solve_exact_bellman_dp,
)


def _sample_catalog(zero_uncertainty: bool = False) -> RolloutCatalog:
    hyps = tuple(f"H{i}" for i in range(6))
    priors = tuple(1.0 / len(hyps) for _ in hyps)
    switch = (
        (0.0, 18.0, 46.0, 0.0),
        (10.0, 0.0, 28.0, 0.0),
        (10.0, 10.0, 0.0, 0.0),
        (160.0, 178.0, 206.0, 0.0),
    )
    pi_hi = 0.0 if zero_uncertainty else 0.35
    pe_hi = 0.0 if zero_uncertainty else 0.25
    pe_lo = 0.0 if zero_uncertainty else 0.08
    probes = (
        # Aggressive tight/disruptive composite probes (high naive IG)
        CalibratedProbe("T_AGG_1", SessionMode.UPLOAD_ACTIVE, 0b001110, 15.0, pi_hi, pi_hi, pe_lo, pe_hi),
        CalibratedProbe("T_AGG_2", SessionMode.UPLOAD_ACTIVE, 0b110010, 15.0, pi_hi, pi_hi, pe_lo, pe_hi),
        CalibratedProbe("T_AGG_3", SessionMode.INFO_READY, 0b101010, 14.0, pi_hi, pi_hi, pe_lo, pe_hi),
        # Conservative safe probes (slightly higher base cost, zero disruption)
        CalibratedProbe("T_SAFE_1", SessionMode.IDLE, 0b000010, 22.0, 0.02 if not zero_uncertainty else 0.0, 0.02 if not zero_uncertainty else 0.0, 0.0, 0.0),
        CalibratedProbe("T_SAFE_2", SessionMode.INFO_READY, 0b001100, 24.0, 0.02 if not zero_uncertainty else 0.0, 0.02 if not zero_uncertainty else 0.0, 0.0, 0.0),
        CalibratedProbe("T_SAFE_3", SessionMode.INFO_READY, 0b000100, 24.0, 0.02 if not zero_uncertainty else 0.0, 0.02 if not zero_uncertainty else 0.0, 0.0, 0.0),
        CalibratedProbe("T_SAFE_4", SessionMode.UPLOAD_ACTIVE, 0b110000, 26.0, 0.03 if not zero_uncertainty else 0.0, 0.03 if not zero_uncertainty else 0.0, 0.0, 0.0),
        CalibratedProbe("T_SAFE_5", SessionMode.UPLOAD_ACTIVE, 0b100000, 26.0, 0.03 if not zero_uncertainty else 0.0, 0.03 if not zero_uncertainty else 0.0, 0.0, 0.0),
    )
    return RolloutCatalog(hyps, priors, probes, switch)


def test_exact_reduction_to_ruan2004_under_zero_uncertainty() -> None:
    cat = _sample_catalog(zero_uncertainty=True)
    cost_ig = exact_policy_expected_cost(cat, PolicyKind.B_IG)
    cost_ur_ig = exact_policy_expected_cost(cat, PolicyKind.CL_TAV_UR_IG)
    cost_rig = exact_policy_expected_cost(cat, PolicyKind.B_RIG)
    cost_ur = exact_policy_expected_cost(cat, PolicyKind.CL_TAV_UR)
    assert cost_ur_ig == pytest.approx(cost_ig, abs=1e-9)
    assert cost_ur == pytest.approx(cost_rig, abs=1e-9)
    assert select_cltav_ur_probe(cat, cat.full_mask, SessionMode.IDLE).tid == select_rig_probe(
        cat, cat.full_mask, SessionMode.IDLE
    ).tid


def test_jensen_free_step_cost_strictly_exceeds_mean_field_under_heterogeneous_risk() -> None:
    cat = _sample_catalog(zero_uncertainty=False)
    p = cat.probes[0]  # T_AGG_1: p_err_pass=0.08, p_err_fail=0.25
    exact = exact_step_cost(cat, cat.full_mask, SessionMode.UPLOAD_ACTIVE, p)
    # Naive mean-field average over 6 hypotheses (3 fail, 3 pass)
    pe_avg = 0.5 * (p.p_err_pass + p.p_err_fail)
    pi_avg = (1.0 - pe_avg) * p.p_inc_pass
    naive = (p.cost_ms + pe_avg * cat.switch_cost_ms[int(SessionMode.UNKNOWN)][int(p.mode)]) / (
        1.0 - pe_avg - pi_avg
    )
    assert exact > naive


def test_sequential_improvement_and_bellman_lower_bound() -> None:
    cat = _sample_catalog(zero_uncertainty=False)
    v_opt, pi_opt = solve_exact_bellman_dp(cat)
    lb = v_opt[(cat.full_mask, int(SessionMode.IDLE))]
    c_opt = exact_policy_expected_cost(cat, PolicyKind.B_OPTIMAL, dp_policy=pi_opt)
    c_ur = exact_policy_expected_cost(cat, PolicyKind.CL_TAV_UR)
    c_urig = exact_policy_expected_cost(cat, PolicyKind.CL_TAV_UR_IG)
    c_rig = exact_policy_expected_cost(cat, PolicyKind.B_RIG)
    assert c_opt == pytest.approx(lb, abs=1e-9)
    assert c_opt <= c_ur + 1e-9
    assert c_ur <= c_urig + 1e-9
    assert c_ur < c_rig


def test_switch_policy_flag_and_zero_leakage_probe_contract() -> None:
    cat = _sample_catalog(zero_uncertainty=False)
    ur_planner = RolloutPlanner(cat, PolicyKind.CL_TAV_UR)
    sw_planner = RolloutPlanner(cat, PolicyKind.CL_TAV_UR_SWITCH)
    assert ur_planner.repeat_on_error is True
    assert sw_planner.repeat_on_error is False
    # Probe parameters depend strictly on binary triggered flag, never fault ID
    probe = cat.probes[0]
    assert not hasattr(probe, "fault_risks")
    assert probe.p_err(False) != probe.p_err(True)
