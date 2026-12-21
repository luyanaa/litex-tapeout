"""LiteChipLink: a packetized word link between SoCs on different dies.

The link carries memory-mapped traffic between a *host* (the die that owns the
CPU and issues the access) and one or more *targets* (the dies that own the
memory or the peripheral and answer).  It is deliberately narrow and dumb: a
16-bit source-synchronous word stream in each direction, one packet in flight
per port, and a CRC on every packet.

Why packets and not a Wishbone bridge
-------------------------------------
A Wishbone strobe crossing a chip boundary turns every remote access into an
unbounded round trip with no framing: a glitch, a lost word or a bead of noise
on the board corrupts an access with no way to tell.  Framing the transaction
buys three things a raw bus cannot: a target field (so one port can carry a
whole remote chip), an error *status* the CPU can handle, and a CRC that turns
silent corruption into a reported fault.

Wire format, version 2
----------------------
A request packet, 16-bit words, most significant word first::

    W0 = opcode[3:0]  target[7:0]  be[3:0]
    W1 = tid[7:0]     beats[7:0]
    W2 = address[31:16]
    W3 = address[15:0]
    W4.. = payload, one 32-bit beat per two words (writes only)
    last = CRC-16/CCITT-FALSE over every preceding word

A response packet::

    W0 = status[3:0]  source[7:0]  4'b0
    W1 = tid[7:0]     beats[7:0]
    W2.. = payload (reads only)
    last = CRC

``HELLO`` is a single word and ``HELLO_ACK`` is two (the answer plus the
peer's protocol version); neither carries a CRC, because a lost keepalive
only costs one retry interval and a corrupted one is rejected by its
opcode.

The ``target`` field is what makes the host side scale: port ``i`` goes to one
die today, but nothing in the format assumes that, so a switch die can sit in
the middle later without touching the host.  ``tid`` is reserved for several
transactions in flight; version 2 keeps a single outstanding transaction per
port and pins ``tid`` to zero.

Error semantics, and why the host never retries
-----------------------------------------------
A transport error is reported to the CPU as a bus error with a status code, and
the host does not retry on its own: a write that reached the target may already
have been executed, so a retry would execute it twice.  ``STATUS_TIMEOUT`` in
particular means "unknown", not "not done" -- the testbench asserts exactly that
by checking the remote side really did perform the write.  A retry-safe
transport needs sequence numbers and an idempotent command path; that is a
version 3 problem.

A target that receives a packet for somebody else consumes the whole packet word
by word and answers nothing (``dropped`` counts these).  Staying silent instead
of replying "not me" is what keeps the word stream in synchronisation when
several targets share one physical link.
"""

from functools import reduce
from operator import or_, xor

from migen import Case, Cat, Constant, If, Mux, Module, Signal

from litex.soc.interconnect import wishbone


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

PROTOCOL_VERSION = 2

TARGET_BROADCAST = 0xFF
MAX_BEATS = 1
TRAIN_INTERVAL = 256


def protocol_contract(name="chiplink"):
    """The parts of the protocol both dies and the software have to agree on.

    Kept as data so the system contract can emit it into ``link_contract.json``
    next to the memory map, instead of two generators each hard-coding a copy.
    """

    return {
        "name": name,
        "version": PROTOCOL_VERSION,
        "word_width": LINK_DATA_WIDTH,
        "endianness": "big-endian words, 32-bit beats high word first",
        "max_beats": MAX_BEATS,
        "train_interval_cycles": TRAIN_INTERVAL,
        "broadcast_target": TARGET_BROADCAST,
        "opcodes": {"hello": OP_HELLO, "hello_ack": OP_HELLO_ACK,
                    "read": OP_READ, "write": OP_WRITE},
        "status": {"ok": STATUS_OK, "bus_error": STATUS_BUS_ERROR,
                   "crc": STATUS_CRC, "protocol": STATUS_PROTOCOL,
                   "timeout": STATUS_TIMEOUT},
        "fields": {
            "request.header": ["opcode:4", "target:8", "byte_enable:4"],
            "request.control": ["tid:8", "beats:8"],
            "response.header": ["status:4", "source:8", "reserved:4"],
            "response.control": ["tid:8", "beats:8"],
        },
        "retry_on_error": False,
        "coherency": "none: single memory owner, DMA must follow cache "
                     "maintenance",
    }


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

    Computed once at import so the RTL needs 16 XOR trees instead of sixteen
    shifting steps: one cycle per word instead of sixteen.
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

    if isinstance(crc, int):
        crc = Constant(crc, 16)
    if isinstance(word, int):
        word = Constant(word, LINK_DATA_WIDTH)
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


def request_header(opcode, target, byte_enable):
    return ((opcode & 0xF) << 12) | ((target & 0xFF) << 4) | (byte_enable & 0xF)


def request_control(tid, beats):
    return ((tid & 0xFF) << 8) | (beats & 0xFF)


def response_header(status, source):
    return ((status & 0xF) << 12) | ((source & 0xFF) << 4)


def response_control(tid, beats):
    return ((tid & 0xFF) << 8) | (beats & 0xFF)


def hello_word(target=TARGET_BROADCAST):
    return request_header(OP_HELLO, target, 0)


def hello_ack_word(source):
    return response_header(OP_HELLO_ACK, source)


def split_word(value):
    return [(value >> 16) & 0xFFFF, value & 0xFFFF]


def join_words(high, low):
    return ((high & 0xFFFF) << 16) | (low & 0xFFFF)


def read_request_packet(address, target=0, byte_enable=0xF, tid=0, beats=1):
    words = [request_header(OP_READ, target, byte_enable),
             request_control(tid, beats)] + split_word(address)
    return words + [crc16_packet(words)]


def write_request_packet(address, data, target=0, byte_enable=0xF, tid=0):
    words = ([request_header(OP_WRITE, target, byte_enable),
              request_control(tid, 1)] + split_word(address) + split_word(data))
    return words + [crc16_packet(words)]


def response_packet(status, source, beats=(), tid=0):
    words = [response_header(status, source), response_control(tid, len(beats))]
    for beat in beats:
        words.extend(split_word(beat))
    return words + [crc16_packet(words)]


def request_length(opcode, beats=1):
    """Words on the wire for one request; used by link budgets and tests."""

    if opcode == OP_WRITE:
        return 2 + 2 + 2 * beats + 1
    return 2 + 2 + 1


def parse_request(words):
    """Decode a request packet from ints; mirrors the target's FSM.

    Returns ``(opcode, target, byte_enable, tid, beats, address, payload,
    status)``.
    """

    if len(words) < 5:
        return (None, 0, 0, 0, 0, 0, [], STATUS_PROTOCOL)
    if words[-1] != crc16_packet(words[:-1]):
        return (None, 0, 0, 0, 0, 0, [], STATUS_CRC)
    header, control = words[0], words[1]
    opcode = (header >> 12) & 0xF
    target = (header >> 4) & 0xFF
    byte_enable = header & 0xF
    tid = (control >> 8) & 0xFF
    beats = control & 0xFF
    if opcode not in (OP_READ, OP_WRITE) or beats == 0 or beats > MAX_BEATS:
        return (opcode, target, byte_enable, tid, beats, 0, [], STATUS_PROTOCOL)
    if opcode == OP_READ and len(words) != 5:
        return (opcode, target, byte_enable, tid, beats, 0, [], STATUS_PROTOCOL)
    address = join_words(words[2], words[3])
    payload = []
    if opcode == OP_WRITE:
        if len(words) != 5 + 2 * beats:
            return (opcode, target, byte_enable, tid, beats, address, [],
                    STATUS_PROTOCOL)
        payload = [join_words(words[4 + 2 * index], words[5 + 2 * index])
                   for index in range(beats)]
    return (opcode, target, byte_enable, tid, beats, address, payload,
            STATUS_OK)


def parse_response(words):
    """Decode a response packet; returns ``(status, source, tid, beats, data, code)``."""

    if len(words) < 3:
        return (None, 0, 0, 0, [], STATUS_PROTOCOL)
    if words[-1] != crc16_packet(words[:-1]):
        return (None, 0, 0, 0, [], STATUS_CRC)
    header, control = words[0], words[1]
    status = (header >> 12) & 0xF
    source = (header >> 4) & 0xFF
    tid = (control >> 8) & 0xFF
    beats = control & 0xFF
    if len(words) != 3 + 2 * beats:
        return (status, source, tid, beats, [], STATUS_PROTOCOL)
    data = [join_words(words[2 + 2 * index], words[3 + 2 * index])
            for index in range(beats)]
    return (status, source, tid, beats, data, STATUS_OK)


# ---------------------------------------------------------------------------
# the host


class _LinkPort:
    """One physical link: the pair of word streams towards one target."""

    def __init__(self, tx, rx):
        self.tx = tx
        self.rx = rx


def _as_link_port(entry):
    if hasattr(entry, "tx") and hasattr(entry, "rx"):
        return entry
    tx, rx = entry
    return _LinkPort(tx, rx)


class ChipLinkHost(Module):
    """CPU-facing end: a Wishbone slave that routes packets to N link ports.

    ``links`` is a list of ``(tx, rx)`` word-stream pairs, one per target, and
    ``regions`` is a list of ``(base, size)`` byte windows in the same order:
    port ``i`` serves region ``i``.  ``bus`` is a Wishbone slave.  An address
    outside every window is refused immediately with a bus error, so a mistake
    in the system memory map shows up as a fault instead of a hang.  Each port
    is trained on its own, so one absent die does not take the others down.
    """

    (IDLE, T_SEND0, T_ACK0, T_ACK1,
     W0, W1, A_HI, A_LO, D_HI, D_LO, CRC, WAIT,
     R_H0, R_H1, R_DHI, R_DLO, R_CRC) = range(17)

    def __init__(self, links, regions, bus=None, targets=None,
                 timeout_cycles=1024, train_interval=TRAIN_INTERVAL,
                 name="chiplink_host"):
        # a class body is not an enclosing scope, so the state names need a
        # local binding as well as the class attributes
        (IDLE, T_SEND0, T_ACK0, T_ACK1,
         W0, W1, A_HI, A_LO, D_HI, D_LO, CRC, WAIT,
         R_H0, R_H1, R_DHI, R_DLO, R_CRC) = range(17)
        self.links = [_as_link_port(entry) for entry in links]
        self.port_count = len(self.links)
        if self.port_count == 0:
            raise ValueError(f"{name}: no links")
        # a region is (base, size) or (base, size, port); without a port the
        # order of the windows follows the order of the links, which is what a
        # one-window-per-die system wants.  A chipset reachable at both a memory
        # and a CSR window needs the explicit form.
        self.regions = []
        for index, entry in enumerate(regions):
            if len(entry) == 2:
                base, size = entry
                region_port = index
            elif len(entry) == 3:
                base, size, region_port = entry
            else:
                raise ValueError(f"{name}: region {entry!r} is neither "
                                 f"(base, size) nor (base, size, port)")
            if region_port >= self.port_count:
                raise ValueError(f"{name}: window at {base:#x} names port "
                                 f"{region_port} of {self.port_count}")
            if size < 4 or size & (size - 1):
                raise ValueError(f"{name}: window at {base:#x} is not a power "
                                 f"of two of at least four bytes")
            self.regions.append((base, size, region_port))
        self.targets = None if targets is None else list(targets)
        if self.targets is not None and len(self.targets) != self.port_count:
            raise ValueError(f"{name}: {self.port_count} links but "
                             f"{len(self.targets)} target ids")
        self.timeout_cycles = timeout_cycles
        self.train_interval = train_interval

        self.bus = bus if bus is not None else wishbone.Interface(
            data_width=32, adr_width=30)
        self.link_up = Signal(self.port_count, name=name + "_link_up")
        self.status = Signal(4, name=name + "_status")
        self.timeouts = Signal(32, name=name + "_timeouts")
        self.crc_errors = Signal(32, name=name + "_crc_errors")
        self.protocol_errors = Signal(32, name=name + "_protocol_errors")
        self.unmapped = Signal(32, name=name + "_unmapped")
        self.transactions = Signal(32, name=name + "_transactions")
        self.name = name

        port_width = max(self.port_count, 2)
        state = Signal(5, name=name + "_state")
        port = Signal(max=port_width, name=name + "_port")
        train_port = Signal(max=port_width, name=name + "_train_port")
        address = Signal(32, name=name + "_address")
        write_data = Signal(32, name=name + "_write_data")
        byte_enable = Signal(4, name=name + "_byte_enable")
        read_data = Signal(32, name=name + "_read_data")
        is_write = Signal(name=name + "_is_write")
        training = Signal(name=name + "_training")
        ack_ok = Signal(name=name + "_ack_ok")
        tx_crc = Signal(16, name=name + "_tx_crc")
        rx_crc = Signal(16, name=name + "_rx_crc")
        wait_count = Signal(32, name=name + "_wait_count")
        train_count = Signal(32, name=name + "_train_count")
        peer_status = Signal(4, name=name + "_peer_status")
        peer_source = Signal(8, name=name + "_peer_source")
        peer_beats = Signal(8, name=name + "_peer_beats")   # reserved: bursts
        armed = Signal(name=name + "_armed")

        # observable state, for bring-up and the testbench
        self.state = state
        self.port_active = port
        self.train_port_active = train_port
        self.train_count = train_count
        self.armed = armed

        def set_link_up(value):
            return Case(train_port,
                        {index: self.link_up[index].eq(value)
                         for index in range(self.port_count)})

        def next_train_port():
            if self.port_count == 1:
                return [train_port.eq(0), training.eq(0),
                        state.eq(self.IDLE), train_count.eq(0)]
            return [If(train_port == self.port_count - 1,
                       train_port.eq(0), training.eq(0),
                       state.eq(self.IDLE), train_count.eq(0),
                       ).Else(train_port.eq(train_port + 1),
                              port.eq(train_port + 1),
                              wait_count.eq(0),
                              state.eq(self.T_SEND0))]

        # ---- port muxing --------------------------------------------------
        tx_valid = Signal()
        tx_data = Signal(LINK_DATA_WIDTH)
        tx_ready = Signal()
        rx_valid = Signal()
        rx_data = Signal(LINK_DATA_WIDTH)
        rx_ready = Signal()
        for link in self.links:
            self.comb += [link.tx.valid.eq(0), link.tx.data.eq(0),
                          link.rx.ready.eq(0)]
        self.comb += [tx_ready.eq(0), rx_valid.eq(0), rx_data.eq(0)]
        port_cases = {}
        for index, link in enumerate(self.links):
            port_cases[index] = [
                link.tx.valid.eq(tx_valid),
                link.tx.data.eq(tx_data),
                tx_ready.eq(link.tx.ready),
                rx_valid.eq(link.rx.valid),
                rx_data.eq(link.rx.data),
                link.rx.ready.eq(rx_ready),
            ]
        self.comb += Case(port, port_cases)

        # ---- address decode ----------------------------------------------
        decoded_port = Signal(max=port_width, name=name + "_decoded_port")
        decoded = Signal(name=name + "_decoded")
        decoded_up = Signal(name=name + "_decoded_up")
        next_address = Signal(32, name=name + "_next_address")
        self.comb += next_address.eq(self.bus.adr << 2)
        self.comb += [decoded.eq(0), decoded_port.eq(0)]
        for base, size, region_port in self.regions:
            mask = 0xFFFF_FFFF & ~(size - 1)      # windows are a power of two
            self.comb += If((next_address & mask) == base,
                            decoded.eq(1), decoded_port.eq(region_port))
        # a Signal cannot be indexed by a value, so the per-port trained bits
        # are read out with a Case
        self.comb += Case(decoded_port,
                          {index: decoded_up.eq(self.link_up[index])
                           for index in range(self.port_count)})

        # the header carries the die id, so the software memory map and the
        # routing table describe the same thing
        port_target = Signal(8, name=name + "_port_target")
        if self.targets is None:
            self.comb += Case(port, {index: port_target.eq(index)
                                     for index in range(self.port_count)})
        else:
            self.comb += Case(port, {index: port_target.eq(self.targets[index])
                                     for index in range(self.port_count)})

        # ---- transmit -----------------------------------------------------
        send_states = (T_SEND0, W0, W1, A_HI, A_LO, D_HI, D_LO, CRC)
        self.comb += [
            tx_valid.eq(reduce(or_, [state == s for s in send_states])),
            tx_data.eq(tx_crc),          # the CRC word slot, and the default
            If(state == T_SEND0, tx_data.eq(hello_word())),
            If(state == W0,
               tx_data.eq(request_header(Mux(is_write, OP_WRITE, OP_READ),
                                         port_target, byte_enable))),
            If(state == W1, tx_data.eq(request_control(0, 1))),
            If(state == A_HI, tx_data.eq(address[16:32])),
            If(state == A_LO, tx_data.eq(address[0:16])),
            If(state == D_HI, tx_data.eq(write_data[16:32])),
            If(state == D_LO, tx_data.eq(write_data[0:16])),
        ]
        advance = Signal()
        self.comb += advance.eq(tx_valid & tx_ready)

        receive_states = (T_ACK0, T_ACK1, R_H0, R_H1, R_DHI, R_DLO, R_CRC)
        self.comb += rx_ready.eq(reduce(or_, [state == s for s in receive_states]))
        receive = Signal()
        self.comb += receive.eq(rx_valid & rx_ready)

        self.sync += [
            If(advance & reduce(or_, [state == s for s in (W0, W1, A_HI, A_LO,
                                                           D_HI, D_LO)]),
               tx_crc.eq(crc16_word(tx_crc, tx_data))),
            If(receive & reduce(or_, [state == s for s in (R_H0, R_H1,
                                                           R_DHI, R_DLO)]),
               rx_crc.eq(crc16_word(rx_crc, rx_data))),
        ]

        # a response must come from the die this port is wired to; the
        # routing can be left open (a switch, or a single-target system)
        source_ok = Signal(name=name + "_source_ok")
        if self.targets is None:
            self.comb += source_ok.eq(1)
        else:
            expected_source = Signal(8, name=name + "_expected_source")
            self.comb += Case(port, {index: expected_source.eq(self.targets[index])
                                     for index in range(self.port_count)})
            self.comb += source_ok.eq(peer_source == expected_source)

        # the bus answers with pulses; dat_r is held for the read that asked
        self.comb += self.bus.dat_r.eq(read_data)

        def fail(status):
            return [self.bus.err.eq(1), self.status.eq(status),
                    state.eq(self.IDLE), wait_count.eq(0),
                    train_count.eq(0), armed.eq(0)]

        def succeed():
            return [self.bus.ack.eq(1), self.status.eq(STATUS_OK),
                    state.eq(self.IDLE), wait_count.eq(0), train_count.eq(0),
                    armed.eq(0),
                    self.transactions.eq(self.transactions + 1)]

        self.sync += [
            self.bus.ack.eq(0),
            self.bus.err.eq(0),
            # one transfer per cyc/stb assertion: a refused cycle is
            # reported once (re-reporting would inflate the counters) and
            # a completed one is not repeated
            If(~(self.bus.cyc & self.bus.stb), armed.eq(1)),
            If(state == self.IDLE,
               If(train_count == self.train_interval,
                  train_count.eq(0),
                  train_port.eq(0),
                  port.eq(0),
                  training.eq(1),
                  wait_count.eq(0),
                  state.eq(self.T_SEND0),
                  ).Elif(armed & self.bus.cyc & self.bus.stb,
                         If(~decoded,
                            # a memory map mistake must fault, not hang
                            fail(STATUS_PROTOCOL),
                            self.unmapped.eq(self.unmapped + 1),
                            ).Elif(~decoded_up,
                                   # never trained: the die is absent or dead
                                   fail(STATUS_TIMEOUT),
                                   self.timeouts.eq(self.timeouts + 1),
                                   ).Else(
                                   port.eq(decoded_port),
                                   address.eq(next_address),
                                   write_data.eq(self.bus.dat_w),
                                   byte_enable.eq(Mux(self.bus.we, self.bus.sel,
                                                      Constant(0xF, 4))),
                                   is_write.eq(self.bus.we),
                                   tx_crc.eq(0xFFFF),
                                   state.eq(self.W0),
                                   ),
                         ).Else(
                         train_count.eq(train_count + 1),
                         ),
               ).Elif(state == self.T_SEND0,
                      If(advance, state.eq(self.T_ACK0),
                         wait_count.eq(0)),
                      ).Elif(state == self.T_ACK0,
                                    If(receive,
                                       ack_ok.eq(rx_data[12:16] == OP_HELLO_ACK),
                                       state.eq(self.T_ACK1),
                                       ).Elif(wait_count == self.timeout_cycles,
                                              set_link_up(0),
                                              *next_train_port()),
                                    ).Elif(state == self.T_ACK1,
                                           wait_count.eq(0),
                                           If(receive,
                                              If(ack_ok,
                                                 set_link_up(1),
                                                 ).Else(
                                                 set_link_up(0),
                                              ),
                                              *next_train_port()),
                                           ).Elif(state == self.W0,
                                                  If(advance, state.eq(self.W1)),
                                                  ).Elif(state == self.W1,
                                                         If(advance,
                                                            state.eq(self.A_HI)),
                                                         ).Elif(state == self.A_HI,
                                                                If(advance,
                                                                   state.eq(self.A_LO)),
                                                                ).Elif(state == self.A_LO,
                                                                       If(advance,
                                                                          If(is_write,
                                                                             state.eq(self.D_HI),
                                                                             ).Else(
                                                                             state.eq(self.CRC)),
                                                                          ),
                                                                       ).Elif(state == self.D_HI,
                                                                              If(advance,
                                                                                 state.eq(self.D_LO)),
                                                                              ).Elif(state == self.D_LO,
                                                                                     If(advance,
                                                                                        state.eq(self.CRC)),
                                                                                     ).Elif(state == self.CRC,
                                                                                            If(advance,
                                                                                               state.eq(self.WAIT),
                                                                                               wait_count.eq(0)),
                                                                                            ).Elif(state == self.WAIT,
                                                                                                   If(rx_valid,
                                                                                                      state.eq(self.R_H0),
                                                                                                      rx_crc.eq(0xFFFF),
                                                                                                      ).Elif(wait_count == self.timeout_cycles,
                                                                                                             # unknown, not "nothing happened"
                                                                                                             fail(STATUS_TIMEOUT),
                                                                                                             self.timeouts.eq(self.timeouts + 1),
                                                                                                             ).Else(
                                                                                                             wait_count.eq(wait_count + 1),
                                                                                                             ),
                                                                                                   ).Elif(state == self.R_H0,
                                                                                                          If(receive,
                                                                                                             peer_status.eq(rx_data[12:16]),
                                                                                                             peer_source.eq(rx_data[4:12]),
                                                                                                             state.eq(self.R_H1)),
                                                                                                          ).Elif(state == self.R_H1,
                                                                                                                 If(receive,
                                                                                                                    peer_beats.eq(rx_data[0:8]),
                                                                                                                    If(is_write,
                                                                                                                       state.eq(self.R_CRC),
                                                                                                                       ).Else(
                                                                                                                       state.eq(self.R_DHI)),
                                                                                                                    ),
                                                                                                                 ).Elif(state == self.R_DHI,
                                                                                                                        If(receive,
                                                                                                                           read_data[16:32].eq(rx_data),
                                                                                                                           state.eq(self.R_DLO)),
                                                                                                                        ).Elif(state == self.R_DLO,
                                                                                                                               If(receive,
                                                                                                                                  read_data[0:16].eq(rx_data),
                                                                                                                                  state.eq(self.R_CRC)),
                                                                                                                               ).Elif(state == self.R_CRC,
                                                                                                                                      If(receive,
                                                                                                                                         If(rx_crc != rx_data,
                                                                                                                                            fail(STATUS_CRC),
                                                                                                                                            self.crc_errors.eq(self.crc_errors + 1),
                                                                                                                                            ).Elif(peer_status != STATUS_OK,
                                                                                                                                                   # the peer answered, and said no
                                                                                                                                                   fail(peer_status),
                                                                                                                                                   self.protocol_errors.eq(self.protocol_errors + 1),
                                                                                                                                                   ).Elif(~source_ok,
                                                                                                                                                          fail(STATUS_PROTOCOL),
                                                                                                                                                          self.protocol_errors.eq(self.protocol_errors + 1),
                                                                                                                                                          ).Else(
                                                                                                                                                          succeed(),
                                                                                                                                                          ),
                                                                                                                                         ),
                                                                                                                                      ),
            ]

    def port_index(self, address):
        """Port serving ``address``, mirroring the hardware decode."""

        for base, size, region_port in self.regions:
            if (address & (0xFFFF_FFFF & ~(size - 1))) == base:
                return region_port
        return None

    def window(self, address=None, port=None):
        """The region for a port, or for an address (system contract helper)."""

        for base, size, region_port in self.regions:
            if address is not None and (address & (0xFFFF_FFFF & ~(size - 1))) == base:
                return (base, size, region_port)
            if port is not None and region_port == port:
                return (base, size, region_port)
        return None


# ---------------------------------------------------------------------------
# the target


class ChipLinkTarget(Module):
    """Chipset-facing end: parses packets for one target id and drives its bus.

    ``bus`` is a Wishbone master into the remote SoC interconnect.  A packet
    addressed to another target is consumed word by word and answered with
    nothing, so a shared physical link cannot produce two replies for one
    request.  A packet with a bad CRC is refused with no bus access at all: the
    CRC is checked before the transaction is executed, never after.
    """

    (IDLE, RX_W1, RX_A_HI, RX_A_LO, RX_DATA_HI, RX_DATA_LO, RX_CRC, EXEC,
     RESP_H0, RESP_H1, RESP_DHI, RESP_DLO, RESP_CRC,
     T_ACK0, T_ACK1) = range(15)

    def __init__(self, tx, rx, bus=None, target_id=0, address_width=32,
                 name="chiplink_target"):
        (IDLE, RX_W1, RX_A_HI, RX_A_LO, RX_DATA_HI, RX_DATA_LO, RX_CRC, EXEC,
         RESP_H0, RESP_H1, RESP_DHI, RESP_DLO, RESP_CRC,
         T_ACK0, T_ACK1) = range(15)
        self.tx = tx
        self.rx = rx
        self.target_id = target_id
        self.bus = bus if bus is not None else wishbone.Interface(
            data_width=32, adr_width=(address_width - 2))
        self.link_up = Signal(name=name + "_link_up")
        self.transactions = Signal(32, name=name + "_transactions")
        self.dropped = Signal(32, name=name + "_dropped")
        self.crc_errors = Signal(32, name=name + "_crc_errors")
        self.protocol_errors = Signal(32, name=name + "_protocol_errors")
        self.error_responses = Signal(32, name=name + "_error_responses")
        self.name = name

        state = Signal(4, name=name + "_state")
        opcode = Signal(4, name=name + "_opcode")
        byte_enable = Signal(4, name=name + "_byte_enable")
        beats = Signal(8, name=name + "_beats")            # reserved: bursts
        address = Signal(32, name=name + "_address")
        write_data = Signal(32, name=name + "_write_data")
        read_data = Signal(32, name=name + "_read_data")
        drop = Signal(name=name + "_drop")
        rx_crc = Signal(16, name=name + "_rx_crc")
        tx_crc = Signal(16, name=name + "_tx_crc")
        response_status = Signal(4, name=name + "_response_status")

        # observable state, for bring-up and the testbench
        self.state = state

        # ---- receive ------------------------------------------------------
        receive_states = (IDLE, RX_W1, RX_A_HI, RX_A_LO, RX_DATA_HI,
                          RX_DATA_LO, RX_CRC)
        self.comb += rx.ready.eq(reduce(or_, [state == s for s in receive_states]))
        receive = Signal()
        self.comb += receive.eq(rx.valid & rx.ready)
        self.sync += [
            If(receive & (state != IDLE) & (state != RX_CRC),
               rx_crc.eq(crc16_word(rx_crc, rx.data))),
            If(receive & (state == IDLE),
               rx_crc.eq(crc16_word(0xFFFF, rx.data)),
               ),
        ]

        # ---- transmit -----------------------------------------------------
        send_states = (T_ACK0, T_ACK1, RESP_H0, RESP_H1, RESP_DHI, RESP_DLO,
                       RESP_CRC)
        self.comb += [
            tx.valid.eq(reduce(or_, [state == s for s in send_states])),
            tx.data.eq(tx_crc),
            If(state == T_ACK0, tx.data.eq(hello_ack_word(target_id))),
            If(state == T_ACK1, tx.data.eq(PROTOCOL_VERSION)),
            If(state == RESP_H0,
               tx.data.eq(response_header(response_status, target_id))),
            If(state == RESP_H1,
               tx.data.eq(response_control(0, Mux(opcode == OP_READ, 1, 0)))),
            If(state == RESP_DHI, tx.data.eq(read_data[16:32])),
            If(state == RESP_DLO, tx.data.eq(read_data[0:16])),
        ]
        advance = Signal()
        self.comb += advance.eq(tx.valid & tx.ready)
        self.sync += [
            If(advance & reduce(or_, [state == s for s in (RESP_H0, RESP_H1,
                                                           RESP_DHI, RESP_DLO)]),
               tx_crc.eq(crc16_word(tx_crc, tx.data))),
        ]

        # ---- bus master ---------------------------------------------------
        self.comb += [
            self.bus.adr.eq(address[2:32]),
            self.bus.we.eq(opcode == OP_WRITE),
            self.bus.sel.eq(Mux(opcode == OP_WRITE, byte_enable,
                                Constant(0xF, 4))),
            self.bus.dat_w.eq(write_data),
            self.bus.cyc.eq(state == self.EXEC),
            self.bus.stb.eq(state == self.EXEC),
        ]

        def start_response(status):
            return [response_status.eq(status), tx_crc.eq(0xFFFF),
                    state.eq(self.RESP_H0)]

        self.sync += [
            If(state == self.IDLE,
               If(receive,
                  opcode.eq(rx.data[12:16]),
                  byte_enable.eq(rx.data[0:4]),
                  If(rx.data[12:16] == OP_HELLO,
                     # keepalive: answer it, or stay quiet if it is for a
                     # different die on a shared link
                     If((rx.data[4:12] == target_id) |
                        (rx.data[4:12] == TARGET_BROADCAST),
                        drop.eq(0),
                        self.link_up.eq(1),
                        state.eq(self.T_ACK0),
                        ).Else(drop.eq(1),
                               state.eq(self.RX_W1),
                               ),
                     ).Elif(rx.data[4:12] != target_id,
                            # somebody else's packet: consume it, answer nothing
                            drop.eq(1),
                            state.eq(self.RX_W1),
                            ).Elif((rx.data[12:16] == OP_READ) |
                                   (rx.data[12:16] == OP_WRITE),
                                   drop.eq(0),
                                   state.eq(self.RX_W1),
                                   ).Else(
                                   # unknown opcode: consume the shortest
                                   # request shape and let the CRC decide
                                   drop.eq(1),
                                   self.protocol_errors.eq(
                                       self.protocol_errors + 1),
                                   state.eq(self.RX_W1),
                                   ),
                  ),
               ).Elif(state == self.RX_W1,
                      If(receive,
                         beats.eq(rx.data[0:8]),
                         state.eq(self.RX_A_HI),
                         ),
                      ).Elif(state == self.RX_A_HI,
                             If(receive,
                                address[16:32].eq(rx.data),
                                state.eq(self.RX_A_LO),
                                ),
                             ).Elif(state == self.RX_A_LO,
                                    If(receive,
                                       address[0:16].eq(rx.data),
                                       If(opcode == OP_WRITE,
                                          state.eq(self.RX_DATA_HI),
                                          ).Else(
                                          state.eq(self.RX_CRC)),
                                       ),
                                    ).Elif(state == self.RX_DATA_HI,
                                           If(receive,
                                              write_data[16:32].eq(rx.data),
                                              state.eq(self.RX_DATA_LO),
                                              ),
                                           ).Elif(state == self.RX_DATA_LO,
                                                  If(receive,
                                                     write_data[0:16].eq(rx.data),
                                                     state.eq(self.RX_CRC),
                                                     ),
                                                  ).Elif(state == self.RX_CRC,
                                                         If(receive,
                                                            If(rx_crc != rx.data,
                                                               # refuse before touching the bus
                                                               self.crc_errors.eq(
                                                                   self.crc_errors + 1),
                                                               state.eq(self.IDLE),
                                                               ).Elif(drop,
                                                                      self.dropped.eq(
                                                                          self.dropped + 1),
                                                                      state.eq(self.IDLE),
                                                                      ).Else(
                                                                      state.eq(self.EXEC),
                                                                      ),
                                                            ),
                                                         ).Elif(state == self.EXEC,
                                                                # one Wishbone cycle: ack and err
                                                                # both terminate it
                                                                If(self.bus.ack,
                                                                   read_data.eq(self.bus.dat_r),
                                                                   *start_response(STATUS_OK),
                                                                   ).Elif(self.bus.err,
                                                                          self.error_responses.eq(
                                                                              self.error_responses + 1),
                                                                          *start_response(
                                                                              STATUS_BUS_ERROR),
                                                                          ),
                                                                ).Elif(state == self.RESP_H0,
                                                                       If(advance,
                                                                          state.eq(self.RESP_H1)),
                                                                       ).Elif(state == self.RESP_H1,
                                                                              If(advance,
                                                                                 If(opcode == OP_READ,
                                                                                    state.eq(self.RESP_DHI),
                                                                                    ).Else(
                                                                                    state.eq(self.RESP_CRC)),
                                                                                 ),
                                                                              ).Elif(state == self.RESP_DHI,
                                                                                     If(advance,
                                                                                        state.eq(self.RESP_DLO)),
                                                                                     ).Elif(state == self.RESP_DLO,
                                                                                            If(advance,
                                                                                               state.eq(self.RESP_CRC)),
                                                                                            ).Elif(state == self.RESP_CRC,
                                                                                                   If(advance,
                                                                                                      self.transactions.eq(
                                                                                                          self.transactions + 1),
                                                                                                      state.eq(self.IDLE),
                                                                                                      ),
                                                                                                   ).Elif(state == self.T_ACK0,
                                                                                                          If(advance,
                                                                                                             state.eq(self.T_ACK1)),
                                                                                                          ).Elif(state == self.T_ACK1,
                                                                                                                 If(advance,
                                                                                                                    state.eq(self.IDLE)),
                                                                                                                 ),
            ]
