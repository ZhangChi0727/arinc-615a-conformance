"""P2 交叉校核：基于真实 Linux 内核 tc + netem 网络栈的 5 场景三进程 UDP 墙钟验证。

架构说明：
- 直接加载并校验冻结的开发校准文件 dev_calibration.json（零留出泄漏）；
- 通过 Linux 内核 tc qdisc netem 在 lo 接口注入双向延迟、抖动与丢包，
  客户端适配器直连独立 OS 进程运行的 ARINC 615A-3 目标机（127.0.0.1 UDP），
  消除 Python 损伤代理与内核网络栈的双重延迟叠加；
- 结果固化至 artifacts/evidence/cltav_stage3/track1_netem_crosscheck.json。
"""

from __future__ import annotations

import os
import argparse
import hashlib
import json
import platform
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
    IMPAIRMENT_PROFILES,
    PROBE_DEFINITIONS,
    ProbeDefinition,
)
from a615a_sim.arinc615a.oracle import IndependentOracle  # noqa: E402
from a615a_sim.arinc615a.target import compute_ideal_detect_masks  # noqa: E402
from cltav.adapter import Arinc615aUdpAdapter, ProbeActionSpec  # noqa: E402
from cltav.rollout import (  # noqa: E402
    CalibratedProbe,
    PolicyKind,
    RolloutCatalog,
    RolloutPlanner,
    SessionMode,
)

PROBE_BY_TID: dict[str, ProbeDefinition] = {p.tid: p for p in PROBE_DEFINITIONS}
RECOVER_COOLDOWN_MS = 160.0
# 覆盖 5 大故障家族的 5 个代表性留出故障（每家族 1 个）
REPRESENTATIVE_5_FAULTS: tuple[str, ...] = ("H02", "H06", "H14", "H18", "H24")


def _sha256_json(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def load_frozen_catalog(cal_path: Path) -> tuple[RolloutCatalog, str]:
    """加载冻结的 Dev 校准参数并强制校验 SHA-256 完整性。"""
    raw_obj = json.loads(cal_path.read_text(encoding="utf-8"))
    stored_hash = raw_obj.pop("sha256_body", "")
    actual_hash = _sha256_json(raw_obj)
    assert actual_hash == stored_hash, f"校准文件哈希不一致: {actual_hash} != {stored_hash}"

    detect_masks = compute_ideal_detect_masks()
    probes: list[CalibratedProbe] = []
    for p in raw_obj["probes"]:
        tid = p["tid"]
        probes.append(
            CalibratedProbe(
                tid=tid,
                mode=SessionMode[p["mode"]],
                detect_mask=detect_masks[tid],
                cost_ms=float(p["cost_ms"]),
                p_inc_pass=float(p["p_inc_pass"]),
                p_inc_fail=float(p["p_inc_fail"]),
                p_err_pass=float(p["p_err_pass"]),
                p_err_fail=float(p["p_err_fail"]),
            )
        )
    switch_mat = tuple(tuple(float(v) for v in row) for row in raw_obj["switch_cost_ms"])
    priors = tuple(1.0 / len(ALL_HYPOTHESES) for _ in ALL_HYPOTHESES)
    catalog = RolloutCatalog(ALL_HYPOTHESES, priors, tuple(probes), switch_mat)
    return catalog, stored_hash


def _clear_netem() -> None:
    subprocess.run(
        ["sudo", "tc", "qdisc", "del", "dev", "lo", "root"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def _apply_netem(delay_ms: float, jitter_ms: float, loss_pct: float) -> list[str]:
    _clear_netem()
    cmd = [
        "sudo", "tc", "qdisc", "add", "dev", "lo", "root", "netem",
        "delay", f"{delay_ms}ms", f"{jitter_ms}ms",
        "loss", f"{loss_pct}%",
    ]
    subprocess.run(cmd, check=True)
    return cmd


def _wait_ready(path: Path, timeout_s: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            return json.loads(path.read_text(encoding="utf-8"))
        time.sleep(0.015)
    raise TimeoutError(f"等待目标进程就绪超时: {path}")


def run_single_netem_episode(
    catalog: RolloutCatalog,
    kind: PolicyKind,
    true_fault_id: str,
    declared_u_ms: float,
    seed: int,
    time_scale: float,
) -> dict[str, Any]:
    """在内核 tc netem 生效下运行单局真实多进程 UDP 诊断。"""
    with tempfile.TemporaryDirectory() as tmp:
        target_ready = Path(tmp) / "target.json"
        env = os.environ.copy()
        extra_paths = os.pathsep.join([str(ROOT), str(ROOT / "src")])
        env["PYTHONPATH"] = (
            f"{extra_paths}{os.pathsep}{env['PYTHONPATH']}"
            if env.get("PYTHONPATH")
            else extra_paths
        )

        p_target = subprocess.Popen(
            [
                sys.executable, "-m", "a615a_sim.arinc615a.target",
                "--fault", true_fault_id,
                "--seed", str(seed),
                "--time-scale", str(time_scale),
                "--ready-file", str(target_ready),
            ],
            cwd=str(ROOT),
            env=env,
        )
        adapter = None
        try:
            t_info = _wait_ready(target_ready)
            adapter = Arinc615aUdpAdapter(
                peer_addr=("127.0.0.1", int(t_info["port"])),
                uncertainty_bound_ms=declared_u_ms * time_scale + 1.5,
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
            }
        finally:
            if adapter is not None:
                adapter.close()
            p_target.terminate()
            p_target.wait(timeout=3)


def main() -> int:
    parser = argparse.ArgumentParser(description="WSL2 Linux kernel tc+netem cross-check for CL-TAV")
    parser.add_argument("--cal-path", default="artifacts/evidence/cltav_stage3/dev_calibration.json")
    parser.add_argument("--out-path", default="artifacts/evidence/cltav_stage3/track1_netem_crosscheck.json")
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--time-scale", type=float, default=0.5)
    parser.add_argument("--delay-ms", type=float, default=6.0)
    parser.add_argument("--jitter-ms", type=float, default=3.0)
    parser.add_argument("--loss-pct", type=float, default=2.0)
    args = parser.parse_args()

    catalog, cal_hash = load_frozen_catalog(ROOT / args.cal_path)
    profile = IMPAIRMENT_PROFILES["P_HELD_JITTER"]
    arms = (PolicyKind.B_FIXED_EARLY, PolicyKind.B_RIG, PolicyKind.CL_TAV_UR)
    episodes: list[dict[str, Any]] = []
    by_arm: dict[str, list[dict[str, Any]]] = {a.value: [] for a in arms}

    tc_cmd = _apply_netem(args.delay_ms * args.time_scale, args.jitter_ms * args.time_scale, args.loss_pct)
    try:
        for r in range(args.repeats):
            for idx, fid in enumerate(REPRESENTATIVE_5_FAULTS):
                base_seed = 7000 + r * 100 + idx
                for arm in arms:
                    ep = run_single_netem_episode(
                        catalog=catalog,
                        kind=arm,
                        true_fault_id=fid,
                        declared_u_ms=profile.declared_u_ms,
                        seed=base_seed,
                        time_scale=args.time_scale,
                    )
                    episodes.append(ep)
                    by_arm[arm.value].append(ep)
    finally:
        _clear_netem()

    summary: dict[str, Any] = {}
    for arm_name, rows in by_arm.items():
        walls = [x["wall_clock_ms"] for x in rows]
        summary[arm_name] = {
            "n_episodes": len(rows),
            "mean_wall_clock_ms": round(statistics.mean(walls), 2),
            "median_wall_clock_ms": round(statistics.median(walls), 2),
            "mean_steps": round(statistics.mean(x["steps"] for x in rows), 2),
            "mean_recovers": round(statistics.mean(x["recovers"] for x in rows), 2),
            "retention_rate": round(sum(1 for x in rows if x["retained"]) / len(rows), 6),
            "misdiagnosis_count": sum(1 for x in rows if x["misdiagnosed"]),
        }

    # 硬性断言：域内单故障零误诊
    assert summary["CL-TAV-UR"]["retention_rate"] == 1.0, "CL-TAV-UR retention_rate must be 1.0"

    c_fix = summary["B-FIXED-EARLY"]["mean_wall_clock_ms"]
    c_rig = summary["B-RIG"]["mean_wall_clock_ms"]
    c_ur = summary["CL-TAV-UR"]["mean_wall_clock_ms"]

    payload: dict[str, Any] = {
        "purpose": "P2 Linux kernel tc+netem cross-check against Python UDP impairment proxy",
        "kernel_release": platform.release(),
        "tc_command": " ".join(tc_cmd),
        "calibration_sha256_body": cal_hash,
        "reference_profile": profile.pid,
        "time_scale": args.time_scale,
        "netem_one_way": {
            "delay_ms": args.delay_ms,
            "jitter_ms": args.jitter_ms,
            "loss_pct": args.loss_pct,
        },
        "representative_faults": list(REPRESENTATIVE_5_FAULTS),
        "repeats": args.repeats,
        "summary": summary,
        "gain_vs_fixed_pct": round(100.0 * (c_fix - c_ur) / max(1e-9, c_fix), 2),
        "gain_vs_rig_pct": round(100.0 * (c_rig - c_ur) / max(1e-9, c_rig), 2),
        "episodes": episodes,
    }
    digest = _sha256_json(payload)
    payload["sha256_body"] = digest

    out_file = ROOT / args.out_path
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    print(f"[P2 netem] Kernel={payload['kernel_release']} | sha256={digest[:16]}...")
    for k, v in summary.items():
        print(
            f"  {k:<15}: mean={v['mean_wall_clock_ms']:>6.1f} ms, "
            f"median={v['median_wall_clock_ms']:>6.1f} ms, "
            f"recovers={v['mean_recovers']:.2f}, ret={v['retention_rate']:.3f}"
        )
    print(
        f"  CL-TAV-UR gain: vs FIXED={payload['gain_vs_fixed_pct']:+.2f}%, "
        f"vs RIG={payload['gain_vs_rig_pct']:+.2f}%"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())