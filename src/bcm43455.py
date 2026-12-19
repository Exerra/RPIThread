# SPDX-License-Identifier: GPL-3.0-only
"""The Raspberry Pi 4/5's Wi-Fi chip as an IEEE 802.15.4 radio.

Talks to the patched firmware (firmware/ioctl.c) through the netlink socket of the patched
driver (driver/rpithread.c).  Needs CAP_NET_ADMIN.

Thread channels 12..24 lie exactly 2 MHz below Wi-Fi channels 1..13, the only offset the
on-chip modem supports.  Channels 11, 25 and 26 have no such partner.
"""

import errno
import socket
import struct
import threading
import time
from typing import NamedTuple

from ieee802154 import CHANNELS, append_fcs

NETLINK_PROTOCOL = 31
NLMSG_ERROR = 2
WLC_UP, WLC_DOWN = 2, 3
CMD_READ_TEMPLATE_RAM = 429
CMD_PHYREG = 431
CMD_TRANSMIT = 435
CMD_RECEIVE = 438
CMD_VERSION = 510

RX_AUTO_ACK, RX_PROMISCUOUS = 1, 2
TX_WATCH = 16
CHECK_INTERVAL = 5.0                     # seconds between self-tests in operation


class TxResult(NamedTuple):
    ack: bytes                           # the acknowledgement, or empty
    ack_rssi: int
    ack_lqi: int
    air_us: int
    late_symbols: int                    # symbols written after their turn; should be 0


class RxResult(NamedTuple):
    psdu: bytes                          # a frame with a correct checksum, or empty
    rssi: int
    lqi: int
    ack_us: int                          # time between frame and our acknowledgement; 0 = none
    damaged: bytes                       # the last frame with a wrong checksum, or empty
    preambles: int
    frame_starts: int
    crc_errors: int
    slips: int                           # chip slips that were repaired
    overruns: int                        # fell behind the sample stream


def chanspec(channel: int) -> int:
    if channel not in CHANNELS:
        raise ValueError(f"channel {channel} is out of reach for this radio (12..24 only)")
    return 0x1000 | (channel - 11)


class BCM43455:
    def __init__(self):
        self.lock = threading.Lock()
        self.tx_waiting = 0              # listening pauses while a transmission wants the radio
        self.ready = False               # the radio has passed its tests since it was started
        self.next_check = 0.0
        self.restarts = 0
        self.seq = 0
        self.sock = socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, NETLINK_PROTOCOL)
        self.sock.bind((0, 0))
        self.sock.settimeout(3.0)

    def close(self):
        self.sock.close()

    def command(self, cmd: int, payload: bytes, is_set: bool = False) -> bytes:
        """Run one firmware command; returns the buffer as the firmware left it."""
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        body = b"NEX\0" + struct.pack("<III", 0, cmd, is_set) + payload
        body += bytes(-len(body) % 4)
        self.sock.sendto(struct.pack("<IHHII", 16 + len(body), 0, 0, self.seq, 0) + body, (0, 0))
        while True:
            reply = self.sock.recv(16384)
            _, kind, _, seq, _ = struct.unpack("<IHHII", reply[:16])
            if seq == self.seq:
                break                    # anything else is a late answer to a timed-out command
        error = struct.unpack("<i", reply[16:20] if kind == NLMSG_ERROR else reply[28:32])[0]
        if error < 0:
            raise OSError(-error, f"firmware command {cmd}: {errno.errorcode.get(-error, error)}")
        return reply[32:32 + len(payload)]

    def version(self) -> str:
        with self.lock:
            return self.command(CMD_VERSION, bytes(64)).split(b"\0")[0].decode(errors="replace").strip()

    # --- for diagnostics and porting -----------------------------------------------------

    def phyreg(self, reg: int, value=None) -> int:
        with self.lock:
            request = struct.pack("<III", value is not None, reg, value or 0)
            return struct.unpack("<I", self.command(CMD_PHYREG, request)[:4])[0]

    def read_template_ram(self, offset: int, length: int) -> bytes:
        out = b""
        with self.lock:
            while len(out) < length:
                n = min(1024, length - len(out))
                request = struct.pack("<II", offset + len(out), n)
                out += self.command(CMD_READ_TEMPLATE_RAM, request.ljust(max(8, n), b"\0"))[:n]
        return out

    # --- radio ---------------------------------------------------------------------------

    def _receive(self, spec, listen_us, flags, pan=0xFFFF, short=0xFFFF, ext_addr=bytes(8), power=50):
        request = struct.pack("<4I8s", spec, listen_us, flags | power << 8, pan | short << 16, ext_addr[::-1])
        return self.command(CMD_RECEIVE, request.ljust(308, b"\0"))

    def _transmitter_works(self, spec, times=1) -> bool:
        """Transmit while the chip watches itself.  The frame is a stray acknowledgement, which
        everybody ignores.  In a good radio start this never fails, in a bad one it fails in
        three out of ten attempts or more.  The pauses with the receiver on matter."""
        frame = append_fcs(b"\x02\x00\x00")
        request = struct.pack("<5I", spec, 50, TX_WATCH, len(frame), 900) + frame.ljust(168, b"\0")
        for n in range(times):
            if n:
                time.sleep(0.002)
            if struct.unpack("<i", self.command(CMD_TRANSMIT, request)[20:24])[0] <= 0:
                return False
        return True

    def _ensure_ready(self, spec):
        """Starting the radio leaves its clocks in a random state.  With only about half of the
        starts all transmissions get out, with the others few or none.  Restart until it is a
        good one (0.1 s per attempt); it then stays good."""
        if self.ready:
            return
        for attempt in range(60):
            self.command(WLC_DOWN, bytes(4), True)
            self.command(WLC_UP, bytes(4), True)
            self.restarts += 1
            if any(struct.unpack("<i", self._receive(spec, 1500, RX_PROMISCUOUS)[:4])[0] < 0 for _ in range(2)):
                continue
            if self._transmitter_works(spec, 24):
                self.ready = True
                self.next_check = time.monotonic() + 1.0
                return
        raise RuntimeError("the radio did not start properly in 60 attempts")

    def transmit(self, psdu: bytes, channel: int, power: int = 50, ack_wait_us: int = 0) -> TxResult:
        """Send a frame (with FCS).  With ack_wait_us, listen for the acknowledgement.
        `power` is Broadcom's index: 0..127, lower is stronger."""
        spec = chanspec(channel)
        if not 3 <= len(psdu) <= 127:
            raise ValueError("bad frame length")
        request = struct.pack("<5I", spec, power, 0, len(psdu), ack_wait_us) + psdu.ljust(168, b"\0")
        self.tx_waiting += 1
        try:
            with self.lock:
                self._ensure_ready(spec)
                reply = self.command(CMD_TRANSMIT, request)
        finally:
            self.tx_waiting -= 1
        air_us, _, late, _, _, got, rssi, lqi, length = struct.unpack("<5IiiII", reply[:36])
        return TxResult(reply[36:36 + length] if got == 1 else b"", rssi, lqi, air_us, late)

    def receive(self, channel: int, listen_us: int = 20000, flags: int = RX_AUTO_ACK, pan: int = 0xFFFF,
                short: int = 0xFFFF, ext_addr: bytes = bytes(8), power: int = 50) -> RxResult:
        """Listen until a frame for us arrives or the time is up.  With RX_AUTO_ACK the
        firmware acknowledges frames that ask for it, 192 us after their end."""
        spec = chanspec(channel)
        while self.tx_waiting:
            time.sleep(0.0005)
        with self.lock:
            if self.ready and time.monotonic() >= self.next_check:     # in case it was overlooked
                self.next_check = time.monotonic() + CHECK_INTERVAL
                self.ready = self._transmitter_works(spec)
            self._ensure_ready(spec)
            reply = self._receive(spec, listen_us, flags, pan, short, ext_addr, power)
            (found, length, rssi, lqi, ack_us, _, _, overruns, _, locks, bad, _,
             bad_length) = struct.unpack("<iIi10I", reply[:52])
            if found < 0:
                self.ready = False
        return RxResult(reply[52:52 + length] if found == 1 else b"", rssi, lqi, ack_us,
                        reply[180:180 + bad_length], locks & 0xFFFF, locks >> 16, bad & 0xFFFF, bad >> 16, overruns)
