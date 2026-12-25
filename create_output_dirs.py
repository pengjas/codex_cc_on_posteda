#!/usr/bin/env python3
"""Create one output directory per task under a specified run directory."""
import argparse
from pathlib import Path
import re


TASKS = Path(__file__).resolve().parent / "tasks"


def validate_output(path, source=None):
    """Use a canonical output path outside this and other PostEDA input trees."""
    if path.resolve() != path:
        raise ValueError(f"Refusing a symlinked output path: {path}")
    if source is not None and (source == path or path in source.parents or source in path.parents):
        raise ValueError(f"Output overlaps the original task: {path}")
    for parent in (path, *path.parents):
        if parent.name == "tasks" and (parent == TASKS or
                (source is not None and source.is_relative_to(parent)) or
                (parent.parent / "run_interactive.py").is_file()):
            raise ValueError(f"Choose an output directory outside the task inputs: {path}")
        if parent.name == "benchmark" and any(
                (parent / suite).is_dir() for suite in ("drc_bench", "ppa_bench")):
            raise ValueError(f"Choose an output directory outside the benchmark inputs: {path}")


def natural_order(path):
    return [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", str(path))]


def discover_tasks(only=None):
    """Return (kind, relative task directory) pairs in run order."""
    # Both scorers look up the task relative to its DRC or PPA root.
    # PPA-Mono has an extra level for area, power or performance.
    paths = []
    kinds = (only,) if only else ("drc", "ppa")
    for kind in kinds:
        root = TASKS / kind
        tasks = []
        for pattern in ("*/L*/q*/prompt.txt", "*/*/L*/q*/prompt.txt"):
            for prompt in root.glob(pattern):
                task = prompt.parent
                if task.name[1:].isdigit() and task.parent.name[1:].isdigit() and prompt.is_file():
                    tasks.append(task.relative_to(root))
        if not tasks:
            raise ValueError(f"No {kind.upper()} tasks found in {root}")
        paths.extend((kind, rel) for rel in sorted(tasks, key=natural_order))
    return paths


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="Run directory, including the run number (e.g. run1)")
    parser.add_argument("--only", choices=("drc", "ppa"), help="Limit creation to one task type")
    args = parser.parse_args()
    run_dir = args.run_dir.expanduser().resolve()

    try:
        validate_output(run_dir)
        paths = discover_tasks(args.only)
        for _, path in paths:
            validate_output(run_dir / path)
        for _, path in paths:
            (run_dir / path).mkdir(parents=True, exist_ok=True)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f"Prepared {len(paths)} task output directories under {run_dir}")


if __name__ == "__main__":
    main()
