#!/usr/bin/env python3
"""Create one output directory per task under a specified run directory."""
import argparse
from pathlib import Path


TASKS = Path(__file__).resolve().parent / "tasks"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="Run directory, including the run number (e.g. run1)")
    parser.add_argument("--only", choices=("drc", "ppa"), help="Limit creation to one task type")
    args = parser.parse_args()
    run_dir = args.run_dir.expanduser().resolve()

    # Both scorers look up the task relative to its DRC or PPA root.
    # PPA-Mono has an extra level for area, power or performance.
    paths = []
    kinds = (args.only,) if args.only else ("drc", "ppa")
    for kind in kinds:
        root = TASKS / kind
        tasks = []
        for pattern in ("*/L*/q*/prompt.txt", "*/*/L*/q*/prompt.txt"):
            for prompt in root.glob(pattern):
                task = prompt.parent
                if task.name[1:].isdigit() and task.parent.name[1:].isdigit() and prompt.is_file():
                    tasks.append(task.relative_to(root))
        if not tasks:
            parser.error(f"No {kind.upper()} tasks found in {root}")
        paths.extend(tasks)

    try:
        for path in paths:
            (run_dir / path).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        parser.error(str(exc))
    print(f"Prepared {len(paths)} task output directories under {run_dir}")


if __name__ == "__main__":
    main()
