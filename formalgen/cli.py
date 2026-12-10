"""Run source composition locally through an authenticated Codex CLI."""
import argparse
import json
from pathlib import Path

from .codex_client import CodexCLI, MODEL


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('papers', nargs='+', type=Path, help='Local PDF or UTF-8 text source files')
    goal = parser.add_mutually_exclusive_group(required=True)
    goal.add_argument('--goal')
    goal.add_argument('--goal-file', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--model', default=MODEL)
    parser.add_argument('--max-attempts', type=int, default=3)
    parser.add_argument('--timeout-s', type=int, default=1800, help='Maximum time per model call')
    parser.add_argument('--representation', choices=['static_maps', 'continuous_chain'])
    args = parser.parse_args(argv)
    if args.max_attempts < 1 or args.timeout_s < 1:
        parser.error('Attempt and timeout limits must be positive')
    for path in args.papers:
        if not path.is_file():
            parser.error(f'Source does not exist: {path}')
    from .composition import run
    result = run(CodexCLI(timeout_s=args.timeout_s), args.papers,
                 args.goal if args.goal is not None else args.goal_file.read_text(),
                 args.output, max_attempts=args.max_attempts, llm_model=args.model,
                 required_representation=args.representation)
    print(json.dumps(result, indent=2))
    return 0 if result['accepted'] else 2
