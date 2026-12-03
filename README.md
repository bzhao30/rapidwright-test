# Accelerated PAR for the Alveo V80

Compiles a design made of one repeated unit (systolic PEs, processor cores) much faster than flat Vivado.

- Vivado places and routes **one block** of units inside a PBlock.
- RapidWright **copies** that block across the device.
- RWRoute routes only the **wires between copies** and the clock.
- **Claude picks** the block size and the PBlock.

Goal: RTL to routed checkpoint in about 10 minutes, 45 at most. Speed comes first; Fmax is reported against flat Vivado.

## Run

```
python3 scripts/run.py --top cva6_mesh --period 10.2 --generic ROWS=7 --generic COLS=3 hdl/cva6_mesh.f
python3 scripts/run.py --top systolic64 --period 1.8 --generic ROWS=64 --generic COLS=64 hdl/src/systolic64.v
python3 scripts/run.py --top multicore --period 2.5 hdl/src/multicore.v
```

Set the machine paths at the top of `scripts/run.py` first. Sources are Verilog/SystemVerilog files or `.f` lists (packages first, `+incdir+`, `+define+`).

| Option | Meaning |
|---|---|
| `--block "8x2 SLICE_X84Y96:SLICE_X103Y111"` | Skip Claude; use this block (8x2 units in that rectangle) |
| `--unit NAME` | Name the repeated module (default: outermost module with 16+ identical copies) |
| `--flat fresh` / `results/runM` / `none` / `only` | Run the flat baseline, reuse one, skip it, or run only it |
| `--flat-place=-OPTION` | Extra `place_design` options for the flat baseline |
| `--no-synth-cache` | Re-synthesize the unit instead of reusing `build/synth_cache/` |

Output:
- `results/runN/report.md`: summary, method, results, time per step, Claude's answer.
- `results/runN/final.dcp`: the routed design. `flat.dcp`, `flat.json`: the baseline.
- `build/runN/`: logs and intermediate files (Claude's prompts in `claude/`).
- Exit code 0 if fully routed within 45 minutes.

## The flow

| Step | What happens | Minutes (CVA6 3x7) |
|---|---|---|
| 1. Synthesis | Find the repeated unit in the hierarchy. Synthesize it once (cached), and the top with it as a black box, in parallel. | 9.1 cold, 1 cached |
| 2. Choice | Claude proposes block size and PBlock from the unit's resources and the device map. RapidWright checks fit, legal copy positions and SLR crossings; failures go back to Claude. | 0.7 |
| 3. Group | RapidWright groups units into identical blocks. | 0.1 |
| 4. Block | Vivado places and routes one block in the PBlock, routing contained, port flops standing in for neighbors. The clock is real: a buffer with its tree routed from the root the array will use. Blocks of 20k+ LUTs get full optimization at a 20% tighter target. | 36 |
| 5. Array | RapidWright stamps the block at every position; RWRoute routes the wires between copies, and the clock from the same root (BUFGCE at `BUFGCE_X2Y0`). | 6.1 |
| 6. Outside logic | Only if logic sits around the units: Vivado places it, with the copies locked. | none here |

- All RapidWright steps run in one JVM (`rapidwright.py serve`), so the device loads once.
- Steps overlap: Claude answers while the top still synthesizes.
- Not counted: Vivado opening the result to time it (about 15 min) and the flat baseline.

## Files

| File | What it does |
|---|---|
| `scripts/run.py` | Runs everything, times it, writes the report |
| `scripts/flow.tcl` | Every Vivado step: `hier`, `synth_unit`, `synth_top`, `impl`, `outside`, `timing`, `flat` |
| `scripts/rapidwright.py` | Every RapidWright step: `fabric`, `check`, `group`, `array`, `serve` |
| `scripts/agent_instructions.md` | Claude's prompt for choosing the PBlock |
| `hdl/src/cva6_mesh.sv`, `hdl/cva6_mesh.f` | Mesh of CVA6 tiles (core + 64 KB memory + router) |
| `hdl/third_party/cva6/` | CVA6 v5.3.0 sources (Solderpad license) |
| `hdl/src/systolic64.v` | Systolic array, one DSP58 per PE |
| `hdl/src/multicore.v` | Clusters of small cores on a ring |
| `hdl/sim/` | Systolic testbench (`run_xsim.sh 16 16 32 200 1`) |

## Results

Same RTL, part, clock and Vivado for both flows. Fmax = 1000 / (period − WNS). All pre-implemented runs below use a real routed clock.

| Design | Flat Vivado (min / MHz) | Ours (min / MHz) | Time | Fmax | Hold |
|---|---|---|---|---|---|
| CVA6 3x7, 21 cores, 10.2 ns | 120.5 / 69.0 | 51.8 / 90.8 | 2.3x faster | +32% | -0.172 ns |
| CVA6 3x4, 12 cores, 12 ns | 84.5 / 82.5 | 25.1 / 84.7 | 3.4x faster | +3% | -0.195 ns |
| systolic64, 4096 PEs, 1.8 ns | 56.8 / 397.3 | 13.8 / 342.6 | 4.1x faster | -14% | -0.198 ns |
| multicore, 64 cores, 2.5 ns | 12.0 / 247.8 | 24.2 / 227.7 | 2x slower | -8% | |
| multicore, 256 cores, 2.5 ns | 30.1 / 244.1 | 36.4 / 149.1 | slower | -39% | |

All have 0 route errors.

### What we learned

**CVA6 (where the flow pays off).** Flat Vivado gets slower and worse as cores are added, from 82.5 MHz at 12 cores to 69.0 at 21. Our flow builds one core regardless of the count, so its compile time stays flat and the core's own timing carries over to every copy. One tile alone reaches about 103 MHz on the V80, twice the 50 MHz upstream CVA6 targets on Xilinx boards. Flat loses its Fmax inside the cores, on CVA6's load path, not on the wires between them. Giving the block Vivado's full optimization (fanout replicas, `phys_opt_design` and a tighter target) raised it from 86 to 96-99 MHz. A tile needs two clock regions side by side, and the V80 has room for exactly 21 such copies (7 rows by 3).

**systolic64.** Every critical path is an SLR crossing between copies. RWRoute is not timing-driven on Versal and takes about 2 ns per hop, so our Fmax falls below flat's. The block's orientation also matters: the narrow bus must cross the SLR boundaries, or routing congests.

**multicore.** This design does not beat flat. Vivado placing the logic around the copies takes 12 minutes or more on its own. A cluster's cores must stay in one block, since splitting them across copies cost 30% of Fmax.

### Known issues

- **Hold fails slightly** (CVA6: -0.17 ns). The block meets hold by only +0.006 ns, and the few control nets that leave the PBlock are rerouted per copy without timing (run116: 879 of 939 failing setup endpoints are CE pins).
- **systolic64 Fmax** is below flat: RWRoute routes SLR crossings without timing.

### Pitfalls fixed along the way

| Pitfall | Fix |
|---|---|
| PBlock near an SLR edge uses wires copies don't have | The check rejects it |
| CE/R/S/CLR/PRE/WE nets reachable only from SLL tiles | Routed before containment |
| High-fanout reset into every copy | Register it inside the unit |
| Vivado 2024.2 flat crash on a 3500-load reset | `(* max_fanout = 256 *)` |
| Constant pins ArrayBuilder drops (carry LUT A6) | Added back and routed |
| RWRoute gives up on some nets | Rerouted in a 12x120 box |
| RWRoute's final `checkPIPsUsage` takes 175 s per call | Skipped |
| Block clock only estimated out of context | Real clock, same root as the array |
| Later RWRoute calls rerouted the clock from their own root | Every call uses the array's root |
