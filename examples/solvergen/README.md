# SolverGen

Run the spring evidence profile from a checkout.

```sh
python -m pip install '.[solvergen]'
solvergen examples/solvergen/spring.json
```

Install Lean 4.12 on PATH to audit the example's core Lean theorem. Install CalculiX on PATH to run the axial-tension integration test with `python -m unittest discover -s tests -v`.

A plan defines claims with a statement, question, assumptions, domain, units, solver parameters, and a sequence of stages. Solvers within a stage run independently. A later stage can name earlier solvers in `requires_support`. The output preserves each solver's verdict and any witness, error, limitation, or missing dependency.

| Backend | Binding | Evidence |
| --- | --- | --- |
| Lean | `lean_certificate`, `lean_theorem`, and `lean_proposition`. Set `lean_standalone` for certificates that only use the standalone toolchain. | The kernel checks the named theorem against the supplied proposition and audits its axioms. |
| Z3 | `variables`, linear `assumptions`, and a linear `target`. | Exact satisfiability checks and an assignment when the target can be violated. |
| Interval | `box`, arithmetic `expression`, and the inclusive `target` range. | An exact rational enclosure, with a concrete witness when one is found. |
| SciPy | The oscillator's mass, stiffness, time, initial displacement, reference displacement, and tolerance. | Agreement for one modeled trajectory. |
| CalculiX | `calculix_model`, `calculix_protocol`, and `calculix_decks` for at least two meshes. | Finite-element readouts and convergence against the supplied tolerances. |
| PyMC | The oscillator binding with initial-displacement standard deviation. | A seeded prior-predictive interval under the supplied distribution. |

Use trusted local Lean certificates and CalculiX inputs. The caller supplies the correspondence between the scientific claim and its solver encoding. Simulation and prior uncertainty quantify behavior under assumptions. Practical feasibility and empirical validity require their own evidence.
