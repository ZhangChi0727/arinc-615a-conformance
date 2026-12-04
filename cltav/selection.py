"""Prediction projection, resource admission, and one-step minimax selection for CL-TAV.

Pure standard library module. Adversary model excludes ERROR and UNKNOWN from
the worst-case remaining-set score s(t) = max_{C in C_t} |C|.
"""

from __future__ import annotations

from typing import Any

from cltav.types import (
    Action,
    ActionKind,
    Decision,
    Gamma,
    History,
    PredictionGapError,
    PredictionResult,
    QStatus,
    ResourceMode,
    Session,
    is_strict_int,
)


def remaining_ok(session: Session, cost: int) -> bool:
    if not is_strict_int(cost) or cost < session.cmin:
        return False
    if session.mode is ResourceMode.BUDGET:
        assert session.remaining_B is not None
        return cost <= session.remaining_B
    assert session.Kmax is not None
    return session.rounds < session.Kmax


def resource_exhausted(session: Session) -> bool:
    if session.mode is ResourceMode.BUDGET:
        assert session.remaining_B is not None
        return session.remaining_B < session.cmin
    assert session.Kmax is not None
    return session.rounds >= session.Kmax


def recover_eligible(action: Action) -> bool:
    """Unknown-effect recovery requires explicit recover_when_unknown eligibility."""
    return (
        action.kind is ActionKind.RECOVER
        and action.recover_when_unknown is True
        and isinstance(action.next_q, str)
        and action.next_q != ""
    )


def remaining_after(action: Action, hk: set[str], obs: frozenset[str]) -> set[str]:
    del action
    return set(hk) & set(obs)


def current_valid_classes(action: Action, hk: set[str]) -> tuple[set[str], ...]:
    """Project declared observation classes onto Hk and keep nonempty valid classes."""
    if not action.obs_classes:
        return ()
    return tuple(
        remaining
        for obs in action.obs_classes
        if (remaining := remaining_after(action, hk, obs))
    )


def is_prediction_gap(action: Action, hk: set[str]) -> bool:
    return (
        action.kind is ActionKind.TEST
        and bool(action.obs_classes)
        and not current_valid_classes(action, hk)
    )


def require_no_prediction_gap(session: Session, library: list[Action]) -> None:
    if session.q_status is QStatus.UNKNOWN:
        return
    for action in library:
        if session.q not in action.enabled_at:
            continue
        if is_prediction_gap(action, session.Hk):
            raise PredictionGapError(action.id)


def can_strictly_reduce(action: Action, hk: set[str]) -> bool:
    """True iff some currently valid nonempty class leaves a proper subset of Hk."""
    if action.kind is not ActionKind.TEST or not hk:
        return False
    if is_prediction_gap(action, hk):
        raise PredictionGapError(action.id)
    if action.obs_classes:
        valid = current_valid_classes(action, hk)
        return any(len(survivors) < len(hk) for survivors in valid)
    if action.worst_remaining is not None:
        return 0 < action.worst_remaining < len(hk)
    return False


def worst_remaining_count(action: Action, hk: set[str]) -> int:
    if is_prediction_gap(action, hk):
        raise PredictionGapError(action.id)
    valid = current_valid_classes(action, hk)
    if valid:
        return max(len(survivors) for survivors in valid)
    if action.worst_remaining is not None:
        return action.worst_remaining
    return len(hk)


def admissible(session: Session, library: list[Action]) -> list[Action]:
    if session.stop:
        return []
    out: list[Action] = []
    for action in library:
        if not remaining_ok(session, action.cost):
            continue
        if session.q_status is QStatus.UNKNOWN:
            if recover_eligible(action):
                out.append(action)
            continue
        if action.kind is ActionKind.RECOVER:
            continue
        if session.q not in action.enabled_at:
            continue
        out.append(action)
    return out


def select(session: Session, actions: list[Action]) -> Action | None:
    if not actions:
        return None
    tests = [action for action in actions if can_strictly_reduce(action, session.Hk)]
    if tests:
        return sorted(
            tests,
            key=lambda item: (worst_remaining_count(item, session.Hk), item.cost, item.id),
        )[0]
    preps = [action for action in actions if action.kind is ActionKind.PREP]
    if preps:
        return sorted(preps, key=lambda item: (item.cost, item.id))[0]
    recovers = [action for action in actions if recover_eligible(action)]
    if not recovers:
        return None
    return sorted(recovers, key=lambda item: (item.cost, item.id))[0]


def classify_empty(session: Session, library: list[Action]) -> str:
    if session.q_status is QStatus.UNKNOWN:
        eligible_recovers = [action for action in library if recover_eligible(action)]
        if eligible_recovers:
            return "Stop-Budget"
        return "Stop-Error"
    enabled = [
        action
        for action in library
        if action.kind is not ActionKind.RECOVER and session.q in action.enabled_at
    ]
    distinguisher = [action for action in enabled if can_strictly_reduce(action, session.Hk)]
    preps = [action for action in enabled if action.kind is ActionKind.PREP]
    if distinguisher or preps:
        return "Stop-Budget"
    return "Stop-NoDistinguisher"


def admit_decision(session: Session, library: list[Action]) -> str:
    require_no_prediction_gap(session, library)
    actions = admissible(session, library)
    if select(session, actions) is not None:
        return "A1"
    if session.q_status is QStatus.UNKNOWN:
        if any(recover_eligible(action) for action in library):
            return "A5"
        return "A4"
    enabled = [
        action
        for action in library
        if action.kind is not ActionKind.RECOVER and session.q in action.enabled_at
    ]
    if any(can_strictly_reduce(action, session.Hk) for action in enabled) or any(
        action.kind is ActionKind.PREP for action in enabled
    ):
        return "A2"
    return "A3"


def admit_or_stop(session: Session, library: list[Action]) -> Action | None:
    require_no_prediction_gap(session, library)
    actions = admissible(session, library)
    chosen = select(session, actions)
    if chosen is not None:
        return chosen
    session.stop = classify_empty(session, library)
    return None


# ---------------------------------------------------------------------------
# Typed-record orchestration API (Gamma / History / PredictionResult / Decision)
# ---------------------------------------------------------------------------
def affordable(gamma: Gamma, cost: int) -> bool:
    if cost < gamma.c_min:
        return False
    if gamma.mode == "BUDGET":
        return gamma.remaining_B is not None and cost <= gamma.remaining_B
    return gamma.rounds < gamma.K_max


def gamma_resource_exhausted(gamma: Gamma) -> bool:
    if gamma.mode == "BUDGET":
        return gamma.remaining_B is not None and gamma.remaining_B < gamma.c_min
    return gamma.rounds >= gamma.K_max


def eligible(action_spec: dict[str, Any], gamma: Gamma) -> bool:
    if gamma.q_status == "UNKNOWN":
        return action_spec["kind"] == "RECOVER" and action_spec.get("eligible_unknown", False)
    return action_spec["kind"] != "RECOVER" and action_spec["enabled_at"] == gamma.current_summary


def is_distinguishing(classes: tuple[set[str], ...], H: set[str]) -> bool:
    return any(0 < len(c) < len(H) for c in classes)


def select_minimax(
    candidates: list[tuple[str, int, tuple[set[str], ...]]],
    H: set[str],
) -> tuple[str, tuple[set[str], ...]]:
    """Pure one-step minimax over valid nonempty compatible classes (excludes ERROR).

    Raises ``ValueError`` if ``candidates`` contains no distinguishing candidate.
    """
    scored = [
        (tid, cost, classes)
        for tid, cost, classes in candidates
        if classes and is_distinguishing(classes, H)
    ]
    if not scored:
        raise ValueError("cannot compute argmin over an empty distinguishing test set")
    tid, _cost, classes = min(
        scored,
        key=lambda item: (max(len(c) for c in item[2]), item[1], item[0]),
    )
    return tid, classes


def predict_current(
    raw: dict[str, Any] | None,
    gamma: Gamma,
    eta: History,
    H: set[str],
    *,
    uncertainty_ref: str | None = None,
    uncertainty_consumed: str | None = None,
    projected_override: dict[str, tuple[set[str], ...]] | None = None,
) -> PredictionResult:
    """Project raw backend classes onto current H without scoring ERROR."""
    uref = uncertainty_ref if uncertainty_ref is not None else gamma.uncertainty_ref
    if raw is None or raw.get("status") == "GAP":
        return PredictionResult(
            "GAP",
            reason=(raw or {}).get("reason", "backend-gap"),
            uncertainty_ref=uref,
        )
    if projected_override is not None:
        classes = {tid: tuple(set(c) for c in cs if c) for tid, cs in projected_override.items()}
    else:
        classes = {}
        for test_id, declared in (raw.get("classes") or {}).items():
            projected = tuple(H & set(c) for c in declared if H & set(c))
            classes[test_id] = projected
    if not any(classes.values()):
        return PredictionResult("GAP", reason="no currently valid class", uncertainty_ref=uref)
    return PredictionResult(
        "OK",
        classes_by_test=classes,
        history_version_used=eta.version,
        uncertainty_ref=uref,
        uncertainty_consumed=uncertainty_consumed,
    )


def select_and_admit(
    gamma: Gamma,
    H: set[str],
    library: dict[str, dict[str, Any]],
    pred: PredictionResult,
) -> Decision:
    """Shared eligibility, minimax selection, and A2-A5 admission for GAP and OK."""
    A = {tid: t for tid, t in library.items() if eligible(t, gamma)}
    F = {tid: t for tid, t in A.items() if affordable(gamma, t["cost"])}

    projected: dict[str, tuple[set[str], ...]] = {}
    local_gap = False
    if pred.status != "GAP":
        for tid, t in A.items():
            if t["kind"] != "TEST":
                continue
            classes = pred.classes_by_test.get(tid, ())
            if tid in pred.classes_by_test and not classes:
                local_gap = True
            else:
                projected[tid] = classes
    test_gap = pred.status == "GAP" or local_gap

    if not test_gap:
        candidates = [
            (tid, F[tid]["cost"], classes)
            for tid, classes in projected.items()
            if tid in F and is_distinguishing(classes, H)
        ]
        if candidates:
            tid, classes = select_minimax(candidates, H)
            return Decision("ACTION", "TEST", tid, tuple(classes))

    preps = [t for t in F.values() if t["kind"] == "PREP"]
    if preps:
        p = sorted(preps, key=lambda t: (t["cost"], t["id"]))[0]
        return Decision("ACTION", "PREP", p["id"])

    if gamma.q_status == "UNKNOWN":
        recovers = [t for t in F.values() if t["kind"] == "RECOVER" and t.get("eligible_unknown")]
        if recovers:
            r = sorted(recovers, key=lambda t: (t["cost"], t["id"]))[0]
            return Decision("ACTION", "RECOVER", r["id"])
        if any(t["kind"] == "RECOVER" for t in A.values()):
            return Decision("EXIT", reason="A5")
        return Decision("EXIT", reason="A4")

    if test_gap:
        if any(t["kind"] == "PREP" for t in A.values()):
            return Decision("EXIT", reason="A2")
        return Decision("SPEC-ERROR", reason=pred.reason or "per-test prediction gap")

    has_distinguisher = any(is_distinguishing(classes, H) for classes in projected.values())
    has_prep = any(t["kind"] == "PREP" for t in A.values())
    if has_distinguisher or has_prep:
        return Decision("EXIT", reason="A2")
    return Decision("EXIT", reason="A3")
