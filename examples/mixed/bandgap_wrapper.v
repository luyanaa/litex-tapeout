module mixed_top(
  input clk,
  input rst,
  output reg vref_ready
);
  wire vref;
  bandgap_top bandgap(
    .vdd(1'b1),
    .vss(1'b0),
    .vref(vref)
  );
  always @(posedge clk) begin
    if (rst) vref_ready <= 1'b0;
    else vref_ready <= vref;
  end
endmodule

