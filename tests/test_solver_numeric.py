import json
import math
import unittest
from dataclasses import asdict
from importlib.util import find_spec
from unittest.mock import patch

from formalgen.solver_evidence import Claim
from formalgen.solver_numeric import pymc, scipy


_EXPECTED = 0.1 * math.cos(0.5)


def _claim(**overrides):
    parameters = {
        "mass_kg": 1,
        "spring_constant_n_per_m": 4,
        "time_s": 0.25,
        "initial_displacement_m": 0.1,
        "initial_displacement_sd_m": 0.001,
        "expected_displacement_m": _EXPECTED,
        "absolute_tolerance_m": 0.01,
    }
    return Claim("spring", "Displacement lies within the specified window.", parameters=parameters | overrides)


class NumericAdapterTest(unittest.TestCase):
    def test_bad_parameters_are_rejected_before_backend_import(self):
        with patch("formalgen.solver_numeric.import_module") as importer:
            for adapter in (scipy, pymc):
                for overrides in (
                    {"mass_kg": 0},
                    {"spring_constant_n_per_m": True},
                    {"time_s": float("nan")},
                    {"time_s": 51},
                    {"initial_displacement_m": 10**400},
                    {"expected_displacement_m": float("inf")},
                    {"absolute_tolerance_m": 0},
                ):
                    with self.subTest(adapter=adapter.__name__, **overrides):
                        evidence = adapter(_claim(**overrides))
                        self.assertEqual(evidence.status, "error")
                        self.assertIn("reason", evidence.details)
            self.assertEqual(pymc(_claim(initial_displacement_sd_m=0)).status, "error")
            self.assertEqual(scipy(Claim("missing", "Missing parameters.")).status, "error")
            self.assertEqual(pymc(Claim("bad", "Invalid parameters.", parameters=None)).status, "error")
            importer.assert_not_called()

    def test_missing_backends_are_unavailable(self):
        with patch("formalgen.solver_numeric.import_module", side_effect=ModuleNotFoundError("optional solver")):
            self.assertEqual(scipy(_claim()).status, "unavailable")
            self.assertEqual(pymc(_claim()).status, "unavailable")

    @unittest.skipUnless(find_spec("scipy"), "optional SciPy backend is absent")
    def test_scipy_checks_one_model_trajectory(self):
        evidence = scipy(_claim(absolute_tolerance_m=1e-4))
        self.assertEqual((evidence.claim_id, evidence.kind, evidence.status), ("spring", "simulation", "supported"))
        self.assertAlmostEqual(evidence.details["estimated_displacement_m"], _EXPECTED, places=10)
        self.assertTrue(evidence.details["within_tolerance"])
        self.assertTrue(evidence.limitations)
        json.dumps(asdict(evidence), allow_nan=False)

        mismatch = scipy(_claim(expected_displacement_m=0.1, absolute_tolerance_m=1e-4))
        self.assertEqual(mismatch.status, "inconclusive")
        self.assertFalse(mismatch.details["within_tolerance"])
        self.assertIsNone(mismatch.counterexample)

    @unittest.skipUnless(find_spec("scipy"), "optional SciPy backend is absent")
    def test_scipy_resolves_zero_time_and_abstains_near_boundary(self):
        initial = scipy(_claim(time_s=0, expected_displacement_m=0.1))
        self.assertEqual(initial.status, "supported")
        self.assertEqual(initial.details["estimated_displacement_m"], 0.1)

        narrow = scipy(_claim(absolute_tolerance_m=1e-12))
        self.assertEqual(narrow.status, "inconclusive")
        self.assertGreater(narrow.details["decision_margin_m"], narrow.details["absolute_tolerance_m"])

    @unittest.skipUnless(find_spec("pymc"), "optional PyMC backend is absent")
    def test_pymc_prior_interval_must_fit_inside_the_window(self):
        evidence = pymc(_claim())
        self.assertEqual((evidence.claim_id, evidence.kind, evidence.status), ("spring", "uncertainty", "supported"))
        self.assertAlmostEqual(evidence.details["prior_predictive_mean_displacement_m"], _EXPECTED, delta=0.0001)
        lower, upper = evidence.details["prior_predictive_interval_m"]
        expected_half_width = 1.96 * 0.001 * math.cos(0.5)
        self.assertAlmostEqual(lower, _EXPECTED - expected_half_width, delta=0.00015)
        self.assertAlmostEqual(upper, _EXPECTED + expected_half_width, delta=0.00015)
        self.assertTrue(evidence.limitations)
        json.dumps(asdict(evidence), allow_nan=False)

        narrower = pymc(_claim(absolute_tolerance_m=0.0005))
        self.assertEqual(narrower.status, "inconclusive")
        self.assertFalse(narrower.details["interval_within_tolerance"])
        self.assertEqual(narrower.details["prior_predictive_interval_m"], [lower, upper])
