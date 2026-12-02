// A multicore: ROWS x COLS tiles in a 2D mesh. Each tile is one CVA6 core (openhwgroup/cva6
// v5.3.0, 64-bit RV64GC with FPU, MMU and write-through caches; sources in hdl/third_party/cva6),
// 64 KB of local memory and a mesh router, as in tiled manycores such as OpenPiton. All logic is
// inside the tiles; the top only wires neighbors together and brings the mesh's (0,0) west port
// out as the host port.
//
// A flit is {dst_x, dst_y, word address (16), data (64)}. Routing is dimension ordered (X, then
// Y). A flit that reaches its tile is written into that tile's memory, which is how the host
// loads programs. A core sends a flit by storing to 0x4000_0000 + {dst_x, dst_y, word} << 3.

`include "rvfi_types.svh"

module cva6_mesh #(
    parameter int ROWS = 4,
    parameter int COLS = 4,
    parameter int XB = 3,
    parameter int YB = 3,
    localparam int FLIT = XB + YB + 16 + 64
) (
    input  logic            clk,
    input  logic            rst_n,
    input  logic            host_in_valid,
    input  logic [FLIT-1:0] host_in_data,
    output logic            host_in_ready,
    output logic            host_out_valid,
    output logic [FLIT-1:0] host_out_data,
    input  logic            host_out_ready
);
  // Directions: 0 north (y-1), 1 east (x+1), 2 south (y+1), 3 west (x-1).
  logic [3:0]      in_valid [ROWS][COLS];
  logic [4*FLIT-1:0] in_data [ROWS][COLS];
  logic [3:0]      in_ready [ROWS][COLS];
  logic [3:0]      out_valid[ROWS][COLS];
  logic [4*FLIT-1:0] out_data[ROWS][COLS];
  logic [3:0]      out_ready[ROWS][COLS];

  for (genvar r = 0; r < ROWS; r++) begin : g_row
    for (genvar c = 0; c < COLS; c++) begin : g_col
      cva6_tile #(.XB(XB), .YB(YB)) u_tile (
          .clk      (clk),
          .rst_n    (rst_n),
          .my_x     (XB'(c)),
          .my_y     (YB'(r)),
          .in_valid (in_valid[r][c]),
          .in_data  (in_data[r][c]),
          .in_ready (in_ready[r][c]),
          .out_valid(out_valid[r][c]),
          .out_data (out_data[r][c]),
          .out_ready(out_ready[r][c])
      );
      // North port: from the tile above, or nothing at the top edge.
      if (r > 0) begin : g_n
        assign in_valid[r][c][0] = out_valid[r-1][c][2];
        assign in_data[r][c][0*FLIT+:FLIT] = out_data[r-1][c][2*FLIT+:FLIT];
        assign out_ready[r][c][0] = in_ready[r-1][c][2];
      end else begin : g_n_edge
        assign in_valid[r][c][0] = 1'b0;
        assign in_data[r][c][0*FLIT+:FLIT] = '0;
        assign out_ready[r][c][0] = 1'b1;
      end
      if (c < COLS - 1) begin : g_e
        assign in_valid[r][c][1] = out_valid[r][c+1][3];
        assign in_data[r][c][1*FLIT+:FLIT] = out_data[r][c+1][3*FLIT+:FLIT];
        assign out_ready[r][c][1] = in_ready[r][c+1][3];
      end else begin : g_e_edge
        assign in_valid[r][c][1] = 1'b0;
        assign in_data[r][c][1*FLIT+:FLIT] = '0;
        assign out_ready[r][c][1] = 1'b1;
      end
      if (r < ROWS - 1) begin : g_s
        assign in_valid[r][c][2] = out_valid[r+1][c][0];
        assign in_data[r][c][2*FLIT+:FLIT] = out_data[r+1][c][0*FLIT+:FLIT];
        assign out_ready[r][c][2] = in_ready[r+1][c][0];
      end else begin : g_s_edge
        assign in_valid[r][c][2] = 1'b0;
        assign in_data[r][c][2*FLIT+:FLIT] = '0;
        assign out_ready[r][c][2] = 1'b1;
      end
      // West port: from the tile to the left; tile (0,0)'s is the host port.
      if (c > 0) begin : g_w
        assign in_valid[r][c][3] = out_valid[r][c-1][1];
        assign in_data[r][c][3*FLIT+:FLIT] = out_data[r][c-1][1*FLIT+:FLIT];
        assign out_ready[r][c][3] = in_ready[r][c-1][1];
      end else if (r == 0) begin : g_w_host
        assign in_valid[r][c][3] = host_in_valid;
        assign in_data[r][c][3*FLIT+:FLIT] = host_in_data;
        assign host_in_ready = in_ready[r][c][3];
        assign host_out_valid = out_valid[r][c][3];
        assign host_out_data = out_data[r][c][3*FLIT+:FLIT];
        assign out_ready[r][c][3] = host_out_ready;
      end else begin : g_w_edge
        assign in_valid[r][c][3] = 1'b0;
        assign in_data[r][c][3*FLIT+:FLIT] = '0;
        assign out_ready[r][c][3] = 1'b1;
      end
    end
  end
endmodule


// One tile: a CVA6 core, its local memory (AXI slave) and a 5-port mesh router.
module cva6_tile #(
    parameter int XB = 3,
    parameter int YB = 3,
    parameter int MEM_WORDS = 8192,  // 64 KB of 64-bit words
    localparam int FLIT = XB + YB + 16 + 64
) (
    input  logic              clk,
    input  logic              rst_n,
    input  logic [XB-1:0]     my_x,
    input  logic [YB-1:0]     my_y,
    input  logic [3:0]        in_valid,
    input  logic [4*FLIT-1:0] in_data,
    output logic [3:0]        in_ready,
    output logic [3:0]        out_valid,
    output logic [4*FLIT-1:0] out_data,
    input  logic [3:0]        out_ready
);
  // ---------------------------------------------------------------- reset
  // The reset is registered in each tile, as tiled designs do: the mesh's reset then reaches one
  // flop per tile, and the tile's own reset tree (thousands of flops) stays inside it.
  // max_fanout splits the tile's reset into nets of at most 256 loads: Vivado 2024.2's flat
  // placement segfaults replicating 12 nets of 3500 loads onto BUFG_FABRIC (runs 80-86).
  (* max_fanout = 256 *) logic [1:0] rst_q;
  always_ff @(posedge clk) rst_q <= {rst_q[0], rst_n};
  wire rst_ni = rst_q[1];

  // ---------------------------------------------------------------- core
  function automatic config_pkg::cva6_cfg_t tile_config(config_pkg::cva6_user_cfg_t user);
    config_pkg::cva6_user_cfg_t cfg = user;
    cfg.FpgaEn = bit'(1);  // caches and register files in FPGA memories
    cfg.CvxifEn = bit'(0);  // no example coprocessor
    cfg.RVZiCond = bit'(0);
    cfg.NrNonIdempotentRules = unsigned'(1);  // the mailbox region is not memory
    cfg.NonIdempotentAddrBase = 1024'({64'h4000_0000});
    cfg.NonIdempotentLength = 1024'({64'h4000_0000});
    return build_config_pkg::build_config(cfg);
  endfunction
  localparam config_pkg::cva6_cfg_t CVA6Cfg = tile_config(cva6_config_pkg::cva6_cfg);
  // The RVFI trace types CVA6 needs internally; the trace output itself is left open.
  localparam type rvfi_probes_instr_t = `RVFI_PROBES_INSTR_T(CVA6Cfg);
  localparam type rvfi_probes_csr_t = `RVFI_PROBES_CSR_T(CVA6Cfg);
  localparam type rvfi_probes_t = struct packed {
    logic csr;
    logic instr;
  };

  ariane_axi::req_t  axi_req;
  ariane_axi::resp_t axi_resp;

  ariane #(
      .CVA6Cfg            (CVA6Cfg),
      .rvfi_probes_instr_t(rvfi_probes_instr_t),
      .rvfi_probes_csr_t  (rvfi_probes_csr_t),
      .rvfi_probes_t      (rvfi_probes_t)
  ) i_ariane (
      .clk_i        (clk),
      .rst_ni       (rst_ni),
      .boot_addr_i  (64'h8000_0000),
      .hart_id_i    (64'({my_y, my_x})),
      .irq_i        (2'b00),
      .ipi_i        (1'b0),
      .time_irq_i   (1'b0),
      .debug_req_i  (1'b0),
      .rvfi_probes_o(),
      .noc_req_o    (axi_req),
      .noc_resp_i   (axi_resp)
  );

  // ---------------------------------------------------------------- router
  // Inputs 0-3 are the mesh ports, 4 is this core's mailbox. Outputs 0-3 are the mesh ports,
  // 4 is this tile's memory.
  logic [4:0]      head_valid;
  logic [FLIT-1:0] head      [5];
  logic [4:0]      pop;
  logic            inj_valid, inj_ready;
  logic [FLIT-1:0] inj_data;

  for (genvar i = 0; i < 5; i++) begin : g_in
    logic [FLIT-1:0] q[4];
    logic [2:0] count;
    logic [1:0] rd, wr;
    logic push;
    logic ready_q;
    if (i < 4) begin : g_mesh
      assign push = in_valid[i] && ready_q;
      assign in_ready[i] = ready_q;
    end else begin : g_local
      assign push = inj_valid && inj_ready;
      assign inj_ready = ready_q;
    end
    // Ready is registered and leaves room for the one flit that may follow it.
    always_ff @(posedge clk) begin
      if (!rst_ni) begin
        count <= '0;
        rd <= '0;
        wr <= '0;
        ready_q <= 1'b0;
      end else begin
        if (push) begin
          q[wr] <= (i < 4) ? in_data[i*FLIT+:FLIT] : inj_data;
          wr <= wr + 1'b1;
        end
        if (pop[i]) rd <= rd + 1'b1;
        count <= count + push - pop[i];
        ready_q <= (count + push - pop[i]) <= 3'd2;
      end
    end
    assign head_valid[i] = count != 0;
    assign head[i] = q[rd];
  end

  // Dimension-ordered route of each head flit.
  logic [2:0] route[5];
  for (genvar i = 0; i < 5; i++) begin : g_route
    wire [XB-1:0] dx = head[i][FLIT-1-:XB];
    wire [YB-1:0] dy = head[i][FLIT-1-XB-:YB];
    assign route[i] = dx > my_x ? 3'd1 : dx < my_x ? 3'd3 : dy > my_y ? 3'd2 : dy < my_y ? 3'd0 : 3'd4;
  end

  // Each output: a register, filled by a round-robin choice among the heads routed to it.
  logic [4:0]      oreg_valid;
  logic [FLIT-1:0] oreg[5];
  logic [4:0]      oreg_take;
  logic [2:0]      prio[5];
  logic [4:0]      grant[5];

  for (genvar o = 0; o < 5; o++) begin : g_out
    logic [4:0] req;
    logic free;
    for (genvar i = 0; i < 5; i++) begin : g_req
      assign req[i] = head_valid[i] && route[i] == 3'(o);
    end
    assign free = !oreg_valid[o] || oreg_take[o];
    always_comb begin
      grant[o] = '0;
      for (int k = 0; k < 5; k++) begin
        automatic int i = (prio[o] + k) % 5;
        if (free && req[i] && grant[o] == 0) grant[o][i] = 1'b1;
      end
    end
    always_ff @(posedge clk) begin
      if (!rst_ni) begin
        oreg_valid[o] <= 1'b0;
        prio[o] <= '0;
      end else if (free) begin
        oreg_valid[o] <= |grant[o];
        for (int i = 0; i < 5; i++) begin
          if (grant[o][i]) begin
            oreg[o] <= head[i];
            prio[o] <= (i == 4) ? 3'd0 : 3'(i + 1);
          end
        end
      end
    end
    if (o < 4) begin : g_mesh
      assign out_valid[o] = oreg_valid[o];
      assign out_data[o*FLIT+:FLIT] = oreg[o];
      assign oreg_take[o] = out_ready[o];
    end else begin : g_local
      assign oreg_take[o] = 1'b1;  // the memory takes a flit every cycle
    end
  end
  for (genvar i = 0; i < 5; i++) begin : g_pop
    assign pop[i] = grant[0][i] | grant[1][i] | grant[2][i] | grant[3][i] | grant[4][i];
  end

  // ---------------------------------------------------------------- memory
  // True dual port: port A serves the core's AXI requests, port B writes flits from the mesh.
  localparam int AW = $clog2(MEM_WORDS);
  (* ram_style = "block" *) logic [63:0] mem[MEM_WORDS];
  logic          a_en, a_we;
  logic [AW-1:0] a_addr;
  logic [63:0]   a_wdata, a_rdata;
  logic [7:0]    a_be;

  always_ff @(posedge clk) begin
    if (a_en) begin
      for (int b = 0; b < 8; b++) if (a_we && a_be[b]) mem[a_addr][b*8+:8] <= a_wdata[b*8+:8];
      a_rdata <= mem[a_addr];
    end
  end
  always_ff @(posedge clk) begin
    if (oreg_valid[4]) mem[oreg[4][64+:AW]] <= oreg[4][63:0];
  end

  // ---------------------------------------------------------------- AXI slave
  // One burst at a time, one beat every two cycles. Addresses with bit 30 set are the mailbox:
  // a write there sends a flit, a read returns 0. Atomics are treated as plain writes.
  typedef enum logic [2:0] {IDLE, RD_ADDR, RD_DATA, WR_DATA, WR_RESP} state_t;
  state_t state;
  ariane_axi::id_t id;
  logic [63:0] addr;
  logic [7:0]  beats;
  logic        mailbox;

  assign mailbox = addr[30];
  assign inj_data = {addr[16+YB+:XB], addr[16+:YB], 3'b000, addr[3+:13], axi_req.w.data};
  assign inj_valid = state == WR_DATA && axi_req.w_valid && mailbox;

  always_comb begin
    axi_resp = '0;
    axi_resp.aw_ready = state == IDLE;
    axi_resp.ar_ready = state == IDLE && !axi_req.aw_valid;
    axi_resp.w_ready = state == WR_DATA && (!mailbox || inj_ready);
    axi_resp.b_valid = state == WR_RESP;
    axi_resp.b.id = id;
    axi_resp.r_valid = state == RD_DATA;
    axi_resp.r.id = id;
    axi_resp.r.data = mailbox ? 64'd0 : a_rdata;
    axi_resp.r.last = beats == 0;
    a_en = (state == RD_ADDR) || (state == WR_DATA && axi_req.w_valid && !mailbox);
    a_we = state == WR_DATA;
    a_addr = addr[3+:AW];
    a_wdata = axi_req.w.data;
    a_be = axi_req.w.strb;
  end

  always_ff @(posedge clk) begin
    if (!rst_ni) begin
      state <= IDLE;
    end else begin
      case (state)
        IDLE:
        if (axi_req.aw_valid) begin
          state <= WR_DATA;
          id <= axi_req.aw.id;
          addr <= axi_req.aw.addr;
        end else if (axi_req.ar_valid) begin
          state <= RD_ADDR;
          id <= axi_req.ar.id;
          addr <= axi_req.ar.addr;
          beats <= axi_req.ar.len;
        end
        RD_ADDR: state <= RD_DATA;
        RD_DATA:
        if (axi_req.r_ready) begin
          if (beats == 0) state <= IDLE;
          else begin
            state <= RD_ADDR;
            beats <= beats - 1'b1;
            addr <= addr + 64'd8;
          end
        end
        WR_DATA:
        if (axi_req.w_valid && axi_resp.w_ready) begin
          addr <= addr + 64'd8;
          if (axi_req.w.last) state <= WR_RESP;
        end
        WR_RESP: if (axi_req.b_ready) state <= IDLE;
        default: state <= IDLE;
      endcase
    end
  end
endmodule
