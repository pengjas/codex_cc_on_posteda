"""Adapter for the frozen local Q1-fix10 CPU ensemble. No agent or EDA launcher."""
import hashlib
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

from .. import InputError
from ..reference_features import MappedCache, NETLIST, generic_features, initial_netlist
from build_tasks import HINT_VARIANTS, mk_var

STAGES = ("2_1_floorplan", "3_5_place_dp", "4_1_cts", "5_1_grt", "6_report")
REPORTS = ["reports/6_finish.rpt"] + ["logs/" + s + ".json" for s in STAGES]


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
    src = checked(src)
    before = src.stat()
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dest)
    after = checked(src).stat()
    if (before.st_ino, before.st_ctime_ns, before.st_size) != (after.st_ino, after.st_ctime_ns, after.st_size):
        raise InputError("Reference files changed during inspection.")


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
    results = root / ref.name / "results" / "asap7" / design / variant
    # In Q1, clock_period.txt is a prerequisite of RTL canonicalization. An edit
    # while Yosys is running can predate the final netlist but still be stale.
    cutoff = synthesized
    for artifact in ("clock_period.txt", "1_1_yosys_canonicalize.rtlil"):
        path = results / artifact
        if path.exists():
            cutoff = min(cutoff, checked(path).stat().st_mtime_ns)
    parents = {p.parent for p in paths.values()} | {root / "src", root / "config"}
    for path in (*paths.values(), *parents):
        stat = path.stat()
        if max(stat.st_mtime_ns, stat.st_ctime_ns) > cutoff:
            raise InputError("The selected inputs changed after synthesis started.")
    if files(root) != paths or any(checked(src).read_bytes() != (dest / k).read_bytes()
                                   for k, src in paths.items()):
        raise InputError("Reference inputs changed during inspection.")
    return results


def check_changed_finish(doc, results):
    """Cross-check a changed design against its own ORFS artifacts, without synthesis."""
    reports = results.parents[3] / "reports" / results.relative_to(results.parents[2])
    if checked(results / "1_2_yosys.sdc").read_bytes() != doc.sdc_path.read_bytes():
        raise InputError("The SDC differs from the selected synthesis input.")
    stat = checked(reports / "synth_stat.txt").read_text()
    check = checked(reports / "synth_check.txt").read_text()
    if "Found and reported 0 problems." not in check:
        raise InputError("The measured RTL did not pass the synthesis check.")
    netlist = (doc.root / NETLIST).read_text()
    instances = Counter(re.findall(r"^\s*(\w+_ASAP7_\w+)\s+\S+\s*\(", netlist, re.M))
    reported = Counter()
    for n, name in re.findall(r"^\s*(\d+)\s+\S+\s+(\w+_ASAP7_\w+)\s*$", stat, re.M):
        reported[name] += int(n)
    if (not instances or instances != reported
            or not re.search(rf"^\s*=== {re.escape(doc.top)} ===\s*$", stat, re.M)):
        raise InputError("The mapped netlist differs from the synthesis report.")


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
        self.cache = root / "q1fix10_references"
        self.private = None
        if (root / "q1fix10_uart/reference.json").is_file() and (root / "q1fix10_uart/live_uart.py").is_file():
            from q1fix10_uart.live_uart import UARTLive as Live

        class SessionModel(MappedCache, Live):
            pass

        self.model = SessionModel()

    def identify(self, reference, doc, hashes, results):
        """Inspect measured state without running feature extraction."""
        from bank import fingerprint, sha
        from react_response_q1_search.actions import Document
        first = reference.name == "initial"
        original = doc if first else Document(reference.task)
        initial = hashes if first else {k: sha(f) for k, f in files(reference.task).items()}
        if not first:
            self.check_context(original, doc)
        if doc.top == "ethmac":
            raise InputError("Multiple clocks are unsupported.")
        key = fingerprint(initial)
        starts = self.model.bank["starting"]
        if doc.top == "uart" and hasattr(self.model, "register_uart"):
            uart = self.model.register_uart()
            if key == uart["key"]:
                register_uart(self.model, key, doc.root if first else None)
        if key not in starts:
            try:
                starts[key] = match_start(starts, initial, original.mk_path, fingerprint)
            except InputError:
                pass  # The exact task may postdate the frozen reference bank.
        if key in starts and starts[key]["top"] != doc.top:
            raise InputError("Reference design mismatch.")

        def rtl(items):
            return {k: h for k, h in items.items() if k.startswith("src/")}

        changed = rtl(hashes) != rtl(initial)
        if changed:
            check_changed_finish(doc, results)
        return key, changed

    @contextmanager
    def prepare(self, reference, doc, hashes, key, changed):
        """Bind the frozen predictor to this measured state for one request."""
        from bank import fingerprint, source
        src = fingerprint(source(dict(hashes=hashes)))
        bank = self.model.bank["generic"]
        old = bank.get(src)
        dynamic = changed or key not in self.model.bank["starting"] or old is None
        if dynamic:
            try:
                if changed and self.private is None:
                    self.private = tempfile.TemporaryDirectory(prefix="ppa_session_features_")
                cache = Path(self.private.name) if changed else self.cache
                fresh = generic_features(doc, hashes, cache)
                if reference.name == "initial":
                    initial_netlist(doc, reference.task, key, self.cache)
            except InputError:
                raise
            except (OSError, ValueError, KeyError, AssertionError, TypeError, IndexError,
                    subprocess.SubprocessError) as exc:
                raise InputError("Reference features unavailable or incompatible with the pinned tools.") from exc
            bank[src] = fresh
        try:
            yield
        finally:
            if dynamic:
                if old is None:
                    del bank[src]
                else:
                    bank[src] = old

    def predict(self, reference, candidates, targets):
        from bank import sha
        from react_response_q1_search.actions import Document, candidate, domain_prompt
        from react_response_q1_search.features import measured
        from react_response_q1_search.frozen import write
        with tempfile.TemporaryDirectory(prefix="predict_ppa_") as tmp:
            base = Path(tmp)
            results = snapshot(reference, base)
            try:
                doc = Document(base)
                ppa = measured(base)
            except (ValueError, AssertionError, KeyError, OSError) as exc:
                raise InputError("Unsupported configuration, SDC or incomplete measurement.") from exc
            first = reference.name == "initial"
            hashes = {k: sha(f) for k, f in files(base).items()}
            key, changed = self.identify(reference, doc, hashes, results)
            if not candidates:
                return dict(reference_ppa=ppa, state=doc.state, supported=domain_prompt())
            states = []
            for i, edit in enumerate(candidates):
                try:
                    states.append(candidate(doc.state, edit))
                except (ValueError, AssertionError, TypeError, KeyError, OverflowError) as exc:
                    raise InputError(f"Invalid or unchanged candidate {i}. "
                                     "Use an empty candidates array to inspect supported edits.") from exc
            with self.prepare(reference, doc, hashes, key, changed):
                origin = "benchmark_initial_reports" if first else "explicit_successful_finish"
                if (base / NETLIST).exists():
                    hashes[NETLIST] = sha(base / NETLIST)
                    if first:
                        origin = "rebuilt_initial_netlist"
                hashes.update({k: sha(base / k) for k in REPORTS})
                write(base / "reference.json", dict(state=doc.state, ppa=ppa, hashes=hashes, origin=origin))
                answer = self.model.response(base, states, targets, arm="risk")
            return dict(reference_ppa=ppa, units={"power": "W", "delay": "ps", "area": "um^2"},
                        predictions=[dict(index=i, **v["ppa"],
                            failure_probability=v["estimated_flow_failure_probability"],
                            closure_probability=v["estimated_probability_of_meeting_all_targets_including_flow_risk"])
                            for i, v in enumerate(answer["predictions"])])

    @staticmethod
    def check_context(original, current):
        def fixed(doc):
            # Thread count is a run setting. It never changes the elaboration inputs.
            return {k: v[1] for k, v in doc.assignments.items()
                    if k not in doc.state["config"] and k != "NUM_CORES"}
        if (fixed(original) != fixed(current) or original.clock != current.clock
                or original.static_sdc != current.static_sdc):
            raise InputError("Unsupported changes to fixed design settings or constraints.")
