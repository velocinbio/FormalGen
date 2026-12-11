import json
from pathlib import Path
import shutil
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

from formalgen.composition import digest
from formalgen.solver_evidence import Claim
from formalgen.solver_legacy import calculix, lean


_LEAN_SOURCE = "namespace Fixture\ntheorem checked : True := True.intro\nend Fixture\n"


def _lean_claim(directory, source=_LEAN_SOURCE, *, theorem="Fixture.checked", proposition="True"):
    certificate = directory / "fixture.lean"
    certificate.write_text(source)
    return Claim("claim", proposition, parameters={
        "lean_certificate": str(certificate), "lean_theorem": theorem, "lean_proposition": proposition,
    })


def _tension_deck(elements):
    corners = [(0, 0), (1, 0), (1, 1), (0, 1)]
    nodes = [(x, y, level / elements) for level in range(elements + 1) for x, y in corners]
    top = range(4 * elements + 1, 4 * elements + 5)
    return "\n".join([
        "*HEADING", "Elastic axial tension", "*NODE",
        *(f"{i},{x},{y},{z}" for i, (x, y, z) in enumerate(nodes, 1)),
        "*ELEMENT, TYPE=C3D8, ELSET=SOLIDS",
        *(",".join(map(str, [i + 1, *range(4 * i + 1, 4 * i + 9)])) for i in range(elements)),
        "*NSET, NSET=BOTTOM", "1,2,3,4",
        "*NSET, NSET=TOP", ",".join(map(str, top)),
        "*MATERIAL, NAME=ELASTIC", "*ELASTIC", "100.,0.",
        "*SOLID SECTION, ELSET=SOLIDS, MATERIAL=ELASTIC",
        "*BOUNDARY", "BOTTOM,1,3", "*STEP", "*STATIC", "1.,1.", "*CLOAD",
        *(f"{node},3,0.25" for node in top),
        "*NODE PRINT, NSET=TOP, GLOBAL=YES", "U", "*END STEP", "",
    ])


def _calculix_claim(expected=0.01):
    model = {"length": 1.0, "area": 1.0, "axial_force": 1.0, "youngs_modulus": 100.0, "poisson_ratio": 0.0}
    protocol = {
        "model_sha256": digest(model),
        "scope": "Unit cube under uniform axial traction",
        "assumptions": ["Linear elasticity", "Zero Poisson ratio"],
        "meshes": [{"element": "C3D8", "elements": elements} for elements in (1, 2)],
        "observations": [{
            "name": "extension", "set": "TOP", "variable": "U", "component": 3, "reduction": "mean",
            "expected": expected, "atol": 1e-8, "rtol": 1e-5, "mesh_atol": 1e-8, "mesh_rtol": 1e-5,
        }],
    }
    return Claim("claim", "The model predicts 0.01 units of axial extension.", parameters={
        "calculix_model": model, "calculix_protocol": protocol,
        "calculix_decks": [_tension_deck(elements) for elements in (1, 2)],
    })


class LegacySolverTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def test_unbound_claims_skip_both_backends(self):
        claim = Claim("claim", "A claim with no solver inputs")
        for adapter in (lean, calculix):
            with self.subTest(adapter=adapter.__name__):
                self.assertEqual(adapter(claim).status, "skipped")

    def test_bound_claims_report_missing_backends(self):
        with patch("shutil.which", return_value=None):
            self.assertEqual(lean(_lean_claim(self.directory)).status, "unavailable")
            self.assertEqual(calculix(_calculix_claim()).status, "unavailable")

    def test_fake_lean_process_requires_named_theorem_receipt(self):
        def fake_lean(command, **_):
            source = Path(command[-1]).read_text()
            self.assertIn("exact _root_.Fixture.checked", source)
            self.assertIn("#print axioms Fixture.checked", source)
            binding = "'formalgen_claim_binding' does not depend on any axioms"
            target = "'Fixture.checked' does not depend on any axioms"
            return CompletedProcess(command, 0, target + "\n" + binding, "")

        with patch("shutil.which", return_value="/test/lake"), patch("subprocess.run", side_effect=fake_lean):
            result = lean(_lean_claim(self.directory))
        self.assertEqual(result.status, "supported", result.details)
        self.assertEqual(result.details["axioms"]["Fixture.checked"], [])
        self.assertEqual(result.details["certificate_sha256"], digest(_LEAN_SOURCE))

    def test_fake_lean_process_rejects_transitive_axiom(self):
        stdout = "\n".join(
            f"'{name}' depends on axioms: [exampleAxiom]"
            for name in ("Fixture.checked", "formalgen_claim_binding")
        )
        with patch("shutil.which", return_value="/test/lake"), patch(
            "subprocess.run", return_value=CompletedProcess([], 0, stdout, "")
        ):
            result = lean(_lean_claim(self.directory))
        self.assertEqual(result.status, "inconclusive")
        self.assertEqual(result.details["axioms"]["Fixture.checked"], ["exampleAxiom"])

    def test_lean_rejects_admitted_or_axiomatized_source(self):
        for source in ("theorem bad : False := by sorry\n", "axiom bad : False\n"):
            with self.subTest(source=source), patch("shutil.which", return_value="/test/lake"), patch(
                "subprocess.run"
            ) as process:
                result = lean(_lean_claim(self.directory, source, theorem="bad", proposition="False"))
                process.assert_not_called()
                self.assertEqual(result.status, "inconclusive")

    @unittest.skipUnless(shutil.which("lake"), "Lean Lake is unavailable")
    def test_real_lean_kernel_checks_bound_type_and_target(self):
        project = self.directory / "lean"
        project.mkdir()
        (project / "lakefile.lean").write_text("import Lake\nopen Lake DSL\npackage fixture\n")
        with patch("formalgen.verification.ROOT", self.directory):
            proved = lean(_lean_claim(self.directory))
            different_proposition = lean(_lean_claim(self.directory, proposition="False"))
            different_theorem = lean(_lean_claim(self.directory, theorem="True.intro"))
        self.assertEqual(proved.status, "supported", proved.details)
        self.assertEqual(different_proposition.status, "inconclusive", different_proposition.details)
        self.assertEqual(different_theorem.status, "inconclusive", different_theorem.details)

    def test_fake_calculix_process_reports_only_simulation_evidence(self):
        executable = self.directory / "ccx"
        executable.write_bytes(b"fixture executable for provenance hash")

        def fake_ccx(command, **kwargs):
            if command[-1] == "-v":
                return CompletedProcess(command, 0, "CalculiX test double", "")
            folder = kwargs["cwd"]
            self.assertTrue((folder / "model.inp").is_file())
            (folder / "model.dat").write_text(
                "displacements (vx,vy,vz) for set TOP and time  1.0000000E+00\n"
                "5 0.0 0.0 0.01\n"
            )
            return CompletedProcess(command, 0, "Job finished", "")

        with patch("shutil.which", return_value=str(executable)), patch("subprocess.run", side_effect=fake_ccx):
            result = calculix(_calculix_claim())
            mismatch = calculix(_calculix_claim(expected=0.02))
        self.assertEqual(result.status, "supported", result.details)
        self.assertEqual(result.kind, "physical_simulation")
        self.assertEqual(result.details["mesh_checks"], {"extension": True})
        self.assertFalse(result.details["formal_acceptance"])
        self.assertFalse(result.details["physical_validation"])
        self.assertEqual(mismatch.status, "inconclusive")
        self.assertIsNone(mismatch.counterexample)
        json.dumps(result.details, allow_nan=False)

    def test_calculix_rejects_node_identifier_as_observation(self):
        claim = _calculix_claim()
        claim.parameters["calculix_protocol"]["observations"][0]["component"] = 0
        with patch("subprocess.run") as process:
            self.assertEqual(calculix(claim).status, "error")
            process.assert_not_called()

    @unittest.skipUnless(shutil.which("ccx"), "CalculiX ccx is unavailable")
    def test_real_calculix_axial_tension(self):
        result = calculix(_calculix_claim())
        self.assertEqual(result.status, "supported", result.details)
        self.assertTrue(result.details["mesh_checks"]["extension"])
        for run in result.details["runs"]:
            self.assertAlmostEqual(run["values"]["extension"], 0.01)


if __name__ == "__main__":
    unittest.main()
