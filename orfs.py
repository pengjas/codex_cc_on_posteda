"""Shared OpenROAD image and per-container execution limit."""

IMAGE = "posteda-bench/orfs:e19b7a517"
OPENROAD_TIMEOUT = 5 * 60 * 60
TIMEOUT_MESSAGE = "it has exceeded 5hours limitation for execution."
TIMEOUT_LOG = "/work/openroad-timeouts.log"

# Run as PID 1 in the pinned image. This also covers docker run -d and a
# disconnected client. When PID 1 exits, Docker tears down all descendants.
_SUPERVISOR = """
import os, signal, subprocess, sys

seconds, message, log, name, *cmd = sys.argv[1:]
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
try:
    rc = subprocess.run(cmd, timeout=float(seconds)).returncode
except subprocess.TimeoutExpired:
    line = f"OpenROAD [{name}] {message}"
    print(line, file=sys.stderr, flush=True)
    if log:
        try:
            fd = os.open(log, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            with os.fdopen(fd, "w") as f:
                print(line, file=f)
        except OSError as exc:
            print(exc, file=sys.stderr)
    sys.exit(124)
sys.exit(rc if rc >= 0 else 128 - rc)
"""


def orfs_command(command, *, name=None):
    """Pass the original arguments verbatim. Only agent runs have a writable output root."""
    return [IMAGE, "/usr/bin/python3", "-I", "-B", "-c", _SUPERVISOR,
            str(OPENROAD_TIMEOUT), TIMEOUT_MESSAGE, TIMEOUT_LOG if name else "",
            name or "verification", *(command or ["/bin/bash"])]
