"""Cycle-level regressions for the classic, transaction-arbitrated shared bus."""

import pytest
from migen import If, Module, Signal
from migen.sim import run_simulation

from litex.soc.interconnect import wishbone


class _SharedBus(Module):
    def __init__(self, *, register=False, arbiter="transaction", timeout_cycles=None):
        self.masters = [wishbone.Interface() for _ in range(4)]
        self.slaves = [wishbone.Interface() for _ in range(2)]
        self.submodules.bus = wishbone.InterconnectShared(
            self.masters,
            [(lambda adr: ~adr[8], self.slaves[0]),
             (lambda adr: adr[8], self.slaves[1])],
            register=register,
            arbiter=arbiter,
            timeout_cycles=timeout_cycles,
        )


def _data(target, address):
    return (0xA5000000 | (target << 20)) ^ address


def _request_all(dut, addresses):
    # Interface.read() drops CYC after ACK and would hide the starvation bug.
    for master, address in zip(dut.masters, addresses):
        yield master.adr.eq(address)
        yield master.cyc.eq(1)
        yield master.stb.eq(1)
        yield master.sel.eq(0xF)
        yield master.we.eq(0)
        yield master.cti.eq(0)
        yield master.bte.eq(0)


def _check_response(dut, owner=None, *, data=None, error=False):
    for index, master in enumerate(dut.masters):
        ack = yield master.ack
        err = yield master.err
        expected = (int(not error), int(error)) if index == owner else (0, 0)
        assert (ack, err) == expected, (index, owner, ack, err)
        if ack or err:
            assert (yield master.cyc) == 1
            assert (yield master.stb) == 1
        if ack:
            assert (yield master.dat_r) == data, (index, data)


def _delayed_slave(dut, target, latency):
    slave = dut.slaves[target]
    elapsed = Signal(max=latency + 1)
    # Do not reaccept the old owner's request on the edge that consumes its ACK.
    dut.sync += [
        slave.ack.eq(0),
        If(~slave.cyc | ~slave.stb | slave.ack,
            elapsed.eq(0),
        ).Elif(elapsed == latency - 1,
            slave.ack.eq(1),
            slave.dat_r.eq(_data(target, slave.adr)),
            elapsed.eq(0),
        ).Else(
            elapsed.eq(elapsed + 1),
        ),
    ]


@pytest.mark.parametrize("arbiter", ["transaction", "cycle"])
def test_four_continuous_requesters_and_cycle_mode_negative_control(arbiter):
    dut = _SharedBus(register=False, arbiter=arbiter)
    for target, slave in enumerate(dut.slaves):
        dut.comb += [
            slave.ack.eq(slave.cyc & slave.stb),
            slave.dat_r.eq(_data(target, slave.adr)),
        ]

    def bench():
        addresses = [0x00, 0x110, 0x20, 0x130]
        counts = [0] * 4
        yield from _request_all(dut, addresses)
        yield
        for beat in range(32):
            owner = beat % 4 if arbiter == "transaction" else 0
            assert (yield dut.bus.arbiter.rr.grant) == owner
            for master in dut.masters:
                assert (yield master.cyc) == 1
                assert (yield master.stb) == 1
            yield from _check_response(
                dut, owner, data=_data((addresses[owner] >> 8) & 1, addresses[owner]),
            )
            counts[owner] += 1
            addresses[owner] += 1
            yield dut.masters[owner].adr.eq(addresses[owner])
            yield
        assert counts == ([8] * 4 if arbiter == "transaction" else [32, 0, 0, 0])

    run_simulation(dut, bench())


def test_registered_decode_delayed_data_follows_owner_and_target_changes():
    dut = _SharedBus(register=True)
    _delayed_slave(dut, 0, latency=2)
    _delayed_slave(dut, 1, latency=4)

    def bench():
        addresses = [0x00, 0x110, 0x20, 0x130]
        counts = [0] * 4
        owner = 0
        yield from _request_all(dut, addresses)
        yield
        for _ in range(256):
            assert (yield dut.bus.arbiter.rr.grant) == owner
            if (yield dut.masters[owner].ack):
                address = addresses[owner]
                yield from _check_response(dut, owner, data=_data((address >> 8) & 1, address))
                counts[owner] += 1
                addresses[owner] = (address ^ 0x100) + 1
                yield dut.masters[owner].adr.eq(addresses[owner])
                owner = (owner + 1) % 4
                if counts == [6] * 4:
                    break
            else:
                yield from _check_response(dut)
            yield
        else:
            pytest.fail(f"delayed shared-bus requests did not finish: {counts}")

    run_simulation(dut, bench())


def test_owner_holds_through_wait_states_and_cyc_high_stb_gaps():
    dut = _SharedBus(register=False)
    ready = Signal(reset=1)
    for target, slave in enumerate(dut.slaves):
        dut.comb += [
            slave.ack.eq(slave.cyc & slave.stb & ready),
            slave.dat_r.eq(_data(target, slave.adr)),
        ]

    def bench():
        addresses = [0x00, 0x110, 0x20, 0x130]
        yield from _request_all(dut, addresses)
        yield dut.masters[0].stb.eq(0)
        yield dut.masters[1].stb.eq(0)
        yield
        for _ in range(5):
            assert (yield dut.bus.arbiter.rr.grant) == 0
            yield from _check_response(dut)
            yield

        yield ready.eq(0)
        yield dut.masters[0].stb.eq(1)
        yield
        for _ in range(7):
            assert (yield dut.bus.arbiter.rr.grant) == 0
            assert (yield dut.slaves[0].adr) == addresses[0]
            assert (yield dut.slaves[0].cyc) == 1
            assert (yield dut.slaves[0].stb) == 1
            yield from _check_response(dut)
            yield

        yield ready.eq(1)
        yield
        assert (yield dut.bus.arbiter.rr.grant) == 0
        yield from _check_response(dut, 0, data=_data(0, addresses[0]))
        yield
        # CYC, not STB, makes master 1 the next requester ahead of 2 and 3.
        for _ in range(5):
            assert (yield dut.bus.arbiter.rr.grant) == 1
            yield from _check_response(dut)
            yield

        yield dut.masters[1].stb.eq(1)
        yield
        for owner in (1, 2, 3, 0):
            assert (yield dut.bus.arbiter.rr.grant) == owner
            yield from _check_response(dut, owner, data=_data(owner % 2, addresses[owner]))
            yield

    run_simulation(dut, bench())


@pytest.mark.parametrize("error_mask", [0b1010, 0b1111])
def test_ack_and_err_only_responses_advance_round_robin(error_mask):
    dut = _SharedBus(register=False)
    for target, slave in enumerate(dut.slaves):
        dut.comb += [
            slave.ack.eq(slave.cyc & slave.stb & ~slave.adr[0]),
            slave.err.eq(slave.cyc & slave.stb & slave.adr[0]),
            slave.dat_r.eq(_data(target, slave.adr)),
        ]

    def bench():
        addresses = [(owner << 4) | ((error_mask >> owner) & 1) for owner in range(4)]
        yield from _request_all(dut, addresses)
        yield
        for beat in range(16):
            owner = beat % 4
            assert (yield dut.bus.arbiter.rr.grant) == owner
            yield from _check_response(
                dut, owner, data=_data(0, addresses[owner]),
                error=bool((error_mask >> owner) & 1),
            )
            yield

    run_simulation(dut, bench())


def test_cyc_abort_releases_owner_and_skips_inactive_requesters():
    dut = _SharedBus(register=False)
    slave = dut.slaves[1]
    dut.comb += [
        slave.ack.eq(slave.cyc & slave.stb),
        slave.dat_r.eq(_data(1, slave.adr)),
    ]

    def bench():
        addresses = [0x00, 0x110, 0x120, 0x130]
        yield from _request_all(dut, addresses)
        yield dut.masters[1].cyc.eq(0)
        yield
        for _ in range(6):
            assert (yield dut.bus.arbiter.rr.grant) == 0
            yield from _check_response(dut)
            yield

        yield dut.masters[0].cyc.eq(0)
        yield
        assert (yield dut.bus.arbiter.rr.grant) == 0
        yield from _check_response(dut)
        for owner in (2, 3) * 4:
            yield
            assert (yield dut.bus.arbiter.rr.grant) == owner
            yield from _check_response(dut, owner, data=_data(1, addresses[owner]))

    run_simulation(dut, bench())


def test_timeout_makes_progress_without_leaking_responses_to_next_owner():
    dut = _SharedBus(register=True, timeout_cycles=6)
    _delayed_slave(dut, 1, latency=2)

    def bench():
        addresses = [0x00, 0x110, 0x20, 0x130]
        counts = [0] * 4
        owner = 0
        yield from _request_all(dut, addresses)
        yield
        for _ in range(192):
            assert (yield dut.bus.arbiter.rr.grant) == owner
            if (yield dut.masters[owner].ack):
                timed_out = owner % 2 == 0
                assert (yield dut.bus.timeout.error) == int(timed_out)
                data = 0xFFFFFFFF if timed_out else _data(1, addresses[owner])
                yield from _check_response(dut, owner, data=data)
                counts[owner] += 1
                addresses[owner] += 1
                yield dut.masters[owner].adr.eq(addresses[owner])
                owner = (owner + 1) % 4
                if counts == [4] * 4:
                    break
            else:
                assert (yield dut.bus.timeout.error) == 0
                yield from _check_response(dut)
            yield
        else:
            pytest.fail(f"shared-bus timeout did not release stalled owners: {counts}")

    run_simulation(dut, bench())
