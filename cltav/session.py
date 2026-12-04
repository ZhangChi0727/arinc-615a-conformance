"""Closed-loop session execution, charging, resolution, and compatible update for CL-TAV.

Pure standard library module. Provides both the low-level finite-loop step API
(`Session`, `step`) and the typed-record coordinator (`SessionCoordinator`).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable

from cltav.observation import interpret_outcome
from cltav.selection import (
    admissible,
    admit_or_stop,
    affordable,
    classify_empty,
    gamma_resource_exhausted,
    predict_current,
    remaining_after,
    remaining_ok,
    resource_exhausted,
    select,
    select_and_admit,
)
from cltav.types import (
    Action,
    ActionKind,
    ErrorKind,
    ExecutionResult,
    Gamma,
    History,
    Outcome,
    QStatus,
    Resolution,
    ResourceMode,
    SelectSnapshot,
    Session,
    UpdateResult,
)


def charge(session: Session, action: Action) -> None:
    cost = action.cost
    if not remaining_ok(session, cost):
        raise RuntimeError("cannot charge an action that was not admitted")
    if session.mode is ResourceMode.BUDGET:
        assert session.remaining_B is not None
        session.remaining_B -= cost
    else:
        session.rounds += 1
    session.charges.append((action.id, cost))


def classify_update(
    session: Session,
    *,
    named_645: bool = False,
    equivalent: bool = False,
) -> str | None:
    if not session.Hk:
        return "Stop-Empty"
    if len(session.Hk) == 1:
        return "Stop-Singleton"
    if named_645:
        return "Stop-645"
    if equivalent:
        return "Stop-Equivalent"
    if resource_exhausted(session):
        return "Stop-Budget"
    return None


def apply_valid_observation(
    session: Session,
    action: Action,
    observation_class: set[str] | None,
    *,
    confirmed_q: str | None = None,
    named_645: bool = False,
    equivalent: bool = False,
) -> None:
    """Intersect a compatibility class with the current candidate set H_k."""
    if observation_class is not None:
        if not isinstance(observation_class, (set, frozenset)):
            raise ValueError("observation must be a compatibility class (set of hypothesis ids)")
        session.Hk = remaining_after(action, session.Hk, frozenset(observation_class))
    if action.kind is ActionKind.RECOVER:
        session.history.append(f"recover:{action.id}")
        if confirmed_q is not None and confirmed_q == action.next_q:
            session.q = confirmed_q
            session.q_status = QStatus.KNOWN
            session.stop = classify_update(session, named_645=named_645, equivalent=equivalent)
        else:
            session.q_status = QStatus.UNKNOWN
        return
    if action.next_q:
        session.q = action.next_q
    session.q_status = QStatus.KNOWN
    session.history.append(f"valid:{action.id}")
    session.stop = classify_update(session, named_645=named_645, equivalent=equivalent)


def apply_error(session: Session, action: Action, kind: ErrorKind) -> None:
    session.history.append(f"ERROR:{kind.value}:{action.id}")
    session.retries += 1
    if kind is ErrorKind.UNKNOWN_EFFECT:
        session.q_status = QStatus.UNKNOWN
    if session.retries >= session.retry_cap:
        session.stop = "Stop-Error"


def step(
    session: Session,
    library: list[Action],
    *,
    observation: set[str] | None = None,
    error: ErrorKind | None = None,
    confirmed_q: str | None = None,
    named_645: bool = False,
    equivalent: bool = False,
) -> Action | None:
    """Admit, execute one action, charge once, then update or apply ERROR."""
    if session.stop:
        return None
    chosen = admit_or_stop(session, library)
    if chosen is None:
        return None
    charge(session, chosen)
    if error is not None:
        apply_error(session, chosen, error)
        if session.stop is None and session.q_status is QStatus.UNKNOWN:
            if not admissible(session, library):
                session.stop = classify_empty(session, library)
        return chosen
    if chosen.kind is ActionKind.RECOVER:
        apply_valid_observation(
            session,
            chosen,
            observation,
            confirmed_q=confirmed_q,
            named_645=named_645,
            equivalent=equivalent,
        )
        if session.stop is None and session.q_status is QStatus.UNKNOWN:
            if select(session, admissible(session, library)) is None:
                session.stop = classify_empty(session, library)
        return chosen
    if observation is None:
        raise ValueError("valid execution requires an observation compatibility class")
    apply_valid_observation(
        session,
        chosen,
        observation,
        confirmed_q=confirmed_q,
        named_645=named_645,
        equivalent=equivalent,
    )
    return chosen


# ---------------------------------------------------------------------------
# Typed-record orchestration (S0--S10)
# ---------------------------------------------------------------------------
def charge_once(gamma: Gamma, cost: int) -> None:
    if not affordable(gamma, cost):
        raise RuntimeError("cannot charge an unaffordable action")
    if gamma.mode == "BUDGET":
        assert gamma.remaining_B is not None
        gamma.remaining_B -= cost
    else:
        gamma.rounds += 1


def resolve_outcome(
    z: Outcome,
    xi: SelectSnapshot,
    gamma: Gamma,
    eta: History,
) -> Resolution:
    """Resolve effect classes, retry cap (S7), and sole KNOWN writer on Recover (S8)."""
    del xi
    g = replace(gamma)
    e = replace(eta, log=list(eta.log))
    s7 = (
        z.validity == "ERROR"
        or z.effect in {"CONFIRMED-NOT-SENT", "UNKNOWN-EFFECT"}
        or z.prep_err
        or (z.kind == "PREP" and z.prep_result_evaluated and not z.summary_confirmed)
        or (z.kind == "RECOVER" and z.prep_result_evaluated and not z.target_confirmed)
    )
    if s7:
        if (
            z.validity == "ERROR"
            or z.prep_err
            or z.effect == "UNKNOWN-EFFECT"
            or (z.kind == "PREP" and z.prep_result_evaluated and not z.summary_confirmed)
        ):
            g.q_status = "UNKNOWN"
            g.current_summary = None
            e.log.append("eta:unknown")
        elif z.effect == "CONFIRMED-NOT-SENT":
            pass
        else:
            g.q_status = "UNKNOWN"
            g.current_summary = None
            e.log.append("eta:unknown")
        g.retry_count = gamma.retry_count + 1
        if g.retry_count >= g.retry_cap:
            return Resolution("STOP", g, e, z, reason="Stop-Error")
        return Resolution("RETRY", g, e, z)
    if z.kind == "RECOVER":
        g.q_status = "KNOWN"
        z.post_summary = z.declared_target
    return Resolution("COMMIT", g, e, z)


def commit_compatible_update(
    xi: SelectSnapshot,
    z: Outcome,
    gamma: Gamma,
    eta: History,
    H: set[str],
) -> UpdateResult:
    """Fail closed on stale history or uncertainty ref; intersect H and commit postSummary (S9)."""
    g = replace(gamma)
    if xi.history_version != eta.version:
        return UpdateResult("SPEC-ERROR", eta, set(H), g, reason="history version mismatch")
    if (
        xi.uncertainty_ref is not None
        and gamma.uncertainty_ref is not None
        and xi.uncertainty_ref != gamma.uncertainty_ref
    ):
        return UpdateResult("SPEC-ERROR", eta, set(H), g, reason="uncertainty reference mismatch")
    if z.uncertainty_ref is not None and xi.uncertainty_ref != z.uncertainty_ref:
        return UpdateResult("SPEC-ERROR", eta, set(H), g, reason="interpretation uncertainty mismatch")
    if z.iz is not None:
        expected = H & z.iz
        e = replace(eta, log=list(eta.log) + [f"hist:{xi.action_id}@{xi.history_version}"])
        H_new = expected
    else:
        e = replace(eta, log=list(eta.log) + [f"hist:{xi.action_id}@{xi.history_version}"])
        H_new = set(H)
    e.version = eta.version + 1
    if g.q_status == "KNOWN" and z.summary_confirmed and z.post_summary is not None:
        g.current_summary = z.post_summary
    return UpdateResult("OK", e, H_new, g)


class SessionCoordinator:
    """Bounded S0--S10 coordinator operating over explicit per-round inputs."""

    def __init__(
        self,
        H: set[str],
        gamma: Gamma,
        *,
        uncertainty_ref: str | None = None,
    ) -> None:
        self.H = set(H)
        self.gamma = gamma
        self.eta = History()
        self.stop: str | None = None
        self.trace: list[str] = []
        self.uncertainty_ref = uncertainty_ref if uncertainty_ref is not None else gamma.uncertainty_ref
        self.last_xi: SelectSnapshot | None = None
        self.last_pred: PredictionResult | None = None
        self.last_interpret_uncertainty_ref: str | None = None
        self.last_commit_uncertainty_ref: str | None = None

    def _entry_stop(self) -> str | None:
        if not self.H:
            return "Stop-Empty"
        if len(self.H) == 1:
            return "Stop-Singleton"
        if gamma_resource_exhausted(self.gamma):
            return "Stop-Budget"
        return None

    def run_round(
        self,
        round_input: dict[str, Any],
        library: dict[str, dict[str, Any]],
        *,
        predict_hook: Callable[[dict[str, Any] | None, set[str]], tuple[dict[str, tuple[set[str], ...]] | None, str | None]] | None = None,
        interpret_hook: Callable[[dict[str, Any]], tuple[str | None, tuple[float, float] | None, set[str] | None, bool]] | None = None,
    ) -> None:
        self.trace.append("S1:entry")
        stop = self._entry_stop()
        if stop:
            self.stop = stop
            return
        raw = round_input.get("raw")
        projected_override: dict[str, tuple[set[str], ...]] | None = None
        uncertainty_consumed: str | None = None
        if predict_hook is not None and raw is not None and raw.get("status") != "GAP":
            projected_override, uncertainty_consumed = predict_hook(raw, self.H)
        pred = predict_current(
            raw,
            self.gamma,
            self.eta,
            self.H,
            uncertainty_ref=self.uncertainty_ref,
            uncertainty_consumed=uncertainty_consumed,
            projected_override=projected_override,
        )
        self.last_pred = pred
        self.trace.append(f"S2:predict:{pred.status}")
        dec = select_and_admit(self.gamma, self.H, library, pred)
        self.trace.append(f"S3:select:{dec.kind}:{dec.action_kind}")
        if dec.kind in {"EXIT", "SPEC-ERROR"}:
            self.stop = dec.reason
            return
        assert dec.action_id is not None and dec.action_kind is not None
        xi = SelectSnapshot(
            dec.action_id,
            dec.action_kind,
            self.gamma.current_summary,
            self.eta.version,
            dec.classes_used,
            uncertainty_ref=pred.uncertainty_ref or self.uncertainty_ref,
        )
        self.last_xi = xi
        self.trace.append(f"S3-SNAP:{xi.action_id}:{xi.action_kind}")
        charge_once(self.gamma, library[xi.action_id]["cost"])
        self.trace.append("S4:charge")
        er = ExecutionResult(
            attempt_id=f"A{self.gamma.rounds or 1}",
            record="rec",
            effect=round_input.get("effect", "NONE"),
        )
        self.trace.append("S5:execute")
        obs_record = round_input.get("obs", {})
        i_uref: str | None = None
        i_interval: tuple[float, float] | None = None
        i_iz: set[str] | None = None
        i_has_iz = False
        if interpret_hook is not None:
            i_uref, i_interval, i_iz, i_has_iz = interpret_hook(obs_record)
        z = interpret_outcome(
            obs_record,
            er,
            xi,
            self.gamma,
            self.eta,
            uncertainty_ref=i_uref,
            measurement_interval=i_interval,
            iz_override=i_iz,
            has_iz_override=i_has_iz,
        )
        self.last_interpret_uncertainty_ref = z.uncertainty_ref
        self.trace.append(f"S6:interpret:{z.effect}:{z.validity}")
        delta = resolve_outcome(z, xi, self.gamma, self.eta)
        self.gamma = delta.Gamma
        self.eta = delta.eta
        z = delta.outcome
        self.trace.append(f"S7-8:{delta.control}")
        if delta.control == "STOP":
            self.stop = delta.reason
            return
        if delta.control == "RETRY":
            return
        if z.iz is not None or z.summary_confirmed:
            result = commit_compatible_update(xi, z, self.gamma, self.eta, self.H)
            if result.status == "SPEC-ERROR":
                self.stop = result.reason
                return
            self.eta, self.H, self.gamma = result.eta, result.H, result.Gamma
            self.last_commit_uncertainty_ref = z.uncertainty_ref
            self.trace.append("S9:commit")
        else:
            self.trace.append("S9:skip")
        self.trace.append("S10:stop")
        stop = self._entry_stop()
        if stop:
            self.stop = stop

    def observe(self) -> dict[str, Any]:
        return {
            "H": set(self.H),
            "q": self.gamma.current_summary,
            "qStatus": self.gamma.q_status,
            "etaVersion": self.eta.version,
            "etaLog": list(self.eta.log),
            "retry": self.gamma.retry_count,
            "remaining_B": self.gamma.remaining_B,
            "rounds": self.gamma.rounds,
            "stop": self.stop,
            "trace": list(self.trace),
            "uncertaintyRef": self.uncertainty_ref,
            "xiUncertaintyRef": None if self.last_xi is None else self.last_xi.uncertainty_ref,
            "predUncertaintyRef": None if self.last_pred is None else self.last_pred.uncertainty_ref,
            "predUncertaintyConsumed": None if self.last_pred is None else self.last_pred.uncertainty_consumed,
            "interpretUncertaintyRef": self.last_interpret_uncertainty_ref,
            "commitUncertaintyRef": self.last_commit_uncertainty_ref,
            "xiHistoryVersion": None if self.last_xi is None else self.last_xi.history_version,
        }
