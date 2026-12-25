"""Single-session, synchronous MCP stdio server. No model imports until a tool call."""
from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timezone
import importlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
import traceback

if __name__ == "__main__":
    # -I prevents importing from the task or any user-provided PYTHONPATH.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from other_special_mcps.predictor import InputError

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

# vLLM uses nested JSON schema types to decode Gemma's numeric tool arguments.
# Keep the frozen predictor responsible for ranges, geometry and unchanged edits.
NUMBER = {"type": "number"}
RECTANGLE = {"type": ["array", "null"], "items": NUMBER, "minItems": 4, "maxItems": 4}
CONFIG = {
    **{key: {"type": ["number", "null"]} for key in (
        "ABC_CLOCK_PERIOD_IN_PS", "CORE_UTILIZATION", "PLACE_DENSITY",
        "RECOVER_POWER", "SETUP_SLACK_MARGIN", "TNS_END_PERCENT")},
    **{key: {"type": ["integer", "null"]} for key in (
        "ABC_AREA", "CLUSTER_FLOPS", "GPL_ROUTABILITY_DRIVEN", "MAX_REPAIR_TIMING_ITER",
        "SKIP_LAST_GASP")},
    "ASAP7_USE_VT": {"type": ["string", "null"]},
    "SWAP_ARITH_OPERATORS": {"type": ["string", "integer", "null"], "enum": ["", 1, None]},
    "CORE_AREA": RECTANGLE,
    "DIE_AREA": RECTANGLE,
    "CORE_MARGIN": {**RECTANGLE, "type": ["number", "array", "null"]},
}
DELAY = {
    "type": ["object", "null"], "additionalProperties": False,
    "required": ["value", "mode", "scope", "minmax", "edge"],
    "properties": {"value": NUMBER, **{key: {"type": "string"}
                                      for key in ("mode", "scope", "minmax", "edge")}},
}
SDC = {"period": NUMBER, "input_delay": DELAY, "output_delay": DELAY}
EDIT = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "config": {"type": "object", "additionalProperties": False, "properties": CONFIG},
        "sdc": {"type": "object", "additionalProperties": False, "properties": SDC},
    },
}
TOOL = {
    "name": "predict_ppa",
    "description": (
        "Predict power (W), effective period (ps), die area (um^2), flow failure probability "
        "and target closure probability for config and SDC edits to a measured design. "
        "Candidate results are model estimates. The tool does not run EDA on candidates. "
        "Each call uses 'initial' (the original task, by default) "
        "or the WORK_HOME name of a completed run, such as 'orfs2'. Supply 1-10 independent "
        "candidates relative to that reference. Omit unchanged keys. One candidate could be "
        "{\"config\":{\"CORE_UTILIZATION\":35},\"sdc\":{\"period\":230}}. "
        "An empty candidates array returns the measured reference and supported settings."
    ),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["candidates"],
        "properties": {
            "reference": {
                "type": "string", "default": "initial",
                "description": (
                    "Omitting reference selects the original task on every call. For a later "
                    "successful ORFS finish, supply the WORK_HOME directory name directly under "
                    "this task's output directory. A finish may include modified RTL. The "
                    "configuration and RTL must still match that run. Absolute and nested "
                    "paths are unsupported."
                ),
            },
            "candidates": {
                "type": "array", "maxItems": 10,
                "items": EDIT,
            },
        },
    },
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
}


@dataclass(frozen=True)
class Reference:
    task: Path
    output: Path
    name: str


def targets(task):
    """Only the public brief supplies limits. Include the already-satisfied constraints."""
    brief = (task / "prompt.txt").read_text(encoding="utf-8").split("## Files", 1)[0]
    limits = dict(power=None, delay=None, area=None)
    for line in brief.splitlines():
        if not line.startswith(("Target ", "- Keep ")):
            continue
        match = re.match(r"(?:Target |\- Keep )(power|area|effective_period):?\s*<=\s*"
                         r"(\S+)\s+(W|um\^2|ps)(?:\s|$)", line)
        if not match:
            raise InputError("Cannot read all target limits from the task brief.")
        key, value, unit = match.groups()
        if key != {"W": "power", "ps": "effective_period", "um^2": "area"}[unit]:
            raise InputError("Inconsistent target units.")
        key = "delay" if key == "effective_period" else key
        if limits[key] is not None or not math.isfinite(float(value)) or float(value) <= 0:
            raise InputError("Invalid or duplicated task limit.")
        limits[key] = float(value)
    if not any(limits.values()):
        raise InputError("No PPA target found in the task brief.")
    return limits


def normalize_edit(value, schema):
    """Recover quoted numbers from clients that ignore types. Preserve the raw audit log."""
    if isinstance(value, dict) and "properties" in schema:
        return {k: normalize_edit(v, schema["properties"].get(k, {})) for k, v in value.items()}
    if isinstance(value, list) and "items" in schema:
        return [normalize_edit(v, schema["items"]) for v in value]
    types = schema.get("type", ())
    if not ("number" in types or "integer" in types):
        return value
    if (value is None and "null" in types) or (value == "" and "string" in types):
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?", value):
        value = float(value)
        if value.is_integer():
            value = int(value)
    if type(value) not in (int, float) or (type(value) is float and not math.isfinite(value)):
        raise InputError("Use finite JSON numbers for numeric settings.")
    return value


def validate(args):
    if not isinstance(args, dict) or set(args) - {"reference", "candidates"}:
        raise InputError("Provide candidates and optionally reference.")
    name = args.get("reference", "initial")
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", name):
        raise InputError("Use initial or a single WORK_HOME directory name.")
    items = args.get("candidates")
    if not isinstance(items, list) or len(items) > 10:
        raise InputError("Supply at most 10 candidates as an array.")
    for i, item in enumerate(items):
        if (not isinstance(item, dict) or set(item) - {"config", "sdc"}
                or not any(item.values()) or not all(isinstance(v, dict) for v in item.values())):
            raise InputError(f"Candidate {i} needs config or sdc edit objects only.")
    return name, [normalize_edit(item, EDIT) for item in items]


class Session:
    def __init__(self, backend, root, task, output):
        self.backend, self.root = backend, root
        self.task, self.output = task, output
        self.model = None

    def call(self, params):
        started = time.monotonic()
        failed = False
        args = params.get("arguments", {})
        try:
            if params.get("name") != TOOL["name"]:
                raise InputError("Unknown tool.")
            name, candidates = validate(args)
            limits = targets(self.task)
            if self.model is None:
                if not re.fullmatch(r"[a-z][a-z0-9_]*", self.backend):
                    raise InputError("Invalid predictor name.")
                module = importlib.import_module("other_special_mcps.predictor.backends." + self.backend)
                self.model = module.Predictor(self.root)
            ref = Reference(self.task, self.output, name)
            result = self.model.predict(ref, candidates, limits)
            payload = dict(backend=self.backend, reference=name, targets=limits, **result)
            text = json.dumps(payload, allow_nan=False)
        except InputError as exc:
            failed = True
            text = str(exc)
        except Exception:
            # Keep paths, library exceptions and model internals out of model messages.
            traceback.print_exc(file=sys.stderr)
            failed = True
            text = "Predictor unavailable for this input."
        event = dict(utc=datetime.now(timezone.utc).isoformat(), backend=self.backend,
                     elapsed_s=round(time.monotonic() - started, 4), arguments=args,
                     error=failed, result=text if failed else json.loads(text))
        # The result root is assigned by the launcher, outside the submitted design.
        if self.output.resolve() != self.output:
            raise InputError("Output directory was replaced.")
        fd = os.open(self.output / "predictor.jsonl", os.O_WRONLY | os.O_APPEND |
                     os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as log:
            log.write(json.dumps(event) + "\n")
        return {"content": [{"type": "text", "text": text}], "isError": failed}

    def handle(self, msg):
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return error(None, -32600, "Invalid request")
        if "id" not in msg:
            return None  # MCP notifications have no response.
        request_id, method, params = msg["id"], msg.get("method"), msg.get("params", {})
        if not isinstance(params, dict):
            return error(request_id, -32602, "Invalid parameters")
        if method == "initialize":
            version = params.get("protocolVersion")
            result = {"protocolVersion": version if version in PROTOCOLS else PROTOCOLS[0],
                      "capabilities": {"tools": {}},
                      "serverInfo": {"name": "ppa", "version": "1.0.0"}}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [TOOL]}
        elif method == "tools/call":
            result = self.call(params)
        else:
            return error(request_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}


def error(request_id, code, text):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": text}}


def main():
    for name in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
        os.environ[name] = "2"
    session = Session(sys.argv[1], *map(Path, sys.argv[2:]))
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            reply = error(None, -32700, "Invalid JSON")
        else:
            try:
                with redirect_stdout(sys.stderr):
                    reply = session.handle(msg)
            except Exception:
                traceback.print_exc(file=sys.stderr)
                reply = error(msg.get("id"), -32603, "Predictor call failed")
        if reply is not None:
            print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
