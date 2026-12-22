"""Adapter for the frozen local Q1-fix10 CPU ensemble. No agent or EDA launcher."""
import hashlib
from pathlib import Path
import re
import shutil
import sys
import tempfile

from .. import InputError
from build_tasks import HINT_VARIANTS, mk_var

STAGES = ("2_1_floorplan", "3_5_place_dp", "4_1_cts", "5_1_grt", "6_report")
REPORTS = ["reports/6_finish.rpt"] + ["logs/" + s + ".json" for s in STAGES]
NETLIST = "results/1_2_yosys.v"


def checked(path):
    if path.resolve() != path or not path.is_file():
        raise InputError("The selected reference has a missing or linked input.")
    return path


def files(root):
    """Limit reads to actual design files. Reject symlinks, including parent directories."""
    paths = {}
    for name in ("src", "config"):
        folder = root / name
        if folder.resolve() != folder or not folder.is_dir():
            raise InputError("Expected ordinary source and configuration directories.")
        for path in folder.rglob("*"):
            if path.is_symlink():
                raise InputError("Linked source or configuration files are unsupported.")
            if not path.is_dir():
                paths[str(path.relative_to(root))] = checked(path)
    return paths


def copy(src, dest):
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(checked(src), dest)


def snapshot(ref, dest):
    """Stage a private flat reference from task inputs or the agent's own WORK_HOME."""
    initial = ref.name == "initial"
    root = ref.task if initial else ref.output
    paths = files(root)
    for rel, src in paths.items():
        copy(src, dest / rel)
    if initial:
        for rel in REPORTS:
            copy(root / rel, dest / rel)
        return

    # A finished flow has nested reports, logs and a mapped netlist. A flat submission
    # alone cannot anchor later predictions. Do not guess which of several runs to use.
    configs = list((dest / "config").glob("*.mk"))
    if len(configs) != 1:
        raise InputError("Expected a single design configuration.")
    text = configs[0].read_text()
    design = mk_var(text, "DESIGN_NICKNAME") or mk_var(text, "DESIGN_NAME")
    variant = mk_var(text, "FLOW_VARIANT") or "base"
    if not all(v and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", v) for v in (design, variant)):
        raise InputError("Invalid design or flow variant.")
    for rel in [NETLIST, *REPORTS]:
        kind, name = rel.split("/")
        src = root / ref.name / kind / "asap7" / design / variant / name
        copy(src, dest / rel)
        if rel == NETLIST:
            synthesized = src.stat().st_mtime_ns
        elif src.stat().st_mtime_ns < synthesized:
            raise InputError("The selected reports predate the synthesized netlist.")
    if any(src.stat().st_mtime_ns > synthesized for src in paths.values()):
        raise InputError("The selected configuration or sources changed since synthesis.")


def match_start(bank, hashes, mk, fingerprint):
    """Undo only the task builder's label redaction for a hash lookup, never for the client."""
    if mk_var(mk.read_text(), "FLOW_VARIANT") == "base":
        original = mk.read_bytes()
        for alias in HINT_VARIANTS:
            probe = dict(hashes)
            probe["config/" + mk.name] = hashlib.sha256(original.replace(b"base", alias.encode())).hexdigest()
            entry = bank.get(fingerprint(probe))
            if entry is not None:
                return entry
    raise InputError("Unsupported or changed starting circuit.")


def register_uart(model, initial_key, initial_snapshot):
    # The optional supplement is separate from the frozen evaluation bank.
    if not hasattr(model, "register_uart"):
        raise InputError("UART starting reference unavailable.")
    uart = model.register_uart()
    if initial_key != uart["key"] or (initial_snapshot is not None and any(
            hashlib.sha256((initial_snapshot / k).read_bytes()).hexdigest() != uart["reports"][k] for k in REPORTS)):
        raise InputError("UART inputs differ from the verified starting reference.")


class Predictor:
    def __init__(self, root):
        sys.path.insert(0, str(root / "full_guided_q1fix10"))
        from predict import Live
        if (root / "q1fix10_uart/reference.json").is_file() and (root / "q1fix10_uart/live_uart.py").is_file():
            from q1fix10_uart.live_uart import UARTLive
            self.model = UARTLive()
        else:
            self.model = Live()

    def predict(self, reference, candidates, targets):
        from bank import fingerprint, sha
        from react_response_q1_search.actions import Document, candidate, domain_prompt
        from react_response_q1_search.features import measured
        from react_response_q1_search.frozen import write
        with tempfile.TemporaryDirectory(prefix="predict_ppa_") as tmp:
            base = Path(tmp)
            snapshot(reference, base)
            try:
                doc = Document(base)
                ppa = measured(base)
            except (ValueError, AssertionError, KeyError, OSError) as exc:
                raise InputError("Unsupported configuration, SDC or incomplete measurement.") from exc
            first = reference.name == "initial"
            hashes = {k: sha(f) for k, f in files(base).items()}
            initial_doc = doc if first else Document(reference.task)
            initial = hashes if first else {k: sha(f) for k, f in files(reference.task).items()}
            if not first:
                self.check_context(initial_doc, doc, initial, hashes)
            initial_key = fingerprint(initial)
            if initial_doc.top == "uart":
                register_uart(self.model, initial_key, base if first else None)
            starts = self.model.bank["starting"]
            if initial_key not in starts:
                starts[initial_key] = match_start(starts, initial, initial_doc.mk_path, fingerprint)
            if starts[initial_key]["top"] != doc.top:
                raise InputError("Reference design mismatch.")
            if not candidates:
                return dict(reference_ppa=ppa, state=doc.state, supported=domain_prompt())
            states = []
            for i, edit in enumerate(candidates):
                try:
                    states.append(candidate(doc.state, edit))
                except (ValueError, AssertionError, TypeError, KeyError, OverflowError) as exc:
                    raise InputError(f"Invalid or unchanged candidate {i}. "
                                     "Use an empty candidates array to inspect supported edits.") from exc
            hashes.update({k: sha(base / k) for k in REPORTS + ([] if first else [NETLIST])})
            write(base / "reference.json", dict(state=doc.state, ppa=ppa, hashes=hashes,
                  origin="benchmark_initial_reports" if first else "explicit_successful_finish"))
            answer = self.model.response(base, states, targets, arm="risk")
            return dict(reference_ppa=ppa, units={"power": "W", "delay": "ps", "area": "um^2"},
                        predictions=[dict(index=i, **v["ppa"],
                            failure_probability=v["estimated_flow_failure_probability"],
                            closure_probability=v["estimated_probability_of_meeting_all_targets_including_flow_risk"])
                            for i, v in enumerate(answer["predictions"])])

    @staticmethod
    def check_context(original, current, initial, hashes):
        src = {k: p for k, p in initial.items() if k.startswith("src/")}
        if src != {k: h for k, h in hashes.items() if k.startswith("src/")}:
            raise InputError("Cannot predict RTL changes.")

        def fixed(doc):
            return {k: v[1] for k, v in doc.assignments.items() if k not in doc.state["config"]}
        if (fixed(original) != fixed(current) or original.clock != current.clock
                or original.static_sdc != current.static_sdc):
            raise InputError("Unsupported changes to fixed design settings or constraints.")
