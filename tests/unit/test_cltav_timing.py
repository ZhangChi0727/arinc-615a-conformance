"""Unit tests for CL-TAV instance-paired timing and four-valued interval verdicts."""

from __future__ import annotations

import cltav.timing as timing
from cltav.types import Disposition, Event, EventKind, PairingPolicy, TimedObligation


def _ob(
    trigger: Event,
    *,
    upper: float = 3.0,
    closed: bool = True,
    pairing: PairingPolicy = PairingPolicy.UNIQUE_KEY,
    concurrent: bool = False,
) -> TimedObligation:
    return TimedObligation(
        trigger,
        upper_bound=upper,
        upper_closed=closed,
        pairing=pairing,
        concurrent_same_key=concurrent,
    )


def test_wrong_key_response_does_not_suppress_unmatched_timeout() -> None:
    a = Event(0, 0.0, EventKind.TRIG, "A")
    b_resp = Event(1, 1.0, EventKind.RESP, "B")
    trace = (a, b_resp)
    obligation = _ob(a)
    assert timing.no_response(obligation, trace, 4.0) is True
    assert timing.t2_holds(obligation, trace) is False


def test_matching_response_discharges_instance() -> None:
    a = Event(0, 0.0, EventKind.TRIG, "A")
    resp = Event(1, 1.0, EventKind.RESP, "A")
    obligation = _ob(a)
    assert timing.no_response(obligation, (a, resp), 4.0) is False
    assert timing.instance_disposition(obligation, (a, resp), 4.0) is Disposition.DISCHARGED
    assert timing.t2_holds(obligation, (a, resp)) is True
    assert timing.paired_response(obligation, (a, resp)) is resp


def test_equal_time_later_index_response_is_processed() -> None:
    trig = Event(0, 1.0, EventKind.TRIG, "A")
    resp = Event(1, 1.0, EventKind.RESP, "A")
    obligation = _ob(trig)
    assert timing.match_r(obligation, trig, resp, (trig,)) == "MATCH"
    assert timing.no_response(obligation, (trig, resp), 4.0) is False
    assert timing.t2_holds(obligation, (trig, resp)) is True


def test_cancellation_does_not_produce_later_timeout() -> None:
    trig = Event(0, 0.0, EventKind.TRIG, "A")
    cancel = Event(1, 0.5, EventKind.CANCEL, "A")
    resp = Event(2, 1.0, EventKind.RESP, "A")
    obligation = _ob(trig)
    trace = (trig, cancel, resp)
    assert timing.no_response(obligation, trace, 4.0) is False
    assert timing.instance_disposition(obligation, trace, 4.0) is Disposition.CANCELLED
    assert timing.t2_holds(obligation, trace) is False
    assert timing.paired_response(obligation, trace) is None


def test_supersession_does_not_timeout_the_old_instance() -> None:
    first = Event(0, 0.0, EventKind.TRIG, "A")
    second = Event(1, 0.5, EventKind.TRIG, "A")
    resp = Event(2, 1.0, EventKind.RESP, "A")
    obligation = _ob(first)
    successor = _ob(second)
    trace = (first, second, resp)
    assert timing.instance_disposition(obligation, trace, 5.0) is Disposition.SUPERSEDED
    assert timing.no_response(obligation, trace, 5.0) is False
    assert timing.t2_holds(obligation, trace) is False
    assert timing.paired_response(obligation, trace) is None
    assert timing.instance_disposition(successor, trace, 5.0) is Disposition.DISCHARGED
    assert timing.t2_holds(successor, trace) is True
    assert timing.paired_response(successor, trace) is resp


def test_ambiguous_unique_key_pairing_is_error_not_fail() -> None:
    first = Event(0, 0.0, EventKind.TRIG, "A")
    second = Event(1, 0.5, EventKind.TRIG, "A")
    resp = Event(2, 1.0, EventKind.RESP, "A")
    obligation = _ob(first, concurrent=True)
    other = _ob(second, concurrent=True)
    trace = (first, second, resp)
    assert timing.no_response(obligation, trace, 4.0) is Disposition.ERROR
    assert timing.no_response(other, trace, 4.0) is Disposition.ERROR
    assert timing.t2_holds(obligation, trace) is False
    assert timing.t2_holds(other, trace) is False
    assert timing.paired_response(obligation, trace) is None


def test_fifo_one_response_belongs_only_to_oldest() -> None:
    first = Event(0, 0.0, EventKind.TRIG, "A")
    second = Event(1, 0.5, EventKind.TRIG, "A")
    resp = Event(2, 1.0, EventKind.RESP, "A")
    oldest = _ob(first, pairing=PairingPolicy.FIFO, concurrent=True)
    newest = _ob(second, pairing=PairingPolicy.FIFO, concurrent=True)
    trace = (first, second, resp)
    assert timing.instance_disposition(oldest, trace, 4.0) is Disposition.DISCHARGED
    assert timing.t2_holds(oldest, trace) is True
    assert timing.no_response(oldest, trace, 4.0) is False
    assert timing.paired_response(oldest, trace) is resp
    assert timing.instance_disposition(newest, trace, 4.0) is Disposition.ACTIVE
    assert timing.t2_holds(newest, trace) is False
    assert timing.no_response(newest, trace, 4.0) is True
    assert timing.paired_response(newest, trace) is None


def test_most_recent_one_response_belongs_only_to_newest() -> None:
    first = Event(0, 0.0, EventKind.TRIG, "A")
    second = Event(1, 0.5, EventKind.TRIG, "A")
    resp = Event(2, 1.0, EventKind.RESP, "A")
    oldest = _ob(first, pairing=PairingPolicy.MOST_RECENT, concurrent=True)
    newest = _ob(second, pairing=PairingPolicy.MOST_RECENT, concurrent=True)
    trace = (first, second, resp)
    assert timing.instance_disposition(oldest, trace, 4.0) is Disposition.ACTIVE
    assert timing.t2_holds(oldest, trace) is False
    assert timing.no_response(oldest, trace, 4.0) is True
    assert timing.paired_response(oldest, trace) is None
    assert timing.instance_disposition(newest, trace, 4.0) is Disposition.DISCHARGED
    assert timing.t2_holds(newest, trace) is True
    assert timing.no_response(newest, trace, 4.0) is False
    assert timing.paired_response(newest, trace) is resp


def test_fifo_two_responses_have_distinct_owners() -> None:
    first = Event(0, 0.0, EventKind.TRIG, "A")
    second = Event(1, 0.5, EventKind.TRIG, "A")
    resp0 = Event(2, 1.0, EventKind.RESP, "A")
    resp1 = Event(3, 1.5, EventKind.RESP, "A")
    oldest = _ob(first, pairing=PairingPolicy.FIFO, concurrent=True)
    newest = _ob(second, pairing=PairingPolicy.FIFO, concurrent=True)
    trace = (first, second, resp0, resp1)
    assert timing.t2_holds(oldest, trace) is True
    assert timing.t2_holds(newest, trace) is True
    assert timing.paired_response(oldest, trace) is resp0
    assert timing.paired_response(newest, trace) is resp1
    assert timing.paired_response(oldest, trace) is not timing.paired_response(newest, trace)
    assert timing.no_response(oldest, trace, 4.0) is False
    assert timing.no_response(newest, trace, 4.0) is False


def test_closed_upper_bound_admits_response_exactly_at_deadline() -> None:
    trig = Event(0, 0.0, EventKind.TRIG, "A")
    obligation = _ob(trig, upper=3.0, closed=True)
    assert timing.no_response(obligation, (trig,), 3.0) is False
    assert timing.no_response(obligation, (trig,), 4.0) is True
    on_time = Event(1, 3.0, EventKind.RESP, "A")
    assert timing.t2_holds(obligation, (trig, on_time)) is True
    assert timing.no_response(obligation, (trig, on_time), 4.0) is False


def test_open_upper_bound_expires_at_deadline() -> None:
    trig = Event(0, 0.0, EventKind.TRIG, "A")
    obligation = _ob(trig, upper=3.0, closed=False)
    assert timing.no_response(obligation, (trig,), 3.0) is True
    late = Event(1, 3.0, EventKind.RESP, "A")
    assert timing.t2_holds(obligation, (trig, late)) is False
    assert timing.no_response(obligation, (trig, late), 4.0) is False


# ---------------------------------------------------------------------------
# Ported four-valued interval timing tests (CR-2026-035 S-2).
# ---------------------------------------------------------------------------
def test_module_t5_half_open_and_empty_domain() -> None:
    match = lambda _o, _x: "legit"
    N = (100, 120, True, False)
    assert timing.interpret_timed_observation("valid", (119.9995, 119.9995), None, N, (0, 10**9), match) == "PASS"
    assert timing.interpret_timed_observation("valid", (120, 120), None, N, (0, 10**9), match) == "FAIL"
    assert timing.interpret_timed_observation("valid", (119.9, 120.1), None, N, (0, 10**9), match) == "INCONCLUSIVE"
    assert timing.interpret_timed_observation("valid", (-2, -1), None, N, (0, 10**9), match) == "ERROR"
    N_closed = (100, 120, True, True)
    assert timing.interpret_timed_observation("valid", (120, 120), None, N_closed, (0, 10**9), match) == "PASS"


def test_module_no_response_open_closed_with_error() -> None:
    closed = lambda _o, _x: {"lower_horizon": 121, "closed": True}
    opened = lambda _o, _x: {"lower_horizon": 120, "closed": False}
    N = (100, 120, True, True)
    assert timing.interpret_timed_observation("valid", (0, 0), None, N, (0, 10**9), closed) == "FAIL"
    assert timing.interpret_timed_observation("valid", (0, 0), None, N, (0, 10**9), opened) == "FAIL"
    near = lambda _o, _x: {"lower_horizon": 120, "closed": True}
    assert timing.interpret_timed_observation("valid", (0, 0), None, N, (0, 10**9), near) == "INCONCLUSIVE"


def test_module_single_ownership_and_ambiguity() -> None:
    N = (100, 120, True, True)
    assert timing.interpret_timed_observation("valid", (0, 0), None, N, (0, 10**9), lambda _o, _x: "ambiguous") == "ERROR"
    assert timing.interpret_timed_observation("valid", (0, 0), None, N, (0, 10**9), lambda _o, _x: None) == "ERROR"


def test_module_timing_helper_interval_intersection_only() -> None:
    eps = 1
    observed = 118
    m = (observed - eps, observed + eps)
    N = (100, 120, True, False)
    assert timing.interpret_timed_observation("valid", m, None, N, (0, 10**9), lambda _o, _x: "legit") == "PASS"
    H = {"h1", "h2", "h3"}
    compatible = {"h1", "h2"}
    assert H & compatible == {"h1", "h2"}


def test_c24_half_open_interval_topology() -> None:
    match = lambda _o, _x: "legit"
    N = (100, 120, True, False)
    assert timing.interpret_timed_observation("valid", (119.9995, 119.9995), None, N, (0, 10**9), match) == "PASS"
    assert timing.interpret_timed_observation("valid", (120, 120), None, N, (0, 10**9), match) == "FAIL"
    assert timing.interpret_timed_observation("valid", (119.9, 120.1), None, N, (0, 10**9), match) == "INCONCLUSIVE"


def test_timing_instance_marker_and_four_valued_verdict_boundaries() -> None:
    """CR-2026-035 S-3: compare instance marker and four-valued verdict without equating bool to FAIL."""
    trig = Event(0, 0.0, EventKind.TRIG, "K")
    closed_ob = _ob(trig, upper=120.0, closed=True)
    open_ob = _ob(trig, upper=120.0, closed=False)
    assert timing.no_response(closed_ob, (trig,), 119.0) is False
    assert timing.no_response(closed_ob, (trig,), 120.0) is False
    assert timing.no_response(closed_ob, (trig,), 121.0) is True
    assert timing.no_response(open_ob, (trig,), 120.0) is True
    N = (0, 120, True, True)
    assert timing.interpret_timed_observation("valid", (0, 0), None, N, (0, 10**9), lambda _o, _x: {"lower_horizon": 119, "closed": True}) == "INCONCLUSIVE"
    assert timing.interpret_timed_observation("valid", (0, 0), None, N, (0, 10**9), lambda _o, _x: {"lower_horizon": 120, "closed": True}) == "INCONCLUSIVE"
    assert timing.interpret_timed_observation("valid", (0, 0), None, N, (0, 10**9), lambda _o, _x: {"lower_horizon": 121, "closed": True}) == "FAIL"
    assert timing.interpret_timed_observation("valid", (0, 0), None, N, (0, 10**9), lambda _o, _x: {"lower_horizon": 120, "closed": False}) == "FAIL"
