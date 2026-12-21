"""LiteChipLink: the wire format, the parsers, and a two-port engine bench.

Three layers, because they fail differently:

* the packet layer (format, CRC, parsers) is where a transport bug turns into a
  wrong memory access, so it is checked on its own against the bitwise CRC;
* the engine bench wires one host with two ports to two targets with different
  ids, each behind its own Wishbone slave, and checks the four things a
  multi-target transport has to get right: routing, isolation (the wrong target
  neither executes nor answers), refusal (CRC, timeout, unmapped address) and
  per-port link training;
* a target addressed as somebody else has to consume the packet and stay silent,
  which is what makes a shared physical link safe later.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from migen import Case, Constant, If, Module, Mux, Signal  # noqa: E402
from migen.sim import run_simulation  # noqa: E402

from litex.soc.interconnect import stream, wishbone  # noqa: E402

from litex_tapeout.ip import chiplink  # noqa: E402
from litex_tapeout.ip.chiplink import (  # noqa: E402
    ChipLinkHost, ChipLinkTarget, LINK_DATA_WIDTH, STATUS_CRC, STATUS_OK,
    STATUS_PROTOCOL, STATUS_TIMEOUT, TARGET_BROADCAST, crc16_packet,
    parse_request, parse_response, read_request_packet, request_header,
    request_control, response_packet, write_request_packet,
)


REGION_A = 0x1000_0000
REGION_B = 0x2000_0000
WINDOW = 0x1000


# ---------------------------------------------------------------------------
# packet layer


def test_the_parallel_crc_matches_the_bitwise_reference():
    def reference(words):
        crc = 0xFFFF
        for word in words:
            value = crc
            for bit in range(15, -1, -1):
                feedback = ((value >> 15) & 1) ^ ((word >> bit) & 1)
                value = (value << 1) & 0xFFFF
                if feedback:
                    value ^= 0x1021
            crc = value
        return crc

    for words in ([], [0x0000], [0xFFFF], [0x1234, 0x5678, 0x9ABC],
                  read_request_packet(REGION_A)):
        assert crc16_packet(words) == reference(words)


def test_a_write_packet_round_trips_with_its_target_and_byte_enables():
    words = write_request_packet(0x0000_2010, 0xDEADBEEF, target=2,
                                 byte_enable=0b1010, tid=0)
    opcode, target, byte_enable, tid, beats, address, payload, status = \
        parse_request(words)
    assert status == STATUS_OK
    assert (opcode, target, byte_enable, beats, address) == (
        chiplink.OP_WRITE, 2, 0b1010, 1, 0x0000_2010)
    assert payload == [0xDEADBEEF]


def test_a_read_packet_has_no_payload_and_a_bad_address_is_a_crc_error():
    words = read_request_packet(REGION_A, target=1)
    assert len(words) == 5
    _, target, _, _, beats, address, payload, status = parse_request(words)
    assert (status, target, beats, address, payload) == (
        STATUS_OK, 1, 1, REGION_A, [])
    words[2] ^= 0x00FF                     # flip part of the address
    assert parse_request(words)[-1] == STATUS_CRC


def test_a_response_echoes_its_source_and_the_transaction_id():
    words = response_packet(STATUS_OK, source=2, beats=[0xCAFEBABE], tid=0)
    status, source, tid, beats, data, code = parse_response(words)
    assert (status, source, beats, data, code) == (
        STATUS_OK, 2, 1, [0xCAFEBABE], STATUS_OK)
    words[1] ^= 0x1
    assert parse_response(words)[-1] == STATUS_CRC


def test_the_headers_are_laid_out_as_documented():
    header = request_header(chiplink.OP_WRITE, target=0x42, byte_enable=0b0110)
    assert header >> 12 == chiplink.OP_WRITE
    assert (header >> 4) & 0xFF == 0x42
    assert header & 0xF == 0b0110
    control = request_control(0x7, 1)
    assert (control >> 8) & 0xFF == 0x7 and control & 0xFF == 1
    response = chiplink.response_header(STATUS_CRC, source=0x42)
    assert response >> 12 == STATUS_CRC and (response >> 4) & 0xFF == 0x42
    assert chiplink.hello_word() >> 12 == chiplink.OP_HELLO
    assert (chiplink.hello_word() >> 4) & 0xFF == TARGET_BROADCAST
    assert chiplink.hello_ack_word(3) >> 12 == chiplink.OP_HELLO_ACK


def test_a_packet_with_the_wrong_length_is_a_protocol_error():
    words = write_request_packet(REGION_A, 0xDEADBEEF, target=1)
    short = words[:3] + [crc16_packet(words[:3])]
    assert parse_request(short)[-1] == STATUS_PROTOCOL


def test_the_protocol_contract_is_exportable():
    contract = chiplink.protocol_contract()
    assert contract["version"] == chiplink.PROTOCOL_VERSION == 2
    assert contract["word_width"] == LINK_DATA_WIDTH
    assert contract["retry_on_error"] is False
    assert set(contract["status"]) == {"ok", "bus_error", "crc", "protocol",
                                       "timeout"}


# ---------------------------------------------------------------------------
# engine bench


class _Probe(Module):
    """Four-word Wishbone slave with counters; enough to prove routing."""

    def __init__(self, bus, words=4):
        self.regs = [Signal(32, name=f"probe_reg{index}") for index in range(words)]
        self.writes = Signal(32)
        self.reads = Signal(32)
        index = bus.adr[:2]
        register_cases = {i: self.regs[i].eq(bus.dat_w) for i in range(words)}
        read_cases = {i: bus.dat_r.eq(self.regs[i]) for i in range(words)}
        self.sync += [
            bus.ack.eq(0),
            If(bus.cyc & bus.stb & ~bus.ack,
               If(bus.we,
                  self.writes.eq(self.writes + 1),
                  Case(index, register_cases),
                  ).Else(
                  self.reads.eq(self.reads + 1),
               ),
               bus.ack.eq(1),
               ),
        ]
        self.comb += Case(index, read_cases)


class _Wire(Module):
    """The physical link: passthrough with optional bit flip and stall."""

    def __init__(self, tx, rx, flip=0x0100):
        self.corrupt = Signal()
        self.block = Signal()
        self.comb += [
            rx.valid.eq(tx.valid & ~self.block),
            tx.ready.eq(rx.ready & ~self.block),
            rx.data.eq(tx.data ^ Mux(self.corrupt, Constant(flip), Constant(0))),
        ]


class _Bench(Module):
    def __init__(self, timeout_cycles=64, ports=2):
        self.host_links = []
        for index in range(ports):
            self.host_links.append((
                stream.Endpoint([("data", LINK_DATA_WIDTH)], name=f"host_tx{index}"),
                stream.Endpoint([("data", LINK_DATA_WIDTH)], name=f"host_rx{index}"),
            ))
        self.submodules.host = ChipLinkHost(
            self.host_links,
            [(REGION_A, WINDOW), (REGION_B, WINDOW)][:ports],
            wishbone.Interface(data_width=32, adr_width=30),
            targets=[index + 1 for index in range(ports)],
            timeout_cycles=timeout_cycles)

        self.targets, self.probes, self.up_wires, self.down_wires = [], [], [], []
        for index in range(ports):
            tx = stream.Endpoint([("data", LINK_DATA_WIDTH)], name=f"target_tx{index}")
            rx = stream.Endpoint([("data", LINK_DATA_WIDTH)], name=f"target_rx{index}")
            bus = wishbone.Interface(data_width=32, adr_width=30)
            target = ChipLinkTarget(tx, rx, bus, target_id=index + 1)
            probe = _Probe(bus)
            up = _Wire(self.host_links[index][0], rx)
            down = _Wire(tx, self.host_links[index][1])
            setattr(self.submodules, f"target{index}", target)
            setattr(self.submodules, f"probe{index}", probe)
            setattr(self.submodules, f"up{index}", up)
            setattr(self.submodules, f"down{index}", down)
            self.targets.append(target)
            self.probes.append(probe)
            self.up_wires.append(up)
            self.down_wires.append(down)


def _write(bus, address, data, sel=0xF):
    yield bus.adr.eq(address >> 2)
    yield bus.dat_w.eq(data)
    yield bus.sel.eq(sel)
    yield bus.we.eq(1)
    yield bus.cyc.eq(1)
    yield bus.stb.eq(1)
    ack = err = 0
    for _ in range(400):
        yield
        ack, err = (yield bus.ack), (yield bus.err)
        if ack or err:
            break
    yield bus.cyc.eq(0)
    yield bus.stb.eq(0)
    yield bus.we.eq(0)
    yield
    return ack, err


def _read(bus, address, sel=0xF):
    yield bus.adr.eq(address >> 2)
    yield bus.sel.eq(sel)
    yield bus.we.eq(0)
    yield bus.cyc.eq(1)
    yield bus.stb.eq(1)
    ack = err = 0
    data = 0
    for _ in range(400):
        yield
        ack, err = (yield bus.ack), (yield bus.err)
        if ack or err:
            data = (yield bus.dat_r)
            break
    yield bus.cyc.eq(0)
    yield bus.stb.eq(0)
    yield
    return ack, err, data


def _train(bench, cycles=2000):
    for _ in range(cycles):
        yield
        if (yield bench.host.link_up) == 0b11:
            trained = True
            for target in bench.targets:
                if not (yield target.link_up):
                    trained = False
            if trained:
                return
    raise AssertionError("the link never trained")


def test_the_link_trains_every_port_and_routes_by_address_window():
    bench = _Bench()

    def generator():
        yield from _train(bench)
        assert (yield bench.host.link_up) == 0b11

        # a write in the first window lands on target 1, and only there
        ack, err = yield from _write(bench.host.bus, REGION_A, 0xA5A5_1234)
        assert (ack, err) == (1, 0), (ack, err)
        assert (yield bench.probes[0].writes) == 1
        assert (yield bench.probes[1].writes) == 0
        assert (yield bench.targets[1].transactions) == 0
        assert (yield bench.probes[0].regs[0]) == 0xA5A5_1234

        # and the second window on target 2, with byte enables forwarded
        ack, err = yield from _write(bench.host.bus, REGION_B + 4, 0x5A5A_4321,
                                     sel=0b0011)
        assert (ack, err) == (1, 0), (ack, err)
        assert (yield bench.probes[1].writes) == 1
        assert (yield bench.probes[0].writes) == 1
        assert (yield bench.probes[1].regs[1]) == 0x5A5A_4321

        # a read comes back from the addressed target only
        ack, err, data = yield from _read(bench.host.bus, REGION_A)
        assert (ack, err, data) == (1, 0, 0xA5A5_1234), (ack, err, hex(data))
        ack, err, data = yield from _read(bench.host.bus, REGION_B + 4)
        assert (ack, err, data) == (1, 0, 0x5A5A_4321), (ack, err, hex(data))
        assert (yield bench.host.transactions) == 4
        assert (yield bench.host.status) == STATUS_OK
        assert (yield bench.targets[0].transactions) == 2
        assert (yield bench.targets[1].transactions) == 2

    run_simulation(bench, generator())


def test_an_unmapped_address_fails_without_touching_any_target():
    bench = _Bench()

    def generator():
        yield from _train(bench)
        ack, err = yield from _write(bench.host.bus, 0x3000_0000, 0xDEAD_BEEF)
        assert (ack, err) == (0, 1), (ack, err)
        assert (yield bench.host.unmapped) == 1
        assert (yield bench.host.status) == STATUS_PROTOCOL
        assert (yield bench.probes[0].writes) == 0
        assert (yield bench.probes[1].writes) == 0

    run_simulation(bench, generator())


def test_a_corrupted_request_is_refused_by_the_target():
    bench = _Bench()

    def generator():
        yield from _train(bench)
        yield bench.up_wires[0].corrupt.eq(1)
        ack, err = yield from _write(bench.host.bus, REGION_A, 0x1234_5678)
        yield bench.up_wires[0].corrupt.eq(0)
        assert (ack, err) == (0, 1), (ack, err)
        # the target refuses before touching its bus...
        assert (yield bench.probes[0].writes) == 0
        assert (yield bench.targets[0].crc_errors) == 1
        # ...and stays silent, so the host can only see a timeout: a corrupted
        # request is indistinguishable from a dead die at the host end
        assert (yield bench.host.timeouts) == 1
        assert (yield bench.host.status) == STATUS_TIMEOUT

    run_simulation(bench, generator())


def test_a_silent_target_times_out_instead_of_hanging_the_cpu():
    bench = _Bench(timeout_cycles=32)

    def generator():
        yield from _train(bench)
        yield bench.down_wires[1].block.eq(1)
        ack, err = yield from _write(bench.host.bus, REGION_B, 0x1111_2222)
        yield bench.down_wires[1].block.eq(0)
        assert (ack, err) == (0, 1), (ack, err)
        assert (yield bench.host.timeouts) == 1
        assert (yield bench.host.status) == STATUS_TIMEOUT
        # the peer did execute it, which is why a timeout is reported instead of
        # being retried: a retry would execute the write twice
        for _ in range(20):
            yield
        assert (yield bench.probes[1].writes) == 1

    run_simulation(bench, generator())


def test_a_target_drops_a_packet_addressed_to_somebody_else():
    """A shared link must not produce two replies for one request."""

    class Bench(Module):
        def __init__(self):
            self.rx = stream.Endpoint([("data", LINK_DATA_WIDTH)])
            self.submodules.target = ChipLinkTarget(
                stream.Endpoint([("data", LINK_DATA_WIDTH)]), self.rx,
                wishbone.Interface(data_width=32, adr_width=30), target_id=1)
            self.submodules.probe = _Probe(self.target.bus)

    bench = Bench()
    replies = []

    def feed(words):
        for word in words:
            yield bench.rx.data.eq(word)
            yield bench.rx.valid.eq(1)
            for _ in range(50):
                yield
                if (yield bench.rx.ready):
                    break
            assert (yield bench.rx.ready), "the target stopped accepting words"
        yield bench.rx.valid.eq(0)
        yield

    def pump(cycles):
        """Let the target run; collect the words it sends back."""
        for _ in range(cycles):
            yield
            if (yield bench.target.tx.valid):
                replies.append((yield bench.target.tx.data))

    def generator():
        # the far end of the link always accepts
        yield bench.target.tx.ready.eq(1)

        # addressed to target 3: consumed, dropped, never executed, no reply
        yield from feed(write_request_packet(REGION_A, 0xDEAD_BEEF, target=3))
        yield from pump(20)
        assert (yield bench.target.dropped) == 1
        assert (yield bench.target.transactions) == 0
        assert (yield bench.probe.writes) == 0
        assert replies == [], "a target answered somebody else's request"

        # and a packet for us still works afterwards, so the drop did not
        # desynchronise the word stream
        yield from feed(write_request_packet(REGION_A, 0x00C0_FFEE, target=1))
        for _ in range(60):
            yield from pump(1)
            if (yield bench.target.transactions):
                break
        assert (yield bench.target.transactions) == 1
        assert (yield bench.probe.writes) == 1
        assert (yield bench.probe.regs[0]) == 0x00C0_FFEE
        # a write response is header, control and CRC, and nothing else
        assert len(replies) == 3
        status, source, tid, beats, data, code = parse_response(replies)
        assert (status, source, tid, beats, data, code) == (
            STATUS_OK, 1, 0, 0, [], STATUS_OK)

    run_simulation(bench, generator())


def test_two_windows_can_share_one_port():
    """A die reachable at both a memory window and a CSR window uses one link."""

    class Bench(Module):
        def __init__(self):
            self.h_tx = stream.Endpoint([("data", LINK_DATA_WIDTH)])
            self.h_rx = stream.Endpoint([("data", LINK_DATA_WIDTH)])
            t_tx = stream.Endpoint([("data", LINK_DATA_WIDTH)])
            t_rx = stream.Endpoint([("data", LINK_DATA_WIDTH)])
            self.submodules.host = ChipLinkHost(
                [(self.h_tx, self.h_rx)],
                [(REGION_A, WINDOW), (0xF000_0000, WINDOW, 0)],
                wishbone.Interface(data_width=32, adr_width=30),
                targets=[1])
            self.submodules.target = ChipLinkTarget(
                t_tx, t_rx, wishbone.Interface(data_width=32, adr_width=30),
                target_id=1)
            self.submodules.probe = _Probe(self.target.bus)
            self.submodules.up = _Wire(self.h_tx, t_rx)
            self.submodules.down = _Wire(t_tx, self.h_rx)

    bench = Bench()

    def generator():
        for _ in range(2000):
            yield
            if (yield bench.host.link_up) == 0b1 and (yield bench.target.link_up):
                break
        else:
            raise AssertionError("the link never trained")

        ack, err = yield from _write(bench.host.bus, REGION_A, 0x1111_0001)
        assert (ack, err) == (1, 0), (ack, err)
        # the second window is a different address range on the same port
        ack, err = yield from _write(bench.host.bus, 0xF000_0004, 0x2222_0002)
        assert (ack, err) == (1, 0), (ack, err)
        assert (yield bench.probe.writes) == 2
        assert (yield bench.probe.regs[0]) == 0x1111_0001
        # 0xf000_0004 >> 2 = 0x3c000001, so the probe sees index 1
        assert (yield bench.probe.regs[1]) == 0x2222_0002
        assert bench.host.port_index(0xF000_0004) == 0
        assert bench.host.port_index(0x3000_0000) is None
        assert bench.host.window(port=0) == (REGION_A, WINDOW, 0)

    run_simulation(bench, generator())
