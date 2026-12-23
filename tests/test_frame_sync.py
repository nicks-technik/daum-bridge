"""Regression tests for Daum serial framing.

Daum responses are exactly 19 bytes and end in a checksum that may happen to
be ``0x0a``. The old parser consumed 25 bytes for a run-data frame, which
desynchronised the stream and eventually read the ``0x40`` opcode (decimal 64)
as cadence/speed. That phantom 64 km/h drove the simulated brake to ~800 W and
the next frame dropped it back to ~25 W.

These tests use frames captured from a live cockpit.
"""

from unittest.mock import Mock

import pytest

from daum_bridge.serial.daum import DaumProtocol, DaumState

# Captured live: 95 W, 70 rpm, 24 km/h, gear 1, trailing checksum 0x0a.
FRAME_A = bytes.fromhex("40000000011346181800470135020080012a0a")
# Captured live: 140 W, 25 rpm, 8 km/h, gear 1, trailing checksum 0x0d.
FRAME_B = bytes.fromhex("40000000011c19082100c701cb02009001040d")


def _proto() -> DaumProtocol:
    proto = DaumProtocol(Mock())
    proto._address_found = True
    proto._address = 0x00
    proto.state = DaumState()
    return proto


def test_frame_length_is_19_bytes():
    assert len(FRAME_A) == DaumProtocol.FRAME_LEN == 19
    assert len(FRAME_B) == DaumProtocol.FRAME_LEN == 19


def test_real_frame_with_0a_checksum():
    proto = _proto()
    proto.parse(FRAME_A)
    assert proto.state.power == 95.0
    assert proto.state.cadence == 70.0
    assert proto.state.speed == 24.0
    assert proto.state.gear == 1
    assert proto.state.program == 0
    assert proto.state.total_distance == pytest.approx(2.4)
    assert proto.state.elapsed_time == 327
    assert proto._buffer == bytearray()


def test_distance_and_elapsed_use_both_bytes():
    """Odometer (+8) and elapsed (+10) are little-endian 16-bit fields.

    Reading only the low byte wrapped distance every 25.5 km and elapsed every
    255 s. Use values that differ from their low byte so the regression is
    caught.
    """
    frame = bytearray(FRAME_A)
    frame[8], frame[9] = 0x02, 0x01     # 0x0102 = 258 -> 25.8 km
    frame[10], frame[11] = 0x2C, 0x01   # 0x012C = 300 s
    proto = _proto()
    proto.parse(bytes(frame))
    assert proto.state.total_distance == pytest.approx(25.8)
    assert proto.state.elapsed_time == 300
    # The power/cadence bytes must be untouched by the wider fields.
    assert proto.state.power == 95.0
    assert proto.state.cadence == 70.0


def test_checksum_is_not_a_delimiter():
    proto = _proto()
    proto.parse(FRAME_B)
    assert proto.state.power == 140.0
    assert proto.state.cadence == 25.0
    assert proto.state.speed == 8.0
    assert proto._buffer == bytearray()


def test_frame_split_across_reads():
    proto = _proto()
    for byte in FRAME_A[:-1]:
        proto.parse(bytes([byte]))
    # Nothing is parsed until the frame is complete.
    assert proto._buffer != bytearray()
    assert proto.state.cadence == 0.0
    proto.parse(FRAME_A[-1:])
    assert proto.state.power == 95.0
    assert proto.state.cadence == 70.0
    assert proto._buffer == bytearray()


def test_back_to_back_frames_do_not_overconsume():
    proto = _proto()
    proto.parse(FRAME_A + FRAME_B)
    # If 25 bytes were consumed per frame the second frame would be misaligned
    # and the state would still show frame A's values.
    assert proto.state.power == 140.0
    assert proto.state.cadence == 25.0
    assert proto._buffer == bytearray()


def test_resync_after_leading_garbage():
    proto = _proto()
    proto.parse(b"\xff\x7e\x00" + FRAME_A)
    assert proto.state.power == 95.0
    assert proto.state.cadence == 70.0


def test_resync_after_lost_header_byte():
    proto = _proto()
    proto.parse(FRAME_A[1:] + FRAME_B)  # first frame lost its 0x40 header
    assert proto.state.power == 140.0
    assert proto.state.cadence == 25.0


def test_buffer_never_grows_without_bound():
    proto = _proto()
    for _ in range(400):
        proto.parse(b"\xff")
    assert len(proto._buffer) <= DaumProtocol.FRAME_LEN


def test_zero_rpm_reports_zero_power():
    frame = bytearray(FRAME_A)
    frame[5] = 40  # cockpit would report 200 W
    frame[6] = 0   # but nobody is pedalling
    proto = _proto()
    proto.parse(bytes(frame))
    assert proto.state.power == 0.0


def test_address_discovery_split_across_reads():
    proto = DaumProtocol(Mock())
    proto.parse(b"\x11")
    assert proto._address_found is False
    proto.parse(b"\x00")
    assert proto._address_found is True
    assert proto._address == 0x00


class _ChunkedSerial:
    """Minimal serial double that hands out pre-split chunks."""

    def __init__(self, chunks):
        self._chunks = list(chunks)

    @property
    def in_waiting(self):
        return len(self._chunks[0]) if self._chunks else 0

    def read(self, _size):
        return self._chunks.pop(0)


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 4, 7, 19])
def test_read_available_then_parse_do_not_duplicate(chunk_size):
    """The bridge loop is ``_read_available()`` then ``parse(bytes)``.

    ``_read_available`` used to append to the receive buffer *and* ``parse``
    appended again, so a frame split across reads was framed against doubled
    bytes. On real hardware that surfaced as a phantom 700 W and a missing
    cadence. The same frame must decode identically at every chunk size.
    """
    chunks = [FRAME_A[i:i + chunk_size] for i in range(0, len(FRAME_A), chunk_size)]
    proto = DaumProtocol(_ChunkedSerial(chunks))
    proto._address_found = True
    proto._address = 0x00
    for _ in range(len(chunks)):
        data = proto._read_available()
        if data:
            proto.parse(data)
    assert proto.state.power == 95.0
    assert proto.state.cadence == 70.0
    assert proto.state.speed == 24.0
    assert proto.state.total_distance == pytest.approx(2.4)
    assert proto.state.elapsed_time == 327
    assert proto._buffer == bytearray()
