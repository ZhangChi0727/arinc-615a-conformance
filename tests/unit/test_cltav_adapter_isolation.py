"""Isolation, physical socket, and independent-oracle tests for CR-2026-036."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from a615a_sim.arinc615a.catalog import (
    ALL_HYPOTHESES,
    DEV_FAULT_IDS,
    HELD_OUT_FAULT_IDS,
    IMPAIRMENT_PROFILES,
    PROBE_DEFINITIONS,
)
from a615a_sim.arinc615a.oracle import IndependentOracle
from a615a_sim.arinc615a.target import compute_ideal_detect_masks
from cltav.adapter import Arinc615aUdpAdapter, ProbeActionSpec, classify_rtt_verdict
from cltav.rollout import SessionMode

ROOT = Path(__file__).resolve().parents[2]


def test_cltav_package_remains_pure_stdlib_with_zero_sim_imports() -> None:
    forbidden = {"a615a_sim", "scripts", "configs", "docs", "pytest"}
    for py in sorted((ROOT / "cltav").rglob("*.py")):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, f"{py}: {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                assert node.module.split(".")[0] not in forbidden, f"{py}: {node.module}"


def test_independent_oracle_never_imports_cltav() -> None:
    oracle_py = ROOT / "src/a615a_sim/arinc615a/oracle.py"
    tree = ast.parse(oracle_py.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] != "cltav"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] != "cltav"


def test_exact_8_dev_16_heldout_split_and_pairwise_identifiability() -> None:
    assert len(ALL_HYPOTHESES) == 25
    assert len(DEV_FAULT_IDS) == 8
    assert len(HELD_OUT_FAULT_IDS) == 16
    assert set(DEV_FAULT_IDS).isdisjoint(set(HELD_OUT_FAULT_IDS))
    assert set(DEV_FAULT_IDS) | set(HELD_OUT_FAULT_IDS) | {"H00_NORMAL"} == set(ALL_HYPOTHESES)

    masks = compute_ideal_detect_masks()
    signatures = set()
    for h_idx in range(len(ALL_HYPOTHESES)):
        sig = tuple((masks[p.tid] >> h_idx) & 1 for p in PROBE_DEFINITIONS)
        signatures.add(sig)
    assert len(signatures) == len(ALL_HYPOTHESES)


def test_conservative_rtt_verdict_classification() -> None:
    assert classify_rtt_verdict(20.0, 40.0, 12.0, content_ok=True) == "PASS"
    assert classify_rtt_verdict(34.0, 40.0, 12.0, content_ok=True) == "INCONCLUSIVE"
    assert classify_rtt_verdict(60.0, 40.0, 12.0, content_ok=True) == "FAIL"
    assert classify_rtt_verdict(10.0, 40.0, 12.0, content_ok=False) == "FAIL"


def _wait_ready(path: Path, timeout_s: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            return json.loads(path.read_text(encoding="utf-8"))
        time.sleep(0.02)
    raise TimeoutError(f"Process did not write {path}")


def test_three_process_udp_socket_isolation_and_wire_tap_oracle() -> None:
    """Spawn Process 1 (IUT target) + Process 2 (UDP proxy) and drive via Process 3 adapter."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        target_ready = tmp_dir / "target.json"
        proxy_ready = tmp_dir / "proxy.json"
        tap_log = tmp_dir / "tap.jsonl"

        p_target = subprocess.Popen(
            [
                sys.executable, "-m", "a615a_sim.arinc615a.target",
                "--fault", "H02", "--seed", "7", "--time-scale", "0.1",
                "--ready-file", str(target_ready),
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
                    "--profile", "P_DEV_LOW", "--seed", "7", "--time-scale", "0.1",
                    "--tap-log", str(tap_log),
                    "--ready-file", str(proxy_ready),
                ],
                cwd=str(ROOT),
            )
            p_info = _wait_ready(proxy_ready)

            adapter = Arinc615aUdpAdapter(
                peer_addr=("127.0.0.1", int(p_info["port"])),
                uncertainty_bound_ms=IMPAIRMENT_PROFILES["P_DEV_LOW"].declared_u_ms,
                recover_cooldown_ms=10.0,
            )
            probe = ProbeActionSpec(
                tid="P10_FIND_SAFE_HEADER",
                mode=SessionMode.IDLE,
                operation="FIND_SAFE_HEADER",
                deadline_ms=76.0,
                timeout_ms=300.0,
            )
            outcome = adapter.execute_probe(probe)
            assert outcome.verdict in ("FAIL", "INCONCLUSIVE")
            assert outcome.wall_clock_ms > 0.0

            verdict = IndependentOracle.evaluate_episode(
                true_fault_id="H02",
                final_candidates=("H02",),
                wall_clock_ms=outcome.wall_clock_ms,
                tap_log_path=tap_log,
            )
            assert verdict.true_fault_retained is True
            assert verdict.exact_isolated is True
            assert verdict.misdiagnosed is False
            assert verdict.wire_packets_total >= 1
        finally:
            if adapter is not None:
                adapter.close()
            if p_proxy is not None:
                p_proxy.terminate()
                p_proxy.wait(timeout=3)
            p_target.terminate()
            p_target.wait(timeout=3)
