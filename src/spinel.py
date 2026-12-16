# SPDX-License-Identifier: GPL-3.0-only
"""Spinel, the protocol between OpenThread and a radio co-processor: framing and numbers.
The numbers are from OpenThread's src/lib/spinel/spinel.h."""

import struct

FLAG, ESCAPE = 0x7E, 0x7D
SPECIAL = {FLAG, ESCAPE, 0x11, 0x13, 0xF8}

CMD_NOOP, CMD_RESET = 0, 1
CMD_GET, CMD_SET, CMD_INSERT, CMD_REMOVE, CMD_IS, CMD_INSERTED, CMD_REMOVED = range(2, 9)

STATUS_OK = 0
STATUS_FAILURE = 1
STATUS_PROP_NOT_FOUND = 13
STATUS_NO_ACK = 17
STATUS_RESET_SOFTWARE = 114

CAP_802_15_4_2450MHZ_OQPSK = 24
CAP_CONFIG_RADIO = 34
CAP_ROLE_ROUTER = 48
CAP_ROLE_SLEEPY = 49
CAP_RCP_API_VERSION = 64
CAP_RCP_MIN_HOST_API_VERSION = 65
CAP_MAC_RAW = 513

PROP_LAST_STATUS = 0
PROP_PROTOCOL_VERSION = 1
PROP_NCP_VERSION = 2
PROP_INTERFACE_TYPE = 3
PROP_VENDOR_ID = 4
PROP_CAPS = 5
PROP_HWADDR = 8
PROP_PHY_ENABLED = 0x20
PROP_PHY_CHAN = 0x21
PROP_PHY_CHAN_SUPPORTED = 0x22
PROP_PHY_FREQ = 0x23
PROP_PHY_CCA_THRESHOLD = 0x24
PROP_PHY_TX_POWER = 0x25
PROP_PHY_RSSI = 0x26
PROP_PHY_RX_SENSITIVITY = 0x27
PROP_PHY_CHAN_PREFERRED = 0x29
PROP_PHY_FEM_LNA_GAIN = 0x2A
PROP_PHY_CHAN_MAX_POWER = 0x2B
PROP_PHY_REGION_CODE = 0x2C
PROP_PHY_CHAN_TARGET_POWER = 0x2E
PROP_MAC_SCAN_STATE = 0x30
PROP_MAC_SCAN_MASK = 0x31
PROP_MAC_SCAN_PERIOD = 0x32
PROP_MAC_15_4_LADDR = 0x34
PROP_MAC_15_4_SADDR = 0x35
PROP_MAC_15_4_PANID = 0x36
PROP_MAC_RAW_STREAM_ENABLED = 0x37
PROP_MAC_PROMISCUOUS_MODE = 0x38
PROP_MAC_ENERGY_SCAN_RESULT = 0x39
PROP_MAC_RX_ON_WHEN_IDLE_MODE = 0x3B
PROP_STREAM_RAW = 0x71
PROP_RCP_API_VERSION = 0xB0
PROP_RCP_MIN_HOST_API_VERSION = 0xB1
PROP_RCP_MAC_KEY = 0x0800
PROP_RCP_MAC_FRAME_COUNTER = 0x0801
PROP_RCP_TIMESTAMP = 0x0802
PROP_RCP_ENH_ACK_PROBING = 0x0803
PROP_RCP_CSL_ACCURACY = 0x0804
PROP_RCP_CSL_UNCERTAINTY = 0x0805
PROP_RADIO_CAPS = 0x120B
PROP_MAC_SRC_MATCH_ENABLED = 0x1303
PROP_MAC_SRC_MATCH_SHORT_ADDRESSES = 0x1304
PROP_MAC_SRC_MATCH_EXTENDED_ADDRESSES = 0x1305
PROP_MAC_FIXED_RSS = 0x1308

FRAME_FLAG_ACKED_WITH_PENDING = 0x10


def hdlc_fcs(data: bytes) -> int:
    fcs = 0xFFFF
    for byte in data:
        fcs ^= byte
        for _ in range(8):
            fcs = (fcs >> 1) ^ 0x8408 if fcs & 1 else fcs >> 1
    return ~fcs & 0xFFFF


def hdlc_encode(payload: bytes) -> bytes:
    out = bytearray([FLAG])
    for byte in payload + struct.pack("<H", hdlc_fcs(payload)):
        if byte in SPECIAL:
            out += bytes([ESCAPE, byte ^ 0x20])
        else:
            out.append(byte)
    out.append(FLAG)
    return bytes(out)


class HdlcDecoder:
    MAX_FRAME = 8192

    def __init__(self):
        self.buf = bytearray()
        self.escaped = False

    def feed(self, data: bytes) -> list:
        """Add received bytes; returns the frames completed by them."""
        frames = []
        for byte in data:
            if byte == FLAG:
                if len(self.buf) >= 3:
                    body, fcs = bytes(self.buf[:-2]), struct.unpack("<H", self.buf[-2:])[0]
                    if hdlc_fcs(body) == fcs:
                        frames.append(body)
                self.buf.clear()
                self.escaped = False
            elif byte == ESCAPE:
                self.escaped = True
            elif len(self.buf) < self.MAX_FRAME:
                self.buf.append(byte ^ 0x20 if self.escaped else byte)
                self.escaped = False
        return frames


def pack_uint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def unpack_uint(data: bytes, offset: int = 0) -> tuple:
    """Returns (value, offset behind it)."""
    value = shift = 0
    while offset < len(data):
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, offset
        shift += 7
    raise ValueError("truncated packed integer")


def pack_radio_frame(psdu: bytes, channel: int, rssi: int, lqi: int, time_us: int, flags: int = 0) -> bytes:
    """A received frame with its metadata, as OpenThread's ncp_base_radio.cpp packs it."""
    phy = struct.pack("<BBQ", channel, lqi, time_us)
    vendor = pack_uint(0)
    mac = struct.pack("<BI", 0, 0)
    return (struct.pack("<H", len(psdu)) + psdu +
            struct.pack("<bbH", max(-128, min(0, rssi)), -90, flags) +
            b"".join(struct.pack("<H", len(part)) + part for part in (phy, vendor, mac)))
