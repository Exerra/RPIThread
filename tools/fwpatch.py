#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Make and apply firmware/rpithread.fwpatch.

    fwpatch.py make  ORIGINAL PATCHED > rpithread.fwpatch
    fwpatch.py apply ORIGINAL PATCH OUTPUT

Broadcom's firmware may not be redistributed by us, so the repository only holds what we add
to it.  Parts that the Nexmon build moves around or compresses are described by where they
are found in the original.  A patch is text, one operation per line:

    copy OFFSET LENGTH           bytes of the original
    zlib OFFSET LENGTH SIZE      bytes of the original, compressed (SIZE = result)
    data BASE64                  our own bytes
"""
import base64
import hashlib
import sys
import zlib

MAGIC = "rpithread-fwpatch 1"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def find_compressed(orig, new, at):
    """If a zlib stream of a piece of the original starts at new[at], return (offset, length, size)."""
    if new[at:at + 2] != b"\x78\x9c":
        return None
    d = zlib.decompressobj()
    try:
        plain = d.decompress(new[at:])
    except zlib.error:
        return None
    size = len(new) - at - len(d.unused_data)
    where = orig.find(plain) if len(plain) > 1024 else -1
    if where < 0 or zlib.compress(plain) != new[at:at + size]:
        return None
    return where, len(plain), size


def find_copy(orig, new, at):
    """Where does the original have what new[at:] starts with?  Same place first, then moved."""
    def common(offset):
        n = 0
        while at + n < len(new) and offset + n < len(orig) and orig[offset + n] == new[at + n]:
            n += 1
        return n

    n = common(at)
    if n >= 16 or (n and at + n == len(new)):
        return at, n
    key = new[at:at + 16]
    best, offset = (0, 0), orig.find(key) if len(set(key)) > 2 else -1
    while offset >= 0:
        best = max(best, (common(offset), offset))
        offset = orig.find(key, offset + 1)
    return best[1], best[0]


def make(orig, new):
    if len(orig) != len(new):
        raise SystemExit("the two files must have the same size")
    ops, pos, pending = [], 0, bytearray()

    def flush():
        if pending:
            ops.append("data " + base64.b64encode(bytes(pending)).decode())
            pending.clear()

    while pos < len(new):
        packed = find_compressed(orig, new, pos)
        if packed:
            flush()
            ops.append("zlib %d %d %d" % packed)
            pos += packed[2]
            continue
        offset, length = find_copy(orig, new, pos)
        if length:
            flush()
            ops.append(f"copy {offset} {length}")
            pos += length
        else:
            pending.append(new[pos])
            pos += 1
    flush()
    return "\n".join([MAGIC, f"original {sha(orig)}", f"result {sha(new)}", *ops]) + "\n"


def apply(orig, patch):
    lines = patch.splitlines()
    if lines[0] != MAGIC:
        raise SystemExit("not a patch of a version this tool knows")
    if lines[1].split()[1] != sha(orig):
        raise SystemExit("this patch is for a different original firmware")
    out = bytearray()
    for line in lines[3:]:
        op, *args = line.split()
        if op == "data":
            out += base64.b64decode(args[0])
            continue
        offset, length = int(args[0]), int(args[1])
        piece = orig[offset:offset + length]
        if op == "zlib":
            piece = zlib.compress(piece)
            if len(piece) != int(args[2]):
                raise SystemExit("this system's zlib compresses differently (zlib-ng?); run "
                                 "this step with a Python that uses the standard zlib")
        out += piece
    if sha(out) != lines[2].split()[1]:
        raise SystemExit("the result is not the expected firmware")
    return bytes(out)


def main():
    if len(sys.argv) == 4 and sys.argv[1] == "make":
        with open(sys.argv[2], "rb") as a, open(sys.argv[3], "rb") as b:
            orig, new = a.read(), b.read()
        patch = make(orig, new)
        assert apply(orig, patch) == new
        sys.stdout.write(patch)
    elif len(sys.argv) == 5 and sys.argv[1] == "apply":
        with open(sys.argv[2], "rb") as a, open(sys.argv[3]) as b:
            result = apply(a.read(), b.read())
        with open(sys.argv[4], "wb") as f:
            f.write(result)
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main()
