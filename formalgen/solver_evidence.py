"""The evidence contract shared by SolverGen's independent backends."""

from dataclasses import dataclass, field


QUESTIONS = (
    "logical_possibility",
    "mathematical_possibility",
    "physical_feasibility",
    "practical_feasibility",
    "empirical_validity",
)

STATUSES = ("supported", "counterexample", "inconclusive", "unavailable", "error", "skipped")


@dataclass(frozen=True)
class Claim:
    id: str
    statement: str
    assumptions: tuple[str, ...] = ()
    domain: dict = field(default_factory=dict)
    units: dict = field(default_factory=dict)
    parameters: dict = field(default_factory=dict)
    question: str = "mathematical_possibility"


@dataclass(frozen=True)
class Evidence:
    solver: str
    claim_id: str
    kind: str
    status: str
    details: dict
    limitations: tuple[str, ...] = ()
    counterexample: dict | None = None
