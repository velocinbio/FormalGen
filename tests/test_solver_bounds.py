import json
import unittest
from fractions import Fraction
from importlib.util import find_spec
from unittest.mock import patch

from formalgen.solver_bounds import interval, z3
from formalgen.solver_evidence import Claim


def comparison(op, rhs, **coefficients):
    return {"coefficients": coefficients, "op": op, "rhs": rhs}


def constraint(sort, assumptions, target):
    return Claim("constraint", "A bound follows from the given assumptions.", parameters={
        "variables": {"x": sort}, "assumptions": assumptions, "target": target,
    })


def bounded(box, expression, target):
    return Claim("bound", "The expression lies within the target.", parameters={
        "box": box, "expression": expression, "target": target,
    })


class BindingTests(unittest.TestCase):
    def test_empty_bindings_are_skipped(self):
        claim = Claim("unbound", "A statement without an arithmetic binding.")
        self.assertEqual(z3(claim).status, "skipped")
        self.assertEqual(interval(claim).status, "skipped")

    def test_malformed_z3_input_does_not_load_backend(self):
        for target in (
            comparison("<=", 1, undeclared=1),
            comparison("<=", 1.0, x=1),
            comparison("or", 1, x=1),
        ):
            with self.subTest(target=target), patch("formalgen.solver_bounds.import_module") as load:
                result = z3(constraint("real", [], target))
                self.assertEqual(result.status, "error")
                load.assert_not_called()

    def test_missing_z3_is_unavailable(self):
        claim = constraint("real", [], comparison("<=", 1, x=1))
        with patch("formalgen.solver_bounds.import_module", side_effect=ModuleNotFoundError):
            result = z3(claim)
        self.assertEqual((result.solver, result.kind, result.status),
                         ("z3", "constraint", "unavailable"))
        self.assertEqual(result.details, {"dependency": "z3-solver"})


@unittest.skipUnless(find_spec("z3"), "requires the real z3-solver backend")
class Z3Tests(unittest.TestCase):
    def test_integrality_and_exact_fraction_target(self):
        result = z3(constraint("int", [comparison(">=", "1/2", x=1)],
                               comparison(">=", 1, x=1)))
        self.assertEqual(result.status, "supported")
        self.assertEqual(result.details, {"assumptions": "sat", "negated_target": "unsat"})

    def test_real_counterexample_satisfies_assumptions_and_violates_target(self):
        result = z3(constraint("real", [comparison(">=", "1/2", x=1)],
                               comparison(">=", 1, x=1)))
        self.assertEqual(result.status, "counterexample")
        x = Fraction(result.counterexample["assignments"]["x"])
        self.assertLessEqual(Fraction(1, 2), x)
        self.assertLess(x, 1)
        json.dumps(result.counterexample, allow_nan=False)

    def test_inconsistent_assumptions_are_inconclusive(self):
        assumptions = [comparison(">=", 1, x=1), comparison("<", 1, x=1)]
        result = z3(constraint("real", assumptions, comparison("==", 1, x=1)))
        self.assertEqual(result.status, "inconclusive")
        self.assertEqual(result.details["assumptions"], "unsat")
        self.assertIsNone(result.counterexample)

    def test_unknown_check_is_inconclusive(self):
        import z3 as backend

        claim = constraint("real", [], comparison("<=", 1, x=1))
        # Force the negated-target verdict because a real timeout is nondeterministic.
        with patch.object(backend.Solver, "check", side_effect=[backend.sat, backend.unknown]), \
                patch.object(backend.Solver, "reason_unknown", return_value="test timeout"):
            result = z3(claim)
        self.assertEqual(result.status, "inconclusive")
        self.assertEqual(result.details["negated_target"], "unknown")
        self.assertEqual(result.details["reason"], "test timeout")
        self.assertIsNone(result.counterexample)


class IntervalTests(unittest.TestCase):
    def test_decimal_arithmetic_and_closed_endpoints_are_exact(self):
        result = interval(bounded({"x": ["0.1", "0.1"]}, ["+", "x", "0.2"], ["0.3", "0.3"]))
        self.assertEqual((result.solver, result.kind, result.status), ("interval", "bound", "supported"))
        self.assertEqual(result.details["enclosure"], ["3/10", "3/10"])

    def test_multiplication_accounts_for_all_endpoint_signs(self):
        result = interval(bounded({"x": [-2, 3], "y": [-4, -1]}, ["*", "x", "y"], [-12, 8]))
        self.assertEqual(result.status, "supported")
        self.assertEqual(result.details["enclosure"], ["-12", "8"])

    def test_counterexample_contains_an_exact_evaluated_point(self):
        result = interval(bounded({"x": ["-1/2", "1/2"]}, ["-", 0, "x"], ["-1/2", 0]))
        self.assertEqual(result.status, "counterexample")
        self.assertEqual(result.counterexample, {"assignments": {"x": "-1/2"}, "value": "1/2"})
        json.dumps(result.counterexample, allow_nan=False)

    def test_overestimation_without_a_witness_is_inconclusive(self):
        result = interval(bounded({"x": [-1, 1]}, ["*", "x", "x"], [0, 1]))
        self.assertEqual(result.status, "inconclusive")
        self.assertEqual(result.details["enclosure"], ["-1", "1"])
        self.assertIsNone(result.counterexample)

    def test_invalid_boxes_and_expressions_are_rejected(self):
        for claim in (
            bounded({"x": [1, 0]}, "x", [0, 1]),
            bounded({"x": [0, 1]}, ["/", "x", 2], [0, 1]),
            bounded({"x": [0, 1]}, ["+", "x", "1/0"], [0, 1]),
            bounded({"x": [0, 1]}, "unknown", [0, 1]),
            bounded({"x": [0, 1]}, False, [0, 1]),
        ):
            with self.subTest(parameters=claim.parameters):
                self.assertEqual(interval(claim).status, "error")
