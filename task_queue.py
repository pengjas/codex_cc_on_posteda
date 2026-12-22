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


def pending_tasks(root, selection, limit, runs=None):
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
    # An explicit count makes root the model directory, even for --runs 1.
    roots = (root,) if runs is None else (root / f"run{i}" for i in range(1, runs + 1))
    plan = []
    skipped = 0
    for run in roots:
        pending = []
        for kind, rel in tasks:
            out = run / rel
            if out.resolve() != out:
                raise ValueError(f"Refusing a symlinked output path: {out}")
            if out.exists() and any(out.iterdir()):
                skipped += 1
            else:
                pending.append((kind, TASKS / kind / rel, out))
        plan.extend(pending[:limit])
    return plan, skipped


def parse_queue(description, *, interactive=False, local=False):
    parser = argparse.ArgumentParser(description=description)
    if interactive or local:
        parser.add_argument("agent", choices=("codex", "claude"))
    else:
        parser.set_defaults(agent="codex")
    parser.add_argument("run_dir", type=Path, help="Output directory for one run" if interactive
                        else "Output directory for one run, or the parent directory with --runs")
    parser.add_argument("--only", help="drc, ppa, or a group, level or task under the run directory")
    parser.add_argument("--limit", type=int, help="Maximum new sessions per run")
    parser.add_argument("--base-url", default="http://127.0.0.1:9888" if local else None,
                        help="Use a self-hosted server, with or without /v1")
    parser.add_argument("--model", help="Served model ID (auto-detected on a single-model server)"
                        if local else "Model ID (default: CLI configuration)")
    if not interactive:
        parser.add_argument("--runs", type=int, metavar="N",
                            help="Repeat the selection under run1 through runN")
        parser.add_argument("--parallel", type=int, default=1, metavar="N",
                            help="Run up to N self-hosted sessions at once (default: 1)")
        parser.add_argument("--timeout", type=int, metavar="SECONDS",
                            help="Wall-clock limit per session in seconds (default: unlimited)")
    if local and not interactive:
        parser.add_argument("--allow-bash", action="store_true",
                            help="Allow unattended Claude shell commands on an isolated runner")
    parser.add_argument("--predictor", metavar="NAME",
                        help="Expose a prediction tool in self-hosted PPA sessions only")
    parser.add_argument("--predictor-prompt", type=Path, metavar="FILE",
                        help="Append this guidance to the PPA session with --predictor")
    parser.add_argument("--effort", choices=("minimal", "low", "medium", "high", "xhigh", "max"))
    parser.add_argument("--ppa-full-access", action="store_true",
                        help="Relax the inner Codex sandbox for PPA. The outer task sandbox stays active.")
    parser.add_argument("--dry-run", action="store_true", help="Preview tasks without launching sessions")
    args = parser.parse_args()
    if args.base_url is not None:
        from self_hosted import server_root
        try:
            args.base_url = server_root(args.base_url)
        except ValueError as exc:
            parser.error(str(exc))
        if getattr(args, "allow_bash", False) and args.agent != "claude":
            parser.error("--allow-bash is for Claude Code only")
    if not interactive:
        if args.runs is not None and args.runs < 1:
            parser.error("--runs must be positive")
        if args.parallel < 1:
            parser.error("--parallel must be positive")
        if args.timeout is not None and args.timeout < 1:
            parser.error("--timeout must be positive")
        if args.parallel > 1 and not args.base_url:
            parser.error("--parallel requires a self-hosted server. Specify --base-url")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if args.agent == "claude" and args.ppa_full_access:
        parser.error("--ppa-full-access is for Codex only")
    if (args.agent, args.effort) in (("codex", "max"), ("claude", "minimal")):
        parser.error(f"{args.agent} does not support --effort {args.effort}")
    if args.predictor is not None or args.predictor_prompt:
        from other_special_mcps.predictor import configure
        try:
            configure(args)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    root = args.run_dir.expanduser().resolve()
    try:
        plan, skipped = pending_tasks(root, args.only, args.limit, getattr(args, "runs", None))
    except ValueError as exc:
        parser.error(str(exc))
    print(f"{len(plan)} to run, {skipped} nonempty folders skipped under {root}", flush=True)
    if args.dry_run:
        if args.predictor:
            print(f"PPA predictor {args.predictor}, extra prompt {args.predictor_prompt or 'off'}")
        if args.base_url:
            print(f"{args.agent} at {args.base_url} using {args.model or 'the only served model'}")
            if not interactive:
                print(f"Parallel sessions: up to {args.parallel}")
        for _, task, out in plan:
            print(f"{task} -> {out}")
        return args, []
    if plan and not shutil.which(args.agent):
        parser.error(f"{args.agent} is missing from PATH")
    if args.agent == "codex" and any(kind == "ppa" for kind, _, _ in plan):
        if args.ppa_full_access:
            print("PPA uses danger-full-access inside the isolated task workspace.", file=sys.stderr)
        else:
            print("Codex may block the ORFS socket. Use --ppa-full-access for PPA.", file=sys.stderr)
    return args, plan
