"""ARINC 615A-3 stateful target responder, fault injector, UDP impairment proxy, and oracle.

Built on top of ``a615a_sim.tftp`` for Stage 3B (CR-2026-036) dual-track evaluation.
"""

from .catalog import (
    ALL_HYPOTHESES,
    DEV_FAULT_IDS,
    FAULT_CATALOG,
    HELD_OUT_FAULT_IDS,
    IMPAIRMENT_PROFILES,
    PROBE_DEFINITIONS,
    FaultSpec,
    ImpairmentProfile,
    ProbeDefinition,
)
from .oracle import IndependentOracle, OracleVerdict

__all__ = [
    "ALL_HYPOTHESES",
    "DEV_FAULT_IDS",
    "FAULT_CATALOG",
    "HELD_OUT_FAULT_IDS",
    "IMPAIRMENT_PROFILES",
    "PROBE_DEFINITIONS",
    "FaultSpec",
    "ImpairmentProfile",
    "IndependentOracle",
    "OracleVerdict",
    "ProbeDefinition",
]
