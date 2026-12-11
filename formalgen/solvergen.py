"""Evaluate explicit claims with SolverGen's registered evidence backends."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from importlib import import_module
import json
from pathlib import Path
import sys

from .solver_evidence import Claim, Evidence, QUESTIONS, STATUSES


BACKENDS = {
    "lean": ("solver_legacy", "proof"),
    "calculix": ("solver_legacy", "physical_simulation"),
    "z3": ("solver_bounds", "constraint"),
    "interval": ("solver_bounds", "bound"),
    "scipy": ("solver_numeric", "simulation"),
    "pymc": ("solver_numeric", "uncertainty"),
}


@dataclass(frozen=True)
class Stage:
    solvers: tuple[str, ...]
    requires_support: tuple[str, ...] = ()


def _validate_plan(claim, stages):
    if not isinstance(claim.id, str) or not claim.id.strip():
        raise ValueError("Claim id must be nonempty text")
    if not isinstance(claim.statement, str) or not claim.statement.strip():
        raise ValueError("Claim statement must be nonempty text")
    if claim.question not in QUESTIONS:
        raise ValueError(f"Unknown claim question {claim.question!r}")
    if not all(isinstance(item, str) for item in claim.assumptions):
        raise ValueError("Assumptions must be text")
    if not all(isinstance(item, dict) for item in (claim.domain, claim.units, claim.parameters)):
        raise ValueError("Domain, units, and parameters must be objects")
    if not stages:
        raise ValueError("Each claim needs at least one solver stage")
    previous = set()
    for stage in stages:
        if not stage.solvers or len(set(stage.solvers)) != len(stage.solvers):
            raise ValueError("A stage needs unique solver names")
        for solver in stage.solvers:
            if solver not in BACKENDS:
                raise ValueError(f"Unknown solver {solver!r}")
            if solver in previous or not isinstance(claim.parameters.get(solver), dict):
                raise ValueError(f"{solver} needs a unique stage and an object of parameters")
        if not set(stage.requires_support) <= previous:
            raise ValueError("Stage prerequisites must refer to an earlier stage")
        previous.update(stage.solvers)


def _evaluate_backend(name, claim):
    module, kind = BACKENDS[name]
    try:
        backend = getattr(import_module(f".{module}", __package__), name)
        binding = replace(deepcopy(claim), parameters=deepcopy(claim.parameters[name]))
        evidence = backend(binding)
        if (
            not isinstance(evidence, Evidence)
            or (evidence.solver, evidence.claim_id, evidence.kind) != (name, claim.id, kind)
            or evidence.status not in STATUSES
            or not isinstance(evidence.details, dict)
        ):
            raise ValueError("Backend returned evidence outside its contract")
        json.dumps(asdict(evidence), allow_nan=False)
        return evidence
    except Exception as error:
        return Evidence(name, claim.id, kind, "error", {"error": str(error)})


def evaluate(claim, stages):
    """Run fixed stages and return an evidence profile without a global verdict."""
    stages = tuple(stages)
    _validate_plan(claim, stages)
    evidence = {}
    with ThreadPoolExecutor(max_workers=len(BACKENDS)) as executor:
        for stage in stages:
            unmet = [name for name in stage.requires_support if evidence[name].status != "supported"]
            if unmet:
                for name in stage.solvers:
                    evidence[name] = Evidence(
                        name, claim.id, BACKENDS[name][1], "skipped", {"requires_support": unmet},
                    )
                continue
            jobs = {name: executor.submit(_evaluate_backend, name, claim) for name in stage.solvers}
            evidence.update((name, job.result()) for name, job in jobs.items())
    return {
        "claim": {name: value for name, value in asdict(claim).items() if name != "parameters"},
        "evidence": [asdict(item) for item in evidence.values()],
    }


def _text_list(value, field):
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{field} must be an array of strings")
    return tuple(value)


def evaluate_plan(document, *, base=None):
    if not isinstance(document, dict) or not isinstance(document.get("claims"), list):
        raise ValueError("A plan needs a claims array")
    profiles = {question: [] for question in QUESTIONS}
    claims = {}
    for spec in document["claims"]:
        if not isinstance(spec, dict) or not isinstance(spec.get("stages"), list):
            raise ValueError("Each claim needs an object with a stages array")
        stages = []
        for item in spec["stages"]:
            if not isinstance(item, dict):
                raise ValueError("Each stage must be an object")
            stages.append(Stage(
                _text_list(item.get("solvers"), "solvers"),
                _text_list(item.get("requires_support", []), "requires_support"),
            ))
        fields = {name: deepcopy(value) for name, value in spec.items() if name != "stages"}
        fields["assumptions"] = _text_list(spec.get("assumptions", []), "assumptions")
        if base is not None and isinstance(fields.get("parameters"), dict):
            parameters = fields["parameters"].get("lean")
            if isinstance(parameters, dict) and isinstance(parameters.get("lean_certificate"), str):
                parameters["lean_certificate"] = str(base / parameters["lean_certificate"])
        claim = Claim(**fields)
        _validate_plan(claim, stages)
        if claim.id in claims:
            raise ValueError(f"Duplicate claim id {claim.id!r}")
        claims[claim.id] = (claim, stages)
    for claim, stages in claims.values():
        profiles[claim.question].append(evaluate(claim, stages))
    return {"profiles": profiles}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    args = parser.parse_args(argv)
    try:
        plan = args.plan.resolve()
        result = evaluate_plan(json.loads(plan.read_text()), base=plan.parent)
    except (OSError, ValueError, TypeError) as error:
        parser.exit(2, f"{parser.prog}: {error}\n")
    json.dump(result, sys.stdout, indent=2, allow_nan=False)
    print()


if __name__ == "__main__":
    main()
