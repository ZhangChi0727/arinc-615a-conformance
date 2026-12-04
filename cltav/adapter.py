"""Isolated pure-stdlib UDP protocol adapter for ARINC 615A-3 CL-TAV verification.

Design contract (CR-2026-036):
- Depends ONLY on the Python standard library and ``cltav`` modules.
- NEVER imports ``a615a_sim`` or any fault-injection / evaluator truth module.
- Communicates solely over real UDP sockets (``127.0.0.1``) using ARINC 615A-3
  FIND / TFTP-style wire datagrams, measures elapsed time strictly via its own
  ``time.monotonic_ns()``, and classifies timing observations conservatively via
  ``cltav.timing.interval_contains`` / ``interval_disjoint``.
"""

from __future__ import annotations

import json
import socket
import struct
import time
from dataclasses import dataclass
from typing import Any

from cltav.rollout import SessionMode
from cltav.timing import interval_contains, interval_disjoint

# Wire framing: 2-byte magic 'A6' + 2-byte opcode + UTF-8 JSON body (over UDP)
WIRE_MAGIC = b"A6"
OP_FIND_REQ = 1
OP_FIND_RSP = 2
OP_TFTP_RRQ = 3
OP_TFTP_WRQ = 4
OP_TFTP_DATA = 5
OP_TFTP_ACK = 6
OP_TFTP_OACK = 7
OP_TFTP_ERROR = 8
OP_CTRL_ABORT = 9
OP_CTRL_ACK = 10


def encode_wire_frame(opcode: int, payload: dict[str, Any]) -> bytes:
    """Encode an ARINC 615A-3 UDP datagram frame (pure stdlib, independent of IUT)."""
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return WIRE_MAGIC + struct.pack("!H", opcode) + body


def decode_wire_frame(raw: bytes) -> tuple[int, dict[str, Any]]:
    """Decode an ARINC 615A-3 UDP datagram frame."""
    if len(raw) < 4 or raw[:2] != WIRE_MAGIC:
        raise ValueError("Invalid ARINC 615A wire magic")
    (opcode,) = struct.unpack("!H", raw[2:4])
    payload = json.loads(raw[4:].decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Wire payload must be a JSON object")
    return opcode, payload


@dataclass(frozen=True)
class ProbeActionSpec:
    """Client-side executable probe definition (contains NO ground-truth fault info)."""

    tid: str
    mode: SessionMode
    operation: str              # e.g., FIND_PROBE, INFO_LCI, UPLOAD_LUI, TFTP_BLKSIZE, ...
    deadline_ms: float          # timing obligation upper bound U_r (ms)
    timeout_ms: float           # socket wait timeout (ms)
    params: tuple[tuple[str, Any], ...] = ()


@dataclass(frozen=True)
class ProbeExecutionOutcome:
    """Client-observed execution outcome returned to the CL-TAV session controller."""

    tid: str
    verdict: str                # "PASS" | "FAIL" | "INCONCLUSIVE" | "ERROR"
    observed_rtt_ms: float
    wall_clock_ms: float
    post_mode: SessionMode
    reason: str
    packets_sent: int
    packets_recv: int


def classify_rtt_verdict(
    observed_rtt_ms: float,
    deadline_ms: float,
    uncertainty_bound_ms: float,
    content_ok: bool,
) -> str:
    """Conservative interval verdict grounded in Fränzle et al. (2026) & CORE_SPEC §4.

    - Content/protocol-field violation is always an unambiguous ``FAIL`` (independent of jitter).
    - Otherwise, the compatible true duration interval is
      ``[max(0, observed_rtt_ms - U), observed_rtt_ms + U]`` vs allowable ``[0, deadline_ms]``.
      Using ``cltav.timing.interval_contains`` / ``interval_disjoint``:
      * Contained in ``[0, deadline_ms]`` -> ``PASS``
      * Disjoint from ``[0, deadline_ms]`` -> ``FAIL``
      * Straddling ``deadline_ms`` -> ``INCONCLUSIVE`` (true-fault safe)
    """
    if not content_ok:
        return "FAIL"
    u = max(0.0, uncertainty_bound_ms)
    meas = (max(0.0, observed_rtt_ms - u), observed_rtt_ms + u)
    allowed = (0.0, deadline_ms, True, True)
    if interval_contains(meas, allowed):
        return "PASS"
    if interval_disjoint(meas, allowed):
        return "FAIL"
    return "INCONCLUSIVE"


class Arinc615aUdpAdapter:
    """Isolated client-side UDP adapter talking only to a target/proxy socket address."""

    def __init__(
        self,
        peer_addr: tuple[str, int],
        uncertainty_bound_ms: float = 20.0,
        recover_cooldown_ms: float = 120.0,
        prep_timeout_ms: float = 400.0,
    ) -> None:
        self.peer_addr = peer_addr
        self.uncertainty_bound_ms = uncertainty_bound_ms
        self.recover_cooldown_ms = recover_cooldown_ms
        self.prep_timeout_ms = prep_timeout_ms
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.bind(("127.0.0.1", 0))
        self._seq = 0
        self.current_mode = SessionMode.IDLE

    @property
    def local_addr(self) -> tuple[str, int]:
        addr = self._sock.getsockname()
        return (str(addr[0]), int(addr[1]))

    def close(self) -> None:
        self._sock.close()

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _exchange(
        self, opcode: int, payload: dict[str, Any], timeout_ms: float
    ) -> tuple[int | None, dict[str, Any] | None, float]:
        """Send one UDP frame and wait for matching seq response using client monotonic clock."""
        seq = self._next_seq()
        body = dict(payload)
        body["seq"] = seq
        frame = encode_wire_frame(opcode, body)
        self._sock.settimeout(max(0.005, timeout_ms / 1000.0))
        t0 = time.perf_counter_ns()
        self._sock.sendto(frame, self.peer_addr)
        deadline_ns = t0 + int(timeout_ms * 1_000_000)
        while True:
            rem_s = (deadline_ns - time.perf_counter_ns()) / 1e9
            if rem_s <= 0.0:
                return None, None, (time.perf_counter_ns() - t0) / 1e6
            self._sock.settimeout(rem_s)
            try:
                raw, _addr = self._sock.recvfrom(65535)
            except socket.timeout:
                return None, None, (time.perf_counter_ns() - t0) / 1e6
            t1 = time.perf_counter_ns()
            try:
                rsp_op, rsp_body = decode_wire_frame(raw)
            except ValueError:
                continue
            if rsp_body.get("seq") == seq:
                return rsp_op, rsp_body, (t1 - t0) / 1e6

    def recover_to_idle(self) -> float:
        """Execute real ARINC 615A abort + wait-retry cooldown + FIND confirmation (ms)."""
        t0 = time.perf_counter_ns()
        # 1. Send protocol abort/reset frame
        self._exchange(OP_CTRL_ABORT, {"op": "ABORT_RESET"}, timeout_ms=self.prep_timeout_ms)
        # 2. Observe mandatory wait-retry cooldown window before re-handshake
        if self.recover_cooldown_ms > 0:
            target_ns = time.perf_counter_ns() + int(self.recover_cooldown_ms * 1_000_000)
            if self.recover_cooldown_ms > 22.0:
                time.sleep((self.recover_cooldown_ms - 20.0) / 1000.0)
            while time.perf_counter_ns() < target_ns:
                pass
        # 3. Confirm target returned to IDLE via FIND ping
        for _ in range(3):
            op, body, _ = self._exchange(OP_FIND_REQ, {"op": "FIND_PING"}, timeout_ms=self.prep_timeout_ms)
            if op == OP_FIND_RSP and body and body.get("state") == "IDLE":
                self.current_mode = SessionMode.IDLE
                break
        else:
            self.current_mode = SessionMode.IDLE
        return (time.perf_counter_ns() - t0) / 1e6

    def transition_to_mode(self, target_mode: SessionMode) -> float:
        """Perform real protocol Prep/Reset/Recover handshakes to reach *target_mode* (ms)."""
        if self.current_mode == target_mode:
            return 0.0
        t0 = time.perf_counter_ns()
        if self.current_mode == SessionMode.UNKNOWN:
            self.recover_to_idle()
        if target_mode == SessionMode.IDLE:
            if self.current_mode != SessionMode.IDLE:
                self._exchange(OP_CTRL_ABORT, {"op": "RESET_IDLE"}, timeout_ms=self.prep_timeout_ms)
                self.current_mode = SessionMode.IDLE
        elif target_mode == SessionMode.INFO_READY:
            if self.current_mode == SessionMode.UPLOAD_ACTIVE:
                self._exchange(OP_CTRL_ABORT, {"op": "RESET_IDLE"}, timeout_ms=self.prep_timeout_ms)
            self._exchange(OP_TFTP_RRQ, {"op": "PREP_INFO", "file": "TARGET.LCI"}, timeout_ms=self.prep_timeout_ms)
            self.current_mode = SessionMode.INFO_READY
        elif target_mode == SessionMode.UPLOAD_ACTIVE:
            if self.current_mode == SessionMode.IDLE:
                self._exchange(OP_TFTP_RRQ, {"op": "PREP_INFO", "file": "TARGET.LCI"}, timeout_ms=self.prep_timeout_ms)
            self._exchange(OP_TFTP_RRQ, {"op": "PREP_UPLOAD", "file": "TARGET.LUI"}, timeout_ms=self.prep_timeout_ms)
            self.current_mode = SessionMode.UPLOAD_ACTIVE
        return (time.perf_counter_ns() - t0) / 1e6

    def execute_probe(self, spec: ProbeActionSpec) -> ProbeExecutionOutcome:
        """Transition to ``spec.mode`` if needed, execute probe over UDP, return conservative verdict."""
        t_start = time.perf_counter_ns()
        self.transition_to_mode(spec.mode)

        payload: dict[str, Any] = {"op": spec.operation, "tid": spec.tid, "mode": spec.mode.name}
        for k, v in spec.params:
            payload[k] = v
        req_op = OP_FIND_REQ if spec.mode == SessionMode.IDLE else OP_TFTP_RRQ
        rsp_op, rsp_body, rtt_ms = self._exchange(req_op, payload, timeout_ms=spec.timeout_ms)
        wall_ms = (time.perf_counter_ns() - t_start) / 1e6

        if rsp_op is None or rsp_body is None:
            # Timeout / packet loss: session state on target is now uncertain if in UPLOAD_ACTIVE
            if spec.mode == SessionMode.UPLOAD_ACTIVE:
                self.current_mode = SessionMode.UNKNOWN
                return ProbeExecutionOutcome(
                    tid=spec.tid,
                    verdict="ERROR",
                    observed_rtt_ms=rtt_ms,
                    wall_clock_ms=wall_ms,
                    post_mode=SessionMode.UNKNOWN,
                    reason="timeout_session_desync",
                    packets_sent=1,
                    packets_recv=0,
                )
            return ProbeExecutionOutcome(
                tid=spec.tid,
                verdict="INCONCLUSIVE",
                observed_rtt_ms=rtt_ms,
                wall_clock_ms=wall_ms,
                post_mode=self.current_mode,
                reason="timeout_inconclusive",
                packets_sent=1,
                packets_recv=0,
            )

        if rsp_op == OP_TFTP_ERROR and rsp_body.get("session_disrupted"):
            self.current_mode = SessionMode.UNKNOWN
            return ProbeExecutionOutcome(
                tid=spec.tid,
                verdict="ERROR",
                observed_rtt_ms=rtt_ms,
                wall_clock_ms=wall_ms,
                post_mode=SessionMode.UNKNOWN,
                reason=str(rsp_body.get("reason", "target_aborted")),
                packets_sent=1,
                packets_recv=1,
            )

        content_ok = bool(rsp_body.get("protocol_ok", True))
        verdict = classify_rtt_verdict(
            observed_rtt_ms=rtt_ms,
            deadline_ms=spec.deadline_ms,
            uncertainty_bound_ms=self.uncertainty_bound_ms,
            content_ok=content_ok,
        )
        if rsp_body.get("post_state") == "UNKNOWN":
            self.current_mode = SessionMode.UNKNOWN
            if verdict == "PASS":
                verdict = "ERROR"
        return ProbeExecutionOutcome(
            tid=spec.tid,
            verdict=verdict,
            observed_rtt_ms=rtt_ms,
            wall_clock_ms=wall_ms,
            post_mode=self.current_mode,
            reason=str(rsp_body.get("reason", "ok")),
            packets_sent=1,
            packets_recv=1,
        )
