#
# Copyright (c) 2026 litex-tapeout contributors
# SPDX-License-Identifier: BSD-2-Clause

"""LiteChipLink: a packetized chip-to-chip link for a partitioned SoC.

Why not export Wishbone
-----------------------
A Wishbone transaction is level based and unbounded in time: ``cyc``/``stb`` stay
high until the slave answers, and a slow slave can stall the bus for an arbitrary
number of cycles.  Across a package boundary that becomes a protocol problem (how
does the far side know a request was abandoned?) and a latency problem (every
round trip pays package delay), so the link is packetized: one packet carries a
whole transaction with its own CRC and the receiver answers with one packet.  The
physical interface underneath is a plain word stream, which is what lets the same
packet engine run over 8-bit SDR, 16-bit SDR, DDR or a serialiser later without
touching the CPU or the CSR map.

Wire format (one link word = ``LINK_DATA_WIDTH`` bits)
------------------------------------------------------
Request::

    W0: {opcode[3:0], byte_enable[3:0], beats[7:0]}
    W1: address[31:16]            W2: address[15:0]
    W3, W4: data[31:16], data[15:0]                  (writes only)
    last: CRC-16/CCITT-FALSE over every preceding word

Response::

    W0: {status[3:0], 4'b0, beats[7:0]}
    W1, W2: data[31:16], data[15:0]                  (reads only)
    last: CRC over every preceding word

The CRC covers the header and the address as well, so a corrupted address is
caught rather than silently redirecting a write.  ``beats`` is in the format from
day one, but V1 hardware moves one beat per packet: a burst goes out as N
packets until the cache-line frontend lands, and the target rejects a beat count
it cannot execute instead of mis-executing it.

V1 contract
-----------
* MMIO read and write, byte enables, 32-bit payload;
* one outstanding transaction, backpressure through the word handshake;
* a CRC failure is a *fatal transport error*: replaying a write whose CRC failed
  can execute an MMIO side effect twice, so V1 reports and refuses instead of
  retrying.  Safe retry needs sequence numbers and idempotent registers (V2);
* timeout and bus error reach the CPU as ``bus.err`` plus a sticky status;
* ``link_up`` comes from a HELLO/HELLO_ACK exchange, so a dead or
  mis-programmed link answers immediately instead of timing out per access.

Status
------
The wire format, the CRC and the parsers are verified by
``tests/test_chiplink.py``.  The two packet engines at the bottom are a first
draft: they follow the same format, but they have no two-end simulation
(backpressure, timeout, a corrupted wire) yet, so treat them as unverified until
that lands.  Do not build a bitstream from them on the strength of this
docstring.

Not in V1, on purpose: cache coherency, DMA snooping, atomics, multi-chip
addressing.  A single-core system still has to keep the RISC-V A extension
correct *by policy*: the FPGA side must not let DMA write memory the CPU may
hold as exclusive without an explicit ownership and cache-maintenance rule.
This link does not provide that guarantee and does not pretend to.
"""

from functools import reduce
from operator import or_, xor

from migen import Cat, Constant, Module, Mux, Signal

from litex.soc.interconnect import wishbone


#: link word width; the packet format is defined in terms of these words, so a
#: narrower physical link only changes how many cycles one word takes
LINK_DATA_WIDTH = 16

OP_HELLO = 0x0
OP_HELLO_ACK = 0x1
OP_READ = 0x2
OP_WRITE = 0x3

STATUS_OK = 0
STATUS_BUS_ERROR = 1
STATUS_CRC = 2
STATUS_PROTOCOL = 3
STATUS_TIMEOUT = 4

#: version carried by HELLO; both ends must agree or the link stays down
PROTOCOL_VERSION = 1

#: beats the V1 hardware executes per packet
MAX_BEATS = 1

#: how often the host retries training while the link is down
TRAIN_INTERVAL = 256


# ---------------------------------------------------------------------------
# CRC-16/CCITT-FALSE as a parallel XOR tree


def _crc16_bits(crc, word, width):
    value = crc & 0xFFFF
    for bit in range(width - 1, -1, -1):
        feedback = ((value >> 15) & 1) ^ ((word >> bit) & 1)
        value = (value << 1) & 0xFFFF
        if feedback:
            value ^= 0x1021
    return value


def _crc16_basis(width):
    """GF(2) matrix mapping ``(crc, word)`` onto the next ``crc``.

    Computed once at import so the RTL needs 16 XOR trees instead of 16 shifting
    steps: one cycle per word instead of sixteen.
    """

    table = []
    for index in range(16 + width):
        crc = (1 << index) if index < 16 else 0
        word = (1 << (index - 16)) if index >= 16 else 0
        table.append(_crc16_bits(crc, word, width))
    return table


_BASIS = _crc16_basis(LINK_DATA_WIDTH)


def crc16_word(crc, word):
    """CRC update over one word; works on ints and on migen values alike."""

    bits = []
    for out_bit in range(16):
        terms = [crc[index] for index in range(16) if _BASIS[index] >> out_bit & 1]
        terms += [word[index] for index in range(LINK_DATA_WIDTH)
                  if _BASIS[16 + index] >> out_bit & 1]
        bits.append(reduce(xor, terms) if terms else Constant(0))
    return Cat(*bits)


def crc16_packet(words, width=LINK_DATA_WIDTH):
    """Reference CRC over a list of word values (tests and the wire model)."""

    crc = 0xFFFF
    for word in words:
        crc = _crc16_bits(crc, word, width)
    return crc


# ---------------------------------------------------------------------------
# packet helpers, shared by the RTL, the tests and any software model


def header_word(opcode, byte_enable=0xF, beats=1):
    return ((opcode & 0xF) << 12) | ((byte_enable & 0xF) << 8) | (beats & 0xFF)


def status_word(status, beats=0):
    return ((status & 0xF) << 12) | (beats & 0xFF)


def hello_word(version=PROTOCOL_VERSION):
    return header_word(OP_HELLO, byte_enable=0, beats=version)


def split_word(value):
    return [(value >> 16) & 0xFFFF, value & 0xFFFF]


def join_words(high, low):
    return ((high & 0xFFFF) << 16) | (low & 0xFFFF)


def read_request_packet(address, byte_enable=0xF, beats=1):
    words = [header_word(OP_READ, byte_enable, beats)] + split_word(address)
    return words + [crc16_packet(words)]


def write_request_packet(address, data, byte_enable=0xF):
    words = ([header_word(OP_WRITE, byte_enable, 1)] + split_word(address)
             + split_word(data))
    return words + [crc16_packet(words)]


def response_packet(status, beats=()):
    words = [status_word(status, len(beats))]
    for beat in beats:
        words.extend(split_word(beat))
    return words + [crc16_packet(words)]


def parse_request(words):
    """Decode a request packet from ints; mirrors the target's FSM.

    Returns ``(opcode, byte_enable, beats, address, payload, status)``.
    """

    if len(words) < 4:
        return (None, 0, 0, 0, [], STATUS_PROTOCOL)
    if words[-1] != crc16_packet(words[:-1]):
        return (None, 0, 0, 0, [], STATUS_CRC)
    header = words[0]
    opcode = (header >> 12) & 0xF
    byte_enable = (header >> 8) & 0xF
    beats = header & 0xFF
    if opcode not in (OP_READ, OP_WRITE) or beats == 0:
        return (opcode, byte_enable, beats, 0, [], STATUS_PROTOCOL)
    if beats > MAX_BEATS:
        return (opcode, byte_enable, beats, 0, [], STATUS_PROTOCOL)
    if opcode == OP_READ and len(words) != 4:
        return (opcode, byte_enable, beats, 0, [], STATUS_PROTOCOL)
    address = join_words(words[1], words[2])
    payload = []
    if opcode == OP_WRITE:
        if len(words) != 4 + 2 * beats:
            return (opcode, byte_enable, beats, address, payload, STATUS_PROTOCOL)
        payload = [join_words(words[3 + 2 * index], words[4 + 2 * index])
                   for index in range(beats)]
    return (opcode, byte_enable, beats, address, payload, STATUS_OK)


def parse_response(words):
    """Decode a response packet; returns ``(status, beats, data, code)``."""

    if len(words) < 2:
        return (None, 0, [], STATUS_PROTOCOL)
    if words[-1] != crc16_packet(words[:-1]):
        return (None, 0, [], STATUS_CRC)
    header = words[0]
    status = (header >> 12) & 0xF
    beats = header & 0xFF
    if len(words) != 2 + 2 * beats:
        return (status, beats, [], STATUS_PROTOCOL)
    data = [join_words(words[1 + 2 * index], words[2 + 2 * index])
            for index in range(beats)]
    return (status, beats, data, STATUS_OK)


# ---------------------------------------------------------------------------
# the two ends


def _request_header(byte_enable, opcode, beats):
    return Cat(Constant(beats, 8), Constant(byte_enable, 4), Constant(opcode, 4))


def _response_header(status, beats):
    return Cat(Constant(beats, 8), Constant(0, 4), Constant(status, 4))


class ChipLinkHost(Module):
    """CPU-facing end: a Wishbone slave that turns bus cycles into packets.

    ``bus`` is a Wishbone slave; ``tx``/``rx`` are word streams to the link.
    """

    (IDLE, TRAIN, TRAIN_WAIT, W0, A_HI, A_LO, D_HI, D_LO, CRC, WAIT,
     R_HDR, R_DHI, R_DLO, R_CRC, FINISH) = range(15)

    def __init__(self, tx, rx, bus=None, timeout_cycles=1024,
                 address_width=32, name="chiplink_host"):
        self.tx = tx
        self.rx = rx
        self.bus = bus if bus is not None else wishbone.Interface(
            data_width=32, adr_width=(address_width - 2))
        self.link_up = Signal(name=name + "_link_up")
        self.status = Signal(4, name=name + "_status")
        self.timeouts = Signal(32, name=name + "_timeouts")
        self.crc_errors = Signal(32, name=name + "_crc_errors")
        self.protocol_errors = Signal(32, name=name + "_protocol_errors")
        self.transactions = Signal(32, name=name + "_transactions")
        self.name = name

        state = Signal(4, name=name + "_state")
        address = Signal(32, name=name + "_address")
        write_data = Signal(32, name=name + "_write_data")
        byte_enable = Signal(4, name=name + "_byte_enable")
        read_data = Signal(32, name=name + "_read_data")
        tx_crc = Signal(16, name=name + "_tx_crc")
        rx_crc = Signal(16, name=name + "_rx_crc")
        wait_count = Signal(32, name=name + "_wait_count")
        train_count = Signal(16, name=name + "_train_count")
        is_write = Signal(name=name + "_is_write")
        peer_status = Signal(4, name=name + "_peer_status")
        failed = Signal(name=name + "_failed")

        send_states = (TRAIN, W0, A_HI, A_LO, D_HI, D_LO, CRC)
        self.comb += [
            tx.valid.eq(reduce(or_, [state == s for s in send_states])),
            tx.data.eq(Mux(state == TRAIN, hello_word(),
                           Mux(state == W0,
                               _request_header(byte_enable,
                                               Mux(is_write, OP_WRITE, OP_READ), 1),
                               Mux(state == A_HI, address[16:32],
                                   Mux(state == A_LO, address[0:16],
                                       Mux(state == D_HI, write_data[16:32],
                                           Mux(state == D_LO, write_data[0:16],
                                               tx_crc))))))),
        ]
        advance = Signal()
        self.comb += advance.eq(tx.valid & tx.ready)

        receive_states = (TRAIN_WAIT, R_HDR, R_DHI, R_DLO, R_CRC)
        self.comb += rx.ready.eq(reduce(or_, [state == s for s in receive_states]))
        receive = Signal()
        self.comb += receive.eq(rx.valid & rx.ready)

        # CRC datapath: every word on the wire except the CRC word itself
        self.sync += [
            If(advance & (state != CRC) & (state != TRAIN),
               tx_crc.eq(crc16_word(tx_crc, tx.data))),
            If(receive & (state != R_CRC) & (state != TRAIN_WAIT),
               rx_crc.eq(crc16_word(rx_crc, rx.data))),
        ]

        self.sync += [
            # Wishbone terminators are pulses, one per transaction
            self.bus.ack.eq(0),
            If(state == IDLE,
               If(~self.link_up,
                  If(train_count == 0,
                     train_count.eq(TRAIN_INTERVAL),
                     state.eq(TRAIN),
                     ).Else(
                     train_count.eq(train_count - 1),
                  ),
                  # a dead link fails fast instead of burning the timeout
                  If(self.bus.cyc & self.bus.stb,
                     self.bus.err.eq(1),
                     self.status.eq(STATUS_TIMEOUT),
                  ),
                  ).Else(
                  If(self.bus.cyc & self.bus.stb,
                     address.eq(self.bus.adr << 2),
                     is_write.eq(self.bus.we),
                     write_data.eq(self.bus.dat_w),
                     byte_enable.eq(self.bus.sel),
                     tx_crc.eq(0xFFFF),
                     rx_crc.eq(0xFFFF),
                     failed.eq(0),
                     self.transactions.eq(self.transactions + 1),
                     state.eq(W0),
                  ),
               ),
               ).Elif(state == TRAIN,
                     If(advance,
                        train_count.eq(TRAIN_INTERVAL),
                        state.eq(TRAIN_WAIT)),
                     ).Elif(state == TRAIN_WAIT,
                           If(receive,
                              If(rx.data[12:16] == OP_HELLO_ACK,
                                 self.link_up.eq(1),
                                 ),
                              state.eq(IDLE),
                              ).Elif(train_count == 0,
                                    state.eq(IDLE),
                                    ).Else(
                              train_count.eq(train_count - 1),
                           ),
                           ).Elif(state == W0,
                                 If(advance, state.eq(A_HI)),
                                 ).Elif(state == A_HI,
                                       If(advance, state.eq(A_LO)),
                                       ).Elif(state == A_LO,
                                             If(advance,
                                                state.eq(Mux(is_write, D_HI, CRC))),
                                             ).Elif(state == D_HI,
                                                   If(advance, state.eq(D_LO)),
                                                   ).Elif(state == D_LO,
                                                         If(advance, state.eq(CRC)),
                                                         ).Elif(state == CRC,
                                                               If(advance,
                                                                  wait_count.eq(0),
                                                                  state.eq(WAIT)),
                                                               ).Elif(state == WAIT,
                                                                     If(receive,
                                                                        peer_status.eq(
                                                                            rx.data[12:16]),
                                                                        state.eq(
                                                                            Mux(rx.data[0:8] != 0,
                                                                                R_HDR, R_CRC)),
                                                                        ).Elif(
                                                                        wait_count
                                                                        == timeout_cycles,
                                                                        self.timeouts.eq(
                                                                            self.timeouts + 1),
                                                                        self.status.eq(
                                                                            STATUS_TIMEOUT),
                                                                        failed.eq(1),
                                                                        self.bus.err.eq(1),
                                                                        state.eq(IDLE),
                                                                        ).Else(
                                                                        wait_count.eq(
                                                                            wait_count + 1),
                                                                     ),
                                                                     ).Elif(state == R_HDR,
                                                                           If(rx.valid & rx.ready,
                                                                              state.eq(R_DHI),
                                                                              ),
                                                                           ).Elif(state == R_DHI,
                                                                                 If(receive,
                                                                                    read_data[16:32].eq(
                                                                                        rx.data),
                                                                                    state.eq(R_DLO),
                                                                                    ),
                                                                                 ).Elif(state == R_DLO,
                                                                                       If(receive,
                                                                                          read_data[0:16].eq(
                                                                                              rx.data),
                                                                                          state.eq(R_CRC),
                                                                                          ),
                                                                                       ).Elif(state == R_CRC,
                                                                                             If(receive,
                                                                                                If(rx.data
                                                                                                   != rx_crc,
                                                                                                   self.crc_errors.eq(
                                                                                                       self.crc_errors + 1),
                                                                                                   self.status.eq(
                                                                                                       STATUS_CRC),
                                                                                                   failed.eq(1),
                                                                                                   ).Elif(
                                                                                                   peer_status
                                                                                                   != STATUS_OK,
                                                                                                   self.status.eq(
                                                                                                       peer_status),
                                                                                                   failed.eq(1),
                                                                                                   ),
                                                                                                state.eq(FINISH),
                                                                                                ),
                                                                                             ).Elif(state == FINISH,
                                                                                                   If(failed,
                                                                                                      self.bus.err.eq(1),
                                                                                                      ).Else(
                                                                                                      If(~is_write,
                                                                                                         self.bus.dat_r.eq(
                                                                                                             read_data),
                                                                                                         ),
                                                                                                      self.bus.ack.eq(1),
                                                                                                      self.status.eq(
                                                                                                          STATUS_OK),
                                                                                                   ),
                                                                                                   state.eq(IDLE),
                                                                                                   ),
        ]


class ChipLinkTarget(Module):
    """Chipset-facing end: parses packets and drives the remote Wishbone bus.

    ``bus`` is a Wishbone master into the remote SoC interconnect.
    """

    (IDLE, RX_W0, RX_A_HI, RX_A_LO, RX_DATA_HI, RX_DATA_LO, RX_CRC, EXEC,
     RESP_HDR, RESP_DHI, RESP_DLO, RESP_CRC, TRAIN_ACK) = range(13)

    def __init__(self, tx, rx, bus=None, address_width=32, name="chiplink_target"):
        self.tx = tx
        self.rx = rx
        self.bus = bus if bus is not None else wishbone.Interface(
            data_width=32, adr_width=(address_width - 2))
        self.link_up = Signal(name=name + "_link_up")
        self.transactions = Signal(32, name=name + "_transactions")
        self.crc_errors = Signal(32, name=name + "_crc_errors")
        self.protocol_errors = Signal(32, name=name + "_protocol_errors")
        self.error_responses = Signal(32, name=name + "_error_responses")
        self.name = name

        state = Signal(4, name=name + "_state")
        opcode = Signal(4, name=name + "_opcode")
        byte_enable = Signal(4, name=name + "_byte_enable")
        beats = Signal(8, name=name + "_beats")
        address = Signal(32, name=name + "_address")
        write_data = Signal(32, name=name + "_write_data")
        read_data = Signal(32, name=name + "_read_data")
        rx_crc = Signal(16, name=name + "_rx_crc")
        tx_crc = Signal(16, name=name + "_tx_crc")
        response_status = Signal(4, name=name + "_response_status")
        response_beats = Signal(8, name=name + "_response_beats")

        receive_states = (RX_W0, RX_A_HI, RX_A_LO, RX_DATA_HI, RX_DATA_LO,
                          RX_CRC)
        self.comb += rx.ready.eq(reduce(or_, [state == s for s in receive_states]))
        receive = Signal()
        self.comb += receive.eq(rx.valid & rx.ready)
        self.sync += If(receive & (state != RX_CRC),
                        rx_crc.eq(crc16_word(rx_crc, rx.data)))

        send_states = (TRAIN_ACK, RESP_HDR, RESP_DHI, RESP_DLO, RESP_CRC)
        self.comb += [
            tx.valid.eq(reduce(or_, [state == s for s in send_states])),
            tx.data.eq(Mux(state == TRAIN_ACK, Constant(header_word(OP_HELLO_ACK)),
                           Mux(state == RESP_HDR,
                               _response_header(response_status, response_beats),
                               Mux(state == RESP_DHI, read_data[16:32],
                                   Mux(state == RESP_DLO, read_data[0:16],
                                       tx_crc))))),
        ]
        advance = Signal()
        self.comb += advance.eq(tx.valid & tx.ready)
        self.sync += If(advance & (state != RESP_CRC),
                        tx_crc.eq(crc16_word(tx_crc, tx.data)))

        self.comb += [
            self.bus.adr.eq(address[2:2 + self.bus.adr_width]),
            self.bus.dat_w.eq(write_data),
            self.bus.sel.eq(byte_enable),
            self.bus.we.eq(opcode == OP_WRITE),
            self.bus.cyc.eq(state == self.EXEC),
            self.bus.stb.eq(state == self.EXEC),
        ]

        self.sync += [
            If(state == IDLE,
               If(receive,
                  If(rx.data[12:16] == OP_HELLO,
                     If(rx.data[0:8] == PROTOCOL_VERSION,
                        tx_crc.eq(0xFFFF),
                        state.eq(TRAIN_ACK),
                        ),
                     ).Else(
                     opcode.eq(rx.data[12:16]),
                     byte_enable.eq(rx.data[8:12]),
                     beats.eq(rx.data[0:8]),
                     rx_crc.eq(0xFFFF),
                     tx_crc.eq(0xFFFF),
                     response_status.eq(STATUS_OK),
                     response_beats.eq(0),
                     read_data.eq(0),
                     write_data.eq(0),
                     self.transactions.eq(self.transactions + 1),
                     state.eq(RX_A_HI),
                  ),
               ),
               ).Elif(state == TRAIN_ACK,
                     If(advance,
                        self.link_up.eq(1),
                        state.eq(IDLE)),
                     ).Elif(state == RX_A_HI,
                           If(receive,
                              address[16:32].eq(rx.data),
                              state.eq(RX_A_LO)),
                           ).Elif(state == RX_A_LO,
                                 If(receive,
                                    address[0:16].eq(rx.data),
                                    state.eq(Mux(opcode == OP_WRITE,
                                                 RX_DATA_HI, RX_CRC)),
                                    ),
                                 ).Elif(state == RX_DATA_HI,
                                       If(receive,
                                          write_data[16:32].eq(rx.data),
                                          state.eq(RX_DATA_LO),
                                          ),
                                       ).Elif(state == RX_DATA_LO,
                                             If(receive,
                                                write_data[0:16].eq(rx.data),
                                                state.eq(RX_CRC),
                                                ),
                                             ).Elif(state == RX_CRC,
                                             If(receive,
                                                If(rx.data != rx_crc,
                                                   self.crc_errors.eq(
                                                       self.crc_errors + 1),
                                                   response_status.eq(STATUS_CRC),
                                                   response_beats.eq(0),
                                                   tx_crc.eq(0xFFFF),
                                                   state.eq(RESP_HDR),
                                                   ).Elif(beats != MAX_BEATS,
                                                         self.protocol_errors.eq(
                                                             self.protocol_errors + 1),
                                                         response_status.eq(
                                                             STATUS_PROTOCOL),
                                                         response_beats.eq(0),
                                                         tx_crc.eq(0xFFFF),
                                                         state.eq(RESP_HDR),
                                                         ).Else(
                                                   # payload complete and checksum
                                                   # good: the write completes in
                                                   # EXEC, the read is fetched there
                                                   state.eq(EXEC),
                                                ),
                                                ),
                                             ).Elif(state == EXEC,
                                                   If(self.bus.ack | self.bus.err,
                                                      If(self.bus.err,
                                                         self.error_responses.eq(
                                                             self.error_responses + 1),
                                                         response_status.eq(
                                                             STATUS_BUS_ERROR),
                                                         response_beats.eq(0),
                                                         tx_crc.eq(0xFFFF),
                                                         state.eq(RESP_HDR),
                                                         ).Else(
                                                         read_data.eq(self.bus.dat_r),
                                                         response_beats.eq(
                                                             Mux(opcode == OP_READ, beats, 0)),
                                                         tx_crc.eq(0xFFFF),
                                                         state.eq(RESP_HDR),
                                                      ),
                                                      ),
                                                   ).Elif(state == RESP_HDR,
                                                         If(advance,
                                                            state.eq(Mux(
                                                                response_beats != 0,
                                                                RESP_DHI, RESP_CRC)),
                                                            ),
                                                         ).Elif(state == RESP_DHI,
                                                               If(advance,
                                                                  state.eq(RESP_DLO)),
                                                               ).Elif(state == RESP_DLO,
                                                                     If(advance,
                                                                        state.eq(RESP_CRC)),
                                                                     ).Elif(state == RESP_CRC,
                                                                           If(advance,
                                                                              state.eq(IDLE)),
                                                                           ),
        ]
