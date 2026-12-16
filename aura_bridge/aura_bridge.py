#!/usr/bin/env python3
"""Bridge: FRITZ!Box USB-Fernanschluss (AURA) <-> raw TCP serial stream.

Holds an AURA session to a USB serial device on the box and serves its byte stream on a TCP port.
Examples: an ESP32-C6 OpenThread RCP (CDC-ACM, 303a:1001) for the Home Assistant OpenThread Border
Router app's `network_device`, or a CP2102N Z-Wave stick (10c4:ea60) for the Z-Wave JS app's `socket`.

The interface and endpoints come from the device's configuration descriptor. Drivers:
- cdc-acm: CDC data interface; SET_LINE_CODING (and line state) on the CDC control interface.
- cp210x:  Silicon Labs CP210x vendor requests, set up like the Linux cp210x driver does on open().
- raw:     first interface with a bulk IN/OUT pair, no line setup.

Recovery rules (see docs/PROTOCOL.md, "Box quirks"):
- The box ignores a client's TCP close; a dropped session leaves the device bound to our IP.
- DisconnectDevice after a dropped session hangs the box's AURA service. So the bridge never sends it then.
- Instead it restarts the service by switching USB-Fernanschluss off and on through the web API (fritz_web.py).
- Restarts are rate-limited. A device bound to another IP is taken over after --steal-after seconds.

usage:
  aura_bridge.py --box IP --cred FILE|- [--listen HOST:PORT] [--vidpid VID:PID] [--serial SERIAL] ...
"""
import argparse
import asyncio
import logging
import os
import signal
import socket
import statistics
import struct
import sys
import time
import urllib.request
from collections import Counter, deque

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import aura_proto as P  # noqa: E402
import fritz_web  # noqa: E402
import supervisor_api  # noqa: E402
from aura_soap import Aura, load_cred  # noqa: E402

log = logging.getLogger("aura-bridge")
CDC_ACM, CP210X, RAW = "cdc-acm", "cp210x", "raw"
DRIVERS = ("auto", CDC_ACM, CP210X, RAW)
VID_SILABS = 0x10C4
# CP210x vendor requests (AN571), interface recipient, wIndex = interface number
CP_IFC_ENABLE, CP_SET_LINE_CTL, CP_SET_MHS, CP_SET_FLOW, CP_GET_FLOW, CP_SET_BAUDRATE = 0x00, 0x03, 0x07, 0x13, 0x14, 0x1E
CP_LINE_8N1 = 0x0800
TAG_SETUP = 0xF000
TAG_HEALTH = 0xE000
TAG_CTRL = 0xD000
IN_ERR_WINDOW, IN_ERR_MAX = 10.0, 20   # bulk IN errors tolerated (e.g. across a chip reset) before failing
TAG_IN_BASE, TAG_IN_SPAN = 0x4000, 0x4000
TAG_OUT_BASE, TAG_OUT_SPAN = 0x0001, 0x3FFF
# Line speed default: what Z-Wave and Zigbee firmware use. Devices with native USB (ESP32 USB-Serial/JTAG,
# nRF52840 dongle, ConBee II) ignore it; a Thread RCP behind a UART bridge usually wants 460800.
BAUD_DEFAULT = 115200
DETECT_FRAMES, DETECT_BYTES = 3, 65536     # framing auto: valid frames needed, bytes before giving up
FRAMINGS = {"hdlc": "Spinel/HDLC (Thread radio)", "zwave": "Z-Wave Serial API",
            "ezsp": "EZSP/ASH (Zigbee, Silicon Labs)", "znp": "Z-Stack ZNP (Zigbee, Texas Instruments)",
            "deconz": "deCONZ (Zigbee, ConBee)"}
DECODERS = {"hdlc": P.HdlcDecoder, "zwave": P.ZwaveDecoder, "ezsp": P.AshDecoder, "znp": P.ZnpDecoder,
            "deconz": P.DeconzDecoder}


async def blocking(fn, *args, **kw):
    return await asyncio.get_running_loop().run_in_executor(None, lambda: fn(*args, **kw))


def local_ip_towards(host):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((host, 9))
        return s.getsockname()[0]
    finally:
        s.close()


def offered_devices(aura):
    """The USB devices a box offers (no login needed), as dicts: handle, vid, pid, vidpid, serial, name,
    manufacturer, status ("0" free, else in use), client_ip (who uses it)."""
    out = []
    for d in aura.devices():
        hw = d.get("NewHardwareId", "").split(";")
        try:
            vid, pid = int(hw[0], 16), int(hw[1], 16)
        except (ValueError, IndexError):
            continue
        out.append({"handle": d.get("NewDeviceHandle"), "vid": vid, "pid": pid, "vidpid": f"{vid:04x}:{pid:04x}",
                    "serial": d.get("NewSerialNumber") or "", "name": d.get("NewName") or "",
                    "manufacturer": d.get("NewManufacturer") or "", "status": d.get("NewStatus") or "0",
                    "client_ip": d.get("NewClientIP") or ""})
    return out


def describe_device(d):
    """'10c4:ea60 serial 207b… (Silicon Labs CP2102N USB to UART Bridge Controller)'"""
    label = " ".join(x for x in (d.get("manufacturer"), d.get("name")) if x)
    return f"{d['vidpid']}{' serial ' + d['serial'] if d.get('serial') else ''}{f' ({label})' if label else ''}"


def tune_socket(sock):
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for opt, val in (("TCP_KEEPIDLE", 10), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 3)):
        if hasattr(socket, opt):
            sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)


class LinkDown(Exception):
    pass


class Layout:
    """Where the serial stream lives on the device, and how to drive it."""

    def __init__(self, driver, ctrl_if, data_if, ep_out, ep_in, maxp):
        self.driver, self.ctrl_if, self.data_if = driver, ctrl_if, data_if
        self.ep_out_addr, self.ep_in_addr, self.maxp = ep_out, ep_in, maxp
        self.ep_out, self.ep_in = P.pipe(ep_out, 2), P.pipe(ep_in, 2)

    def __str__(self):
        return (f"{self.driver}: data interface {self.data_if} (bulk OUT 0x{self.ep_out_addr:02x}, IN 0x{self.ep_in_addr:02x}, "
                f"maxp {self.maxp}), control interface {self.ctrl_if}")


def parse_interfaces(cfg):
    """Interfaces of a configuration descriptor: dicts with num, alt, cls, sub, proto, eps [(addr, type, maxp)]."""
    ifs, cur, i = [], None, 0
    while i + 2 <= len(cfg):
        ln, typ = cfg[i], cfg[i + 1]
        if ln < 2 or i + ln > len(cfg):
            break
        if typ == 4 and ln >= 9:
            cur = {"num": cfg[i + 2], "alt": cfg[i + 3], "cls": cfg[i + 5], "sub": cfg[i + 6], "proto": cfg[i + 7], "eps": []}
            ifs.append(cur)
        elif typ == 5 and ln >= 7 and cur is not None:
            cur["eps"].append((cfg[i + 2], cfg[i + 3] & 3, struct.unpack_from("<H", cfg, i + 4)[0]))
        i += ln
    return ifs


def bulk_pair(itf):
    out = next((e for e in itf["eps"] if e[1] == 2 and not e[0] & 0x80), None)
    inp = next((e for e in itf["eps"] if e[1] == 2 and e[0] & 0x80), None)
    return (out, inp) if out and inp else None


def choose_layout(vid, cfg, driver="auto"):
    ifs = [f for f in parse_interfaces(cfg) if f["alt"] == 0]
    comm = next((f for f in ifs if f["cls"] == 0x02 and f["sub"] == 0x02), None)   # CDC ACM control
    data = next((f for f in ifs if f["cls"] == 0x0A and bulk_pair(f)), None)        # CDC data
    if driver == "auto":
        driver = CDC_ACM if data else CP210X if vid == VID_SILABS else RAW
    if driver == CDC_ACM:
        if data is None:
            raise ValueError("no CDC data interface with a bulk IN/OUT pair")
        itf, ctrl_if = data, (comm["num"] if comm else 0)
    else:
        cands = [f for f in ifs if bulk_pair(f)]
        cands.sort(key=lambda f: f["cls"] != 0xFF)   # prefer a vendor-specific interface
        if not cands:
            raise ValueError("no interface with a bulk IN/OUT pair")
        itf = cands[0]
        ctrl_if = itf["num"]
    (o, _, maxp_o), (n, _, maxp_i) = bulk_pair(itf)
    return Layout(driver, ctrl_if, itf["num"], o, n, min(maxp_o, maxp_i))


class AppKeeper:
    """Starts the app that uses a device again when it crashed while the device was away (--restart-app).

    Without its device, an app such as the OpenThread Border Router exits within seconds of every start.
    Home Assistant's watchdog restarts a crashed app at most 10 times in 30 minutes, which a FRITZ!Box
    reboot of a few minutes uses up, and then the app stays down. The keeper starts it only when:
    - the device is connected and no client has connected for IDLE seconds, and
    - the Supervisor reports the app in state "error" (crashed) on two checks CONFIRM seconds apart,
      so that a watchdog restart in progress goes first.
    An app that was stopped on purpose (state "stopped") is left alone. After MAX_STARTS starts without
    the app connecting, the keeper gives up until a client connects again.
    """
    IDLE = 30
    CONFIRM = 15
    AFTER_START = 120
    MAX_STARTS = 3
    POLL_IDLE = 2           # local check of the bridge state, no API call
    POLL_RUNNING = 60       # app running but not connected (still starting, or using another port)
    POLL_STOPPED = 300
    POLL_API_ERROR = 60

    def __init__(self, slug, log, api=supervisor_api):
        self.slug, self.log, self.api = slug, log, api
        self.starts = 0             # starts since a client last connected
        self.suspect = False        # the last check saw state "error"
        self.gave_up = False
        self.api_error = None       # last API error text, logged once

    def connected(self):
        """A client connected: the app works again."""
        self.starts, self.suspect, self.gave_up = 0, False, False

    def _api_failed(self, what, e):
        if str(e) != self.api_error:
            self.api_error = str(e)
            self.log.warning("app %s: %s failed: %s", self.slug, what, e)

    async def probe(self):
        """Check once that the app exists and the API is usable: True, False (give up), or None (retry)."""
        try:
            state = await blocking(self.api.app_state, self.slug)
        except self.api.Error as e:
            if e.status is not None and e.status < 500:
                self.log.error("restart_app %s: %s; not watching it", self.slug, e)
                return False
            self._api_failed("reading the state", e)
            return None
        self.api_error = None
        self.log.info("watching app %s (now %s): it is started again if it crashes while the device is away",
                      self.slug, state)
        return True

    async def check(self):
        """One check while the device is connected and idle; returns the seconds until the next one."""
        try:
            state = await blocking(self.api.app_state, self.slug)
        except self.api.Error as e:
            self._api_failed("reading the state", e)
            return self.POLL_API_ERROR
        self.api_error = None
        if state != "error":
            self.suspect = False
            return self.POLL_STOPPED if state == "stopped" else self.POLL_RUNNING
        if not self.suspect:
            self.suspect = True
            return self.CONFIRM
        self.suspect = False
        if self.starts >= self.MAX_STARTS:
            if not self.gave_up:
                self.gave_up = True
                self.log.error("app %s keeps crashing although the device is connected; gave up after %d starts. "
                               "Check that app's log.", self.slug, self.starts)
            return self.POLL_STOPPED
        self.starts += 1
        self.log.warning("app %s has crashed (state error) and is not connected, but the device is back; "
                         "starting it (%d/%d)", self.slug, self.starts, self.MAX_STARTS)
        try:
            await blocking(self.api.start_app, self.slug)
            self.log.info("app %s started", self.slug)
        except self.api.Error as e:
            self.log.warning("starting app %s failed: %s", self.slug, e)
        return self.AFTER_START


class Link:
    """One AURA data connection: a reader task, futures for request/response, a callback for the rest."""

    def __init__(self, reader, writer, on_msg):
        self.r, self.w = reader, writer
        self.on_msg = on_msg
        self.futs = {}
        self.down = asyncio.get_running_loop().create_future()
        self.task = asyncio.create_task(self._read_loop())

    def fail(self, reason):
        if not self.down.done():
            self.down.set_result(reason)
        for f in self.futs.values():
            if not f.done():
                f.set_exception(LinkDown(reason))

    def send(self, data):
        if self.down.done():
            raise LinkDown(self.down.result())
        self.w.write(data)

    def expect(self, reply_type, tag):
        f = asyncio.get_running_loop().create_future()
        self.futs[(reply_type, tag)] = f
        return f

    async def request(self, data, reply_type, tag, timeout):
        f = self.expect(reply_type, tag)
        try:
            self.send(data)
            return await asyncio.wait_for(f, timeout)
        finally:
            self.futs.pop((reply_type, tag), None)

    async def _read_loop(self):
        try:
            while True:
                hdr = await self.r.readexactly(8)
                length = struct.unpack_from("<H", hdr)[0]
                if length < 8:
                    raise ValueError(f"bad message length {length}")
                body = await self.r.readexactly(length - 8) if length > 8 else b""
                m = P.Msg(hdr + body)
                f = self.futs.get((m.type, m.tag))
                if f is not None and not f.done():
                    f.set_result(m)
                else:
                    self.on_msg(m)
        except asyncio.IncompleteReadError:
            self.fail("box closed the data connection")
        except Exception as e:  # noqa: BLE001 - any error ends the link
            self.fail(f"{e.__class__.__name__}: {e}")

    def abort(self):
        self.fail("aborted")
        self.task.cancel()
        self.w.transport.abort()


class Bridge:
    def __init__(self, a, cred):
        self.a = a
        self.log = logging.getLogger(f"aura-bridge.{a.name}") if a.name else log
        self.user, self.password = cred
        self.aura = Aura(a.box, cred, timeout=a.soap_timeout)
        self.aura_anon = Aura(a.box, timeout=a.soap_timeout)
        self.our_ip = local_ip_towards(a.box)
        self.vid, self.pid = (int(x, 16) for x in a.vidpid.split(":"))
        self.client = None
        self.link = None
        self.ready = False
        self.handle = None
        self.max_out = 4096
        self.in_tag = 0
        self.out_tag = 0
        self.out_pending = {}
        self.in_posted = 0
        self.in_low = None          # lowest in_posted seen after a completion (per stats interval)
        self.layout = None
        self.max_ctrl = 255
        self.framing = None if a.framing == "auto" else a.framing   # effective framing (auto: once detected)
        self.decoder = self.new_decoder()
        self.stats = Counter()
        self.rtt = []                   # health round trips (ms) of the current stats interval
        self.rtt_recent = deque(maxlen=10)  # the latest ones, for the web UI
        self.last_restart = 0.0
        self.foreign_since = None
        self.stop = asyncio.Event()
        self.ctrl_n = 0
        self.dtr = self.rts = False     # CDC line state we last set (pyserial-style per-line updates)
        self.in_errors = []             # monotonic times of recent bulk IN errors
        self.waiting_for = None         # why we can't connect (logged once, then every 10 min), or None
        self.waiting_msg = None         # the same, as text for the web UI
        self.waiting_since = self.waiting_logged = 0.0
        self.offered = None             # what the box reports for our device: name, manufacturer, serial
        self.ready_since = self.client_gone = 0.0
        self.keeper = AppKeeper(a.restart_app, self.log) if a.restart_app else None

    # ---------- control plane (blocking helpers, run in an executor) ----------
    def find_device(self):
        """(handle, status, client_ip) of the configured device, or None if not offered.
        self.last_offered keeps the whole list (see offered_devices) for the 'not offered' message."""
        self.last_offered = offered_devices(self.aura_anon)
        for d in self.last_offered:
            if (d["vid"], d["pid"]) != (self.vid, self.pid):
                continue
            if self.a.serial and d["serial"] != self.a.serial:
                continue
            self.offered = {k: d[k] for k in ("name", "manufacturer", "serial")}
            return d["handle"], d["status"], d["client_ip"]
        return None

    def upnp_alive(self):
        """The static aura.xml is served by the box's UPnP server, not by aurad."""
        try:
            with urllib.request.urlopen(f"http://{self.a.box}:49000/aura.xml", timeout=5) as r:
                return r.status == 200
        except OSError:
            return False

    async def restart_aura(self, reason):
        wait = self.last_restart + self.a.restart_min_interval - time.monotonic()
        if wait > 0:
            self.log.warning("restart wanted (%s), rate limit: waiting %.0fs", reason, wait)
            await self.sleep(wait)
            if self.stop.is_set():
                return
        self.log.warning("restarting USB-Fernanschluss via web UI: %s", reason)
        self.last_restart = time.monotonic()
        self.stats["restarts"] += 1
        t0 = time.monotonic()
        ok = await blocking(fritz_web.restart_aura, self.a.box, self.user, self.password,
                            self.handle or "65535", self.log.info)
        self.log.warning("restart %s after %.0fs", "done" if ok else "incomplete", time.monotonic() - t0)

    # ---------- data plane ----------
    def post_in(self):
        self.in_tag = (self.in_tag + 1) % TAG_IN_SPAN
        self.link.send(P.bulk_in(TAG_IN_BASE + self.in_tag, self.layout.ep_in, P.MAX_BULK_IN))
        self.in_posted += 1

    def new_decoder(self):
        if self.framing is None:        # auto, not detected yet: try them all until one sees valid frames
            self.detect = {k: cls() for k, cls in DECODERS.items()}
            self.detect_ok, self.detect_bad, self.detect_bytes = Counter(), Counter(), 0
            return None
        return DECODERS.get(self.framing, lambda: None)()

    @staticmethod
    def frames(kind, dec, data):
        """Feed a decoder; returns [(kind, ok, raw)] with kind 'frame', 'ack', 'nak', 'can' or 'junk'."""
        if kind == "hdlc":
            if len(dec.buf) > 8192:      # no flag for a long time (raw text): don't grow without bound
                dec.buf.clear()
            return [("frame", ok, body) for body, ok in dec.feed(data)]
        return dec.feed(data)

    def detect_framing(self, data):
        """framing auto: the first format with DETECT_FRAMES valid frames wins, if it is clearly ahead of every
        other format and has more valid than invalid frames. Z-Wave and Z-Stack checksums are one byte, so
        random data passes them now and then; but then far more frames fail them."""
        self.detect_bytes += len(data)
        for kind, dec in self.detect.items():
            for k, ok, _ in self.frames(kind, dec, data):
                if k == "frame":
                    (self.detect_ok if ok else self.detect_bad)[kind] += 1
        for kind in FRAMINGS:
            other = max((self.detect_ok[k] for k in FRAMINGS if k != kind), default=0)
            n = self.detect_ok[kind]
            if n >= max(DETECT_FRAMES, 4 * other) and n > self.detect_bad[kind]:
                self.framing = kind
                self.decoder = self.new_decoder()
                self.log.info("framing detected: %s", FRAMINGS[kind])
                return
        if self.detect_bytes > DETECT_BYTES:
            self.framing = "none"
            self.log.info("framing: no known frame format in the first %d bytes; frame check off", self.detect_bytes)

    def check_stream(self, data):
        """Passive framing check of the device->host stream; counts frames the host will reject."""
        if self.framing is None:
            self.detect_framing(data)
            return
        dec = self.decoder
        if dec is None:
            return
        for kind, ok, raw in self.frames(self.framing, dec, data):
            if kind == "frame":
                self.stats["frames_ok" if ok else "frames_bad"] += 1
                if not ok and self.stats["frames_bad_logged"] < 20:
                    self.stats["frames_bad_logged"] += 1
                    self.log.info("bad %s frame from device: %d bytes, head %s", self.framing, len(raw), raw[:16].hex())
            else:
                self.stats[kind] += len(raw) if kind == "junk" else 1

    def send_out(self, data):
        for i in range(0, len(data), self.max_out):
            chunk = data[i:i + self.max_out]
            self.out_tag = (self.out_tag + 1) % TAG_OUT_SPAN
            tag = TAG_OUT_BASE + self.out_tag
            self.out_pending[tag] = time.monotonic()
            self.link.send(P.bulk_out(tag, self.layout.ep_out, chunk))
            self.stats["tx"] += len(chunk)

    def on_link_msg(self, m):
        if m.type == P.T_BULK_IN | P.REPLY:
            if m.status in (P.ST_OK, P.ST_MORE):
                data = m.data
                if data:
                    self.stats["rx"] += len(data)
                    if self.client is not None:
                        self.client.write(data)
                    self.check_stream(data)
                if m.status == P.ST_OK:
                    self.in_posted -= 1
                    if self.in_low is None or self.in_posted < self.in_low:
                        self.in_low = self.in_posted
                    if self.ready:
                        self.post_in()
            else:
                self.in_posted -= 1
                if m.status != P.ST_CANCELLED:
                    # A chip reset (e.g. into the ROM download mode) can fail a few in-flight transfers.
                    # Re-post and carry on; give up only if errors keep coming (endpoint stalled/gone).
                    now = time.monotonic()
                    self.in_errors = [t for t in self.in_errors if now - t < IN_ERR_WINDOW] + [now]
                    self.stats["in_errors"] += 1
                    if len(self.in_errors) > IN_ERR_MAX:
                        self.link.fail(f"bulk IN failing repeatedly, last status 0x{m.status:x}")
                    else:
                        self.log.warning("bulk IN failed with status 0x%x; re-posting", m.status)
                        if self.ready:
                            self.post_in()
        elif m.type == P.T_BULK_OUT | P.REPLY:
            self.out_pending.pop(m.tag, None)
            if m.status != P.ST_OK:
                self.link.fail(f"bulk OUT failed, status 0x{m.status:x}")
        else:
            self.log.debug("unexpected message %r", m)

    async def on_client(self, reader, writer):
        peer = writer.get_extra_info("peername")
        if self.client is not None:
            self.log.info("new client %s replaces the previous one", peer)
            self.client.close()
        else:
            self.log.info("client connected: %s", peer)
        self.client = writer
        if self.keeper is not None:
            self.keeper.connected()
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                if self.ready and self.link is not None:
                    try:
                        self.send_out(data)
                    except LinkDown:
                        self.stats["dropped_tx"] += len(data)
                else:
                    self.stats["dropped_tx"] += len(data)
        except (ConnectionError, OSError):
            pass
        finally:
            if self.client is writer:
                self.client = None
                self.client_gone = time.monotonic()
                self.log.info("client disconnected: %s", peer)
            writer.close()

    # ---------- session lifecycle ----------
    async def sleep(self, seconds):
        try:
            await asyncio.wait_for(self.stop.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    def note_waiting(self, key, msg, shown=None):
        """Log why we can't connect: once, then every 10 minutes while the reason stays the same.
        shown: the same for the web UI, in plain words (default: msg)."""
        now = time.monotonic()
        self.waiting_msg = shown or msg
        if self.waiting_for != key:
            self.waiting_for, self.waiting_since, self.waiting_logged = key, now, now
            self.log.warning("%s; polling", msg)
        elif now - self.waiting_logged >= 600:
            self.waiting_logged = now
            self.log.info("%s (for %.0f min)", msg, (now - self.waiting_since) / 60)

    async def session(self):
        try:
            info = await blocking(self.find_device)
        except (RuntimeError, OSError) as e:
            if await blocking(self.upnp_alive):
                await self.restart_aura(f"aurad not answering SOAP ({e.__class__.__name__})")
            else:
                self.note_waiting("box", f"box {self.a.box}: USB-Fernanschluss not answering ({e.__class__.__name__}): "
                                         "switched off, or the box is unreachable",
                                  f"The FRITZ!Box {self.a.box} doesn't answer. Check that it is reachable and that "
                                  "USB-Fernanschluss is switched on.")
            return
        if info is None:
            others = "; ".join(describe_device(d) for d in self.last_offered) or "nothing"
            names = ", ".join(" ".join(filter(None, (d["manufacturer"], d["name"]))) or d["vidpid"]
                              for d in self.last_offered)
            self.note_waiting("device", f"device {self.vid:04x}:{self.pid:04x}"
                                        f"{' serial ' + self.a.serial if self.a.serial else ''} not offered by the box "
                                        f"{self.a.box} (it offers: {others})",
                              "The FRITZ!Box doesn't offer this device. Check that it is plugged in and that "
                              "“Andere (z. B. Scanner)” is switched on under USB-Fernanschluss. "
                              + (f"The box offers: {names}." if names else "The box offers no device right now."))
            return
        if self.waiting_for is not None:
            self.log.info("device offered by the box (waited %.0fs)", time.monotonic() - self.waiting_since)
            self.waiting_for = None
        self.waiting_msg = None
        self.handle, status, client_ip = info
        if status != "0":
            if client_ip == self.our_ip:
                self.foreign_since = None
                await self.restart_aura(f"device still bound to us ({client_ip}, status {status}) from a dropped session")
            else:
                self.foreign_since = self.foreign_since or time.monotonic()
                held = time.monotonic() - self.foreign_since
                if held >= self.a.steal_after:
                    self.foreign_since = None
                    await self.restart_aura(f"device held by {client_ip or '?'} for {held:.0f}s")
                else:
                    who = f"another computer ({client_ip})" if client_ip else "another computer"
                    self.waiting_msg = (f"The device is in use by {who}. The bridge takes it over in "
                                        f"{self.a.steal_after - held:.0f} s.")
                    self.log.info("device in use by %s (status %s); waiting", client_ip or "?", status)
            return
        self.foreign_since = None

        reader, writer = await asyncio.wait_for(asyncio.open_connection(self.a.box, P.PORT), 15)
        tune_socket(writer.get_extra_info("socket"))
        link = Link(reader, writer, self.on_link_msg)
        self.link = link
        clean = connected = False
        setup_error = None
        try:
            ack_f = link.expect(P.T_HELLO | P.REPLY, P.NO_TAG)
            link.send(P.hello())
            await asyncio.sleep(0.3)
            await blocking(self.aura.call, "ConnectDevice", NewDeviceHandle=self.handle)
            connected = True
            ack = P.parse_hello_ack(await asyncio.wait_for(ack_f, 10))
            self.max_out = min(ack["max_out"] or 4096, 8192)
            self.max_ctrl = ack["max_ctrl"] or 255
            layout = await self.read_layout(link)
            if str(layout) != str(self.layout):
                self.log.info("device layout: %s", layout)
            self.layout = layout
            await link.request(P.set_config(TAG_SETUP + 1, 1), P.T_SET_CONFIG | P.REPLY, TAG_SETUP + 1, 5)
            for tag, ep in ((TAG_SETUP + 2, layout.ep_out), (TAG_SETUP + 3, layout.ep_in)):
                await link.request(P.ep_reset(tag, ep), P.T_EP_RESET | P.REPLY, tag, 5)
            await self.line_setup(link)
            self.in_errors = []
            self.out_pending.clear()
            self.in_posted = 0
            self.decoder = self.new_decoder()
            for _ in range(self.a.depth):
                self.post_in()
            self.ready = True
            self.ready_since = time.monotonic()
            self.rtt_recent.clear()
            self.stats["sessions"] += 1
            self.log.info("session up: handle %s, device id %d, max_out %d, from %s, %d baud, dtr=%d rts=%d",
                          self.handle, ack["id"], self.max_out, self.our_ip, self.baud, self.dtr, self.rts)
            await self.monitor(link)
            clean = self.stop.is_set() and not link.down.done()
        except (RuntimeError, ValueError) as e:
            setup_error = e         # a request the box or the device refused; the data link itself may be fine
            raise
        finally:
            self.ready = False
            if clean or (setup_error is not None and connected and not link.down.done()):
                # Release properly while the link is up: a dropped session would leave the device bound.
                if setup_error is not None:
                    self.log.warning("session setup failed (%s); releasing the device", setup_error)
                await self.clean_close(link)
            else:
                reason = link.down.result() if link.down.done() else "setup failed"
                self.log.warning("session ended: %s", reason)
                link.abort()
            self.link = None

    async def monitor(self, link):
        n = 0
        while not self.stop.is_set():
            n = (n + 1) & 0x0FFF
            tag = TAG_HEALTH + n
            t0 = time.monotonic()
            try:
                await link.request(P.control(tag, 0x80, 6, 0x0100, 0, 18), P.T_CONTROL | P.REPLY, tag,
                                   self.a.health_timeout)
            except asyncio.TimeoutError:
                link.fail(f"health probe timed out after {self.a.health_timeout}s")
                return
            except LinkDown:
                return
            ms = (time.monotonic() - t0) * 1000
            self.rtt.append(ms)
            self.rtt_recent.append(ms)
            if self.out_pending and time.monotonic() - min(self.out_pending.values()) > self.a.health_timeout:
                link.fail("bulk OUT not completing")
                return
            stop_w = asyncio.create_task(self.stop.wait())
            await asyncio.wait({stop_w, link.down}, timeout=self.a.health_interval,
                               return_when=asyncio.FIRST_COMPLETED)
            stop_w.cancel()
            if link.down.done():
                return

    async def clean_close(self, link):
        self.log.info("clean shutdown: aborting endpoints and releasing the device")
        L = self.layout
        try:
            if L is not None:
                for tag, ep in ((TAG_SETUP + 8, L.ep_in), (TAG_SETUP + 9, L.ep_out)):
                    await link.request(P.ep_abort(tag, ep), P.T_EP_ABORT | P.REPLY, tag, 5)
                if L.driver == CP210X:      # like Linux close(): drop DTR/RTS (HUPCL), disable the UART
                    await self.ctrl(link, 0x41, CP_SET_MHS, 0x0300, L.ctrl_if, what="SET_MHS off")
                    await self.ctrl(link, 0x41, CP_IFC_ENABLE, 0, L.ctrl_if, what="IFC_ENABLE 0")
        except (LinkDown, asyncio.TimeoutError, RuntimeError, OSError) as e:
            self.log.warning("endpoint cleanup incomplete: %s", e)
        if link.down.done():                # never DisconnectDevice after a drop: it hangs aurad
            self.log.warning("link dropped during cleanup (%s); not sending DisconnectDevice", link.down.result())
        else:
            try:
                await blocking(self.aura.call, "DisconnectDevice", NewDeviceHandle=self.handle)
                await asyncio.wait({link.down}, timeout=5)
            except (RuntimeError, OSError) as e:
                self.log.warning("DisconnectDevice failed: %s", e)
        link.abort()

    # ---------- device setup ----------
    async def ctrl(self, link, bm, req, value, index, length=0, data=b"", what="control request"):
        """One control transfer; returns the IN data. OUT data length is len(data)."""
        self.ctrl_n = (self.ctrl_n + 1) & 0x0FFF
        tag = TAG_CTRL + self.ctrl_n
        m = await link.request(P.control(tag, bm, req, value, index, len(data) if data else length, data),
                               P.T_CONTROL | P.REPLY, tag, 5)
        if m.status != P.ST_OK:
            raise RuntimeError(f"{what} failed, status 0x{m.status:x}")
        return m.data

    async def read_layout(self, link):
        head = await self.ctrl(link, 0x80, 6, 0x0200, 0, 9, what="GET_DESCRIPTOR(configuration)")
        if len(head) < 9 or head[1] != 2:
            raise RuntimeError(f"bad configuration descriptor header {head.hex()}")
        total = struct.unpack_from("<H", head, 2)[0]
        cfg = await self.ctrl(link, 0x80, 6, 0x0200, 0, min(total, self.max_ctrl), what="GET_DESCRIPTOR(configuration)")
        self.log.debug("configuration descriptor (%d of %d bytes): %s", len(cfg), total, cfg.hex())
        return choose_layout(self.vid, cfg, self.a.driver)

    @property
    def baud(self):
        """--baud, or BAUD_DEFAULT."""
        return self.a.baud or BAUD_DEFAULT

    def status(self):
        """Snapshot for the web UI (no secrets)."""
        st = self.stats
        return {"ready": self.ready, "client": self.client is not None, "waiting": self.waiting_msg,
                "offered": self.offered, "driver": self.layout.driver if self.layout else None,
                "baud": self.baud if self.layout else None, "framing": self.framing,
                "frames_ok": st["frames_ok"], "frames_bad": st["frames_bad"], "rx": st["rx"], "tx": st["tx"],
                "sessions": st["sessions"], "restarts": st["restarts"], "app_starts": st["app_starts"],
                "up_for": round(time.monotonic() - self.ready_since) if self.ready else None,
                "rtt_ms": round(statistics.median(self.rtt_recent)) if self.rtt_recent else None}

    def want_lines(self):
        """DTR/RTS state for session start. auto: asserted for cp210x (as Linux does on open), left alone
        for cdc-acm (an ESP32's USB-Serial/JTAG turns DTR/RTS changes into chip resets)."""
        if self.a.lines == "auto":
            return True if self.layout.driver == CP210X else None
        return self.a.lines == "on"

    async def line_setup(self, link):
        L, ifc = self.layout, self.layout.ctrl_if
        if L.driver == CDC_ACM:
            line = struct.pack("<IBBB", self.baud, 0, 0, 8)
            await self.ctrl(link, 0x21, 0x20, 0, ifc, data=line, what="SET_LINE_CODING")
        elif L.driver == CP210X:
            # Linux cp210x_open(): enable the UART, then termios (baud, 8N1, no flow control), then DTR/RTS.
            await self.ctrl(link, 0x41, CP_IFC_ENABLE, 1, ifc, what="IFC_ENABLE")
            await self.ctrl(link, 0x41, CP_SET_BAUDRATE, 0, ifc, data=struct.pack("<I", self.baud), what="SET_BAUDRATE")
            await self.ctrl(link, 0x41, CP_SET_LINE_CTL, CP_LINE_8N1, ifc, what="SET_LINE_CTL")
            flow = await self.ctrl(link, 0xC1, CP_GET_FLOW, 0, ifc, 16, what="GET_FLOW")
            if len(flow) != 16:
                raise RuntimeError(f"GET_FLOW returned {len(flow)} bytes")
            hs, repl, _, _ = struct.unpack("<IIII", flow)
            on = self.want_lines() is not False
            hs = (hs & ~0x7B) | (0x01 if on else 0)     # no CTS/DSR/DCD handshake or DSR sensitivity; DTR static
            repl = (repl & ~0xC3) | (0x40 if on else 0)  # no XON/XOFF; RTS static
            await self.ctrl(link, 0x41, CP_SET_FLOW, 0, ifc, data=struct.pack("<IIII", hs, repl, 128, 128), what="SET_FLOW")
        want = self.want_lines()
        if want is None:
            self.dtr = self.rts = False             # untouched; CDC devices start with both deasserted
        elif L.driver != RAW:
            await self.set_lines(want, want, link)

    # ---------- control port (localhost, line-based) ----------
    async def set_lines(self, dtr, rts, link=None):
        if link is None:
            link = self.link
            if not self.ready or link is None:
                raise LinkDown("no session")
        L = self.layout
        bits = (1 if dtr else 0) | (2 if rts else 0)
        if L.driver == CDC_ACM:
            await self.ctrl(link, 0x21, 0x22, bits, L.ctrl_if, what="SET_CONTROL_LINE_STATE")
        elif L.driver == CP210X:
            await self.ctrl(link, 0x41, CP_SET_MHS, 0x0300 | bits, L.ctrl_if, what="SET_MHS")
        else:
            raise RuntimeError("the raw driver has no line control")
        self.dtr, self.rts = bool(dtr), bool(rts)

    async def set_dtr(self, v):
        await self.set_lines(v, self.rts)

    async def set_rts(self, v):
        await self.set_lines(self.dtr, v)

    async def control_cmd(self, argv):
        c = argv[0]
        if c == "status":
            return (f"ready={int(self.ready)} client={int(self.client is not None)} dtr={int(self.dtr)} "
                    f"rts={int(self.rts)} rx={self.stats['rx']} tx={self.stats['tx']} "
                    f"in_errors={self.stats['in_errors']}")
        if c == "lines" and len(argv) == 3:
            await self.set_lines(int(argv[1]), int(argv[2]))
            return f"dtr={int(self.dtr)} rts={int(self.rts)}"
        if c == "download-mode":
            # esptool's USBJTAGSerialReset, call for call (ESP32-C3/C6/H2/S3 USB-Serial/JTAG).
            await self.set_rts(False)
            await self.set_dtr(False)   # idle
            await asyncio.sleep(0.1)
            await self.set_dtr(True)    # IO0 low
            await self.set_rts(False)
            await asyncio.sleep(0.1)
            await self.set_rts(True)    # reset; goes through (1,1) instead of (0,0)
            await self.set_dtr(False)
            await self.set_rts(True)
            await asyncio.sleep(0.1)
            await self.set_dtr(False)
            await self.set_rts(False)   # chip out of reset, in download mode
            return "reset into download mode"
        if c == "hard-reset":
            # esptool's HardReset with uses_usb=True.
            await self.set_dtr(False)
            await self.set_rts(True)    # EN low
            await asyncio.sleep(0.2)
            await self.set_rts(False)
            await asyncio.sleep(0.2)
            return "chip reset (normal boot)"
        raise ValueError("commands: status | lines <dtr> <rts> | download-mode | hard-reset")

    async def on_control(self, reader, writer):
        self.log.info("control client %s", writer.get_extra_info("peername"))
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                argv = line.decode(errors="replace").split()
                if not argv:
                    continue
                self.log.info("control: %s", " ".join(argv))
                try:
                    reply = "ok " + await self.control_cmd(argv)
                except Exception as e:  # noqa: BLE001 - report every failure to the control client
                    reply = f"err {e.__class__.__name__}: {e}"
                self.log.info("control: -> %s", reply)
                writer.write((reply + "\n").encode())
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    def idle_for(self):
        """Seconds the device has been connected without a client, or None if it isn't, or a client is there."""
        if not self.ready or self.client is not None:
            return None
        return time.monotonic() - max(self.ready_since, self.client_gone)

    async def keep_app(self):
        k = self.keeper
        while not self.stop.is_set():
            ok = await k.probe()
            if ok is not None:
                break
            await self.sleep(k.POLL_API_ERROR)
        if not ok:
            return
        while not self.stop.is_set():
            idle = self.idle_for()
            if idle is None or idle < k.IDLE:
                if idle is None:
                    k.suspect = False
                await self.sleep(k.POLL_IDLE)
                continue
            starts = k.starts
            delay = await k.check()
            if k.starts > starts:
                self.stats["app_starts"] += 1
            await self.sleep(delay)

    async def stats_task(self):
        while not self.stop.is_set():
            await self.sleep(self.a.stats_interval)
            r = sorted(self.rtt)
            self.rtt = []
            rtt = (f"health rtt median {statistics.median(r):.0f} p90 {r[int(0.9 * (len(r) - 1))]:.0f} "
                   f"max {r[-1]:.0f} ms (n={len(r)})") if r else "no health samples"
            low, self.in_low = self.in_low, None
            st = self.stats
            framing = ""
            if self.framing is None:
                framing = " framing ?"
            elif self.framing != "none":
                framing = f" {self.framing} ok={st['frames_ok']} bad={st['frames_bad']}"
                if self.framing == "zwave":
                    framing += f" nak={st['nak']} can={st['can']} junk={st['junk']}"
                elif self.framing == "znp":
                    framing += f" junk={st['junk']}"
            if self.keeper is not None:
                framing += f" app_starts={st['app_starts']}"
            self.log.info("stats: ready=%s client=%s rx=%d tx=%d dropped_tx=%d sessions=%d restarts=%d "
                          "in_errors=%d%s in_low=%s/%d; %s",
                          self.ready, self.client is not None, st["rx"], st["tx"], st["dropped_tx"],
                          st["sessions"], st["restarts"], st["in_errors"], framing,
                          "-" if low is None else low, self.a.depth, rtt)

    async def run(self):
        """Serve until self.stop is set (see run_bridges for signal handling)."""
        host, port = self.a.listen.rsplit(":", 1)
        while True:
            try:
                server = await asyncio.start_server(self.on_client, host, int(port))
                break
            except OSError as e:
                self.log.error("cannot listen on %s (%s); retrying in 10s", self.a.listen, e)
                await self.sleep(10)
                if self.stop.is_set():
                    return
        self.log.info("listening on %s, box %s, our IP %s, device %04x:%04x", self.a.listen, self.a.box,
                 self.our_ip, self.vid, self.pid)
        control = None
        if self.a.control:
            chost, cport = self.a.control.rsplit(":", 1)
            control = await asyncio.start_server(self.on_control, chost, int(cport))
            self.log.info("control port on %s", self.a.control)
        stats = asyncio.create_task(self.stats_task())
        keeper = asyncio.create_task(self.keep_app()) if self.keeper is not None else None
        backoff = 2
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                await self.session()
            except (LinkDown, RuntimeError, OSError, ValueError, asyncio.TimeoutError) as e:
                self.log.warning("session attempt failed: %s: %s", e.__class__.__name__, e)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the bridge must survive bugs in any recovery path
                self.log.exception("unexpected error in session handling; continuing")
            if self.stop.is_set():
                break
            backoff = 2 if time.monotonic() - started > 60 else min(backoff * 2, 30)
            await self.sleep(backoff)
        server.close()
        if control is not None:
            control.close()
        stats.cancel()
        if keeper is not None:
            keeper.cancel()
        if self.client is not None:
            self.client.close()
        self.log.info("stopped")


def daemonize(logfile):
    if os.fork():
        os._exit(0)
    os.setsid()
    if os.fork():
        os._exit(0)
    os.chdir("/")
    fd = os.open(logfile, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(null, 0)
    os.dup2(fd, 1)
    os.dup2(fd, 2)


async def run_bridges(bridges):
    """Run several bridges in one process; SIGTERM/SIGINT stop all of them cleanly."""
    loop = asyncio.get_running_loop()

    def stop_all():
        for b in bridges:
            b.stop.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop_all)
    results = await asyncio.gather(*(b.run() for b in bridges), return_exceptions=True)
    for b, r in zip(bridges, results):
        if isinstance(r, BaseException):
            b.log.error("bridge failed: %r", r)


def build_parser():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="", help="name for log lines when several bridges share a process")
    ap.add_argument("--box", default="192.168.178.1", help="FRITZ!Box IPv4 address")
    ap.add_argument("--cred", default="-",
                    help="file with one line user:password (mode 600), or - for stdin (read once, kept in memory)")
    ap.add_argument("--listen", default="127.0.0.1:6638")
    ap.add_argument("--control", default="",
                    help="HOST:PORT for a line-based control port: status | lines <dtr> <rts> | download-mode | "
                         "hard-reset. Keep it on localhost: it can reset the device.")
    ap.add_argument("--vidpid", default="303a:1001")
    ap.add_argument("--serial", default="", help="match the device serial number too")
    ap.add_argument("--driver", choices=DRIVERS, default="auto",
                    help="auto: cdc-acm if the device has a CDC data interface, cp210x for Silicon Labs, else raw")
    ap.add_argument("--baud", type=int, default=0,
                    help=f"line speed; default {BAUD_DEFAULT} (Z-Wave, Zigbee); native USB devices such as the "
                         "ESP32 USB-Serial/JTAG ignore it")
    ap.add_argument("--lines", choices=("auto", "on", "off"), default="auto",
                    help="DTR/RTS at session start; auto: on for cp210x, untouched for cdc-acm")
    ap.add_argument("--dtr", dest="lines", action="store_const", const="on",
                    help="same as --lines on (asserting them reboots an ESP32-C6)")
    ap.add_argument("--framing", choices=("auto", *FRAMINGS, "none"), default="auto",
                    help="passive check of the device's output: hdlc (Spinel), zwave (Serial API), ezsp, znp or "
                         "deconz (Zigbee), none, or auto (detected from the first frames)")
    ap.add_argument("--depth", type=int, default=64,
                    help="bulk IN requests kept queued on the box; every short packet from the device completes "
                         "one, and an ESP32 USB-Serial-JTAG drops bytes when the queue runs dry for ~50 ms")
    ap.add_argument("--restart-app", default="", metavar="SLUG",
                    help="Home Assistant app that uses this device (e.g. core_openthread_border_router): start it "
                         "again if it crashed while the device was away and the watchdog gave up. Needs the "
                         "Supervisor API (SUPERVISOR_TOKEN, hassio_role manager)")
    ap.add_argument("--health-interval", type=float, default=10)
    ap.add_argument("--health-timeout", type=float, default=10)
    ap.add_argument("--soap-timeout", type=float, default=10)
    ap.add_argument("--restart-min-interval", type=float, default=60)
    ap.add_argument("--steal-after", type=float, default=60)
    ap.add_argument("--stats-interval", type=float, default=60)
    ap.add_argument("--daemon", action="store_true")
    ap.add_argument("--log", default="/tmp/aura-bridge.log")
    ap.add_argument("-v", "--verbose", action="store_true")
    return ap


def main():
    a = build_parser().parse_args()
    cred = load_cred(a.cred)
    if a.daemon:
        daemonize(a.log)
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.info("aura-bridge starting (pid %d)", os.getpid())
    asyncio.run(run_bridges([Bridge(a, cred)]))


if __name__ == "__main__":
    main()
