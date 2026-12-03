"""A design small enough to run the whole DFT chain on, and the runner for it.

``small.v`` is four flip-flops with one input and two outputs -- enough for both
kinds of boundary-scan register and short enough to read a netlist of -- and
``run_chain.py`` takes it through the six steps, assembles the patterns and
records what came out.
"""
