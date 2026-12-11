import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from formalgen.solver_evidence import Claim, Evidence, QUESTIONS
from formalgen.solvergen import Stage, evaluate, evaluate_plan


class SolverPlanTests(unittest.TestCase):
    def test_preserves_counterexamples_and_skips_failed_prerequisites(self):
        bounds = SimpleNamespace(
            z3=lambda claim: Evidence("z3", claim.id, "constraint", "counterexample", {},
                                     counterexample={"x": 5}),
            interval=lambda claim: Evidence("interval", claim.id, "bound", "inconclusive", {}),
        )
        claim = Claim("demo", "An inequality", parameters={"z3": {}, "interval": {}, "lean": {}})
        with patch("formalgen.solvergen.import_module", return_value=bounds) as load:
            result = evaluate(claim, (Stage(("z3", "interval")), Stage(("lean",), ("z3",))))
        self.assertEqual([item["status"] for item in result["evidence"]],
                         ["counterexample", "inconclusive", "skipped"])
        self.assertEqual(result["evidence"][0]["counterexample"], {"x": 5})
        self.assertEqual(result["evidence"][2]["details"], {"requires_support": ["z3"]})
        self.assertEqual(load.call_count, 2)

    def test_rejects_bad_prerequisites_before_loading_backends(self):
        claim = Claim("early", "Run Lean after Z3", parameters={"lean": {}})
        with patch("formalgen.solvergen.import_module") as load:
            with self.assertRaisesRegex(ValueError, "earlier stage"):
                evaluate(claim, (Stage(("lean",), ("z3",)),))
        load.assert_not_called()

    def test_example_produces_a_json_evidence_profile(self):
        path = Path(__file__).parents[1] / "examples/solvergen/spring.json"
        profiles = evaluate_plan(json.loads(path.read_text()), base=path.parent)["profiles"]
        self.assertEqual(tuple(profiles), QUESTIONS)
        self.assertEqual(profiles["empirical_validity"], [])
        intervals = profiles["mathematical_possibility"][0]["evidence"]
        self.assertEqual(intervals[1]["status"], "supported")
        self.assertEqual(profiles["physical_feasibility"][0]["evidence"][0]["kind"], "simulation")
        json.dumps(profiles, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
