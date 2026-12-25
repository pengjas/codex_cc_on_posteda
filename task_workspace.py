"""Build a fresh, allowlisted Linux filesystem for one agent and its tools."""
from contextlib import contextmanager, nullcontext
import io
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile

from create_output_dirs import validate_output
from session_tools import ppa_tools

INPUTS = {
    "drc": ("prompt.txt", "top_cell.gds", "6_drc_count.rpt", "drc.lydrc", "asap7.lyp", "asap7.lyt"),
    "ppa": ("prompt.txt", "config", "src", "logs", "reports", "FlowVariables.md"),
}
BIN = "/run/posteda/bin"


def committed_inputs(repo, source, dest):
    """Keep ignored files and previous local edits out of every evaluation."""
    tree = "HEAD:" + source.relative_to(repo).as_posix()
    result = subprocess.run(["git", "-C", repo, "archive", "--format=tar", tree],
                            capture_output=True)
    if result.returncode:
        raise ValueError(f"Cannot read committed task {tree}: {result.stderr.decode(errors='replace')}")
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        for entry in archive:
            path = dest / entry.name
            if Path(entry.name).is_absolute() or ".." in path.parts:
                raise ValueError(f"Unsafe task path: {entry.name}")
            if entry.isdir():
                path.mkdir(exist_ok=True, parents=True)
            elif entry.isfile():
                path.parent.mkdir(exist_ok=True, parents=True)
                with archive.extractfile(entry) as src, path.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
                path.chmod(entry.mode & 0o755)
            else:
                raise ValueError(f"Non-regular task input: {entry.name}")


def exported_inputs(kind, source, dest):
    """For a standalone export without Git, only accept ordinary task inputs."""
    for name in INPUTS[kind]:
        item = source / name
        if item.is_symlink():
            raise ValueError(f"Linked task input: {item}")
        if item.is_dir():
            for child in item.rglob("*"):
                if child.is_symlink() or not (child.is_dir() or child.is_file()):
                    raise ValueError(f"Invalid task input: {child}")
            shutil.copytree(item, dest / name)
        elif item.is_file():
            shutil.copyfile(item, dest / name)
        elif item.exists():
            raise ValueError(f"Invalid task input: {item}")


def copy_inputs(kind, source, dest):
    if source.resolve() != source:
        raise ValueError(f"Refusing a linked task: {source}")
    dest.mkdir(parents=True)
    repo = next((p.parent for p in source.parents
                 if p.name == "tasks" and (p.parent / ".git").exists()), None)
    if repo:
        committed_inputs(repo, source, dest)
    else:
        exported_inputs(kind, source, dest)
    brief = dest / "prompt.txt"
    if not brief.is_file():
        raise ValueError(f"Missing task prompt: {source}")
    if kind == "ppa":
        # Existing checkouts predate the non-destructive instructions in the template.
        text = brief.read_text()
        text = text.replace('Delete `$OUT/orfs` (or\nuse another `WORK_HOME`) before starting a fresh run.',
                            'Use a new `WORK_HOME` for each fresh run.')
        text = text.replace(
            'A full run takes from a few minutes to about an hour, so run it in the background and\n'
            'wait for it to finish instead of giving it a short timeout. ',
            'Each OpenROAD run has a 5-hour limit. Wait for the process exit status, even in the\n'
            'background. Never poll for a report alone. On failure, inspect the run log and stop\n'
            'waiting. A timeout exits with code 124 and is recorded in `$OUT/openroad-timeouts.log`.\n'
        )
        text = text.replace('rm -rf "$OUT/reports" "$OUT/logs"', 'mkdir -p "$OUT/reports" "$OUT/logs"')
        text = re.sub(r'(cp -r "\$OUT/orfs/[^"]+)(?<!/\.)" "\$OUT/(reports|logs)"',
                      r'\1/." "$OUT/\2/"', text)
        brief.write_text(text)


def filesystem():
    bwrap = shutil.which("bwrap")
    if not bwrap:
        raise ValueError("Task isolation requires Linux bubblewrap (bwrap). Refusing a host launch.")
    cmd = [bwrap, "--unshare-user", "--unshare-pid", "--unshare-ipc", "--die-with-parent",
           "--cap-drop", "ALL", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
           "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc",
           "--ro-bind-try", "/run/systemd/resolve", "/run/systemd/resolve"]
    for name in ("/bin", "/sbin", "/lib", "/lib64"):
        path = Path(name)
        if path.is_symlink():
            cmd.extend(["--symlink", os.readlink(path), name])
        elif path.is_dir():
            cmd.extend(["--ro-bind", name, name])
    return cmd


def mount_client(cmd, agent):
    # Restrict the mount to the executable or its npm package. Never expose
    # the user's whole bin directory, home directory or benchmark checkout.
    exe = Path(shutil.which(agent)).resolve()
    target = f"{BIN}/{agent}"
    if (exe.suffix in (".js", ".mjs", ".cjs") and exe.parent.name == "bin"
            and (exe.parent.parent / "package.json").is_file()):
        node = shutil.which("node")
        if not node:
            raise ValueError(f"node is required for {exe}")
        cmd.extend(["--ro-bind", str(exe.parent.parent), "/opt/posteda-cli",
                    "--symlink", f"/opt/posteda-cli/bin/{exe.name}", target,
                    "--ro-bind", os.path.realpath(node), BIN + "/node"])
    else:
        cmd.extend(["--ro-bind", str(exe), target])


def client_settings(agent, env, private):
    key = "CODEX_HOME" if agent == "codex" else "CLAUDE_CONFIG_DIR"
    if env is not None:
        # The self-hosted launcher allocates a private client directory.
        state = Path(tempfile.mkdtemp(dir=env[key]))
        return state, state
    default = ".codex" if agent == "codex" else ".claude"
    src = Path(os.environ.get(key, Path.home() / default))
    state = private / default
    state.mkdir()
    names = ("auth.json", "config.toml") if agent == "codex" else (
        ".credentials.json", ".claude.json", "settings.json")
    for name in names:
        if (src / name).is_file():
            shutil.copyfile(src / name, state / name)
    if agent == "claude" and (Path.home() / ".claude.json").is_file():
        shutil.copyfile(Path.home() / ".claude.json", private / ".claude.json")
    return state, Path("/home/posteda") / default


@contextmanager
def task_workspace(args, kind, source, out, env=None, recorder=None):
    """No host fallback. Only this session's output persists in the benchmark."""
    cmd = filesystem()
    for system in ("/usr", "/etc", "/bin", "/lib", "/lib64", "/sbin", "/run/systemd/resolve"):
        if source.is_relative_to(system):
            raise ValueError(f"Task inputs must be outside the mounted operating system: {source}")
    # Check again at the mount boundary, including direct calls outside a queue.
    validate_output(out, source)
    out.mkdir(parents=True, exist_ok=True)
    if any(out.iterdir()):
        raise ValueError(f"Refusing to mount a nonempty output directory: {out}")
    with tempfile.TemporaryDirectory(prefix="posteda-", dir="/tmp") as name:
        root = Path(name)
        task = root / kind / source.name
        copy_inputs(kind, source, task)
        private = root / "home"
        private.mkdir()
        state, target = client_settings(args.agent, env, private)
        client = dict(os.environ if env is None else env)
        for key in ("TMPDIR", "TEMP", "TMP", "PYTHONHOME", "PYTHONPATH", "LD_LIBRARY_PATH",
                    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
                    "OLDPWD", "DOCKER_HOST", "DOCKER_CONTEXT", "SSH_AUTH_SOCK", "POSTEDA_BENCH",
                    "POSTEDA_RESPONSE_MODEL", "POSTEDA_PREDICTOR_PYTHON"):
            client.pop(key, None)
        client.update(HOME="/home/posteda", PWD=str(task), PATH=BIN + ":/usr/local/bin:/usr/bin:/bin")
        client["CODEX_HOME" if args.agent == "codex" else "CLAUDE_CONFIG_DIR"] = str(target)
        cmd.extend(["--bind", str(private), client["HOME"], "--bind", str(task), str(task),
                    "--bind", str(out), str(out), "--chdir", str(task)])
        # Codex creates its own temporary metadata mount points in the cwd.
        # Allow scratch files there while keeping the predictor reference fixed.
        for item in task.iterdir():
            cmd.extend(["--ro-bind", str(item), str(item)])
        if env is not None:
            cmd.extend(["--bind", str(state), str(target)])
        mount_client(cmd, args.agent)
        if recorder is not None:
            cmd.extend(["--ro-bind", str(recorder.resolve()), str(recorder)])
        tools = ppa_tools(args, root, task, out, cmd) if kind == "ppa" else nullcontext()
        try:
            with tools:
                yield task, client, [*cmd, "--"]
        finally:
            if env is not None and not env.get("POSTEDA_EXPORT_PENDING"):
                shutil.rmtree(state)
