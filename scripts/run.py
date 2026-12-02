#!/usr/bin/env python3
"""Pre-implemented compile of a repeated-unit design on the V80, against flat Vivado, into results/runN/.

  scripts/run.py --top systolic64 --period 1.8 --generic ROWS=64 --generic COLS=64 hdl/src/systolic64.v
  scripts/run.py --top multicore --period 2.5 hdl/src/multicore.v

Compile, timed from RTL to the routed checkpoint:
  1. Vivado elaborates the design with its leaf modules as black boxes, which shows every module's
     instances, and the unit is the outermost module with MIN_COPIES or more identical copies
     (--unit names it instead). The unit may sit anywhere in the hierarchy (the cores inside each
     cluster). Vivado synthesizes the unit alone, with its instances' parameters, and the top with
     the unit as a black box, flattened so every unit is a cell of the top; both start at once
     for the likely unit. Claude can start once the unit is synthesized; the top's synthesis
     finishes while Claude answers.
  2. Claude ranks up to 3 block sizes and PBlock rectangles from agent_instructions.md, and the first
     that passes RapidWright's check against the device is used, moved by a few slices if that is
     what it takes. If none passes, Claude is asked again with the problems, up to 3 times.
  3. RapidWright fills the black boxes with the unit (as soon as the top is synthesized) and groups
     the units into blocks. Every RapidWright step runs in one JVM (rapidwright.py serve), so the
     device loads once and the check is ready before Claude answers.
  4. Vivado places and routes one block inside its PBlock.
  5. RapidWright stamps the block across the device and RWRoute routes everything between copies
     (ArrayBuilder). Its checkpoint is the result: the full design never goes back into Vivado,
  6. unless the design has logic around the units (a multicore's interconnect), which RapidWright
     cannot place: then Vivado places and routes that logic, with the copies locked.
Measured afterwards, outside the compile time:
  7. Vivado opens the result only to time it and check its routing.
  8. Vivado runs the same RTL flat, as the baseline.

Options: --block "8x2 SLICE_X84Y96:SLICE_X103Y111" skips Claude. --unit NAME names the repeated
module. --flat fresh|none|results/runM runs, skips or reuses the
flat baseline (reuse only for the same RTL, clock and Vivado). The exit code is 0 if the result
is fully routed within the 45-minute limit.
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

# ---- Edit these for your machine, or set them in the environment. ----------------------------
VIVADO_SETTINGS = os.environ.get("VIVADO_SETTINGS", "/opt/xilinx/Vivado/2024.2/settings64.sh")
RAPIDWRIGHT_PATH = os.environ.get("RAPIDWRIGHT_PATH", "/work/shared/users/meng/bjz24/RapidWright")
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
JAVA_BIN = os.environ.get("JAVA_BIN", "java")
JAVA_HEAP = os.environ.get("JAVA_HEAP", "64g")
# ------------------------------------------------------------------------------------------------

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SCRIPTS)
PART = "xcv80-lsva4737-2MHP-e-S"
CLK_SRC = "BUFGCE_X2Y0"
CLAUDE_MODEL = "claude-opus-5-5"
# On run56's prompt, low effort answered in 40 s for $0.07 and its first candidate passed the check
# 3 times of 3; medium took 70-100 s for $0.14-0.20, and its first candidate passed 2 times of 3.
CLAUDE_EFFORT = "low"
CLAUDE_TRIES = 3
# The unit is the outermost repeated module with at least this many copies (see choose_unit).
MIN_COPIES = 16
TARGET_MIN, LIMIT_MIN = 10, 45
# The compile time steps in the report, in the order they run, each timed back to back.
STEPS = {
    "synthesis": "Synthesis (Vivado elaborates the hierarchy to find the unit and synthesizes it; the top's own synthesis finishes during the choice)",
    "choice": "Choice (Claude picks the block and PBlock; RapidWright checks it fits)",
    "group": "Group (RapidWright groups the units into identical blocks)",
    "block": "Block (Vivado places and routes one block inside its PBlock)",
    "array": "Array (ArrayBuilder stamps the copies; RWRoute routes between them)",
    "reroute": "Reroute (RWRoute retries the nets it gave up on, in a wider box)",
    "outside": "Outside logic (Vivado places the logic around the copies and routes the whole array)",
    "total": "Total",
}
# RWRoute can stall on a congested array, so ArrayBuilder fails after this long.
ARRAYBUILDER_LIMIT_S = 30 * 60
# Rows a PBlock keeps from the top and bottom of its SLR (rapidwright.py EDGE_ROWS).
EDGE_ROWS = 12
# The largest share of the SLLs under the copy grid that the wires crossing one SLR boundary may
# need. The 64x64 array congested RWRoute for 17 minutes at 30% (run41) and routed in 1-1.5 at 6%.
SLL_SHARE = 0.15


class ToolError(Exception):
    pass


def step(msg):
    print("=== [%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


def save(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=1)


def load(path):
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def numbers(raw):
    return dict((k, number(v) if number(v) is not None else v) for k, v in raw.items())


# ---- Running the tools ------------------------------------------------------------------------

def clean_env(extra=None):
    """The environment for Java and Claude: Vivado's library paths break both."""
    env = dict(os.environ)
    for key in ("LD_LIBRARY_PATH", "PYTHONPATH", "PYTHONHOME"):
        env.pop(key, None)
    env.update(extra or {})
    return env


_vivado_env = None


def vivado_env():
    global _vivado_env
    if _vivado_env is None:
        if not os.path.exists(VIVADO_SETTINGS):
            raise ToolError("VIVADO_SETTINGS not found: %s" % VIVADO_SETTINGS)
        out = subprocess.check_output(["bash", "-c", 'source "$1" > /dev/null 2>&1; env -0', "_", VIVADO_SETTINGS])
        _vivado_env = dict(kv.split("=", 1) for kv in out.decode(errors="replace").split("\0") if "=" in kv)
        # Vivado writes large temporary files, which shared machines' /tmp often has no room for.
        _vivado_env["TMPDIR"] = os.path.join(ROOT, "build", "tmp")
        # Without ~/.Xilinx user data (Tcl app store and such) Vivado starts in 6-10 s instead
        # of 24-36 s, and the top's synthesis gives the same netlist.
        _vivado_env["XILINX_LOCAL_USER_DATA"] = "NO"
        os.makedirs(_vivado_env["TMPDIR"], exist_ok=True)
    return _vivado_env


def tail(path, pattern=r"ERROR|FAILED|Exception|Traceback|Error", lines=6):
    if not os.path.exists(path):
        return ""
    with open(path, errors="replace") as f:
        text = f.read().splitlines()
    hits = [l for l in text if re.search(pattern, l) and not l.startswith("#")]
    return " | ".join((hits or text)[-lines:])[-1500:]


class RapidWright(object):
    """One JVM running rapidwright.py serve for the whole compile. Steps run in the order they
    are sent, so the device loads once, the check is ready before Claude answers, and the units
    are filled in while the block is chosen."""

    def __init__(self, run_dir):
        self.queue = os.path.join(run_dir, "rapidwright")
        os.makedirs(self.queue, exist_ok=True)
        self.log = os.path.join(self.queue, "serve.log")
        cmd = [JAVA_BIN, "-Xmx" + JAVA_HEAP, "-Djava.io.tmpdir=" + self.queue, "-cp",
               "%s/build/libs/rapidwright.jar:%s/jars/*" % (RAPIDWRIGHT_PATH, RAPIDWRIGHT_PATH),
               "org.python.util.jython", os.path.join(SCRIPTS, "rapidwright.py"), "serve", self.queue]
        with open(self.log, "w") as out:
            self.proc = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, cwd=self.queue, env=clean_env())
        self.sent = 0
        self.lock = threading.Lock()

    def send(self, step_name, args, log):
        """Queues a step, with absolute paths. Returns its number for wait."""
        with self.lock:
            n = self.sent
            self.sent += 1
            path = os.path.join(self.queue, "%d.json" % n)
            save(path + ".tmp", {"step": step_name, "args": [str(a) for a in args], "log": log})
            os.rename(path + ".tmp", path)
        return n

    def wait(self, n, timeout=None):
        done = os.path.join(self.queue, "%d.done" % n)
        request = load(os.path.join(self.queue, "%d.json" % n)) or {}
        start = time.time()
        while not os.path.exists(done):
            if self.proc.poll() is not None:
                raise ToolError("RapidWright exited during %s: %s (log %s)" % (
                    request.get("step"), tail(request.get("log", self.log)) or tail(self.log), request.get("log")))
            if timeout and time.time() - start > timeout:
                self.proc.kill()
                raise ToolError("rapidwright.py %s ran past its %d-minute limit (log %s)" % (
                    request.get("step"), timeout // 60, request.get("log")))
            time.sleep(0.1)
        with open(done) as f:
            status = f.read().strip()
        if status != "ok":
            raise ToolError("rapidwright.py %s failed: %s (log %s)" % (request.get("step"), status[:1500], request.get("log")))

    def run(self, step_name, args, log, timeout=None):
        self.wait(self.send(step_name, args, log), timeout)

    def stop(self):
        if self.proc.poll() is None:
            self.send("stop", [], self.log)
            try:
                self.proc.wait(30)
            except subprocess.TimeoutExpired:
                self.proc.kill()



def tcl_value(value):
    if isinstance(value, dict):
        return "{%s}" % " ".join("%s %s" % (tcl_value(k), tcl_value(v)) for k, v in sorted(value.items()))
    if isinstance(value, (list, tuple, set)):
        return "{%s}" % " ".join(tcl_value(v) for v in value)
    return "{%s}" % value


def vivado(cfg, command, params, work_dir):
    """Runs one flow.tcl command in its own Vivado process and returns its result lines."""
    os.makedirs(work_dir, exist_ok=True)
    params = dict(params, part=PART, top=cfg["top"], period=cfg["period"], generics=cfg["generics"],
                  include_dirs=cfg.get("include_dirs", []), defines=cfg.get("defines", []), clk_src=CLK_SRC, work_dir=work_dir)
    params_path = os.path.join(work_dir, command + "_params.tcl")
    result_path = os.path.join(work_dir, command + "_result.txt")
    log = os.path.join(work_dir, command + "_vivado.log")
    with open(params_path, "w") as f:
        for key, value in params.items():
            f.write("%s %s\n" % (key, tcl_value(value)))
    if os.path.exists(result_path):
        os.remove(result_path)
    with open(log + ".out", "w") as out:
        proc = subprocess.Popen(["vivado", "-mode", "batch", "-nojournal", "-log", log, "-source", os.path.join(SCRIPTS, "flow.tcl"),
                                 "-tclargs", command, params_path, result_path], stdout=out, stderr=subprocess.STDOUT,
                                cwd=work_dir, env=vivado_env())
        # Vivado takes about 10 s to exit after it writes its result, so the flow goes on without it.
        while proc.poll() is None and not os.path.exists(result_path):
            time.sleep(0.5)
    code = proc.returncode or 0
    result = {}
    if os.path.exists(result_path):
        with open(result_path) as f:
            for line in f:
                if "\t" in line:
                    key, value = line.rstrip("\n").split("\t", 1)
                    result[key] = value
    if code != 0 or "error" in result or not result:
        # The first errors name the cause; the last ones only say that a command failed.
        first = []
        if os.path.exists(log):
            with open(log, errors="replace") as f:
                first = [l.strip() for l in f if l.startswith("ERROR:")][:3]
        cause = " | ".join(first)[:1500] or result.get("error") or tail(log)
        raise ToolError("Vivado %s failed: %s (log %s)" % (command, cause, log))
    return result


# ---- 1. Synthesis -----------------------------------------------------------------------------

# The unit is found from the elaborated hierarchy, not from the text: Vivado unrolls the generate
# loops and applies the parameters. The text is only read for each module's name, the modules it
# instantiates, its parameters, and where it starts and ends, to write the black-box copies.

class Module(object):
    def __init__(self, name, path, start, end, body):
        self.name, self.path, self.start, self.end, self.body = name, path, start, end, body
        self.children = []
        # Parameters and their default values, as written (localparams can't be set from outside).
        # The type words before the name are any identifiers (int unsigned, config_pkg::cfg_t).
        self.params = [(m.group(1), m.group(2).strip()) for m in re.finditer(
            r"\bparameter\s+(?:[\w:]+\s+|\[[^\]]*\]\s*)*?(\w+)\s*=\s*([^,;)]+)", body)]
        self.looped = set()  # the children it instantiates inside a generate for loop


def without_comments(src):
    """The source with comments and strings blanked out, keeping every offset and newline."""
    blank = lambda m: re.sub(r"[^\n]", " ", m.group(0))
    return re.sub(r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"', blank, src, flags=re.S)


def parse_modules(sources):
    """Every Verilog/SystemVerilog module in the sources, with the modules it instantiates."""
    mods = {}
    for path in sources:
        with open(path) as f:
            clean = without_comments(f.read())
        for m in re.finditer(r"\bmodule\s+(\w+)", clean):
            end = clean.find("endmodule", m.end())
            if end < 0:
                raise ToolError("module %s in %s has no endmodule" % (m.group(1), path))
            mods[m.group(1)] = Module(m.group(1), path, m.start(), end + len("endmodule"), clean[m.start():end])
    # An instantiation is a module name, optional #(parameters), an instance name, optional [array], "(".
    for mod in mods.values():
        found = [m for m in re.finditer(r"^\s*(\w+)\s*(?:#\s*\(|\w+\s*(?:\[[^\]]*\]\s*)?\()", mod.body, re.M)
                 if m.group(1) in mods and m.group(1) != mod.name]
        mod.children = sorted(set(m.group(1) for m in found))
        loops = loop_spans(mod.body)
        mod.looped = set(m.group(1) for m in found if any(a <= m.start() < b for a, b in loops))
    return mods


def matching(text, i, open_ch="(", close_ch=")"):
    """The index just past the bracket that closes the one at text[i]."""
    depth = 0
    for j in range(i, len(text)):
        if text[j] == open_ch:
            depth += 1
        elif text[j] == close_ch:
            depth -= 1
            if depth == 0:
                return j + 1
    return len(text)


def loop_spans(body):
    """Where each generate for loop's body is: from the loop to its matching end, or to the end of
    its single statement."""
    spans = []
    for m in re.finditer(r"\bfor\s*\(", body):
        after = matching(body, m.end() - 1)
        rest = re.match(r"\s*begin\b", body[after:])
        if not rest:
            spans.append((m.start(), body.find(";", after) + 1 or len(body)))
            continue
        depth = 0
        for t in re.finditer(r"\b(begin|end)\b", body[after:]):
            depth += 1 if t.group(1) == "begin" else -1
            if depth == 0:
                spans.append((m.start(), after + t.end()))
                break
        else:
            spans.append((m.start(), len(body)))
    return spans


def header_end(body):
    """Where a module's header ends: the first ";" outside brackets after its first bracketed
    group, so imports before #( and struct types inside the parameter list are kept."""
    depth, groups = 0, 0
    for i, ch in enumerate(body):
        if ch in "({":
            depth += 1
        elif ch in ")}":
            depth -= 1
            if depth == 0:
                groups += 1
        elif ch == ";" and depth == 0 and groups > 0:
            return i + 1
    raise ToolError("could not find the end of the header of: %s" % body[:80])


def below(mods, top):
    """The modules the top instantiates, directly or not."""
    seen, todo = set(), [top]
    while todo:
        for child in mods[todo.pop()].children:
            if child not in seen:
                seen.add(child)
                todo.append(child)
    return seen


def stubbed_sources(cfg, mods, stubs, work, tag):
    """The sources with each module in stubs reduced to a black box: its header and port
    declarations, no body. Files without one are used as they are."""
    out = []
    for path in cfg["sources"]:
        here = sorted((m for m in mods.values() if m.name in stubs and m.path == path), key=lambda m: -m.start)
        if not here:
            out.append(path)
            continue
        with open(path) as f:
            src = f.read()
        for m in here:
            # An ANSI header has its port directions; a non-ANSI one needs the declarations in the body.
            end = m.start + header_end(m.body)
            head = m.body[:end - m.start]
            decls = []
            if not re.search(r"\b(input|output|inout)\b", head):
                kinds = "input|output|inout" + ("" if re.search(r"#\s*\(", head) else "|parameter")
                decls = re.findall(r"^\s*(?:%s)\b[^;]*;" % kinds, m.body[end - m.start:], re.M)
            src = src[:m.start] + "(* black_box *) " + src[m.start:end] + "\n" + "\n".join(decls) + \
                "\nendmodule" + src[m.end:]
        stub_path = os.path.join(work, "%s_%s" % (tag, os.path.basename(path)))
        with open(stub_path, "w") as f:
            f.write(src)
        out.append(stub_path)
    return out


def read_tsv(path):
    with open(path) as f:
        return [line.rstrip("\n").split("\t") for line in f if line.strip()]


def same_value(a, b):
    """Whether two parameter values are equal: Vivado reports 8 for a default of 8 or 4'd8."""
    def norm(v):
        v = v.strip().strip('"')
        sized = re.fullmatch(r"(?:\d+)?'[sS]?([bdhoBDHO])([0-9a-fA-F_]+)", v)
        if sized:
            return int(sized.group(2).replace("_", ""), {"b": 2, "d": 10, "h": 16, "o": 8}[sized.group(1).lower()])
        return int(v) if re.fullmatch(r"-?\d+", v) else v
    return norm(a) == norm(b)


def choose_unit(cfg, cells, given, sizes=None):
    """The repeated module: --unit, else the outermost module with at least MIN_COPIES identical
    instances, else the one with the most. Outermost covers the most logic per copy, but 2 clusters
    of 500 cores would give only 2 copies, so the threshold sends the search a level deeper.
    With sizes (the elaborated cells in each instance), only modules whose copies hold at least
    half the logic of the outermost one's count: 12 processor cores are a better unit than the 24
    small FIFOs inside them."""
    by_module = {}
    for name, module, elaborated in cells:
        by_module.setdefault(module, []).append((name, elaborated))
    candidates, skipped = [], []
    for module, insts in by_module.items():
        if module == cfg["top"] or len(insts) < 2:
            continue
        if len(set(e for _, e in insts)) > 1:
            skipped.append("%s (its %d instances differ in parameters)" % (module, len(insts)))
            continue
        candidates.append((min(n.count("/") for n, _ in insts), -len(insts), module))
    candidates.sort()
    if sizes and candidates and not given:
        total = {}
        for name, n in sizes:
            parts = name.split("/")
            for k in range(1, len(parts) + 1):
                key = "/".join(parts[:k])
                total[key] = total.get(key, 0) + int(n)
        logic = lambda c: sum(total.get(n, 0) for n, _ in by_module[c[2]])
        outer = logic(candidates[0])
        candidates = [c for c in candidates if logic(c) >= 0.5 * outer]
    if given:
        if given not in by_module:
            raise ToolError("--unit %s: no instance of it under %s" % (given, cfg["top"]))
        if given not in [c[2] for c in candidates]:
            raise ToolError("--unit %s: it needs 2 or more instances with the same parameters" % given)
        unit = given
    elif not candidates:
        raise ToolError("no module repeats under %s%s" % (cfg["top"], "; skipped " + ", ".join(skipped) if skipped else ""))
    else:
        enough = [c for c in candidates if -c[1] >= MIN_COPIES]
        unit = (enough[0] if enough else min(candidates, key=lambda c: c[1]))[2]
    print("Repeated modules, outermost first: %s; unit %s%s" % (
        ", ".join("%s x%d" % (c[2], -c[1]) for c in candidates[:8]), unit,
        "; skipped %d whose instances differ in parameters (%s)" % (len(skipped), ", ".join(s.split(" ")[0] for s in skipped[:5]))
        if skipped else ""))
    return unit, sorted(n for n, _ in by_module[unit])


SYNTH_CACHE = os.path.join(ROOT, "build", "synth_cache")


def synth_unit_cached(cfg, unit, generics, work_dir):
    """The unit's synthesis, reused from an earlier run with the same sources, include files,
    defines, unit parameters, part, Vivado and synthesis commands in flow.tcl: a CVA6 tile takes 8 minutes, and no Vivado
    option shortened it without growing it (run98's tile: -directive RuntimeOptimized 19% faster
    but 9% more LUTs, over the 90% the block allows; -flatten_hierarchy none no faster).
    --no-synth-cache synthesizes anyway, for timing a cold compile."""
    h = hashlib.sha256()
    for item in [unit, PART, VIVADO_SETTINGS] + sorted(generics) + sorted(cfg.get("defines", [])):
        h.update(item.encode() + b"\0")
    # Only flow.tcl's synthesis procs: an edit elsewhere in it (the block's step) keeps the cache.
    tcl = open(os.path.join(SCRIPTS, "flow.tcl")).read()
    for proc in ("read_sources", "source_args", "cmd_synth_unit"):
        m = re.search(r"^proc %s .*?^}" % proc, tcl, re.M | re.S)
        h.update((m.group(0) if m else proc).encode())
    files = list(cfg["sources"])
    for d in cfg.get("include_dirs", []):
        files += [os.path.join(d, f) for f in sorted(os.listdir(d)) if os.path.isfile(os.path.join(d, f))]
    for path in files:
        h.update(path.encode() + b"\0")
        with open(path, "rb") as f:
            h.update(hashlib.sha256(f.read()).digest())
    cached = os.path.join(SYNTH_CACHE, h.hexdigest()[:20])
    if cfg.get("synth_cache", True) and os.path.exists(os.path.join(cached, "result.json")):
        os.makedirs(work_dir, exist_ok=True)
        shutil.copy(os.path.join(cached, "unit.edf"), os.path.join(work_dir, "unit.edf"))
        result = load(os.path.join(cached, "result.json"))
        print("Unit %s: synthesis reused from %s" % (unit, cached))
        return dict(result, cached=cached)
    result = vivado(cfg, "synth_unit", {"unit": unit, "unit_generics": generics, "sources": cfg["sources"]}, work_dir)
    os.makedirs(cached + ".tmp", exist_ok=True)
    shutil.copy(os.path.join(work_dir, "unit.edf"), os.path.join(cached + ".tmp", "unit.edf"))
    save(os.path.join(cached + ".tmp", "result.json"), result)
    if os.path.exists(cached):
        shutil.rmtree(cached)
    os.rename(cached + ".tmp", cached)
    return result


def synthesize(cfg, run_dir, rw, unit_name=None):
    """Returns once Claude has what it needs: the unit's resources, how its copies are arranged
    and wired, and the fabric. The top's synthesis, which takes a minute longer, goes on in the
    returned job.

    Vivado elaborates the design with its leaf modules as black boxes, which shows every module's
    instances. The unit's and the top's synthesis can only start once the unit is known, so they
    start at once for the likely unit (--unit, the only leaf module, or the outermost module in a
    generate loop) and run again only if the hierarchy picks another, or the unit's parameters
    differ from its defaults."""
    work = os.path.join(run_dir, "synth")
    os.makedirs(work, exist_ok=True)
    mods = parse_modules(cfg["sources"])
    if cfg["top"] not in mods:
        raise ToolError("no module %s in the sources (only Verilog and SystemVerilog are supported)" % cfg["top"])
    under = below(mods, cfg["top"])
    if unit_name and unit_name not in under:
        raise ToolError("--unit %s: %s does not instantiate it" % (unit_name, cfg["top"]))
    leaves = sorted(m for m in under if not mods[m].children)
    guess = unit_name or (leaves[0] if len(leaves) == 1 else looped_unit(mods, cfg["top"]))

    pool = ThreadPoolExecutor(6)
    synth_unit = lambda unit, generics, tag: pool.submit(synth_unit_cached, cfg, unit, generics, os.path.join(work, tag))
    synth_top = lambda unit, tag: pool.submit(
        vivado, cfg, "synth_top", {"sources": stubbed_sources(cfg, mods, [unit], work, "blackbox")},
        os.path.join(work, tag))
    # The likely unit is a black box too, so a large one (a processor core) is not elaborated, and
    # neither are the leaves inside it.
    hier_job = hier(cfg, mods, under, leaves, guess, work, pool, "hier")
    fabric_job = pool.submit(fabric_text, run_dir, rw)
    unit_job = synth_unit(guess, [], "unit") if guess else None
    top_job = synth_top(guess, "top") if guess else None
    unit_dir, top_dir = "unit", "top"

    hier_job.result()
    hier_dir = os.path.join(work, "hier")
    unit, names = choose_unit(cfg, read_tsv(os.path.join(hier_dir, "cells.txt")), unit_name)
    if not unit_name and unit == guess and len(names) < MIN_COPIES and mods[guess].children:
        # Too few copies to stop at the likely unit: look inside it, weighing each module by its size.
        print("%s has only %d copies: elaborating inside it" % (guess, len(names)))
        inside = os.path.join(work, "hier_inside")
        try:
            hier(cfg, mods, under, leaves, None, work, pool, "hier_inside").result()
            unit, names = choose_unit(cfg, read_tsv(os.path.join(inside, "cells.txt")), None,
                                      sizes=read_tsv(os.path.join(inside, "sizes.txt")))
            hier_dir = inside
        except ToolError as e:
            # Third-party RTL may not elaborate with its leaves as black boxes; the outer unit stands.
            print("Could not elaborate inside %s, keeping it: %s" % (guess, e))
    values = {}
    for inst, param, value in read_tsv(os.path.join(hier_dir, "params.txt")):
        if inst in names and value != "":
            values.setdefault(param, set()).add(value)
    if any(len(v) > 1 for v in values.values()):
        raise ToolError("instances of %s differ in parameters: %s" % (unit, values))
    generics = ["%s=%s" % (p, v.pop()) for p, v in sorted(values.items())]
    defaults = dict(mods[unit].params)
    at_defaults = all(p in defaults and same_value(v, defaults[p]) for p, v in (g.split("=", 1) for g in generics))
    if unit != guess or not at_defaults:
        unit_dir = "unit_" + unit
        unit_job = synth_unit(unit, generics, unit_dir)
    if unit != guess:
        if guess:
            print("The hierarchy picked %s, not %s: synthesizing again" % (unit, guess))
        top_dir = "top_" + unit
        top_job = synth_top(unit, top_dir)
    pool.shutdown(wait=False)

    coords, rows, cols = infer_grid(names)
    wires = classify_wires(unit, coords, read_tsv(os.path.join(hier_dir, "wires.txt")))
    if rows == 1 and not any(k in wires for k in ("next row", "next column", "other units")):
        # Units wired only to the logic around them can sit anywhere, so one long row is folded
        # into the squarest grid, which fits the device far better.
        rows = max(r for r in range(1, int(len(names) ** 0.5) + 1) if len(names) % r == 0)
        order = sorted(names, key=lambda n: coords[n])
        coords, cols = dict((n, (i // (len(names) // rows), i % (len(names) // rows))) for i, n in enumerate(order)), len(names) // rows
    grid_path = os.path.join(work, "unit_grid.txt")
    with open(grid_path, "w") as f:
        for name in names:
            f.write("%s\t%d\t%d\n" % ((name,) + coords[name]))
    unit_result, fabric = unit_job.result(), fabric_job.result()
    counts = unit_result["counts"].split()
    design = {"unit_cell": unit, "unit_grid": grid_path, "unit_rows": rows, "unit_cols": cols, "wires": wires,
              "example": names[0], "generics": generics, "unit": dict(zip(counts[::2], [int(v) for v in counts[1::2]])),
              "unit_edf": os.path.join(work, unit_dir, "unit.edf"), "top_edf": os.path.join(work, top_dir, "top.edf"),
              "unit_cached": unit_result.get("cached")}
    save(os.path.join(run_dir, "design.json"), design)
    return design, fabric, top_job


def looped_unit(mods, top):
    """The outermost module instantiated in a generate for loop, the likely unit."""
    level = [top]
    seen = set(level)
    while level:
        for name in level:
            if mods[name].looped:
                return sorted(mods[name].looped)[0]
        level = sorted(set(c for n in level for c in mods[n].children) - seen)
        seen |= set(level)
    return None


def hier(cfg, mods, under, leaves, guess, work, pool, tag):
    """Starts the elaboration of the hierarchy, with the leaf modules (except those inside the
    likely unit, which is a black box itself) as black boxes."""
    stubs = set([guess]) | (set(leaves) - below(mods, guess)) if guess else set(leaves)
    return pool.submit(vivado, cfg, "hier", {"sources": stubbed_sources(cfg, mods, stubs, work, tag), "param_names": dict(
        (m, [p for p, _ in mods[m].params]) for m in under if mods[m].params), "sizes": 0 if guess else 1},
        os.path.join(work, tag))


def classify_wires(unit, coords, lines):
    """Wires (bits) from one unit, by where they go: to the unit in the next row or column, to the
    logic around the units, or shared by many cells (clock, reset), which are left out. Logic in
    the unit's own enclosing module (a cluster's arbiter) is told apart, with the units it shares
    that module with, since a block that splits them spreads that logic over several copies."""
    wires = {}
    for line in lines:
        module, me, n, others = line[0], line[1], int(line[2]), line[3:]
        if module != unit or n == 0:
            continue
        parent = me.rsplit("/", 1)[0] if "/" in me else None
        if n == 1 and others[0] in coords:
            dr, dc = [abs(a - b) for a, b in zip(coords[others[0]], coords[me])]
            kind = {(0, 1): "next column", (1, 0): "next row"}.get((dr, dc), "other units")
        elif n <= 8 and not any(o in coords for o in others):
            if parent and all(o == parent or o.startswith(parent + "/") for o in others):
                siblings = [coords[u] for u in coords if u.startswith(parent + "/")]
                rows, cols = set(r for r, c in siblings), set(c for r, c in siblings)
                share = ("all %d units of its grid row" % len(siblings) if len(rows) == 1 else
                         "all %d units of its grid column" % len(siblings) if len(cols) == 1 else "%d units" % len(siblings))
                kind = "logic of its enclosing %s, which it shares with %s" % (parent, share)
            else:
                kind = "logic around the units"
        else:
            continue
        wires[kind] = wires.get(kind, 0) + 1
    return wires


def natural(name):
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", name)]


def infer_grid(names):
    """Each instance's row and column. Two numbers in the names that form a full grid give it
    (g_row[3].g_col[5].u_pe, or g_cl[3].u_cl/g_core[5].u_core); else the copies form one row, in
    the order of one number that tells them apart (u_core[7]), else in name order."""
    pieces = re.split(r"(\d+)", names[0])
    numeric = list(range(1, len(pieces), 2))

    def numbers(picks):
        parts = []
        for i, piece in enumerate(pieces):
            parts.append(r"(\d+)" if i in picks else r"\d+" if i % 2 == 1 else re.escape(piece))
        regex = "".join(parts)
        found = [re.fullmatch(regex, name) for name in names]
        return None if None in found else dict((name, tuple(int(g) for g in m.groups())) for name, m in zip(names, found))

    for a in range(len(numeric)):
        for b in range(a + 1, len(numeric)):
            coords = numbers((numeric[a], numeric[b]))
            if coords is None:
                continue
            rows = max(r for r, c in coords.values()) + 1
            cols = max(c for r, c in coords.values()) + 1
            if len(set(coords.values())) == len(names) == rows * cols and rows > 1 and cols > 1:
                return coords, rows, cols
    for a in numeric:
        coords = numbers((a,))
        if coords is not None and len(set(coords.values())) == len(names):
            order = sorted(names, key=lambda n: coords[n])
            return dict((n, (0, i)) for i, n in enumerate(order)), 1, len(names)
    order = sorted(names, key=natural)
    return dict((n, (0, i)) for i, n in enumerate(order)), 1, len(names)


def fabric_text(run_dir, rw):
    """The device for Claude: every clock region, and the site columns of one full region. Then
    the check's view of the device is built, ahead of Claude's answer."""
    def fabric(region=None):
        log = os.path.join(run_dir, "fabric_%s.log" % (region or "all"))
        rw.run("fabric", [PART] + ([region] if region else []), log)
        with open(log) as f:
            return "\n".join(l for l in f.read().splitlines() if l.startswith(("  ", "Clock", "Site"))) + "\n"
    regions = fabric()
    # Regions with the same counts repeat the same columns, so one full region shows the layout.
    full = [l.split() for l in regions.splitlines() if re.match(r"\s+X\d+Y\d+\s+SLR", l)]
    typical = max(full, key=lambda f: (int(f[5]), int(f[4])))[0]
    text = regions + "\n" + fabric(typical)
    rw.send("preload", [PART], os.path.join(run_dir, "preload.log"))
    return text


# ---- 2. Claude's choice and the check ---------------------------------------------------------

def ask_claude(cfg, d, fabric, work, failures, attempt):
    """Asks Claude once for up to 3 ranked blocks. Returns (specs, answer, cost)."""
    with open(os.path.join(SCRIPTS, "agent_instructions.md")) as f:
        prompt = f.read()
    prompt += ("\n## DESIGN\n\n```\nunit %s%s, %d copies as %d rows x %d columns of units (e.g. %s)\none unit uses: %s\n"
               "wires from a unit: %s\nclock period %.3f ns\n```\n") % (
        d["unit_cell"], " (%s)" % ", ".join(d["generics"]) if d["generics"] else "", d["unit_rows"] * d["unit_cols"],
        d["unit_rows"], d["unit_cols"], d["example"], " ".join("%s %d" % kv for kv in sorted(d["unit"].items())),
        ", ".join("%d to the %s" % (n, k) for k, n in sorted(d["wires"].items())) or "none, apart from the clock and other shared nets",
        cfg["period"])
    prompt += "\n## FABRIC\n\n```\n%s```\n" % fabric
    if failures:
        prompt += "\n## Earlier answers that failed the check\n\n" + "".join(
            "- `%s`: %s\n" % (spec, "; ".join(problems)) for spec, problems in failures)
    tag = "try%d" % attempt
    with open(os.path.join(work, tag + "_prompt.md"), "w") as f:
        f.write(prompt)
    # No tools and no setting sources: the prompt is Claude's only input.
    cmd = [CLAUDE_BIN, "-p", "--model", CLAUDE_MODEL, "--effort", CLAUDE_EFFORT, "--tools", "", "--setting-sources", "",
           "--no-session-persistence", "--output-format", "json", "--max-budget-usd", "5"]
    with open(os.path.join(work, tag + "_prompt.md")) as stdin, open(os.path.join(work, tag + "_output.json"), "w") as out, \
            open(os.path.join(work, tag + "_stderr.txt"), "w") as err:
        code = subprocess.call(cmd, stdin=stdin, stdout=out, stderr=err, cwd=work,
                               env=clean_env({"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}))
    reply = load(os.path.join(work, tag + "_output.json")) or {}
    text = reply.get("result", "")
    with open(os.path.join(work, tag + "_answer.md"), "w") as f:
        f.write(text + "\n")
    found = re.findall(r"^SELECTION\s+(\d+x\d+\s+SLICE_X\d+Y\d+:SLICE_X\d+Y\d+)\s*$", text, re.M)
    if code != 0 or not found:
        raise ToolError("Claude gave no SELECTION line (exit %d, see %s)" % (code, work))
    return found[:3], text, reply.get("total_cost_usd") or 0.0


def parse_spec(text):
    found = re.fullmatch(r"\s*(\d+)x(\d+)\s+(SLICE_X(\d+)Y(\d+):SLICE_X(\d+)Y(\d+))\s*", text)
    if not found:
        raise ToolError("a block is '<rows>x<cols> SLICE_X<a>Y<b>:SLICE_X<c>Y<d>', not '%s'" % text)
    g = found.groups()
    return {"tr": int(g[0]), "tc": int(g[1]), "rect": g[2], "xy": [int(v) for v in g[3:]]}


def free_layout(d):
    """Whether the units wire only to logic around them, so the copies can sit in any order."""
    return not any(k in d["wires"] for k in ("next row", "next column", "other units"))


def copy_grid(d, block):
    """The copy grid on the device, rows up the device and columns across. Copies of units wired
    to their neighbors keep the unit grid, its longer side up the device (rapidwright.py group).
    Copies wired only to the logic around them take the squarest grid, which keeps that logic
    close to all of them: a column of 8 cluster copies put the top's adder 370 rows from some
    (run68)."""
    rows, cols = d["unit_rows"] // block["tr"], d["unit_cols"] // block["tc"]
    if free_layout(d):
        n = rows * cols
        cols = max(c for c in range(1, int(n ** 0.5) + 1) if n % c == 0)
        rows = n // cols
    elif cols > rows:
        rows, cols = cols, rows
    return rows, cols


def check(d, blocks, work, rw):
    """Geometry, resources and the copy grid of each block, from the device itself."""
    jobs = []
    for i, block in enumerate(blocks):
        rows, cols = copy_grid(d, block)
        jobs.append({"id": str(i), "part": PART, "rect": block["rect"], "rows": rows, "cols": cols})
    save(os.path.join(work, "check_in.json"), jobs)
    rw.run("check", [os.path.join(work, "check_in.json"), os.path.join(work, "check_out.json")], os.path.join(work, "check.log"))
    geometry = load(os.path.join(work, "check_out.json"))
    return [judge(d, block, job, geometry[job["id"]]) for block, job in zip(blocks, jobs)]


def judge(d, block, job, g):
    """The problems that rule a block out, from its geometry, and what the report shows of it."""
    rows, cols = job["rows"], job["cols"]
    units = block["tr"] * block["tc"]
    use = dict((k, units * d["unit"].get(k, 0)) for k in ("LUT", "FF", "DSP", "BRAM", "URAM"))
    cap = {"LUT": 8 * g["slices"], "FF": 16 * g["slices"], "DSP": g["dsp"], "BRAM": g["bram"], "URAM": g["uram"]}
    problems = []
    if d["unit_rows"] % block["tr"] or d["unit_cols"] % block["tc"]:
        problems.append("%dx%d does not divide the %dx%d unit grid" % (block["tr"], block["tc"], d["unit_rows"], d["unit_cols"]))
    if g["missing"]:
        problems.append("%d sites of the rectangle are not slices (hole or device edge)" % g["missing"])
    if len(g["slrs"]) != 1:
        problems.append("crosses an SLR boundary")
    elif g.get("edge_rows") is not None and g["edge_rows"] < EDGE_ROWS:
        problems.append("%d slice rows from the top or bottom of its SLR; it needs %d" % (g["edge_rows"], EDGE_ROWS))
    for k in ("LUT", "FF"):
        if use[k] > 0.9 * cap[k]:
            problems.append("%s use %d is over 90%% of %d" % (k, use[k], cap[k]))
    for k in ("DSP", "BRAM", "URAM"):
        if use[k] > cap[k]:
            problems.append("needs %d %s, the rectangle has %d" % (use[k], k, cap[k]))
        elif use[k] and "not a full" in g["ranges"].get(k, ""):
            problems.append("the %s sites inside the rectangle are not one Vivado range: %s" % (k, g["ranges"][k]))
    if not problems and g["grid"] is None:
        lim = g["grid_limit"]
        problems.append("no %d-row x %d-column copy grid fits: at most %d columns or %d rows of copies, and only "
                        "%d rows across %d columns" % (rows, cols, lim["columns"], lim["rows"], lim["rows_for_cols"], cols))
    # The wires crossing each SLR boundary, as rapidwright.py group orients the copy grid.
    grid_rows, grid_cols = d["unit_rows"] // block["tr"], d["unit_cols"] // block["tc"]
    up_rows = d["unit_cols"] * d["wires"].get("next row", 0)
    up_cols = d["unit_rows"] * d["wires"].get("next column", 0)
    crossing = up_rows if grid_rows > grid_cols else up_cols if grid_cols > grid_rows else min(up_rows, up_cols)
    slls = g["grid"].get("slls") if g.get("grid") else None
    sll_use = round(crossing / float(slls), 3) if slls else None
    if not problems and sll_use is not None and sll_use > SLL_SHARE:
        problems.append("%d wires cross each SLR boundary, %.0f%% of the %d SLLs under the copy grid; over %.0f%% "
                        "congests RWRoute, so turn the block to put the narrower bus across" % (
                            crossing, 100 * sll_use, slls, 100 * SLL_SHARE))
    hard = " ".join(r for k, r in sorted(g["ranges"].items()) if use["BRAM" if k == "BRAM18" else k] > 0)
    return {"spec": "%dx%d %s" % (block["tr"], block["tc"], block["rect"]), "problems": problems,
            "copies": (d["unit_rows"] // block["tr"]) * (d["unit_cols"] // block["tc"]),
            "util": dict((k, round(use[k] / float(cap[k]), 3)) for k in use if cap[k]), "sll_use": sll_use,
            "positions": g["positions"], "pblock": (block["rect"] + " " + hard).strip(),
            "grid": dict((k, g["grid"][k]) for k in ("xs", "ys")) if g.get("grid") else None}


# Where a candidate's exact tile pattern allows no copy grid, a shift of a few slices often does.
# Shifts are tried nearest first, rows in steps of two to keep the DSP pairing.
SHIFTS = sorted(((dx, dy) for dy in range(-8, 9, 2) for dx in range(-4, 5) if (dx, dy) != (0, 0)),
                key=lambda s: abs(s[0]) + abs(s[1]))


def shifted(spec, dx, dy):
    b = parse_spec(spec)
    x0, y0, x1, y1 = b["xy"]
    if min(x0 + dx, y0 + dy) < 0:
        return None
    return "%dx%d SLICE_X%dY%d:SLICE_X%dY%d" % (b["tr"], b["tc"], x0 + dx, y0 + dy, x1 + dx, y1 + dy)


def choose_block(cfg, d, fabric, run_dir, given, rw):
    """The first of Claude's ranked candidates that passes the check, else the first that passes
    after the smallest shift, else Claude is asked again with the problems. --block skips Claude."""
    work = os.path.join(run_dir, "claude")
    os.makedirs(work, exist_ok=True)
    failures, answers, cost = [], [], 0.0
    for attempt in range(1, (1 if given else CLAUDE_TRIES) + 1):
        if given:
            specs = [given]
        else:
            specs, answer, spent = ask_claude(cfg, d, fabric, work, failures, attempt)
            answers.append(answer)
            cost += spent
        results = check(d, [parse_spec(s) for s in specs], work, rw)
        for spec, checked in zip(specs, results):
            print("Candidate %s: %s" % (spec, "; ".join(checked["problems"]) or "passes"))
            if not checked["problems"]:
                return checked, answers, cost, failures
        variants = [(spec, v) for spec in specs for v in (shifted(spec, dx, dy) for dx, dy in SHIFTS) if v]
        for (spec, v), checked in zip(variants, check(d, [parse_spec(v) for _, v in variants], work, rw)):
            if not checked["problems"]:
                print("Moved %s to %s, the nearest position that passes" % (spec, v))
                checked["moved_from"] = spec
                return checked, answers, cost, failures
        failures += [(spec, checked["problems"]) for spec, checked in zip(specs, results)]
    raise ToolError("no block passed the check: " + " / ".join("%s: %s" % (s, "; ".join(p)) for s, p in failures))


# ---- 3-5. Group, block, array -----------------------------------------------------------------

def start_early(cfg, command, params, work):
    """Starts a Vivado run early, so the device has loaded by the time its input exists. It waits
    for the file "ready" in work (which may carry data, such as the PBlock ranges), or "abort"."""
    os.makedirs(work, exist_ok=True)
    pool = ThreadPoolExecutor(1)
    job = pool.submit(vivado, cfg, command, params, work)
    pool.shutdown(wait=False)
    return job


def mark_ready(work, text=""):
    with open(os.path.join(work, "ready.tmp"), "w") as f:
        f.write(text)
    os.rename(os.path.join(work, "ready.tmp"), os.path.join(work, "ready"))


def port_slack(block):
    """The block's least setup slack through its port flops, which stand in for the wires to the
    neighboring copies: how much a wire between copies may be lengthened (lengthen_crossings)."""
    values = []
    for key in ("port_in_wns", "port_out_wns"):
        try:
            values.append(float(block.get(key)))
        except (TypeError, ValueError):
            pass
    return min(values) if values else 0.0


def start_block_vivado(cfg, work):
    p = lambda name: os.path.join(work, name)
    return start_early(cfg, "impl", {"harness_dcp": p("block_flops.dcp"), "info": p("info.txt"),
                                     "out_dcp": p("block_routed_flops.dcp")}, work)


def after_top_synthesis(cfg, d, top_job, rw, work):
    """Starts the block's Vivado now, so it has loaded the device by the time the block exists,
    and has RapidWright fill in the units once the top is synthesized. Started when only the top's
    synthesis is left: with the unit's and the top's synthesis both running too, three Vivado
    processes loading the device slowed synthesis by minutes (run48). Returns the block's Vivado
    job and a job giving the prefill's step number."""
    block_vivado = start_block_vivado(cfg, work)
    def go():
        top_job.result()
        return rw.send("prefill", [d["top_edf"], d["unit_edf"], d["unit_cell"], d["unit_grid"]], os.path.join(work, "prefill.log"))
    pool = ThreadPoolExecutor(1)
    prefill = pool.submit(go)
    pool.shutdown(wait=False)
    return block_vivado, prefill


def build(cfg, d, checked, work, final_dcp, times, after_top, rw):
    block = parse_spec(checked["spec"])
    p = lambda name: os.path.join(work, name)
    ranges = checked["pblock"]
    t0 = time.time()
    step("Grouping the units into %dx%d blocks" % (block["tr"], block["tc"]))
    block_vivado, prefill = after_top
    rw.wait(prefill.result())
    free = copy_grid(d, block) if free_layout(d) else (0, 0)
    rw.run("group_rest", [p("block_synth.dcp"), p("top_blackbox.dcp"), p("info.txt"), p("side_map.txt"), p("blocks.txt"),
                          block["tr"], block["tc"], cfg["period"], free[0], free[1]], p("group.log"))
    with open(p("info.txt")) as f:
        info = dict(line.split() for line in f if line.strip())
    clock, outside = info["CLOCK"], int(info["OUTSIDE"])
    cells_around = outside
    times["group"] = time.time() - t0
    t0 = time.time()
    step("Placing and routing one block in %s" % ranges)
    rw.run("harness", ["add", p("block_synth.dcp"), p("block_flops.dcp"), clock, ranges, p("side_map.txt")], p("harness_add.log"))
    mark_ready(work, ranges)
    # Logic around the copies, which RapidWright cannot place, is placed by its own Vivado while
    # the block is, around placeholders in the copies' rectangles (rapidwright.py shell).
    top_dcp, shell_job = p("top_blackbox.dcp"), None
    if outside and checked.get("grid") and cfg.get("outside") == "parallel":
        shell_dir = p("shell")
        os.makedirs(shell_dir, exist_ok=True)
        # Vivado's link_design -top finds an EDIF top only in a file named after it.
        save(os.path.join(shell_dir, "plan.json"), {"rect": block["rect"], "xs": checked["grid"]["xs"], "ys": checked["grid"]["ys"]})
        shell_job = start_early(cfg, "shell", {"shell_edf": os.path.join(shell_dir, cfg["top"] + ".edf"), "clock": clock,
                                               "shell_pblocks": os.path.join(shell_dir, "shell_pblocks.txt"),
                                               "out_dcp": os.path.join(shell_dir, "shell.dcp")}, shell_dir)
        rw.run("shell", [p("top_blackbox.dcp"), os.path.join(shell_dir, cfg["top"] + ".edf"), clock, PART, os.path.join(shell_dir, "plan.json"),
                         p("blocks.txt"), os.path.join(shell_dir, "shell_pblocks.txt")], p("shell.log"))
        mark_ready(shell_dir)
    block_result = numbers(block_vivado.result())
    times["block"] = time.time() - t0
    print("Block alone: WNS %s ns (%s MHz)" % (block_result.get("wns"), block_result.get("fmax")))
    if shell_job:
        t0 = time.time()
        step("Waiting for the %d cells around the copies, placed and routed alongside the block (Vivado)" % outside)
        try:
            shell_job.result()
            rw.run("unshell", [os.path.join(p("shell"), "shell.dcp"), p("top_shell.dcp"), p("top_blackbox.dcp")], p("unshell.log"))
            top_dcp, outside = p("top_shell.dcp"), 0
        except ToolError as e:
            print("The parallel placement of the logic around the copies failed, so Vivado places it after the array: %s" % e)
        times["outside"] = time.time() - t0
    # Otherwise Vivado finishes the array: it places that logic once the copies are in.
    array_dcp = p("array.dcp") if outside else final_dcp
    if outside:
        outside_vivado = start_early(cfg, "outside", {"array_dcp": array_dcp, "out_dcp": final_dcp, "clock": clock,
                                                      "copy_pblocks": p("copy_pblocks.txt")}, p("outside"))

    t0 = time.time()
    step("Stamping %d copies and routing the array (ArrayBuilder, RWRoute)" % checked["copies"])
    rw.run("array", [p("block_routed_flops.dcp"), p("block_routed.dcp"), clock, ranges, top_dcp, p("side_map.txt"),
                     p("blocks.txt"), p("placement.txt"), p("copy_pblocks.txt"), p("grid.json"), array_dcp, cfg["period"], outside,
                     port_slack(block_result)],
           p("array.log"), ARRAYBUILDER_LIMIT_S)
    with open(p("array.log"), errors="replace") as f:
        log = f.read()
    # Nets RWRoute's first pass could not finish, which rapidwright.py reroutes (REROUTE lines).
    abandoned = int(re.search(r"^REROUTE (\d+) nets", log, re.M).group(1))
    left, reroute_s = re.search(r"^REROUTE_LEFT (\d+) ([\d.]+)", log, re.M).groups()
    times["array"] = time.time() - t0 - float(reroute_s)
    times["reroute"] = float(reroute_s)
    if abandoned:
        print("RWRoute left %d nets unfinished; rerouted in %.0f s, %s pins left" % (abandoned, float(reroute_s), left))
    if outside:
        t0 = time.time()
        step("Placing the %d cells around the copies and routing the array (Vivado)" % outside)
        mark_ready(p("outside"))
        outside_vivado.result()
        times["outside"] = times.get("outside", 0) + time.time() - t0
    if shell_job and outside == 0:
        with open(p("copy_pblocks.txt")) as f:
            placed = sorted(line.split()[:2] for line in f if line.strip())
        with open(os.path.join(p("shell"), "shell_pblocks.txt")) as f:
            planned = sorted(line.split()[:2] for line in f if line.strip())
        if placed != planned:
            print("WARNING: the copies were placed off the planned grid that the logic around them was placed for")
    return {"clock": clock, "outside": outside, "shell": cells_around if shell_job and outside == 0 else 0, "block": block_result, "grid": load(p("grid.json")), "abandoned": abandoned,
            "unrouted_left": int(left)}


# ---- 6-7. Measurements outside the compile time -----------------------------------------------

def classify(paths_tsv):
    """Counts the worst paths by where they run: inside a block, or between blocks in one or two SLRs."""
    counts = {}
    if os.path.exists(paths_tsv):
        with open(paths_tsv) as f:
            for line in f:
                fields = line.rstrip("\n").split("\t")
                if len(fields) < 10:
                    continue
                slack = float(fields[0])
                a, b = [re.match(r"(block_\d+_\d+)/", pin) for pin in fields[4:6]]
                if a is None or b is None:
                    kind = "top level"
                elif a.group(1) == b.group(1):
                    kind = "inside a block"
                else:
                    kind = "between blocks, %s" % ("across SLRs" if fields[8] != fields[9] else "same SLR")
                c = counts.setdefault(kind, {"paths": 0, "failing": 0, "worst": slack, "datapath_ns": float(fields[2])})
                c["paths"] += 1
                c["failing"] += slack < 0
                if slack < c["worst"]:
                    c["worst"], c["datapath_ns"] = slack, float(fields[2])
    return counts


def flat_baseline(cfg, run_dir, result_dir, source):
    if source == "none":
        return {"source": "not run"}
    if source != "fresh":
        flat = load(os.path.join(source if os.path.isabs(source) else os.path.join(ROOT, source), "flat.json"))
        if flat is None:
            raise ToolError("no flat.json in %s" % source)
        return dict(flat, source="reused from %s" % source)
    flat = numbers(vivado(cfg, "flat", {"flat_dcp": os.path.join(result_dir, "flat.dcp"), "sources": cfg["sources"],
                                        "place_args": cfg.get("flat_place", "").split()},
                          os.path.join(run_dir, "flat")))
    return dict(flat, minutes=round(flat["seconds"] / 60.0, 1), source="this run")


# ---- Report -----------------------------------------------------------------------------------

def show(v):
    if v is None:
        return "n/a"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v)


def write_report(path, cfg, r, flat):
    t = r.get("timing", {})
    lines = ["# %s %s, %s ns clock" % (cfg["top"], " ".join(cfg["generics"]), cfg["period"]), ""]
    if r.get("spec"):
        moved = r["check"].get("moved_from")
        lines.append("Block `%s`, chosen by %s%s." % (r["spec"], r["chosen_by"], ", moved from `%s` to the nearest position that passes the check" % moved if moved else ""))
    if r.get("error"):
        lines.append("Pre-implemented flow FAILED: %s" % r["error"])
    unit = "%d copies of `%s`" % (r["unit_copies"], r["unit"]) if r.get("unit") else "the repeated unit"
    t_fmax, f_fmax, f_min = (r.get("timing") or {}).get("fmax"), flat.get("fmax"), flat.get("minutes")
    if t_fmax and f_fmax and f_min and r.get("minutes"):
        gain = 100.0 * (t_fmax / f_fmax - 1)
        lines += ["", "**Summary: against flat Vivado, the pre-implemented flow compiles %.1fx faster (%s vs %s min) and "
                  "its Fmax is %.0f%% %s (%s vs %s MHz).**" % (f_min / r["minutes"], show(r["minutes"]), show(f_min), abs(gain),
                                                              "higher" if gain >= 0 else "lower", show(t_fmax), show(f_fmax))]
    b = r.get("build", {}).get("block") or {}
    lines += ["", "## Method", "",
              "Both columns compile the same RTL for the same V80 part (%s) at the same %s ns clock target, on the same "
              "machine, one after the other. Compile time is wall clock from RTL to a fully routed checkpoint, "
              "synthesis included%s. Fmax = 1000 / (period - setup WNS), from Vivado's timing of each routed checkpoint." % (
                  PART, cfg["period"], " (the unit's synthesis reused from a cache)" if r.get("synth_cached") else ""), "",
              "- **Flat Vivado:** synth_design, opt_design, place_design and route_design on the whole design, default settings.",
              "- **Pre-implemented (ours):** the design holds %s, so one copy is implemented once and reused:" % unit,
              "  1. **Find and synthesize the unit:** Vivado elaborates the hierarchy, picks the outermost module that "
              "repeats, and synthesizes it once. The top is synthesized with the unit as a black box.",
              "  2. **Choose the PBlock (Claude):** Claude reads the unit's resource needs and the V80's clock-region and "
              "column map, and proposes the block size, the PBlock rectangle and where the copies go. RapidWright checks it: "
              "resources fit, every copy has a legal identical position, and the SLR crossings have enough SLLs. Failures go "
              "back to Claude with the reasons.",
              "  3. **Implement one block:** Vivado places and routes one copy inside the PBlock, with flops on its ports and "
              "routing kept inside the PBlock. Large blocks get full optimization (opt, fanout replication, phys_opt) at a "
              "target 20%% tighter than asked%s." % (
                  " (this block alone: %s MHz)" % b["fmax"] if b.get("fmax") else ""),
              "  4. **Stamp and stitch:** RapidWright (ArrayBuilder) copies the placed and routed block to every position; "
              "RWRoute routes only the nets between copies and the clock. The full design never goes back through Vivado "
              "place and route.",
              "  5. **Time it:** Vivado opens the result only to report timing and route status (not counted in compile time).",
              ""]
    if (r.get("timing") or {}).get("hold", 0) < 0:
        lines += ["Known gap: hold fails in the pre-implemented result. RWRoute builds the clock tree without Vivado's "
                  "per-clock-region deskew, so a copy spanning two clock regions sees about 0.47 ns of skew between them. "
                  "Vivado's own deskew (update_clock_routing) crashes on the stitched design.", ""]
    lines += ["## Results", "", "Flat baseline: %s." % flat.get("source"), "",
              "| | Flat Vivado | Pre-implemented |", "|---|---|---|",
              "| Compile time (min) | %s | %s |" % (show(flat.get("minutes")), show(r.get("minutes"))),
              "| Fmax (MHz) | %s | %s |" % (show(flat.get("fmax")), show(t.get("fmax"))),
              "| Setup WNS (ns) | %s | %s |" % (show(flat.get("setup")), show(t.get("setup"))),
              "| Hold WNS (ns) | %s | %s |" % (show(flat.get("hold")), show(t.get("hold"))),
              "| Route errors | %s | %s |" % (show(flat.get("errors")), show(t.get("errors"))), ""]
    if r.get("times"):
        lines += ["Compile time, RTL to the routed checkpoint (target %d min, limit %d):" % (TARGET_MIN, LIMIT_MIN), "",
                  "| Step | Minutes |", "|---|---|"]
        for k, v in r["times"].items():
            name = STEPS.get(k, k)
            if k == "synthesis" and r.get("synth_cached"):
                name = "Synthesis (the unit's reused from an earlier run with the same RTL, build/synth_cache; Vivado still elaborates the hierarchy and synthesizes the top)"
            if k == "choice" and r["chosen_by"].startswith("hand"):
                name = "Choice (block given by hand, so Claude isn't asked; RapidWright checks it fits)"
            if k == "array" and r.get("build", {}).get("outside"):
                name = "Array (ArrayBuilder places the copies; Vivado routes them in the next step)"
            if k == "outside" and r.get("build", {}).get("shell"):
                name = "Outside logic (waiting for the Vivado that placed and routed the logic around the copies alongside the block)"
            lines.append("| **%s** | **%.1f** |" % (name, v / 60.0) if k == "total" else "| %s | %.1f |" % (name, v / 60.0))
        lines += ["", "Vivado then took %.1f min to open and time the result; that is not part of the compile time." % (t.get("vivado_seconds", 0) / 60.0)]
    c = r.get("check")
    if c:
        lines += ["", "Check: %d copies, %d legal positions, use %s%s." % (
            c["copies"], c["positions"], " ".join("%s %.0f%%" % (k, 100 * v) for k, v in sorted(c["util"].items()) if v),
            ", SLR crossings need %.0f%% of the SLLs under the grid" % (100 * c["sll_use"]) if c.get("sll_use") else "")]
    if b:
        lines.append("Block alone: WNS %s ns (%s MHz), through port flops in %s / out %s ns." % (
            b.get("wns"), b.get("fmax"), b.get("port_in_wns"), b.get("port_out_wns")))
        if r["build"].get("outside"):
            lines.append("Vivado placed the %d cells around the copies and routed the whole array." % r["build"]["outside"])
        if r["build"].get("shell"):
            lines.append("Vivado placed and routed the %d cells around the copies while the block was built; RWRoute "
                         "connected them to the copies." % r["build"]["shell"])
        elif not r["build"]["abandoned"]:
            lines.append("RWRoute routed every net in its first pass.")
        else:
            lines.append("RWRoute's first pass left %d nets unfinished; after rerouting them, %d pins are unrouted." % (
                r["build"]["abandoned"], r["build"]["unrouted_left"]))
    if r.get("paths"):
        lines += ["", "## Worst paths", ""] + ["- %s: %d paths under 0.1 ns slack, %d failing, worst %.3f ns (datapath %.3f ns)" % (
            kind, c["paths"], c["failing"], c["worst"], c["datapath_ns"]) for kind, c in sorted(r["paths"].items())]
    if r.get("answers"):
        lines += ["", "## Claude", "", "%d answer(s), $%.2f." % (len(r["answers"]), r["cost_usd"])]
        for spec, problems in r.get("failures", []):
            lines.append("- `%s` failed the check: %s" % (spec, "; ".join(problems)))
        lines += ["", "Final answer:", "", r["answers"][-1].strip()]
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines))


def expand_sources(args):
    """The source files, include directories and defines. A .f file list names one source per
    line, relative to the list, with +incdir+<dir> and +define+<name>[=<value>] lines and //
    comments, in the order Vivado must read them (packages first)."""
    sources, include_dirs, defines = [], [], []
    for arg in args:
        if not arg.endswith(".f"):
            sources.append(os.path.abspath(arg))
            continue
        here = os.path.dirname(os.path.abspath(arg))
        with open(arg) as f:
            for line in f:
                line = line.split("//")[0].strip()
                if line.startswith("+incdir+"):
                    include_dirs += [os.path.join(here, d) for d in line[len("+incdir+"):].split("+") if d]
                elif line.startswith("+define+"):
                    defines += [d for d in line[len("+define+"):].split("+") if d]
                elif line:
                    sources.append(os.path.join(here, line))
    missing = [s for s in sources if not os.path.exists(s)]
    if missing:
        raise SystemExit("missing sources: %s" % ", ".join(missing[:5]))
    # A file reduced to black boxes is written elsewhere, so its own directory is searched too.
    for d in [os.path.dirname(s) for s in sources]:
        if d not in include_dirs:
            include_dirs.append(d)
    return sources, include_dirs, defines


def next_run(results):
    taken = [int(m.group(1)) for m in (re.fullmatch(r"run(\d+)", n) for n in os.listdir(results)) if m]
    return "run%d" % (max(taken + [0]) + 1)


def main():
    sys.stdout = open(sys.stdout.fileno(), "w", buffering=1, closefd=False)  # line-buffered, for logs
    ap = argparse.ArgumentParser()
    ap.add_argument("--top", required=True)
    ap.add_argument("--period", required=True, type=float)
    ap.add_argument("--generic", action="append", default=[])
    ap.add_argument("--block", help='"<rows>x<cols> SLICE_X..Y..:SLICE_X..Y.." to skip Claude')
    ap.add_argument("--unit", help="the repeated module (default: the outermost one with %d or more copies)" % MIN_COPIES)
    ap.add_argument("--flat", default="fresh", help="fresh, none, only (just the baseline), or a results/runN directory to reuse")
    ap.add_argument("--outside", default="after", choices=["after", "parallel"],
                    help="logic around the copies: placed by Vivado after the array (default), or in parallel with "
                         "the block around placeholders (experimental: run95 left outside cells unplaced)")
    ap.add_argument("--flat-place", default="", help='extra place_design options for the flat baseline, such as '
                    '"-no_bufg_opt" (Vivado 2024.2 crashes replicating 12 CVA6 tile resets onto BUFG_FABRIC)')
    ap.add_argument("--no-synth-cache", action="store_true",
                    help="synthesize the unit even if an earlier run synthesized the same one (build/synth_cache)")
    ap.add_argument("sources", nargs="+", help="Verilog/SystemVerilog files, or .f file lists")
    a = ap.parse_args()

    results = os.path.join(ROOT, "results")
    os.makedirs(results, exist_ok=True)
    name = next_run(results)
    result_dir, run_dir = os.path.join(results, name), os.path.join(ROOT, "build", name)
    os.makedirs(result_dir)
    os.makedirs(run_dir)
    sources, include_dirs, defines = expand_sources(a.sources)
    cfg = {"top": a.top, "period": a.period, "generics": a.generic, "sources": sources,
           "include_dirs": include_dirs, "defines": defines, "flat_place": a.flat_place, "outside": a.outside,
           "synth_cache": not a.no_synth_cache}
    final_dcp = os.path.join(result_dir, "final.dcp")
    print("Run %s: %s" % (name, run_dir))
    if a.flat == "only":
        # Only the baseline, which takes hours on a large design; later runs reuse it with --flat.
        step("Flat Vivado baseline only")
        try:
            flat = flat_baseline(cfg, run_dir, result_dir, "fresh")
        except ToolError as e:
            flat = {"source": "FAILED: %s" % e}
        save(os.path.join(result_dir, "flat.json"), flat)
        step("Done: %s" % os.path.join(result_dir, "flat.json"))
        print("FLAT %s min, Fmax %s MHz, %s route errors" % (flat.get("minutes"), flat.get("fmax"), flat.get("errors")))
        return 0 if flat.get("errors") == 0 else 1

    r = {"chosen_by": "hand (--block)" if a.block else "Claude (%s)" % CLAUDE_MODEL, "times": {}}
    start = time.time()
    block_dir = os.path.join(run_dir, "block")
    rw = RapidWright(run_dir)
    try:
        step("Elaborating the hierarchy to find the repeated unit, and synthesizing the unit and the top, in parallel")
        # Timed from the start, so the steps add up to the total.
        d, fabric, top_job = synthesize(cfg, run_dir, rw, a.unit)
        r["times"]["synthesis"] = time.time() - start
        r["synth_cached"] = d.get("unit_cached")
        r["unit"], r["unit_copies"] = d["unit_cell"], d["unit_rows"] * d["unit_cols"]
        after_top = after_top_synthesis(cfg, d, top_job, rw, block_dir)
        print("Unit %s, %d copies as %dx%d: %s; wires %s" % (d["unit_cell"], d["unit_rows"] * d["unit_cols"], d["unit_rows"],
                                                          d["unit_cols"], d["unit"], d["wires"]))
        step("Choosing the block" + ("" if a.block else " (Claude)") + ", while the top's synthesis finishes")
        t0 = time.time()
        r["check"], r["answers"], r["cost_usd"], r["failures"] = choose_block(cfg, d, fabric, run_dir, a.block, rw)
        r["spec"] = r["check"]["spec"]
        r["times"]["choice"] = time.time() - t0
        r["build"] = build(cfg, d, r["check"], block_dir, final_dcp, r["times"], after_top, rw)
        r["minutes"] = round((time.time() - start) / 60.0, 1)
        r["times"]["total"] = time.time() - start
        rw.stop()
        step("Compiled in %.1f min: %s" % (r["minutes"], final_dcp))
        step("Timing the result in Vivado (not part of the compile time)")
        r["timing"] = numbers(vivado(cfg, "timing", {"array_dcp": final_dcp, "clock": r["build"]["clock"]}, os.path.join(run_dir, "timing")))
        r["paths"] = classify(os.path.join(run_dir, "timing", "paths.tsv"))
    except ToolError as e:
        r["error"] = str(e)
        print("PRE-IMPLEMENTED FLOW FAILED: %s" % e)
    finally:
        # The early Vivado runs wait for "ready"; on any failure before it, this ends them.
        for work in (block_dir, os.path.join(block_dir, "outside"), os.path.join(block_dir, "shell")):
            os.makedirs(work, exist_ok=True)
            if not os.path.exists(os.path.join(work, "ready")):
                open(os.path.join(work, "abort"), "w").close()
        if rw.proc.poll() is None:
            rw.proc.kill()
    save(os.path.join(run_dir, "run.json"), r)

    if a.flat == "fresh":
        step("Flat Vivado baseline")
    try:
        flat = flat_baseline(cfg, run_dir, result_dir, a.flat)
    except ToolError as e:
        flat = {"source": "FAILED: %s" % e}
    save(os.path.join(result_dir, "flat.json"), flat)

    report = os.path.join(result_dir, "report.md")
    write_report(report, cfg, r, flat)
    step("Done: %s" % report)
    if r.get("timing", {}).get("errors") != 0 or r.get("minutes", LIMIT_MIN + 1) > LIMIT_MIN:
        print("RUN FAILED: see %s" % report)
        return 1
    print("RUN PASSED: routed in %.1f min, Fmax %s MHz (flat %s)" % (r["minutes"], r["timing"].get("fmax"), flat.get("fmax")))
    return 0


if __name__ == "__main__":
    sys.exit(main())
