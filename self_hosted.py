"""Run the installed clients against one self-hosted model, with private CLI state."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from task_queue import agent_options, prompt


def server_root(url):
    """Accept the server root or an OpenAI-style API base, including a proxy prefix."""
    parts = urlsplit(url)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.query or parts.fragment or any(c.isspace() for c in url)):
        raise ValueError("Use an HTTP(S) server URL without credentials, query or fragment")
    if parts.hostname in ("api.openai.com", "api.anthropic.com", "chatgpt.com"):
        raise ValueError("Use your self-hosted inference endpoint")
    return url.rstrip("/").removesuffix("/v1")


def select_model(root, model, token):
    """Check the serving name before creating any task output."""
    request = Request(root + "/v1/models")
    request.add_unredirected_header("Authorization", "Bearer " + token)
    try:
        with urlopen(request, timeout=10) as response:
            names = [row["id"] for row in json.load(response)["data"]]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ValueError(f"Cannot list models on {root}: {exc}") from exc
    if not model and len(names) == 1:
        model = names[0]
    if not isinstance(model, str) or not model or model.startswith("-") or model not in names:
        raise ValueError(f"Select a served model with --model. Available models: {names}")
    return model


def client_env(agent, root, model, home):
    # Never inherit a cloud API key, OAuth token or third-party provider switch.
    env = {k: v for k, v in os.environ.items() if not k.startswith(
        ("OPENAI_", "CODEX_", "ANTHROPIC_", "CLAUDE_", "CLAUDECODE", "VLLM_API_KEY",
         "POSTEDA_EXPORT_PENDING"))}
    token = os.environ.get("VLLM_API_KEY") or "local"
    if agent == "codex":
        env.update(CODEX_HOME=str(home), VLLM_API_KEY=token)
    else:
        env.update(CLAUDE_CONFIG_DIR=str(home), ANTHROPIC_BASE_URL=root,
                   ANTHROPIC_AUTH_TOKEN=token,
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                   CLAUDE_CODE_DISABLE_AUTO_MEMORY="1", CLAUDE_CODE_SUBAGENT_MODEL=model,
                   ANTHROPIC_DEFAULT_HAIKU_MODEL=model, ANTHROPIC_DEFAULT_SONNET_MODEL=model,
                   ANTHROPIC_DEFAULT_OPUS_MODEL=model)
    return env


def local_session(args, plan, runner):
    """Keep client credentials, defaults and sessions separate from normal launches."""
    root = args.base_url
    args.model = select_model(root, args.model, os.environ.get("VLLM_API_KEY") or "local")
    print(f"Self-hosted {args.agent} using {args.model} at {root}", flush=True)
    # Codex cannot install its helper binaries in the system temp directory.
    cache = Path.home() / ".cache" / "posteda"
    cache.mkdir(mode=0o700, parents=True, exist_ok=True)
    home = tempfile.mkdtemp(prefix=args.agent + "-", dir=cache)
    env = client_env(args.agent, root, args.model, home)
    try:
        return runner(args, plan, env)
    finally:
        # Keep the private originals available if the recorder could not export a session.
        if env.get("POSTEDA_EXPORT_PENDING"):
            print(f"Transcript export incomplete. Private client state retained in {home}", file=sys.stderr)
        else:
            shutil.rmtree(home)


def local_command(args, kind, task, out, *, interactive, isolated=False):
    instructions = prompt(task, out)
    predictor_options = []
    if kind == "ppa" and getattr(args, "predictor", None):
        from other_special_mcps.predictor import CLAUDE_TOOL, client_options
        predictor_options = client_options(args, task, out, isolated=isolated)
        if args.predictor_guidance:
            instructions += "\n\n" + args.predictor_guidance
    if args.agent == "codex":
        provider = ('model_providers.posteda={name="vLLM",wire_api="responses",'
                    'env_key="VLLM_API_KEY",base_url=' + json.dumps(args.base_url + "/v1") + '}')
        cmd = ["codex", "--no-daemon"] if interactive else ["codex", "exec", "--json", "--skip-git-repo-check"]
        cmd += ["-c", 'model_provider="posteda"', "-c", provider, "-c", 'web_search="disabled"',
                "-c", "analytics.enabled=false", "-c", "check_for_update_on_startup=false"]
        if not (kind == "ppa" and args.ppa_full_access):
            cmd += ["--sandbox", "workspace-write"]
        if not interactive:
            # Do not delegate reviews to a separate model.
            cmd += ["-c", 'approval_policy="never"']
    else:
        cmd = ["claude", "--strict-mcp-config", "--setting-sources", "",
               "--disallowedTools", "WebSearch,WebFetch"]
        if interactive:
            cmd += ["--permission-mode", "manual"]
        else:
            allowed = "Read,Glob,Grep,Write,Edit"
            if predictor_options:
                allowed += "," + CLAUDE_TOOL
            if args.allow_bash:
                allowed += ",Bash"
            cmd += ["--print", "--verbose", "--output-format", "stream-json",
                    "--permission-mode", "dontAsk", "--allowedTools", allowed]
    return [*cmd, *predictor_options, *agent_options(args, kind), "--add-dir", str(out), "--", instructions]


def transcript_files(agent, env):
    if agent == "codex":
        return set((Path(env["CODEX_HOME"]) / "sessions").rglob("rollout-*.jsonl"))
    return set((Path(env["CLAUDE_CONFIG_DIR"]) / "projects").glob("*/*.jsonl"))


def interactive_session(args, kind, task, out, env, client, prefix):
    """Export directly after exit, even when the user has no trusted SessionEnd hook."""
    out.mkdir(parents=True, exist_ok=True)
    cmd = local_command(args, kind, task, out, interactive=True, isolated=True)
    before = transcript_files(args.agent, client)
    try:
        return subprocess.run([*prefix, *cmd], cwd=task, env=client).returncode
    finally:
        # Ignore subagent transcripts. Only export a new file with this task's prompt.
        new = transcript_files(args.agent, client) - before
        if new:
            env["POSTEDA_EXPORT_PENDING"] = "1"
        exported = False
        marker = json.dumps(cmd[-1], ensure_ascii=False)[1:-1].encode()
        for path in new:
            if path.resolve() != path or not path.is_file():
                continue
            with path.open("rb") as source:
                if not any(marker in line for line in source):
                    continue
            recorder = Path(__file__).with_name("posteda-record")
            subprocess.run([sys.executable, recorder, "--save"],
                           input=json.dumps({"transcript_path": str(path)}), text=True,
                           env=dict(client, POSTEDA_RECORD_DIR=str(out)), check=True)
            exported = True
        if exported:
            env.pop("POSTEDA_EXPORT_PENDING", None)
