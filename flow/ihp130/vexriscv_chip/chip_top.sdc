current_design $::env(DESIGN_NAME)
set_units -time ns

create_clock [get_pins clk_pad/p2c] -name clk_PAD -period $::env(CLOCK_PERIOD)
create_clock [get_pins scan_clk_pad/p2c] -name scan_clk_PAD -period 40
create_clock [get_pins bist_clk_pad/p2c] -name bist_clk_PAD -period 40
create_clock [get_pins jtag_tck_pad/p2c] -name jtag_tck_PAD -period 100
set_clock_groups -asynchronous -group [get_clocks {clk_PAD}] -group [get_clocks {scan_clk_PAD bist_clk_PAD jtag_tck_PAD}]

set input_delay_value [expr $::env(CLOCK_PERIOD) * $::env(IO_DELAY_CONSTRAINT) / 100]
set output_delay_value [expr $::env(CLOCK_PERIOD) * $::env(IO_DELAY_CONSTRAINT) / 100]

set_max_fanout $::env(MAX_FANOUT_CONSTRAINT) [current_design]
if {[info exists ::env(MAX_TRANSITION_CONSTRAINT)]} {
    set_max_transition $::env(MAX_TRANSITION_CONSTRAINT) [current_design]
}
if {[info exists ::env(MAX_CAPACITANCE_CONSTRAINT)]} {
    set_max_capacitance $::env(MAX_CAPACITANCE_CONSTRAINT) [current_design]
}

set clocks [get_clocks clk_PAD]
set input_ports [get_ports {
    rst_n_PAD uart_rx_PAD loader_rx_PAD
    test_mode_PAD test_reset_PAD mbist_start_PAD
    jtag_tck_PAD jtag_tms_PAD jtag_tdi_PAD jtag_trst_n_PAD
    scan_in_PAD scan_enable_PAD scan_capture_PAD
}]
set output_ports [get_ports {uart_tx_PAD loader_tx_PAD scan_out_PAD jtag_tdo_PAD}]

set_input_delay -min 0 -clock $clocks $input_ports
set_input_delay -max $input_delay_value -clock $clocks $input_ports
set_output_delay $output_delay_value -clock $clocks $output_ports

set cap_load [expr $::env(OUTPUT_CAP_LOAD) / 1000.0]
set_load $cap_load [all_outputs]

set_clock_uncertainty $::env(CLOCK_UNCERTAINTY_CONSTRAINT) $clocks
set_clock_transition $::env(CLOCK_TRANSITION_CONSTRAINT) $clocks
set_timing_derate -early [expr 1-[expr $::env(TIME_DERATING_CONSTRAINT) / 100]]
set_timing_derate -late [expr 1+[expr $::env(TIME_DERATING_CONSTRAINT) / 100]]
set_propagated_clock [all_clocks]
