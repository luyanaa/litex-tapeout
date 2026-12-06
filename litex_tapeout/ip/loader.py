"""Hardware SRAM loader: a CPU-less Wishbone writer for boot/loader use.

IHP SG13G2 ships no ROM macro (see the README), so a design that boots from
external SPI flash (LiteSPI XIP) still needs a way to get an image into the
on-chip SRAM before the CPU is released, and a way to inspect SRAM while the
CPU is held in reset.  ``WishboneStreamLoader`` does exactly that in RTL:

* it is a Wishbone classic *master* that issues single word transactions,
* its command source is a byte stream, so any byte-oriented port can drive it
  (a LiteX UART ``phy.source``/``phy.sink`` pair, a ``UARTBone``-style bridge,
  or the ``SPISlaveByteStream`` front-end below for a pin-level SPI loader),
* it needs no CPU, no firmware and no host-side ``litex_server``.

Frame format (all multi-byte fields little endian)::

    host -> loader   0xA5 | cmd | adr[3:0] | data[3:0]      (10 bytes)
    loader -> host   0x5A | status | [data[3:0]]           (2 or 6 bytes)

``cmd`` is ``CMD_WRITE`` (0x01) or ``CMD_READ`` (0x02); ``adr`` is a **word**
address, i.e. it is driven on ``bus.adr`` unchanged, matching a LiteX
``wishbone.Interface(addressing="word")`` slave such as
:class:`litex_tapeout.ip.ihp_sram.WishboneSRAM`.

The frame carries four address bytes, but a LiteX 32-bit byte address space is a
30-bit *word* address, so the top two bits of the fourth byte must be zero.  All
four bytes are loaded (a 24-bit load would silently wrap a real SRAM base such as
``0x10000000`` byte = ``0x04000000`` word back onto address 0), and a frame whose
padding bits are set, or whose word address exceeds ``adr_limit``, is answered
with ``STATUS_ERR`` and **no** bus transaction instead of being truncated.  ``data`` is ignored for a
read.  ``status`` is ``STATUS_ACK`` (0x06) or ``STATUS_ERR`` (0x15, e.g. a
write into a read-only region); a read returns its data after the status byte.

Protocol robustness:

* a byte other than 0xA5 while idle is discarded, so the loader resynchronises
  after a truncated frame or line noise,
* an unknown command byte returns the FSM to idle without touching the bus,
* reply bytes go through a small FIFO (``REPLY_FIFO_DEPTH``), so a host may
  pipeline up to that many frames without reading; beyond it the loader
  backpressures the byte stream instead of dropping an ACK,
* ``rst`` clears the FSM and drops CYC/STB, so a reset in the middle of a frame
  cannot leave a transaction pending on the bus.
"""

from migen import Case, Cat, Constant, If, Mux, Module, Signal

from litex.soc.interconnect import stream

#: Number of reply *bytes* buffered, i.e. two buffered replies per two-byte
#: frame reply (a read reply is six bytes).  Four bytes is enough for a host to
#: pipeline two write frames; deeper pipelining stalls the input stream, which
#: is the correct backpressure behaviour and never loses a byte.
REPLY_FIFO_DEPTH = 8

FRAME_SYNC = 0xA5
CMD_WRITE = 0x01
CMD_READ = 0x02

STATUS_SYNC = 0x5A
STATUS_ACK = 0x06
STATUS_ERR = 0x15

# FSM states.
_IDLE, _CMD, _ADR, _DAT, _WB, _REPLY = range(6)


class WishboneStreamLoader(Module):
    """Framed byte stream to Wishbone classic master.

    Parameters
    ----------
    bus : wishbone.Interface
        Word-addressed Wishbone bus to drive (``bus.adr`` is a word address;
        only its low bits are used, wider frame address bytes are ignored).
    rst : Signal, optional
        Active-high reset, synchronous to ``sys``.
    flush : Signal, optional
        Active-high frame abort.  Left out, the loader creates ``self.flush``
        with no driver, so tie it to 0 at the transport if unused.  Pulse it at the start of a new transport
        window (for SPI, on chip-select assert) so that a master that aborted a
        frame mid-way cannot leave the loader waiting for the rest of it.  An
        in-flight Wishbone transaction is cancelled by dropping CYC/STB, which
        is what ``WishboneSRAM`` also expects (the SRAM is not written).
    """

    def __init__(self, bus, rst=None, flush=None, adr_limit=None,
                 adr_base=None):
        self.bus = bus
        # Frame abort input: created here so callers can always drive it, even
        # if the transport needs no abort (tie it to 0).
        self.flush = flush = Signal() if flush is None else flush
        #: Highest word address the loader may touch.  Driving this from the SoC
        #: (e.g. the SRAM aperture, or 0 while the CPU owns the bus) is the
        #: access-control point; a lower value than the bus width rejects a frame
        #: with STATUS_ERR instead of performing it.
        # The window is inclusive.  The lower bound is what keeps a loader
        # on the SRAM aperture when the SoC bus decoder would otherwise route
        # a frame to ROM/CSR; the upper bound alone is not access control.
        self.adr_base = adr_base_value = Signal(len(bus.adr))
        self.adr_limit = adr_limit_value = Signal(len(bus.adr))
        # A reset value alone is not a driver on an ASIC netlist: the
        # platform emits no register initialisers.  Drive the integer bounds
        # as constants, and leave a Signal bound to the owner that wants to
        # move it at run time.
        if not isinstance(adr_base, Signal):
            self.comb += self.adr_base.eq(0 if adr_base is None else adr_base)
        else:
            self.comb += self.adr_base.eq(adr_base)
        if not isinstance(adr_limit, Signal):
            self.comb += self.adr_limit.eq(
                (2 ** len(bus.adr) - 1) if adr_limit is None else adr_limit)
        else:
            self.comb += self.adr_limit.eq(adr_limit)
        #: High while a frame is being executed, so the SoC can hold the CPU and
        #: keep other masters off the bus.
        self.loader_active = Signal()
        self.source = stream.Endpoint([("data", 8)])  # host -> loader
        self.sink = stream.Endpoint([("data", 8)])    # loader -> host

        # Reply FIFO: without it an ACK produced while the host is not sampling
        # would be silently dropped (out_ready high but no reader), which makes
        # pipelined frames unsafe.
        self.submodules.reply_fifo = stream.SyncFIFO([("data", 8)], REPLY_FIFO_DEPTH)

        self.state = state = Signal(3, reset=_IDLE)
        cmd = Signal(8)
        cnt = Signal(3)
        adr = Signal(len(bus.adr))
        wdata = Signal(len(bus.dat_w))
        rdata = Signal(len(bus.dat_r))
        status = Signal(8, reset=STATUS_ACK)
        err_frame = Signal()
        self.ridx = ridx = Signal(3)
        cyc = Signal()
        stb = Signal()
        we = Signal()

        # Wishbone master outputs.
        self.comb += [
            bus.cyc.eq(cyc),
            bus.stb.eq(stb),
            bus.we.eq(we),
            bus.adr.eq(adr),
            bus.dat_w.eq(wdata),
            bus.sel.eq(2 ** len(bus.sel) - 1),  # full word write
        ]
        # ``cti``/``bte`` are optional Wishbone signals this master never uses:
        # every transfer is a single classic cycle.  Nothing else drives them,
        # so the bus interconnect would read an undriven net -- tie them to
        # CTI_CLASSIC / no-burst explicitly.
        for name in ("cti", "bte"):
            signal = getattr(bus, name, None)
            if signal is not None:
                self.comb += signal.eq(Constant(0, len(signal)))

        # Only the framing states consume bytes.
        self.comb += [
            self.source.ready.eq((state == _IDLE) | (state == _CMD) |
                                 (state == _ADR) | (state == _DAT)),
            self.reply_fifo.sink.valid.eq(state == _REPLY),
            self.sink.valid.eq(self.reply_fifo.source.valid),
            self.sink.data.eq(self.reply_fifo.source.data),
            self.reply_fifo.source.ready.eq(self.sink.ready),
        ]
        # The reply stream is a byte stream, not a packet stream, and the FIFO
        # must back-pressure rather than drop a reply when it is full.  Both
        # facts have to be stated as drivers: ``stream.Endpoint`` leaves
        # ``first``/``last`` undriven when the producer does not use them, and
        # the FIFO's ``replace`` input has no default.
        self.comb += [
            self.reply_fifo.sink.first.eq(0),
            self.reply_fifo.sink.last.eq(0),
            self.reply_fifo.fifo.replace.eq(0),
        ]

        # Reply byte: sync, status, then the four read data bytes.
        reply_byte = Signal(8)
        self.comb += [
            Case(ridx, {
                0: reply_byte.eq(STATUS_SYNC),
                1: reply_byte.eq(status),
                2: reply_byte.eq(rdata[0:8]),
                3: reply_byte.eq(rdata[8:16]),
                4: reply_byte.eq(rdata[16:24]),
                5: reply_byte.eq(rdata[24:32]),
            }),
            self.reply_fifo.sink.data.eq(reply_byte),
        ]

        last = Mux(err_frame, 1, Mux(cmd == CMD_READ, 5, 1))
        adr_bytes = (len(adr) + 7) // 8
        pad_bits = adr_bytes * 8 - len(adr)

        body = []
        body.append(Case(state, {
            _IDLE: [
                If(self.source.valid & self.source.ready,
                    If(self.source.data == FRAME_SYNC, state.eq(_CMD)),
                ),
            ],
            _CMD: [
                If(self.source.valid & self.source.ready,
                    If((self.source.data == CMD_WRITE) |
                       (self.source.data == CMD_READ),
                        cmd.eq(self.source.data),
                        cnt.eq(0),
                        state.eq(_ADR),
                    ).Else(
                        state.eq(_IDLE),
                    ),
                ),
            ],
            _ADR: [
                If(self.source.valid & self.source.ready,
                    Case(cnt, {
                        # One byte per cycle for the whole address, including the
                        # short last byte: a 30-bit word address needs four frame
                        # bytes and the top two bits of the fourth belong to the
                        # bus width, not to the address.
                        **{i: adr[8 * i:8 * i + min(8, len(adr) - 8 * i)].eq(
                            self.source.data[0:min(8, len(adr) - 8 * i)])
                           for i in range(adr_bytes)},
                        "default": [adr.eq(adr)],
                    }),
                    # A truncated address is a wrong transaction, not a wrapped
                    # one: latch the error and let the frame finish (the data
                    # bytes still have to be consumed to keep the stream in sync).
                    If((cnt == adr_bytes - 1) & (pad_bits > 0) &
                       (self.source.data[8 - pad_bits:8] != 0),
                        err_frame.eq(1),
                    ),
                    If(cnt == adr_bytes - 1,
                        cnt.eq(0),
                        state.eq(_DAT),
                    ).Else(
                        cnt.eq(cnt + 1),
                    ),
                ),
            ],
            _DAT: [
                If(self.source.valid & self.source.ready,
                    Case(cnt, {
                        i: wdata[8 * i:8 * (i + 1)].eq(self.source.data)
                        for i in range(4)
                    }),
                    If(cnt == 3,
                        cnt.eq(0),
                        If(err_frame | (adr < adr_base_value)
                           | (adr > adr_limit_value),
                            # Refuse before touching the bus: an out-of-window or
                            # truncated address must not become a transaction.
                            err_frame.eq(1),
                            status.eq(STATUS_ERR),
                            ridx.eq(0),
                            state.eq(_REPLY),
                        ).Else(
                            we.eq(cmd == CMD_WRITE),
                            cyc.eq(1),
                            stb.eq(1),
                            state.eq(_WB),
                        ),
                    ).Else(
                        cnt.eq(cnt + 1),
                    ),
                ),
            ],
            _WB: [
                If(bus.ack | bus.err,
                    cyc.eq(0),
                    stb.eq(0),
                    we.eq(0),
                    If(bus.ack,
                        rdata.eq(bus.dat_r),
                        status.eq(STATUS_ACK),
                    ).Else(
                        status.eq(STATUS_ERR),
                    ),
                    ridx.eq(0),
                    state.eq(_REPLY),
                ),
            ],
            _REPLY: [
                If(self.reply_fifo.sink.valid & self.reply_fifo.sink.ready,
                    If(ridx == last,
                        ridx.eq(0),
                        state.eq(_IDLE),
                    ).Else(
                        ridx.eq(ridx + 1),
                    ),
                ),
            ],
        }))
        # Migen gives later statements priority: the abort and reset overrides
        # come last so they win over the state transition of the Case.
        body.append(If(flush,
            state.eq(_IDLE), cyc.eq(0), stb.eq(0), we.eq(0),
            cnt.eq(0), ridx.eq(0), err_frame.eq(0)))
        if rst is not None:
            body.append(If(rst,
                state.eq(_IDLE), cyc.eq(0), stb.eq(0), we.eq(0),
                cnt.eq(0), ridx.eq(0), err_frame.eq(0)))
        self.sync += body

        # err_frame is cleared as soon as the frame that set it finishes.
        self.sync += If(state == _IDLE, err_frame.eq(0))
        self.comb += self.loader_active.eq(state != _IDLE)


class SPISlaveByteStream(Module):
    """SPI mode-0 slave that turns a byte stream into (and out of) SPI frames.

    ``source`` carries the bytes received from the master (MOSI, MSB first) and
    ``sink`` the bytes to shift back (MISO).  Chip select is active low and a
    rising edge on ``cs_n`` ends the current byte/word framing: a partially
    received byte is dropped, so a master may clock a different frame length
    per chip-select assertion.

    The SCLK edges are detected in the ``sys`` domain, so ``sys`` must be at
    least 8x the SPI clock (the same constraint as any oversampled SPI slave).
    ``miso`` is a plain output plus ``miso_oe`` so the caller can build a
    tri-state pad; ``miso_oe`` is high exactly while ``cs_n`` is low.

    A chip-select window is either a *command* window or a *reply* window: it
    is a reply window only when a ``sink`` byte is already pending when
    ``cs_n`` goes low.  This matters because a master cannot know when the
    loader finishes a Wishbone transaction; without the rule, the last falling
    SCLK edge of a command window would consume a reply byte that the master
    never clocks out.  Masters therefore send a frame in one window and clock
    the reply (``0x5A | status | data``) in the next one, which is also how a
    host can retry a reply read.
    """

    def __init__(self, sck, cs_n, mosi, miso):
        self.sck = sck
        self.cs_n = cs_n
        self.mosi = mosi
        self.miso = miso
        self.miso_oe = miso_oe = Signal()
        self.source = stream.Endpoint([("data", 8)])
        self.sink = stream.Endpoint([("data", 8)])

        # Synchronise the SPI pins into sys.
        sck_s = Signal()
        cs_s = Signal(reset=1)
        sck_r = Signal()
        cs_r = Signal(reset=1)
        self.sync += [sck_s.eq(sck), sck_r.eq(sck_s),
                      cs_s.eq(cs_n), cs_r.eq(cs_s)]
        sck_rise = Signal()
        sck_fall = Signal()
        cs_rise = Signal()
        self.cs_fall = cs_fall = Signal()
        self.comb += [
            sck_rise.eq(sck_s & ~sck_r),
            sck_fall.eq(~sck_s & sck_r),
            cs_rise.eq(cs_s & ~cs_r),
            cs_fall.eq(~cs_s & cs_r),
        ]

        # Receive path (sample on the rising SCLK edge).
        rx_shift = Signal(8)
        rx_bit = Signal(3)
        rx_hold = Signal(8)
        rx_valid = Signal()
        # Transmit path (shift out on the falling SCLK edge).
        tx_shift = Signal(8, reset=0xFF)
        tx_bit = Signal(3)
        tx_en = Signal()  # this chip-select window is a reply window

        self.comb += [
            miso.eq(tx_shift[7]),
            miso_oe.eq(~cs_s),
            self.source.valid.eq(rx_valid),
            self.source.data.eq(rx_hold),
            # A pending sink byte at chip-select assert makes this a reply
            # window: preload it so the first clocked byte is the reply (not an
            # idle 0xFF), then load the next byte at each falling byte boundary.
            self.sink.ready.eq((cs_fall & self.sink.valid) |
                               (tx_en & sck_fall & (tx_bit == 7))),
        ]
        self.sync += [
            If(cs_fall,
                rx_bit.eq(0),
                rx_shift.eq(0),
                tx_bit.eq(0),
                tx_en.eq(self.sink.valid),
                tx_shift.eq(Mux(self.sink.valid, self.sink.data, 0xFF)),
            ),
            If(cs_rise,
                rx_bit.eq(0),
                tx_bit.eq(0),
            ),
            If(sck_rise & ~cs_s,
                rx_shift.eq(Cat(self.mosi, rx_shift)[:8]),
                If(rx_bit == 7,
                    rx_bit.eq(0),
                    If(~rx_valid,
                        rx_hold.eq(Cat(self.mosi, rx_shift)[:8]),
                        rx_valid.eq(1),
                    ),
                ).Else(
                    rx_bit.eq(rx_bit + 1),
                ),
            ),
            If(self.source.valid & self.source.ready,
                rx_valid.eq(0),
            ),
            If(sck_fall & ~cs_s,
                If(tx_bit == 7,
                    tx_bit.eq(0),
                    tx_shift.eq(Mux(tx_en & self.sink.valid, self.sink.data, 0xFF)),
                ).Else(
                    tx_bit.eq(tx_bit + 1),
                    tx_shift.eq(Cat(0, tx_shift)[:8]),
                ),
            ),
        ]
