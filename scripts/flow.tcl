# The Vivado steps of the flow. run.py runs one command per Vivado process:
#   vivado -mode batch -source flow.tcl -tclargs <command> <params file> <result file>
# The params file is a Tcl dict. The result file gets one "key<TAB>value" line per result, and
# a failure writes an "error" line instead and exits 1.

set ::STARTED [clock seconds]
# Extra setup uncertainty while the block is placed and routed, to leave slack for the copies.
set ::BLOCK_MARGIN_NS 0.175
# Blocks with at least this many LUT cells get Vivado's full optimization (cmd_impl).
set ::LARGE_BLOCK_LUTS 20000
# A large block is placed and routed for this fraction of the period less than asked for, since
# Vivado stops improving a path once it meets the target.
set ::LARGE_BLOCK_SQUEEZE 0.2

proc die {msg} { error $msg }

# Wall time since the process started, for finding where a slow run lost time.
proc stamp {msg} {
    puts "STAMP [expr {[clock seconds] - $::STARTED}] s: $msg"
}

proc write_file {path text} {
    set f [open $path w]
    puts -nonewline $f $text
    close $f
}

proc read_file {path} {
    set f [open $path r]
    set text [read $f]
    close $f
    return $text
}

proc read_sources {sources} {
    foreach src $sources {
        switch -- [file extension $src] {
            .sv             { read_verilog -sv $src }
            .vhd - .vhdl    { read_vhdl $src }
            default         { read_verilog $src }
        }
    }
}

# On Versal each DSP58 is a macro with internal primitives, so only the macro is counted. A carry
# LUT is one LUT6CY cell plus its LUTCY1 and LUTCY2 parts, so the parts are skipped.
proc cell_counts {} {
    set counts {}
    foreach {name filter} {
        LUT  {REF_NAME =~ LUT* && REF_NAME !~ LUTCY*}
        FF   {REF_NAME =~ FD*}
        DSP  {REF_NAME =~ DSP58* && PRIMITIVE_LEVEL != INTERNAL}
        BRAM {REF_NAME =~ RAMB*}
        URAM {REF_NAME =~ URAM*}
    } {
        dict set counts $name [llength [get_cells -quiet -hierarchical -filter $filter]]
    }
    return $counts
}

# Loads the device, which takes most of a minute, then waits until run.py writes "ready" in the
# work directory. run.py starts such a process early, so the device is loaded when its input exists.
proc load_device_and_wait {why} {
    stamp "started"
    link_design -part $::PART
    close_design
    stamp "device loaded"
    while {![file exists ready]} {
        if {[file exists abort]} { die $why }
        after 500
    }
}

proc route_errors {} {
    if {![regexp {nets with routing errors[.\s]*:\s*(\d+)} [report_route_status -return_string] -> n]} {
        die "cannot read report_route_status"
    }
    return $n
}

proc worst_slack {type args} {
    set paths [get_timing_paths -quiet -delay_type $type -max_paths 1 {*}$args]
    if {[llength $paths] == 0} { return "none" }
    return [get_property SLACK $paths]
}

proc fmax_of {setup} {
    if {$setup eq "none" || $::PERIOD - $setup <= 0} { return "n/a" }
    return [format %.1f [expr {1000.0 / ($::PERIOD - $setup)}]]
}

# Measures the open routed design.
proc measure {} {
    set setup [worst_slack max]
    set result [dict create setup $setup hold [worst_slack min] fmax [fmax_of $setup] errors [route_errors]]
    return [dict merge $result [cell_counts]]
}

# Writes the worst setup paths as tab-separated rows for run.py to group by cause.
proc dump_paths {path count} {
    set f [open $path w]
    foreach p [get_timing_paths -quiet -setup -max_paths $count -nworst 1 -slack_lesser_than 0.1] {
        set s [get_property STARTPOINT_PIN $p]
        set e [get_property ENDPOINT_PIN $p]
        set sc [get_cells -of_objects $s]
        set ec [get_cells -of_objects $e]
        puts $f [join [list [get_property SLACK $p] [get_property LOGIC_LEVELS $p] \
            [get_property DATAPATH_DELAY $p] [get_property SKEW $p] $s $e \
            [get_property SITE $sc] [get_property SITE $ec] \
            [get_slrs -quiet -of_objects $sc] [get_slrs -quiet -of_objects $ec]] \t]
    }
    close $f
}

# Synthesizes the repeated unit alone, with the parameters its instances have. Only the EDIF is
# written: RapidWright reads it directly, and a checkpoint would cost another minute.
proc cmd_synth_unit {params} {
    read_sources [dict get $params sources]
    set args [list -top [dict get $params unit] -part $::PART -mode out_of_context -max_dsp -1 {*}[source_args]]
    foreach g [dict get $params unit_generics] { lappend args -generic $g }
    synth_design {*}$args
    write_edif -force unit.edf
    return [dict create counts [cell_counts]]
}

# Synthesizes the top with the unit as a black box, so this is only the logic around the units.
# The hierarchy is flattened, so every unit, however deep in the RTL, is a cell of the top named
# by its full path (g_cl[0].u_cl/g_core[1].u_core), and so is the logic around it.
proc cmd_synth_top {params} {
    read_sources [dict get $params sources]
    synth_design {*}[top_synth_args full]
    set boxes [get_cells -quiet -filter {IS_BLACKBOX}]
    if {[llength $boxes] == 0} { die "the top has no black-box unit instances" }
    write_edif -force top.edf
    return [dict create units [llength $boxes]]
}

# Elaborates the design with the modules in params "stubs" as black boxes, in its own process.
# Elaborating only the structure is fast (42 s for multicore, where a full elaboration of
# systolic64 takes 134), and it finishes before the unit's synthesis, so Claude can start then.
# run.py picks the unit from what this writes:
#   cells.txt   every module instance: name, RTL module, elaborated module (which differs when
#               the parameters do, such as mc_core__parameterized0)
#   params.txt  instance, parameter, value, for each instance of a module with 2 or more
#   wires.txt   for the first instance of each such module, one line per wire (bit) from it:
#               the module, the instance, how many other cells the wire reaches at the
#               instance's level, and up to 8 of them. run.py tells neighbors from the logic
#               around the units.
proc cmd_hier {params} {
    read_sources [dict get $params sources]
    synth_design -rtl -rtl_skip_mlo -name rtl {*}[top_synth_args none]
    set members {}
    set text ""
    foreach c [get_cells -quiet -hierarchical -filter {!IS_PRIMITIVE || IS_BLACKBOX}] {
        set module [get_property ORIG_REF_NAME $c]
        if {$module eq ""} { set module [get_property REF_NAME $c] }
        append text "[get_property NAME $c]\t$module\t[get_property REF_NAME $c]\n"
        dict lappend members $module $c
    }
    write_file cells.txt $text
    set names [dict get $params param_names]
    set ptext ""
    set wtext ""
    dict for {module insts} $members {
        if {[llength $insts] < 2} { continue }
        if {[dict exists $names $module]} {
            foreach c $insts {
                foreach p [dict get $names $module] {
                    append ptext "[get_property NAME $c]\t$p\t[get_property -quiet $p $c]\n"
                }
            }
        }
        set first [lindex [lsort -dictionary $insts] 0]
        set self [get_property NAME $first]
        foreach net [get_nets -quiet -boundary_type upper -of_objects [get_pins -quiet -of_objects $first]] {
            if {[string match *<const* [get_property NAME $net]]} { continue }
            set others [lsort -unique [get_property NAME [get_cells -quiet -of_objects [get_pins -quiet -of_objects $net]]]]
            set others [lsearch -all -inline -not -exact $others $self]
            append wtext "$module\t$self\t[llength $others]\t[join [lrange $others 0 7] \t]\n"
        }
    }
    write_file params.txt $ptext
    write_file wires.txt $wtext
    if {[dict exists $params sizes] && [dict get $params sizes]} {
        # How many elaborated cells each instance holds directly, to weigh modules by size.
        set n {}
        foreach c [get_cells -quiet -hierarchical -filter {IS_PRIMITIVE}] {
            set name [get_property NAME $c]
            dict incr n [string range $name 0 [expr {[string last / $name] - 1}]]
        }
        set stext ""
        dict for {inst count} $n { append stext "$inst\t$count\n" }
        write_file sizes.txt $stext
    }
    return [dict create modules [dict size $members]]
}

proc top_synth_args {flatten} {
    set args [list -top $::TOP -part $::PART -mode out_of_context -flatten_hierarchy $flatten]
    foreach g $::GENERICS { lappend args -generic $g }
    return [concat $args [source_args]]
}

# The include directories and defines of a .f file list, for every synth_design.
proc source_args {} {
    set args {}
    if {[llength $::INCLUDE_DIRS] > 0} { lappend args -include_dirs $::INCLUDE_DIRS }
    foreach d $::DEFINES { lappend args -verilog_define $d }
    return $args
}

# Routes the placed block with CONTAIN_ROUTING on. A V80 flop's CE and reset pins (R, S, CLR,
# PRE), and a LUTRAM's write enable (WE), are driven only from SLL tiles, and those columns are
# holes in a PBlock's contained tile set, so those nets can never route contained. They are routed
# first without it and locked, then everything else routes contained. rapidwright.py harness
# rejects any route that leaves the PBlock. Without CLR and PRE, the reset replicas of a large
# block's fanout optimization stayed unroutable (an hour in route_design on the CVA6 block).
proc route_contained {pblock} {
    set ctrl [get_nets -quiet -of_objects \
        [get_pins -hierarchical -filter {REF_PIN_NAME == CE || REF_PIN_NAME == R || REF_PIN_NAME == S || REF_PIN_NAME == CLR || REF_PIN_NAME == PRE || REF_PIN_NAME == WE}] \
        -filter {TYPE == SIGNAL}]
    set_property CONTAIN_ROUTING 0 $pblock
    if {[llength $ctrl] > 0} {
        route_design -nets $ctrl -auto_delay
        set_property IS_ROUTE_FIXED 1 $ctrl
    }
    set_property CONTAIN_ROUTING 1 $pblock
    route_design
    if {[llength $ctrl] > 0} { set_property IS_ROUTE_FIXED 0 $ctrl }
}

# Out of context, the block's clock is only estimated: Vivado never routes it, so the block met
# timing against skew it would not get in the array (+0.14 ns on run110's worst path, -0.45 ns in
# the array, where RWRoute routes the clock). A real buffer at CLK_SRC, with its tree routed from
# the root the array's clock will use (rapidwright.py clock_root), gives the block the array's
# skew: run110's block reached 104.4 MHz with hold met, against 96.4 with the estimated clock.
proc insert_clock_buffer {clock root} {
    set net [get_nets -of_objects [get_ports $clock]]
    set loads [get_pins -of_objects $net -filter {DIRECTION == IN}]
    create_cell -reference BUFG rw_clk_bufg
    create_net rw_clk_buf
    disconnect_net -net $net -objects $loads
    connect_net -hierarchical -net rw_clk_buf -objects [concat $loads [get_pins rw_clk_bufg/O]]
    connect_net -net $net -objects [get_pins rw_clk_bufg/I]
    set_property LOC $::CLK_SRC [get_cells rw_clk_bufg]
    set_property USER_CLOCK_ROOT $root [get_nets rw_clk_buf]
    stamp "clock buffer at $::CLK_SRC, root $root"
}

# Takes the buffer out again, so RapidWright gets the block as before: the clock straight from
# the port, unrouted. The array's clock gets its own buffer and tree.
proc remove_clock_buffer {clock} {
    set buf [get_nets rw_clk_buf]
    route_design -unroute -nets $buf
    set loads [get_pins -of_objects $buf -filter {DIRECTION == IN}]
    set net [get_nets -of_objects [get_ports $clock]]
    # lock_design made them DONT_TOUCH, and Vivado then refuses the edit (run112).
    set locked [get_property DONT_TOUCH $net]
    set_property DONT_TOUCH 0 [get_nets [concat $net $buf]]
    set_property DONT_TOUCH 0 [get_cells rw_clk_bufg]
    disconnect_net -net $buf -objects [concat $loads [get_pins rw_clk_bufg/O]]
    disconnect_net -net $net -objects [get_pins rw_clk_bufg/I]
    remove_cell rw_clk_bufg
    remove_net $buf
    connect_net -hierarchical -net $net -objects $loads
    set_property DONT_TOUCH $locked $net
}

# Places and routes one block inside its PBlock, with port flops from rapidwright.py harness.
# run.py starts this process while Claude chooses the block, so the device, which takes most of
# a minute to load, is loaded by the time the block exists. run.py then writes "ready" with the
# PBlock ranges.
proc cmd_impl {params} {
    load_device_and_wait "the block was not built"
    stamp "block ready"
    set ready [read_file ready]
    set ranges [string trim [lindex [split $ready \n] 0]]
    set root ""
    regexp -line {^ROOT (\S+)} $ready -> root
    regexp -line {^CLOCK (\S+)} [read_file [dict get $params info]] -> clock
    open_checkpoint [dict get $params harness_dcp]
    stamp "opened"
    create_clock -name $clock -period $::PERIOD [get_ports $clock]
    if {$root ne ""} { insert_clock_buffer $clock $root }
    set pb [create_pblock pb_block]
    resize_pblock $pb -add $ranges
    add_cells_to_pblock $pb -top
    set_property IS_SOFT 0 $pb
    lock_design -level placement
    set flops [get_cells -quiet -filter {NAME =~ *_rw_inline_flop}]
    set luts [llength [get_cells -quiet -hierarchical -filter {REF_NAME =~ LUT*}]]
    set large [expr {$luts >= $::LARGE_BLOCK_LUTS}]
    # A small block (systolic64's 8x4, a few thousand LUTs) gets the fast settings: RuntimeOptimized
    # opt and placement (about 30 s faster at the same Fmax, run53 and run104), and no fanout
    # replicas, which gave port nets several loads that then missed timing between blocks.
    # A large block gets the full optimization: default opt, fanout replicas and phys_opt, with
    # the port flops DONT_TOUCH so they are not replicated, and a target LARGE_BLOCK_SQUEEZE
    # tighter. On run106's CVA6 block in the same PBlock (one CVA6 alone, flat, reaches 103 MHz):
    #   fast settings, 12 ns          86.3 MHz, 14 min
    #   fast settings, 8 ns           91.7 MHz, 43 min
    #   full optimization, 8 ns       98.4 MHz, 32 min, port flop slack +1.8 / +5.5 ns
    # The default placement is kept for large blocks: on run98's CVA6 block RuntimeOptimized
    # routed in 19.2 min against 9.4 and missed 12 ns.
    if {$large} {
        set margin [expr {max($::BLOCK_MARGIN_NS, $::LARGE_BLOCK_SQUEEZE * $::PERIOD)}]
        set_property DONT_TOUCH 1 $flops
        set place_args {}
        set opt_args {}
    } else {
        set margin $::BLOCK_MARGIN_NS
        set place_args {-no_fanout_opt -directive RuntimeOptimized}
        set opt_args {-directive RuntimeOptimized}
    }
    set_clock_uncertainty -setup $margin [get_clocks $clock]
    opt_design {*}$opt_args
    stamp "$luts LUTs, margin $margin ns: place_design $place_args"
    place_design {*}$place_args
    if {$large} {
        phys_opt_design
    }
    stamp "placed"
    route_contained $pb
    stamp "routed"
    set_clock_uncertainty -setup 0.0 [get_clocks $clock]
    if {$large} { set_property DONT_TOUCH 0 $flops }
    set result [dict create wns [worst_slack max] whs [worst_slack min] errors [route_errors]]
    dict set result fmax [fmax_of [dict get $result wns]]
    # Paths through the port flops stand in for the routes to the neighboring copies.
    dict set result port_in_wns [worst_slack max -from $flops]
    dict set result port_out_wns [worst_slack max -to $flops]
    if {[dict get $result errors] != 0} { die "block has [dict get $result errors] routing errors inside its PBlock" }
    if {$root ne ""} { remove_clock_buffer $clock }
    write_checkpoint -force [dict get $params out_dcp]
    write_edif -force [file rootname [dict get $params out_dcp]].edf
    dict set result clock $clock
    return $result
}

# Places the logic around the copies, which RapidWright cannot place, and routes the array: the
# wires between copies and that logic, the clock and the constants (rapidwright.py array leaves
# them to Vivado here). Everything placed is locked first, and every signal net already routed in
# full, which is the routing inside each copy. (lock_design -level routing, then unlocking the
# clock and constants, ran over 25 minutes on run64; this takes 8 s.)
proc cmd_outside {params} {
    load_device_and_wait "the array was not built"
    set clock [dict get $params clock]
    open_checkpoint [dict get $params array_dcp]
    stamp "opened"
    if {[llength [get_clocks -quiet $clock]] == 0} {
        create_clock -name $clock -period $::PERIOD [get_ports $clock]
    }
    set unplaced [llength [get_cells -quiet -hierarchical -filter {IS_PRIMITIVE && !IS_PLACED && REF_NAME != GND && REF_NAME != VCC}]]
    lock_design -level placement
    set routed [get_nets -quiet -hierarchical -filter {TYPE == SIGNAL && ROUTE_STATUS == ROUTED}]
    if {[llength $routed] > 0} { set_property IS_ROUTE_FIXED 1 $routed }
    # The copies' rectangles are closed to the new logic: placed on a free site inside one, a cell
    # can find the copy's fixed routes on the wires into its pins (run64: unroutable pins, and the
    # router still going after 10 minutes).
    foreach line [split [string trim [read_file [dict get $params copy_pblocks]]] \n] {
        lassign $line name ranges
        set pb [create_pblock pb_$name]
        resize_pblock $pb -add $ranges
        add_cells_to_pblock $pb [get_cells $name]
        set_property EXCLUDE_PLACEMENT 1 $pb
    }
    stamp "locked"
    # No opt_design: it may rewrite logic inside the locked copies.
    place_design -directive RuntimeOptimized
    stamp "placed"
    # -preserve keeps the routes RapidWright made that are not locked (the constants, and nets
    # that also reach the new logic): 231 s against 327 on run66's array.
    # -no_psir skips the router's own physical synthesis, which tried to fix timing after routing
    # (run71: 3.7 of the 8 minutes); speed comes first and Fmax is only reported.
    route_design -directive RuntimeOptimized -preserve -no_psir
    stamp "routed"
    write_checkpoint -force [dict get $params out_dcp]
    return [dict create placed $unplaced errors [route_errors]]
}

# Times the array RapidWright routed, without changing it. This is outside the compile time:
# Vivado only measures what the flow produced.
proc cmd_timing {params} {
    set clock [dict get $params clock]
    open_checkpoint [dict get $params array_dcp]
    if {[llength [get_clocks -quiet $clock]] == 0} {
        create_clock -name $clock -period $::PERIOD [get_ports $clock]
    }
    # The port flops only give the router real endpoints. The flat run has no such flops and
    # its ports are untimed, so excluding these paths compares the same logic.
    # (A design with logic around the copies has none: Vivado routed its ports.)
    set port_flops [get_cells -quiet -hierarchical -filter {NAME =~ *_rw_inline_flop}]
    if {[llength $port_flops] > 0} {
        set_false_path -from $port_flops
        set_false_path -to $port_flops
    }
    set result [measure]
    dict set result port_flops [llength $port_flops]
    report_route_status -file route_status.rpt
    report_timing_summary -file timing.rpt
    dump_paths paths.tsv 1000
    return $result
}

# A general Vivado run with default directives and no PBlocks. The clock comes from synthesis.
proc cmd_flat {params} {
    set args [list -top $::TOP -part $::PART -mode out_of_context -max_dsp -1 {*}[source_args]]
    foreach g $::GENERICS { lappend args -generic $g }
    read_sources [dict get $params sources]
    synth_design {*}$args
    set clock [get_ports -of_objects [get_nets -of_objects [lindex [get_pins -hierarchical -filter {REF_PIN_NAME == C}] 0]]]
    if {[llength $clock] != 1} { die "could not trace a single clock port" }
    create_clock -name [get_property NAME $clock] -period $::PERIOD $clock
    set_property HD.CLK_SRC $::CLK_SRC $clock
    opt_design
    # Extra place_design options for designs that crash the default (--flat-place in run.py).
    place_design {*}[expr {[dict exists $params place_args] ? [dict get $params place_args] : {}}]
    route_design
    set seconds [expr {[clock seconds] - $::STARTED}]
    write_checkpoint -force [dict get $params flat_dcp]
    report_route_status -file flat_route_status.rpt
    report_timing_summary -file flat_timing.rpt
    dump_paths flat_paths.tsv 200
    return [dict merge [measure] [dict create seconds $seconds]]
}

# Written whole and then renamed, because run.py goes on as soon as the file appears.
proc write_result {path result} {
    set text ""
    dict for {key value} $result { append text "$key\t[string map {\n " | " \t " "} $value]\n" }
    write_file $path.tmp $text
    file rename -force $path.tmp $path
}

lassign $argv command params_path result_path
set params [read_file $params_path]
foreach {global key} {PART part TOP top PERIOD period GENERICS generics CLK_SRC clk_src
                      INCLUDE_DIRS include_dirs DEFINES defines} {
    set ::$global [expr {[dict exists $params $key] ? [dict get $params $key] : ""}]
}
cd [dict get $params work_dir]

if {[catch {
    set result [cmd_$command $params]
    dict set result vivado_seconds [expr {[clock seconds] - $::STARTED}]
    write_result $result_path $result
} err]} {
    puts $::errorInfo
    write_result $result_path [dict create error $err]
    exit 1
}
exit 0
