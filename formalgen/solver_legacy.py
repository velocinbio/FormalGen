"""Adapt FormalGen's existing Lean audit and CalculiX experiment runner."""

import hashlib
import json
import math
from pathlib import Path
import re
import shutil
import tempfile
from textwrap import indent

from .solver_evidence import Claim, Evidence


_LEAN_NAME = re.compile(r"[^\W\d][\w']*(?:\.[^\W\d][\w']*)*")
_BINDING = "formalgen_claim_binding"
_LEAN_LIMITS = (
    "The proof covers the supplied Lean proposition and its formal assumptions.",
    "The caller supplies the correspondence between the claim and the Lean proposition.",
)
_CALCULIX_LIMITS = (
    "The result is limited to the supplied model, decks, mesh sizes, and tolerances.",
    "Empirical validation requires physical observations.",
)


def lean(claim: Claim) -> Evidence:
    """Audit a trusted local Lean certificate against an explicit Lean proposition."""
    def evidence(status, **details):
        return Evidence("lean", claim.id, "proof", status, details, _LEAN_LIMITS)

    path, theorem, proposition = (
        claim.parameters.get(key)
        for key in ("lean_certificate", "lean_theorem", "lean_proposition")
    )
    if path is None and theorem is None and proposition is None:
        return evidence("skipped", reason="No Lean certificate binding supplied")
    if not all(isinstance(value, str) and value.strip() for value in (path, theorem, proposition)):
        return evidence("error", reason="Supply lean_certificate, lean_theorem, and lean_proposition strings")
    if Path(path).suffix != ".lean" or not _LEAN_NAME.fullmatch(theorem) or theorem == _BINDING:
        return evidence("error", reason="Supply a .lean file and an exact qualified theorem name")
    standalone = claim.parameters.get("lean_standalone", False)
    if not isinstance(standalone, bool):
        return evidence("error", reason="lean_standalone must be a boolean")
    executable = "lean" if standalone else "lake"
    if shutil.which(executable) is None:
        return evidence("unavailable", reason=f"{executable} and the Lean toolchain are required")

    from .lean_static import ALLOWED_AXIOMS
    from .verification import audit_certificate

    try:
        source = Path(path).read_bytes()
        binding = (
            f"\n\ntheorem {_BINDING} : (\n{indent(proposition, '  ')}\n) := by\n"
            f"  exact _root_.{theorem}\n"
        )
        with tempfile.TemporaryDirectory(prefix="formalgen-lean-") as directory:
            candidate = Path(directory) / "bound.lean"
            candidate.write_text(source.decode("utf-8") + binding, encoding="utf-8")
            audit = audit_certificate(candidate, directory, standalone=standalone)
    except FileNotFoundError as error:
        if error.filename == executable:
            return evidence("unavailable", reason=f"{executable} could not start")
        return evidence("error", reason="Lean certificate could not be read")
    except AssertionError:
        return evidence("inconclusive", reason="Lean audit rejected declarations or proof placeholders")
    except (OSError, ValueError) as error:
        return evidence("error", reason=f"Lean certificate audit failed ({type(error).__name__})")

    axioms = {name: audit["axioms"].get(name) for name in (theorem, _BINDING)}
    details = dict(
        theorem=theorem, proposition=proposition, axioms=axioms,
        certificate_sha256=hashlib.sha256(source).hexdigest(),
        audited_source_sha256=audit["source_sha256"], returncode=audit["returncode"],
    )
    if audit["passed"] and all(
        name in audit["theorems"] and dependencies is not None and set(dependencies) <= ALLOWED_AXIOMS
        for name, dependencies in axioms.items()
    ):
        return evidence("supported", **details)
    compiler_output = (audit["stdout"] + audit["stderr"]).lower()
    missing_dependencies = any(marker in compiler_output for marker in (
        "no default toolchain", "toolchain is not installed", "no such toolchain",
        "could not download", "failed to download", "unknown module prefix",
    )) or re.search(r"object file [^\n]+ of module [^\n]+ does not exist", compiler_output)
    if audit["returncode"] != 0 and missing_dependencies:
        return evidence("unavailable", **details, reason="Lean toolchain or an imported module is unavailable")
    return evidence("inconclusive", **details, reason="Lean did not establish the bound theorem")


def _finite_number(value):
    return type(value) in (int, float) and math.isfinite(value)


def calculix(claim: Claim) -> Evidence:
    """Run trusted, caller-supplied decks with a frozen CalculiX protocol."""
    def evidence(status, **details):
        return Evidence("calculix", claim.id, "physical_simulation", status, details, _CALCULIX_LIMITS)

    parameters = claim.parameters
    model, protocol, decks = (
        parameters.get(key) for key in ("calculix_model", "calculix_protocol", "calculix_decks")
    )
    if model is None and protocol is None and decks is None:
        return evidence("skipped", reason="No CalculiX experiment supplied")
    if not isinstance(model, dict) or not isinstance(protocol, dict) or not isinstance(decks, (tuple, list)):
        return evidence("error", reason="Supply calculix_model, calculix_protocol, and calculix_decks")
    if not decks or not all(isinstance(deck, str) and deck.strip() for deck in decks):
        return evidence("error", reason="Supply a nonempty CalculiX deck string for each mesh")
    ccx = parameters.get("calculix_ccx", "ccx")
    timeout = parameters.get("calculix_timeout_s", 60)

    from .testing import run

    try:
        if not isinstance(ccx, str) or not ccx or not _finite_number(timeout) or timeout <= 0:
            raise ValueError("Supply an executable name or path and a positive finite timeout")
        json.dumps((model, protocol), allow_nan=False)
        observations = protocol["observations"]
        if len({row["name"] for row in observations}) != len(observations):
            raise ValueError("Observation names must be distinct")
        for observation in observations:
            component = observation["component"]
            if (type(component) is not int or component not in (1, 2, 3)
                    or observation["variable"] not in ("RF", "U")
                    or observation["reduction"] not in ("mean", "sum")):
                raise ValueError("Supply a supported observation variable, component, and reduction")
            expected = observation["expected"]
            tolerances = [observation[key] for key in ("atol", "rtol", "mesh_atol", "mesh_rtol")]
            if (not _finite_number(expected)
                    or any(not _finite_number(value) or value < 0 for value in tolerances)
                    or not math.isfinite(tolerances[0] + tolerances[1] * abs(expected))):
                raise ValueError("Expected values and tolerance bounds must be finite")
        with tempfile.TemporaryDirectory(prefix="formalgen-calculix-") as directory:
            report = run(model, protocol, directory, decks=decks, ccx=ccx, timeout_s=timeout)
    except FileNotFoundError as error:
        if error.filename not in (None, ccx):
            return evidence("error", reason="CalculiX experiment artifact could not be read")
        return evidence("unavailable", reason="CalculiX executable could not be found")
    except (OSError, KeyError, TypeError, ValueError, OverflowError) as error:
        return evidence("error", reason=f"CalculiX experiment failed ({type(error).__name__})")

    status = {
        "passed": "supported", "numerical_mismatch": "inconclusive", "unsupported": "inconclusive",
    }.get(report["status"], "error")
    runs = report["attempts"][-1]["runs"] if report["attempts"] else []
    if status == "supported" and any(
        not math.isfinite(row["mesh_atol"] + row["mesh_rtol"] * abs(runs[-1]["values"][row["name"]]))
        for row in observations
    ):
        return evidence("error", reason="CalculiX mesh tolerance overflowed")
    details = {key: report[key] for key in (
        "model_sha256", "protocol_sha256", "solver", "solver_sha256", "scope",
    )}
    details.update(simulation_status=report["status"], runs=runs, mesh_checks=report.get("mesh_checks", {}),
                   formal_acceptance=False, physical_validation=False)
    try:
        json.dumps(details, allow_nan=False)
    except (TypeError, ValueError, OverflowError):
        return evidence("error", reason="CalculiX returned results that cannot be recorded as finite JSON")
    return evidence(status, **details)
