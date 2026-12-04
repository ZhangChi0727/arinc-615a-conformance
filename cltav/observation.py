"""Observation interpretation contract for CL-TAV.

Pure standard library module. Propagates execution/interpretation effect classes
and confirmation flags without writing session state.
"""

from __future__ import annotations

from typing import Any

from cltav.timing import interpret_timed_observation
from cltav.types import ExecutionResult, Gamma, History, Outcome, SelectSnapshot


def interpret_outcome(
    obs_record: dict[str, Any],
    er: ExecutionResult,
    xi: SelectSnapshot,
    gamma: Gamma,
    eta: History,
    *,
    uncertainty_ref: str | None = None,
    measurement_interval: tuple[float, float] | None = None,
    iz_override: set[str] | None = None,
    has_iz_override: bool = False,
) -> Outcome:
    """Interpret a single execution outcome under bounded observation inputs.

    Does not mutate ``gamma`` or ``eta``.
    """
    del gamma, eta  # read-only contract; preserved in signature for interface alignment
    z = Outcome(
        effect=er.effect,
        kind=xi.action_kind,
        action_id=xi.action_id,
        uncertainty_ref=uncertainty_ref,
    )
    if er.effect in {"CONFIRMED-NOT-SENT", "UNKNOWN-EFFECT"}:
        return z
    if uncertainty_ref is not None and xi.uncertainty_ref != uncertainty_ref:
        z.validity = "ERROR"
        z.effect = "UNKNOWN-EFFECT"
        return z
    ownership = obs_record.get("ownership", "valid")
    if ownership != "valid":
        z.validity = "ERROR"
        z.effect = "UNKNOWN-EFFECT"
        return z
    interval = (
        measurement_interval
        if measurement_interval is not None
        else obs_record.get("measurement_interval", (0, 0))
    )
    verdict = interpret_timed_observation(
        ownership,
        interval,
        xi,
        obs_record.get("N_r", (0, 10, True, True)),
        obs_record.get("D_r", (0, 10**9)),
        obs_record.get("match", lambda _o, _x: "legit"),
    )
    z.validity = verdict
    if verdict == "ERROR":
        z.effect = "UNKNOWN-EFFECT"
        return z
    effect_class = obs_record.get("effect_class", "NONE")
    z.iz = iz_override if has_iz_override else obs_record.get("iz")
    summary_confirmed = obs_record.get("summary_confirmed", False)
    post_summary = obs_record.get("post_summary")
    if xi.action_kind in {"PREP", "RECOVER"}:
        z.prep_result_evaluated = True
        z.target_confirmed = obs_record.get("target_confirmed", False)
        summary_confirmed = obs_record.get("prep_summary_confirmed", summary_confirmed)
        z.prep_err = obs_record.get("prep_err", False)
        z.declared_target = obs_record.get("declared_target")
        z.evidence = obs_record.get("evidence")
        post_summary = obs_record.get("prep_post_summary", post_summary)
    z.summary_confirmed = summary_confirmed
    z.post_summary = post_summary
    if (
        effect_class == "UNKNOWN-EFFECT"
        or z.prep_err
        or (xi.action_kind == "PREP" and z.prep_result_evaluated and not summary_confirmed)
        or (xi.action_kind == "RECOVER" and z.prep_result_evaluated and not z.target_confirmed)
        or (effect_class == "NONE" and not summary_confirmed)
    ):
        z.effect = "UNKNOWN-EFFECT"
    else:
        z.effect = effect_class
    return z
