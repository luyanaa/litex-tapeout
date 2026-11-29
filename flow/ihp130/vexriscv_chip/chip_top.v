// Minimal SG13CMOS5L pad ring around the LiteX VexRiscv core.
// Pad power pins are LEF-only; they are connected by abutment and the PDN.
`default_nettype none

module chip_top (
    inout wire clk_PAD,
    inout wire rst_n_PAD,
    inout wire uart_tx_PAD,
    inout wire uart_rx_PAD
);

    wire clk;
    wire rst_n;
    wire uart_tx;
    wire uart_rx;

    sg13cmos5l_IOPadIn clk_pad (
        .pad(clk_PAD),
        .p2c(clk)
    );

    sg13cmos5l_IOPadIn rst_n_pad (
        .pad(rst_n_PAD),
        .p2c(rst_n)
    );

    sg13cmos5l_IOPadIn uart_rx_pad (
        .pad(uart_rx_PAD),
        .p2c(uart_rx)
    );

    sg13cmos5l_IOPadOut4mA uart_tx_pad (
        .pad(uart_tx_PAD),
        .c2p(uart_tx)
    );

    (* keep *) sg13cmos5l_IOPadIOVdd iovdd_pad ();
    (* keep *) sg13cmos5l_IOPadIOVss iovss_pad ();
    (* keep *) sg13cmos5l_IOPadVdd vdd_pad ();
    (* keep *) sg13cmos5l_IOPadVss vss_pad ();

    // LiteX core.  sys_rst is active-high, the pad is active-low.
    vexriscv i_chip_core (
        .sys_clk  (clk),
        .sys_rst  (~rst_n),
        .serial_tx(uart_tx),
        .serial_rx(uart_rx)
    );

endmodule

`default_nettype wire
