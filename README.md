# Accelerated PAR for the Alveo V80

Compiles a design built from one repeated unit, such as the PEs of a systolic array or the cores of a multicore, in minutes instead of an hour. Instead of placing and routing the whole design, it places and routes one block of units once, copies it across the device with RapidWright, and lets RWRoute route the wires between copies. The unit is found in the elaborated hierarchy, at any depth. Claude chooses how big the block is and where its PBlock sits. A design that is only units and wires between them (systolic64) never goes back into Vivado; logic around the units (a multicore's interconnect) is placed and routed by Vivado at the end, with the copies locked.

The target is about 10 minutes from RTL to a routed checkpoint, and never more than 45. Speed comes first: Fmax is measured and reported against flat Vivado, but beating it is not required.

## Run

Set your machine's paths at the top of `scripts/run.py` (or in the environment), then:

```
python3 scripts/run.py --top systolic64 --period 1.8 --generic ROWS=64 --generic COLS=64 hdl/src/systolic64.v
python3 scripts/run.py --top multicore --period 2.5 hdl/src/multicore.v
python3 scripts/run.py --top cva6_mesh --period 12 --generic ROWS=4 --generic COLS=3 hdl/cva6_mesh.f
```

Sources are Verilog or SystemVerilog files, or `.f` file lists: one source per line relative to the list, in the order Vivado must read them (packages first), with `+incdir+<dir>` and `+define+<name>` lines.

| Option | Meaning |
|---|---|
| `--block "8x2 SLICE_X84Y96:SLICE_X103Y111"` | Skip Claude and use this block: 8x2 units in that slice rectangle |
| `--unit NAME` | The repeated module. By default it is the outermost module with 16 or more identical instances (same parameters). With fewer, a deeper module with 16 or more is taken (8 clusters of 8 cores give the core); one found only by elaborating inside a large unit must also hold at least half its logic (12 CVA6 tiles stay the tile, not the FIFOs inside them) |
| `--flat fresh`, `--flat results/runM`, `--flat none`, `--flat only` | Run the flat Vivado baseline, reuse an earlier run's (only fair for the same RTL, clock and Vivado), skip it, or run only the baseline (hours on a large design; later runs reuse it) |
| `--flat-place=-OPTION` | Extra `place_design` options for the flat baseline only |
| `--no-synth-cache` | Synthesize the unit even if an earlier run synthesized the same one (same sources, include files, defines, parameters, part, Vivado and synthesis commands; kept in `build/synth_cache/`), for timing a cold compile |
| `--outside parallel` | Experimental: place and route the logic around the copies in its own Vivado while the block is built, around one placeholder flop per block port, instead of after the array (see multicore below) |

Each run writes `results/runN/` with `report.md` (compile time by step, Fmax against flat, the block and Claude's answer), `final.dcp` (the routed design) and `flat.json`. Logs and intermediate files are in `build/runN/`, with Claude's prompts and answers in `build/runN/claude/`. The exit code is 0 if the result is fully routed within 45 minutes.

## The flow

Timed from RTL to the routed checkpoint. Steps overlap where they can: Claude answers while the top still synthesizes, and RapidWright fills in the units and Vivado loads the device while Claude answers.

| Step | What happens | Minutes (runs 60-62) |
|---|---|---|
| 1. Synthesis | Three Vivado processes in parallel. One elaborates the design with its leaf modules as black boxes, which takes well under a minute and shows every module's instances, parameters and wires; the unit is the outermost module with 16 or more identical instances (see `--unit`). The others synthesize the unit alone, with its instances' parameters, and the top with the unit as a black box, flattened so every unit is a cell of the top (only EDIF is written). Both start at once for the likely unit (`--unit`, the design's only leaf module, or the outermost module instantiated in a generate loop) and start again only if the hierarchy picks another. The likely unit is a black box in the elaboration too, so a processor core is not elaborated; if it has fewer than 16 copies, a second elaboration looks inside it and weighs each module by its elaborated cells. The units' instance names give the unit grid (two indices, as `g_row[3].g_col[5]` or cluster and core; else one row, folded square when units only wire to the logic around them), and the elaborated nets give each unit's wires to its neighbors and to the logic around the units. The step ends when the unit is synthesized; the top's synthesis goes on in the background. A unit synthesized before with the same sources and options is reused from `build/synth_cache/` (a CVA6 tile takes 8 minutes; see `--no-synth-cache`). | 1.3-1.5 |
| 2. Choice | Claude (low effort) reads `scripts/agent_instructions.md` with the unit's resources, the bus widths and the device's clock regions and site columns, and ranks up to 3 candidates. RapidWright checks them against the device in about a second, including whether the SLR crossings fit the SLLs under the copy grid; the first that passes is used, moved by a few slices if its copy grid only fits there. If none passes, Claude is asked again with the problems, up to 3 times. A unit larger than a clock region (a CVA6 tile) gets a rectangle of whole regions, side by side or stacked. Meanwhile the top's synthesis finishes, RapidWright fills its black boxes with the unit's netlist, and the block's Vivado starts and loads the device. | 0.7-1.1 |
| 3. Group | RapidWright groups the units into identical blocks: one block netlist, and the top with every block as a black box. | 0.2-0.5 |
| 4. Block | Vivado places and routes one block in a hard PBlock (`CONTAIN_ROUTING` on, except CE/reset nets), with temporary port flops standing in for the neighbors. Blocks under 20k LUTs get fast settings (`RuntimeOptimized` opt and placement, no fanout replicas). Larger ones get Vivado's full optimization (default opt and placement, fanout replicas with the port flops `DONT_TOUCH`, `phys_opt_design`) at a target 20% tighter than asked (see cva6_mesh). | 3.4-3.6 |
| 5. Array | RapidWright removes the port flops, picks the copy positions and places the copies (ArrayBuilder's own placement rejects a copy that spans clock regions); RWRoute then routes everything between copies, the SLR crossings and the clock in one call: a BUFGCE at `BUFGCE_X2Y0` (where Vivado puts an out-of-context design's clock buffer, so flat and stitched designs time the same kind of clock tree) drives every copy, and RWRoute routes it with the clock network. Every RWRoute call skips RWRoute's last check, which maps every PIP of the design and took 175 s per call on 21 CVA6 copies; Vivado's route status checks the same once, in the timing step. A few block nets that leave the PBlock, or use wires that do not exist at every copy position, are unrouted and routed in each copy. Constant inputs of carry LUTs that ArrayBuilder leaves without a pin get one, as does the A6 input of every LUTCY2, and are routed. Short SLR crossings between copies in adjacent rows are routed again with the SLLs near theirs taken away, so they are long enough to meet hold, when the block's port flops leave at least 1 ns of setup slack. Stitching nets that RWRoute left sharing a node (an SLL bump) are routed again one at a time. Last, clock branches that lead to no sink are removed. Any net RWRoute gives up on is unrouted and routed again in a wider box. With logic around the copies, ArrayBuilder only places them, and Vivado routes in step 6. | 2.5-3.0, plus 0-0.5 rerouting |
| 6. Outside logic | Only when there is logic around the units, which RapidWright cannot place. Vivado, started during step 4 so the device is loaded, opens the array, locks every placed cell and the routing inside each copy, closes each copy's rectangle to other logic (`EXCLUDE_PLACEMENT`), places that logic and routes the whole array (`route_design -preserve -no_psir`: the router's own physical synthesis took 3.7 of run71's 8 routing minutes). | none for systolic64; 12 for 64 cores, 26 for 256 |

Every RapidWright step runs in one JVM (`rapidwright.py serve`), started with the flow, so the device loads once and each step finds the earlier ones' work in memory.

Measured afterwards, outside the compile time: Vivado opens the result only to time it and check its routing (about 10 minutes at 64x64), and runs the same RTL flat as the baseline (about an hour).

## Files

| File | What it does |
|---|---|
| `scripts/run.py` | The run: machine paths, the steps above, the flat baseline and `report.md`. |
| `scripts/agent_instructions.md` | What Claude is told: how the flow uses its answer, the rules a rectangle must meet, and what sets compile time and Fmax on the V80. |
| `scripts/flow.tcl` | The Vivado steps: `hier` (finds the unit), `synth_unit`, `synth_top`, `impl` (the block), `outside` (the logic around the copies), `timing` and `flat`, one per Vivado process. |
| `scripts/rapidwright.py` | The Jython RapidWright steps: `fabric` (the device description), `preload` and `check`, `group` (split into `prefill` and `group_rest`), `harness` and `array`, and `serve`, which runs them all in one JVM for `run.py`. |
| `hdl/src/systolic64.v` | Test design: a parameterized systolic array of `systolic_pe` units, each mapping its multiply-accumulate to one DSP58. |
| `hdl/src/cva6_mesh.sv`, `hdl/cva6_mesh.f` | Test design: a `ROWS` x `COLS` mesh of `cva6_tile`s, each a CVA6 core (64-bit RV64GC with FPU and MMU, write-through caches in block RAM), 64 KB of local memory and a 5-port XY mesh router; the top only wires neighbors together. The file list reads CVA6 from `hdl/third_party/cva6`. |
| `hdl/third_party/cva6/` | The CVA6 v5.3.0 files the tile needs (openhwgroup/cva6 2ef1c1b, with its FPU and common cells), with their licenses (Solderpad 0.51; CVA6 also carries BSD-3 and Apache 2.0 files from Berkeley and SiFive). |
| `hdl/src/multicore.v` | Test design: `NCL` clusters of `NCORE` cores. Each core runs a fixed program from its own instruction ROM (one RAMB18) over a LUTRAM register file and DSP multipliers; each cluster chains its cores and arbitrates their results; the top links the clusters in a ring. |
| `hdl/sim/systolic64_tb.sv`, `hdl/sim/run_xsim.sh` | Randomized testbench and its XSim runner. |

## Results

### systolic64

After the CVA6 and multicore changes (copies placed by `rapidwright.py`, the conflict, detour and constant passes), run96 compiled systolic64 in 10.3 minutes at 384.3 MHz with no route errors, against 9.1 minutes and the same Fmax in run72; the new passes take about 45 seconds of that, and a CVA6 test ran beside it.

**With a real clock tree (since run99, see cva6_mesh) systolic64 is slower and fails hold:** run105 compiled in 13.8 minutes at 342.6 MHz, setup WNS -1.119 ns and hold WNS -0.198 ns (1147 endpoints), with no route errors. The results below timed an ideal clock and are not comparable with flat's. Its worst path is a flop-to-flop hop between horizontally adjacent copies whose clocks arrive 0.64 ns apart, since RWRoute's clock tree has no deskew. The extra 3.5 minutes are mostly the clock in the main route, a larger checkpoint and a loaded machine (load average about 30).

`systolic64` with `ROWS=64 COLS=64`: 4096 PEs, each one DSP58 (every DSP on the V80), at a 1.8 ns target. Flat Vivado reaches 397.3 MHz in 56.8 minutes (run39). `RxC` is a block of R x C PEs.

Example: `report.md` from run60, against the flat baseline (same RTL, clock and Vivado, run fresh in run39 and reused):

| | Flat Vivado | Pre-implemented |
|---|---|---|
| Compile time, RTL to routed checkpoint (min) | 56.8 | 8.8 |
| Fmax (MHz) | 397.3 | 395.9 |
| Setup WNS (ns) | -0.717 | -0.726 |
| Hold WNS (ns) | 0.010 | 0.098 |
| Route errors | 0 | 0 |

Run60's compile time by step, from its report:

| Step | Minutes |
|---|---|
| Synthesis (Vivado synthesizes the unit and elaborates the top; the top's own synthesis finishes during the choice) | 1.5 |
| Choice (Claude picks the block and PBlock, one answer, $0.09; RapidWright checks it fits) | 1.1 |
| Group (RapidWright groups the units into identical blocks) | 0.2 |
| Block (Vivado places and routes one block inside its PBlock) | 3.5 |
| Array (ArrayBuilder stamps the copies; RWRoute routes between them) | 2.5 |
| Reroute (RWRoute retries the nets it gave up on, in a wider box) | 0.0 |
| **Total** | **8.8** |

Claude chose 8x2 blocks in a 16-row rectangle. The block alone closes at 648.9 MHz. All of the 1000 worst paths in the array are flop-to-flop wires between copies in different SLRs (worst datapath 2.17 ns), and RWRoute routed every net in its first pass.

All runs:

| Run | Block (chosen by Claude) | Compile (min) | Fmax (MHz) | vs flat | Route errors |
|---|---|---|---|---|---|
| run72 | 8x4 `SLICE_X90Y92:SLICE_X101Y139` (general flow, final code) | 9.1 | 384.3 | -3.3% | 0 |
| run67 | 8x4 `SLICE_X92Y100:SLICE_X99Y131`, moved down 8 rows (general flow: unit found from the hierarchy) | 9.9 | 391.5 | -1.5% | 0 |
| run62 | 8x2 `SLICE_X92Y96:SLICE_X99Y111` | 10.2 | 397.9 | +0.2% | 0 |
| run61 | 8x2 `SLICE_X94Y108:SLICE_X101Y123` | 8.8 | 375.0 | -5.6% | 0 |
| run60 | 8x2 `SLICE_X90Y96:SLICE_X101Y111` | 8.8 | 395.9 | -0.4% | 0 |
| run59 | 8x2 `SLICE_X90Y96:SLICE_X99Y111` | 11.6 | 402.3 | +1.3% | 0 |
| run58 | 8x2 `SLICE_X92Y100:SLICE_X99Y115` | 9.2 | 395.1 | -0.6% | 0 |
| run57 | 8x4 `SLICE_X92Y92:SLICE_X99Y139` (given with `--block`, default Vivado directives) | 9.6 | 380.1 | -4.3% | 0 |
| run56 | 8x4 `SLICE_X92Y92:SLICE_X99Y139` | 9.5 | 375.4 | -5.5% | 0 |
| run55 | 8x2 `SLICE_X92Y108:SLICE_X99Y123` | 9.8 | 390.9 | -1.6% | 0 |
| run54 | | failed | | | |
| run53 | 8x4 `SLICE_X171Y476:SLICE_X180Y523` | 11.8 | 392.8 | -1.1% | 0 |
| run52 | 8x4 `SLICE_X88Y92:SLICE_X103Y139` | 15.2 | 399.2 | +0.5% | 0 |
| run51 | 8x4 `SLICE_X92Y92:SLICE_X99Y123` (given with `--block`) | 13.2 | 404.9 | +1.9% | 0 |
| run49 | 8x2 `SLICE_X92Y108:SLICE_X99Y123` | 13.5 | 392.8 | -1.1% | 0 |
| run48 | 8x2 `SLICE_X91Y100:SLICE_X100Y115` | 14.8 | 400.6 | +0.8% | 0 |
| run47 | 8x2 `SLICE_X90Y94:SLICE_X101Y109`, moved up 2 rows | 12.5 | 384.9 | -3.1% | 0 |
| run46 | 8x2 `SLICE_X92Y108:SLICE_X99Y123` | 12.3 | 392.8 | -1.1% | 0 |
| run45 | 8x4 `SLICE_X92Y92:SLICE_X99Y123`, moved down 8 rows | 12.5 | 404.9 | +1.9% | 48 |
| run43 | 16x2 `SLICE_X94Y96:SLICE_X117Y111` | 14.2 | 384.0 | -3.3% | 0 |
| run42 | 8x2 `SLICE_X92Y92:SLICE_X99Y107` | 13.3 | 399.8 | +0.6% | 3330 |
| run41 | 2x8 `SLICE_X170Y444:SLICE_X181Y459` | stopped | | | |

Runs 55-62 use the overlapped flow above; runs 58-62 ask Claude at low effort, and runs 60-62 also start Vivado without its user data (below). Run54 failed on a bug of mine in the RapidWright server, fixed for run55. Run57 repeats run56's block with Vivado's default opt and place directives, to check that the faster ones did not cost the array's Fmax. Run59's Vivado steps all ran slow, the block's by 80 s, with nothing in its logs to explain it. Run41 was stopped after 17 minutes of RWRoute congestion, run42's errors were the top's ports, and run45's were 64 nets RWRoute gave up on; the check now rejects run41's block, and the other two are fixed (below). Run51 repeats run45's block with the fix: RWRoute again gave up on the same 64 nets, and the flow rerouted them in 25 seconds. Run48's synthesis took 5.9 minutes because the block's Vivado started alongside it; it now starts after synthesis. The machine is shared (load average 13 to 53), so the same step varies by up to a minute between runs.

- **Compile time is 4.9 to 6.5x shorter than flat: 8.8 to 11.6 minutes against 56.8 (runs 55-62).** Synthesis went from 16-20 minutes (the whole design with its hierarchy kept) to 1.3 to 2.6 before Claude can start, by synthesizing one unit and the wiring between units separately, and reading the unit grid and bus widths from a quick elaboration of the top. Dropping Vivado's final route of the full design saved another 25 to 35 minutes: loading the 64x64 design into Vivado alone takes almost 5.
- **Fmax is within 6% of flat's either way: 375.0 to 404.9 MHz against 397.3 (runs 51-62).** It moves with the block's position more than its size (8x2 blocks gave 375.0 to 402.3), since every failing path is a flop-to-flop wire between copies in different SLRs. RWRoute does not model timing on Versal and routes such a hop in 2.0 to 2.25 ns, where Vivado's timing-driven reroute took 1.75 to 1.82 ns. With that reroute, the same 8x2 block reached 505.8 MHz, but the flow took 53 minutes (run39).
- **The block's orientation decides whether the array routes in minutes.** The `a` bus between columns is 9 bits per PE; the `b`, `res` and `drain` buses between rows are 43. The copy grid's longer side runs up the device, so a block with fewer rows than columns sends the 43-bit buses across each SLR boundary (64 x 43 = 2752 wires), and RWRoute was still congested after 17 minutes (run41, 2x8 blocks; stopped). With the 9-bit bus across (576 wires), it routes in 1 to 1.5 minutes. The V80 has 370 SLLs per SLR boundary in each SLL column, one every 6 slice columns or so, about 9250 under a copy grid across the device: run41 needed 30% of them, the blocks that routed 6%. The check now rejects a block whose crossings need over 15%, and Claude gets the bus widths and the SLL counts.
- **Every SLR crossing is long.** Each SLL spans exactly 75 slice rows, so a flop-to-flop crossing travels about 75 rows however close its two flops sit, which is why crossings take 2 ns or more whatever the block.
- **Claude's choice.** At low effort an answer takes 40 to 65 seconds and $0.06 to $0.14; at medium it took 1 to 3 minutes and $0.14 to $0.32. Asked run56's prompt three times each, low effort's first candidate passed the check every time and medium's two times of three. With the bus widths it has put the narrow bus across the SLR boundaries every time (8x2, 16x2 and 8x4 blocks). Whether copies fit depends on the exact tiles under a rectangle, which Claude cannot see, so candidates a few rows off used to cost a retry of 2 to 5 minutes (run43); the flow now moves them to the nearest legal position in seconds instead (run45, run47).
- **Where the remaining time goes.** About 7 of the 9 minutes are Vivado and RWRoute doing fixed work. The block takes 3.4 to 3.6 minutes in Vivado: 38 s to open any design on this device (even a second time in one session), 8 s to create the clock, 28 s of `opt_design` (24 of them a timing update), and 90 to 100 s of placement, half of it building the placer's view of the whole device. The array takes 2.5 to 3 minutes, 1.2 to 1.4 of them in RWRoute. Elaborating the top's 4096 instances (about 75 s) is what Claude waits for.

The block-size sweep with the earlier flow, which synthesized the whole design and had Vivado reroute the SLR crossings (about 50 minutes per compile, 1.8 ns, run39): 8x1 blocks 495.8 MHz, 8x2 505.8 MHz, 8x4 476.9 MHz. Only 8, 16 and 32 PEs per block fit a 64x64 array on the V80: smaller blocks need more columns of copies than there are DSP column pairs (12), 64-PE blocks need 40-slice-wide rectangles with room for only 6 columns, and 128-PE blocks contain the clock-region center row, which leaves 12 positions.

Speeding up the flow from 11.8-15.2 minutes (runs 51-53) to 8.8-10.2 (runs 60-62):
- **Claude starts before the top is synthesized.** A third Vivado only elaborates the top (`synth_design -rtl`), which gives the same unit grid and bus widths as the synthesized top about a minute sooner, so Claude starts once the unit is done. The top's synthesis was no slower for it.
- **One RapidWright JVM.** `rapidwright.py serve` runs every RapidWright step for the whole compile. The check's view of the device is built during synthesis, so checking candidates takes 1 second instead of 21, and the units are filled into the top while Claude answers, which cut grouping from 31 seconds to 10.
- **The block's Vivado starts at the end of synthesis**, not after the top's, so the device (35 s) has loaded before the block exists.
- **Faster block directives.** `opt_design` and `place_design` with `-directive RuntimeOptimized` save about 25 seconds on the block. The block's own Fmax moved either way (721 against 710 MHz on run53's block, 699 against 720 on run56's), and the array's barely changed (run56 375.4 MHz, run57 with the defaults 380.1).
- **Claude at low effort**, as above: about 40 seconds saved.
- **Vivado starts in 6 to 10 seconds instead of 24 to 36** with `XILINX_LOCAL_USER_DATA=NO`, which stops it reading and syncing `~/.Xilinx` (the Tcl app store and such). Three Vivado processes start at the beginning of the flow, so this comes off the critical path once; the top's synthesis gives the same netlist.
- **Tried and dropped:** skipping `opt_design` (place and route got slower and the block fell to 458 MHz), `place_design -directive Quick` (faster placing, slower routing, 664 MHz), 32 Vivado threads instead of 8 (slower), keeping the preloaded design open while opening the block (no faster), and `RuntimeOptimized` or non-timing-driven synthesis of the top (slower, same netlist).

Fixed along the way:
- **PBlocks on an SLR edge broke every copy.** Long vertical wires turn back at an SLR or device edge, so a block routed within 12 rows of one used wires no copy position has, and RapidWright dropped those nets from every copy. The check rejects such rectangles, and the array step compares every routed node of the block with the same wire at an interior copy position before copying.
- **Top ports.** A top built from EDIF is not marked out of context, so Vivado expected its 3330 ports to reach I/O pads (run42). The group step now marks it.
- **Nets RWRoute gave up on.** A 32-row block fits once per 48-row half region, so its copies sit 32 rows apart, and RWRoute (run by ArrayBuilder with a fixed box of 3 columns and 15 rows around each connection) gave up on 80 SLR crossings across those gaps, on 64 nets (run45). A bigger box alone does not help: each such net also keeps a stub of the block's input routing that does not connect to its new source, and RWRoute never enters another part of a net's own routing, which leaves the sink unreachable. The array step now unroutes those nets and routes them again in a box of 12 columns and 120 rows, in about 25 seconds, with ArrayBuilder's code unchanged (run51). The 16-slice gap limit this replaced is gone, so Claude can pick 8x4 blocks again.
- **Grouping time.** Finding which side of the block each port faces re-scanned every net for each block; it now reuses the net owners computed just before, which cut grouping from 75 to 30 seconds. Each unit's place in the grid is now looked up once, while Claude answers, instead of once per pin.

Open issues:
- **Fmax below the old flow's.** RWRoute is not timing-driven on Versal. Pipelining the buses that cross SLRs in the RTL, or rerouting only the SLR-crossing nets with a timing-aware router, would recover most of the 25% the old flow had.
- **Uncontained control nets.** In narrow PBlocks a CE or reset net routed before containment sometimes leaves the PBlock; up to 64 such nets are unrouted so RWRoute routes them in each copy.

### cva6_mesh

`cva6_mesh` at a 12 ns target (run108: 10.2 ns): CVA6's critical path is 43 logic levels (9.7 ns before placement). Each tile is one CVA6 core (RV64GC with FPU and MMU, 16 KB instruction and 32 KB write-through data cache), 64 KB of local memory and a 5-port XY mesh router: 43.4k LUTs, 16k flops, 52 RAMB36 and 18 DSP58 after synthesis, which takes 8 minutes for one tile. The top only wires neighboring tiles together. Both sizes use the same RTL, clock and Vivado for both flows.

| Mesh | Tiles | Device LUTs | Flat Vivado (min / MHz) | Pre-implemented (min / MHz) | Time | Fmax | Hold | Route errors |
|---|---|---|---|---|---|---|---|---|
| 3x7 | 21 | 42% | 126.3 / 69.0 (run110, 10.2 ns) | 50.8 / 90.0 (run110, final: cold synthesis, full block optimization, 10.2 ns) | 2.5x faster | +30% | -0.122 ns | 0 |
| 3x7 | 21 | 42% | 127.2 / 69.0 (run109, 10.2 ns) | 42.7 / 94.6 (run108, full block optimization, 10.2 ns) | 3.0x faster | +37% | -0.202 ns, 5283 endpoints | 0 |
| 3x7 | 21 | 42% | 114.7 / 70.1 (run86) | 23.4 / 84.4 (run106; 30.9 with a cold synthesis, run99: 28.9) | 4.9x faster (3.7x cold) | +20% | -0.106 ns, 379 endpoints | 0 |
| 3x4 | 12 | 24% | 84.5 / 82.5 (run87) | 25.1 / 84.7 (run107; about 29.6 with a cold synthesis) | 3.4x faster (2.9x cold) | +3% | -0.195 ns, 980 endpoints | 0 |

These runs time a real clock tree (below); hold is not met yet. Before run99 the clock was ideal: run98, 3x7, 47.1 minutes and 77.9 MHz; run97, 3x4, 48.6 minutes and 73.5 MHz. Earlier runs on the way there (same RTL unless noted): run89, 3x7, 44.4 minutes and 77.9 MHz with one constant net in error; run93, 3x4, 48.1 minutes and 54.3 MHz (one mesh bit detoured, 17.9 ns); run84, 3x4, 38.0 minutes and 78.3 MHz with one constant net in error (reset without `max_fanout`). The machine is shared (load average 27 to 68 over these runs), and the same block took 14.1 to 24.4 minutes depending on it.

The 3x4's synthesis step takes 4.1 minutes even with the tile cached: with only 12 copies, a second elaboration looks inside the tile for a smaller unit. Its hold failures are more numerous than the 3x7's (980 endpoints against 379), with the copies at other distances from the clock root.

Run106's compile time by step: synthesis 0.9 (the tile reused from `build/synth_cache`; 8.2 to 8.6 cold), choice 0.6, group 0.1, block 14.1, array 7.5 (2.2 of it lengthening SLR crossings, below), reroute 0.1. Run98's was 8.2, 0.5, 0.1, 20.8, 14.2 and 3.3. The flat run spent 26.7 minutes synthesizing 21 cores, 6.5 optimizing, 33.7 placing and 47.5 routing.

- **This is where the flow pays off.** Flat Vivado's time grows with the number of cores (84.5 to 114.7 minutes from 12 to 21) and its Fmax falls (82.5 to 70.1 MHz). The pre-implemented flow synthesizes, places and routes one core whichever the count, and it keeps the block's timing at 21 copies: setup is met at 12 ns, as in the block alone (block WNS +0.411 ns).

Each core closes timing first (run108, 2026-12-01). One CVA6 tile alone, flat, without a PBlock and at an 8 ns target, reaches 103.3 MHz on the V80, 104.2 on a Kintex UltraScale+ (xcku5p-2) and 58.8 on a Kintex-7 (xc7k160t-2, the Genesys 2's family); upstream CVA6 targets 50 MHz on all its Xilinx boards. Flat Vivado's 70.1 MHz at 3x7 is lost inside the cores: all of its 2000 worst paths are in one core, on CVA6's load path (issue stage, address, TLB, PMP, data cache tag, load unit), with 3 ns more routing than in the block. The block flow lost 17 MHz of the core's own, measured on run106's block input in its PBlock:
- **Fast settings at 12 ns: 86.3 MHz** (14 minutes). Vivado stops improving a path once it meets the target, and without fanout replicas the load path keeps nets of 289, 217 and 154 loads.
- **Fast settings at 8 ns: 91.7 MHz** (43 minutes).
- **Full optimization at 8 ns: 98.4 MHz** (32 minutes): default opt, fanout replicas, `phys_opt_design`. The port flops are `DONT_TOUCH`, so port nets keep one load, and the port flop slack stays at +1.8 / +5.5 ns.
- **Without the PBlock: 104.2 MHz**, with the port flops (103.3 without), so the 84%-full PBlock costs about 6 MHz and the port flops nothing.
- **Reset replicas need CLR and PRE routed before containment**, like CE, R and S: otherwise they stay unroutable under `CONTAIN_ROUTING` (one run stuck in `route_design` for over an hour).

Run108 (3x7, 10.2 ns) with these settings: the block reaches 99.0 MHz in 33.6 minutes and the array 94.6 MHz, against 84.4 in run106 and flat's 69.0 at the same target (run109, 127.2 minutes; 70.1 at 12 ns), in 42.7 minutes (block 33.6, array 7.3). Run110 repeats both flows from scratch, one after the other (cold synthesis, 9.4 minutes): flat Vivado gives exactly run109's result in 126.3 minutes, and the pre-implemented flow 90.0 MHz in 50.8 minutes. Claude placed the block in SLR1 (`SLICE_X84Y428`) this time, where it reaches 96.4 MHz alone, against 99.0 in SLR0. In run108, every one of the 1000 worst setup paths, and 5400 of the 5403 hold violations, is inside one copy and crosses its two clock regions. The skew depends on the copy's column and not on the data routes:
- **Copies left of or at the clock root (X5Y7) see -0.42 ns** on their failing setup paths, which run from the copy's left region to its right one, and +0.47 ns on hold paths the other way (X3 to X2, X5 to X4): 5369 of the hold violations.
- **Copies right of the root (X6-X7) see -0.09 ns**, as in the block alone, and 31 hold violations.
- **The region farther from the root gets the clock about 0.47 ns later.** RWRoute's clock reaches the regions with no deskew. Vivado rebuilds exactly the same tree when it routes the clock alone (setup and hold unchanged to the picosecond), so the difference is Vivado's deskew step, `update_clock_routing`, which crashes on these designs (segfault in timing, in `HDPYNetProxy`, on run106 and run108, also with one thread; RapidWright finds every physical net matching its logical one).

Speeding it up from 47.1 to 23.4 minutes (runs 99-106):
- **RWRoute's last check took 175 s per call.** Every RWRoute call ends with `checkPIPsUsage`, which maps every PIP of the design to its nets on one thread: 175 of the 184 s of a call that routed 12 connections on 21 CVA6 copies. The array step made five such calls. `rapidwright.py` subclasses the router without that check (Vivado's route status checks the same in the timing step) and routes the constant pins and the clock in the main call: the array step went from 17.5 to about 5 minutes.
- **Default placement for a large block.** RuntimeOptimized placement left the CVA6 block congested: routing took 15 of the block's 20.8 minutes, 8.4 of them clearing 22,949 overlaps in the router's first iteration. With Vivado's default placement (30 s slower) the router finished in 9.4 minutes against 19.2 under the same load, and the block met 12 ns (WNS +0.411 against -0.264). RuntimeOptimized routing was slower still (16 minutes, -0.753), and `AltSpreadLogic_medium` placed exactly as the default. Small blocks keep RuntimeOptimized, which saves systolic64 about 30 s.
- **The unit's synthesis is cached.** No Vivado option shortened the tile's 8 minutes without growing it: `-directive RuntimeOptimized` was 19% faster but 9% larger (56.4k LUTs, over the 90% the block allows), and `-flatten_hierarchy none` no faster. A run with the same sources and options reuses the netlist.
- **Where the block sits changes its routing time.** The same block took 7.7 minutes in its router's first iteration at `SLICE_X84Y92:SLICE_X163Y187` (SLR0) and 17 at `SLICE_X164Y428:SLICE_X243Y523` (SLR1, run100): a PBlock choice that fits equally well can double the block's compile time.

The real clock:
- **Until run98 the copies' clock was never built.** ArrayBuilder removes the block's clock buffer and adds one only to an array without a top design, so the clock ran from the port to all 380,000 flops unrouted, and Vivado timed it as ideal, with a default 0.6 ns of jitter, where the flat run had a buffer and a routed tree. Those Fmax numbers were not comparable with flat's, and the design could not have been made into a bitstream. The array step now drives the copies from a BUFGCE at `BUFGCE_X2Y0`, where Vivado puts the flat run's buffer, and RWRoute routes it (6 s). Branches of that route that lead to no sink are then removed (one per run, at the SLR0/SLR1 boundary, which Vivado reports as an antenna).
- **The real clock exposed hold violations** (run99: 452 endpoints, worst -0.163 ns). 377 were inside copies, between a copy's two clock regions; 75 were mesh links crossing the SLR1/SLR2 boundary between copies in adjacent rows (Y7 and Y8), over one SLL in 0.5 to 0.9 ns. Those crossings are now routed again with the SLLs near theirs taken away (596 nets, 2.2 minutes): run106 has 379 failing endpoints, worst -0.106 ns, all but a few inside copies. The block's port flops must leave 1 ns of setup slack for this; systolic64's crossings, its critical paths, are left as they are.
- **Inside a copy, the clock skew is RWRoute's.** In the block, Vivado's clock reached the two ends of a failing path with -0.10 ns of skew; in the array, RWRoute's tree gives the same path +0.50 ns. The data routes are identical. RWRoute's Versal clock routing balances the vertical distribution but sets no deskew, so the clock reaches regions farther from the root later: 0.2 to 0.4 ns per region. Tried and dropped: a 0.25 ns hold margin in the block (failures 377 to 344, worst -0.088, but setup fell to -0.028 and the block took 3.5 minutes more), and Vivado fixing hold on the failing nets after opening the array (8 minutes to open, 21 to reroute 434 nets, and hold unchanged). A vertical block (two regions stacked) would keep a copy in one clock column, but a CVA6 tile's 52 RAMB36 do not fit an even column's 48 (run102).
- **A CVA6 tile does not fit one clock region** (3840 slices, 48 RAMB36): it needs 7195 slices at 90% LUT use and 52 RAMB36. Blocks may now span whole regions; Claude chose two regions side by side (`SLICE_X84Y92:SLICE_X163Y187`, 84% LUT use). ArrayBuilder's own placement rejects a copy that spans clock regions, so `rapidwright.py` places the copies itself.
- **The V80 holds at most 21 such copies.** A unit with DSPs fits only the six DSP columns of regions (X2 to X7), so a two-region block has 3 positions per row, and only 7 region rows are full height (Y2-3, Y5-7, Y8-9): a 3x7 mesh fills them all. Flat Vivado has no such limit (it spreads a core over any region), so the largest pre-implemented design is smaller than the largest flat one for big units.
- **A high-fanout net into every copy must be registered inside the unit.** With the mesh's reset going straight to each tile's 3500 reset pins, the copies' routing of it starts at the removed port flop, so RWRoute had to route 41,500 reset connections across the device and ran past its 30-minute limit (run79). Each tile now registers its reset (two flops), as tiled designs do; the top's reset then reaches 12 pins.
- **Flat Vivado 2024.2 crashes on that RTL** (segfault in `PLFBUFGReplicator::replicateHFNet`, placement phase 2.6, BUFG_FABRIC replication of the 12 or 21 tile resets, 3500 loads each; runs 80, 81, 85). `place_design -no_bufg_opt` does not apply to Versal. `(* max_fanout = 256 *)` on the tile's reset register avoids it, and both flows use that RTL.
- **Carry LUTs need their A6 input tied.** Vivado ties the A6 input of every LUTCY2 (the 6-input half of a LUT6CY carry LUT) to VCC without a pin in the netlist. RapidWright drops that route with the block's constants, and RWRoute gives back a pin to all but two per CVA6 copy, which Vivado then reports as unrouted nodes of VCC (one net in error in runs 84-89). The array step now gives every LUTCY2 without one an A6 pin and routes it (24 pins on 12 copies).

Fixed along the way (each found on a CVA6 run):
- **File lists.** Sources can be a `.f` list with include directories; the black-box copies of modules are written with their headers parsed by bracket depth, so SystemVerilog headers with imports, type parameters and struct localparams survive.
- **Finding a large unit.** The likely unit (outermost module in a generate loop) is a black box during the hierarchy scan, so CVA6 is never elaborated; with fewer than 16 copies a second scan looks inside and weighs modules by their elaborated cells, so 12 tiles stay the unit rather than the FIFOs in them (`lzc` has 780 instances, all with different parameters).
- **Nets that do not relocate.** A few block nets used wires that do not exist at every copy position (2 of 59k in run82); they are unrouted and routed in each copy instead of failing the run.
- **Mesh links across an SLR.** RWRoute's overlap count misses two nets on one SLL bump: two mesh bits of each top-row copy ended on the same Laguna nodes (`ERROR: PIPs overused`, 6 nets with conflicts in Vivado, run88). After routing, any stitching net that shares a node with another is routed again alone.
- **Stuck pins.** A reroute in a wider box can still leave a pin or two (run88: 2 of 20 nets); a last pass may move other routes out of the way (soft preserve).
- **Detours.** RWRoute does not route by timing on Versal, and a mesh bit rerouted in the wide box took 472 PIPs and 11 passes through SLL tiles (17.9 ns; run93 at 54.3 MHz). Stitching nets with over 4 times the median PIP count are now routed again together in ArrayBuilder's box (run97: 16 nets, 71 seconds; 73.5 MHz).
- **Constant pins RWRoute leaves open.** After routing, the VCC and GND pins still unrouted are checked against the block: a pin Vivado's block does not have is one it ties inside the site, and is removed (17 on run97, 18 on run98); the rest are routed again, moving other routes aside. One case is still open: with run94's block, a RAM32M16's `RAMH/I` in every copy stayed unrouted (one GND net in error), because Vivado drove it from a LUT it uses as a ground source and ArrayBuilder removes such sources with the block's constants; copying the block's route to it then leaves it without a driver.

### multicore

`multicore` at a 2.5 ns target, 64 cores (`NCL=8 NCORE=8`) unless noted. Each core is about 600 LUTs, 6 DSP58s and one RAMB18; each cluster adds an arbiter and links, and the top a ring and an adder over all clusters. Flat Vivado reaches 247.8 MHz in 12.0 minutes for 64 cores (run63), and 244.1 MHz in 30.1 minutes for 256 (run71). The unit the hierarchy picks: 8 clusters are under the 16-copy threshold, so the core (64 copies, as an 8x8 grid of cluster x core); with 32 clusters (256 cores, `NCL=32`), the cluster. Since run95 each core registers its reset (two flops), which the parallel placement needs (see below); the runs in the table used the reset directly.

| Run | Cores | Unit, block (chosen by Claude) | Compile (min) | Fmax (MHz) | vs flat | Route errors |
|---|---|---|---|---|---|---|
| run71 | 256 | `mc_cluster`, 1x1 `SLICE_X96Y92:SLICE_X119Y139` | 36.4 | 149.1 | -38.9% | 0 |
| run70 | 256 | `mc_cluster`, 1x1 | stopped | | | |
| run69 | 64 | `mc_core`, 1x8 `SLICE_X92Y92:SLICE_X117Y139` | 24.2 | 227.7 | -8.1% | 0 |
| run68 | 64 | `mc_core`, 1x8 `SLICE_X88Y92:SLICE_X111Y139` | 23.8 | 172.6 | -30.3% | 1 |
| run66 | 64 | `mc_core`, 2x2 `SLICE_X94Y92:SLICE_X105Y139` | 43.0 | 160.7 | -35.1% | 0 |
| run65 | 64 | `mc_core`, 2x2 | failed | | | |
| run64 | 64 | `mc_core`, 2x2 | stopped | | | |
| run63 | 64 | `mc_core`, 2x4, moved right 1 column | failed | | | |

Run69's compile time by step: synthesis 1.3, choice 0.4, group 0.0, block 6.8 (8 cores, 48 DSPs), array 3.4, outside logic 12.3 (Vivado: 1.2 to open the array, 1.0 to lock it, 5.6 to place 6565 cells, 3.7 to route).

- **The general flow works end to end on a design that is not a grid of PEs**: the unit found two levels down, logic around the units placed and routed by Vivado, 0 route errors (runs 66, 69, 71). Systolic64 is unchanged by it: 9.1 and 9.9 minutes, 384.3 and 391.5 MHz (runs 72 and 67).
- **It does not beat flat on these designs**, in time or Fmax: 24.2 minutes against 12.0 for 64 cores, 36.4 against 30.1 for 256. The pass over the logic around the copies alone takes 12 minutes at 64 cores: Vivado opens the whole array, and about 2.6 minutes of its placement is setup that grows with the whole design (building its netlist, committing the locked cells' placement), however few cells it places. At 256 cores that pass took 26 minutes (11.7 placing 2798 cells). The parallel alternative, Vivado placing that logic in its own PBlock while the block runs, would take it off the critical path, but needs a stand-in for each copy: Vivado will not place or route around black boxes (DRC INBB-3), even with `update_design -buffer_ports`.
- **The block should keep a cluster's cores together.** With 2x2 blocks (run66), one cluster's eight cores sat in four copies up to two SLRs apart, and its arbiter's paths reached 5.9 ns: 160.7 MHz. Claude is now told which units share an enclosing module, and chose whole clusters (1x8) since; copies wired only to logic around them also take the squarest grid rather than one tall column (run68's column put the top's adder 370 rows from some clusters). Run69 reached 227.7 MHz, 8% under flat.
- **Logic that spans every copy is slow.** The top's adder over all clusters is one cycle of 10 or more logic levels. With 32 copies spread over the device (a 48-row cluster block fits once per 96-row clock region), its inputs come from up to 400 rows away: 6.4 ns, 149.1 MHz (run71).

**Placing the logic around the copies in parallel (`--outside parallel`, experimental).** Its own Vivado places and routes that logic while the block is built: each block is filled with one placeholder flop per port bit (`rapidwright.py shell`), held in its copy's rectangle with `EXCLUDE_PLACEMENT`, and taken out again afterwards (`unshell`); ArrayBuilder then stamps the copies into that placed design and RWRoute connects them. On 64 cores with the reset registered in each core (run95, flat 12.1 minutes and 262.8 MHz), it finished in 5 minutes, before the 6.2-minute block, and the compile took 13.5 minutes against 24.2 with the pass at the end. But Vivado then read 4922 pins of the logic around the copies as unplaced (6976 nets in error), although RapidWright's checkpoint has those cells placed, so it is not the default yet. Found on the way: Vivado finds an EDIF top only in a file named after it; it gives every block its own cell and may add ports to it (a replicated net's alias), so the shell is placed without fanout replication or physical synthesis; and it puts input-register cells (`CE1_IMR`) in the placeholders' sites, so whole sites are removed.

Fixed along the way (each found on a multicore run):
- **LUTRAM write enables** route only from SLL tiles, like CE and reset pins, so they are routed before containment too (run63).
- **RAMB18s** need their own PBlock range; a RAMB36 range does not cover them.
- **Locking the array** with `lock_design -level routing` and then unlocking the clock and constants ran over 25 minutes (run64); locking placement and fixing only fully routed signal nets takes seconds. Each copy's rectangle is closed to other logic (`EXCLUDE_PLACEMENT`): placed inside one, a cell found the copy's fixed routes on the wires into its pins and the router stalled.
- **Carry-LUT constants.** The LUTCY parts of a LUT6CY see a constant through the macro's own net, which leads to the unit's `<const1>`, not VCC, so ArrayBuilder gave them no pin and Vivado could not route 384 of them. The array step now adds and routes those pins (19456 for 64 cores, in 4 s). The same for LUTRAM parts left 24 GND pins unroutable (run65), so it is limited to carry LUTs.
- **RWRoute and the reset.** RWRoute could not reach the reset pins of some copies and spent minutes searching before giving up (17 more minutes rerouting in run66; over 15 minutes in run70's first iteration). With logic around the copies, ArrayBuilder now only places them, and Vivado routes the whole array with that logic; its `-preserve` keeps the routes inside the copies and saved a third of the routing time.
- **Copy placement.** ArrayNetlistGraph, which ArrayBuilder uses to arrange copies, needs wires between copies; grouping now writes each copy's place in the grid itself.

## Test

```
hdl/sim/run_xsim.sh 16 16 32 200 1    # ROWS COLS ACC_W NUM_TESTS SEED
```
