"""Per-invocation MCP settings for the two self-hosted clients."""
import json
import os
from pathlib import Path
import re

HERE = Path(__file__).resolve().parent
BACKENDS = HERE / "backends"
CLAUDE_TOOL = "mcp__ppa__predict_ppa"


class InputError(ValueError):
    """A problem safe to describe to the calling model."""


def configure(args):
    """Resolve trusted launcher inputs once, before creating any task outputs."""
    if args.predictor is None:
        if args.predictor_prompt:
            raise ValueError("--predictor-prompt requires --predictor")
        return
    if not args.base_url:
        raise ValueError("--predictor requires a self-hosted session")
    if not re.fullmatch(r"[a-z][a-z0-9_]*", args.predictor) or not (
            BACKENDS / (args.predictor + ".py")).is_file():
        raise ValueError(f"Unknown predictor {args.predictor!r}. Check {BACKENDS}")
    default = HERE.parents[3] / "dac27" / "ppa_agent" / "response_model"
    args.response_model = Path(os.environ.get("POSTEDA_RESPONSE_MODEL", default)).expanduser().resolve()
    # Preserve the venv executable symlink. Resolving it loses its site-packages.
    python = Path(os.environ.get("POSTEDA_PREDICTOR_PYTHON",
                                 args.response_model / ".venv/bin/python")).expanduser().absolute()
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError(f"Missing predictor Python {python}. Set POSTEDA_RESPONSE_MODEL or POSTEDA_PREDICTOR_PYTHON")
    args.predictor_python = str(python)
    args.predictor_guidance = ""
    if args.predictor_prompt:
        path = args.predictor_prompt.expanduser().resolve()
        text = path.read_text(encoding="utf-8").strip()
        if not text or "\0" in text:
            raise ValueError(f"Invalid predictor prompt {path}")
        args.predictor_guidance = text


def server_command(args, task, out):
    """The server gets its task boundaries from the launcher, never from tool arguments."""
    command = args.predictor_python
    argv = ["-I", "-B", str(HERE / "server.py"), args.predictor,
            str(args.response_model), str(task), str(out)]
    return [command, *argv]


def client_options(args, task, out, *, isolated=False):
    if isolated:
        from session_tools import RELAY
        command, argv = "/usr/bin/python3", ["-I", "-B", RELAY]
    else:
        command, *argv = server_command(args, task, out)
    if args.agent == "codex":
        # One TOML value. No user or repository configuration files are written.
        config = ("mcp_servers.ppa={command=" + json.dumps(command, ensure_ascii=False)
                  + ",args=" + json.dumps(argv, ensure_ascii=False)
                  + ",required=true,startup_timeout_sec=30,tool_timeout_sec=900}")
        return ["-c", config]
    server = {"type": "stdio", "alwaysLoad": True, "command": command, "args": argv}
    return ["--mcp-config", json.dumps({"mcpServers": {"ppa": server}})]
