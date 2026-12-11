<img alt="The FormalGen pipeline" width="80%" src="figures/pipeline.png">

# FormalGen

FormalGen is a Python toolkit that turns the physical mechanisms in papers into compositions of mathematical maps, checks them with Lean, mutates them, and tests their predictions by simulation.

* **Paper** <https://arxiv.org/abs/2611.41809>
* **Documentation** [workflow](docs/workflow.md), [verification](docs/verification.md), [discovery](docs/discovery.md), [testing](docs/testing.md), [diagrams](docs/diagrams.md)
* **Worked example** [sunflower and bamboo](examples/sunflower_bamboo/README.md)

## Features

* **Corpus.** Two paper lists, [bioinspired](corpus/bioinspired.csv) and [stimulus-responsive materials and mechanics](corpus/physics.csv), with their [search queries](corpus/search_queries.txt). You supply the PDFs of your own corpus for a run.
* **Compose.** `composition.run` reconstructs the laws of a mechanism from its papers, derives a reference model, proposes a composition of maps, reviews it against the sources, and checks it in Lean 4 with mathlib. A proof-repair agent revises a failed proof while the statements stay fixed.
* **Discover.** A mutation request with the parent compositions runs through the same loop. `discovery` checks which parent laws and domains a candidate keeps or changes.
* **Test.** `simulation.test` plans a numerical test, saves its pass criteria, writes a Python script for CalculiX or JAX, and runs it. `simulation.loop` returns the result to the loop. A model that passes can join the registry, and a model that misses goes back to the agent that the supervisor selects.
* **Supervise.** `supervisor.supervise` restarts a stopped run, repairs workflow code or a prompt, or corrects a model record. It cannot change the verifier or a test result.
* **Draw.** [draw_diagram.py](scripts/draw_diagram.py) renders a composition or a mutation as a string diagram from its maps and connections.

## Quickstart

Use Python 3.11 or later and install [elan](https://lean-lang.org/install/manual/) for the pinned Lean toolchain. Run from the checkout root.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[notebook]'
cd lean
lake exe cache get
lake build
cd ..
python -m jupyter lab Composition.ipynb
```

The three notebooks take one saved case through the cycle. Run them in order. They need no API key.

| Notebook | Stage |
|---|---|
| [Composition](Composition.ipynb) | Load a composition and its parents, compile its Lean proofs, compare its maps with the reference equations, and draw its diagram |
| [Discovery](Discovery.ipynb) | Show which laws a mutation keeps, replaces, or adds, and compare the outputs before and after |
| [Test](Test.ipynb) | Compare the predictions with simulation results and report the next step |

Each notebook reads the folder named by `CASE` in its first cells. Run a worked example before you set up your own corpus.

| Worked example | Parents | Mutation | Test |
|---|---|---|---|
| [Sunflower and bamboo](examples/sunflower_bamboo/README.md) | Sunflower phototropism and bamboo radial grading | Light-driven bending slides fibers that reorient the wall reinforcement, in an 11-map composition with 246 theorems | Flexural rigidity of the graded wall at two fiber angles, with a predicted ratio of 2.46 and a simulated ratio of 2.45 |

## Multi-solver evidence

[Run the SolverGen example](examples/solvergen/README.md) to check one model with independent solvers and inspect their evidence under explicit assumptions.

## PDF collection

```python
from pathlib import Path
from openai import OpenAI
from formalgen import simulation

result = simulation.loop(
    OpenAI(),
    ["papers/source.pdf"],
    "State the mechanism, its inputs, and the response to derive.",
    Path("results/study"),
)
```

This call composes the mechanism under the supervisory agent and tests the accepted model by simulation. `composition.run` and `simulation.test` run one stage each. The agents call a language model through the client you pass. The default is `gpt-6-astra` through the OpenAI Python SDK, which reads `OPENAI_API_KEY` from the environment, and `llm_model` selects another model. The test stage runs a script written by a model with your permissions, so use a container or a restricted account.

Two tools outside the package are needed for a run on your own corpus.

* `pdftotext` from [Poppler](https://poppler.freedesktop.org) reads the text of the PDFs. Install it with `brew install poppler` or `apt install poppler-utils`.
* A simulator for the test stage, either [CalculiX](https://www.dhondt.de) with `ccx` on the path, or JAX with `python -m pip install jax`. The agent uses the ones that it finds.

The paper used Python 3.11, Lean 4.12.0 with mathlib, `gpt-6-astra`, CalculiX 2.23, and JAX.

## Layout

| Stage | Code | Notebook | Page |
|---|---|---|---|
| Corpus | [corpus/](corpus) | | |
| Compose | [composition.py](formalgen/composition.py), [prompts.py](formalgen/prompts.py) | [Composition](Composition.ipynb) | [workflow](docs/workflow.md) |
| Verify | [verification.py](formalgen/verification.py), [lean/](lean) | [Composition](Composition.ipynb) | [verification](docs/verification.md) |
| Discover | [discovery.py](formalgen/discovery.py) | [Discovery](Discovery.ipynb) | [discovery](docs/discovery.md) |
| Test | [simulation.py](formalgen/simulation.py), [testing.py](formalgen/testing.py) | [Test](Test.ipynb) | [testing](docs/testing.md) |
| Supervise | [supervisor.py](formalgen/supervisor.py), [supervisor.md](formalgen/supervisor.md) | | [workflow](docs/workflow.md) |
| Draw | [diagram.py](formalgen/diagram.py), [draw_diagram.py](scripts/draw_diagram.py) | | [diagrams](docs/diagrams.md) |
| Registry | [library.py](formalgen/library.py), [registry.json](examples/registry.json) | | |
| Examples | [examples/](examples) | All three | [sunflower and bamboo](examples/sunflower_bamboo/README.md) |
| Benchmarks | [benchmark/](benchmark) | | [case format](benchmark/cases/README.md) |

## Benchmarks

[mutation_benchmark.py](benchmark/mutation_benchmark.py) is a fault-detection benchmark for mutated models. For each case it keeps the original, makes an equivalent rewrite, introduces one fault at a time, and reports which checks detect it. Put your cases in `benchmark/cases/`, whose [note](benchmark/cases/README.md) gives the format. [benchmark/example](benchmark/example) holds one complete case, the mutation of the worked example. Run it with `python benchmark/mutation_benchmark.py benchmark/example results/example`.

[connection_screen.py](benchmark/connection_screen.py) builds a knowledge graph, its typed links, and the compositional graph from recorded interfaces. The records in `benchmark/interfaces/` are the two parents of the worked example. It is the only script that uses Z3. Install it with `python -m pip install -e '.[benchmark]'`.

Both follow the paper's Supplementary Methods, section 4.

## Citation

```bibtex
@misc{marom2026formalgen,
  title         = {FormalGen: Agentic formalization and verification of physical mechanisms for compositional design},
  author        = {Marom, Lee and Buehler, Markus J.},
  year          = {2026},
  eprint        = {2611.41809},
  archivePrefix = {arXiv},
  primaryClass  = {cs.AI},
  url           = {https://arxiv.org/abs/2611.41809}
}
```

## License

Apache License 2.0. See [LICENSE](LICENSE).
