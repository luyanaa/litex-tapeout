`timescale 1ns/1ps
// The csb/web port shape autoMBIST's generated wrapper expects, over the IHP
// `RM_IHPSG13_1P_1024x32_c2_bm_bist`.
//
// The two port models are not the same shape, and that is the whole reason this
// file exists:
//
//   generated wrapper        IHP macro
//   -----------------------  ------------------------------------------------
//   csb0 / web0 (2 lines)    A_MEN / A_WEN / A_REN (3 lines) + A_BM (32-bit)
//   clk0                     A_CLK (+ A_DLY, which is what makes a read take a
//                            full cycle and A_DOUT a register)
//   nothing                  A_BIST_* port, muxed in by A_BIST_EN
//
// So the adapter has to make the enable trio out of two lines, tie the bit mask
// to "write every bit", and decide what to do with the dedicated BIST port.
// This version leaves the BIST port tied off and drives the *functional* port:
// it is what proves the generated controller works on this macro at all, and it
// keeps the macro's own clock mux out of the picture (see section 6.4 of
// docs/dft_integration.md section 6.4 for what the other choice costs).
module ihp_1024x32_bist_port #(
    // the generated wrapper reads these back off the memory instance
    parameter integer ADDR_WIDTH = 10,
    parameter integer DATA_WIDTH = 32
) (
    input  logic                  clk0,
    input  logic                  csb0,
    input  logic                  web0,
    input  logic [ADDR_WIDTH-1:0] addr0,
    input  logic [DATA_WIDTH-1:0] din0,
    output logic [DATA_WIDTH-1:0] dout0
);
    wire men = ~csb0;
    wire wen = ~csb0 & ~web0;
    wire ren = ~csb0 &  web0;

    wire [DATA_WIDTH-1:0] macro_dout;

    // Simulation-only fault injection: bit 0 of one address reads back inverted,
    // so the controller's comparator and its per-bit mask can be shown to fire on
    // a memory whose model cannot be made to fail. Armed by a file rather than by
    // ports, because the memory's pin list belongs to the macro and not to the
    // testbench: unconnected inputs would be z.
    reg [31:0] stuck [0:1];
    reg        stuck_enable = 1'b0;
    reg [ADDR_WIDTH-1:0] stuck_addr = {ADDR_WIDTH{1'b0}};
    reg [ADDR_WIDTH-1:0] last_read_addr = {ADDR_WIDTH{1'b0}};

    initial begin
        stuck[0] = 32'd0;
        stuck[1] = 32'd0;
        $readmemh("stuck.txt", stuck);
        stuck_enable = stuck[0][0];
        stuck_addr = stuck[1][ADDR_WIDTH-1:0];
    end

    always @(posedge clk0)
        if (~csb0 & web0)
            last_read_addr <= addr0;

    assign dout0 = (stuck_enable && last_read_addr == stuck_addr)
                   ? (macro_dout ^ {{(DATA_WIDTH-1){1'b0}}, 1'b1})
                   : macro_dout;

    RM_IHPSG13_1P_1024x32_c2_bm_bist u_macro (
        .A_CLK(clk0), .A_MEN(men), .A_WEN(wen), .A_REN(ren),
        .A_ADDR(addr0), .A_DIN(din0), .A_DLY(1'b1),
        .A_DOUT(macro_dout), .A_BM({DATA_WIDTH{1'b1}}),
        .A_BIST_CLK(1'b0), .A_BIST_EN(1'b0),
        .A_BIST_MEN(1'b0), .A_BIST_WEN(1'b0), .A_BIST_REN(1'b0),
        .A_BIST_ADDR({ADDR_WIDTH{1'b0}}), .A_BIST_DIN({DATA_WIDTH{1'b0}}),
        .A_BIST_BM({DATA_WIDTH{1'b0}})
    );
endmodule
