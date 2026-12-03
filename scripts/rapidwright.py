# The RapidWright steps of the flow, run by run.py in one JVM (rapidwright.py serve <queue dir>),
# so the device loads once. Each step's arguments are listed where run.py sends it.

import json
import os
import re
import sys
import time

from com.xilinx.rapidwright.design import ClockTools, Design, DesignTools, Module, Net, NetTools
from com.xilinx.rapidwright.design.blocks import PBlock
from com.xilinx.rapidwright.design.tools import ArrayBuilder, ArrayBuilderConfig, InlineFlopTools
from com.xilinx.rapidwright.edif import EDIFCell, EDIFCellInst, EDIFDirection, EDIFHierNet, EDIFTools
from com.xilinx.rapidwright.device import IntentCode, Node
from com.xilinx.rapidwright.rwroute import PartialRouter, RouteNodeGraph, RWRoute, RWRouteConfig
from com.xilinx.rapidwright.tests import CodePerfTracker
from java.lang import Boolean, Throwable
from java.util import ArrayList, HashSet
from java.util.function import Function


class FastRouter(PartialRouter):
    """RWRoute's partial router without its last check, checkPIPsUsage, which maps every PIP of the
    design to its nets on one thread: 175 of the 184 s of a call that routed 12 connections on 21
    CVA6 copies, whatever the call routed. Vivado's route status in the timing step checks the
    same thing once, and separate_conflicts checks the nets between copies."""
    blocked = ()
    clock_root = None

    def checkPIPsUsage(self):
        pass

    def routeGlobalClkNets(self):
        if not self.clock_root:
            return self.super__routeGlobalClkNets()
        graph = ROUTING_GRAPH.get(self)
        for clk in CLK_NETS.get(self):
            # As RWRoute.routeGlobalClkNet: its pins were preserved for it until now.
            for pin in clk.getPins():
                UNPRESERVE.invoke(graph, [pin.getConnectedNode()])
            clk.unroute()
            route_clock_from(DESIGN.get(self), clk.getName(), self.clock_root, RouterStatus(self, clk))
            PRESERVE_NET.invoke(self, [clk, False])
            if clk.hasPIPs():
                clk.getSource().setRouted(True)

    def run(self):
        self.preprocess()
        self.initialize()
        if self.blocked:
            # Nodes this call must not use, held by a net outside the design (lengthen_crossings).
            graph, holder = ROUTING_GRAPH.get(self), Net("rwroute_blocked")
            for node in self.blocked:
                PRESERVE.invoke(graph, [node, holder])
        self.route()


ROUTING_GRAPH = RWRoute.getDeclaredField("routingGraph")
ROUTING_GRAPH.setAccessible(True)
PRESERVE = RouteNodeGraph.getDeclaredMethod("preserve", [Node, Net])
PRESERVE.setAccessible(True)
UNPRESERVE = RouteNodeGraph.getDeclaredMethod("unpreserve", [Node])
CLK_NETS = RWRoute.getDeclaredField("clkNets")
DESIGN = RWRoute.getDeclaredField("design")
DESIGN.setAccessible(True)
CLK_NETS.setAccessible(True)
PRESERVE_NET = RWRoute.getDeclaredMethod("preserveNet", [Net, Boolean.TYPE])
PRESERVE_NET.setAccessible(True)
NODE_STATUS = RWRoute.getDeclaredMethod("getGlobalRoutingNodeStatus", [Net, Node])
NODE_STATUS.setAccessible(True)


class RouterStatus(Function):
    """RWRoute's own view of a node for a clock: free, already this clock's, or another net's (the
    copies' routes, preserved)."""
    def __init__(self, router, clk):
        self.router, self.clk = router, clk

    def apply(self, node):
        return NODE_STATUS.invoke(self.router, [self.clk, node])


# The array's clock root (clock_root), once the array step knows it: every RWRoute call routes the
# clock from it. Later partial routes route the clock again too (run110: in the main route and
# again with the detours), and those used RWRoute's own root, so run113 and run115 ended with it.
ARRAY_CLOCK_ROOT = [None]


def rwroute(design, args, pins, soft_preserve, blocked=()):
    """PartialRouter.routeDesignWithUserDefinedArguments with FastRouter. pins None routes every
    unrouted pin of the design; blocked lists nodes the call may not use."""
    if pins is None:
        PartialRouter.preprocess(design)
        pins = PartialRouter.getUnroutedPins(design)
    router = FastRouter(design, RWRouteConfig(args), pins, soft_preserve)
    router.blocked = blocked
    router.clock_root = ARRAY_CLOCK_ROOT[0]
    router.run()


# The boxes the repair passes route in: ArrayBuilder's own (3 columns, 15 rows around each
# connection, fixed), or a wide one, which reached what that box could not (run45: 80 SLR crossings).
FIXED_BOX = ["--fixBoundingBox"]
WIDE_BOX = ["--boundingBoxExtensionX", "12", "--boundingBoxExtensionY", "120"]


def reroute(design, pins, box, soft=False, blocked=()):
    """Routes the pins again in the box, non-timing-driven (RWRoute has no Versal timing model).
    soft lets the call move other nets' routes aside and route those again."""
    if pins:
        rwroute(design, box + ["--useUTurnNodes", "--nonTimingDriven", "--maxIterations", "30"], pins, soft, blocked)


def route_again(design, nets, box, blocked=()):
    """Unroutes the nets and routes them in the box; what stays open gets a last pass in the wide
    box, allowed to move other routes. Returns the pins still open."""
    pins = []
    for net in nets:
        net.unroute()
        pins += list(net.getSinkPins())
    reroute(design, pins, box, blocked=blocked)
    for net in nets:
        DesignTools.updatePinsIsRouted(net)
    reroute(design, [p for p in pins if not p.isRouted()], WIDE_BOX, soft=True)
    for net in nets:
        DesignTools.updatePinsIsRouted(net)
    return [p for p in pins if not p.isRouted()]


# A checkpoint Vivado writes has an encrypted netlist, and RapidWright decrypts it by running
# Vivado again. flow.tcl writes the netlist next to its checkpoints, so this reads it from there.
def read_checkpoint(dcp):
    edf = dcp[:-len(".dcp")] + ".edf"
    if os.path.exists(edf):
        return Design.readCheckpoint(dcp, edf)
    return Design.readCheckpoint(dcp)


# Closed at once: under serve the JVM keeps running, so an unclosed file may never be flushed.
def write_json(path, data):
    f = open(path, "w")
    json.dump(data, f, indent=1)
    f.close()


class Failed(Exception):
    pass


def die(msg):
    raise Failed(msg)


# Fills the empty unit instances of the top netlist (synthesized with the unit as a black box)
# with the unit's own netlist, so every unit references one synthesized cell.
def fill_units(top_edf, unit_edf, unit_cell):
    netlist = EDIFTools.readEdifFile(top_edf)
    unit = EDIFTools.readEdifFile(unit_edf).getTopCell()
    top = netlist.getTopCell()
    insts = [i for i in top.getCellInsts() if re.sub(r"__\d+$", "", i.getCellType().getName()) == unit_cell]
    if not insts:
        die("no black-box instances of %s in the top" % unit_cell)
    for name in set(i.getCellType().getName() for i in insts):
        netlist.getWorkLibrary().removeCell(name)
    netlist.migrateCellAndSubCells(unit)
    for inst in insts:
        inst.setCellType(unit)
        inst.removeProperty("black_box")
    netlist.resetParentNetMap()
    return netlist


# Groups repeated sibling instances into identical blocks that all reference one shared
# cell. RegroupInstances can't do this: it makes a separate cell per group, with port names
# and port sets that vary by position, and ArrayBuilder needs identical interfaces. The unit
# grid file gives each unit instance's row and column ("name<TAB>row<TAB>col"); the top is
# flattened, so every unit is a cell of the top. Writes one block, the top with every block as a
# black box, and each block's place in the copy grid. It runs in two halves: everything up to
# the yield needs only the netlists, so serve does it while the block is still being chosen.
def grouping(top_edf, unit_edf, unit_cell, grid_path):
    netlist = fill_units(top_edf, unit_edf, unit_cell)
    design = Design(netlist)
    # Synthesized out of context: the top's ports connect to other logic, not to I/O pads.
    design.setDesignOutOfContext(True)
    design.setAutoIOBuffers(False)
    top = netlist.getTopCell()

    clock_net = ClockTools.getClockFromDesign(design)
    if clock_net is None or "/" in clock_net.getHierarchicalNetName():
        die("no top-level clock found: %s" % clock_net)
    clock = clock_net.getHierarchicalNetName()


    def is_unit(inst):
        # Synthesis uniquifies each instance's cell (systolic_pe__1), so compare the RTL name.
        return re.sub(r"__\d+$", "", inst.getCellType().getName()) == unit_cell


    grid = {}
    for line in open(grid_path).read().splitlines():
        if line.strip():
            name, r, c = line.split("\t")
            grid[name] = (int(r), int(c))
    units = {}
    for inst in top.getCellInsts():
        if not is_unit(inst):
            continue
        if inst.getName() not in grid:
            die("instance %s of %s is not in the unit grid" % (inst.getName(), unit_cell))
        units[grid[inst.getName()]] = inst
    if len(units) != len(grid):
        die("%d of the %d units in the grid are missing from the top" % (len(grid) - len(units), len(grid)))

    if not units:
        die("no top-level instances of %s" % unit_cell)
    rows = max(r for r, c in units) + 1
    cols = max(c for r, c in units) + 1
    if len(units) != rows * cols:
        die("%d units do not fill a %dx%d grid" % (len(units), rows, cols))


    def signature_of(cell):
        # Compares contents, not names, because each instance has its own uniquified cell.
        insts = sorted((i.getName(), i.getCellType().getName()) for i in cell.getCellInsts())
        nets = sorted(
            sorted((pi.getFullName() for pi in net.getPortInsts()))
            for net in cell.getNets()
        )
        return (insts, nets)


    # Every copy is stamped from one implementation, so a unit that differs would silently
    # change the design's function.
    reference = signature_of(units[(0, 0)].getCellType())
    for key, inst in sorted(units.items()):
        if signature_of(inst.getCellType()) != reference:
            die("unit %s (%s) differs from unit (0, 0)" % (inst.getName(), inst.getCellType().getName()))

    unit_at = dict((inst.getName(), key) for key, inst in units.items())
    rest = yield  # group_rest sends the rest of the arguments
    block_dcp, top_dcp, info_path, side_map_path, blocks_path = rest[0:5]
    block_rows, block_cols, period = int(rest[5]), int(rest[6]), rest[7]
    free_rows, free_cols = int(rest[8]), int(rest[9])
    if rows % block_rows or cols % block_cols:
        die("block %dx%d does not divide grid %dx%d" % (block_rows, block_cols, rows, cols))

    # A pin is (local row, local column, pin name). Record each block's use of every pin.
    tiles = [(r, c) for r in range(rows // block_rows) for c in range(cols // block_cols)]
    pin_info = {}
    pin_nets = {}
    for (r, c), inst in units.items():
        tile = (r // block_rows, c // block_cols)
        for port_inst in list(inst.getPortInsts()):
            net = port_inst.getNet()
            if net is None:
                continue
            pin = (r % block_rows, c % block_cols, port_inst.getName())
            pin_info[pin] = (port_inst.getPort(), port_inst.getIndex())
            pin_nets.setdefault(pin, {})[tile] = net.getName()

    # A net is internal if every connection is a pin of one block. Internal wiring must be the
    # same in every block, or the blocks are not copies. Owners are cached per net, because the
    # clock and reset reach every unit and recomputing them per pin is quadratic in array size.
    owners_of = {}
    def owners_of_net(net_name):
        if net_name not in owners_of:
            owners = set()
            for port_inst in top.getNet(net_name).getPortInsts():
                cell_inst = port_inst.getCellInst()
                at = unit_at.get(cell_inst.getName()) if cell_inst is not None else None
                owners.add(None if at is None else (at[0] // block_rows, at[1] // block_cols))
            owners_of[net_name] = owners
        return owners_of[net_name]

    internal = {}
    for pin, nets in pin_nets.items():
        for tile, net_name in nets.items():
            if owners_of_net(net_name) == set([tile]):
                internal.setdefault(tile, {}).setdefault(net_name, []).append(pin)

    shapes = set()
    for tile in tiles:
        shapes.add(frozenset(frozenset(pins) for pins in internal.get(tile, {}).values()))
    if len(shapes) != 1:
        die("blocks have %d different internal wiring patterns" % len(shapes))
    internal_pins = set(pin for pins in shapes.pop() for pin in pins)

    # Every other pin goes to a port. Pins share a port only if they are on the same net in
    # every block, so a constant shared in one edge block can't merge ports for all of them.
    port_groups = {}
    for pin, nets in pin_nets.items():
        if pin in internal_pins:
            if len(nets) != len(tiles):
                die("pin %s is internal in only some blocks" % str(pin))
            continue
        signature = tuple(nets.get(tile) for tile in tiles)
        port_groups.setdefault(signature, []).append(pin)

    block = EDIFCell(netlist.getWorkLibrary(), "pblock_unit_block")
    children = {}
    for r in range(block_rows):
        for c in range(block_cols):
            children[(r, c)] = block.createChildCellInst("u_%d_%d" % (r, c), units[(r, c)].getCellType())


    def connect(net, pin):
        port, index = pin_info[pin]
        net.createPortInst(port, index, children[pin[:2]])


    # Wiring is taken from the first block, and the check above makes it the same for all.
    for index, pins in enumerate(sorted(internal.get(tiles[0], {}).values())):
        net = block.createNet("internal_%d" % index)
        for pin in pins:
            connect(net, pin)

    ports = []
    for signature, pins in sorted(port_groups.items(), key=lambda item: sorted(item[1])):
        pins = sorted(pins)
        if all(name == clock for name in signature):
            name = clock
        else:
            name = "u%d_%d_%s" % (pins[0][0], pins[0][1], re.sub(r"\W", "_", pins[0][2]))
        is_output = any(pin_info[pin][0].isOutput() for pin in pins)
        port = block.createPort(name, EDIFDirection.OUTPUT if is_output else EDIFDirection.INPUT, 1)
        net = block.createNet(name)
        net.createPortInst(port)
        for pin in pins:
            connect(net, pin)
        ports.append((port, signature))


    def side_of(signature):
        # The PBlock side facing the neighbor this port connects to. Ports shared by many blocks,
        # such as a reset, have no one neighbor and use TOP.
        sides = set()
        for tile_index, tile in enumerate(tiles):
            if signature[tile_index] is None:
                continue
            for other in owners_of_net(signature[tile_index]):
                if other is None:
                    continue
                dr, dc = other[0] - tile[0], other[1] - tile[1]
                if dr == 0 and dc > 0:
                    sides.add("RIGHT")
                elif dr == 0 and dc < 0:
                    sides.add("LEFT")
                elif dc == 0 and dr > 0:
                    sides.add("BOTTOM")
                elif dc == 0 and dr < 0:
                    sides.add("TOP")
        return sides.pop() if len(sides) == 1 else "TOP"


    # Tells the port flops and the copy grid (blocks.txt) where each port's neighbor is, so a port that
    # feeds the next block sits on the edge facing it. The V80 fits more copies of a PBlock
    # vertically than horizontally (18 rows against 15 columns for a quarter-region block), so
    # the longer side of the block grid runs along Y. A square grid puts the larger bus along X
    # instead: SLRs are stacked vertically, so that leaves fewer nets crossing one.
    sides = dict((port.getName(), side_of(signature)) for port, signature in ports if port.getName() != clock)
    vertical = len([s for s in sides.values() if s in ("TOP", "BOTTOM")])
    grid_rows, grid_cols = rows // block_rows, cols // block_cols
    if grid_rows != grid_cols:
        transpose = grid_cols > grid_rows
    else:
        transpose = vertical > len(sides) - vertical
    if transpose:
        swap = {"TOP": "LEFT", "BOTTOM": "RIGHT", "LEFT": "TOP", "RIGHT": "BOTTOM"}
        sides = dict((name, swap[side]) for name, side in sides.items())
    side_map = open(side_map_path, "w")
    for name, side in sorted(sides.items()):
        side_map.write("%s %s\n" % (name, side))
    side_map.close()

    # Each block's place in the copy grid, rows counted down the grid as the sides are: the block
    # below a block's BOTTOM ports is one row down. Turned with the sides.
    # Copies wired only to the logic around them go in run.py's squarest grid, in order.
    blocks_out = open(blocks_path, "w")
    for index, (r, c) in enumerate(tiles):
        if free_cols:
            row, col = index // free_cols, index % free_cols
        else:
            row, col = (c, r) if transpose else (r, c)
        blocks_out.write("block_%d_%d %d %d\n" % (r, c, row, col))
    blocks_out.close()

    # Replace the units in the top with block instances.
    for inst in units.values():
        for port_inst in list(inst.getPortInsts()):
            if port_inst.getNet() is not None:
                port_inst.getNet().removePortInst(port_inst)
        top.removeCellInst(inst)
    for tile_nets in internal.values():
        for net_name in tile_nets:
            top.removeNet(net_name)

    for tile_index, tile in enumerate(tiles):
        inst = top.createChildCellInst("block_%d_%d" % tile, block)
        for port, signature in ports:
            if signature[tile_index] is not None:
                top.getNet(signature[tile_index]).createPortInst(port, inst)

    netlist.resetParentNetMap()
    # The logic around the units, which Vivado places once the copies are in (run.py).
    outside = len([i for i in top.getCellInsts() if i.getCellType() != block and i.getCellType().getName() not in ("GND", "VCC")])

    block_netlist = EDIFTools.createNewNetlist(top.getCellInst("block_0_0"))
    EDIFTools.ensureCorrectPartInEDIF(block_netlist, design.getPartName())
    block_design = Design(block_netlist)
    block_design.setDesignOutOfContext(True)
    block_design.setAutoIOBuffers(False)
    block_design.writeCheckpoint(block_dcp)

    # Every block becomes an instance of one empty cell with the same ports, as Vivado's
    # update_design -black_box leaves it.
    library = block.getLibrary()
    library.removeCell(block)
    black_box = EDIFCell(library, block.getName())
    for port in block.getPorts():
        black_box.addPort(port)
    for inst in top.getCellInsts():
        if inst.getCellType() == block:
            inst.setCellType(black_box)
            inst.addProperty(EDIFCellInst.BLACK_BOX_PROP, True)
    netlist.removeUnusedCellsFromAllWorkLibraries()
    netlist.resetParentNetMap()
    design.addXDCConstraint("create_clock -name %s -period %s [get_ports %s]" % (clock, period, clock))
    design.writeCheckpoint(top_dcp)

    info = open(info_path, "w")
    info.write("CLOCK %s\nCOPIES %d\nTRANSPOSE %d\nOUTSIDE %d\n" % (clock, len(tiles), int(transpose), outside))
    for side in ("TOP", "BOTTOM", "LEFT", "RIGHT"):
        info.write("PORTS_%s %d\n" % (side, len([s for s in sides.values() if s == side])))
    info.close()
    print("Grouped %d units into %d blocks with %d ports, clock %s; %d cells around them" % (
        len(units), len(tiles), len(ports), clock, outside))
    yield


#   prefill <top.edf> <unit.edf> <unit cell> <unit grid>
#   group_rest <block.dcp> <top_blackbox.dcp> <info.txt> <side map> <blocks.txt> <block rows> <block cols>
#              <clock period> <copy grid rows> <copy grid cols> (0 0 keeps the unit grid's layout)
_prefilled = []


def prefill(args):
    _prefilled.append(grouping(*args))
    next(_prefilled[-1])


def group_rest(args):
    if not _prefilled:
        die("group_rest without prefill")
    _prefilled.pop().send(args)


# harness add <in.dcp> <out.dcp> <clock> <pblock ranges> <side map>; harness remove runs inside array.
# Adds or removes temporary flops on a block's ports, the same way PerformanceExplorer does
# with its ensureExternalRoutability option and a side file. Out of context, a port has no
# driver or load for Vivado to route to, so without the flops those nets stay open. They also
# pull each port's logic toward the PBlock side facing its neighbor. The flops sit outside
# the PBlock and are removed after routing, along with any port route that left the PBlock.
# PBlock.containsTile counts the SLL columns inside the rectangle, unlike CONTAIN_ROUTING.
def harness(args):
    mode, in_dcp, out_dcp, clock, ranges = args[0:5]
    design = read_checkpoint(in_dcp)
    pblock = PBlock(design.getDevice(), ranges)
    netlist = design.getNetlist()

    if mode == "add":
        EDIFTools.removeVivadoBusPreventionAnnotations(netlist)
        netlist.resetParentNetMap()
        side_map = InlineFlopTools.parseSideMap(netlist, args[5])
        InlineFlopTools.createAndPlacePortFlopsOnSide(design, clock, pblock, side_map)
    elif mode == "remove":
        InlineFlopTools.removeInlineFlops(design)
        NetTools.unrouteTopLevelNetsThatLeavePBlock(design, pblock)
        outside = []
        routed = 0
        for net in design.getNets():
            if net.isClockNet() or net.isStaticNet() or not net.hasPIPs():
                continue
            routed += 1
            for pip in net.getPIPs():
                if not pblock.containsTile(pip.getTile()):
                    outside.append("%s (via %s)" % (net.getName(), pip.getTile().getName()))
                    break
        print("Routed nets that leave the PBlock: %d of %d" % (len(outside), routed))
        # Nets on CE and reset pins route without containment (only SLL tiles drive them), and in a
        # narrow PBlock one of them sometimes detours outside. A few such nets are unrouted here, so
        # ArrayBuilder routes them inside each copy along with the stitching; final timing covers
        # them. Many leaving nets mean the PBlock is wrong, and that still fails.
        if len(outside) > MAX_UNCONTAINED:
            die("the block's routing is not contained: %d nets leave the PBlock, e.g. %s" % (len(outside), ", ".join(outside[:3])))
        for entry in outside:
            design.getNet(entry.split(" (via")[0]).unroute()
            print("WARNING: unrouted %s, which left the PBlock; ArrayBuilder routes it in each copy" % entry)
    else:
        die("unknown harness mode " + mode)

    EDIFTools.ensurePreservedInterfaceVivado(netlist)
    design.writeCheckpoint(out_dcp)




# ---- Geometry -------------------------------------------------------------------------------
# A PBlock is a rectangle of slices, written SLICE_X<a>Y<b>:SLICE_X<c>Y<d>. Its footprint is the
# box of device tiles that holds those slices, which also covers the DSP, BRAM and URAM tiles and
# the routing between them. A copy can go wherever the same box of tile types appears, because
# RapidWright relocates a module by a tile offset. Comparing tile types, not just site types,
# keeps clock-row (RCLK) and SLR-boundary rows in the comparison, so a copy never straddles one
# that the original does not. ArrayBuilder's own placement rejects a copy that spans two clock
# regions, so array() places the copies itself.

HARD_SITES = (("DSP", "DSP_X"), ("BRAM", "RAMB36_X"), ("URAM", "URAM288_X"))
# Nets of the block that may be unrouted and left to ArrayBuilder (harness remove, place).
MAX_UNCONTAINED = 64
# Slice rows a PBlock keeps from the top and bottom of its SLR: the longest vertical wire in a
# Versal INT tile spans 12 rows (NN12/SS12). check reports it to run.py as edge_rows_needed.
EDGE_ROWS = 12


def parse_rect(text):
    found = re.match(r"\s*SLICE_X(\d+)Y(\d+):SLICE_X(\d+)Y(\d+)", text)
    if found is None:
        die("cannot parse PBlock " + text)
    x0, y0, x1, y1 = [int(v) for v in found.groups()]
    if x0 > x1 or y0 > y1:
        die("PBlock %s is not lower-left:upper-right" % text)
    return x0, y0, x1, y1


def site_xy(name):
    found = re.match(r"^.+_X(\d+)Y(\d+)$", name)
    return int(found.group(1)), int(found.group(2))


class Geometry(object):
    def __init__(self, device):
        self.device = device
        self.nrows = device.getRows()
        self.ncols = device.getColumns()
        # One string per tile column, one character per tile type, so comparing a column's
        # stretch of tiles is a string comparison. The top and bottom halves of a Versal clock
        # region use mirrored names for the same tiles (REBUF_CLE_LAG_B_CORE and _T_CORE), and
        # RapidWright relocates between them, so the half is dropped from the name.
        codes = {}
        by_ordinal = {}
        self.cols = []
        for c in range(self.ncols):
            chars = []
            for r in range(self.nrows):
                tile = device.getTile(r, c)
                if tile is None:
                    chars.append(u"\x01")
                    continue
                kind = tile.getTileTypeEnum()
                char = by_ordinal.get(kind.ordinal())
                if char is None:
                    name = re.sub(r"_(B|T|BOT|TOP)(?=_|$)", "_V", str(kind))
                    name = re.sub(r"_(BL|TL)(?=_|$)", "_VL", name)
                    name = re.sub(r"_(BR|TR)(?=_|$)", "_VR", name)
                    char = codes.setdefault(name, unichr(0x100 + len(codes)))
                    by_ordinal[kind.ordinal()] = char
                chars.append(char)
            self.cols.append(u"".join(chars))
        self.windows = {}

    def columns_with(self, top, height):
        key = (top, height)
        if key not in self.windows:
            groups = {}
            for c in range(self.ncols):
                groups.setdefault(self.cols[c][top:top + height], []).append(c)
            self.windows[key] = groups
        return self.windows[key]

    def describe(self, rect):
        x0, y0, x1, y1 = rect
        info = {"slices": 0, "slicem": 0, "missing": 0}
        rows, cols, regions, slrs = set(), set(), set(), set()
        for x in range(x0, x1 + 1):
            for y in range(y0, y1 + 1):
                site = self.device.getSite("SLICE_X%dY%d" % (x, y))
                if site is None:
                    info["missing"] += 1
                    continue
                tile = site.getTile()
                rows.add(tile.getRow())
                cols.add(tile.getColumn())
                regions.add(str(site.getClockRegion()))
                slrs.add(tile.getSLR().getId())
                info["slices"] += 1
                if "SLICEM" in str(site.getSiteTypeEnum()):
                    info["slicem"] += 1
        if not rows:
            die("PBlock has no slices")
        info["edge_rows"] = self.rows_to_slr_edge(rect)
        r0, r1, c0, c1 = min(rows), max(rows), min(cols), max(cols)
        info["bbox"] = [r0, r1, c0, c1]
        info["clock_regions"] = sorted(regions)
        info["slrs"] = sorted(slrs)
        info["has_rclk"] = False
        # A RAMB36 range does not cover the RAMB18 sites of the same tiles, so they get their own.
        sites = HARD_SITES + (("BRAM18", "RAMB18_X"),)
        hard = dict((kind, []) for kind, prefix in sites)
        for r in range(r0, r1 + 1):
            for c in range(c0, c1 + 1):
                tile = self.device.getTile(r, c)
                if tile is None:
                    continue
                if "RCLK" in str(tile.getTileTypeEnum()):
                    info["has_rclk"] = True
                for site in tile.getSites():
                    for kind, prefix in sites:
                        if site.getName().startswith(prefix):
                            hard[kind].append(site_xy(site.getName()))
        info["ranges"] = {}
        for kind, prefix in sites:
            info[kind.lower()] = len(hard[kind])
            if hard[kind]:
                xs = [p[0] for p in hard[kind]]
                ys = [p[1] for p in hard[kind]]
                # A Vivado range is a rectangle of sites, so it must hold exactly these sites.
                full = (max(xs) - min(xs) + 1) * (max(ys) - min(ys) + 1) == len(hard[kind])
                info["ranges"][kind] = "%s%dY%d:%s%dY%d%s" % (prefix, min(xs), min(ys), prefix, max(xs), max(ys),
                                                              "" if full else " (not a full rectangle)")
        return info

    # Every lower-left slice (x, y) where a copy of rect fits, mapped to its tile offset. Rows of a
    # rectangle inside one clock region are also kept a whole number of PBlock heights from the original, the rule the flow used before
    # this check existed, so the rows of copies tile the clock regions the same way the original
    # sits in its own.
    def placements(self, rect, info):
        x0, y0, x1, y1 = rect
        r0, r1, c0, c1 = info["bbox"]
        height, width = r1 - r0 + 1, c1 - c0 + 1
        signature = [self.cols[c][r0:r1 + 1] for c in range(c0, c1 + 1)]
        ll = self.device.getSite("SLICE_X%dY%d" % (x0, y0))
        ur = self.device.getSite("SLICE_X%dY%d" % (x1, y1))
        found = {}
        for top in range(0, self.nrows - height + 1):
            for start in self.columns_with(top, height).get(signature[0], []):
                if start + width > self.ncols:
                    continue
                if any(self.cols[start + i][top:top + height] != signature[i] for i in range(1, width)):
                    continue
                dr, dc = top - r0, start - c0
                corners = [self.moved(site, dr, dc) for site in (ll, ur)]
                if None in corners:
                    continue
                if corners[0].getTile().getSLR() != corners[1].getTile().getSLR():
                    continue
                xy = site_xy(corners[0].getName())
                # A rectangle spanning regions is aligned by its tiles alone: the SLRs' regions start
                # at different multiples of its height (Y92 in SLR0, Y332 in SLR1).
                if len(info["clock_regions"]) == 1 and (xy[1] - y0) % (y1 - y0 + 1) != 0:
                    continue
                found[xy] = (dc, dr)
        return found

    def moved(self, site, dr, dc):
        tile = self.device.getTile(site.getTile().getRow() + dr, site.getTile().getColumn() + dc)
        if tile is None:
            return None
        sites = tile.getSites()
        index = site.getSiteIndexInTile()
        return sites[index] if index < len(sites) else None

    # Slice rows between the rectangle and the bottom and top of its SLR (the device edge or an
    # SLR boundary), the smaller of the two. A long vertical wire that would leave the SLR turns
    # back at its edge, so a block routed within EDGE_ROWS of the edge can use wires that do not
    # exist anywhere else, and RapidWright drops every net that uses one from the copies.
    def rows_to_slr_edge(self, rect):
        x0, y0, x1, y1 = rect
        best = None
        for x in (x0, x1):
            low, high = self.device.getSite("SLICE_X%dY%d" % (x, y0)), self.device.getSite("SLICE_X%dY%d" % (x, y1))
            if low is None or high is None:
                continue
            slr = low.getTile().getSLR()
            below = above = 0
            while below <= EDGE_ROWS:
                s = self.device.getSite("SLICE_X%dY%d" % (x, y0 - below - 1))
                if s is None or s.getTile().getSLR() != slr:
                    break
                below += 1
            while above <= EDGE_ROWS:
                s = self.device.getSite("SLICE_X%dY%d" % (x, y1 + above + 1))
                if s is None or s.getTile().getSLR() != slr:
                    break
                above += 1
            near = min(below, above)
            best = near if best is None else min(best, near)
        return best

    def slr_of(self, x, y):
        return self.device.getSite("SLICE_X%dY%d" % (x, y)).getTile().getSLR().getId()

    # The wires that cross an SLR boundary (SLLs), as {lower SLR: {slice column: count}}. On the
    # V80 they sit in SLL tiles every few slice columns, 370 per column per boundary, and each is
    # counted once, from its end in the lower SLR.
    def slls(self):
        if getattr(self, "_slls", None) is None:
            self._slls, wires, slice_x = {}, None, {}
            for tile in self.device.getAllTiles():
                if str(tile.getTileTypeEnum()) != "SLL":
                    continue
                if wires is None:
                    wires = [w for w in range(tile.getWireCount()) if tile.getWireName(w).startswith("UBUMP")]
                for w in wires:
                    node = Node.getNode(tile, w)
                    if node is None:
                        continue
                    slrs = set(x.getTile().getSLR().getId() for x in node.getAllWiresInNode())
                    if len(slrs) != 2 or tile.getSLR().getId() != min(slrs):
                        continue
                    col = tile.getColumn()
                    if col not in slice_x:
                        slice_x[col] = None
                        for dc in (-1, 1, -2, 2, -3, 3):
                            near = self.device.getTile(tile.getRow(), col + dc)
                            names = [s.getName() for s in near.getSites()] if near is not None else []
                            names = [n for n in names if n.startswith("SLICE_X")]
                            if names:
                                slice_x[col] = site_xy(names[0])[0]
                                break
                    by_x = self._slls.setdefault(min(slrs), {})
                    by_x[slice_x[col]] = by_x.get(slice_x[col], 0) + 1
        return self._slls


# Picks a rows x cols grid of copy positions from the legal lower-left slices. Columns are at
# least a PBlock width plus gapx apart and rows a height plus gapy apart, so copies never overlap.
# Every wire between copies in different SLRs pays a direct SLL hop, so the grid with the fewest
# SLR boundaries wins, then the most compact one. Returns None and how far the grid gets in each
# direction when nothing fits.
def choose_grid(geo, positions, width, height, gapx, gapy, rows, cols):
    ys_at = {}
    for x, y in positions:
        ys_at.setdefault(x, set()).add(y)
    picked = []
    for x in sorted(ys_at):
        if len(ys_at[x]) >= rows and (not picked or x - picked[-1] >= width + gapx):
            picked.append(x)
    best, best_rows = None, 0
    for i in range(len(picked) - cols + 1):
        xs = picked[i:i + cols]
        common = sorted(set.intersection(*[ys_at[x] for x in xs]))
        packed = []
        for y in common:
            if not packed or y - packed[-1] >= height + gapy:
                packed.append(y)
        best_rows = max(best_rows, len(packed))
        for j in range(len(packed) - rows + 1):
            ys = packed[j:j + rows]
            slrs = [geo.slr_of(xs[0], y) for y in ys]
            crossings = len([k for k in range(1, rows) if slrs[k] != slrs[k - 1]])
            score = (crossings, ys[-1] - ys[0], xs[-1] - xs[0])
            if best is None or score < best[0]:
                best = (score, xs, ys)
    if best is None:
        # How far the grid gets on its own in each direction, for the error message.
        spaced = []
        for x in sorted(ys_at):
            if not spaced or x - spaced[-1] >= width + gapx:
                spaced.append(x)
        tallest = 0
        for x in ys_at:
            packed = []
            for y in sorted(ys_at[x]):
                if not packed or y - packed[-1] >= height + gapy:
                    packed.append(y)
            tallest = max(tallest, len(packed))
        return None, {"columns": len(spaced), "rows": tallest, "rows_for_cols": best_rows}
    xs, ys = best[1], best[2]
    slr = [geo.slr_of(xs[0], y) for y in ys]
    boundaries = len([k for k in range(1, len(ys)) if slr[k] != slr[k - 1]])
    return {"xs": xs, "ys": ys, "slr_boundaries": boundaries, "slr_adjacent_pairs": boundaries * len(xs),
            "row_gaps": sorted(set(ys[k] - ys[k - 1] - height for k in range(1, len(ys)))),
            "col_gaps": sorted(set(xs[k] - xs[k - 1] - width for k in range(1, len(xs))))}, best_rows


# The device's Geometry with its SLLs counted, built once per JVM: about 15 s.
#   rapidwright.py preload <part>
_geometry = {}


def geometry(part):
    if part not in _geometry:
        from com.xilinx.rapidwright.device import Device
        _geometry[part] = Geometry(Device.getDevice(part))
        _geometry[part].slls()
    return _geometry[part]


def preload(args):
    geo = geometry(args[0])
    spine_reaches(geo.device, 1, 1, 1)  # builds the clock spine lookup ahead of check


# Geometry for each candidate.
#   rapidwright.py check <candidates.json> <out.json>
# Each candidate is {"id", "part", "rect", "rows", "cols"}, where rows and cols are the
# copy grid on the device.
def check(args):
    candidates = json.load(open(args[0]))
    geo = geometry(candidates[0]["part"])
    results = {}
    for cand in candidates:
        rect = parse_rect(cand["rect"])
        info = geo.describe(rect)
        info["edge_rows_needed"] = EDGE_ROWS
        # A rectangle may span clock regions (a processor core is larger than one), but not SLRs.
        if info["missing"] or len(info["slrs"]) != 1:
            info["positions"] = 0
            info["grid"] = None
            info["grid_limit"] = None
            results[cand["id"]] = info
            continue
        positions = geo.placements(rect, info)
        info["positions"] = len(positions)
        grid, limit = choose_grid(geo, positions, rect[2] - rect[0] + 1, rect[3] - rect[1] + 1,
                                  0, 0, cand["rows"], cand["cols"])
        info["grid"] = grid
        info["grid_limit"] = None if grid else limit
        if grid:
            # The SLLs under the copy grid at each SLR boundary it crosses; the fewest set the limit.
            x_lo, x_hi = grid["xs"][0], grid["xs"][-1] + rect[2] - rect[0]
            slrs = sorted(set(geo.slr_of(grid["xs"][0], y) for y in grid["ys"]))
            under = [sum(n for x, n in geo.slls().get(s, {}).items() if x is not None and x_lo <= x <= x_hi)
                     for s in slrs[:-1]]
            grid["slls"] = min(under) if under else None
            grid["clock_root"] = clock_root(geo.device, rect, grid, info)
        results[cand["id"]] = info
    write_json(args[1], results)


def clock_root(device, rect, grid, info):
    """The clock root for the block and the array: the first odd clock region column (Versal
    vertical spines are only in odd ones) beyond the copies whose spine reaches every row they use,
    right of them first, in the block's row.
    - The clock reaches a region later the farther it is from the root's column, about 0.35 ns
      per region. With RWRoute's own root at the copies' center, copies on either side saw opposite
      skew, which the block never saw (runs 99-110). With the root beyond every copy, each copy
      sees the same skew, and flow.tcl routes the block's clock from the same root.
    - Not in a copy's column: a region in the root column skips the horizontal hop.
    - The spine is checked because X9's does not cross the SLR1/SLR2 boundary (run114)."""
    def region(x, y):
        site = device.getSite("SLICE_X%dY%d" % (x, y))
        return None if site is None else site.getTile().getClockRegion()
    def column(x):
        for y in range(grid["ys"][0], grid["ys"][0] + rect[3] - rect[1] + 1):
            if region(x, y) is not None:
                return region(x, y).getInstanceX()
        die("no slice in column %d of the copy grid" % x)
    rows = set()
    for y0 in grid["ys"]:
        for y in (y0, y0 + rect[3] - rect[1]):
            cr = region(grid["xs"][0], y) or region(grid["xs"][-1] + rect[2] - rect[0], y)
            if cr is not None:
                rows.add(cr.getInstanceY())
    lo, hi = min(rows), max(rows)
    left, right = column(grid["xs"][0]), column(grid["xs"][-1] + rect[2] - rect[0])
    candidates = [right + 1 + right % 2, left - 1 - left % 2, right + 1 - right % 2]
    col = next((c for c in candidates if c >= 0 and spine_reaches(device, c, lo, hi)), None)
    if col is None:
        return None
    row = min(int(r.split("Y")[1]) for r in info["clock_regions"])
    return "X%dY%d" % (col, row)


_vroutes = {}


def spine_reaches(device, col, lo, hi):
    """Whether a clock rooted in column col (at the row RWRoute's Versal clock routing would pick)
    reaches the vertical distribution of every row from lo to hi, through clock wires only."""
    from com.xilinx.rapidwright.router import VersalClockRouting
    from java.util import ArrayDeque
    if not _vroutes:
        for tile in device.getAllTiles():
            cr = tile.getClockRegion()
            if cr is None or "CLK" not in str(tile.getTileTypeEnum()):
                continue
            for w in range(tile.getWireCount()):
                if tile.getWireIntentCode(w) == IntentCode.NODE_GLOBAL_VROUTE:
                    node = Node.getNode(tile, w)
                    if node is not None:
                        _vroutes.setdefault((cr.getInstanceX(), cr.getInstanceY()), []).append(node)
    root = VersalClockRouting.getPreferredClockRootYCoord(device, lo, hi)
    root = (lo + hi) // 2 if root is None else root
    spine = set([IntentCode.NODE_GLOBAL_VDISTR, IntentCode.NODE_GLOBAL_VDISTR_LVL1, IntentCode.NODE_GLOBAL_VDISTR_LVL2,
                 IntentCode.NODE_GLOBAL_VDISTR_LVL21, IntentCode.NODE_GLOBAL_VDISTR_LVL3,
                 IntentCode.NODE_GLOBAL_VDISTR_SHARED, IntentCode.NODE_GLOBAL_GCLK, IntentCode.NODE_GLOBAL_VROUTE])
    queue, seen, reached = ArrayDeque(), HashSet(), set()
    for node in _vroutes.get((col, root), []):
        queue.add(node)
        seen.add(node)
    while not queue.isEmpty():
        node = queue.poll()
        cr = node.getTile().getClockRegion()
        if cr is not None and cr.getInstanceX() == col and node.getIntentCode() == IntentCode.NODE_GLOBAL_VDISTR:
            reached.add(cr.getInstanceY())
        for down in node.getAllDownhillNodes():
            if down.getIntentCode() in spine and seen.add(down):
                queue.add(down)
    return all(r in reached for r in range(lo, hi + 1))


def route_clock_from(design, clock, root, status):
    """Routes the copies' clock as RWRoute's Versal clock routing does (GlobalSignalRouting
    symmetricClockRoutingVersal), but from the root column clock_root chose for the block, not
    the copies' center. FastRouter calls it in place of RWRoute's own, with RWRoute's node status:
    marking every node free let the clock's last hops take CNODEs of the copies' reset and
    enable routes (967 conflicts)."""
    from com.xilinx.rapidwright.router import VersalClockRouting
    clk = design.getNet(clock)
    device = design.getDevice()
    lcbs = VersalClockRouting.routeLCBsToSinks(clk, status)
    regions = HashSet()
    for node in lcbs.keySet():
        regions.add(node.getTile().getClockRegion())
    ys = [cr.getInstanceY() for cr in regions]
    col = int(re.match(r"X(\d+)", root).group(1))
    row = VersalClockRouting.getPreferredClockRootYCoord(clk, device, min(ys), max(ys))
    if row is None:
        row = (min(ys) + max(ys)) // 2
    root_cr = device.getClockRegion(row, col)
    start = VersalClockRouting.routeBUFGToNearestRoutingTrack(clk, status)
    hroute = VersalClockRouting.routeToCentroid(clk, start, root_cr, True, status, HashSet())
    if hroute is None:
        die("no clock route from %s to the root %s" % (start, root_cr))
    vroute = VersalClockRouting.routeToCentroid(clk, hroute, root_cr, hroute.getTile().getClockRegion().getRow() == root_cr.getRow(),
                                                status, HashSet())
    if vroute is None:
        die("no vertical clock route at the root %s" % root_cr)
    clk.getLogicalNet().addProperty("CLOCK_ROOT", "%s:%s" % (root_cr, vroute))
    clk.getLogicalNet().addProperty("CLOCK_VTREE_TYPE", "balanced")
    lines = VersalClockRouting.routeToHorizontalDistributionLines(clk, vroute, regions, False, status)
    VersalClockRouting.routeDistributionToLCBs(clk, lines, lcbs, status)
    clk.setPIPs(ArrayList(HashSet(clk.getPIPs())))
    reached = HashSet()
    for pip in clk.getPIPs():
        reached.add(pip.getEndNode())
        reached.add(pip.getStartNode())
    missed = 0
    for pin in clk.getPins():
        if not pin.isOutPin():
            if reached.contains(pin.getConnectedNode()):
                pin.setRouted(True)
            else:
                missed += 1
    print("CLOCK_ROOT %s (asked for column %d): %d PIPs, %d regions, %d pins not reached" % (
        root_cr, col, clk.getPIPs().size(), regions.size(), missed))


# Describes the device for whoever chooses PBlocks.
#   rapidwright.py fabric <part>            one line per clock region
#   rapidwright.py fabric <part> <region>   the site columns of one clock region
def fabric(args):
    from com.xilinx.rapidwright.device import Device
    device = Device.getDevice(args[0])
    columns = {}
    for tile in device.getAllTiles():
        for site in tile.getSites():
            name = site.getName()
            kind = None
            if name.startswith("SLICE_X"):
                kind = "SLICEM" if "SLICEM" in str(site.getSiteTypeEnum()) else "SLICEL"
            else:
                for k, prefix in HARD_SITES:
                    if name.startswith(prefix):
                        kind = k
            if kind is None:
                continue
            region = str(site.getClockRegion())
            x, y = site_xy(name)
            key = (region, tile.getColumn(), kind, name.split("_X")[0], x)
            columns.setdefault(key, []).append(y)
    regions = {}
    for (region, col, kind, prefix, x), ys in columns.items():
        regions.setdefault(region, []).append((col, kind, prefix, x, min(ys), max(ys), len(ys)))
    if len(args) > 1:
        print("Site columns of %s, left to right. A PBlock spans slice columns; the DSP, BRAM and URAM"
              " columns between its slice columns come with it." % args[1])
        for col, kind, prefix, x, lo, hi, n in sorted(regions.get(args[1], [])):
            print("  %-6s %s_X%-4d Y%d..%d (%d sites)" % (kind, prefix, x, lo, hi, n))
        return
    print("Clock regions: name, SLR, slice X range, slice Y range, slices, DSP58, RAMB36, URAM288")
    order = []
    for region, cols in regions.items():
        slices = [c for c in cols if c[1].startswith("SLICE")]
        if not slices:
            continue
        xs = [c[3] for c in slices]
        y_lo = min(c[4] for c in slices)
        y_hi = max(c[5] for c in slices)
        site = device.getSite("SLICE_X%dY%d" % (xs[0], y_lo))
        counts = dict((k, sum(c[6] for c in cols if c[1] == k)) for k in ("DSP", "BRAM", "URAM"))
        order.append((y_lo, min(xs), "  %-7s SLR%d  X%d..%d  Y%d..%d  %5d  %4d  %3d  %3d" % (
            region, site.getTile().getSLR().getId(), min(xs), max(xs), y_lo, y_hi,
            sum(c[6] for c in slices), counts["DSP"], counts["BRAM"], counts["URAM"])))
    for line in sorted(order):
        print(line[2])


# Writes an ArrayBuilder placement file for the implemented block.
#   place(block_routed.dcp, top_blackbox.dcp, blocks.txt, placement.txt, pblock ranges, copy_pblocks.txt, grid.json)
# blocks.txt, from group, puts each copy in the copy grid. ArrayNetlistGraph, which ArrayBuilder
# uses, needs wires between copies to place them, and copies may connect only to logic around them.
# The anchors are the module's own valid placements, kept only where the tile pattern of the
# whole footprint matches (see Geometry), so every copy sees the same clock rows as the original.
def node_shape(node, tile):
    return sorted((w.getTile().getRow() - tile.getRow(), w.getTile().getColumn() - tile.getColumn(), w.getWireName())
                  for w in node.getAllWiresInNode())


# The nets whose routed nodes change shape when moved from the original position to the legal
# anchor farthest from every edge. RapidWright relocates PIPs tile by tile, so a node that turns
# back at an edge in the original (OUT_SS12_BEG -> IN_NN12_END) runs off somewhere else in a copy,
# and ModuleInst/RWRoute leave that net unrouted in every copy.
def edge_only_nets(design, device, anchor, anchors):
    anchors = list(anchors)
    if not anchors:
        return []
    rows = [a.getTile().getRow() for a in anchors]
    cols = [a.getTile().getColumn() for a in anchors]
    mid_r, mid_c = (min(rows) + max(rows)) / 2.0, (min(cols) + max(cols)) / 2.0
    ref = min(anchors, key=lambda a: abs(a.getTile().getRow() - mid_r) + abs(a.getTile().getColumn() - mid_c))
    dr, dc = ref.getTile().getRow() - anchor.getRow(), ref.getTile().getColumn() - anchor.getColumn()
    if dr == 0 and dc == 0:
        return []
    broken = set()
    seen = set()
    for net in design.getNets():
        if net.isStaticNet() or net.isClockNet():
            continue
        for pip in net.getPIPs():
            tile = pip.getTile()
            moved = device.getTile(tile.getRow() + dr, tile.getColumn() + dc)
            for wire, node in ((pip.getStartWireIndex(), pip.getStartNode()), (pip.getEndWireIndex(), pip.getEndNode())):
                key = (tile.getName(), wire)
                if key in seen or node is None:
                    continue
                seen.add(key)
                other = Node.getNode(moved, wire) if moved is not None else None
                if other is None or node_shape(node, tile) != node_shape(other, moved):
                    broken.add(net.getName())
    print("Edge check against %s: %d routed nodes, %d nets that would not relocate" % (ref.getName(), len(seen), len(broken)))
    return broken


def place(args):
    block_dcp, top_dcp, blocks_path, out_path, ranges, pblocks_path, result_path = args[0:7]
    rect = parse_rect(ranges)
    x0, y0, x1, y1 = rect
    width, height = x1 - x0 + 1, y1 - y0 + 1

    design = read_checkpoint(block_dcp)
    device = design.getDevice()
    module = Module(design, True)
    module.calculateAllValidPlacements(device)
    geo = Geometry(device)
    pattern = geo.placements(rect, geo.describe(rect))
    by_offset = dict((offset, xy) for xy, offset in pattern.items())
    anchor = module.getAnchor().getTile()
    legal = {}
    for site in module.getAllValidPlacements():
        offset = (site.getTile().getColumn() - anchor.getColumn(), site.getTile().getRow() - anchor.getRow())
        if offset in by_offset:
            legal[by_offset[offset]] = site
    print("Anchor %s: %d valid placements, %d with a matching footprint" % (
        module.getAnchor().getName(), len(module.getAllValidPlacements()), len(legal)))

    broken = edge_only_nets(design, device, anchor, legal.values())
    if broken and len(broken) <= MAX_UNCONTAINED:
        # A few nets (run82: 2 of 59k in a CVA6 block) is not worth a new block: they are unrouted
        # in the block, like nets that leave its PBlock, and ArrayBuilder routes them in each copy.
        # The block is read again: making the Module above changed this copy of it.
        fresh = read_checkpoint(block_dcp)
        for name in sorted(broken):
            fresh.getNet(name).unroute()
            print("WARNING: unrouted %s, whose wires do not exist at every copy position" % name)
        EDIFTools.ensurePreservedInterfaceVivado(fresh.getNetlist())
        fresh.writeCheckpoint(block_dcp)
        broken = []
    if broken:
        die("the block's routing uses wires that exist only where it was implemented, so RapidWright would "
            "drop %d nets (e.g. %s) from every copy and the final route fails. Long wires turn back at an "
            "SLR or device edge: keep the PBlock at least %d slice rows from the top and bottom of its SLR."
            % (len(broken), ", ".join(sorted(broken)[:3]), EDGE_ROWS))

    top = read_checkpoint(top_dcp)
    EDIFTools.removeVivadoBusPreventionAnnotations(top.getNetlist())
    names = set(ArrayBuilder.getMatchingModuleInstanceNames(module, top))
    grid = {}
    for line in open(blocks_path).read().splitlines():
        if line.strip():
            name, row, col = line.split()
            grid[(int(col), int(row))] = name
    if set(grid.values()) != names:
        die("the copy grid names %d blocks, and the top has %d that match the block" % (len(grid), len(names)))
    cols = max(p[0] for p in grid) + 1
    rows = max(p[1] for p in grid) + 1
    print("Copy grid: %d columns, %d rows, %d copies" % (cols, rows, len(grid)))

    chosen, limit = choose_grid(geo, set(legal), width, height, 0, 0, rows, cols)
    if chosen is None:
        die("no %d-row x %d-column grid of copies fits: at most %d columns, %d rows, or %d rows across %d columns"
            % (rows, cols, limit["columns"], limit["rows"], limit["rows_for_cols"], cols))
    xs, ys = chosen["xs"], chosen["ys"]
    out = open(out_path, "w")
    pblocks = open(pblocks_path, "w")
    for (col, row), name in sorted(grid.items()):
        # The grid counts rows downward, and device rows count upward.
        x, y = xs[col], ys[rows - 1 - row]
        out.write("%s %s\n" % (name, legal[(x, y)].getName()))
        dx, dy = x - x0, y - y0
        pblocks.write("%s SLICE_X%dY%d:SLICE_X%dY%d\n" % (name, x0 + dx, y0 + dy, x1 + dx, y1 + dy))
    out.close()
    pblocks.close()
    chosen.update({"rows": rows, "cols": cols, "copies": len(grid), "legal": len(legal)})
    write_json(result_path, chosen)
    print("Grid X%s Y%s" % (xs, ys))


# Everything after the block run: removes the port flops, writes the copy placement, then has
# ArrayBuilder stamp the copies and RWRoute route them, and repairs what RWRoute left.
#   array <block_routed_flops.dcp> <block_routed.dcp> <clock> <pblock ranges> <top_blackbox.dcp> <side map>
#         <blocks.txt> <placement.txt> <copy_pblocks.txt> <grid.json> <out.dcp> <clock period>
#         <cells around the copies> <block's port flop slack, ns> <clock root region, or -> <clock buffer site>
def array(args):
    (flops_dcp, block_dcp, clock, ranges, top_dcp, side_map, blocks, placement, pblocks, grid, out_dcp, period,
     outside, port_slack, root, clk_src) = args
    harness(["remove", flops_dcp, block_dcp, clock, ranges])
    place([block_dcp, top_dcp, blocks, placement, ranges, pblocks, grid])
    # ArrayBuilder.main, with the repairs below before the checkpoint is written. With logic around
    # the copies, which Vivado places and routes afterwards, ArrayBuilder only places the copies:
    # every wire of a copy then leads to that logic, so RWRoute has little to route, and the
    # reset's pins in some copies cost it minutes of search before it gives up (runs 68-70;
    # run70's first iteration ran over 15 minutes). Vivado routes all of it with that logic, and
    # the top's ports get no flops, since Vivado needs no endpoints for them.
    routed = int(outside) == 0
    config = ArrayBuilderConfig(["--input", block_dcp, "--top-design", top_dcp, "--output", out_dcp, "--pblock", ranges,
                                 "--clk-period", period, "--kernel-clk-name", clock, "--top-clk-name", clock,
                                 "--read-placement", placement, "--skip-impl", "--unroute-static-nets"] +
                                (["--out-of-context", "--route"] if routed else []))
    config.setWorkDir("ArrayBuilder")
    tracker = CodePerfTracker("ArrayBuilder")
    tracker.start("Init")
    builder = ArrayBuilder(config, tracker)
    private(builder, "initializeArrayBuilder")
    stitch = create_array(builder, config, placement, root if root != "-" else None, clk_src)
    tracker.stop().start("Reroute abandoned nets")
    reroute_abandoned(builder.getArray(), routed)
    if routed:
        design = builder.getArray()
        nets = [design.getNet(name) for name in stitch]
        stitch_nets = [n for n in nets if n is not None and not n.isStaticNet() and not n.isClockNet()]
        straighten_detours(design, stitch_nets)
        lengthen_crossings(design, stitch_nets, float(port_slack))
        separate_conflicts(design, stitch_nets)
        try:
            finish_constants(design, read_checkpoint(block_dcp))
        except (Exception, Throwable), e:
            # A failure here leaves a few constant pins open, which Vivado reports; not the array.
            print("CONSTANTS_LEFT failed: %s" % e)
        # Last, since a later partial route may leave a clock branch dangling again (run99: one
        # VDISTR at the SLR0/SLR1 boundary, after trimming right after the clock was routed).
        clk = design.getNet(clock)
        if clk is not None and clk.hasPIPs():
            print("CLOCK_ROUTE %d PIPs, %d leading nowhere removed, root %s" % (
                clk.getPIPs().size(), trim_dangling(clk), clk.getLogicalNet().getPropertiesMap().get("CLOCK_ROOT")))
    tracker.stop().start("Write DCP")
    builder.getArray().writeCheckpoint(out_dcp)
    tracker.stop().printSummary()


def private(builder, name):
    """Calls one of ArrayBuilder's private methods that take no arguments."""
    method = ArrayBuilder.getDeclaredMethod(name, [])
    method.setAccessible(True)
    return method.invoke(builder, [])


def create_array(builder, config, placement, root, clk_src):
    """ArrayBuilder.createArray, except that the copies are placed here: its own placement from a
    file rejects a copy that spans two clock regions, and a processor core needs two."""
    private(builder, "prepareArrayForPlacement")
    array = builder.getArray()
    field = ArrayBuilder.getDeclaredField("modules")
    field.setAccessible(True)
    module = field.get(builder).get(0)
    for line in open(placement).read().splitlines():
        if not line.strip():
            continue
        name, anchor = line.split()
        if array.getNetlist().getHierCellInstFromName(name) is None:
            die("instance %s is not in the top design" % name)
        inst = array.createModuleInst(name, module)
        if not inst.place(array.getDevice().getSite(anchor), True, False):
            die("could not place %s at %s" % (name, anchor))
    unrouted = NetTools.unrouteNetsWithOverlappingNodes(array)
    if not unrouted.isEmpty():
        print("Found %d overlapping nets, that were unrouted." % unrouted.size())
    # The nets between copies (and to the top's ports), by the name their physical net takes once
    # the design is flattened: RWRoute routes them, and separate_conflicts checks them afterwards.
    netlist = array.getNetlist()
    top_inst = netlist.getTopHierCellInst()
    stitch = set()
    for net in netlist.getTopCell().getNets():
        if len(set(str(pi.getCellInst()) for pi in net.getPortInsts())) > 1:
            stitch.add(netlist.getParentNet(EDIFHierNet(top_inst, net)).getHierarchicalNetName())
    netlist.resetParentNetMap()  # it would be stale once the design is flattened
    if config.shouldUnrouteStaticNets():
        method = ArrayBuilder.getDeclaredMethod("unrouteStaticNets", [Design])
        method.setAccessible(True)
        method.invoke(None, [array])
    array.getNetlist().consolidateAllToWorkLibrary()
    array.flattenDesign()
    if config.isOutOfContext():
        private(builder, "createFlopHarnessForArray")
    if config.isRouteDesign():
        # ArrayBuilder.routeArray, in one call with the clock and the carry LUTs' constant pins
        # (each RWRoute call costs ~10 s on 21 CVA6 copies even with FastRouter).
        add_clock_buffer(array, config.getTopClockName(), clk_src)
        start = time.time()
        pins = constant_pins(array)
        ARRAY_CLOCK_ROOT[0] = root
        rwroute(array, ["--fixBoundingBox", "--useUTurnNodes", "--nonTimingDriven"], None, False)
        report_constant_pins(pins, start)
    else:
        private(builder, "routeArray")
        route_constant_pins(array)
    return stitch


def add_clock_buffer(design, clock, clk_src):
    """Drives the copies' clock from a BUFGCE at clk_src (run.py CLK_SRC, the flat run's
    HD.CLK_SRC), so both flows time the same clock tree. ArrayBuilder adds one only to an array
    without a top design, so the clock was unrouted and timed as ideal (runs up to run98)."""
    top = design.getNetlist().getTopCell()
    logical, port = top.getNet(clock), top.getPort(clock)
    if logical is None or port is None:
        print("CLOCK_BUFFER none: no top net and port %s" % clock)
        return
    for pi in list(logical.getPortInsts()):
        if pi.getCellInst() is None:
            logical.removePortInst(pi)
    clock_in = top.createNet(clock + "_in")
    clock_in.createPortInst(port)
    bufg = ArrayBuilder.createBUFGCE(design, top, clock + "_bufgce", design.getDevice().getSite(clk_src))
    clock_in.createPortInst("I", bufg)
    design.getNet(clock).connect(bufg, "O")
    print("CLOCK_BUFFER %s at %s" % (bufg.getName(), clk_src))


def trim_dangling(net):
    """Removes the branches of a net's route that lead to no sink pin. RWRoute's Versal clock routing
    left one on run98's 21 copies (a VDISTR at the SLR0/SLR1 boundary), which Vivado reports as an
    antenna, a routing error. A bidirectional PIP used backwards (isReversed, the clock's VROUTE and
    HROUTE trunk) runs from its end node to its start node; read the other way, the whole trunk
    looked dangling and was removed (run101: "multiple subtrees", and no timing)."""
    def ends(pip):
        return (pip.getEndNode(), pip.getStartNode()) if pip.isReversed() else (pip.getStartNode(), pip.getEndNode())
    sinks = HashSet()
    for pin in net.getPins():
        if not pin.isOutPin():
            sinks.add(pin.getConnectedNode())
    pips = list(net.getPIPs())
    removed = 0
    while True:
        starts = HashSet()
        for pip in pips:
            starts.add(ends(pip)[0])
        keep = [p for p in pips if starts.contains(ends(p)[1]) or sinks.contains(ends(p)[1])]
        if len(keep) == len(pips):
            break
        removed += len(pips) - len(keep)
        pips = keep
    if removed:
        net.setPIPs(ArrayList(pips))
    return removed


# The LUTCY1 and LUTCY2 cells of a LUT6CY carry LUT see a constant through the macro's own net,
# which leads to the unit's <const1> or <const0>, not to RapidWright's VCC or GND. ArrayBuilder
# routes the constants of every copy but finds no site pin for these, and Vivado could not route
# them later either: 384 carry-LUT inputs on multicore (run64). Each gets a pin on VCC or GND,
# routed here. LUTRAM parts (RAMD, RAMS) were tried too, and their new GND pins left 24 pins
# unroutable in Vivado (run65).
MACRO_PARTS = ("LUTCY",)


def constant_pins(design):
    """Creates the missing pins below on VCC and GND, unrouted, and returns them."""
    netlist = design.getNetlist()
    vcc, gnd = design.getVccNet(), design.getGndNet()
    pins = []
    for cell in design.getCells():
        if not str(cell.getType()).startswith(MACRO_PARTS) or cell.getBEL() is None:
            continue
        site_inst, hier = cell.getSiteInst(), cell.getEDIFHierCellInst()
        for logical, physical in cell.getPinMappingsL2P().items():
            port = hier.getPortInst(logical)
            parent = netlist.getParentNet(port.getHierarchicalNet()) if port is not None and port.getNet() is not None else None
            if parent is None:
                continue
            net = vcc if parent.getNet().isVCC() else gnd if parent.getNet().isGND() else None
            if net is None:
                continue
            for bel_pin in physical:
                name = cell.getBEL().getPin(bel_pin).getConnectedSitePinName()
                if name is not None and site_inst.getSitePinInst(name) is None:
                    pins.append(net.createPin(name, site_inst))
        # Vivado ties the A6 input of every LUTCY2 to VCC without a pin of the netlist, so
        # RapidWright drops that route with the block's constants; RWRoute gives most of them a pin
        # again but not all (run89: 2 per CVA6 copy, reported as unrouted nodes of VCC).
        a6 = cell.getBEL().getName()[0] + "6"
        if str(cell.getType()) == "LUTCY2" and site_inst.getSitePinInst(a6) is None:
            pins.append(vcc.createPin(a6, site_inst))
    return pins


def route_constant_pins(design):
    start = time.time()
    pins = constant_pins(design)
    if pins:
        rwroute(design, ["--nonTimingDriven"], pins, False)
    report_constant_pins(pins, start)


def report_constant_pins(pins, start):
    left = [p for p in pins if not p.isRouted()]
    print("CONSTANT_PINS %d routed, %d left, %.1f s%s" % (len(pins) - len(left), len(left), time.time() - start,
                                                          ", e.g. " + ", ".join(str(p) for p in left[:3]) if left else ""))


# Repairs after ArrayBuilder's route, in order. Each routes again only the nets it picks.

def reroute_abandoned(design, routed):
    """RWRoute gives up on a connection it cannot reach inside ArrayBuilder's fixed box (run45: 80
    SLR crossings between copies 32 rows apart), and the net keeps a stub of the block's routing
    that RWRoute will not enter, so a bigger box alone does not help. Each such net is unrouted and
    routed again in the wide box. With logic around the copies, Vivado routes the array instead."""
    if not routed:
        print("REROUTE 0 nets: Vivado routes the array")
        print("REROUTE_LEFT 0 0.0")
        return
    start = time.time()
    # RWRoute has just set every pin's routed flag, so they are read as they are.
    nets = dict((p.getNet().getName(), p.getNet()) for p in PartialRouter.getUnroutedPins(design)
                if not p.getNet().isStaticNet() and not p.getNet().isClockNet()).values()
    print("REROUTE %d nets" % len(nets))
    left = route_again(design, nets, WIDE_BOX)
    print("REROUTE_LEFT %d %.1f" % (len(left), time.time() - start))


def straighten_detours(design, nets):
    """Routes again, in ArrayBuilder's box, the stitching nets whose route is far longer than the
    rest: a net rerouted in the wide box can wander (run93: 472 PIPs and 11 SLL passes for one mesh
    bit, against 27 for its neighbor; Fmax 54 MHz)."""
    start = time.time()
    counts = sorted(n.getPIPs().size() for n in nets if n.hasPIPs())
    if not counts:
        return
    median = counts[len(counts) // 2]
    limit = max(60, 4 * median)
    long_nets = [n for n in nets if n.getPIPs().size() > limit]
    before = dict((n.getName(), n.getPIPs().size()) for n in long_nets)
    if long_nets:
        route_again(design, long_nets, FIXED_BOX)
    shorter = len([n for n in long_nets if n.getPIPs().size() < before[n.getName()]])
    print("DETOURS %d stitching nets over %d PIPs (median %d), %d shorter, %.1f s" % (
        len(long_nets), limit, median, shorter, time.time() - start))


# Short SLR crossings between copies fail hold: copies in adjacent rows across an SLR boundary
# are joined by a 15-25 PIP route over one SLL, 0.5-0.9 ns, and the clock reaches the two sides
# up to 0.45 ns apart (run99: 75 endpoints, worst -0.163 ns). They are routed again with the SLLs
# near the one each used taken away, which lengthens them (run101: 78 endpoints to 6). Only when
# the block's port flops leave CROSSING_SLACK ns of setup slack: systolic64's crossings are its
# critical paths, where CVA6's mesh links leave 5 ns or more.
CROSSING_PIPS, CROSSING_ROWS, CROSSING_COLS, CROSSING_SLACK = 30, 20, 6, 1.0


def lengthen_crossings(design, nets, port_slack):
    start = time.time()
    if port_slack < CROSSING_SLACK:
        print("CROSSINGS kept: the block's port flops leave %.3f ns of setup slack, under %.1f" % (port_slack, CROSSING_SLACK))
        return
    device = design.getDevice()
    short = []
    for net in nets:
        pips = net.getPIPs()
        if 0 < pips.size() <= CROSSING_PIPS:
            tiles = [p.getTile() for p in pips if p.getEndNode() is not None and p.getEndNode().getIntentCode() == IntentCode.NODE_SLL_DATA]
            if tiles:
                short.append((net, tiles))
    if not short:
        print("CROSSINGS 0 short SLR crossings")
        return
    near = set((t.getTileXCoordinate(), t.getTileYCoordinate()) for _, tiles in short for t in tiles)
    around = set((x + dx, y + dy) for x, y in near for dx in range(-CROSSING_COLS, CROSSING_COLS + 1)
                 for dy in range(-CROSSING_ROWS, CROSSING_ROWS + 1))
    blocked, ubumps = HashSet(), {}  # ubumps: the UBUMP wire indices, by tile type
    for x, y in around:
        tile = device.getTile("SLL_X%dY%d" % (x, y))
        if tile is None:
            continue
        kind = tile.getTileTypeEnum()
        if kind not in ubumps:
            ubumps[kind] = [w for w in range(tile.getWireCount()) if tile.getWireName(w).startswith("UBUMP")]
        for w in ubumps[kind]:
            node = Node.getNode(tile, w)
            if node is not None:
                blocked.add(node)
    before = sum(n.getPIPs().size() for n, _ in short)
    # In the wide box: one just past the blocked SLLs crowded the few left (778 s, run106).
    # What cannot go around keeps a short crossing rather than none.
    left = route_again(design, [n for n, _ in short], WIDE_BOX, list(blocked))
    print("CROSSINGS %d short SLR crossings lengthened, %.1f to %.1f PIPs each, %d pins left open, %.1f s" % (
        len(short), before / float(len(short)), sum(n.getPIPs().size() for n, _ in short) / float(len(short)),
        len(left), time.time() - start))


def finish_constants(design, block):
    """Handles the constant pins RWRoute's static router gave up on. A pin the block, as Vivado
    implemented it, does not have is one Vivado ties inside the site: it is removed (17 on run97).
    The others are routed again, allowed to move other routes aside. What is still open stays open
    (run94: a RAM32M16's RAMH/I, which Vivado drove from a LUT ArrayBuilder removes)."""
    start = time.time()
    pins = []
    for net in (design.getVccNet(), design.getGndNet()):
        DesignTools.updatePinsIsRouted(net)
        pins += [p for p in net.getPins() if not p.isOutPin() and not p.isRouted()]
    tied = set()
    for pin in pins:
        names = [c.getName() for c in pin.getSiteInst().getCells() if "/" in c.getName()]
        cell = block.getCell(names[0].split("/", 1)[1]) if names else None
        if cell is not None and cell.getSiteInst().getSitePinInst(pin.getName()) is None:
            tied.add(pin)
            pin.getNet().getPins().remove(pin)
            pin.getSiteInst().removePin(pin)
            pin.setNet(None)
    rest = [p for p in pins if p not in tied]
    reroute(design, rest, WIDE_BOX, soft=True)
    print("CONSTANTS_LEFT %d open: %d tied inside the site in the block, removed; %d still open, %.1f s" % (
        len(pins), len(tied), len([p for p in rest if not p.isRouted()]), time.time() - start))


def separate_conflicts(design, nets):
    """RWRoute's overlap count misses two nets on one SLL bump (run88: "PIPs overused" on two mesh
    nets crossing an SLR). Any stitching net that shares a node with another is routed again in
    ArrayBuilder's box, moving other routes aside (alone in the wide box it went far: run93)."""
    for attempt in range(5):
        owner, clash = {}, []
        for net in nets:
            for pip in net.getPIPs():
                # Some Laguna wires have no node; their tile and wire name stand for it.
                ends = ((pip.getStartNode(), pip.getStartWireName()), (pip.getEndNode(), pip.getEndWireName()))
                keys = [str(n) if n is not None else "%s/%s" % (pip.getTile().getName(), w) for n, w in ends]
                if any(owner.get(k, net.getName()) != net.getName() for k in keys):
                    clash.append(net)
                    break
                for k in keys:
                    owner[k] = net.getName()
        if not clash:
            print("CONFLICTS 0 among %d routed nets" % len(nets))
            return
        print("CONFLICTS %d routed nets share nodes, attempt %d: %s" % (len(clash), attempt + 1,
                                                                       ", ".join(n.getName() for n in clash[:4])))
        for net in clash:
            net.unroute()
            reroute(design, list(net.getSinkPins()), FIXED_BOX, soft=True)


class JavaOut(object):
    """sys.stdout for a Java PrintStream, so Python and RapidWright write one log in order."""
    def __init__(self, stream):
        self.stream = stream

    def write(self, text):
        self.stream.print(text)

    def flush(self):
        self.stream.flush()


# Runs steps for run.py in one JVM, so the device loads once and each step finds the work of
# the earlier ones in memory: the check's Geometry, and the units prefill has filled in.
#   rapidwright.py serve <queue dir>
# run.py writes <queue>/<n>.json, {"step", "args", "log"}, numbered from 0. Each runs in turn,
# writing its output to its log, and <n>.done gets "ok" or the error. Step "stop" ends it.
def serve(args):
    from java.io import FileOutputStream, PrintStream
    from java.lang import System
    import traceback
    queue = args[0]
    n = 0
    while True:
        request = os.path.join(queue, "%d.json" % n)
        if not os.path.exists(request):
            time.sleep(0.1)
            continue
        req = json.load(open(request))
        if req["step"] == "stop":
            return
        out = PrintStream(FileOutputStream(req["log"]), True)
        System.setOut(out)
        System.setErr(out)
        sys.stdout = sys.stderr = JavaOut(out)
        try:
            STEPS[req["step"]]([str(a) for a in req["args"]])
            status = "ok"
        except Failed, e:
            status = str(e)
        except Exception, e:
            traceback.print_exc()
            status = "%s: %s" % (type(e).__name__, e)
        except Throwable, e:
            e.printStackTrace()
            status = str(e)
        print("STEP DONE %s" % status)
        out.close()
        done = open(os.path.join(queue, "%d.done.tmp" % n), "w")
        done.write(status + "\n")
        done.close()
        os.rename(os.path.join(queue, "%d.done.tmp" % n), os.path.join(queue, "%d.done" % n))
        n += 1


STEPS = {"prefill": prefill, "group_rest": group_rest, "harness": harness, "array": array,
         "check": check, "preload": preload, "fabric": fabric}
if sys.argv[1:2] != ["serve"]:
    print("RAPIDWRIGHT FAILED: usage: rapidwright.py serve <queue dir>")
    sys.exit(1)
serve(sys.argv[2:])
