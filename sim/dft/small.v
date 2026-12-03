module small (
  input  sys_clk,
  input  test_mode,
  input  sys_rst,
  input  din,
  output dout,
  output parity
);

  reg dout_r;
  reg parity_r;

  always @(posedge sys_clk) begin
    if (sys_rst) begin
      dout_r   <= 1'b0;
      parity_r <= 1'b0;
    end else begin
      dout_r   <= din ^ dout_r;
      parity_r <= din ^ parity_r ^ dout_r;
    end
  end

  assign dout   = dout_r;
  assign parity = parity_r;

endmodule
