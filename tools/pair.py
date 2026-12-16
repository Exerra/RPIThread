#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Pair a Matter-over-Thread device through python-matter-server (the server behind Home
Assistant's Matter integration) running on this Pi.

    rpithread pair CODE [--server HOST:PORT]

CODE is the 11-digit number or the MT:... text of the QR code.  The device must be in pairing
mode and near the Pi, and matter-server must have been started with a Bluetooth adapter
(--bluetooth-adapter 0).

Why not just use the server directly?  Bluetooth and our Thread radio share one antenna, and
the receiver would starve the first seconds of the Bluetooth conversation.  So this pauses the
radio until Bluetooth has connected, and then lets the two take turns.
"""

import argparse
import base64
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time

PAUSE, SHARE = "/run/rpithread/rx-pause", "/run/rpithread/rx-share"
CONNECTED = "Established secure session with Device"
BLUETOOTH_TIME = 35                      # give up waiting for the line above after this


class WebSocket:
    """Just enough of a WebSocket client to need no packages."""

    def __init__(self, host, port):
        self.sock = socket.create_connection((host, port), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET /ws HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                           "Sec-WebSocket-Version: 13\r\n\r\n").encode())
        self.buf = b""
        while b"\r\n\r\n" not in self.buf:
            self._more()
        head, self.buf = self.buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ConnectionError("not a WebSocket server: " + head.split(b"\r\n")[0].decode(errors="replace"))
        self.sock.settimeout(180)

    def _more(self):
        data = self.sock.recv(65536)
        if not data:
            raise ConnectionError("the server closed the connection")
        self.buf += data

    def _take(self, n):
        while len(self.buf) < n:
            self._more()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send(self, opcode, data):
        n, mask = len(data), os.urandom(4)
        size = (bytes([0x80 | n]) if n < 126 else
                struct.pack("!BH", 0x80 | 126, n) if n < 65536 else struct.pack("!BQ", 0x80 | 127, n))
        self.sock.sendall(bytes([0x80 | opcode]) + size + mask + bytes(b ^ mask[i & 3] for i, b in enumerate(data)))

    def _recv(self):
        text = b""
        while True:
            first, n = self._take(2)
            n &= 0x7F
            if n == 126:
                n = struct.unpack("!H", self._take(2))[0]
            elif n == 127:
                n = struct.unpack("!Q", self._take(8))[0]
            data = self._take(n)
            opcode = first & 0x0F
            if opcode == 8:
                raise ConnectionError("the server closed the connection")
            if opcode == 9:              # unanswered pings make the server hang up
                self._send(10, data)
            elif opcode in (0, 1):
                text += data
                if first & 0x80:
                    return json.loads(text)

    def command(self, name, **args):
        """Send a command and wait for its result; events in between are ignored."""
        ident = os.urandom(4).hex()
        self._send(1, json.dumps({"message_id": ident, "command": name, "args": args}).encode())
        while True:
            message = self._recv()
            if message.get("message_id") == ident:
                if "error_code" in message:
                    raise RuntimeError(f"{name}: {message.get('details') or message['error_code']}")
                return message.get("result")


def find_server_container():
    """For watching its log; without it the pause just lasts its full time."""
    out = subprocess.run(["docker", "ps", "--format", "{{.Names}} {{.Image}}"], stdout=subprocess.PIPE, text=True)
    names = [line.split()[0] for line in out.stdout.splitlines() if "matter-server" in line]
    return names[0] if names else None


def give_antenna_to_bluetooth(container, done):
    start = time.monotonic()
    while not done.is_set() and time.monotonic() - start < BLUETOOTH_TIME:
        if container:
            logs = subprocess.run(["docker", "logs", container, "--since", "5s"],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            if CONNECTED.encode() in logs.stdout:
                print("Bluetooth connected; now sharing the antenna with Thread")
                break
        time.sleep(0.3)
    if not done.is_set():
        open(SHARE, "w").close()
    remove(PAUSE)


def remove(path):
    if os.path.exists(path):
        os.unlink(path)


def main():
    parser = argparse.ArgumentParser(description="Pair a Matter device through python-matter-server.")
    parser.add_argument("code", help="11 or 21 digits, or MT:...")
    parser.add_argument("--server", default="127.0.0.1:5580")
    args = parser.parse_args()
    code = args.code if args.code.startswith("MT:") else re.sub(r"[\s-]", "", args.code)
    if not code.startswith("MT:") and not re.fullmatch(r"\d{11}|\d{21}", code):
        sys.exit("that is not a Matter pairing code")
    host, port = args.server.rsplit(":", 1)

    out = subprocess.run(["docker", "exec", "rpithread-otbr", "ot-ctl", "dataset", "active", "-x"],
                         stdout=subprocess.PIPE, text=True).stdout
    dataset = next((line.strip() for line in out.splitlines() if re.fullmatch(r"[0-9a-f]{40,}", line.strip())), None)
    if not dataset:
        sys.exit("the border router has no Thread network; see 'rpithread status'")
    try:
        server = WebSocket(host, int(port))
    except OSError as e:
        sys.exit(f"cannot reach python-matter-server at {args.server} ({e}).\n"
                 "Without it, pair with your phone; see 'Pairing devices' in the README.")
    server._recv()                       # greeting
    server.command("set_thread_dataset", dataset=dataset)

    done = threading.Event()
    open(PAUSE, "w").close()
    watcher = threading.Thread(target=give_antenna_to_bluetooth, args=(find_server_container(), done))
    watcher.start()
    print("Pairing; this takes up to three minutes ...", flush=True)
    try:
        node = server.command("commission_with_code", code=code, network_only=False)
        print(f"Paired: node {node.get('node_id')}. It should now show up in Home Assistant.")
    except (RuntimeError, ConnectionError, socket.timeout) as e:
        sys.exit(f"Pairing failed: {e}\nPut the device into pairing mode again and retry; "
                 "'Pairing devices' in the README lists the usual reasons.")
    finally:
        done.set()
        watcher.join()
        remove(PAUSE)
        remove(SHARE)


if __name__ == "__main__":
    main()
