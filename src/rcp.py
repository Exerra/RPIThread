#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Radio co-processor daemon: makes the Pi's Wi-Fi chip look like a Thread radio dongle.

Opens a pseudo-terminal on which OpenThread's otbr-agent speaks Spinel over HDLC, exactly as
it would with a USB dongle (spinel+hdlc+uart:///dev/pts/N), and carries the requests out
with bcm43455.py.
"""

import argparse
import errno
import hashlib
import json
import logging
import os
import pty
import random
import select
import signal
import struct
import sys
import termios
import threading
import time
import tty

import spinel as sp
from bcm43455 import BCM43455, RX_AUTO_ACK, RX_PROMISCUOUS
from ieee802154 import CHANNELS, MacSecurity, append_fcs, channel_to_freq_mhz

log = logging.getLogger("rcp")

LISTEN_US = 20000                        # one receive window; the next follows at once
ACK_WAIT_US = 2500
# ACK_TIMEOUT | ENERGY_SCAN | TRANSMIT_RETRIES | CSMA_BACKOFF | SLEEP_TO_TX | TRANSMIT_SEC |
# TRANSMIT_TIMING | RECEIVE_TIMING.  OpenThread refuses radios without CSMA_BACKOFF, but there
# is no carrier sensing here, only random back-off between retries; timed transmission and
# reception (used for CSL sleepy devices) are not implemented either.
RADIO_CAPS = 0x00FF
CAPS = (sp.CAP_CONFIG_RADIO, sp.CAP_MAC_RAW, sp.CAP_802_15_4_2450MHZ_OQPSK, sp.CAP_ROLE_ROUTER,
        sp.CAP_ROLE_SLEEPY, sp.CAP_RCP_API_VERSION, sp.CAP_RCP_MIN_HOST_API_VERSION)
GIVE_UP_AFTER = 20.0                     # seconds without a working radio until we exit


def derive_eui64(interface: str) -> bytes:
    """A stable EUI-64 for this machine, from the MAC address of its wired interface."""
    try:
        with open(f"/sys/class/net/{interface}/address") as f:
            mac = bytes.fromhex(f.read().strip().replace(":", ""))
    except OSError:
        mac = b""
    if len(mac) != 6:
        with open("/etc/machine-id", "rb") as f:
            mac = b"\x00" + hashlib.sha256(b"rpithread" + f.read().strip()).digest()[:5]
    return bytes([mac[0] ^ 0x02]) + mac[1:3] + b"\xff\xfe" + mac[3:]


def power_index(dbm: int) -> int:
    """Broadcom's power index (lower is stronger), kept within a moderate range."""
    return max(30, min(75, round(50 - dbm * 1.5)))


class LinkWatch:
    """Notices from the missing acknowledgements that the radio needs another start.

    The radio tests itself when it starts (BCM43455._transmitter_works), but not every bad
    start is caught.  In a good one 75 % or more of all attempts are acknowledged, in a bad one
    a third or none.  Devices that are gone look the same, so restarts become rare quickly."""

    ATTEMPTS, ENOUGH = 30, 0.5
    PAUSE, LONGEST_PAUSE = 30.0, 3600.0  # seconds

    def __init__(self):
        self.recent = []
        self.percent = None              # acknowledged, of the latest full set of attempts
        self.pause, self.not_before = self.PAUSE, 0.0

    def note(self, acked: bool, now: float) -> bool:
        """Count an attempt.  True: restart the radio."""
        self.recent.append(acked)
        if len(self.recent) < self.ATTEMPTS:
            return False
        rate = sum(self.recent) / len(self.recent)
        self.recent.clear()
        self.percent = round(100 * rate)
        if rate >= self.ENOUGH:
            self.pause = self.PAUSE
            return False
        if now < self.not_before:
            return False
        self.not_before = now + self.pause
        self.pause = min(2 * self.pause, self.LONGEST_PAUSE)
        return True


class RadioCoprocessor:
    def __init__(self, run_dir: str, eui64: bytes):
        self.run_dir = run_dir
        self.eui64 = eui64
        self.radio = BCM43455()
        self.security = MacSecurity()
        self.link = LinkWatch()
        self.start_time = time.monotonic()
        self.write_lock = threading.Lock()
        self.stop = threading.Event()
        self.failed = False
        self.tty = self.tty_slave = None
        self.stats = dict.fromkeys(
            ("rx_frames", "rx_damaged", "rx_acks_sent", "rx_frame_starts", "rx_chip_slips", "rx_overruns",
             "tx_frames", "tx_retries", "tx_no_ack", "tx_errors", "tx_late_symbols"), 0)

        self.phy_enabled = False
        self.raw_stream = False
        self.channel = 15
        self.tx_power = 0
        self.cca_threshold = -75
        self.lna_gain = 0
        self.region = 0x5553             # "US"
        self.pan_id = self.short_addr = 0xFFFF
        self.ext_addr = eui64
        self.promiscuous = 0
        self.rx_on_when_idle = True
        self.scan_mask = list(CHANNELS)
        self.scan_state = 0
        self.last_rssi = -90

    def path(self, name: str) -> str:
        return os.path.join(self.run_dir, name)

    def now_us(self) -> int:
        return int((time.monotonic() - self.start_time) * 1_000_000)

    # --- transmitting ----------------------------------------------------------------------

    def transmit(self, tid: int, data: bytes):
        """STREAM_RAW: length, frame, then channel, CSMA back-offs, retries, CSMA-CA enabled,
        header updated, is a retransmission, security processed, ..."""
        try:
            length = struct.unpack("<H", data[:2])[0]
            frame, meta = data[2:2 + length], data[2 + length:]
            if len(frame) < 3:
                raise ValueError("frame too short")
            channel = meta[0] if meta and meta[0] in CHANNELS else self.channel
            retries = min(meta[2], 15) if len(meta) > 2 else 3
            header_updated = len(meta) > 4 and bool(meta[4])
            secured = len(meta) > 6 and bool(meta[6])
            key_index = counter = None
            if secured:
                psdu = append_fcs(frame[:-2])
            else:
                psdu, key_index, counter = self.security.secure(frame, self.ext_addr, header_updated)
            wants_ack = bool(psdu[0] & 0x20)
            # We advertise TRANSMIT_RETRIES, so repeating a frame nobody acknowledged is our job.
            for attempt in range(1 + (retries if wants_ack else 0)):
                if attempt:
                    self.stats["tx_retries"] += 1
                    time.sleep(0.002 + 0.006 * random.random())
                result = self.radio.transmit(psdu, channel, power_index(self.tx_power),
                                             ACK_WAIT_US if wants_ack else 0)
                self.stats["tx_late_symbols"] += result.late_symbols
                if wants_ack and self.link.note(bool(result.ack), time.monotonic()):
                    log.warning("only %d %% of the latest transmissions were acknowledged, restarting the radio",
                                self.link.percent)
                    self.radio.ready = False         # the next use starts it again
                if result.ack:
                    break
            self.channel = channel
        except Exception as e:
            log.error("transmit failed: %s", e)
            self.stats["tx_errors"] += 1
            self.send_status(tid, sp.STATUS_FAILURE)
            return

        self.stats["tx_frames"] += 1
        acked = bool(result.ack)
        log.debug("TX ch=%d len=%d ack=%s tries=%d %s", channel, len(psdu),
                  "-" if not wants_ack else "yes" if acked else "NONE", attempt + 1, psdu[:24].hex())
        filled = key_index is not None
        tail = struct.pack("<BI", key_index, counter) if filled else b""
        if wants_ack and not acked:
            self.stats["tx_no_ack"] += 1
            self.send_status(tid, sp.STATUS_NO_ACK, bytes([0, filled]) + tail)
            return
        pending = acked and bool(result.ack[0] & 0x10)
        ack = sp.pack_radio_frame(result.ack, channel, result.ack_rssi if acked else 0,
                                  result.ack_lqi if acked else 0, self.now_us() if acked else 0)
        self.send_status(tid, sp.STATUS_OK, bytes([pending, filled]) + ack + tail)

    # --- receiving -------------------------------------------------------------------------

    def receive_loop(self):
        """Listen in back-to-back windows.  Bluetooth shares the antenna and only gets it
        between windows, hence two switches in the run directory for pairing over Bluetooth:
        `rx-pause` stops listening, `rx-share` leaves a gap after each window."""
        next_stats = 0.0
        working_at = time.monotonic()
        while not self.stop.is_set():
            if time.monotonic() >= next_stats:
                next_stats = time.monotonic() + 2.0
                self.write_stats()
            if not (self.phy_enabled and self.raw_stream) or self.scan_state or os.path.exists(self.path("rx-pause")):
                working_at = time.monotonic()
                time.sleep(0.05)
                continue
            try:
                found = self.receive_window()
                working_at = time.monotonic()
                if not found:
                    time.sleep(0.015 if os.path.exists(self.path("rx-share")) else 0.001)
            except Exception as e:
                log.error("receive failed: %s", e)
                if time.monotonic() - working_at > GIVE_UP_AFTER:
                    log.error("the radio has stopped working; exiting so that it gets reloaded")
                    self.failed = True
                    self.stop.set()
                time.sleep(0.1)

    def receive_window(self) -> bool:
        flags = RX_AUTO_ACK | (RX_PROMISCUOUS if self.promiscuous else 0)
        rx = self.radio.receive(self.channel, LISTEN_US, flags, self.pan_id, self.short_addr,
                                self.ext_addr, power_index(self.tx_power))
        self.last_rssi = rx.rssi
        self.stats["rx_frame_starts"] += rx.frame_starts
        self.stats["rx_damaged"] += rx.crc_errors
        self.stats["rx_chip_slips"] += rx.slips
        self.stats["rx_overruns"] += rx.overruns
        if not rx.psdu:
            if rx.damaged:
                log.debug("RX damaged len=%d %s", len(rx.damaged), rx.damaged.hex())
            return False
        self.stats["rx_frames"] += 1
        self.stats["rx_acks_sent"] += bool(rx.ack_us)
        # The firmware sets "frame pending" when it acknowledges MAC commands (data polls).
        pending = rx.ack_us and rx.psdu[0] & 7 == 3
        self.send(0, sp.CMD_IS, sp.PROP_STREAM_RAW, sp.pack_radio_frame(
            rx.psdu, self.channel, rx.rssi, rx.lqi, self.now_us(),
            sp.FRAME_FLAG_ACKED_WITH_PENDING if pending else 0))
        log.debug("RX ch=%d len=%d rssi=%d lqi=%d ack after %d us %s", self.channel, len(rx.psdu),
                  rx.rssi, rx.lqi, rx.ack_us, rx.psdu[:20].hex())
        return True

    def measure_rssi(self, channel: int) -> int:
        try:
            return self.radio.receive(channel, 4000, flags=0).rssi
        except Exception as e:
            log.error("measuring channel %d failed: %s", channel, e)
            return -80

    def energy_scan(self):
        for channel in self.scan_mask:
            rssi = self.measure_rssi(channel) if channel in CHANNELS else 127      # 127 = invalid
            self.send(0, sp.CMD_IS, sp.PROP_MAC_ENERGY_SCAN_RESULT, struct.pack("<Bb", channel, rssi))
        self.scan_state = 0
        self.send(0, sp.CMD_IS, sp.PROP_MAC_SCAN_STATE, b"\0")

    # --- Spinel ----------------------------------------------------------------------------

    def send(self, tid: int, cmd: int, prop: int, value: bytes = b""):
        frame = sp.hdlc_encode(bytes([0x80 | tid]) + sp.pack_uint(cmd) + sp.pack_uint(prop) + value)
        with self.write_lock:
            try:
                while frame:
                    frame = frame[os.write(self.tty, frame):]
            except OSError as e:
                log.warning("could not answer the host: %s", e)

    def send_status(self, tid: int, status: int, extra: bytes = b""):
        self.send(tid, sp.CMD_IS, sp.PROP_LAST_STATUS, sp.pack_uint(status) + extra)

    def handle(self, frame: bytes):
        tid = frame[0] & 0x0F
        cmd, pos = sp.unpack_uint(frame, 1)
        if cmd == sp.CMD_NOOP:
            self.send_status(tid, sp.STATUS_OK)
            return
        if cmd == sp.CMD_RESET:
            self.phy_enabled = self.raw_stream = False
            self.scan_state = 0
            self.send_status(0, sp.STATUS_RESET_SOFTWARE)
            return
        prop, pos = sp.unpack_uint(frame, pos)
        value = frame[pos:]
        if cmd == sp.CMD_SET and prop == sp.PROP_STREAM_RAW:
            self.transmit(tid, value)
        elif cmd in (sp.CMD_GET, sp.CMD_SET):
            answer = self.get(prop) if cmd == sp.CMD_GET else self.set(prop, value)
            if answer is None:
                log.info("host %s unknown property 0x%x", "reads" if cmd == sp.CMD_GET else "sets", prop)
                self.send_status(tid, sp.STATUS_PROP_NOT_FOUND)
            else:
                self.send(tid, sp.CMD_IS, prop, answer)
                if prop == sp.PROP_MAC_SCAN_STATE and self.scan_state == 2:
                    threading.Thread(target=self.energy_scan, daemon=True).start()
        elif cmd in (sp.CMD_INSERT, sp.CMD_REMOVE) and prop in (
                sp.PROP_MAC_SRC_MATCH_SHORT_ADDRESSES, sp.PROP_MAC_SRC_MATCH_EXTENDED_ADDRESSES):
            # The table of sleepy children with waiting data.  The firmware does not use it:
            # it answers every data poll with "frame pending", so children just stay awake.
            self.send(tid, sp.CMD_INSERTED if cmd == sp.CMD_INSERT else sp.CMD_REMOVED, prop, value)
        else:
            self.send_status(tid, sp.STATUS_OK)

    def get(self, prop: int):
        """The value of a property, or None if we do not have it."""
        fixed = {
            sp.PROP_PROTOCOL_VERSION: sp.pack_uint(4) + sp.pack_uint(3),
            sp.PROP_NCP_VERSION: b"RPIThread/1.0; BCM43455c0\0",
            sp.PROP_INTERFACE_TYPE: sp.pack_uint(3),
            sp.PROP_VENDOR_ID: sp.pack_uint(0),
            sp.PROP_CAPS: b"".join(map(sp.pack_uint, CAPS)),
            sp.PROP_RCP_API_VERSION: sp.pack_uint(11),
            sp.PROP_RCP_MIN_HOST_API_VERSION: sp.pack_uint(4),
            sp.PROP_RADIO_CAPS: sp.pack_uint(RADIO_CAPS),
            sp.PROP_HWADDR: self.eui64,
            sp.PROP_PHY_CHAN_SUPPORTED: bytes(CHANNELS),
            sp.PROP_PHY_CHAN_PREFERRED: bytes(CHANNELS),
            sp.PROP_PHY_RX_SENSITIVITY: struct.pack("<b", -90),
            sp.PROP_RCP_CSL_ACCURACY: bytes([20]),
            sp.PROP_RCP_CSL_UNCERTAINTY: bytes([20]),
        }
        if prop in fixed:
            return fixed[prop]
        if prop == sp.PROP_PHY_ENABLED:
            return bytes([self.phy_enabled])
        if prop == sp.PROP_PHY_CHAN:
            return bytes([self.channel])
        if prop == sp.PROP_PHY_FREQ:
            return struct.pack("<I", channel_to_freq_mhz(self.channel) * 1000)
        if prop == sp.PROP_PHY_CCA_THRESHOLD:
            return struct.pack("<b", self.cca_threshold)
        if prop == sp.PROP_PHY_TX_POWER:
            return struct.pack("<b", self.tx_power)
        if prop == sp.PROP_PHY_RSSI:
            self.last_rssi = self.measure_rssi(self.channel)
            return struct.pack("<b", self.last_rssi)
        if prop == sp.PROP_PHY_FEM_LNA_GAIN:
            return struct.pack("<b", self.lna_gain)
        if prop == sp.PROP_PHY_REGION_CODE:
            return struct.pack("<H", self.region)
        if prop == sp.PROP_MAC_15_4_LADDR:
            return self.ext_addr
        if prop == sp.PROP_MAC_15_4_SADDR:
            return struct.pack("<H", self.short_addr)
        if prop == sp.PROP_MAC_15_4_PANID:
            return struct.pack("<H", self.pan_id)
        if prop == sp.PROP_MAC_RAW_STREAM_ENABLED:
            return bytes([self.raw_stream])
        if prop == sp.PROP_MAC_PROMISCUOUS_MODE:
            return bytes([self.promiscuous])
        if prop == sp.PROP_MAC_RX_ON_WHEN_IDLE_MODE:
            return bytes([self.rx_on_when_idle])
        if prop == sp.PROP_MAC_SCAN_STATE:
            return bytes([self.scan_state])
        if prop == sp.PROP_RCP_TIMESTAMP:
            return struct.pack("<Q", self.now_us())
        return None

    def set(self, prop: int, value: bytes):
        """Set a property; returns its new value, or None if we do not have it."""
        if prop == sp.PROP_PHY_ENABLED:
            self.phy_enabled = bool(value[0])
        elif prop == sp.PROP_PHY_CHAN:
            if value[0] in CHANNELS:
                self.channel = value[0]
            else:
                log.error("the host wants channel %d, but this radio only reaches 12 to 24", value[0])
        elif prop == sp.PROP_PHY_CCA_THRESHOLD:
            self.cca_threshold = struct.unpack("<b", value[:1])[0]
        elif prop == sp.PROP_PHY_TX_POWER:
            self.tx_power = struct.unpack("<b", value[:1])[0]
        elif prop == sp.PROP_PHY_FEM_LNA_GAIN:
            self.lna_gain = struct.unpack("<b", value[:1])[0]
        elif prop == sp.PROP_PHY_REGION_CODE:
            self.region = struct.unpack("<H", value[:2])[0]
        elif prop == sp.PROP_MAC_15_4_LADDR:
            self.ext_addr = struct.unpack("8s", value[:8])[0]
        elif prop == sp.PROP_MAC_15_4_SADDR:
            self.short_addr = struct.unpack("<H", value[:2])[0]
        elif prop == sp.PROP_MAC_15_4_PANID:
            self.pan_id = struct.unpack("<H", value[:2])[0]
        elif prop == sp.PROP_MAC_RAW_STREAM_ENABLED:
            self.raw_stream = bool(value[0])
        elif prop == sp.PROP_MAC_PROMISCUOUS_MODE:
            self.promiscuous = value[0]
        elif prop == sp.PROP_MAC_RX_ON_WHEN_IDLE_MODE:
            self.rx_on_when_idle = bool(value[0])
        elif prop == sp.PROP_MAC_SCAN_STATE:
            self.scan_state = value[0]
        elif prop == sp.PROP_MAC_SCAN_MASK:
            self.scan_mask = list(value)
            return value
        elif prop == sp.PROP_RCP_MAC_KEY:
            self.set_keys(value)
            return value
        elif prop == sp.PROP_RCP_MAC_FRAME_COUNTER:
            counter = struct.unpack("<I", value[:4])[0]
            only_if_larger = len(value) > 4 and value[4]
            if not only_if_larger or counter > self.security.frame_counter:
                self.security.frame_counter = counter
            return value
        elif prop in (sp.PROP_MAC_SRC_MATCH_SHORT_ADDRESSES, sp.PROP_MAC_SRC_MATCH_EXTENDED_ADDRESSES):
            return b""
        elif prop in (sp.PROP_PHY_CHAN_MAX_POWER, sp.PROP_PHY_CHAN_TARGET_POWER, sp.PROP_MAC_SCAN_PERIOD,
                      sp.PROP_MAC_SRC_MATCH_ENABLED, sp.PROP_MAC_FIXED_RSS, sp.PROP_RCP_ENH_ACK_PROBING):
            return value                 # accepted, without effect
        else:
            return None
        return self.get(prop)

    def set_keys(self, value: bytes):
        """Key ID mode, key index, then the previous, current and next key."""
        keys, pos = [], 2
        for _ in range(3):
            length = struct.unpack("<H", value[pos:pos + 2])[0]
            key = value[pos + 2:pos + 2 + length]
            if len(key) != 16:
                raise ValueError("expected three 16-byte keys")
            keys.append(key)
            pos += 2 + length
        self.security.key_index = value[1]
        self.security.prev_key, self.security.curr_key, self.security.next_key = keys
        log.info("got the network's MAC keys (index %d)", value[1])

    # --- process ---------------------------------------------------------------------------

    def write_stats(self):
        data = {
            "phy_enabled": self.phy_enabled, "channel": self.channel,
            "frequency_mhz": channel_to_freq_mhz(self.channel), "last_rssi_dbm": self.last_rssi,
            "radio_restarts": self.radio.restarts, "tx_acked_percent": self.link.percent, **self.stats, "updated_at": int(time.time()),
        }
        with open(self.path("stats.json.new"), "w") as f:
            json.dump(data, f, indent=2)
        os.replace(self.path("stats.json.new"), self.path("stats.json"))

    def open_tty(self):
        self.tty, self.tty_slave = pty.openpty()     # our slave end stays open: no hang-ups
        for fd in (self.tty, self.tty_slave):
            tty.setraw(fd, termios.TCSANOW)
        name = os.ttyname(self.tty_slave)
        os.chmod(name, 0o600)
        link = self.path("tty")
        if os.path.lexists(link):
            os.unlink(link)
        os.symlink(name, link)
        return name

    def run(self) -> int:
        version = self.radio.version()
        if not version.startswith("rpithread"):
            log.error("the Wi-Fi chip runs some other firmware (%r)", version)
            return 1
        log.info("firmware %s, radio ready on %s", version, self.open_tty())
        receiver = threading.Thread(target=self.receive_loop, daemon=True)
        receiver.start()
        decoder = sp.HdlcDecoder()
        try:
            while not self.stop.is_set():
                if not select.select([self.tty], [], [], 0.2)[0]:
                    continue
                try:
                    data = os.read(self.tty, 4096)
                except OSError as e:
                    if e.errno != errno.EIO:
                        raise
                    time.sleep(0.05)
                    continue
                for frame in decoder.feed(data):
                    try:
                        self.handle(frame)
                    except (ValueError, IndexError, struct.error) as e:
                        log.error("bad request from the host: %s", e)
                        self.send_status(frame[0] & 0x0F, sp.STATUS_FAILURE)
        finally:
            self.stop.set()
            receiver.join(5)             # never leave the chip in the middle of a window
            os.unlink(self.path("tty"))
            self.radio.close()
        return int(self.failed)


def main() -> int:
    parser = argparse.ArgumentParser(description="BCM43455c0 radio co-processor for OpenThread")
    parser.add_argument("--run-dir", default="/run/rpithread", help="for the tty link and statistics")
    parser.add_argument("--interface", default="eth0", help="derive the EUI-64 from its MAC address")
    parser.add_argument("--verbose", action="store_true", help="log every frame")
    args = parser.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, stream=sys.stdout,
                        format="[rcp] %(levelname)s %(message)s")
    os.makedirs(args.run_dir, exist_ok=True)
    rcp = RadioCoprocessor(args.run_dir, derive_eui64(args.interface))
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: rcp.stop.set())
    return rcp.run()


if __name__ == "__main__":
    sys.exit(main())
