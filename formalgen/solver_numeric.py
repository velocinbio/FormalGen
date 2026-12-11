"""Numerical evidence for an ideal undamped spring released from rest."""

import math
from collections.abc import Mapping
from importlib import import_module
from statistics import mean, quantiles

from .solver_evidence import Claim, Evidence


_SCIPY_LIMITATIONS = (
    "The calculation evaluates an ideal undamped spring at one parameter point.",
    "A theorem or comparison with measured data requires separate evidence.",
)
_PYMC_LIMITATIONS = (
    "The finite-sample interval is a prior prediction under the ideal undamped spring model.",
    "The prediction uses the stated Normal prior for initial displacement. Empirical validation requires observed data.",
)
_RTOL = 1e-11
_ATOL = 1e-13
_DRAWS = 4096
_SEED = 2027


def _number(parameters, key, lower, upper=1e6):
    value = parameters.get(key)
    if type(value) not in (int, float) or not lower <= value <= upper:
        raise ValueError(f"{key} must be a finite number in [{lower:g}, {upper:g}]")
    return float(value)


def _inputs(parameters):
    if not isinstance(parameters, Mapping):
        raise ValueError("parameters must be a mapping")
    mass = _number(parameters, "mass_kg", 1e-6)
    stiffness = _number(parameters, "spring_constant_n_per_m", 1e-6)
    time = _number(parameters, "time_s", 0)
    initial = _number(parameters, "initial_displacement_m", -1e6)
    expected = _number(parameters, "expected_displacement_m", -1e6)
    tolerance = _number(parameters, "absolute_tolerance_m", 1e-12)
    phase = math.sqrt(stiffness / mass) * time
    if phase > 100:
        raise ValueError("time_s * sqrt(spring_constant_n_per_m / mass_kg) must be at most 100")
    return phase, initial, expected, tolerance


def scipy(claim: Claim) -> Evidence:
    """Integrate the spring's ODE and compare displacement with a declared window."""
    try:
        phase, initial, expected, tolerance = _inputs(claim.parameters)
    except ValueError as error:
        return Evidence("scipy", claim.id, "simulation", "error", {"reason": str(error)}, _SCIPY_LIMITATIONS)

    try:
        solve_ivp = import_module("scipy.integrate").solve_ivp
        # Normalize time by the angular frequency. State is [x, dx/dphase].
        solution = solve_ivp(
            lambda _, state: (state[1], -state[0]),
            (0.0, phase), (initial, 0.0), method="DOP853", rtol=_RTOL, atol=_ATOL,
        )
        if not solution.success:
            raise RuntimeError(solution.message)
        displacement = float(solution.y[0][-1])
        if not math.isfinite(displacement):
            raise ValueError("integrator reported a non-finite displacement")
    except ImportError as error:
        return Evidence("scipy", claim.id, "simulation", "unavailable", {"reason": str(error)}, _SCIPY_LIMITATIONS)
    except Exception as error:
        return Evidence("scipy", claim.id, "simulation", "error", {"reason": str(error)}, _SCIPY_LIMITATIONS)

    absolute_error = abs(displacement - expected)
    # Leave room for integration error near the decision boundary. This is a heuristic.
    decision_margin = 1e-8 * max(1.0, abs(initial))
    status = "supported" if absolute_error + decision_margin <= tolerance else "inconclusive"
    return Evidence("scipy", claim.id, "simulation", status, {
        "phase_radians": phase,
        "estimated_displacement_m": displacement,
        "expected_displacement_m": expected,
        "absolute_error_m": absolute_error,
        "absolute_tolerance_m": tolerance,
        "within_tolerance": absolute_error <= tolerance,
        "decision_margin_m": decision_margin,
        "integration_rtol": _RTOL,
        "integration_atol": _ATOL,
    }, _SCIPY_LIMITATIONS)


def pymc(claim: Claim) -> Evidence:
    """Propagate a Normal prior on initial displacement to a predicted interval."""
    try:
        phase, initial, expected, tolerance = _inputs(claim.parameters)
        initial_sd = _number(claim.parameters, "initial_displacement_sd_m", 1e-12)
    except ValueError as error:
        return Evidence("pymc", claim.id, "uncertainty", "error", {"reason": str(error)}, _PYMC_LIMITATIONS)

    try:
        pm = import_module("pymc")
        prior = pm.Normal.dist(mu=initial, sigma=initial_sd)
        samples = [float(value) for value in pm.draw(prior * math.cos(phase), draws=_DRAWS, random_seed=_SEED)]
        if len(samples) != _DRAWS or not all(math.isfinite(value) for value in samples):
            raise ValueError("sampler returned incomplete or non-finite draws")
        cut_points = quantiles(samples, n=40, method="inclusive")
        lower, upper = cut_points[0], cut_points[-1]
    except ImportError as error:
        return Evidence("pymc", claim.id, "uncertainty", "unavailable", {"reason": str(error)}, _PYMC_LIMITATIONS)
    except Exception as error:
        return Evidence("pymc", claim.id, "uncertainty", "error", {"reason": str(error)}, _PYMC_LIMITATIONS)

    within_tolerance = expected - tolerance <= lower <= upper <= expected + tolerance
    return Evidence("pymc", claim.id, "uncertainty", "supported" if within_tolerance else "inconclusive", {
        "phase_radians": phase,
        "prior_predictive_mean_displacement_m": mean(samples),
        "prior_predictive_interval_m": [lower, upper],
        "interval_probability": 0.95,
        "expected_displacement_m": expected,
        "absolute_tolerance_m": tolerance,
        "interval_within_tolerance": within_tolerance,
        "draws": _DRAWS,
        "seed": _SEED,
    }, _PYMC_LIMITATIONS)
