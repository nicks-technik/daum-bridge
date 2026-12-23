"""Daum 8008 TRS serial protocol implementation.
Based on daumUSB.js analysis from weinzmi/daumUSB2BLE.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from enum import Enum
from typing import Optional

log = logging.getLogger(__name__)


class DaumCmd(Enum):
    GET_ADDRESS = 0x11  # 'get_Adress' in daumUSB.js
    GET_PERSON_DATA = 0x74  # 'get_PersonData' in daumUSB.js
    RUN_DATA = 0x40  # 'run_Data' in daumUSB.js
    SET_WATT = 0x51  # 'set_Watt' in daumUSB.js
    SET_GEAR = 0x53  # 'set_Gear' in daumUSB.js
    SET_PROG = 0x23  # 'set_Prog' in daumUSB.js
    SET_WATT_PROFILE = 0x68  # 'set_WattProfile' in daumUSB.js


@dataclass
class DaumState:
    power: float = 0.0  # watts
    cadence: float = 0.0  # rpm
    speed: float = 0.0
    distance: float = 0.0
    elapsed_time: int = 0
    gear: int = 1
    heart_rate: int = 0
    program: int = 0
    connected: bool = False
    cockpit_address: Optional[int] = None
    resistance_level: int = 0
    total_distance: float = 0.0


class DaumProtocol:
    def __init__(self, serial_port, log_raw: bool = False):
        self.ser = serial_port
        self.log_raw = log_raw
        self.state = DaumState()
        self._address = None
        self._address_found = False
        self._last_data_time = 0.0
        self._buffer = bytearray()
        self._frames_seen = []
        self._raw_log = []
        #: The Daum frame has no documented heart-rate offset; the byte guesses
        #: below produce noise. When a BLE belt is handled by the bridge, the
        #: serial value must not overwrite it.
        self.ignore_heart_rate = False

    def _write(self, data: bytes):
        if self.log_raw:
            log.debug("TX: %s", data.hex())
        try:
            self.ser.write(data)
            self.ser.flush()
        except Exception as e:
            log.error("Serial write error: %s", e)

    def _read_available(self) -> bytes:
        """Read whatever the port has ready and return it, unframed.

        The receive buffer is owned by :meth:`parse` only. Adding the bytes
        here as well used to duplicate every chunk (``c1 c1 c2 c2 ...``), so a
        frame split across reads was framed against doubled bytes and the
        parser reported shifted values such as ``cadence=64`` (the ``0x40``
        opcode) or ``power=705 W``. Callers must pass the returned bytes to
        :meth:`parse`.
        """
        try:
            if hasattr(self.ser, "in_waiting") and self.ser.in_waiting:
                data = self.ser.read(self.ser.in_waiting)
                if data:
                    if self.log_raw:
                        self._raw_log.append(data)
                        if len(self._raw_log) > 1000:
                            self._raw_log = self._raw_log[-1000:]
                return data
            return b""
        except Exception as e:
            log.error("Serial read error: %s", e)
            return b""

    def build_command(self, cmd: DaumCmd, address: Optional[int] = None, data: Optional[int] = None) -> bytes:
        if cmd == DaumCmd.GET_ADDRESS:
            return bytes([cmd.value])
        if address is None:
            address = self._address if self._address is not None else 0
        # In daumUSB.js style: if no data (or 'none'), send cmd + addr
        if data is None:
            return bytes([cmd.value, address & 0xFF])
        if isinstance(data, int) and data == 0 and cmd not in (DaumCmd.SET_WATT, DaumCmd.SET_GEAR, DaumCmd.SET_PROG, DaumCmd.SET_WATT_PROFILE):
            return bytes([cmd.value, address & 0xFF])
        else:
            if isinstance(data, int):
                # For SET_WATT, some firmwares take single byte; ensure we send as byte
                return bytes([cmd.value, address & 0xFF, int(data) & 0xFF])
            return bytes([cmd.value, address & 0xFF])

    def request_address(self):
        log.info("Requesting Daum cockpit address...")
        self._write(self.build_command(DaumCmd.GET_ADDRESS))

    def request_person_data(self):
        if not self._address_found or self._address is None:
            return
        try:
            self._write(self.build_command(DaumCmd.GET_PERSON_DATA, self._address))
        except Exception as e:
            log.debug(f"request_person_data error: {e}")

    def request_run_data(self):
        if not self._address_found or self._address is None:
            return
        try:
            self._write(self.build_command(DaumCmd.RUN_DATA, self._address))
        except Exception as e:
            log.debug(f"request_run_data error: {e}")

    def set_watt(self, watts: int):
        if not self._address_found or self._address is None:
            log.debug("Cannot set watt - no address")
            return
        watts = max(0, int(watts))
        watts = min(800, watts)
        # Try daumUSB.js style: ergopower = round(watts/5)
        ergopower = int(round(watts / 5.0))
        ergopower = max(0, min(255, ergopower))
        self._write(self.build_command(DaumCmd.SET_WATT, self._address, ergopower))

    def set_gear(self, gear: int):
        if not self._address_found or self._address is None:
            log.debug("Cannot set gear - no address")
            return
        gear = max(1, int(gear))
        try:
            self._write(self.build_command(DaumCmd.SET_GEAR, self._address, gear))
        except Exception as e:
            log.debug(f"set_gear error: {e}")

    def set_program(self, program: int):
        if not self._address_found or self._address is None:
            log.debug("Cannot set program - no address")
            return
        self._write(self.build_command(DaumCmd.SET_PROG, self._address, int(program)))

    #: Every Daum response frame is 19 bytes. The last byte is a checksum (it is
    #: *not* a delimiter), so framing must go by length, never by ``0x0a``.
    FRAME_LEN = 19
    #: Receive-buffer cap. A desynchronised stream must never grow without
    #: bound; keep just enough tail for one incomplete frame.
    MAX_BUFFER = 256

    def _set_address(self, addr: int) -> None:
        """Record the cockpit address discovered during the handshake."""
        self._address = addr
        self._address_found = True
        self.state.cockpit_address = addr
        self.state.connected = True
        log.info("Found Daum cockpit address: 0x%02X", addr)

    def parse(self, data: bytes) -> bool:
        """Feed raw serial bytes into the fixed-length frame parser.

        Daum responses are 19-byte frames that start with an opcode and the
        cockpit address. The previous implementation consumed 25 bytes per
        run-data frame, so the buffer drifted out of alignment and eventually
        read the opcode ``0x40`` (decimal 64) as cadence/speed. That phantom
        64 km/h drove the simulated brake to ~800 W, and the next (correct)
        frame dropped it back to ~25 W. Framing by length with a header resync
        removes that failure mode.
        """
        if not data:
            return False
        if self.log_raw:
            log.debug("RX: %s", data.hex())
        self._buffer.extend(data)
        consumed = self._consume_frames()
        if consumed:
            del self._buffer[:consumed]
        if len(self._buffer) > self.MAX_BUFFER:
            log.debug("Serial buffer overflow (%d bytes), resyncing", len(self._buffer))
            self._buffer = self._buffer[-self.FRAME_LEN:]
        self._last_data_time = time.time()
        return self._address_found

    def _consume_frames(self) -> int:
        """Consume complete frames from the buffer and return bytes used.

        Stops early when only a partial frame is available so the next serial
        read can complete it. On an unknown byte it drops exactly one byte and
        scans for the next valid header, which recovers from noise or a single
        lost byte without ever misreading a data byte as cadence or speed.
        """
        buf = self._buffer
        n = len(buf)
        i = 0
        at_boundary = True
        while i < n:
            b = buf[i]
            if not self._address_found:
                if b in (0xA1, 0x11):
                    if i + 2 > n:
                        break  # wait for the address byte
                    self._set_address(buf[i + 1])
                    i += 2
                    at_boundary = True
                    continue
                i += 1
                at_boundary = False
                continue
            addr = self._address
            if i + 3 > n:
                break
            is_run = b in (0xA4, 0x40) and buf[i + 1] == addr and buf[i + 2] == 0
            # Person data is a legacy frame; this cockpit does not send it, and
            # the BLE belt is the real heart-rate source. Accept it only at a
            # frame boundary so a data byte equal to 0x74/0xA2 cannot shift the
            # parser (the captured stream contains such bytes inside run data).
            is_person = at_boundary and b in (0xA2, 0x74) and buf[i + 1] == addr
            if not (is_run or is_person):
                i += 1
                at_boundary = False
                continue
            if i + self.FRAME_LEN > n:
                break  # incomplete frame - wait for the rest
            frame = bytes(buf[i:i + self.FRAME_LEN])
            if is_run:
                self._apply_run_data(frame)
            else:
                self._apply_person_data(frame)
            i += self.FRAME_LEN
            at_boundary = True
        return i

    def _apply_run_data(self, frame: bytes) -> None:
        """Extract live ride values from a 19-byte run-data frame.

        ``daumUSB.js`` parses program (+2), power (+5, 5 W steps), rpm (+6),
        speed (+7) and gear (+16); it derives speed from rpm and never reads
        the odometer. Decoding captured frames shows the remaining fields are
        little-endian 16-bit counters:

        ======  ====================================================
        Offset  Meaning
        ======  ====================================================
        +8      odometer, 0.1 km units (only advances while moving)
        +10     elapsed seconds (cockpit timer, pauses at 0 rpm)
        +12     pedal revolutions
        ======  ====================================================

        Reading only the low byte made the odometer wrap every 25.5 km and the
        timer every 255 s. Offsets +8/+10 were confirmed against
        speed-integrated moving distance and moving time from a live ride.
        """
        program = frame[2]
        power_raw = frame[5]
        rpm = frame[6]
        speed = frame[7]
        dist_raw = frame[8] | (frame[9] << 8)
        elapsed = frame[10] | (frame[11] << 8)
        gear = frame[16]
        if 0 <= rpm <= 200:
            self.state.cadence = float(rpm)
        # The cockpit always transmits at least 25 W, so report 0 W while the
        # rider is not pedalling (same rule as the reference implementation).
        if self.state.cadence == 0 or power_raw == 0:
            self.state.power = 0.0
        else:
            self.state.power = float(power_raw) * 5.0
        if 1 <= gear <= 28:
            self.state.gear = gear
        if 0 <= speed <= 150:
            self.state.speed = float(speed)
        if 0 <= dist_raw <= 65535:
            self.state.total_distance = float(dist_raw) / 10.0
        if 0 <= elapsed <= 65535:
            self.state.elapsed_time = int(elapsed)
        self.state.program = program
        self.state.connected = True
        self._last_data_time = time.time()

    def _apply_person_data(self, frame: bytes) -> None:
        """Extract a heart rate from a legacy person-data frame, if present."""
        if self.ignore_heart_rate:
            return
        for off in (6, 5, 7, 8, 9, 4, 3):
            if off < len(frame):
                hr = frame[off]
                if 40 <= hr <= 220:
                    self.state.heart_rate = int(hr)
                    return
