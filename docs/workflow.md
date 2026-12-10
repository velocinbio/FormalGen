Start from source PDFs with `composition.run`, or check a supplied mathematical model with `verification.verify`. The three notebooks reproduce a saved example. Install the project and build Lean using the [README](../README.md) before running these calls from the checkout root.

For a source-based study, supply a configured model `client`, a PDF path or list of paths as `papers`, and a modeling question as `goal`.

```python
from pathlib import Path
from formalgen import composition

result = composition.run(client, papers, goal, Path("results/study"))
```

The study folder stores source records, reference equations, proposed compositions, reviews, compiler diagnostics, and the final result. Calling the function again with the same inputs resumes the saved study. Use `from formalgen import CodexCLI; client = CodexCLI()` after authenticating the installed CLI with `codex login`. Model stages run locally through the CLI; no OpenAI API key is required.

A supervisory agent can monitor the run, and simulation tests through `supervise_test`. It follows [supervisor.md](../formalgen/supervisor.md) and uses the same authenticated Codex CLI.

```python
from formalgen.supervisor import supervise

result = supervise(client, papers, goal, Path("results/study"))
```

To check an existing model, supply its `candidate`, the independently derived `reference`, its `source` record, and a `representation` of `static_maps` or `continuous_chain`. This call checks the mathematical claims. Source interpretation is reviewed separately by `composition.run`.

```python
from formalgen import verification

proof = verification.verify(
    candidate, reference, source, representation, Path("results/proof")
)
verification.accepted(proof, candidate, reference, source)
```

In the notebooks, `OUTPUT` selects where results are written. The [case description](../examples/sunflower_bamboo/README.md) lists the files of the example.

`python scripts/run_example.py` runs the same example without opening notebooks. For new CalculiX runs, set the Test notebook's `client` and `ccx` variables, or pass `api` and `ccx` to `scripts.run_example.run`. With no client, Test recomputes the archived comparisons and reports `awaiting_client`.

Read `feedback.json` for discrepancies and the recommended next action. A changed model or reference must pass verification again before testing. Additional numerical trials of the same verified model can start from Test.
