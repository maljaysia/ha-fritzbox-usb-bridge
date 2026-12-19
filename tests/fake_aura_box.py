#!/usr/bin/env python3
"""Fake FRITZ!Box AURA endpoint for offline tests of aura_bridge.py: SOAP on :49000, data plane on :2066.

Emulates one device with the request/response behaviour the bridge relies on: a Thread RCP on CDC-ACM, esp32c6
or nrf52840 (which, like the nRF OpenThread firmware, ignores the host until DTR is set), or a Z-Wave controller
behind a UART bridge: cp2102n, ft232r or ch340. Those answer Z-Wave Serial API requests only once the UART is set
up like Linux does it (115200 baud, 8N1, no handshake). The ft232r puts its
2 status bytes in front of every 64-byte packet and splits replies into partial chunks, as the box may.
Every event is logged as a JSON line on stdout.
This is a test double, not a protocol reference: see docs/PROTOCOL.md for the real box.

usage: fake_aura_box.py --ip 127.0.0.3 --profile cp2102n
Tests import it and replace ev() to collect the events.
"""
import argparse
import asyncio
import json
import struct
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "aura_bridge"))
import aura_proto as P  # noqa: E402

ESP_CFG = bytes.fromhex(
    "090262000301 00c0fa080b00020202000009040000010202000005240010010424020205240600010524010301"
    "0705820340000109040100020a020000070501024000010705810240000109040200 02ffff01000705020240000107058302400001"
    .replace(" ", ""))
NRF_DEV = bytes.fromhex("12010002000000401519feca000101020301")             # nRF52840 OpenThread RCP, USB build
NRF_CFG = bytes.fromhex("09024b00020100a032" "080b000202020000"
                        "090400000102020000" "0524001001" "0524010301" "04240202" "0524060001" "07058203400010"
                        "0904010002 0a0000 00".replace(" ", "") + "07058102400000" "07050102400000")
CP_DEV = bytes.fromhex("1201000200000040c41060ea000101020301")
CP_CFG = bytes.fromhex("0902200001010080320904000002ff0000000705020240000007058202400000")
FT_DEV = bytes.fromhex("120100020000000803040160000601020301")              # FT232R, bcdDevice 0x0600
FT_CFG = bytes.fromhex("09022000010100a02d0904000002ffffff020705810240000007050202400000")
CH_DEV = bytes.fromhex("12011001ff000008861a2375640200020001")              # CH340, bcdDevice 0x0264
CH_CFG = bytes.fromhex("090227000101008031" "0904000003ff010200" "07058202200000" "07050202200000"
                       "07058103080001")
PROFILES = {
    "esp32c6": dict(hw="0x303A;0x1001;0x0102", serial="00:11:22:33:44:55", name="USB JTAG/serial debug unit",
                    manufacturer="Espressif",
                    dev=bytes.fromhex("12010002ef0201403a3001100101010203 01".replace(" ", "")), cfg=ESP_CFG,
                    out=0x21, inp=0xA1, uart=None),
    "nrf52840": dict(hw="0x1915;0xCAFE;0x0100", serial="0123456789AB", name="nRF528xx OpenThread Device",
                     manufacturer="Nordic Semiconductor", dev=NRF_DEV, cfg=NRF_CFG, out=0x21, inp=0xA1, uart=None,
                     needs_dtr=True),
    "cp2102n": dict(hw="0x10C4;0xEA60;0x0100", serial="0123456789abcdef0123456789abcdef",
                    name="CP2102N USB to UART Bridge Controller", manufacturer="Silicon Labs", dev=CP_DEV, cfg=CP_CFG,
                    out=0x22, inp=0xA2, uart="cp210x"),
    "ft232r": dict(hw="0x0403;0x6001;0x0600", serial="FTSIM001", name="FT232R USB UART", manufacturer="FTDI",
                   dev=FT_DEV, cfg=FT_CFG, out=0x22, inp=0xA1, uart="ftdi"),
    "ch340": dict(hw="0x1A86;0x7523;0x0264", serial="", name="USB Serial", manufacturer="", dev=CH_DEV, cfg=CH_CFG,
                  out=0x22, inp=0xA2, uart="ch34x", chunk=32),
}
FT_STATUS = b"\x31\x60"        # modem status (CTS, DSR), line status (transmitter empty)


def ev(**kw):
    print(json.dumps(kw), flush=True)


class Box:
    def __init__(self, a):
        self.a = a
        self.p = PROFILES[a.profile]
        self.status, self.client_ip = "0", ""
        self.waiting = None       # data connection that sent HELLO, waiting for ConnectDevice
        self.bound = None
        self.pending_in = []
        self.out_buf = bytearray()
        self.uart = {"enabled": False, "baud": None, "line": None, "flow": None, "mhs": None,   # cp210x
                     "reset": False, "latency": None, "data": None, "mctrl": None,             # ftdi (+ baud, flow)
                     "version": False, "init": False, "regs": {}}                              # ch34x
        self.cdc_lines = 0        # SET_CONTROL_LINE_STATE: bit 0 DTR, bit 1 RTS
        self.zw = P.ZwaveDecoder()
        self.hdlc = P.HdlcDecoder()

    # ---- SOAP ----
    async def soap(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            hdrs = dict(line.split(": ", 1) for line in head.decode().split("\r\n")[1:] if ": " in line)
            n = int(hdrs.get("Content-Length", hdrs.get("content-length", "0")))
            await reader.readexactly(n)
            action = hdrs.get("SOAPAction", hdrs.get("Soapaction", "")).strip('"').split("#")[-1]
            peer = writer.get_extra_info("peername")[0]
            ev(ev="soap", action=action)
            out = {}
            if action == "GetListInfo":
                out = {"NewNumber": 1}
            elif action in ("GetDeviceByIndex", "GetDeviceByHandle"):
                out = {"NewDeviceHandle": 7, "NewName": self.p["name"], "NewHardwareId": self.p["hw"],
                       "NewSerialNumber": self.p["serial"], "NewManufacturer": self.p["manufacturer"],
                       "NewStatus": self.status, "NewClientIP": self.client_ip}
            elif action == "ConnectDevice":
                self.status, self.client_ip = "1", peer
                if self.waiting is not None:
                    self.bound, self.waiting = self.waiting, None
                    dev_id, max_out, max_ctrl = 1, 8192, 1024
                    body = struct.pack("<H", 0x0101) + self.p["dev"] + struct.pack("<IHH", dev_id, max_out, max_ctrl)
                    self.bound.write(P.msg(P.T_HELLO | P.REPLY, P.NO_TAG, 0, body))
            elif action == "DisconnectDevice":
                self.status, self.client_ip = "0", ""
                if self.bound is not None:
                    self.bound.close()
                    self.bound = None
            xml = "".join(f"<{k}>{v}</{k}>" for k, v in out.items())
            resp = f"<s:Envelope><s:Body><u:{action}Response>{xml}</u:{action}Response></s:Body></s:Envelope>"
            writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: text/xml\r\nContent-Length: {len(resp)}\r\n"
                         f"Connection: close\r\n\r\n{resp}".encode())
            await writer.drain()
        finally:
            writer.close()

    # ---- device models ----
    def uart_ok(self):
        """Set up for 115200 8N1 without handshake, in the chip's own terms (values written out, not computed)."""
        u, kind = self.uart, self.p["uart"]
        if kind == "cp210x":
            return (u["enabled"] and u["baud"] == 115200 and u["line"] == 0x0800 and u["flow"] is not None
                    and not u["flow"][0] & 0x08)
        if kind == "ftdi":      # FT232R: divisor 26 (48 MHz / 16 / 26 = 115384 baud)
            return u["reset"] and u["data"] == 0x0008 and u["baud"] == (0x001A, 0) and u["flow"] == 0
        if kind == "ch34x":     # prescaler 3 | bit 7, divisor 0x100 - 52, LCR 0xC3
            return u["version"] and u["init"] and u["regs"].get(0x12) == 0x83 and u["regs"].get(0x13) == 0xCC \
                and u["regs"].get(0x18) == 0xC3
        return True

    def device_input(self, data):
        if self.p["uart"]:
            u = self.uart
            if not self.uart_ok():
                ev(ev="uart-misconfigured", uart={k: v for k, v in u.items() if k != "flow"},
                   flow=None if u["flow"] is None else [hex(x) for x in u["flow"]])
                self.out_buf += b"\xff\x00\xaa"       # what a wrong baud rate would look like
                return
            for kind, ok, raw in self.zw.feed(data):
                if kind == "frame" and ok and raw[2] == P.ZW_REQUEST:
                    cmd = raw[3]
                    payload = {0x15: b"Z-Wave 7.18\x00\x07",
                               0x07: bytes([1, 18]) + struct.pack(">HHH", 0x027A, 0x0004, 0x0610) + bytes(32),
                               0x20: bytes.fromhex("c0ffee4201")}.get(cmd)
                    ev(ev="zwave-request", cmd=hex(cmd))
                    self.out_buf += bytes([P.ZW_ACK])
                    if payload is not None:
                        self.out_buf += P.zwave_frame(cmd, payload, P.ZW_RESPONSE)
            if self.p["uart"] == "ftdi" and self.out_buf and self.pending_in and self.bound is not None:
                tag = self.pending_in.pop(0)    # a status-only packet, as the chip sends when its latency timer ends
                self.bound.write(P.msg(P.T_BULK_IN | P.REPLY, tag, P.ST_OK, bytes([self.p["inp"]]) + FT_STATUS))
        else:
            if self.p.get("needs_dtr") and not self.cdc_lines & 1:
                ev(ev="cdc-port-closed", size=len(data))       # the firmware has no read pending: data is lost
                return
            for body, ok in self.hdlc.feed(data):
                if ok and len(body) >= 3 and body[1] == P.SPINEL_CMD_PROP_VALUE_GET:
                    prop, _ = P.spinel_unpack_uint(body, 2)
                    value = {P.SPINEL_PROP_PROTOCOL_VERSION: P.spinel_packed_uint(4) + P.spinel_packed_uint(3),
                             P.SPINEL_PROP_NCP_VERSION: f"fake-rcp/1.0; {self.a.profile}\x00".encode(),
                             P.SPINEL_PROP_RCP_API_VERSION: P.spinel_packed_uint(11)}.get(prop, b"")
                    self.out_buf += P.hdlc_encode(bytes([body[0], P.SPINEL_CMD_PROP_VALUE_IS])
                                                  + P.spinel_packed_uint(prop) + value)
        self.deliver()

    def deliver(self):
        while self.out_buf and self.pending_in and self.bound is not None:
            tag = self.pending_in.pop(0)
            pipe = bytes([self.p["inp"]])
            if self.p["uart"] == "ftdi":
                # Full 64-byte packets while more than 62 bytes wait, then a short one ends the transfer.
                transfer = bytearray()
                while self.out_buf and len(transfer) < 4 * 64:
                    part, self.out_buf[:] = bytes(self.out_buf[:62]), self.out_buf[62:]
                    transfer += FT_STATUS + part
                    if len(part) < 62:
                        break
                cut = 37 if len(transfer) > 40 else len(transfer)   # the box may send a transfer in pieces
                if cut < len(transfer):
                    ev(ev="bulk_in_split", size=len(transfer), packets=-(-len(transfer) // 64))
                    self.bound.write(P.msg(P.T_BULK_IN | P.REPLY, tag, P.ST_MORE, pipe + transfer[:cut]))
                self.bound.write(P.msg(P.T_BULK_IN | P.REPLY, tag, P.ST_OK, pipe + transfer[cut:]))
                continue
            n = self.p.get("chunk", 64)
            chunk, self.out_buf[:] = bytes(self.out_buf[:n]), self.out_buf[n:]
            self.bound.write(P.msg(P.T_BULK_IN | P.REPLY, tag, P.ST_OK, pipe + chunk))

    # ---- data plane ----
    def control(self, m):
        bm, req, val, idx, ln = struct.unpack_from("<BBHHH", m.body, 1)
        out = m.body[9:]
        ev(ev="control", bm=hex(bm), req=hex(req), val=hex(val), idx=idx, len=ln, out=out.hex())
        data, status = b"", P.ST_OK
        if bm == 0x80 and req == 6:
            kind = val >> 8
            data = {1: self.p["dev"], 2: self.p["cfg"]}.get(kind, b"\x04\x03\x09\x04")[:ln]
        elif self.p["uart"] and bm in (0x40, 0x41, 0xC0, 0xC1) and self.a.stall_req == req:
            status = P.ST_USB_ERROR
        elif self.p["uart"] == "ftdi" and bm == 0x40:
            u = self.uart
            if req == 0x00:
                u["reset"] = True
            elif req == 0x09:
                u["latency"] = val
            elif req == 0x04:
                u["data"] = val
            elif req == 0x03:
                u["baud"] = (val, idx)
            elif req == 0x02:
                u["flow"] = idx >> 8            # flow control mode; port in the low byte
            elif req == 0x01:
                u["mctrl"] = val
            else:
                status = P.ST_USB_ERROR
        elif self.p["uart"] == "ch34x" and bm in (0x40, 0xC0):
            u = self.uart
            if bm == 0xC0 and req == 0x5F:
                u["version"] = True
                data = bytes([0x31, 0x00])[:ln]
            elif bm == 0xC0 and req == 0x95:
                data = bytes(2)[:ln]
            elif req == 0xA1:
                u["init"] = True
            elif req == 0x9A:                   # two registers: numbers in wValue, values in wIndex
                u["regs"][val & 0xFF], u["regs"][val >> 8] = idx & 0xFF, idx >> 8
            elif req == 0xA4:
                u["mctrl"] = val
            else:
                status = P.ST_USB_ERROR
        elif self.p["uart"] == "cp210x" and bm in (0x41, 0xC1):
            u = self.uart
            if req == 0x00:
                u["enabled"] = bool(val)
            elif req == 0x1E:
                u["baud"] = struct.unpack("<I", out)[0]
            elif req == 0x03:
                u["line"] = val
            elif req == 0x14:
                data = struct.pack("<IIII", 0x01, 0x40, 0x80, 0x80)[:ln]
            elif req == 0x13:
                u["flow"] = struct.unpack("<IIII", out)
            elif req == 0x07:
                u["mhs"] = val
            else:
                status = P.ST_USB_ERROR
        elif not self.p["uart"] and bm == 0x21 and req in (0x20, 0x22):
            if req == 0x22:
                self.cdc_lines = val & 3
        else:
            status = P.ST_USB_ERROR                   # a request this device would STALL
        return P.msg(P.T_CONTROL | P.REPLY, m.tag, status, b"\x00" + data)

    async def data_conn(self, reader, writer):
        try:
            while True:
                hdr = await reader.readexactly(8)
                n = struct.unpack_from("<H", hdr)[0]
                m = P.Msg(hdr + (await reader.readexactly(n - 8) if n > 8 else b""))
                if m.type == P.T_HELLO:
                    self.waiting = writer
                elif m.type == P.T_SET_CONFIG:
                    ev(ev="set_config", value=m.body[0])
                    writer.write(P.msg(m.type | P.REPLY, m.tag, 0, m.body[:1]))
                elif m.type in (P.T_EP_RESET, P.T_EP_ABORT):
                    pipe = m.body[0]
                    ev(ev="ep_reset" if m.type == P.T_EP_RESET else "ep_abort", pipe=hex(pipe))
                    if m.type == P.T_EP_ABORT and pipe == self.p["inp"]:
                        for tag in self.pending_in:
                            writer.write(P.msg(P.T_BULK_IN | P.REPLY, tag, P.ST_CANCELLED, bytes([pipe])))
                        self.pending_in.clear()
                    writer.write(P.msg(m.type | P.REPLY, m.tag, 0, bytes([pipe])))
                elif m.type == P.T_CONTROL:
                    writer.write(self.control(m))
                elif m.type == P.T_BULK_OUT:
                    ok = m.body[0] == self.p["out"]
                    writer.write(P.msg(m.type | P.REPLY, m.tag, P.ST_OK if ok else P.ST_USB_ERROR, m.body[:1]))
                    if ok:
                        self.device_input(m.data)
                    else:
                        ev(ev="bad-out-pipe", pipe=hex(m.body[0]))
                elif m.type == P.T_BULK_IN:
                    if m.body[0] != self.p["inp"]:
                        ev(ev="bad-in-pipe", pipe=hex(m.body[0]))
                        writer.write(P.msg(m.type | P.REPLY, m.tag, P.ST_USB_ERROR, m.body[:1]))
                    else:
                        self.pending_in.append(m.tag)
                        self.deliver()
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            if self.bound is writer:
                self.bound = None
            writer.close()

    async def start(self):
        self.servers = [await asyncio.start_server(self.soap, self.a.ip, 49000),
                        await asyncio.start_server(self.data_conn, self.a.ip, P.PORT)]
        ev(ev="listening", ip=self.a.ip, profile=self.a.profile)

    def close(self):
        for s in self.servers:
            s.close()

    async def run(self):
        await self.start()
        await asyncio.gather(*(s.serve_forever() for s in self.servers))


class FakeSupervisor:
    """Stands in for aura_bridge's supervisor_api module: app states to report, in order (the last one
    repeats; an exception is raised instead of returned), and a log of the calls."""

    def __init__(self, error_cls, *states):
        self.Error = error_cls
        self.states = list(states)
        self.calls = []

    def app_state(self, slug):
        self.calls.append("state")
        s = self.states.pop(0) if len(self.states) > 1 else self.states[0]
        if isinstance(s, Exception):
            raise s
        return s

    def start_app(self, slug):
        self.calls.append("start")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--ip", default="127.0.0.2")
    ap.add_argument("--profile", choices=sorted(PROFILES), default="cp2102n")
    ap.add_argument("--stall-req", type=lambda v: int(v, 0), default=None,
                    help="UART profiles: refuse this vendor request (e.g. 0x14) to test setup-failure handling")
    asyncio.run(Box(ap.parse_args()).run())
