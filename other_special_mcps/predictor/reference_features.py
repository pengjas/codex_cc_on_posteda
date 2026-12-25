"""CPU reference preprocessing. Never synthesize a proposed edit or run an agent Makefile."""
from contextlib import contextmanager, suppress
import fcntl
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import uuid

from . import InputError

REVISION = "e19b7a5176e45bae645ba2d5b46f4457e8913b1c"
NETLIST = "results/1_2_yosys.v"
CHECKS = ("synth_stat.txt", "synth_check.txt")


def run_tools(image, mounts, output, argv):
    """Read only staged sources and the pinned tool inputs. No shell expansion of task values."""
    name = "ppa-reference-" + uuid.uuid4().hex
    cmd = ["docker", "run", "--rm", "--name", name, "--pull=never", "--network=none",
           "--cpus=1", "--memory=4g", "--pids-limit=256", "--cap-drop=ALL",
           "--security-opt=no-new-privileges", "--user", f"{os.getuid()}:{os.getgid()}"]
    for src, dest in mounts:
        cmd += ["--mount", f"type=bind,source={src},target={dest},readonly"]
    cmd += ["--mount", f"type=bind,source={output},target=/out", image,
            "bash", "-ec", 'source /OpenROAD-flow-scripts/env.sh >/dev/null; exec "$@"', "bash", *argv]
    try:
        ret = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=300)
    except subprocess.TimeoutExpired:
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["docker", "stop", "-t", "2", name], capture_output=True, timeout=15)
        raise InputError("Reference preprocessing timed out.") from None
    if ret.returncode:
        raise InputError("Reference preprocessing failed. The pinned tool image or RTL may be unsupported.")


@contextmanager
def cache_entry(cache, kind, key):
    """Serialize identical initial builds and publish a complete directory atomically."""
    parent = cache / kind
    parent.mkdir(mode=0o700, exist_ok=True, parents=True)
    dest = parent / key
    with (parent / (key + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if dest.exists():
            yield dest, False
            return
        with tempfile.TemporaryDirectory(dir=parent) as tmp:
            fresh = Path(tmp) / "entry"
            fresh.mkdir()
            yield fresh, True
            fresh.rename(dest)


def basename(value):
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", value):
        raise InputError("Unsupported reference file or design name.")
    return value


def source_script(doc):
    """Use the same sorted sources, defines, parameterization and libraries as Q1."""
    from react_response_q1_search.features import source_files
    from react_response_q1_search.graph_sources import frontend, PLATFORM
    from bank import sha

    params = (doc.value("VERILOG_TOP_PARAMS") or "").split()
    if len(params) % 2 or any(not re.fullmatch(r"[\w.+-]+", p) for p in params):
        raise InputError("Invalid RTL parameters.")
    if doc.top == "uart" and doc.value("SYNTH_HDL_FRONTEND") == "slang":
        if (params != ["DATA_WIDTH", "8"] or doc.value("SYNTH_BLACKBOXES") != "dummy"
                or doc.value("VERILOG_FILES") != "$(sort $(wildcard $(DESIGN_HOME)/src/$(DESIGN_NICKNAME)/*.v))"
                or any(doc.value(k) for k in ("SYNTH_DEFINES", "VERILOG_DEFINES", "VERILOG_INCLUDE_DIRS"))):
            raise InputError("Unsupported UART frontend settings.")
        rtl = " ".join("/work/src/" + basename(p.name) for p in sorted((doc.root / "src").glob("*.v")))
        gate = PLATFORM / "yoSys/cells_clkgate_SL.v"
        prefix = ("plugin -i slang; read_slang -j 1 -D SYNTHESIS --keep-hierarchy --compat=vcs "
                  f"--ignore-assertions --top uart {rtl} /platform/yoSys/{gate.name} "
                  "-G DATA_WIDTH=8 --blackboxed-module dummy; setattr -unset init; hierarchy -check -top uart; ")
        mounts, provenance = [(PLATFORM, "/platform")], {"slang_clock_gate": sha(gate)}
    else:
        files, inc = source_files(doc)
        if doc.top == "float_multi":
            # The historical extractor has a checksum-specific exception for ten
            # conflicting drivers. Every new multiplier must pass the full check.
            if params or inc or doc.value("ADDITIONAL_LIBS") or any(p.parent != doc.root / "src" for p in files):
                raise InputError("Unsupported multiplier frontend settings.")
            rtl = " ".join("/work/src/" + basename(p.name) for p in files)
            prefix, mounts, provenance = f"read_verilog -sv {rtl}; hierarchy -check -top float_multi; ", [], {}
        else:
            prefix, mounts, provenance = frontend(doc, files, inc, params)
    script = prefix + f"synth -flatten -top {doc.top}; check -assert; write_json /out/gate.json"
    return script, [(doc.root / "src", "/work/src"), *mounts], provenance


def generic_features(doc, hashes, cache):
    from bank import fingerprint, read, sha, write
    from react_response_q1_search import features
    from react_response_q1_search.frozen import DATA_CODE, GRAPH_IMAGE

    script, mounts, deps = source_script(doc)
    key = fingerprint(dict(rtl={k: v for k, v in hashes.items() if k.startswith("src/")},
                           script=script, dependencies=deps, image=GRAPH_IMAGE,
                           extractor=sha(features.__file__), dataset=sha(DATA_CODE / "dataset.py")))
    with cache_entry(cache, "rtl", key) as (folder, new):
        record = folder / "features.json"
        if new:
            with tempfile.TemporaryDirectory() as tmp:
                run_tools(GRAPH_IMAGE, mounts, Path(tmp), ["yosys", "-Q", "-T", "-p", script])
                gate = read(Path(tmp) / "gate.json")["modules"][doc.top]
                if not gate["cells"] or len(gate["cells"]) > 100000:
                    raise InputError("Reference graph size is unsupported.")
                names, values, _, _ = features.gate_features(gate, doc.top)
            data = dict(top=doc.top, params=doc.value("VERILOG_TOP_PARAMS"), names=names, values=values)
            write(record, dict(key=key, data=data, checksum=fingerprint(data)))
        saved = read(record)
        data = saved["data"]
        if (saved["key"] != key or fingerprint(data) != saved["checksum"] or data["top"] != doc.top
                or data["params"] != doc.value("VERILOG_TOP_PARAMS")
                or not all(math.isfinite(x) for x in data["values"])):
            raise InputError("Invalid cached source features.")
        return data


def initial_netlist(doc, task, initial_key, cache):
    """Reconstruct only an immutable task's missing baseline netlist, with report parity."""
    from bank import fingerprint, read, sha, write
    from react_response_q1_search.frozen import FLOW, IMAGE

    expected = {}
    for name in CHECKS:
        path = task / "reports" / name
        if path.resolve() != path or not path.is_file():
            raise InputError("Starting reference lacks synthesis reports.")
        expected[name] = sha(path)
    key = fingerprint(dict(inputs=initial_key, reports=expected, image=IMAGE, revision=REVISION))
    with cache_entry(cache, "initial", key) as (folder, new):
        net, record = folder / "mapped.v", folder / "proof.json"
        if new:
            if (subprocess.check_output(["git", "-C", FLOW, "rev-parse", "HEAD"], text=True).strip() != REVISION
                    or subprocess.run(["git", "-C", FLOW, "diff", "--quiet", "HEAD", "--", "Makefile",
                                       "scripts", "util", "platforms/asap7"]).returncode):
                raise InputError("The Q1 ORFS checkout does not match the pinned version.")
            nick = basename(doc.value("DESIGN_NICKNAME") or doc.top)
            variant = basename(doc.value("FLOW_VARIANT") or "base")
            design = f"asap7/{nick}/{variant}"
            mk = basename(doc.mk_path.name)
            with tempfile.TemporaryDirectory() as tmp:
                out = Path(tmp)
                root = doc.root
                for group, part in (("src", "src"), ("asap7", "config")):
                    link = root / "designs" / group / nick
                    link.parent.mkdir(parents=True, exist_ok=True)
                    link.symlink_to("../../" + part)
                run_tools(IMAGE, [(root, "/work"), (FLOW, "/OpenROAD-flow-scripts/flow")], out,
                          ["make", "-C", "/OpenROAD-flow-scripts/flow", "-j1", "NUM_CORES=1",
                           "SYNTH_SLANG_ARGS=-j 1", "DESIGN_CONFIG=/work/config/" + mk,
                           "DESIGN_HOME=/work/designs", "WORK_HOME=/out", f"/out/results/{design}/1_2_yosys.v"])
                reports = out / "reports" / design
                results = out / "results" / design
                if (any(sha(reports / k) != v for k, v in expected.items())
                        or sha(results / "1_2_yosys.sdc") != sha(doc.sdc_path)
                        or "Found and reported 0 problems." not in (reports / "synth_check.txt").read_text()):
                    raise InputError("Rebuilt netlist does not match the measured baseline synthesis reports.")
                shutil.copyfile(results / "1_2_yosys.v", net)
            write(record, dict(key=key, reports=expected, sha=sha(net)))
        proof = read(record)
        if proof != dict(key=key, reports=expected, sha=sha(net)):
            raise InputError("Invalid cached baseline netlist.")
        dest = doc.root / NETLIST
        dest.parent.mkdir(exist_ok=True)
        shutil.copyfile(net, dest)


class MappedCache:
    """Keep the most recent parsed graph in this synchronous session only."""

    def graph(self, ref, doc, proof, force=False):
        from predict import inputs9, model10
        digest = proof["hashes"].get(NETLIST)
        if not digest or force:
            return super().graph(ref, doc, proof, force)
        key = (doc.top, digest)
        saved = getattr(self, "_parsed", None)
        if saved and saved[0] == key:
            _, inputs9.GR, model10.Z, self.net.lib.fetch, result = saved
            return result
        result = super().graph(ref, doc, proof, force)
        if result[2] != digest or result[3] != "parsed_reference":
            raise InputError("Mapped reference mismatch.")
        self._parsed = (key, inputs9.GR, model10.Z, self.net.lib.fetch, result)
        return result
