"""Check explicit arithmetic bindings for claims with Z3 or exact intervals."""

from collections.abc import Mapping
from fractions import Fraction
from importlib import import_module
from operator import eq, ge, gt, le, lt, ne
import re

from .solver_evidence import Claim, Evidence


_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+|/[0-9]+)?|\.[0-9]+)")
_COMPARISONS = {"<": lt, "<=": le, "==": eq, "!=": ne, ">=": ge, ">": gt}
_Z3_LIMITATIONS = ("Checks only the explicitly bound arithmetic, assumptions, and sorts.",)
_INTERVAL_LIMITATIONS = ("Checks only the bound expression and closed box.",)


def _rational(value):
    # Bound the size of exact arithmetic and serialized witnesses.
    if type(value) is int and value.bit_length() <= 210:
        return Fraction(value)
    if isinstance(value, str) and len(value) <= 64 and _NUMBER.fullmatch(value):
        try:
            return Fraction(value)
        except ZeroDivisionError:
            pass
    raise ValueError("Expected an exact integer, decimal string, or fraction string.")


def _fields(value, *names):
    if not isinstance(value, Mapping) or value.keys() != set(names):
        raise ValueError(f"Expected fields {', '.join(names)}.")
    return (value[name] for name in names)


def _variables(value):
    if not isinstance(value, Mapping) or any(
        not isinstance(name, str) or not _NAME.fullmatch(name) for name in value
    ):
        raise ValueError("Expected a mapping keyed by ASCII identifiers.")
    return value.items()


def _comparison(value, variables):
    coefficients, op, rhs = _fields(value, "coefficients", "op", "rhs")
    if not isinstance(op, str) or op not in _COMPARISONS:
        raise ValueError("Unsupported comparison operator.")
    terms = {}
    for name, coefficient in _variables(coefficients):
        if name not in variables:
            raise ValueError(f"Undeclared variable {name}.")
        terms[name] = _rational(coefficient)
    return terms, _COMPARISONS[op], _rational(rhs)


def z3(claim: Claim) -> Evidence:
    """Check whether an affine comparison follows from affine assumptions.

    Parameters contain a variables mapping of names to 'int' or 'real', a
    list of assumptions, and a target. Each comparison has a coefficients
    mapping, an op from <, <=, ==, !=, >=, >, and an exact rational rhs.
    """
    if not claim.parameters:
        return Evidence("z3", claim.id, "constraint", "skipped", {"reason": "No Z3 binding."})
    try:
        declarations, assumptions, target = _fields(
            claim.parameters, "variables", "assumptions", "target"
        )
        variables = dict(_variables(declarations))
        if any(sort not in ("int", "real") for sort in variables.values()):
            raise ValueError("Each variable sort must be int or real.")
        if not isinstance(assumptions, (list, tuple)):
            raise ValueError("Expected a list of assumptions.")
        assumptions = [_comparison(term, variables) for term in assumptions]
        target = _comparison(target, variables)
    except ValueError as exc:
        return Evidence("z3", claim.id, "constraint", "error", {"reason": str(exc)})
    try:
        backend = import_module("z3")
    except Exception:
        # The Python package also loads a native library during import.
        return Evidence(
            "z3", claim.id, "constraint", "unavailable", {"dependency": "z3-solver"}
        )

    context = backend.Context()
    symbols = {
        name: (backend.Int if sort == "int" else backend.Real)(name, ctx=context)
        for name, sort in variables.items()
    }

    def translate(comparison):
        coefficients, compare, rhs = comparison
        lhs = sum(
            (
                backend.RealVal(str(value), ctx=context) * symbols[name]
                for name, value in coefficients.items()
            ),
            backend.RealVal(0, ctx=context),
        )
        return compare(lhs, backend.RealVal(str(rhs), ctx=context))

    solver = backend.Solver(ctx=context)
    solver.set(timeout=2000)
    solver.add(*(translate(term) for term in assumptions))
    assumption_check = solver.check()
    details = {"assumptions": str(assumption_check)}
    if assumption_check != backend.sat:
        details["reason"] = (
            "Assumptions are inconsistent."
            if assumption_check == backend.unsat else solver.reason_unknown()
        )
        return Evidence("z3", claim.id, "constraint", "inconclusive", details, _Z3_LIMITATIONS)

    solver.add(backend.Not(translate(target)))
    target_check = solver.check()
    details["negated_target"] = str(target_check)
    if target_check == backend.unsat:
        return Evidence("z3", claim.id, "constraint", "supported", details, _Z3_LIMITATIONS)
    if target_check == backend.sat:
        model = solver.model()
        assignments = {
            name: str(model.eval(symbol, model_completion=True))
            for name, symbol in symbols.items()
        }
        return Evidence(
            "z3", claim.id, "constraint", "counterexample", details, _Z3_LIMITATIONS,
            counterexample={"assignments": assignments},
        )
    details["reason"] = solver.reason_unknown()
    return Evidence("z3", claim.id, "constraint", "inconclusive", details, _Z3_LIMITATIONS)


def _closed_interval(value):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ValueError("Expected a pair of interval endpoints.")
    lower, upper = map(_rational, value)
    if lower > upper:
        raise ValueError("Interval lower endpoint exceeds its upper endpoint.")
    return lower, upper


def _enclose(expression, box):
    remaining = iter(range(63))

    def evaluate(node):
        if next(remaining, None) is None:
            raise ValueError("Interval expressions may have at most 63 nodes.")
        if isinstance(node, str) and _NAME.fullmatch(node):
            if node not in box:
                raise ValueError(f"Undeclared variable {node}.")
            return box[node]
        if not isinstance(node, (list, tuple)):
            value = _rational(node)
            return value, value
        if len(node) != 3 or node[0] not in ("+", "-", "*"):
            raise ValueError("Expected an expression with binary +, -, or *.")
        op, lhs, rhs = node
        a, b = evaluate(lhs)
        c, d = evaluate(rhs)
        if op == "+":
            return a + c, b + d
        if op == "-":
            return a - d, b - c
        products = (a * c, a * d, b * c, b * d)
        return min(products), max(products)

    return evaluate(expression)


def interval(claim: Claim) -> Evidence:
    """Enclose a rational expression over a closed box with exact endpoints.

    Parameters contain a box mapping names to endpoint pairs, an expression,
    and a target endpoint pair. An expression node is a declared name, an
    integer or decimal/fraction string, or a binary [op, lhs, rhs] list with
    op from +, -, *. Expressions contain at most 63 nodes.
    """
    if not claim.parameters:
        return Evidence(
            "interval", claim.id, "bound", "skipped", {"reason": "No interval binding."}
        )
    try:
        raw_box, expression, target = _fields(claim.parameters, "box", "expression", "target")
        box = {name: _closed_interval(bounds) for name, bounds in _variables(raw_box)}
        lower, upper = _closed_interval(target)
        start, end = _enclose(expression, box)
    except ValueError as exc:
        return Evidence("interval", claim.id, "bound", "error", {"reason": str(exc)})

    details = {"enclosure": [str(start), str(end)], "target": [str(lower), str(upper)]}
    if lower <= start <= end <= upper:
        return Evidence("interval", claim.id, "bound", "supported", details, _INTERVAL_LIMITATIONS)

    # Overestimation from repeated variables is possible. Only a concrete
    # value at a feasible point can establish a counterexample.
    for direction in (0, 1, None):
        point = {
            name: (lo + hi) / 2 if direction is None else (lo, hi)[direction]
            for name, (lo, hi) in box.items()
        }
        value, _ = _enclose(expression, {name: (x, x) for name, x in point.items()})
        if value < lower or value > upper:
            return Evidence(
                "interval", claim.id, "bound", "counterexample", details, _INTERVAL_LIMITATIONS,
                counterexample={
                    "assignments": {name: str(x) for name, x in point.items()},
                    "value": str(value),
                },
            )
    details["reason"] = "The enclosure extends outside the target without a verified witness."
    return Evidence("interval", claim.id, "bound", "inconclusive", details, _INTERVAL_LIMITATIONS)
