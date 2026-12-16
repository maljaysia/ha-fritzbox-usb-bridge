"""AURA (FRITZ!Box USB-Fernanschluss) data-channel framing, and the serial framings the bridge checks
passively: Spinel/HDLC (Thread), Z-Wave Serial API, and the Zigbee protocols EZSP/ASH, Z-Stack and deCONZ.

Wire format (little-endian), see docs/PROTOCOL.md:
  header: u16 len (incl. header) | u16 type | u16 tag | u16 status
  endpoint messages add a pipe byte at offset 8; data starts at offset 9.
  pipe byte = (bmAttributes & 3) << 4 | bEndpointAddress   (bulk OUT 0x01 -> 0x21, bulk IN 0x81 -> 0xA1)
  replies use type | 0x8000 and echo the tag.
"""
import binascii
import socket
import struct

PORT = 2066
T_HELLO = 0x0300
T_CANCEL = 0x0303
T_RESET_DEVICE = 0x0304
T_SET_CONFIG = 0x0305
T_SET_INTERFACE = 0x0306
T_NOOP = 0x03FF
T_CONTROL = 0x0401
T_BULK_OUT = 0x0402
T_BULK_IN = 0x0403
T_EP_RESET = 0x0406
T_EP_ABORT = 0x0407
REPLY = 0x8000
NO_TAG = 0xFFFF

ST_OK, ST_MORE, ST_USB_ERROR, ST_CANCELLED, ST_NOT_FOUND = 0x0, 0x1, 0x11, 0x12, 0x13
MAX_BULK_IN = 4096  # box bug: queued bulk IN requests are not clamped; stay below 0x2000


def pipe(ep_addr, attrs):
    return ((attrs & 3) << 4) | ep_addr


def msg(mtype, tag=NO_TAG, status=0, body=b""):
    return struct.pack("<HHHH", 8 + len(body), mtype, tag, status) + body


class Msg:
    __slots__ = ("type", "tag", "status", "body", "raw")

    def __init__(self, raw):
        self.raw = raw
        _, self.type, self.tag, self.status = struct.unpack_from("<HHHH", raw)
        self.body = raw[8:]

    @property
    def data(self):
        """Payload of an endpoint message (after the pipe byte)."""
        return self.body[1:]

    def __repr__(self):
        return f"<type=0x{self.type:04x} tag=0x{self.tag:04x} status=0x{self.status:x} len={len(self.raw)}>"


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError(f"connection closed after {len(buf)}/{n} bytes")
        buf += chunk
    return bytes(buf)


def recv_msg(sock):
    hdr = recv_exact(sock, 8)
    length = struct.unpack_from("<H", hdr)[0]
    if length < 8:
        raise ValueError(f"bad length {length}")
    return Msg(hdr + (recv_exact(sock, length - 8) if length > 8 else b""))


def hello():
    return msg(T_HELLO, body=struct.pack("<H", 0x0101))


def parse_hello_ack(m):
    if m.type != T_HELLO | REPLY or m.status != 0 or len(m.raw) < 36:
        raise ValueError(f"unexpected hello reply {m!r}")
    version = struct.unpack_from("<H", m.raw, 8)[0]
    devdesc = m.raw[10:28]
    dev_id, max_out, max_ctrl = struct.unpack_from("<IHH", m.raw, 28)
    return {"version": version, "devdesc": devdesc, "id": dev_id, "max_out": max_out, "max_ctrl": max_ctrl}


def control(tag, bm, breq, wvalue, windex, wlength, out_data=b""):
    return msg(T_CONTROL, tag, body=b"\x00" + struct.pack("<BBHHH", bm, breq, wvalue, windex, wlength) + out_data)


def bulk_out(tag, pipe_byte, data, more=False):
    return msg(T_BULK_OUT, tag, ST_MORE if more else 0, bytes([pipe_byte]) + data)


def bulk_in(tag, pipe_byte, length=MAX_BULK_IN):
    return msg(T_BULK_IN, tag, body=bytes([pipe_byte]) + struct.pack("<I", length))


def ep_reset(tag, pipe_byte):
    return msg(T_EP_RESET, tag, body=bytes([pipe_byte]))


def ep_abort(tag, pipe_byte):
    return msg(T_EP_ABORT, tag, body=bytes([pipe_byte]))


def set_config(tag, value):
    return msg(T_SET_CONFIG, tag, body=bytes([value]))


def connect(box, timeout=15):
    s = socket.create_connection((box, PORT), timeout=timeout)
    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return s


# ---- Spinel over HDLC-lite (as used by OpenThread RCPs on a UART/CDC link) ----
HDLC_FLAG, HDLC_ESC = 0x7E, 0x7D
HDLC_ESCAPED = {0x7E, 0x7D, 0x11, 0x13, 0xF8}


def _fcs16(data):
    fcs = 0xFFFF
    for b in data:
        fcs ^= b
        for _ in range(8):
            fcs = (fcs >> 1) ^ 0x8408 if fcs & 1 else fcs >> 1
    return fcs ^ 0xFFFF


def hdlc_encode(payload):
    raw = payload + struct.pack("<H", _fcs16(payload))
    out = bytearray([HDLC_FLAG])
    for b in raw:
        if b in HDLC_ESCAPED:
            out += bytes([HDLC_ESC, b ^ 0x20])
        else:
            out.append(b)
    out.append(HDLC_FLAG)
    return bytes(out)


class HdlcDecoder:
    def __init__(self):
        self.buf = bytearray()
        self.esc = False

    def feed(self, data):
        frames = []
        for b in data:
            if b == HDLC_FLAG:
                if len(self.buf) >= 3:
                    body, fcs = bytes(self.buf[:-2]), struct.unpack("<H", self.buf[-2:])[0]
                    frames.append((body, _fcs16(body) == fcs))
                self.buf.clear()
                self.esc = False
            elif b == HDLC_ESC:
                self.esc = True
            else:
                self.buf.append(b ^ 0x20 if self.esc else b)
                self.esc = False
        return frames


def spinel_packed_uint(v):
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        out.append(b | (0x80 if v else 0))
        if not v:
            return bytes(out)


def spinel_unpack_uint(b, i=0):
    v = shift = 0
    while True:
        c = b[i]
        i += 1
        v |= (c & 0x7F) << shift
        shift += 7
        if not c & 0x80:
            return v, i


SPINEL_CMD_PROP_VALUE_GET, SPINEL_CMD_PROP_VALUE_IS = 2, 6
SPINEL_PROP_PROTOCOL_VERSION, SPINEL_PROP_NCP_VERSION, SPINEL_PROP_RCP_API_VERSION = 1, 2, 0xB0


def spinel_get(tid, prop):
    return bytes([0x80 | (tid & 0x0F), SPINEL_CMD_PROP_VALUE_GET]) + spinel_packed_uint(prop)


# ---- Z-Wave Serial API framing (SOF LEN TYPE CMD payload CHK, plus single-byte ACK/NAK/CAN) ----
ZW_SOF, ZW_ACK, ZW_NAK, ZW_CAN = 0x01, 0x06, 0x15, 0x18
ZW_REQUEST, ZW_RESPONSE = 0x00, 0x01


def zwave_checksum(body):
    """XOR of LEN..last payload byte, inverted."""
    c = 0xFF
    for b in body:
        c ^= b
    return c


def zwave_frame(cmd, payload=b"", ftype=ZW_REQUEST):
    body = bytes([len(payload) + 3, ftype, cmd]) + payload
    return bytes([ZW_SOF]) + body + bytes([zwave_checksum(body)])


class ZwaveDecoder:
    """Passive check of a Z-Wave Serial API byte stream.

    feed() returns (kind, ok, raw) tuples, with kind one of frame / ack / nak / can / junk.
    A data frame with a bad checksum is reported as ("frame", False, ...) and skipped whole, as Z-Wave JS does.
    """

    MAX_BUF = 1024

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        b = self.buf
        b += data
        out, i = [], 0
        while i < len(b):
            c = b[i]
            if c == ZW_SOF:
                if i + 1 >= len(b):
                    break                       # need LEN
                n = b[i + 1]
                if n < 3:
                    out.append(("junk", False, bytes(b[i:i + 1])))
                    i += 1
                    continue
                if i + n + 2 > len(b):
                    break                       # frame incomplete
                frame = bytes(b[i:i + n + 2])
                if zwave_checksum(frame[1:-1]) == frame[-1]:
                    out.append(("frame", True, frame))
                    i += n + 2
                else:
                    out.append(("frame", False, frame))
                    i += n + 2                  # skip it whole, like the Z-Wave JS parser (which NAKs it)
            elif c in (ZW_ACK, ZW_NAK, ZW_CAN):
                out.append(({ZW_ACK: "ack", ZW_NAK: "nak", ZW_CAN: "can"}[c], True, bytes([c])))
                i += 1
            else:
                out.append(("junk", False, bytes([c])))
                i += 1
        del b[:i]
        if len(b) > self.MAX_BUF:               # a "frame" that never completes: drop it
            out.append(("junk", False, bytes(b)))
            b.clear()
        return out


# ---- Zigbee sticks. Their feed() returns ("frame", ok, raw) tuples, plus ("junk", False, raw) for bytes
# outside any frame. Written from the protocol specifications; no stick has been checked with them yet. ----

# EZSP over ASH (Silicon Labs UG101): frames end with a flag byte, six reserved bytes are escaped, and a
# CRC-CCITT (initial value 0xFFFF, big-endian) covers control byte and data. Cancel drops the frame in
# progress, Substitute marks it broken, XON/XOFF are flow control and not part of any frame.
ASH_FLAG, ASH_ESC, ASH_XON, ASH_XOFF, ASH_SUB, ASH_CANCEL = 0x7E, 0x7D, 0x11, 0x13, 0x18, 0x1A
ASH_RESERVED = {ASH_FLAG, ASH_ESC, ASH_XON, ASH_XOFF, ASH_SUB, ASH_CANCEL}


def ash_frame(body):
    raw = body + struct.pack(">H", binascii.crc_hqx(body, 0xFFFF))
    out = bytearray()
    for b in raw:
        out += bytes([ASH_ESC, b ^ 0x20]) if b in ASH_RESERVED else bytes([b])
    out.append(ASH_FLAG)
    return bytes(out)


class AshDecoder:
    MAX_BUF = 512                               # an ASH frame has at most 128 data bytes

    def __init__(self):
        self.buf = bytearray()
        self.esc = self.broken = False

    def feed(self, data):
        out = []
        for b in data:
            if b == ASH_FLAG:
                if self.broken or 0 < len(self.buf) < 3:
                    out.append(("frame", False, bytes(self.buf)))
                elif self.buf:
                    body, crc = bytes(self.buf[:-2]), struct.unpack(">H", self.buf[-2:])[0]
                    out.append(("frame", binascii.crc_hqx(body, 0xFFFF) == crc, bytes(self.buf)))
                self.buf.clear()
                self.esc = self.broken = False
            elif b == ASH_CANCEL:
                self.buf.clear()
                self.esc = self.broken = False
            elif b in (ASH_XON, ASH_XOFF):
                continue
            elif b == ASH_SUB:
                self.broken = True
            elif b == ASH_ESC:
                self.esc = True
            else:
                self.buf.append(b ^ 0x20 if self.esc else b)
                self.esc = False
                if len(self.buf) > self.MAX_BUF:
                    self.buf.clear()
                    self.broken = True
        return out


# Z-Stack MT (Texas Instruments ZNP): SOF 0xFE, length (at most 250), two command bytes, payload, and the
# XOR of length, command bytes and payload.
ZNP_SOF, ZNP_MAX_LEN = 0xFE, 250


def znp_fcs(body):
    x = 0
    for b in body:
        x ^= b
    return x


def znp_frame(cmd0, cmd1, payload=b""):
    body = bytes([len(payload), cmd0, cmd1]) + payload
    return bytes([ZNP_SOF]) + body + bytes([znp_fcs(body)])


class ZnpDecoder:
    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        b = self.buf
        b += data
        out, i = [], 0
        while i < len(b):
            if b[i] != ZNP_SOF:
                j = b.find(ZNP_SOF, i)
                j = len(b) if j < 0 else j
                out.append(("junk", False, bytes(b[i:j])))
                i = j
                continue
            if i + 1 >= len(b):
                break                           # need the length
            n = b[i + 1]
            if n > ZNP_MAX_LEN:
                out.append(("frame", False, bytes(b[i:i + 2])))
                i += 1
                continue
            end = i + n + 5                     # SOF, length, 2 command bytes, payload, FCS
            if end > len(b):
                break                           # frame incomplete
            frame = bytes(b[i:end])
            ok = znp_fcs(frame[1:-1]) == frame[-1]
            out.append(("frame", ok, frame))
            i = end if ok else i + 1            # after a bad frame, look for the next SOF inside it
        del b[:i]
        return out


# deCONZ serial protocol (dresden elektronik ConBee): SLIP framing (END 0xC0, ESC 0xDB) around a frame and
# a 16-bit checksum, little-endian: the two's complement of the sum of the frame's bytes.
SLIP_END, SLIP_ESC, SLIP_ESC_END, SLIP_ESC_ESC = 0xC0, 0xDB, 0xDC, 0xDD


def deconz_frame(body):
    raw = body + struct.pack("<H", -sum(body) & 0xFFFF)
    out = bytearray([SLIP_END])
    for b in raw:
        out += {SLIP_END: bytes([SLIP_ESC, SLIP_ESC_END]), SLIP_ESC: bytes([SLIP_ESC, SLIP_ESC_ESC])}.get(b, bytes([b]))
    out.append(SLIP_END)
    return bytes(out)


class DeconzDecoder:
    MAX_BUF = 1024

    def __init__(self):
        self.buf = bytearray()
        self.esc = self.broken = False

    def feed(self, data):
        out = []
        for b in data:
            if b == SLIP_END:
                if self.broken or 0 < len(self.buf) < 4:
                    out.append(("frame", False, bytes(self.buf)))
                elif self.buf:
                    body, chk = bytes(self.buf[:-2]), struct.unpack("<H", self.buf[-2:])[0]
                    out.append(("frame", -sum(body) & 0xFFFF == chk, bytes(self.buf)))
                self.buf.clear()
                self.esc = self.broken = False
            elif self.esc:
                self.esc = False
                if b in (SLIP_ESC_END, SLIP_ESC_ESC):
                    self.buf.append(SLIP_END if b == SLIP_ESC_END else SLIP_ESC)
                else:
                    self.broken = True
            elif b == SLIP_ESC:
                self.esc = True
            else:
                self.buf.append(b)
                if len(self.buf) > self.MAX_BUF:
                    self.buf.clear()
                    self.broken = True
        return out
