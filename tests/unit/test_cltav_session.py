"""Unit tests for CL-TAV session execution, effect contracts, differential overlap, and coverage matrix."""

from __future__ import annotations

import math
from dataclasses import dataclass

import pytest

import cltav
from cltav.selection import (
    admissible,
    admit_decision,
    can_strictly_reduce,
    current_valid_classes,
    predict_current,
    select,
    worst_remaining_count,
)
from cltav.session import (
    SessionCoordinator,
    commit_compatible_update,
    resolve_outcome,
    step,
)
from cltav.types import (
    ADMIT_SELECT_TABLE,
    UPDATE_STOP_PRIORITY,
    Action,
    ActionKind,
    ErrorKind,
    Gamma,
    History,
    Outcome,
    PredictionGapError,
    QStatus,
    ResourceMode,
    SelectSnapshot,
    Session,
)


@dataclass(frozen=True)
class SyntheticUncertainty:
    """Test-only synthetic uncertainty fixture (not part of production cltav)."""

    identity: str
    version: str
    half_width: int

    @property
    def ref(self) -> str:
        return f"{self.identity}-{self.version}"


def _hyps(*names: str) -> set[str]:
    return set(names)


def _library(**tests):
    return {name: {"id": name, **spec} for name, spec in tests.items()}


def _t(kind="TEST", cost=1, enabled_at="q0", **extra):
    return {"kind": kind, "cost": cost, "enabled_at": enabled_at, **extra}


def _budget(amount: int, **kw) -> Gamma:
    return Gamma(**{"current_summary": "q0", "q_status": "KNOWN", "mode": "BUDGET", "remaining_B": amount, **kw})


def _session(H=("h1", "h2"), q="q0", *, B=10, retry_cap=3) -> Session:
    return Session(
        ResourceMode.BUDGET,
        cmin=1,
        Hk=_hyps(*H),
        q=q,
        B=B,
        remaining_B=B,
        retry_cap=retry_cap,
    )


def _synthetic_predict_hook(u: SyntheticUncertainty):
    def _hook(raw, H):
        if "synthetic_prediction" not in raw:
            return None, None
        fixture = raw["synthetic_prediction"]
        reference = fixture["reference"]
        candidates = fixture["candidates"]
        classes = {}
        for test_id in fixture["tests"]:
            projected = H & {
                h for h, predicted in candidates.items()
                if abs(predicted - reference) <= u.half_width
            }
            classes[test_id] = (projected,) if projected else ()
        return classes, u.ref

    return _hook


def _synthetic_interpret_hook(u: SyntheticUncertainty):
    def _hook(obs_record):
        if "synthetic_observation" not in obs_record:
            return u.ref, None, None, False
        fixture = obs_record["synthetic_observation"]
        observed = fixture["observed"]
        interval = (observed - u.half_width, observed + u.half_width)
        iz = {
            h for h, predicted in fixture["candidates"].items()
            if abs(predicted - observed) <= u.half_width
        }
        return u.ref, interval, iz, True

    return _hook


# ---------------------------------------------------------------------------
# Ported 37 finite-loop session tests (formerly tests/unit/test_cltav_loop_spec.py).
# ---------------------------------------------------------------------------
def test_affordable_suboptimal_is_admitted_instead_of_stop_budget() -> None:
    library = [
        Action("t_best", ActionKind.TEST, 2, frozenset({"q0"}), worst_remaining=1, next_q="q0"),
        Action("t_alt", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=2, next_q="q0"),
    ]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2", "h3"), q="q0", B=1, remaining_B=1)
    chosen = step(session, library, observation=_hyps("h1", "h2"))
    assert chosen is not None and chosen.id == "t_alt"
    assert session.charges == [("t_alt", 1)]


def test_test_that_exhausts_budget_cannot_be_followed_by_prep() -> None:
    library = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=2, next_q="q1"),
        Action("prep", ActionKind.PREP, 1, frozenset({"q1"}), next_q="q2"),
        Action("t2", ActionKind.TEST, 1, frozenset({"q2"}), worst_remaining=1, next_q="q2"),
    ]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2", "h3"), q="q0", B=1, remaining_B=1)
    step(session, library, observation=_hyps("h1", "h2"))
    assert session.stop == "Stop-Budget"
    assert step(session, library, observation=_hyps("h1")) is None
    assert all(item[0] != "prep" for item in session.charges)


def test_kmax_blocks_prep_after_last_round() -> None:
    library = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=2, next_q="q1"),
        Action("prep", ActionKind.PREP, 1, frozenset({"q1"}), next_q="q2"),
    ]
    session = Session(ResourceMode.ROUNDS, cmin=1, Hk=_hyps("h1", "h2", "h3"), q="q0", Kmax=1)
    step(session, library, observation=_hyps("h1", "h2"))
    assert session.stop == "Stop-Budget"
    assert step(session, library, observation=_hyps("h1")) is None


def test_initial_library_with_only_prep_is_admitted() -> None:
    library = [
        Action("prep", ActionKind.PREP, 1, frozenset({"q0"}), next_q="q1"),
        Action("t1", ActionKind.TEST, 1, frozenset({"q1"}), worst_remaining=1, next_q="q1"),
    ]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=2, remaining_B=2)
    chosen = step(session, library, observation=_hyps("h1", "h2"))
    assert chosen is not None and chosen.id == "prep"
    assert session.q == "q1"
    assert session.stop is None


def test_budget_mode_does_not_use_round_or() -> None:
    library = [Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q0")]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=0, remaining_B=0)
    assert step(session, library, observation=_hyps("h1")) is None
    assert session.stop == "Stop-Budget"
    assert session.charges == []


def test_rounds_mode_does_not_use_leftover_budget() -> None:
    library = [Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q0")]
    session = Session(ResourceMode.ROUNDS, cmin=1, Hk=_hyps("h1", "h2"), q="q0", Kmax=0)
    assert step(session, library, observation=_hyps("h1")) is None
    assert session.stop == "Stop-Budget"


def test_uninformative_test_does_not_block_prep() -> None:
    library = [
        Action("uninformative", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=2, next_q="q0", obs_classes=(frozenset({"h1", "h2"}),)),
        Action("prep", ActionKind.PREP, 1, frozenset({"q0"}), next_q="q1"),
        Action("split", ActionKind.TEST, 1, frozenset({"q1"}), worst_remaining=1, next_q="q1", obs_classes=(frozenset({"h1"}), frozenset({"h2"}))),
    ]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=3, remaining_B=3)
    first = step(session, library, observation=_hyps("h1", "h2"))
    assert first is not None and first.id == "prep"
    assert session.q == "q1"
    second = step(session, library, observation=_hyps("h1"))
    assert second is not None and second.id == "split"
    assert session.stop == "Stop-Singleton"
    assert [item[0] for item in session.charges] == ["prep", "split"]


def test_overlapping_observation_is_still_distinguishing_valuable() -> None:
    overlapping = Action(
        "overlap", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=2, next_q="q0",
        obs_classes=(frozenset({"h1", "h2"}), frozenset({"h1"}), frozenset({"h2"})),
    )
    library = [overlapping, Action("prep", ActionKind.PREP, 1, frozenset({"q0"}), next_q="q1")]
    hk = _hyps("h1", "h2")
    assert can_strictly_reduce(overlapping, hk)
    assert worst_remaining_count(overlapping, hk) == 2
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=hk, q="q0", B=3, remaining_B=3)
    chosen = step(session, library, observation=_hyps("h1", "h2"))
    assert chosen is not None and chosen.id == "overlap"
    assert session.stop is None
    assert session.charges[0][0] != "prep"


def test_valuable_but_unaffordable_is_stop_budget() -> None:
    library = [Action("costly", ActionKind.TEST, 2, frozenset({"q0"}), worst_remaining=1, next_q="q0")]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=1, remaining_B=1)
    assert step(session, library, observation=_hyps("h1")) is None
    assert session.stop == "Stop-Budget"
    assert session.charges == []


def test_no_strictly_reducing_test_and_no_prep_is_stop_nodistinguisher() -> None:
    library = [Action("uninformative", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=2, next_q="q0", obs_classes=(frozenset({"h1", "h2"}),))]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=3, remaining_B=3)
    assert step(session, library, observation=_hyps("h1", "h2")) is None
    assert session.stop == "Stop-NoDistinguisher"
    assert session.charges == []


def test_confirmed_not_sent_keeps_q_and_unknown_effect_does_not() -> None:
    library = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q1"),
        Action("recover", ActionKind.RECOVER, 1, frozenset({"unreachable"}), next_q="q_sync", recover_when_unknown=True),
    ]
    sent = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=4, remaining_B=4, retry_cap=3)
    step(sent, library, error=ErrorKind.NOT_SENT)
    assert sent.q_status is QStatus.KNOWN
    assert sent.q == "q0"
    assert sent.stop is None
    unknown = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=4, remaining_B=4, retry_cap=3)
    step(unknown, library, error=ErrorKind.UNKNOWN_EFFECT)
    assert unknown.q_status is QStatus.UNKNOWN
    assert unknown.Hk == _hyps("h1", "h2")
    chosen = step(unknown, library, confirmed_q="q_sync")
    assert chosen is not None and chosen.kind is ActionKind.RECOVER
    assert unknown.q == "q_sync"
    assert unknown.q_status is QStatus.KNOWN


def test_retry_cap_stops_while_budget_remains() -> None:
    library = [Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q0")]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=10, remaining_B=10, retry_cap=1)
    step(session, library, error=ErrorKind.NOT_SENT)
    assert session.stop == "Stop-Error"
    assert session.remaining_B == 9
    assert step(session, library, observation=_hyps("h1")) is None


def test_ineligible_recover_is_not_admitted_or_charged() -> None:
    library = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q1"),
        Action("recover", ActionKind.RECOVER, 1, frozenset({"unreachable"})),
    ]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=10, remaining_B=10, retry_cap=3)
    step(session, library, error=ErrorKind.UNKNOWN_EFFECT)
    assert session.q_status is QStatus.UNKNOWN
    assert step(session, library, observation=_hyps("h1", "h2")) is None
    assert session.stop == "Stop-Error"
    assert [item[0] for item in session.charges] == ["t1"]


def test_recover_without_confirmation_does_not_restore_old_q() -> None:
    library = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q1"),
        Action("recover", ActionKind.RECOVER, 1, frozenset({"unreachable"}), next_q="q_sync", recover_when_unknown=True),
    ]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=10, remaining_B=10, retry_cap=3)
    step(session, library, error=ErrorKind.UNKNOWN_EFFECT)
    chosen = step(session, library, observation=_hyps("h1", "h2"))
    assert chosen is not None and chosen.id == "recover"
    assert session.q_status is QStatus.UNKNOWN
    assert session.q == "q0"
    assert session.Hk == _hyps("h1", "h2")


def test_recover_error_uses_same_gate_and_not_sent_keeps_unknown() -> None:
    library = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q1"),
        Action("recover", ActionKind.RECOVER, 1, frozenset({"unreachable"}), next_q="q_sync", recover_when_unknown=True),
    ]
    unknown = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=10, remaining_B=10, retry_cap=3)
    step(unknown, library, error=ErrorKind.UNKNOWN_EFFECT)
    assert unknown.q_status is QStatus.UNKNOWN
    step(unknown, library, error=ErrorKind.NOT_SENT)
    assert unknown.q_status is QStatus.UNKNOWN
    assert unknown.charges[-1][0] == "recover"
    assert unknown.stop is None
    capped = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=10, remaining_B=10, retry_cap=2)
    step(capped, library, error=ErrorKind.UNKNOWN_EFFECT)
    step(capped, library, error=ErrorKind.UNKNOWN_EFFECT)
    assert capped.stop == "Stop-Error"
    assert capped.remaining_B == 8
    assert [item[0] for item in capped.charges] == ["t1", "recover"]


def test_not_sent_without_recover_retries_when_cap_remains() -> None:
    library = [Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q0")]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=10, remaining_B=10, retry_cap=3)
    step(session, library, error=ErrorKind.NOT_SENT)
    assert session.stop is None
    assert session.q_status is QStatus.KNOWN
    chosen = step(session, library, observation=_hyps("h1"))
    assert chosen is not None and chosen.id == "t1"


def test_singleton_on_last_round_beats_stop_budget() -> None:
    library = [Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q0")]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=1, remaining_B=1)
    step(session, library, observation=_hyps("h1"))
    assert session.stop == "Stop-Singleton"
    assert session.remaining_B == 0


def test_empty_on_last_round_beats_stop_budget() -> None:
    library = [Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q0")]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=1, remaining_B=1)
    step(session, library, observation=set())
    assert session.stop == "Stop-Empty"


def test_equivalent_with_resource_remaining_is_stop_equivalent() -> None:
    library = [Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q0")]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=5, remaining_B=5)
    step(session, library, observation=_hyps("h1", "h2"), equivalent=True)
    assert session.stop == "Stop-Equivalent"
    assert session.remaining_B == 4


def test_named_645_beats_continue() -> None:
    library = [Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q0")]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=5, remaining_B=5)
    step(session, library, observation=_hyps("h1", "h2"), named_645=True)
    assert session.stop == "Stop-645"


def test_update_stop_priority_table_matches_figures() -> None:
    assert UPDATE_STOP_PRIORITY == (
        "Stop-Empty",
        "Stop-Singleton",
        "Stop-645",
        "Stop-Equivalent",
        "Stop-Budget",
    )
    assert set(ADMIT_SELECT_TABLE) == {"A1", "A2", "A3", "A4", "A5"}


def test_excluded_hypothesis_class_is_not_distinguishing_value() -> None:
    test = Action("t", ActionKind.TEST, 1, frozenset({"q0"}), next_q="q0", obs_classes=(frozenset({"h1", "h2"}), frozenset({"h3"})))
    prep = Action("prep", ActionKind.PREP, 1, frozenset({"q0"}), next_q="q1")
    hk = _hyps("h1", "h2")
    assert current_valid_classes(test, hk) == ({"h1", "h2"},)
    assert can_strictly_reduce(test, hk) is False
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=hk, q="q0", B=2, remaining_B=2)
    assert admit_decision(session, [test, prep]) == "A1"
    chosen = step(session, [test, prep], observation=_hyps("h1", "h2"))
    assert chosen is not None and chosen.id == "prep"


def test_explicit_empty_class_does_not_make_a_test_valuable() -> None:
    empty_only = Action("empty", ActionKind.TEST, 1, frozenset({"q0"}), obs_classes=(frozenset(),))
    gap = Action("gap", ActionKind.TEST, 1, frozenset({"q0"}), obs_classes=(frozenset({"h3"}),))
    hk = _hyps("h1", "h2")
    with pytest.raises(PredictionGapError, match="empty") as empty_exc:
        can_strictly_reduce(empty_only, hk)
    assert empty_exc.value.action_id == "empty"
    with pytest.raises(PredictionGapError, match="gap") as gap_exc:
        worst_remaining_count(gap, hk)
    assert gap_exc.value.action_id == "gap"
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=hk, q="q0", B=2, remaining_B=2)
    with pytest.raises(PredictionGapError, match="gap"):
        step(session, [gap], observation=_hyps("h1"))
    assert session.stop is None
    assert session.charges == []
    assert session.history == []
    with pytest.raises(PredictionGapError, match="gap"):
        admit_decision(Session(ResourceMode.BUDGET, cmin=1, Hk=hk, q="q0", B=2, remaining_B=2), [gap])


def test_prediction_gap_is_not_silent_a3() -> None:
    gap = Action("t", ActionKind.TEST, 1, frozenset({"q0"}), obs_classes=(frozenset({"h3"}),))
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=2, remaining_B=2)
    with pytest.raises(PredictionGapError) as exc:
        admit_decision(session, [gap])
    assert exc.value.action_id == "t"
    with pytest.raises(PredictionGapError):
        step(session, [gap], observation=_hyps("h1"))
    assert session.stop is None and session.history == [] and session.charges == []


def test_unknown_eligible_recover_unaffordable_is_stop_budget() -> None:
    library = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q1"),
        Action("recover", ActionKind.RECOVER, 2, frozenset({"unreachable"}), next_q="q_sync", recover_when_unknown=True),
    ]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=1, remaining_B=1, retry_cap=3)
    step(session, library, error=ErrorKind.UNKNOWN_EFFECT)
    assert session.stop == "Stop-Budget"
    assert session.q_status is QStatus.UNKNOWN
    assert session.history[0].startswith("ERROR:UNKNOWN_EFFECT")
    assert session.charges == [("t1", 1)]
    assert admit_decision(session, library) == "A5"


def test_uninformative_only_is_a3_not_execute() -> None:
    library = [Action("uninformative", ActionKind.TEST, 1, frozenset({"q0"}), obs_classes=(frozenset({"h1", "h2"}),))]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=3, remaining_B=3)
    assert admit_decision(session, library) == "A3"
    assert admissible(session, library)
    assert select(session, admissible(session, library)) is None
    assert step(session, library, observation=_hyps("h1", "h2")) is None
    assert session.stop == "Stop-NoDistinguisher"
    assert session.charges == []


def test_unconfirmed_recover_then_unaffordable_stays_unknown() -> None:
    library = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q1"),
        Action("recover", ActionKind.RECOVER, 1, frozenset({"unreachable"}), next_q="q_sync", recover_when_unknown=True),
    ]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=2, remaining_B=2, retry_cap=3)
    step(session, library, error=ErrorKind.UNKNOWN_EFFECT)
    chosen = step(session, library, observation=_hyps("h1", "h2"))
    assert chosen is not None and chosen.id == "recover"
    assert session.q_status is QStatus.UNKNOWN
    assert session.q == "q0"
    assert session.stop == "Stop-Budget"
    assert session.charges == [("t1", 1), ("recover", 1)]


def test_retry_cap_preempts_recover_in_s_and_a5() -> None:
    recover = Action("recover", ActionKind.RECOVER, 1, frozenset({"unreachable"}), next_q="q_sync", recover_when_unknown=True)
    costly = Action("recover", ActionKind.RECOVER, 2, frozenset({"unreachable"}), next_q="q_sync", recover_when_unknown=True)
    test = Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q1")
    available = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=10, remaining_B=10, retry_cap=1)
    step(available, [test, recover], error=ErrorKind.UNKNOWN_EFFECT)
    assert available.stop == "Stop-Error"
    assert available.q_status is QStatus.UNKNOWN
    assert available.history[0].startswith("ERROR:UNKNOWN_EFFECT")
    assert available.charges == [("t1", 1)]
    unaffordable = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=1, remaining_B=1, retry_cap=1)
    step(unaffordable, [test, costly], error=ErrorKind.UNKNOWN_EFFECT)
    assert unaffordable.stop == "Stop-Error"
    assert unaffordable.q_status is QStatus.UNKNOWN
    assert unaffordable.charges == [("t1", 1)] and unaffordable.remaining_B == 0


def test_resource_domain_rejects_non_finite_and_non_integer_inputs() -> None:
    hk = _hyps("h1", "h2")
    with pytest.raises(ValueError):
        Session(ResourceMode.BUDGET, cmin=1, Hk=hk, q="q0", B=math.inf, remaining_B=math.inf)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Session(ResourceMode.BUDGET, cmin=1, Hk=hk, q="q0", B=math.nan, remaining_B=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Session(ResourceMode.ROUNDS, cmin=1, Hk=hk, q="q0", Kmax=1.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Session(ResourceMode.BUDGET, cmin=1, Hk=hk, q="q0", B=2, remaining_B=3)
    with pytest.raises(ValueError):
        Session(ResourceMode.BUDGET, cmin=1, Hk=hk, q="q0", B=1, remaining_B=1, retry_cap=0)
    with pytest.raises(ValueError):
        Action("t1", ActionKind.TEST, math.inf, frozenset({"q0"}))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Action("t1", ActionKind.TEST, 1.5, frozenset({"q0"}))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Action("recover", ActionKind.RECOVER, 1, frozenset({"q0"}), recover_when_unknown=True)


def test_outside_singleton_does_not_resurrect_or_localize() -> None:
    lib = [Action("t", ActionKind.TEST, 1, frozenset({"q"}), obs_classes=(frozenset({"normal"}), frozenset({"h1"})))]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("normal", "h1"), q="q", B=5, remaining_B=5)
    chosen = step(session, lib, observation=_hyps("h2"))
    assert chosen is not None and chosen.id == "t"
    assert session.Hk == set()
    assert session.stop == "Stop-Empty"
    assert session.charges == [("t", 1)]
    assert "h2" not in session.Hk


def test_removed_hypothesis_cannot_reenter() -> None:
    library = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), obs_classes=(frozenset({"h1", "h2"}),), next_q="q1"),
        Action("t2", ActionKind.TEST, 1, frozenset({"q1"}), obs_classes=(frozenset({"h1"}), frozenset({"h2"})), next_q="q1"),
    ]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2", "h3"), q="q0", B=5, remaining_B=5)
    first = step(session, library, observation=_hyps("h1", "h2"))
    assert first is not None and first.id == "t1"
    assert session.Hk == _hyps("h1", "h2") and session.q == "q1" and session.stop is None
    second = step(session, library, observation=_hyps("h1", "h2", "h3"))
    assert second is not None and second.id == "t2"
    assert session.Hk == _hyps("h1", "h2") and "h3" not in session.Hk and session.stop is None


def test_valid_observation_subset_is_intersected() -> None:
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("normal", "h1", "h2"), q="q", B=5, remaining_B=5)
    library = [Action("t", ActionKind.TEST, 1, frozenset({"q"}), worst_remaining=2, next_q="q")]
    step(session, library, observation=_hyps("normal", "h1"))
    assert session.Hk == _hyps("normal", "h1") and session.stop is None


def test_legitimate_empty_class_is_inconsistency_not_input_error() -> None:
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=2, remaining_B=2)
    library = [Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q0")]
    step(session, library, observation=set())
    assert session.stop == "Stop-Empty" and session.Hk == set() and session.charges == [("t1", 1)]


def test_error_leaves_candidate_set_unchanged() -> None:
    library = [Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q0")]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h1", "h2"), q="q0", B=4, remaining_B=4, retry_cap=3)
    step(session, library, error=ErrorKind.NOT_SENT)
    assert session.Hk == _hyps("h1", "h2") and session.stop is None


def test_recover_observation_class_is_also_intersected() -> None:
    library = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1, next_q="q1"),
        Action("recover", ActionKind.RECOVER, 1, frozenset({"unreachable"}), next_q="q_sync", recover_when_unknown=True),
    ]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("normal", "h1"), q="q0", B=10, remaining_B=10, retry_cap=3)
    step(session, library, error=ErrorKind.UNKNOWN_EFFECT)
    assert session.Hk == _hyps("normal", "h1")
    step(session, library, observation=_hyps("h2"), confirmed_q="q_sync")
    assert session.Hk == set()
    assert session.stop == "Stop-Empty"


def test_true_hypothesis_survives_compatible_updates_and_error() -> None:
    library = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), obs_classes=(frozenset({"h_star", "h2"}),), next_q="q1"),
        Action("t2", ActionKind.TEST, 1, frozenset({"q1"}), obs_classes=(frozenset({"h_star"}), frozenset({"h2"})), next_q="q1"),
    ]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h_star", "h2", "h3"), q="q0", B=6, remaining_B=6, retry_cap=3)
    assert step(session, library, observation=_hyps("h_star", "h2")).id == "t1"
    assert session.Hk == _hyps("h_star", "h2")
    assert step(session, library, error=ErrorKind.NOT_SENT) is not None
    assert session.Hk == _hyps("h_star", "h2") and session.stop is None
    assert step(session, library, observation=_hyps("h_star")).id == "t2"
    assert session.Hk == _hyps("h_star") and session.stop == "Stop-Singleton"


def test_nonconservative_class_can_drop_true_hypothesis() -> None:
    library = [Action("t", ActionKind.TEST, 1, frozenset({"q"}), obs_classes=(frozenset({"h_star"}), frozenset({"h2"})), next_q="q")]
    session = Session(ResourceMode.BUDGET, cmin=1, Hk=_hyps("h_star", "h2"), q="q", B=3, remaining_B=3)
    chosen = step(session, library, observation=_hyps("h2"))
    assert chosen is not None and chosen.id == "t"
    assert "h_star" not in session.Hk and session.Hk == _hyps("h2") and session.stop == "Stop-Singleton"


# ---------------------------------------------------------------------------
# Ported session coordinator tests (from test_cltav_composition.py).
# ---------------------------------------------------------------------------
def test_case01_ordinary_test_q0_to_q1() -> None:
    comp = SessionCoordinator({"h1", "h2", "h3"}, _budget(5))
    L = _library(t1=_t("TEST", enabled_at="q0"))
    comp.run_round({"raw": {"status": "OK", "classes": {"t1": ({"h1", "h2"},)}},
                    "obs": {"iz": {"h1", "h2"}, "summary_confirmed": True, "post_summary": "q1"}}, L)
    obs = comp.observe()
    assert obs["q"] == "q1" and obs["qStatus"] == "KNOWN"
    assert obs["H"] == {"h1", "h2"} and obs["retry"] == 0 and obs["stop"] is None
    assert obs["remaining_B"] == 4


def test_case02_two_rounds_no_resurrection() -> None:
    comp = SessionCoordinator({"h1", "h2", "h3"}, _budget(5))
    L = _library(t1=_t("TEST", enabled_at="q0"), t2=_t("TEST", enabled_at="q1"))
    comp.run_round({"raw": {"status": "OK", "classes": {"t1": ({"h1", "h2"},)}},
                    "obs": {"iz": {"h1", "h2"}, "summary_confirmed": True, "post_summary": "q1"}}, L)
    assert comp.observe()["H"] == {"h1", "h2"}
    comp.run_round({"raw": {"status": "OK", "classes": {"t2": ({"h1"},)}},
                    "obs": {"iz": {"h1", "h2", "h3"}, "summary_confirmed": True, "post_summary": "q1"}}, L)
    assert "h3" not in comp.observe()["H"]


def test_case07_confirmed_not_sent_keeps_known() -> None:
    comp = SessionCoordinator({"h1", "h2", "h3"}, _budget(5))
    L = _library(t=_t("TEST"))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1", "h2"},)}}, "effect": "CONFIRMED-NOT-SENT"}, L)
    obs = comp.observe()
    assert obs["q"] == "q0" and obs["qStatus"] == "KNOWN" and obs["retry"] == 1
    assert obs["H"] == {"h1", "h2", "h3"}


def test_case08_unknown_effect_is_conservative() -> None:
    comp = SessionCoordinator({"h1", "h2", "h3"}, _budget(5))
    L = _library(t=_t("TEST"))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1", "h2"},)}}, "effect": "UNKNOWN-EFFECT"}, L)
    obs = comp.observe()
    assert obs["qStatus"] == "UNKNOWN" and obs["q"] is None and obs["retry"] == 1
    assert obs["H"] == {"h1", "h2", "h3"}


def test_case09_interpretation_unknown_is_propagated() -> None:
    comp = SessionCoordinator({"h1", "h2", "h3"}, _budget(5))
    L = _library(t=_t("TEST"))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1", "h2"},)}},
                    "obs": {"effect_class": "UNKNOWN-EFFECT", "summary_confirmed": False}}, L)
    obs = comp.observe()
    assert obs["qStatus"] == "UNKNOWN" and obs["retry"] == 1
    assert "S9:commit" not in obs["trace"]


def test_case10_confirmed_recover_reads_new_summary() -> None:
    comp = SessionCoordinator({"h1", "h2"}, Gamma(None, "UNKNOWN"))
    L = _library(rec=_t("RECOVER", enabled_at=None, eligible_unknown=True))
    comp.run_round({"raw": {"status": "OK", "classes": {"rec": ({"h1"},)}},
                    "obs": {"iz": {"h1", "h2"}, "summary_confirmed": True, "post_summary": "q_sync",
                            "target_confirmed": True, "prep_summary_confirmed": True,
                            "declared_target": "q_sync", "evidence": "ev"}}, L)
    obs = comp.observe()
    assert obs["q"] == "q_sync" and obs["qStatus"] == "KNOWN"


def test_case11_unconfirmed_recover_stays_unknown() -> None:
    comp = SessionCoordinator({"h1", "h2"}, Gamma(None, "UNKNOWN"))
    L = _library(rec=_t("RECOVER", enabled_at=None, eligible_unknown=True))
    comp.run_round({"raw": {"status": "OK", "classes": {"rec": ({"h1"},)}},
                    "obs": {"iz": {"h1", "h2"}, "target_confirmed": False, "prep_summary_confirmed": False}}, L)
    obs = comp.observe()
    assert obs["qStatus"] == "UNKNOWN" and obs["retry"] == 1
    assert "S9:commit" not in obs["trace"]


def test_case12_prep_confirmed_actual_successor_unmet_target() -> None:
    comp = SessionCoordinator({"h1", "h2", "h3"}, _budget(5))
    L = _library(prep=_t("PREP", enabled_at="q0"))
    comp.run_round({"raw": {"status": "OK", "classes": {"prep": ({"h1", "h2"},)}},
                    "obs": {"iz": {"h1", "h2"}, "target_confirmed": False,
                            "prep_summary_confirmed": True, "post_summary": "q1"}}, L)
    obs = comp.observe()
    assert obs["q"] == "q1" and obs["retry"] == 0 and "S9:commit" in obs["trace"]


def test_case13_retry_cap_reached_is_stop_error() -> None:
    comp = SessionCoordinator({"h1", "h2"}, Gamma("q0", "KNOWN", retry_cap=1))
    L = _library(t=_t("TEST"))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}, "effect": "UNKNOWN-EFFECT"}, L)
    assert comp.observe()["stop"] == "Stop-Error"


def test_case14_error_does_not_delete_candidates() -> None:
    comp = SessionCoordinator({"h1", "h2"}, _budget(5))
    L = _library(t=_t("TEST"))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}, "effect": "UNKNOWN-EFFECT"}, L)
    obs = comp.observe()
    assert obs["H"] == {"h1", "h2"} and obs["trace"].count("S4:charge") == 1
    assert obs["remaining_B"] == 4


def test_case15_singleton_is_not_protocol_pass() -> None:
    comp = SessionCoordinator({"h1", "h2"}, _budget(5))
    L = _library(t=_t("TEST"))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}},
                    "obs": {"iz": {"h1"}, "summary_confirmed": True, "post_summary": "q0"}}, L)
    assert comp.observe()["stop"] == "Stop-Singleton"


def test_case16_confirmed_prep_advances_history_but_preserves_h() -> None:
    comp = SessionCoordinator({"h1", "h2"}, _budget(5))
    L = _library(prep=_t("PREP", enabled_at="q0"))
    comp.run_round({"raw": {"status": "OK", "classes": {"prep": ({"h1", "h2"},)}},
                    "obs": {"iz": None, "target_confirmed": False,
                            "prep_summary_confirmed": True, "post_summary": "q1"}}, L)
    obs = comp.observe()
    assert obs["H"] == {"h1", "h2"} and obs["etaVersion"] == 1 and obs["q"] == "q1"


def test_case17_all_unstopped_paths_return_to_s1() -> None:
    comp = SessionCoordinator({"h1", "h2", "h3", "h4"}, _budget(6))
    L = _library(t=_t("TEST"))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1", "h2", "h3"},)}},
                    "obs": {"iz": {"h1", "h2", "h3"}, "summary_confirmed": True, "post_summary": "q1"}}, L)
    obs = comp.observe()
    assert obs["stop"] is None and obs["trace"][-1] == "S10:stop"


def test_trajectory_retry_accumulates_and_reaches_stop_error() -> None:
    comp = SessionCoordinator({"h1", "h2"}, Gamma("q0", "KNOWN", retry_cap=2))
    L = _library(t=_t("TEST", enabled_at="q0"))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}, "effect": "CONFIRMED-NOT-SENT"}, L)
    first = comp.observe()
    assert first["qStatus"] == "KNOWN" and first["retry"] == 1
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}, "effect": "CONFIRMED-NOT-SENT"}, L)
    obs = comp.observe()
    assert obs["retry"] == 2 and obs["stop"] == "Stop-Error"


def test_trajectory_unknown_without_recover_is_stop_error_a4() -> None:
    comp = SessionCoordinator({"h1", "h2"}, Gamma("q0", "KNOWN", retry_cap=3))
    L = _library(t=_t("TEST", enabled_at="q0"))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}, "effect": "UNKNOWN-EFFECT"}, L)
    assert comp.observe()["qStatus"] == "UNKNOWN"
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}}, L)
    assert comp.observe()["stop"] == "A4"


def test_trajectory_unknown_then_recover_recovers_known() -> None:
    comp = SessionCoordinator({"h1", "h2"}, Gamma("q0", "KNOWN", retry_cap=3))
    L = _library(t=_t("TEST", enabled_at="q0"), rec=_t("RECOVER", enabled_at=None, eligible_unknown=True))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}, "effect": "UNKNOWN-EFFECT"}, L)
    assert comp.observe()["qStatus"] == "UNKNOWN"
    comp.run_round({"raw": {"status": "OK", "classes": {"rec": ({"h1"},)}},
                    "obs": {"iz": {"h1", "h2"}, "target_confirmed": True, "prep_summary_confirmed": True,
                            "declared_target": "q_sync", "summary_confirmed": True}}, L)
    obs = comp.observe()
    assert obs["q"] == "q_sync" and obs["qStatus"] == "KNOWN"


def test_trajectory_execute_none_interpret_unknown_no_commit() -> None:
    comp = SessionCoordinator({"h1", "h2"}, _budget(5))
    L = _library(t=_t("TEST"))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}},
                    "obs": {"effect_class": "UNKNOWN-EFFECT", "summary_confirmed": False}}, L)
    obs = comp.observe()
    assert obs["qStatus"] == "UNKNOWN" and "S9:commit" not in obs["trace"]
    assert obs["H"] == {"h1", "h2"} and obs["retry"] == 1


def test_trajectory_budget_non_unit_cost_and_rounds() -> None:
    comp = SessionCoordinator({"h1", "h2"}, _budget(3))
    L = _library(t=_t("TEST", cost=2))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}},
                    "obs": {"iz": {"h1"}, "summary_confirmed": True, "post_summary": "q0"}}, L)
    assert comp.observe()["remaining_B"] == 1
    comp2 = SessionCoordinator({"h1", "h2"}, _budget(1))
    comp2.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}}, L)
    assert comp2.observe()["stop"] == "A2" and comp2.observe()["remaining_B"] == 1


def test_trajectory_stale_history_version_is_rejected() -> None:
    gamma = Gamma("q0", "KNOWN")
    eta = History(version=0)
    xi = SelectSnapshot("t", "TEST", "q0", 99, ({"h1"},))
    z = Outcome(iz={"h1"}, summary_confirmed=True, post_summary="q1")
    result = commit_compatible_update(xi, z, gamma, eta, {"h1", "h2"})
    assert result.status == "SPEC-ERROR" and result.eta.version == 0 and result.H == {"h1", "h2"}


def test_trajectory_prep_confirmed_actual_successor_commits_not_unknown() -> None:
    comp = SessionCoordinator({"h1", "h2", "h3"}, _budget(5))
    L = _library(prep=_t("PREP", enabled_at="q0"))
    comp.run_round({"raw": {"status": "OK", "classes": {"prep": ({"h1", "h2"},)}},
                    "obs": {"iz": {"h1", "h2"}, "target_confirmed": False,
                            "prep_summary_confirmed": True, "post_summary": "q1"}}, L)
    obs = comp.observe()
    assert obs["q"] == "q1" and "S9:commit" in obs["trace"]


def test_c18_budget_non_unit_cost_charges_once_per_execute() -> None:
    H = {"h1", "h2", "h3"}
    L = _library(t=_t("TEST", cost=2, enabled_at="q0"))
    comp = SessionCoordinator(H, _budget(5))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1", "h2"},)}},
                    "obs": {"iz": {"h1", "h2"}, "summary_confirmed": True, "post_summary": "q0"}}, L)
    assert comp.observe()["remaining_B"] == 3 and comp.observe()["trace"].count("S4:charge") == 1
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}},
                    "obs": {"iz": {"h1"}, "summary_confirmed": True, "post_summary": "q0"}}, L)
    assert comp.observe()["remaining_B"] == 1 and comp.observe()["stop"] == "Stop-Singleton"
    blocked = SessionCoordinator({"h1", "h2"}, _budget(1))
    blocked.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}}, L)
    assert blocked.observe()["stop"] == "A2" and blocked.observe()["remaining_B"] == 1
    assert "S4:charge" not in blocked.observe()["trace"]


def test_c19_rounds_mode_increments_once_and_stops_at_kmax() -> None:
    H = {"h1", "h2", "h3", "h4"}
    L = _library(t=_t("TEST", enabled_at="q0"))
    gamma = Gamma("q0", "KNOWN", mode="ROUNDS", K_max=2, rounds=0)
    assert gamma.remaining_B is None
    comp = SessionCoordinator(H, gamma)
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1", "h2", "h3"},)}},
                    "obs": {"iz": {"h1", "h2", "h3"}, "summary_confirmed": True, "post_summary": "q0"}}, L)
    assert comp.observe()["rounds"] == 1 and comp.observe()["remaining_B"] is None
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1", "h2"},)}},
                    "obs": {"iz": {"h1", "h2"}, "summary_confirmed": True, "post_summary": "q0"}}, L)
    assert comp.observe()["rounds"] == 2 and len(comp.observe()["H"]) > 1
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}}, L)
    assert comp.observe()["stop"] == "Stop-Budget" and comp.observe()["rounds"] == 2
    assert comp.observe()["trace"].count("S4:charge") == 2


def test_c20_not_sent_then_unknown_accumulates_retry() -> None:
    H = {"h1", "h2"}
    L = _library(t=_t("TEST"), rec=_t("RECOVER", enabled_at=None, eligible_unknown=True))
    comp = SessionCoordinator(H, Gamma("q0", "KNOWN", retry_cap=3))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}, "effect": "CONFIRMED-NOT-SENT"}, L)
    assert comp.observe()["qStatus"] == "KNOWN" and comp.observe()["retry"] == 1 and comp.observe()["H"] == H
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}, "effect": "UNKNOWN-EFFECT"}, L)
    assert comp.observe()["qStatus"] == "UNKNOWN" and comp.observe()["retry"] == 2 and comp.observe()["H"] == H
    comp.run_round({"raw": {"status": "OK", "classes": {"rec": ({"h1"},)}},
                    "obs": {"iz": {"h1", "h2"}, "target_confirmed": True, "prep_summary_confirmed": True,
                            "declared_target": "q_sync", "summary_confirmed": True}}, L)
    assert comp.observe()["q"] == "q_sync" and comp.observe()["qStatus"] == "KNOWN"


def test_c21_interpret_unknown_is_not_overwritten_by_ordinary_confirmation() -> None:
    H = {"h1", "h2"}
    L = _library(t=_t("TEST"))
    comp = SessionCoordinator(H, _budget(5))
    original_q = comp.gamma.current_summary
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}},
                    "obs": {"effect_class": "UNKNOWN-EFFECT", "summary_confirmed": True, "post_summary": "q1", "iz": {"h1"}}}, L)
    obs = comp.observe()
    assert obs["qStatus"] == "UNKNOWN" and obs["q"] is None
    assert "S9:commit" not in obs["trace"]
    assert obs["H"] == H and obs["retry"] == 1 and original_q == "q0"


def test_c22_prep_unmet_target_with_confirmed_successor_commits() -> None:
    H = {"h1", "h2", "h3"}
    L = _library(prep=_t("PREP"))
    comp = SessionCoordinator(H, _budget(5))
    comp.run_round({"raw": {"status": "OK", "classes": {"prep": ({"h1", "h2"},)}},
                    "obs": {"iz": {"h1", "h2"}, "target_confirmed": False,
                            "prep_summary_confirmed": True, "post_summary": "q1"}}, L)
    obs = comp.observe()
    assert obs["q"] == "q1" and "S9:commit" in obs["trace"] and obs["retry"] == 0


def test_c23_stale_history_version_is_rejected() -> None:
    gamma = Gamma("q0", "KNOWN", uncertainty_ref="U-fixture-1")
    eta = History(version=0)
    xi = SelectSnapshot("t", "TEST", "q0", 99, ({"h1"},), uncertainty_ref="U-fixture-1")
    z = Outcome(iz={"h1"}, summary_confirmed=True, post_summary="q1")
    result = commit_compatible_update(xi, z, gamma, eta, {"h1", "h2"})
    assert result.status == "SPEC-ERROR" and result.eta.version == 0 and result.H == {"h1", "h2"}


def test_c25_shared_uncertainty_through_prediction_snapshot_interpret_update() -> None:
    u_syn = SyntheticUncertainty("U-fixture", "1", half_width=1)
    u_narrow = SyntheticUncertainty("U-fixture", "narrow", half_width=0)
    u_other = SyntheticUncertainty("U-other", "1", half_width=1)
    cands = {"h1": 117, "h2": 119, "h3": 122}
    H = {"h1", "h2", "h3"}
    L = _library(t=_t("TEST"))
    round_data = {
        "raw": {"status": "OK", "synthetic_prediction": {"reference": 118, "candidates": cands, "tests": ("t",)}},
        "obs": {
            "synthetic_observation": {"observed": 118, "candidates": cands},
            "N_r": (100, 120, True, False), "D_r": (0, 10**9), "summary_confirmed": True, "post_summary": "q1",
        },
    }
    comp = SessionCoordinator(H, _budget(5, uncertainty_ref=u_syn.ref), uncertainty_ref=u_syn.ref)
    comp.run_round(round_data, L, predict_hook=_synthetic_predict_hook(u_syn), interpret_hook=_synthetic_interpret_hook(u_syn))
    obs = comp.observe()
    assert (obs["predUncertaintyConsumed"] == obs["predUncertaintyRef"]
            == obs["xiUncertaintyRef"] == obs["interpretUncertaintyRef"]
            == obs["commitUncertaintyRef"] == obs["uncertaintyRef"] == u_syn.ref)
    assert obs["xiHistoryVersion"] == 0 and obs["H"] == {"h1", "h2"} and "h3" not in obs["H"] and obs["etaVersion"] == 1
    narrow_classes, narrow_consumed = _synthetic_predict_hook(u_narrow)(round_data["raw"], H)
    narrow = predict_current(
        round_data["raw"], _budget(5, uncertainty_ref=u_syn.ref), History(), H,
        uncertainty_ref=u_narrow.ref, uncertainty_consumed=narrow_consumed, projected_override=narrow_classes,
    )
    assert narrow.status == "GAP" and narrow.reason == "no currently valid class"
    mismatched = SessionCoordinator(H, _budget(5, uncertainty_ref=u_syn.ref), uncertainty_ref=u_syn.ref)
    mismatched.run_round(round_data, L, predict_hook=_synthetic_predict_hook(u_syn), interpret_hook=_synthetic_interpret_hook(u_other))
    m_obs = mismatched.observe()
    assert m_obs["interpretUncertaintyRef"] == u_other.ref
    assert m_obs["H"] == H and m_obs["etaVersion"] == 0 and m_obs["remaining_B"] == 4 and m_obs["retry"] == 1
    assert "S9:commit" not in m_obs["trace"]


def test_c26_empty_compatible_class_vs_absent_observation() -> None:
    H = {"h1", "h2"}
    empty = SessionCoordinator(H, _budget(5))
    empty.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}},
                     "obs": {"iz": set(), "summary_confirmed": True, "post_summary": "q0"}}, _library(t=_t("TEST")))
    assert empty.observe()["H"] == set() and empty.observe()["stop"] == "Stop-Empty"
    absent = SessionCoordinator(H, _budget(5))
    absent.run_round({"raw": {"status": "OK", "classes": {"prep": ({"h1", "h2"},)}},
                      "obs": {"iz": None, "target_confirmed": False, "prep_summary_confirmed": True, "post_summary": "q1"}},
                     _library(prep=_t("PREP")))
    assert absent.observe()["H"] == H and absent.observe()["etaVersion"] == 1


# ---------------------------------------------------------------------------
# Ported session tests from algorithm decomposition witnesses.
# ---------------------------------------------------------------------------
def test_case_valid_test_commits_q1_and_stops_on_singleton() -> None:
    library = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), next_q="q1",
               obs_classes=(frozenset({"h1", "h2"}), frozenset({"h2", "h3"}), frozenset({"h1", "h3"}))),
        Action("t2", ActionKind.TEST, 1, frozenset({"q1"}), next_q="q1",
               obs_classes=(frozenset({"h1"}), frozenset({"h2"}))),
    ]
    session = _session(H=("h1", "h2", "h3"), q="q0")
    assert step(session, library, observation=_hyps("h1", "h2")).id == "t1"
    assert session.q == "q1" and session.charges == [("t1", 1)]
    assert step(session, library, observation=_hyps("h1")).id == "t2"
    assert session.stop == "Stop-Singleton"


def test_case08_unknown_effect_keeps_h_clears_summary_one_charge_counts_retry() -> None:
    library = [Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), next_q="q1", worst_remaining=1)]
    session = _session(retry_cap=5)
    step(session, library, error=ErrorKind.UNKNOWN_EFFECT)
    assert session.Hk == _hyps("h1", "h2") and session.q_status is QStatus.UNKNOWN
    assert session.retries == 1 and session.charges == [("t1", 1)]


def test_case09_confirmed_not_sent_keeps_known_and_counts_retry() -> None:
    library = [Action("prep", ActionKind.PREP, 1, frozenset({"q0"}), next_q="q1")]
    session = _session(retry_cap=5)
    step(session, library, error=ErrorKind.NOT_SENT)
    assert session.q_status is QStatus.KNOWN and session.q == "q0" and session.retries == 1 and session.stop is None


def test_case12_unconfirmed_recover_stays_unknown_confirmed_reads_new_summary() -> None:
    library = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), next_q="q1", worst_remaining=1),
        Action("recover", ActionKind.RECOVER, 1, frozenset({"x"}), next_q="q_sync", recover_when_unknown=True),
    ]
    session = _session(retry_cap=5)
    step(session, library, error=ErrorKind.UNKNOWN_EFFECT)
    step(session, library, observation=_hyps("h1", "h2"))
    assert session.q_status is QStatus.UNKNOWN and session.q == "q0"
    confirmed = _session(retry_cap=5)
    step(confirmed, library, error=ErrorKind.UNKNOWN_EFFECT)
    step(confirmed, library, observation=_hyps("h1", "h2"), confirmed_q="q_sync")
    assert confirmed.q == "q_sync" and confirmed.q_status is QStatus.KNOWN


def test_case13_retry_cap_reached_is_stop_error_not_budget() -> None:
    library = [Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), next_q="q0", worst_remaining=1)]
    session = _session(B=10, retry_cap=1)
    step(session, library, error=ErrorKind.UNKNOWN_EFFECT)
    assert session.stop == "Stop-Error" and session.remaining_B == 9


def test_case14_error_does_not_delete_candidates_or_double_charge() -> None:
    library = [Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), next_q="q0", worst_remaining=1)]
    session = _session(B=4)
    step(session, library, error=ErrorKind.NOT_SENT)
    assert session.Hk == _hyps("h1", "h2") and session.charges == [("t1", 1)]


def test_case15_stop_priority_is_exclusive_and_unknown_is_not_equivalent() -> None:
    assert UPDATE_STOP_PRIORITY == ("Stop-Empty", "Stop-Singleton", "Stop-645", "Stop-Equivalent", "Stop-Budget")
    singleton = _session(B=5)
    step(singleton, [Action("t", ActionKind.TEST, 1, frozenset({"q0"}), next_q="q0", worst_remaining=1)], observation=_hyps("h1"))
    assert singleton.stop == "Stop-Singleton"


# ---------------------------------------------------------------------------
# CR-2026-034 / CR-2026-035 shared behavioral contract & overlap differential.
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "case_id",
    [
        "L1842_distinguish_not_sent_vs_unknown",
        "L1844_s8_sole_known_writer",
        "L1940_unconfirmed_prep_enters_s7",
        "L1942_confirmed_not_sent_bypasses_prep_confirmation",
        "L1947_s9_commits_only_under_confirmed_known_guard",
    ],
)
def test_session_effect_contract(case_id: str) -> None:
    """Behavioral effect contract replacing retired TeX bindings (CR-2026-034 E / CR-2026-035 S-3)."""
    if case_id == "L1842_distinguish_not_sent_vs_unknown":
        c_ns = SessionCoordinator({"h1", "h2"}, _budget(5))
        c_ns.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}, "effect": "CONFIRMED-NOT-SENT"}, _library(t=_t()))
        assert c_ns.observe()["qStatus"] == "KNOWN" and c_ns.observe()["q"] == "q0" and c_ns.observe()["etaVersion"] == 0
        c_uk = SessionCoordinator({"h1", "h2"}, _budget(5))
        c_uk.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}, "effect": "UNKNOWN-EFFECT"}, _library(t=_t()))
        assert c_uk.observe()["qStatus"] == "UNKNOWN" and c_uk.observe()["q"] is None and c_uk.observe()["etaVersion"] == 0
    elif case_id == "L1844_s8_sole_known_writer":
        xi = SelectSnapshot("rec", "RECOVER", None, 0, ())
        z_ok = Outcome(kind="RECOVER", action_id="rec", prep_result_evaluated=True, target_confirmed=True,
                       summary_confirmed=True, declared_target="q_sync", post_summary="q_sync")
        res = resolve_outcome(z_ok, xi, Gamma(None, "UNKNOWN"), History())
        assert res.control == "COMMIT" and res.Gamma.q_status == "KNOWN" and res.outcome.post_summary == "q_sync"
        z_bad = Outcome(kind="RECOVER", action_id="rec", prep_result_evaluated=True, target_confirmed=False,
                        summary_confirmed=True, declared_target="q_sync", post_summary="q_sync")
        res_bad = resolve_outcome(z_bad, xi, Gamma(None, "UNKNOWN"), History())
        assert res_bad.control == "RETRY" and res_bad.Gamma.q_status == "UNKNOWN"
    elif case_id == "L1940_unconfirmed_prep_enters_s7":
        c = SessionCoordinator({"h1", "h2"}, _budget(5))
        c.run_round({"raw": {"status": "OK", "classes": {"prep": ({"h1", "h2"},)}},
                     "obs": {"iz": {"h1", "h2"}, "target_confirmed": False, "prep_summary_confirmed": False, "post_summary": "q1"}},
                    _library(prep=_t("PREP")))
        obs = c.observe()
        assert obs["qStatus"] == "UNKNOWN" and obs["q"] is None and obs["retry"] == 1 and "S9:commit" not in obs["trace"]
    elif case_id == "L1942_confirmed_not_sent_bypasses_prep_confirmation":
        c = SessionCoordinator({"h1", "h2"}, _budget(5))
        c.run_round({"raw": {"status": "OK", "classes": {"prep": ({"h1", "h2"},)}}, "effect": "CONFIRMED-NOT-SENT"},
                    _library(prep=_t("PREP")))
        obs = c.observe()
        assert obs["qStatus"] == "KNOWN" and obs["q"] == "q0" and obs["retry"] == 1
    elif case_id == "L1947_s9_commits_only_under_confirmed_known_guard":
        xi = SelectSnapshot("t", "TEST", "q0", 0, ({"h1"},))
        z_unconfirmed = Outcome(iz={"h1"}, summary_confirmed=False, post_summary="q1")
        r1 = commit_compatible_update(xi, z_unconfirmed, Gamma("q0", "KNOWN"), History(), {"h1", "h2"})
        assert r1.status == "OK" and r1.Gamma.current_summary == "q0"
        z_confirmed = Outcome(iz={"h1"}, summary_confirmed=True, post_summary="q1")
        r2 = commit_compatible_update(xi, z_confirmed, Gamma(None, "UNKNOWN"), History(), {"h1", "h2"})
        assert r2.status == "OK" and r2.Gamma.current_summary is None
        r3 = commit_compatible_update(xi, z_confirmed, Gamma("q0", "KNOWN"), History(), {"h1", "h2"})
        assert r3.status == "OK" and r3.Gamma.current_summary == "q1"


def test_step_composition_overlap() -> None:
    """CR-2026-035 S-3: verify common-domain overlap and adjudicated raw differences between step and SessionCoordinator."""
    # V01: normal two-round intersection matches on every comparable field
    lib_step = [
        Action("t1", ActionKind.TEST, 1, frozenset({"q0"}), next_q="q1", obs_classes=(frozenset({"h1", "h2"}),)),
        Action("t2", ActionKind.TEST, 1, frozenset({"q1"}), next_q="q1", obs_classes=(frozenset({"h1"}),)),
    ]
    s = Session(ResourceMode.BUDGET, cmin=1, Hk={"h1", "h2", "h3"}, q="q0", B=5, remaining_B=5, retry_cap=3)
    a1 = step(s, lib_step, observation={"h1", "h2"})
    a2 = step(s, lib_step, observation={"h1", "h2", "h3"})
    c = SessionCoordinator({"h1", "h2", "h3"}, _budget(5))
    L = _library(t1=_t("TEST", enabled_at="q0"), t2=_t("TEST", enabled_at="q1"))
    c.run_round({"raw": {"status": "OK", "classes": {"t1": ({"h1", "h2"},)}},
                 "obs": {"iz": {"h1", "h2"}, "summary_confirmed": True, "post_summary": "q1"}}, L)
    c.run_round({"raw": {"status": "OK", "classes": {"t2": ({"h1"},)}},
                 "obs": {"iz": {"h1", "h2", "h3"}, "summary_confirmed": True, "post_summary": "q1"}}, L)
    co = c.observe()
    assert [a1.id, a2.id] == ["t1", "t2"]
    assert s.Hk == co["H"] == {"h1", "h2"}
    assert s.q == co["q"] == "q1"
    assert s.q_status.value == co["qStatus"] == "KNOWN"
    assert s.remaining_B == co["remaining_B"] == 3
    assert s.retries == co["retry"] == 0
    assert s.stop is None and co["stop"] is None

    # V03: adjudicated raw difference on UNKNOWN summary (Session keeps 'q0', Gamma clears None)
    s_uk = Session(ResourceMode.BUDGET, cmin=1, Hk={"h1", "h2"}, q="q0", B=5, remaining_B=5, retry_cap=3)
    step(s_uk, [Action("t", ActionKind.TEST, 1, frozenset({"q0"}), obs_classes=(frozenset({"h1"}),))], error=ErrorKind.UNKNOWN_EFFECT)
    c_uk = SessionCoordinator({"h1", "h2"}, _budget(5))
    c_uk.run_round({"raw": {"status": "OK", "classes": {"t": ({"h1"},)}}, "effect": "UNKNOWN-EFFECT"}, _library(t=_t()))
    assert s_uk.q_status is QStatus.UNKNOWN and c_uk.observe()["qStatus"] == "UNKNOWN"
    assert s_uk.q == "q0" and c_uk.observe()["q"] is None
    assert s_uk.Hk == c_uk.observe()["H"] == {"h1", "h2"}
    assert s_uk.retries == c_uk.observe()["retry"] == 1


# ---------------------------------------------------------------------------
# KEEP-TRACE: C01--C26 admission coverage matrix across selection/timing/session.
# ---------------------------------------------------------------------------
CLTAV_ADMISSION_MATRIX = {
    "C01": ("selection", "test_c01_two_affordable_tests_minimax_and_tie"),
    "C02": ("selection", "test_c02_expensive_better_test_loses_to_cheap_distinguisher"),
    "C03": ("selection", "test_c03_expensive_distinguisher_falls_back_to_affordable_prep"),
    "C04": ("selection", "test_c04_unaffordable_distinguisher_without_prep_is_a2"),
    "C05": ("selection", "test_c05_affordable_uninformative_test_is_a3_not_a2"),
    "C06": ("selection", "test_c06_unaffordable_uninformative_test_is_still_a3"),
    "C07": ("selection", "test_c07_uninformative_test_with_affordable_prep_selects_prep"),
    "C08": ("selection", "test_c08_uninformative_test_with_unaffordable_prep_is_a2"),
    "C09": ("selection", "test_c09_overlapping_class_containing_h_is_still_distinguishing"),
    "C10": ("selection", "test_c10_unknown_gap_selects_only_affordable_recover"),
    "C11": ("selection", "test_c11_unknown_gap_without_recover_is_a4_not_backend_gap"),
    "C12": ("selection", "test_c12_unknown_gap_unaffordable_recover_is_a5"),
    "C13": ("selection", "test_c13_known_global_gap_with_affordable_prep_selects_prep"),
    "C14": ("selection", "test_c14_known_global_gap_unaffordable_prep_is_a2"),
    "C15": ("selection", "test_c15_known_global_gap_without_fallback_is_named_gap"),
    "C16": ("selection", "test_c16_local_empty_projection_allows_prep"),
    "C17": ("selection", "test_c17_excluded_only_projection_is_named_gap"),
    "C18": ("session", "test_c18_budget_non_unit_cost_charges_once_per_execute"),
    "C19": ("session", "test_c19_rounds_mode_increments_once_and_stops_at_kmax"),
    "C20": ("session", "test_c20_not_sent_then_unknown_accumulates_retry"),
    "C21": ("session", "test_c21_interpret_unknown_is_not_overwritten_by_ordinary_confirmation"),
    "C22": ("session", "test_c22_prep_unmet_target_with_confirmed_successor_commits"),
    "C23": ("session", "test_c23_stale_history_version_is_rejected"),
    "C24": ("timing", "test_c24_half_open_interval_topology"),
    "C25": ("session", "test_c25_shared_uncertainty_through_prediction_snapshot_interpret_update"),
    "C26": ("session", "test_c26_empty_compatible_class_vs_absent_observation"),
}


def test_admission_matrix_maps_each_row_to_a_function() -> None:
    import importlib.util
    from pathlib import Path

    unit_dir = Path(__file__).resolve().parent

    def _load_mod(mod_name: str, filename: str):
        spec = importlib.util.spec_from_file_location(mod_name, unit_dir / filename)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    modules = {
        "session": globals(),
        "selection": vars(_load_mod("_cltav_sel_mod", "test_cltav_selection.py")),
        "timing": vars(_load_mod("_cltav_tim_mod", "test_cltav_timing.py")),
    }
    assert set(CLTAV_ADMISSION_MATRIX) == {f"C{i:02d}" for i in range(1, 27)}
    for cid, (bucket, fn_name) in CLTAV_ADMISSION_MATRIX.items():
        assert callable(modules[bucket].get(fn_name)), cid
