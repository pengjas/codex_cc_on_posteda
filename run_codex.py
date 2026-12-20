#!/usr/bin/env python3
"""Run a fresh, non-interactive Codex session in each selected PostEDA task."""
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import runpy
import signal
import subprocess
import sys
import tempfile
import threading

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


def stop_client(proc):
    """Stop this session and any tools still holding its output pipe open."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class ActiveClients:
    """Track parallel clients so Ctrl+C also stops processes launched by worker threads."""

    def __init__(self):
        self.lock = threading.Lock()
        self.clients = set()
        self.interrupted = False

    def add(self, proc):
        with self.lock:
            if self.interrupted:
                raise KeyboardInterrupt
            self.clients.add(proc)

    def remove(self, proc):
        with self.lock:
            self.clients.discard(proc)

    def interrupt(self):
        with self.lock:
            self.interrupted = True
            clients = list(self.clients)
        for proc in clients:
            stop_client(proc)


def record(cmd, task, out, status, env=None, *, render=None, active=None, timeout=None):
    agent = cmd[0]
    # An exclusive create also prevents two batch runners claiming the same task.
    with (out / f"trajectory-{agent}.jsonl").open("xb") as raw, \
         (out / f"trajectory-{agent}.log").open("x", encoding="utf-8") as log, \
         (out / f"{agent}-stderr.log").open("xb") as err:
        print("USER", cmd[-1], sep="\n", file=log, flush=True)
        completed = False
        timed_out = False
        with subprocess.Popen(cmd, cwd=task, env=env, start_new_session=True,
                              stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=err) as proc:
            # A model can stop emitting events mid-turn. Enforce the deadline
            # independently of the blocking read, including partial JSON lines.
            def expire():
                nonlocal timed_out
                timed_out = True
                stop_client(proc)

            timer = None
            try:
                if active is not None:
                    active.add(proc)
                if timeout is not None:
                    status["timeout_seconds"] = timeout
                    timer = threading.Timer(timeout, expire)
                    timer.start()
                for line in proc.stdout:
                    raw.write(line)
                    raw.flush()
                    try:
                        event = json.loads(line)
                    except ValueError:
                        print(line.decode(errors="replace").rstrip(), file=log, flush=True)
                        continue
                    kind = event.get("type")
                    if agent == "claude":
                        if event.get("session_id"):
                            status["session_id"] = event["session_id"]
                        if kind == "result":
                            completed = event.get("subtype") == "success" and not event.get("is_error")
                        if kind in ("assistant", "user"):
                            event.setdefault("timestamp", timestamp())
                            render([json.dumps(event)], log)
                            log.flush()
                            continue
                        if kind != "result" or completed:
                            continue
                    elif kind == "thread.started":
                        status["thread_id"] = event.get("thread_id")
                    elif kind in ("turn.started", "turn.completed", "turn.failed"):
                        completed = kind == "turn.completed"
                    body = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", event_text(event))
                    print(f"\n[{timestamp()}] {body}", file=log, flush=True)
                status["exit_code"] = proc.wait()
                if active is not None and active.interrupted:
                    raise KeyboardInterrupt
            except BaseException:
                stop_client(proc)
                raise
            finally:
                if timer is not None:
                    timer.cancel()
                    timer.join()
                if active is not None:
                    active.remove(proc)
        if timed_out:
            print(f"\n[{timestamp()}] TIMEOUT after {timeout} seconds", file=log)
            return "timed_out"
        return "completed" if status["exit_code"] == 0 and completed else "failed"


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


def launch(args, kind, task, out, env=None, *, render=None, active=None):
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        return "skipped"
    if env is not None:
        from self_hosted import local_command
        cmd = local_command(args, kind, task, out, interactive=False)
        env = dict(env, PWD=str(task))
    else:
        cmd = command(args, kind, task, out)
    status = {"task": str(task), "started": timestamp(), "command": cmd}
    if env is not None:
        status.update(base_url=args.base_url, model=args.model)
    try:
        status["state"] = record(cmd, task, out, status, env, render=render,
                                 active=active, timeout=args.timeout)
    except KeyboardInterrupt:
        status["state"] = "interrupted"
    else:
        status["missing"] = missing_outputs(kind, out)
        if status["state"] == "completed" and status["missing"]:
            status["state"] = "incomplete"
    status["finished"] = timestamp()
    with (out / f"{args.agent}-status.json").open("x", encoding="utf-8") as f:
        json.dump(status, f, indent=2)
        f.write("\n")
    return status["state"]


def isolated_task(args, job, env, render, active=None):
    # Each client writes its own history, SQLite databases and settings.
    key = "CODEX_HOME" if args.agent == "codex" else "CLAUDE_CONFIG_DIR"
    with tempfile.TemporaryDirectory(dir=env[key]) as home:
        return launch(args, *job, {**env, key: home}, render=render, active=active)


def parallel_results(args, plan, env, render):
    """Refill free slots after successful, failed and timed-out sessions."""
    active = ActiveClients()
    jobs = iter(enumerate(plan, 1))
    pending = {}
    with ThreadPoolExecutor(max_workers=args.parallel) as pool:
        try:
            while True:
                while len(pending) < args.parallel:
                    entry = next(jobs, None)
                    if entry is None:
                        break
                    index, job = entry
                    print(f"[{index}/{len(plan)}] Starting {job[2]}", flush=True)
                    future = pool.submit(isolated_task, args, job, env, render, active)
                    pending[future] = job[2]
                if not pending:
                    break
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    out = pending.pop(future)
                    yield out, future.result()
        except KeyboardInterrupt:
            active.interrupt()
            raise


def serial_results(args, plan, env, render):
    for i, job in enumerate(plan, 1):
        print(f"[{i}/{len(plan)}] Starting {job[2]}", flush=True)
        if env is not None and args.runs is not None:
            state = isolated_task(args, job, env, render)
        else:
            state = launch(args, *job, env, render=render)
        yield job[2], state


def run_queue(args, plan, env=None):
    render = None
    if args.agent == "claude":
        # Load the standalone recorder once. runpy changes interpreter state
        # and cannot be called concurrently from multiple worker threads.
        render = runpy.run_path(str(Path(__file__).with_name("posteda-record")))["render"]
        if args.allow_bash:
            print("Warning: Claude can run shell commands without approval.", file=sys.stderr)
        else:
            print("Claude batch shell commands require --allow-bash on an isolated runner.", file=sys.stderr)
    counts = Counter()
    results = parallel_results if args.parallel > 1 else serial_results
    for out, state in results(args, plan, env, render):
        print(f"  {state}  {out}", flush=True)
        counts[state] += 1
        if state == "interrupted":
            return 130
        if state in ("failed", "timed_out"):
            reason = "failed" if state == "failed" else f"timed out after {args.timeout} seconds"
            print(f"{args.agent} {reason}. See {out / (args.agent + '-stderr.log')} "
                  f"and {out / ('trajectory-' + args.agent + '.log')}",
                  file=sys.stderr)
    print(f"Finished. {counts['completed']} completed, {counts['failed']} failed, "
          f"{counts['timed_out']} timed out, {counts['incomplete']} incomplete.")
    return int(any(counts[state] for state in ("failed", "timed_out", "incomplete")))


def main(*, local=False):
    try:
        description = "Run unattended self-hosted Codex or Claude Code sessions." if local else __doc__
        args, plan = parse_queue(description, local=local)
        if not plan:
            return 0
        os.umask(0o077)
        if args.base_url:
            from self_hosted import local_session
            return local_session(args, plan, run_queue)
        return run_queue(args, plan)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError) as exc:
        sys.exit(f"Batch failed: {exc}")


if __name__ == "__main__":
    sys.exit(main())
