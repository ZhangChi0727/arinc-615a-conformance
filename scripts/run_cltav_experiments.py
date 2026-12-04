"""Reproducible dual-track ARINC 615A-3 CL-TAV experiment runner (CR-2026-036).

Enforces the strict 100% script-to-JSON reproducibility contract:
1. Phase 1 (Dev Calibration): measures empirical test-level parameters strictly on
   H00_NORMAL + the 8 Dev faults (H01, H05, H10, H12, H15, H17, H20, H23) under
   P_DEV_LOW & P_DEV_MID, keyed ONLY by (tid, triggered: bool) and 4x4 switch matrix.
   Freezes ``dev_calibration.json`` with SHA-256.
2. Phase 2 (Track 1 — Real 3-Process UDP Wall-Clock Validation): launches real
   isolated OS processes (IUT Target + UDP Impairment Proxy + Client Adapter) over
   127.0.0.1 UDP sockets, verifying physical wall-clock ms, r_rec/c_bar ratio,
   wire-tap packet transcripts, and 100% IndependentOracle retention.
3. Phase 3 (Track 2 — Large-Scale Held-Out 16-Fault & 8-Arm Ablation Suite):
   runs all 8 online arms + exact Bellman DP on an 8-fault subset, computing
   means, medians, IQRs, 95% bootstrap CIs, Holm-Bonferroni paired Wilcoxon
   signed-rank p-values, and Vargha-Delaney A12 effect sizes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from a615a_sim.arinc615a.catalog import (  # noqa: E402
    ALL_HYPOTHESES,
    DEV_FAULT_IDS,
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
    OP_TFTP_ERROR,
    OP_TFTP_RRQ,
    Arinc615aTargetCore,
    compute_ideal_detect_masks,
)
from cltav.adapter import (  # noqa: E402
    Arinc615aUdpAdapter,
    ProbeActionSpec,
    classify_rtt_verdict,
)
from cltav.rollout import (  # noqa: E402
    CalibratedProbe,
    PolicyKind,
    RolloutCatalog,
    RolloutPlanner,
    SessionMode,
    solve_exact_bellman_dp,
)

PROBE_BY_TID: dict[str, ProbeDefinition] = {p.tid: p for p in PROBE_DEFINITIONS}
RECOVER_COOLDOWN_MS = 160.0


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_json_with_hash(path: Path, payload: dict[str, Any]) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    digest = _sha256_bytes(raw)
    payload_with_hash = dict(payload)
    payload_with_hash["sha256_body"] = digest
    path.write_text(json.dumps(payload_with_hash, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return digest


# ---------- Virtual-Clock Execution Sharing Exact TargetCore + ImpairmentChannel ----------

def _virtual_exchange(
    core: Arinc615aTargetCore,
    channel: ImpairmentChannel,
    opcode: int,
    payload: dict[str, Any],
    timeout_ms: float,
) -> tuple[int | None, dict[str, Any] | None, float]:
    drop_up, d_up = channel.sample_one_way()
    if drop_up:
        return None, None, timeout_ms
    reply = core.handle_request(opcode, payload, stochastic=True)
    drop_dn, d_dn = channel.sample_one_way()
    if drop_dn:
        return None, None, timeout_ms
    rtt_ms = d_up + reply.proc_delay_ms + d_dn
    if rtt_ms > timeout_ms:
        return None, None, timeout_ms
    return reply.opcode, reply.payload, rtt_ms


def _virtual_transition(
    core: Arinc615aTargetCore,
    channel: ImpairmentChannel,
    cur_mode: SessionMode,
    target_mode: SessionMode,
) -> tuple[SessionMode, float, bool]:
    """Execute protocol Prep / Reset / Recover in virtual ms; return (new_mode, cost_ms, did_recover)."""
    if cur_mode == target_mode:
        return cur_mode, 0.0, False
    cost = 0.0
    did_recover = False
    mode = cur_mode
    if mode == SessionMode.UNKNOWN:
        did_recover = True
        _, _, r1 = _virtual_exchange(core, channel, 9, {"op": "ABORT_RESET"}, 300.0)
        cost += r1 + RECOVER_COOLDOWN_MS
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


def _virtual_execute_probe(
    core: Arinc615aTargetCore,
    channel: ImpairmentChannel,
    cur_mode: SessionMode,
    pdef: ProbeDefinition,
    declared_u_ms: float,
) -> tuple[str, SessionMode, float, bool]:
    """Return ``(verdict, post_mode, total_ms, did_recover)``."""
    mode, trans_ms, did_recover = _virtual_transition(core, channel, cur_mode, SessionMode(pdef.mode))
    req_op = OP_FIND_REQ if pdef.mode == 0 else OP_TFTP_RRQ
    rsp_op, rsp_body, rtt_ms = _virtual_exchange(core, channel, req_op, {"op": pdef.operation}, pdef.timeout_ms)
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


# ---------- Phase 1: Zero-Leakage Dev Calibration (8 Dev + Normal ONLY) ----------

def calibrate_on_dev_split(trials_per_pair: int = 40, seed: int = 101) -> tuple[RolloutCatalog, dict[str, Any]]:
    """Measure test-level parameters ONLY on H00_NORMAL + 8 Dev faults under Dev profiles.

    Strictly keyed by ``(tid, triggered: bool)`` — ZERO per-fault-ID leakage.
    """
    detect_masks = compute_ideal_detect_masks()
    dev_hyps = ("H00_NORMAL",) + DEV_FAULT_IDS
    dev_profiles = (IMPAIRMENT_PROFILES["P_DEV_LOW"], IMPAIRMENT_PROFILES["P_DEV_MID"])

    # Measure empirical 4x4 mode-transition costs on H00_NORMAL under P_DEV_MID
    switch_sums = [[0.0] * 4 for _ in range(4)]
    switch_cnts = [[0] * 4 for _ in range(4)]
    core_sw = Arinc615aTargetCore("H00_NORMAL", seed=seed)
    chan_sw = ImpairmentChannel(IMPAIRMENT_PROFILES["P_DEV_MID"], seed=seed)
    for _ in range(60):
        for m_from in range(4):
            for m_to in range(3):
                core_sw.state = SessionMode(m_from).name
                _, ms, _ = _virtual_transition(core_sw, chan_sw, SessionMode(m_from), SessionMode(m_to))
                switch_sums[m_from][m_to] += ms
                switch_cnts[m_from][m_to] += 1
    switch_mat = tuple(
        tuple(round(switch_sums[i][j] / max(1, switch_cnts[i][j]), 3) for j in range(4))
        for i in range(4)
    )

    # Measure test-level (cost_ms, p_inc, p_err) bucketed strictly by (tid, triggered: bool)
    calibrated: list[CalibratedProbe] = []
    probe_records: list[dict[str, Any]] = []
    for p_idx, pdef in enumerate(PROBE_DEFINITIONS):
        mask = detect_masks[pdef.tid]
        # stats[triggered] = [n, sum_cost, n_inc, n_err]
        stats: dict[bool, list[float]] = {False: [0.0, 0.0, 0.0, 0.0], True: [0.0, 0.0, 0.0, 0.0]}
        for prof in dev_profiles:
            for fid in dev_hyps:
                h_idx = ALL_HYPOTHESES.index(fid)
                triggered = bool((mask >> h_idx) & 1)
                core = Arinc615aTargetCore(fid, seed=seed + p_idx * 31 + h_idx)
                chan = ImpairmentChannel(prof, seed=seed + p_idx * 97 + h_idx)
                for _ in range(trials_per_pair):
                    core.state = SessionMode(pdef.mode).name
                    v, _, total_ms, _ = _virtual_execute_probe(
                        core, chan, SessionMode(pdef.mode), pdef, prof.declared_u_ms
                    )
                    bucket = stats[triggered]
                    bucket[0] += 1.0
                    bucket[1] += total_ms
                    if v == "INCONCLUSIVE":
                        bucket[2] += 1.0
                    elif v == "ERROR":
                        bucket[3] += 1.0

        # If a narrow probe triggered 0 Dev faults (e.g. a single Held-Out obligation),
        # inherit style-level conservative fallback from triggered=False (zero Held-Out peek!).
        def _rates(bucket: list[float], fallback: list[float]) -> tuple[float, float, float]:
            src = bucket if bucket[0] > 0 else fallback
            n = max(1.0, src[0])
            c_ms = src[1] / n
            p_err = min(0.45, src[3] / n)
            non_err = max(1.0, n - src[3])
            p_inc = min(0.65, src[2] / non_err)
            return c_ms, p_inc, p_err

        c_pass, pi_pass, pe_pass = _rates(stats[False], stats[True])
        c_fail, pi_fail, pe_fail = _rates(stats[True], stats[False])
        # Pooled nominal probe execution cost (ms)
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
        calibrated.append(cp)
        probe_records.append(
            {
                "tid": cp.tid,
                "mode": cp.mode.name,
                "style": pdef.style,
                "detect_count": cp.detect_mask.bit_count(),
                "cost_ms": cp.cost_ms,
                "p_inc_pass": cp.p_inc_pass,
                "p_inc_fail": cp.p_inc_fail,
                "p_err_pass": cp.p_err_pass,
                "p_err_fail": cp.p_err_fail,
            }
        )

    priors = tuple(1.0 / len(ALL_HYPOTHESES) for _ in ALL_HYPOTHESES)
    catalog = RolloutCatalog(ALL_HYPOTHESES, priors, tuple(calibrated), switch_mat)
    summary = {
        "calibration_faults": list(dev_hyps),
        "calibration_profiles": [p.pid for p in dev_profiles],
        "held_out_faults_excluded": list(HELD_OUT_FAULT_IDS),
        "switch_cost_ms": [list(row) for row in switch_mat],
        "probes": probe_records,
    }
    return catalog, summary


# ---------- Pure-Stdlib Nonparametric Statistics (Arcuri & Briand 2011) ----------

def _percentile(sorted_vals: list[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    pos = (len(sorted_vals) - 1) * q
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _bootstrap_ci95(values: list[float], n_boot: int = 500, seed: int = 7) -> tuple[float, float]:
    rng = random.Random(seed)
    n = len(values)
    means = []
    for _ in range(n_boot):
        s = sum(values[rng.randrange(n)] for _ in range(n)) / n
        means.append(s)
    means.sort()
    return round(_percentile(means, 0.025), 3), round(_percentile(means, 0.975), 3)


def _vargha_delaney_a12(x_proposed: list[float], y_baseline: list[float]) -> float:
    """Probability that proposed cost is strictly lower than baseline (+0.5 for ties)."""
    wins = 0.0
    ties = 0.0
    for xv in x_proposed:
        for yv in y_baseline:
            if xv < yv:
                wins += 1.0
            elif xv == yv:
                ties += 1.0
    return round((wins + 0.5 * ties) / max(1, len(x_proposed) * len(y_baseline)), 4)


def _wilcoxon_signed_rank_p(x_proposed: list[float], y_baseline: list[float]) -> float:
    """Two-sided paired Wilcoxon signed-rank test (normal approximation with tie correction)."""
    diffs = [yv - xv for xv, yv in zip(x_proposed, y_baseline) if abs(yv - xv) > 1e-12]
    n = len(diffs)
    if n < 6:
        return 1.0
    indexed = sorted(((abs(d), 1 if d > 0 else -1) for d in diffs), key=lambda z: z[0])
    ranks: list[tuple[float, int]] = []
    tie_adj = 0.0
    i = 0
    while i < n:
        j = i
        while j + 1 < n and abs(indexed[j + 1][0] - indexed[i][0]) <= 1e-12:
            j += 1
        avg_rank = 0.5 * (i + 1 + j + 1)
        t = j - i + 1
        if t > 1:
            tie_adj += t * (t * t - 1)
        for k in range(i, j + 1):
            ranks.append((avg_rank, indexed[k][1]))
        i = j + 1
    w_plus = sum(r for r, sgn in ranks if sgn > 0)
    mean_w = n * (n + 1) / 4.0
    var_w = (n * (n + 1) * (2 * n + 1) - 0.5 * tie_adj) / 24.0
    if var_w <= 0.0:
        return 1.0
    z = (abs(w_plus - mean_w) - 0.5) / math.sqrt(var_w)
    return float(math.erfc(z / math.sqrt(2.0)))


def _holm_bonferroni(p_map: dict[str, float]) -> dict[str, float]:
    ordered = sorted(p_map.items(), key=lambda kv: kv[1])
    m = len(ordered)
    adjusted: dict[str, float] = {}
    running_max = 0.0
    for idx, (key, p_val) in enumerate(ordered):
        adj = min(1.0, max(running_max, p_val * (m - idx)))
        running_max = adj
        adjusted[key] = adj
    return adjusted


# ---------- Phase 2: Track 1 Real 3-Process UDP Wall-Clock Validation ----------

def _wait_ready(path: Path, timeout_s: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            return json.loads(path.read_text(encoding="utf-8"))
        time.sleep(0.015)
    raise TimeoutError(f"Timeout waiting for {path}")


def run_track1_episode_real_udp(
    catalog: RolloutCatalog,
    kind: PolicyKind,
    true_fault_id: str,
    profile: ImpairmentProfile,
    seed: int,
    time_scale: float = 0.25,
) -> dict[str, Any]:
    """Run one full diagnosis session across 3 real OS processes over 127.0.0.1 UDP."""
    with tempfile.TemporaryDirectory() as tmp:
        tdir = Path(tmp)
        target_ready = tdir / "target.json"
        proxy_ready = tdir / "proxy.json"
        tap_log = tdir / "tap.jsonl"

        p_target = subprocess.Popen(
            [
                sys.executable, "-m", "a615a_sim.arinc615a.target",
                "--fault", true_fault_id, "--seed", str(seed),
                "--time-scale", str(time_scale), "--ready-file", str(target_ready),
            ],
            cwd=str(ROOT),
        )
        p_proxy = None
        adapter = None
        try:
            t_info = _wait_ready(target_ready)
            p_proxy = subprocess.Popen(
                [
                    sys.executable, "-m", "a615a_sim.arinc615a.proxy",
                    "--target-port", str(t_info["port"]),
                    "--profile", profile.pid, "--seed", str(seed + 1000),
                    "--time-scale", str(time_scale),
                    "--tap-log", str(tap_log), "--ready-file", str(proxy_ready),
                ],
                cwd=str(ROOT),
            )
            p_info = _wait_ready(proxy_ready)

            # Scale deadlines & U proportionally with time_scale (+1.5 ms OS socket overhead margin)
            adapter = Arinc615aUdpAdapter(
                peer_addr=("127.0.0.1", int(p_info["port"])),
                uncertainty_bound_ms=profile.declared_u_ms * time_scale + 1.5,
                recover_cooldown_ms=RECOVER_COOLDOWN_MS * time_scale,
                prep_timeout_ms=max(120.0, 350.0 * time_scale),
            )
            planner = RolloutPlanner(catalog, kind, seed=seed)
            hm = catalog.full_mask
            fixed_cursor = 0
            active_probe: CalibratedProbe | None = None
            steps = inc_cnt = err_cnt = rec_cnt = 0

            t0 = time.perf_counter_ns()
            for _ in range(120):
                if hm.bit_count() <= 1:
                    break
                if active_probe is None:
                    active_probe, fixed_cursor = planner.select(hm, adapter.current_mode, fixed_cursor)
                pdef = PROBE_BY_TID[active_probe.tid]
                if adapter.current_mode == SessionMode.UNKNOWN:
                    rec_cnt += 1
                spec = ProbeActionSpec(
                    tid=pdef.tid,
                    mode=SessionMode(pdef.mode),
                    operation=pdef.operation,
                    deadline_ms=pdef.deadline_ms * time_scale + 1.5,
                    timeout_ms=max(80.0, pdef.timeout_ms * time_scale + 25.0),
                )
                out = adapter.execute_probe(spec)
                steps += 1
                if out.verdict == "ERROR":
                    err_cnt += 1
                    if not planner.repeat_on_error:
                        active_probe = None
                elif out.verdict == "INCONCLUSIVE":
                    inc_cnt += 1
                else:
                    hm = (hm & active_probe.detect_mask) if out.verdict == "FAIL" else (hm & ~active_probe.detect_mask)
                    active_probe = None
                    if kind == PolicyKind.B_FIXED_EARLY:
                        fixed_cursor += 1
            wall_ms = (time.perf_counter_ns() - t0) / 1e6

            final_cands = tuple(
                catalog.hypothesis_ids[i] for i in range(catalog.n_hypotheses) if (hm >> i) & 1
            )
            verdict = IndependentOracle.evaluate_episode(
                true_fault_id=true_fault_id,
                final_candidates=final_cands,
                wall_clock_ms=wall_ms,
                tap_log_path=tap_log,
            )
            return {
                "fault_id": true_fault_id,
                "policy": kind.value,
                "wall_clock_ms": round(verdict.wall_clock_ms, 2),
                "scaled_equiv_ms": round(verdict.wall_clock_ms / max(1e-6, time_scale), 2),
                "steps": steps,
                "inconclusive": inc_cnt,
                "errors": err_cnt,
                "recovers": rec_cnt,
                "retained": verdict.true_fault_retained,
                "isolated": verdict.exact_isolated,
                "misdiagnosed": verdict.misdiagnosed,
                "wire_packets": verdict.wire_packets_total,
                "wire_drops": verdict.wire_packets_dropped,
                "wire_aborts": verdict.wire_abort_frames,
            }
        finally:
            if adapter is not None:
                adapter.close()
            if p_proxy is not None:
                p_proxy.terminate()
                p_proxy.wait(timeout=3)
            p_target.terminate()
            p_target.wait(timeout=3)


def run_track1_suite(catalog: RolloutCatalog, repeats: int = 2, time_scale: float = 0.25) -> dict[str, Any]:
    """Run real 3-process UDP wall-clock benchmark over 10 Held-Out representative faults."""
    # 2 unseen Held-Out faults per family = 10 representative real-socket scenarios
    rep_faults = ("H02", "H03", "H06", "H07", "H11", "H14", "H16", "H18", "H21", "H24")
    profile = IMPAIRMENT_PROFILES["P_HELD_JITTER"]
    arms = (PolicyKind.B_FIXED_EARLY, PolicyKind.B_RIG, PolicyKind.CL_TAV_UR)
    episodes: list[dict[str, Any]] = []
    by_arm: dict[str, list[dict[str, Any]]] = {a.value: [] for a in arms}
    for r in range(repeats):
        for idx, fid in enumerate(rep_faults):
            base_seed = 5000 + r * 100 + idx
            for arm in arms:
                ep = run_track1_episode_real_udp(catalog, arm, fid, profile, seed=base_seed, time_scale=time_scale)
                episodes.append(ep)
                by_arm[arm.value].append(ep)

    summary = {}
    for arm_name, rows in by_arm.items():
        walls = [x["wall_clock_ms"] for x in rows]
        summary[arm_name] = {
            "n_episodes": len(rows),
            "mean_wall_clock_ms": round(statistics.mean(walls), 2),
            "median_wall_clock_ms": round(statistics.median(walls), 2),
            "mean_steps": round(statistics.mean(x["steps"] for x in rows), 2),
            "mean_recovers": round(statistics.mean(x["recovers"] for x in rows), 2),
            "mean_wire_packets": round(statistics.mean(x["wire_packets"] for x in rows), 2),
            "retention_rate": round(sum(1 for x in rows if x["retained"]) / len(rows), 6),
            "misdiagnosis_count": sum(1 for x in rows if x["misdiagnosed"]),
        }
    c_rig = summary["B-RIG"]["mean_wall_clock_ms"]
    c_fix = summary["B-FIXED-EARLY"]["mean_wall_clock_ms"]
    c_ur = summary["CL-TAV-UR"]["mean_wall_clock_ms"]
    return {
        "profile": profile.pid,
        "time_scale": time_scale,
        "representative_faults": list(rep_faults),
        "repeats": repeats,
        "summary": summary,
        "gain_vs_fixed_pct": round(100.0 * (c_fix - c_ur) / max(1e-9, c_fix), 2),
        "gain_vs_rig_pct": round(100.0 * (c_rig - c_ur) / max(1e-9, c_rig), 2),
        "episodes": episodes,
    }


# ---------- Phase 3: Track 2 Large-Scale Calibrated Held-Out & 8-Arm Ablation ----------

def _run_track2_arm(
    catalog: RolloutCatalog,
    kind: PolicyKind,
    fault_ids: tuple[str, ...],
    profile: ImpairmentProfile,
    episodes_per_fault: int,
    base_seed: int,
    dp_policy: dict[tuple[int, int], CalibratedProbe] | None = None,
) -> tuple[list[float], dict[str, Any]]:
    costs: list[float] = []
    steps_l: list[int] = []
    inc_l: list[int] = []
    err_l: list[int] = []
    rec_l: list[int] = []
    retained = 0
    isolated = 0

    planner = RolloutPlanner(catalog, kind, seed=base_seed, dp_policy=dp_policy)
    for f_idx, fid in enumerate(fault_ids):
        for ep in range(episodes_per_fault):
            s = base_seed + f_idx * 1009 + ep * 17
            core = Arinc615aTargetCore(fid, seed=s)
            chan = ImpairmentChannel(profile, seed=s + 33331)
            hm = catalog.full_mask
            mode = SessionMode.IDLE
            fixed_cursor = 0
            active_probe: CalibratedProbe | None = None
            ep_ms = 0.0
            steps = inc_c = err_c = rec_c = 0

            for _ in range(180):
                if hm.bit_count() <= 1:
                    break
                if active_probe is None:
                    active_probe, fixed_cursor = planner.select(hm, mode, fixed_cursor)
                pdef = PROBE_BY_TID[active_probe.tid]
                v, mode, step_ms, did_rec = _virtual_execute_probe(
                    core, chan, mode, pdef, profile.declared_u_ms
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

            final_cands = tuple(
                catalog.hypothesis_ids[i] for i in range(catalog.n_hypotheses) if (hm >> i) & 1
            )
            ov = IndependentOracle.evaluate_episode(fid, final_cands, ep_ms)
            costs.append(ep_ms)
            steps_l.append(steps)
            inc_l.append(inc_c)
            err_l.append(err_c)
            rec_l.append(rec_c)
            if ov.true_fault_retained:
                retained += 1
            if ov.exact_isolated:
                isolated += 1

    sc = sorted(costs)
    ci_lo, ci_hi = _bootstrap_ci95(costs, n_boot=400, seed=base_seed)
    n = len(costs)
    metrics = {
        "n_episodes": n,
        "mean_ms": round(statistics.mean(costs), 2),
        "median_ms": round(statistics.median(costs), 2),
        "iqr_ms": round(_percentile(sc, 0.75) - _percentile(sc, 0.25), 2),
        "ci95_ms": [ci_lo, ci_hi],
        "mean_steps": round(statistics.mean(steps_l), 2),
        "mean_inc": round(statistics.mean(inc_l), 2),
        "mean_err": round(statistics.mean(err_l), 2),
        "mean_recovers": round(statistics.mean(rec_l), 2),
        "retention_rate": round(retained / n, 6),
        "isolation_rate": round(isolated / n, 6),
        "misdiagnosis_count": n - retained,
    }
    return costs, metrics


def run_track2_suite(catalog: RolloutCatalog, episodes_per_fault: int = 30) -> dict[str, Any]:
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
    pooled_costs: dict[str, list[float]] = {a.value: [] for a in arms}

    for p_idx, pid in enumerate(held_profiles):
        prof = IMPAIRMENT_PROFILES[pid]
        arm_costs: dict[str, list[float]] = {}
        arm_metrics: dict[str, Any] = {}
        for arm in arms:
            c_list, m = _run_track2_arm(
                catalog, arm, HELD_OUT_FAULT_IDS, prof, episodes_per_fault, base_seed=20000 + p_idx * 5000
            )
            arm_costs[arm.value] = c_list
            arm_metrics[arm.value] = m
            pooled_costs[arm.value].extend(c_list)

        ur_c = arm_costs["CL-TAV-UR"]
        raw_p = {}
        a12 = {}
        gains = {}
        for other in ("B-FIXED-EARLY", "B-IG", "B-RIG", "CL-TAV-MINIMAX", "CL-TAV-UR-IG", "CL-TAV-UR-SWITCH"):
            raw_p[other] = _wilcoxon_signed_rank_p(ur_c, arm_costs[other])
            a12[other] = _vargha_delaney_a12(ur_c, arm_costs[other])
            m_other = arm_metrics[other]["mean_ms"]
            m_ur = arm_metrics["CL-TAV-UR"]["mean_ms"]
            gains[other] = round(100.0 * (m_other - m_ur) / max(1e-9, m_other), 2)
        adj_p = _holm_bonferroni(raw_p)
        per_profile[pid] = {
            "metrics": arm_metrics,
            "cltav_ur_gain_pct": gains,
            "wilcoxon_holm_p": {k: float(f"{v:.3e}") for k, v in adj_p.items()},
            "vargha_delaney_a12": a12,
        }

    # Pooled Held-Out summary across all 16 Held-Out faults x 3 unseen profiles
    pooled_summary: dict[str, Any] = {}
    for arm_name, vals in pooled_costs.items():
        sc = sorted(vals)
        lo, hi = _bootstrap_ci95(vals, n_boot=500, seed=777)
        pooled_summary[arm_name] = {
            "n_episodes": len(vals),
            "mean_ms": round(statistics.mean(vals), 2),
            "median_ms": round(statistics.median(vals), 2),
            "iqr_ms": round(_percentile(sc, 0.75) - _percentile(sc, 0.25), 2),
            "ci95_ms": [lo, hi],
        }
    ur_pool = pooled_costs["CL-TAV-UR"]
    pooled_raw_p = {
        k: _wilcoxon_signed_rank_p(ur_pool, pooled_costs[k])
        for k in ("B-FIXED-EARLY", "B-IG", "B-RIG", "CL-TAV-MINIMAX", "CL-TAV-UR-IG", "CL-TAV-UR-SWITCH")
    }
    pooled_adj_p = _holm_bonferroni(pooled_raw_p)
    pooled_gains = {
        k: round(100.0 * (pooled_summary[k]["mean_ms"] - pooled_summary["CL-TAV-UR"]["mean_ms"]) / pooled_summary[k]["mean_ms"], 2)
        for k in pooled_raw_p
    }
    pooled_a12 = {k: _vargha_delaney_a12(ur_pool, pooled_costs[k]) for k in pooled_raw_p}

    # 8-fault subset Exact Bellman DP benchmark (B-OPTIMAL optimality gap on real calibrated catalog)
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
    bellman_lb = round(v_opt[(sub_cat.full_mask, int(SessionMode.IDLE))], 2)
    dp_prof = IMPAIRMENT_PROFILES["P_HELD_JITTER"]
    dp_arms: dict[str, Any] = {}
    for arm in (PolicyKind.B_FIXED_EARLY, PolicyKind.B_RIG, PolicyKind.CL_TAV_MINIMAX, PolicyKind.CL_TAV_UR_IG, PolicyKind.CL_TAV_UR, PolicyKind.B_OPTIMAL):
        _, m = _run_track2_arm(
            sub_cat, arm, sub_hyps, dp_prof, episodes_per_fault=40, base_seed=99000,
            dp_policy=pi_opt if arm == PolicyKind.B_OPTIMAL else None,
        )
        dp_arms[arm.value] = m

    return {
        "held_out_faults": list(HELD_OUT_FAULT_IDS),
        "held_out_profiles": list(held_profiles),
        "episodes_per_fault_per_profile": episodes_per_fault,
        "per_profile": per_profile,
        "pooled_held_out": {
            "summary": pooled_summary,
            "cltav_ur_gain_pct": pooled_gains,
            "wilcoxon_holm_p": {k: float(f"{v:.3e}") for k, v in pooled_adj_p.items()},
            "vargha_delaney_a12": pooled_a12,
        },
        "exact_dp_8_subset": {
            "hypotheses": list(sub_hyps),
            "profile": dp_prof.pid,
            "calibrated_bellman_lb_ms": bellman_lb,
            "empirical_metrics": dp_arms,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run CR-2026-036 dual-track CL-TAV experiments")
    parser.add_argument("--output-dir", default="artifacts/evidence/cltav_stage3")
    parser.add_argument("--skip-track1", action="store_true")
    parser.add_argument("--track1-repeats", type=int, default=2)
    parser.add_argument("--track1-time-scale", type=float, default=0.25)
    parser.add_argument("--track2-episodes", type=int, default=30)
    args = parser.parse_args()

    out_dir = ROOT / args.output_dir
    catalog, dev_summary = calibrate_on_dev_split(trials_per_pair=40, seed=101)
    cal_hash = _write_json_with_hash(out_dir / "dev_calibration.json", dev_summary)
    print(f"[Phase 1] Dev calibration frozen (8 Dev + Normal) -> sha256={cal_hash[:16]}...")
    r_rec_avg = statistics.mean(dev_summary["switch_cost_ms"][3][:3])
    c_bar = statistics.mean(p["cost_ms"] for p in dev_summary["probes"])
    print(f"          Empirical r_rec_avg={r_rec_avg:.1f} ms, c_bar={c_bar:.1f} ms (ratio={r_rec_avg/c_bar:.2f}x)")

    if not args.skip_track1:
        t1 = run_track1_suite(catalog, repeats=args.track1_repeats, time_scale=args.track1_time_scale)
        t1["calibration_sha256"] = cal_hash
        t1_hash = _write_json_with_hash(out_dir / "track1_wallclock_results.json", t1)
        print(f"[Phase 2] Track 1 real 3-process UDP wall-clock done -> sha256={t1_hash[:16]}...")
        for k, v in t1["summary"].items():
            print(f"          {k:<15}: mean={v['mean_wall_clock_ms']:>6.1f} ms, recovers={v['mean_recovers']:.2f}, pkts={v['mean_wire_packets']:.1f}, ret={v['retention_rate']:.3f}")
        print(f"          Track 1 CL-TAV-UR gain: vs FIXED={t1['gain_vs_fixed_pct']:+.1f}%, vs RIG={t1['gain_vs_rig_pct']:+.1f}%")

    t2 = run_track2_suite(catalog, episodes_per_fault=args.track2_episodes)
    t2["calibration_sha256"] = cal_hash
    t2_hash = _write_json_with_hash(out_dir / "track2_heldout_results.json", t2)
    print(f"[Phase 3] Track 2 Held-Out 16-fault x 3-profile suite done -> sha256={t2_hash[:16]}...")
    ps = t2["pooled_held_out"]
    for arm, m in ps["summary"].items():
        print(f"          {arm:<17}: mean={m['mean_ms']:>6.1f} ms (median={m['median_ms']:>6.1f}, CI95={m['ci95_ms']})")
    print("          Pooled Held-Out CL-TAV-UR gains:", ps["cltav_ur_gain_pct"])
    print("          Wilcoxon Holm-adj p:", ps["wilcoxon_holm_p"])
    print("          Vargha-Delaney A12:", ps["vargha_delaney_a12"])
    dp = t2["exact_dp_8_subset"]
    print(f"          8-Fault Exact DP (LB={dp['calibrated_bellman_lb_ms']} ms):", {k: v["mean_ms"] for k, v in dp["empirical_metrics"].items()})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
