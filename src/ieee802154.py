# SPDX-License-Identifier: GPL-3.0-only
"""The parts of the IEEE 802.15.4 MAC that run on the host: checksum, channels, encryption."""

import ctypes
import struct

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESCCM
except ImportError:                 # e.g. Home Assistant OS without python-cryptography
    class AESCCM:
        """The tiny part of cryptography's AESCCM API we use, through OpenSSL's libcrypto."""

        _SET_IVLEN, _GET_TAG, _SET_TAG = 0x9, 0x10, 0x11
        _lib = None

        @classmethod
        def _crypto(cls):
            if cls._lib is None:
                last = None
                for name in ("libcrypto.so.3", "libcrypto.so"):
                    try:
                        lib = ctypes.CDLL(name)
                        break
                    except OSError as e:
                        last = e
                else:
                    raise RuntimeError("neither cryptography nor libcrypto is available") from last
                lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
                lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
                lib.EVP_aes_128_ccm.restype = ctypes.c_void_p
                for fn in (lib.EVP_EncryptInit_ex, lib.EVP_DecryptInit_ex):
                    fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                   ctypes.c_void_p, ctypes.c_void_p]
                    fn.restype = ctypes.c_int
                lib.EVP_CIPHER_CTX_ctrl.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                                    ctypes.c_int, ctypes.c_void_p]
                lib.EVP_CIPHER_CTX_ctrl.restype = ctypes.c_int
                for fn in (lib.EVP_EncryptUpdate, lib.EVP_DecryptUpdate):
                    fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                   ctypes.POINTER(ctypes.c_int), ctypes.c_void_p, ctypes.c_int]
                    fn.restype = ctypes.c_int
                for fn in (lib.EVP_EncryptFinal_ex, lib.EVP_DecryptFinal_ex):
                    fn.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
                    fn.restype = ctypes.c_int
                cls._lib = lib
            return cls._lib

        def __init__(self, key: bytes, tag_length: int = 16):
            if len(key) != 16 or not 4 <= tag_length <= 16 or tag_length % 2:
                raise ValueError("invalid AES-CCM parameters")
            self.key, self.tag_length = bytes(key), tag_length

        def encrypt(self, nonce: bytes, data: bytes, associated_data: bytes) -> bytes:
            lib = self._crypto()
            ctx = lib.EVP_CIPHER_CTX_new()
            if not ctx:
                raise MemoryError
            try:
                outl = ctypes.c_int()
                key = ctypes.create_string_buffer(self.key, 16)
                iv = ctypes.create_string_buffer(nonce, len(nonce))
                if lib.EVP_EncryptInit_ex(ctx, lib.EVP_aes_128_ccm(), None, None, None) != 1 or \
                   lib.EVP_CIPHER_CTX_ctrl(ctx, self._SET_IVLEN, len(nonce), None) != 1 or \
                   lib.EVP_CIPHER_CTX_ctrl(ctx, self._SET_TAG, self.tag_length, None) != 1 or \
                   lib.EVP_EncryptInit_ex(ctx, None, None, key, iv) != 1 or \
                   lib.EVP_EncryptUpdate(ctx, None, ctypes.byref(outl), None, len(data)) != 1:
                    raise ValueError("AES-CCM encrypt setup failed")
                if associated_data:
                    aad = ctypes.create_string_buffer(associated_data, len(associated_data))
                    if lib.EVP_EncryptUpdate(ctx, None, ctypes.byref(outl), aad,
                                             len(associated_data)) != 1:
                        raise ValueError("AES-CCM encrypt failed")
                out = ctypes.create_string_buffer(len(data) + 16)
                n = 0
                if data:
                    plain = ctypes.create_string_buffer(data, len(data))
                    if lib.EVP_EncryptUpdate(ctx, out, ctypes.byref(outl), plain, len(data)) != 1:
                        raise ValueError("AES-CCM encrypt failed")
                    n = outl.value
                final = ctypes.create_string_buffer(16)
                if lib.EVP_EncryptFinal_ex(ctx, final, ctypes.byref(outl)) != 1:
                    raise ValueError("AES-CCM encrypt failed")
                tag = ctypes.create_string_buffer(self.tag_length)
                if lib.EVP_CIPHER_CTX_ctrl(ctx, self._GET_TAG, self.tag_length, tag) != 1:
                    raise ValueError("AES-CCM encrypt failed")
                return out.raw[:n] + tag.raw[:self.tag_length]
            finally:
                lib.EVP_CIPHER_CTX_free(ctx)

        def decrypt(self, nonce: bytes, data: bytes, associated_data: bytes) -> bytes:
            if len(data) < self.tag_length:
                raise ValueError("AES-CCM tag is missing")
            payload, tag = data[:-self.tag_length], data[-self.tag_length:]
            lib = self._crypto()
            ctx = lib.EVP_CIPHER_CTX_new()
            if not ctx:
                raise MemoryError
            try:
                outl = ctypes.c_int()
                key = ctypes.create_string_buffer(self.key, 16)
                iv = ctypes.create_string_buffer(nonce, len(nonce))
                tagbuf = ctypes.create_string_buffer(tag, self.tag_length)
                if lib.EVP_DecryptInit_ex(ctx, lib.EVP_aes_128_ccm(), None, None, None) != 1 or \
                   lib.EVP_CIPHER_CTX_ctrl(ctx, self._SET_IVLEN, len(nonce), None) != 1 or \
                   lib.EVP_CIPHER_CTX_ctrl(ctx, self._SET_TAG, self.tag_length, tagbuf) != 1 or \
                   lib.EVP_DecryptInit_ex(ctx, None, None, key, iv) != 1 or \
                   lib.EVP_DecryptUpdate(ctx, None, ctypes.byref(outl), None, len(payload)) != 1:
                    raise ValueError("AES-CCM decrypt setup failed")
                if associated_data:
                    aad = ctypes.create_string_buffer(associated_data, len(associated_data))
                    if lib.EVP_DecryptUpdate(ctx, None, ctypes.byref(outl), aad,
                                             len(associated_data)) != 1:
                        raise ValueError("AES-CCM decrypt failed")
                out = ctypes.create_string_buffer(len(payload) + 16)
                n = 0
                if payload:
                    cipher = ctypes.create_string_buffer(payload, len(payload))
                    if lib.EVP_DecryptUpdate(ctx, out, ctypes.byref(outl), cipher, len(payload)) != 1:
                        raise ValueError("AES-CCM decrypt failed")
                    n = outl.value
                final = ctypes.create_string_buffer(16)
                if lib.EVP_DecryptFinal_ex(ctx, final, ctypes.byref(outl)) != 1:
                    raise ValueError("AES-CCM authentication failed")
                return out.raw[:n]
            finally:
                lib.EVP_CIPHER_CTX_free(ctx)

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
