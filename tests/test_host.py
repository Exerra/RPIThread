# SPDX-License-Identifier: GPL-3.0-only
"""Tests for the host side; no radio needed:  python3 -m unittest discover -s tests"""

import os
import re
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "src"), os.path.join(ROOT, "tools")]

import fwpatch
import ieee802154 as mac
import rcp
import spinel as sp
from bcm43455 import RxResult, TxResult, chanspec

KEY = bytes(range(0xC0, 0xD0))
EXT = bytes.fromhex("acde480000000001")


def data_frame(level=5, payload=b"hello thread", mic=4, ack=True):
    """A secured data frame as OpenThread hands it over: counter, index, MIC and FCS empty."""
    fcf = 0x9869 if ack else 0x9849      # data, secured, PAN compression, short addresses, 2006
    header = struct.pack("<HBHHH", fcf, 7, 0x1234, 0x0400, 0x0000) + bytes([0x08 | level]) + bytes(5)
    return header, header + payload + bytes(mic + 2)


class FakeRadio:
    restarts = 0
    ready = True

    def __init__(self, acks=()):
        self.sent, self.acks = [], list(acks)

    def transmit(self, psdu, channel, power, ack_wait_us):
        self.sent.append((psdu, channel))
        return TxResult(self.acks.pop(0) if ack_wait_us and self.acks else b"", -50, 200, 0, 0)

    def receive(self, *args, **kwargs):
        return RxResult(b"", -70, 0, 0, b"", 0, 0, 0, 0, 0)


def coprocessor(acks=()):
    r = rcp.RadioCoprocessor.__new__(rcp.RadioCoprocessor)
    original, rcp.BCM43455 = rcp.BCM43455, lambda: FakeRadio(acks)
    try:
        r.__init__("/nonexistent", bytes(range(8)))
    finally:
        rcp.BCM43455 = original
    r.sent = []
    r.send = lambda tid, cmd, prop, value=b"": r.sent.append((tid, cmd, prop, value))
    return r


def spinel_set(prop, value, tid=3):
    return bytes([0x80 | tid]) + sp.pack_uint(sp.CMD_SET) + sp.pack_uint(prop) + value


class Mac(unittest.TestCase):
    def test_crc(self):
        self.assertEqual(mac.crc16(b"123456789"), 0x2189)          # CRC-16/KERMIT

    def test_ccm_example_of_the_standard(self):                    # IEEE 802.15.4, annex C
        header = bytes.fromhex("2bdc842143020000000048deacffff010000000048deac060500000001")
        self.assertEqual(mac.protect(KEY, EXT, 5, 6, header, b"\xce")[len(header):].hex(), "d84fde529061f9c6f1")

    def test_address_lengths(self):
        self.assertEqual(mac.address_fields_length(0x9869), 6)     # short to short, one PAN
        self.assertEqual(mac.address_fields_length(0xDC41), 18)    # extended to extended, one PAN
        self.assertEqual(mac.address_fields_length(0x0002), 0)     # acknowledgement
        self.assertEqual(mac.address_fields_length(0xEC41), 16)    # 2015, extended, no PAN
        self.assertEqual(mac.address_fields_length(0xA841), 6)     # 2015, short, one PAN

    def test_transmit_security(self):
        s = mac.MacSecurity()
        s.key_index, s.curr_key, s.frame_counter = 9, KEY, 0x01020304
        header, frame = data_frame()
        out, index, counter = s.secure(frame, EXT, False)
        self.assertEqual((index, counter, s.frame_counter), (9, 0x01020304, 0x01020305))
        self.assertEqual(len(out), len(frame))
        self.assertEqual(out[-2:], struct.pack("<H", mac.crc16(out[:-2])))
        filled = header[:-5] + struct.pack("<IB", counter, index)
        self.assertEqual(out[:len(header)], filled)
        clear = mac.AESCCM(KEY, tag_length=4).decrypt(EXT + struct.pack(">IB", counter, 5), out[len(header):-2], filled)
        self.assertEqual(clear, b"hello thread")
        # a retransmission must come out the same, without using up a counter
        again = s.secure(out[:len(header)] + frame[len(header):], EXT, True)
        self.assertEqual(again, (out, None, None))
        self.assertEqual(s.frame_counter, 0x01020305)

    def test_plain_frames_only_get_a_checksum(self):
        beacon_request = bytes.fromhex("030801ffffffff07")
        self.assertEqual(mac.MacSecurity().secure(beacon_request + b"xx", EXT, False),
                         (mac.append_fcs(beacon_request), None, None))

    def test_never_sends_unencrypted_by_mistake(self):
        with self.assertRaises(ValueError):
            mac.MacSecurity().secure(data_frame(level=4, mic=0)[1], EXT, False)


class Spinel(unittest.TestCase):
    def test_hdlc(self):
        frames = [bytes(range(256)), b"\x7e\x7d\x11\x13\xf8", b"\x81\x02\x03"]
        wire = b"".join(map(sp.hdlc_encode, frames))
        decoder = sp.HdlcDecoder()
        self.assertEqual([f for k in range(0, len(wire), 7) for f in decoder.feed(wire[k:k + 7])], frames)

    def test_damaged_hdlc_is_dropped(self):
        wire = bytearray(sp.hdlc_encode(b"abcdef"))
        wire[3] ^= 1
        self.assertEqual(sp.HdlcDecoder().feed(wire), [])

    def test_packed_integers(self):
        for value in (0, 1, 127, 128, 0x1303, 1 << 21):
            self.assertEqual(sp.unpack_uint(sp.pack_uint(value)), (value, len(sp.pack_uint(value))))
        with self.assertRaises(ValueError):
            sp.unpack_uint(b"\x80")


class Coprocessor(unittest.TestCase):
    meta = bytes([15, 4, 3, 1, 0, 0, 0])

    def request(self, frame):
        return spinel_set(sp.PROP_STREAM_RAW, struct.pack("<H", len(frame)) + frame + self.meta)

    def test_acknowledged_transmission(self):
        ack = mac.append_fcs(b"\x12\x00\x07")                      # frame pending set
        r = coprocessor([b"", ack])                                # the first try goes unheard
        r.handle(self.request(data_frame()[1]))
        self.assertEqual(len(r.radio.sent), 2)
        self.assertEqual(r.radio.sent[0], r.radio.sent[1])
        tid, cmd, prop, value = r.sent[0]
        self.assertEqual((tid, cmd, prop), (3, sp.CMD_IS, sp.PROP_LAST_STATUS))
        self.assertEqual(value[:3], bytes([sp.STATUS_OK, 1, 1]))   # status, pending, header updated
        self.assertEqual(value[3:10], b"\x05\x00" + ack)

    def test_unacknowledged_transmission(self):
        r = coprocessor()
        r.handle(self.request(data_frame()[1]))
        self.assertEqual(len(r.radio.sent), 4)
        self.assertEqual(r.sent[0][3], bytes([sp.STATUS_NO_ACK, 0, 1]) + struct.pack("<BI", 1, 0))

    def test_broadcast_is_sent_once(self):
        r = coprocessor()
        r.handle(self.request(data_frame(ack=False)[1]))
        self.assertEqual(len(r.radio.sent), 1)
        self.assertEqual(r.sent[0][3][0], sp.STATUS_OK)

    def test_restarts_a_radio_nobody_hears(self):
        r = coprocessor()
        r.radio.ready = True
        with self.assertLogs("rcp", "WARNING"):
            for _ in range(8):                                     # 4 attempts each
                r.handle(self.request(data_frame()[1]))
        self.assertFalse(r.radio.ready)

    def test_link_watch(self):
        def sets(acked, start, count=1):                           # full sets of attempts, 1 s apart
            return [any([w.note(k < acked, start + n) for k in range(w.ATTEMPTS)]) for n in range(count)]
        w = rcp.LinkWatch()
        self.assertEqual(sets(22, 0), [False])
        self.assertEqual(w.percent, 73)
        self.assertEqual(sets(10, 10), [True])
        self.assertEqual(sum(sets(0, 11, 3600)), 6)                # device gone: after 30, 60, 120 ... s
        self.assertEqual(sets(25, 9000) + sets(5, 9001) + sets(5, 9032), [False, True, True])

    def test_keys(self):
        r = coprocessor()
        keys = [bytes([k]) * 16 for k in (1, 2, 3)]
        r.handle(spinel_set(sp.PROP_RCP_MAC_KEY, b"\x08\x05" + b"".join(b"\x10\0" + k for k in keys)))
        self.assertEqual([r.security.key_for(k) for k in (4, 5, 6)], keys)

    def test_every_advertised_property_can_be_read(self):
        r = coprocessor()
        for prop in (sp.PROP_PROTOCOL_VERSION, sp.PROP_NCP_VERSION, sp.PROP_CAPS, sp.PROP_HWADDR,
                     sp.PROP_PHY_CHAN, sp.PROP_PHY_RSSI, sp.PROP_RADIO_CAPS, sp.PROP_RCP_TIMESTAMP):
            self.assertIsNotNone(r.get(prop))
        self.assertEqual(r.get(sp.PROP_PHY_CHAN_SUPPORTED), bytes(range(12, 25)))
        self.assertIsNone(r.get(0x7777))

    def test_out_of_range_channel_is_refused(self):
        r = coprocessor()
        with self.assertLogs("rcp", "ERROR"):
            r.handle(spinel_set(sp.PROP_PHY_CHAN, b"\x19"))
        self.assertEqual(r.channel, 15)
        self.assertEqual([chanspec(12), chanspec(24)], [0x1001, 0x100D])
        with self.assertRaises(ValueError):
            chanspec(25)


class Files(unittest.TestCase):
    def test_firmware_patch_tool(self):
        rng = bytes((k * k * 7 + k // 3) & 0xFF for k in range(60000))
        packed = zlib.compress(rng[5000:9000])
        new = bytearray(rng)
        new[100:104] = b"HOOK"
        new[20000:20300] = rng[40000:40300]                        # moved
        new[30000:30000 + len(packed)] = packed
        patch = fwpatch.make(rng, bytes(new))
        self.assertEqual(fwpatch.apply(rng, patch), bytes(new))
        with self.assertRaises(SystemExit):
            fwpatch.apply(rng[:-1] + b"?", patch)

    def test_generated_table_is_current(self):
        with open(os.path.join(ROOT, "firmware", "ieee802154_lut.h")) as f:
            self.assertEqual(subprocess.check_output(
                [sys.executable, os.path.join(ROOT, "tools", "gen_lut.py")], text=True), f.read())


class Receiver(unittest.TestCase):
    """The firmware's decoder in the simulator."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.sim = os.path.join(cls.tmp.name, "sim")
        subprocess.check_call(["cc", "-O2", "-Wall", "-o", cls.sim,
                               os.path.join(ROOT, "tests", "rx154_sim.c"), "-lm"])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def simulate(self, amplitude, noise, ppm, sign, plain, length=127, count=20):
        out = subprocess.run([self.sim, *map(str, (amplitude, noise, ppm, 75, length, count, sign, plain))],
                             stdout=subprocess.PIPE, text=True).stdout
        ok, late = re.search(r"(\d+)/\d+ decoded.*done (\d+) us", out).groups()
        return int(ok), int(late), out

    def test_decodes_everything_in_time(self):
        # 250: overflows 8 bits, which changes the layout of the packed stream
        for plain in 0, 1:
            for amplitude in 40, 250:
                for ppm in -80, -40, 0, 40, 80:
                    for sign in 1, -1:
                        with self.subTest(plain=plain, amplitude=amplitude, ppm=ppm, sign=sign):
                            ok, late, out = self.simulate(amplitude, 3, ppm, sign, plain)
                            if abs(ppm) <= 40:
                                self.assertEqual(ok, 20, out)
                                self.assertLess(late, 60, out)     # average; later than that, the ACK is late
                            else:
                                # Both crystals at opposite limits of the standard (40 ppm each).
                                # Known weakness, see docs/HARDWARE-NOTES.md.
                                self.assertGreaterEqual(ok, 17, out)

    def test_survives_noise(self):
        for plain in 0, 1:
            ok, late, out = self.simulate(40, 12, 40, 1, plain, count=40)
            self.assertGreaterEqual(ok, 38, out)


if __name__ == "__main__":
    unittest.main()
