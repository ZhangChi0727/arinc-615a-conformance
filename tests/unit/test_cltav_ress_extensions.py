"""Unit tests for CR-2026-037 (rev 3) RESS reliability-engineering extensions."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import run_cltav_ress_extensions as ress  # noqa: E402
from a615a_sim.arinc615a.catalog import (  # noqa: E402
    ALL_HYPOTHESES,
    DEV_FAULT_IDS,
    HELD_OUT_FAULT_IDS,
    IMPAIRMENT_PROFILES,
)
from cltav.rollout import PolicyKind, SessionMode  # noqa: E402


CAL_PATH = ROOT / "artifacts/evidence/cltav_stage3/dev_calibration.json"


def test_frozen_calibration_hash_verification_and_zero_leakage(tmp_path: Path) -> None:
    catalog, body, digest = ress.verify_and_load_calibration(CAL_PATH)
    assert len(digest) == 64
    assert catalog.n_hypotheses == len(ALL_HYPOTHESES)
    assert set(body["calibration_faults"]).isdisjoint(set(HELD_OUT_FAULT_IDS))

    tampered = json.loads(CAL_PATH.read_text(encoding="utf-8"))
    tampered["probes"][0]["cost_ms"] += 1.0
    bad_path = tmp_path / "tampered.json"
    bad_path.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
    with pytest.raises(ValueError, match="sha256_body mismatch"):
        ress.verify_and_load_calibration(bad_path)

    leaked = json.loads(CAL_PATH.read_text(encoding="utf-8"))
    leaked.pop("sha256_body")
    leaked["calibration_faults"].append(HELD_OUT_FAULT_IDS[0])
    leak_path = tmp_path / "leaked.json"
    ress._write_json_with_hash(leak_path, leaked)
    with pytest.raises(ValueError, match="Held-Out leakage"):
        ress.verify_and_load_calibration(leak_path)


def test_calibration_audit_exact_min_s_cost_ranges_and_hub_additivity() -> None:
    catalog, _, _ = ress.verify_and_load_calibration(CAL_PATH)
    audit = ress.audit_calibration_and_probes(catalog, kappa_values=(0.5, 1.0, 1.5, 3.5))

    frz = audit["frozen_dev_calibration"]
    assert frz["total_probe_branches"] == 72
    assert frz["min_s_prob"] == pytest.approx(0.553602, abs=1e-5)
    assert frz["min_s_probe"] == "P08_UPL_ABORT_STRESS"
    assert frz["min_s_branch"] == "PASS"
    assert frz["tight_composite_cost_ms_min"] == pytest.approx(28.46, abs=0.02)
    assert frz["tight_composite_cost_ms_max"] == pytest.approx(41.95, abs=0.02)
    assert frz["conservative_cost_ms_min"] == pytest.approx(36.59, abs=0.02)
    assert frz["conservative_cost_ms_max"] == pytest.approx(54.40, abs=0.02)

    hub = audit["hub_reset_additivity_audit"]
    assert hub["gap_info_ms"] == pytest.approx(-10.12, abs=0.02)
    assert hub["gap_upl_ms"] == pytest.approx(-9.90, abs=0.02)

    add_cat = ress.build_hub_additive_catalog(catalog)
    sw = add_cat.switch_cost_ms
    unk, idle = int(SessionMode.UNKNOWN), int(SessionMode.IDLE)
    for k in (0, 1, 2):
        assert sw[unk][k] == pytest.approx(sw[unk][idle] + sw[idle][k], abs=1e-6)


def test_empirical_quantile_cvar95_sign_test_and_fault_cluster_ci() -> None:
    vals = [float(i) for i in range(1, 101)]
    assert ress.empirical_quantile(vals, 0.50) == pytest.approx(50.5, abs=1e-9)
    assert ress.empirical_quantile(vals, 0.95) == pytest.approx(95.05, abs=1e-9)
    assert ress.empirical_quantile(vals, 0.99) == pytest.approx(99.01, abs=1e-9)
    assert ress.empirical_cvar(vals, 0.95) == pytest.approx(98.0, abs=1e-9)

    skewed = [10.0] * 95 + [100.0, 200.0, 300.0, 400.0, 500.0]
    assert ress.empirical_cvar(skewed, 0.95) == pytest.approx(300.0, abs=1e-9)
    assert ress.empirical_cvar(skewed, 0.95) > ress.empirical_quantile(skewed, 0.95)

    assert ress.exact_two_sided_sign_test_p(14, 6) == pytest.approx(0.115318, abs=1e-5)
    assert ress.exact_two_sided_sign_test_p(0, 0) == 1.0

    by_fault = {f"F{i}": [100.0 + 10.0 * i, 102.0 + 10.0 * i] for i in range(8)}
    lo, hi = ress.fault_cluster_bootstrap_ci95(by_fault, n_boot=400, seed=42)
    assert 100.0 <= lo < hi <= 180.0


def test_dev_only_u_calibration_and_online_stop_accounting() -> None:
    """Verify U-conditioned Dev calibration strictly on DEV_FAULT_IDS (zero Held-Out seed overlap)."""
    catalog, _, _ = ress.verify_and_load_calibration(CAL_PATH)
    prof = IMPAIRMENT_PROFILES["P_HELD_HEAVY"]
    dev_specs = ress._uniform_specs(DEV_FAULT_IDS, episodes_per_fault=15, base_seed=11111)

    mis_rates: list[float] = []
    for kappa in (0.5, 1.0, 2.0):
        u_ms = prof.declared_u_ms * kappa
        u_cat, meta = ress.calibrate_dev_for_condition_with_meta(
            catalog, declared_u_ms=u_ms, trials_per_pair=40, seed=101
        )
        assert meta["empty_bucket_fallback_count"] >= 0
        _, m, _ = ress.run_episodes(
            u_cat,
            PolicyKind.CL_TAV_UR,
            dev_specs,
            prof,
            declared_u_ms=u_ms,
            planner_seed=11111,
        )
        # Accounting identity: online_singleton_stop + unresolved_cap <= n_episodes,
        # and correct isolated_count cannot exceed online_singleton_stop_count
        assert m["isolated_count"] <= m["online_singleton_stop_count"]
        assert m["online_singleton_stop_count"] + m["unresolved_cap_count"] <= m["n_episodes"]
        mis_rates.append(m["misdiagnosis_rate"])
    assert mis_rates[-1] <= mis_rates[0]
    assert mis_rates[1] == 0.0 and mis_rates[2] == 0.0


def test_unmasked_25_priors_and_mid_session_transition_matrix() -> None:
    # 1. Unmasked 25-hypothesis priors (no 1e-12 Dev-fault masking)
    skewed_25 = ress.build_skewed_family_priors(ALL_HYPOTHESES, active_ids=None)
    assert sum(skewed_25) == pytest.approx(1.0, abs=1e-12)
    assert min(skewed_25) > 1e-3  # All 25 hypotheses strictly active
    idx_f1 = ALL_HYPOTHESES.index("H02")
    idx_f5 = ALL_HYPOTHESES.index("H21")
    assert skewed_25[idx_f5] / skewed_25[idx_f1] == pytest.approx(10.0, abs=1e-9)

    high_norm_25 = ress.build_high_normal_priors(ALL_HYPOTHESES, normal_prob=0.60, active_ids=None)
    assert sum(high_norm_25) == pytest.approx(1.0, abs=1e-12)
    assert high_norm_25[ALL_HYPOTHESES.index("H00_NORMAL")] == pytest.approx(0.60, abs=1e-9)
    assert high_norm_25[ALL_HYPOTHESES.index("H01")] == pytest.approx(0.40 / 24.0, abs=1e-9)

    # 2. Mid-session transition matrix & paired CI accounting
    catalog, _, _ = ress.verify_and_load_calibration(CAL_PATH)
    r5 = ress.run_exp_r5_initial_state_divergence(catalog, episodes_per_fault=5)
    assert r5["state_space_audit"]["b_ig_vs_b_rig_diff_count"] > 0
    assert r5["state_space_audit"]["ur_mode_vs_unknown_diff_count"] > 0
    assert r5["regimes"]["cold_idle_full"]["CL-TAV-UR-SWITCH"]["post_error_probe_switches"] == 0

    mid_sw = r5["regimes"]["mid_session_full"]["CL-TAV-UR-SWITCH"]
    assert mid_sw["post_error_probe_switches"] > 0
    assert sum(mid_sw["switch_mode_transitions"].values()) == mid_sw["post_error_probe_switches"]
    assert mid_sw["switch_to_conservative_count"] + mid_sw["switch_to_tight_count"] == mid_sw["post_error_probe_switches"]
    assert "ur_minus_switch" in r5["regimes"]["mid_session_full"]["paired_comparisons"]
