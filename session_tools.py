"""Session-local Docker and stdio MCP clients. Never forward a Docker socket."""
import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import select
import socket
import socketserver
import subprocess
import sys
import threading
import uuid

SOCKET = "/run/posteda/tools.sock"
RELAY = "/run/posteda/relay.py"


def client():
    """Relay Docker output and exit status, or bidirectional MCP messages."""
    mcp = sys.argv[0] == RELAY
    with socket.socket(socket.AF_UNIX) as conn:
        try:
            conn.connect(SOCKET)
        except PermissionError:
            sys.exit("Session socket blocked. For Codex PPA runs use --ppa-full-access.")
        conn.sendall(json.dumps(["predictor"] if mcp else sys.argv[1:]).encode() + b"\n")
        if mcp:
            readers = [conn, 0]
            while True:
                ready = select.select(readers, [], [])[0]
                if 0 in ready:
                    data = os.read(0, 65536)
                    if data:
                        conn.sendall(data)
                    else:
                        conn.shutdown(socket.SHUT_WR)
                        readers.remove(0)
                if conn in ready:
                    data = conn.recv(65536)
                    if not data:
                        return 0
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()
        # The final byte is the Docker exit status.
        last = b""
        while data := conn.recv(65536):
            data = last + data
            last = data[-1:]
            sys.stdout.buffer.write(data[:-1])
            sys.stdout.buffer.flush()
        return last[0] if last else 125


if __name__ == "__main__":
    sys.exit(client())

# The relay inside a session only needs client() and the standard library.
from orfs import IMAGE, orfs_command


class Options(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def docker_command(argv, out, prefix):
    """Construct a new command from validated options, never execute supplied host flags."""
    if not argv:
        raise ValueError("Expected docker run, ps, logs, wait or stop")
    op, *args = argv
    parser = Options(add_help=False, allow_abbrev=False)
    if op == "ps":
        parser.add_argument("-a", "--all", action="store_true")
        parser.add_argument("-q", "--quiet", action="store_true")
        parser.add_argument("-f", "--filter", action="append", default=[])
        parser.add_argument("--format")
        opts = parser.parse_args(args)
        if any(not f.startswith(("name=", "status=")) for f in opts.filter):
            raise ValueError("Only name and status filters are supported")
        cmd = ["docker", "ps", "--filter", "label=posteda.session=" + prefix]
        if opts.all:
            cmd.append("--all")
        if opts.quiet:
            cmd.append("--quiet")
        for item in opts.filter:
            cmd.append("--filter=" + item)
        if opts.format:
            cmd.append("--format=" + opts.format)
        return cmd
    if op in ("stop", "wait", "logs", "rm"):
        if op == "logs":
            parser.add_argument("-f", "--follow", action="store_true")
            parser.add_argument("--tail", type=int)
        if op == "rm":
            parser.add_argument("-f", "--force", action="store_true")
        parser.add_argument("name")
        opts = parser.parse_args(args)
        name = opts.name.removeprefix(prefix)
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name):
            raise ValueError("Use a session container name")
        cmd = ["docker", op]
        if op == "logs":
            if opts.follow:
                cmd.append("--follow")
            if opts.tail is not None:
                cmd.append(f"--tail={opts.tail}")
        if op == "rm" and opts.force:
            cmd.append("--force")
        return [*cmd, prefix + name]
    if op != "run":
        raise ValueError("Only ORFS run, ps, logs, wait, stop and rm are supported")
    parser.add_argument("--rm", action="store_true")
    parser.add_argument("-d", "--detach", action="store_true")
    parser.add_argument("--name", default=uuid.uuid4().hex)
    parser.add_argument("-u", "--user", default=f"{os.getuid()}:{os.getgid()}")
    parser.add_argument("-v", "--volume", required=True, action="append")
    parser.add_argument("--network", default="none")
    parser.add_argument("--pull", default="never")
    parser.add_argument("-w", "--workdir")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    opts = parser.parse_args(args)
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", opts.name):
        raise ValueError("Invalid container name")
    uid = f"{os.getuid()}:{os.getgid()}"
    if (opts.user != uid or opts.network != "none" or opts.pull != "never"
            or opts.command[:1] != [IMAGE] or ":" in str(out)
            or opts.volume not in ([f"{out}:/work"], [f"{out}:/work:rw"])):
        raise ValueError(f"Use the task's docker run example with {IMAGE} and its output mount")
    cmd = ["docker", "run", "--rm", "--pull=never", "--network=none", "--cap-drop=ALL",
           "--security-opt=no-new-privileges", "--label=posteda.session=" + prefix,
           "--name", prefix + opts.name, "--user", uid, "--volume", f"{out}:/work"]
    if opts.detach:
        cmd.append("--detach")
    if opts.workdir:
        cmd.append("--workdir=" + opts.workdir)
    return cmd + orfs_command(opts.command[1:], name=opts.name)


class Request(socketserver.BaseRequestHandler):
    def handle(self):
        conn, server = self.request, self.server
        try:
            with conn.makefile("rb", buffering=0) as stream:
                line = stream.readline(131072)
            if not line.endswith(b"\n"):
                raise ValueError("Invalid or oversized request")
            argv = json.loads(line)
            if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv):
                raise ValueError("Expected an argument list")
            mcp = argv == ["predictor"] and server.predictor is not None
            cmd = server.predictor if mcp else docker_command(argv, server.out, server.prefix)
            with server.lock:
                if server.closing:
                    return
                proc = subprocess.Popen(cmd, cwd="/", stdin=conn if mcp else subprocess.DEVNULL,
                                        stdout=conn, stderr=None if mcp else subprocess.STDOUT)
                server.active.add(proc)
                if not mcp and cmd[1] == "run":
                    server.names.add(cmd[cmd.index("--name") + 1])
            rc = proc.wait()
            with server.lock:
                server.active.discard(proc)
                if (not mcp and cmd[1] == "run" and "--detach" not in cmd[:cmd.index(IMAGE)]
                        and rc >= 0 and rc != 125):
                    server.names.discard(cmd[cmd.index("--name") + 1])
            if not mcp:
                conn.sendall(bytes([rc & 255]))
        except (ValueError, OSError) as exc:
            try:
                conn.sendall(f"PostEDA: {exc}\n".encode() + bytes([125]))
            except OSError:
                pass


@contextmanager
def ppa_tools(args, root, task, out, mounts):
    """Expose a task-scoped interface, including to full-access Codex sessions."""
    relay = root / "relay.py"
    relay.write_text("#!/usr/bin/python3 -I\n" + Path(__file__).read_text())
    relay.chmod(0o700)
    mounts.extend(["--ro-bind", str(relay), "/usr/bin/docker",
                   "--ro-bind", str(root / "tools.sock"), SOCKET])
    with socketserver.ThreadingUnixStreamServer(str(root / "tools.sock"), Request) as server:
        server.prefix = "posteda-" + uuid.uuid4().hex + "-"
        server.out = out
        server.predictor = None
        if getattr(args, "predictor", None):
            from other_special_mcps.predictor import server_command
            server.predictor = server_command(args, task, out)
            mounts.extend(["--ro-bind", str(relay), RELAY])
        server.lock = threading.Lock()
        server.closing = False
        server.active, server.names = set(), set()
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join()
            with server.lock:
                server.closing = True
                for proc in server.active:
                    proc.kill()
                names = list(server.names)
            if names:
                subprocess.run(["docker", "rm", "-f", *names], stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
