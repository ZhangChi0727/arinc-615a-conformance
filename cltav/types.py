"""Core bounded types and constants for the CL-TAV verification framework.

Pure standard library module. Contains no protocol codec, solver, or synthetic
test fixtures.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum


class ResourceMode(str, Enum):
    BUDGET = "BUDGET"
    ROUNDS = "ROUNDS"


class ActionKind(str, Enum):
    TEST = "TEST"
    PREP = "PREP"
    RECOVER = "RECOVER"


class QStatus(str, Enum):
    KNOWN = "KNOWN"
    UNKNOWN = "UNKNOWN"


class ErrorKind(str, Enum):
    NOT_SENT = "NOT_SENT"
    UNKNOWN_EFFECT = "UNKNOWN_EFFECT"


class EventKind(str, Enum):
    TRIG = "TRIG"
    RESP = "RESP"
    CANCEL = "CANCEL"
    SUPERSEDE = "SUPERSEDE"


class PairingPolicy(str, Enum):
    UNIQUE_KEY = "UNIQUE-KEY"
    FIFO = "FIFO"
    MOST_RECENT = "MOST-RECENT"


class Disposition(str, Enum):
    ACTIVE = "ACTIVE"
    DISCHARGED = "DISCHARGED"
    CANCELLED = "CANCELLED"
    SUPERSEDED = "SUPERSEDED"
    ERROR = "ERROR"


class PredictionGapError(ValueError):
    """A currently enabled TEST declares classes that project to no current survivors."""

    def __init__(self, action_id: str) -> None:
        self.action_id = action_id
        super().__init__(
            f"prediction gap: test {action_id} has no currently valid observation class"
        )


# Update-path stop arbitration (first matching stop class wins).
UPDATE_STOP_PRIORITY = (
    "Stop-Empty",
    "Stop-Singleton",
    "Stop-645",
    "Stop-Equivalent",
    "Stop-Budget",
)

# Admission/selection outcomes when choosing among admissible actions A and selectable subset S.
ADMIT_SELECT_TABLE = {
    "A1": "S nonempty: execute the chosen action",
    "A2": "KNOWN: a strictly-reducing TEST or Prep exists but is unaffordable: Stop-Budget",
    "A3": "KNOWN: no strictly-reducing TEST and no Prep: Stop-NoDistinguisher",
    "A4": "UNKNOWN: Recover not eligible: Stop-Error",
    "A5": "UNKNOWN: Recover eligible but unaffordable: Stop-Budget",
}


def is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def require_nonneg_int(value: object, name: str) -> int:
    if not is_strict_int(value) or int(value) < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return int(value)


def require_pos_int(value: object, name: str) -> int:
    if not is_strict_int(value) or int(value) < 1:
        raise ValueError(f"{name} must be a positive integer")
    return int(value)


@dataclass(frozen=True)
class Action:
    id: str
    kind: ActionKind
    cost: int
    enabled_at: frozenset[str]
    worst_remaining: int | None = None
    next_q: str | None = None
    obs_classes: tuple[frozenset[str], ...] = ()
    recover_when_unknown: bool = False

    def __post_init__(self) -> None:
        require_nonneg_int(self.cost, "action cost")
        if self.worst_remaining is not None:
            require_nonneg_int(self.worst_remaining, "worst_remaining")
        if self.kind is ActionKind.RECOVER and self.recover_when_unknown and not self.next_q:
            raise ValueError("eligible Recover must declare a recovery target next_q")


@dataclass
class Session:
    mode: ResourceMode
    cmin: int
    Hk: set[str]
    q: str
    q_status: QStatus = QStatus.KNOWN
    remaining_B: int | None = None
    B: int | None = None
    Kmax: int | None = None
    rounds: int = 0
    retries: int = 0
    retry_cap: int = 1
    stop: str | None = None
    charges: list[tuple[str, int]] = field(default_factory=list)
    history: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.cmin = require_pos_int(self.cmin, "cmin")
        self.rounds = require_nonneg_int(self.rounds, "rounds")
        self.retries = require_nonneg_int(self.retries, "retries")
        self.retry_cap = require_pos_int(self.retry_cap, "retry_cap")
        if self.mode is ResourceMode.BUDGET:
            if self.B is None or self.remaining_B is None:
                raise ValueError("BUDGET mode requires finite B and remaining_B")
            self.B = require_nonneg_int(self.B, "B")
            self.remaining_B = require_nonneg_int(self.remaining_B, "remaining_B")
            if self.remaining_B > self.B:
                raise ValueError("remaining_B must not exceed B")
            self.Kmax = None
        elif self.mode is ResourceMode.ROUNDS:
            if self.Kmax is None:
                raise ValueError("ROUNDS mode requires finite Kmax")
            self.Kmax = require_nonneg_int(self.Kmax, "Kmax")
            self.B = None
            self.remaining_B = None
        else:
            raise ValueError("resource mode must be BUDGET or ROUNDS, not both")


@dataclass(frozen=True)
class Event:
    index: int
    time: float
    kind: EventKind
    key: str
    req: str = "r"


@dataclass(frozen=True)
class TimedObligation:
    trigger: Event
    upper_bound: float
    upper_closed: bool = True
    pairing: PairingPolicy = PairingPolicy.UNIQUE_KEY
    concurrent_same_key: bool = False


@dataclass(frozen=True)
class InstanceOutcome:
    """Disposition plus the event that closed the instance, if any."""

    disposition: Disposition
    closer: Event | None = None


@dataclass
class PredictionResult:
    status: str  # OK / GAP
    reason: str | None = None
    classes_by_test: dict[str, tuple[set[str], ...]] = field(default_factory=dict)
    history_version_used: int = 0
    uncertainty_ref: str | None = None
    uncertainty_consumed: str | None = None


@dataclass
class Decision:
    kind: str  # ACTION / EXIT / SPEC-ERROR
    action_kind: str | None = None  # TEST / PREP / RECOVER
    action_id: str | None = None
    classes_used: tuple[set[str], ...] = ()
    reason: str | None = None


@dataclass
class SelectSnapshot:
    action_id: str
    action_kind: str
    q_used_at_select: str | None
    history_version: int
    classes_used: tuple[set[str], ...]
    uncertainty_ref: str | None = None


@dataclass
class ExecutionResult:
    attempt_id: str
    record: str
    effect: str  # NONE / CONFIRMED-NOT-SENT / UNKNOWN-EFFECT


@dataclass
class Outcome:
    effect: str = "NONE"
    kind: str | None = None
    action_id: str | None = None
    validity: str = "NONE"
    iz: set[str] | None = None
    summary_confirmed: bool = False
    post_summary: str | None = None
    prep_result_evaluated: bool = False
    target_confirmed: bool = False
    prep_err: bool = False
    declared_target: str | None = None
    evidence: str | None = None
    uncertainty_ref: str | None = None


@dataclass
class Gamma:
    current_summary: str | None
    q_status: str  # KNOWN / UNKNOWN
    retry_count: int = 0
    retry_cap: int = 3
    mode: str = "ROUNDS"  # BUDGET / ROUNDS
    c_min: int = 1
    remaining_B: int | None = None
    K_max: int = 10
    rounds: int = 0
    uncertainty_ref: str | None = None


@dataclass
class History:
    version: int = 0
    log: list[str] = field(default_factory=list)


@dataclass
class Resolution:
    control: str  # COMMIT / RETRY / STOP
    Gamma: Gamma
    eta: History
    outcome: Outcome
    reason: str | None = None


@dataclass
class UpdateResult:
    status: str  # OK / SPEC-ERROR
    eta: History
    H: set[str]
    Gamma: Gamma
    reason: str | None = None
