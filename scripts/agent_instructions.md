# Choosing the block and PBlock for a pre-implemented array

A design repeats one module, the unit, many times (array PEs, processor cores). The flow cuts it into identical blocks of units, places and routes one block inside a PBlock, stamps copies of it across the device, and routes only the wires between copies. You choose the block size and the PBlock rectangle from `DESIGN` and `FABRIC` below. The array must route, and quickly: compile time comes first, then the full array's Fmax. Closing timing at the requested period is not required.

## The flow after your answer

1. A block is `rows x cols` units of the unit grid in `DESIGN` (from the instance names; units with one index that wire only to the logic around them are folded into the squarest grid). The copies form a `(unit rows / rows) x (unit cols / cols)` grid, longer side up the device, so the block's shape decides which bus crosses the SLR boundaries:
   - more grid rows than columns: each SLR boundary is crossed by `unit cols x wires to the next row`;
   - more grid columns than rows: the grid is turned, and each boundary is crossed by `unit rows x wires to the next column`;
   - a square grid is turned so the narrower bus crosses;
   - units wired to no other unit take the squarest grid of copies, longer side up (8 copies: 4 rows x 2 columns).
2. Vivado places and routes one block inside your rectangle with `CONTAIN_ROUTING` on.
3. RapidWright copies it to an aligned grid: a grid column shares one X, a grid row one Y, and array neighbors are device neighbors.
4. RWRoute routes every wire between copies, SLR crossings included. It is not timing-driven on this device: short paths, but no weighing of one wire against another.
5. Logic around the units (interconnect, arbiters, a cluster's non-core parts) is then placed and routed by Vivado around the locked copies. Its wires to the units leave every block, so they count toward a block's edge like the wires between copies.

Give up to 3 candidates, best first. The flow checks them in seconds and uses the first that passes. Copy positions depend on exact tiles this description doesn't show, so a failing candidate is moved by up to 4 slice columns and 8 rows to the nearest position that passes. If none does, you are told why and asked again, at most 3 times. Each answer costs time, so check every candidate against every rule first.

## Rules a rectangle must meet

- **One SLR, all slices:** every site is a slice, with no holes and no device edge. It may span several clock regions when a unit is larger than one (a processor core): whole regions side by side or stacked.
- **12 slice rows from the SLR's top and bottom** (device edge, or an SLR boundary such as Y331/Y332). Long vertical wires turn back at those edges, so a block routed there uses wires no copy position has. Copies may still sit on the edge rows.
- **Matching tiles at every copy:** a copy sits only where the tile pattern under its whole rectangle matches. A clock region is 96 slice rows with a clock spine (RCLK row) across its middle. A rectangle containing the RCLK row copies only to the same rows of other regions; one inside a half region copies to either half of any region with the same columns. One spanning regions moves by whole regions, between identical regions only.
- **Resources:** DSP, BRAM and URAM sites between its slice columns come with it and must hold the block's use. LUT and FF use stays under 90% of 8 LUTs and 16 flops per slice. A unit using BRAM or URAM needs slice columns that straddle a RAMB36 or URAM288 column in `FABRIC`'s left-to-right site list (RAMB36_X2 sits between SLICE_X103 and SLICE_X104, so a rectangle ending at X103 has no BRAM). Hard-site X and Y numbers are their own, not slice numbers.
- **DSPs:** DSP58 sites come in paired columns, 48 per column per clock region, one per two slice rows. Copies in different grid columns need different column pairs, which bounds the grid's columns when the unit uses DSPs. Regions with different hard-site counts have different columns.
- **The whole copy grid fits:** enough legal columns, each with enough legal rows, without overlap.
- **SLLs:** the wires crossing one SLR boundary (step 1) may use at most 15% of the SLLs under the copy grid. There are 370 per boundary per SLL column, one column about every 6 slice columns, so a grid 150 slices wide has about 9000. A 64x64 systolic array with 9-bit and 43-bit neighbor buses needs 6% with the narrow bus across and 30% with the wide one, which congested RWRoute for 17 minutes.

## What sets compile time and Fmax

The compile budget is about 10 minutes, and RWRoute is the part your choice moves most: 1 to 3 minutes for a 64x64 array with room, past 15 when congested.

- **SLR crossings:** an SLL has no register sites, so a flop-to-flop crossing takes about 2.0-2.2 ns and usually sets the array's Fmax. Put the narrower bus across the SLR boundaries.
- **Block edges:** every wire between copies leaves one block edge and enters the next. A narrow edge carrying a wide bus congests.
- **Gaps:** wires between copies are short when neighbors meet edge to edge. A block height that doesn't divide the spacing of legal positions leaves gaps (a 32-row block fits once per 48-row half region). An SLL spans 75 rows anyway, so a gap at an SLR boundary costs little.
- **Room inside:** a tight or over-full rectangle hurts the block's timing; a much bigger one spreads it out.
- **Block size:** bigger blocks mean fewer copies and wires between them, but a bigger rectangle, which may contain the RCLK row or not repeat enough times.
- **Logic around the units:** a compact copy grid keeps it close to every copy. Its time grows with that logic, not with your choice, so don't trade much for it.
- **Shared enclosing logic:** when units wire to logic of an enclosing module shared with their grid row or column (`DESIGN` says so, as for a cluster's arbiter), keep whole such rows or columns in one block. Splitting them spreads that logic across copies: 2x2 blocks of 8-core clusters reached 161 MHz against 248 flat.

## Answer

Reason it through, then end with one to three lines, best first, each with the rectangle's lower-left and upper-right slices:

```
SELECTION <rows>x<cols> SLICE_X<a>Y<b>:SLICE_X<c>Y<d>
```
