// A small multicore for testing the general flow: NCL clusters of NCORE cores, with real logic
// around the cores. Each core runs a fixed program from its own instruction ROM over a register
// file and a multiplier. A cluster feeds its cores in a chain and an arbiter picks one result per
// cycle. The top links the clusters in a ring and reduces their results to the outputs.

module mc_core #(
    parameter DW = 32
) (
    input               clk,
    input               rst,
    input  [3:0]        core_id,
    input  [DW-1:0]     in_data,
    input               in_valid,
    output reg [DW-1:0] out_data,
    output reg          out_valid
);
    // Instruction ROM: op[31:28] rd[27:24] rs1[23:20] rs2[19:16] imm[15:0].
    (* rom_style = "block" *) reg [31:0] rom [0:511];
    integer i;
    initial begin
        for (i = 0; i < 512; i = i + 1)
            rom[i] = {i[3:0] ^ i[7:4], i[3:0], i[5:2], i[8:5], i[7:0] * 8'd37, i[7:0] ^ 8'h5a};
    end

    reg [DW-1:0] rf [0:15];
    reg [8:0]  pc;
    reg [31:0] instr;
    reg [DW-1:0] a, b, imm;
    reg [3:0]  op_x, rd_x;
    reg [DW-1:0] result;
    reg [3:0]  rd_w;
    reg        we_w;
    reg [DW-1:0] acc;

    // The reset is registered in each core: a reset straight from the top would reach every
    // copy's flops, and RWRoute cannot route that across the array (run92, as on CVA6 in run79).
    reg [1:0] rst_q;
    always @(posedge clk) rst_q <= {rst_q[0], rst};
    wire rst_i = rst_q[1];

    always @(posedge clk) begin
        if (rst_i) begin
            pc <= {5'd0, core_id};
            instr <= 32'd0;
            we_w <= 1'b0;
            out_valid <= 1'b0;
            acc <= {DW{1'b0}};
        end else begin
            // Fetch.
            pc <= (instr[31:28] == 4'hb && a[0]) ? instr[8:0] : pc + 9'd1;
            instr <= rom[pc];
            // Read registers.
            a <= rf[instr[23:20]];
            b <= rf[instr[19:16]];
            imm <= {{(DW-16){instr[15]}}, instr[15:0]};
            op_x <= instr[31:28];
            rd_x <= instr[27:24];
            // Execute.
            case (op_x)
                4'h0: result <= a + b;
                4'h1: result <= a - b;
                4'h2: result <= a ^ b;
                4'h3: result <= a & imm;
                4'h4: result <= a | imm;
                4'h5: result <= a << b[4:0];
                4'h6: result <= a >> b[4:0];
                4'h7: result <= a * b;
                4'h8: result <= acc;
                4'h9: result <= a + imm;
                4'ha: result <= in_valid ? in_data : a;
                default: result <= a;
            endcase
            if (op_x == 4'hc) acc <= acc + a * imm;
            rd_w <= rd_x;
            we_w <= op_x != 4'hb && op_x != 4'he;
            out_valid <= op_x == 4'he;
            if (op_x == 4'he) out_data <= a ^ {core_id, 28'd0};
        end
        // Write back.
        if (we_w) rf[rd_w] <= result;
    end
endmodule


module mc_cluster #(
    parameter NCORE = 8,
    parameter DW = 32
) (
    input               clk,
    input               rst,
    input  [DW-1:0]     in_data,
    input               in_valid,
    output reg [DW-1:0] out_data,
    output reg          out_valid
);
    wire [DW-1:0] core_out [0:NCORE-1];
    wire          core_valid [0:NCORE-1];
    reg  [DW-1:0] link [0:NCORE-1];
    reg           link_valid [0:NCORE-1];
    reg  [2:0]    turn;
    integer k;

    // Core 0 takes the cluster's input; each other core takes its left neighbor's result, mixed
    // with the input.
    always @(posedge clk) begin
        link[0] <= in_data;
        link_valid[0] <= in_valid;
        for (k = 1; k < NCORE; k = k + 1) begin
            link[k] <= core_valid[k-1] ? core_out[k-1] : link[k] ^ in_data;
            link_valid[k] <= core_valid[k-1] | in_valid;
        end
    end

    genvar c;
    generate
        for (c = 0; c < NCORE; c = c + 1) begin : g_core
            mc_core #(.DW(DW)) u_core (
                .clk(clk), .rst(rst), .core_id(c[3:0]),
                .in_data(link[c]), .in_valid(link_valid[c]),
                .out_data(core_out[c]), .out_valid(core_valid[c])
            );
        end
    endgenerate

    // Round-robin arbiter: one valid core result per cycle, starting after the last winner.
    reg found;
    reg [2:0] pick;
    always @(*) begin
        found = 1'b0;
        pick = turn;
        for (k = 0; k < NCORE; k = k + 1)
            if (!found && core_valid[(turn + k) % NCORE]) begin
                found = 1'b1;
                pick = (turn + k) % NCORE;
            end
    end
    always @(posedge clk) begin
        if (rst) begin
            turn <= 3'd0;
            out_valid <= 1'b0;
        end else begin
            out_valid <= found;
            if (found) begin
                out_data <= core_out[pick];
                turn <= pick + 3'd1;
            end
        end
    end
endmodule


module multicore #(
    parameter NCL = 8,
    parameter NCORE = 8,
    parameter DW = 32
) (
    input               clk,
    input               rst,
    input  [DW-1:0]     in_data,
    input               in_valid,
    output reg [DW-1:0] out_data,
    output reg          out_valid,
    output reg [DW-1:0] sum
);
    wire [DW-1:0] cl_out [0:NCL-1];
    wire          cl_valid [0:NCL-1];
    reg  [DW-1:0] ring [0:NCL-1];
    reg           ring_valid [0:NCL-1];
    reg  [DW-1:0] total;
    integer k;

    // The clusters form a ring; cluster 0 also takes the input.
    always @(posedge clk) begin
        ring[0] <= in_valid ? in_data : cl_out[NCL-1];
        ring_valid[0] <= in_valid | cl_valid[NCL-1];
        for (k = 1; k < NCL; k = k + 1) begin
            ring[k] <= cl_out[k-1];
            ring_valid[k] <= cl_valid[k-1];
        end
        total = {DW{1'b0}};
        for (k = 0; k < NCL; k = k + 1)
            total = total + (cl_valid[k] ? cl_out[k] : {DW{1'b0}});
        sum <= total;
        out_data <= cl_out[NCL-1];
        out_valid <= cl_valid[NCL-1];
    end

    genvar g;
    generate
        for (g = 0; g < NCL; g = g + 1) begin : g_cl
            mc_cluster #(.NCORE(NCORE), .DW(DW)) u_cl (
                .clk(clk), .rst(rst),
                .in_data(ring[g]), .in_valid(ring_valid[g]),
                .out_data(cl_out[g]), .out_valid(cl_valid[g])
            );
        end
    endgenerate
endmodule
