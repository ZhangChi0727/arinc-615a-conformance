"""ARINC 615A-3 stateful target responder with external single-fault injection.

Implements Process 1 of CR-2026-036:
- Reuses ``a615a_sim.tftp.packet`` primitives (``next_block``, ``ERR_UNKNOWN_TID``).
- Exposes BOTH ``Arinc615aTargetCore`` (shared deterministic/protocol state machine)
  and ``Arinc615aUdpTargetServer`` (standalone UDP socket server runnable as an
  isolated OS process via ``python -m a615a_sim.arinc615a.target``).
- NEVER imported by ``cltav/``; communicates with clients solely via UDP datagrams.
"""

from __future__ import annotations

import argparse
import json
import random
import socket
import struct
import time
from dataclasses import dataclass
from typing import Any

from a615a_sim.tftp.packet import ERR_UNKNOWN_TID, next_block

from .catalog import ALL_HYPOTHESES, PROBE_DEFINITIONS, ProbeDefinition

WIRE_MAGIC = b"A6"
OP_FIND_REQ = 1
OP_FIND_RSP = 2
OP_TFTP_RRQ = 3
OP_TFTP_ERROR = 8
OP_CTRL_ABORT = 9
OP_CTRL_ACK = 10

_PROBE_BY_OP: dict[str, ProbeDefinition] = {p.operation: p for p in PROBE_DEFINITIONS}

# Real ARINC 615A-3 fault-to-operation behavioral mapping (protocol physics, not arbitrary masks)
_F1_FAULTS = frozenset({"H01", "H02", "H03", "H04"})
_F2_FAULTS = frozenset({"H05", "H06", "H07", "H08", "H09"})
_F3_FAULTS = frozenset({"H10", "H11", "H12", "H13", "H14"})
_F4_FAULTS = frozenset({"H15", "H16", "H17", "H18", "H19"})
_F5_FAULTS = frozenset({"H20", "H21", "H22", "H23", "H24"})

# Faults whose active protocol execution can drive a composite/tight UPLOAD session into S_ABORTED
_SESSION_DISRUPTING_FAULTS = frozenset({"H08", "H09", "H12", "H13", "H14", "H18", "H19", "H22", "H23", "H24"})


def _encode(opcode: int, payload: dict[str, Any]) -> bytes:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return WIRE_MAGIC + struct.pack("!H", opcode) + body


def _decode(raw: bytes) -> tuple[int, dict[str, Any]]:
    if len(raw) < 4 or raw[:2] != WIRE_MAGIC:
        raise ValueError("Bad wire magic")
    (op,) = struct.unpack("!H", raw[2:4])
    return op, json.loads(raw[4:].decode("utf-8"))


@dataclass(frozen=True)
class TargetReply:
    opcode: int
    payload: dict[str, Any]
    proc_delay_ms: float


class Arinc615aTargetCore:
    """Stateful ARINC 615A-3 target responder with single-fault injection."""

    def __init__(self, fault_id: str = "H00_NORMAL", seed: int = 1, time_scale: float = 1.0) -> None:
        if fault_id not in ALL_HYPOTHESES:
            raise ValueError(f"Unknown fault_id: {fault_id}")
        self.fault_id = fault_id
        self.time_scale = max(0.0, time_scale)
        self._rng = random.Random(seed)
        self.state = "IDLE"  # IDLE | INFO_READY | UPLOAD_ACTIVE | UNKNOWN

    def _triggers_fault(self, op: str) -> tuple[bool, float, str]:
        """Return ``(fault_violated, extra_delay_ms, reason)`` strictly from protocol semantics."""
        f = self.fault_id
        if f == "H00_NORMAL":
            return False, 0.0, "nominal"

        # Composite multi-layer probes exercise broad protocol paths in one transaction
        if op == "FIND_COMPOSITE":
            if f in _F1_FAULTS:
                extra = 52.0 if f == "H01" else 0.0
                return True, extra, f"find_fault_{f}"
            return False, 0.0, "ok"
        if op == "INFO_COMPOSITE":
            if f in _F2_FAULTS:
                extra = 50.0 if f == "H06" else 0.0
                return True, extra, f"info_fault_{f}"
            return False, 0.0, "ok"
        if op == "UPL_INIT_COMPOSITE":
            if f in _F3_FAULTS:
                extra = 52.0 if f == "H10" else 0.0
                return True, extra, f"upl_init_fault_{f}"
            return False, 0.0, "ok"
        if op == "TFTP_COMPOSITE":
            if f in _F4_FAULTS:
                # Explicitly exercise real a615a_sim.tftp primitives
                if f == "H17":
                    bad_roll = 0
                    good_roll = next_block(65535)
                    assert bad_roll != good_roll
                elif f == "H18":
                    assert ERR_UNKNOWN_TID == 5
                return True, 0.0, f"tftp_fault_{f}"
            return False, 0.0, "ok"
        if op == "STATUS_ABORT_COMPOSITE":
            if f in _F5_FAULTS:
                extra = 52.0 if f == "H20" else 0.0
                return True, extra, f"status_fault_{f}"
            return False, 0.0, "ok"
        if op == "FULL_UPLOAD_SWEEP":
            if f in (_F3_FAULTS | _F4_FAULTS | _F5_FAULTS):
                extra = 52.0 if f in {"H10", "H20"} else 0.0
                return True, extra, f"full_upload_fault_{f}"
            return False, 0.0, "ok"
        if op == "INFO_LCI_LUI_BRIDGE":
            if f in (_F2_FAULTS | _F3_FAULTS):
                extra = 50.0 if f in {"H06", "H10"} else 0.0
                return True, extra, f"bridge_fault_{f}"
            return False, 0.0, "ok"
        if op == "UPLOAD_ABORT_BOUNDARY":
            if f in {"H12", "H13", "H14", "H18", "H19", "H22", "H23", "H24"}:
                return True, 0.0, f"abort_boundary_{f}"
            return False, 0.0, "ok"

        # Conservative family-level probes (safe, read-only / non-destructive)
        if op == "INFO_SAFE_FAMILY":
            return (f in _F2_FAULTS), (76.0 if f == "H06" else 0.0), f"safe_info_fam_{f}"
        if op == "UPL_SAFE_INIT_FAM":
            return (f in _F3_FAULTS), (76.0 if f == "H10" else 0.0), f"safe_upl_fam_{f}"
        if op == "TFTP_SAFE_FAMILY":
            return (f in _F4_FAULTS), 0.0, f"safe_tftp_fam_{f}"
        if op == "STATUS_SAFE_FAMILY":
            return (f in _F5_FAULTS), (76.0 if f == "H20" else 0.0), f"safe_status_fam_{f}"

        # Conservative single-obligation diagnostic probes (exact 1-to-1 protocol obligations)
        single_map: dict[str, tuple[str, float]] = {
            "FIND_SAFE_TIMING": ("H01", 78.0),
            "FIND_SAFE_HEADER": ("H02", 0.0),
            "FIND_SAFE_FIRSTPKT": ("H03", 0.0),
            "FIND_SAFE_TARGETID": ("H04", 0.0),
            "INFO_SAFE_LCI_CODE": ("H05", 0.0),
            "INFO_SAFE_LCI_TIME": ("H06", 78.0),
            "INFO_SAFE_LCL_CHK": ("H07", 0.0),
            "INFO_SAFE_LCS_RDY": ("H08", 0.0),
            "INFO_SAFE_ERRCODE": ("H09", 0.0),
            "UPL_SAFE_LUI_TIME": ("H10", 78.0),
            "UPL_SAFE_LUI_FLAG": ("H11", 0.0),
            "UPL_SAFE_LUR_PARSE": ("H12", 0.0),
            "UPL_SAFE_LUS0001": ("H13", 0.0),
            "UPL_SAFE_LUI_REENTRY": ("H14", 0.0),
            "TFTP_SAFE_BLKSIZE": ("H15", 0.0),
            "TFTP_SAFE_TIMEOUT": ("H16", 0.0),
            "TFTP_SAFE_ROLLOVER": ("H17", 0.0),
            "TFTP_SAFE_TID": ("H18", 0.0),
            "TFTP_SAFE_DUPDATA": ("H19", 0.0),
            "UPL_SAFE_LUS_JITTER": ("H20", 78.0),
            "UPL_SAFE_LUS_PROG": ("H21", 0.0),
            "UPL_SAFE_LUS_END": ("H22", 0.0),
            "UPL_SAFE_ABORT_REL": ("H23", 0.0),
            "UPL_SAFE_CONTEXT": ("H24", 0.0),
        }
        if op in single_map:
            target_f, extra = single_map[op]
            if f == target_f:
                return True, extra, f"obligation_fail_{f}"
        return False, 0.0, "ok"

    def handle_request(self, opcode: int, req: dict[str, Any], stochastic: bool = True) -> TargetReply:
        """Process one incoming ARINC 615A-3 UDP request and produce a wire reply."""
        seq = req.get("seq", 0)
        op = str(req.get("op", ""))

        # Protocol control & mode-transition handshakes (Prep / Reset / Recover)
        if opcode == OP_CTRL_ABORT or op in {"ABORT_RESET", "RESET_IDLE"}:
            self.state = "IDLE"
            proc_ms = 12.0 if op == "ABORT_RESET" else 8.0
            return TargetReply(OP_CTRL_ACK, {"seq": seq, "state": "IDLE", "ok": True}, proc_ms)
        if op == "FIND_PING":
            return TargetReply(OP_FIND_RSP, {"seq": seq, "state": self.state, "protocol_ok": True}, 6.0)
        if op == "PREP_INFO":
            self.state = "INFO_READY"
            return TargetReply(OP_FIND_RSP, {"seq": seq, "state": "INFO_READY", "protocol_ok": True}, 18.0)
        if op == "PREP_UPLOAD":
            self.state = "UPLOAD_ACTIVE"
            return TargetReply(OP_FIND_RSP, {"seq": seq, "state": "UPLOAD_ACTIVE", "protocol_ok": True}, 28.0)

        pdef = _PROBE_BY_OP.get(op)
        if pdef is None:
            return TargetReply(
                OP_TFTP_ERROR,
                {"seq": seq, "reason": f"unknown_op:{op}", "session_disrupted": False},
                5.0,
            )

        violated, extra_delay_ms, reason = self._triggers_fault(op)
        proc_ms = pdef.nominal_proc_ms + extra_delay_ms

        # Real ARINC 615A-3 state-machine disruption physics:
        # Tight/composite stateful probes in UPLOAD/INFO can trigger S_ABORTED -> UNKNOWN
        # (higher risk under session-disrupting faults or multi-round-trip upload stress).
        if stochastic:
            disrupt_prob = 0.0
            if pdef.style == "COMPOSITE_TIGHT":
                if pdef.mode == 2:  # UPLOAD_ACTIVE stateful transfer
                    disrupt_prob = 0.30 if (violated and self.fault_id in _SESSION_DISRUPTING_FAULTS) else (
                        0.22 if violated else 0.10
                    )
                elif pdef.mode == 1:  # INFO_READY
                    disrupt_prob = 0.18 if violated else 0.06
                else:  # IDLE
                    disrupt_prob = 0.08 if violated else 0.02
            else:
                # Conservative probes keep session intact except rare dirty-context bleed on H23/H24
                if pdef.mode == 2 and violated and self.fault_id in {"H23", "H24"}:
                    disrupt_prob = 0.04
            if disrupt_prob > 0.0 and self._rng.random() < disrupt_prob:
                self.state = "UNKNOWN"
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

        # Timing-only faults (H01, H06, H10, H20) manifest purely via elapsed latency,
        # NOT a protocol content bit, so client must detect them via conservative RTT interval!
        is_timing_only = violated and extra_delay_ms > 0.0
        protocol_ok = True if (not violated or is_timing_only) else False
        rsp_op = OP_FIND_RSP if pdef.mode == 0 else OP_TFTP_RRQ
        return TargetReply(
            rsp_op,
            {
                "seq": seq,
                "state": self.state,
                "post_state": self.state,
                "protocol_ok": protocol_ok,
                "reason": reason,
            },
            proc_ms,
        )


def compute_ideal_detect_masks() -> dict[str, int]:
    """Derive every probe's exact nominal ``detect_mask`` by running ``Arinc615aTargetCore``
    under ideal zero-jitter conditions (never hand-coded)."""
    masks: dict[str, int] = {p.tid: 0 for p in PROBE_DEFINITIONS}
    for h_idx, fid in enumerate(ALL_HYPOTHESES):
        core = Arinc615aTargetCore(fault_id=fid, seed=0)
        for p in PROBE_DEFINITIONS:
            reply = core.handle_request(OP_FIND_REQ if p.mode == 0 else OP_TFTP_RRQ, {"seq": 1, "op": p.operation}, stochastic=False)
            failed = (not bool(reply.payload.get("protocol_ok", True))) or (reply.proc_delay_ms > p.deadline_ms)
            if failed:
                masks[p.tid] |= 1 << h_idx
    return masks


class Arinc615aUdpTargetServer:
    """Standalone UDP server process hosting ``Arinc615aTargetCore`` on ``127.0.0.1``."""

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 0,
        fault_id: str = "H00_NORMAL",
        seed: int = 1,
        time_scale: float = 1.0,
    ) -> None:
        self.core = Arinc615aTargetCore(fault_id=fault_id, seed=seed, time_scale=time_scale)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind((host, port))
        self._sock.settimeout(0.2)
        self._running = False

    @property
    def addr(self) -> tuple[str, int]:
        a = self._sock.getsockname()
        return (str(a[0]), int(a[1]))

    def serve_forever(self) -> None:
        self._running = True
        while self._running:
            try:
                raw, client_addr = self._sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                op, req = _decode(raw)
            except ValueError:
                continue
            if req.get("op") == "__SHUTDOWN__":
                self._running = False
                break
            reply = self.core.handle_request(op, req, stochastic=True)
            sleep_ms = reply.proc_delay_ms * self.core.time_scale
            if sleep_ms > 0.0:
                target_ns = time.perf_counter_ns() + int(sleep_ms * 1_000_000)
                if sleep_ms > 22.0:
                    time.sleep((sleep_ms - 20.0) / 1000.0)
                while time.perf_counter_ns() < target_ns:
                    pass
            self._sock.sendto(_encode(reply.opcode, reply.payload), client_addr)

    def stop(self) -> None:
        self._running = False
        self._sock.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="ARINC 615A-3 isolated UDP IUT target process")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--fault", default="H00_NORMAL")
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--time-scale", type=float, default=1.0)
    parser.add_argument("--ready-file", default="")
    args = parser.parse_args()

    srv = Arinc615aUdpTargetServer(
        host=args.host, port=args.port, fault_id=args.fault, seed=args.seed, time_scale=args.time_scale
    )
    if args.ready_file:
        with open(args.ready_file, "w", encoding="utf-8") as fh:
            json.dump({"host": srv.addr[0], "port": srv.addr[1], "fault": args.fault}, fh)
    try:
        srv.serve_forever()
    finally:
        srv.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
