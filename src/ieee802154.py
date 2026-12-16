# SPDX-License-Identifier: GPL-3.0-only
"""The parts of the IEEE 802.15.4 MAC that run on the host: checksum, channels, encryption."""

import struct

from cryptography.hazmat.primitives.ciphers.aead import AESCCM

CHANNELS = range(12, 25)                 # what this radio can reach, see bcm43455.py
MIC_LENGTHS = (0, 4, 8, 16, 0, 4, 8, 16)
KEY_SOURCE_LENGTHS = (0, 0, 4, 8)


def crc16(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc


def append_fcs(mpdu: bytes) -> bytes:
    return mpdu + struct.pack("<H", crc16(mpdu))


def channel_to_freq_mhz(channel: int) -> int:
    return 2405 + 5 * (channel - 11)


def address_fields_length(fcf: int) -> int:
    """Length of the PAN IDs and addresses described by a frame control field."""
    compression = bool(fcf & 0x0040)
    dst, version, src = (fcf >> 10) & 3, (fcf >> 12) & 3, (fcf >> 14) & 3
    size = (0, 0, 2, 8)
    if version < 2:
        pans = (dst != 0) + (src != 0 and not (compression and dst != 0))
    elif not dst and not src:
        pans = int(compression)
    elif not dst or not src or (dst == 3 and src == 3):
        pans = int(not compression)
    else:
        pans = 1 + (not compression)
    return 2 * pans + size[dst] + size[src]


def protect(key: bytes, ext_addr: bytes, counter: int, level: int, header: bytes, payload: bytes) -> bytes:
    """AES-CCM* as used by 802.15.4: returns header + payload, encrypted and/or with a MIC."""
    nonce = ext_addr + struct.pack(">IB", counter, level)
    ccm = AESCCM(key, tag_length=MIC_LENGTHS[level])
    if level >= 4:
        return header + ccm.encrypt(nonce, payload, header)
    return header + payload + ccm.encrypt(nonce, b"", header + payload)


class MacSecurity:
    """Frame security with the keys OpenThread hands to the radio ("transmit security")."""

    def __init__(self):
        self.key_index = 1
        self.prev_key = self.curr_key = self.next_key = bytes(16)
        self.frame_counter = 0

    def key_for(self, index: int) -> bytes:
        if index == self.key_index:
            return self.curr_key
        if index == (self.key_index - 1) & 0xFF:
            return self.prev_key
        return self.next_key

    def secure(self, psdu: bytes, ext_addr: bytes, header_updated: bool):
        """Encrypt a frame that asks for it with key ID mode 1, and renew the FCS.

        `psdu` comes from OpenThread with room for MIC and FCS.  Returns (psdu, key index,
        frame counter); the last two are None unless we filled them into the header.
        """
        body = psdu[:-2]
        plain = append_fcs(body), None, None
        if len(psdu) < 5:
            return plain
        fcf = struct.unpack("<H", psdu[:2])[0]
        if not fcf & 0x0008:
            return plain
        pos = 2 + (not fcf & 0x0100) + address_fields_length(fcf)
        if pos >= len(body):
            return plain
        control = body[pos]
        level, key_mode = control & 7, (control >> 3) & 3
        mic = MIC_LENGTHS[level]
        if key_mode != 1 or level == 0 or control & 0x20:
            return plain                 # not ours to secure
        if level == 4:
            raise ValueError("encryption without a MIC is not supported")
        counter_at, index_at = pos + 1, pos + 5
        header_end = index_at + KEY_SOURCE_LENGTHS[key_mode] + 1
        if header_end + mic > len(body):
            return plain
        if fcf & 0x0200:                 # header information elements belong to the header
            while header_end + 2 <= len(body) - mic:
                ie = struct.unpack("<H", body[header_end:header_end + 2])[0]
                header_end += 2 + (ie & 0x7F)
                if (ie >> 7) & 0xFF in (0x7E, 0x7F):
                    break

        buf = bytearray(body)
        if header_updated:               # a retransmission keeps its counter
            counter, index = struct.unpack("<I", buf[counter_at:counter_at + 4])[0], buf[index_at]
            filled = None, None
        else:
            counter, index = self.frame_counter, self.key_index
            self.frame_counter = (counter + 1) & 0xFFFFFFFF
            buf[counter_at:counter_at + 4] = struct.pack("<I", counter)
            buf[index_at] = index
            filled = index, counter
        secured = protect(self.key_for(index), ext_addr, counter, level,
                          bytes(buf[:header_end]), bytes(buf[header_end:len(buf) - mic]))
        return (append_fcs(secured), *filled)
