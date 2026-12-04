"""Timing, instance pairing, and bounded four-valued interval verdicts for CL-TAV.

Pure standard library module. Implements:
1. Instance-paired ownership replay (`match_r`, `replay_instances`, `no_response`,
   `t2_holds`) migrated from the bounded silence specification.
2. Interval-containment timing verdict (`interpret_timed_observation`) promoted
   under CR-2026-035 S-2 as a bounded specification function.
"""

from __future__ import annotations

from typing import Callable

from cltav.types import (
    Disposition,
    Event,
    EventKind,
    InstanceOutcome,
    PairingPolicy,
    TimedObligation,
)


def expired(delta: float, upper_bound: float, upper_closed: bool) -> bool:
    if upper_closed:
        return delta > upper_bound
    return delta >= upper_bound


def match_r(
    obligation: TimedObligation,
    trigger: Event,
    candidate: Event,
    active_same_key: tuple[Event, ...],
) -> str:
    """Instance matcher: response type, correlation key, pairing policy, and j > i."""
    if candidate.index <= trigger.index:
        return "NONE"
    if candidate.req != trigger.req or candidate.key != trigger.key:
        return "NONE"
    if candidate.kind not in {EventKind.RESP, EventKind.CANCEL, EventKind.SUPERSEDE}:
        return "NONE"
    same = tuple(ev for ev in active_same_key if ev.key == trigger.key)
    if obligation.pairing is PairingPolicy.UNIQUE_KEY:
        if len(same) > 1:
            return "ERROR"
        if len(same) == 1 and same[0].index == trigger.index:
            return "MATCH"
        return "NONE"
    if not same:
        return "NONE"
    chosen = (
        min(same, key=lambda ev: ev.index)
        if obligation.pairing is PairingPolicy.FIFO
        else max(same, key=lambda ev: ev.index)
    )
    return "MATCH" if chosen.index == trigger.index else "NONE"


def replay_instances(
    obligation: TimedObligation,
    trace: tuple[Event, ...],
    t_H: float | None = None,
) -> dict[int, InstanceOutcome]:
    """Shared ownership replay for bounded-response and silence markers."""
    events = tuple(sorted(trace, key=lambda ev: ev.index))
    active: dict[str, list[Event]] = {}
    outcomes: dict[int, InstanceOutcome] = {}

    def close(target: Event, disp: Disposition, closer: Event) -> None:
        outcomes[target.index] = InstanceOutcome(disp, closer)
        bucket = active.get(target.key, [])
        active[target.key] = [item for item in bucket if item.index != target.index]

    for ev in events:
        if t_H is not None and ev.time > t_H:
            break
        if ev.req != obligation.trigger.req:
            continue
        if ev.kind is EventKind.TRIG:
            same = list(active.get(ev.key, []))
            if (
                same
                and obligation.pairing is PairingPolicy.UNIQUE_KEY
                and not obligation.concurrent_same_key
            ):
                for old in same:
                    close(old, Disposition.SUPERSEDED, ev)
            active.setdefault(ev.key, []).append(ev)
            outcomes[ev.index] = InstanceOutcome(Disposition.ACTIVE)
            continue
        same = tuple(active.get(ev.key, []))
        owner: Event | None = None
        ambiguous = False
        for item in same:
            verdict = match_r(obligation, item, ev, same)
            if verdict == "ERROR":
                ambiguous = True
                break
            if verdict == "MATCH":
                owner = item
        if ambiguous:
            for old in same:
                outcomes[old.index] = InstanceOutcome(Disposition.ERROR, ev)
            active[ev.key] = []
            continue
        if owner is None:
            continue
        if ev.kind is EventKind.RESP:
            close(owner, Disposition.DISCHARGED, ev)
        elif ev.kind is EventKind.CANCEL:
            close(owner, Disposition.CANCELLED, ev)
        elif ev.kind is EventKind.SUPERSEDE:
            close(owner, Disposition.SUPERSEDED, ev)
            successor = Event(ev.index, ev.time, EventKind.TRIG, ev.key, ev.req)
            active.setdefault(ev.key, []).append(successor)
            outcomes[successor.index] = InstanceOutcome(Disposition.ACTIVE)
    return outcomes


def instance_outcome(
    obligation: TimedObligation,
    trace: tuple[Event, ...],
    t_H: float | None = None,
) -> InstanceOutcome:
    outcomes = replay_instances(obligation, trace, t_H)
    return outcomes.get(obligation.trigger.index, InstanceOutcome(Disposition.ACTIVE))


def instance_disposition(
    obligation: TimedObligation,
    trace: tuple[Event, ...],
    t_H: float,
) -> Disposition:
    return instance_outcome(obligation, trace, t_H).disposition


def paired_response(
    obligation: TimedObligation,
    trace: tuple[Event, ...],
    t_H: float | None = None,
) -> Event | None:
    rec = instance_outcome(obligation, trace, t_H)
    if rec.disposition is not Disposition.DISCHARGED:
        return None
    closer = rec.closer
    if closer is None or closer.kind is not EventKind.RESP:
        return None
    return closer


def no_response(
    obligation: TimedObligation,
    trace: tuple[Event, ...],
    t_H: float,
) -> bool | Disposition:
    """Instance no-response marker: expired still-active instance (not protocol FAIL)."""
    rec = instance_outcome(obligation, trace, t_H)
    if rec.disposition is Disposition.ERROR:
        return Disposition.ERROR
    if rec.disposition is not Disposition.ACTIVE:
        return False
    trig = obligation.trigger
    return expired(t_H - trig.time, obligation.upper_bound, obligation.upper_closed)


def t2_holds(
    obligation: TimedObligation,
    trace: tuple[Event, ...],
    lower_bound: float = 0.0,
) -> bool:
    """Bounded-response schematic using the shared ownership replay."""
    rec = instance_outcome(obligation, trace, t_H=None)
    if rec.disposition is Disposition.ERROR:
        return False
    closer = rec.closer
    if (
        rec.disposition is not Disposition.DISCHARGED
        or closer is None
        or closer.kind is not EventKind.RESP
    ):
        return False
    delta = closer.time - obligation.trigger.time
    if delta < lower_bound:
        return False
    if expired(delta, obligation.upper_bound, obligation.upper_closed):
        return False
    return True


def interval_contains(
    m: tuple[float, float],
    n: tuple[float, float, bool, bool],
) -> bool:
    (m_lo, m_hi), (n_lo, n_hi, c_lo, c_hi) = m, n
    lo_ok = m_lo > n_lo or (m_lo == n_lo and c_lo)
    hi_ok = m_hi < n_hi or (m_hi == n_hi and c_hi)
    return lo_ok and hi_ok


def interval_disjoint(
    m: tuple[float, float],
    n: tuple[float, float, bool, bool],
) -> bool:
    (m_lo, m_hi), (n_lo, n_hi, c_lo, c_hi) = m, n
    if m_hi < n_lo:
        return True
    if m_hi == n_lo and not c_lo:
        return True
    if m_lo > n_hi:
        return True
    if m_lo == n_hi and not c_hi:
        return True
    return False


def interpret_timed_observation(
    ownership: object,
    measurement_interval: tuple[float, float],
    xi: object,
    N_r: tuple[float, float, bool, bool],
    D_r: tuple[float, float],
    match: Callable[[object, object], object],
) -> str:
    """Bounded four-valued interval timing verdict (CR-2026-035 S-2).

    Returns one of ``"PASS"``, ``"FAIL"``, ``"INCONCLUSIVE"``, ``"ERROR"``.
    Empty measurement domain or ambiguous/missing ownership yields ``"ERROR"``.
    No-response expiration checks closed/open upper bound against ``lower_horizon``.
    """
    pair = match(ownership, xi)
    if pair is None or pair == "ambiguous":
        return "ERROR"
    if pair == "legit":
        lo, hi = measurement_interval
        d_lo, d_hi = D_r
        m = (max(lo, d_lo), min(hi, d_hi))
        if m[0] > m[1]:
            return "ERROR"
        if interval_contains(m, N_r):
            return "PASS"
        if interval_disjoint(m, N_r):
            return "FAIL"
        return "INCONCLUSIVE"
    if isinstance(pair, dict):
        lower_horizon = pair["lower_horizon"]
        upper = N_r[1]
        is_expired = lower_horizon > upper if pair["closed"] else lower_horizon >= upper
        return "FAIL" if is_expired else "INCONCLUSIVE"
    return "ERROR"
