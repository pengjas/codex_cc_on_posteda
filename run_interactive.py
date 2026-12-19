#!/usr/bin/env python3
"""Open one interactive Codex or Claude Code session at a time. Exit to advance."""
import os
from pathlib import Path
import subprocess
import sys
import time

from task_queue import agent_options, parse_queue, prompt


def recorder():
    # Prefer the same installed hook command the user trusts for manual sessions.
    installed = Path.home() / ".local/bin/posteda-record"
    if installed.is_file() and os.access(installed, os.X_OK):
        return installed
    return Path(__file__).resolve().with_name("posteda-record")


def run_queue(args, plan, env=None):
    if env is not None:
        from self_hosted import interactive_session
    else:
        launcher = recorder()
    for i, (kind, task, out) in enumerate(plan, 1):
        if i > 1:
            print("Next session in 2 seconds. Press Ctrl+C to stop.", flush=True)
            time.sleep(2)
        # Another session may have filled this folder while the queue was running.
        if out.resolve() != out or (out.exists() and any(out.iterdir())):
            print(f"Skipping changed output folder {out}", flush=True)
            continue
        print(f"[{i}/{len(plan)}] {task}\nSaving to {out}", flush=True)
        if env is not None:
            code = interactive_session(args, kind, task, out, env)
        else:
            # The first separator belongs to the recorder. The second separates the
            # prompt from CLI flags, including Claude's variable-length --add-dir.
            cmd = [launcher, args.agent, str(out), "--", *agent_options(args, kind),
                   "--", prompt(task, out)]
            # Inherit the real terminal. Wait for the client itself to exit, even
            # after it has finished responding to the initial prompt.
            session = subprocess.run(cmd, cwd=task, env=dict(os.environ, PWD=str(task)))
            code = session.returncode
        if code:
            print(f"Queue stopped. {args.agent} exited with code {code}.", file=sys.stderr)
            return code if code > 0 else 128 - code
        if not any(out.glob("trajectory-*.log")):
            if env is not None:
                print(f"Queue stopped. No session transcript was saved in {out}", file=sys.stderr)
                return 1
            print(f"No trajectory log found in {out}. Check SessionEnd hook trust.", file=sys.stderr)
    print("Queue finished.")
    return 0


def main(*, local=False):
    try:
        args, plan = parse_queue(__doc__, interactive=True, local=local)
        if not plan:
            return 0
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            sys.exit("Run this command in an interactive terminal.")
        if args.base_url:
            from self_hosted import local_session
            os.umask(0o077)
            return local_session(args, plan, run_queue)
        return run_queue(args, plan)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Could not run interactive session: {exc}")


if __name__ == "__main__":
    sys.exit(main())
