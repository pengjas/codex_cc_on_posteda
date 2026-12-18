"""Shared task selection and prompt construction for both session runners."""
import argparse
from pathlib import Path
import shutil
import sys

from create_output_dirs import TASKS, discover_tasks


def prompt(task, out):
    return f"Read {task / 'prompt.txt'} and solve the task. Save all outputs in {out}"


def agent_options(args, kind):
    options = []
    if args.model:
        options.extend(["--model", args.model])
    if args.effort:
        if args.agent == "codex":
            options.extend(["-c", f'model_reasoning_effort="{args.effort}"'])
        else:
            options.extend(["--effort", args.effort])
    if kind == "ppa" and args.ppa_full_access:
        options.extend(["--sandbox", "danger-full-access"])
    return options


def pending_tasks(root, selection, limit):
    if root == TASKS.resolve() or TASKS.resolve() in root.parents:
        raise ValueError("Choose a run directory outside the task inputs")
    only = selection if selection in ("drc", "ppa") else None
    tasks = discover_tasks(only)
    if selection is not None and not only:
        prefix = Path(selection)
        if not prefix.parts:
            raise ValueError("Empty selection")
        tasks = [(kind, rel) for kind, rel in tasks if rel == prefix or prefix in rel.parents]
        if not tasks:
            raise ValueError(f"No tasks match {selection}")
    pending = []
    for kind, rel in tasks:
        out = root / rel
        if out.resolve() != out:
            raise ValueError(f"Refusing a symlinked output path: {out}")
        if not out.exists() or not any(out.iterdir()):
            pending.append((kind, TASKS / kind / rel, out))
    return pending[:limit], len(tasks) - len(pending)


def parse_queue(description, *, interactive=False):
    parser = argparse.ArgumentParser(description=description)
    if interactive:
        parser.add_argument("agent", choices=("codex", "claude"))
    else:
        parser.set_defaults(agent="codex")
    parser.add_argument("run_dir", type=Path, help="Output root for one run (e.g. run1)")
    parser.add_argument("--only", help="drc, ppa, or a group, level or task under the run directory")
    parser.add_argument("--limit", type=int, help="Maximum number of new sessions")
    parser.add_argument("--model", help="Model ID (default: CLI configuration)")
    parser.add_argument("--effort", choices=("minimal", "low", "medium", "high", "xhigh", "max"))
    parser.add_argument("--ppa-full-access", action="store_true",
                        help="Disable the Codex sandbox for PPA only. Use only on an isolated runner.")
    parser.add_argument("--dry-run", action="store_true", help="Preview tasks without launching sessions")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.agent == "claude" and args.ppa_full_access:
        parser.error("--ppa-full-access is for Codex only")
    if (args.agent, args.effort) in (("codex", "max"), ("claude", "minimal")):
        parser.error(f"{args.agent} does not support --effort {args.effort}")
    root = args.run_dir.expanduser().resolve()
    try:
        plan, skipped = pending_tasks(root, args.only, args.limit)
    except ValueError as exc:
        parser.error(str(exc))
    print(f"{len(plan)} to run, {skipped} nonempty folders skipped under {root}", flush=True)
    if args.dry_run:
        for _, task, out in plan:
            print(f"{task} -> {out}")
        return args, []
    if plan and not shutil.which(args.agent):
        parser.error(f"{args.agent} is missing from PATH")
    if args.ppa_full_access and any(kind == "ppa" for kind, _, _ in plan):
        print("Warning: PPA sessions will run with danger-full-access.", file=sys.stderr)
    return args, plan
