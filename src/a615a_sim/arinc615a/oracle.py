"""Independent wire-tap evaluator / oracle for CR-2026-036.

Isolation guarantee:
- NEVER imports ``cltav`` (zero shared timing, observation, or selection logic).
- Evaluates session outputs solely from:
  1. Process 1's independent ground-truth fault ID,
  2. Process 2's raw UDP Wire-Tap JSONL transcript (when present), and
  3. Process 3's final diagnosed hypothesis set and elapsed wall-clock time.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class OracleVerdict:
    true_fault_id: str
    final_candidates: tuple[str, ...]
    true_fault_retained: bool
    exact_isolated: bool
    misdiagnosed: bool
    wall_clock_ms: float
    wire_packets_total: int
    wire_packets_dropped: int
    wire_span_ms: float
    wire_abort_frames: int


class IndependentOracle:
    """Stateless evaluator independent of client clocks and CL-TAV interpreters."""

    OP_CTRL_ABORT = 9

    @classmethod
    def evaluate_episode(
        cls,
        true_fault_id: str,
        final_candidates: tuple[str, ...],
        wall_clock_ms: float,
        tap_log_path: str | Path | None = None,
    ) -> OracleVerdict:
        retained = true_fault_id in final_candidates
        isolated = retained and len(final_candidates) == 1
        misdiagnosed = not retained

        total_pkts = 0
        dropped_pkts = 0
        abort_frames = 0
        first_ns: int | None = None
        last_ns: int | None = None

        if tap_log_path is not None:
            p = Path(tap_log_path)
            if p.is_file():
                for line in p.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    total_pkts += 1
                    if rec.get("dropped"):
                        dropped_pkts += 1
                    if rec.get("opcode") == cls.OP_CTRL_ABORT and rec.get("direction") == "CLIENT->IUT":
                        abort_frames += 1
                    tin = int(rec.get("t_in_ns", 0))
                    tout = int(rec.get("t_out_ns", tin))
                    if first_ns is None or tin < first_ns:
                        first_ns = tin
                    if last_ns is None or tout > last_ns:
                        last_ns = tout

        wire_span_ms = ((last_ns - first_ns) / 1e6) if (first_ns is not None and last_ns is not None) else 0.0
        return OracleVerdict(
            true_fault_id=true_fault_id,
            final_candidates=final_candidates,
            true_fault_retained=retained,
            exact_isolated=isolated,
            misdiagnosed=misdiagnosed,
            wall_clock_ms=round(wall_clock_ms, 3),
            wire_packets_total=total_pkts,
            wire_packets_dropped=dropped_pkts,
            wire_span_ms=round(wire_span_ms, 3),
            wire_abort_frames=abort_frames,
        )
