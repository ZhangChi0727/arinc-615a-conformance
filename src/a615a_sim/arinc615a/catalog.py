"""Controlled ARINC 615A-3 fault injection catalog (8 Dev / 16 Held-Out) and probe suite.

Implements CR-2026-036:
- 25 hypotheses = H00_NORMAL + 8 Dev faults + 16 strictly unseen Held-Out faults
  across 5 ARINC 615A-3 / RFC 1350 / RFC 2347 protocol fault families.
- 28 protocol probes spanning IDLE, INFO_READY, and UPLOAD_ACTIVE whose trade-offs
  emerge naturally from ARINC 615A-3 protocol mechanics (tight multi-layer UPLOAD/INFO
  probes vs relaxed single-concern read-only probes).
- 5 network impairment profiles (2 Dev calibration + 3 unseen Held-Out evaluation).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FaultSpec:
    fid: str
    family: str
    split: str            # "NORMAL" | "DEV" | "HELD_OUT"
    description: str


FAULT_CATALOG: tuple[FaultSpec, ...] = (
    FaultSpec("H00_NORMAL", "NORMAL", "NORMAL", "Nominal compliant ARINC 615A-3 target"),
    # F1: FIND discovery & target identification (1 Dev / 3 Held-Out)
    FaultSpec("H01", "F1_FIND", "DEV", "FIND response latency exceeds tight discovery window"),
    FaultSpec("H02", "F1_FIND", "HELD_OUT", "FIND response header field malformed"),
    FaultSpec("H03", "F1_FIND", "HELD_OUT", "FIND silently drops initial discovery packet"),
    FaultSpec("H04", "F1_FIND", "HELD_OUT", "FIND target hardware identifier mismatch"),
    # F2: INFORMATION .LCI / .LCL / .LCS (1 Dev / 4 Held-Out)
    FaultSpec("H05", "F2_INFO", "DEV", "LCI returns invalid rejection status code"),
    FaultSpec("H06", "F2_INFO", "HELD_OUT", "LCI response delay approaches deadline boundary"),
    FaultSpec("H07", "F2_INFO", "HELD_OUT", "LCL list length or checksum mismatch"),
    FaultSpec("H08", "F2_INFO", "HELD_OUT", "LCS status stalls in non-ready state"),
    FaultSpec("H09", "F2_INFO", "HELD_OUT", "INFO phase returns unexpected TFTP ERROR code"),
    # F3: UPLOAD initialization .LUI / .LUR (2 Dev / 3 Held-Out)
    FaultSpec("H10", "F3_UPL_INIT", "DEV", "LUI initialization delay exceeds bound"),
    FaultSpec("H11", "F3_UPL_INIT", "HELD_OUT", "LUI returns inverted accept/reject flag"),
    FaultSpec("H12", "F3_UPL_INIT", "DEV", "LUR list parsing triggers session abort"),
    FaultSpec("H13", "F3_UPL_INIT", "HELD_OUT", "Missing LUS(0001) upload-accepted status"),
    FaultSpec("H14", "F3_UPL_INIT", "HELD_OUT", "Repeated LUI locks target session into aborted state"),
    # F4: TFTP transfer, options, rollover & TID (2 Dev / 3 Held-Out)
    FaultSpec("H15", "F4_TFTP", "DEV", "OACK blksize option ignored (falls back to 512)"),
    FaultSpec("H16", "F4_TFTP", "HELD_OUT", "OACK timeout option not applied"),
    FaultSpec("H17", "F4_TFTP", "DEV", "Block rollover wraps 65535->0 instead of 65535->1"),
    FaultSpec("H18", "F4_TFTP", "HELD_OUT", "Rogue TID packet does not emit RFC 1350 ERROR(5)"),
    FaultSpec("H19", "F4_TFTP", "HELD_OUT", "Duplicate DATA block fails to re-ACK"),
    # F5: Status reporting .LUS & Abort/Retry cleanup (2 Dev / 3 Held-Out)
    FaultSpec("H20", "F5_STATUS_ABORT", "DEV", "LUS periodic status jitter exceeds deadline"),
    FaultSpec("H21", "F5_STATUS_ABORT", "HELD_OUT", "LUS progress counter stalls or regresses"),
    FaultSpec("H22", "F5_STATUS_ABORT", "HELD_OUT", "Missing terminal LUS(0003) completion status"),
    FaultSpec("H23", "F5_STATUS_ABORT", "DEV", "Target fails to release session on abort (forces cooldown)"),
    FaultSpec("H24", "F5_STATUS_ABORT", "HELD_OUT", "Dirty upload context persists after interruption"),
)

ALL_HYPOTHESES: tuple[str, ...] = tuple(f.fid for f in FAULT_CATALOG)
DEV_FAULT_IDS: tuple[str, ...] = tuple(f.fid for f in FAULT_CATALOG if f.split == "DEV")
HELD_OUT_FAULT_IDS: tuple[str, ...] = tuple(f.fid for f in FAULT_CATALOG if f.split == "HELD_OUT")


@dataclass(frozen=True)
class ProbeDefinition:
    """Protocol-level ARINC 615A-3 probe metadata (no ground-truth fault IDs)."""

    tid: str
    mode: int                 # 0=IDLE, 1=INFO_READY, 2=UPLOAD_ACTIVE
    operation: str
    style: str                # "COMPOSITE_TIGHT" | "CONSERVATIVE"
    nominal_proc_ms: float    # Target processing time (ms) under nominal conditions
    deadline_ms: float        # Timing obligation upper bound U_r (ms)
    timeout_ms: float         # Socket wait timeout (ms)
    n_round_trips: int        # Logical packet exchanges performed within probe


PROBE_DEFINITIONS: tuple[ProbeDefinition, ...] = (
    # ---- Composite / Tight-Deadline / Stateful Probes (high naive IG, real jitter/abort exposure) ----
    ProbeDefinition("P01_FIND_TIGHT_ALL", 0, "FIND_COMPOSITE", "COMPOSITE_TIGHT", 14.0, 38.0, 120.0, 1),
    ProbeDefinition("P02_INFO_TIGHT_ALL", 1, "INFO_COMPOSITE", "COMPOSITE_TIGHT", 16.0, 40.0, 125.0, 2),
    ProbeDefinition("P03_UPL_TIGHT_INIT", 2, "UPL_INIT_COMPOSITE", "COMPOSITE_TIGHT", 17.0, 41.0, 130.0, 2),
    ProbeDefinition("P04_TFTP_TIGHT_STRESS", 2, "TFTP_COMPOSITE", "COMPOSITE_TIGHT", 18.0, 42.0, 135.0, 3),
    ProbeDefinition("P05_UPL_TIGHT_STATUS", 2, "STATUS_ABORT_COMPOSITE", "COMPOSITE_TIGHT", 17.0, 41.0, 130.0, 2),
    ProbeDefinition("P06_UPL_CROSS_FULL", 2, "FULL_UPLOAD_SWEEP", "COMPOSITE_TIGHT", 20.0, 44.0, 140.0, 3),
    ProbeDefinition("P07_INFO_UPL_BRIDGE", 1, "INFO_LCI_LUI_BRIDGE", "COMPOSITE_TIGHT", 18.0, 42.0, 130.0, 2),
    ProbeDefinition("P08_UPL_ABORT_STRESS", 2, "UPLOAD_ABORT_BOUNDARY", "COMPOSITE_TIGHT", 16.0, 40.0, 130.0, 2),
    # ---- Conservative / Relaxed-Margin / Safe Probes (wider deadline, safe session preservation) ----
    ProbeDefinition("P09_FIND_SAFE_TIMING", 0, "FIND_SAFE_TIMING", "CONSERVATIVE", 22.0, 74.0, 190.0, 1),
    ProbeDefinition("P10_FIND_SAFE_HEADER", 0, "FIND_SAFE_HEADER", "CONSERVATIVE", 22.0, 76.0, 190.0, 1),
    ProbeDefinition("P11_FIND_SAFE_FIRSTPKT", 0, "FIND_SAFE_FIRSTPKT", "CONSERVATIVE", 25.0, 78.0, 190.0, 2),
    ProbeDefinition("P12_FIND_SAFE_TARGETID", 0, "FIND_SAFE_TARGETID", "CONSERVATIVE", 22.0, 76.0, 190.0, 1),
    ProbeDefinition("P13_INFO_SAFE_LCI_CODE", 1, "INFO_SAFE_LCI_CODE", "CONSERVATIVE", 24.0, 78.0, 190.0, 1),
    ProbeDefinition("P14_INFO_SAFE_LCI_TIME", 1, "INFO_SAFE_LCI_TIME", "CONSERVATIVE", 24.0, 76.0, 190.0, 1),
    ProbeDefinition("P15_INFO_SAFE_LCL_CHK", 1, "INFO_SAFE_LCL_CHK", "CONSERVATIVE", 26.0, 80.0, 190.0, 1),
    ProbeDefinition("P16_INFO_SAFE_LCS_RDY", 1, "INFO_SAFE_LCS_RDY", "CONSERVATIVE", 25.0, 78.0, 190.0, 1),
    ProbeDefinition("P17_INFO_SAFE_ERRCODE", 1, "INFO_SAFE_ERRCODE", "CONSERVATIVE", 24.0, 78.0, 190.0, 1),
    ProbeDefinition("P18_UPL_SAFE_LUI_TIME", 2, "UPL_SAFE_LUI_TIME", "CONSERVATIVE", 26.0, 78.0, 195.0, 1),
    ProbeDefinition("P19_UPL_SAFE_LUI_FLAG", 2, "UPL_SAFE_LUI_FLAG", "CONSERVATIVE", 25.0, 78.0, 195.0, 1),
    ProbeDefinition("P20_UPL_SAFE_LUR_PARSE", 2, "UPL_SAFE_LUR_PARSE", "CONSERVATIVE", 27.0, 80.0, 195.0, 1),
    ProbeDefinition("P21_UPL_SAFE_LUS0001", 2, "UPL_SAFE_LUS0001", "CONSERVATIVE", 26.0, 80.0, 195.0, 1),
    ProbeDefinition("P22_UPL_SAFE_LUI_REENTRY", 2, "UPL_SAFE_LUI_REENTRY", "CONSERVATIVE", 28.0, 82.0, 195.0, 2),
    ProbeDefinition("P23_TFTP_SAFE_BLKSIZE", 2, "TFTP_SAFE_BLKSIZE", "CONSERVATIVE", 26.0, 80.0, 195.0, 1),
    ProbeDefinition("P24_TFTP_SAFE_TIMEOUT", 2, "TFTP_SAFE_TIMEOUT", "CONSERVATIVE", 27.0, 80.0, 195.0, 1),
    ProbeDefinition("P25_TFTP_SAFE_ROLLOVER", 2, "TFTP_SAFE_ROLLOVER", "CONSERVATIVE", 28.0, 82.0, 195.0, 1),
    ProbeDefinition("P26_TFTP_SAFE_TID", 2, "TFTP_SAFE_TID", "CONSERVATIVE", 26.0, 80.0, 195.0, 1),
    ProbeDefinition("P27_TFTP_SAFE_DUPDATA", 2, "TFTP_SAFE_DUPDATA", "CONSERVATIVE", 27.0, 80.0, 195.0, 1),
    ProbeDefinition("P28_UPL_SAFE_LUS_JITTER", 2, "UPL_SAFE_LUS_JITTER", "CONSERVATIVE", 26.0, 78.0, 195.0, 1),
    ProbeDefinition("P29_UPL_SAFE_LUS_PROG", 2, "UPL_SAFE_LUS_PROG", "CONSERVATIVE", 26.0, 80.0, 195.0, 1),
    ProbeDefinition("P30_UPL_SAFE_LUS_END", 2, "UPL_SAFE_LUS_END", "CONSERVATIVE", 26.0, 80.0, 195.0, 1),
    ProbeDefinition("P31_UPL_SAFE_ABORT_REL", 2, "UPL_SAFE_ABORT_REL", "CONSERVATIVE", 28.0, 82.0, 195.0, 1),
    ProbeDefinition("P32_UPL_SAFE_CONTEXT", 2, "UPL_SAFE_CONTEXT", "CONSERVATIVE", 27.0, 80.0, 195.0, 1),
    # Mid-level family grouping conservative probes (safe multi-fault splitters)
    ProbeDefinition("P33_INFO_SAFE_FAMILY", 1, "INFO_SAFE_FAMILY", "CONSERVATIVE", 28.0, 82.0, 195.0, 1),
    ProbeDefinition("P34_UPL_SAFE_INIT_FAM", 2, "UPL_SAFE_INIT_FAM", "CONSERVATIVE", 30.0, 84.0, 195.0, 1),
    ProbeDefinition("P35_TFTP_SAFE_FAMILY", 2, "TFTP_SAFE_FAMILY", "CONSERVATIVE", 30.0, 84.0, 195.0, 1),
    ProbeDefinition("P36_STATUS_SAFE_FAMILY", 2, "STATUS_SAFE_FAMILY", "CONSERVATIVE", 30.0, 84.0, 195.0, 1),
)


@dataclass(frozen=True)
class ImpairmentProfile:
    """Stochastic network impairment profile for UDP proxy and calibrated Track 2."""

    pid: str
    split: str                # "DEV" | "HELD_OUT"
    one_way_delay_ms: float   # Nominal one-way propagation delay (ms)
    jitter_std_ms: float      # One-way jitter scale (ms)
    loss_prob: float          # Baseline per-packet drop probability
    burst_prob: float         # Gilbert-Elliott bad-state entry prob (0 = iid loss)
    heavy_tail_prob: float    # Probability of heavy-tail delay spike (ms)
    heavy_tail_ms: float      # Magnitude of heavy-tail spike (ms)
    declared_u_ms: float      # Client's conservative timing uncertainty bound U (ms)


IMPAIRMENT_PROFILES: dict[str, ImpairmentProfile] = {
    "P_DEV_LOW": ImpairmentProfile(
        pid="P_DEV_LOW", split="DEV",
        one_way_delay_ms=3.0, jitter_std_ms=2.2, loss_prob=0.01,
        burst_prob=0.0, heavy_tail_prob=0.0, heavy_tail_ms=0.0,
        declared_u_ms=13.0,
    ),
    "P_DEV_MID": ImpairmentProfile(
        pid="P_DEV_MID", split="DEV",
        one_way_delay_ms=5.0, jitter_std_ms=3.6, loss_prob=0.03,
        burst_prob=0.04, heavy_tail_prob=0.0, heavy_tail_ms=0.0,
        declared_u_ms=16.0,
    ),
    "P_HELD_JITTER": ImpairmentProfile(
        pid="P_HELD_JITTER", split="HELD_OUT",
        one_way_delay_ms=5.5, jitter_std_ms=4.5, loss_prob=0.02,
        burst_prob=0.03, heavy_tail_prob=0.0, heavy_tail_ms=0.0,
        declared_u_ms=18.0,
    ),
    "P_HELD_BURST": ImpairmentProfile(
        pid="P_HELD_BURST", split="HELD_OUT",
        one_way_delay_ms=4.5, jitter_std_ms=3.5, loss_prob=0.04,
        burst_prob=0.14, heavy_tail_prob=0.0, heavy_tail_ms=0.0,
        declared_u_ms=16.0,
    ),
    # Deliberate out-of-bound heavy-tail stress profile (tests graceful degradation when Premise R4 is violated)
    "P_HELD_HEAVY": ImpairmentProfile(
        pid="P_HELD_HEAVY", split="HELD_OUT",
        one_way_delay_ms=5.0, jitter_std_ms=4.2, loss_prob=0.03,
        burst_prob=0.05, heavy_tail_prob=0.18, heavy_tail_ms=16.0,
        declared_u_ms=16.0,
    ),
}
