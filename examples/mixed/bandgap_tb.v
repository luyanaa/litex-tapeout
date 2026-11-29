module bandgap_tb;
  reg clk;
  reg rst;
  wire vref_ready;
  mixed_top dut(clk, rst, vref_ready);
  initial begin
    clk = 0;
    rst = 1;
    #10 rst = 0;
    #30 if (vref_ready !== 1'b1) $fatal(1, "bandgap event model did not assert vref");
    $finish;
  end
  always #5 clk = ~clk;
endmodule
