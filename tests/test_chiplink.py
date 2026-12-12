"""LiteChipLink: the wire format, the CRC and the parsers.

The packet layer is where a transport bug turns into a wrong memory access, so
it is tested on its own: the parallel CRC tree the RTL uses is compared against
the bitwise reference, packets round-trip through the same parser the target's
FSM implements, a corrupted word is a CRC error rather than a bad access, and a
wrong-length packet is a protocol error.

The packet *engine* (ChipLinkHost/ChipLinkTarget) is not covered here yet: it
needs a two-end simulation with backpressure, a timeout and a corrupted wire,
which is the next commit.  Until that lands, do not treat the RTL classes as
verified.
"""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from migen import ClockDomain, Module, Signal  # noqa: E402
from migen.sim import run_simulation  # noqa: E402

from litex.soc.interconnect import stream, wishbone  # noqa: E402

from litex_tapeout.ip import chiplink  # noqa: E402
from litex_tapeout.ip.chiplink import (  # noqa: E402
    STATUS_CRC, STATUS_OK, STATUS_PROTOCOL, crc16_packet, header_word,
    parse_request, parse_response, read_request_packet, response_packet,
    write_request_packet,
)


# ---------------------------------------------------------------------------
# model layer


def test_the_parallel_crc_matches_the_bitwise_reference():
    for words in ([], [0x0000], [0xFFFF], [0x1234, 0x5678, 0x9ABC],
                  chiplink.read_request_packet(0x0000_2000)):
        crc = 0xFFFF
        for word in words:
            value = crc
            for bit in range(15, -1, -1):
                feedback = ((value >> 15) & 1) ^ ((word >> bit) & 1)
                value = (value << 1) & 0xFFFF
                if feedback:
                    value ^= 0x1021
            crc = value
        assert crc == crc16_packet(words)
        assert value == chiplink._crc16_bits(
            0xFFFF if not words else chiplink.crc16_packet(words[:-1]),
            words[-1] if words else 0, 16) if words else True


def test_a_write_packet_round_trips_through_the_parser():
    words = write_request_packet(0x0000_2010, 0xDEADBEEF, byte_enable=0b1010)
    opcode, byte_enable, beats, address, payload, status = parse_request(words)
    assert status == STATUS_OK
    assert (opcode, byte_enable, beats, address) == (
        chiplink.OP_WRITE, 0b1010, 1, 0x0000_2010)
    assert payload == [0xDEADBEEF]


def test_a_read_packet_has_no_payload():
    words = read_request_packet(0x0000_3000)
    assert len(words) == 4
    opcode, _, beats, address, payload, status = parse_request(words)
    assert status == STATUS_OK
    assert (opcode, beats, address, payload) == (
        chiplink.OP_READ, 1, 0x0000_3000, [])


def test_a_corrupted_word_is_a_crc_error_not_a_bad_access():
    words = write_request_packet(0x0000_2010, 0xDEADBEEF)
    words[1] ^= 0x00FF                     # flip part of the address
    _, _, _, _, _, status = parse_request(words)
    assert status == STATUS_CRC


def test_a_packet_with_the_wrong_length_is_a_protocol_error():
    words = write_request_packet(0x0000_2010, 0xDEADBEEF)
    short = words[:3] + [crc16_packet(words[:3])]
    assert parse_request(short)[-1] == STATUS_PROTOCOL


def test_a_response_carries_the_status_and_the_data():
    words = response_packet(STATUS_OK, [0xCAFEBABE])
    status, beats, data, code = parse_response(words)
    assert (status, beats, data, code) == (STATUS_OK, 1, [0xCAFEBABE], STATUS_OK)
    words[1] ^= 0x1
    assert parse_response(words)[-1] == STATUS_CRC


def test_the_header_and_status_words_are_laid_out_as_documented():
    word = header_word(chiplink.OP_WRITE, byte_enable=0b0110, beats=1)
    assert word >> 12 == chiplink.OP_WRITE
    assert (word >> 8) & 0xF == 0b0110
    assert word & 0xFF == 1
    assert chiplink.status_word(STATUS_CRC) >> 12 == STATUS_CRC
    assert chiplink.hello_word() >> 12 == chiplink.OP_HELLO
    assert chiplink.hello_word() & 0xFF == chiplink.PROTOCOL_VERSION


