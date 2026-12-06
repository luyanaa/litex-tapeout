current_design $::env(DESIGN_NAME)
set_units -time ns

# Clocks are defined on the pad cell outputs, i.e. after the pad.
create_clock [get_pins clk_pad/p2c] -name clk_PAD -period $::env(CLOCK_PERIOD)
create_clock [get_pins scan_clk_pad/p2c] -name scan_clk_PAD -period 40
create_clock [get_pins bist_clk_pad/p2c] -name bist_clk_PAD -period 40
create_clock [get_pins jtag_tck_pad/p2c] -name jtag_tck_PAD -period 100

# Only the test clocks are unrelated to each other.  SYS is
# absent on purpose: its CDC paths are budgeted below, not
# declared false.
set_clock_groups -asynchronous -group [get_clocks {scan_clk_PAD}] \
    -group [get_clocks {bist_clk_PAD jtag_tck_PAD}]

# Bundled-data CDC budget between clk_PAD and the test clocks.
# -ignore_clock_latency is OpenSTA's data-path-only form; -datapath_only is not a
# keyword OpenSTA accepts, and an unknown flag aborts the whole PnR run.
set_max_delay -ignore_clock_latency 2.0 -from [get_clocks clk_PAD] -to [get_clocks scan_clk_PAD]
set_max_delay -ignore_clock_latency 2.0 -from [get_clocks scan_clk_PAD] -to [get_clocks clk_PAD]
set_max_delay -ignore_clock_latency 2.0 -from [get_clocks clk_PAD] -to [get_clocks bist_clk_PAD]
set_max_delay -ignore_clock_latency 2.0 -from [get_clocks bist_clk_PAD] -to [get_clocks clk_PAD]
set_max_delay -ignore_clock_latency 2.0 -from [get_clocks clk_PAD] -to [get_clocks jtag_tck_PAD]
set_max_delay -ignore_clock_latency 2.0 -from [get_clocks jtag_tck_PAD] -to [get_clocks clk_PAD]

set input_delay_value [expr $::env(CLOCK_PERIOD) * $::env(IO_DELAY_CONSTRAINT) / 100]
set output_delay_value [expr $::env(CLOCK_PERIOD) * $::env(IO_DELAY_CONSTRAINT) / 100]

set_max_fanout $::env(MAX_FANOUT_CONSTRAINT) [current_design]
if {[info exists ::env(MAX_TRANSITION_CONSTRAINT)]} {
    set_max_transition $::env(MAX_TRANSITION_CONSTRAINT) [current_design]
}
if {[info exists ::env(MAX_CAPACITANCE_CONSTRAINT)]} {
    set_max_capacitance $::env(MAX_CAPACITANCE_CONSTRAINT) [current_design]
}

set sys_clocks [get_clocks clk_PAD]
set scan_clocks [get_clocks scan_clk_PAD]
set bist_clocks [get_clocks bist_clk_PAD]
set jtag_clocks [get_clocks jtag_tck_PAD]

set jtag_inputs [get_ports {jtag_tms_PAD jtag_tdi_PAD jtag_trst_n_PAD}]
set jtag_outputs [get_ports {jtag_tdo_PAD}]
set scan_inputs [get_ports {scan_in_PAD}]
set scan_outputs [get_ports {scan_out_PAD}]
set sys_inputs [get_ports {rst_n_PAD test_mode_PAD test_reset_PAD uart_rx_PAD loader_rx_PAD scan_enable_PAD scan_capture_PAD mbist_start_PAD}]
set sys_outputs [get_ports {uart_tx_PAD loader_tx_PAD}]

set_input_delay -min 0 -clock $jtag_clocks $jtag_inputs
set_input_delay -max $input_delay_value -clock $jtag_clocks $jtag_inputs
set_output_delay $output_delay_value -clock $jtag_clocks -clock_fall $jtag_outputs
set_input_delay -min 0 -clock $scan_clocks $scan_inputs
set_input_delay -max $input_delay_value -clock $scan_clocks $scan_inputs
set_output_delay $output_delay_value -clock $scan_clocks $scan_outputs
set_input_delay -min 0 -clock $sys_clocks $sys_inputs
set_input_delay -max $input_delay_value -clock $sys_clocks $sys_inputs
set_output_delay $output_delay_value -clock $sys_clocks $sys_outputs

set cap_load [expr $::env(OUTPUT_CAP_LOAD) / 1000.0]
set_load $cap_load [all_outputs]

set_clock_uncertainty $::env(CLOCK_UNCERTAINTY_CONSTRAINT) [get_clocks {clk_PAD scan_clk_PAD bist_clk_PAD jtag_tck_PAD}]
set_clock_transition $::env(CLOCK_TRANSITION_CONSTRAINT) [get_clocks {clk_PAD scan_clk_PAD bist_clk_PAD jtag_tck_PAD}]
set_timing_derate -early [expr 1-[expr $::env(TIME_DERATING_CONSTRAINT) / 100]]
set_timing_derate -late [expr 1+[expr $::env(TIME_DERATING_CONSTRAINT) / 100]]
set_propagated_clock [all_clocks]
