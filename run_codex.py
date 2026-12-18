#!/usr/bin/env python3
"""Run a fresh, non-interactive Codex session in each selected PostEDA task."""
from datetime import datetime, timezone
import json
import os
import re
import subprocess
import sys

from task_queue import agent_options, parse_queue, prompt


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def command(args, kind, task, out):
    cmd = ["codex", "exec", "--json", "--add-dir", str(out)]
    if not (kind == "ppa" and args.ppa_full_access):
        cmd.append("--approve-for-me")
    return [*cmd, *agent_options(args, kind), "--", prompt(task, out)]


def event_text(event):
    """Keep commands and their multiline output readable in the event log."""
    kind = event.get("type", "")
    item = event.get("item") or {}
    if kind == "item.completed" and item.get("type") == "command_execution":
        return (f"COMMAND  {item.get('command', '')}\n{item.get('aggregated_output', '')}"
                f"\nEXIT  {item.get('exit_code')}")
    if kind == "item.completed" and item.get("type") == "agent_message":
        return "ASSISTANT\n" + item.get("text", "")
    if kind == "item.started" and item.get("type") == "command_execution":
        return "RUNNING  " + item.get("command", "")
    return json.dumps(event, ensure_ascii=False, indent=2)


def record(cmd, task, out, status):
    # An exclusive create also prevents two batch runners claiming the same task.
    with (out / "trajectory-codex.jsonl").open("xb") as raw, \
         (out / "trajectory-codex.log").open("x", encoding="utf-8") as log, \
         (out / "codex-stderr.log").open("xb") as err:
        print("USER", cmd[-1], sep="\n", file=log, flush=True)
        completed = False
        with subprocess.Popen(cmd, cwd=task, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=err) as proc:
            try:
                for line in proc.stdout:
                    raw.write(line)
                    raw.flush()
                    try:
                        event = json.loads(line)
                    except ValueError:
                        print(line.decode(errors="replace").rstrip(), file=log, flush=True)
                        continue
                    kind = event.get("type")
                    if kind == "thread.started":
                        status["thread_id"] = event.get("thread_id")
                    if kind in ("turn.started", "turn.completed", "turn.failed"):
                        completed = kind == "turn.completed"
                    body = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", event_text(event))
                    print(f"\n[{timestamp()}] {body}", file=log, flush=True)
                status["exit_code"] = proc.wait()
            except BaseException:
                proc.terminate()
                raise
        return status["exit_code"] == 0 and completed


def missing_outputs(kind, out):
    files = ("modified.gds", "report.lyrdb") if kind == "drc" else (
        "reports/6_finish.rpt", "logs/6_report.json")
    missing = [f for f in files if not (out / f).is_file() or not (out / f).stat().st_size]
    if kind == "ppa":
        for name in ("config", "src"):
            folder = out / name
            if not folder.is_dir() or not any(folder.iterdir()):
                missing.append(name)
    return missing


def launch(args, kind, task, out):
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        return "skipped"
    cmd = command(args, kind, task, out)
    status = {"task": str(task), "started": timestamp(), "command": cmd}
    try:
        ok = record(cmd, task, out, status)
    except KeyboardInterrupt:
        status["state"] = "interrupted"
    else:
        status["missing"] = missing_outputs(kind, out)
        status["state"] = "incomplete" if status["missing"] else "completed"
        if not ok:
            status["state"] = "failed"
    status["finished"] = timestamp()
    with (out / "codex-status.json").open("x", encoding="utf-8") as f:
        json.dump(status, f, indent=2)
        f.write("\n")
    return status["state"]


def main():
    args, plan = parse_queue(__doc__)
    if not plan:
        return 0
    os.umask(0o077)
    incomplete = 0
    for i, (kind, task, out) in enumerate(plan, 1):
        print(f"[{i}/{len(plan)}] {out}", flush=True)
        state = launch(args, kind, task, out)
        print(f"  {state}", flush=True)
        if state == "interrupted":
            return 130
        if state == "failed":
            print(f"Codex failed. See {out / 'codex-stderr.log'} and {out / 'trajectory-codex.log'}",
                  file=sys.stderr)
            return 1
        if state == "incomplete":
            incomplete += 1
    print(f"Finished. {incomplete} sessions had missing outputs.")
    return int(incomplete > 0)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as exc:
        sys.exit(f"Batch failed: {exc}")
