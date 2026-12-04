"""Unit tests for CL-TAV prediction projection, admission, and one-step minimax selection."""

from __future__ import annotations

import pytest

import cltav
from cltav.selection import (
    admit_decision,
    can_strictly_reduce,
    predict_current,
    select_and_admit,
    select_minimax,
)
from cltav.session import SessionCoordinator, step
from cltav.types import (
    Action,
    ActionKind,
    ErrorKind,
    Gamma,
    History,
    PredictionResult,
    ResourceMode,
    Session,
)


def _library(**tests):
    return {name: {"id": name, **spec} for name, spec in tests.items()}


def _t(kind="TEST", cost=1, enabled_at="q0", **extra):
    return {"kind": kind, "cost": cost, "enabled_at": enabled_at, **extra}


def _budget(amount: int, **kw) -> Gamma:
    return Gamma(**{"current_summary": "q0", "q_status": "KNOWN", "mode": "BUDGET", "remaining_B": amount, **kw})


def _hyps(*names: str) -> set[str]:
    return set(names)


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


def test_select_minimax_excludes_error_and_rejects_empty() -> None:
    H = {"h1", "h2", "h3"}
    # Only valid nonempty classes enter s(t); ERROR is never a scored class.
    tid, classes = select_minimax(
        [("t_wide", 1, ({"h1", "h2"},)), ("t_tight", 1, ({"h1"}, {"h2", "h3"}))],
        H,
    )
    assert tid == "t_wide" or tid == "t_tight"
    assert max(len(c) for c in classes) == 2
    with pytest.raises(ValueError, match="empty"):
        select_minimax([], H)
    with pytest.raises(ValueError, match="empty"):
        select_minimax([("uninformative", 1, (set(H),))], H)


def test_case03_overlapping_classes_still_distinguishing() -> None:
    comp = SessionCoordinator({"h1", "h2"}, _budget(5))
    L = _library(t=_t("TEST"))
    comp.run_round(
        {"raw": {"status": "OK", "classes": {"t": ({"h1", "h2"}, {"h1"})}},
         "obs": {"iz": {"h1"}, "summary_confirmed": True, "post_summary": "q0"}},
        L,
    )
    assert comp.observe()["stop"] == "Stop-Singleton"


def test_case04_backend_gap_with_eligible_prep() -> None:
    comp = SessionCoordinator({"h1", "h2"}, _budget(5))
    L = _library(t=_t("TEST"), prep=_t("PREP", enabled_at="q0"))
    comp.run_round(
        {"raw": {"status": "GAP", "reason": "gap"},
         "obs": {"iz": {"h1", "h2"}, "summary_confirmed": True, "post_summary": "q1"}},
        L,
    )
    obs = comp.observe()
    assert "S3:select:ACTION:PREP" in obs["trace"] and obs["stop"] is None


def test_case05_backend_gap_without_fallback_is_named_gap() -> None:
    comp = SessionCoordinator({"h1", "h2"}, _budget(5))
    L = _library(t=_t("TEST"))
    comp.run_round({"raw": {"status": "GAP", "reason": "Stop-TestGap"}}, L)
    assert comp.observe()["stop"] == "Stop-TestGap"


def test_case06_excluded_only_projection_is_a_gap() -> None:
    comp = SessionCoordinator({"h1", "h2"}, _budget(5))
    L = _library(t=_t("TEST"))
    comp.run_round({"raw": {"status": "OK", "classes": {"t": ({"h3"},)}}}, L)
    obs = comp.observe()
    assert obs["stop"] == "no currently valid class"
    assert obs["remaining_B"] == 5


def test_trajectory_gap_unknown_selects_only_recover() -> None:
    comp = SessionCoordinator({"h1", "h2"}, Gamma(None, "UNKNOWN"))
    L = _library(prep=_t("PREP", enabled_at=None), rec=_t("RECOVER", enabled_at=None, eligible_unknown=True))
    comp.run_round(
        {"raw": {"status": "GAP", "reason": "gap"},
         "obs": {"iz": {"h1", "h2"}, "target_confirmed": True,
                 "prep_summary_confirmed": True, "declared_target": "q_sync"}},
        L,
    )
    assert "S3:select:ACTION:RECOVER" in comp.observe()["trace"]


def test_trajectory_gap_eligible_but_unaffordable_is_a5_no_charge() -> None:
    comp = SessionCoordinator({"h1", "h2"}, _budget(1, q_status="UNKNOWN", current_summary=None))
    L = _library(rec=_t("RECOVER", cost=5, enabled_at=None, eligible_unknown=True))
    comp.run_round({"raw": {"status": "GAP", "reason": "gap"}}, L)
    obs = comp.observe()
    assert obs["stop"] == "A5" and obs["remaining_B"] == 1 and "S4:charge" not in obs["trace"]


def test_c01_two_affordable_tests_minimax_and_tie() -> None:
    H = {"h1", "h2", "h3"}
    L = _library(t_wide=_t("TEST", cost=1), t_tight=_t("TEST", cost=1))
    pred = PredictionResult("OK", classes_by_test={"t_wide": ({"h1", "h2"},), "t_tight": ({"h1"},)})
    dec = select_and_admit(_budget(5), H, L, pred)
    assert dec.kind == "ACTION" and dec.action_kind == "TEST" and dec.action_id == "t_tight"
    L_tie = _library(tb=_t("TEST", cost=2), ta=_t("TEST", cost=1))
    pred_tie = PredictionResult("OK", classes_by_test={"tb": ({"h1"},), "ta": ({"h1"},)})
    assert select_and_admit(_budget(5), H, L_tie, pred_tie).action_id == "ta"
    L_id = _library(zb=_t("TEST", cost=1), za=_t("TEST", cost=1))
    pred_id = PredictionResult("OK", classes_by_test={"zb": ({"h1"},), "za": ({"h1"},)})
    assert select_and_admit(_budget(5), H, L_id, pred_id).action_id == "za"


def test_c02_expensive_better_test_loses_to_cheap_distinguisher() -> None:
    H = {"h1", "h2", "h3"}
    L = _library(costly=_t("TEST", cost=5), cheap=_t("TEST", cost=1))
    pred = PredictionResult("OK", classes_by_test={"costly": ({"h1"},), "cheap": ({"h1", "h2"},)})
    dec = select_and_admit(_budget(1), H, L, pred)
    assert dec.kind == "ACTION" and dec.action_id == "cheap"


def test_c03_expensive_distinguisher_falls_back_to_affordable_prep() -> None:
    H = {"h1", "h2"}
    L = _library(costly=_t("TEST", cost=5), prep=_t("PREP", cost=1))
    pred = PredictionResult("OK", classes_by_test={"costly": ({"h1"},)})
    dec = select_and_admit(_budget(1), H, L, pred)
    assert dec.kind == "ACTION" and dec.action_kind == "PREP" and dec.action_id == "prep"


def test_c04_unaffordable_distinguisher_without_prep_is_a2() -> None:
    H = {"h1", "h2"}
    L = _library(costly=_t("TEST", cost=5))
    pred = PredictionResult("OK", classes_by_test={"costly": ({"h1"},)})
    gamma = _budget(1)
    dec = select_and_admit(gamma, H, L, pred)
    assert dec.kind == "EXIT" and dec.reason == "A2"
    assert gamma.remaining_B == 1


def test_c05_affordable_uninformative_test_is_a3_not_a2() -> None:
    H = {"h1", "h2"}
    L = _library(t=_t("TEST", cost=1))
    pred = PredictionResult("OK", classes_by_test={"t": (set(H),)})
    dec = select_and_admit(_budget(5), H, L, pred)
    assert dec.kind == "EXIT" and dec.reason == "A3"


def test_c06_unaffordable_uninformative_test_is_still_a3() -> None:
    H = {"h1", "h2"}
    L = _library(t=_t("TEST", cost=5))
    pred = PredictionResult("OK", classes_by_test={"t": (set(H),)})
    dec = select_and_admit(_budget(1), H, L, pred)
    assert dec.kind == "EXIT" and dec.reason == "A3"


def test_c07_uninformative_test_with_affordable_prep_selects_prep() -> None:
    H = {"h1", "h2"}
    L = _library(t=_t("TEST", cost=1), prep=_t("PREP", cost=1))
    pred = PredictionResult("OK", classes_by_test={"t": (set(H),)})
    dec = select_and_admit(_budget(5), H, L, pred)
    assert dec.kind == "ACTION" and dec.action_kind == "PREP"


def test_c08_uninformative_test_with_unaffordable_prep_is_a2() -> None:
    H = {"h1", "h2"}
    L = _library(t=_t("TEST", cost=1), prep=_t("PREP", cost=5))
    pred = PredictionResult("OK", classes_by_test={"t": (set(H),)})
    dec = select_and_admit(_budget(1), H, L, pred)
    assert dec.kind == "EXIT" and dec.reason == "A2"


def test_c09_overlapping_class_containing_h_is_still_distinguishing() -> None:
    H = {"h1", "h2"}
    L = _library(t=_t("TEST"))
    pred = PredictionResult("OK", classes_by_test={"t": (set(H), {"h1"})})
    dec = select_and_admit(_budget(5), H, L, pred)
    assert dec.kind == "ACTION" and dec.action_id == "t"
    assert max(len(c) for c in dec.classes_used) == len(H)


def test_c10_unknown_gap_selects_only_affordable_recover() -> None:
    H = {"h1", "h2"}
    L = _library(prep=_t("PREP", enabled_at=None), rec=_t("RECOVER", enabled_at=None, eligible_unknown=True))
    pred = PredictionResult("GAP", reason="backend-gap")
    dec = select_and_admit(Gamma(None, "UNKNOWN"), H, L, pred)
    assert dec.kind == "ACTION" and dec.action_kind == "RECOVER"


def test_c11_unknown_gap_without_recover_is_a4_not_backend_gap() -> None:
    H = {"h1", "h2"}
    L = _library(t=_t("TEST"))
    pred = PredictionResult("GAP", reason="backend-gap")
    dec = select_and_admit(Gamma(None, "UNKNOWN"), H, L, pred)
    assert dec.kind == "EXIT" and dec.reason == "A4"
    comp = SessionCoordinator(H, Gamma(None, "UNKNOWN"))
    comp.run_round({"raw": {"status": "GAP", "reason": "backend-gap"}}, L)
    obs = comp.observe()
    assert obs["stop"] == "A4"
    assert "S3:select:EXIT" in "".join(obs["trace"])
    assert obs["stop"] != "backend-gap"
    assert "S4:charge" not in obs["trace"]


def test_c12_unknown_gap_unaffordable_recover_is_a5() -> None:
    H = {"h1", "h2"}
    L = _library(rec=_t("RECOVER", cost=5, enabled_at=None, eligible_unknown=True))
    pred = PredictionResult("GAP", reason="backend-gap")
    gamma = _budget(1, q_status="UNKNOWN", current_summary=None)
    dec = select_and_admit(gamma, H, L, pred)
    assert dec.kind == "EXIT" and dec.reason == "A5"
    assert gamma.remaining_B == 1


def test_c13_known_global_gap_with_affordable_prep_selects_prep() -> None:
    H = {"h1", "h2"}
    L = _library(t=_t("TEST"), prep=_t("PREP"))
    pred = PredictionResult("GAP", reason="backend-gap")
    dec = select_and_admit(_budget(5), H, L, pred)
    assert dec.kind == "ACTION" and dec.action_kind == "PREP"


def test_c14_known_global_gap_unaffordable_prep_is_a2() -> None:
    H = {"h1", "h2"}
    L = _library(t=_t("TEST"), prep=_t("PREP", cost=5))
    pred = PredictionResult("GAP", reason="backend-gap")
    dec = select_and_admit(_budget(1), H, L, pred)
    assert dec.kind == "EXIT" and dec.reason == "A2"


def test_c15_known_global_gap_without_fallback_is_named_gap() -> None:
    H = {"h1", "h2"}
    L = _library(t=_t("TEST"))
    pred = PredictionResult("GAP", reason="backend-gap")
    dec = select_and_admit(_budget(5), H, L, pred)
    assert dec.kind == "SPEC-ERROR" and dec.reason == "backend-gap"


def test_c16_local_empty_projection_allows_prep() -> None:
    H = {"h1", "h2"}
    L = _library(bad=_t("TEST"), good=_t("TEST"), prep=_t("PREP"))
    pred = PredictionResult("OK", classes_by_test={"bad": (), "good": (set(H),)})
    dec = select_and_admit(_budget(5), H, L, pred)
    assert dec.kind == "ACTION" and dec.action_kind == "PREP"


def test_c17_excluded_only_projection_is_named_gap() -> None:
    H = {"h1", "h2"}
    L = _library(t=_t("TEST"))
    gamma = _budget(5)
    pred = predict_current({"status": "OK", "classes": {"t": ({"h3"},)}}, gamma, History(), H)
    assert pred.status == "GAP"
    dec = select_and_admit(gamma, H, L, pred)
    assert dec.kind == "SPEC-ERROR" and dec.reason == "no currently valid class"
    assert gamma.remaining_B == 5


# ---------------------------------------------------------------------------
# Ported selection tests from algorithm decomposition witnesses.
# ---------------------------------------------------------------------------
def test_case03_uninformative_test_not_charged_and_prep_chosen() -> None:
    library = [
        Action("uninformative", ActionKind.TEST, 1, frozenset({"q0"}), obs_classes=(frozenset({"h1", "h2"}),)),
        Action("prep", ActionKind.PREP, 1, frozenset({"q0"}), next_q="q1"),
    ]
    session = _session()
    chosen = step(session, library, observation=_hyps("h1", "h2"))
    assert chosen is not None and chosen.id == "prep"
    assert session.charges == [("prep", 1)]


def test_case04_overlapping_classes_remain_distinguishing() -> None:
    overlap = Action(
        "overlap",
        ActionKind.TEST,
        1,
        frozenset({"q0"}),
        worst_remaining=2,
        obs_classes=(frozenset({"h1", "h2"}), frozenset({"h1"}), frozenset({"h2"})),
    )
    assert can_strictly_reduce(overlap, _hyps("h1", "h2"))
    session = _session()
    chosen = step(session, [overlap], observation=_hyps("h1", "h2"))
    assert chosen is not None and chosen.id == "overlap"


def test_case06_distinguishing_but_unaffordable_is_stop_budget() -> None:
    costly = Action("costly", ActionKind.TEST, 5, frozenset({"q0"}), worst_remaining=1)
    session = _session(B=1)
    assert step(session, [costly], observation=_hyps("h1")) is None
    assert session.stop == "Stop-Budget"
    assert session.charges == []


def test_case07_unknown_without_recover_is_a4_with_eligible_unaffordable_a5() -> None:
    no_recover = Action("t", ActionKind.TEST, 1, frozenset({"q0"}), worst_remaining=1)
    session = _session()
    step(session, [no_recover], error=ErrorKind.UNKNOWN_EFFECT)
    assert admit_decision(session, [no_recover]) == "A4"
    costly_recover = Action("recover", ActionKind.RECOVER, 9, frozenset({"x"}), next_q="q_sync", recover_when_unknown=True)
    session2 = _session(B=2, retry_cap=5)
    step(session2, [no_recover, costly_recover], error=ErrorKind.UNKNOWN_EFFECT)
    assert admit_decision(session2, [no_recover, costly_recover]) == "A5"
